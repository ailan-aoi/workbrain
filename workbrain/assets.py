"""Immutable release bundles. Only a small JSON pointer is replaced in place."""

import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
import unicodedata
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath
from uuid import uuid4


SECTIONS = ("knowledge", "skills", "workflows", "rules")
MAX_FILE = 16 * 1024 * 1024
MAX_TOTAL = 128 * 1024 * 1024
MAX_MANIFEST = 4 * 1024 * 1024
MAX_COUNT = 10000


def _json(data):
    return (json.dumps(data, sort_keys=True, ensure_ascii=False) + "\n").encode()


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _component(name):
    if (not isinstance(name, str) or not name or name.startswith(".")
            or name.endswith((" ", ".")) or PureWindowsPath(name).is_reserved()
            or re.search(r'[\x00-\x1f<>:"/\\|?*]', name)
            or len(name.encode()) > 255):
        raise ValueError(f"Unsafe asset name: {name!r}")
    return name


def _identifier(name):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}", _component(name)):
        raise ValueError(f"Invalid identifier: {name!r}")
    return name


def _check(path):
    """Reject links, including Windows junctions on Python 3.10."""
    info = path.lstat()
    if (stat.S_ISLNK(info.st_mode) or
            getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError(f"Links are not allowed: {path}")
    return info


def _directory(path, create=False):
    path = Path(os.path.abspath(path))
    for part in (*reversed(path.parents), path):
        if create:
            part.mkdir(exist_ok=True)
        if not stat.S_ISDIR(_check(part).st_mode):
            raise ValueError(f"Expected directory: {part}")
    return path


def _read(path, limit):
    info = _check(path)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit:
        raise ValueError(f"Unsafe or oversized file: {path}")
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"Oversized file: {path}")
    return data


def _write_pointer(path, data):
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(_json(data))
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def _validate_files(files):
    if not isinstance(files, list) or not 0 < len(files) <= MAX_COUNT:
        raise ValueError("Empty or oversized release")
    total = 0
    seen = {}
    for entry in files:
        if (not isinstance(entry, dict) or set(entry) != {"path", "size", "sha256"}
                or not isinstance(entry["path"], str)):
            raise ValueError("Invalid file entry")
        path = entry["path"]
        parts = path.split("/")
        if len(parts) < 2 or len(parts) > 32 or parts[0] not in SECTIONS:
            raise ValueError(f"Invalid release path: {path!r}")
        for i, part in enumerate(parts, 1):
            _component(part)
            prefix = "/".join(parts[:i])
            key = unicodedata.normalize("NFC", prefix).casefold()
            if key in seen and (seen[key] != prefix or i == len(parts)):
                raise ValueError(f"Conflicting release path: {path!r}")
            seen[key] = prefix if i < len(parts) else None
        size = entry.get("size")
        checksum = entry.get("sha256")
        if (type(size) is not int or not 0 <= size <= MAX_FILE
                or not isinstance(checksum, str) or not re.fullmatch("[a-f0-9]{64}", checksum)):
            raise ValueError(f"Invalid release entry: {path!r}")
        total += size
        if total > MAX_TOTAL:
            raise ValueError("Release exceeds size limit")


def _walk(folder, depth=0):
    if depth > 32:
        raise ValueError("Asset directory too deep")
    for path in sorted(folder.iterdir()):
        _component(path.name)
        if stat.S_ISDIR(_check(path).st_mode):
            yield path, None
            yield from _walk(path, depth + 1)
        else:
            yield path, _read(path, MAX_FILE)


def _snapshot(folder, copy_to=None):
    files = []
    total = 0
    for path, data in _walk(folder):
        if data is None:
            continue
        total += len(data)
        if len(files) >= MAX_COUNT or total > MAX_TOTAL:
            raise ValueError("Release exceeds size limit")
        relative = path.relative_to(folder)
        files.append({"path": relative.as_posix(), "size": len(data), "sha256": _digest(data)})
        if copy_to:
            if (path.suffix.lower() in {".key", ".p12", ".pfx", ".pem", ".kdbx"}
                    or path.name.lower() in {"auth.json", "dufs.yaml", "id_rsa", "id_ed25519"}
                    or re.search(rb'-----BEGIN [A-Z ]*PRIVATE KEY-----|'
                                 rb'"(?:password|access_token|api_key|client_secret)"\s*:\s*"[^"]+',
                                 data, flags=re.I)):
                raise ValueError(f"请先移除疑似凭证：{relative}")
            dest = copy_to / relative
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
    return sorted(files, key=lambda entry: entry["path"])


def publish(source: Path, root: Path) -> dict:
    """Publish a dedicated reviewed directory; never include unrelated files."""
    source = _directory(source)
    if any(child.name not in SECTIONS for child in source.iterdir()):
        raise ValueError(f"Source must contain only: {', '.join(SECTIONS)}")
    base = Path(os.path.abspath(root)) / "published"
    if source in base.parents or base in source.parents or source == base:
        raise ValueError("Source and published directory must be separate")
    versions = _directory(base / "versions", create=True)
    version = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ-") + uuid4().hex[:12]
    # Keep staging data out of the served tree until validation is complete.
    with tempfile.TemporaryDirectory(dir=base.parent.parent) as tmp:
        stage = Path(tmp) / "bundle"
        files = _snapshot(source, stage / "files")
        _validate_files(files)
        manifest = _json({"version": version, "files": files})
        if len(manifest) > MAX_MANIFEST:
            raise ValueError("Release manifest too large")
        (stage / "manifest.json").write_bytes(manifest)
        stage.rename(versions / version)
    pointer = {"version": version, "manifest_sha256": _digest(manifest)}
    _write_pointer(base / "latest.json", pointer)
    return pointer


def _pointer(data):
    if not isinstance(data, dict) or not isinstance(data.get("manifest_sha256"), str):
        raise ValueError("Invalid release pointer")
    digest = data["manifest_sha256"]
    if not re.fullmatch("[a-f0-9]{64}", digest):
        raise ValueError("Invalid manifest SHA-256")
    return {"version": _identifier(data.get("version")), "manifest_sha256": digest}


def _manifest(raw, pointer):
    if len(raw) > MAX_MANIFEST or _digest(raw) != pointer["manifest_sha256"]:
        raise ValueError("Manifest SHA-256 mismatch")
    manifest = json.loads(raw)
    if not isinstance(manifest, dict) or manifest.get("version") != pointer["version"]:
        raise ValueError("Manifest version mismatch")
    files = manifest.get("files")
    _validate_files(files)
    return sorted(files, key=lambda item: item["path"])


def _verify(cache, pointer):
    bundle = _directory(cache / "versions" / pointer["version"])
    files = _manifest(_read(bundle / "manifest.json", MAX_MANIFEST), pointer)
    folder = _directory(bundle / "files")
    if _snapshot(folder) != files:
        raise ValueError(f"Cached files do not match release {pointer['version']}")
    return folder


def pull(client, home: Path) -> dict:
    """Keep the last good cache active until the whole new release verifies."""
    cache = _directory(home / "cache", create=True)
    state = cache / "current.json"
    pointer = _pointer(json.loads(client.get("published/latest.json", limit=4096)))
    version = pointer["version"]
    previous = _pointer(json.loads(_read(state, 4096))) if state.exists() else None
    versions = _directory(cache / "versions", create=True)
    if (versions / version).exists():
        _verify(cache, pointer)
    else:
        prefix = f"published/versions/{version}/"
        raw = client.get(prefix + "manifest.json", limit=MAX_MANIFEST)
        files = _manifest(raw, pointer)
        with tempfile.TemporaryDirectory(dir=versions) as tmp:
            stage = Path(tmp) / "bundle"
            for entry in files:
                name = entry["path"]
                data = client.get(prefix + "files/" + name, limit=entry["size"])
                if len(data) != entry["size"] or _digest(data) != entry["sha256"]:
                    raise ValueError(f"File SHA-256 mismatch: {name}")
                dest = stage / "files" / name
                dest.parent.mkdir(parents=True, exist_ok=True)
                with dest.open("xb") as out:
                    out.write(data)
            (stage / "manifest.json").write_bytes(raw)
            stage.rename(versions / version)
    if previous != pointer:
        _write_pointer(state, {**pointer, "previous": previous})
    return {**pointer, "changed": previous != pointer}


def current(home: Path) -> Path:
    cache = _directory(home / "cache")
    return _verify(cache, _pointer(json.loads(_read(cache / "current.json", 4096))))


def rollback(home: Path) -> dict:
    cache = _directory(home / "cache")
    state = cache / "current.json"
    data = json.loads(_read(state, 4096))
    active = _pointer(data)
    if not data.get("previous"):
        raise ValueError("No previous release")
    previous = _pointer(data["previous"])
    _verify(cache, previous)
    _write_pointer(state, {**previous, "previous": active})
    return previous


def _tree_hash(folder):
    # Include empty directories and untracked files to protect local additions.
    entries = {
        path.relative_to(folder).as_posix(): _digest(data) if data is not None else None
        for path, data in _walk(folder)
    }
    return _digest(_json(entries))


def install_skill(home: Path, name: str, skills_dir: Path) -> dict:
    """Install one explicitly selected skill. Track ownership outside the skill."""
    name = _identifier(name)
    files = current(home)
    source = _directory(files / "skills" / name)
    _read(source / "SKILL.md", MAX_FILE)
    if Path(os.path.abspath(skills_dir)).is_relative_to(os.path.abspath(home / "cache")):
        raise ValueError("Skills directory must be outside the release cache")
    target = _directory(skills_dir, create=True) / name
    receipts = _directory(home / "cache" / "installed", create=True)
    receipt = receipts / (_digest(os.fsencode(os.path.normcase(target))) + ".json")
    result = {"name": name, "path": str(target), "version": files.parent.name}
    expected = _tree_hash(source)
    exists = os.path.lexists(target)
    if exists:
        if not receipt.exists():
            raise ValueError(f"Not managed by WorkBrain: {target}")
        before = _tree_hash(_directory(target))
        if json.loads(_read(receipt, 4096)) != before:
            raise ValueError(f"Locally modified skill: {target}")
        if before == expected:
            return {**result, "changed": False}

    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        new = Path(tmp) / "new"
        shutil.copytree(source, new, symlinks=True)
        if _tree_hash(new) != expected:
            raise ValueError("Staged skill does not match source")
        backup = target.with_name(f".backup-{uuid4().hex}")
        if exists:
            target.rename(backup)
        try:
            if exists and _tree_hash(_directory(backup)) != before:
                raise ValueError(f"Locally modified skill: {target}")
            new.rename(target)
            try:
                _write_pointer(receipt, expected)
            except BaseException:
                target.rename(new)
                raise
        except BaseException:
            if exists:
                backup.rename(target)
            raise
        if exists:
            shutil.rmtree(backup)
    return {**result, "changed": True}
