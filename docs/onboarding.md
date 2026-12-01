# 新组员接入与 AI 一键上手指南

本指南面向首次使用 labmon 的组员（本机无需克隆 labmon 仓库）以及负责开号发包的管理员。文中的地址、主机名与账号名均为示例。

## 1. 管理员准备与下发清单

1. **开通看板账号并授权主机/算力池**：
   - 在看板「组内服务器 → 人员」中登记人员、开通账号并下发一次性设置码（24 小时有效），同步开放该组员可使用的主机或算力池。
2. **下发看板入口与证书**（详见 [deploy.md「看板服务的两个入口」](deploy.md#看板服务的两个入口server)）：
   - **双入口自动下发**：只要看板主机清单 `[server]` 同时配置了 `lan_hosts`（内网入口，例如 `["192.0.2.10:8443"]`）与 `public_hosts`（公网入口，例如 `["tx.example"]`），组员无论从内网还是公网下载 `labmon-install.sh`，脚本生成的 `~/.config/labmon/client.toml` 都会自动把**内网入口排前、公网入口排后**，内网不通时命令行自动回退到公网入口。
   - **内网私有 CA 公钥**：`[server]` 配有 `ca_cert` 时，安装脚本自动把该 CA 公钥证书写入 `~/.config/labmon/ca/` 并只绑定到内网 `[[servers]]`；公网 `[[servers]]` 不钉内网自签 CA。浏览器访问内网 HTTPS 入口时，需在本机系统信任同一份 CA 公钥证书（`ca.crt`）。
   - **公网 mTLS 客户端证书**：需要校外公网访问的设备，由管理员为每台设备单独签发 `clientAuth` 证书并经可信渠道下发（浏览器/手机导入带口令的 `.p12`，命令行在 `client.toml` 公网入口填 PEM `cert` 与 `key`，私钥权限 600）。
   - **公网反代路径前缀说明**：若公网反代挂在随机路径前缀（如 `https://tx.example/<前缀>/`）下，建议从公网入口下载 `install.sh`（自动带上完整前缀与内网入口）；从内网下载时，如公网入口含路径前缀，在 `client.toml` 的公网 `url` 末尾补上对应前缀即可。
3. **SSH 公钥分发最佳实践（每人自备密钥、绝不共享私钥）**：
   - 组员在**自己本机**生成独立 SSH 密钥对（例如 `ssh-keygen -t ed25519`），仅把公钥（`~/.ssh/id_ed25519.pub`）发给管理员或按组内约定写入目标服务器对应账号的 `~/.ssh/authorized_keys`。
   - **绝不把任何人的 SSH 私钥发给他人、发给 AI，或上传到共享盘 / 云盘**。

## 2. 新组员上手步骤

1. **设置口令并登录看板**：拿到管理员的设置码后，在看板登录页选择「用设置码设口令」，设好口令并登录。名下尚无项目时，首页「开始使用」卡片会直接提供前往「我的账号」下载脚本、复制给 AI 的上手指令和设置手机推送的入口。
2. **下载安装脚本**：进入「我的账号 → 命令行」，点击「下载安装脚本」保存 `~/Downloads/labmon-install.sh`。
3. **装机与接入**：
   - **让 AI 辅助完成（推荐）**：在下载区直接点击「复制给 AI 的上手指令」，粘贴给你的编码智能体（Claude Code / Codex / Antigravity 等），按提示在终端亲自完成 `labmon login`（日常命令行与 AI 会自动建令牌，无需在「令牌」页手动新建）。
   - **手工执行**：运行 `bash ~/Downloads/labmon-install.sh`，检查 `labmon --version` 与 `labmon skill status`，再运行 `labmon login` 登录，之后按 [skills/lab-experiments/SKILL.md](../skills/lab-experiments/SKILL.md) 接入项目。
4. **配置手机推送（可选）**：进入「我的账号 → 推送」，点击「设置推送」：
   - **Bark（iOS）**：在 App Store 下载 Bark App，打开后只填推送地址域名后的那段设备 key（不要填整条链接）；可选填 16 / 24 / 32 位 AES 加密密钥（需与 App「推送加密」一致）。
   - **ntfy（安卓 / 多端）**：安装 ntfy App，订阅一个不易被猜到的随机主题名并填入；公开服（`ntfy.sh`）免填访问令牌。
   - **按类别开关**：可勾选只接收关心的类别（如「项目异常与告警」「主机掉线与租期」），后续随时改开关无需重新输入密钥；保存后点「测试推送」验证手机能否收到（测试推送不受静音开关拦截）。

## 3. 发给 AI 的一键上手提示词

看板「我的账号 → 命令行 → 复制给 AI 的上手指令」按钮复制的正是下面这段文本（不含任何口令、设置码或令牌）：

```text
请帮我在这台机器上安装并接入 labmon（安装脚本我已下载到 ~/Downloads/labmon-install.sh）：

1. 离线安装与自检：
   - 运行 `bash ~/Downloads/labmon-install.sh` 完成安装（脚本会自动写入 `~/.config/labmon/client.toml`、内网 CA 证书及配套 `lab-experiments` skill）。
   - 检查 `labmon --version` 与 `labmon skill status`；若提示 skill 入口缺失、断链或有旧副本，按提示执行 `labmon skill sync`（或 `labmon skill sync --force`）。
2. 停下来让我本人登录（安全红线）：
   - 请停下来提示我自己在本机终端运行 `labmon login` 完成登录。
   - 绝不要向我索要看板口令、设置码、访问令牌或客户端证书私钥；我也不会把任何口令或令牌发给你。
3. 读取 skill 并接入当前项目：
   - 我登录完成后，先读取已安装的 `lab-experiments` skill（`SKILL.md`）。
   - 运行 `labmon host list` 查看可用主机与算力池，核对本机到目标服务器的 SSH 连通性（每人自备密钥、不共享私钥），再按项目需要执行 `labmon project init` 与 `labmon project push`。
4. 彻底切换到仅用 labmon 跑实验，绝不绕过：
   - 检查并清理当前项目里原有的直连 SSH 跑实验脚本、`nohup`/`tmux` 偷跑流程、自管 GPU 保活脚本，以及 `AGENTS.md`/`CLAUDE.md` 等说明中的旧直连用法。
   - 后续所有实验统一按 `lab-experiments` skill 经 `labmon queue`（不手改队列文件）排队并用 `labmon wait` 盯看板，不再绕过 labmon 直接上卡。
```

## 4. 常见问题

- **已有旧 `client.toml`**：安装脚本不会覆盖已有 `~/.config/labmon/client.toml`，而是把新配置写入 `~/.config/labmon/client.toml.new`，可对照合并双入口与 `ca` 字段。
- **内网证书报错**：确认 `client.toml` 中内网 `[[servers]]` 的 `ca` 指向随包写入的 `~/.config/labmon/ca/labmon-ca-*.crt`；若服务端未配置 `[server].ca_cert`，请向管理员领取 `ca.crt` 并按 `labmon` 报错提示填入。
- **彻底收口到 labmon**：接入完成后，不再用 `ssh <host> "nohup python train.py &"`、`tmux` 偷跑或自启 GPU 保活脚本，避免与 worker 公平调度和抢卡保护冲突；所有排队改动统一走 `labmon queue add/rm/move/par/new`，盯进度统一走 `labmon wait`。
