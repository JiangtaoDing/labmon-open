/* 项目页（page.html）与看板（overview.html）共用：渲染时内联进页面（file:// 打开也能用）。 */
// 经 labmon serve（http）打开时原地取新快照；file:// 打开时整页重载
const LIVE = location.protocol.startsWith("http");
let OFFLINE = null, BUSY = false;
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
const tip = s => `data-tip="${esc(s)}"`;
const pad = n => String(n).padStart(2, "0");
const GIB = 2 ** 30;
// 共享盘上的量（字节 → GiB 的数字，不带单位）：100 GiB 以上取整，否则一位小数；dGB 是增量，带正负号，不到 0.05 GiB 写 0（工作台的共享盘与项目页的本项目占用共用）
const GB = b => b == null ? "—" : Math.abs(b) >= 100 * GIB ? String(Math.round(b / GIB)) : (b / GIB).toFixed(1);
const dGB = b => !b || Math.abs(b) < GIB / 20 ? "0" : (b > 0 ? "+" : "−") + GB(Math.abs(b));
// 正在操作（定时刷新先不重画，免得冲掉输入、关掉选择器、取消选区）：正拖着排顺序（sortBind），焦点在输入框、文本框或下拉框上，或在 ids 这些元素里选着文字。
// 勾选框、单选、按钮类的 input 不算：点过以后焦点留在上面，整页会一直停在旧数据上（#66）；
// 选着字只挡 SEL_HOLD：复制完告警不取消选区，页面也照常换新（#66）
let SEL_T = 0;
const SEL_HOLD = 60000;
document.addEventListener("selectionchange", () => { SEL_T = Date.now(); });
// 能打字的控件（输入框、文本框、下拉框；勾选框、单选、按钮类的 input 不算）：el 在它里面就返回它，否则 null
const typingEl = el => { const a = el?.closest?.("input,textarea,select,[contenteditable]"); return a && !/^(checkbox|radio|button|submit|reset|image|file|range|color)$/.test(a.type) ? a : null; };
function editing(...ids) {
  const s = getSelection();
  return !!SORT?.on || !!typingEl(document.activeElement)
    || !!s && !s.isCollapsed && Date.now() - SEL_T < SEL_HOLD && ids.some(id => document.getElementById(id)?.contains(s.anchorNode));
}
// 点了不能打字的地方（按钮、勾选框、文字）：先让焦点所在的能打字控件失焦，与 Chrome 按下鼠标时一样。
// Safari 点按钮、勾选框不挪焦点，焦点留在输入框里 editing 就一直为真，点完的 render(false) 只记 PENDING 就返回、整页停住（#129、#131）。
// 捕获阶段：在页面自己的点击处理与勾选框的 change 之前；输入的字都已由 input 事件记进草稿，失焦不丢东西。点 label 的控件能打字时不动（浏览器自己把焦点给它）
document.addEventListener("click", e => {
  const a = typingEl(document.activeElement), t = e.target;
  if (a && !typingEl(t) && !typingEl(t?.closest?.("label")?.control)) a.blur();
}, true);

/* ---------- 局部更新（#601） ----------
   morphHtml(el, html)：把新拼的 HTML 合进 el 现有的子节点，只改变了的属性、文字与节点，没变的节点原样留着（焦点、选区、悬停、滚动位置、图片都不动）。
   做法照 morphdom / idiomorph：先解析进 <template>，再逐层比对。同一层的子节点按 key 对齐（id，或列表行上的 data-mk），没 key 的按位置、同标签才复用；
   对不上的整块换新的。表单控件照新 HTML 同步 value / checked / selected（与整块替换时一样，值相同不碰，不打断光标）。
   带 data-own 的元素内容归脚本管（时间线的图、按钮与图例由 drawTimeline 画进去）：属性与子节点都不动。
   DOM 桩（tests/pages/dom.js）没有 template.content（MORPH_OK 为假）：退回整块替换 */
let MORPH_OK = !!document.createElement("template").content;
const mKey = n => n.nodeType === 1 ? n.id || n.getAttribute("data-mk") || null : null;
const mSame = (a, b) => a.nodeType === b.nodeType && a.nodeName === b.nodeName && !mKey(a) && !mKey(b);
function morphHtml(el, html) {
  if (!MORPH_OK) { el.innerHTML = html; return; }
  const t = document.createElement("template");
  t.innerHTML = html;
  morphKids(el, t.content);
}
function morphKids(from, to) {
  let cur = from.firstChild, keyed = null, want = null;     // keyed：旧的这一层还没对上的带 key 节点；want：新的这一层有哪些 key
  for (let n = to.firstChild; n; ) {
    const next = n.nextSibling, k = mKey(n);
    let m = null;
    if (k && !keyed) {
      keyed = new Map(); want = new Set();
      for (let c = cur; c; c = c.nextSibling) { const ck = mKey(c); if (ck && !keyed.has(ck)) keyed.set(ck, c); }
      for (let c = n; c; c = c.nextSibling) { const ck = mKey(c); if (ck) want.add(ck); }
    }
    while (want && cur && mKey(cur) && !want.has(mKey(cur))) { const x = cur; cur = cur.nextSibling; from.removeChild(x); }     // 新的里没有了的行先删，后面的行不用挪
    if (k) {
      m = keyed.get(k);
      if (m && m.nodeName === n.nodeName) keyed.delete(k); else m = null;
    } else if (cur && mSame(cur, n)) m = cur;
    else if (cur && !mKey(cur) && cur.nextSibling && mSame(cur.nextSibling, n) && !(next && mSame(cur, next))) {     // 新的少了一个：删掉多的那个再对齐
      const x = cur; cur = cur.nextSibling; from.removeChild(x); m = cur;
    }
    if (m) {
      if (m === cur) cur = cur.nextSibling; else from.insertBefore(m, cur);
      morphNode(m, n);
    } else from.insertBefore(n, cur);
    n = next;
  }
  while (cur) { const x = cur; cur = cur.nextSibling; from.removeChild(x); }
}
function morphNode(a, b) {
  if (a.nodeType !== 1) { if (a.nodeValue !== b.nodeValue) a.nodeValue = b.nodeValue; return; }
  if (a.hasAttribute("data-own") && b.hasAttribute("data-own")) return;
  const aa = a.attributes, ba = b.attributes;
  for (let i = aa.length - 1; i >= 0; i--) { const n = aa[i].name; if (!b.hasAttribute(n)) a.removeAttribute(n); }
  for (let i = 0; i < ba.length; i++) { const {name, value} = ba[i]; if (a.getAttribute(name) !== value) a.setAttribute(name, value); }
  const tag = a.nodeName;
  if (tag === "TEXTAREA") { if (a.value !== b.value) a.value = b.value; return; }
  const si = tag === "SELECT" ? Math.max(0, [...b.options].findIndex(o => o.hasAttribute("selected"))) : -1;     // 先记下：新加的 option 会被 morphKids 从 b 挪走
  morphKids(a, b);
  if (tag === "INPUT") {
    if (a.type === "checkbox" || a.type === "radio") { if (a.checked !== b.hasAttribute("checked")) a.checked = b.hasAttribute("checked"); }
    else if (a.type !== "file") { const v = b.getAttribute("value") ?? ""; if (a.value !== v) a.value = v; }
  } else if (tag === "OPTION") { if (a.selected !== b.hasAttribute("selected")) a.selected = b.hasAttribute("selected"); }
  else if (tag === "SELECT" && !a.multiple && a.selectedIndex !== si) a.selectedIndex = si;
}

/* ---------- 拖动排顺序（pointer 事件，鼠标与触屏同一套；页面单文件内联，不引外部库） ----------
   sortBind({handle, row, drop})：handle 把手的选择器（只从它起拖，免得和点名字改名冲突），row 行的选择器（同一个父元素下的这些行算一个列表），
   松手后调 drop(row, from, to)（取消了、没挪也调，to === from）；可选的 cover 是盖在滚动容器下边的元素（吸底的保存条）的选择器，自动滚的下边取它的上沿。按下后挪过 4 像素才算拖：被拖的行跟着指针走、抬起（sort-lift），
   其余行实时让位（transform 加过渡，sort-shift），要落下的位置画一个同高的虚线占位（sort-ph）；Esc、pointercancel、拖出列表 48 像素以外（sort-out）取消回原位。
   列表在能滚动的容器里时拖到容器上下边自动滚；拖着时滚了（自动滚、滚轮）当场重算落点。拖着的时候 editing() 为真：定时刷新先不重画，免得把拖着的行换掉（行被别的重画换掉了就取消）。
   样式（sort-*）写在用它的页面里 */
let SORT = null;
const SORTS = [];
const sortBind = o => SORTS.push(o);
const SORT_MIN = 4, SORT_OUT = 48, SORT_EDGE = 40;
document.addEventListener("pointerdown", e => {
  if (SORT || e.button > 0) return;
  for (const o of SORTS) {
    const h = e.target?.closest?.(o.handle), row = h?.closest?.(o.row), list = row?.parentElement;
    if (!row || !list) continue;
    e.preventDefault();                                  // 不选字、不挪焦点；触屏不滚动靠把手的 touch-action: none
    const rows = [...list.children].filter(x => x.matches?.(o.row)), lr = list.getBoundingClientRect(), r = rows.map(x => x.getBoundingClientRect());
    const tops = r.map(b => b.top - lr.top), hs = r.map(b => b.height);
    // 每行占的高度（到下一行顶上，含间距）；最后一行按上一个间距算
    const pitch = tops.map((t, i) => i + 1 < tops.length ? tops[i + 1] - t : hs[i] + (i ? Math.max(0, t - tops[i - 1] - hs[i - 1]) : 0));
    SORT = {o, h, row, list, rows, from: rows.indexOf(row), to: rows.indexOf(row), x0: e.clientX, y0: e.clientY, x: e.clientX, y: e.clientY, top0: lr.top, tops, hs, pitch, id: e.pointerId, on: false, out: false};
    try { h.setPointerCapture?.(e.pointerId); } catch (err) {}
    return;
  }
});
document.addEventListener("pointermove", e => {
  const S = SORT;
  if (!S || e.pointerId !== S.id) return;
  if (!S.row.isConnected) return sortEnd(false);
  S.x = e.clientX; S.y = e.clientY;
  if (!S.on) {
    if (Math.abs(S.y - S.y0) < SORT_MIN && Math.abs(S.x - S.x0) < SORT_MIN) return;
    sortStart(S);
  }
  e.preventDefault();
  sortMove(S);
});
document.addEventListener("pointerup", e => { if (SORT && e.pointerId === SORT.id) sortEnd(SORT.on && !SORT.out); });
document.addEventListener("pointercancel", e => { if (SORT && e.pointerId === SORT.id) sortEnd(false); });
// 指针不动、只滚了（滚轮、触控板、自动滚）：列表跟着挪了，被拖的行与落点当场重算（scroll 不冒泡，捕获阶段收得到各容器的）
document.addEventListener("scroll", () => { if (SORT?.on) sortMove(SORT); }, true);
document.addEventListener("keydown", e => {                // 捕获阶段、拦下：Esc 只取消拖动，不连带关抽屉
  if (SORT?.on && e.key === "Escape") { e.preventDefault(); e.stopImmediatePropagation?.(); sortEnd(false); }
}, true);
function sortStart(S) {
  S.on = true;
  typingEl(document.activeElement)?.blur();
  if (typeof hideTip === "function") hideTip();
  document.body.classList.add("sorting");
  S.list.classList.add("sort-list");
  S.row.classList.add("sort-lift");
  for (const x of S.rows) if (x !== S.row) x.classList.add("sort-shift");
  S.ph = document.createElement("div");
  S.ph.className = "sort-ph";
  S.ph.style.height = S.hs[S.from] + "px";
  S.ph.style.top = S.tops[S.from] + "px";
  S.list.append(S.ph);
  sortScroll(S);
}
// 指针挪了或列表滚了：被拖的行跟着指针（扣掉列表这期间滚过的），按它的中线数过了几行定落点，其余行让位，占位挪到落点
function sortMove(S) {
  const lr = S.list.getBoundingClientRect(), dy = S.y - S.y0 - (lr.top - S.top0), f = S.from;
  S.out = S.x < lr.left - SORT_OUT || S.x > lr.right + SORT_OUT || S.y < lr.top - SORT_OUT || S.y > lr.bottom + SORT_OUT;
  const mid = S.tops[f] + S.hs[f] / 2 + dy;
  S.to = S.out ? f : S.rows.filter((x, k) => k !== f && S.tops[k] + S.hs[k] / 2 < mid).length;
  const t = S.to;
  S.row.style.transform = `translateY(${dy}px)`;
  S.row.classList.toggle("sort-out", S.out);
  S.rows.forEach((x, k) => { if (k !== f) x.style.transform = f < k && k <= t ? `translateY(${-S.pitch[f]}px)` : t <= k && k < f ? `translateY(${S.pitch[f]}px)` : ""; });
  let top = S.tops[t];
  if (t > f) { top = S.tops[f]; for (let k = f + 1; k <= t; k++) top += S.pitch[k]; }
  S.ph.style.top = top + "px";
  S.ph.hidden = S.out;
}
// 拖到能滚动的容器（看得见的那段）上下边 SORT_EDGE 像素以内、列表在那一头还有没露出来的：越靠边滚得越快，每帧滚完重算落点
function sortScroll(S) {
  let sc = S.list.parentElement;
  try { while (sc && sc !== document.body && !(/(auto|scroll)/.test(getComputedStyle(sc).overflowY) && sc.scrollHeight > sc.clientHeight)) sc = sc.parentElement; } catch (e) { sc = null; }
  if (!sc || sc === document.body) sc = document.scrollingElement || document.documentElement;
  const step = () => {
    if (SORT !== S) return;
    const b = sc === document.scrollingElement ? {top: 0, bottom: innerHeight} : sc.getBoundingClientRect(), top = Math.max(0, b.top), c = S.o.cover && sc.querySelector?.(S.o.cover);
    const bot = Math.min(innerHeight, b.bottom, c?.offsetHeight ? c.getBoundingClientRect().top : Infinity);
    const lr = S.list.getBoundingClientRect();          // 列表这一头已经整个露出来了就不再滚，免得把列表滚走、指针落到列表外
    const v = S.y < top + SORT_EDGE && lr.top < top ? -(top + SORT_EDGE - S.y) : S.y > bot - SORT_EDGE && lr.bottom > bot ? S.y - (bot - SORT_EDGE) : 0;
    if (v && !S.out) sc.scrollTop += Math.max(-SORT_EDGE, Math.min(SORT_EDGE, v)) / 3;     // 滚了由 scroll 事件重算落点
    requestAnimationFrame(step);
  };
  requestAnimationFrame(step);
}
// 收尾：清掉样式与占位；ok 时落在占位处，否则回原位
function sortEnd(ok) {
  const S = SORT;
  SORT = null;
  try { S.h.releasePointerCapture?.(S.id); } catch (e) {}
  if (!S.on) return;
  document.body.classList.remove("sorting");
  S.list.classList.remove("sort-list");
  for (const x of S.rows) { x.classList.remove("sort-lift", "sort-shift", "sort-out"); x.style.transform = ""; }
  S.ph?.remove();
  S.o.drop(S.row, S.from, ok ? S.to : S.from);
}

/* ---------- 连不上看板服务（#177）：服务重启的那几秒 fetch 抛 TypeError（Safari「Load failed」、Chrome「Failed to fetch」）。
   页面上的请求都经 api：连不上时换成 down 为真的错误，文字只由 netText 生成（两页同一处），不把浏览器的原始报错给人看。
   retry 为真的按 NET_WAIT 自动重试（每次等之前调 onWait）：只用于做两遍也没事的——读数据（GET）、立即采集、立即探测。
   json 为真时一并读响应体；已收到响应头的请求不重发，读响应体时断开也用 netText。
   其余写请求不重发：连接可能断在服务做完之后，重发就做了两遍；只说一句让人看页面、没变再点。
   定时取数（两页的 poll）不重试，交给 pollNet：顶栏标连不上、提早再取，取到了复位 ---------- */
const NET_WAIT = [1, 2, 3, 5, 8];          // 自动重试前等的秒数，合计约 19 秒，盖得住一次重启（平时几秒）
const NET_SAY = {down: "", poll: "，几秒后自动重试", write: "：这一下不知道做成没有，过几秒看页面，没变再点一次",
                 gave: `：自动重试了 ${NET_WAIT.length} 次还没连上，过一会再试`};
const netText = (how = "down") => "看板服务连不上，可能正在重启" + NET_SAY[how];
let UI_WRITES = 0;                         // 在途非 GET/HEAD 写请求计数（防自动刷新打断写提交，#559）
async function api(url, opt = {}, {retry = false, onWait, json = false, timeoutMs = 0} = {}) {
  const isWrite = !!opt?.method && !/^(GET|HEAD)$/i.test(opt.method);
  if (isWrite) UI_WRITES++;
  let r;
  try {
    for (let i = 0; ; i++) {
      let ac = null, tid = 0;
      try {
        let reqOpt = opt;
        if (timeoutMs > 0 && typeof AbortController === "function" && !opt.signal) {
          ac = new AbortController();
          tid = setTimeout(() => ac.abort(), timeoutMs);
          reqOpt = {...opt, signal: ac.signal};
        }
        r = await fetch(url, reqOpt);
        clearTimeout(tid);
        break;
      } catch (e) {
        clearTimeout(tid);
        if (e?.name === "AbortError" && ac) throw Object.assign(new Error("后台仍在采集，页面将自动刷新"), {timeout: true});
        if (e?.name !== "TypeError") throw e;                   // HTTP 错误码照常返回
        if (!retry || i >= NET_WAIT.length) throw Object.assign(new Error(netText(retry ? "gave" : opt.method === "POST" ? "write" : "down")), {down: true});
        onWait?.(i);
        await new Promise(r => setTimeout(r, NET_WAIT[i] * 1000));
      }
    }
    if (!json) return r;
    try { return {ok: r.ok, status: r.status, body: await r.json()}; }
    catch (e) {
      if (e?.name === "TypeError") throw Object.assign(new Error(netText(opt.method === "POST" ? "write" : "down")), {down: true, responseLost: true});
      throw e;
    }
  } finally {
    if (isWrite) {
      UI_WRITES = Math.max(0, UI_WRITES - 1);
      if (!UI_WRITES && typeof uiReloadSchedule === "function" && UI_PENDING) uiReloadSchedule();
    }
  }
}
// 定时取数的结果：取到了传 null（复位，返回 null）；出错返回顶栏的字，连不上时按 NET_WAIT 提早再调 again（不等下一个 15 秒）
let NETT = 0, NETN = 0;
function pollNet(e, again) {
  clearTimeout(NETT);
  if (!e) { NETN = 0; return null; }
  if (!e.down) return "看板服务出错（" + (e.message || e) + "）";
  if (!document.hidden) {
    NETT = setTimeout(() => { if (!document.hidden) again(); }, NET_WAIT[Math.min(NETN++, NET_WAIT.length - 1)] * 1000);
  }
  return netText("poll");
}
// 条件轮询（ETag / 304，#460）：请求带 If-None-Match 让浏览器透传 304，未变化时跳过 JSON.parse 与重绘；手动立即采集后调 etagClear 清除旧标记
const ETAGS = {};
async function etagFetch(url, key = url, how) {
  const headers = ETAGS[key] ? {"If-None-Match": ETAGS[key]} : undefined;
  const r = await api(url, headers ? {cache: "no-cache", headers} : {cache: "no-cache"}, how);
  if (r.status === 304) return {notModified: true, ok: true, status: 304, r};
  if (!r.ok) throw new Error("HTTP " + r.status);
  const body = await r.json();
  const tag = r.headers?.get?.("etag");
  if (tag) ETAGS[key] = tag;
  else delete ETAGS[key];
  return {notModified: false, ok: true, status: r.status, body, r};
}
function etagClear(key) {
  if (key == null) { for (const k of Object.keys(ETAGS)) delete ETAGS[k]; }
  else delete ETAGS[key];
}
// 后台标签页或隐藏 iframe 暂停定时轮询，切回前台/可见时立即补拉并恢复（#460、#519，工作台与项目页共用）；不干扰在途平台操作轮询与手动立即采集
function visPoll(fn, ms, isActive) {
  let tid = 0;
  const active = () => !document.hidden && (!isActive || isActive());
  const stop = () => { if (tid) { clearInterval(tid); tid = 0; } clearTimeout(NETT); };
  const start = () => { if (!tid && active()) tid = setInterval(() => { if (active()) fn(); }, ms); };
  start();
  document.addEventListener("visibilitychange", () => {
    if (!active()) stop();
    else { fn(); start(); }
  });
  return {stop, start};
}
// 顶栏上连不上、出错的那句（两页同一个样式）；tail 接在后面
const offBadge = (off, tail = "") => off ? `<span class="sm" style="color:var(--bad);font-weight:600">${esc(off)}${tail}</span>` : "";

/* ---------- 写请求：页面上的 POST 都经 postJSON，一律带 JSON 类型（看板服务只认 application/json 的 POST，防别的网站用表单跨站提交，#158）；
   不另写发 POST 的 fetch：漏了类型的那个按钮会被服务拒掉（415；tests/test_pages.py 查模板里只有这一处 POST）。body 缺省 {}；
   how 传给 api：只有做两遍也没事的（立即采集、立即探测）才带 {retry: true} ---------- */
const postJSON = (url, body = {}, how) => api(url, {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)}, how);
const sendJSON = (method, url, body = {}, how) => api(url, {method, headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)}, how);

/* ---------- 看板账号（#160）：ME 是看板服务发页面时填进来的“我是谁”（users.me，与 /api/me 同一份）；file:// 打开的、离线预览没填的是 null（只读）。
   canOps：平台操作（续租、关机、换人、开机、借卡、保活守护、探测、人员、共享盘归属：管理员、入口获准）；
   canWrite：项目的写操作（project 作用域，普通用户只改自己的，含本人项目优先与暂停）；canWeight：调度权重（管理员，#16、#535）。
   opsNote：管理员从公网入口来时，平台操作按钮的位置换成的那句；别的人那里什么都不出。
   会话过期、被吊销或退出了：取数据拿到 401 就回登录页（toLogin），带着当前地址与视图；嵌在工作台里的项目页带着工作台一起回 ---------- */
const canOps = () => LIVE && !!ME?.ops;
const canWrite = pid => LIVE && !!ME?.write && (!!ME.admin || !!ME.own?.includes(pid));
const canWeight = () => canWrite();
const isPoolId = id => id === "pool" || String(id || "").startsWith("pool:");
// 主机能力唯一读取入口（#690 U2）：优先直接读快照下发的 h.caps，缺省时回退到冻结默认对象
const DEFAULT_HOST_CAPS = Object.freeze({
  source: "hosts", link: "ssh", ops: Object.freeze([]), runner: "worker",
  home: Object.freeze(["shared", ""]), disk_scan: "shared", claim: false,
  lifetime: "owned", deadline: false, billing: "none", platform_ops: "none",
  tenancy: "public", keepalive: "none", pool: null,
});
function hostCaps(h) {
  const c = h && typeof h === "object" ? h.caps : null;
  if (c && typeof c === "object" && typeof c.source === "string" && typeof c.link === "string") return c;
  return DEFAULT_HOST_CAPS;
}
const isEphemeralHost = h => hostCaps(h).source === "ephemeral";
const isLocalDiskHost = h => hostCaps(h).home?.[0] === "local";
const isAgentHost = h => hostCaps(h).link === "agent";
const isMemberHost = h => hostCaps(h).source === "member";
// 主机能力功能元数据由 labmon/caps.py FEATURE_NEEDS 经 collect._read_pkg_js 单源注入（#690 U4）
const FEATURE_META = /*__PY:feature_meta__*/null || [];
const FEATURE_META_MAP = Object.fromEntries(FEATURE_META.map(x => [x.k, x]));
function hostSupports(h, feature) {
  const meta = FEATURE_META_MAP[feature] || {k: feature, label: feature, desc: ""};
  const un = h && typeof h === "object" && h.unsupported && typeof h.unsupported === "object" ? h.unsupported : null;
  if (un && Object.prototype.hasOwnProperty.call(un, feature)) {
    return {ok: false, why: String(un[feature] || `当前主机不支持「${meta.label}」`), label: meta.label, desc: meta.desc};
  }
  return {ok: true, why: "", label: meta.label, desc: meta.desc};
}
function hostFeatures(h) {
  const un = h && typeof h === "object" && h.unsupported && typeof h.unsupported === "object" ? h.unsupported : {};
  return FEATURE_META.map(m => {
    const no = Object.prototype.hasOwnProperty.call(un, m.k);
    return {key: m.k, label: m.label, desc: m.desc, ok: !no, why: no ? String(un[m.k] || `当前主机不支持「${m.label}」`) : ""};
  });
}
const DOMAIN_ID = "domain";   // 域共享清单入口（#671 B4）：不是一台主机，谁能交、能撤按项目（canWrite）判
// 共享清单（lane.shared 是认领来源：池 id 或 domain，#581、#671）在页面上的说法，顶栏、车道与任务条悬停、登记卡共用一份
const sharedWhat = src => src === DOMAIN_ID ? {name: "同盘共享清单", who: "同一共享盘上这个项目能用的几台", all: "各台合计"}
  : {name: "算力池共享清单", who: "池内各台", all: "全池"};
// 登记视图（D.regs，overview._regs）里主机 hid 上项目 pid 的那一项（唯一实现，#699）：主机与池入口每个 id 一项；域 domain 每块共享盘一项（两个项目各在一块盘上时有两项），
// 取有这个项目清单的那一项（一个项目的域只在一块盘上，pool.domain_home）。页面上按主机找登记项的都走它，不各自按 host 取第一项
const regOf = (hid, pid) => {
  const xs = (typeof D !== "undefined" && D?.regs) || [];
  return hid === DOMAIN_ID ? xs.find(x => x.host === hid && (x.queues || []).some(q => q.project === pid)) : xs.find(x => x.host === hid);
};
const canUsePool = id => ME?.pools ? ME.pools.includes(id) || (id === "pool" && ME.pools.length === 1) : !!ME?.pool_member;
const hostInMyPool = id => {
  if (!id || isPoolId(id) || id === DOMAIN_ID || typeof D === "undefined") return false;
  const h = (D?.hosts || []).find(x => x.id === id);
  if (!h?.pool_id) return false;
  const pid = String(h.pool_id);
  return canUsePool(`pool:${pid}`) || (pid === "pool" && canUsePool("pool"));
};
const canUseHost = id => LIVE && (!!ME?.admin || id === DOMAIN_ID || !!ME?.hosts?.includes(id)
  || (isPoolId(id) && canUsePool(id)) || hostInMyPool(id));   // 共有型算力池（#212、#501）：池成员能交、能撤，也能对池内物理机撤登记/撤销单机暂停
const OPS_NOTE = "请从内网入口操作，或为此管理员开启公网平台操作";
const opsNote = (cls = "sm mut") => LIVE && ME?.admin && !ME.ops ? `<span class="${cls} opsn">${OPS_NOTE}</span>` : "";
function toLogin() {
  let w = window;
  try { if (window.top !== window && window.top.location.pathname) w = window.top; } catch (e) { /* 嵌在别处：只跳自己 */ }
  const p = w.location.pathname, m = /(?:^|\/)(p\/[^/]+\/)(?:index\.html)?$/.exec(p);       // 项目页在 p/<id>/ 下，登录页在看板根
  w.location.href = new URL((m ? "../../" : "") + "login?next=" + encodeURIComponent(m ? m[1] : ""), w.location.href).href + w.location.hash;
}
/* ---------- 本机存的设置（JSON；读写出错当没有）：mkStore(前缀, 存储) 给 get(k, d) / set(k, v) / del(k)。工作台 ST（labmon:），项目页 SS / LS（labmon:<标题>，分 session 与 local） ---------- */
const mkStore = (prefix, sto = localStorage) => ({
  get(k, d) { try { const v = sto.getItem(prefix + k); return v == null ? d : JSON.parse(v); } catch (e) { return d; } },
  set(k, v) { try { sto.setItem(prefix + k, JSON.stringify(v)); } catch (e) {} },
  del(k) { try { sto.removeItem(prefix + k); } catch (e) {} },
});

/* ---------- 前端版本指纹与安全自动刷新（#559、#823，工作台、项目页、单机视图共用唯一实现）：
   - 服务端在已登录响应（含 304）统一附带 X-Labmon-UI-Version（12 位短哈希），HTML 壳通过 <meta name="labmon-ui-version"> 锁定首屏基准；
   - 轮询或任意同源 2xx/304 响应发现版本变更时：
     * 嵌在工作台同源 iframe 里的项目页优先交给 window.top.uiVerSeen(ver) 统一协调；
     * 页面空闲（无打开弹窗/抽屉/表单浮层、焦点不在 INPUT/TEXTAREA/SELECT/contentEditable、未拖动排序/时间线、无在途写操作）经带 _ui 缓存破坏参数的 location.replace 刷新；
     * 用户正在操作时不打断，记录待刷新状态并在页面顶部显示温和提示条（含「立即刷新」按钮），待弹窗关闭或失焦后自动刷新；
   - 经 mkStore("labmon:", sessionStorage) 记目标版本防反代/缓存异常引起死循环；升级成功后自动清除，并由 uiReloadCleanUrl() 静默移除地址栏中的 _ui 参数；
   - pageshow（event.persisted）bfcache 恢复时主动经 api() 发轻量 HEAD 探测核对版本，避免返回旧版。 ---------- */
const UI_VER_RE = /^[0-9a-f]{12}$/i;
const UI_STO = mkStore("labmon:", sessionStorage);
let UI_VER = (() => {
  try {
    const v = document.querySelector?.('meta[name="labmon-ui-version"]')?.getAttribute?.("content")?.trim() || "";
    return UI_VER_RE.test(v) ? v : null;
  } catch (e) { return null; }
})();
let UI_PENDING = null, UI_LOOP_STOP = false, UI_BAR = null, UI_BAR_MSG = null, UI_BAR_BTN = null, UI_BAR_TXT = "", UI_RELOADING = false, UI_CHK_T = 0, UI_POLL_T = 0;
const uiReloadStored = () => UI_STO.get("ui-reload", null);
const uiReloadStore = v => UI_STO.set("ui-reload", v || null);
if (UI_VER && uiReloadStored() === UI_VER) uiReloadStore(null);
function uiReloadCleanUrl() {
  try {
    if (!location.search || !/(?:^|[?&])_ui(?:=|&|$)/.test(location.search)) return;
    const u = new URL(location.href);
    if (!u.searchParams.has("_ui")) return;
    u.searchParams.delete("_ui");
    history.replaceState?.(history.state, "", u.pathname + u.search + u.hash);
  } catch (e) {}
}
if (LIVE) uiReloadCleanUrl();

function uiElVisible(el) {
  return !!el && !el.hidden && !el.closest?.('[hidden],[aria-hidden="true"]');
}
function uiFocusBusy() {
  const ae = document.activeElement;
  if (!ae || ae === document.body || ae === document.documentElement) return false;
  if (ae.isContentEditable || ae.closest?.('[contenteditable]:not([contenteditable="false"])')) return true;
  return /^(INPUT|TEXTAREA|SELECT)$/.test(ae.tagName || "");
}
function uiReloadBusy() {
  if (uiFocusBusy() || !!SORT?.on || !!BUSY || UI_WRITES > 0) return true;
  if (typeof SWB !== "undefined") {
    for (const e of SWB.values()) if (e && (e.timer || e.post)) return true;
  }
  if (typeof TL !== "undefined" && !!TL?.d) return true;
  if (typeof POP !== "undefined" && !!POP) return true;
  if (typeof DKEY !== "undefined" && !!DKEY) return true;
  if (typeof MORE !== "undefined" && !!MORE) return true;
  if (typeof PROJ_POP !== "undefined" && !!PROJ_POP) return true;
  if (document.getElementById("drw")?.classList?.contains("on")) return true;
  try {
    for (const el of document.querySelectorAll?.('.pop, dialog[open], [role="dialog"], [aria-modal="true"], #more, #projpop') || []) {
      if (uiElVisible(el)) return true;
    }
  } catch (e) {}
  if (typeof frameWin === "function") {
    try { if (frameWin()?.uiReloadBusy?.()) return true; } catch (e) {}
  }
  return false;
}
function uiReloadBar() {
  if (!UI_PENDING) {
    if (UI_BAR) { UI_BAR.hidden = true; UI_BAR.style.display = "none"; }
    return;
  }
  const msg = UI_LOOP_STOP
    ? "页面已更新到新版本，请点击立即刷新以加载最新界面"
    : "页面已更新到新版本，关闭弹窗或结束编辑后将自动刷新";
  if (!UI_BAR) {
    UI_BAR = document.createElement("div");
    UI_BAR.id = "ui-reload-bar";
    UI_BAR.className = "ui-reload-bar";
    UI_BAR.setAttribute("role", "status");
    UI_BAR.setAttribute("aria-live", "polite");
    UI_BAR.innerHTML = `<span class="uir-msg">${msg}</span><button type="button" class="btn uir-btn" data-ui-reload="now">立即刷新</button>`;
    UI_BAR_MSG = UI_BAR.querySelector?.(".uir-msg") || null;
    UI_BAR_BTN = UI_BAR.querySelector?.("[data-ui-reload]") || null;
    UI_BAR_TXT = msg;
    UI_BAR.addEventListener("click", e => {
      if (!e.target?.closest?.("[data-ui-reload]")) return;
      e.preventDefault();
      e.stopPropagation();
      uiReloadDo(true);
    });
    document.body.appendChild(UI_BAR);
  } else if (UI_BAR_TXT !== msg) {
    UI_BAR_TXT = msg;
    if (UI_BAR_MSG) UI_BAR_MSG.textContent = msg;
    else UI_BAR.innerHTML = `<span class="uir-msg">${msg}</span><button type="button" class="btn uir-btn" data-ui-reload="now">立即刷新</button>`;
  }
  if (UI_BAR_BTN && !UI_RELOADING) {
    UI_BAR_BTN.disabled = false;
    UI_BAR_BTN.textContent = "立即刷新";
  }
  UI_BAR.hidden = false;
  UI_BAR.style.display = "flex";
}
function uiReloadGo(target, manual = false) {
  try {
    if (typeof location.replace === "function" && location.href && location.protocol.startsWith("http")) {
      const u = new URL(location.href);
      u.searchParams.set("_ui", manual ? `${target}-${Date.now().toString(36)}` : target);
      location.replace(u.href);
      return;
    }
  } catch (e) {}
  location.reload();
}
function uiReloadDo(manual = false) {
  const target = UI_PENDING;
  if (!target || UI_RELOADING) return false;
  if (!manual && uiReloadStored() === target) {
    UI_LOOP_STOP = true;
    uiReloadBar();
    return false;
  }
  UI_RELOADING = true;
  if (manual) {
    uiReloadStore(null);
    if (UI_BAR_BTN) {
      UI_BAR_BTN.disabled = true;
      UI_BAR_BTN.textContent = "正在刷新…";
    }
  } else uiReloadStore(target);
  if (UI_POLL_T) { clearInterval(UI_POLL_T); UI_POLL_T = 0; }
  if (UI_CHK_T) { clearTimeout(UI_CHK_T); UI_CHK_T = 0; }
  uiReloadGo(target, manual);
  return true;
}
function uiReloadTry() {
  if (!UI_PENDING || UI_LOOP_STOP) return false;
  if (uiReloadBusy()) { uiReloadBar(); return false; }
  return uiReloadDo(false);
}
function uiReloadWatch() {
  if (UI_POLL_T || !UI_PENDING || UI_LOOP_STOP) return;
  UI_POLL_T = setInterval(() => {
    if (!UI_PENDING || UI_LOOP_STOP) { clearInterval(UI_POLL_T); UI_POLL_T = 0; return; }
    uiReloadTry();
  }, 1000);
}
function uiReloadSchedule() {
  if (!UI_PENDING || UI_LOOP_STOP) return;
  clearTimeout(UI_CHK_T);
  UI_CHK_T = setTimeout(() => { UI_CHK_T = 0; uiReloadTry(); }, 80);
}
function uiVerSeen(ver) {
  if (!LIVE || !ME) return false;
  const v = String(ver || "").trim();
  if (!UI_VER_RE.test(v)) return false;
  if (!UI_VER) {
    UI_VER = v;
    if (uiReloadStored() === v) uiReloadStore(null);
    return false;
  }
  if (v === UI_VER) {
    if (UI_PENDING) {
      UI_PENDING = null;
      UI_LOOP_STOP = false;
      if (UI_POLL_T) { clearInterval(UI_POLL_T); UI_POLL_T = 0; }
      if (UI_CHK_T) { clearTimeout(UI_CHK_T); UI_CHK_T = 0; }
      uiReloadBar();
    }
    return false;
  }
  try {
    if (window.top !== window && typeof window.top?.uiVerSeen === "function") return window.top.uiVerSeen(v);
  } catch (e) {}
  UI_PENDING = v;
  if (uiReloadStored() === v) {
    UI_LOOP_STOP = true;
    uiReloadBar();
    return false;
  }
  UI_LOOP_STOP = false;
  if (!uiReloadBusy()) return uiReloadDo(false);
  uiReloadBar();
  uiReloadWatch();
  return false;
}
function checkUiVersion(r) {
  if (!r || (r.status !== 304 && (r.status < 200 || r.status >= 300))) return;
  const ver = r.headers?.get?.("X-Labmon-UI-Version") || r.headers?.get?.("x-labmon-ui-version");
  if (ver) uiVerSeen(ver);
}
function uiProbeVersion() {
  if (!LIVE || !ME) return;
  const p = location.pathname || "/", m = /(?:^|\/)(p\/[^/]+\/)(?:index\.html)?$/.exec(p);
  api((m ? "../../" : "") + "api/me", {method: "HEAD", cache: "no-store"}).catch(() => {});
}
if (LIVE && ME) {
  if (typeof fetch === "function") {
    const fetch0 = fetch;
    fetch = async (...a) => { const r = await fetch0(...a); if (r.status === 401) toLogin(); else checkUiVersion(r); return r; };      // eslint-disable-line no-global-assign
  }
  document.addEventListener("click", e => {
    if (e.target?.closest?.("[data-ui-reload]")) { e.preventDefault(); e.stopPropagation(); uiReloadDo(true); return; }
    if (UI_PENDING) uiReloadSchedule();
  });
  for (const ev of ["focusout", "keydown", "pointerup"]) document.addEventListener(ev, () => { if (UI_PENDING) uiReloadSchedule(); });
  window.addEventListener("hashchange", () => { if (UI_PENDING) uiReloadSchedule(); });
  window.addEventListener("pageshow", e => { if (e?.persisted) uiProbeVersion(); });
}

/* ---------- 悬停提示（两个页面同一套外壳）：#tip 元素、显示与收起、鼠标与触屏的绑定；页面只在 tipBind 里给自己的悬停（曲线十字线、嵌着的另一页） ---------- */
const TIP = document.getElementById("tip") || document.body.appendChild(Object.assign(document.createElement("div"), {id: "tip"}));
const TIPS = {el: null, t: 0, hover: null, hide: null, avoid: null, txt: null, w: 0, h: 0, raf: 0, ev: null, pin: false};     // el：正显示提示的元素（重画后它不在页面上了就收起）；t：flashTip 的定时器；avoid：避让矩形回调；txt/w/h：同文本宽高缓存防 60Hz 布局抖动（#519）；pin：触屏固定可滚动态（#733）
// 本页视口里真正看得见的竖向范围 [上, 下]（本页视口坐标）：窄屏项目页的 iframe 跟内容一样高（#660），它的视口就是整页内容，按外层窗口里露出来的那段算。
// 悬停提示往哪放、时间线拖着时画哪一段都按它
function viewBand() {
  const h = window.innerHeight || document.documentElement?.clientHeight || 0;
  try {
    const f = window.frameElement;
    if (f && parent !== window) { const r = f.getBoundingClientRect(); return [Math.max(0, -r.top), Math.max(0, Math.min(h, parent.innerHeight - r.top))]; }
  } catch (e) {}
  return [0, h];
}
function placeTip(e, text, {pin = false} = {}) {
  const [vt, vh] = viewBand(), isPin = !!pin;
  const bandH = vh > vt ? vh - vt - 16 : 0;
  TIP.style.maxHeight = bandH > 0 ? Math.min(Math.max(120, Math.round(bandH * 0.85)), 560) + "px" : "";
  const same = TIP.style.display === "block" && TIPS.txt === text && TIPS.pin === isPin && TIPS.w > 0 && TIPS.h > 0;
  if (!same) {
    TIP.textContent = text; TIP.style.display = "block";
    TIP.classList.toggle("pin", isPin);
    TIP.scrollTop = 0;
    TIPS.txt = text; TIPS.pin = isPin; TIPS.w = TIP.offsetWidth; TIPS.h = TIP.offsetHeight;
  }
  const w = TIPS.w, hgt = TIPS.h, vw = innerWidth, pad = 4, dx = 12, dy = 14;
  const cx = x => Math.max(pad, Math.min(Math.max(pad, vw - w - pad), x));
  const cy = y => Math.max(vt + pad, Math.min(Math.max(vt + pad, vh - hgt - pad), y));
  const av = isPin ? null : TIPS.avoid?.(e, TIPS.el);
  if (!av?.length) {
    TIP.style.left = cx(e.clientX + dx) + "px";
    TIP.style.top = cy(e.clientY + dy + hgt > vh - pad && e.clientY - hgt - 10 >= vt + pad ? e.clientY - hgt - 10 : e.clientY + dy) + "px";
    return;
  }
  const cands = [
    [e.clientX + dx, e.clientY + dy],
    [e.clientX + dx, e.clientY - hgt - dy],
    [e.clientX - w - dx, e.clientY - hgt - dy],
    [e.clientX - w - dx, e.clientY + dy],
  ];
  let best = null, bestS = Infinity;
  for (let i = 0; i < cands.length; i++) {
    const [rx, ry] = cands[i], x = cx(rx), y = cy(ry);
    const ov = Math.max(0, pad - rx) + Math.max(0, rx + w - (vw - pad)) + Math.max(0, vt + pad - ry) + Math.max(0, ry + hgt - (vh - pad));
    let hit = 0;
    for (const b of av) {
      const ox = Math.max(0, Math.min(x + w, b.x1) - Math.max(x, b.x0));
      const oy = Math.max(0, Math.min(y + hgt, b.y1) - Math.max(y, b.y0));
      if (ox && oy) hit += ox * oy * (b.w || 1);
    }
    const cur = e.clientX >= x - 2 && e.clientX <= x + w + 2 && e.clientY >= y - 2 && e.clientY <= y + hgt + 2 ? 1e6 : 0;
    const sc = hit + cur + (ov > 0 ? 500 + ov * 20 : 0) + i * 0.01;
    if (sc < bestS) { bestS = sc; best = [x, y]; }
  }
  TIP.style.left = best[0] + "px";
  TIP.style.top = best[1] + "px";
}
// showTip 显示（el 记下是谁的）；pinTip 固定可滚动（触屏点 [data-tip]，不自动关，#733）；flashTip 短闪 3 秒（不在内网等即时提示）；hideTip 收起，再做页面自己的收尾（o.hide）
function showTip(e, text, el = null, opt) { TIPS.el = el; placeTip(e, text, opt); }
function pinTip(e, text, el = null) { clearTimeout(TIPS.t); TIPS.t = 0; showTip(e, text, el, {pin: true}); }
function flashTip(e, text, el = null) { clearTimeout(TIPS.t); showTip(e, text, el); TIPS.t = setTimeout(hideTip, 3000); }
function hideTip() {
  clearTimeout(TIPS.t); TIPS.t = 0;
  if (TIPS.raf) { if (typeof cancelAnimationFrame === "function") cancelAnimationFrame(TIPS.raf); TIPS.raf = 0; }
  TIPS.ev = null; TIPS.txt = null; TIPS.w = 0; TIPS.h = 0; TIPS.pin = false;
  TIP.classList.remove("pin"); TIP.style.maxHeight = ""; TIP.scrollTop = 0;
  if (TIP.style.display === "none") return;
  TIP.style.display = "none"; TIPS.el = null;
  TIPS.hide?.();
}
const tipCheck = () => { if (TIPS.el && !TIPS.el.isConnected) hideTip(); };     // 重画后调：悬停着的元素没了就收起
// 每页绑一次。o.hover(e)：页面自己的悬停，返回 [文字, 元素] 就显示它，返回空再按 [data-tip] 找；o.hide()：收起时的收尾；o.avoid(e, el)：可选避让矩形列表
// 收起的时机：移出窗口（relatedTarget 为空）或进了嵌入的 iframe、窗口失焦、切走标签页、滚动（快速移到另一块屏幕时浏览器偶尔不发 mouseout）、按 Esc；
// 触屏没有悬停：忽略兼容 mousemove；点非按钮/链接/KPI 卡片的 [data-tip] 固定显示可滚动不自动消失，点 #tip 外区域或再点原元素关闭（#733）
function tipBind(o = {}) {
  TIPS.hover = o.hover || null; TIPS.hide = o.hide || null; TIPS.avoid = o.avoid || null;
  const mq = typeof matchMedia === "function" ? matchMedia("(hover: none)") : null;
  let noHover = !!mq?.matches;
  mq?.addEventListener?.("change", e => { noHover = e.matches; });
  const flushMove = () => {
    TIPS.raf = 0;
    const e = TIPS.ev; TIPS.ev = null;
    if (!e || noHover || TIPS.pin) return;
    const r = TIPS.hover?.(e);
    if (r) return showTip(e, r[0], r[1]);
    const t = e.target.closest?.("[data-tip]");
    t ? showTip(e, t.dataset.tip, t) : hideTip();
  };
  document.addEventListener("mousemove", e => {
    if (noHover || TIPS.pin) return;
    TIPS.ev = e;
    if (!TIPS.raf) TIPS.raf = requestAnimationFrame(flushMove);
  });
  document.addEventListener("mouseout", e => { if (!TIPS.pin && (!e.relatedTarget || e.relatedTarget.tagName === "IFRAME")) hideTip(); });
  document.documentElement.addEventListener("mouseleave", () => { if (!TIPS.pin) hideTip(); });
  window.addEventListener("blur", hideTip);
  document.addEventListener("visibilitychange", hideTip);
  document.addEventListener("scroll", e => { if (TIPS.pin && (e.target === TIP || TIP.contains?.(e.target))) return; hideTip(); }, true);
  document.addEventListener("keydown", e => { if (e.key === "Escape" && TIP.style.display === "block") hideTip(); });
  document.addEventListener("click", e => {
    if (TIPS.pin && (e.target === TIP || TIP.contains?.(e.target))) return;
    if (!(noHover || (typeof matchMedia === "function" && matchMedia("(hover: none)").matches))) {
      if (TIPS.pin) hideTip();
      return;
    }
    if (e.target.closest?.("[data-kpi], button, a")) return hideTip();
    const t = e.target.closest?.("[data-tip]");
    if (!t) return hideTip();
    if (TIPS.pin && TIPS.el === t) return hideTip();
    pinTip(e, t.dataset.tip, t);
  });
}

/* ---------- 时刻与时长的文字（两个页面只有这一套）：时刻一律是 epoch 秒，空值给“—”；页面不解析时刻字符串 ---------- */
const tsMD = t => { if (!t) return "—"; const d = new Date(t * 1000); return `${pad(d.getMonth() + 1)}-${pad(d.getDate())}`; };            // 月-日
const tsHM = t => { if (!t) return "—"; const d = new Date(t * 1000); return `${pad(d.getHours())}:${pad(d.getMinutes())}`; };             // 时:分
const ts = t => t ? `${tsMD(t)} ${tsHM(t)}` : "—";                                                                                        // 月-日 时:分
const tsNear = t => t ? (new Date(t * 1000).toDateString() === new Date().toDateString() ? tsHM(t) : ts(t)) : "—";                         // 今天的只写时:分
// 时长（秒）：1 分钟内写秒，90 分钟内写分钟，两天内写小时，再长写天
const dur = s => s == null || isNaN(s) ? "—" : s < 60 ? `${Math.max(0, Math.round(s))} 秒` : s < 5400 ? `${Math.round(s / 60)} 分钟` : s < 48 * 3600 ? `${(s / 3600).toFixed(1)} 小时` : `${(s / 86400).toFixed(1)} 天`;

/* ---------- 借用（borrow.py）：主机的 borrow 由 borrow.check 算好（holder、until、for、cutoff、why、returning、back、tight、overdue、swap、keep、other） ---------- */
// 给对方留的量（borrow.reserve_for：按对方近 7 天轻用时的用量推荐；借用中被挤到会调高）
// hold 为假：借来时对方空着，不预先留，对方回来用时才按它判断超出；away：对方说好不用到几点，那以前不留（与 borrow.keep_text 同一句话）
// short：借用抽屉里一行的短式（行名已写“给对方留”或“说好不用”）
const keepText = (k, short) => (k.away ? (short ? `${tsNear(k.away)} 前不用，不给对方留余量`
    : `对方说好 ${tsNear(k.away)} 前不用：不给对方留余量，对方此刻占着的照算、空着的都能用；对方有了新的 GPU 进程、或内核杀了 labmon 之外的进程，就当对方回来了，恢复按预留借卡`)
  : k.hold !== false ? `${short ? "" : "给对方留"}显存 ${k.vram} GiB、内存 ${k.ram} GiB、CPU ${k.cpu} 核`
  : `借来时对方空着，不预先留；对方回来用时，有这人 GPU 进程的卡、内存超过 ${k.ram} GiB、CPU 超过 ${k.cpu} 核就不放新任务`) + (k.bump > 1 ? `（被挤到后 ×${k.bump}）` : "");
// 借用现在怎样的一句话（看板的卡片、抽屉、主机页，项目页的顶栏与资源组都取它）。now：页面上的“现在”
function borrowText(b, now) {
  const who = b.holder || "原使用人", cut = b.cutoff ? `${tsNear(b.cutoff)} 前跑得完的任务才放行（${b.why}），` : "没约定时间，";
  const fg = (b.back?.length ? `；${who} 用得比预留多（${b.back.slice(0, 2).join("；")}），这部分不再放新任务` : "")
    + (b.tight ? `；快撞上限（${b.tight}），正在跑的照常跑完，要停和 ${who} 商量后点「现在停」` : "");
  if (b.swap) return (b.cutoff && now >= b.cutoff ? `到了约定时间：不再放新任务，跑完后在组内页「换人」换回给 ${who}` : `换给自己借来的，${cut}到时换回给 ${who}`) + fg;
  if (b.returning) return `要还给 ${who}：不再放新任务，${b.overdue ? "过了约定时间，" : ""}正在跑的跑完就还，还完开保活` + fg;
  return `借 ${who} 的，${cut}到点不停正在跑的，跑完自动还` + (b.for ? `；只给 ${b.for.join("、")} 用` : "") + (b.keep ? `；${keepText(b.keep)}` : "") + fg;
}
// 共有算力池 SVG 紧凑角标（仅用于项目页时间线左栏 SVG 行名；HTML 主机徽章统一走 hostTags）
const POOL_BADGE_TEXT = "池", POOL_BADGE_W = 16;
const poolBadgeTip = h => !h?.pool_label ? "" : `所属共有算力池：${h.pool_label}`
  + (h.pool_exclusive != null ? `（${h.pool_exclusive ? "独占，请经池入口提交" : "开放，允许直投单台"}）` : "");
function poolBadgeSvg(h, svg) {
  if (!h?.pool_label || !svg) return "";
  const t = tip(poolBadgeTip(h));
  const w = POOL_BADGE_W, hh = 14, x = +svg.x.toFixed(1), y = +(svg.y - hh / 2).toFixed(1);
  return `<g class="pbadge-svg" ${t}><rect x="${x}" y="${y}" width="${w}" height="${hh}" rx="3.5" fill="var(--accent)" fill-opacity=".14" stroke="var(--accent)" stroke-opacity=".3" stroke-width=".75"/><text x="${+(x + w / 2).toFixed(1)}" y="${+(svg.y + 3.5).toFixed(1)}" text-anchor="middle" style="font-size:9.5px;font-weight:600;fill:var(--accent)">${POOL_BADGE_TEXT}</text></g>`;
}
// 主机展示标签唯一实现（#690 U3a / Q11）：只渲染服务端 h.tags（至多 4 个，固定顺序：归属 → 期限 → 盘 → 连通 → 系统）；
// 借用态叠加 borrowText 悬停与对方在用/超期标红（S1）；离线旧快照缺 h.tags 时按 hostCaps(h) 兜底
function _fallbackHostTags(h) {
  const c = hostCaps(h), out = [];
  if (c.pool || h?.pool_label) {
    const pl = String(h?.pool_label || c.pool || "").trim();
    out.push({k: "tenancy", text: `池·${pl}`, tip: poolBadgeTip(h) || `共有算力池「${pl}」成员`});
  } else if (c.tenancy === "borrowed" || h?.borrow) {
    const who = String(h?.borrow?.holder || "").trim();
    out.push({k: "tenancy", text: who ? `借自 ${who}` : "借来", tip: who ? `借用 ${who} 的组内服务器` : "借用的组内服务器"});
  } else if (c.source === "member" || c.tenancy === "personal") {
    out.push({k: "tenancy", text: "个人", tip: c.source === "member" ? "组员本人自动接入的服务器，仅运行本人项目" : "个人私有主机，仅机主本人可见与使用"});
  } else if (c.tenancy === "owner_shared") {
    out.push({k: "tenancy", text: "个人·共享", tip: "机主共享给指定成员的个人主机，机主任务优先"});
  } else if (c.tenancy === "ephemeral") {
    out.push({k: "tenancy", text: "临时实例", tip: "个人付费临时实例，不计入组内公平份额"});
  }
  if (c.lifetime === "ttl" || c.billing === "hourly") {
    out.push({k: "lifetime", text: "限时计费", tip: "按时计费且有运行时长上限（如 24 小时）"});
  } else if (c.platform_ops === "remind") {
    out.push({k: "lifetime", text: c.deadline ? "外租限时" : "外租", tip: "外平台租用主机，看板仅做租期提醒"});
  } else if (c.deadline) {
    out.push({k: "lifetime", text: "限时归还", tip: "有借用约定或到期截止"});
  }
  if (c.home?.[0] === "ephemeral") out.push({k: "disk", text: "临时盘", tip: "实例结束即清空本地盘"});
  else if (c.home?.[0] === "local") out.push({k: "disk", text: "本机盘", tip: "独立工作盘，仅留在本机"});
  if (c.link === "agent") out.push({k: "link", text: "仅出站", tip: "经出站 Agent 连接看板，免开入站 SSH"});
  else if (c.link === "push") out.push({k: "link", text: "推模式", tip: "实例主动向看板推送心跳"});
  return out.slice(0, 4);
}
function hostTagList(h, {max = 4, only = null, exclude = null} = {}) {
  if (!h || typeof h !== "object") return [];
  const raw = Array.isArray(h.tags) ? h.tags : _fallbackHostTags(h);
  let xs = raw.filter(t => t && typeof t.text === "string" && t.text);
  if (only) { const set = new Set(only); xs = xs.filter(t => set.has(t.k)); }
  if (exclude) { const set = new Set(exclude); xs = xs.filter(t => !set.has(t.k)); }
  return xs.slice(0, max);
}
// 借用标签文案、配色与悬停的唯一计算（#690 U3a / #723）：供 hostTags 常规态、平台卡详版（borrowDetail）与机主借出态（borrowSelf）共用
function _borrowTagSpec(b, now, {borrowDetail = false, borrowSelf = false, borrowPrefix = "借用中"} = {}) {
  if (!b) return null;
  if (borrowSelf) {
    const by = b.by ? `借给 ${b.by}` : "已借出", til = b.until ? ` · 到 ${tsNear(b.until)}` : "";
    return {
      text: b.returning ? `${by} · 跑完就还` : by + til,
      cls: "b-warn",
      tip: `${by}（${ts(b.since)} 起）${b.until ? `，约定 ${tsNear(b.until)} 还` : ""}${b.returning ? "，跑完就还" : ""}`,
    };
  }
  const due = b.returning || (b.cutoff && now >= b.cutoff), bad = !!(b.back?.length || b.overdue);
  if (borrowDetail) {
    const bt = b.back?.length ? `${b.holder} 在用`
      : b.overdue ? "过了约定时间"
      : due ? (b.swap ? "到了约定时间" : "跑完就还")
      : b.cutoff ? `到 ${tsNear(b.cutoff)}` : "没约定时间";
    return {
      text: `${borrowPrefix} · ${bt}${b.for ? " · " + b.for.join("、") : ""}`,
      cls: bad ? "b-bad" : "b-warn",
      tip: borrowText(b, now),
    };
  }
  return {cls: bad ? "b-bad" : "b-warn", tip: borrowText(b, now)};
}
function hostTags(h, opts = {}) {
  const xs = hostTagList(h, opts);
  if (!xs.length) return "";
  const c = hostCaps(h), now = opts.now ?? (typeof D !== "undefined" && D?.generated != null ? D.generated : Date.now() / 1000);
  const compact = opts.compact ? " tag-sm" : "";
  return xs.map(t => {
    let cls = "b-mute", txt = t.text, tp = t.tip || "";
    if (t.k === "tenancy") {
      if (c.pool || h?.pool_label) {
        cls = "b-pool";
        if (h?.pool_label) tp = poolBadgeTip(h);
      } else if (c.tenancy === "borrowed" || h?.borrow) {
        const bs = _borrowTagSpec(h?.borrow, now, opts);
        cls = bs ? bs.cls : "b-warn";
        if (bs?.text) txt = bs.text;
        if (bs?.tip) tp = bs.tip;
      } else if (c.tenancy === "ephemeral") {
        cls = "b-acc";
      } else if (c.tenancy === "personal" || c.source === "member") {
        cls = "b-ok";
      } else if (c.tenancy === "owner_shared") {
        cls = "b-info";
      }
    } else if (t.k === "lifetime") {
      cls = (c.deadline || c.lifetime === "ttl" || c.billing === "hourly") ? "b-warn" : "b-mute";
    }
    return `<span class="badge ${cls}${compact}" data-tag-k="${esc(t.k || "")}"${tp ? " " + tip(tp) : ""}>${esc(txt)}</span>`;
  }).join(" ");
}
// 项目暂时没实验（快照的 no_work_since，collect 算）：两个页面同一个标记、同一句说明
const NO_WORK = "暂时没实验";
const noWorkTip = since => `${ts(since)} 起清单里没有待办，worker 上也没有本项目的任务：不占卡，往清单里加任务就接着跑。这时本项目不报主机的事（连不上、磁盘余量、空闲关机风险）`;
const noWorkBadge = since => since ? `<span class="badge b-mute" ${tip(noWorkTip(since))}>${NO_WORK}</span>` : "";
// GPU 利用率（#51）：页面上的利用率文字只从 utilText 出（项目页、工作台、组内页共用）。b 是一张卡的「吃满程度」，或 utilAvg 合起来的几张卡：
// worker 每 10 秒一个样本，只有保活时按 0 算（保活只是占着卡），{now 此刻, m10 近 10 分钟, h1 近 1 小时, cov 1 小时窗口实际覆盖的秒数（worker 刚起时不满）,
// d1 近 24 小时（看板从主机曲线汇的，overview.gpu_busy）, d1cov, ka 此刻只有保活时保活顶出来的原值, how 换掉悬停里的口径说明（组内探针的样本）}；大字取近 10 分钟（#665）。
// 没有 worker 的数据时 b 为空，raw 是探针此刻的值（不到 1 秒的瞬时值，含保活）。返回 {v 大字的数, big 大字, span 大字是多久的平均, ka 只有保活的那句（地方小时只写它）, sub 小字, tip 悬停}
const UTIL_HOW = "保活按 0 算：worker 每 10 秒采一次各卡的利用率，卡上只有保活时记 0（保活只是占着卡）。nvidia-smi 的利用率是有核函数在跑的时间占比";
const pctText = v => v == null ? "—" : Math.round(v) + "%";
// 几张卡合起来（bs 各卡的吃满程度，raws 各卡探针此刻的值）：没有 worker 数据的卡按探针此刻值逐卡补进平均，nprobe 记几张（#54 审查）；
// 近 10 分钟、1 小时有 worker 卡缺（样本不够）就不写那一档，24 小时同样；覆盖时长取有 worker 数据的卡里最短的
function utilAvg(bs, raws = []) {
  const cs = (bs || []).map((b, i) => b?.now != null ? b : raws[i] != null ? {now: raws[i], probe: true} : null).filter(Boolean);
  if (!cs.length) return null;
  const mean = v => v.reduce((a, x) => a + x, 0) / v.length, wk = cs.filter(c => !c.probe), nprobe = cs.length - wk.length;
  if (!wk.length) return {now: mean(cs.map(c => c.now)), probe: true};
  const m = k => wk.some(c => c[k] == null) ? null : mean(cs.map(c => c.probe ? c.now : c[k]));
  const nka = wk.filter(c => c.ka != null).length;
  return {now: mean(cs.map(c => c.now)), m10: m("m10"), h1: m("h1"), d1: nprobe || wk.some(c => c.d1 == null) ? null : mean(wk.map(c => c.d1)),
          cov: Math.min(...wk.map(c => c.cov || 0)), d1cov: Math.min(...wk.map(c => c.d1cov || 0)),
          ka: nka === cs.length ? mean(wk.map(c => c.ka)) : null, nka: nka < cs.length ? nka : 0, nprobe, how: wk[0].how};
}
function utilText(b, raw = null) {
  if (b?.probe) raw = b.now;
  if (b?.now == null || b.probe) return raw == null ? {v: null, big: "—", span: "", ka: "", sub: "", tip: "没有利用率数据"}
    : {v: raw, big: pctText(raw), span: "此刻", ka: "", sub: "", tip: `探针此刻的值 ${pctText(raw)}：不到 1 秒的瞬时值，含保活（worker 没在写状态，没有平均值）`};
  // 大字是近 10 分钟（#665：1 小时跟不上任务起停）；10 分钟样本不够时退回 1 小时，再没有写此刻。近 1 小时只进悬停，且 worker 起满 10 分钟才写（不满时与大字是同一段）
  const h1Span = b.cov >= 3300 ? "近 1 小时" : `近 ${dur(b.cov)}`;
  const v = b.m10 ?? b.h1 ?? b.now;
  const span = b.m10 != null ? (b.cov >= 570 ? "近 10 分钟" : `近 ${dur(b.cov)}`) : b.h1 != null ? h1Span : "此刻";
  const ka = b.ka != null ? `只有保活（顶到 ${pctText(b.ka)}）` : b.nka ? `${b.nka} 张卡只有保活` : "";
  const d1 = b.d1 != null ? `${b.d1cov >= 82800 ? "24 小时" : dur(b.d1cov)} ${pctText(b.d1)}` : "";
  return {v, big: pctText(v), span, ka, sub: [span !== "此刻" ? `此刻 ${pctText(b.now)}` : "", d1, ka].filter(Boolean).join(" · "),
          tip: [`${span === "此刻" ? "此刻" : span + "平均"} ${pctText(v)}`, span !== "此刻" ? `此刻 ${pctText(b.now)}` : "", b.m10 != null && b.h1 != null && b.cov >= 570 ? `${h1Span} ${pctText(b.h1)}` : "",
                d1 ? "近 " + d1 : "", ka, b.nprobe ? `其中 ${b.nprobe} 张卡没有 worker 数据，按探针此刻的值算（不到 1 秒的瞬时值，含保活）` : "", b.how || UTIL_HOW].filter(Boolean).join("\n")};
}
// 项目自己的平均利用率（collect.gpu_mine）：近 24 小时本项目的任务平均把所用的卡用到多少，按 卡数 × 时长 加权
const utilMine = m => m ? {big: pctText(m.util), sub: `本项目近 24 小时 ${pctText(m.util)}`,
  tip: `本项目近 24 小时 ${m.n} 个任务、${(m.card_s / 3600).toFixed(1)} 卡·时，平均把所用的卡用到 ${pctText(m.util)}（各任务运行期间所用卡的平均利用率，按卡数 × 时长加权；同卡有别的任务时是整卡合计）`} : null;
// 一台主机第 i 张卡的吃满程度（主机项的 busy：工作台 overview.gpu_busy 算好，项目快照照搬）
const gpuBusy = (h, i) => (h?.busy || []).find(b => b.i === i) || null;
// 告警给谁看（#142）：每条带 to（项目告警由 collect.alert 定，工作台主机告警由 alertsOf 定）：user 要用户处理、agent 只给实验会话、both 两边都要。
// forUser 给用户的文字（显眼列、算告警数；page 是 both 给用户的那份，没有就是 msg），与 collect.user_alerts 同一口径；forAgent 只给实验会话的
const forUser = al => al.filter(a => a.to !== "agent").map(a => a.page ?? a.msg);
const forAgent = al => al.filter(a => a.to === "agent").map(a => a.msg);
// 告警栏：给用户的进红框；只给实验会话的收进紧跟着的一行「给实验会话的提示」，默认折叠（open 由页面记在本机设置里，details.agal 开合时存）
function alertBox(al, open = false) {
  const u = forUser(al), g = forAgent(al);
  return (u.length ? `<div class="alerts">${u.map(m => `<div>⚠ ${esc(m)}</div>`).join("")}</div>` : "")
    + (g.length ? `<details class="agal sm mut" style="margin:-4px 0 10px;overflow-wrap:anywhere" ${open ? "open" : ""}><summary style="cursor:pointer;padding:2px 0;width:max-content;max-width:100%" `
      + `${tip("实验会话经 labmon wait 收到、自己处理的事（重跑失败的任务、补依赖、挪清单等），不算告警数")}>给实验会话的提示 ${g.length} 条</summary>`
      + `${g.map(m => `<div style="padding:2px 0 2px 14px">· ${esc(m)}</div>`).join("")}</details>` : "");
}
// 主机的名字只有三种写法：短名 hostShort（表格的主机列、小图与时间线的行名、车道名、KPI 的注、项目页顶栏（top:true 去 h.label 末尾括号备注）；直接借来的叫「借 EVA」，其余用 id）；
// 全名 h.label（主机清单里写的，借来的是「节点（借 EVA）」：告警、标题、悬停里的整句话）；组内服务器 fName「使用人（id）」（overview.html）
// pool：项目快照里的算力池；临时实例（source==="ephemeral"）；top:true 供项目页顶栏缩短单机宽度（#473）
const hostShort = (h, {top = false} = {}) => h.pool || h.eph_spec ? h.label || "算力池"
  : h.borrow && !h.borrow.swap ? `借 ${h.borrow.holder}`
  : isEphemeralHost(h) ? (top ? ((h.label || h.id || "").replace(/\s*[（(][^）)]*[）)]\s*$/, "").trim() || h.id) : `临时 ${h.id}`)
  : top ? ((h.label || h.id || "").replace(/\s*[（(][^）)]*[）)]\s*$/, "").trim() || h.id) : h.id;
// 临时实例的规格（唯一入口，#677、#674）：抢卡随机分配、关掉的开不回来，分组与历史按规格不按实例名。
// 规格名只在后端 ephemeral.spec_of / rec_spec 生成（主机条目、刚结束记录与项目快照都带 spec），这里只读；没带 spec 的旧快照退回 accel
const ephemeralSpec = h => String(h?.spec || h?.accel || "未知规格");
// 临时实例已关闭（离线或已释放，#674）：项目页时间线上不再单占一行，历史任务按 ephemeralSpec 归组（工作台的 hosts 里已经只有在线的，#677）
const ephemeralClosed = h => !!(isEphemeralHost(h) && !(h.worker_up ?? h.ok));
// 临时主机阶段元数据与唯一判定（两页共用，#576、#786）：provisioning/staging/running/postprocess/grace
const EPHEMERAL_PHASES = {
  provisioning: {label: "抢卡中", badgeCls: "b-warn", tip: "临时主机正在抢卡/分配实例，暂停 noprogress 告警与 ETA 推演"},
  staging:      {label: "准备中", badgeCls: "b-warn", tip: "临时主机正在拉取数据/权重或安装依赖，暂停 noprogress 告警与 ETA 推演"},
  running:      {label: "运行中", badgeCls: "b-ok",   tip: "临时主机正式运行中，按进度推演 ETA 与判定停滞"},
  postprocess:  {label: "收尾中", badgeCls: "b-info", tip: "任务显式声明进入 CPU 收尾阶段（如核验/打包），20 分钟内豁免 gpu_idle 并暂停 noprogress 与 ETA 推演；超时后恢复 gpu_idle 告警"},
  grace:        {label: "保修中", badgeCls: "b-warn", tip: "临时主机处于失败热停保修期，暂停 noprogress 告警与 ETA 推演"},
};
function ephemeralPhase(obj) {
  const raw = obj?.phase;
  if (!raw || typeof raw !== "string") return null;
  const k = raw.trim().toLowerCase();
  const meta = EPHEMERAL_PHASES[k];
  return meta ? {key: k, ...meta} : null;
}
function ephemeralPhaseBadge(obj) {
  const ph = ephemeralPhase(obj);
  if (!ph || ph.key === "running") return "";
  return `<span class="badge ${ph.badgeCls}" ${tip(ph.tip)}>${esc(ph.label)}</span>`;
}
// 临时主机失败热停保修状态（两页共用，#570）：仅在线且带有效 grace_until 时生效，复用 dur() 与 ts()
function ephemeralGrace(h, now) {
  if (!isEphemeralHost(h)) return null;
  const up = !!(h?.worker_up ?? h?.ok);
  if (!up || h?.released) return null;
  if (h?.grace_until == null || !Number.isFinite(Number(h.grace_until))) return null;
  const until = Number(h.grace_until);
  const ref = now != null ? Number(now) : (typeof D !== "undefined" && D?.generated != null ? Number(D.generated) : Date.now() / 1000);
  const rem = Math.max(0, until - ref);
  const text = rem > 0 ? `失败保修中（剩余 ${dur(rem)}，可点停止实例提前止损）` : "失败保修即将到期（可点停止实例提前止损）";
  const short = rem > 0 ? `失败保修 剩 ${dur(rem)}` : "失败保修到期";
  return {until, rem, text, short};
}
// 临时主机同 host_id 多任务交棒待命状态（两页共用，#578）：仅在线、未释放、非保修态且带有效 handover_until 时生效
function ephemeralHandover(h, now) {
  if (!isEphemeralHost(h)) return null;
  const up = !!(h?.worker_up ?? h?.ok);
  if (!up || h?.released || ephemeralGrace(h, now)) return null;
  if (h?.handover_until == null || !Number.isFinite(Number(h.handover_until))) return null;
  const until = Number(h.handover_until);
  const ref = now != null ? Number(now) : (typeof D !== "undefined" && D?.generated != null ? Number(D.generated) : Date.now() / 1000);
  const rem = Math.max(0, until - ref);
  const text = rem > 0 ? `交棒待命中（剩余 ${dur(rem)}，等待下一条任务接入）` : "交棒等待即将超时";
  const short = rem > 0 ? `待交棒 ${dur(rem)}` : "交棒超时";
  return {until, rem, text, short};
}
// 在途平台操作状态唯一判定与渲染（两页共用，#562）：主机处于平台操作且暂时连不上时，用温和琥珀色徽标替代红色掉线报错
function hostOpLabel(h) {
  if (!h) return "";
  if (h.op_label) return String(h.op_label);
  if (h.health?.state === "renew") return String(h.health.why || "维护中");
  return "";
}
const hostOpTip = h => {
  const lbl = hostOpLabel(h);
  return lbl ? `${lbl}：平台操作期间暂时连不上是预期的，完成后自动恢复` : "";
};
function hostOpBadge(h) {
  const lbl = hostOpLabel(h);
  return lbl ? `<span class="badge b-warn" ${tip(hostOpTip(h))}>${esc(lbl)}</span>` : "";
}
// 主机状态唯一实现（#690 U3a）：全站统一 5 个状态词（在跑 / 空闲 / 准备中 / 暂停接新 / 掉线），取代 workerBadge、ephemeralState 与 navModel 内联状态
const HOST_STATE_WORDS = Object.freeze(["在跑", "空闲", "准备中", "暂停接新", "掉线"]);
function hostState(h, now) {
  const c = hostCaps(h), isEph = c.source === "ephemeral";
  const ref = now != null ? Number(now) : (typeof D !== "undefined" && D?.generated != null ? Number(D.generated) : Date.now() / 1000);
  const up = isEph ? !!(h?.worker_up ?? h?.ok) : (h?.worker_up != null ? !!h.worker_up : !!h?.ok);
  const opL = !isEph ? hostOpLabel(h) : "";
  const st = h?.status;
  const hasRunN = h != null && h.running_n != null;
  const runN = st ? ((st.running || []).length + (st.external || []).length)
    : hasRunN ? Number(h.running_n)
    : 0;
  if (h?.lan_off) {
    return {code: "down", label: "掉线", cls: "b-mute", dot: "var(--faint)", detail: "本机不在内网", tip: "本机不在内网，下面是离开前的数据"};
  }
  if (h?.returned) {
    return {code: "down", label: "掉线", cls: "b-mute", dot: "var(--faint)", detail: "已归还", tip: `已归还${h.returned ? `（${ts(h.returned)}）` : ""}，不再连接`};
  }
  if (isEph && !up) {
    if (h?.released) {
      const why = h.release_reason || "已正常释放";
      return {code: "down", label: "掉线", cls: "b-mute", dot: "var(--faint)", detail: "已释放", kind: "released", tip: `临时实例已释放：${why}`};
    }
    const why = h?.health?.why || h?.error || "临时实例已离线";
    const bad = !!(h?.health?.why || (h?.error && h.error !== "临时主机已离线" && h.error !== "已离线"));
    return {code: "down", label: "掉线", cls: bad ? "b-bad" : "b-mute", dot: bad ? "var(--bad)" : "var(--faint)", detail: "已离线", kind: "down", tip: why};
  }
  if (!isEph && h?.error && opL) {
    return {code: "prep", label: "准备中", cls: "b-warn", dot: "var(--warn)", detail: opL, tip: hostOpTip(h)};
  }
  if (!isEph && h?.error) {
    return {code: "down", label: "掉线", cls: "b-bad", dot: "var(--bad)", detail: "连不上", tip: String(h.error)};
  }
  if (!isEph && h?.worker_slow) {
    const ageTxt = h.age != null ? `（${dur(h.age)}未更新）` : "";
    return {code: "prep", label: "准备中", cls: "b-warn", dot: "var(--warn)", detail: `worker 慢${ageTxt}`, tip: `worker 慢${ageTxt}：worker 进程${st?.pid ? ` PID ${st.pid}` : ""}在，这一轮还没写完状态；看板不替换它`};
  }
  if (!isEph && ((h && "status" in h && !st) || h?.worker_none)) {
    return {code: "down", label: "掉线", cls: "b-mute", dot: "var(--bad)", detail: "无 worker", tip: "尚未部署或未拉起 worker"};
  }
  if (!isEph && !up) {
    const ageTxt = h?.age != null ? `（${dur(h.age)}未更新）` : "";
    return {code: "down", label: "掉线", cls: "b-bad", dot: "var(--bad)", detail: `worker 不在${ageTxt}`, tip: h?.error || `worker 不在${ageTxt}`};
  }
  if (opL) {
    return {code: "prep", label: "准备中", cls: "b-warn", dot: "var(--warn)", detail: opL, tip: hostOpTip(h)};
  }
  if (isEph) {
    const gr = ephemeralGrace(h, ref);
    if (gr) return {code: "prep", label: "准备中", cls: "b-warn", dot: "var(--warn)", detail: gr.short, kind: "grace", grace: gr, tip: `${gr.text}\n保修截止：${ts(gr.until)}`};
    const ph = ephemeralPhase(h);
    if (ph && ph.key !== "running") {
      const ageLine = h?.age != null ? `\n${Math.round(h.age)} 秒前上报` : "";
      if (ph.key === "postprocess") {
        return {code: "run", label: "在跑", cls: ph.badgeCls, dot: "var(--ok)", detail: ph.label, kind: "phase", phase: ph.key, tip: `${ph.tip}${ageLine}`};
      }
      return {code: "prep", label: "准备中", cls: ph.badgeCls, dot: "var(--warn)", detail: ph.label, kind: "phase", phase: ph.key, tip: `${ph.tip}${ageLine}`};
    }
  }
  const drainWhys = [];
  if (h?.want_stop) drainWhys.push("已下发停止，等待下次心跳释放");
  if (h?.borrow?.returning) drainWhys.push("借用归还中，不再放新任务");
  if ((st?.overrides || []).some(o => o.kind === "drain") || h?.draining) drainWhys.push("drain 中，不再放新任务");
  if (st?.gate?.on || h?.mem_gate) drainWhys.push("内存闸门已触发，暂停放行新任务");
  if (st?.disk_gate?.on || h?.work_disk?.disk_gate?.on || h?.disk_gate) drainWhys.push(st?.disk_gate?.why || h?.work_disk?.disk_gate?.why || "本地工作盘空间不足，已暂停放行新任务");
  if (drainWhys.length) {
    return {code: "draining", label: "暂停接新", cls: "b-warn", dot: "var(--warn)", detail: drainWhys[0], tip: drainWhys.join("\n")};
  }
  if (isEph) {
    const ho = ephemeralHandover(h, ref);
    if (ho && !runN) {
      return {code: "idle", label: "空闲", cls: "b-info", dot: "var(--ok)", detail: ho.short, kind: "handover", handover: ho, tip: `${ho.text}\n交棒截止：${ts(ho.until)}`};
    }
    const agePart = h?.age != null ? `，${Math.round(h.age)} 秒前上报` : "";
    if (runN > 0 || (h?.ok && !(h && "status" in h) && !hasRunN)) {
      return {code: "running", label: "在跑", cls: "b-ok", dot: "var(--ok)", detail: runN ? `运行 ${runN}` : "在线", kind: "online", tip: `临时实例在线${agePart}`};
    }
    return {code: "idle", label: "空闲", cls: "b-ok", dot: "var(--ok)", detail: "空闲", kind: "online", tip: `临时实例在线且当前空闲${agePart}`};
  }
  const pidPart = st?.pid ? `PID ${st.pid}，` : "";
  const agePart = h?.age != null ? `${Math.round(h.age)} 秒前更新` : "在线";
  if (runN > 0 || (h?.ok && !(h && "status" in h) && !hasRunN && (h.gpu_procs || []).length > 0)) {
    return {code: "running", label: "在跑", cls: "b-ok", dot: "var(--ok)", detail: runN ? `运行 ${runN}` : "在跑", tip: `${pidPart}${agePart}${runN ? `，运行 ${runN} 个任务` : ""}`};
  }
  return {code: "idle", label: "空闲", cls: "b-ok", dot: "var(--ok)", detail: "空闲", tip: `${pidPart}${agePart}，当前空闲`};
}
function hostStateBadge(h, now, {compact = false} = {}) {
  const st = hostState(h, now);
  return `<span class="badge ${st.cls}${compact ? " tag-sm" : ""}" data-hstate="${esc(st.code)}" ${tip(st.tip)}>${esc(st.label)}</span>`;
}
// 临时主机单实例 CU/hr 速率（唯一实现，#386）：总览、主机页、项目页与「我的 Colab」抽屉/账号页共用
const ephemeralRateText = h => h?.cu_rate != null ? `约 ${h.cu_rate} CU/hr` : "";
const ephemeralRateHtml = (h, cls = "mut") => {
  const t = ephemeralRateText(h);
  return t ? `<span${cls ? ` class="${cls}"` : ""}>${esc(t)}</span>` : "";
};
// 临时主机 24h 参考上限与已跑时长（唯一实现，#281、#366、#561）：
// 在线按 now 递增并给出参考释放时刻 started_at + 24h；已结束按停机/最后心跳时刻冻结为「共跑 Xh」
const EPHEMERAL_MAX_H = 24, EPHEMERAL_MAX_S = EPHEMERAL_MAX_H * 3600;
function ephemeralTtlEnd(h) {
  if (!isEphemeralHost(h)) return null;
  const up = !!(h?.worker_up ?? h?.ok);
  if (!up || h?.released) return null;
  if (h?.ttl_end != null && Number.isFinite(Number(h.ttl_end))) return Number(h.ttl_end);
  const s = h?.started_at || h?.status?.info?.started;
  return s && Number.isFinite(Number(s)) && Number(s) > 0 ? Number(s) + EPHEMERAL_MAX_S : null;
}
function ephemeralUptime(h, now) {
  const s = h?.started_at || h?.status?.info?.started;
  if (!s || !now) return {html: `<span class="mut">临时实例</span>`, tip: "推模式临时实例（无固定租期）", end: null, rem: null};
  const up = !!(h?.worker_up ?? h?.ok);
  const endT = up ? now : (h?.health?.since || h?.down_at || h?.status?.t || now);
  const span = Math.max(0, endT - s);
  const hrs = span / 3600;
  const hTxt = hrs < 10 ? hrs.toFixed(1) : Math.round(hrs);
  if (!up) {
    const st = hostState(h, now);
    return {
      html: `<span class="mut">共跑 ${hTxt}h</span>`,
      tip: `实例 ${ts(s)} 启动，${st.detail || st.label}于 ${ts(endT)}（共运行 ${dur(span)}）`,
      end: null,
      rem: null,
    };
  }
  const end = ephemeralTtlEnd(h), rem = end != null ? end - now : null;
  const txt = `已跑 ${hTxt}h / ${EPHEMERAL_MAX_H}h`;
  const col = hrs >= 23 ? "color:var(--bad);font-weight:600" : hrs >= 20 ? "color:var(--warn);font-weight:600" : "";
  const ttlPart = end != null ? `，参考 ${EPHEMERAL_MAX_H}h 释放时刻 ${ts(end)}（${rem > 0 ? `剩余约 ${dur(rem)}` : `已达 ${EPHEMERAL_MAX_H}h 参考上限`}）` : "";
  return {
    html: `<span${col ? ` style="${col}"` : ""}>${txt}</span>`,
    tip: `实例 ${ts(s)} 启动，已运行 ${dur(span)}${ttlPart}（临时实例最长连续运行参考 ${EPHEMERAL_MAX_H}h，请确保重要产物及时同步云盘）`,
    end,
    rem,
  };
}
// 租期与到期剩余时间格式化唯一实现（#690 U3a / #723，原 core.js 上移至 common.js 供工作台、平台页、项目页与 expiryOf 共用）：
// leaseLeft 剩余秒数；leaseSoon 默认一天内到期或已过（支持自定义 soonS）；leaseRem 纯文字「剩 X」/「已过」；
// leaseText 主机的「租期剩 X」（没登记租期给空）；leaseHtml 带配色的唯一出口：数字加粗，leaseSoon 标红（可配 warnS 分黄红），pre 为前缀
const _leaseNow = now => now != null ? Number(now) : (typeof D !== "undefined" && D?.generated != null ? Number(D.generated) : Date.now() / 1000);
const leaseLeft = (end, now) => end - _leaseNow(now);
const leaseSoon = (end, now, soonS) => !!end && (soonS != null ? leaseLeft(end, now) < soonS : leaseLeft(end, now) < 86400);
const leaseRem = (end, now) => leaseLeft(end, now) > 0 ? `剩 ${dur(leaseLeft(end, now))}` : "已过";
const leaseText = (h, now) => !h?.lease_end ? "" : "租期" + leaseRem(h.lease_end, now);
const leaseHtml = (end, pre = "", {now, soonS, warnS = 0} = {}) => { const rem = leaseLeft(end, now); return rem > 0 ? `${esc(pre)}剩 <b style="${leaseSoon(end, now, soonS) ? (warnS && rem > warnS ? "color:var(--warn)" : "color:var(--bad)") : ""}">${esc(dur(rem))}</b>` : `<b style="color:var(--bad)">${esc(pre)}已过</b>`; };
// 统一到期原语（#690 U3a）：租期、外平台、借用约定与临时实例 24h 上限一处计算并复用唯一 leaseLeft/leaseSoon/leaseRem/leaseHtml，时间线只画一种到期线
function expiryOf(h, now) {
  if (!h || typeof h !== "object") return null;
  const c = hostCaps(h);
  const ref = _leaseNow(now);
  let t = null, kind = "", kindLabel = "", pre = "", act = "", soonS, warnS = 0, extraTip = "";
  if (c.lifetime === "ttl" || c.source === "ephemeral") {
    const ttl = ephemeralTtlEnd(h);
    if (ttl != null) {
      t = ttl; kind = "ttl"; kindLabel = `${EPHEMERAL_MAX_H}h 上限`; pre = `${EPHEMERAL_MAX_H}h `; act = "保存产物"; soonS = 4 * 3600; warnS = 3600;
      extraTip = `\n临时实例最长连续运行参考 ${EPHEMERAL_MAX_H}h，请提前确认重要产物已同步云盘，临近上限勿再开长任务`;
    }
  } else {
    const bCut = h.borrow && (h.borrow.cutoff || h.borrow.until) ? Number(h.borrow.cutoff || h.borrow.until) : null;
    const lEnd = h.lease_end != null && Number.isFinite(Number(h.lease_end)) ? Number(h.lease_end) : null;
    if (bCut != null && (lEnd == null || bCut <= lEnd)) {
      t = bCut; kind = "borrow"; kindLabel = h.borrow.swap ? "换回截止" : "归还截止"; pre = h.borrow.swap ? "换回" : "归还";
      act = h.borrow.swap ? "换回" : "归还";
      extraTip = "\n" + borrowText(h.borrow, ref);
    } else if (lEnd != null) {
      t = lEnd;
      const isExt = c.platform_ops === "remind";
      kind = isExt ? "external" : "lease";
      kindLabel = isExt ? "外租到期" : "租期到期";
      pre = isExt ? "外租" : "租期";
      act = isExt ? "外平台续租" : "续租";
      if (isExt) extraTip = "\n外平台租用主机，看板仅做租期提醒与截止准入，请前往外平台手动续租";
    }
  }
  if (t == null || !Number.isFinite(t)) return null;
  const rem = leaseLeft(t, ref), overdue = rem <= 0, soon = leaseSoon(t, ref, soonS);
  const remTxt = leaseRem(t, ref);
  const text = pre + remTxt;
  const html = leaseHtml(t, pre, {now: ref, soonS, warnS});
  const tipStr = `${hostShort(h)} ${kindLabel}：${ts(t)}（${remTxt}）${extraTip}`;
  return {t, kind, kindLabel, pre, rem, soon, soonS, warnS, overdue, act, text, html, tip: tipStr};
}
function expiryHtml(h, now, {pre = true} = {}) {
  const ex = expiryOf(h, now);
  if (!ex) return "";
  const inner = pre ? ex.html : leaseHtml(ex.t, "", {now: _leaseNow(now), soonS: ex.soonS, warnS: ex.warnS});
  return `<span class="nw" data-expiry-kind="${esc(ex.kind)}" ${tip(ex.tip)}>${inner}</span>`;
}
function expiryLine(h, y, hh, c, now) {
  const ex = expiryOf(h, now);
  if (!ex || ex.t < c.t0 || ex.t > c.t1) return "";
  c.seen.add("expiry");
  const x = c.X(ex.t);
  return `<line class="tl-expiry" data-expiry-kind="${esc(ex.kind)}" x1="${x}" x2="${x}" y1="${y}" y2="${y + hh}" stroke="var(--bad)" stroke-dasharray="4 3" stroke-width="1.5"/>`
    + `<rect class="tl-expiry-hit" x="${x - 4}" y="${y}" width="8" height="${hh}" fill="transparent" ${tip(ex.tip)}/>`;
}
function expiryLegend() {
  return ["expiry", "到期截止", tlSw(`<line x1="6" x2="6" y1="0" y2="12" stroke="var(--bad)" stroke-dasharray="4 3" stroke-width="1.5"/>`, 12),
    "主机到期截止线（租期、外平台租期、借用归还截止与临时实例 24h 上限）"];
}
// 统一磁盘行原语（#690 U3a）：共享盘、本机盘、临时盘共用同一种进度条与一致文案
function diskLine(h, opts = {}) {
  if (!h || typeof h !== "object") return null;
  const c = hostCaps(h), hk = c.home?.[0] || "shared", compact = !!opts.compact;
  const fmtGb = v => v == null || isNaN(v) ? "—" : v >= 100 ? String(Math.round(v)) : (+v).toFixed(1);
  const mkBar = (usedPct, bad) => segBar([{w: Math.max(0, Math.min(100, usedPct || 0)), bg: bad ? "var(--bad)" : "var(--accent)"}], {cls: "bar xs"});
  if (hk === "ephemeral") {
    const stos = h.storage || h.mounts || [];
    if (!stos.length) {
      return {kind: "ephemeral", scope: "实例结束清空", warn: false, gate: false, text: "临时盘 · 实例结束清空",
        html: `<span class="dline" data-disk-kind="ephemeral"><span class="dl-v mut">待上报</span><span class="dl-sc mut">实例结束清空</span></span>`, tip: "临时盘（实例结束清空）"};
    }
    const loc = stos.find(x => x.kind !== "cloud") || stos[0];
    const cld = stos.find(x => x.kind === "cloud");
    const tot = Number(loc.total_gb) || 0, av = Number(loc.avail_gb) || 0;
    const pctUsed = tot > 0 ? 100 * Math.max(0, tot - av) / tot : 0;
    const cldLow = !!(cld && Number(cld.avail_gb) < 1);
    const warn = cldLow || (loc.kind === "cloud" && av < 1);
    const scope = "实例结束清空";
    const valTxt = compact ? `剩 ${fmtGb(av)}G` : `剩 ${fmtGb(av)} / ${fmtGb(tot)} GiB`;
    const cldTxt = cld && cld !== loc ? ` · ${esc(cld.label || "云盘")} 剩 ${fmtGb(cld.avail_gb)}G` : "";
    const tipStr = stos.map(x => `${x.label || x.path}（${x.kind === "cloud" ? "云盘，不随实例清空" : "实例临时盘，结束清空"}）：剩 ${fmtGb(x.avail_gb)} / ${fmtGb(x.total_gb)} GiB`).join("\n");
    return {kind: "ephemeral", scope, freeGb: av, totalGb: tot, pct: pctUsed, warn, gate: false,
      text: `${valTxt} · ${scope}`,
      html: `<span class="dline" data-disk-kind="ephemeral" ${tip(tipStr)}>${mkBar(pctUsed, warn)}<span class="dl-v num" style="${warn ? "color:var(--bad);font-weight:600" : ""}">${esc(valTxt)}${cldTxt}</span><span class="dl-sc mut">${scope}</span></span>`,
      tip: tipStr};
  }
  if (hk === "local") {
    const wd = opts.workDisk || h.work_disk || null;
    const scope = "仅这一台";
    if (!wd) {
      const m0 = (h.mounts || [])[0];
      if (m0) {
        const tot = Number(m0.total_gb) || 0, av = Number(m0.avail_gb) || 0, pctUsed = tot > 0 ? 100 * Math.max(0, tot - av) / tot : 0;
        const warn = m0.min_gb != null && av < m0.min_gb;
        const valTxt = compact ? `剩 ${fmtGb(av)}G` : `剩 ${fmtGb(av)} / ${fmtGb(tot)} GiB`;
        const tipStr = `${m0.path || ""}：本机盘（${scope}），剩 ${fmtGb(av)} / ${fmtGb(tot)} GiB`;
        return {kind: "local", scope, freeGb: av, totalGb: tot, pct: pctUsed, warn, gate: false, text: `${valTxt} · ${scope}`,
          html: `<span class="dline" data-disk-kind="local" ${tip(tipStr)}>${mkBar(pctUsed, warn)}<span class="dl-v num" style="${warn ? "color:var(--bad);font-weight:600" : ""}">${esc(valTxt)}</span><span class="dl-sc mut">${scope}</span></span>`, tip: tipStr};
      }
      const tipStr = "独立本机盘（仅这一台），不共享集群盘，等待首次扫描";
      return {kind: "local", scope, warn: false, gate: false, text: `待扫描 · ${scope}`,
        html: `<span class="dline" data-disk-kind="local" ${tip(tipStr)}><span class="dl-v mut">—</span><span class="dl-sc mut">${scope}</span></span>`, tip: tipStr};
    }
    const tot = (Number(wd.total) || 0) / (1024 ** 3), av = (Number(wd.free) || 0) / (1024 ** 3);
    const pctUsed = tot > 0 ? 100 * Math.max(0, tot - av) / tot : 0;
    const gate = !!(wd.disk_gate?.on || h.status?.disk_gate?.on);
    const warn = gate || !!wd.low;
    const valTxt = (gate ? "闸门 · " : "") + (compact ? `剩 ${fmtGb(av)}G` : `剩 ${fmtGb(av)} / ${fmtGb(tot)} GiB`);
    const tipStr = `${wd.root || h.data_root || "本机工作盘"}（${scope}，持久保存）：剩 ${fmtGb(av)} / ${fmtGb(tot)} GiB${gate ? "\n磁盘闸门已触发，已暂停放行新任务" : ""}`;
    return {kind: "local", scope, freeGb: av, totalGb: tot, pct: pctUsed, warn, gate, text: `${valTxt} · ${scope}`,
      html: `<span class="dline" data-disk-kind="local" ${tip(tipStr)}>${mkBar(pctUsed, warn)}<span class="dl-v num" style="${warn ? "color:var(--bad);font-weight:600" : ""}">${esc(valTxt)}</span><span class="dl-sc mut">${scope}</span></span>`, tip: tipStr};
  }
  const dk = opts.shared?.dk || opts.shared || null;
  const allH = opts.hosts || (typeof D !== "undefined" ? D?.hosts : null) || [];
  const wh = c.home?.[1] || "";
  const peers = allH.filter(x => x && x.id !== h.id && hostCaps(x).home?.[0] === "shared" && (!wh || hostCaps(x).home?.[1] === wh));
  const scope = peers.length ? `与 ${peers.slice(0, 2).map(x => hostShort(x)).join("、")}${peers.length > 2 ? ` 等 ${peers.length} 台` : ""}互通` : "共享盘";
  if (dk && dk.total != null) {
    const tot = Number(dk.total) || 0, av = Number(dk.free) || 0, pctUsed = tot > 0 ? 100 * Math.max(0, tot - av) / tot : 0;
    const warn = dk.warn_gb != null && av < dk.warn_gb;
    const eta = dk.eta_days != null && dk.eta_days < 7 ? ` · ${dk.eta_days}天满` : "";
    const valTxt = compact ? `剩 ${fmtGb(av)}G${eta}` : `剩 ${fmtGb(av)} / ${fmtGb(tot)} GiB${eta}`;
    const tipStr = `共享盘${dk.path ? `（${dk.path}）` : ""} · ${scope}：剩 ${fmtGb(av)} / ${fmtGb(tot)} GiB${dk.eta_days != null ? `，约 ${dk.eta_days} 天满` : ""}`;
    return {kind: "shared", scope, freeGb: av, totalGb: tot, pct: pctUsed, warn, gate: false, text: `${valTxt} · ${scope}`,
      html: `<span class="dline" data-disk-kind="shared" ${tip(tipStr)}>${mkBar(pctUsed, warn)}<span class="dl-v num" style="${warn ? "color:var(--bad);font-weight:600" : ""}">${esc(valTxt)}</span><span class="dl-sc mut">${esc(scope)}</span></span>`, tip: tipStr};
  }
  const m0 = (h.mounts || [])[0];
  if (m0) {
    const tot = Number(m0.total_gb) || 0, av = Number(m0.avail_gb) || 0, pctUsed = tot > 0 ? 100 * Math.max(0, tot - av) / tot : 0;
    const warn = m0.min_gb != null && av < m0.min_gb;
    const valTxt = compact ? `剩 ${fmtGb(av)}G` : `剩 ${fmtGb(av)} / ${fmtGb(tot)} GiB`;
    const tipStr = `${m0.path || "共享盘"}（${scope}）：剩 ${fmtGb(av)} / ${fmtGb(tot)} GiB`;
    return {kind: "shared", scope, freeGb: av, totalGb: tot, pct: pctUsed, warn, gate: false, text: `${valTxt} · ${scope}`,
      html: `<span class="dline" data-disk-kind="shared" ${tip(tipStr)}>${mkBar(pctUsed, warn)}<span class="dl-v num" style="${warn ? "color:var(--bad);font-weight:600" : ""}">${esc(valTxt)}</span><span class="dl-sc mut">${esc(scope)}</span></span>`, tip: tipStr};
  }
  return null;
}
// 个人 Colab CU 到期提醒（#281、#700、#742）：lot 是服务端批次账（ephemeral.colab_lots）里最近到期的一批 {cu, exp_date, pre, sub?, grant_date?}；
// 没有 lot 时（还没开始记账）按手填的 expireAt 提醒整份余额
function colabExpireInfo(expireAt, nowSec, lot) {
  if (lot) expireAt = lot.exp_date;
  if (!expireAt || typeof expireAt !== "string") return null;
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(expireAt.trim());
  if (!m) return null;
  const target = new Date(+m[1], +m[2] - 1, +m[3], 23, 59, 59).getTime() / 1000;
  const days = Math.floor((target - (nowSec || Date.now() / 1000)) / 86400);
  const what = lot ? (lot.sub ? `最近一批 ${lot.cu} CU ` : `最近一批约 ${lot.cu} CU `) : "";
  const src = lot && lot.sub
    ? (lot.grant_date ? `按月度订阅推算的批次（${lot.grant_date} 发放 + 90 天到期，FIFO 逆序反推）` : "按月度订阅推算的批次（发放后 90 天到期，FIFO 逆序反推）")
    : (lot && !lot.pre ? "按余额上升推算的发放批次：发放后 90 天到期、先用最早的一批（以 Colab 页面为准，同步间隔长时日期是约数）"
      : (lot ? "开始记账前的余额，到期日是手填的" : "手动填写的到期/刷新日"));
  const tipText = `${src}：${expireAt}`;
  if (days < 0) return {text: `${what}已过期 ${-days} 天（${expireAt}）`, level: "bad", tip: tipText};
  if (days === 0) return {text: `${what}今日到期（${expireAt}）`, level: "bad", tip: tipText};
  if (days <= 3) return {text: `${what}${days} 天后到期（${expireAt}）`, level: "warn", tip: tipText};
  return {text: lot ? `${what}${expireAt} 到期（剩 ${days} 天）` : `到期 ${expireAt}（剩 ${days} 天）`, level: null, tip: tipText};
}
// 个人 Colab 同步快照过时提示（#520）：判定只在服务端 ephemeral.colab_sync_stale（告警 ephemeral_unmonitored 同一口径，#676），
// 这里只读快照里的 c.sync_stale（{reason: "ended" | "age", age_s}）拼悬停文字；已归零的静止快照服务端不标过时
function colabSyncStale(c) {
  const ss = c?.sync_stale;
  if (!ss || c.updated == null) return null;
  const upd = Number(c.updated);
  const hist = [
    c.rate != null ? `速率 ${c.rate} CU/hr` : "",
    c.active != null ? `活跃 ${c.active} 台` : "",
  ].filter(Boolean).join("，");
  const reason = ss.reason === "ended" ? "ended" : "age";
  const tipText = reason === "ended"
    ? `上次同步于 ${tsNear(upd)}${hist ? `（当时记录：${hist}）` : ""}，此后 Colab 实例已结束且当前无在线实例；运行 labmon colab sync 刷新（如浏览器另开独立运行时以实际为准）`
    : `上次同步于 ${tsNear(upd)}（已过 ${dur(Number(ss.age_s) || 0)}${hist ? `，当时记录：${hist}` : ""}）；运行 labmon colab sync 刷新真实余额与速率`;
  return {stale: true, reason, tip: tipText};
}
// 个人 Colab 当前应展示的到期信息（唯一实现，#700、#775）：优先服务端批次账 next_lot，其次受 pre_open 门控的手填 expire_at
function colabExpireFor(c, nowSec) {
  if (!c) return null;
  return c.next_lot ? colabExpireInfo(null, nowSec, c.next_lot) : (c.pre_open !== false ? colabExpireInfo(c.expire_at, nowSec) : null);
}
// 个人 Colab 额度摘要项（唯一实现，#364、#520）：总览摘要条与「我的 Colab」抽屉/子页共用，避免重复拼接
function colabStatItems(c, nowSec) {
  if (!c) return [];
  const exp = colabExpireFor(c, nowSec);
  const st = colabSyncStale(c);
  const balHtml = c.balance != null
    ? (st ? `<span ${tip(`上次同步于 ${tsNear(c.updated)} 的余额`)}>剩余 <b>${c.balance} CU</b></span>` : `剩余 <b>${c.balance} CU</b>`)
    : "";
  return [
    balHtml,
    st ? `<span class="mut" ${tip(st.tip)}>快照已过时 · 运行 <code>labmon colab sync</code> 刷新</span>`
       : (c.rate != null ? `速率 <b>${c.rate} CU/hr</b>` : ""),
    st ? "" : (c.active != null ? `活跃 <b>${c.active}</b> 台` : ""),
    exp ? `<span${exp.level ? ` style="color:var(--${exp.level});font-weight:600"` : ""} ${tip(exp.tip)}>${esc(exp.text)}</span>` : "",
    c.updated ? `<span class="mut">更新于 ${tsNear(c.updated)}</span>` : "",
  ].filter(Boolean);
}
// 车道名：车道的 label（采集时按主机编号的“车道 N”，接可选的用途），后面接清单名（清单文件名去掉扩展名，#47：登记多了好认），
// 页面上有几台真主机时前面加主机短名。lane {host: 主机 id, label, queue?: 清单路径}，hosts 是页面上的主机表；laneLabel 不带主机（时间线行挂在主机表头下面）。
// 算力池（#89）不是主机、不算进“几台”：池里的共享车道总写「算力池」在前，免得和真主机的“车道 1”混在一起
const laneQ = lane => lane.queue ? lane.queue.replace(/^.*\//, "").replace(/(.)\.[^.]*$/, "$1") : "";
const laneLabel = lane => lane.label + (lane.queue ? " · " + laneQ(lane) : "");
// laneLabel 截到 px 宽（时间线左栏，#108、#760）：「车道 N · 」原样留着，清单名省略中间，头上的 gpu_/cpu_ 与尾上区分清单的序号都看得到；
// 前缀占了一大半时（窄屏）只留「车道 N」与清单名的末段。可用宽度足够时始终完整保留 tail（如“（待认领 150）”），只截断清单名正文
const laneFit = (lane, px, tail = "") => {
  const q = laneQ(lane), pre = lane.label + (q ? " · " : ""), body = pre + q, full = body + tail;
  if (textW(full) <= px) return full;
  const tw = tail ? textW(tail) : 0, keepTail = !!tail && px - tw > charW("…") + 6;
  const n = (keepTail ? px - tw : px) - charW("…");  // fit 省略中间时头尾各占一半，省略号另算
  const rest = keepTail ? q : q + tail, base = keepTail ? body : full, suf = keepTail ? tail : "";
  if (!q || textW(lane.label) + 20 > n) return fit(base, n, true) + suf;     // 连「车道 N」加清单名末尾三个字都放不下
  if (textW(pre) <= n / 2) return fit(rest, n, pre) + suf;
  const end = [...rest];
  let w = textW(lane.label), i = end.length;
  while (i > 0 && w + charW(end[i - 1]) <= n) w += charW(end[--i]);
  return lane.label + "…" + end.slice(i).join("") + suf;
};
const laneName = (lane, hosts) => {
  const h = hosts.find(x => x.id === lane.host);
  return (lane.pool || h?.pool || hosts.filter(x => !x.pool).length > 1 ? hostShort(h || (lane.pool ? {pool: true} : {id: lane.host})) + " " : "") + laneLabel(lane);
};
// 按估计字宽截断（中文约 12px，其余约 6.6px），超出加省略号。mid 时头尾各留一半、省略中间（任务名能区分的种子、变体常在结尾）；
// mid 是字符串时它是原样留着的前缀（如“⏸ ”、项目名），后面的再省略中间
const charW = c => c.charCodeAt(0) > 0x2e80 ? 12 : 6.6;
const textW = s => [...String(s)].reduce((w, c) => w + charW(c), 0);     // 按同一估计算的整串宽度（px）
function fit(s, px, mid = false) {
  const cw = charW;
  if (typeof mid === "string") return mid + fit(s, px - textW(mid), true);
  const a = [...String(s)];
  let w = 0, i = 0;
  while (i < a.length && (w += cw(a[i])) <= px) i++;
  if (i === a.length) return a.join("");
  if (!mid) return a.slice(0, i).join("") + "…";
  let h = 0, t = 0, b = a.length;
  for (i = 0; h + cw(a[i]) <= px / 2; i++) h += cw(a[i]);
  while (t + cw(a[b - 1]) <= px / 2) t += cw(a[--b]);
  return a.slice(0, i).join("") + "…" + a.slice(b).join("");
}

/* ---------- 时间线（项目页与工作台共用）：视图（预设窗口、拖动、缩放）、刻度、里程碑与现在线、任务条与占用条 ---------- */
// 预设窗口：相对现在的小时数（近景按现在前后的任务定宽，见 tlFit；全部包住所有任务），每次重画按页面上的“现在”重算。
// 拖动或缩放后视图记成相对现在的偏移（TL.v = {a, b}：开始、结束减去现在，秒；存在本机），宽度不变、随现在往右平移，现在线停在屏幕上原来的位置；
// 点预设恢复按预设定视图，点“回到现在”回到近景视图
const TL_WIN = {near: ["近景", null, null], day: ["24 小时", -6, 18], week: ["7 天", -6 * 24, 24], all: ["全部", null, null]};
const TL_MIN = 1800, TL_MAX = 60 * 86400;
// 每页调一次 tlInit：get、set 读写本机存的设置（视图 tlv、预设 tl），now() 是页面上的“现在”，all() 给「全部」要包住的 [最早, 最晚]（经 tlSpan 算），
// near() 给近景定宽用的任务 [[开始, 结束, 在跑或推演里排队], …]（经 tlFit 算），draw() 重画
// key：窄屏上图例点开了没有；fw：近景上一次取的宽度档（滞回用，不存本机）；lk/lkt/last/cur：拖动与滚轮缩放平移时的布局锁（#143）；
// wh：滚轮平移缩放中，rz/rzt：窗口缩放中（tlResize）；raf：已排了下一帧；full：下一帧要重画（不只是挪）；seen：上次整张画时图上出现过的画法（只画看得见的行时图例照它）；
// pb：上次画的窗口 {t0, span, k}（k 是左右各多画了几个窗口宽）与 dx：之后只挪没画时绘图区平移了多少像素（#650）
const TL = {cfg: null, v: null, g: null, d: null, sw: false, raf: 0, full: false, save: 0, key: false, fw: 0, lk: null, lkt: 0, last: null, cur: null, wh: 0, rz: 0, rzt: 0,
  box: null, seen: null, pb: null, dx: 0, sc: 0, cv: null};
function tlInit(cfg) {
  TL.cfg = cfg;
  clearTimeout(TL.lkt); clearTimeout(TL.rzt); TL.lkt = TL.rzt = 0; TL.lk = null; TL.wh = TL.rz = 0; TL.last = null; TL.cur = null; TL.seen = null; TL.pb = null;
  const v = cfg.get("tlv", null); TL.v = Number.isFinite(v?.a) && Number.isFinite(v?.b) ? v : null;
  // 拖着、滚着时页面上下滚动（滚轮缩放后接着滚页面）：新滚进视口的行下一帧补画（tlShow 只画看得见的行）
  if (!TL.sc) { TL.sc = 1; document.addEventListener("scroll", () => { if (tlBusy()) tlReq(); }, {capture: true, passive: true}); }
}
// 排下一帧（#650）：同一帧里多次拖动、滚轮只处理一次。full 为假（tlView 平移、缩放）时，拖着平移且上次多画的还够用就只挪不画（tlTick）。
// 页面在后台时 rAF 不触发，用定时器
function tlReq(full = true) {
  if (full) TL.full = true;
  if (TL.raf) return;
  TL.raf = !document.hidden && typeof requestAnimationFrame === "function" ? requestAnimationFrame(tlTick) : setTimeout(tlTick, 16);
}
// 拖着平移（窗口宽度不变）时：上次左右各多画了 k 个窗口宽（TL_OV），挪出去不到它的 TL_OV_USE 就只给绘图区改平移（不重拼、不重排），
// 新露出的一段是已画好的真实内容；用到这一步或缩放了（宽度变了）才重画（借地图瓦片与虚拟滚动的 overscan，#650）
const TL_OV = 1, TL_OV_USE = .7;
// 这一帧画的范围（#650）：拖着平移、窗口宽度与上次画的相同时左右各多画 TL_OV 个窗口宽（k），缩放、静止时 k 为 0。
// {t0, t1} 是看的窗口，[bt0, bt1] 是画的范围；页面按窗口挑要画的东西时（项目页「别的项目」那一行）按 bt0、bt1 挑，tlShow 照同一个画
function tlBuf(r = tlRange()) {
  const span = r.t1 - r.t0, k = (TL.d?.moved || TL.wh) && TL.pb && Math.abs(TL.pb.span - span) <= span * 1e-9 ? TL_OV : 0;
  return {t0: r.t0, t1: r.t1, k, bt0: r.t0 - k * span, bt1: r.t1 + k * span};
}
function tlTick() {
  TL.raf = 0;
  const full = TL.full, pb = TL.pb, box = TL.box;
  TL.full = false;
  if (!full && pb?.k && tlBusy() && box?._tle && box.isConnected && TL.g) {
    const {t0, t1} = tlRange(), span = t1 - t0, sh = t0 - pb.t0;
    if (Math.abs(span - pb.span) <= span * 1e-9 && Math.abs(sh) <= pb.k * span * TL_OV_USE) {
      tlPan(box, -TL.g.PW * sh / span);
      const rg = document.querySelector?.("#tlbar .tl-rng"); if (rg) rg.textContent = `${ts(t0)} – ${ts(t1)}`;
      return;
    }
  }
  TL.cfg?.draw();
}
function tlPan(box, dx) {
  if (dx === TL.dx) return;
  TL.dx = dx;
  for (const g of box._tlpan || []) dx ? g.setAttribute("transform", `translate(${dx.toFixed(2)},0)`) : g.removeAttribute("transform");
}
// 窗口宽度在变（两页的 resize）：每帧按新宽度画看得见的行，停了 150ms 再整张画一次（#650）
function tlResize() {
  if (innerWidth === TL.rw) return;          // 只有宽度变了才重画：手机工具栏收起、窄屏项目页 iframe 跟内容变高（#660）都只改高度
  TL.rw = innerWidth; TL.rz = 1; tlReq();
  clearTimeout(TL.rzt); TL.rzt = setTimeout(() => { TL.rz = 0; TL.rzt = 0; tlReq(); }, 150);
}
// 拖动/滚轮平移或缩放期间锁住行结构（#143）：行不消失、行高与左栏宽只升不缩，松手或停止滚动后再收紧。两页共用
function tlFrame() { TL.cur = {rows: new Map(), lw: 0, flags: Object.create(null)}; }
function tlLock() {
  clearTimeout(TL.lkt); TL.lkt = 0;
  if (TL.lk) return;
  const s = TL.last;
  TL.lk = s ? {rows: new Map(s.rows), lw: s.lw, flags: Object.assign(Object.create(null), s.flags)}
    : {rows: new Map(), lw: 0, flags: Object.create(null)};
}
function tlUnlock(delay = 0) {
  clearTimeout(TL.lkt); TL.lkt = 0;
  if (!TL.lk) return;
  if (delay > 0) { TL.lkt = setTimeout(() => tlUnlock(0), delay); return; }
  TL.lk = null; TL.wh = 0;
  tlReq();
}
function tlLockFlag(key, val) {
  const on = !!val || !!TL.lk?.flags[key];
  if (on && TL.cur) TL.cur.flags[key] = true;
  if (on && TL.lk) TL.lk.flags[key] = true;
  return on;
}
function tlLockRow(key, h) {
  const out = TL.lk ? Math.max(h, TL.lk.rows.get(key) || 0) : h;
  if (TL.cur) TL.cur.rows.set(key, out);
  if (TL.lk) TL.lk.rows.set(key, out);
  return out;
}
function tlLockLw(lw) {
  const v = Number.isFinite(lw) ? lw : 0;
  const out = TL.lk ? Math.max(v, TL.lk.lw || 0) : v;
  if (TL.cur) TL.cur.lw = out;
  if (TL.lk) TL.lk.lw = out;
  return out;
}
// 「全部」要包住的区间：各起点里最早的、各终点里最晚的；没有数据的一端为 null（tlRange 按现在算）
const tlSpan = (starts, ends) => [starts.length ? Math.min(...starts) : null, ends.length ? Math.max(...ends) : null];
// 近景（Issue #49）：现在线放在左起 1/3，往后包住在跑与排队的任务里最晚的结束、右边留 5%；最晚的离现在超过 90% 分位的 2 倍时算长尾，改取 90% 分位。
// 预计结束不晚于现在的（无估时的预计结束就是现在）说不准，不进分位：否则分位压到现在，往后真有的排队都会被当成长尾截掉。
// 宽度向上取到 TL_FIT.lad 的一档（1 到 24 小时）；放大立即放，缩小要等要的宽度不超过下一档的 85%（TL.fw 记上一档），刷新时不来回跳。
// 没有在跑、排队的（项目暂时没实验）：取最宽的一档，现在线照样在 1/3（−8/+16 小时），不为包住已跑完的任务缩放（Issue #85）
const TL_FIT = {lad: [1, 1.5, 2, 3, 4, 5, 6, 8, 10, 12, 16, 20, 24].map(h => h * 3600), now: 1 / 3, pad: .05, q: .9, tail: 2, shrink: .85};
function tlFit(now, xs) {
  const F = TL_FIT, lad = F.lad, live = xs.filter(x => x[2] && x[1] != null), up = live.map(x => x[1]).filter(t => t > now).sort((a, b) => a - b);
  let W = lad[lad.length - 1];
  if (!live.length) TL.fw = 0;
  else {
    let need = 0;     // 要的宽度
    if (up.length) {
      const q = up[Math.ceil(up.length * F.q) - 1], mx = up[up.length - 1];
      need = ((mx - now <= F.tail * (q - now) ? mx : q) - now) / (1 - F.now - F.pad);
    }
    const k = lad.findIndex(w => w >= need), p = lad.indexOf(TL.fw);
    if (k >= 0) W = lad[k];
    if (p > lad.indexOf(W) && need > F.shrink * lad[p - 1]) W = TL.fw;
    TL.fw = W;
  }
  return {t0: now - F.now * W, t1: now + (1 - F.now) * W};
}
function tlRange() {
  const now = TL.cfg.now();
  if (TL.v) return {t0: now + TL.v.a, t1: now + TL.v.b};
  const m = TL.cfg.get("tl", "near"), mode = TL_WIN[m] ? m : "near";
  if (mode === "near") return tlFit(now, TL.cfg.near());
  if (mode !== "all") { const [, b, a] = TL_WIN[mode]; return {t0: now + b * 3600, t1: now + a * 3600}; }
  const [s, e] = TL.cfg.all();
  const t0 = Math.max(now - TL_MAX + 86400, Math.min(now - 1800, s ?? now)), t1 = Math.max(now + 1800, e ?? now), p = (t1 - t0) * .02;
  return {t0: t0 - p, t1: t1 + p};
}
function tlView(r, persist = true) {
  const now = TL.cfg.now();
  let span = Math.min(TL_MAX, Math.max(TL_MIN, r.t1 - r.t0)), t0 = r.t0 + (r.t1 - r.t0 - span) / 2;
  t0 = Math.min(now + 30 * 86400 - span, Math.max(now - TL_MAX, t0));     // 往前最多 60 天、往后 30 天
  TL.v = {a: t0 - now, b: t0 + span - now};
  if (persist) { clearTimeout(TL.save); TL.save = setTimeout(() => TL.cfg.set("tlv", TL.v), 250); }
  tlReq(false);                                                         // 每帧最多处理一次，拖着、滚着时也是真实内容（#650，见 tlTick）
}
// 拖动、滚轮平移缩放、窗口缩放期间（#650）：每帧照新窗口画，只画视口里看得见的行（上下各多 TL_BAND 像素），其余行留着、停下（松手、滚轮停了 250ms，
// 见 tlUnlock；窗口停了 150ms，见 tlResize）后整张画一次。期间的定时刷新照常画（同样只画看得见的行）
const tlBusy = () => !!(TL.d?.moved || TL.wh || TL.rz);
// 屏幕横坐标 → 时刻（滚轮缩放锚点、双击放大、悬停读数共用）：拖着、滚着时窗口可能已变、这一帧还没画，按 tlRange 换算；否则按上次画的 TL.g
function tlAt(box, cx) { const g = TL.g, r = tlBusy() ? tlRange() : g, b = box.getBoundingClientRect(); return r.t0 + (cx - b.left - g.L) / g.PW * (r.t1 - r.t0); }
// 拖着、滚着时要画的纵向范围（图内坐标，图顶与 box 顶对齐）：看得见的那段（viewBand）上下各多 TL_BAND 像素；拿不到视口高度时整张画
const TL_BAND = 120;
function tlBand(box) {
  const [vt, vb] = viewBand(), top = box.getBoundingClientRect().top;
  return vb > vt && Number.isFinite(top) ? [vt - top - TL_BAND, vb - top + TL_BAND] : null;
}
function tlZoom(f, ta) {
  const r = tlRange();
  ta = ta ?? (r.t0 + r.t1) / 2;
  tlView({t0: ta - (ta - r.t0) * f, t1: ta + (r.t1 - ta) * f});
}
function tlFollow() { clearTimeout(TL.lkt); TL.lkt = 0; TL.lk = null; TL.wh = 0; TL.v = null; TL.cfg.set("tlv", null); TL.cfg.draw(); }
// 时间线右上的按钮；点击由各页的 click 交给 tlClick（data-tl 换预设，data-tz 缩放或回到现在，data-tlkey 窄屏开关图例）
function tlBar() {
  const mode = TL.cfg.get("tl", "near"), r = tlRange();
  return (TL.v ? `<span class="sm mut nw hide-sm tl-rng">${ts(r.t0)} – ${ts(r.t1)}</span><button class="btn" data-tz="now">回到现在</button>` : "")
    + `<div class="seg"><button data-tz="out" ${tip("缩小（看更长）")}>−</button><button data-tz="in" ${tip("放大")}>＋</button></div>`
    + `<div class="seg">${Object.entries(TL_WIN).map(([k, v]) => `<button data-tl="${k}" class="${!TL.v && k === mode ? "on" : ""}">${v[0]}</button>`).join("")}</div>`;
}
function tlClick(t) {
  if (t.dataset.tlkey != null) { TL.key = !TL.key; TL.cfg.draw(); }
  else if (t.dataset.tl) { TL.cfg.set("tl", t.dataset.tl); tlFollow(); }
  else if (t.dataset.tz === "now") { TL.cfg.set("tl", "near"); tlFollow(); }
  else tlZoom(t.dataset.tz === "in" ? 0.5 : 2);
}
function tlTicks(t0, t1, n) {
  const st = [10, 15, 30, 60, 120, 180, 360, 720, 1440, 2880, 4320, 10080].find(m => (t1 - t0) / 60 / m <= n) || 20160;
  const d = new Date(t0 * 1000); d.setHours(0, 0, 0, 0);
  const out = [];
  for (let t = d.getTime() / 1000; t <= t1; ) {
    if (t >= t0) out.push(t);
    if (st < 1440) t += st * 60;
    else { const x = new Date(t * 1000); x.setDate(x.getDate() + st / 1440); t = x.getTime() / 1000; }
  }
  return {out, st};
}
// 拖着时盖一层透明的罩子显示抓手光标（#650）：以前给 #tlbox 加类、让里面每个元素都换光标，上万个节点时一开一关各要重算一遍样式（7 天视图约 25ms）
function tlCover(on) {
  if (!on) { TL.cv?.remove?.(); return; }
  if (!TL.cv) { TL.cv = document.createElement("div"); TL.cv.style.cssText = "position:fixed;inset:0;z-index:2147483647;cursor:grabbing;user-select:none;-webkit-user-select:none"; }
  document.body.appendChild(TL.cv);
}
// 拖动平移、⌘/Ctrl＋滚轮或双指捏合缩放、横向滚动平移、双击放大（Shift 缩小）；box 本身不随重画替换，只绑一次
function tlBind(box) {
  if (box._tl) return;
  box._tl = 1;
  const tAt = cx => tlAt(box, cx);
  box.addEventListener("pointerdown", e => {
    if (e.button || !TL.g || e.target.closest("[data-tlall],[data-tz]")) return;
    if (e.pointerType === "mouse") e.preventDefault();   // 阻止鼠标拖动产生下方文本选区；不拦触屏以保留 touch-action: pan-y 纵向滚动
    TL.d = {x: e.clientX, r: tlRange(), moved: false};
  });
  box.addEventListener("pointermove", e => {
    if (!TL.d) return;
    const dx = e.clientX - TL.d.x;
    if (!TL.d.moved) {
      if (Math.abs(dx) < 4) return;
      TL.d.moved = true; box.setPointerCapture(e.pointerId); tlCover(true); hideTip(); tlLock();
    }
    const k = (TL.d.r.t1 - TL.d.r.t0) / TL.g.PW;
    tlView({t0: TL.d.r.t0 - dx * k, t1: TL.d.r.t1 - dx * k});
  });
  const up = () => {
    const moved = !!TL.d?.moved;
    if (moved) { TL.sw = true; setTimeout(() => { TL.sw = false; }, 0); }
    TL.d = null; tlCover(false);
    if (moved) tlUnlock(0);
  };
  box.addEventListener("pointerup", up);
  box.addEventListener("pointercancel", up);
  box.addEventListener("click", e => { if (TL.sw) { e.stopPropagation(); e.preventDefault(); TL.sw = false; } }, true);
  box.addEventListener("wheel", e => {
    if (!TL.g) return;
    const r = tlRange(), span = r.t1 - r.t0;
    if (e.ctrlKey || e.metaKey) {
      e.preventDefault();
      tlLock(); TL.wh = 1;
      tlZoom(Math.exp(Math.max(-1, Math.min(1, e.deltaY * (e.deltaMode ? 0.05 : 0.01)))), tAt(e.clientX));
      tlUnlock(250);
    } else if (Math.abs(e.deltaX) > Math.abs(e.deltaY)) {
      e.preventDefault();
      tlLock(); TL.wh = 1;
      const k = span / TL.g.PW * (e.deltaMode ? 16 : 1);
      tlView({t0: r.t0 + e.deltaX * k, t1: r.t1 + e.deltaX * k});
      tlUnlock(250);
    }
  }, {passive: false});
  box.addEventListener("dblclick", e => {
    if (!TL.g || e.target.closest("rect.j,[data-tlall],[data-tz]")) return;
    e.preventDefault();
    tlZoom(e.shiftKey ? 2 : 0.5, tAt(e.clientX));
  });
}
const TL_DEFS = `<defs><pattern id="hatch" width="6" height="6" patternUnits="userSpaceOnUse" patternTransform="rotate(45)">
  <line x1="0" y1="0" x2="0" y2="6" stroke="var(--muted)" stroke-width="2.2" stroke-opacity=".55"/></pattern>
  <pattern id="hatchw" width="5" height="5" patternUnits="userSpaceOnUse" patternTransform="rotate(45)"><rect width="5" height="5" fill="var(--warn)" fill-opacity=".12"/><line x1="0" y1="0" x2="0" y2="5" stroke="var(--warn)" stroke-width="2" stroke-opacity=".6"/></pattern></defs>`;
// 画一张时间线：rows [{h 行高, draw(y, h, c) → 绘图区里的 SVG, lab(y, h, c) → 左栏行名与右边距的 SVG（可省）, sep 一组的开头（上面画一条贯通的分隔线，第一行不画）}]，
// c 是坐标换算 {t0, t1, vt0, vt1, W, L, R, PW, narrow, X, cl, win, seen}；o.markers [{label, ts}] 里程碑（视图之外的在右上角提示），o.seen 收集图上出现了哪些画法（图例只列这些），
// o.under(c) 画完各行后调、结果压在各行下面。TL.g 记下布局给拖动、缩放换算。
// 多画（#650）：o.ov = k 时绘图区左右各多画 k 个窗口宽，给 draw、under 的 c 换成多画的范围（t0、t1、L、PW、cl、win 都按它，X 不变；vt0、vt1 仍是看的窗口），
// lab 拿看的窗口。绘图区的东西（刻度、行的 draw、under、里程碑与现在线）各包在裁到绘图区的 <g class="tl-pan"> 里，之后只挪不画时改它们的平移（tlPan）。
// 图分成几块，各包一层 <g data-tp>：裁剪框 cp、刻度线 ax 与刻度字 al、压在下面的 un、每行的 l<序号>（lab）与 r<序号>（draw）、里程碑与现在线 mk、视图外的提示 ms；
// 行的纵向位置、分隔线与组底色是骨架，只随结构签名（总高、左栏宽、各行的键、高与分组）变。o.out 给了就填 {sig, W, H, parts: [[块, 串或 null]], part}：
// o.band（[上, 下]，图内坐标）给了时只画与它相交的行，别的行为 null：o.prev 等于这次的签名时（part 为真）留着页面上的、返回 null；
// 签名变了照样返回整张，只是带外的行先空着（tlShow 记成没画，之后进了带或松手再补）。项目页有 o.under（依赖连线要各行的条位置）时不分带
function tlSvg(box, rows, o = {}) {
  const {t0, t1} = o.range || tlRange(), now = TL.cfg.now(), seen = o.seen || new Set();
  for (const r of rows) if (r.key) r.h = tlLockRow(r.key, r.h);
  const lw = tlLockLw(o.lw || 0);
  // 左栏缺省宽屏 116、窄屏 82；o.lw 是行名要多宽（项目页按车道名算，#108），在缺省与上限（宽屏 200、不超过整宽的 30%；窄屏 128、不超过 34%）之间取
  const W = Math.max(300, box.clientWidth), narrow = W < 600, L0 = narrow ? 82 : 116, R = narrow ? 8 : 84;
  const L = Math.round(Math.max(L0, Math.min(lw, narrow ? 128 : 200, W * (narrow ? .34 : .3)))), PW = W - L - R;
  TL.g = {L, PW, W, t0, t1};
  const X = t => L + PW * (t - t0) / (t1 - t0);
  const c = {t0, t1, vt0: t0, vt1: t1, W, L, R, PW, narrow, X, cl: t => Math.max(L, Math.min(W - R, X(t))), win: (a, b) => a != null && b != null && b > t0 && a < t1, seen};
  const k = o.ov || 0, bt0 = t0 - k * (t1 - t0), bt1 = t1 + k * (t1 - t0), xl = X(bt0), xr = X(bt1);
  const cb = !k ? c : {...c, t0: bt0, t1: bt1, L: xl, PW: xr - xl, W: xr + R, cl: t => Math.max(xl, Math.min(xr, X(t))), win: (a, b) => a != null && b != null && b > bt0 && a < bt1};
  const rowGap = (r, i) => !i ? 0 : r.sep ? (o.sepGap ?? 4) : (r.gap ?? 2);
  const bodyH = rows.reduce((acc, r, i) => acc + rowGap(r, i) + r.h, 0);
  const dual = 14 + bodyH + 18 > 400;                     // 高时间线（H > 400）顶部也渲染一行时间刻度，与底部共用 tlTicks
  const top = dual ? 28 : 14, H = top + bodyH + 18, tk = tlTicks(bt0, bt1, Math.min(10, PW / 64) * (1 + 2 * k));
  // 各行的纵向位置与结构签名：不用画行就定得下
  const ys = [];
  let y = top, sig = `${H}|${L}|${o.grpBar ? 1 : 0}`;
  rows.forEach((r, i) => { const g = rowGap(r, i); y += g; ys.push(y); y += r.h; sig += `|${r.key ?? i}:${r.h}:${g}:${r.sep ? 1 : 0}:${r.grp ?? ""}:${r.grpCls ?? ""}`; });
  // 只画看得见的行：项目页的依赖连线（o.under）要各行的条位置，照旧各行都画
  const bd = !!(o.band && !o.under), part = bd && o.prev === sig, [b0, b1] = o.band || [];
  const tickLab = (x, y, lab, sty, pos) => `<text class="tl-tick tl-tick-${pos}" x="${x}" y="${y}" text-anchor="middle" style="${sty}">${lab}</text>`;
  let ax = "", al = "";
  for (const t of tk.out) {
    const d = new Date(t * 1000), mid = !d.getHours() && !d.getMinutes();
    const lab = mid || tk.st >= 1440 ? tsMD(t) : tsHM(t);
    const sty = mid && tk.st < 1440 ? "fill:var(--fg)" : "";
    ax += `<line x1="${X(t)}" x2="${X(t)}" y1="${top - 2}" y2="${H - 16}" stroke="var(--line)"/>`;
    al += (dual ? tickLab(X(t), top - 6, lab, sty, "top") : "") + tickLab(X(t), H - 3, lab, sty, "bot");
  }
  const vis = (r, i) => !bd || (ys[i] + r.h >= b0 && ys[i] <= b1);
  const rs = rows.map((r, i) => vis(r, i) ? r.draw(ys[i], r.h, cb) : null);
  const ls = rows.map((r, i) => vis(r, i) ? (r.lab ? r.lab(ys[i], r.h, c) : "") : null);
  const un = o.under ? o.under(cb) : "";     // 压在各行下面的（项目页的依赖连线：行里把条的位置记进 c，画完各行再连，插到各行前面，条盖住线）
  const ms = o.markers || [], off = ms.filter(m => m.ts > t1);
  let mk = "", mo = "";
  if (ms.some(m => m.ts >= t0 && m.ts <= t1)) seen.add("marker");
  for (const m of ms) if (m.ts >= bt0 && m.ts <= bt1) mk += `<line x1="${X(m.ts)}" x2="${X(m.ts)}" y1="2" y2="${H - 16}" stroke="var(--fg)" stroke-dasharray="4 3" stroke-opacity=".6"/>
      <text x="${X(m.ts) + 3}" y="9" style="fill:var(--fg)">${esc(m.label)}</text>`;
  if (off.length) mo += `<text x="${W}" y="9" text-anchor="end" style="fill:var(--fg)" ${tip(off.map(m => `${m.label}  ${ts(m.ts)}`).join("\n"))}>${esc(off[0].label)} ${tsMD(off[0].ts)} ›</text>`;
  if (now >= bt0 && now <= bt1) mk += `<line x1="${X(now)}" x2="${X(now)}" y1="2" y2="${H - 16}" stroke="var(--bad)" stroke-width="1.5"/>`;
  if (now >= t0 && now <= t1) seen.add("now");
  else mo += `<text x="${now < t0 ? L : W - R}" y="${H - 3}" text-anchor="${now < t0 ? "start" : "end"}" class="more" data-tz="now" style="fill:var(--accent);cursor:pointer">${now < t0 ? "‹ 现在" : "现在 ›"}</text>`;
  if (TL.cur) { TL.last = TL.cur; TL.cur = null; }
  // 绘图区裁剪：tlclip 是绘图区；刻度字左右各放宽 24（贴边的字不切半）
  const cp = `<clipPath id="tlclip"><rect x="${L}" y="0" width="${PW}" height="${H}"/></clipPath><clipPath id="tlclipw"><rect x="${L - 24}" y="0" width="${PW + 48}" height="${H}"/></clipPath>`;
  const parts = [["cp", cp], ["ax", ax], ["al", al], ["un", un], ...rs.map((s, i) => ["r" + i, s]), ...ls.map((s, i) => ["l" + i, s]), ["mk", mk], ["ms", mo]];
  if (o.out) Object.assign(o.out, {sig, W, H, parts, part});
  if (part) return null;
  const P = (k, s) => `<g data-tp="${k}">${s}</g>`, pan = (s, cl = "tlclip") => `<g clip-path="url(#${cl})"><g class="tl-pan">${s}</g></g>`;
  // 骨架：分隔线与组底色横向铺满（100%），窗口变宽变窄不用重画；一组（同一台主机）或一段不分组的行（到下一条分隔线为止）：先各行行名，再一个裁到绘图区的平移层放各行的 draw
  let body = "", gi = 0;
  for (let i = 0; i < rows.length; ) {
    const grp = rows[i].grp, gy0 = ys[i], i0 = i;
    let labs = "", plots = "";
    for (; i < rows.length && (grp ? rows[i].grp === grp : !rows[i].grp && (i === i0 || !rows[i].sep)); i++) {
      const g = rowGap(rows[i], i);
      if (rows[i].sep && i) { const ln = `<line x1="0" x2="100%" y1="${ys[i] - g / 2}" y2="${ys[i] - g / 2}" stroke="var(--muted)" stroke-opacity=".4"/>`; if (grp && ys[i] > gy0) labs += ln; else body += ln; }
      labs += P("l" + i, ls[i] ?? ""); plots += P("r" + i, rs[i] ?? "");
    }
    if (grp) {
      const cls = rows[i - 1].grpCls ? " " + rows[i - 1].grpCls : "", gy1 = ys[i - 1] + rows[i - 1].h;
      const bg = `<rect class="tl-hbg" x="0" y="${gy0 - 2}" width="100%" height="${gy1 - gy0 + 4}" rx="4"/>`;
      const ind = o.grpBar ? `<rect class="tl-hind" x="1" y="${gy0 + 1}" width="3" height="${Math.max(8, gy1 - gy0 - 2)}" rx="1.5"/>` : "";
      body += `<g class="tl-hgrp${gi % 2 ? " alt" : ""}${cls}">${bg}${ind}${labs}${pan(plots)}</g>`;
      gi++;
    } else body += labs + pan(plots);
  }
  return `<svg viewBox="0 0 ${W} ${H}" width="${W}" height="${H}">${TL_DEFS}${P("cp", cp)}${pan(P("ax", ax))}${pan(P("al", al), "tlclipw")}${pan(P("un", un))}${body}${pan(P("mk", mk))}${P("ms", mo)}</svg>`;
}
// 画进页面：#tlbox 放图（下面接 o.more），#tlkey 放图例，#tlbar 放按钮。o.items(seen) 在画完后调，给图例条目 [[画法, 说明, 样例, 可选悬停详述]]，
// 只列图上出现了的（seen）；里程碑与现在线各页都有，接在最后。
// 只重写变了的块（#650）：结构签名与图下的 o.more 都没变、页面上各块找得到时，逐块比上次写的串，变了才写那一块（窗口变宽只改 svg 的宽与 viewBox）；
// 否则整张写（图与上次写的整串相同就不动，#602）。拖着、滚着时（tlBusy）只画看得见的行，图例照上次整张画的并上这次画的，不会一拖就少几项；
// 拖着平移（tlTick 判宽度没变）时左右各多画 TL_OV 个窗口宽，之后几帧只挪不画
function tlShow(box, rows, o = {}) {
  TL.box = box;
  const busy = tlBusy(), seen = new Set(busy && TL.seen || []), more = o.more || "", out = {}, B = tlBuf(), range = {t0: B.t0, t1: B.t1}, span = B.t1 - B.t0, ov = B.k;
  const ok = !!box._tle && box._tlm === more;
  const html = tlSvg(box, rows, {markers: o.markers, seen, under: o.under, lw: o.lw, sepGap: o.sepGap, grpBar: o.grpBar, range, ov,
    band: busy && ok ? tlBand(box) : null, prev: ok ? box._tls : null, out});
  if (ok && box._tls === out.sig) {
    if (box._tlW !== out.W) { const sv = box._tle.get(""); sv.setAttribute("viewBox", `0 0 ${out.W} ${out.H}`); sv.setAttribute("width", out.W); box._tlW = out.W; }
    for (const [k, s] of out.parts) if (s != null && box._tlp.get(k) !== s) { box._tle.get(k).innerHTML = s; box._tlp.set(k, s); }
  } else if (box._tlh !== html + more) {          // 图没变（开关抽屉、点浮窗）就不动它（#602）；box 换了新的（换页、整块重画）照画
    box.innerHTML = html + more;
    const sv = box.querySelector?.("svg"), els = [...(box.querySelectorAll?.("[data-tp]") || [])];
    box._tls = out.sig; box._tlm = more; box._tlW = out.W; box._tlp = new Map(out.parts);
    box._tle = sv && els.length === out.parts.length ? new Map([["", sv], ...els.map(e => [e.dataset.tp, e])]) : null;
    box._tlpan = box._tle ? [...box.querySelectorAll(".tl-pan")] : null;
    box._tlh = box._tle ? null : html + more;     // 找得到各块时以后逐块比，不再留整串
    TL.dx = 0;
  }
  tlPan(box, 0);                                   // 新画的按这次的窗口，平移归零
  TL.pb = {t0: range.t0, span, k: ov};
  TL.seen = seen;                                  // 忙时 seen 从上次的并起，只增不减；静下来整张画时换成这次的
  const items = [...(o.items ? o.items(seen) : []),
    ["marker", "里程碑", tlSw(`<line x1="6" x2="6" y1="0" y2="12" stroke="var(--fg)" stroke-dasharray="4 3" stroke-opacity=".6"/>`, 12)],
    ["now", "现在", tlSw(`<line x1="6" x2="6" y1="0" y2="12" stroke="var(--bad)" stroke-width="1.5"/>`, 12)]];
  const key = document.getElementById("tlkey");
  if (key) {
    const h = `<button class="btn tlkey-b" data-tlkey>${TL.key ? "收起图例" : "图例"}</button><div class="tlkey-l">${items.filter(([k]) => seen.has(k)).map(([, t, sw, h]) => `<span${h ? " " + tip(h) : ""}>${sw}${t}</span>`).join("")}
      <span class="mut ops">拖动平移 · ⌘/Ctrl＋滚轮或双指捏合缩放 · 双击放大，Shift＋双击缩小</span></div>`;
    if (key._tlh !== h) key.innerHTML = key._tlh = h;     // 拖着时每帧都调：没变不写
    key.classList.toggle("open", TL.key);
  }
  const bar = document.getElementById("tlbar"); if (bar) bar.innerHTML = tlBar();     // 项目页随后在前面接筛选按钮，照旧每次整写
  return seen;
}
const tlSw = (svg, w = 22) => `<svg width="${w}" height="12" viewBox="0 0 ${w} 12">${svg}</svg>`;     // 图例里的小样例
// 任务条（图例的样例也用它，保证和图上一样）。st：done / running / queued / failed；hold 占位任务画斜纹；frac 运行中填色到哪；a 附加属性（class、提示）
function jobBar(st, hold, x, y, w, h, c, frac, a = "") {
  if (hold) return `<rect x="${x}" y="${y}" width="${w}" height="${h}" rx="3" fill="url(#hatch)" stroke="${st === "running" ? "var(--fg)" : "var(--muted)"}"
    stroke-width="${st === "running" ? 1.3 : 1}" stroke-dasharray="${st === "queued" ? "3 2" : "none"}" ${a}/>`;
  if (st === "running") return `<rect x="${x}" y="${y}" width="${w}" height="${h}" rx="3" fill="${c}" fill-opacity=".28"/>
    <rect x="${x}" y="${y}" width="${Math.min(w, Math.max(2, w * frac))}" height="${h}" rx="3" fill="${c}"/>
    <rect x="${x}" y="${y}" width="${w}" height="${h}" rx="3" fill="transparent" stroke="var(--fg)" stroke-width="1.3" ${a}/>`;
  return `<rect x="${x}" y="${y}" width="${w}" height="${h}" rx="3" fill="${c}" fill-opacity="${st === "queued" ? .2 : .85}" ${st === "queued" ? `stroke="${c}" stroke-opacity=".55"` : ""} ${a}/>`;
}
// 重叠的条分到几道（先开始的先占道；同起点按结束时间与名字稳定排序），各条写上道号 k；返回道数。按全部任务调用，道号不随视图平移跳动（#143）
function tlPack(items) {
  const ends = [];
  const ord = [...items].sort((a, b) => (a.t0 - b.t0) || (a.t1 - b.t1) || String(a.id ?? a.n ?? "").localeCompare(String(b.id ?? b.n ?? "")));
  for (const x of ord) {
    let k = ends.findIndex(e => e <= x.t0 + 1);
    if (k < 0) { k = ends.length; ends.push(0); }
    ends[k] = x.t1; x.k = k;
  }
  return Math.max(1, ends.length);
}
// 单行道数与行高布局（#178）：totalN 是全量分道数；cap 是该行上限（不超过整行高度 maxH 按 minStep 放得下的道数）。
// 1..hi 道用舒适步长（base + step*(n-1)，封顶 softH）；超 hi 道压细到 minStep（如 8px），总高封顶 maxH。totalN > cap 时 over=true，多出来的在最后一道经 tlOverflow 聚合，不叠在同一位置
const OCC_CARD_LAY = {base: 15, step: 10, hi: 3, softH: 32, maxH: 44, pad: 2, minStep: 7, cap: 6};
const OCC_OTHER_LAY = {base: 16, step: 10, hi: 4, softH: 44, maxH: 52, pad: 2, minStep: 8, cap: 6};
function tlRowLayout(totalN, o) {
  const pad = o.pad ?? 4, ms = o.minStep || 8, hi = o.hi || 4;
  const cap = Math.max(1, Math.min(o.cap || 6, Math.floor((o.maxH - pad) / ms)));
  const n = Math.max(1, Math.min(totalN || 1, cap)), over = cap >= 2 && totalN > cap;
  const soft = o.softH ?? (o.base + o.step * (hi - 1));
  const h = n <= hi ? Math.min(soft, o.base + o.step * (n - 1)) : Math.min(o.maxH, Math.max(soft, pad + ms * n));
  return {n, total: Math.max(1, totalN || 1), cap, over, h, pad};
}
// 溢出到最后一道（k >= cap - 1）的可见条按像素区间合并成互不相交的簇：单条照常画，多条合成「+N 个」聚合条（tlMoreBar），任何时候不重叠（#178）
function tlOverflow(items, c, gap = 1) {
  const xs = items.map(x => {
    const xa = c.cl(x.t0), xe = Math.max(xa + 1.5, c.cl(x.t1) - gap);
    return {x, xa, xe};
  }).sort((a, b) => (a.xa - b.xa) || (a.xe - b.xe));
  const cs = [];
  for (const it of xs) {
    const m = cs[cs.length - 1];
    if (m && it.xa < m.xe + 1) { m.xe = Math.max(m.xe, it.xe); m.items.push(it.x); }
    else cs.push({xa: it.xa, xe: it.xe, items: [it.x]});
  }
  return cs;
}
function tlMoreBar(xa, y, w, h, lines) {
  const n = lines.length, show = lines.slice(0, 12);
  const tt = `另有 ${n} 个重叠任务：\n` + show.join("\n") + (n > show.length ? `\n… 另 ${n - show.length} 个` : "");
  const lab = w >= 36 ? `+${n} 个` : w >= 20 ? `+${n}` : "";
  let badge = "";
  if (lab) {
    const fs = h < 10 ? 8.5 : 9.5;
    const tw = Math.min(Math.max(0, w - 2), [...lab].reduce((a, ch) => a + (ch.charCodeAt(0) > 0x2e80 ? fs : fs * 0.6), 0) + 6);
    const ph = h >= fs + 4 ? fs + 3 : Math.max(h, fs + 1.5);
    badge = `<rect class="tl-more-bg" x="${xa + (w - tw) / 2}" y="${y + (h - ph) / 2}" width="${tw}" height="${ph}" rx="2" fill="var(--card)" fill-opacity=".92" style="pointer-events:none"/>`
      + `<text x="${xa + w / 2}" y="${y + h / 2 + 3}" text-anchor="middle" style="font-size:${fs}px;pointer-events:none;fill:var(--fg)">${esc(lab)}</text>`;
  }
  return `<rect class="tl-more" x="${xa}" y="${y}" width="${w}" height="${h}" rx="3" fill="var(--muted)" fill-opacity=".22" stroke="var(--muted)" stroke-width="1" stroke-dasharray="2 2" ${tip(tt)}/>` + badge;
}
// 占用（工作台 overview.occupancy 给的：st 为 done / failed / stop / run / plan）画成任务条：已跑的实色，在跑的描边并填到现在，worker 推演的排队淡色；
// 同一行里重叠的分道（先 tlPack + tlRowLayout）。o.color(项目)、o.text(条) 悬停、o.label(条) 条上的字（放不下省略中间）、o.pre(条) 可选的前缀（原样留着）
const OCC_BAR = {done: "done", failed: "failed", stop: "failed", run: "running", plan: "queued"};
const OCC_ST = {done: "完成", failed: "失败", stop: "停下重排", run: "在跑（预计结束）", plan: "预计（推演）"};
// 临时主机准备阶段的在跑条（ph，#576）：结束只画到现在，悬停写阶段，不写“预计结束”
const occState = x => { const ph = x.st === "run" && x.ph ? ephemeralPhase({phase: x.ph}) : null; return ph && ph.key !== "running" ? `在跑 · ${ph.label}（暂不推演结束，画到现在）` : OCC_ST[x.st]; };
// 名字列表去重截断（超过上限只保留前 max 项并标注总数，afterText 与等待原因共用）
function clipNames(names, max = 3, unit = "个前置") {
  const uniq = [...new Set(names.filter(Boolean))];
  return uniq.length <= max ? uniq.join("、") : `${uniq.slice(0, max).join("、")} 等 ${uniq.length} ${unit}`;
}
// 推演里排在谁后面（[[项目, 任务]]）；self 是本项目时只写任务名，匿名他人前置（p 为 null）直接写任务占位，多前置时按上限截断
const afterText = (af, self, max = 3) => clipNames(af.map(([p, n]) => !p ? (n || "他人任务") : p === self ? n : `${p} 的 ${n}`), max);
// 问题报告分类与处置回执状态（#379，唯一实现）：页面上所有报告分类徽标与处置回执文案都经这里生成。
// 处置状态的键、文字、色调与生命周期顺序只在 records.REPORT_TRIAGE 定义，出页面时由 collect._read_pkg_js 注入（#657）
const REPORT_KIND_META = {bug: ["故障", "bad"], friction: ["摩擦", "warn"], idea: ["建议", "ok"]};
const REPORT_TRIAGE_DEF = /*__PY:report_triage__*/null;
const REPORT_TRIAGE_META = Object.fromEntries((REPORT_TRIAGE_DEF?.statuses || []).map(([k, lab, tone]) => [k, [lab, tone]]));
const reportKindMeta = k => REPORT_KIND_META[k] || null;
const reportTriageMeta = st => REPORT_TRIAGE_META[st] || null;
const reportKindBadge = k => { const m = reportKindMeta(k); return m ? `<span class="badge b-${m[1]}">${esc(m[0])}</span>` : ""; };
// 推送类别与投递结果（#812，唯一实现）：类别元数据只在 push.ALL_CATS 定义，出页面时由 collect._py_consts 注入；
// 设置页开关、记录页「推送」分类与 #/me/push 最近 5 条推送共用同一份中文映射与色标口径
const PUSH_CATS_DEF = /*__PY:push_cats__*/null;
const PUSH_CAT_MAP = Object.fromEntries((PUSH_CATS_DEF || []).map(c => [c.id, c]));
// 等待状态唯一规范表（#859）：只在 worker.pure.WAIT_STATES 定义，出页面时由 collect._py_consts 注入；
// 总览页、算力池页与主机页排队表共用同一短标签、色调与安全短文案口径
const WAIT_STATES_DEF = /*__PY:wait_states__*/null;
const WAIT_STATE_MAP = Object.fromEntries((WAIT_STATES_DEF || []).map(([code, label, tone, why]) => [code, {code, label, tone, why}]));
const isWaitTask = w => !!(w && (w.name || w.other));
const isBlockedQueue = w => !!(w && !w.name && !w.other);
// 等待/排队状态短码与所需卡数统一由后端唯一实现 worker.pure.wait_state / waiting_gpu_n 写入快照（#859），
// 前端仅读取已规范化字段并查表渲染短标签/色调/安全短文案，绝不保留第二套平行分类或正则推断。
const waitStateCode = w => (w && typeof w === "object" && w.state && WAIT_STATE_MAP[w.state]) ? w.state : "other";
function waitStateMeta(w) {
  const code = waitStateCode(w);
  const base = WAIT_STATE_MAP[code] || WAIT_STATE_MAP.other || {code: "other", label: "资源等待", tone: "info", why: "等待可用资源"};
  if (code === "cpu" && w && w.cpu_wait) return {...base, tone: "warn"};
  return base;
}
const waitGpuN = w => (w && typeof w === "object" && typeof w.gpu_n === "number" && Number.isInteger(w.gpu_n) && w.gpu_n >= 0) ? w.gpu_n : null;
function waitCapsules(w, {anon = false} = {}) {
  const out = [];
  if (!anon && w.kind === "slot") out.push(`<span class="badge b-mute w-cap">单元</span>`);
  const gn = waitGpuN(w);
  if (w.excl === "host") out.push(`<span class="badge b-warn w-cap">独占整机</span>`);
  else {
    if (gn != null && gn > 0) out.push(`<span class="badge b-mute w-cap num">${gn}卡</span>`);
    else if (gn === 0) out.push(`<span class="badge b-mute w-cap">纯CPU</span>`);
    if (w.excl) out.push(`<span class="badge b-warn w-cap">独占</span>`);
  }
  return out.join("");
}
const pushCatLabel = id => PUSH_CAT_MAP[id]?.label || id || "未分类";
const pushCatsFor = (isAdmin, {includeExtra = false} = {}) =>
  (PUSH_CATS_DEF || []).filter(c => (isAdmin || !c.admin) && (includeExtra || c.configurable));
const pushCatBadge = id => `<span class="badge b-ncat" data-ncat="${esc(id || "")}">${esc(pushCatLabel(id))}</span>`;
const NOTIFY_CHAN_LABEL = {bark: "Bark", ntfy: "ntfy"};
const NOTIFY_RES_LABELS = {sent: "已发送", suppressed: "已拦截/静音", failed: "发送失败"};
const notifyCategoryOf = e => e?.category || (e?.kind === "session_notify" ? "session_action" : "");
const notifyResultOf = e => e?.result || (e?.sent ? "sent" : e?.suppressed ? "suppressed" : "failed");
function notifyResultMeta(e) {
  const r = notifyResultOf(e);
  if (r === "sent") return ["已发送", "ok"];
  if (r === "suppressed") {
    const code = e?.code || "";
    const lab = code === "muted" ? "静音跳过" : (code === "cooldown" || code === "quota_day") ? "限流拦截" : "已拦截";
    return [lab, "warn"];
  }
  return ["发送失败", "bad"];
}
function reportTriageHtml(tr, {showPending = false} = {}) {
  const m = tr && reportTriageMeta(tr.status);
  if (!m) return showPending ? `<span class="badge b-mute">${esc(REPORT_TRIAGE_DEF?.pending || "")}</span>` : "";
  const who = [tr.by ? esc(tr.by) : "", tr.t ? ts(tr.t) : ""].filter(Boolean).join(" · ");
  return `<span class="badge b-${m[1]}">${esc(m[0])}</span>`
    + (tr.issue != null ? `<span class="rr-ti">#${esc(tr.issue)}</span>` : "")
    + (tr.note ? `<span class="rr-tn">${esc(tr.note)}</span>` : "")
    + (who ? `<span class="sm mut nw">${who}</span>` : "");
}
// 占用条的图例条目（接进 tlShow 的 items）；pre 是说明前缀
const occItems = (c, pre = "") => [
  ["occ_done", pre + "已跑", tlSw(jobBar("done", false, 0, 1, 22, 10, c))],
  ["occ_run", pre + "在跑", tlSw(jobBar("running", false, 0, 1, 22, 10, c, .45)), pre + "在跑（填色到现在，右端是预计结束）"],
  ["occ_plan", pre + "排队", tlSw(jobBar("queued", false, 0, 1, 22, 10, c)), pre + "排队（worker 按放行规则推演，同机各项目一起排）"],
  ["occ_failed", pre + "失败", tlSw(jobBar("failed", false, 0, 1, 22, 10, "var(--bad)"))],
  ["occ_stop", pre + "停下重排", tlSw(jobBar("failed", false, 0, 1, 22, 10, "var(--warn)"))]];
function occBars(items, y, h, c, o) {
  const lay = o.layout || {n: Math.max(1, ...items.map(x => (x.k || 0) + 1)), over: false};
  const pad = lay.pad ?? 4, th = (h - pad) / lay.n, bh = Math.max(4, th - 1), now = TL.cfg.now();
  const drawOne = (x, k) => {
    const xa = c.cl(x.t0), w = Math.max(1.5, c.cl(x.t1) - xa - 1), yy = y + pad / 2 + k * th, st = OCC_BAR[x.st] || "done";
    c.seen.add("occ_" + x.st);
    let r = jobBar(st, false, xa, yy, w, bh, x.st === "failed" ? "var(--bad)" : x.st === "stop" ? "var(--warn)" : o.color(x.p),
      st === "running" ? (c.cl(now) - xa) / w : 0, tip(o.text(x)));
    if (w > 56 && th >= 11.5) r += `<text x="${xa + 4}" y="${yy + bh / 2 + 3.5}" style="font-size:10px;pointer-events:none;fill:${st === "done" ? "#fff" : "var(--fg)"}">${esc(fit(o.label(x), w - 8, o.pre ? o.pre(x) : true))}</text>`;
    return r;
  };
  let s = "";
  const over = [];
  for (const x of items) {
    if (!c.win(x.t0, x.t1)) continue;
    if (lay.over && x.k >= lay.n - 1) over.push(x);
    else s += drawOne(x, x.k || 0);
  }
  if (over.length) {
    const yy = y + pad / 2 + (lay.n - 1) * th;
    for (const m of tlOverflow(over, c, 1)) {
      if (m.items.length === 1) s += drawOne(m.items[0], lay.n - 1);
      else s += tlMoreBar(m.xa, yy, Math.max(1.5, m.xe - m.xa), bh,
        m.items.map(x => `${o.pre ? o.pre(x) : x.p ? x.p + " " : ""}${o.label(x)}（${occState(x)} · ${tsHM(x.t0)}→${tsHM(x.t1)}）`));
    }
  }
  return s;
}

// 全站唯一分段/单段进度条（#367）：过滤 w <= 0 与非有限值空段，总宽严格等于 Math.min(100, sumW)%；
// 内层 .bar-fill 定宽，子段按 flex: w 1 0 分配（段间用 inset 1px 阴影分隔、不增额外宽度），与外层 <b> 标线精确对齐；
// 所有段过滤后为空时不渲染 .bar-fill（消除 0% 细竖线）。
function segBar(segs, {cls = "bar big", style = "", tip: barTip = "", marks = ""} = {}) {
  const valid = (segs || []).filter(s => s && Number.isFinite(s.w) && s.w > 0);
  let fill = "";
  if (valid.length) {
    const sumW = Math.min(100, valid.reduce((a, s) => a + s.w, 0));
    const items = valid.map(s => {
      const st = [`flex:${s.w} 1 0`, `background-color:${s.bg}`];
      if (s.op != null && s.op !== 1) st.push(`opacity:${s.op}`);
      const c = s.cls ? ` class="${s.cls}"` : "";
      const t = s.tip ? " " + tip(s.tip) : "";
      const lbl = s.label && s.w >= 12 ? `<span>${esc(s.label)}</span>` : "";
      return `<i${c} style="${st.join(";")}"${t}>${lbl}</i>`;
    }).join("");
    fill = `<span class="bar-fill" style="width:${sumW}%">${items}</span>`;
  }
  const stAttr = style ? ` style="${style}"` : "";
  const tipAttr = barTip ? " " + tip(barTip) : "";
  return `<div class="${cls}"${stAttr}${tipAttr}>${fill}${marks}</div>`;
}

// 全站唯一 GPU 竖柱阵列（#404，总览主机卡与组内服务器卡共用）：
// cards 每项：{h, bg, tip, vram?, vramBg?}，h 为 0–100 的利用率填充高度，可选 vram 为 0–100 的底部每卡显存微条宽度。
// 按卡数自适应柱宽：1–2 卡宽柱（.one），3–4 卡中柱，≥ 5 卡窄柱（.many），保证 8 卡在 375px 与 300px 卡片内不溢出。
function gpuTiles(cards) {
  if (!cards?.length) return "";
  const sz = cards.length < 3 ? " one" : cards.length >= 5 ? " many" : "";
  const hasVram = cards.some(c => c.vram != null);
  return `<div class="gt${sz}${hasVram ? " has-v" : ""}">${cards.map(c => {
    const h = Math.max(0, Math.min(100, Math.round(c.h || 0)));
    const bar = `<span class="gt-u"><b style="height:${h}%;background:${c.bg || "var(--muted)"}"></b></span>`;
    const v = hasVram ? `<span class="gt-v">${c.vram > 0 ? `<b style="width:${Math.max(0, Math.min(100, Math.round(c.vram)))}%;background:${c.vramBg || "var(--ok)"}"></b>` : ""}</span>` : "";
    return `<i ${c.tip ? tip(c.tip) : ""}>${bar}${v}</i>`;
  }).join("")}</div>`;
}

/* ---------- 全站唯一 ? 问号微提示引擎（#456、#769，工作台与项目页共用） ---------- */
let HTIP = null;                 // 当前打开的问号微提示：{key, btn}
let HTIP_CFG = {tips: {}, moreHtml: null, closeIcon: () => "✕"};
function helpTipConfig(cfg) { HTIP_CFG = {...HTIP_CFG, ...cfg}; }
function helpTip(key) {
  const t = HTIP_CFG.tips?.[key];
  if (!t) return "";
  return `<button type="button" class="htip-btn" data-help="${esc(key)}" aria-label="${esc(t.title)} 说明" aria-expanded="false" aria-haspopup="dialog">?</button>`;
}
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
  const vw = window.innerWidth || 1280;
  const [bTop, bBot] = viewBand();
  const vt = bBot > bTop ? bTop : 0, vb = bBot > bTop ? bBot : (window.innerHeight || 900);
  const pad = 10;
  const bandH = Math.max(120, Math.round(vb - vt - pad * 2));
  el.style.maxHeight = `${bandH}px`;
  const r = btn.getBoundingClientRect ? btn.getBoundingClientRect() : {left: 100, right: 120, top: vt + 80, bottom: vt + 100};
  const h = Math.min(el.offsetHeight || 180, bandH);
  const placeTop = () => {
    if (r.bottom + 8 + h <= vb - pad) return Math.max(vt + pad, r.bottom + 8);
    if (r.top - h - 8 >= vt + pad) return r.top - h - 8;
    return Math.max(vt + pad, Math.min(vb - h - pad, r.top - h - 8));
  };
  if (vw <= 600) {
    el.style.left = `${pad}px`;
    el.style.right = `${pad}px`;
    el.style.bottom = "";
    el.style.top = `${Math.round(placeTop())}px`;
    return;
  }
  el.style.right = "";
  el.style.bottom = "";
  const w = el.offsetWidth || 320;
  let left = r.left - 8;
  if (left + w > vw - pad) left = vw - w - pad;
  if (left < pad) left = pad;
  el.style.left = `${Math.round(left)}px`;
  el.style.top = `${Math.round(placeTop())}px`;
}
function helpTipToggle(btn) {
  const key = btn?.dataset?.help;
  const t = key ? HTIP_CFG.tips?.[key] : null;
  if (!t) return;
  if (HTIP && HTIP.btn === btn) return helpTipClose();
  helpTipClose();
  const el = document.getElementById("htip");
  if (!el) return;
  const pts = (t.pts || []).map(x => `<li>${esc(x)}</li>`).join("");
  const more = typeof HTIP_CFG.moreHtml === "function" ? (HTIP_CFG.moreHtml(key, t) || "") : "";
  const xIco = typeof HTIP_CFG.closeIcon === "function" ? HTIP_CFG.closeIcon() : "✕";
  el.innerHTML = `<div class="htip-hd"><b>${esc(t.title)}</b><button type="button" class="ib htip-x" data-help-close aria-label="关闭说明">${xIco}</button></div>`
    + `<p class="htip-def">${esc(t.def)}</p>`
    + (pts ? `<ul class="htip-pts">${pts}</ul>` : "")
    + more;
  el.hidden = false;
  btn.setAttribute("aria-expanded", "true");
  HTIP = {key, btn};
  helpTipPlace();
}
function helpTipBind() {
  document.addEventListener("click", e => {
    const hb = e.target?.closest?.("[data-help]");
    if (hb) { e.preventDefault(); e.stopPropagation(); return helpTipToggle(hb); }
    if (e.target?.closest?.("[data-help-close]")) { e.preventDefault(); return helpTipClose(); }
    if (HTIP && !e.target?.closest?.("#htip")) helpTipClose();
  });
  document.addEventListener("keydown", e => { if (e.key === "Escape" && HTIP) { e.preventDefault(); helpTipClose(); } });
  window.addEventListener("resize", () => { if (HTIP) helpTipPlace(); });
  document.addEventListener("scroll", e => { if (HTIP && e.target?.id !== "htip" && !e.target?.closest?.("#htip")) helpTipClose(); }, true);
}


