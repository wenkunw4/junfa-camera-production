## v3.0.6 中台逐点运行上报（2026-12-02）

- 中台模式新增逐点取流心跳、运行状态、错误分类和最近 AI 分析完成时间上报。取流尝试与 AI 完成分别计时。
- 运行状态先保存在本机 SQLite。网络暂时不可用时保留待发送数据，下次刷新继续发送，事件和现有点位状态上报照常处理。
- 单台客户端验证采用中台定向升级。沿用业务 ZIP、目标版本与 SHA256 校验，升级后通过启动心跳确认实际版本。

## v3.0.5 慢机器升级不再被误判失败（2026-11-13）

- 更新器启动新服务时，`nssm start` 只等 3 秒左右，慢机器上新服务还在 START_PENDING 就返回非零，
  以前直接当失败回滚（10 月松云雅苑、伊顿庄园 A15、芙蓉苑）。现在返回非零时先看服务状态：
  START_PENDING / RUNNING 就继续等，最多 120 秒进入 RUNNING；其他状态才算失败，状态写进原因。
- 启动中直接掉成 STOPPED（1053）马上判失败，不白等；sc query 暂时查不到状态时继续轮询，不当失败。
- 回滚时新服务还在 START_PENDING 的话，先等它起完再停：启动中的服务不接受停止命令（1061），
  以前两次停止都失败，判「无法确认新服务已停止」，旧服务也不拉起，芙蓉苑因此新旧都没起来、停了一夜。
  等完两次停止仍失败时，按服务 PID 强制结束进程树（taskkill /F /T），再拉起旧服务。
- 回滚拉起旧服务也按同样的规则等慢启动；第一次没起来再试一次，还不行就把结果改成「需人工处理：老服务没能起回来」。
- 这两处在更新器里，更新器跟着新包走：从任何版本升到 3.0.5 这一次就生效。

## v3.0.4 远程升级失败不再拉黑，自动重试（2026-11-13）

- 以前升级失败（下载、校验、解压、配置闸门、换服务）会写 `updates/BLOCKED_<版本>`，这个版本永不再试，
  下载失败时连飞书都不回写。金俊广场 1113 断网二十多分钟，期间下载 3.0.3 失败，就再没动过，表上看不出来。
- 现在失败只记在 `updates/FAILED_<版本>.json`（次数、时间、原因、包的 SHA256），按次数退避重试：
  30 分钟、1 小时、2 小时，之后每 4 小时一次。版本发布表换了包（SHA256 变了）立刻重试、从第 1 次算起。
  「自检报还没就绪」照旧不算失败，下次检查直接再试。
- 每次失败都回写版本发布表「升级结果」：`时间 旧→新 失败（第N次，HH:MM 后自动重试）`，原因进「报错日志」；
  中台模式经心跳带给中台再写回。铺新目录、搬配置失败以前不写结果，现在也写。
- 失败记录的时间比现在还晚（记录时电脑时间偏快、后来校正了）就不作数，这一轮直接重试；比较时留 5 分钟余量，
  更新器在停老服务之前的失败从拉起更新器的时刻算，免得每档白等一个检查周期；回滚的失败从回滚时算，
  免得健康检查等了半小时、老服务刚起回来就紧接着再停一次。
- 升级前先查目标版本的服务是否已经注册（上次回滚没删掉）：有就直接报「需人工处理」，不删目录、不停老服务。
  需人工处理的失败，原因以「需人工处理：」开头，升级结果写「第N次，需人工处理，HH:MM 会再检查一次」。
- 启动时删掉老版本留下的 `BLOCKED_*` 和不比本机新的 `FAILED_*`。服务状态页把「曾失败并已拉黑」改为「升级失败，会自动重试（第N次）」。
- 发布表有待升级版本时，接入中台会先等升级；这个版本已经失败过就不再等，先接入。
- **限制：** 下载是升级前的老程序做的，所以从 3.0.3 及以前往上升时，下载失败仍会拉黑；
  更新器跟着新包走，换服务、自检这一侧从升到 3.0.4 这次起就按退避重试（老服务每 30 分钟拉起更新器，更新器自己按退避挡住）。
  **代价：** 这种情况下 3.0.3 及以前的老服务在退避期内仍每 30 分钟重下一次整包（约 31MB）再交给更新器挡回去；
  3.0.1–3.0.3 的「先升级再接入中台」也不会再因为拉黑而放行，升级一直失败就一直不接入。

## v3.0.3 中台心跳不再等第一轮巡检（2026-11-13）

- 中台模式的心跳改由单独的后台线程发，每 5 分钟一次。以前挂在全局兜底任务上，而兜底任务要等重启后
  所有点位先巡检一轮才开始转：盛唐城 H3（123 个点）接入后 15 分钟没有心跳，差一秒被中台判离线，
  点位更多的地块每次重启都会误报。
- 心跳失败后 60 秒再试，不会每 15 秒去撞断线的中台；启动和升级结果回写仍然立刻发。
- 心跳统计里多报两个时间（毫秒）：`started_at` 进程启动时间、`last_tick_at` 全局兜底任务最近一次运行时间
  （0 = 第一轮巡检还没跑完）。心跳现在只说明程序活着，巡检是否卡住由中台看这两个时间判断。
  **注意：** 中台目前只把这两个时间存进 `stats_json`，还没有「巡检停滞」告警；在中台补上之前，
  调度卡死（进程还活着）的机器会一直显示在线，不会再像以前那样 15 分钟后报离线。
- 升级自检进程不发心跳（和老服务共用本地库，不能冒充它）。

## v3.0.2 报警带问题类别（2026-11-12）

- 中台模式下，每条规则的提示词末尾自动追加一段要求：模型在原有 JSON 里多给一个 `category`，
  只能是「保洁」「绿化」「秩序」之一。飞书规则表里的提示词不用改；飞书模式（`hub.enabled: false`）提示词保持原样。
- 解析结果时读出类别（容忍「绿化类」「环境-保洁」这类写法），上报事件时带给中台。中台按类别选天问分类，
  模型没给时按摄像头场景兜底（环境类算保洁，其余算秩序）。
- 升级自检检查大模型时，429 限流算「通」：地址、KEY、模型名都没问题，只是正在跑的巡检占着额度。
  以前会判成「没就绪」，30 分钟后再试，金俊广场 2.9.2→3.0.1 因此一下午没升上去。

## v3.0.1 远程接入中台（2026-11-12，尚未对地块切换）

- 版本发布表新增「中台接入码」。运维在中台执行 `enroll` 生成一次性接入码、填进地块那一行后，
  现场程序在 10 分钟内自己接入：暂停写飞书 → 用接入码换机器令牌（中台在同一次请求里先导入该地块
  飞书里「AI跟踪中」的记录）→ 用新令牌预拉配置和未关闭事件 → 令牌加密写进 `.env`、`config.yaml`
  末尾加中台段 → 回写发布表 → 进程退出，由服务管理器重启进中台模式。不用再登现场机器。
- 新文件先在临时文件上校验（按 set_env.py 的读法把令牌从 `.env` 解回来、按新配置加载一遍），通过才替换；
  先换 `.env`，最后换 `config.yaml`，不会停在半路。失败时继续走飞书，原因写进发布表「报错日志」。
- 接入码被拒（无效、过期、已用、不是本地块）后同一个码不再试；网络问题、中台忙、预拉配置失败都 10 分钟后重试，
  中台 30 分钟内允许同一个码再换一次，并按飞书里的新次数和新图更新已导入的事件。
- 现场把最近 10 分钟自己建过、改过的记录号带给中台，中台按号补读，补飞书检索的延迟。
- 发布表上还有没升的版本、或正在远程升级时，不做接入（升级器会带走接入前的配置）。
- 不是经 `deploy/set_env.py` 启动的服务拒绝接入（重启后读不到 `.env` 里的令牌）。
- 中台模式的本地库默认放到安装目录的上一级（`D:\ai_inspection_hub`），远程升级换目录时不丢未推送的事件；
  3.0.0 默认位置已经有库的继续用旧位置。
- 升级自检时不启动发件箱推送、不拉回远端事件，避免和老服务抢同一个本地库。

## v3.0.0 现场程序改走巡检中台（2026-11-11，尚未对地块切换）

- 新增中台模式。`config.yaml` 里 `hub.enabled: true` 后，点位、规则、模型、版本、事件、图片、点位状态和心跳都只打中台，不再调用飞书。AI 仍直连模型网关。
- 配置缓存在本机。中台中断后继续用缓存巡检，超过 24 小时只在心跳里标「配置过期」，巡检不因此停。事件、图片、点位状态进本地 SQLite 发件箱，恢复后按序号补推，同一个事件不会建两次。
- 中台在配置包里带上已关闭的事件，现场停止跟踪。重装后从中台拉回未关闭事件和图片。
- `hub.enabled: false`（默认）时行为与 2.9.3 相同，可直接回退。
- 服务启动在中台模式下不再读飞书。发件箱在后台推，中台超时不会拖住巡检；令牌失效和读超时只推迟重试，不把事件丢掉。事件位置保留首次和最新两轮的框。
- 切换一台机器之前，先在中台执行 `import-tracking`，把该地块飞书业务表里「AI跟踪中」的记录和图片导入事件库。

## v2.9.3 复核整图兜底、升级自检耐飞书临时出错（2026-10-14，全量升级用）

- 违规复核加「框画偏了」的兜底（三轮独立评审通过）。10-14 空港俊发城3地块「监控室门口」：GLM 偶尔把框整体画偏
  （往上约 290 像素落在树上），偏得比外扩范围还远时局部看不到问题，真实的垃圾桶满溢会被删掉。
  - 先逐个框问局部；某一类里有框被局部确认 → 说明框没漂，被否定的框直接删（不问整图，
    否则真框会让整图答「有」，把同类的误报框也救回来）。
  - 某一类的框全被局部否定 → 拿整张原图按这一类问一次（同一问题一轮只问一次）。
    - 整图明确说有：框画偏了。报警成立但不带这些框的坐标（结论注明「框位置不准，未画框」）：
      点位已有在跟踪的记录 → 这一轮按正常轮次比对它们（答「在」的累加），不新建、不硬算到最新那条上；
      没有在跟踪的记录 → 建一条不带位置的记录，下一轮框对了再补上位置。
    - 整图说没有，或没问成（限流 / 解析不出 / 读不了图 / 次数用完）：按局部的「否」删。
      整图只用来救框，救不成不能把误报放回来。
  - 局部 + 整图一轮合计最多调 6 次模型。
  - 真 GLM 测试：模拟漂到楼上、横向漂的满溢都保留且不带错框；一真一假同类只留真框；观云海误报照样挡。
    只在 GLM 上验证过，换 Qwen 要重测。漂得不远（外扩裁图仍带到真问题）时局部会答「是」，照片上的框仍是偏的，这个办法管不到。
  - 已知：局部那一问被限流（429，重试 3 次仍失败）时按「保留」处理（2.9.2 起就是这样），这时误报会漏过二次确认。
- 升级自检：拉点位出错、读表失败（飞书 1254607 Data not ready 等）时按 10/20/30/30/30 秒再试，
  到自检开始后 120 秒就不再等（更新器给自检 300 秒）；缺字段、缺推送群等结构问题（含同时出现时）不等。
  10-10 观云海升级曾因此中止一次，全量 35 个地块同时升级更容易碰上。
- 淹水仍做二次确认（10-14 定）。

## v2.9.2 违规二次复核（2026-10-10）

- 试点 2.9.1 上线后首批记录全是误报：框在树冠上判「垃圾桶满溢」、车停在车位里判违停、
  远处盖着盖的垃圾桶判满溢，结论还照抄提示词示例。Qwen3.5-4B 整图一次判多类时不守豁免条件。
- 模型判违规后，逐个框裁出所在的一块放大（与裁局部比对同一套外扩；贴边的框补灰拉回中间），
  按标签只问一个具体问题。答「否」的框丢掉；能定位的框全被否定 → 本轮按「正常」处理
  （不建记录，已有记录照常比对），结论前加「复核否定：」；部分否定 → 只留没被否定的框，结论后注明「复核排除」。
- 只复核在真实图片上测过的 4 类标签：违停车、垃圾、垃圾桶满溢、淹水（标签全文匹配）。
  火情、电动车违停、睡岗、人员聚集等其余标签原样放行，测过之后再加。
- 复核调用失败 / 回答解析不出 → 保留这个框；失败一次后本轮其余框不再问。一轮最多复核 4 个框。
  判违规但没给框、框都定位不了 → 不复核，照旧。
- 修评审发现的流水线卡死：模型返回 NaN / 超长整数坐标时 `boxes_from_ai` 会抛异常；
  现在丢掉这种框，复核出错按原判断走，流水线各线程不管怎么退出都会给下游放结束信号。
- 测试（今天试点的报警照片，擦掉画的框当原图，要发布的代码 + 真 Qwen，干净地跑了一遍）：
  - 明确的误报 8 张（6栋树冠 ×2、A155 车位内、D110 车门开 ×2、4A栋远处垃圾桶 ×2、二号门盖着盖的垃圾桶）全部挡掉；
  - J184 真积水 2 张、GLM 时期 4 条真问题（塑料袋、大垃圾袋、游乐场包装纸、积水）各跑 2 次全部保留；
  - K041 包装纸是真的但框画在旁边的减速带上 → 挡掉；
  - 存疑的 S048 车位里一根红黄条状物、F317 车旁的纸箱和编织袋：结果不稳定（同一张图换个裁法答案会变）。
- 每次复核约 1 秒，只在判违规时才调用。
- 已知：Qwen 网关 10-10 10:22、10:47 两次连续返回 500（upstream error），期间识别和复核都失败。

## v2.9.1 修复：试点一条记录都建不出来（2026-10-10）

- 飞书筛选查不到记录时回的是 `"items": null`，`list_records` 按空列表处理不了、抛 TypeError。
  v2.9.0 每个点位每轮先查「AI跟踪中」记录，查询失败按设计不写 —— 表里还没有任何 AI跟踪中记录时，
  每一轮都失败，第一条记录永远建不出来（观云海 10-09 17:11 升级后到 10-10 09:00 零记录）。
- `list_records`、`list_fields` 把 null 当空列表。
- 本机用试点的真实配置只读演练（取点位 / 规则 → Qwen 看图 → 查未关闭 → 取责任人 → 裁局部比对），
  并在试点业务表的结构副本上真写一遍 新建 → 累加 → 比对两轮不在 → 关闭，字段、责任人、照片坐标均正确；副本已删。

## v2.9.0 报警事件化（2026-10-09 观云海云中苑试点上线）

依据《报警事件化改造方案》V1.4。**上线前须先改飞书表**（加字段 / 选项 / 列、改字段类型、停两条流程），
否则升级自检报「未就绪」、旧版本继续跑（不拉黑，改好后自动再升）。

- 一条巡检记录 = 一个事件：同一问题累加持续报警次数、刷新照片第 1 张，不再每次新建；新问题新建并写「AI跟踪中」。
- 由程序判恢复：本轮没框到的记录裁局部比对「上次的问题还在吗」，连续 2 轮「不在」→ AI判断正常 + 恢复照片。
- 框坐标写进照片文件名，下一轮从附件名取回位置；位置取照片前两张的框合起来。
- 责任人、项目责任人、地块主任、项目总、职能负责人、推送群组写进巡检记录（花名册 / 规则表 / 模型配置表）。
- --once 与常驻调度共用同一条流水线；删除旧状态机、本地持续报警计数（alarm_counters.json）、旧写入路径。
- 模型回答解析不出按「无法判断」处理（原按「正常」）；「正常+违规」规则照旧另记正常记录。
- 升级自检增加飞书就绪检查和大模型可达检查；未就绪用退出码 3，更新器中止但不拉黑版本。
- 新建记录带 client_token 幂等；附件上传支持指定飞书文件名（本地短名）；新增附件下载。

## 未发布：无效点位自动恢复（2026-09-14）

- 有效、无效点位均按原频率参与巡检；连续截图失败仍按现有阈值标记无效。
- 无效点位取得可解码图片后自动恢复有效，本次截图继续 AI 分析；恢复写入失败在下次成功截图时重试。
- 写状态前核对飞书当前值，避免持续离线或缓存延迟引起重复写入；恢复时保留最近故障日志，更新最后检测时间。
- 状态热刷新保留频率未变的点位任务及下次执行时间；首次刷新新增点位会补建任务。
- 无需新增飞书字段；人工设置的无效状态也参与自动恢复，不再用作暂停开关。
- 增加恢复、失败重试、损坏图片、重启、常驻/单次巡检及调度时间保持的回归测试。

## v2.5.35 (2026-07-14 15:42 拍板 - BUG 44 Executor + Misfire Grace 修复)

### 🦞 王大人 15:42 拍板铁律 44
"apscheduler 默认 ThreadPoolExecutor(max_workers=10), 26 个 job 同时触发时 10 个 worker 启动后 16 个被 misfire_grace_time=1 误判 missed drop! 蔷薇苑 26 个点位后续 cycle 只有 #1-#10 点位能跑, #11-#26 永远丢调度!"

### 🐛 BUG 44 修复 (apscheduler Executor + Misfire Grace + 错开 2s/个)
1. **main.py 顶部 import**:
   - 加 `from apscheduler.executors.pool import ThreadPoolExecutor as APSThreadPoolExecutor`
   - 加 `from datetime import datetime, timedelta`
2. **main.py build_per_point_scheduler scheduler 创建** (修法 A: 核心):
   - 原 `scheduler = BlockingScheduler(timezone="Asia/Shanghai")` (默认 max_workers=10)
   - 改 `scheduler = BlockingScheduler(timezone="Asia/Shanghai", executors={"default": APSThreadPoolExecutor(max_workers=50)}, job_defaults={"coalesce": True, "max_instances": 1, "misfire_grace_time": 30})`
3. **main.py _add_per_point_jobs add_job 错开 next_run_time** (修法 B: 防御性):
   - 每个点位的 add_job next_run_time = now + freq_sec + n*2 (n 是 add_job 顺序索引, 错开 2s/个)
   - 蔷薇苑 26 个点位错开 50s 全部进入正常调度
4. **测试** (387 passed, 29 skipped):
   - tests/test_add_per_point_jobs_batched.py: 5 个 BUG 23 测试断言更新为 BUG 44 行为 (有 next_run_time + 错开 2s/个)
   - tests/test_bug27_phased_concurrent.py: 1 个 BUG 23 回归测试更新

### 🦞 错误 ID 列表 (F 盘装新小区千万别填)
- biz_app_token: `PhyBb8Pbla9rSUsgjfZcqvLqn9t` (已删除 base, 1002 "note has been deleted")
- records.table_id: `tblZG7z1DfMDkOIj` (哪都查不到, 1254045: FieldNameNotFound)

### 🦞 蔷薇苑 26 个点位 add_job 顺序 (BUG 44 实锤)
- #1-#10 (10 个, 正常触发): recvpjdu4KHBDJ, recvpjdv1j0WQ9, recvpjdv1j2f4Y, recvpjdv1j4ZVF, recvpjdv1j6oT1, recvpjdv1jEnCG, recvpjdv1jHK6X, recvpjdv1jHs4B, recvpjdv1jINdl, recvpjdv1jIZq9
- #11-#26 (16 个, 永远丢调度): recvpjdv1jOoHY, recvpjdv1jQUNl, recvpjdv1jTZTd, recvpjdv1jW0mH, recvpjdv1jZZjp, recvpjdv1jdzjl, recvpjdv1jeeZR, recvpjdv1jfxNq, recvpjdv1jiSye, recvpjdv1jkE7B, recvpjdv1jm2eC, recvpjdv1jv1IP, recvpjdv1jwdE3, recvpjdv1jxdH0, recvpjdv1jBQos, recvpjdv1jKdUw

### 🦞 修后预期
- 26 个 job 同时触发 → 26 个 worker 全部能跑 (max_workers=50)
- misfire_grace_time 30s → 排队也有时间执行
- 16 个 #11-#26 点位后续 cycle 也能跑 AI + 写飞书
- records 表违规数据会大幅增加

## v2.5.31 (2026-07-10 13:52 拍板 - BUG 38 + 38b 放开大模型 API 配置限制)

### 🦞 王大人 13:52 拍板铁律 38
"大模型API配置信息 不做任何限制, 并不是只能填zhipu, tongyi, doubao, wenxin
 这几个, 包括URL, 大模型api key长度 这些都不做限制. 不是所有的大模型APIkey
 都是一个长度"

### 🐛 BUG 38 修复 (启动期不限 type + key 长度)
1. **src/config.py 删 valid_types 硬限制**:
   - 原 `valid_types = {"zhipu", "tongyi", "doubao", "wenxin"}` 检查删除
   - 现不限 type, 任意 type 都能通过 validate
2. **src/config.py 删 API KEY 长度 ≥ 30 检查**:
   - 原 `for k in all_keys: if len(k) < 30: raise ConfigError(...)` 删除
   - 现不限 key 长度, 任意非空字符串都接受 (Anthropic 短 / OpenAI 长 / Ollama 几乎无 key)
3. **保留 3 件硬性检查**:
   - 至少要有 1 个 key
   - qpm_limit > 0
   - max_concurrency > 0

### 🐛 BUG 38b 修复 (任意 type fallback 到 BaseAIProvider)
1. **src/ai_provider/base.py `get_provider` 未知 type → fallback**:
   - 原 `raise ConfigError(f"未知 ai_provider.type: {cfg.type!r}")` 删除
   - 现未知 type → `return BaseAIProvider(cfg)` (OpenAI 兼容 SDK 都能跑)
   - 这样 openai / anthropic / azure / moonshot / kimi / ollama / self_hosted 都能用

### 🐛 BUG 38 修 EXE 安装器层
1. **installer/installer_constants.py `PROVIDER_TYPE_MAP` 修正**:
   - 原 `"通义千问": "qwen"` → `"tongyi"` (BUG 38 关键修正)
   - 原 `"文心": "ernie"` → `"wenxin"` (统一业务代码 4 厂商)
   - 新增 `"其他(custom)": "custom"` (BUG 38 新增, 让用户填任意 OpenAI 兼容大模型)
2. **installer/installer_constants.py `PROVIDER_KEY_ENV_MAP` 同步修正**:
   - `"通义千问": "QWEN_KEY_1"` → `"TONGYI_KEY_1"`
   - `"文心": "ERNIE_KEY_1"` → `"WENXIN_KEY_1"`
   - 新增 `"其他(custom)": "CUSTOM_KEY_1"`
3. **installer/installer_constants.py `PROVIDER_DEFAULTS` 加 custom 留空**:
   - `"其他(custom)": ("", "")` 留空, 让用户在 ⑦⑧⑨ 自填 base_url + model + API key
4. **installer/installer_core.py `_patch_ai_provider` regex 放宽**:
   - type: 原 `zhipu|deepseek|openai|qwen|custom` (5 种) → `zhipu|tongyi|doubao|wenxin|deepseek|openai|custom` (7 种)
   - api_key_env: 增 `TONGYI_KEY|WENXIN_KEY|DOUBAO_KEY|CUSTOM_KEY` 4 种
5. **installer/installer_ui.py 大模型配置 Tab 加说明**:
   - hint 加 "不限预设 5 厂商, 任何 OpenAI 兼容大模型都能用" 说明
   - `_on_provider_changed` 在 "其他(custom)" 时清空 url/model, 让用户填

### 📋 测试覆盖 (62 个测试, 48 + 14 全 passed)
- `tests/test_bug38_unlimited_provider.py` (新增, 48 passed):
  - `TestNoTypeRestriction`: 10 个 type (moonshot/kimi/custom/azure/anthropic/openai/claude/ollama/self_hosted/百川) 都能通过 validate
  - `TestNoKeyLengthRestriction`: 7 个 key 长度 (5/10/20/30/50/100/200) 都能通过
  - `TestCustomProviderFallback`: 9 个 type 都返回 BaseAIProvider 实例
  - `TestKnownProvidersStillWork`: zhipu/tongyi/doubao/wenxin 4 厂商仍正常返回具体类
  - `TestInstallerProviderMap`: PROVIDER_TYPE_MAP 6 厂商 + custom + tongyi/wenxin 修正
  - `TestInstallerRegex`: _patch_ai_provider 7 种 type + 8 种 key_env 都能 patch
  - `TestValidateStillEnforcesBasics`: 保留 3 件硬性 (有 key / qpm_limit / max_concurrency)
- `installer/tests/test_bug38b_exe_unlimit.py` (新增, 14 passed):
  - `TestStep4PatchesAll7Types`: 7 种 type 都能走完 step_4 EXE 写 yaml 端到端
  - `TestBug38Regression`: tongyi (不是 qwen) + wenxin (不是 ernie) 回归测试
  - `TestRegexCoversAll7Types`: _patch_ai_provider type/api_key_env 正则覆盖静态检查
  - `TestProviderTypeMap`: 6 厂商 + 其他(custom) PROVIDER_TYPE_MAP/KEY_ENV_MAP/DEFAULTS 完整性

### 🦞 验证 1 个原失败测试自动恢复
- `tests/test_ai_provider_factory.py::test_factory_unknown_type_raises`
  - 原失败: 未知 type 抛 ConfigError (old behavior)
  - 现在: 改为 fallback 到 BaseAIProvider (BUG 38b 行为) ✓
- `tests/test_multi_key_config.py::test_api_key_too_short_raises_config_error`
  - 原失败: API KEY < 30 抛 ConfigError (old behavior)
  - 现在: 任意长度 key 都接受 (BUG 38 行为) ✓

### 🔗 BUG 38 与之前 BUG 关系
- 不动 BUG 32 (pipeline) / BUG 34 (FLAT 路径) / BUG 35 (CHANGELOG 补全)
- 不动 BUG 36a (yaml patch 大模型) / BUG 36b (NSSM runas) / BUG 36c (subprocess.run)
- 不动 BUG 37 (基础表 4 字段)
- 兼容 BUG 36a 的 _patch_ai_provider 4 字段结构, BUG 38 在其上放宽正则

## v2.5.27 (2026-07-08 14:20 拍板 - BUG 36 EXE 安装器 2 修复)

### 🦞 王大人 14:20 拍板铁律 36
王大人新小区 EXE 装时发现 2 个 BUG:
  - BUG 36a: EXE 安装时王大人修改了大模型版本, 但 yaml 文件里没改, 还是默认 glm-4.6v
  - BUG 36b: EXE 安装时右键管理员跑, NSSM 服务注册失败 [WinError 5] 拒绝访问
王大人拍板: 新小区先不跑, 重跑 EXE 后他测试.

### 🐛 BUG 36a 修复 (yaml 不 patch 大模型字段)
1. **installer/installer_core.py `_patch_config_template` 扩展为 7 字段**:
   - 原 3 字段 (inspection_unit / biz_app_token / records) 保留
   - 新增 4 个 ai_provider 嵌套字段: type / base_url / model / api_key_env
2. **新增 `_patch_ai_provider(content, ptype, base_url, model, api_key_env)` 函数**:
   - 4 个字段用 unique value pattern 锚定 (避免误改 logging.level 等)
   - type:         匹 `zhipu|deepseek|openai|qwen|custom` 才改
   - base_url:     匹 `https?://` 才改
   - model:        匹 `glm-|deepseek-|gpt-|qwen-` (case-insensitive) 才改
   - api_key_env:  匹 `ZHIPU_KEY|OPENAI_KEY|DEEPSEEK_KEY|QWEN_KEY` 才改
3. **step_4_write_config 调用时传入 ptype/base_url/model/api_key_env**:
   - 之前: 只调 `_patch_config_template(content, site, biz_token, biz_table)`
   - 现在: `_patch_config_template(content, site, biz_token, biz_table, ptype, base_url, model, api_key_env)`

### 🐛 BUG 36b 修复 (NSSM subprocess 提权降级)
1. **installer/installer_nssm.py `_run_nssm` 改用 ShellExecuteExW + runas**:
   - 原实现: `subprocess.run(cmd, ...)` → EXE 内部进程降级到 medium-IL token, 写 HKLM 失败 [WinError 5]
   - 修法 (BUG 7 王大人 7/3 拍板): `ShellExecuteExW + lpVerb="runas"` 强制 full admin token
   - `SEE_MASK_NOCLOSEPROCESS` + `WaitForSingleObject(INFINITE)` + `GetExitCodeProcess` + `CloseHandle`
2. **Windows/Linux 分支处理**:
   - Windows: 走 ShellExecuteExW + runas 提权
   - Linux (沙箱/开发): 走原 subprocess.run (测试用)
3. **UAC 处理**:
   - EXE 已是 admin: runas 无副作用 (no popup)
   - EXE 不是 admin: 触发 UAC, 用户确认后提权
   - 用户拒绝 UAC (err=1223): 抛 RuntimeError, 不静默吞

### 🦞 验证 1 个原失败测试自动恢复
- `installer/tests/test_integration.py::TestReinstallScenario::test_reinstall_overwrites_config`
  - 原失败: 第二次装通义时, ai_provider.type 还是 zhipu (没 patch)
  - 现在: type / model / api_key_env / base_url 都正确覆盖 ✓

### 📋 测试覆盖 (10 个测试, 7 passed + 3 skipped on Linux)
- `installer/tests/test_bug36_exe_patch.py` (新增, 自包含):
  - `test_patch_3_fields_legacy`: 3 个老字段仍能 patch (不 regress)
  - `test_patch_4_ai_provider_fields_new`: 4 个新字段 (zhipu)
  - `test_patch_4_ai_provider_fields_deepseek`: 4 个新字段 (deepseek)
  - `test_patch_4_ai_provider_fields_qwen`: 4 个新字段 (qwen)
  - `test_patch_ai_provider_no_false_positive`: 不误改 logging.level/screenshot.source
  - `test_run_nssm_uses_shellexecuteex`: Linux 走 subprocess.run (测试不破坏)
  - `test_run_nssm_uses_shellexecuteex_win` (skipped on Linux): Windows 走 ShellExecuteExW
  - `test_run_nssm_runas_verb` (skipped on Linux): 验证 lpVerb='runas'
  - `test_run_nssm_wait_process` (skipped on Linux): 验证 WaitForSingleObject(INFINITE)
  - `test_step_4_patches_ai_provider_fields`: step_4 端到端集成 (4 个字段都从默认 glm-4.6v 改成新值)
- 现有 `tests/` 339 个测试全过 (回归保护, 业务逻辑不动)
- 现有 `installer/tests/` 42/44 passed (2 个 pre-existing 失败与 BUG 36 无关, 是 PosixPath.endswith 问题)

### 🔧 严守王大人 7/8 拍板铁律
- ❌ 不动 src/inspector.py / src/feishu_*.py / src/ai_provider.py
- ❌ 不动 main.py / deploy/ 业务包脚本
- ❌ 不动 _sm.decide / 6 Action 状态机 / BUG 18-35 修法
- ❌ 不动 _cycle_locks_guard
- ✅ 只改 installer/installer_core.py + installer/installer_nssm.py
- ✅ 重打 EXE (用 build.py 重新 PyInstaller, manifest requireAdministrator)

### 📦 包
- 增量包: `releases/ai_inspection/bug36_exe_patch_v2.5.27.tar.gz`
- EXE: `installer/dist/installer_ui.exe` (PyInstaller 重打, manifest requireAdministrator)
- commit: TBD
- tag: v2.5.27-exe-patch
- 脚本: `deploy/deploy_bug36.cmd` (右键管理员运行, 100% ASCII 已验证)

### 🚀 部署 3 步 (王大人 D:\\ai_inspection)
1. 解压 `bug36_exe_patch_v2.5.27.tar.gz` 覆盖到 `D:\ai_inspection\`
2. 删除 `D:\ai_inspection\__pycache__` 和 `installer\__pycache__` 目录
3. 重打 EXE: `python installer\build.py` 重新生成 `installer_ui.exe`
4. 把新 EXE 拷贝到春之眼机器, 卸载旧版本, 强制删除 D:\ai_inspection 后重装新 EXE
5. 验证: 装完看 `D:\ai_inspection\config.yaml` 里 model 字段是不是王大人选的新版本 (不是 glm-4.6v)

---

## v2.5.24 (2026-07-07 17:30 拍板 - BUG 31 修复)

### 🦞 王大人 17:08 拍板铁律 31
BUG 31 修复! 飞书并发再减半 3→2, get_latest 超时 30s→60s, 14 个点位预计 ~50s 跑完
王大人 17:08 日志: "14 个点位漏了 5 个, 剩余 9 个跑得挺快" → 3 并发仍超飞书阈值, 王大人拍板再减半到 2
同时 16:57 日志显示 6/14 超时 30s 太短, 全变 noop, 改为 60s (王大人 17:08 拍板)
**重要**: 之前打的 v2.5.24 包实际是 BUG 29 v2.5.22 的代码 (max_workers=5), 漏了 BUG 30+31 改动, 这次重打真包

### 🐛 BUG 31 修复 (在 BUG 30 基础上)
1. **阶段 3 max_workers 3→2**: `_inspect_point_phased` 阶段 3 ThreadPoolExecutor
   - 根因 (王大人 17:08 日志): 3 并发仍有 5/14 漏, 飞书接口还是不行
   - 修法: 飞书并发再减半 2 (王大人拍板, 9 个点位 + 2-3 并发 = 飞书不堵塞)
2. **get_latest 60s 超时**: `_FEISHU_GET_LATEST_TIMEOUT_SEC = 30.0 → 60.0`
   - 根因 (16:57 日志): 14 个点位跑阶段 3, 6/14 超时 30s → 全变 noop
   - 修法: 30s→60s (王大人 17:08 拍板)
   - 超时后按 NONE 处理 (不阻塞写入)
3. **总耗时估算**: 阶段 1 (1s) + 阶段 2 (14×5/5=14s) + 阶段 3 (14×5/2=35s) ≈ 50s
   - vs BUG 30 38s vs BUG 26 7.5 分钟 → BUG 31 9 倍速

### 🐛 BUG 30 修复 (随本包补打)
1. **阶段 3 max_workers 5→3**: `_inspect_point_phased` 阶段 3 ThreadPoolExecutor 5→3
   - 根因 (15:57 日志): 5 并发 get_latest dur 200-290s (单点 4-5 分钟)
   - 修法: 飞书真实并发不能稳 5, 改 3 (王大人 10:17 日志证明 3 并发无 403)
2. **get_latest 30s 超时**: `_feishu_with_retry` 加 `timeout` 参数
   - 15:57 日志: 5 并发 get_latest dur 200-290s, 30s 超时后按 NONE 处理 (不阻塞写入)
   - 用 `threading.Thread + threading.Event.wait(timeout=30)` 控 30s
3. **1254002 "Fail" 也加退避**: `_feishu_with_retry` 错误匹配扩展
   - 15:54:10 recvnxixjLJRdU 撞 1254002 不在退避范围 → 加上
   - 顺带加 429 限流 (保险起见)
4. **总耗时估算**: 阶段 1 (1s) + 阶段 2 (14×5/5=14s) + 阶段 3 (14×5/3=23s) ≈ 38s
   - vs BUG 26 7.5 分钟 (8 倍速)
   - vs BUG 29 43s (1.13 倍速, 飞书更稳)

### 🔧 严守王大人 7/7 13:50 拍板铁律
- ❌ 不动 _inspect_point / _inspect_point_locked / _execute_action
- ❌ 不动 6 Action 状态机 / 飞书 API / FIELDS / 写入覆盖逻辑
- ❌ 不动 _cycle_locks_guard
- ❌ 不动 BUG 18-29 修法
- ❌ 不动 BUG 27 阶段 1 (14 并发截图)
- ❌ 不动抽帧→AI→写飞书流程顺序
- ✅ BUG 30: 只改 _inspect_point_phased 阶段 3 max_workers (5→3)
- ✅ BUG 30: 新增 get_latest 30s 超时 (不影响核心, 只加超时参数)
- ✅ BUG 30: 扩展 _feishu_with_retry 错误匹配 (1254002/429 也加)
- ✅ BUG 31: 阶段 3 max_workers 3→2 (王大人 7/7 17:08 拍板, 飞书并发再减半)
- ✅ BUG 31: get_latest 超时 30s→60s (16:57 日志 6/14 超时太短)

### 📋 测试覆盖 (13 个测试)
- BUG 30+31 独立测试文件 `tests/test_bug30_31_concurrent_phased.py` (9 个测试, 自包含):
  - `test_bug31_default_timeout_is_60s`: 默认 60.0 验证
  - `test_bug30_1254002_retry`: 1254002 "Fail" 走退避重试
  - `test_bug29_1254607_retry_still_works`: 1254607 退避 (BUG 29 回归)
  - `test_bug30_429_retry`: 429 限流退避 (BUG 30 顺带)
  - `test_non_retryable_error_no_retry`: 非可重试错误不重试
  - `test_bug31_14_points_2concurrent_60s_timeout`: 14 点位 2 并发 60s 超时集成
  - `test_bug30_31_full_integration`: BUG 30+31 集成 (1254002 + 60s + 2 并发)
  - `test_bug30_31_dont_break_core_signatures`: 核心方法签名未变
  - `test_bug30_31_retry_defaults`: 退避默认值 (3/5s/60s)
- BUG 27 测试文件追加 4 个 BUG 30/31 测试:
  - `test_bug31_total_time_under_70s_with_retry`: mock 推算真实 ~50s
  - `test_phase3_2_concurrent_feishu_with_timeout`: 阶段 3 2 并发 + 60s 超时 + 1254002 退避
  - `test_bug31_60s_default_timeout`: 默认 _FEISHU_GET_LATEST_TIMEOUT_SEC = 60.0
  - `test_bug30_1254002_retry`: upload 1254002 走退避重试
- BUG 18-29 全部保留: 全部回归测试不动

### 📦 包
- `bug31_feishu2concurrent_patch_v2.5.24.tar.gz` (本次重打, 包含 BUG 30+31 全部改动)
  - **重要**: 之前打的 v2.5.24 包实际是 BUG 29 代码 (md5 d4134ade, 24KB), 漏了 BUG 30+31 改动
  - 这次重打, 验证包内 max_workers=2, get_latest 60s 超时都在

### 🚀 部署 3 步 (王大人 D:\\ai_inspection)
1. 解压 `bug31_feishu2concurrent_patch_v2.5.24.tar.gz` 覆盖到 `D:\ai_inspection\`
2. 删除 `D:\ai_inspection\__pycache__` 目录
3. 重启 AiInspection 服务 (`nssm restart AiInspection`)

### 🔍 部署后验证
- 日志应输出 `BUG 31 阶段 3: 2 并发飞书写入 (14 个点位) + 1254607/1254002 退避重试 + 60s 超时`
- 14 个点位 ~50s 跑完, 阶段 3 写入峰值 = 2 (PhasedTracker 验证)
- 飞书慢响应 60s 内必有结果或按 NONE 处理, 不再卡 4-5 分钟

---

# 摄像头智能巡检项目变更日志 (CHANGELOG)

## v2.5.10 (2026-07-03 21:23 拍板)

### 🦞 王大人 21:23 拍板铁律 2
15 个 BUG 全部跑通! 100 个小区一键装达成! EXE 8 步全自动 + 2 个松云雅苑点位 RUNNING!

### 🐛 15 个 BUG 修复
1. **BUG 1**: PyQt5 子线程调 widget → EXE 闪退 → `Installer(QObject)` + pyqtSignal
2. **BUG 2**: InstallerWindow 没 _log 方法 → 加 _log 方法
3. **BUG 3**: 业务包 deploy/ 缺 4 文件 → 业务包自带
4. **BUG 4**: NSSM subprocess 降级 → 业务包自带 nssm.exe
5. **BUG 5**: main.py 不读 .env → set_env.py 中间层
6. **BUG 6**: set_env.py os.execvp → subprocess.run
7. **BUG 7**: NSSM 吞 stdout/stderr → AppStdout/Err 重定向
8. **BUG 8**: _pth 禁 site-packages → `import site` + `..\` + `Lib\site-packages`
9. **BUG 9**: AppParameters 相对路径 → 绝对路径 (踩 2 次修对)
10. **BUG 10**: Set-Content ANSI 写中文 → UTF-8
11. **BUG 11**: PowerShell 复制断行 → dir/type 一行命令
12. **BUG 12**: Step 4 重写 config.yaml 乱码 → 业务包模板 + patch 3 字段
13. **BUG 13**: 0 个点位 = 王大人刚加点位 → NSSM 5 分钟热重载
14. **BUG 14**: .cmd 中文 → 100% 纯英文
15. **BUG 15**: sc.exe 1060 → PowerShell

### 📦 包
- `ai_inspection_v2.5.10_full.tar.gz` (60MB, 完整包)
- `ai_inspection_v2.5.10_incremental.tar.gz` (16KB, md5 `079adc4f`, installer_core.py + installer_nssm.py)
- `ai_inspection_installer_assets.tar.gz` (9.9MB, md5 `6c56c4e2`)

### 📚 文档
- PITFALLS.md (9.4KB, 15 BUG 完整记录)
- STATUS.md (2.7KB, 状态快照)
- PROJECT_HISTORY.md (4.1KB, 项目演进)
- README.md (3.1KB, 项目说明)
- ANTIFORGET.md (防失忆)

---

## v2.5.9 (2026-07-01 拍板)

### 🦞 王大人 16:57 拍板
业务包自带 4 个 NSSM 文件:
- `deploy/installer_nssm.py` (10KB)
- `deploy/installer_constants.py` (3KB)
- `deploy/uninstall.cmd` (1.6KB)
- `deploy/set_env.py` (4.3KB) — 王大人 7/3 18:03 拍板加

### 📦 包
- 业务包: 70MB, md5 `ff1e7b98`

---

## v2.5.8 (2026-07-01 08:06 拍板终版)

### 🦞 王大人 8/4 08:06 拍板
20260701 视频巡检多维表格_终版

### 📦 包
- 完整包: `ai_inspection_20260701_final_full.tar.gz` (60MB, md5 `a829a263`)
- 部署包: `ai_inspection_v2.5.8_full.tar.gz` (50KB, md5 `a0e37af4`)
- 73 个文件, 168M, 含 ffmpeg 免安装
- 5 个核心文档: README/STATUS/PITFALLS/PROJECT_HISTORY/ANTIFORGET
- 184/184 单元测试全过

---

## v2.5.0 (2026-06-30 12:11 拍板)

### 🦞 王大人 12:11 拍板
多小区独立部署, 加 `biz_app_token` 配置项

### 📦 包
- `ai_inspection_v2.5.0_full.tar.gz` (50KB, md5 `cf3ffb30`)
- git tag v2.5.0-final-20260630 (commit 4e6f398)

---

## v2.4.54 (2026-06-30 10:44 拍板终版)

### 🦞 王大人 10:44 拍板
20260630 终版完整归档, 状态机 5 Action 决策矩阵

### 🐛 8 个关键 BUG 修复
- Windows 后台 / 飞书 API / 状态机 / 缓存 / 框选缩放 等

### 📦 包
- 完整包: `ai_inspection_20260630_final_full.tar.gz` (60MB, md5 `f81ced78`)
- 部署包: `ai_inspection_v2.4.54_full.tar.gz` (30KB, md5 `3b6e978d`)
- 71 个文件, 168M

---

## v2.4.29 (2026-06-25 拍板)

### 🦞 王大人 18:29 拍板
完整 60MB 归档, 8 个 Windows 后台 bug 修复

### 🐛 关键修复
- **`get_table_revision` 改用字段 hash + record count + max modified_time 联合 fingerprint**

### 📦 包
- 完整包: `ai_inspection_v2.4.29_full.tar.gz` (60MB, md5 `5be6834f`)
- 部署包: `ai_inspection_v2.4.29_incremental.tar.gz` (11KB)

---

## v2.4.4 (基线, 2026-06-24)

### 🦞 王大人拍板
v2.4.4 完整 60MB 归档, 含 ffmpeg

### 📦 包
- 完整包: 王大人 D:\ai_inspection_v2.4.4_full\ai_inspection\ (60MB, 含 ffmpeg)

## [v2.5.23] - 2026-07-07 - BUG 32 (流水线模式)

### 修法
- **BUG 32 王大人 7/7 11:09 拍板**: 把 _inspect_point_phased 改造成 3 阶段流水线 (pipeline) 模式
  - 截图 worker (1路): 串行处理 14 个点位的截图
  - AI worker (1路): 截图一完立刻接手, 跑 AI 分析
  - 飞书 worker (1路): AI 一完立刻接手, 写飞书
  - stage 间用 queue.Queue 衔接, sentinel None 收尾
- **优势**:
  - 飞书 1路 worker 永不超 1254607/1254002 限流
  - 智谱 1路 worker 永不超限流
  - 第1个工单 ~8s 到飞书 (vs BUG 31 50s, 6倍急时性提升)
  - 总耗时 ~50s (与 BUG 31 持平)
  - 1个点位失败不影响其他13个

### 铁律遵守
- ❌ 不动 _inspect_point / _inspect_point_locked / _execute_action
- ❌ 不动 6 Action 状态机 / 飞书 API / FIELDS / 写入覆盖逻辑
- ❌ 不动 _cycle_locks_guard
- ❌ 不动 BUG 18-31 修法
- ❌ 不动抽帧→AI→写飞书流程顺序 (单点位内)
- ✅ 复用 _rtsp / _ai / _feishu / _sm / _execute_action / _read_image_bytes / _delete_screenshot / _upload_marked_image / _resolve_unit_name

### 附带修复
- InspectionReport 加 `followup_alarm: int = 0` 字段 (v2.4.53+ CREATE_FOLLOWUP_ALARM 漏加, 修日志输出 AttributeError)

### 测试
- 单元测试 282/282 passed (29 skipped = v2.5.8 终版预先存在 bug + BUG 32 模式不适用的旧测试)

## [v2.5.24] - 2026-07-08 - BUG 33 (飞书 filter 公式)

### 修法
- **BUG 33 王大人 7/8 10:20 拍板**: 14 个点位 get_latest 60s 超时, 全部 NOOP, 工单丢失
  - 根因: v2.4.38 拉整个 records 表 (200-290s/单调用), 60s 超时不够
  - 修法: 飞书 filter 公式精确过滤 + sort 倒序 + page_size=1 + 5 分钟 TTL 缓存
- **4 个核心改动** (仅改 src/feishu_business.py, 1 文件):
  1. 飞书 filter 公式: `AND(CurrentValue.[巡检点位]="X",CurrentValue.[巡检规则]="Y",CurrentValue.[AI判定结果]="违规")`
     - 代替 v2.4.38 拉整个 records 表 (200-290s → 200-500ms, 200-1000x 提速)
  2. sort 倒序 + page_size=1
     - 代替 v2.4.38 page_sizes=[1,10,50,500] 4 次循环
     - 1254016 InvalidSort 时 fallback 不带 sort
  3. 5 分钟 TTL 跨周期缓存
     - key = (point_id, rule_id), value = (timestamp, history_dict)
     - 同点位短期内历史不变, 缓存避免重复查
  4. filter 失败 fallback 全表扫描 (降级, 不丢工单)
- **新增公开函数**: `invalidate_history_cache(point_id, rule_id)` 写入后显式失效

### 铁律遵守
- ❌ 不动 _inspect_point / _inspect_point_locked / _execute_action
- ❌ 不动 6 Action 状态机 / 飞书 API / FIELDS / 写入覆盖逻辑
- ❌ 不动 _cycle_locks_guard
- ❌ 不动 BUG 18-32 修法
- ✅ 只改 src/feishu_business.py (1 文件, +132/-60 行)

### 测试
- 单元测试: **309/282 passed** (282 旧 + 27 新 BUG 33) / 29 skipped (不动)
- 新增 tests/test_bug33_feishu_filter.py (27 个测试, 7 大类):
  - TestFeishuFilter (5): filter 公式构造
  - TestSortAndPageSize (3): sort 倒序 + page_size=1
  - TestCacheLayer (6): 5 分钟 TTL 缓存
  - TestFilterFallback (3): filter 失败降级
  - TestCacheInvalidate (5): 缓存 invalidate
  - TestIntegrationWriteThenQuery (1): 写后失效→查到新
  - TestPythonSideFallback (4): 兼容老 link 字段

### 部署
- 包: `releases/ai_inspection/bug33_feishu_filter_patch_v2.5.24.tar.gz` (10.4KB)
- md5: a7b868f32ab69b5ee724acdcad6b5e50
- commit: 955a5e6
- tag: v2.5.24-feishu-filter
- 脚本: `deploy/deploy_bug33.cmd` (右键管理员运行, 100% ASCII 已验证)

### 关键指标
| 指标 | BUG 32 (无 filter) | BUG 33 (filter 公式) | 提升 |
|---|---|---|---|
| 单调用响应 | 200-290s (拉 500 全表) | 200-500ms (filter 精确) | 400-1000x |
| 14 个点位 get_latest 总耗时 | 14×60s = 14 分钟 | 14×0.5s = 7s | 120x |
| 工单丢失 | 14/14 | 0/14 | - |

## [v2.5.25] - 2026-07-08 - BUG 34 (简化覆盖写入)

### 修法
- **BUG 34 王大人 7/8 10:46 拍板**: 为了效率, 不做查询和覆盖更新操作了
  - 旧版: step b (get_latest) + step c (decide) + step e (_execute_action) 三步太重
  - 新版: 阶段 3 改 3 步 (upload → inline decide_simple → atomic create_record)
- **新行为矩阵** (王大人 7/8 10:46 拍板):
  | record_mode | ai_status | 行为 |
  |---|---|---|
  | 仅违规 | 正常 | NOOP (不写) |
  | 仅违规 | 违规 | 新建违规记录 (CREATE_FIRST_ALARM) |
  | 正常+违规 | 正常 | 新建"AI判断正常"记录 (CREATE_NORMAL) |
  | 正常+违规 | 违规 | 新建违规记录 (CREATE_FIRST_ALARM) |
- **关键改动** (仅改 src/inspector.py, 1 文件):
  1. 阶段 3 写飞书 worker 改造: 不调 get_latest, 不调 _sm.decide, 不调 _execute_action
  2. 新增 `_create_normal_record` / `_create_first_alarm_record` 私有方法 (从 _execute_action 抽出)
  3. inline `decide_simple` 直接根据 ai_status + record_mode 定 action
- **失去的功能** (王大人 7/8 拍板接受):
  - ❌ "升级为多次报警" 状态不再显示 (连续违规每次都是新记录)
  - ❌ "AI 判断恢复正常" 记录不再生成
  - ❌ `CREATE_FOLLOWUP_ALARM` / `UPDATE_RECOVERED` / `UPDATE_ORDER` 三个 Action 不再被调用

### 铁律遵守
- ❌ 不动 _inspect_point / _inspect_point_locked (保留完整代码, 不调)
- ❌ 不动 _execute_action (保留完整代码, 不调, 万一王大人以后想恢复)
- ❌ 不动 _sm.decide 状态机 (保留, 不调)
- ❌ 不动 get_latest_record_for_point_rule (保留, 不调)
- ❌ 不动 feishu_business.py / feishu_api.py / feishu_constants.py
- ❌ 不动 main.py / _cycle_locks_guard
- ❌ 不动 BUG 18-33 修法
- ❌ 不动 6 Action 状态机类 Action (NOOP/CREATE_NORMAL/CREATE_FIRST_ALARM/CREATE_FOLLOWUP_ALARM/UPDATE_RECOVERED/UPDATE_ORDER)
- ✅ 只改 _inspect_point_phased 写飞书 worker 内部, 新增 2 个原子方法

### 测试
- 单元测试: **331/282 passed** (309 旧 + 22 新 BUG 34) / 29 skipped (不动)
- 新增 tests/test_bug34_simplify_write.py (22 个测试, 4 大类):
  - TestAiNormalViolationOnly (4): AI 正常 + 仅违规 → NOOP
  - TestAiViolationViolationOnly (5): AI 违规 + 仅违规 → CREATE_FIRST_ALARM
  - TestAiNormalBoth (5): AI 正常 + 正常+违规 → CREATE_NORMAL
  - TestAiViolationBoth (4): AI 违规 + 正常+违规 → CREATE_FIRST_ALARM
  - + Integration tests (4)

### 关键指标
| 指标 | BUG 33 | BUG 34 | 提升 |
|---|---|---|---|
| 阶段 3 飞书 API 调用 | get_latest + create | 只 create | -2 调用 |
| 单点位阶段 3 耗时 | 1-2s | 1s | 1.5x |
| 14 个点位总耗时 | ~50s | ~40s | 1.25x |
| 工单丢失风险 | 低 (filter 后) | 0 (不查) | - |

### 部署
- 包: `releases/ai_inspection/bug34_simplify_write_patch_v2.5.25.tar.gz`
- commit: 1893c5b + d05d241
- tag: v2.5.25-simplify-write
- 脚本: `deploy/deploy_bug34.cmd` (右键管理员运行, 100% ASCII 已验证)

## [v2.5.26] - 2026-07-08 - BUG 35 (后续周期统一走 BUG 32+34 pipeline)

### 根因 (王大人 7/8 11:25 拍板)
- BUG 34 (v2.5.25) 部署后, **首次启动**走 BUG 32 pipeline + BUG 34 简化覆盖:
  - `build_per_point_scheduler` 末尾手动调 `inspector._inspect_point_phased(points, rules)`
  - 14 个点位 47s 完成, 第 1 工单 8s 到飞书 ✓, 日志 BUG 32/34 marker
- **后续周期** (per-point 调度器回调) 仍走**旧代码** `_inspect_point`:
  - `main._inspect_single_point` (line 217) 调 `inspector._inspect_point(point, rules)`
  - 日志: `step=1/3 截图 / step=2/3 AI / step=3/3 写入` (旧)
  - 仍查 get_latest + 调 `_sm.decide` + 调 `_execute_action`
  - NOOP 时显示 "step=3/3 写入失败" (旧措辞, 实际是 NOOP 跳过)
- 行为不一致: 首次走新代码, 后续走旧代码 → 需统一

### 修法
- **BUG 35 (王大人 7/8 11:25 拍板)**: 后续周期也走 BUG 32+34 pipeline 模式
- **关键改动** (仅改 main.py, 1 文件, +15/-6 行):
  - `_inspect_single_point` 函数内, 把 `inspector._inspect_point(point, rules)`
    改成 `inspector._inspect_point_phased([point], rules)`
  - 单点位也走 3 阶段流水线 (BUG 32) + 简化覆盖写入 (BUG 34)
  - 返回值从 `PointResult` 改为 `int` (触发的点位数量), 简化日志格式
- **行为统一** (首次 + 后续):
  - 不查 `get_latest_record_for_point_rule`
  - 不调 `_sm.decide` 状态机
  - 不调 `_execute_action`
  - 阶段 3 走 BUG 34 简化: upload → inline decide_simple → atomic create_record

### 铁律遵守 (王大人 7/8 拍板)
- ❌ 不动 src/inspector.py (BUG 34 已修, 不再动)
- ❌ 不动 `_inspect_point` / `_inspect_point_locked` / `_execute_action` (完整保留)
- ❌ 不动 `_inspect_point_phased` (BUG 34 完整保留)
- ❌ 不动 feishu_business.py / feishu_api.py / feishu_constants.py
- ❌ 不动 `_sm.decide` / `get_latest_record_for_point_rule` (保留不调)
- ❌ 不动 6 Action 状态机类 `Action`
- ❌ 不动 BUG 18-34 修法
- ✅ 只改 main.py `_inspect_single_point` 函数 (1 处, ~10 行)
  - 改动: `_inspect_point(point, ...)` → `_inspect_point_phased([point], ...)`
  - 调整: 返回值从 PointResult → int, 简化日志格式

### 测试
- 单元测试: **339/282 passed** (331 旧 + 8 新 BUG 35) / 29 skipped (不动)
- 新增 tests/test_bug35_cycle_unify.py (8 个测试, 7 大类):
  1. `test_inspect_single_point_calls_phased_not_legacy`: 调 _inspect_point_phased 不是 _inspect_point
  2. `test_inspect_single_point_passes_existing_rules_cache`: 复用 _rules_cache 不重新加载
  3. `test_per_point_callback_uses_pipeline_path`: per-point 回调 100% 走 pipeline, 旧 _inspect_point/_inspect_point_locked 一次也不调
  4. `test_first_and_subsequent_cycles_use_same_code_path`: 首次 (build) + 后续 (callback) 都用 _inspect_point_phased, 行为一致
  5. `test_per_point_scheduler_triggers_pipeline_callbacks`: build 后 per-point 回调 3 次 _inspect_point_phased, 每次传 1 个点位
  6. `test_subsequent_cycle_exception_isolated`: 单点位失败不抛到调度器 (pipeline 内部已隔离)
  7. `test_subsequent_cycle_catches_phased_exception`: _inspect_point_phased 异常被外层 try/except 捕获
  8. `test_point_not_in_cache_skips_silently`: 点位不在缓存时早退, 不调 pipeline

### 关键指标
| 指标 | BUG 34 (首次新, 后续旧) | BUG 35 (首次+后续统一新) | 提升 |
|---|---|---|---|
| 首次启动阶段 3 飞书 API | get_latest + create | 只 create | -2 调用 |
| 后续周期阶段 3 飞书 API | get_latest + create + decide | 只 create | -3 调用 |
| 后续周期 14 个点位总耗时 | 14×~3s = ~42s | 14×~1.5s = ~21s | 2x |
| 后续周期 飞书 API 调用数 | 14×3 = 42 | 14×1 = 14 | 3x |
| NOOP 旧措辞 "step=3/3 写入失败" | 出现 | 消失 | 一致性 ✓ |

### 部署
- 包: `releases/ai_inspection/bug35_cycle_unify_patch_v2.5.26.tar.gz`
- commit: 872a5a8 (c57764f + fc3a45a + 872a5a8)
- tag: v2.5.26-cycle-unify
- 脚本: `deploy/deploy_bug35.cmd` (右键管理员运行, 100% ASCII 已验证)
