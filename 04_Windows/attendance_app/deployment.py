"""Explicit direct-TLS LAN configuration; never trust forwarded client headers."""
from __future__ import annotations

from dataclasses import dataclass
import ipaddress
import json
import os
from pathlib import Path
import re
import ssl

PI_STAGE = "PI4_LAN_EXPERIMENTAL"
WINDOWS_STAGE = "G4-G5_WINDOWS_EXPERIMENTAL"


@dataclass(frozen=True)
class Deployment:
    bind_host: str = "127.0.0.1"
    port: int = 8010
    allowed_hosts: tuple[str, ...] = ()
    tls_certfile: str | None = None
    tls_keyfile: str | None = None
    tls_ca_file: str | None = None
    platform: str = "windows"

    @property
    def stage(self):
        return PI_STAGE if self.platform == "raspberry_pi" else WINDOWS_STAGE

    @property
    def local_url(self):
        return f"{'https' if self.tls_certfile else 'http'}://127.0.0.1:{self.port}"

    def ssl_client_context(self):
        return ssl.create_default_context(cafile=self.tls_ca_file) if self.tls_certfile else None

    def verify_tls(self):
        if not self.tls_certfile:
            return
        if os.name == "posix":
            key = Path(self.tls_keyfile)
            if key.stat().st_uid != os.getuid() or key.stat().st_mode & 0o077:
                raise ValueError("TLS private key must belong to this user and have mode 0600.")
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(self.tls_certfile, self.tls_keyfile)
        self.ssl_client_context()


def load_deployment(path: Path | None = None, port: int | None = None) -> Deployment:
    if path is None:
        number = 8010 if port is None else port
        if not 1024 <= number <= 65535:
            raise ValueError("Port must be between 1024 and 65535.")
        return Deployment(port=number)
    if port is not None:
        raise ValueError("Set port in the config; do not combine --config and --port.")
    path = Path(path).resolve(strict=True)
    data = json.loads(path.read_text(encoding="utf-8"))
    fields = {"bind_host", "port", "allowed_hosts", "tls_certfile", "tls_keyfile", "tls_ca_file", "platform"}
    if not isinstance(data, dict) or set(data) != fields:
        raise ValueError("Pi configuration must contain exactly the documented fields.")
    if data["platform"] != "raspberry_pi":
        raise ValueError("Pi config requires platform=raspberry_pi.")
    if type(data["port"]) is not int or not 1024 <= data["port"] <= 65535:
        raise ValueError("Port must be between 1024 and 65535.")
    if data["bind_host"] not in {"0.0.0.0", "127.0.0.1"}:
        raise ValueError("bind_host must be 0.0.0.0 (LAN) or 127.0.0.1 (local TLS).")
    hosts = data["allowed_hosts"]
    if not isinstance(hosts, list) or not hosts:
        raise ValueError("Provide exact LAN hostnames/IPs, without wildcards.")
    for host in hosts:
        if not isinstance(host, str) or len(host) > 253 or not re.fullmatch(r"[A-Za-z0-9]+(?:[.-][A-Za-z0-9]+)*", host):
            raise ValueError("Invalid allowed host; no URL, port or wildcard is permitted.")
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            continue
        private = any(address in ipaddress.ip_network(net) for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8"))
        if not private:
            raise ValueError("Use a private LAN IPv4 address, not a public address.")
    for field in ("tls_certfile", "tls_keyfile", "tls_ca_file"):
        value = data[field]
        if not isinstance(value, str) or not value:
            raise ValueError("LAN access requires a certificate, private key and trusted local CA.")
        source = Path(value)
        source = source if source.is_absolute() else path.parent / source
        if source.is_symlink() or not source.is_file():
            raise ValueError(f"Missing or symlinked TLS file: {field}")
        data[field] = str(source.resolve(strict=True))
    data["allowed_hosts"] = tuple(hosts)
    return Deployment(**data)
