"""TLS verification is chosen per URL, and that choice is the whole test.

The gateway's certificate is self-signed and its connection never leaves
the box. The signals Worker is on the public internet and its responses
are the only inputs to a process that places orders unattended, so that
call must verify.
"""

import contextlib
import io
import json
import ssl
import unittest
import urllib.error
from unittest import mock

from runner import http

GATEWAY = "https://localhost:5000/v1/api/iserver/auth/status"
SIGNALS = "https://finance-api.rxlab.workers.dev/entry"


class FakeResponse:
    def __init__(self, body):
        self._body = body

    def read(self):
        return self._body


@contextlib.contextmanager
def captured_urlopen(body=b'{"ok": true}'):
    """Replace urlopen and hand back the kwargs it was called with."""
    seen = {}

    def fake_urlopen(url, **kwargs):
        seen.update(kwargs)
        seen["url"] = url
        return contextlib.nullcontext(FakeResponse(body))

    with mock.patch.object(http.urllib.request, "urlopen", fake_urlopen):
        yield seen


class TestContextSelection(unittest.TestCase):
    def assertVerifies(self, context):
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(context.check_hostname)

    def assertDoesNotVerify(self, context):
        self.assertEqual(context.verify_mode, ssl.CERT_NONE)
        self.assertFalse(context.check_hostname)

    def test_the_public_signals_service_is_verified(self):
        with captured_urlopen() as seen:
            http.get_json(SIGNALS)
        self.assertVerifies(seen["context"])

    def test_the_public_signals_service_is_verified_on_post_too(self):
        with captured_urlopen() as seen:
            http.post_json(SIGNALS, {"symbol": "AAPL"})
        self.assertVerifies(seen["context"])

    def test_the_loopback_gateway_is_not_verified(self):
        # Self-signed certificate, and the connection never leaves the host.
        with captured_urlopen() as seen:
            http.get_json(GATEWAY)
        self.assertDoesNotVerify(seen["context"])

    def test_a_loopback_ip_is_also_not_verified(self):
        with captured_urlopen() as seen:
            http.post_json("https://127.0.0.1:5000/v1/api/iserver/reply/1", {})
        self.assertDoesNotVerify(seen["context"])

    def test_an_ipv6_loopback_literal_is_not_verified(self):
        with captured_urlopen() as seen:
            http.get_json("https://[::1]:5000/v1/api/iserver/accounts")
        self.assertDoesNotVerify(seen["context"])

    def test_a_host_merely_containing_localhost_is_still_verified(self):
        with captured_urlopen() as seen:
            http.get_json("https://localhost.attacker.example/entry")
        self.assertVerifies(seen["context"])


class TestJsonDecoding(unittest.TestCase):
    def test_get_json_parses_the_body(self):
        with captured_urlopen(json.dumps({"authenticated": True}).encode()):
            self.assertEqual(http.get_json(GATEWAY), {"authenticated": True})

    def test_post_json_sends_the_payload_as_json(self):
        with captured_urlopen() as seen:
            http.post_json(SIGNALS, {"symbol": "AAPL"})
        request = seen["url"]
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(json.loads(request.data), {"symbol": "AAPL"})
        self.assertEqual(request.get_header("Content-type"), "application/json")


class TestUserAgent(unittest.TestCase):
    """The signals Worker's edge rejects urllib's default agent with 403.

    Found by running on the box: curl reached the screener, urllib did not,
    and replaying curl with "Python-urllib/3.12" reproduced the 403. Without
    an explicit agent every production run degrades on an unreachable
    screener, so these pin the header rather than the symptom.
    """

    def test_get_sends_an_explicit_agent(self):
        with captured_urlopen() as seen:
            http.get_json(GATEWAY)
        self.assertEqual(seen["url"].get_header("User-agent"), http.USER_AGENT)

    def test_post_sends_an_explicit_agent(self):
        with captured_urlopen() as seen:
            http.post_json(SIGNALS, {"symbol": "AAPL"})
        self.assertEqual(seen["url"].get_header("User-agent"), http.USER_AGENT)

    def test_the_agent_is_not_urllibs_default(self):
        self.assertNotIn("Python-urllib", http.USER_AGENT)

    def test_the_agent_identifies_this_project_rather_than_a_browser(self):
        # An honest agent is accepted, so there is no reason to impersonate
        # a browser; a Mozilla string here would be a silent lie.
        self.assertIn("robofolio", http.USER_AGENT)
        self.assertNotIn("Mozilla", http.USER_AGENT)



class TestHttpErrorBody(unittest.TestCase):
    """A rejection's reason lives in the response body urllib never reads.

    The gateway rejected a malformed order with 400 and explained why in the
    body; urllib raised a bare "HTTP Error 400: Bad Request" and the reason
    was lost. An unattended system has only its log to explain itself.
    """

    def _raising_urlopen(self, code, body):
        def fake(*a, **k):
            raise urllib.error.HTTPError(
                "https://x/orders", code, "Bad Request", {}, io.BytesIO(body)
            )

        return fake

    def test_the_body_is_folded_into_the_raised_error(self):
        fake = self._raising_urlopen(400, b'{"error":"price must be a number"}')
        with mock.patch.object(http.urllib.request, "urlopen", fake):
            with self.assertRaises(urllib.error.HTTPError) as caught:
                http.post_json(SIGNALS, {"x": 1})
        self.assertIn("price must be a number", str(caught.exception.reason))

    def test_the_status_code_is_preserved(self):
        fake = self._raising_urlopen(403, b"Forbidden by edge")
        with mock.patch.object(http.urllib.request, "urlopen", fake):
            with self.assertRaises(urllib.error.HTTPError) as caught:
                http.post_json(SIGNALS, {"x": 1})
        self.assertEqual(caught.exception.code, 403)

    def test_an_unreadable_body_still_raises_rather_than_masking(self):
        class Unreadable:
            def read(self):
                raise OSError("gone")

        def fake(*a, **k):
            raise urllib.error.HTTPError("https://x", 500, "Server Error", {}, Unreadable())

        with mock.patch.object(http.urllib.request, "urlopen", fake):
            with self.assertRaises(urllib.error.HTTPError):
                http.post_json(SIGNALS, {"x": 1})

if __name__ == "__main__":
    unittest.main()
