import asyncio
import sys
from hashlib import blake2b
from time import sleep, time
from warnings import catch_warnings, warn

if sys.version_info < (3, 12):  # pragma: no cover
    from typing_extensions import override
else:  # pragma: no cover
    from typing import override

from sqlalchemy.sql.elements import TextClause

from ..exceptions import SqlAlchemyDLockDatabaseError
from ..statement.postgresql import (
    LOCK,
    LOCK_SHARED,
    LOCK_XACT,
    LOCK_XACT_SHARED,
    SLEEP_INTERVAL_DEFAULT,
    SLEEP_INTERVAL_MIN,
    TRY_LOCK,
    TRY_LOCK_SHARED,
    TRY_LOCK_XACT,
    TRY_LOCK_XACT_SHARED,
    UNLOCK,
    UNLOCK_SHARED,
)
from ..typing import AsyncConnectionOrSessionT, ConnectionOrSessionT, KeyConverterT
from .base import BaseAsyncSadLock, BaseSadLock, wrap_convert

ConvertibleKT = bytes | bytearray | memoryview | str | int | float


def ensure_int64(i: int) -> int:
    """ensure the integer in PostgreSQL advisory lock's range (Signed INT64)

    * max of signed int64: ``2**63-1`` (``+0x7FFF_FFFF_FFFF_FFFF``)
    * min of signed int64: ``-2**63`` (``-0x8000_0000_0000_0000``)

    Returns:
        Signed int64 key
    """
    ## no force convert UINT greater than 2**63-1 to SINT
    # if i > 0x7FFF_FFFF_FFFF_FFFF:
    #     return int.from_bytes(i.to_bytes(8, byteorder, signed=False), byteorder, signed=True)
    if not isinstance(i, int):
        raise TypeError(f"int type expected, but actual type is {type(i).__name__}")
    if i > 0x7FFF_FFFF_FFFF_FFFF:
        raise OverflowError("int too big")
    if i < -0x8000_0000_0000_0000:
        raise OverflowError("int too small")
    return i


def convert_key(k: ConvertibleKT) -> int:
    """The default key converter for PostgreSQL advisory lock

    Integers are used as-is, other supported types are hashed by :func:`hashlib.blake2b`.
    The signed INT64 range is enforced afterwards by :func:`.ensure_int64`.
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
    else:
        raise TypeError(type(k).__name__)
    return int.from_bytes(blake2b(d, digest_size=8).digest(), sys.byteorder, signed=True)


class PostgresqlSadLock(BaseSadLock[ConvertibleKT, ConnectionOrSessionT, int]):
    """A distributed lock implemented by PostgreSQL advisory lock

    See also:
        https://www.postgresql.org/docs/current/explicit-locking.html#ADVISORY-LOCKS

    Tip:
        Locks can be either shared or exclusive: a shared lock does not conflict with other shared locks on the same resource, only with exclusive locks.
        Locks can be taken at session level (so that they are held until released or the session ends) or at transaction level (so that they are held until the current transaction ends; there is no provision for manual release).
        Multiple session-level lock requests stack, so that if the same resource identifier is locked three times there must then be three unlock requests to release the resource in advance of session end.
    """

    def __init__(
        self,
        connection_or_session: ConnectionOrSessionT,
        /,
        key: ConvertibleKT,
        *,
        contextual_timeout: float | None = None,
        convert: KeyConverterT[ConvertibleKT, int] | None = None,
        shared: bool = False,
        xact: bool = False,
        **kwargs,
    ):
        """
        Args:
            connection_or_session: see :attr:`.BaseSadLock.connection_or_session`
            key: PostgreSQL advisory lock requires the key given by ``INT64``.

                * When ``key`` is :class:`int`, the constructor tries to ensure it to be ``INT64``.
                  :class:`OverflowError` is raised if too big or too small for that.

                * When ``key`` is :class:`str` or :class:`bytes` or alike, the constructor calculates its checksum by :func:`hashlib.blake2b`, and takes the hash result integer value as actual key.

                * Or you can specify a ``convert`` function to that argument::

                    def convert(val: Any) -> int:
                        int64_key: int = do_sth(val)
                        return int64_key

            contextual_timeout: Timeout(seconds) for Context Managers, see :class:`.BaseSadLock`
            convert: Custom function to covert ``key`` to required data type.
            shared: :attr:`.shared`
            xact: :attr:`.xact`
            **kwargs: other named parameters pass to :class:`.BaseSadLock`
        """
        super().__init__(
            connection_or_session,
            key,
            contextual_timeout=contextual_timeout,
            convert=wrap_convert(convert, ensure_int64),
            **kwargs,
        )
        self._shared = bool(shared)
        self._xact = bool(xact)
        self._stmt_unlock: TextClause | None = None
        if not shared and not xact:
            self._stmt_lock = LOCK.params(key=self.actual_key)
            self._stmt_try_lock = TRY_LOCK.params(key=self.actual_key)
            self._stmt_unlock = UNLOCK.params(key=self.actual_key)
        elif shared and not xact:
            self._stmt_lock = LOCK_SHARED.params(key=self.actual_key)
            self._stmt_try_lock = TRY_LOCK_SHARED.params(key=self.actual_key)
            self._stmt_unlock = UNLOCK_SHARED.params(key=self.actual_key)
        elif not shared and xact:
            self._stmt_lock = LOCK_XACT.params(key=self.actual_key)
            self._stmt_try_lock = TRY_LOCK_XACT.params(key=self.actual_key)
        else:
            self._stmt_lock = LOCK_XACT_SHARED.params(key=self.actual_key)
            self._stmt_try_lock = TRY_LOCK_XACT_SHARED.params(key=self.actual_key)

    @classmethod
    def default_convert(cls, key: ConvertibleKT) -> int:
        """Convert the key with PostgreSQL's default converter and enforce the signed INT64 range"""
        return ensure_int64(convert_key(key))

    @property
    def shared(self) -> bool:
        """Is the advisory lock shared or exclusive"""
        return self._shared

    @property
    def xact(self) -> bool:
        """Is the advisory lock transaction level or session level"""
        return self._xact

    @override
    def do_acquire(
        self,
        block: bool = True,
        timeout: float | None = None,
        interval: float | None = None,
        *args,
        **kwargs,
    ) -> bool:
        """
        See Also:
            :meth:`.BaseSadLock.acquire`

        Attention:
            PostgreSQL's advisory lock has no timeout mechanism in itself.
            When ``timeout`` is a non-negative number, we simulate it by **looping** and **sleeping**.

            The ``interval`` argument specifies the sleep seconds(``1`` by default).

            That is:
                The actual timeout won't be precise when ``interval`` is big;
                while small ``interval`` will cause high CPU usage and frequent SQL execution.
        """
        if block:
            if timeout is None:
                # None: set the timeout period to infinite.
                self.connection_or_session.execute(self._stmt_lock).all()
                return True
            else:
                # negative value for `timeout` are equivalent to a `timeout` of zero.
                timeout = max(timeout, 0)
                interval = SLEEP_INTERVAL_DEFAULT if interval is None else interval
                if interval < SLEEP_INTERVAL_MIN:  # pragma: no cover
                    raise ValueError("interval too small")
                ts_begin = time()
                while True:
                    ret_val = self.connection_or_session.execute(self._stmt_try_lock).scalar_one()
                    if ret_val:  # succeed
                        return True
                    if time() - ts_begin > timeout:  # expired
                        return False
                    sleep(interval)
        else:
            # This will either obtain the lock immediately and return true,
            # or return false without waiting if the lock cannot be acquired immediately.
            ret_val = self.connection_or_session.execute(self._stmt_try_lock).scalar_one()
            return bool(ret_val)

    @override
    def do_release(self):
        if self._stmt_unlock is None:
            warn(
                "PostgreSQL transaction level advisory locks are held until the current transaction ends; "
                "there is no provision for manual release.",
                RuntimeWarning,
            )
            return
        ret_val = self.connection_or_session.execute(self._stmt_unlock).scalar_one()
        if not ret_val:  # pragma: no cover
            raise SqlAlchemyDLockDatabaseError(f"The advisory lock {self.actual_key!r} was not held.")

    # Force override close, and disable transaction level advisory locks warning it the method
    def close(self):  # type: ignore
        if self.locked:
            if sys.version_info < (3, 11):
                with catch_warnings():
                    return self.release()
            else:
                with catch_warnings(category=RuntimeWarning):
                    return self.release()


class PostgresqlAsyncSadLock(BaseAsyncSadLock[ConvertibleKT, AsyncConnectionOrSessionT, int]):
    """Async IO version of :class:`.PostgresqlSadLock`"""

    def __init__(
        self,
        connection_or_session: AsyncConnectionOrSessionT,
        /,
        key: ConvertibleKT,
        *,
        contextual_timeout: float | None = None,
        convert: KeyConverterT[ConvertibleKT, int] | None = None,
        shared: bool = False,
        xact: bool = False,
        **kwargs,
    ):
        """
        Args:
            connection_or_session: see :attr:`.BaseAsyncSadLock.connection_or_session`
            key: see :class:`.PostgresqlSadLock`
            contextual_timeout: Timeout(seconds) for Context Managers, see :class:`.BaseAsyncSadLock`
            convert: see :class:`.PostgresqlSadLock`
            shared: :attr:`.shared`
            xact: :attr:`.xact`
            **kwargs: other named parameters pass to :class:`.BaseAsyncSadLock`
        """
        super().__init__(
            connection_or_session,
            key,
            contextual_timeout=contextual_timeout,
            convert=wrap_convert(convert, ensure_int64),
            **kwargs,
        )
        self._shared = bool(shared)
        self._xact = bool(xact)
        self._stmt_unlock: TextClause | None = None
        if not shared and not xact:
            self._stmt_lock = LOCK.params(key=self.actual_key)
            self._stmt_try_lock = TRY_LOCK.params(key=self.actual_key)
            self._stmt_unlock = UNLOCK.params(key=self.actual_key)
        elif shared and not xact:
            self._stmt_lock = LOCK_SHARED.params(key=self.actual_key)
            self._stmt_try_lock = TRY_LOCK_SHARED.params(key=self.actual_key)
            self._stmt_unlock = UNLOCK_SHARED.params(key=self.actual_key)
        elif not shared and xact:
            self._stmt_lock = LOCK_XACT.params(key=self.actual_key)
            self._stmt_try_lock = TRY_LOCK_XACT.params(key=self.actual_key)
        else:
            self._stmt_lock = LOCK_XACT_SHARED.params(key=self.actual_key)
            self._stmt_try_lock = TRY_LOCK_XACT_SHARED.params(key=self.actual_key)

    @classmethod
    def default_convert(cls, key: ConvertibleKT) -> int:
        """Convert the key with PostgreSQL's default converter and enforce the signed INT64 range"""
        return ensure_int64(convert_key(key))

    @property
    def shared(self) -> bool:
        """Is the advisory lock shared or exclusive"""
        return self._shared

    @property
    def xact(self) -> bool:
        """Is the advisory lock transaction level or session level"""
        return self._xact

    @override
    async def do_acquire(
        self,
        block: bool = True,
        timeout: float | None = None,
        interval: float | None = None,
        *args,
        **kwargs,
    ) -> bool:
        if block:
            if timeout is None:
                # None: set the timeout period to infinite.
                _ = (await self.connection_or_session.execute(self._stmt_lock)).all()
                return True
            else:
                # negative value for `timeout` are equivalent to a `timeout` of zero.
                timeout = max(timeout, 0)
                interval = SLEEP_INTERVAL_DEFAULT if interval is None else interval
                if interval < SLEEP_INTERVAL_MIN:  # pragma: no cover
                    raise ValueError("interval too small")
                ts_begin = time()
                while True:
                    ret_val = (await self.connection_or_session.execute(self._stmt_try_lock)).scalar_one()
                    if ret_val:  # succeed
                        return True
                    if time() - ts_begin > timeout:  # expired
                        return False
                    await asyncio.sleep(interval)
        else:
            # This will either obtain the lock immediately and return true,
            # or return false without waiting if the lock cannot be acquired immediately.
            ret_val = (await self.connection_or_session.execute(self._stmt_try_lock)).scalar_one()
            return bool(ret_val)

    @override
    async def do_release(self):
        if self._stmt_unlock is None:
            warn(
                "PostgreSQL transaction level advisory locks are held until the current transaction ends; "
                "there is no provision for manual release.",
                RuntimeWarning,
            )
            return
        ret_val = (await self.connection_or_session.execute(self._stmt_unlock)).scalar_one()
        if not ret_val:  # pragma: no cover
            raise SqlAlchemyDLockDatabaseError(f"The advisory lock {self.actual_key!r} was not held.")
