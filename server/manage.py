#!/usr/bin/env python3
"""Provision a private HTTPS Dufs instance. Run as the unprivileged server user."""

import argparse
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit


DEFAULT_STATE = Path.home() / ".local/share/workbrain-server"
DEVICES = ("ubuntu-01", "ubuntu-02", "windows-01", "windows-02")
LOOPBACK = "127.0.0.1"
PRIVATE_NETWORKS = tuple(
    ipaddress.IPv4Network(cidr) for cidr in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
)


def endpoint(host):
    """Dufs treats non-IP binds on Unix as socket paths, so resolve DNS first."""
    if host == LOOPBACK:
        return [LOOPBACK], "IP:127.0.0.1,DNS:localhost"
    try:
        address = ipaddress.IPv4Address(host)
        san = f"IP:{address}"
    except ValueError:
        if len(host) > 253 or not all(
            re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label)
            for label in host.split(".")
        ) or not re.search(r"[A-Za-z]", host):
            raise ValueError("use a single private IPv4 address or DNS hostname") from None
        results = socket.getaddrinfo(host, None, socket.AF_INET, socket.SOCK_STREAM)
        addresses = {record[4][0] for record in results}
        if len(addresses) != 1:
            raise ValueError("DNS must resolve to exactly one private IPv4 address")
        address = ipaddress.IPv4Address(addresses.pop())
        san = f"DNS:{host},IP:{address}"
    if not any(address in network for network in PRIVATE_NETWORKS):
        raise ValueError("only 127.0.0.1 and RFC 1918 LAN addresses are allowed")
    return [LOOPBACK, str(address)], f"IP:127.0.0.1,DNS:localhost,{san}"


def write_file(path, data):
    if isinstance(data, dict):
        data = (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode()
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        temp = Path(f.name)
        try:
            f.write(data)
            f.flush()
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


def make_certificate(directory, san):
    subprocess.run(
        [
            "openssl", "req", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
            "-nodes", "-x509", "-sha256", "-days", "365", "-subj", "/CN=WorkBrain",
            "-addext", "subjectAltName=" + san,
            "-addext", "basicConstraints=critical,CA:FALSE",
            "-addext", "extendedKeyUsage=serverAuth",
            "-addext", "keyUsage=critical,digitalSignature",
            "-keyout", str(directory / "server.key"), "-out", str(directory / "server.crt"),
        ],
        check=True, capture_output=True,
    )


def read_json(path):
    if path.is_symlink() or path.stat().st_mode & 0o077:
        raise ValueError(f"unsafe permissions or link: {path}")
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"invalid configuration: {path}")
    return value


def device_file(state, device):
    return state / "devices" / device / "config.json"


def access_paths(device):
    return f"/published:ro,/handoffs:ro,/inbox:ro,/handoffs/{device}:rw,/inbox/{device}:rw"


def check_settings(state):
    if state.is_symlink() or state.stat().st_mode & 0o077 or state.stat().st_uid != os.getuid():
        raise ValueError(f"state must be an owner-only directory: {state}")
    config = state / "dufs.yaml"
    settings = read_json(config)
    share = state / "share"
    if settings.get("serve-path") != str(share) or share.is_symlink() or not share.is_dir():
        raise ValueError("invalid, relocated or linked Dufs share")
    auth = settings.get("auth")
    if not isinstance(auth, list) or len(auth) != len(DEVICES):
        raise ValueError("invalid device list")
    for device, rule in zip(DEVICES, auth):
        if (not isinstance(rule, str) or not rule.startswith(f"{device}:$6$")
                or rule.partition("@")[2] != access_paths(device)):
            raise ValueError("invalid access configuration")
    if any(settings.get(key) for key in ("allow-all", "allow-symlink", "allow-delete", "enable-cors")):
        raise ValueError("refusing unsafe Dufs permissions")
    for key, name in (("tls-key", "server.key"), ("tls-cert", "server.crt")):
        path = state / name
        if settings.get(key) != str(path) or path.is_symlink() or not path.is_file():
            raise ValueError("expected private WorkBrain TLS configuration")
    return config


def configure(state, *, host=None, port=None, renew=False, rotate=None, initial=False):
    if state.is_symlink() or state.stat().st_mode & 0o077 or state.stat().st_uid != os.getuid():
        raise ValueError(f"state must be an owner-only directory: {state}")
    previous = {} if initial else read_json(state / "dufs.yaml")
    if not host:
        host = LOOPBACK if initial else urlsplit(read_json(device_file(state, DEVICES[-1]))["url"]).hostname
    if port is None:
        port = previous.get("port", 17443)
    if not 1024 <= port <= 65535:
        raise ValueError("use a port between 1024 and 65535")
    binds, san = endpoint(host)
    if not initial:
        old = urlsplit(read_json(device_file(state, DEVICES[-1]))["url"]).hostname
        renew = renew or host != old or binds != previous["bind"]
    if initial:
        for name in ("knowledge", "rules", "workflows", "skills"):
            (state / "source" / name).mkdir(mode=0o700, parents=True)
        (state / "share/published").mkdir(mode=0o700, parents=True)
        for device in DEVICES:
            for prefix in ("devices", "share/handoffs", "share/inbox"):
                (state / prefix / device).mkdir(mode=0o700, parents=True)
    for prefix in ("devices", "share", "share/published", "share/inbox", "share/handoffs"):
        path = state / prefix
        if not path.is_dir() or path.is_symlink():
            raise ValueError(f"missing directory or symlink: {path}")
    auth = []
    configs = {}
    for device in DEVICES:
        path = device_file(state, device)
        if path.parent.is_symlink():
            raise ValueError(f"refusing to write into symlink: {path.parent}")
        password = secrets.token_urlsafe(32) if initial or device == rotate else read_json(path)["password"]
        if not re.fullmatch(r"[a-zA-Z0-9_-]{43}", password):
            raise ValueError(f"invalid password format for {device}")
        hashed = subprocess.run(
            ["openssl", "passwd", "-6", "-stdin"], input=password + "\n",
            text=True, check=True, capture_output=True,
        ).stdout.strip()
        if not hashed.startswith("$6$"):
            raise ValueError("OpenSSL failed to generate a password hash")
        auth.append(f"{device}:{hashed}@{access_paths(device)}")
        client_host = LOOPBACK if device == DEVICES[0] else host
        configs[path] = {
            "device": device, "url": f"https://{client_host}:{port}",
            "username": device, "password": password, "ca_file": "server.crt",
        }
    if initial or renew:
        with tempfile.TemporaryDirectory(dir=state) as tmp:
            make_certificate(Path(tmp), san)
            for name in ("server.crt", "server.key"):
                write_file(state / name, (Path(tmp) / name).read_bytes())
    cert = (state / "server.crt").read_bytes()
    for path, config in configs.items():
        write_file(path, config)
        write_file(path.parent / "server.crt", cert)
    # JSON syntax is also YAML. All secrets and server-side paths live outside share/.
    write_file(state / "dufs.yaml", {
        "serve-path": str(state / "share"), "bind": binds, "port": port, "auth": auth,
        "allow-upload": True, "allow-delete": False, "allow-symlink": False,
        "allow-all": False, "enable-cors": False, "allow-archive": False,
        "tls-cert": str(state / "server.crt"), "tls-key": str(state / "server.key"),
    })
    return f"https://{host}:{port}"


def initialize(state, host=None, port=None):
    # Never rotate a working deployment as a side effect of running init again.
    state.mkdir(mode=0o700, parents=True, exist_ok=False)
    try:
        return configure(state, initial=True, host=host, port=port)
    except Exception:
        # No running service can exist here yet. Leave nonempty state for inspection.
        if not any(state.iterdir()):
            state.rmdir()
        raise


def dufs_environment():
    return {k: v for k, v in os.environ.items() if not k.startswith("DUFS_")}


def executable(command):
    binary = shutil.which(command)
    if binary is None:
        raise ValueError("Dufs not found; pass --dufs /absolute/path/to/dufs")
    binary = str(Path(binary).resolve())
    env = dufs_environment()
    version = subprocess.check_output([binary, "--version"], text=True, env=env).strip()
    if version != "dufs 0.47.0":
        raise ValueError("expected Dufs 0.47.0; verify the binary version first")
    help_text = subprocess.check_output([binary, "--help"], text=True, env=env)
    if "--tls-cert" not in help_text or "--tls-key" not in help_text:
        raise ValueError("Dufs lacks TLS support; refusing plaintext startup")
    return binary


def unit_text(state, binary):
    def quoted(value):
        value = str(value)
        if not value.isprintable():
            raise ValueError("invalid systemd path")
        return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$") + '"'

    args = [sys.executable, Path(__file__).resolve(), "--state", state, "run", "--dufs", binary]
    return (
        "[Unit]\nDescription=WorkBrain HTTPS (Dufs)\n\n"
        "[Service]\nType=simple\nUMask=0077\nNoNewPrivileges=true\n"
        "Restart=on-failure\nRestartSec=10\n"
        f"ExecStart={' '.join(map(quoted, args))}\n\n"
        "[Install]\nWantedBy=default.target\n"
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, default=DEFAULT_STATE)
    sub = parser.add_subparsers(dest="action", required=True)
    for action in ("init", "configure"):
        p = sub.add_parser(action)
        p.add_argument("--host", help="private IPv4 or DNS name; init defaults to 127.0.0.1")
        p.add_argument("--port", type=int)
        if action == "configure":
            p.add_argument("--renew", action="store_true", help="replace TLS certificate and key")
            p.add_argument("--rotate", choices=DEVICES, help="replace one device password")
    for action in ("run", "install"):
        p = sub.add_parser(action)
        p.add_argument("--dufs", default="dufs")
    args = parser.parse_args()
    state = args.state.expanduser().absolute()
    os.umask(0o077)
    if args.action == "init":
        url = initialize(state, args.host, args.port)
        print(f"Initialized {state} for {url}. Not started.")
    elif args.action == "configure":
        url = configure(state, host=args.host, port=args.port, renew=args.renew, rotate=args.rotate)
        print(f"Configured {url}. Restart the service and refresh affected device profiles.")
    else:
        binary = executable(args.dufs)
        config = check_settings(state)
        if args.action == "run":
            os.execve(binary, [binary, "--config", str(config)], dufs_environment())
        unit = Path.home() / ".config/systemd/user/workbrain.service"
        unit.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        content = unit_text(state, binary)
        if unit.is_symlink() or (unit.exists() and unit.read_text(encoding="utf-8") != content):
            raise ValueError(f"refusing to overwrite existing unit: {unit}")
        write_file(unit, content.encode())
        print(f"Installed {unit}. Run systemctl --user daemon-reload, then enable --now workbrain.")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, KeyError, subprocess.CalledProcessError) as exc:
        sys.exit(f"WorkBrain server: {exc}")
