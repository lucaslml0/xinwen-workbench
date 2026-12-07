#!/usr/bin/env python3
"""xinwen-workbench 聊天 helper（垫片版，架构设计 v3.2 §5.2）。

调用方式与旧版完全不变：
  python3 chat-helper.py read <agent>              # 输出 {"ok":true,"messages":[...]}
  python3 chat-helper.py append <agent> <b64>     # b64 是 JSON {"text": "..."}，from=agent，输出 {"ok":true,"id":N}
  python3 chat-helper.py readmark <agent> <who> <up_to>
  python3 chat-helper.py typing <agent> <0|1>
  python3 chat-helper.py heartbeat <agent>

两种模式：
  1) HTTP 模式（新平台）：设置 WB_CHAT_API_URL 且能读到令牌时启用，
     内部改调 /api/chat/v1 接口（增量读、令牌鉴权、按房间授权）。
     令牌来源：WB_CHAT_TOKEN_FILE（600 权限凭据文件，首选）或 WB_CHAT_TOKEN。
     房间：默认自己的 DM（dm:<agent>）；群聊用 WB_CHAT_ROOM=general 或
     在命令后加 --room=general 显式指定（§5.2：群聊需显式指定）。
     HTTP 模式下消息 id 是库全局 id，与 readmark 的 up_to 同一 id 空间。
     鉴权失败（401）：立即以退出码 3 退出且不回落（§8：401 立即唤醒处理，
     不按普通连通失败重试等待）；连通失败：WB_CHAT_FALLBACK=1（默认）
     时回落文件模式（切回 SSH 老路径的开关），=0 时直接报错退出 1。
  2) 文件模式（旧平台，默认）：行为与旧版逐字一致——history 用 fcntl 锁 +
     原子替换，read/typing 用 chat/read|typing/<agent>.json，
     心跳写 agent-bus/<agent>/status.json。CHAT_DIR 推断规则不变：
     helper 在 /opt/xinwen-workbench/ 时数据在 ./data，在 data/ 里时就是 ./。
"""
import base64
import fcntl
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

BASE = os.path.dirname(os.path.abspath(__file__))
CHAT_DIR = os.environ.get("WB_CHAT_DIR") or (
    os.path.join(BASE, "data", "chat") if os.path.isdir(os.path.join(BASE, "data")) else os.path.join(BASE, "chat")
)
# agent-bus 已与宿主机 /opt/shared/agent-bus 统一（容器内挂载到 /data/agent-bus）；优先用它，不存在时回落旧路径
BUS_DIR = os.environ.get("WB_BUS_DIR") or (
    "/opt/shared/agent-bus" if os.path.isdir("/opt/shared/agent-bus") else
    (os.path.join(BASE, "data", "agent-bus") if os.path.isdir(os.path.join(BASE, "data")) else os.path.join(BASE, "agent-bus"))
)
HISTORY_DIR = os.path.join(CHAT_DIR, "history")
LOCK_FILE = os.path.join(CHAT_DIR, "history.lock")

EXIT_AUTH = 3  # §8：401 立即唤醒处理，区别于普通失败


# ================= 文件模式（旧实现，行为不变） =================

def _lock():
    os.makedirs(CHAT_DIR, exist_ok=True)
    os.makedirs(HISTORY_DIR, exist_ok=True)
    return open(LOCK_FILE, "w")


def _hist_path(agent):
    return os.path.join(HISTORY_DIR, agent + ".json")


def _load(agent):
    try:
        with open(_hist_path(agent), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, list) else []
    except Exception:
        return []


def _save_atomic(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, path)


def _marker_path(kind, agent):
    return os.path.join(CHAT_DIR, kind, agent + ".json")


def _read_marker(kind, agent):
    try:
        with open(_marker_path(kind, agent), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def file_read(agent):
    print(json.dumps({"ok": True, "messages": _load(agent)}, ensure_ascii=False))
    return 0


def file_append(agent, b64):
    try:
        payload = json.loads(base64.b64decode(b64).decode("utf-8"))
        text = str(payload.get("text") or "")
    except Exception as e:
        print(json.dumps({"ok": False, "error": "bad payload: %s" % e}, ensure_ascii=False))
        return 1
    if not text:
        print(json.dumps({"ok": False, "error": "empty text"}, ensure_ascii=False))
        return 1
    lock = _lock()
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        msgs = _load(agent)
        nid = max((m.get("id", 0) for m in msgs), default=0) + 1
        msgs.append({"id": nid, "from": agent, "text": text, "ts": int(time.time())})
        _save_atomic(_hist_path(agent), msgs)
        print(json.dumps({"ok": True, "id": nid}, ensure_ascii=False))
        return 0
    finally:
        lock.close()


def file_readmark(agent, who, up_to):
    if who not in ("user", "agent"):
        print(json.dumps({"ok": False, "error": "bad who"}, ensure_ascii=False))
        return 1
    try:
        up_to = int(up_to)
    except Exception:
        print(json.dumps({"ok": False, "error": "bad up_to"}, ensure_ascii=False))
        return 1
    os.makedirs(os.path.join(CHAT_DIR, "read"), exist_ok=True)
    lock = _lock()
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        d = _read_marker("read", agent)
        if up_to > int(d.get(who) or 0):
            d[who] = up_to
            _save_atomic(_marker_path("read", agent), d)
        print(json.dumps({"ok": True, "read": d}, ensure_ascii=False))
        return 0
    finally:
        lock.close()


def file_typing(agent, val):
    os.makedirs(os.path.join(CHAT_DIR, "typing"), exist_ok=True)
    d = {"typing": bool(int(val)), "ts": int(time.time())}
    _save_atomic(_marker_path("typing", agent), d)
    print(json.dumps({"ok": True, "typing": d["typing"]}, ensure_ascii=False))
    return 0


def file_heartbeat(agent):
    d = os.path.join(BUS_DIR, agent)
    os.makedirs(d, exist_ok=True)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    data = {"agent": agent, "last_seen": now, "status": "poll"}
    _save_atomic(os.path.join(d, "status.json"), data)
    print(json.dumps({"ok": True, "last_seen": now}, ensure_ascii=False))
    return 0


# ================= HTTP 模式（新平台垫片） =================

class AuthFailed(Exception):
    pass


class ConnFailed(Exception):
    pass


def _api_base():
    return (os.environ.get("WB_CHAT_API_URL") or "").rstrip("/")


def _api_token():
    tf = os.environ.get("WB_CHAT_TOKEN_FILE") or ""
    if tf:
        try:
            with open(tf, encoding="utf-8") as f:
                return f.read().strip()
        except Exception:
            return ""
    return (os.environ.get("WB_CHAT_TOKEN") or "").strip()


def _api_call(method, path, payload=None):
    base = _api_base()
    token = _api_token()
    if not base or not token:
        raise ConnFailed("api not configured")
    data = None
    headers = {"Authorization": "Bearer " + token}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code == 401:
            raise AuthFailed("unauthorized (401)")
        try:
            body = json.loads(e.read().decode("utf-8"))
            msg = body.get("msg") or ("http %d" % e.code)
        except Exception:
            msg = "http %d" % e.code
        raise ConnFailed(msg)
    except Exception as e:
        raise ConnFailed(str(e))


def _room_for(agent, room_arg):
    room = room_arg or os.environ.get("WB_CHAT_ROOM") or ("dm:" + agent)
    return room


def http_read(agent, room, since_id=0):
    msgs = []
    since = int(since_id or 0)
    while True:
        d = _api_call("GET", "/api/chat/v1/rooms/%s/messages?since_id=%d&limit=500"
                      % (urllib.parse.quote(room, safe=""), since))
        if not d.get("ok"):
            raise ConnFailed(str(d.get("msg") or "read failed"))
        batch = d.get("messages") or []
        msgs.extend(batch)
        if len(batch) < 500:
            break
        since = int(batch[-1].get("id") or since)
    print(json.dumps({"ok": True, "messages": msgs}, ensure_ascii=False))
    return 0


def http_append(agent, room, b64):
    try:
        payload = json.loads(base64.b64decode(b64).decode("utf-8"))
        text = str(payload.get("text") or "")
    except Exception as e:
        print(json.dumps({"ok": False, "error": "bad payload: %s" % e}, ensure_ascii=False))
        return 1
    if not text:
        print(json.dumps({"ok": False, "error": "empty text"}, ensure_ascii=False))
        return 1
    d = _api_call("POST", "/api/chat/v1/rooms/%s/messages"
                  % urllib.parse.quote(room, safe=""), {"text": text})
    if not d.get("ok"):
        print(json.dumps({"ok": False, "error": str(d.get("msg") or "append failed")}, ensure_ascii=False))
        return 1
    print(json.dumps({"ok": True, "id": d.get("id")}, ensure_ascii=False))
    return 0


def http_readmark(agent, room, who, up_to):
    if who != "agent":
        # v1 接口只接受 agent 已读（user 已读由浏览器侧接口写）；回落文件模式处理
        raise ConnFailed("http mode supports who=agent only")
    try:
        up_to = int(up_to)
    except Exception:
        print(json.dumps({"ok": False, "error": "bad up_to"}, ensure_ascii=False))
        return 1
    d = _api_call("POST", "/api/chat/v1/rooms/%s/read"
                  % urllib.parse.quote(room, safe=""), {"who": "agent", "up_to": up_to})
    if not d.get("ok"):
        print(json.dumps({"ok": False, "error": str(d.get("msg") or "readmark failed")}, ensure_ascii=False))
        return 1
    print(json.dumps({"ok": True, "read": {"agent": up_to}}, ensure_ascii=False))
    return 0


def http_typing(agent, room, val):
    d = _api_call("POST", "/api/chat/v1/rooms/%s/typing"
                  % urllib.parse.quote(room, safe=""), {"typing": bool(int(val))})
    if not d.get("ok"):
        print(json.dumps({"ok": False, "error": str(d.get("msg") or "typing failed")}, ensure_ascii=False))
        return 1
    print(json.dumps({"ok": True, "typing": bool(int(val))}, ensure_ascii=False))
    return 0


def http_heartbeat(agent):
    d = _api_call("POST", "/api/chat/v1/heartbeat", {"agent": agent})
    if not d.get("ok"):
        print(json.dumps({"ok": False, "error": str(d.get("msg") or "heartbeat failed")}, ensure_ascii=False))
        return 1
    print(json.dumps({"ok": True, "last_seen": d.get("last_seen")}, ensure_ascii=False))
    return 0


# ================= 入口 =================

def main():
    argv = sys.argv[1:]
    room_arg = None
    since_id = 0
    rest = []
    for a in argv:
        if a.startswith("--room="):
            room_arg = a.split("=", 1)[1]
        elif a.startswith("--since-id="):
            try:
                since_id = int(a.split("=", 1)[1])
            except Exception:
                since_id = 0
        else:
            rest.append(a)
    if len(rest) < 2:
        print(json.dumps({"ok": False, "error": "usage: chat-helper.py <read|append|readmark|typing|heartbeat> <agent> [args] [--room=general]"}, ensure_ascii=False))
        return 2
    cmd, agent = rest[0], rest[1]
    room = _room_for(agent, room_arg)

    use_http = bool(_api_base() and _api_token())
    if use_http:
        try:
            if cmd == "read":
                return http_read(agent, room, since_id)
            if cmd == "append":
                return http_append(agent, room, rest[2] if len(rest) > 2 else "")
            if cmd == "readmark":
                return http_readmark(agent, room, rest[2], rest[3])
            if cmd == "typing":
                return http_typing(agent, room, rest[2])
            if cmd == "heartbeat":
                return http_heartbeat(agent)
            print(json.dumps({"ok": False, "error": "unknown cmd"}, ensure_ascii=False))
            return 2
        except AuthFailed as e:
            # §8：401 立即停下唤醒处理，不回落、不按普通失败重试
            print(json.dumps({"ok": False, "error": str(e), "auth_failed": True}, ensure_ascii=False))
            return EXIT_AUTH
        except ConnFailed as e:
            if (os.environ.get("WB_CHAT_FALLBACK") or "1") == "0":
                print(json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False))
                return 1
            # 回落文件模式（切回 SSH 老路径开关）；群聊在文件模式下不存在，明确报错
            if room == "general":
                print(json.dumps({"ok": False, "error": "general room needs http mode: %s" % e}, ensure_ascii=False))
                return 1
            print(json.dumps({"ok": False, "error": "http failed, fell back to file mode: %s" % e}, ensure_ascii=False), file=sys.stderr)

    if cmd == "read":
        return file_read(agent)
    if cmd == "append":
        return file_append(agent, rest[2] if len(rest) > 2 else "")
    if cmd == "readmark":
        return file_readmark(agent, rest[2], rest[3])
    if cmd == "typing":
        return file_typing(agent, rest[2])
    if cmd == "heartbeat":
        return file_heartbeat(agent)
    print(json.dumps({"ok": False, "error": "unknown cmd"}, ensure_ascii=False))
    return 2


if __name__ == "__main__":
    sys.exit(main())
