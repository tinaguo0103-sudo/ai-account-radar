from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import codex_cli_path


class CodexCliPathTests(unittest.TestCase):
    def executable(self, root: Path, name: str) -> Path:
        path = root / name
        path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        path.chmod(0o755)
        return path

    def test_valid_configured_executable_wins(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            configured = self.executable(root, "configured")
            current = self.executable(root, "current")
            self.assertEqual(str(configured), codex_cli_path.resolve_codex_cli(str(configured), [str(current)]))

    def test_stale_old_path_falls_through_to_current_chatgpt_candidate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            current = self.executable(Path(tmp), "chatgpt-codex")
            with mock.patch.object(codex_cli_path.shutil, "which", return_value=None):
                resolved = codex_cli_path.resolve_codex_cli(
                    "/Applications/Codex.app/Contents/Resources/codex",
                    [str(current), "/missing/legacy"],
                )
            self.assertEqual(str(current), resolved)

    def test_legacy_app_candidate_remains_supported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            legacy = self.executable(Path(tmp), "legacy-codex")
            with mock.patch.object(codex_cli_path.shutil, "which", return_value=None):
                self.assertEqual(str(legacy), codex_cli_path.resolve_codex_cli("", ["/missing/current", str(legacy)]))

    def test_path_command_override_and_path_fallback_are_supported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            binary = self.executable(Path(tmp), "codex")

            def which(name: str) -> str | None:
                return str(binary) if name in {"custom-codex", "codex"} else None

            with mock.patch.object(codex_cli_path.shutil, "which", side_effect=which):
                self.assertEqual(str(binary), codex_cli_path.resolve_codex_cli("custom-codex", []))
                self.assertEqual(str(binary), codex_cli_path.resolve_codex_cli("", ["/missing/current"]))



    def test_runtime_diagnostics_require_owned_writable_existing_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            codex_home = home / ".codex"
            codex_home.mkdir()
            state = codex_home / "state_5.sqlite"
            state.write_bytes(b"fixture")
            binary = self.executable(home, "codex")
            report = codex_cli_path.codex_runtime_diagnostics(
                str(binary), env={"HOME": str(home), "CODEX_HOME": str(codex_home)}
            )
        self.assertTrue(report["ok"])
        self.assertTrue(report["state_parent"]["writable"])
        self.assertTrue(report["state_db"]["writable"])
        self.assertFalse(report["state_contents_read"])

    def test_runtime_diagnostics_report_readonly_state_without_modifying_it(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            codex_home = home / ".codex"
            codex_home.mkdir()
            state = codex_home / "state_5.sqlite"
            state.write_bytes(b"unchanged")
            binary = self.executable(home, "codex")
            original = state.read_bytes()
            state.chmod(0o444)
            report = codex_cli_path.codex_runtime_diagnostics(
                str(binary), env={"HOME": str(home), "CODEX_HOME": str(codex_home)}
            )
            self.assertFalse(report["ok"])
            self.assertIn("state_db_not_writable", report["reasons"])
            self.assertEqual(original, state.read_bytes())

    def test_current_sandbox_access_is_diagnostic_not_launchagent_mode_truth(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            codex_home = home / ".codex"
            codex_home.mkdir()
            state = codex_home / "state_5.sqlite"
            state.write_bytes(b"fixture")
            binary = self.executable(home, "codex")
            real_access = codex_cli_path.os.access

            def sandbox_access(path: object, mode: int) -> bool:
                return False if Path(path) in {codex_home, state} else real_access(path, mode)

            with mock.patch.object(codex_cli_path.os, "access", side_effect=sandbox_access):
                report = codex_cli_path.codex_runtime_diagnostics(
                    str(binary), env={"HOME": str(home), "CODEX_HOME": str(codex_home)}
                )
        self.assertTrue(report["ok"])
        self.assertTrue(report["state_db"]["writable"])
        self.assertFalse(report["state_db"]["current_process_writable"])



if __name__ == "__main__":
    unittest.main()
