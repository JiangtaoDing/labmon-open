# 服务器端队列执行器（worker）

[`labmon/worker/`](../labmon/worker/) 与入口脚本 [`labmon/labmon_worker.py`](../labmon/labmon_worker.py) 一起打包部署到服务器上跑（单条 ssh 传 `worker_home/labmon_worker.py` 与 `worker_home/worker/`），取代各项目自带的 `gpu_queue.sh`。每台主机一个 worker，
统一调度这台主机上登记的所有队列：准入、公平份额、独占、临时指令、保活。只用 Python 3.8 标准库，不 import 本包。
模块划分：`pure`（看板与 worker 共用的纯常量、路径归一化与纯函数）、`osutil`（Linux / macOS / Windows 薄 OS 适配层）、`ops`（SSH 与 Agent 共用的唯一远端队列编辑与受限日志操作模块）、`common`（常量、路径与基础读写）、`queue`（登记、清单与本地依赖）、`disk`（共享盘与本地盘扫描）、`measure`（主机与进程采样）、`keepalive`（保活、看门狗与借来主机）、`deps`（任务依赖与成组）、`sched`（估计、时长、记账与准入）、`forecast`（推演与调 par 提示）、`core`（`Worker` 主类与主循环）、`fit`（开车道与选台评估）、`cli`（命令行入口）。
设计与依据见 [scheduler.md](scheduler.md)；工作台怎么显示它见 [workbench.md](workbench.md)。

## 命令

经 `labmon worker …` 操作：命令行发到看板服务（`POST /api/worker/<动作>`，#162），看板那边经 [`labmon/workerctl.py`](../labmon/workerctl.py) 每条命令一次 ssh（复用看板的连接）；
`start`、`stop`、`limit` 要管理员的 `admin` 令牌（`labmon login --admin`；`start` 只在内网入口），实验会话的 `project` 令牌做不了（[api.md「命令行」](api.md#命令行162)）：

```bash
labmon worker start 29                                   # 部署 main 上已提交的版本（工作区没提交的、分支上没合并的都不带）并拉起；已在跑则无缝替换（任务不受影响）：等旧 worker 做完这一轮、把 worker.pid 交给新 worker（最多 60 秒），再隔 3 秒看它在不在；不在、或 60 秒还是旧的，就报失败（退出码 3，附 worker.log 末尾）
labmon worker add 29 /root/data1/alice/proj jobs/a6000.txt --project proj [--gpus 0,1] [--stop term] [--par 2]
                                                          # 登记一条队列：ROOT 是服务器上的绝对路径，JOBS 相对 ROOT；
                                                          # --project 必写（不写报错退出），是 monitor.toml 的 id：暂停、优先、借卡的
                                                          # “只给谁用”、作废的唤醒都按它认，看板不按目录猜；--gpus 限定只用某些卡
labmon worker add pool /root/data1/alice/proj jobs/p.txt --project proj    # 交给共有型算力池（多池写 pool:<id>；仅拒 --gpus 与 gang=，默认停法 boundary 与占位任务均允许），见 fleet.md「算力池」
labmon worker limit 29 heavy=2                           # 同 tag 同时运行数的上限（heavy= 删掉）：整台主机共用，各项目同名的 tag 合并计数
labmon worker status 29                                  # 这台的 CPU 配额与已记的核、登记的队列（清单跑空的标“空着”，空满 2 天自动休眠的标“已休眠”，休眠超过 3 条合并汇总）、运行中（各记几核）与等待中的任务（等待行带排第几、是不是屏障、预计开始）；末尾一句与哪几台共用 worker 目录（看板按主机清单补）；普通用户查具体单机时仅展示本人队列/任务与匿名他人聚合负载（#444）
labmon worker fit 29 x4_s110_seed2 --project a1          # 开并行车道前：与真放行同一份准入放不放得下，同卡并行时同类约要多久、卡吃不满是不是 CPU 受限（见“资源估计”）；普通用户必须通过 --project 指定本人项目（管理员可省略，#444）
labmon worker fit 29 ROOT JOBS --list --project a1      # 这条清单还会跑的行此刻能在共用 worker 目录的几台上再开几条车道
labmon worker rm 29 /root/data1/alice/proj jobs/a6000.txt  # 按清单文件认登记：ROOT 与 JOBS 拼起来是同一个文件就算（status 列的 ROOT/JOBS 从哪里断开都行，目录已删也撤得掉），只删这一条；已归还的主机经与它共用 worker_home 的在用主机代办（不连已归还的那台）
labmon worker clean ext-4090|pool[:<池id>] [--project proj] [--cache] [--scratch] [--dry-run] [--yes]
                                                          # 仅清理 <LABMON_LOCAL>/{cache,jobs} 自管缓存与已结束任务的临时目录（跳过运行中任务），默认 --dry-run 仅列清单，显式 --yes 才删，绝不触碰 projects/ 产物；共有池入口按池内在线在用主机汇总清理，普通用户必须指定本人 --project（#535）
labmon worker reset-hist 29|pool|all --project proj (--tag heavy | --name train_a | --all-tags)
                                                          # 写入轻量时间戳水印（<worker_home>/hist_reset.json），使该类任务（或 --all-tags 全项目）水印之前的资源峰值（ram/vram/cores）与 OOM 下限失效，绝不删 usage.jsonl，不影响时间线、公平份额与时长（#300/#784）
labmon worker stop 29                                    # 停 worker；运行中的任务继续跑，下次启动时接管
```

临时指令（`labmon pause` 等）与单元申请见下文各节。

## 装在哪、写什么

worker 装在主机的 `worker_home`（缺省 `<data_root>/labmon`，`data_root` 缺省 `/root/data1/alice`；共享盘上一份各主机共用，主机清单里可改）。
登记、状态和日志在 `hosts/<主机>/` 下：

| 文件 | 内容 |
|---|---|
| `queues/<目录哈希>.json` | 队列登记（目录、清单、项目、停法、限定的卡）；不许两条共用状态目录 |
| `status.json` | 每轮写的状态：主机容量、GPU 进程归属、运行中 / 等待中 / 旧 `gpu_queue.sh` 的任务、各队列、推演 `plan`、还会跑的任务 `todo`（见[依赖](#依赖)）、公平份额 `share`、本地依赖 `local`、存储、临时指令。看板探针读它；字段是看板 ↔ worker 的契约（`tests/test_contract.py`） |
| `usage.jsonl` | 每个任务结束一行（见“用量”） |
| `gang.json` | 本机成组的成员此刻怎样（等着、已留好、在跑）与近一天的结果；同组在别的主机上的 worker 读它（见[成组](#成组)）。没有成组的行时不建 |
| `press.jsonl` | 主机的 CPU 与读写压力每 5 分钟一行，留 14 天（见“用量”）；共享盘延迟的基线按它算，在共享盘上，容器重启不丢 |
| `events.jsonl` | 结构化事件（见“事件”） |
| `worker.log` | 文字日志（主机页的「worker 日志」）；出错崩掉时出错位置在这里 |
| `overrides.json` | 临时指令；`overrides.json.lock`、`events.jsonl.lock` 是读改写的文件锁 |
| `limits.json` | tag 上限（`labmon worker limit`） |
| `eta.json`、`sched.json`、`returned.json`、`hist_shared.json`、`deps_board.json` | 看板写来的（仅主节点下发；SSH 主机经同一条 SSH 的 stdin 管道落盘，避开 `ARG_MAX`；出站 Agent 主机随 `POST /api/agent/sync` 响应原子下发）：运行中任务的预计结束（`jobs`）与其中真正按日志进度外推的任务键（`prog`，#149）；调度设置（主机清单的 `[sched]`，加上各项目算在谁名下的 `owner`，属于共有算力池的主机另带所属池标识 `pool`（#498）、池成员主机 `pool_hosts`（份额只算它们的，#683）及按成员权重的 `person_weight`（#455），要领共享清单的（池内成员、同共享盘借来的主机、领同盘域的主机）另带 `claim`（[「共享队列」](#共享队列)，#671），个人共享独立机另带授权项目白名单 `allowed_projects` 与机主本人项目集合 `owner_projects`（取消共享或非个人机显式写 `null` 清除，#481），独立机另含 `standalone`、`disk_*`、`cpu_quota`、`mem_quota_gb`、`vram_quota_gb`、`allow_shared_gpu`、`mps_vram_gb`，配置了 `lease_until` 的非 SCM 外租机另含自动准入截止 `lease_deadline`，#421）；主机清单里已归还的主机（依赖与推演不让它们挡）；独立主机专用的跨机裁剪历史 `hist_shared.json`（仅喂 `estimate`/`duration`，并透传本机项目的 `resets` 水印，与公平份额、依赖、盘写入统计严格隔离，#114、#300、#402）；全类 worker 主机跨主机依赖中转快照 `deps_board.json`（由 `waits.board_deps_snapshot` + `overview._deps_board_payload` 按 `home` 域去重与权限裁剪生成，纯单共享盘集群零写盘，仅含外部主机与 Colab 上游任务状态及外部车道拓扑，#731） |
| `../hist_reset.json`（位于 `worker_home` 根） | 显式历史峰值水印（`labmon worker reset-hist`，#300/#784）：按 `(project, tag, base_name, all_tags)` 记时间戳 `t`（`all_tags: true` 表示按项目全清全部 tag），仅在 `estimate` 与 `cpu_hist_rows` 过滤早于水印的旧记录，90 天自动清理陈旧规则；同一共享盘共用一份 |
| `stopped` | `labmon worker stop` 的标记：看板见到它不自动拉起 |

容器本地盘上 labmon 管的目录是 `/tmp/labmon/`（独立主机缺省 `<data_root>/.tmp/`）：单格临时目录、项目缓存、单元申请的交换文件（见下）。独立主机另用 `WorkDisk`（复用 `Disk` 限速与 `follow_symlinks=False`）仅扫描 `<data_root>`，并开启 `disk_gate` 准入闸门（默认预警 `20 GiB`、停止线 `10 GiB` + `2 GiB` 滞回，触发时只拦新任务、不杀在跑任务）；独立模式下 `peers()` 不扫别机，跨主机 `after=`/`afterany=` 由看板中转的 `deps_board.json` 统一放行与推演（#731），跨主机 `gang=` 成组仍需共享盘并由 `gang_block` 显式提示。在 WSL2 下检测到 `data_root` 落在 `/mnt/[a-z]/`（Windows 9p 挂载）时，`worker status`、`labmon check`、`labmon host test` 与外部主机抽屉会给出性能风险提醒并建议迁到 Linux ext4 目录（不硬阻断）。

**macOS 轻量 POSIX 模式与 Apple Silicon MPS（#114）**：
- `workerctl` 启动 worker 改用 `labmon_worker.py run --daemon`（Python `start_new_session=True` + 忽略 `SIGHUP`），去掉对 Linux `setsid` 的硬依赖，同时兼容 BSD/macOS `base64 -d/-D`。
- 在无 `/proc` / cgroup / `nvidia-smi` 的 macOS 上，worker 自动回退轻量 POSIX 采集：`ps -ax`（按 `ppid + pgid` 归集，显式置 `sid=None` 避开 macOS `ps -o sess=0`、保留 `rss` 与 `ticks` 差分算 `cpu_used`）+ `vm_stat` + `sysctl`（`hw.memsize` / `hw.ncpu` / `kern.boottime`）+ `os.statvfs`。
- **桌面留核保护与主机防卡顿软上限**：macOS 缺省保留 `MACOS_RESERVE_CPUS = 2` 核给系统桌面（`cpu_quota = max(1, nproc - 2)`，`cpu_quota_src = "macos_default"`），可通过主机 `cpu_quota` 配置调大到 `nproc` 或调小（`sched.json` 免重启生效）；小于 `64 GiB` 的机器内存准入余量按 `min(8, max(1, 0.125 × limit))` 适配。个人本机与共享固定机还可配可选软上限 `mem_quota_gb`（封顶 `mem_room()` 内存准入）与 `vram_quota_gb`（封顶 `snapshot()` 单卡可用显存上限），均经 `sched.json` 与环境变量免重启即时生效，避免实验把个人电脑拖卡（#402）。
- **Apple Silicon MPS 单逻辑卡保守准入**：检测到 `Darwin` + `arm64` 且无 `nvidia-smi` 时暴露单逻辑 MPS 卡（`uuid = "mps-0"`, `backend = "mps"`, `util = null`）：保守容量 `min(0.65 × 总内存, max(1, 总内存 − 4 GiB))`（可经 `mps_vram_gb` 覆盖），可用显存按系统统一内存余量 `max(0, total − anon)` 与容量取小，跳过 `unacct_vram` 且不误报 `gpu_idle`；**默认单卡互斥**（`WHY["mps_busy"]`，真放行/推演/`fit` 一致；`gpus=0` 纯 CPU 任务照常并发），日志匹配 `MPS backend out of memory` 记为 `vram` OOM；Intel Mac 或无 GPU 时请求 `gpus>0` 报 `本机无可用 GPU（仅支持 gpus=0 纯 CPU 任务）`，不误报 `nvidia-smi`。

**原生 Windows Worker（不依赖 WSL2，#403）**：
- 同一套 `labmon/worker/` 经薄 OS 适配层 `labmon/worker/osutil.py`（纯 Python 3.8+ 标准库 + `ctypes` + `nvidia-smi`，零第三方依赖）直接运行在原生 Windows（个人机或实验室固定 Windows GPU 服务器）：
  - **跨平台文件锁与原子写盘**：移除顶层 `import fcntl`，Windows 经 Win32 `LockFileEx`（缺失句柄时回退 `msvcrt.locking`）实现互斥锁，原子替换对短暂共享读冲突做短退避重试；
  - **进程树与 Win32 Job Object**：队列任务以 `CREATE_NEW_PROCESS_GROUP` 启动并绑定 Win32 Job Object（`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`）；优雅停发 `CTRL_BREAK_EVENT`，宽限期满后经 `TerminateJobObject` 原子清理整棵训练子进程树；worker 正常退出或 `--replace` 升级前对存活任务调用 `detach()` 清除 `KILL_ON_JOB_CLOSE` 后释放句柄，保证在跑任务不中断并可由新 worker 无缝接管；`--daemon` 使用 `CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW`，`worker stop`/`--replace` 经 `hosts/<主机>/stop.req` + `stopped` 通知后台 worker 优雅退出；
  - **低优先级防桌面卡顿**：现有 `cpu_only_nice`（纯 CPU 任务降优先级）及环境变量 `LABMON_LOW_PRIORITY=1` 在 Windows 上统一映射为 `BELOW_NORMAL_PRIORITY_CLASS`，与同一套 `sched.py` 配额/内存余量准入协同工作；
  - **纯 Python `.env`、大小写规范合并、`PY` 环境 `Path` 自动注入与 PowerShell / cmd 执行**：摆脱对 `bash -c` 的依赖，纯 Python 解析 `.env`（兼容 `export`、单双引号、转义、注释、变量展开与 CRLF）；Windows 下合并 `.env` 与系统环境按大小写不敏感规范化（保留既有键名如 `Path` 不产生 `Path`/`PATH` 双键冲突，`$PATH`/`$Path` 展开均命中既有 `Path`）；当 `.env` 的 `PY` 指向存在的 Windows `python.exe` 时，自动将 `dirname(PY)` 及同级存在的 `Scripts`、`Library\bin` 去重前置注入任务进程 `Path`（零额外配置，兼容 conda / venv / uv，无需 `conda activate`）；默认经 PowerShell 执行清单命令并可靠写入 `<名称>.rc`，可设 `LABMON_WIN_SHELL=cmd` 切至 `cmd.exe`。多项目共用数据集/权重时推荐在 `.env` 通过 `DATA_DIR`、`WEIGHTS_DIR`、`HF_HOME`、`TORCH_HOME` 等环境变量传递路径，替代需要管理员或开发者模式提权的 `mklink` 软链接；PowerShell 5.1 不支持 `&&` / `||` 链式运算符，多步命令请改用 `;` 配合 `$LASTEXITCODE` 检查、封装进 Python 脚本或拆为带 `after=` 的独立任务行（#420）；
  - **Win32 资源、进程与磁盘采集**：GPU 复用 `nvidia-smi`（兜底查找 `System32` / `NVSMI` 目录）；内存、全机 CPU、开机时刻与进程树经 `ctypes` 调用 `GlobalMemoryStatusEx`、`GetSystemTimes`、`GetTickCount64`、`CreateToolhelp32Snapshot`、`GetProcessTimes`、`GetProcessMemoryInfo` 接入 `host_info` / `scan_procs` / `mem_of` / `cpu_since`；磁盘余量统一经 `shutil.disk_usage`，扫描无 `st_blocks` 时回退 `st_size`；`worker.pure.norm_path`/`list_path`/`same_list` 统一规整 `C:\...` 与 `C:/...` 盘符路径；Windows 默认旁路 `keepalive.py`（`no_ka=True`）；
  - **常驻计划任务与出站 Agent 衔接**：安装与卸载方式见 [deploy.md「原生 Windows Worker 常驻计划任务」](deploy.md#原生-windows-worker-常驻计划任务不依赖-wsl2)；`labmon_agent.py install/uninstall` 已原生支持 Windows Task Scheduler 无弹窗计划任务（默认免提权 `AtLogOn`，可选 `--at-startup` 注册当前用户 S4U 开机自启；直接以 `pythonw.exe` 启动并通过极薄稳定入口跨 `labmon update` 复用最新版本，token 经 `icacls` 仅限当前用户访问，自动附 `--log-file` 5 MiB 轮转落盘），并全平台透传 `--python`、`--worker-home` 与 `--tls-server-name <主机名或 IP>`（或 `LABMON_TLS_SERVER_NAME`，在不降低 CA 与 `check_hostname=True` 校验的前提下指定 HTTPS 握手与 SAN 校验名）。

## 清单与状态

沿用 `gpu_queue` 的约定，看板不用改：

- 清单每行 `名称|命令`，`#` 开头是注释；每启动一个任务前重读，插队、追加就改清单（整体替换文件，写临时文件再 `mv`）。
- 同名 `.env` 在 ROOT 下用 bash 读入，读入时 `set -a`，赋值即导出（`PY=…` 不必再写 `export`）。worker 另外导出 `QUEUE_ROOT`、`PYTHONUNBUFFERED=1`，并清掉 `PYTHONPATH`（需要就在 `.env` 里设）；同时经 `worker.pure.apply_task_env`（常规 worker、C4 Colab 临时 Agent worker 与 `slot` 单元共用唯一口径，#721、#739）统一注入只读环境变量 `LABMON_PROJ`（当前任务在本机上的项目工作目录绝对路径）与 `LABMON_SHARED`（共享盘主机为共享盘根绝对路径 `DATA_ROOT`，Colab 临时 Agent 传 `--drive-root` 时为挂载 Drive 根绝对路径，独立本机盘主机或未传时为空字符串 `""`，绝不虚构不存在的共享路径），`.env` 与任务脚本均可直接读取，避免按主机类别硬编码路径。
- 状态目录（`.env` 的 `QUEUE_STATE`）里有 `lock`、`current`（一行一个在跑的任务，`名称 PID 开始日期 开始时刻 放行的主机 [a<N>] t<epoch>`；串行清单只有一行，[并行清单](#并行清单)有几行；旧 `gpu_queue.sh` 与 11-10 前的 worker 不写主机，算力池共享队列（#581）的认领行带第 6 段 `a<N>` 表示认领次数，尾部 `t<epoch>` 为无歧义 UTC epoch 秒，同时保持前 4 段与旧版 `strptime` 滚动升级兼容，#843）、`<名称>.done` / `.failed` / `.rc`（共享队列另有待核验的 `<名称>.verify`：不进窗口、等项目方重试）、`queue.log`（每行开头带明确时区偏移，#843）；`paused` 存在时不启动新任务。日志目录是 `QUEUE_LOGS`。
- 同一条清单登记在两台时（借来的主机还了再借回、自用主机恢复时旧登记还在，#88），`current` 是别的主机放行的、看板又没说那台已归还，这台一概不动它（`run_elsewhere`）：不接管、不收尾、不放行这条清单，
  等那台的 worker 自己收尾；那台 worker 不在也一样（判断不了就不动），等待原因写明、状态里等待项带 `elsewhere`（`[主机, 任务]`），事件记一条。那台已不在、任务确定没了时删掉 `current`，这台下一轮接着跑。
  旧格式的 `current`（没写主机）按别的主机状态里的 `running` 认。看板标成已归还的主机上放的，照旧当容器没了：有 `.rc` 的按它记账，没有的记中断、重排。
  开跑前再看一次 `current`，已有（别的主机刚放了）就这次不放。
- **一条清单只归一台**（#95）：`worker add` 把同一 worker_home 下别的主机（含已归还的、主机清单里已没有的）上同一条清单的登记搬过来，两边的事件里各记一条；
  原主机手上正在跑的照样跑完、由它自己收尾（它的 worker 重启了也照样接管，`adopt_left`；`run --replace` 升级时按旧 worker 退出前最后一轮写下的状态找），这台按 `current` 等它跑完再接着放，输出里写明。若原队列已被摘除且状态目录（含 `current`）被用户删除，但本机原 PID 仍存活且命令行匹配 `labmon-job:<任务名>`，重启时 `adopt_left` 仍将其重新纳入 `running` 继续记账与监控，不重建已删状态目录；退出收尾时安全跳过写 `.done`/`.failed`/`current`/`queue.log`，正常释放记账并记录 `worker.log`、`end` 事件与 `usage.jsonl`（#310）。进程已死且无 `current` 时不误接管也不误报中断。
  只删比这次登记旧的（按共享盘上登记文件的修改时间，各台同一个时钟）：别处刚登记了更晚的，这次让给那边、退出码 2，两个会话同时登记到两台不会互相删光。
  共用状态目录的检查也跨主机（含算力池的共享登记目录，#314）：`worker add` 在共享盘登记锁内经 `queue_state_conflict` 复核（用 `same_list` 排除同一清单本身重登记/搬主机），若同 `worker_home`（或同独立主机）已有另一条不同清单使用相同规整 `QUEUE_STATE` 直接拒绝，看板 `POST /api/worker/add` 统一返回 HTTP 409 并提醒修改清单旁 `.env` 中的 `QUEUE_STATE`；采集侧 `collect._state_dir_dup_alerts` 对历史遗留或登记后手动改 `.env` 导致的多车道共用 `state_dir` 产出 `state_dir_dup:<state_dir>`（`to="agent"`）兜底告警。查、写、比、删整段在共享盘上同一把锁里（`<worker_home>/hosts/registry.lock`），两个会话同时登记不会按过期的比较互删；
  worker 开跑一个任务时，从核登记还在、没有 `current` 到写下 `current` 也在这把锁里，搬登记插不到中间，新主机看得到原主机刚放的那个。
  搬来以后原主机还在跑的那个任务，项目页照样显示在跑、有进度：看板探针认 `current` 里放行的主机，不是这台的不查 PID（那是别的容器的），按在跑算。
  两台都登记着（旧版留下的）时，较旧的那台在较新的那台在用（worker 在、没 stop 过）期间不碰这条清单，状态里也不列，事件记一次；要在这台跑就再 `worker add` 一次。
  开跑前再核一次登记文件还在，这一轮刚被搬走的不放。看板上的「换到其他主机」就是逐条在目标主机上 `worker add`（[workbench.md「搬、移除队列登记」](workbench.md#搬移除队列登记)）。
- 任务在自己的会话里运行，退出码写进 `<名称>.rc`。完成留 `.done`；失败或被终止（退出码 130 / 137 / 143）留 `.failed` 并跳过，修好后经 `labmon queue retry` 受控重跑（在清单锁内校验无环、删除 `.failed`/`.verify`/`.rc` 并触碰清单唤醒休眠队列，#409）。
- **算力池共享队列的逐行认领**（#581）：见下面[「共享队列」](#共享队列)。
### 共享队列

池里的清单一律登记在 `hosts/<池伪主机 id>/shared/`（#581；#671 PR4a 起池只用共享队列，[fleet.md「共有型算力池」](fleet.md)）；同一共享盘上项目可用的几台一起领的清单登记在域 `hosts/domain/shared/`（#671 B4，见下面「域」）。按看板写进 `sched.json` 的 `claim`（`[{pool, projects}]`，看板 `pool.claim_sources` 算）从这些池的共享清单读进自己的车道（`shared_sources` / `shared_regs`），逐行认领，不再整条落到一台。池内每台领自己池的全部（`projects` 为 `null`）；同一共享盘上直接借来的组内服务器只领借用项目的（见下面「借来的主机」）；独立主机、自动接入的组员服务器不领：

- **认领与并发撞车静默跳过**：开跑前在清单短锁（清单旁的 `<清单>.lock`，与 `labmon queue` 各远端脚本同一把）里重读清单正文、`current` 与标记（这一轮开头读到的可能已被改清单、改 `par` 或别的主机认领改过），核对这一行还在清单里、没被领走、没有 `.done` / `.failed` / `.verify`，且全池已认领行数小于清单此刻声明的 `par`（`par=N` 是这条清单全池合计同时跑几行，缺省 1 = 串行）。都满足就把状态目录 `attempts.json` 里这一行的次数加一，写下启动中的一行（PID 记 0、第 6 段 `a<N>`），放锁、起进程，再进锁把 PID 0 换成真 PID（启动握手；锁不上时下一轮补做）。多机并发认领同一行遇正常撞车（刚被别的主机领走、刚标完、全池刚跑满 `par` 或行已移出清单）时，经 `queue.claim_try` + `sched.SKIP` **静默跳过**并在同一轮继续看下一行，不虚增虚拟充电、不写入 `waiting` 也不发瞬态 `wait` 事件噪音；清单读不到、`attempts.json` 损坏或锁报错等真故障仍正常写入 `waiting`（#798）。行落哪台由各台现有准入决定；行序只是领取的先后，`par>1` 要严格先后写 `after=`。
- **多机单点预约排空（保留 `exclusive=host|gpu`，#798）**：共有算力池与同盘域的共享清单完整保留 `exclusive=host` 与 `exclusive=gpu`（满足科研开销/耗时评估 benchmark），但不允许单条独占或超 `wait_cap_min` 大任务在全池 $M$ 台主机上同时写 `excl_hold` / `barrier` 锁卡陪等。每轮进入 `admit` 前，各主机经 `Worker.assign_pool_holds` 基于本机实时在跑快照与全池健康 peer 的 `shared_room`（仅取此刻在跑任务 `nrun` 并还原外部进程与 `other_cpu`），复用唯一准入核心 `sched._place` 计算每台主机自其自身时钟起的相对最早可满足等待秒数，再经 `pure.pool_hold_pick`（60 秒向上分桶 + 2 分钟滞回 + host id 确定性 tie-break，若另有一台已立即可用则不等滞回直接切给空机）选出全池唯一 1 台预约主机：只有该主机承接 `excl_hold` / `barrier` 排空并在腾空前允许已知估时短任务回填（整机独占运行期间按整机全卡数计入竞争期 `c_spans`），其余 $M-1$ 台标 `no_hold` 不留卡、不成屏障、不闪停保活、照常满速跑全池其他任务（若此刻直接放得下仍照常抢跑零延迟）。被选主机中途掉线、满盘（`disk_gate`）、内存闸门（`gate`）、被 `drain`/`pause`、借用整机退让、缺少该行无法补齐的本地依赖（`waiting[].miss`）或出现外部进程/赶不上截止时，自动切到次快健康主机。预约状态以 `pool_holds` 写入 `status.json` 供跨机滞回与重启恢复，看板视图层经 `users.VIEW_INTERNAL` 剥离不外泄。
- **窗口**：别的主机认领着的行只排出本机窗口，不挡整条清单，`todo` 不把它们算进本机待跑；所在主机失联、看板没说归还的那几行冻结着照样列在 `todo` 里（`frozen`），依赖按还会跑等、不报找不到（这是 worker 按读到的 peers 判的，只用于推演；项目页的「冻结」看板另按 `--force` 的门槛判，见 [workbench.md](workbench.md)）。本机领不到行（剩下的行都已被别的成员认领，或全池已跑满 `par`、还有行等着腾出一格）是这条清单在正常跑，同单机并行清单跑满窗口一样不报等待，看板的「队列受阻」不列它（#635）。还没认领的行在积压推演机的 `plan` 里排着、项目页照样写预计开始；所在主机失联占着并行数的，由推演的“排不上”原因与项目页的「冻结」说。共享清单只有暂停（状态目录有 `paused`）、目录不在这类整条被挡的才在各成员上报等待。池外主机的行 `after=` 共享清单还没认领的行时，预计何时满足取积压推演机推演里的那一条（不随哪台状态更新来回变）。
- **推演（积压按各消费者的容量一起推，只推一次）**（#671）：别的主机认领着的行只在认领它的那台推演里；还没认领的行（积压）不进任何一台的主推演（`simulate`）。
  - **容量快照**：各消费者（池内成员与借来认领的主机）把本机这一轮推演口径的快照写进状态顶层的 `shared_room`（`forecast.shared_room`，不另推）：准入核心 `place` 要读的快照字段原样报，各张卡的显存上限与空闲（`sim_snapshot` 口径：已扣 labmon 之外的与给对方留的，配了 `vram_quota_gb` 的按配额）、不放的卡（停不了的保活、对方持续超出预留、外部占卡暂停放行）与 MPS 卡的标记，卡数、CPU 记账上限与 labmon 全停时还能给的核，内存（全停时能给的、余量与上限），`tag=` 上限，截止（约定归还、续租，`[时刻, 没估时的放不放]`）；再加本机 `plan` 里还没跑完的各行的记账，逐行报、不合并（开始与预计结束、卡与各卡显存、内存、核、用几张卡、独占、tag、是不是占位任务与不占资源的监督进程；从 `simulate` 的记账行取，不从展示结果拼；不占资源的占位任务不报）。每台几十行，状态多 1–3 KB。本机推演里等着积压的行（`after=` 共享清单还没认领的行，隔几层也算，中间隔着别的积压也算）照常报，另标它在等哪几条积压（`wait`）：积压推演只在放这几条时不算它占着（它本来要等它们跑完才开跑，算进去就成了依赖反馈、几遍推演越推越晚），对别的积压照常占着，后面的积压不会把它的卡再用一遍。各条清单另报两项（`shared_lists[]`）：`take` 这台领不领它（有要领的行，没被持久的临时指令挡住：项目暂停、主机 drain、只给别的项目用、到期；没有整机持续被对方占着；不是来源已撤只收尾的），推演机只派给领的台，哪一行放不放得下（含约定前跑不完）由 `place` 逐行判，第一行放不下不排除整台；`next` 这台最早何时能接它的一行（`forecast.backlog_next`：各类行按 `spec_key` 去重、同样经 `place` 判取最早，跳过占位任务与成组的、不算依赖；不领的为空），只用来挑推演机。
  - **积压推演机（按池选一台）**：各台按同一规则（`forecast.pool_cands` 拼候选、`pure.backlog_host` 挑）选：候选是读这个池全部项目的消费者（`pure.consumes` 的 `whole`，即池内成员；借来只领个别项目的读不到别的项目的清单，不当候选，成员都不在时才退回领着这个池的任一台），各取它在本池各条清单里最早的 `next`，选最早的那台，同时刻按主机 id，现任比最早的晚不到 10 分钟（`SHQ_FC_HYST_S`）不换。池里各条清单的积压都由它在同一次推演里推，容量全池共用、同一台的卡只记一份账（以前按清单各选一台，几台推演机会重复预约同一台的卡）；本机被临时指令挡住的清单它照样推，只是不派给自己。各条状态的 `fc` 照写（同池的是同一台）。它把本机与别的消费者上一轮报的快照各拼回一份（`forecast._RoomHost`），按“最早能放下的那台领下一行、到这一行预计跑完再空出来”用离散事件时钟推进（`forecast.backlog_sched` 调 `pure.event_clock`，列表调度；同 Slurm 分区队列与回填：行不预先绑到哪台，回填只用来估时刻、不搬行）。放不放得下、放到哪几张卡由准入核心 `sched.place` 判，不另写规则：一行在某台从 t 起跑到预计结束，这段时间里与它重叠的本机 `plan` 的行（含还没开跑的，插空的不挡已排的行开跑）与积压已排上的行都原样当在跑的，显存（`card_free`、`card_need`）、内存、CPU 记账（含 GPU 任务的保底核，`cpu_free_for` 按行认 GPU 与纯 CPU）、GPU 独占与整机独占、MPS 卡、`tag=` 上限、截止（借来的主机约定前跑不完的不派给它）都照真放行；几条清单在同一台上的行记进同一份快照。窗口与认领一样是清单顺序里前 `par` − 全池在跑数 行（别处认领着的行按它所在那台 `plan` 里的预计结束占着，所在主机失联的不知道何时跑完，写“排不上”），写了依赖的等依赖满足，占位任务不占卡、同样要有领它的台（经 `place`，消费者都被挡住时不排出时刻），成组的行（`gang=`，交给算力池的清单本来不收）不排、写原因；同一时刻多条共享清单竞争时复用真放行的公平份额（`sched.fair_key`、`pure.person_use`、`sched.contended_from`、`sched.usage_cuse`、`sched.charge_hours`、`sched.starve_s`，#799）：按人合并同人多清单并按人员权重与竞争期人层用量排序，同人项目间按 `focus` 与项目层全量用量 ÷ 权重排，等满防饿死门槛的非占位行排前。时长按推演机自己的估计，开跑时按同卡上的任务数取（`forecast.dur_on`，同 `simulate`；同卡任务多、时长变长的按变长后的结束再看一次重叠的行）。同一类行（`forecast.spec_key`：`job_spec` 里除身份、依赖与开跑后的时长函数外的全部字段，随 `job_spec` 自动跟上）在一台放不下时，到那台下一次腾出资源（本机的行或积压排上的行跑完）之前不再问 `place`。结果进推演机的 `plan`，只是展示与依赖用的估计，不驱动任何挪动，估不准只影响时刻文字。
  - **积压推演不建模的约束**（要本机此刻的实况、各台快照里给不了的；真放行照样守，审查按这份清单核）：
    - 留卡与屏障回填（`holds`、`admit` 的屏障）：独占行轮到时留卡、等满 `wait_cap` 的成为屏障，都不推；
    - 与本机车道的穿插及动态保底核：多条共享清单之间已按与真放行同源的公平份额、按人合并与人员权重排（#799），但积压推演只往本机 `plan` 留下的空当里放、不插到本机已排的行前面（本机的行按本机推演的时刻与时长不动），且不模拟同一轮待跑 GPU 请求的动态保底核（`gpu_dyn_reserve`）；
    - labmon 之外的进程（`intruders` 的对方进程、旧 `gpu_queue.sh` 任务）、外部占卡与对方超出预留的变化（按各台此刻报的当一直这样）、并行清单的加行门槛（`gpar`、`card_cap`）、成组；
    - 一台同时领几个池的共享清单（池内成员又被借进别的池）时，各池的推演机各推各的，这台的卡可能被两个池的积压各算一次。
    - [调 par 提示](#调-par-提示)的“早多少”用同一份积压推演换 `par` 再推，上面这些同样不建模。
  - 别的成员只推自己的车道与认领着的行，不再另推一遍（以前的 `probes`）。清单暂停着（状态目录有 `paused`）时积压不推，在跑的照推。本机这一轮没出放行请求（全池 `par` 被别处占满、本机一行都没在跑）时，挡放的持久临时指令照样查，同出了请求的车道一个口径：挡住的这台 `take` 为假、`next` 为空，推演机不派给它，选推演机时也换到没挡住的那台。看板项目页排队行的预计时刻取推演机的这一份，不再按单机串行接一遍。
- **负载与挪行**：按主机算的负载（`other_load`、池放行的忙闲估计、主机页占用与租期前跑不完）不算积压（`pure.pool_backlog`），只算本机在跑的。共享清单的行去处在开跑时由各消费者的真放行定，要多领的主机由看板写进 `claim`；待核验的行 `todo` 另列 `verify`，推演不排、不算进整批，冻结着的行算结束时刻未知（这条清单整批完工也未知，依赖不当它会准时满足）。手工把行挪出共享清单（`labmon queue move` 源是共享清单）时，先只读预检源与目标，再在同一把清单锁里核对并剪掉（先剪源、再写目标；写目标失败按预读的原行各回原位置），中间领这条清单的各台认领不到这几行。每一步写都按名称 + 整行幂等，回包丢了原样再发、再按内容核（经代办主机执行时前一台连接中途断了、换下一台才被拒的，同样按内容核，不当成明确没做），核不清就报错列出原行并记一条 `move_unresolved`（[api.md](api.md) 的 `queue/move`）。
- **`fit --list`**：认得共享登记目录里的清单，只回一句“池内各台逐行认领，不用拆清单开车道，要多跑几行调 `par`”。
- **收尾**：在锁内核对自己那一行（名称、主机、attempt；启动中的 PID 0 也认）还在，才写标记并删行；删行是提交点，退出码在删行之后才清（删行写不下时退出码还在，重试、接管或代收按它再提交一次）。退出码写 `<名称>.a<N>.rc`，旧一次认领晚到的退出码不会被新的一次读到。这一格结果的清单日志与事件（完成、失败、人工终止、被挤掉、停下重排）、`needs=` 写共享盘主副本、清本地临时、成组同伴看到的结果，以及用量行，都在结果提交（锁内核对身份写下标记）之后才做（`after_commit`）；提交前一刻被收回的按作废记，只记一条“结果作废”。锁不上时那一行留着，结果记在 `unsettled`，每轮收尾之后重试（`drain_unsettled`，不靠 `current` 里那一行还在）：提交了照上面做；身份已不在（被收回、被代收）的不写标记，成组按停下算，用量行照记、按作废记（`requeued`、`fenced`）。还没开跑就记失败的（认领后没起来；成组的同伴先失败了、这一行还在队首等着）同样在锁内提交：认领了的核对那一行还在，没认领过的核对此刻没有主机认领、也没标完；没提交的不记 `.failed`、不记失败事件，成组按停下算，用量行按停下重排记。
- **借来的主机**（#671）：同一个 `worker_home` 上直接借来的组内服务器，worker 报了 `caps` 里的 `shq2` 时，看板把借用项目（`borrow_for` 与项目可用算力范围的交集，只给借用人自己的项目）在各池里的共享清单写进它的 `claim`，它和池内各台一样在清单锁里逐行认领，`par=N` 是全部消费者合计。借用约束照旧由它的真放行守住：给对方留的、对方回来用了、约定归还前跑不完的（`deadline` 的 `borrow`）都不领，留在清单里由池接着领。借用进入归还阶段（要还、到了约定时间）起看板从 `claim` 里去掉它；手上还有认领行在跑的那条清单照旧带上、标 `drain`（状态 `shared_lists[].drain`）：在跑的照常跑完、在锁里核对身份收尾，不再认领新行，不当积压推演机；这期间 worker 重启时按上一份状态 `running[].shared` 认出这些行仍属共享清单，照样接管、在锁里收尾。「现在停」走原来的 `pause --now`，认领行按停法停下、作废重排，池接着领。借来的主机换了容器、还掉后同一 id 又成了持有人自己的服务器（看板不算归还）时，它留在 `current` 里的认领行没人收：那台的状态比认领晚、已不领这条清单（`pure.consumes` 按池与这条的项目问：不领这个池，或领着这个池但 `shared_scope` 里没有这个项目，比如借给的项目改了）、在跑里也没有这一行，池内任一台在锁内代收（`Worker.orphan_claim`，没有退出码的记 `.verify`）。旧版看板只写 `pool`、没有 `claim` 时，池内成员照旧领自己池的，借来的不领（兼容到 2026-12-18）。
- **域**（#671 B4）：同一个 `worker_home` 上、一个项目可用算力里的几台主机一起领的共享清单，登记在 `hosts/domain/shared/`（`labmon queue new domain …` 或 `worker add domain ROOT JOBS --project P`，看板按项目定在哪块盘）。协议与池的共享清单一样（认领、`par=N` 几台合计、收尾、代收、待核验），只是谁来领不同：看板给这块盘上有这个项目域清单、这台在这个项目可用算力里（自用主机，或借来且借给了这个项目、没进入归还阶段）、worker 报了 `caps` 里 `dom1` 的主机在 `claim` 里写 `{pool: "domain", projects: [...]}`；池内成员同样可以另领域里的项目。独立主机、出站 Agent 主机、自动接入的组员服务器不领。积压推演机按（域, 项目）各选一台（`forecast.backlog_group`）：同一块盘上几个项目的推演机可能把同一批卡各算一遍，只影响预计时刻，真放行照样过准入。目录围栏照守：域里会领这个项目的主机在配了 `user_root_prefix` 的池里时，普通用户往域里新建、登记、搬清单都要放在那个池给的目录下（`queuectl.domain_fence_pools`）。**一个项目的域只在一块盘上**（#699）：项目在看板上已有域登记时，域盘就是登记所在的那块，看、调、撤已有清单（`queue ls/par/add/rm/move/kill/retry`、`worker rm`、页面上撤回与搬走）都在这块盘上做，不信请求里带的盘，也不看眼下可用算力落在哪块盘；新建（`queue new`、`worker add`、搬进域）也只落在这块盘上，可用算力里已没有这块盘上的主机时报错，要换盘先把旧的撤掉或搬走（刚撤的等下一轮采集）。还没有域登记时按可用算力定盘，要都在同一块盘上。定盘只有 `pool.domain_home` 一处。登记分在两块盘上（只会是快照没跟上时两次新建撞在一起）时不猜：同一条清单两块盘上都有的各项操作都报错，只在一块盘上的那条可以单独撤掉或搬走。看板项目页读域清单也按这一轮看到的登记定盘（换盘后旧车道留着的那段时间不决定新清单由哪块盘上的主机代读）；`queue kill domain` 除了域盘上眼下能领新行的主机，也在快照里在跑本项目域行的主机上找（已从可用算力里去掉、还在收尾的）。
- **失联与待核验**：放它的主机失联、看板没说归还时，这一行冻结，别的主机不动它。看板标了归还（`returned.json`）的，池内任一台在锁内代为收尾：有本次退出码的按它记 `.done` / `.failed`，并在那台的 `usage.jsonl` 补一行结果记录（`proxy` 是代收的主机，`min` 0、`gpus` []、`cards` 0，估计与公平份额都不用它；那台已记过这一格的不补），池外主机的 `after=项目/任务` 据此认它；没有退出码的记 `<名称>.verify`（JSON：attempt、主机、时刻、原因）。本机 worker 重启接管时，进程已不在又没有退出码的（容器重启、续租、启动握手没做完）同样记 `.verify`。待核验的行不进窗口、不自动重跑，等项目方核对输出后 `labmon queue retry`。
- **显式重试与隔离**：`labmon queue retry --job <名>` 清掉 `.verify`；所在主机失联满 10 分钟或已归还的认领行要加 `--force`，在锁内删掉它那一行收回（[api.md](api.md) 的 `/api/queue/retry`）。旧 owner 回来时核不到自己那一行（确实读到 `current`、里面没有它才算，共享盘一时读不了不算）：还在跑的按人工终止的办法停下（SIGTERM，宽限后 SIGKILL；worker 停着时被收回的，重启后从上一份状态接管进来再停），结果作废，不写标记，用量行记 `rc: null`、`requeued: true`、`fenced: true`（依赖、估时与看板都按停下重排看，不拿它盖掉新一次认领的结果）。
- **登记到池**：`worker add pool[:<id>]` 在登记锁里直接写 `hosts/<池>/shared/`（#671 PR4a 起池只用共享队列，`--pool` 已删），同一条清单在某台上的旧登记一并搬走（同一个文件名，状态目录不变）。清单 `current` 里还有行在跑、跑它的主机（已归还的不算）状态没报 `caps: ["shq1"]`，或没报会读这个项目在这个池里的共享登记（`pure.consumes`）的不收（退出码 2）：那台收尾时会按整条的办法不加锁改 `current`，等这几行跑完或先 `labmon queue kill`。`current` 读不了（不是没有）的同样不收。
- 状态里共享清单不进 `queues[]`，另列在 `shared_lists[]`（`root`、`jobs`、`project`、`pool`、`par`、`empty`，推演用的 `next`、`fc`，来源已撤、只收尾的带 `drain`）；顶层 `caps` 写这版 worker 会的协议（`shq1` 共享队列，`shq2` 按 `claim` 认领、借来的主机可领，`dom1` 同盘域共享清单，`deps1` 看板中转跨主机依赖 `deps_board.json`），`shared_pools` 写这台此刻按共享规矩领、收尾哪几个池（认领来源，加上来源已撤、手上还有认领行的池；不领的为 `[]`），`shared_scope` 写各认领来源会读哪些项目的共享登记（`{池: 项目名单}`，`null` 不限；认领来源与这台允许的项目的交集，只收尾的池不列），`pure.consumes(状态, 池, 项目)` 按它答“这台会不会按共享协议收这条清单”（`worker add` 到共享清单入口核在跑行的主机、看板共享车道有没有人管、孤儿认领代收）。2026-12-04 以前的 worker 写的是单个 `shared_pool`、没有 `shared_scope`，看板与别的 worker 经 `pure.consumes` 当它领整池（兼容到 2026-12-18）。
- 共享盘要支持文件锁：清单锁锁不上时不认领、不收尾，`labmon queue` 的远端脚本报 503、不改；锁内读不了状态目录（`current` 与标记；只有不存在才算没有）的同样报 503、不改，不把认领着的行当成没认领挪走或删掉。
- 共享盘一时读不了（不是文件不存在）时不当成“没有”，这一轮不做、下一轮再来：
  - 认领：`attempts.json` 读不了或写坏了，不认领，写等待原因，不从 1 重数；写坏的由项目方核对后修好或删掉那一项。
  - 收尾、接管与代收：退出码读不了的，不记失败或待核验，这一格留到下一轮；代收时原主机的用量文件读不了的，这一轮不代收。
  - 开跑：写 `current` 前读不了的，停掉刚起的进程，这次不放（不整份重写、吞掉别的行）。
  - `worker add` 到共享清单入口：`current` 读不了的清单先不收。
  - 窗口：状态目录列不出（不是不存在）时这一轮窗口为空，不把已标完的行再放一遍（整条清单也一样）。

- **受控人工终止（#340）**：看板经 `labmon queue kill <host|pool> <job> [--requeue]` 向目标主机的 `hosts/<主机>/kills.json`（加 `kills.json.lock` 互斥）写入终止请求。worker 在主循环与拍间检查中消费该文件（`load_kills`、`poll_kills`），核对运行中实例的 `project`、`name`、`pid`、`t0` 及进程身份（`alive_job`，防 PID 复用误杀、绝不碰保活或他人进程）后，向整棵进程组先发 `SIGTERM`（`os.killpg`），异步宽限 `KILL_GRACE_S`（10 秒）仍未退出再核对 `pstart` 后发 `SIGKILL`（组长先退但进程组仍有孤儿子进程时补清进程组）。默认记为「人工终止」写 `.failed`（含原因）且用量行记 `rc: null`、`oom: null` 防止卡死任务死循环重拉；带 `--requeue` 时按作废重排（不写 `.failed`，记 `voided` 的 `how="kill"` 与 `requeued: true`，腾出槽位后重新排队）。宽限期内 worker 重启由 `status.json` 的 `running[].killing` 跨重启接管。
- **跑空登记自动休眠**（#164）：清单连续跑空满 `IDLE_REG_S`（2 天，无在跑与待办、未暂停）后，worker 将该登记转为休眠（不摘登记，状态 `queues[]` 标 `sleeping: true`、`empty_since`，顶层 `reg_idle` 记空置起点与休眠时的文件签名供重启恢复）。休眠期间每轮只用 `file_sig` 检查清单文件是否变动，不再读 `.env`、状态目录与标记；清单文件一变（如追加新行、`labmon queue retry` 触碰清单文件）或重新 `worker add` 自动醒来照常排。休眠队列作为 `after=` 被等方时，已跑完任务由全量 `usage.jsonl` 与休眠前缓存的标记快照（`sleep_marks`）覆盖，文件一变醒来即重新进入 `todo`。
- 日志 `<名称>.log` 追加写，每次开跑先写一行 `===== 时刻 labmon 开始（GPU …）=====`。看板的最后一行与进度、状态里的日志末尾、OOM 判断（`oom_of`）都只看最后一行分隔之后的（这一次的；`START_RE`）。
  这一次里逐字出现过的行算套话（库每次加载模型都打印的提示之类）：最后一行跳过它们，日志末尾把连着的折成一行「…（N 行与前面重复，略）」，OOM 判断看原文；数字在变的行（进度、loss）每行都不一样，不受影响。不按任务、不按关键词配置。
- 启动任务与单元申请统一经 `accel_env` 导出加速后端环境变量：CUDA 卡设 `CUDA_VISIBLE_DEVICES=<UUID>` 与 `LABMON_ACCEL=cuda`；Apple Silicon MPS 逻辑卡设 `CUDA_VISIBLE_DEVICES=""` 与 `LABMON_ACCEL=mps`；纯 CPU（`gpus=0`）设 `CUDA_VISIBLE_DEVICES=""` 与 `LABMON_ACCEL=cpu`。`queue.log` 的“开始”行记下卡号和 UUID。各队列内部一次一个任务（[并行清单](#并行清单)同时至多 N 个），不同队列（以及单元申请）在余量够时并行（Apple Silicon MPS 逻辑卡默认单卡互斥）。

### 并行清单

互不依赖、要多条同时跑的一批行（数据加载重、单条吃不满卡的扫参之类），在清单里写一行 `# labmon: par=N`（位置不限，取第一处；没写、写错为 1，最多 32；绝不读取 `.env` 中的 `PAR`，推荐用 `labmon queue new --par`、`labmon worker add --par` 或 `labmon queue par` 写入），不用拆成几条清单（#147、#783）。旧 worker 把它当注释，照旧串行。

- **窗口**：worker 按清单顺序取“没标完、也没在跑”的前 `N − 在跑行数` 行（`queue.next_jobs`），每行一个普通请求，照常进[准入](#准入)：公平份额、屏障与回填、独占、tag、截止、临时指令都逐行判，不加特例。**正常等待与死依赖区分占格**（#147、#166、#870）：上游仍在运行或排队（含时长不明）、缺失尚未满 `DEP_MISS_S` 宽限期、或看板中转依赖陈旧 fail-closed 的正常 `wait` 行仍按清单顺序占一格（防止无依赖任务无限插队饿死正常依赖行；`N=1` 串行清单则始终严格顺序，遇死依赖也挡住整条清单）；而当 `N > 1`（含算力池/同盘域共享并行清单）遇**固有不可自愈死依赖**（直接或跨多波次 `after=` 传递的 `failed` / 满时限 `missing` / 固有显式环 `cycle`，由唯一 `deps.dead_dep_closure` 计算并严格区分 `afterany=`：上游已失败时 `afterany=` 视为已满足、不属于死依赖）时，跳过窗口占格、不消耗 `par` 配额，允许后段无依赖或依赖已就绪行滑入窗口执行。越过的死依赖行即使在有效窗口跑满期间也持续保留在 `waiting` 中（零闪烁触发 `dep:` 告警），仅剩死依赖的清单不标 `empty`；修好上游经 `labmon queue retry` 重跑后自动恢复为正常 `wait` 重新占格。真放行（`next_jobs`）、本机推演（`simulate`）、共享积压推演（`backlog_sched`）、`par_window_blocks` 与 `fit --list`（`fit_deps`）共用同一判定。
- **加行门槛**：这条清单已有行在跑时，要卡的行另过一道，与 `fit`、[调 par 提示](#调-par-提示)同一条规则（`local_cards`）：容器在限流不加；只放到没吃满、上面没有被 CPU 卡住的任务的卡上（吃满：近 10 分钟利用率到 90% `UTIL_FULL` 算满，吃满后降到 85% `UTIL_FULL_CLEAR` 以下才算又有余量，中间沿用上一次的结论（滞回，`util_full`，#579）：利用率贴着 90% 摆动时加行门槛与推演的预计完工不再来回翻；滞回状态只在内存里，worker 重启后从头算）；同一条清单两次往上加行至少隔 60 秒（`PAR_STEP_S`），让利用率来得及反映新加的那行。**补位**不算往上加（#176）：这条清单近 10 分钟（`PAR_REFILL_S`）同时跑到过 k 行（`Worker.par_hi`，重启后接管的在跑行数也算），在跑的少于 k 时跑完空出的格子当场补上，不等间隔、卡吃满也补（有没吃满的卡时只放在它们上面）；容器在限流时补位也不补，记的行数降到此刻在跑的。挡住时等待原因写那句（不告警、不叫醒）。不用卡的行（`gpus=0`）只看准入。推演里区分瞬态限流与卡级满载并发容量（#297、#308）：容器因 CFS 限流（`throttle`）收窄窗口时只锁近期恢复窗（10 分钟，`GPAR_TRANSIENT_S`），模拟时钟到 `gpar_until` 自动唤醒并恢复按 `N` 放行，不把分钟级限流外推到未来数十小时；非限流原因导致的卡吃满（`UTIL_FULL` 等）不再把整条清单永久锁死在当前车道行数或永久剔除满载卡，改为对每张此刻满载的卡记录在跑非占位 GPU 任务数作为容量基线（`card_cap`），未来时间线上当同卡其他车道任务跑完使该卡在跑任务数低于基线时，并行清单自动预见并行度回升（同时新开跑行按最新同卡并发数 `k` 查 `durk(k)`）且多卡机满载卡自动解禁，单车道独占吃满时等价于保持原并行度、补位语义（`par_lvl`）保持一致。窗口里某一行截止前跑不完不排除整条清单（推演逐行按截止判，别的行照排）。
- **身份**：车道还是这一条清单（状态的 `queues[]` 一条，带 `par`）；运行中任务、等待项、推演的 key 是 `队列 key|任务名`（`run_key`；串行清单仍是队列 key），各行的等待时长、独占留卡、成组留资源互不相干。`.rc`、日志、单格临时目录本来就按任务名分。
- **一条清单只归一台不放宽**：`N` 是登记的那台上的上限。`current` 里有别的主机放的行时整条清单等（同上）；搬到别的主机时原主机把手上几行都跑完（逐行接管），新主机等 `current` 清空。看板上排队行的预计时刻照搬推演（几格怎么接只有推演算得对，不另对齐）。跨主机分行靠共享清单（算力池或同盘域，[共享队列](#共享队列)）（池清单的队首取窗口里第一行依赖满足的；依赖成环的判断里窗口内的行不算互相排队）。
- 接管与中断逐行：`current` 有几行就接管几行，PID 不在、也没有 `.rc` 的那一行记中断、删掉、重排。`pause --now`、作废、被挤掉、成组跟着停本来就按运行中任务逐个处理。运行中改 `N`：调小时多出来的在跑行不停，跑完不再补（这期间重启也逐行接管，`Worker.free_key`）。
- 需要先在这台建一次缓存的，在清单开头放一行建缓存、其余行 `after=` 它：窗口先跑这一行，其余等它跑完一起放（`needs=` 的 `redo` 替代不了：并行的几行会同时发现缺缓存、同时重建）。`needs=…<主副本` 的拷贝按目标文件只起一份，别的行等它拷完。

### 调 par 提示

清单的并行窗口占满（本机在跑的加别处认领着的 = `par`）、还有行没开跑，而领它的台此刻还能再放行时，worker 在推演的车道上写 `more`，看板出 `par:<项目>:<车道>:<现在的 par>` 只给实验会话，句子写 `labmon queue par … N` 与按推演提前多少（#671 PR3）。要多跑就调这一条清单的 `par`，不用把行剪到别的清单。

- **哪些卡算余量**（`forecast.spare_cards`）：加行门槛认的卡（`local_cards`：容器限流、吃满了（`util_full` 滞回）、利用率低而上面在跑的被 CPU 卡住、MPS、外部占卡暂停放行的都不在里面），且近 10 分钟（`UTIL_WIN_S`）上面没有新开跑的 labmon 任务：刚开跑的行利用率还在爬坡，近 10 分钟的平均反映不出它。按行的开跑时刻算，池放的、提 `par` 后加的、借来认领的都一样（以前 #580 的宽限只管池落机，同机提 `par` 后几分钟已吃满还报）。
- **还能放几行**（`forecast.par_more`）：在此刻的快照上逐行问准入核心 `place`（含独占留卡、成组成员留着的资源、截止，判断用副本），放上的记进快照再问下一行；几条窗口占满的清单在同一份快照里按开始等的先后轮流各放一行，一张空卡不算给两条；要卡的行只放在余量卡里且是这条清单能用的卡，不用卡的只要容器没在限流；估计只有提示值（没有实测）的行同 `fit` 开车道双向隔离（`sched.solo_cards`）：要卡的只放空卡（`sched.busy_cards` 之外：在跑的、旧脚本的、这一轮认过归属的 labmon 之外 GPU 进程与外部未归因占卡都不算空），之后哪一行都不与它同卡；不用卡的只在这台没有 labmon 任务时放，之后什么都不再放。同一类行（`spec_key`）放不下一次就不再问。只问还没开跑、非占位、非成组、依赖此刻已满足的行，至多 `PAR_MAX` 行。
- **建议调到几**：`N = par + 各台合计还能放的`（不超过可放的行数与 `PAR_MAX`）。本机清单由登记它的那台出；共享清单各消费者把本机的数写进状态 `shared_lists[]` 的 `more`，只由这个池的积压推演机合起来出（领它的台才算），提示的 `hosts` 写各台各几行。
- **早多少**：把这几条清单的 `par` 换成各自的 `N`、别的输入照这一轮最后一遍原样再推一次（本机清单 `simulate`，共享清单 `backlog_sched`，几条一起换、只推一次），比还没开跑的行最晚何时跑完（`forecast.lane_end`）。两边都推得出、早不到 15 分钟（`PAR_GAIN_MIN_S`）的不提示；推不出的照提示，句子写明推不出。同 Slurm 回填只用来估时：不驱动任何放行，真放行照样过加行门槛。
- **开销**：每台每轮至多一次，只在有窗口占满的清单时算；`plan_key` 带上余量卡与各消费者报的 `more`，变了当轮重推；超了推演预算（`FORECAST_BUDGET_S`）那一轮不算。规模基准见 `SharedScaleTest`、`SharedScaleBorrowTest`。
- **只是估计**：共享清单的积压推演不建模的约束（[共享队列「积压推演不建模的约束」](#共享队列)）照样不建模；车道的 `more` `{par, n, left 还没开跑几行, hosts {主机: 此刻还能再放几行}, from 现在的推演里这几行何时跑完, to 调到 n 后（推不出为 null）}`，看板的句子见 [workbench.md「调 par 提示」](workbench.md#调-par-提示)。

### 进度行

每个清单任务都要在日志里打进度行（占位任务除外），这是清单约定的一部分，不是可选项：

- 格式：一行里含 `PROGRESS k/N`（k 已做的步数，N 总步数，N > 0），后面可接标签与指标，如 `PROGRESS 120/196 [审计] loss=0.31`。看板默认按正则 `PROGRESS (\d+)/(\d+)` 认，取这一次输出里最后一个进度行（`[[queues]].progress_re` 仅适用于管理员静态手写 `[[queues]]` 块的旧式配置，经 `worker add` / `labmon queue` 动态登记的队列与普通用户均直接按标准 `PROGRESS k/N` 输出，不依赖 `progress_re`）。
- 频率：至少每个 epoch 或阶段一行；一个阶段要跑十分钟以上的，在阶段里每几分钟打一行。看板 10 分钟以上（且超过平常间隔的 3 倍）没见到新进度，就当这一段不打进度、改按预计时长估结束。
- 有效步进：看板要求本次运行实际出现过 `k > 0` 的有效步进才认定有进度；严禁在命令外层用 shell 首尾打印 `PROGRESS 0/1` / `1/1` 假壳应付（仅打 `0/1` 或一直停在 `0/N` 虽可在界面显示 `0/N`，但超估时且跑满 30 分钟仍照常触发 `noprogress:` 与长静默阶梯唤醒）。训练框架（PyTorch / Ultralytics / Lightning / HF Trainer）应通过回调输出 `PROGRESS k/N`，多折/多阶段优先按 `after=` 拆行或在单任务内透传贯穿全程的累计步数。
- 输出：打到 stdout 或 stderr（日志就是它们），打完 flush。worker 已导出 `PYTHONUNBUFFERED=1`，Python 的 `print` 不用另加；别的语言、自己开文件写日志的要自己 flush，写进别的文件的看板看不到。
- 只看这一次的（分隔行之后的），缺省只读日志末尾 32 KB（遇高频 `\r` 进度条刷屏未命中时向前回溯最多 256 KiB，仍严守本次分隔行边界；同一次运行已采集到的进度也会在看板侧保留）：两个进度行之间仍建议避免无节制刷屏，便于及时看到最新进度。
- 多阶段任务打一个贯穿全程、只增不减的计数（各阶段步数相加为 N，标签写阶段名），不要每阶段从 1 重新数；各段各自从头数时看板把回退或总步数变化当换段，只按当前这段估速度。

看板拿它算速度与预计结束（[workbench.md「估时与 ETA」](workbench.md#估时与-eta)），预计结束写进 `eta.json` 传回 worker，推演按它排同机后面的任务。没有有效进度更新（`k > 0`），运行中的任务只能按预计时长减已用来猜，超了估时就看不出是慢还是卡住：超了预计、已跑满 30 分钟还一直没有有效进度更新（含仅停在 `0/1` 或 `0/N`）的，看板报 `noprogress:`（[workbench.md「告警」](workbench.md#告警)）。

### 资源提示

行尾可写 `gpus=N`（缺省 1，0 表示不用 GPU；未写 `gpus=` 且显式写了 `vram=0` 时也自动按不用 GPU 处理，纯 CPU 任务仍推荐显式写 `gpus=0`；同时写 `gpus=1 vram=0` 仍按 1 张卡处理）、`vram=X`（每张卡的显存 GiB）、`ram=X`（内存 GiB）、`tag=heavy`、`exclusive=gpu|host`、`est_min=N`、`needs=…`，
以及依赖 `after=…`、`afterany=…`（见[依赖](#依赖)）、成组 `gang=组名:人数`（见[成组](#成组)）。
`cpus=N`（要几个核）进 CPU 记账（见[准入](#准入)）：没有同类历史、又确知要多核时才写；`io=heavy|light`（读写重不重）只记录、页面上显示，准入与推演都不看。
开跑时导出的 `LABMON_CPUS` 是开跑时给这个任务记账的核数（之后 CPU 记账按近 10 分钟窗口核数回收，它不变；见“用量”）；没设的 `OMP_NUM_THREADS`、`MKL_NUM_THREADS`、`OPENBLAS_NUM_THREADS` 缺省同它。
建议写在行尾 ` #` 之后，不然这段文字会原样当参数传给程序；提示键前面不能是 `-` 或字母数字，命令自己的 `--gpus=0`、`--ram=64` 不算提示（`needs=`、`after=`、`afterany=`、`gang=` 只认 `#` 之后的）。
`vram=`、`ram=` 只被同 tag、同名的实测盖过，同一条清单里别的任务的历史不盖过它们（见“资源估计”）。

**占位任务**（等某个条件再放行的 hold / pause）按名字里的词认：`hold` 或 `pause` 在名字开头、结尾，或被 `_ . -` 或数字隔开——`hold`、`hold_x`、`x_hold2`、`pause-1` 算，`threshold`、`household`、`unpaused` 不算（worker 的 `is_hold`，看板的 `config.HOLD_RE` 是同一条规则，项目不能另配）。
占位任务一律不要卡、不独占，清单里写不写 `gpus=0` 都一样；它不受屏障限制，也不为它停保活。它守暂停、drain 这类临时指令，但续租、约定归还的截止不挡它：它不占资源，续租、归还打断了也只是重开后接着等。
它不占算力，`pause --now` 不停它；放行它的正规办法是满足它等的条件（命令是项目自己写的）。条件不会再来了，就先满足条件（建或删它等的标记）让它退出，再从清单里删掉这一行；不要 kill，会记成失败。
等别的任务跑完不要用占位任务，直接在那个任务上写依赖（[依赖](#依赖)）；占位任务只留给 labmon 看不到的条件（外部数据到位、人工确认）。
也不要在 GPU 任务的命令里先等条件再跑（如 `bash wait.sh && python …`）：等的那段时间它照样占着卡、记着份额，别的项目放不进来。等的部分拆成占位任务或 `gpus=0` 的任务，GPU 任务写 `after=` 它。
它的时长没法从历史推：就按 `est_min`（不看同类、不折算）；写了依赖的占位任务（以前的写法）在依赖满足后才开始，开始即放行。

### 依赖

“A 跑完再跑 B”直接写在 B 的行尾（同 Slurm 的 `--dependency=afterok / afterany`）：

```
train_s42|python train.py --seed 42        # est_min=300
eval_s42|python eval.py --seed 42          # gpus=1 est_min=30 after=train_s42
plot_all|python plot.py                    # gpus=0 est_min=5 after=eval_s42,eval_s43 afterany=exampleb/probe_x
```

- `after=a,b`：a、b 都跑成功才放行；`afterany=c`：c 跑完就行（成败都算）。可写几次，逗号分隔。
- 每一项按 `项目/任务名` 认，不带前缀的是本项目；被等的任务可以在别的清单、别的主机上——同共享盘主机直接互读 `status.json` 与 `usage.jsonl`，跨共享盘/独立 SSH/出站 Agent/推模式 Colab 上游则由看板主节点聚合下发紧凑的 `hosts/<主机>/deps_board.json` 中转（#731）：
  - **零额外连接与零抖动**：SSH 主机随既有轮询长连接 stdin 下发，出站 Agent 随 `/api/agent/sync` 响应立即推送；按 `host_caps(h).home` 同域去重（纯单共享盘集群无外部主机时不生成文件），按 `_host_allowed_projects` 裁剪防跨用户隐私泄露，全部时间戳按整分钟时钟差换算、预计结束按 60 秒取整，非空时附 5 分钟保活桶 `r = int(t // 300)`（5 分钟内无变化零写盘，满 5 分钟顺带刷新 `t` 保活）。
  - **陈旧安全边界（fail-closed）**：`deps_board.json` 超过 `DEPS_BOARD_STALE_S`（15 分钟）未更新时，worker 绝不据此放行跨主机依赖——陈旧的外部 `done` 降级为 `stale`（保持 `wait` 并提示“看板依赖状态已 N 分钟未更新”），陈旧的外部 `failed` 对 `after=` 仍阻断、对 `afterany=` 拒绝放行（推演同步不排），陈旧的外部 `pending` 在 24 小时（`DEP_STALE_S`）内维持等待不误报 `missing`；本机与同盘同伴的依赖不受看板断连影响，看板恢复刷新后下一轮自动放行。
  - **Colab 推模式边界**：当前推模式 Colab 临时实例的任务作为上游已纳入 `deps_board.json`，可被任意 worker 主机的 `after=`/`afterany=` 依赖；Colab 实例自身暂不运行统一 worker，暂不支持作为下游声明 `after=`（待接入统一 worker 后自动支持）。
- 每台 worker 每轮把自己所有登记清单里还会跑的任务写进状态的 `todo`（`list_state`：每条清单一项，带目录与清单路径，在跑的在前、其余按清单顺序，带写了的依赖 `deps`（保持 2 元组兼容旧版 worker；存在纯 `afterany=` 时另附可选 `deps_any`，`deps_board.json` 同步透传，#870）与清单暂停的种类；在跑、在等的单元各一项；
  “还会跑的行”由 `rows_left` 一处算，推演也用它），
  别的主机按它认谁还会跑：排在时长不明的任务后面的、所在清单被暂停、drain 或截止挡住的都看得到。
- 被等的状态（`dep_state`，由 `worker.pure.merge_dep_state` 统一合并本地实盘与 `deps_board.json`），依次：
  1. 还会跑的（本机清单里没标完的、在跑的，同盘别的主机 `todo` 里的，以及 `deps_board.json` 里的外部 `pending`）盖过以前的结果：删了 `.failed` / `.done` 重跑的、挪到别的主机重跑的接着等。
     只有那台写状态之后才记下的用量记录（已跑完）盖过它。那台 worker 不在（状态没更新、又没 `worker stop` 过，如续租重启）时它的 `todo` 一天内照样算；`worker stop` 过的（含借用归还）不算。
  2. 本机清单里有这一行的按标记：`.done` 成功、`.failed` 失败（跑成功过、重跑失败了算失败；几条清单说法不一的看用量记录的最后一次）。
  3. 其余看同盘各主机用量记录与 `deps_board.json` 的外部终态，按结束时刻 `t1` 较新者胜出（作废、被挤掉重排的不算；几秒内就失败、没量到用量的也算；超过 15 分钟未刷新的 `deps_board.json` 终态按上述 fail-closed 规则处理）。
- 没满足时（`dep_block`）这条清单停在这一行，同被临时指令挡住：不排位、不算等待时间（满足后才开始算）、不为它停保活；后面的行不越过它。
  被临时指令（截止、drain、pause 等）挡着的行照样看依赖：等不来的（下面三种）按依赖报、不让临时指令遮住，并行窗口停摆与 `labmon wait --job` 的“不会再跑”才判得准；等得来的仍只报临时指令（#870）。
  等待原因写“等 X 跑完（预计 …）”，X 眼下不会动的另写明（“X 所在清单暂停中”、“所在主机 drain 中”、“X 在某主机上，那台 worker 已 N 分钟没更新”）。
  等不来的三种：`after=` 等的跑失败了写“等的 X 跑失败了…”；哪里都找不到（名字写错、清单没登记）写“找不到等的 X…”，但要持续满 2 分钟（`DEP_MISS_S`）才这么报：
  两边清单同时加行时，被等的那台可能还没认出自己清单里的新行，这台读别的主机状态又是每分钟一次（`PEER_EVERY`），刚加的行会有几十秒哪里都找不到（#56）。
  时限内同样挡着（不排位、不算等待、不为它停保活），等待原因写“等 X（还没在哪台主机的清单里见到它…；2 分钟后仍没有就报找不到）”。等待项的 `dep` 为 `wait`，照常记 `wait` 事件，不记 `dep` 事件、不告警。
  起算时刻是 worker 第一次判它找不到的时刻，写进状态的 `dep_miss`；worker 升级、重启接管时从上一份状态找回（那份状态 3 分钟内写的才认，停久了从头计时），不会每次重启都重等 2 分钟；
  找到了、或没人再等它了就删掉。只有本机行直接等的才由本机计时、写进状态；只经别的主机的行多跳等到的（本机读不到那台清单的 `.done` / `.failed` 标记，找不到不等于真没有）只认新鲜同盘同伴自己在状态 `dep_miss` 里报的时长，参与本机判定但不写回本机状态，跨盘主机的不计时（#870）。
  依赖成环写“依赖成环，谁也轮不到：B 等 A，A 排在 B 后面”（`dep_cycle`：清单顺序也算依赖，串行清单一行要等它前面的都跑完；[并行清单](#并行清单)里窗口内的行平时不算互相排队，但当窗口内全部 `par` 个未完成槽位均被未满足依赖占满且直接或间接依赖窗口外靠后的行时，由 `worker.pure.par_window_blocks` 判定为并行窗口死锁并标 `cycle`，提示“窗口内任务均在等窗口外靠后的任务，请将上游行挪到前面”；等排在自己后面的、互相等的、等自己的都算，别的主机的清单按 `todo` 一起找）。
  这三种在状态的等待项里标 `dep`（`failed` / `missing` / `cycle`），记 `dep` 事件，看板与 `labmon wait` 告警（任意已登记车道出现 `cycle` 时还会经全局 `wake` 主动唤醒该项目的 `labmon wait`，即便会话只盯住下游车道或末尾任务也不会静默空等），改好（重跑、改名、改清单顺序、删掉 `after=`）下一轮生效。通过唯一线性算法 `deps.dead_dep_closure`（迭代版 Tarjan SCC + 反向 BFS，严格区分 `after=` 与 `afterany=`，#870），上游已 `failed` / 满时限 `missing` / 固有 `cycle` 的多波次传递下游同样由 `dep_block` 识别为不可自愈死依赖（提示直接上游与根因上游），在并行清单（`par > 1`，含共享并行清单）中不占窗口格、不阻塞后续无依赖任务；而窗口内全部槽位均被正常 `wait` 占满且等待窗口外上游触发的 `#334` 窗口死锁仍照常拦截不跳过。
- 推演里这一行排在依赖都满足的时刻（被等的在本机推演里的取推演结果，多跳链与资源反馈迭代推演至收敛、最多 6 遍；在别的主机上的只取 `dep_where` 归属的那台有效主机 `plan`，跳过已 `worker stop` 的主机；已跑完的按已结束，见 `dep_base_ends`），
  等待原因 `why` 的“预计 …”在同轮推演后按同一份收敛后的 `self.ends` 刷新，与等待项的 `start` 同源同轮（#166）。
  等的有一个排不上、跑不成的，这条清单写 `stuck`。plan 里它带 `deps`，项目页时间线从被等的任务结束连一条线到它开始（平时只画跨车道、推不出来的，悬停看整条上下游，[workbench.md「项目看板」](workbench.md#项目看板pid)），还没满足的另列在 `wait`，`labmon worker ls` 对它列出“依赖 X：等 A、B 跑…，预计 … 开始”（前置都满足了、只是在排资源的不列，#587）。
- 清单行随时可改（整体替换），worker 下一轮按此刻的清单行重读；已经在跑的不受影响。

### 成组

多卡、多机的分布式训练（DDP）的几个进程要一起开跑、一个没了其余的也跑不下去（#180）。每个成员各写一行，行尾写同一个 `gang=组名:人数`：

```
ddp_r0|torchrun --node_rank 0 … train.py     # gpus=4 est_min=600 gang=ddp_a:2
ddp_r1|torchrun --node_rank 1 … train.py     # gpus=4 est_min=600 gang=ddp_a:2
```

- 组按 `项目 + 组名` 认，人数必写。成员可以在不同的清单、不同的主机上（一台自用、一台借来的也行），**放在不同的清单里**：
  同一条串行清单里的两行有先后，后一行要等前一行跑完，两行又要一起开跑，就成环了（等待项标 `cycle`；并行清单不算这种先后）。成员之间不要互写 `after=`。
  同一个组名同时没跑完的行只能有这么多；几组就写几个组名。占位任务不成组。
- 认组：每台把还会跑的成员写进状态的 `todo`（每条清单的 `gang` `{任务: [组名, 人数]}`），别的主机按它认（同[依赖](#依赖)）；
  人数写得不一样、没写人数、凑不齐、多了都不排：没写人数的马上报，其余的持续满 2 分钟（`DEP_MISS_S`，两边清单同时加行时那台还没认出）才报，
  等待项标 `dep`（`missing` / `cycle`，告警同依赖）。
- 此刻怎样：每台把本机的成员写进 `hosts/<主机>/gang.json`（`gang_publish`，每轮推演之后；字段见 [schema.md](schema.md#worker-的状态文件)）：
  `wait` 还没留好（带推演里它最早何时放得下 `eta`、在队首被挡着的原因 `why`）、`ready` 已留好资源、`run` 在跑（开跑时刻 `t0`），各带人数与自己的预计时长 `dur`；
  结束的（`done` / `fail` / `stop`，带 `t0`、`t1`）留一天，worker 重启时读回。同组的成员在别的主机上时，这台每轮直接读那台的 `gang.json`（固定路径，不到 1 KB）。
- 先留后跑：成员轮到、放得下时不开跑，先把选中的卡与记账留着（`gang_hold`，准入核心 `place` 外面的一层），等待原因写“成组 G：资源已留好，等同组的一起开跑（预计 …）”；
  留到组里预计能一起开跑的时刻（别的主机上的成员取它 `gang.json` 的 `eta`，本机别的成员取上一遍推演里它最早何时放得下），这之前跑得完的任务照样用这份资源（回填，同[独占](#独占)），
  不算卡在资源上、不成屏障，但同放行一样给它的项目记上预计的卡·时（留着就占着，同一轮里这个项目后面的请求随之往后排）。同组别的成员留的总扣、彼此不算回填（要同时占着）。这一轮没重新留的（让位给屏障、不再是队首）当轮放掉，不再挡屏障。回填用了这份资源的那一轮起成员就不算留好（`gang_recheck` 按放行后的快照再看一遍：放不下的放掉、写 `wait` 与推演里何时放得下），
  同伴不会见它“已留好”先开跑。组里有成员说不出何时能放行（那台 worker 不在、还没给出状态、推演里排不上）的不留，等待原因写明是谁。
  两组在两台主机上各留了一个成员、正挡着对方的另一个时，按 `(项目, 组名)` 排在后面的组让出，两台判法一样，不会互相卡死。
  组里预计 2 分钟（`GANG_SOON_S`）内就能一起开跑的才为它停保活。
- 一起开跑：本机的成员都留好了、别的主机上的成员都此刻就能（`ready` 是那台 1 分钟（`GANG_FRESH_S`）内写的，或 `run` 开跑不到 90 秒（`GANG_JOIN_S`））时，按留着的卡一起放行，
  开跑的记下同伴 `gang_with`（状态的 `running[]`，接管时找回）。先看到全员就绪的那台先跑，另一台见它开跑就跟上；主循环里留着资源时每 2 秒重读同伴的 `gang.json`，
  几台开跑一般相差几秒。labmon 只管一起放行，不传地址：rendezvous（`MASTER_ADDR`、共享盘上的 init 文件之类）由项目自己做，超时照样留着。
- 一起停（`gang_watch`，按同一次开跑认：同伴在跑的开跑时刻相差 90 秒内；结束的要晚于这边开跑时见过的它最近一次结束（`gang_last`，记在 `gang_with` 的第三项，比的是同一台的时刻）。停下重排后几秒内又一起开跑的，上一次的结束记录不算这一次的）：
  - 同伴失败（含被作废）：按这条清单登记的停法停下（`term` 发 SIGTERM，`file:` 写停止请求），记失败（`.failed`）；
    先开跑的同伴在这边跟上之前就失败了（`gang_lost`：它开跑时记下了这一员、这一员之后没跑过），这边没开跑的也记失败（`gang_doomed`：`.failed`、一行 0 分钟的用量行），清单接着往下走；
    失败的同伴已不在 `todo` 里，按近 3 分钟见过它在哪台（`gang_known`，写进 `gang.json` 的 `known`，worker 重启后读回）去读它的结果；
  - 同伴停下重排（暂停、被挤掉、容器重启中断、没跟上）或所在主机已归还：同样停下，重新排队，等下一次一起开跑；
  - 开跑满 3 分钟（`GANG_LATE_S`）同伴还没跟着开跑（它留的资源刚被占了、清单刚被暂停、worker 没了）：停下重排。
  - 成组的成员被作废（独占被打扰）不重排、记失败，同伴照上面跟着停、也记失败；停法是 `boundary` 的停不下，只记一条 `gang` 事件、等它自己跑完（跑成功照记完成）。
    所以成组的清单请登记 `--stop term`。跟着停下的记 `gang` 事件；重排的同作废、被挤掉一样写进状态的 `voided`（`how` 为 `gang`），`labmon wait` 收到“跟着成组的同伴停下”。
- 时长：截止（续租、约定归还）前的准入与回填按组里最长的成员算（本机的取估时，别的主机的取它 `gang.json` 的 `dur`；有一个不知道的同没估时）；运行中的预计结束按自己的。
- 推演里同一套规则（`simulate`）：成员放得下先留，本机的都留好、别的主机上的预计到点就一起开跑；本机成员还不知道何时放得下的推两遍（第二遍按第一遍里最早何时放得下）。
  同组还排不上（凑不齐、成环、别的主机上的成员说不出何时能放行）的那条清单写 `stuck`，同停在依赖上一样记 `stuck_dep`（看板的依赖链唤醒 `depchain.dep_chain_wakes` 据它认上游停在哪）。
  plan 里成员带 `gang`。

### 本地目录与本地依赖

worker 启动任务时设 `LABMON_SCRATCH`（单格临时目录 `/tmp/labmon/jobs/<项目>/<任务>`，跑成功后删，失败的留着查）与
`LABMON_CACHE`（项目的本地缓存 `/tmp/labmon/cache/<项目>`，跨格用、能重算的中间文件），`.env` 里也能引用；单元申请同样设。续租、容器重启会清空它们。

行尾 `needs=a,b`（可用变量与通配符）声明这格要读的本地文件：放行前缺了、命令又不会自己补（对同一路径先 `[ -f … ] ||`）的不启动，挡在队首、看板告警“缺本地文件”。
写成 `needs=本地<共享盘主副本`（来源可以是目录，按文件名对应）的，本地缺了先从主副本拷（写 `.part` 再改名，记 `stage` 事件）；主副本还没有的，这格跑成功后拷上去（`publish` 事件）。worker 不删主副本。
worker 每 5 分钟看一次待跑任务（含正在跑的）`needs=` 声明的、此刻在本地盘上的文件，写进 `status.json` 的 `local`，分“拷贝”（有主副本）、“重算”、补不了三种；看板的预备续租与续租确认据此列出受影响的任务（见 [workbench.md「平台续租」](workbench.md#平台续租)）。
**本地盘开机以来的新写入**（#149，`LocalDisk`）：续租、关机、换人会重启容器，根盘上开机以来写的都会清空，不只 `/tmp/labmon`。
容器根盘是 overlay、带平台的配额时（`rootfs_info`：根盘的文件系统是 overlay，总量比宿主盘小一成以上（`/etc/hosts` 由宿主绑定挂进来，statvfs 它得到的是宿主盘）；
状态的 `info.rootfs.ok`），根盘已用就是开机以来写进上层的量（测得准）；否则测不准，只扫 `/tmp/labmon`。
扫法与共享盘扫描同一套（`Disk` 的子类，见 [fleet.md「共享盘」](fleet.md#共享盘)的“怎么扫”）：后台线程一次做一件、做完接着下一件，限速每秒 1000 次元数据操作（`LOCAL_IOPS`，容器本地盘，接连几件合起来算），
变了的一小时后再扫、没变的间隔翻倍，太慢的拆开，任务跑成功后它的单格临时所在的单位提前重扫，共享盘慢时同样推迟（`io_yield` 的键 `lscan`）；不要租约，每台扫自己的。
不同的只有：只进开机以后动过的目录（overlay 上开机后写过东西的目录都已复制到上层，ctime 晚于开机（PID 1 的启动时刻）；早于开机的整棵跳过，不跨文件系统，
`/proc`、`/sys`、`/dev`、`/run` 不进），只数 ctime 晚于起算时刻的文件；对账看 labmon 之外的新写入（根盘已用 − labmon 目录的占用）比上次变了 64 MiB（`LOCAL_DRIFT`），
变了把最近一天有写入的单位提前；索引在容器本地 `/tmp/labmon/disk.json`（续租即清）。labmon 自己的目录拆到 `cache/<项目>`、`jobs/<项目>` 一级，
同一次扫描给出各项目缓存与单格临时。结果写进状态的 `storage`（字段见 [schema.md「工作台的全局快照与接口」](schema.md#工作台的全局快照与接口)），
其中 `wrote` 是 labmon 之外新写的大头：前 8 处，四级及以下归到前三级 `/a/b/c`，一、二级目录本层的文件记成 `<目录>/.`（组内服务器的探针同一规则，见 [fleet.md「本地盘」](fleet.md#本地盘)）。
借来的主机上从借来时算起（guest 指令的时刻，同一次借用里取最早的那个），归还的确认据此列“借用期间我们写的”（归还只删 `/tmp/labmon`，这些留在对方那边）。
容器私有的 `/dev/shm`（挂载来源是 `shm`）的已用记在 `info.rootfs.shm`，续租同样清掉；与宿主共用的 tmpfs不算。
看板把这两样合成 `lw`（`fleet.local_writes`）：labmon 之外的加私有 `/dev/shm` 到 1 GiB（`LOCAL_ACK`），续租、关机、换人前要先勾确认（[fleet.md「本地盘」](fleet.md#本地盘)）。

### 独占

行尾写 `exclusive=gpu`（独占所用的卡）或 `exclusive=host`（独占整台主机），用于开销评估、计时测量。

- 轮到它时先把卡（主机）留住，上面的任务跑完、腾空后才启动；留着期间预计在腾空前跑得完的任务照样放（回填，腾空时刻 `hold_until` 取上面任务预计结束的最晚一个，有一个时长不明的就不回填）。它运行期间那张卡（主机）也不放别的任务。
- 只有真在排队、卡在等腾空的才留着卡：被临时指令（项目暂停、drain、截止）或依赖挡住了，或因为别的原因放不了（缺文件、放不下、截止前跑不完、tag 到上限、在拷本地依赖、内存闸门），留着的卡当轮放掉，别的项目照常用。
- 只为 labmon 的任务留卡。挡着的是 labmon 之外的进程（同卡的 GPU 进程；整机独占另看连着两轮占 1 核以上的 CPU）时只能等它们用完，这时不留卡（主机）、不算卡在资源上，别的任务照常放。借来的主机上对方回来用最容易碰到。
- 占位任务不参与；不用卡、几乎不占 CPU（不到 0.2 核）的常驻任务（如等单元放行的监督进程）不用等它跑完，也不算打扰。
- 运行中连着两轮（约 20 秒）同卡（整机独占：同机，或 labmon 之外的进程占了 1 核以上）有别的进程，结果就不能用了：不管停法直接 SIGTERM，记“作废”，清单任务重新排队，单元由申请方重新申请；看板经 `labmon wait` 报 `void:`。放行前与作废看同一个判定（`intruders`）。
- 借来时对方在轻用的，独占卡也扣给对方的预留（扣完放不下就不放），多卡时先挑没给对方留的卡。
- 用量记录写明运行期间同卡、同机有没有别的任务，计时结果据此核对是否真的独占。

### 借来的主机给对方留余量

借来的主机（[fleet.md「借用」](fleet.md#借用)）上 worker 收到 `guest` 指令：只给指令里的项目用（`worker add` 也拒绝别的项目），带着给对方留的量 `keep`（显存、内存、CPU；`hold` 为借来时对方在轻用）。

- 借来时对方在轻用的，放行时从对方的卡（单卡就是它；多卡是 0 号卡与对方有进程的卡）的可用显存、容器内存里扣掉对方还没用上的预留；CPU 扣 max(对方实测, 预留的核数)。借来时对方空着的不扣，对方回来用时有了这人 GPU 进程的卡就算超出。
- 对方另起、`ka.sh` 停不了的保活（见下文“卡上有对方另起的”那条）占的核不论预不预先留、在不在说好不用的时段里，都另从可用核数里扣（`other.ka_cpu`），不和预留取 max，也不看连着几轮。
  核数按各棵保活树（根的 PID 与启动时刻）分开记累计、各自求差：改类（漏读一轮 guest 指令后又读到）的那一轮不会把它启动以来的 CPU 一起算进来，一棵退出不丢别的几棵这一段的核数，新冒出来的树第一轮为 0；只看 `/proc` 的累计，不掺容器用量减任务（有测量误差、会为负）。它的内存本来就在收不回的 `anon` 里，可用内存的算法不变。
- 对方用量（labmon 之外的进程各卡显存；收不回的内存 `anon` 减去我们的任务与所有保活，不按工作集算；CPU 是容器用量减去我们的任务、worker 与所有保活）超出预留：超出的那张卡不放新任务，内存或 CPU 触发整机退让时整台不放，回到预留以内 10 分钟后恢复。内存采用连续两轮确认加小幅滞回带（超出 `keep.ram + max(0.5, 0.1 * keep.ram)` 连着两轮才触发退让，退让后需回落至 `keep.ram` 以下才清零计数并进入 10 分钟冷却，避免常驻内存贴线微幅波动反复重置冷却窗；容器整机收不回内存到 95% `TIGHT_MEM` 时硬底线立即生效，不受滞回与轮次拖延，#263）。CPU 补齐对称的滞回上限（`guest_cpu_hi(keep.cpu) = keep.cpu + max(0.5, 0.2 * keep.cpu)`）+ 连续两轮确认（`GUEST_CPU_HOT = 2`，挡住刚停保活等单轮尖峰）与整机余量保护：当对方未占 GPU、单方 CPU 未达容器记账上限 40%（`GUEST_CPU_HEAVY_FRAC`）且整机 CPU 充裕（已用 < 80% `GUEST_CPU_TIGHT_FRAC` 且无限流）时，不触发整机退让，仅由 `cpu_room()` 扣减对方实测核数参与准入计算，避免轻度 CPU 波动一刀切挡死 GPU 任务；整机 CPU 紧张或限流时硬底线首轮即触发（#331）。
  “所有保活”含 `ka.sh` 管的和对方另起、`ka.sh` 停不了的（#37）：保活只占位，不算对方干活；组内探针给对方算预留时按 `[fleet] keepalive` 的字样认保活、两种都扣，两边才同口径。
  差别：worker 只认命令行里的 `keep_alive`，探针认整个字样列表（页面上点“这是保活”会往里加）。现在列表里只有 `keep_alive`，两边一样；真加了别的字样又借那台时，再让 guest 指令带上字样下发。
  保活按整棵进程树算（GPU 上的保活进程与它的子孙，如 DataLoader 子进程）：内存扣各进程 PSS 之和，CPU 扣这一段里的核数（`ka_cores`）。只扣 GPU 进程本身会把子进程的内存与核数算到对方头上（#29：27-15152 上少扣约 0.6 GiB）。组内探针给对方算预留时内存按同一口径扣（[fleet.md「给对方留的量」](fleet.md#借用)），两边才比得了；探针的 CPU 只有 `ps` 的 %CPU（进程整个生命期的平均），与这里的“这一段”不同。
  保活这一轮没认出来（刚拉起还没建 CUDA 上下文、nvidia-smi 超时）时，上一轮认出的保活进程还在（PID 与启动时刻都对得上）就照样算保活（停不了的照样算停不了的）；CPU 按整棵树的累计求和求差（`cpu_since`，同任务的用量），新进树的保活连它启动以来的 CPU 一起扣（所有保活合起来那份，从对方用量里扣；停不了的另扣的那份见上，新树第一轮为 0），不会连着两轮判超出。
- 对方说好不用到某个时刻（`keep.away`，用户在借卡弹窗里勾的，取约定时间；Issue #30）：到那时以前不预先留（卡、容器内存、CPU 都不扣对方还没用上的部分，CPU 只扣对方实测），也不判对方的内存、CPU 超出（此刻占着的照算在可用量外；勾上前已有的超出这一轮起就不挡，不等 10 分钟）。CPU 连着几轮超出照样累计（`cpu_hot`），只是不判；作废那一轮起已连着两轮超出的立刻算超出。
  对方回来只认两件事，回来了就作废这次（`end_away`，记“借来的主机”事件），这一轮起按普通规则；状态 `guest.away = {until, end, why}`，看板据 `end` 清掉、提醒。到点后同样按普通规则。
  - 新的对方 GPU 进程：说好不用开始时（worker 第一轮看到 `away` 时；重启后以重启时为准）对方已有的 GPU 进程（轻用时开着的 Jupyter 之类）照算在可用量外，不算回来、不挡那张卡，变大了也不算（第一轮没读到 GPU 表就等读到了再取）；勾上前那张卡已记的超出同样这一轮起就不挡；之后新出现的，那张卡当轮就不放新任务，连着两轮都在才作废（归属只看一次采样会误判：任务刚结束 nvidia-smi 还列着、宿主 PID 对不上）。
    对方新起的 `ka.sh` 停不了的保活（如对方的看门狗拉起了脚本不同的保活）不算回来、不作废，只是那张卡不放（保活只占位、不算对方干活；维护者 11-09 定，#37）；同一张卡上另有新的对方进程照样算回来。到点、作废或指令不带 `away` 后基线清掉，再勾（约定时间相同也一样）重新取、从头计。
  - 内核杀了 labmon 之外的进程（`owner_oom`，什么时候算见下面通用的那条）。
- 卡上有对方另起的、`ka.sh` 停不了的保活（见「保活」）：在预留以内也算那张卡超出，原因里写明要对方停。它不算对方的内存与 CPU（见上），只挡它所在的那张卡，别的卡照放（#37；以前算成对方的用量，多卡时会让内存或 CPU 超出预留、整台不放）。
- 快撞上限：对方超出预留、且那张卡空闲显存不到 1 GiB，或容器里收不回的内存到上限的 95%。不停正在跑的（这一格跑完，停了白跑），状态里记 `guest.tight`，看板提醒用户线下和对方商量，要停就点「现在停」。
- 我们的任务 `oom_score_adj` 设 1000（清单任务的外壳与单元 exec 前），真撞上容器内存上限时内核先杀我们的。
- 被挤掉（只看借来的主机上失败的清单任务，判定同[用量](#用量)里的 OOM：`oom_of`）：容器内存 OOM 被杀；或 CUDA OOM 且对方在它的卡上用过显存。是就不记失败、重新排队，同一任务最多两次，经 `void:` 报；不记 `oom`，不抬同类的估计。
- `oom_kill` 涨了又不是我们的任务被杀：记内核杀了 labmon 之外的进程（`owner_oom` 事件），看板据此提醒、调高预留，说好不用的这次作废。
  上一轮还有我们的任务进程、或有任务在跑时不算：我们的任务 `oom_score_adj` 是 1000，有它们在内核一定先杀我们的；DataLoader 子进程或某个 rank 被杀、
  任务以退出码 1 退出或接着跑时 `squeezed_by` 认不出，这时只记一条“借来的主机”事件，不算对方的。

## 用量

worker 每轮现读主机容量（各卡显存与利用率、cgroup 内存上限、工作集与收不回的内存 `anon`（用量 − 文件页，含 shmem，不算页缓存，见[准入](#准入)）、CPU 配额、磁盘、容器启动时间），并记每个任务的内存（任务归集进程 PSS 之和）、核数与显存
（nvidia-smi 给宿主机 PID，经 `/proc/<pid>/sched` 对回容器 PID；3.10 内核可行），写进 `status.json`（运行中任务的开始时刻 `t0`，epoch 秒）。
任务进程归集（`job_procs` / `proc_tree`，#196）统一排除 worker 自身子树与其他运行中任务根树：单元申请（`slot`）按根进程 PPID 树归集，当根拥有独立进程组（`pgid == root_pid` 且不同于 worker 自身 `pgid`）时并入同 `pgid` 进程及其子孙（中间进程退出导致工作进程脱壳成 `ppid=1` 也不漏计；共享 `pgid` 时不按 `pgid` 合并，避免误拉）；清单任务（及旧 `gpu_queue.sh` 任务）按 PPID 树并入独立会话（`sid == root_pid` 且不同于 worker 自身 `sid`）与独立进程组进程及其子孙，已归属单元的进程不重复记。
对不上的计算进程记为“labmon 之外”。旧 `gpu_queue.sh` 正在跑的任务也统计（`external`，开始时刻 `t0` 从状态目录的 `current` 换算）。

任务结束时写一行到 `usage.jsonl`：起止 `t0` / `t1`（epoch 秒）、项目、峰值显存与内存、平均核数、运行期间所用卡的平均利用率（`gpu_util`）、时长 `min`（已扣除运行期间 SIGSTOP 挂起时长，另记挂起秒数 `sus`；挂起时长由 `measure` 按进程树 `T` 状态累计在 `use.sus_s` 中，worker 重启接管时找回；旧行没有 `sus` 不迁移，#149）、退出码、估时、GPU 型号、
占的卡数 `cards`、竞争期动态时间切片 `c_spans`（`[[s, e], ...]`，无竞争显式写 `[]`，缺键旧行按 `[t0, t1]` 自然衰减过渡，#797）、放行前等了多久 `wait`、是不是停下重排的（`requeued`；共享清单被隔离作废的一格也记真，另带 `fenced`；共享清单的行另带第几次认领 `attempt`）、失败是不是 OOM（`oom`，见下）、GPU 段（`v_back` 用卡的进程都退出满 3 分钟后又回卡几次、`v_tail` 最后一次离卡到结束几分钟；没用过卡的为 `null`，12-03 前的行没有，#582，见[准入](#准入)的显存让出），以及同卡、同机还有谁；CPU 与读写见下。各主机的都在共享盘上，worker 一起读（`load_hist`，文件变了才重读）：借来的主机一上来就有同类记录。供资源估计、预计时长、`fit` 与公平份额用。

清单任务失败（不是停下、作废的）时认一下是不是 OOM（`oom_of`，#62）：这一次的日志末尾 40 行是 CUDA OOM 记 `oom: "vram"`；运行期间容器的 `oom_kill` 计数涨了
（cgroup v1 没有这个计数时看 `memory.failcnt`）、且退出码 137 或没留退出码，记 `oom: "ram"`；都不是为 `null`（11-10 前的行没有这个字段，当作不是）。
被挤掉的照旧重排（`squeezed_by` 用同一个判定），不记 `oom`，挤满次数（`SQUEEZE_MAX`，2 次）后记失败的也不记：借来的主机上被对方挤掉（容器 OOM 被杀；CUDA OOM 且对方在同卡）；运行期间同卡有让出了显存的任务回到卡上、之后 CUDA OOM 的（#582，见[准入](#准入)的显存让出）。
记了 `oom` 的，失败事件与队列日志句尾写“CUDA 显存不够（OOM）/ 容器内存撞上限被杀（OOM），同类下次估计抬高”（见[准入](#准入)的资源估计）。
子进程被杀、主进程以退出码 1 退出的（DataLoader worker 被杀）认不出；单元申请没有日志、不知道退出码，不认。

### CPU 与读写

都是读本机 `/proc` 与 cgroup 的累计计数、两轮求差，沿用 10 秒一轮的采样，不另起线程、不遍历目录（Issue #5 期 1 量，#6 期 2 用）。
任务的 CPU 峰值进 CPU 记账的估计（见[准入](#准入)）；共享盘慢时扫描与拷本地依赖让路、另记“读写拥塞嫌疑”（见下）；读写的量与 `io=` 准入不看。

- **每个任务**（`measure`）：会话里各进程 `/proc/<pid>/io` 的 `rchar`、`wchar` 加起来（read / write 系统调用的量，共享盘与命中页缓存的都算；子进程被回收时内核把计数并进父进程，求和不重不漏），
  核数同以前。运行中任务的 `use` 带此刻的 `rd`、`wr`（MiB/s）、累计 `rd_b`、`wr_b`（字节），以及按 60 秒窗口算的峰值 `cores_peak`、`rd_peak`、`wr_peak`；
  任务结束时这五项与清单的 `cpus`、`io` 写进用量行。worker 重启接管任务时从旧状态的 `use` 找回上一轮的计数，累计读写与峰值窗口接着算；只有从期 1 之前的 worker 升级上来的那一次（旧 `use` 里没有计数）从接管时算起。合计变小的那一轮（回收者不在进程树里）按 0 算。
- **主机**（`Worker.press`，状态的 `info.press`，“此刻”取近 1 分钟的差值）：
  - `thr`：CPU 被配额限流的周期占比（%，cgroup `cpu.stat` 的 `nr_throttled ÷ nr_periods`）；
  - `nfs`：共享盘（`/proc/self/mountstats` 里 `data_root` 所在的 NFS 挂载）READ、WRITE 每次的平均执行时间 `ms`（含客户端排队；这段没有读写为 null）、每秒次数 `ops`、`mib`（MiB/s），
    客户端地址 `addr`（同一物理机的几个容器相同），基线 `base`、样本数 `n`、此刻慢不慢 `slow`（见下）。计数是宿主机挂载的，同一物理机的几个容器共用一份；
  - `disk`：本地盘（`/tmp` 背后的块设备：cgroup blkio / `io.stat` 里本容器读写最多的那块，读不到用 mountinfo 的设备号；`local_dev`）在 `/proc/diskstats` 里的忙碌占比 `busy`（%）与每次平均用时 `await`（ms）；
  - `psi`：有 `/proc/pressure` 时（4.20 以上的内核；29 是 3.10，没有）各项的 `some avg60`。
  计数变小（容器重启后 cgroup 归零、换了设备）的那一项那一轮为 null；worker 刚启动的第一轮都为 null。
- **CPU 限流**（#39，状态的 `throttle`）：`thr` ≥ 25%（`THR_HOT`）起算一段限流，降到 10%（`THR_COOL`）以下才算结束（`thr_step`，滞回免得在门槛上来回跳；`thr` 为 null 的那一轮沿用）。
  限流中状态写 `throttle`：`{since 起点, for 已持续秒数, thr, alert 持续满 10 分钟（THR_HOLD_S）, over 超核的任务, other labmon 之外此刻占的核（不含保活，含旧 `gpu_queue.sh` 的任务）}`，其余时候为 null；
  超核（`cpu_over`）：最近一个 1 分钟窗口的核数（`use.pks`，没有或过了两分钟取每轮的 `cores`）≥ 开跑时导出的 `LABMON_CPUS` × 1.5、且多出至少 1 核，占位任务不算。
  起点写在状态里，升级、重启时 `load_prev` 找回（状态没过期时），告警不从头计时。准入与推演不看它；看板按 `alert` 告警（[workbench.md「告警」](workbench.md#告警)），门槛只在 worker。`labmon worker status` 也列一行。
- **基线历史**：每 5 分钟往 `press.jsonl` 记一行这 5 分钟的聚合值 `{t, ms, ops, mib, busy, await, thr}`，留 14 天（`append_jsonl` 按保留期修剪），worker 重启时读回。
  共享盘慢的基线 `io_base`：近 14 天每秒不少于 2 次读写（`IO_MIN_OPS`）的样本的 95 分位，且不低于 20 ms；样本不到 288 个（约一天）时取 20 ms。
  次数下限是为了把 worker 自己的小写排除在外：同一物理机 3 个容器的 worker 每 10 秒各写一次状态，合计不到 1 次/秒，几次小写的时间不代表盘慢不慢；真有任务在读写时次数远高于它（一个读者在 500 ms/次时仍有 2 次/秒）。
  **共享盘慢**（`nfs_slow`，状态里 `info.press.nfs.slow`）：此刻每次读写的时间超过基线，且每秒不少于 2 次。
  `press.jsonl` 写不进时只少这一行历史（基线照用内存里的），不影响这一轮的采样与准入，5 分钟后再试；连续失败只在 worker.log 记一次。
- **`LABMON_CPUS` 与纯 CPU 降优先级**：开跑时导出（单元申请放行时经 `.ok` 带给客户端；旧 worker 的 `.ok` 不带时客户端按 `--cpus` 取，没写按 1 核），是开跑时给这个任务的核数（开跑满 3 分钟后记账会按实测回收，导出的值不变）：估计（`estimate` 的 `cpus`，见[准入](#准入)；按实测收小了记账的仍是清单的 `cpus=`，`cpu_threads`）封顶到该任务在这台的上限（`cpu_give` / `cpu_limit`：GPU 任务取配额上限 `cpu_cap`，带 GPU 主机上的纯 CPU 任务扣掉 GPU 保底核数；历史是各主机一起看的，在 17 核的主机上量到的峰值到 7 核的主机上不能照给），至少 1（写了 `cpus=0` 的不记账，导出 1）。
  带 GPU 主机上启动非占位纯 CPU 任务（`ngpu == 0`）时，自动降低 OS 调度优先级（`cpu_only_nice`：`nice +10`，优先保障 GPU 主进程与 DataLoader 时间片；清单任务优先 `nice -n 10` 缺失回退 `os.setpriority`，单元申请在 `execvp` 前 `os.nice`，权限或命令受限时静默降级不崩启动）；无 GPU 主机不降优先级（#225）。
  容器里 `nproc` 报的是宿主机的核数（29 上 144，配额只有 17），项目拿 `LABMON_CPUS` 设线程数、DataLoader 进程数。
  任务环境里没设（或为空）的 `OMP_NUM_THREADS`、`MKL_NUM_THREADS`、`OPENBLAS_NUM_THREADS` 缺省设成 `LABMON_CPUS`（`cpu_env`，#38；清单任务与单元都一样，`cpus=0` 的是 1）：
  不设时 BLAS、OpenMP 与 PyTorch 按 `nproc` 起线程，一个任务就能把配额用满、被限流。已设的不盖：worker 与单元申请方自己环境里的不动，
  清单的 `.env` 与清单行前缀（`OMP_NUM_THREADS=8 python …`、`export …;`）在补缺省之后才生效（`bash -c` 里先 source `.env` 再 eval 命令行），要更多线程的在这两处写一行。
  按 `LABMON_CPUS` 设并行数的任务（现在也包括没自己设线程数的 BLAS/OpenMP 任务），历史峰值只会照着给它的核数长（给 1 核就只开 1 个、量到的也是 1 核），所以第一次要写 `cpus=`；没写又没历史的按 1 核。
- **开跑核数给多给少**（`cpu_fit`，#46；状态里运行中任务的 `cpu_fit`）：开跑满 10 分钟（`CPU_FIT_WARM_S`，接管的从接管起量；独立于运行中记账回收的 3 分钟窗口，避免短窗口误报告警）才判，给的核数是开跑时导出的 `LABMON_CPUS`。
  “给少了”（`low`）：近 10 分钟各 1 分钟窗口核数（`use.pks`）的平均不少于给的 × 0.9（`CPU_BOUND_FRAC`），且所用的卡里有近 10 分钟利用率低于 50%（`UTIL_LOW`）的：卡吃饱了加核也没用，不用卡的不判（单线程脚本本来就只用 1 核）。若队列 `.env` 或清单行已显式将 `OMP_NUM_THREADS`/`MKL_NUM_THREADS`/`OPENBLAS_NUM_THREADS` 固定到 `<= give`（`thread_cap` / `job_thread_cap`，跳过引用 `LABMON_CPUS` 的动态写法），或同类历史（`tag_name › tag › name` 第一档）在曾分配更高 `give`（`> 当前 give`）的已完成记录中最高 1 分钟峰值仍 `<= give × 1.1`（`cpu_higher_peak`，证明加核也吃不进去），直接抑制 `low`（#286），避免单线程任务在 `cpus=1 ↔ cpus=2` 之间触发互斥告警；`gpu_slack`（`fit` 与调 par 提示）共用同一抑制逻辑。
  建议值 `sug` 是给的 2 倍，封顶到这一类每条最多能给的核（`cpu_budget`，#112）：labmon 全停时能给的（`cpu_room`，已扣 labmon 之外的、给对方的预留与停不了的保活）减去同机别的任务（别的项目的、本项目别的类的）已记的核，再按本项目同一类（`cpu_cls`）此刻同时在跑的条数均分、向下取整：
  同类几条车道照同一条建议改清单，加起来也不超过配额（配额 7 核、同类两条各给 2 核时建议 3，不是 4）。不比给的多（已给到配额、配额被别的任务与同类分完了）为 null；读不到配额的不封顶。
  给少了的另带 `room` `{per 每条最多几核, cap 记账上限, other 别的任务已记, out labmon 之外与预留占的, same 同类几条, kept 有没有给对方留}`（读不到配额为 null），看板写进告警。预算是判出那一刻的，跟着这次运行留到跑完。`fit` 的“先给它那条车道加核”就是它（只看 `how`，不看 `sug`）。
  “给多了”（`high`）：只认写了 `cpus=` 的（估计来自提示值；按历史估的会往实测靠，按实测收小了记账的已经让出，都不判），跑到现在的 1 分钟峰值 `cores_peak` 不超过给的一半（`CPU_SPARE_FRAC`）且少至少 1 核（`CPU_SPARE_MIN`）：看整段峰值，开头加载阶段用过的核不算多给。
  建议值按峰值 ×1.1 取整（`cpu_from_peak`，与 `estimate` 按历史估同一处）。写成 `{how, avg, peak, give, sug}`（给少了另有 `room`），都不是为 null；占位任务不判。`low` 同一次运行判出来就留到跑完（`Worker.cpu_hints`，接管时找回），避免测量在门槛两侧来回时反复出现、消失；`high` 则会结合同类历史完成最高峰值（`cpu_hist_peak`）并在运行中随单调递增的 `cores_peak` 复核：若任务后续进入高核阶段使峰值抬头、不再满足 `high` 门槛，自动清除 `cpu_fit` 且本次运行不再反转判为 `low`，避免多阶段任务早判锁死与 `cpu_high` ↔ `cpu_low` 反向乒乓；`fit` 要此刻的样子，照旧现算。只做提示：准入与记账不看它（同类一直给多了的由 `estimate` 收小记账，见[准入](#准入)），看板据此出只给实验会话的 `cpu_low:`、`cpu_high:`（[workbench.md「告警」](workbench.md#告警)）；写进状态时补上类 `cls`（tag，没有 tag 取去掉种子编号的名字）与 `by`（`tag`/`name`，`cpu_cls`），看板按它合并同类。
- **共享盘慢时让路**（`Worker.io_yield`）：共享盘慢时不开始新的共享盘扫描与本地盘扫描（`Disk.step`，共享盘的写在状态的 `disk.yield`），不起新的拷本地依赖的线程（等待原因写“共享盘慢…，推迟拷 N 个本地依赖”）；已经在做的不打断。
  同一件事连着推迟满 30 分钟（`IO_YIELD_MAX_S`）就照做一次、重新计时：一直慢时扫描每 30 分钟做一件，每个拷贝最多晚 30 分钟。开始推迟与推迟满照做时各记一行 worker.log。准入不看。
- **读写拥塞嫌疑**（`Worker.io_suspect`，事件 `io_suspect`）：在跑的非占位任务已跑过同类历史给的预计时长（`duration` 的 `same`；借来的比值、清单估时不算）的 1.5 倍（`SLOW_RATIO`），且此刻共享盘慢，记一条事件：已跑与同类时长、此刻 ms 与基线、每秒次数，以及同一物理机上在跑的别的任务。
  同一任务只记一次（运行中任务的 `io_sus`，写进状态、接管时找回）。只记录：不告警、不改准入与推演。同一物理机按共享盘的客户端地址 `addr` 认（29、29-15158、29-15159 相同）：`peers` 读别的主机状态时记下 addr 相同、没过期的那几台在跑的任务；
  ms 与次数只用本机读到的这一份，同一物理机几个容器读到的是同一份计数，不相加。

## 准入

每个请求（清单队首的任务，或一次单元申请）带资源提示；能不能放、选哪几张卡、独占留卡与回填、给对方的预留只有一份规则（`place`），输入是资源快照（`Worker.snapshot`）：真放行按实时采样拼，推演在模拟的时间轴上维护同样的快照。

- **资源估计**（`estimate`）：显存、内存逐项依次看（#61、#282）：同 tag 下去种子同名（`tag_name`，即 `(tag, base_name)`）› 同 tag › 去掉种子编号后同名的历史（近 5 次峰值的最大值 × 1.1）›
  清单写的提示值（`vram=`、`ram=`，大于 0 才算写了）› 同一条队列的历史（同样 × 1.1）› 0。同一批次 `tag` 下有多个变体时，已有自身样本的轻量变体优先命中“同 tag 同名”，不被重变体污染；尚无自身历史的新变体再回退到“同 tag”。
  **跨模型粗粒度历史保守保护**（#785）：当任务声明了 `tag`、尚无自身 `tag_name` 精确历史而回退到粗粒度历史档（`tag` 或 `name`），且清单显式申报的 `vram=` / `ram=` 显著高于该旧历史估算值（显存满足 `vram >= 2 × hist` 且 `vram − hist >= 4 GiB`，`HINT_GUARD_MULT` / `HINT_GUARD_VRAM_GB`；内存对称满足 `ram >= 2 × hist` 且 `ram − hist >= 8 GiB`，`HINT_GUARD_RAM_GB`）时，逐项改按清单显式提示值保守估算（来源标明“提示值（清单 vram=/ram=… 显著高于同 tag/同名历史 …，无自身实测前保守估算）”，显存触发时 `util` 置空；提示值来源判定统一经 `is_hint_src`，`card_need`/`ram_need`、`fit` 与 `par_more` 全链路零分叉）。一旦该 `tag_name` 跑出首条自身有效实测，立刻切回“同 tag 同名”实测历史，不长期浪费卡位；未写 `tag` 的任务以 `name` 档为最细粒度自身历史，不触发本保护（避免无 tag 老清单无法收敛）；局部 `reset-hist --tag T --name heavy` 清掉重变体自身历史后回退到同 tag 轻变体时亦由本保护自动兜底；若同档已有更高的 OOM 下限仍取大者。同一份清单里可以是完全不同的任务，同队列是最弱的一档，不盖过明写的提示值：
  新 tag 的大任务追加进跑过小任务的清单，按它写的 `vram=` 估（以前按同队列估成小任务的峰值，一张卡同时放行好几个、OOM）。没写提示值的那一项照旧看同队列。
  来源分开记：显存 `src`、内存 `ram_src`（一项写了提示值、另一项没写时两者不同）；同时给出单跑（同卡没有别的任务）时的平均 GPU 利用率 `util`，跟着显存的来源走（显存用的是提示值或 OOM 下限时没有）。
  历史只认跑成功的、或跑了 5 分钟以上的，且不是 OOM 的（用量行的 `oom`，见[用量](#用量)）：OOM 那次的峰值是被当时可用的量截住的，比真实需要小。
  “近 5 次”按跑成功的数；跑了 5 分钟以上又失败的（不是 OOM）没跑完，峰值只是下限，只在比这 5 次里最旧那条新时参与取最大值，只能抬高、不占名额（`peak_rows`，#134：以前近 5 次都是这种失败时，估计掉到它们的小峰值）；一次也没跑成功的照旧取最近 5 条。CPU 的峰值核数同样这么取。
  **连续瘦身离群淘汰**（#294，仅内存与显存，严守硬资源 OOM 物理边界、不做在跑下调与尾段叠跑）：同一档窗口内，若最近连续至少 3 次（`OUTLIER_DROP_N`）跑成功且非 OOM 的记录（含期间与之后的非 OOM 记录）峰值均严格低于窗口全量最大值的 50%（`OUTLIER_DROP_FRAC`，显存按单卡 GiB 折算），且这批记录之间及之后没有同资源 OOM，认定负载已稳定瘦身（如修复内存泄漏），截断旧离群高点、仅按瘦身后的连续低峰计算 `max × 1.1`；仅 1–2 次低峰、中间穿插高点或近期发生同资源 OOM 时不提前淘汰。
  **OOM 后抬高**（#62、#282）：同 tag 同名、同 tag、同名各档里，取这一档最近一次跑成功之后的 OOM 记录，给 OOM 的那一项（显存或内存）一个下限 max(那次放行时的估计 `est` × 2, 那次量到的峰值 × 1.1)，几条取大；其中粗粒度“同 tag”档的 OOM 下限仅在该变体在“同 tag 同名”档尚无自身画像（无跑成功记录、且对该项无有效峰值及自身 OOM）时才回退采纳，避免重变体 OOM 污染同批轻量变体，同时轻变体自身 OOM 时下限照常生效。
  这一项的估计取 max(上面按顺序取的值, 下限)，提示值写小了的同样抬高。来源写成“同 tag 同名 上次 OOM：放行时估 7.1 GiB ×2”（峰值那头大时写“OOM 时峰值 14.9 GiB ×1.1”；新变体回退时写“同 tag 上次 OOM：…”）。
  连续 OOM 连续翻倍（每条的 `est` 已含上一次的下限：7.1 → 14.2 → 28.4 → 整卡），按整卡、整个容器封顶（见下）；这一档有一次新的跑成功（退出码 0；跑了 5 分钟以上又被停下或别的错误退出的不算，没证明资源够）就回到按实测估。同队列一档的 OOM 不算（同一份清单里可以是完全不同的任务）。
  峰值是 10 秒一采的，几十秒就 OOM 的常常采不全，所以两头都取；放行时估计是 0、又在第一次采样前就 OOM 的，这次学不到。OOM 也可能是程序错误（batch 写大了）：不自动重排，照旧留 `.failed`，翻到整卡后再 OOM 一直挂着，由实验会话看日志。
  CPU（整数核 `cpus`，来源 `cpu_src`）另有顺序：清单的 `cpus=` 优先，其次同类（同 tag 同名 › 同 tag › 同名 › 同队列）近 5 次 1 分钟峰值核数（`cores_peak`，期 1 起才记，之前的旧行当没有历史）的最大值 × 1.1，都没有按 1 核（`CPU_DEFAULT`）。
  **`cpus=` 写多了按实测连续收敛记账**（`cpu_shrink`，#91、#292）：写了 `cpus=n`（n ≥ 2）的，同 tag 同名 › 同 tag › 同名第一档有峰值的近 5 次历史里至少 1 次（`CPU_SHRINK_N`），**或**本机及同共享盘活跃主机（`peer_st`）上有同变体（有 `tag` 匹配 `(tag, base_name)`，无 `tag` 匹配 `base_name`，`live_cpu_rows`）在跑满 10 分钟稳定观察期（`CPU_LIVE_SHRINK_S`）的实测峰值轨迹，且每一条样本当时实际导出的核数（历史行的 `give` 或在跑任务的 `cpus_export`）都不少于 n（#99 护栏：小配额主机封顶的、把 `cpus=` 改大后的旧行、没记 `give` 的旧行都不算数），取全部样本峰值最大值按 `cpu_from_peak`（×1.1 取整、至少 1）算得核数比 n 至少小 1 核（`CPU_SPARE_MIN`）时，没开跑的即收敛按该核数记账；估计里另记 `cpus_set = n`，来源写成“清单 cpus=4 偏大：同 tag 同名 近 1 次峰值 1.2 核 ×1.1（开跑仍给 4 核）”（纯在跑轨迹写“在跑 1 个峰值…”，两者并存写“近 N 次+在跑 M 个峰值…”）。本变体已有自身在跑稳定轨迹而历史只命中粗粒度 `tag` 档时，优先采用自身在跑轨迹（#282 变体隔离）。只收记账：开跑导出的 `LABMON_CPUS` 与缺省线程数仍按 n（`cpu_threads`）；收小后跑的行给的仍是 n，峰值照旧低就一直收小；后续有一次实测峰值抬高到 `cpu_from_peak >= n` 即自动回到按 n。`labmon worker status` 的运行、等待行末尾写“CPU 按实测记 N 核（清单 cpus=M…）”。
  取整（`job_cpus`）：四舍五入、至少 1，写 `cpus=0` 的是 0（不记账，CPU 再紧也不挡它）；平时约 1 核的任务 ×1.1 后仍记 1 核。
  显存要的是“估计值 + 1 GiB”（`need_mb`，准入、推演、放不下的判断与 `fit` 共用）。
  按历史估的超过一张卡腾空后能给的（总显存 − 给对方留的 − 1 GiB），放行时按整卡算（`card_need`）：卡上没有别的任务就放，原因里写“超过整卡按整卡算”。
  一次 OOM 的峰值就是整张卡，×1.1 之后比卡还大，不封顶的话同类任务永远排不上；配置没改的会再 OOM 一次、记失败。记账照估计值，跑着时这张卡不再放别的。清单里写的提示值超过卡照样“放不下”。
  内存同理（`ram_need`，#62）：按历史估的（含 OOM 后的下限）超过 labmon 全停时能给的减去余量，按这整份算，labmon 别的任务都没在跑就放，原因里写“估计 X GiB，封顶为 Y GiB”；
  不封顶的话翻倍后比容器还大的会一直“放不下”。记账照估计值，跑着时不再放别的；清单写的 `ram=` 超过容器照样“放不下”。
- **开并行车道前的判断**（`labmon worker fit`）：判断就是真放行的 `place`：从状态拼出快照（`fit_snapshot`：卡的空闲取 `room.gpus` 加回保活占的（worker 停不了的 `keepalive.stuck` 不加回，#102），在跑的按记账扣内存与核，tag 上限、对方超出预留与有停不了保活的卡 `room.owner` 照挡；独占任务留着的卡与成组成员留着的资源照状态的 `room.holds`、`room.gholds` 还原，留到的时刻前跑不完的不放、跑得完的照回填，#592），
  请求同真放行（登记的 `--gpus` 限卡只在登记那台上算），判可以的按 `acct_job` 记进快照再判下一行；临时指令同真放行：持久的挡法、截止（续租、约定归还）前按这一行的预计时长跑不跑得完，
  借来的主机上对方的内存或 CPU 超出预留、刚回落时整台不开（同真放行的 `guest_block`，状态的 `guest.block`），只是某张卡超出的只不放那张（`room.owner`），给对方留的显存照 `room.keep` 扣进整卡封顶；时长同真放行按此刻同卡并行数（同 `k_now`）与在跑同类的进度估；独占看得到卡上 labmon 之外的进程（状态的 `gpu_procs`，停得了的保活不算）与整机认得准的外来核数（`room.other_cpu`）。fit 只多三条：
  估计只有提示值（没有实测）的只放空卡、不与别的任务同卡（卡上有 labmon 的、旧队列的任务或 labmon 之外的进程都不算空，保活除外；不用卡的只在这台没有 labmon 任务在跑时开；同一次 fit 先分了它，后面的行也不与它同卡、同台）；
  卡近 10 分钟利用率低于 `UTIL_LOW`（50%）、上面在跑的近 10 分钟各 1 分钟窗口核数平均不少于给它的核数 × `CPU_BOUND_FRAC`（0.9）的（`cpu_fit` 的“给少了”，见[「CPU 与读写」](#cpu-与读写)：被 CPU 卡住），不在这张卡上开，说先给它那条车道加核（`cpus=`）、这台还能给几核；
  容器在限流时（状态的 `throttle`，门槛同 #39 的限流告警：`thr_step` 的 `THR_HOT`、`THR_COOL`）整台不开，说先减线程（`gpu_slack`，#37；调 par 提示也用它）。
  真放行 `place` 的 `pre` 里挡整台的内存闸门、本地盘闸门（状态的 `gate.on`、`disk_gate.on`）同样整台不开（#592）。
  资源放得下之后再过一遍这台的排队规则（`FitHost.queue_block`，#592）：与真放行同一个 `admit`（公平份额、防饿死、屏障与回填），这台在等的请求取状态里有排位的那些、照上一轮的结论（没放行；卡在资源上的只有当时的屏障，它预计何时放行取 `pos.until`），
  问的这一行当新来的（开始等的时刻为此刻；这台本来就在等的同一行沿用它的 `since`），调度设置读这台的 `sched.json`、用量取状态的 `share.use`。排在屏障后面、预计在它放行前跑不完的说“这台他项任务已等 N 分钟（…）… → 排在它后面，此刻不放”（别的项目不写名字）；
  按公平份额排在屏障前面的、跑得完回填的照放。算力池的“立刻可放行”就是这一句（以前只按资源判，搬过去被屏障挡住，下一轮又搬走）。
  放不下的结论：labmon 全停也放不下的（`nofit`：卡数、显存、内存、核数不够，原因与真放行同一句）写“这台跑不了”，其余写“排在已有车道后面”（#94）。
  `--list ROOT JOBS --project P`（#35 B）一次看一条清单：行取清单里没标完、不在哪台跑着的（`rows_left`；状态目录 `current` 里在跑的也不分，放它的主机状态过期了也一样），单列、不分的（超过 3 条折叠为前 3 条与总数，#200）：前置还没满足的（`after=` 没跑成功、`afterany=` 没跑完、等不来、成环，判法同真放行的 `dep_block`，原因写是哪一个前置；前置都满足了的照常分，#144）、有别的行写了依赖等着它的（挪走后等它的何时开始会变）、成组、占位的；看板给共用 worker 目录的在用主机（`config.home_peers`，普通用户只给他能用的），
  worker 在一台上读这几台的状态（过期的写明没算，持久临时指令挡住这个项目的不排）；每台主机摘要行仅当存在其他项目在跑或排队时附极短聚合提示（如 `他项 2 跑/8 排，忙至 23:40`，不含占位任务与暂停清单，绝不输出他人项目名或任务名；卡行上非本项目的在跑任务同步脱敏为 `他项 N 跑`，#197）。按清单顺序，每行先在这次分到车道最少、且他项在跑+排队总数更轻（次级按预计忙到时刻更早、再按主机顺序）的那台上试，哪台都放不下就到此为止，输出各台能再开几条、放哪几行。
  卡近 10 分钟的利用率（状态的 `util10`，「在用时多高」：卡上有保活的那几轮不记；页面上用的是另一种口径「吃满程度」`gpu_busy`，见 [workbench.md「GPU 利用率」](workbench.md#gpu-利用率)）只列出来、不据此劝阻（#67）：nvidia-smi 的利用率是“有核函数在跑”的时间占比，到 100% 不等于算满，27 上的小任务并行 4 条与 6 条每条都是约 20 分钟。
  说可以开的，句中写同类在那张卡上并行 k 条（含它）时约要多久（`duration` 的 k，见[预计时长](#预计时长)）。
  请求按登记过的清单里那一行拼，与真放行同一个请求（`known_lists` → `list_row` → `job_of` → `queue_req`）：同类按这一行的 tag、去种子名、所在清单找（顺序同上），`cpus=`、`gpus=` 照清单，项目取登记的。
  先找本机登记的清单，再按主机名找别的主机的，各按登记文件名的顺序取第一条（写了 `--project` 的只认这个项目；一次 fit 只读一遍登记与清单），每句末尾写明用的是哪台的哪条清单；
  找不到的只按名字找同类，句末写“清单里没找到这一行，按名字估；先把它追加到已登记的清单（比如占着卡的那条末尾）再问”。
  `--list --json`（#25）只看这条清单还会跑的第一行，打一行 JSON：`{head 行名, need {ngpu, vram, src 显存估计的来源, ram, cpus}（与真放行同一个请求的估计）, dur 预计分钟, hosts {主机: {ok, why}}}`；
  `--hosts` 里各台都单独判（不按分车道最少的轮），`ok` 同上面的判断（资源、临时指令与闸门，再加这台的排队规则），没登记、状态过期的那台 `ok` 为假、`why` 写原因。状态目录 `current` 里记着的任务算在跑、不再分，放它的主机看板说已归还（`returned.json`）的除外（容器没了，任务也没了，同 `run_elsewhere`）。
  所以问之前先把任务追加到同机占着卡、还有没跑完的行的那条（已登记的）清单末尾：排在它后面不会马上放行；fit 说可以开车道，再把这几行挪进新清单（两份清单都整体替换）并 `worker add`。
  不要为了让 fit 找得到就先 `worker add` 一条新清单：worker 立刻按准入放行，只有提示值这种 fit 该拦的情况就拦不住了。
  估计用的是清单提示值的（含触发跨模型粗粒度历史保守保护的提示值，`is_hint_src`，#785）只放空卡（用卡的看显存的来源 `src`，不用卡的看内存的 `ram_src`；无历史放不了时句子里写“没有同 tag、同名任务的实测，清单写了 vram=X，还没有实测（同一条清单里别的任务的历史不用）”，触发保守保护放不了时直接带出保守保护原因；
  不用卡的写 `ram=`）：提示值常偏离实测，同卡并行时显存估小了会 OOM，内存估小了是容器 OOM；空卡上单跑与排在原车道后面单跑一样（#35 B 起；以前一律不开）。同一条清单里只有别的任务的历史时也这样（#61 以前按同队列判可以开车道）。
  来源是 OOM 下限的按历史处理，放得下就说可以开车道，句中写出来源。
  不用卡（`gpus=0`）、有同类历史的不看显存与卡的利用率（同真放行），只看内存与 CPU。
- **记账**：运行中的任务按 max(估计值, 实测) 记（内存整个生命期都是；显存直到让出，见下；CPU 只在开跑后 3 分钟内，之后见下一条的回收），刚起来还没涨上去也按峰值占位；CPU 的估计封顶到记账上限（`cpu_give`，与 `LABMON_CPUS` 同一个数，推演里开跑的也这么记）。
  CPU 另有回收（#65、#292）：开跑（接管旧 worker 的从接管起量）满 3 分钟（`CPU_WARM_S`）后，估计那一份换成近 3 分钟各 1 分钟窗口核数（`use.pks`）的最大值，不超过开跑时给的核数、不低于 1 核，再与此刻实测取大（突发升核当轮立即跟进，回落后经 3 分钟窗口平滑释放；`use.pks` 仍留近 10 分钟供 `cpu_fit` 判给少/给多防误报）。
  估计取的是同类的 1 分钟峰值，多半出在开头的加载阶段；不回收的话之后整段按它占着（11-09 27 上两条估 2 核、只用 1 核的任务让约 2 核空着记账，要 2 核的等了半小时）。
  显存让出（#582，`Worker.vram_release`，每轮采样之后判一次）：命令里用卡的那一段跑完（训练进程退出），之后还在做 CPU 的事（汇总、评测、写结果）时，显存改按实测记（多半是 0），这张卡空出来给下一行。要同时满足：
  这次运行用过卡、所有用卡的进程都退出满 3 分钟（`VRAM_REL_S`；`use.v_off` 记离卡时刻，nvidia-smi 没查成的那轮不算离卡，那一轮已让出的也先收回、按估计记，查成了再让）；同类（同 tag 同名 › 同 tag › 同名，与资源估计同一套分档，取第一档有记录的）最近 5 条带 `v_back` 的用量行里没有一条回过卡、其中完整跑完的（rc 0、没重排）至少 2 条（`vram_tail_ok`；停下重排、人工终止、中途失败的没回卡可能只是后面的 GPU 段没跑到，不算证据，回过卡的照样否决；各主机的记录一起看，独立主机经看板转送；12-03 前的行没有这个字段，不算）；
  卡上没有对不上 PID 的显存（未归因扣减满 512 MiB 时不让，怕把还在卡上的当成离卡）；不是独占、占位任务；不在借来的主机上、不是 Windows 或 MPS（量不到单进程显存）。让出的状态行带 `vrel`（GPU 段结束的时刻），主机页任务详情的“记账”写“显存已让出”。
  让出后又回到卡上（离卡满 3 分钟后又有显存，`use.v_back` 加一，用量行带上）：当轮回到 max(估计值, 实测)；同类在这个 worker 里不再让出（用量行要等那一行跑完才写）；同卡在跑的任务（含它自己）记 `use.vback`，之后 CUDA OOM 的按被挤掉重排、不抬同类估计（见[用量](#用量)），并记一条事件。回卡与同卡任务 OOM 退出可能落在两轮采样之间（收尾在采样之前）：同卡有让出了显存的任务、退出的那条又是 CUDA OOM 时，晚一轮收尾（`vram_defer`），等这一轮认出回卡再判。
  内存是硬资源（超了 OOM），不回收；CPU 超用只是被限流变慢。推演里开跑的仍整段按估计记（偏保守），运行中的按快照里回收后的记账带进推演。labmon 之外的进程按实测记，旧 `gpu_queue.sh` 的任务不记账、按实测算在 labmon 之外（内存、CPU 都是）。占位任务不记 CPU。
- **放行**：选一张卡，空闲显存减去各任务还没占上的记账后够“估计值 + 1 GiB”；容器内存上限减去 labmon 之外收不回的内存（`anon` − 我们任务的实测；读数据留下的页缓存内核会先回收，不算别人的）与全部记账后，够“估计值 + 余量”（8 GiB 与上限 5% 取大）。
  收不回的内存 `anon` = cgroup 用量 − 文件页（`mem_unevictable`）：v1 是 `memory.usage_in_bytes − total_active_file − total_inactive_file`，v2 是 `memory.current − active_file − inactive_file`，
  含匿名页、shmem（`/dev/shm`、tmpfs、SysV 共享内存，没有 swap 时收不回）与记到 cgroup 的内核内存。不用 rss + shmem：3.10 内核的 v1（29）没有 `total_shmem`，只剩 rss 会把 `/dev/shm` 当成能回收的页缓存。没有 cgroup 上限时按 `/proc/meminfo` 的 `AnonPages + Shmem`；
  CPU 记账上限（`cpu_cap`：真实 Linux cgroup CFS 配额 `cpu_quota_src == "cfs"` 在向下取整基础上另扣安全留白 `max(1, round(quota × 0.08))`、低配保底 1 核，如 17 核按 16 核记账，吸收 100ms 周期抖动与系统开销，#301；macOS 默认保留 2 核给桌面、无 CFS 配置软配额保持向下取整）减去 labmon 之外的（连着两轮超过 1 核才算，一轮尖峰与零碎的 shell 不算；借来的主机上取 max(对方实测, 预留)）与全部记账后，够这个任务的核数，不够写“CPU 不够”（卡在资源上，同内存）；同 tag 在跑的没到限额。
  读不到配额（没设 CPU 上限）时不记 CPU。不用卡的任务（`gpus=0`）同样要过 CPU 与内存；在带 GPU 的主机上，worker 统一经 `gpu_cpu_reserve` 为 GPU 任务预留静态保底核（`min(max(2, 卡数 × 2), cpu_cap // 4)`，无 GPU 主机为 0），并在同一轮 `admit` 中经 `gpu_dyn_reserve` 为此刻卡/显存/内存及前置条件均满足的待跑非占位 GPU 请求计算动态核预留（真放行与 `simulate` 推演共用）：纯 CPU 任务的可用核数扣掉 `max(static_rsv - gpu_used, min(dyn, cpu_room - gpu_used))`（`cpu_free_for`：无待跑 GPU 或 GPU 放不下且在跑 GPU 已用满静态保底时不重复扣，不浪费余核；有待跑 GPU 时防止交接间隙被纯 CPU 长任务抢核，且因让核给待跑 GPU 被挡的纯 CPU 请求不成屏障，避免与待跑 GPU 互相死锁，#274）；纯 CPU 提示值超过纯 CPU 上限（`cpu_cap - reserve`）但未超容器配额 `cpu_cap` 时，与 `cpu_give` 同样自动封顶到纯 CPU 上限并导出封顶后的 `LABMON_CPUS`（不会因写 `cpus=16` 永远报 `nofit_cpu` 卡死；超过 `cpu_cap` 仍报 `nofit_cpu`），启动时自动降 `nice +10`。未绑 `cpuset` 的 Linux CFS 容器下，声明 `cpus>=1` 的纯 CPU 清单任务还会按核数错峰绑核（`sched_setaffinity`），若已触发 `cpu_shrink` 收小排队记账，绑核核数封顶到 `min(原绑核上限, ceil(收小后记账核数) + 1)`（不超过纯 CPU 上限），避免按低核放行后中途冲高顶爆容器（#301；GPU 任务照旧不绑核）。
  若纯 CPU 任务实测超核挤占保底区把 `cpu_free` 挤满且 GPU 空闲，允许非占位、非整机独占的低核 GPU 任务在有限弹性范围内（`gpu_cpu_flex`：在跑与新放行 GPU 任务总核数不超过保底核 `reserve` 且不超过 `cpu_room`，且只放进真正空闲的 GPU 卡）放行，防止昂贵 GPU 空转同时杜绝无限超卖，事件与队列日志写明弹性放行原因（#225；真放行、推演、`fit` 共用同一份纯函数）。
  按历史估的核数超过 labmon 全停时能给该任务的核数（`cpu_room_for`），按那整份封顶（`cpu_need`，同 `card_need`），原因里写“估计 N 核，封顶为 M 核”。
  记账可能超过可放的（实测比估计多、labmon 之外的变多、封顶放进来的任务开跑后按上限记，比全停时能给的多），这时不满足弹性放行条件的要核任务写“CPU 不够”，`cpus=0` 的照放。
  “CPU 不够”的括号里写核被谁记着：在跑几个、共记几核，其中几个还没回收（开跑不满 3 分钟、记的是估计）又记账比此刻实测多 0.5 核以上（与它们的实测；已回收的记的是近 3 分钟窗口核数的峰值，此刻低于它不算），labmon 之外（借来的主机上连同给对方的预留）占多少，纯 CPU 任务被保底核挡住时另写“为 GPU 预留 X 核”。
  把这几个多记的加回去就够的，代码是 `cpu_est`（句尾写“实际空着的够，是在跑的记账比实测多”），否则是 `cpu`（核真被我们自己的任务用着）。
- **内存闸门**：收不回的内存（`anon`，不算页缓存）超过上限 90% 时停止放行并记事件，不杀任务。
- **外部占卡（未归因显存差额 `unacct_vram`，#114）**：WSL2 宿主机跑游戏/桌面/本地大模型或容器 PID/MIG 隔离时，`nvidia-smi --query-compute-apps` 看不到外部进程，但卡总已用显存会升高。worker 每轮逐卡用 `used − sum(可见 compute-apps 显存)` 计算未归因显存差额（存在可见进程且驱动报 `[N/A]` 即 `mb <= 0` 时不求差，避免误判己方进程；`< 512 MiB` 按驱动/合成器底噪过滤，不扣减）：
  - **触发与滞回**：差额 `>= 1.5 GiB`（`1536 MiB`），或该卡无可见 GPU 进程且无我方在跑任务时利用率 `>= 15%`，视为外部活跃占卡；解除需差额 `< 1.0 GiB`（`1024 MiB`）且（有可见/我方进程或利用率 `< 5%`），防止边缘抖动，重启接管（`load_prev`）继承滞回态；
  - **默认策略（整卡暂停放新任务）**：外部活跃占卡时，默认对该卡暂停放行新 GPU 任务（等待原因写「外部（如宿主机）占卡暂停放行」，代码 `ext_gpu`）：**不成屏障、不挡纯 CPU 任务、不杀已跑非独占任务、保活自动让路、不进告警也不唤醒 `labmon wait`**；宿主机释放后下一轮自动恢复。多卡机上仅暂停被外占的那张卡，其余空闲卡照常放行；独占任务（`exclusive=gpu|host`）准入不留卡，运行中所在卡连着两轮出现外部活跃占卡按 `void_check` 作废重排；
  - **可选共享模式**：在 `hosts.toml` 对应主机（或外部主机抽屉 / `labmon host edit --allow-shared-gpu`）设 `allow_shared_gpu = true`（随 `sched.json` 免重启即时生效）后，不整卡暂停，改为把未归因显存差额（`>= 512 MiB`）扣进卡可用显存，按剩余显存共享调度；真放行 `place`、推演 `simulate`/`forecast`、`fit` 全链路统一遵循同一口径。
- **放不下**：labmon 的任务全停也放不下的请求（`ram=` 写的加余量超过容器内存，GPU 卡数或满足显存要求的卡数不足，或 `cpus=` 写的核数超过配额）等待原因写“放不下”；GPU 会区分主机卡数、清单选卡限制和单卡显存。每轮照样再试，但不算卡在资源上、不成屏障，免得整台主机所有项目都停住。
  `cpus=` 没超配额、只是 labmon 之外与给对方的预留此刻占着、全停也不够的，写“CPU 不够：…labmon 之外与给对方的预留此刻占 x 核…先等它们退下”（代码 `cpu_other`），同样不成屏障：留着它们也不会走。
- **CPU 被挡的告警**：`place` 给出原因代码（快照的 `code`），worker 记每个请求从何时起一直因 CPU 被挡、而且该告警（`CPU_ALERT_CODES`：记账比实测多挡住的 `cpu_est`、labmon 之外占着、要的比配额还多），满 10 分钟（`CPU_ALERT_S`）才在等待项写 `cpu_wait`（秒）；
  核真被我们自己的任务用着（`cpu`）是正常排队，不计时、不告警（#65 维护者定，同显存被挡）。
  换了原因、放行了就重新计时（要告警的几种之间换不算），worker 重启后也重新计时。等待事件把 CPU 的几种原因（`CPU_CODES`，含 `cpu`）算一类：可放核数随 labmon 之外的占用抖动、原因来回换时只记一条。看板只认这个字段告警（见 [workbench.md](workbench.md#告警)）。
- **排序**（`admit`，真放行与推演共用）：先看临时指令（被挡住的不参与排队、没有排位）。其余每一步从还没放的请求里挑一个（`fair_key`）：若本机为个人共享独立主机且 `sched.json` 下发了非空 `owner_projects`（机主本人项目集合），机主本人项目享有**非抢占优先**（`0 if proj in owner_projects else 1`，置于按人公平份额之前，仅在有空资源放行排队任务时生效，绝不强停他人已在跑任务，且真放行与 `simulate` 推演完全一致，#481）；再比人，同一人（项目主人）的几个项目的**竞争期** GPU 用量（`cuse`）合起来 ÷ 人员权重（算力池配了 `[pools.<id>].member_weights` 时取对应权重，否则为 1），小的先；同一人的项目之间 focus 的先（优先只在同一人的项目之间排前，不越过别人：维护者 2026-11-17 定，#23），再比项目**全量**用量（`use`）÷ 项目权重，小的先；项目内先来先跑。放行一个（或成组的成员留下资源）就经 `charge_hours` 给它的项目先记上预计的卡·时（未知时长按保守 `DEFAULT_CHARGE_MIN = 30` 分钟预记，防止无估时同轮扫空空卡；`use` 始终累加，`cuse` 仅当前处于竞争态时累加，#797），同一轮里这个人、这个项目后面的请求随之往后排。不抢占在跑的；独占任务不另排前面。
- **屏障与回填**：资源够的小请求可以越过在等的大请求；按上面的顺序第一个卡在资源上、等了 `wait_cap_min`（缺省 30 分钟）以上的请求成为屏障，排在它后面的只有预计在它放行前跑完的才放（回填，`fits_before`：现在 + 预计时长 × 1.2 不晚于屏障预计放行的时刻；这个时刻由推演只排它一个算出，`shadow`），其余写“让位”。独占任务留着的卡（主机）上同样可以回填。时长不知道的不回填；占位任务不受屏障限制。
  屏障只拦排在它后面的：公平份额更优先的项目一直有请求、每次先用掉腾出的资源时，大请求永远凑不够。所以等满 4 小时（`STARVE_S`，不少于 `wait_cap_min`）的请求（占位任务除外）排到所有没等这么久的前面（它们之间仍按上面的顺序），放得下就先放，还卡在资源上就成屏障，前后的请求都只许回填；让位原因写“等了 240 分钟以上的排到最前、谁都不再越过它”（#586）。
  等了多久只算没被临时指令挡住的时间：挡住期间不算，解除后从那时重新起算（不然 pause 半小时一 resume，队首立刻满 30 分钟成屏障）；单元从申请时刻起算。worker 重启接管（上一个的状态没过期）时，清单行开始等的时刻沿用上一个 worker 记的，不因部署重启从头计时（#586）。看不到 GPU（nvidia-smi 没输出）不算卡在资源上、不成屏障。
- **公平份额**（两层解耦与竞争期动态切片，#797）：
  - **项目层（`use`）**：各项目在同一口径主机上的**全量** GPU 卡·时，跑过的按半衰期（缺省 24 小时）衰减；在跑的与刚放行的，已跑部分照样衰减，预计还要跑的整段（未知时长按 `DEFAULT_CHARGE_MIN = 30` 分钟保守预记）一并算上，用于同一人名下多项目按 `[sched.weight]` 分配。
  - **人层（`cuse`）与竞争态判定（`contended_from` / `is_contended`）**：仅当口径内所有主机合计存在 **≥ 2 个不同人员键**（`owner`，未归属项目合为同一默认键）在跑非占位 GPU 任务或排队要非占位 GPU 卡（纯 CPU、占位、被暂停或依赖未满足的不算）时判定处于竞争态。1 人独用不记人层债；处于竞争态时，worker 放行即初始化竞争记账并每轮推进在跑非占位 GPU 任务的 `use["c_spans"] = [[s, e], ...]`（连续段经 `pure.merge_spans` 合并、重启接管保留，闲时开跑的长任务在他人上线瞬间切入），任务结束随 `usage.jsonl` 显式落盘 `c_spans`（无竞争显式写 `[]`；缺键旧行按 `[t0, t1]` 自然衰减过渡）。人层仅按 `c_spans` 积分，在跑未来段 `[now, end]`（无估时 `now + 30m`）仅在当前处于竞争态时才预记进 `cuse`。真放行、推演 `simulate()`、`fit` 与看板调度卡共用同一口径。
  - **口径与跨主机同步**：共有算力池的成员只算池成员主机的（`sched.json` 的 `pool_hosts`，看板按 `[pools.<id>].hosts` 写，含本机；#683）：借来的卡（含从池共享清单领行的）、同盘未入池的自用机、组员自己的服务器（`member_host`）上跑完的与在跑的都不算。名单按当前的算，主机入池后它 30 天内的历史随即计入，移出后随即不计。池外主机（含借来的、`member_host`）照旧算所有主机；独立主机只算本机。状态 `share` 带 `pool` 的是池口径（另带 `cuse`、`contended`、`wait` 及 5 元组 `run`），看板取单池份额用 `pure.pick_share`，多池调度卡聚合用 `pure.merge_pool_shares`（同步聚合 `use`、`cuse` 与 `contended`，#800）。真放行与推演用同一份（`share_parts` / `share_base`）。
  - 卡数按占的份额（`card_share`）：独占整机算这台的全部卡，独占卡算卡数，否则 卡数 × min(1, 估计显存 ÷ 卡的显存)。跑过的读各主机的 `usage.jsonl`（只算记了 `project` 的行，双 `DecayAcc` 增量维护全量 `hacc` 与竞争期 `hcacc`），别的主机在跑与排队读它们 `status.json` 的 `share.run` 与 `share.wait`（按状态里写的 `t`，3 分钟内写的才算；共有算力池内每 **15 秒** `PEER_EVERY_POOL` 重读、池外每 60 秒 `PEER_EVERY`，并复用 `fsig` 与 `queue.regs` 缓存跳过未变文件；不看文件修改时间判断过期，共享盘服务器的时钟比各容器慢 3 分多钟）。
- **按人**（#23、#455）：项目算在谁名下由看板定（`fleet.project_people`：项目主人的账号对应的组内人员；认不出人员的账号按账号自己算一人；没有主人的项目归管理员），随 `sched.json` 的 `owner` 发来（项目 → 人员名的短哈希，共享盘上不写名字）。项目权重只在同一人的项目之间起作用；人与人之间默认一人一份，所属算力池配了 `[pools.<id>].member_weights` 时，看板把该池的非 1 人员权重按同一人员键哈希（`fleet.pool_person_weights`）写入该池内各主机的 `sched.json` 的 `person_weight`（直接借用机外援该池共享清单时也同步下发外援池的 `person_weight`，多池按池容量加权，但不下发 `pool`/`pool_hosts`，保留借用机用量不计入池内份额的设计，#800；其余池外主机或全均分池不下发，未写的人员缺省按 1 计）。`owner` 里没有的项目（看板上没有的、旧看板没写）合起来算一份，所以全都没写时顺序与按项目比一样。
- **调度设置**：主机清单的 `[sched]`（`half_life_h`、`wait_cap_min`、`[sched.weight]` 各项目权重，缺省 24、30、1；示例见 [examples/hosts.toml](../examples/hosts.toml)），看板写成各主机的 `sched.json`（另加上面的 `owner` 与池级 `person_weight`），worker 每轮读；缺省值只在 worker。项目权重与优先可在总览调度卡上改，算力池成员权重由内网管理员在算力池编辑抽屉中可视化配置（详见 [fleet.md](fleet.md#算力池)）。
- **排位**：状态里等待中的任务带 `pos`（第几、命中机主非抢占优先时带 `owner_prio: true`（#481）、轮到它时这人的**竞争期**加权用量 `puse = 人员竞争期用量 ÷ 人员权重`、人员权重非 1 时另带 `pw`、优先没有、轮到它时项目的全量用量 ÷ 权重、是不是屏障（屏障另带 `until`：推演只排它一个算出的预计放行时刻，推不出为 null；后面没有要它推的请求时 worker 照样推一次写上，fit 判新来的能不能回填照它，#592）、等满防饿死门槛排到最前时带 `starve`（门槛分钟数，#586）、被哪个屏障挡着、以及共享清单单点预约交由他机承接时的 `hold_host`（#798））与推演的预计开始 `start`；放行时记下等了多久（`wait`，分钟，运行中的状态与 `usage.jsonl` 都有），调度卡算平均等待。

## 预计时长

任务要跑多久由 worker 算（`duration`，分钟）：看板的预计时间（排队任务的推演、运行中任务没有进度时的退路）与截止前的准入、回填共用这一处；回填再乘 1.2（`DUR_MARGIN`），截止前的准入另有一个已含余量的时长（见下面[截止前按多久算](#截止前按多久算)）。依次看：

1. 同类任务（同项目、去掉种子编号的名字，如 `p1_sst2_bert_clean_s44` → `p1_sst2_bert_clean`）跑成功过的：这一个和记录都有估时就按同类 实际/估时 的中位数折算，否则取同类实际用时的中位数。
   记录里有估时与现在相同的，只用这些算比值：估时改过之后，按新估时跑完一次就以它为准。都不同、比值又不在 [1/3, 3]（`RATIO_OK`）里的，说明当时的估时写错了，
   取同类实际用时的中位数，来源写“同类近 3 次实际用时（当时估时与实际差 ×11.3，不按比值折算）”（#134：`est_min=3` 实际 28–53 分钟，改成 35 后以前按 ×11.33 估成 397 分钟，约定归还前一直不放）。
   估时改了 3 倍以上是因为任务真的变大时，这样会估小，跑完一次新的就纠正；
2. 同类还没有跑完的、有在跑的：在跑的同类按日志进度估的总时长（看板写来的 `eta.json` 里的预计结束 − 开始 − 累计挂起，开跑后写的、且在 `eta.json` 的 `prog` 列表中真正按进度外推的才算，无进度或进度刚开始按估时兜底的不算，#149；在跑的那一个自己不算）的中位数，来源写“同类在跑的 N 个按进度估”（#67：sm_vit 第一条跑着时已能估出约 300 分钟，同类排队的以前仍按清单的 90 分钟推演）；
3. 这一个写了 `est_min` 的，别的型号 GPU 上同类的 实际/估时（#139：借来的主机常是别的型号，同型号一条记录也没有，以前按清单估时，4 小时的约定前照放实际要 200 分钟的任务）。
   速度不同，只借比值、不用实际用时；口径同第 1 条（估时相同的优先，改过估时、旧比值又不可信的不用）。来源写“别的型号 A100 上同类近 5 次 实际/估时 ×3.33”；
4. 这一个写了 `est_min` 的，借别的名字的 实际/估时 折算（#113），依次看：同 `tag=` › 同名字前缀（第一个 `_` 或 `-` 及之前，如 `exp_`，与看板自动归组同一条）› 同一条清单 › 本项目；同型号的都没有，再按同样四档看别的型号的（来源前面写“别的型号 X 上”）。
   每一档取这一档最近 40 个跑成功、有估时的记录，按同卡并行数挑 20 个；实际/估时 在 [1/3, 3] 里的照借，偏得更多的只在离这一档的中位数不超过 3 倍、且这样偏的至少来自 2 个同类时才借（`borrowable`，#139）：
   项目一贯少估 3 倍以上时各类任务都这么偏，照借（以前一律不借，一贯 ×4 的项目新任务反而按清单估时）；#134 那种一次写错只在一个同类上（它跑了几次都偏 ×11），不借给别的名字。
   能借的至少 2 个才用这一档；比值取各条 实际/估时 的中位数（不按时长加权，几条要跑几小时的训练不主导）。
   来源写“同 tag proj-b 近 3 个 实际/估时 ×0.50”“同前缀 exp_ 近 5 个…”“同一清单近 4 个…”“本项目近 20 个…”。没写 `est_min` 的不借，照旧时长不明；
5. 清单的 `est_min`。

### 截止前按多久算

续租截止、约定归还前的准入（真放行的 `override_hit` 与推演里的截止同一个数）按 `duration` 给的 `cut`（已含余量，`with_cut`，#139）：

- 同类历史给的（第 1 条）：max(中间值 × 1.2, 同类挑出的那几次里最长的)；同类波动大时（5 次 50、55、60、80、90 分钟）按 90 算，以前按 72 算、5 次里 2 次超过；
- 在跑同类按进度估的：max(中位数 × 1.2, 其中最长的)；同型号借来的比值：× 1.2；
- 别的型号的记录、清单估时：× 1.5（`CUT_EST_MARGIN`，更没把握）。

回填（屏障、独占留卡、成组留资源）仍按预计时长 × 1.2。成组的成员取组里最长的 `cut`（别的主机上的成员读它 `gang.json` 的 `cut`）。
跑不完的等待原因写明怎么算的、估时从哪来：“约定归还 11-20 18:00 前跑不完（估 53 分钟 = 同类近 3 次里最长的（中间值 34）；同类近 3 次实际用时…）”“（估 72 分钟 = 60 × 余量 1.2；…）”（成组的写“成组 X 里最长的成员”），`labmon worker status`、`labmon status` 与看板等待表都是这一句；看到依据不对就改清单的 `est_min`（#134）。

只认跑完的（停下重排的只跑了一段）记录；同型号 GPU 的优先（没记型号的旧记录算同型号），别的型号的只借比值（第 3、4 条）。
同类与借来的比值的记录都按同卡并行数挑（`near`，#67）：用量行记着运行期间同卡平均几条 labmon 任务（`conc`，含自己，按时间加权，占位任务不算），
取与这个任务预计会遇到的并行数 k 最接近的那一档的最新几条：按比例比，`|conc − k| / k` 不超过最接近的那条再多 0.25（`NEAR_TOL`），单跑（1）与两条挤一张卡（2）分开（#138：以前按差“最接近的 + 1”，k=1、2、4 都取到挤着跑的 120 分钟）；同类那一支有一条对得上就用它，借比值的各档这一档不到 2 条时放宽到第 2 近的那条再多 0.25。不知道并行数的旧行（11-09 前、和别的任务同卡的）只在都不知道时才用。
k：写进状态的 `dur`（排队的行）与截止前的准入取此刻最空的那张卡上在跑的条数 + 1（准入在选卡前判截止）；状态里运行中那一行按它自己的 k（同 `run_end`，看板据它算剩余、写回 `eta.json`，#138）；推演按开跑时那几张卡上的条数 + 1 取（`Worker.dur_k`）；在跑的任务（看板还没写来预计结束时的 `run_end`、读写拥塞嫌疑）按它自己的：量到的 `conc`，还没量到时按此刻它那几张卡上的条数（`Worker.k_of`，#86）。`labmon worker fit` 的“同卡 N 条时约要多久”同样只认这台型号的记录、带上在跑同类按进度估的。
并行对时长的影响因类而异：27 上的小任务并行 4 条与 6 条每条都是约 20 分钟，29 上的 sm12 并行 8 条要 77 分钟、27 上并行 6 条 45 分钟；单跑的记录估不了挤着跑的。
占位任务就按 `est_min`，它的时长也不进借来的比值；写了依赖的占位任务开始即放行（见[依赖](#依赖)）。
worker 把各清单每个任务的预计时长写进 `status.json`（队列的 `dur`），探针带回看板；不归 worker 管的队列直接用 `est_min`。单元拿不到退出码，续租截止、约定归还前按单元自己的历史用时判断，没有历史时按 `--est-min`。
没有估时也没有同类记录的任务时长不明：排上后不知道何时结束，推演里它那条队列后面的、以及要等它腾资源的都不给预计开始。

## 推演

状态里的 `plan` 是推演（`simulate`、`forecast`）的结果：从现在起按 `admit` 与 `place` 同一套规则一轮轮放行，在跑的到预计结束时腾出资源、队列接着取下一个，排到 7 天。
只模拟显存（各卡按估计值记账，上限扣掉 labmon 之外的占用与给对方留的量；借来的主机上有对方另起、`ka.sh` 停不了的保活的卡不放，同真放行：它不会自己走，#45）、内存、CPU（labmon 之外的按此刻当常量）、独占（留卡与回填）、tag 上限、截止前的准入与公平份额；缺本地文件、内存闸门、对方超出预留这类等不来的原因不模拟，共享盘慢时的让路与读写拥塞嫌疑是此刻的信号，也不模拟。被持久的临时指令挡住的队列（暂停、drain、截止前跑不完、借来的主机只给别的项目用）不推演；借来的主机上对方此刻超出预留的照常推演（真放行照旧挡住，此刻才有的原因推演不模拟；`override_hit` 的 `lasting`，#25）。

- 运行中任务的预计结束取看板写来的（`eta.json` 的 `jobs`，任务开始之后写的才用；占位任务不用，它没有进度），没有就按 `开始 + 累计挂起 + 预计时长`（`run_end`）；超过预计的，剩余按已跑时长（扣除挂起）的 20% 估、至少 10 分钟，不当“马上结束”（#149）。
- 写了依赖的任务排在依赖都满足的时刻；写了依赖的占位任务结束取 `dep_end`（依赖都满足的时刻），推演、运行中的预计结束与看板都用这一个值（见[依赖](#依赖)）。
- 结果：`{"t", "lanes": [{root, queue, project, kind, jobs: [{name, t0, t1, gpus, run?, after?, deps?, wait?}], stuck, stuck_dep}]}`。`after` 是要等谁腾出资源才轮到（`[[项目, 任务]]`），
  `deps` 是它写的依赖（`[[项目, 任务]]`，`afterany=` 的第三项为 `"any"`；看板画依赖连线），`wait` 是其中此刻还没满足的（同格式，依据 `dep_idx`：`after=` 等的跑成功、`afterany=` 等的跑完算满足，`Worker.dep_met`；都满足了不带；看板与 `worker ls` 写“等 X、Y 跑完”只用它，#587）；排不上的写 `stuck`（放不下、截止前跑不完、等的任务跑不成或不知道何时跑完、前面的占位任务不知道何时放行、前面的某任务不知道要跑多久、等某任务腾资源而它不知道要跑多久、推演 7 天还没轮到）；
  其中停在依赖上的（等的任务跑不成或不知道何时跑完、前面的占位任务不知道何时放行）另在 `stuck_dep` 写停在哪一行，别的原因与排得上的为 null（看板的依赖链唤醒 `dep_blocked:` 据此认上游停在依赖上，#183）。
- 等待中的、运行中的任务、临时指令、eta 或跨主机被等任务的预计结束变了就重推，否则 2 分钟一次。
- **一轮的开销**（#598）：共享模式下每台都看得到全池的共享清单（百余行），以前每个请求的资源估计、每个任务每种同卡并行数的时长、在跑任务的核数历史都把全池用量历史（几万行）逐行扫一遍，
  屏障又在推演的每一步重推，生产上一轮要近 5 分钟，看板 3 分钟不见新状态就当 worker 不在、反复拉起替换（看板那一侧已改成进程在就显示「worker 慢」、不替换，#599）。现在：
  - 用量历史按同类建一次索引（`HistIndex`，`hist_index`；水印变了才重建），`estimate`、`duration`、`cpu_hist_rows` 只取同类那几行；
  - 各任务的时长缓存（`Worker.dur_k`）的键带上 `duration` 的全部输入（含在跑同类按进度估的总长），每条记下用到的同类组，那几组有新行才重算；
  - 用量历史增量维护（#612，同 `tail -F`）：各主机的 `usage.jsonl` 只追加，按（inode, 已读偏移）只读新增的行（`pure.scan_jsonl`），按结束时刻归并进已排好的历史（`HistRows`）与索引各组；
    换了 inode、变短或已读部分被原地改写过（整理重写）、新出现一台主机的文件、看板转送的 `hist_shared.json` 变了才整份重读重排。
    份额里跑完的那部分按半衰期增量累加（`DecayAcc`，与逐行算的相同），依赖完成表（`hist_last`）也只并新行；
    清单的预计时长与资源估计（`queue_durs`）及推演只看本机排队行与在跑任务用到的那几组有没有新行，别的项目、别的同类跑完一行不重算、不重推。
    7 台主机、3 万行历史时，追加一行后的一轮从 0.24–0.35 秒降到 0.006–0.04 秒；
  - 推演里屏障的预计最早放行时刻（预约）推出来以后，之后排上的都在那之前结束（回填）、时钟也没过那一刻时沿用，不再每一步重推（同 Slurm 回填调度的资源预约），结果与每步重推相同；
  - `admit` 里各请求的排序键只在用量变了（放行、成组留下）时重算；
  - 兜底：一轮推演用了 30 秒（`FORECAST_BUDGET_S`）以上时，主推演做完一遍就停，不再做依赖收敛的后几遍与调 par 提示（共享清单的积压只是一遍事件堆，照做），worker.log 记一行，状态的 `plan` 带 `over`（用了几秒）看得出这份没算完，先把状态写出去。正常规模（4 台 × 20 条共享清单 × 百余行、有屏障与依赖）一轮推演在 1 秒上下，碰不到它。

## 保活

有 GPU 任务在跑、或有会放行的 GPU 请求时停保活，并在 `$AGRI_ROOT/queues/labmon-<主机>/pid` 登记；被临时指令挡住的请求（暂停的项目、drain、续租截止、只给别人用）、依赖没满足的和等不来的请求（放不下、缺本地文件又补不了、tag 到上限）不算，卡空着时保活照开。
`ka.sh` 是随 worker 发来的那份（`worker_home/ka.sh`，认法、退出码与日志见 [fleet.md「ka.sh」](fleet.md#kash)），配置读 `ka_bin` 里的 `ka.env`，两样缺一样 worker 就不管这台的保活。
都没有时删除登记，每约 30 秒看一次：连续两次本机没有别的队列登记存活、GPU 上也没有任何进程，才 `ka.sh start`；
保活在跑时 GPU 上有了别的进程（借来的主机上多半是对方回来用）就 `ka.sh stop` 让路，同保活守护。
平台的保活按整台算（见 [fleet.md「保活守护」](fleet.md#保活守护)），多卡主机也只开停这一个。

要卡的这段里保活停过又被拉起来，worker 下一轮照样停掉；不是旧 `gpu_queue.sh` 退出时拉的（看门狗、别人的脚本），再记一条“保活被拉起”事件：
写明 ka.sh 记的调用者和找到的看门狗。调用者取 `$AGRI_ROOT/keepalive/events.log` 里这台的那条 `RESTORED`：这份日志在共享盘上，各容器的 ka.sh 都写、行里不带主机，
所以只认进程组是此刻在跑的保活的（`ka.sh running` 打印的）、时刻（带时区）在停保活之后、又在保活进程启动后 30 秒内的（ka.sh 起来后最多等 20 秒才记；不同容器的 PID 常撞号）；
没有对得上的写“不是经 ka.sh 拉起的”（#123）。
状态的 `kafight`（近 1 小时被拉起几次、最近一次、是谁）让工作台这台主机出告警，1 小时没再被拉起就消失。

**自己开的保活**（#102）：空闲时经 `ka.sh start` 拉起、`ka.sh running` 只列出一个进程组、事件日志里它的 `RESTORED` 是这台 worker 记的（同 `ka_caller` 的认法），
就记下它的进程组与组长出生时钟（状态的 `keepalive.mine`，重启接管找回）；它没了（被停、被人 `pkill`、换了容器）就清掉，不记事件。借来的主机归还时据此把它登记成看板的保活（[fleet.md「借用」](fleet.md#借用)）。

**停不下来**（#102）：要卡时 `ka.sh stop` 没停成（退出码非 0，原因取它标准错误的末行），或 `ka.sh running` 说没在跑、GPU 上却有它管的保活（`ka_owned`），都算一次没停成。
连着没停成满 2 分钟（`KA_STUCK_S`）且至少两次，算 worker 停不了它：记一条“保活停不下”事件（`ka_stuck`：哪个保活、占多少、原因，借来的主机写“请对方停掉它或查 ka.sh”），
状态的 `keepalive.stuck` 让 `labmon worker status` 不再写“有任务要卡时 worker 自动停”，改写“worker 要卡时停它没停成（原因，几点起几次）”，工作台这台主机出给用户的告警。
这时照放这张卡：真放行本来就按 nvidia-smi 的实测空闲放（保活占的已扣），推演把它的显存算进卡上 labmon 之外的占用，`fit` 不再把它加回空闲，三者都当它一直占着。
worker 照旧每轮再停，停下了（或保活自己没了）当轮清掉、只写 worker.log；任务之间的空档不清，同一段只记一次事件，worker 重启接管时从上一份状态找回。
借来的主机上对方另起、`ka.sh` 认不出的保活（下文「借来的主机上」）是另一回事：那张卡不放。
worker 重启（部署的 `--replace`、`labmon worker start`、续租后拉起）不清零：新 worker 从上一份状态找回各次的时刻（`kafight.hits`），告警照样撑满 1 小时；
上一份状态 3 分钟内（`STATUS_STALE_S`）写的、当时停着保活（`ka_stop`），接管后第一轮见到保活在跑也记“保活被拉起”（重启那段里被拉起的），停得更久的不沿用（#124）。
同卡上保活那段记在任务用量行的 `with_gpu` 里，在跑的独占任务另在队列日志里记一笔。保活一般当轮就停，运行中的独占任务只计到一轮、不作废；停不下来的（自用主机上看门狗每轮拉回）连着两轮照样作废，借来的主机上推迟暂停看门狗的例外见下文「暂停前先看锁」。

**看门狗**（`watchdogs`）只看 shell 与 python 跑的脚本（交互 shell、二进制程序不算），跳过 labmon 自己的（worker、任务、`ka.sh`、`fleet_guard.sh` 与它在后台盯着的那个、旧 `gpu_queue.sh`）和用着 GPU 的。
“提到保活程序”指脚本里有 `train_keep_alive.py`、`keepalive_guard.sh`、`ka.sh` 这类文件名，连同它直接调到的脚本一起看（循环脚本常去调另一个拉起保活的脚本）；脚本文件已删掉的，从 bash 还开着的 fd 255 读。

- 确定的：保活的父进程（前台起保活、等着它的脚本）；保活的上级进程或同一会话里提到保活程序的；提到保活程序又在循环里的。
- 可能的：只提到保活程序、没见循环的；保活更上级的进程；循环盯着 GPU 的；提到保活程序的 1 号进程；cron 在跑时定时任务里提到保活程序的；
  够得上确定、但下面在跑程序的（python 或用着 GPU 的：对方的实验队列跑完一批再拉保活，暂停它会耽误对方后面的实验）。
- 1 号进程不算保活的上级：`ka.sh` 拉起的保活脱离后父进程就成了它（平台容器的 1 号是 `sh -c "… && sleep infinity"`）。

借来的主机上，一借来（第一轮）就找一遍，之后每 10 分钟、保活被拉起时也找。找到的一律当出借方的进程，不按路径猜归属：
调了 `/root/data1/alice/…` 下的保活工具、注释里写着 alice 都不说明是自己的（保活工具是 alice 部署给全组用的）。
平时只列出来（`hosts/<主机>/frozen.json` 的 `seen`），不预先暂停：组里的 `ka-watchdog.sh` 认 labmon 的登记，不会来拉。
要卡时保活真被拉起来了，才 SIGSTOP 暂停当时找到的确定的，记进 `frozen.json` 的 `frozen`；它被恢复后又拉起来，再停一次。代价是第一次被拉起时保活多跑一轮。
新找到的各记一次“看门狗”事件，组内服务器抽屉的借用一节也列着，`labmon worker status` 同样打印。

**命令行里的保活**（#61）：`labmon worker status <主机>` 与 `labmon status` 的主机行下各写一句这台的保活：在跑的写几点起、nvidia-smi 里的 PID（宿主机的；容器内 PID 不同时括号里另写）、在哪几张卡、占多少显存，以及有任务要卡时 worker 会自动停（停不下来的改写没停成的原因与次数，见上文「停不下来」）；停着的写 worker 何时为要卡的任务停的；没在跑的写不拉起的原因或等卡连着空两轮后拉起；借来的主机上 ka.sh 停不了的保活另起一句（那几张卡不放）；近 1 小时被拉起过的写次数与是谁。归属照 `sample` 认的（`gpu_owners`、`ka_owned`），命令行不另判。

**命令行里的 CPU 配额**（#112）：`labmon worker status <主机>`、`labmon worker fit`（`--list` 每台的开头）与 `labmon status` 的主机行下各写一句这台的 CPU（`cpu_line`）：容器配额（不是整数的另写按几核记账）、`nproc` 报的是宿主机的核数、labmon 在跑几个任务记了几核、labmon 之外（借来的主机上含给对方的预留）占几核、还能给新任务几核（状态的 `room.cpu`）；没设配额的写不按核记账。`worker status` 的运行行另写这个任务记几核（状态 `running[].acct.cpu`）。

**出借方自己的保活管理器**（#31，以 BOB 的 `keepalive_control.py` 为例）：guardian 起 watchdog，watchdog 每 5 秒按登记文件（`keeper_identity.json`）看 keeper，不在、又没有它登记的实验就拉起；
keeper 用 `start_new_session` 起，只做 setsid、不改父进程：由 `run`、`start` 这类会退出的命令起的，命令退出后父进程是 1 号；watchdog 自己拉回的是 watchdog 的子进程，
watchdog 因此按“拉起了保活（PID … 的父进程）”认成确定的。保活连同它的整棵子树（DataLoader 等子进程，spawn 起的命令行不带 `keep_alive` 也算）不算看门狗“下面在跑的程序”。它的 keeper 与 `ka.sh` 是同一个解释器、同一个脚本（组里 `server.env` 的 `AGRI_KA_*`），所以：
- worker 认得它（`gpu_owners` 给 `owner: keepalive`），要卡时 `ka.sh stop` 停的就是它；不必按登记文件认看门狗，watchdog 的脚本里提到保活程序又在循环里，按内容就是确定的，guardian 下面在跑 watchdog，归可能的、不动。
- 不会两个保活并存：对方的在跑时 `ka.sh start` 见已在跑就不起；labmon 起的在跑时，对方的 `start_keeper` 按同样的命令行认到它、不是自己登记的，先停掉再起自己的。脚本不同的出借方保活走下面一段（停不了，那张卡不放）。
- 第一次停保活后 watchdog 拉回，worker 下一轮见“保活被拉起”就暂停它，之后不再拉锯；还卡时 `thaw` 恢复。它醒来见到不是自己登记的保活，换成自己的，结果仍是一个保活在跑。
- 不调用对方的让路接口（`keepalive_control.py run -- 命令`：停 keeper、整个命令期间持着它的锁、在对方目录里登记、命令退出后拉起 keeper）：持锁期间对方自己的 `run`、`start` 都起不来，比暂停 watchdog 更碍事；
  而且要执行对方的程序、写对方的目录，超出 AGENTS.md 借用的例外（2026-11-08 维护者定，#31）。暂停 watchdog 一般不挡对方自己的 `run`：它只看 watchdog 进程在不在，暂停的进程还在，锁也空着。
  例外是 watchdog 拉起 keeper 的那几秒：它在 `exclusive()` 里持着同一把锁，等 keeper 起稳约 8 秒。暂停若落在这段里，锁就随暂停一直占到还卡（#38）。
  所以暂停前先看它持着的锁（见下一段）。

**暂停前先看锁**（#38）：worker 读 `/proc/locks`（`held_locks`），取确定的看门狗此刻持着的文件锁：FLOCK、POSIX 锁按持有者 PID 认，OFD 锁按它开着的文件认。
每次找看门狗时（借来第一轮、之后每 10 分钟）给确定的记下它平时持的锁（`frozen.json` 里 `seen` 的 `locks`），同一进程每次与上次取交集，只出现过一次的筛掉。
BOB 的 watchdog 一生持着自己的单例锁，所以不能“持锁就不暂停”，要看比平时多出来的。已暂停的不再看：停着拿不了新锁，之后保活再被拉起时对它只是再发一次 SIGSTOP。
保活被拉起时，确定的看门狗里有一个持着平时不持的锁，或还没记过它平时的锁（上次找过之后才出现），这一轮就一个都不暂停，也不停保活：
停了它会再拉一次、又持锁。worker.log 记一行，下一轮再看；锁放了再暂停、停保活，“保活被拉起”事件只记一次，写明推迟了多久。
要卡这段里第一次记的那份（保活被拉起时才看到的，或保活已被 worker 停着时找到的）可能正落在它拉回保活、持锁的时候（约六成），交集筛不掉：
所以这一份另记 `locks_t`，要等它比这份少了一把（放了锁）再暂停；一直不少（多半这份就是平时的），满 1 分钟（`LOCK_WAIT_S`）到点暂停。
此刻一把锁都不持的看门狗不用等，有没有基线都直接暂停。
一直持着平时不持的锁满 1 分钟也不暂停，记一条“看门狗”事件：保活停不下来、和任务同卡。所以代价一般是保活与任务同卡多一轮（约 10 秒），带 `locks_t` 的最多多 1 分钟。
推迟中保活自己没了（多半是同卡显存不够、CUDA OOM），推迟到此为止，这次被拉起照样记一次“保活被拉起”，看门狗不暂停。
运行中的独占任务在推迟的这段里（不到 1 分钟）不把保活算打扰（`void_check`），一般只多一两轮；满 1 分钟还停不下来的照旧连着两轮作废。
同卡的任务若在这段里 CUDA OOM，按失败记（`squeezed_by` 只认对方的进程，保活不算），不按被挤掉重排。
读不到 `/proc/locks` 时照旧暂停。认不出的情况，照旧会暂停在锁里或多推迟：
- 锁是看门狗一直持着、只在 keeper 死后才放的那种设计：基线里就有它。
- 第一次记基线时它正好持着锁，还有两条路径会发生：worker 重启后的第一轮（这时还不知道保活是不是自己停的，找看门狗又先于停保活，记的第一份不带 `locks_t`）；
  带 `locks_t` 的那份，它从被看到起持锁满 1 分钟，到点照样暂停在锁里。两种概率都小，也不比不看锁差。
- bash 看门狗常见的 `exec 9>lock; flock 9`：锁是 `flock(1)` 子进程加的，`/proc/locks` 记的是那个已经退出的 PID（新内核在容器里干脆不列这一行），认不到看门狗头上，照旧可能暂停在锁里。
- OFD 锁按“它开着这个文件”认：别的进程对它也开着的文件加了 OFD 锁，也算到它头上，结果是多推迟（满 1 分钟记事件，不暂停）。

锁文件若在共享盘上，NFS 缺省把 `flock` 发给共享盘服务器，别的容器里用同一目录的也会被挡，这也是不能暂停在锁里的原因。

借来的主机上，`ka.sh` 认不出的保活 worker 停不了（GPU 进程 `owner` 为 `other`、`ka` 为真）。ka.sh 认的（`ka_owned`，与 ka.sh 的 `ka_procs` 同一条，#29、#105）：
python 跑 `ka.env` 的 `AGRI_KA_DIR/AGRI_KA_SCRIPT`，命令行里写着这个完整路径，或跑的脚本相对路径按进程工作目录（`/proc/<pid>/cwd`）还原、解开符号链接后就是它
（先 `cd` 进保活目录、用 `train_keep_alive.py`、`./train_keep_alive.py` 起的也算；别的目录里的同名脚本、`python -c`、工作目录读不到的不算）。停不了的保活：
那张卡算超出预留、不放新任务（推演里同样不放：快照里这张卡的 `ka` 为真，`sim_snapshot` 照它挡；等待原因写“卡 N 上有对方另起、ka.sh 停不了的保活，不放（要停请对方停）”，推演排不上时写“显存不够（卡 N 有停不了的保活）”，#45），事件里写明要对方停；它整棵进程树的内存与核数不算对方的用量，核数另从可用核数里扣（见上文「借来的主机给对方留余量」）。借来时就有这种保活的本来就借不了（`borrow.begin` 逐个核对，要对方先停，见 [fleet.md「借用」](fleet.md#借用)）。
还卡时 `borrow.finish` 开完保活再跑 `labmon_worker.py thaw` 恢复它们：核对 PID 与启动时刻，PID 已被复用的不碰。自用主机上只记事件，不暂停。

## 单元申请

自带监督进程的项目（如 示例项目）不用清单，每个单元启动前申请：单元命令前加前缀，阻塞到放行后设好 `CUDA_VISIBLE_DEVICES` 再 `exec` 原命令（进程号与退出码不变；进程一退出名额就收回）：

```bash
python3 /root/data1/alice/labmon/labmon_worker.py slot --host 29 --project demo-b --name <单元名> --ram 30 --vram 4 [--gpus 1] [--tag heavy] [--exclusive gpu] [--cpus N] [--io heavy|light] [--est-min 分钟] [--stop term] [--log 路径] [--timeout 秒] -- <原命令…>
```

- 申请经容器本地 `/tmp/labmon/slots/` 的小文件交换（不走 NFS，没有时钟偏差），worker 约 2 秒内处理；等待期间每分钟往 stderr 写一行在等什么；worker 不在时一直等（`--timeout` 到了退出码 75）。
- 监督进程登记成清单任务时，它起的单元的内存、CPU 只记在单元上，不重复记；监督进程自己不用卡、几乎不占 CPU 时，整机独占不等它，也不算打扰。
- 监督进程自己的内存闸门、选卡、重型任务锁与保活租约都改由 labmon 管，单元列表、依赖、续跑与回执不动。

## 临时指令

项目的暂停、优先缺省是所有主机的（含之后新开、借来、换了 id 的，#96）：记在主机清单的 `[sched.pause]`、`[sched.focus]`（一个项目一行，值是到期时刻或 `true` 无期限；暂停是谁下的另记在 `[sched.pause_by]`，看板自己写、worker 不读，#16），
看板每轮随 `sched.json` 写给各在用主机，worker 当成同名的临时指令（`sched_ovr`），约 1 分钟内生效；看板没开时 worker 用上次写的那份，到期照样不挡。
带 `--host` 的、drain 与看板下的截止存在各主机的 `hosts/<主机>/overrides.json`，只管那一台；经看板下的带 `--host` 的暂停、优先另记谁下的（条目的 `by`，看板的账号名，#27）。都带到期时间，工作台列出：

```bash
labmon pause demo-b [--until 11-10] [--now]   # 不再放行它的新请求；--now 再按各自的停法停下正在跑的（停法以现在的登记为准，重新登记 --stop term 对正在跑的也生效）
labmon resume demo-b                          # 撤所有主机的暂停（--host 单独下的要带 --host 撤）；普通用户只能撤、改自己下的，管理员（或没记是谁）下的找管理员，带不带 --host 一样（#16、#27）
labmon focus a1 --until 11-17              # 它的请求排在同一人别的项目前面（不越过别人的项目，仍受余量限制）；向项目主人与管理员开放（#535）；总览的调度卡上也能点「优先」「暂停」
labmon unfocus a1
labmon drain 29 [--until …]               # 这台主机不再放行新请求
labmon undrain 29
```

- `--until` 写 `11-10`（当天结束）、`11-10 18:30`、`2026-11-10[ 18:30]`、`明天 9:00`（今天、后天同理）、`21:45`（今天）、`+30m`、`+3h`、`+2d`，精确到分；不写年份的按今年，早于现在半年以上的才算明年（12 月底写 `01-05`），已经过去的拒绝。`--host` 只对某台主机（缺省所有主机）。
- 不带 `--host` 的 `pause --now`：写所有主机的暂停，另给各在用主机下一条“只停一次”（`once`），worker 按停法停下这个项目正在跑的，之后它照样当暂停挡着，等全局暂停随 `sched.json` 送到才删（最多挡 30 分钟，`ONCE_HOLD_S`），所以 `resume` 一条就撤干净。
- 另有两种由看板下、用户不直接写的：`deadline`（截止前跑不完的不放行）——续租截止由预备续租自动下、取消预备时撤；目标 `borrow` 的是借用的约定归还，没估时的任务到点前照常放行；目标 `lease` 的是外租短租主机（非 SCM 且配了 `lease_until`）经 `sched.json`（`lease_deadline`）自动生效的租期截止（默认提前 15 分钟作为安全缓冲，#421），到点前拦截预计越过截止的长任务、放行短任务与无估时任务，进入 15 分钟缓冲期后一律不放新任务；若同时存在手动设置的更早 `deadline`，真放行与推演均取更早者，不覆盖显式配置。外租短租机到期会被外平台销毁，与长期在线的常驻本机/固定独立机（`platform_kind = "none"`）不同，到期前须完成产物回传核对并做退租清理。`guest`（借来的主机，见上）。借用还了就撤。
- 停法在登记时声明（`worker add --stop`）：`boundary`（缺省，等当前任务跑完）、`term`（SIGTERM，项目自己续跑）、`file:<相对 ROOT 的路径>`（写项目约定的停止请求文件）；被暂停停下的任务重新排队，不记失败。
  `file:` 的路径必须在 ROOT 内，不能含 `..`，符号链接解析后也必须留在 ROOT 内。新登记校验不通过时保留原登记。
  旧登记触发越界时，worker 记录失败，正在跑的任务继续运行。用合法停法重新登记后，新开的任务按更新后的停法处理。
- 最常用的“把服务器让给别的项目”就是 `pause`：正在跑的自然跑完，急的加 `--now`。

## 事件

开始、放行、完成、结束（单元）、失败、中断、暂停、闸门开关、内存撞上限（仅在真实内存高压 `anon / limit ≥ 90%` 或发生 `oom_kill` 时记录，高压期间每 5 分钟折叠累计，纯文件页缓存回收不刷屏，OOM 立即记）、临时指令、等待原因（类别变了才记，原因里的数字不算）、拷本地依赖与写回主副本、作废、被挤掉、对方超出预留、队列跑完、worker 启动写进 `hosts/<主机>/events.jsonl`。
临时指令事件带 `act`（add / rm / expire）、`okind`、`target`、`until`，项目页时间线按它画区间。worker 启动时文件超过 4000 行才截到最后 2000 行；看板把除任务起止之外的事件续存进本机内置 SQLite `hostlog` 表（`labmon.db`，30 天），项目页经 `/p/<id>/events.json` 取，工作台的记录页也读它。

## 接管与重启

- worker 被停或升级时任务照跑，新 worker 启动后接管并照常记完成（已放行的单元也接着盯；`current` 有几行接管几行）。升级（`worker start` 已在跑时，`--replace`）是让旧 worker 在它这一轮 tick 结束时退出，新 worker 一直等它退了才接管，任何时候只有一个在放行；拷本地依赖、扫共享盘与本地盘这类慢 IO 在后台线程做，不拖住调度。
- 一轮 `tick` 超过 `TICK_SLOW_S`（60 秒）时，`worker.log` 记一行这一轮的各阶段耗时（收尾、读请求、采样、依赖与预处理、准入、推演、记等待、扫本地盘、写状态，按耗时从多到少，不到 1 秒的不列），定位慢在哪一段。这期间看板见状态过期但进程在，显示「worker 慢」、不替换它（[workbench.md](workbench.md#工作台数据与自动拉起)，#599）。
- 服务器重启就是容器重启：任务与 worker 都没了，容器盘重置。主机清单标了 `worker = "auto"` 的主机（含默认启用 `worker = "auto"` 的出站 `transport = "agent"` 主机，显式写 `worker = "manual"` 可关闭）由看板自动拉起（见 [workbench.md](workbench.md#工作台数据与自动拉起)），否则手动 `labmon worker start`；中断的任务从头重跑（`queue.log` 记“中断”），任务内部的断点续跑由各实验自己负责。容器重启后 PID 会被复用，worker 按任务名核对进程，不会认错。
- 监督进程本身也随容器消失：项目的续跑命令可以直接重跑时，把监督进程登记成一条 `gpus=0` 的清单任务，容器重启后由 worker 自动续跑。
- 与旧 `gpu_queue.sh` 共存：某条队列的 `lock` 指向存活的 `gpu_queue.sh` 时，worker 不碰这条队列，只在状态里写明在等它。

## 共享盘

- **目录规范**：`labmon project init 29 [项目]` 在主机的 `data_root` 下建规范目录，写入说明 `README.md`（原文是 [`labmon/data_root_readme.md`](../labmon/data_root_readme.md)），并列出现有的共享环境、数据集与权重：`projects/<项目>/` 放各项目自己的东西，`envs/`、`datasets/`、`weights/` 放各项目共用、只读引用的环境（按版本命名，建好不改）、数据集和权重，`archive/<日期>/` 放压缩归档与删除清单，`labmon/` 放 worker。
- **用量统计**：主机清单写了 `shared` 的自用主机，`labmon worker start` 把第一个目录交给 worker（`--shared`）限速轮流扫（`Disk`），只有一台在扫；借来的主机不扫。登记了清单的项目根（各台状态的 `storage.projects`，扫描那台把别的主机的也合进来）拆开扫，项目根下的一级目录各成一个单位；各主机上有清单任务跑完（成败都算），扫描那台按用量行把它的项目目录提前重扫（`Worker.disk_ends`，#53）。怎么扫、怎么归人见 [fleet.md「共享盘」](fleet.md#共享盘)。
