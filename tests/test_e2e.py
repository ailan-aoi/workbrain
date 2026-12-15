"""Opt-in HTTPS integration tests using an isolated loopback Dufs instance."""

import http.client
import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile

from server.bundle import bundle
from workbrain import assets, records
from workbrain.client import Client


ROOT = Path(__file__).resolve().parents[1]
DEVICES = ("ubuntu-01", "ubuntu-02", "windows-01", "windows-02")


@unittest.skipUnless(os.environ.get("DUFS_BIN"), "Set DUFS_BIN for real HTTPS integration tests")
class DufsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.state = self.root / "state"
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.port = sock.getsockname()[1]
        manage = [sys.executable, str(ROOT / "server" / "manage.py"), "--state", str(self.state)]
        subprocess.run(
            [*manage, "init", "--port", str(self.port)], check=True,
            stdout=subprocess.DEVNULL, timeout=15,
        )
        self.clients = {
            name: Client(self.state / "devices" / name / "config.json") for name in DEVICES
        }
        self.command = [*manage, "run", "--dufs", str(Path(os.environ["DUFS_BIN"]).expanduser().resolve())]
        self.start_server()

    def start_server(self):
        self.server = subprocess.Popen(
            self.command, stdout=subprocess.DEVNULL,
        )
        self.addCleanup(self.stop_server)
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            self.assertIsNone(self.server.poll(), "Dufs process exited during startup")
            try:
                self.clients["ubuntu-01"].list_dir("published")
                return
            except ConnectionRefusedError:
                time.sleep(0.05)
        self.fail("Dufs did not start on loopback")

    def stop_server(self):
        if self.server.poll() is None:
            self.server.terminate()
            try:
                self.server.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.server.kill()
                self.server.wait(timeout=5)

    def test_installed_cli_handoff_and_reconnect(self):
        source = self.state / "source"
        (source / "knowledge/检查.md").write_text("验收样例", encoding="utf-8")
        assets.publish(source, self.state / "share")
        packages = {f.stem: f for f in bundle(self.state)}

        def execute(device, *args, status=0, body=None, setup=False):
            user = self.root / device
            user.mkdir(exist_ok=True)
            env = dict(os.environ, HOME=str(user), USERPROFILE=str(user), PYTHONUTF8="1")
            env.pop("PYTHONPATH", None)
            if setup:
                with zipfile.ZipFile(packages[device]) as archive:
                    archive.extractall(user / "解压包")
                command = [str(user / "解压包/setup_device.py"), "--connect"]
            else:
                command = [str(user / ".workbrain/wb.py"), *args]
            result = subprocess.run(
                [sys.executable, *command], env=env, cwd=user, capture_output=True,
                timeout=20, input=body, encoding="utf-8",
            )
            self.assertEqual(result.returncode, status, result.stderr or result.stdout)
            if not setup:
                return json.loads(result.stdout)

        a, b = "windows-01", "ubuntu-02"
        execute(a, setup=True)
        execute(b, setup=True)
        self.assertTrue(execute(b, "status")["up_to_date"])
        self.assertTrue(execute(b, "search", "验收")["matches"])
        saved = execute(a, "save", "测试项目", "交接", body="第一份交接")
        self.assertEqual(execute(b, "resume", "测试项目")["records"][0]["id"], saved["id"])
        self.stop_server()
        report = execute(b, "save", "测试项目", "另一条", body="离线进度", status=2)
        self.assertEqual(report["pending"], 1)
        self.assertEqual(len(execute(b, "recent", "--offline")["records"]), 2)
        self.assertEqual(execute(b, "resume", "测试项目", "交接", "--offline")["records"][0]["body"],
                         "第一份交接")
        self.assertEqual(execute(b, "status", status=2)["pending"], 1)
        self.assertTrue(execute(b, "search", "验收")["matches"])
        self.start_server()
        self.assertEqual(execute(b, "flush")["sent"], 1)
        self.assertEqual(execute(b, "flush")["sent"], 0)
        self.assertEqual(execute(a, "resume", "测试项目", "另一条")["records"][0]["id"], report["id"])

    def test_release_permissions_and_unicode_paths(self):
        source = self.state / "source"
        note = Path("knowledge") / "配置 说明 #1.md"
        (source / note).write_text("请检查配置。\n", encoding="utf-8")
        skill = Path("skills") / "demo" / "SKILL.md"
        (source / skill).parent.mkdir()
        (source / skill).write_text("---\nname: demo\ndescription: 演示\n---\n", encoding="utf-8")
        release = assets.publish(source, self.state / "share")
        tls = ssl.create_default_context(cafile=str(self.state / "server.crt"))
        conn = http.client.HTTPSConnection("127.0.0.1", self.port, context=tls, timeout=5)
        try:
            conn.request("GET", "/published/latest.json")
            with conn.getresponse() as response:
                self.assertIn(response.status, (401, 403))
        finally:
            conn.close()
        for name, client in self.clients.items():
            with self.subTest(device=name):
                with self.assertRaisesRegex(OSError, r"HTTP (401|403)"):
                    client.put("published/proposal.md", b"not allowed")
                home = self.root / name
                self.assertEqual(assets.pull(client, home)["version"], release["version"])
                self.assertEqual((assets.current(home) / note).read_bytes(), (source / note).read_bytes())
                assets.install_skill(home, "demo", home / "skills")
                self.assertEqual((home / skill).read_bytes(), (source / skill).read_bytes())
                self.assertFalse(assets.pull(client, home)["changed"])
        self.assertFalse((self.state / "share/published/proposal.md").exists())

    def test_concurrent_writers_and_cross_device_recovery(self):
        def write(name):
            home = self.root / name
            for kind in records.KINDS:
                records.save(home, name, kind, "示例", "回归测试", f"# 进度\n来自 {name}")
            return records.flush(self.clients[name], home, name)

        with ThreadPoolExecutor(max_workers=len(DEVICES)) as pool:
            for result in pool.map(write, DEVICES):
                self.assertEqual(result, {"sent": 2, "pending": 0, "errors": []})
        for index, (name, client) in enumerate(self.clients.items()):
            other = DEVICES[index - 1]
            for kind in records.KINDS:
                with self.subTest(device=name, kind=kind):
                    with self.assertRaisesRegex(OSError, r"HTTP (401|403)"):
                        client.put(f"{kind}/{other}/proposal.json", b"not allowed")
                    home = self.root / name
                    self.assertEqual(
                        records.fetch(client, home, kind),
                        {"fetched": 3, "cached": 1, "errors": []},
                    )
                    history = records.history(home, kind, "示例", "回归测试")
                    self.assertEqual({item["device"] for item in history}, set(DEVICES))
                    self.assertEqual(len(history), 4)
                    self.assertTrue(all(not item["pending"] for item in history))
                    for item in history:
                        self.assertEqual(item["body"], "# 进度\n来自 " + item["device"])


if __name__ == "__main__":
    unittest.main()
