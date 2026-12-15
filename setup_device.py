#!/usr/bin/env python3
"""Install or update one device from an extracted, trusted WorkBrain package."""

import argparse
from contextlib import suppress
import hashlib
import json
import os
from pathlib import Path
import re
import ssl
import stat
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit


SOURCE = Path(__file__).resolve().parent
PROFILE = ("config.json", "server.crt")
BEGIN = b"<!-- WorkBrain:begin -->"
END = b"<!-- WorkBrain:end -->"
ENTRY = b"""import sys
from workbrain.__main__ import main

if __name__ == "__main__":
    sys.exit(main())
"""


def digest(data):
    return hashlib.sha256(data).hexdigest()


def checked(path, directory=False):
    """Refuse symbolic links, NTFS junctions and special files."""
    info = path.lstat()
    valid = stat.S_ISDIR(info.st_mode) if directory else (
        stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    )
    if not valid or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError(f"不能使用链接或特殊文件：{path}")
    return path


def read(path):
    return checked(path).read_bytes()


def profile(folder):
    checked(folder, directory=True)
    data = {name: read(folder / name) for name in PROFILE}
    cfg = json.loads(data["config.json"])
    keys = {"device", "url", "username", "password", "ca_file"}
    if not isinstance(cfg, dict) or set(cfg) != keys or not all(
        isinstance(val, str) and val for val in cfg.values()
    ):
        raise ValueError("设备配置字段不完整或多余")
    url = urlsplit(cfg["url"])
    if (not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", cfg["device"])
            or cfg["username"] != cfg["device"] or cfg["ca_file"] != "server.crt"
            or url.scheme != "https" or not url.hostname or url.username is not None
            or url.query or url.fragment or url.path not in ("", "/") or url.port == 0):
        raise ValueError("设备名、账号、HTTPS 地址或证书位置无效")
    cert = data["server.crt"].decode("ascii")
    if not re.fullmatch(r"-----BEGIN CERTIFICATE-----[a-zA-Z0-9+/=\s]+-----END CERTIFICATE-----\s*", cert):
        raise ValueError("server.crt 只能包含一个公开证书")
    ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT).load_verify_locations(cadata=cert)
    return cfg["device"], data


def client_files(source):
    package = checked(source / "workbrain", directory=True)
    checked(source / "codex", directory=True)
    paths = [package / name for name in ("__init__.py", "__main__.py", "assets.py", "client.py", "records.py")]
    if not all(p.is_file() for p in paths):
        raise ValueError("安装包不完整，找不到 WorkBrain 程序")
    if set(package.glob("*.py")) != set(paths):
        raise ValueError("客户端存在未知的 Python 模块，请检查安装来源")
    files = {}
    for path in paths:
        if not path.stem.isidentifier():
            raise ValueError(f"无效模块名：{path.name}")
        data = read(path)
        compile(data, str(path), "exec")
        files["workbrain/" + path.name] = data
    for name in ("codex/SKILL.md", "codex/AGENTS.fragment.md"):
        files[name] = read(source / name)
        if not files[name].decode("utf-8").strip():
            raise ValueError(f"内容为空：{name}")
    return files


def _agents(existing, fragment, expected):
    fragment = fragment.strip()
    if BEGIN in fragment or END in fragment:
        raise ValueError("全局指令片段不应包含托管标记")
    block = b"\n".join((BEGIN, fragment, END))
    if expected is None:
        if BEGIN in existing or END in existing:
            raise ValueError("AGENTS.md 已有未托管的 WorkBrain 标记")
        separator = b"" if not existing else (b"\n" if existing.endswith(b"\n") else b"\n\n")
        return existing + separator + block + b"\n", digest(block)
    if existing.count(BEGIN) != 1 or existing.count(END) != 1:
        raise ValueError("AGENTS.md 托管标记丢失或重复")
    start = existing.index(BEGIN)
    end = existing.index(END) + len(END)
    if digest(existing[start:end]) != expected:
        raise ValueError("AGENTS.md 的 WorkBrain 片段已被修改，请先检查")
    return existing[:start] + block + existing[end:], digest(block)


def _replace(path, data):
    if data is None:
        path.unlink()
        return
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(data)
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def _existing(path, home):
    for folder in reversed(path.relative_to(home).parents):
        absolute = home / folder
        if os.path.lexists(absolute):
            checked(absolute, directory=True)
    return read(path) if os.path.lexists(path) else None


def install(source, config_dir, home, replace_config=False):
    device, credentials = profile(config_dir)
    files = client_files(source)
    base = home / ".workbrain"
    receipt = base / ".installation.json"
    previous = _existing(receipt, home)
    state = json.loads(previous) if previous is not None else {}
    if previous is not None and (
        not isinstance(state, dict) or not isinstance(state.get("files"), dict)
        or not isinstance(state.get("block"), str) or state.get("device") != device
    ):
        raise ValueError("安装记录无效或设备身份不同，拒绝替换")
    skill = home / ".agents/skills/workbrain/SKILL.md"
    if previous is None and os.path.lexists(skill.parent):
        raise ValueError(f"不覆盖现有 Skill 目录：{skill.parent}")
    targets = {skill: files.pop("codex/SKILL.md"), base / "wb.py": ENTRY}
    fragment = files.pop("codex/AGENTS.fragment.md")
    targets.update({base / name: data for name, data in {**files, **credentials}.items()})
    plan = []
    hashes = {}
    for path, data in targets.items():
        name = path.relative_to(home).as_posix()
        before = _existing(path, home)
        if before is not None and state.get("files", {}).get(name) != digest(before):
            raise ValueError(f"不覆盖未托管或已修改的文件：{path}")
        if before != data:
            if path.name in PROFILE and previous is not None and not replace_config:
                raise ValueError("设备配置或证书变化；核实设备包来源后再使用 --replace-config")
            plan.append((path, before, data))
        hashes[name] = digest(data)
    agents = home / ".codex/AGENTS.md"
    before = _existing(agents, home)
    updated, block_hash = _agents(before or b"", fragment, state.get("block"))
    if updated != before:
        plan.append((agents, before, updated))
    updated = json.dumps({"device": device, "files": hashes, "block": block_hash},
                         sort_keys=True, indent=2).encode()
    if previous != updated:
        plan.append((receipt, previous, updated))

    # Verify all targets before writing. Restore prior bytes if a later swap fails.
    completed = []
    created = set()
    try:
        for path, before, data in plan:
            if _existing(path, home) != before:
                raise ValueError(f"安装过程中目标被修改：{path}")
            for folder in path.relative_to(home).parents:
                if not os.path.lexists(home / folder):
                    created.add(home / folder)
            _replace(path, data)
            completed.append((path, before))
    except BaseException:
        for path, before in reversed(completed):
            _replace(path, before)
        for folder in sorted(created, key=lambda p: len(p.parts), reverse=True):
            with suppress(OSError):
                folder.rmdir()
        raise
    return device, bool(plan)


def main():
    for output in (sys.stdout, sys.stderr):
        if hasattr(output, "reconfigure"):
            output.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="为当前用户安装或更新 WorkBrain 和 Codex Skill")
    parser.add_argument("--config-dir", type=Path, default=SOURCE, help="设备配置和证书所在目录")
    parser.add_argument("--replace-config", action="store_true", help="允许更换同一设备的配置或证书")
    parser.add_argument("--connect", action="store_true", help="安装后验证 HTTPS 并拉取已发布的资料，不上传")
    args = parser.parse_args()
    if sys.version_info < (3, 10):
        parser.error("需要 Python 3.10 或更高版本")
    try:
        device, changed = install(SOURCE, args.config_dir.expanduser(), Path.home(), args.replace_config)
    except (OSError, ValueError, SyntaxError) as exc:
        parser.exit(1, f"WorkBrain 安装失败：{exc}\n")
    print(f"{device}：{'已安装或更新' if changed else '已是最新'}。请新开 Codex 会话。")
    prefix = "& " if os.name == "nt" else ""
    print(f'检查连接：{prefix}"{sys.executable}" "{Path.home() / ".workbrain/wb.py"}" status')
    if args.connect:
        sys.stdout.flush()
        result = subprocess.run([sys.executable, str(Path.home() / ".workbrain/wb.py"), "pull"])
        if result.returncode:
            parser.exit(2, "本机安装已完成，但首次同步失败；请确认内网连接、时间和设备包，恢复后重新运行。\n")


if __name__ == "__main__":
    main()
