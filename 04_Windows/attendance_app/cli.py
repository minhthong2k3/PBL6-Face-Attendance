"""Local console only. No web password recovery or fake camera submissions."""
from __future__ import annotations

import argparse
import getpass
import os
import secrets
from pathlib import Path

from .store import Store
from .instance import RuntimeOwner
from .deployment import load_deployment

ROOT = Path(__file__).resolve().parent.parent


def prepare_models(runtime):
    from .models import ModelBundle
    from .enrollment import EnrollmentService
    from .attendance import AttendanceEngine
    from .kiosk import KioskService
    with RuntimeOwner(runtime):
        store = Store(runtime / "attendance.sqlite3")
        with store.connect() as db:
            if not db.execute("SELECT 1 FROM accounts WHERE role='admin' AND active=1").fetchone():
                raise SystemExit("Run the bootstrap command first.")
        bundle = ModelBundle(ROOT)
        print(bundle.smoke())
        enrollment = EnrollmentService(store, runtime, extractor=bundle.extract)
        enrollment.ensure_initial_gallery()
        engine = AttendanceEngine(runtime / "attendance.sqlite3")
        kiosk = KioskService(store, engine, enrollment, bundle, runtime)
        try:
            activation = kiosk.activate_idle()
            print(activation)
            if activation.get("status") != "ready" or activation.get("candidate_error"):
                raise SystemExit("Gallery/model not ready. Do not start the camera.")
        finally:
            kiosk.close()
            enrollment.close()
            engine.close()
    print("Model compatibility only. Camera NOT opened. No accuracy/Pi4 acceptance claim.")


def bootstrap(runtime: Path, portal="http://127.0.0.1:8010"):
    store = Store(runtime / "attendance.sqlite3")
    credential_file = runtime / "TAI_KHOAN_KHOI_TAO.txt"
    with store.connect() as db:
        if db.execute("SELECT 1 FROM accounts LIMIT 1").fetchone():
            print("Already initialized. Existing accounts and passwords were NOT changed.")
            print(f"Credentials (if retained): {credential_file}")
            return
    if not any(dep["name"] == "IT" for dep in store.departments()):
        store.add_department("IT", "local_bootstrap")

    # Resume interrupted setup after writing the password but before the SQLite commit.
    if credential_file.is_symlink():
        raise RuntimeError("Refusing a symlink for the credential file.")
    if credential_file.exists():
        lines = credential_file.read_text(encoding="utf-8").splitlines()
        if len(lines) != 3 or lines[1] != "Username: admin" or not lines[2].startswith("Password: "):
            raise RuntimeError("Unexpected initial credential file. Check it before resuming.")
        password = lines[2].removeprefix("Password: ")
        if not 10 <= len(password) <= 128:
            raise RuntimeError("Incomplete initial credential file.")
    else:
        import tempfile
        password = secrets.token_urlsafe(18)
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=runtime,
                                         prefix=".admin-", delete=False) as out:
            out.write(f"Web: {portal}\nUsername: admin\nPassword: {password}\n")
            out.flush()
            os.fsync(out.fileno())
        Path(out.name).replace(credential_file)
    store.create_account("admin", "Quản trị viên", password, role="admin", actor="local_bootstrap")
    print("Đã tạo tài khoản admin. Nhân viên đăng ký tại trang đăng nhập.")
    print(f"Thông tin đăng nhập: {credential_file}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["bootstrap", "recover-admin", "serve", "prepare-models", "open-kiosk"])
    parser.add_argument("--data-dir", type=Path,
                        default=Path(os.environ.get("WEB_TRACKING_DATA", ROOT / "runtime")))
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--config", type=Path, help="Pi direct-TLS LAN JSON config")
    args = parser.parse_args()
    deployment = load_deployment(args.config, args.port)
    if os.name == "posix":
        os.umask(0o077)
    args.data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    if args.command == "bootstrap":
        with RuntimeOwner(args.data_dir):
            bootstrap(args.data_dir, deployment.local_url)
    elif args.command == "recover-admin":
        username = input("Admin username: ").strip()
        password = getpass.getpass("New password (10+ characters): ")
        if len(password) < 10 or len(password) > 128 or password != getpass.getpass("Confirm: "):
            raise SystemExit("Password mismatch or invalid length; nothing changed.")
        with RuntimeOwner(args.data_dir):
            Store(args.data_dir / "attendance.sqlite3").recover_admin(username, password)
        print("Admin password updated and old sessions revoked.")
    elif args.command == "prepare-models":
        prepare_models(args.data_dir)
    elif args.command == "open-kiosk":
        import webbrowser
        import urllib.request
        import json
        from .device import DeviceAuth
        # Refuse to mint a URL for another service or an unavailable server.
        base = deployment.local_url
        # No environment proxy may turn loopback into a remote pairing operation.
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}),
                    urllib.request.HTTPSHandler(context=deployment.ssl_client_context()))
        with opener.open(base + "/api/health", timeout=5) as response:
            health = json.load(response)
        if health.get("stage") != deployment.stage:
            raise SystemExit("Start this project's server with the same config first.")
        if deployment.platform == "raspberry_pi":
            url = base + "/kiosk"
        else:
            token = DeviceAuth(Store(args.data_dir / "attendance.sqlite3")).issue_pairing()
            # Windows retains one-use console pairing.
            url = base + "/kiosk#pair=" + token
        if not webbrowser.open(url):
            raise SystemExit("No desktop browser found. Run open-kiosk in the Pi desktop terminal, not SSH.")
        print("Opened local kiosk. Camera stays OFF until clicked.")
    else:
        import uvicorn
        from .api import create_app

        store = Store(args.data_dir / "attendance.sqlite3")
        with store.connect() as db:
            if not db.execute("SELECT 1 FROM accounts WHERE role='admin' AND active=1").fetchone():
                raise SystemExit("Run the bootstrap command first.")
        deployment.verify_tls()
        print(f"Local portal: {deployment.local_url}")
        print("Experimental: enrollment + kiosk. Camera OFF until explicitly opened. Ctrl+C to stop.")
        options = {}
        if deployment.tls_certfile:
            options.update(ssl_certfile=deployment.tls_certfile, ssl_keyfile=deployment.tls_keyfile)
        with RuntimeOwner(args.data_dir):
            uvicorn.run(create_app(args.data_dir, deployment=deployment),
                        host=deployment.bind_host, port=deployment.port,
                        proxy_headers=False, access_log=False, workers=1, **options)


if __name__ == "__main__":
    main()
