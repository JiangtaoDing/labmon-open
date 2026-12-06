# 在各客户端（Antigravity、Codex 与 Claude）中持续等实验

共用 [SKILL.md](SKILL.md) 的流程与规则。各客户端进程等待差异如下：

## Antigravity

1. 在项目目录执行 `labmon wait -c monitor.toml`（等指定任务加 `--job 名称`）。使用 `run_command` 工具运行，设置 `WaitMsBeforeAsync` 转为后台任务，保存任务 ID。
2. 命令在后台运行时，系统会在输出到达或进程退出时响应式唤醒（Reactive Wakeup），无需轮询；收到完成通知后读取输出与退出码处理。

## Codex

1. 在项目目录执行 `labmon wait -c monitor.toml`（等指定任务加 `--job 名称`）。使用 `exec_command`，保留返回的 `session_id`。
2. 命令运行期间，使用 `write_stdin` 向同一 session 发送空字符串等待输出（使用允许的较长等待时间，如 30–60 秒），长轮询同一进程，不新建进程、不 ssh 查状态。
3. 若被 `functions.exec` 包装：外层返回 cell ID 先用 `functions.wait` 取结果；内部命令返回 session ID 后再用 `write_stdin`。两种 ID 不混用。

## Claude Code

有后台命令与通知能力时，将 `labmon wait` 作为后台任务启动并保存任务 ID；收到完成通知后读取输出与退出码处理。

## 退出后做什么

- **退出码 1：新告警。** 逐条阅读输出。若包含 `archived` 说明项目已归档，结束监听即可。其余一般告警**先重新挂上同一 wait 命令（保留 `--job`），再逐条按 [alerts.md](alerts.md) 处理**（遇 `skill_updated` 则重读提示的章节）；`labmon wait` 按告警键去重、每条须当次闭环，细则见 [alerts.md 开头](alerts.md#告警逐条怎么办)。
- **退出码 0 / 4：所等任务结束。** 0 为全部成功，4 为失败或异常退出。检查日志与输出，任务等待到此结束。
- **退出码 3：配置、登录或冲突。** 提示已有其他会话持有 wait 时，本会话不再挂 wait（要看状态用 `labmon status`）；确认需接管时才使用 `labmon wait -c monitor.toml --take`。
- **退出码 5：客户端需更新。** 优先由实验会话直接自主执行 `labmon update`（通过看板安装脚本安装的客户端可直接原地更新）；更新成功后若提示 skill 变更则重读对应章节，并重新挂起 `labmon wait`。**源码（git）安装**的客户端 `labmon update` 只提示“仓库里的版本用 git 更新”并退出码 3，此时在源码仓用 git 更新；更新失败时再通知用户手动介入。平时运行任意 `labmon` 命令若在 stderr 收到版本或 skill 落后提示，也可在合适时机自主执行 `labmon update`。

> **严禁管道过滤**：不得将 `labmon wait`（含带 `--job`）输出通过管道重定向过滤（如 `2>&1 | grep ...`）。在无 `pipefail` 的环境中，管道命令退出码会掩盖真实退出码，且提前退出可能触发 SIGPIPE 异常中断。读取输出应直接读 stdout/stderr 或重定向到文件。

> **勿用非 shell 包装脚本嵌套启动**：不要通过 `python`/`node` 等非 shell 脚本（如 `subprocess.Popen`）嵌套拉起 `labmon wait`。未设置会话环境变量时，`labmon wait` 会取首个非 shell 祖先进程的 PID 与启动时刻作为会话标识；每次重挂新起包装进程会被看板误判为另一会话，返回退出码 3 拦截并推送 `wait_dup:` 告警。正确做法是直接以客户端后台命令独立运行 `labmon wait`（低频**会话/连接保活** `labmon colab keepalive` 等伴随进程另起独立后台任务）；确需脚本编排启动时，必须在同会话内透传固定的 `LABMON_SESSION` 环境变量。

- 一个项目仅由一个会话挂 `labmon wait`。有专职实验会话时由它独占 `wait` 并闭环常规告警；主会话（讨论、写作、审查）只用 `labmon status` 只读查看，不抢挂。交接时接管方带 `--take` 启动，接管成功后原会话再退出，避免空窗。
- 断网时 wait 会自动退避重试，连接恢复后报 `server_back`；失联满 1 小时报 `server_unreachable` 退出，此时通知用户并重新挂起。

## 压缩、续接与交接

在交接记录中记录项目目录、等待命令（含 `--job` 参数）、未处理事件及任务 ID。续接时先核对后台进程有效性，避免双重监听；通过 `labmon status` 和 `labmon check` 补充查看交接期间的状态变更。
