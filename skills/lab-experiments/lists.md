# 清单写法细则

[SKILL.md](SKILL.md)「一套统一实验流程」的展开说明。详细机制见 labmon 仓库 [docs/worker.md](../../docs/worker.md)。

## 命令

```bash
labmon worker start srv-1                                  # 部署并拉起 worker（已在跑则无缝替换；本人名下个人/外租主机可自助启停，集群机/公共机需管理员令牌）
labmon worker add srv-1 /data/labmon/projects/<项目>/<目录> jobs/<名>.txt --project <id> [--stop term]   # --project 必填
labmon worker status srv-1                                 # 查看队列状态、运行中与排队任务详情
labmon worker fit srv-1 <目录> <清单> --list --project <id>   # 评估该清单在共用 worker 目录的各主机上可新开几条车道
labmon worker fit srv-1 <任务名>…                           # 单独评估具体任务在本主机是否放得下
labmon worker limit srv-1 heavy=2                          # 限制同 tag 任务并发上限（整机共用；项目独占 tag 需带项目名）
labmon worker clean ext-4090 [--project <id>] [--cache|--scratch] [--yes]   # 仅清理自管缓存与已结束单格临时（默认 --dry-run 预览，绝不动 projects/）
labmon worker rm srv-1 <目录> <清单> / labmon worker stop srv-1
labmon project init pool[:<池id>] <项目>                         # 按目录规范建目录（算力池/多人独立机自动建在个人受控 user_root 下）并列出共享资源
labmon worker add pool[:<池id>] <目录> <清单> --project <id>    # 提交给共有算力池（单池直接写 pool）；撤回用 worker rm pool[:<池id>] <目录> <清单>
labmon worker status pool[:<池id>]                              # 查看共有算力池各机余量与共享队列
labmon worker fit pool[:<池id>] <目录> <清单> --list --project <id>   # 评估该清单在共有池各机可开车道
labmon queue log <主机|pool[:<池id>]> <清单> <任务名> --project <id>   # 查看任务日志尾部（纯算力池或仅出站 Agent 主机同样支持）
labmon queue ls --project <id> [--host <主机|pool>] [--jobs <清单>]   # 查看已登记队列及任务行状态（只读）
labmon queue new <主机|pool|domain> <清单> [--env-from <已有清单>] [--par N] [--root <目录>] [--project <id>]  # 受控新建清单与配套 .env（自动隔离 QUEUE_STATE/QUEUE_LOGS）并自动完成 worker add 登记
labmon queue par <主机|pool|domain> <清单> <N> [--project <id>] [--root <目录>]  # 原子调整已登记清单头部并行数（# labmon: par=N，含窗口死锁校验）
labmon queue add <主机|pool> <清单> --project <id> --line "名 | 命令" [--before <任务名>]  # 受控原子追加/插前任务行（支持多次 --line 或 --stdin）
labmon queue rm <主机|pool> <清单> --project <id> --job <任务名>      # 受控原子移除未跑任务行（禁止删除运行中任务）
labmon queue move --project <id> --from <主机|pool|domain>:<清单> --to <主机|pool|domain>:<清单> --job <任务名> [--before <任务名>]  # 同项目跨清单安全挪行，或同清单内原子重排（省 --before 置尾）
labmon queue kill <主机|pool> <任务名> [--project <id>] [--requeue]  # 受控终止单个运行中任务（进程组 SIGTERM→SIGKILL，默认写 .failed；--requeue 作废重排，禁止自行 SSH kill）
labmon queue retry <主机|pool> <清单> --project <id> (--job <任务名> [...] | --all-failed)  # 受控重跑失败任务（锁内校验无环、删 .failed/.rc 并唤醒休眠清单，禁止自行 SSH 删 .failed）
```

- **队列操作一律走 `labmon queue new / par / add / rm / move / retry`**：内置语法/重名/成环与并行窗口死锁校验、权限隔离、路径围栏、防覆盖、休眠唤醒与远端 `flock` 原子操作，且记入审计日志；不直接 SSH 手改 `.txt` / `.env` 或手删 `.failed`。
- **一条清单只归一台**：将已有清单 `worker add` 到新主机等于**从原主机搬走**。多机并行时交给共享清单（`pool[:<id>]` 或同共享盘 `domain`），或用 `labmon queue new` 建独立清单。
- 失败任务留 `<状态目录>/<名称>.failed` 并跳过，修复后执行 `labmon queue retry` 受控重跑并自动唤醒休眠清单。

## 文件放哪

按**存储盘形态**统一分为 3 列（不按主机品种分叉），先看 `labmon host list` 标签列确认目标盘形态：

| 类别 | 共享盘（默认无盘标签：集群机 / 共有算力池） | 本机盘（标签 `本机盘`：独立 SSH / Agent / 个人机） | 临时盘（标签 `临时盘`：Colab 等临时实例） |
|---|---|---|---|
| 代码、队列与长期产物 | 共享盘 `projects/<项目>/`（池可配 `user_root_prefix` 隔离） | `<data_root>/projects/<项目>/`（多人机隔离在 `users/<账号>/projects/<项目>/`；私有本机开 `allow_outside_root` 可原地直跑且状态日志自动外置） | 热盘 `/content/work/` 运行，持久产物回写 Drive `projects/<项目>/runs/` 或宽限期拉回 |
| 共用环境、数据集、权重 | 共享盘 `envs/`、`datasets/`、`weights/`（只读共用） | `<data_root>/{envs,datasets,weights}`（只读共用） | Drive 共享层 `{datasets,weights,envs}`，加载前拷到热盘 `/content/work/` |
| 跨任务可重算缓存 | `$LABMON_CACHE`（容器 `/tmp`，续租清空，下游必写 `needs=`） | `$LABMON_CACHE`（`<data_root>/.tmp/cache`，本机持久） | `/content/work/` 热盘（随实例销毁） |
| 单任务临时文件 | `$LABMON_SCRATCH`（`/tmp/labmon/jobs`） | `$LABMON_SCRATCH`（`<data_root>/.tmp/jobs`） | `/tmp`（随实例销毁） |
| 统一只读环境变量 | `$LABMON_PROJ` = 共享盘项目目录<br>`$LABMON_SHARED` = 共享盘根 | `$LABMON_PROJ` = 本机项目目录<br>`$LABMON_SHARED` = `""` | `$LABMON_PROJ` = 工作目录<br>`$LABMON_SHARED` = `--drive-root`（未传为 `""`） |

- **一套脚本跨所有算力**：所有执行端（worker 与 Colab `run`/`batch`）启动任务时统一注入只读环境变量 `$LABMON_PROJ` 与 `$LABMON_SHARED`（无共享盘时为空字符串 `""`，兼容 `set -u` 下 `[ -n "$LABMON_SHARED" ]`）。脚本与清单优先写 `--out "$LABMON_PROJ/runs/exp1"`、按 `${LABMON_SHARED:-$LABMON_PROJ}` 定位数据集/权重，不硬编码绝对路径。
- **本机盘隔离与环境速装**：`labmon project init <主机> <项目>` 自动建好对应隔离目录（不写脏源码开发仓；WSL2 须放 Linux ext4 禁 `/mnt/c`）。环境优先复用 `envs/`，新建首选 `uv venv` + `uv pip install`，缓存指到 `$LABMON_CACHE`。
- **大体量共享盘中转（> 20 GiB）**：投前 `labmon disk` 核对余量；优先流式或逐格消费，确需暂存共享盘时在同一清单补一条收尾行（`after=<下游>`，`gpus=0`）用完即删，避免触发 `disk:` / `bigwrite:`。

> **重要提醒（`$LABMON_CACHE` 跨任务依赖勿漏写 `needs=`）**：凡下游任务依赖前置任务写进 `$LABMON_CACHE`（容器 `/tmp`）的预热文件，**切勿只写 `after=<prep>` 而不写 `needs=`**——续租或换容器会清空本地盘，但共享盘上的 `<prep>.done` 仍在，worker 会直接放行下游导致秒挂。务必在下游行尾补 `needs=$LABMON_CACHE/...`（有共享盘主副本时写 `needs=本地<主副本`），或在命令开头做幂等重建。

## 清单行

- 格式为 `名称|命令`，`#` 开头为注释；资源提示写在行尾 ` # ` 之后（路径优先用 `$LABMON_PROJ` / `$LABMON_SHARED` / `$LABMON_CACHE`）：
  `x4_s20|{ [ -f $LABMON_CACHE/w0.pt ] || $PY $LABMON_PROJ/cap.py --out $LABMON_CACHE/w0.pt; } && $PY $LABMON_PROJ/e4.py --w0 $LABMON_CACHE/w0.pt --out $LABMON_PROJ/runs/x4_s20   # est_min=216 vram=20 ram=30 tag=x4 needs=$LABMON_CACHE/w0.pt`
- 提示键：
  - `gpus=`：显卡数（默认 1，`gpus=0` 不用卡；未写 `gpus=` 但写 `vram=0` 同样按不用卡处理）。
  - `vram=` / `ram=` / `est_min=` / `tag=` / `cpus=`：单卡显存（GiB）、内存（GiB）、单卡预估时长（分钟）、同类标识、核数提示。
  - `needs=`：本地缓存依赖路径（`needs=本地` 或 `needs=本地<主副本`）。
  - `after=` / `afterany=`：任务依赖（逗号分隔；跨清单/跨项目写 `项目/任务名`）。
  - `gang=组名:人数`：成组协同启动（多机 DDP）。
  - `exclusive=gpu|host`：独占模式；`io=heavy|light`：IO 标记。
- 同名 `.env` 声明 `PY`、`QUEUE_STATE`、`QUEUE_LOGS` 与 `PYTHONPATH`（worker 启动清空外层 PYTHONPATH）；不同清单的 `QUEUE_STATE` 必须隔离。
- **Windows 标签主机清单写法**：默认由 PowerShell 执行（不切 WSL2；可设 `LABMON_WIN_SHELL=cmd` 切 `cmd.exe`）。环境变量写 `$env:PY`（`cmd` 下 `%PY%`），不用 bash 语法；**PowerShell 5.1 不支持 `&&` / `||`**，多步命令拆成带 `after=` 的独立行、封装进 Python 脚本或用 `; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }`。设 `PY=<路径>\python.exe` 时 worker 自动前置注入同级 `Scripts`、`Library\bin` 到 `Path`（无需 `conda activate`）；共用目录优先在 `.env` 设 `DATA_DIR`/`WEIGHTS_DIR`/`HF_HOME` 等环境变量替代 `mklink`。

## 进度行（必须）

每个任务须输出随真实进度推进的规范进度行 `PROGRESS k/N`（至少每 epoch 或阶段一行，单阶段超 10 分钟按 step 打印；flush 到 stdout/stderr，worker 默认导出 `PYTHONUNBUFFERED=1`）。看板仅在出现**有效步进（`k > 0`）**后才认定有进度：

- **严禁外层 shell 假壳进度**：禁止 `echo "PROGRESS 0/1" && python train.py && echo "PROGRESS 1/1"`，否则既无 ETA 仍会触发 `noprogress:` 及 `1h / 2h / 4h / 8h` 阶梯唤醒。
- **不用静态 `[[queues]].progress_re`**：统一在任务代码内打印标准 `PROGRESS k/N`。
- **主流框架回调**：
  - 纯 PyTorch：`print(f"PROGRESS {epoch}/{epochs} loss={loss:.4f}", flush=True)`（`epoch` 从 1 起计）；
  - Ultralytics：`model.add_callback("on_train_epoch_end", lambda t: print(f"PROGRESS {t.epoch + 1}/{t.epochs}", flush=True))`；
  - PyTorch Lightning：在 `Callback.on_train_epoch_end`（或长 epoch 的 `on_train_batch_end`）打印 `PROGRESS {trainer.current_epoch + 1}/{trainer.max_epochs}`；
  - HuggingFace `Trainer`：在 `TrainerCallback` 仅主进程（`state.is_world_process_zero`）打印 `PROGRESS {state.global_step}/{state.max_steps}`。
- **多折 / 多阶段**：优先拆成多行并用 `after=` 串联；单任务串联时采用贯穿全程、只增不减的累计进度（如 `PROGRESS 120/196 [fold=3]`），不得每阶段归 1。

## 估计：会话自行设定

- `est_min`：按独占单卡耗时评估（worker 参考同类实测自动折算）；调整直接改清单，不改任务名或 tag。
- `vram=` / `ram=`：初次给估值，有历史后优先按实测；OOM 时 worker 自动抬高同类估计封顶，确认非程序 bug 后直接 `labmon queue retry` 重跑，无需改名或换 tag。
- `cpus=`：
  - 配额以 `labmon worker status <主机>` 为准，不看宿主机 `nproc`；多线程/DataLoader 首次务必声明 `cpus=`（建议配额 ÷ 计划并发数），缺省无历史仅按 1 核记账。
  - 代码务必读取 `$LABMON_CPUS` 限制线程与多进程池（`multiprocessing`/`joblib` 等），防容器 CFS 限流；macOS 默认留 2 核给桌面。
  - 加速后端环境变量统一导出：`LABMON_ACCEL=cuda|mps|cpu`（CUDA 同时设 `CUDA_VISIBLE_DEVICES=<UUID>`，MPS/CPU 设空串），脚本优先按 `$LABMON_ACCEL` 选设备。
  - 带 GPU 主机自动为 GPU 任务预留保底核（每卡 2 核、至多配额 `1/4`）；纯 CPU（`gpus=0`）超上限自动封顶并降优先级（`nice +10`），严禁填 `cpus=0` 绕开。
  - 跑满 3 次实测峰值不到一半时 worker 自动收敛记账。

## 排到哪台、开不开并行

- **建立长期清单**：每台按资源类建立长期清单，新任务追加末尾。跑空满 2 天自动休眠，追加自动唤醒；废弃清单用 `labmon worker rm` 摘除。
- **同机并发（`# labmon: par=N`）**：互不依赖的任务用 `labmon queue par` 调并行数，不拆清单。
- **跨机评估与分配（`fit --list`）**：
  1. 新批次汇总在一份清单，执行 `labmon worker fit <主机|pool[:<id>]> <目录> <清单> --list --project <id>`；
  2. 当前主机用 `labmon queue par` 调大 `N`，其他主机用 `labmon queue move` 挪行（或 `labmon queue new` 新建后挪行）；
  3. 遇到借来新机、主机仅剩 **GPU 空载保活**或同机资源释放时，主动重跑 `fit --list` 扩展车道；
  4. 窗口占满、卡还有空时看板发 `par:` 提示，直接照提示命令调大 `par`（[alerts.md](alerts.md#并行与多台一起跑)）。
- **核对瓶颈**：卡吃不满且提示跑满分配核数时调大 `cpus=`；提示容器被限流时减少代码线程/进程数。

## 依赖

- 行尾写 `after=前置任务`（前置成功放行）或 `afterany=前置任务`（前置结束放行）。**所有运行 worker 的常驻主机（含共享盘主机与本机盘独立 SSH / Agent 主机）均经看板中转支持跨主机 `after=`/`afterany=`**（跨清单/跨项目写 `项目/任务名`，推模式临时实例可作为上游；看板失联超 15 分钟时外部依赖自动 fail-closed 保护）。
- 禁止同清单成环或窗口死锁；需重排时用 `labmon queue move`（`--from` 与 `--to` 写同一清单：省 `--before` 置尾，指定 `--before` 插前，落盘前自动检环与窗口死锁）。
- 禁止在 GPU 命令里 sleep 轮询前置条件，拆为 `after=` 依赖行或 `gpus=0` 任务。

## 成组（多机 DDP 一起开跑）

- 共享盘多机分布式任务在各自清单行尾写相同的 `gang=组名:人数`（如 `gang=ddp_a:2`），各自放不同清单且登记时带 `--stop term`。
- 本机盘与共有算力池不支持 `gang=`；rendezvous 由项目脚本自建；任一成员失败则其余成员联动终止并记 `.failed`，修好后用 `labmon queue retry` 重跑。

## 占位任务（等待外部条件）

- 等待人工确认或外部数据时插入按词含 `hold` 或 `pause` 的占位行（如 `hold_x`、`pause-1`），行尾写 `est_min=`；不占 GPU 与独占锁但按序阻挡后续行，满足条件正常退出即可，不手动 kill。

## 单元申请

由外部监督进程动态拉起的短任务，可通过 slot 向 worker 申请资源执行：
`python3 /data/labmon/labmon/labmon_worker.py slot --host srv-1 --project proj-a --name <名> --ram 30 --vram 4 [--tag heavy] [--est-min 20] -- <命令>`（详见 [docs/worker.md](../../docs/worker.md#单元申请)）。
