/* ---------- 记录 ---------- */
// 筛选（分类、服务器、人、关键字）都在地址里，刷新、分享照样打开；改筛选只换地址、不记历史。
// 分类是顶栏的选项卡（带条数），搜索边打边筛；按天分组，先取 LOGN 条，往下「加载更早」再取
const LOGN = 200, LOG_CATS_TTL_MS = 60000;
let LOG = null, LGQ = null, LGT = null; // LOG：当前筛选取到的记录 {key, rows, cats, catsAt, more, busy, gen, err, stale}；LGQ：搜索框里的字；LGT：停手再筛的计时
const rowKey = e => e.nid
  ? `${e.t}|${e.kind}|${e.nid}`
  : `${e.t}|${e.kind}|${e.host || ""}|${e.to || ""}|${e.category || ""}|${e.result || ""}|${e.code || ""}|${e.msg}|${e.detail || ""}|${e.reason || e.error || ""}`;
const logHref = f => { const q = new URLSearchParams(Object.entries(f).filter(([, v]) => v)).toString(); return "#/log" + (q ? "?" + q : ""); };
async function logLoad(f, mode) {      // mode：空是换了筛选，"new" 是采集了新的一轮（新的接在前面），"old" 是加载更早
  const L = LOG, q = {...f, limit: LOGN};
  if (mode === "old") q.before = L.rows.at(-1).t + 1;          // 同一秒的可能跨页：含上这一秒、去重
  else if (mode !== "new" || !L.cats || (Date.now() - (L.catsAt || 0) >= LOG_CATS_TTL_MS)) q.cats = 1;  // 换筛选或每 60s 限频刷新分类统计，避免每 15s 全扫（#519）
  const qs = new URLSearchParams(q).toString();
  if (!mode) etagClear("log:" + qs);                           // 换筛选时 L.rows 仍是旧筛选的淡显数据，清旧 ETag 确保 A→B→A 不因 304 误留 B 的列表
  L.busy = true; L.gen = D.generated;
  let unchanged = false;
  try {
    const res = await etagFetch("records.json?" + qs, "log:" + qs, {retry: true});
    if (res.notModified) {
      unchanged = true;
      if (q.cats) L.catsAt = Date.now();
      L.err = null;
    } else {
      const j = res.body, seen = new Set(), all = mode === "old" ? [...L.rows, ...j.rows] : mode === "new" ? [...j.rows, ...L.rows] : j.rows;
      L.rows = all.filter(e => !seen.has(rowKey(e)) && seen.add(rowKey(e))).sort((a, b) => b.t - a.t);
      if (mode !== "new") L.more = j.more;
      if (j.cats) { L.cats = j.cats; L.catsAt = Date.now(); }
      L.err = null;
    }
  } catch (e) { L.err = "记录读不了：" + (e.message || e); L.rows ||= []; }
  L.busy = L.stale = false;
  if (LOG !== L || unchanged) return;
  if (document.activeElement?.id === "lgq") { FFOCUS = "lgq"; render("keep"); }     // 正在搜索框里打字：照样重画，光标放回去
  else render(false);
}
function logSet(ch) {
  if (!("q" in ch) || ch.q !== (LGQ ?? "").trim()) LGQ = null;       // 打字触发的保留原样（含末尾空格），别处改的以地址为准
  if (document.activeElement?.id === "lgq") FFOCUS = "lgq";
  clearTimeout(LGT);
  nav(logHref({...route().f, ...ch}));
}
// 顶栏的分类选项卡：条数是同样筛选（服务器、人、关键字）下各分类的，没有记录的分类不列
function logTabs(f) {
  const c = LOG?.cats, all = c && Object.values(c).reduce((a, b) => a + b, 0);
  const tabs = [["", "全部", all], ...(D.event_cats || []).map(([k, n]) => [k, n, c?.[k] || 0])].filter(([k, , n]) => !k || !c || n || k === f.cat);
  const tabF = k => {
    const nxt = {...f, cat: k};
    if (k !== "notify") { delete nxt.to; delete nxt.ncat; delete nxt.nres; }
    else { delete nxt.host; delete nxt.who; }
    return nxt;
  };
  return `<nav class="ftabs lgtabs">${tabs.map(([k, n, ct]) => `<a class="ftab${(f.cat || "") === k ? " on" : ""}" href="${esc(logHref(tabF(k)))}">${esc(n)}${c ? `<span class="ct">${ct}</span>` : ""}</a>`).join("")}</nav>`;
}
const dayName = t => { const d = new Date(t * 1000), n = new Date(); return (d.toDateString() === n.toDateString() ? "今天 · " : "") + `${tsMD(t)} 周${"日一二三四五六"[d.getDay()]}`; };
const LOGKEEP = "问题报告、掉线与恢复、平台操作、登录退出、主机清单与人员的改动、租期、保活守护、共享盘告警、看板自身的采集出错保留一年；队列、worker 与推送审计记录保留 30 天。";
// 记录页的列表按天一块（.lgblk：这天的表头加 recList），#lglist 归脚本管（data-own），render 的局部更新不碰它（#604）。
// 每次 render 之后 logSync 按天对齐：签名没变的块原样留着，变了的块内部经 morphHtml 局部更新（行带 data-mk，只插新来的），新的天插入、没了的删掉。
// 来了新的一轮只动最前面那天，「加载更早」只动末尾；签名要包住影响这块输出的全部状态（行、展开、处置浮窗、服务器名与使用人、项目、哪几行正是开着的抽屉），漏一项就会显示旧的
function logDays(f) {
  const ctx = JSON.stringify([f.host || "", LIVE, !!ME?.admin, D.hosts.map(h => [h.id, h.label]), D.fleet ? [...D.fleet.servers, ...D.fleet.mine].map(x => [x.id, x.holder]) : 0,
    Object.keys(fops().people || {}), D.projects.map(p => [p.id, p.title]), D.proj_meta || 0, D.colors, D.event_kinds || 0]);
  const out = [], pop = POP?.k === "rtriage" ? JSON.stringify([POP.draft, POP.err, POP.busy]) : "";
  const here = location.hash.startsWith("#/log") ? null : location.hash;        // 开着抽屉：指向它的那几行不再是链接（recTarget），只标这几行
  let day = null, cur = null;
  for (const e of LOG.rows) {
    const d = new Date(e.t * 1000).toDateString();
    if (d !== day) { day = d; out.push(cur = {k: d, rows: [], sig: [ctx, dayName(e.t)]}); }
    const k = rowKey(e);
    cur.rows.push(e);
    cur.sig.push(k + (REXP.has(k) ? "\n+" : "") + (here && recDest(e) === here ? "\n=" : "") + (e.report_id ? "\n" + JSON.stringify(e.triage || 0) + (pop && POP.id === e.report_id ? pop : "") : ""));
  }
  for (const d of out) d.sig = d.sig.join("\n");
  return out;
}
const logInner = (d, f) => `<div class="lgday"><b>${dayName(d.rows[0].t)}</b><span class="sm mut">${d.rows.length} 条</span></div>` + recList(d.rows, {showHost: !f.host, day: true});
const logBlock = (d, f) => `<section class="lgblk" data-mk="d:${esc(d.k)}">${logInner(d, f)}</section>`;
function logSync(f) {
  const box = MORPH_OK && LOG?.rows && document.getElementById("lglist");
  if (!box) return;
  const days = logDays(f);
  if (!box.firstElementChild) {                        // 刚整块写过（换页、换筛选）：一次写进去
    box.innerHTML = days.map(d => logBlock(d, f)).join("");
    days.forEach((d, i) => { box.children[i]._sig = d.sig; });
    return;
  }
  const have = new Map([...box.children].map(el => [el.getAttribute("data-mk"), el]));
  let at = box.firstElementChild;
  for (const d of days) {
    const k = "d:" + d.k;
    let el = have.get(k);
    if (el) { have.delete(k); if (el._sig !== d.sig) { morphHtml(el, logInner(d, f)); el._sig = d.sig; } }
    else { const t = document.createElement("template"); t.innerHTML = logBlock(d, f); el = t.content.firstElementChild; el._sig = d.sig; }
    if (el === at) at = at.nextElementSibling;
    else box.insertBefore(el, at);
  }
  for (const el of have.values()) el.remove();
}
function logPage(f) {
  if (!LIVE) return `<div class="card"><div class="empty">记录要经看板服务（labmon serve）打开才看得到。</div></div>`;
  const key = new URLSearchParams(f).toString();
  if (LOG?.key !== key) { LOG = {key, rows: LOG?.rows || null, cats: LOG?.cats, stale: !!LOG?.rows}; logLoad(f); }    // 换筛选时先淡显旧的，不闪「读取中」
  else if (LOG.gen !== D.generated && !LOG.busy) logLoad(f, "new");
  const L = LOG, F = D.fleet, isNotify = f.cat === "notify";
  const opt = (v, name, on) => `<option value="${esc(v)}"${on ? " selected" : ""}>${esc(name)}</option>`;
  const sel = (k, ico, all, opts) => `<label class="lgsel${f[k] ? " on" : ""}">${icon(ico)}<select data-lg="${k}" aria-label="${all}">${opt("", all)}${opts}</select>${icon("chev")}</label>`;
  const chip = (k, ico, text) => `<button class="lgchip" data-lg="rm" data-k="${k}" aria-label="去掉筛选：${esc(text)}">${icon(ico)}${esc(text)}${icon("x")}</button>`;
  let filtersHtml = "", on = [];
  if (isNotify) {
    const rawAccs = (D.accounts || (ACC?.users?.users || []).map(u => ({name: u.name, person: u.fleet_person})))
      .filter(a => a && a.name);
    const accMap = new Map(rawAccs.map(a => [a.name, a.person && a.person !== a.name ? `${a.name}（${a.person}）` : a.name]));
    if (f.to && !accMap.has(f.to)) accMap.set(f.to, f.to);
    const accs = [...accMap.entries()].sort((a, b) => byName(a[0], b[0]));
    const ncats = pushCatsFor(!!ME?.admin, {includeExtra: true}).map(c => [c.id, c.label]);
    if (f.ncat && !ncats.some(x => x[0] === f.ncat)) ncats.push([f.ncat, pushCatLabel(f.ncat)]);
    const nresOpts = Object.entries(NOTIFY_RES_LABELS);
    filtersHtml = (ME?.admin && accs.length ? sel("to", "users", "全部成员", accs.map(([id, nm]) => opt(id, nm, f.to === id)).join("")) : "")
      + sel("ncat", "bell", "全部推送类别", ncats.map(([id, nm]) => opt(id, nm, f.ncat === id)).join(""))
      + sel("nres", "sliders", "全部状态", nresOpts.map(([id, nm]) => opt(id, nm, f.nres === id)).join(""));
    on = [
      f.to && chip("to", "users", accMap.get(f.to) || f.to),
      f.ncat && chip("ncat", "bell", pushCatLabel(f.ncat)),
      f.nres && chip("nres", "sliders", NOTIFY_RES_LABELS[f.nres] || f.nres),
      f.q && chip("q", "search", `“${f.q}”`),
    ].filter(Boolean);
  } else {
    const hosts = [...D.hosts.map(h => [h.id, h.label]), ...(F ? [...F.mine, ...F.servers].map(x => [x.id, x.holder ? `${x.holder} ${x.id}` : x.id]) : [])]
      .filter(([id], k, a) => a.findIndex(x => x[0] === id) === k).sort((a, b) => byName(a[0], b[0]));
    if (f.host && !hosts.some(x => x[0] === f.host)) hosts.push([f.host, f.host]);         // 已不在清单里的服务器
    const people = Object.keys(fops().people || {}).sort(byName);
    if (f.who && !people.includes(f.who)) people.push(f.who);
    filtersHtml = sel("host", "server", "全部服务器", hosts.map(([id, nm]) => opt(id, nm, f.host === id)).join(""))
      + (people.length ? sel("who", "users", "全部的人", people.map(x => opt(x, x, f.who === x)).join("")) : "");
    on = [f.host && chip("host", "server", hosts.find(x => x[0] === f.host)[1]), f.who && chip("who", "users", f.who), f.q && chip("q", "search", `“${f.q}”`)].filter(Boolean);
  }
  const hasNotifySub = isNotify && !!(f.to || f.ncat || f.nres);
  const n = hasNotifySub ? (L.rows ? (L.more ? `${L.rows.length}+` : L.rows.length) : null)
    : L.cats && (f.cat ? L.cats[f.cat] || 0 : Object.values(L.cats).reduce((a, b) => a + b, 0));
  let s = `<div class="lgbar">
    <label class="lgq">${icon("search")}<input id="lgq" type="search" placeholder="${isNotify ? "搜索推送正文、类别或原因" : "搜索记录里的文字"}" value="${esc(LGQ ?? f.q ?? "")}" aria-label="搜索记录" autocomplete="off"></label>
    ${filtersHtml}
    <span class="sp"></span><span class="sm mut nw">${n != null && !L.stale ? `共 ${n} 条 ` : ""}${helpTip("log_keep")}</span></div>`;
  if (on.length) s += `<div class="lgon"><span class="sm mut">筛选</span>${on.join("")}<button class="lglink" data-lg="clear">全部清除</button></div>`;
  s += `<div class="card rlog${L.stale ? " stale" : ""}">`;
  if (!L.rows) return s + `<div class="empty">读取中…</div></div>`;
  if (!L.rows.length) s += `<div class="empty" style="padding:14px 0">${key ? "没有符合筛选的记录。" : "还没有记录。"}</div>`;
  s += `<div id="lglist" data-own>${MORPH_OK ? "" : logDays(f).map(d => logBlock(d, f)).join("")}</div>`;   // 列表由 render 之后的 logSync 填；DOM 桩里没有真 DOM，直接内联
  if (L.more) s += `<div class="lgmore"><button class="btn" data-lg="more" ${L.busy ? "disabled" : ""}>${L.busy ? "读取中…" : "加载更早"}</button></div>`;
  if (L.err) s += `<div class="rn-err">${esc(L.err)}</div>`;
  return s + `</div>`;
}

/* ---------- 总览 ---------- */
// 各项目看板的告警（失败、队列进程不在、GPU 空转等）：总览的告警数与列表都算上，每条带项目名。
// 主机级的（磁盘余量、自定义检查）同机几个项目报的是同一句，只列一次、写上都有谁
const projAlerts = () => { const by = new Map(); for (const p of D.projects) for (const m of p.alert_msgs || []) by.set(m, [...(by.get(m) || []), p]);
  return [...by].map(([m, ps]) => ({ps, m})); };
// 页面上的项目名，后面带一个空格：配色点 + 标题（悬停 id）。几个项目时才写，always 总写（指令的对象）；plain 只要文字（悬停提示、受影响列表）
// 普通用户此刻能用的主机：单独分配给这人的（ME.hosts），加上快照里给这人看的主机（所属共有池或本人项目有车道的，users.access 的 hosts）
const myHosts = () => [...new Set([...(ME?.hosts || []), ...D.hosts.map(h => h.id)])];
// 普通用户是否属于至少一个有主机的共有型算力池（#212）：算作已有可用算力，不再弹无可用主机提示
const hasPoolCompute = () => !!(ME?.pools?.length || (D.pool?.pools || []).some(p => (p.total ?? p.hosts?.length ?? 0) > 0));
const visibleProject = id => !!id && (!LIVE || D.projects.some(p => p.id === id) || (!!ME?.admin && !!D.proj_meta?.[id]));
const projName = (id, {always = false, plain = false} = {}) => {
  const ownP = id ? D.projects.find(p => p.id === id) : null;
  const meta = !ownP && id ? D.proj_meta?.[id] : null;
  if (!id || (!always && !meta && D.projects.length < 2 && (!LIVE || ME?.admin))) return "";
  const t = ownP ? (ownP.title || id)
    : meta ? (meta.person ? `${meta.person} · ${meta.title || id}` : (meta.title || id))
    : id;
  return plain ? t + " " : `<span class="nw"><span class="dot" style="background:${color(id)}"></span> <span ${tip(id)}>${esc(t)}</span></span> `;
};
let AL_EXP = false;                // 总览告警超 5 条时默认折叠，点击展开/收起
// 统一主机 GPU 核心展示唯一实现（#415、#690 U3a、#789、#833）：卡片模式（默认）与总览紧凑行（compact=true）共用同一显存汇总、利用率、MPS 分支、外部占卡判定与逐卡悬停文案
function hostGpuBlock(h, gs, {compact = false, isEph = false, extraOut = null} = {}) {
  if (!gs.length) {
    if (compact) {
      const specTxt = isEph && (h.spec || h.accel) ? `<b>${esc(ephemeralSpec(h))}</b>` : "无 GPU（仅 CPU）";
      return `<div class="hrow-gpu hrow-nogpu"><span class="hrow-vram sm mut">${specTxt}</span><span class="hrow-bar-col"></span><span class="hrow-util sm mut">—</span></div>`;
    }
    return `<div class="hc-nogpu sm mut">无 GPU（仅 CPU）</div>`;
  }
  const allMps = gs.every(g => g.backend === "mps");
  const cardTips = gs.map(g => {
    const isMps = g.backend === "mps", U = utilText(gpuBusy(h, g.i), g.util), up = unacctPaused(h, g), umb = g.unacct_mb || 0;
    const utip = isMps ? `（${g.name || "Apple Silicon MPS"} 统一内存，默认单卡互斥）`
      : up ? `；外部占卡暂停放行${umb ? `（约 ${mb2g(umb)} GiB）` : ""}${g.unacct_why ? `：${g.unacct_why}` : ""}`
      : umb >= 512 ? `；外部未归因显存约 ${mb2g(umb)} GiB` : "";
    return `GPU ${g.i}${g.name ? " " + g.name : ""}：显存 ${mb2g(g.used)}/${mb2g(g.total)} GiB（${pct(g.used, g.total)}%），${isMps ? "MPS 逻辑卡" : U.tip}${utip}`;
  });
  const vUsed = gs.reduce((a, g) => a + (g.used || 0), 0), vTot = gs.reduce((a, g) => a + (g.total || 0), 0);
  const vPct = vTot ? 100 * vUsed / vTot : 0;
  const anyUp = gs.some(g => unacctPaused(h, g)), sumUmb = gs.reduce((a, g) => a + (g.unacct_mb || 0), 0);
  const hU = allMps ? null : utilText(utilAvg(gs.map(g => gpuBusy(h, g.i)), gs.map(g => g.util)));
  const gpuTip = [allMps ? `MPS 统一内存（${gs.length} 卡）` : hU.tip, ...cardTips].join("\n");
  const vbar = segBar([{w: vPct, bg: anyUp ? "var(--warn)" : vPct >= 90 ? "var(--bad)" : "var(--ok)"}], {cls: compact ? "bar xs hrow-bar" : "bar xs"});
  const extTag = anyUp ? `<span class="badge b-warn">外部占卡</span>` : sumUmb >= 512 ? `<span class="hc-ext mut nw">外${mb2g(sumUmb)}G</span>` : "";
  const vrHtml = vTot ? `${mb2g(vUsed)}<small>/${mb2g(vTot)}G</small>` : "—";
  if (compact) {
    const cntTxt = isEph && (h.spec || h.accel) ? esc(ephemeralSpec(h)) : allMps ? `MPS ${gs.length}卡` : `${gs.length}卡`;
    const utilHtml = allMps ? `<span class="mut">统一内存</span>` : `<span class="num">${hU.big}</span>`;
    if (extraOut && extTag) extraOut.push(extTag);
    const inlineExt = !extraOut && extTag ? `<span class="hrow-ext">${extTag}</span>` : "";
    return `<div class="hrow-gpu" ${tip(gpuTip)}><span class="hrow-vram"><span class="hrow-cnt">${cntTxt}</span><span class="num hrow-vr">${vrHtml}</span></span><span class="hrow-bar-col">${vbar}</span><span class="hrow-util">${utilHtml}</span>${inlineExt}</div>`;
  }
  const left = allMps
    ? `<span class="hc-gl"><b>MPS</b><span class="mut">${gs.length}卡</span><span class="hc-vr num">${vrHtml}</span></span>`
    : `<span class="hc-gl"><span class="hc-cnt">${gs.length}卡</span><span class="hc-vr num">${vrHtml}</span>${extTag}</span>`;
  const right = allMps
    ? `<span class="hc-gr mut">统一内存</span>`
    : `<span class="hc-gr num"><span class="mut">利用</span> <b>${hU.big}</b></span>`;
  return `<div class="hc-gpu" ${tip(gpuTip)}><div class="hc-gt">${left}${right}</div>${vbar}</div>`;
}
// 主机卡与总览紧凑行共用的状态备注、运行/等待汇总、租期尾签与离线提示（唯一生成，避免双份漂移）
function hostRowCommon(h, now, st, isEph, noteCls) {
  const runN = jobsOf(h).length, waitN = (h.status?.waiting || []).length;
  const ephHo = isEph ? ephemeralHandover(h, now) : null;
  const jobSum = runN || waitN
    ? `<span class="hc-jobs">${runN ? `<b class="hc-run">${runN}运</b>` : ""}${runN && waitN ? `<span class="mut">·</span>` : ""}${waitN ? `<span class="hc-wait">${waitN}等</span>` : ""}</span>`
    : ephHo ? `<span class="hc-jobs mut" ${tip(ephHo.text)}>待交棒</span>` : "";
  const exHtml = expiryHtml(h, now), rtHtml = isEph ? ephemeralRateHtml(h) : "", rnChip = !isEph ? renewChip(h) : "";
  const metaTail = [exHtml, rtHtml, rnChip].filter(Boolean).join(" ");
  const stNote = st.detail && st.detail !== st.label && (st.code === "prep" || st.code === "draining" || st.code === "down")
    ? `<span class="sm mut ${noteCls}">${esc(st.detail)}</span>` : "";
  const opL = hostOpLabel(h);
  const offInner = h.error && opL ? `<span class="mut" ${tip(hostOpTip(h))}>${esc(opL)}，完成后自动恢复</span>`
    : h.error ? `<span style="color:var(--bad)">${esc(h.error)}</span>`
    : `<span class="mut">${h.lan_off ? "不在内网，暂停采集" : "等待首次采集"}</span>`;
  return {jobSum, metaTail, stNote, offInner};
}
// 唯一主机卡组件（#690 U3a、#775）：总览主机墙（mode="wall"）、统一主机页（mode="hosts"）、独立主机页（mode="custom"）、主机页顶部（mode="page"）与「我的 Colab」（mode="colab"）共用；
// 点击区（.hc-main）与独立操作区（.hc-acts）物理分离为兄弟节点，停止实例/关机/还卡/停止 worker 绝不放入 data-drw/data-go 点击区内
function hostCard(h, opts = {}) {
  const mode = opts.mode || "wall", where = opts.where || (mode === "page" ? "host" : mode === "colab" ? "colab" : mode === "hosts" ? "hosts" : mode === "custom" ? "custom" : "home");
  const isPage = mode === "page", isCustom = mode === "custom", isHosts = mode === "hosts", now = D.generated || Date.now() / 1000;
  const c = hostCaps(h), isEph = c.source === "ephemeral", isLoc = c.home?.[0] === "local";
  const info = h.status?.info, gs = info?.gpus || [], m = info?.mem;
  const st = hostState(h, now), tagsHtml = hostTags(h, {now});
  const sx = (isEph || isLoc) ? null : (opts.shared !== undefined ? opts.shared : sharedParts());
  const dl = diskLine(h, {shared: sx, compact: !isPage});
  const cpuTot = info ? (info.cpu_quota || info.nproc || 0) : 0, cpuThr = thrTag(h);
  const cpuSpan = info ? `<span class="hc-rv num"><b>CPU</b> ${info.cpu_used != null ? g1(info.cpu_used) : "—"}/${cpuTot ? g1(cpuTot) : "—"}${cpuThr ? ` ${cpuThr}` : ""}</span>` : "";
  const memSpan = info ? `<span class="hc-rv num"><b>内存</b> ${m ? `<span style="${m.limit && m.used / m.limit >= 0.9 ? "color:var(--bad)" : ""}">${g1(m.used)}/${g1(m.limit)}G</span>` : "—"}</span>` : "";
  const diskSpan = dl ? `<span class="hc-rv hc-disk"><b>盘</b> ${dl.html}</span>` : "";
  const {jobSum, metaTail, stNote, offInner} = hostRowCommon(h, now, st, isEph, "hc-stnote");
  let customExtra = "";
  if (isCustom && isLoc) {
    const meta = opts.meta || null;
    const linkTxt = c.link === "agent" ? "主动连 Agent" : `SSH${meta?.ssh ? ` · ${meta.ssh}${meta.port && meta.port !== 22 ? ":" + meta.port : ""}` : ""}`;
    const ownerTxt = c.tenancy === "personal" || c.tenancy === "owner_shared"
      ? `机主 ${h.owner || "本人"}${c.tenancy === "owner_shared" ? "（已共享）" : ""}`
      : "公共固定机";
    const qTags = standaloneQuotaTags(h, meta).slice(0, 3).map(x => `<span class="chip">${esc(x)}</span>`).join("");
    customExtra = `<div class="hc-custom-meta sm mut"><span>${esc(linkTxt)}</span><span>·</span><span>${esc(ownerTxt)}</span>${qTags ? `<span class="hc-qtags">${qTags}</span>` : ""}</div>`;
  }
  let body = "";
  if (isPage) {
    const it = (ic, html, t = "") => `<span class="it" ${t ? tip(t) : ""}>${icon(ic)}<span>${html}</span></span>`;
    const notes = [];
    if (isEph) {
      if (h.spec || h.accel) notes.push(it("cloud", `规格 <b>${esc(ephemeralSpec(h))}</b>${h.instance_id ? ` <span class="mut">实例 ${esc(h.instance_id)}</span>` : ""}${h.project ? ` · ${visibleProject(h.project) ? `<a href="#/p/${encodeURIComponent(h.project)}">${esc(h.project)}</a>` : esc(h.project)}` : ""} <span class="mut">（个人付费算力，不计入组内份额）</span>`));
      const up = ephemeralUptime(h, now);
      notes.push(it("clock", `${up.html}${h.started_at || info?.started ? ` <span class="mut">${ts(h.started_at || info.started)} 起</span>` : ""}`, up.tip));
      if (st.kind === "grace") notes.push(it("hourglass", `<span style="color:var(--warn);font-weight:600">${esc(st.grace.text)}</span>`, st.tip));
      else if (st.kind === "handover") notes.push(it("hourglass", `<span style="color:var(--accent);font-weight:600">${esc(st.handover.text)}</span>`, st.tip));
      else if (st.kind === "phase") notes.push(it("hourglass", `<span style="color:var(--warn);font-weight:600">当前阶段：${esc(st.detail)}（暂停 noprogress 与 ETA 推演）</span>`, st.tip));
    } else {
      const wda = workDiskAlertState(h);
      if (wda?.kind === "gate") notes.push(it("db", `<b style="color:var(--bad)">磁盘闸门已触发</b> <span class="mut">${esc(wda.dg.why || "已暂停放新任务")}</span>`));
      if (h.pool_id) notes.push(it("zap", `共有算力池 <a href="#/pool">${esc(h.pool_label || h.pool_id)}</a> <span class="mut">${h.pool_exclusive ? "独占 · 请经池入口提交" : "开放 · 允许直投单台"}</span>`,
        h.pool_exclusive ? "这台主机归属独占共有算力池，请经算力池统一提交任务" : "这台主机归属开放共有算力池，既可经算力池提交也可直投单台"));
      if (h.borrow) notes.push(it("users", `${esc(borrowText(h.borrow, now))}${!h.borrow.swap && LIVE && srvById(h.id) ? ` <a href="${DH.srv(h.id)}">借用详情</a>` : ""}`
        + (BMSG?.id === h.id ? `<span class="mut">（${esc(BMSG.msg)}）</span>` : ""),
        h.borrow.swap ? "如需修改借用约定，请联系管理员调整" : ""));
      const arBlk = autoRenewBlockText(srvById(h.id) || h);
      if (arBlk) notes.push(it("clock", `<span style="color:var(--warn)">${esc(arBlk)}</span>`));
      if (info?.started) notes.push(it("clock", `${info.os === "darwin" ? "主机" : "容器"}已运行 ${dur(now - info.started)} <span class="mut">${ts(info.started)} 启动</span>`));
      const L = h.lw;
      if (L?.risk && !h.borrow) notes.push(it("db", `${heatNum(lwHeat(L), `本地盘 labmon 之外写了 ${g1(lwOut(L))} GiB`)}，续租会清空`, lwText(L) + "\n各目录在下方「记录 · 本地盘」"));
      const deps = h.status?.local?.jobs || [], bad = deps.filter(r => !r.heal), miss = missW(h);
      if (deps.length || miss.length) notes.push(it("db", (bad.length ? `<b style="color:var(--bad)">本地依赖 ${deps.length} 格，${bad.length} 格续租后会失败</b>` : `本地依赖 ${deps.length} 格，续租后都能自愈`)
        + (miss.length ? `，<b style="color:var(--bad)">${miss.length} 格缺文件</b>` : ""),
        deps.map(r => `${r.project} ${r.job}：${r.files.length} 个文件 ${G(r.bytes)}，${healText([r])}`).join("\n") + "\n（明细在下方「记录 · 本地依赖」）"));
    }
    if (dl) notes.push(it("db", dl.html, dl.tip));
    if (notes.length) body = `<div class="hc-notes line">${notes.join("")}</div>`;
  } else if (info) {
    const projLine = isEph && h.project
      ? `<div class="hc-proj sm mut">项目：${visibleProject(h.project) ? `<a href="#/p/${encodeURIComponent(h.project)}">${esc(h.project)}</a>` : esc(h.project)}${h.spec || h.accel ? ` · ${esc(ephemeralSpec(h))}` : ""}</div>` : "";
    body = `${projLine}${hostGpuBlock(h, gs)}<div class="hc-res">${cpuSpan}${memSpan}${diskSpan}</div>${customExtra}`;
  } else {
    body = `<div class="hc-off-msg sm">${offInner}</div>${customExtra}`;
  }
  // 独立操作区（严格在 .hc-main 点击区之外，防误触）
  const safeActs = [], dangerActs = [];
  if (isPage) {
    if (isEph) {
      const sp = ephStopPop(h, where);
      if (sp) dangerActs.push(sp);
    } else {
      const lent = h.borrow && !h.borrow.swap && LIVE && srvById(h.id);
      const scm = c.platform_ops === "scm" && h.platform;
      if (scm) { const rb = renewBtns(h); if (rb) safeActs.push(rb); }
      else if (lent) {
        const bb = borrowBtns(lent);
        if (bb) dangerActs.push(bb);
        if (canOps() && lent.state !== "down") { const gr = goRenew(lent); if (gr) safeActs.push(gr); }
      } else if (canEditExt(h)) {
        if (isOwnStandalone(h)) safeActs.push(`<button type="button" class="btn mini-btn" data-drw="${esc(DH.extShare(h.id))}">${icon("users")}共享给…</button>`);
        safeActs.push(`<button type="button" class="btn mini-btn" data-drw="${esc(DH.ext(h.id))}">${icon("gear")}编辑配置</button>`);
      }
      if (isLoc && h.worker_up) {
        const sw = standaloneWkBtn(h);
        if (sw) dangerActs.push(sw);
      } else {
        const ws = workerStartBtn(h);
        if (ws) safeActs.push(ws);
      }
    }
  } else if (mode === "colab") {
    const sp = ephStopPop(h, where);
    if (sp) dangerActs.push(sp);
  } else if (isHosts || isCustom) {
    if (isEph) {
      const sp = ephStopPop(h, where);
      if (sp) dangerActs.push(sp);
    } else if (isLoc && (canEditExt(h) || canStopStandaloneWorker(h) || canStartWorker(h))) {
      if (canEditExt(h) && isOwnStandalone(h)) safeActs.push(`<button type="button" class="btn mini-btn" data-drw="${esc(DH.extShare(h.id))}">${icon("users")}共享给…</button>`);
      if (canEditExt(h)) safeActs.push(`<button type="button" class="btn mini-btn" data-drw="${esc(DH.ext(h.id))}">${icon("gear")}编辑</button>`);
      const sw = standaloneWkBtn(h);
      if (sw) (h.worker_up ? dangerActs : safeActs).push(sw);
    } else if (!isLoc && !h.worker_up) {
      const ws = workerStartBtn(h);
      if (ws) safeActs.push(ws);
    }
  } else {
    // 总览墙：仅对临时实例与可管理独立主机在独立操作区放快捷操作，常规集群机点卡片看详情即可
    if (isEph) {
      const sp = ephStopPop(h, where);
      if (sp) dangerActs.push(sp);
    } else if (isLoc && (canEditExt(h) || canStopStandaloneWorker(h) || canStartWorker(h))) {
      if (canEditExt(h) && isOwnStandalone(h)) safeActs.push(`<button type="button" class="btn mini-btn" data-drw="${esc(DH.extShare(h.id))}">${icon("users")}共享给…</button>`);
      if (canEditExt(h)) safeActs.push(`<button type="button" class="btn mini-btn" data-drw="${esc(DH.ext(h.id))}">${icon("gear")}编辑</button>`);
      const sw = standaloneWkBtn(h);
      if (sw) (h.worker_up ? dangerActs : safeActs).push(sw);
    }
  }
  const fb = [
    isEph && EPH_STOP_MSG?.host === h.id && EPH_STOP_MSG?.where === where ? `<div class="rn-state">${esc(EPH_STOP_MSG.m)}</div>` : "",
    isEph && EPH_STOP_ERR?.host === h.id && EPH_STOP_ERR?.where === where ? `<div class="rn-err">${esc(EPH_STOP_ERR.m)}</div>` : "",
    !isEph && WSTART_MSG?.host === h.id ? `<div class="rn-state">${esc(WSTART_MSG.m)}</div>` : "",
    !isEph && WSTART_ERR?.host === h.id ? `<div class="rn-err">${esc(WSTART_ERR.m)}</div>` : "",
    isLoc && SWK_MSG?.id === h.id ? `<div class="rn-state">${esc(SWK_MSG.m)}</div>` : "",
    isLoc && SWK_ERR?.id === h.id ? `<div class="rn-err">${esc(SWK_ERR.m)}</div>` : "",
    isPage && RERR[h.id] ? `<div class="rn-err">${esc(RERR[h.id])}</div>`
      : isPage && !isEph && (c.platform_ops === "scm" || h.borrow) ? fErr() : "",
  ].filter(Boolean).join("");
  const actsHtml = (safeActs.length || dangerActs.length)
    ? `<div class="hc-acts">${safeActs.join("")}${dangerActs.length ? `<span class="hc-danger">${dangerActs.join("")}</span>` : ""}</div>` : "";
  const sel = !isPage && opts.curDrw?.k === "host" && opts.curDrw.id === h.id ? " sel" : "";
  const offCls = !info || (!h.worker_up && !h.worker_slow) ? " off" : "";
  const clickTarget = DH.host(h.id);
  const mainAttr = isPage ? "" : ` tabindex="0" role="button" data-go="${esc(clickTarget)}" aria-label="${esc(h.label || h.id)} 的详情"`;
  const pinHtml = opts.pinnable ? pinBtn("host", h.id, h.label || h.id, !!opts.pinned) : "";
  return `<article class="hc${offCls}${isPage ? " hc-page" : ""}${sel}${opts.pinned ? " pinned" : ""}" data-hid="${esc(h.id)}" data-hcard="${esc(mode)}" data-mk="hc:${esc(h.id)}">`
    + `<div class="hc-main"${mainAttr}>`
    + `<div class="hc-hd"><div class="hc-t">${pinHtml}<span class="cdot" style="background:${hostDot(h)}"></span><b class="hc-name">${esc(h.label || h.id)}</b>${hostStateBadge(h, now)}${stNote}${tagsHtml ? `<span class="hc-tags">${tagsHtml}</span>` : ""}</div>`
    + `<div class="hc-meta">${jobSum}${metaTail ? `<span class="hc-lease nw">${metaTail}</span>` : ""}</div></div>`
    + `${body}</div>${actsHtml}${fb ? `<div class="hc-fb">${fb}</div>` : ""}</article>`;
}
// 总览标准模块列表、场景预设与按端形态独立偏好存储（#789、#790）
const HOME_MOD_IDS = ["kpi", "projects", "tasks", "hosts", "colab", "svc", "rec"];
const HOME_MOD_META = {
  kpi: {id: "kpi", name: "顶部 KPI 指标", desc: "运行/等待、显存、最早到期、预计完成与告警数"},
  projects: {id: "projects", name: "项目与调度", desc: "本人项目进度、预计完成、权重与优先/暂停"},
  tasks: {id: "tasks", name: "任务与时间线", desc: "占用时间线、运行中与等待中任务列表"},
  hosts: {id: "hosts", name: "主机概况", desc: "算力池水位条与主机状态列表"},
  colab: {id: "colab", name: "我的 Colab", desc: "个人 Colab 余额、费率与实例摘要", avail: () => !!D.my_colab},
  svc: {id: "svc", name: "看板服务", desc: "宿主机 Windows + WSL 体检与维护状态", avail: () => !!D.hostcheck, note: "隐藏后有异常提醒仍自动露出提醒条"},
  rec: {id: "rec", name: "记录", desc: "最近跑完、事件与临时指令折叠卡"},
};
const HOME_PREFS_VER = 1;
const HOME_MOBILE_HOST_LIMIT = 4;
const isNarrowView = () => (typeof window !== "undefined" && typeof window.innerWidth === "number" ? window.innerWidth : 1200) <= 860;
const homeViewportKind = () => (isNarrowView() ? "m" : "d");
const homeScopeKey = () => LIVE && ME ? `${ME.admin ? "admin" : "user"}:${ME.name}` : "static";
const homePrefsKey = (vp = homeViewportKind()) => `homePrefs:${homeScopeKey()}:${vp}`;
const homePinsKey = () => `homePins:${homeScopeKey()}`;
let HOME_HOSTS_ALL = false;            // 窄屏主机超过 4 台时是否临时展开全部
function defaultHomePrefs(vp = homeViewportKind()) {
  return {v: HOME_PREFS_VER, order: [...HOME_MOD_IDS], hidden: [], hostMode: "compact", tlOpen: true, taskListOpen: true};
}
const HOME_PRESETS = [
  {id: "focus", name: "实验聚焦", desc: "项目与任务优先，日常跑实验默认",
    build: vp => defaultHomePrefs(vp)},
  {id: "ops", name: "全局运维", desc: "主机概况前置、卡片展示，适合盯机运维",
    build: vp => ({...defaultHomePrefs(vp), order: ["kpi", "hosts", "tasks", "projects", "svc", "rec", "colab"], hostMode: "card", tlOpen: true, taskListOpen: true})},
  {id: "minimal", name: "极简盯屏", desc: "仅留指标、项目与任务，折叠时间线与低频区",
    build: vp => ({...defaultHomePrefs(vp), hidden: ["hosts", "colab", "svc", "rec"], tlOpen: false, taskListOpen: true})},
];
function normHomePrefs(raw, vp = homeViewportKind()) {
  const def = defaultHomePrefs(vp);
  if (!raw || typeof raw !== "object") return def;
  const rawOrd = Array.isArray(raw.order) ? raw.order.filter(id => HOME_MOD_IDS.includes(id)) : [];
  const order = [...new Set([...rawOrd, ...HOME_MOD_IDS])];
  const hidden = [...new Set((Array.isArray(raw.hidden) ? raw.hidden : []).filter(id => HOME_MOD_IDS.includes(id)))];
  const hostMode = raw.hostMode === "card" || raw.hostMode === "compact" ? raw.hostMode : def.hostMode;
  const tlOpen = typeof raw.tlOpen === "boolean" ? raw.tlOpen : def.tlOpen;
  const taskListOpen = typeof raw.taskListOpen === "boolean" ? raw.taskListOpen : def.taskListOpen;
  return {v: HOME_PREFS_VER, order, hidden, hostMode, tlOpen, taskListOpen};
}
function sameHomePrefs(a, b) {
  if (!a || !b) return false;
  if (a.hostMode !== b.hostMode || a.tlOpen !== b.tlOpen || a.taskListOpen !== b.taskListOpen) return false;
  if (a.order.length !== b.order.length || a.order.some((x, i) => x !== b.order[i])) return false;
  const ha = new Set(a.hidden), hb = new Set(b.hidden);
  return ha.size === hb.size && [...ha].every(x => hb.has(x));
}
// 一次性平滑迁移并清理 #789 临时单键（homeHostMode / homeTlOpen → homePrefs:<role>:<name>:<d|m>），上线后可删
function migrateLegacyHomePrefs() {
  const oldHm = ST.get("homeHostMode", null), oldTl = ST.get("homeTlOpen", null);
  const hasHm = oldHm && typeof oldHm === "object", hasTl = oldTl && typeof oldTl === "object";
  if (!hasHm && !hasTl) return;
  for (const vp of ["d", "m"]) {
    const k = homePrefsKey(vp);
    if (ST.get(k, null)) continue;
    const hm = hasHm && (oldHm[vp] === "card" || oldHm[vp] === "compact") ? oldHm[vp] : null;
    const tl = hasTl && typeof oldTl[vp] === "boolean" ? oldTl[vp] : null;
    if (hm !== null || tl !== null) {
      const base = defaultHomePrefs(vp);
      if (hm !== null) base.hostMode = hm;
      if (tl !== null) base.tlOpen = tl;
      ST.set(k, base);
    }
  }
  ST.del("homeHostMode");
  ST.del("homeTlOpen");
}
function homePrefs(vp = homeViewportKind()) {
  migrateLegacyHomePrefs();
  return normHomePrefs(ST.get(homePrefsKey(vp), null), vp);
}
function saveHomePrefs(next, vp = homeViewportKind()) {
  migrateLegacyHomePrefs();
  const norm = normHomePrefs(next, vp);
  ST.set(homePrefsKey(vp), norm);
  return norm;
}
function resetHomePrefs(vp = homeViewportKind()) {
  migrateLegacyHomePrefs();
  ST.del(homePrefsKey(vp));
  return defaultHomePrefs(vp);
}
const homeHostMode = (vp = homeViewportKind()) => homePrefs(vp).hostMode;
const homeTlOpen = (vp = homeViewportKind()) => homePrefs(vp).tlOpen;
const homeTaskListOpen = (vp = homeViewportKind()) => homePrefs(vp).taskListOpen;
const setHomeHostMode = (v, vp = homeViewportKind()) => saveHomePrefs({...homePrefs(vp), hostMode: v === "card" ? "card" : "compact"}, vp);
const setHomeTlOpen = (v, vp = homeViewportKind()) => saveHomePrefs({...homePrefs(vp), tlOpen: !!v}, vp);
const setHomeTaskListOpen = (v, vp = homeViewportKind()) => saveHomePrefs({...homePrefs(vp), taskListOpen: !!v}, vp);
function matchHomePreset(prefs, vp = homeViewportKind()) {
  const hit = HOME_PRESETS.find(p => sameHomePrefs(prefs, p.build(vp)));
  return hit ? hit.id : "";
}
const isDefaultHomePrefs = (prefs, vp = homeViewportKind()) => sameHomePrefs(prefs, defaultHomePrefs(vp));
// 关注置顶（星标，不区分桌面与手机端，按账号隔离；#790）
function normHomePins(raw) {
  const cleanArr = xs => [...new Set((Array.isArray(xs) ? xs : []).filter(x => typeof x === "string" && x))];
  return {v: HOME_PREFS_VER, projects: cleanArr(raw?.projects), hosts: cleanArr(raw?.hosts)};
}
const homePins = () => normHomePins(ST.get(homePinsKey(), null));
function saveHomePins(next) {
  const norm = normHomePins(next);
  if (!norm.projects.length && !norm.hosts.length) ST.del(homePinsKey());
  else ST.set(homePinsKey(), norm);
  return norm;
}
function toggleHomePin(kind, id) {
  if (!id || (kind !== "project" && kind !== "host")) return;
  const pins = homePins(), field = kind === "project" ? "projects" : "hosts";
  const cur = pins[field], i = cur.indexOf(id);
  const next = i >= 0 ? cur.filter(x => x !== id) : [...cur, id];
  saveHomePins({...pins, [field]: next});
  render("keep");
}
function sortPinnedFirst(list, pinnedIds, keyFn = x => x.id) {
  if (!pinnedIds?.length || list.length < 2) return list;
  const set = new Set(pinnedIds), hi = [], lo = [];
  for (const x of list) (set.has(keyFn(x)) ? hi : lo).push(x);
  return hi.length ? [...hi, ...lo] : list;
}
function pinBtn(kind, id, label, pinned) {
  const what = kind === "project" ? "项目" : "主机";
  const tipTxt = pinned ? `已置顶${what}（点击取消置顶）` : `置顶${what}到列表最前${kind === "host" ? "（手机端折叠时优先露出）" : ""}`;
  return `<button type="button" class="pin-btn${pinned ? " on" : ""}" data-hpin="${kind}" data-pin-id="${esc(id)}" aria-pressed="${pinned}" aria-label="${pinned ? "取消置顶" : "置顶"}${what} ${esc(label)}" ${tip(tipTxt)}>${icon(pinned ? "starf" : "star")}</button>`;
}
// 窄屏超 4 台主机时的优先级排序（#789、#790）：已置顶主机始终优先露出，其余按 掉线/失联 > 其他异常告警 > 快到期 > 在跑/等待 > 空闲，同级保留原顺序
function hostPriorityScore(h, now) {
  const st = hostState(h, now);
  if (!h.worker_up || h.worker_slow || h.error || h.status_error || st.code === "down") return 4;
  const rawAl = alertsOf(h);
  // 区分到期类告警（kind === "lease"）与其他异常告警，避免同时临期+异常的主机被降级到仅临期档
  if (forUser(rawAl.filter(a => a.kind !== "lease")).length > 0) return 3;
  const ex = expiryOf(h, now);
  if (leaseSoon(h.lease_end) || h.renew?.state === "ready" || ex?.soon || forUser(rawAl).length > 0) return 2;
  if (jobsOf(h).length > 0 || (h.status?.waiting || []).length > 0) return 1;
  return 0;
}
function pickMobileHosts(hosts, now, limit = HOME_MOBILE_HOST_LIMIT, pinnedSet = null) {
  const pinN = pinnedSet?.size ? hosts.filter(h => pinnedSet.has(h.id)).length : 0;
  const take = Math.max(limit, pinN);
  if (hosts.length <= take) return pinN ? sortPinnedFirst(hosts, [...pinnedSet]) : hosts;
  return hosts.map((h, i) => ({h, i, pin: pinnedSet?.has(h.id) ? 1 : 0, sc: hostPriorityScore(h, now)}))
    .sort((a, b) => b.pin - a.pin || b.sc - a.sc || a.i - b.i)
    .slice(0, take)
    .map(x => x.h);
}
// 总览默认高密度紧凑主机条（#789、#790、#833）：复用唯一 hostGpuBlock({compact:true}) 与 hostRowCommon/hostState/hostTags/diskLine/thrTag，统一 Grid 固定列槽对齐并精简冗余胶囊
function hostCompactRow(h, opts = {}) {
  const now = D.generated || Date.now() / 1000;
  const c = hostCaps(h), isEph = c.source === "ephemeral";
  const info = h.status?.info, gs = info?.gpus || [];
  const st = hostState(h, now);
  const tagOpts = {now, max: 1, compact: true};
  if (opts.inPoolGroup && (c.pool || h.pool_label)) tagOpts.exclude = ["tenancy"];
  const tagsHtml = hostTags(h, tagOpts);
  const {jobSum, metaTail, stNote, offInner} = hostRowCommon(h, now, st, isEph, "hrow-stnote");
  const gpuExtra = [];
  const gpuHtml = info
    ? hostGpuBlock(h, gs, {compact: true, isEph, extraOut: gpuExtra})
    : `<div class="hrow-gpu hrow-off-gpu"><span class="hrow-vram sm mut">—</span><span class="hrow-bar-col"></span><span class="hrow-util sm mut">—</span></div>`;
  const thrHtml = !isEph ? thrTag(h) : "";
  const ephDl = isEph ? diskLine(h, {shared: null, compact: true}) : null;
  const ephDiskHtml = ephDl ? `<span class="sm hrow-disk" ${tip(ephDl.tip)}>${ephDl.html}</span>` : "";
  const subParts = info ? [...gpuExtra, thrHtml, ephDiskHtml, stNote].filter(Boolean) : [offInner, stNote].filter(Boolean);
  const subHtml = `<div class="hrow-sub${info ? "" : " hrow-off-sub sm"}">${subParts.join("")}</div>`;
  const sel = opts.curDrw?.k === "host" && opts.curDrw.id === h.id ? " sel" : "";
  const offCls = !info || (!h.worker_up && !h.worker_slow) ? " off" : "";
  const clickTarget = DH.host(h.id);
  const pinHtml = opts.pinnable !== false ? pinBtn("host", h.id, h.label || h.id, !!opts.pinned) : "";
  return `<div class="hrow${offCls}${sel}${opts.pinned ? " pinned" : ""}" data-hid="${esc(h.id)}" data-mk="hr:${esc(h.id)}"><div class="hrow-main" tabindex="0" role="button" data-go="${esc(clickTarget)}" aria-label="${esc(h.label || h.id)} 的详情">`
    + `<div class="hrow-l">${pinHtml}<span class="cdot" style="background:${hostDot(h)}"></span><b class="hrow-name">${esc(h.label || h.id)}</b>${hostStateBadge(h, now)}${tagsHtml ? `<span class="hrow-tags">${tagsHtml}</span>` : ""}</div>`
    + gpuHtml
    + subHtml
    + `<div class="hrow-r">${jobSum}${metaTail ? `<span class="hc-lease nw">${metaTail}</span>` : ""}${icon("chevr")}</div>`
    + `</div></div>`;
}
// 共有算力池一行紧凑水位条（#789，并入总览「主机概况」，取代独立笨重 poolSummaryCard 大表）
function homePoolStrip() {
  const ps = D.pool?.pools || [];
  if (!ps.length) return "";
  const items = ps.map(p => {
    const q = p.queue || {}, gpus = p.gpus || 0, free = p.free_gpus || 0;
    const usedPct = gpus > 0 ? Math.max(0, Math.min(100, 100 * (gpus - free) / gpus)) : 0;
    const modeTag = p.exclusive
      ? `<span class="badge b-mute tag-sm" ${tip("独占模式：禁止向池内单台主机直投，请经算力池统一提交")}>独占</span>`
      : `<span class="badge b-ok tag-sm" ${tip("开放模式：既可经算力池提交也可直投单台")}>开放</span>`;
    const bar = gpus > 0 ? segBar([{w: usedPct, bg: usedPct >= 90 ? "var(--bad)" : "var(--accent)"}], {cls: "bar xs hp-bar"}) : "";
    const tipTxt = `${p.label}（${p.host_id}）：在线 ${p.online}/${p.total} 台，空闲 ${free}/${gpus} 张 GPU，运行 ${p.running} / 排队 ${p.queued}，共享清单 ${q.lists || 0} 条，积压 ${q.backlog || 0} 行`;
    return `<a class="hp-item" href="#/pool" ${tip(tipTxt)}><b>${esc(p.label)}</b>${modeTag}<span class="num">空 <b>${free}</b>/${gpus} 卡</span>${bar}<span class="sm mut nw">在线 ${p.online}/${p.total} · ${q.backlog ? `积压 <b>${q.backlog}</b> 行` : "无积压"}</span></a>`;
  }).join("");
  return `<div class="hpool-strip"><span class="hp-lbl sm mut nw">算力池${helpTip("pool_mode")}</span><div class="hp-items">${items}</div><a class="sm nw hp-more" href="#/pool">算力池详情 →</a></div>`;
}
// 总览前置「项目与调度」融合卡（#789）：合并原总览 schedCard(true) 与底部项目表，单人单项目且默认权重时自动收起份额对比条
function projectsSchedCard() {
  const now = D.generated;
  const newProjBtn = canNewProject() ? `<button type="button" class="btn mini-btn" data-drw="#/project/new">+ 新项目</button>` : "";
  const S = D.sched, schedById = new Map((S?.projects || []).map(x => [x.id, x]));
  const matchedSched = D.projects.map(p => schedById.get(p.id)).filter(Boolean);
  const hasSched = matchedSched.length > 0;
  const hid = (S?.projects?.length || 0) > matchedSched.length;
  const meta = hasSched ? schedRuleMeta(matchedSched, {hid}) : null;
  // 单遍统计每个项目在各主机上的在跑、等待与推演最晚结束，避免 O(P×H×J) 重复遍历
  const runBy = new Map(), waitBy = new Map(), endBy = new Map(), prepSet = new Set();
  for (const h of D.hosts) {
    for (const j of jobsOf(h)) if (!isOtherJob(j) && j.project) runBy.set(j.project, (runBy.get(j.project) || 0) + 1);
    for (const w of h.status?.waiting || []) if (w.name && !isOtherJob(w) && w.project) waitBy.set(w.project, (waitBy.get(w.project) || 0) + 1);
    for (const l of planLanes(h)) {
      if (!l.project) continue;
      if (l.prep) prepSet.add(l.project);
      const t1 = laneEnd(l);
      if (t1 > (endBy.get(l.project) || 0)) endBy.set(l.project, t1);
    }
  }
  const showShare = sp => hasMultiProjShare(sp);
  const pins = homePins(), pinnedProjSet = new Set(pins.projects);
  const orderedProjects = sortPinnedFirst(D.projects, pins.projects);
  const rowsHtml = !orderedProjects.length
    ? `<div class="empty">看板服务里没有项目。</div>`
    : `<div class="prows">` + orderedProjects.map(p => {
      const sp = schedById.get(p.id) || null, pinned = pinnedProjSet.has(p.id);
      const runN = runBy.get(p.id) || 0, waitN = waitBy.get(p.id) || 0;
      const endTs = endBy.get(p.id) || 0, prep = prepSet.has(p.id);
      const mk = (p.markers || []).filter(x => x.ts > now).sort((a, b) => a.ts - b.ts)[0];
      const href = `#/p/${encodeURIComponent(p.id)}`;
      const badges = [
        p.alerts ? `<span class="badge b-bad">${p.alerts} 条告警</span>` : "",
        sp?.focus ? `<span class="badge b-ok" ${tip(flagTip("focus", sp))}>优先${sp.focus.hosts ? "（部分主机）" : ""}</span>` : "",
        sp?.paused ? `<span class="badge b-mute" ${tip(flagTip("paused", sp))}>暂停中${sp.paused.hosts ? "（部分主机）" : ""}</span>` : "",
      ].filter(Boolean).join("");
      const actHtml = p.no_work_since ? noWorkBadge(p.no_work_since)
        : (runN || waitN)
        ? `<span class="prow-act num">${runN ? `<b class="hc-run">${runN} 跑</b>` : ""}${runN && waitN ? `<span class="mut"> · </span>` : ""}${waitN ? `<span class="hc-wait">${waitN} 等</span>` : ""}</span>`
        : sp && (sp.cards || sp.queued || sp.waiting)
        ? `<span class="prow-act sm mut">${[sp.cards ? `占 ${wtxt(sp.cards)} 卡` : "", sp.queued ? `排队 ${sp.queued}` : "", sp.waiting ? `${sp.waiting} 等` : ""].filter(Boolean).join(" · ")}</span>`
        : `<span class="prow-act sm mut">空闲</span>`;
      const etaTip = p.generated ? tip(`项目快照更新于 ${ts(p.generated)}`) : "";
      const etaHtml = p.no_work_since ? ""
        : prep ? `<span class="prow-eta sm mut" ${etaTip}>${PREP_END}</span>`
        : endTs ? `<span class="prow-eta sm num" ${etaTip}>预计 ${ts(endTs)}</span>`
        : `<span class="prow-eta sm mut" ${etaTip}>—</span>`;
      const mkHtml = mk
        ? `<span class="prow-mk sm" ${tip(`下一个里程碑：${mk.label} ${ts(mk.ts)}`)}>${esc(mk.label)} ${tsMD(mk.ts)} <span class="mut">（${dur(mk.ts - now)}后）</span></span>` : "";
      const wtHtml = sp?.wait_avg != null
        ? `<span class="prow-wt sm mut nw" ${sp.wait_n ? tip(`近 1 天开始的 ${sp.wait_n} 个任务，从排到队首（单元：申请）到放行平均等的时间`) : ""}>平均等 ${dur(sp.wait_avg * 60)}</span>` : "";
      const needShare = showShare(sp);
      const ctlHtml = sp ? `<div class="prow-ctl">${schedW(sp)}${canWrite(p.id) ? schedBtns(sp) : ""}</div>` : "";
      const shareHtml = needShare ? `<div class="prow-share"><span class="sm mut nw" ${tip("本人名下多项目间的全量用量占比与应得比例（跨人份额见上方「我的竞争期份额」）")}>名下份额</span>${shareBar(sp)}</div>` : "";
      return `<div class="prow${pinned ? " pinned" : ""}" data-pid="${esc(p.id)}" data-mk="p:${esc(p.id)}" data-go="${esc(href)}" tabindex="0">`
        + `<div class="prow-main"><div class="prow-hd">${pinBtn("project", p.id, p.title || p.id, pinned)}<span class="dot" style="background:${color(p.id)}"></span><a class="prow-title" href="${esc(href)}">${esc(p.title || p.id)}</a>${badges}</div>`
        + `<div class="prow-meta">${actHtml}${etaHtml}${mkHtml}${wtHtml}</div></div>`
        + (ctlHtml ? `<div class="prow-side">${ctlHtml}</div>` : "")
        + shareHtml
        + `</div>`;
    }).join("") + `</div>`;
  const hdSub = hasSched
    ? `<span class="sm mut prow-rule">${meta.rule} <span class="ii" ${tip(meta.how)}>ⓘ</span>${hid ? ` <a href="#/pool">全部项目 →</a>` : ""}</span>`
    : hid ? `<span class="sm mut"><a href="#/pool">全部项目调度 →</a></span>` : "";
  const myCompHtml = hasSched ? myPersonShareStrip(matchedSched) : "";
  return `<div class="card"><div class="chd wrap"><b>${hasSched ? "项目与调度" : "项目"}</b>${hasSched ? helpTip("sched") : ""}${hdSub}<span class="sp"></span>${newProjBtn}</div>`
    + (SMSG ? `<div class="rn-state" style="margin-bottom:6px">${esc(SMSG)}</div>` : "")
    + myCompHtml
    + rowsHtml + `</div>`;
}
// 总览「主机概况（含算力池摘要）」卡（#789）：默认紧凑条，支持一键切换紧凑/卡片，窄屏超 4 台优先露异常/快到期/在跑
function homeHostsCard(opts = {}) {
  const now = D.generated || Date.now() / 1000;
  const selfView = LIVE && ME && !ME.admin, fleetN = (D.fleet?.servers || []).length;
  const myPoolList = D.pool?.pools || [], inAnyPool = !!(ME?.pools?.length || myPoolList.length);
  const poolActiveN = myPoolList.reduce((a, p) => a + (p.total ?? p.hosts?.length ?? 0), 0);
  const poolAllReturned = inAnyPool && myPoolList.length > 0 && poolActiveN === 0;
  const addExtBtn = LIVE && ME && (ME.admin ? canOps() : ME.write) ? `<button type="button" class="btn mini-btn" data-drw="#/ext/new">接入主机</button>` : "";
  const endedEphs = D.ephemeral_ended || [], rawHosts = D.hosts || [];
  const pins = homePins(), pinnedHostSet = new Set(pins.hosts);
  const mainHosts = sortPinnedFirst(rawHosts, pins.hosts);
  const upN = mainHosts.filter(h => h.worker_up).length;
  const mode = opts.hostMode === "card" || opts.hostMode === "compact" ? opts.hostMode : homeHostMode();
  const sharedDk = mode === "card" ? sharedParts() : null;
  const curDrw = route().drw;
  const narrow = isNarrowView();
  const renderList = (hs, {inPoolGroup = false} = {}) => mode === "card"
    ? `<div class="hwall">${hs.map(h => hostCard(h, {mode: "wall", where: "home", shared: sharedDk, curDrw, pinnable: true, pinned: pinnedHostSet.has(h.id)})).join("")}</div>`
    : `<div class="hrows">${hs.map(h => hostCompactRow(h, {curDrw, pinnable: true, pinned: pinnedHostSet.has(h.id), inPoolGroup})).join("")}</div>`;
  let bodyHtml = "";
  if (mainHosts.length) {
    const pinnedInMain = mainHosts.filter(h => pinnedHostSet.has(h.id)).length;
    const mobileTake = Math.max(HOME_MOBILE_HOST_LIMIT, pinnedInMain);
    if (narrow && mainHosts.length > mobileTake && !HOME_HOSTS_ALL) {
      const picked = pickMobileHosts(mainHosts, now, HOME_MOBILE_HOST_LIMIT, pinnedHostSet);
      const rest = mainHosts.length - picked.length;
      bodyHtml = renderList(picked)
        + (rest > 0 ? `<div class="hmore-bar"><button type="button" class="lnk sm" data-hact="hosts-more" aria-expanded="false">展开其余 ${rest} 台主机 ▾</button><span class="sm mut">·</span><a class="sm" href="#/hosts">全部主机 →</a></div>` : "");
    } else {
      const hGroups = groupHostsByPool(mainHosts), hasPoolGrp = hGroups.some(g => g.pool), tblFold = ST.get("tblPoolFold", {});
      bodyHtml = !hasPoolGrp
        ? renderList(mainHosts)
        : hGroups.map(pg => {
          const fk = pg.pool ? pg.id : "__other__", folded = !!tblFold[fk];
          const up = pg.hosts.filter(h => h.worker_up).length;
          const gpus = pg.hosts.reduce((a, h) => a + (h.status?.info?.gpus?.length || 0), 0);
          const runs = pg.hosts.reduce((a, h) => a + jobsOf(h).length, 0);
          return `<div class="hpool" data-mk="hp:${esc(fk)}"><div class="hpool-gh${folded ? " fold" : ""}" data-pfold="tbl:${esc(fk)}" role="button" tabindex="0" aria-expanded="${!folded}">`
            + `<span class="pgh-in">${icon("chev")}<b>${esc(pg.label)}</b>`
            + `<span class="sm mut">在线 ${up}/${pg.hosts.length} 台 · ${gpus} 卡${runs ? ` · 运行 ${runs}` : ""}</span>`
            + `${folded ? `<span class="sm mut">（已折叠）</span>` : ""}</span></div>`
            + (folded ? "" : renderList(pg.hosts, {inPoolGroup: !!pg.pool})) + `</div>`;
        }).join("");
      if (narrow && mainHosts.length > mobileTake) {
        bodyHtml += `<div class="hmore-bar"><button type="button" class="lnk sm" data-hact="hosts-more" aria-expanded="true">收起为精简 ${mobileTake} 台 ▴</button><span class="sm mut">·</span><a class="sm" href="#/hosts">全部主机 →</a></div>`;
      }
    }
  } else {
    bodyHtml = `<div class="empty">${endedEphs.length
      ? "当前没有在线主机（下方是刚结束的临时实例记录）。"
      : selfView
      ? (() => {
        if (poolAllReturned) return `所属算力池当前暂无在用主机（可在<a href="#/pool">算力池</a>查看状态）${ME.write ? `，或 <button type="button" class="btn mini-btn" data-drw="#/ext/new">接入主机</button>` : ""}。`;
        const ls = [fleetN ? `<a href="#/hosts/scm">前往平台服务器</a>接入名下组员机` : "", ME.write ? `<button type="button" class="btn mini-btn" data-drw="#/ext/new">接入主机</button>` : ""].filter(Boolean);
        return `当前没有可用主机${ls.length ? "：" + ls.join("，或 ") : "。"}`;
      })()
      : "主机清单里没有在用的主机。"}</div>`;
  }
  const ephEndOpen = endedEphs.some(ephEndedLost) || !!(ST.get("cardOpen", {}).ephEnd || (POP?.k === "eph-clean" && String(POP?.id || "").endsWith(":home")));
  const endedFold = endedEphs.length ? `<div style="border-top:1px solid var(--line);padding:8px 14px"><details class="dfold" data-fold="ephEnd"${ephEndOpen ? " open" : ""}>
    <summary class="row wrap" style="gap:8px;align-items:center"><span class="sm mut">刚结束的临时实例（${endedEphs.length} 个）</span><span class="sm mut">关掉的开不回来，不算主机</span></summary>
    <div style="margin-top:8px">${ephEndedSec(endedEphs, "home", false)}</div></details></div>` : "";
  const modeSeg = mainHosts.length
    ? `<div class="seg home-hseg" role="group" aria-label="主机展示密度"><button type="button" data-hact="host-mode" data-v="compact" class="${mode === "compact" ? "on" : ""}" aria-pressed="${mode === "compact"}">紧凑</button><button type="button" data-hact="host-mode" data-v="card" class="${mode === "card" ? "on" : ""}" aria-pressed="${mode === "card"}">卡片</button></div>` : "";
  const sumTxt = mainHosts.length ? `<span class="sm mut nw">在线 ${upN}/${mainHosts.length} 台</span>` : "";
  return `<div class="card"><div class="chd wrap"><b>主机概况</b>${helpTip("home_hosts")}${sumTxt}<span class="sp"></span>${modeSeg}<a class="sm nw" href="#/hosts">全部主机 →</a>${addExtBtn}</div>`
    + homePoolStrip() + bodyHtml + endedFold + `</div>`;
}
// 个人 Colab 紧凑摘要条（沉底至低频区，无 D.my_colab 时不渲染）
function homeColabCard() {
  const mc = D.my_colab;
  if (!mc) return "";
  const now = D.generated, items = colabStatItems(mc, now);
  if (!items.length) {
    const liveColabs = (D.hosts || []).filter(h => isEphemeralHost(h) && h.worker_up).length;
    if (liveColabs) items.push(`在线 <b>${liveColabs}</b> 台`);
    items.push('<span class="mut">运行 <code>labmon colab sync</code> 同步余额</span>');
  }
  return `<div class="card colab-bar"><div class="colab-hd"><span class="colab-title" ${tip("仅本人可见的个人 Colab 额度摘要，点右侧「管理」可直接打开抽屉改到期日、管理实例或查看近期用量")}>${icon("cloud")}<b>我的 Colab</b></span><button type="button" class="btn mini-btn colab-act" data-drw="${DH.colab()}">管理</button></div><div class="colab-stats">${items.map(x => `<span class="colab-stat">${x}</span>`).join("")}</div></div>`;
}
// 首页是否需要展示普通用户「开始使用」4 步进度清单（唯一判定：home() 与 poll 定时刷新 /api/me 共用，#825）
function homeOnboardState() {
  const myPoolList = D.pool?.pools || [];
  const inAnyPool = !!(ME?.pools?.length || myPoolList.length);
  const poolActiveN = myPoolList.reduce((a, p) => a + (p.total ?? p.hosts?.length ?? 0), 0);
  const poolAllReturned = inAnyPool && myPoolList.length > 0 && poolActiveN === 0;
  const noHost = !myHosts().length && !hasPoolCompute();      // 确实没有可用主机且不在任何有主机的共有池才提（#15、#212、#224）
  const show = !!(LIVE && ME && !ME.admin && (!D.projects.length || noHost || (!myHosts().length && poolAllReturned)));
  return {show, noHost, poolAllReturned};
}
const showHomeOnboard = () => homeOnboardState().show;
// 首页新用户实时 4 步上手进度清单（#825）：复用 /api/me（ME）与当前快照（D），不加额外后端请求
function homeOnboardCard({noHost, poolAllReturned, fleetN, optOutN}) {
  const M = (typeof ACC !== "undefined" && ACC.me) || ME;
  const urls = guideBoardUrls(null, {me: M});
  const prefSsh = mySshHosts(M).preferred;
  const setupPrompt = aiOnboardPrompt(urls.primary, M?.entry, {hasCa: urls.hasCa, lanUrl: urls.lanUrl, publicUrl: urls.pubUrl, sshHost: prefSsh});
  const projPrompt = aiOnboardPrompt(urls.primary, M?.entry, {kind: "project", hasCa: urls.hasCa, lanUrl: urls.lanUrl, publicUrl: urls.pubUrl});
  const step1Ok = !noHost && !(!myHosts().length && poolAllReturned);
  const tokN = Array.isArray(M?.tokens) ? M.tokens.length : 0;
  const step2Ok = tokN > 0;
  const pushCfg = M?.push || {};
  const step3Ok = !!pushCfg.set;
  const projN = Math.max((D.projects || []).length, (M?.own || []).length);
  const step4Ok = projN > 0;
  const doneN = [step1Ok, step2Ok, step3Ok, step4Ok].filter(Boolean).length;

  // 步骤 1：算力已分配（含已分共有池与目录围栏摘要）
  const poolInfos = Array.isArray(M?.pool_info) && M.pool_info.length
    ? M.pool_info
    : (D.pool?.pools || []).map(p => ({host_id: p.host_id || (p.id === "pool" ? "pool" : `pool:${p.id}`), label: p.label || p.id, user_root: null}));
  let s1Desc = "";
  let s1Acts = "";
  if (step1Ok) {
    const bits = [];
    const mh = myHosts();
    if (mh.length) bits.push(`可用主机 ${mh.length} 台`);
    if (poolInfos.length) {
      bits.push("已分配共有池：" + poolInfos.map(p => {
        const nm = p.label && p.label !== p.host_id ? `${esc(p.label)}（<code>${esc(p.host_id)}</code>）` : `<code>${esc(p.host_id)}</code>`;
        return p.user_root ? `${nm}，目录围栏 <code>${esc(p.user_root)}</code>` : nm;
      }).join("；"));
    }
    s1Desc = bits.join(" · ") || "已分配可用算力。";
    s1Acts = `<a class="btn mini-btn" href="#/hosts">查看算力</a>`;
  } else {
    s1Desc = !myHosts().length && poolAllReturned
      ? `你所属的共有算力池当前暂无在用主机（池内主机均已归还或暂未上线）：可在<a href="#/pool">算力池</a>查看状态，或联系管理员补充池内主机。`
      : optOutN
      ? `你名下有 ${optOutN} 台服务器当前处于仅监控状态：可在<a href="#/hosts/scm">平台服务器</a>一键重新接入本人调度，也可请管理员分配其他主机或加入共有算力池。`
      : fleetN
      ? `你名下有 ${fleetN} 台组内服务器（当前暂未接入调度，可在<a href="#/hosts/scm">平台服务器</a>查看）：开机并空闲后会自动接入本人调度，也可请管理员分配主机或加入共有算力池。`
      : `你的账号还没有能用的主机：请管理员${esc(ONBOARD.hosts)}。`;
    s1Acts = [
      poolAllReturned ? `<a class="btn mini-btn" href="#/pool">查看算力池</a>` : "",
      fleetN ? `<a class="btn mini-btn" href="#/hosts/scm">前往平台服务器</a>` : "",
      M?.write ? `<button type="button" class="btn mini-btn" data-drw="#/ext/new">接入主机</button>` : "",
    ].filter(Boolean).join(" ");
  }

  // 步骤 2：命令行已登录
  const s2Desc = step2Ok
    ? `已有 ${tokN} 个有效命令行令牌，可在终端直接运行 <code>labmon</code> 命令。`
    : `在「我的 → 账号与安装」复制给 AI 的上手指令（或手动安装），并在终端运行 <code>labmon login</code> 完成登录。`;
  const s2Acts = step2Ok
    ? `<a class="btn mini-btn" href="#/me/security">查看令牌</a>`
    : `<button type="button" class="btn pri mini-btn" data-copy="${esc(setupPrompt)}">复制给 AI 开始上手</button><a class="btn mini-btn" href="#/me">不用 AI，手动安装</a>`;

  // 步骤 3：手机推送已配置
  const sessOff = step3Ok && sessModeOf(pushCfg) === "off";
  const s3Desc = step3Ok
    ? (sessOff
      ? `已配通（${esc(pushCfg.target || "推送通道")}）；下方「实验会话主动推送」仍为关闭，建议顺手开启以便接收 AI 阻塞提醒。`
      : `已配通（${esc(pushCfg.target || "推送通道")}），实验异常与阻塞会及时推送到手机。`)
    : `可选推荐：配置 Bark（iOS）或 ntfy（安卓 / 多端），实验出错或需你确认时第一时间提醒。`;
  const s3Acts = `<a class="btn ${sessOff ? "pri " : ""}mini-btn" href="#/me/push">设置手机推送</a>`;

  // 步骤 4：首个项目已登记
  const s4Desc = step4Ok
    ? `已登记 ${projN} 个项目。`
    : prefSsh
    ? `复制给 AI 的上手指令，按 skill 初始化目录、登记 <code>monitor.toml</code> 并跑通第一条实验（AI 会顺带用管理员私下发来的固定私钥帮你配好本机 SSH）。`
    : `复制给 AI 的上手指令，按 skill 初始化目录、登记 <code>monitor.toml</code> 并跑通第一条实验。`;
  const s4Acts = step4Ok
    ? `<a class="btn mini-btn" href="#/p/${encodeURIComponent((D.projects[0]?.id || M?.own?.[0] || ""))}">打开项目</a>`
    : `<button type="button" class="btn ${step2Ok ? "pri " : ""}mini-btn" data-copy="${esc(step2Ok ? projPrompt : setupPrompt)}">复制给 AI 开始上手</button>${step2Ok ? `<a class="btn mini-btn" href="#/me">不用 AI，手动安装</a>` : ""}`;

  const steps = [
    {n: 1, ok: step1Ok, title: "算力已分配", desc: s1Desc, acts: s1Acts},
    {n: 2, ok: step2Ok, title: "命令行已登录", desc: s2Desc, acts: s2Acts},
    {n: 3, ok: step3Ok, title: "手机推送已配置", desc: s3Desc, acts: s3Acts},
    {n: 4, ok: step4Ok, title: "首个项目已登记", desc: s4Desc, acts: s4Acts},
  ];
  const rowsHtml = steps.map(s => `<div class="ob-step${s.ok ? " done" : ""}">
    <span class="ob-mark" aria-hidden="true">${s.ok ? "✓" : s.n}</span>
    <div class="ob-body">
      <div class="ob-title"><b>${esc(s.title)}</b><span class="badge ${s.ok ? "b-ok" : "b-mute"}">${s.ok ? "已完成" : "待完成"}</span></div>
      <div class="ob-desc sm">${s.desc}</div>
    </div>
    ${s.acts ? `<div class="ob-acts row wrap">${s.acts}</div>` : ""}
  </div>`).join("");
  return dSec("开始使用", `<div class="ob-list">${rowsHtml}</div><p class="sm mut ob-never">${esc(ONBOARD.never)}</p>`,
    `<span class="badge ${doneN === 4 ? "b-ok" : "b-mute"}">进度 ${doneN} / 4</span>`);
}
function home(opts = {}) {
  const {show: showOb, noHost, poolAllReturned} = homeOnboardState();
  const fleetSrvs = D.fleet?.servers || [], fleetN = fleetSrvs.length;
  const optOutN = fleetSrvs.filter(s => s.manage?.opt_out).length;
  const intro = showOb ? homeOnboardCard({noHost, poolAllReturned, fleetN, optOutN}) : "";
  if (intro && !D.hosts.length && !D.projects.length && !(D.pool?.pools?.length)) return intro;
  const al = allAlerts(), fal = fleetAlerts(false, false), dal = diskNotifyAlerts(), pal = projAlerts(), hs = D.hosts.filter(h => h.status?.info);
  const poolErr = D.pool?.error || "";
  const jobs = D.hosts.flatMap(h => jobsOf(h).map(j => ({...j, h})));
  const waitMeta = homeWaitingData(D.hosts);
  const allw = waitMeta.items;
  const waits = allw.filter(isWaitTask), blocked = allw.filter(isBlockedQueue);
  const waitTotal = waitMeta.waitTotal;
  const gu = hs.flatMap(h => (h.status.info.gpus || []).map(g => ({...g, h}))), gUsed = gu.reduce((a, g) => a + g.used, 0), gTot = gu.reduce((a, g) => a + g.total, 0);
  const U = utilText(utilAvg(gu.map(g => gpuBusy(g.h, g.i)), gu.map(g => g.util))), now = D.generated;
  const lease = D.hosts.filter(h => h.lease_end).sort((a, b) => a.lease_end - b.lease_end)[0];
  // 全部跑完：worker 推演里最晚的结束（与任务卡标题、项目表同一来源）
  const fin = D.hosts.flatMap(h => planLanes(h).map(l => ({p: l.project, t1: laneEnd(l)}))).sort((a, b) => b.t1 - a.t1)[0];
  const prepAll = D.hosts.some(h => planPrep(h));
  const last = !prepAll && fin && fin.t1 > now ? fin : null;
  const mk = D.projects.flatMap(p => (p.markers || []).map(m => ({...m, p}))).filter(m => m.ts > now).sort((a, b) => a.ts - b.ts)[0];   // 几个项目时写明是谁的
  const na = al.length + fal.length + dal.length + pal.length + (poolErr ? 1 : 0);
  const selfView = LIVE && ME && !ME.admin, fLbl = selfView ? "我的服务器" : "平台服务器", fHref = "#/hosts/scm";
  const hasLease = !!lease;
  const prefs = homePrefs();
  const effHostMode = opts.hostMode === "card" || opts.hostMode === "compact" ? opts.hostMode : prefs.hostMode;
  const effTlOpen = opts.tlOpen != null ? !!opts.tlOpen : prefs.tlOpen;
  const effTaskListOpen = opts.taskListOpen != null ? !!opts.taskListOpen : prefs.taskListOpen;
  const srcOrder = Array.isArray(opts.order) && opts.order.length ? opts.order : prefs.order;
  const order = [...new Set([...srcOrder.filter(id => HOME_MOD_IDS.includes(id)), ...HOME_MOD_IDS])];
  const hidden = new Set(Array.isArray(opts.hidden) ? opts.hidden.filter(id => HOME_MOD_IDS.includes(id)) : prefs.hidden);
  const tasksOff = hidden.has("tasks") || (!effTlOpen && !effTaskListOpen);
  const kpiHtml = `<div class="kpis ${hasLease ? "k5" : "k4"}">
    <div class="kpi kpi-go" tabindex="0" role="button" data-hjump="hmod-tasks" ${tip(tasksOff ? "点击显示并定位到任务列表" : effTaskListOpen ? "点击定位到任务列表" : "点击定位到任务时间线")}><div class="k">运行 / 等待</div><div class="v">${jobs.length}<small> / ${waitTotal} 个任务</small></div><div class="s">${[esc([...new Set(jobs.map(j => isOtherJob(j) ? "他人占用" : j.project))].join("、")), waitMeta.omitted ? `明细仅显示前 ${waits.length} 条` : "", waits.filter(w => w.excl).length ? waits.filter(w => w.excl).length + " 个独占在等" : "", blocked.length ? blocked.length + " 条队列受阻" : ""].filter(Boolean).join("，") || "—"}</div></div>
    <div class="kpi kpi-go" tabindex="0" role="button" data-go="#/hosts" ${tip("点击查看全部主机与每卡显存")}><div class="k">显存</div><div class="v">${pct(gUsed, gTot) ?? "—"}<small>%</small></div><div class="s">${mb2g(gUsed)} / ${mb2g(gTot)} GiB，${gu.length} 张卡${U.v != null ? `，<span ${tip(U.tip)}>${U.span}利用率 ${U.big}</span>` : ""}</div></div>
    ${hasLease ? `<div class="kpi kpi-go" tabindex="0" role="button" data-drw="${esc(DH.host(lease.id))}" ${tip(`点击打开 ${lease.label || lease.id} 详情抽屉`)}><div class="k">最早到期的租期</div><div class="v">${leaseHtml(lease.lease_end)}</div><div class="s">${esc(hostShort(lease))} · ${ts(lease.lease_end)} 到期</div></div>` : ""}
    <div class="kpi kpi-go" tabindex="0" role="button" data-hjump="hmod-projects" ${tip(hidden.has("projects") ? "点击显示并定位到项目与调度" : "点击定位到项目与调度")}><div class="k">预计全部跑完</div><div class="v" style="font-size:19px">${last ? ts(last.t1) : "—"}</div><div class="s" ${mk ? tip(`下一个里程碑：${projName(mk.p.id, {plain: true})}${mk.label} ${ts(mk.ts)}`) : ""}>${last ? `${projName(last.p)}剩 ${dur(last.t1 - now)}` : prepAll ? PREP_END : "没有排队的任务"}${mk ? `，离 ${mk.p.id === last?.p ? "" : projName(mk.p.id)}${esc(mk.label)} ${dur(mk.ts - now)}` : ""}</div></div>
    <div class="kpi kpi-go" tabindex="0" role="button" ${na ? 'data-hjump="home-alerts"' : 'data-go="#/hosts"'} ${tip(na ? "点击定位到告警详情" : "点击查看全部主机状态")}><div class="k">告警</div><div class="v" style="color:${na ? "var(--bad)" : "var(--ok)"}">${na}<small> 条</small></div><div class="s">${na ? (fal.length || dal.length || pal.length || poolErr ? "含" + [fal.length ? `${fLbl} ${fal.length} 条` : "", dal.length ? `共享盘 ${dal.length} 条` : "", pal.length ? `项目 ${pal.length} 条` : "", poolErr ? "算力池配置错误" : ""].filter(Boolean).join("、") + "，" : "") + "见下方" : `${D.hosts.filter(h => h.worker_up).length} / ${D.hosts.length} 台 worker 在跑`}</div></div></div>`;
  let alertsHtml = "";
  if (na) {
    const items = [
      ...(poolErr ? [`⚠ 共有算力池配置错误：${esc(poolErr)}`] : []),
      ...al.map(a => `⚠ ${esc(a)}`),
      ...fal.map(a => `⚠ <a href="${fHref}">${fLbl}</a>：${esc(a)}`),
      ...dal.map(a => `⚠ <a href="#/disk">共享盘</a>：${esc(a)}`),
      ...pal.map(({ps, m}) => `⚠ ${ps.map(p => `<a href="#/p/${encodeURIComponent(p.id)}">${esc(p.title || p.id)}</a>`).join("、")}：${esc(m)}`),
    ];
    const rows = items.map((html, i) => `<div class="al-it${i >= 5 ? " al-more" : i >= 3 ? " al-dsk" : ""}">${html}</div>`).join("");
    let toggle = "";
    if (items.length > 3) {
      const mobOnly = items.length <= 5 ? " mob-only" : "";
      const lbl = AL_EXP ? "收起告警 ▴"
        : items.length > 5 ? `<span class="dsk">展开其余 ${items.length - 5} 条告警 ▾</span><span class="mob">展开其余 ${items.length - 3} 条告警 ▾</span>`
        : `展开其余 ${items.length - 3} 条告警 ▾`;
      toggle = `<div class="al-tgl${mobOnly}"><button class="lnk sm" type="button" data-alexp aria-expanded="${AL_EXP}">${lbl}</button></div>`;
    }
    alertsHtml = `<div class="alerts${AL_EXP ? " al-open" : ""}" id="home-alerts">${rows}${toggle}</div>`;
  }
  const renderRec = () => {
    const d = [...D.hosts.flatMap(h => (h.done || []).map(r => ({...r, h}))),      // 刚结束临时实例上跑完的也算，主机列写规格（#677）
      ...(D.ephemeral_ended || []).flatMap(e => (e.done || []).map(r => ({...r, h: e, hostText: `${ephemeralSpec(e)}（已关闭）`})))]
      .sort((a, b) => b.t1 - a.t1).slice(0, 10);
    const ovr = D.hosts.flatMap(h => (h.status?.overrides || []).map(o => ({...o, h})))       // 项目级的（global）每台都有一份，只列一次
      .filter((o, i, a) => !o.global || a.findIndex(x => x.global && x.kind === o.kind && x.target === o.target) === i);
    return recCard("home", [
      {id: "done", name: "最近跑完", note: d.length ? `${ts(d[0].t1)} ${esc(d[0].name || "")}` : "无", body: () => doneTable(d, true)},
      {id: "events", name: "事件", note: recNote({}, 20), body: () => recSlice({}, 20)},
      {id: "ovr", name: "临时指令", note: ovr.length ? `${ovr.length} 条` : "无", body: () => ovrTable(ovr, true)}]);
  };
  const renderMod = {
    kpi: () => kpiHtml,
    projects: () => projectsSchedCard(),
    tasks: () => tasksCard(D.hosts, jobs, allw, true, {tlOpen: effTlOpen, taskListOpen: effTaskListOpen, waitMeta}),
    hosts: () => homeHostsCard({hostMode: effHostMode}),
    colab: () => homeColabCard(),
    svc: () => svcCard(),
    rec: () => renderRec(),
  };
  const activeOrder = order.filter(id => !hidden.has(id));
  const svcAlertHtml = hidden.has("svc") ? svcHiddenAlertBar() : "";
  const safetyHtml = alertsHtml + svcAlertHtml;
  const alertsAfterKpi = activeOrder[0] === "kpi";
  let s = intro + (safetyHtml && !alertsAfterKpi ? safetyHtml : "");
  let shownMods = 0;
  for (const id of activeOrder) {
    const body = renderMod[id]();
    if (!body) continue;
    shownMods++;
    s += `<section class="home-mod" id="hmod-${id}" data-hmod="${id}">${body}</section>`;
    if (id === "kpi" && safetyHtml && alertsAfterKpi) s += safetyHtml;
  }
  if (!shownMods) {
    s += `<div class="card home-all-hidden"><div class="empty">当前端已隐藏全部总览模块。<div class="row wrap" style="justify-content:center;gap:8px;margin-top:8px"><button type="button" class="btn pri mini-btn" data-drw="${esc(DH.homeCustom())}">自定义总览</button><button type="button" class="btn mini-btn" data-hact="reset-prefs">恢复本端默认</button></div></div></div>`;
  }
  return s;
}

// 看板服务异常提醒唯一判定（#790）：svcCard 与 svc 被隐藏时自动露出的提醒条共用同一口径
function svcAlertState(V = D.hostcheck, now = D.generated) {
  if (!V || !V.t) return null;
  const warns = Object.values(V.warn || {}).filter(Boolean);
  const errs = Object.entries(V.err || {}).map(([k, e]) => ({k, e, msg: `读不了${k === "win" ? " Windows" : " WSL"}：${e}`}));
  const old = !!(V.tick && now - V.t > 5 * V.tick);
  const inMaint = !!(V.maint && V.maint > now);
  return {warns, errs, old, inMaint, hasAlert: warns.length > 0 || errs.length > 0 || old};
}
function svcHiddenAlertBar() {
  const V = D.hostcheck, st = svcAlertState(V, D.generated);
  if (!st || !st.hasAlert) return "";
  const parts = [
    ...st.warns.map(m => esc(m)),
    ...st.errs.map(x => esc(x.msg)),
    ...(st.old ? [`体检停在 ${tsNear(V.t)}`] : []),
  ];
  return `<div class="alerts svc-hidden-bar" id="home-svc-alert" role="alert"><div class="al-it svc-hb-row"><span class="svc-hb-msg">⚠ <b>看板服务提醒</b>：${parts.join("；")}</span><button type="button" class="btn mini-btn" data-hact="svc-show">显示看板服务</button></div></div>`;
}
// 总览页轻量自定义抽屉（#/home/custom，#790）：3 档场景预设、2 个展示密度开关、7 个标准模块显隐与 sortBind 拖拽/上下按钮调序、关注置顶管理与恢复本端默认
function homeCustomDrawer() {
  const vp = homeViewportKind(), vpLabel = vp === "m" ? "手机端（≤860px）" : "桌面端（>860px）";
  const prefs = homePrefs(vp), hid = new Set(prefs.hidden);
  const curPreset = matchHomePreset(prefs, vp), isDef = isDefaultHomePrefs(prefs, vp);
  const pins = homePins();
  const presetsHtml = `<div class="hcust-presets" role="group" aria-label="场景预设">${HOME_PRESETS.map(p => {
    const on = curPreset === p.id;
    return `<button type="button" class="hcust-pre${on ? " on" : ""}" data-hcm="preset" data-id="${p.id}" aria-pressed="${on}"><b>${esc(p.name)}</b><span class="sm mut">${esc(p.desc)}</span></button>`;
  }).join("")}</div>`;
  const densityHtml = `<div class="hcust-dens">`
    + `<div class="hcust-drow"><div class="hcust-dl"><b>主机概况展示</b><span class="sm mut">与总览主机卡右上角切换同步</span></div>`
    + `<div class="seg" role="group" aria-label="主机概况展示模式"><button type="button" data-hcm="host-mode" data-v="compact" class="${prefs.hostMode === "compact" ? "on" : ""}" aria-pressed="${prefs.hostMode === "compact"}">紧凑</button><button type="button" data-hcm="host-mode" data-v="card" class="${prefs.hostMode === "card" ? "on" : ""}" aria-pressed="${prefs.hostMode === "card"}">卡片</button></div></div>`
    + `<label class="hcust-drow hcust-dsw"><div class="hcust-dl"><b>占用时间线</b><span class="sm mut">与任务卡「展开/收起时间线」同步</span></div>`
    + `<span class="sw"><input type="checkbox" data-hcm="tl" ${prefs.tlOpen ? "checked" : ""} aria-label="显示占用时间线"><i></i></span></label>`
    + `<label class="hcust-drow hcust-dsw"><div class="hcust-dl"><b>任务列表（在跑/等待）</b><span class="sm mut">与任务卡「展开/收起列表」同步；两项均关时自动隐藏任务卡</span></div>`
    + `<span class="sw"><input type="checkbox" data-hcm="task-list" ${prefs.taskListOpen ? "checked" : ""} aria-label="显示任务列表（在跑/等待）"><i></i></span></label>`
    + `</div>`;
  const lockedRow = `<div class="hcust-lock">${icon("lock")}<div class="hcust-info"><b>告警与系统横幅</b><span class="sm mut">固定置顶 · 不可隐藏</span></div><span class="badge b-mute">安全保护</span></div>`;
  const n = prefs.order.length;
  const modRows = prefs.order.map((id, i) => {
    const m = HOME_MOD_META[id], on = !hid.has(id), hasData = !m.avail || m.avail();
    const bothTasksOff = id === "tasks" && on && !prefs.tlOpen && !prefs.taskListOpen;
    const note = !hasData ? `<span class="badge b-mute tag-sm">当前无数据</span>`
      : bothTasksOff ? `<span class="badge b-mute tag-sm">时间线与列表均已关</span>`
      : m.note ? `<span class="sm mut hcust-note">${esc(m.note)}</span>` : "";
    return `<div class="hcust-row${on ? "" : " off"}" data-hmod-row="${id}" data-mk="hcm:${id}">`
      + `<span class="gp-hd hcust-hd" data-hsort ${tip("按住拖动调顺序")} aria-hidden="true">⋮⋮</span>`
      + `<div class="hcust-info"><div class="hcust-nm"><b>${esc(m.name)}</b>${note}</div><span class="sm mut">${esc(m.desc)}</span></div>`
      + `<span class="hcust-ud"><button type="button" class="ib" data-hcm="up" data-id="${id}" ${i === 0 ? "disabled" : ""} aria-label="上移 ${esc(m.name)}" ${tip("上移")}>↑</button>`
      + `<button type="button" class="ib" data-hcm="down" data-id="${id}" ${i === n - 1 ? "disabled" : ""} aria-label="下移 ${esc(m.name)}" ${tip("下移")}>↓</button></span>`
      + `<label class="sw" ${tip(on ? "隐藏此模块" : "显示此模块")}><input type="checkbox" data-hcm="vis" data-id="${id}" ${on ? "checked" : ""} aria-label="显示${esc(m.name)}"><i></i></label>`
      + `</div>`;
  }).join("");
  const visProjById = new Map((D.projects || []).map(p => [p.id, p]));
  const visHostById = new Map((D.hosts || []).map(h => [h.id, h]));
  const pinChips = [
    ...pins.projects.filter(id => visProjById.has(id)).map(id => {
      const p = visProjById.get(id);
      return `<span class="hcust-chip" data-mk="pin:p:${esc(id)}">${icon("starf")}<span>项目：${esc(p.title || id)}</span><button type="button" class="hcust-x" data-hcm="unpin" data-kind="project" data-id="${esc(id)}" aria-label="取消置顶项目 ${esc(p.title || id)}">${icon("x")}</button></span>`;
    }),
    ...pins.hosts.filter(id => visHostById.has(id)).map(id => {
      const h = visHostById.get(id);
      return `<span class="hcust-chip" data-mk="pin:h:${esc(id)}">${icon("starf")}<span>主机：${esc(h.label || id)}</span><button type="button" class="hcust-x" data-hcm="unpin" data-kind="host" data-id="${esc(id)}" aria-label="取消置顶主机 ${esc(h.label || id)}">${icon("x")}</button></span>`;
    }),
  ];
  const pinsBody = pinChips.length
    ? `<div class="hcust-chips">${pinChips.join("")}</div><div class="sm mut" style="margin-top:6px">星标置顶不区分桌面与手机端，手机端折叠主机时置顶主机始终优先露出。</div>`
    : `<div class="sm mut">暂未置顶项目或主机。点击总览项目行或主机行左侧的 ☆ 星标即可置顶（不区分桌面与手机端）。</div>`;
  const clearPinsBtn = pinChips.length ? `<button type="button" class="lnk sm" data-hcm="clear-pins">清空置顶</button>` : "";
  return dHead(`<span class="hico hcust-ico">${icon("sliders")}</span>`, "自定义总览", `当前编辑：${vpLabel} · 实时预览，关闭即生效`)
    + `<div class="db hcust-body">`
    + dSec("场景预设", presetsHtml, curPreset ? "" : `<span class="sm mut">当前：自定义</span>`)
    + dSec("展示密度", densityHtml)
    + dSec("模块显隐与顺序", `${lockedRow}<div class="hcust-list">${modRows}</div>`, `<span class="sm mut">拖拽 ⋮⋮ 或点 ↑↓ 调序</span>`)
    + dSec("关注置顶", pinsBody, clearPinsBtn)
    + `</div>`
    + `<div class="dft hcust-ft"><span class="sm mut">PC 与手机端布局独立保存</span><div class="hcust-ft-acts">`
    + `<button type="button" class="btn mini-btn" data-hcm="reset" ${isDef ? "disabled" : ""}>恢复本端默认</button>`
    + `<button type="button" class="btn pri mini-btn" data-dclose>完成</button></div></div>`;
}
function homeCustomAct(act, d = {}) {
  const vp = homeViewportKind(), p = homePrefs(vp);
  if (act === "preset") {
    const pre = HOME_PRESETS.find(x => x.id === d.id);
    if (!pre) return;
    saveHomePrefs(pre.build(vp), vp);
    return render("keep");
  }
  if (act === "host-mode") {
    const v = d.v === "card" ? "card" : "compact";
    if (p.hostMode === v) return;
    saveHomePrefs({...p, hostMode: v}, vp);
    return render("keep");
  }
  if (act === "tl" || act === "task-list") {
    const field = act === "tl" ? "tlOpen" : "taskListOpen";
    const on = !!d.on;
    const hidden = on ? p.hidden.filter(x => x !== "tasks") : p.hidden;
    saveHomePrefs({...p, [field]: on, hidden}, vp);
    return render("keep");
  }
  if (act === "vis" && HOME_MOD_IDS.includes(d.id)) {
    const hid = new Set(p.hidden);
    if (d.on) hid.delete(d.id); else hid.add(d.id);
    const next = {...p, hidden: [...hid]};
    if (d.id === "tasks" && d.on && !next.tlOpen && !next.taskListOpen) {
      next.tlOpen = true;
      next.taskListOpen = true;
    }
    saveHomePrefs(next, vp);
    return render("keep");
  }
  if ((act === "up" || act === "down") && HOME_MOD_IDS.includes(d.id)) {
    const ord = [...p.order], i = ord.indexOf(d.id), j = i + (act === "up" ? -1 : 1);
    if (i >= 0 && j >= 0 && j < ord.length) {
      [ord[i], ord[j]] = [ord[j], ord[i]];
      saveHomePrefs({...p, order: ord}, vp);
      return render("keep");
    }
    return;
  }
  if (act === "reset") {
    resetHomePrefs(vp);
    return render("keep");
  }
  if (act === "unpin" && d.kind && d.id) return toggleHomePin(d.kind, d.id);
  if (act === "clear-pins") {
    saveHomePins({projects: [], hosts: []});
    return render("keep");
  }
}
sortBind({handle: ".hcust-hd[data-hsort]", row: ".hcust-row[data-hmod-row]", cover: ".dft", drop(row, from, to) {
  if (from !== to) {
    const vp = homeViewportKind(), p = homePrefs(vp), ord = [...p.order];
    if (from >= 0 && from < ord.length && to >= 0 && to < ord.length) {
      const [x] = ord.splice(from, 1);
      ord.splice(to, 0, x);
      saveHomePrefs({...p, order: ord}, vp);
    }
  }
  if (from !== to || PENDING) render("keep");
}});

// 看板服务小卡（#166）：看板服务跑在 WSL 里时，体检所在的 Windows 机与 WSL（快照的 hostcheck，hostcheck.view）；不是 WSL 时没有这张卡。
// 一格一项，提醒成立（V.warn 的 key）的那格染色，下面逐条列提醒原文（与推到手机的同一句）；门槛取 V.lim，不另写一份；计划维护中（V.maint，#165）格子上面一行说明
function svcCard() {
  const V = D.hostcheck;
  if (!V) return "";
  const now = D.generated, L = V.lim || {}, W = V.warn || {}, nw = Object.keys(W).length;
  const dot = c => `<span class="cdot" style="background:var(--${c})"></span>`;
  const tile = (k, v, sub, keys, tp, cls = "") => {
    const hit = keys.some(x => W[x]);
    return `<div class="svc-t${hit ? " hit" : ""}${cls ? " " + cls : ""}" ${tp ? tip(tp) : ""}><div class="k">${dot(hit ? "warn" : cls === "off" ? "faint" : "ok")}${k}</div>`
      + `<div class="v">${v}</div><div class="s">${sub || "&nbsp;"}</div></div>`;
  };
  const gib = mb => mb == null ? "—" : `${mb2g(mb)}<small>GiB</small>`;
  if (!V.t) return `<div class="card"><div class="chd"><b>看板服务</b><span class="sm mut">还没体检过（看板服务起来后几分钟内有）</span></div></div>`;
  const u = V.updates || {}, ul = u.list, sec = (ul || []).filter(x => x.sec).length, au = V.au, tn = V.tunnel || {}, wm = V.win_mem || {}, sm = V.wsl_mem || {};
  const src = u.src === "task" ? "计划任务" : "离线搜索";
  const pause = V.pause_until && V.pause_until > now ? V.pause_until : null;
  const tiles = [
    tile("开机", V.boot ? dur(now - V.boot) : "—", V.boot ? `${ts(V.boot)} 起` : "", ["uptime"], `开机超过 ${L.uptime_d} 天提醒装更新、重启一次`),
    tile("待重启", V.reboot ? "要重启" : V.boot ? "不用" : "—", V.reboot ? `等了 ${dur(now - V.reboot)}` : "没有挂着的", ["reboot"], `装完更新等重启超过 ${dur(L.reboot_s)} 提醒`),
    tile("待装更新", ul == null ? "—" : ul.length ? `${ul.length}<small>个</small>` : "无", u.err && ul == null ? "读不了" : ul && ul.length ? (sec ? `安全更新 ${sec} 个` : "没有安全更新") : u.at ? `${src} ${tsNear(u.at)}` : "",
      ["updates"], [`${src}${u.at ? ` ${ts(u.at)}` : ""}；安全更新挂了 ${dur(L.sec_s)}、其余挂了 ${dur(L.any_s)} 以上标出（只在这里显示，不推送）`, ...(ul || []).map(x => `${x.sec ? "[安全] " : ""}${x.title}${x.since ? `（已挂 ${dur(now - x.since)}）` : ""}`),
        u.err ? `这次没读出：${u.err}` : ""].filter(Boolean).join("\n")),
    tile("更新方式", au ? (au.manual ? "手动装" : "自动装") : "—", pause ? `暂停到 ${tsMD(pause)}` : au ? esc(au.text) : "", ["pause"],
      [au ? `${au.text}${au.manual ? "" : "：会自动装更新并在夜里重启，建议改为通知后手动装"}` : "", pause ? `暂停更新到 ${ts(pause)}，${dur(L.pause_s)} 内到期提醒` : ""].filter(Boolean).join("\n"), au && !au.manual ? "cau subhit" : "subhit"),
    tile("Windows 内存", gib(wm.free), wm.total ? `可用 · 共 ${mb2g(wm.total)} GiB` : "", ["win_mem"], `可用低于 ${mb2g(L.win_free_mb)} GiB 持续 ${dur(L.low_s)} 提醒`),
    tile("WSL 内存", gib(sm.avail), sm.total ? `可用 · 上限 ${mb2g(sm.total)} GiB${V.oom?.n ? ` · OOM ${V.oom.n} 次` : ""}` : "", ["wsl_mem", "oom"],
      `可用低于上限的 ${Math.round(L.wsl_frac * 100)}% 持续 ${dur(L.low_s)} 提醒；近 ${dur(L.oom_s)} 有 OOM kill 也提醒` + (V.oom?.last ? `\n最近一次 OOM kill：${ts(V.oom.last)}` : "")),
    tile("服务进程", V.rss == null ? "—" : V.rss < 1024 ? `${Math.round(V.rss)}<small>MiB</small>` : gib(V.rss), "labmon serve 常驻内存", ["rss"], `超过 ${mb2g(L.rss_mb)} GiB 像在泄漏，提醒`),
    tile("隧道", {active: "在连", down: "断开", none: "没装", unknown: "—"}[tn.state] || "—",
      tn.state === "down" && tn.since ? `已断 ${dur(now - tn.since)}` : tn.state === "none" ? "公网入口还没装" : tn.state === "active" ? "到公网入口" : "",
      ["tunnel"], `${tn.unit || ""}：到公网入口的反向隧道，断了超过 ${dur(L.tunnel_s)} 提醒`, tn.state === "none" ? "off" : "")];
  const how = `每 ${dur(V.tick)}看一次所在的 Windows 机与 WSL，待装更新每 ${dur(V.upd_every)}查一次。格子染色表示提醒成立；`
    + `成立的推到手机（待装更新只在卡上显示、不推），只在白天 ${V.day[0]}–${V.day[1]} 点推、每件事一天一次。悬停各格看门槛。`;
  const st = svcAlertState(V, now), old = st.old, inMaint = st.inMaint;
  const errs = st.errs.map(x => `<div class="mut">${esc(x.msg)}</div>`);
  const expand = st.hasAlert || inMaint;
  const sumBits = [V.name ? esc(V.name) : "", "Windows + WSL", old ? `<span style="color:var(--warn)">体检停在 ${tsNear(V.t)}</span>` : `体检于 ${tsNear(V.t)}`].filter(Boolean).join(" · ");
  const statusBadge = nw ? `<span class="badge b-warn">${nw} 项要处理</span>` : inMaint ? `<span class="badge b-acc">维护中</span>` : `<span class="badge b-ok">正常</span>`;
  return `<div class="card"><details class="dfold svc-fold"${expand ? " open" : ""}><summary class="chd wrap svc-sum"><b>看板服务</b><span class="sm mut">${sumBits} <span class="ii" ${tip(how)}>ⓘ</span></span>`
    + `${V.role ? `<span class="badge b-mute">${V.role === "primary" ? "主" : "备用"}</span>` : ""}<span class="sp"></span>${statusBadge}</summary>`
    + `<div class="svc-body">`
    + (inMaint ? `<div class="svc-m sm">计划维护到 ${tsNear(V.maint)}：期间暂停体检提醒与外部探活告警（可在看板主机提前结束维护）</div>` : "")
    + `<div class="svc">${tiles.join("")}</div>`
    + (nw || errs.length ? `<div class="svc-w">${Object.values(W).map(m => `<div class="w">⚠ ${esc(m)}</div>`).join("")}${errs.join("")}</div>` : "")
    + `</div></details></div>`;
}
// worker 推演（status.plan）：各车道的任务何时开始结束。planEnd 是这台最晚的结束；stuckWhy 是等待中的任务排不上的原因（它那条车道的 stuck：队列按目录与清单认，单元按项目）
// 共享清单（l.shared，#581）的积压只记在池里那台推演机的推演里、由哪台认领还不定：全局与项目的“全部跑完”照算一次，按主机算（租期）时只算本机在跑的
// laneEnd 是一条车道最晚的结束（own：共享清单只算在跑的）：/overview.json 的车道带汇总 end、jobs 只留在跑的行（users._lite_plan_todo，#603）；离线导出是全量、按行算
const planLanes = h => h?.status?.plan?.lanes || [], jobsEnd = js => Math.max(0, ...js.map(j => j.t1 || 0));
const laneEnd = (l, own) => own && l.shared ? jobsEnd(l.jobs.filter(j => j.run)) : l.end ?? jobsEnd(l.jobs);
const planEnd = (h, own) => Math.max(0, ...planLanes(h).map(l => laneEnd(l, own)));
// 临时主机还在准备（车道 prep，#576）：它的 t1 只给占用条画，各处“全部跑完”按未知算；pid 给了只看这个项目的车道
const planPrep = (h, pid) => planLanes(h).some(l => l.prep && (!pid || l.project === pid));
const PREP_END = "临时主机准备中，暂不推演";
const stuckWhy = x => x?.h ? planLanes(x.h).find(l => l.kind === "slot" ? x.kind === "slot" && l.project === x.project : l.root === x.root && l.queue === x.queue)?.stuck : null;
// worker 状态里的一条队列（推演的车道、等待项、borrow.late：有 root、queue）对应快照里 projects[].lanes 的那一条（有 label，交给 laneName）；
// 对不上的（没接入看板的项目）用队列名
const laneOf = (h, l) => D.projects.flatMap(p => p.lanes || []).find(x => x.host === h.id && x.root === l.root && x.queue === l.queue) || {host: h.id, label: l.queue};
// 任务卡（总览与主机页共用）：占用时间线 + 运行中 + 等待中（没有在等的就只在标题里写 0）；总览支持时间线与任务列表分别独立开关并按端形态记忆（#789、#836）
function tasksCard(hs, jobs, allw, showHost, opts = {}) {
  const tlOpen = !showHost ? true : (opts.tlOpen != null ? !!opts.tlOpen : homeTlOpen());
  const listOpen = !showHost ? true : (opts.taskListOpen != null ? !!opts.taskListOpen : homeTaskListOpen());
  if (showHost && !tlOpen && !listOpen) {
    TLH = null;
    return "";
  }
  // 队列只数有待办的；清单跑空了的（项目暂时没实验）不算，免得别人以为有人在抢卡
  const qs = hs.flatMap(h => h.status?.queues || []), qn = qs.filter(q => !q.empty).length, qe = qs.length - qn;
  const waits = allw.filter(isWaitTask);
  const waitMeta = opts.waitMeta || null;
  const waitTotal = waitMeta ? waitMeta.waitTotal : waits.length;
  const waitOmitted = waitMeta ? (waitMeta.omitted || 0) : 0;
  // 全部跑完：推演里最晚的结束；排到租期之后的主机标红，推演里排不上的车道单独写
  const end = Math.max(0, ...hs.map(h => planEnd(h))), late = hs.filter(h => h.lease_end && planEnd(h, true) > h.lease_end), prep = hs.some(h => planPrep(h));
  const stuck = hs.flatMap(h => planLanes(h).filter(l => l.stuck).map(l => `${projName(l.project, {always: true, plain: true})}${laneName(laneOf(h, l), hs)}：${l.stuck}`));
  const head = [`运行 ${jobs.length}`, `等待 ${waitTotal}${waitOmitted ? `（仅显示前 ${waits.length}）` : ""}`, `<span ${qe ? tip(`另有 ${qe} 条登记着但清单里没有待办（空着，不占卡）`) : ""}>队列 ${qn} 条${qe ? `（另 ${qe} 条空着）` : ""}</span>`,
    prep ? `<span style="${late.length ? "color:var(--bad)" : ""}">全部跑完：${PREP_END}${late.length ? `（${esc(late.map(hostShort).join("、"))} 排到租期之后）` : ""}</span>`
      : end > D.generated ? `<span style="${late.length ? "color:var(--bad)" : ""}" ${late.length ? tip(`${late.map(hostShort).join("、")} 的排队按推演排到租期之后：续租前跑不完`) : ""}>预计 ${ts(end)} 全部跑完${late.length ? "（晚于租期）" : ""}</span>` : "",
    stuck.length ? `<span style="color:var(--warn)" ${tip(stuck.join("\n"))}>${stuck.length} 条车道推演里排不上</span>` : ""].filter(Boolean).join(" · ");
  const hasTl = hs.some(h => h.status?.info?.gpus?.length || occOf(h.id).some(isCpuOcc) || (LIVE && !!h.occ_cpu_omitted));
  TLH = hasTl && tlOpen ? {hs, showHost} : null;
  const tlToggleBtn = showHost && hasTl
    ? `<button type="button" class="btn mini-btn tl-tgl" data-hact="tl-toggle" aria-expanded="${tlOpen}">${tlOpen ? "收起时间线 ▴" : "展开时间线 ▾"}</button>` : "";
  const listToggleBtn = showHost
    ? `<button type="button" class="btn mini-btn tl-tgl" data-hact="tasklist-toggle" aria-expanded="${listOpen}">${listOpen ? "收起列表 ▴" : "展开列表 ▾"}</button>` : "";
  const tlHtml = TLH ? `<div class="tl-ctl" id="tlctl" data-own></div><div class="sm" id="tllegend" data-own></div><div id="tlbox" data-own></div><div id="tlkey" class="tlkey${TL.key ? " open" : ""}" data-own></div>` : "";
  const listHtml = listOpen
    ? `${jobsTable(jobs, showHost, hs.length > 1)}${(allw.length || waitTotal > 0) ? `<div class="sub">等待</div>${waitingTable(allw, showHost, {fold: hs.length > 1, waitMeta})}` : ""}`
    : (!TLH ? `<div class="empty">当前没有可展示的占用时间线。</div>` : "");
  return `<div class="card"><div class="chd wrap"><b>任务</b>${helpTip("home_tl")}<span class="sm mut">${head}</span>
      <span class="ii" ${tip("点一行展开命令与日志。显存、内存为“当前 / 峰值”；内存按会话内全部进程的 PSS 计，fork 出来的子进程不会重复计。\n时间线：每张卡一行，有纯 CPU 任务的主机在卡行下方加一行 CPU，按项目配色；往后的是 worker 按同一套放行规则推演的，同机各项目一起排。")}>ⓘ</span>
      ${TLH ? `<span id="tlbar" data-own></span>` : `<span class="sp"></span>`}${tlToggleBtn}${listToggleBtn}</div>
    ${tlHtml}${listHtml}</div>`;
}
// 总览任务卡的行数上限（#605）：等待表每台主机先列排位最前的 TK_WAIT 条，在跑表超过 TK_RUN 行时先列前 TK_RUN 行（按主机顺序）；
// 要人看的行一直列（tkPinW、tkPinJ）。其余折成一行「还有 M 条」，点「展开」才拼（展开记在 cardOpen 的 tk:…，同收起）；只多藏一行时不折。
// 主机页的任务卡只一台，不折：它就是完整明细
const TK_WAIT = 3, TK_RUN = 30;
const tkPinW = x => !!(x.miss || (x.dep && x.dep !== "wait") || x.cpu_wait);          // 缺本地文件补不了、依赖失败、因 CPU 被挡（与 alertsOf 同一组字段）
const tkPinJ = j => !isOtherJob(j) && (OPEN.has(jobKey(j)) || !!(j.excl && j.use?.with_gpu?.length) || etaOf(j)?.rem < 0);   // 展开着的、独占被打扰、超时
function tkFold(rows, n, pin, k) {
  if (rows.length <= n + 1) return {rows, hid: 0, open: false};
  const show = rows.filter((x, i) => i < n || pin(x)), hid = rows.length - show.length, open = !!ST.get("cardOpen", {})["tk:" + k];
  return hid < 2 ? {rows, hid: 0, open: false} : {rows: open ? rows : show, hid, open};
}
// 折叠行：没展开时「还有 M 条…」+「展开」，展开着时「收起」；窄屏按 m-empty 整行显示
const tkMore = (k, f, cols, what, link = "") => !f.hid ? "" : `<tr class="m-empty tkmore" data-mk="tm:${esc(k)}"><td colspan="${cols}" class="sm mut">${f.open ? "" : `${what}还有 ${f.hid} 条 · `}<button class="lnk" type="button" data-tkopen="${esc(k)}" aria-expanded="${f.open}">${f.open ? "收起" : "展开"}</button>${link}</td></tr>`;

// 任务卡里的占用时间线（common.js 的时间线引擎）：每台主机每张卡一行，有纯 CPU 任务的主机在卡行下方加一行 CPU，按项目配色。已跑的是工作台存的用量记录，往后是 worker 推演（overview.occupancy）。
// TLH 是 tasksCard 定的这次画哪些主机；render 之后调；TL_POOL 记总览时间线按算力池筛选的当前组（"" 全部、"__other__" 未入池、或 pool_id）
// HTTP 轻量化视图（D.occ_days = 2，#528）默认秒画近 48h；切到 7 天/全部或左拖超出 42h 时按需 etagFetch 拉取 api/overview/occ.json?days=7 并局部重绘
const isCpuOcc = x => !x.g || !x.g.length;
let TLH = null, TL_POOL = "";
let OCC_FULL = {occ: null, days: 0, gen: null, inflight: 0, req: 0, reqGen: null, prom: null, err: null, errGen: null};
function occNeedDays() {
  const base = D.occ_days;
  if (base == null || base >= 7) return base || 7;
  if (TL.v) {
    const back = Math.max(0, -TL.v.a / 86400);
    return back > Math.max(0.5, base - 0.25) ? 7 : base;
  }
  const mode = TL.cfg ? TL.cfg.get("tl", "near") : ST.get("ovtl", "near");
  return mode === "week" || mode === "all" ? 7 : base;
}
function occSource() {
  const base = D.occ_days;
  if (base == null || base >= 7) return D.occ || {};
  if (OCC_FULL.occ && OCC_FULL.days > base && (OCC_FULL.gen === D.generated || occNeedDays() > base)) return OCC_FULL.occ;
  return D.occ || {};
}
const occOf = hid => occSource()[hid] || [];
function loadOverviewOcc(days = 7, {force = false} = {}) {
  const reqDays = Math.max(1, Math.min(7, Math.ceil(days || 7)));
  const gen = D.generated;
  if (!LIVE) return Promise.resolve(false);
  if (!force && OCC_FULL.prom && OCC_FULL.inflight >= reqDays && OCC_FULL.reqGen === gen) return OCC_FULL.prom;
  const key = "occ:" + reqDays;
  if (!OCC_FULL.occ || OCC_FULL.days !== reqDays) etagClear(key);
  const seq = ++OCC_FULL.req;
  const hadHint = !OCC_FULL.occ || !!OCC_FULL.err;
  OCC_FULL.inflight = reqDays;
  OCC_FULL.reqGen = gen;
  const p = (async () => {
    try {
      const res = await etagFetch(`api/overview/occ.json?days=${reqDays}`, key, {retry: true});
      if (seq !== OCC_FULL.req) return false;
      if (res.notModified) {
        OCC_FULL.gen = gen;
        OCC_FULL.err = null;
        OCC_FULL.errGen = null;
        return hadHint;
      }
      OCC_FULL.occ = res.body?.occ || {};
      OCC_FULL.days = res.body?.days || reqDays;
      OCC_FULL.gen = gen;
      OCC_FULL.err = null;
      OCC_FULL.errGen = null;
      return true;
    } catch (e) {
      if (seq === OCC_FULL.req) {
        OCC_FULL.err = e.message || String(e);
        OCC_FULL.errGen = gen;
      }
      return false;
    } finally {
      if (seq === OCC_FULL.req) { OCC_FULL.inflight = 0; OCC_FULL.prom = null; }
    }
  })();
  OCC_FULL.prom = p;
  return p;
}
function ensureOverviewOcc() {
  const base = D.occ_days;
  if (!LIVE || base == null || base >= 7 || !TLH) return;     // 拖着往前看超出已取的 48 小时时也马上去取（#650），不等松手
  const need = occNeedDays();
  if (need <= base) return;
  const gen = D.generated;
  if (OCC_FULL.occ && OCC_FULL.days >= need && OCC_FULL.gen === gen) return;
  if (OCC_FULL.err && OCC_FULL.errGen === gen) return;
  if (OCC_FULL.prom && OCC_FULL.inflight >= need && OCC_FULL.reqGen === gen) return;
  loadOverviewOcc(need).then(changed => {
    if ((changed || OCC_FULL.err) && TLH) drawTimeline();     // 拖着时也马上画上（#650）
  });
}
tlInit({get: (k, d) => ST.get("ov" + k, d), set: (k, v) => ST.set("ov" + k, v), now: () => D.generated, draw: () => drawTimeline(),
  all: () => { const hs = TLH?.hs || [], xs = hs.flatMap(h => occOf(h.id));     // 「全部」也包住主机到期截止线（租期、借用、外租与临时 24h 上限）
    return tlSpan(xs.map(x => x.t0), [...xs.map(x => x.t1), ...hs.map(h => expiryOf(h, D.generated)?.t).filter(Boolean)]); },
  near: () => (TLH?.hs || []).flatMap(h => occOf(h.id)).map(x => [x.t0, x.t1, x.st === "run" || x.st === "plan"])});
function drawTimeline() {
  const box = document.getElementById("tlbox"); if (!box?.clientWidth || !TLH) return;
  tlBind(box); tlFrame();
  ensureOverviewOcc();
  const pGroups = TLH.showHost ? groupHostsByPool(TLH.hs) : [];
  const showPoolFilter = TLH.showHost && pGroups.some(g => g.pool) && pGroups.length > 1;
  const grpKey = g => g.pool ? g.id : "__other__";
  if (!showPoolFilter || (TL_POOL && !pGroups.some(g => grpKey(g) === TL_POOL))) TL_POOL = "";
  const visHs = !showPoolFilter || !TL_POOL ? TLH.hs : (pGroups.find(g => grpKey(g) === TL_POOL)?.hosts || TLH.hs);
  const {t0, t1} = tlRange(), rows = [], used = new Set();
  const hostRows = visHs.map(h => {
    const oc = occRows(occOf(h.id)), gs = h.status?.info?.gpus || [];
    return {h, oc, gs, cpu: oc.cpu, n: gs.length + (oc.cpu.length ? 1 : 0)};     // 纯 CPU 任务（#207）：有才动态追加 CPU 行，无则不画
  });
  const inWin = xs => { let on = false; for (const x of xs) if (x.t1 > t0 && x.t0 < t1) { on = true; used.add(x.other || !x.p ? "__other__" : x.p); } return on; };
  const totalRows = hostRows.reduce((a, r) => a + r.n, 0);
  const canHideIdle = totalRows > 12, hideIdle = canHideIdle && ST.get("tlIdle", true);
  let idleCount = 0, hiddenIdle = 0;
  const grp = TLH.showHost;
  const sep = visHs.length > 1;     // 多台主机时每台第一行上面画淡分隔线
  for (const {h, oc, gs, cpu} of hostRows) {
    let first = true;
    const hGrp = grp ? h.id : "", hCls = h.online === false ? "off" : "";
    for (const g of gs) {
      const {xs, lay} = oc.card(g.i), active = inWin(xs);     // 多卡任务每张卡各画一条，各自分道
      const key = `card:${h.id}:${g.i}`;
      if (canHideIdle && !active && !TL.lk?.rows.has(key)) {
        idleCount++;
        if (hideIdle) { hiddenIdle++; continue; }
      }
      const isFirst = first;
      rows.push({key, h: lay.h, gap: 0, sep: sep && isFirst, grp: hGrp, grpCls: hCls, draw: (y, hh, c) => cardRow(h, g, xs, lay, y, hh, c), lab: (y, hh, c) => cardLab(h, g, y, hh, c, isFirst)});
      first = false;
    }
    if (cpu.length) {
      inWin(cpu);
      const lay = oc.cpuLay, isFirst = first;
      rows.push({key: `cpu:${h.id}`, h: lay.h, gap: 0, sep: sep && isFirst, grp: hGrp, grpCls: hCls, draw: (y, hh, c) => cardRow(h, null, cpu, lay, y, hh, c), lab: (y, hh, c) => cardLab(h, null, y, hh, c, isFirst)});
    }
  }
  const ctl = document.getElementById("tlctl");
  if (ctl) {
    const pflt = showPoolFilter
      ? `<div class="seg" role="group" aria-label="按算力池筛选时间线"><button type="button" data-tlpool="" class="${!TL_POOL ? "on" : ""}">全部</button>`
        + pGroups.map(g => `<button type="button" data-tlpool="${esc(grpKey(g))}" class="${TL_POOL === grpKey(g) ? "on" : ""}">${esc(g.label)}</button>`).join("") + `</div>` : "";
    const idleBtn = canHideIdle && idleCount > 0
      ? (hideIdle ? `<button type="button" class="lnk sm" data-tlidle aria-pressed="true">已隐藏 ${hiddenIdle} 张空闲卡，点此展开</button>`
        : `<button type="button" class="lnk sm" data-tlidle aria-pressed="false">隐藏空闲卡（${idleCount} 张）</button>`) : "";
    const occHint = OCC_FULL.inflight > 0 && !OCC_FULL.occ ? `<span class="sm mut">加载 7 天历史中…</span>`
      : OCC_FULL.err && !OCC_FULL.occ && occNeedDays() > (D.occ_days || 7) ? `<span class="sm mut">7 天历史取不到</span>` : "";
    const h = pflt + idleBtn + occHint;
    if (ctl._tlh !== h) ctl.innerHTML = ctl._tlh = h;     // 拖着时每帧都画：没变不写
  }
  const marks = [...new Map(D.projects.flatMap(p => p.markers || []).map(m => [m.label + m.ts, m])).values()];
  const hasOmittedCpu = visHs.some(h => h.occ_cpu_omitted) && !OCC_FULL.occ && LIVE;
  const more = !rows.length && hiddenIdle
    ? `<div class="empty">当前时间段共 ${hiddenIdle} 张空闲卡已隐藏，<button type="button" class="lnk" data-tlidle>点此展开</button></div>`
    : !rows.length && hasOmittedCpu
    ? `<div class="empty">${OCC_FULL.inflight > 0 ? "正在加载近 7 天历史…" : OCC_FULL.err ? "7 天历史取不到" : "近 48 小时无任务记录，切换「7 天」或「全部」可查看更早历史。"}</div>` : "";
  const firstProj = [...used].find(p => p !== "__other__");
  tlShow(box, rows, {markers: marks, sepGap: grp ? 6 : 5, grpBar: grp, lw: grp ? (box.clientWidth < 600 ? 90 : 124) : 0, more,
    items: () => [...occItems(firstProj ? color(firstProj) : "var(--faint)"), expiryLegend()]});
  const lg = document.getElementById("tllegend");
  const lgh = [...used].map(p => p === "__other__"
    ? `<span class="nw"><span class="dot" style="background:var(--faint)"></span> 他人占用</span>`
    : projName(p, {always: true})).join(" &nbsp;");     // 只列这段时间图上有的
  if (lg && lg._tlh !== lgh) lg.innerHTML = lg._tlh = lgh;
}
// 一台主机的占用按卡拆好、各自分道（#650）：只随数据（occOf 给的数组）变，拖动、缩放每帧不再重拆重排。分道按全部任务排，不随视图变（#143）
const OCC_ROWS = new WeakMap();
function occRows(oc) {
  let r = OCC_ROWS.get(oc);
  if (r) return r;
  const cards = new Map(), cpu = oc.filter(isCpuOcc).map(x => ({...x}));
  r = {cpu, cpuLay: tlRowLayout(tlPack(cpu), OCC_CARD_LAY),
    card: i => { if (!cards.has(i)) { const xs = oc.filter(x => x.g?.includes(i)).map(x => ({...x})); cards.set(i, {xs, lay: tlRowLayout(tlPack(xs), OCC_CARD_LAY)}); } return cards.get(i); }};
  OCC_ROWS.set(oc, r);
  return r;
}
// 一张卡（g 为空是纯 CPU）一行的左栏行名（时间线的 lab，#650：拖着平移时不跟着绘图区挪）
function cardLab(h, g, y, hh, c, isFirst = true) {
  const info = h.status?.info, q = info?.cpu_quota || info?.nproc;
  const rowTip = g ? `${h.label} GPU ${g.i}：现在 ${mb2g(g.used)} / ${mb2g(g.total)} GiB`
    : `${h.label} 纯 CPU 任务${info?.cpu_used != null && q ? `：现在 CPU ${g1(info.cpu_used)} / ${g1(q)} 核` : ""}`;
  const suf = g ? "卡 " + g.i : "CPU";
  if (!TLH.showHost) return `<text x="0" y="${y + hh / 2 + 3.5}" style="font-size:10.5px" ${tip(rowTip)}>${esc(fit(suf, c.L - 6))}</text>`;
  const hn = hostShort(h), fullLab = `${hn} ${suf}`, tx = 9;
  const fitHn = fit(hn, Math.max(24, c.L - tx - 6 - textW(" " + suf)));
  return `<text class="tl-lbl" x="${tx}" y="${y + hh / 2 + 3.5}" aria-label="${esc(fullLab)}" ${tip(rowTip)}><tspan class="tl-hn${isFirst ? "" : " tl-hn-sub"}">${esc(fitHn)}</tspan><tspan class="tl-hs"> ${esc(suf)}</tspan></text>`;
}
// 一张卡一行的绘图区：中线、占用条、租期到期线、临时主机参考释放线（时间线的 draw；c 可能是左右多画的范围，#650）
function cardRow(h, g, xs, lay, y, hh, c) {
  let s = `<rect x="${c.L}" y="${y + hh / 2 - .5}" width="${c.PW}" height="1" fill="var(--line)"/>`;
  s += occBars(xs, y, hh, c, {layout: lay, color: p => p ? color(p) : "var(--faint)", label: x => x.other || !x.p ? "他人占用" : x.n,
    text: x => (x.other || !x.p ? "他人占用" : `${projName(x.p, {always: true, plain: true})}${x.lane ? x.lane + " · " : ""}${x.n}`)
      + `\n${occState(x)} · ${ts(x.t0)} → ${ts(x.t1)}（${dur(x.t1 - x.t0)}）· ${x.g?.length ? "卡 " + x.g.join(",") : "纯 CPU"}`
      + (x.after ? `\n等 ${afterText(x.after)} 跑完才轮到` : "")});
  s += expiryLine(h, y, hh, c, D.generated);
  return s;
}

// 记录卡：最近跑完、事件、临时指令等平时不看的，合成一张，默认收成一行；点哪项展开哪项，再点收起
function recCard(key, tabs) {
  const open = !!ST.get("cardOpen", {})["rec:" + key], cur = tabs.find(t => t.id === ST.get("recTab", {})[key]) || tabs[0];
  return `<details class="card fold" data-fold="rec:${key}" ${open ? "open" : ""}><summary class="chd" style="flex-wrap:wrap">${icon("chev")}<b>记录</b>
    ${tabs.map(t => `<span class="rtab ${open && t === cur ? "on" : ""}" data-rtab="${t.id}" data-rkey="${key}" role="button">${t.name}<span class="mut">${t.note}</span></span>`).join("")}</summary>${open ? cur.body() : ""}</details>`;
}

/* ---------- 表格（总览与主机页共用） ---------- */
const OPEN = new Set(ST.get("open", []));           // 展开了详情的任务
const jobKey = j => [j.h?.id, j.root, j.queue, j.name].join("|");

function etaOf(j) {
  // 先用项目看板按日志算的进度；没有就用 worker 推演里这条在跑的（plan 的 run 条）；再按 worker 给这条清单行的预计时长（状态 queues[].dur，
  // 同类历史、实际/估时比值，#140）；都没有才按清单估时；匿名他人任务仅看 t1 / est_min
  const p = j.prog || {}, t0 = j.t0, at = (ts, src) => ({ts, rem: ts - D.generated, src});
  if (isOtherJob(j)) {
    if (j.t1) return at(j.t1, "预计结束");
    if (j.est_min && t0) return at(t0 + j.est_min * 60, "清单估时");
    return null;
  }
  const ph = ephemeralPhase(j);
  if (ph && ph.key !== "running") return null;    // 临时主机准备阶段（#576）不推演结束，也不拿 worker 推演或估时补一个
  if (p.eta_ts) return at(p.eta_ts, p.eta_source || "项目看板");
  const r = planLanes(j.h || {}).flatMap(l => l.jobs).find(x => x.run && x.name === j.name);
  if (r?.t1) return at(r.t1, "worker 推演");
  const d = ((j.h?.status?.queues || []).find(q => q.root === j.root && q.jobs === j.queue)?.dur || {})[j.name];
  if (d?.min && t0) return at(t0 + d.min * 60, d.src || "worker 预计时长");
  if (j.est_min && t0) return at(t0 + j.est_min * 60, "清单估时");
  return null;
}

function jobsTable(rows, showHost, fold = false) {
  if (!rows.length) return `<div class="empty">没有任务在跑。</div>`;
  const n = showHost ? 10 : 9, f = fold ? tkFold(rows, TK_RUN, tkPinJ, "run") : {rows, hid: 0};
  rows = f.rows;
  return `<div class="scroll"><table class="jobtbl${showHost ? "" : " no-host"}"><tr class="m-hd"><th>项目</th><th>任务</th>${showHost ? "<th>主机</th>" : ""}<th>进度</th><th>预计结束</th><th class="r">已运行</th><th>GPU</th>
    <th class="r">显存 GiB</th><th class="r">内存 GiB</th><th class="r">核</th></tr>` + rows.map(j => {
    const h = j.h, idx = Object.fromEntries((h?.status?.info?.gpus || []).map(g => [g.uuid, g.i]));
    const u = j.use || {}, t0 = j.t0, wg = u.with_gpu || [], anon = isOtherJob(j);
    const key = anon ? "" : jobKey(j), open = !anon && OPEN.has(key);
    const ex = j.excl ? (wg.length ? `<span class="badge b-bad" ${tip("独占任务运行期间同卡出现过：" + wg.join("、"))}>独占被打扰</span>`
                                   : `<span class="badge b-ok">独占${j.excl === "host" ? "整机" : "卡"}</span>`) : "";
    const old = anon ? ""
      : j.kind === "ephemeral" ? ""
      : j.src !== "worker" ? `<span class="badge b-mute" ${tip("旧 gpu_queue.sh 在跑：只统计用量，不归 worker 管")}>旧队列</span>`
      : j.kind === "slot" ? `<span class="badge b-mute" ${tip("项目自己的监督进程申请的单元（labmon_worker.py slot）")}>单元</span>` : "";
    const pr = anon ? null : j.prog?.progress, e = etaOf(j), barBg = anon ? "var(--faint)" : color(j.project);
    const prog = pr ? `<div class="prog">${segBar([{w: pr[1] ? 100 * pr[0] / pr[1] : 0, bg: barBg}], {cls: "bar"})}<span class="sm num nw">${pr[0]}/${pr[1]}</span></div>`
      : e && t0 ? `<div class="prog" ${tip("没有进度行，按估时画")}>${segBar([{w: e.ts > t0 ? Math.min(100, 100 * (D.generated - t0) / (e.ts - t0)) : 0, bg: barBg, cls: "hatch"}], {cls: "bar"})}<span class="sm mut nw">估</span></div>` : `<span class="mut">—</span>`;
    const eta = e ? `<span class="nw" ${tip("依据：" + e.src)}>${e.rem < 0 ? `<span style="color:var(--warn)">超时 ${dur(-e.rem)}</span>` : `剩 ${dur(e.rem)} · ${tsHM(e.ts)}`}</span>` : `<span class="mut">—</span>`;
    const nameHtml = anon ? `<span class="nw mut">他人占用</span>` : `<span class="nw">${esc(j.name)}</span>`;
    const trAttr = anon ? "" : ` class="link job ${open ? "open" : ""}" tabindex="0" aria-expanded="${open}" data-job="${esc(key)}" data-mk="j:${esc(key)}"`;     // data-mk：局部更新按它对齐行（morphHtml）
    let tr = `<tr${trAttr}><td>${projCell(j)}</td><td>${nameHtml} ${old}${ex}</td>
      ${showHost ? `<td class="nw"><a href="${esc(DH.host(h.id))}" data-drw="${esc(DH.host(h.id))}">${esc(hostShort(h))}</a></td>` : ""}
      <td>${prog}</td><td class="sm">${eta}</td><td class="r">${t0 ? dur(D.generated - t0) : "—"}</td><td class="sm">${(j.gpus || []).map(x => idx[x] ?? "?").join(",") || "—"}</td>
      <td class="r">${u.vram != null ? esc(mb2gs(u.vram)) : "—"} <span class="mut">/ ${u.vram_peak != null ? esc(mb2gs(u.vram_peak)) : "—"}</span></td>
      <td class="r">${u.ram != null ? esc(g1s(u.ram)) : "—"} <span class="mut">/ ${u.ram_peak != null ? esc(g1s(u.ram_peak)) : "—"}</span></td><td class="r">${u.cores != null ? esc(g1s(u.cores)) : "—"}</td></tr>`;
    if (open) tr += `<tr class="detail" data-mk="jd:${esc(key)}"><td colspan="${n}">${jobDetail(j)}</td></tr>`;
    return tr;
  }).join("") + tkMore("run", f, n, "在跑的") + `</table></div>`;
}

// 推模式单任务临时实例的用量口径与 GPU 活动（任务明细里两行）：所用卡近 10 分钟、1 小时的平均取主机的 gpu_busy（客户端 10 秒一采的滑窗），
// 运行期平均 < 1% 时直说这一路基本没用 GPU，免得把全 0 读成采集坏了
function ephemeralUseRows(j) {
  const u = j.use || {}, rows = [];
  rows.push(["用量口径", "这一路独自在这台实例上跑：CPU、内存是整台容器的（含 Notebook 与上报进程），显存是所用卡的整卡值"]);
  if (!(j.gpus || []).length) return rows;
  const gb = j.h?.status?.gpu_busy || {}, bs = (j.gpus || []).map(x => gb[x]).filter(Boolean);
  const avg = k => { const v = bs.map(b => b[k]).filter(x => x != null); return v.length ? v.reduce((a, x) => a + x, 0) / v.length : null; };
  const m10 = avg("m10"), h1 = avg("h1"), pk = u.vram_peak, pkTxt = pk != null ? `，峰值显存 ${mb2gs(pk)} GiB` : "";
  const idle = u.util_mean != null && u.util_mean < 1 ? `这一路基本没用 GPU：运行期平均 ${g1s(u.util_mean)}%${pkTxt}。` : "";
  const recent = m10 == null && h1 == null ? ""
    : `所用卡近 10 分钟平均 ${m10 == null ? "—" : g1s(m10) + "%"}、近 1 小时 ${h1 == null ? "—" : g1s(h1) + "%"}`
      + (m10 > 0 ? "（近 10 分钟内用过 GPU，间歇用卡的任务大多时候显示 0）" : h1 > 0 ? "（近 10 分钟没用，近 1 小时内用过）" : h1 === 0 ? "（近 1 小时都没用过 GPU）" : "");
  if (idle || recent) rows.push(["GPU 活动", esc(idle + recent)]);
  return rows;
}

// 任务的 CPU 与读写（运行中的 use、跑完的用量行同一套字段）：峰值是 1 分钟窗口的；读写是 read/write 的量，共享盘与命中页缓存的都算
const ioText = x => [x.cores_peak != null ? `CPU 峰值 ${g1(x.cores_peak)} 核` : null,
  x.rd_b != null ? `读 ${G(x.rd_b)}${x.rd_peak != null ? `（峰值 ${g1(x.rd_peak)} MiB/s）` : ""}、写 ${G(x.wr_b)}${x.wr_peak != null ? `（峰值 ${g1(x.wr_peak)} MiB/s）` : ""}` : null]
  .filter(Boolean).join("；");
// 清单的 cpus=、io= 提示（运行中、等待中的任务带着）
const hintText = x => [x.cpus != null ? `cpus=${x.cpus}` : null, x.io ? `io=${x.io}` : null].filter(Boolean).join(" ");
const HINT_NOTE = "cpus= 进 CPU 记账，io= 只记录";
// 内存估计的来源（#61 起 src 只指显存）。worker 接管的运行中任务沿用放行时的 est，#61 之前放行的没有 ram_src（那时内存与显存同一来源），
// 跑完就没了：11-23 后可删回退，直接取 e.ram_src
const ramSrc = e => e.ram_src || e.src;
// 任务的资源估计一句（等待项与运行中任务的 est；旧 worker 没有 cpus）：内存与显存来源相同时只写一次
const estText = e => `${ramSrc(e) === e.src ? `内存 ${g1(e.ram)} GiB、每卡显存 ${g1(e.vram)} GiB（${e.src}）` : `内存 ${g1(e.ram)} GiB（${ramSrc(e)}）、每卡显存 ${g1(e.vram)} GiB（${e.src}）`}${e.cpus != null ? `、CPU ${e.cpus} 核（${e.cpu_src}）` : ""}`;

function jobDetail(j) {
  const u = j.use || {}, p = j.prog || {}, wg = u.with_gpu || [], wh = u.with_host || [], e = etaOf(j);
  const kv = [
    ["命令", j.cmd ? `<code>${esc(j.cmd)}</code>` : `<span class="mut">（没有记录）</span>`],
    j.kind === "ephemeral" ? ["来源", `${esc(j.project)} 的临时主机上报`] : j.kind === "slot" ? ["来源", `${esc(j.project)} 的单元申请`] : ["队列", `<code>${esc(j.root)}/${esc(j.queue)}</code>${j.src === "worker" ? "" : `<span class="mut">（旧 gpu_queue.sh）</span>`}`],
    ...(j.artifact_dir ? [["产物目录", `<code>${esc(j.artifact_dir)}</code>`]] : []),
    ["日志", j.log ? `<code>${j.root ? esc(j.root) + "/" : ""}${esc(j.log)}</code>` : "—"],
    j.kind === "ephemeral" ? ["开始", ts(j.t0)] : ["进程", `PID ${esc(j.pid)}，${u.nproc ?? "?"} 个进程，开始于 ${ts(j.t0)}`],
    ...(ephemeralPhase(j) && ephemeralPhase(j).key !== "running" ? [["阶段", ephemeralPhaseBadge(j) + ` <span class="sm mut">（暂停 noprogress 与 ETA 推演）</span>`]] : []),
    // 有进度行、还算不出速度（进度刚开始、刚换段、这段不打进度）写“暂无速度”，没有进度行才写“没有进度行”（#17 维护者定）
    ["速度", p.rate_per_min ? `${g1(p.rate_per_min)} 步/分（预计结束依据：${esc(p.eta_source || "—")}）`
      : e ? `${p.progress ? `暂无速度（进度 ${esc(p.progress[0])}/${esc(p.progress[1])}）` : "没有进度行"}，预计结束依据：${esc(e.src)}` : "—"],
    ["同卡", wg.length ? esc(wg.join("、")) : "无"], ["同机", wh.length ? esc(wh.join("、")) : "无"],
    ...(j.kind === "ephemeral" ? ephemeralUseRows(j) : []),
  ];
  if (j.est) kv.push(["记账", `内存 ${g1(j.acct?.ram)} GiB、显存 ${mb2g(j.acct?.vram)} GiB${j.acct?.cpu != null ? `、CPU ${g1(j.acct.cpu)} 核` : ""}${j.vrel ? `，显存已让出（GPU 段 ${tsNear(j.vrel)} 结束）` : ""}（内存、显存 = max(估计值, 实测)；用卡的进程都退出满 3 分钟、同类近几次 GPU 段结束后都没再回卡时，显存按实测让出；CPU 开跑满 3 分钟后按近 3 分钟窗口核数回收；估计 ${esc(estText(j.est))}）`]);
  if (j.tag || j.stop) kv.push(["tag / 停法", `${esc(j.tag || "—")} / ${esc(j.stop || "—")}`]);
  if (u.rd != null || u.cores_peak != null) kv.push(["CPU 与读写", [`此刻 ${esc(g1s(u.cores))} 核、读 ${g1(u.rd)} / 写 ${g1(u.wr)} MiB/s`, ioText(u)].filter(Boolean).join("；")]);
  if (hintText(j)) kv.push(["资源提示", `${esc(hintText(j))} <span class="mut">（${HINT_NOTE}）</span>`]);
  return `<div class="kv">${kv.map(([k, v]) => `<span>${k}</span><span>${v}</span>`).join("")}</div>`
    + (j.tail?.length ? `<pre class="tail">${esc(j.tail.join("\n"))}</pre>` : `<div class="empty">没有日志末尾。</div>`)
    + (visibleProject(j.link) ? `<div class="sm" style="margin-top:6px"><a href="#/p/${encodeURIComponent(j.link)}">在项目页看 →</a></div>` : "");
}

// 总览页排队汇总与池级去重（唯一实现，#859）：共有池成员机优先消费后端去重且融合积压的 pool.queue.items，
// 其余非池主机保留单机 waiting；旧快照无 pool.queue.items 时按 (project, root, queue, name) 对池共享项兜底去重。
function homeWaitingData(hs) {
  const hostMap = new Map((hs || []).map(h => [h.id, h]));
  const pools = D.pool?.pools || [];
  const poolHostIds = new Set();
  const managedHostIds = new Set();
  const poolHasItems = new Set();
  const managedSharedLists = new Set();
  const truncatedPools = [];
  let omitted = 0;
  const normListKey = (root, q) => {
    if (!root || !q) return "";
    const r = String(root).replace(/\/+$/, "");
    const f = String(q).replace(/^\/+/, "");
    return f.startsWith(r + "/") ? f : `${r}/${f}`;
  };
  const out = [];
  for (const p of pools) {
    const pHids = (p.hosts || []).map(x => x.id).filter(Boolean);
    for (const hid of pHids) poolHostIds.add(hid);
    if (Array.isArray(p.queue?.items)) {
      poolHasItems.add(p.id);
      for (const hid of pHids) managedHostIds.add(hid);
      for (const rg of D.regs || []) {
        if (rg.host !== p.host_id) continue;
        for (const q of rg.queues || []) {
          const lk = normListKey(q.root, q.jobs || q.queue);
          if (lk) managedSharedLists.add(lk);
        }
      }
      let shownTasks = 0;
      for (const item of p.queue.items) {
        if (isWaitTask(item)) shownTasks++;
        if (item.shared) {
          const lk = normListKey(item.root, item.queue);
          if (lk) managedSharedLists.add(lk);
        }
        const h = item.host ? hostMap.get(item.host) || {id: item.host, label: item.host} : null;
        out.push({...item, h, pool_id: p.id, pool_label: p.label});
      }
      const rawTotal = Number(p.queue.items_total);
      const total = Number.isFinite(rawTotal) && rawTotal > shownTasks ? rawTotal : shownTasks;
      if (total > shownTasks || p.queue.items_truncated) {
        omitted += Math.max(0, total - shownTasks);
        truncatedPools.push({id: p.id, label: p.label || p.id, shown: shownTasks, total});
      }
    }
  }
  const seenBlocked = new Set();
  const seenFallback = new Set();
  for (const h of hs || []) {
    const ws = h.status?.waiting || [];
    const inPool = poolHostIds.has(h.id);
    const managedByPool = managedHostIds.has(h.id);
    for (const w of ws) {
      const shPid = typeof w.shared === "string" ? w.shared : "";
      const lk = (!isOtherJob(w) && w.root && w.queue) ? normListKey(w.root, w.queue) : "";
      const managedShared = (shPid && poolHasItems.has(shPid)) || (lk && managedSharedLists.has(lk));
      if (isBlockedQueue(w)) {
        const bk = (inPool || shPid || managedShared)
          ? [shPid || h.pool_id || "", w.project || "", lk || `${w.root || ""}|${w.queue || ""}`, w.why || ""].join("|")
          : null;
        if (bk && seenBlocked.has(bk)) continue;
        if (bk) seenBlocked.add(bk);
        out.push({...w, h});
      } else if (isWaitTask(w)) {
        const foreignShared = !!(shPid && !poolHasItems.has(shPid));
        if (managedShared || (managedByPool && !foreignShared)) continue;
        if ((inPool || shPid) && !isOtherJob(w) && w.root && w.queue && w.name) {
          const fk = [shPid || h.pool_id || "", w.project || "", lk, w.name].join("|");
          if (seenFallback.has(fk)) continue;
          seenFallback.add(fk);
        }
        out.push({...w, h});
      }
    }
  }
  const shownWait = out.filter(isWaitTask).length;
  return {items: out, waitTotal: shownWait + omitted, omitted, truncatedPools};
}
const homeWaitingList = hs => homeWaitingData(hs).items;

function waitHostById(hid) {
  if (!hid) return null;
  const h = (D.hosts || []).find(x => x.id === hid);
  if (h) return h;
  for (const p of D.pool?.pools || []) {
    const ph = (p.hosts || []).find(x => x.id === hid);
    if (ph) return ph;
  }
  return {id: hid, label: hid};
}

function waitWhereCell(x) {
  if (x.shared) {
    if (x.est_host) return `<td class="nw sm"><span class="mut">预计</span> ${esc(hostShort(waitHostById(x.est_host)))}</td>`;
    return `<td class="nw sm mut">池内自动</td>`;
  }
  const h = x.h || waitHostById(x.host);
  return `<td class="nw">${h ? esc(hostShort(h)) : `<span class="mut">—</span>`}</td>`;
}

function waitTaskCell(x) {
  const anon = isOtherJob(x);
  const caps = waitCapsules(x, {anon});
  if (anon) {
    return `<td><div class="w-task"><span class="dot" style="background:var(--faint)"></span><span class="mut">他人排队</span>${caps}</div></td>`;
  }
  const tp = x.est ? tip(`估计：${estText(x.est)}${hintText(x) ? `\n提示：${hintText(x)}（${HINT_NOTE}）` : ""}`) : "";
  const pLbl = x.project ? pname(x.project) : "";
  const pLink = x.project && visibleProject(x.link || x.project) ? (x.link || x.project) : null;
  const pHtml = pLbl
    ? (pLink ? `<a class="w-proj sm" href="#/p/${encodeURIComponent(pLink)}">${esc(pLbl)}</a>` : `<span class="w-proj sm mut">${esc(pLbl)}</span>`)
    : "";
  return `<td ${tp}><div class="w-task"><span class="dot" style="background:${color(x.project)}"></span>${pHtml}<span class="w-nm">${esc(x.name)}</span>${caps}</div></td>`;
}

function waitingTable(w, showHost, foldOrOpts = false) {
  // 新版统一简洁 6 列排队表（总览页与算力池页共用，主机页 showHost=false 为 5 列，#859）：
  // 排位 | 任务（含卡数/独占胶囊，他人为匿名「他人排队」）| 落机（showHost）| 状态（分级短标签，tooltip 放原始 why）| 已等 | 预计开跑
  // 同时兼容队列级受阻行（!name && !other），单独列在「队列受阻」。
  const opts = typeof foldOrOpts === "object" && foldOrOpts !== null ? foldOrOpts : {fold: !!foldOrOpts};
  const fold = !!opts.fold, flat = !!opts.flat, usePoolRank = !!opts.poolRank;
  const limit = opts.limit ?? TK_WAIT, keyPrefix = opts.keyPrefix || "w";
  const hi = x => {
    if (x.shared) return -1;
    const id = x.h?.id || x.host;
    const i = D.hosts.findIndex(h => h.id === id);
    return i < 0 ? 1e6 : i;
  };
  const rawJobs = (w || []).filter(isWaitTask);
  const jobs = flat ? rawJobs : [...rawJobs].sort((a, b) => {
    const ga = a.pool_id ? `p:${a.pool_id}` : `h:${hi(a)}`;
    const gb = b.pool_id ? `p:${b.pool_id}` : `h:${hi(b)}`;
    if (ga !== gb) {
      if (a.pool_id && !b.pool_id) return -1;
      if (!a.pool_id && b.pool_id) return 1;
      if (a.pool_id && b.pool_id) return a.pool_id < b.pool_id ? -1 : 1;
      return hi(a) - hi(b);
    }
    if (usePoolRank || a.pool_id != null || b.pool_id != null) {
      if (a.pool_rank == null && b.pool_rank == null) return 0;
      const ra = a.pool_rank ?? 1e9, rb = b.pool_rank ?? 1e9;
      return ra - rb || (a.start ?? 1e18) - (b.start ?? 1e18);
    }
    const ra = a.pos?.n ?? 1e9, rb = b.pos?.n ?? 1e9;
    return ra - rb || (a.start ?? 1e18) - (b.start ?? 1e18);
  });
  const qs = (w || []).filter(isBlockedQueue);
  if (!(w || []).length) return `<div class="empty">没有在等的任务。</div>`;
  const groups = [];
  const truncList = opts.waitMeta?.truncatedPools || [];
  const truncByPool = new Map(truncList.map(tr => [tr.id, tr]));
  if (flat) {
    if (jobs.length) groups.push({key: keyPrefix, label: "", h: null, poolId: jobs[0]?.pool_id || null, rows: jobs});
  } else {
    for (const x of jobs) {
      const gk = x.pool_id ? `p:${x.pool_id}` : (x.h?.id || x.host || "");
      const g = groups.at(-1);
      if (g && g.gk === gk) g.rows.push(x);
      else groups.push({gk, key: `${keyPrefix}:${gk}`, label: x.pool_id ? (x.pool_label || x.pool_id) : (x.h ? hostShort(x.h) : ""), h: x.pool_id ? null : x.h, poolId: x.pool_id || null, rows: [x]});
    }
  }
  const cols = showHost ? 6 : 5;
  const row = (x, idx) => {
    const anon = isOtherJob(x);
    const sm = waitStateMeta(x);
    const isPoolRow = usePoolRank || x.pool_id != null;
    const rankNum = isPoolRow ? (x.pool_rank ?? null) : (x.pos?.n ?? null);
    const rankHtml = rankNum != null
      ? `#${rankNum}${x.pos?.barrier ? ` <span class="badge b-warn">屏障</span>` : ""}`
      : `<span class="mut">—</span>`;
    const rTip = rankTip(x, jobs);
    const stuck = !anon && !x.start ? (x.stuck || stuckWhy(x)) : null;
    const staleNote = x.stale ? "主机 worker 状态已过期（显示最后已知等待状态）" : "";
    const stWhy = anon
      ? [sm.why, staleNote].filter(Boolean).join("\n")
      : [x.why || sm.why, stuck ? `推演：${stuck}` : "", staleNote].filter(Boolean).join("\n");
    const stCell = `<td class="nw" ${stWhy ? tip(stWhy) : ""}><span class="badge b-${sm.tone}">${esc(sm.label)}</span>${x.stale ? ` <span class="badge b-mute">状态过期</span>` : ""}</td>`;
    const etaTip = x.start ? "" : anon ? tip("暂未排出预计开跑时刻") : tip(x.pos || x.dep || x.backlog ? `推演里排不上${stuck ? "：" + stuck : ""}` : "被临时指令挡住的不推演");
    const mk = anon ? `wa:${idx}:${x.pool_id || x.h?.id || x.host || ""}:${rankNum ?? ""}` : `w:${[x.pool_id || x.h?.id || x.host, x.root, x.queue, x.name].map(v => v ?? "").join("|")}`;
    return `<tr data-mk="${esc(mk)}">`
      + `<td class="sm nw num" ${rTip ? tip(rTip) : ""}>${rankHtml}</td>`
      + waitTaskCell(x)
      + (showHost ? waitWhereCell(x) : "")
      + stCell
      + `<td class="r sm nw num">${x.since ? dur(D.generated - x.since) : `<span class="mut">—</span>`}</td>`
      + `<td class="sm nw num" ${etaTip}>${x.start ? (x.start <= D.generated + 60 ? "马上" : ts(x.start)) : `<span class="mut">—</span>`}</td>`
      + `</tr>`;
  };
  const grp = g => {
    const f = fold ? tkFold(g.rows, limit, tkPinW, g.key) : {rows: g.rows, hid: 0, open: false};
    const what = g.label ? `${esc(g.label)} ` : "";
    const lnk = g.h ? ` · <a href="${esc(DH.host(g.h.id))}" data-drw="${esc(DH.host(g.h.id))}">看主机详情</a>` : "";
    const tr = g.poolId ? truncByPool.get(g.poolId) : null;
    const moreN = tr ? Math.max(0, tr.total - tr.shown) : 0;
    const truncRow = tr && moreN > 0
      ? `<tr class="m-empty tkmore" data-mk="ttr:${esc(tr.id)}"><td colspan="${cols}" class="sm mut">${esc(tr.label)} 共 ${tr.total} 条排队，快照仅保留前 ${tr.shown} 条明细（另有 ${moreN} 条未载入）${flat ? "" : ` · <a href="#/pool">查看算力池</a>`}</td></tr>`
      : "";
    return f.rows.map((x, i) => row(x, i)).join("") + tkMore(g.key, f, cols, what, lnk) + truncRow;
  };
  let s = jobs.length ? `<div class="scroll"><table class="waittbl${showHost ? "" : " no-host"}"><tr class="m-hd"><th ${tip("排位顺序（悬停查看公平份额排位解释）")}>排位</th><th>任务</th>${showHost ? "<th>落机</th>" : ""}<th>状态</th><th class="r">已等</th><th ${tip("worker 推演（按同一套放行规则）预计开跑时刻")}>预计开跑</th></tr>`
    + groups.map(grp).join("") + `</table></div>`
    : `<div class="empty">没有任务在等资源。</div>`;
  if (qs.length) s += `<div class="sub">队列受阻</div><div class="scroll"><table class="waittbl wqtbl${showHost ? "" : " no-host"}"><tr class="m-hd"><th>项目</th><th>队列</th>${showHost ? "<th>主机</th>" : ""}<th>原因</th></tr>` + qs.map(x => `<tr><td>${projCell(x)}</td>
    <td class="sm">${esc((x.queue || "").replace(/^jobs\//, ""))}</td>${showHost ? `<td class="nw">${x.h ? esc(hostShort(x.h)) : `<span class="mut">—</span>`}</td>` : ""}<td class="sm mut">${esc(x.why)}</td></tr>`).join("") + `</table></div>`;
  return s;
}

function doneTable(d, showHost) {
  if (!d.length) return `<div class="empty">还没有记录（worker 升级后跑完的任务才有）。</div>`;
  return `<div class="scroll"><table class="donetbl${showHost ? "" : " no-host"}"><tr class="m-hd"><th>结束</th><th>项目</th><th>任务</th>${showHost ? "<th>主机</th>" : ""}<th class="r">用时</th><th>结果</th>
    <th class="r">显存峰值</th><th class="r">内存峰值</th><th class="r">平均核</th><th>同卡 / 同机</th></tr>` + d.map(r => {
    const wg = r.with_gpu || [], wh = r.with_host || [];
    const alone = !wg.length && !wh.length ? `<span class="badge b-ok">独自运行</span>`
      : `<span class="sm" ${tip("同卡：" + (wg.join("、") || "无") + "\n同机：" + (wh.join("、") || "无"))}>${wg.length ? "同卡 " + wg.length : "卡上独自"} · 同机 ${wh.length}</span>`;
    return `<tr><td class="sm nw">${ts(r.t1)}</td><td>${projCell(r)}</td><td>${esc(r.name)}${r.excl ? ` <span class="badge b-mute">独占</span>` : ""}</td>
      ${showHost ? `<td class="nw">${esc(r.hostText || hostShort(r.h))}</td>` : ""}<td class="r">${r.min} 分钟</td>
      <td>${r.kind === "slot" ? `<span class="badge b-mute">单元结束</span>` : r.rc === "0" ? `<span class="badge b-ok">完成</span>` : `<span class="badge b-bad">失败 ${esc(r.rc ?? "")}</span>`}</td>
      <td class="r">${esc(mb2gs(r.vram_peak))}</td><td class="r">${esc(g1s(r.ram_peak))}</td><td class="r" ${ioText(r) ? tip(ioText(r)) : ""}>${esc(g1s(r.cores_mean))}</td><td>${alone}</td></tr>`;
  }).join("") + `</table></div>`;
}

/* ---------- 主机页 ---------- */
const seg = (w, bg, t = "", label = "", cls = "") => ({w, bg, tip: t, label, cls});
// 该卡此刻是否因外部（如宿主机）活跃占卡暂停放新任务（仅读 worker 写进 room.unacct 的判定，页面不另写门槛）
const unacctPaused = (h, g) => (h.status?.room?.unacct || []).includes(g.uuid);

function gpuSegs(h, g) {
  // 实测条只画实际占用（各任务实测＋labmon 之外的进程＋不可见的外部占卡显存差额）；记账预留用竖标（acct-mark）标在记账位置
  const procs = h.status.gpu_procs || [], jobs = jobsOf(h), mine = procs.filter(p => p.uuid === g.uuid);
  const segs = [], resvLines = [];
  let resvSum = 0, accounted = mine.reduce((a, p) => a + p.mb, 0);
  if (isEphemeralHost(h) && !mine.length) {
    // 推模式临时主机不采进程级 gpu_procs：按运行中使用该卡的任务显存画彩色段，避免整段画灰误报「没有对应进程的显存」（#365）
    const ephJobs = jobs.filter(j => (j.gpus || []).includes(g.uuid));
    if (ephJobs.length && g.used > 0 && g.total > 0) {
      const j = ephJobs[0], u = j.use || {};
      const pk = u.vram_peak ? `（峰值 ${mb2g(u.vram_peak)} GiB）` : "";
      accounted += g.used;
      segs.push(seg(100 * g.used / g.total, color(j.project),
        `${j.project} · ${j.name}\n${mb2g(g.used)} GiB${pk}（临时主机整卡显存）`, j.name));
    }
  } else {
    let otherAcctVram = 0;
    for (const j of jobs) {
      if (isOtherJob(j)) {
        if ((j.gpus || []).includes(g.uuid) && j.acct?.vram) otherAcctVram += j.acct.vram / Math.max(1, (j.gpus || []).length);
        continue;
      }
      const ps = mine.filter(p => p.owner === "job" && p.job === j.name && (!p.project || p.project === j.project)), mb = ps.reduce((a, p) => a + p.mb, 0);
      if (!ps.length && !(j.gpus || []).includes(g.uuid)) continue;
      if (mb > 0) segs.push(seg(100 * mb / g.total, color(j.project), `${j.project} · ${j.name}\n${mb2g(mb)} GiB（PID ${ps.map(p => p.pid).join(",")}，宿主机 ${ps.map(p => p.hpid).join(",")}）`, j.name));
      const resv = j.acct ? j.acct.vram / Math.max(1, (j.gpus || []).length) - mb : 0;
      if (resv > 256) {
        resvSum += resv;
        resvLines.push(`${j.name}：记账还没占上的 ${mb2g(resv)} GiB（按估计值预留：${j.est?.src || ""}）`);
      }
    }
    const otherJobMb = mine.filter(p => p.owner === "other_job").reduce((a, p) => a + p.mb, 0);
    if (otherJobMb > 0) segs.push(seg(100 * otherJobMb / g.total, "var(--faint)", `他人占用\n${mb2g(otherJobMb)} GiB`, "他人占用"));
    const otherResv = otherAcctVram - otherJobMb;
    if (otherResv > 256) {
      resvSum += otherResv;
      resvLines.push(`他人占用：记账还没占上的 ${mb2g(otherResv)} GiB`);
    }
    for (const p of mine.filter(p => p.owner !== "job" && p.owner !== "other_job")) {
      const lab = p.owner === "keepalive" ? "GPU 保活"
        : p.comm || p.hpid != null ? `labmon 之外的进程 ${p.comm || ""}（宿主机 PID ${p.hpid}）` : "labmon 之外的进程";
      segs.push(seg(100 * p.mb / g.total, p.owner === "keepalive" ? "var(--faint)" : "var(--muted)", `${lab}\n${mb2g(p.mb)} GiB`, p.owner === "keepalive" ? "保活" : p.comm || "", "hatch"));
    }
  }
  const rest = g.used - accounted;
  const up = unacctPaused(h, g), umb = g.unacct_mb || 0;
  if (up || umb >= 512 || g.unacct_busy) {
    const show = umb > 0 ? umb : Math.max(0, rest);
    if (show > 0) {
      const desc = up
        ? `外部（如宿主机）占卡暂停放行（约 ${mb2g(show)} GiB，本环境不可见其进程）${g.unacct_why ? `\n${g.unacct_why}` : ""}\n默认整卡暂停放新任务且不杀已跑任务，释放后自动恢复`
        : `外部（如宿主机）未归因显存约 ${mb2g(show)} GiB（本环境不可见其进程）\n已从可放显存中扣减${g.unacct_busy ? "（已开启允许与外部共享 GPU）" : ""}`;
      segs.push(seg(100 * show / g.total, "var(--warn)", desc, "外部占卡", "hatch"));
    }
  } else if (rest > 256) {
    const restTip = g.backend === "mps"
      ? `系统与其他进程统一内存占用约 ${mb2g(rest)} GiB（按统一内存保守估算）`
      : `没有对应进程的显存 ${mb2g(rest)} GiB（驱动与上下文开销等）`;
    segs.push(seg(100 * rest / g.total, "var(--line)", restTip));
  }
  const sumW = Math.min(100, segs.filter(x => x.w > 0).reduce((a, x) => a + x.w, 0));
  const acctMb = g.used + resvSum, acctPct = g.total ? Math.min(100, 100 * acctMb / g.total) : 0;
  const mark = resvSum > 0 && acctPct > sumW
    ? `<b class="acct-mark" style="left:${acctPct}%" ${tip(`记账位置 ${mb2g(acctMb)} / ${mb2g(g.total)} GiB（含预留 ${mb2g(resvSum)} GiB）\n${resvLines.join("\n")}`)}></b>` : "";
  return {segs, mark};
}

// 一台主机内存的拆分（唯一实现，主机页 memSegs 与算力池 poolMemState 共用，#662）：
// 收不回 = anon（老 worker 没有时退回 used）；任务实测合计封顶到收不回；系统与其他 = 收不回 − 任务；页缓存 = 用量 − 收不回；空闲 = 上限 − 用量
function memParts(m, jobRam = 0) {
  const lim = Math.max(0, Number(m?.limit) || 0), used = Math.max(0, Number(m?.used) || 0);
  const anon = Math.max(0, Math.min(used, Number(m?.anon ?? used) || 0)), jr = Math.max(0, Number(jobRam) || 0);
  const jobCap = Math.min(anon, jr);
  return {lim, used, anon, jobCap, scale: jr > 0 ? jobCap / jr : 0, sys: anon - jobCap, cache: used - anon, free: Math.max(0, lim - used)};
}
function memSegs(h) {
  const m = h.status.info.mem, jobs = jobsOf(h).filter(j => j.use && (j.use.ram || j.acct));
  const segs = [], resvLines = [];
  let resvSum = 0;
  for (const j of jobs) {
    const r = j.use.ram || 0, anon = isOtherJob(j);
    if (r > 0) segs.push(seg(100 * r / m.limit, anon ? "var(--faint)" : color(j.project),
      anon ? `他人占用\n${g1(r)} GiB` : j.kind === "ephemeral" ? `${j.project} · ${j.name}\n${g1(r)} GiB（峰值 ${j.use.ram_peak != null ? g1(j.use.ram_peak) : "—"}，整台容器工作集）`
        : `${j.project} · ${j.name}\n${g1(r)} GiB（峰值 ${g1(j.use.ram_peak)}，${j.use.nproc} 个进程，按 PSS 计）`,
      anon ? "他人占用" : j.name));
    const resv = j.acct ? j.acct.ram - r : 0;
    if (resv > 0.2) {
      resvSum += resv;
      resvLines.push(anon ? `他人占用：记账还没占上的 ${g1(resv)} GiB`
        : `${j.name}：记账还没占上的 ${g1(resv)} GiB（按估计值预留：${j.est ? ramSrc(j.est) : ""}）`);
    }
  }
  const mp = memParts(m, jobs.reduce((a, j) => a + (j.use.ram || 0), 0)), anon = mp.anon;
  if (mp.sys > 0.2) segs.push(seg(100 * mp.sys / m.limit, "var(--muted)", `其他进程与内核占用 ${g1(mp.sys)} GiB`, "", "hatch"));
  if (mp.cache > 0.2) segs.push(seg(100 * mp.cache / m.limit, "var(--line)", `页缓存 ${g1(mp.cache)} GiB\n读写文件留下的，内核要内存时先回收；放行与内存闸门不算它`));
  // 记账标线按放行口径（anon + sum(resv)）定位，不叠加页缓存
  const sumW = Math.min(100, segs.filter(x => x.w > 0).reduce((a, x) => a + x.w, 0));
  const acctRam = anon + resvSum, acctPct = m.limit ? Math.min(100, 100 * acctRam / m.limit) : 0;
  const mark = resvSum > 0 && acctPct > sumW
    ? `<b class="acct-mark" style="left:${acctPct}%" ${tip(`记账位置（按放行口径，不含页缓存）${g1(acctRam)} / ${g1(m.limit)} GiB（含预留 ${g1(resvSum)} GiB）\n${resvLines.join("\n")}`)}></b>` : "";
  return {segs, mark};
}

// 小曲线：每种资源一条；鼠标移上去，同组（同一台主机）的小曲线一起显示十字线，提示里给那一刻的全部数值
const SPKG = {};
let RANGE = ST.get("range", 24);                  // 小曲线看近 6 / 24 小时
function spark(grp, t0, t1, pts, {lo = 0, hi = 100, ref = null, gap = 600} = {}) {
  const W = 200, H = 22, X = t => (W * (t - t0) / Math.max(1, t1 - t0)).toFixed(1);
  const Y = v => (H - 1.5 - (H - 3) * (Math.max(lo, Math.min(hi, v)) - lo) / Math.max(1e-9, hi - lo)).toFixed(1);
  let d = "", prev = null;
  for (const [t, v] of pts) {                     // 值缺失、或相邻两点隔太久（本机睡眠、看板停了）就断开
    if (v == null) { prev = null; continue; }
    d += `${prev != null && t - prev <= gap ? "L" : "M"}${X(t)},${Y(v)}`;
    prev = t;
  }
  const ns = `vector-effect="non-scaling-stroke"`;
  return `<svg class="spark" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" data-grp="${esc(grp)}" aria-hidden="true">
    <line x1="0" x2="${W}" y1="${H - 0.5}" y2="${H - 0.5}" stroke="var(--line)" ${ns}/>
    ${ref != null ? `<line x1="0" x2="${W}" y1="${Y(ref)}" y2="${Y(ref)}" stroke="var(--bad)" stroke-dasharray="3 3" opacity=".55" ${ns}/>` : ""}
    <path d="${d}" fill="none" stroke="var(--accent)" stroke-width="1.5" stroke-linejoin="round" ${ns}/>
    <line class="xh" x1="0" x2="0" y1="0" y2="${H}" stroke="var(--muted)" ${ns} visibility="hidden"/></svg>`;
}
const nearest = (rows, t, k = r => r.t) => rows.reduce((b, r) => !b || Math.abs(k(r) - t) < Math.abs(k(b) - t) ? r : b, null);

// 单机 24h 资源曲线按需缓存（#528）：HTTP 轻量化视图下 h.series 省略（series_omitted: true），进入 #/host/<id> 时经 etagFetch 懒加载并随 D.generated 刷新
let HSER = {};
function ensureHostSeries(id) {
  if (!LIVE || !id) return;
  const c = HSER[id], gen = D.generated;
  if (c && (c.busy || c.gen === gen || (c.err && c.errGen === gen))) return;
  setTimeout(() => loadHostSeries(id));
}
async function loadHostSeries(id) {
  const gen = D.generated, cur = HSER[id];
  if (!LIVE || !id || (cur && (cur.busy || cur.gen === gen || (cur.err && cur.errGen === gen)))) return;
  const key = "hser:" + id;
  if (!cur?.rows) etagClear(key);
  const prevRows = cur?.rows || null, hadErr = !!cur?.err;
  HSER[id] = {rows: prevRows, gen: cur?.gen ?? null, busy: true, err: null, errGen: null};
  let changed = false;
  try {
    const res = await etagFetch(`api/host/${encodeURIComponent(id)}/series.json`, key, {retry: true});
    if (res.notModified) {
      HSER[id] = {rows: prevRows || [], gen, busy: false, err: null, errGen: null};
      changed = prevRows == null || hadErr;
    } else {
      const rows = Array.isArray(res.body?.series) ? res.body.series : [];
      HSER[id] = {rows, gen, busy: false, err: null, errGen: null};
      changed = true;
    }
  } catch (e) {
    HSER[id] = {rows: prevRows, gen: cur?.gen ?? null, busy: false, err: e.message || String(e), errGen: gen};
    changed = prevRows == null;
  }
  const cr = route();
  if (changed && ((cr.kind === "host" && cr.id === id) || (cr.drw?.k === "host" && cr.drw.id === id))) render(false);
}

function resCard(h) {
  const st = h.status, info = st.info, now = D.generated, t0 = now - RANGE * 3600;
  const lazySer = !Array.isArray(h.series) && !!h.series_omitted && LIVE;
  if (lazySer) ensureHostSeries(h.id);
  const hser = HSER[h.id], serRows = Array.isArray(h.series) ? h.series : (hser?.rows || []);
  const serLoading = lazySer && hser?.rows == null && !hser?.err, serErr = lazySer && hser?.rows == null && !!hser?.err;
  const rows = serRows.filter(r => r.t >= t0), grp = "h:" + h.id, gs = info.gpus || [];
  SPKG[grp] = {t0, t1: now, at: t => { const r = nearest(rows, t); return r ? `${ts(r.t)}\n内存 ${g1(r.mem)} / ${g1(r.lim)} GiB${r.anon != null ? `（收不回的 ${g1(r.anon)}）` : ""}`
    + (r.gpu || []).map((g, k) => `\nGPU ${gs[k]?.i ?? k} 显存 ${mb2g(g[0])} / ${mb2g(g[1])} GiB · 近 10 分钟利用率 ${pctText(g[3])}`).join("")
    + (r.cpu != null ? `\nCPU ${g1(r.cpu)} 核${r.thr ? `，限流 ${g1(r.thr)}%` : ""}` : "")
    + (r.nfs != null ? `\n共享盘 ${g1(r.nfs)} ms/次` : "") + (r.busy != null ? `\n本地盘忙 ${Math.round(r.busy)}%` : "") : ""; }};
  const sp = (f, opt) => rows.length > 1 ? spark(grp, t0, now, rows.map(r => [r.t, f(r)]), opt)
    : serLoading ? `<span class="sm mut">曲线加载中…</span>` : serErr ? `<span class="sm mut">曲线取不到</span>` : `<span>数据还不够</span>`;
  const row = (l, bar, v, spk, lt = "") => `<span class="l" ${lt ? tip(lt) : ""}>${l}</span>${bar}<span class="v">${v}</span><div class="spk">${spk}</div>`;
  const big = (segs, marks = "") => segBar(segs, {cls: "bar big", marks});
  let s = "";
  gs.forEach((g, k) => {
    const isMps = g.backend === "mps", room = st.room?.gpus?.[g.uuid], nm = gs.length > 1 ? `GPU ${g.i} ` : "GPU ";
    const up = unacctPaused(h, g), umb = g.unacct_mb || 0;
    const uNote = isMps
      ? ` <span class="badge b-mute" ${tip("Apple Silicon MPS 逻辑卡：按统一内存保守估算容量，默认单卡互斥")}>MPS</span>`
        + (room != null ? `<span class="mut" ${tip("按统一内存与记账还能放")}>可放 ${mb2g(room)}</span>` : "")
      : up
      ? ` <span class="badge b-warn" ${tip(`外部（如宿主机）占卡暂停放行${umb ? `（约 ${mb2g(umb)} GiB）` : ""}${g.unacct_why ? `：${g.unacct_why}` : ""}\n不报异常、不杀已跑任务，释放后自动恢复`)}>外部占卡暂停放行</span>`
      : (room != null ? `<span class="mut" ${tip("按记账还能放（空闲 − 运行中任务还没占上的预留）")}>可放 ${mb2g(room)}</span>` : "")
        + (umb >= 512 ? `<span class="mut" ${tip(`外部（如宿主机）未归因显存约 ${mb2g(umb)} GiB，已从可放显存扣减${g.unacct_busy ? "（已开启允许与外部共享 GPU）" : ""}`)}>外部占 ${mb2g(umb)} GiB</span>` : "");
    const gsBar = gpuSegs(h, g);
    s += row(nm + (isMps ? "显存（MPS）" : "显存"), big(gsBar.segs, gsBar.mark), `${mb2g(g.used)} / ${mb2g(g.total)} GiB${uNote}`,
      sp(r => r.gpu?.[k] ? 100 * r.gpu[k][0] / r.gpu[k][1] : null), `GPU ${g.i}：${g.name || ""}${isMps ? "\nApple Silicon 统一内存保守估算，默认单卡互斥" : ""}`);
    const U = utilText(gpuBusy(h, g.i), g.util);      // 吃满程度（只有保活时按 0，#51）：条、数与小曲线都是近 10 分钟平均（小曲线是 series 卡的第 4 项，#665）
    if (isMps) {
      s += row(nm + "利用率", big([]), `—<span class="mut">MPS 不采集实时利用率</span>`, `<span class="sm mut">—</span>`,
        `${g.name || "Apple Silicon (MPS)"}\n不依赖 Metal 实时利用率采集，不误报 GPU 空转`);
    } else {
      s += row(nm + "利用率", big([{w: U.v ?? 0, bg: "var(--accent)", op: 0.6}]), `${U.big}${U.sub ? `<span class="mut">${esc(U.sub)}</span>` : ""}`,
        sp(r => r.gpu?.[k]?.[3]), `${U.span}平均\n${U.tip}\n小曲线是近 10 分钟平均`);
    }
  });
  const m = info.mem;
  if (m) {
    const extra = [m.peak ? `启动以来峰值 ${g1(m.peak)} GiB` : null, m.failcnt ? `撞上限 ${m.failcnt} 次` : null, m.oom_kill ? `OOM 杀进程 ${m.oom_kill} 次` : null].filter(Boolean);
    const mLbl = m.src === "cgroup" ? "内存（容器）" : m.src === "vm_stat" ? "内存（macOS）" : "内存";
    const msBar = memSegs(h);
    const gateMark = `<b style="left:90%" ${tip("90%：内存闸门，收不回的内存超过就停止放行新任务")}></b>`;
    s += row(mLbl, big(msBar.segs, msBar.mark + gateMark),
      `${g1(m.used)} / ${g1(m.limit)} GiB${m.anon != null ? `<span class="mut" ${tip("收不回的内存 = 用量 − 页缓存：匿名页、共享内存（/dev/shm、tmpfs）与内核占用；放行与内存闸门看它")}>收不回 ${g1(m.anon)}</span>` : ""}${st.room?.ram != null ? `<span class="mut" ${tip("可放 = 上限 − labmon 之外收不回的内存 − 任务记账")}>可放 ${g1(st.room.ram)}</span>` : ""}${extra.filter(e => !e.startsWith("启动")).length ? ` <span style="color:var(--bad)">${esc(extra.filter(e => !e.startsWith("启动")).join("，"))}</span>` : ""}`,
      sp(r => r.lim ? 100 * (r.anon ?? r.mem) / r.lim : null, {ref: 90}), [m.src === "vm_stat" ? "macOS 统一内存（vm_stat + sysctl hw.memsize）" : "工作集 = 用量 − 不活跃页缓存（与 cgroup 判定 OOM 的口径一致）", "曲线是收不回的内存（旧记录没有时是工作集），红线 90% 是内存闸门", ...extra].join("\n"));
  }
  const pr = info.press || {}, PSI = {cpu: "CPU", io: "读写", memory: "内存"};
  const psiT = k => pr.psi?.[k] != null ? `\nPSI：近 60 秒有任务在等${PSI[k]}的时间占 ${g1(pr.psi[k])}%` : "";
  const q = info.cpu_quota || info.nproc;
  if (info.cpu_used != null && q) {
    const js = jobsOf(h), acct = js.reduce((a, j) => a + (j.acct?.cpu || 0), 0), rc = st.room?.cpu;
    const ov = Object.fromEntries((st.throttle?.over || []).map(o => [o.project + "|" + o.name, o]));   // 限流中超核的任务（#39）
    const csegs = [], cpuResvLines = [];
    let cpuResvSum = 0;
    for (const j of js) {
      const c = j.use?.cores || 0, anon = isOtherJob(j);
      if (c > 0) csegs.push(seg(100 * c / q, anon ? "var(--faint)" : color(j.project),
        anon ? `他人占用：${g1(c)} 核`
          : `${j.project} · ${j.name}：${g1s(c)} 核${ov[j.project + "|" + j.name] ? `\n超核：给 ${ov[j.project + "|" + j.name].give} 核，1 分钟窗口实测 ${g1(ov[j.project + "|" + j.name].cores)} 核` : ""}`,
        anon ? "他人占用" : j.name));
      const resv = (j.acct?.cpu || 0) - c;
      if (resv > 0.05) {
        cpuResvSum += resv;
        cpuResvLines.push(anon ? `他人占用：记账还没占上的 ${g1(resv)} 核`
          : `${j.name}：记账还没占上的 ${g1(resv)} 核（开跑 3 分钟内按估计值预留：${j.est?.cpu_src || ""}；满 3 分钟后按近 3 分钟窗口核数）`);
      }
    }
    const otherCpu = info.cpu_used - js.reduce((a, j) => a + (j.use?.cores || 0), 0);
    if (otherCpu > 0.05) csegs.push(seg(100 * otherCpu / q, "var(--muted)", `其他进程 ${g1(otherCpu)} 核`, "", "hatch"));
    const cpuSumW = Math.min(100, csegs.filter(x => x.w > 0).reduce((a, x) => a + x.w, 0));
    const acctCpu = info.cpu_used + cpuResvSum, acctCpuPct = q ? Math.min(100, 100 * acctCpu / q) : 0;
    const cpuMark = cpuResvSum > 0 && acctCpuPct > cpuSumW
      ? `<b class="acct-mark" style="left:${acctCpuPct}%" ${tip(`记账位置 ${g1(acctCpu)} / ${g1(q)} 核（含预留 ${g1(cpuResvSum)} 核）\n${cpuResvLines.join("\n")}`)}></b>` : "";
    const cpuHeadTip = info.os === "darwin"
      ? `macOS 本机共 ${info.nproc ?? "—"} 核；当前配额 ${info.cpu_quota ? g1(info.cpu_quota) + " 核" : "未设"}${info.cpu_quota_src === "macos_default" ? "（默认留 2 核给桌面，可在主机配置中调整 cpu_quota）" : ""}`
      : `容器里 nproc 显示 ${info.nproc ?? "—"} 个逻辑核，那是宿主机的；配额${info.cpu_quota ? " " + g1(info.cpu_quota) + " 核" : "读不到，不记 CPU 账"}`;
    s += row("CPU", big(csegs, cpuMark),
      `${esc(g1s(info.cpu_used))} / ${g1(q)} 核${st.room?.cpu_cap != null ? `<span class="mut" ${tip("记账 = 各任务记的核数合计：开跑后 3 分钟内取 max(估计核数（封顶到上限）, 实测核数)，满 3 分钟后估计那份换成近 3 分钟窗口核数的最大值（不超过开跑时给的核数、不低于 1）再与实测取大；上限是配额向下取整（Linux CFS 容器另留约 8%、至少 1 核安全余量）")}>记账 ${g1(acct)} / ${st.room.cpu_cap}</span>` : ""}${rc != null ? `<span class="mut" ${tip("可放 = 记账上限 − labmon 之外的（含旧 gpu_queue.sh 的任务）− 任务记账")}>可放 ${g1(Math.max(0, rc))}</span>` : ""}${thrTag(h, "mut")}`,
      sp(r => r.cpu != null ? 100 * r.cpu / q : null),
      `${cpuHeadTip}\n放行按 CPU 记账：任务要的核数取清单的 cpus=，否则同类近 5 次峰值 ×1.1，都没有按 1 核；放不下的等着，原因写「CPU 不够」\n任务里的 $LABMON_CPUS 是开跑时给它记的核数（估计封顶到上限），不随之后的回收变；没设的 OMP/MKL/OPENBLAS 线程数缺省同它${psiT("cpu")}`);
  }
  const hc = hostCaps(h), isEph = hc.source === "ephemeral", isLoc = hc.home?.[0] === "local";
  const x = (isEph || isLoc) ? null : sharedParts();
  if (isEph) {
    for (const d of h.storage || []) {
      const used = Math.max(0, (d.total_gb || 0) - (d.avail_gb || 0));
      const pctUsed = d.total_gb > 0 ? Math.min(100, 100 * used / d.total_gb) : 0;
      const low = d.kind === "cloud" && d.avail_gb < 1;
      const kindTag = d.kind === "cloud" ? "云盘" : "临时盘";
      s += row(`${esc(d.label)} <span class="mut sm">[${kindTag}]</span>`,
        big([{w: pctUsed, bg: `var(${low ? "--bad" : "--accent"})`, op: 0.65}]),
        `<span style="${low ? "color:var(--bad);font-weight:600" : ""}">剩 ${g1(d.avail_gb)} / ${g1(d.total_gb)} GiB</span>`,
        `<span class="sm mut">${d.kind === "cloud" ? "不随实例清空" : "实例结束清空"}</span>`,
        `${d.path}\n${d.kind === "cloud" ? "云盘存储（不计入实验室共享盘；剩余低于 1 GiB 标红告警）" : "实例本地高速盘（结束即清空）"}`);
    }
  } else if (isLoc && h.work_disk) {
    const wd = h.work_disk, recN = (wd.reclaimable || []).length, gOn = !!(wd.disk_gate?.on || h.status?.disk_gate?.on);
    const badge = gOn ? ` <span class="badge b-bad">已暂停放新任务</span>` : recN ? ` <span class="badge b-warn">${recN} 处可回收</span>` : "";
    s += row("本机工作盘", workDiskBar(wd, false),
      `<span style="${wd.low || gOn ? "color:var(--bad)" : ""}">剩 ${Math.round((wd.free || 0) / GIB)} / ${Math.round((wd.total || 0) / GIB)} GiB</span><span class="mut">工作区 ${wd.work_b != null ? GB(wd.work_b) + " GiB" : "待扫描"}${wd.quota_gb ? ` / 配额 ${wd.quota_gb}` : ""}</span>${badge}`,
      `<span class="sm mut">仅这一台</span>`,
      `${wd.root}：独立主机本机盘（仅这一台，持久保存）；低于 ${wd.warn_gb} GiB 预警，低于 ${wd.stop_gb} GiB 暂停放新任务\n目录明细与可回收列表见下方「记录 · 本地工作盘」`);
  } else if (x) {
    const dkLazy = !!D.disk?.detail_omitted && LIVE;
    if (dkLazy) ensureDiskDetail();
    const dkFull = diskDetailData();
    const pts = (dkFull?.hist || []).filter(r => r[0] >= now - 7 * 86400).map(r => [r[0], x.dk.total - r[1] / GIB]), dg = "d:" + h.id;
    SPKG[dg] = {t0: now - 7 * 86400, t1: now, at: t => { const r = nearest(pts, t, r => r[0]); return r ? `${ts(r[0])}：剩 ${g1(r[1])} GiB` : ""; }};
    const lo = Math.min(x.dk.warn_gb || 0, ...pts.map(r => r[1])) * 0.9, hi = Math.max(1, ...pts.map(r => r[1])) * 1.05;
    const eta = x.dk.eta_days;
    const dkSpk = pts.length > 1 ? spark(dg, now - 7 * 86400, now, pts, {lo, hi, ref: x.dk.warn_gb, gap: 3 * 3600}) + "7 天"
      : dkLazy && !DISK_DET.d ? (DISK_DET.err ? `<span class="sm mut">7 天曲线取不到</span>` : `<span class="sm mut">7 天曲线加载中…</span>`) : "7 天曲线攒数据中";
    s += row(`<a href="#/disk">共享盘</a>`, sharedBar(x, false), `<span style="${x.dk.free < x.dk.warn_gb ? "color:var(--bad)" : ""}">剩 ${Math.round(x.dk.free)} / ${Math.round(x.dk.total)} GiB</span>${eta != null ? `<span class="mut" style="${eta < 3 ? "color:var(--bad)" : ""}">约 ${eta} 天满</span>` : ""}`,
      dkSpk,
      `${x.dk.path}：组里各服务器挂的同一块盘，总量与剩余由 df 直接读出\n${diskProg(dkFull || D.disk)}\n红线：剩余低于 ${x.dk.warn_gb} GiB 告警\n点「共享盘」看${LIVE && ME && !ME.admin ? "本人用量" : "各人用了多少"}`);
  }
  const nf = h.standalone ? null : pr.nfs;
  if (nf) {                                       // 共享盘读写延迟：条的一半是近 14 天基线（竖线），超过基线变红
    const hi = 2 * nf.base, w = nf.ms == null ? 0 : Math.min(100, 100 * nf.ms / hi);
    s += row("共享盘读写", big([{w, bg: `var(${nf.slow ? "--bad" : "--accent"})`, op: 0.6}], `<b style="left:50%" ${tip(`近 14 天基线 ${g1(nf.base)} ms`)}></b>`),
      `${nf.ms == null ? `<span class="mut">此刻没有读写</span>` : `${g1(nf.ms)} ms/次`}<span class="mut">基线 ${g1(nf.base)}</span>`,
      sp(r => r.nfs, {lo: 0, hi: Math.max(hi, ...rows.map(r => r.nfs || 0)), ref: nf.base}),
      `${nf.path}（NFS，客户端 ${nf.addr || "—"}）：READ、WRITE 每次的平均执行时间（含排队），近 1 分钟 ${g1(nf.ops)} 次/秒、${g1(nf.mib)} MiB/s\n`
      + `同一物理机的几个容器共用这份计数，组里别人读写重时也会变慢\n`
      + `近 14 天基线：每秒不少于 ${nf.min_ops} 次读写的 5 分钟样本的 95 分位，不低于 ${nf.floor} ms；${nf.n < nf.need ? `样本 ${nf.n} / ${nf.need} 个，还不够，先取 ${nf.floor} ms` : `${nf.n} 个样本`}\n`
      + `超过基线且每秒不少于 ${nf.min_ops} 次算慢（条变红）：准入不看，共享盘扫描与拷本地依赖先让路，同一件最多推迟 30 分钟${nf.slow ? "\n此刻：慢" : ""}${psiT("io")}`);
  }
  const sg = st.storage || {}, L = hostLw(h);
  if (L) {
    const ht = heatTag(lwHeat(L));
    s += row("本地盘", lwBar(L, sg.local), lwVal(L) + (ht ? " " + ht : ""), h.borrow ? "对方续租时清空" : "续租会清空",
      `${LW_TIP}\n$LABMON_CACHE（项目跨格缓存）与 $LABMON_SCRATCH（单格临时，成功后删）在 /tmp/labmon，也在根盘上\n按写的总量画的构成与各目录在下方「记录 · 本地盘」`);
  }
  const dk = pr.disk;
  if (dk) s += row("本地盘读写", big([{w: dk.busy ?? 0, bg: "var(--accent)", op: 0.6}]),
    dk.busy == null ? "—" : `忙 ${Math.round(dk.busy)}%${dk.await != null ? `<span class="mut">${g1(dk.await)} ms/次</span>` : ""}`, sp(r => r.busy),
    `${dk.dev}：容器 /tmp 背后的盘，近 1 分钟有读写在做的时间比例与每次平均用时\n容器里看到的是宿主机的计数，同一物理机的几个容器共用这块盘\n只记录，准入不看${psiT("io")}`);
  const ps = [...new Set([...jobsOf(h).map(j => j.project).filter(Boolean), ...Object.keys(x?.byP || {}), ...Object.keys(sg.local || {})])];
  const any = k => (st.gpu_procs || []).some(p => p.owner === k);
  const hasOtherOcc = jobsOf(h).some(isOtherJob) || any("other_job");
  const hasScratch = Object.values(sg.local || {}).some(v => v?.scratch);
  const lg = `<div class="legend">${ps.map(p => `<span><span class="dot" style="background:${color(p)}"></span>${esc(p)}</span>`).join("")}
    ${hasOtherOcc ? `<span><span class="dot" style="background:var(--faint)"></span>他人占用</span>` : ""}
    <span><span class="mark-dot"></span>竖标：记账位置（含预留）</span>
    ${hasScratch ? `<span><span class="dot" style="background:var(--muted);opacity:.4"></span>淡色：单格临时</span>` : ""}
    ${any("keepalive") ? `<span><span class="dot" style="background:var(--faint)"></span>GPU 保活</span>` : ""}
    ${x?.common.length ? `<span><span class="dot" style="background:var(--faint)"></span>公共目录</span>` : ""}
    ${x?.rest.length ? `<span><span class="dot" style="background:var(--muted)"></span>我们的其他目录</span>` : ""}
    <span><span class="dot hatch" style="background:var(--muted)"></span>斜纹：labmon 之外、其他人</span>
    ${L?.risk ? `<span><span class="dot hatch" style="background:var(--heat)"></span>本地盘 labmon 之外写得多：续租前要挪的</span>` : ""}<span>条上悬停看明细</span></div>`;
  return `<div class="card"><div class="chd"><b>资源</b><span class="sm mut">右列是近 ${RANGE} 小时，移上去看那一刻的数值</span>
    <span class="seg">${[6, 24].map(r => `<button data-range="${r}" class="${r === RANGE ? "on" : ""}">${r} 小时</button>`).join("")}</span></div>
    <div class="rs">${s}</div>${lg}</div>`;
}
