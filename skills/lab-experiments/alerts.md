# 告警逐条怎么办

[SKILL.md](SKILL.md)「一套统一实验流程」的展开说明。触发条件与背景见 labmon 仓库 [docs/workbench.md「告警」](../../docs/workbench.md#告警)。

收到 `labmon wait` 退出（退出码 1）后，**先按原命令重新挂上 wait，再逐条处理以下告警**。严禁通过 kill 运行中任务、修改任务名或更换 tag 规避问题；通用处置原则是查明原因并闭环；凡属工具误报、参数/流程缺失或被迫手动绕过，处置完当次顺手补报 `labmon report`（见 [SKILL.md「主动提报」](SKILL.md#主动提报-labmon-问题与改进建议)）。

> **同键去重与当次闭环**：`labmon wait` 按告警键去重，同一键在去重窗口内不会因数值或收益变化再次退出唤醒（如同一清单的 `par:` 或同 `tag` 的 `cpu_high:`）。收到退出码 1 时**必须当次核实并闭环处置**，切勿跳过指望下次再提醒。

## 看板页面上的改动

- `page:…`：维护者在看板修改了项目状态。
  - `compute`：修改了项目「可用算力」范围，重跑 `labmon host list --project <id>` 核对可用算力。
  - `move`（迁移登记）：新清单登记到指定主机。
  - `rm` / `restore`：移除了登记或恢复了项目，需要再跑才重新 `worker add`。
  - `pause`：等待恢复，不随意改动清单。
  - `config`：看板更新了 `monitor.toml`，wait 自动拉回本地，随项目提交，不回滚。
- `sync_conflict:…`：本地与看板两端均修改了 `monitor.toml`。执行 `labmon project pull -c monitor.toml` 拉回看板配置（本地暂存 `.labmon/monitor.toml.mine`），重新合并后 wait 自动推送。
- `sync_error:…`：本地 `monitor.toml` 语法错误导致推送失败，按报错修复。

## 任务

- `failed:<任务>`：执行 `labmon status` 查看退出码、错误日志与尾行：
  - **OOM 被杀**（提示含“同类下次估计抬高”）：worker 已自动抬高估计，确认非程序错误后直接 `labmon queue retry <主机|pool> <清单> --project <id> --job <名>`（或 `--all-failed`）重跑，不改 `vram=` 或换 tag。
  - **续租/换容器后缺 `$LABMON_CACHE` 文件秒挂**：按 [lists.md](lists.md#文件放哪) 补齐 `needs=`（或命令开头幂等重建），再 `labmon queue retry`。
  - **代码已瘦身但被旧峰值/OOM 下限卡住队首**：严禁改名或换 tag，执行 `labmon worker reset-hist <主机|pool|all> --project <id> (--tag <tag> | --name <前缀> | --all-tags)` 写时间戳水印（项目整体切换规格/大模型时用 `--all-tags` 一键清全项目旧峰值，不删 `usage.jsonl`）。
  - **Colab 等临时实例失败**：留意提示中标注的产物落盘位置（Google Drive 释放后保留 vs 容器本地盘销毁即丢失），确认是否先保留/同步产物再释放。
- `cpu_low:<来源>:<类>`：跑满分配核数但 GPU 利用率低（核给少了）。调大未开跑同类任务的 `cpus=`（不超单机配额），确保代码读 `$LABMON_CPUS`；若需锁单线程，在 `.env` 或命令行显式设 `OMP_NUM_THREADS=1` 即可自动抑制。
- `cpu_high:<来源>:<类>`：声明 `cpus=` 远大于实测峰值。跑满 3 次自动按实测收敛，无需改清单；需立刻腾核可调小未开跑行的 `cpus=`。前段 GPU 训练 + 后段纯 CPU 汇总不必拆行（退出卡满 3 分钟自动让显存）。
- `noprogress:<任务>:…`：超估时且无有效进度推进（未打 `PROGRESS k/N` 或停在 `0/N`）；严重超时且日志静默满 `1h / 2h / 4h / 8h` 时按阶梯后缀再次唤醒。查 `labmon status`：仍在推进勿终止，给未开跑脚本补真实 `PROGRESS k/N`（严禁假壳）；确认卡死则 `labmon queue kill` 受控终止。
- `log_silent:<任务>:…`：日志长期无更新（超门槛后按 `1h / 2h / 4h / 8h` 阶梯升级）。确认卡死用 `labmon queue kill`；阶段性静默则补进度行或调大 `log_silent_min`。
- `void:…`：独占任务被打扰作废或被借用方挤掉，worker 已自动重新排队，不手删 `.failed`。

## 车道与队首

- `gpu_idle:<主机>:…`：检查车道是否因暂停、依赖或缺少任务空置。**按 CU 计费的 Colab 临时实例**会按速率收紧门槛（A100 / ≥ 10 CU/hr 5 分钟，L4 / ≥ 3 CU/hr 8 分钟，T4 10 分钟；准备/保修期豁免；显式打印行首 `PHASE postprocess` 的 CPU 收尾阶段享 20 分钟硬上限豁免，超时立即恢复告警，见 [colab.md](colab.md)）并同时推给用户且提示产物落盘位置；确认卡住或无需继续时，核对产物已落 Drive 后立即 `labmon colab stop -s <会话>` 释放止损。
- `lock_dead:<车道>:…`：worker 进程丢失（常为容器重启）。查 `labmon records --host <主机>`，必要时请用户或本人执行 `labmon worker start <主机>` 拉起。
- `cpu:<车道>`：队首因 CPU 核配额不足受阻满 10 分钟。提示“记账比实测多”时等自动回收；配额真不够则调小 `cpus=` 或换主机，严禁填 `cpus=0`。
- `dep:<车道>:…`：依赖未就绪。前置失败则修复后 `labmon queue retry`；成环或写错则修 `after=`。
- `state_dir_dup:<状态目录>`：同一项目两条活跃清单共用同一 `QUEUE_STATE`，多余登记用 `labmon worker rm` 摘除，或给新清单配独立 `QUEUE_STATE` / `QUEUE_LOGS` 后重新 `worker add`。
- 推演提示“排不上/推不出开始时间”：调整资源参数或换可用主机，不干扰其他项目。

## 主机（按事件归并后的统一告警键）

- `host_down:<主机>`（常驻 SSH / 仅出站 Agent 主机，只给用户，`labmon status` 照列）或 `host_down:<主机>:<实例>`（推模式临时实例运行中失联，同时唤醒会话与用户）：按通道处置：
  - **SSH 主机**：探针连败 ≥ 2 次且持续约 2.5 分钟。查 `labmon records` 是否重启/续租；严禁频繁裸 SSH（会触发限流）；持续失联交用户处理。
  - **仅出站 Agent 主机**：出站心跳超时。勿尝试裸 SSH；查 `labmon records` 或请用户检查目标机网络与 `labmon-agent` 服务。
  - **推模式临时实例（Colab 等）**：超 TTL 无心跳离线，残留 `running` 已结转 `failed`。按告警给出的 `artifact_dir` 与落盘位置标注核对云盘 checkpoint（若落在容器本地盘则已随实例丢失），在新实例挂载存储后以 `--resume` 续跑（[colab.md](colab.md)）。
- `host_expiring:<主机>:…`：主机临近到期或时长上限：
  - **借来的主机**（`host_expiring:<主机>:<借用起点>:<时刻>`）：借用到点或用户点了跑完就还，停止向该机追加任何任务。
  - **外租短租主机**（`host_expiring:<主机>:<6h|24h>:<到期时刻>`）：距到期 ≤ 24h / 6h。尽快回传并逐项核对产物，勿投跑不完的长任务，联系用户外平台续租并 `labmon host edit --until`（或退租后 `labmon host return`）。
  - **推模式临时实例**（`host_expiring:<主机>:<实例>`）：已连续运行满 22h（距 24h 上限 ≤ 2h）或在跑任务预计越线。立即确认 checkpoint 原子同步至 Google Drive、勿再开新任务并准备换新实例续跑。
- `host_cut:<车道>:<主机>:…`：借来主机或外租短租主机上，队首任务在截止前跑不完、不会放行。按建议把未跑完任务换到其他可用主机（或拆进同盘共享清单），或请用户延长约定/续租并更新到期时间。
- `drain:<主机>:…`：主机排空中，不放新任务。等续租/归还完成或将清单迁往他机。
- `renew_ready:<主机>:<时刻>`：续租完成且排空解除、worker 恢复可用。先重挂 wait，再恢复向该机排任务。
- `disk_low:<主机>:<路径>`：磁盘或云盘余量偏低，或本机盘触发 `disk_gate` 磁盘闸门（默认预警 `20 GiB`、停止线 `10 GiB` + `2 GiB` 滞回，停放新任务不杀在跑；推模式临时实例云盘低于 `1 GiB` 同样归并至此键）：
  1. 执行 `labmon disk` 查明占用来源与闲置可回收目录（严禁对共享盘或 Drive 跑 `du`/`find`）；
  2. 本机盘先 `labmon worker clean <主机> [--project <id>]` 预览自管缓存，确认后加 `--yes` 清理；云盘定向清旧 checkpoint 或无用归档；
  3. 仍低于恢复线或接近配额时，向用户列 `projects/` 大目录经确认后手动清理，清完闸门自动解除。
- `disk:<项目>`：共享盘近 24 小时增长过快。把中间缓存迁到 `$LABMON_CACHE` 并声明 `needs=`，清理无用临时 checkpoint。
- `bigwrite:<任务>:<时刻>`：单任务写共享盘超 5 GiB。可重算中间文件改写本地缓存；必须跨机中转的大体量数据补 `after=<下游>` 收尾清理行（[lists.md](lists.md#文件放哪)）。
- `idle:<主机>:<检查>`：GPU 持续空闲且 **GPU 空载保活**检查未通过。检查阻塞任务、确认 worker 状态、清理 `monitor.toml` 过时主机检查。
- `throttle:<主机>:<起点>`：容器 CPU 持续被限流。排查代码是否写死超额线程数，改为遵循 `$LABMON_CPUS`。
- `returned_unfinished:<车道>:…`：主机已归还但队列未跑完。将清单重新登记（`worker add`）至其他可用主机。

## 借用与临时实例专用告警

- `borrow:<主机>:<时刻>`：借卡成功，可登记新清单（同清单登记等于搬走，同盘共享清单自动代领）。
- `borrow_back:<主机>:…`：对方正在占用资源，这部分暂不放新任务，在跑的照常跑完。
- `borrow_done:<主机>:<时刻>`：借用已归还，将未完成任务迁至其他可用主机。
- `ephemeral_unmonitored:<账号>:<时刻>`：本人 Colab 活跃实例连两次同步都多于看板在线临时实例。核对各会话（`-s`）：本会话开的且在跑用 `labmon colab launch -s <会话> attach` 补挂；卡住或不用立即 `labmon colab stop -s <会话>` 止损；非本会话开的先问用户。处理完 `labmon colab sync` 一次告警即消。
- `colab_budget:<账号>:<short|low|short+low>`：CU 按当前速率或到期日撑不到在跑任务结束（`short`），或余额低于 20 CU（`low`）。让在跑任务先落 checkpoint 到 Drive，停止加任务，通知用户充值或停不急的实例（数字看 `labmon status`「Colab 额度」段），充值后 `labmon colab sync`。
- `ephemeral_dup:<项目>:<任务>`：两台以上在线临时实例同时上报相同 `job_id` 为 `running`，有互写覆盖风险，立即停掉多余实例。

## 并行与多台一起跑

- `dep_blocked:<项目>:<上游主机>:<上游任务>`：上游滞留在受阻车道，下游空等而其他可用主机空着。照告警命令把上游拆进同盘共享清单（`domain` 或 `pool[:<id>]`）让空机认领；上游很快恢复或跨机拷数据太贵时可不挪并向用户说明。
- `par:<项目>:<车道>:<当前 par>`：并行窗口已占满且领它的主机还能再放行。照告警命令 `labmon queue par` 调大并行数（真放行仍过加行门槛）。
- `no_work:<起点>`：项目队列全部跑完，无待办任务。

## 看板自身

- `collector_stale`：看板采集停止，通知维护者检查服务。
- `skill_updated`：客户端与随包 skill 已更新。先重挂 wait，再重读提示变更的章节。
- `server_unreachable`：连看板持续失败 1 小时。通知用户并立即重挂 wait（自动退避重试，恢复后报 `server_back`）。
- `server_back`：连接恢复。重挂 wait 后用 `labmon status` 与 `labmon check` 补看断网期间状态。
- `wait_dup:…`：已有其他会话持有 wait；确需接管加 `--take`。
- `wait_gone:…`：项目有待办但无会话挂 wait，及时重挂监听。
