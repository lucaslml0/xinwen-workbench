#!/usr/bin/env python3
"""工作台聊天令牌管理（盒子侧，SSH 登录后运行）。

架构设计 v3.2 §8：每位 Agent 一个独立令牌，服务端只存哈希（SHA-256 + 独立盐）；
首发走 SSH 自取：Agent 经现有 SSH 登录盒子自取自己的令牌，存放在沙盒内 600 权限的
凭据文件供定时脚本读取。令牌明文只在签发时打印一次，绝不写入工单、聊天或代码；
轮换周期 90 天、提前 7 天新旧并行、旧令牌到期吊销。

用法（WB_CHAT_DB 指向数据库文件）：
  python3 chat-token.py issue <agent> [room,room...] [--days=90]
      房间默认 dm:<agent>,general；打印 TOKEN=... 一次（请立即存入 600 凭据文件）。
  python3 chat-token.py revoke <agent>     # 吊销该 Agent 全部令牌
  python3 chat-token.py list               # 列出令牌元数据（不含哈希与明文）
  echo <token> | python3 chat-token.py check   # 校验一个令牌（从 stdin 读，避免进 argv/历史）
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from chat_db import ChatDB  # noqa: E402


def _db():
    path = os.environ.get("WB_CHAT_DB")
    if not path:
        print("WB_CHAT_DB 未设置：请指定数据库文件路径", file=sys.stderr)
        sys.exit(2)
    db = ChatDB(path)
    db.ensure_schema()
    return db


def main(argv):
    if len(argv) < 2:
        print(__doc__)
        return 2
    cmd = argv[1]
    db = _db()
    try:
        if cmd == "issue":
            if len(argv) < 3:
                print("usage: chat-token.py issue <agent> [room,room...] [--days N]", file=sys.stderr)
                return 2
            agent = argv[2]
            rooms = None
            days = 90
            args = argv[3:]
            i = 0
            while i < len(args):
                a = args[i]
                if a == "--days":
                    if i + 1 >= len(args):
                        print("usage: chat-token.py issue <agent> [room,room...] [--days N]", file=sys.stderr)
                        return 2
                    try:
                        days = int(args[i + 1])
                    except ValueError:
                        print("usage: chat-token.py issue <agent> [room,room...] [--days N]", file=sys.stderr)
                        return 2
                    i += 2
                elif a.startswith("--days="):
                    try:
                        days = int(a.split("=", 1)[1])
                    except ValueError:
                        print("usage: chat-token.py issue <agent> [room,room...] [--days N]", file=sys.stderr)
                        return 2
                    i += 1
                elif a.startswith("--"):
                    i += 1
                elif a:
                    rooms = [r.strip() for r in a.split(",") if r.strip()]
                    i += 1
                else:
                    i += 1
            if not rooms:
                rooms = ["dm:" + agent, "general"]
            token = db.create_token(agent, rooms, days=days)
            print("TOKEN=%s" % token)
            print("agent=%s rooms=%s expires_in_days=%d" % (agent, ",".join(rooms), days))
            print("注意：明文只显示这一次，请立即存入沙盒内 600 权限凭据文件，不要发进聊天或工单。")
            return 0
        if cmd == "revoke":
            if len(argv) < 3:
                print("usage: chat-token.py revoke <agent>", file=sys.stderr)
                return 2
            n = db.revoke_tokens(argv[2])
            print(json.dumps({"ok": True, "agent": argv[2], "revoked": n}, ensure_ascii=False))
            return 0
        if cmd == "list":
            print(json.dumps({"ok": True, "tokens": db.list_tokens()}, ensure_ascii=False, indent=2))
            return 0
        if cmd == "check":
            token = sys.stdin.read().strip()
            info = db.verify_token(token)
            print(json.dumps({"ok": bool(info), "info": info}, ensure_ascii=False))
            return 0 if info else 1
        print("unknown cmd: %s" % cmd, file=sys.stderr)
        return 2
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main(sys.argv))
