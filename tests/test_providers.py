import http.client
import json
import unittest
import urllib.error
from datetime import date, datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from openclaw.auth import parse_retry_after
from openclaw.models import Watch
from openclaw.providers import (
    BlsInternationalProvider,
    ProviderError,
    RateLimitError,
    TlscontactProvider,
    VfsGlobalProvider,
    get_provider,
)
from openclaw.providers._portal_common import ensure_no_sign_in_wall, ensure_not_html
from openclaw.providers.base import AuthenticationError, ChallengeError
from openclaw.providers.bls_international import parse_bls_availability
from openclaw.providers.http_json import HttpJsonProvider
from openclaw.providers.mock import MockProvider
from openclaw.providers.tlscontact import parse_tls_availability
from openclaw.providers.vfs_global import parse_vfs_availability

FIXTURES = Path(__file__).parent / "fixtures" / "providers"


def load_fixture(*parts: str):
    return json.loads((FIXTURES.joinpath(*parts)).read_text(encoding="utf-8"))


class RegistryTests(unittest.TestCase):
    def test_known_providers(self):
        self.assertIsInstance(get_provider("mock"), MockProvider)
        self.assertIsInstance(get_provider("HTTP-JSON"), HttpJsonProvider)
        self.assertIsInstance(get_provider("vfs-global"), VfsGlobalProvider)
        self.assertIsInstance(get_provider("tlscontact"), TlscontactProvider)
        self.assertIsInstance(get_provider("bls-international"), BlsInternationalProvider)

    def test_unknown_provider(self):
        with self.assertRaises(ProviderError):
            get_provider("does-not-exist")


class MockProviderTests(unittest.TestCase):
    def test_inline_slots(self):
        watch = Watch(
            "IE",
            "FR",
            "Dublin",
            options={
                "booking_url": "https://book.invalid",
                "slots": [{"date": "2026-09-14", "time": "09:20", "seats": 2}],
            },
        )
        slots = MockProvider().fetch(watch)
        self.assertEqual(len(slots), 1)
        self.assertEqual(slots[0].slot_date, date(2026, 9, 14))
        self.assertEqual(slots[0].seats, 2)
        self.assertEqual(slots[0].booking_url, "https://book.invalid")

    def test_slots_from_file(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "slots.json"
            path.write_text(json.dumps([{"date": "2026-10-01"}]), encoding="utf-8")
            slots = MockProvider().fetch(Watch("IE", "ES", "Dublin", options={"file": str(path)}))
        self.assertEqual(slots[0].slot_date, date(2026, 10, 1))

    def test_missing_file(self):
        with self.assertRaises(ProviderError):
            MockProvider().fetch(Watch("IE", "ES", "Dublin", options={"file": "/no/such.json"}))

    def test_bad_date(self):
        watch = Watch("IE", "ES", "Dublin", options={"slots": [{"date": "14/09/2026"}]})
        with self.assertRaises(ProviderError):
            MockProvider().fetch(watch)

    def test_bad_seats(self):
        for seats in ("invalid", None):
            watch = Watch(
                "IE",
                "ES",
                "Dublin",
                options={"slots": [{"date": "2026-09-14", "seats": seats}]},
            )
            with self.subTest(seats=seats), self.assertRaises(ProviderError):
                MockProvider().fetch(watch)

    def test_no_slots(self):
        self.assertEqual(MockProvider().fetch(Watch("IE", "ES", "Dublin")), [])

    def test_relative_dates(self):
        today = datetime.now(timezone.utc).date()
        watch = Watch(
            "IE",
            "ES",
            "Dublin",
            options={"slots": [{"in_days": 3}, {"in_days": 0}, {"in_days": -2}]},
        )
        slots = MockProvider().fetch(watch)
        self.assertEqual(
            [slot.slot_date for slot in slots],
            [today + timedelta(days=3), today, today - timedelta(days=2)],
        )

    def test_rejects_bad_relative_dates(self):
        for entry in (
            {"in_days": "3"},
            {"in_days": 1.5},
            {"in_days": True},
            {"in_days": 10**12},
            {"in_days": 3, "date": "2026-09-14"},
            {"time": "09:20"},
        ):
            watch = Watch("IE", "ES", "Dublin", options={"slots": [entry]})
            with self.subTest(entry=entry), self.assertRaises(ProviderError):
                MockProvider().fetch(watch)

    def test_slot_booking_url_alias(self):
        watch = Watch(
            "IE",
            "ES",
            "Dublin",
            options={
                "booking_url": "https://default.invalid",
                "slots": [
                    {"date": "2026-09-14", "booking_url": "https://alias.invalid"},
                    {"date": "2026-09-15", "url": "https://url.invalid", "booking_url": "x"},
                    {"date": "2026-09-16"},
                ],
            },
        )
        self.assertEqual(
            [slot.booking_url for slot in MockProvider().fetch(watch)],
            ["https://alias.invalid", "https://url.invalid", "https://default.invalid"],
        )


class HttpJsonProviderTests(unittest.TestCase):
    def _provider(self, payload):
        provider = HttpJsonProvider()
        provider._get_json = lambda url, headers: payload  # type: ignore[method-assign]
        return provider

    def _watch(self, **options):
        base = {"url": "https://portal.invalid/api", "items_key": "dates"}
        base.update(options)
        return Watch("IE", "FR", "Dublin", provider="http-json", options=base)

    def test_parses_payload(self):
        payload = {"dates": [{"date": "2026-09-14", "time": "09:20", "available": 3}]}
        provider = self._provider(payload)
        slots = provider.fetch(self._watch(time_key="time", seats_key="available"))
        self.assertEqual(len(slots), 1)
        self.assertEqual(slots[0].slot_time, "09:20")
        self.assertEqual(slots[0].seats, 3)

    def test_skips_zero_seat_entries(self):
        payload = {"dates": [{"date": "2026-09-14", "available": 0}]}
        provider = self._provider(payload)
        self.assertEqual(provider.fetch(self._watch(seats_key="available")), [])

    def test_requires_url(self):
        with self.assertRaises(ProviderError):
            HttpJsonProvider().fetch(Watch("IE", "FR", "Dublin", provider="http-json"))

    def test_rejects_non_http_scheme(self):
        watch = Watch("IE", "FR", "Dublin", provider="http-json", options={"url": "file:///etc/passwd"})
        with self.assertRaises(ProviderError):
            HttpJsonProvider().fetch(watch)

    def test_missing_items_key(self):
        provider = self._provider({"other": []})
        with self.assertRaises(ProviderError):
            provider.fetch(self._watch())

    def test_non_list_payload(self):
        provider = self._provider({"dates": {"date": "2026-09-14"}})
        with self.assertRaises(ProviderError):
            provider.fetch(self._watch())

    def test_bad_date_format(self):
        provider = self._provider({"dates": [{"date": "14-09-2026"}]})
        with self.assertRaises(ProviderError):
            provider.fetch(self._watch())


class VfsProviderTests(unittest.TestCase):
    def setUp(self):
        self.watch = Watch("IE", "FR", "Dublin", provider="vfs-global")
        self.options = {
            "base_url": "https://portal.example.invalid",
            "booking_path": "/book",
            "response": {"items_path": "data.days"},
        }

    def test_parse_available_slots(self):
        payload = load_fixture("vfs-global", "available.json")
        slots = parse_vfs_availability(
            self.watch, payload, self.options, request_url="https://portal.example.invalid/api"
        )
        self.assertEqual(len(slots), 2)
        self.assertEqual(slots[0].slot_date, date(2026, 10, 11))
        self.assertEqual(slots[0].slot_time, "09:15")
        self.assertEqual(slots[0].seats, 2)
        self.assertIn("passport_number=%3Credacted%3E", slots[0].booking_url or "")

    def test_parse_empty(self):
        payload = load_fixture("vfs-global", "empty.json")
        self.assertEqual(
            parse_vfs_availability(
                self.watch, payload, self.options, request_url="https://portal.example.invalid/api"
            ),
            [],
        )

    def test_parse_sign_in_html_payload(self):
        payload = load_fixture("vfs-global", "signin.json")
        with self.assertRaisesRegex(ProviderError, "HTML page"):
            parse_vfs_availability(
                self.watch, payload, self.options, request_url="https://portal.example.invalid/api"
            )

    def test_parse_malformed(self):
        payload = load_fixture("vfs-global", "malformed.json")
        with self.assertRaises(ProviderError):
            parse_vfs_availability(
                self.watch, payload, self.options, request_url="https://portal.example.invalid/api"
            )


class TlscontactProviderTests(unittest.TestCase):
    def setUp(self):
        self.watch = Watch("IE", "ES", "Dublin", provider="tlscontact")
        self.options = {
            "base_url": "https://portal.example.invalid",
            "booking_path": "/book",
            "response": {"items_path": "calendar.days"},
        }

    def test_parse_available_slots(self):
        payload = load_fixture("tlscontact", "available.json")
        slots = parse_tls_availability(
            self.watch, payload, self.options, request_url="https://portal.example.invalid/api"
        )
        self.assertEqual(len(slots), 2)
        self.assertEqual(slots[0].slot_date, date(2026, 11, 2))
        self.assertEqual(slots[0].slot_time, "08:45")
        self.assertTrue(all(slot.slot_date == date(2026, 11, 2) for slot in slots))
        self.assertIn("first_name=%3Credacted%3E", slots[1].booking_url or "")

    def test_parse_empty(self):
        payload = load_fixture("tlscontact", "empty.json")
        self.assertEqual(
            parse_tls_availability(
                self.watch, payload, self.options, request_url="https://portal.example.invalid/api"
            ),
            [],
        )

    def test_parse_sign_in_required(self):
        payload = load_fixture("tlscontact", "signin.json")
        with self.assertRaises(AuthenticationError):
            parse_tls_availability(
                self.watch, payload, self.options, request_url="https://portal.example.invalid/api"
            )

    def test_parse_malformed(self):
        payload = load_fixture("tlscontact", "malformed.json")
        with self.assertRaises(ProviderError):
            parse_tls_availability(
                self.watch, payload, self.options, request_url="https://portal.example.invalid/api"
            )


class BlsProviderTests(unittest.TestCase):
    def setUp(self):
        self.watch = Watch("IE", "PT", "Dublin", provider="bls-international")
        self.options = {
            "base_url": "https://portal.example.invalid",
            "booking_path": "/book",
            "response": {"items_path": "availability"},
        }

    def test_parse_available_slots(self):
        payload = load_fixture("bls-international", "available.json")
        slots = parse_bls_availability(
            self.watch, payload, self.options, request_url="https://portal.example.invalid/api"
        )
        self.assertEqual(len(slots), 2)
        self.assertEqual(slots[0].slot_date, date(2026, 12, 1))
        self.assertEqual(slots[0].slot_time, "13:20")
        self.assertEqual(slots[0].seats, 2)
        self.assertIn("dob=%3Credacted%3E", slots[1].booking_url or "")

    def test_parse_empty(self):
        payload = load_fixture("bls-international", "empty.json")
        self.assertEqual(
            parse_bls_availability(
                self.watch, payload, self.options, request_url="https://portal.example.invalid/api"
            ),
            [],
        )

    def test_parse_sign_in_required(self):
        payload = load_fixture("bls-international", "signin.json")
        with self.assertRaises(AuthenticationError):
            parse_bls_availability(
                self.watch, payload, self.options, request_url="https://portal.example.invalid/api"
            )

    def test_parse_malformed(self):
        payload = load_fixture("bls-international", "malformed.json")
        with self.assertRaises(ProviderError):
            parse_bls_availability(
                self.watch, payload, self.options, request_url="https://portal.example.invalid/api"
            )


class PartnerBookingUrlTests(unittest.TestCase):
    def test_static_booking_url_is_the_fallback_link(self):
        official = "https://visa.example.invalid/irl/en/fra/"
        # (parser, provider, items_path, index of the fixture slot without its own link)
        cases = (
            (parse_vfs_availability, "vfs-global", "data.days", 1),
            (parse_tls_availability, "tlscontact", "calendar.days", 0),
            (parse_bls_availability, "bls-international", "availability", 0),
        )
        for parse, name, items_path, fallback_index in cases:
            with self.subTest(provider=name):
                options = {
                    "base_url": "https://portal.example.invalid",
                    "booking_path": "/book",
                    "booking_url": official,
                    "response": {"items_path": items_path},
                }
                slots = parse(
                    Watch("IE", "FR", "Dublin", provider=name),
                    load_fixture(name, "available.json"),
                    options,
                    request_url="https://portal.example.invalid/api",
                )
                links = [slot.booking_url or "" for slot in slots]
                self.assertEqual(links[fallback_index], official)
                # A link supplied by the response itself still wins.
                self.assertTrue(
                    links[1 - fallback_index].startswith("https://portal.example.invalid/book?")
                )


class AdapterHttpStatusTests(unittest.TestCase):
    @staticmethod
    def _vfs_failing_with(error):
        provider = VfsGlobalProvider()
        provider._get_json_with_auth = lambda watch, url, headers, auth: (_ for _ in ()).throw(  # type: ignore[method-assign]
            error
        )
        watch = Watch(
            "IE",
            "FR",
            "Dublin",
            provider="vfs-global",
            options={
                "base_url": "https://portal.example.invalid",
                "availability_path": "/availability",
                "centre_code": "DUB",
                "category_code": "C",
                "mission_code": "FR",
            },
        )
        return provider, watch

    def test_rate_limit_errors_are_clarified(self):
        provider, watch = self._vfs_failing_with(ProviderError("request failed: HTTP 429"))
        with self.assertRaisesRegex(RateLimitError, "rate limited") as caught:
            provider.fetch(watch)
        self.assertIsNone(caught.exception.retry_after)

    def test_rate_limit_and_challenge_errors_keep_their_retry_after(self):
        for original in (
            RateLimitError("request was rate limited (HTTP 429)", retry_after=90.0),
            ChallengeError("CAPTCHA page served with HTTP 429", retry_after=90.0),
        ):
            with self.subTest(error=type(original).__name__):
                provider, watch = self._vfs_failing_with(original)
                with self.assertRaises(ProviderError) as caught:
                    provider.fetch(watch)
                self.assertIs(caught.exception, original)

    def test_missing_required_query_options_are_rejected(self):
        watches = [
            (
                VfsGlobalProvider(),
                Watch(
                    "IE",
                    "FR",
                    "Dublin",
                    provider="vfs-global",
                    options={"base_url": "https://x.invalid", "availability_path": "/a"},
                ),
                "VFS option",
            ),
            (
                TlscontactProvider(),
                Watch(
                    "IE",
                    "ES",
                    "Dublin",
                    provider="tlscontact",
                    options={"base_url": "https://x.invalid", "availability_path": "/a"},
                ),
                "TLScontact option",
            ),
            (
                BlsInternationalProvider(),
                Watch(
                    "IE",
                    "PT",
                    "Dublin",
                    provider="bls-international",
                    options={"base_url": "https://x.invalid", "availability_path": "/a"},
                ),
                "BLS option",
            ),
        ]
        for provider, watch, label in watches:
            with self.subTest(provider=provider.name), self.assertRaisesRegex(ProviderError, label):
                provider.fetch(watch)

class ChallengeDetectionTests(unittest.TestCase):
    def test_json_challenge_message_raises_challenge_error(self):
        with self.assertRaises(ChallengeError) as caught:
            ensure_no_sign_in_wall(
                {"message": "Please complete the reCAPTCHA to continue"},
                "https://portal.example.invalid/api",
            )
        self.assertIn("never solves or bypasses", str(caught.exception))

    def test_sign_in_wall_is_not_a_challenge(self):
        with self.assertRaises(AuthenticationError) as caught:
            ensure_no_sign_in_wall(
                {"message": "Please sign in to continue"},
                "https://portal.example.invalid/api",
            )
        self.assertNotIsInstance(caught.exception, ChallengeError)

    def test_generic_bot_substrings_are_not_challenges(self):
        for message in ("The robot is online", "Try the bottom option"):
            with self.subTest(message=message):
                ensure_no_sign_in_wall(
                    {"message": message},
                    "https://portal.example.invalid/api",
                )

    def test_challenge_takes_precedence_over_sign_in_flag(self):
        with self.assertRaises(ChallengeError):
            ensure_no_sign_in_wall(
                {
                    "authenticated": False,
                    "message": "Please complete the CAPTCHA to continue",
                },
                "https://portal.example.invalid/api",
            )

    def test_html_challenge_page_raises_challenge_error(self):
        with self.assertRaises(ChallengeError):
            ensure_not_html(
                "<html><title>Just a moment...</title></html>",
                "https://portal.example.invalid/api",
            )

    def test_plain_html_page_stays_a_provider_error(self):
        with self.assertRaises(ProviderError) as caught:
            ensure_not_html(
                "<html><body>Maintenance</body></html>",
                "https://portal.example.invalid/api",
            )
        self.assertNotIsInstance(caught.exception, ChallengeError)

    def test_http_json_decodes_challenge_page(self):
        with self.assertRaises(ChallengeError):
            HttpJsonProvider._decode_json(
                "https://portal.example.invalid/api",
                b"<!doctype html><html><body>Attention Required! Cloudflare</body></html>",
            )

    def test_http_error_challenge_page_raises_challenge_error(self):
        error = urllib.error.HTTPError(
            "https://portal.example.invalid/api",
            503,
            "Service Unavailable",
            {},
            BytesIO(b"<html><body>Checking your browser</body></html>"),
        )
        with patch("urllib.request.urlopen", side_effect=error):
            with self.assertRaises(ChallengeError):
                HttpJsonProvider()._get_json(
                    "https://portal.example.invalid/api",
                    {},
                )

    def test_authenticated_http_error_challenge_raises_challenge_error(self):
        provider = HttpJsonProvider()
        provider._authenticated_request = lambda session, url, headers, force: (  # type: ignore[method-assign]
            403,
            b"<html><body>Attention Required!</body></html>",
        )
        watch = Watch("IE", "FR", "Dublin")
        with self.assertRaises(ChallengeError):
            provider._get_json_with_auth(
                watch,
                "https://portal.example.invalid/api",
                {},
                {"type": "basic", "username": "alice", "password": "secret"},
            )


class RetryAfterTests(unittest.TestCase):
    URL = "https://portal.example.invalid/api"

    def test_parse_retry_after_accepts_seconds_and_http_dates(self):
        now = datetime(2026, 11, 22, 12, 0, tzinfo=timezone.utc)
        for value, expected in (
            ("120", 120.0),
            (" 30 ", 30.0),
            ("Sun, 22 Nov 2026 12:05:00 GMT", 300.0),
            ("Sun, 22 Nov 2026 11:00:00 GMT", 0.0),
            ("-5", None),
            ("1.5", None),
            ("soon", None),
            ("", None),
            (None, None),
        ):
            with self.subTest(value=value):
                self.assertEqual(parse_retry_after(value, now=now), expected)

    def _error(self, status, retry_after=None, body=b"{}"):
        headers = http.client.HTTPMessage()
        if retry_after is not None:
            headers["Retry-After"] = retry_after
        return urllib.error.HTTPError(self.URL, status, "busy", headers, BytesIO(body))

    def test_http_json_keeps_retry_after_from_429_and_503(self):
        for status, retry_after, expected in (
            (429, "120", 120.0),
            (429, None, None),
            (503, "60", 60.0),
            (503, "soon", None),
            (503, "", None),
        ):
            with self.subTest(status=status, retry_after=retry_after):
                with patch("urllib.request.urlopen", side_effect=self._error(status, retry_after)):
                    with self.assertRaises(RateLimitError) as caught:
                        HttpJsonProvider()._get_json(self.URL, {})
                self.assertEqual(caught.exception.retry_after, expected)

    def test_http_json_challenge_keeps_retry_after_of_429_and_503(self):
        body = b"<html><body>Checking your browser</body></html>"
        for status, expected in ((429, 120.0), (503, 120.0), (403, None)):
            with self.subTest(status=status):
                error = self._error(status, "120", body)
                with patch("urllib.request.urlopen", side_effect=error):
                    with self.assertRaises(ChallengeError) as caught:
                        HttpJsonProvider()._get_json(self.URL, {})
                self.assertEqual(caught.exception.retry_after, expected)

    def test_http_json_503_without_retry_after_is_a_plain_failure(self):
        with patch("urllib.request.urlopen", side_effect=self._error(503)):
            with self.assertRaisesRegex(ProviderError, "HTTP 503") as caught:
                HttpJsonProvider()._get_json(self.URL, {})
        self.assertNotIsInstance(caught.exception, RateLimitError)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
