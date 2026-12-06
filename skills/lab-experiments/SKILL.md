---
name: lab-experiments
description: 本机所有科研项目在已接入 labmon 的算力主机（含实验室 GPU 服务器、固定出站 Agent 服务器及已接入的个人本机 macOS/Windows/Linux）上跑正式实验的统一做法：用 labmon 接入项目（先一次问清用户）、体检已接入的项目、写任务清单排队、暂停与插队、持续运行 labmon wait 盯看板和告警、等任务跑完、取回结果。凡是要在已接入 labmon 的远端服务器或本机上跑正式实验/耗时训练/评测/批处理，续跑、暂停、终止实验，看有哪些卡与主机、GPU 与队列状态、共享盘用量，回答实验何时跑完，或处理 labmon 告警时先读它。秒级短命令（单测、lint、快速调试）可直接本地运行；不用于已有独立远端管理工具的项目和一般服务器管理。
---

# 实验室服务器实验

工具是 labmon，shell 里直接敲 `labmon`（`~/.config/labmon/client.toml` 指定看板地址）。项目自己的 `AGENTS.md` 比这里优先。
原则是**快**：不加快照哈希、逐次确认等流程，只守下面会真出事的规则。细则在同目录：清单与文件放哪 [lists.md](lists.md)，告警逐条怎么办 [alerts.md](alerts.md)，各客户端怎么挂 `labmon wait` [sessions.md](sessions.md)，Colab 等临时算力与 Google Drive [colab.md](colab.md)。

## 红线

- **正式实验一律经 labmon 排队**：耗时训练、评测、批处理一律 `labmon queue` / `labmon worker add` 排队、`labmon wait` 盯；已接入的个人本机（macOS/Windows/Linux）与免 SSH 的固定 Agent 服务器同样如此（免代码同步，但保留资源记账、防卡顿软上限、历史估时、看板监控与通知）。只有秒级短命令（单测、lint、快速调试）可直接本地跑。排队久、资源紧也不直接 ssh 或后台起训练、计算进程；排队异常用 `labmon report` 上报。
- **不逃 CPU 记账**：耗核任务不写 `cpus=0`（只给几乎不占核的监督、等待脚本）。带 GPU 的主机自动为 GPU 任务预留保底核，纯 CPU 任务自动封顶、降优先级，不会因此卡死。
- **不 SSH kill 任务、不碰 GPU 保活**：中止卡死或跑偏的在跑任务只用 `labmon queue kill`（「暂停与让路」）。手动 `kill` / `pkill` 会漏杀 DataLoader 与多卡子进程、误杀别人的进程或保活，也不记审计与账。保活同样不碰：不自行 `ka.sh start / stop`、不 kill 保活进程，由 worker 与看板管。
- **不手改队列文件**：新建清单与 `.env`、调 `par`、增删挪行、重跑失败一律走 `labmon queue new / par / add / rm / move / retry`，不 SSH 改 `.txt` / `.env`，不手删 `.failed`（[lists.md「命令」](lists.md#命令)）。
- **不绕开估计与告警**：被 OOM、旧峰值或告警挡住时，不改任务名、不换 tag、不拆清单来绕，按 [alerts.md](alerts.md) 处理。
- **进度行要真**：每个任务打随真实步数推进的 `PROGRESS k/N`（`k > 0` 才算有进度），不用外层 shell 打 `0/1`、`1/1` 假壳（[lists.md「进度行」](lists.md#进度行必须)）。
- **一个项目只一个会话挂 `labmon wait`**，不经管道过滤它的输出（不写 `2>&1 | grep`，会吞掉退出码或触发 SIGPIPE）；挂法与退出码见 [sessions.md](sessions.md)。
- **先核对持久盘**：共享盘（如 `/data`）按主机清单的 `data_root` 与 `shared` 用；容器本地盘在重启、续租时清空。项目文件放 `projects/<项目>/`；`envs/`、`datasets/`、`weights/` 共享、只读引用、不另存副本（[lists.md「文件放哪」](lists.md#文件放哪)）。
- **不扫盘**：不对共享盘或 Google Drive 跑 `du`、`find`（共享盘上抢 NFS IO，Drive 上极慢）；用量看 `labmon disk`。预计往共享盘临时中转超过约 20 GiB 的，投前核对余量并配 `after=` 清理收尾行（[lists.md「文件放哪」](lists.md#文件放哪)的「大体量共享盘中转」）。
- **ssh 不轮询**：不定时 ssh 查状态；短时间频繁新建连接会被限流约 10 分钟。经 ssh 起后台进程：先 `cd`，再单独执行 `setsid nohup … > /dev/null 2>&1 < /dev/null &`。
- **多文件打包传输**：经 ssh 一条连接 tar：上传 `tar czf - 文件… | ssh … "tar xzf - -C 目标"`，取回 `ssh … 'cd 目录 && tar cf - 文件' | tar xf -`。经 Google Drive 等按文件限速的存储中转时，不逐个传、拉、删几十上百个小文件：按批次或会话打一个 `.tar`，拉到本地盘解包，用完整包删（[colab.md「Drive 中转：单包传输」](colab.md#drive-中转单包传输)）。
- **租期、续租、借卡、权重与优先由用户定**：实验会话不碰平台、不自行借卡、不改 `[sched]`。续租由用户在看板操作，或经管理员配置的两段式自动续租完成（验证码始终人工输入）。预备续租期间该主机不接新任务，解除后 `labmon wait` 收到 `renew_ready:` 再往这台排。
- **服务器重启即容器重启**：标了 `worker = "auto"` 的主机由看板自动拉起 worker，中断的任务重跑；没标的运行 `labmon worker start <主机>`（本人名下的个人、外租外部主机用常规令牌即可，集群机与公共固定机要管理员令牌）。
- **要用户亲手做的事同时推送**：登录、开工前一次问清、抢卡降级确认、`colab drivemount` / rclone 授权等，除了在对话里说，同时 `labmon notify send`（「主动通知用户」）。

## 这台机器第一次用 labmon

先查 `command -v labmon` 与 `labmon host list`（未配置退 2，未登录退 3），按结果转告用户；会话不自行装证书或建账号：
- **无 labmon 命令**：请用户从看板「我的账号 → 命令行」下载并运行 `sh ~/Downloads/labmon-install.sh`（Python ≥ 3.11）。
- **连不上看板**：请用户按 [README「安装」](../../README.md#安装) 与 [docs/deploy.md「看板服务的两个入口」](../../docs/deploy.md#看板服务的两个入口server) 核对 `client.toml` 与证书。
- **未登录或令牌无效**：请用户执行 `labmon login`（或联系维护者开账号）。

## 接入一个项目

**第 0 步：一次问清。** 先跑 `labmon host list`（纯算力池用户能看到所属 `pool[:<id>]` 入口与展开后的个人受控目录 `user_root`）与 `labmon project init <主机|pool[:<id>]>`（不带项目名时只建规范目录并列出共享资源）。然后在**一条消息**里向用户确认：
1. 看板标题与 id：推荐标题为项目名，id 为小写短名。
2. 用哪些主机：推荐全部自用主机（纯算力池用户用 `pool[:<id>]`）；借不借卡由用户定。
3. 截止与里程碑：换成北京时间（北京时间 = AoE + 20 小时）。
4. 本机取回路径：推荐项目内按日期新建目录。
5. 调度权重：推荐 1。
6. 共用环境：推荐 `envs/` 下最匹配的环境，都不匹配才在 `envs/` 下新建规范环境。
*显存、内存、时长、依赖、进度行、cpus、tag 等由会话自己定，不问用户。*

**接入步骤**：
1. `labmon project init <主机|pool[:<id>]> <项目>` 建目录结构（纯算力池用户自动建在池目录围栏内的 `user_root` 下，并列出共享盘共用的 `envs/datasets/weights`）。
2. 项目根目录建 `monitor.toml`（参考 `examples/monitor.toml`）：最少只填 `title`、`id` 与 `[[markers]]` 截止（北京时间），不写 `out_dir`。**普通用户与纯算力池用户不写 `[[hosts]]`、`[[queues]]`**：写了 `[[hosts]]`，`project push` 会因无权自定义主机回 403；看板自动关联账号可用的算力，车道由 `worker add` 生成。
3. `labmon check -c monitor.toml` 校验，`labmon project push -c monitor.toml` 登记。项目页 `/p/<id>/` 给用户看；会话一律用命令查数据（[docs/api.md](../../docs/api.md)）。
4. **配置以看板登记版为准**：`labmon wait` 每轮自动双向同步；遇 `sync_conflict:` 执行 `labmon project pull -c monitor.toml` 拉回、重新应用本地修改，wait 下一轮自动推送。

## 已接入项目体检

接手老项目时逐项清理，再用 `labmon check` 验证：
- 删已登记进 worker 的 `[[queues]]` 与通配车道（趁空闲删，免得重置速度曲线），只留需要特定 `label` 的车道。
- 删 `monitor.toml` 里过时的主机检查、旧保活段与已归还主机的 `[[hosts]]`。
- 清掉项目 `AGENTS.md` 里过时的 `gpu_queue.sh`、轮询 ssh、自管保活等说法，统一指到本 skill。
- 数据集与结果放共享盘，可重算缓存写 `$LABMON_CACHE`；截止写在 `[[markers]]` 且为北京时间；各任务打规范进度行。

## 写清单要点

细则与命令见 [lists.md](lists.md)；进度行与队列命令的硬要求在「红线」。
- 统一环境变量：所有执行端（共享盘主机、独立 SSH / Agent 主机与 Colab 临时实例）启动任务时统一注入只读变量 `$LABMON_PROJ`（当前任务在本机上的项目工作目录绝对路径）与 `$LABMON_SHARED`（当前主机可访问的共享盘或 Colab `--drive-root` 根绝对路径；独立本机盘主机或未挂 Drive 的 Colab 为空字符串 `""`）。清单与脚本优先用 `$LABMON_PROJ` / `$LABMON_SHARED`（按 `[ -n "$LABMON_SHARED" ]` 判断有无共享盘），不要按主机类别硬编码绝对路径。
- 缓存：可重算缓存放 `$LABMON_CACHE`，下游用 `needs=` 声明（只写 `after=` 会在换容器后秒挂）；中间产物及时清理。
- 清单与并行：每台按资源类建固定的长期清单，新任务追加到末尾。同一台多任务并行用 `labmon queue par <主机|pool> <清单> <N>` 调并行数，不拆清单；窗口占满、卡还有空时看板发 `par:` 提示，照它给的 N 调（[alerts.md「并行与多台一起跑」](alerts.md#并行与多台一起跑)）。同一共享盘上几台一起跑一条清单交给同盘域：`labmon queue new domain <新清单> --env-from <原清单> --project <id>`，行用 `labmon queue move --to domain:<新清单>` 挪进去，项目可用算力里的几台（含借给本项目的）逐行认领，`par` 是合计；加车道前先跑 `labmon worker fit <主机> <目录> <清单> --list --project <id>`。多机同步开跑写 `gang=组名:人数`。
- 依赖：前后关系写 `after=` / `afterany=`，不在 GPU 命令里 sleep 轮询。
- 先训练后 CPU 汇总的一条命令不必为腾显存拆成两行：用卡进程退出满 3 分钟、同类近几次都没再回卡时，worker 自动让出这条的显存；训练、评测交替用卡的同类会被认出来，不让（[worker.md「准入」](../../docs/worker.md#准入)）。只有后段要单独重试、或 CPU 配额要另算时才拆成两行用 `after=` 串（[alerts.md](alerts.md) `cpu_high:`）。
- OOM 与旧峰值：worker 自动抬高估计，不改名、不换 tag、不拆清单。代码修了内存、显存泄漏或大幅瘦身后，仍被旧历史尖峰或 OOM 下限卡住队首的，运行 `labmon worker reset-hist <主机|pool|all> --project <id> [--tag <tag>] [--name <任务名或前缀>]` 写时间戳水印（不删 `usage.jsonl`，不影响公平份额与时长）。

## 跑和盯

1. 代码同步到服务器后，先用 `labmon host list --project <id>` 核对项目当前可用的算力（自用、外部机，算力池 `pool:<id>`，实时关联的借用机），再登记清单：`labmon worker add <主机或算力池> <目录> <清单> --project <id>`。
   - **可用算力是硬约束**：项目在看板配了「可用算力」时，`worker add` / `queue new` 拒绝范围外的主机或算力池。不绕开、不自行改投，请用户在看板项目「管理 → 主机与队列 → 可用算力」开启后再试。收到 `page:compute:` 时重跑 `labmon host list --project <id>` 核对。
2. 按 [sessions.md](sessions.md) 在会话后台挂 `labmon wait -c monitor.toml`（等指定任务加 `--job <任务名>`）。退出码：1 新告警，**先重挂 wait 再逐条处理** [alerts.md](alerts.md)；0 / 4 所等任务结束；3 配置、登录或会话冲突；5 客户端过期，自己 `labmon update`（[sessions.md「退出后做什么」](sessions.md#退出后做什么)）。
3. 取回结果：实验完成后 tar 回约定的本机新目录，不覆盖已有产物。

**查状态与数据**：
- **综合状态**：`labmon status <项目>`（项目是位置参数，缺省取当前目录 `monitor.toml`；`host list`、`queue` 等才用 `--project <id>`）。看主机显存、GPU 保活、容器 CPU 记账、车道进度与预计结束、告警。
- **预计结束**：以 `labmon status` 与 `labmon worker status` 的推演为准，不自己拿 `est_min` 外推。
- **主机与卡**：`labmon host list [--project <id>]` 看在用、借用与共用目录主机（带 `--project` 按可用算力过滤）；`labmon worker status <主机>` 看具体队列与任务。
- **磁盘**：`labmon disk` 看本项目共享盘、独立主机本地工作盘、可回收目录与各台临时缓存（本人共享盘总占用加 `--me`）。清自管缓存用 `labmon worker clean <主机> [--project <id>]`（缺省预览，加 `--yes` 才删，不碰 `projects/`）。
- **历史与事件**：`labmon records [--host <主机>]` 看拉起、续租、失败与临时指令记录。
- **更新客户端**：`labmon update`。看板安装脚本装的原地更新；源码（git）装的会提示“仓库里的版本用 git 更新”并退出码 3，在源码仓用 git 更新即可，不算失败。

## 四类主机与独立主机规范

运行前先用 `labmon host list [--project <id>]` 确认目标主机属于哪一类；各类的目录、缓存与临时文件路径见 [lists.md「文件放哪」](lists.md#文件放哪)的对照表：

1. **自用集群机 / 共有算力池**（`standalone = false`）：共用 NFS 共享盘，代码与产物放 `projects/<项目>/`，只读共用 `envs/datasets/weights`；容器 `$LABMON_CACHE` 续租清空，下游写 `needs=`。
2. **个人常驻本机**（macOS / Windows / WSL2 / 个人 Linux，私有 Agent 或 SSH）：单人独占，可配 `cpu_quota` / `mem_quota_gb` / `vram_quota_gb` 防把本机拖卡；免代码同步，正式实验照样排队（「红线」）。
3. **公共固定独立机**（管理员接入、配置 `users = [...]` 多人共用）：无集群共享盘，普通用户自动隔离到自己的受控目录（`labmon project init <主机> <项目>` 建好）。
4. **外租短租机**（AutoDL、云 GPU 等）与 **Colab 临时算力**：外租机到期前自动 `deadline` 保护，产物要自己取回；Colab 无 SSH 与共享盘，走推模式与 Drive 两层存储（「临时算力」与 [colab.md](colab.md)）。

独立主机（第 2–4 类，`standalone = true`，`labmon host list` 标「外部机」或「Agent」）细则：

### 1. 常驻本机 / 固定独立机（`platform_kind = "none"`：本机 Mac / WSL2 / 固定 Agent 服务器）

长期在线、没有到期销毁风险，重点是防卡顿与防污染开发仓：
- **两种接入通道**：
  - **入站 SSH（`transport = "ssh"`）**：可用 `labmon host add <id> --ssh user@host` / `edit` / `test` / `key` / `rm` 帮用户管理外部主机。**只走零私钥上传**：看板生成专用 Ed25519 公钥和一行 `authorized_keys` 授权命令，由用户确认后粘到目标机。**不读取、不上传用户本机 `~/.ssh/id_*` 私钥**。
  - **出站 HTTPS Agent（`transport = "agent"`，免开 SSH、穿透 NAT）**：适合个人本机与没有入站 SSH 的实验室固定服务器。`labmon host add <id> --transport agent` 或网页「管理 → 外部主机」拿到绑定该主机的一次性受限令牌（`lma_...`）与一键常驻安装命令（`labmon_agent.py` 零第三方依赖，只执行白名单的队列、worker、受限日志动作，不开远程 shell；Linux 安装自动尝试 `loginctl enable-linger` 保证无人登录也开机自启，失败会打印提示）。轮换令牌用 `labmon host token <id> --rotate`；看免 SSH 主机的任务日志尾部用 `labmon queue log <主机> <清单> <任务名> --project <id>`。
  - **公共固定机与个人机共享**：管理员接入的公共固定机（`owner` 留空）可配 `users = [...]`（可选 `user_root_prefix`）给多人用，并纳入项目「可用算力」。个人独立主机默认私有、未共享时别人看不到；机主可在看板「共享给…」或 `labmon host edit <id> --users <账号,...>`（传 `""` 清空）共享给指定成员（含管理员）。被共享的成员受目录围栏隔离（管理员也不豁免）、没有主机管理权；**机主本人项目非抢占优先**：有空资源时先放机主的，不强停别人在跑的任务。撤回共享默认温和收尾（立刻停放新任务，在跑的跑完并通知受影响项目）；要立即停掉被撤回账号在这台的在跑任务，加 `--stop-revoked`。
  - **防卡顿上限**：个人电脑可在主机配置或 `labmon host edit <id> --cpu-quota <核> --mem-quota <GiB> --vram-quota <GiB>` 设定给 labmon 用的 CPU、内存、单卡显存软上限，免重启即时生效。
- **防污染开发仓与本机原地直跑**：独立主机缺省要先跑 `labmon project init <主机> <项目>` 建隔离目录（私有、外租机落 `<data_root>/projects/<项目>/`，公共固定机的普通用户落 `<data_root>/users/<账号>/projects/<项目>/`），边界外的目录会被拦下。**用户的私有个人本机要零拷贝原地跑当前开发目录时**，经 `labmon host edit <主机> --allow-outside-root` 或网页外部主机抽屉「高级选项」开 `allow_outside_root`（公共多人主机缺省关闭、只有管理员能配，敏感系统目录仍禁止）。开启后用 `labmon queue new <主机> <清单>.txt --project <项目> --root <原地目录>` 建清单，labmon 自动把 `.env` 里的 `QUEUE_STATE`、`QUEUE_LOGS` 外置到 `<data_root>/runs/<项目>/<slug>/{state,logs}`，不写脏 Git 工作区：
  - **大数据集与权重**：放 `<data_root>/{datasets,weights}`，项目目录里只读软链接引用，不重复拷贝；
  - **环境速装**：先复用 `envs/` 已有环境，新建首选 `uv venv` + `uv pip install`，缓存目录指向本机缓存（[lists.md「文件放哪」](lists.md#文件放哪)）；
  - **产物与日志**：落项目隔离目录下的 `runs/` 与 `logs/`，不写回源码仓。
- **跨 OS 差异**：
  - **本机 Mac（APFS / Apple Silicon MPS）**：在 `code/` 用 `git worktree add --detach` 或 APFS 零拷贝 `cp -cR` 隔离运行副本。macOS worker 走轻量 POSIX 采集，**缺省留 2 核给桌面**（`cpu_quota` 可调）。Apple Silicon 暴露单个逻辑 MPS 卡（缺省单卡互斥、统一内存保守估算，`mps_vram_gb` 可覆盖），放行时导出 `CUDA_VISIBLE_DEVICES=""` 与 `LABMON_ACCEL=mps`（纯 CPU 导出 `LABMON_ACCEL=cpu`，CUDA 导出 `LABMON_ACCEL=cuda`），脚本按 `$LABMON_ACCEL` 选设备。Intel Mac 没有 GPU，只跑 `gpus=0` 纯 CPU 任务。
  - **原生 Windows（Agent，`os = windows`）**：已接入原生 Windows Agent 的主机**一律在原生 Windows PowerShell 下经 `labmon queue` 跑，不擅自切进 WSL2，也不经 `wsl` 命令绕开原生 Windows worker**（只有主机本身就是显式接入的 WSL2 主机才走 WSL2）。清单命令写法见 [lists.md「清单行」](lists.md#清单行)。在 Python 里经 `subprocess` 调 `labmon` 时，直接传 `["labmon", ...]` 可能因不解析 `.exe` / `.cmd` 报 `FileNotFoundError`，先用 `shutil.which("labmon")` 解析路径，或直接在 PowerShell 里调（`labmon wait` 仍要独立终端启动，见 [sessions.md](sessions.md)）。
  - **WSL2**：`data_root` 必须在 Linux ext4（如 `~/.local/share/labmon/work`），不放 `/mnt/c` 等 Windows 9p 盘（IO 极慢、锁语义不完整）。Windows 宿主在用 GPU 时，worker 经 `unacct_vram` 认出外部占卡，**缺省整卡暂停放新任务**（正常让路，不报异常、不唤醒 `labmon wait`），释放后自动恢复；确要按剩余显存共享时开 `allow_shared_gpu = true`（`labmon host edit <id> --allow-shared-gpu`）。
  - **固定 Linux 服务器**：Agent 安装走 `systemd --user` 并尝试开 `linger`，机器重启、无人登录也能自动拉起。

### 2. 外租短租机（`platform_kind = "other"`，配置 `lease_until`）

按小时、按天租的外部机，到期会被外平台强制销毁，**不能当常驻本机存唯一产物**：
- **租期截止保护（`deadline`）**：配了 `lease_until` 后，看板经 `sched.json` 下发提前 15 分钟的安全截止（`target="lease"`；管理员另设了更早的 `deadline` 时取更早者）。进入到期前 15 分钟缓冲期后 worker 不再放行新任务。**短租机上的长任务在清单里写 `est_min=`**，准入才拦得住跑不完的（跨机有历史时也会复用 `hist_shared.json` 估时）。外平台续租后及时 `labmon host edit <id> --until "..."` 更新到期时刻，下一轮生效。
- **到期前回传并核对（必做）**：离 `lease_until` 还宽裕时（或最后一批任务跑完时），把 `<data_root>/projects/<项目>/runs/`、关键 checkpoint 与 `logs/` 打包传回本机或持久存储，**逐项核对文件数、体积或关键指标文件**，确认短租机盘上没有唯一副本。
- **退租**：
  1. 在跑任务都收尾、待跑任务改排到别的主机后，`labmon worker rm <主机> <清单>` 撤掉队列登记；
  2. 产物回传核对无误后，通知用户在外平台释放实例，并在看板执行 `labmon host return <主机>`（或 `labmon host rm <主机>`），免得退租后反复报离线。

### 3. 独立主机通用约束
- **磁盘闸门**：独立主机剩 `20 GiB` 预警、剩 `10 GiB` 触发 `disk_gate`（停放新任务、不杀在跑，回升 `2 GiB` 才恢复）。收到 `disk_low:` 按 [alerts.md「主机」](alerts.md#主机)清理；`projects/` 下的旧产物由用户确认后手动删。
- **跨机语义**：独立主机（SSH 与出站 Agent）支持经看板 `deps_board.json` 与共享盘主机、其他独立机及 Colab 上游做跨主机 `after=`/`afterany=`（看板失联超 15 分钟自动保守停放跨机依赖）；暂不支持跨主机 `gang=` 多机成组、借用、算力池与跨盘「搬登记」；看板会把同名项目的历史用量裁剪下发（`hist_shared.json`），新机第一次就能复用估时与显存、内存估计。

## 暂停与让路

- 临时让路：`labmon pause <项目> [--until …] [--host …]`；恢复用 `labmon resume <项目>`。缺省停法等当前任务跑完；`--now` 按登记的停法停下、重新排队、不记失败，要马上停得先 `worker add … --stop term` 登记。
- 中止单个卡死、跑偏的在跑任务：`labmon queue kill <主机|pool> <任务名> [--project <id>] [--requeue]`。worker 核对实例 PID 与启动时刻后向整棵进程组先发 `SIGTERM`，10 秒没退再发 `SIGKILL`，不碰别人的任务与 GPU 保活；缺省记「人工终止」写 `.failed`（免得死循环重拉），加 `--requeue` 按作废重排、不写 `.failed`。
- 整条队列停：在状态目录建 `paused` 文件（写上原因），删掉即恢复。
- 任务之间等外部条件：在清单里放规范命名的占位任务（[lists.md「占位任务」](lists.md#占位任务等待外部条件)）。

## 借来的主机

借不借、借多久由用户在看板定，会话不自行借卡（[docs/fleet.md「借用」](../../docs/fleet.md#借用)）。
- 借到后 wait 报 `borrow:<id>:<时刻>`。把已有清单登记到借来的主机等于**搬过去**；两边要同时跑就新建清单再登记。
- 和开了共享队列的算力池在同一共享盘上时，借用项目的共享清单由借来的主机自动逐行认领，不挪行、不另建清单；要还了它就不再领，剩下的池接着领（见「交给算力池」）。
- 约定到期前跑不完的任务不放行；到点不杀在跑的，跑完自动归还。
- 遇 `host_expiring:` 停止追加任务；`host_cut:` 等告警按 [alerts.md](alerts.md) 处理。
- 对方的保活与看门狗由 worker 处理，不自行停启对方保活或加锁。

## 交给算力池

用户授权且为共有算力池成员时，统一经池入口提交：`labmon worker add pool <目录> <清单> --project <id>`（多池时用 `pool:<id>`；单池时 `pool` 自动指向该池）。池里的清单一律登记在池的共享队列：不整条落到一台，池内各台逐行认领（[docs/fleet.md「算力池」](../../docs/fleet.md#算力池)）。

- 要在池里跑的行都写进这条共享清单（`labmon queue add pool[:<id>] …`），不为池内某几台手动拆清单、开车道。`par=N` 是全池合计同时跑几行（缺省 1 仍串行），要多跑就调 `labmon queue par`，不照 `fit --list` 拆。行序只是领取先后，`par>1` 时要严格先后的写 `after=`。
- 看到“待核验”（`verify:` 提示：上次中断、结果未知）先核对那一行的输出，要重跑再 `labmon queue retry pool[:<id>] <清单> --project <id> --job <名>`；认领它的主机失联、行被冻结的，确认那台确实不在跑后才加 `--force` 收回（[docs/worker.md「共享队列」](../../docs/worker.md#共享队列)）。
- 同一共享盘上借来的卡：借用项目的共享清单由它和池内各台一起逐行认领（`par` 是全部认领者合计），会话不挪行、不为它另建清单；对方用回、约定前跑不完的行它不领，留给池；要还了起它只把在跑的跑完，剩下的池接着领。
- 交付后照常挂 `labmon wait`。
- `worker add pool…` 回“这条清单还有行在跑”时：跑它的主机还不能按共享规矩收尾，等这几行跑完再交，或先 `labmon queue kill`。
- **纯算力池普通用户（无直分单机）完整流程**：
  1. `labmon host list` 查看所属算力池入口（`pool` / `pool:<id>`）与展开后的个人受控目录 `user_root`；
  2. `labmon project init pool[:<id>] <项目名>` 自动在池目录围栏下建好规范目录并列出共享盘共用 `envs/datasets/weights`；
  3. 项目根目录 `monitor.toml` 仅写 `id`、`title`（及可选 `[[markers]]`），**不要写 `[[hosts]]` 与 `[[queues]]`**，执行 `labmon check` 与 `labmon project push` 完成登记；
  4. 上传代码、配置环境与拉回结果经管理员提供的同共享盘入口机 SSH（地址向用户要，用户只给地址、私钥不经手；打包传输、绝不直跑训练）；其余建队列、调并行、加删挪行、查看日志与清理缓存全走 `pool[:<id>]`（如 `labmon queue new/add/rm/move/log pool[:<id>] ...`、`labmon worker clean pool[:<id>]`）；
  5. 积压的行久久没人认领、名下又无自用主机时，先跑 `labmon worker status pool[:<id>]` 与 `labmon worker fit pool[:<id>] <目录> <清单> --list --project <id>` 核对硬件/资源需求，按需调低资源配置、拆分任务或联系管理员。
- 池内禁止 `--gpus` 与成组起跑 `gang=`（默认 `--stop boundary` 与占位任务 `hold_*` 均可入池）；代码与数据须放在该池共用的共享盘。
- 独占共有池（缺省 `exclusive = true`）禁止直接对池内单台主机执行 `worker add`；池状态用 `labmon worker status pool[:<id>]`、`labmon worker fit pool[:<id>] <目录> <清单> --list --project <id>` 与 `labmon host list` 查看。池内清单的新建、调并行度与增删挪行一律走 `labmon queue ls / new / par / add / rm / move`（独占池目标一律写 `pool` / `pool:<id>`），不直接手改 `.txt` / `.env`。
- 撤回用 `labmon worker rm pool[:<id>] <目录> <清单>`；转回自用主机直接在自用主机 `worker add`。

## 临时算力（Colab 等无共享盘主机）

Google Colab 等没有 SSH 入口与实验室共享盘的短生命周期 GPU / TPU 实例，首选官方 `google-colab-cli` 无头操作、推模式上报（浏览器 Notebook 只作兜底）。红线、流程与存储全在 [colab.md](colab.md)，开工前先读它的「红线」。这里只列入口：
- **开卡前**：先看实验室队列再决定分流；`monitor.toml` 已 `labmon project push`，`LABMON_TOKEN` 备好，`labmon colab sync` 后看 `labmon status` 的「Colab 额度」段（余额、续航、排队约要多少 CU、Drive）（colab.md 步骤 1–3）。
- **存储**：按 colab.md 步骤 4 的表选：短跑只用 `/content/work/`，多实例或跨 VM 续跑用 rclone，单台临时用 `colab drivemount`；经 Drive 中转多个文件一律打单包（colab.md「Drive 中转：单包传输」）。
- **启动与收尾**：`labmon colab launch` 启动并核对上线，上线后后台跑 `labmon colab keepalive` 与 `labmon wait --job`；结束后 `labmon colab stop -s <会话>`（colab.md 步骤 5、6）。
- **告警**：`host_down:` / `host_expiring:` / `disk_low:` / `ephemeral_dup:` / `colab_budget:` 等按 [alerts.md](alerts.md) 处理。

## 主动通知用户

只在**必须由用户亲自操作或拍板、不然推进不下去**时，才用 `labmon notify send` 推一条短消息到用户手机（缺省关闭，由用户在看板「我的账号 → 推送」按项目与时段白名单开启，[docs/api.md](../../docs/api.md)）：
```bash
labmon notify send "一句话说明阻塞原因与需要用户做的事" [--project <id>] [--title "简短标题"]
```
- **该发**：要用户登录、输验证码、授权；要用户拍板关键实验方向或资源变更（扩可用算力、借卡、续租、删大文件）；关键路径全部受阻、`labmon wait` 的常规告警又不会覆盖的事。
- **不发**：常规进度、单次能自愈的瞬时错误或重试、`labmon wait` 已覆盖的系统告警（主机掉线、租期、磁盘等，看板已按规则推送）、反复催同一件事。
- **被拦或限流不重试**：返回 `已按规则拦截（未发送）`（用户没开、项目不在白名单或不在允许时段）或限流提示（同项目 10 分钟 1 条，单账号 24 小时 30 / 100 条）时，在对话里说明并接着等或做别的，**不循环重试，不换项目名绕开**。

## 主动提报 labmon 问题与改进建议

遇到下面两类情况，**发现就直接 `labmon report` 提交，不等用户提醒或请示**，把返回的编号告诉用户（可选 `--kind bug|friction|idea` 标明故障、摩擦、建议，缺省留空）：
- 调度、推演、告警或命令异常（`--kind bug`）；
- 使用摩擦、功能缺失或 skill 文档缺漏（`--kind friction` 或 `--kind idea`）。

```bash
labmon report "一句话现象或建议" --kind bug --host "主机 id" --at "11-13 14:30" --evidence "实际与预期、对实验的影响、日志片段"
```
项目缺省取当前目录 `monitor.toml`（也可 `--project`）。脱敏后提交，不含密码、令牌；原因推测要注明是推测。提交后可在看板「记录 → 问题报告」看本人报告与处置回执（已采纳 → 已修复 → 已部署 → 已完成）；修复上线后 `labmon wait` 会报一次，照常用即可。不改 labmon 代码，不靠改名或换 tag 绕开。

## 结束一个项目

项目结束执行 `labmon project archive <id>` 归档（撤销登记与指令、停止采集、保留数据）。恢复用 `labmon project restore <id>`（[docs/workbench.md「项目的归档、恢复与永久删除」](../../docs/workbench.md#项目的归档恢复与永久删除)）。
