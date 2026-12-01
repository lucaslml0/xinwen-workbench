#!/usr/bin/env python3
"""工作台聊天数据库健康检查（盒子侧 / 探针远程）。

架构设计 v3.2 §9：每分钟轻量检查（quick_check 或等价轻量查询）；
派发器纳入健康检查：outbox 积压超过 100 条或最老 pending 超过 5 分钟，
/api/health 报 degraded 并报警。
退出码：0 正常，1 degraded，2 检查本身失败。
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from chat_db import ChatDB  # noqa: E402


def main():
    path = os.environ.get("WB_CHAT_DB")
    if not path:
        print(json.dumps({"ok": False, "error": "WB_CHAT_DB 未设置"}, ensure_ascii=False))
        return 2
    try:
        db = ChatDB(path)
        db.ensure_schema()
        h = db.health()
        db.close()
    except Exception as e:
        print(json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False))
        return 2
    print(json.dumps({"ok": h["ok"], "health": h}, ensure_ascii=False))
    return 0 if h["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
