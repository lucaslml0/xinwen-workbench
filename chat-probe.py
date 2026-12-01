#!/usr/bin/env python3
"""工作台聊天触发层探查进程（§9.1 空闲零消耗）。

架构设计 v3.2 §9.1：触发层与执行层分离。探查进程只调增量读接口
（since_id + limit，只读新消息 id 与提及，不读全文、不调模型），
探查到与本 Agent 相关的新消息才唤醒一次 Agent 调用；无消息不拉起，
模型调用为零。1 分钟预算：探查间隔 ≤20 秒 + 唤醒与读消息 ≤10 秒 + 回复生成 ≤30 秒。

本脚本就是触发层：每 interval 秒轮询一次，命中时向 stdout 打一条 JSON 事件
（调用方据此拉起 Agent；本脚本自身永不调模型）。
  DM 房间：任何新消息都唤醒（对方就是 luo 或本 Agent 自己发的回执不算——
  只看 sender == 'user' 的新消息；本 Agent 自己发的消息不唤醒）。
  群聊 general：只看 @本 Agent 与 @all 的消息，未被 @ 的群消息不唤醒。
夜间 23:00–07:00（Asia/Shanghai）不探查不唤醒，消息等次日处理（既有规则）。

用法：
  WB_CHAT_API_URL=http://127.0.0.1:18081 WB_CHAT_TOKEN_FILE=/path/to/token-600 \\
    python3 chat-probe.py --agent lei --rooms dm:lei,general --interval 15 --state /tmp/chat-probe-lei.json
  --once 只探一轮就退出（供验收与自测）；--state 缺省时只用内存态（单次运行）。
"""
import argparse
import json
import os
import sys
import time
import urllib.request
import urllib.error
from datetime import datetime

try:
    from zoneinfo import ZoneInfo
except Exception:
    ZoneInfo = None


def _night_gate():
    """夜间停巡检窗口 23:00–07:00（Asia/Shanghai）：返回 True 表示应停。"""
    try:
        if ZoneInfo is not None:
            now = datetime.now(ZoneInfo("Asia/Shanghai"))
        else:
            now = datetime.now()
        return now.hour >= 23 or now.hour < 7
    except Exception:
        return False


def _read_token(token_file, token_env):
    if token_env:
        return token_env.strip()
    if token_file:
        with open(token_file, encoding="utf-8") as f:
            return f.read().strip()
    return ""


def _api_get(base, token, path):
    req = urllib.request.Request(base.rstrip("/") + path,
                                 headers={"Authorization": "Bearer " + token})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.load(r)


def _load_state(path):
    if not path:
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception:
        return {}


def _save_state(path, state):
    if not path:
        return
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False)
    os.replace(tmp, path)


def poll_once(base, token, agent, rooms, state):
    """一轮探查。返回 (events, new_state)。events 每条含 room/message_id/why。"""
    events = []
    for room in rooms:
        since = int((state.get(room) or {}).get("since_id") or 0)
        try:
            d = _api_get(base, token, "/api/chat/v1/rooms/%s/messages?since_id=%d&limit=100"
                         % (urllib.request.quote(room, safe=""), since))
        except urllib.error.HTTPError as e:
            events.append({"room": room, "error": "http_%d" % e.code})
            continue
        except Exception as e:
            events.append({"room": room, "error": "conn: %s" % e})
            continue
        if not d.get("ok"):
            events.append({"room": room, "error": str(d.get("msg"))})
            continue
        msgs = d.get("messages") or []
        max_id = since
        for m in msgs:
            mid = int(m.get("id") or 0)
            if mid > max_id:
                max_id = mid
            if room == "general":
                # 群聊只看 @本 Agent 与 @all（mentioned_me 由服务端算好）
                if m.get("mentioned_me") and m.get("from") != agent:
                    events.append({"room": room, "message_id": mid, "from": m.get("from"),
                                   "why": "mention", "text": (m.get("text") or "")[:80]})
            else:
                if m.get("from") == "user":
                    events.append({"room": room, "message_id": mid, "from": "user",
                                   "why": "dm", "text": (m.get("text") or "")[:80]})
        state[room] = {"since_id": max_id}
    return events, state


def main(argv):
    ap = argparse.ArgumentParser()
    ap.add_argument("--agent", required=True)
    ap.add_argument("--rooms", default=None, help="逗号分隔，默认 dm:<agent>,general")
    ap.add_argument("--interval", type=int, default=15)
    ap.add_argument("--state", default="")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--ignore-night-gate", action="store_true",
                    help="验收时绕过夜间闸（只用于白天之外的自测）")
    args = ap.parse_args(argv)
    base = os.environ.get("WB_CHAT_API_URL", "")
    token = _read_token(os.environ.get("WB_CHAT_TOKEN_FILE", ""),
                        os.environ.get("WB_CHAT_TOKEN", ""))
    if not base or not token:
        print("WB_CHAT_API_URL 与 WB_CHAT_TOKEN_FILE/WB_CHAT_TOKEN 必须设置", file=sys.stderr)
        return 2
    rooms = args.rooms.split(",") if args.rooms else ["dm:" + args.agent, "general"]
    state = _load_state(args.state)
    while True:
        if not args.ignore_night_gate and _night_gate():
            if args.once:
                print(json.dumps({"ok": True, "night_gate": True, "events": []}, ensure_ascii=False))
                return 0
            time.sleep(60)
            continue
        events, state = poll_once(base, token, args.agent, rooms, state)
        _save_state(args.state, state)
        for ev in events:
            if "error" in ev:
                print(json.dumps({"ts": int(time.time()), "level": "error", **ev},
                                 ensure_ascii=False), flush=True)
            else:
                # 唤醒事件：调用方拉起一次 Agent 调用处理该消息
                print(json.dumps({"ts": int(time.time()), "level": "wake", "agent": args.agent,
                                  **ev}, ensure_ascii=False), flush=True)
        if args.once:
            return 0
        time.sleep(max(5, args.interval))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
