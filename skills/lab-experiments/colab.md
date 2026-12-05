# 临时算力（Google Colab 无头 CLI 与 Google Drive 规范）

[SKILL.md](SKILL.md)「临时算力」的展开指南。面向 Google Colab 等**无 SSH 入口、无实验室共享盘、最长连续运行约 24 小时且可能随时被回收**的临时 GPU / TPU 节点。

**职责分工（硬边界）**：
- **labmon 只做轻量监控与按用户隔离的个人额度展示**：接收 `labmon_ephemeral.py` 的心跳、画统一时间线、发 `labmon wait` 唤醒、按用户是否用过 Colab 自动展示本人 CU 摘要。
- **绝不**把个人 Google OAuth 凭据交给看板、**绝不**让看板替用户抢卡、**绝不**把 labmon 当代码同步或文件传输服务。抢卡、挂载 Drive、环境与数据准备、断连续跑与停机收尾全部由实验会话按本指南完成。
- **要人动手的节点先通知**：`colab login`、抢卡降级是否允许的确认、`colab drivemount` 浏览器授权、rclone 一次性授权这类只有用户能做的步骤，除了在对话里说，同时按 [SKILL「主动通知用户」](SKILL.md#主动通知用户)发 `labmon notify send`（说清要用户做什么），免得用户没盯着聊天窗口而干等。

---

## 1. 无头透明工作流（首选：`google-colab-cli`）

优先使用官方 `google-colab-cli`（`colab` 命令）在终端无头操作 Colab，**浏览器 Notebook 仅作兜底**（[附录 B](#附录-b浏览器-notebook-兜底接入)）。完整闭环按以下 6 步执行：

### 步骤 1：分流决策、开卡前登记核对 + 查余额并顺手推个人摘要
1. 先看实验室卡况（`labmon status` / `labmon host list`）：仅当实验室 GPU 排队拥堵、需要 A100/L4/TPU 突发算力或短跑消融时才分流到 Colab；长周期多卡训练仍优先实验室主机。
2. **开卡前必做核对（防跑起来后才发现未登记或漏挂监控）**：
   - 确认当前项目根目录已有 `monitor.toml` 并已执行 `labmon project push` 登记到看板（`labmon status` 可正常返回项目快照）；
   - 确认本机已备好 `LABMON_URL`（用 `labmon url <proj>` 或 `labmon url --json` 获取，含可选海外边缘入口）与 `LABMON_TOKEN`（`project` 作用域令牌，绝不硬编码进代码或 Notebook）。
3. 查个人 Colab 余额与活跃实例，并一键同步到看板（**仅本人可见**，绝不向看板上传 Google OAuth 凭据）：
   ```bash
   labmon colab sync           # 本机调用 colab usage 解析并推送到 POST /api/ephemeral/colab（同步后总览自动展示个人摘要）
   labmon colab sync --dry-run # 仅打印解析结果，不推送
   ```
   若本机未装或未登录 `google-colab-cli`，命令会返回非零并打印安装/登录指引（`colab login`）。若同步后检测到本机活跃实例数大于看板当前在线临时主机数，命令会在终端追加一行提示，引导用下文步骤 5 的 `labmon colab launch … attach` 零中断补挂监控。也可在看板侧栏「Colab」子页或总览「我的 Colab → 管理」抽屉查看在线实例与近期用量。

#### 可选：本机定时自动刷新 CU 摘要
- 总览提示「快照已过时」或用户问余额为何不自动刷新时，经用户同意为本机配每 15 分钟一次的 `labmon colab sync`，模板（launchd、cron、systemd、Windows 计划任务）见文末[附录 A](#附录-a本机定时自动刷新-cu-摘要)。

### 步骤 2：规格选择与本机后台静默轮询抢卡（防空烧与防卡死）
1. 开抢前先确认已完成步骤 1 的项目登记（`monitor.toml` 已 `labmon project push`）并备好 `LABMON_URL` / `LABMON_TOKEN`；按任务显存需求选目标规格（例如 `A100` / `L4` / `G4` / `T4`，或 TPU `v6e-1`），**开抢前必须先询问用户确认**是否允许按阶梯降级（如 `A100` → `L4`/`G4`）或回退实验室队列，不得未经用户同意擅自降级。
2. **本机后台零 token 静默轮询抢卡（推荐）**：
   - 目标规格无库存（quota / unavailable）时，由实验会话在本机拉起一个独立的后台 Python 探测进程，**固定默认每 30 秒轮询一次** `colab new`（频率无需暴露给用户可调）；无货期间保持完全静默（0 token，不反复唤醒会话），仅在 `colab new` 成功分配后打印 `ALLOCATED` 信息并立即退出以唤醒会话。
3. **防空烧与防卡死硬护栏**：
   - **先核活跃数为 0**：每轮探测前先查 `colab usage`，确认 `Active assignments = 0` 才发起 `colab new`，防止重复占卡；
   - **外层超时防卡死**：对单次 CLI 调用套子进程超时，防止网络抖动或 CLI 卡死阻塞后续轮询；
   - **单进程与及时回收**：单会话最多 1 个后台探测进程；用户取消等待或实验会话结束前**必须立即终止该后台探测进程**，避免无人值守时抢到卡空烧计算单元。

### 步骤 3：多实例并发隔离（`--config` + `-s`）
同时开多台 Colab 跑不同 seed / 消融时，务必做到**三层隔离**：
1. **CLI 会话隔离**：每个并发实例使用独立的 `--config <会话状态文件.json>`（会话状态 JSON 文件路径，缺省 `~/.config/colab-cli/sessions.json`，不是目录）与独立会话标识 `-s <session>`（避免复用同一个本地配置状态互相顶掉连接）。
2. **看板与任务隔离**：不同实例分配不同 `--host-id`（如 `colab-l4-01`、`colab-l4-02`，不与 `hosts.toml` 重名，单项目最多 5 台同时在线）与不同 `--job`（如 `exp1_s0`、`exp1_s1`）。
3. **产物目录隔离**：每个任务独占 `--artifact-dir` 子目录（`projects/<proj>/runs/<job_id>/`）；若误在两台实例跑了同一 `--job`，看板会立即返回 `warnings: ["duplicate_job:<job_id>"]` 并触发 `ephemeral_dup:` 告警——**立刻停掉多余实例**。

### 步骤 4：接 Google Drive（多实例/跨 VM 首选 rclone，drivemount 仅单 VM 临时用）
0. **多实例并发或会换 VM 续跑时，首选 rclone**：本机授权一次，之后每台新 VM 靠环境变量注入、0 弹窗，做法见下文「长任务与大产物免交互同步」，该路线省略 `--drive-root`，不用做下面的 drivemount。下面是单台 VM 临时用的备选。
1. 单台 VM 临时用时，启动后执行 `colab drivemount` 挂载到 `/content/drive/MyDrive`。**注意**：浏览器 OAuth 授权**仅绑定当前单个 VM 的生命周期**（同一 VM 内重挂无需重复确认），每次换新实例都必须重新完成一次浏览器确认，并非单账号只授权一次。
   - 若为几小时内可跑完、无需跨 VM 续跑的短任务，可跳过此步，直接走下文「短跑免 Drive 模式」实现全程 0 弹窗。
2. **禁止裸写未挂载路径**：使用 Drive 模式时，启动训练前由 `labmon_ephemeral.py --drive-root /content/drive/MyDrive/labmon` 自动校验挂载点确为非根独立文件系统，未挂载直接退出码 2 拒绝启动，防止 checkpoint 悄悄写进 `/content` 容器盘在回收后丢失。

### 步骤 5：启动训练（`labmon colab launch` 脱离启动并核对上线 → `labmon colab keepalive` 保活 + 本地 `labmon wait`）

**只用短 `colab exec`，不要前台附着长连接**：`colab exec --timeout 0` 这类前台长连接一断（本机代理偶发断 WebSocket），远端可能还没进 `labmon_ephemeral` 就僵住，看板看不到、Colab 照样计费。启动、核对、保活、收尾都用下面的 `labmon colab` 命令，它们每次只发一条带超时的短 exec。

1. 按需把本次运行所需的最小代码包传到 `/content/work/src`（**不要把 git 仓库放进 Google Drive**），并把只读数据压缩包从 Drive 解压到热盘 `/content/work/data`（传输与环境准备由实验会话按下文「大文件传输选型」做，labmon 不管）。
2. 本机备好 `LABMON_TOKEN`（`project` 令牌）。看板地址缺省用 `labmon url <proj>` 现成拼好的推模式入口（含海外边缘入口），要指定就本机 `export LABMON_URL=…` 或在参数里写 `--url`（可多次或逗号分隔，主备自动回退）；看板只在内网、没有公网或边缘入口时走下面第 6 条。
3. **在本机前台跑 `labmon colab launch`**，子命令（`run` / `batch` / `attach`）之后的参数原样交给远端 `labmon_ephemeral.py`：
   ```bash
   labmon colab launch -s session-1 [--colab-config <会话状态文件.json>] run \
     --project proj-a \
     --host-id colab-l4-01 \
     --job exp1_s0 \
     --est 90 \
     --drive-root /content/drive/MyDrive/labmon \
     --artifact-dir /content/drive/MyDrive/labmon/projects/proj-a/runs/exp1_s0 \
     --unassign \
     -- python3 /content/work/src/train.py \
          --data /content/work/data \
          --out /content/drive/MyDrive/labmon/projects/proj-a/runs/exp1_s0 \
          --resume
   ```
   - 它先在本机用同一个解析器校验参数（写错直接报，不白占卡），把本机这份客户端写到远端 `/tmp/labmon/labmon_ephemeral.py`（不用再手工下载；`--client <路径>` 可改用远端已有的一份），再在远端脱离 kernel（新会话）拉起，标准输出与错误写 `/tmp/labmon/<host-id>-<时刻>.log`。令牌只放进远端子进程的环境变量，不进命令行。`--host-id` 必填。
   - 随后每 15 秒一次短 exec 核对：远端日志里出现 `LABMON_ONLINE`（看板已收到心跳）就算上线，顺手跑一次 `labmon colab sync`，打出下一步命令后退出 0。
   - **没上线就退出 3**：远端进程先退出（令牌、地址、参数或云盘挂载不对）或等满 `--wait`（默认 180 秒），打远端日志末尾和止损命令。能修就改好参数在同一实例重新 `launch`；不用了立刻按提示 `labmon colab stop -s <会话>` 止损。启动那条 exec 就失败（多半是代理拦了 `wss://`）同样先止损，见下文「故障排查」。
   - **多入口主备与防阻塞降级**：`--url` 支持多次传入或逗号分隔（`LABMON_URL="https://edge.example.com/...,https://board.example.com/..."` 同样支持）；遇到连接失败、超时或 5xx 时按顺序自动切换到下一个入口并记住当前健康入口（4xx 鉴权/参数错误不盲目切换）。首跳异步发出、不阻塞训练主进程启动；终态 `closing=True` 上报受总时间预算约束（运行期持续失联时快速降级），断网或跨境超时下绝不长时间拖慢 `--unassign` 释放；
   - 自动上报 `started_at`（看板显示 `已跑 Xh / 24h`）、`accel`（兼容 GPU / TPU / 纯 CPU）、`PROGRESS k/N` 进度与 `os.statvfs` 磁盘余量；
   - 收到 `SIGTERM` 透传子进程并等待 `--grace`（默认 15s）回写最后一次 checkpoint；
   - `--unassign` 在子进程结束并上报终态心跳后自动尝试 `google.colab.runtime.unassign()`，防止异常退出后实例空转烧 CU。
   - **高难抢规格失败热停保修（`--fail-grace <秒>`，如 `--fail-grace 900`）**：抢卡成本高（如云端 A100 需长时间轮询且已加载大模型权重/热盘缓存）的实例，推荐在 `run`（或 Notebook `track(fail_grace=900)`）中传 `--fail-grace 900`，与 `--unassign` / `--unassign-delay` 正交分工：
     - **正常完成（`rc == 0`）**：忽略 `--fail-grace`，完全按 `--unassign` 或 `--unassign-delay` 立即释放或走产物拉取宽限；
     - **非零失败（`rc != 0` 且未收到远程 `stop`）**：立即以在线态（`closing=false`）上报 `failed`、退出码、尾行日志与 `grace_until`，马上触发失败告警唤醒本地 `labmon wait`，同时在保修期内保持轻量心跳不销毁实例；
     - **原地接管热续跑**：收到唤醒后若确认是脚本小 bug，可直接在当前实例改代码并向 `labmon_ephemeral.py` 发 `SIGINT`/`SIGTERM` 中断保修（会上报终态并**跳过 `unassign`**，保留热盘与缓存），随即原地重跑；
     - **提前止损与超时兜底**：若确认不再复用，直接执行远程停止（`POST /api/ephemeral/<host_id>/stop`，客户端下次心跳收到 `action: "stop"` 会立刻中止保修并 `unassign`），或用 `labmon colab stop -s <会话>` 直接停实例；无人接管则在保修期满自动 `unassign` 防空烧。
     - 若同时传 `--unassign-delay 300 --fail-grace 900`：正常完成走 300 秒产物拉取宽限，非零失败走 900 秒失败热停保修。
   - **同 `host_id` 复用多任务与交棒保活（`batch` / `run --keep-vm` / `release`，#578）**：同一热实例已加载大模型权重/环境、需连续跑多条实验时，避免每条任务释放重建重复抢卡：
     - **单进程模式（推荐，全程持续心跳不断连）**：`labmon colab launch -s <会话> batch --project proj-a --host-id colab-a100-01 --task "s0::python3 train.py --seed 0" --task "s1::python3 train.py --seed 1" --unassign`（或 `--tasks-file tasks.json`，可选 `--continue-on-fail`、`--fail-grace 900`）；看板同一主机卡片连续显示 `k/N 完` 与当前运行任务，全部跑完或收到远程 `stop` 时才统一释放标 `released=true`。
     - **同一实例多路并行（`batch --par N`，#684）**：单路吃不满卡（显存只用一小部分、长时间在做 CPU 核验或上传，GPU 利用率长期很低）时，加 `--par N`（1–16，缺省 1 即顺序）让同一台最多 N 路同时跑，按清单顺序空出一路补一条；先看一路的显存与内存峰值（看板任务明细里的 `vram_peak`、`ram_peak`）乘 N 放得下再开，N 不超过卡上放得下的份数。全部跑完才统一收尾一次（`--unassign` 释放、`--fail-grace` 保修或 `--keep-vm` 交棒），先结束的那一路不会释放实例；一路失败且没写 `--continue-on-fail` 时不再补位，其余在跑的照常跑完再按失败收尾；网页「停止实例」或 Ctrl+C 一起停掉所有在跑的路。终端输出每行带 `[任务 id]` 前缀，日志各写各的（`--log-dir`）；看板这一台写「并行 r/N」与各路任务名，时间线按路分道。不要为并行拆多个假 `host_id` 各自带 `--unassign`：先结束的一个会把整台实例释放掉、误杀其余几路，看板也会把一台实例算成几台。各路的产物目录要分开（`artifact_dir` 按任务写），免得互相覆盖。
     - **跨进程交棒复用模式**：前序任务带 `--host-id colab-a100-01 --keep-vm --batch-total 3`（可选 `--handover-grace 600`），跑完不释放 VM 并以 `closing=false` 进入蓝色「待交棒」态（本地临时会话文件仅存 `instance_id`/`started_at` 等元数据，绝不存令牌），下一条同 `--host-id` 任务自动续接同一实例并合并历史进度，最后一条任务**务必不带 `--keep-vm` 并加 `--unassign`**，或在实例里经一次短 `colab exec` 跑 `python3 /tmp/labmon/labmon_ephemeral.py release --project proj-a --host-id colab-a100-01 --unassign` 统一释放；**空烧风险提示**：跨进程 `--keep-vm` 交棒期间容器内无保活进程存活，看板远程 `stop` 需等下一进程接入才生效，交棒等待超时后服务端自动标 `released=true` 仅收尾看板状态、**不会替 VM 调用 `unassign`**，若中途放弃后续任务请立即在本机执行 `labmon colab stop -s <会话>`（停实例并核对活跃数）。
     - **计划总数、上限与中断**：续接时省略 `--batch-total` 沿用会话里的 N，按不同任务 id 计（同名重跑不算新任务，与看板 k/N 同口径），开跑过的 id 加本批 id 超过 N 时自动取大者；同一实例累计超过 128 个不同任务 id，或本批按最坏情况（每条都已结束并带满末行）估算的心跳超过 128 KiB 时，`batch` 启动前直接退出（退出码 2，不跑命令），请缩短任务 id 与产物目录或拆批。刚结束的任务在看板确认收到终态之前不会被裁出心跳，`--keep-vm` 收尾的交棒心跳没送到会在收尾预算内重发；同名重跑前也会先把上一次的终态重发到看板确认，送不到就拒绝重跑并提示检查网络或换一个任务 id；离上次结束不到 10 秒会先等够再开跑（看板靠起点区分同名任务的两次运行）。`batch --continue-on-fail` 里只要有任务失败，整批退出码就非 0，配 `--fail-grace` 时末条成功也照样进失败保修期，不直接释放。`batch` 的 `--est`、`--artifact-dir` 是整批默认（任务条目自己写的优先），`--log-dir` 下每条任务一个 `<序号>_<任务 id>.log`；Notebook `session()` 同一实例最多 128 条不同任务，超了在进入任务体之前抛 `ValueError`。`run`/`batch` 运行中任何时刻按 Ctrl+C 或收到 SIGTERM 都会立刻转给在跑任务（`--par` 时是所有在跑的路）并中止整批；进入 `--unassign-delay` 宽限期后再按才是跳过释放。
4. **上线后放后台两条**（`launch` 会把带好 PID 与会话参数的命令打出来）：
   ```bash
   labmon colab keepalive -s session-1 --pid <launch 打出的 PID> --project proj-a --host-id colab-l4-01
   labmon wait --project proj-a --job exp1_s0
   ```
   - **为什么要保活**：脱离 kernel 启动后若再没有任何 `colab exec`，即使 GPU 满载、心跳正常，Colab 也可能约 20 分钟后判 kernel 闲置并回收实例（约 3 分钟后看板报 `ephemeral_down:`）。`keepalive` 每 5 分钟（`--every`，下限 60 秒）发一条短 exec 查远端 labmon 进程在不在，这条 exec 本身就让 kernel 保持活跃。
   - 远端进程退出（任务跑完、交棒或被远程停止）就退出 0；连续 3 次连不上远端时查看板：这台已释放算正常结束（退出 0），否则退出 3 并提示 `labmon colab stop` 核对止损。它与 `labmon wait` 各自独立跑，不要互相嵌套。
   - `--keep-vm` 交棒：首条进程退出后保活就停（交棒等待缺省 600 秒，短于空闲回收）；下一条同 `--host-id` 任务再 `launch` + `keepalive`。
5. **事后零中断补挂在跑进程**：训练已直接启动但漏包监控、或开卡后才补做 `labmon project push`（`labmon colab sync` 看到活跃实例多于看板在线实例时也会提示），用 `launch` 的 `attach` 子命令补挂，不重启训练（与 `run` 共用全部公共参数，复用 10s 采样、多入口主备心跳、远程 `stop` 与 `--unassign`/`--unassign-delay`），上线后同样放 `keepalive`：
   ```bash
   labmon colab launch -s session-1 attach \
     --pid <训练进程PID> \
     --log /tmp/train.log \
     --project proj-a \
     --host-id colab-l4-01 \
     --job exp1_s0 \
     --est 90 \
     --artifact-dir /content/work/runs/exp1_s0 \
     --unassign-delay 300
   ```
   - **防 PID 复用与日志恢复**：Linux 下读取 `/proc/<pid>/stat` 核对启动时钟与非僵尸态 `Z` 防止 PID 复用误判；传入 `--log <PATH>` 时，启动先读取末尾最多 32 KiB 恢复此前已输出的 `PROGRESS k/N`，更早的部分顺序读一遍只取最后一条 `PHASE` 行与 `PROGRESS` 行，随后按偏移增量追读（不扫目录，自动处理截断与轮转）。
   - **安全远程停止与退出码边界**：收到看板远程 `stop` 时默认只向目标 `--pid` 发送 `SIGTERM`（仅当其为独立进程组首进程且非监控自身进程组时才 `killpg`，绝不误杀宿主 Jupyter / shell 进程组），等待 `--grace` 后必要时 `SIGKILL` 并尝试释放运行时；**明确边界**：操作系统无法获取非子进程的真实退出码，目标进程自然退出后按监控收尾上报 `rc=0`（并保留日志尾行），请以产物目录或日志确认训练成功与否。
6. **纯内网无公网入口看板：裸启动 + 本机侧中继上报（`labmon colab relay`）**：看板只在内网、远端 Colab VM 连不到时，**不把 `LABMON_TOKEN` 下发到远端**。先只给 `-- 命令` 裸启动训练（只脱离启动，不送客户端、不带令牌，打出远端 PID），再在本机后台跑中继：
   ```bash
   labmon colab launch -s session-1 -- bash -lc 'python3 /content/work/src/train.py > /tmp/train.log 2>&1'
   labmon colab relay \
     --project proj-a \
     --job exp1_s0 \
     --pid <launch 打出的 PID> \
     --log /tmp/train.log \
     --host-id colab-l4-01 \
     --drive-root /content/drive/MyDrive/labmon \
     --artifact-dir /content/drive/MyDrive/labmon/projects/proj-a/runs/exp1_s0 \
     --colab-config /path/to/cfg \
     -s session-1 \
     --stop-vm
   ```
   - 中继每 `--interval` 秒经一次短 `colab [--config <PATH>] exec [-s <SESSION>] --timeout <SEC>` 把 `labmon_ephemeral.py` 的只读探测送进远端跑一次，按 `attach` 同一套上报（首轮同样核对云盘挂载与 `--pid`，不过就退出码 2）；这些 exec 本身就保活，**不用另跑 `keepalive`**。收到看板远程 `stop` 时同 `attach` 先 `SIGTERM`、超过 `--grace` 再 `SIGKILL`，并一律在本机执行 `colab stop` 释放实例；`--stop-vm` 另让目标自然退出后也释放；远端连续探测失败达到 `--max-probe-fails`（默认 10 次）后退出（退出码 3，不上报 `closing`，交由看板按 `ttl_s` 触发断连告警）；本机按 Ctrl+C 仅脱离中继监控，不终止远端训练。
7. 任务结束、异常退出或 `labmon wait` 返回后，确认 `keepalive` 已自行退出（没退就停掉它），再按步骤 6 收尾。

8. **阶段标注（抢卡/拉数据期间防误报）**：抢卡或拉取权重、数据准备阶段可传 `--phase staging`（或在脚本日志打印 `PHASE staging` / `PHASE running` 动态切换）；非 `running` 阶段自动暂停 `noprogress` 告警与 ETA 推演并展示阶段标签。

### 步骤 6：断连续跑、网页远程安全停机与 `labmon colab stop` 收尾
1. **断连 / 被回收后续跑**：超过 180s 无心跳看板自动标 `down`、把残留 `running` 结转 `failed` 并触发 `ephemeral_down:`（含 `artifact_dir`）唤醒 `labmon wait`。开新实例、挂载 Drive、核对 `<artifact_dir>/ckpt.pt` 完整性后，用相同 `--job` / `--artifact-dir` 和 `--resume` 续跑即可。
2. **24h 截止屏障、临期预警与客户端剩余时间检查**：
   - 看板时间线上会为在线临时实例绘制 24h 参考释放屏障（`started_at + 24h`，与实验室服务器租期线区分）。当实例连续运行满 22h（距 24h 上限 ≤ 2h），或当前在跑任务按估算剩余时间明显将越过 24h 释放线时，看板会发出 `ephemeral_ttl_warn:<主机>:<实例>` 告警（同时推送实验会话与用户）：请立即确认 checkpoint 已原子同步至 Google Drive、勿在该实例继续新开任务，并准备新开实例续跑。
   - 多任务 / 多 seed 循环脚本在开下一个任务前，可直接调用 `labmon_ephemeral.remaining_seconds(max_hours=24.0)`（或 `tr.remaining_seconds(max_hours=24.0)`）检查剩余安全窗口，不足时提前退出并换新实例：
     ```python
     import labmon_ephemeral

     for seed in seeds:
         if labmon_ephemeral.remaining_seconds(max_hours=24.0) < 2 * 3600:
             print("剩余窗口不足 2 小时，提前收尾换新实例")
             break
         with labmon_ephemeral.track(project="proj-a", job=f"exp_s{seed}") as tr:
             ...
     ```
3. **网页远程安全停机止损**：在看板主机详情页或「我的账号 → 概览 → 我的 Colab」点「停止实例」（或调用 `POST /api/ephemeral/<host_id>/stop`，仅本人有写权限的项目可用），看板记录 `want_stop` 并在下次心跳（≤30s）返回 `action: "stop"`。`labmon_ephemeral.py run` 收到后会向子进程发 `SIGTERM`、等 `--grace` 回写 checkpoint、上报终态并**自动尝试 `google.colab.runtime.unassign()`** 释放实例止损（即使未传 `--unassign`；Notebook `track()` 模式也可在循环里检查 `run.stop_requested` 提前保存并退出）。
4. **强制收尾与清理看板记录**：实验跑完或提前中止后，**必须执行 `labmon colab stop [-s <会话>] [--colab-config <PATH>]`**：本机 `colab stop` 释放实例，再自动查 `colab usage` 核对活跃数并同步看板；活跃数仍多于看板在线数时会提示逐个停，避免 `--unassign` 在极端断网下未生效而持续空烧 CU。
   - 正常结束或经 `--unassign` / 远程停止释放的实例，看板不挂告警（区别于心跳超时的「意外掉线」）。已结束的实例不再算主机：主机卡片、`labmon status` 的主机列表里只有在线实例，刚结束的在「刚结束的临时实例」里按规格留一条记录；用量历史按规格（如 `L4`、`L4 高内存`）汇总在「我的 Colab → 近期使用情况」。
   - 如需立即从看板移除已结束（已释放或已离线）的临时实例记录（**保留 30 天用量历史**，活跃在线实例自动拦截不删），可在网页总览或「我的 Colab」的「刚结束的临时实例」里点「清除」，或在终端执行：
     ```bash
     labmon colab cleanup <host_id>      # 清理单台已结束临时主机记录
     labmon colab cleanup --project <id> # 清理指定项目下已结束临时主机
     labmon colab cleanup --all          # 清理本人有权清理的全部已结束临时主机
     ```

### 故障排查：代理拦截 WebSocket（REST 正常但 `colab ssh` / `colab exec` 失败）
- **现象**：`colab usage`、`colab new`、`colab stop` 等走 HTTPS REST 的命令全部正常，但执行 `colab ssh` 或 `colab exec` 时连接失败，报 `wss://` 返回 HTTP 403 或 `WebSocketConnectionClosedException`。
- **根因**：本机代理、公司/校园网关或隧道节点不支持或拦截了 WebSocket 升级握手（`wss://`）。
- **处置顺序（防空烧 CU）**：
  1. **立刻止损**：若刚执行 `colab new` 分配了实例（`labmon colab launch` 启动那条 exec 失败也是这种情况），先马上执行 `labmon colab stop -s <会话>` 释放实例并核对活跃数，避免实例无人连入而持续空烧 CU；
  2. **排查代理**：检查本机代理客户端/节点是否允许 WebSocket（`wss://`）转发，必要时切换支持 WebSocket 的节点或调整分流规则后重试；
  3. **回退路径**：若当前网络环境无法放通 `wss://`，按任务优先级回退实验室主机队列（`labmon queue`），或改用下文「兜底方案：浏览器 Notebook 接入」。

### 短跑免 Drive 模式（0 弹窗）
单次几小时内可跑完、无需跨 VM 自动续跑的短周期实验（如快速消融、单次评测），可直接跳过 `colab drivemount`，全程在容器热盘 `/content/work/` 运行，实现 **0 浏览器弹窗**：
1. 用 `labmon colab launch … run` 启动时（上线后同样放 `keepalive`）**省略 `--drive-root`**，保留 `--artifact-dir /content/work/runs/<job_id>` 指明热盘产物路径；**不要传立即释放的 `--unassign`**，推荐改传 **`--unassign-delay 300`**（子进程正常或失败退出后先上报 `closing=True` 立即唤醒本地 `labmon wait`，随后保留 300 秒宽限期供本机拉取产物，若本机断网或会话异常中止则超时后远端自动 `unassign()` 兜底防空烧；若在**运行期间**收到看板远程停止，会跳过宽限立刻释放止损；进入宽限期后看板已标为结束，拉完产物直接在本机执行 `labmon colab stop -s <会话>` 即可）：
   ```bash
   labmon colab launch -s session-1 run \
     --project proj-a \
     --host-id colab-l4-01 \
     --job exp1_short \
     --est 60 \
     --artifact-dir /content/work/runs/exp1_short \
     --unassign-delay 300 \
     -- python3 /content/work/src/train.py \
          --data /content/work/data \
          --out /content/work/runs/exp1_short
   ```
2. 本地 `labmon wait` 返回完成后，立即在宽限期内用 `colab download -s <会话> /content/work/runs/exp1_short <本机目录>`（子命令是 `download` / `upload`，没有 pull）拉回本机，确认落盘后再执行 `labmon colab stop -s <会话>` 释放实例并核对活跃数。
3. **大产物（百 MB 级以上）与高价卡省 CU 提示**：A100/H100 等高单价实例产出较大时，宽限期内本机直拉既占卡计费又易因网络波动耗尽宽限或超时。优先改用下文「免交互同步（rclone）」在远端速传云端后直接配 `--unassign` 立刻停卡，本机随后慢拉；若仍走 `--unassign-delay` 宽限直拉，建议先拆包并按**目标文件字节持续增长（stall-only）**等待（仅长时间无增量时判停），避免固定总时长超时误杀正常传输。

### 长任务与大产物免交互同步（多实例/跨 VM 首选）
多实例并发或跨 VM 续跑时，把它当默认做法，`colab drivemount` 只留给单台 VM 的临时场景。
需要跨实例断连续跑且不想每次换 VM 点一次 Drive OAuth，或高单价卡产出较大、希望跑完在 Google 内网/云端速传后立刻 `--unassign` 停卡省 CU（本机事后慢拉）时，可在本机一次性配好 `rclone`，运行期经临时环境变量注入远端内存替代 `colab drivemount`（同样**省略 `--drive-root`**）。

- **为什么优于 CPU 实例中转或反复 `colab drivemount`**：Colab 实例间内网隔离，CPU 实例同样消耗 CU 且受 24h / 空闲回收限制，无法充当稳定中转机；而 `rclone` 直连 Google Drive API 走 Google 内部链路直传，本机只需一次性 OAuth 授权，后续新开任意多台 Colab GPU 实例均 **0 浏览器弹窗、0 额外中转机、支持多线程与断点续传**。

#### 方案一：Google Drive（首选，本机一次性授权，彻底免每次新开 VM 弹窗）

- **步骤 A（本机一次性授权）**：
  1. 在本机安装 `rclone` 后执行 `rclone authorize "drive"`，按提示完成单次浏览器确认即可拿到包含 `refresh_token` 的 JSON token（若本机已配过，也可直接复用 `~/.config/rclone/rclone.conf` 里对应段的 `token`；可按需用 `rclone config` 绑定专用子目录 `root_folder_id` 缩小权限面）。
  2. 将配置存放在本机 `chmod 600` 的独立文件（如 `~/.config/labmon/rclone-gdrive.env`），**严禁写入仓库、`monitor.toml` 或传给看板**。

- **步骤 B（Colab 实例运行期免交互注入模板）**：
  通过临时环境变量在当前 shell 内存注入（不把明文 token 写入持久脚本、日志或容器盘文件），启动前拉数据/最新 checkpoint 到热盘 `/content/work/`，训练中/结束后 `rclone copy` 回传，并在任务完成后立刻 `--unassign` 释放省 CU：
  ```bash
  # 1) Colab 侧按需安装 rclone（亦可使用预放的轻量二进制）
  command -v rclone >/dev/null || (apt-get update -qq && apt-get install -y -qq rclone)

  # 2) 运行期临时环境变量注入（值取自本机 ~/.config/labmon/rclone-gdrive.env，切勿落盘或打印）
  export RCLONE_CONFIG_GDRIVE_TYPE=drive
  export RCLONE_CONFIG_GDRIVE_SCOPE=drive
  export RCLONE_CONFIG_GDRIVE_TOKEN='{"access_token":"...","token_type":"Bearer","refresh_token":"...","expiry":"..."}'
  # 可选：限定仅访问指定 Drive 文件夹（从文件夹 URL 末尾获取 ID）
  # export RCLONE_CONFIG_GDRIVE_ROOT_FOLDER_ID="..."

  # 3) 启动前从 Drive 拉取只读数据与最新 checkpoint 到容器热盘
  rclone copy gdrive:labmon/datasets/imagenet_sub.tar.gz /content/work/
  rclone copy gdrive:labmon/projects/proj-a/runs/exp1_s0 /content/work/runs/exp1_s0

  # 4) 在本机用 labmon colab launch 脱离启动（拉起的进程继承 kernel 的环境变量，上面的 RCLONE_* 要设进 kernel 的 os.environ），
  #    在容器热盘运行训练，阶段性/结束后同步回 Drive（配合原子写出的 ckpt.pt），跑完即 --unassign 立刻停卡省 CU（省略 --drive-root）
  labmon colab launch -s session-1 run \
    --project proj-a \
    --host-id colab-a100-01 \
    --job exp1_s0 \
    --est 180 \
    --artifact-dir /content/work/runs/exp1_s0 \
    --unassign \
    -- bash -lc '
      python3 /content/work/src/train.py \
        --data /content/work/data \
        --out /content/work/runs/exp1_s0 \
        --resume /content/work/runs/exp1_s0/ckpt.pt
      rc=$?
      rclone copy /content/work/runs/exp1_s0 gdrive:labmon/projects/proj-a/runs/exp1_s0
      exit $rc
    '
  ```
- **安全与行为细节**：
  - `rclone` 通过环境变量运行时，会自动用 `refresh_token` 在内存中刷新过期的 `access_token`，无需反复重新授权。
  - **不建议在训练循环里直接对 `rclone mount` 做随机 I/O**：始终坚持「容器热盘 `/content/work/` 训练 + `rclone copy` 阶段/结束回传」；同样省略 `--drive-root`。

#### 方案二：S3 兼容对象存储（简明示例）
```bash
# 运行期通过环境变量注入 rclone 远端配置（切勿落盘仓库）
export RCLONE_CONFIG_STORE_TYPE=s3
export RCLONE_CONFIG_STORE_PROVIDER=Other
export RCLONE_CONFIG_STORE_ENDPOINT="https://storage.example.com"
export RCLONE_CONFIG_STORE_ACCESS_KEY_ID="..."
export RCLONE_CONFIG_STORE_SECRET_ACCESS_KEY="..."

# 1) 启动前拉取最新 checkpoint 到容器热盘
rclone copy store:my-bucket/proj-a/runs/exp1_s0 /content/work/runs/exp1_s0

# 2) 训练阶段定期或结束后同步回对象存储（配合原子写出的 ckpt.pt）
rclone copy /content/work/runs/exp1_s0 store:my-bucket/proj-a/runs/exp1_s0
```
- **凭据隔离（硬约束）**：`rclone` / Google Drive OAuth token / 对象存储的密钥与配置**只放在本机（如 `chmod 600` 环境文件）或运行期临时环境变量中**，绝不交给看板、绝不写进 `monitor.toml`、绝不写入日志或提交进仓库。

## 大文件传输选型

只用现有工具，labmon 不提供传输。先问数据在哪、要去哪，再选路：

1. **公开数据集与预训练权重（能从官方或镜像源直接拉取的）**：在目标机或 Colab 云端直接下载，不从本机或国内服务器经代理中转上传（白耗代理流量，上传也慢）。放 Colab 时缓存到 Drive 的 `datasets/`、`weights/`（同名已在就不重下）。
2. **私有资产或云端拿不到的**：从本地一次性上传到 Drive（或对象存储），之后各 Colab 实例用 rclone 拉，见上文「长任务与大产物免交互同步」。
3. **算力池共享盘 与 Colab 之间**：共享盘走入口机 SSH，Colab 没有共享盘与 SSH，两边都经同一个 Drive/对象存储交接：共享盘一侧用 `rclone`（或打包 tar 后上传）推到 Drive，Colab 侧 rclone 拉；回传反向。有流量速率差时，大头走有 Drive 的那一侧机器，别让本机当中转。
4. **无 SSH 的 Agent 独立机**：labmon 的 Agent 只执行队列与 worker 白名单动作，不收发文件（[docs/api.md](../../docs/api.md) 的 Agent 一节）。文件怎么进出，按该机的现有入口（该机自己的网络、用户已有的拷贝方式，或在该机上跑 rclone 对接同一个 Drive/对象存储）；不要指望经 labmon 传。
5. **速率怎么权衡**：同一云内（Colab↔Drive，机房↔对象存储）远快于经本机家用带宽；上百 GB 的数据尽量让两端各自直连同一个云存储，本机只做授权与少量控制文件。高价卡上别占着卡传大文件，传输放在 `--unassign` 之后或交给低价/CPU 侧。拿不准时先小文件测一次速，再估总时长。

---

## 2. Google Drive 共享盘目录规范（类比实验室 `/root/data1`）

Colab 本地盘 `/content` 读写快但回收即清零；Google Drive `/content/drive/MyDrive` 持久但小文件随机 I/O 慢、易触发 FUSE 缓存延迟。**严格区分两层存储**：

- **热盘（`/content/work/`，容器本地盘）**：代码工作目录、解压后的小文件数据集、拷贝自冷盘的大模型权重（如 `.safetensors`）、中间缓存、高频训练日志（`/tmp/labmon_<job>.log`）。
- **冷盘（`/content/drive/MyDrive/labmon/`，Google Drive 准共享盘）**：按「常驻共享层 + 项目隔离层」组织：

```text
/content/drive/MyDrive/labmon/
├── datasets/                          # [常驻共享层] 只读压缩数据集（如 imagenet_sub.tar.gz），启动时解压到 /content/work/data/
├── weights/                           # [常驻共享层] 只读预训练权重（如 llama3-8b.safetensors），加载前先拷贝到 /content/work/weights/
├── envs/                              # [常驻共享层] 可复用的 wheel 离线包或轻量环境脚本（非解压后的海量 venv）
├── cache/                             # [常驻共享层] HuggingFace / Torch 大文件只读缓存（单文件为主）
└── projects/
    └── <project_id>/
        └── runs/
            └── <job_id>/              # [项目隔离层] 每个任务独占目录（上报为 --artifact-dir）
                ├── ckpt.pt            # 原子替换（先写 .tmp 再 os.replace）的最新 checkpoint
                ├── metrics.jsonl      # 追加指标日志
                └── DONE               # 最终完成标记
```

**`datasets/`、`weights/` 怎么填**：公开资源在 Colab 云端直接下载并缓存，私有资产才上传，见「大文件传输选型」。

**共享层命名、查重与保留**（多个项目共用一块 Drive 时防重复）：
- **命名**：资产用小写 slug，如 `datasets/<slug>/`、`weights/<org>--<model>/`；不在 `labmon/` 根目录散放文件，不跨项目重复建同一资产（同一数据集不因大小写各建一份）。可选在目录里放一行来源说明（URL 或 revision、日期），不要求哈希或清单，几十 TiB 的资产不为此重读一遍。
- **先查重再拉取**：拉数据集或权重前，先用 `rclone lsf` / `rclone lsl` 列共享层里这一个指定目录（如 `gdrive:labmon/datasets/`），不递归全盘。名称和大小一致就只读复用，不在 `projects/<proj>/` 下另存副本。
- **分级保留**：共享层只读，项目脚本不得自动删除其中任何文件；项目正式产物（`projects/<proj>/runs/`）按实验留存；一次性大体积中转块放单独的子目录（如 `labmon/tmp-transfer/`），不与前两类混放。用完怎么清理见 [lists.md](lists.md)「大体量共享盘中转」，这里不重复。

### 严禁放进 Google Drive 的内容与避坑规范
- **不要直接从云盘 FUSE 目录 mmap 加载大模型权重（如 `.safetensors`）**：Google Drive FUSE 挂载对大文件随机 `mmap` 读取极易触发 `OSError` / I/O 报错或读取超时；请先将权重文件拷贝至容器本地热盘目录（如 `/content/work/weights/`）后再加载。
- **严禁放代码仓库（`.git/`）**：海量碎文件会拖垮 Drive FUSE 同步，且易产生冲突副本；代码按需打包/拉取到 `/content/work/src/`。
- **严禁放临时小文件、高频日志与 TensorBoard 碎事件文件**：写到 `/content/work/` 或 `/tmp/`，阶段性汇总再落盘 Drive。
- **严禁把海量碎图数据集直接解压在 Drive 里**：必须以单个 `.tar` / `.tar.gz` / `.parquet` / WebDataset 存在 `datasets/`，实例启动后解压到 `/content/work/data/` 读取。
- **严禁存放令牌、私钥、OAuth 凭据明文**：`LABMON_TOKEN` 只经环境变量或 Colab Secrets 注入，绝不落盘 Drive。
- **严禁对 Google Drive 跑 `du` / `find` 全盘扫描**：看板只用 `os.statvfs` 读总余量，剩余低于 1 GiB 会标红并触发 `ephemeral_disk_low:` 告警，收到后定向清理旧 `runs/` 目录。

---

## 3. 原子回写 checkpoint 模板

```python
import os, pathlib, torch

def save_ckpt_atomic(state, path: pathlib.Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    torch.save(state, tmp)
    os.replace(tmp, path)          # 同挂载点原子替换，避免断线留下半截坏文件
```

---

## 附录 A：本机定时自动刷新 CU 摘要
- **原理与红线**：Google / Colab OAuth 凭据绝不上传看板，看板服务端无法代查个人余额；超过 30 分钟未同步时，总览会提示「快照已过时」。在个人本机配一个每 15 分钟（900 秒，小于 30 分钟过时阈值）执行一次 `labmon colab sync` 的轻量系统定时任务，即可在电脑开机期间自动保持余额、速率与活跃实例数常新（单次仅几百毫秒，零常驻内存，断网或未登录时静默退出不弹窗）。
- **实验会话行为**：当用户首次使用 Colab、执行 `labmon colab sync` 或询问总览 Colab 余额为何不会自动刷新 / 提示快照过时时，主动提示该做法，经用户同意后顺手为其本机配好对应平台的定时任务（配置前用 `command -v labmon` 与 `command -v colab` 确认实际可执行路径）。
- **macOS（`launchd`）**：写入 `~/Library/LaunchAgents/com.labmon.colab-sync.plist`（将 `/path/to/labmon`、`/path/to/colab` 与 `PATH` 中的目录替换为本机实际路径；`PATH` **务必包含 `/usr/sbin:/sbin`**，因为 Python `urllib`/`requests` 自动感知 macOS 系统代理依赖 `/usr/sbin/scutil`，缺少它会导致无代理直连 Google 报 TLS EOF；同时可传 `--colab-bin` 双保险）：
  ```xml
  <?xml version="1.0" encoding="UTF-8"?>
  <!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
  <plist version="1.0">
  <dict>
    <key>Label</key><string>com.labmon.colab-sync</string>
    <key>ProgramArguments</key>
    <array>
      <string>/path/to/labmon</string>
      <string>colab</string>
      <string>sync</string>
      <string>--colab-bin</string>
      <string>/path/to/colab</string>
    </array>
    <key>EnvironmentVariables</key>
    <dict>
      <key>PATH</key><string>/path/to/labmon-bin:/path/to/colab-bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
    </dict>
    <key>StartInterval</key><integer>900</integer>
    <key>RunAtLoad</key><true/>
    <key>ProcessType</key><string>Background</string>
    <key>LowPriorityIO</key><true/>
  </dict>
  </plist>
  ```
  启用与卸载：
  ```bash
  launchctl bootstrap "gui/$(id -u)" ~/Library/LaunchAgents/com.labmon.colab-sync.plist
  # 卸载：
  launchctl bootout "gui/$(id -u)/com.labmon.colab-sync" && rm -f ~/Library/LaunchAgents/com.labmon.colab-sync.plist
  ```
- **Linux（`cron` 或 `systemd --user`）**：若环境需代理访问 Google，请一并在 `crontab` 或 `Service` 单元中按需注入 `https_proxy` / `http_proxy` / `ALL_PROXY` 环境变量。
  - `crontab -e` 加入一行（补齐 `labmon` 与 `colab` 所在 `PATH`）：
    ```cron
    */15 * * * * PATH=/path/to/labmon-bin:/path/to/colab-bin:/usr/local/bin:/usr/bin:/bin labmon colab sync >/dev/null 2>&1
    ```
  - 或在 `~/.config/systemd/user/` 建 `labmon-colab-sync.service`（`Type=oneshot`，`ExecStart=/path/to/labmon colab sync`）与 `labmon-colab-sync.timer`（`OnUnitActiveSec=15min`、`OnBootSec=1min`），执行 `systemctl --user enable --now labmon-colab-sync.timer`。
- **Windows（计划任务）**：
  ```powershell
  schtasks /Create /TN "LabmonColabSync" /SC MINUTE /MO 15 /TR "cmd /c labmon colab sync >NUL 2>&1" /F
  # 卸载：
  schtasks /Delete /TN "LabmonColabSync" /F
  ```

---

## 附录 B：浏览器 Notebook 兜底接入

仅在 `google-colab-cli` 不可用或需要交互式调试时退回浏览器 Notebook：

1. 在 Colab 左侧钥匙图标（Secrets）添加 `LABMON_URL`（支持逗号分隔主备多个入口）与 `LABMON_TOKEN`（project 令牌），打开 Notebook 访问开关；**绝不硬编码进单元格**。
2. 挂载 Drive 并下载客户端（若直连超时，可由本机预下载后随代码上传至 `/content/labmon_ephemeral.py`）：
   ```python
   import os, urllib.request
   from google.colab import drive, userdata

   drive.mount("/content/drive", force_remount=False)
   os.environ["LABMON_URL"] = userdata.get("LABMON_URL")
   os.environ["LABMON_TOKEN"] = userdata.get("LABMON_TOKEN")

   base = os.environ["LABMON_URL"].split(",")[0].strip().rstrip("/")
   req = urllib.request.Request(
       base + "/api/client/ephemeral.py",
       headers={"Authorization": "Bearer " + os.environ["LABMON_TOKEN"]},
   )
   with urllib.request.urlopen(req, timeout=15) as r, open("/content/labmon_ephemeral.py", "wb") as f:
       f.write(r.read())
   ```
3. 使用上下文管理器 `track()`（同样支持 `unassign=True`、`unassign_delay=300`、`ca=...`）：
   ```python
   import sys; sys.path.insert(0, "/content")
   import labmon_ephemeral as LE

   with LE.track(
       project="proj-a",
       host_id="colab-t4-01",
       job="exp1_s0",
       est_min=90,
       drive_root="/content/drive/MyDrive/labmon",
       artifact_dir="/content/drive/MyDrive/labmon/projects/proj-a/runs/exp1_s0",
       unassign=True,
   ) as run:
       for step in range(1, 101):
           loss = train_one_step()
           run.progress(step, 100, line=f"loss={loss:.4f}")
   ```
