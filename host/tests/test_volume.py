"""What the Windows volume route accepts."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from speaker_helper import WindowsSpeakers  # noqa: E402

check = WindowsSpeakers._check_volume_request


class VolumeRequestTests(unittest.TestCase):
    def test_a_level_a_change_or_mute_is_accepted(self):
        for request in ((40, None, None), (None, -10, None), (None, None, True), (100, None, False)):
            check(*request)

    def test_bad_requests_are_refused(self):
        for request, message in [
            ((101, None, None), "percent"),
            ((None, 200, None), "change"),
            ((True, None, None), "percent"),
            ((50, 5, None), "not both"),
            ((None, None, "yes"), "muted"),
            ((None, None, None), "Send percent"),
        ]:
            with self.subTest(request=request), self.assertRaisesRegex(ValueError, message):
                check(*request)


if __name__ == "__main__":
    unittest.main()
