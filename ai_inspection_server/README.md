# AI 巡检中台（服务端）

现场巡检程序只和中台打交道，不再直接调用飞书。中台统一读飞书配置、存事件、对接天问和飞书机器人。
整体设计见 [巡检中台整体方案](../ai_inspection/docs/巡检中台整体方案.md)。

- 数据表前缀：`ai_inspection_`（和看板共用 RDS 的 `aivideo` 库，看板的 `dash_` 表不动）
- 接口前缀：`/ai_inspection/v1`
- 对外地址：`https://chat.wy-jf.com:13121`

## 三个进程

| 进程 | 入口 | 做什么 |
|---|---|---|
| 接口 | `uvicorn app.api:app_factory --factory` | 现场接口、运维接口、图片外链。可以跑多个 worker |
| 飞书同步 | `python -m app.sync` | 整个系统唯一读飞书主 base 的地方。每 120 秒用 1 次调用看各表有没有变，变了才读 |
| 后台任务 | `python -m app.worker` | 写飞书业务表、天问建单和查证、发提醒、回写状态、清理图片。**只能跑一个** |

三个进程互不依赖：飞书卡住只影响同步，接口照常响应现场。

## 代码结构

```
app/
  api.py            接口
  sync.py           飞书配置同步
  configpkg.py      按地块打配置包
  events.py         事件库：新建 / 累加 / 恢复，按事件 ID + 序号去重
  images.py         图片：本机目录、限额、保留期、清理、签名链接、画框
  outbox.py         待执行的外部动作（先落库再执行）
  worker.py         后台任务循环和定时任务
  notify.py         飞书卡片提醒
  channels/
    feishu_biz.py   飞书渠道：写业务表、读回判定结果、回写点位状态和心跳
    tianwen.py      天问渠道：建单、查证、状态同步
  feishu.py         飞书客户端（读表一律走 search 接口）
  crypto.py         整行加密、令牌、链接签名
  manage.py         运维命令行
migrations/         建表脚本
deploy/             systemd 服务文件、环境变量模板
tests/              离线测试（SQLite + 假飞书 + 假天问）
```

## 部署

以下步骤**还没有执行过**。服务器：47.109.95.204，Python 用看板同款 3.11。

```bash
# 1. 代码和虚拟环境
mkdir -p /opt/ai-inspection && cd /opt/ai-inspection
#   把 ai_inspection_server/ 放到 /opt/ai-inspection/src
python3.11 -m venv .venv && .venv/bin/pip install -r src/requirements.txt

# 2. 环境变量（权限 600）
cp src/deploy/env.example env && chmod 600 env
cd src && ../.venv/bin/python -m app.manage gen-keys     # 生成三个密钥，填进 env
#   其余几项：数据库地址和密码、飞书应用凭证、运维群 chat_id、天问 Token

# 3. 图片目录
mkdir -p /data/ai_inspection_images

# 4. 建表（2026-11-10 已执行过，重复执行会自动跳过）
set -a; . ../env; set +a
../.venv/bin/python -m app.manage migrate

# 5. 先手动同步一次，看结果
../.venv/bin/python -m app.manage sync-once
../.venv/bin/python -m app.manage overview

# 6. 起服务
cp deploy/ai-inspection-*.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now ai-inspection-sync ai-inspection-worker ai-inspection-api

# 7. 阿里云安全组放通 13121；然后验证
curl https://chat.wy-jf.com:13121/ai_inspection/v1/healthz
```

证书：接口服务直接读 `/data/ai400/ai_workorder/ssl/wyjf/` 下现成的 `chat.wy-jf.com` 证书（到 2027-01-30）。
手工换证书后要 `systemctl restart ai-inspection-api`。

## 运维命令

```bash
python -m app.manage add-machine gyh-01 观云海云中苑 观云海云中苑   # 登记机器，打印令牌（只显示一次）
python -m app.manage revoke-machine gyh-01
python -m app.manage machines
python -m app.manage set-site 观云海云中苑 观云海云中苑 --channel tianwen
python -m app.manage sync-once [--allow-shrink]    # 飞书里确实删了大量行时才加 --allow-shrink
python -m app.manage overview
```

运维接口（请求头 `Authorization: Bearer <运维令牌>`）：

| 接口 | 用途 |
|---|---|
| `GET /admin/overview` | 机器在线数、同步状态、任务积压、近 1 小时外部调用、图片用量 |
| `POST /admin/machines`、`POST /admin/machines/{id}/revoke`、`GET /admin/machines` | 机器令牌 |
| `GET /admin/sites`、`PATCH /admin/sites` | 派单渠道、是否镜像写飞书、天问地块映射 |
| `GET /admin/rules`、`PATCH /admin/rules/{规则编码}` | 天问分类、建单阈值、处理时限 |
| `GET /admin/events`、`POST /admin/events/{事件ID}/close` | 查事件、手动关闭 |
| `GET /admin/orders?state=pending_config` | 待配置 / 待查证 / 转人工的工单 |
| `GET /admin/tianwen/types` | 天问分类树 |
| `POST /admin/outbox/requeue-dead` | 把已停止重试的后台任务重新排队 |

补齐地块映射或规则映射后，「待配置」的工单会自动重新排队。排队期间事件已经关闭的不再建单。

写飞书业务表、天问建单和查证这三类任务不会放弃：连续失败 12 次时提醒运维一次，之后每 30 分钟重试，直到成功。

## 现场接口（给现场程序 v3.0 用）

请求头 `Authorization: Bearer <本机令牌>`。一台机器只拿得到本地块的数据。

### `GET /config?version=<本地版本号>`

没变化：`{"changed": false, "version": "..."}`。有变化：

```json
{"changed": true, "version": "12-3cbb2e0928", "server_time": 1794300000000,
 "config": {
   "plot": "观云海云中苑", "sub_plot": "观云海云中苑", "channel": "feishu",
   "points": [{"record_id": "rec...", "name": "1 栋垃圾房", "auto_no": "202609141747",
               "rule_code": "20260624003", "scene": "环境类", "link": "rtsp://...",
               "status": "有效", "fields": {"...飞书整行，search 接口的形态..."}}],
   "rules": {"20260624003": {"record_id": "rec...", "fields": {}}},
   "model": {"record_id": "rec...", "fields": {}},
   "release": {"record_id": "rec...", "fields": {}},
   "roster": {}, "push_group": [{"id": "oc_..."}],
   "closed_events": [{"event_id": "...", "reason": "tianwen_closed", "closed_at": 1794300000000}]
 }}
```

- `points[].link / rule_code / auto_no / name / scene` 已经抹平成字符串。`fields` 里的公式和查找引用是
  `{"type": .., "value": [..]}` 的形态，和以前 GET 列表接口读到的不一样，现场尽量用抹平后的那几项。
- 规则表里状态为「无效」的规则不下发；录制类型不是「截图」的点位不下发。
- `closed_events`：最近 3 天被中台关闭的事件（天问结单、飞书里改了判定结果、运维手动关）。
  现场看到后停止跟踪。现场自己报的恢复不在里面。

### `POST /heartbeat`

`{"version": "3.0.0", "config_version": "...", "config_stale": false, "stats": {}, "upgrade": {"record_id": "rec...", "result": "成功", "err_log": ""}}`
建议 5 分钟一次。`upgrade` 只在升级完成后的第一次心跳里带。超过 15 分钟没有心跳，运维群会收到离线告警。

### `POST /points/status`

`{"items": [{"record_id": "rec...", "status": "无效", "err_log": "连续3次截图失败: ...", "at": 1794300000000}]}`
只报变化，外加每小时一次汇总。状态只能是「有效」或「无效」。变化会在 1 分钟内批量回写飞书点位表。

### `POST /events`

```json
{"event_id": "<UUID，现场生成>", "seq": 1, "action": "create",
 "at": 1794300000000, "point_record_id": "rec...", "unit_name": "云中苑环境",
 "ai_status": "违规", "ai_reason": "垃圾桶满溢", "duration_ms": 1200,
 "boxes": [{"label": "垃圾", "box_2d": [100, 200, 400, 600]}]}
```

- `action`：`create` 新建、`bump` 次数加一、`close` AI 判断已恢复。
- `seq`：每个事件从 1 开始递增。同一个 `event_id + seq` 重发多少次结果都一样。
- 返回 `{"event_id", "status": "open|closed", "close_reason", "alarm_count", "duplicate"}`。
  返回 `status=closed` 时现场停止跟踪这个事件。
- `409 unknown_event`：中台没有这个事件（先报 `create`）。`403`：事件或点位不属于本地块。`503 retry`：稍后重发。

### `PUT /events/{event_id}/images/{first|latest|recovery}?taken_at=<毫秒>&boxes=<JSON>`

请求体是图片原始字节。传原图，不要画框；框坐标放 `boxes`（0～1000 相对坐标）。
- 首次图不能替换；最新图每次累加时替换。
- `507 storage_full`：图片空间到上限，稍后重传；事件上报不受影响。

### `GET /events/open`、`GET /events/{event_id}/images/{kind}`

重装或本地状态丢失时，拉回本地块的未关闭事件和对应的图。

## 开发

```bash
pip install -r requirements.txt -r requirements-dev.txt
python3 -m pytest tests -q
```

默认用 SQLite 模拟数据库。SQLite 不检查字段长度，也不区分排序规则，有些问题测不出来
（比如 2026-11-10 在真库上才发现的 record_id 大小写冲突，见 `migrations/002`）。

同一套用例可以直接跑在真实 MySQL 上：设好 `AI_INSPECTION_DB_*` 环境变量，再加 `AI_INSPECTION_TEST_MYSQL=1`。
**它会清空所有 `ai_inspection_` 开头的表**，只能对还没有上线数据的库用。

2026-11-10：两个迁移已在 RDS `aivideo` 库执行，13 张表已建好（空表）；100 个用例在该库上全部通过。

## 还没做的

- 现场程序 v3.0（中台客户端、本地缓存、发件箱）和存量「AI跟踪中」记录的迁移脚本。
- 看板改读 `ai_inspection_` 表。
- 证书自动续期。
- 天问方未答复的几项，代码里先按默认值处理，联调时要改：结单 / 作废的状态名（`config.yaml` 的 `closed_states`、`void_states`）、
  卡片上「在天问中处理」的跳转入口、天问是否校验手机号格式。
