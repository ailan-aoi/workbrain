import hashlib
import json
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from workbrain import records


class FileServer:
    """In-memory server that forbids replacing an existing record."""

    def __init__(self):
        self.files = {}
        self.calls = []
        self.offline = False
        self.lose_response = False
        self.corrupt_get = False

    def list_dir(self, path):
        self.calls.append(("list", path))
        if self.offline:
            raise OSError("Network failure with credentials: should not leak")
        prefix = path + "/"
        return sorted({p[len(prefix):].split("/")[0] for p in self.files if p.startswith(prefix)})

    def put(self, path, data):
        self.calls.append(("put", path))
        if path in self.files:
            raise OSError("Cannot replace remote records")
        self.files[path] = data
        if self.lose_response:
            raise OSError("Lost response")

    def get(self, path, limit):
        self.calls.append(("get", path))
        data = self.files[path]
        if len(data) > limit:
            raise OSError("Too big")
        return data[:20] if self.corrupt_get else data


class RecordsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.home = self.root / "ubuntu"
        self.other = self.root / "win"
        self.server = FileServer()

    def save(self, home=None, device="ubuntu-01", kind="handoffs", task="编码"):
        return records.save(home or self.home, device, kind, "测试", task, "# 下一步\n验证文档\n")

    def test_two_devices_contribute_without_overwriting_and_cache_survives_offline(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(self.save)
            second = pool.submit(self.save, self.other, "win-02")
        saved = [first.result(), second.result()]
        self.assertEqual(self.server.files, {})
        for home, device in ((self.home, "ubuntu-01"), (self.other, "win-02")):
            self.assertEqual(records.flush(self.server, home, device), {"sent": 1, "pending": 0, "errors": []})
        self.assertEqual(len(self.server.files), 2)
        result = records.fetch(self.server, self.other, "handoffs")
        self.assertEqual(result, {"fetched": 1, "cached": 1, "errors": []})
        before = records.history(self.other, "handoffs")
        self.assertEqual({item["id"] for item in before}, {item["id"] for item in saved})
        self.assertEqual([item["created_at"] for item in before], sorted(
            (item["created_at"] for item in saved), reverse=True
        ))
        self.assertEqual(before[0]["body"], saved[0]["body"])
        self.assertFalse(any(item["pending"] for item in before))
        self.server.calls.clear()
        self.assertEqual(records.fetch(self.server, self.other, "handoffs")["cached"], 2)
        self.assertNotIn("get", [method for method, _ in self.server.calls])
        self.server.offline = True
        self.assertTrue(records.fetch(self.server, self.other, "handoffs")["errors"])
        self.assertEqual(records.history(self.other, "handoffs"), before)

    def test_local_queue_is_durable_and_isolated_by_kind_device_and_task(self):
        self.save()
        self.save(kind="inbox")
        self.save(task="另一个任务")
        self.assertEqual(len(records.history(self.home, "handoffs", "测试", "编码")), 1)
        self.assertEqual(records.history(self.home, "handoffs", "其他"), [])
        self.assertEqual(len(records.history(self.home, "inbox")), 1)
        self.assertEqual(records.flush(self.server, self.home, "win-02")["sent"], 0)
        self.server.offline = True
        failure = records.flush(self.server, self.home, "ubuntu-01")
        self.assertTrue(failure["errors"])
        self.assertNotIn("credentials", str(failure))
        self.assertEqual(failure["pending"], 3)
        self.assertTrue(records.history(self.home, "inbox")[0]["pending"])
        self.server.offline = False
        self.assertEqual(records.flush(self.server, self.home, "ubuntu-01")["sent"], 3)
        self.assertEqual(records.flush(self.server, self.home, "ubuntu-01")["sent"], 0)
        self.assertEqual(records.fetch(self.server, self.other, "inbox")["fetched"], 1)
        self.assertEqual(records.history(self.other, "handoffs"), [])

    def test_lost_response_and_failed_readback_do_not_drop_or_duplicate_records(self):
        self.save()
        self.server.lose_response = True
        self.assertEqual(records.flush(self.server, self.home, "ubuntu-01")["pending"], 1)
        self.server.corrupt_get = True
        self.assertEqual(records.flush(self.server, self.home, "ubuntu-01")["pending"], 1)
        self.server.corrupt_get = False
        self.assertEqual(records.flush(self.server, self.home, "ubuntu-01")["sent"], 1)
        self.assertEqual(len(records.history(self.home, "handoffs")), 1)
        self.assertEqual([method for method, _ in self.server.calls].count("put"), 1)

    def test_flush_one_record_requires_readback_and_preserves_other_queued_work(self):
        self.save(task="旧任务")
        self.save(kind="inbox")
        chosen = self.save(task="要交接的任务")
        self.server.corrupt_get = True
        result = records.flush(self.server, self.home, "ubuntu-01", record_id=chosen["id"])
        self.assertFalse(result["delivered"])
        self.assertTrue(result["errors"])
        self.assertEqual((result["sent"], result["pending"]), (0, 3))
        self.assertEqual([json.loads(data)["id"] for data in self.server.files.values()], [chosen["id"]])
        self.server.corrupt_get = False
        result = records.flush(self.server, self.home, "ubuntu-01", record_id=chosen["id"])
        self.assertEqual(result, {"delivered": True, "sent": 1, "pending": 2, "errors": []})
        self.assertEqual(len(self.server.files), 1)
        missing = records.flush(self.server, self.home, "ubuntu-01", record_id="0" * 32)
        self.assertFalse(missing["delivered"])
        self.assertEqual(missing["pending"], 2)
        self.assertEqual(len(self.server.files), 1)
        self.assertEqual(records.flush(self.server, self.home, "ubuntu-01"), {
            "sent": 2, "pending": 0, "errors": [],
        })

    def test_history_can_skip_corrupt_cache_without_repairing_it(self):
        self.save()
        records.flush(self.server, self.home, "ubuntu-01")
        path = next((self.home / "records").rglob("*.json"))
        path.write_bytes(b"damaged")
        valid = records.save(self.home, "ubuntu-01", "handoffs", "其他项目", "继续", "已验证")
        records.flush(self.server, self.home, "ubuntu-01")
        with self.assertRaises(ValueError):
            records.history(self.home, "handoffs")
        errors = []
        history = records.history(self.home, "handoffs", "其他项目", errors=errors)
        self.assertEqual([record["id"] for record in history], [valid["id"]])
        self.assertEqual(len(errors), 1)
        self.assertEqual(path.read_bytes(), b"damaged")
        (path.parent.parent / "win-01").write_bytes(b"expected directory")
        with self.assertRaises(ValueError):
            records.history(self.home, "handoffs", errors=errors)

    def test_incomplete_or_modified_content_not_cached_but_can_be_retried(self):
        self.save()
        records.flush(self.server, self.home, "ubuntu-01")
        path, original = next(iter(self.server.files.items()))
        for invalid in (original[:30], original.replace(b"ubuntu-01", b"ubuntu-02"),
                        original.replace("文档".encode(), "凭据".encode())):
            self.server.files[path] = invalid
            self.assertTrue(records.fetch(self.server, self.other, "handoffs")["errors"])
            self.assertEqual(records.history(self.other, "handoffs"), [])
        self.server.files[path] = original
        self.assertEqual(records.fetch(self.server, self.other, "handoffs")["fetched"], 1)

    def test_ownership_and_schema_checked_even_with_valid_digest(self):
        self.save()
        records.flush(self.server, self.home, "ubuntu-01")
        path, data = self.server.files.popitem()
        self.server.files[path.replace("ubuntu-01", "win-02")] = data
        malformed = json.loads(data)
        malformed["body"] = ["not", "text"]
        raw = (json.dumps(malformed, ensure_ascii=False, sort_keys=True) + "\n").encode()
        self.server.files[path.replace(hashlib.sha256(data).hexdigest(), hashlib.sha256(raw).hexdigest())] = raw
        result = records.fetch(self.server, self.other, "handoffs")
        self.assertEqual(len(result["errors"]), 2)
        self.assertEqual(records.history(self.other, "handoffs"), [])

    def test_untrusted_paths_and_device_names_are_never_used(self):
        self.server.files["handoffs/../secret"] = b""
        self.server.files["handoffs/win-02/..\\outside"] = b""
        result = records.fetch(self.server, self.home, "handoffs")
        self.assertEqual(len(result["errors"]), 2)
        self.assertEqual(self.server.calls, [("list", "handoffs"), ("list", "handoffs/win-02")])
        for device in ("..", "a/b", "con", "nul", "lpt1", "C:\\test", "bad\n"):
            with self.subTest(device=device), self.assertRaises(ValueError):
                self.save(device=device)
        with self.assertRaises(ValueError):
            self.save(kind="../records")

    def test_secret_controls_and_oversize_payloads_fail_before_queueing(self):
        for body in ("", "\0", "OPENAI_API_KEY=example", "-----BEGIN PRIVATE KEY-----",
                     "服务密码：example", "GITHUB_TOKEN=example", "SECRET_KEY=example",
                     "Bearer private", '{"password": "abc"}', "https://me:pwd@host/",
                     "测" * (records.LIMIT // 3)):
            with self.subTest(length=len(body)), self.assertRaises(ValueError):
                records.save(self.home, "win-01", "inbox", "知识", "笔记", body)
        self.assertFalse(self.home.exists())

    @unittest.skipIf(os.name == "nt", "Windows symlink creation may need privileges")
    def test_linked_directories_and_outbox_files_are_rejected(self):
        self.home.mkdir()
        self.other.mkdir()
        link = self.home / "outbox"
        link.symlink_to(self.other, target_is_directory=True)
        with self.assertRaises(ValueError):
            self.save()
        with self.assertRaises(ValueError):
            self.save(home=link / "client")
        self.assertEqual(list(self.other.iterdir()), [])
        link.unlink()
        self.save()
        path = next(link.rglob("*.json"))
        target = self.other / "secret"
        path.rename(target)
        path.symlink_to(target)
        result = records.flush(self.server, self.home, "ubuntu-01")
        self.assertTrue(result["errors"])
        self.assertEqual(self.server.files, {})
        self.assertTrue(target.exists())
        with self.assertRaises(ValueError):
            records.history(self.home, "handoffs")


if __name__ == "__main__":
    unittest.main()
