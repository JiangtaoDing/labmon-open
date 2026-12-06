# 临时算力（Google Colab 无头 CLI 与 Google Drive 规范）

[SKILL.md](SKILL.md)「临时算力」的展开。面向 Google Colab 等**无 SSH 入口、无实验室共享盘、最长连续运行约 24 小时且随时可能被回收**的临时 GPU / TPU 实例。接口与上报字段见 [docs/api.md「推模式临时主机」](../../docs/api.md#推模式临时主机与个人-colab-额度213281)。

## 红线

- **职责边界**：labmon 只收 `labmon_ephemeral.py` 的心跳、画时间线、发 `labmon wait` 唤醒、按用户展示本人 CU 摘要。**不**把个人 Google OAuth 凭据交给看板，**不**让看板替用户抢卡，**不**把 labmon 当代码同步或文件传输服务。抢卡、挂 Drive、环境与数据准备、断连续跑与停机收尾都由实验会话按本文做。
- **开卡前已登记**：`monitor.toml` 已 `labmon project push`，本机备好 `LABMON_TOKEN`（步骤 1）。没登记就开卡，跑起来才发现看板收不到。
- **降级先问用户**：目标规格无货时，是否阶梯降级（如 `A100` → `L4` / `G4`）或回退实验室队列，开抢前先问用户，不擅自降级。
- **只用短 exec**：启动、核对、保活、收尾都用 `labmon colab launch / keepalive / relay / stop`，它们每次只发一条带超时的短 `colab exec`。不用 `colab exec --timeout 0` 这类前台长连接：一断（本机代理偶发断 WebSocket），远端可能还没进 `labmon_ephemeral` 就僵住，看板看不到，Colab 照样计费。
- **不空烧 CU**：每个实例的最后一条任务带 `--unassign`（短跑用 `--unassign-delay`，交棒用 `release --unassign`）；跑完、放弃或启动失败都立刻 `labmon colab stop -s <会话>`（它会核对活跃数）。后台抢卡进程每会话最多一个，用户取消或会话结束前终止它。
- **一个任务只在一台跑**：并发实例各用独立的 `--config` + `-s`、`--host-id`、`--job` 与产物目录（步骤 3）；看到 `ephemeral_dup:` 立刻停掉多余实例。一台卡吃不满就用 `batch --par N`，不拆假 `host_id`。
- **两层存储**：训练读写在容器热盘 `/content/work/`；Drive 只放打好包的数据集、权重、checkpoint 与最终产物。Drive 里不放 `.git/`、碎文件、高频日志与令牌，不直接从 Drive FUSE 目录 mmap 权重，不对 Drive 跑 `du` / `find`（§2）。
- **Drive 中转打单包**：在 GPU 实例上不经 Drive 直接传、拉或逐个删几十到几百个小文件；按批次或会话打一个 `.tar`，拉到本地盘解包，用完整包删，能预取就预取下一包（[§2「Drive 中转：单包传输」](#drive-中转单包传输)）。
- **凭据只在本机**：`LABMON_TOKEN`、rclone 的 Google Drive OAuth token、对象存储密钥只放本机 `chmod 600` 的文件、运行期临时环境变量或 Colab Secrets；不写进仓库、`monitor.toml`、Notebook 单元格、日志或 Drive，也不交给看板。
- **要人动手先通知**：`colab login`、降级确认、`colab drivemount` 浏览器授权、rclone 一次性授权这类只有用户能做的步骤，对话里说的同时按 [SKILL「主动通知用户」](SKILL.md#主动通知用户)发 `labmon notify send`，说清要用户做什么。

---

## 1. 无头工作流（`google-colab-cli`）

用官方 `google-colab-cli`（`colab` 命令）在终端无头操作 Colab，**浏览器 Notebook 只作兜底**（[附录 B](#附录-b浏览器-notebook-兜底接入)）。按下面 6 步做。

### 步骤 1：分流、开卡前核对与查余额
1. 先看实验室卡况（`labmon status` / `labmon host list`）：只有实验室 GPU 排队拥堵、需要 A100 / L4 / TPU 突发算力或短跑消融时才分流到 Colab；长周期多卡训练仍优先实验室主机。
2. 开卡前核对：项目根目录有 `monitor.toml` 且已 `labmon project push`（`labmon status` 能返回项目快照）；本机备好 `LABMON_TOKEN`（`project` 作用域令牌）。看板地址缺省用 `labmon url <proj>`（或 `labmon url --json`）拼好的推模式入口（含海外边缘入口），要指定就 `export LABMON_URL=…` 或在参数里写 `--url`。
3. 查本人 Colab 余额与活跃实例并同步到看板（只本人可见，不上传 Google 凭据），再看 `labmon status` 的「Colab 额度」段规划：
   ```bash
   labmon colab sync           # 本机调 colab usage 解析，推到 POST /api/ephemeral/colab；本机 rclone 配了 Drive 远端时顺带推 Drive 额度
   labmon colab sync --dry-run # 只打印解析结果，不推送（多个 Drive 远端时加 --drive-remote <名>）
   ```
   本机没装或没登录 `google-colab-cli` 时返回非零并打印安装、登录指引（`colab login`）；没装 rclone 只是不推 Drive。同步后发现本机活跃实例多于看板在线临时主机，会多打一行提示，用步骤 5 的 `attach` 补挂监控。
   - 「Colab 额度」段（只在项目主人本人、用过 Colab 的项目里出现）：余额与同步时刻、速率、按速率约还能撑多久（逐批先用最早的，到期前用不完的会写出来）、最近一批 CU 何时到期（看板按余额上升推算，发放后 90 天，以 Colab 页面为准）、本项目排队的 Colab 任务约要多花多少 CU（按整台计费、并行几路不重复计，CU/hr 取实例实测或同规格最近观测；推演不出的列名字不硬算）、Drive 总额度/已用/回收站/剩余。数字过时会写明，先 `labmon colab sync`。排队估计超出余额就少排几条或换便宜规格，Drive 快满先清回收站和旧 `runs/`。
   - 实例在跑时 `keepalive`（纯内网看板用的 `relay` 同样）每 15 分钟顺带同步，不用另配；用户想在没开实例时也看到新数字，才经同意配[附录 A](#附录-a本机定时自动刷新-cu-摘要)的定时任务。

### 步骤 2：选规格与本机后台抢卡
1. 按任务显存选目标规格（如 `A100` / `L4` / `G4` / `T4`，或 TPU `v6e-1`）；降级与否先问用户（「红线」）。
2. 目标规格无货（quota / unavailable）时，在本机起一个独立的后台 Python 探测进程，**固定每 30 秒**跑一次 `colab new`（频率不用让用户调）。无货期间完全静默（不打印、不唤醒会话），`colab new` 分配成功才打印 `ALLOCATED` 并立即退出，以此唤醒会话。
3. 护栏：
   - 每轮先查 `colab usage`，`Active assignments = 0` 才 `colab new`，免得重复占卡；
   - 每次 CLI 调用都套子进程超时，免得网络抖动或 CLI 卡死堵住后续轮询；
   - 每会话最多一个探测进程；用户取消等待或会话结束前**立即终止**它，免得无人值守时抢到卡空烧。

### 步骤 3：多实例并发隔离
同时开多台跑不同 seed、消融时，三层都要隔离：
1. **CLI 会话**：每台用独立的 `--config <会话状态文件.json>`（是 JSON 文件路径，缺省 `~/.config/colab-cli/sessions.json`，不是目录）与独立的 `-s <session>`，免得共用本地状态互相顶掉连接。
2. **看板与任务**：每台不同的 `--host-id`（如 `colab-l4-01`、`colab-l4-02`，不与 `hosts.toml` 重名，单项目最多 5 台同时在线）与不同的 `--job`（如 `exp1_s0`、`exp1_s1`）。
3. **产物目录**：每个任务独占一个 `--artifact-dir`（`projects/<proj>/runs/<job_id>/`）。两台误跑同一个 `--job` 时，看板返回 `warnings: ["duplicate_job:<job_id>"]` 并报 `ephemeral_dup:`，立刻停掉多余的那台。

### 步骤 4：选存储

| 场景 | 存储 | `--drive-root` | 释放 |
|---|---|---|---|
| 几小时内跑完、不跨 VM 续跑 | 只用热盘 `/content/work/`（[短跑免 Drive](#短跑免-drive)，0 弹窗） | 不写 | `--unassign-delay 300`，宽限期内拉回产物 |
| 多实例并发、换 VM 续跑、高价卡大产物要速传后停卡 | **首选** rclone，运行期环境变量注入（[rclone 免交互同步](#rclone-免交互同步多实例跨-vm-首选)，0 弹窗） | 不写 | `--unassign` |
| 单台 VM 临时要 Drive | `colab drivemount` 挂到 `/content/drive/MyDrive` | `/content/drive/MyDrive/labmon` | `--unassign` |

- `colab drivemount` 的浏览器授权**只绑定当前这台 VM**：同一 VM 内重挂不用再确认，每换一台新实例都要重新确认一次。
- 写了 `--drive-root` 时，`labmon_ephemeral.py` 启动前核对挂载点确是独立的非根文件系统，没挂上就退出码 2 拒绝启动，免得 checkpoint 悄悄写进 `/content` 容器盘、回收后丢失。

### 步骤 5：启动、保活与盯

1. 把本次运行所需的最小代码包传到 `/content/work/src`（git 仓库不放 Drive），只读数据从 Drive 拉到热盘 `/content/work/data` 解开（打包与拉取按 §2，labmon 不管传输）。
2. **本机前台跑 `labmon colab launch`**，子命令（`run` / `batch` / `attach`）之后的参数原样交给远端 `labmon_ephemeral.py`：
   ```bash
   labmon colab launch -s session-1 [--colab-config <会话状态文件.json>] --cwd /content/work run \
     --project proj-a \
     --host-id colab-l4-01 \
     --job exp1_s0 \
     --est 90 \
     --drive-root /content/drive/MyDrive/labmon \
     --artifact-dir /content/drive/MyDrive/labmon/projects/proj-a/runs/exp1_s0 \
     --unassign \
     -- bash -c 'python3 "$LABMON_PROJ/src/train.py" \
          --data "$LABMON_PROJ/data" \
          --out "${LABMON_SHARED:-$LABMON_PROJ}/projects/proj-a/runs/exp1_s0" \
          --resume'
   ```
   - `labmon_ephemeral.py` 的 `run` 与 `batch --jobs` 启动任务子进程前，按与 worker 相同的唯一口径注入只读环境变量 `$LABMON_PROJ`（优先已有 `LABMON_PROJ` 否则当前工作目录绝对路径）与 `$LABMON_SHARED`（传了 `--drive-root` 时为挂载 Drive 根绝对路径，未传时为空字符串 `""`），同一套脚本与清单可直接跨集群/独立机/Colab 复用。
   - 它先在本机用同一个解析器校验参数（写错直接报，不白占卡），把本机这份客户端与共用清单解析模块 `worker/pure.py` 写到远端 `/tmp/labmon/labmon_ephemeral.py` 与 `/tmp/labmon/worker/pure.py`（`--client <路径>` 改用远端已有的一份），再在远端脱离 kernel（新会话）拉起，输出写 `/tmp/labmon/<host-id>-<时刻>.log`。令牌只进远端子进程的环境变量，不进命令行。`--host-id` 必填。
   - 之后每 15 秒一次短 exec 核对：远端日志出现 `LABMON_ONLINE`（看板已收到心跳）算上线，顺手 `labmon colab sync`，打出下一步命令后退出 0。
   - **没上线退出 3**（远端进程先退出：令牌、地址、参数或云盘挂载不对；或等满 `--wait`，缺省 180 秒），打远端日志末尾与止损命令。能修就改好参数在同一实例重新 `launch`；不用了立刻 `labmon colab stop -s <会话>`。启动那条 exec 就失败（多半是代理拦了 `wss://`）同样先止损，见「故障排查」。
   - `--url` 可多次传或逗号分隔（`LABMON_URL` 同样），连接失败、超时或 5xx 时按顺序切到下一个入口（4xx 不切）；首跳异步、不阻塞训练启动，终态上报有总时间预算，断网时不拖慢 `--unassign`。
   - 客户端自动上报 `started_at`（看板显示「已跑 Xh / 24h」）、`accel`（GPU / TPU / 纯 CPU）、`PROGRESS k/N` 与 `os.statvfs` 磁盘余量；收到 `SIGTERM` 转给子进程并等 `--grace`（缺省 15 秒）写最后一次 checkpoint；`--unassign` 在子进程结束、终态心跳报完后调 `google.colab.runtime.unassign()` 释放实例。
   - **准备阶段**：抢卡、拉权重或准备数据期间传 `--phase staging`（或脚本日志打印 `PHASE staging` / `PHASE running` 动态切换）；不在 `running` 阶段时暂停 `noprogress` 告警与 ETA 推演，看板显示阶段标签。`batch --par` 时各路分开标。周期性“拉一批数据→在 GPU 上算一小段”的任务不要每轮切 staging：准备时长会从已用时长与速度里扣掉，预计结束会偏早很多。这类任务长时间显示 GPU 0%、显存 0 是正常的，看任务明细的「GPU 活动」（所用卡近 10 分钟、1 小时的平均）：近 10 分钟有过活动就是在间歇用卡。
3. **失败热停保修（`--fail-grace <秒>`，如 900）**：抢卡成本高（A100 要轮询很久、已加载大模型权重或热盘缓存）的实例推荐在 `run`（或 Notebook `track(fail_grace=900)`）传它，与 `--unassign` / `--unassign-delay` 互不冲突：
   - 正常完成（`rc == 0`）忽略它，照 `--unassign` 或 `--unassign-delay` 收尾；
   - 非零失败且没收到远程 `stop`：立即以在线态（`closing=false`）上报 `failed`、退出码、日志尾行与 `grace_until`，唤醒本地 `labmon wait`，保修期内保持轻量心跳、不释放实例；
   - 是脚本小 bug 时，直接在这台改代码，向 `labmon_ephemeral.py` 发 `SIGINT` / `SIGTERM` 中断保修（报终态并**跳过 `unassign`**，保留热盘与缓存），随即原地重跑；
   - 不再复用就远程停（`POST /api/ephemeral/<host_id>/stop`，下次心跳收到 `action: "stop"` 立即中止保修并 `unassign`）或 `labmon colab stop -s <会话>`；无人接管时保修期满自动 `unassign`。
   - 同时写 `--unassign-delay 300 --fail-grace 900`：正常完成走 300 秒取产物宽限，失败走 900 秒保修。
4. **同一实例连续跑多条（#578）**，免得每条都释放重建、重复抢卡：
   - **`batch` 单进程（推荐，全程心跳不断，#706）**：与常规主机共用同一套 worker 清单语法（每行 `<任务名> | <命令>  # est_min=...`，支持 `# labmon: par=N` 与 `# gpus=0`）：`labmon colab launch -s <会话> batch --project proj-a --host-id colab-a100-01 --jobs /content/work/jobs.txt --unassign`（可选 `--continue-on-fail`、`--fail-grace 900`）。看板这台连续显示 `k/N 完` 与当前任务，全部跑完或收到远程 `stop` 才统一释放、标 `released=true`。`--est`、`--artifact-dir` 是整批缺省（行尾 `# est_min=` 优先），`--log-dir` 下每条一个 `<序号>_<任务 id>.log`。`--continue-on-fail` 时有任务失败整批退出码就非 0；配了 `--fail-grace` 时末条成功也照样进保修期。注意：Colab `batch` 仅按清单顺序/并行数执行，不解析 `after=`/`afterany=`/`gang=`/`vram=` 等 worker 调度提示（有依赖或成组提示时仅在 stderr 提醒）。
   - **同一实例多路并行（`batch --par N` 或清单 `# labmon: par=N`，#684、#706）**：单路吃不满卡（显存只用一小部分、长时间在做 CPU 核验或上传，GPU 利用率长期很低）时在清单写 `# labmon: par=N` 或传 `--par N`（1–16，缺省 1 即顺序，命令行 `--par` 覆盖清单声明），按清单顺序空出一路补一条。先看一路的显存与内存峰值（看板任务明细的 `vram_peak`、`ram_peak`），乘 N 放得下再开。单路跑时测到的峰值才是一路的；几路同时跑时看板只看得到整台、整卡，写「整台」「整卡」，这些峰值不记进按任务的历史。全部跑完才统一收尾一次（`--unassign`、`--fail-grace` 或 `--keep-vm`），先结束的一路不释放实例；一路失败且没写 `--continue-on-fail` 时不再补位，其余在跑的跑完再按失败收尾；网页「停止实例」或 Ctrl+C 停掉所有在跑的路。终端每行带 `[任务 id]` 前缀，日志各写各的（`--log-dir`），各路产物目录分开（训练脚本里按任务名建子目录）。看板这台写「并行 r/N」，时间线按路分道。**不要**为并行拆多个假 `host_id` 各带 `--unassign`：先结束的那个会释放整台、误杀其余几路，看板也会把一台算成几台。
   - **跨进程交棒（`--keep-vm`）**：前面的任务带 `--host-id colab-a100-01 --keep-vm --batch-total 3`（可选 `--handover-grace 600`），跑完不释放，以 `closing=false` 进蓝色「待交棒」态（本地会话文件只存 `instance_id` / `started_at` 等元数据，不存令牌）；下一条同 `--host-id` 任务自动续接同一实例并合并进度。最后一条**不带 `--keep-vm`、加 `--unassign`**，或经一次短 `colab exec` 跑 `python3 /tmp/labmon/labmon_ephemeral.py release --project proj-a --host-id colab-a100-01 --unassign` 统一释放。交棒期间容器里没有进程，看板远程 `stop` 要等下一进程接入才生效；交棒超时后看板只把状态标 `released=true`，**不会替 VM 调 `unassign`**。中途放弃后续任务就立即 `labmon colab stop -s <会话>`。
   - **计划总数与上限**：续接时省略 `--batch-total` 沿用会话里的 N；按不同任务 id 计（同名重跑不算新任务，与看板 k/N 同口径），开跑过的加本批超过 N 时取大者。同一实例累计超过 128 个不同任务 id，或本批按最坏情况估的心跳超过 128 KiB 时，`batch` 启动前退出码 2、不跑命令：缩短任务 id 与产物目录或拆批。同名重跑前会先把上一次的终态重发到看板确认，送不到就拒绝重跑（查网络或换任务 id）；离上次结束不到 10 秒会先等够再开跑。Notebook `session()` 同一实例最多 128 条不同任务，超了在进入任务体前抛 `ValueError`。
   - **中断**：`run` / `batch` 运行中按 Ctrl+C 或收到 SIGTERM，立刻转给在跑任务（`--par` 时是所有在跑的路）并中止整批；进了 `--unassign-delay` 宽限期再按才是跳过释放。
5. **上线后放后台两条**（`launch` 会打出带好 PID 与会话参数的命令），两条各自独立跑，不互相嵌套：
   ```bash
   labmon colab keepalive -s session-1 --pid <launch 打出的 PID> --project proj-a --host-id colab-l4-01
   labmon wait --project proj-a --job exp1_s0
   ```
   - **为什么要保活**：脱离 kernel 启动后再没有 `colab exec`，即使 GPU 满载、心跳正常，Colab 也可能约 20 分钟后判 kernel 闲置回收实例（约 3 分钟后看板报 `host_down:`）。`keepalive` 每 5 分钟（`--every`，下限 60 秒）发一条短 exec 查远端 labmon 进程在不在，这条 exec 本身就让 kernel 保持活跃；每 15 分钟顺带 `labmon colab sync` 一次，余额撑不住时看板报 `colab_budget:`。
   - 远端进程退出（跑完、交棒或被远程停止）它就退出 0；连续 3 次连不上远端时查看板：这台已释放算正常结束（退出 0），否则退出 3 并提示用 `labmon colab stop` 核对止损。
   - `--keep-vm` 交棒：首条进程退出后保活就停（交棒等待缺省 600 秒，短于空闲回收）；下一条同 `--host-id` 任务再 `launch` + `keepalive`。
   - 任务结束、异常退出或 `labmon wait` 返回后，确认 `keepalive` 已自行退出（没退就停掉），再按步骤 6 收尾。
6. **事后补挂在跑进程（`attach`，不重启训练）**：训练已直接启动但漏了监控，或开卡后才补做 `labmon project push`（`labmon colab sync` 看到活跃实例多于看板在线实例时也会提示），用 `attach` 补挂。它与 `run` 共用全部公共参数（10 秒采样、多入口心跳、远程 `stop`、`--unassign` / `--unassign-delay`），上线后同样放 `keepalive`：
   ```bash
   labmon colab launch -s session-1 attach \
     --pid <训练进程PID> --log /tmp/train.log \
     --project proj-a --host-id colab-l4-01 --job exp1_s0 --est 90 \
     --artifact-dir /content/work/runs/exp1_s0 \
     --unassign-delay 300
   ```
   - Linux 下读 `/proc/<pid>/stat` 核对启动时钟、排除僵尸态 `Z`，防 PID 复用误判。传了 `--log` 时先读末尾最多 32 KiB 恢复已输出的 `PROGRESS k/N`，更早的部分顺序读一遍只取最后一条 `PHASE` 行与 `PROGRESS` 行，之后按偏移增量追读（不扫目录，自动处理截断与轮转）。
   - 收到看板远程 `stop` 时只向目标 `--pid` 发 `SIGTERM`（只有它是独立进程组首进程、且不是监控自己的进程组时才 `killpg`，不误杀宿主 Jupyter / shell），超过 `--grace` 必要时 `SIGKILL` 并尝试释放。拿不到非子进程的真实退出码：目标自然退出后一律按 `rc=0` 上报（保留日志尾行），**训练成没成功看产物目录或日志**。
7. **看板只在内网、远端连不到时（`labmon colab relay`）**：不把 `LABMON_TOKEN` 送到远端。先用 `-- 命令` 裸启动训练（只脱离启动，不送客户端、不带令牌，打出远端 PID），再在本机后台跑中继：
   ```bash
   labmon colab launch -s session-1 -- bash -lc 'python3 /content/work/src/train.py > /tmp/train.log 2>&1'
   labmon colab relay --project proj-a --job exp1_s0 --pid <launch 打出的 PID> --log /tmp/train.log \
     --host-id colab-l4-01 --drive-root /content/drive/MyDrive/labmon \
     --artifact-dir /content/drive/MyDrive/labmon/projects/proj-a/runs/exp1_s0 \
     --colab-config /path/to/cfg -s session-1 --stop-vm
   ```
   - 中继每 `--interval` 秒经一次短 `colab [--config <PATH>] exec [-s <SESSION>] --timeout <SEC>` 把只读探测送进远端跑一次，按 `attach` 同一套上报（首轮同样核对云盘挂载与 `--pid`，不过就退出码 2）。这些 exec 本身就保活，**不用另跑 `keepalive`**。
   - 收到远程 `stop` 时同 `attach` 先 `SIGTERM`、超过 `--grace` 再 `SIGKILL`，并一律在本机 `colab stop` 释放实例；`--stop-vm` 让目标自然退出后也释放。远端连续探测失败到 `--max-probe-fails`（缺省 10 次）后退出码 3（不报 `closing`，由看板按 `ttl_s` 报断连）；本机 Ctrl+C 只脱离中继，不停远端训练。

### 步骤 6：断连续跑、远程停机与收尾
1. **断连、被回收后续跑**：超过 180 秒没心跳，看板标 `down`、把残留的 `running` 结转 `failed`，报 `host_down:<主机>:<实例>`（带 `artifact_dir`）唤醒 `labmon wait`。开新实例、接好存储、核对 `<artifact_dir>/ckpt.pt` 完整后，用相同 `--job` / `--artifact-dir` 加 `--resume` 续跑。
2. **24 小时上限**：看板为在线临时实例画 `started_at + 24h` 参考释放线。连续运行满 22 小时，或在跑任务按估算会越过这条线时，报 `host_expiring:<主机>:<实例>`（同时推给会话与用户）：立即确认 checkpoint 已原子同步到 Drive，不在这台再开新任务，准备新实例续跑。多任务、多 seed 循环在开下一个前查剩余窗口，不够就提前收尾换实例：
   ```python
   import labmon_ephemeral

   for seed in seeds:
       if labmon_ephemeral.remaining_seconds(max_hours=24.0) < 2 * 3600:   # 或 tr.remaining_seconds(max_hours=24.0)
           print("剩余窗口不足 2 小时，提前收尾换新实例")
           break
       with labmon_ephemeral.track(project="proj-a", job=f"exp_s{seed}") as tr:
           ...
   ```
3. **网页远程停机**：看板主机详情页或「我的账号 → 概览 → 我的 Colab」点「停止实例」（或 `POST /api/ephemeral/<host_id>/stop`，只对本人有写权限的项目），下次心跳（≤ 30 秒）返回 `action: "stop"`。`run` 收到后给子进程发 `SIGTERM`、等 `--grace` 写 checkpoint、报终态，并**自动尝试 `unassign()`**（没传 `--unassign` 也会）；Notebook `track()` 可在循环里查 `run.stop_requested` 提前保存退出。
4. **收尾必做 `labmon colab stop [-s <会话>] [--colab-config <PATH>]`**：本机 `colab stop` 释放实例，再查 `colab usage` 核对活跃数并同步看板；活跃数仍多于看板在线数时会提示逐个停，兜住极端断网下 `--unassign` 没生效的情况。
   - 正常结束或经 `--unassign`、远程停止释放的实例不挂告警（区别于心跳超时的「意外掉线」）。结束的实例不再算主机：主机卡片与 `labmon status` 只列在线实例，刚结束的在「刚结束的临时实例」里按规格留一条；用量按规格（如 `L4`、`L4 高内存`）汇总在「我的 Colab → 近期使用情况」。
   - 要立即移除已结束（已释放或已离线）实例的看板记录（**保留 30 天用量历史**，在线实例会被拦下不删）：网页「刚结束的临时实例」里点「清除」，或
     ```bash
     labmon colab cleanup <host_id>      # 单台
     labmon colab cleanup --project <id> # 某个项目下已结束的
     labmon colab cleanup --all          # 本人有权清理的全部已结束临时主机
     ```

### 故障排查：代理拦截 WebSocket（REST 正常，`colab ssh` / `colab exec` 失败）
- **现象**：`colab usage`、`colab new`、`colab stop` 等走 HTTPS REST 的命令都正常，`colab ssh` 或 `colab exec` 连不上，报 `wss://` HTTP 403 或 `WebSocketConnectionClosedException`。
- **根因**：本机代理、公司或校园网关、隧道节点不支持或拦截了 WebSocket 升级（`wss://`）。
- **处置顺序**：
  1. **先止损**：刚 `colab new` 分到了实例（`labmon colab launch` 启动那条 exec 失败也算），马上 `labmon colab stop -s <会话>` 释放并核对活跃数；
  2. **查代理**：确认代理客户端或节点允许 `wss://` 转发，必要时换支持 WebSocket 的节点或改分流规则再试；
  3. **回退**：放不通 `wss://` 时，按优先级回退实验室队列（`labmon queue`），或走[附录 B](#附录-b浏览器-notebook-兜底接入)浏览器 Notebook。

---

## 2. 存储与传输

### 两层存储与 Drive 目录（类比实验室 `/root/data1`）

`/content` 本地盘读写快但回收即清零；Drive `/content/drive/MyDrive` 持久，但小文件随机 I/O 慢、易触发 FUSE 缓存延迟，且按单个文件限速。`labmon colab launch`、`labmon status`、`labmon wait --job` 与临时主机告警会按 `--artifact-dir` 自动标注产物落在「容器本地盘（实例销毁即丢失）」还是「Google Drive（实例释放后保留）」。**严格分两层**：
- **热盘（`/content/work/`，容器本地盘）**：代码、解包后的数据集、从 Drive 拷来的权重（如 `.safetensors`）、中间缓存、高频训练日志（`/tmp/labmon_<job>.log`）。
- **冷盘（`/content/drive/MyDrive/labmon/`，或 rclone 的 `gdrive:labmon/`）**：按「常驻共享层 + 项目隔离层」组织：

```text
labmon/
├── datasets/                          # [共享层] 只读数据集包（单个 .tar / .tar.gz / .parquet / WebDataset），用时解到 /content/work/data/
├── weights/                           # [共享层] 只读预训练权重，加载前先拷到 /content/work/weights/
├── envs/                              # [共享层] 可复用的 wheel 离线包或轻量环境脚本（不放解开的 venv）
├── cache/                             # [共享层] HuggingFace / Torch 大文件只读缓存（单文件为主）
├── tmp-transfer/                      # 一次性中转包（见「Drive 中转：单包传输」），用完删
└── projects/<project_id>/runs/<job_id>/   # [项目隔离层] 每个任务独占（上报为 --artifact-dir）
        ├── ckpt.pt                    # 原子替换的最新 checkpoint（§3）
        ├── metrics.jsonl              # 追加指标日志
        └── DONE                       # 完成标记
```

**共享层命名、查重与保留**（多个项目共用一块 Drive 时防重复）：
- **命名**：资产用小写 slug，如 `datasets/<slug>/`、`weights/<org>--<model>/`；不在 `labmon/` 根目录散放文件，不跨项目重复建同一资产（同一数据集不因大小写各建一份）。可选在目录里放一行来源说明（URL 或 revision、日期），不要求哈希或清单，几十 TiB 的资产不为此重读一遍。
- **先查重再拉取**：拉数据集或权重前，先 `rclone lsf` / `rclone lsl` 列共享层里这一个目录（如 `gdrive:labmon/datasets/`），不递归全盘。名称和大小一致就只读复用，不在 `projects/<proj>/` 下另存副本。
- **怎么填**：公开数据集与权重在 Colab 云端直接下载后缓存进来（同名已在就不重下），私有资产才从本地上传（「大文件传输选型」）。
- **分级保留**：共享层只读，项目脚本不自动删其中任何文件；项目正式产物（`projects/<proj>/runs/`）按实验留存；一次性中转包放 `tmp-transfer/`，不与前两类混放。经实验室共享盘中转的清理见 [lists.md「文件放哪」](lists.md#文件放哪)的「大体量共享盘中转」。

**Drive 避坑**：
- 不直接从 Drive FUSE 目录 mmap 加载大模型权重：大文件随机 `mmap` 读极易报 `OSError` / I/O 错或超时，先拷到 `/content/work/weights/` 再加载。
- 不放 `.git/`：海量碎文件拖垮 FUSE 同步、易出冲突副本；代码按需打包拉到 `/content/work/src/`。
- 不放临时小文件、高频日志与 TensorBoard 碎事件文件：写 `/content/work/` 或 `/tmp/`，阶段性汇总再落 Drive。
- 不把碎图数据集解开在 Drive 里：以单个包存在 `datasets/`，实例启动后解到 `/content/work/data/`。
- 不对 Drive 跑 `du` / `find`：实例心跳只对 `--drive-root` 挂载点做 `os.statvfs`，低于 1 GiB 标红并报 `disk_low:<主机>:<路径>`，收到后定向清理旧 `runs/`。这个读数是否等于账号 Drive 总额度还没在真实例上核实；账号的总额度、已用与回收站以 `labmon status` 的 Drive 一行（本机 `rclone about`）为准。

### Drive 中转：单包传输

Drive 按单个文件限速（约每秒 2–3 次请求）。例：一个会话约 280 MB 拆成 300 个小文件时，逐个拉取、逐个校验清理要 8–9 分钟，GPU 计算只要约 13 秒；打成一个包后拉取、解包、清理合计几秒。
1. 在 GPU 实例上，不经 Drive 直接传、拉或逐个删几十到几百个小文件。
2. 跨机中转按批次或会话打成一个 `.tar`（大体积浮点数据不压缩，用 `tar cf`），上传到 `labmon/tmp-transfer/<proj>/`。
3. 实例上整包拉到 `/content/work/` 本地盘再解包；用完删本地解包目录，并按整包删掉 Drive 上的中转包。
4. 依次处理多包时预取：算第 k 包时后台拉第 k+1 包（双缓冲），本地盘最多同时留两包。
5. 校验可选（如整包算一次 SHA-256 对照），不强制；大体积资产不为此重读一遍。
```bash
# 产出侧：一个会话一个包
tar cf /tmp/sess_007.tar -C <输出目录> sess_007
rclone copy /tmp/sess_007.tar gdrive:labmon/tmp-transfer/proj-a/
# 实例侧：拉包、解包、用完整包删（算 007 时后台已在拉 008）
rclone copy gdrive:labmon/tmp-transfer/proj-a/sess_007.tar /content/work/in/
tar xf /content/work/in/sess_007.tar -C /content/work/in/ && rm /content/work/in/sess_007.tar
# …处理完：
rm -rf /content/work/in/sess_007 && rclone deletefile gdrive:labmon/tmp-transfer/proj-a/sess_007.tar
```

### 短跑免 Drive
几小时内跑完、不用跨 VM 续跑的短实验（快速消融、单次评测），全程在热盘 `/content/work/` 跑，不挂 Drive、0 浏览器弹窗：
1. `labmon colab launch … run` 时**不写 `--drive-root`**，`--artifact-dir /content/work/runs/<job_id>` 指向热盘；**不传立即释放的 `--unassign`，改传 `--unassign-delay 300`**：子进程退出后先报 `closing=True` 唤醒本地 `labmon wait`，再留 300 秒宽限给本机拉产物；本机断网或会话中止时超时自动 `unassign()`；运行中收到看板远程停止则跳过宽限立刻释放。上线后同样放 `keepalive`。
   ```bash
   labmon colab launch -s session-1 run \
     --project proj-a --host-id colab-l4-01 --job exp1_short --est 60 \
     --artifact-dir /content/work/runs/exp1_short \
     --unassign-delay 300 \
     -- python3 /content/work/src/train.py --data /content/work/data --out /content/work/runs/exp1_short
   ```
2. `labmon wait` 报完成后，在宽限期内 `colab download -s <会话> /content/work/runs/exp1_short <本机目录>`（子命令是 `download` / `upload`，没有 pull）拉回，确认落盘后 `labmon colab stop -s <会话>`（看板在宽限期已标结束）。
3. 产物上百 MB 或在 A100 / H100 等高价卡上：宽限期内本机直拉既占卡计费，又易因网络波动耗尽宽限。优先改用 rclone 在远端速传到云端后 `--unassign` 立刻停卡、本机再慢拉；仍要直拉时先打包，并按**目标文件字节是否持续增长**判断（长时间没有增量才判停），不用固定总时长超时，免得误杀正常传输。

### rclone 免交互同步（多实例、跨 VM 首选）
本机一次性 OAuth 授权，之后每台新 VM 经运行期环境变量注入、0 弹窗，替代 `colab drivemount`（**不写 `--drive-root`**）。Colab 实例间内网隔离，CPU 实例同样耗 CU、受 24 小时与空闲回收限制，当不了稳定中转机；rclone 直连 Drive API 走 Google 内部链路，支持多线程与断点续传。

**方案一：Google Drive（首选）**
- **本机一次性授权**：装 `rclone` 后 `rclone authorize "drive"`，完成一次浏览器确认拿到带 `refresh_token` 的 JSON token（已配过的可复用 `~/.config/rclone/rclone.conf` 对应段的 `token`；可用 `rclone config` 绑定专用子目录 `root_folder_id` 缩小权限）。存进本机 `chmod 600` 的独立文件（如 `~/.config/labmon/rclone-gdrive.env`）。
- **实例上注入与使用**：只在当前 shell 内存里设环境变量（不写进持久脚本、日志或容器盘文件）。`labmon colab launch` 拉起的进程继承 kernel 的环境变量，所以 `RCLONE_*` 要设进 kernel 的 `os.environ`。启动前拉数据与最新 checkpoint 到热盘，训练中或结束后 `rclone copy` 回传，跑完 `--unassign` 释放：
  ```bash
  command -v rclone >/dev/null || (apt-get update -qq && apt-get install -y -qq rclone)
  export RCLONE_CONFIG_GDRIVE_TYPE=drive
  export RCLONE_CONFIG_GDRIVE_SCOPE=drive
  export RCLONE_CONFIG_GDRIVE_TOKEN='{"access_token":"...","token_type":"Bearer","refresh_token":"...","expiry":"..."}'  # 值取自本机 env 文件，不落盘、不打印
  # export RCLONE_CONFIG_GDRIVE_ROOT_FOLDER_ID="..."   # 可选：只许访问某个 Drive 文件夹
  rclone copy gdrive:labmon/datasets/imagenet_sub.tar /content/work/
  rclone copy gdrive:labmon/projects/proj-a/runs/exp1_s0 /content/work/runs/exp1_s0

  labmon colab launch -s session-1 run \
    --project proj-a --host-id colab-a100-01 --job exp1_s0 --est 180 \
    --artifact-dir /content/work/runs/exp1_s0 \
    --unassign \
    -- bash -lc '
      python3 /content/work/src/train.py --data /content/work/data \
        --out /content/work/runs/exp1_s0 --resume /content/work/runs/exp1_s0/ckpt.pt
      rc=$?
      rclone copy /content/work/runs/exp1_s0 gdrive:labmon/projects/proj-a/runs/exp1_s0
      exit $rc
    '
  ```
- rclone 经环境变量运行时会用 `refresh_token` 在内存里刷新过期的 `access_token`，不用反复授权。不在训练循环里对 `rclone mount` 做随机 I/O：始终「热盘训练 + `rclone copy` 阶段或结束回传」。

**方案二：S3 兼容对象存储**
```bash
export RCLONE_CONFIG_STORE_TYPE=s3
export RCLONE_CONFIG_STORE_PROVIDER=Other
export RCLONE_CONFIG_STORE_ENDPOINT="https://storage.example.com"
export RCLONE_CONFIG_STORE_ACCESS_KEY_ID="..."
export RCLONE_CONFIG_STORE_SECRET_ACCESS_KEY="..."
rclone copy store:my-bucket/proj-a/runs/exp1_s0 /content/work/runs/exp1_s0   # 启动前拉最新 checkpoint
rclone copy /content/work/runs/exp1_s0 store:my-bucket/proj-a/runs/exp1_s0   # 定期或结束后回传
```

### 大文件传输选型

只用现有工具，labmon 不提供传输。先问数据在哪、要去哪，再选路；多个小文件一律先打单包（「Drive 中转：单包传输」）：
1. **公开数据集与预训练权重**（能从官方或镜像源直接拉的）：在目标机或 Colab 云端直接下载，不从本机或国内服务器经代理中转上传（白耗代理流量，上传也慢）。放 Colab 时缓存到 Drive 的 `datasets/`、`weights/`（同名已在就不重下）。
2. **私有资产或云端拿不到的**：从本地一次性上传到 Drive（或对象存储），之后各实例用 rclone 拉。
3. **实验室共享盘与 Colab 之间**：共享盘走入口机 SSH，Colab 没有共享盘与 SSH，两边经同一个 Drive / 对象存储交接：共享盘一侧用 `rclone`（或打包 tar 后上传）推到 Drive，Colab 侧 rclone 拉；回传反向。有流量速率差时大头走有 Drive 的那一侧，不让本机当中转。
4. **无 SSH 的 Agent 独立机**：labmon 的 Agent 只执行队列与 worker 白名单动作，不收发文件（[docs/api.md「出站 HTTPS Agent 主机通道」](../../docs/api.md#出站-https-agent-主机通道402)）。文件按该机现有入口进出（它自己的网络、用户已有的拷贝方式，或在该机上跑 rclone 对接同一个 Drive / 对象存储）。
5. **速率**：同一云内（Colab↔Drive、机房↔对象存储）远快于经本机家用带宽；上百 GB 尽量让两端各自直连同一个云存储，本机只做授权与少量控制文件。高价卡上不占着卡传大文件，传输放在 `--unassign` 之后或交给低价、CPU 侧。拿不准先小文件测速，再估总时长。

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
- **何时配**：实例在跑时 `keepalive` / `relay` 已每 15 分钟同步，不用配。只有用户想在没开实例时也看到新的余额与 Drive（看板查不了个人余额，满 30 分钟算过时），才经同意配一个每 15 分钟跑一次 `labmon colab sync` 的系统定时任务（单次几百毫秒，断网或未登录时静默退出）。先用 `command -v labmon` 与 `command -v colab` 确认实际路径。
- **macOS（`launchd`）**：写 `~/Library/LaunchAgents/com.labmon.colab-sync.plist`，把 `/path/to/labmon`、`/path/to/colab` 与 `PATH` 里的目录换成本机实际路径。`PATH` **必须含 `/usr/sbin:/sbin`**：Python `urllib` / `requests` 感知 macOS 系统代理依赖 `/usr/sbin/scutil`，缺了会无代理直连 Google 报 TLS EOF；可同时传 `--colab-bin` 双保险：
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
  ```bash
  launchctl bootstrap "gui/$(id -u)" ~/Library/LaunchAgents/com.labmon.colab-sync.plist
  # 卸载：
  launchctl bootout "gui/$(id -u)/com.labmon.colab-sync" && rm -f ~/Library/LaunchAgents/com.labmon.colab-sync.plist
  ```
- **Linux（`cron` 或 `systemd --user`）**：要经代理访问 Google 时，在 `crontab` 或 service 单元里一并设 `https_proxy` / `http_proxy` / `ALL_PROXY`。
  ```cron
  */15 * * * * PATH=/path/to/labmon-bin:/path/to/colab-bin:/usr/local/bin:/usr/bin:/bin labmon colab sync >/dev/null 2>&1
  ```
- **Windows（计划任务）**：
  ```powershell
  schtasks /Create /TN "LabmonColabSync" /SC MINUTE /MO 15 /TR "cmd /c labmon colab sync >NUL 2>&1" /F
  # 卸载：
  schtasks /Delete /TN "LabmonColabSync" /F
  ```

---

## 附录 B：浏览器 Notebook 兜底接入

只在 `google-colab-cli` 不可用或要交互式调试时用：
1. 在 Colab 左侧钥匙图标（Secrets）添加 `LABMON_URL`（可逗号分隔多个入口）与 `LABMON_TOKEN`（project 令牌），打开 Notebook 访问开关；**不写进单元格**。
2. 挂载 Drive 并下载客户端（直连超时就由本机先下好，随代码传到 `/content/labmon_ephemeral.py`）：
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
3. 用上下文管理器 `track()`（同样支持 `unassign=True`、`unassign_delay=300`、`fail_grace=900`、`ca=...`）：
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
