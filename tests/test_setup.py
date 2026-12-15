import json
import os
from pathlib import Path
import shutil
import ssl
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from server.bundle import bundle
import setup_device as setup


class InstallerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Public trust anchors are only test fixtures. No network is used.
        certificates = ssl.create_default_context().get_ca_certs(binary_form=True)
        if len(certificates) < 2 and shutil.which("openssl"):
            with tempfile.TemporaryDirectory() as tmp:
                certs = []
                for name in ("first", "rotated"):
                    run = subprocess.run([
                        "openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt",
                        "ec_paramgen_curve:prime256v1", "-nodes", "-days", "1", "-subj",
                        f"/CN={name}", "-keyout", str(Path(tmp) / "test.key"),
                    ], check=True, capture_output=True)
                    certs.append(run.stdout)
                cls.cert, cls.other_cert = certs
                return
        if len(certificates) < 2:
            raise unittest.SkipTest("需要系统公开证书或 OpenSSL 用于离线测试")
        cls.cert, cls.other_cert = [
            ssl.DER_cert_to_PEM_cert(cert).encode() for cert in certificates[:2]
        ]

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.home = root / "用户 1"
        self.home.mkdir()
        self.source = root / "code"
        self.state = root / "state"
        self.state.mkdir(mode=0o700)
        self.agents = self.home / ".codex" / "AGENTS.md"
        self.agents.parent.mkdir()
        self.original = b"\xef\xbb\xbf# Preferences\r\nExisting instructions"
        self.agents.write_bytes(self.original)
        self.base = self.home / ".workbrain"
        self.skill = self.home / ".agents/skills/workbrain/SKILL.md"
        self.entry = self.source / "workbrain/__main__.py"
        self.entry.parent.mkdir(parents=True)
        self.entry.write_text("def main():\n    print('installed')\n    return 0\n")
        self.entry.with_name("__init__.py").touch()
        for module in ("assets.py", "client.py", "records.py"):
            self.entry.with_name(module).touch()
        self.entry.with_name("notes.txt").write_bytes(b"not for export")
        (self.source / "codex").mkdir()
        (self.source / "codex/SKILL.md").write_bytes(b"test skill")
        (self.source / "codex/AGENTS.fragment.md").write_bytes(b"workbrain instructions")
        (self.source / "接入说明.md").write_bytes(b"guide")
        shutil.copyfile(setup.__file__, self.source / "setup_device.py")
        (self.state / "server.key").write_bytes(b"server secret")
        for name in ("ubuntu-01", "windows-02"):
            folder = self.state / "devices" / name
            folder.mkdir(parents=True)
            cfg = {"device": name, "username": name, "password": f"{name}-secret",
                   "ca_file": "server.crt", "url": "https://127.0.0.1:17443"}
            (folder / "config.json").write_text(json.dumps(cfg))
            (folder / "server.crt").write_bytes(self.cert)
            (folder / "extra").write_bytes(b"not for export")
        self.config = self.state / "devices/ubuntu-01"

    def install(self, replace=False):
        return setup.install(self.source, self.config, self.home, replace)

    def test_archive_allowlist_and_isolated_entry_point(self):
        paths = bundle(self.state, self.source)
        self.assertEqual([p.name for p in paths], ["ubuntu-01.zip", "windows-02.zip"])
        for archive in paths:
            if os.name == "posix":
                self.assertEqual(archive.stat().st_mode & 0o777, 0o600)
            with zipfile.ZipFile(archive) as z:
                self.assertEqual(set(z.namelist()), {
                    "setup_device.py", "workbrain/__init__.py", "workbrain/__main__.py",
                    "workbrain/assets.py", "workbrain/client.py", "workbrain/records.py",
                    "config.json", "server.crt", "接入说明.md", "codex/SKILL.md",
                    "codex/AGENTS.fragment.md",
                })
                self.assertEqual(json.loads(z.read("config.json"))["password"],
                                 archive.stem + "-secret")
                extracted = self.home / archive.stem
                z.extractall(extracted)
        env = {**os.environ, "HOME": str(self.home), "USERPROFILE": str(self.home)}
        subprocess.run([sys.executable, "-B", str(extracted / "setup_device.py")],
                       cwd=self.home, env=env, check=True, capture_output=True)
        run = subprocess.run([sys.executable, "-B", str(self.base / "wb.py")],
                             cwd=self.home, env=env, check=True, capture_output=True)
        self.assertEqual(run.stdout.strip(), b"installed")
        self.assertEqual(json.loads((self.base / "config.json").read_bytes())["device"], "windows-02")
        if os.name == "posix":
            self.assertEqual((self.base / "config.json").stat().st_mode & 0o777, 0o600)

    def test_incomplete_client_refused_before_writing(self):
        self.entry.with_name("client.py").unlink()
        with self.assertRaisesRegex(ValueError, "安装包不完整"):
            self.install()
        self.assertFalse(self.base.exists())
        self.assertFalse(self.skill.exists())
        self.assertEqual(self.agents.read_bytes(), self.original)

    def test_idempotence_and_approved_upgrade_preserve_unmanaged_bytes(self):
        self.assertEqual(self.install(), ("ubuntu-01", True))
        self.assertEqual(self.install(), ("ubuntu-01", False))
        suffix = b"\r\nExtra user instructions\n"
        self.agents.write_bytes(self.agents.read_bytes() + suffix)
        (self.source / "codex/AGENTS.fragment.md").write_bytes(b"updated")
        (self.source / "codex/SKILL.md").write_bytes(b"new skill")
        self.assertTrue(self.install()[1])
        self.assertEqual(self.skill.read_bytes(), b"new skill")
        data = self.agents.read_bytes()
        self.assertEqual(data.count(setup.BEGIN), 1)
        self.assertIn(b"updated", data)
        self.assertTrue(data.startswith(self.original))
        self.assertTrue(data.endswith(suffix))

    def test_refuse_changes_to_managed_files_and_unowned_installation(self):
        (self.base / "workbrain").mkdir(parents=True)
        target = self.base / "workbrain/__main__.py"
        target.write_bytes(b"my existing file")
        with self.assertRaises(ValueError):
            self.install()
        self.assertFalse(self.skill.exists())
        self.assertEqual(self.agents.read_bytes(), self.original)
        target.unlink()
        self.install()
        self.skill.write_bytes(b"private edit")
        with self.assertRaises(ValueError):
            self.install(True)
        self.assertEqual(self.skill.read_bytes(), b"private edit")

    def test_refuse_modified_fragment(self):
        self.install()
        changed = self.agents.read_bytes().replace(b"workbrain instructions", b"user edit")
        self.agents.write_bytes(changed)
        with self.assertRaises(ValueError):
            self.install()
        self.assertEqual(self.agents.read_bytes(), changed)

    def test_only_explicit_same_device_rotation(self):
        self.install()
        (self.config / "server.crt").write_bytes(self.other_cert)
        with self.assertRaisesRegex(ValueError, "--replace-config"):
            self.install()
        self.assertEqual((self.base / "server.crt").read_bytes(), self.cert)
        self.install(True)
        self.assertEqual((self.base / "server.crt").read_bytes(), self.other_cert)
        self.config = self.config.with_name("windows-02")
        with self.assertRaises(ValueError):
            self.install(True)
        self.assertIn(b"ubuntu-01-secret", (self.base / "config.json").read_bytes())

    def test_reject_swapped_profile_and_private_key_in_certificate(self):
        other = self.config.with_name("windows-02")
        shutil.copyfile(other / "config.json", self.config / "config.json")
        with self.assertRaises(ValueError):
            bundle(self.state, self.source)
        self.assertFalse(list((self.state / "packages").glob("*.zip")))
        (other / "server.crt").write_bytes(self.cert + b"-----BEGIN PRIVATE KEY-----")
        with self.assertRaises(ValueError):
            setup.profile(other)

    def test_refuse_linked_package_or_target(self):
        redirected = self.home / "elsewhere"
        redirected.mkdir()
        try:
            self.base.symlink_to(redirected, target_is_directory=True)
        except OSError as exc:
            self.skipTest(str(exc))
        with self.assertRaises(ValueError):
            self.install()
        self.assertFalse(list(redirected.iterdir()))
        (self.source / "workbrain/other.py").symlink_to(self.state / "server.key")
        with self.assertRaises(ValueError):
            bundle(self.state, self.source)

    def test_failed_write_restores_old_files_and_allows_retry(self):
        replace = setup._replace

        def fail_on_receipt(path, content):
            if path.name == ".installation.json":
                raise OSError("simulated failure")
            replace(path, content)

        with patch.object(setup, "_replace", side_effect=fail_on_receipt):
            with self.assertRaises(OSError):
                self.install()
        self.assertEqual(self.agents.read_bytes(), self.original)
        self.assertFalse(self.skill.exists())
        self.install()
