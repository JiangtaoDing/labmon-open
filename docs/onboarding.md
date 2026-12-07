# 新组员接入与 AI 一键上手指南

本指南面向首次使用 labmon 的组员（本机无需克隆 labmon 仓库）以及负责开号发包的管理员。文中的地址、主机名与账号名均为示例。

## 1. 新组员要从管理员拿到什么

页面上的说法（首页「开始使用」、设置码旁的「复制接入指引」、帮助「快速上手」）都出自 `overview_js/help.js` 的 `ONBOARD`，这里与它一致：

1. **看板网址、登录名和一次性设置码**：设置码是一次性激活码（不是登录口令），24 小时内有效，用一次就作废；需先在登录页「用设置码激活」设好个人口令，之后网页登录和 `labmon login` 均使用你自设的口令。
2. **能用的服务器或共有算力池**：管理员在看板上给你开通。
3. **上传代码用的 SSH 登录**：把你电脑上的 SSH 公钥（如 `~/.ssh/id_ed25519.pub`）发给管理员，换回 SSH 地址（用户名@地址和端口）。已经能 SSH 登录实验室服务器的不用再要。

口令、设置码、令牌和 SSH 私钥内容只留在自己手里，不贴给 AI（配 SSH 时仅可告知本机私钥文件路径，勿让 AI 读取私钥内容），也不发给别人。

## 2. 新组员上手步骤

1. **登录看板**：打开管理员发来的直达链接（`/login?setup&name=<登录名>`，会自动切到「用设置码激活」并预填登录名；校内首次打开自签 HTTPS 若见浏览器安全警告，点「高级 → 继续访问」即可），填入一次性设置码与新口令并登录（若不小心在「账号登录」或 `labmon login` 填了设置码，系统也会温和引导去设口令且不计入错误次数）。首页「开始使用」会实时显示 4 步进度清单（算力已分配、命令行已登录、手机推送已配置、首个项目已登记），并展示已分配共有池与目录围栏摘要。
2. **交给 AI 助手一站式上手（推荐）**：
   - 登录后在首页 4 步上手卡点「复制给 AI 开始上手」，或进入「我的 → 账号与安装」选择需要配置的实验室 SSH 入口（默认按所属算力池 > 可用主机 > 在线优先自动预选，也可切换多台或选「已有 SSH / 无需配置」）后点「复制给 AI 的上手指令」，粘贴给 AI 编码助手（Claude Code、Codex、Antigravity 等）。
   - AI 会按当前操作系统装好 `labmon` 与配套 skill，停下来提示你本人在终端运行 `labmon login` 登录（命令行会自己建令牌，不用去「令牌」页新建）。
   - **AI 交互式安全配本机 SSH（仅使用实验室服务器时需要）**：当账号下有有权使用的活跃实验室 SSH 主机时，提示词会自动带上推荐入口的配置步骤——AI 先查推荐别名或本机现有 SSH 配置是否已能免密连通（若已有可用别名/连接方式则直接沿用并跳过私钥配置）；未配置时只向你询问本机私钥文件的保存路径（**严禁粘贴私钥内容，也严禁让 AI 读取或打印私钥文件内容**），保留已有私钥原路径（绝不移动 `~/.ssh/` 下已有通用密钥，仅下载/临时目录中的本机专用私钥才移入 `~/.ssh/`），按当前操作系统设权（macOS/Linux 用 `chmod 700/600`；原生 Windows PowerShell 用 `icacls` 去继承且仅本人只读）、写入 `~/.ssh/config`（macOS/Linux 开启 `ControlMaster` 复用；原生 Windows 严禁写 `ControlMaster`/`ControlPath`/`ControlPersist`），最后跑 `ssh <别名> "echo ok"` 验通（若服务器续租换容器报 HostKey 变更，顺手用 `ssh-keygen -R` 清理旧指纹）。
   - 最后 AI 按 [skills/lab-experiments/SKILL.md](../skills/lab-experiments/SKILL.md) 接入当前项目。
3. **不用 AI 时手动安装与配 SSH**：在「我的 → 账号与安装」选操作系统，复制一键安装命令到终端运行（配置了双入口时会自动补齐 `--public-url` / `-PublicUrl`；内网自签 HTTPS 时先点击前置的「下载内网 CA 证书（ca.crt）」按钮，再运行下方已带 `--ca-file` / `-CaFile` 的现成命令；有实验室 SSH 主机时可展开「手动配置 SSH 命令（不用 AI 时展开）」一键复制对应平台的私钥设权与 `~/.ssh/config` 命令；没有 GitHub 的环境展开「无 GitHub / 离线环境备用」，macOS / Linux 用离线脚本 `labmon-install.sh`，Windows 用本地 `powershell -ExecutionPolicy Bypass -File .\install.ps1 ...`）；装完运行 `labmon login`，后续新装 AI 客户端（含 Cursor）运行 `labmon skill sync`。
4. **配置手机推送（可选）**：进入「我的 → 推送」，点击「设置推送」：
   - **Bark（iOS）**：在 App Store 下载 Bark App，打开后只填推送地址域名后的那段设备 key（不要填整条链接）；可选填 16 / 24 / 32 位 AES 加密密钥（需与 App「推送加密」一致）。
   - **ntfy（安卓 / 多端）**：安装 ntfy App，订阅一个不易被猜到的随机主题名并填入；公开服（`ntfy.sh`）免填访问令牌。
   - **按类别开关与实验会话主动推送**：可勾选只接收关心的类别（如「项目异常与告警」「主机掉线与租期」），后续随时改开关无需重新输入密钥；保存后点「测试推送」验证手机能否收到（测试推送不受静音开关拦截）。配通后若下方「实验会话主动推送」仍为关闭，页面会提示一键开启「全部本人项目（非工作时间/全天）」。

## 3. 管理员要做的

1. **开通账号并授权**：在看板「人员与账号」登记人员、开通账号，拿到一次性设置码；同时给这人开放能用的主机或共有算力池。一次性设置码面板（3 按钮精简布局并显式提醒设置码不是登录口令）与成员抽屉「账号与权限」常驻的「接入指引」区均提供一键复制精简版（约 10 行）接入指引：含内网+公网双入口直达设口令链接（`/login?setup&name=<登录名>`）、已开通算力与 `user_root_prefix` 目录围栏摘要、引导用户登录后在首页或「我的 → 账号与安装」复制 AI 提示词（由看板按登录权限自动带出推荐实验室 SSH 入口），以及私钥内容安全提醒；**常驻入口与指引原文均不含一次性设置码与私钥**，可与设置码分开交接或随时重复制。
2. **SSH 密钥交接**：推荐收下这人自己生成的公钥（如 `ssh-keygen -t ed25519` 生成的 `~/.ssh/id_ed25519.pub`）加到目标服务器的 `~/.ssh/authorized_keys`；如由管理员为新成员签发专用登录私钥，务必通过私下加密渠道另发给本人并提醒先存到本机再仅把文件路径告知 AI。**绝不把任何私钥存入看板、放进指引原文、贴给 AI，也不放到共享盘或云盘**。只用共有算力池的人，给一台挂着同一块共享盘的服务器即可。
3. **看板入口与证书**（详见 [deploy.md「看板服务的两个入口」](deploy.md#看板服务的两个入口server)）：
   - **双入口自动下发**：只要看板主机清单 `[server]` 同时配置了 `lan_hosts`（内网入口，例如 `["192.0.2.10:8443"]`）与 `public_url`（完整公网入口，可带反代路径前缀，例如 `"https://board.example.com/prefix"`；未配时回退 `public_hosts`），无论从内网还是公网打开看板，全站新用户/新项目/主机 AI 接入提示词、管理员接入指引、主推一键安装命令与离线 `labmon-install.sh` 都会自动带齐完整内网 + 公网双入口（`client.toml` 内网排前、公网排后，内网不通时自动回退公网）。
   - **公网入口零证书直连**：公网反代走随机路径前缀 + HTTPS + 账号登录，无需再签发或配置客户端证书。
   - **内网私有 CA 公钥**：`[server]` 配有 `ca_cert` 时，内网用户在「我的 → 账号与安装」主区即可直接点击「下载内网 CA 证书（ca.crt）」（`GET /api/client/ca.crt`，需登录、约 1 KiB、不含私钥），下方一键安装命令已自动附带 `--ca-file "~/Downloads/labmon-ca.crt"`（Windows 为 `-CaFile "~\Downloads\labmon-ca.crt"`）。浏览器访问内网 HTTPS 入口时，同样信任同一份 `ca.crt`。
   - **公网反代路径前缀说明**：在 `[server]` 配置 `public_url = "https://board.example.com/prefix"` 后，不再需要口头补充公网路径前缀；若暂未配置 `public_url` 且公网反代挂在路径前缀下，可从公网入口下载安装或手动在公网 URL 末尾补上对应前缀。

## 4. 发给 AI 的上手指令

看板「复制给 AI 的上手指令」按钮复制的正是下面这段文本（`overview_js/account.js` 的 `aiOnboardPrompt`，不含任何口令、设置码或令牌；内网入口还会提一句按需配置本地 CA 公钥证书）：

```text
请帮我在这台电脑上安装 labmon，并用它接入当前项目（看板地址：<你的看板地址>）：

1. 安装：按当前操作系统（macOS / Linux / Windows），从 https://github.com/SmallSpider0/labmon-open 把 labmon 装进独立虚拟环境，配置上面的看板地址，并同步 lab-experiments skill；确认 `labmon --version` 和 `labmon skill status` 正常。
2. 停下来让我登录：提示我本人在终端运行 `labmon login`。绝不要向我索要看板口令、设置码、令牌或任何 SSH 私钥内容，我也不会把私钥内容发给你。
3. 接入项目：我登录后，读已安装的 `lab-experiments` skill（SKILL.md），运行 `labmon host list` 看我能用的服务器和共有算力池，再按 skill 接入当前项目。代码怎么上传、任务交到哪里都以 skill 为准；需要上传代码用的 SSH 地址时问我（私钥留在本机，绝不读取或粘贴私钥内容）。向我提问确认时，若当前客户端提供可点击选择题工具（如 Antigravity 的 `ask_question`、Claude Code 的 `AskUserQuestion`、Codex 的 `request_user_input`），请直接调用该工具弹出选项让我点选（推荐项放第一位），避免只发大段纯文本问题列表；若无此类 GUI 工具（如纯终端 CLI），再退回简短编号文字提问。
4. 以后只经 labmon 跑实验：清理项目里原有的直连 SSH 跑实验脚本、`nohup`/`tmux` 后台跑法、自管 GPU 保活脚本和相关旧说明；之后所有实验按 skill 经 labmon 排队，不再绕过 labmon 直接上卡。命令行提示客户端或 skill 落后时，自己运行 `labmon update`。
```

## 5. 常见问题

- **已有旧 `client.toml`**：安装脚本不会覆盖已有 `~/.config/labmon/client.toml`，而是把新配置写入 `~/.config/labmon/client.toml.new`，可对照合并双入口与 `ca` 字段。
- **内网证书报错**：确认 `client.toml` 中内网 `[[servers]]` 的 `ca` 指向随包写入的 `~/.config/labmon/ca/labmon-ca-*.crt`；若服务端未配置 `[server].ca_cert`，请向管理员领取 `ca.crt` 并按 `labmon` 报错提示填入。
- **彻底收口到 labmon**：接入完成后，不再用 `ssh <host> "nohup python train.py &"`、`tmux` 偷跑或自启 GPU 保活脚本，避免与 worker 公平调度和抢卡保护冲突；所有排队改动统一走 `labmon queue add/rm/move/par/new`，盯进度统一走 `labmon wait`。
