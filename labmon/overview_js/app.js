/* ---------- 渲染 ---------- */
// 本机不在内网：各页顶上一条说明（数据停在离开前，不探测、不报掉线，平台操作做不了）
const lanBar = () => LANOFF() ? `<div class="lanbar"><b>本机不在内网</b><span>${D.lan.since ? ts(D.lan.since) + " 起，" : ""}平台与各服务器都连不上，下面是离开前的数据。`
  + `这期间不探测、不报掉线，统计里算没有数据；续租、换人等平台操作要回到内网再做。回到内网后下一轮采集自动恢复。</span></div>` : "";
// 这台看板服务是备用（服务租约，#163）：各页顶上一条，说主是谁、何时能接管；数据停在当主时的最后一轮，写操作回 409
const standbyBar = () => D.server?.role === "standby" ? `<div class="lanbar"><b>备用</b><span>${esc(D.server.say || "")}</span></div>` : "";
// 首页平台登录态唯一判定与唯一 plogin 弹窗（#319、#750）：#sessbar 与主机卡标题行胶囊共用，确保全页任意时刻至多渲染一处 plogin 弹窗
function sessionMeta() {
  if (!canOps() || !D.fleet?.ops?.session) return null;
  const o = fops(), s = o.session || {}, ar = o.auto_renew || {}, rec = o.auto_recover || {}, st = s.state;
  const autoOn = !!(ar.enabled || rec.enabled);
  const autoLabel = ar.enabled && rec.enabled ? "自动续租与自动拉起" : rec.enabled ? "自动拉起" : "自动续租";
  const expiring = st === "expiring";
  const lost = st === "expired" || (st === "none" && autoOn);
  return {o, s, st, autoOn, autoLabel, expiring, lost, barOn: expiring || lost};
}
function ploginPop(label, {pri = false} = {}) {
  const o = fops(), open = popIs("plogin", ""), dis = o.op?.active ? "disabled" : "";
  const btn = `<button type="button" class="btn mini-btn${pri ? " pri" : ""}" id="home-plogin" data-fop="plogin" ${dis} ${tip("仅刷新平台登录态，不触发任何续租或关机操作")}>${label}</button>`;
  return popConfirm(btn, open, !open ? "" : FCAP?.pop === "plogin" ? capBox() : POP?.err ? `<div class="rn-err">${esc(POP.err)}</div>` : "", FCAP?.pop === "plogin" ? null : "", FCAP?.pop === "plogin");
}
// 首页顶部平台登录态紧凑提示条（#319）：仅对具平台操作许可的管理员展示；正常不占版面
function sessionBar() {
  const m = sessionMeta();
  if (!m || !m.barOn) return "";
  const {s, autoOn, autoLabel, expiring, lost} = m;
  const pop = ploginPop(lost ? "立即登录" : "续登", {pri: lost});
  const msg = expiring
    ? `<b>平台登录即将过期</b><span>将于 ${ts(s.until)} 到期（约剩 ${dur(Math.max(0, (s.until || 0) - D.generated))}），可提前补登免中断${autoLabel}</span>`
    : `<b>平台登录已失效</b><span>${s.lost_why ? esc(s.lost_why) : "当前未登录平台"}${autoOn ? `；${autoLabel}已暂停，请补登后恢复` : ""}</span>`;
  return `<div class="lanbar${lost ? " bad" : ""}" id="sessbar">${msg}<span class="sp"></span>${pop}</div>`;
}
// 总览顶栏与全部主机页标题行常驻平台登录态与有效期胶囊（#750）：仅对具平台操作许可且有 session 摘要的管理员展示；
// 顶部 #sessbar 未展开时直接复用唯一 plogin 弹窗支持提前续登，#sessbar 已展开时仅显示状态文字避免重复弹窗与重复 id
function homeSessionPill() {
  const m = sessionMeta();
  if (!m) return "";
  const {s, st, barOn} = m;
  const rem = s.until ? Math.max(0, s.until - D.generated) : null;
  const cls = st === "expiring" ? " warn" : (st === "expired" || st === "none") ? " bad" : "";
  const txt = st === "ok"
    ? `平台登录 · 剩 ${rem != null ? dur(rem) : "有效"}`
    : st === "expiring"
    ? `平台登录 · 剩 ${rem != null ? dur(rem) : "即将过期"}`
    : st === "expired"
    ? "平台登录 · 已失效"
    : "平台未登录";
  const tips = [];
  if (s.until && (st === "ok" || st === "expiring")) tips.push(`将于 ${ts(s.until)} 到期（约剩 ${dur(rem)}）`);
  else if (st === "expired") tips.push(s.lost_why ? `平台登录已失效：${s.lost_why}` : "平台登录已失效");
  else if (st === "none") tips.push("当前未登录平台");
  if (s.at && (st === "ok" || st === "expiring")) tips.push(`登录于 ${ts(s.at)}`);
  if (s.lost_at && st === "expired") tips.push(`失效于 ${ts(s.lost_at)}`);
  if (s.probe_t) tips.push(`最近探活 ${ts(s.probe_t)}${s.probe_err ? `（异常：${s.probe_err}）` : "（正常）"}`);
  if (barOn) tips.push("顶部提示条可直接补登");
  const act = !barOn ? ploginPop(st === "ok" ? "续登" : "登录") : "";
  return `<span class="psess${cls}" id="home-psess"><span class="psess-txt" ${tip(tips.join("\n"))}>${esc(txt)}</span>${act}</span>`;
}
const NONET = new Set(["sync", "renewone", "renewgo", "renew1", "offpick", "offgo", "wiz", "wizgo", "ka", "newcode", "go", "bgo", "bretgo", "bkeep", "plogin", "skiprenew", "skiprecover", "pools-refresh"]);
const noNet = (e, el) => flashTip(e, "本机不在内网：回到内网再操作", el);
// 项目页用 iframe 嵌入：每个项目一个，切走时只隐藏，回来不重新加载、状态不丢。FRAME 是正显示的那个项目
let FRAME = null;
const frameEl = id => [...document.querySelectorAll("#frames iframe")].find(f => f.dataset.p === id);
const frameWin = () => { try { return FRAME ? frameEl(FRAME)?.contentWindow || null : null; } catch (e) { return null; } };
const frameState = () => { try { return frameWin()?.embedState?.() || null; } catch (e) { return null; } };
// 项目页数据变了（它每 15 秒取一次）：顶栏上的更新时间、连不上的提示跟着它
let LAST = "", SIDE_LAST = "", TAB_LAST = "", TOP_LAST = "", PENDING = false;
function syncTopHeight() {
  const el = document.getElementById("top");
  if (el) document.documentElement.style.setProperty("--toph", el.offsetHeight + "px");     // 记录页的日期标题吸在顶栏下面
}
function setTop(html) {
  if (html === TOP_LAST) return false;
  if (document.activeElement?.id === "fcapin") FFOCUS = "fcapin";
  document.getElementById("top").innerHTML = TOP_LAST = html;
  syncTopHeight();
  return true;
}
function frameChanged() { if (FRAME) setTop(topbar(route())); }
// 窄屏项目页的 iframe 跟内容一样高，整页只剩窗口一个竖向滚动容器（#660）。iframe 自己滚时，在它里面起手的一次滑动只滚它；
// 外层又因 100vh 比手机的可视区高（工具栏展开时）、顶栏折行而能多滚一截：滑到头要再起一次手才动，iOS 上底下一截压在底栏下面滑不出来。
// 用 iframe 自己的 ResizeObserver 量它的 body（内容变高变矮都跟着）；宽屏 #main 自己滚，iframe 照旧由 CSS 定高、自己滚
let FIT = null;
function frameFit() {
  const f = FRAME ? frameEl(FRAME) : null;
  let doc = null;
  try { if (f && pageScroller() !== document.getElementById("main") && f.contentWindow?.ResizeObserver && f.contentWindow.location.href !== "about:blank") doc = f.contentDocument; } catch (e) {}
  if (FIT && (FIT.f !== f || FIT.doc !== doc)) { FIT.ro.disconnect(); FIT.f.style.height = ""; FIT = null; }
  if (FIT || !doc?.body) return;
  const b = doc.body, fit = () => { f.style.height = Math.ceil(b.getBoundingClientRect().height) + "px"; };
  FIT = {f, doc, ro: new f.contentWindow.ResizeObserver(fit)};
  FIT.ro.observe(b); fit();
}
function syncFrameActive(activeFrame) {
  const frames = document.getElementById("frames");
  if (!frames) return;
  for (const x of frames.children) {
    const vis = x === activeFrame;
    x.hidden = !vis;
    try { x.contentWindow?.setActive?.(vis); } catch (e) {}
  }
}
const selecting = () => editing("main", "drw");          // 正在操作：输入框里，或正文、抽屉里选着文字（common.js）
function render(how) {
  // how：true 是换了页（滚回顶上），"keep" 是只开关了抽屉，false 是定时刷新。
  // 定时刷新时：用户正选着文字就先不重画，选区一取消再补；内容没变就不动页面
  if (!how && selecting()) {
    PENDING = true;
    if (DKEY === "auto:") { gdSyncSave(); autoSyncSave(); }
    return;
  }
  PENDING = false;
  srvMoved();
  const r = route(), view = document.getElementById("view"), frames = document.getElementById("frames");
  if (r.oldAccount !== undefined && (!LIVE || ME)) {
    const L = r.oldAccount && r.oldAccount !== "+" ? directoryUsers() : null;
    if (L || !r.oldAccount || r.oldAccount === "+" || !ME?.scopes.includes("admin")) {
      const u = L?.users.find(u => u.name === r.oldAccount);
      const person = directoryPeople(L).has(u?.fleet_person) ? u.fleet_person : null;
      history.replaceState(history.state, "", person ? DH.person(person) + (r.oldUsage ? "" : "/account") : "#/people");
      return render(how);
    }
  }
  RKEY = rkey(r); BG = baseRoute(r);
  if (r.kind === "hosts") LAST_HOSTS_TAB = r.tab || "all";
  if (how === true && PROJ_POP) PROJ_POP = false;
  accLeave(r);
  standaloneLeave(r);
  const nm = navModel(r);
  const sideHtml = side(r, nm);
  const sideChanged = sideHtml !== SIDE_LAST;
  if (sideChanged) document.getElementById("side").innerHTML = SIDE_LAST = sideHtml;
  drawNav(r, nm);
  const topChanged = setTop(topbar(r));
  if (sideChanged || topChanged) tipCheck();            // 侧边栏、顶栏实际重画后：悬停着的元素没了就收起提示
  document.title = (r.kind === "home" ? "调度总览" : document.querySelector(".bar-top h1")?.textContent) + " · labmon";
  setIcon(nm.alN + nm.flN + nm.dkN + D.projects.reduce((k, p) => k + (p.alerts || 0), 0));
  if (r.kind === "p" && !visibleProject(r.id) && !(D.archived || []).some(p => p.id === r.id)) {
    syncFrameActive(null);
    view.hidden = false; frames.hidden = true; FRAME = null; frameFit();
    view.innerHTML = LAST = '<div class="card empty">看板上没有这个项目，或你的账号无权查看。</div>';
    if (how === true) pageScroller().scrollTop = 0;
    return drawer(r);
  }
  if (r.kind === "p") {
    let f = frameEl(r.id);
    if (!f) {
      f = document.createElement("iframe");
      f.src = `p/${encodeURIComponent(r.id)}/`; f.title = r.id; f.dataset.p = r.id;
      f.addEventListener("load", frameFit);               // 载入（含页面自己刷新）后换了 document：重新量高
      frames.append(f);
    }
    const back = f.hidden || frames.hidden;
    view.hidden = true; frames.hidden = false; FRAME = r.id; LAST = "";
    syncFrameActive(f); frameFit();
    if (how === true) pageScroller().scrollTop = 0;
    if (back) try { f.contentWindow?.drawTimeline?.(); } catch (e) {}       // 隐藏期间它的时间线没画
    drawer(r);
    return fitPops();                                   // 项目页的「管理」抽屉里也有弹窗（#143：以前这条路不量，靠右的伸出屏幕）
  }
  syncFrameActive(null);
  FRAME = null; frameFit(); view.hidden = false; frames.hidden = true; TLH = null;
  const html = standbyBar() + lanBar() + (r.kind === "home" || r.kind === "hosts" ? sessionBar() : "") + (r.kind === "hosts" ? hostsPage() : r.kind === "host" ? hostPage(r.id) : r.kind === "pool" ? poolPage() : r.kind === "disk" ? diskPage() : r.kind === "people" ? peoplePage() : r.kind === "log" ? logPage(r.f)
    : r.kind === "me" ? `<div class="account-content">${mePage(r.tab, r)}</div>` : home());
  if (how === true || !LAST) {                          // 换了页：整块换、滚回顶上
    view.innerHTML = LAST = html;
    pageScroller().scrollTop = 0;
  } else if (html !== LAST) {                           // 同一页内容变了：只改变了的节点（#601），滚动位置、焦点、展开的都不动
    morphHtml(view, html); LAST = html;
  }
  if (r.kind === "log") logSync(r.f);                  // 记录页的列表归它自己按天局部更新（#604）
  drawer(r);
  if (FFOCUS) { const el = document.getElementById(FFOCUS); el?.focus({preventScroll: true}); if (el?.type === "search") el.selectionStart = el.selectionEnd = el.value.length; FFOCUS = null; }
  if (FSCROLL) { const el = document.getElementById(FSCROLL); FSCROLL = null; el?.scrollIntoView({block: "nearest"}); }      // 不用平滑滚动：预览回来再重画会把它打断
  tipCheck();
  fitPops();
  drawTimeline();
}
// 窄屏的底栏、多项目浮层与「更多」面板：开关面板只重画这三处
function drawNav(r = route(), nm = navModel(r)) {
  const m = document.getElementById("more"), open = MORE && !m.hidden;
  const tabHtml = tabbar(r, nm);
  if (tabHtml !== TAB_LAST) document.getElementById("tabbar").innerHTML = TAB_LAST = tabHtml;
  const pp = document.getElementById("projpop");
  if (pp) { const ph = projPop(r); pp.hidden = !ph; pp.innerHTML = ph; }
  m.hidden = !MORE;
  document.body.classList.toggle("more-open", MORE);
  if (MORE) { document.getElementById("morep").innerHTML = morePanel(r, nm); if (!open) document.getElementById("morep").focus({preventScroll: true}); }
}
// 抽屉只有一个，开关时加减 class 做滑入滑出；内容按 key 重画，同一个抽屉重画时保留它的滚动位置
function renewLeave() { RPICK = null; if (FCAP?.pop === "renew") FCAP = null; }     // 离开续租抽屉：勾选与抽屉里取的验证码一起作废，在途的回执经 startOp 的实例比较丢掉
function canOpenDrawer(r) {
  if (!r.drw) return false;
  const k = r.drw.k;
  if (k === "proj" || k === "arch" || k === "newproj" || k === "homecust" || k === "colab" || k === "ext" || k === "host" || k === "help") return true;
  if (k === "pool") return LIVE && !!ME?.admin;
  if (k === "srv") return !LIVE || ME?.admin ? !!(D.fleet && !D.fleet.error) : !!(D.fleet && !D.fleet.error && srvById(r.drw.id));
  if (k === "person") return (!LIVE || ME?.admin) && (!!(D.fleet && !D.fleet.error) || !!ME?.scopes.includes("admin"));
  if (k === "auto" || k === "renew" || k === "new") return (!LIVE || ME?.admin) && !!(D.fleet && !D.fleet.error);
  return false;
}
function drawer(r) {
  const el = document.getElementById("drw"), pane = document.getElementById("drwp"), d = canOpenDrawer(r) ? r.drw : null;
  if (!d) {
    if (!DKEY) return;
    const k = DKEY, back = pane.contains(document.activeElement) || document.activeElement === document.body;
    if (k.startsWith("person:")) { FPED = null; FDK = {}; }
    if (k.startsWith("renew:")) renewLeave();
    if (k === "auto:") autoOpsLeave();
    if (k.startsWith("ext:") || EXT) extLeave();
    if (k.startsWith("pool:") || PM) poolLeave();
    pane.querySelector(".secret")?.remove();
    DKEY = null; DLAST = ""; DSTACK = [];
    hideTip(); helpTipClose();
    delete el.dataset.dk;
    el.classList.remove("on"); el.setAttribute("aria-hidden", "true"); document.documentElement.classList.remove("drw-on");
    setTimeout(() => { if (!DKEY) { pane.innerHTML = ""; if (typeof helpPruneShadows === "function") helpPruneShadows(); } }, 320);
    const i = k.indexOf(":"), dk = k.slice(0, i), h = dk === "homecust" ? DH.homeCustom() : DH[dk](k.slice(i + 1));
    if (back) document.querySelector(`#view [data-drw="${CSS.escape(h)}"], #view [data-go="${CSS.escape(h)}"], #top [data-drw="${CSS.escape(h)}"]`)?.focus({preventScroll: true});    // 光标回到点开它的卡片（项目的「管理」在顶栏）
    return;
  }
  const key = `${d.k}:${d.id}`;
  if (DKEY && DKEY !== key && DKEY.startsWith("person:")) { FDK = {}; if (FPED && !FPED.isNew) FPED = null; }
  if (DKEY?.startsWith("renew:") && d.k !== "renew") renewLeave();     // 切到别的抽屉也算离开续租
  if (DKEY === "auto:" && d.k !== "auto") autoOpsLeave();
  const keepDraft = d.k === "help" && DSTACK.length > 0;                // 从表单抽屉去看帮助时不丢草稿，点返回继续填写（#769）
  if (!keepDraft && ((DKEY?.startsWith("ext:") && (d.k !== "ext" || DKEY !== key)) || (EXT && d.k !== "ext"))) extLeave();
  if (!keepDraft && ((DKEY?.startsWith("pool:") && (d.k !== "pool" || DKEY !== key)) || (PM && d.k !== "pool"))) poolLeave();
  const html = d.k === "srv" ? srvDrawer(d.id) : d.k === "new" ? newDrawer(d.id) : d.k === "renew" ? renewDrawer(d.id) : d.k === "auto" ? autoOpsDrawer() : d.k === "proj" ? projDrawer(d.id)
    : d.k === "arch" ? archDrawer() : d.k === "newproj" ? newProjectDrawer() : d.k === "homecust" ? homeCustomDrawer() : d.k === "colab" ? colabDrawer() : d.k === "ext" ? extHostDrawer(d.id, d.mode) : d.k === "host" ? hostDrawer(d.id) : d.k === "pool" ? poolDrawer(d.id) : d.k === "help" ? helpDrawer(d.id) : directoryDrawer(d);
  el.dataset.dk = d.k;
  const section = d.section || "";
  const previous = pane.dataset.section;
  if (key !== DKEY || section !== previous) {           // 换了抽屉或抽屉里的选项卡：整块换，从顶上看
    const focus = key === DKEY && pane.contains(document.activeElement);
    pane.dataset.section = section;
    pane.innerHTML = DLAST = html;
    if (focus) pane.querySelector('.drawer-tabs [aria-current="page"]')?.focus({preventScroll: true});
  } else if (html !== DLAST) {                          // 同一个抽屉内容变了：只改变了的节点（#601），滚动位置留着
    morphHtml(pane, html); DLAST = html;
  }
  if (!DKEY) {
    void pane.offsetWidth;                                       // 先排一次版，滑入动画才有起点
    el.classList.add("on"); el.setAttribute("aria-hidden", "false"); document.documentElement.classList.add("drw-on");
    pane.focus({preventScroll: true}); hideTip(); helpTipClose();
  }
  if (d.k === "help" && typeof helpDrawerSync === "function") helpDrawerSync(pane);
  DKEY = key;
}
document.addEventListener("selectionchange", () => { if (PENDING && !selecting()) render(false); });
document.addEventListener("focusout", e => {
  if (e.target?.dataset?.win && WED?.pid === e.target.dataset.win) {
    const pid = e.target.dataset.win, val = e.target.value;
    setTimeout(() => { if (WED?.pid === pid) schedWCommit(pid, val); }, 0);
  }
  if (e.target?.dataset?.plwin && PM?.form?.editW?.user === e.target.dataset.plwin) {
    const u = e.target.dataset.plwin, val = e.target.value;
    setTimeout(() => { if (PM?.form?.editW?.user === u) poolWCommit(u, val); }, 0);
  }
  setTimeout(() => { if (PENDING && !selecting()) render(false); });
});
document.addEventListener("change", e => {               // 批量续租的勾选、弹窗里的「可以中断」与借用表单、向导里的勾选与镜像、共享盘目录归属、保活守护的开关
  const t = e.target, d = t.dataset || {};
  if (t.classList?.contains("when-in")) return whenInput(t);      // 时刻的下拉：有的浏览器只发 change
  if ("dkown" in d) return diskSet({dir: d.dkown, owner: t.value || null});
  if ("cf" in d) return cfgInput(t, "change");                      // 项目配置表单：开关、取色选定、日期框
  if ("gd" in d) return gdSet({id: d.gd, on: t.checked});
  if ("acsw" in d && canOps()) { autoEnsureDraft(); ACFG.draft[d.acsw] = t.checked; return autoSyncSave(); }
  if (["host", "who", "to", "ncat", "nres"].includes(d.lg)) return logSet({[d.lg]: t.value});
  if ("pack" in d && POP) { POP.ack = t.checked; return render(false); }
  if ("wack" in d && FWIZ) { FWIZ.ack = t.checked; return render(false); }
  if ("bok" in d && POP) { POP.ok = t.checked; return render(false); }
  if ("baway" in d && POP) { POP.away = t.checked; return borrowSync(); }
  if ("blight" in d && POP) { POP.light = t.checked; return render(false); }
  if ("bfor" in d && POP?.sel) { t.checked ? POP.sel.add(d.bfor) : POP.sel.delete(d.bfor); return; }
  if ("owner" in d && POP?.k === "owner") { POP.owner = t.value; return; }
  if ("achost" in d && POP?.k === "acc-hosts") { t.checked ? POP.sel.add(d.achost) : POP.sel.delete(d.achost); return; }
  if ("guideSsh" in d) { ACC.guideHost[d.guideSsh] = t.value; return render(false); }
  if ("pushcat" in d) return pushCatToggle(d.pushcat, t.checked);
  if ("pushclear" in d && POP?.k === "acc-push") { pushDraft().clear = t.checked; ACC.err = null; return render(false); }
  if ("sessproj" in d || "sesshol" in d || "sessall" in d || "sesstime" in d) return sessInput(t);
  if ("popField" in d && POP?.draft && (t.type === "radio" || t.tagName === "SELECT")) { POP.draft[d.popField] = t.value; return; }
  if ("colabSub" in d && ACC.colabSubEdit) { ACC.colabSubDraft ||= {}; ACC.colabSubDraft[d.colabSub] = t.value; return; }
  if ("regto" in d && POP) { POP.to = d.regto; POP.err = null; return render(false); }   // 换到哪台
  if ("csmode" in d) return csAct("mode:" + t.value, d.p);                             // 项目可用算力：不限 / 指定范围
  if ("csel" in d) return csInput(t);                                                  // 项目可用算力：勾选主机或算力池
  if ("adopt" in d && ADOPT) { ADOPT.sel[d.adopt] = t.checked; return render(false); }    // 接上卡的勾选
  if ("extf" in d) return extInput(t, "change");
  if ("plf" in d) return poolInput(t, "change");
  if (d.hcm === "vis" && d.id) return homeCustomAct("vis", {id: d.id, on: t.checked});
  if (d.hcm === "tl" || d.hcm === "task-list") return homeCustomAct(d.hcm, {on: t.checked});
  if ("avfile" in d) { const f = t.files?.[0]; t.value = ""; if (f) avatarPickFile(f); return; }
  const sel = d.rsel, ack = d.rack;
  if (!RPICK || (!sel && !ack) || FCAP?.pop === "renew" || RPICK.busy) return;      // 输验证码、提交中不改（同 renewDrawer 的 lock）
  const set = sel ? RPICK.sel : RPICK.ack, id = sel || ack;
  t.checked ? set.add(id) : set.delete(id);
  render(false);
});
let FDK = {};              // 人员抽屉里还没保存的共享盘提醒线（limit → 输入框里的字）
const FIN = {fwnew: ["W", "newp"], fpname: ["P", "name"], fpimg: ["P", "image"], fpcmd: ["P", "run_cmd"], fpnote: ["P", "note"],
             dklim: ["K", "limit"]};
const finOf = f => ({W: FWIZ, P: ["pdef", "pedit"].includes(POP?.k) ? POP.draft : FPED, K: FDK})[f[0]];     // 输入框的值记在哪个状态里
document.addEventListener("input", e => {               // 输入框的值先记下：重画后照样填回去
  const id = e.target.id, f = FIN[id], o = f && finOf(f);
  if (id === "fcapin" && FCAP) FCAP.input = e.target.value;
  if (id === "lgq") { LGQ = e.target.value; clearTimeout(LGT); LGT = setTimeout(() => logSet({q: LGQ.trim()}), 300); }    // 边打边筛：停手 0.3 秒再取
  if (o) o[f[1]] = e.target.value;
  if ((id === "gdidle" || id === "gdwatch") && canOps()) { gdEnsureDraft(); GDDRAFT[id === "gdidle" ? "idle_min" : "watch_min"] = e.target.value; gdSyncSave(); }
  if (e.target.dataset?.acnum && canOps()) { autoEnsureDraft(); ACFG.draft[e.target.dataset.acnum] = e.target.value; autoSyncSave(); }
  if (e.target.classList?.contains("when-in")) whenInput(e.target);
  if (e.target.dataset?.cf && e.target.type !== "checkbox") cfgInput(e.target, "input");
  if (e.target.dataset?.extf && e.target.type !== "checkbox") extInput(e.target, "input");
  if (e.target.dataset?.upickQ) userPickerSearch(e.target);
  if (e.target.dataset?.plf && e.target.type !== "checkbox") poolInput(e.target, "input");
  if (e.target.dataset?.sesstime) sessInput(e.target);
  if (e.target.dataset?.pushf && POP?.k === "acc-push") pushDraftInput(e.target);
  if (e.target.dataset?.popField && POP?.draft) POP.draft[e.target.dataset.popField] = e.target.value;
  if (e.target.dataset?.colabSub && ACC.colabSubEdit) { ACC.colabSubDraft ||= {}; ACC.colabSubDraft[e.target.dataset.colabSub] = e.target.value; }
  if (e.target.dataset?.win && WED?.pid === e.target.dataset.win) WED.val = e.target.value;
  if (e.target.dataset?.plwin && PM?.form?.editW?.user === e.target.dataset.plwin) PM.form.editW.val = e.target.value;
});

// 悬停提示的外壳在 common.js（tipBind）；这里只管小曲线的十字线（XH：正画着十字线的组）与嵌着的项目页
const frameTip = () => { try { frameWin()?.hideTip?.(); } catch (e) {} };   // 项目页同源：替它收起留下的提示
let XH = null;
const xhHide = () => { if (XH) { document.querySelectorAll("svg.spark .xh").forEach(l => l.setAttribute("visibility", "hidden")); XH = null; } };
tipBind({
  hover(e) {
    if (FRAME) frameTip();                         // 光标在本页：项目页（iframe）里留下的提示一定过时了
    const sv = e.target.closest?.("svg.spark"), g = sv && SPKG[sv.dataset.grp];
    if (XH !== sv?.dataset.grp) xhHide();
    if (!g) return;
    const r = sv.getBoundingClientRect(), f = Math.max(0, Math.min(1, (e.clientX - r.left) / r.width));     // 小曲线：同组一起画十字线
    for (const l of document.querySelectorAll(`svg.spark[data-grp="${CSS.escape(sv.dataset.grp)}"] .xh`)) {
      l.setAttribute("x1", 200 * f); l.setAttribute("x2", 200 * f); l.setAttribute("visibility", "visible");
    }
    XH = sv.dataset.grp;
    return [g.at(g.t0 + f * (g.t1 - g.t0)), sv];
  },
  hide: xhHide,
});
document.addEventListener("toggle", e => {
  if (e.target.matches?.("details.agal")) ST.set("agal", e.target.open);        // 主机页「给实验会话的提示」的开合（common.js 的 alertBox）
  if (e.target.matches?.("details[data-aorec]")) { if (AO_REC_OPEN !== e.target.open) { AO_REC_OPEN = e.target.open; render(false); } }
  if (e.target.matches?.("details.rk-more") && POP) POP.more = e.target.open;          // 弹窗里「细节」的开合（riskMore）
  if (e.target.matches?.("details[data-extadv]") && EXT) EXT.advOpen = e.target.open;  // 外部主机抽屉「高级选项」开合
  if (e.target.matches?.("details[data-extmanual]") && EXT) EXT.manualOpen = e.target.open;  // 接入主机抽屉「手动填写主机配置」开合
  if (e.target.matches?.("details[data-tokfold]")) ACC.tokOpen = e.target.open;               // 「安全与令牌」手动脚本令牌区开合
  if (e.target.matches?.("details.fold")) {
    const f = ST.get("cardOpen", {}), k = e.target.dataset.fold;
    if (!!f[k] === e.target.open) return;
    f[k] = e.target.open; ST.set("cardOpen", f);
    if (k.startsWith("rec:")) render(false);           // 记录卡只渲染打开的那一项
  }
}, true);
document.addEventListener("keydown", e => {
  if (e.key === "[" && !e.metaKey && !e.ctrlKey && !e.altKey && !e.target.closest?.("input,textarea,select,[contenteditable]")) {
    e.preventDefault(); return document.querySelector("[data-side]")?.click();
  }
  if (e.target.dataset?.win) {
    if (e.key === "Enter") { e.preventDefault(); return schedWCommit(e.target.dataset.win, e.target.value); }
    if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); return schedWCancel(); }
  }
  if (e.target.dataset?.plwin) {
    if (e.key === "Enter") { e.preventDefault(); return poolWCommit(e.target.dataset.plwin, e.target.value); }
    if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); return poolWCancel(); }
  }
  if (e.key === "Enter" && e.target.id === "fcapin" && FCAP) { e.preventDefault(); return fopAct("go"); }
  if (e.key === "Enter" && !e.isComposing && (e.target.id === "gdidle" || e.target.id === "gdwatch")) { e.preventDefault(); return gdSave(); }
  if (e.key === "Enter" && !e.isComposing && e.target.dataset?.acnum) { e.preventDefault(); return autoSave(); }
  if (e.key === "Enter" && ["schu", "schp"].includes(e.target.id) && POP) { e.preventDefault(); return schedAct({schu: "fgo", schp: "pgo"}[e.target.id], POP.id); }
  if (e.key === "Enter" && e.target.id === "dklim") { e.preventDefault(); return fopAct("dklim"); }
  if (e.key === "Escape" && HTIP) { e.preventDefault(); return helpTipClose(); }
  if (e.key === "Escape" && document.querySelector(".pop")) { e.preventDefault(); closePop(); return; }     // 先关弹窗（有输入的也关），不连带关抽屉
  if (e.key === "Escape" && PROJ_POP) { e.preventDefault(); PROJ_POP = false; return drawNav(); }
  if (e.key === "Escape" && MORE) { e.preventDefault(); MORE = false; MORE_EDIT = false; MORE_ERR = ""; return drawNav(); }
  if (e.key === "Escape" && e.target.id === "fcapin" && FCAP) { e.target.blur(); return fopAct("close"); }
  if (e.key === "Enter" && e.target.id === "lgq") { e.preventDefault(); return logSet({q: e.target.value.trim()}); }
  if (e.key === "Escape" && e.target.id === "lgq" && e.target.value) { e.preventDefault(); LGQ = ""; return logSet({q: ""}); }
  if (e.key === "Enter" && e.target.id === "fwnew" && FWIZ) { e.preventDefault(); return fopAct("wiznew"); }
  if (e.key === "Enter" && FIN[e.target.id]?.[0] === "P" && finOf(FIN[e.target.id])) {
    e.preventDefault(); return fopAct(["pedit", "pdef"].includes(POP?.k) ? "person-pop-save" : "psave");
  }
  if (DKEY && !e.metaKey && !e.ctrlKey && !e.altKey) {         // 抽屉开着：Esc 关（在输入框里先退出输入框），← → 上一个、下一个
    const inp = e.target.closest?.("input,textarea,select,[contenteditable]");
    if (e.key === "Escape") { e.preventDefault(); return inp ? e.target.blur() : closeDrw(); }
    if (!inp && (e.key === "ArrowLeft" || e.key === "ArrowRight")) { e.preventDefault(); return stepDrw(e.key === "ArrowLeft" ? -1 : 1); }
  }
  if ((e.key === "Enter" || e.key === " ") && e.target.matches?.("[tabindex][data-go],[tabindex][data-job],[tabindex][data-drw],[tabindex][data-hjump],[data-sec],[data-pfold]")) { e.preventDefault(); e.target.click(); }
});
document.addEventListener("click", e => {
  if (POP_LOCK) setTimeout(() => popTapUnlock(0), 0);    // 点击已命中：本轮事件链结束后立即解除底栏/--kb 锁定并重新量位（#750）
  const fromBar = !!e.target.closest?.("#side, #tabbar, #more, #projpop");
  const hb = e.target.closest?.("[data-help]");
  if (hb) { e.preventDefault(); e.stopPropagation(); return helpTipToggle(hb); }
  if (e.target.closest?.("[data-help-close]")) { e.preventDefault(); return helpTipClose(); }
  const hgo = e.target.closest?.("[data-help-go]");
  if (hgo) { if (hgo.dataset?.helpDeep) HELP_AUTO_DEEP = hgo.dataset.helpDeep; helpTipClose(); if (POP) closePop(false); }
  else if (HTIP && !e.target.closest?.("#htip")) helpTipClose();
  const hrt = e.target.closest?.("[data-help-deep-retry]");
  if (hrt) { e.preventDefault(); return helpDeepLoad(hrt.closest?.("details.help-deep"), {retry: true}); }
  if (!e.target.closest?.(".popw")) closePop(false);     // 点弹窗外面：等于取消（里面有输入的不关）
  if (e.target.closest?.("[data-now]")) return collectNow();
  const tz = e.target.closest?.("#tlbox [data-tz], #tlbar [data-tl], #tlbar [data-tz], #tlkey [data-tlkey]");
  if (tz) return tlClick(tz);
  if (e.target.closest?.("[data-tlidle]")) { ST.set("tlIdle", !ST.get("tlIdle", true)); return drawTimeline(); }
  const tp = e.target.closest?.("[data-tlpool]");
  if (tp) { TL_POOL = tp.dataset.tlpool || ""; return drawTimeline(); }
  const pf = e.target.closest?.("[data-pfold]");
  if (pf && !e.target.closest?.("a, button[data-help]")) {
    const v = pf.dataset.pfold || "", i = v.indexOf(":"), kind = v.slice(0, i), key = v.slice(i + 1);
    if (kind === "tbl") {
      const f = ST.get("tblPoolFold", {}); f[key] = !f[key]; ST.set("tblPoolFold", f);
      return render("keep");
    }
    return;
  }
  if (LP_FIRED && e.target.closest?.("#tabbar")) { LP_FIRED = false; e.preventDefault(); return; }
  const tb = e.target.closest?.("[data-tb]");
  if (tb) { e.preventDefault(); if (!tb.disabled) tabbarEditAct(tb.dataset.tb, tb.dataset.id); return; }
  const tbp = e.target.closest?.("[data-tbproj]");
  if (tbp) {
    e.preventDefault();
    if (tbp.dataset.tbproj === "close") { PROJ_POP = false; return drawNav(); }
    const ps = D.projects || [];
    if (ps.length === 1) { PROJ_POP = false; MORE = false; MORE_EDIT = false; drawNav(); return nav(`#/p/${encodeURIComponent(ps[0].id)}`, true); }
    MORE = false; MORE_EDIT = false; PROJ_POP = !PROJ_POP; return drawNav();
  }
  if (PROJ_POP && e.target.closest?.("#projpop a")) { PROJ_POP = false; drawNav(); }
  if (e.target.closest?.("[data-mhosts]")) { e.preventDefault(); MORE_HOSTS_ALL = !MORE_HOSTS_ALL; return drawNav(); }
  if (e.target.closest?.("[data-more]")) { e.preventDefault(); PROJ_POP = false; MORE = !MORE; if (!MORE) { MORE_EDIT = false; MORE_ERR = ""; } return drawNav(); }      // 窄屏底栏的「更多」
  if (MORE && e.target.closest?.("#tabbar a, #more a")) { MORE = false; MORE_EDIT = false; MORE_ERR = ""; drawNav(); }                  // 点了一项：收起面板（同一页不触发换页，这里先收）
  if (PROJ_POP && !e.target.closest?.("#projpop, [data-tbproj]")) { PROJ_POP = false; drawNav(); }
  if (e.target.closest?.("[data-dback]")) { const h = DSTACK.pop(); return h ? nav(h, false, {back: true}) : closeDrw(); }
  if (e.target.closest?.("[data-dclose]")) return closeDrw();
  const wq = e.target.closest?.("[data-when]");
  if (wq) { if (POP) { whenTap(wq.dataset); render(false); } return; }     // 时刻的小签
  const lg = e.target.closest?.("button[data-lg]");
  if (lg) {                                      // 记录页：去掉一个筛选、全部清除、加载更早
    if (lg.disabled) return;
    const k = lg.dataset.lg;
    if (k === "rm") return logSet({[lg.dataset.k]: ""});
    if (k === "clear") { LGQ = null; const cur = route().f || {}; return nav(cur.cat === "notify" ? "#/log?cat=notify" : "#/log"); }
    if (k === "more" && LOG?.rows?.length && !LOG.busy) { lg.disabled = true; return logLoad(route().f, "old"); }
    return;
  }
  const rtr = e.target.closest?.("[data-rtriage]");
  if (rtr) { if (!rtr.disabled) reportTriageAct(rtr.dataset.rtriage, rtr.dataset.rid); return; }
  const rx = e.target.closest?.("[data-rexp]");
  if (rx) { const k = rx.dataset.rexp; REXP.has(k) ? REXP.delete(k) : REXP.add(k); return render("keep"); }     // 合并的记录：展开、收起
  const rf = e.target.closest?.("[data-rf]");
  if (rf) return route().kind === "log" ? logSet({host: rf.dataset.rf}) : nav(logHref({host: rf.dataset.rf}));   // 记录里的服务器小签：只看它的
  const rto = e.target.closest?.("[data-rto]");
  if (rto) return route().kind === "log" ? logSet({cat: "notify", to: rto.dataset.rto, host: "", who: ""}) : nav(logHref({cat: "notify", to: rto.dataset.rto}));   // 推送记录里的目标成员小签：只看发给这人的
  const dn = e.target.closest?.("[data-dnav]");
  if (dn) return stepDrw(+dn.dataset.dnav);
  const rt = e.target.closest?.("[data-rtab]");
  if (rt) {                                      // 记录卡标题里的一项：展开它；已展开的再点收起
    e.preventDefault();
    const k = rt.dataset.rkey, f = ST.get("cardOpen", {}), tabs = ST.get("recTab", {}), on = rt.classList.contains("on");
    f["rec:" + k] = !on; tabs[k] = rt.dataset.rtab; ST.set("cardOpen", f); ST.set("recTab", tabs);
    return render(false);
  }
  const rb = e.target.closest?.("[data-renew]");
  if (rb && LANOFF()) return noNet(e, rb);
  if (rb) { if (rb.disabled) return; rb.disabled = true; POP = null; return renewAct(rb.dataset.renew, rb.dataset.host); }
  if (e.target.closest?.("[data-side]")) {
    document.body.classList.toggle("mini"); ST.set("mini", document.body.classList.contains("mini")); hideTip();
    render(false); return;
  }
  const sec = e.target.closest?.("[data-sec]");
  if (sec && !document.body.classList.contains("mini")) {
    const f = ST.get("fold", {}); f[sec.dataset.sec] = !f[sec.dataset.sec]; ST.set("fold", f); sec.classList.toggle("fold"); sec.setAttribute("aria-expanded", !f[sec.dataset.sec]); return;
  }
  if (e.target.closest?.("[data-gdsave]")) return gdSave();
  if (e.target.closest?.("[data-acsave]")) return autoSave();
  if (e.target.closest?.("[data-acreset]")) return autoReset();
  const cp = e.target.closest?.("[data-copy]");
  if (cp) {                                      // 复制连接命令 / 上手指令
    const orig = cp.dataset.copyLabel || cp.textContent;
    cp.dataset.copyLabel = orig;
    navigator.clipboard?.writeText(cp.dataset.copy).then(() => { cp.textContent = "已复制"; setTimeout(() => { cp.textContent = orig; }, 1500); }).catch(() => {});
    return;
  }
  const wp = e.target.closest?.("[data-wp]");
  if (wp && FWIZ) { FWIZ = {...FWIZ, person: wp.dataset.wp, err: null}; wizPreview(); return; }
  const ws = e.target.closest?.("[data-ws]");
  if (ws && FWIZ && !ws.disabled) { FWIZ = {...FWIZ, spec: ws.dataset.ws, err: null}; wizPreview(); return; }
  const ac = e.target.closest?.("[data-acc]");
  if (ac) { if (!ac.disabled && !ACC.busy) accAct(ac.dataset.acc, ac.dataset); return; }
  const sb = e.target.closest?.("[data-sess]");
  if (sb) { if (!sb.disabled && !ACC.busy) sessAct(sb.dataset.sess, sb.dataset); return; }
  const sc = e.target.closest?.("[data-sch]");
  if (sc) { if (!sc.disabled) schedAct(sc.dataset.sch, sc.dataset.p); return; }
  const ov = e.target.closest?.("[data-ovr]");
  if (ov) { if (!ov.disabled) ovrUndoAct(ov.dataset.ovr, ov.dataset); return; }
  const wc = e.target.closest?.("[data-wclean]");
  if (wc) { if (!wc.disabled) wcleanAct(wc.dataset.wclean, wc.dataset); return; }
  const wst = e.target.closest?.("button[data-wstart]");
  if (wst) { if (!wst.disabled) startWorkerAct(wst.dataset.wstart); return; }
  const ep = e.target.closest?.("[data-ephstop]");
  if (ep) { if (!ep.disabled) ephStopAct(ep.dataset.ephstop, ep.dataset); return; }
  const ec = e.target.closest?.("[data-ephclean]");
  if (ec) { e.stopPropagation(); if (!ec.disabled) ephCleanAct(ec.dataset.ephclean, ec.dataset); return; }
  const pj = e.target.closest?.("[data-pj]");
  if (pj) { if (!pj.disabled) pjAct(pj.dataset.pj, pj.dataset.p); return; }
  const cfb = e.target.closest?.("[data-cfb]");
  if (cfb) { if (!cfb.disabled) cfgAct(cfb.dataset.cfb, cfb.dataset.p); return; }
  const rgb = e.target.closest?.("[data-reg]");
  if (rgb && LANOFF() && rgb.dataset.reg !== "mv" && rgb.dataset.reg !== "rm") return noNet(e, rgb);
  if (rgb) { if (!rgb.disabled) regAct(rgb.dataset.reg, rgb.dataset); return; }
  const csb = e.target.closest?.("[data-cs]");
  if (csb) { if (!csb.disabled) csAct(csb.dataset.cs, csb.dataset.p); return; }
  const exb = e.target.closest?.("[data-ext]");
  if (exb) { if (!exb.disabled) extAct(exb.dataset.ext, exb.dataset); return; }
  const swk = e.target.closest?.("[data-swk]");
  if (swk) { if (!swk.disabled) standaloneWkAct(swk.dataset.swk, swk.dataset.id); return; }
  const pk = e.target.closest?.("button[data-pushkind]");
  if (pk && POP?.k === "acc-push") { POP.kind = pk.dataset.pushkind; ACC.err = null; return render(false); }
  const upk = e.target.closest?.("button[data-upick]");
  if (upk && !upk.disabled) { userPickerToggle(upk.dataset.upick, upk.dataset.u, upk.dataset.upickMode); return; }
  const upa = e.target.closest?.("[data-upick-act]");
  if (upa && !upa.disabled) { userPickerAct(upa.dataset.upickAct, upa.dataset.upickKey); return; }
  const es = e.target.closest?.("button[data-extseg]");
  if (es && EXT && !es.disabled) { extSegAct(es.dataset.extseg, es.dataset.val); return; }
  const ps = e.target.closest?.("button[data-pop-seg]");
  if (ps && POP?.draft && !ps.disabled) { POP.draft[ps.dataset.popSeg] = ps.dataset.val; return render(false); }
  if (e.target.closest?.("[data-alexp]")) { AL_EXP = !AL_EXP; return render(false); }
  const hpin = e.target.closest?.("button[data-hpin]");
  if (hpin) { e.preventDefault(); e.stopPropagation(); return toggleHomePin(hpin.dataset.hpin, hpin.dataset.pinId); }
  const hcm = e.target.closest?.("button[data-hcm]");
  if (hcm && !hcm.disabled) return homeCustomAct(hcm.dataset.hcm, hcm.dataset);
  const ha = e.target.closest?.("[data-hact]");
  if (ha) {
    const act = ha.dataset.hact;
    if (act === "tl-toggle" || act === "tasklist-toggle") {
      const isTl = act === "tl-toggle";
      (isTl ? setHomeTlOpen : setHomeTaskListOpen)(!(isTl ? homeTlOpen() : homeTaskListOpen()));
      return render(false);
    }
    if (act === "host-mode") {
      const v = ha.dataset.v === "card" ? "card" : "compact";
      if (homeHostMode() === v) return;
      setHomeHostMode(v);
      return render(false);
    }
    if (act === "hosts-more") { HOME_HOSTS_ALL = !HOME_HOSTS_ALL; return render(false); }
    if (act === "svc-show") return homeCustomAct("vis", {id: "svc", on: true});
    if (act === "reset-prefs") return homeCustomAct("reset", {});
    return;
  }
  const hj = e.target.closest?.("[data-hjump]");
  if (hj && !e.target.closest("a, button, input, .popw") && !selecting()) {
    const jumpId = hj.dataset.hjump || "";
    if (jumpId.startsWith("hmod-")) {
      const modId = jumpId.slice(5);
      if (HOME_MOD_IDS.includes(modId)) {
        const curP = homePrefs();
        if (curP.hidden.includes(modId) || (modId === "tasks" && !curP.tlOpen && !curP.taskListOpen)) {
          homeCustomAct("vis", {id: modId, on: true});
        }
      }
    }
    const target = document.getElementById(jumpId);
    if (target) {
      target.scrollIntoView?.({behavior: "smooth", block: "start"});
      target.classList?.remove("jump-hi");
      void target.offsetWidth;
      target.classList?.add("jump-hi");
      setTimeout(() => target.classList?.remove("jump-hi"), 950);
    }
    return;
  }
  const tko = e.target.closest?.("[data-tkopen]");
  if (tko) { const f = ST.get("cardOpen", {}), k = "tk:" + tko.dataset.tkopen; f[k] = !f[k]; ST.set("cardOpen", f); return render(false); }   // 总览任务卡折起的行（#605）
  const plb = e.target.closest?.("[data-pl]");
  if (plb) { if (!plb.disabled) poolAct(plb.dataset.pl, plb.dataset); return; }
  const fm = e.target.closest?.("[data-fman]");
  if (fm && LANOFF() && fm.dataset.fman === "go") return noNet(e, fm);
  if (fm) { if (!fm.disabled) manageAct(fm.dataset.fman, fm.dataset); return; }
  const fo = e.target.closest?.("[data-fop]");
  if (fo && LANOFF() && NONET.has(fo.dataset.fop)) { if (fo.type === "submit") e.preventDefault(); return noNet(e, fo); }
  if (fo) {
    if (fo.type === "submit" && fo.closest?.("[data-fop-form]")) e.preventDefault();
    if (fo.disabled) return;
    const d = fo.dataset, body = d.id || d.kind || d.pool || d.name || d.place ? {ids: d.id ? [d.id] : undefined, kind: d.kind, pool: d.pool, name: d.name, place: d.place} : undefined;
    fo.disabled = true; fopAct(d.fop, body); return;
  }
  const pb = e.target.closest?.("[data-probe]");
  if (pb && LANOFF()) return noNet(e, pb);
  if (pb) { if (!pb.disabled && !PROBING) probeNow(pb.dataset.probe); return; }
  const dw = e.target.closest?.("[data-drw]");
  if (dw && !e.target.closest?.(".pop")) {       // 卡片、服务器行、人名：打开详情抽屉（卡片里的按钮与别的链接照常）
    const inner = e.target.closest("button,a,input,label,summary");
    if ((!inner || inner === dw || !dw.contains(inner)) && !selecting()) {
      e.preventDefault();
      return nav(dw.dataset.drw, fromBar);
    }
  }
  const fr = e.target.closest?.("[data-frange]");
  if (fr) { FRANGE = +fr.dataset.frange; ST.set("frange", FRANGE); render(false); return; }
  const rg = e.target.closest?.("[data-range]");
  if (rg) { RANGE = +rg.dataset.range; ST.set("range", RANGE); render(false); return; }
  const jr = e.target.closest?.("tr[data-job]");
  if (jr && !e.target.closest("a") && !selecting()) {
    const k = jr.dataset.job;
    OPEN.has(k) ? OPEN.delete(k) : OPEN.add(k);
    ST.set("open", [...OPEN].slice(-20)); render(false); return;
  }
  const go = e.target.closest?.("tr[data-go], .rr[data-go], .hc-main[data-go], .hc[data-go], .hrow-main[data-go], .prow[data-go], .kpi[data-go], .prc[data-go]");
  if (go && !e.target.closest("a, button, input, .popw") && !selecting()) return nav(go.dataset.go);
  const a = e.target.closest?.('a[href^="#/"]');          // 页内链接都经 nav；⌘、Ctrl、Shift 点照常在新标签页、新窗口打开
  if (a && !e.defaultPrevented && !e.metaKey && !e.ctrlKey && !e.shiftKey && !e.altKey) { e.preventDefault(); nav(a.getAttribute("href"), fromBar); }
});
// 手机端 .pop 输入聚焦时按下弹窗内按钮：mousedown 阻止提前抢焦，pointerdown 起短时锁定底栏与 --kb，确保第一下 click 不因位移被吞（#750）
document.addEventListener("mousedown", e => {
  if (isPopTapAct(e.target)) e.preventDefault();
});
// 手机端长按底栏任意项（500ms）直接打开「更多」并进入底栏编辑态
let LP_T = 0, LP_X = 0, LP_Y = 0, LP_FIRED = false;
const lpClear = () => { if (LP_T) { clearTimeout(LP_T); LP_T = 0; } };
document.addEventListener("pointerdown", e => {
  if (isPopTapAct(e.target)) popTapLock();
  const tb = e.target.closest?.("#tabbar .tb");
  if (!tb || (e.button != null && e.button !== 0)) return;
  lpClear(); LP_FIRED = false; LP_X = e.clientX || 0; LP_Y = e.clientY || 0;
  LP_T = setTimeout(() => { LP_T = 0; LP_FIRED = true; tabbarEditAct("edit"); }, 500);
});
document.addEventListener("pointermove", e => {
  if (LP_T && (Math.abs((e.clientX || 0) - LP_X) > 10 || Math.abs((e.clientY || 0) - LP_Y) > 10)) lpClear();
});
document.addEventListener("pointerup", () => { lpClear(); popTapUnlock(350); });
document.addEventListener("pointercancel", () => { lpClear(); popTapUnlock(350); });
document.addEventListener("error", e => {
  const img = e.target;
  if (!img || img.tagName !== "IMG" || !img.classList?.contains("av-img")) return;
  const p = img.parentElement;
  if (!p) return;
  p.classList.remove("has-av");
  img.replaceWith(document.createTextNode(img.dataset.avfb || "?"));
}, true);
document.addEventListener("submit", e => {                // 账号表单与验证码表单（支持手机键盘「前往/完成」直接提交，#750）
  const fopF = e.target.closest?.("[data-fop-form]");
  if (fopF) {
    e.preventDefault();
    const act = fopF.dataset.fopForm;
    if (LANOFF() && NONET.has(act)) return noNet(e, fopF);
    return fopAct(act);
  }
  const f = e.target.closest?.("[data-accf]");
  if (!f) return;
  e.preventDefault();
  if (!ACC.busy) accAct(f.dataset.accf);
});

const BLANK_COLAB = {balance: null, rate: null, active: null, updated: null, expire_at: null, subscription: null, last_ended_at: null, drive: null};
// 将快照里的 D.my_colab 同步回 ME.colab / ACC.me.colab（#364、#468）：my_colab 消失时同步清空缓存防残留旧日期
function syncColabFromSnap() {
  if (!ME) return;
  const nextC = D.my_colab || BLANK_COLAB;
  if (JSON.stringify(ME.colab ?? null) !== JSON.stringify(nextC)) {
    ME = {...ME, colab: nextC};
    if (ACC.me) ACC.me = {...ACC.me, colab: nextC};
  }
}
// 将快照里的 D.avatars 同步回本人 ME.avatar_v / ACC.me.avatar_v（#458）：多标签页或换设备更新/清除头像后，轮询即自动生效
function syncAvatarFromSnap() {
  if (!ME) return;
  const uk = _ciKey(D.avatars?.users, ME.name);
  const nextV = (uk && D.avatars.users[uk]) || null;
  if ((ME.avatar_v || null) !== nextV) {
    ME = {...ME, avatar_v: nextV};
    if (ACC.me) ACC.me = {...ACC.me, avatar_v: nextV};
  }
}
async function poll() {
  if (TL.d) return;                                       // 正拖着时间线：这次不刷新
  const gen = D.generated, was = OFFLINE, me = ME, archived = JSON.stringify(D.archived);
  const myColab = JSON.stringify(D.my_colab ?? null), avatars = JSON.stringify(D.avatars ?? null);
  let unchanged = false;
  try {
    const res = await etagFetch("overview.json");
    OFFLINE = pollNet(null);
    if (res.notModified) {
      unchanged = true;
    } else {
      D = res.body;
      const a = D.access;                                 // 普通用户的授权与概览由同一次请求取得
      if (ME && (ME.admin ? !!a : !a)) return location.reload();   // 角色变了，重新载入完整的身份与入口（以 D.access 严格区分管理员与普通用户快照）
      if (ME && a) {
        const pools = a.pools || [];
        if (JSON.stringify(ME.own) !== JSON.stringify(a.own) || JSON.stringify(ME.hosts) !== JSON.stringify(a.hosts)
            || JSON.stringify(ME.pools || []) !== JSON.stringify(pools)) {
          ME = {...ME, own: a.own, hosts: a.hosts, pools, pool_member: pools.length > 0};
          if (ACC.me) ACC.me = {...ACC.me, own: a.own, hosts: a.hosts, pools, pool_member: pools.length > 0};
          for (const f of [...document.getElementById("frames").children]) {
            if (f.dataset.p && !a.own.includes(f.dataset.p)) f.remove();
          }
          const cur = route();
          if (cur.kind === "p" && !a.own.includes(cur.id)) return nav("#/");
        }
      }
      syncColabFromSnap();
      syncAvatarFromSnap();
      if (FKEEP) { if (D.generated < FKEEP.t) D.fleet = FKEEP.fleet; else FKEEP = null; }
    }
  } catch (e) { OFFLINE = pollNet(e, poll); }
  mePushRefreshIfDue();
  if (unchanged) {
    if (OFFLINE !== was || PENDING) render(false);
    return;
  }
  if (D.generated !== gen || JSON.stringify(D.archived) !== archived || JSON.stringify(D.my_colab ?? null) !== myColab || JSON.stringify(D.avatars ?? null) !== avatars || OFFLINE !== was || ME !== me || PENDING) render(false);     // PENDING：上一次被挡住没画（选区放久了也照画，见 editing）
}
// fresh：刚改了配置或状态（保活守护、共享盘归属、预备续租），跳过两次立即采集的最短间隔，免得拿回改之前的快照
async function collectNow(fresh = false) {
  if (!canWrite()) {
    if (canWrite(FRAME)) frameWin()?.collectNow?.();
    if (fresh) await poll();
    return;
  }
  BUSY = true; render(false);
  // 在项目页上：工作台与项目各自完成后立即更新，不互相死等（#519）
  try { frameWin()?.collectNow?.(); } catch (e) {}
  try {
    const wait = () => { OFFLINE = netText("poll"); render(false); };           // 立即采集做两遍也没事：连不上自动重试，等的时候顶栏说一句
    const r = await postJSON(fresh ? "collect?fresh=1" : "collect", {}, {retry: true, timeoutMs: 50000, onWait: wait});
    if (r.status === 504) {
      const j = await r.json().catch(() => ({}));
      OFFLINE = j.error || "后台仍在采集，页面将自动刷新";
    } else if (!r.ok) {
      throw new Error("HTTP " + r.status);
    } else {
      D = await r.json(); OFFLINE = null; etagClear("overview.json");
      OCC_FULL.errGen = null; DISK_DET.errGen = null;
      for (const v of Object.values(HSER)) v.errGen = null;
      syncColabFromSnap();
      syncAvatarFromSnap();
    }
  } catch (e) { OFFLINE = e?.timeout ? e.message : "立即采集失败：" + (e.message || e); }
  BUSY = false; render(false);
}
if (history.state?.bg) BG = parsePage(history.state.bg);
RHASH = location.hash; render(true);
if (LIVE && fops().op?.active) pollOps();
if (LIVE && D.fleet?.ops?.op?.active) pollOps();                                  // 平台操作途中刷新了页面：接着看进度
if (LIVE) visPoll(poll, 15000);
else setTimeout(() => location.reload(), 60000);
let LAST_VP = homeViewportKind();
window.addEventListener("resize", () => {
  if (HTIP) helpTipPlace();
  syncTopHeight(); frameFit(); tlResize();
  const vp = homeViewportKind();
  if (vp !== LAST_VP) { LAST_VP = vp; if (route().kind === "home") render(false); }
});     // 时间线随窗口宽度每帧跟着画（#650）；跨过窄屏断点时项目页 iframe 定不定高与总览端形态默认折叠跟着变（#660、#789）
document.addEventListener("scroll", e => { if (HTIP && e.target?.id !== "htip" && !e.target?.closest?.("#htip")) helpTipClose(); }, true);
document.addEventListener("toggle", e => { if (e.target?.matches?.("details.help-deep")) helpDeepOnToggle(e.target); }, true);
let vvF = 0; const vvFit = () => { if (!vvF) vvF = requestAnimationFrame(() => { vvF = 0; fitPops(); }); };    // 软键盘弹出、收起：贴底的弹窗跟着让（scroll 很密，一帧量一次）
window.visualViewport?.addEventListener("resize", vvFit);
window.visualViewport?.addEventListener("scroll", vvFit);
