# Colab 临时实例独有差异与 Drive 规范

[SKILL.md](SKILL.md)「看到某个标签时多做一步」中 `推模式` / `临时盘` / `限时计费` 标签的展开。只写 **Colab 独有差异**；通用实验流程、进度行、环境变量 `$LABMON_PROJ` / `$LABMON_SHARED` 与告警处置见 [SKILL.md](SKILL.md)、[lists.md](lists.md)、[alerts.md](alerts.md)，接口字段见 [docs/api.md「推模式临时主机」](../../docs/api.md#推模式临时主机与个人-colab-额度213281)。

> **注意区分两种保活**：Colab 不使用集群 **GPU 空载保活**（`ka.sh`）。本文所说的 `labmon colab keepalive` 是**会话/连接保活**——每隔几分钟发一条短 exec 防止 Colab 判 kernel 闲置回收实例。

## Colab 独有红线

- **职责边界与凭据只在本机**：labmon 只收心跳、画时间线、唤醒 `labmon wait` 与展示个人 CU 摘要，不代抢卡、不管文件传输、不收 Google OAuth 凭据。`LABMON_TOKEN`、rclone OAuth token 只放本机 `chmod 600` 文件、运行期临时环境变量或 Colab Secrets，不写进仓库、`monitor.toml`、日志或 Drive。
- **开卡前已登记、降级先问用户**：开卡前先 `labmon project push` 并备好 `LABMON_TOKEN`；目标规格无货是否降级（如 `A100` → `L4`）或回退实验室队列，先问用户并同步发 `labmon notify send`。
- **只用短 exec，不空烧 CU**：统一走 `labmon colab launch / keepalive / relay / stop`（短超时 exec），不用 `colab exec --timeout 0` 长连接。每台最后一条任务带 `--unassign`（短跑带 `--unassign-delay`）；跑完、放弃或启动失败立刻 `labmon colab stop -s <会话>`；后台抢卡进程每会话最多一个，不用即停。
- **Drive 两层存储与单包中转**：训练读写在容器热盘 `/content/work/`；Drive 只放打包的数据集、权重、checkpoint 与最终产物，不放 `.git/`、碎文件与高频日志，不直接 mmap Drive FUSE 权重，不对 Drive 跑 `du` / `find`；多个小文件一律打单 `.tar` 经 Drive 中转。

## 1. 无头 CLI 工作流（`google-colab-cli`）

首选官方 `google-colab-cli`（`colab` 命令）无头操作，浏览器 Notebook 只作兜底（[附录 B](#附录-b浏览器-notebook-兜底接入)）：

1. **查 CU / Drive 额度与抢卡**：
   - 运行 `labmon colab sync`（本机调 `colab usage`，配了 rclone 时顺带同步 Drive 额度），再看 `labmon status` 的「Colab 额度」段规划。
   - 目标规格无货时，可在本机起单个独立后台 Python 探测进程，固定每 30 秒先查 `colab usage`（`Active assignments = 0` 才试）再带超时跑 `colab new`；无货静默，分配成功打印 `ALLOCATED` 立即退出。用户取消或会话结束前必须终止该进程。
2. **多实例并发三层隔离**：同时开多台时，各自用独立的 `--config <会话状态文件.json>` + `-s <session>`、独立的 `--host-id`（单项目最多 5 台同时在线）、独立的 `--job` 与 `--artifact-dir`。同一实例吃不满卡用 `batch --par N`，不拆假 `host_id`；见 `ephemeral_dup:` 立刻停多余实例。
3. **存储选型与落盘提示**：
   - 看板与 CLI 会按 `--artifact-dir` 自动标注产物落盘位置：**Google Drive（实例释放后保留）** vs **容器本地盘（实例销毁即丢失）**。

   | 场景 | 存储方式 | `--drive-root` | 释放方式 |
   |---|---|---|---|
   | 几小时内短跑、不跨 VM 续跑 | 仅热盘 `/content/work/`（0 弹窗） | 不写 | `--unassign-delay 300`，宽限期内 `colab download` 拉回后 `colab stop` |
   | 多实例并发、跨 VM 续跑、高价卡大产物 | **首选** rclone 运行期环境变量注入（0 弹窗） | 不写 | 结束后 `rclone copy` 回传再 `--unassign` |
   | 单台 VM 临时挂载 Drive | `colab drivemount` 挂 `/content/drive/MyDrive`（每台新 VM 需重新确认一次） | `/content/drive/MyDrive/labmon` | `--unassign` |

   - 传了 `--drive-root` 时，`labmon_ephemeral.py` 启动前核对挂载点确为非根文件系统，未挂上则退出码 2 拒绝启动。
4. **启动、会话/连接保活与盯**：
   ```bash
   # 启动单任务（自动注入只读 $LABMON_PROJ 与 $LABMON_SHARED；支持 batch --jobs / --par N 与 attach）
   labmon colab launch -s session-1 --cwd /content/work run \
     --project proj-a --host-id colab-l4-01 --job exp1_s0 --est 90 \
     --drive-root /content/drive/MyDrive/labmon \
     --artifact-dir /content/drive/MyDrive/labmon/projects/proj-a/runs/exp1_s0 \
     --unassign \
     -- bash -c 'python3 "$LABMON_PROJ/src/train.py" --out "${LABMON_SHARED:-$LABMON_PROJ}/projects/proj-a/runs/exp1_s0" --resume'

   # 上线后独立放后台两条（不嵌套）：会话/连接保活 + wait
   labmon colab keepalive -s session-1 --pid <launch 打出的 PID> --project proj-a --host-id colab-l4-01
   labmon wait --project proj-a --job exp1_s0
   ```
   - **为什么必须跑会话/连接保活**：脱离 kernel 启动后若约 20 分钟无 `colab exec`，即使 GPU 满载 Colab 仍会判 kernel 闲置回收。`labmon colab keepalive` 默认每 5 分钟发一次短 exec 保活并每 15 分钟顺带 `labmon colab sync`，远端进程结束即退出 0；任务结束或 `wait` 返回后确认其已退出。
   - **常用参数与模式**：
     - 准备阶段传 `--phase staging`（或日志打 `PHASE staging` / `PHASE running`）暂停 `noprogress` 与 ETA（间歇用卡不要反复切 staging）；
     - 高抢卡成本实例加 `--fail-grace 900`（失败热停保修：保留热盘 15 分钟供原地修 bug 重跑，正常完成走 `--unassign` / `--unassign-delay`）；
     - 同实例跑多条：首选 `batch --jobs <清单> [--par N] [--continue-on-fail]`（与 worker 共用 `名称 | 命令 # est_min=...` 与 `# labmon: par=N` 语法，不解析 `after=`/`gang=`/`vram=`）；需跨进程交棒用 `--keep-vm --batch-total N`，末条加 `--unassign` 或执行 `release --unassign`；单实例最多 128 条不同任务；
     - 补挂已在跑进程：`labmon colab launch -s <会话> attach --pid <PID> --log /tmp/train.log ...`（自然退出一律报 `rc=0`，成败核产物/日志）；
     - 纯内网看板远端连不通时：用 `labmon colab launch -s <会话> -- <裸命令>` 启动后，本机后台跑 `labmon colab relay --pid <PID> --log /tmp/train.log ... --stop-vm`（中继自带短 exec，无需另跑 `keepalive`）。
5. **收尾、远程停机与清理**：
   - 24h 参考上限前（满 22h 报 `host_expiring:`）：确认 checkpoint 已原子同步至 Drive，循环内可调 `labmon_ephemeral.remaining_seconds(max_hours=24.0)` 提前换实例。
   - 推模式仅支持监控与远程停止（不支持 `worker` / `queue` / `pause` 命令）；网页「停止实例」在下次心跳（≤ 30s）触发 `SIGTERM` + 自动 `unassign()`。
   - **每次收尾必跑 `labmon colab stop -s <会话>`** 核对活跃数并同步看板；清理已结束记录（保留 30 天用量）用 `labmon colab cleanup <host_id> | --project <id> | --all`。
   - **故障排查（`wss://` 被代理拦截）**：`colab usage/new/stop` 正常但 `colab exec` 报 403/断连时，先立刻 `labmon colab stop` 止损，再换支持 WebSocket 转发的代理节点，或回退实验室队列 / 附录 B。

## 2. Drive 目录、单包中转与 rclone 免交互同步

- **Drive 规范目录（`labmon/`）**：共享只读层 `datasets/`（单包 `.tar`/`.parquet`）、`weights/`、`envs/`（wheel/脚本，不放解开的 venv）、`cache/`、`tmp-transfer/`（用完即删）；项目隔离层 `projects/<project_id>/runs/<job_id>/`（含原子替换的 `ckpt.pt`、`metrics.jsonl`、`DONE`）。拉公开数据/权重前先 `rclone lsf` 查重，公开资产在云端直下不绕本机。
- **Drive 单包中转**：Drive 按单文件限速（约 2–3 次/秒），多小文件按批次 `tar cf` 打一个包传 `tmp-transfer/<proj>/`，实例拉到 `/content/work/` 解包，算第 k 包时后台预取第 k+1 包，用完删本地解包目录并 `rclone deletefile` 删整包。
- **rclone 免交互注入（0 弹窗）**：本机 `rclone authorize "drive"` 拿到 token 存 `chmod 600` 文件；实例只在内存环境变量注入 `RCLONE_CONFIG_GDRIVE_TYPE=drive`、`RCLONE_CONFIG_GDRIVE_SCOPE=drive`、`RCLONE_CONFIG_GDRIVE_TOKEN='...'`（可选 `RCLONE_CONFIG_GDRIVE_ROOT_FOLDER_ID` 缩权；S3 对象存储同理用 `RCLONE_CONFIG_STORE_*`）。始终「热盘训练 + `rclone copy` 阶段/结束回传」，不对 `rclone mount` 做随机 I/O。
- **原子回写 checkpoint**：写 `.tmp` 后 `os.replace(tmp, path)` 同挂载点原子替换，避免断连留下半截坏文件。

## 附录 A：本机定时自动刷新 CU 摘要（可选）

实例在跑时 `keepalive` / `relay` 已每 15 分钟顺带同步，无需另配。仅当用户希望空闲时也定期刷新余额时，经同意配置每 15 分钟运行 `labmon colab sync` 的系统定时任务（macOS `launchd` 的 `PATH` 须含 `/usr/sbin:/sbin` 以便感知系统代理，可传 `--colab-bin`；Linux `cron` 设代理环境变量；Windows 用 `schtasks`）。

## 附录 B：浏览器 Notebook 兜底接入

仅 `google-colab-cli` 不可用或需交互调试时使用：在 Colab 左侧 Secrets 放 `LABMON_URL` 与 `LABMON_TOKEN`（不写单元格），挂载 Drive 后从 `/api/client/ephemeral.py` 下载客户端，用 `with labmon_ephemeral.track(project=..., host_id=..., job=..., est_min=..., drive_root=..., artifact_dir=..., unassign=True) as run:` 包裹训练循环并调用 `run.progress(step, total)`（支持 `run.stop_requested` 检查远程停止）。
