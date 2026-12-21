import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import gopro_settings


class SettingsTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.cfg_dir = Path(self.tmpdir.name)

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_missing_file_returns_defaults(self):
        with mock.patch.object(gopro_settings, "settings_dir", return_value=self.cfg_dir):
            self.assertEqual(gopro_settings.load(), gopro_settings.DEFAULTS)

    def test_save_and_load_round_trip_and_merge(self):
        with mock.patch.object(gopro_settings, "settings_dir", return_value=self.cfg_dir):
            self.assertTrue(gopro_settings.save({"output_dir": "/tmp/clips", "transcode": False}))
            self.assertTrue(gopro_settings.save({"delete_from_cam": False}))
            loaded = gopro_settings.load()
            self.assertEqual(loaded["output_dir"], "/tmp/clips")
            self.assertFalse(loaded["transcode"])
            self.assertFalse(loaded["delete_from_cam"])
            self.assertTrue(loaded["skip_existing"])

    def test_corrupt_or_wrong_type_values_fall_back_safely(self):
        with mock.patch.object(gopro_settings, "settings_dir", return_value=self.cfg_dir):
            path = gopro_settings.settings_path()
            path.write_text("{not valid json", encoding="utf-8")
            self.assertEqual(gopro_settings.load(), gopro_settings.DEFAULTS)

            path.write_text(
                json.dumps({"transcode": "yes", "output_dir": 123, "skip_existing": False}),
                encoding="utf-8",
            )
            loaded = gopro_settings.load()
            self.assertEqual(loaded["transcode"], gopro_settings.DEFAULTS["transcode"])
            self.assertEqual(loaded["output_dir"], gopro_settings.DEFAULTS["output_dir"])
            self.assertFalse(loaded["skip_existing"])


if __name__ == "__main__":
    unittest.main()
