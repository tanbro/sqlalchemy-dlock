import sys
from abc import ABC, abstractmethod
from collections.abc import Callable
from threading import local
from typing import Generic, TypeVar, final

if sys.version_info >= (3, 11):  # pragma: no cover
    from typing import Self
else:  # pragma: no cover
    from typing_extensions import Self

from ..typing import ActualKeyTV, AsyncConnectionOrSessionT, ConnectionOrSessionT, KeyConverterT, KeyTV

ConnectionTV = TypeVar("ConnectionTV", bound=ConnectionOrSessionT)
AsyncConnectionTV = TypeVar("AsyncConnectionTV", bound=AsyncConnectionOrSessionT)


def wrap_convert(
    convert: KeyConverterT[KeyTV, ActualKeyTV] | None,
    validate: Callable[[ActualKeyTV], ActualKeyTV],
) -> KeyConverterT[KeyTV, ActualKeyTV] | None:
    """Wrap a caller-supplied converter so the backend's validation covers its result too

    :data:`None` is passed through untouched, leaving :meth:`.BaseSadLock.default_convert` in charge.
    """
    if convert is None:
        return None
    return lambda key: validate(convert(key))


class BaseSadLock(ABC, local, Generic[KeyTV, ConnectionTV, ActualKeyTV]):
    """Base class of database lock implementation

    Note:
        * It's Thread-Local (:class:`threading.local`)
        * It's an abstract class, do not manual instantiate

    The :meth:`acquire` and :meth:`release` methods can be used as context managers for a :keyword:`with` statement.
    :meth:`acquire` will be called when the block is entered, and :meth:`release` will be called when the block is exited.
    Hence, the following snippet::

        with some_lock:
            # do something...
            pass

    is equivalent to::

        some_lock.acquire()
        try:
            # do something...
            pass
        finally:
            some_lock.release()

    Note:
        A :exc:`TimeoutError` will be thrown if acquire timeout in :keyword:`with` statement.
    """

    def __init__(
        self,
        connection_or_session: ConnectionTV,
        /,
        key: KeyTV,
        *,
        contextual_timeout: float | None = None,
        convert: KeyConverterT[KeyTV, ActualKeyTV] | None = None,
        **kwargs,
    ):
        """
        Args:

            connection_or_session: Connection or Session object SQL locking functions will be invoked on it

            key: ID or name of the SQL locking function

            contextual_timeout: Timeout(seconds) for Context Managers.

                When called in a :keyword:`with` statement, the new created lock object will pass it to ``timeout`` argument of :meth:`.BaseSadLock.acquire`.

                Attention:
                    **ONLY** affects :keyword:`with` statements.

                Example:
                    ::

                        try:
                            with create_sadlock(conn, k, contextual_timeout=5) as lck:
                                # do something...
                                pass
                        except TimeoutError:
                            # can not acquire after 5 seconds
                            pass

                Note:
                    The default value of `timeout` is still :data:`None`, when invoking :meth:`.acquire`

            convert: Function converting ``key`` to :attr:`.actual_key`.

                When omitted, :meth:`.default_convert` of the concrete class is used.
                The conversion happens once, here during construction.
        """
        self._acquired = False
        self._connection_or_session = connection_or_session
        self._key = key
        self._convert = self.default_convert if convert is None else convert
        self._actual_key = self._convert(key)
        self._contextual_timeout = contextual_timeout

    @classmethod
    def default_convert(cls, key: KeyTV) -> ActualKeyTV:
        """The default key converter of the concrete lock class

        Concrete implementations override it with whatever suits the backend (a module-level function,
        an inline body, ...), or resolve ``convert`` themselves in :meth:`.__init__`.
        """
        raise NotImplementedError

    @final
    def __enter__(self) -> Self:
        if self._contextual_timeout is None:  # timeout period is infinite
            self.acquire()
        elif not self.acquire(timeout=self._contextual_timeout):  # the timeout period has elapsed and not acquired
            raise TimeoutError()
        return self

    @final
    def __exit__(self, exc_type, exc_value, exc_tb):
        self.close()

    @final
    def __str__(self) -> str:
        return "<{} {} actual_key={} at 0x{:x}>".format(
            "locked" if self._acquired else "unlocked",
            self.__class__.__name__,
            self._actual_key,
            id(self),
        )

    @final
    @property
    def connection_or_session(self) -> ConnectionTV:
        """Connection or Session object SQL locking functions will be invoked on it

        It returns ``connection_or_session`` parameter of the class's constructor.
        """
        return self._connection_or_session

    @final
    @property
    def key(self) -> KeyTV:
        """The key given by the user

        It returns ``key`` parameter of the class's constructor.
        """
        return self._key

    @final
    @property
    def convert(self) -> KeyConverterT[KeyTV, ActualKeyTV]:
        """The effective function converting :attr:`.key` to :attr:`.actual_key`

        Concrete implementations resolve the caller's ``convert`` argument (or their own default
        converter) and pass the effective callable to the base constructor.
        """
        return self._convert

    @property
    def actual_key(self) -> ActualKeyTV:
        """The backend-specific key used by the database lock function.

        It is :attr:`.convert` applied to :attr:`.key`, computed once during construction,
        and may therefore differ from ``key``.
        """
        return self._actual_key

    @final
    @property
    def locked(self) -> bool:
        """locked/unlocked state property

        :data:`True` if the lock is acquired, else :data:`False`
        """
        return self._acquired

    @final
    def acquire(self, block: bool = True, timeout: float | None = None, *args, **kwargs) -> bool:
        """Acquire the lock in blocking or non-blocking mode.

        The implementation (:meth:`do_acquire`) should provide the following behavior:

        * When ``block`` is :data:`True` (the default), the method blocks until the lock is in an unlocked state,
          then sets it to locked and returns :data:`True`.

        * When ``block`` is :data:`False`, the method call is non-blocking.
          If the lock is currently locked, it returns :data:`False`; otherwise, it sets the lock to locked state and returns :data:`True`.

        * When invoked with a positive floating-point value for ``timeout``, it blocks for at most the specified number
          of seconds until the lock can be acquired.

        * Invocations with a negative ``timeout`` value are equivalent to a ``timeout`` of zero.

        * When ``timeout`` is ``None`` (the default), the timeout period is infinite.
          The ``timeout`` parameter has no effect when ``block`` is :data:`False` and is thus ignored.

        * Returns :data:`True` if the lock has been acquired or :data:`False` if the timeout period has elapsed.
        """
        if self._acquired:
            raise ValueError("invoked on a locked lock")
        self._acquired = self.do_acquire(block, timeout, *args, **kwargs)
        return self._acquired

    @abstractmethod
    def do_acquire(self, block: bool = True, timeout: float | None = None, *args, **kwargs) -> bool:
        pass

    @final
    def release(self, *args, **kwargs):
        """Release the lock.

        Since the class is thread-local, this method cannot be called from another thread or process,
        nor can it be called from another connection.
        (Although PostgreSQL's shared advisory lock supports this).

        The implementation (:meth:`do_release`) should provide the following behavior:

        * Reset the lock to unlocked state and return when the lock is currently locked.
        * Allow exactly one of any other threads blocked waiting for the lock to become unlocked to proceed.
        * Raise a :class:`ValueError` when invoked on an unlocked lock.
        * Not return a value.
        """
        if not self._acquired:
            raise ValueError("invoked on an unlocked lock")
        self.do_release(*args, **kwargs)
        self._acquired = False

    @abstractmethod
    def do_release(self, *args, **kwargs):
        pass

    @final
    def close(self, *args, **kwargs):
        """Same as :meth:`release`

        Except that the :class:`ValueError` is **NOT** raised when invoked on an unlocked lock.

        An invocation of this method is equivalent to::

            if not some_lock.locked:
                some_lock.release()

        This method maybe useful together with :func:`contextlib.closing`, when we need a :keyword:`with` statement, but don't want it to acquire at the beginning of the block.

        Example:
            ::

                # ...

                from contextlib import closing
                from sqlalchemy_dlock import create_sadlock

                # ...

                with closing(create_sadlock(some_connection, some_key)) as lock:
                    # will **NOT** acquire at the begin of with-block
                    assert not lock.locked
                    # ...
                    # lock when need
                    lock.acquire()
                    assert lock.locked
                    # ...

                # `close` will be called at the end with-block
                assert not lock.locked
        """
        if self._acquired:
            self.release(*args, **kwargs)


class BaseAsyncSadLock(ABC, local, Generic[KeyTV, AsyncConnectionTV, ActualKeyTV]):
    """Async version of :class:`.BaseSadLock`"""

    def __init__(
        self,
        connection_or_session: AsyncConnectionTV,
        /,
        key: KeyTV,
        *,
        contextual_timeout: float | None = None,
        convert: KeyConverterT[KeyTV, ActualKeyTV] | None = None,
        **kwargs,
    ):
        self._acquired = False
        self._connection_or_session = connection_or_session
        self._key = key
        self._convert = self.default_convert if convert is None else convert
        self._actual_key = self._convert(key)
        self._contextual_timeout = contextual_timeout

    @classmethod
    def default_convert(cls, key: KeyTV) -> ActualKeyTV:
        """The default key converter of the concrete async lock class

        See :meth:`.BaseSadLock.default_convert`.
        """
        raise NotImplementedError

    @final
    async def __aenter__(self) -> Self:
        if self._contextual_timeout is None:
            await self.acquire()
        elif not await self.acquire(timeout=self._contextual_timeout):
            # the timeout period has elapsed and not acquired
            raise TimeoutError()
        return self

    @final
    async def __aexit__(self, exc_type, exc_value, exc_tb):
        await self.aclose()

    @final
    def __str__(self):
        return "<{} {} actual_key={} at 0x{:x}>".format(
            "locked" if self._acquired else "unlocked",
            self.__class__.__name__,
            self._actual_key,
            id(self),
        )

    @final
    @property
    def connection_or_session(self) -> AsyncConnectionTV:
        return self._connection_or_session

    @final
    @property
    def key(self) -> KeyTV:
        """The key given by the user"""
        return self._key

    @final
    @property
    def convert(self) -> KeyConverterT[KeyTV, ActualKeyTV]:
        """The effective function converting :attr:`.key` to :attr:`.actual_key`"""
        return self._convert

    @property
    def actual_key(self) -> ActualKeyTV:
        """The backend-specific key used by the database lock function."""
        return self._actual_key

    @final
    @property
    def locked(self) -> bool:
        return self._acquired

    @final
    async def acquire(self, block: bool = True, timeout: float | None = None, *args, **kwargs) -> bool:
        if self._acquired:
            raise ValueError("invoked on a locked lock")
        self._acquired = await self.do_acquire(block, timeout, *args, **kwargs)
        return self._acquired

    @abstractmethod
    async def do_acquire(self, block: bool = True, timeout: float | None = None, *args, **kwargs) -> bool:
        pass

    @final
    async def release(self, *args, **kwargs):
        if not self._acquired:
            raise ValueError("invoked on an unlocked lock")
        await self.do_release(*args, **kwargs)
        self._acquired = False

    @abstractmethod
    async def do_release(self, *args, **kwargs):
        pass

    @final
    async def aclose(self, *args, **kwargs):
        """Async close method for compatibility with :func:`contextlib.aclosing` (Python 3.10+).

        Example::

            from contextlib import aclosing

            async with aclosing(create_async_sadlock(some_connection, some_key)) as lock:
                # will **NOT** acquire at the begin of with-block
                assert not lock.locked
                # ...
                # lock when need
                await lock.acquire()
                assert lock.locked
                # ...

            # `aclose` will be called at the end with-block
            assert not lock.locked

        .. versionadded:: 0.8.1
        """
        if self._acquired:
            await self.release(*args, **kwargs)
