"""Append-only, content-checked handoffs and suggestions, with a local outbox."""

import hashlib
import json
import os
import re
import stat
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path


KINDS = ("handoffs", "inbox")
LIMIT = 256 * 1024
_DEVICE = re.compile(r"[a-z0-9][a-z0-9_-]{0,62}")
_NAME = re.compile(r"[0-9]{8}T[0-9]{12}Z-[0-9a-f]{64}\.json")
_FIELDS = {"id", "device", "kind", "created_at", "project", "task", "body"}
_SECRET = re.compile(
    r"""(?<![a-z0-9])(?:password|passwd|api[ _-]?key|(?:access[ _-]?)?token|"""
    r"""authorization|(?:client[ _-]?)?secret(?:[ _-]?key)?|密码|密钥)["']?\s*[:=：]\s*\S"""
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----|\bBearer\s+\S+"
    r"|\b(?:sk-|gh[pousr]_|github_pat_)[a-z0-9_-]{16,}|://[^/\s:@]+:[^/\s@]+@",
    re.I,
)


def _device(name):
    if not isinstance(name, str) or not _DEVICE.fullmatch(name) or re.fullmatch(
        r"con|prn|aux|nul|(?:com|lpt)[0-9]", name
    ):
        raise ValueError("Invalid device name")
    return name


def _kind(kind):
    if kind not in KINDS:
        raise ValueError("Invalid record type")
    return kind


def _inspect(path, directory=False):
    info = path.lstat()
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    if not expected(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError("Unexpected link or file type in record storage")
    if not directory and (info.st_size > LIMIT or info.st_nlink > 1):
        raise ValueError("Invalid record size or hard link")


def _directory(home, *parts):
    path = home.absolute().joinpath(*parts)
    for folder in (*reversed(path.parents), path):
        try:
            _inspect(folder, directory=True)
        except FileNotFoundError:
            folder.mkdir(mode=0o700, exist_ok=True)
            _inspect(folder, directory=True)
    return path


def _read(path):
    _inspect(path)
    with path.open("rb") as stream:
        return stream.read(LIMIT + 1)


def _store(path, data):
    try:
        if _read(path) != data:
            raise ValueError("Conflicting local record")
        return
    except FileNotFoundError:
        pass
    tmp = tempfile.NamedTemporaryFile(dir=path.parent, suffix=".part", delete=False)
    try:
        with tmp:
            tmp.write(data)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp.name, path)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


def _validate(record, kind, device):
    if not isinstance(record, dict) or record.keys() != _FIELDS or not all(
        isinstance(value, str) for value in record.values()
    ):
        raise ValueError("Invalid record fields")
    if record["kind"] != kind or record["device"] != device:
        raise ValueError("Record origin mismatch")
    if not re.fullmatch("[0-9a-f]{32}", record["id"]):
        raise ValueError("Invalid record ID")
    for key in ("project", "task", "body"):
        value = record[key]
        if not value.strip() or any(ord(c) < 32 and c not in "\r\n\t" for c in value):
            raise ValueError(f"Invalid {key}")
        if key != "body" and (len(value) > 180 or not value.isprintable()):
            raise ValueError(f"Invalid {key}")
        if _SECRET.search(value):
            raise ValueError("Possible secret detected; remove credentials before sharing")
    stamp = datetime.strptime(record["created_at"], "%Y-%m-%dT%H:%M:%S.%fZ")
    if stamp.isoformat(timespec="microseconds") + "Z" != record["created_at"]:
        raise ValueError("Non-canonical UTC timestamp")
    return stamp.strftime("%Y%m%dT%H%M%S%fZ")


def _encode(record):
    data = (json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n").encode()
    if len(data) > LIMIT:
        raise ValueError("Record exceeds 256 KiB")
    return data


def _filename(stamp, data):
    return f"{stamp}-{hashlib.sha256(data).hexdigest()}.json"


def _decode(data, name, kind, device):
    if len(data) > LIMIT or not _NAME.fullmatch(name):
        raise ValueError("Invalid record name or size")
    try:
        record = json.loads(data.decode("utf-8"))
        stamp = _validate(record, kind, device)
        if name != _filename(stamp, data) or _encode(record) != data:
            raise ValueError("Checksum mismatch")
    except (ValueError, RecursionError) as exc:
        raise ValueError("Invalid or incomplete record") from exc
    return record


def save(home: Path, device: str, kind: str, project: str, task: str, body: str) -> dict:
    """Queue one immutable record; only flush can confirm it was published."""
    record = {
        "id": uuid.uuid4().hex,
        "device": _device(device),
        "kind": _kind(kind),
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        "project": project.strip(),
        "task": task.strip(),
        "body": body,
    }
    stamp = _validate(record, kind, device)
    data = _encode(record)
    _store(_directory(home, "outbox", kind, device) / _filename(stamp, data), data)
    return record


def _pending(folder):
    return [item for item in folder.iterdir() if not item.name.endswith(".part")]


def flush(client, home: Path, device: str, *, record_id: str | None = None) -> dict:
    """Verify by reading back before removing a queued record, even after a retry."""
    sent = pending = 0
    errors = []
    for kind in KINDS:
        folder = _directory(home, "outbox", kind, _device(device))
        prefix = f"{kind}/{device}"
        existing = None
        for item in _pending(folder):
            if record_id is not None and sent:
                break
            try:
                data = _read(item)
                record = _decode(data, item.name, kind, device)
                if record_id is not None and record["id"] != record_id:
                    continue
                if existing is None:
                    try:
                        existing = set(client.list_dir(prefix))
                    except (OSError, ValueError) as exc:
                        errors.append(f"{prefix}: listing failed ({type(exc).__name__})")
                        break
                remote = f"{prefix}/{item.name}"
                # A previous PUT might have succeeded even if the response was lost.
                if item.name not in existing:
                    client.put(remote, data)
                if client.get(remote, limit=LIMIT) != data:
                    raise ValueError("Read-back mismatch")
                _store(_directory(home, "records", kind, device) / item.name, data)
                item.unlink(missing_ok=True)
                sent += 1
            except (OSError, ValueError) as exc:
                errors.append(f"{prefix}: upload not verified ({type(exc).__name__})")
        pending += len(_pending(folder))
    result = {"sent": sent, "pending": pending, "errors": errors}
    if record_id is not None:
        result["delivered"] = sent == 1
    return result


def fetch(client, home: Path, kind: str) -> dict:
    """Only cache fully verified snapshots. Network failures never clear the cache."""
    _kind(kind)
    fetched = cached = 0
    errors = []
    try:
        devices = client.list_dir(kind)
    except (OSError, ValueError) as exc:
        return {"fetched": 0, "cached": 0, "errors": [f"{kind}: listing failed ({type(exc).__name__})"]}
    for device in devices:
        try:
            folder = _directory(home, "records", kind, _device(device))
            prefix = f"{kind}/{device}"
            names = client.list_dir(prefix)
        except (OSError, ValueError) as exc:
            errors.append(f"{kind}: device listing failed ({type(exc).__name__})")
            continue
        for name in names:
            try:
                if not isinstance(name, str) or not _NAME.fullmatch(name):
                    raise ValueError("Unexpected remote name")
                local = folder / name
                try:
                    data = _read(local)
                except FileNotFoundError:
                    data = client.get(f"{prefix}/{name}", limit=LIMIT)
                    _decode(data, name, kind, device)
                    _store(local, data)
                    fetched += 1
                else:
                    _decode(data, name, kind, device)
                    cached += 1
            except (OSError, ValueError) as exc:
                errors.append(f"{prefix}: record unavailable ({type(exc).__name__})")
    return {"fetched": fetched, "cached": cached, "errors": errors}


def history(home: Path, kind: str, project: str | None = None, task: str | None = None,
            *, errors: list[str] | None = None) -> list[dict]:
    """Read local snapshots, including unsent work. Verified copies take precedence."""
    records = {}
    for area in ("outbox", "records"):
        root = _directory(home, area, _kind(kind))
        for folder in root.iterdir():
            device = _device(folder.name)
            _inspect(folder, directory=True)
            for path in _pending(folder):
                try:
                    record = _decode(_read(path), path.name, kind, device)
                except (OSError, ValueError) as exc:
                    if errors is None:
                        raise
                    name = path.name if _NAME.fullmatch(path.name) else "<invalid name>"
                    errors.append(f"{area}/{kind}/{device}/{name}: record unavailable ({type(exc).__name__})")
                    continue
                if project is not None and project != record["project"]:
                    continue
                if task is not None and task != record["task"]:
                    continue
                records[path.name] = dict(record, pending=area == "outbox")
    return [records[name] for name in sorted(records, reverse=True)]
