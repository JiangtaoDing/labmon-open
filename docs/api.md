# 看板服务的账号、令牌与接口

看板服务（`labmon serve`）一律要登录（#160）：浏览器用账号口令换会话，命令行与脚本用令牌。没有“来自本机就放行”。
实现：账号、会话、令牌与作用域在 `labmon/users.py`；每条路由要什么权限只在 `serve.ROUTES` 里写，请求的身份和作用域经 `serve.Handler._allow` → `users.check` 核对，项目、主机与登记的对象权限经 `serve.Handler._own` 核对。
路由的全表（带请求体）在 `labmon/serve.py` 文件头部注释；防跨站的那几样（`Host`、JSON 类型、`Sec-Fetch-Site`）见 [workbench.md「防跨站请求」](workbench.md#防跨站请求)，先于登录查。

## 两个入口

| 入口 | 怎么开 | 绑在哪 | 能做的 |
|---|---|---|---|
| 内网入口 | `--port`（缺省 8765；dashboard-host 上 8765 被别的程序占着，用 8443，#168） | 主机清单 `[server]` 的 `lan_bind`（缺省 `127.0.0.1`）；配了证书就是 HTTPS | 全部 |
| 公网入口 | `--public-port P`（`labmon service install --public-port P`，写 0 去掉） | 只绑 `127.0.0.1`，给隧道接（HTTPS 由 TX 的 nginx 做，挂在随机路径前缀下） | 除只在内网入口的（部署与拉起 worker、冷备、账号管理与公网平台操作许可的设置，下表标了“只在内网入口”）外的全部；平台操作要账号开了公网许可 |

- 两个入口共用同一份项目、采集线程与账号；各自认的 `Host` 见下面 [`[server]`](#server-段)。端口只在命令行给，哪台机器用哪个端口按那台的情况定。
- **POST 请求体**：通过入口、权限和主备检查后，服务端先读取 JSON 对象再执行操作。空请求体按空对象处理，非法长度或非法 JSON 返回 400。
- **平台操作按账号允许公网，部署仍限内网**：平台路由要求管理员、admin 作用域；公网还需账号开启 public_ops。部署与 worker 代码推送在公网仍回 404。设置入口见下文「管理员公网平台操作」。
- 公网入口经隧道来的请求源地址都是 `127.0.0.1`，所以两边都只认登录，不按来源地址放行。
- 页面、服务端的跳转与链接一律用相对地址（#165）：公网入口挂在反代的 `/<前缀>/` 下照样用，服务不用知道前缀。

### `[server]` 段

用户级主机清单（`~/.config/labmon/hosts.toml`）里可选的一段，`labmon serve` 启动时读一次（`config.server`，#165），改了要重启服务。不写时与以前一样：只绑本机、明文、只认 `127.0.0.1` 与 `localhost`。

```toml
[server]
lan_bind = "0.0.0.0"                      # 内网入口绑哪（IPv4；缺省 127.0.0.1）。不是本机地址时必须配下面两行证书：口令不在内网上明文传
tls_cert = "tls/dashboard-host.crt"                 # 内网入口的 HTTPS 证书与私钥（PEM；相对路径按主机清单所在目录）；TLS 1.2 起
tls_key  = "tls/dashboard-host.key"
ca_cert  = "tls/ca.crt"                   # 可选，随命令行安装脚本附上的 CA 公钥证书
lan_hosts = ["dashboard-host.lab:8443", "192.0.2.2:8443"]   # 内网入口另认的 Host：浏览器地址栏里的主机与端口
public_hosts = ["203.0.113.7"]            # 公网入口另认的 Host：nginx 用 proxy_set_header Host $host 传进来的（TX 的 IP 或域名）
public_url = "https://board.example.com/prefix"             # 可选：完整公网入口 https:// URL（允许反向代理子路径前缀，去尾斜杠，#852）；仅向已登录 /api/me、内网 /api/users 与安装脚本下发，绝不暴露给未登录接口
ephemeral_urls = ["https://edge.example.com"]               # 可选：海外推模式边缘入口列表（合法 https:// URL，去尾斜杠去重，#435），经 /api/me 下发供 labmon url 拼接 Colab LABMON_URL
```

- 写错（不认识的键、证书只给了一半、`lan_bind` 不是 IPv4、绑到非本机地址却没证书）或证书读不了、端口占着：服务不起来，日志里一行原因（退出码 2），不退回明文、不只开一半。
- `Host`：每个入口认 `127.0.0.1:<自己的端口>`、`localhost:<自己的端口>` 与这里另认的；不带端口的按缺省端口算（有 TLS 的与公网入口 443，没 TLS 的 80）。
- 内网入口配了证书时，用 `http://` 打到这个端口的只会断开（不跳转、不进日志）；握手限时 10 秒，连上不说话的不挡别人。

### `GET /healthz`

不要登录（两个入口都有），给 TX 的看门狗探活，只回四项、不出任何主机、项目、人员（`serve.health`，#165）：

```json
{"ok": true, "primary": true, "last_collect": 1762770000, "maint_until": null}
```

`ok` 服务在答；`primary` 是不是主（[服务租约](deploy.md#主与备用服务租约)，`lease.flag`：还没跑过租约的是 `null`，看门狗只把 `false` 当异常）；`last_collect` 工作台最后一次采集的时刻（全局快照文件的修改时刻，重启不清零；没采集过为 `null`）；`maint_until` 计划维护到何时（`labmon server maint`，不在维护为 `null`）。时刻是 epoch 秒。

## 账号与角色

| 角色 | 能做的 |
|---|---|
| 管理员 | 全部：项目的写操作、调度权重、组内服务器的一切（数据与平台操作，平台操作按账号允许公网）、账号管理（只在内网入口） |
| 普通用户 | 看自己的项目、获准使用的主机及自己项目所在的主机；能管理自己的项目与登记；可查看本人共享盘用量、自己持有的服务器状态与曲线；他人服务器、人员管理、全组明细与平台操作回 403 |

- 账号存在状态根目录下的 `users.json`（权限 600）：口令只存 PBKDF2-SHA256 加盐的哈希（`pbkdf2_sha256$轮数$盐$哈希`，60 万轮，比对用常数时间），设置码、会话、令牌只存 SHA-256。原文不落盘、不打印、不进日志与记录。
- 名字：字母开头，只用字母、数字与 `_ . -`，最多 32 个；不分大小写认。口令至少 8 个字符。
- **设置码**：加人、重置口令时给出（`XXXX-XXXX-XXXX`），是一次性激活码（不是登录口令），24 小时内有效、用一次作废。拿到的人在登录页「用设置码激活」里设口令，设好就登录。若误将真实未过期设置码当成口令提交给 `POST /api/login`，服务端在跑完锁定检查与完整 PBKDF2 后，仅当“真实登录名 + 60-bit 真实设置码”同时常数时间匹配（并在锁内复核未锁定且 `setup` 未变更）时返回 `409 {"error": "...", "need_setup": true}`（已过期返回 `400 {"error": "...", "setup_expired": true}`），不累加失败次数、不消耗设置码、不回传设置码原文；输错任意一方仍统一返回 `401 {"error": "登录名或口令不对"}` 并累加失败次数，零新增账号枚举面。
- **登录限速**：同一名字连着输错 5 次（口令与设置码一起算）锁 15 分钟，锁记在文件里、重启不清；同时发来的几次也算数：验完写之前按文件里最新的状态再查一次锁，已经锁上的对了也不收。不存在的名字同样计数、同样的回话、同样算一次 PBKDF2，试不出哪些名字存在。
- 最后一个管理员撤不掉、删不掉；页面上不能删自己、不能重置自己（改自己的口令在「我的账号」）。
- 每一笔账号改动（加人、改角色、重置、吊销、删除、建令牌、连着输错被锁）记进记录页「配置改动」（事件种类 `account`，只有管理员看得到）。

## 会话（浏览器）

- 登录成功种 Cookie `labmon_s`：32 字节随机，`Path=/; HttpOnly; SameSite=Strict`；经 HTTPS 的入口另加 `Secure`：公网入口、配了证书的内网入口（没 TLS 的内网入口不加：Safari 不在 `http://127.0.0.1` 上存带 `Secure` 的 Cookie）。
  反代加了前缀时由 nginx 的 `proxy_cookie_path` 把 `Path` 改成前缀，Cookie 不发给 TX 上别的服务。
- 30 天，滑动续期：用着就不过期（“最后用”至多每小时落盘一次，同时重发 Cookie）。看板服务重启不掉线。
- 重置口令、删账号时这人的会话与令牌立即失效（重置时本机命令行可加 `--keep-tokens` 留着令牌，#18）；吊销会话、撤管理员都是下一次请求就生效（每次请求都查文件，按修改时刻缓存）。
- 没登录：页面（`/`、`/p/<id>/`）302 到 `login?next=<原路径>`（相对地址，浏览器带着 `#/…` 跳，登录后回到原处）；JSON 与 `/api/*` 回 401。页面定时取数据拿到 401 就回登录页。

## 令牌（命令行与脚本）

请求头带 `Authorization: Bearer <令牌>`。令牌是 `lm_` 开头的随机串，原文只在建时给一次（页面上显示一次、命令行写进文件），服务端只存 SHA-256。

| 作用域 | 能做的 |
|---|---|
| `read` 只读 | 看页面与数据（GET） |
| `project` 项目 | 项目的写操作：立即采集、调度的优先与暂停、搬与移除登记、项目配置、归档与恢复；含 `read` |
| `deploy` 部署 | 部署脚本：读数据、立即采集（`POST /collect`），管理员的另能部署与拉起 worker（[部署接口](#部署接口)）、核对通过后把问题报告推进为已部署（[问题报告](#问题报告)）；含 `read` |
| `reports` 问题报告 | 总控等待与分诊：读问题报告编号、报告人、提交时间与处置状态，写入分诊回执（`POST /api/report/triage`），按已关闭的公开单号把回执推进为已修复（`POST /api/report/fixed`）（[问题报告](#问题报告)）；不含 `read` 与任何高危运维权限 |
| `backup` 备份 | 备份脚本：读数据，管理员的另能取冷备（`GET /api/admin/backup`，[deploy.md「冷备与恢复」](deploy.md#冷备与恢复)）；含 `read` |
| `admin` 管理员 | 全部，含账号与平台操作；**1 小时过期** |

- **实际权限 = 令牌的作用域 ∩ 角色能做的**：管理员全部，普通用户可建 `read`、`project` 令牌。角色变更后下一次请求重新计算交集，项目操作仍要核对对象。
- 浏览器会话另有一个 `account`：改自己的口令、建与吊销自己的令牌。令牌没有它：令牌不能再造令牌、不能改口令。
- 令牌不过期（`admin` 的除外），在「我的账号」或侧栏底部「人员与账号（`#/people`）」里吊销。

```bash
curl -s -H "Authorization: Bearer $(cat ~/.config/labmon/deploy.token)" http://127.0.0.1:8765/overview.json
curl -s -X POST -H "Authorization: Bearer $(cat ~/.config/labmon/deploy.token)" -H 'Content-Type: application/json' -d '{}' 'http://127.0.0.1:8765/collect?fresh'
```

## 路由要的权限

照 `serve.ROUTES`（改权限只改它，这张表跟着改）：

| 路由 | 要什么 |
|---|---|
| `GET /login`、`GET /healthz`、`POST /api/login`、`/api/setup`、`/api/logout` | 不要登录 |
| `GET /assets/<name>`（带内容哈希的静态 JS/CSS 白名单资源，#460） | `read`（须登录，未登录回 401，不匿名暴露；仅查内存白名单，绝不访问任意文件系统路径） |
| `GET /intro.html`（按需图文版架构与算法介绍，#757、#769） | `read`（须登录，未登录照常跳转 `/login`；供帮助抽屉按需原地拉取并以 Shadow DOM 隔离渲染，按需读取仓库 `docs/intro.html`，绝不内联进主页，文件缺失返回 404） |
| `GET /`、`/overview.json`、`/records.json`、`/p/…`、`/api/me`、`/api/disk`、`/api/avatar/<name>`、`/api/project/<id>/config` | `read`（`/api/me` 另透出内网/公网双入口根地址 `board_urls: {"lan", "public", "public_exact"}`、`has_ca`（优先采用 `[server].public_url` 完整公网地址，#822、#852）、管理员二选一开关 `ssh_setup: bool`（缺省 `false` 表示已配好，无需额外配 SSH，#865）与轻量实验室 SSH 入口 `ssh_hosts: [{"id", "label", "ssh", "port", "pool", "tier", "tag"}]`（仅当 `ssh_setup == true` 时经 `users.accessible_ssh_hosts` 下发本人有权使用的活跃实验室 SSH 主机，`ssh_setup == false` 时直接返回 `[]`；严格排除他人机、个人电脑/个人独立机、借用机、已归还机、出站 Agent 机、临时机与回环/本机，普通用户不泄露无权池名，绝不含私钥路径或凭据且未登录 401 零泄露，#861、#865）；`/api/disk` 返回总盘概况与本人共享盘目录，#211；`/api/avatar/<name>` 必须已登录，所有已登录用户共享已设头像并按账号名大小写不敏感解析，不存在或未设统一 `404`，#458、#487） |
| `GET /api/host/<id>/series.json`、`GET /api/overview/occ.json?days=N`、`GET /api/disk/detail.json`（总览重字段按需只读接口，#528） | `read`（内外网登录态均可读，全部复走 `users.py` 唯一可见性与脱敏口径：`series.json` 对无权或不存在的主机统一回 `404` 防枚举；`occ.json` 的 `days` 钳位 `[1, 7]` 缺省 7 并经 `users.clean_occ` 脱敏他人项目；`disk/detail.json` 管理员返回完整 `owners[].units` 与 30 天 `hist`，普通用户严格经 `disk.person_storage` 仅返本人明细；均走签名 LRU 缓存与强 `ETag`/`304`，快照缺失回 `503`） |
| `GET /fleet/<id>.json`（单台服务器 7 天曲线，#211） | `read`；管理员全部可读，普通用户仅本人持有的服务器可读（`own="fleet_srv"`，核 `users.need_holder`；他人或不存在统一 403） |
| `GET /fleet/(op\|plan\|pools).json`、`GET /fleet/person/….json` 与其余 `GET /fleet/…` | `read`，只给管理员 |
| `POST /fleet/pools/refresh`（复用热登录态只读刷新平台资源池余量，#328） | `read`，只给管理员；仅主服务可写，公网入口另须开启账号许可（`users.can_ops`，命令行需 `admin` 令牌）；受 60 秒冷却节流与在途平台操作互斥，绝不自动登录 |
| `POST /fleet/op/…`、`/fleet/probe/…`、`/renew/…`（平台操作） | `admin`，只给管理员；公网须开启账号许可 |
| `POST /sched/weight`（调度权重，#16） | `project`，只给管理员 |
| `POST /sched/…`、`/project/…`、`/reg/…`、`/p/<id>/collect`；`PUT /api/project/<id>/config` | `project`（含 `POST /project/compute` 设置项目可用算力范围，按 `users.need_project` 核，仅主服务可写，#357） |
| `POST /collect` | `project` 或 `deploy`，只给管理员（普通用户用 `POST /p/<id>/collect` 采自己的项目） |
| `GET /api/admin/deploy` | `deploy`，只给管理员，只在内网入口（支持可选 `?diag=1` 按需返回轻量只读进程自诊，#164、#536） |
| `GET /api/admin/backup`（冷备，回 `.tar.gz`） | `backup`，只给管理员，只在内网入口（#17） |
| `POST /api/admin/deploy`、`/api/deploy/tell` | `deploy`，只给管理员，只在内网入口（`/api/deploy/tell` 仅主服务可写，备用看板回 409） |
| `GET /api/reports`、`POST /api/report/triage`、`POST /api/report/fixed`（[问题报告](#问题报告)） | `reports`，只给管理员（`admin` 令牌与管理员浏览器会话兼容；仅主服务可用，备用看板回 409 `standby`） |
| `POST /api/report/deployed`（[问题报告](#问题报告)） | `deploy`，只给管理员，只在内网入口（仅主服务可写，备用看板回 409 `standby`） |
| `POST /api/worker/start` | 双路径鉴权（`own="worker_ctrl"`，#483、#481）：管理员须在内网入口且具 `deploy`（或 `admin`）作用域（公网回 404），且对个人主机经 `users.need_host_manage` 严格仅放行机主本人（被共享管理员同样 403）；普通用户可用 `project` 令牌或浏览器会话对本人名下独立外部主机（`users.need_external_host`）自助启动 worker（不限内网/公网入口），非本人主机/集群机/公共固定机一律 403；仅主服务可写（备用回 409） |
| `GET /api/hosts`、`GET /api/client/ca.crt`、`GET /api/client/install.sh`、`GET /api/client/wheel`、`GET /api/client/ephemeral.py`、`GET /api/client/agent.py` | `read` |
| `POST /api/agent/sync`、`GET /api/agent/poll`、`POST /api/agent/ack`、`GET /api/agent/bundle`（出站 HTTPS Agent 主机通道，#402、#571、#572、#739） | 专用主机令牌（`lma_...`，常驻机绑定单台 `host_id`，临时 Agent 绑定 `(host_id, instance_id, project)` 且 25h 硬过期，与账号会话/用户令牌彻底隔离）；仅主服务可用，备用回 409 `standby`；`sync` 上限 16 MiB、`ack` 上限 512 KiB，均支持 `Content-Encoding: gzip` 限额解压（解压前后均不得超限，不支持编码回 415，损坏流回 400），`sync` 另支持两级内容哈希跳过、清单级增量合并与临时 Agent 的 `ephemeral_meta`；临时实例被请求停止时 `poll`/`sync` 秒级返回 `action: "stop"`，终态 `closing: true` 时即时吊销临时令牌 |
| `POST /api/fleet/manage`（组员服务器切换接入本人调度 / 仅监控，#224） | `project`；`own="fleet_manage"`：普通用户仅限持有人本人（`users.need_holder`，非持有人或不存在 403），管理员须具平台操作许可（`users.can_ops`）；仅主服务可写 |
| `POST /api/ephemeral/register`（临时 Agent 统一 worker 实例注册，#690 C4 / #739） | `project`；`own="body"`，单请求 ≤ 128 KiB，仅主服务可写（备用回 409 `standby`）；校验 `project` 归属（`users.need_project`），写临时实例记录并预置初始 `sched.json`（`standalone=true`、`allowed_projects=[project]`、`lease_deadline=ttl_end`），颁发 25h 有效、绑定 `(host_id, instance_id, project)` 的临时受限 `lma_` Agent 令牌（绝不写入 `hosts.toml`） |
| `POST /api/ephemeral/push`（推模式临时主机心跳上报，#213、#281） | `project`；校验 `project` 归属（`users.need_project`），单请求 ≤ 128 KiB，仅主服务可写 |
| `GET /api/ephemeral/colab`、`POST /api/ephemeral/colab`（个人 Colab 额度摘要，#281） | `GET` 要 `read`，`POST` 要 `project` 或浏览器会话（`own="self"`，单请求 ≤ 8 KiB，仅主服务可写）；按登录用户严格隔离，仅本人可见 |
| `GET /api/ephemeral/usage`（临时主机近期用量汇总，#395、#479） | `read`；仅支持 `days=7\|30`（默认 7，非法回 400）；普通用户按 `users.access(who).projects`、管理员按 `users.admin_projects(who)`（本人名下 + 无主项目）过滤历史与实时任务，不汇总他人私人项目的临时主机 |
| `POST /api/ephemeral/<host_id>/stop`（临时主机单向远程安全停机，#288、#444） | `project` 或浏览器会话（`own="ephemeral_stop"`，仅主服务可写）；普通用户对不存在或非本人项目统一回 403 防枚举，已离线回 409；管理员不存在回 404 |
| `POST /api/ephemeral/cleanup`（清理已结束临时主机记录，#366、#479） | `project` 或浏览器会话（`own="ephemeral_cleanup"`，上限 8 KiB，仅主服务可写）；普通用户按本人项目、管理员批量清理按 `users.admin_projects(who)` 过滤（不误删他人临时主机记录），活跃在线实例拦截回 409，仅删状态与曲线、保留 `usage.jsonl` |
| `GET /api/project/<id>/(status\|disk\|records)`（实验会话的只读命令，#52） | `read`；普通用户只看自己的项目（`users.need_project`） |
| `POST /project/owner`、`/project/delete` | `admin`，只给管理员 |
| `GET /api/queue/ls`、`GET /api/queue/log`（受控队列查看与受限任务日志尾部读取，#304、#402、#725） | `read`；`own="queue"`：必传 `project`，普通用户仅可查本人项目与有权使用的主机/共有池，备用看板回 409 `standby`；`/api/queue/log` 强制校验已登记队列与日志路径围栏（最多 64 KiB）；SSH 与 Agent 通道统一经 `link.link_for(h)` 调用唯一实现 `worker/ops.py`，主机不支持的操作统一返回 `caps.supports(caps, "queue_ops:<op>")` 的中文原因 |
| `POST /api/queue/(add\|rm\|move\|par\|new\|kill\|retry)`（受控队列原子增删挪行、调并行数、新建登记、终止与重跑失败任务，#304、#336、#340、#409、#725） | `project`；`own="queue"`，仅主服务可写，单请求 ≤ 256 KiB；强制核 `users.need_project`、`users.need_host`/池成员、目标登记/运行实例归属 `project` 与共有池/独立机可选 `user_root_prefix` 目录围栏，远端编辑统一经 `link.link_for(h)` 调度 `worker/ops.py` 执行（不支持操作按 `caps.supports` 拦截），每次写入记入 `queue_edit` / `kill` 审计日志 |
| `POST /api/wait`、`/api/project/<id>/check`、`/api/project/init`、`/api/worker/(add\|rm\|status\|fit\|clean\|reset-hist)`、`/api/override/(pause\|resume\|focus\|unfocus)`（[命令行](#命令行162)） | `project`；普通用户仅可操作本人名下项目的暂停与优先（`focus`/`unfocus` 仅在同一人名下多个项目间排前，不越过他人，带 `--host` 同 `pause` 校验可用主机，#535）；暂停与恢复另核是不是本人下的，项目级的与带 `--host` 的同一条（`users.need_pause`，#16、#27），单机指令仅回显当前目标项目（#444）；`worker/status` 普通用户查具体单机（以及管理员查他人共享给自己的个人独立机，#481）按本人项目集合脱敏并复用 `other_load` 匿名聚合他人负载；`worker/fit` 与 `worker/clean`（含共有池 `pool[:<id>]` 按池内在线主机汇总清理，#535）普通用户以及在他人共享个人机上的管理员均必须指定本人名下 `--project`；`worker/reset-hist` 必传 `project`，且 `tag`/`name`/`all_tags` 至少传一项（`all_tags` 为布尔值且与 `tag`/`name` 互斥，#300/#784） |
| `POST /api/notify/send`（实验会话主动推送，#370） | `project`；`own="body"`：核 `users.need_project` 与项目已登记，仅主服务可发（`lease.need`，备用回 409），单请求 ≤ 16 KiB；普通用户项目推给项目主人，管理员项目推给触发者本人（不群发全体管理员）；受白名单、时段、中国节假日与 10 分钟冷却 + 24h 30/100 条限流约束 |
| `GET /api/hosts/external/candidates`（#481） | `read`；所有已登录用户（普通成员与管理员）均可调，返回所有已登记账号的精简脱敏列表 `{"candidates": [{"name", "person", "avatar_v"}]}`（按账号名排序，零 `role`/令牌/口令/会话等敏感字段），供公共固定机与个人主机可视化选人芯片共用 |
| `POST /api/hosts/external`、`PUT /api/hosts/external/<id>`、`PATCH /api/hosts/external/<id>`、`DELETE /api/hosts/external/<id>`、`POST /api/hosts/external/<id>/(test\|key\|token)`（外部主机双入口，#114、#402、#479、#481） | `project`；支持 `transport = "ssh" \| "agent"` 与防卡顿软上限 `mem_quota_gb` / `vram_quota_gb`。公共固定独立机一律 `owner` 留空，凡填了 `owner` 的独立机均视为个人独立主机。管理员按 `users.can_ops`（内网或已开公网平台操作，命令行需 `admin` 令牌），仅可管理公共固定机（`owner` 留空）与本人名下个人独立机，**他人个人独立主机（即便已共享给该管理员）一律 403 不可修改、删除、测连通或轮换密钥/令牌**；普通用户仅可自助增删改测本人名下个人外部机（上限 `USER_EXT_HOSTS = 3` 台，强制 `standalone=true`、`share="private"`，`ssh` 模式强制 `ssh_key="managed"`、`agent` 模式自动颁发绑定单台的 `lma_` 令牌，禁 `ssh=""`、回环/链路本地与组内机冲突，`users.need_external_host`），且可经 `PUT`/`PATCH` 的 `users` 字段主动共享给指定成员（含管理员，自动校验存在性、规整大小写并置机主于首位，传空串或空列表清空共享）。撤回共享时默认温和收尾（立刻刷新该主机 `sched.json` 的 `allowed_projects` 停放新任务，在跑任务自然跑完，经 `records.tell(pid, "host_share", ...)` 通知被撤回者的受影响项目）；传 `force_stop_revoked: true` 时经 `queuectl.kill_job` 精准终止被撤回账号在本机的在跑任务（绝不误伤机主与其他成员），回执 `revoked_summary` 仅返脱敏计数 |
| `POST /api/worker/(stop\|limit)` | 双路径鉴权（`own="worker_ctrl"`，#483、#479、#481、#739）：管理员须具 `admin` 作用域，且对个人主机经 `users.need_host_manage` 严格仅放行机主本人（被共享管理员同样 403）；普通用户可用 `project` 令牌或浏览器会话对本人名下独立外部主机（`users.need_external_host`）及本人项目的在线临时 Agent 主机自助停止与限流 worker，非本人主机一律 403 |
| `POST /api/override/(drain\|undrain)` | 双路径鉴权（`own="drain"`，#481、#739）：常驻主机仅给具备 `admin` 作用域的管理员（个人主机另核 `users.need_host_manage` 严格仅放行机主本人）；在线临时 Agent 主机允许有该项目写权限的成员（含普通用户，凭 `project` 令牌或浏览器会话）排空/恢复接新，他人项目一律 403 |
| `POST /api/borrow`、`/api/host/(return\|restore)` | `admin`，只给管理员；公网须开启账号许可；`/api/host/(return\|restore)` 对个人主机经 `users.need_host_manage` 严格仅放行机主本人（#481） |
| `POST /api/password`、`/api/tokens/add`、`POST /api/revoke`、`/api/push`、`/api/push/test`、`POST /api/account/avatar`、`DELETE /api/account/avatar` | 浏览器会话（`account`；头像写操作另过 `lease.need`，仅主服务可写，#458） |
| `GET /api/users`、`POST /api/users/…`（账号管理） | `admin`，只给管理员，只在内网入口（#17）；`POST /api/users/add` 接受可选布尔 `ssh_setup`（缺省 `false`），`POST /api/users/ssh-setup`（`{"name", "enabled"}`）切换「配本机 SSH」开关并记入「配置改动」审计（#865）；`GET /api/users` 另透出看板双入口 `board: {"lan", "public", "public_exact", "has_ca"}`、各成员开关 `users[].ssh_setup` 与只读 `users[].has_lab_ssh`（复用 `users.accessible_ssh_hosts`，不暴露主机明细）、按 `queuectl.user_root_prefix_for` 展开的目录围栏摘要 `users[].root_prefixes` 与活跃池摘要 `pools`（供精简接入指引复用，绝不含设置码与私钥，#822、#861、#865）；管理员从公网入口来时，人员页的「账号与权限」只说一句要从内网入口管理 |
| 没登记的路径 | GET 按 `read`，POST、PUT 按 `admin` 且只给管理员（新写路由忘了登记时从严） |

备用的看板服务（[服务租约](deploy.md#主与备用服务租约)）上，除登录、账号（`/api/login|setup|logout|password|tokens/add|revoke`、`/api/users/…`）与部署（`POST /api/admin/deploy`）外的写请求一律回 409，原因写主是谁、何时能接管，带 `"standby": true`（命令行据此接着试 `client.toml` 里的下一个地址，`serve.standby_ok`）；GET 照答（命令行读的 `GET /api/hosts`、`GET /api/disk`、`GET /api/project/<id>/config`、`GET /api/project/<id>/(status|disk|records)`、`GET /api/client/wheel` 除外：同样回 409 `standby`，备用上的登记是旧的，`serve.CLI_READS`），`/` 与 `/overview.json` 的 `server` 换成此刻的主备。

不过时：没登录或凭据失效 401（页面拿到它就回登录页），没权限 403（改口令时原口令不对也是 403：会话还有效），锁着 429，回 `{"error": "一句人话"}`。

## 缓存、ETag/304、轻量化按需载荷、HTTP/1.1 Keep-Alive 与 gzip 压缩（#460、#518、#528）

- **HTTP/1.1 Keep-Alive**：`serve.Handler` 启用 `HTTP/1.1` 持久连接与 15 秒空闲读超时（`request_queue_size = 64`）；长轮询（`/api/agent/poll`、`/api/wait`）与立即采集等待期间不受空闲超时误杀；提前拒绝未读完请求体的写请求显式返回 `Connection: close`；`204`/`304`/`HEAD` 响应不携带多余消息体。
- **静态资源（`GET /assets/<name>`）**：HTTP 模式下工作台（相对前缀 `assets/`）与项目页（相对前缀 `../../assets/`）外链带内容哈希的 `common.<hash>.js`、`overview.<hash>.js/.css`、`page.<hash>.js/.css`（兼容反代子路径前缀；`file://` 离线导出仍为单文件内联）。直接复用文件名 12 位哈希作为强 `ETag`，下发 `Cache-Control: private, max-age=31536000, immutable` + `Vary: Accept-Encoding`；需登录（`read` 权限，未登录回 401），仅查内存白名单防路径遍历。
- **总览 HTTP 轻量化视图与按需只读拆分（#528）**：磁盘 `snapshot.json` 与 `file://` 离线单文件导出保持全量数据不变（`users.view(..., lite=False)`）。HTTP 服务模式下 `/`，`/overview.json` 与 `POST /collect` 调用 `users.view(..., lite=True)` 自动裁剪重字段：① 剥离 `hosts[].series`（原本非空时置 `series_omitted: true`）；② `occ` 裁剪为近 48 小时（保留进行中 `run`/`plan`、无 `t1` 及 `t1 >= generated - 48h` 条目）并在顶层附 `occ_days: 2`；③ 剥离 `disk.owners[].units` 与 30 天 `disk.hist`（保留 `df`/`ours`/按人摘要并置 `detail_omitted: true`）；④ `hosts[].status.plan.lanes[]` 只留车道字段、加 `end`（这条车道全部行最晚的 `t1`），`jobs` 只留在跑（`run`）的行，`hosts[].status.todo[]` 去掉逐行的 `jobs`、`deps`、`gang`，加 `n`（还会跑几行，在跑的在内）（`users._lite_plan_todo`，#603）。逐行推演与依赖由 worker 状态与项目快照（项目页）给，CLI 与实验会话不经 `/overview.json` 取。完整明细拆为 3 个独立 `read` 只读接口按需拉取：`GET /api/host/<id>/series.json`（返回 `{"id", "series", "generated"}`）、`GET /api/overview/occ.json?days=<1..7>`（返回 `{"occ", "days", "generated"}`）、`GET /api/disk/detail.json`（返回 `{"disk", "generated"}`），全部复用 `users.py` 唯一可见性/脱敏投影与签名 LRU 缓存。
- **快照、详情、记录与已登录页面（`/`、`/p/<id>/`、`/overview.json`、`/api/host/<id>/series.json`、`/api/overview/occ.json`、`/api/disk/detail.json`、`/p/<id>/snapshot.json`、`/p/<id>/events.json`、`/records.json`、`/fleet/<id>.json`、`/fleet/person/<name>.json`、`/api/hosts`）**：下发 `Cache-Control: private, no-cache` + 强 `ETag`（gzip 压缩版带 `-gzip` 后缀区分表示，严格符合 RFC 9110）+ `Vary: Accept-Encoding`；请求带匹配 `If-None-Match`（支持 `*`、多值逗号分隔与 `W/` 弱比较）时返回 `304 Not Modified`（0 字节响应体，保留安全头与会话续期 `Set-Cookie`）。`/overview.json`、三个总览按需接口、`/p/<id>/snapshot.json` 与 `/api/avatar/*` 在内存签名命中时直接 304 短路，跳过投影、读盘、序列化与哈希计算。前端轮询带 `If-None-Match` 收到 `304` 直接跳过 `JSON.parse` 与重绘，切后台时经 `visibilitychange` 暂停 15 秒轮询，切回前台立即补拉并恢复。其中 `/p/<id>/events.json` 支持可选查询参数 `?days=<1..30>`（默认 30，支持整数或浮点并钳位到 `[1, 30]`，非法值回退 30），`days <= 7` 时直接复用全局快照 `occ` 切片（#509、#518）。
- **原生 `gzip` 压缩与紧凑 JSON**：`serve.Handler._send` 对 `Accept-Encoding` 支持 `gzip`（尊重 `q=0`）、状态码 200、原始体 `>= 1024` 字节且 `Content-Type` 为文本/HTML/JS/CSS/JSON/SVG 的响应自动压缩（或直发预压缩缓冲）并附 `Content-Encoding: gzip` + `Vary: Accept-Encoding`；不对 `application/gzip` 等二进制流重复压缩。JSON 接口采用紧凑序列化。
- **前端版本指纹与安全自动刷新（#559、#823）**：服务端按全部前端静态资源与页面模板内容计算 12 位短哈希（`collect.ui_version()`，随 `collect.asset_sig()` 与静态资源/HTML 壳同一缓存同步更新，纯后端改动不变），在所有已登录响应（含 `304 Not Modified`）统一附带 `X-Labmon-UI-Version`（未登录请求不发送），并在 `/` 与 `/p/<id>/` 的 HTTP HTML 壳中写入 `<meta name="labmon-ui-version">` 锁定首屏基准。工作台、项目页与单机视图经 `common.js` 共享同一套逻辑：轮询发现响应头版本变化时，页面空闲（无打开弹窗/抽屉、焦点不在输入控件、无拖动、无待提交防抖写入与在途写请求）直接经带 `_ui` 缓存破坏参数的 `location.replace()` 绕缓存刷新（服务端对带 `_ui` 的 `/` 与 `/p/<id>/` 请求跳过 `304` 并下发 `Cache-Control: no-store`，加载后由 `uiReloadCleanUrl()` 静默清理地址栏中的 `_ui` 参数）；用户正在操作时不打断，顶部浮出温和提示条并在关闭弹窗、失焦或写入结束后自动刷新（若后续轮询回到当前版本则自动清除待刷新状态与提示条）；通过 `sessionStorage` 记录目标版本防止缓存异常引起刷新死循环，并在 `pageshow`（`event.persisted`）bfcache 恢复时通过轻量 `HEAD /api/me` 核对版本。
- **敏感接口严格不缓存**：`/login`、`/api/login|setup|logout|password|tokens/add|users/*`、`/api/me`、`/api/admin/backup` 等敏感与写接口及非 200 响应一律保持 `Cache-Control: no-store`。

## 普通用户看到的

- `/` 与 `/overview.json`：按白名单取（`users.view`，#17、#211、#441、#442、#518），快照以后新加的字段默认不给普通用户。原样给 `generated`、`lan`、`event_kinds`；`projects`、`archived`、`regs` 按可见范围过滤；刚结束的临时实例记录 `ephemeral_ended`（#677）只留本人项目的（管理员按 `users.admin_projects`）；`sched`（`overview.sched_view` 在多算力池共存时聚合全部活跃池成员主机的全量 `use` 与竞争期 `cuse` 用量、占卡、排队与加权人员权重，不含池外/借用机，#683/#797/#800）仅留本人项目并附全站同口径活跃人数 `people_n`、竞争期总用量分母 `cuse_sum`、纯布尔竞争态 `contended` 及竞争期活跃人数 `cpeople_n` / 竞争期活跃总权重 `cpeople_w`（存在自定义全量人员权重时另附纯匿名 `people_w`，不泄露他人项目名、权重或排队状态，#441/#455/#797/#832）；`colors` 只留自己的项目；`server` 只给 `role` 和一句通用的备用提示；
  - `hosts`（`users._clean_host`，#442、#518）：仅保留可见主机并彻底裁剪他人项目明细：`running`/`external` 中的非本人任务脱敏为匿名资源占位（`other: true`、`project: null`、`name: null`，仅留卡位、资源用量、记账（含显存让出时刻 `vrel`，#582）、起跑时刻与独占/占位标记供页面画「他人占用」与水位，剥离命令、路径、日志与链接）；`waiting`/`queues`（`dur` 仅保留当前在跑本人任务）/`todo`/`plan.lanes`/`voided`/`throttle.over`/`local.jobs`/`shared_lists`（算力池共享清单，#581）/`overrides`（他人 `pause`/`focus`）仅留本人项目（本人条目的 `with_gpu`/`with_host`/`pos.behind`/`plan.lanes[].jobs[].after` 中的他人任务名同步脱敏）；前端零消费的后端内部字段 `status.offers`/`status.pool_heads`/`status.reg_idle`/`status.dep_miss`/`status.shared_room`/`status.pool_holds`（`users.VIEW_INTERNAL`）与顶层 `notice_groups` 在视图层彻底剔除（不改落盘快照）；`share`（含 `use`/`cuse`/`run`/`wait`）仅留本人项目并附匿名分母 `use_total`、`cuse_total` 与纯布尔 `contended`（管理员 `exclude_projs` 裁剪同步过滤 `cuse`/`wait`）；`storage` 与 `work_disk` 仅留本人项目、公共目录与汇总数字；`log` 置空、`done` 仅留本人项目并截留最近 20 条、`status.disk.now` 置空、`watchdogs` 置空、`borrow` 裁剪他人项目与 `away`、`gpu_procs` 仅保留保活与本人任务进程（他人任务标 `other_job`、外部进程剥离进程名与 PID）；另附纯数字 `status.other_load` 供 `labmon status` 汇总他项负载；
  - `occ`（`users.clean_occ`，#442）：`/overview.json` 与 `/p/<id>/events.json` 共用唯一脱敏入口，本人条目原样保留（`after` 中的他人前置任务脱敏），非本人条目仅保留时间区间、卡位与状态，`p`/`n`/`lane` 脱敏为 `null`/`"他人占用"`/`null`（`other: true`）并剥离 `after`；`/p/<id>/events.json` 同时按本人项目过滤 `colors`；
  - `disk`（`disk.person_storage`）：保留总盘概况、历史、提醒线、扫描进度与总盘告警（`low`、`soon`），并补充本人名下目录（`owners`，除匹配 `fleet_person` 外，在严格防撞名越权前提下兼顾匹配未被归属给他人或公共的一级账号同名目录，#549）、本人颜色与本人告警（`burst:<人>`、`over:<人>`）；`ours` 只留自己项目的目录与按项目的汇总（`ours.projects`，#53），扫盘的主机可见时才给 `scanner`；屏蔽他人目录、公共目录明细、全组名单 `names`、归属表 `owners_set` 与正在扫的路径 `now`；
  - `fleet`（`users._self_fleet`）：账号绑定了组内人员且名下持有服务器时，下发 `scope = "self"`、仅含本人持有的 `servers`（含每台 `manage` 接入状态）与 `mine`，`ops = None`、`holders = []`、`quota = None`；借出期间保留借用人名（`borrow.by`）及时间，屏蔽对方项目（`borrow.for`）、`away`、`reserve`、`using`、`lease_cut`，并脱敏借用方任务的进程命令行、路径与 PID；未绑人或名下无服务器时为 `null`；
  - `pool`（`pool.summary`，#212/#455/#548）：账号属于至少一个共有型算力池时，下发所属池的聚合概况（在线主机/GPU/运行排队与共享队列统计 `queue`，主机摘要含只读聚合 `util`/`vram_used_mb`/`vram_total_mb`，剥离原始 `members` 列表，只读保留本池 `member_weights` 与 `shares` 成员份额分布供前端渲染）；非池成员为 `null`；
  - `notices`（给系统通知的提醒）、`wake`（给实验会话的消息）、`hostcheck`（看板服务所在机的体检，#166）给空值。`/` 现渲染（`collect.render_page`），不发磁盘上带全量数据的 `index.html`。
- `/records.json`：支持 `?cat=&host=&who=&q=&before=&limit=&cats=&to=&ncat=&nres=`（其中 `to`/`ncat`/`nres` 为推送分类 `cat=notify` 的目标成员、推送类别 tag 与结果状态子筛选，并纳入响应缓存键，不影响 `cats` 顶栏各分类计数，#812）。对普通用户，去掉平台操作、保活、借用、共享盘、账号、看板服务体检这几类，组内服务器的掉线与恢复，以及与组内某人有关（`who`）的（`users.visible`）；推送审计（`kind` 为 `notify` / `session_notify`）严格按 `to == 本人账号`（大小写不敏感）隔离，绝不泄露他人推送与任何密钥；在 `users._related` 中，凡带有非空项目归属（`project`、`schedule_project`、`projects`、`override` 的 `guest` 目标）的记录以及共有池事件（`kind = "pool"`），必须命中本人项目才放行，严禁仅凭共享主机放行他人的 `start`/`done`/`failed`/`kill`/`queue_edit`/`override` 等事件；无项目归属的纯主机事件（如 `host_down`/`host_up`/`container_new`/`gate`）按可见主机放行；两样都未标记的全局记录仅供管理员查看（#442）。管理员在「记录 → 推送」中可查看全部成员收到的系统推送与会话推送（仅脱敏摘要与目标账号，绝不暴露任何推送密钥/token）。
- `/api/hosts`：返回 `host_kind`（`"public" | "personal" | "owner_shared"`）与脱敏 `shared_count`（#481）；仅对该机具管理权者（`users.can_manage_host`：个人主机仅机主本人、非个人主机仅管理员）返回 `users` 与 `ssh_key_fp`，非机主（含被共享管理员）一律脱敏；普通用户仅列获准使用与所属共有池的主机及所属池定义，且共享/借用主机的 `borrow` 按 `SELF_BORROW_KEYS` 裁剪（剔除 `for`/`away` 等他人明细，#442）。
- 工作台只列自己的项目（含已归档的项目）和获准使用、所属共有池或自己的项目有车道的主机。登记视图只列自己的清单；调度卡仅列自己的项目（附匿名全站活跃人数 `people_n` 与竞争期活跃分母 `cpeople_n`/`cpeople_w` 计算本人竞争期份额，多人活跃/存在竞争时顶部紧凑露出「我的竞争期份额」，项目行仅多项目时展示本人内部分配，名下无调度项目时隐藏调度卡，#441/#832）；可见主机上的他人任务在页面表格、资源条与时间线中统一显示为「他人占用」，不暴露他人项目名、任务名、命令与日志（#442）。

### 普通用户的对象权限

- 第一次推一个新项目时成为项目主人。已登记项目的读取、推送、等待、立即采集、项目级暂停与优先、配置、归档和恢复都要核对主人。没有有效主人账号的项目归管理员。管理员改主人后，下一次请求按新主人核对。
- 主机清单的自用主机项可写 `users = ["账号名"]`，按账号名授权。带主机的调度指令及 `worker status`、`fit`、`project init` 都要通过主机权限核对。只能开放经 SSH 访问的远端主机。本机执行型主机和回环 SSH 主机仅供管理员使用。同一台远端主机上的任务以共享的系统账号运行，只给可以相互信任的人开这台主机。获准的已归还主机可通过代办移除该账号自己项目的登记。
- 共有型算力池入口 `pool` 与 `pool:<id>` 按用户有权池解析（`config.resolve_pool(..., who=who)`，[fleet.md「算力池」](fleet.md#算力池)）：管理员视角下裸 `pool` 指向 `[pools.pool]` 或全局唯一池；普通用户视角下先经 `pool.user_pools` 筛出本人有权池再解析——仅属 1 个池时裸 `pool` 自动指向该唯一池，属多个池时报错仅列有权池（绝不泄露无权池 ID），属 0 个池或访问无权命名池统一回 403（防枚举）。池成员同时获准只读查看所属池内主机（`status`/`fit` 与页面主机页），当池为 `exclusive = true`（缺省）时，`worker add <单台>`、`POST /reg/move` 与 `POST /project/compute` 勾选单台对所有人（含管理员）一律拦截并引导改用池入口。
- 同盘域入口 `domain`（#671 B4，[worker.md「共享队列」](worker.md#共享队列)）：`queue new|move|par|ls|add|rm|kill|retry`、`worker add|rm`、`reg/move` 的主机都可写 `domain`（`move` 的目标写 `domain:<清单>`），登记落在项目的域盘的 `hosts/domain/shared/`（`pool.domain_home`：已有域登记就是登记所在的那块盘，看、调已有清单与新建都只在这块盘上；还没有时按可用算力，要都在一块盘上。可用算力里已没有这块盘上的主机时新建被拒，定不了盘时回 409 或 `usage` 说明原因，[worker.md「共享队列」](worker.md#共享队列)）。鉴权按项目（`need_project` 与 `projects.check_compute_target`），不按主机；领它的主机由看板按项目可用算力写进各台的 `claim`。

## 管理员工作台隔离与个人私有主机边界（#479、#550）

- **管理员日常工作台防打扰边界（`/`、`/overview.json`、`/records.json`）**：按 `users.admin_projects(who)`（本人名下项目 + 历史无主项目）裁剪 `projects`、`archived`、`disk.ours`、`notices` 与 `wake`（且严禁写入 `access` 字段）；排除他人个人私有主机（`config.is_other_private_host`）与非管理员项目的临时/Colab 主机；`/` 一律现渲染，不再回退读取磁盘上未过滤的静态 `index.html`。
- **管理员公共/算力池资源占用全透明（#550、#859）**：在管理员可见的非隐藏公共主机与算力池主机上，`hosts`（`users._clean_host(..., admin=True)`）、`occ`（`users.clean_occ(..., keep_others=True)`，含 `/api/overview/occ.json` 与 `/p/<id>/events.json`）、`sched`（`users._clean_sched(..., keep_others=True)`）、`pool.pools[].queue.items`（`pool.summary`，池级去重排队明细）与 `regs` 保留各人各项目的真实在跑/排队/等待/推演/已完成/份额与待放清单明细；视图层补齐对应 `colors` 并仅向管理员下发轻量 `proj_meta`（`{pid: {"title", "person"}}`，普通用户快照绝不返回）。普通用户在 `hosts[].status.waiting` 与 `pool.pools[].queue.items` 中对非本人等待/排队任务经严格白名单 `users._anon_waiting` 脱敏为 `other: true` 匿名占位（仅保留排位/屏障、所需卡数与独占标记、安全通用短状态码/短文案、`since`、`start` 与可见主机落点，绝不泄露他人项目名、任务名、路径、原始 `why` 或不可见借用主机）。所有视图缓存键（`_overview_cache_parts`、`_vis_cache_parts`）均严格包含 `(who.name, who.role)`，且所有投影路径绝不原地修改共享 `snap`，确保管理员与普通用户零缓存串味、零数据泄露。
- **完整保留管理员运维视图**：`fleet`（SCM 组内服务器全量）、`pool`（共有算力池管理、成员、权重、共享队列统计与池级去重排队明细 `queue.items`）、`disk`（共享盘全局，`#/disk`）、`hostcheck`、`server`、`avatars`、人员与账号管理（`GET /api/users`、`#/people`，含账号名下项目汇总与项目移交/删归档等后台操作）、问题报告与部署体检均完整保留。
- **组内使用记录与三套按人用量口径（#716）**：基于 `caps.host_caps(h)`（`tenancy == "public"` 且通过 `FEATURE_NEEDS["fleet_usage"]`），公共固定机（SSH / Agent / 外租公共机）随采集记入 `fleet/hours/<id>.jsonl` 与 `fleet/series/<id>.jsonl`，在 `fleet.holders`、`GET /fleet/person/<name>.json` 与 `GET /fleet/<id>.json`（仅管理员可见公共固定机曲线，普通用户经 `users.need_holder` 仍仅限本人持有的 SCM 服务器/自用主机）按实际在跑 GPU 任务的所属人员汇总；个人私有/个人共享机（`tenancy` 为 `personal` / `owner_shared`）与临时实例（`ephemeral`）在写入与读取两侧均严格排除出组内公开使用记录，仅本人可见。三套按人用量口径各自独立：组内使用记录（整机每小时采样，SCM 机 + 自用机 + 公共固定机）、SQLite 任务用量与公平份额（worker 放行任务卡·时与峰值，算力池只计池内成员主机）、Colab 个人用量（`my_colab` 按规格时长/卡·时/CU，仅本人可见）。
- **个人独立主机所有权与使用权正交解耦（#479、#481）**：公共固定独立机一律要求 `owner` 留空（`config.is_public_standalone`）；凡填了 `owner` 的独立主机与 `member_auto` 均属个人主机（`config.is_personal_host`），经 `config.is_other_private_host(h, who)` 统一判定——未显式列入 `users` 的他人（含管理员）完全不可见、不可用；被机主显式列入 `users` 的被共享成员（含被共享管理员）仅具受目录围栏隔离的使用权与任务匿名脱敏视图，**零主机管理权**（`users.need_external_host` / `need_host_manage` 对 `hosts/external/*`、`worker start/stop/limit`、`override drain/undrain`、`host return/restore` 均 403；`worker clean` 限本人 `--project`；`worker status` 走脱敏 `_worker_status_text`；`queuectl.user_root_prefix_for` 在个人独立机按 `who != owner` 强围栏不豁免管理员且不受机主 `allow_outside_root` 豁免）；个人独立机统一开启 `LABMON_RESTRICT_PROJECTS=1` 并随 `sched.json` 下发全部授权账号项目集合 `allowed_projects`；`config.set_host_users(removing=False)` 一律跳过个人主机防误删他人共享（仅 `users.remove` 删号 `removing=True` 照常清理）。其掉线/恢复/租期提醒不进全局 `notices`，项目缺文件告警经 `per_user` 定向推给项目主人本人。
- 增加、搬动登记还要核对项目主人、目标主机及清单是否已登记在别的项目名下。移除登记要能在看板上查到这条登记属于自己的项目。刚登记的清单还未采集到时，等下一轮再试。普通用户增加、移除、搬动登记或归档时，远端 worker 也要核对登记归属。旧版 worker 会拒绝这些操作，请管理员更新。
- 整台主机或全局的操作仍由管理员执行。

页面知道“我是谁”：看板服务发页面时把 `users.me` 的结果填进 `let ME = …`（与 `GET /api/me` 同一份），页面上按它藏按钮（`common.js` 的 `canOps`、`canWrite`、`canWeight`、`canUseHost`）。

## 账号接口（JSON，都过防跨站检查）

| 请求 | 回 |
|---|---|
| `POST /api/login {"name", "password"}` | 种会话 Cookie，`{"name", "msg"}`；若口令未过但精确匹配该账号真实未过期设置码（锁内复核未锁定且 `setup` 未变更），回 `409 {"error", "need_setup": true}`（已过期回 `400 {"error", "setup_expired": true}`），不计错、不消耗码、不回传原文 |
| `POST /api/setup {"name", "code", "password"}` | 用设置码设口令并登录，同上 |
| `POST /api/logout` | 删掉这个会话、清 Cookie |
| `GET /api/me` | `{"name", "role", "role_name", "scopes", "via", "entry", "entry_name", "admin", "ops", "write", "account", "avatar_v"（本人自定义头像版本哈希，未设为 `null`，#458）, "fleet_person"（本账号绑定的组内人员名，#211）, "commit"（在跑的代码是哪个提交，#164）, "started"（服务启动时刻）, "ephemeral_urls"（可选海外推模式边缘入口列表，未配置时为 `[]`，不含任何凭据，#435）}`；普通用户另有 `own`（项目 id）、`hosts`（获准使用的主机 id）、`pools`（所属有主机共有池的入口列表，如 `["pool"]` 或 `["pool:a100"]`）与 `pool_member`（是否为算力池成员）；浏览器会话另有 `sessions`、`tokens`、`token_scopes`、`scope_info`、`push`（打码的推送摘要，含当前静音类别 `mute`、按角色过滤的可选类别元数据 `cats`、实验会话主动推送规则 `session` 与实时命中/节假日状态 `session_status`，#352、#370） |
| `POST /api/password {"old", "new"}` | 改口令：别的浏览器都要重新登录，这个不用；令牌不受影响 |
| `POST /api/account/avatar {"data"}` | 上传或更新本人自定义头像（#458，仅浏览器会话且过 `lease.need`）：`data` 为 Base64（可带 `data:...;base64,` 前缀，服务端忽略客户端 MIME）；纯标准库校验体积 ≤ `128 KiB`、魔数仅放行静态 PNG / JPEG / WebP、解析真实帧头强制 `1 <= w, h <= 512`（严拒 SVG/HTML/GIF/动图/截断图）；原子落盘到状态目录 `avatars/<sha256>.<ext>`（权限 `600`），返回 `{"avatar_v", "ext", "width", "height", "msg"}` |
| `DELETE /api/account/avatar {}` | 清除本人自定义头像并恢复默认文字缩写（#458，仅浏览器会话且过 `lease.need`）：同步删除磁盘文件并清空 `avatar_v`/`avatar_ext` |
| `GET /api/avatar/<name>` | 按账号名大小写不敏感读取自定义头像（#458、#487，必须已登录；`/overview.json` 的 `avatars` 显式区分 `users` 与 `people` 映射以消除账号名与人员名同名歧义，对所有已登录用户共享全站已设头像映射）：所有已登录用户均可读取任意已设头像账号的头像，未登录 `401`，不存在或未设头像统一 `404`；成功返回服务端识别真实 `Content-Type` 与 `X-Content-Type-Options: nosniff`、`Content-Security-Policy: default-src 'none'; sandbox`、`Cache-Control: private, max-age=86400`、`ETag`（支持 `304`） |
| `POST /api/tokens/add {"name", "scopes": [...]}` | `{"token"（原文，只这一次）, "id", "name", "scopes", "until", "msg", "commit"}` |
| `POST /api/revoke {"id"}` | 吊销自己的一个会话或令牌（`id` 是列表里给的前 12 位） |
| `GET /api/users` | 各账号：角色、口令设了没有、设置码到何时、锁到何时、最后用、会话与令牌（只有 id 与摘要）、项目、能用的主机、所属共有算力池 `pools`、推送是否已配置、组内人员对应 `fleet_person`（只认账号库的绑定，没关联的为 null，#19）与对应错误 `fleet_person_error`（两个账号绑了同一人、名字不合法），以及名册与已匹配的当前人员 `people`、可开通账号的人员 `person_choices`。清单读取失败时返回 `people_error`，已有明确关联仍可管理 |
| `POST /api/users/add {"name", "admin", "person"}` | 必须给出已登记、尚未绑定的人员 `person`，成功时返回一次性设置码 `code` 和提示 `msg`。重复绑定返回 409 |
| `POST /api/users/role {"name", "admin"}` | 设为或撤销管理员 |
| `POST /api/users/reset {"name"}` | `{"code", "msg"}`：原口令与这人的会话、令牌立即失效（#18） |
| `POST /api/users/revoke {"name", "id"?}` | 吊销这人的一个会话或令牌；不给 `id` 是全部 |
| `POST /api/users/remove {"name"}` | 删账号，连同它的会话、令牌、人员绑定、能用的主机、项目归属与推送配置（同名新账号不继承；主机清单只改 `users`，#19） |
| `POST /api/users/hosts {"name", "hosts": [...]}` | 更新这名普通用户可用的主机 |
| `GET /api/pools/options` | 共有型算力池管理候选数据（仅内网管理员、`admin=True, lan=True`，不随公网平台许可开放）：最新池定义（含 `user_root_prefix`、`member_weights` 与没跑完的清单条数 `lists`：共享队列里的加还没迁的整条清单，`pool.pool_activity`）、`[[hosts]]` 候选主机（含 `worker_home`、`gpus`、已属池、不可入池原因及是否源自组内服务器/可否撤回常驻 `from_fleet`/`can_demote`/`demote_why`）、尚未接入 `[[hosts]]` 的 `[[fleet.servers]]` 组内服务器只读摘要（`fleet_servers`，含持有人、平台池、状态、原因与可否登记常驻 `can_promote`，零 SSH）与已开通普通账号 `users` 及管理员列表 `admins`；绝不向普通用户下发（#240、#330、#434、#455） |
| `POST /api/pools/save {"id", "label"?, "hosts": [...], "members": [...], "member_weights"?: {user: weight}\|null, "exclusive": bool, "user_root_prefix"?: str\|null, "create": bool}` | 新建或编辑 `hosts.toml` 的 `[pools.<id>]`（仅内网管理员、`admin=True, lan=True`，过服务租约 `lease.need`，备用机回 409）；复用 `config.pools` 强校验（含 `user_root_prefix` 绝对路径校验、`member_weights` 范围 `0 < w <= 1000` 校验并自动归一化清理非池成员与等于 `1` 的默认项，以及同 `worker_home` 提示）、核对成员账号存在并拦截仍有未完成清单时的跨 `worker_home` 切域；池只用共享队列（#671 PR4a），没有调度方式开关，旧配置里的 `shared = …` 保存时去掉；不支持入池的主机（独立/出站 Agent/借用机等）统一由 `caps.supports(..., "pool_join")` 返回自然中文拒绝原因（[workbench.md「主机能力对照表」](workbench.md#主机详情抽屉这台能做什么与主机能力对照表690-u4)），成功后若有实际变动则按权限隔离经 `records.tell(project, "pool", …)` 通知该池成员与管理员名下未归档项目（绝不向非成员普通用户项目泄露），唤醒全局采集并记 `config` 事件，回 `{"pool", "changed", "msg"}`（#240、#249、#330、#455、#737） |
| `POST /api/pools/remove {"id", "force"?: bool}` | 删除 `hosts.toml` 的 `[pools.<id>]`（仅内网管理员、`admin=True, lan=True`，备用机回 409）；共享队列里仍有没跑完的清单时默认拒绝（409），`force=true` 可移除段落而不中断在跑任务（残留的清单仍可经 `labmon worker rm pool:<id> ROOT JOBS` 按快照共享域撤回），成功后经 `records.tell(project, "pool", …)` 仅通知原池成员或管理员名下未归档项目，唤醒全局采集并记 `config` 事件，回 `{"msg"}`（#240、#249） |
| `POST /api/fleet/promote {"id", "confirmed": true}` | 将 `[[fleet.servers]]` 中未借用、尚未登记为常驻 `[[hosts]]` 的组内服务器一键登记为常驻主机（仅内网管理员、`admin=True, lan=True`，过服务租约 `lease.need` 与 `HOSTS_LOCK`，备用机回 409）；显式要求 `confirmed=true`（已与持有人说好），自动继承模板/`[fleet]`/`[[fleet.servers]]` 的 SSH、端口、显示名、`worker_home`、`ka_bin` 等字段与 `worker = "auto"`、`share = "pool"`，经 `config.add_host(..., allow_fleet_id=True)` 原子写入并记 `config` 审计事件、唤醒采集，回 `{"id", "msg", "host"}`（#434） |
| `POST /api/fleet/demote {"id"}` | 撤回源自 `[[fleet.servers]]` 的常驻 `[[hosts]]` 登记（仅内网管理员、`admin=True, lan=True`，过服务租约 `lease.need` 与 `HOSTS_LOCK`，备用机回 409）；要求目标同时属于 `[[fleet.servers]]` 与 `[[hosts]]`、已不在任何共有算力池且无活跃在跑/排队任务或未完成登记队列，经 `config.remove_host` 原子移除并记 `config` 审计事件、唤醒采集，回 `{"id", "msg"}`（#434） |
| `POST /project/owner {"project", "owner"}` | 换项目主人；`owner` 为空时归管理员 |
| `POST /api/push {"push"?, "bark" 或 "ntfy"?, "mute"?, "session"?, "keep_credentials"?, "clear_secret"?}` | 保存自己的推送，回 `{msg, push}`（`push` 含 `session_quota: {used, limit}` 展示 24 小时会话推送已用量）；显式传 `push` 为空时移除。Bark 段填 `key`（误贴与当前生效 `server` 一致的完整链接时经 `push.normalize_bark_key` 自动提取设备 key，异服链接或非法含斜杠值明确拦截），可选 `server`、`encrypt_key`；ntfy 段填 `topic`，可选 `server`、`token`；可选顶层 `mute`（关闭的推送类别 id 列表：`project_alert` / `host_lease` / `session_action`，管理员另含 `fleet_ops` / `service`，管理员的 `project_alert` 同样生效于本人与无主项目，缺省全开，#352、#489）与 `session`（实验会话主动推送白名单与时段规则 `{projects, tz, cn_holidays, windows}`，默认关闭 `projects = []`，#370）；仅传 `{"mute": [...]}`、`{"session": {...}}` 或同渠道带 `keep_credentials: true` 时保留已保存的密钥原文与自建 `server`、只更新对应字段；同渠道传 `clear_secret: true` 可单独清除已保存的 `encrypt_key` / `token`；重设通道/密钥未显式传 `mute` 或 `session` 时自动保留原偏好与 `[session]` 规则，全程绝不回传密钥原文；服务地址限于渠道的官方地址或宿主机管理员 `notify.d/<管理员>.toml` 已配置的同渠道地址（#811） |
| `POST /api/push/test {}` | 用自己的推送配置试发一条（不受 `mute` 开关与 `[session]` 时段限制），回 `{msg}` |

## 客户端分发

- **GitHub 一键安装（主推，#477、#824）**：公开仓库根目录提供轻量跨平台引导脚本 `install.sh`（macOS / Linux / WSL2，支持 `curl -fsSL https://raw.githubusercontent.com/SmallSpider0/labmon-open/main/install.sh | bash -s -- --url <看板地址> [--public-url <地址>] [--ca-file <路径>]`，自动探测 `python3.14`–`3.11`，预检 `venv`/`ensurepip` 缺失时打印清晰中文安装指引，`$PATH` 未含 `~/.local/bin` 时按 `$SHELL` 打印可复制写入 rc 命令与 `~/.local/bin/labmon login` 兜底）与 `install.ps1`（Windows PowerShell，保留 UTF-8 BOM，优先通用 `py -3` 探测覆盖 Python 3.14+，远程支持 `& ([scriptblock]::Create((irm https://raw.githubusercontent.com/SmallSpider0/labmon-open/main/install.ps1).TrimStart([char]0xFEFF))) -Url <看板地址> [-PublicUrl <地址>] [-CaFile <路径>]`，本地下载后支持 `powershell -ExecutionPolicy Bypass -File .\install.ps1 ...`）；自动建立独立虚拟环境从 GitHub 安装 `labmon`（Windows 优先安装原生 `bin/labmon.exe` 绕开 `cmd.exe` 对 `|`/`&`/`%` 的二次转义，失败才回退 `labmon.cmd`）、按与 `client.conf_file()` 一致的路径安全增量更新 `client.toml`（不覆盖已有证书/私钥及其他入口）、同步 `lab-experiments` skill 并运行 `labmon --version` 自检，最后提示用户手动运行 `labmon login`。公网入口零证书直连；内网自签 HTTPS 入口在「我的 → 账号与安装」前置展示 `GET /api/client/ca.crt` 下载按钮并直接拼出带 `--ca-file` / `-CaFile` 的安装命令。
- `GET /api/client/ca.crt`（`read` 权限，未登录 401，免租约只读分发，#477）：仅当看板配置了 `[server].ca_cert` 时，经 `dist.ca_cert` 校验为合法纯 PEM 公钥证书后返回（`application/x-pem-file`，文件名 `labmon-ca.crt`，约 1 KiB，绝不含私钥）；未配置时返回 404，配置了私钥或非法文件返回 503。`GET /api/me` 同步返回无敏感信息的布尔字段 `has_ca` 与双入口根地址 `board_urls`（`{lan, public, public_exact}`，由唯一 `serve.board_urls` 生成，优先取 `[server].public_url`，未配置时回退 `https://{public_hosts[0]}`）。
- `GET /api/client/install.sh?base=<看板根地址>` 下载离线大脚本 `labmon-install.sh`（作为无 GitHub / 离线环境备用，在「我的 → 账号与安装」中默认折叠）。页面传自己的根地址（含公网路径前缀）；服务端检查协议和当前入口的 Host 白名单。脚本内有 wheel 和入口配置：当 `[server]` 同时配置了 `lan_hosts` 与 `public_url`（或 `public_hosts`）时，无论从内网还是公网下载，生成的 `client.toml` 自动把**内网入口排前、完整公网入口排后**写入两条 `[[servers]]`（按规范化 URL 去重，仅配单入口时保持原单入口行为）；只要生成的配置含内网 HTTPS 入口且 `[server].ca_cert` 已配，即随包附带内网 CA 公钥证书并仅绑定到内网 `[[servers]]`（公网项不钉内网自签 CA）；未附时脚本说明私有 CA 的手动配置方式；装好后连内网入口证书校验没过时，命令行（各命令、`labmon login`、`labmon update`）在“连不上”那句后面同样说向谁要哪张 CA、写到 `client.toml` 的哪里（`client.ca_hint`，#96）。脚本绝不包含任何口令、设置码或令牌原文。
- `GET /api/client/wheel` 返回同版本的 wheel，响应头 `X-Labmon-Commit` 是完整提交号。`labmon update` 用命令行令牌取包并安装。包从看板启动时运行的 main 提交构建，版本带提交号。备用入口回 409，客户端接着试下一个入口。更新先验证新版本，再切换命令入口；切换后删掉没有入口指着、也没有进程在用的旧版本目录（看板装的命令行起来就对自己那版加共享锁 `dist.hold_version`，别的会话里还在跑、在退避的旧 `wait` 那版留着；切换前那版也留着，#18）。
- 包里带着配套 skill（`skills/lab-experiments`），以及它链接到的 `README.md`、`docs/*.md`、`examples/`。这些文件按仓库里的相对位置放在包目录下（#57）。安装与更新时，skill 的固定入口跟着命令入口一起切换；多客户端入口覆盖 `~/.claude/skills`、`~/.codex/skills`（或 `~/.agents/skills`）、`~/.gemini/config/skills` 与 `~/.cursor/skills`，缺失与断链默认自动补修，已有旧副本或指向其他位置的软链默认输出告警不覆盖，可用 `labmon update --force-skill` 或 `labmon skill sync --force` 一键覆盖指向当前固定入口；后续新装 AI 客户端后运行 `labmon skill sync` 即可补齐入口；`labmon update` 结尾与 `labmon skill status` 均显式打印各客户端入口体检结果（#335、#824，[README「配套 skill」](../README.md#安装)）。
  `labmon wait` 换了版本时，旧进程把自己那份 skill 的位置交给新进程；新进程逐节比对两份，有改动就报一条 `skill_updated` 并退出 1，没改动就接着等。`labmon update` 也会打出同样一句。
- 已认证的命令行可用 `X-Labmon-Client` 报告完整的 40 位小写 Git 提交号。服务按令牌保存最近一次报告的 `client_commit` 与 `client_seen`，同版本的报告最多每小时落盘一次。账号详情的令牌摘要还带 `client_status`（`current`、`outdated`、`below_minimum`、`unknown`、`inactive` 或空）。
- `[server].min_client_commit` 可选，取运行版本或其祖先的完整提交号。配置后，带版本头的命令行确认低于最低版本时，操作前回 426，正文含 `reason: "client_outdated"`、`minimum`、在跑的提交 `commit` 和更新提示。比不出先后的（`unknown`：不在运行版本的祖先链上，如比看板新、从分支跑、冷备回退后）不拦，只在账号详情标“版本待确认”，`labmon wait` 在 stderr 提示一次（#17）。浏览器与没有版本头的旧脚本照常。登录、账号、更新包、部署与备份入口仍可用。主备切换先于最低版本判定。
- `POST /api/wait` 成功时追加 `commit`、`client_status` 与同源双入口 `board_urls`（`{lan, public, public_exact}`，与 `GET /api/me` 共用唯一 `serve.board_urls`，#867），当客户端 commit 落后且其间存在 `skills/lab-experiments/` 变更时再追加 `skill_changes`（`GET /api/me` 与 `POST /api/project/<id>/check` 同样附加）。用看板安装的客户端发现自己在运行版本的祖先链上且可更新时，会在两次轮询间下载、安装并接着等。该轮有新告警或任务已有终态时，先照原规则退出。收到 426 时，用看板安装的 `labmon wait` 也先下载、安装一次（按 426 给的 `commit` 核对版本），装好接着等；装不成或不是看板安装的，以 5 退出，原因 `client_outdated`（#17）。若本地 skill 入口异常或未能立即换版但存在服务端 `skill_changes`，`labmon wait` 在 stderr 给出简短防刷屏提示引导更新并重读 `SKILL.md`（#335）。自动更新装不上的同一版（venv、pip 出错，装出来的版本不对）记在数据根的 `update_failed.json`，隔 1 小时再试、每再失败一次翻倍、最多隔 1 天，没到时候不下载、照报上次的原因；手动 `labmon update` 照常试，装成了清掉（#18）。
- **精确公网入口自动同步（#867）**：当看板配置了 `[server].public_url`（`board_urls.public_exact == true` 且通过公网 HTTPS 安全校验）且客户端本机已存在 `client.toml` 时，`labmon update`（收尾拉一次 `GET /api/me?primary=1`，跳过备用节点并绑定主看板）与 `labmon wait`（连上已认证主看板拿到 `POST /api/wait` 响应后进程内去重同步，旧看板响应不含 `board_urls` 时绑定刚响应 wait 的主看板最多兜底拉一次 `GET /api/me?primary=1`）经 `client.sync_public_server()` 复用唯一 `dist.merge_client_servers()` / `dist.server_url_key()` 自动无损同步精确公网入口到本地 `client.toml`（与 `install.sh`/`install.ps1` 完全同口径：已有等价地址跳过；存在同主机无路径前缀残缺公网条目时原地升级并保留其他字段与注释；否则末尾追加保持内网在前；双校验后 `0600` 原子写盘，写盘失败静默降级、不中断主流程，且绝不为无 `client.toml` 的宿主机新建文件）。
- 接口演进优先新增字段和路由。已有接口的删改留到各客户端都更新后进行，客户端应容忍附加字段。
- 命令行请求带 `X-Labmon-Client`，值为客户端提交号。服务端对已鉴权且带 `X-Labmon-Client` 的响应统一附带响应头 `X-Labmon-Commit: <running_commit>`，并在 `_client_skill_changes()` 返回非空变更时附带 `X-Labmon-Skill-Changed`（ASCII 安全编码、逗号分隔的相对文件名，上限 512 字节；未鉴权与公开/静态端点不返回）。客户端在唯一 `client.call()` 收到响应头后复用 `client.stale_hint()`，落后时在 `stderr` 打印 1 行 `[labmon] ...`（同进程最多 1 次，不污染 `stdout` / `--json`）；`labmon wait`、`labmon check`、`labmon update` 等显式处理更新提示的入口通过 `client.suppress_stale_hint()` 避免重复输出。`labmon login` 和 `labmon check` 发现版本不同时照常提示运行 `labmon update`。

## 部署接口

部署脚本的远端模式用（#164，[deploy.md「部署」](deploy.md#部署)）：看板服务那份 checkout 只放 main，由它自己快进、自己重启。判断在 `labmon/deploy.py`。

| 请求 | 回 |
|---|---|
| `GET /api/admin/deploy[?diag=1]` | `{"commit"（在跑的）, "started", "head"（checkout 现在的）, "busy"（正在做平台操作的服务器）, "tracebacks"（这次启动以来服务日志里每个 Traceback 的异常行）}`；仅在内网入口可用（`admin=True, lan=True`）。默认无参数时响应与开销完全不变；仅传入 `?diag=1` 时额外附加只读自诊字段 `diag`（`rss_mb`、`gc_counts`、`threads`（活跃线程名/ID/daemon/Linux 累计 CPU 秒数与最多 4 帧 `文件名:行号 函数名`，不含局部变量值）、`caches`（`rows`/`snap`/`sqlite`（内置 SQLite `labmon.db` 存在态、体积、WAL 模式与四表行数）/`disk_view`/`serve` 各缓存与存储摘要）、`top_files`（状态根目录前 15 个最大文件的相对路径与 MiB，跳过符号链接与 `*.lock`，不读文件内容），绝不暴露任何密钥/凭据，#536、#511） |
| `POST /api/admin/deploy {"bundle": git bundle 的 base64}` | `{"old", "new", "commits", "files", "restart", "worker", "msg"}`；不部署回 409 与原因 |
| `POST /api/deploy/tell {"commit", "commits"?, "files"?, "restart"?, "worker"?, "projects"?}` | `{"notified", "skipped", "text", "msg"}`：部署验收通过后经 `records.tell(pid, "deploy", text, src="部署")` 通知未归档活跃项目（`projects` 指定时仅发指定活跃项目）并唤醒全局采集；仅主服务可写，备用看板回 409（#275） |
| `POST /api/report/deployed {"before"}` | `{"rc", "advanced", "pending", "stale", "out"}`：核对全部通过后把 `before` 之前已修复的问题报告推进为已部署并告诉报告人（#657，[问题报告](#问题报告)）；仅主服务 |
| `POST /api/worker/start {"host"}` | `{"rc", "out", "err"}`：拉起这台的 worker（推上去的是 checkout 里 main 上已提交的版本）；`labmon worker start` 与部署脚本（本机、远端模式）都经它 |

- 收 bundle 前查：checkout 在 main、没有未提交的改动、没有进行中的平台操作、没有另一次部署在做。bundle 先 `git bundle verify`，`git fetch` 后要是快进（checkout 现在的提交在新提交的历史里），再 `merge --ff-only`；服务端的 main 有别处来的提交就拒绝，不覆盖。
- 改的文件不全在文档、测试、工具里（`deploy.is_doc`）就重启：收下后起一个线程，平台操作在做就等它做完（最多 30 分钟，等不到记一行日志、不重启），安排了重启就不再开始新的平台操作（与 `fleetops.start` 在同一把锁里判定，免得被几秒后的重启杀在半路；2 分钟还没重启就不再挡），再交给服务管理（`service.restart_later`：Linux 上 `systemd-run` 起的临时单元，macOS 上脱离进程组的 `launchctl kickstart -k`）。
- 每次部署记一行服务日志（谁发起、快进到哪）。
- 改动按在跑的代码（`RUNNING`）算：上次快进了、重启没成的，再部署时补上重启；部署脚本远端模式比先后（快照、worker 状态）按回话的 `Date` 头换到服务端的时钟。

## 项目配置

看板上的项目配置（#161，登记目录里那份，[workbench.md「项目登记与配置」](workbench.md#项目登记与配置)）。实验会话的 `labmon project push|pull`、`labmon wait` 每轮的同步经这两个接口（`projsync._get`、`_put`，#162）。PUT 与 POST 一样过防跨站检查（要 JSON 类型）。

| 请求 | 回 |
|---|---|
| `GET /api/project/<id>/config` | `{"id", "ver", "text", "files": {位置: 版本}, "archived"}`，头 `ETag: "<ver>"`；没登记 404 |
| `PUT /api/project/<id>/config {"text", "files": {done_when 的路径: 内容或 null}}`，头 `If-Match: "<上次同步的版本>"` | 成功 `{"id", "ver", "created", "changed", "archived", "msg"}`，头 `ETag` |

- `ver` 是 monitor.toml 文本的 SHA-256 前 16 位；`files` 的键是登记目录 `files/` 下的位置（`config.done_key`），值是内容的版本。
- 第一次推就是登记（不用 `If-Match`），`meta.json` 记下推的账号（`owner`）。普通用户名下的项目（含已归档的）最多 20 个（`users.USER_PROJECTS`，#18），满了再登记新的回 409，已登记的照常推；管理员不受限。带 `If-Match` 但项目不存在时返回 412，旧会话的推送不能因此创建项目。已登记的：没带 `If-Match` 回 428，与看板上的版本对不上回 412（先 GET 或 `labmon project pull`），两者都带 `{"error", "ver" 看板上现在的版本}`；
  已登记又已归档的 409；配置按 `config.load` 校验不过、id 与地址里的不同、id 写法不对、done_when 的文件超过 1 MiB 或一个是另一个的上级目录回 400。都不写。
- `[[hosts]]` 与 `[[queues]]`（`projects.GUARDED`：连哪台主机、在主机或本机上跑什么检查与 Python、读主机上哪些文件）经接口改要平台操作的权限：管理员、`admin` 作用域、入口获准（`users.can_ops`），
  不然 403，第一次推就带着这两段的同样算改了；按 TOML 解析后比，只动了注释、空白的不算。别的项（标题、计划项、里程碑、告警……）`project` 作用域就能推。
  这是为了 `project` 令牌（不过期、会放在别的机器上）不能借推配置在看板那台机器或服务器上执行命令。命令行也经接口（#162）：改这两段要先 `labmon login --admin`，再 `labmon project push --admin` 从内网入口推（wait 每轮的同步只用 `client.token`，推不上当一条 `sync_error` 报）。
- `files` 里给 null 的删掉看板上那份，没给的不动；配置里不再用到的删掉。推成了当场对齐看板服务里的项目（新登记的开始采集，改了的下一轮按新配置采）。

### 永久删除归档项目

`POST /project/delete {"project": "<id>", "revision": "<归档版本>"}` 仅管理员可用，令牌须有 `admin` 作用域。确认值取自工作台 `archived` 条目的 `revision`，旧条目取 `t` 的字符串。成功返回 `{"msg"}`；项目未归档、归档版本改变、采集仍在收尾或有活动依赖时返回 409。该操作会写入看板审计记录。

## 命令行 `labmon user`

在跑看板服务的这台机器上直接改 `users.json`，只认看板服务的账号本人（文件属主不是自己就拒绝）。用来建第一个管理员、忘了口令时找回、给脚本建令牌；别的在页面「人员与账号（`#/people`）」里做。

```bash
labmon user person <人员名>            # 先登记人员，服务器设置可稍后补
labmon user add <账号> --person <人员名> [--admin]  # 开通并绑定，打出设置码；第一个必须 --admin
labmon user bind <账号> <人员名>       # 为未关联的存量账号补关联已登记人员
labmon user reset <名字> [--keep-tokens]   # 忘了口令：打出新的设置码（这人已登录的浏览器都要重新登录，令牌一并吊销；只是忘了口令的加 --keep-tokens 留着）
labmon user remove <名字>              # 删账号（连同会话与令牌；最后一个管理员删不掉）
labmon user list                       # 列出账号
labmon user token <名字> --scope deploy --name 部署 --out ~/.config/labmon/deploy.token   # 建令牌：原文只写进文件（600），不打到终端
```

## 命令行（#162）

会动东西的命令经看板接口由看板服务做：`wait`、`check`、`collect`、`worker`、`pause|resume|focus|unfocus|drain|undrain`、`project init|push|pull|archive|restore`、`borrow`、`host`；
实验会话要读的也都有命令（#52，会话不开浏览器看页面、不自己 curl）：`status`（项目现状）、`disk`（项目的磁盘）、`records`（项目的记录），见下面[只读命令](#只读命令52)。
在哪台电脑上跑都一样，不读写本机的状态、不直接写主机清单、不直接 ssh（客户端 `labmon/client.py`，看板那边的做法 `labmon/api.py`、`labmon/waits.py`）。
**输出与退出码与以前在本机做的一样**：看板回 `{"rc", "out", "err"}`，命令行原样打到标准输出、标准错误，按 `rc` 退出（`usage` 是参数错，退出码 2）。
另：连不上看板服务退出码 2（试了 15 秒），看板拒绝（没登录、令牌没这个权限、配置不对、项目没登记）打它说的原因、退出码 3。

只在看板服务那台机器上用、不经接口的（管的是那台机器上的状态与秘密）：`serve`、`service`、`user`、`secret`、`notify test`、`hostcheck`、`server maint|lease|restore`、`backup make`、`fleet`、`render`。

### 连哪个看板：`client.toml`

`~/.config/labmon/client.toml`（环境变量 `LABMON_CLIENT` 可改）。`[[servers]]` 依次试，内网入口写在前面；没有这个文件时连本机的内网入口（`config.lan_url`：看板服务就在这台时不用写）。

```toml
[[servers]]
url = "https://dashboard-host.lab:8443"             # 内网入口
ca = "~/.config/labmon/dashboard-host.crt"          # 内网入口的证书（钉住这一张，同部署脚本远端模式的 ca）

[[servers]]
url = "https://203.0.113.7/labmon/"        # 公网入口：TX 上 nginx 的路径前缀
cert = "~/.config/labmon/tx-client.crt"   # TX 要客户端证书时
key = "~/.config/labmon/tx-client.key"
```

- 做两遍也没事的请求（读、`wait` 的长轮询）连不上（含 502/503/504）就退避重试（1、2、4…最多 15 秒一次）；会改东西的只在请求根本没送到（连接被拒、找不到主机、502/503）时重试，回话断在半路的不重试，打一句“不知道做成没有”。
- 若本机旧版 `client.toml` 仅写了内网入口或无路径前缀的残缺公网域名，只要看板配置了 `[server].public_url`，在任意一次 `labmon update` 或 `labmon wait` 连上主看板后会自动补齐/升级精确公网入口（保留原内网条目、`ca`、注释与 `600` 权限），切到校外断局域网即可自动回退公网（#867）。
- 备用的看板服务（[服务租约](deploy.md#主与备用服务租约)）回 409 `standby`：没做，接着试下一个地址；都是备用就照实打出主是谁、退出码 3。
- 一律直连，不走代理：环境变量 `HTTPS_PROXY`、`HTTP_PROXY`、`ALL_PROXY` 与 macOS 系统设置里的代理都不读（`client.opener`，#195）。Claude 应用里 `HTTPS_PROXY` 指向本机的 Clash、`NO_PROXY` 不含 10.x 时，照它走连内网入口握手会被断。部署脚本（远端模式）与 `labmon backup pull` 连看板同样直连。

### 令牌：`labmon login`

```bash
labmon login                 # 问名字与口令（不回显），建一个 project 令牌存进 client.toml 旁边的 client.token（600）
labmon login --admin         # 另建 1 小时的 admin 令牌存进 admin.token（不覆盖 client.token）
labmon url [项目 id] [--json] # 看板入口链接（每个入口一行）；合并服务端 ephemeral_urls、本地公网入口与 board_urls.public 拼出 Colab LABMON_URL（board_urls.public_exact 为假且本地已有同主机带路径前缀公网入口时不拼残缺地址；连不上静默降级离线可用，#435、#851、#863）
```

- 用哪个令牌：环境变量 `LABMON_TOKEN` › 要管理员的命令（与 `labmon project push --admin`）先用 `admin.token` › `client.token`。令牌只放在 `Authorization` 头里。
- 看板这台机器上不想输口令的：`labmon user token <名字> --scope project --out ~/.config/labmon/client.token`。
- 没带令牌、令牌不认（看板回 401）：命令行在看板说的原因后面接一句这两条路（交给用户做，路径按 `LABMON_CLIENT` 取；要管理员的命令指到 `labmon login --admin`；设了 `LABMON_TOKEN` 的说换掉或去掉它），退出码 3（`client.login_hint`，#191）。
- `admin.token` 过期提示（#136）：`labmon login --admin` 会在同目录旁记 `admin.token.meta`（权限 600，仅记录到期时刻与 `admin.token` 的修改时间，不存令牌原文）；过期后要管理员的命令直接提示过期时刻与重跑 `labmon login --admin`，不再先发一次请求拿到含糊的 401（设了 `LABMON_TOKEN` 或外部替换了 `admin.token` 时不拦截）。
- **`project` 令牌做不了的**（403，打一句“这类事要管理员在内网入口做（看板页面上，或 `labmon login --admin` 后再跑）”）：`borrow`、`host return|restore`、`drain|undrain`、对集群机/公共固定机/他人主机的 `worker start|stop|limit`，以及推改了 `[[hosts]]`、`[[queues]]` 的配置。普通用户对自己名下的个人/外租独立外部主机可直接用常规 `project` 令牌执行 `worker start|stop|limit`（#483）。

### 命令行用的接口

| 请求 | 回 |
|---|---|
| `POST /api/wait {"project", "jobs", "watch", "hold", "extra", "rid", "session", "wid", "take"}` | `{"new": {键: 文字}, "jobs": [{"name", "st", "text", "final"}], "watch", "done"}`（`waits.wait`） |
| `POST /api/project/<id>/check {"text", "probe"?}` | `{"rc", "out"（默认紧凑校验摘要：几台主机、几条清单通过校验；`probe=true` / `--probe` 打印各主机完整探针规格 JSON）, "err", "after"（同步状态那行之后的几行）}`；配置不对 400。普通用户看到的 `out` 里，没开给他的主机只有一行“没开给你用”，不列连接信息与探针规格（#16、#200） |
| `POST /api/project/init {"host", "name"}` | `{"rc", "out", "err"}`（`api.project_init`）：`host` 支持单台主机或共有算力池入口 `pool` / `pool:<id>`（经 `resolve_pool(..., who=who)` 解析并由 `via_candidates` 选在线健康机，SSH `255` 自动回退同池下一台）；若命中普通用户目录围栏 `user_root_prefix`（支持 `{user}`、`{user_lower}`、`{person}`、`{disk_dir}` 占位符），在 `<user_pref>/projects/<name>` 建目录、不覆写公共 `README.md`，只读列出 `envs/datasets/weights` 并附上传指引 |
| `POST /api/notify/send {"project", "message", "title"?}` | `{"rc", "sent", "suppressed", "code", "reason"?, "next_window"?, "next_window_text"?, "to"?, "project", "out"?, "err"?}`（`service.send_session_push`，#370/#812）：实验会话主动推送（CLI：`labmon notify send <消息> [--project <id>] [--title <标题>] [-c monitor.toml]`）；策略拦截（未配置/关闭/静音/项目不在白名单/不在允许时段）返回 HTTP 200、`rc = 0`、`suppressed = true` 且不消耗配额；命中同 `(接收账号, 项目)` 10 分钟冷却或 24 小时上限（普通 30 条、管理员 100 条）写入 `suppressed`（`cooldown`/`quota_day`）审计并回 429（不耗配额）；远端通道失败回 HTTP 200、`rc = 1`（不重试、不耗配额）；正文推到手机时经 `push.body`，过长的截短并注明“详见看板”（#702）；全量绑定 `category = "session_action"` 写入 `session_notify` 审计（归入记录页「推送」分类，保留 30 天、不含密钥） |
| `GET /api/queue/ls?project=&host=&jobs=&root=` | `{"ok", "project", "queues": [{"host", "root", "jobs", "project", "pool", "par", "rows": [{"name", "status", "line", "host"?}], "counts"}], "out"}`（`queuectl.ls_queues`，#304）：按共享域合并单条 SSH 读取已登记清单与状态；`status` 为 `pending`、`running`、`done`、`failed`、`verify`（算力池共享清单里结果未知、等显式重试的行，#581），在跑的行带 `current` 里放行它的 `host` |
| `POST /api/queue/add {"project", "host", "jobs", "lines", "root"?, "before"?}` | `{"ok", "host", "root", "jobs", "project", "added", "before", "total", "out"}`（`queuectl.add_jobs`）：复用 `worker/queue.py` 与 `worker/deps.py` 强校验（禁多行注入/空行/纯注释/非法名/共有池 `gang=`、禁重名返 409、禁成环返 400），远端 `.lock` 上 `flock` 原子替换并记 `queue_edit` 审计事件 |
| `POST /api/queue/rm {"project", "host", "jobs", "names", "cascade_after"?, "dry_run"?, "root"?}` | `{"ok", "dry_run", "host", "root", "jobs", "project", "removed", "cascaded", "cleaned_marks", "remaining", "out"}`（`queuectl.rm_jobs`，#871）：在远端清单锁内实时核对 `current`（正在运行硬拒 409）；`cascade_after: true` 时复用 `worker.pure.after_closure` 计算同清单未完成行的 `after=` 传递闭包一并移除（严格排除 `afterany=` 与 `.done`，级联命中运行中任务则原子拒绝 409）；未传 `cascade_after` 且同清单仍有未完成行通过 `after=` 依赖待删任务时写前拦截 409 并提示改用 `--cascade-after`；同一原子操作内清理被删行的 `.failed`/`.verify`/`.rc`/`.a<N>.rc`（绝不动 `.done`）并记 `queue_edit` 审计；`dry_run: true` 仅锁内校验并返回预览列表，不写盘、不删标记、不记审计 |
| `POST /api/queue/move {"project", "from_host", "from_jobs", "to_host", "to_jobs", "names", "from_root"?, "to_root"?, "before"?}` | `{"ok", "project", "from", "to", "moved", "before", "reordered"?, "changed"?, "out"}`（`queuectl.move_jobs`，#304、#400）：同项目跨清单安全挪行或同清单内原子重排。跨清单时先只读预检源（`queue_extract`）与目标（`queue_ls`：清单在不在；同名行名称与整行一字不差且还没跑的算上次已挪过、写入时不重写，内容不同、在跑、已结束的回 409；插前锚点），再**先原子写目标再删源**（目标失败源端无损）；源是算力池共享清单（#581）时反过来：校验都过了再进源清单锁核对一遍（没被认领、没标完、没待核验，行文本还是预读的原样，改过回 409）并当场剪下（池内各台随时在这把锁里认领，先写目标会让中间被认领的行两边都跑），再写目标；写目标失败按预读的原行写回源清单，各行回原位置（不连续的几行不并成一块；原位置后面那一行这时在跑也照插；回 409 说明已写回）。每一步写（剪源、写目标、写回源、删源）都按内容（名称 + 整行）幂等：写入带 `same_ok`（整行一字不差已在的算写过，回 `already`；同名内容不同照拒），删源带 `expect`（只删一字不差的行，已不在的算删过、回 `gone`；改过的不删，回 409）。回包丢了（502），或经代办主机执行时前一台连接中途断开（ssh 255）、换下一台才被拒的（那次可能已在远端做成），都原样再发一次，再不成按内容只读核一遍：做成了照往下走，没做按失败处理（剪源没剪回 502 说源清单没动；写目标没写进去，共享清单源写回）；核不清时剪源这步按原行写回（整行原样已在的不重写），写目标、写回、删源这几步不再动，回 502（删源被拒回原码）并在报错里列出原行，同时记一条 `queue_edit`（`action="move_unresolved"`，`from_queue`、`to_queue`、`detail` 为原行），不看返回值也能在「记录」里找回。认领着、标完与待核验的行一律拒；当源/目标指向同一清单（或同共享盘域同一文件）时走单次远端 `flock` 原子重排（按传入 `names` 顺序插到 `before` 前或省 `before` 移至末尾，顺序未变时幂等返回 `changed: false` 不写盘）。两种路径均校验被操作任务未运行/未结束（409）、带未完 `after=`/`afterany=` 禁 `--before`（400，置尾不受限）并过 `_check_cycle`（含 `par_window_blocks` 窗口死锁校验），变更记 `queue_edit` 审计 |
| `POST /api/queue/par {"project", "host", "jobs", "par", "root"?}` | `{"ok", "host", "root", "jobs", "project", "old_par", "par", "out"}`（`queuectl.set_par`，#336）：校验 `par` 在 `1..32` 内，锁内原子更新头部 `# labmon: par=N`（无则首行插入），落盘前走同一套 `_check_cycle`（含 `par_window_blocks` 窗口死锁校验，缩窄导致死锁拒 400），记 `queue_edit` 审计；运行时 `par > 1` 遇不可自愈 `after=` 死依赖（含传递下游）自动跳过窗口占格、正常 `wait` 仍占格（#870） |
| `POST /api/queue/new {"project", "host", "jobs", "par"?, "root"?, "env_from"?, "stop"?}` | `{"ok", "host", "root", "jobs", "env", "project", "par", "queue_state", "queue_logs", "env_from", "out"}`（`queuectl.new_queue`，#336、#422）：校验新 `.txt` 名与路径/主机/池/独立机 `data_root` 围栏（始终经 `worker.pure.sensitive_root_reason` 拦截敏感系统目录），防覆盖已有 `.txt`/`.env`（409），支持 `env_from` 复用同项目 `.env` 并自动隔离 `QUEUE_STATE`/`QUEUE_LOGS`；当独立主机开启 `allow_outside_root` 且目标目录位于 `<data_root>/projects/` 之外时，自动将 `.env` 中的 `QUEUE_STATE`/`QUEUE_LOGS` 外置至 `<data_root>/runs/<project>/<slug>/{state,logs}`（`~` 由远端展开为绝对路径，不污染源码仓，`queue logs` 同步放行 `<data_root>/runs/` 围栏），原子创建后自动调用既有 `worker add` 登记（登记失败自动回滚清理新建文件）并记 `queue_edit` 审计 |
| `POST /api/queue/kill {"project", "host", "job", "requeue"?, "root"?}` | `{"ok", "host", "project", "job", "pid", "t0", "root", "queue", "requeue", "dedup", "out"}`（`queuectl.kill_job`，#340）：校验主租约与项目/主机/池权限；按当前快照定位运行中实例（传共有池 `pool[:<id>]` 时自动定位池内落机主机，仅认 worker 托管的 `running`，排队中回 409、未找到回 404）；经共用长连接向目标机 `hosts/<host>/kills.json` 原子写入终止请求并记 `kill` 审计事件；worker 核对 `project`/`name`/`pid`/`t0` 与进程身份后按进程组先发 `SIGTERM`、宽限 10s 未退再发 `SIGKILL`，默认记「人工终止」写 `.failed`，带 `requeue: true` 按作废重排不写 `.failed` |
| `POST /api/queue/retry {"project", "host", "jobs", "names"?, "all_failed"?, "force"?, "root"?}` | `{"ok", "host", "root", "jobs", "project", "retried", "all_failed", "forced", "out"}`（`queuectl.retry_jobs`，#409、#581）：`names` 与 `all_failed: true` 二选一；校验主租约、项目/主机/池权限与路径围栏，兼容 SSH、共有池 `pool[:<id>]` 与出站 Agent（`queue_retry`）；在清单锁内实时校验任务在清单中（404）、未运行（409）、未 `.done`（409）且存在 `.failed` 或待核验 `.verify`（409；`all_failed: true` 只扫全表 `.failed`，无失败任务时返回 200 提示不报错），过 `_check_cycle` 复核恢复待跑后无环（400），受控删除 `.failed`、`.verify` 与旧 `.rc`（含 `<名称>.a<N>.rc`）后 `os.utime` 触碰清单文件唤醒休眠队列并记 `queue_edit`（`action="retry"`）审计。`force: true`（只配 `names`，只用于算力池共享清单）收回所在主机已失联满 10 分钟或已归还（不在 `pool.live_hosts`）的认领行：在锁内删掉它在 `current` 里那一行，`forced` 列出每行的 `name`、`host`、`attempt` 与那台留下的退出码 `rc`，审计记 `action="retry_force"`；所在主机还在线回 409（要停先 `queue kill`）；清单锁锁不上、或锁内读不了这条清单的状态目录（`current` 与标记，只有不存在才算没有）时各远端脚本回 503、不改 |
| `POST /api/worker/<动作> {"host", "args", "gpus", "project", "stop", "par"?, "cache"?, "scratch"?, "dry_run"?, "yes"?, "tag"?, "name"?}` | `{"rc", "out", "err"}`；`usage` 是参数错（如 `--project` 不是看板上的项目）；`add` 支持可选 `par`（`1..32` 正整数，#783）：登记前经 `queuectl.validate_par` 校验，登记成功后在锁外经唯一 `queuectl.set_par` → `op_queue_par` 写入清单头 `# labmon: par=N`（含清单锁、窗口死锁校验与 `queue_edit` 审计，覆盖本机/SSH/出站 Agent/算力池/同盘域；绝不读取 `.env` 中的 `PAR`，绝不写入登记 JSON）；`fit` 与真放行、推演共用唯一资源估计 `estimate()`（含跨模型复用旧 tag 无自身实测时的显式 `vram=`/`ram=` 保守保护，见 [worker.md「准入」](worker.md#准入)）；`clean` 支持单机或 `pool[:<id>]`（按池内在用主机逐台执行并汇总输出，单台不可达跳过不阻塞其余在线机，#535），仅作用于 `<LOCAL>/{cache,jobs}` 自管缓存，默认 `--dry-run`，加 `yes=true` 才删（经 `lease.need` 校验主服务），普通用户必须指定本人 `project`；`reset-hist` 支持 `host` 为单机/`pool`/`pool:<id>`/`all`，必传 `project` 且至少传 `tag` 或 `name`，向目标 `worker_home/hist_reset.json` 原子写入时间戳水印（仅主服务可写，#300；局部按 `tag+name` 重置后若回退粗粒度历史同样受保守提示值保护） |
| `POST /api/override/<动作> {"target", "hosts", "until", "now"}` | `{"rc", "out", "err"}`；`until` 是 epoch 秒（相对写法在命令行那台机器上解析）；`hosts` 支持传共有池入口 `pool` / `pool:<id>`（经 `config.expand_pool_hosts` 展开为 `active_hosts` 并逐台核 `need_host` / `need_pause`）；普通用户无 `--host` 的 `pause --now` 仅对本人有权主机（`may_host`）下发即时停机 |
| `POST /api/borrow {"id", "until", "for", "from", "away"}` | `{"rc", "out", "err"}`（`api.borrow`） |
| `POST /api/host/(return\|restore) {"id", "at", "now"}` | `{"rc", "out", "err"}`（`api.host`；`at` 是 epoch 秒，清单里写带年份的） |
| `GET /api/hosts/external/candidates` | `{"candidates": [{"name", "person", "avatar_v"}]}`：返回已登记成员脱敏列表，供公共固定机与个人主机可视化带头像选人芯片共用（`users.share_candidates`，#481） |
| `POST /api/hosts/external` / `PUT /api/hosts/external/<id>` / `PATCH /api/hosts/external/<id>` | 新增或修改外部主机（`exthost.py`，零私钥上传；CLI `labmon host edit <id> --users <a,b> [--stop-revoked]` 走 `PATCH`）；托管密钥自动生成专用 Ed25519 密钥对，返回 `{"host", "pubkey", "fingerprint", "auth_cmd", "msg", "revoked_summary"?}`（绝不接受或回显私钥）；支持 `users`（共享/授权账号列表，空串或空列表清空）与撤回强停开关 `force_stop_revoked`（默认温和收尾并经 `records.tell` 通知受影响项目，返回脱敏计数 `revoked_summary`），以及受控布尔开关 `allow_outside_root`（#422：私有个人主机允许本人或管理员开关，不豁免被共享成员目录围栏；公共多人共享主机默认关闭且仅管理员可配） |
| `DELETE /api/hosts/external/<id> {"force"?}` | 移除外部主机（有在跑/排队任务时非 `force` 回 409），同步断开 ControlMaster、清理独立 `known_hosts` 并销毁专用私钥 |
| `POST /api/hosts/external/<id>/test` | 单次测试外部主机 SSH 连通性、OS/WSL/GPU、Python 版本与 `data_root` 可用空间（不重试） |
| `POST /api/hosts/external/<id>/key {"rotate"?}` | 查看或轮换外部主机专用 Ed25519 公钥（`rotate=true` 时断开旧连接），仅返回公钥、指纹与授权命令 |
| `GET /api/hosts[?project=<id>]` | `{"missing", "hosts": [{"id", "returned", "ssh", "port", "label", "borrow", "owner", "host_kind", "shared_count", "user_activity"?, "lease_until", "lease_end", "worker_home", "data_root", "local_dir", "disk_warn_gb", "disk_stop_gb", "disk_quota_gb", "platform_kind", "share", "standalone", "ssh_key_mode", "ssh_key_fp", "home_with", "pool_id", "pool_host_id", "pool_exclusive", "caps", "tags", "state_text", "gpus_text"}], "pools": [{"id", "host_id", "label", "hosts", "active_hosts", "exclusive", "worker_home", "data_root", "user_root", "online_hosts", "state_text", "gpus_text", "tags"}], "ephemeral_hosts": [{"id", "label", "project", "spec", "accel", "phase", "ttl_end", "cu_rate", "caps", "tags", "state_text", "gpus_text"}], "project"?, "compute_scope"?}`：`labmon host list [--project <id>]`（统一 4 列单表 `算力 \| 状态 \| 卡 \| 标签`，含共有算力池与当前可见在线临时实例，#690 U9 / S4）、`labmon borrow` 与外部机抽屉共用；`hosts[].tags` 与 `ephemeral_hosts[].tags` 直接复用唯一 `caps.host_tags`；`ephemeral_hosts` 经 `users.visible_ephemeral` 严格按管理员 `admin_projects` / 普通用户 `access.projects` 及可选 `project` 过滤；`user_activity` 仅对拥有管理权（`users.can_manage_host`）的独立机附带脱敏纯数字 `{账号: {"running", "queued", "queues"}}` 供撤回共享确认框使用，绝不暴露他人项目名/任务名（#481）；`pools[].user_root` 经唯一 `queuectl.user_root_prefix_for` 展开普通用户受控目录（无围栏或管理员为 `null`）；传 `project=<id>` 时经 `projects.compute_scope` 三层动态求值过滤为该项目当前可用主机、共有算力池与借用机并附 `compute_scope` 摘要（普通用户须核 `users.need_project`，#357） |
| `POST /project/compute {"project", "compute": null \| [主机或 pool:<id>, …]}` | `{"msg", "compute"}`：设置项目级可用算力范围（`null` 为不限；列表仅允许静态自用/外部主机 ID 与共有算力池逻辑引用 `pool:<id>`，借用机由 `borrow_for` 自动派生不入库），写 `projects/<id>/meta.json`、记 `config` 审计并经 `records.tell(project, "compute", …)` 通知实验会话（`projects.set_compute`，仅主服务可写，#357） |
| `POST /api/fleet/manage {"id", "on"}` | `{"id", "on", "msg", "manage"}`：将已开账号的组员名下服务器切为「接入本人调度」（`on=true`，删 `manage` 键并清 `relaunch` 冷却，由主服务后台按共享盘已部署代码自动拉起）或「仅监控」（`on=false`，先停 worker 并记 `auto:monitor` 标记再写 `manage = false`，不杀在跑任务）；严格与 worker 代码部署分离（绝不推送或替换 worker 代码）；已在 `[[hosts]]` 配置、关机、借用中或未开账号回 409（`fleet.set_member_manage`，#224） |

| `GET /api/disk` | `{"rc", "out", "err", "data"}`：`out` 是排好的总盘概况与本人共享盘用量，`data` 是 `disk.person_storage` 的脱敏结果（`api.my_disk`，#211） |
| `GET /api/project/<id>/status` | `{"rc", "out", "err", "data"}`：`out` 是排好的项目现状，`data` 是项目快照原样（[schema.md](schema.md)；还没采集过为 null）（`api.status`） |
| `GET /api/project/<id>/disk` | 同上，`data` 是项目快照的 `storage`（`disk.project_storage`，`api.disk`；字段见 [schema.md](schema.md)） |
| `GET /api/project/<id>/records?host=&cat=&q=&limit=` | 同上，`data` 是记录行，新的在前（`api.records`；`limit` 缺省 30、最多 1000；允许主机集合并入 `projects.compute_scope` 的共有池入口，支持 `--host pool` / `pool:<id>`，`host` 不在项目所用主机与池内时 `rc` 3） |

`labmon collect` 用 `POST /p/<id>/collect`，`project archive|restore` 用 `POST /project/archive|restore`（命令行做的记成“经命令行（名字）”），`project push|pull` 用上面[项目配置](#项目配置)的两个接口。
改东西的每条记一行服务日志（谁、做了什么、退出码）。

### 只读命令（#52）

实验会话要知道的都用命令拿，不看页面（内置浏览器不认看板的自签证书）、不自己拿 CA 与令牌去 curl。项目缺省取当前目录 `monitor.toml` 的 id（`-c` 指别的、或直接写项目 id）；`--json` 打原始数据给脚本用。都只读、不连服务器、不叫醒 `labmon wait`。

```bash
labmon status  [项目 id] [--json]      # 项目现状：各主机（卡的利用率与显存、掉线、借用、平台租期到期时间、GPU 保活与它在 nvidia-smi 里的 PID）、各车道（几个跑完、预计何时跑完、为什么不跑）、
                                       # 运行中（进度、已跑、预计结束与依据、此刻 CPU 核数、日志最后一行与多久没更新）、排队的预计开始、
                                       # 最近失败（退出码、最后一行、日志位置）、计划项（实际/估时）、此刻的告警；
                                       # 项目主人本人看、项目用过 Colab 时另有「Colab 额度」段（ephemeral.colab_budget，#700）：余额与同步时刻、速率、
                                       # 临时实例的运行中/失败/已完成任务附产物落盘位置提示（ephemeral.artifact_vol，#726：Google Drive 释放后保留 vs 容器本地盘销毁即丢失）
                                       # 按速率逐批（先用最早的一批、到期作废的不算）约还能撑多久与最近一批何时到期、本项目排队的 Colab 任务约要多花多少 CU（按整台计费：每台取推演里排队的最晚结束减
                                       # 在跑的最晚结束，乘所在实例或同规格最近 30 天观测到的 CU/hr，并行几路不重复计；推演不出的列名字）、过时提示、撑不到在跑任务结束的提示、Drive 额度（用量 ≥ 90% 时提示回收站占多少）
labmon disk    [项目 id | --me] [--json]   # 传项目或目录内有 monitor.toml 时查该项目共享盘与本地盘用量；加 --me 或目录无 monitor.toml 时走 GET /api/disk 查本人共享盘与总盘概况（#211）
labmon records [项目 id] [--host H] [--cat C] [-q 词] [-n 30] [--json]   # 项目所用主机上与本项目有关的记录（拉起、掉线、续租、失败、临时指令……）
```

- `status` 首行写快照是几分钟前的；超过 `config.stale_limit` 的门槛（项目快照的 `thresholds.stale_s`）时写“看板没在采集”，会话告诉用户。正常且 worker 在跑的主机摘要行仅当存在其他项目在跑或排队时附极短聚合数（如 `他项 2 跑/8 排`，与 `fit --list` 共用 `worker.pure.other_load` 口径，不暴露他人项目名与任务名，#197）。运行中任务的日志尾行（`last_line`）压成单行并截断至 100 字符（`--json` 仍返回原始快照，#200）。当单机或算力池共享并行车道命中 `probe.par_dead_dep_stall`（窗口已被不可自愈依赖占满致 `0/par` 停摆，#869）时，车道行明确写出停摆、连带堵死的后段行数及 `queue retry`（推模式临时实例提示重新拉起）/`queue rm --cascade-after --dry-run`/改 `after=` 指引。项目已归档时先写那句（`projects.archived_msg`）。
- `disk` 与项目页「本项目占用」同一份数据（项目快照的 `storage`，#53：项目根下的一级目录、删掉的目录、近来结束的任务写了多少；同一组扫描量得的几个任务合成一条，与 `bigwrite:` 告警同一句 `collect.write_text`）；别人的、组里的明细只给管理员。
- `records` 的“与本项目有关”与项目页时间线的事件同一规则（`records.project_mine`）：去掉同机别的项目的作废、被挤掉与对它的暂停、优先，加上对本项目下的项目级暂停与优先。普通用户再按 `users.visible` 筛。

### `labmon wait` 的长轮询

- 每轮先与看板上的配置同步，再 `POST /api/wait`：第一次 `hold=0`（马上列出等的任务此刻的状态），之后 `hold=25`。看板那边有新告警、或等的任务都有了结果就回，
  否则挂着，相关文件（项目快照、全局快照、`projects.json`、被等的别的项目的快照）变了、或离上次判过 30 秒时再判一次，最多挂 25 秒（小于 TX 上 nginx 的 60 秒超时）。
- `--job` 批量输出（#200）：等待任务数 `≤ 5` 保持逐行打印；超过 5 个时，首轮与中间告警唤醒输出单行状态汇总（`X 排队、Y 运行、Z 成功…`）并仅逐行列出本轮状态变化或异常（`blocked`/`failed`/`missing`/`voided`）的任务；当单机或算力池共享并行车道窗口被不可自愈依赖（`failed`/`missing`/`cycle`）占满致 `0/par` 停摆时（#869），后段被连带堵死的未跑任务亦判为 `blocked`；最终都有结果退出时，全成功只打汇总行，有非成功时打汇总并逐行列出全部非成功任务及日志位置。
- “报过没有”照旧记在看板上这个项目输出目录的 `.labmon/wait_state.json`（同一项目几个会话共用）；`--job` 的确认状态（见过它在跑、确认了几份快照……）在 `watch` 里，命令行每轮带回，看板不记会话、重启不丢。
- 请求号 `rid`：回话丢在半路时命令行带同一个号重试，看板 2 分钟内回上次那份，已记成报过的告警不会漏。同时挂着的最多 32 个，多了回 503、命令行退避；一个普通账号同时最多 8 个（`waits.ACCOUNT_SLOTS`，#18），多了回 429，命令行打出原因、退出 3（先停掉用不着的会话里的 wait），管理员只受 32 个的限。
- 连不上看板退避重试、不退出（#154）：连续连不上超过 max(3×采集间隔, `stale_min`) + 1 分钟（`config.stale_limit`，与 `collector_stale` 同一门槛，按本地 monitor.toml）往 stderr 提示一次，接着按 `client.BACKOFF_MAX` 退避；请求号与 `watch` 照旧带着。连回来的那一轮多报一条 `server_back`（只给会话，写断了多久，提醒看 `labmon status`、`labmon check`；没过门槛的闪断不报），退出 1。连着满 1 小时（`__main__.WAIT_OFFLINE_MAX_S`）才以 `server_unreachable` 退出 1，消息写着马上重挂。
- 第一轮推配置就被看板拒（配置不对）照以前“配置错误”退出 3；之后各轮推不上当一条 `sync_error:` 报一次。
- 一个项目只让一个会话等（#142，`waits._claim`）：命令行每轮带会话标识 `session`（`client.session_id`：`LABMON_SESSION`、`CLAUDE_CODE_SESSION_ID`，都没有时取跳过 shell 与包装后的第一个祖先进程，按主机名、PID、启动时刻算；只发 16 位哈希）。
  `wait_state.json` 的 `holder` 记着此刻等这个项目的会话；别的会话来回 409（判告警之前挡，不领告警），命令行打出原因、退出 3，并记进 `refused`，项目快照据此给用户一条 `wait_dup:`。
  同一会话重挂、自动更新后、同时挂的 `wait` 与 `wait --job` 都是同一个标识，不挡。正在等的满 15 分钟（`waits.WAIT_GONE_S`，与 `wait_gone:` 同一门槛）没来就让出。
  同一会话内只留一个普通 `wait`（#165，不带 `--job`）：命令行启动时生成实例标识 `wid`（断网重试、自动更新 exec 经 `WAIT_RESUME` 保持不变），`holder` 另记当前普通 `wait` 与已接替的旧 `wid`（`w`、`wt`、`old`）；新普通 `wait` 直接接替，旧的下一轮回 409「已由本会话的新 wait 接替」、退出 3，不领告警、不记 `refused`（不出 `wait_dup:`）；`wait --job` 与不带 `wid` 的旧客户端不受影响、可并存。
  `labmon wait --take` 第一轮带 `take`，改由本会话等；原来那个正挂着的那次下一轮回 409「改由另一个会话等了」。不带 `session` 的（旧客户端）不挡也不占。

## 第一次用

1. 在看板服务主机运行 `labmon user person <人员名>`，再运行 `labmon user add <账号> --person <人员名> --admin`，记下设置码。
2. 打开 `http://127.0.0.1:8765/login?setup&name=<登录名>` → 登录页「用设置码激活」→ 登录名、设置码、新口令 → 进工作台（这个浏览器 30 天不用再登录）。
3. 部署脚本（`tools/deploy.py`）经 HTTP 核对看板，要一个 `deploy` 令牌（管理员的）：`labmon user token <你的名字> --scope deploy --name 部署 --out ~/.config/labmon/deploy.token`；环境变量 `LABMON_TOKEN` 优先。没有令牌、看板不认它时脚本不动手（退出码 2）。
4. 在「人员与账号（`#/people`）」先登记组内人员，再打开此人详情开通账号，把设置码交给这人。

## 问题报告

- `POST /api/report` 需要 `project` 作用域。JSON 字段 `title`（现象，最多 200 字）和 `evidence`（证据，最多 12000 字）必填，`kind`（可选问题分类：`bug` / `friction` / `idea`，缺省为空以兼容旧客户端与历史记录）、`project`、`host`、`occurred`（发生时刻，epoch 秒）可省略。报告人取登录身份，提交时间由看板记录。普通用户只能指定自己的项目和能看见的主机（含本人有权使用的算力池入口 `pool` / `pool:<id>`），24 小时内最多交 30 份（`records.REPORT_DAY`，#18），多了回 429、写明多久后能再交；管理员不受限。成功回 201，含 `report_id` 及命令行输出。备用看板回 409 standby。
- 处置回执的状态（#379、#657）只在 `records.REPORT_TRIAGE` 定义，看板、命令行与接口共用：没有回执算「待处理」；主线 `accepted`（已采纳，带公开单号）→ `fixed`（已修复）→ `deployed`（已部署）→ `closed`（已完成）；中途结束为 `duplicate`（重复）、`out_of_scope`（超出范围）、`wontfix`（暂不做）、`need_info`（待补充）。`fixed`、`deployed` 平时自动推进（下两条），管理员也能手工更正；`closed` 只由管理员标。
- `POST /api/report/triage` 需要管理员的 `reports` 作用域（`admin=True`，`admin` 令牌与管理员浏览器会话兼容，#782），仅主节点可写（经 `_standby` 与 `lease.need` 保护，备用看板回 409 standby）。JSON 字段 `report_id`（目标报告编号）或 `report_ids`（一次标多份，1 到 200 个；先核对全部存在，缺一份回 404、一份不写）二选一，`status`（必填，上面 8 种之一）、`note`（可选一句话说明，最多 200 字，传空串可清空）、`issue`（可选关联公开 Issue 编号，正整数）。每份追加一条 `report_triage` 审计日志并返回 `{"rc":0,"out":"…","report_id":"R-…","report_ids":["R-…"],"triage":{"status":"…","by":"…","t":…}}`。命令行复用同一接口：`labmon report triage <report_id>… <status> [--issue N] [--note "..."] [--token-file <报告令牌>]`，可给多个编号（传 `--token-file` 时直接使用指定报告令牌，无需 `admin.token`；未传时沿用 `LABMON_TOKEN` › `admin.token` › `client.token`）。
- `POST /api/report/fixed` 需要管理员的 `reports` 作用域（总控的等待用，`admin` 也可），仅主节点。JSON 字段 `issues`：已关闭且为 completed 的公开单号列表。最新回执是 `accepted` 或 `duplicate`、关联单号在列表里的报告推进为 `fixed`；只回 `{"rc":0,"advanced":N,"pending":N,"stale":N}`，不回报告编号。重复调用不重复写，等待每轮都交一次全部已关闭单号（报告可能事后才关联到早已关闭的单）。命令行：`labmon report fixed <单号…> --token-file <报告令牌>`（等待自动调，不用手跑）。
- `POST /api/report/deployed` 需要管理员的 `deploy` 作用域、只在内网入口，仅主节点。JSON 字段 `before`（epoch 秒）：部署脚本核对全部通过后传入它拉代码之前的服务端时刻，最新回执是 `fixed`、标为已修复的时刻不晚于 `before` 的报告推进为 `deployed`，再告诉报告人：报告带的项目还登记着就经 `records.tell` 让实验会话的 `labmon wait` 报一次，报告人本人收一条个人推送（`project_alert` 类别）。回 `{"rc":0,"advanced":N,"pending":N,"stale":N}`：推进了几份、没有回执的几份、其中超过 2 天的几份，部署结论据此写「问题报告」一行。
- 管理员在「记录 → 问题报告」按报告编号查询原文、查看分类徽标，并可通过行内「处置 / 改处置」弹窗更新回执；普通用户在「记录 → 问题报告」仅能看到本人提交的报告及最新处置回执（后端 `users.visible` 强制按 `reporter == who.name` 过滤，严格隔离他人报告）。记录保留一年，随冷备保存。报告里的文字用于核实问题，提交前去掉口令、令牌及其他秘密。
- `GET /api/reports` 需要管理员的 `reports` 作用域，回 `{"reports":[{"report_id":"R-…","reporter":"账号","t":1794551400,"status":""}]}`（`status` 为无敏感信息的处置状态枚举，取值同 `records.REPORT_TRIAGE`，空串表示待处理；#708）。`reports` 作用域严格隔离在问题报告领域（不含 `read`）：只可读报告元数据、经 `POST /api/report/triage` 写入分诊回执（#782）及经 `POST /api/report/fixed` 按已关闭单号推进已修复（#657），看不到报告原文、不具备任何平台操作/账号管理/部署等高危权限，可长期用于开发总控；`admin` 令牌也可访问。备用看板回 409 standby。

总控的等待用已安装的 `labmon`，沿用本机的 `client.toml`。在看板以服务账号为维护者生成独立令牌，例如 `labmon user token <管理员> --scope reports --name 等待 --out ~/.config/labmon/reports.token`，或从「我的账号」生成同作用域的令牌。在总控所在电脑保存为权限 600 的 `~/.config/labmon/reports.token`，然后在仓库主 checkout 运行 `python3 -I tools/issue_watch.py wait --reports-token ~/.config/labmon/reports.token`。可用 `labmon report --list --token-file ~/.config/labmon/reports.token` 核对配置：退出码 0 成功；4 是令牌不认（看板回 401 无效、过期或吊销，403 作用域不够）或令牌文件读不了；3 是连不上看板或看板别的拒绝（如备用看板），原因都打在标准错误（#658）。等待遇到 4 不重试、以退出码 3 退出，说明原因与上面这条重建命令；令牌由维护者重建后再挂。未传令牌文件时只查 GitHub Issue，也不推进已修复。

### 管理员公网平台操作（#275）

账号详情「公网平台操作」可按管理员开启或关闭，设置本身从内网入口修改（POST `/api/users/public-ops`，`name`、布尔 `enabled`）。本机也可执行 `labmon user public-ops <账号> on|off`。其余账号默认关闭；降为普通用户会清除此许可，再升管理员仍需重新开启。旧会话及令牌下一次请求生效，令牌仍需 admin 作用域。公网获准操作包括续租、探测、开关机、换人、保活、借还；代码部署、worker代码推送和池管理仍沿原入口限制。维护者部署时按生产实际账号启用，不在代码中按名字自动赋权。

### 账号「配本机 SSH」管理员开关（#865）

实验室服务器使用固定 SSH 私钥，由管理员私下发给尚未配置的新成员。管理员可在开通账号弹窗或人员详情「访问权限」中二选一设置 `配本机 SSH`（`POST /api/users/add` 可选布尔 `ssh_setup`，默认 `false`；`POST /api/users/ssh-setup` 传 `{"name", "enabled"}`，仅内网管理员 `admin=True, lan=True`；本机命令行亦支持 `labmon user add ... --ssh-setup` 与 `labmon user ssh-setup <账号> on|off`），修改记入「配置改动」审计日志：
- **不要（已配好）**（`ssh_setup = false`，老账号缺省默认值）：表示该成员本机 SSH 已配好，无需额外配 SSH 步骤。`GET /api/me` 返回 `ssh_setup: false, ssh_hosts: []`，设置码面板、接入指引、首页上手卡与「我的 → 账号与安装」均省略配 SSH 步骤，AI 提示词注明沿用本机已配好的 SSH 连接。
- **要（需配固定私钥）**（`ssh_setup = true`）：表示尚未配好本机 SSH，需要管理员私下发固定私钥。设置码面板与接入指引提醒管理员私下发送固定私钥并提醒用户仅告知 AI 文件路径；`GET /api/me` 按权限下发 `ssh_hosts`，首页与「我的 → 账号与安装」自动附带首选入口的安全配 SSH 步骤与默认折叠手动 SSH 命令。若该账号当前无可用活跃实验室 SSH 主机（`has_lab_ssh == false`），人员详情行内显示轻提示「暂无已分配的实验室 SSH 主机，分配主机或加入共有池后生效」。

### 推模式临时主机与个人 Colab 额度（#213、#281）

面向 Google Colab 等无 SSH 入口、无实验室共享盘的短生命周期 GPU / TPU / CPU 实例。采用纯推模式监控上报，不另起远程队列调度、文件同步或源码版本服务，也绝不托管个人 Google OAuth 凭据。

- **下载最薄兜底客户端**：`GET /api/client/ephemeral.py`（`read` 作用域，与 `install.sh` 同属免租约只读静态分发），返回动态内嵌同源 `labmon/worker/pure.py`（仅用于单点复用 `detect_started_at`）的单文件 `labmon_ephemeral.py`（Python 3.8+ 纯标准库，#740 已彻底拆除第二套 `run`/`batch`/`release`/`session()` 执行器与平行多任务状态机）：仅保留单进程 `attach --pid <PID> [--log <PATH>]` 零中断补挂（Linux 校验 `/proc/<pid>/stat` 启动时钟与非僵尸态防 PID 复用，可选 `--log` 预读末尾 32 KiB 并补回更早的最后一条 `PHASE`/`PROGRESS` 行后增量追读，远程 `stop` 仅定向终止目标进程或其独立进程组不误杀宿主；非子进程无法获取真实退出码，目标自然退出后按监控收尾上报 `rc=0`）、Notebook 单任务上下文管理器 `track()`（支持 `phase`、`fail_grace`、`unassign`/`unassign_delay`、`stop_requested`、`remaining_seconds()`）以及 `unassign_runtime` / `launch_detached` / `launch_check` / `relay_probe` / `relay_signal` 胶水。Colab 命令行运行任务与批量队列统一走下方 `labmon colab launch worker`（C4 临时 Agent 模式运行统一 `labmon/worker/`）。
- **上报心跳与任务状态**：`POST /api/ephemeral/push`（`project` 作用域，`Authorization: Bearer <令牌>`，公网/内网入口均可用，备用看板回 409 `standby`）。
  - 请求体须为 JSON 对象，上限 **128 KiB**（超限回 413）：
    ```jsonc
    {
      "host_id": "colab-t4-01",        // 仅允许 [A-Za-z0-9._-]，最长 64 字符，不可与 hosts.toml 重名
      "label": "Colab T4 #1",          // 可选，最长 60 字符
      "instance_id": "inst-a1b2c3",    // 实例唯一标识（换实例即换 id），最长 64 字符
      "project": "proj-a",             // 须为已登记且未归档项目，且调用者有写权限
      "ttl_s": 180,                    // 心跳超时期限（秒），服务端钳制在 90–600
      "client_t": 1793776260.0,        // 可选，客户端时钟，用于对齐任务时间戳偏移
      "started_at": 1793772000.0,      // 可选，实例启动时刻（用于显示「已跑 Xh / 24h」，同 instance_id 锚定）
      "accel": "T4",                   // 可选，硬件规格标签（如 T4 / A100 / TPU v6e-1 / CPU，最长 32 字符）
      "cu_rate": 1.96,                 // 可选，估算 CU/hr 消耗速率
      "closing": false,                // true 表示优雅退出，立即标 down 且不报 host_down
      "phase": "running",              // 可选，实例当前阶段（#576、#786）：provisioning（抢卡中）/ staging（准备中）/ running（运行中）/ postprocess（收尾中，20 分钟硬上限内豁免 gpu_idle，超时立即恢复告警）/ grace（保修中，仅由有效 grace_until 派生），缺省按 running；非 running 阶段暂停 noprogress 告警与 ETA 推演（保留 log_silent）；C4 统一 worker（labmon_agent.py）与最薄推模式共用 worker.pure 唯一解析任务日志行首 PHASE 行并透传
      "grace_until": 1793777160.0,     // 可选，失败热停保修截止 Unix 时间戳（#570）；仅当 closing=false 且任务已 failed（无 running）时生效，经 client_t 偏移校准，终态/重跑/超时自动清空
      "released": true,                // 可选，closing=true 时标记已正常释放（与心跳超时「已离线」区分，#366）
      "release_reason": "任务完成并释放（--unassign）", // 可选，释放说明（最长 120 字符）
      "gpus": [{"index": 0, "name": "Tesla T4", "mem_used": 8192, "mem_total": 15360, "util": 88, "m10": 86.0, "h1": 84.0, "cov": 1800}], // m10/h1/cov 为客户端 10s 滑窗可选字段，缺省时服务端置 None/0
      "cpu_pct": 42.0, "cpu_count": 2, // 优先读容器 cgroup v2/v1 配额（支持小数核）
      "mem": {"used_gb": 5.4, "limit_gb": 12.7}, // 优先读容器 cgroup v2/v1 限额与工作集
      "storage": [                     // 可选，最多 4 项，仅 os.statvfs 元数据，绝不写入 disk.py
        {"path": "/content/drive/MyDrive", "label": "Google Drive", "kind": "cloud", "total_gb": 15.0, "avail_gb": 12.4},
        {"path": "/content", "label": "Colab 本地盘", "kind": "local", "total_gb": 78.2, "avail_gb": 52.0}
      ],
      "jobs": [{                       // 推模式单任务（status 仅允许 running / done / failed；排队队列统一走 launch worker）
        "id": "colab_s1", "status": "running", "gpus": [0],
        "start_ts": 1793774460.0, "end_ts": null, "rc": null, "est_min": 90.0,
        "progress": [30, 100], "last_line": "PROGRESS 30/100 loss=0.42",
        "util_mean": 85.0, "vram_peak": 9216.0, "ram_peak": 6.1, // 可选运行期累计均值与峰值（finish 时冻结，防退出后 0.0 覆盖）
        "phase": "running",            // 可选，只对 running 行有意义（取值同顶层 phase，grace 不认），不带的随顶层 phase
        "artifact_dir": "/content/drive/MyDrive/labmon/projects/proj-a/runs/colab_s1"   // 可选，最长 256 字符
      }]
    }
    ```
  - **配额与限流**：单项目最多 **5 台**同时在线临时主机（超限回 429）；同一 `host_id` 两次上报至少间隔 **5 秒**（超限回 429，`closing: true`、包含任务终态跃迁、`running` 集合或阶段变化、`phase` 阶段切换或 `grace_until` 变更的心跳放行）；跨项目抢占在线 `host_id` 回 409；项目已归档回 409。
  - **响应**：`{"ok": true, "server_t": ..., "host_id": "...", "next_s": 30, "warnings": ["duplicate_job:<job_id>"], "project": "..."}`（若当前在线 `instance_id` 已被下发远程停止，另带 `"action": "stop"`）。当同项目存在 ≥ 2 台在线临时实例同时上报相同 `job_id` 为 `running` 时返回 `warnings`，并在项目快照中生成 `ephemeral_dup:` 告警。
  - **心跳单向远程安全停机（#288、#444）**：`POST /api/ephemeral/<host_id>/stop`（`project` 作用域或浏览器会话，走 `lease.need`，普通用户对不存在或非本人项目统一回 403 防枚举，已离线回 409；管理员不存在回 404）。在 `ephemeral/<host_id>.json` 记录 `want_stop: true`、`stop_by`、`stop_at` 并记入事件日志；临时 Agent 模式经长轮询通道秒级触发，推模式在下次同 `instance_id` 的心跳响应返回 `"action": "stop"`，客户端收到后触发优雅终止链路并自动尝试 `google.colab.runtime.unassign()` 释放实例止损；上报 `closing: true` 或换新 `instance_id` 时自动清除 `want_stop`。
  - **受权清理已结束记录（#366）**：`POST /api/ephemeral/cleanup`（`project` 作用域或浏览器会话，上限 8 KiB，走 `lease.need`）。请求体可传 `{"host_id": "<id>"}` 清理单台，或 `{"project": "<pid>"}` / `{}` 批量清理当前账号有权清理的已结束（已释放或已离线）临时主机；普通用户按所属项目校验 `users.need_project`（无权 403），活跃在线实例拦截不删（单台回 409、批量跳过），删除 `ephemeral/<id>.json` 与 `series/<id>.jsonl` 并明确保留内置 SQLite `usage` 表中的 30 天用量历史。本机 CLI 可用 `labmon colab cleanup [<host_id>] [--project <pid>] [--all]` 复用同一接口。
  - **本机启动链 `labmon colab launch` / `keepalive` / `stop`（#675、#739、#740、#851，`labmon/colab_launch.py`）**：全部只发带 `--timeout` 的短 `colab [--config <PATH>] exec [-s <SESSION>]`，不用前台长连接附着。
    - `launch [选项] worker <参数>`（**主力**）：通过 `workerctl.worker_zipapp_bytes` 将纯标准库统一 `labmon/worker/`、`probe.py` 与 `labmon_agent.py` 打包为轻量 zipapp 写到远端 `/tmp/labmon/labmon_colab.pyz` 脱离启动（本机用 `labmon_agent.build_ephemeral_parser()` 校验，`--host-id` 必填，`--par` 上限复用 `worker.pure.PAR_MAX = 32`）。未显式传入 `--agent-token`/`LABMON_AGENT_TOKEN` 与 `--token`/`LABMON_TOKEN` 时，自动由本机用 `client.token` 调用 `POST /api/ephemeral/register` 预换绑定 `(host_id, instance_id, project)` 的 25h 临时受限 Agent 令牌（长期 `client.token` 全程不离本机，自动透传一致的 `--instance-id`；远端在取得服务端完整 `sched.json` 前保持退避等待绝不提前拉起本地 worker 绕过暂停约束，并按容器真实 `started_at` 仅向前校准 24h 截止线，遇 401/远程停止立即拒启本地 worker；若远端拉起失败或等待上线超时，经 `cancel_if_unsynced` 由服务端锁内原子校验：仅当远端从未完成首次同步时吊销临时令牌并清理幽灵记录，若远端已完成首次同步并可能已启动 worker 则回 409 保留令牌供其继续重试上报与受控），完整支持 `labmon queue *`、`--jobs`、`par=`、`after=`（含跨主机）、`$LABMON_PROJ` / `$LABMON_SHARED`（由 `--drive-root` 透传）、`--unassign` / `--unassign-delay` / `--fail-grace` / `--keep-vm`。
    - `launch [选项] attach <参数>`（**补挂兜底**）：下发最薄 `labmon_ephemeral.py` 与共用 `worker/pure.py` 到 `/tmp/labmon/` 脱离启动补挂已在跑的单进程（本机用 `labmon_ephemeral.build_parser()` 校验，`--host-id` 必填；不静默外传长期 `client.token`，缺 `LABMON_TOKEN` 时提示导出 `~/.config/labmon/client.token` 及优先改用主力 `worker`）。
    - `launch [选项] -- <命令>`（**裸启动**）：不送客户端、不带令牌，脱离 kernel 启动命令给纯内网看板接 `labmon colab relay`。
    - 令牌优先顺序：`worker` 为显式 `--agent-token`/`LABMON_AGENT_TOKEN` → 显式 `--token`/`LABMON_TOKEN` → 本机 `client.token` 自动预换 `LABMON_AGENT_TOKEN`；`attach` 仅认显式 `--token`/`LABMON_TOKEN`。地址取参数、本机 `LABMON_URL` 或 `client.url_info()` 拼好的公网入口（按 `ephemeral_urls` → 本地公网 `servers()` → `/api/me` 的合法公网 `https://` `board_urls.public` 保序去重合并），令牌只放进远端子进程环境变量，不进命令行与日志。之后每 15 秒一次 `launch_check` 增量读启动日志：出现 `LABMON_ONLINE` 即算上线（顺手 `labmon colab sync`，退出 0）；远端进程先退出或等满 `--wait`（默认 180 秒）退出 3（若走了本机自动预换则同步回滚吊销），打日志末尾与止损命令 `labmon colab stop`。`keepalive --pid N [--project P --host-id H] [--every 300]`（下限 60 秒）每轮一次 `launch_check` 短 exec 会话/连接保活，每 15 分钟顺带 `sync_colab_usage` 一次（`ephemeral.PeriodicSync`，`COLAB_SYNC_EVERY_S`，`labmon colab relay` 同样调它，#700），远端进程退出即退出 0，连续 3 次连不上时读 `GET /api/project/<id>/status` 快照，这台已释放算正常结束，否则退出 3。`stop` 本机 `colab stop` 后走 `sync_colab_usage(after_stop=True)` 核对活跃数并同步。
  - **纯内网看板本机侧中继上报（#577、#781）**：当看板仅部署在内网、未配置公网或海外边缘 `ephemeral_urls` 时，无需把 `LABMON_TOKEN` 下发到海外实例，可直接在本机执行 `labmon colab relay --project <id> --job <id> [--pid <PID>] [--log <PATH>] [--colab-config <PATH>] [-s <SESSION>] [--stop-vm]`（`labmon/colab_relay.py`；`--project`、`--job`、`--phase`、`--grace`、`--drive-root`、`--pid`、`--log` 等与 `attach` 同一套参数定义）。中继每个 `--interval`（默认 30 秒）跑一次 `colab [--config <PATH>] exec [-s <SESSION>] --timeout <SEC>`（`--probe-timeout` 默认 30 秒，首轮探活至少 45 秒并对瞬时 `ProbeError` 做最多 2 次短退避重试；未显式传 `--ttl` 时由 `resolve_ttl_s` 按 `--interval` 与 `--probe-timeout` 自动保底 `max(180, min(600, ceil(3 * (interval + probe_timeout) + 30)))`，显式传 `--ttl` 时仍尊重用户值），经 stdin 把 `labmon_ephemeral.py` 里现成的采样、进程核对与日志增量读取函数（`relay_probe`，约 22 KB）送进远端 Jupyter kernel 跑一遍（每个远端入口只送它用到的那部分函数）；一轮新增日志超过 64 KiB 时只带回末尾 64 KiB，另从截掉的前段里带回最后一条 `PHASE` 行与最后一条 `PROGRESS` 行，只出现一次的阶段切换不丢（前提：远端训练须脱离 kernel 启动，用 `labmon colab launch -- <命令>` 即可，避免同步占用 kernel 导致 `exec` 排队超时）；首轮同 `attach` 核对云盘挂载与目标进程，明确核对不过立即退出（退出码 2，不重试）；同时随首轮探活顺带读取远端内核 `/proc/sys/kernel/random/boot_id`，在同时具备 `boot_id` 与目标进程 `(pid, starttime)` 时派生稳定 `instance_id`（`boot-<boot_id>-p<pid>-<starttime>`，支持显式 `--instance-id` 覆盖；未传 `--pid` 或读不到 `boot_id`/`starttime` 时回退随机 ID），同台未重启 VM 重连同一在跑进程复用同一 `instance_id` 不把在跑任务误结转为 `failed`，切换新进程、重跑任务或重启/新开 VM 均自然获得新 `instance_id`（#817）。取回的结果交给同一个 `EphemeralTracker` 拼装标准 `POST /api/ephemeral/push` 载荷，经 `client.call` 内网直连上报（`client.toml` 的各入口交给 tracker 轮换，心跳墙钟上限同 `attach`，都走 `EphemeralTracker.heartbeat`），与 `labmon_ephemeral.py attach` 的载荷、进度解析与收尾完全一致。收到 `action: "stop"` 时经 `colab exec` 调远端 `relay_signal`（与 `attach` 同一套：核对启动时钟，只对独立进程组首进程 `killpg`，先 `SIGTERM` 等 `--grace` 再 `SIGKILL`），补拉一次日志增量再上报终态，之后一律在本机执行 `colab [--config <PATH>] stop [-s <SESSION>]` 释放实例（同 Colab 内客户端收到远程停止即释放）；`--stop-vm` 另让目标自然退出后也释放（相当于 `attach --unassign`）。`colab relay` 仅用于无法走公网推模式的轻量单进程附着，受限于非子进程无退出码且遵循单执行器原则，不提供 `--stop-vm-on-success` 或原地热切新 PID（需要失败宽限、留盘抢救或多任务队列时使用主力模式 `labmon colab launch worker`）。远端连续探测失败达到 `--max-probe-fails`（默认 10 次）时退出（退出码 3，不伪造 `closing`，交由看板按 `ttl_s` 告警）；本机 Ctrl+C 只脱离中继（哪怕同一轮刚探到目标退出，也不收尾、不释放）。绝不做文件传输/环境管理，绝不向远端传递看板令牌。
  - **超时结转、生命周期事件与清理**：在线超过有效截止（普通运行中为 `max(last_seen, RUNNING["started"]) + ttl_s`；临时 Agent 无 `running` 且处于 `--keep-vm` 交棒待命期时按 `handover_until` 延长至最多 1 小时）自动标 `down`：若存在残留 `running` 任务，标 `released: false`、结转为 `failed`（`rc=-1`），复用 `overview._keep_usage` 写入内置 SQLite `usage` 表（顺手补记可选 `accel` 与 `cu_rate`，向后兼容历史行）、写 `host_down` 事件（携带 `ephemeral: true`、`instance_id`）并生成 `host_down:<host_id>:<instance_id>` 告警（`to="both"`）；若确认正常释放关机（`closing: true` 且 `released: true`、无中断任务），补记轻量 `ephemeral_closed` 事件（`ephemeral: true`、`instance_id`）；恢复上线或新实例复用同名 `host_id` 上线写 `host_up`（携带 `ephemeral: true`、`instance_id`、`same_inst`），项目采集按 `host_id` 从 `usage` 表回填 `hide_done_hours` 窗口内历史 `done` 任务以对齐时间线（#816）；若临时 Agent 原处于交棒待命期且无 `running` 任务超时，自动标 `released: true` 并在 `release_reason` 如实写明“交棒等待超时：未收到后续任务，实例可能仍在计费，请确认已 colab stop”（不产 `host_down:`）；离线满 1 小时（无丢失任务）总览隐藏卡片，满 7 天自动清理状态文件与 `series`，保留 30 天用量历史。
  - **24h 参考上限、临期预警与客户端剩余时间辅助（#561、#715、#723）**：服务端统一以 `ephemeral.MAX_RUN_HOURS = 24.0` 与 `ephemeral.ttl_end(started_at)` 为在线临时主机计算参考释放时刻 `ttl_end`（写入全局与项目快照 `hosts[].ttl_end`，离线或已释放为 `null`）；项目页与工作台时间线经 `expiryOf`/`expiryLine` 统一绘制唯一到期截止线；在线且未释放实例连续运行满 22h 或在跑任务预计结束明显越过 24h 线（> 15 分钟）时，生成 `host_expiring:<host_id>:<instance_id>` 告警（`to="both"`）；客户端 `labmon_ephemeral.py` 提供模块级 `remaining_seconds(started_at=None, max_hours=24.0, now=None)` 与 `EphemeralTracker.remaining_seconds(max_hours=24.0, now=None)` 供循环脚本在开新任务前检查剩余窗口。
  - **近期用量汇总（#395）**：`GET /api/ephemeral/usage?days=7|30`（`read` 作用域，缺省 `days=7`，其他值回 400）。合并近 `days` 天（按本地自然日分桶）内 SQLite `usage` 表中 `queue == "ephemeral"` 的历史行与当前在线临时主机的 `running` 任务（跨天按每日交集切分）；普通用户严格按 `users.access(who).projects` 过滤，绝不泄露他人临时主机数据。返回 `{days, since, until, total_hours, total_gpu_hours, total_cu, unrated_hours, jobs_done, jobs_failed, jobs_running, daily: [{date, label, gpu_hours, cu, unrated_hours, jobs}], specs: [{spec, accel, hours, gpu_hours, cu, unrated_hours, jobs_done, jobs_failed, jobs_running, online, last_active, projects: [{id, hours, gpu_hours, cu, unrated_hours, jobs}]}]}`；历史无 `cu_rate` 的行单独累计到 `unrated_hours`，绝不瞎估 CU。明细按规格（#677，`ephemeral.spec_of`：`accel`，实例内存上限 ≥ 40 GiB 时加「 高内存」，空为「未知规格」）分组，不按实例名：`hours` 与 `cu` 按同一实例同一项目的运行区间并集算（并发任务不重复计），`online` 是此刻在线的这种规格台数；用量行从 #677 起记 `mem_gb`，之前的行缺它时，同一 `accel` 在窗口里报了内存的行全是高内存才并入高内存组，否则归不带后缀的组。按 CU、时长从多到少排。
- **个人 Colab 额度摘要与本机同步（#281、#288、#468、#520）**：按登录用户隔离存在 `<state_dir>/ephemeral/users/<user>.json`（绝不写入 `hosts.toml`）。
  - `GET /api/ephemeral/colab`（`read` 作用域）：读取当前登录用户自己的 `{balance, rate, active, updated, expire_at, subscription, last_ended_at, active_at, over_since, over_project, drive, sync_stale, lots, next_lot, pre_open}`（`GET /api/me` 同样带 `colab` 字段；历史落盘 JSON 中可能残留的 `enabled` 字段读取时安全忽略；`subscription` 为可选月度订阅配置 `{grant_day: 1–31, monthly_cu: >0, start_date: YYYY-MM-DD | null}` 或 `null`（#742）；`last_ended_at` 为只读派生字段，记录归属该用户的已结束 Colab 实例最大结束时间戳，在释机、心跳超时或清理时单调持久化并在无锁读路径合并现存记录，绝不擅自归零落盘 `rate`/`active`，供前端弱化过期快照；`sync_stale` 为只读派生字段，快照过时时是 `{reason: "ended"|"age", age_s}`、否则 `null`，判定唯一在 `ephemeral.colab_sync_stale`（#520、#676）；`active_at` 是最近一次带 `active` 的同步时刻（只同步余额、速率不动它）；`over_since` / `over_project` 是这段“活跃数多于在线数”首次发现的时刻与告警挂靠的项目，不多了清空，`ephemeral_unmonitored` 告警据此判“连续两次”；带 `active` 的同步会唤醒挂靠项目立即重采；`drive` 是本机 `rclone` 读到的 Drive 账号额度与脱敏占用分布 `{remote, total_gb, used_gb, trash_gb, free_gb, at, scan?, history?}`（GiB，`at` 是看板收到的时刻；`trash_gb` 优先读 `rclone about` 的 `trashed` 并兼容 `trash`；`scan` 为本机内存脱敏聚合结果 `{at, scope: "full"|"labmon_only", projects: {<proj>: gb}, shared: {datasets, weights, envs, cache, tmp-transfer}, other_drive_gb, trashed_gb}`，绝不含非 `labmon/` 私有目录名或文件名；`history` 为服务端维护的近 30 天走势点 `[{t, used_gb, trash_gb, free_gb, total_gb}]`，最多 200 点），没推过为 `null`；`lots` 是 CU 各批 `[{cu, exp, exp_date, pre, sub?, grant_date?}]`（按 FIFO 先用顺序，已到期的不列）、`next_lot` 是其中最近到期的一批、`pre_open` 表示账里还有来源不明的记账前/超额余额，均为只读派生，#700、#742）。CU 到期日唯一在 `ephemeral.colab_lots` 推算：配置了 `subscription` 且余额 > 0 时，按每月发放日（短月/闰年 2 月自动对齐月末）、不早于 `start_date` 且发放日 + 90 天未过期的全部有效订阅期，按 FIFO 对偶原则从最新一期往回分配 `min(rem, monthly_cu)` 得到各期精确剩余 CU 与精确到期日，余额超出有效订阅总额的部分（中途额外买包或早于首期）自动退回既有 `ledger`/`expire_at` 兜底不丢数额；未配置订阅时沿用原批次账（`ephemeral._ledger_apply`：两次同步之间余额上升超过 1 CU `CU_GRANT_TOL` 记一批发放，时刻取中点、发放 + 90 天到期，开始记账前已有的余额用手填 `expire_at`）。
  - `POST /api/ephemeral/colab`（`project` 作用域或浏览器会话，上限 8 KiB，走 `lease.need`）：增量合并保存本人字段（`balance` 剩余 CU、`rate` 当前 CU/hr、`active` 活跃实例数、`expire_at` 记账前/超额余额的到期日（手填补录，接受 `YYYY-MM-DD` 或 Unix 时间戳）、`subscription` 个人月度订阅配置对象 `{grant_day, monthly_cu, start_date?}` 或 `null` 清除（只改它不动 `updated` 与 `ledger`，本机也可用 `labmon colab subscription [--grant-day N --monthly-cu X [--start-date YYYY-MM-DD] | --clear]` 查看或设置，#742）、`drive` Drive 额度对象或 `null`，只推它不动 `updated`）；响应附带只读字段 `online_count`（当前用户在看板在线的临时主机数，复用 `mine_online` 现算不落盘）；当本次同步携带 `active == 1` 且 `rate > 0`，且本人所属项目下恰好仅有 1 台在线临时主机且其 `cu_rate` 为空时，自动将该实测速率回填为该实例的 `cu_rate`（已有显式 `cu_rate` 不覆盖，多台在线或他人项目绝不回填）。本机命令行可直接跑 `labmon colab sync [--colab-bin PATH] [--dry-run] [--drive-remote 名] [--scan-drive]` 自动调用 `colab usage` 解析并推送（`rclone` 远端发现兼容 `rclone listremotes --long` 与 `~/.config/labmon/rclone-gdrive.env` 中的 `RCLONE_CONFIG_*`，仅传给子进程环境、绝不打印或落盘凭据；只有一个 `drive` 类远端时顺带跑一次 `rclone about <远端>: --json` 推 `drive`，多个时要 `--drive-remote` 指定，没装 rclone 跳过；按方案 D 门控：常规仅跑 `about`，仅当无本地缓存、`|live - last_live| >= 64 MiB`（`live = used - trashed`）且满冷却（默认 45 分钟，`LABMON_DRIVE_SCAN_COOL_S` 可配）或显式 `--scan-drive` 时触发 1 次 `rclone lsjson -R --fast-list --no-modtime --no-mimetype` 并在本机内存脱敏聚合，设 30s 独立超时、超时或超过 50000 条自动降级仅扫 `labmon/` 并标 `scope="labmon_only"`，失败静默沿用缓存；`labmon colab keepalive` 与 `labmon colab relay` 每 15 分钟顺带同步一次），若 `active > online_count` 则在终端追加一行提示引导用 `labmon_ephemeral.py attach` 补挂监控。
  - **严格按人隔离与自动展示**：全局快照本身不含任何人的 `my_colab`；`users.view` 仅为当前登录用户本人注入 `my_colab`——当该用户存在已同步的个人余额/更新时间/到期日/活跃实例/Google Drive 额度、归属本人的 Colab 临时主机或 Colab 用量历史时自动返回个人摘要，从未用过 Colab 则为 `None`（总览自动隐藏）；Colab 页（`#/hosts/colab`）与右侧抽屉（`#/colab`）内置「Google Drive」存储块（与实验室共享盘页共用唯一存储展示组件 `storageOverviewCard`/`storageBar`/`storageTrendSvg`，展示总额度进度条、回收站可清理提示与快捷清理入口（直达 Drive 官方回收站与一键复制本机 `labmon colab drive-cleanup [--drive-remote <名>]` 命令——复用 `_rclone_subprocess_env()` 保持当前终端变量优先于 `~/.config/labmon/rclone-gdrive.env`，执行 `rclone cleanup <remote>:` 成功后自动同步最新额度；看板绝不托管 Google/rclone 凭据，不提供服务端代删回收站接口）、30 天已用容量走势折线图、按项脱敏占用分布及 `full`/`labmon_only` 口径标注与 `--scan-drive` 提示，#736、#768）；其他用户与管理员均不可见他人的个人 Colab 额度与 Drive 存储数据；删除账号时同步清理该状态文件。另注：工作台「+ 新项目」按钮仅打开前端引导抽屉 `#/project/new` 复制 AI 登记提示词，**不提供**页面直接创建项目的后端写接口（项目登记仍唯一走 `PUT /api/project/<id>/config` / `labmon project push`）。

### 出站 HTTPS Agent 主机通道（#402）

面向无入站 SSH 条件的常驻算力主机（包括管理员接入并可按 `users = [...]` 共享的实验室固定服务器，以及普通用户自助接入的个人 macOS/Windows/Linux 私有主机）。与 `transport = "ssh"` 共用唯一主机模型（`hosts.toml` + `labmon/worker/`），上层调度、推演、权限、算力范围与看板 UI 零重复实现。

- **独立受限主机令牌**：每台 `transport = "agent"` 主机由服务端颁发绑定单台 `host_id` 的受限令牌（前缀 `lma_`），仅在 `<state_root>/agent_tokens.json`（权限 `0600`，随冷备备份）存 SHA-256 哈希，明文只在新增、切换为 Agent 或轮换（`POST /api/hosts/external/<id>/token {"rotate": true}`）时返回一次，绝不落盘、不进日志；与 `users.py` 的用户会话/令牌彻底隔离（`lma_` 令牌访问任何普通/管理路由回 401，用户令牌访问 `/api/agent/*` 回 401）。
- **严格白名单控制面（零任意 Shell）**：服务端与零依赖客户端 `labmon/labmon_agent.py`（`GET /api/client/agent.py`）双向硬编码动作白名单 `ALLOWED_OPS`（`ping`、`probe_now`、`worker_start`、`worker_stop`、`worker_cmd`、`override`、`clear_overrides`、`clear_stopped`、`reset_hist`、`project_init`、`queue_ls`、`queue_add`、`queue_rm`、`queue_move`、`queue_par`、`queue_new`、`queue_kill`、`job_log`），所有子进程调用强制 `shell=False`，绝不接受或执行任意命令或远程脚本。客户端 `install/uninstall` 原生支持 macOS `launchd`、Linux `systemd --user` 与 Windows Task Scheduler（`labmon-agent-<hid>`，默认免提权 `AtLogOn` + 可选 `--at-startup` S4U，`pythonw.exe` 无窗启动、极薄稳定入口跨 `labmon update` 复用、`icacls` 加固 token 文件、`--log-file` 5 MiB 单份轮转落盘，全平台透传 `--python`/`--worker-home`）；服务端 `agent_guide` 同时返回 POSIX（`run_cmd` / `install_cmd`）与原生 Windows PowerShell（`win_run_cmd` / `win_install_cmd`）接入命令。
- **主备租约门禁**：所有 `/api/agent/*` 路由均经过主备租约校验，备用看板统一回 `409 {"standby": true, ...}`，客户端按配置的多入口列表自动切换主看板。
- **四个协议端点**：
  - `POST /api/agent/sync`（上限 16 MiB，支持 `Content-Encoding: gzip` 流式限额解压与两级哈希增量同步，#571、#572）：客户端每 15 秒上报本地 `status.json`、探针摘要（复用 `probe.py`）、`queues/*.json` 与增量 `events.jsonl`/`usage.jsonl`/`worker.log`（超过 64 KiB 自动 gzip 压缩，遇旧服务端 400/415 自动回退明文；连续 413 缩批至 16 KiB 仍超限时自动降级跳过 `probe` 保心跳）；状态已过 `worker_stale` 时另带 `worker_alive`（用 `labmon_worker.py ls` 核实 worker 进程在不在，至多 60 秒一次；看板据此分清「worker 慢」与「worker 不在」，慢的不自动拉起，#599）。为少传没变的正文，支持两级增量（请求字段全部可选，与旧版 Agent/服务端双向兼容；哈希只用 `worker/pure.py` 的 `sync_content_hash`/`probe_hashes`，Agent 本机还没有 `worker/pure.py` 或服务端没回过哈希时照旧全量发送）：
    - **Level 1 整份哈希跳过**：`status` 哈希含 `t`（防 `STALE_S` 误判，所以只在 worker 停着、状态文件不再刷新时命中）；`probe` 整份哈希不含顶层采集时刻 `t`，由顶层其余字段与各清单哈希合成（每条清单正文只序列化一次）。与上次服务端确认值一致时传 `status_unchanged: true, status_sha` 或 `probe_unchanged: true, probe_sha, probe_t` 跳过对应正文；服务端复用上次落盘（按 `probe_t` 刷新 `probe["t"]`）。整份状态与日志/事件/用量都没变时，`HEARTBEAT_PERSIST_S = 45` 秒内不重写落盘，只在内存里叠加最新心跳时刻（受 `file_sig` 守卫）。
    - **Level 2 清单级增量**：`probe` 变了但部分清单没变时，传 `probe_delta: true`、`probe`（顶层指标 + 只含变动/新增清单正文）、`probe_unchanged_queues: {queue_key: sha256}` 与合并后期望整份哈希 `probe_sha`；服务端合并后的键集严格等于 `probe.queues ∪ probe_unchanged_queues`（删掉的清单自然剔除），未变清单沿用落盘里已核对的哈希，只对变动清单算哈希，再核对整份哈希；合并后的 `probe` 也不得超过 `SYNC_MAX_BYTES`（16 MiB），超了拒收并要求全量。
    - **响应确认与补发**：响应除下发 `sched.json`/`eta.json`/`returned.json`/`hist_shared.json`/`deps_board.json`、`probe_specs`、主机软上限配置（`cpu_quota`/`mem_quota_gb`/`vram_quota_gb`/`mps_vram_gb`/`allow_shared_gpu`）、期望 `bundle_sha` 与待执行指令外，另回 `status_sha`、`probe_sha`、`probe_queue_shas`、`need_full_status`、`need_full_probe`。服务端只信任本进程写下的落盘摘要（`file_sig` 一致），文件被外部改写或服务端重启后按正文重算；重启后首次收到增量/跳过、落盘缺失、清单基线缺失、缺 `status_sha`/`probe_sha` 或哈希失配时回 `need_full_*: true`（这一轮保留原落盘不清空），客户端清掉对应确认并立即全量补发。确认基线绑定实际回响应的那个入口：增量体只发给它、不随长轮询线程轮转；它没回 200（409 `standby`、网络错误等）就清掉确认，从下一个入口发全量。看板回退到不认这些字段的旧版本时，Agent 下一轮会因响应里没有哈希自动改回全量，之前那一轮的增量体会被旧版当作没有 `status`/部分 `probe` 写下（最多一轮）。服务端仅在离线恢复、首次探针、增量事件/用量或非指标状态跃迁时按 `agent.sync_wakes` 精确唤醒工作台或对应项目采集线程（例行心跳不唤醒）。超过 `AGENT_STALE_S = 90` 秒未同步判定为心跳超时（离线）。
  - `GET /api/agent/poll?timeout=25&put_sig=<sig>`：轻量长轮询，看板有控制指令或下发文件更新时立即唤醒客户端，保证网页与 CLI 控制低延迟送达。
  - `POST /api/agent/ack`（上限 512 KiB，支持 `Content-Encoding: gzip` 流式限额解压，#571）：回报单条白名单指令的结构化结果，唤醒看板侧同步等待的 API/CLI 调用。
  - `GET /api/agent/bundle`：复用 `workerctl.worker_bundle()` 与 `committed("probe.py")` 返回当前 `main` 已提交版本的压缩包与 SHA-256，供客户端原子更新本地 `labmon_worker.py`、`worker/`、`ka.sh` 与 `probe.py`。
- **受限任务日志查看**：`GET /api/queue/log?project=<id>&host=<hid>&jobs=<清单>&job=<任务名>[&root=<目录>][&lines=200]`（`read` 作用域，`own="queue"`，备用回 409），通过 `queuectl.read_job_log` 校验项目权限、目标队列已登记与 `realpath` 路径围栏后返回日志尾部（最多 64 KiB），支持 SSH 与 Agent 双通道，CLI 入口为 `labmon queue log`。
