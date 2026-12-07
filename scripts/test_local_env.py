#!/usr/bin/env python3
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import local_env


ROOT = Path(__file__).resolve().parents[1]


class LocalEnvTest(unittest.TestCase):
    def test_explicit_env_file_loads_without_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            env_path = Path(tmpdir) / ".env.staging.local"
            env_path.write_text("FEISHU_BASE_APP_TOKEN=app_test\nCUSTOM_VALUE='hello'\n", encoding="utf-8")

            with patch.dict(os.environ, {"AI_ACCOUNT_RADAR_ENV_FILE": str(env_path)}, clear=True):
                local_env.load_local_env(required=True)
                self.assertEqual(os.environ["FEISHU_BASE_APP_TOKEN"], "app_test")
                self.assertEqual(os.environ["CUSTOM_VALUE"], "hello")

    def test_required_env_file_reports_actionable_missing_file(self) -> None:
        missing = "/private/tmp/ai-radar-missing-env-file"
        with patch.dict(os.environ, {"AI_ACCOUNT_RADAR_ENV_FILE": missing}, clear=True):
            with self.assertRaisesRegex(SystemExit, "No env file found"):
                local_env.load_local_env(required=True)



if __name__ == "__main__":
    unittest.main()
