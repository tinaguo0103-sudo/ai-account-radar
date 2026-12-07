import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace

import douyin_chrome_runtime as runtime
import prepare_ar020d_test_skill as skill


class BoundaryTests(unittest.TestCase):
    def test_overwrite_rejects_outside_root_and_symlink_escape(self):
        with tempfile.TemporaryDirectory() as temp:
            outside = Path(temp) / "outside"
            outside.mkdir()
            marker = outside / "keep"
            marker.write_text("safe")
            root = Path(temp) / "tests"
            root.mkdir()
            (root / "escape").symlink_to(outside, target_is_directory=True)
            with patch.object(skill, "TEST_ROOT", root.resolve()):
                for destination in (outside, root, root / "escape"):
                    with self.assertRaises(ValueError):
                        skill.prepare(destination, overwrite=True)
                    self.assertTrue(marker.exists())

    def test_lsof_hex_escaped_utf8_path(self):
        path = "/tmp/中文/Default/Preferences"
        encoded = b"".join(f"\\x{byte:02x}".encode() if byte >= 128 else bytes([byte]) for byte in os.fsencode(path))
        with patch.object(runtime.subprocess, "run", return_value=SimpleNamespace(returncode=0, stdout=b"p123\nn" + encoded + b"\n", stderr=b"")):
            self.assertEqual(runtime.process_open_file_names(123), [path])


if __name__ == "__main__":
    unittest.main()
