"""Oracle database lock implementation using DBMS_LOCK"""

import sys
from hashlib import blake2b
from typing import Literal, cast

if sys.version_info < (3, 12):  # pragma: no cover
    from typing_extensions import override
else:  # pragma: no cover
    from typing import override

from ..exceptions import SqlAlchemyDLockDatabaseError
from ..statement.oracle import (
    MAXWAIT,
    NL_MODE,
    RELEASE,
    REQUEST,
    S_MODE,
    SS_MODE,
    SSX_MODE,
    SX_MODE,
    X_MODE,
)
from ..typing import AsyncConnectionOrSessionT, ConnectionOrSessionT, KeyConverterT
from .base import BaseAsyncSadLock, BaseSadLock, wrap_convert

# Oracle lock ID range: 0 to 1073741823
ORACLE_LOCK_ID_MIN = 0
ORACLE_LOCK_ID_MAX = 1073741823

ConvertibleKT = bytes | bytearray | memoryview | str | int | float
LockModeT = Literal["NL", "SS", "SX", "S", "SSX", "X"]

LOCK_MODES: dict[str, int] = {
    "NL": NL_MODE,  # 1 - Null
    "SS": SS_MODE,  # 2 - Sub-Shared
    "SX": SX_MODE,  # 3 - Sub-Exclusive
    "S": S_MODE,  # 4 - Shared
    "SSX": SSX_MODE,  # 5 - Shared Sub-Exclusive
    "X": X_MODE,  # 6 - Exclusive
}


def ensure_valid_id(i: int) -> int:
    """Ensure the integer is in Oracle's lock ID range (0 to 1073741823)

    Args:
        i: Integer to validate

    Returns:
        Valid lock ID in range [0, 1073741823]

    Raises:
        TypeError: If input is not an integer
    """
    if not isinstance(i, int):
        raise TypeError(f"int type expected, but actual type is {type(i).__name__}")

    # Use modulo to bring into valid range
    if i < ORACLE_LOCK_ID_MIN or i > ORACLE_LOCK_ID_MAX:
        i = i % (ORACLE_LOCK_ID_MAX + 1)

    return i


def convert_key(k: ConvertibleKT) -> int:
    """The default key converter for Oracle DBMS_LOCK

    Similar to PostgreSQL: strings/bytes are hashed using blake2b.
    """
    if isinstance(k, int):
        return k
    if isinstance(k, str):
        d = k.encode()
    elif isinstance(k, bytes):
        d = k
    elif isinstance(k, bytearray):
        d = bytes(k)
    elif isinstance(k, memoryview):
        d = k.tobytes()
    elif isinstance(k, float):
        # For numeric types, convert to string first then hash
        # This ensures consistent behavior with PostgreSQL
        d = str(k).encode()
    else:
        raise TypeError(type(k).__name__)

    # Use blake2b to get 8 bytes (64 bits), then map to Oracle's range
    hash_bytes = blake2b(d, digest_size=8).digest()
    hash_int = int.from_bytes(hash_bytes, sys.byteorder, signed=False)

    # Map to Oracle's valid range (0-1073741823)
    # Using modulo to ensure we stay in range
    return hash_int % (ORACLE_LOCK_ID_MAX + 1)


def resolve_lock_mode(lock_mode: LockModeT) -> tuple[LockModeT, int]:
    """Validate the lock mode name and resolve it to the DBMS_LOCK integer constant

    Raises:
        ValueError: if the mode is not one of ``NL``, ``SS``, ``SX``, ``S``, ``SSX``, ``X``
    """
    lock_mode_upper = lock_mode.upper().strip()
    if lock_mode_upper not in LOCK_MODES:
        raise ValueError(f"Invalid lock_mode: {lock_mode!r}. Must be one of: {', '.join(sorted(LOCK_MODES))}")
    return cast(LockModeT, lock_mode_upper), LOCK_MODES[lock_mode_upper]


class OracleSadLock(BaseSadLock[ConvertibleKT, ConnectionOrSessionT, int]):
    """Distributed lock implemented by Oracle DBMS_LOCK

    See Also:
        https://docs.oracle.com/en/database/oracle/oracle-database/19/arpls/DBMS_LOCK.html

    Tip:
        Oracle user locks are identified with the prefix "UL" and can be viewed
        in Enterprise Manager lock monitor or appropriate V$ views.

        Locks are automatically released when a session terminates.

        String keys are converted to integer IDs using blake2b hash, similar to
        PostgreSQL's advisory lock implementation.

    Lock Mode Compatibility Matrix:
    (Held Mode vs Get Mode: S=Success, F=Fail)

    ===== ========= ========= ======= ==== ===== ====
    Held\\Get  NL      SS      SX     S    SSX   X
    ===== ========= ========= ======= ==== ===== ====
    NL      S       S        S       S    S     S
    SS      S       S        S       S    S     F
    SX      S       S        S       F    F     F
    S       S       S        F       S    F     F
    SSX     S       S        F       F    F     F
    X       S       F        F       F    F     F
    ===== ========= ========= ======= ==== ===== ====
    """

    def __init__(
        self,
        connection_or_session: ConnectionOrSessionT,
        /,
        key: ConvertibleKT,
        *,
        contextual_timeout: float | None = None,
        convert: KeyConverterT[ConvertibleKT, int] | None = None,
        lock_mode: LockModeT = "X",
        release_on_commit: bool = False,
        **kwargs,
    ):
        """
        Args:
            connection_or_session: :attr:`.BaseSadLock.connection_or_session`
            key: Oracle lock identifier
                - When :class:`int`: used directly as lock ID (must be 0-1073741823)
                - When :class:`str`/:class:`bytes`: hashed to integer via blake2b
                - Other types are converted using default or custom converter

            contextual_timeout: Timeout(seconds) for Context Managers, see :class:`.BaseSadLock`

            convert: Custom function to convert key to int

            lock_mode: Lock mode to use
                - "X" (default): Exclusive mode - full exclusive access
                - "S": Shared mode - multiple readers
                - "SS": Sub-Shared - for aggregate objects
                - "SX": Sub-Exclusive (Row Exclusive)
                - "SSX": Shared Sub-Exclusive (Share Row Exclusive)
                - "NL": Null mode - no actual locking

            release_on_commit: Whether to release lock on commit/rollback
                - False (default): Lock held until explicit release or session ends
                - True: Lock released when transaction ends

            **kwargs: other named parameters pass to :class:`.BaseSadLock`
        """
        super().__init__(
            connection_or_session,
            key,
            contextual_timeout=contextual_timeout,
            convert=wrap_convert(convert, ensure_valid_id),
            **kwargs,
        )
        resolved_mode, lock_mode_int = resolve_lock_mode(lock_mode)
        self._lock_mode: LockModeT = resolved_mode
        self._lock_mode_int: int = lock_mode_int
        self._release_on_commit = bool(release_on_commit)

    @classmethod
    def default_convert(cls, key: ConvertibleKT) -> int:
        """Convert the key with Oracle's default converter and clamp it into the lock ID range"""
        return ensure_valid_id(convert_key(key))

    @property
    def lock_mode(self) -> LockModeT:
        """The lock mode being used"""
        return self._lock_mode

    @property
    def lock_mode_int(self) -> int:
        """The lock mode as integer (for DBMS_LOCK)"""
        return self._lock_mode_int

    @property
    def release_on_commit(self) -> bool:
        """Whether the lock is released on commit/rollback"""
        return self._release_on_commit

    @override
    def do_acquire(self, block: bool = True, timeout: float | None = None, *args, **kwargs) -> bool:
        """
        Acquire the lock using DBMS_LOCK.REQUEST.

        Returns:
            0: Success
            1: Timeout
            2: Deadlock
            3: Parameter error
            4: Already own lock
            5: Illegal lock ID
        """
        # Convert timeout to integer seconds
        if block:
            if timeout is None:
                timeout_sec = MAXWAIT  # Infinite wait
            elif timeout < 0:
                timeout_sec = 0
            elif timeout > MAXWAIT:
                timeout_sec = MAXWAIT
            else:
                timeout_sec = int(timeout)
        else:
            timeout_sec = 0  # No wait

        stmt = REQUEST.params(
            lock_id=self.actual_key,
            lockmode=self._lock_mode_int,
            timeout=timeout_sec,
            release_on_commit=int(self._release_on_commit),
        )

        ret_val = self.connection_or_session.execute(stmt).scalar_one()

        if ret_val == 0:
            return True  # Success
        elif ret_val == 1:
            return False  # Timeout
        elif ret_val == 2:
            raise SqlAlchemyDLockDatabaseError(f"Deadlock detected while acquiring lock {self.actual_key!r}")
        elif ret_val == 3:
            raise SqlAlchemyDLockDatabaseError(
                f"Parameter error for lock {self.actual_key!r} (mode={self._lock_mode}, timeout={timeout_sec})"
            )
        elif ret_val == 4:
            # Already own the lock - treat as success
            return True
        elif ret_val == 5:
            raise SqlAlchemyDLockDatabaseError(
                f"Illegal lock ID {self.actual_key}. Oracle lock IDs must be in range [0, 1073741823]."
            )
        else:
            raise SqlAlchemyDLockDatabaseError(f"DBMS_LOCK.REQUEST({self.actual_key!r}) returned unexpected value: {ret_val}")

    @override
    def do_release(self):
        """Release the lock using DBMS_LOCK.RELEASE.

        Returns:
            0: Success
            3: Parameter error
            4: Don't own lock
            5: Illegal lock ID
        """
        stmt = RELEASE.params(lock_id=self.actual_key)

        ret_val = self.connection_or_session.execute(stmt).scalar_one()

        if ret_val == 0:
            return  # Success
        elif ret_val == 3:
            raise SqlAlchemyDLockDatabaseError(f"Parameter error while releasing lock {self.actual_key!r}")
        elif ret_val == 4:
            raise SqlAlchemyDLockDatabaseError(f"The lock {self.actual_key!r} was not held by this session")
        elif ret_val == 5:
            raise SqlAlchemyDLockDatabaseError(
                f"Illegal lock ID {self.actual_key}. Oracle lock IDs must be in range [0, 1073741823]."
            )
        else:
            raise SqlAlchemyDLockDatabaseError(f"DBMS_LOCK.RELEASE({self.actual_key!r}) returned unexpected value: {ret_val}")


class OracleAsyncSadLock(BaseAsyncSadLock[ConvertibleKT, AsyncConnectionOrSessionT, int]):
    """Async IO version of :class:`.OracleSadLock`"""

    def __init__(
        self,
        connection_or_session: AsyncConnectionOrSessionT,
        /,
        key: ConvertibleKT,
        *,
        contextual_timeout: float | None = None,
        convert: KeyConverterT[ConvertibleKT, int] | None = None,
        lock_mode: LockModeT = "X",
        release_on_commit: bool = False,
        **kwargs,
    ):
        """
        Args:
            connection_or_session: :attr:`.BaseAsyncSadLock.connection_or_session`
            key: see :class:`.OracleSadLock`
            contextual_timeout: Timeout(seconds) for Context Managers, see :class:`.BaseAsyncSadLock`
            convert: see :class:`.OracleSadLock`
            lock_mode: see :class:`.OracleSadLock`
            release_on_commit: see :class:`.OracleSadLock`
            **kwargs: other named parameters pass to :class:`.BaseAsyncSadLock`
        """
        super().__init__(
            connection_or_session,
            key,
            contextual_timeout=contextual_timeout,
            convert=wrap_convert(convert, ensure_valid_id),
            **kwargs,
        )
        resolved_mode, lock_mode_int = resolve_lock_mode(lock_mode)
        self._lock_mode: LockModeT = resolved_mode
        self._lock_mode_int: int = lock_mode_int
        self._release_on_commit = bool(release_on_commit)

    @classmethod
    def default_convert(cls, key: ConvertibleKT) -> int:
        """Convert the key with Oracle's default converter and clamp it into the lock ID range"""
        return ensure_valid_id(convert_key(key))

    @property
    def lock_mode(self) -> LockModeT:
        """The lock mode being used"""
        return self._lock_mode

    @property
    def lock_mode_int(self) -> int:
        """The lock mode as integer (for DBMS_LOCK)"""
        return self._lock_mode_int

    @property
    def release_on_commit(self) -> bool:
        """Whether the lock is released on commit/rollback"""
        return self._release_on_commit

    @override
    async def do_acquire(self, block: bool = True, timeout: float | None = None, *args, **kwargs) -> bool:
        if block:
            if timeout is None:
                timeout_sec = MAXWAIT
            elif timeout < 0:
                timeout_sec = 0
            elif timeout > MAXWAIT:
                timeout_sec = MAXWAIT
            else:
                timeout_sec = int(timeout)
        else:
            timeout_sec = 0

        stmt = REQUEST.params(
            lock_id=self.actual_key,
            lockmode=self._lock_mode_int,
            timeout=timeout_sec,
            release_on_commit=int(self._release_on_commit),
        )

        ret_val = (await self.connection_or_session.execute(stmt)).scalar_one()

        if ret_val == 0:
            return True
        elif ret_val == 1:
            return False
        elif ret_val == 2:
            raise SqlAlchemyDLockDatabaseError(f"Deadlock detected while acquiring lock {self.actual_key!r}")
        elif ret_val == 3:
            raise SqlAlchemyDLockDatabaseError(
                f"Parameter error for lock {self.actual_key!r} (mode={self._lock_mode}, timeout={timeout_sec})"
            )
        elif ret_val == 4:
            return True
        elif ret_val == 5:
            raise SqlAlchemyDLockDatabaseError(
                f"Illegal lock ID {self.actual_key}. Oracle lock IDs must be in range [0, 1073741823]."
            )
        else:
            raise SqlAlchemyDLockDatabaseError(f"DBMS_LOCK.REQUEST({self.actual_key!r}) returned unexpected value: {ret_val}")

    @override
    async def do_release(self):
        stmt = RELEASE.params(lock_id=self.actual_key)

        ret_val = (await self.connection_or_session.execute(stmt)).scalar_one()

        if ret_val == 0:
            return
        elif ret_val == 3:
            raise SqlAlchemyDLockDatabaseError(f"Parameter error while releasing lock {self.actual_key!r}")
        elif ret_val == 4:
            raise SqlAlchemyDLockDatabaseError(f"The lock {self.actual_key!r} was not held by this session")
        elif ret_val == 5:
            raise SqlAlchemyDLockDatabaseError(
                f"Illegal lock ID {self.actual_key}. Oracle lock IDs must be in range [0, 1073741823]."
            )
        else:
            raise SqlAlchemyDLockDatabaseError(f"DBMS_LOCK.RELEASE({self.actual_key!r}) returned unexpected value: {ret_val}")
