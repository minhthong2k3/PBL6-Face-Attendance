"""Explicit, non-root Raspberry Pi installation helpers (stdlib only).

These helpers never open a camera, change a firewall, install OS packages, or
connect to another computer. Run from a private copy of this package on Pi.
"""
from __future__ import annotations

import argparse
import importlib.util
import ipaddress
import json
import os
import platform
import re
import secrets
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PRIVATE_NETWORKS = tuple(ipaddress.ip_network(value) for value in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
))


class SetupError(RuntimeError):
    pass


def require_pi_platform() -> None:
    if platform.system() != "Linux" or platform.machine().lower() not in {"aarch64", "arm64"}:
        raise SetupError("Can Raspberry Pi OS 64-bit (Linux aarch64). Khong chay bo cai Pi tren Windows/OS 32-bit.")
    if platform.python_implementation() != "CPython" or not (3, 11) <= sys.version_info[:2] <= (3, 13):
        raise SetupError("Can CPython 3.11, 3.12 hoac 3.13. Khong thay Python he thong tu dong.")
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        raise SetupError("Hay chay bang tai khoan nguoi dung tren Pi, KHONG dung sudo cho cac script cai app.")
    if any(char in str(ROOT) for char in "\n\r\0"):
        raise SetupError("Duong dan du an khong duoc chua ky tu xuong dong.")


def private_ipv4(value: str) -> str:
    try:
        address = ipaddress.ip_address(value.strip())
    except ValueError as exc:
        raise SetupError("Nhap IPv4 LAN, vi du 192.168.1.50; khong nhap URL/ten may.") from exc
    if not isinstance(address, ipaddress.IPv4Address) or not any(address in network for network in PRIVATE_NETWORKS):
        raise SetupError("Chi nhan IPv4 LAN RFC1918: 10.x, 172.16-31.x hoac 192.168.x.")
    return str(address)


def _run(command: list[str], *, cwd: Path = ROOT) -> None:
    subprocess.run(command, cwd=str(cwd), check=True)


def _private_directory(path: Path) -> None:
    # Do not follow a pre-created symlink out of the user's private project.
    if path.is_symlink() or (path.exists() and not path.is_dir()):
        raise SetupError(f"Duong dan khong an toan: {path}")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name == "posix":
        path.chmod(0o700)


def _exclusive_text(path: Path, text: str) -> None:
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as output:
        output.write(text)


def preflight() -> None:
    """Only inspect system/files; no model, SQLite, camera, or network requests."""
    require_pi_platform()
    print(f"Project: {ROOT}")
    print(f"Host: {platform.node()} | OS: {platform.system()} {platform.machine()}")
    print(f"Python: {platform.python_version()} | CPUs: {os.cpu_count()}")
    release = Path("/etc/os-release")
    if release.is_file():
        for line in release.read_text(encoding="utf-8").splitlines():
            if line.startswith(("PRETTY_NAME=", "VERSION_CODENAME=")):
                print(line)
    memory = Path("/proc/meminfo")
    if memory.is_file():
        print(next((line for line in memory.read_text().splitlines() if line.startswith("MemTotal:")), ""))
    for name in ("openssl", "ip", "systemctl", "certutil"):
        print(f"{name}: {shutil.which(name) or 'CHUA CO (xem huong dan)'}")
    if importlib.util.find_spec("venv") is None:
        raise SetupError("Thieu python3-venv. Xem lenh apt thu cong trong huong dan.")
    ip_tool = shutil.which("ip")
    if ip_tool:
        _run([ip_tool, "-o", "-4", "addr", "show", "scope", "global"])
    nodes = sorted(Path("/sys/class/video4linux").glob("video*/name"))
    for node in nodes:
        device = Path("/dev") / node.parent.name
        print(f"Camera node: {device} | {node.read_text().strip()} | read/write={os.access(device, os.R_OK | os.W_OK)}")
    if not nodes:
        print("Chua thay /dev/video*. Cam C930e roi kiem tra lai. Khong tu mo camera.")
    print("Preflight ket thuc. Chua cai goi, chua tao DB, chua mo camera; chua nghiem thu Pi.")


def install_venv() -> None:
    require_pi_platform()
    destination = ROOT / ".venv"
    requirements = ROOT / "requirements-pi.txt"
    if destination.exists() or destination.is_symlink():
        raise SetupError(".venv da ton tai: KHONG ghi de/cai de. Xem loi cu hoac dung thu muc ban phat hanh moi.")
    if not requirements.is_file():
        raise SetupError("Thieu requirements-pi.txt; bo phat hanh khong day du.")
    _private_directory(ROOT)
    _run([sys.executable, "-m", "venv", str(destination)])
    python = destination / "bin" / "python"
    options = ["--disable-pip-version-check", "--only-binary=:all:"]
    _run([str(python), "-m", "pip", "install", *options, "-r", str(requirements)])
    _run([str(python), "-m", "pip", "check"])
    print("Da cai venv rieng. Neu pip loi thi DUNG: khong tu bien dich/doi pin/model.")


def create_tls(ip: str) -> None:
    require_pi_platform()
    address = private_ipv4(ip)
    openssl = shutil.which("openssl")
    if not openssl:
        raise SetupError("Thieu openssl. Cai goi OS theo huong dan roi chay lai.")
    tls = ROOT / "tls"
    config_dir = ROOT / "config"
    config = config_dir / "pi.json"
    if tls.exists() or tls.is_symlink() or config.exists() or config.is_symlink():
        raise SetupError("tls/ hoac config/pi.json da ton tai; KHONG ghi de khoa/chung chi/cau hinh. Xem huong dan doi IP.")
    if config_dir.is_symlink() or (config_dir.exists() and not config_dir.is_dir()):
        raise SetupError("config/ khong phai thu muc thuong.")
    tls.mkdir(mode=0o700)
    _private_directory(config_dir)
    hostname = platform.node().split(".")[0].lower()
    hosts = [address]
    if hostname != "localhost" and re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", hostname):
        hosts.extend([hostname, hostname + ".local"])
    san = ",".join(["DNS:localhost", "IP:127.0.0.1", f"IP:{address}"] +
                   [f"DNS:{name}" for name in hosts[1:]])
    extensions = tls / "server.ext"
    _exclusive_text(extensions,
        "basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature,keyEncipherment\n"
        "extendedKeyUsage=serverAuth\nsubjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid,issuer\n"
        f"subjectAltName={san}\n")
    # Restrictive umask also covers private files created by OpenSSL itself.
    previous_umask = os.umask(0o077)
    try:
        _run([openssl, "req", "-x509", "-newkey", "rsa:3072", "-nodes", "-sha256", "-days", "1825",
              "-keyout", str(tls / "ca.key"), "-out", str(tls / "ca.crt"),
              "-subj", f"/CN=PBL6 private LAN CA {secrets.token_hex(6)}",
              "-addext", "basicConstraints=critical,CA:TRUE,pathlen:0",
              "-addext", "keyUsage=critical,keyCertSign,cRLSign"])
        _run([openssl, "req", "-new", "-newkey", "rsa:3072", "-nodes", "-sha256",
              "-keyout", str(tls / "server.key"), "-out", str(tls / "server.csr"), "-subj", f"/CN={address}"])
        _run([openssl, "x509", "-req", "-sha256", "-days", "365", "-in", str(tls / "server.csr"),
              "-CA", str(tls / "ca.crt"), "-CAkey", str(tls / "ca.key"), "-CAcreateserial",
              "-out", str(tls / "server.crt"), "-extfile", str(extensions)])
        _run([openssl, "verify", "-CAfile", str(tls / "ca.crt"), str(tls / "server.crt")])
        _run([openssl, "x509", "-in", str(tls / "server.crt"), "-noout", "-checkip", address])
        for path in tls.iterdir():
            if path.is_file():
                path.chmod(0o600)
        payload = {
            "bind_host": "0.0.0.0", "port": 8443,
            "allowed_hosts": hosts,
            "tls_certfile": str(tls / "server.crt"),
            "tls_keyfile": str(tls / "server.key"),
            "tls_ca_file": str(tls / "ca.crt"),
            "platform": "raspberry_pi",
        }
        _exclusive_text(config, json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
    finally:
        os.umask(previous_umask)
    print(f"Da tao HTTPS: https://{address}:8443")
    print("CHI chia se tls/ca.crt de tin cay tren laptop. KHONG chia se ca.key/server.key/runtime.")
    print("Chung chi may chu het han sau 365 ngay. Doi IP/cap lai chung chi phai theo huong dan, khong bo qua canh bao HTTPS.")


def _app_paths() -> tuple[Path, Path, Path]:
    python = ROOT / ".venv" / "bin" / "python"
    config = ROOT / "config" / "pi.json"
    if not python.is_file() or not config.is_file():
        raise SetupError("Can hoan thanh buoc 01 (venv) va 02 (HTTPS) truoc.")
    runtime = ROOT / "runtime"
    if runtime.is_symlink():
        raise SetupError("runtime khong duoc la symlink.")
    _private_directory(runtime)
    return python, config, runtime


def run_app(command: str) -> None:
    require_pi_platform()
    python, config, runtime = _app_paths()
    if command == "serve":
        os.environ.setdefault("PBL6_SMOOTH_PREVIEW", "0")
        os.environ.setdefault("PBL6_EARLY_TRACKS", "1")
    previous_umask = os.umask(0o077)
    try:
        prefix = ([str(python), "-B", str(ROOT / "deploy/kiosk_display.py")]
                  if command == "open-kiosk" else [str(python), "-B", "-m", "attendance_app.cli", command])
        _run(prefix + ["--data-dir", str(runtime), "--config", str(config)])
    finally:
        os.umask(previous_umask)


def initialize() -> None:
    run_app("bootstrap")
    run_app("prepare-models")
    print("Da kiem tra tai khoan admin va gallery tren may nay. Camera dang tat.")


def _unit_quote(value: str, *, exec_argument: bool = True) -> str:
    # systemd performs % specifier expansion and $ environment expansion.
    if any(char in value for char in "\n\r\0"):
        raise SetupError("Duong dan khong hop le cho service.")
    if not exec_argument:
        # WorkingDirectory is a single path, not an ExecStart command argument.
        return value.replace("%", "%%")
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    if exec_argument:
        escaped = escaped.replace("$", "$$")
    return '"' + escaped + '"'


def service_text(root: Path) -> str:
    return (
        "[Unit]\nDescription=PBL6 private LAN web (camera OFF until local user opens it)\nAfter=network.target\n\n"
        "[Service]\nType=simple\n"
        "Environment=PBL6_SMOOTH_PREVIEW=0\n"
        "Environment=PBL6_EARLY_TRACKS=1\n"
        f"WorkingDirectory={_unit_quote(str(root), exec_argument=False)}\n"
        f"ExecStart={_unit_quote(str(root / '.venv/bin/python'))} -B -m attendance_app.cli serve "
        f"--data-dir {_unit_quote(str(root / 'runtime'))} --config {_unit_quote(str(root / 'config/pi.json'))}\n"
        "UMask=0077\nNoNewPrivileges=true\nRestart=on-failure\nRestartSec=5\nTimeoutStopSec=30\n"
        "StandardOutput=journal\nStandardError=journal\n\n[Install]\nWantedBy=default.target\n"
    )


def install_service(approved: bool) -> None:
    require_pi_platform()
    if not approved:
        raise SetupError("Tuy chon: chi chay python3 -B deploy/pi_setup.py service --install neu muon tao user service.")
    _app_paths()
    unit_dir = Path.home() / ".config" / "systemd" / "user"
    if any(parent.is_symlink() for parent in [unit_dir, *unit_dir.parents][:-1]):
        raise SetupError("Thu muc systemd user co symlink; tu kiem tra thu cong.")
    unit_dir.mkdir(parents=True, exist_ok=True)
    unit = unit_dir / "pbl6-web.service"
    _exclusive_text(unit, service_text(ROOT))
    print(f"Da tao {unit}; CHUA enable/start service, CHUA mo camera.")
    print("Neu da dung server chay tay: systemctl --user daemon-reload")
    print("Sau do: systemctl --user enable --now pbl6-web.service")
    print("Xem: systemctl --user status pbl6-web.service ; journalctl --user -u pbl6-web.service -n 60")
    print("Khong tu bat linger. Neu can chay khi logout, admin tu can nhac: sudo loginctl enable-linger <ten-tai-khoan>")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["preflight", "install", "tls", "initialize", "serve", "open-kiosk", "service"])
    parser.add_argument("value", nargs="?")
    parser.add_argument("--install", action="store_true", dest="approve_service")
    args = parser.parse_args()
    try:
        if args.command == "preflight":
            preflight()
        elif args.command == "install":
            install_venv()
        elif args.command == "tls":
            if not args.value:
                raise SetupError("Cach dung: bash deploy/02_TAO_HTTPS_PI.sh <IPv4-LAN-cua-Pi>")
            create_tls(args.value)
        elif args.command == "initialize":
            initialize()
        elif args.command in {"serve", "open-kiosk"}:
            run_app(args.command)
        else:
            install_service(args.approve_service)
    except (SetupError, OSError, subprocess.CalledProcessError) as exc:
        print(f"DUNG LAI: {exc}", file=sys.stderr)
        print("Khong xoa/ghi de du lieu. Giu log de sua dung buoc; khong chay camera khi cai dat chua dat.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
