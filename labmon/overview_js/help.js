/* ---------- 两层内嵌使用说明（#456、#757）：就地 ? 微提示 helpTip(key) + 角色感知抽屉 #/help[/<section>] ---------- */
// 单一真相源（docs/concepts.md 第 200 条），由 CI 校验零死 key / 零孤儿 key、路由有效及权限隔离。
const helpIsAdmin = () => !LIVE || !!ME?.admin;

// 新用户上手说法（#655）：首页「开始使用」、接入指引与帮助「快速开始」共用此对象。
const ONBOARD = {
  account: "看板网址、登录名和一次性设置码（24 小时有效，用一次作废）",
  hosts: "给你开通能用的服务器，或把你加入共有算力池",
  ssh: "上传代码用的 SSH 登录（仅用实验室服务器时需要；自有电脑或外部机可直接点「接入主机」）",
  ai: [
    "在「我的 → 账号与安装」复制给 AI 的上手指令，由它装好 labmon 和 skill",
    "AI 提示时，本人在终端运行 labmon login 登录",
    "把可用主机或 SSH 地址告诉 AI，它会按 skill 接入项目",
  ],
  never: "口令、设置码、令牌和 SSH 私钥只留自己手里，不发给 AI。",
  manual: "不用 AI 时：在「我的 → 账号与安装」复制一键安装命令，再运行 labmon login。",
};

// 页面上列出 ONBOARD 条目（首页「开始使用」用）；labmon login 按命令样式显示
const onboardList = (items, tag = "ul") => `<${tag} class="onboard-list">${items.map(x => `<li>${esc(x).replace("labmon login", "<code>labmon login</code>")}</li>`).join("")}</${tag}>`;

const HELP_INTRO_URL = "intro.html";
const HELP_SEC_ALIAS = {colab: "standalone", account: "faq"};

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
          "加自己的电脑或外部机点侧栏「接入主机」；点主机卡片可在「这台能做什么」看它支持的功能。",
        ],
      },
    ],
    links: [["调度总览", "#/"], ["我的账号", "#/me"]],
  },
  {
    id: "overview",
    title: "看懂排队与状态",
    short: "排队与状态",
    admin: false,
    pages: ["home", "log", "host"],
    intro: "大家怎么轮流用卡、任务为什么在等，以及主机状态怎么看。",
    blocks: [
      {
        h: "怎么轮流用卡",
        items: [
          "按近期用卡多少除以权重轮流放行，用得少先跑，不打断在跑任务；等太久的会排到最前。",
          "算力池清单由池内各台逐行认领；在共享的个人电脑上，机主项目有空卡时先跑。",
        ],
      },
      {
        h: "为什么在等",
        items: [
          "多为显存、内存或 CPU 暂不够，或在等前置任务；进项目页看原因和预计开始时间。",
          "调度卡可把自己的项目标为优先或暂停；暂停只挡新任务，在跑的自然跑完。",
        ],
      },
      {
        h: "主机状态与告警",
        items: [
          "主机统一 5 种状态：在跑、空闲、准备中、暂停接新、掉线；悬停标签看原因。",
          "红/黄告警先看第一句提示，历史去「记录」页搜；组内使用记录、公平份额与 Colab 用量范围不同，不直接相加。",
        ],
      },
    ],
    links: [["调度总览", "#/"], ["事件记录", "#/log"]],
  },
  {
    id: "standalone",
    title: "接自己的电脑和服务器",
    short: "接入主机",
    admin: false,
    pages: ["fleet:colab"],
    intro: "接入个人电脑或外部服务器一起排队，以及 Google Colab 用法。",
    blocks: [
      {
        h: "接入个人电脑或外部服务器",
        items: [
          "点侧栏「接入主机」，选「个人电脑」或「外部服务器（临时租借 / 固定服务器）」，复制提示词给 AI 即可，也可展开手动表单。",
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
    links: [["接入主机", "#/ext/new"], ["我的 Colab", "#/fleet/colab"]],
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
    links: [["我的账号", "#/me"], ["调度总览", "#/"]],
  },
  {
    id: "scm",
    title: "平台服务器与自动运维",
    short: "平台与运维",
    admin: true,
    pages: ["fleet:slots", "fleet:disk"],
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
    links: [["平台服务器", "#/fleet"], ["自动运维", "#/fleet/auto"], ["批量续租", "#/fleet/renew"], ["共享盘", "#/fleet/disk"]],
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
          "独占模式须经池交清单、池内各台逐行认领；开放模式也可直投单台。主动连看板的主机不能入池。",
          "可配目录前缀隔离成员目录；同盘借用机可一起认领。失联超 10 分钟或结果不明的行冻结等确认。",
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
    links: [["算力池页", "#/pool"], ["新建算力池", "#/pool/new"]],
  },
  {
    id: "people",
    title: "人员与公网权限",
    short: "人员与权限",
    admin: true,
    pages: ["fleet:people"],
    intro: "管理组内人员名册、账号绑定、用量口径与公网操作许可。",
    blocks: [
      {
        h: "账号绑定与用量口径",
        items: [
          "账号绑定人员名后自动关联服务器、项目、共享盘目录与份额；普通成员只看自己的项目与有权主机。",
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
    links: [["人员与账号", "#/fleet/people"], ["操作记录", "#/log"]],
  },
];

const HELP_TIPS = {
  sched: {
    title: "调度与公平份额",
    def: "按近期用卡多少除以权重轮流放行，用得少先排，不打断在跑任务。",
    pts: ["同人项目合并计用量；等太久的任务排到最前。"],
    sec: "overview",
  },
  pool_mode: {
    title: "算力池模式与共享队列",
    def: "独占模式须经池交清单，开放模式也可直投单台。",
    pts: ["经池交的清单由各台逐行认领，par=N 控并行数，顺序写 after=。"],
    sec: "pool",
    userSec: "overview",
  },
  pool_weight: {
    title: "算力池成员权重",
    def: "决定多人在池里抢卡的目标比例，默认每人 ×1 均分。",
    pts: ["按「近期用量 ÷ 权重」排序，空卡立刻放行。"],
    sec: "pool",
    userSec: "overview",
  },
  ext_transport: {
    title: "独立主机接入方式",
    def: "按网络选主动连看板或 SSH 连过去，不依赖实验室共享盘。",
    pts: ["主动连免开 SSH；SSH 用专属公钥授权，不传私钥。"],
    sec: "standalone",
  },
  ext_quota: {
    title: "资源上限（防卡顿）",
    def: "限制本机最多可用的 CPU、内存和显存，保存即生效。",
    pts: ["检测到桌面或游戏占卡时默认暂停放行该卡。"],
    sec: "standalone",
  },
  ext_outside: {
    title: "原地直跑",
    def: "直接用已有代码目录跑实验，日志放 runs/ 不乱仓库。",
    pts: ["系统敏感目录仍会被拦截。"],
    sec: "standalone",
  },
  ext_lease: {
    title: "外租到期保护",
    def: "填好到期时间后临期自动提醒，并提前停放跑不完的新任务。",
    pts: ["看板绝不登录你的外租账号。"],
    sec: "standalone",
  },
  colab_cu: {
    title: "我的 Colab 额度",
    def: "个人余额与在线实例仅本人可见，不存凭据也不替你抢卡。",
    pts: ["跑 labmon colab sync 同步余额；空转太久会提醒止损。"],
    sec: "standalone",
  },
  colab_drive: {
    title: "Google Drive 空间",
    def: "展示本机同步的 Drive 额度、回收站、30 天走势与按项汇总。",
    pts: ["本地汇总不传私有路径；重扫跑 labmon colab sync --scan-drive。"],
    sec: "standalone",
  },
  scm_ops: {
    title: "平台服务器管理与核对",
    def: "定时只读探测状态与本地盘，平台写操作遵守人工节奏。",
    pts: ["「与平台核对」不打断实验；验证码手动输、出错不重试。"],
    sec: "scm",
  },
  scm_borrow: {
    title: "组内服务器借用",
    def: "说好后临时借用他人空闲或轻用机器，还卡时自动清理。",
    pts: ["归还只停本次 worker 和保活并清临时目录，不动对方文件。"],
    sec: "scm",
  },
  scm_auto: {
    title: "自动运维",
    def: "统一管保活守护、自动续租和异常停机自动拉起。",
    pts: ["见实验立刻让路；登录失效立即告警，绝不自动填验证码。"],
    sec: "scm",
  },
  acc_tokens: {
    title: "访问令牌",
    def: "供命令行访问看板，日常用 labmon login 自动管理。",
    pts: ["原文只显示一次，怀疑泄露随时吊销。"],
    sec: "faq",
  },
  acc_push: {
    title: "手机推送与时段规则",
    def: "用 Bark 或 ntfy 接收掉线、租期和实验完成提醒。",
    pts: ["可按类别静音、测试连通，并设实验会话推送时段。"],
    sec: "faq",
  },
  usage_scopes: {
    title: "三套按人用量口径",
    def: "三套统计范围不同，数字不直接相加：",
    pts: [
      "组内使用记录（30 天）：实验室机、自用机与公共固定机，不含个人机和 Colab。",
      "公平份额：按任务卡·时；Colab 用量仅本人可见。",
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

function helpIntroLink(hash = "", label = "查看完整架构与算法介绍（图文版）↗") {
  if (!LIVE) return "";
  return `<a class="btn mini-btn" href="${esc(HELP_INTRO_URL + hash)}" target="_blank" rel="noopener">${esc(label)}</a>`;
}

function helpDrawer(secId) {
  const vis = helpVisibleSections();
  const target = HELP_SEC_ALIAS[secId] || secId;
  const cur = vis.find(s => s.id === target) || vis.find(s => s.id === helpDefaultSection(BG || route())) || vis[0];
  const adm = helpIsAdmin();
  const tabs = vis.map(s => {
    const on = s.id === cur.id;
    return `<a class="help-tab${on ? " on" : ""}" href="${esc(DH.help(s.id))}"${on ? ' aria-current="page"' : ""}>${esc(s.short || s.title)}</a>`;
  }).join("");
  const blocks = (cur.blocks || []).map(b => `<section class="help-blk"><h3>${esc(b.h)}</h3><ul>${b.items.map(x => `<li>${esc(x)}</li>`).join("")}</ul></section>`).join("");
  const secLinks = (cur.links || []).map(([lbl, href]) => `<a class="btn mini-btn" href="${esc(href)}">${esc(lbl)}</a>`);
  if (cur.id === "overview" && LIVE) secLinks.push(helpIntroLink("#algo"));
  if (cur.id === "standalone" && LIVE) secLinks.push(helpIntroLink("#colab-guide", "Colab 图文教程 ↗"));
  if (cur.id === "faq" && LIVE) secLinks.push(helpIntroLink("#push-guide", "手机推送配置图解 ↗"));
  const links = secLinks.length ? `<div class="help-links">${secLinks.join("")}</div>` : "";
  const idx = vis.findIndex(s => s.id === cur.id);
  const prev = idx > 0 ? vis[idx - 1] : null, next = idx >= 0 && idx < vis.length - 1 ? vis[idx + 1] : null;
  const pager = (prev || next)
    ? `<div class="help-pager">${prev ? `<a class="btn mini-btn" href="${esc(DH.help(prev.id))}">← ${esc(prev.short || prev.title)}</a>` : "<span></span>"}${next ? `<a class="btn mini-btn" href="${esc(DH.help(next.id))}">${esc(next.short || next.title)} →</a>` : ""}</div>`
    : "";
  const foot = LIVE ? `<div class="help-links">${helpIntroLink("")}</div>` : "";
  return dHead(`<span class="fav">${icon("help")}</span>`, "使用说明", adm ? "常用指南、算力池与平台运维" : "快速上手、排队状态与常见问题")
    + `<div class="db help-db" id="help-drawer" data-help-sec="${esc(cur.id)}">`
    + `<nav class="help-tabs" aria-label="使用说明目录">${tabs}</nav>`
    + `<div class="card help-card"><div class="help-chd"><h2>${esc(cur.title)}</h2><p class="sm mut">${esc(cur.intro)}</p></div>${blocks}${links}</div>`
    + pager
    + foot
    + `</div>`;
}
