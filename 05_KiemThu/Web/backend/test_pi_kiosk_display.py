"""Synthetic launcher tests: no live browser, model inference or camera use."""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
import importlib.util
import io
import json
import os
from pathlib import Path, PurePosixPath
import platform
import signal
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import urllib.error

PROJECT = Path(__file__).resolve().parents[3] / "03_RaspberryPi"
SPEC = importlib.util.spec_from_file_location("kiosk_display", PROJECT / "deploy" / "kiosk_display.py")
display = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(display)


def deployment():
    return SimpleNamespace(platform="raspberry_pi", tls_certfile="test-cert.pem",
                           local_url="https://127.0.0.1:8443", stage="PI4_LAN_EXPERIMENTAL",
                           ssl_client_context=Mock(return_value=object()))


class Response(io.BytesIO):
    pass


class PiKioskDisplayTests(unittest.TestCase):
    def test_requires_linux_desktop_and_nonroot(self):
        with patch.object(display.platform, "system", return_value="Windows"):
            with self.assertRaises(display.KioskDisplayError):
                display.require_desktop()
        with patch.object(display.platform, "system", return_value="Linux"), \
                patch.object(display.os, "geteuid", create=True, return_value=1000), \
                patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(display.KioskDisplayError):
                display.require_desktop()
            os.environ["WAYLAND_DISPLAY"] = "wayland-0"
            display.require_desktop()
        with patch.object(display.platform, "system", return_value="Linux"), \
                patch.object(display.os, "geteuid", create=True, return_value=0):
            with self.assertRaises(display.KioskDisplayError):
                display.require_desktop()

    def test_verified_https_health_ignores_proxies_and_rejects_redirects(self):
        config = deployment()
        opener = Mock()
        opener.open.return_value = Response(json.dumps({"stage": config.stage}).encode())
        with patch.object(display.urllib.request, "build_opener", return_value=opener) as build:
            display.wait_for_server(config)
        handlers = build.call_args.args
        self.assertEqual(handlers[0].proxies, {})
        self.assertIs(handlers[1]._context, config.ssl_client_context.return_value)
        config.ssl_client_context.assert_called_once()
        self.assertIsInstance(handlers[2], display.NoRedirect)
        self.assertEqual(opener.open.call_args.args[0], "https://127.0.0.1:8443/api/health")
        with self.assertRaises(display.KioskDisplayError):
            handlers[2].redirect_request(None, None, 302, None, None, "https://remote.example/")

    def test_health_wait_retries_unavailable_server_before_ready(self):
        config = deployment()
        opener = Mock()
        opener.open.side_effect = [urllib.error.URLError("not ready"),
                                  Response(json.dumps({"stage": config.stage}).encode())]
        with patch.object(display.urllib.request, "build_opener", return_value=opener), \
                patch.object(display.time, "sleep") as sleep:
            display.wait_for_server(config)
        self.assertEqual(opener.open.call_count, 2)
        sleep.assert_called_once()

    def test_health_wait_is_bounded_and_refuses_wrong_stage_or_payload(self):
        config = deployment()
        for content in (b'{"stage":"wrong"}', b'[]', b'not json', b'x' * 65537):
            with self.subTest(content=content[:30]):
                opener = Mock()
                opener.open.return_value = Response(content)
                with patch.object(display.urllib.request, "build_opener", return_value=opener):
                    with self.assertRaises(display.KioskDisplayError):
                        display.wait_for_server(config)
                self.assertEqual(opener.open.call_count, 1)
        clock = [0.0]
        opener = Mock()
        opener.open.side_effect = urllib.error.URLError("offline")
        def sleep(seconds):
            clock[0] += seconds
        with patch.object(display.urllib.request, "build_opener", return_value=opener), \
                patch.object(display.time, "monotonic", side_effect=lambda: clock[0]), \
                patch.object(display.time, "sleep", side_effect=sleep):
            with self.assertRaises(display.KioskDisplayError):
                display.wait_for_server(config, timeout=3)
        self.assertEqual(clock[0], 3)
        self.assertEqual(opener.open.call_count, 3)

    def test_plain_http_configuration_is_refused(self):
        config = deployment()
        config.tls_certfile = None
        with patch.object(display.urllib.request, "build_opener") as build:
            with self.assertRaises(display.KioskDisplayError):
                display.wait_for_server(config)
        build.assert_not_called()

    def test_fixed_browser_command_private_profile_and_no_insecure_flags(self):
        config = deployment()
        command = display.browser_command("/usr/bin/chromium", PurePosixPath("/private/kiosk-browser"), config)
        self.assertEqual(command, ["/usr/bin/chromium", "--kiosk", "--incognito", "--password-store=basic", "--disable-features=Translate", "--no-first-run", "--no-default-browser-check",
                                   "--user-data-dir=/private/kiosk-browser", "https://127.0.0.1:8443/kiosk"])
        for forbidden in ("--no-sandbox", "--ignore-certificate-errors", "--remote-debugging", "--disable-web-security"):
            self.assertNotIn(forbidden, " ".join(command))

    def test_preferences_preserve_other_settings_and_disable_translation(self):
        with tempfile.TemporaryDirectory() as temp:
            profile = Path(temp)
            (profile / "Default").mkdir()
            prefs = profile / "Default/Preferences"
            prefs.write_text('{"other":{"keep":true},"translate":{"enabled":true}}')
            display.prepare_profile(profile)
            saved = json.loads(prefs.read_text())
            self.assertEqual(saved["other"], {"keep": True})
            self.assertFalse(saved["translate"]["enabled"])

    @unittest.skipUnless(os.name == "posix", "Linux Chromium singleton symlink")
    def test_only_dead_local_browser_pid_allows_stale_marker_recovery(self):
        with tempfile.TemporaryDirectory() as temp:
            profile = Path(temp)
            marker = profile / "SingletonLock"
            marker.symlink_to(display.socket.gethostname() + "-987654321")
            with patch.object(display.os, "kill", side_effect=ProcessLookupError):
                self.assertTrue(display.profile_available(profile))
            with patch.object(display.os, "kill", return_value=None):
                self.assertFalse(display.profile_available(profile))
            self.assertTrue(marker.is_symlink())
            marker.unlink()
            marker.symlink_to("other-host-987654321")
            with patch.object(display.os, "kill") as kill:
                self.assertFalse(display.profile_available(profile))
                kill.assert_not_called()

    def test_launch_opens_plain_kiosk_only_after_verified_health(self):
        with tempfile.TemporaryDirectory() as temp:
            runtime = Path(temp)
            (runtime / "attendance.sqlite3").touch()
            order = []
            with patch.object(display, "require_desktop"), \
                    patch.object(display, "launcher_lock", return_value=nullcontext()), \
                    patch.object(display, "load_deployment", return_value=deployment()), \
                    patch.object(display.shutil, "which", return_value="/usr/bin/chromium"), \
                    patch.object(display, "wait_for_server", side_effect=lambda _: order.append("healthy")), \
                    patch.object(display, "supervise_browser", side_effect=lambda _: order.append("browser") or 0) as browser, \
                    patch("sys.stdout", new_callable=io.StringIO) as output:
                self.assertEqual(display.launch(runtime, Path("pi.json")), 0)
            self.assertEqual(order, ["healthy", "browser"])
            self.assertEqual(browser.call_args.args[0][-1], "https://127.0.0.1:8443/kiosk")
            self.assertNotIn("#pair=", " ".join(browser.call_args.args[0]))
            self.assertNotIn("#pair=", output.getvalue())
            self.assertIn("kiosk-browser", " ".join(browser.call_args.args[0]))

    def test_unhealthy_server_never_launches(self):
        with tempfile.TemporaryDirectory() as temp:
            runtime = Path(temp)
            (runtime / "attendance.sqlite3").touch()
            with patch.object(display, "require_desktop"), \
                    patch.object(display, "launcher_lock", return_value=nullcontext()), \
                    patch.object(display, "load_deployment", return_value=deployment()), \
                    patch.object(display.shutil, "which", return_value="chromium"), \
                    patch.object(display, "wait_for_server", side_effect=display.KioskDisplayError("offline")), \
                    patch.object(display, "supervise_browser") as browser:
                with self.assertRaises(display.KioskDisplayError):
                    display.launch(runtime, Path("pi.json"))
            browser.assert_not_called()

    def test_duplicate_launcher_never_reads_health_or_launches(self):
        @contextmanager
        def unavailable(_):
            raise display.KioskDisplayError("already running")
            yield
        with tempfile.TemporaryDirectory() as temp, \
                patch.object(display, "require_desktop"), \
                patch.object(display, "launcher_lock", side_effect=unavailable), \
                patch.object(display, "wait_for_server") as health, \
                patch.object(display, "supervise_browser") as browser:
            with self.assertRaises(display.KioskDisplayError):
                display.launch(Path(temp), Path("pi.json"))
        health.assert_not_called()
        browser.assert_not_called()

    def test_existing_profile_is_not_replaced_or_invalidated(self):
        with tempfile.TemporaryDirectory() as temp:
            runtime = Path(temp)
            profile = runtime / "kiosk-browser"
            profile.mkdir()
            marker = profile / "SingletonLock"
            marker.write_text("existing browser")
            with patch.object(display, "require_desktop"), \
                    patch.object(display, "launcher_lock", return_value=nullcontext()), \
                    patch.object(display, "load_deployment", return_value=deployment()), \
                    patch.object(display, "supervise_browser") as browser:
                with self.assertRaises(display.KioskDisplayError):
                    display.launch(runtime, Path("pi.json"))
            self.assertEqual(marker.read_text(), "existing browser")
            browser.assert_not_called()

    def test_child_exit_and_signal_forwarding_restore_handlers(self):
        child = Mock()
        child.poll.return_value = None
        handlers = {}
        def set_handler(signum, handler):
            old = handlers.get(signum, signal.SIG_DFL)
            handlers[signum] = handler
            return old
        waits = [0]
        def wait(timeout=None):
            waits[0] += 1
            if waits[0] == 1:
                handlers[signal.SIGTERM](signal.SIGTERM, None)
                raise subprocess.TimeoutExpired("chromium", timeout)
            child.poll.return_value = -signal.SIGTERM
            return -signal.SIGTERM
        child.wait.side_effect = wait
        with patch.object(display.subprocess, "Popen", return_value=child) as popen, \
                patch.object(display.signal, "signal", side_effect=set_handler):
            self.assertEqual(display.supervise_browser(["chromium", "private-url"]), -signal.SIGTERM)
        child.send_signal.assert_called_once_with(signal.SIGTERM)
        child.kill.assert_not_called()
        self.assertEqual(handlers[signal.SIGTERM], signal.SIG_DFL)
        self.assertEqual(handlers[signal.SIGINT], signal.SIG_DFL)
        self.assertEqual(popen.call_args.kwargs["stderr"], subprocess.DEVNULL)

    def test_browser_start_failure_restores_handlers_and_hides_url(self):
        with patch.object(display.subprocess, "Popen", side_effect=OSError("private-url")), \
                patch.object(display.signal, "signal", return_value=signal.SIG_DFL) as handler:
            with self.assertRaises(OSError):
                display.supervise_browser(["chromium", "private-url"])
        self.assertEqual(handler.call_count, 4)
        with patch.object(display, "launch", side_effect=OSError("private-url")), \
                patch.object(display.os, "umask"), patch("sys.stderr", new_callable=io.StringIO) as output:
            self.assertEqual(display.main([]), 1)
        self.assertNotIn("private-url", output.getvalue())

    @unittest.skipUnless(platform.system() == "Linux", "requires Linux flock")
    def test_real_lock_exclusion_release_permissions_and_preserved_inode(self):
        with tempfile.TemporaryDirectory() as temp:
            runtime = display.private_directory(Path(temp))
            lock = runtime / "kiosk-display.lock"
            with display.launcher_lock(runtime):
                inode = lock.stat().st_ino
                self.assertEqual(lock.stat().st_mode & 0o777, 0o600)
                with self.assertRaises(display.KioskDisplayError):
                    with display.launcher_lock(runtime):
                        self.fail("duplicate lock acquired")
            self.assertTrue(lock.exists())
            with display.launcher_lock(runtime):
                self.assertEqual(lock.stat().st_ino, inode)

    @unittest.skipUnless(platform.system() == "Linux", "requires Linux path semantics")
    def test_private_paths_refuse_symlinks_and_unsafe_lock(self):
        with tempfile.TemporaryDirectory() as temp:
            runtime = display.private_directory(Path(temp))
            target = runtime / "real"
            target.mkdir()
            link = runtime / "link"
            link.symlink_to(target, target_is_directory=True)
            with self.assertRaises(display.KioskDisplayError):
                display.private_directory(link / "profile")
            lock = runtime / "kiosk-display.lock"
            lock.write_text("unsafe")
            lock.chmod(0o644)
            with self.assertRaises(display.KioskDisplayError):
                with display.launcher_lock(runtime):
                    self.fail("unsafe lock accepted")
            self.assertEqual(lock.read_text(), "unsafe")


if __name__ == "__main__":
    unittest.main()
