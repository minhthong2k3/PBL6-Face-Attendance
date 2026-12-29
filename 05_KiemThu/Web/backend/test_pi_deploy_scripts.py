from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path, PurePosixPath
import tempfile
import unittest
from unittest.mock import patch

PROJECT = Path(__file__).resolve().parents[3] / "03_RaspberryPi"
SPEC = importlib.util.spec_from_file_location("pi_setup", PROJECT / "deploy" / "pi_setup.py")
setup = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(setup)


class PiDeployTests(unittest.TestCase):
    def test_lan_ipv4_allowlist(self):
        for value in ("10.0.0.2", "172.16.0.5", "172.31.255.250", "192.168.1.22"):
            self.assertEqual(setup.private_ipv4(value), value)
        for value in ("127.0.0.1", "0.0.0.0", "8.8.8.8", "172.32.0.1", "169.254.1.1", "::1", "pbl6", "192.168.1.1;shutdown", "https://192.168.1.1"):
            with self.subTest(value=value), self.assertRaises(setup.SetupError):
                setup.private_ipv4(value)

    def test_platform_rejects_windows_and_32bit(self):
        with patch.object(setup.platform, "system", return_value="Windows"), self.assertRaises(setup.SetupError):
            setup.require_pi_platform()
        with patch.object(setup.platform, "system", return_value="Linux"), patch.object(setup.platform, "machine", return_value="armv7l"), self.assertRaises(setup.SetupError):
            setup.require_pi_platform()

    def test_existing_venv_is_preserved(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / ".venv").mkdir()
            sentinel = root / ".venv" / "keep"
            sentinel.write_text("preserve")
            with patch.object(setup, "ROOT", root), patch.object(setup, "require_pi_platform"), patch.object(setup, "_run") as run:
                with self.assertRaises(setup.SetupError):
                    setup.install_venv()
                run.assert_not_called()
            self.assertEqual(sentinel.read_text(), "preserve")

    def test_install_only_binary_no_system_pip(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "requirements-pi.txt").write_text("example==1.0\n")
            with patch.object(setup, "ROOT", root), patch.object(setup, "require_pi_platform"), patch.object(setup, "_run") as run:
                setup.install_venv()
                calls = [call.args[0] for call in run.call_args_list]
            self.assertEqual(len(calls), 3)
            self.assertIn("--only-binary=:all:", calls[1])
            self.assertEqual(calls[1][0], str(root / ".venv/bin/python"))
            self.assertNotIn("--break-system-packages", repr(calls))

    def test_tls_refuses_existing_keys_or_config(self):
        for existing in ("tls", "config/pi.json"):
            with self.subTest(existing=existing), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                path = root / existing
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("preserve")
                with patch.object(setup, "ROOT", root), patch.object(setup, "require_pi_platform"), patch.object(setup.shutil, "which", return_value="openssl"), patch.object(setup, "_run") as run:
                    with self.assertRaises(setup.SetupError):
                        setup.create_tls("192.168.1.50")
                    run.assert_not_called()
                self.assertEqual(path.read_text(), "preserve")

    def test_tls_sans_config_verification_and_private_files(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            calls = []
            def fake_run(command):
                calls.append(command)
                for flag in ("-keyout", "-out"):
                    if flag in command:
                        Path(command[command.index(flag) + 1]).write_text("test fixture")
            with patch.object(setup, "ROOT", root), patch.object(setup, "require_pi_platform"), patch.object(setup.shutil, "which", return_value="openssl"), patch.object(setup, "_run", side_effect=fake_run), patch.object(setup.platform, "node", return_value="pbl6"):
                setup.create_tls("192.168.1.50")
            config = json.loads((root / "config/pi.json").read_text())
            self.assertEqual(config["bind_host"], "0.0.0.0")
            self.assertEqual(config["port"], 8443)
            self.assertEqual(config["platform"], "raspberry_pi")
            self.assertEqual(config["allowed_hosts"], ["192.168.1.50", "pbl6", "pbl6.local"])
            self.assertEqual(config["tls_ca_file"], str(root / "tls/ca.crt"))
            ext = (root / "tls/server.ext").read_text()
            for value in ("DNS:localhost", "DNS:pbl6", "DNS:pbl6.local", "IP:127.0.0.1", "IP:192.168.1.50", "serverAuth", "CA:FALSE"):
                self.assertIn(value, ext)
            self.assertTrue(any(command[1] == "verify" for command in calls))
            self.assertTrue(any("-checkip" in command for command in calls))
            if os.name == "posix":
                self.assertEqual((root / "tls/server.key").stat().st_mode & 0o777, 0o600)
                self.assertEqual((root / "tls").stat().st_mode & 0o777, 0o700)

    def test_exclusive_write_does_not_replace(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "keep"
            setup._exclusive_text(path, "first")
            with self.assertRaises(FileExistsError):
                setup._exclusive_text(path, "second")
            self.assertEqual(path.read_text(), "first")

    def test_initialization_does_not_start_camera_or_server(self):
        with patch.object(setup, "run_app") as run:
            setup.initialize()
        self.assertEqual([call.args[0] for call in run.call_args_list], ["bootstrap", "prepare-models"])

    def test_service_explicit_only_and_not_auto_enabled(self):
        with patch.object(setup, "require_pi_platform"), patch.object(setup, "_app_paths") as paths:
            with self.assertRaises(setup.SetupError):
                setup.install_service(False)
            paths.assert_not_called()
        unit = setup.service_text(PurePosixPath("/home/pbl6/project with space%a$b"))
        self.assertIn("UMask=0077", unit)
        self.assertIn("WorkingDirectory=/home/pbl6/project with space%%a$b\n", unit)
        self.assertIn("%%a$$b", unit)
        self.assertIn(" -m attendance_app.cli serve ", unit)
        self.assertNotIn("open-kiosk", unit)
        self.assertNotIn("sudo", unit)
        self.assertNotIn("User=root", unit)
        self.assertIn("Environment=PBL6_SMOOTH_PREVIEW=0\n", unit)
        self.assertIn("Environment=PBL6_EARLY_TRACKS=1\n", unit)
        self.assertNotIn("SESSION_METRICS", unit)

    def test_serve_defaults_enable_fast_tracks_and_baseline_preview(self):
        expected = {"PBL6_SMOOTH_PREVIEW": "0", "PBL6_EARLY_TRACKS": "1"}
        with patch.dict(os.environ, {}, clear=True), patch.object(setup, "require_pi_platform"), patch.object(setup, "_app_paths", return_value=(Path("python"), Path("config"), Path("runtime"))), patch.object(setup, "_run"):
            setup.run_app("serve")
            self.assertEqual({key: os.environ[key] for key in expected}, expected)

    def test_serve_respects_explicit_preview_and_session_overrides(self):
        overrides = {"PBL6_SMOOTH_PREVIEW": "1", "PBL6_EARLY_TRACKS": "0"}
        with patch.dict(os.environ, overrides, clear=True), patch.object(setup, "require_pi_platform"), patch.object(setup, "_app_paths", return_value=(Path("python"), Path("config"), Path("runtime"))), patch.object(setup, "_run"):
            setup.run_app("serve")
            self.assertEqual({key: os.environ[key] for key in overrides}, overrides)

    def test_shell_wrappers_are_lf_and_quote_paths(self):
        scripts = sorted((PROJECT / "deploy").glob("*.sh"))
        self.assertEqual([s.name[:2] for s in scripts], ["01", "02", "03", "04", "05"])
        for script in scripts:
            content = script.read_bytes()
            self.assertNotIn(b"\r", content)
            text = content.decode("utf-8")
            self.assertTrue(text.startswith("#!/usr/bin/env bash\n"))
            self.assertIn("set -euo pipefail", text)
            self.assertIn('"$SCRIPT_DIR/pi_setup.py"', text)
            self.assertIn('"$@"', text)


if __name__ == "__main__":
    unittest.main()
