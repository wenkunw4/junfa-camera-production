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
    tianwen.py      天问渠道：登录（自动识别验证码）、建单、查证、状态同步
  feishu.py         飞书客户端（读表一律走 search 接口）
  crypto.py         整行加密、令牌、链接签名
  manage.py         运维命令行
migrations/         建表脚本
deploy/             systemd 服务文件、环境变量模板
tests/              离线测试（SQLite + 假飞书 + 假天问）
```

## 部署

2026-11-11 已部署到 47.109.95.204，三个服务都在运行，外网 `https://chat.wy-jf.com:13121` 可以访问。
2026-11-12 更新到 64d1a7d（导入命令、存图更新事件时间、看板取图接口）。

服务器上的目录（和看板 `/opt/ai-dashboard` 同样的摆法）：

```
/opt/ai-inspection/
  releases/<提交号>/   每次发布一个目录
  src -> releases/<提交号>
  .venv/               Python 3.11（/opt/uv-python 下那个）
  env                  环境变量，权限 600
  run.sh               运维命令入口
/data/ai_inspection_images/   图片
```

发新版本：

```bash
# 本机
git archive --format=tar.gz -o hub.tgz <提交号> ai_inspection_server && scp hub.tgz root@47.109.95.204:/tmp/
# 服务器
B=/opt/ai-inspection; mkdir -p $B/releases/<提交号>
tar -xzf /tmp/hub.tgz -C $B/releases/<提交号> --strip-components=1
$B/.venv/bin/pip install --only-binary=:all: -r $B/releases/<提交号>/requirements.txt
ln -sfn $B/releases/<提交号> $B/src
$B/run.sh migrate
systemctl restart ai-inspection-sync ai-inspection-worker ai-inspection-api
curl https://chat.wy-jf.com:13121/ai_inspection/v1/healthz
```

部署时踩到的几处：

- 线上没有 `config.yaml`，配置全部走 `env` 里的环境变量，发版时不用拷配置文件。
- 装依赖要加 `--only-binary=:all:`。服务器是 CentOS 7，不加的话 Pillow 会从源码编译，系统自带的编译器太老，编不过。
- `env` 是给 systemd 读的格式：值不加引号，也不要用 shell 的 `source` 去读它（密码里有特殊字符会被 shell 改掉）。
  手动执行运维命令一律用 `/opt/ai-inspection/run.sh <命令>`，它按 systemd 的方式读 `env`。
- `src` 是软链接，`cd src` 之后的 `..` 指向 `releases/`，不是 `/opt/ai-inspection`。命令里用绝对路径。
- `env` 里 `AI_INSPECTION_OPS_CHAT_ID`（运维群）还是空的：中台自身的告警现在发不出去。
- 天问渠道要在 `env` 里配 `AI_INSPECTION_TW_PASSWORD`（「AI视频巡检」账号的密码），不配就不建单。
  旧的 `AI_INSPECTION_TW_TOKEN` 不再使用，可以删掉。

证书：接口服务直接读 `/data/ai400/ai_workorder/ssl/wyjf/` 下现成的 `chat.wy-jf.com` 证书（到 2027-01-30）。
手工换证书后要 `systemctl restart ai-inspection-api`。

## 运维命令

```bash
R=/opt/ai-inspection/run.sh
$R enroll gyh-01 观云海云中苑 观云海云中苑        # 生成一次性接入码，填进版本发布表「中台接入码」
$R enrolls                                    # 接入码使用情况
$R add-machine gyh-01 观云海云中苑 观云海云中苑   # 手动登记机器，打印令牌（只显示一次）
$R revoke-machine gyh-01
$R machines
$R set-site 观云海云中苑 观云海云中苑 --channel tianwen
$R sync-once [--allow-shrink]    # 飞书里确实删了大量行时才加 --allow-shrink
$R overview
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

### `POST /enroll`（不带令牌）

`{"code": "ABCD-2345-EFGH", "plot": "...", "sub_plot": "...", "version": "3.0.1", "recent_records": ["rec..."]}` →
`{"machine_id", "token", "imported": {...}}`。中台先导入该地块飞书里「AI跟踪中」的记录，再发令牌，可能要一两分钟。
`404` 码无效、`403` 不是这个地块的、`410` 过期或已被新码作废、`409` 已用过、`503` 稍后再试（码不作废）。
`recent_records` 是现场最近 10 分钟自己写过的飞书记录号，飞书检索还搜不到的按号补读。
发了令牌但现场没切过来（没收到回包、预拉配置失败）时，30 分钟内、机器还没发过心跳，可以用同一个码再换一次；
旧令牌作废，已导入的事件按飞书里的新次数和新图更新。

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
现场 3.0.3 起心跳由后台线程发、`stats` 带 `started_at`/`last_tick_at`：心跳正常但这两个值 30 分钟没变（重启后第一轮巡检放宽到 60 分钟），运维群收到「现场巡检可能卡住了」，同一次停滞只报一次。只比较值有没有变（中台时间），不看现场时钟。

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

2026-11-10：两个迁移已在 RDS `aivideo` 库执行，13 张表已建好；100 个用例在该库上全部通过。
2026-11-11 起这个库里是线上数据，**不要再对它开 `AI_INSPECTION_TEST_MYSQL=1`**。

## 切换一个地块

现场程序 3.0.1 起可以远程接入，不用登现场机器：

1. 现场先远程升到 3.0.1（版本发布表照旧填目标版本、安装包 URL、SHA256，「是否升级」改「是」）。
   这一步只换版本，仍走飞书。
2. 中台生成接入码：

   ```bash
   /opt/ai-inspection/run.sh import-tracking 观云海云中苑 观云海云中苑 --dry-run   # 先看看会导入多少条
   /opt/ai-inspection/run.sh enroll gyh-01 观云海云中苑 观云海云中苑            # 打印接入码，24 小时有效、只能用一次
   ```

3. 把接入码填进版本发布表该地块那一行的「中台接入码」。现场 10 分钟内读到，自己完成：
   暂停写飞书 → 换令牌（中台同时导入该地块「AI跟踪中」的记录）→ 预拉配置 → 改 `.env` 和 `config.yaml` → 重启进中台模式。
   结果写回同一行的「升级结果」「报错日志」。`run.sh enrolls` 看接入码用掉没有、导入了几条。
4. 接入失败时现场继续走飞书。按「报错日志」处理后重新 `enroll`（新码会让旧码作废），再填一次。
   网络之类的临时问题现场会自己 10 分钟后重试，不用换码。

- 发布表那一行同时填了新版本和接入码时，现场先升级，升完再接入。
- 机器 ID 已登记在别的地块、或已吊销时 `enroll` 会拒绝，确实要改挂加 `--force`。
- 只支持经 `deploy/set_env.py` 启动的服务（安装器和远程升级装的都是）。

飞书渠道的地块，中台照旧写飞书业务表，看板不切也能看到。要让看板直接读中台（天问渠道必须切）：

```bash
cd /opt/ai-dashboard && .venv/bin/python -m app.sync.runner cutover --plot 观云海云中苑 --sub-plot 观云海云中苑 --channel feishu
```

看板要看中台的图，还要在看板环境变量里加 `DASH_HUB_BASE=https://chat.wy-jf.com:13121/ai_inspection/v1` 和 `DASH_HUB_ADMIN_TOKEN`（中台运维令牌）。

手动方式（登现场机器）：`add-machine` 拿令牌 → `import-tracking` → 现场 `.env` 加 `AI_INSPECTION_MACHINE_TOKEN`、`config.yaml` 打开 `hub` 段 → 重启服务。
导入过的记录记着原来的飞书 record_id，不会再往业务表新建一行。重复导入会跳过。

## 还没做的

- 证书自动续期。
- 天问查询接口（预计查数据库）。没有之前 `query_enabled` 是关的：建单结果不明（超时、断连）的单转人工，
  不自动重发；不同步天问工单状态，事件靠现场画面恢复来关，恢复时提醒人去天问结单。
  有了之后打开 `query_enabled`，并按实际状态名改 `closed_states`、`void_states`。
- 卡片上「在天问中处理」的跳转入口。

## 天问渠道（2026-11 新工单接口）

- 登录：账号「AI视频巡检」+ 密码 + 4 位图片验证码，换 `roadflow-token`（JWT，30 天）。验证码由 ddddocr 识别，
  认错就换一张，最多 6 次。token 加密存在 `ai_inspection_kv`，后台进程每小时看一次，剩不到 3 天就重新登录；
  登不上每天在运维群提醒一次。手动登录：`run.sh tw-login`。同一账号多处登录互不影响。
- 建单：`POST {base}/crm/IncidentRecordController/thirdparty/incident/add`，公区报事。
  - `commId`：地块的天问项目 ID，`run.sh set-site <地块> [子地块] --tw-comm <项目ID>` 配置。
  - `bigtypeId`：按现场 AI 给的类别（保洁 / 绿化 / 秩序）选，对应关系在 `tianwen.type_ids`。
    现场没给类别（3.0.2 以前的版本、模型没按格式答）时按摄像头场景分类兜底：环境类算保洁，其余算秩序。
  - `regionPlaceName`：摄像头名称（天问不校验）。
  - `incident_method`、`incident_source` 都传 8（自查报事）；`file` 是中台图片链接的 JSON 数组字符串。
- 什么时候重发：天问明确拒收（HTTP 4xx、报「不能为空」「不存在」、连不上）才按退避重发；
  超时、断连、5xx、其他业务报错都可能已经落单，算「结果不明」，转人工，运维群收到「建单结果不明，请先到天问查重」。
  在天问里按事件号（`AIX-…`）搜内容：查到了 `run.sh tw-link <事件号> <工单号>`，确认没有 `run.sh tw-resend <事件号>`。
- 登录失败不消耗建单次数：工单等 10 分钟再试，同一进程 10 分钟内不再登录；运维群每天提醒一次。
- 没有查询接口时：事件关闭后（现场恢复、飞书改判、运维关）工单不再跟踪，图片按期清理；
  过了处理时限、事件还开着的工单照常提醒一次。
- 项目 ID：2026-11-12 按 `reference/地块ID映射表.xlsx` 写入 156 个地块，一个标准地块对应多个天问项目时
  优先同名、否则取公区最多的（选用结果在 `reference/地块ID选用结果.xlsx`）。金俊广场不在表里，还没填。
  以后新出现的子地块是空的，建单会进「待配置」，用 `set-site --tw-comm` 补。
- 规则上的 `tw_type_value`、地块上的 `tw_room_id`、`tw_cust_id` 是旧接口用的，新接口不再需要。
