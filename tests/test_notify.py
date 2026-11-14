"""Mail is observation, never control.

A failed send must not raise, must not change a run's outcome, and must
not stop an order being recorded. These pin that, plus the fail-soft
"unconfigured is normal" behaviour borrowed from position-lens.
"""

import unittest
from unittest import mock

from runner import notify

CONFIGURED = {
    "ROBOFOLIO_RESEND_API_KEY": "re_test_key",
    "ROBOFOLIO_RESEND_FROM": "robofolio@example.dev",
    "ROBOFOLIO_RESEND_TO": "someone@example.com",
}


class TestConfig(unittest.TestCase):
    def test_a_complete_config_is_returned(self):
        self.assertEqual(
            notify.config(CONFIGURED),
            ("re_test_key", "robofolio@example.dev", "someone@example.com"),
        )

    def test_a_missing_key_disables_mail(self):
        env = dict(CONFIGURED, ROBOFOLIO_RESEND_API_KEY="")
        self.assertIsNone(notify.config(env))

    def test_a_missing_sender_disables_mail(self):
        env = dict(CONFIGURED, ROBOFOLIO_RESEND_FROM="")
        self.assertIsNone(notify.config(env))

    def test_a_missing_recipient_disables_mail(self):
        env = dict(CONFIGURED, ROBOFOLIO_RESEND_TO="")
        self.assertIsNone(notify.config(env))

    def test_an_empty_environment_disables_mail(self):
        self.assertIsNone(notify.config({}))


class TestSend(unittest.TestCase):
    def test_an_unconfigured_send_is_false_and_sends_nothing(self):
        def exploding(*a, **k):
            raise AssertionError("must not attempt a send when unconfigured")

        self.assertFalse(notify.send("s", "b", env={}, poster=exploding))

    def test_a_configured_send_reports_true(self):
        self.assertTrue(
            notify.send("s", "b", env=CONFIGURED, poster=lambda *a, **k: None)
        )

    def test_the_payload_carries_subject_body_and_addresses(self):
        seen = {}

        def poster(url, payload, api_key):
            seen["url"] = url
            seen["payload"] = payload
            seen["api_key"] = api_key

        notify.send("the subject", "the body", env=CONFIGURED, poster=poster)
        self.assertEqual(seen["url"], notify.RESEND_ENDPOINT)
        self.assertEqual(seen["payload"]["subject"], "the subject")
        self.assertEqual(seen["payload"]["text"], "the body")
        self.assertEqual(seen["payload"]["from"], "robofolio@example.dev")
        self.assertEqual(seen["payload"]["to"], ["someone@example.com"])
        self.assertEqual(seen["api_key"], "re_test_key")

    def test_a_transport_failure_is_false_rather_than_raised(self):
        def boom(*a, **k):
            raise OSError("network gone")

        self.assertFalse(notify.send("s", "b", env=CONFIGURED, poster=boom))

    def test_any_exception_type_is_swallowed(self):
        # Mail must never be able to take a run down, whatever goes wrong.
        for exc in (ValueError, KeyError, RuntimeError, TimeoutError):
            with self.subTest(exc=exc):

                def boom(*a, **k):
                    raise exc("x")

                self.assertFalse(notify.send("s", "b", env=CONFIGURED, poster=boom))

    def test_the_body_is_sent_as_plain_text_not_html(self):
        # Probe output is column-aligned; HTML would mangle it.
        seen = {}
        notify.send(
            "s", "a    b", env=CONFIGURED,
            poster=lambda u, p, k: seen.update(p),
        )
        self.assertIn("text", seen)
        self.assertNotIn("html", seen)

    def test_the_real_transport_is_not_used_when_a_poster_is_given(self):
        with mock.patch.object(notify.urllib.request, "urlopen") as urlopen:
            notify.send("s", "b", env=CONFIGURED, poster=lambda *a, **k: None)
        urlopen.assert_not_called()



class TestUserAgentOnTheRealTransport(unittest.TestCase):
    """Resend sits behind Cloudflare, which 403s urllib's default agent.

    Measured on the box: error code 1010. The same block had already bitten
    the signals Worker and been fixed in http.py -- this module builds its
    own request (it needs an Authorization header) and so reintroduced the
    bug. These pin the header on this path specifically, and pin that it
    is the shared constant rather than a second copy that can drift.
    """

    def test_the_request_carries_an_explicit_agent(self):
        captured = {}

        class FakeResponse:
            def __enter__(self_inner):
                return self_inner

            def __exit__(self_inner, *a):
                return False

        def fake_urlopen(request, **kwargs):
            captured["agent"] = request.get_header("User-agent")
            captured["auth"] = request.get_header("Authorization")
            return FakeResponse()

        with mock.patch.object(notify.urllib.request, "urlopen", fake_urlopen):
            self.assertTrue(notify.send("s", "b", env=CONFIGURED))
        self.assertEqual(captured["agent"], notify.http.USER_AGENT)
        self.assertNotIn("Python-urllib", captured["agent"])
        self.assertEqual(captured["auth"], "Bearer re_test_key")

    def test_the_agent_is_the_shared_one_not_a_second_copy(self):
        from runner import http as http_module

        self.assertIs(notify.http.USER_AGENT, http_module.USER_AGENT)

if __name__ == "__main__":
    unittest.main()
