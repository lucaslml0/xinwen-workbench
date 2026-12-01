#!/bin/sh
# 工作台聊天数据库每夜备份（架构设计 v3.2 §9）
#   每夜 03:00（Asia/Shanghai）跑，备份前先做检查点（chat_db.backup 内含），
#   保留 7 天，备份后做可读性校验（backup 内含：打开备份数消息 + quick_check）。
#   备份含令牌哈希，按秘密对待：目录与文件 600/700。
# 用法：WB_CHAT_DB=/data/chat/chat.db WB_CHAT_BACKUP_DIR=/data/chat/backups \
#         sh chat-backup.sh        （定时任务，不受夜间停巡检影响）
set -eu
DB="${WB_CHAT_DB:-}"
BACKUP_DIR="${WB_CHAT_BACKUP_DIR:-$(dirname "$DB")/backups}"
KEEP="${WB_CHAT_BACKUP_KEEP:-7}"
if [ -z "$DB" ]; then echo "WB_CHAT_DB 未设置" >&2; exit 2; fi
mkdir -p "$BACKUP_DIR"
chmod 700 "$BACKUP_DIR" 2>/dev/null || true
STAMP=$(TZ=Asia/Shanghai date +%Y%m%d-0300)
DEST="$BACKUP_DIR/chat-$STAMP.db"
SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
python3 "$SCRIPT_DIR/chat_db.py" backup "$DEST"
chmod 600 "$DEST" 2>/dev/null || true
# 只留最近 KEEP 份
ls -t "$BACKUP_DIR"/chat-*.db 2>/dev/null | tail -n +$((KEEP + 1)) | xargs -r rm -f
echo "backup ok: $DEST (keep $KEEP)"
