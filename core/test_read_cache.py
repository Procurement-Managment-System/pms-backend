from django.test import SimpleTestCase

from .read_cache import cached_read, read_only_cache, remember


class ReadCacheTests(SimpleTestCase):
    def counter(self):
        calls = []

        def compute():
            calls.append(1)
            return len(calls)
        return calls, compute

    def test_off_by_default_so_writes_always_recompute(self):
        calls, compute = self.counter()
        self.assertEqual(remember("key", compute), 1)
        self.assertEqual(remember("key", compute), 2)

    def test_remembers_each_key_once_inside_a_read(self):
        calls, compute = self.counter()
        with read_only_cache():
            self.assertEqual(remember("a", compute), 1)
            self.assertEqual(remember("a", compute), 1)
            self.assertEqual(remember("b", compute), 2)
        self.assertEqual(len(calls), 2)

    def test_each_read_starts_empty(self):
        calls, compute = self.counter()
        with read_only_cache():
            remember("a", compute)
        with read_only_cache():
            remember("a", compute)
        self.assertEqual(len(calls), 2)
        # And nothing leaks once the read is over.
        remember("a", compute)
        self.assertEqual(len(calls), 3)

    def test_failures_are_not_remembered(self):
        attempts = []

        def flaky():
            attempts.append(1)
            if len(attempts) == 1:
                raise ValueError("first try fails")
            return "ok"
        with read_only_cache():
            with self.assertRaises(ValueError):
                remember("a", flaky)
            self.assertEqual(remember("a", flaky), "ok")

    def test_decorator_scopes_the_cache_to_the_call(self):
        calls, compute = self.counter()

        @cached_read
        def view():
            return remember("a", compute), remember("a", compute)
        self.assertEqual(view(), (1, 1))
        self.assertEqual(view(), (2, 2))
