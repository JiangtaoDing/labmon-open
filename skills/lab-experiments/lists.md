# 清单写法细则

[SKILL.md](SKILL.md)「写清单要点」的展开说明。详细机制见 labmon 仓库 [docs/worker.md](../../docs/worker.md)。

## 命令

```bash
labmon worker start 29                                   # 部署并拉起 worker（已在跑则无缝替换；本人名下个人/外租外部主机可直接自助启停，集群机/公共机需管理员令牌）
labmon worker add 29 /root/data1/alice/projects/<项目>/<目录> jobs/<名>.txt --project <id> [--stop term]   # --project 必填
labmon worker status 29                                  # 查看队列状态、运行中与排队任务详情
labmon worker fit 29 <目录> <清单> --list --project <id>   # 评估该清单在共用 worker 目录的各主机上可新开几条车道
labmon worker fit 29 <任务名>…                            # 单独评估具体任务在本主机是否放得下
labmon worker limit 29 heavy=2                           # 限制同 tag 任务并发上限（整机共用；项目独占 tag 需带项目名）
labmon worker clean ext-4090 [--project <id>] [--cache|--scratch] [--yes]   # 仅清理自管缓存与已结束单格临时（默认 --dry-run 预览，绝不动 projects/）
labmon worker rm 29 <目录> <清单> / labmon worker stop 29
labmon project init pool[:<池id>] <项目>                         # 纯算力池用户按目录围栏自动建在个人受控 user_root 下并列出共享资源
labmon worker add pool[:<池id>] <目录> <清单> --project <id>    # 提交给共有算力池（单池直接写 pool）；撤回用 worker rm pool[:<池id>] <目录> <清单>
labmon worker status pool[:<池id>]                              # 查看共有算力池各机余量与共享队列
labmon worker fit pool[:<池id>] <目录> <清单> --list --project <id>   # 评估该清单在共有池各机可开车道
labmon queue log <主机|pool[:<池id>]> <清单> <任务名> --project <id>   # 查看任务日志尾部（纯算力池或免 SSH 主机同样支持）
labmon queue ls --project <id> [--host <主机|pool>] [--jobs <清单>]   # 查看已登记队列及任务行状态（只读）
labmon queue new <主机|pool|domain> <清单> [--env-from <已有清单>] [--par N] [--root <目录>] [--project <id>]  # 受控新建清单与配套 .env（自动隔离 QUEUE_STATE/QUEUE_LOGS）并自动完成 worker add 登记
labmon queue par <主机|pool|domain> <清单> <N> [--project <id>] [--root <目录>]  # 原子调整已登记清单头部并行数（# labmon: par=N，含窗口死锁校验）
labmon queue add <主机|pool> <清单> --project <id> --line "名 | 命令" [--before <任务名>]  # 受控原子追加/插前任务行（支持多次 --line 或 --stdin）
labmon queue rm <主机|pool> <清单> --project <id> --job <任务名>      # 受控原子移除未跑任务行（禁止删除运行中任务）
labmon queue move --project <id> --from <主机|pool|domain>:<清单> --to <主机|pool|domain>:<清单> --job <任务名> [--before <任务名>]  # 同项目跨清单安全挪行，或同清单内原子重排（省 --before 置尾）
labmon queue kill <主机|pool> <任务名> [--project <id>] [--requeue]  # 受控终止单个运行中任务（进程组 SIGTERM→SIGKILL，默认写 .failed；--requeue 作废重排，禁止自行 SSH kill）
labmon queue retry <主机|pool> <清单> --project <id> (--job <任务名> [...] | --all-failed)  # 受控重跑失败任务（锁内校验无环、删 .failed/.rc 并唤醒休眠清单，禁止自行 SSH 删 .failed）
```

- 统一使用 labmon worker 管理队列，不自建旧式脚本。
- **队列操作一律走 `labmon queue new / par / add / rm / move / retry`**：无论是新建清单与配套 `.env`、调整头部 `# labmon: par=N` 并行数、增删与跨清单挪行，还是重跑失败任务，**一律通过受控队列命令完成**（内置语法/重名/成环与并行窗口死锁校验、权限隔离、路径围栏、防覆盖、休眠唤醒与远端 `flock` 原子操作，且记入审计日志），**不要再直接 SSH 手改队列 `.txt` / `.env` 或手动删除 `.failed`**。底层仍以共享盘/服务器上的 `.txt` 为唯一真相源。
- **一条清单只归一台**：将已有清单 `worker add` 到新主机等于**从原主机搬走**。需多机并行时，交给共享清单（`pool[:<id>]`，或同一共享盘上项目可用的几台一起领的 `domain`），或用 `labmon queue new <目标主机|pool|domain> <新清单.txt> --env-from <已有清单.txt> [--par N] --project <id>` 一键新建带独立 `QUEUE_STATE`/`QUEUE_LOGS` 的清单并完成登记。
- 失败任务留 `<状态目录>/<名称>.failed` 并跳过，修复后执行 `labmon queue retry <主机|pool> <清单> --project <id> --job <名称>`（或 `--all-failed` 重跑整条清单的全部失败任务）即可受控重跑并自动唤醒休眠清单，无需手动删 `.failed` 或 `touch`。

## 文件放哪

NFS 共享盘（如 `/root/data1`）数据持久；容器本地盘在续租或平台重启时会被清空。四类主机及 Colab 临时算力目录对照如下：

| 类别 | 自用集群机 / 共有算力池 | 个人常驻本机 / 外租短租机 | 公共固定独立主机（多人共用） | Colab 临时算力 |
|---|---|---|---|---|
| 代码、队列、日志与长期产物 | 共享盘 `projects/<项目>/`（池可配 `user_root_prefix` 隔离） | `<data_root>/projects/<项目>/{code,queues,runs}`（默认 `~/.local/share/labmon/work`） | 普通用户隔离在 `<data_root>/users/<账号>/projects/<项目>/`（或主机 `user_root_prefix`）；管理员不受限 | 热副本 `/content/work/`，持久化回写 Drive `projects/<项目>/runs/` |
| 共用环境、数据集、权重 | 共享盘 `envs/`、`datasets/`、`weights/` | `<data_root>/{envs,datasets,weights}` | `<data_root>/{envs,datasets,weights}`（所有用户只读共用） | Drive 共享层 `{datasets,weights,envs}` |
| 跨任务可重算中间缓存 | `$LABMON_CACHE`（容器 `/tmp`，续租清空，须写 `needs=`） | `$LABMON_CACHE`（`<data_root>/.tmp/cache`，持久） | `$LABMON_CACHE`（`<data_root>/.tmp/cache`，持久） | `/content/work/` 本地盘（随 VM 销毁） |
| 单任务运行中临时文件 | `$LABMON_SCRATCH`（`/tmp/labmon/jobs`） | `$LABMON_SCRATCH`（`<data_root>/.tmp/jobs`） | `$LABMON_SCRATCH`（`<data_root>/.tmp/jobs`） | `/tmp`（随 VM 销毁） |
| 只读路径环境变量（统一注入） | `$LABMON_PROJ` = 共享盘项目目录，`$LABMON_SHARED` = 共享盘根 | `$LABMON_PROJ` = 本机项目目录，`$LABMON_SHARED` = `""` | `$LABMON_PROJ` = 围栏内项目目录，`$LABMON_SHARED` = `""` | `$LABMON_PROJ` = 工作目录（或显式 `LABMON_PROJ`），`$LABMON_SHARED` = `--drive-root`（未传为 `""`） |

- **一套脚本跨主机（优先用 `$LABMON_PROJ` / `$LABMON_SHARED`）**：所有执行端（worker 清单/单元、Colab `run`/`batch`）启动子进程时统一注入只读环境变量 `$LABMON_PROJ` 与 `$LABMON_SHARED`（无共享盘时为空字符串 `""`，兼容 `set -u` 下 `[ -n "$LABMON_SHARED" ]`）。实验脚本与清单优先写 `--out "$LABMON_PROJ/runs/exp1"`、按 `${LABMON_SHARED:-$LABMON_PROJ}` 定位只读数据集/权重，不按主机类别硬编码 `/root/data1/...` 或本机盘绝对路径。

- **独立机边界**：私有/外租机与公共固定独立机均严禁直接指向正在编辑的源码开发仓；`labmon project init <主机> <项目>` 会按主机类型与账号自动建好对应隔离目录（Mac 用 `git worktree add --detach` / `cp -cR`，产物落 `runs/`）。
- **多项目环境速装**：优先复用 `envs/` 下已有环境；确需新建时首选 `uv venv` + `uv pip install`，并把 `UV_CACHE_DIR` / `PIP_CACHE_DIR` 指向 `$LABMON_CACHE` 或 `<data_root>/.tmp/cache`（有公共 wheelhouse 时加 `--find-links`），避免重复下载与膨胀共享盘。
- **跨 OS 差异**：原生 Windows 一律在 PowerShell 下经 `labmon queue` 跑，不切 WSL2（规则全文在 [SKILL.md](SKILL.md) 的「跨 OS 差异」，清单写法见下「清单行」）；WSL2 用 Linux ext4（禁止 `/mnt/c`）；macOS 默认留 2 核给桌面，Apple Silicon 导出 `LABMON_ACCEL=mps`；Linux 固定机 Agent 的开机自启见 SKILL.md。

“共享盘各机可读”仅适用于集群主机上的代码、数据集与最终结果。可重算的缓存放 `$LABMON_CACHE`；下游用完的中间产物在清单中编写收尾任务删除（行尾 `after=<下游任务>`），或通过 `labmon disk` 查看并在用户确认后清理。

**大体量共享盘中转**（预计临时写入超过约 20 GiB，如跨机交接的二进制块）：中间产物本该放容器本地盘，这类只有必须跨机、本地盘放不下才暂存共享盘。
1. 投前先 `labmon disk` 核对共享盘余量；能流式处理或逐格消费、用完即删的优先这样做，不整批囤着。
2. 必须经共享盘中转时，同一份清单里配一条收尾行，行尾 `after=<下游消费任务>`（命令是删中转目录，`gpus=0`），下游一跑成功就释放空间；不留到后续阶段或事后人工清。不写这行，空间会一直占到有人手动清，期间会触发 `disk:` / `bigwrite:` 告警。

> **重要提醒（`$LABMON_CACHE` 跨任务依赖勿漏写 `needs=`）**：凡下游任务依赖前置任务写进 `$LABMON_CACHE`（容器 `/tmp`）的预热文件或环境，**切勿只写 `after=<prep>` 而不写 `needs=`**——主机续租或换新容器会清空容器本地盘，但共享盘上的 `<prep>.done` 仍在，worker 会跳过 `<prep>` 直接拉起下游导致秒挂。务必同时在下游行尾声明 `needs=$LABMON_CACHE/...`（有共享盘主副本时写 `needs=本地<共享盘主副本`），让 worker 放行前自动识别本地缺失并拦截提醒或自动拷贝（续租确认也会据此列出受影响任务），或在下游命令开头做幂等检查重建（如 `{ [ -f $LABMON_CACHE/... ] || <重建命令>; }`）。

## 清单行

- 格式为 `名称|命令`，`#` 开头为注释；资源提示必须写在行尾 ` # ` 之后（路径优先用 `$LABMON_PROJ` / `$LABMON_SHARED` / `$LABMON_CACHE`）：
  `x4_s20|{ [ -f $LABMON_CACHE/w0.pt ] || $PY $LABMON_PROJ/cap.py --out $LABMON_CACHE/w0.pt; } && $PY $LABMON_PROJ/e4.py --w0 $LABMON_CACHE/w0.pt --out $LABMON_PROJ/runs/x4_s20   # est_min=216 vram=20 ram=30 tag=x4 needs=$LABMON_CACHE/w0.pt`
- 提示键：
  - `gpus=`：显卡数（默认 1，`gpus=0` 不用卡；纯 CPU 任务推荐写 `gpus=0`，未写 `gpus=` 但显式写 `vram=0` 也会自动按不用卡处理）。
  - `vram=`：每张卡显存（GiB）。
  - `ram=`：内存（GiB）。
  - `est_min=`：单卡预估时长（分钟）。
  - `tag=`：任务类型标识。
  - `cpus=`：核数提示（优先于历史记录）。
  - `needs=`：本地缓存依赖路径（`needs=本地` 或 `needs=本地<主副本`）。
  - `after=` / `afterany=`：任务依赖关系（逗号分隔；跨清单/跨项目写 `项目/任务名`）。
  - `gang=组名:人数`：成组协同启动（用于多机 DDP）。
  - `exclusive=gpu|host`：独占模式。
  - `io=heavy|light`：IO 类型（仅记录）。
- 同名 `.env` 文件声明 `PY`、`QUEUE_STATE`、`QUEUE_LOGS` 与 `PYTHONPATH`（worker 启动会清空外层 PYTHONPATH）；不同清单的 `QUEUE_STATE` 必须隔离。
- **原生 Windows 主机的清单写法**（不切 WSL2 的规则见 [SKILL.md](SKILL.md)「跨 OS 差异」）：队列命令默认由 PowerShell 执行（无需 WSL2 / `bash`，可设 `LABMON_WIN_SHELL=cmd` 切至 `cmd.exe`）。引用环境变量用 PowerShell 语法（如 `& $env:PY train.py`，`cmd` 模式下用 `%PY%`），避免 bash 专属语法（如 `VAR=1 cmd`、`[[ -f ... ]]`）；**PowerShell 5.1 不支持 `&&` / `||`**，多步命令请拆为带 `after=` 的独立任务行、封装进 Python 脚本，或用 `; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }` 衔接。清单 `.env` 由纯 Python 按大小写不敏感合并解析（兼容 `export`、引号、注释与 `$PATH`/`$Path` 展开，保留系统 `Path` 键不冲突）；设 `PY=<路径>\python.exe`（conda / venv / uv 均可）时，worker 会自动将 `dirname(PY)` 及同级存在的 `Scripts`、`Library\bin` 去重前置注入任务进程 `Path`（无需 `conda activate`）。多项目共用数据/权重/缓存目录时，推荐在 `.env` 中通过 `DATA_DIR`、`WEIGHTS_DIR`、`HF_HOME`、`TORCH_HOME` 等环境变量传递路径，替代需要管理员提权的 `mklink` 软链接（详见 [docs/worker.md](../../docs/worker.md#装在哪写什么)）；路径使用 `/` 或 `\` 均可。

## 进度行（必须）

每个任务均须输出随真实进度推进的规范进度行 `PROGRESS k/N`（至少每 epoch 或阶段一行，单阶段超过 10 分钟时在阶段内按 step 定期打印；flush 到 stdout/stderr，worker 已默认导出 `PYTHONUNBUFFERED=1`）。看板仅在本次运行实际出现**有效步进（`k > 0`）**后才认定有进度：

- **严禁外层 shell 假壳进度**：禁止用 `echo "PROGRESS 0/1" && python train.py && echo "PROGRESS 1/1"` 这类首尾假壳敷衍进度要求。只打 `PROGRESS 0/1` 或一直停在 `0/N` 既无法外推 ETA，也不会免除 `noprogress:` 告警——超估时满 30 分钟后仍会正常触发 `noprogress:` 及 `1h / 2h / 4h / 8h` 卡死阶梯唤醒。
- **不要依赖 `[[queues]].progress_re`**：现行通过 `labmon worker add` / `labmon queue new` 动态登记的队列及普通用户均不使用静态 `[[queues]].progress_re`（普通用户权限本身不允许推送 `[[queues]]`），一律在任务代码中直接打印标准 `PROGRESS k/N`。
- **主流训练框架回调范式**（优先挂轻量回调，不写自定义解析器）：
  - **纯 PyTorch 循环**：每 epoch（或长 epoch 中每隔固定 batch）直接打印：
    `print(f"PROGRESS {epoch}/{epochs} loss={loss:.4f}", flush=True)`（`epoch` 从 1 起计）。
  - **Ultralytics（YOLO 等）**：训练前注册官方回调：
    `model.add_callback("on_train_epoch_end", lambda t: print(f"PROGRESS {t.epoch + 1}/{t.epochs}", flush=True))`。
  - **PyTorch Lightning**：继承 `Callback` 在 `on_train_epoch_end`（单 epoch 超 10 分钟时改在 `on_train_batch_end` 按步数节流）打印 `PROGRESS {trainer.current_epoch + 1}/{trainer.max_epochs}`。
  - **HuggingFace Transformers `Trainer`**：继承 `TrainerCallback`，在 `on_epoch_end` 或 `on_log` 打印 `PROGRESS {state.global_step}/{state.max_steps}`（仅主进程 `state.is_world_process_zero` 打印）。
- **多折 / 多阶段外层粗循环**：
  - 优先拆成多条独立任务行并用 `after=` 串联（每行自带真实 `PROGRESS k/N` 且天然支持并行/失败续跑）；
  - 确需单任务串联多折或多阶段时，采用贯穿全程、只增不减的累计进度（如 `PROGRESS 120/196 [fold=3]`）：把累计偏移量与总步数（如 `--prog-offset`、`--prog-total`）透传给内层训练回调，或至少在每个子阶段/每折结束时输出推进后的累计 `PROGRESS k/N`，不得每阶段重新从 1 计数。

## 估计：会话自行设定

- `est_min`：按独占单卡耗时评估，不要人为虚报或压低（worker 会参考同类任务实际耗时自动折算）。修改 `est_min` 直接在清单修改即可，无需更换任务名或 tag。
- `vram=` / `ram=`：新任务初次给出估值；已有运行记录后 worker 优先按实测放行。
- **OOM 自动抬高估计与重排**：发生 OOM 时 worker 自动抬高同类任务估计值封顶，但不自动重排该任务；确认非程序错误后执行 `labmon queue retry` 重跑即可，成功后恢复实测值，无需改 `vram=` 或换 tag。
- `cpus=`：
  - 容器配额计算以 `labmon worker status <主机>` 的 CPU 配额与可用核为准，不看宿主机 `nproc`。
  - 多线程或自定义 DataLoader 的任务首次运行务必声明 `cpus=`（建议取配额 ÷ 计划并发车道数）。若未设置且无历史，worker 默认仅按 1 核记账。
  - 任务代码应读取环境变量 `$LABMON_CPUS` 来设置线程数和 worker 进程数（包括 `multiprocessing`、`joblib` 等多进程池也务必按 `$LABMON_CPUS` 限制进程数，而非按宿主机 `nproc`，防止触发容器 CFS 限流）；worker 默认会将 `OMP_NUM_THREADS` 等设为 `$LABMON_CPUS`。macOS 主机默认保留 2 核给桌面（可用主机 `cpu_quota` 覆盖）。
  - 加速后端环境变量由 worker 统一导出：CUDA 任务导出 `CUDA_VISIBLE_DEVICES=<UUID>` 与 `LABMON_ACCEL=cuda`；Apple Silicon MPS 任务导出 `CUDA_VISIBLE_DEVICES=""` 与 `LABMON_ACCEL=mps`（默认单卡互斥）；纯 CPU 任务导出 `CUDA_VISIBLE_DEVICES=""` 与 `LABMON_ACCEL=cpu`。跨平台训练脚本推荐优先按 `$LABMON_ACCEL` 选择设备。
  - 带 GPU 的主机会自动为 GPU 任务预留保底 CPU 核（每卡 2 核、至多容器配额 `1/4`）；纯 CPU（`gpus=0`）声明核数超过纯 CPU 上限时会自动封顶并导出封顶后的 `$LABMON_CPUS`，启动时自动降优先级（`nice +10`），不会因此卡死，无需为了绕过排队填 `cpus=0` 或私自后台起进程。
  - 跑满 3 次实测峰值不到一半时 worker 会自动收敛记账，不必逐行手工修改。

## 排到哪台、开不开并行

- **建立长期清单**：每台主机按资源类型（GPU 槽、重显存槽、纯 CPU 槽）建立固定的长期清单文件（位于项目共享盘 `queues/` 下，工作目录固定在项目主目录），后续新任务均追加到相应清单末尾。跑空满 2 天的登记 worker 会自动休眠，追加新任务自动唤醒，无需重新 `worker add`；确定废弃的清单执行 `labmon worker rm` 摘除。
- **同机多任务并发（`# labmon: par=N`）**：同一份清单中互不依赖的任务，用 `labmon queue par <主机|pool> <清单> <N> --project <id>`（或新建时 `labmon queue new ... --par N`）设置并行数，worker 会在该主机自动并发执行至多 N 行，跑完一行补一行，无需拆分成多份清单。
- **跨机评估与分配（`fit --list`）**：
  1. 新批次任务先汇总在一份清单中，执行 `labmon worker fit <任一主机> <目录> <清单> --list --project <id>`。
  2. 系统按清单顺序模拟准入，输出各共用目录主机当前可新增的车道数及推荐分配。
  3. 对当前主机：用 `labmon queue par <主机> <清单> <N> --project <id>` 调大并行数（`N` 取 fit 说能新增的车道数加上已在跑的行数）。对其他主机：用 `labmon queue move` 挪入该主机空闲的长期清单，或先 `labmon queue new <目标主机|pool> <新清单.txt> --env-from <原清单.txt> --project <id>` 新建登记后再挪行。
  4. 遇到借来新机、主机仅剩保活、或同机资源释放时，主动重跑 `fit --list` 扩展车道。
  5. 开跑后窗口占满、卡还有空时，看板发 `par:` 提示（只给会话），写明各台此刻还能再放几行与 `labmon queue par … N` 整句：照它调即可，不用把行拆到同机另一条清单（[alerts.md](alerts.md#并行与多台一起跑)）。
- **核对瓶颈**：卡吃不满且 fit 提示跑满分配核数时，在清单行调大 `cpus=` 加核；若提示容器被限流，则在代码或环境变量中减少线程与进程数。

## 依赖

- 在依赖任务行尾添加 `after=前置任务`（前置成功才放行）或 `afterany=前置任务`（前置跑完即放行）。前置可位于其他清单或主机——同共享盘主机直读状态，跨共享盘/独立 SSH/出站 Agent 之间由看板中转 `deps_board.json` 自动衔接（推模式 Colab 任务亦可作为上游被依赖；看板断连超 15 分钟自动 fail-closed 停放跨机依赖，仅影响跨机项、不影响本机依赖）。
- 被依赖任务必须排在依赖任务前面或不同清单中，不得在同一清单形成死锁。并行清单（`par=N`）窗口内排在前面的 `after=` 行照常占格；如需把队首等依赖的行挪到队尾，或把后面已就绪的任务插到它前面，用 `labmon queue move` 同清单原子重排（`--from` 与 `--to` 写同一清单）：
  - 等依赖行置尾（省略 `--before`）：`labmon queue move --project <id> --from <主机|pool>:<清单> --to <主机|pool>:<清单> --job <等依赖任务>`
  - 就绪行插前（指定 `--before`）：`labmon queue move --project <id> --from <主机|pool>:<清单> --to <主机|pool>:<清单> --job <就绪1> --job <就绪2> --before <等依赖任务>`（按传入 `--job` 顺序插前，带未完 `after=` 的任务禁止 `--before` 插前，且落盘前自动拦截成环或窗口死锁）。
- 禁止在 GPU 命令内部通过脚本 sleep 轮询前置条件（会导致无谓占卡）；应拆分为独立的依赖任务或纯 CPU（`gpus=0`）任务。

## 成组（多机 DDP 一起开跑）

- 多机分布式任务各 rank 分别在各自所在主机的清单中声明，行尾标注完全相同的 `gang=组名:人数`（例如 `gang=ddp_a:2`），worker 会在所有成员均留足资源时同步放行。
- 各成员必须分别放在**不同**的清单中；清单登记时必须指定 `--stop term`。
- rendezvous（如 `MASTER_ADDR` 与初始化文件）由项目脚本自行建立；若某成员失败则其余成员会被终止并均记 `.failed`（修好后用 `labmon queue retry` 重跑各成员），而暂停或未跟上开跑则自动停下重排。

## 占位任务（等待外部条件）

- 等待人工确认或外部数据时，在清单中插入名称按词含 `hold` 或 `pause` 的占位任务（如 `hold_x`、`pause-1` 算，`holddata` 或 `threshold` 不算），行尾注明预估等待时长 `est_min=`。
- 占位任务不占用 GPU 与独占锁，但会按顺序阻挡本车道后续任务。恢复时满足退出条件让其正常退出即可，禁止直接 kill。

## 单元申请

由外部监督进程动态拉起的短任务，可直接通过 slot 命令向 worker 申请资源后执行：
`python3 /root/data1/alice/labmon/labmon_worker.py slot --host 29 --project demo-b --name <名> --ram 30 --vram 4 [--tag heavy] [--est-min 20] -- <命令>`（详见 [docs/worker.md](../../docs/worker.md#单元申请)）。
