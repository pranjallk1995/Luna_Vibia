"""Start-up settings, and how a track download follows redirects and reads the body."""

import os
import unittest
from unittest import mock

import httpx

from app.core.config import AppConfig
from app.integrations.remote import TrackSourceResolver
from app.integrations.speakers import SpeakerPlayer

VALID = {
    "DATABASE_URL": "postgresql://vibia@db/vibia",
    "LUNAVIBIA_API_TOKEN": "t" * 32,
    "LUNAVISIA_COMPANION_TOKEN": "c" * 32,
    "LUNAVIBIA_PLACEHOLDER_COVER_ID": "0123abcd-0000-4000-8000-0123456789ab",
    "LUNAVIBIA_PUBLIC_BASE_URL": "https://vibia.example/",
    "MCP_PUBLIC_URL": "http://localhost:18004",
    "LUNAVIBIA_SPEAKER_HELPER_URL": "http://host:7071/",
    "LUNAVIBIA_STARTER_PACK_URL": "https://example.com/pack.zip",
    "CLAP_DEVICE": "CPU",
}


class ConfigTests(unittest.TestCase):
    def load(self, **changes):
        with mock.patch.dict(os.environ, {**VALID, **changes}, clear=True):
            return AppConfig.from_env()

    def test_valid_settings_are_cleaned(self):
        config = self.load()
        self.assertEqual(config.public_base_url, "https://vibia.example")
        self.assertEqual(config.speaker_helper_url, "http://host:7071")
        self.assertEqual(config.clap_device, "cpu")

    def test_each_bad_setting_stops_start_up(self):
        for name, value in [
            ("DATABASE_URL", ""),
            ("OLLAMA_URL", "ftp://ollama"),
            ("CAPTION_MODEL", " "),
            ("LUNAVISIA_API_URL", "not a url"),
            ("LUNAVIBIA_PLACEHOLDER_COVER_ID", "cover"),
            ("LUNAVISIA_COMPANION_TOKEN", "short"),
            ("LUNAVIBIA_PUBLIC_BASE_URL", "http://vibia.example"),
            ("LUNAVIBIA_API_TOKEN", "short"),
            ("MCP_PUBLIC_URL", "http://vibia.example"),
            ("LUNAVIBIA_SPEAKER_HELPER_URL", "file:///speakers"),
            ("CLAP_DEVICE", "tpu"),
            ("LUNAVIBIA_STARTER_PACK_URL", "ftp://example.com/pack.zip"),
        ]:
            with self.subTest(name=name), self.assertRaises(RuntimeError):
                self.load(**{name: value})


class FakeResponse:
    def __init__(self, chunks=(), headers=None, status=200):
        self.chunks, self.headers, self.status = chunks, headers or {}, status
        self.url = httpx.URL("https://files.example/song.mp3")

    def raise_for_status(self):
        if self.status >= 400:
            raise httpx.HTTPStatusError("bad", request=None, response=None)

    def iter_bytes(self):
        return iter(self.chunks)


class DownloadTests(unittest.TestCase):
    def setUp(self):
        self.resolver = TrackSourceResolver(None, 8, 2)

    def test_redirects_are_followed_a_bounded_number_of_times(self):
        hop = self.resolver._next_hop(FakeResponse(headers={"location": "/other.mp3"}), 0)
        self.assertEqual(hop, "https://files.example/other.mp3")
        with self.assertRaisesRegex(ValueError, "too many"):
            self.resolver._next_hop(FakeResponse(headers={"location": "/x"}), 2)
        with self.assertRaisesRegex(ValueError, "invalid redirect"):
            self.resolver._next_hop(FakeResponse(), 0)

    def test_the_body_is_refused_when_a_page_too_big_or_empty(self):
        self.assertEqual(self.resolver._body(FakeResponse([b"ab", b"cd"])), b"abcd")
        with self.assertRaisesRegex(ValueError, "web page"):
            self.resolver._body(FakeResponse([b"x"], {"content-type": "text/html; charset=utf-8"}))
        with self.assertRaisesRegex(ValueError, "exceeds"):
            self.resolver._body(FakeResponse([b"12345", b"67890"]))
        with self.assertRaisesRegex(ValueError, "empty"):
            self.resolver._body(FakeResponse([]))
        with self.assertRaises(httpx.HTTPStatusError):
            self.resolver._body(FakeResponse([b"x"], status=404))


class SinkLineTests(unittest.TestCase):
    def test_lines_that_are_not_sinks_are_skipped(self):
        self.assertIsNone(SpeakerPlayer.sink("Auto-detected sinks for pulse:"))
        self.assertIsNone(SpeakerPlayer.sink("  name [no end"))
        self.assertIsNone(SpeakerPlayer.sink("  name [Desc] trailing"))
        speaker = SpeakerPlayer.sink("* usb.out [USB Audio [2]] (none)")
        self.assertEqual((speaker.name, speaker.description, speaker.default), ("usb.out", "USB Audio [2]", True))


if __name__ == "__main__":
    unittest.main()
