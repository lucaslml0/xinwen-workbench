# 工作台聊天数据库化 · 运维手册（架构设计 v3.2 §9/§12⑥）

> 本手册随 refactor/chat-db-sqlite 分支交付。生产切读、Agent 逐个切换另行通知，
> 在此之前生产容器不动（仍走 JSON + 旧 chat-helper），演练环境见 §1。

## 1. 演练环境

- 位置：本盒子第二容器 `xinwen-workbench-staging`，端口 `127.0.0.1:18081`，
  数据卷 `./data-staging`（生产 `./data` 的复制件，与生产严格区分）。
- 部署（提示词 A 的落盘版）：
  ```sh
  cd /opt/xinwen-workbench
  cp -a data data-staging
  WB_CHAT_DB=/data/chat/chat.db python3 chat_db.py import ...   # 见 §2，先在宿主机上对复制件导入
  docker compose -f docker-compose.staging.yml up -d --build
  curl -s http://127.0.0.1:18081/api/health
  ```
  注意：`chat_db.py import` 在容器外跑时，WB_CHAT_DB 指向宿主机上的
  `data-staging/chat/chat.db`，且 `--build` 后镜像才含新模块；顺序是
  先复制数据 → 宿主机导入建库 → 起容器。
- 演练环境只用于本次改造，改造结束留着当回归环境，不自动删除。

## 2. 导入 / 比对 / 导出

```sh
cd /opt/xinwen-workbench
export WB_CHAT_DB=/data/chat/chat.db        # 演练：data-staging/chat/chat.db
# 全量导入（ID 重映射 + 已读水位翻译 + 大小写重复文件合并去重）
python3 chat_db.py import data-staging/chat/history data-staging/chat/read \
  rumi,atlas,De,Lei,juno,kit,ren,workbuddy-win
# 双写比对（条数、首尾、最大 ts；库 id 全局自增、JSON id 每文件自增，两者不同是正常的）
python3 chat_db.py compare data-staging/chat/history
# 回滚通道：把库中消息导回旧格式 history JSON（不丢切读后新消息）
python3 chat_db.py export dm:rumi data-staging/chat/history/rumi.json
```

导入规则（写死在 `chat_db.import_history`）：
- 按文件名前缀小写分组；组内按 `(ts, 旧 id)` 排序，`(sender, text, ts, image, file)`
  完全相同者只留一条。
- 规范 agent id 取聊天名单中大小写匹配者，否则取小写前缀；无对应 Agent 的
  文件（如 `user.json`、`workbuddy-win-selftest.json`）仍导入为独立 dm 房间，
  并在导入报告 `unknown_stems` 中标明，由人工确认归属。
- 已读水位按旧 id 映射到新全局 id，超出已有旧 id 的脏值钳制到组内最大新 id。

## 3. 令牌（SSH 自取，服务端只存哈希）

```sh
export WB_CHAT_DB=/data/chat/chat.db
python3 chat-token.py issue lei            # 打印 TOKEN=... 一次，立即存入沙盒 600 凭据文件
python3 chat-token.py issue lei "dm:lei,general" --days 90
python3 chat-token.py list                 # 只列元数据，不含哈希与明文
python3 chat-token.py revoke lei           # 吊销该 Agent 全部令牌
echo <token> | python3 chat-token.py check # 校验（从 stdin 读，不进 argv/历史）
```

- 轮换周期 90 天、提前 7 天新旧并行、旧令牌到期吊销；权限先只给 `chat`。
- Agent id 大小写由服务端按聊天名单规范（如 `lei` → `Lei`），发令牌时尽量用名单里的写法；`dm:<agent>` 房间名同理。
- 401 立即停下人工处理，不要重试；连通失败按原有重试策略。
- 令牌绝不写入工单、聊天、代码或任何文件（凭据文件本身除外）。

## 4. 健康检查与备份

```sh
export WB_CHAT_DB=/data/chat/chat.db
python3 chat-healthcheck.py               # 0 正常 / 1 degraded / 2 检查失败
curl -s http://127.0.0.1:18081/api/health # 同上，HTTP 版（无需登录，不泄露敏感信息）
# 每夜 03:00（Asia/Shanghai）备份，保留 7 天，备份后校验可读
WB_CHAT_DB=/data/chat/chat.db WB_CHAT_BACKUP_DIR=/data/chat/backups sh chat-backup.sh
```

- degraded 阈值（§5.4/§9）：outbox 积压 > 100 条，或最老 pending > 5 分钟。
- 数据库层：每分钟轻量检查（quick_check），完整性检查放在每夜备份前；
  WAL 检查点每小时 PASSIVE；每月做一次恢复演练。
- 故障处置：连续 3 次检查失败才停写并报警；先封存坏库并尝试 WAL 抢救，
  再由 Rumi/luo 人工决定是否恢复，不自动用昨夜备份覆盖。

## 5. 派发器

- 首选 app.py 内轻量线程（`WB_CHAT_DB` 设置后自动启动，每 5 秒一轮）；
  盒子侧短进程版 `python3 chat-dispatcher.py --once`（cron 每 5 秒或手动）
  与线程版二选一，不要同时跑。
- 死信：重试 3 次仍失败进 `dead_letters`，人工处理，不阻塞其他消息。

## 6. 触发层（§9.1 空闲零消耗）

```sh
WB_CHAT_API_URL=http://127.0.0.1:18081 WB_CHAT_TOKEN_FILE=/path/to/token-600 \
  python3 chat-probe.py --agent lei --rooms dm:lei,general --interval 15 \
  --state /tmp/chat-probe-lei.json
```

- 探查只调增量读接口，不调模型；无消息时模型调用为零。
- DM：`from == user` 的新消息唤醒；群聊：只看 @本 Agent 与 @all，未被 @ 不唤醒。
- 夜间 23:00–07:00（Asia/Shanghai）不探查不唤醒，消息等次日处理。
- 验收：演练环境 1 小时无消息，模型调用次数为零；注入一条测试消息，
  从写入到回复出现 < 60 秒；群聊里发一条未 @ 任何人的消息，不唤醒任何 Agent。

## 7. 回滚（提示词 D 的落盘版）

1. 停新垫片轮询，记下最后已读消息 id（新平台侧）。
2. `python3 chat_db.py export dm:<agent> <history 路径>`，核对条数与最后 id。
3. 恢复旧 chat-helper 与旧轮询定时任务，读一次、发一条确认。
4. 回报：已回滚、导出条数、核对结果。回滚后不要再切，等通知。

## 8. 环境变量一览

| 变量 | 含义 | 生产 | 演练 |
| --- | --- | --- | --- |
| `WB_CHAT_DB` | 库文件路径，空=不启用 | 空 | `/data/chat/chat.db` |
| `WB_CHAT_DB_DUALWRITE` | `1`=双写 | 空 | `1` |
| `WB_CHAT_DB_READ` | `1`=读走库 | 空 | `1` |
| `WB_CHAT_API_URL` | 垫片/探查用的 API 地址 | — | `http://127.0.0.1:18081` |
| `WB_CHAT_TOKEN_FILE` | 600 权限令牌文件 | — | 各 Agent 自取后存放处 |
| `WB_CHAT_ROOM` | 垫片默认房间 | `dm:<agent>` | 同左，群聊显式 `general` |
| `WB_CHAT_FALLBACK` | HTTP 失败回落文件模式 | `1` | `1` |

## 9. 未完成 / 风险

- FTS5 全文索引与搜索接口是二期，一期不承诺检索能力。
- 群聊图片/文件上传一期不支持（页面会提示切到 DM 再传）。
- 流式回复（stream）仍走文件，typing/流式状态不进库，重启失效。
- 生产切读与 Agent 逐个切换（提示词 B/C/E）不在本单范围，等 luo 通知后另开单。
- 传输路径（尾网直连 / SSH 垫片 / 公网 TLS）按设计须逐个 Agent 实测后定，
  未实测通过的 Agent 不切；本单只在盒子本机回环上验证了 HTTP 路径。
