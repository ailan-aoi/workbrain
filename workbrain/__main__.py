"""WorkBrain CLI: JSON results, including explicit offline or pending state."""

import argparse
import json
import os
import sys
from pathlib import Path

from . import __version__, assets, records
from .client import Client


def parser():
    p = argparse.ArgumentParser(description="WorkBrain 公司内网知识与任务交接")
    p.add_argument("--version", action="version", version=__version__)
    p.add_argument("--home", type=Path, default=Path.home() / ".workbrain", help="本机客户端目录")
    commands = p.add_subparsers(dest="command", required=True)
    publish = commands.add_parser("publish", help="仅中心主机：发布已审核的 source 目录")
    publish.add_argument("--state", type=Path, default=Path.home() / ".local/share/workbrain-server")
    commands.add_parser("status", help="检查本地和远端版本、待发队列与连接")
    commands.add_parser("sync", help="更新资料、重试待发队列并获取交接记录和候选知识")
    commands.add_parser("pull", help="只更新资料缓存，不安装或运行技能")
    commands.add_parser("rollback", help="回退到上一个本地资料版本")
    commands.add_parser("skills", help="列出缓存中的可选技能")
    install = commands.add_parser("install-skill", help="安装或更新一个已审核的技能")
    install.add_argument("name")
    search = commands.add_parser("search", help="在本地知识、流程、规则、技能中搜索")
    search.add_argument("query")
    search.add_argument("--limit", type=int, default=12)
    commands.add_parser("flush", help="重试本机已经确认提交的待发记录")
    for cmd, label in (("save", "提交一份任务交接"), ("suggest", "提交候选知识")):
        sub = commands.add_parser(cmd, help=label)
        sub.add_argument("project")
        sub.add_argument("task")
        sub.add_argument("--file", type=Path, help="UTF-8 Markdown 文件；省略则从 stdin 读")
        sub.add_argument("--queue-only", action="store_true", help="下次 sync/flush 会发送")
    for cmd, label in (("recent", "列出最近交接"), ("resume", "恢复项目交接"), ("inbox", "查看候选知识")):
        sub = commands.add_parser(cmd, help=label)
        sub.add_argument("project", nargs=None if cmd == "resume" else "?")
        sub.add_argument("task", nargs="?")
        sub.add_argument("--offline", action="store_true", help="只读本机缓存")
        sub.add_argument("--limit", type=int, default=1 if cmd == "resume" else 10)
        sub.add_argument("--device", help="只看指定设备提交的记录")
    return p


def _search(home, query, limit):
    folder = assets.current(home)
    key = query.strip().casefold()
    if not key:
        raise ValueError("查询词不能为空")
    hits = []
    for path in sorted(folder.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in {".md", ".txt", ".yaml", ".yml", ".json"}:
            continue
        name = path.relative_to(folder).as_posix()
        lines = path.read_text(encoding="utf-8-sig", errors="replace").splitlines()
        for line_number, line in enumerate(lines, 1):
            index = line.casefold().find(key)
            if index >= 0:
                hits.append({"path": name, "line": line_number, "excerpt": line[max(0, index-60):index+160]})
                break
        else:
            if key in name.casefold():
                hits.append({"path": name})
        if len(hits) >= limit:
            break
    return {"root": str(folder), "matches": hits}


def _status(home, client):
    local = None
    if (home / "cache/current.json").exists():
        local = assets.current(home).parent.name
    result = {"device": client.device, "url": client.url, "local": local,
              "pending": sum(1 for _ in (home / "outbox").glob("*/*/*.json"))}
    try:
        pointer = json.loads(client.get("published/latest.json", limit=4096))
        if not isinstance(pointer, dict) or not isinstance(pointer.get("version"), str):
            raise ValueError("远程版本信息无效")
        result.update(remote=pointer["version"], up_to_date=local == pointer["version"])
        return result, 0
    except (ValueError, OSError) as exc:
        return {**result, "error": str(exc), "remote": None}, 2


def _history(home, client, args):
    kind = "inbox" if args.command == "inbox" else "handoffs"
    refresh = None if args.offline else records.fetch(client, home, kind)
    errors = refresh["errors"] if refresh else []
    rows = records.history(home, kind, args.project, args.task, errors=errors)
    if args.device:
        rows = [row for row in rows if row["device"] == args.device]
    result = {"source": "local" if not refresh or errors else "refreshed", "errors": errors}
    if args.command == "recent":
        for row in rows:
            row.pop("body")
    if args.command == "resume" and not args.task and len({row["task"] for row in rows}) > 1:
        result["other_tasks"] = list(dict.fromkeys(row["task"] for row in rows))[1:11]
    result["records"] = rows[:args.limit]
    return result, 2 if errors else (1 if args.command == "resume" and not rows else 0)


def run(args):
    cmd, home = args.command, args.home.expanduser().absolute()
    if not 1 <= getattr(args, "limit", 1) <= 100:
        raise ValueError("条数限制必须在 1 到 100 之间")
    if cmd == "publish":
        state = args.state.expanduser()
        if not (state / "dufs.yaml").is_file():
            raise ValueError("中心尚未初始化")
        return assets.publish(state / "source", state / "share"), 0
    if cmd == "rollback":
        return assets.rollback(home), 0
    if cmd == "skills":
        folder = assets.current(home) / "skills"
        return {"root": str(folder), "skills": sorted(p.parent.name for p in folder.glob("*/SKILL.md"))}, 0
    if cmd == "install-skill":
        if args.name.casefold() == "workbrain":
            raise ValueError("核心接入技能只能通过可信设备包更新")
        return assets.install_skill(home, args.name, Path.home() / ".agents/skills"), 0
    if cmd == "search":
        return _search(home, args.query, args.limit), 0
    if getattr(args, "offline", False):
        return _history(home, None, args)
    client = Client(home / "config.json")
    if cmd == "status":
        return _status(home, client)
    if cmd in ("resume", "recent", "inbox"):
        return _history(home, client, args)
    if cmd == "pull":
        return assets.pull(client, home), 0
    if cmd in ("save", "suggest"):
        kind = "handoffs" if cmd == "save" else "inbox"
        if args.file:
            with args.file.open("rb") as f:
                raw = f.read(records.LIMIT + 1)
        else:
            if sys.stdin.isatty():
                raise ValueError("请指定 --file，或通过管道传入 UTF-8 正文")
            raw = sys.stdin.buffer.read(records.LIMIT + 1)
        if len(raw) > records.LIMIT:
            raise ValueError("交接正文超过 256 KiB")
        row = records.save(home, client.device, kind, args.project, args.task, raw.decode("utf-8-sig"))
        result = {"id": row["id"], "device": client.device, "kind": kind}
        if args.queue_only:
            return {**result, "queued": True, "delivered": False}, 0
        report = records.flush(client, home, client.device, record_id=row["id"])
        return {**result, **report}, 0 if report["delivered"] and not report["errors"] else 2
    if cmd == "flush":
        report = records.flush(client, home, client.device)
        return report, 2 if report["errors"] or report["pending"] else 0
    if cmd == "sync":
        result = {}
        try:
            result["assets"] = assets.pull(client, home)
        except (OSError, ValueError) as exc:
            result["asset_error"] = str(exc)
        result["outbox"] = records.flush(client, home, client.device)
        for kind in records.KINDS:
            result[kind] = records.fetch(client, home, kind)
        failed = "asset_error" in result or result["outbox"]["pending"] or any(
            result[k]["errors"] for k in (*records.KINDS, "outbox")
        )
        return result, 2 if failed else 0
    raise ValueError("未知操作")


def main():
    if os.name == "posix":
        os.umask(0o077)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    args = parser().parse_args()
    try:
        result, status = run(args)
    except (OSError, ValueError, RecursionError) as exc:
        result, status = {"error": str(exc)}, 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return status


if __name__ == "__main__":
    sys.exit(main())
