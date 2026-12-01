#!/bin/sh
set -e
mkdir -p /data/chat /data/agent-bus /data/reviews
cp /app/app.py /app/lunardate.py /app/chat.html /app/manifest.json /app/sw.js /data/
cp /app/chat-helper.py /app/chat_db.py /app/chat-token.py /app/chat-dispatcher.py /app/chat-probe.py /app/chat-healthcheck.py /app/chat-backup.sh /app/chat-db-ops.md /data/ 2>/dev/null || true
mkdir -p /data/command-center /data/principle /data/dispatch /data/board /data/icons
cp -a /app/command-center/. /data/command-center/
cp -a /app/principle/. /data/principle/
cp -a /app/dispatch/. /data/dispatch/
cp -a /app/board/. /data/board/
cp -a /app/icons/. /data/icons/
if [ ! -f /data/data.json ]; then cp /app/data.sample.json /data/data.json; fi
if [ ! -f /data/notes.json ]; then cp /app/notes.sample.json /data/notes.json; fi
if [ ! -f /data/job-plan.json ]; then cp /app/job-plan.sample.json /data/job-plan.json; fi
exec python3 /data/app.py 18080
