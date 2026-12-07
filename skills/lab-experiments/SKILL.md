---
name: lab-experiments
description: 本机所有科研项目在已接入 labmon 的算力（含实验室共享盘主机、共有算力池、独立 SSH/出站 Agent 主机、个人本机及 Colab 临时实例）上跑正式实验的统一做法：用 labmon 接入项目（先一次问清用户）、体检已接入的项目、写任务清单排队、暂停与插队、持续运行 labmon wait 盯看板和告警、等任务跑完、取回结果。凡是要在已接入 labmon 的远端服务器或本机上跑正式实验/耗时训练/评测/批处理，续跑、暂停、终止实验，看有哪些卡与主机、GPU 与队列状态、磁盘用量，回答实验何时跑完，或处理 labmon 告警时先读它。秒级短命令（单测、lint、快速调试）可直接本地运行；不用于已有独立远端管理工具的项目和一般服务器管理。
---

# 实验室算力统一实验规范

工具是 labmon，shell 里直接敲 `labmon`（`~/.config/labmon/client.toml` 指定看板地址）。项目自己的 `AGENTS.md` 比这里优先。
原则是**快**：不加快照哈希、逐次确认等流程，只守下面会真出事的规则。细则在同目录：清单与目录 [lists.md](lists.md)，告警逐条处置 [alerts.md](alerts.md)，各客户端如何挂 `labmon wait` [sessions.md](sessions.md)，Colab 临时实例与 Drive 独有差异 [colab.md](colab.md)。

> **两种保活严格区分（不混称）**：
> - **GPU 空载保活**：集群平台防空闲回收的 CUDA 空载占位（由 worker 与 `ka.sh` 自动管，实验会话绝不碰）；
> - **会话/连接保活**：Colab 脱离 kernel 运行后本机后台 `labmon colab keepalive` 定时发短 exec 防 kernel 闲置回收实例。

## 红线

- **正式实验一律经 labmon 排队**：耗时训练、评测、批处理一律走 `labmon queue`（或 Colab 的 `labmon colab launch worker`）排队、`labmon wait` 盯，个人本机与免 SSH 固定机同样如此。只有秒级短命令（单测、lint、快速调试）可直接本地跑。排队/调度/告警异常不私自绕开；若遇工具缺陷或被迫手动绕过，处置完当次顺手补报 `labmon report`（见「主动提报」）。
- **不逃 CPU 记账**：耗核任务不写 `cpus=0`（只给几乎不占核的监督/等待脚本）。代码按 `$LABMON_CPUS` 限制线程与多进程数，带 GPU 主机自动预留保底核，纯 CPU 任务自动封顶、降优先级。
- **不 SSH kill 任务、不碰 GPU 空载保活**：中止卡死或跑偏的在跑任务只用 `labmon queue kill`；绝不自行 `ka.sh start/stop` 或 kill **GPU 空载保活**进程，由 worker 与看板管。
- **不手改队列文件**：新建清单与 `.env`、调 `par`、增删行、重跑失败一律走 `labmon queue new / par / add / rm / retry`，不 SSH 改 `.txt` / `.env`，不手删 `.failed`（[lists.md「命令」](lists.md#命令)；`queue move` 与手动 `worker add` 归入进阶/附录）。
- **不绕开估计与告警**：被 OOM、旧峰值或告警挡住时，不改任务名、不换 tag、不拆清单绕开，按 [alerts.md](alerts.md) 处理（确实代码瘦身后用 `labmon worker reset-hist` 写水印）。
- **进度行要真**：每个任务打印随真实步数推进的 `PROGRESS k/N`（`k > 0` 才算有效进度），严禁外层 shell 打 `0/1`、`1/1` 假壳（[lists.md「进度行」](lists.md#进度行必须)）。
- **一个项目只一个会话挂 `labmon wait`**，不经管道过滤输出（不写 `2>&1 | grep`），挂法与退出码见 [sessions.md](sessions.md)。
- **优先用 `$LABMON_PROJ` 与 `$LABMON_SHARED`**，不扫共享盘或 Drive（严禁 `du`/`find`，用量看 `labmon disk`），不轮询 SSH，多文件传输打包 tar（经 Drive 中转打单包）。
- **平台、租期、借卡、权重与优先由用户定**：会话不碰平台、不自行借卡、不改 `[sched]`。重启即容器重置：标了 `worker = "auto"` 的由看板自动拉起，否则 `labmon worker start <主机>`。
- **要用户亲手做的事同时推送**：登录、开工前一次问清、降级确认、Drive/rclone 授权等，对话里说的同时发 `labmon notify send`（「主动通知用户」）；首次接入尚未建立并登记 `monitor.toml` 前免发，项目登记后再按需推送。

## 首次使用与接入项目

先查 `command -v labmon`（Windows PowerShell 用 `Get-Command labmon`）与 `labmon host list`（未配置退 2，未登录退 3），缺命令请用户从看板「我的 → 账号与安装」运行安装脚本（Python ≥ 3.11），连不上核对 `client.toml` 与证书，未登录请用户 `labmon login`。

**第 0 步：一次问清。** 先跑 `labmon host list` 与 `labmon project init <算力>`（不带项目名时只列出共享资源），在**一条消息**里向用户确认（若当前客户端提供可点击选择题工具，如 Antigravity 的 `ask_question`、Claude Code 的 `AskUserQuestion`、Codex 的 `request_user_input`，直接调用该工具弹出选项让用户点选并将推荐项放第一位，避免只发大段纯文本问题列表；无此类 GUI 工具如纯终端 Gemini CLI 时，再退回简短编号文字提问）：
1. 看板标题与 id（推荐标题为项目名，id 为小写短名）；
2. 用哪些算力（参考 `labmon host list` 单表，借卡与否由用户定）；
3. 截止与里程碑（换算北京时间 = AoE + 20h）；
4. 本机取回路径（推荐项目内按日期建目录）；
5. 调度权重（推荐 1）与共用环境（优先复用 `envs/` 已有环境）。
*显存、内存、时长、依赖、进度行、cpus、tag 等由会话自己定，不问用户。*

**接入步骤**：
1. `labmon project init <主机|pool[:<id>]> <项目>` 建规范目录并列出可共用的 `envs/datasets/weights`。
2. 项目根目录建 `monitor.toml`（参考 `examples/monitor.toml`）：普通用户 5 行最小模板如下，不写 `out_dir`、**不写 `[[hosts]]`、`[[queues]]`**（写了 `project push` 会 403；车道由 `queue new` 自动生成）：
   ```toml
   id = "my-proj"
   title = "项目名称"
   [[markers]]
   label = "阶段截止"
   date = "2026-12-20 20:00"   # 北京时间
   ```
3. `labmon check -c monitor.toml` 校验，`labmon project push -c monitor.toml` 登记。配置以看板登记版为准，`labmon wait` 每轮自动双向同步（遇 `sync_conflict:` 先 `labmon project pull` 合并）。
4. 建首条队列并跑 10 秒 `gpus=0` 冒烟验证（`project init` 规范目录已存在且无歧义时可省略 `--root`）：
   ```bash
   labmon queue new <pool[:<id>]|主机> jobs.txt --root <项目目录> --project <id>
   labmon queue add <pool[:<id>]|主机> jobs.txt --project <id> --line 'smoke | python3 -c "import time; print(\"PROGRESS 1/2\", flush=True); time.sleep(2); print(\"PROGRESS 2/2\", flush=True)"  # gpus=0 est_min=1'
   ```

**已接入老项目体检**：接手时清理已登记进 worker 的 `[[queues]]`、过时主机检查、旧 **GPU 空载保活**段与已归还 `[[hosts]]`；清理项目 `AGENTS.md` 中的旧脚本与轮询说法；确认缓存走 `$LABMON_CACHE`、截止为北京时间、任务打真实 `PROGRESS k/N`，再用 `labmon check` 核验。

## 一套统一实验流程

所有算力共享同一套工作流；仅在 `labmon host list` 的「标签」列出现特定标签时，按下一节对照表多做一步：

1. **看可用算力**：运行 `labmon host list [--project <id>]`，在一张表（`算力 | 状态 | 卡 | 标签`）中查看全部常驻机、共有算力池 `pool:<id>`、个人/借用/独立机与当前在线临时实例。项目在看板配了「可用算力」时该范围是硬约束，范围外提交会被拒；收到 `page:compute:` 后重跑核对。
2. **写清单与脚本**：
   - **统一只读环境变量**：所有统一 worker 执行端（共享盘主机、本机盘独立机、Colab `launch worker` 临时实例）启动任务时统一注入 `$LABMON_PROJ`（当前任务的项目工作目录绝对路径）与 `$LABMON_SHARED`（共享盘根或 Colab `--drive-root` 绝对路径；无共享盘时为 `""`）。脚本优先用 `$LABMON_PROJ` 与 `${LABMON_SHARED:-$LABMON_PROJ}`，不按主机品种硬编码绝对路径。
   - **共享清单天然跨容器盘（本地依赖必加守卫）**：提交到共享清单（`pool[:<id>]` / `domain`）时，相邻任务可能被不同物理机认领。凡依赖容器本地盘文件或跨任务复用的本地缓存，**务必在行尾声明 `needs=<本地><共享盘主副本>` 或在命令开头加 `[ -f 路径 ] || 重新生成` 自愈守卫**；强绑单机独有本地文件且不打算重算的任务直接挂单机清单，不进共享池。
   - **共享盘防 IO 抖动原则**：最终产物与日志落共享盘；高频随机读写、单任务临时和大数据集/权重预热优先落容器本地盘（`$LABMON_SCRATCH` / `$LABMON_CACHE` + `needs=` 复用），不把高吞吐随机读直接压在共享盘上。
   - **依赖与成组**：前后关系写 `after=` / `afterany=`（所有运行 worker 的主机含独立 SSH / Agent 与 Colab `launch worker` 均经看板中转支持跨主机 `after=`/`afterany=`，推模式临时实例可作上游）；多机 DDP 写 `gang=组名:人数`。
   - **默认共享清单自动认领**：同共享盘多机默认交给共享清单（`labmon queue new pool[:<id>] …` 或 `domain`）自动认领，同机/池内并发调 `labmon queue par <算力> <清单> <N>`（不拆清单）；加车道前先 `labmon worker fit <算力> <目录> <清单> --list --project <id>`。
   - 先训练后 CPU 汇总的一条命令不必为腾显存拆行（用卡进程退出满 3 分钟且同类不回卡时 worker 自动让出显存）。
3. **建队列与开跑**：代码同步后（打包 tar，不直跑），用 `labmon queue new <pool[:<id>]|domain|主机> <清单> --root <目录> --project <id>`（规范目录已由 `project init` 建好且无歧义时可省略 `--root`）受控新建并自动完成登记；增删行、调并发、重跑失败一律走 `labmon queue add / rm / par / retry`（`queue move` 插队重排/旧清单迁移与手动 `worker add` 见 [lists.md「进阶与附录」](lists.md#进阶与附录)）。
4. **挂 `labmon wait` 盯与处理告警**：按 [sessions.md](sessions.md) 后台挂 `labmon wait -c monitor.toml`（等指定任务加 `--job <名>`）。退出码 1 时**先重挂 wait 再逐条按 [alerts.md](alerts.md) 闭环处置**；退出码 0/4 结束；退出码 5 自主执行 `labmon update`（源码安装退 3 属正常，在源码仓 git 更新）。
5. **查状态、停与收尾**：
   - 综合状态与推演 ETA：`labmon status [项目]`（位置参数；不拿 `est_min` 自己外推）；单机/池详情：`labmon worker status <主机|pool[:<id>]>`；磁盘：`labmon disk [--me]`；清理自管缓存：`labmon worker clean <主机|pool[:<id>]> [--project <id>] [--yes]`；事件历史：`labmon records [--host <主机>]`。
   - 临时让路：`labmon pause <项目> [--until …] [--host …]` / `labmon resume <项目>`（`--now` 需先 `--stop term`）；中止单任务：`labmon queue kill <主机|pool> <任务名> [--project <id>] [--requeue]`；重置过时峰值：`labmon worker reset-hist <主机|pool|all> --project <id> (--tag … | --name … | --all-tags)`。
   - 完成后打包取回至约定的本机新目录（不覆盖已有产物）。

## 看到某个标签时多做一步

看 `labmon host list` 的「标签」列；没有对应标签就不用多做，只按上方统一流程执行：

| `labmon host list` 标签 | 多做一步 / 差异说明 |
|---|---|
| （无标签） | 默认共享盘常驻自用机，直接走统一流程；**GPU 空载保活**由 worker 自动管，实验会话不碰。 |
| `共有池·独占` / `共有池·开放` / `池·<名>` | 一律经 `pool[:<id>]` 登记与操作队列（独占池禁直投单台）；`par=N` 为全池合计；禁 `--gpus` 与 `gang=`；无直分单机时经入口机 SSH 传代码。 |
| `借自 <人>` / `借来` | 借还由用户在看板定；与共有算力池同共享盘且无特殊硬件/多卡要求时，**默认把任务统一投给 `pool[:<id>]` 并按 `fit` 调大 `par`，不要给借用机另建单机直投清单**（借用机会自动代领池清单，到期归还时未跑任务自动留池续跑、零搬迁成本）；仅当借用机不同共享盘、具备独有硬件（如更大显存）或需跑池不支持的 `gang=`/`--gpus` 时，才单独投给借用机（已有单机清单登记等于搬走）；对方 **GPU 空载保活**与看门狗由 worker 处理。 |
| `个人` / `个人·共享` | 仅机主及授权成员可用，机主非抢占优先；防本机卡顿可配 `--cpu-quota`/`--mem-quota`/`--vram-quota`；私有本机原地直跑需开 `--allow-outside-root`。 |
| `限时归还` / `外租限时` / `外租` | 长任务必写 `est_min=` 触发到期前截止准入；到期前提前回传并逐项核对产物；外平台续租后 `labmon host edit --until` 更新，退租先 `worker rm` 再 `host return`。 |
| `限时计费` | 按时/CU 计费且有 24h 参考上限；空转告警按 CU 速率收紧；最后一条带 `--unassign`（或 `--unassign-delay`），不用即 `labmon colab stop` 止损。 |
| `本机盘` | 独立工作盘，`$LABMON_SHARED=""`；先 `project init` 建隔离目录（WSL2 放 ext4 禁 `/mnt/c`）；经看板中转支持跨主机 `after=`/`afterany=`，不支持 `gang=`、`domain`、算力池与跨盘搬登记；遇 `disk_low:` 先 `worker clean`。 |
| `临时盘` | 实例释放即清空本地盘，重要产物须同步至 Drive / 云存储或在宽限期拉回（细则见 [colab.md](colab.md)）。 |
| `仅出站` | 经出站 HTTPS Agent 连看板，无入站 SSH；看日志用 `labmon queue log`，轮换令牌用 `labmon host token --rotate`；文件按该机现有入口或 rclone 进出。 |
| `推模式` | 兜底推模式（Notebook `track()` / `attach` / `relay`），无 worker、仅监控与远程停止；正式在 Colab 跑队列首选 `labmon colab launch worker`（接入统一 worker 与 `labmon queue`，后台跑 `labmon colab keepalive` 做**会话/连接保活**、结束 `labmon colab stop`，见 [colab.md](colab.md)）。 |
| `Windows` | 一律在原生 PowerShell 下经 `labmon queue` 跑，不擅自切 WSL2；Python `subprocess` 调 `labmon` 先 `shutil.which("labmon")`；PowerShell 5.1 不用 `&&`（见 [lists.md](lists.md#清单行)）。 |
| `Mac MPS` / `macOS` | 默认留 2 核给桌面；Apple Silicon 单卡互斥并导出 `LABMON_ACCEL=mps`；隔离代码副本可用 `git worktree add --detach` 或 `cp -cR`。 |
| `TPU` / `纯 CPU` | `纯 CPU` 仅跑 `gpus=0` 任务；`TPU` 按实例框架选设备，均遵守 `$LABMON_CPUS` 线程上限。 |

*新增外部机用 `labmon host add <id> --ssh user@host`（零私钥上传，只由用户授权看板专用公钥）或 `--transport agent`（免开 SSH）；不读取、不上传用户本机私钥。*

## 主动通知用户

只在**必须由用户亲自操作或拍板、不然推进不下去**时（登录、验证码、授权、降级确认、扩可用算力、借卡、续租、删大文件、关键路径全阻），发一条短消息（首次接入尚未建立并登记 `monitor.toml` 前免发，项目登记后再按需推送）：
```bash
labmon notify send "一句话说明阻塞原因与需要用户做的事" [--project <id>] [--title "简短标题"]
```
常规进度、瞬时错误与 `labmon wait` 已覆盖的系统告警不发；被拦或限流时不循环重试、不换项目名绕开。

## 主动提报 labmon 问题与改进建议

遇到调度/推演/告警/命令异常（`--kind bug`）或使用摩擦/文档缺漏（`--kind friction` / `--kind idea`），**发现即直接提报，不等请示**。
**能绕过去不等于不用报**：先按规范处置让实验继续跑，一旦靠手动补偿或变通绕过，当次务必顺手补报。
尤其留心 3 类易漏报隐性摩擦：① 告警误报或默认阈值失配；② 参数/子命令缺口致被迫手动拼装绕行；③ 文档/`--help` 与实测不一致：
```bash
labmon report "一句话现象或建议" --kind bug --host "主机 id" --at "11-13 14:30" --evidence "实际与预期、影响、脱敏日志片段"
```
脱敏提交，不含密码与令牌；原因推测注明是推测；不改 labmon 代码。

## 结束一个项目

项目结束执行 `labmon project archive <id>` 归档（撤销登记与指令、停止采集、保留数据）；恢复用 `labmon project restore <id>`。
