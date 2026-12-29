"""Portability regressions; no camera, real data, or Pi hardware is touched.

The native POSIX cases run on the Pi during its installation self-test. Windows
runs the shared contracts and mocked flock branch, not a Linux hardware claim.
"""
import io
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from attendance_app import instance, kiosk
from attendance_app.instance import RuntimeOwner
from attendance_app.kiosk import CameraOwner, KioskService


class PortableLockTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="pi_port_lock_")
        self.directory = Path(self.temp.name)
        if os.name == "posix":
            self.directory.chmod(0o700)

    def tearDown(self):
        self.temp.cleanup()

    def child(self, owner):
        if owner == "runtime":
            code = ("import sys; from attendance_app.instance import RuntimeOwner; "
                    "owner=RuntimeOwner(sys.argv[1]); owner.__enter__(); owner.__exit__()")
        else:
            code = ("import sys; from attendance_app.kiosk import CameraOwner; "
                    "owner=CameraOwner(sys.argv[1]); owner.acquire(); owner.release()")
        return subprocess.run([sys.executable, "-B", "-c", code, str(self.directory)],
                              capture_output=True, text=True, timeout=15,
                              encoding="utf-8", errors="replace")

    def test_runtime_second_process_refused_and_release_preserves_file(self):
        owner = RuntimeOwner(self.directory)
        with owner:
            self.assertNotEqual(self.child("runtime").returncode, 0)
            with self.assertRaisesRegex(RuntimeError, "already acquired"):
                owner.__enter__()
        self.assertTrue((self.directory / "server.lock").is_file())
        result = self.child("runtime")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_camera_second_process_refused_and_release_preserves_file(self):
        owner = CameraOwner(self.directory)
        owner.acquire()
        try:
            self.assertNotEqual(self.child("camera").returncode, 0)
            with self.assertRaises(RuntimeError):
                owner.acquire()
        finally:
            owner.release()
        owner.release()  # An idempotent second release must be harmless.
        self.assertTrue((self.directory / "integration_camera_owner.lock").is_file())
        result = self.child("camera")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_failed_runtime_acquisition_closes_handle(self):
        handle = io.BytesIO(b"0")
        with patch.object(instance, "_open_lock_file", return_value=handle), \
                patch.object(instance, "_lock", side_effect=BlockingIOError):
            with self.assertRaisesRegex(RuntimeError, "Runtime is in use"):
                RuntimeOwner(self.directory).__enter__()
        self.assertTrue(handle.closed)

    def test_failed_camera_acquisition_closes_handle(self):
        handle = io.BytesIO(b"0")
        with patch.object(kiosk, "_open_lock_file", return_value=handle), \
                patch.object(kiosk, "_lock", side_effect=BlockingIOError):
            owner = CameraOwner(self.directory)
            with self.assertRaises(RuntimeError):
                owner.acquire()
        self.assertTrue(handle.closed)
        self.assertIsNone(owner.handle)

    def test_release_closes_handle_even_if_unlock_raises(self):
        handle = io.BytesIO(b"0")
        with patch.object(instance, "_lock", side_effect=OSError("synthetic")):
            with self.assertRaises(OSError):
                instance._release_handle(handle)
        self.assertTrue(handle.closed)


class PosixBranchContractTests(unittest.TestCase):
    def test_posix_rejects_nonprivate_parent_before_opening_file(self):
        for mode, owner in ((stat.S_IFDIR | 0o755, 123), (stat.S_IFDIR | 0o700, 456)):
            with self.subTest(mode=oct(mode), owner=owner), \
                    patch.object(instance, "_LOCK_PLATFORM", "posix"), \
                    patch.object(instance, "_reject_link_path"), \
                    patch.object(Path, "stat", return_value=SimpleNamespace(st_mode=mode, st_uid=owner)), \
                    patch.object(instance.os, "getuid", return_value=123, create=True), \
                    patch.object(instance.os, "open") as open_file:
                with self.assertRaisesRegex(RuntimeError, "lock directory must be private"):
                    instance._open_lock_file(Path("synthetic-lock") / "server.lock")
                open_file.assert_not_called()

    def test_posix_uses_exclusive_nonblocking_flock_then_unlock(self):
        fake = SimpleNamespace(LOCK_EX=2, LOCK_NB=4, LOCK_UN=8, flock=Mock())
        handle = Mock()
        handle.fileno.return_value = 123
        with patch.object(instance, "_LOCK_PLATFORM", "posix"), patch.dict(sys.modules, {"fcntl": fake}):
            instance._lock(handle)
            instance._lock(handle, release=True)
        self.assertEqual(fake.flock.call_args_list[0].args, (123, 6))
        self.assertEqual(fake.flock.call_args_list[1].args, (123, 8))

    def test_unknown_lock_platform_fails_closed(self):
        with patch.object(instance, "_LOCK_PLATFORM", "unsupported"):
            with self.assertRaises(RuntimeError):
                instance._lock(Mock())


class CameraBackendTests(unittest.TestCase):
    def test_linux_default_owner_uses_one_private_per_user_lock_path(self):
        fake_home = Path("synthetic-home").absolute()
        handle = io.BytesIO(b"0")
        with patch.object(kiosk, "_CAMERA_PLATFORM", "linux"), \
                patch.object(Path, "home", return_value=fake_home), \
                patch.object(Path, "mkdir") as mkdir, \
                patch.object(Path, "stat", return_value=SimpleNamespace(st_mode=stat.S_IFDIR | 0o700, st_uid=123)), \
                patch.object(kiosk.os, "getuid", return_value=123, create=True), \
                patch.object(kiosk, "_reject_link_path"), \
                patch.object(kiosk, "_open_lock_file", return_value=handle) as open_file, \
                patch.object(kiosk, "_lock"), \
                patch.object(kiosk, "_release_handle"):
            owner = CameraOwner()
            owner.acquire()
            owner.release()
        mkdir.assert_called_once_with(mode=0o700, parents=True, exist_ok=True)
        open_file.assert_called_once_with(fake_home / ".local" / "state" / "pbl6" / "integration_camera_owner.lock")
        handle.close()

    def camera(self, platform):
        service = KioskService.__new__(KioskService)
        service._camera_factory = None
        with patch.object(kiosk, "_CAMERA_PLATFORM", platform), \
                patch("attendance_app.vendor.attendance_tracking.capture.LatestFrameCamera") as factory:
            camera = service._new_camera(2)
            return factory, camera

    def test_linux_selects_v4l2_unchanged_geometry_without_opening_camera(self):
        factory, camera = self.camera("linux")
        factory.assert_called_once_with(index=2, backend="v4l2", width=640, height=480)
        camera.start.assert_not_called()

    def test_windows_retains_dshow_unchanged_geometry(self):
        factory, camera = self.camera("win32")
        factory.assert_called_once_with(index=2, backend="dshow", width=640, height=480)
        camera.start.assert_not_called()

    def test_unsupported_platform_does_not_fallback_to_any_driver(self):
        with self.assertRaises(RuntimeError):
            self.camera("darwin")

    def test_injected_camera_factory_is_preserved(self):
        service = KioskService.__new__(KioskService)
        service._camera_factory = Mock()
        self.assertIs(service._new_camera(4), service._camera_factory.return_value)
        service._camera_factory.assert_called_once_with(4)


@unittest.skipUnless(sys.platform.startswith("linux"), "Requires native Linux filesystem and flock")
class NativeLinuxLockTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="pi_native_lock_")
        self.directory = Path(self.temp.name)
        self.directory.chmod(0o700)

    def tearDown(self):
        self.temp.cleanup()

    def test_camera_directory_and_lock_are_private(self):
        folder = self.directory / "new-lock-directory"
        owner = CameraOwner(folder)
        owner.acquire()
        try:
            self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE((folder / "integration_camera_owner.lock").stat().st_mode), 0o600)
        finally:
            owner.release()

    def test_runtime_lock_is_private(self):
        with RuntimeOwner(self.directory):
            self.assertEqual(stat.S_IMODE((self.directory / "server.lock").stat().st_mode), 0o600)

    def test_world_readable_camera_directory_is_refused_without_chmod(self):
        folder = self.directory / "public"
        folder.mkdir(mode=0o755)
        # mkdir's mode is filtered by umask; make this negative fixture public
        # explicitly, including when the suite follows the private CLI launcher.
        folder.chmod(0o755)
        with self.assertRaises(RuntimeError):
            CameraOwner(folder).acquire()
        self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o755)

    def test_world_readable_runtime_directory_is_refused_without_chmod(self):
        folder = self.directory / "public-runtime"
        folder.mkdir(mode=0o755)
        folder.chmod(0o755)
        with self.assertRaisesRegex(RuntimeError, "lock directory must be private"):
            RuntimeOwner(folder).__enter__()
        self.assertFalse((folder / "server.lock").exists())
        self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o755)

    def test_symlink_file_and_parent_are_refused(self):
        target = self.directory / "target"
        target.write_bytes(b"do not change")
        (self.directory / "server.lock").symlink_to(target)
        with self.assertRaises(RuntimeError):
            RuntimeOwner(self.directory).__enter__()
        alias = self.directory / "alias"
        actual = self.directory / "actual"
        actual.mkdir(mode=0o700)
        alias.symlink_to(actual, target_is_directory=True)
        with self.assertRaises(RuntimeError):
            CameraOwner(alias).acquire()
        self.assertEqual(target.read_bytes(), b"do not change")

    def test_hardlinked_and_nonprivate_runtime_lock_are_refused(self):
        target = self.directory / "target"
        target.write_bytes(b"0")
        target.chmod(0o600)
        lock = self.directory / "server.lock"
        os.link(target, lock)
        with self.assertRaises(RuntimeError):
            RuntimeOwner(self.directory).__enter__()
        lock.unlink()  # Test-only unheld synthetic file, never an operational lock.
        lock.write_bytes(b"0")
        lock.chmod(0o644)
        with self.assertRaises(RuntimeError):
            RuntimeOwner(self.directory).__enter__()


if __name__ == "__main__":
    unittest.main()
