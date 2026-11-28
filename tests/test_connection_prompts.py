import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from universal_backup.connection_prompts import ConnectionPromptState


class ConnectionPromptStateTests(unittest.TestCase):
    def test_no_and_skip_use_configured_cooldowns(self):
        with tempfile.TemporaryDirectory() as td:
            state = ConnectionPromptState(Path(td) / "prompts.json")
            now = datetime(2026, 1, 1, tzinfo=timezone.utc)
            self.assertTrue(state.claim("SERIAL", "Pixel", at=now))
            state.respond("SERIAL", "no", decline_reminder="2h", at=now)
            self.assertFalse(state.claim("SERIAL", "Pixel", at=now + timedelta(hours=1)))
            self.assertTrue(state.claim("SERIAL", "Pixel", at=now + timedelta(hours=2)))
            state.respond("SERIAL", "skip", skip_duration="15m", at=now + timedelta(hours=2))
            self.assertFalse(state.claim("SERIAL", "Pixel", at=now + timedelta(hours=2, minutes=14)))
            self.assertTrue(state.claim("SERIAL", "Pixel", at=now + timedelta(hours=2, minutes=15)))

    def test_saved_android_profile_suppresses_first_time_setup_prompt_until_reset(self):
        with tempfile.TemporaryDirectory() as td:
            state = ConnectionPromptState(Path(td) / "prompts.json")
            state.mark_configured("SERIAL", "pixel-job")
            self.assertFalse(state.claim("SERIAL", "Pixel"))
            state.reset("SERIAL")
            self.assertTrue(state.claim("SERIAL", "Pixel"))

    def test_reset_all_clears_device_state(self):
        with tempfile.TemporaryDirectory() as td:
            state = ConnectionPromptState(Path(td) / "prompts.json")
            state.mark_configured("A", "job-a")
            state.mark_configured("B", "job-b")
            state.reset(None)
            self.assertTrue(state.claim("A", "Phone A"))
            self.assertTrue(state.claim("B", "Phone B"))
