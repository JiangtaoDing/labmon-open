# 影响清单：改一处要对照的维度

第 3、4 档的改动（新功能、改行为的修复等，分档见 [AGENTS.md「怎么开发」](../AGENTS.md#怎么开发)）在动手前写设计说明，按下面 17 个维度写影响：
第 4 档逐个写；第 3 档只展开涉及的维度，其余一行写“无关：维度号 + 理由”。第 2 档不写设计说明，只写“根因 + 改法”评论，影响清单在 PR 正文里勾。
若改动涉及改掉一个全局前提（如将“一条清单 = 一条串行车道”改为并行窗口、将单卡扩展到多卡、将单机扩展到跨机等），必须用 `/usr/bin/grep` 检索并列出该前提的全部消费方，逐处标明“已支持 / 需改 / 无关 + 理由”，避免局部打补丁。
设计说明写在 Issue 评论里；里面的问题分自己定、按推荐先做、必须等三类，只有“必须等”的等维护者定了再写那部分代码
（[AGENTS.md「事先同意的事与要等维护者的事」](../AGENTS.md#事先同意的事与要等维护者的事)）。审查按同一张清单核对（[AGENTS.md「审查要点」](../AGENTS.md#审查要点)）。
模板在[文末](#设计说明模板)。

### 先参考现有成熟项目设计

维护者 2026-12-07 定（#796）。凡第 3–4 档新功能、核心机制/架构演进、调度/推演算法、异构算力/存储、权限协作或重要前端交互设计，动手前须先调研现有成熟开源项目、业界实践及本仓库同类功能，并在设计说明「参考的现有做法」中写清**查了哪些、借鉴什么、不照搬什么及理由**：

- **调度、推演与匹配算法**：Linux CFS/EEVDF（按虚拟运行时增量维护）、Slurm backfill（预约与每轮考察上限）、离散事件模拟事件堆等。
- **异构算力、Agent 与生命周期**：Kubernetes / Nomad / Ray / systemd 的节点状态机、出站心跳与能力声明等。
- **存储、同步与传输**：rsync / rclone / 对象存储元数据查询与增量扫描策略等。
- **权限、多用户与隔离**：RBAC、最小权限原则、多租户视图投影与缓存隔离实践等。
- **运维工作台与重要前端交互**：Grafana / Linear / GitHub 等成熟控制台的列表、抽屉、浮窗、筛选与高密度状态呈现模式。
- **取舍与边界**：既不闭门造车，也不盲目照搬重型框架或引入外部运行时依赖；严格守住 [AGENTS.md「范围门槛与效率优先」](../AGENTS.md#沟通与主动推进)，不把实验会话 skill 职责做成平台服务。

每个维度列：要问的问题（用 labmon 自己的概念与函数名）、相关代码、历史上漏过的例子。函数名后面不写文件的是 `labmon/worker/` 里的（由 `labmon/worker/__init__.py` 统一导出，入口脚本 `labmon/labmon_worker.py`），
其余写 `模块.函数`；概念的唯一实现以 [唯一实现表](concepts.md) 为准。

## 1. 多主机

几台主机的 worker 共用共享盘上同一个 `worker_home`，各写 `hosts/<主机>/` 下自己的 `status.json`、`usage.jsonl`，互相读。

- 别的主机要不要知道这件事？要的话写进 `write_status` 的哪个字段，`peers` 读不读得到（`share.run`、`plan` → `peer_ends`、`todo` → `peer_todo`）。
- 那台 worker 不在时怎么算：状态过了 `STATUS_STALE_S` 还算不算；续租、重启的一天内（`DEP_STALE_S`）照样算吗；`worker stop` 过（`stopped`，含借用归还）的呢。
- 过期一律看状态里那台自己写的 `t`，不看文件修改时间（时钟偏差见[第 7 维](#7-主机与项目的进出)）。
- 用量记录：各主机的 `usage.jsonl` 由 `load_hist` / `reload_hist` 一起读，新加的字段各台口径一致吗；公平份额（`share`）是不是跨主机算。
- 看板这一侧：`overview.collect` 读各主机状态、`config.STALE_S` 与 worker 同一口径；共享盘扫描只由拿着租约的那台做（`Disk`）。
- 测试：用多主机夹具 `tests/fixtures.Hosts`（共享 HOME 的几台 worker、别的主机的假状态、推进时钟）写一条用例。

相关代码：`peers`、`write_status`、`dep_state`、`load_hist`、`share`、`own_runs`；`overview.collect`、`overview.fetch`。

漏过的：
- 占位任务与 `after=` 依赖最初只看本机队列：别的主机上的被等任务排在时长不明的任务后面、所在清单暂停、那台续租重启时都看不见，
  成环没人报，被挡住的独占任务还占着留卡（023774e 才补上：各台把还会跑的写进 `todo`，别的主机按它认）。
- 别的主机算不算过期曾看 `status.json` 的修改时间，共享盘时钟慢 3.5 分钟，各台互相当对方不在，跨主机的公平份额一直没算上（11-07）。
- “此刻哪里都看不到”不等于不存在：别的主机的状态按 `PEER_EVERY` 缓存，被等的那台也要下一轮 tick 才认出自己清单里的新行。
  两边清单同时加行时，跨主机的 `after=` 曾被马上报成找不到，几十秒后自己恢复，实验会话却已据此挪了行（#56；改成持续满 `DEP_MISS_S` 才报）。

## 2. 同机多项目

- 按项目 id（`cfg["id"]`，即 `worker add --project`）认，不按目录猜；新加的东西是按项目、按清单还是按主机生效。
- 公平份额（`share`、`card_share`，权重 `policy` 来自 `[sched]`）、`focus` 与放行顺序 `admit` 受不受影响；一个项目的状态会不会挡住别的项目。
- 同 tag 的上限整台主机共用、各项目合并计数（`tag_full`）；两条队列不能共用状态目录（`qslug`）。
- 项目暂时没实验（`empty`、`no_work_since`）时这件事还报不报。

相关代码：`admit`、`share`、`policy`、`tag_full`、`qslug`；`config.load`、`api.unknown_project`、`collect.build`。

漏过的：
- 屏障曾排到所有不是 focus 的请求前面，整台主机都停下等它；放不下的请求也成屏障，一等满 30 分钟就一直挡着别的项目（11-06 → 11-07 改成只拦会耽误它的）。
- 项目暂停时它的独占任务留着的卡，别的项目也用不上（023774e）。

## 3. 多卡

- 一台几张卡：这件事按卡算还是按整机算；放在哪张卡上（`place` 里的 `card_free`、`card_need`），几张都放得下时先挑哪张。
- 一个任务几张卡（`gpus=N`）：显存估计与历史（`estimate`、`need_mb`）是每张卡的还是合计；份额按占几张卡算（`card_share`、用量行的 `cards`）。
- 保活看整机：一台只要一张卡开着保活就算保活（平台按整机判空闲）。要卡时停、空闲时开（`keepalive`、`ka`）；只用了部分卡时要不要保活、
  组内服务器上一张卡有保活其余空着算什么（`fleet.classify`、`fleet.guard_state`）。

相关代码：`place`、`card_free`、`card_need`、`need_mb`、`card_share`、`keepalive`、`ka`；`fleet.classify`、`fleet.guard_state`。

漏过的：
- 借来的主机上独占卡只看卡上有没有进程，不扣给对方的预留；多卡时也不先挑没给对方留的卡（f1dfff6）。
- 设计时以为每张卡都要开保活，维护者纠正：一张卡开着整机就算保活（11-06）。

## 4. 借来的主机

- 在借来的主机上（`guest` 指令）还成立吗：给对方留的量（`borrow.reserve_for`、`keep_left`、`guest_block`）、对方回来用时（`squeezed_by`、`oom_check`）。
- 预留（组内探针的历史样本算）与对方此刻的用量（worker 量）是不是同一口径：哪些进程算对方的、哪些扣掉（保活按整棵进程树，`ka.sh` 管的与对方另起的都扣），内存与 CPU 各怎么量。
- 只动自己的：只停自己的 worker、占位任务与 `ka.sh` 保活；看门狗只在保活真被拉起时暂停确定的（`watchdogs`、`freeze`），还时恢复（`thaw`）。
- 归还（`borrow.finish`）后留不留下东西：`/tmp/labmon` 以外不删，临时指令清掉；约定时间（`borrow.cutoff`）前跑不完的不放。
- 借来的主机不扫共享盘（`workerctl.run_out` 不给 `--shared`）。

相关代码：`guest`、`guest_scan`、`keep_left`、`squeezed_by`、`oom_check`、`watchdogs`、`ka`；`borrow.py`、`fleetops.run_borrow`。

漏过的：
- 对方的实验队列（循环跑实验、跑完拉保活）会被判成确定的看门狗、借来第一轮就暂停，对方后面的实验会跟着停（ccae559 盘点时发现，改成保活真被拉起才暂停）；29-15159 借来时把上次归还时 labmon 开的保活记成了对方的，
  还时会留下不让路的保活（ccae559）。
- 暂停看门狗时它可能正持着对方的锁（BOB 的 watchdog 拉起保活时持着对方 `run`/`start` 共用的锁约 8 秒），锁会一直占到还卡、对方自己的实验起不来（#38 改成暂停前看 `/proc/locks`）。
- 对方另起、`ka.sh` 停不了的保活：探针算预留时按字样扣掉，worker 判超出时却算成对方的，多卡借来主机上内存或 CPU 会超出预留、整台不放（#37）。

## 5. 临时指令与截止

- 被 `pause`、`drain`、`deadline`、`guest` 的“只给谁用”挡住的请求（`override_hit` 给的 `held`）：不进 `admit`、不排位、不算等待、不为它停保活，新东西也这样吗。
- 截止：真放行由 `override_hit` 挡、推演由 `cutoff` 挡，两边一致吗；截止前跑不跑得完用 `fits_before` 与 `req_dur`。
- 预备续租要 drain（`renew.reserve`），自用主机每周一次：drain 期间这件事怎样。
- `pause --now` 按登记的停法停（`send_stop`），被停的重新排队、不记失败。

相关代码：`load_overrides`（接上项目级的 `sched_ovr`）、`override_hit`、`cutoff`、`fits_before`、`gpu_state`；`config.set_sched_ovr`（项目级的暂停、优先）、`workerctl.override_each`（只给某几台的）、`renew.reserve`、`borrow.cutoff`。

漏过的：
- 暂停一个项目、预备续租时卡空着保活也不开（11-06）；等待时间算进了被 pause 挡住的那段，一 resume 队首立刻成屏障（11-07）。
- 截止挡住了占位任务，推演里却不挡（023774e）。

## 6. 生命周期

- worker 重启（`--replace`、`labmon worker start`）：新状态只在内存里吗，接管（`adopt`）后还在不在。
- 续租、平台重启就是容器重启：`/tmp` 清空（本地依赖 `needs=`、`scan_local`），PID 全变，容器里的自启无效，由看板拉起（`worker = "auto"`、`renew.after`）；换了容器 `health.container_step`。
- 掉线（`health.link_step`）、状态过期（`STATUS_STALE_S`、看板 `config.STALE_S`）、`worker stop`（`stopped`）时这件事怎么显示、怎么算。
- 看板与服务器上的 worker 版本可以不同：worker 只在 `labmon worker start` 时更新（部署的是 main 上已提交的版本，`workerctl.committed`）。

相关代码：`adopt`、`settle`、`finish`、`scan_local`；`health.py`、`renew.py`、`serve._Collector`、`workerctl.run_out`。

漏过的：
- 被等任务所在主机的 worker 续租重启时，别的主机以前没跑过的误报“找不到”，跑成功过、删了 `.done` 重跑的直接放行用旧结果（023774e 加 `DEP_STALE_S`）。

## 7. 主机与项目的进出

- 主机归还（`labmon host return`，主机清单的 `returned`；借来的由 `borrow.finish` 还）：不再连接、不报它的告警；页面上它最后的状态、
  登记在上面的队列、临时指令、给 wait 的消息怎么收尾；没跑完的怎么报。
- 项目结束或暂时没实验（队列的 `empty`、快照的 `no_work_since`）：还报不报主机的事、还占不占份额与卡、登记要不要注销。
- 本机离开内网（`lan.check`、`lan.gather`；测试用 `LABMON_LAN=off`）：连不上的是本机，不记连不上、不判掉线（`health.link_step` 的 `ok=None`），
  按旧数据算的空闲、日志多久没更新这类不报；回到内网后重新计。
- 时钟偏差：本机、各容器、共享盘服务器三处时钟不同（共享盘慢 3 分多钟）。比时刻只拿同一台写的比：worker 状态里自己写的 `t`，
  看板写给 worker 的时刻按 `overview._CLOCK` 换算，探针看共享盘文件按 `probe._fs_skew` 校正；不拿文件修改时间与本机时钟比。

相关代码：`config.active_hosts`、`borrow.finish`、`collect.build`（`no_work_since`）、`lan.py`、`health.link_step`、`overview._CLOCK`、`probe._fs_skew`。

漏过的：
- 主机归还后面板里没有清理（544691b 加 `returned`）；同一提交才发现共享盘时钟慢约 3 分钟，完成标记与日志时间要校正。
- 项目跑完后两条空队列还登记着，`worker status` 与工作台看不出是空的，别的项目会话以为它在抢卡、故意少分了卡（350da12 加“空着”“暂时没实验”）。
- 别的主机算不算过期看共享盘上的修改时间，各台互相当对方不在（d599f71，见第 1 维）。

## 8. 任务种类

- 占位任务（`is_hold`，名字按词含 hold / pause）：不要卡、不独占、不进时长与等待统计、不算份额（`own_runs` 不记）。
- 独占（`exclusive=gpu|host`）：留卡 `excl_hold`、腾空时刻 `hold_until`、外来进程 `intruders`、运行中作废 `void_check`；被挡住时放掉留卡。
- 单元申请（`slot`，`/tmp/labmon/slots`，`slot_reqs`）：没有清单、没有 `.done`，原因写 `.why`。
- `gpus=0` 的任务、同机并行车道（`fit`、`card_need`）、tag、`needs=` 本地依赖。

相关代码：`is_hold`、`job_spec`、`as_job`、`excl_hold`、`hold_until`、`intruders`、`void_check`、`slot_reqs`、`fit`。

漏过的：
- 清单并行数（#147 / PR #159）：将“一条清单 = 一条串行车道”的前提改为并行窗口时，未先检索全部消费方。看板 `collect._queued_times` 在各轮审查中按单点打补丁，反复重算排程引发平行实现问题；worker 真放行门槛、推演、依赖图、算力池队首、本地依赖拷贝等消费方仍按串行假设处理，导致连续 6 轮审查指出 14 条同类意见。改掉全局前提时，必须在设计阶段先列全所有消费方。
- 占位任务漏写 `gpus=0` 时占着一张卡几小时，保活被停（`test_hold_never_takes_a_card` 守着）。
- 占位任务起初按手写的 `est_min=900` 估放行时刻，被等的任务预测变了也不跟；同日改成按依赖的预计结束，后来 `after=` 成了真依赖（11-07）。
- 被临时指令、依赖挡住的独占任务仍占着留卡（023774e）。

## 9. 真放行与推演

- 新规则只写在 `place(x, S, t, pre)` / `admit` 里一次，推演（`simulate`、`forecast`）走同一份吗；快照真放行用 `snapshot`、推演用 `sim_snapshot`，口径差在哪。
- 推演看得到同样的输入吗：依赖（`dep_end`）、临时指令与截止（`cutoff`）、借来主机的预留、运行中任务的预计结束（`run_end`、看板写来的 `eta.json`）。
- 页面上排队任务的预计时间只取推演的 `plan`，不另算。
- 只在此刻才有的信号（共享盘慢时的让路、读写拥塞嫌疑、对方超出预留）不是准入规则、推演不模拟；它们要是改了放不放，就得写进 `place`，再想推演怎么近似。

相关代码：`place`、`admit`、`shadow`、`fits_before`、`snapshot`、`sim_snapshot`、`simulate`、`forecast`、`run_end`、`dep_end`。

漏过的：
- 截止在真放行里挡占位任务、推演里不挡（023774e）。
- 运行中占位任务的预计结束曾取看板写来的 `eta.json`，那其实是推演自己的回声，被等的任务预测变了它也不跟（11-07）。
- 推演把借来的主机上对方此刻超出预留（`guest_block`，真放行挡、推演本不模拟）挡住的队列整条丢掉，别的主机的 offers 把整条当“原处跑不了”、连队首也建议挪走，队首随即在原处放行（#25 改成推演只排除持久的挡法，`override_hit` 的 `lasting`）。
- 推演把对方超出预留的卡（快照的 `owner`）整个清空，连借来的主机上对方另起、`ka.sh` 停不了的保活所在的卡也一起照排：那张卡真放行一直不放，推演的预计开始偏早，屏障的回填时刻、offers 跟着错（#45 改成 `sim_snapshot` 只去掉此刻才有的，有停不了的保活的卡照挡）。

## 10. 借用现有数据

- 先查 [唯一实现表](concepts.md)：要的数已经有人算了吗（状态字段、快照、用量记录、`renew.eta_of`、`estimate`、`duration`）。
- 不够用就扩展那一处（加参数、拆出共用部分），不复制一份改改；新做法取代旧做法时同一次提交删掉旧的。
- 新增一个会被多处用到的概念，补进那张表。

漏过的：自用主机续租与组内服务器续租各写了一套；掉线判定两份、规则不同；JSONL 读写八份；租期文字十来种写法（都已合并，见 AGENTS.md）。

## 11. 数据契约

- worker 状态（`write_status`，`tests/test_contract.py` 守着）、项目快照（`collect.SCHEMA`，[schema.md](schema.md)）、用量行（`usage.jsonl`）、
  事件（`records.EVENT_KINDS`）、看板写给 worker 的 `eta.json` / `sched.json` / `returned.json`（`overview.fetch` 的 `put`）、用户级主机清单（`config._set_keys`）：
  加了什么字段、谁写谁读。
- 旧 worker 写的状态没有新字段时看板怎样；共享盘上的旧数据：能一次迁完就迁、删兼容代码，迁不了的留兼容并写明何时可删（AGENTS.md 硬约束第 3 条）。
- `labmon/labmon_worker.py`、`labmon/worker/*.py`（含看板直接复用的共用纯模块 `labmon/worker/pure.py`）与 `probe.py` 在服务器上用 Python 3.8 跑、不 import 本包其余模块（CI 有一项专门查）。

相关代码：`write_status`、`usage`；`collect.build`、`overview.collect`、`probe.worker_view`、`records.py`、`state.py`。

漏过的：
- worker 写的时刻从文字改成 epoch 秒 `t0` / `t1`、用量行加 `cards` 与 `est_min`、`worker add` 必写 `--project`：当天把共享盘上的旧行一次迁完（11-07）。
- 借用样本 11-06 前缺 `ma`，只能留回退到 11-13（borrow.py）。
- 借用样本 #29 修复前的 `ma` 按保活进程树的 RSS 扣（扣多了），换算不成 PSS，只能取不扣保活的总 anon 留到 11-17（borrow.py `_ram_sample`）。

## 12. 呈现与告警

- 用户在哪看到：工作台（`overview.html` 与 `overview_js/`）、项目页（`page.html`）、两页共用的放 `common.js`；同一种文字只有一个函数生成。
- 要不要告警（有稳定的 key，[workbench.md「告警」](workbench.md#告警)）、要不要记事件（记录页）；`labmon worker status` 等命令行的文字。
- 新告警要定受众（维护者 11-10 定，#142）：给用户（只有用户能做、或要人看的事）、只给实验会话（会话自己能处理）还是两边都要（`collect.alert` 的 `to`；工作台 `alertsOf` 同样）。
  只给会话的不进页面上显眼的地方（告警数、红框、红点、系统通知）；两边都要的给用户那份写人话，给会话那份写照着做的操作。
- 告警会唤醒谁：`labmon wait` 收告警与全局快照的 `wake`（`waits.wait_check`），只叫醒相关项目的会话吗（按主机、按项目定向）。
- 会不会误报：任务之间的空档（上一个跑完、下一个还没占卡、worker 还没拉起保活）、worker 刚重启、本机刚回到内网时会不会报；要连续多久才报。
- 会不会重复：同一件事几个项目各报一遍、工作台总览列好几遍、条件来回跳时反复报。
- 页面测试：`tests/pages/snapshots.py` 补字段与分支，`tests/pages/checks/` 对应页面模块补断言（入口 `tests/pages/check.js`）。

相关代码：`collect.build`（告警）、`overview.py`、`records.log_events`、`waits.wait_check`、`common.js`。

漏过的：
- 依赖等的任务失败了，占位任务一直等、没有告警（11-07 加 `dep:`）；成环没人报（023774e）。
- 空闲关机告警在任务之间的空档误报，一天报好几次、两分钟后自己消失，两个项目的会话都被唤醒（55203a3 改成有任务在跑不算空闲、连续空闲 5 分钟才报）。
- 同机几个项目都报同一台主机的磁盘余量，总览里同一件事列好几遍（1f8d7f1 合成一条）。

## 13. 实验会话侧

- [SKILL](../skills/lab-experiments/SKILL.md) 里实验会话要不要改做法（只写它要做的事，细节链接到 docs）；旧说法删掉。
- `labmon wait` 的消息：新事件有没有给 wait 的 key，醒来后会话知道该做什么吗；几件事接连发生时会不会漏掉后面的。
- 实验会话会怎么读这件事：`worker status`、项目页的文字会不会让它误判（以为别人在抢卡、以为任务卡死）；
  被挡住时它会不会想绕开（改任务名、换 tag、改清单），报问题用 `labmon report`，由总控评估，值得跟进的开成 `from-experiment` Issue（[SKILL「主动提报 labmon 问题与改进建议」](../skills/lab-experiments/SKILL.md#主动提报-labmon-问题与改进建议)）。

相关代码：`waits.wait_check`、`collect.build`（告警）、`worker/cli.py` 的 `status` 命令文字；`skills/lab-experiments/SKILL.md`。

漏过的：
- 借卡的要还、已还、对方在用以前叫醒所有项目的会话（1f0eb51 改成只报给在那台主机上有车道的项目）。
- 连续几条事件丢给实验会话，醒来只处理第一条、后面的漏掉（de73136：SKILL 写明醒来先重挂 wait 再逐条处理）。
- 一次 OOM 后同类任务估成 49 GiB、永远排不上，实验会话换名字、tag 绕开，没人报（[scheduler.md](scheduler.md) 11-07）。
- 实验会话把借来主机上看门狗的归属判断错了，这个错误前提写进了 SKILL（f460888 更正）。

## 14. 硬约束

逐条对照 [AGENTS.md「只守真会出事的规则」](../AGENTS.md#只守真会出事的规则)：

- 平台只做像人的操作、验证码由用户输入、验证时不点真平台的最后一步。
- 主/备服务租约（只有主动东西）：两个看板服务同时跑时，采集、写 worker 输入、平台操作、借用、配置写回、发通知等一切主动动作必须先过 `lease.need` 或 `lease.primary`（备用节点写请求经 `serve.Handler._standby` 返回 409 `standby`）；新增主动动作或后台循环必核租约门。
- ssh 不新建连接：一律 `lan.ssh_run`；这件事会不会让每轮多一次连接。
- 热路径性能（每轮/每次请求的计算量、缓存、唤醒与远端探测）：见[第 17 维](#17-性能)。
- 服务器上不冗余扫盘：能用元数据就不遍历；临时文件放 `/tmp`，共享盘只写结果与日志。
- 不直接 kill 保活；组内别人的服务器只读（例外只有保活守护、借用、扫本地盘、临期强制续租与异常停机自动拉起，范围见 AGENTS.md）。
- 测试不弹授权框、不发通知，不碰真平台、不连服务器。

相关代码：`lease.need`、`lease.primary`、`serve.Handler._standby`、`lan.ssh_run`。

漏过的：
- 看门狗认定会把对方的实验队列判成确定的、暂停后对方后面的实验跟着停（ccae559，见第 4 维）。

### 页面二级操作

小菜单、短确认和短表单使用 AGENTS.md 约定的按钮旁浮窗；多行列表、多项选择用抽屉（#14 把批量续租从浮窗挪进抽屉：6 列表塞进 340px 浮窗被截、横向滚）。确认里的风险按“结论 → 要勾的 → 折叠细节”分层，长路径能断行。核对桌面定位、窄屏贴底、软键盘、Esc 和焦点返回。提交中切换操作或导航时，旧请求的回执不得关闭新弹窗或暴露一次性原文。

## 15. 多用户、权限与隔离

看板面向多成员共用，凡涉及数据投影、接口鉴权、缓存、通知或主机/项目归属的改动，必须逐项核对以下边界：

- **4 种身份边界**：
  - 管理员（`admin`）：可见全部公共主机、算力池、组内服务器与系统运维信息，具备平台操作（公网需另核 `public_ops`）与部署权限；但在日常工作台与个人私有主机上同样受隔离约束，不能无视机主所有权。
  - 普通池成员：仅可见本人项目、本人授权主机与所属算力池的聚合概况；看不到平台操作、保活、借用、账号管理、其他人的任务/路径/日志明细。
  - 个人机机主（`config.host_owner`）：独占本人个人独立机（`personal` / `owner_shared`）的管理权（配置编辑、共享授权与撤回、worker 启停/限流、清理等）及机主非抢占优先调度（`owner_projects`）。
  - 被共享访客（`users.is_non_owner_personal`）：即使该访客是管理员，在他人共享出来的个人主机上也只有使用权、没有管理权（管理接口统一 403），且仅限操作本人名下项目（`users.can_host_project`），目录围栏不豁免管理员且不受机主 `allow_outside_root` 豁免。
- **3 类视图边界**：
  - 公共与算力池资源占用视图：管理员在可见的公共主机、算力池主机与本人主机上保留各人各项目的真实在跑/排队/等待/推演/占用明细（不脱敏成匿名占位）；普通池成员在同一主机上必须经 `users._clean_host` / `users.clean_occ` 裁剪他人项目名、任务名、命令、路径与日志，仅留匿名占位与聚合负载 `other_load`。
  - 他人个人机脱敏/隐藏：`config.is_other_private_host` 对未授权的他人个人私有主机与 `member_auto` 主机，管理员与普通用户一视同仁全部隐藏；已共享个人机对非机主脱敏 `users` 列表与 `ssh_key_fp` 等敏感配置。
  - 日常工作台防打扰区：管理员日常工作台项目集合统一走 `users.admin_projects`（仅本人名下与历史无主项目），他人私人项目、他人个人机告警/租期提醒、他人临时主机事件不进管理员工作台与全局 `notices` / `wake`；项目缺文件等告警按 `per_user` 定向推给项目主人。
- **跨主机聚合字段与权限校验**：
  - 共享 `worker_home` 的跨主机汇总字段 `status.share`、`sched`（`overview.sched_view`）必须裁剪仅在隐藏私有机或他人个人机上运行的纯私有项目（`exclude_projs`、`_host_projects` 禁止读跨主机 `status.share`），防止私有项目名通过共享盘统计外泄到公共主机视图。
  - 共享盘按人投影 `disk.person_storage`（`VIEW_DISK`）将账号名/人员名匹配到共享盘一级目录时必须防撞名拦截（核对大小写与多账号绑定冲突），不得把他人目录错算成当前用户的存储用量。
  - 项目级可用算力范围 `projects.compute_scope` / `projects.check_compute_target` 必须贯穿主机列表、队列新增/登记/搬移、共享清单认领来源（`pool.claim_sources`）与项目快照收口（`collect.lanes_cfg`），禁止越权落到未授权或范围外主机。
- **`serve.ROUTES` 鉴权与公网边界**：
  - 所有新路由必须先登记进 `serve.ROUTES`，按需声明 `admin`、`ops`、`lan`、`own`（对象归属统一走 `serve.Handler._own` / `guard`，锁内复核只调 `guard`）；平台操作与借还必须 `admin=True, ops=True`（公网经 `users.can_ops` 检查账号 `public_ops` 与 `admin` 令牌作用域）；部署、worker 推送与池管理保持 `admin=True, lan=True`，严禁加“源地址 127.0.0.1 即放行”的捷径。
- **防串缓存与防快照污染硬要求**：
  - 凡按身份裁剪的 HTTP/视图缓存（`_OVERVIEW_CACHE`、`_HTML_CACHE`、`_RECORDS_CACHE`、`_EVENTS_RESP_CACHE`、`_HOST_SERIES_CACHE`、`_OVERVIEW_OCC_CACHE`、`_DISK_DETAIL_CACHE`）缓存键必须包含 `(who.name, who.role)`（经 `_overview_cache_parts` / `_vis_cache_parts` 生成）。
  - 视图裁剪函数（`users.view`、`_clean_host`、`clean_occ` 等）严禁原地修改共享 `snap` 及其嵌套字典/列表，必须返回拷贝后的新对象。
  - 凡改动多用户视图或响应缓存，**必须编写同进程“先管理员后普通用户”与“先普通用户后管理员”双序集成断言**，验证无串缓存、无字段泄露且不反向污染管理员视图。

相关代码：`users.access`、`users.admin_projects`、`users.view`、`users._clean_host`、`users.clean_occ`、`users.visible`、`users.can_ops`、`users.can_manage_host`、`users.is_non_owner_personal`、`users.can_host_project`、`config.is_other_private_host`、`config.host_kind`、`disk.person_storage`、`projects.compute_scope`、`serve.ROUTES`、`serve._overview_cache_parts`、`serve._vis_cache_parts`。

漏过的：
- 管理员视图一度被整体收紧为“仅看本人项目”，连公共主机与算力池上的其他成员任务也被脱敏成匿名占位，导致运维排查算力池拥堵时看不到是谁占着卡；放开公共/算力池明细后又发现共享 `worker_home` 的跨主机 `status.share` 把他人私有机项目带进了公共机视图，需在 `users._clean_host` 里按 `exclude_projs` 裁剪（#550）。
- 个人独立主机在早期按“管理员全权管理”处理，导致被共享给管理员的个人机可被非机主管理员改配置、绕过目录围栏甚至操作机主项目（#481 改成管理权与使用权解耦、目录围栏不豁免管理员）。
- 视图裁剪若直接在共享 `snap` 上原地 `pop`/覆盖字段，或响应缓存键遗漏 `(who.name, who.role)`，同进程内普通用户先请求会把管理员的明细擦掉，管理员先请求又会把完整明细串给普通用户。
- 共享盘按人投影仅按人员名匹配目录时，未绑定人员名或存在大小写/账号名差异的纯算力池成员看不到自己的目录，而宽松前缀匹配又可能撞上其他成员同名目录（#549 补齐账号名精确匹配与防撞名拦截）。

## 16. 共有算力池与多主机形态

labmon 已从单一“同共享盘常驻自用机”演进为“共有算力池 + 多种异构主机形态”并存；改动调度、队列、存储、探针或页面时，必须核对各类池与主机形态的适用与排除边界：

- **共有算力池（`pool`）**：
  - 独占池与开放池入口约束：池配置经 `config.pools` 热读取、单机单池互斥强校验（`config.host_pool` / `pool.exclusive_pool`）；独占池与同池拆分的目标入口统一指向逻辑池 ID `pool:<id>`（`worker.pure.pool_host_id`），禁止绕过池直接把清单登记到独占池单台主机或跨池误搬。
  - 池只用共享队列（#671 PR4a）：`pool.tick` 不落机、不搬，只记失联（冻结认领行）与出池卡统计；去处由各台开跑时的真放行定（#671 PR4b 起多主机挪法整个删了，同盘多台一起跑用域 `domain` 的共享清单）。新加跨主机逻辑别再让看板替各台估“立刻可放行”再搬清单：估不准就来回搬（#592 一条清单 1.5 小时搬了 6 台）。
  - `member_weights` 人员权重与冷启动公平份额：成员权重经 `pool.pool_shares` 与 `fleet.pool_person_weights` 写入 `sched.json`，由 `fair_key` + `person_use` 跨机按人算公平份额；冷启动或低用量成员按权重优先获得认领与放行机会，多用户跨机仲裁需累加虚拟用量（`charge`）防所有待跑任务集中压向同一台机。
  - 纯算力池无个人主机用户的 GUI/CLI 闭环：当普通用户名下没有任何个人 `[[hosts]]`、仅作为共有算力池成员使用时，工作台导航（含共享盘入口）、按人共享盘投影（`disk.person_storage` / `labmon disk --me`）、`user_root_prefix` 目录围栏（含 `{user}`/`{user_lower}`/`{person}`/`{disk_dir}` 占位符）及 `labmon host list` / `worker` / `queue` 命令必须全部闭环，不因“无个人主机”隐藏入口或报错。
- **多主机形态适用与排除边界**：
  - **独立主机（`standalone`）**：统一经 `config.host_kind` 区分 `public` / `personal` / `owner_shared`（配置态与 `overview._host_entry()` 快照态 100% 等价）。没有共享盘（跨机 `worker_home` 隔离、仅靠 `hist_shared.json` 转送估时历史且不串份额）；受本地工作盘准入闸门（`DISK_WARN_GB`/`DISK_STOP_GB` 含滞回）、敏感目录与 `user_root_prefix` 围栏约束；个人共享独立机支持机主非抢占优先（`owner_projects`）；兼容原生 Windows（无 POSIX `setsid`/`.ps1` 启动/跳过重解析点）与 macOS（Apple Silicon MPS 单逻辑卡互斥 `WHY["mps_busy"]`、桌面默认留核 `MACOS_RESERVE_CPUS`）。
  - **出站 HTTPS Agent 主机（`config.is_agent`）**：无入站 SSH，所有探测与控制只能经 `agent.py` 白名单 `ALLOWED_OPS` 与 `/api/agent/{sync,poll,ack,bundle}` 通道，严禁对 Agent 主机直接拼 SSH 命令；`lease.homes()` 排除 Agent 主机；支持防卡顿软上限 `mem_quota_gb` / `vram_quota_gb`。
  - **推模式临时主机（`ephemeral` / Colab）**：零 worker、无 SSH、不进入 `pool` 或共享清单认领，由客户端 `labmon_ephemeral.py` 推心跳至 `/api/ephemeral/push`（`ephemeral.py`）。仅参与运行态监控、归档拦截、远程停止请求与用量统计；实例释放后经 `cleanup` 收尾，绝不触发常驻主机掉线告警、保活或共享盘扫描逻辑。

相关代码：`pool.py`（`tick`、`pool_shares`、`exclusive_pool`、`locate`、`manage_data`）、`pool.claim_sources`、`depchain.dep_chain_wakes`、`config.pools`、`config.host_kind`、`config.is_standalone`、`config.is_agent`、`queuectl.user_root_prefix_for`、`agent.py`、`ephemeral.py`、`labmon/labmon_ephemeral.py`、`worker/osutil.py`。

漏过的：
- 算力池主机在 `offers` 阶段一度跳过本机池清单导致池内长清单无法拆队尾分流；后续补上同池清单后，未开跑池清单又一度在 `ends` 计算中被漏掉，导致整批完工时间低估并引发误分流（#516、#544 改成未开跑同池清单保留参与 `ends`、仅在抽行阶段跳过）。
- 跨机 `rebalance` 在多用户算力池中未累加本轮已规划任务的虚拟卡·时与多卡占槽，导致多条待搬清单同时指向同一台空闲机，且忽略 `cutoff` 与个人共享机机主优先位（#545 补齐虚拟用量累加、按占卡数扣槽与环路冷却）。
- 纯算力池普通用户因名下无自用 `[[hosts]]`，一度出现工作台侧边栏缺少共享盘入口、`user_root_prefix` 无法按个人目录展开以及部分 CLI 误判无可用主机的问题（#505、#507、#549 补齐全链路闭环）。
- 推模式临时主机（如 Colab）实例释放后若仍按常驻主机逻辑处理，会残留陈旧在线速率或误触发常驻掉线/共享盘逻辑（#520 弱化释放后陈旧速率并隔离临时主机分支）。

## 17. 性能

新功能的性能要尽可能优（维护者 2026-12-04 定，#600）。热路径包括：worker 每轮 tick 的准入、推演（`admit`、`simulate`、`forecast`，含共享清单积压推演），看板采集与 `pool.tick`，HTTP 高频读路径与页面轮询。下面每一问都要给出具体答案，不写“影响不大”：

- **最坏规模与复杂度**：按真实最坏规模估（例如主机数 × 共享清单数 × 每条行数 × 屏障/依赖数，写出各取多少），复杂度随哪一项怎么长；单轮/单次请求在这个规模下的耗时估算（实测或按单步耗时乘次数）。
- **余量**：这个耗时比下面的上限低多少：worker 单轮对 `STATUS_STALE_S`（`worker/pure.py` 的 `STALE_S`，超了别的主机和看板就当它不在）与 tick 间隔 `TICK`；看板一轮采集对采集周期；HTTP 响应对 `serve.COLLECT_HTTP_TIMEOUT` 与反代超时。余量不到一个数量级的要说明为什么够。
- **重复计算**：有没有在循环里嵌套整段重推（每个候选、每条清单各跑一遍 `simulate`）、每轮重复全量重算本可增量或复用上一轮结果的东西、同一份数据一轮读几遍。
- **缓存**：缓存键会不会被无关变化打穿（时间戳、mtime、无关字段进了键，导致每轮都不命中或条目越积越多）；进程内缓存有容量/内存上限并按稳定逻辑键原地覆写（如 `state.cached_json` 的 `_SNAP_CACHE_MAX`、`state.cached_rows` 的 `_ROWS_CACHE_MAX` 与 16 MiB 原始字节预算、`serve._ver_cache_put` 按逻辑键原地覆写 `(ver_sig, packed)`），不把不断变化的版本/mtime 元组直接当键让 RSS 长期爬坡。
- **唤醒与落盘**：防抖、只在真实状态跃迁时触发（如 `agent.sync_wakes` 仅在状态跃迁时唤醒采集、`collect._should_persist_hist` 写盘防抖），不让高频心跳或轮询无条件触发全量重算。
- **时间预算只作兜底**：给了时间预算或截断（超时作废、只算前 N 个）的，写明正常规模下根本碰不到它；不能拿预算代替算法优化，碰到预算时的结果要能看出“没算完”，不悄悄给错的数。
- **远端与资源上限**：每轮/每次多几次 ssh（一律 `lan.ssh_run` 长连接，多次查询打包成一条）、盘 I/O（能用元数据不遍历，见[第 14 维](#14-硬约束)）、内存上限；热路径或调度循环里不发无短路的串行远端探测（如 `pool.tick` 在全池主机均满载时必须短路跳过，不对每条待放清单串行发 SSH `fit`）；HTTP 高频读路径按需拆分重字段并复用 `ETag`/`304`，前端 `visPoll` 后台暂停轮询。
- **前端**（维护者 2026-12-04 定，#600：前端曾很慢、经多轮优化才压下来，当初设计没考虑前端性能）：
  - 首屏与每次轮询的渲染耗时，按真实规模估（几十台主机、上百条清单、数月记录）。
  - 整页重绘还是局部更新；大列表是否分页、虚拟化或折叠后才渲染（懒渲染折叠里的重组件）。
  - 每次轮询的载荷大小；是否复用 `ETag`/`304`，后台标签是否经 `visPoll` 暂停轮询；重字段（曲线、占用、明细）是否按需拆成单独接口。
  - `common.js` 共用函数有没有在一次渲染里对同一份数据重复计算（循环里反复格式化、反复遍历全表）。
  - 改页面的 PR 给出渲染耗时或载荷大小的改前、改后数字（`tests.test_pages` 的 node DOM 桩里可计时，载荷按快照 JSON 字节数）。
- **参考成熟算法**（维护者 2026-12-04 定，#600；广义全领域要求见文首[「先参考现有成熟项目设计」](#先参考现有成熟项目设计)）：调度、推演、匹配这类算法优先参考成熟实现，不全自己写，如 Linux CFS/EEVDF、Slurm backfill、离散事件模拟事件堆，并在设计说明写清借鉴与取舍。
- **上线前基准**：涉及热路径或推演的改动，上线前必须用按真实最坏规模构造的基准测过；PR 正文给出改前、改后的耗时数字（同一台机器、同一输入），达不到上面写的余量不合并。
- **性能回归用例**：涉及热路径或推演的改动，按上面写的最坏规模构造输入（可用 `tests/fixtures.Hosts` 多主机夹具），断言耗时或调用次数的上限（调用次数优先，不依赖机器快慢；耗时上限留足 CI 余量）。

相关代码：`simulate`、`forecast`、`admit`、`STATUS_STALE_S`、`TICK`；`pool.tick`、`state.cached_json`、`state.cached_rows`、`serve._ver_cache_put`、`serve.COLLECT_HTTP_TIMEOUT`、`agent.sync_wakes`、`collect._should_persist_hist`、`lan.ssh_run`。

漏过的：
- #581 共享队列上线后，真实规模（4 台主机、十几条共享清单、上百行排队、有屏障）下 worker 单轮推演要近 5 分钟（#598），超过状态过期阈值，看板把它当掉线反复替换（#599）；设计时没有估最坏规模下的单轮耗时。
- 服务端响应缓存曾直接把包含 `mtime`/版本签名的元组用作字典键，每次快照刷新都追加新条目且大 JSONL 全量常驻缓存，长时间运行后进程 RSS 持续爬坡（#530 改成稳定逻辑键原地覆写并加 16 MiB 原始字节预算）。
- 出站 Agent 每次周期心跳无条件触发全项目采集唤醒，叠加 `history.jsonl` 高频无防抖追加写，看板空闲时也持续 CPU 空转（#542 改成精确状态跃迁唤醒与写盘防抖压实）。
- 共有算力池以前整条落机时，全池满载若不对空闲算力做短路判断，每轮 `pool.tick` 会对多条待放清单串行发起 SSH `fit` 探测，拖慢采集周期并触发服务器 SSH 限流（#554；#671 PR4a 删掉整条调度后 `pool.tick` 不再连 ssh，只在部署那次的迁移里调一次）。
- 前端多轮性能返工：静态资源与快照没有 `ETag`/`304`、后台标签照样轮询（#460）；项目页首屏被 `events.json` 阻塞、记录每次全量读（#513）；隐藏 iframe 轮询风暴、折叠里的重组件首屏就渲染、冗余请求（#519）；服务端视图没瘦身、records 多遍扫描（#518、#524）；工作台快照带着 `hosts[].series`、7 天占用与磁盘明细整包下发（#528 拆成按需 `ETag` 接口）。都是设计时没估真实规模下的渲染耗时与载荷。

## 设计说明模板

贴在 Issue 评论里：

```markdown
## 设计说明

**目标**：要解决什么，现象或需求（附证据：主机、时刻、状态字段、日志行）。

**参考的现有做法**：按文首「先参考现有成熟项目设计」要求，列出查过的成熟开源项目与业界实践（按涉及领域覆盖新功能架构、异构算力/存储、调度/推演算法、权限隔离、重要前端交互等）及本仓库已有的同类功能，写清**查了哪些、借鉴什么、不照搬什么及理由**（既不闭门造车，也不盲目照搬重型依赖、守范围门槛）；未找到合适先例的写明查了哪些。

**方案**：怎么改，改哪几个函数；取代了什么旧做法（同一次提交删掉）。

**通用机制还是个案适配**：是一条以后同类情况都走的规则，还是只为眼前这个例子加的分支；个案适配写明为什么不做成通用的。

**失败与边界场景**：会出错的情况（worker 重启、对方回来用、时钟偏差、任务之间的空档、两件事同时发生……），
动手前先用测试桩与夹具试过，写试出了什么、方案因此改了什么。

**UI 类**（改页面时）：改前、改后各看到了什么，用文字写（截图自己看，不提交进分支；`gh` 传不了图片，要给图就在网页上编辑评论时拖进去）；复用了唯一实现表里哪些组件（`popConfirm`、`tlSvg`、`leaseHtml` 等），新写的为什么不能复用。

**逐维度影响**（docs/interactions.md；不涉及的写“无关”加一句理由）
1. 多主机：
2. 同机多项目：
3. 多卡：
4. 借来的主机：
5. 临时指令与截止：
6. 生命周期：
7. 主机与项目的进出：
8. 任务种类：
9. 真放行与推演：
10. 借用现有数据：
11. 数据契约：
12. 呈现与告警（会唤醒谁、会不会误报或重复）：
13. 实验会话侧：
14. 硬约束：
15. 多用户、权限与隔离：
16. 共有算力池与多主机形态：
17. 性能（最坏规模、单轮/单次耗时与余量、缓存键、参考的成熟算法、改前改后基准耗时、前端渲染耗时与载荷、性能回归用例）：

**要改的文档**：README / docs/… / SKILL.md / docs/concepts.md 唯一实现表

**要加的测试**：在旧代码上会失败的用例；多主机用例（tests/fixtures.Hosts）；页面快照与断言（改了页面时）；性能回归用例（涉及热路径或推演时，按真实最坏规模构造，断言调用次数或耗时上限）

**问题**（三类分开写；一个问题一句话，推荐项放第一位）
- 自己定：客观问题，写证据与结论。
- 按推荐先做：除“必须等”之外的主观与设计问题（措辞、缺省值、阈值、估计公式、准入策略、页面布局与细节、数据契约），写推荐项，接着实现，PR 正文再列一次。
- 必须等（只剩直接影响维护者用法的事与安全类，见 AGENTS.md「要等维护者」，2026-11-10 Issue #92）：写选项与推荐，等维护者定。
```
