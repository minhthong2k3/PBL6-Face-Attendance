"""Open one private, fullscreen kiosk on the Pi's attached desktop.

The server must already be running. This launcher neither starts the camera nor
changes browser/OS certificate policy. Its lock is distinct from server.lock.
"""
from __future__ import annotations

import argparse
import errno
from contextlib import contextmanager
import json
import os
from pathlib import Path
import platform
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from attendance_app.deployment import load_deployment


class KioskDisplayError(RuntimeError):
    pass


def require_desktop() -> None:
    if platform.system() != "Linux":
        raise KioskDisplayError("Kiosk display requires the Pi Linux desktop.")
    if os.geteuid() == 0:
        raise KioskDisplayError("Run kiosk display as the desktop user, not root.")
    if not (os.environ.get("WAYLAND_DISPLAY") or os.environ.get("DISPLAY")):
        raise KioskDisplayError("No desktop display. Start this launcher in the Pi desktop session.")


def private_directory(path: Path) -> Path:
    path = Path(path).absolute()
    for part in (path, *path.parents):
        if part.is_symlink():
            raise KioskDisplayError("Kiosk runtime/profile paths must not contain symlinks.")
    if path.exists() and not path.is_dir():
        raise KioskDisplayError("Kiosk runtime/profile must be a directory.")
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name == "posix":
        if path.stat().st_uid != os.getuid():
            raise KioskDisplayError("Kiosk runtime/profile must belong to the desktop user.")
        path.chmod(0o700)
    return path


@contextmanager
def launcher_lock(runtime: Path):
    """Never delete this file: unlinking a live lock permits a second launcher."""
    import fcntl

    path = runtime / "kiosk-display.lock"
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    locked = False
    try:
        info = os.fstat(descriptor)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) & 0o077):
            raise KioskDisplayError("Kiosk lock must be a private regular file owned by this user.")
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise KioskDisplayError("Kiosk display is already running. Existing browser was left unchanged.") from None
        locked = True
        os.ftruncate(descriptor, 0)
        os.write(descriptor, str(os.getpid()).encode("ascii"))
        yield
    finally:
        if locked:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise KioskDisplayError("Local health endpoint redirected; kiosk was not opened.")


def wait_for_server(deployment, *, timeout: float = 60.0) -> None:
    if deployment.platform != "raspberry_pi" or not deployment.tls_certfile:
        raise KioskDisplayError("Kiosk display requires the Pi HTTPS configuration.")
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        urllib.request.HTTPSHandler(context=deployment.ssl_client_context()),
        NoRedirect(),
    )
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise KioskDisplayError("Pi HTTPS server was not ready within 60 seconds; kiosk was not opened.")
        try:
            with opener.open(deployment.local_url + "/api/health", timeout=min(5.0, remaining)) as response:
                content = response.read(65537)
            if len(content) > 65536:
                raise KioskDisplayError("Invalid local health response; kiosk was not opened.")
            try:
                health = json.loads(content)
            except (ValueError, UnicodeError):
                raise KioskDisplayError("Invalid local health response; kiosk was not opened.") from None
            if not isinstance(health, dict) or health.get("stage") != deployment.stage:
                raise KioskDisplayError("Local server does not match the Pi configuration; kiosk was not opened.")
            return
        except (urllib.error.URLError, TimeoutError, OSError):
            remaining = deadline - time.monotonic()
            if remaining > 0:
                time.sleep(min(1.0, remaining))


def browser_command(browser: str, profile: Path, deployment) -> list[str]:
    # local_url is constructed from the validated port, never a user-provided URL.
    # Device-only incognito session: no saved account passwords/cookies. The basic
    # store avoids desktop-keyring prompts on autologin; private cookies stay in RAM.
    return [browser, "--kiosk", "--incognito", "--password-store=basic", "--disable-features=Translate",
            "--no-first-run", "--no-default-browser-check",
            "--user-data-dir=" + str(profile), deployment.local_url + "/kiosk"]


def _inactive_socket(link: Path) -> os.stat_result | None:
    """Return metadata for a stale Chromium socket link, or None if absent."""
    try:
        info = link.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISLNK(info.st_mode) or info.st_uid != os.getuid():
        raise ValueError("Unexpected Chromium socket marker")
    target = Path(os.readlink(link))
    if not target.is_absolute() or target.name != "SingletonSocket":
        raise ValueError("Unexpected Chromium socket target")
    try:
        endpoint = target.lstat()
    except FileNotFoundError:
        return info
    # Chromium may leave the socket inode on disk after a normal SIGTERM.
    # Only a refused connection to the same private socket confirms it is stale.
    if (not stat.S_ISSOCK(endpoint.st_mode) or endpoint.st_uid != os.getuid()
            or target.resolve(strict=True) != target):
        raise ValueError("Unexpected Chromium socket")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
        probe.settimeout(0.25)
        if (probe.connect_ex(str(target)) == errno.ECONNREFUSED
                and os.path.samestat(endpoint, target.lstat())
                and os.path.samestat(info, link.lstat())):
            return info
    raise ValueError("Chromium socket is still present")


def profile_available(profile: Path) -> bool:
    """Called under launcher_lock. Preserve live or uncertain browser profiles."""
    singleton = profile / "SingletonLock"
    socket_link = profile / "SingletonSocket"
    try:
        socket_info = _inactive_socket(socket_link)
        try:
            info = singleton.lstat()
        except FileNotFoundError:
            return True
        if not stat.S_ISLNK(info.st_mode) or info.st_uid != os.getuid():
            return False
        host, pid = os.readlink(singleton).rsplit("-", 1)
        if (host != socket.gethostname() or not pid.isascii() or not pid.isdecimal()
                or pid.startswith("0") or not 1 < int(pid) <= 2**31 - 1):
            return False
        try:
            os.kill(int(pid), 0)
        except ProcessLookupError:
            return True  # Chromium handles a dead PID itself.

        # After power loss a different Linux task can reuse Chromium's PID.
        # Require both links to predate this boot and a known unrelated task.
        if socket_info is None or not hasattr(time, "CLOCK_BOOTTIME"):
            return False
        boot = time.time() - time.clock_gettime(time.CLOCK_BOOTTIME)
        if max(info.st_mtime, socket_info.st_mtime) >= boot - 60:
            return False
        exe = Path(os.readlink(f"/proc/{int(pid)}/exe"))
        if not exe.is_absolute() or "chrom" in exe.name.lower() or exe.name.endswith(" (deleted)"):
            return False
        current_socket = _inactive_socket(socket_link)
        if (current_socket is None or not os.path.samestat(current_socket, socket_info)
                or not os.path.samestat(singleton.lstat(), info)):
            return False
        # Save the link itself for inspection; never follow it or stop any process.
        saved = Path(tempfile.mkdtemp(prefix="stale-lock-", dir=profile))
        singleton.rename(saved / singleton.name)
        return True
    except (OSError, ValueError, OverflowError):
        return False


def prepare_profile(profile: Path) -> None:
    """Keep translation prompts off in this dedicated kiosk profile only."""
    default = private_directory(profile / "Default")
    prefs_path = default / "Preferences"
    if prefs_path.is_symlink():
        raise KioskDisplayError("Refusing symlink for kiosk preferences.")
    prefs = json.loads(prefs_path.read_text()) if prefs_path.exists() else {}
    prefs.setdefault("translate", {})["enabled"] = False
    prefs.setdefault("intl", {})["accept_languages"] = "vi,en-US,en"
    # A power loss may leave an old pending file. Always stage a fresh private one.
    pending = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=default,
                                         prefix="Preferences.pbl6-", delete=False) as output:
            pending = Path(output.name)
            json.dump(prefs, output)
        pending.replace(prefs_path)
    finally:
        if pending is not None:
            pending.unlink(missing_ok=True)


def supervise_browser(command: list[str]) -> int:
    """Forward signals only to our child; wait for it before releasing the lock."""
    process = None
    stop_requested = None
    previous = {}

    def stop(signum, _frame):
        nonlocal stop_requested
        stop_requested = signum
        if process is not None and process.poll() is None:
            process.send_signal(signum)

    try:
        for signum in (signal.SIGINT, signal.SIGTERM):
            previous[signum] = signal.signal(signum, stop)
        # Keep browser diagnostics and subprocess arguments out of the service journal.
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if stop_requested is not None:
            process.send_signal(stop_requested)
        while True:
            try:
                return process.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                if stop_requested is not None:
                    try:
                        return process.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        return process.wait()
    finally:
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        for signum, handler in previous.items():
            signal.signal(signum, handler)


def launch(data_dir: Path, config: Path) -> int:
    require_desktop()
    runtime = private_directory(data_dir)
    with launcher_lock(runtime):
        deployment = load_deployment(config)
        profile = private_directory(runtime / "kiosk-browser")
        # Chromium's singleton marker can remain after a crash. Do not remove it
        # blindly while a browser could still be using this profile.
        if not profile_available(profile):
            raise KioskDisplayError("Kiosk browser profile is in use or needs inspection after a crash. No browser was stopped.")
        prepare_profile(profile)
        browser = shutil.which("chromium") or shutil.which("chromium-browser")
        if browser is None:
            raise KioskDisplayError("Chromium is not installed; kiosk was not opened.")
        if not (runtime / "attendance.sqlite3").is_file():
            raise KioskDisplayError("Attendance database is missing. Initialize this runtime first.")
        wait_for_server(deployment)
        print("Opening local fullscreen kiosk. Camera stays OFF until enabled in the kiosk.", flush=True)
        print("Pi-local HTTPS kiosk renews its device authorization automatically.", flush=True)
        return supervise_browser(browser_command(browser, profile, deployment))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=ROOT / "runtime")
    parser.add_argument("--config", type=Path, default=ROOT / "config" / "pi.json")
    args = parser.parse_args(argv)
    os.umask(0o077)
    try:
        return launch(args.data_dir, args.config)
    except KioskDisplayError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except (OSError, ValueError):
        # Do not include subprocess arguments in diagnostics.
        print("Kiosk display could not start. Check desktop session, Chromium, runtime lock and verified HTTPS server.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
