import hashlib
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from workbrain import assets


class LocalClient:
    def __init__(self, root):
        self.root = root
        self.calls = []

    def get(self, path, limit):
        self.calls.append(path)
        data = (self.root / path).read_bytes()
        if len(data) > limit:
            raise OSError("Download too large")
        return data


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        work = Path(tmp.name)
        self.source = work / "source"
        self.root = work / "server"
        self.home = work / "client"
        self.skills = work / "skills"
        self.client = LocalClient(self.root)
        self.guide = self.source / "knowledge" / "测试 guide.md"
        self.guide.parent.mkdir(parents=True)
        self.guide.write_bytes(b"original")
        self.skill = self.source / "skills" / "demo" / "SKILL.md"
        self.skill.parent.mkdir(parents=True)
        self.skill.write_bytes(b"v1")
        self.latest = self.root / "published" / "latest.json"

    def publish(self):
        pointer = assets.publish(self.source, self.root)
        self.bundle = self.root / "published" / "versions" / pointer["version"]
        return pointer["version"]

    def pull(self):
        return assets.pull(self.client, self.home)

    def install(self):
        return assets.install_skill(self.home, "demo", self.skills)

    def test_update_offline_rollback_and_idempotent_pull(self):
        self.guide.with_name("empty.md").touch()
        first = self.publish()
        self.assertEqual(self.pull()["version"], first)
        with self.assertRaises(ValueError):
            assets.rollback(self.home)
        self.guide.write_bytes(b"revision")
        second = self.publish()
        self.assertNotEqual(first, second)
        self.assertTrue(self.pull()["changed"])
        self.client.calls.clear()
        self.assertFalse(self.pull()["changed"])
        self.assertEqual(self.client.calls, ["published/latest.json"])
        self.latest.unlink()
        self.assertEqual(assets.rollback(self.home)["version"], first)
        path = assets.current(self.home) / "knowledge" / self.guide.name
        self.assertEqual(path.read_bytes(), b"original")
        self.assertEqual(assets.rollback(self.home)["version"], second)

    def test_do_not_publish_device_secrets_or_expose_staging_files(self):
        first = self.publish()
        for name, data in [("server.key", b"key material"),
                           ("private.txt", b"-----BEGIN EC PRIVATE KEY-----"),
                           ("config.json", b'{"password": "unintended credential"}')]:
            private = self.guide.with_name(name)
            private.write_bytes(data)
            with self.assertRaises(ValueError):
                self.publish()
            private.unlink()
        self.assertEqual(json.loads(self.latest.read_bytes())["version"], first)
        self.assertEqual(list(self.bundle.parent.iterdir()), [self.bundle])

    def test_invalid_or_partial_download_preserves_active_release(self):
        first = self.publish()
        self.pull()
        second = self.publish()
        manifest = self.bundle / "manifest.json"
        original = manifest.read_bytes()
        manifest.write_bytes(original + b" ")
        with self.assertRaisesRegex(ValueError, "Manifest SHA"):
            self.pull()
        manifest.write_bytes(original)
        skill = self.bundle / "files" / "skills" / "demo" / "SKILL.md"
        skill.write_bytes(b"v2")
        with self.assertRaisesRegex(ValueError, "File SHA"):
            self.pull()
        skill.unlink()
        with self.assertRaises(OSError):
            self.pull()
        self.assertEqual(assets.current(self.home).parent.name, first)
        self.assertFalse((self.home / "cache" / "versions" / second).exists())
        skill.write_bytes(b"v1")
        self.assertEqual(self.pull()["version"], second)

    def test_disallow_invalid_remote_paths_before_downloading_payloads(self):
        version = self.publish()
        for name in ("../outside", "/root", "knowledge/../x", "unknown/x",
                     r"knowledge/..\x", "skills/c:/file", "knowledge/aux.txt",
                     "knowledge/NUL", "knowledge/.env", "knowledge/test.",
                     "rules//bad", "workflows/space ", "skills/a:stream",
                     "knowledge/测试 GUIDE.md", "knowledge/测试 guide.md",
                     "knowledge/测试 guide.md/child"):
            with self.subTest(name=name):
                files = [
                    {"path": path, "size": 1, "sha256": "0" * 64}
                    for path in ("knowledge/测试 guide.md", name)
                ]
                data = json.dumps({"version": version, "files": files}).encode()
                (self.bundle / "manifest.json").write_bytes(data)
                self.latest.write_text(json.dumps({
                    "version": version,
                    "manifest_sha256": hashlib.sha256(data).hexdigest(),
                }))
                self.client.calls.clear()
                with self.assertRaises(ValueError):
                    self.pull()
                self.assertEqual(len(self.client.calls), 2)
        self.latest.write_text(json.dumps({"version": "..", "manifest_sha256": "0" * 64}))
        with self.assertRaises(ValueError):
            self.pull()

    def test_refuse_unknown_source_files_without_changing_latest(self):
        first = self.publish()
        (self.source / "credentials.json").touch()
        with self.assertRaises(ValueError):
            self.publish()
        self.assertEqual(self.pull()["version"], first)

    def test_link_rejection(self):
        self.publish()
        self.pull()
        link = self.guide.parent / "outside"
        try:
            link.symlink_to(self.skills, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"symlink unavailable: {exc}")
        with self.assertRaises(ValueError):
            self.publish()
        link.unlink()
        os.link(self.skill, link)
        with self.assertRaises(ValueError):
            self.publish()
        link.unlink()
        self.skills.symlink_to(self.source, target_is_directory=True)
        with self.assertRaises(ValueError):
            self.install()
        self.assertFalse((self.source / "demo").exists())

    def test_skill_upgrade_rollback_and_local_edits(self):
        first = self.publish()
        self.pull()
        result = self.install()
        self.assertTrue(result["changed"])
        self.assertEqual(result["version"], first)
        self.assertFalse(self.install()["changed"])
        installed = self.skills / "demo" / "SKILL.md"
        self.skill.write_bytes(b"v2")
        self.publish()
        self.pull()
        self.assertEqual(installed.read_bytes(), b"v1")
        with patch.object(assets, "_write_pointer", side_effect=OSError):
            with self.assertRaises(OSError):
                self.install()
        self.assertEqual(installed.read_bytes(), b"v1")
        self.assertTrue(self.install()["changed"])
        self.assertEqual(installed.read_bytes(), b"v2")
        installed.write_bytes(b"my")
        with self.assertRaisesRegex(ValueError, "Locally modified"):
            self.install()
        self.assertEqual(installed.read_bytes(), b"my")

    def test_never_adopt_existing_unmanaged_skill(self):
        self.publish()
        self.pull()
        (self.skills / "demo").mkdir(parents=True)
        with self.assertRaisesRegex(ValueError, "Not managed"):
            self.install()
        with self.assertRaises(ValueError):
            assets.install_skill(self.home, "../demo", self.skills)

    def test_refuse_install_inside_cache(self):
        self.publish()
        self.pull()
        cache = assets.current(self.home)
        with self.assertRaises(ValueError):
            assets.install_skill(self.home, "demo", cache / "copy")
        self.assertFalse((cache / "copy").exists())

    def test_recheck_changes_made_while_staging(self):
        self.publish()
        self.pull()
        self.install()
        self.skill.write_bytes(b"v2")
        self.publish()
        self.pull()
        installed = self.skills / "demo" / "SKILL.md"
        copytree = assets.shutil.copytree

        def copy_during_edit(*args, **kwargs):
            installed.write_bytes(b"concurrent edit")
            return copytree(*args, **kwargs)

        with patch.object(assets.shutil, "copytree", side_effect=copy_during_edit):
            with self.assertRaisesRegex(ValueError, "Locally modified"):
                self.install()
        self.assertEqual(installed.read_bytes(), b"concurrent edit")

    def test_cache_integrity_checked_before_install_and_rollback(self):
        self.publish()
        self.pull()
        cached = assets.current(self.home) / "skills" / "demo" / "SKILL.md"
        cached.write_bytes(b"xx")
        with self.assertRaises(ValueError):
            self.install()
        latest = self.publish()
        self.pull()
        with self.assertRaises(ValueError):
            assets.rollback(self.home)
        self.assertEqual(assets.current(self.home).parent.name, latest)
