import sys

if sys.version_info < (3, 12):  # pragma: no cover
    from typing_extensions import override
else:  # pragma: no cover
    from typing import override

from ..exceptions import SqlAlchemyDLockDatabaseError
from ..statement.mysql import LOCK, UNLOCK
from ..typing import AsyncConnectionOrSessionT, ConnectionOrSessionT, KeyConverterT
from .base import BaseAsyncSadLock, BaseSadLock, wrap_convert

MYSQL_LOCK_NAME_MAX_LENGTH = 64

ConvertibleKT = bytes | bytearray | memoryview | str | int | float


def convert_key(k: ConvertibleKT) -> str:
    """The default key converter for MySQL named lock

    Only the type conversion; :func:`.validate_key` enforces MySQL's lock-name rules.

    Raises:
        TypeError: if the type is not supported
    """
    if isinstance(k, str):
        return k
    if isinstance(k, (int, float)):
        return str(k)
    if isinstance(k, (bytes, bytearray)):
        return k.decode()
    if isinstance(k, memoryview):
        return k.tobytes().decode()
    raise TypeError(type(k).__name__)


def validate_key(actual_key: str) -> str:
    """Enforce MySQL's lock-name rules on a converted key

    Raises:
        TypeError: if the value is not a :class:`str`
        ValueError: if it exceeds ``MYSQL_LOCK_NAME_MAX_LENGTH`` characters
    """
    if not isinstance(actual_key, str):
        raise TypeError("MySQL named lock requires the key given by string")
    if len(actual_key) > MYSQL_LOCK_NAME_MAX_LENGTH:
        raise ValueError(f"MySQL enforces a maximum length on lock names of {MYSQL_LOCK_NAME_MAX_LENGTH} characters.")
    return actual_key


class MysqlSadLock(BaseSadLock[ConvertibleKT, ConnectionOrSessionT, str]):
    """A distributed lock implemented by MySQL named-lock

    See Also:
        https://dev.mysql.com/doc/refman/8.0/en/locking-functions.html

    Caution:
        To MySQL locking function, it is even possible for a given session to acquire multiple locks for the same name.
        Other sessions cannot acquire a lock with that name until the acquiring session releases all its locks for the name.
        When perform multiple :meth:`.acquire` for a key on the **same** SQLAlchemy connection, latter :meth:`.acquire` will success immediately no wait and never block, it causes cascade lock instead!
    """

    def __init__(
        self,
        connection_or_session: ConnectionOrSessionT,
        /,
        key: ConvertibleKT,
        *,
        contextual_timeout: float | None = None,
        convert: KeyConverterT[ConvertibleKT, str] | None = None,
        **kwargs,
    ):
        """
        Args:
            connection_or_session: :attr:`.BaseSadLock.connection_or_session`
            key: MySQL named lock requires the key given by string.

                If ``key`` is not a :class:`str`:

                - When :class:`bytes` or alike, it is decoded with default encoding::

                    key = key.decode()

                - Otherwise it is force converted to :class:`str`::

                    key = str(key)

                - Or you can specify a ``convert`` function to that argument

            contextual_timeout: Timeout(seconds) for Context Managers, see :class:`.BaseSadLock`

            convert: Custom function to covert ``key`` to required data type.

                Example:
                    ::

                        def convert(value) -> str:
                            # get a string key by `value`
                            return the_string_covert_from_value

            **kwargs: other named parameters pass to :class:`.BaseSadLock`
        """
        super().__init__(
            connection_or_session,
            key,
            contextual_timeout=contextual_timeout,
            convert=wrap_convert(convert, validate_key),
            **kwargs,
        )

    @classmethod
    def default_convert(cls, key: ConvertibleKT) -> str:
        """Convert the key with MySQL's default converter and enforce its lock-name rules"""
        return validate_key(convert_key(key))

    @override
    def do_acquire(self, block: bool = True, timeout: float | None = None, *args, **kwargs) -> bool:
        if block:
            # None: set the timeout period to infinite.
            if timeout is None:
                timeout = -1
            # negative value for `timeout` are equivalent to a `timeout` of zero
            elif timeout < 0:
                timeout = 0
        else:
            timeout = 0
        stmt = LOCK.params(str=self.actual_key, timeout=timeout)
        ret_val = self.connection_or_session.execute(stmt).scalar_one()
        if ret_val == 1:
            return True
        elif ret_val == 0:
            return False  # 直到超时也没有成功锁定
        elif ret_val is None:  # pragma: no cover
            raise SqlAlchemyDLockDatabaseError(f"An error occurred while attempting to obtain the lock {self.actual_key!r}")
        else:  # pragma: no cover
            raise SqlAlchemyDLockDatabaseError(f"GET_LOCK({self.actual_key!r}, {timeout}) returns {ret_val}")

    @override
    def do_release(self):
        stmt = UNLOCK.params(str=self.actual_key)
        ret_val = self.connection_or_session.execute(stmt).scalar_one()
        if ret_val == 1:
            return
        elif ret_val == 0:
            raise SqlAlchemyDLockDatabaseError(
                f"The named lock {self.actual_key!r} was not established by this thread, and the lock is not released."
            )
        elif ret_val is None:
            raise SqlAlchemyDLockDatabaseError(
                f"The named lock {self.actual_key!r} did not exist, "
                "was never obtained by a call to GET_LOCK(), "
                "or has previously been released."
            )
        else:  # pragma: no cover
            raise SqlAlchemyDLockDatabaseError(f"RELEASE_LOCK({self.actual_key!r}) returns {ret_val}")


class MysqlAsyncSadLock(BaseAsyncSadLock[ConvertibleKT, AsyncConnectionOrSessionT, str]):
    """Async IO version of :class:`.MysqlSadLock`"""

    def __init__(
        self,
        connection_or_session: AsyncConnectionOrSessionT,
        /,
        key: ConvertibleKT,
        *,
        contextual_timeout: float | None = None,
        convert: KeyConverterT[ConvertibleKT, str] | None = None,
        **kwargs,
    ):
        """
        Args:
            connection_or_session: :attr:`.BaseAsyncSadLock.connection_or_session`
            key: see :class:`.MysqlSadLock`
            contextual_timeout: Timeout(seconds) for Context Managers, see :class:`.BaseAsyncSadLock`
            convert: see :class:`.MysqlSadLock`
            **kwargs: other named parameters pass to :class:`.BaseAsyncSadLock`
        """
        super().__init__(
            connection_or_session,
            key,
            contextual_timeout=contextual_timeout,
            convert=wrap_convert(convert, validate_key),
            **kwargs,
        )

    @classmethod
    def default_convert(cls, key: ConvertibleKT) -> str:
        """Convert the key with MySQL's default converter and enforce its lock-name rules"""
        return validate_key(convert_key(key))

    @override
    async def do_acquire(self, block: bool = True, timeout: float | None = None, *args, **kwargs) -> bool:
        if block:
            # None: set the timeout period to infinite.
            if timeout is None:
                timeout = -1
            # negative value for `timeout` are equivalent to a `timeout` of zero
            elif timeout < 0:
                timeout = 0
        else:
            timeout = 0
        stmt = LOCK.params(str=self.actual_key, timeout=timeout)
        ret_val = (await self.connection_or_session.execute(stmt)).scalar_one()
        if ret_val == 1:
            return True
        elif ret_val == 0:
            return False  # 直到超时也没有成功锁定
        elif ret_val is None:  # pragma: no cover
            raise SqlAlchemyDLockDatabaseError(f"An error occurred while attempting to obtain the lock {self.actual_key!r}")
        else:  # pragma: no cover
            raise SqlAlchemyDLockDatabaseError(f"GET_LOCK({self.actual_key!r}, {timeout}) returns {ret_val}")

    @override
    async def do_release(self):
        stmt = UNLOCK.params(str=self.actual_key)
        ret_val = (await self.connection_or_session.execute(stmt)).scalar_one()
        if ret_val == 1:
            return
        elif ret_val == 0:
            raise SqlAlchemyDLockDatabaseError(
                f"The named lock {self.actual_key!r} was not established by this thread, and the lock is not released."
            )
        elif ret_val is None:
            raise SqlAlchemyDLockDatabaseError(
                f"The named lock {self.actual_key!r} did not exist, "
                "was never obtained by a call to GET_LOCK(), "
                "or has previously been released."
            )
        else:  # pragma: no cover
            raise SqlAlchemyDLockDatabaseError(f"RELEASE_LOCK({self.actual_key!r}) returns {ret_val}")
