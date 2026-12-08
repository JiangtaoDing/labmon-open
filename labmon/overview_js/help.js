/* ---------- 两层内嵌使用说明（#456、#757、#769）：就地 ? 微提示 helpTip(key) + 角色感知抽屉 #/help[/<section>] + 原地按需图文展开 ---------- */
// 单一真相源（docs/concepts.md 第 200 条），由 CI 校验零死 key / 零孤儿 key、路由有效及权限隔离。
const helpIsAdmin = () => !LIVE || !!ME?.admin;

// 新用户上手说法（#655）：首页「开始使用」、接入指引与帮助「快速开始」共用此对象。
const ONBOARD = {
  account: "看板网址、登录名和一次性设置码（设置码不是登录口令，24 小时有效、用一次作废，需先在登录页「用设置码激活」设个人口令）",
  hosts: "给你开通能用的服务器，或把你加入共有算力池",
  ssh: "上传代码用的 SSH 登录（尚未配好本机 SSH 时，由管理员开启「配本机 SSH」并私下发固定私钥；已配好本机 SSH 的直接沿用即可）",
  ai: [
    "在首页或「我的 → 账号与安装」点「复制给 AI 开始上手」贴给 AI 助手，由它装好 labmon 和 skill",
    "AI 提示时，本人在终端运行 labmon login 登录",
    "若管理员开启了「配本机 SSH」，按 AI 提示告知管理员私下发来的固定私钥文件路径即可自动配通，再按 skill 接入项目",
  ],
  never: "口令、设置码、令牌和 SSH 私钥内容只留自己手里，不贴给 AI（配 SSH 时仅可告知本机私钥文件路径，勿让 AI 读取私钥内容）。",
  manual: "不用 AI 时：在「我的 → 账号与安装」复制一键安装命令，再运行 labmon login。",
};

// 页面上列出 ONBOARD 条目（首页「开始使用」用）；labmon login 按命令样式显示
const onboardList = (items, tag = "ul") => `<${tag} class="onboard-list">${items.map(x => `<li>${esc(x).replace("labmon login", "<code>labmon login</code>")}</li>`).join("")}</${tag}>`;

const HELP_INTRO_URL = "intro.html";
const HELP_SEC_ALIAS = {colab: "standalone", account: "faq"};

// 抽屉内原地按需展开的图文教程与架构/算法小节（#769，首次展开时经 api() 拉取 intro.html 并内存缓存，Shadow DOM 隔离）
const HELP_DEEP_SPECS = {
  quick: {label: "图文：AI 3 步上手与时间线色块图例", ids: ["quick-visuals"]},
  arch: {label: "图文：整体架构与各部分配合", ids: ["what", "parts"]},
  algo: {label: "图文：调度与算法原理（15 节详解）", ids: ["algos"], algoToc: true},
  colab: {label: "图文：Google Colab 是什么、怎么配合用", ids: ["colab-guide"]},
  push: {label: "图文：手机推送怎么配（Bark / ntfy 手把手图解）", ids: ["push-guide"]},
  full: {label: "展开完整架构、算法与全套图文指南", full: true},
};

const HELP_SECTIONS = [
  {
    id: "quickstart",
    title: "快速开始",
    short: "快速开始",
    admin: false,
    pages: ["home", "p"],
    intro: "你和 AI 管代码与数据，labmon 管排队、分卡和盯进度。",
    blocks: [
      {h: "1. 准备账号和算力", items: [ONBOARD.account, ONBOARD.hosts, ONBOARD.ssh]},
      {h: "2. 让 AI 帮接项目", items: [...ONBOARD.ai, ONBOARD.never, ONBOARD.manual]},
      {
        h: "3. 看进度与加项目",
        items: [
          "总览和项目页看排队进度与告警；新项目点「+ 新项目」或侧栏「新项目」复制指令给 AI。",
          "点顶层「主机」统一查看全部算力，点右上角或侧栏「主机」组末尾「+ 接入主机」接入自己的电脑或外部机；点主机卡片可在「这台能做什么」看它支持的功能。",
        ],
      },
    ],
    deeps: ["quick"],
    links: [["调度总览", "#/"], ["我的账号", "#/me"]],
  },
  {
    id: "overview",
    title: "看懂排队与状态",
    short: "排队与状态",
    admin: false,
    pages: ["home", "log", "host", "hosts:all"],
    intro: "大家怎么轮流用卡、任务为什么在等，以及主机状态怎么看。",
    blocks: [
      {
        h: "怎么轮流用卡",
        items: [
          "按竞争期用卡多少除以权重轮流放行（单人独用不攒人层债，仅 ≥2 人并用/排队时计人层账），用得少先跑，不打断在跑任务；等太久的会排到最前。",
          "算力池清单由池内各台逐行认领；在共享的个人电脑上，机主项目有空卡时先跑。",
        ],
      },
      {
        h: "为什么在等",
        items: [
          "多为显存、内存或 CPU 暂不够，或在等独占排空与前置任务；总览与算力池页的 6 列排队表用短标签标明状态（依赖失败/缺文件/超租期红黄凸显，悬停看完整原因），并按池去重展示预计落机与开跑时间；他人排队以匿名「他人排队」标出所需卡数与状态，不露明细。",
          "复用旧 tag 跑更大的新模型时，跑出首条自身实测前若显式 vram=/ram= 远高于旧历史，会先按提示值保守估算防 OOM，首条跑完后自动切回实测。",
          "总览「项目与调度」卡（及算力池页「调度」卡）可把自己的项目标为优先或暂停；暂停只挡新任务，在跑的自然跑完。",
        ],
      },
      {
        h: "主机状态与告警",
        items: [
          "总览顶栏右侧「自定义」支持 3 档场景预设（实验聚焦 / 全局运维 / 极简盯屏）、7 个模块显隐与拖拽/↑↓ 调序、密度开关与恢复默认，桌面与手机端独立保存；告警红框始终置顶不可隐藏，看板服务隐藏后遇异常提醒仍自动露出提醒条。",
          "总览「主机概况」默认高密度紧凑展示（可一键切回卡片，窄屏超 4 台时星标置顶主机与异常/快到期/在跑主机优先露出），项目行与主机行左侧 ☆ 星标可置顶常用项；任务卡的占用时间线与任务列表（在跑/等待）在桌面与手机端均默认开启，支持分别独立开关并按端形态独立记忆（两项均关时自动隐藏任务卡）。",
          "主机统一 5 种状态：在跑、空闲、准备中、暂停接新、掉线；悬停标签看原因。",
          "红/黄告警先看第一句提示，历史去「记录」页搜；组内使用记录、公平份额与 Colab 用量范围不同，不直接相加。",
        ],
      },
    ],
    deeps: ["arch", "algo"],
    links: [["调度总览", "#/"], ["事件记录", "#/log"]],
  },
  {
    id: "standalone",
    title: "接自己的电脑和服务器",
    short: "接入主机",
    admin: false,
    pages: ["hosts:custom", "hosts:colab"],
    intro: "接入个人电脑或外部服务器一起排队，以及 Google Colab 用法。",
    blocks: [
      {
        h: "接入个人电脑或外部服务器",
        items: [
          "在「主机」页右上角或侧栏「主机」组末尾点「+ 接入主机」，选「个人电脑」或「外部服务器（临时租借 / 固定服务器）」，复制提示词给 AI 即可，也可展开手动表单；接入后可在「主机 → 独立主机」集中管理，点任意主机卡片均就地展开详情抽屉。",
          "个人电脑和内网机推荐主动连看板（免开 SSH）；外网机用专属公钥授权，不传私钥。每人最多接 3 台。",
        ],
      },
      {
        h: "防卡顿与共享",
        items: [
          "编辑抽屉可设 CPU、内存和显存上限防卡死；勾「原地直跑」可用现有目录，日志放 runs/ 不乱仓库。",
          "点「共享给…」可共享给指定同学，对方只能交任务不能改设置；撤回默认等在跑任务结束。",
        ],
      },
      {
        h: "外租机与 Google Colab",
        items: [
          "外租机填到期时间后临期自动提醒并提前停放跑不完的新任务；看板绝不登录你的外租账号。",
          "Google Colab 在实验会话按需自动调用，不用在此接入；跑 labmon colab sync 同步 CU 余额与 Drive 空间，仅本人可见。",
        ],
      },
    ],
    deeps: ["colab"],
    links: [["全部主机", "#/hosts"], ["独立主机", "#/hosts/custom"], ["我的 Colab", "#/hosts/colab"], ["接入主机", "#/ext/new"]],
  },
  {
    id: "faq",
    title: "常见问题",
    short: "常见问题",
    admin: false,
    pages: ["me"],
    intro: "排查排队、控制任务、开通知和更新命令行的速查。",
    blocks: [
      {
        h: "排队不动 / 暂停与重跑",
        items: [
          "进项目页看等待原因（缺资源、等前置任务、暂停或临期保护）；前置失败修好后用 labmon queue retry 重跑。",
          "调度卡点「优先」或「暂停」调顺序；急停或重跑任务让 AI 处理，或用 labmon queue kill / retry。",
        ],
      },
      {
        h: "手机通知、账号与更新",
        items: [
          "「我的 → 通知推送」配 Bark（iOS）或 ntfy 并点「测试推送」，支持按类别静音和设允许时段。",
          "「我的 → 安全与令牌」可改口令、吊销其他登录和管令牌，「账号与安装」可换头像；提示过旧跑 labmon update。",
        ],
      },
    ],
    deeps: ["push"],
    links: [["我的账号", "#/me"], ["调度总览", "#/"]],
  },
  {
    id: "scm",
    title: "平台服务器与自动运维",
    short: "平台与运维",
    admin: true,
    pages: ["hosts:scm", "disk"],
    intro: "组内平台服务器的巡检、保活守护、借用、自动续租与异常拉起。",
    blocks: [
      {
        h: "巡检与平台操作",
        items: [
          "定时只读探测负载与本地盘；「与平台核对」只同步列表不打断实验。",
          "验证码手动输入、出错不重试；动他人正在跑实验的机器前须先沟通确认。",
        ],
      },
      {
        h: "保活、借用与自动运维",
        items: [
          "保活守护在空闲时开保活、见实验立刻让路；借用前须确认已说好，归还只清本次临时目录与保活。",
          "自动续租支持空闲温和续租与临期保卡（单台可设「本期不续」）；异常停机核对已停后最多重开一次，登录失效立即告警。",
        ],
      },
    ],
    links: [["平台服务器", "#/hosts/scm"], ["自动运维", "#/hosts/scm/auto"], ["批量续租", "#/hosts/scm/renew"], ["共享盘", "#/disk"]],
  },
  {
    id: "pool",
    title: "算力池与成员权重",
    short: "算力池",
    admin: true,
    pages: ["pool"],
    intro: "把同盘多台主机编成算力池，统一管模式、成员权重和共享队列。",
    blocks: [
      {
        h: "模式与共享队列",
        items: [
          "独占模式须经池交清单、池内各台逐行认领（并发撞车静默跳过）；开放模式也可直投单台。主动连看板的主机不能入池。",
          "池内保留 exclusive=host / gpu，单条独占或大任务仅由预计最快腾空的 1 台单点预约排空（支持短任务回填，其余主机满速运行；原机掉线或满盘自动切换）。",
          "多人共享盘池推荐配目录围栏 user_root_prefix 隔离成员目录；同盘借用机可一起认领并同步池权重（用量不计池内份额）。失联超 10 分钟或结果不明的行冻结等确认。",
        ],
      },
      {
        h: "权重与占用",
        items: [
          "「调权重」实时同步到池内主机（默认 ×1）；管理员见明细，普通成员见汇总与自己项目，他人显「他人占用」。",
          "顶部汇总算力、显存、CPU 与内存，系统页缓存可随时回收、不占放行额度。",
        ],
      },
    ],
    deeps: ["algo"],
    links: [["算力池页", "#/pool"], ["新建算力池", "#/pool/new"]],
  },
  {
    id: "people",
    title: "人员与公网权限",
    short: "人员与权限",
    admin: true,
    pages: ["people"],
    intro: "管理组内人员名册、账号绑定、用量口径与公网操作许可。",
    blocks: [
      {
        h: "账号绑定、接入指引与用量口径",
        items: [
          "账号绑定人员名后自动关联服务器、项目、共享盘目录与份额；普通成员只看自己的项目与有权主机。",
          "人员详情「账号与权限」支持二选一设置「配本机 SSH」（默认「不要（已配好）」，选「要（需配固定私钥）」时设置码面板与接入指引提醒私下发固定私钥、用户登录后由 AI 自动配通），常驻精简「接入指引」自动带看板双入口直达激活链接与已分配池/目录围栏，不含设置码与私钥。",
          "30 天使用记录统计实验室机、自用机和公共固定机（不含个人机和 Colab）；公平份额按卡·时；Colab 仅本人可见。",
        ],
      },
      {
        h: "公网操作许可",
        items: [
          "内网管理员默认可做平台操作；公网须在内网单独开「公网平台操作许可」（降级收回）；算力池、部署和账号管理仅限内网。",
        ],
      },
    ],
    links: [["人员与账号", "#/people"], ["操作记录", "#/log"]],
  },
];

const HELP_TIPS = {
  home_hosts: {
    title: "主机状态与显存条怎么看",
    def: "状态只用 5 种词，细横条反映整机显存与保活占比，悬停即可定位卡在哪张卡。",
    pts: [
      "总览默认高密度紧凑行，右上角（或顶栏「自定义」抽屉）可一键切回「卡片」或点「全部主机 →」进入主机页；点击行首 ☆ 星标可置顶常用主机，手机端折叠时置顶主机始终优先露出；算力池空闲卡与积压并入顶部一行水位条。",
      "「准备中」表示刚拉起或正在配环境；「暂停接新」表示手工暂停、临期保护或磁盘/外部占卡闸门触发，悬停状态签看具体原因。",
      "显存条深色 = 实际任务占用，斜纹 = 保活或外部进程；点击任意主机即可展开右侧详情抽屉查「这台能做什么」与本地盘。",
    ],
    sec: "overview",
  },
  home_tl: {
    title: "总览时间线与推演排队",
    def: "现在线左侧是历史真实占用，右侧是 worker 按真实准入规则推演的未来排队（最长 7 天）。",
    pts: [
      "实心条 = 已跑，渐变半透 = 在跑（右端为预计结束），浅色虚框 = 推演排队；纯 CPU 任务在 GPU 行下方单独画一行。",
      "占用时间线与下方任务列表（在跑/等待）在桌面与手机端均默认开启，支持卡头按钮或「自定义」抽屉分别独立开关并按端形态独立记忆（两项均关时自动隐藏任务卡）；时间线支持左右拖动平移、滚轮缩放，排到租期之后标红提醒，点任务行展开命令与日志。",
    ],
    sec: "overview",
    deep: "algo",
  },
  sched: {
    title: "公平份额怎么决定谁先跑",
    def: "空卡时先按人比「竞争期卡·时 ÷ 人员权重」（单人独用不攒人层债），同人项目间按全量卡·时 ÷ 项目权重，绝不打断在跑任务。",
    pts: [
      "人层只计全池 ≥2 人在跑或排队时的竞争期切片，竞争期低于 2 卡·时用中性文字展示防小样本放大；项目行条仅展示本人多项目内部分配，单项目自动收起。",
      "点「优先」可在本人项目内临时插队，「暂停」只拦新任务、在跑的自然跑完；调权重要生效无需重启 worker。",
    ],
    sec: "overview",
    deep: "algo",
  },
  disk_overview: {
    title: "共享盘归属与暴涨怎么判定",
    def: "总量与剩余每分钟读 df；按一级目录名（不区分大小写）归属各人，低 IO 优先级轮流扫描。",
    pts: [
      "「⇈暴涨 / ↑在涨」按近 24 小时增速估算几天内占满剩余空间，悬停增长数字可见估算公式。",
      "数据集解压与临时缓存请写 $LABMON_CACHE / /tmp（容器本地盘），共享盘只放代码、日志与最终权重。",
    ],
    sec: "scm",
    userSec: "overview",
  },
  host_caps: {
    title: "这台能做什么（机型差异）",
    def: "按连接方式、是否挂实验室共享盘与平台类型自动推导能力，不支持项直接给出原因。",
    pts: [
      "无共享盘的个人电脑 / 外部机不能加入共有算力池；主动连看板（Agent）主机免开 SSH 但同样不入池。",
      "只有绑定 SCM 平台信息的实验室机才支持网页一键续租、借用与自动运维。",
    ],
    sec: "quickstart",
  },
  host_local_disk: {
    title: "容器本地盘：续租会清空什么",
    def: "容器本地盘速度快但非持久：平台续租、关机或换节点都会重建容器并清空本地盘。",
    pts: [
      "临时解压与缓存请放 $LABMON_CACHE / $LABMON_SCRATCH 或 /tmp；重要 checkpoint 与日志务必写共享盘。",
      "斜纹表示 labmon 之外写入的数据，量大会在续租/关机前触发「本地盘可以清空」二次勾选确认。",
    ],
    sec: "overview",
  },
  pool_mode: {
    title: "算力池「独占 / 开放」怎么选",
    def: "独占池要求所有清单统一交到池入口由各台逐行认领；开放池额外允许直投池内单台。",
    pts: [
      "往池交清单后，行顺序只是领取先后：用 par=N 控并发数，有先后依赖的行必须写 after=任务名；par>1 遇不可自愈 after= 死依赖（含多波次传递下游）会自动跳过占格不堵后续无依赖行并保留告警，若无健康任务可跑致 0/par 停摆（或窗口死锁），看板会自动发 dep 停摆告警并在 labmon status 给出处置指引。",
      "每张池卡下方直接展示池级去重「排队中」列表（含共享清单待认领与直投等待，普通成员看他人任务匿名显示为「他人排队」）。",
      "某台失联超 10 分钟或退出结果不明的行会自动冻结为「待核验」，确认后再用 labmon queue retry 放行。",
    ],
    sec: "pool",
    userSec: "overview",
    deep: "algo",
  },
  pool_weight: {
    title: "算力池成员权重怎么调",
    def: "权重决定多人在池里竞争空卡的目标比例（默认每人 ×1 均分，仅竞争期记人层账），保存后实时同步到池内各台。",
    pts: [
      "设为 ×2 表示多人并发竞争时目标卡·时为 ×1 成员的两倍；全池仅 1 人独用时免记人层债，绝不让卡闲着。",
      "普通成员只看全池汇总与自己项目，他人任务统一显示为「他人占用」。",
    ],
    sec: "pool",
    userSec: "overview",
  },
  scm_renew: {
    title: "平台续租步骤与验证码规则",
    def: "先点「预备续租」停放新任务，等当前在跑格自然结束后再点「续租」手动输验证码。",
    pts: [
      "续租会重启容器并清空本地盘，若本地盘写得较多需先迁走或勾确认。",
      "平台验证码一律由人手动输入、出错绝不自动重试；同一平台账号只保留一个登录，会顶掉网页旧会话。",
    ],
    sec: "scm",
    userSec: "overview",
  },
  proj_queues: {
    title: "可用算力范围与已登记清单",
    def: "上半区勾本项目允许用哪些主机或算力池（硬约束），下半区只读查看已登记的清单与车道。",
    pts: [
      "改完可用算力范围立即同步到 labmon host list 与提交校验；借用机按 borrow_for 自动关联，归还后自动消失。",
      "增删任务行、重跑或级联清理失败行（labmon queue rm --cascade-after [--dry-run]，自动清 .failed/.verify/.rc 保留 .done）或调并发请在实验会话用 labmon queue 命令；并发度只认清单头 # labmon: par=N（不读 .env 的 PAR），推荐用 queue new --par、worker add --par 或 queue par 写入。",
    ],
    sec: "overview",
  },
  proj_config: {
    title: "网页改项目配置会写去哪",
    def: "点保存会直接写回看板登记目录的 monitor.toml 并立刻同步给实验会话，无需手动 SSH 改文件。",
    pts: [
      "项目 ID、输出目录及复杂正则归组规则在网页只读，如需修改请直接在项目 monitor.toml 中调整。",
    ],
    sec: "quickstart",
  },
  proj_owner: {
    title: "项目归属影响哪些统计与权限",
    def: "项目归属绑定到人员名册中的姓名，同时决定普通成员可见性、公平份额合并与共享盘关联。",
    pts: [
      "同一归属人名下的所有项目合并计算公平份额；切归属后成员侧栏和调度卡立即生效。",
    ],
    sec: "people",
    userSec: "overview",
  },
  ext_transport: {
    title: "主动连（Agent）vs SSH 怎么选",
    def: "个人电脑或无公网 IP 的内网机选「主动连（Agent）」；有公网 SSH 地址的外部机可选 SSH。",
    pts: [
      "主动连免开入站 SSH 端口，在 macOS / Linux / 原生 Windows 目标机跑一条 agent install 命令即可注册免提权后台常驻（Windows 自动无弹窗且跨 labmon update 复用）；SSH 模式只需把看板生成的公钥加进目标机 authorized_keys，绝不传私钥。",
    ],
    sec: "standalone",
  },
  ext_quota: {
    title: "防卡顿上限填多少合适",
    def: "限制 labmon 最多能占用的 CPU 核数、内存与显存，保存即生效，不必重启 worker。",
    pts: [
      "自用桌面电脑建议至少留出 2–4 核 CPU 和 4–8 GiB 内存；检测到桌面/游戏占卡时默认自动暂停该卡放行，退出后恢复。",
    ],
    sec: "standalone",
  },
  ext_outside: {
    title: "何时需要勾选「原地直跑」",
    def: "代码已经在个人电脑现有目录、不想复制到 labmon 工作目录时勾选它。",
    pts: [
      "勾上后 labmon queue new 会直接用你的代码目录跑实验，并把状态与日志外置到工作目录 runs/，不污染 Git 仓库；系统敏感目录仍会拦截。",
    ],
    sec: "standalone",
  },
  ext_lease: {
    title: "外租机到期保护怎么用",
    def: "填好外租平台的到期时间后，临期自动发提醒，并提前停放跑不完的新任务防止白烧钱。",
    pts: [
      "看板绝不登录你的外租平台账号，也不代续费；到期前请在对应云平台手动续费或提前迁走产物。",
    ],
    sec: "standalone",
  },
  ai_onboard: {
    title: "为什么让 AI 引导接入而不是网页填表",
    def: "labmon 只管算力调度与监控，代码目录、Python 环境与 monitor.toml 由 AI 按 skill 在本机终端自动校验并登记。",
    pts: [
      "复制上方提示词粘贴给 AI 助手，按提示本人在终端跑一次 labmon login 即可，省去手工拼路径和查报错。",
      "安全红线：登录口令、设置码、访问令牌与 SSH 私钥内容只留自己手里，绝不贴给 AI（配 SSH 时仅可告知本机私钥文件路径，勿让 AI 读取私钥内容）。",
    ],
    sec: "quickstart",
    deep: "quick",
  },
  colab_cu: {
    title: "我的 Colab 额度怎么同步与防空烧",
    def: "个人 CU 余额与在线实例仅本人可见，看板不存你的 Google 凭据、也不替你自动抢卡。",
    pts: [
      "余额变化后在终端跑 labmon colab sync 同步；若实例长时间空转无任务，看板会主动提醒止损（按 CU 速率收紧至 5/8/10 分钟；合法 CPU 打包/核验收尾可在日志行首打印 PHASE postprocess 享 20 分钟上限豁免，超时立即恢复告警）。",
      "可填写一次月度订阅（每月发放日与月赠额，支持 Pro/Pro+ 快捷填入），看板按实时余额与 90 天有效期 FIFO 逆序精确推算各期到期日；未配订阅或额外买包时回退原批次账/手填到期日。",
    ],
    sec: "standalone",
    deep: "colab",
  },
  colab_drive: {
    title: "Google Drive 空间怎么更新与清理",
    def: "展示本机同步上来的 Drive 总量、回收站与 30 天走势，所有明细只在本地汇总、不上传私有文件名。",
    pts: [
      "刚清完文件想刷新数据，在终端运行 labmon colab sync --scan-drive。",
      "看板不存 Google 凭据；清空回收站可点卡片里的官方链接，或在本机运行 labmon colab drive-cleanup 自动清空并同步。",
    ],
    sec: "standalone",
    deep: "colab",
  },
  colab_instances: {
    title: "在线 Colab 实例销毁须知",
    def: "这里列出当前连入看板的本人 Colab 临时实例，不计入课题组公平份额。",
    pts: [
      "点击销毁或断开超时后，容器本地盘会立即清空，重要模型和日志务必先同步到 Google Drive。",
      "已结束实例只留 1–24 小时短期记录，无法重启恢复，再要算力需重新申请新实例。",
    ],
    sec: "standalone",
    deep: "colab",
  },
  colab_usage: {
    title: "Colab 近期用量「卡·时」怎么算",
    def: "按每日卡·时与 GPU 规格（如 T4 / L4 / A100）汇总本人历史消耗，方便核对个人 CU 账单。",
    pts: [
      "卡·时 = 使用 GPU 张数 × 实际运行小时数；仅本人可见，不与课题组 30 天使用记录或公平份额相加。",
    ],
    sec: "standalone",
    deep: "colab",
  },
  scm_ops: {
    title: "平台服务器巡检与「与平台核对」",
    def: "定时只读探测负载与本地盘；点「与平台核对」只同步平台最新列表和开机参数，绝不打断在跑实验。",
    pts: [
      "涉及续租、关机、换人等平台写操作时，验证码一律手动输入、出错不重试；动他人正在跑实验的机器前必须先沟通勾「已说好」。",
    ],
    sec: "scm",
  },
  scm_borrow: {
    title: "借用组内服务器怎么用、怎么还",
    def: "和机主沟通确认后，可把对方空闲或轻用机器临时借入自己的项目队列，用完一键归还。",
    pts: [
      "归还时自动停掉本次借用的 worker 与保活进程，并只清理本次临时目录，绝不动对方原有文件。",
    ],
    sec: "scm",
  },
  scm_auto: {
    title: "自动运维的触发条件与安全边界",
    def: "集中配置保活守护、自动续租（温和续租 + 临期保卡）与平台异常停机自动拉起。",
    pts: [
      "保活见真实实验立刻让路；单台可点「本期不续」豁免本期自动续租；异常停机最多自动拉起 1 次，登录失效立刻告警、绝不自动填验证码。",
    ],
    sec: "scm",
  },
  acc_tokens: {
    title: "访问令牌什么时候需要手动创建",
    def: "日常本机终端和 AI 助手运行 labmon login 会自动签发并托管令牌，一般无需在这里手动建。",
    pts: [
      "只有独立自动化脚本（如部署、备份、问题报告分诊、Colab 无头接入）才需手动创建对应最小权限作用域的令牌；令牌原文只在创建瞬间显示一次，怀疑泄露点「吊销」立即作废。",
    ],
    sec: "faq",
  },
  acc_push: {
    title: "Bark / ntfy 推送密钥怎么拿",
    def: "Bark（iOS）填设备 key、ntfy（安卓/多端）填自定义随机主题名，保存后点「测试推送」立刻验证；配置好后可在卡片内直接勾选开关各类推送。",
    pts: [
      "Bark：打开 App 看首页 https://api.day.app/<这段就是Key>/...，只复制域名后那段字符（若误贴同服完整链接，保存时会自动提取设备 key），加密密钥日常可留空。",
      "ntfy：在 App 点 + 订阅一个不易被猜到的随机主题名（如 labmon-alice-9x4k），把同名填进下方，公开服（ntfy.sh）访问令牌留空即可。",
    ],
    sec: "faq",
    deep: "push",
  },
  acc_sess_push: {
    title: "实验会话主动推送 vs 系统告警",
    def: "这里只管 AI 实验会话主动发来的阶段提醒，与掉线、租期等系统运维告警完全分开、互不影响。",
    pts: [
      "可按「下班后 / 周末 / 全天 / 自定义」设允许时段，并勾选跟随中国法定节假日与调休；非允许时段自动拦截免打扰，每项目 10 分钟冷却 1 条。",
    ],
    sec: "faq",
    deep: "push",
  },
  acc_sessions: {
    title: "浏览器登录态有效期与远程下线",
    def: "浏览器登录后默认 30 天内免重复输口令，改口令会自动让其他浏览器下线。",
    pts: [
      "在实验室公用电脑用完忘退、或看到陌生设备时，直接点对应行右侧「吊销」即可立即强制下线。",
    ],
    sec: "faq",
  },
  acc_cli: {
    title: "命令行怎么一次性配好",
    def: "先按下方命令装好客户端，再在终端运行 labmon login，按提示登录即自动写入看板地址与令牌。",
    pts: [
      "内网自签 HTTPS 时请先在当前已登录浏览器下载 ca.crt，再直接运行下方已附带 --ca-file / -CaFile 的命令（配置双入口与完整公网地址时，AI 提示词与安装命令均已自动带齐内网与公网双入口）。",
      "如账号下有实验室 SSH 主机，AI 提示词默认附带首选入口的安全配置步骤（绝不粘贴或读取私钥内容），也可切换主机或在手动安装区展开「手动配置 SSH 命令」。",
      "不用手工编辑配置文件；看板升级后提示版本过旧时跑 labmon update（若看板配了完整公网地址，labmon update 与 labmon wait 连上主看板时会自动补齐或升级本地 client.toml 的公网入口，校外免手动改配），后续新装 AI 客户端（Claude Code / Codex / Gemini / Cursor）跑 labmon skill sync。",
    ],
    sec: "quickstart",
    deep: "quick",
  },
  log_keep: {
    title: "事件保留期、推送记录与问题报告",
    def: "重要审计事件留 1 年、高频队列与推送审计记录留 30 天，实验会话报障也会汇总在这里方便追踪。",
    pts: [
      "留 1 年：问题报告、掉线恢复、平台操作、登录、权限、租期、保活与共享盘告警；留 30 天：队列、worker 事件与推送审计记录（「推送」分类含系统推送、测试推送与会话推送的发送/静音跳过/未配通道或限流拦截/失败，绝不存密钥）。",
      "隐私边界：普通用户仅看推给本人的推送记录；管理员可在「记录 → 推送」查看全部成员收到的推送并按成员、类别、状态筛选。",
      "跑实验遇到异常时，在终端运行 labmon report 可直接提交结构化问题报告到此页；管理员可在行内或经 labmon report triage --token-file 标定处置回执。",
    ],
    sec: "overview",
  },
  usage_scopes: {
    title: "三套按人用量为什么不能直接相加",
    def: "三个地方的统计机器范围和单位不同，各自用于不同目的：",
    pts: [
      "近 30 天使用记录：统计实验室平台机、自用机与公共固定机，不含个人电脑与 Colab。",
      "公平份额：按调度任务卡·时计（决定排队先后）；Colab 用量：仅本人可见的个人付费算力。",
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
  const key = r?.kind === "hosts" ? `hosts:${r.tab || "all"}` : (r?.kind || "home");
  if (key === "disk" && !helpIsAdmin()) return "overview";
  const hit = vis.find(s => (s.pages || []).includes(key));
  return hit ? hit.id : (vis[0]?.id || "quickstart");
}

function helpSecHasDeep(secId, deepKey) {
  if (!deepKey || !HELP_DEEP_SPECS[deepKey]) return false;
  if (deepKey === "full") return true;
  const s = HELP_SECTIONS.find(x => x.id === secId);
  return !!(s && (s.deeps || []).includes(deepKey));
}

// 注册到 common.js 唯一微提示引擎（#456、#769）
helpTipConfig({
  tips: HELP_TIPS,
  closeIcon: () => icon("x"),
  moreHtml: (key, t) => {
    const sec = helpSecFor(key);
    if (!sec) return "";
    const hasDeep = helpSecHasDeep(sec, t.deep);
    const deep = hasDeep ? ` data-help-deep="${esc(t.deep)}"` : "";
    const lbl = hasDeep ? "查看图文步骤 →" : "查看详细说明 →";
    return `<div class="htip-ft"><a class="htip-more" href="${esc(DH.help(sec))}" data-help-go="${esc(sec)}"${deep}>${lbl}</a></div>`;
  },
});

/* ---------- 抽屉内原地按需展开图文教程与架构/算法（#769） ---------- */
let HELP_INTRO_PROM = null;        // fetch + 解析 Promise 缓存（单会话只拉取一次）
let HELP_INTRO_DOC = null;         // 解析后的 {css, wrap, sections}
let HELP_AUTO_DEEP = "";           // 从微提示跳转进帮助抽屉时自动展开的图文块 id
const HELP_SHADOWS = new Set();    // 已挂载的 ShadowRoot 内嵌容器（用于同步深浅色）

function helpCurrentTheme() {
  const dt = document.documentElement?.dataset?.theme;
  if (dt === "dark" || dt === "light") return dt;
  try { return window.matchMedia?.("(prefers-color-scheme: dark)")?.matches ? "dark" : "light"; } catch (e) { return "light"; }
}

function helpPruneShadows() {
  for (const el of HELP_SHADOWS) {
    if (!el.isConnected) HELP_SHADOWS.delete(el);
  }
}

function helpSyncDeepThemes() {
  helpPruneShadows();
  const th = helpCurrentTheme();
  for (const el of HELP_SHADOWS) el.setAttribute("data-theme", th);
}

try {
  const mq = window.matchMedia?.("(prefers-color-scheme: dark)");
  mq?.addEventListener?.("change", helpSyncDeepThemes);
  if (typeof MutationObserver === "function" && document.documentElement) {
    new MutationObserver(helpSyncDeepThemes).observe(document.documentElement, {attributes: true, attributeFilter: ["data-theme"]});
  }
} catch (e) {}

function helpParseIntro(html) {
  let css = "", wrap = null;
  if (typeof DOMParser === "function") {
    const doc = new DOMParser().parseFromString(html, "text/html");
    css = [...doc.querySelectorAll("style")].map(s => s.textContent || "").join("\n");
    wrap = doc.querySelector(".wrap") || doc.body;
  } else {
    const sm = html.match(/<style[^>]*>([\s\S]*?)<\/style>/i);
    css = sm ? sm[1] : "";
    wrap = {innerHTML: html};
  }
  return {css, wrap, html};
}

function helpIntroFetch({retry = false} = {}) {
  if (retry) { HELP_INTRO_PROM = null; HELP_INTRO_DOC = null; }
  if (HELP_INTRO_DOC) return Promise.resolve(HELP_INTRO_DOC);
  if (HELP_INTRO_PROM) return HELP_INTRO_PROM;
  HELP_INTRO_PROM = api(HELP_INTRO_URL, {credentials: "same-origin"}, {retry: true})
    .then(r => {
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      return r.text();
    })
    .then(html => {
      HELP_INTRO_DOC = helpParseIntro(html);
      return HELP_INTRO_DOC;
    })
    .catch(err => {
      HELP_INTRO_PROM = null;
      throw err;
    });
  return HELP_INTRO_PROM;
}

function helpBuildAlgoToc(algoSec) {
  const items = [...algoSec.querySelectorAll(".algo[id]")].map(d => {
    const h = d.querySelector("h3");
    const txt = (h?.childNodes?.[0]?.textContent || h?.textContent || d.id).replace(/[：:].*$/, "").trim();
    return `<a href="#${esc(d.id)}">${esc(txt)}</a>`;
  });
  if (!items.length) return null;
  const nav = document.createElement("nav");
  nav.className = "algo-toc";
  nav.setAttribute("aria-label", "算法小节目录");
  nav.innerHTML = items.join("");
  return nav;
}

function helpMountIntro(bodyEl, specKey, parsed) {
  const spec = HELP_DEEP_SPECS[specKey];
  if (!spec || !bodyEl) return;
  bodyEl.dataset.loaded = "1";
  // 真实浏览器使用 open Shadow DOM 彻底隔离样式与 SVG id；DOM 桩环境优雅降级
  helpPruneShadows();
  if (typeof bodyEl.attachShadow === "function" && typeof document.createElement === "function" && parsed.wrap?.cloneNode) {
    const sr = bodyEl.shadowRoot || bodyEl.attachShadow({mode: "open"});
    const oldRoot = sr.querySelector?.(".intro-embed");
    if (oldRoot) HELP_SHADOWS.delete(oldRoot);
    sr.innerHTML = "";
    const styleEl = document.createElement("style");
    styleEl.textContent = parsed.css || "";
    const root = document.createElement("div");
    root.className = "intro-embed";
    root.setAttribute("data-theme", helpCurrentTheme());
    if (spec.full) {
      root.appendChild(parsed.wrap.cloneNode(true));
    } else {
      for (const id of spec.ids || []) {
        const node = parsed.wrap.querySelector?.(`#${id}`);
        if (node) {
          const clone = node.cloneNode(true);
          if (spec.algoToc && id === "algos") {
            const toc = helpBuildAlgoToc(clone);
            const p = clone.querySelector("p.prose");
            if (toc) (p ? p.after(toc) : clone.prepend(toc));
          }
          root.appendChild(clone);
        }
      }
    }
    // 外部链接新标签打开；内部 # 锚点在 ShadowRoot 内平滑滚动，绝不改主页面 hash
    for (const a of root.querySelectorAll("a[href]")) {
      const href = a.getAttribute("href") || "";
      if (/^https?:\/\//i.test(href)) { a.setAttribute("target", "_blank"); a.setAttribute("rel", "noopener"); }
    }
    root.addEventListener("click", e => {
      const a = e.target?.closest?.("a[href]");
      if (!a) return;
      const href = a.getAttribute("href") || "";
      if (!href.startsWith("#")) return;
      e.preventDefault();
      e.stopPropagation();
      const targetId = href.slice(1);
      if (!targetId) return;
      const tgt = sr.getElementById(targetId);
      if (tgt && typeof tgt.scrollIntoView === "function") tgt.scrollIntoView({behavior: "smooth", block: "start"});
    });
    sr.appendChild(styleEl);
    sr.appendChild(root);
    HELP_SHADOWS.add(root);
    bodyEl.innerHTML = "";
  } else {
    // 非 Shadow DOM 降级（测试桩等）
    bodyEl.innerHTML = `<div class="intro-embed" data-theme="${esc(helpCurrentTheme())}">${parsed.html || ""}</div>`;
  }
}

function helpDeepLoad(det, {retry = false} = {}) {
  if (!det) return;
  const specKey = det.dataset?.helpDeep;
  const bodyEl = det.querySelector?.(".help-deep-body");
  if (!specKey || !HELP_DEEP_SPECS[specKey] || !bodyEl) return;
  if (!retry && bodyEl.dataset?.loaded === "1") return;
  if (!LIVE) {
    bodyEl.dataset.loaded = "1";
    bodyEl.innerHTML = `<div class="help-deep-msg sm mut">离线快照模式无法按需拉取图文指南；请经实时看板打开，或在仓库中直接查看 <code>docs/intro.html</code>。</div>`;
    return;
  }
  bodyEl.innerHTML = `<div class="help-deep-msg sm mut">正在加载图文说明…</div>`;
  return helpIntroFetch({retry}).then(parsed => {
    if (!det.isConnected) return;
    helpMountIntro(bodyEl, specKey, parsed);
  }).catch(err => {
    if (!det.isConnected) return;
    bodyEl.innerHTML = `<div class="help-deep-msg sm">加载图文说明失败（${esc(err?.message || "网络异常")}）。<button type="button" class="btn mini-btn" data-help-deep-retry="${esc(specKey)}">重试</button></div>`;
  });
}

function helpDeepOnToggle(det) {
  if (det?.open) helpDeepLoad(det);
}

function helpDrawerSync(pane) {
  if (!HELP_AUTO_DEEP || !pane) return;
  const key = HELP_AUTO_DEEP;
  HELP_AUTO_DEEP = "";
  const det = pane.querySelector?.(`details.help-deep[data-help-deep="${key}"]`);
  if (!det) return;
  det.open = true;
  helpDeepLoad(det);
  try { det.scrollIntoView?.({behavior: "smooth", block: "nearest"}); } catch (e) {}
}

function helpDeepBlock(specKey, {foot = false} = {}) {
  const spec = HELP_DEEP_SPECS[specKey];
  if (!spec) return "";
  return `<details class="help-deep${foot ? " help-deep-foot" : ""}" data-help-deep="${esc(specKey)}">`
    + `<summary class="help-deep-sum">${icon("chev")}<span>${esc(spec.label)}</span></summary>`
    + `<div class="help-deep-body" data-own></div>`
    + `</details>`;
}

function helpDrawer(secId) {
  helpPruneShadows();
  const vis = helpVisibleSections();
  const target = HELP_SEC_ALIAS[secId] || secId;
  const cur = vis.find(s => s.id === target) || vis.find(s => s.id === helpDefaultSection(BG || route())) || vis[0];
  const adm = helpIsAdmin();
  const tabs = vis.map(s => {
    const on = s.id === cur.id;
    return `<a class="help-tab${on ? " on" : ""}" href="${esc(DH.help(s.id))}"${on ? ' aria-current="page"' : ""}>${esc(s.short || s.title)}</a>`;
  }).join("");
  const blocks = (cur.blocks || []).map(b => `<section class="help-blk"><h3>${esc(b.h)}</h3><ul>${b.items.map(x => `<li>${esc(x)}</li>`).join("")}</ul></section>`).join("");
  const deeps = (cur.deeps || []).length
    ? `<div class="help-deeps">${cur.deeps.map(k => helpDeepBlock(k)).join("")}</div>` : "";
  const secLinks = (cur.links || []).map(([lbl, href]) => `<a class="btn mini-btn" href="${esc(href)}">${esc(lbl)}</a>`);
  const links = secLinks.length ? `<div class="help-links">${secLinks.join("")}</div>` : "";
  const idx = vis.findIndex(s => s.id === cur.id);
  const prev = idx > 0 ? vis[idx - 1] : null, next = idx >= 0 && idx < vis.length - 1 ? vis[idx + 1] : null;
  const pager = (prev || next)
    ? `<div class="help-pager">${prev ? `<a class="btn mini-btn" href="${esc(DH.help(prev.id))}">← ${esc(prev.short || prev.title)}</a>` : "<span></span>"}${next ? `<a class="btn mini-btn" href="${esc(DH.help(next.id))}">${esc(next.short || next.title)} →</a>` : ""}</div>`
    : "";
  const foot = `<div class="help-foot">${helpDeepBlock("full", {foot: true})}</div>`;
  return dHead(`<span class="fav">${icon("help")}</span>`, "使用说明", adm ? "常用指南、算力池与平台运维" : "快速上手、排队状态与常见问题")
    + `<div class="db help-db" id="help-drawer" data-help-sec="${esc(cur.id)}">`
    + `<nav class="help-tabs" aria-label="使用说明目录">${tabs}</nav>`
    + `<div class="card help-card"><div class="help-chd"><h2>${esc(cur.title)}</h2><p class="sm mut">${esc(cur.intro)}</p></div>${blocks}${deeps}${links}</div>`
    + pager
    + foot
    + `</div>`;
}
