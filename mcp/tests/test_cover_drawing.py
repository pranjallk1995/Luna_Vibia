"""Cover art drawn by Luna Sentia's image model: the prompt shows the title, and the picture is stored as a cover."""

import unittest
from typing import Any

from app.services.application import VisibleTrackService


class FakeDrawings:
    def __init__(self) -> None:
        self.started: list[tuple[str, str, Any, float]] = []

    def start(self, subject: str, prompt: str, keep: Any, aspect: float = 1.0) -> dict[str, Any]:
        self.started.append((subject, prompt, keep, aspect))
        return {"id": "d1", "subject": subject, "status": "queued"}

    def get(self, drawing_id: str) -> dict[str, Any] | None:
        return None


def service(track: dict[str, Any]) -> tuple[VisibleTrackService, FakeDrawings, list]:
    visible = object.__new__(VisibleTrackService)
    visible.drawings = FakeDrawings()
    stored: list = []
    visible.get = lambda name: track
    visible.update_cover = lambda name, source: stored.append((name, source)) or {"name": name}
    return visible, visible.drawings, stored


class CoverDrawingTests(unittest.TestCase):
    TRACK = {"name": "midnight_drive.mp3", "title": "Midnight Drive", "artist": "Luna",
             "caption": "Slow synthwave with warm pads.", "tags": ["synthwave", "night"]}

    def test_the_prompt_writes_the_title_and_fits_the_music(self) -> None:
        visible, drawings, stored = service(self.TRACK)
        visible.draw_cover("midnight_drive.mp3", "a coastal road")
        subject, prompt, keep, aspect = drawings.started[0]
        self.assertEqual((subject, aspect), ("midnight_drive.mp3", 1.5))
        for words in ('"Midnight Drive" by Luna', 'title "Midnight Drive" is written', "synthwave, night", "a coastal road"):
            self.assertIn(words, prompt)
        keep(b"png")
        self.assertEqual(stored, [("midnight_drive.mp3", {"content_base64": "cG5n"})])

    def test_an_untitled_track_shows_its_name_in_words(self) -> None:
        visible, drawings, _ = service({"name": "rain_on_glass.wav"})
        visible.draw_cover("rain_on_glass.wav")
        self.assertIn('"rain on glass"', drawings.started[0][1])

    def test_details_are_short_and_missing_drawings_are_not_found(self) -> None:
        visible, _, _ = service(self.TRACK)
        with self.assertRaisesRegex(ValueError, "300"):
            visible.draw_cover("midnight_drive.mp3", "x" * 301)
        with self.assertRaises(FileNotFoundError):
            visible.drawing("missing")


if __name__ == "__main__":
    unittest.main()
