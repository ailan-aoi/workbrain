"""Bounded, authenticated HTTPS requests to one Dufs endpoint."""

import base64
import http.client
import json
import os
import re
import ssl
from pathlib import Path
from urllib.parse import quote, urlsplit


def _path(name: str) -> str:
    parts = name.split("/")
    if any(p in ("", ".", "..") or "\\" in p or not p.isprintable() for p in parts):
        raise ValueError("无效的共享路径")
    return "/".join(quote(part, safe="") for part in parts)


class Client:
    def __init__(self, config_path: Path):
        if config_path.is_symlink() or not config_path.is_file():
            raise ValueError(f"缺少常规设备配置文件：{config_path}，请运行 setup_device.py")
        if os.name == "posix" and config_path.stat().st_mode & 0o077:
            raise ValueError(f"设备配置不可对其他人开放，请运行 chmod 600 {config_path}")
        cfg = json.loads(config_path.read_text(encoding="utf-8"))
        fields = ("device", "url", "username", "password", "ca_file")
        if not isinstance(cfg, dict) or not all(isinstance(cfg.get(k), str) and cfg[k] for k in fields):
            raise ValueError("设备配置不完整")
        self.device = cfg["device"]
        if not re.fullmatch("[a-z0-9][a-z0-9_-]{0,62}", self.device):
            raise ValueError("无效设备名")
        url = urlsplit(cfg["url"])
        if (url.scheme != "https" or not url.hostname or url.username is not None
                or url.query or url.fragment or url.path not in ("", "/") or url.port == 0):
            raise ValueError("服务地址必须是独立的 HTTPS 站点，不能包含凭证或路径")
        if cfg["ca_file"] != "server.crt":
            raise ValueError("只允许使用设备包中的 server.crt")
        self.url = cfg["url"].rstrip("/")
        self._endpoint = (url.hostname, url.port or 443)
        credentials = (cfg["username"] + ":" + cfg["password"]).encode()
        self._auth = "Basic " + base64.b64encode(credentials).decode("ascii")
        self._tls = ssl.create_default_context(cafile=str(config_path.with_name("server.crt")))
        self._tls.minimum_version = ssl.TLSVersion.TLSv1_2

    def _request(self, method, path, limit, body=None):
        # Do not send company data through environment proxies or follow redirects.
        connection = http.client.HTTPSConnection(*self._endpoint, context=self._tls, timeout=8)
        try:
            headers = {"Authorization": self._auth, "Cache-Control": "no-cache"}
            connection.request(method, "/" + path, body, headers)
            with connection.getresponse() as response:
                if not 200 <= response.status < 300:
                    raise OSError(f"Dufs {method}: HTTP {response.status}")
                data = response.read(limit + 1)
                if len(data) > limit:
                    raise ValueError("Dufs 返回的数据超过大小限制")
                return data
        except http.client.HTTPException as exc:
            raise OSError("Dufs 响应中断或格式无效") from exc
        finally:
            connection.close()

    def get(self, path: str, limit: int = 1024 * 1024) -> bytes:
        return self._request("GET", _path(path), limit)

    def put(self, path: str, data: bytes) -> None:
        self._request("PUT", _path(path), 65536, data)

    def list_dir(self, path: str) -> list[str]:
        data = json.loads(self._request("GET", _path(path) + "/?json", 8 * 1024 * 1024))
        entries = data.get("paths") if isinstance(data, dict) else data
        if not isinstance(entries, list):
            raise ValueError("无效的 Dufs 目录响应")
        names = []
        for entry in entries:
            name = entry.get("name") if isinstance(entry, dict) else None
            if not isinstance(name, str) or "/" in name:
                raise ValueError("无效的 Dufs 目录项")
            _path(name)
            names.append(name)
        return names
