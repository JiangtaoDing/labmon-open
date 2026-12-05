# 告警逐条怎么办

[SKILL.md](SKILL.md)「跑和盯」的展开说明。触发条件与背景见 labmon 仓库 [docs/workbench.md「告警」](../../docs/workbench.md#告警)。

收到 `labmon wait` 退出（退出码 1）后，**先按原命令重新挂上 wait，再逐条处理以下告警**。严禁通过 kill 运行中任务、修改任务名或更换 tag 来规避问题；通用处置原则是查明原因或上报 report。

> **同键去重与当次闭环**：`labmon wait` 按告警键去重，同一键在去重窗口内不会因数值或收益变化再次退出唤醒（例如同目标/同原清单/同第一行的 `rebalance:` 收益扩大，或同 `tag` 的 `cpu_high:`）。收到退出码 1 时**必须当次核实并闭环处置**——按对应条目执行挪动、调整 `cpus=` 等操作，或向用户说明不采纳的理由并记下待办，切勿跳过指望下次再提醒。

## 看板页面上的改动

- `page:…`：维护者在看板修改了项目状态。
  - `move`（迁移登记）：将新清单登记到指定主机。
  - `rm` / `restore`：移除了登记或恢复了项目，若需要再跑才重新 `worker add`。
  - `pause`：等待恢复，不随意改动清单。
  - `config`：看板更新了 `monitor.toml`，wait 会自动拉取同步至本地，随项目提交即可，不得回滚。
- `sync_conflict:…`：本地与看板两端均修改了 `monitor.toml`。执行 `labmon project pull -c monitor.toml` 拉回看板配置（本地暂存至 `.labmon/monitor.toml.mine`），重新合并修改后 wait 会自动推送。
- `sync_error:…`：本地 `monitor.toml` 语法错误导致推送失败，按报错修复即可。

## 任务

- `failed:<任务>`：执行 `labmon status` 查看退出码、错误日志位置与日志末尾；若确认是 OOM 被杀（提示中含“同类下次估计抬高”），worker 已自动调整估计值，直接执行 `labmon queue retry <主机|pool> <清单> --project <id> --job <名称>`（或 `--all-failed`）重跑即可，无需手动修改 `vram=` 或更换 tag。若任务在主机续租或换新容器后因缺少 `$LABMON_CACHE` 预热文件/环境而秒挂，说明下游只写了 `after=` 漏写 `needs=` 或未做幂等检查重建——按 [lists.md](lists.md#文件放哪) 补齐 `needs=`（或命令开头幂等重建），再用 `labmon queue retry` 重跑失败任务（如需重跑已完成前置则按需处理前置）。若代码已修复内存/显存泄漏或大幅瘦身、但旧历史尖峰或 OOM 下限仍卡死队首无法先跑出 3 次低峰触发自动滑出，**严禁改名或换 tag 绕开**，请执行 `labmon worker reset-hist <主机|pool|all> --project <id> [--tag <tag>] [--name <任务名或前缀>]`（`--tag` 与 `--name` 至少指定一个）写入时间戳水印，使旧峰值与 OOM 下限在下一轮失效（不删 `usage.jsonl`，不影响时间线、公平份额与时长统计）。
- `cpu_low:<来源>:<类>`：任务跑满分配核数但 GPU 利用率低（核给少了）。将清单中尚未开跑的同类任务调整为建议的 `cpus=`（不得超过单机配额），确保程序根据环境变量 `$LABMON_CPUS` 设定线程与 DataLoader 进程数。若任务因确定性等原因需锁单线程，可在队列 `.env` 或命令行显式设置 `OMP_NUM_THREADS=1`（或历史已验证加核仍未吃核），worker 会自动抑制 `cpu_low`。
- `cpu_high:<来源>:<类>`：清单声明的 `cpus=` 远大于实测峰值。运行满 3 次后 worker 会自动按实测记账，**无需修改清单**；若需立刻释放核配额可调小未开跑任务的 `cpus=`。“前段 GPU 训练 + 后段纯 CPU 汇总/核验”的一条命令**不必拆行**：用卡进程退出满 3 分钟后 worker 自动让出显存（[SKILL.md「写清单要点」](SKILL.md#写清单要点)）；仅当后段需要独立重试，或 CPU 配额要另算时，才拆成两行用 `after=` 串起（后段写 `gpus=0 vram=0`）。
- `noprogress:<任务>:…`：运行超时且一直没有有效进度更新（未输出 `PROGRESS k/N` 或仅停在 `0/1` / `0/N` 未推进到 `k > 0`）；若同时严重超估时且日志连续静默满 `1h / 2h / 4h / 8h`，会按阶梯后缀（`:1h` 等）再次唤醒 `labmon wait`。通过 `labmon status` 确认日志与 CPU 是否活跃：仍在推进则切勿终止，给未开跑的脚本按 [lists.md](lists.md#进度行必须) 补齐随真实 epoch/step 推进的 `PROGRESS k/N`（严禁用外层 shell `PROGRESS 0/1` / `1/1` 假壳应付）；若确认卡死且不再推进，可用 `labmon queue kill` 受控终止并排查，避免继续阻塞依赖或同批等待。
- `log_silent:<任务>:…`：日志长期无更新（超过配置门槛后按 `1h / 2h / 4h / 8h` 阶梯升级唤醒）。检查是否卡死：若确认卡死可用 `labmon queue kill` 受控终止；若属于阶段性静默，补齐进度行或在项目配置调大 `log_silent_min`。
- `void:…`：独占任务被打扰作废或被借用方挤掉，worker 已自动重新排队，无需手动删 `.failed`。

## 车道与队首

- `gpu_idle:<主机>:…`：检查车道是否有任务因暂停、依赖或缺少任务而空置。
- `lock_dead:<车道>:…`：worker 进程丢失（通常为容器重启）。执行 `labmon records --host <主机>` 核实，必要时请用户执行 `labmon worker start <主机>` 重新拉起。
- `cpu:<车道>`：队首因 CPU 核配额不足受阻满 10 分钟。若提示“记账比实测多”，等待系统自动回收实测值；若因主机配额不足，减小清单 `cpus=` 或更换主机，严禁改填 `cpus=0` 或绕过 labmon 直接起进程。
- `dep:<车道>:…`：依赖任务未就绪。若前置失败，修复后用 `labmon queue retry` 重跑前置任务；若依赖成环或名称写错，修正清单中的 `after=` 配置。
- `state_dir_dup:<状态目录>`：同一项目下有两条及以上不同活跃清单车道共用同一个 `QUEUE_STATE` 状态目录（如历史遗留或登记后手动修改 `.env`），会导致 `current` 与 `.done` 互相覆盖、车道进度与状态重复/错乱。按告警列出的冲突车道核对分工：多余登记用 `labmon worker rm` 摘除；若确需保留多条车道，为新清单旁 `.env` 配置独立的 `QUEUE_STATE`（与 `QUEUE_LOGS`）后重新 `labmon worker add`。
- 推演提示“排不上/推不出开始时间”：根据提示调整资源参数或更换可用主机，禁止干扰其他项目任务。

## 主机

- `ssh_fail:<主机>`：看板连不上该主机（超时约 2.5 分钟）。查 `labmon records` 是否处于重启或续租；切勿频繁执行裸 ssh 命令（避免触发限流）；若持续失联交由用户处理。
- `drain:<主机>:…`：主机处于排空状态，新任务不放行。等待续租或归还完成；若需紧急运行，将清单搬迁至其他正常主机。
- `renew_ready:<主机>:<时刻>`：该主机续租已完成且预备/排空已解除、worker 恢复可用。先重挂 wait，随后可恢复向该主机安排任务或迁回清单（无需再等待排空结束）。
- `disk_low:<主机>:<挂载点>`：磁盘余量偏低或独立主机触发 `disk_gate` 磁盘闸门（默认预警 `20 GiB`、停止线 `10 GiB` + `2 GiB` 滞回，触发后暂停放行新任务但不杀在跑任务）。
  1. 执行 `labmon disk` 查明占用来源与 14 天闲置可回收目录（严禁跑 du/find 遍历）；
  2. 先执行 `labmon worker clean <主机> [--project <id>]` 预览自管缓存（`.tmp/{cache,jobs}`），确认后加 `--yes` 清理；
  3. 若仍低于恢复线（停止线 + `2 GiB`）或接近软配额，向用户列出 `projects/` 下的大目录或可回收旧产物，经用户确认后手动清理；清理完成后闸门自动解除并恢复放行。
- `disk:<项目>`：共享盘近 24 小时增长过快。将中间缓存重定向到 `$LABMON_CACHE` 并声明 `needs=`，清理无用的临时 checkpoint。
- `bigwrite:<任务>:<时刻>`：单任务写共享盘超过 5 GiB。若写入的是中间特征或可重算数据，改为写入本地缓存。必须跨机中转的大体量数据，补 `after=<下游>` 清理收尾行，见 [lists.md](lists.md)「大体量共享盘中转」。
- `idle:<主机>:<检查>`：GPU 持续空闲且保活检查未通过。检查是否有阻塞任务未放行；确认 worker 状态；清理 `monitor.toml` 中过时的主机检查。
- `throttle:<主机>:<起点>`：容器 CPU 持续被限流。检查程序内部是否写死了超额线程数，修改为遵循 `$LABMON_CPUS`。
- `returned_unfinished:<车道>:…`：主机已归还平台但队列尚未跑完。将清单重新登记（`worker add`）至其他可用主机。

## 借来的主机

- `borrow:<主机>:<时刻>`：借卡成功，可向该机登记新清单文件；同一清单登记即为搬走。
- `borrow_cut:<车道>:…`：到期前无法完成的任务，自动移出放行队列。根据建议将这些任务迁移至其他主机，或请用户在看板延长借用。
- `borrow_due:<主机>:…`：借用即将到期，停止向该机追加任何任务。
- `borrow_back:<主机>:…`：对方正在占用资源，这部分不再放新任务。暂缓往这台提交新任务，在跑的照常跑完；借用到约定时间按 `borrow_due:` 归还。
- `borrow_done:<主机>:<时刻>`：借用已归还，将未完成任务迁移至自用主机。
- `pool_wait:<项目>:<车道>`：共有算力池中等待落机超过 2 小时。若带 `:nofit`（全池所有健康主机均放不下队首，立即触发）说明池内暂无满足硬件要求的卡，可先跑 `labmon worker status pool[:<id>]` 与 `labmon worker fit pool[:<id>] <目录> <清单> --list --project <id>` 核对各机余量与资源需求；有自用主机时可改挂至其他可用主机，**若名下无自用主机（纯算力池用户）**则按需调低资源配置（如 `vram=`/`ram=`/`cpus=` 或拆小批次）或联系管理员补充算力。

## 临时主机（Colab 等）

- `ephemeral_down:<主机>:<实例>`：推模式临时主机超过 TTL 无心跳离线，看板已将残留 `running` 任务结转为 `failed`。按告警中给出的 `artifact_dir` 检查云盘 checkpoint 完整性，在新实例挂载 Google Drive 后以 `--resume` 续跑（细则见 [colab.md](colab.md)）。
- `ephemeral_ttl_warn:<主机>:<实例>`：在线临时主机连续运行满 22h（距 24h 参考上限 ≤ 2h），或当前在跑任务按估算剩余时间明显将越过 24h 参考释放线。立即确认 checkpoint 已原子同步到 Google Drive、勿在该实例再开新任务并准备新开实例续跑（细则见 [colab.md](colab.md)）。
- `ephemeral_unmonitored:<账号>:<时刻>`：本人 Colab 活跃实例连续两次同步都多于看板在线临时主机，多出的在计费却没接上看板（常见是卡在进入 `labmon_ephemeral.py` 之前）。按各会话（`-s`）核对是哪台：本会话开的、训练还在跑就用 `labmon colab launch -s <会话> attach` 补挂（[colab.md](colab.md) 步骤 5）；卡住或不再需要的 `labmon colab stop -s <会话>` 止损；不是本会话开的先问用户。处理完 `labmon colab sync` 一次，告警即消失。
- `ephemeral_dup:<项目>:<任务>`：同一项目有两台以上在线临时实例同时上报相同 `job_id` 为 `running`，存在互写覆盖云盘产物风险。立即核对各实例分工并停掉多余的重复实例。
- `ephemeral_disk_low:<主机>:<路径>`：临时主机上报的云盘剩余空间低于 1 GiB。用 `labmon disk` 查看临时主机存储区，及时清理旧 checkpoint 或中间产物，避免写盘失败。

## 挪法建议

- `rebalance:<项目>:<目标>:<原主机>/<清单>/<第一行>`：系统推演出更优调度方案。
  1. 通过 `labmon status` 核对最新推演建议；若建议已消失则不处理。
  2. **优先使用 `labmon queue move` 执行挪行**：`labmon queue move --project <id> --from <原主机|pool|pool:<id>>:<原清单> --to <目标主机|pool|pool:<id>>:<目标清单> --job <任务名> [...] [--before <任务名>]`（锁内校验未跑、先写目标再删源绝不丢任务、且自动拦截带未完 `after=` 的逆序插前）。
  3. **先看目标是不是开了共享队列的算力池**（`labmon worker status pool[:<id>]` 的「调度方式」一行）：开了的话共享清单的行不出挪法建议（池内各台与同共享盘借来的卡逐行认领），这类建议只涉及池外主机上另登记的清单，不拆零碎清单；`par=N` 是全池合计，要多跑就调 `labmon queue par`（见 [SKILL.md「交给算力池」](SKILL.md#交给算力池)）。
  4. **池没开共享队列、或目标是普通主机时**：目标主机尚无相应环境清单（或建议“在同一台上多开一条车道”/“拆到算力池 `pool:<id>`”）时，优先按建议用 `labmon queue par <主机|pool[:<id>]> <清单> <N>` 调大并行数，或用 `labmon queue new <目标主机|pool[:<id>]> <新清单.txt> --env-from <原清单.txt> --project <id>` 一键新建并登记独立 `QUEUE_STATE` 清单，再用 `labmon queue move --to <目标主机|pool[:<id>]>:<新清单.txt>` 迁入未跑任务。建议写“多开 N 条车道”“同时跑 N 行”时，新清单按并行清单建（`queue new … --par N`，或登记后 `labmon queue par <主机> <新清单> N`），这几行一次摊开同时跑，不要拆成 N 条清单、也不要接在串行清单后面（[workbench.md「挪法建议」](../../docs/workbench.md#挪法建议)，#594）。池内单条长清单已在某机开跑而同池其他主机空闲时，看板会建议把未跑队尾拆成独立新清单投回 `pool:<id>`；目标属于独占共有池时，无论新建还是追加到已有池清单，**一律以 `pool` / `pool:<id>` 作为命令目标**（如 `--to pool:<id>:<清单>`），不要直接向独占池物理机下单。
  5. 涉及跨机拷贝大文件时综合权衡耗时；若决定不采纳，向用户说明原因。
- `rebalance:<项目>:room:<主机>`：相关主机算力未吃满，运行 `fit --list` 并将排队任务分散至空闲主机。
- `rebalance:<项目>:est`：队首缺失时长估计导致无法推演，补齐 `est_min=`。
- `no_work:<起点>`：项目队列全部跑完，无待办任务。

## 看板自身

- `collector_stale`：看板采集停止，通知维护者检查服务。
- `skill_updated`：命令行已自动更新且随包 skill 同步变更。先重挂 wait，再重新阅读更新所涉及的章节。
- `server_unreachable`：连接看板持续失败 1 小时。通知用户并立即重新挂起 wait（客户端会自动退避重试，恢复后报 `server_back`）。
- `server_back`：看板连接恢复。重挂 wait 后通过 `labmon status` 与 `labmon check` 补看断网期间的状态。
- `wait_dup:…`：已有其他会话持有 wait 等待；若需本会话接管，使用 `--take` 参数启动。
- `wait_gone:…`：项目有待办任务但无会话挂起 wait，及时重新挂起监听。
