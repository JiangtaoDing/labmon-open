# 快照结构（schema 2）

项目输出目录里的 `snapshot.json`（登记目录 `<状态根>/projects/<id>/out/`，#161，见本页末尾），也内联在 `index.html` 里。时刻一律是 Unix 秒（`*_ts`、`generated`、`t`、`t0` / `t1`、`last_ok`、`frozen_at`、`returned`），
页面用 common.js 的 `ts` 一类函数显示；时长是分钟（`*_min`），容量是 GiB（`*_gb`）。
不再成立或取不到的字段为 `null` 或缺省。改字段含义时把 `collect.SCHEMA` 加一。

```jsonc
{
  "schema": 2, "id": "a1", "title": "A1 实验监控", "generated": 1793776260.1,
  "refresh": 60, "interval": 120,
  "all_done_ts": 1793970791.0,                 // 各车道完成时间的最大值（排不上、不知道时长的车道没有完成时间，不计；有临时主机车道还在准备（lanes[].prep）时为 null，#576）；只在项目页快照，工作台的 projects[] 没有它
  "no_work_since": null,                       // 暂时没实验（清单里没有待办、worker 上也没有本项目在跑在等的）的起点：最后一个任务跑完的时刻；
                                               // 这时本项目不报主机的事（常驻主机 host_down、外租 host_expiring、disk_low、idle），往清单里加任务就接着跑
  "lan": {"ok": false, "since": 1793776000, "checked": 1793776260},   // 只在本机不在内网时有（lan.check）：这轮没连 ssh，数据是离开前的，
                                               // SSH 主机 host_down、log_silent、noprogress、gpu_idle 这几条告警不报；页面顶上据此写说明
  "quiet": [{"host": "29", "root": "/root/data1/alice/projects/a1", "queue": "jobs/old.txt", "last": 1793500000, "sleeping": true}],
                                               // 这一轮收起的只在登记里有的车道（跑完久了/已休眠/空清单/已归还跑完/已摘登记，collect._quiet，#117、#164）；last 最后一次活动（epoch 秒，没有为 0）；
                                               // sleeping：空满 IDLE_REG_S（2 天）已由 worker 转休眠（不再扫状态目录与 .env，清单文件变动自动唤醒）；
                                               // 工作台 projects[] 带上，项目「管理」抽屉的逐条清单不列它们（#121），悬停写其中几条已休眠

  "hosts": [{
    "id": "29", "label": "29（A6000）", "ok": true, "error": null,   // 掉线按 health.link_step 判（连续失败 ≥ 2 次且持续 150 秒），掉线了才报 host_down 告警；处于在途平台操作时暂停计数、不报 host_down，并透传可选字段 op_kind / op_label（普通用户仅见通用状态「续租中」/「维护中」）
    "stale": false, "last_ok": null,           // 探针失败时显示上次数据：stale=true，last_ok 为其时刻
    "returned": null,                           // 已归还时为归还时刻（主机清单里写的文字由 config 读入时换算）：不再连接，ok=false、error="已归还"，其余字段都没有
    "lease_end": 1794200000.0,                  // 可选：有平台租期的自用/池内主机从全局快照透传的租期到期时刻（Unix 秒，health.lease_end），无租期缺省
    "borrow": null,                             // 借来的主机（全局快照里 borrow.check 算好的）：{holder, since, until, for, light（借来时对方在轻用）, away（对方说好不用到几点，Unix 秒；没勾或已作废为 null）, swap（换给自己借来的）, cutoff（约定时间，Unix 秒）, why,
                                                //   returning, now, back（对方超出预留）, tight（快撞上限）, overdue, keep（给对方留的量；说好不用的时段里带 away，keepText 据此写说好不用）, other（对方的用量 {vram 各卡 MB, ram GiB, cpu 核}：内存与 CPU 不含任何保活的进程树，`ka.sh` 停不了的对方保活也不算，与预留同口径（#37）；显存仍含停不了的保活（它是 labmon 之外的 GPU 进程，那张卡本来就不放），所以抽屉里“对方此刻”的三项口径不一）, late（约定归还挡住、这台不会再放的清单 [{project, root, queue, name, why, n}]，borrow.late_jobs；这一轮没拿到 worker 状态时沿用上一次的，back、tight 同样）, late_do（late 非空时该怎么办的一句，borrow.late_do，否则 null）}；页面上 borrowBadge、borrowText 读它
    "gpus": [{"index": 0, "name": "NVIDIA RTX A6000", "util": 99, "mem_used": 30720, "mem_total": 46068,
              "temp": 84, "power": 284, "power_limit": 300}],          // 显存单位 MiB；util 是探针此刻的值（不到 1 秒，含保活）
    "busy": [{"i": 0, "now": 0, "m10": 12.5, "h1": 40.2, "cov": 3600, "ka": 99, "d1": 55.0, "d1cov": 86400}],
                                                // 各卡的吃满程度（#51），与 gpus 一一对应：全局快照主机项的 busy 照搬（见下文工作台快照）；worker 不在时没有，页面退回 gpus 的 util
    "gpu_procs": [{"pid": 92352, "mem": 21197, "cmd": "…"}],
    "cgroup": {"cpu_usage_ns": 0, "cpu_quota": 17, "mem_used": 0, "mem_limit": 0, "mem_rss": 0},
    "cpu": {"used": 12.4, "quota": 17.0, "cpus": 144, "pct": 72.9, "thr": 28.5, "throttled": true, "throttle_alert": false, "throttle_for": 240},
                                                // 主机 CPU 实时占用摘要（collect._host_cpu，#208）：优先复用全局快照新鲜 worker 的 info.cpu_used/cpu_quota/nproc/press.thr 与 throttle，
                                                // 无 worker 或过期时回退探针 cgroup 差分；pct 按 0–100% 封顶（有 quota 按 quota，无 quota 按 cpus 换算）；旧快照没有该字段
    "cpu_pct": 72.9, "loadavg": [14.8, 15.4, 15.9],
    "mounts": [{"path": "/tmp", "label": "容器 /tmp", "total_gb": 1024.0, "avail_gb": 24.9, "used_pct": 97.6,
                "min_gb": 10, "kind": "cloud|local"}],   // 容量与 min_gb 都是 GiB（2^30）；disk_low 按 min_gb 与配置的 max_used_pct 判；临时主机的挂载点带 kind（cloud 云盘默认 min_gb=1.0 并出 disk_low，local 为实例本地盘，#213、#715）
    "ephemeral": false, "instance_id": null,    // 临时主机时 ephemeral=true 并带 instance_id，不经 SSH 探测、不计入实验室共享盘（#213）；在线时另带 ttl_end（started_at + 24h 参考释放时刻，离线/已释放为 null，#561）、spec（规格：accel，实例内存上限 ≥ 40 GiB 时加「 高内存」，空为「未知规格」，`ephemeral.spec_of`，#677；工作台与项目快照都带）、grace_until（失败热停保修截止，#570）、handover_until（C4 临时 Agent `--keep-vm` 交棒待命截止，#739）、phase（provisioning/staging/running/grace，非 running 暂停 noprogress 与 ETA 推演，#576）
    "out_of_scope": true,                       // 可选（#417）：仅当该主机已不在本项目可用算力范围（projects.compute_scope）内、但因仍有在跑/排队任务而临时保留时写入；无活跃任务的范围外主机直接从 hosts[] 剔除
    "pool_id": "a6000", "pool_label": "A6000 共有池",   // 可选（#251）：仅当常驻主机归属共有算力池且项目主人为管理员或该池成员时写入，否则缺省
    "caps": {"source": "hosts", "link": "ssh", "ops": ["..."], "runner": "worker", "home": ["shared", "/data/labmon/labmon"], "disk_scan": "shared", "claim": true, "lifetime": "leased", "deadline": false, "billing": "none", "platform_ops": "scm", "tenancy": "public", "keepalive": "own", "pool": "a6000"},
    "tags": [{"k": "tenancy", "text": "池·A6000 共有池", "tip": "..."}],   // 服务端 caps.attach_caps 统一生成的静态能力与展示标签（至多 4 个，#690 U3a / #723）；不可见池不透传 pool_label
    "worker_up": true, "worker_slow": false, "worker_none": false, "running_n": 2, "draining": false, "mem_gate": false, "disk_gate": false, "want_stop": false, "age": 12.0,   // 可选脱敏运行态摘要（纯布尔/数字，绝不含他人任务名或路径，#690 U3a / #723）：供项目页与工作台共用唯一 hostState() 保持 5 状态词 100% 等价
    "checks": [{"id": "keepalive", "label": "GPU 保活在跑", "state": "ok|fail|na", "out": "…", "detail": ["…"]}]
  }],                                           // 有交给算力池的清单时另有一项 {"id": "pool", "label": "算力池", "pool": true, "ok", "error"}（#24；命名池的 id 是 pool:<id>）：ok 是代读它的在用主机这轮读到了，其余字段都没有

  "lanes": [{                                   // 一条车道 = 一条清单（一次一行；写了 `# labmon: par=N` 的同时至多 N 行，#147）；推模式临时主机为 type="ephemeral"、ephemeral=true（#213）
    "id": "r9_a6000", "label": "车道 2", "host": "29", "type": "gpu_queue",   // 自动发现的车道 id 为 <队列 id>:<清单名>；只在 worker 登记里有的为 <目录末级名>/<清单>（#94）
                                                 // label：同机照配置顺序编号的车道名，配置里写了 label（用途）的接在后面；24 小时内全成功跑完的非 monitor.toml 写明车道不占号（叫“已跑完”，带 done_lane: true，#164）
    "alive": true, "pid": 6341, "missing": false, "stale": false, "started": true,   // started=false：从没启动过，不报 lock_dead
    "paused": null,                              // 队列进程不在且状态目录有 paused 标记时为其内容（原因）；此时 eta_ts 为 null
    "managed": true, "waiting": null,            // worker 在管这条队列（status.json 新鲜且登记了它；或登记在这台/正搬过来、这台 worker 进程在（新鲜或慢，config.worker_on，#614））：没有锁也不报 lock_dead；waiting 为 worker 说的等待原因
    "held": null,                                // 挡住它的临时指令种类（drain、pause、deadline、guest，worker 给）：没有在跑的任务时按暂停算（paused 写 waiting）
    "held_t": null,                              // 那种指令最晚下的时刻（worker 状态 overrides 的 t，探针取）：drain: 告警的 key 带它（#129）
    "dep": null,                                 // 队首的依赖没满足（worker 给）：wait 在等；failed 等的跑失败了、missing 找不到、cycle 成环，这三种出 dep: 告警；都不报 GPU 空转
    "head": null,                                // 队首等待项的任务名（worker 等待项的 name，探针取）：dep: 告警的 key 带它（#129）
    "stuck": null,                               // worker 推演里排不上的原因（放不下、截止前跑不完等）：此时 eta_ts 为 null
    "cpu_wait": null,                            // 队首一直因 CPU 被挡满 10 分钟后已挡的秒数（worker 的 cpu_wait，阈值只在 worker）：出 cpu: 告警
    "par": 1, "running_n": 1,                    // 清单声明的并行数（worker 状态 queues[] 的 par，不归 worker 管的为 1）与此刻在跑几行（#147）；waiting、held、dep、head、bad、cycles、win_deadlock、active_wait、cpu_wait 统一由 probe.aggregate_lane_waiting 规约（单机与共享车道同口径，优先报不可自愈依赖 cycle > failed > missing 且窗口死锁优先于局部固有环，cpu_wait 取最久的，共享车道隔离单机 held，#869、#870）；
    "bad": {},                                   // 依赖等不来的行 {任务: 原因}（并行清单 wait --job 只把这一行判成不会再跑；窗口占满停摆判定用完整 bad；并行清单里此类固有死依赖在真放行与推演中跳过不占 par 窗口槽位，#870）；并行车道排队任务的预计时刻照搬 worker 推演，不另对齐
    "cycles": [],                                // 可选，仅在存在 dep == "cycle" 死锁成员时附带，为真实死锁任务名排序列表（#869，供 waits._lane_cycle_alerts 与 overview._cycle_wakes 同键去重）
    "win_deadlock": true,                        // 可选（仅并行窗口死锁时带）：并行清单是否触发 #334 窗口死锁（worker waiting[].win_deadlock → probe.aggregate_lane_waiting → collect.parse_gpu_queue / _lane，严格区分局部固有环与整窗口死锁，#870）
    "active_wait": true,                         // 可选（仅存在不可自愈依赖且同时有健康任务跳过死依赖滑入活跃窗口等待时带）：用于 par_dead_dep_stall 避免把跳过死依赖后的活跃等待误判为 0/par 整车道停摆（#870）
    "holding": false, "has_hold": false,         // 正在跑暂停任务 / 未完成任务里有暂停任务
    "prep": false,                               // 临时主机在跑的任务处于非 running 阶段（#576）：车道与项目的完成时刻都写未知；总览里临时主机的推演车道（status.plan.lanes[]）同名字段同义，t1 只给占用条画，各处“预计全部跑完”按未知算
    "state_dir": "/root/…/results/_queue",
    "logs_dir": "/root/…/results/_logs",         // 日志目录（探针按清单 .env 的 QUEUE_LOGS 解析，任务日志是 <logs_dir>/<任务>.log）；labmon wait --job 写结果位置用，#135 前的快照没有
    "returned": null, "read_via": null,          // 所在主机已归还：归还时间；经哪台共用盘的主机代读（算力池的车道也写代读它的在用主机）
    "pool": false,                               // 交给算力池、还没放到哪台的（host 为 pool，#24）：没有 worker 管，alive 为 false、不报 lock_dead，waiting 写在池里等着
    "shared": null,                              // 算力池共享清单（#581）：池 id。host 为池伪主机，池内各台逐行认领；managed 是池内有消费这个池、进程在（新鲜或慢）的 worker（#614），par 是全池合计，waiting / stuck 取池内各台状态的
    "consumers": ["srv-a", "srv-b"],             // 仅共享车道（#875）：经 pool.shared_consumer_view 复用 claim_sources / pure.consumes 算出的真实消费主机列表（含同池/同盘已归还主机），供 serve.proj_events 拉取事件与项目页时间线空档归因
    "consumer_spans": {"srv-b": [1793884791, 1793920000]},  // 仅共享车道且存在借入/归还时刻时下发（#875）：{主机id: [borrow.since 或 null, returned 或 null]}，供前端扫描线精确裁剪历史空档参与区间
    "frozen_at": null,                           // 已归还且没有主机代读时：归还前最后一次采到的时刻
    "fs_skew": null,                             // 队列状态所在盘与主机的时钟差（秒，盘快为正）；探针已据此校正各文件时间（新版 queue.log 带时区偏移，跨时区容器读写不误算偏差，#843）
    "root": "/root/data1/alice/project-a/a1_r9", "queue": "jobs/r9_a6000w.txt",   // 队列目录与清单（配置写的或登记的；自动发现的取发现到的）：页面按它认 worker 的等待、队列结束事件
    "overrun": false,                            // 当前任务已超估时（eta_ts 因而偏早）
    "total": 22, "done": 8, "failed": 0, "unfinished": 14,
    "no_gpu": 0,                                 // 未完成里不用卡的：占位任务（hold）、清单行声明不用卡（gpus=0 / vram=0，经 worker.queue.hints），或 worker 推演里这一条的 gpus 为 []；gpu_idle 告警不数它们
    "eta_ts": 1793970791.0
  }],

  "jobs": [{
    "id": "x4_s146_seed0", "lane": "r9_a6000", "group": "E4",
    "status": "done|failed|running|queued",
    "host": null,                                // 运行中、且在车道之外的主机上跑时才有：current 里放行的主机（清单搬走后原主机接着跑完手上那一格，#95）；
                                                 // 项目页把这一格画到那台、标「在 X 上跑完」，wait --job 照它说在哪跑（#100）；
                                                 // 交回算力池的车道上跑完、失败的也有：用量记录里这条清单最后一次跑它的那台（collect._attempts，#99）
    "hold": false,                               // 暂停任务（名字按词含 hold / pause，config.HOLD_RE）：group 为 null
    "killed": null,                              // 失败且退出码为 130/137/143 时为退出码（被信号终止）
    "suspended": false,                          // 运行中且任务进程（或其子孙）被 SIGSTOP 挂起（探针读 /proc）
    "verify": false,                             // 共享清单里待核验的排队行（有 .verify，#581）：退出结果未知，不排、没有预计时刻，等 labmon queue retry
    "frozen": false,                             // 共享清单里认领它的主机（host）失联满 10 分钟、没标归还的运行行（#581，pool.frozen_claim，与 queue retry --force 同一门槛）：所有权冻结，别的主机不动它
                                                 // elapsed_min、actual_min 都已扣除累计挂起的时长
    "est_min": 216, "dur_min": 170, "dur_src": "同类近 3 次 实际/估时 ×0.79",   // 清单估时、预计时长（worker 的 duration）与依据
    "start_ts": 1793775456, "end_ts": null,      // 完成或失败的任务有 end_ts，并尽量给出 start_ts 与 actual_min
    "actual_min": null, "elapsed_min": 13.9, "remaining_min": 541.7,
    "progress": [50, 2000], "eta_source": "近期速度|进度|进度（停了一阵）|估时（进度刚开始）|剩余按已用的 20%（进度刚开始）|估时（…）|<dur_src>|已超估时|无估时",
    "overrun_min": null,                         // 没有进度行、按估时推算且已超出时为超出的分钟数
    "rate_per_min": 4.2,                         // 运行中且有进度：当前采用的速度（步 / 分钟）
    "speed": [[1793777311, 4.18]],               // 运行中且有进度：近 6 小时相邻两次采样间的速度
    "plan_start_ts": null,                       // 排队任务按 worker 推演的开始时间，与这一轮在跑任务的预计结束对齐、不早于现在（collect._queued_times；不经 worker 的队列没有）
    "after": null,                               // 推演里要等哪些任务腾出资源才轮到它：[[项目, 任务]]
    "deps": null,                                // 清单行写的依赖（after=、afterany=，worker 推演的 plan 带来）：[[项目, 任务]]，afterany 的第三项为 "any"；时间线据它画连线；
    "wait": null,                                // deps 里此刻还没满足的（同格式，都满足了不带，#587）：任务明细与悬停写“等 X 跑完”只用它；
                                                 // 暂停任务写了依赖时 eta_ts 取 worker 推演的（依赖都满足的时刻），dur_src、eta_source 写“等 X、Y 跑完”，
                                                 // dur_min 是推演里它从开始到放行的分钟数
    "eta_ts": 1793808791,                        // 运行中或排队任务的推算结束时间
    "artifact_dir": null,                        // 可选（#213）：推模式临时主机任务声明的云盘产物/checkpoint 目录路径，用于悬停、详情与断线续跑提示
    "last_line": "PROGRESS 50/2000 …", "log_mtime": 1793775964.9    // last_line、progress 只看这一次的输出（日志里最后一行分隔之后），逐字出现过的行跳过，还没输出时为 null
  }],

  "groups": [{"id": "E4", "label": "E4 多种子多步", "color": "#D85A30", "auto": false,   // auto=true：按前缀自动归组，id 即前缀（如 x5_）
              "status": "完成|运行中|排队中|跑完待汇总|有失败|未排队",
              "total": 14, "done": 0, "failed": 0, "running": 1, "queued": 13, "eta_ts": 1793970791,
              "ratios": [{"cls": "x4_s146", "k": 0.79, "src": "同类近 3 次 实际/估时 ×0.79", "open": true}],   // 各类任务的 实际/估时（open：还有没跑完的）
              "done_when": {"file": "tasks.md", "pattern": "^\\s*- \\[x\\] E4"}}],   // 配了 done_when 的：跑完待汇总时页面提示勾哪里

  "alerts": [{"key": "lock_dead:r9_a6000:6341", "to": "agent", "msg": "…"}],   // collect.alert 产出（#142）：key 带“这一次”（#129，见 workbench.md「告警」）；to 给谁看 user / agent / both；
                                               // msg 给实验会话（labmon wait 与命令行）；page 只在 both 时有：给用户的那句人话（collect.user_alerts、页面的 forUser 取它，
                                               // 没有就是 msg）；to=agent 的页面上不计数、只收在折叠的「给实验会话的提示」里

  "history": [{"t": 0, "host": "29", "ok": true, "util": [99], "busy": [12.5], "mem": [30720], "cpu_pct": 12.3, "ram": 0,
               "disk": {"/tmp": 24.9}}],         // 近 24 小时（单机超 360 点时按 collect._downsample_history 分桶保真降采样并始终保留各机最新 1 条原始点，#504）；
                                               // 各挂载点余量（GiB；11-07 前存的按 GB，过了保留期自然没有）；
                                               // util 是探针此刻的值，busy 是各卡近 10 分钟的吃满程度（worker 的 gpu_busy.m10，#51；worker 不在、样本不够时没有）：
                                               // 时间线主机行的浅底、利用率小图、util_hourly 与 gpu_idle 告警按 busy
  "history_step": 240,                         // 可选（#504）：仅在 history 发生降采样时输出的分桶步长（秒），供项目页折线图断档门槛与摘要图步长使用

  "markers": [{"date": "2026-11-17", "label": "截稿", "ts": 1794931199}],   // 只写日期时 ts 取当天结束（23:59:59）

  "spans": [[1793780000, 1793857000]],          // labmon 在采集的区间（断开超过 3 个采集间隔、至少 10 分钟另起一段），存 30 天
  "util_hourly": {"29": [[1793775600, 99.0]]}, // 各主机每小时的平均 GPU 利用率（整点时刻），存 30 天；逐次采样只在 history 里留 24 小时。
                                               // 按 history 的 busy 平均（只有保活时按 0，#51）；11-17 之前的行是探针瞬时值、含保活，存满 30 天自然滚出
  "cpu_hourly": {"29": [[1793775600, 52.0]]},  // 各主机每小时的平均 CPU 占用百分比（整点时刻），存 30 天（collect._long_term，#208）；按 history 的 cpu_pct 平均，长窗口时间线同轴叠画用
  "gpu_mine": {"util": 63.2, "card_s": 52200, "n": 4},   // 本项目近 24 小时的平均 GPU 利用率（collect.gpu_mine，#51）：各任务所用卡的平均利用率（util_mean），
                                               // 按 卡数 × 落在窗口里的秒数 加权；card_s 卡·秒，n 任务数；窗口里没有用卡的任务为 null
  "attempts": [{"name": "x4_s20_seed1", "lane": "r9_a6000", "t0": 1793850748, "t1": 1793850780}],
                                               // 30 天内失败的尝试（任务后来重跑成功的也在）：取工作台内置 SQLite usage 表（labmon.db），
                                               // 按项目 id 与车道的 root、queue 对上（collect._attempts）；只有 worker 管的车道有；
                                               // 交回算力池的车道看各台的记录，另带 host：在哪台失败的（#99）

  "thresholds": {"stale_s": 420},               // 页面据此标“N 分钟未更新”：config.stale_limit 算的秒数，与 labmon wait 的 collector_stale 同一门槛（#141）

  "storage": {                                 // 本项目的存储（#53，disk.project_storage，取上一轮全局快照的 disk）：项目页「本项目占用」、labmon disk 读它。容量都是字节，时刻 epoch 秒
    "roots": ["/root/data1/alice/projects/a1"],  // 共享盘上本项目的项目根（各台 worker 按登记的清单记的 storage.projects）
    "b": 61203283968, "d24": 35433480192, "d7": 44023414784,   // 合计占用、近 24 小时与 7 天的增量（含删掉的目录，按扫描记录插值）
    "pending": 0,                              // 项目根下还没扫到的单位数（刚拆开时），合计只算扫过的
    "burst": true,                             // 近 24 小时涨得快（同按人的 burst:：超过 burst_gb 且超过剩余的 10%），出 disk:<项目> 告警
    "dirs": [{"path": "/root/data1/alice/projects/a1/cache", "name": "cache",   // 项目根下的一级目录（扫描单位）：name 相对项目根，「.」是项目根本层的文件，
              "b": 45097156608, "d24": 33285996544, "d7": 41875931136,        // 空串是旧 worker 没拆开时的整个项目目录
              "n": 1203, "m": 1793776000, "t": 1793775000,                      // 文件数、最新修改、扫描时刻
              "top": [["feats", 42949672960, 1793776000]]}],                    // 直接子项里最大的几个 [名字, 占用, 最新修改]（最多 5 个）
    "gone": [{"path": "…/a1/tmp_old", "name": "tmp_old", "d24": 0, "d7": -5368709120}],   // 7 天内删掉的目录（增量为负）
    "jobs": [{"name": "x4_s146_seed0", "host": "29", "t0": 1793770000, "t1": 1793774000, "st": "done",   // 近 7 天结束的清单任务的写入量（近的在前，最多 30 个；
              "b": 7408566272,                 // 只留净增 64 MiB 以上或还在等重扫的）：b 是开跑前最后一次扫描到跑完那次重扫，项目根下各单位之差的和（同期本项目别的任务写的也在内）
              "top": [["cache", 6979321856]],  // 增量最大的几个目录 [name, 增量]（最多 3 个）
              "from": 1793769000, "to": 1793775000,   // 用到的最早、最晚的扫描时刻（没有变化为 null）
              "with": 0,                       // 这段时间本项目还有几个别的任务（跑完的与在跑的）
              "pending": 0, "wait": false,     // 结束后还没重扫的单位数；wait：还在等重扫（满一天就按已扫到的算，不再等）
              "big": true,                     // 算完了且 b 超过 bigwrite_gb：出 bigwrite:<grp> 告警（结束 24 小时内，只给实验会话）
              "grp": "x4_s146_seed0:1793774000"}],   // 用的是同一组扫描（并行的）的几个任务里最早结束的那个「任务:t1」，bigwrite: 按它合成一条
    "at": 1793775000, "free": 236223201280, "total": 1181116006400,   // 共享盘扫描索引的时刻、整块盘的剩余与总量
    "eta": 6.3, "eta7": 9.1,                   // 按近 24 小时、近 7 天已用的增长速度约几天满（不涨为 null）
    "warn_gb": 30, "burst_gb": 30, "bigwrite_gb": 5,   // 告警线（[fleet.disk] 可改）
    "local": {"29": {"cache": 1.5e10, "scratch": 2e9}}  // 各主机本地盘上本项目的缓存与单格临时（worker 状态的 storage.local）
  }
}
```
项目页的 `/p/<id>/events.json` 只给时间线的主机事件、同机别的项目的占用与配色；本项目的存储在项目快照的 `storage`（#53 起）。

字段设计参照了 pueue `status --json` 的 task 与 group：车道对应 group，任务的状态与起止时间对应 task。以后接 pueue 时，适配器只需做字段映射。

## 工作台的全局快照与接口

工作台的快照在状态目录 `overview/snapshot.json`（`overview.collect` 写，页面经 `/overview.json` 取），不进 schema 号。与项目快照不同的几处：

- `ephemeral_ended[]`（#677）：刚结束的临时实例，不是主机，不进 `hosts` 与 `occ`：`{id, label, project, ephemeral: true, spec, accel, instance_id, started_at, down_at, released, release_reason, error（意外掉线的原因，已释放为 null）, lost_jobs [{id, artifact_dir}]（已释放为空）, cu_rate, done[]（这台上最近完成的任务，同 `hosts[].done`）}`；已释放的留 1 小时，中断了任务的留 24 小时（`ephemeral.overview_hosts`）。临时主机只有在线的进 `hosts[]`。
- `hosts[]` 每台在用主机一条：`error` 只表示连不上（进掉线判定）；`status_error` 是连得上但 `status.json` 读不出（半行、坏文件），页面另标，不算掉线，也不触发自动拉起 worker。
  `worker_up` 是状态新鲜（距状态里的 `t` 不到 `STALE_S`，调度判断只信它）；`worker_alive` 是这一轮核实的 worker 进程在不在（`worker.pid` 的命令行含 `labmon_worker`，SSH 主机随采集那条命令顺带查，Agent 主机只在状态过期时查；没核实为 null）；
  `worker_slow` 为真表示状态不新鲜、进程却在（这一轮慢，`overview.worker_slow`，#599）：页面写「worker 慢」，不自动拉起。
  每台主机条目（含 `overview._host_entry` 与 `ephemeral.overview_hosts` 在线临时实例，#690 U2 / #713、U4 / #737）均带稳定静态能力 `caps`（`caps.caps_to_dict(host_caps(h))`：`{source, link, ops（已排序）, runner, home [kind, id_or_path], disk_scan, claim, lifetime, deadline, billing, platform_ops, tenancy, keepalive, pool}`）、服务端展示标签 `tags`（`caps.host_tags(caps, runtime=...)`：`[{k, text, tip}]`，至多 4 个、固定顺序「归属 → 期限 → 盘 → 连通 → 系统」，常见默认共享盘常驻自用机为 `[]`）与不支持能力原因映射 `unsupported`（`caps.host_unsupported(caps, runtime=...)`：`{feature_key: 自然中文原因}`，仅含不支持项，常见默认机仅 3 项）；三字段均不含时间戳，不打穿 `ETag` / `304`，`users._clean_host` 在管理员与普通用户视图均原样保留；前端经 `common.js` 唯一入口 `hostCaps(h)` / `hostSupports(h, feature)` / `hostFeatures(h)` 读取。
  `status` 是 worker 的 `status.json` 原样：`running[]` 的开始时刻是 `t0`（epoch 秒），算力池共享清单认领的行另带 `attempt`（认领次数）与 `shared`（认领来源：池 id，或同盘域的 `domain`，不是共享清单的为 null；重启接管时据它按共享协议收尾，#671），`shared_lists[]` 是这台在领的共享清单（`take` 这台领不领它，为假时积压推演机不派给它；`next` 这台最早何时能接它的一行，不领或一行都放不下为 null，只用来挑积压推演机；`fc` 是不是这条的积压推演机，池按池选一台、同池各条相同，域按（域, 项目）各选一台（`forecast.backlog_group`，#671）；`more` 是这条的并行窗口占满时这台此刻还能再放几行，只有占满且放得下时带，积压推演机合起来出[调 par 提示](worker.md#调-par-提示)，#671 PR3），`shared_room` 是这台给积压推演机的容量快照（推演口径，准入核心 `place` 要读的原样报：`cards` `[[卡序号, 显存上限 MB, 空闲 MB, 标记]]`（标记 `m` MPS、`o` 不放、`k` 停不了的保活、`u` 外部占卡暂停放行、`x` 有外部活跃占卡）、`ng` 卡数、可选 `hw_vram`（最小物理单卡总显存 GiB，供积压推演按消费者物理显存算 `card_share`，#799）、`cap` CPU 记账上限、`cpu` labmon 全停时还能给的核或 null、`mem` `[全停时能给的 GiB, 余量, 上限]` 或 null、`tags` tag 上限、`os`、`cut` 截止 `[时刻, 没估时的放不放]`、`jobs` 本机 plan 还没跑完的各行，每行按 `forecast.ROOM_JOB` 的顺序 `[开始, 预计结束或 null, 任务名, [卡序号], [各卡显存 MB], 内存 GiB, 核, 用几张卡, 独占, tag, 是否占位任务, 是否不占资源的监督进程, 在等的积压 [[项目, 任务]…]]`，不合并（等着积压的行也报，积压推演只在放它等的那几条时不算它），另附 `nrun`（`jobs[:nrun]` 为此刻真正在跑的行数，区分私有队列未来计划行，#798）与可选 `plan_runs`（`[[项目, 占卡份额, 开始, 预计结束或 null], ...]`，本机未来计划中的非占位 GPU 行，供积压推演统一计入全池公平份额与竞争态，#799）；这一轮没有要领的共享清单为 null，见 [worker.md「共享队列」](worker.md#共享队列)），可选顶层内部字段 `pool_holds`（本机当前承接单点预约排空的共享任务规范键 `[[list_pk, name], ...]`，非空时写入供跨机滞回与重启恢复，视图层经 `users.VIEW_INTERNAL` 剥离，#798），顶层 `shared_pools`（这台按共享协议领、收尾哪几个池）与 `shared_scope`（`{池: 会读哪些项目的共享登记，null 不限}`，`pure.consumes` 按它认，#671），等待项的 `start` 是推演的预计开始（epoch 秒），
  `queues[]` 的 `par` 是清单声明的并行数（`# labmon: par=N`，没写为 1，#147）：并行清单在 `running[]`、等待项与 `plan.lanes[].jobs` 里同一条清单可有几项（车道仍按 `root`、`queue` 认），窗口占满、领它的台此刻还能再放行、调大 `par` 早得够多时那条车道带 `more`（`{par, n, left, hosts, from, to}`，[worker.md「调 par 提示」](worker.md#调-par-提示)，#671 PR3），状态目录的 `current` 一行一个在跑的；`sleeping` 为真表示该登记空满 2 天已转休眠，`empty_since` 为连续空置起点（epoch 秒，非空为 null）；顶层 `reg_idle` 记各空置队列的 `{since, sig, rsig, sleep}` 供 worker 重启接管恢复（#164）；
  等待项的 `miss` 为真表示缺本地文件又补不了（看板的提醒与主机页按它认，不按 `why` 的文字）；`dep` 是依赖没满足（`wait`，以及出提醒的 `failed`、`missing`、`cycle`，见 [worker.md「依赖」](worker.md#依赖)），命中并行窗口死锁（#334）时另带可选 `"win_deadlock": true`；
  `dep_miss` 是依赖等的、哪里都找不到的任务与起算时刻 `[[项目, 任务, epoch 秒]]`（满 2 分钟才报找不到，worker 接管时从上一份状态找回；只写本机行直接等的，同伴转来的远端多跳缺失不写，见 [worker.md「依赖」](worker.md#依赖)）；
  顶层 `caps[]` 声明 worker 协议能力（`shq1`、`shq2`、`dom1`、`deps1`、`deps2`，其中 `deps1` 表示支持消费看板中转的 `hosts/<主机>/deps_board.json`，#731；`deps2` 表示 `todo` 会通过可选 `deps_any` 区分 `after=` 与 `afterany=`，旧版无 `deps2` 元数据在滚动升级期间保守不把未知边当强依赖判死，#870）；`deps_board.json` 紧凑格式为 `{v: 1, t: epoch（按目标机整分钟时钟差换算）, r?: 5 分钟保活刷新桶, jobs: {项目: {任务: {s: "d"|"f"|"p", h: 主机, t1?: 结束时刻, e?: 60s 取整预计结束, held?: 停滞原因, st?: 上游过时状态时刻}}}, lanes: [{p, h, jobs, deps?, deps_any?, da?, par?, held?}]}`（纯单共享盘集群无外部主机时不落盘，超过 `DEPS_BOARD_STALE_S = 900s` 未更新时 worker 走 fail-closed 不放行跨主机依赖；`deps_any` 仅在存在纯 `afterany=` 时可选透传，`da: 1` 表示来源已具备 `deps2` 边类型区分能力，#870）；
  `todo` 是这台还会跑的任务（每条清单一项 `{project, root, queue, jobs 在跑的在前、其余按清单顺序, deps {任务: [[项目, 任务]]}, deps_any? {任务: [[项目, 任务]]}（仅存在纯 afterany= 时附带，保持 deps 为 2 元组兼容旧版 worker，#870）, gang {任务: [组名, 人数（没写为 null）]}（成组的行，#180）, held paused|pause|drain|null, par（并行清单才有，#147：依赖成环的判断里窗口内的行不算互相排队；固有死依赖在真放行与推演里跳过窗口占格，#870）}`，在跑、在等的单元各一项，root、queue 为 null；别的主机的依赖按它认）；`local[]` 的 `how` 是 `copy`（有主副本可拷）、`redo`（命令会自己重算）、`mixed` 或 null（补不了），
  `external[]`（旧 `gpu_queue.sh` 正在跑的）的开始时刻同样是 `t0`（worker 读状态目录的 `current` 时就换算，`read_current`；探针 `probe.py` 读 `current` 时同样给 `t0`）；
  `done[]` 是这台 `usage.jsonl` 的尾巴（最近 60 行），起止是 `t0` / `t1`（epoch 秒，整数），`min` 已扣除 SIGSTOP 挂起时长并另记 `sus`（挂起秒数，整数；旧行没有，#149）。
  `info.press` 是主机的 CPU 与读写压力（[worker.md「CPU 与读写」](worker.md#cpu-与读写)）：`{thr 被限流的周期 %, psi {cpu, io, memory} 或 null,
  nfs {path, addr, ms 每次读写的执行时间, ops 每秒次数, mib MiB/s, base 近 14 天基线 ms, n 样本数, need 够用的样本数, floor 基线下限 ms, min_ops 算慢的次数下限, slow 此刻慢不慢} 或 null, disk {dev, busy %, await ms} 或 null}`，“此刻”是近 1 分钟，读不到的为 null；
  `throttle` 是这一段 CPU 限流（worker 的 `Worker.throttle`，#39；没在限流为 null）：`{since 起点（epoch 秒）, for 已持续秒数, thr 此刻被限流的周期 %, alert 持续满 10 分钟, over [{project, name, cores 1 分钟窗口核数, give 开跑时给的核数}] 超核的任务, other labmon 之外此刻占的核（含旧 `gpu_queue.sh` 的任务，不含保活）或 null}`，门槛见 [worker.md「CPU 与读写」](worker.md#cpu-与读写)；
  `info.mem` 是 `{limit, used 工作集, anon 收不回的内存（用量 − 文件页，含 shmem 与内核占用；放行与内存闸门看它）, src, peak, failcnt, oom_kill}`（GiB）；
  `info.disk` 只有共享盘一项 `[{path, free, total}]`（GiB；11-10 前还有 `/tmp` 一项，#149 起本地盘看 `info.rootfs`）；`info.rootfs` 是容器根盘 `{used, total, fs, ok 测得准（overlay 且有配额）, shm 容器私有的 /dev/shm 已用（与宿主共用的没有这一项）}`（GiB），读不到为 null；
  `storage` 是本地盘扫描（`LocalDisk.summary`，[worker.md「本地目录与本地依赖」](worker.md#本地目录与本地依赖)）：`{t, local {项目: {cache, scratch}}, own labmon 目录的总占用, wrote labmon 之外的新写入 {since 起算时刻（开机，借来的是借来时）, b, n 文件数,
  top [[路径, 字节, 最近写入]] 前 8 处, more [其余几处, 字节], pending 还没扫的单位数, t 最近扫完一个单位的时刻}（测不准时为 null）, projects {项目目录: 项目}}`（字节）；
  主机项另有看板算的 `lw`（`fleet.local_writes`，GiB；独立主机为 null）：`{used, total, own, user labmon 之外的, shm, ok, risk 续租、关机、换人要先勾确认, scan {since, t, b, n, top [[路径, GiB, 最近写入]], more [几处, GiB], partial, pending, err} 或 null}`；
  独立主机项另有 `owner`（归属账号）、`data_root`、`disk_warn_gb`、`disk_stop_gb`、`disk_quota_gb` 与看板算的 `work_disk`（`disk.host_work_disk`，字节）：`{host, label, root, free, total, used 整盘已用, work_b 工作区已扫描占用, warn_gb, stop_gb, quota_gb, low, quota_warn, disk_gate（同 status.disk_gate）, dirs [{u, name, p, b, d24, m}], projects {项目: {b, m, d24, top, cache, scratch, active, idle_days, reclaimable}}, common, reclaimable [{u, path, project, kind, b, idle_days, m}]（14 天未改且 ≥1 GiB 且无活跃队列的建议目录）, pending, t}`；
  独立主机 `status` 另带 `standalone: true` 与 `disk_gate: {on, why, free_gb, stop_gb, recover_gb, work_gb?, quota_gb?}`（低水位或软配额触发、含 `+2 GiB` 滞回恢复，触发时仅拦新任务、不杀在跑任务），`info.disk[]` 每项带 `kind: "local"|"shared"`；WSL2 环境下 `info.wsl` 为 `true`；macOS POSIX 回退环境下 `info.os` 为 `"darwin"`、`info.mem.src` 为 `"vm_stat"`、`info.cpu_quota_src` 为 `"macos_default"|"config"`，Apple Silicon 逻辑 MPS 卡在 `info.gpus[]` 与项目快照 `hosts[].gpus[]` 带 `backend: "mps"`（`util` 为 `null`，且豁免 `gpu_idle` 告警）；每张 CUDA 卡 `info.gpus[]` 在检测到外部未归因显存差额（`>= 512 MiB`）或外部活跃占卡时带 `unacct_mb`、`unacct_busy` 与 `unacct_why`（#114）；项目快照 `hosts[].gpus[]` 在新鲜 worker 状态下同步带 `unacct_mb` 与 `unacct_paused`；项目快照 `storage` 另带 `standalone {主机 id: {host, label, root, b, m, d24, top, cache, scratch, free, total, work_b, warn_gb, stop_gb, quota_gb, low, quota_warn, disk_gate, reclaimable, t, pending}}`；
  GPU 利用率两种口径（#51，worker 每 10 秒一个样本，`win_mean` 取窗口平均）：`util10 {UUID: %}` 是「在用时多高」，近 10 分钟、卡上有保活的那几轮不记（fit 列出来看）；
  `gpu_busy {UUID: {now 此刻, m10 近 10 分钟, h1 近 1 小时, cov 1 小时窗口实际覆盖的秒数（worker 刚起时不满）, ka 此刻只有保活时保活顶出来的原值}}` 是「吃满程度」，卡上只有保活的那几轮记 0（页面上的利用率）；样本不到 3 个的平均为 null。
  主机项另有看板算的 `busy`（`overview.gpu_busy`）：按 `info.gpus` 的顺序每卡一项 `{i, …gpu_busy 那几项, d1 近 24 小时平均, d1cov 它覆盖的秒数}`，`d1` 是 `series` 各行 `m10` 的平均；离线沿用旧状态、worker 不在（`worker_up` 为假）时没有，曲线那一行的 `m10` 也记 null。
  `room` 是按记账还能放多少：`{ram, margin, gpus {UUID: MB}, cpu 核, cpu_cap 记账上限（配额向下取整）, other_cpu, keep, owner, unacct [UUID], holds?, gholds?}`，读不到配额时 `cpu`、`cpu_cap` 为 null；`other_cpu` 是认得准的 labmon 之外的核数（容器给 2 核以上时才有，否则 null），`keep` 是各卡给对方留着、对方还没用上的显存 `{UUID: MB}`（只列非 0 的），`owner` 是不放的卡（对方超出预留或刚回落、有停不了的保活），`unacct` 是此刻因外部（如宿主机）活跃占卡暂停放新任务的卡 UUID 列表（开启 `allow_shared_gpu` 时为空列表，#114），`worker fit` 与看板前端按这几项判整机独占、整卡封顶、外部占卡与选卡；`holds` 是独占任务留着的卡 `{请求 key: {cards [UUID，整机为 "*"], until 预计腾空}}`，`gholds` 是成组成员留着的资源 `{请求 key: {gang [项目, 组名], name, until, job 记账}}`（都只在有时才写，`fit_snapshot` 照它们还原，#592）；借来的主机上 `guest.block` 是整台不放新任务的原因（对方内存或 CPU 超出预留、刚回落：`guest_block`，没有为 null）；
  `running[]` 的 `est` 是资源估计（`estimate`）：`vram`（每卡 GiB）与来源 `src`、`ram`（GiB）与来源 `ram_src`（#61 起 `src` 只指显存；之前放行、被接管的任务没有 `ram_src`，与 `src` 同一来源）、`util`，带 `cpus`（估计核数，即记账的核数）、`cpu_src`（来源）、按实测收小了记账时另有 `cpus_set`（清单写的 `cpus=`，开跑仍按它给，#91、#292），`acct` 带 `cpu`（记账核数 = max(估计封顶到 `cpu_cap`, 实测)，开跑满 3 分钟后估计那份换成近 3 分钟窗口核数的最大值、不超过给的核数、不低于 1（#65、#292），占位任务 0；`vram` 在显存让出后只记实测），`vrel` 是显存已让出时 GPU 段结束的时刻（epoch 秒，没让出为 null，#582，[worker.md「准入」](worker.md#准入)的显存让出），`io_sus` 是记了“读写拥塞嫌疑”的时刻（没记为 null），`cpu_fit` 是开跑核数给少了、给多了（`{how: low|high, avg, peak, give, sug, by, cls}`，`by`/`cls` 是类：`tag` 与 tag，或 `name` 与去种子号的名字，#91；没有或不满 10 分钟为 null，#46，[worker.md「CPU 与读写」](worker.md#cpu-与读写)）；
  `waiting[]` 的 `est` 同样带 `ram_src`、`cpus`、`cpu_src`，`pos` 的屏障那一格另带 `until`（推演只排它一个算出的预计放行时刻，epoch 秒，推不出为 null；fit 判新来的能不能回填照它，#592），`pos` 在个人共享独立主机命中机主非抢占优先时另带 `owner_prio: true`（#481；由 `overview._to_worker` 随 `sched.json` 下发 `owner_projects` 驱动，取消共享或非个人机显式写 `null` 清除），共享清单单点预约交由他机承接时另带 `hold_host`（承接预约排空的池主机 id，#798）；`cpu_wait` 是一直因 CPU 被挡满 10 分钟后已挡的秒数（不到为 null），`elsewhere` 是整条清单在等别的主机放行的那一格收尾时的 `[主机, 任务]`（`run_elsewhere`；没有为 null，算力池据此把它收回池里，#80）；`disk`（共享盘扫描，`mine` 为真的那台在扫）的 `yield` 是共享盘慢、推迟中的说明（没推迟为 null）；
  `running[].use` 另有 `rd`、`wr`（此刻 MiB/s）、`rd_b`、`wr_b`（累计字节）、`cores_peak`、`rd_peak`、`wr_peak`（1 分钟峰值），`conc`（运行期间同卡平均几条 labmon 任务，含自己；不用卡的没有），`sus_s`（运行期间累计 SIGSTOP 挂起秒数，挂起过才有，重启接管找回，#149），`c_spans`（`[[s, e], ...]`，非占位 GPU 任务在多人竞争期动态推进的合并切片，重启接管保留，#797），GPU 段 `v_last`（最近一次有显存的时刻）、`v_off`（用卡的进程都退出的时刻，回卡时清掉）、`v_back`（离卡满 3 分钟后又回卡几次）、`vback`（同卡让出显存的任务回过卡：同项目为任务名，别的项目为 true；之后 CUDA OOM 按被挤掉重排）（#582，用过卡才有），以及接管时续算用的内部键 `rchar`、`wchar`、`pw`、`conc_s`、`conc_w`、`pks`（近 10 分钟各 1 分钟窗口的 [结束时刻, 核数]，CPU 记账回收用）、`pk0`（从何时起量窗口核数）（看板不读），`running[]` 与 `waiting[]` 带清单的 `cpus`、`io`；
  `done[]` 的这几项同名（`cores_peak`、`rd_peak`、`wr_peak`、`rd_b`、`wr_b`、`cpus`、`io`；11-08 前的行没有，读的地方当没有）；`give` 是那次开跑导出的 `LABMON_CPUS`（按那台配额封顶后的，`cpu_shrink` 按它认，#99；没开跑就记失败的成组成员为 null，之前的行没有）。
  `done[]` 的 `oom` 是失败是不是 OOM：`"vram"`（CUDA 显存）、`"ram"`（容器内存被杀）或 null（跑成功、别的失败、停下重排、被挤掉的（借来的主机上被对方挤掉、同卡让出显存的任务回卡）；11-10 前的行没有，当作 null），
  资源估计据此抬高同类（[worker.md「准入」](worker.md#准入)，#62）；`est` 是放行时的资源估计（同 `running[].est`）。
  `done[]` 的 `v_back`、`v_tail` 是 GPU 段：用卡的进程都退出满 3 分钟后又回卡几次、最后一次离卡到结束几分钟（没用过卡的为 null，12-03 前的行没有，#582）；同类能不能让出显存（`vram_tail_ok`）按 `v_back` 判。`done[]` 另始终带 `c_spans`（`[[s, e], ...]`，无竞争显式为 `[]`，缺键旧行按 `[t0, t1]` 自然衰减过渡，#797）。
  成组（[worker.md「成组」](worker.md#成组)，#180）：`running[]` 带 `gang`（组名，不成组为 null）、`gn`（人数）、`gang_with`（一起开跑的同伴 `[[主机, 任务, 开跑时见过的它最近一次结束 t1（那台的时刻，没有为 0）]]`：之后的结束才算这一次的）、
  `gang_stop`（跟着同伴停下的 `{kind fail 记失败 | stop 重排, why, sent 停止请求发了没有（boundary 停法为假）}`，没有为 null；这几项接管时找回）；
  `done[]` 带 `gang`（11-10 前的行没有）；成组的成员被作废、跟着失败的同伴停下的记失败：`requeued` 为假、`void` 为 null（`requeued` 照实际有没有重排写），进程自己退出码为 0 的 `rc` 记 null（各处只认 `"0"` 为跑成功，别的主机的依赖据此认它失败）；先开跑的同伴在这边跟上之前就失败、这边没开跑也记失败的，另写一行 `min` 0、`gpus` []、`rc` null；
  `voided[]` 的 `how` 另有 `gang`（跟着同伴停下、重新排队）；`plan` 车道的 `jobs[]` 里成组的带 `gang`；工作台经 `/overview.json` 拿到的 `plan` 车道只带汇总 `end` 与在跑的行、`todo` 只带行数 `n`（[api.md「总览 HTTP 轻量化视图」](api.md)，#603），`snapshot.json` 与离线导出照旧逐行；一轮推演超了时间预算（`FORECAST_BUDGET_S`，兜底，#598）时 `plan` 另带 `over`（这一轮推演用了几秒）：这份只做了一遍主推演，依赖收敛的后几遍、共享清单另推没做（[worker.md「推演」](worker.md#推演)）。
  各台另写 `hosts/<主机>/gang.json`（看板不读，同组的别的主机每轮读）：`{t 写的时刻, host, members [{project, gang, n, name, dur 自己的预计时长（分钟）, cut 截止前的准入用的时长（已含余量，#139；旧 worker 不写，读的按 dur × 1.2）, state,
  wait 时 eta（推演里最早何时放得下，说不出为 null）与 why, ready 时 t（从何时留着）, run 时 t0 与 with（即 gang_with）, done / fail / stop 时 t0、t1 与 with（留一天；没开跑就跟着记失败的 t0 = t1、with 为 null）}], known 近 3 分钟见过的同组别的主机上的成员 [[项目, 组名, 任务, 主机, 何时见到]]（重启后读回）}`（epoch 秒）。
  `kafight` 是近 1 小时要卡时保活又被拉起（`n` 次数、`hits` 每次的 epoch 秒、`t` 最近一次、`who` 是谁拉的；没有为 null），`ka_stop` 是要卡的这段里 worker 停着保活时停它的时刻（epoch 秒；没停着为 null；这两项 worker 重启接管时找回，#124），`keepalive` 是 `{ctl worker 管不管这台的保活（有 ka.sh）, why 没有任务要卡却不拉起的原因（别的队列登记在跑、还有进程在用 GPU，没有为 null）, stuck 要卡时 worker 停不了它（连着没停成满 2 分钟、至少两次：{t0 起始 epoch 秒, n 次数, why 原因}，没有为 null；#102）, mine worker 自己经 ka.sh start 拉起、此刻还在的保活（{g 进程组, born 组长出生时钟（/proc 第 22 项）, t 启动时刻 epoch 秒}，没有为 null；归还时 borrow.finish 据此登记成看板的保活，#102）}`，`gpu_procs[]` 是 nvidia-smi 列的 GPU 进程（`hpid` 宿主机 PID 即 nvidia-smi 里的那个、`pid` 容器内 PID、`mb`、`uuid`、`owner` job|keepalive|other、`ka` 借来的主机上 ka.sh 停不了的保活、`job`；保活的另有 `t0` 启动时刻 epoch 秒），`labmon worker status` 与 `labmon status` 按这几项写保活那几句（`ka_lines`，#61），`watchdogs` 是 `frozen.json`（`frozen` 暂停着的看门狗、`seen` 找到了没动的，
  每项 `pid`、`start`、`cmd`、`cwd`、`why`；`seen` 里确定的另有 `locks`：它平时持着的文件锁，`/proc/locks` 的 `主:次:inode`；第一份是要卡这段里取的（保活被拉起时，或保活已被 worker 停着时找到的）另有 `locks_t`，那一刻的 epoch 秒；`frozen` 里的不带，#38），见 [worker.md「保活」](worker.md#保活)。
  `lan_off` 为本机不在内网（这时沿用上一轮的 `status`）；借来的主机带 `borrow`（同上）。
- 顶层 `lan`（`lan.check` 的结果，总是有）、`wake`（给 `labmon wait` 的全局消息 `[{key, msg, projects, host}]`；作废与被挤掉的 `void:` 另带 `job: [项目, 任务]`（`overview._voided`，`labmon wait --job` 按它认等的任务被作废，#135）；页面上的改动 `records.told` 给的 key 是 `page:<what>:<项目>:<毫秒>`、不带 `host`，#121）、`sched`（调度卡；用量取哪一份 worker 状态的 `share` 见 `pure.pick_share`：有算力池的取池成员算的（只含池成员主机的用量，`pool_only` 为 true），没有的取池外主机算的（`pool_only` 为 false），#683；`use_sum` 是各项目全量用量（`share.use`）之和，`cuse_sum` 是各项目竞争期用量（`share.cuse`，旧 worker 兼容回退 `share.use`）之和，`contended` 为此刻是否处于多人竞争态（#797）；`projects[]` 的 `person` 是项目算在谁名下、`pk` 是 `sched.json` 里的人员键，看板上没有的项目两者为 null，`puse` 是同一个 `pk` 名下各项目的竞争期用量合计（取完整的 `share.cuse`，含已归档的项目；与 worker 的 `person_use` 同一口径），`pw` 是该人员当前生效的算力池调度权重（未配为 `1`，跨多池时按在线 GPU 数加权折算，#455），#23；普通用户视图经 `users.view`（`_clean_sched`）仅保留本人项目并附全站活跃人数 `people_n`、存在自定义全量人员权重时的纯匿名总权重分母 `people_w`，以及竞争期活跃人数 `cpeople_n` 与竞争期活跃总权重 `cpeople_w`（仅统计 `puse > 0.005` 或当前 `contended` 态在跑/排队的人员），绝不下发他人项目条目，#441/#455/#832）、`occ`（各卡及非占位纯 CPU 任务被谁占着；纯 CPU 项 `g` 为 `[]`，#207）、`fleet`、`disk`（共享盘，`disk.update`：其中 `ours` 是自己目录下的各单位 `dirs[]`（`u`、`name`、`b`、`t`、`p` 项目、`d24`、`d7`、`n`、`m`、`top`）与按项目的汇总 `projects{项目: {roots, b, d24, d7, pending, burst, gone, jobs}}`，项目快照的 `storage` 由它来，#53）、`projects`（各项目看板的摘要）。
  `sched.projects[]` 的 `focus`、`paused` 是 null 或 `{until（epoch 秒，null 为无期限）, hosts}`：`hosts` 为 null 是项目级的（主机清单 `[sched.focus]`、`[sched.pause]`，所有主机），否则是只在这几台单独下的（`--host`），`until` 取最晚的（#96）。项目级的暂停另带 `by`：谁下的（主机清单 `[sched.pause_by]`，`config.pause_by`；没记的为 null，当管理员下的，#16），只在几台单独下的暂停的 `by` 是 `{主机: 谁下的}`（不算 `once`，没记的为 null，#27）。
  `hosts[].status.overrides[]` 里项目级的暂停、优先带 `global: true`（worker 从 `sched.json` 接上的，每台都有一份），`once: true` 的是不带 `--host` 的 `pause --now` 给各台下的“只停一次”：停完照样挡着，全局暂停送到就删（最多 30 分钟）。经看板带 `--host` 下的暂停、优先另带 `by`：谁下的（看板账号名；没有的当管理员下的，#27）；普通用户看到的快照经 `users._clean_host` 仅保留主机级指令与本人项目指令，非本人项目的 `pause`/`focus` 指令彻底过滤（#442）。
- 顶层 `pool`（`pool.tick`，未配置 `[pools.<id>]` 时为 null；普通用户经 `pool.summary` 投影，非池成员为 null，#212）：
  `{error? 配置校验报错字符串, pools [{id 池 id, host_id 池入口（pool 或 pool:<id>）, label, exclusive 是否独占（缺省 true）, members? 成员账号列表（普通成员视图剥离）, member_weights {账号: 权重}（仅含非 1 项，本池普通成员只读可见，#455）, shares [{user, name, weight, pct, admin}]（按成员展开的调度份额分布，本池普通成员只读可见，#455）, hosts [{id, label, online, returned, drain, deadline, gpus, free_gpus, running, queued, lease_end}], online, total, gpus, free_gpus, running, queued, queue {lists 共享清单几条（没空、没休眠的）, claims {池内主机: 认领着几行}, aid? {n 台, rows 行} 同共享盘借来的主机认领着的（#671，没有不写）, backlog 还没认领的积压行数}（#581、#671 PR4a；`pool.queue_text` 与页面 `poolQueueText` 同一说法）}]}`；同时 `overview._to_worker` 按主机所属池自动随 `sched.json` 下发所属池标识 `pool`（池外机省略，#498）、池成员主机 `pool_hosts`（份额只算它们的，#683）与短哈希键 `person_weight`（池外或均分池不下发），worker 状态 `share` 含全量项目用量 `use`、竞争期人层用量 `cuse`、是否处于竞争态 `contended`、本机排队要非占位 GPU 卡的项目表 `wait` 及 5 元组在跑列表 `run`（`[proj, cards, t0, end_eff, c_spans]`，#797），`share.person_weight` 仅在非空时附带且对普通用户剥离（#455），池成员的 `share` 另带 `pool`（这份 `use`/`cuse` 只含池成员主机的用量，#683）。
  共有池运行时状态存在 `overview/pool.json`（`{t, down_state}`，仅主租约写入：`down_state` 经 `health.link_step(..., down_s=POOL_DOWN_S)` 维护各池主机与没归还的直接借来主机（可能认领共享清单的行，#671）连续失联状态。
- 顶层 `regs` 是登记的全局视图（`overview._regs`，项目「管理」抽屉用，[workbench.md「项目的管理抽屉」](workbench.md#项目的管理抽屉)）：各主机目录下登记的清单，每台一项
  `{host, label, state active|pool|returned|unlisted（在用、共有算力池（host 为 pool 或 pool:<id>，#24、#212：共享队列 `shared/` 的登记带 `shared: "<池id>"`，同盘域的带 `shared: "domain"`）、主机清单里已归还、主机清单里已没有）, returned 归还时刻（epoch 秒，没有为 null）, home 所在 worker_home, standalone 是否独立主机（#114；前端 regTo / adoptSrc 据此禁止跨独立机搬登记）, t 读到的时刻（在用的是那份状态的 t）,
  stale 这一轮没读到、沿用上一轮的, queues [{root, jobs, project, stop, gpus}] 或 null（在用主机这轮既没状态、也没读到文件，上一轮也没有）}`；
  在用主机那项另带 `pool`（`platform_pool`）与 `prev`（上一台：同一个池里最近归还的自用主机的 id，`fleetboot.last_mine`，没有为 null；接上卡排序用，#95）；
  在用主机的 `queues` 取状态里的，另带 `empty`、`sleeping` 与 `added_t`（登记时刻，epoch 秒，优先取 `reg.json` 写下的 `added_t`，旧文件回退解析 `added`）；其余取登记文件，另带 `added`（登记时刻的文字，保持旧版兼容）、`added_t`（优先取 `reg.json` 里的整型 epoch `added_t`，旧文件回退登记文件的修改时刻 epoch 秒；读不到为 null）与 `key`（登记键，文件名去掉 `.json`）。在用的在前（照主机清单顺序），再是算力池、已归还的（归还晚的在前）、主机清单里没有的。
- `projects[]` 是各项目看板的摘要（`serve.Overview.proj_info` 给什么带什么，只去掉写 `eta.json` 用的 `running`）：`id`、`title`、`alerts`、`alert_msgs`、`generated`、`no_work_since`、`markers`、`quiet`（项目快照的，见上）、`groups`（计划项的进度：`[{id, label, color, auto 自动归出来的, total, done, failed, running, queued}]`，取项目快照的）、`ungrouped`（没归进任何组的任务数，占位任务不算）；`lanes[]` 是 `{host, root, queue, label, unfinished, run 在跑几个, returned}`（项目探针没读到的车道 `unfinished`、`run` 为 null）；
  `cfg` 是项目配置的摘要（`serve.Overview.cfg_info`）：`{path 看板上的配置（登记目录里的 monitor.toml）, out_dir 输出目录（登记目录的 out/）, title, interval, interval_fixed（服务启动参数定了采集间隔）, refresh, hide_done_hours, groups [{id, label, color}], auto_groups,
  markers [{date 原文, label, ts load 解析好的时刻（页面按它填日期框）}], alerts {gpu_idle_util, gpu_idle_min, stale_min, log_silent_min}, spec, stale}`（管理抽屉的「项目配置」节按它画控件，#122、#133）；
  `stale` 是数据过期的实际门槛（`config.stale_limit`，#141）：`{s 按已保存的配置算好的秒数, runs 至少等几次采集, pad 再加的余量（秒）, iv 门槛用的采集间隔（monitor.toml 的；服务用 --interval 定死时与 interval 不同）}`；
  `spec` 是能改的项的说法与范围（`config.cfg_spec`）：`{键: {name, unit, lo, hi, int, dft 缺省}}`，另有 `title.max`、`label: {name, max}`（计划项与里程碑名字的最多字数）。
  `POST /project/config` 出错时回 409 `{error, field}`，`field` 是出错的那一项（顶层键、告警键、`groups`、`markers`，说不出的不带）。
  `archive_block` 是能不能归档（`projects.archive_block`）：null 能，否则一句原因（管理抽屉照它置灰、写原因）。
- 顶层 `archived[]` 是已归档的项目（状态目录 `overview/projects.json`，新的在前，[workbench.md「项目的归档、恢复与永久删除」](workbench.md#项目的归档恢复与永久删除)）：
  `{id, title, t 归档时刻（epoch 秒）, revision 本次归档标识（旧条目没有）, by 谁做的（「看板页面上」「用命令行」，#121 之前归档的没有）, regs 归档时移除的登记 [{host, root, jobs}], skipped 没动的说明（没有能代办的在用主机、登记没读到）}`。
  `fleet.holders[]` 是按人的近 30 天统计（`frac`、`h` 里主人借给别人的时段是 `lent`；`borrowed [{id, from, h}]`、`lent [{id, to, h}]`），`fleet.mine[]` 与 `servers[]` 字段同名（`strip`、`s7`、`s30`、`last`、`error`、`down`、`since`、`started`、`public`、`guard`（`status: "worker"`），`sample` 与探针的同形，见 `fleet.from_worker`；另有平台操作口径的 `state`、`work`；
  `lw` 同主机项的：组内服务器取探针的根盘 `sample.root` 与扫出的路径（`fleet.server_lw`），自用主机取主机项的，[fleet.md「本地盘」](fleet.md#本地盘)），`servers[].borrow.by` 是借的人（[fleet.md「使用记录」](fleet.md#使用记录)）。
- 顶层 `hostcheck` 是看板服务所在机的体检（`hostcheck.view`，#166，[workbench.md「看板服务所在机的体检」](workbench.md#看板服务所在机的体检)），不是 WSL 时为 null：
  `{t 体检时刻（null 是还没体检过）, name 计算机名, role（primary 主 / standby 备用，取服务租约 lease.view；没跑过租约 null）, boot 开机时刻, reboot 待重启从何时起（不待重启 null）, pause_until 暂停更新到期（没暂停 null）,
  au {manual 是不是通知后手动装, text}, updates {list [{id, title, kb, sec 安全更新, driver, since 第一次看到}]（读不出 null）, src task|search, at 结果是何时的, checked, err},
  win_mem {free, total, since 低于门槛从何时起}, wsl_mem {avail, total, since}（MiB）, oom {n 近 24 小时几次, last}, rss 服务进程 MiB, tunnel {state active|down|none|unknown, since, unit},
  err {win?, wsl?}, warn {key: 提醒原文}, lim 门槛（`hostcheck.LIM`）, day [起, 止) 点, tick, upd_every（秒）, maint 计划维护到何时（`maint.until`，不在维护 null，#165）}`。时刻都是 epoch 秒。
- 顶层 `server` 是服务租约（`lease.view`，#163，[deploy.md「主与备用（服务租约）」](deploy.md#主与备用服务租约)），没跑过租约为 null：
  `{role primary|standby, id 这台看板服务, since 当前角色从何时起, holder 别人持有时是谁, renew 那份租约最后续约, until 最晚何时这台能接管, bad 租约文件写坏了的原因, home 哪个 worker_home, say 备用时页面横幅那句}`（时刻换成本机时钟，epoch 秒）。
  备用时不写快照：`/` 与 `/overview.json` 现填此刻的 `server`（`serve.live_snapshot`）。
- 下面的 `POST` 都要带 `Content-Type: application/json`（没请求体的也带，请求体写 `{}`），否则 415；带了 `Sec-Fetch-Site` 的只认 `same-origin`、`none`，别的 403；
  所有请求的 `Host` 不认的 403（[workbench.md「防跨站请求」](workbench.md#防跨站请求)，#158）。都要登录，各路由要的权限见 [api.md](api.md#路由要的权限)（#160）。
- `POST /collect` 与 `POST /p/<id>/collect`：先读 JSON 对象（也可发空请求体），格式不对回 400。立即采集返回新快照；离上一轮不到 10 秒的不采，返回现有快照并带 `"cached": true`。
- `POST /project/archive|restore`（`project` 作用域）：`{"project"}`；归档、恢复一个项目（`projects.archive`、`restore`），做完当场对齐看板服务里的项目；成功 `{"msg"}`，不能做、没做完 409 `{"error"}`，归档的项目不在服务里 404。
  恢复给那个项目的实验会话一条消息（`records.tell`）。
- `POST /project/delete`（管理员、`admin` 作用域）：`{"project", "revision"}`。确认值取自当前归档条目，旧条目用 `t` 的字符串。成功返回 `{"msg"}`，有活动依赖或归档批次变化返回 409。
- `POST /project/config`（`project` 作用域，#122）：`{"project", "set": {title?, interval?, refresh?, hide_done_hours?, auto_groups?, alerts?: {gpu_idle_util?, gpu_idle_min?, stale_min?, log_silent_min?}, groups?: [{id, label, color?, auto?}]（整组、按新顺序，写明的 id 要正好是现有的；带 `auto: true` 与 `color` 的是自动归出的组，写成新的 `[[groups]]`：`id`、`prefix` 都是它的前缀，#150）, markers?: [{date, label}]（整组换掉）}}`。
  `projects.set_config` 写回看板上的 monitor.toml（登记目录里那份，与推在同一把锁里；`config.set_project` 只动相关行，按 `config.load` 校验后原子写入），当场重读这个项目的配置；改了的记一条 `config` 记录（带 `project`）、给实验会话一条消息（`records.tell` 的 `config`）。
  成功 `{"msg"}`（什么都没变是“没有改动”，不写不发），取值不对、校验不过 409 `{"error"}`，项目不在服务里 404，没给 `set` 400。
- `GET /api/project/<id>/config`（`read`）、`PUT /api/project/<id>/config`（`project`，带 `If-Match`）：取、推看板上的项目配置（#161），见 [api.md「项目配置」](api.md#项目配置)。
- `POST /reg/move|rm`（`project` 作用域，本机不在内网 409，#95，#121 按主机成批）：move `{"to", "items": [{"host", "root", "jobs", "project", "stop"}]}` 逐条在 `to` 上 `worker add`（不带 `--gpus`）；
  rm `{"host", "home", "project", "items": [{"root", "jobs"}]}` 逐条 `worker rm`（已不在用的主机经 `workerctl.via` 代办，`home` 给主机清单里已没有的那台的 worker_home），有一条在这台上有任务在跑就整批拒绝。
  每条记一条 `config` 记录，做成的按项目给实验会话一条消息（`records.tell`）；成功 `{"msg"}`，失败 409 `{"error"}`（中途失败的带已做了几条）。
- `POST /sched/weight|focus|unfocus|pause|resume`（`project` 作用域，`weight` 只给管理员，`focus`、`unfocus`、`pause`、`resume` 向项目主人与管理员开放，#16、#535）：都只改主机清单的 `[sched]`（权重、`[sched.focus]`、`[sched.pause]`；暂停同时记谁下的 `[sched.pause_by]`），不连服务器；成功 `{"msg"}`，失败 409 `{"error"}`。
  普通用户只能加、改、撤自己下的暂停：已有管理员（或没记是谁）下的、还没到期的暂停时 403（`users.need_pause`）。
  暂停、恢复给那个项目的实验会话一条消息（`records.tell`；权重、优先不给）。

状态目录里与它相关的文件：

| 文件 | 内容 |
|---|---|
| `labmon.db`（状态根目录，权限 `600`，#511） | 服务端内置 SQLite（WAL 模式）混合存储库（`labmon/store.py`，零第三方依赖，运行环境需 SQLite ≥ 3.24 以支持 WAL 与 UPSERT），统一承载 4 张高频追加/多维查询热表与元数据表 `store_meta`（每表单调递增版本计数供响应缓存失效，及旧 JSONL 一次性迁移凭证）：<br>• **`events` + `event_hosts`**：看板事件与审计记录（一年，替代旧 `overview/events.jsonl`）；`events(id, t, kind, host, has_hosts, project, target, who, report_id, to_user, payload)` 与多机索引表 `event_hosts(host, t, event_id FK ON DELETE CASCADE)`，建有 `(t DESC, id DESC)`、`(kind, t DESC, id DESC)`、`(project, t DESC, id DESC)`、`(host, t DESC, id DESC)`、`(who, t DESC, id DESC)`、`report_id` / `to_user` / 全局 `override` 部分索引及 `event_hosts(host, t DESC, event_id DESC)`；不落盘固化派生分类列 `cat`，按分类查询时依据当前 `records.EVENT_KINDS` 动态翻译为 `kind IN / NOT IN` 命中 `(kind, t DESC, id DESC)` 索引；`relaunch`（自动拉起 worker）事件的 `detail` 是命令输出，只给管理员（普通用户的记录与项目 `events.json` 去掉它，搜索也不搜它：`records.RAW_DETAIL_KINDS`、`users.event_view`）；`worker_slow`（worker 进程在、这一轮慢，没有替换，每次慢一条）的 `detail` 只有 worker 写的那行各阶段耗时（没有就不带）；`container_new`（换了新容器）带 `started`（容器启动时刻，epoch 秒），项目页的重启标记只画带它的<br>• **`hostlog`**：worker 事件续存（30 天，替代旧 `overview/hostlog/<主机>.jsonl`，任务起止的不存）；`hostlog(id, host, t, kind, project, target, who, dedup, payload)` 具 `UNIQUE(host, dedup)` 唯一去重约束与 `(t DESC, host DESC, id DESC)`、`(host, t DESC, id DESC)`、`(kind, t DESC, host DESC, id DESC)`、`(project, t DESC, id DESC)` 索引<br>• **`usage`**：worker 与临时主机用量历史（30 天，替代旧 `overview/usage/<主机>.jsonl`）；`usage(id, host, s, t, n, p, root, queue, st, wait, u, ngpu, accel, timeout_inst, payload)` 具 `UNIQUE(host, s, n, root, queue)`（`None` 规范为空串防 NULL 重复）与 `(t DESC)`、`(host, t DESC)`、`(host, s DESC)`、`(p, t DESC)`、`(p, host, t DESC)`、`(queue, t DESC)` 复合索引；payload 保留完整字段 `{t, s, n, p, root, queue, g, gi, st, wait, u, ...}`，供时间线占用、调度卡平均等待、项目 24h 利用率 `gpu_mine`、失败尝试 `_attempts`、共享盘写入归因及临时主机用量统计共用<br>• **`history`**：各项目采样历史（按项目 `history_hours` 裁剪，替代旧 `projects/<id>/out/.labmon/history.jsonl`）；`history(id, project, host, t, ok, payload)` 建有 `(project, t ASC, id ASC)`、`(project, host, t DESC, id DESC)`、`(t DESC)` 索引；删除项目时自动清理对应 `history` 行并保留 `usage`/`events`<br>升级首次读写自动无损迁入旧 `events.jsonl`/`hostlog/*.jsonl`/`usage/*.jsonl`/`history.jsonl` 并将原文件原地改名为 `*.migrated`（不进冷备）；主看板持服务租约后第一轮另在后台一次迁完全部（含不再采集的项目，备用不迁，#641） |
| `overview/series/<主机>.jsonl` | 主机曲线（7 天，每分钟一行）：`{t, mem, lim, cpu, thr, nfs, busy, gpu [[已用, 总量, 此刻利用率, 吃满程度 m10]]}`；`thr`、`nfs`、`busy` 取状态的 `info.press`（11-08 前的行没有）；卡的第 4 项是 `gpu_busy` 的 `m10`（#51，11-17 前的行没有，主机页的利用率小曲线与 24 小时平均只用有它的行） |
| `overview/health.json` | 各主机的连通状态，只留 `fails`、`down`、`since`、`warned`、`started`、`miss`、`lease_end` 这几个键（`HEALTH_KEYS`），别的键不再写 |
| `overview/projects.json` | 已归档的项目 `{"archived": {id: {id, title, t, revision, by, regs, skipped}}}`（`projects.archive` 写、`restore` 和 `delete` 删；#161 之前归档的条目还带着 `config` 配置文件路径，不再读）；看板服务按它跳过与摘下项目，全局快照的 `archived[]` 取它 |
| `overview/hostcheck.json` | 看板服务所在机的体检状态（`hostcheck.tick` 写，#166）：上一轮读到的 `win`、`wsl`，`since`（各项从何时起）、`upd`（待装更新与各条第一次看到的 `seen`）、`oom`（计数与近 24 小时的增量）、`warn`、`sent`（各 key 推过的本地日期）、`err` |
| `overview/maint.json` | 计划维护（`labmon server maint`，#165）：`{until 到何时（epoch 秒；提前结束写 null）, by 谁开的, t 何时开的}`，到期自然失效；`/healthz` 的 `maint_until`、体检与全局快照的 `hostcheck.maint` 经 `maint.until` 读它 |
| `overview/borrow.json` | 借用的提醒与看板的记忆（`borrow.check` 写，字段见 `labmon/borrow.py` 头部） |
| `overview/tell.jsonl` | 页面上的改动给实验会话的消息（7 天，`records.tell` 写）：`{t, what（move、rm、restore、pause、resume、config、borrow（改借用约定，#127）；看板升级时的 upgrade）, project, msg}`；`records.told` 每轮并进全局快照的 `wake`（#121） |
| `overview/ephemeral/<主机>.json` | 临时主机状态（`labmon/ephemeral.py`，#213、#570、#576、#739、#740；绝不写进 `hosts.toml`）：`{host_id, label, project, instance_id, mode, state online\|down, phase provisioning\|staging\|running\|grace\|null, ttl_s, closing, released, release_reason, grace_until, handover_until, first_seen, last_seen, down_at, down_reason, lost_jobs, gpus, cpu_pct, cpu_count, mem, storage, jobs, pushed_by}`；离线满 7 天连同 `series/<主机>.jsonl` 自动清理，保留 SQLite `usage` 表中的 30 天用量历史 |
| `overview/ephemeral/users/<账号>.json` | 个人 Colab 额度与 Google Drive 状态（`labmon/ephemeral.py`，#281、#700、#712；仅本人可见，经 `users.view` 注入 `my_colab`）：`{balance, rate, active, updated, expire_at, last_ended_at, active_at, over_since, over_project, ledger, drive}`；其中 `drive` 为 `{remote, total_gb, used_gb, trash_gb, free_gb, at, scan?: {at, scope full\|labmon_only, projects {proj: gb}, shared {datasets, weights, envs, cache, tmp-transfer}, other_drive_gb, trashed_gb}, history?: [{t, used_gb, trash_gb, free_gb, total_gb}]}`（客户端本机门控缓存存在状态根目录 `colab_drive_cache.json`，只存脱敏汇总，绝不存私有路径或凭据） |
| `overview/agent/<主机>.json` | 出站 HTTPS Agent 主机最近同步落盘状态（`labmon/agent.py`，#402、#572）：`{host_id, last_sync, clock, status, status_sha, status_error, stopped, worker_alive（#599）, log, events, usage, regs, probe, probe_sha, probe_queue_shas, meta}`；`status_sha`/`probe_sha`/`probe_queue_shas` 用于两级内容哈希跳过与清单级增量合并校验（旧落盘缺失时读取现场补算）；纯心跳零变化时在 `HEARTBEAT_PERSIST_S = 45` 秒内跳过重盘重写并经进程内 `file_sig` 守卫叠加最新 `last_sync`/`clock`/`probe.t` |

状态根目录的 `server.json`（`lease.py`，#163，不进备份）：`{id 这台看板服务（机器名-随机串）, primary 本机标记（读不到租约时照它）, role, since, t, homes {worker_home: {holder, renew, ttl, now 共享盘此刻的时刻, at 本机读到的时刻, bad}}}`。
每个 `worker_home` 下的 `labmon_server.json` 是服务租约本身：`{holder 持有的看板服务 id（释放后为空串）, renew 最后续约（共享盘时钟的 epoch 秒）, ttl 秒}`，旁边 `labmon_server.json.lock` 是互斥用的锁（它的修改时刻就是读共享盘时钟用的）；worker 不读它们。

看板账号在状态根目录的 `users.json`（不在 `overview/` 下，权限 600；只有哈希，字段见 `labmon/users.py` 头部注释），账号改动记进 SQLite `events` 表的 `account` 类（「配置改动」）。
项目摘要的 `owner` 是项目主人的账号名。普通用户的全局快照另有 `access: {own, hosts, pools}`，用于页面刷新项目、主机与共有算力池成员权限。普通用户经 `/overview.json` 只拿到自己项目的摘要及脱敏后的可见主机数据（`users._clean_host`：非本人 `running`/`external` 脱敏为 `other: true` 匿名资源占位，他人 `waiting`/`queues`/`todo`/`plan`/`share`/`storage`/`work_disk`/`done`/`overrides` 与 `log` 均裁剪，另带纯数字 `status.other_load` 与 `share.use_total` / `share.cuse_total` / `share.contended`），时间线 `occ` 经 `users.clean_occ` 脱敏（与 `/p/<id>/events.json` 共用，且 `events.json` 同步过滤 `colors`），共享盘仅含总盘概况与本人目录，服务器仅含本人持有项，算力池仅含所属池聚合与本人待放清单，并去掉 `notices`、`wake` 与 `hostcheck`（`users.view`，[api.md「普通用户看到的」](api.md#普通用户看到的)）。

worker 在共享盘上本机状态目录 `hosts/<主机>/press.jsonl` 每 5 分钟记一行主机压力：`{t, ms, ops, mib, busy, await, thr}`（共享盘每次读写 ms、每秒次数、MiB/s，本地盘忙 %、每次 ms，CPU 被限流 %；
这 5 分钟没有读写时 `ms` 为 null，计数归零的那项为 null），留 14 天；`io_base` 按它算共享盘慢的基线。看板不读它。

项目看板不再写 `out_dir/.labmon/durations.jsonl`（11-07 起）：失败的尝试取工作台的用量记录，已落盘的旧文件不再读，可以删。

自用的远端 SSH 主机 `[[hosts]]` 可用 `users = ["账号名"]` 保存普通用户的主机授权；缺省为空。`[server].ca_cert` 可选，指向随命令行安装脚本附带的 CA 公钥证书；`[server].ephemeral_urls` 可选（合法 `https://` URL 字符串列表，去尾斜杠、去重、拒绝控制字符/空白/逗号与凭据，#435），经 `GET /api/me` 下发给已登录客户端供 `labmon url` 自动拼接 Colab `LABMON_URL`。
`[[hosts]]` 还支持主机分类与独立主机隔离字段（#114，全部可选且向后兼容）：
- `platform_kind`：`scm`（SCM 平台）/ `other`（外平台租用，只做租期提醒、不做平台操作与预备续租）/ `none`（自有机器）；缺省按已有 `platform*` / `lease_*` 推断。
- `share`：`pool`（可入算力池）/ `borrow`（仅手动借用）/ `private`（仅自用）；SCM 共享集群主机缺省 `pool`，独立机与非 SCM 主机强制缺省 `private`。
- `standalone`：是否独立主机（不共享集群 `worker_home`），经 `config.home_key` 按 `("host", id, worker_home)` 严格隔离；独立主机缺省 `data_root = "~/.local/share/labmon/work"`、`local_dir = "<data_root>/.tmp"`、`disk_warn_gb = 20`、`disk_stop_gb = 10`（可设 `0` 关闭）、可选 `disk_quota_gb`、`allow_outside_root = false`（默认拒绝登记 `<data_root>/projects/` 之外的目录；私有个人独立主机可由本人或管理员经 `labmon host edit --allow-outside-root` 或网页外部主机抽屉开启，公共多人共享主机默认关闭且仅管理员可配；开启后仍拦截敏感系统目录，且 `labmon queue new` 在外部原地目录建清单时自动将 `QUEUE_STATE`/`QUEUE_LOGS` 外置至 `<data_root>/runs/<project>/<slug>/{state,logs}`，#422）、可选 `allow_shared_gpu = false`（检测到外部活跃占卡时默认整卡暂停放新任务；设为 `true` 时随 `sched.json` 免重启即时切换为按剩余显存共享调度）。
- `lease_until`：带年份的绝对到期时刻（外平台租机用，`health.lease_end` 优先取它）。
- `owner`（可选外部机归属账号）与 `ssh_key`（`"managed" | "system"`，缺省 `"system"`；`"managed"` 走 `LABMON_SECRETS/ssh_keys/<owner>/<host_id>` 专用 Ed25519 私钥，强制 `IdentitiesOnly=yes` 与按机 `ControlPath`/独立 `known_hosts`，私钥不进状态根与冷备包）。
全局快照 `hosts[]` 每项另带 `platform_kind`、`share`、`standalone`、`host_kind`（`"public" | "personal" | "owner_shared"`）、`shared_count`；`GET /api/hosts` 另带分类字段、`ssh_key_mode` / `ssh_key_fp`（仅管理人可见，绝不返回私钥路径或原文）以及管理人脱敏活动计数 `user_activity: {账号: {running, queued, queues}}`（仅管理人可见独立机附带，#481）。

看板手机推送配置统一保存在看板服务那台机器的 `~/.config/labmon/notify.d/<账号>.toml`（600，账号名小写，唯一配置源，#405），由「我的账号 → 推送」保存和试推，不进冷备。

## 项目登记（#161）

看板上的项目登记在状态根的 `projects/` 下（`labmon/projects.py`；行为见 [workbench.md「项目登记与配置」](workbench.md#项目登记与配置)）：

| 文件 | 内容 |
|---|---|
| `projects/<id>/monitor.toml` | 项目配置，以这份为准；版本号是文本的 SHA-256 前 16 位（`projects.ver_of`） |
| `projects/<id>/files/<位置>` | done_when 指的文件：monitor.toml 里写的相对路径原样用，绝对路径、`~` 开头、带 `..` 的放 `_abs/<哈希>-<文件名>`（`config.done_key`） |
| `projects/<id>/out/` | 输出目录：`snapshot.json`、`index.html`、`.labmon/`（`state.json`、`reg_lanes.json`、`wait_state.json` 等；采样历史已迁入状态根 `labmon.db` 的 `history` 表，旧 `history.jsonl` 首次采集自动迁入并归档为 `history.jsonl.migrated`） |
| `projects/<id>/meta.json` | `{since 登记时刻, owner 项目主人, by 怎么登记的}`。第一次经接口推时取推送的账号。管理员可改主人；为空、账号不存在时由管理员管理。 |
| `projects/registry.lock` | 登记目录读改写的跨进程锁（推与页面上改共用） |

项目目录里另有 `.labmon/<配置文件名>.sync.json`（`projsync.mark` 写；同一目录里可以有几个项目的配置，各一个文件）：`{id, ver 上次同步时的版本, t}`；`.labmon/.gitignore` 只写 `*`；`pull` 时本地没同步的改动存成 `.labmon/<配置文件名>.mine`。


看板账号库的令牌条目可带 `client_commit`（最近报告的完整客户端提交号）和 `client_seen`（该报告的 epoch 秒，整数）。旧令牌缺少这两项时照常使用。见 [客户端接口](api.md)。

### 问题报告

在状态根内置 SQLite `labmon.db` 的 `events` 表中记为 `kind=report`，沿用事件保留期。字段包括唯一 `report_id`、登录账号 `reporter`、提交时间 `t`、现象 `msg`、证据 `detail`，以及可选的报告分类 `report_kind`（`bug` / `friction` / `idea`，缺省为空以兼容历史记录）、项目 `project`、主机 `host`、发生时刻 `occurred`。管理员标定处置回执时，在同一 `events` 表追加一条 `kind=report_triage` 审计事件（归入 `board` 分类），字段包括 `report_id`、原报告人 `reporter`、处置状态 `status`（取值只在 `records.REPORT_TRIAGE` 定义：`accepted` / `fixed` / `deployed` / `closed` / `duplicate` / `out_of_scope` / `wontfix` / `need_info`，#657；#657 之前只有其中五种，原样可读）、处置人 `by`（自动推进的是调用接口的令牌所属管理员）、处置时间 `t`、审计摘要 `msg`，以及可选的一句话说明 `note`（≤200 字）与关联公开单号 `issue`（正整数）。查询记录时（`records.records`），系统经 `report_id` 索引（`store.latest_report_triage`）将每条报告的最新 `report_triage` 聚合挂载为对应 `report` 记录的 `triage` 对象（`{status, by, t, note?, issue?}`）。权限隔离上，管理员可读全部报告原文与 `report_triage` 审计行；普通用户经 `users.visible` 仅可读本人提交的报告（严格限定 `reporter == who.name`，不经主机/项目关联）及其聚合后的 `triage` 回执，绝不返回他人报告或 `report_triage` 审计行。`fixed` 与 `deployed` 由 `records.advance_reports` 自动追加（总控等待按已关闭单号、部署脚本核对通过后，[api.md「问题报告」](api.md#问题报告)），不改旧行。总控本机在 `issue_watch-reports.json` 记已上报的编号。
