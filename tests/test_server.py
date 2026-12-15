import os
from pathlib import Path
import shutil
import ssl
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from server import manage


@unittest.skipUnless(os.name == "posix" and shutil.which("openssl"), "Linux server + OpenSSL")
class ServerTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name) / "private data"

    def client(self, name="ubuntu-01"):
        return manage.read_json(manage.device_file(self.state, name))

    def settings(self):
        return manage.read_json(self.state / "dufs.yaml")

    def test_private_tls_profiles_and_scoped_permissions(self):
        url = manage.initialize(self.state)
        self.assertEqual(url, "https://127.0.0.1:17443")
        cfg = self.settings()
        self.assertEqual(cfg["bind"], ["127.0.0.1"])
        self.assertEqual(cfg["serve-path"], str(self.state / "share"))
        self.assertTrue(cfg["allow-upload"])
        for key in ("allow-delete", "allow-all", "allow-symlink", "enable-cors"):
            self.assertFalse(cfg[key])
        self.assertEqual(len(cfg["auth"]), len(manage.DEVICES))
        passwords = set()
        for device, rule in zip(manage.DEVICES, cfg["auth"]):
            profile = self.client(device)
            self.assertEqual(profile["url"], url)
            self.assertEqual(profile["username"], device)
            self.assertEqual(profile["device"], device)
            passwords.add(profile["password"])
            account, rules = rule.split("@")
            self.assertTrue(account.startswith(f"{device}:$6$"))
            self.assertNotIn(profile["password"], rule)
            self.assertEqual(
                set(rules.split(",")),
                {"/published:ro", "/handoffs:ro", "/inbox:ro",
                 f"/handoffs/{device}:rw", f"/inbox/{device}:rw"},
            )
            ca = self.state / "devices" / device / profile["ca_file"]
            self.assertEqual(ca.read_bytes(), Path(cfg["tls-cert"]).read_bytes())
            ssl.create_default_context(cafile=str(ca))
        self.assertEqual(len(passwords), 4)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(cfg["tls-cert"], cfg["tls-key"])
        self.assertEqual((self.state / "server.key").stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.state.stat().st_mode & 0o777, 0o700)
        self.assertFalse(any(p.is_file() for p in (self.state / "share").rglob("*")))

    def test_init_never_replaces_state(self):
        manage.initialize(self.state)
        original = self.client()
        with self.assertRaises(FileExistsError):
            manage.initialize(self.state)
        self.assertEqual(self.client(), original)

    def test_launch_rejects_dangerous_config_and_relocated_share(self):
        manage.initialize(self.state)
        config = manage.check_settings(self.state)
        clean = self.settings()
        for change in ({"allow-all": True}, {"allow-delete": True}, {"auth": ["@/:rw"]}):
            manage.write_file(config, clean | change)
            with self.assertRaises(ValueError):
                manage.check_settings(self.state)
        manage.write_file(config, clean)
        (self.state / "share").rename(self.state / "other")
        (self.state / "share").symlink_to(self.state / "other")
        with self.assertRaises(ValueError):
            manage.check_settings(self.state)

    def test_switch_to_lan_and_rotate_one_password(self):
        manage.initialize(self.state)
        old_key = (self.state / "server.key").read_bytes()
        old_credentials = {d: self.client(d)["password"] for d in manage.DEVICES}
        manage.configure(self.state, host="192.168.20.5", port=23456)
        self.assertEqual(self.settings()["bind"], ["127.0.0.1", "192.168.20.5"])
        self.assertEqual(self.client()["url"], "https://127.0.0.1:23456")
        self.assertEqual(self.client("windows-01")["url"], "https://192.168.20.5:23456")
        self.assertNotEqual(old_key, (self.state / "server.key").read_bytes())
        cert = self.state / "server.crt"
        certificate = cert.read_bytes()
        for ip in self.settings()["bind"]:
            verified = subprocess.run(
                ["openssl", "verify", "-CAfile", cert, "-verify_ip", ip, "-purpose", "sslserver", cert],
                capture_output=True,
            )
            self.assertEqual(verified.returncode, 0, verified.stderr)
        manage.configure(self.state, rotate="windows-02")
        self.assertEqual(certificate, cert.read_bytes())
        for d in manage.DEVICES:
            self.assertEqual(self.client(d)["password"] == old_credentials[d], d != "windows-02")

    def test_unsafe_targets_and_public_state_fail_closed(self):
        for host in ("0.0.0.0", "::", "8.8.8.8", "../folder", "192.168.0.1,DNS:other"):
            with self.subTest(host=host), self.assertRaises(ValueError):
                manage.initialize(self.state, host=host)
            self.assertFalse(self.state.exists())
        for port in (80, 0, 65536):
            with self.assertRaises(ValueError):
                manage.initialize(self.state, port=port)
        manage.initialize(self.state)
        self.state.chmod(0o755)
        with self.assertRaises(ValueError):
            manage.configure(self.state, renew=True)

    def test_dns_is_bound_as_an_ip_address(self):
        with patch("socket.getaddrinfo", return_value=[(0, 0, 0, "", ("10.5.6.7", 0))]):
            bind, san = manage.endpoint("workbrain.corp")
        self.assertEqual(bind, ["127.0.0.1", "10.5.6.7"])
        self.assertIn("DNS:workbrain.corp", san)
        with patch("socket.getaddrinfo", return_value=[]), self.assertRaises(ValueError):
            manage.endpoint("workbrain.corp")

    def test_service_uses_same_guarded_launcher_and_no_credentials(self):
        unit = manage.unit_text(self.state, "/opt/dufs binary")
        self.assertIn('"/opt/dufs binary"', unit)
        self.assertIn(f'"{self.state}"', unit)
        self.assertIn('"run"', unit)
        self.assertNotIn("password", unit)
        with patch.dict(os.environ, {"DUFS_ALLOW_ALL": "true", "DUFS_SERVE_PATH": "/"}):
            self.assertFalse(any(k.startswith("DUFS_") for k in manage.dufs_environment()))
        with patch("shutil.which", return_value="/opt/dufs"):
            with patch("subprocess.check_output", side_effect=["dufs 0.47.0", "plain HTTP only"]):
                with self.assertRaisesRegex(ValueError, "TLS"):
                    manage.executable("dufs")


if __name__ == "__main__":
    unittest.main()
