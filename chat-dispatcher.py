#!/usr/bin/env python3
"""工作台聊天 outbox 派发器（盒子侧短进程）。

架构设计 v3.2 §5.4：写消息同一事务内写 outbox 记录；派发器扫表执行
（@all 展开写 mentions 表），单条失败只重试该条，3 次失败进 dead_letters。
运行方式：盒子侧每 5 秒跑一次短进程（`--once`），或常驻循环（默认）；
app.py 内也有同名逻辑的轻量线程，二者任选其一，不要同时跑。

用法（WB_CHAT_DB 指向数据库文件）：
  python3 chat-dispatcher.py --once            # 跑一轮就退出（供 cron/手动）
  python3 chat-dispatcher.py                   # 每 5 秒一轮，常驻
"""
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from chat_db import ChatDB  # noqa: E402


def main(argv):
    path = os.environ.get("WB_CHAT_DB")
    if not path:
        print("WB_CHAT_DB 未设置", file=sys.stderr)
        return 2
    once = "--once" in argv
    interval = 5
    for a in argv[1:]:
        if a.startswith("--interval="):
            interval = max(1, int(a.split("=", 1)[1]))
    db = ChatDB(path)
    db.ensure_schema()
    try:
        while True:
            try:
                results = db.dispatch_once()
                done = sum(1 for r in results if r.get("status") == "done")
                if results:
                    print(json.dumps({"ts": int(time.time()), "processed": len(results),
                                      "done": done, "results": results}, ensure_ascii=False),
                          flush=True)
            except Exception as e:
                print(json.dumps({"ts": int(time.time()), "error": str(e)}, ensure_ascii=False),
                      file=sys.stderr, flush=True)
            if once:
                return 0
            time.sleep(interval)
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main(sys.argv))
