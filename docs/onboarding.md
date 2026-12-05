# 新组员接入与 AI 一键上手指南

本指南面向首次使用 labmon 的组员（本机无需克隆 labmon 仓库）以及负责开号发包的管理员。文中的地址、主机名与账号名均为示例。

## 1. 新组员要从管理员拿到什么

页面上的说法（首页「开始使用」、设置码旁的「复制接入指引」、帮助「快速上手」）都出自 `overview_js/help.js` 的 `ONBOARD`，这里与它一致：

1. **看板网址、登录名和一次性设置码**：设置码 24 小时内有效，用一次就作废。
2. **能用的服务器或共有算力池**：管理员在看板上给你开通。
3. **上传代码用的 SSH 登录**：把你电脑上的 SSH 公钥（如 `~/.ssh/id_ed25519.pub`）发给管理员，换回 SSH 地址（用户名@地址和端口）。已经能 SSH 登录实验室服务器的不用再要。

口令、设置码、令牌和 SSH 私钥只留在自己手里，不发给 AI，也不发给别人。

## 2. 新组员上手步骤

1. **登录看板**：打开看板网址，在登录页点「用设置码设口令」，设好口令并登录。
2. **交给 AI 助手（推荐）**：
   - 在「我的账号 → 命令行」点「复制给 AI 的上手指令」（名下还没有项目时首页「开始使用」也有这个按钮），粘贴给 AI 编码助手（Claude Code、Codex、Antigravity 等），它会装好 labmon 和配套 skill。
   - AI 停下来提示时，你本人在终端运行 `labmon login` 登录（命令行会自己建令牌，不用去「令牌」页新建）。
   - 把 SSH 地址告诉 AI，它会按 skill 接入当前项目。代码怎么上传、任务交到哪里都由 [skills/lab-experiments/SKILL.md](../skills/lab-experiments/SKILL.md) 讲。
3. **不用 AI 时手动安装**：在「我的账号 → 命令行」选操作系统，复制一键安装命令到终端运行（内网自签 HTTPS 可先下载 `ca.crt` 并加 `--ca-file` / `-CaFile`；没有 GitHub 的环境展开「无 GitHub / 离线环境备用」用离线脚本）；装完运行 `labmon login`，再按 skill 接入项目。
4. **配置手机推送（可选）**：进入「我的账号 → 推送」，点击「设置推送」：
   - **Bark（iOS）**：在 App Store 下载 Bark App，打开后只填推送地址域名后的那段设备 key（不要填整条链接）；可选填 16 / 24 / 32 位 AES 加密密钥（需与 App「推送加密」一致）。
   - **ntfy（安卓 / 多端）**：安装 ntfy App，订阅一个不易被猜到的随机主题名并填入；公开服（`ntfy.sh`）免填访问令牌。
   - **按类别开关**：可勾选只接收关心的类别（如「项目异常与告警」「主机掉线与租期」），后续随时改开关无需重新输入密钥；保存后点「测试推送」验证手机能否收到（测试推送不受静音开关拦截）。

## 3. 管理员要做的

1. **开通账号并授权**：在看板「组内服务器 → 人员」登记人员、开通账号，拿到一次性设置码；同时给这人开放能用的主机或共有算力池。设置码面板的「复制接入指引」不含设置码本身，自动带当前看板网址，写了怎么登录、还要什么、怎么交给 AI，可与设置码分开交接。
2. **SSH 公钥**：收下这人自己生成的公钥（如 `ssh-keygen -t ed25519` 生成的 `~/.ssh/id_ed25519.pub`），加到上传代码用的服务器对应账号的 `~/.ssh/authorized_keys`，把 SSH 地址告诉这人。只用共有算力池的人，给一台挂着同一块共享盘的服务器即可。每人用自己的密钥，**绝不收发任何人的私钥，也不放到共享盘或云盘**。
3. **看板入口与证书**（详见 [deploy.md「看板服务的两个入口」](deploy.md#看板服务的两个入口server)）：
   - **双入口自动下发**：只要看板主机清单 `[server]` 同时配置了 `lan_hosts`（内网入口，例如 `["192.0.2.10:8443"]`）与 `public_hosts`（公网入口，例如 `["tx.example"]`），组员无论从内网还是公网下载 `labmon-install.sh`，脚本生成的 `~/.config/labmon/client.toml` 都会自动把**内网入口排前、公网入口排后**，内网不通时命令行自动回退到公网入口。
   - **公网入口零证书直连**：公网反代走随机路径前缀 + HTTPS + 账号登录，无需再签发或配置客户端证书。
   - **内网私有 CA 公钥**：`[server]` 配有 `ca_cert` 时，内网用户可在「我的账号 → 命令行」点击「下载内网 CA 证书（ca.crt）」（`GET /api/client/ca.crt`，约 1 KiB，不含私钥），并在一键安装命令后追加 `--ca-file <路径>`（Windows 为 `-CaFile <路径>`）。浏览器访问内网 HTTPS 入口时，同样信任同一份 `ca.crt`。
   - **公网反代路径前缀说明**：若公网反代挂在随机路径前缀（如 `https://tx.example/<前缀>/`）下，建议从公网入口下载 `install.sh`（自动带上完整前缀与内网入口）；从内网下载时，如公网入口含路径前缀，在 `client.toml` 的公网 `url` 末尾补上对应前缀即可。

## 4. 发给 AI 的上手指令

看板「复制给 AI 的上手指令」按钮复制的正是下面这段文本（`overview_js/account.js` 的 `aiOnboardPrompt`，不含任何口令、设置码或令牌；内网入口还会提一句按需配置本地 CA 公钥证书）：

```text
请帮我在这台电脑上安装 labmon，并用它接入当前项目（看板地址：<你的看板地址>）：

1. 安装：按当前操作系统（macOS / Linux / Windows），从 https://github.com/SmallSpider0/labmon-open 把 labmon 装进独立虚拟环境，配置上面的看板地址，并同步 lab-experiments skill；确认 `labmon --version` 和 `labmon skill status` 正常。
2. 停下来让我登录：提示我本人在终端运行 `labmon login`。绝不要向我索要看板口令、设置码、令牌或任何私钥，我也不会发给你。
3. 接入项目：我登录后，读已安装的 `lab-experiments` skill（SKILL.md），运行 `labmon host list` 看我能用的服务器和共有算力池，再按 skill 接入当前项目。代码怎么上传、任务交到哪里都以 skill 为准；需要上传代码用的 SSH 地址时问我（我只给地址，私钥留在本机）。
4. 以后只经 labmon 跑实验：清理项目里原有的直连 SSH 跑实验脚本、`nohup`/`tmux` 后台跑法、自管 GPU 保活脚本和相关旧说明；之后所有实验按 skill 经 labmon 排队，不再绕过 labmon 直接上卡。命令行提示客户端或 skill 落后时，自己运行 `labmon update`。
```

## 5. 常见问题

- **已有旧 `client.toml`**：安装脚本不会覆盖已有 `~/.config/labmon/client.toml`，而是把新配置写入 `~/.config/labmon/client.toml.new`，可对照合并双入口与 `ca` 字段。
- **内网证书报错**：确认 `client.toml` 中内网 `[[servers]]` 的 `ca` 指向随包写入的 `~/.config/labmon/ca/labmon-ca-*.crt`；若服务端未配置 `[server].ca_cert`，请向管理员领取 `ca.crt` 并按 `labmon` 报错提示填入。
- **彻底收口到 labmon**：接入完成后，不再用 `ssh <host> "nohup python train.py &"`、`tmux` 偷跑或自启 GPU 保活脚本，避免与 worker 公平调度和抢卡保护冲突；所有排队改动统一走 `labmon queue add/rm/move/par/new`，盯进度统一走 `labmon wait`。
