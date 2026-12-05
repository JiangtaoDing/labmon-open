---
name: lab-experiments
description: 本机所有科研项目在已接入 labmon 的算力主机（含实验室 GPU 服务器、固定出站 Agent 服务器及已接入的个人本机 macOS/Windows/Linux）上跑正式实验的统一做法：用 labmon 接入项目（先一次问清用户）、体检已接入的项目、写任务清单排队、暂停与插队、持续运行 labmon wait 盯看板和告警、等任务跑完、取回结果。凡是要在已接入 labmon 的远端服务器或本机上跑正式实验/耗时训练/评测/批处理，续跑、暂停、终止实验，看有哪些卡与主机、GPU 与队列状态、共享盘用量，回答实验何时跑完，或处理 labmon 告警时先读它。秒级短命令（单测、lint、快速调试）可直接本地运行；不用于已有独立远端管理工具的项目和一般服务器管理。
---

# 实验室服务器实验

工具是 labmon，shell 里直接敲 `labmon`（`~/.config/labmon/client.toml` 指定看板地址）。
细则在同目录：清单写法 [lists.md](lists.md)，告警逐条怎么办 [alerts.md](alerts.md)，客户端进程等待差异 [sessions.md](sessions.md)，Google Colab 等临时算力与云盘存储 [colab.md](colab.md)。项目自己的 `AGENTS.md` 比这里优先。
原则是**快**：不加快照哈希、逐次确认等流程，只守下面会真出事的规则。
要用户亲手做的节点（登录、开工前一次问清、抢卡降级确认、`colab drivemount` / rclone 授权等）不能只在聊天里说，同时发 `labmon notify send`，见「主动通知用户」。

## 红线

- **先核对持久盘挂载**：共享盘（如 `/data`）按主机清单的 `data_root` 和 `shared` 使用；容器本地盘重启/续租时重置。项目文件放 `projects/<项目>/`；`envs/`、`datasets/`、`weights/` 共享且只读引用、不另存副本。文件放置规范见 [lists.md](lists.md)「文件放哪」。
- **不扫盘**：禁止跑 du、find 遍历共享盘（抢 NFS IO）。用量统一用 `labmon disk` 查看。预计往共享盘临时中转超过约 20 GiB 的，投前核对余量并配 `after=` 清理收尾行，见 [lists.md](lists.md)「大体量共享盘中转」。
- **ssh 不轮询与打包传输**：严禁定时 ssh 查状态；短时间频繁新建连接会被限流约 10 分钟。多文件一条连接 tar：上传 `tar czf - 文件… | ssh … "tar xzf - -C 目标"`，取回 `ssh … 'cd 目录 && tar cf - 文件' | tar xf -`。经 ssh 起后台进程：先 `cd`，再单独执行 `setsid nohup … > /dev/null 2>&1 < /dev/null &`。
- **禁止自己 SSH kill 正在跑的任务**：手动 SSH kill 容易漏杀 DataLoader/多卡子进程、误杀他人进程或保活，且缺审计与规范记账；确需中止卡死或跑偏的运行中任务时，一律改用 `labmon queue kill <主机|pool> <任务名> [--project <id>] [--requeue]`（详见「暂停与让路」）。
- **不绕过 labmon 调度与 CPU 记账**：严禁因排队或资源紧张绕过 labmon 直接 ssh/后台起训练或计算进程；**已在 labmon 接入的个人本机（macOS/Windows/Linux）或免 SSH 固定 Agent 服务器上跑正式实验/耗时训练/评测/批处理时，同样必须走 `labmon queue` 排队与 `labmon wait` 盯盘**（免代码同步，但保留资源记账、防卡顿软上限、历史估时、看板监控与通知；仅秒级短命令如单测、lint、快速调试可直接本地执行）。也严禁把耗核任务的清单写成 `cpus=0` 逃避 CPU 记账（`cpus=0` 仅限几乎不占核的轻量监督/等待脚本）；带 GPU 的主机会自动为 GPU 预留保底 CPU 核并将纯 CPU 任务自动封顶、降优先级，遇排队异常用 `labmon report` 上报。
- **GPU 保活不碰**：由 worker 与看板管理，严禁自行 `ka.sh start / stop` 或 kill 保活进程。
- **租期、续租、借卡、权重与优先由用户定**：续租由用户在看板操作或经管理员配置的两段式自动续租完成（验证码始终由人工输入）；实验会话不碰平台、不自行借卡、不改 `[sched]`。预备续租期间该主机暂停接新任务，续租完成解除预备后 `labmon wait` 会收到 `renew_ready:` 通知恢复排任务。
- **服务器重启即容器重启**：标了 `worker = "auto"` 的主机看板自动拉起 worker，中断任务重跑；未标的主机可运行 `labmon worker start <主机>`（本人名下个人/外租外部主机可直接用常规令牌自助启停，集群机/公共固定机需管理员令牌）。

## 这台机器第一次用 labmon

先查 `command -v labmon` 与 `labmon host list`（未配置退 2，未登录退 3），根据结果转告用户，会话不自行装证书或建账号：
- **无 labmon 命令**：请用户从看板「我的账号 → 命令行」下载并运行 `sh ~/Downloads/labmon-install.sh`（Python ≥ 3.11）。
- **连不上看板**：请用户参考 [README「安装」](../../README.md#安装) 与 [docs/deploy.md「看板服务的两个入口」](../../docs/deploy.md#看板服务的两个入口) 核对 `client.toml` 与证书。
- **未登录或令牌无效**：请用户执行 `labmon login`（或联系维护者获取账号）。

## 接入一个项目

**第 0 步：一次问清。** 先查 `labmon host list`（纯算力池用户可直接查到所属 `pool[:<id>]` 入口与展开后的个人受控目录 `user_root`）与 `labmon project init <主机|pool[:<id>]>`（无项目名时只建规范目录并列出共享资源）。在**一条消息**中向用户确认：
1. 看板标题与 id：推荐标题为项目名，id 为小写短名。
2. 用哪些主机：推荐全部自用主机（纯算力池用户用 `pool[:<id>]`）；是否借卡由用户定。
3. 截止与里程碑：换算为北京时间（AoE 换算：北京时间 = AoE + 20 小时）。
4. 本机取回路径：推荐项目内按日期新建目录。
5. 调度权重：推荐 1。
6. 共用环境：推荐 `envs/` 下最匹配的环境，均不匹配才在 `envs/` 下新建规范环境。
*显存、内存、时长、依赖、进度行、cpus、tag 等会话自行查定，不问用户。*

**接入步骤**：
1. `labmon project init <主机|pool[:<id>]> <项目>` 创建目录结构（纯算力池用户自动按池目录围栏建在个人受控目录 `user_root` 下，并列出共享盘共用 `envs/datasets/weights`）。
2. 项目根目录建 `monitor.toml`（参考 `examples/monitor.toml`）：最小写法仅需填写 `title`、`id` 与 `[[markers]]` 截止（北京时间）。**普通用户/纯算力池用户切勿填写 `[[hosts]]` 与 `[[queues]]`**（写 `[[hosts]]` 在 `project push` 时会因无权自定义主机报 403；看板会自动关联账号可用算力，车道由 `worker add` 自动生成），也不写 `out_dir`。
3. `labmon check -c monitor.toml` 校验，`labmon project push -c monitor.toml` 推送登记。项目页 `/p/<id>/` 供用户查看；会话统一通过命令查数据（[docs/api.md](../../docs/api.md)）。
4. **同步配置**：以看板登记版本为准。`labmon wait` 每轮自动双向同步；若遇 `sync_conflict:`，执行 `labmon project pull -c monitor.toml` 拉回后重新应用本地修改，wait 下一轮自动推送。

## 已接入项目体检

接手老项目时执行体检并以 `labmon check` 验证：
- 删已登记在 worker 里的 `[[queues]]` 与通配车道（趁空闲删，避免重置速度曲线），仅保留需特定 `label` 的车道。
- 删 `monitor.toml` 里过时的主机检查、旧保活段与已归还主机的 `[[hosts]]`。
- 清理项目 `AGENTS.md` 中过时的 `gpu_queue.sh`、轮询 ssh、自管保活等废弃描述，统一指引到本 skill。
- 确认缓存写入规范：数据集与结果放共享盘，可重算缓存写 `$LABMON_CACHE`。
- 确认截止在 `[[markers]]` 且为北京时间；确认各任务打规范进度行。

## 写清单要点

细则与命令见 [lists.md](lists.md)：
- 进度行：脚本必须输出随步骤推进的 `PROGRESS k/N`（有效步进 `k > 0`，只增不减，flush 到 stdout；严禁外层 shell 打 `0/1` / `1/1` 假壳，主流框架回调写法见 [lists.md](lists.md#进度行必须)）。
- 缓存：可重算缓存放 `$LABMON_CACHE` 并用 `needs=` 声明；中间产物及时清理。
- 长期清单：每台按资源类建立固定的长期清单；新建清单与 `.env`、调整 `par=N`、增删任务行及 `rebalance:` 挪行**一律走 `labmon queue new / par / add / rm / move`**（自动做语法/重名/成环与窗口死锁校验、权限隔离、防覆盖与远端 `flock` 原子替换，底层仍保留 `.txt` 为唯一真相源），不直接 SSH 手改队列 `.txt` / `.env`。
- 多机与并行：同一台上多任务并行用 `labmon queue par <主机|pool> <清单> <N>` 调整并行数，不拆清单；窗口占满、卡还有空时看板发 `par:` 提示，照它给的 N 调（[alerts.md](alerts.md#挪法建议)）；跨主机分流用 `labmon queue new ... --env-from` 新建登记并 `labmon queue move` 挪行；加车道前先跑 `labmon worker fit <主机> <目录> <清单> --list --project <id>` 评估分配；多机同步写 `gang=组名:人数`。
- 依赖：前后关系写 `after=` / `afterany=`，严禁在 GPU 命令里 sleep 轮询。
- 先训练后 CPU 汇总的一条命令不必为腾显存拆成两行：用卡的进程退出满 3 分钟、同类近几次都没再回卡时 worker 自动让出这条的显存；训练、评测交替用卡的同类会被认出来不让（[worker.md「准入」](../../docs/worker.md#准入)）。仅当后段需要独立重试，或 CPU 配额要另算时才拆成两行用 `after=` 串（[alerts.md](alerts.md) `cpu_high:`）。
- OOM 与旧峰值重置：worker 自动抬高估计，不改名、不换 tag、不拆清单；若代码修复内存/显存泄漏大幅瘦身后仍被旧历史尖峰或 OOM 下限卡住队首，用 `labmon worker reset-hist <主机|pool|all> --project <id> [--tag <tag>] [--name <任务名或前缀>]` 显式写入时间戳水印（不删 `usage.jsonl`，不影响公平份额与时长）。

## 跑和盯

1. 同步代码至服务器后，先用 `labmon host list --project <id>` 核对项目当前可用算力范围（静态自用/外部机、逻辑算力池 `pool:<id>` 与实时关联的借用机），再登记清单：`labmon worker add <主机或算力池> <目录> <清单> --project <id>`。
   - **项目可用算力硬约束**：若项目在看板配置了「可用算力」范围，`worker add` / `queue new` 会拒绝范围外的主机或算力池并给出明确提示；此时**不要绕开或自行改投**，请引导用户在看板项目「管理 → 主机与队列 → 可用算力」开启对应主机/算力池后再试。收到 `page:compute:` 唤醒消息时，运行 `labmon host list --project <id>` 重新核对可用范围。
2. 按 [sessions.md](sessions.md) 在会话后台挂起 `labmon wait -c monitor.toml`（等指定任务加 `--job <任务名>`）。
   - **严禁管道过滤**：不得写 `labmon wait ... 2>&1 | grep ...`，避免掩盖退出码或产生 SIGPIPE。
   - 收到退出信号后，按 [sessions.md「退出后做什么」](sessions.md#退出后做什么)分辨退出码（1 告警：**先重挂 wait，再逐条处理** [alerts.md](alerts.md)；0/4 任务结束；3 配置或会话冲突；5 客户端过期，自主 `labmon update`）。
3. 取回结果：实验完成后按约定的本机新目录 tar 回，不覆盖已有产物。

**状态与数据查看**：
- **综合状态**：`labmon status <项目>`（项目是位置参数，不是 `--project`，缺省取当前目录 `monitor.toml`；`host list`、`queue` 等才用 `--project <id>`）。查主机显存、GPU 保活状态、容器 CPU 记账、车道进度与预计结束时间、挪法建议、告警。
- **推演结束时间**：以 `labmon status` 和 `labmon worker status` 的系统推演为准，不自行拿 `est_min` 外推。
- **主机与卡**：`labmon host list [--project <id>]` 查看在用、借用及共用目录主机（带 `--project` 按项目可用算力范围过滤）；`labmon worker status <主机>` 查看具体队列与任务。
- **磁盘用量**：`labmon disk` 查看本项目共享盘、独立主机本地工作盘及可回收目录，以及各台临时缓存占用（查本人共享盘总占用用 `labmon disk --me`），不跑 du。清理自管缓存用 `labmon worker clean <主机> [--project <id>]`（默认 `--dry-run` 预览，加 `--yes` 才删，绝不触碰 `projects/` 产物）。
- **历史与事件**：`labmon records [--host <主机>]` 查看拉起、续租、失败及临时指令记录。
- **更新客户端**：`labmon update`。看板安装脚本装的原地更新；源码（git）安装会提示“仓库里的版本用 git 更新”并退出码 3，此时在源码仓用 git 更新，不算失败。

## 四类主机与独立主机规范

运行前先经 `labmon host list [--project <id>]` 确认目标主机归属哪一类；各类的目录、缓存与临时文件路径见 [lists.md「文件放哪」](lists.md#文件放哪)的对照表：

1. **自用集群机 / 共有算力池**（`standalone = false`）：共用 NFS 共享盘，代码与产物放 `projects/<项目>/`，只读共用 `envs/datasets/weights`；容器 `$LABMON_CACHE` 续租清空，下游务必写 `needs=`。
2. **个人常驻本机**（macOS / Windows / WSL2 / 个人 Linux，私有 Agent 或 SSH）：单人独占，可配 `cpu_quota` / `mem_quota_gb` / `vram_quota_gb` 防把本机拖卡；**免代码同步，但正式耗时实验仍须走 `labmon queue` 排队**。
3. **公共固定独立机**（管理员接入、配置 `users = [...]` 多人共用）：无集群共享盘，普通用户自动按账号隔离到自己的受控目录（`labmon project init <主机> <项目>` 自动建好）。
4. **外租短租机**（AutoDL / 云 GPU 等）与 **Colab 临时算力**：外租机到期前自动 `deadline` 保护并取回产物；Colab 无 SSH 与共享盘，走推模式与 Drive 两层存储（见「临时算力」与 [colab.md](colab.md)）。

独立主机（第 2–4 类，`standalone = true`，`labmon host list` 标「外部机」或「Agent」）细则如下：

### 1. 常驻本机 / 固定独立机（`platform_kind = "none"`：本机 Mac / WSL2 / 固定 Agent 服务器）

长期在线、无租期到期销毁风险，重点是防卡顿与防开发仓污染：
- **双接入通道（SSH 与出站 Agent）**：
  - **入站 SSH（`transport = "ssh"`）**：可用 `labmon host add <id> --ssh user@host` / `edit` / `test` / `key` / `rm` 协助用户管理外部主机；**只走零私钥上传路线**（看板生成专用 Ed25519 公钥与一行 `authorized_keys` 授权命令，由用户确认粘贴到目标机）。**严禁读取或上传用户本机 `~/.ssh/id_*` 个人私钥**。
  - **出站 HTTPS Agent（`transport = "agent"`，免开 SSH / 穿透 NAT）**：适合个人本机（macOS / Windows / Linux）与无入站 SSH 的实验室固定服务器。通过 `labmon host add <id> --transport agent` 或网页「管理 → 外部主机」获取绑定该主机的一次性受限令牌（`lma_...`）与一键常驻安装命令（客户端 `labmon_agent.py` 零第三方依赖，仅执行白名单队列/worker/受限日志动作，绝不开放任意远程 shell；Linux 安装自动尝试 `loginctl enable-linger` 保障无人登录开机自启，失败打印提示；轮换令牌用 `labmon host token <id> --rotate`）。查看免 SSH 主机的任务日志尾部用 `labmon queue log <主机> <清单> <任务名> --project <id>`。
  - **公共固定机 vs 私人个人机（含主动共享）**：管理员接入的公共固定机（`owner` 留空）可配 `users = [...]`（及可选 `user_root_prefix`）供多人共享并纳入项目「可用算力范围」；普通用户或管理员接入的个人独立主机默认严格私有、未共享时他人不可见，机主可通过看板「共享给…」或 `labmon host edit <id> --users <账号,...>`（传 `""` 清空）主动共享给指定成员（含管理员）。个人共享机上被共享成员受目录围栏隔离（不豁免管理员）、零主机管理权，且**机主本人项目享有非抢占优先**（有空资源时优先放行，绝不强停他人已在跑任务）；撤回共享默认温和收尾（立刻停放新任务、在跑自然跑完并通知受影响项目），需立即停止被撤回账号在本机的在跑任务时显式加 `--stop-revoked`。
  - **防卡顿资源上限**：个人电脑可在主机配置或 `labmon host edit <id> --cpu-quota <核> --mem-quota <GiB> --vram-quota <GiB>` 设定给 labmon 使用的 CPU/内存/单卡显存软上限，免重启实时生效，避免跑实验把本机拖卡。
- **防开发仓污染与个人本机原地直跑**：独立主机默认要求先跑 `labmon project init <主机> <项目>` 建隔离目录（私有/外租机落 `<data_root>/projects/<项目>/`，公共固定机普通用户自动落 `<data_root>/users/<账号>/projects/<项目>/`），默认拦截边界外目录；**若用户的私有个人本机（macOS / Windows / Linux）希望零拷贝原地直跑当前开发目录**，可经 `labmon host edit <主机> --allow-outside-root` 或网页外部主机抽屉「高级选项」开启 `allow_outside_root`（公共多人共享主机默认关闭且仅管理员可配，仍禁止敏感系统目录）。开启后用 `labmon queue new <主机> <清单>.txt --project <项目> --root <原地目录>` 创建清单时，labmon 会自动将 `.env` 中的 `QUEUE_STATE` 与 `QUEUE_LOGS` 外置到 `<data_root>/runs/<项目>/<slug>/{state,logs}`，既免拷贝代码又不写脏 Git 工作区：
  - **大数据集与权重**：统一放 `<data_root>/{datasets,weights}`，项目目录内**只读软链接**引用，不重复拷贝；
  - **环境速装**：优先复用 `envs/` 已有环境，新建首选 `uv venv` + `uv pip install`，缓存目录指向本机缓存，细则见 [lists.md「文件放哪」](lists.md#文件放哪)；
  - **产物与日志**：实验输出统一落项目隔离目录下的 `runs/` 与 `logs/`，不写回源码仓。
- **跨 OS 差异注意**：
  - **本机 Mac（APFS / Apple Silicon MPS）**：在 `code/` 用 `git worktree add --detach` 或 APFS 零拷贝 `cp -cR` 隔离运行副本；macOS worker 自动走轻量 POSIX 采集并**默认留 2 核给桌面**（可用 `cpu_quota` 调整）；Apple Silicon 暴露单逻辑 MPS 卡（默认单卡互斥、统一内存保守估算，可经 `mps_vram_gb` 覆盖），放行时导出 **`CUDA_VISIBLE_DEVICES=""`** 与 **`LABMON_ACCEL=mps`**（纯 CPU 导出 `LABMON_ACCEL=cpu`，CUDA 导出 `LABMON_ACCEL=cuda`），脚本应优先按 `$LABMON_ACCEL` 选择设备；Intel Mac 无 GPU 时仅支持 `gpus=0` 纯 CPU 任务；
  - **原生 Windows（Agent，`os = windows`）**：已接入原生 Windows Agent 的主机**一律直接在原生 Windows PowerShell 下经 `labmon queue` 跑实验，严禁实验会话擅自切进 WSL2 或经 `wsl` 命令绕开原生 Windows worker 跑实验**（仅当主机本身就是显式接入的 WSL2 主机时才走 WSL2 流程）。队列命令默认由 PowerShell 执行（`LABMON_WIN_SHELL=cmd` 可切 `cmd.exe`），引用变量用 `$env:PY`（不用 bash 语法如 `VAR=1 cmd`、`[[ -f ... ]]`）；盘符路径如 `D:/work/...` 自动归一化。原生 Windows 下在 Python 脚本中经 `subprocess` 调用 `labmon` 时，若直接传 `["labmon", ...]` 可能因未解析 `.exe`/`.cmd` 扩展名报 `FileNotFoundError`，应先用 `shutil.which("labmon")` 解析可执行路径，或直接在 PowerShell / 终端中调用 `labmon`（`labmon wait` 仍须独立终端启动，见 [sessions.md](sessions.md)）；
  - **WSL2**：`data_root` 必须落在 Linux ext4（如 `~/.local/share/labmon/work`），禁止放 `/mnt/c` 等 Windows 9p 盘（IO 极慢且锁语义不完整）；当 Windows 宿主机在用 GPU 时，worker 通过 `unacct_vram` 识别外部占卡并**默认整卡暂停放新任务**（属正常让路，不报异常、不唤醒 `labmon wait`），释放后自动恢复；确需按剩余显存共享时开 `allow_shared_gpu = true`（`labmon host edit <id> --allow-shared-gpu`）；
  - **固定 Linux 服务器**：Agent 安装走 `systemd --user` 并尝试开启 `linger`，确保机器重启无人登录也能自动拉起。

### 2. 外租短租机（`platform_kind = "other"`，配置 `lease_until`）

按小时/按天租用的外部算力机，到期后会被外平台强制销毁，**绝不可当作常驻本机长期存放唯一产物**：
- **自动租期截止保护（`deadline`）**：配置 `lease_until` 后，看板自动经 `sched.json` 下发提前 15 分钟的安全缓冲截止（`target="lease"`，若管理员另设了更早的 `deadline` 则以更早者为准）。为让准入保护精准拦住跑不完的长任务，**短租机上的长任务务必在清单中标注 `est_min=`**（跨机有历史时也会自动复用 `hist_shared.json` 估时）；进入到期前 15 分钟缓冲期后 worker 不再放行任何新任务。外平台续租后及时用 `labmon host edit <id> --until "..."` 更新到期时刻，下一轮自动同步生效。
- **到期前产物回传与核对（必做）**：在距 `lease_until` 足够宽裕的时间窗口内（或在最后一批任务完成时），将 `<data_root>/projects/<项目>/runs/`、关键 checkpoint 与 `logs/` 打包回传到本机或持久存储，**逐项核对文件数、体积或关键指标文件完整**，确认无唯一副本留在短租机盘上。
- **退租清理流程**：
  1. 确认所有在跑任务已收尾、待跑任务已改排到其他主机，执行 `labmon worker rm <主机> <清单>` 撤除队列登记；
  2. 确认产物已回传核对无误后，通知用户在外平台释放实例，并在看板执行 `labmon host return <主机>`（或 `labmon host rm <主机>`）避免退租后反复离线告警。

### 3. 独立主机通用约束（空间与跨机）
- **空间防爆与清理**：独立主机默认剩 `20 GiB` 预警、剩 `10 GiB` 触发 `disk_gate` 磁盘闸门（停止放新任务，不杀在跑任务，含 `+2 GiB` 滞回恢复）。查看占用与 14 天闲置可回收目录用 `labmon disk`；清自管缓存与已结束单格临时用 `labmon worker clean <主机> [--project <id>]`（默认预览，显式 `--yes` 才删）；`projects/` 下的旧产物由用户确认后手动删除。
- **跨机语义限制**：独立主机不支持跨主机 `after=` 依赖、`gang=` 多机成组、借用、算力池与跨盘「搬登记」；但看板会自动把同名项目的历史用量裁剪下发（`hist_shared.json`），新机首次即可复用估时与显存/内存估计。

## 暂停与让路

- 临时让路：`labmon pause <项目> [--until …] [--host …]`（`--now` 按登记的停法停下，重新排队不记失败；缺省停法等当前任务跑完，要马上停需先 `worker add … --stop term` 登记）。恢复用 `labmon resume <项目>`。
- 中止单个卡死/跑偏的运行中任务：`labmon queue kill <主机|pool> <任务名> [--project <id>] [--requeue]`（由 worker 核对实例 PID 与启动时刻后向整棵进程组先发 `SIGTERM`、宽限 10 秒未退再发 `SIGKILL`，绝不碰他人任务或 GPU 保活；默认记为「人工终止」写 `.failed` 避免死循环重拉，加 `--requeue` 按作废重排、不写 `.failed`）。**禁止自行 SSH `kill` / `pkill`。**
- 整条队列停：在状态目录建 `paused` 文件（写入原因），删掉即恢复。
- 任务间等待外部条件：在清单中使用规范命名的占位任务（见 [lists.md](lists.md)「占位任务」）。

## 借来的主机

借用及期限由用户在看板决定，会话不自行借卡（[docs/fleet.md「借用」](../../docs/fleet.md#借用)）。
- 借到后 wait 报 `borrow:<id>:<时刻>`。往借来主机登记清单为**搬迁操作**；若需两边同时跑，需建新清单文件登记。
- 和开了共享队列的算力池在同一共享盘上时，借用项目的共享清单由借来的主机自动逐行认领，不挪行、不另建清单；要还了起它不再领，剩下的池接着领（见下文「交给算力池」的共享队列一条）。
- 约定到期前跑不完的任务不放行，到点不杀正在跑的任务、跑完自动归还。
- 遇 `borrow_due:` 停止追加任务；`borrow_cut:` 等告警处置见 [alerts.md](alerts.md)。
- 对方保活与看门狗由 worker 处理，严禁自行停启对方保活或加锁。

## 交给算力池

用户授权且为共有算力池成员时，统一经池入口提交：`labmon worker add pool <目录> <清单> --project <id>`（多池时用 `pool:<id>`；单池时 `pool` 自动指向该池），由看板按人公平份额即时落机与空闲窃取（[docs/fleet.md「算力池」](../../docs/fleet.md#算力池)）。
池有两种调度方式，看板 `pool` 类提示和 `labmon worker status pool[:<id>]` 的「调度方式」一行都会写；先看是哪种，再往下读对应一条：

| | 池开了共享队列 | 池没开共享队列 |
|---|---|---|
| 清单 | 一条共享清单，池内各台逐行认领，不整条落一台 | 整条清单按人公平份额落到某台，空闲时被窃取 |
| 并行 | `par=N` 是全池合计同时跑几行，要多跑就调 `labmon queue par`，不照 `fit --list` 拆 | 按 `fit --list` 评估各机可开车道数 |
| 拆清单 | 不拆，不会出拆分建议 | 单条长清单已在某机开跑而同池有空闲机时，按 `rebalance:` 建议拆出队尾 |

- **池开了共享队列时**：清单照样经 `pool[:<id>]` 提交，要在池里跑的行都写进这条共享清单（`labmon queue add pool[:<id>] …`），不为池内某几台手动拆清单、开车道。行序只是领取先后，`par>1` 时要严格先后的写 `after=`。看到“待核验”（`verify:` 提示：上次中断、结果未知）先核对那一行的输出，要重跑再 `labmon queue retry pool[:<id>] <清单> --project <id> --job <名>`；认领它的主机失联、行被冻结的，确认那台确实不在跑后才加 `--force` 收回（[docs/worker.md「共享队列」](../../docs/worker.md#共享队列)）。
  - 同一共享盘上借来的卡：借用项目的共享清单由它和池内各台一起逐行认领（`par` 是全部认领者合计），会话不挪行、不为它另建清单；对方用回、约定前跑不完的行它不领，留给池；要还了起它只把在跑的跑完，剩下的池接着领（[docs/worker.md「共享队列」](../../docs/worker.md#共享队列)）。共享清单的行不出挪法建议，也不按名字手动拆。
- **池没开共享队列时**：交付后照常挂 `labmon wait`，池内未开跑清单的自动落机、窃取与撤离不打扰会话；若单条长清单已在某机开跑而同池仍有空闲机，看板会发出指向 `pool[:<id>]` 的 `rebalance:` 拆分建议，按建议执行 `labmon queue new pool[:<id>] <新清单.txt> --env-from <原清单> --project <id>` + `labmon queue move --from pool[:<id>]:<原清单> --to pool[:<id>]:<新清单.txt>` 将未跑队尾拆出即可由池自动落机；若全池放不下（`pool_wait:...:nofit`）或等待超 2 小时（`pool_wait:`），有自用主机可按需转回，无自用主机则按下面纯算力池流程第 5 步核对并调整。
- **纯算力池普通用户（无直分单机）完整流程**：
  1. `labmon host list` 查看所属算力池入口（`pool` / `pool:<id>`）与展开后的个人受控目录 `user_root`；
  2. `labmon project init pool[:<id>] <项目名>` 自动在池目录围栏下建好规范目录并列出共享盘共用 `envs/datasets/weights`；
  3. 项目根目录 `monitor.toml` 仅写 `id`、`title`（及可选 `[[markers]]`），**不要写 `[[hosts]]` 与 `[[queues]]`**，执行 `labmon check` 与 `labmon project push` 完成登记；
  4. 上传代码、配置环境与拉回结果经管理员提供的同共享盘入口机 SSH（地址向用户要，用户只给地址、私钥不经手；打包传输、绝不直跑训练）；其余建队列、调并行、加删挪行、查看日志与清理缓存全走 `pool[:<id>]`（如 `labmon queue new/add/rm/move/log pool[:<id>] ...`、`labmon worker clean pool[:<id>]`）；
  5. 遇 `pool_wait:` 且名下无自用主机时，先跑 `labmon worker status pool[:<id>]` 与 `labmon worker fit pool[:<id>] <目录> <清单> --list --project <id>` 核对硬件/资源需求，按需调低资源配置、拆分任务或联系管理员。
- 池内禁止 `--gpus` 与成组起跑 `gang=`（默认 `--stop boundary` 与占位任务 `hold_*` 均可入池）；代码与数据须放在该池共用的共享盘。
- 独占共有池（缺省 `exclusive = true`）禁止直接对池内单台主机执行 `worker add`；池状态用 `labmon worker status pool[:<id>]`、`labmon worker fit pool[:<id>] <目录> <清单> --list --project <id>` 与 `labmon host list` 查看。池内清单的新建、调并行度与增删挪行一律走 `labmon queue ls / new / par / add / rm / move`（独占池目标一律写 `pool` / `pool:<id>`），不直接手改 `.txt` / `.env`。
- 撤回用 `labmon worker rm pool[:<id>] <目录> <清单>`；转回自用主机直接在自用主机 `worker add`。

## 临时算力（Colab 等无共享盘主机）

Google Colab 等无 SSH 入口、无实验室共享盘的短生命周期 GPU / TPU 实例，首选官方 `google-colab-cli` 无头工作流并走推模式监控上报（浏览器 Notebook 退为兜底）。流程与目录规范全在 [colab.md](colab.md)，这里只留路由：
- **分流与开卡**：先核实验室队列，再分流；开卡前确认 `monitor.toml` 已 `labmon project push`、备好 `LABMON_URL`（`labmon url <proj>`）与 `LABMON_TOKEN`，用 `colab usage` + `labmon colab sync` 查余量（colab.md 步骤 1）。目标规格无货时按步骤 2 起本机后台静默轮询，**开抢前先问用户**是否允许阶梯降级或回退实验室队列；并发实例用独立 `--config <会话状态文件.json>` + `-s` 隔离（步骤 3）。
- **存储**：热数据与代码放 `/content/work/`；Drive 分常驻共享层与项目隔离层，严禁放 `.git/`、碎图目录、高频日志与令牌。多实例并发或跨 VM 续跑首选 `rclone` 免弹窗，`colab drivemount` 只给单台 VM 临时用，几小时内跑完的短任务可免 Drive（colab.md 步骤 4 与「长任务与大产物免交互同步」「大文件传输选型」）。
- **启动、保活与收尾（只用短 exec，不前台附着）**：本机 `labmon colab launch -s <会话> run|batch|attach …` 脱离 kernel 启动并核对心跳上线（没上线退出 3，按提示止损）；上线后后台跑它打出的 `labmon colab keepalive …` 与 `labmon wait --job`；内网看板用 `launch -- <命令>` 裸启动再接 `labmon colab relay`。末条必须带 `--unassign` 或 `release --unassign`，结束后 `labmon colab stop -s <会话>` 停实例并核对活跃数，防空烧（colab.md 步骤 5、6）。单路吃不满卡时同一实例用 `batch --par N` 多路并行、全部跑完才释放，不拆假 `host_id`（colab.md「同一实例多路并行」）。
- **断连与告警**：`ephemeral_down:` 按 `artifact_dir` 在新实例 `--resume` 续跑；`ephemeral_dup:` 立刻停掉重复实例；`ephemeral_disk_low:` 定向清理 Drive 旧 `runs/`，严禁对 Drive 跑 `du` / `find`（[alerts.md](alerts.md)）。

## 主动通知用户

仅在遇到**必须由用户亲自操作或拍板的真阻塞**时，才调用 `labmon notify send` 向用户手机推送短消息（默认关闭，由用户在看板「我的账号 → 推送」按项目与时段白名单开启，[docs/api.md](../../docs/api.md)）：
```bash
labmon notify send "一句话说明阻塞原因与需要用户做的事" [--project <id>] [--title "简短标题"]
```
- **允许调用的场景**：需要用户登录/输入验证码/授权、需要用户拍板关键实验方向或资源变更（如扩算力范围、借卡、续租、删大文件）、全部关键路径受阻无法继续推进且 `labmon wait` 常规告警不会覆盖的事项。
- **严禁调用的场景**：常规进度播报、单次可自愈的瞬时错误或重试、`labmon wait` 已覆盖的系统告警（如主机掉线、租期、磁盘告警，看板已按系统规则推送）、反复催促同一事项。
- **被策略拦截或限流时绝不重试**：若返回 `已按规则拦截（未发送）`（用户未开启、项目不在白名单或当前不在允许时段）或限流提示（同项目 10 分钟冷却 1 条，单账号 24 小时上限 30/100 条），直接按正常流程在对话中说明并继续等待或推进其他工作，**禁止循环重试或换项目名绕开**。

## 主动提报 labmon 问题与改进建议

遇到以下两类情况，**发现即直接执行 `labmon report` 提交，无需等用户提醒或请示**，顺手把返回的编号带给用户即可（可选 `--kind bug|friction|idea` 标明故障 / 摩擦 / 建议，缺省留空）：
- 调度、推演、告警或命令异常（`--kind bug`）；
- 使用摩擦、功能缺失或 skill 文档缺漏（`--kind friction` 或 `--kind idea`）。

```bash
labmon report "一句话现象或建议" --kind bug --host "主机 id" --at "11-13 14:30" --evidence "实际与预期、对实验的影响、日志片段"
```
项目缺省取当前目录 `monitor.toml`（亦可 `--project`）。脱敏后提交，不包含密码令牌；原因推测明确注明。提交后可在看板「记录 → 问题报告」查看本人报告与处置回执（已采纳 → 已修复 → 已部署 → 已完成）；修复部署上线后 `labmon wait` 会报一次，照常使用即可，不改动 labmon 代码，不通过改名或换 tag 绕开。

## 结束一个项目

项目结束执行 `labmon project archive <id>` 归档（撤销登记与指令，停止采集，保留数据）。恢复用 `labmon project restore <id>`（[docs/workbench.md「项目的归档与恢复」](../../docs/workbench.md#项目的归档与恢复)）。
