# AI 巡检中台（服务端）

现场巡检程序只和中台打交道，不再直接调用飞书。中台统一读飞书配置、存事件、对接天问和飞书机器人。
整体设计见 [巡检中台整体方案](../ai_inspection/docs/巡检中台整体方案.md)。

- 数据表前缀：`ai_inspection_`（和看板共用 RDS 的 `aivideo` 库，看板的 `dash_` 表不动）
- 接口前缀：`/ai_inspection/v1`
- 对外地址：`https://chat.wy-jf.com:13121`

## 环境卫生规则与车位设施复核

在中台环境执行 `python -m tools.parking_rule apply`，给 20260624003 的业务判定标准增加车位设施排除条件，保留其他规则和输出要求，刷新配置版本。规则由数据库维护时使用。重复执行不会追加相同条款。回退时先运行 `python -m tools.parking_rule rollback`，再切回旧版本。更新调度与二审服务，无需更新现场转发终端。

当同位置误判冷却开启时，二审还会核对同一地块、点位最近七天的天问误判工单（最多五条）。现场反馈须明确指认车位设施，仅限单一环境卫生目标。框中心横纵偏差均不超过画面对应边长的 3.5%，且两次首图局部对比通过时，沿用误判去重流程。原图缺失、画面有明显变化、多目标或多场景不复用此反馈。设冷却为 0 会同时关闭普通去重和现场反馈复用。保留原有人工复核流程。

## 本地 Qwen 安装与自检

通用安装包接入和纯转发终端自检共用巡检模型配置。厂商为「本地qwen」、关联模型库条目开启本机直连且厂商、模型版本、地址均匹配时，允许省略地块 API Key。中台按条目选择本机 Ollama 或 vLLM，配置包不包含地块密钥。仅填写厂商名称或使用远端接口仍需 Key。

本次仅更新中台 API，无数据库结构变更，无需重发客户端。部署后用待安装地块只读核对接入和自检条件。回滚时切回前一版中台目录并重启 ai-inspection-api。

## 三个进程

| 进程 | 入口 | 做什么 |
|---|---|---|
| 接口 | `uvicorn app.api:app_factory --factory` | 现场接口、运维接口、图片外链。可以跑多个 worker |
| 飞书同步 | `python -m app.sync` | 整个系统唯一读飞书主 base 的地方。每 120 秒用 1 次调用看各表有没有变，变了才读 |
| 后台任务 | `python -m app.worker` | 写飞书业务表、天问建单和查证、发提醒、回写状态、清理图片。**只能跑一个** |

三个进程互不依赖：飞书卡住只影响同步，接口照常响应现场。

## 巡检标签和场景统计

- 升级前核对有效的环境卫生规则 `20260624003` 及其业务判定标准。若旧组合规则 `20260624002` 有效且该条件不满足，迁移会中止。修复规则后可重跑迁移。
- 标准部署执行 022–024 迁移并补齐标签。旧组合规则在点位上自动展开为违停车、环境卫生、火灾、淹水。新增的三个独立规则沿用组合规则的派单配置，首次启用前请在「巡检规则」核对判定标准和派单分类。
- 在「巡检规则」修改唯一标签名称。绑定关系使用规则编码，改名无需重新分配。在「摄像头点位维护」勾选点位并点击标签，支持批量增删。未修改的点位沿用原规则，手动保存的标签优先于飞书原始值。确认清空标签会暂停该点位巡检。
- 一张图的已绑定场景共用一次主分析，保留原有复核流程。命中多项时合并为一条违规结论，按绑定顺序取首个命中规则派单。部分标签漏答且无明确违规时，不将该轮视为正常恢复。
- 看板按北京时间统计当日各场景的分析轮次，排除截图失败。每个命中标签分别计数，事件总数按事件去重。覆盖点位反映当前绑定，历史事件保留原有场景，升级前的轮次不推算分项结果。

## 代码结构

```
app/
  api.py            现场接口、运维接口、图片外链
  auto_enroll.py    按版本发布表条件自动生成并回写中台接入码
  cells.py          飞书单元格抹平与地块展示名（site_label）
  clock.py          统一北京时间工具
  config.py         配置加载（环境变量优先，其次 config.yaml）
  configpkg.py      按地块打包下发配置
  crypto.py         整行加密（Fernet）、令牌哈希、链接签名
  db.py             MySQL 连接池与 SQL 封装
  enroll.py         一次性接入码生成与换令牌
  events.py         事件库：新建 / 累加 / 恢复，按事件 ID + 序号去重，天问切换时间保护
  feishu.py         飞书客户端（读表一律走 search 接口）
  images.py         图片：本机目录、限额、保留期、清理、签名链接、画框
  import_tracking.py 切入中台前导入飞书「AI跟踪中」记录
  manage.py         运维命令行
  migrate.py        建表与迁移执行器
  notify.py         飞书卡片提醒与运维群告警
  outbox.py         待执行的外部动作（先落库再执行）
  runtime.py        运行上下文与 ai_inspection_kv 读写
  sync.py           飞书配置同步
  worker.py         后台任务循环和定时任务
  channels/
    feishu_biz.py   飞书渠道：写业务表、读回判定结果、回写点位状态和心跳
    tianwen.py      天问渠道：登录（自动识别验证码）、先传图再建单、查证、状态同步
tools/
  monitor_tianwen_feedback.py  天问工单误判反馈监控（读 StarRocks，发运维群卡片）
  sync_roster_source.py        外部花名册同步到巡检花名册表
  refresh_roster_people.py     按工号刷新巡检花名册人员字段
migrations/         建表与升级脚本（001～005）
deploy/             systemd 服务与定时器、env.example、monitor.env.example、run.sh
tests/              离线测试（SQLite + 假飞书 + 假天问，含运维工具测试）
```

## 部署

已部署在 `47.109.95.204`（外网 `https://chat.wy-jf.com:13121`），运行 3 个常驻服务（`api` / `sync` / `worker`）和 2 个定时任务（`ai-inspection-tw-feedback.timer`、`ai-inspection-roster.timer`）。

服务器上的目录（和看板 `/opt/ai-dashboard` 同样的摆法）：

```
/opt/ai-inspection/
  releases/<提交号>/      每次发布一个目录
  src -> releases/<提交号>
  .venv/                  Python 3.11（/opt/uv-python 下那个）
  env                     中台主环境变量，权限 600（模板见 deploy/env.example）
  run.sh                  运维命令入口
  roster/                 每日花名册同步脚本（sync_roster_source.py、refresh_roster_people.py、可选 temporary_numbers.json）
  feedback-monitor/       天问误判反馈监控脚本与 monitor.env（模板见 deploy/monitor.env.example）
/data/ai_inspection_images/                  事件图片
/var/lib/ai-inspection-tw-feedback/state.sqlite3  误判反馈监控状态库
```

发新版本（主服务）：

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

如本次改动涉及 `tools/` 或 `deploy/*.service|*.timer`，需额外同步独立目录和 systemd 单元：

```bash
# 同步花名册脚本与误判反馈监控脚本（独立于 src 软链，主发版不会自动覆盖）
cp /opt/ai-inspection/src/tools/sync_roster_source.py /opt/ai-inspection/src/tools/refresh_roster_people.py /opt/ai-inspection/roster/
cp /opt/ai-inspection/src/tools/monitor_tianwen_feedback.py /opt/ai-inspection/feedback-monitor/
# 如改动了 systemd 单元文件：
cp /opt/ai-inspection/src/deploy/ai-inspection-*.service /opt/ai-inspection/src/deploy/ai-inspection-*.timer /etc/systemd/system/
systemctl daemon-reload
```

部署时踩到的几处：

- 线上没有 `config.yaml`，配置全部走 `env` 里的环境变量，发版时不用拷配置文件。
- 装依赖要加 `--only-binary=:all:`。服务器是 CentOS 7，不加的话 Pillow 会从源码编译，系统自带的编译器太老，编不过。
- `env` 是给 systemd 读的格式：值不加引号，也不要用 shell 的 `source` 去读它（密码里有特殊字符会被 shell 改掉）。
  手动执行运维命令一律用 `/opt/ai-inspection/run.sh <命令>`，它按 systemd 的方式读 `env`。
- `src` 是软链接，`cd src` 之后的 `..` 指向 `releases/`，不是 `/opt/ai-inspection`。命令里用绝对路径。
- `AI_INSPECTION_OPS_CHAT_ID` 现已在生产 `env` 和 `monitor.env` 中配置，指向「AI视频巡检运维群」。
- 天问渠道要在 `env` 里配 `AI_INSPECTION_TW_PASSWORD`（「AI视频巡检」账号的密码），不配就不建单。
  旧的 `AI_INSPECTION_TW_TOKEN` 不再使用，已从模板移除。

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

后台任务每 10 分钟会自己做一遍这件事（`run.sh auto-enroll --dry-run` 只看不写）。一个地块要同时满足才发码：当前版本不低于 3.0.1，上报时间在 45 分钟以内，中台已经有这个子地块的截图点位和业务表 token，没有更高版本正在升级。已经在中台里、只是心跳断了的不发——那种机器的配置里还有中台段，发了码现场也会拒绝。程序重装后掉回飞书的（上报时间比中台最后心跳新一截）会再发一张码。报错日志里是「已经有 hub 段」或「不是经 set_env 启动」的不再自动试。

飞书渠道的地块，中台照旧写飞书业务表，看板不切也能看到。要让看板直接读中台（天问渠道必须切）：

```bash
cd /opt/ai-dashboard && .venv/bin/python -m app.sync.runner cutover --plot 观云海云中苑 --sub-plot 观云海云中苑 --channel feishu
```

看板要看中台的图，还要在看板环境变量里加 `DASH_HUB_BASE=https://chat.wy-jf.com:13121/ai_inspection/v1` 和 `DASH_HUB_ADMIN_TOKEN`（中台运维令牌）。

手动方式（登现场机器）：`add-machine` 拿令牌 → `import-tracking` → 现场 `.env` 加 `AI_INSPECTION_MACHINE_TOKEN`、`config.yaml` 打开 `hub` 段 → 重启服务。
导入过的记录记着原来的飞书 record_id，不会再往业务表新建一行。重复导入会跳过。

## 还没做的

- 证书自动续期。
- 天问已建工单明细回查。建单成功时中台保存天问返回的工单 ID（UUID），目前尚未自动取回天问业务单号、提交时间和处理状态。回执超时或断连时仍需人工查重；现场画面恢复只关闭巡检事件，天问结单需单独确认。
  - 2026-11-20 按 `reference/ERSync与StarRocks操作指引.html` 只读核验了两张 11 月 17 日的巡检工单。两张回执 UUID 均匹配到 `tidb_sync_combine.tb_incident_record.id`，对应业务单号（`incident_num`）为 `QYF202611011155`、`STCH3DK202611000734`。两条记录均有提交时间（`sub_time`）、状态码（`incident_state`），报事内容（`incident_content`）均含巡检事件标记 `AIX-`。
  - 接入前需核对状态码与结单、作废的对应关系，并测量从建单到分析库可查的延迟。当前 `query_enabled` 关闭；分析库暂时查无记录时，不能据此重发建单。
- 卡片上「在天问中处理」的跳转入口。

## 天问渠道（2026-11 新工单接口）

### 运维群误判反馈监控

中台服务器的 `ai-inspection-tw-feedback.timer` 每逢整点、15、30、45 分运行一次。脚本位于 `/opt/ai-inspection/feedback-monitor/monitor_tianwen_feedback.py`，通过 StarRocks 读取巡检工单的处理、撤销和回访反馈。明确反馈误判时，机器人向「AI视频巡检运维群」发送图文卡片，含业务单号、地块、点位、原报警、反馈原文、报警截图及该条反馈所附的现场照片。天问缺少原图时尝试读取同一事件的中台首次截图；图片不可用会在卡片中说明。提醒时间取决于天问数据同步进度。

运行用户为 `tw-feedback`，配置在同目录的 `monitor.env`。状态库 `/var/lib/ai-inspection-tw-feedback/state.sqlite3` 保存监控起点、群绑定和已发送记录，迁移或恢复服务时需一并保留。可用 `systemctl list-timers ai-inspection-tw-feedback.timer` 查看下次运行时间，用 `journalctl -u ai-inspection-tw-feedback.service -n 20` 核对执行结果。

### 建单与事件提醒

- 登录：账号「AI视频巡检」+ 密码 + 4 位图片验证码，换 `roadflow-token`（JWT，30 天）。验证码由 ddddocr 识别，
  认错就换一张，最多 6 次。token 加密存在 `ai_inspection_kv`，后台进程每小时看一次，剩不到 3 天就重新登录；
  登不上每天在运维群提醒一次。手动登录：`run.sh tw-login`。同一账号多处登录互不影响。
- 建单：`POST {base}/crm/IncidentRecordController/thirdparty/incident/add`，公区报事。
  - `commId`：地块的天问项目 ID，`run.sh set-site <地块> [子地块] --tw-comm <项目ID>` 配置。
  - `bigtypeId`：按现场 AI 给的类别（保洁 / 绿化 / 秩序）选，对应关系在 `tianwen.type_ids`。
    现场没给类别（3.0.2 以前的版本、模型没按格式答）时按摄像头场景分类兜底：环境类算保洁，其余算秩序。
  - `regionPlaceName`：统一为 `AI巡检摄像头`（2026-11-16 已只读核验 43 个已接入地块、42 个天问项目均存在唯一同名公区）。具体摄像头名称仍写入报事内容。
  - 不确定点位不建天问单：点位档案必须存在且未删除、归属与事件一致、飞书状态为有效且现场未报无效、摄像头名称非空、关联规则与事件一致，规则须有效并启用天问。事件进入时和实际发送前各检查一次。
    不满足时，本地工单跟踪行记为 cancelled（从未调用天问），通知运维；事件仍可继续跟踪和提醒。补齐后仅新事件建单，不补建该旧事件。
  - AI 类别缺失或不合法时，固定按环境场景→保洁、其余→秩序兜底；不因类别为空而拦截已确认点位。
  - 渠道在事件创建时固定。切换地块渠道不改存量事件，不补建旧飞书事件；通过 `run.sh set-site ... --channel tianwen` 或 `PATCH /admin/sites` 首次切到天问时会自动写入 `tianwen:cutover:<site_id>`（毫秒时间戳，重复设置不前移）；切换前产生的迟到事件、缺少产生时间或时间超前超过 5 分钟的事件仍走飞书，不补建天问单。
  - 天问附件使用首次报警图：有坐标画红框，无坐标为原图。先上传 `/common/upload/domain`，成功后把天问返回的下载地址写入工单。图片超过 300 秒未到会告警并继续等待，绝不先建无图单。上传失败每 60 秒重试，不消耗建单次数；成功地址按事件缓存在 `ai_inspection_kv`（重试复用，建单成功或取消后自动清理，超时条目由每日 `purge_logs` 兜底清理）。
  - `incidentMethod` 传字符串 `"8"`（自查报事），不传 `incidentSource`，沿用天问默认来源；`file` 是天问图片下载地址的 JSON 数组字符串。客户端拒绝空图片或中台外链建单。
- 什么时候重发：天问明确拒收（HTTP 4xx、报「不能为空」「不存在」、连不上）才按退避重发；
  超时、断连、5xx、其他业务报错都可能已经落单，算「结果不明」，转人工，运维群收到「建单结果不明，请先到天问查重」。
  在天问里按事件号（`AIX-…`）搜内容：查到了 `run.sh tw-link <事件号> <工单号>`，确认没有 `run.sh tw-resend <事件号>`。
- 登录失败不消耗建单次数：工单等 10 分钟再试，同一进程 10 分钟内不再登录；运维群每天提醒一次。
- 没有查询接口时：事件关闭后（现场恢复、飞书改判、运维关）工单不再跟踪，图片按期清理。
- 推送群（2026-11-17 起）：一个事件只发两条卡片，「AI 巡检发现问题」和「现场已恢复，请到天问结单」，都不 @ 人。
  次数升级、超过处理时限、天问结单都不再发群。建单失败、结果不明仍只发运维群。规则上的处理时限只用来填天问的预约时间。
- 项目 ID：2026-11-12 按 `reference/地块ID映射表.xlsx` 写入 156 个地块，一个标准地块对应多个天问项目时
  优先同名、否则取公区最多的（选用结果在 `reference/地块ID选用结果.xlsx`）。金俊广场不在表里，还没填。
  以后新出现的子地块是空的，建单会进「待配置」，用 `set-site --tw-comm` 补。
- 规则上的 `tw_type_value`、地块上的 `tw_room_id`、`tw_cust_id` 是旧接口用的，新接口不再需要。

## 花名册每日同步（`ai-inspection-roster.timer`）

服务器每日 `00:00:00` 触发 `ai-inspection-roster.service`（运行用户 `nobody`，使用 `/opt/ai-inspection/env`）：

1. 先执行 `sync_roster_source.py --apply`：将外部花名册源表同步到巡检主 base 的花名册表。
2. 再执行 `refresh_roster_people.py --apply`：按工号查飞书通讯录，刷新各角色的飞书人员字段。

若源表存在尚未修正的个别旧工号，可在服务器 `/opt/ai-inspection/roster/temporary_numbers.json` 放置本地临时映射（不入库，也可用 `ROSTER_OVERRIDES_FILE` 或 `--overrides` 指定路径），格式示例：

```json
[
  {"name": "张三", "old_number": "10000001", "new_number": "10000002"}
]
```

### 天问工单状态回填与运行上报

天问反馈任务增加工单状态写回，使用建单回执 ID 匹配 StarRocks 工单主表。处理中为 0，完成为 1，明确确认 AI 误判为 2。原群通知继续由原定时任务发送。上线先执行迁移并在监控任务的 monitor.env 中配置具有工单查询及状态更新权限的 aivideo 连接，保留原群绑定和通知去重状态。更新部署目录中的脚本后，从定时任务日志核对状态写回条数和通知结果。

新点位运行上报接口可以接收终端的截图、AI 和心跳状态。旧客户端继续使用现有状态接口，新增遥测在相应客户端版本发布后陆续可见。本次发布保留 AI_INSPECTION_CONFIG_SOURCE=feishu。

### 工单分类与中台运行参数

部署本版中台 API、Worker 和同步进程前，先通过 migrate 执行 011_order_dispatch_category.sql。新发往天问的工单在发送时保存实际分类，历史记录按事件类别和原有场景回退规则计算。工单统计沿用已确认建单且有发送时间的口径，分类数量额外核对天问回执。

### 2026-12-02 管理后台点位摘要

迁移 `014_camera_inventory_projection.sql` 为 `ai_inspection_point` 增加加密摘要列，保存台账所需的品牌、IP 和资料齐全性等信息。摘要由点位原配置派生，账号密码仍保存在原加密字段。发布脚本在切换服务前按批补齐历史摘要，新建和编辑点位及飞书同步随原配置写入摘要。如果旧版服务更新了原配置，查询通过原密文指纹校验并回退读取该条原配置。回滚应用版本可以保留新增列。

中台 Worker 和同步进程会读取后台保存的运行参数。清空某个参数值会恢复该进程启动时的配置。配置同步来源继续保持 feishu。

### 点位照片与客户端定向发布（2026-12-02）

上线先执行 `012_point_photos.sql` 和 `013_client_releases.sql`。照片由同步进程后台下载到 MySQL，首次导入完成后可从同步日志核对成功和失败数量。后台维护过的点位照片由后台接管。飞书同步仍开启时，后台新建的点位和其状态只写数据库。

按客户端下发的升级包经现有配置接口下发，升级结果经心跳按机器和任务 ID 写入数据库。旧任务迟到的结果不能覆盖新版任务。只有当前版本心跳达到目标才算版本已确认。保存最新升级包本身不下发。过渡期间飞书地块发布任务保留，定向任务状态以后台为准。

生产切换保留现用 `AI_INSPECTION_CONFIG_SOURCE`。客户端升级独立使用 `AI_INSPECTION_RELEASE_SOURCE`，默认 `database`，停用飞书版本发布表同步、旧升级下发和回写及飞书自动发码。数据库中的升级任务继续有效。需要回退升级兼容模式时可显式设置 `AI_INSPECTION_RELEASE_SOURCE=feishu`，并重启中台 API、Worker、同步进程和管理后台。已经开始执行的客户端安装无法由取消发布中断。

从飞书模式迁移的旧终端在管理后台获取新码后，通过现场接入工具换取机器令牌。保留现用配置来源期间，接入接口仍会导入飞书未关闭的跟踪记录，避免切换时遗漏事件。已接入终端无需重新发码。

### 中台视觉大模型影子审核与每日误判日报（2026-12-03）

- **改动原因与行为**：客户端初筛模型仍存在地坪反光、保洁洗地、车位内正常停车、亮灯行驶车辆、镜头起雾等视觉误判。中台新增 `app/ai_audit.py` 与迁移 `015_ai_audit.sql`（新建 `ai_inspection_audit` 表），默认关闭；开启后以 **`shadow`（影子模式）** 运行：
  - 仅在 `worker` 发件箱清空时串行审核 1 条新事件，**绝不阻塞、绝不拦截**天问建单、飞书同步与群卡片通知。
  - 首次启用时在 `ai_inspection_kv` 写入 `ai_audit:since` 水位，只审启用后的新事件（且在 24 小时内），防止上线瞬间回扫历史旧图冲击同卡服务。
  - 送审图片采用「全景带红框图 + 最多 2 张框内局部放大原图」，默认调本机 Ollama `qwen3.8:27b-q4_K_M`（`think=false`，均耗时约 5s）；连续失败 3 次自动熔断冷却 5 分钟。同时支持 `provider=openai`，后续可无缝切至 `GLM-4.6V` / `qwen3.5-plus` 等云端视觉模型。
  - **每日上午误判识别日报**：开启审核后，每日 `09:00`（可由 `AI_INSPECTION_AUDIT_REPORT_HOUR` 调整，`-1` 关闭）自动汇总昨日巡检事件、影子审核结论分布、与天问反馈（`handling_status` / `is_misjudge`）的昨日+近 7 天交叉对账、潜在误杀与拟拦截典型样本，以飞书卡片经发件箱（`ops_card`）推送至运维群（`AI_INSPECTION_OPS_CHAT_ID`）。
- **运维命令与接口**：
  - `/opt/ai-inspection/run.sh audit-once [--event-id <ID>]`：手工抽跑 1 条事件验证链路。
  - `/opt/ai-inspection/run.sh audit-report [--days 7]`：终端查看影子审核汇总与交叉对账。
  - `/opt/ai-inspection/run.sh audit-daily-report [--date YYYY-MM-DD] [--send]`：预览或补发某日误判识别日报卡片。
  - 运维接口：`GET /admin/audits`、`GET /admin/audits/summary`、`GET /admin/audits/daily`（以及 `GET /admin/overview` 中的 `audit` 摘要）。
- **回滚**：在 `/opt/ai-inspection/env` 将 `AI_INSPECTION_AUDIT_ENABLED=0`（或删除该行）并 `systemctl restart ai-inspection-worker`，立即停用审核与日报，保留历史审核数据不影响业务。

### 新地块默认天问渠道与看板 `dash_hub_cutover` 自动同步（2026-12-16）

- **改动原因与行为**：
  - 迁移 `020_default_site_channel_tianwen.sql` 将 `ai_inspection_site.channel` 默认值调整为 `tianwen`（存量地块不受影响）；通过同步（`sync._ensure_site`）、配置包兜底（`configpkg.ensure_site`）及管理后台「基础数据 → 地块与子地块」新建的地块均默认接入天问渠道。未补齐 `tw_owner_id` 前工单自动停留在 `pending_config` 并告警，补齐后自动重新排队。
  - 新增 `app/cutover_sync.py`，以 `ai_inspection_site` 作为派单渠道单一真源：无论通过管理后台（`PATCH /api/manage/hub/sites`）、中台接口（`PATCH /admin/sites`）、CLI（`set-site`）修改地块渠道，还是新建地块，都会同事务自动同步更新/插入看板 `dash_hub_cutover`（保留原 `cutover_at`），并写入单地块补投影标记（`cutover_sync:<site_id>`）由后台线程精准补齐历史工单。
  - 看板后台投影线程（`dashboard/app/hub_records.py` 每 30 秒执行 `refresh`）与日同步入口均自动执行 `sync_cutover_from_sites`，对任何直接改库或后补 `dash_site` 的记录持续兜底对齐，不再需要修改中台地块后再手工改 `dash_hub_cutover`。
- **回滚**：如需单个地块回退飞书，在管理后台或 `set-site --channel feishu` 切换即可，`dash_hub_cutover` 自动同步回 `feishu`。

### 恢复事件二审拦截（2026-12-17）

- **改动原因与行为**：
  - 迁移 `021_recovery_audit.sql` 新增 `ai_inspection_event.recovery_audit_state` 与 `ai_inspection_recovery_audit` 表。
  - 在 `block`（拦截）模式下，当已建未结天问单的事件收到客户端「恢复正常（`action=close`）」上报时，先挂起不立刻关闭也不推送群卡片，由 `ai-inspection-auditor` 拉取「整改前全景带框图 + 恢复全景图 + 同位置整改前后局部放大图」交由视觉大模型（`qwen3.8`）对比复核（首报新告警仍优先队列消费）。
  - 仅当二审明确判定 **`已恢复`** 时，才关闭事件并向物业群推送绿色 **「现场已恢复，请到天问结单」** 卡片；判定 **`未恢复`** 或 **`存疑`** 时拦截群卡片并保持事件 `open`（与天问未结工单和看板状态保持一致）。
  - 超时、审核进程失联、熔断或切换出 `block` 模式时自动降级放行（fail-open），并新增 `GET /admin/audits/recovery` 查询接口及 `summary.recovery` 统计。
- **回滚**：在管理后台将二审模式切出 `block`（如 `shadow`/`off`），系统自动释放所有挂起的恢复审核任务。

### 天问已结单/误判工单联动关闭事件并禁止补发恢复卡片（2026-12-23）

- **改动原因与行为**：
  - 定时反馈任务已将 StarRocks 中已结单（`handling_status=1`）或确认误判（`handling_status=2`）的状态回填至 `ai_inspection_order`，但此前未联动关闭仍处于 `open` 的巡检事件，导致此前被恢复二审拦截的跨天旧单在数天后恢复通过时仍向物业群补发「现场已恢复，请到天问结单」卡片。
  - 新增 `tianwen.close_handled_orders` 并在 `worker` 每 60 秒周期执行：发现 `handling_status IN (1, 2)` 的天问工单时，自动将对应 `open` 事件静默关闭为 `tianwen_closed` / `tianwen_void`（并置 `order.is_closed=1`、刷新站点配置版本以通知客户端停止跟踪）。
  - 同时在 `events.ingest`（收到 `close`）、`ai_audit`（恢复待审选取、超时兜底与切换模式放行）、`events.release_recovery_after_audit`、`tianwen.on_event` 及 `notify.send` 增加多重兜底，确保已结单或误判工单在任意竞态窗口下都不再消耗恢复二审模型、不再向物业群补发恢复卡片。
- **配置与迁移**：无新增数据库迁移，无新增环境变量。
- **回滚**：回切 `/opt/ai-inspection/src` 软链至上一版本并重启 `ai-inspection-api`、`ai-inspection-worker`、`ai-inspection-auditor` 即可。
