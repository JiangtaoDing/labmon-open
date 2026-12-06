/* ---------- 两层内嵌使用说明（#456）：第一层就地 ? 问号微提示 helpTip(key)，第二层角色感知就地右侧抽屉 #/help[/<section>] ---------- */
// 所有 ? 气泡与 #/help 指南章节集中维护于此（单一真相源，见 docs/concepts.md 第 200 条），由 CI 校验零死 key / 零孤儿 key、路由有效及权限隔离。
const helpIsAdmin = () => !LIVE || !!ME?.admin;

// 新用户上手的说法（#655）：要向管理员拿什么、拿到后怎么交给 AI。首页「开始使用」、设置码旁的接入指引、本帮助的「快速上手」都从这里取，不另写。
// 内部做法（代码怎么传、任务交到哪）由 lab-experiments skill 讲，这里不写。
const ONBOARD = {
  account: "看板网址、登录名和一次性设置码（设置码 24 小时内有效，用一次就作废）",
  hosts: "给你开通能用的服务器，或把你加入共有算力池",
  ssh: "上传代码用的 SSH 登录：把你电脑上的 SSH 公钥（如 ~/.ssh/id_ed25519.pub）发给管理员，换回 SSH 地址（用户名@地址和端口）；已经能 SSH 登录实验室服务器的不用再要",
  ai: [
    "在「我的账号 → 命令行」点「复制给 AI 的上手指令」，粘贴给 AI 编码助手（如 Claude Code、Codex），它会装好 labmon 和配套 skill",
    "AI 停下来提示时，你本人在终端运行 labmon login 登录",
    "把 SSH 地址告诉 AI，它会按 skill 接入当前项目",
  ],
  never: "口令、设置码、令牌和 SSH 私钥只留在自己手里，不发给 AI。",
  manual: "不用 AI 时：在「我的账号 → 命令行」复制一键安装命令到终端运行，再运行 labmon login，之后按 lab-experiments skill 接入项目。",
};

// 页面上列出 ONBOARD 的几条（首页「开始使用」用）；labmon login 按命令样式显示
const onboardList = (items, tag = "ul") => `<${tag} class="onboard-list">${items.map(x => `<li>${esc(x).replace("labmon login", "<code>labmon login</code>")}</li>`).join("")}</${tag}>`;
const HELP_SECTIONS = [
  {
    id: "quickstart",
    title: "3 步快速跑实验",
    short: "快速上手",
    admin: false,
    pages: ["home", "p"],
    intro: "实验代码、环境和数据由你和 AI 助手按 skill 准备，labmon 负责排队、分配资源和监控。",
    blocks: [
      {
        h: "第 1 步：向管理员要齐这些",
        items: [ONBOARD.account, ONBOARD.hosts, ONBOARD.ssh],
      },
      {
        h: "第 2 步：交给 AI 助手",
        items: [...ONBOARD.ai, ONBOARD.never, ONBOARD.manual],
      },
      {
        h: "第 3 步：接入更多主机、排队与查看进度",
        items: [
          "除了管理员分配的服务器与算力池，也可随时点侧栏「接入主机」或总览「快速指引」复制 AI 接入提示词，接入个人电脑或外部服务器（Google Colab 在实验会话里按需自动调用，无需在此接入）；点任意主机卡片可打开统一详情抽屉，在「这台能做什么」里直接查看该主机支持的全部能力以及不支持项的自然中文原因；需要新建项目时点总览项目表头「+ 新项目」或侧栏末尾「新项目」复制登记提示词交给 AI（不从网页直接建项目）。",
          "AI 按 skill 写任务清单、经 labmon 排队，worker 按显存、内存、CPU 和公平份额自动放行。",
          "在看板总览和项目页看进度与告警；命令行提示客户端或 skill 落后时，运行 labmon update 更新。",
        ],
      },
    ],
    links: [
      ["回到调度总览", "#/"],
      ["前往我的账号", "#/me"],
    ],
  },
  {
    id: "overview",
    title: "总览与调度",
    short: "总览与调度",
    admin: false,
    pages: ["home", "log", "host"],
    intro: "总览页汇总你当前可用的主机负载、项目进度、时间线与调度规则，便于判断任务何时放行以及为何等待。",
    blocks: [
      {
        h: "公平份额与放行顺序",
        items: [
          "同一主机的放行按近期卡·时用量（带半衰期衰减）除以权重计算，用量低的一方先放，不抢占已在运行的任务。",
          "算力池里的主机只算池成员主机上的用量：借来的卡、同一共享盘上没入池的主机不算，在自己卡上跑实验不会让你在池里往后排。",
          "在个人共享独立主机上，机主本人项目享有非抢占优先（不强停他人已在跑任务，有空资源时优先放行机主项目，推演与真放行口径一致）。",
          "等满屏障门槛的任务会成为屏障，后面只放行在它开跑前就能结束的短任务。",
          "等满 4 小时的任务排到最前，用量更少的项目也不再越过它（防饿死），它们之间仍按用量排。",
          "可在调度卡里将自己的项目设为优先（仅在本人名下多个项目之间排前，不越过他人）或临时暂停；权重由管理员调整，暂停只挡新任务放行，正在跑的不中断。",
          "总览的调度卡只列你自己的项目（管理员也一样）；管理员要看或改所有人项目的权重，去「算力池」页的调度卡。",
          "三套按人用量口径各计不同范围，数字不直接互换：组内使用记录（人员页近 30 天）按整机每小时采样统计 SCM 组内机、自用机与公共固定机，不含个人机与 Colab；任务用量与公平份额（调度卡/算力池）按 worker 放行任务的实际卡·时与资源峰值带半衰期衰减累计，算力池只计池内主机；Colab 用量（「我的 Colab」）按个人临时实例规格计卡·时与估算 CU，仅本人可见。",
        ],
      },
      {
        h: "算力池只读份额与项目时间线",
        items: [
          "若你属于共有算力池，可在「算力池」页查看池内空闲卡数、共享清单与积压行数及本人的调度权重与公平份额。",
          "池里的清单由池内各台逐行认领：par=N 是全池合计同时跑几行，行序只是领取先后，严格先后写 after=；项目页把这条清单画成一条车道，在跑的行写由哪台认领；其余成员领不到行（都被认领或全池已跑满 par）是正常在跑，不算「队列受阻」；标「待核验」的行核对输出后用 labmon queue retry 重跑。",
          "点进任意项目页可看近景/全时段时间线、任务依赖连线与每条车道的预计完成时刻；任务放不下时会明确写出等待原因（显存、内存、CPU 或依赖）。",
          "总览的任务卡在任务多时每台主机只先列排位最前的 3 条在等的、在跑的先列 30 行，缺文件、依赖失败、被 CPU 挡、超时的照列；其余点「展开」或进主机页看全部。",
        ],
      },
      {
        h: "记录与告警",
        items: [
          "「记录」页按时间倒序列出与你相关的任务事件、调度调整与主机异常，支持按主机和关键词筛选。",
          "主机或项目出现红/黄告警时，优先看第一句结论与建议动作，无需反复手动登录服务器排查。",
          "主机状态全站统一为 5 个词：在跑、空闲、准备中、暂停接新、掉线；悬停状态徽章看具体原因（如 worker 慢表示进程还在但本轮未写完状态、磁盘闸门触发或失败保修期）。",
        ],
      },
    ],
    links: [
      ["打开调度总览", "#/"],
      ["查看事件记录", "#/log"],
    ],
  },
  {
    id: "standalone",
    title: "接入主机与个人电脑",
    short: "接入主机",
    admin: false,
    pages: [],
    intro: "把自己的 Mac / Windows / Linux 电脑或外租短租机接入看板统一排队，并入总览与侧栏主机列表，不依赖实验室共享盘，也不触碰外平台账号。",
    blocks: [
      {
        h: "AI 优先一键接入与两种连接方式",
        items: [
          "点侧栏「接入主机」打开抽屉后，默认首屏展示 AI 一键提示词，可按「个人电脑 / 外部服务器（临时租借或固定服务器）」切换并实时更新交互式提问提示词（Google Colab 在实验会话里自动调用，无需在此接入）；不用 AI 时可展开下方「手动填写主机配置」表单。",
          "出站 Agent（推荐用于个人电脑和 NAT 后机器）：目标机主动经 HTTPS 连看板，免开入站 SSH，仅接受白名单队列与 worker 控制动作。",
          "入站 SSH（零私钥上传）：看板自动生成专属 Ed25519 公钥，只需在目标机执行一行 authorized_keys 授权命令。",
          "普通用户最多接入 3 台本人私有独立主机，可在内网或公网自助启停与限流本人主机的 worker；若可使用公共固定机，在列表中以只读方式展示且不占私有配额。",
        ],
      },
      {
        h: "防卡顿软上限与原地直跑",
        items: [
          "在编辑抽屉设置 CPU 核数、内存、单卡显存或 Apple Silicon MPS 上限，避免实验把个人电脑卡死（保存后免重启生效）。",
          "默认检测到外部桌面或游戏占卡时会暂停该卡放行；勾选「原地直跑」后，可在工作目录外直接跑项目，状态与日志自动外置到 runs/，不污染 Git 仓库。",
          "跨主机依赖：独立主机（SSH 与出站 Agent）均支持经看板中转与集群主机、其他独立机及 Colab 上游做跨主机 after=/afterany= 串接（看板失联超 15 分钟自动保守停放跨机依赖）；仅多机 gang= 成组起跑仍需共享盘。",
        ],
      },
      {
        h: "归属共享与统一标签",
        items: [
          "全站主机卡以统一标签区分归属、期限、工作盘与连通方式（如「个人」「个人·共享」「本机盘」「仅出站」），默认共享盘常驻自用机不加多余标签。",
          "机主可在总览主机卡、主机页或详情抽屉点「共享给…」，经带头像成员选择器把个人主机主动共享给指定成员（含管理员），或用 labmon host edit <id> --users 管理；被共享成员仅具目录围栏隔离的使用权与脱敏视图，零主机管理权，且机主本人项目享有非抢占优先。",
          "取消勾选某位成员撤回共享时默认温和收尾（立刻停放新任务、在跑任务自然跑完并通知受影响项目）；若这人当前有在跑任务，确认框提供可选勾选以立即受控终止。",
        ],
      },
      {
        h: "外租短租保护",
        items: [
          "外租平台主机填写「租期到期」后，看板会在临近到期前自动提醒，并在到期窗口前停止放行跑不完的新任务，避免任务跑到一半被回收。",
          "看板只做租期提醒与准入截止，绝不登录或操作你的外租平台账号。",
        ],
      },
    ],
    links: [
      ["回到调度总览", "#/"],
      ["接入主机", "#/ext/new"],
    ],
  },
  {
    id: "colab",
    title: "Colab 临时算力",
    short: "Colab",
    admin: false,
    pages: ["fleet:colab"],
    intro: "将个人 Colab 运行时以推模式接入看板监控，统一查看在线状态、运行时长、估算耗电与个人 CU 余额。",
    blocks: [
      {
        h: "个人余额摘要与隐私边界",
        items: [
          "在终端执行 labmon colab sync 可同步本人 CU 余额与速率，看板按余额变化记 CU 批次账（余额上升记一批发放，发放后 90 天到期、先用最早的一批），「我的 Colab」写最近一批何时到期，开始记账前就有的余额可补录到期日；用过 Colab 后总览会自动展示个人摘要，实例释放后未同步或快照满 30 分钟时会自动弱化历史速率与活跃数并提示重新同步；若检测到活跃实例多于看板在线实例，终端会提示用 labmon_ephemeral.py attach 补挂监控。",
          "Colab 属于个人付费算力，不计入组内公平份额；摘要与在线实例仅本人可见，看板绝不托管你的 Google OAuth 凭据，也不会替你抢卡；Colab 上报的任务可作为跨主机 after=/afterany= 的上游被集群机或独立机依赖。",
        ],
      },
      {
        h: "免 Drive 宽限期、事后补挂与 24h 截止预警",
        items: [
          "运行短实验时可不挂载 Google Drive，在宽限期内直接上报心跳与结果，减少反复授权和 I/O 卡顿。",
          "在本机用 labmon colab launch -s <会话> run … 经短 colab exec 脱离 kernel 启动并核对心跳上线（没上线会报错并给出止损命令），上线后后台跑 labmon colab keepalive 每 5 分钟短 exec 保活，收尾用 labmon colab stop 停实例并核对活跃数；若训练已直接跑起但漏包 run，可用 labmon colab launch … attach --pid <PID> [--log <PATH>] 零中断补挂监控与日志进度。",
          "若看板仅部署在内网无公网/边缘入口，可在内网本机运行 labmon colab relay --project <项目ID> --job <任务ID> [--pid <PID>] [--log <PATH>] [--stop-vm] 中继上报远端指标与进度并响应网页「停止实例」，无需把看板令牌下发到远端实例。",
          "高难抢规格实例可在 run 中加 --fail-grace 900：正常跑完照旧释放，非零失败时立即唤醒告警并保留实例进入失败保修期（可原地接管修 bug、网页点「停止实例」提前止损，或到期自动释放防空烧）。",
          "抢卡或下载大体积数据/权重等准备阶段可传 --phase staging（或日志打印 PHASE staging / PHASE running）：非 running 阶段会展示阶段标签并暂停 noprogress 告警与 ETA 推演，进入 running 后自动恢复。周期性「拉数据→算一小段」的任务不要每轮切 staging（准备时长会从已用时长与速度里扣掉，预计结束偏早）：这类任务长时间显示 GPU 0%、显存 0 是正常的，任务明细的「GPU 活动」写所用卡近 10 分钟、1 小时的平均。",
          "同一实例要连续跑多个共享权重的实验时，可用 labmon colab launch … batch --jobs <清单.txt>（与常规主机共用同一套清单语法，或 run --keep-vm 与 release）在同一 host_id 上复用：卡片连续显示已完成 k/N 与当前任务；batch --par N（或清单内 # labmon: par=N）让同一实例最多 N 路同时跑，写「并行 r/N」与各路任务名，全部跑完才统一释放，不要拆假 host_id 各自 --unassign；所有执行端（含 Colab run / batch）均统一注入只读环境变量 $LABMON_PROJ 与 $LABMON_SHARED（挂 --drive-root 时为 Drive 根，否则为空），脚本无需按主机硬编码路径；Colab 里只读得到整台 CPU、内存与整卡显存，几路同时跑时任务表写「整台」「整卡」、主机页水位条画成一段「N 路合计」，这几项峰值不记进按任务的历史；交棒待命期保持在线不误报掉线；跨进程 --keep-vm 交棒期无进程存活，超时收尾不会自动关机，末条务必加 --unassign 或运行 release --unassign 并确认已 colab stop 防空烧。",
          "在线实例在工作台与项目页时间线上会绘制琥珀色虚线 24h 参考释放屏障（与实验室服务器红色租期线区分）；连续运行满 22h 或在跑任务预计越过 24h 释放线时，会同时推送用户与实验会话预警（host_expiring），提醒及时同步 checkpoint 并准备换新实例。",
          "Colab 上的活跃实例连续两次 labmon colab sync 都多于看板在线的临时主机时，会报 ephemeral_unmonitored：多出的实例在计费却没接上看板，请补挂监控或用 labmon colab stop 停掉止损（同步快照已过时不报）。",
          "实例在跑时 labmon colab keepalive（或纯内网看板用的 relay）每 15 分钟顺带同步余额；按当前速率撑不到在跑任务的预计结束，或余额低于 20 CU 时报 colab_budget，提醒充值或停掉不急的实例（快照过时不报）。实验会话的 labmon status 另有「Colab 额度」段：续航、排队任务约要多少 CU 与 Drive 额度。",
        ],
      },
      {
        h: "在线实例、刚结束的实例与按规格的用量",
        items: [
          "只有在线的实例算主机：与其它主机共用同一张主机卡，出现在总览、侧栏、时间线与「我的 Colab」，并在对应项目的「可用算力」里以只读行展示。抢卡是随机分配的，关掉的实例开不回来，所以已结束的不再作为主机显示，只在「刚结束的临时实例」里留一条记录（已释放的留 1 小时，中断了任务的标红、列出任务与产物目录，留 24 小时）。",
          "「近期使用情况」按规格（如 L4、T4、A100，内存 40 GiB 以上另标“高内存”）列用量：每种规格用了多少小时、多少卡·时、约多少 CU，下一行写各项目各用了多少。",
        ],
      },
      {
        h: "Google Drive 存储与脱敏分布",
        items: [
          "「我的 Colab」页与右侧抽屉内置与实验室共享盘同源的「Google Drive」存储块（仅本人可见）：展示总额度进度条、回收站可清理提示、近 30 天已用容量走势折线图，以及按项目/共享白名单目录与 Drive 其他区域聚合的脱敏占用分布。",
          "常规 labmon colab sync 只读额度（rclone about），当活跃占用变化 ≥ 64 MiB 且满 45 分钟冷却时自动触发一次全盘扫描并在本机内存脱敏聚合（绝不上传私有文件名或路径）；全盘超时或条目过多自动降级仅扫 labmon/（标注「仅扫描 labmon/」），也可随时运行 labmon colab sync --scan-drive 立即重扫。",
        ],
      },
      {
        h: "停止与清除",
        items: [
          "在「我的 Colab」页面或抽屉可随时给在线实例发送停止信号；刚结束的实例记录可逐条或全部清除，只删看板记录，保留 30 天用量。",
        ],
      },
    ],
    links: [
      ["打开我的 Colab", "#/fleet/colab"],
      ["打开 Colab 快速抽屉", "#/colab"],
    ],
  },
  {
    id: "account",
    title: "账号、令牌与推送",
    short: "账号与推送",
    admin: false,
    pages: ["me"],
    intro: "在「我的账号」管理登录安全、自定义头像、命令行访问令牌以及手机端告警推送。",
    blocks: [
      {
        h: "安全与自定义头像",
        items: [
          "支持上传自定义图片头像，会同步显示在侧栏与各处人员标识中；也可随时清除恢复为字母缩写。",
          "在「登录与安全」可修改登录口令，并查看或吊销已登录的浏览器会话。",
        ],
      },
      {
        h: "令牌作用域与安全规范",
        items: [
          "日常命令行和 AI 助手请用 labmon login 自动签发令牌，一般无需手动创建；仅无头脚本或临时集成时按最小作用域手动新建。",
          "令牌原文只在创建瞬间显示一次，看板只保存哈希；怀疑泄露时立即吊销。",
        ],
      },
      {
        h: "手机推送与实验会话主动通知",
        items: [
          "支持 Bark（iOS，支持端到端加密）与 ntfy（安卓/多端），可按事件类别静音不需要的提醒（普通成员仅接收本人项目/共享盘超线与暴涨、本人未入池或私有主机、以及当前有在跑/排队任务的公共机与池机掉线提醒；管理员同步支持按类别静音本人项目告警与组内运维），并用「测试推送」即时验证。",
          "「实验会话推送」可单独设置允许时段、节假日与静默规则，且带冷却与每日上限，防止频繁打扰。",
          "太长的推送会截短并注明“详见看板”；Bark 加密推送如果只显示“有新通知，手机没解开加密内容”，说明手机上的 Bark 没来得及解密，到看板上看原文。",
        ],
      },
    ],
    links: [
      ["打开我的账号", "#/me"],
      ["管理访问令牌", "#/me/tokens"],
      ["配置手机推送", "#/me/push"],
    ],
  },
  {
    id: "scm",
    title: "平台服务器与自动运维",
    short: "平台与运维",
    admin: true,
    pages: ["fleet:slots", "fleet:disk"],
    intro: "集中管理组内 SCM 平台服务器的状态探测、保活守护、借用协作、批量续租与异常停机自动拉起。",
    blocks: [
      {
        h: "只读探测、核对与续租原则",
        items: [
          "看板按周期只读探测组内服务器负载、显存与本地盘写入；「与平台核对」只读同步作业列表与克隆配置，不改动在跑作业。",
          "平台操作遵守像人操作原则：验证码由人工输入，出错不自动重试，操作他人正在跑实验的机器需先确认已沟通并勾选风险项。",
        ],
      },
      {
        h: "保活守护与借用",
        items: [
          "开启保活守护后，GPU 持续空闲达阈值时自动开启看板保活，见到实验或这人自己的负载立即让路；核实空转用户保活后可安全接管。",
          "借用他人空卡或轻用机器前需勾选已和这人说好；借用中按约定给对方留出资源并在到期前停止放行，归还时仅清理本次临时目录与占位。",
          "借来的服务器与开了共享队列的算力池在同一共享盘上时，借用项目在池里的共享清单由它和池内各台一起逐行认领，不用挪行；要还了起不再领新行，在跑的照常跑完，剩下的池接着领。",
        ],
      },
      {
        h: "自动续租与异常停机自动拉起",
        items: [
          "两段式自动续租支持空闲窗口温和续租与临期强续保卡（支持单台按期号设置「本期不续」豁免），登录态失效时立即推紧急告警而不自动尝试登录。",
          "平台异常停机自动拉起仅在连续失联达门槛且只读核对确认作业已停后，复用克隆配置单次拉起保卡，失败即熔断转人工。",
        ],
      },
    ],
    links: [
      ["打开平台服务器", "#/fleet"],
      ["打开自动运维抽屉", "#/fleet/auto"],
      ["打开批量续租", "#/fleet/renew"],
      ["查看共享盘", "#/fleet/disk"],
    ],
  },
  {
    id: "pool",
    title: "算力池与成员权重",
    short: "算力池",
    admin: true,
    pages: ["pool"],
    intro: "将多台同共享域主机编排为逻辑算力池，统一管理独占策略与成员调度权重；池里的清单进共享队列，池内各台逐行认领。",
    blocks: [
      {
        h: "独占模式与开放模式",
        items: [
          "独占模式禁止向池内单台主机直投清单，所有实验必须经算力池统一提交（普通成员仅属单个池时裸 pool 自动指向该池，亦可用 pool:<id> 执行 project init 与队列操作），池内各台按公平份额逐行认领。",
          "开放模式既允许经算力池提交，也允许直投单台主机，适合过渡期或混用场景；配置了 user_root_prefix（支持 {user}/{user_lower}/{person}/{disk_dir}）的池会自动将普通成员项目目录隔离到个人受控前缀下。",
          "同共享盘且在项目可用算力范围内的池外空闲主机（含借用机）可对池内排队清单产出只读负载均衡分流建议；独占池目标统一指向 pool:<id>，严守权限与借用隔离。",
        ],
      },
      {
        h: "成员调度权重与公平份额",
        items: [
          "在算力池编辑抽屉或卡片「调权重」入口可为各成员设置权重（默认 ×1，可一键恢复均分），实时同步到池内各台主机的 sched.json。",
          "管理员在公共主机、算力池页、总览时间线与公平份额卡中可直接查看各人各项目的占用与共享清单明细（日常项目表仍只列本人项目，他人私有主机保持隐藏）；普通成员仅在算力池页只读查看全池份额与本人项目，他人任务统一脱敏为「他人占用」。",
        ],
      },
      {
        h: "GPU 与 CPU 占用视图",
        items: [
          "池顶部以算力（去保活 GPU 平均利用率）、显存（按可见项目/他人/外部/空闲实测 GiB 分段）、CPU（全部在跑任务按项目拆核 + 系统与其他 + 空闲）与内存（在跑任务实测按项目 + 他人占用 + 系统与其他 + 页缓存 + 空闲，GiB）四行水位条汇总全池占用；页缓存是读写文件留下的、内核要内存时先回收，放行与内存闸门不算它。机架卡内每张已占用卡槽以双微条直观呈现算力利用率与显存余量，下方附单机 CPU 与内存占用栏并区分 GPU 与纯 CPU 运行数。",
        ],
      },
      {
        h: "共享队列（逐行认领）",
        items: [
          "池里的清单一律登记在池的共享队列：不整条落到一台，池内各台在清单锁里逐行认领，par=N 是全池合计（缺省 1 仍串行），严格先后写 after=。看板不落机、不窃取、不撤离。同一共享盘上项目可用的几台也可以一起领同盘域 domain 的共享清单（labmon queue new domain …）。",
          "出站 Agent 主机不能入池。",
          "同共享盘借来的服务器按借用项目一起认领。池卡写各台认领着几行、借来的卡认领几行与还没认领的积压行数。认领它的主机失联满 10 分钟的行冻结，结果未知的行待核验，都要项目方确认后 labmon queue retry（失联的加 --force）。",
        ],
      },
    ],
    links: [
      ["打开算力池页", "#/pool"],
      ["新建算力池", "#/pool/new"],
    ],
  },
  {
    id: "people",
    title: "人员与公网权限",
    short: "人员与权限",
    admin: true,
    pages: ["fleet:people"],
    intro: "统一管理组内人员名册、看板登录账号绑定、主机授权以及管理员公网操作许可。",
    blocks: [
      {
        h: "人员绑定与账号隔离",
        items: [
          "把登录账号绑定到组内人员名后，这人名下的 SCM 服务器、项目归属、共享盘目录与调度份额会自动关联。",
          "普通用户仅能看到本人项目、已授权主机和本人名下服务器，看不到他人明细与管理员入口。",
        ],
      },
      {
        h: "三套按人用量口径与个人机隔离",
        items: [
          "组内使用记录（人员卡与人员详情近 30 天）：按整机每小时采样统计，包含 SCM 组内服务器、自用主机与公共固定机（SSH / Agent）；个人私有/个人共享机与 Colab 临时实例严格隔离，不进入组内公开使用记录，仅本人可见。",
          "任务用量与公平份额（调度卡与算力池）：按 worker 放行任务的实际卡·时与资源峰值累计（带半衰期衰减），算力池仅计池内成员主机；个人机仅在本机内做公平份额，Colab 不计入组内公平份额。",
          "Colab 个人用量（「我的 Colab」）：按个人临时实例规格统计的时长、卡·时、估算 CU 与 90 天批次余额账，严格仅本人可见。",
        ],
      },
      {
        h: "公网入口与操作许可",
        items: [
          "内网管理员默认具备平台操作权限；公网入口额外要求为该管理员单独开启「公网平台操作许可」（默认关闭，降级自动清除，仅可在内网或本机命令行开启）。",
          "算力池管理、部署、集群机/公共机的 worker 代码推送与账号管理始终仅限内网管理员，不随公网平台操作许可放开（普通用户可不限入口自助启停本人名下独立外部主机的 worker）。",
        ],
      },
    ],
    links: [
      ["打开人员与账号", "#/fleet/people"],
      ["查看操作记录", "#/log"],
    ],
  },
];

const HELP_TIPS = {
  sched: {
    title: "调度与公平份额",
    def: "按近期卡·时用量除以权重决定谁先放行，用量少的一方优先，绝不抢占正在跑的任务。",
    pts: [
      "同一人名下多个项目合并计用量；单项目权重、优先与暂停可在此调整，对所有主机生效。",
      "因资源不足等满屏障门槛的任务会成为屏障，后面只放行在它开跑前能结束的短任务；等满 4 小时的排到最前，谁都不再越过它。",
    ],
    sec: "overview",
  },
  pool_mode: {
    title: "算力池独占 / 开放模式与共享队列",
    def: "决定成员是否必须经算力池统一提交清单，还是允许直投池内单台主机；经池提交的清单一律进池的共享队列。",
    pts: [
      "独占模式：禁止直投单台，所有任务经算力池提交。",
      "开放模式：既可经算力池提交，也可直接投给单台主机。",
      "共享队列：池里的清单不整条落到一台，池内各台逐行认领；par=N 是全池合计同时跑几行（缺省 1 仍串行），严格先后写 after=。",
    ],
    sec: "pool",
    userSec: "overview",
  },
  pool_weight: {
    title: "算力池成员权重",
    def: "成员调度权重决定多人在同一算力池竞争卡时的目标份额比例，默认每人 ×1 均分。",
    pts: [
      "放行时按「近期用量 ÷ 成员权重」从小到大排序，权重越高可获得的长期卡·时越多。",
      "空闲卡仍会立即放行给有任务的人，不浪费算力。",
    ],
    sec: "pool",
    userSec: "overview",
  },
  ext_transport: {
    title: "独立主机接入方式",
    def: "按目标机网络环境选择「出站 Agent」或「入站 SSH」，两种方式都不依赖集群共享盘。",
    pts: [
      "出站 Agent：目标机主动经 HTTPS 连看板，免开入站 SSH，适合个人电脑和 NAT 后主机。",
      "入站 SSH：看板自动生成专属 Ed25519 公钥，只需粘贴一行授权命令，零私钥上传。",
    ],
    sec: "standalone",
  },
  ext_quota: {
    title: "资源软上限（防卡顿）",
    def: "限制 labmon 在这台主机上最多可占用的 CPU、内存、单卡显存或 MPS 显存。",
    pts: [
      "修改保存后免重启 worker 自动生效，避免实验把个人电脑日常交互卡死。",
      "默认检测到外部桌面或游戏占卡时暂停该卡放行，个人电脑建议保持关闭共享放行。",
    ],
    sec: "standalone",
  },
  ext_outside: {
    title: "工作目录外原地直跑",
    def: "开启后允许直接在已有代码目录里建清单跑实验，无需把代码搬进工作目录。",
    pts: [
      "运行状态与日志会自动外置到工作目录的 runs/ 下，不污染原 Git 仓库。",
      "敏感系统目录仍会被硬边界拦截；公共多人主机建议保持关闭。",
    ],
    sec: "standalone",
  },
  ext_lease: {
    title: "外租平台短租保护",
    def: "登记外租机器的到期时刻后，看板自动做临期提醒与到期前准入截止。",
    pts: [
      "到期窗口前不再放行预计跑不完的新任务，减少任务中途被回收的风险。",
      "看板只读不操作你的外租平台账号，续租或迁移仍由你本人处理。",
    ],
    sec: "standalone",
  },
  colab_cu: {
    title: "我的 Colab 摘要与防回收",
    def: "个人 Colab 额度与在线实例监控仅本人可见，看板不托管 Google 凭据也不替你抢卡。",
    pts: [
      "终端运行 labmon colab sync 即可同步 CU 余额；实例释放后未重新同步或快照满 30 分钟会自动弱化历史速率并提示刷新。",
      "长任务建议脱离 notebook kernel 运行并保持心跳上报，减少页面断连导致的回收风险。",
      "按 CU 计费的 Colab 实例空转会按速率收紧 gpu_idle 告警（A100 等高耗卡 5 分钟、L4 8 分钟、T4 10 分钟）并提示止损；任务完成/状态输出会标明产物落在容器本地盘（销毁即丢失）还是 Google Drive（释放后保留）。",
    ],
    sec: "colab",
  },
  colab_drive: {
    title: "Google Drive 额度与脱敏分布",
    def: "消费本机 rclone 同步的个人 Drive 额度、回收站、30 天走势与按项脱敏占用分布，与实验室共享盘共用统一存储展示组件。",
    pts: [
      "常规同步只跑 rclone about；活跃占用变动 ≥ 64 MiB 且满冷却时触发一次本机脱敏扫描，也可手动运行 labmon colab sync --scan-drive 立即扫描。",
      "全盘扫描（full）只上报白名单项目/共享目录与「Drive 其他」汇总，绝不上传私有路径；超时或条目过多自动降级为「仅扫描 labmon/」（labmon_only）。",
    ],
    sec: "colab",
  },
  scm_ops: {
    title: "SCM 平台管理与核对",
    def: "按周期只读探测组内服务器状态与本地盘写入，所有平台写操作均遵守像人操作原则。",
    pts: [
      "「与平台核对」只读拉取作业列表与克隆配置，不中断正在运行的作业。",
      "验证码始终由人工输入，出错不自动重试；动他人正在跑实验的机器前须确认已沟通。",
      "关机后这台直接从清单删掉，核对不再报它；开机参数、事件与用量留着，要用就在池里点「+ 开新的」，端口优先沿用这人上次关掉的那台。",
    ],
    sec: "scm",
  },
  scm_borrow: {
    title: "组内服务器借用",
    def: "经沟通确认后临时借用他人空闲或轻用服务器跑自己的项目，还卡时自动清理边界。",
    pts: [
      "仅在对方空卡、只有受管保活或轻用且另勾「也借」时放行，并按约定给对方留出资源。",
      "归还时只停本次 worker、占位与受管保活并清理临时目录，不动对方其它进程与文件。",
    ],
    sec: "scm",
  },
  scm_auto: {
    title: "自动运维（保活 / 续租 / 拉起）",
    def: "统一管理保活守护、两段式自动续租与平台异常停机自动拉起三项保卡能力。",
    pts: [
      "保活守护：持续空闲自动开保活、见到实验立刻让路；两段式自动续租支持单台按期豁免。",
      "异常拉起仅在连续失联且只读核对确认已停后单次重开，登录态失效绝不自动填验证码。",
    ],
    sec: "scm",
  },
  acc_tokens: {
    title: "访问令牌与作用域",
    def: "供命令行与自动化脚本经 Authorization: Bearer 请求头访问看板接口。",
    pts: [
      "日常终端和 AI 会话用 labmon login 自动管理，一般无需手动新建。",
      "令牌原文只在建好时显示一次，看板只存哈希，按最小作用域分配并可随时吊销。",
    ],
    sec: "account",
  },
  acc_push: {
    title: "手机推送与时段规则",
    def: "通过 Bark 或 ntfy 将主机掉线、租期提醒与实验完成消息推送到手机。",
    pts: [
      "可按事件类别自由开关静音（项目异常与共享盘提醒、主机掉线与租期、实验会话请求等），并用「测试推送」即时检查通道是否连通。",
      "实验会话主动推送支持独立时段、节假日过滤与频率上限，避免夜间刷屏。",
    ],
    sec: "account",
  },
  usage_scopes: {
    title: "三套按人用量口径",
    def: "看板内三套按人用量各自统计不同范围，数字不直接相加或互换：",
    pts: [
      "组内使用记录（人员卡与近 30 天明细）：按整机每小时采样统计 SCM 组内服务器、自用主机与公共固定机（SSH / Agent）；个人私有/个人共享机与 Colab 临时实例不进入，仅本人可见。",
      "任务用量与公平份额（调度卡与算力池）：按 worker 放行任务的实际卡·时与资源峰值累计（带半衰期衰减），算力池仅计池内成员主机，Colab 不计入组内公平份额。",
      "Colab 个人用量（「我的 Colab」）：按个人临时实例规格统计的运行时长、卡·时与估算 CU 消耗，严格仅本人可见。",
    ],
    sec: "people",
    userSec: "overview",
  },
};

function helpVisibleSections() {
  const adm = helpIsAdmin();
  return HELP_SECTIONS.filter(s => !s.admin || adm);
}

function helpSecFor(key) {
  const t = HELP_TIPS[key];
  if (!t) return null;
  const vis = helpVisibleSections();
  const pick = id => id && vis.some(s => s.id === id) ? id : null;
  if (!helpIsAdmin() && t.userSec) return pick(t.userSec);
  return pick(t.sec) || pick(t.userSec);
}

function helpDefaultSection(r) {
  const vis = helpVisibleSections();
  const key = r?.kind === "fleet" ? `fleet:${r.tab || "slots"}` : (r?.kind || "home");
  const hit = vis.find(s => (s.pages || []).includes(key));
  return hit ? hit.id : (vis[0]?.id || "quickstart");
}

function helpTip(key) {
  const t = HELP_TIPS[key];
  if (!t) return "";
  return `<button type="button" class="htip-btn" data-help="${esc(key)}" aria-label="${esc(t.title)} 说明" aria-expanded="false" aria-haspopup="dialog">?</button>`;
}

let HTIP = null;   // 当前打开的问号微提示：{key, btn}

function helpTipClose() {
  const el = document.getElementById("htip");
  if (el) { el.hidden = true; el.innerHTML = ""; }
  if (HTIP?.btn) HTIP.btn.setAttribute("aria-expanded", "false");
  HTIP = null;
}

function helpTipPlace() {
  if (!HTIP) return;
  const el = document.getElementById("htip"), btn = HTIP.btn;
  if (!el || el.hidden || !btn || btn.isConnected === false) return helpTipClose();
  const vw = window.innerWidth || 1280, vh = window.innerHeight || 900;
  const pad = 10;
  if (vw <= 600) {
    el.style.left = `${pad}px`;
    el.style.right = `${pad}px`;
    el.style.top = "";
    el.style.bottom = "";
    const r = btn.getBoundingClientRect ? btn.getBoundingClientRect() : {bottom: 120, top: 96};
    const h = el.offsetHeight || 180;
    const below = r.bottom + 8 + h <= vh - pad;
    const top = below ? Math.max(pad, r.bottom + 8) : Math.max(pad, Math.min(vh - h - pad, r.top - h - 8));
    el.style.top = `${Math.round(top)}px`;
    return;
  }
  el.style.right = "";
  el.style.bottom = "";
  const r = btn.getBoundingClientRect ? btn.getBoundingClientRect() : {left: 100, right: 120, top: 80, bottom: 100};
  const w = el.offsetWidth || 320, h = el.offsetHeight || 160;
  let left = r.left - 8;
  if (left + w > vw - pad) left = vw - w - pad;
  if (left < pad) left = pad;
  let top = r.bottom + 8;
  if (top + h > vh - pad && r.top - h - 8 >= pad) top = r.top - h - 8;
  else if (top + h > vh - pad) top = Math.max(pad, vh - h - pad);
  el.style.left = `${Math.round(left)}px`;
  el.style.top = `${Math.round(top)}px`;
}

function helpTipToggle(btn) {
  const key = btn?.dataset?.help;
  if (!key || !HELP_TIPS[key]) return;
  if (HTIP && HTIP.btn === btn) return helpTipClose();
  helpTipClose();
  const t = HELP_TIPS[key], sec = helpSecFor(key);
  const el = document.getElementById("htip");
  if (!el) return;
  const pts = (t.pts || []).map(x => `<li>${esc(x)}</li>`).join("");
  const more = sec ? `<div class="htip-ft"><a class="htip-more" href="${esc(DH.help(sec))}" data-help-go="${esc(sec)}">查看详细说明 →</a></div>` : "";
  el.innerHTML = `<div class="htip-hd"><b>${esc(t.title)}</b><button type="button" class="ib htip-x" data-help-close aria-label="关闭说明">${icon("x")}</button></div>`
    + `<p class="htip-def">${esc(t.def)}</p>`
    + (pts ? `<ul class="htip-pts">${pts}</ul>` : "")
    + more;
  el.hidden = false;
  btn.setAttribute("aria-expanded", "true");
  HTIP = {key, btn};
  helpTipPlace();
}

function helpDrawer(secId) {
  const vis = helpVisibleSections();
  const cur = vis.find(s => s.id === secId) || vis.find(s => s.id === helpDefaultSection(BG || route())) || vis[0];
  const adm = helpIsAdmin();
  const tabs = vis.map(s => {
    const on = s.id === cur.id;
    return `<a class="help-tab${on ? " on" : ""}" href="${esc(DH.help(s.id))}"${on ? ' aria-current="page"' : ""}>${esc(s.short || s.title)}</a>`;
  }).join("");
  const blocks = (cur.blocks || []).map(b => `<section class="help-blk"><h3>${esc(b.h)}</h3><ul>${b.items.map(x => `<li>${esc(x)}</li>`).join("")}</ul></section>`).join("");
  const links = (cur.links || []).length
    ? `<div class="help-links">${cur.links.map(([lbl, href]) => `<a class="btn mini-btn" href="${esc(href)}">${esc(lbl)}</a>`).join("")}</div>` : "";
  const idx = vis.findIndex(s => s.id === cur.id);
  const prev = idx > 0 ? vis[idx - 1] : null, next = idx >= 0 && idx < vis.length - 1 ? vis[idx + 1] : null;
  const pager = (prev || next)
    ? `<div class="help-pager">${prev ? `<a class="btn mini-btn" href="${esc(DH.help(prev.id))}">← ${esc(prev.short || prev.title)}</a>` : "<span></span>"}${next ? `<a class="btn mini-btn" href="${esc(DH.help(next.id))}">${esc(next.short || next.title)} →</a>` : ""}</div>`
    : "";
  return dHead(`<span class="fav">${icon("help")}</span>`, "使用说明", adm ? "实验流程、算力池与平台运维指南" : "常用流程、独立主机与账号指南")
    + `<div class="db help-db" id="help-drawer" data-help-sec="${esc(cur.id)}">`
    + `<nav class="help-tabs" aria-label="使用说明目录">${tabs}</nav>`
    + `<div class="card help-card"><div class="help-chd"><h2>${esc(cur.title)}</h2><p class="sm mut">${esc(cur.intro)}</p></div>${blocks}${links}</div>`
    + pager
    + `</div>`;
}
