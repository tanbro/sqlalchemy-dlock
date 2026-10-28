"""Backend-independent lock contract tests.

These exercise the base-class key contract without touching a database: the connection/session
object is only stored, never used, until ``acquire()`` / ``release()`` is invoked.
"""

from unittest import TestCase

from sqlalchemy_dlock.lock.base import BaseAsyncSadLock, BaseSadLock
from sqlalchemy_dlock.lock.mssql import MssqlAsyncSadLock, MssqlSadLock
from sqlalchemy_dlock.lock.mysql import MYSQL_LOCK_NAME_MAX_LENGTH, MysqlAsyncSadLock, MysqlSadLock
from sqlalchemy_dlock.lock.oracle import ORACLE_LOCK_ID_MAX, OracleAsyncSadLock, OracleSadLock
from sqlalchemy_dlock.lock.postgresql import PostgresqlAsyncSadLock, PostgresqlSadLock

CONNECTION = object()

SYNC_CLASSES = (MysqlSadLock, PostgresqlSadLock, MssqlSadLock, OracleSadLock)
ASYNC_CLASSES = (MysqlAsyncSadLock, PostgresqlAsyncSadLock, MssqlAsyncSadLock, OracleAsyncSadLock)


class CountingConverter:
    """Converter recording every call, to assert conversion happens exactly once"""

    def __init__(self, value):
        self.value = value
        self.calls = []

    def __call__(self, key):
        self.calls.append(key)
        return self.value


class KeyContractTestCase(TestCase):
    def test_no_mixin_in_hierarchy(self):
        """Concrete locks inherit exactly one base; the old per-database mix-ins are gone"""
        for class_ in SYNC_CLASSES:
            self.assertEqual(class_.__mro__[:3], (class_, BaseSadLock, BaseSadLock.__mro__[1]))
        for class_ in ASYNC_CLASSES:
            self.assertEqual(class_.__mro__[:3], (class_, BaseAsyncSadLock, BaseAsyncSadLock.__mro__[1]))

    def test_key_and_convert_are_reported(self):
        for class_ in SYNC_CLASSES + ASYNC_CLASSES:
            with self.subTest(class_=class_.__name__):
                lock = class_(CONNECTION, "abc")
                self.assertEqual(lock.key, "abc")
                self.assertTrue(callable(lock.convert))
                self.assertEqual(lock.convert(lock.key), lock.actual_key)

    def test_convert_is_applied_once_during_construction(self):
        # the effective converter runs in __init__, not on every actual_key access
        string_backends = (MysqlSadLock, MysqlAsyncSadLock, MssqlSadLock, MssqlAsyncSadLock)
        for class_ in SYNC_CLASSES + ASYNC_CLASSES:
            value = "converted" if class_ in string_backends else 7
            with self.subTest(class_=class_.__name__):
                converter = CountingConverter(value)
                lock = class_(CONNECTION, "abc", convert=converter)
                self.assertEqual(len(converter.calls), 1)
                for _ in range(3):
                    self.assertEqual(lock.actual_key, value)
                self.assertEqual(len(converter.calls), 1)

    def test_user_convert_is_applied(self):
        for class_ in (MysqlSadLock, MysqlAsyncSadLock, MssqlSadLock, MssqlAsyncSadLock):
            with self.subTest(class_=class_.__name__):

                def convert(k: object) -> str:
                    return "converted"

                lock = class_(CONNECTION, "abc", convert=convert)
                self.assertEqual(lock.key, "abc")
                self.assertEqual(lock.actual_key, "converted")

    def test_integer_backends_validate_converted_values(self):
        for class_ in (PostgresqlSadLock, PostgresqlAsyncSadLock):
            with self.subTest(class_=class_.__name__):

                def convert(k: object) -> int:
                    return 2**63

                with self.assertRaises(OverflowError):
                    class_(CONNECTION, "abc", convert=convert)
                self.assertEqual(class_(CONNECTION, "abc", convert=lambda k: 7).actual_key, 7)

        for class_ in (OracleSadLock, OracleAsyncSadLock):
            with self.subTest(class_=class_.__name__):

                def convert(k: object) -> int:
                    return 2**63

                # out-of-range ids are clamped into Oracle's range, not rejected
                actual_key = class_(CONNECTION, "abc", convert=convert).actual_key
                self.assertEqual(actual_key, 2**63 % (ORACLE_LOCK_ID_MAX + 1))

    def test_oracle_accepts_float_keys(self):
        # Oracle hashes floats instead of rejecting them; this is documented behaviour
        for class_ in (OracleSadLock, OracleAsyncSadLock):
            with self.subTest(class_=class_.__name__):
                self.assertEqual(class_(CONNECTION, 3.5).actual_key, class_(CONNECTION, "3.5").actual_key)

    def test_key_may_be_given_by_keyword(self):
        for class_ in SYNC_CLASSES + ASYNC_CLASSES:
            with self.subTest(class_=class_.__name__):
                lock = class_(CONNECTION, key="abc")
                self.assertEqual(lock.key, "abc")

    def test_connection_is_positional_only(self):
        for class_ in SYNC_CLASSES + ASYNC_CLASSES:
            with self.subTest(class_=class_.__name__), self.assertRaises(TypeError):
                class_(connection_or_session=CONNECTION, key="abc")

    def test_str_shows_actual_key(self):
        for class_ in SYNC_CLASSES + ASYNC_CLASSES:
            with self.subTest(class_=class_.__name__):
                lock = class_(CONNECTION, "abc")
                self.assertIn(f"actual_key={lock.actual_key}", str(lock))


class DefaultConverterHookTestCase(TestCase):
    """An implementation may supply its default converter by overriding ``default_convert`` only"""

    def test_default_convert_override_without_init(self):
        class CustomLock(BaseSadLock[str, object, int]):
            @classmethod
            def default_convert(cls, key: str) -> int:
                return len(key)

            def do_acquire(self, block=True, timeout=None, *args, **kwargs):
                return True

            def do_release(self, *args, **kwargs):
                return None

        lock = CustomLock(CONNECTION, "abc")
        self.assertEqual(lock.key, "abc")
        self.assertEqual(lock.actual_key, 3)
        self.assertEqual(lock.convert, CustomLock.default_convert)

    def test_missing_default_converter_is_reported(self):
        class IncompleteLock(BaseSadLock[str, object, str]):
            def do_acquire(self, block=True, timeout=None, *args, **kwargs):
                return True

            def do_release(self, *args, **kwargs):
                return None

        with self.assertRaises(NotImplementedError):
            IncompleteLock(CONNECTION, "abc")

        # passing convert explicitly still works for such a class
        self.assertEqual(IncompleteLock(CONNECTION, "abc", convert=str).actual_key, "abc")

    def test_backends_expose_default_convert(self):
        for class_ in SYNC_CLASSES + ASYNC_CLASSES:
            with self.subTest(class_=class_.__name__):
                lock = class_(CONNECTION, "abc")
                self.assertIs(lock.convert.__func__, class_.default_convert.__func__)
                self.assertEqual(class_.default_convert("abc"), lock.actual_key)


class ConstructionTimeValidationTestCase(TestCase):
    """Every rejection must happen while constructing, before any SQL is executed"""

    def test_unsupported_key_type(self):
        for class_ in SYNC_CLASSES + ASYNC_CLASSES:
            for bad_key in ((), {}, set(), [], object(), None):
                with self.subTest(class_=class_.__name__, key=type(bad_key).__name__), self.assertRaises(TypeError):
                    class_(CONNECTION, bad_key)

    def test_mysql_name_too_long(self):
        too_long = "x" * (MYSQL_LOCK_NAME_MAX_LENGTH + 1)
        for class_ in (MysqlSadLock, MysqlAsyncSadLock):
            with self.subTest(class_=class_.__name__), self.assertRaises(ValueError):
                class_(CONNECTION, too_long)
        # the limit is enforced for converted values as well
        with self.assertRaises(ValueError):
            MysqlSadLock(CONNECTION, 1, convert=lambda k: "y" * (MYSQL_LOCK_NAME_MAX_LENGTH + 1))

    def test_mysql_converted_value_must_be_str(self):
        for class_ in (MysqlSadLock, MysqlAsyncSadLock):
            with self.subTest(class_=class_.__name__), self.assertRaises(TypeError):
                class_(CONNECTION, "abc", convert=lambda k: 1)

    def test_mssql_resource_too_long(self):
        too_long = "x" * 256
        for class_ in (MssqlSadLock, MssqlAsyncSadLock):
            with self.subTest(class_=class_.__name__), self.assertRaises(ValueError):
                class_(CONNECTION, too_long)

    def test_postgresql_int64_range(self):
        for class_ in (PostgresqlSadLock, PostgresqlAsyncSadLock):
            for out_of_range in (2**63, -(2**63) - 1):
                with self.subTest(class_=class_.__name__, key=out_of_range), self.assertRaises(OverflowError):
                    class_(CONNECTION, out_of_range)
            # the boundary values themselves are accepted
            for boundary in (2**63 - 1, -(2**63)):
                with self.subTest(class_=class_.__name__, key=boundary):
                    self.assertEqual(class_(CONNECTION, boundary).actual_key, boundary)

    def test_postgresql_converted_value_must_be_int(self):
        for class_ in (PostgresqlSadLock, PostgresqlAsyncSadLock):
            with self.subTest(class_=class_.__name__), self.assertRaises(TypeError):
                class_(CONNECTION, "abc", convert=lambda k: "not-an-int")

    def test_oracle_lock_mode(self):
        for class_ in (OracleSadLock, OracleAsyncSadLock):
            with self.subTest(class_=class_.__name__), self.assertRaises(ValueError):
                class_(CONNECTION, "abc", lock_mode="NOPE")
            lock = class_(CONNECTION, "abc", lock_mode=" s ")
            self.assertEqual(lock.lock_mode, "S")
            self.assertGreaterEqual(lock.lock_mode_int, 1)
            self.assertLessEqual(lock.lock_mode_int, 6)

    def test_oracle_key_is_clamped_into_range(self):
        for class_ in (OracleSadLock, OracleAsyncSadLock):
            for key in (0, ORACLE_LOCK_ID_MAX, ORACLE_LOCK_ID_MAX + 1, -1):
                with self.subTest(class_=class_.__name__, key=key):
                    actual_key = class_(CONNECTION, key).actual_key
                    self.assertGreaterEqual(actual_key, 0)
                    self.assertLessEqual(actual_key, ORACLE_LOCK_ID_MAX)


class BackendOptionTestCase(TestCase):
    def test_postgresql_shared_and_xact(self):
        for class_ in (PostgresqlSadLock, PostgresqlAsyncSadLock):
            for shared, xact in ((False, False), (True, False), (False, True), (True, True)):
                with self.subTest(class_=class_.__name__, shared=shared, xact=xact):
                    lock = class_(CONNECTION, "abc", shared=shared, xact=xact)
                    self.assertEqual(lock.shared, shared)
                    self.assertEqual(lock.xact, xact)

    def test_mssql_lock_mode_precedence(self):
        for class_ in (MssqlSadLock, MssqlAsyncSadLock):
            with self.subTest(class_=class_.__name__):
                self.assertEqual(class_(CONNECTION, "abc").lock_mode, "Exclusive")
                self.assertEqual(class_(CONNECTION, "abc", shared=True).lock_mode, "Shared")
                update_lock = class_(CONNECTION, "abc", shared=True, update=True)
                self.assertEqual(update_lock.lock_mode, "Update")
                self.assertTrue(update_lock.update)
                self.assertFalse(update_lock.shared)
