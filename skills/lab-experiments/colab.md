# Colab 临时实例独有差异与 Drive 规范

[SKILL.md](SKILL.md)「看到某个标签时多做一步」中 `临时盘` / `限时计费` / `仅出站` / `推模式` 标签的展开。只写 **Colab 独有差异**；通用实验流程、进度行、环境变量 `$LABMON_PROJ` / `$LABMON_SHARED` 与告警处置见 [SKILL.md](SKILL.md)、[lists.md](lists.md)、[alerts.md](alerts.md)，接口字段见 [docs/api.md「推模式临时主机」](../../docs/api.md#推模式临时主机与个人-colab-额度213281)。

> **注意区分两种保活**：Colab 不使用集群 **GPU 空载保活**（`ka.sh`）。本文所说的 `labmon colab keepalive` 是**会话/连接保活**——每隔几分钟发一条短 exec 防止 Colab 判 kernel 闲置回收实例。

## Colab 独有红线

- **职责边界与凭据只在本机**：labmon 只负责调度监控、画时间线、唤醒 `labmon wait` 与展示个人 CU 摘要，不代抢卡、不管文件传输、不收 Google OAuth 凭据。主力模式 `labmon colab launch ... worker` 会用本机 `labmon login` 保存的 `~/.config/labmon/client.token` 自动向看板预换绑定单实例的短寿命 `agent_token`，长期 `client.token` 全程不离本机；若需走兜底 `attach` / Notebook `track()` 导出 `LABMON_TOKEN`，以及 rclone OAuth token，只放本机 `chmod 600` 文件、运行期临时环境变量或 Colab Secrets，不写进仓库、`monitor.toml`、日志或 Drive。
- **开卡前已登记、降级先问用户**：开卡前先 `labmon project push` 并确认本机已 `labmon login`（无需手动导出 `LABMON_TOKEN`）；目标规格无货是否降级（如 `A100` → `L4`）或回退实验室队列，先问用户并同步发 `labmon notify send`。
- **只用短 exec，不空烧 CU**：统一走 `labmon colab launch / keepalive / relay / stop`（`labmon` 全部 `colab` 封装调用均已带外层硬超时兜底），**勿在实验会话中裸跑无外层超时的上游 `colab exec` 命令**（更不用 `colab exec --timeout 0` 长连接）。每台队列结束带 `--unassign`（短跑带 `--unassign-delay`）；跑完、放弃或启动失败立刻 `labmon colab stop -s <会话>`；后台抢卡进程每会话最多一个，不用即停。
- **Drive 两层存储与单包中转**：训练读写在容器热盘 `/content/work/`；Drive 只放打包的数据集、权重、checkpoint 与最终产物，不放 `.git/`、碎文件与高频日志，不直接 mmap Drive FUSE 权重，不对 Drive 跑 `du` / `find`；多个小文件一律打单 `.tar` 经 Drive 中转。

## 1. 无头 CLI 工作流（`google-colab-cli` + 统一 worker）

> **默认一律走主力 `worker` 模式（已登录开箱即用，无需手动导出 `LABMON_TOKEN`）**：只要本机已完成 `labmon login`，直接运行 `labmon colab launch -s <会话> worker ...` 即可自动由本机预换单实例临时 `agent_token`（长期 `client.token` 不离本机、拉起失败自动撤销清理）并自动获取看板完整公网入口。**现有正在用 `colab relay` 兜底的项目，在 `labmon update` 更新客户端后，新开实例请直接切回主力 `labmon colab launch -s <会话> worker ...`**（原生支持多车道与统一 worker 队列），仅在确认看板无任何公网入口且远端无法回连时才退回 `colab relay` 兜底。

首选官方 `google-colab-cli`（`colab` 命令）搭配 `labmon colab launch worker`（临时出站 Agent 模式运行统一 `labmon/worker/`）；浏览器 Notebook 只作兜底（[附录 B](#附录-b浏览器-notebook-兜底接入)）：

0. **首次接入一次问清与准备**：
   - 未经用户同意绝不静默安装本机软件、写系统定时任务或触碰 OAuth 凭据。首次接入 Colab 时，在**一条消息**里一次问清用户（提问方式同 [SKILL.md](SKILL.md)「一次问清」：优先调用客户端可点击选择题工具，推荐项放第一位），**默认推荐顺带配齐** `google-colab-cli`、`rclone`（用于 Drive 免弹窗高速同步）与空闲 15 分钟定时 `labmon colab sync`（按当前系统配置定时刷新余额，见附录 A）。
   - 获用户一次性同意后，由实验会话按当前操作系统自动完成安装与定时任务配置，仅把浏览器 OAuth 登录/授权环节留给用户本人完成。

1. **查 CU / Drive 额度与抢卡**：
   - 运行 `labmon colab sync`（本机调 `colab usage`，配了 rclone 时顺带同步 Drive 额度），再看 `labmon status` 的「Colab 额度」段规划。
   - 目标规格无货时，可在本机起单个独立后台 Python 探测进程，固定每 30 秒先查 `colab usage`（`Active assignments = 0` 才试）再带超时跑 `colab new`；无货静默，分配成功打印 `ALLOCATED` 立即退出。用户取消或会话结束前必须终止该进程。
2. **多实例并发三层隔离**：同时开多台时，各自用独立的 `--config <会话状态文件.json>` + `-s <session>`、独立的 `--host-id`（单项目最多 5 台同时在线）、独立的任务名与 `--artifact-dir`。同一实例吃不满卡用清单 `# labmon: par=N`（或 `--par N` / `labmon queue par`），不拆假 `host_id`；见 `ephemeral_dup:` 立刻停多余实例。
3. **存储选型与落盘提示**：
   - 看板与 CLI 会按 `--artifact-dir` 自动标注产物落盘位置：**Google Drive（实例释放后保留）** vs **容器本地盘（实例销毁即丢失）**。

   | 场景 | 存储方式 | `--drive-root` | 释放方式 |
   |---|---|---|---|
   | 几小时内短跑、不跨 VM 续跑 | 仅热盘 `/content/work/`（0 弹窗） | 不写 | `--unassign-delay 300`，宽限期内 `colab download` 拉回后 `colab stop` |
   | 多实例并发、跨 VM 续跑、高价卡大产物 | **首选** rclone 运行期环境变量注入（0 弹窗） | 不写 | 结束后 `rclone copy` 回传再 `--unassign` |
   | 单台 VM 临时挂载 Drive | `colab drivemount` 挂 `/content/drive/MyDrive`（每台新 VM 需重新确认一次） | `/content/drive/MyDrive/labmon` | `--unassign` |

4. **启动统一 worker、会话/连接保活与盯**：
   ```bash
   # 主力：脱离 kernel 启动统一 labmon/worker/ 临时 Agent（支持初始 --jobs 清单与 --par N，自动注入 $LABMON_PROJ 与 $LABMON_SHARED）
   labmon colab launch -s session-1 --cwd /content/work worker \
     --project proj-a --host-id colab-l4-01 \
     --root /content/work --jobs /content/work/jobs.txt \
     --drive-root /content/drive/MyDrive/labmon \
     --artifact-dir /content/drive/MyDrive/labmon/projects/proj-a/runs/exp1_s0 \
     --unassign

   # 上线后与常驻机完全同一套队列命令（可先不带 --jobs 启动空 worker 再 queue new/add）
   labmon queue ls --project proj-a --host colab-l4-01
   labmon queue add colab-l4-01 jobs.txt --project proj-a --line 'exp1_s1 | python3 "$LABMON_PROJ/src/train.py" --seed 1  # est_min=90'

   # 上线后独立放后台两条（不嵌套）：会话/连接保活 + wait
   labmon colab keepalive -s session-1 --pid <launch 打出的 PID> --project proj-a --host-id colab-l4-01
   labmon wait --project proj-a --job exp1_s0
   ```
   - **为什么必须跑会话/连接保活**：脱离 kernel 启动后若约 20 分钟无 `colab exec`，即使 GPU 满载 Colab 仍会判 kernel 闲置回收。`labmon colab keepalive` 默认每 5 分钟发一次短 exec 保活并每 15 分钟顺带 `labmon colab sync`，远端进程结束即退出 0；任务结束或 `wait` 返回后确认其已退出。
   - **统一 worker 常用参数与能力**：
     - 原生支持 `labmon queue ls/new/add/rm/par/kill/retry/log`、`labmon worker status/fit/reset-hist`、`labmon pause/drain/resume`、`# labmon: par=N`（上限 32）、`after=`/`afterany=`（含跨主机）、`vram=`/`ram=`/`cpus=`/`needs=`；状态与队列锁一律留在容器本地盘 `/tmp/labmon/<host-id>`，绝不放 Drive FUSE；
     - 高抢卡成本实例加 `--fail-grace 900`（失败热停保修：保留热盘 15 分钟供原地修 bug 并 `labmon queue retry` 续跑，正常完成走 `--unassign` / `--unassign-delay`）；
     - 队列跑完还想接着追加新任务加 `--keep-vm`（可选 `--handover-grace 600`），交棒待命期内直接 `labmon queue add` 即可续跑；
     - **混合任务显式收尾阶段（防 `gpu_idle` 误报）**：GPU 训练结束后若需 10–15 分钟多核 CPU 核验或打大单包，在脚本进入收尾前于日志行首打印 `PHASE postprocess`（统一 worker 与 `attach`/`track`/`relay` 均自动解析透传），20 分钟硬上限内豁免 `gpu_idle` 并暂停 `noprogress`（超时立刻恢复告警防忘切回空烧；切回训练打印 `PHASE running`；绝不因高 CPU / `PROGRESS` 自动压制 `gpu_idle`）。
   - **兜底模式（仅在特殊场景使用，常规一律优先主力 `worker`）**：
     - 补挂已在跑的单进程：`labmon colab launch -s <会话> attach --pid <PID> --log /tmp/train.log --project <id> --host-id <hid> --job <任务名> [--unassign]`（`attach` 不静默外传长期 `client.token`，需先显式导出：`export LABMON_TOKEN="$(cat ~/.config/labmon/client.token)"`，该文件即 `labmon login` 保存的 `project` 令牌；自然退出一律报 `rc=0`，成败核产物/日志；不支持 `queue`/`pause`）；
     - 仅当确认看板无任何公网入口且 Colab 容器无法回连时才退回纯内网中继：用 `labmon colab launch -s <会话> -- <裸命令>` 脱离启动后，本机后台跑 `labmon colab relay --pid <PID> --log /tmp/train.log --project <id> --host-id <hid> --job <任务名> --stop-vm`（中继自带短 exec，无需另跑 `keepalive`；默认 `--probe-timeout 30`、首轮探活至少 45s 且遇瞬时网络失败自动短退避重试，并顺带读远端 `boot_id` 与目标进程 `(pid, starttime)` 派生稳定 `instance_id`（同 VM 重连同一在跑进程不误判 `failed`，未传 `--pid` 或读不到时回退随机 ID，支持 `--instance-id` 覆盖），未显式传 `--ttl` 时按 `--interval` 与 `--probe-timeout` 自动保底，上限 600s）。`colab relay` 仅用于无法走公网推模式的轻量单进程附着，受限于非子进程无退出码且遵循单执行器原则，不提供 `--stop-vm-on-success` 或原地热切新 PID；需要失败宽限、留盘抢救或多任务队列时，统一使用主力模式 `labmon colab launch worker`（`--fail-grace` / `--keep-vm`）；
     - `--log` 仅追读单个主日志文件（`attach --log` 与 `relay --log` 同理）：若用自写并发包装脚本将子进程输出分流到独立子日志，主进程须定期向 `--log` 主日志汇总打印累计 `PROGRESS k/N`（及 `PHASE`）并 flush，避免主日志长期静默触发 `log_silent` / `noprogress` 误判与 ETA 失真。
5. **收尾、远程停机与清理**：
   - 24h 参考上限前（满 22h 报 `host_expiring:`）：确认 checkpoint 已原子同步至 Drive，脚本循环内可调 `labmon_ephemeral.remaining_seconds(max_hours=24.0)` 提前换实例。
   - 网页「停止实例」在统一 worker 模式下经长轮询秒级排空并优雅终止在跑任务，随后自动调用 `runtime.unassign()`；推模式兜底（`attach`/`track`）在下次心跳（≤ 30s）触发同样链路。
   - **每次收尾必跑 `labmon colab stop -s <会话>`** 核对活跃数并同步看板；清理已结束记录（保留 30 天用量）用 `labmon colab cleanup <host_id> | --project <id> | --all`。
   - **故障排查（`wss://` 被代理拦截）**：`colab usage/new/stop` 正常但 `colab exec` 报 403/断连时，先立刻 `labmon colab stop` 止损，再换支持 WebSocket 转发的代理节点，或回退实验室队列 / 附录 B。

## 2. Drive 目录、单包中转与 rclone 免交互同步

- **Drive 规范目录（`labmon/`）**：共享只读层 `datasets/`（单包 `.tar`/`.parquet`）、`weights/`、`envs/`（wheel/脚本，不放解开的 venv）、`cache/`、`tmp-transfer/`（用完即删）；项目隔离层 `projects/<project_id>/runs/<job_id>/`（含原子替换的 `ckpt.pt`、`metrics.jsonl`、`DONE`）。拉公开数据/权重前先 `rclone lsf` 查重，公开资产在云端直下不绕本机。
- **Drive 单包中转**：Drive 按单文件限速（约 2–3 次/秒），多小文件按批次 `tar cf` 打一个包传 `tmp-transfer/<proj>/`，实例拉到 `/content/work/` 解包，算第 k 包时后台预取第 k+1 包，用完删本地解包目录并 `rclone deletefile` 删整包。
- **rclone 免交互注入（0 弹窗）**：本机 `rclone authorize "drive"` 拿到 token 存 `chmod 600` 文件；实例只在内存环境变量注入 `RCLONE_CONFIG_GDRIVE_TYPE=drive`、`RCLONE_CONFIG_GDRIVE_SCOPE=drive`、`RCLONE_CONFIG_GDRIVE_TOKEN='...'`（可选 `RCLONE_CONFIG_GDRIVE_ROOT_FOLDER_ID` 缩权；S3 对象存储同理用 `RCLONE_CONFIG_STORE_*`）。始终「热盘训练 + `rclone copy` 阶段/结束回传」，不对 `rclone mount` 做随机 I/O。
- **原子回写 checkpoint**：写 `.tmp` 后 `os.replace(tmp, path)` 同挂载点原子替换，避免断连留下半截坏文件。

## 附录 A：本机定时自动刷新 CU 摘要（首次接入默认推荐，须经用户同意）

实例在跑时 `keepalive` / `relay` 已每 15 分钟顺带同步；若用户同意开启空闲 15 分钟定时 `labmon colab sync`（首次接入一次问清默认推荐项），由实验会话按系统自动配齐：macOS `launchd` 的 `PATH` 须含 `/usr/sbin:/sbin` 以便感知系统代理（可传 `--colab-bin`）；Linux `cron` 设代理环境变量；Windows 用 `schtasks`。

## 附录 B：浏览器 Notebook 兜底接入

仅 `google-colab-cli` 不可用或需交互调试时使用：在 Colab 左侧 Secrets 放 `LABMON_URL` 与 `LABMON_TOKEN`（不写单元格），挂载 Drive 后从 `/api/client/ephemeral.py` 下载最薄客户端，用 `with labmon_ephemeral.track(project=..., host_id=..., job=..., est_min=..., drive_root=..., artifact_dir=..., unassign=True) as run:` 包裹单条训练循环并调用 `run.progress(step, total)`（支持 `run.stop_requested` 检查远程停止、`run.set_phase("staging"|"running"|"postprocess")`、`fail_grace=` 与 `remaining_seconds()`）。
