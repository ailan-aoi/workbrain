#!/usr/bin/env python3
"""Bundle one private archive per device, never the server state directory."""

import argparse
import os
from pathlib import Path
import sys
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))

from setup_device import checked, client_files, digest, profile, read


def bundle(state, source=ROOT):
    checked(state, directory=True)
    if os.name == "posix" and (state.stat().st_mode & 0o077 or state.stat().st_uid != os.getuid()):
        raise ValueError("服务目录须归当前用户所有且仅本人可访问")
    devices = checked(state / "devices", directory=True)
    packages = state / "packages"
    packages.mkdir(mode=0o700, exist_ok=True)
    checked(packages, directory=True)
    if os.name == "posix" and packages.stat().st_mode & 0o077:
        raise ValueError("设备包目录不能对其他用户开放")
    common = client_files(source)
    for name in ("setup_device.py", "接入说明.md"):
        common[name] = read(source / name)
    archives = []
    with tempfile.TemporaryDirectory(dir=packages) as tmp:
        for folder in sorted(devices.iterdir()):
            device, private = profile(folder)
            if folder.name != device:
                raise ValueError(f"设备名与配置目录不一致：{folder.name}")
            output = packages / f"{device}.zip"
            if os.path.lexists(output):
                checked(output)
            staging = Path(tmp) / output.name
            with staging.open("xb") as out:
                staging.chmod(0o600)
                with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                    for name, content in {**common, **private}.items():
                        archive.writestr(name, content)
            archives.append(output)
        if not archives:
            raise ValueError("未找到设备配置")
        for output in archives:
            (Path(tmp) / output.name).replace(output)
    return archives


def main():
    parser = argparse.ArgumentParser(description="生成每台设备独立的 WorkBrain 接入包")
    parser.add_argument("--state", type=Path, default=Path.home() / ".local/share/workbrain-server",
                        help="服务端私有目录")
    args = parser.parse_args()
    try:
        for archive in bundle(args.state.expanduser()):
            print(f"{digest(read(archive))}  {archive}")
    except (OSError, ValueError, SyntaxError) as exc:
        parser.exit(1, f"WorkBrain 打包失败：{exc}\n")
    print("设备包含凭证，仅通过获批的私密渠道分发给对应设备。")


if __name__ == "__main__":
    main()
