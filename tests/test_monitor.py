"""Tests for the dead-man's-switch ping.

`ping` is observation, not control: nothing here may ever let an exception
escape, and a failed or unconfigured ping must never be mistaken for a
successful one.
"""

import unittest

from runner import monitor


def raises(error_type):
    def fail(*args, **kwargs):
        raise error_type("injected failure")

    return fail


class TestPing(unittest.TestCase):
    def test_ping_returns_false_and_swallows_errors(self):
        self.assertFalse(monitor.ping("https://hc.example/x", getter=raises(OSError)))

    def test_ping_is_a_noop_when_no_url_configured(self):
        self.assertFalse(monitor.ping(None))

    def test_ping_is_a_noop_when_the_url_is_empty(self):
        self.assertFalse(monitor.ping(""))

    def test_ping_appends_the_suffix(self):
        seen = []
        monitor.ping("https://hc.example/x", "/fail", getter=lambda url, **k: seen.append(url))
        self.assertEqual(seen, ["https://hc.example/x/fail"])

    def test_ping_returns_true_on_success(self):
        self.assertTrue(monitor.ping("https://hc.example/x", getter=lambda url, **k: b"OK"))

    def test_ping_with_no_suffix_pings_the_bare_url(self):
        seen = []
        monitor.ping("https://hc.example/x", getter=lambda url, **k: seen.append(url))
        self.assertEqual(seen, ["https://hc.example/x"])

    def test_ping_swallows_a_malformed_url(self):
        def boom(*args, **kwargs):
            raise ValueError("unknown url type")

        self.assertFalse(monitor.ping("not a url", getter=boom))

    def test_ping_swallows_a_timeout(self):
        self.assertFalse(monitor.ping("https://hc.example/x", getter=raises(TimeoutError)))


if __name__ == "__main__":
    unittest.main()
