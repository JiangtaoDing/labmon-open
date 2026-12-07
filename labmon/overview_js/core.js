const LANOFF = () => D.lan?.ok === false;          // 本机不在内网（看板连不上平台与任何一台服务器）
const g1 = x => x == null ? "—" : (+x).toFixed(1);
const mb2g = x => x == null ? "—" : (x / 1024).toFixed(1);
// 任务用量（核、GiB）：大于 0 但不到 0.1 的写「<0.1」，不写成「0.0」让人读成没在用（#695）；返回纯文字，拼进 HTML 时过 esc
const g1s = x => x != null && x > 0 && x < 0.1 ? "<0.1" : g1(x);
const mb2gs = x => g1s(x == null ? null : x / 1024);
const pct = (a, b) => b ? Math.round(100 * a / b) : null;
const color = p => D.colors[p] || "var(--muted)";
const jobsOf = h => h?.status ? [...(h.status.running || []).map(j => ({...j, src: "worker"})), ...(h.status.external || []).map(j => ({...j, src: "gpu_queue"}))] : [];

/* ---------- 路由：#/、#/hosts[/<选项卡>]、#/pool、#/disk、#/people、#/log[?筛选]、#/host/<id>、#/p/<id>、#/me（我的账号）；
   全站右侧抽屉（#/hosts/scm/*、#/people/<名字>、#/host-drw/*、#/ext/*、#/colab、#/pool/new|edit/*、#/archived、#/p/<id>/manage、#/help/*）统一在当前底页上就地叠加，
   直达书签无底页时优雅回退到各抽屉默认底页 ---------- */
let BG = null;              // 当前底页路由（不含 drw）：打开抽屉时保留原背景页与滚动位置，直达抽屉书签时为 null
function baseRoute(r) {
  if (!r) return null;
  const o = {kind: r.kind};
  if (r.id) o.id = r.id;
  if (r.tab) o.tab = r.tab;
  if (r.f) o.f = {...r.f};
  return o;
}
function pageHref(r) {
  if (!r || r.kind === "home") return "#/";
  if (r.kind === "hosts") return !r.tab || r.tab === "all" ? "#/hosts" : "#/hosts/" + encodeURIComponent(r.tab);
  if (r.kind === "host") return "#/host/" + encodeURIComponent(r.id);
  if (r.kind === "p") return "#/p/" + encodeURIComponent(r.id);
  if (r.kind === "pool") return "#/pool";
  if (r.kind === "disk") return "#/disk";
  if (r.kind === "people") return "#/people";
  if (r.kind === "me") return !r.tab || r.tab === "overview" ? "#/me" : "#/me/" + encodeURIComponent(r.tab);
  if (r.kind === "log") {
    const q = new URLSearchParams(r.f || {}).toString();
    return q ? "#/log?" + q : "#/log";
  }
  return "#/";
}
function parseDrw(h) {
  const dec = decodeURIComponent;
  let d = h.match(/^#\/p\/([^/]+)\/manage$/);
  if (d) return {drw: {k: "proj", id: dec(d[1])}, fallback: {kind: "p", id: dec(d[1])}, pin: true};
  if (h === "#/archived") return {drw: {k: "arch", id: ""}, fallback: {kind: "home"}};
  if (h === "#/project/new") return {drw: {k: "newproj", id: ""}, fallback: {kind: "home"}};
  if (h === "#/home/custom") return {drw: {k: "homecust", id: ""}, fallback: {kind: "home"}, pin: true};
  if (h === "#/colab") return {drw: {k: "colab", id: ""}, fallback: {kind: "home"}};
  if ((d = h.match(/^#\/help(?:\/([a-z0-9_-]+))?$/))) return {drw: {k: "help", id: d[1] || ""}, fallback: {kind: "home"}};
  if ((d = h.match(/^#\/host-drw\/([^/]+)$/))) {
    const id = dec(d[1]), host = typeof D !== "undefined" ? (D?.hosts || []).find(x => x.id === id) : null;
    const fb = host?.pool_id ? {kind: "pool"}
      : host && isEphemeralHost(host) ? {kind: "hosts", tab: "colab"}
      : host && isLocalDiskHost(host) ? {kind: "hosts", tab: "custom"}
      : {kind: "hosts"};
    return {drw: {k: "host", id}, fallback: fb};
  }
  if ((d = h.match(/^#\/ext\/share\/([^/]+)$/))) return {drw: {k: "ext", id: dec(d[1]), mode: "share"}, fallback: {kind: "home"}};
  if ((d = h.match(/^#\/ext\/edit\/([^/]+)$/))) return {drw: {k: "ext", id: dec(d[1])}, fallback: {kind: "home"}};
  if ((d = h.match(/^#\/ext\/([^/]+)$/))) return {drw: {k: "ext", id: d[1] === "new" ? "" : dec(d[1])}, fallback: {kind: "home"}};
  if (h === "#/pool/new") return {drw: {k: "pool", id: ""}, fallback: {kind: "pool"}};
  if ((d = h.match(/^#\/pool\/edit\/([^/]+)$/))) return {drw: {k: "pool", id: dec(d[1])}, fallback: {kind: "pool"}};
  if (h === "#/hosts/scm/auto") return {drw: {k: "auto", id: ""}, fallback: {kind: "hosts", tab: "scm"}};
  if ((d = h.match(/^#\/hosts\/scm\/renew(?:\/(.+))?$/))) return {drw: {k: "renew", id: d[1] ? dec(d[1]) : ""}, fallback: {kind: "hosts", tab: "scm"}};
  if ((d = h.match(/^#\/hosts\/scm\/srv\/(.+)$/))) return {drw: {k: "srv", id: dec(d[1])}, fallback: {kind: "hosts", tab: "scm"}};
  if ((d = h.match(/^#\/hosts\/scm\/new\/(.+)$/))) return {drw: {k: "new", id: dec(d[1])}, fallback: {kind: "hosts", tab: "scm"}};
  if ((d = h.match(/^#\/people\/([^/]+)(?:\/(account))?$/))) return {drw: {k: "person", id: dec(d[1]), section: d[2]}, fallback: {kind: "people"}};
  return null;
}
function parsePage(h) {
  const dec = decodeURIComponent;
  if (h === "#/pool") return {kind: "pool"};
  if (h === "#/disk") return {kind: "disk"};
  if (h === "#/people") return {kind: "people"};
  const hs = h.match(/^#\/hosts(?:\/(scm|custom|colab))?$/);
  if (hs) return {kind: "hosts", tab: hs[1] || "all"};
  const account = h.match(/^#\/me(?:\/(security|tokens|push))?$/);
  if (account) {
    const raw = account[1] || "overview";
    return raw === "tokens" ? {kind: "me", tab: "security", openTokens: true} : {kind: "me", tab: raw};
  }
  const user = h.match(/^#\/admin\/users(?:\/([^/]+)(?:\/(usage))?)?$/);
  if (user) return {kind: "people", oldAccount: user[1] ? dec(user[1]) : "", oldUsage: Boolean(user[2])};
  const m = h.match(/^#\/(host|p)\/(.+)$/);
  if (m) return {kind: m[1], id: dec(m[2])};
  const d = h.match(/^#\/log(?:\?(.*))?$/);
  if (d) return {kind: "log", f: Object.fromEntries(new URLSearchParams(d[1] || ""))};
  return {kind: "home"};
}
function route(h = location.hash, bg = BG) {
  const dr = parseDrw(h);
  if (dr) return {...(!dr.pin && bg ? bg : dr.fallback), drw: dr.drw};
  return parsePage(h);
}
// 换地址只走 nav。地址总写全（刷新、发链接照样打开），记不记历史看怎么来的，返回键回到“上一页”：
//   同一页里换视图（选项卡、记录的筛选与搜索、抽屉）替换当前这条；
//   侧栏、底栏、「更多」换栏目先退回第一层再换，历史里最多是「总览 → 这一栏」，点总览就退回总览那一条；
//   正文里点进去（项目行、记录行、页面间链接）记一条，返回时滚回离开时的位置；主机卡片统一就地打开右侧详情抽屉（同底页替换地址）。
// history.state：d 是这条在第几层（打开看板的那条是 0），b 是第 0 层是不是总览，y 是离开时的滚动位置，bg 是抽屉叠加的底页地址
let RKEY = "", RHASH = null, NAVTO = null;            // RHASH：正显示的地址；NAVTO：退回第一层后要换成的地址
const rkey = r => pageHref(r);
const samePage = (a, b) => a.kind === b.kind && (a.id || "") === (b.id || "");
const withBg = (st, r) => {
  const o = {...st};
  if (r.drw) o.bg = pageHref(r); else delete o.bg;
  return o;
};
// 页面的竖向滚动容器：宽屏 #main 定高、自己滚；窄屏（CSS 断点里 #main 不限高）滚的是窗口。换页滚回顶上、返回时滚回离开时的位置、项目页 iframe 定不定高都看它（#660）
function pageScroller() {
  const m = document.getElementById("main");
  return getComputedStyle(m).overflowY === "visible" ? document.scrollingElement || document.documentElement : m;
}
function onRoute() {                                  // 只开关抽屉（页面与选项卡不变）时不滚回顶上
  if (location.hash === RHASH) return;
  RHASH = location.hash;
  if (typeof helpTipClose === "function") helpTipClose();
  if (POP?.route && POP.route !== RHASH) popClose();
  const r = route(), keep = rkey(r) === RKEY, y = history.state?.y;
  render(keep ? "keep" : true);
  if (!keep && y) pageScroller().scrollTop = y;
}
// 抽屉返回栈（#769）：从抽屉 A 跳去抽屉 B（含抽屉内链接、#htip 微提示跳帮助）自动压栈；帮助抽屉内切页签保持来路；关闭抽屉、从顶层导航或主页面打开时清栈
let DSTACK = [];
function nav(href, bar = false, {back = false} = {}) {  // bar：从侧栏、底栏、「更多」点的；back：点抽屉返回按钮弹栈
  const st = history.state || {}, d = st.d || 0, a = route(), b = route(href);
  if (!back) {
    if (!b.drw || bar || !a.drw) {
      DSTACK = [];
    } else if (!(a.drw.k === "help" && b.drw.k === "help")) {
      const curHash = location.hash;
      if (curHash && curHash !== href) {
        const i = DSTACK.indexOf(href);
        if (i >= 0) DSTACK.length = i;
        else if (DSTACK[DSTACK.length - 1] !== curHash) DSTACK.push(curHash);
      }
    }
  }
  if (samePage(a, b)) { history.replaceState(withBg(st, b), "", href); return onRoute(); }
  const base = d ? st.b : a.kind === "home", lv = base && b.kind !== "home" ? 1 : 0;
  history.replaceState({...st, y: pageScroller().scrollTop}, "");
  if (!bar) history.pushState(withBg({d: d + 1, b: base}, b), "", href);
  else if (d > lv) { NAVTO = href; return history.go(lv - d); }
  else if (d === lv) history.replaceState(withBg({d, b: base}, b), "", href);
  else history.pushState(withBg({d: 1, b: true}, b), "", href);
  onRoute();
}
addEventListener("popstate", () => {
  const st = history.state || {}, h = NAVTO;
  NAVTO = null;
  if (h && h !== location.hash) history.replaceState(withBg({d: st.d, b: st.b}, route(h)), "", h);
  const cur = history.state || {};
  if (parseDrw(location.hash)) {
    BG = cur.bg ? parsePage(cur.bg) : null;
    if (DSTACK[DSTACK.length - 1] === location.hash) DSTACK.pop();
  } else {
    DSTACK = [];
  }
  onRoute();
});
addEventListener("hashchange", onRoute);              // 地址栏里改的
function closeDrw() {
  const r = route();
  if (r.drw) nav(pageHref(r));
}
function stepDrw(dir) {
  const d = route().drw;
  if (!d || !["host", "srv", "person"].includes(d.k) || d.id === "+") return;
  const ids = d.k === "host" ? hostOrder() : d.k === "srv" ? srvOrder() : peopleOrder(), k = ids.indexOf(d.id);
  if (k >= 0 && ids.length > 1) nav(DH[d.k](ids[(k + dir + ids.length) % ids.length]));
}

const isOtherJob = j => !!(j?.other || !j?.project);
function projCell(j, {title = false} = {}) {
  if (isOtherJob(j)) return `<span class="nw"><span class="dot" style="background:var(--faint)"></span> <span class="mut">他人占用</span></span>`;
  const lbl = title ? pname(j.project) : j.project;
  const ht = title && lbl !== j.project ? " " + tip(j.project) : "";
  const name = visibleProject(j.link) ? `<a href="#/p/${encodeURIComponent(j.link)}"${ht}>${esc(lbl)}</a>` : ht ? `<span${ht}>${esc(lbl)}</span>` : esc(lbl);
  return `<span class="nw"><span class="dot" style="background:${color(j.project)}"></span> ${name}</span>`;
}

// 一台主机的告警（页面上现算，不进 labmon wait）：[{to, msg}]，to 给谁看同项目告警（#142，common.js 的 forUser、forAgent、alertBox）。
// 依赖等不来、因 CPU 被挡是实验会话的事（项目告警 dep:、cpu: 已送到会话），只折在主机页「给实验会话的提示」里；其余要用户看。
// 借来的约定挡住两边都要：这里写给用户的那句（borrow.late_say），会话的那份在项目告警 host_cut 里
// 独立主机本地工作盘告警状态唯一判定（#114、#775）：alertsOf、hostsCustomTab 摘要条与 hostCard 共用
function workDiskAlertState(h) {
  const dg = h?.status?.disk_gate?.on ? h.status.disk_gate : h?.work_disk?.disk_gate, wd = h?.work_disk;
  if (dg?.on) return {kind: "gate", level: "bad", dg, msg: `${h.label}：${dg.why || "本地工作盘空间不足，已暂停放行新任务"}`};
  if (wd?.low) return {kind: "low", level: "bad", wd, msg: `${h.label}：本地工作盘 ${wd.root} 剩 ${GB(wd.free)} GiB（低于预警线 ${wd.warn_gb} GiB）`};
  if (wd?.quota_warn) return {kind: "quota", level: "warn", wd, msg: `${h.label}：本地工作盘 ${wd.root} 已用 ${GB(wd.work_b)} GiB，接近软配额 ${wd.quota_gb} GiB`};
  return null;
}
function alertsOf(h) {
  const out = [], add = (to, msg, kind = "") => out.push(kind ? {to, msg, kind} : {to, msg});
  if (isEphemeralHost(h)) return out;            // 主机里的临时实例都在线；意外掉线的提示随刚结束的记录出（endedAlerts，#677）
  const hl = h.health || {};
  if (hl.state === "lan") {}                     // 本机不在内网：不是这台的问题，页顶统一说
  else if (hl.state === "renew" || (h.error && hostOpLabel(h))) {}  // 在途平台操作期间连不上是预期的，不报掉线或连不上告警（#562）
  else if (hl.state === "down") add("user", `${h.label}：掉线 ${dur(D.generated - hl.since)}。${hl.why}`);
  else if (h.error) add("user", `${h.label}：连不上（${h.error}），持续 3 分钟才算掉线`);
  else if (h.status_error) add("user", `${h.label}：连得上，但 worker 的状态文件读不出（${h.status_error}），下一轮通常就好`);
  else if (h.worker_slow) add("user", `${h.label}：worker 在，但这一轮${h.status ? `已 ${dur(h.age)}` : "还"}没写完状态（看板不替换它；一直不动就看 worker.log 末尾各阶段的耗时）`);
  else if (!h.status) add("user", `${h.label}：没有 worker 状态（${LIVE && ME && !ME.admin ? "等待管理员部署或拉起" : "尚未部署或未拉起"}）`);
  else if (!h.worker_up) add("user", `${h.label}：worker 已 ${dur(h.age)}没更新状态（容器可能已重启，${LIVE && ME && !ME.admin ? "请联系管理员拉起" : "请重新拉起"}）`);
  const m = h.status?.info?.mem;
  if (m && m.limit && m.anon / m.limit >= 0.9) add("user", `${h.label}：收不回的内存 ${g1(m.anon)} / ${g1(m.limit)} GiB，超过 90%${h.status?.gate?.on ? "，已停止放行" : ""}`);
  const wda = workDiskAlertState(h);
  if (wda) add("both", wda.msg);
  for (const w of missW(h)) {
    if (!w.project || !LIVE || !ME?.admin || D.projects.some(p => p.id === w.project)) add("user", `${h.label}：${w.name} ${w.why}`);
  }
  for (const w of (h.status?.waiting || []).filter(w => !w.other && w.dep && w.dep !== "wait")) add("agent", `${h.label}：${pname(w.project)} 的 ${w.name} ${w.why}`);
  for (const w of (h.status?.waiting || []).filter(w => !w.other && w.cpu_wait)) add("agent", `${h.label}：${pname(w.project)} 的 ${w.name} 因 CPU 被挡 ${dur(w.cpu_wait)}：${w.why}`);
  for (const w of h.borrow?.late || []) add("both", `${h.label}：${pname(w.project)} 的 ${laneName(laneOf(h, w), [h])} 还有 ${w.n} 个任务不会在这台放行：${w.why}；${h.borrow.late_say}`);   // borrow.late_jobs、late_say
  const th = h.status?.throttle;
  if (th?.alert && (th.over?.length || th.other >= 1)) add("both", thrText(h));   // CPU 持续被配额限流且有超核任务或外部抢核（worker 判的，#39、#221）
  const kf = h.status?.kafight;            // worker 记的：要卡时停了的保活又被拉起来（近 1 小时）
  if (kf) add("user", `${h.label}：GPU 保活在任务运行中被拉起 ${kf.n} 次（1 小时内，最近 ${tsNear(kf.t)}），已停；${kf.who}`);
  const ks = h.status?.keepalive?.stuck;   // worker 判的：要卡时停保活一直没停成（#102），任务和它同卡分算力
  if (ks) add("user", `${h.label}：GPU 保活停不下来（${ks.why}，${tsNear(ks.t0)} 起 ${ks.n} 次），任务和它同卡分算力、少了它占的显存；${h.borrow ? `请 ${h.borrow.holder || "对方"} 停掉它或查 ka.sh` : "请查 ka.sh"}`);
  if (h.renew?.state === "ready") add("user", `${h.label}：可以续租了（${h.renew.why}），${srvById(h.id) ? "到主机页点「续租」" : "请到平台手动续租（未配置组内服务器管理）"}`, "lease");
  else if (leaseSoon(h.lease_end)) add("user", `${h.label}：${leaseText(h)}（${ts(h.lease_end)} 到期）${h.renew ? "，已预备续租：" + h.renew.why : h.platform_kind === "other" ? "，请在外平台手动续租或提前迁移任务" : h.platform ? "，到主机页点「预备续租」" : "，找个任务间隙在平台续租"}`, "lease");
  const sBlock = h.stopped_blocks != null ? !!h.stopped_blocks : !!h.stopped;
  if (h.auto && !h.error && !h.status_error && !h.lan_off && h.status && !h.worker_up && !h.worker_slow && !sBlock) add("user", `${h.label}：worker 不在，看板会自动拉起（10 分钟内一次）`);
  else if (h.auto && !h.error && !h.lan_off && !h.worker_up && sBlock) add("user", `${h.label}：worker 已手动停用（${String(h.stopped || "").replace(/^manual:/, "")}），不会自动拉起`);
  return out;
}
const allAlerts = () => [...D.hosts.flatMap(h => forUser(alertsOf(h))), ...forUser(endedAlerts())];
// CPU 被配额限流（worker 写的 throttle，#39；门槛只在 worker 的 thr_step、cpu_over，页面只读）：告警的那句、主机表与资源卡上限流比例的颜色与悬停
const thrOver = th => th.over.map(o => `${pname(o.project)} 的 ${o.name} 实测 ${g1(o.cores)} 核（给 ${o.give} 核）`).join("、");
function thrText(h) {
  const th = h.status.throttle;
  return `${h.label}：容器 CPU 被配额限流${th.thr != null ? ` ${g1(th.thr)}%` : ""}（已持续 ${dur(th.for)}），`
    + (th.over?.length ? `超核的任务：${thrOver(th)}，线程数、进程数按 $LABMON_CPUS 设就不再抢核` : `labmon 之外的进程占 ${g1(th.other)} 核`);
}
// 限流比例的小字：限流中琥珀、持续满（告警）标红；悬停写口径与超核的任务
function thrTag(h, cls = "sm") {
  const thr = h.status?.info?.press?.thr, th = h.status?.throttle;
  if (thr == null) return "";
  const t = `近 1 分钟里 CPU 被配额限流的周期比例（cgroup cpu.stat）${th ? `\n${th.alert ? "持续" : "已"}限流 ${dur(th.for)}${th.over.length ? `\n超核：${thrOver(th)}` : ""}` : ""}\n只记录，准入不看`;
  return `<span class="${cls}${th ? "" : " mut"}" style="${th ? `color:var(${th.alert ? "--bad" : "--warn"})` : ""}" ${tip(t)}>限流 ${g1(thr)}%</span>`;
}        // 给用户的（总览红框与告警数）

// worker 没在写状态时的短词（#599）：进程在、只是这一轮慢（overview.worker_slow）写「worker 慢」，其余「worker 不在」
const wkDownWord = h => h?.worker_slow ? "worker 慢" : "worker 不在";
// 租期格式化唯一实现已上移至 common.js（leaseLeft / leaseSoon / leaseRem / leaseText / leaseHtml），与 expiryOf / expiryHtml 共用（#690 U3a / #723）
function hostDot(h) {
  const st = hostState(h, D?.generated);
  if (isEphemeralHost(h)) return st.dot;
  const o = renewOp(h.id);
  if (h.lan_off) return "var(--faint)";
  if (o?.error) return "var(--bad)";
  if (o?.active) return "var(--warn)";
  if (st.code === "down" || st.code === "prep" || st.code === "draining") return st.dot;
  return forUser(alertsOf(h)).length ? "var(--warn)" : st.dot;
}

/* ---------- 左侧导航与顶栏 ---------- */
const ST = mkStore("labmon:");           // 本机存的设置（common.js 的 mkStore）：折叠、展开、时间线视图、小曲线的时段
const nOf = (n, unit = "条") => n ? `${n} ${unit}` : "无";
const short = s => { s = String(s).replace(/（.*?）|\(.*?\)/g, "").trim(); return s.length > 5 ? s.slice(0, 4) + "…" : s; };
// 线条图标（Tabler Icons，MIT），内嵌以便离线显示
const ICONS = {
  dash: '<path d="M5 4h4a1 1 0 0 1 1 1v6a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V5a1 1 0 0 1 1-1M5 16h4a1 1 0 0 1 1 1v2a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1v-2a1 1 0 0 1 1-1M15 12h4a1 1 0 0 1 1 1v6a1 1 0 0 1-1 1h-4a1 1 0 0 1-1-1v-6a1 1 0 0 1 1-1M15 4h4a1 1 0 0 1 1 1v2a1 1 0 0 1-1 1h-4a1 1 0 0 1-1-1V5a1 1 0 0 1 1-1"/>',
  server: '<path d="M6 4h12a3 3 0 0 1 3 3v2a3 3 0 0 1-3 3H6a3 3 0 0 1-3-3V7a3 3 0 0 1 3-3M6 12h12a3 3 0 0 1 3 3v2a3 3 0 0 1-3 3H6a3 3 0 0 1-3-3v-2a3 3 0 0 1 3-3M7 8v.01M7 16v.01"/>',
  chev: '<path d="M6 9l6 6 6-6"/>',
  chevl: '<path d="M15 6l-6 6 6 6"/>',
  chevr: '<path d="M9 6l6 6-6 6"/>',
  collapse: '<path d="M6 4h12a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2M9 4v16M15 10l-2 2 2 2"/>',
  expand: '<path d="M6 4h12a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2M9 4v16M14 10l2 2-2 2"/>',
  clock: '<path d="M3 12a9 9 0 1 0 18 0a9 9 0 0 0-18 0M12 7v5l3 3"/>',
  db: '<path d="M4 6a8 3 0 1 0 16 0a8 3 0 1 0-16 0M4 6v6a8 3 0 0 0 16 0V6M4 12v6a8 3 0 0 0 16 0v-6"/>',
  hourglass: '<path d="M6.5 7h11M6.5 17h11M6 20v-2a6 6 0 1 1 12 0v2a1 1 0 0 1-1 1H7a1 1 0 0 1-1-1zM6 4v2a6 6 0 1 0 12 0V4a1 1 0 0 0-1-1H7a1 1 0 0 0-1 1z"/>',
  renew: '<path d="M20 11A8.1 8.1 0 0 0 4.5 9M4 5v4h4M4 13a8.1 8.1 0 0 0 15.5 2m.5 4v-4h-4"/>',
  x: '<path d="M18 6L6 18M6 6l12 12"/>',
  undo: '<path d="M9 14l-4-4 4-4M5 10h11a4 4 0 1 1 0 8h-1"/>',
  play: '<path d="M7 4v16l13-8z"/>',
  pause: '<path d="M8 5v14M16 5v14"/>',
  stop: '<path d="M5 7a2 2 0 0 1 2-2h10a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2z"/>',
  flag: '<path d="M5 5a5 5 0 0 1 7 0a5 5 0 0 0 7 0v9a5 5 0 0 1-7 0a5 5 0 0 0-7 0V5M5 21v-7"/>',
  pencil: '<path d="M4 20h4L18.5 9.5a2.828 2.828 0 1 0-4-4L4 16v4M13.5 6.5l4 4"/>',
  power: '<path d="M7 6a7.75 7.75 0 1 0 10 0M12 4v8"/>',
  zap: '<path d="M13 3v7h6l-8 11v-7H5l8-11"/>',
  users: '<path d="M5 7a4 4 0 1 0 8 0a4 4 0 1 0-8 0M3 21v-2a4 4 0 0 1 4-4h4a4 4 0 0 1 4 4v2M16 3.13a4 4 0 0 1 0 7.75M21 21v-2a4 4 0 0 0-3-3.85"/>',
  gear: '<path d="M10.325 4.317c.426-1.756 2.924-1.756 3.35 0a1.724 1.724 0 0 0 2.573 1.066c1.543-.94 3.31.826 2.37 2.37a1.724 1.724 0 0 0 1.065 2.572c1.756.426 1.756 2.924 0 3.35a1.724 1.724 0 0 0-1.066 2.573c.94 1.543-.826 3.31-2.37 2.37a1.724 1.724 0 0 0-2.572 1.065c-.426 1.756-2.924 1.756-3.35 0a1.724 1.724 0 0 0-2.573-1.066c-1.543.94-3.31-.826-2.37-2.37a1.724 1.724 0 0 0-1.065-2.572c-1.756-.426-1.756-2.924 0-3.35a1.724 1.724 0 0 0 1.066-2.573c-.94-1.543.826-3.31 2.37-2.37c1 .608 2.296.07 2.572-1.065zM9 12a3 3 0 1 0 6 0a3 3 0 0 0-6 0"/>',
  shield: '<path d="M12 3a12 12 0 0 0 8.5 3a12 12 0 0 1-8.5 15a12 12 0 0 1-8.5-15a12 12 0 0 0 8.5-3"/>',
  archive: '<path d="M4 4h16a1 1 0 0 1 1 1v2a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1V5a1 1 0 0 1 1-1M5 8v10a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8M10 12h4"/>',
  shieldck: '<path d="M12 3a12 12 0 0 0 8.5 3a12 12 0 0 1-8.5 15a12 12 0 0 1-8.5-15a12 12 0 0 0 8.5-3M9 12l2 2 4-4"/>',
  user: '<path d="M8 7a4 4 0 1 0 8 0a4 4 0 0 0-8 0M6 21v-2a4 4 0 0 1 4-4h4a4 4 0 0 1 4 4v2"/>',
  dots: '<path d="M4 12a1 1 0 1 0 2 0a1 1 0 1 0-2 0M11 12a1 1 0 1 0 2 0a1 1 0 1 0-2 0M18 12a1 1 0 1 0 2 0a1 1 0 1 0-2 0"/>',
  wifi: '<path d="M12 18h.01M9.17 15.17a4 4 0 0 1 5.66 0M6.34 12.34a8 8 0 0 1 11.32 0M3.52 9.52c4.68-4.69 12.28-4.69 16.96 0"/>',
  list: '<path d="M9 6h11M9 12h11M9 18h11M5 6v.01M5 12v.01M5 18v.01"/>',
  search: '<path d="M3 10a7 7 0 1 0 14 0a7 7 0 1 0-14 0M21 21l-6-6"/>',
  lock: '<path d="M5 13a2 2 0 0 1 2-2h10a2 2 0 0 1 2 2v6a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2zM11 16a1 1 0 1 0 2 0a1 1 0 1 0-2 0M8 11V7a4 4 0 1 1 8 0v4"/>',
  cloud: '<path d="M6.66 18.6C4.1 18.6 2 16.6 2 14.1c0-2.4 2.1-4.4 4.66-4.4.4-1.92 1.86-3.48 3.84-4.1 1.97-.62 4.15-.2 5.7 1.1 1.55 1.3 2.24 3.25 1.8 5.13h1c1.93 0 3.5 1.57 3.5 3.5s-1.57 3.5-3.5 3.5H6.66z"/>',
  plus: '<path d="M12 5v14M5 12h14"/>',
  help: '<path d="M3 12a9 9 0 1 0 18 0a9 9 0 1 0-18 0M12 17v.01M12 13.5a1.5 1.5 0 0 1 1-1.5a2.6 2.6 0 1 0-3-4"/>',
  sliders: '<path d="M14 6m-2 0a2 2 0 1 0 4 0a2 2 0 1 0-4 0M4 6h8M16 6h4M8 12m-2 0a2 2 0 1 0 4 0a2 2 0 1 0-4 0M4 12h2M10 12h10M17 18m-2 0a2 2 0 1 0 4 0a2 2 0 1 0-4 0M4 18h11M19 18h1"/>',
  star: '<path d="M12 17.75l-6.172 3.245l1.179-6.873l-5-4.867l6.9-1l3.086-6.253l3.086 6.253l6.9 1l-5 4.867l1.179 6.873z"/>',
  starf: '<path d="M12 17.75l-6.172 3.245l1.179-6.873l-5-4.867l6.9-1l3.086-6.253l3.086 6.253l6.9 1l-5 4.867l1.179 6.873z" fill="currentColor"/>',
  bell: '<path d="M10 5a2 2 0 1 1 4 0a7 7 0 0 1 4 6v3a4 4 0 0 0 2 3H4a4 4 0 0 0 2-3v-3a7 7 0 0 1 4-6M9 17v1a3 3 0 0 0 6 0v-1"/>',
};
const icon = k => `<svg class="ico" viewBox="0 0 24 24" aria-hidden="true">${ICONS[k]}</svg>`;
// Logo：卡上三个任务占位，右上角的点是还能放
const LOGO = (n = 28) => `<svg width="${n}" height="${n}" viewBox="0 0 32 32" aria-hidden="true"><rect width="32" height="32" rx="7" fill="#378ADD"/><rect x="7" y="15" width="4.5" height="10" rx="1.5" fill="#fff"/><rect x="13.75" y="10" width="4.5" height="15" rx="1.5" fill="#fff"/><rect x="20.5" y="18" width="4.5" height="7" rx="1.5" fill="#fff" opacity=".55"/><circle cx="22.75" cy="10" r="2.6" fill="#5DCAA5"/></svg>`;
// 项目缩写：多段名取各段首字母，否则取前 3 个字符
const abbr = p => { const ps = String(p).split(/[-_\s]+/).filter(Boolean); return (ps.length > 1 ? ps.map(x => x[0]).join("") : ps[0] || "?").slice(0, 3).toUpperCase(); };
// 人名缩写（#15）：末尾带数字的取首字母 + 数字（PERSON3 → P3），多段名取各段首字母，否则取前两个字（PERSON 与 PERSON3 不再都是 PER）
const pabbr = n => { const s = String(n || "?"), m = /^(.*?)[-_\s]*(\d+)$/.exec(s);
  if (m && m[1]) return (m[1][0] + m[2]).slice(0, 3).toUpperCase();
  const ps = s.split(/[-_\s.]+/).filter(Boolean); return (ps.length > 1 ? ps.map(x => x[0]).join("") : s).slice(0, 3 - (ps.length < 2)).toUpperCase(); };
// 人的自定义头像唯一解析与渲染辅助（#458、#487）：pfav（组内人员名）与 accAv（账号名）共用，显式区分命名空间并做大小写不敏感匹配
function _ciKey(obj, n) {
  if (!obj || !n) return null;
  if (Object.prototype.hasOwnProperty.call(obj, n)) return n;
  const low = String(n).toLowerCase();
  for (const k of Object.keys(obj)) if (k.toLowerCase() === low) return k;
  return null;
}
function avatarInfo(n, kind = "user") {
  if (!LIVE || !n) return null;
  const low = String(n).toLowerCase();
  if (kind === "person") {
    if (ME && ME.fleet_person && ME.fleet_person.toLowerCase() === low && "avatar_v" in ME)
      return ME.avatar_v ? {acct: ME.name, v: ME.avatar_v} : null;
    const pk = _ciKey(D.avatars?.people, n);
    const hit = pk ? D.avatars.people[pk] : null;
    return Array.isArray(hit) && hit[0] && hit[1] ? {acct: hit[0], v: hit[1]} : null;
  }
  if (ME && ME.name && ME.name.toLowerCase() === low && "avatar_v" in ME)
    return ME.avatar_v ? {acct: ME.name, v: ME.avatar_v} : null;
  const uk = _ciKey(D.avatars?.users, n);
  return uk && D.avatars.users[uk] ? {acct: uk, v: D.avatars.users[uk]} : null;
}
const avatarUrl = (acct, v) => `api/avatar/${encodeURIComponent(acct)}?v=${encodeURIComponent(v)}`;
function avatarInner(n, extra = "", kind = "user", verHint = null) {
  const info = avatarInfo(n, kind) || (LIVE && verHint && n ? {acct: n, v: verHint} : null), fb = pabbr(n);
  if (!info) return {has: false, html: `${esc(fb)}${extra}`};
  return {has: true, html: `<img class="av-img" src="${esc(avatarUrl(info.acct, info.v))}" alt="" loading="lazy" decoding="async" data-avfb="${esc(fb)}">${extra}`};
}
// 人的头像：有自定义头像用图片，否则缩写 + 共享盘上这人的配色（disk.py 经 config.pick_color 定的，与共享盘的图一致；没有的用主色）；extra 是角上的状态点
const pfav = (n, extra = "", cls = "fav") => {
  const c = D.disk?.colors?.[n], av = avatarInner(n, extra, "person");
  return `<span class="${cls}${av.has ? " has-av" : ""}"${c ? ` style="--pc:${esc(c)}"` : ""} aria-hidden="true">${av.html}</span>`;
};
const inkOn = hex => { const m = /^#(..)(..)(..)$/.exec(hex || ""); if (!m) return "#fff";
  const [r, g, b] = m.slice(1).map(x => parseInt(x, 16) / 255); return 0.299 * r + 0.587 * g + 0.114 * b > 0.62 ? "#1d2330" : "#fff"; };
// 标签页图标：有告警时右上角加红点，切到别的标签页也看得到
let ICON_N = -1;
function setIcon(n) {
  if ((n > 0) === (ICON_N > 0) && ICON_N >= 0) return;
  ICON_N = n;
  const svg = LOGO(32).replace("<svg", '<svg xmlns="http://www.w3.org/2000/svg"').replace(/ aria-hidden="true"/, "")
    .replace("</svg>", n > 0 ? '<circle cx="26" cy="6" r="6" fill="#E24B4A" stroke="#fff" stroke-width="1.5"/></svg>' : "</svg>");
  document.getElementById("favicon").href = "data:image/svg+xml," + encodeURIComponent(svg);
}
// 导航（宽屏的侧栏、窄屏的底栏与「更多」面板同用这一份，#775）：
// 顶层核心区：总览（#/）、主机（#/hosts）、算力池（#/pool）、共享盘（#/disk，管理员与普通用户入口完全一致）；
// 折叠列表区：主机（末尾 + 接入主机）、项目（末尾 + 新项目）；底部管理区：人员与账号（#/people，仅管理员）、记录（#/log）；
// me 是「我的账号」（侧栏底部、「更多」顶部快捷栏；file:// 打开时没有）
// 每项 {href, ico, label, on, bad（告警数）, full（悬停全名）, ab（收起时的简写）, sub（「更多」里的一行说明）}
const canAddHost = () => !LIVE || !!(ME && (ME.admin ? canOps() : ME.write));
function addHostItem(r) {
  if (!canAddHost()) return [];
  return [{href: "#/ext/new", drw: "#/ext/new", ico: `<span class="hico">${icon("plus")}</span>`, label: "接入主机", ab: "接入",
    on: r.drw?.k === "ext" && !r.drw.id, cls: "nav-add",
    full: "接入主机：个人电脑或外部服务器", sub: "个人电脑 / 外部服务器"}];
}
function navModel(r) {
  const alN = allAlerts().length;
  const pAlN = projAlerts().length;
  const flOnlyN = D.fleet ? fleetAlerts(false, false).length : 0;
  const dkN = diskNotifyAlerts().length;
  const n = alN + flOnlyN + dkN + pAlN;
  const hal = h => forUser(alertsOf(h)).length;
  const selfView = LIVE && ME && !ME.admin;
  const hostsUp = (D.hosts || []).filter(h => h.worker_up).length, hostsTotal = (D.hosts || []).length;
  const hostsBad = alN + flOnlyN;
  const top = [
    {k: "home", href: "#/", ico: icon("dash"), label: "总览", on: r.kind === "home", bad: n, full: n ? `总览：${n} 条告警` : "总览"},
    {k: "hosts", href: "#/hosts", ico: icon("server"), label: "主机", ab: "主机", on: r.kind === "hosts", bad: hostsBad,
      full: hostsBad ? `主机：${hostsUp}/${hostsTotal} 台在线，${hostsBad} 条提醒` : `主机：${hostsUp}/${hostsTotal} 台在线`,
      sub: hostsTotal ? `${hostsUp}/${hostsTotal} 台在线` : "查看与接入主机"},
  ];
  if (D.pool?.pools?.length || D.pool?.error || (LIVE && ME?.admin)) {
    const ps = D.pool?.pools || [], pbad = D.pool?.error ? 1 : 0;
    const pPend = ps.reduce((a, p) => a + (p.queue?.backlog || 0), 0), pFree = ps.reduce((a, p) => a + (p.free_gpus || 0), 0), pGpus = ps.reduce((a, p) => a + (p.gpus || 0), 0);
    top.push({k: "pool", href: "#/pool", ico: icon("zap"), label: "算力池", ab: "算力池", on: r.kind === "pool", bad: pbad,
      full: D.pool?.error ? "算力池：配置有误" : ps.length ? `共有算力池 ${ps.length} 个：空 ${pFree}/${pGpus} 张卡，积压 ${pPend} 行` : "算力池：尚未配置共有型算力池",
      sub: D.pool?.error ? "配置有误" : ps.length ? `${ps.length} 个池 · 空 ${pFree}/${pGpus} 卡 · 积压 ${pPend} 行` : "尚未配置 · 点击管理"});
  }
  if (D.disk?.df || D.disk?.error) {
    const diskSubTxt = D.disk?.df ? `剩 ${GB(D.disk.df.free)} GiB` : "读取失败";
    top.push({k: "disk", href: "#/disk", ico: icon("db"), label: "共享盘", ab: "共享盘", on: r.kind === "disk", bad: dkN,
      full: dkN ? `共享盘（${diskSubTxt}，${dkN} 条提醒）` : `共享盘（${diskSubTxt}）`, sub: diskSubTxt});
  }
  const sidePoolIds = new Set(D.hosts.map(h => h.pool_id).filter(Boolean));
  const multiSidePool = sidePoolIds.size > 1;
  const secs = [
    {id: "host", name: "主机", ct: D.hosts.length, empty: "没有在用的主机", items: D.hosts.map(h => {
      const c = hostCaps(h), st = hostState(h, D?.generated), isBorrow = c.tenancy === "borrowed" || !!h.borrow;
      const borTag = isBorrow ? hostTags(h, {only: ["tenancy"], compact: true, now: D?.generated}) : "";
      const poolLbl = h.pool_id ? (h.pool_label || h.pool_id) : "";
      const poolTag = poolLbl ? `<span class="badge b-pool tag-sm nav-pool-tag" ${tip(`所属算力池：${poolLbl}`)}>${esc(multiSidePool ? poolLbl : "池")}</span>` : "";
      const borNote = h.borrow ? ` · 借自 ${h.borrow.holder || "?"}` : "";
      const poolNote = poolLbl ? ` · 算力池 ${poolLbl}` : "";
      const dh = DH.host(h.id);
      return {id: h.id, href: dh, drw: dh, on: (r.kind === "host" && r.id === h.id) || (r.drw?.k === "host" && r.drw.id === h.id),
        ico: `<span class="hico">${icon(c.link === "push" ? "cloud" : "server")}<span class="cdot" style="background:${hostDot(h)}"></span></span>`,
        label: h.label, tag: [borTag, poolTag].filter(Boolean).join(""), bad: hal(h), ab: short(h.label),
        full: `${h.label}（${st.label}${st.detail && st.detail !== st.label ? ` · ${st.detail}` : ""}）：运行 ${jobsOf(h).length}，等待 ${(h.status?.waiting || []).length}${poolNote}${borNote}${hal(h) ? `，${hal(h)} 条告警` : ""}`,
        sub: `${st.label}${poolNote}${borNote} · 运行 ${jobsOf(h).length} · 等待 ${(h.status?.waiting || []).length}`};
    }).concat(addHostItem(r))},
    {id: "proj", name: "项目", ct: D.projects.length, empty: "没有项目", items: D.projects.map(p => ({id: p.id, href: `#/p/${encodeURIComponent(p.id)}`, on: r.kind === "p" && r.id === p.id,
      ico: `<span class="av" style="background:${color(p.id)};color:${inkOn(D.colors[p.id])}">${esc(abbr(p.id))}</span>`, label: p.title || p.id, bad: p.alerts || 0,
      full: `${p.title || p.id}${p.alerts ? `：${p.alerts} 条告警` : ""}${p.no_work_since ? `（${NO_WORK}）` : ""}`,
      sub: p.no_work_since ? NO_WORK : p.generated ? `${ts(p.generated)} 更新` : ""})).concat(archItem(r), newProjItem(r))},
  ];
  const manageItems = [];
  if (!selfView) {
    const pplN = Object.keys(fops(false).people || {}).length;
    manageItems.push({k: "people", href: "#/people", ico: icon("users"), label: "人员与账号", ab: "人员",
      on: r.kind === "people", bad: 0,
      full: "人员与账号管理", sub: pplN ? `${pplN} 人` : "组内人员与账号"});
  }
  if (LIVE) {
    manageItems.push({k: "log", href: "#/log", ico: icon("clock"), label: "记录", ab: "记录",
      on: r.kind === "log", bad: 0,
      full: "记录：系统事件、平台操作、配置改动", sub: "系统事件"});
  }
  if (manageItems.length) secs.push({id: "manage", name: "管理", ct: "", sep: true, items: manageItems});
  const me = LIVE && ME ? {k: "me", href: "#/me", ico: accAv(ME.name, " nv"), label: ME.name, ab: "我", on: r.kind === "me", cls: "me",
    full: ME.admin ? `我的账号：${ME.name}（${ME.role_name}，从${ME.entry_name}来）` : `我的账号：${ME.name}（${ME.role_name}）`,
    sub: ME.admin ? `${ME.role_name} · ${ME.entry_name}` : ME.role_name} : null;
  return {top, secs, me, alN, flN: flOnlyN, dkN};
}
// 项目段末尾的「已归档 N 个」（有归档的项目时才有）：打开已归档的抽屉，在那里恢复（#97）
function archItem(r) {
  const A = D.archived || [];
  return A.length ? [{href: DH.arch(), on: r.drw?.k === "arch", ico: `<span class="hico">${icon("archive")}</span>`, label: `已归档 ${A.length} 个`, ab: "归档",
    full: `已归档：${A.map(e => e.title || e.id).join("、")}`, sub: A.map(e => e.title || e.id).join("、")}] : [];
}
// 常驻「新项目」入口权限与侧栏项（#690 U3b / Q16、#754）：点击打开 AI 登记项目轻量抽屉，不新增网页直建项目的后端写接口
const canNewProject = () => !LIVE || !!(ME && (ME.admin || ME.write));
function newProjItem(r) {
  if (!canNewProject()) return [];
  return [{href: "#/project/new", drw: "#/project/new", ico: `<span class="hico">${icon("plus")}</span>`, label: "新项目", ab: "新建",
    on: r.drw?.k === "newproj", cls: "nav-add",
    full: "新项目：复制提示词交给 AI 助手登记项目", sub: "复制提示词交给 AI 登记项目"}];
}
// 按算力池把主机分组（总览主机表、侧边栏主机区与总览时间线池筛选共用）：保持首次出现顺序；未入池主机归入「其他主机」
function groupHostsByPool(hosts) {
  const by = new Map(), out = [];
  for (const h of hosts) {
    const k = h.pool_id ? "p:" + h.pool_id : "";
    let g = by.get(k);
    if (!g) {
      g = {key: k, id: h.pool_id || "", label: h.pool_id ? (h.pool_label || h.pool_id) : "其他主机", pool: !!h.pool_id, hosts: []};
      by.set(k, g); out.push(g);
    }
    g.hosts.push(h);
  }
  return out;
}
function side(r, nm = navModel(r)) {
  const {top, secs, me} = nm, fold = ST.get("fold", {});
  const mini = document.body.classList.contains("mini");
  const sec = (id, name, n, body) => `<div class="nsec ${fold[id] ? "fold" : ""}" data-sec="${id}" role="button" tabindex="0"
    aria-expanded="${!fold[id]}">${icon("chev")}${name}<span class="ct">${n}</span></div><div class="grp">${body}</div>`;
  const item = x => `<a class="nav ${x.on ? "on" : ""}${x.cls ? " " + x.cls : ""}" href="${x.href}"${x.drw ? ` data-drw="${esc(x.drw)}"` : ""} ${mini ? tip(x.full || x.label) : ""}>
    ${x.ico}<span class="lbl">${esc(x.label)}</span>${x.tag ? `<span class="nav-tag">${x.tag}</span>` : ""}${x.ab ? `<span class="ab">${esc(x.ab)}</span>` : ""}${x.bad ? `<span class="ct bad">${x.bad}</span>` : ""}</a>`;
  // 侧边栏「主机」区统一平铺为一级列表（#756、#775）：复用 groupHostsByPool 让同池主机相邻在前、池外主机在后，组间用极淡 1px 分隔线轻微区隔，末尾保留轻量「+ 接入主机」
  const hostBody = g => {
    const tail = g.items.filter(x => !x.id), real = g.items.filter(x => x.id);
    const tailHtml = tail.map(item).join("");
    if (!real.length) return `<div class="nav" style="cursor:default;color:var(--side-mut)"><span class="lbl">${g.empty}</span></div>` + tailHtml;
    const rawGroups = groupHostsByPool(D.hosts);
    if (!rawGroups.some(pg => pg.pool)) return real.map(item).join("") + tailHtml;
    const groups = [...rawGroups.filter(pg => pg.pool), ...rawGroups.filter(pg => !pg.pool)];
    const byId = new Map(real.map(x => [x.id, x]));
    const chunks = groups.map(pg => pg.hosts.map(h => byId.get(h.id)).filter(Boolean).map(item).join("")).filter(Boolean);
    return chunks.join('<div class="nav-sep" role="separator"></div>') + tailHtml;
  };
  let s = `<div class="brand-bar"><a class="brand" href="#/" aria-label="labmon 工作台">${LOGO()}<span class="lbl"><b>labmon</b><small>调度与实验工作台</small></span></a>`
    + `<button type="button" class="side-tgl" data-side title="${mini ? "展开侧边栏（[）" : "收起侧边栏（[）"}" aria-label="${mini ? "展开侧边栏" : "收起侧边栏"}">${icon(mini ? "expand" : "collapse")}</button></div>`;
  // 上段是我们自己的实验（总览、主机、项目），分隔线下是组内服务器；总览单独一项，不另起组
  s += `<div class="top1">${top.map(item).join("")}</div>`;
  for (const g of secs) s += (g.sep ? `<div class="zsep"></div>` : "") + sec(g.id, g.name, g.ct,
    g.id === "host" ? hostBody(g) : g.items.map(item).join("") || `<div class="nav" style="cursor:default;color:var(--side-mut)"><span class="lbl">${g.empty}</span></div>`);
  const helpItem = {href: "#/help", ico: icon("help"), label: "使用说明", ab: "说明", on: r.drw?.k === "help", cls: "help-nav",
    full: "使用说明：查看当前角色对应的功能与流程指南"};
  s += `<div class="sfoot">${me ? item(me) : ""}${item(helpItem)}</div>`;
  return s;
}
// 窄屏可编辑底栏（#448、#766）：4 个常规主按钮 + 1 个稍窄「更多」；支持「项目」单项目直达/浮层（含 0 项目与 + 新项目）、「编辑底栏」与长按底栏进入编辑态，按角色/账号键存 ST
let MORE = false, MORE_EDIT = false, MORE_ERR = "", MORE_HOSTS_ALL = false, PROJ_POP = false;
const TABBAR_MAX = 4, MORE_HOST_LIMIT = 4;
const tabbarKey = () => `tabbar:${LIVE && ME ? `${ME.admin ? "admin" : "user"}:${ME.name}` : "static"}`;
function tabbarDefaults() {
  return ["home", "projects", "hosts", "me"];
}
function tabbarCatalog(r, nm = navModel(r)) {
  const {top, secs, me} = nm;
  const fsec = secs.find(g => g.id === "manage");
  const pBad = (D.projects || []).reduce((a, p) => a + (p.alerts || 0), 0);
  const items = [];
  const push = (id, grp, x) => items.push({...x, id, grp});
  const home = top.find(x => x.k === "home");
  if (home) push("home", "常用功能", {...home, tbLabel: "总览"});
  push("projects", "常用功能", {
    href: D.projects.length === 1 ? `#/p/${encodeURIComponent(D.projects[0].id)}` : "#",
    ico: icon("list"), label: "项目（聚合）", tbLabel: "项目", on: r.kind === "p", bad: pBad,
    sub: D.projects.length ? `共 ${D.projects.length} 个项目${D.projects.length > 1 ? " · 点击展开列表" : " · 点击直达"}` : (canNewProject() ? "暂无项目 · 点击新建" : "暂无项目"),
    isProjAgg: true,
  });
  const hosts = top.find(x => x.k === "hosts");
  if (hosts) push("hosts", "常用功能", {...hosts, tbLabel: "主机"});
  const pool = top.find(x => x.k === "pool");
  if (pool) push("pool", "常用功能", {...pool, tbLabel: "算力池"});
  const disk = top.find(x => x.k === "disk");
  if (disk) push("disk", "常用功能", {...disk, tbLabel: "共享盘"});
  if (me) push("me", "常用功能", {...me, label: "我的账号", tbLabel: "我的"});
  for (const x of fsec?.items || []) {
    const tbLabel = x.k === "people" ? "人员" : x.k === "log" ? "记录" : x.ab || x.label;
    push(x.k, fsec.name, {...x, tbLabel});
  }
  for (const x of secs.find(g => g.id === "proj")?.items || []) {
    if (x.id) push(`p:${x.id}`, "项目", {...x, tbLabel: short(x.label)});
  }
  for (const x of secs.find(g => g.id === "host")?.items || []) {
    if (x.id) push(`host:${x.id}`, "主机", {...x, tbLabel: x.ab || short(x.label)});
  }
  return items;
}
function tabbarSlots(r, nm = navModel(r)) {
  const cat = tabbarCatalog(r, nm), byId = new Map(cat.map(x => [x.id, x]));
  const saved = ST.get(tabbarKey(), null);
  let ids = Array.isArray(saved) ? saved.filter((id, i, arr) => typeof id === "string" && arr.indexOf(id) === i && byId.has(id)).slice(0, TABBAR_MAX) : [];
  if (!ids.length) ids = tabbarDefaults().filter(id => byId.has(id)).slice(0, TABBAR_MAX);
  if (!ids.length && byId.has("home")) ids = ["home"];
  return {ids, items: ids.map(id => byId.get(id)), cat, byId};
}
function tabbarEditAct(act, id) {
  const r = route(), {ids, byId} = tabbarSlots(r);
  MORE_ERR = "";
  if (act === "edit") { MORE = true; MORE_EDIT = true; PROJ_POP = false; return drawNav(r); }
  if (act === "done") { MORE_EDIT = false; return drawNav(r); }
  if (act === "reset") { ST.set(tabbarKey(), null); return drawNav(r); }
  const cur = [...ids];
  if (act === "rm") {
    if (cur.length <= 1) { MORE_ERR = "底栏至少保留 1 项"; return drawNav(r); }
    ST.set(tabbarKey(), cur.filter(x => x !== id));
    return drawNav(r);
  }
  if (act === "left" || act === "right") {
    const i = cur.indexOf(id), j = i + (act === "left" ? -1 : 1);
    if (i >= 0 && j >= 0 && j < cur.length) {
      [cur[i], cur[j]] = [cur[j], cur[i]];
      ST.set(tabbarKey(), cur);
    }
    return drawNav(r);
  }
  if (act === "toggle") {
    if (!byId.has(id)) return;
    if (cur.includes(id)) {
      if (cur.length <= 1) { MORE_ERR = "底栏至少保留 1 项"; return drawNav(r); }
      ST.set(tabbarKey(), cur.filter(x => x !== id));
    } else {
      if (cur.length >= TABBAR_MAX) { MORE_ERR = `底栏最多放 ${TABBAR_MAX} 项，请先移出一项`; return drawNav(r); }
      ST.set(tabbarKey(), [...cur, id]);
    }
    return drawNav(r);
  }
}
function projPop(r) {
  const ps = D.projects || [];
  if (!PROJ_POP || ps.length === 1) return "";
  const rows = ps.length
    ? ps.map(p => `<a class="pp-row${r.kind === "p" && r.id === p.id ? " on" : ""}" href="#/p/${encodeURIComponent(p.id)}" role="menuitem">
        <span class="dot" style="background:${color(p.id)}"></span><span class="pp-name">${esc(p.title || p.id)}</span>
        ${p.alerts ? `<span class="badge b-bad">${p.alerts}</span>` : ""}</a>`).join("")
    : `<div class="pp-empty sm mut">暂无项目</div>`;
  const addRow = canNewProject()
    ? `<a class="pp-row pp-add${r.drw?.k === "newproj" ? " on" : ""}" href="#/project/new" data-drw="#/project/new" role="menuitem">${icon("plus")}<span class="pp-name">新项目</span></a>`
    : "";
  return `<div class="pp-scrim" data-tbproj="close"></div><div class="pp-card" role="menu" aria-label="选择项目">
    <div class="pp-hd"><b class="sm">选择项目</b><span class="sm mut">${ps.length} 个</span></div>
    <div class="pp-list">${rows}${addRow}</div></div>`;
}
function tabbar(r, nm = navModel(r)) {
  const {items, cat} = tabbarSlots(r, nm), inBar = new Set(items.map(x => x.id));
  const rest = cat.filter(x => !inBar.has(x.id) && !x.isProjAgg);
  const tab = (x, attr, extraCls = "") => `<a class="tb${extraCls}${x.on ? " on" : ""}" ${attr} ${x.on ? 'aria-current="page"' : ""}>
    <span class="tbi">${x.ico}${x.bad ? `<span class="tbb">${x.bad > 99 ? "99+" : x.bad}</span>` : x.dot ? `<span class="tbb dot"></span>` : ""}</span><span>${esc(x.tbLabel || x.label)}</span></a>`;
  const tabs = items.map(x => {
    const on = !MORE && (x.isProjAgg ? (x.on || PROJ_POP) : x.on);
    const attr = x.isProjAgg
      ? `href="${esc(x.href)}" data-tbproj="tap" data-tbslot="${esc(x.id)}" role="button" aria-expanded="${PROJ_POP}"`
      : `href="${esc(x.href)}" data-tbslot="${esc(x.id)}"`;
    return tab({...x, on}, attr);
  });
  const moreOn = MORE || (!items.some(x => x.on) && rest.some(x => x.on));
  tabs.push(tab({ico: icon("dots"), label: "更多", tbLabel: "更多", on: moreOn, dot: rest.some(x => x.bad)}, `href="#" data-more role="button" aria-expanded="${MORE}"`, " tb-more"));
  return tabs.join("");
}
function morePanel(r, nm = navModel(r)) {
  if (MORE_EDIT) {
    const {ids, items, cat} = tabbarSlots(r, nm), picked = new Set(ids);
    const slotChips = items.map((x, i) => `<div class="tbed-slot">
      <span class="tbed-sn">${esc(x.tbLabel || x.label)}</span>
      <span class="tbed-mv">
        <button type="button" class="ib" data-tb="left" data-id="${esc(x.id)}" ${i === 0 ? "disabled" : ""} aria-label="左移">${icon("chevl")}</button>
        <button type="button" class="ib" data-tb="right" data-id="${esc(x.id)}" ${i === items.length - 1 ? "disabled" : ""} aria-label="右移">${icon("chevr")}</button>
        <button type="button" class="ib" data-tb="rm" data-id="${esc(x.id)}" ${items.length <= 1 ? "disabled" : ""} aria-label="移出">${icon("x")}</button>
      </span></div>`).join("");
    const groups = [];
    const byGrp = new Map();
    for (const x of cat) {
      if (!byGrp.has(x.grp)) { const arr = []; byGrp.set(x.grp, arr); groups.push([x.grp, arr]); }
      byGrp.get(x.grp).push(x);
    }
    const candRow = x => {
      const on = picked.has(x.id);
      return `<button type="button" class="mrow tbed-cand${on ? " on" : ""}" data-tb="toggle" data-id="${esc(x.id)}" aria-pressed="${on}">
        <span class="mic">${x.ico}</span><span class="mt"><b>${esc(x.label)}</b>${x.sub ? `<span class="sm mut">${esc(x.sub)}</span>` : ""}</span>
        <span class="badge ${on ? "b-ok" : "b-mute"}">${on ? "已放底栏" : "+ 加入"}</span></button>`;
    };
    return `<div class="mhd"><b>编辑底栏</b><div class="mhd-acts"><button type="button" class="btn mini-btn" data-tb="reset">恢复默认</button><button type="button" class="btn pri mini-btn" data-tb="done">完成</button></div></div>
      <div class="mgrp">当前底栏（${items.length} / ${TABBAR_MAX} 项，「更多」固定在最右）</div>
      <div class="mcard tbed-slots">${slotChips}<div class="tbed-slot locked"><span class="tbed-sn">更多</span><span class="sm mut">固定</span></div></div>
      ${MORE_ERR ? `<div class="rn-err" style="margin-top:6px">${esc(MORE_ERR)}</div>` : ""}
      ${groups.map(([g, xs]) => `<div class="mgrp">${esc(g)}</div><div class="mcard">${xs.map(candRow).join("")}</div>`).join("")}`;
  }
  const {top, secs, me} = nm;
  const row = x => `<a class="mrow${x.on ? " on" : ""}" href="${x.href}"${x.drw ? ` data-drw="${esc(x.drw)}"` : ""}><span class="mic">${x.ico}</span><span class="mt"><b>${esc(x.label)}</b>${x.sub ? `<span class="sm mut">${esc(x.sub)}</span>` : ""}</span>
    ${x.bad ? `<span class="badge b-bad">${x.bad}</span>` : ""}${icon("chevr")}</a>`;
  const grp = (name, rows) => rows.length ? `<div class="mgrp">${name}</div><div class="mcard">${rows.join("")}</div>` : "";
  const quick = [], quickTopKeys = new Set();
  const qItem = x => `<a class="mq-item${x.on ? " on" : ""}" href="${x.href}"${x.drw ? ` data-drw="${esc(x.drw)}"` : ""}><span class="mic">${x.ico}</span><span class="mt"><b>${esc(x.label)}</b><span class="sm mut">${esc(x.sub || "")}</span></span>${x.bad ? `<span class="badge b-bad">${x.bad}</span>` : ""}</a>`;
  // 右下「更多」第一排直达共享盘（#775）：有共享盘时排首位，随后算力池 / 我的账号 / 使用说明，并与下方「工作台」去重
  const diskTop = top.find(x => x.k === "disk");
  if (diskTop) { quick.push(qItem(diskTop)); quickTopKeys.add("disk"); }
  const poolTop = top.find(x => x.k === "pool");
  if (poolTop) { quick.push(qItem(poolTop)); quickTopKeys.add("pool"); }
  if (me) quick.push(qItem({...me, sub: me.sub || "我的账号"}));
  quick.push(qItem({href: "#/help", ico: icon("help"), label: "使用说明", sub: "快速上手与指南", on: r.drw?.k === "help"}));
  const quickBar = `<div class="mquick${quick.length === 1 ? " single" : ""}">${quick.join("")}</div>`;
  const renderSec = g => {
    if (g.id === "host") {
      const real = g.items.filter(x => x.id), tail = g.items.filter(x => !x.id);
      if (real.length > MORE_HOST_LIMIT) {
        const shown = MORE_HOSTS_ALL ? real : real.slice(0, MORE_HOST_LIMIT);
        const left = real.length - MORE_HOST_LIMIT;
        const tgl = `<button type="button" class="mrow mmore-tgl" data-mhosts="1" aria-expanded="${MORE_HOSTS_ALL}">
          <span class="mt"><b>${MORE_HOSTS_ALL ? "收起" : `展开全部 ${real.length} 台主机`}</b>${MORE_HOSTS_ALL ? `<span class="sm mut">仅显示前 ${MORE_HOST_LIMIT} 台</span>` : `<span class="sm mut">还有 ${left} 台</span>`}</span>${icon("chev")}</button>`;
        return grp(g.name, [...shown.map(row), tgl, ...tail.map(row)]);
      }
      return grp(g.name, [...real.map(row), ...tail.map(row)]);
    }
    return grp(g.name, g.items.flatMap(x => [row(x), ...(x.subs || []).map(([label, href, ico]) => row({label, href, ico, on: location.hash === href}))]));
  };
  const restTop = top.filter(x => !quickTopKeys.has(x.k));
  return `<div class="mhd"><b>全部</b><div class="mhd-acts"><button type="button" class="btn mini-btn" data-tb="edit">编辑底栏</button><button class="ib" data-more aria-label="收起">${icon("x")}</button></div></div>`
    + quickBar
    + grp("工作台", restTop.map(row)) + secs.map(renderSec).join("");
}
document.body.classList.toggle("mini", ST.get("mini", false));

let LAST_HOSTS_TAB = "";
const HOST_TAB_LABELS = {all: "全部", scm: "平台服务器", custom: "独立主机", colab: "Colab"};
function hostBackCrumbs(h) {
  const out = [{label: "主机", href: "#/hosts"}];
  let sub = "";
  if (h && isEphemeralHost(h) && (LAST_HOSTS_TAB === "colab" || !LAST_HOSTS_TAB)) sub = "colab";
  else if (h && isLocalDiskHost(h) && (LAST_HOSTS_TAB === "custom" || !LAST_HOSTS_TAB)) sub = "custom";
  else if (LAST_HOSTS_TAB === "scm" && hasScmTab()) sub = "scm";
  if (sub && HOST_TAB_LABELS[sub]) out.push({label: HOST_TAB_LABELS[sub], href: "#/hosts/" + sub});
  return out;
}
function crumbHtml(crumbs) {
  if (!crumbs?.length) return "";
  return `<nav class="bcrumbs" aria-label="返回导航">${crumbs.map((c, i) => {
    const last = i === crumbs.length - 1;
    const cls = last ? "crumb-lnk crumb-last" : "crumb-lnk crumb-parent";
    return `<a class="${cls}" href="${esc(c.href)}" aria-label="返回${esc(c.label)}">${last ? icon("chevl") : ""}<span>${esc(c.label)}</span></a><span class="crumb-sep${last ? " crumb-last" : " crumb-parent"}" aria-hidden="true">/</span>`;
  }).join("")}</nav>`;
}
function topbar(r) {
  const fs = r.kind === "p" ? frameState() : null, gen = fs?.now || D.generated, off = OFFLINE || fs?.offline;
  const age = Date.now() / 1000 - gen, stale = age > 300;
  let title = "调度总览", crumbs = null, extra = "", rightAct = "";
  if (r.kind === "home") {
    extra = homeSessionPill();
    rightAct = `<button type="button" class="btn home-cust-btn" data-drw="${esc(DH.homeCustom())}" ${tip("自定义总览模块顺序、显隐、展示密度与置顶")} aria-label="自定义总览">${icon("sliders")}<span class="dsk">自定义</span></button>`;
  } else if (r.kind === "hosts") {
    title = "主机";
    extra = hostsTabs(r.tab);
    if (canAddHost()) {
      rightAct = `<button type="button" class="btn pri mini-btn hosts-add-btn" data-drw="#/ext/new" ${tip("接入个人电脑或外部服务器")}>${icon("plus")}<span>接入主机</span></button>`;
    }
  } else if (r.kind === "host") {
    const h = D.hosts.find(x => x.id === r.id);
    title = h ? h.label : r.id; crumbs = hostBackCrumbs(h); extra = h ? hostStateBadge(h, D?.generated) : "";
  } else if (r.kind === "pool") {
    title = "算力池";
    extra = poolNewBtn("mini-btn pri");
  } else if (r.kind === "disk") {
    title = "共享盘";
  } else if (r.kind === "people") {
    title = "人员与账号";
  } else if (r.kind === "log") {
    title = "记录"; extra = LIVE ? logTabs(r.f) : "";
  } else if (r.kind === "p") {
    const p = D.projects.find(x => x.id === r.id);
    title = p ? p.title || p.id : r.id;
  } else if (r.kind === "me") {
    return `<div class="account-content account-top"><h1>我的账号</h1>${LIVE && ME?.account ? meTabs(r.tab) : ""}
      ${off ? `<div class="account-feedback" role="status">${offBadge(off)}</div>` : ""}</div>`;
  }
  const upd = `<span class="sm mut nw" style="${stale ? "color:var(--bad);font-weight:600" : ""}" ${tip(`${ts(gen)} 更新。每分钟采集一次，页面每 15 秒取一次`)}><span class="dsk">${tsMD(gen)} </span>${tsHM(gen)}<span class="dsk"> 更新</span>${stale ? `（${Math.round(age / 60)} 分钟未更新）` : ""}</span>`;
  if (r.kind === "p") {
    const writable = canWrite(r.id), busy = BUSY || fs?.busy;
    return `<div class="project-title">${crumbHtml([{label: "总览", href: "#/"}])}<h1 ${tip(title)}>${esc(title)}</h1></div>
      ${upd}
      <div class="project-actions">${writable ? `<button class="btn" data-now ${busy ? "disabled" : ""} ${tip("立即采集一次")} aria-label="立即采集">${icon("renew")}<span class="dsk">立即采集</span></button>` : ""}
        ${LIVE ? `<button class="btn" data-drw="${esc(DH.proj(r.id))}" aria-label="管理" ${tip("这个项目登记在哪几台主机、调度与配置")}>${icon("gear")}<span class="dsk">管理</span></button>` : ""}</div>
      <div class="project-feedback" role="status">${offBadge(off) || (busy ? '<span class="sm mut">采集中…</span>' : "")}</div>`;
  }
  return `${crumbHtml(crumbs)}<h1>${esc(title)}</h1>${extra}<span class="sp"></span>
    ${offBadge(off)}
    ${upd}
    ${rightAct}
    ${canWrite() ? `<button class="btn" data-now ${BUSY ? "disabled" : ""} ${tip("立即采集一次")} aria-label="立即采集">${icon("renew")}<span class="dsk">${BUSY ? "采集中…" : "立即采集"}</span></button>` : ""}
    `;
}
