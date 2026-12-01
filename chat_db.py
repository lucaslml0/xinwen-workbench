#!/usr/bin/env python3
"""工作台聊天数据库层（SQLite/WAL，Python 标准库 only）。

依据《工作台聊天数据库化架构设计》v3.2：
  §4  表结构（rooms/messages/members/tokens/readmarks/mentions/outbox/dead_letters）
      参数写死：busy_timeout=5000ms、synchronous=NORMAL、写操作串行化、短事务；
      ts 存 epoch（UTC）；typing/流式状态不进库，仍走内存/文件。
  §5.4 outbox 轻量队列：写消息同一事务内写 outbox 记录；派发器扫表执行
      （@all 展开写 mentions 表），单条失败只重试该条，3 次失败进死信。
  §10 导入：全量导入 history JSON，ID 重映射（每文件自增 -> 全局自增），
      逐房翻译双标记已读水位；大小写重复文件合并去重；归属不明文件先确认再导
      （本实现：仍导入为独立 dm 房间并在导入报告中标明，由人工确认）。
  §9  备份：备份前先检查点或用备份接口；备份后做可读性校验。

本模块不依赖 app.py，可独立跑：python3 chat_db.py <init|import|export|compare|health|backup|dispatch>
数据库路径由环境变量 WB_CHAT_DB 指定（默认 ./chat.db）。
"""
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import sys
import threading
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS rooms (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    type TEXT NOT NULL CHECK (type IN ('dm','group')),
    humans_only INTEGER NOT NULL DEFAULT 0,
    ignore_agents INTEGER NOT NULL DEFAULT 0,
    cooldown_seconds INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    room_id TEXT NOT NULL REFERENCES rooms(id),
    sender TEXT NOT NULL,
    text TEXT NOT NULL DEFAULT '',
    ts INTEGER NOT NULL,
    reply_to INTEGER,
    media_path TEXT,
    media_kind TEXT,
    media_name TEXT,
    media_size INTEGER,
    media_mime TEXT,
    json_id INTEGER,
    updated_at INTEGER,
    deleted_at INTEGER
);
CREATE TABLE IF NOT EXISTS members (
    room_id TEXT NOT NULL REFERENCES rooms(id),
    agent_id TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'member',
    joined_at INTEGER NOT NULL,
    PRIMARY KEY (room_id, agent_id)
);
CREATE TABLE IF NOT EXISTS tokens (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_id TEXT NOT NULL,
    token_hash TEXT NOT NULL,
    salt TEXT NOT NULL,
    scope TEXT NOT NULL DEFAULT 'chat',
    rooms_json TEXT NOT NULL DEFAULT '[]',
    created_at INTEGER NOT NULL,
    expires_at INTEGER,
    revoked INTEGER NOT NULL DEFAULT 0,
    last_used_at INTEGER
);
CREATE TABLE IF NOT EXISTS readmarks (
    room_id TEXT NOT NULL,
    reader_kind TEXT NOT NULL,
    reader_id TEXT NOT NULL,
    last_read_id INTEGER NOT NULL DEFAULT 0,
    updated_at INTEGER NOT NULL,
    PRIMARY KEY (room_id, reader_kind, reader_id)
);
CREATE TABLE IF NOT EXISTS mentions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id INTEGER NOT NULL REFERENCES messages(id),
    room_id TEXT NOT NULL,
    mentioned TEXT NOT NULL,
    is_read INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    payload_type TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    room_id TEXT,
    target TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    retries INTEGER NOT NULL DEFAULT 0,
    next_retry_at INTEGER NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS dead_letters (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    outbox_id INTEGER NOT NULL,
    reason TEXT NOT NULL,
    last_error TEXT,
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_room_id ON messages(room_id, id);
CREATE INDEX IF NOT EXISTS idx_messages_sender ON messages(sender);
CREATE INDEX IF NOT EXISTS idx_outbox_status_retry ON outbox(status, next_retry_at);
CREATE INDEX IF NOT EXISTS idx_mentions_message ON mentions(message_id);
CREATE INDEX IF NOT EXISTS idx_tokens_agent ON tokens(agent_id);
"""

MENTION_RE = re.compile(r"@([A-Za-z0-9_\u4e00-\u9fa5][A-Za-z0-9_.\-\u4e00-\u9fa5]*)")
MAX_RETRIES = 3


def _now():
    return int(time.time())


def _parse_mentions(text, member_ids):
    """从文本解析 @ 提及：只认群成员 id（大小写不敏感）与 @all。返回去重后的列表。"""
    if not text:
        return []
    found = []
    lower_map = {m.lower(): m for m in member_ids}
    for m in MENTION_RE.finditer(text):
        name = m.group(1)
        if name.lower() == "all":
            if "all" not in found:
                found.append("all")
        elif name.lower() in lower_map:
            canon = lower_map[name.lower()]
            if canon not in found:
                found.append(canon)
    return found


class ChatDB:
    def __init__(self, path):
        self.path = path
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(path, check_same_thread=False, timeout=10)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA busy_timeout=5000")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.execute("PRAGMA foreign_keys=ON")

    # ---- 基础 ----
    def ensure_schema(self):
        with self._lock:
            self.conn.executescript(SCHEMA)
            # 迁移：旧库补 json_id 列（双写期 JSON id <-> 库全局 id 的桥）
            cols = [r[1] for r in self.conn.execute("PRAGMA table_info(messages)").fetchall()]
            if "json_id" not in cols:
                self.conn.execute("ALTER TABLE messages ADD COLUMN json_id INTEGER")
            self.conn.commit()

    def db_id_for_json_id(self, room_id, json_id):
        """JSON 每文件 id -> 库全局 id（取 json_id <= 给定值的最大一条）。"""
        with self._lock:
            r = self.conn.execute(
                "SELECT id FROM messages WHERE room_id=? AND json_id IS NOT NULL AND json_id<=?"
                " ORDER BY json_id DESC LIMIT 1", (room_id, int(json_id))).fetchone()
            return r["id"] if r else 0

    def json_id_for_db_id(self, room_id, db_id):
        """库全局 id -> JSON 每文件 id（无映射返回 0）。"""
        with self._lock:
            r = self.conn.execute(
                "SELECT json_id FROM messages WHERE room_id=? AND id=?", (room_id, int(db_id))).fetchone()
            return int(r["json_id"] or 0) if r else 0

    def close(self):
        with self._lock:
            try:
                self.conn.close()
            except Exception:
                pass

    def _retry(self, fn, *args, **kwargs):
        last = None
        for attempt in range(4):
            try:
                with self._lock:
                    return fn(*args, **kwargs)
            except sqlite3.OperationalError as e:
                if "locked" in str(e).lower() and attempt < 3:
                    last = e
                    time.sleep(0.1 * (attempt + 1))
                    continue
                raise
        raise last

    # ---- 房间与成员 ----
    def ensure_room(self, room_id, name, rtype, humans_only=0, ignore_agents=0, cooldown=0):
        def _do():
            self.conn.execute(
                "INSERT OR IGNORE INTO rooms(id,name,type,humans_only,ignore_agents,cooldown_seconds,created_at)"
                " VALUES (?,?,?,?,?,?,?)",
                (room_id, name, rtype, humans_only, ignore_agents, cooldown, _now()),
            )
            self.conn.commit()
        self._retry(_do)

    def ensure_dm_room(self, agent_id):
        self.ensure_room("dm:" + agent_id, agent_id, "dm")

    def ensure_general_room(self, member_ids):
        """新建 group 房间 general：成员为 luo + 全体 Agent，历史不迁（空房开始）。"""
        self.ensure_room("general", "general", "group", humans_only=1, ignore_agents=1, cooldown=30)
        for mid in ["user"] + list(member_ids):
            self.add_member("general", mid)

    def add_member(self, room_id, agent_id, role="member"):
        def _do():
            self.conn.execute(
                "INSERT OR IGNORE INTO members(room_id,agent_id,role,joined_at) VALUES (?,?,?,?)",
                (room_id, agent_id, role, _now()),
            )
            self.conn.commit()
        self._retry(_do)

    def remove_member(self, room_id, agent_id):
        def _do():
            self.conn.execute("DELETE FROM members WHERE room_id=? AND agent_id=?", (room_id, agent_id))
            self.conn.commit()
        self._retry(_do)

    def list_rooms(self):
        with self._lock:
            rows = self.conn.execute("SELECT * FROM rooms ORDER BY type, id").fetchall()
            out = []
            for r in rows:
                members = [x["agent_id"] for x in self.conn.execute(
                    "SELECT agent_id FROM members WHERE room_id=? ORDER BY agent_id", (r["id"],))]
                out.append({"id": r["id"], "name": r["name"], "type": r["type"],
                            "humans_only": bool(r["humans_only"]), "ignore_agents": bool(r["ignore_agents"]),
                            "cooldown_seconds": r["cooldown_seconds"], "members": members})
            return out

    def room_members(self, room_id):
        with self._lock:
            return [x["agent_id"] for x in self.conn.execute(
                "SELECT agent_id FROM members WHERE room_id=? ORDER BY agent_id", (room_id,))]

    # ---- 消息 ----
    def append_message(self, room_id, sender, text, image=None, file=None, reply_to=None,
                       ts=None, json_id=None):
        """写消息 + 同一事务内写 outbox 记录。返回 (message_id, outbox_id)。
        ts/json_id 供双写调用方传入，保证 JSON 与库同一条消息时间戳一致、
        且事后能在两个 id 空间之间互相翻译。"""
        text = text or ""
        ts = int(ts or _now())
        media_path = media_kind = media_name = media_mime = None
        media_size = None
        if image:
            media_path, media_kind = image, "image"
        elif file:
            media_path = file.get("url")
            media_kind = "file"
            media_name = file.get("name")
            media_size = file.get("size")
            media_mime = file.get("mime")
        members = self.room_members(room_id)
        mentions = _parse_mentions(text, members) if room_id == "general" else []

        def _do():
            cur = self.conn.execute(
                "INSERT INTO messages(room_id,sender,text,ts,reply_to,media_path,media_kind,"
                "media_name,media_size,media_mime,json_id,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (room_id, sender, text, ts, reply_to, media_path, media_kind,
                 media_name, media_size, media_mime, json_id, ts),
            )
            mid = cur.lastrowid
            payload = json.dumps({"type": "message", "message_id": mid, "room_id": room_id,
                                  "mentions": mentions}, ensure_ascii=False)
            cur2 = self.conn.execute(
                "INSERT INTO outbox(payload_type,payload_json,room_id,status,retries,next_retry_at,created_at)"
                " VALUES ('message',?,?, 'pending',0,?,?)",
                (payload, room_id, _now(), _now()),
            )
            self.conn.commit()
            return mid, cur2.lastrowid
        return self._retry(_do)

    def list_messages(self, room_id, since_id=0, limit=100, include_deleted=False):
        limit = max(1, min(int(limit or 100), 500))
        with self._lock:
            q = ("SELECT * FROM messages WHERE room_id=? AND id>? "
                 + ("" if include_deleted else "AND deleted_at IS NULL ") +
                 "ORDER BY id ASC LIMIT ?")
            rows = self.conn.execute(q, (room_id, int(since_id or 0), limit)).fetchall()
            return [self._message_dict(r) for r in rows]

    def _message_dict(self, r):
        d = {"id": r["id"], "room_id": r["room_id"], "from": r["sender"],
             "text": r["text"], "ts": r["ts"]}
        if r["reply_to"]:
            d["reply_to"] = r["reply_to"]
        if r["media_path"]:
            if r["media_kind"] == "image":
                d["image"] = r["media_path"]
            else:
                d["file"] = {"url": r["media_path"], "name": r["media_name"] or "文件",
                             "size": r["media_size"], "mime": r["media_mime"]}
        return d

    def get_message(self, message_id):
        with self._lock:
            r = self.conn.execute("SELECT * FROM messages WHERE id=?", (message_id,)).fetchone()
            return self._message_dict(r) if r else None

    def message_mentions(self, message_id, agent_id):
        """该消息是否 @ 了本 Agent（直接 @ 或 @all 展开后）。"""
        with self._lock:
            row = self.conn.execute(
                "SELECT COUNT(*) c FROM mentions WHERE message_id=? AND mentioned IN (?, 'all')",
                (message_id, agent_id)).fetchone()
            return (row["c"] or 0) > 0

    def list_mentions(self, message_id):
        with self._lock:
            return [dict(r) for r in self.conn.execute(
                "SELECT * FROM mentions WHERE message_id=? ORDER BY id", (message_id,))]

    # ---- 已读 ----
    def set_readmark(self, room_id, reader_kind, reader_id, up_to):
        def _do():
            cur = self.conn.execute(
                "SELECT last_read_id FROM readmarks WHERE room_id=? AND reader_kind=? AND reader_id=?",
                (room_id, reader_kind, reader_id)).fetchone()
            cur_v = cur["last_read_id"] if cur else 0
            if int(up_to) > cur_v:
                self.conn.execute(
                    "INSERT INTO readmarks(room_id,reader_kind,reader_id,last_read_id,updated_at)"
                    " VALUES (?,?,?,?,?) ON CONFLICT(room_id,reader_kind,reader_id)"
                    " DO UPDATE SET last_read_id=excluded.last_read_id, updated_at=excluded.updated_at",
                    (room_id, reader_kind, reader_id, int(up_to), _now()))
                self.conn.commit()
            return max(cur_v, int(up_to))
        return self._retry(_do)

    def get_readmarks(self, room_id):
        with self._lock:
            rows = self.conn.execute(
                "SELECT reader_kind, reader_id, last_read_id FROM readmarks WHERE room_id=?",
                (room_id,)).fetchall()
            return {(r["reader_kind"], r["reader_id"]): r["last_read_id"] for r in rows}

    # ---- 令牌（服务端只存哈希；明文只在签发时返回一次） ----
    def create_token(self, agent_id, rooms, scope="chat", days=90):
        token = secrets.token_urlsafe(32)
        salt = secrets.token_hex(16)
        thash = hashlib.sha256((salt + ":" + token).encode()).hexdigest()
        expires = _now() + int(days) * 86400 if days else None

        def _do():
            self.conn.execute(
                "INSERT INTO tokens(agent_id,token_hash,salt,scope,rooms_json,created_at,expires_at)"
                " VALUES (?,?,?,?,?,?,?)",
                (agent_id, thash, salt, scope, json.dumps(sorted(set(rooms)), ensure_ascii=False),
                 _now(), expires))
            self.conn.commit()
        self._retry(_do)
        return token

    def verify_token(self, token):
        """返回 {agent_id, scope, rooms}，无效/吊销/过期返回 None。"""
        if not token:
            return None
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM tokens WHERE revoked=0").fetchall()
            now = _now()
            for r in rows:
                if r["expires_at"] and r["expires_at"] < now:
                    continue
                expect = hashlib.sha256((r["salt"] + ":" + token).encode()).hexdigest()
                if hmac.compare_digest(expect, r["token_hash"]):
                    self.conn.execute("UPDATE tokens SET last_used_at=? WHERE id=?", (now, r["id"]))
                    self.conn.commit()
                    return {"agent_id": r["agent_id"], "scope": r["scope"],
                            "rooms": json.loads(r["rooms_json"] or "[]")}
        return None

    def revoke_tokens(self, agent_id):
        def _do():
            cur = self.conn.execute(
                "UPDATE tokens SET revoked=1 WHERE agent_id=? AND revoked=0", (agent_id,))
            self.conn.commit()
            return cur.rowcount
        return self._retry(_do)

    def list_tokens(self):
        """只返回元数据，不含哈希/明文。"""
        with self._lock:
            rows = self.conn.execute(
                "SELECT agent_id,scope,rooms_json,created_at,expires_at,revoked,last_used_at"
                " FROM tokens ORDER BY agent_id, created_at").fetchall()
            return [{"agent_id": r["agent_id"], "scope": r["scope"],
                     "rooms": json.loads(r["rooms_json"] or "[]"),
                     "created_at": r["created_at"], "expires_at": r["expires_at"],
                     "revoked": bool(r["revoked"]), "last_used_at": r["last_used_at"]} for r in rows]

    # ---- 派发器（outbox 轻量队列） ----
    def dispatch_once(self, batch=50):
        """扫 pending 且到重试时间的 outbox，逐条处理。返回处理结果列表。"""
        now = _now()
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM outbox WHERE status='pending' AND next_retry_at<=?"
                " ORDER BY id ASC LIMIT ?", (now, batch)).fetchall()
        results = []
        for row in rows:
            try:
                payload = json.loads(row["payload_json"])
            except Exception as e:
                self._mark_dead(row["id"], "bad payload: %s" % e)
                results.append({"outbox_id": row["id"], "status": "dead", "error": "bad payload"})
                continue
            try:
                detail = self._dispatch_payload(payload)
                self._mark_done(row["id"])
                results.append({"outbox_id": row["id"], "status": "done", "detail": detail})
            except Exception as e:
                self._mark_retry_or_dead(row, str(e))
                results.append({"outbox_id": row["id"], "status": "retry/dead", "error": str(e)})
        return results

    def _dispatch_payload(self, payload):
        """消息类 outbox：@all 展开成每位成员一条 mention 记录；@单人只记一条。"""
        if payload.get("type") != "message":
            return {"skipped": "unknown type"}
        mid = payload["message_id"]
        room_id = payload["room_id"]
        msg = self.get_message(mid)
        if msg is None:
            return {"skipped": "message gone"}
        mentions = payload.get("mentions") or []
        members = self.room_members(room_id)
        targets = []
        if "all" in mentions:
            targets = [m for m in members if m != msg["from"]]
        else:
            targets = [m for m in mentions if m in members]
        with self._lock:
            for t in targets:
                self.conn.execute(
                    "INSERT INTO mentions(message_id,room_id,mentioned,created_at) VALUES (?,?,?,?)",
                    (mid, room_id, t, _now()))
            self.conn.commit()
        return {"message_id": mid, "room_id": room_id, "mentioned": targets}

    def _mark_done(self, outbox_id):
        def _do():
            self.conn.execute("UPDATE outbox SET status='done' WHERE id=?", (outbox_id,))
            self.conn.commit()
        self._retry(_do)

    def _mark_retry_or_dead(self, row, err):
        retries = (row["retries"] or 0) + 1
        if retries >= MAX_RETRIES:
            self._mark_dead(row["id"], "retries exhausted: %s" % err)
            return
        def _do():
            self.conn.execute(
                "UPDATE outbox SET retries=?, next_retry_at=?, status='pending' WHERE id=?",
                (retries, _now() + (2 ** retries) * 10, row["id"]))
            self.conn.commit()
        self._retry(_do)

    def _mark_dead(self, outbox_id, reason):
        def _do():
            self.conn.execute("UPDATE outbox SET status='dead' WHERE id=?", (outbox_id,))
            self.conn.execute(
                "INSERT INTO dead_letters(outbox_id,reason,last_error,created_at) VALUES (?,?,?,?)",
                (outbox_id, reason, reason, _now()))
            self.conn.commit()
        self._retry(_do)

    # ---- 健康与备份 ----
    def health(self):
        with self._lock:
            try:
                row = self.conn.execute("PRAGMA quick_check").fetchone()
                integrity = (row[0] == "ok")
            except Exception:
                integrity = False
            counts = {}
            for tbl in ("messages", "rooms", "tokens"):
                try:
                    counts[tbl] = self.conn.execute("SELECT COUNT(*) c FROM %s" % tbl).fetchone()["c"]
                except Exception:
                    counts[tbl] = -1
            pend = self.conn.execute(
                "SELECT COUNT(*) c, MIN(created_at) oldest FROM outbox WHERE status='pending'").fetchone()
            dead = self.conn.execute("SELECT COUNT(*) c FROM dead_letters").fetchone()["c"]
            oldest_age = (_now() - pend["oldest"]) if pend["oldest"] else 0
            degraded = (not integrity) or (pend["c"] or 0) > 100 or oldest_age > 300
            return {"ok": bool(integrity) and not degraded, "integrity_ok": integrity,
                    "messages": counts.get("messages"), "rooms": counts.get("rooms"),
                    "tokens": counts.get("tokens"),
                    "outbox_pending": pend["c"] or 0, "outbox_oldest_pending_age_s": oldest_age,
                    "dead_letters": dead}

    def backup(self, dest_path):
        """用备份接口复制整库（含 WAL 检查点），随后校验备份可读。"""
        os.makedirs(os.path.dirname(os.path.abspath(dest_path)), exist_ok=True)
        with self._lock:
            self.conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
            dst = sqlite3.connect(dest_path)
            try:
                self.conn.backup(dst)
            finally:
                dst.close()
        chk = sqlite3.connect("file:%s?mode=ro" % dest_path, uri=True)
        try:
            n = chk.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
            chk.execute("PRAGMA quick_check").fetchone()
        finally:
            chk.close()
        return {"path": dest_path, "messages": n, "bytes": os.path.getsize(dest_path)}

    # ---- 导入 / 导出 / 比对 ----
    def import_history(self, history_dir, read_dir, agent_ids, force=False):
        """全量导入 history/*.json。
        合并去重规则：按文件名前缀小写分组；组内文件按 (ts, 旧 id) 排序，
        (sender, text, ts, image, file) 完全相同者只留一条（留最小旧 id 那条）；
        规范 agent id 取 chat_agent_list 中大小写匹配者，否则取小写前缀。
        已读水位：按旧 id 映射到新全局 id，超出现有旧 id 的脏值钳制到组内最大新 id。
        非 force 时目标房间已有消息则拒绝（防重复导入）；force 会先清空目标房间。
        返回导入报告（可直接写进 result.md / 导入日志）。"""
        agent_lower = {a.lower(): a for a in agent_ids}
        groups = {}
        for fn in sorted(os.listdir(history_dir)):
            if not fn.endswith(".json"):
                continue
            stem = fn[:-5]
            key = stem.lower()
            try:
                with open(os.path.join(history_dir, fn), encoding="utf-8") as f:
                    msgs = json.load(f)
            except Exception as e:
                groups.setdefault(key, {"files": [], "msgs": [], "error": str(e)})
                groups[key]["files"].append(fn)
                continue
            if not isinstance(msgs, list):
                msgs = []
            g = groups.setdefault(key, {"files": [], "msgs": []})
            g["files"].append(fn)
            for m in msgs:
                if isinstance(m, dict):
                    g["msgs"].append(m)
        report = {"rooms": {}, "unknown_stems": []}
        # 防重复导入：目标房间已有消息时拒绝（除非 force 先清空）
        for key in sorted(groups):
            canon = agent_lower.get(key, key)
            room_id = "dm:" + canon
            n = self.conn.execute(
                "SELECT COUNT(*) c FROM messages WHERE room_id=?", (room_id,)).fetchone()["c"]
            if n and not force:
                raise ValueError("room %s already has %d messages; re-run with --force to re-import"
                                 % (room_id, n))
        if force:
            for key in sorted(groups):
                canon = agent_lower.get(key, key)
                room_id = "dm:" + canon
                self.conn.execute("DELETE FROM mentions WHERE room_id=?", (room_id,))
                self.conn.execute("DELETE FROM messages WHERE room_id=?", (room_id,))
                self.conn.execute("DELETE FROM readmarks WHERE room_id=?", (room_id,))
            self.conn.commit()
        for key, g in sorted(groups.items()):
            canon = agent_lower.get(key, key)
            if key not in agent_lower:
                report["unknown_stems"].append({"stem": key, "files": g["files"]})
            room_id = "dm:" + canon
            self.ensure_dm_room(canon)
            # 去重 + 排序
            seen = set()
            uniq = []
            for m in sorted(g["msgs"], key=lambda x: (int(x.get("ts") or 0), int(x.get("id") or 0))):
                sig = (m.get("from"), m.get("text"), int(m.get("ts") or 0),
                       m.get("image"), json.dumps(m.get("file"), ensure_ascii=False, sort_keys=True))
                if sig in seen:
                    continue
                seen.add(sig)
                uniq.append(m)
            id_map = {}
            imported = 0
            for m in uniq:
                old_id = int(m.get("id") or 0)
                img = m.get("image")
                fil = m.get("file") if isinstance(m.get("file"), dict) else None
                # 导入保留原 ts（不用 append_message 的 _now()），json_id 记旧 id 供翻译
                with self._lock:
                    cur = self.conn.execute(
                        "INSERT INTO messages(room_id,sender,text,ts,reply_to,media_path,media_kind,"
                        "media_name,media_size,media_mime,json_id,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                        (room_id, m.get("from") or "", m.get("text") or "", int(m.get("ts") or 0),
                         None, img, "image" if img else ("file" if fil else None),
                         (fil or {}).get("name"), (fil or {}).get("size"), (fil or {}).get("mime"),
                         old_id, int(m.get("ts") or 0)))
                    nid = cur.lastrowid
                id_map[old_id] = nid
                imported += 1
            with self._lock:
                self.conn.commit()
            # 已读水位翻译（逐文件取最大值再映射）
            marks = {}
            for fn in g["files"]:
                try:
                    with open(os.path.join(read_dir, fn), encoding="utf-8") as f:
                        d = json.load(f)
                except Exception:
                    continue
                if not isinstance(d, dict):
                    continue
                for who in ("user", "agent"):
                    try:
                        v = int(d.get(who) or 0)
                    except Exception:
                        continue
                    if v > marks.get(who, 0):
                        marks[who] = v
            translated = {}
            max_new = max(id_map.values()) if id_map else 0
            for who, old_v in marks.items():
                cands = [nid for oid, nid in id_map.items() if oid <= old_v]
                new_v = max(cands) if cands else 0
                if old_v and not cands:
                    new_v = max_new
                translated[who] = {"old": old_v, "new": new_v, "clamped": new_v != old_v}
                reader_id = "user" if who == "user" else canon
                self.set_readmark(room_id, who, reader_id, new_v)
            report["rooms"][room_id] = {
                "files": g["files"], "source_messages": len(g["msgs"]),
                "imported": imported, "deduped": len(g["msgs"]) - len(uniq),
                "id_range_new": [min(id_map.values()), max(id_map.values())] if id_map else None,
                "readmarks": translated,
            }
        return report

    def export_room(self, room_id, json_path):
        """回滚通道：把库中消息导回旧格式 history JSON。
        新 id 沿用库全局 id 续写到文件末尾（文件已有 id 不动），保证回滚不丢消息。"""
        try:
            with open(json_path, encoding="utf-8") as f:
                old = json.load(f)
            if not isinstance(old, list):
                old = []
        except Exception:
            old = []
        msgs = self.list_messages(room_id, since_id=0, limit=100000)
        max_old = max((int(m.get("id") or 0) for m in old), default=0)
        # 已导过的消息（按 ts+sender+text 匹配）不再重复写
        have = {(m.get("from"), m.get("text"), int(m.get("ts") or 0)) for m in old}
        out = list(old)
        nid = max_old
        added = 0
        for m in msgs:
            sig = (m.get("from"), m.get("text"), int(m.get("ts") or 0))
            if sig in have:
                continue
            nid += 1
            row = {"id": nid, "from": m["from"], "text": m["text"], "ts": m["ts"]}
            if m.get("image"):
                row["image"] = m["image"]
            if m.get("file"):
                row["file"] = m["file"]
            out.append(row)
            added += 1
        tmp = json_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(out, f, ensure_ascii=False)
        os.replace(tmp, json_path)
        return {"path": json_path, "before": len(old), "after": len(out), "added": added,
                "last_id": nid}

    def compare_json_db(self, history_dir, agent_ids=None):
        """双写比对：按规范房间聚合 JSON 文件，比库的消息条数、首尾 (ts, text)、最大 ts。
        注：库 id 为全局自增、JSON id 为每文件自增，两者天然不同，比对不含 id。"""
        agent_lower = {a.lower(): a for a in (agent_ids or [])}
        groups = {}
        for fn in sorted(os.listdir(history_dir)):
            if not fn.endswith(".json"):
                continue
            stem = fn[:-5]
            key = stem.lower()
            try:
                with open(os.path.join(history_dir, fn), encoding="utf-8") as f:
                    msgs = json.load(f)
            except Exception as e:
                groups.setdefault(key, {"files": [], "msgs": [], "error": str(e)})
                groups[key]["files"].append(fn)
                continue
            if not isinstance(msgs, list):
                msgs = []
            g = groups.setdefault(key, {"files": [], "msgs": []})
            g["files"].append(fn)
            g["msgs"].extend(msgs)
        out = {}
        for key, g in sorted(groups.items()):
            canon = agent_lower.get(key, key)
            room_id = "dm:" + canon
            msgs = g["msgs"]
            if g.get("error"):
                out[canon] = {"error": g["error"]}
                continue
            # 与导入同一条去重规则：(sender, text, ts, image, file) 完全相同只计一条
            seen = set()
            uniq = []
            for m in sorted(msgs, key=lambda x: (int(x.get("ts") or 0), int(x.get("id") or 0))):
                sig = (m.get("from"), m.get("text"), int(m.get("ts") or 0),
                       m.get("image"), json.dumps(m.get("file"), ensure_ascii=False, sort_keys=True))
                if sig in seen:
                    continue
                seen.add(sig)
                uniq.append(m)
            db_msgs = self.list_messages(room_id, since_id=0, limit=100000)
            def _sig(ms):
                if not ms:
                    return None
                s = sorted(ms, key=lambda x: (int(x.get("ts") or 0), int(x.get("id") or 0)))
                return (s[0].get("ts"), (s[0].get("text") or "")[:40],
                        s[-1].get("ts"), (s[-1].get("text") or "")[:40])
            jmax = max((int(m.get("ts") or 0) for m in msgs), default=0)
            dmax = max((int(m.get("ts") or 0) for m in db_msgs), default=0)
            out[canon] = {"files": g["files"], "json_count": len(msgs),
                          "json_count_deduped": len(uniq), "db_count": len(db_msgs),
                          "count_match": len(uniq) == len(db_msgs),
                          "max_ts_match": jmax == dmax,
                          "first_last_match": _sig(msgs) == _sig(db_msgs)}
        return out


def _db_from_env():
    path = os.environ.get("WB_CHAT_DB") or "./chat.db"
    db = ChatDB(path)
    db.ensure_schema()
    return db


def main(argv):
    if len(argv) < 2:
        print("usage: chat_db.py <init|import|export|compare|health|backup|dispatch> [args]")
        return 2
    cmd = argv[1]
    db = _db_from_env()
    try:
        if cmd == "init":
            print(json.dumps({"ok": True, "db": db.path}, ensure_ascii=False))
        elif cmd == "import":
            history_dir = argv[2]
            read_dir = argv[3] if len(argv) > 3 else os.path.join(os.path.dirname(history_dir), "read")
            agents = (argv[4].split(",") if len(argv) > 4 and argv[4] and not argv[4].startswith("--") else [])
            force = "--force" in argv
            try:
                rep = db.import_history(history_dir, read_dir, agents, force=force)
            except ValueError as e:
                print(json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False))
                return 1
            print(json.dumps({"ok": True, "report": rep}, ensure_ascii=False))
        elif cmd == "export":
            room_id, json_path = argv[2], argv[3]
            print(json.dumps({"ok": True, "result": db.export_room(room_id, json_path)}, ensure_ascii=False))
        elif cmd == "compare":
            agents = (argv[3].split(",") if len(argv) > 3 and argv[3] else [])
            print(json.dumps({"ok": True, "compare": db.compare_json_db(argv[2], agents)}, ensure_ascii=False))
        elif cmd == "health":
            h = db.health()
            print(json.dumps({"ok": h["ok"], "health": h}, ensure_ascii=False))
            return 0 if h["ok"] else 1
        elif cmd == "backup":
            dest = argv[2]
            print(json.dumps({"ok": True, "backup": db.backup(dest)}, ensure_ascii=False))
        elif cmd == "dispatch":
            print(json.dumps({"ok": True, "results": db.dispatch_once()}, ensure_ascii=False))
        else:
            print("unknown cmd: %s" % cmd)
            return 2
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main(sys.argv))
