/* ---------- 组内服务器：组里别人在用的服务器，只读监控（见 fleet.py） ---------- */
const FSN = {job: "实验", unknown: "未识别", keepalive: "只有保活", idle: "空闲", down: "掉线"};
const FSB = {job: "b-ok", unknown: "b-warn", keepalive: "b-mute", idle: "b-mute", down: "b-bad"};
const FSC = {job: "var(--accent)", unknown: "var(--warn)", keepalive: "color-mix(in srgb, var(--muted) 55%, transparent)",
             idle: "color-mix(in srgb, var(--muted) 22%, transparent)", down: "var(--bad)"};
const fName = x => `${x.holder}（${x.id}）`;
const fKind = x => x.mine ? "自用" : x.public ? "公用" : "专用";      // 服务器的池类型（抽屉标题、人员抽屉、小签、批量续租都用它）
const fBadge = x => x.state ? `<span class="badge ${FSB[x.state]}">${FSN[x.state]}</span>` : `<span class="badge b-mute">还没探到</span>`;
const fShare = x => x.sample?.share && x.state !== "down" ? `<span class="badge b-ok" ${tip("除保活外的实际占用都低于阈值：还能给别人并行用")}>可共享</span>` : "";
const fState = x => fBadge(x) + (fShare(x) ? " " + fShare(x) : "");
const fDot = x => x.down ? "var(--bad)" : x.state === "unknown" || leaseSoon(x.lease_end) ? "var(--warn)" : x.state ? "var(--ok)" : "var(--muted)";
// 组员名下服务器自动接入调度 / 仅监控状态与切换（#224/#236，唯一实现）
let MAN = {busy: false, id: null, where: null, msg: null, err: null};
const manageBadge = x => !x || x.mine || !x.manage ? ""
  : x.manage.on ? (x.manage.state === "relaunch_failed"
    ? `<span class="badge b-bad" ${tip(x.manage.why || "自动拉起 worker 失败")}>拉起失败</span>`
    : x.manage.blocked
    ? `<span class="badge b-warn" ${tip(x.manage.why || "接入调度受阻")}>接入受阻</span>`
    : `<span class="badge b-ok" ${tip(x.manage.why || "已自动接入本人调度")}>已接入调度</span>`)
  : x.manage.opt_out ? `<span class="badge b-mute" ${tip(x.manage.why || "已切为仅监控")}>仅监控</span>` : "";
const canToggleManage = x => !!(LIVE && ME && x && !x.mine && x.manage?.can_toggle
  && (ME.admin ? canOps() : ME.write && ME.fleet_person === x.holder));
function managePop(x, where = "drw") {
  if (!canToggleManage(x)) return "";
  const on = !!x.manage.on, needResume = on && x.manage.state === "manual_stopped";
  const mk = (k, nextOn, label, cls, bodyHtml) => {
    const open = popIs(k, x.id);
    const btn = `<button type="button" class="btn mini-btn${cls}" data-fman="pick" data-id="${esc(x.id)}" data-where="${where}" data-k="${k}" ${MAN.busy ? "disabled" : ""}>${label}</button>`;
    const err = open && MAN.err && MAN.id === x.id ? `<div class="rn-err">${esc(MAN.err)}</div>` : "";
    const go = `<button type="button" class="btn pri${nextOn ? "" : " dz"}" data-fman="go" data-id="${esc(x.id)}" data-on="${nextOn ? "1" : "0"}" data-where="${where}" ${MAN.busy ? "disabled" : ""}>${MAN.busy ? "处理中…" : `确认${label}`}</button>`;
    return popConfirm(btn, open, bodyHtml + err, go);
  };
  const resume = needResume ? mk(`fman-${where}-res`, true, "恢复拉起", " pri",
    `<b>清除 ${esc(x.holder)}（${esc(x.id)}）的手动停用标记并恢复拉起？</b><div class="rn-note">将清除远端/共享盘的 <code>stopped</code> 停用标记与拉起冷却，由主服务下一轮采集自动拉起 worker（不推送代码，不动已有实验与用户自开保活）。</div>`) : "";
  const label = on ? "切为仅监控" : "接入调度";
  const body = on
    ? `<b>将 ${esc(x.holder)}（${esc(x.id)}）切为仅监控？</b><div class="rn-note">将停止该台 worker 并撤出受管主机列表，不再放行新任务；容器内正在跑的任务不受影响，看板保留只读监控。可随时重新接入。</div>`
    : `<b>将 ${esc(x.holder)}（${esc(x.id)}）接入本人调度？</b><div class="rn-note">将自动部署并拉起 worker（同时清除旧停用标记），仅开放给持有人本人；绝不动容器内已有实验进程与用户自开保活。</div>`;
  return resume + mk(`fman-${where}`, !on, label, on ? "" : " pri", body);
}
async function manageAct(act, d = {}) {
  const id = d.id || "", where = d.where || "drw";
  if (act === "pick") {
    MAN.err = null;
    popToggle(d.k || `fman-${where}`, id);
    return render(false);
  }
  if (act !== "go" || MAN.busy) return;
  const on = d.on === "1";
  MAN = {busy: true, id, where, msg: null, err: null};
  render(false);
  try {
    const r = await postJSON("api/fleet/manage", {id, on}), j = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(j.error || "HTTP " + r.status);
    const srv = srvById(id);
    if (srv && j.manage) srv.manage = j.manage;
    popClose();
    MAN = {busy: false, id, where, msg: j.msg || (on ? "已接入调度" : "已切为仅监控"), err: null};
    render(false);
    if (ME?.admin) collectNow(true); else poll();
  } catch (e) {
    MAN = {busy: false, id, where, msg: null, err: e.message || String(e)};
    render(false);
  }
}
let FRANGE = ST.get("frange", 24), SER = {}, PROBING = null, PERR = {}, FKEEP = null;   // FKEEP：立即探测的结果，等全局页采集追上前先用它
const diskNotifyAlerts = () => {
  const out = [];
  for (const a of D.disk?.alerts || []) if (a.notify) out.push(a.msg);
  if (D.disk?.error) out.push(D.disk.error);
  return out;
};
function fleetAlerts(mine = true, includeDisk = true) {      // mine=false：首页用，自用主机的掉线、租期那里由主机自己的告警（alertsOf）报，不重复；includeDisk=false：共享盘独立顶层入口分流（#775）
  const F = D.fleet, out = [], now = D.generated;
  if (F) {
    if (F.error) out.push(F.error);
    const q = F.quota || {};
    for (const x of [...F.servers, ...mine && F.mine || []]) {    // 平台页、抽屉也列自用主机的掉线、租期（守护不管它，不会没开成）
      if (x.down) out.push(`${fName(x)}：掉线 ${dur(now - (x.since || x.last))}，${x.down}`);
      if (leaseSoon(x.lease_end)) out.push(`${fName(x)}：${leaseText(x)}（${ts(x.lease_end)} 到期），需在平台续租`);
      if (x.guard?.status === "fail") out.push(`${fName(x)}：保活守护${guardText(x)}`);
    }
    if (q.public_max != null && q.public > q.public_max) out.push(`公用池开了 ${q.public} 台，超过全组上限 ${q.public_max}：可能被警告甚至强制关机`);
    for (const m of fops().platform?.issues || []) out.push(`与平台核对（${ts(fops().platform.t)}）：${m}`);
  }
  if (includeDisk && (F || (LIVE && ME && !ME.admin && D.disk?.df))) {
    out.push(...diskNotifyAlerts());
  }
  return out;
}
// 组内提醒条；租期快到的那一条带「续租」：打开批量续租的抽屉，只勾这一台
const fleetDue = () => [...D.fleet?.servers || [], ...D.fleet?.mine || []].filter(x => leaseSoon(x.lease_end));
// fold：人员、共享盘选项卡上收成一行「⚠ 组内 N 条提醒」，点开看全部（#15：完整的只在「服务器」选项卡顶上，别的选项卡不把正文挤到第一屏以下）；开合记在本机（cardOpen 的 fleetal）
function fleetAlertBox(al, btn = true, fold = false) {      // 详情页上工具栏已有「续租」，提醒条不再放
  if (!al.length) return "";
  const due = fleetDue();
  const rows = al.map(m => { const x = due.find(x => m.startsWith(fName(x)) && m.includes("租期"));
    return `<div>⚠ ${esc(m)}${btn && x && canOps() && !fops().op?.active ? ` <button class="btn mini-btn" data-drw="${esc(DH.renew(x.id))}">续租</button>` : ""}</div>`; }).join("");
  if (!fold) return `<div class="alerts">${rows}</div>`;
  const open = !!ST.get("cardOpen", {}).fleetal;
  const lbl = D.fleet?.scope === "self" ? "资源" : "组内";
  return `<details class="alerts fold fleet-al" data-fold="fleetal" ${open ? "open" : ""}><summary>${icon("chev")}⚠ ${lbl} ${al.length} 条提醒${open ? "" : `<span class="sm mut" style="margin-left:6px">点开看</span>`}</summary>${rows}</details>`;
}
const fcr = c => /^\d{4}-\d\d-\d\d /.test(c || "") ? c.slice(5, 16) : c;     // 平台给的 2026-11-05 10:37:52 → 11-05 10:37，与别处一致
// 分段条：[[值, 颜色, 提示, class]]（统一走 common.js 的 segBar）
const fbar = (parts, total, cls = "thin") => segBar(
  total ? parts.map(p => ({w: 100 * p[0] / total, bg: p[1], tip: p[2], cls: p[3] || ""})) : [],
  {cls: `bar ${cls}`, style: "flex:1"});
// 负载里的进程名（"脚本 · 参数"）：同一脚本只是参数不同的合成「脚本 × 个数」，完整列表放悬停提示
function nameSum(names) {
  const by = new Map();
  for (const n of names) { const k = n.split(" · ")[0]; by.set(k, [...(by.get(k) || []), n]); }
  const txt = [...by].map(([k, v]) => v.length > 1 ? `${k} × ${v.length}` : v[0]).join("、");
  return `<div class="mut" ${names.length > by.size ? tip(names.join("\n")) : ""}>${esc(txt)}</div>`;
}
const KA = "color-mix(in srgb, var(--muted) 45%, transparent)";
// 近 7 天逐小时：上排是这一小时占多数的状态，下排绿色深浅是可共享的比例；卡片态（!big）合并相邻同状态/同透明度段为单张轻量 SVG（#519）
function hourStrip(x, big) {
  if (!x.strip) return "—";
  if (big) {
    const cell = (c, k) => { const t = x.h0 + k * 3600;     // c[2]：这一小时借给了谁（借出的小时不改色，只在悬停里写）
      return `<i style="background:${c ? FSC[c[0]] : "var(--soft)"}" ${tip(`${ts(t)} 起的一小时\n${c ? FSN[c[0]] + (c[1] ? `，可共享 ${Math.round(100 * c[1])}%` : "") + (c[2] ? `\n借给 ${c[2].join("、")}` : "") : "没有数据"}`)}></i>`; };
    return `<div><div class="hs big">${x.strip.map(cell).join("")}</div>
      <div class="hs sh">${x.strip.map(c => `<i style="background:var(--ok);opacity:${c ? c[1] : 0}"></i>`).join("")}</div></div>`;
  }
  const st = x.strip, n = st.length || 168;
  let rects = "";
  for (let i = 0; i < st.length; ) {
    const fill = st[i] ? FSC[st[i][0]] : "var(--soft)";
    let j = i + 1;
    while (j < st.length && (st[j] ? FSC[st[j][0]] : "var(--soft)") === fill) j++;
    rects += `<rect x="${i}" y="0" width="${j - i}" height="7" fill="${fill}"/>`;
    i = j;
  }
  for (let i = 0; i < st.length; ) {
    const op = st[i] && st[i][1] ? Number(st[i][1]) : 0;
    let j = i + 1;
    while (j < st.length && ((st[j] && st[j][1] ? Number(st[j][1]) : 0) === op)) j++;
    if (op > 0) rects += `<rect x="${i}" y="8.2" width="${j - i}" height="1.8" fill="var(--ok)" opacity="${op}"/>`;
    i = j;
  }
  const s7 = x.s7 || {}, f = s7.frac || {};
  const sum = s7.n ? `近 7 天（有数据 ${s7.hours} 小时）：` + Object.keys(FSN).filter(k => f[k]).map(k => `${FSN[k]} ${Math.round(100 * f[k])}%`).join("，")
    + `\n可共享 ${Math.round(100 * s7.share)}%` : "近 7 天还没有数据";
  return `<div ${tip(sum + "\n上排：每小时占多数的状态；下排：可共享的比例")}><svg class="hs-svg" viewBox="0 0 ${n} 10" preserveAspectRatio="none" aria-hidden="true">${rects}</svg></div>`;
}
const fLegend = (extra = "") => `<div class="legend">${Object.keys(FSN).map(k => `<span><span class="dot" style="background:${FSC[k]}"></span>${FSN[k]}</span>`).join("")}${extra}
  <span><span class="dot" style="background:var(--soft);border:1px solid var(--line)"></span>没有数据</span><span><span class="dot" style="background:var(--ok)"></span>下排：可共享（越深越多）</span></div>`;
// 租期：剩多久和到期日
const fpct = v => v == null ? "—" : Math.round(100 * v) + "%";

/* ---------- 卡片墙：按资源池分组，每台一张等高的卡；点卡片从右侧滑出这台的详情（抽屉），卡片本身不展开 ---------- */
const FREE_H = 12;                                    // 连着这么多小时只有保活或空闲：标「闲置」
const fNode = s => String(s || "").split("@").pop();
const srvById = id => D.fleet?.servers.find(s => s.id === id) || D.fleet?.mine.find(s => s.id === id);     // 自用主机也能换人、关机
// 换人（含换给自己、自用主机换给别人）、开机换了 id：旧的从列表去掉、新的登记上（op.conn.sid）。开着旧那台的抽屉跟到新的那台，
// 地址原地换掉、不记历史；不然抽屉停在“已经没有这一台”，要关掉重开（#72）。
// 换地址的唯一例外：它在 render 里调，经 nav 会再走 onRoute → render 重入，所以直接 history.replaceState、改 RHASH
function srvMoved() {
  const d = route().drw, op = fops().op, to = op?.conn?.sid;
  if (d?.k !== "srv" || srvById(d.id) || !(op?.ids || []).includes(d.id) || !to || !srvById(to)) return;
  history.replaceState(history.state, "", DH.srv(to)); RHASH = location.hash;
}
// 池的顺序：专用在前；看板认得的池（核对过、有模板作业）没有服务器也列出来，好在里面开新的
function fPools() {
  const F = D.fleet;
  if (!F) return [];
  const pp = F.quota?.private_pools || [], m = new Map();
  for (const x of [...F.servers, ...F.mine]) if (!m.has(x.pool || "")) m.set(x.pool || "", F.quota ? pp.includes(x.pool) : !x.public);
  for (const [p, v] of Object.entries(fops().pools || {})) if (!m.has(p) && v?.known !== false) m.set(p, !!v.private);
  return [...m].sort((a, b) => b[1] - a[1] || byName(a[0], b[0]));
}
const byName = (a, b) => String(a).localeCompare(String(b), "en", {sensitivity: "base"});
// 公用、专用两类池在看板上开了几台、上限、满没满（唯一判定：池标题「已满」、开新的、分配一台、指标条共用；平台口径另由 fleetops._quota 在开机时核对）
function poolQuota(priv) {
  const q = D.fleet?.quota || {}, n = priv ? q.private : q.public, max = priv ? q.private_max : q.public_max;
  return {n, max, full: max != null && n >= max};
}
const poolMembers = p => [...D.fleet?.servers || [], ...D.fleet?.mine || []].filter(x => (x.pool || "") === p)
  .sort((a, b) => byName(a.holder, b.holder) || byName(a.id, b.id));
const srvOrder = () => fPools().flatMap(([p]) => poolMembers(p)).map(x => x.id);       // 卡片墙上的顺序：抽屉里「上一台、下一台」照它
// 统一主机抽屉「上一台、下一台」顺序唯一实现（#780）：与当前底页视觉卡片顺序一致
function hostOrder() {
  const r = route();
  if (r.kind === "hosts" && r.tab === "custom") return standaloneHosts().map(h => h.id);
  if (r.kind === "hosts" && r.tab === "colab") return (D.hosts || []).filter(h => isEphemeralHost(h) && h.worker_up).map(h => h.id);
  const hs = D.hosts || [];
  const grps = groupHostsByPool(hs);
  return grps.some(g => g.pool) ? grps.flatMap(g => g.hosts.map(h => h.id)) : hs.map(h => h.id);
}
// 人员的顺序：有服务器的在前，再按名字首字母；人员卡与抽屉里的上一个、下一个照它
const peopleOrder = () => { const ppl = fops().people || {}, none = n => !(ppl[n].slots || []).length;
  return Object.keys(ppl).sort((a, b) => none(a) - none(b) || byName(a, b)); };
const myFleetHost = x => x.mine && ME?.fleet_person === x.holder;
const holdCount = n => [...D.fleet?.servers || [], ...D.fleet?.mine || []].filter(x => x.holder === n).length;
// GPU 利用率去掉保活（吃满程度：只有保活时按 0 算，#51），返回 utilText 的结果（v 是数）。自用主机的样本（fleet.from_worker）带各卡 worker 的平均值 busy；
// 组内服务器只有探针此刻的样本（5 秒内每 0.5 秒采一次取平均），按样本的状态（与探针同口径；自用主机的 x.state 是平台操作口径，只跑 CPU 任务也算 job）
function fUtil(x) {
  const a = x.sample || {}, gs = a.gpus || [], b = gs.some(g => g.busy) ? utilAvg(gs.map(g => g.busy), gs.map(g => g.util)) : null;
  if (b) return utilText(b);
  return utilText(a.util == null ? null : a.state === "keepalive" ? {now: 0, ka: a.util, how: FLEET_HOW} : {now: a.util_real ?? a.util, how: FLEET_HOW});
}
const FLEET_HOW = "探针此刻的样本：5 秒内每 0.5 秒采一次取平均；只有保活时按 0 算";
// 组内页一张卡的利用率（小方块、抽屉悬停）：自用主机取 worker 的平均值，组内服务器取探针此刻的样本（按整台的状态认只有保活）
const fCardU = (g, st) => utilText(g.busy || (g.util == null ? null : st === "keepalive" ? {now: 0, ka: g.util, how: FLEET_HOW} : {now: g.util, how: FLEET_HOW}));
// 每张卡一排小方块（渲染统一走 common.js 的 gpuTiles）：一块一张 GPU，填充高度是利用率（自用主机是 worker 的近 10 分钟平均，组内服务器是探针此刻的样本）；只有保活时是灰的、高度是保活顶出来的
function fleetGpuTiles(gs, st) {
  if (!gs?.length) return "";
  return gpuTiles(gs.map((g, k) => {
    const U = fCardU(g, st), ka = g.busy ? g.busy.ka != null : st === "keepalive";
    const h = Math.min(100, (ka ? g.busy?.ka ?? g.util : U.v) || 0);
    return {
      h,
      bg: ka ? KA : FSC[st] || "var(--muted)",
      tip: `GPU ${g.i ?? g.index ?? k}${g.name ? "：" + g.name : ""}\n利用率 ${U.big}（${U.span}）· 显存 ${mb2g(g.used)} / ${mb2g(g.total)} GiB${ka ? "\n只有保活在跑" : ""}`,
    };
  }));
}
// 服务器上的操作按钮：放在这台的抽屉里，这台能做什么就给什么（抽屉的节两边一样，差别只在这里）。
// 组内服务器：立即探测、借来用、开保活、续租、换人、开机、关机；借用中保留立即探测与在线时的续租（换人、换节点、关机、开保活仍隐藏，借用按钮在「借用」里）。
// 自用主机：没有探针（每轮采集读 worker 状态）、保活由 worker 管，只有续租（主机页概况条上的同一组 renewBtns：预备续租 / 取消预备 / 恢复放行 + 续租）、
// 换人、关机；能不能动看 x.state（平台操作口径，与 fleetops._probe_mine 同一个），红框、勾选都在 goRenew、offAsk、wizForm 里。
// 借来用、续租、关机点了先在按钮旁弹出确认；换人、开机步骤多，是抽屉里的向导
const poolSpecs = p => fops().pools?.[p]?.specs || [];
const specName = (p, id) => poolSpecs(p).find(s => s.specificationId === id)?.specificationName || id || "";
function srvBtns(x) {
  if (!canOps()) return opsNote();
  const dis = fops().op?.active ? "disabled" : "", specs = poolSpecs(x.pool);
  const swap = `<button class="btn" data-fop="wiz" data-kind="swap" data-id="${esc(x.id)}" ${dis} ${tip(x.mine ? "停掉这台的作业后立刻开新的：同一个池、沿用端口（可选换规格）；旧自用主机标成已归还\nworker 有任务在跑时不让换，先在主机页暂停队列" : "停掉这台的作业后立刻给别人开（也可以换给自己、可选换规格）：同一个池、沿用端口，空档只有十几秒，这台不会被别人占走")}>${icon("users")}换人</button>`;
  const move = specs.length === 1 ? "" : `<button class="btn" data-fop="wiz" data-kind="move" data-id="${esc(x.id)}" ${dis || !specs.length ? "disabled" : ""} ${tip(!specs.length ? poolEmptyText(fops().pools_t) : x.mine ? "同人同池停旧后立刻按新规格（物理节点）开新的，旧自用主机标成已归还\nworker 有任务在跑时不让换，先在主机页暂停队列" : "同人同池停旧后立刻按新规格（物理节点）开新的，空档十几秒；新节点重新登记并给出新连接命令")}>${icon("server")}换节点</button>`;
  const off = `<span class="vsep"></span>` + opPop("off", x, `<button class="btn danger" data-fop="offpick" data-id="${esc(x.id)}" ${dis} ${tip(x.mine ? "在平台上停掉你这台的作业，自用主机标成已归还（看板不再连它）。点了先出确认" : "在平台上停掉这台的作业，并从清单删掉这台的登记（开机参数、事件与用量留着；要用就在池里「+ 开新的」）。点了先出确认")}>${icon("power")}关机</button>`,
    () => offAsk(x), () => offGo(x));
  if (x.mine) { const h = D.hosts.find(e => e.id === x.id); return (h ? renewBtns(h) : "") + (x.state === "down" ? "" : swap + move) + off; }
  const probe = `<button class="btn" data-probe="${esc(x.id)}" ${PROBING ? "disabled" : ""} ${tip("立即只读探一次（一条 ssh，约 10 秒）")}>${icon("renew")}${PROBING === x.id ? "探测中…" : "立即探测"}</button>`;
  if (borrowOf(x)) return probe + (x.state !== "down" ? goRenew(x) + skipRenewBtn(x) : "") + skipRecoverBtn(x);
  return probe + [x.reserve ? borrowPop(x, `<button class="btn" data-fop="bpick" data-id="${esc(x.id)}" ${dis} ${tip(`和 ${x.holder} 说好后借来给自己的项目跑：拉起 worker，不动平台；${x.using ? `${x.holder} 在轻用（${x.using}），给这人留出余量；` : ""}到约定时间不再放新任务，跑完自动还回去、开保活`)}>${icon("users")}借来用</button>`) : "",
    x.state === "idle" || /主机密钥/.test(x.error || "") ? `<button class="btn" data-fop="ka" data-id="${esc(x.id)}" ${dis} ${tip(`ssh 上去开保活，已在跑就不重开，不碰平台。\n先探一次，在跑实验就不开；开后盯 ${fops().guard?.watch_min ?? 5} 分钟，有实验或这人自己的保活上来就让出。\n主机密钥变了的先清掉旧密钥`)}>${icon("zap")}开保活</button>` : "",
    x.state !== "down" ? goRenew(x) + skipRenewBtn(x) : "",
    skipRecoverBtn(x),
    x.state !== "down" ? swap : "",
    x.state !== "down" ? move : "",
    off].join("");
}
// 卡片上一行「在跑什么」：自用主机列顶层的 work（平台操作口径：worker 的任务，含只用 CPU 的，加 labmon 之外的进程），组内服务器列探到的各组负载
const fWhat = x => { const a = x.sample || {}, work = (x.work || a.work || []).filter(w => w.kind !== "keepalive");
  return !x.state ? `<span class="mut">还没探到</span>`
    : x.state === "down" ? `<span style="color:var(--bad)">${esc(x.down)}</span>`
    : work.length ? work.slice(0, 2).map(w => `<span ${tip([w.label, ...(w.names || [])].join("\n"))}>${w.kind === "unknown" ? "？" : ""}${w.owner && w.owner !== x.holder ? `<b>${esc(w.owner)}</b> 的 ` : ""}${esc(w.label)}</span>`).join("、") + (work.length > 2 ? ` 等 ${work.length} 组` : "")
    : !x.sample ? `<span class="mut">${esc(x.error || "还没探到")}</span>`
    : (a.work || []).length ? `<span class="mut">只有${x.guard?.status === "ours" ? esc(x.guard.by || "看板") + "开的" : " GPU "}保活</span>` : `<span class="mut">没有 GPU 进程</span>`; };
const opName = k => fops().names?.[k] || k;           // 平台操作的中文名（fleetops.OP_NAMES）
const fBusy = x => { const op = fops().op; return op?.active && (op.ids || []).includes(x.id) ? `<span class="badge b-warn">${esc(opName(op.kind))}中…</span>` : ""; };
// 保活守护（fleet.guard_state）：这一台现在怎样。卡片的盾牌、抽屉、设置页、提醒条的文字都取它
const GDWHY = {job: "在跑实验", keepalive: "这人自己开着保活", unknown: "GPU 上有未识别的进程"};
// GPU 现在的情况（设置页里没开守护的那几行只写这个）
const gdSit = x => GDWHY[x.state] || (x.guard?.since ? `GPU 连着空了 ${dur(D.generated - x.guard.since)}` : "GPU 刚空下来");
// 守护只在探完一台时动手：t 之后（含 t）的第一次探测约在几点。每台按 interval 轮着探，已经过点的算现在
const probeAt = (x, t) => { const iv = D.fleet?.interval || 600, l = x.last || D.generated; return Math.max(D.generated, l + Math.max(1, Math.ceil((t - l) / iv)) * iv); };
function guardText(x) {
  const g = x.guard || {}, now = D.generated;
  if (g.status === "ours") return `${g.by || "看板"}开的保活在跑（${tsHM(g.t)} 开）` + (now < g.until ? `，盯到 ${tsHM(g.until)}：有实验或这人自己的保活上来就让出` : "：探测见到别的负载就让出");
  if (g.status === "wait") return g.act ? `${gdSit(x)}，下次探测（约 ${tsHM(probeAt(x, now))}）就开保活` : `${gdSit(x)}，约 ${tsHM(probeAt(x, g.at))} 开保活`;
  if (g.status === "fail") return g.at ? `没开成：${g.fail.msg}；约 ${tsHM(probeAt(x, g.at))} 再试` : g.fail.msg;
  if (g.status === "busy") return g.why ? `${g.why}，先不动` : x.state === "idle" ? "GPU 刚空下来，开始计时" : `${gdSit(x)}，不用开`;
  if (g.status === "off") return "没开守护";
  if (g.status === "borrowed") return "借来在用：保活由 worker 停启，守护不管；还了以后开保活";
  if (g.status === "worker") return "保活由 worker 停启（要卡时停、空闲时开），守护不管";
  return "掉线或还没探到，恢复后再看";
}
// 盾牌：看板开的保活在跑，或守护开着；计时中按空了多久从下往上填
function gdIcon(x) {
  const g = x.guard;
  if (!g || !(g.status === "ours" || g.on && g.status !== "borrowed")) return "";
  const p = g.status === "wait" ? Math.max(.1, Math.min(1, (D.generated - g.since) / (g.at - g.since))) : g.status === "ours" ? 1 : 0;
  return `<span class="gd ${g.status}" ${tip("保活守护：" + guardText(x))}>${icon(g.status === "ours" ? "shieldck" : "shield")}${p ? `<span class="lv" style="--p:${p.toFixed(2)}">${icon("shield")}</span>` : ""}</span>`;
}
function fleetCard(x) {
  const now = D.generated, op = fops().op, d = route().drw, a = x.sample || {}, tags = [];
  const gs = a.gpus || [], vr = [a.vram_real, a.vram_total];
  const selfView = D.fleet?.scope === "self";
  if (x.mine) { tags.push(`<span class="chip" ${tip("worker 管任务与保活；续租、换人、关机在这台的详情里，任务与队列在主机页")}>${myFleetHost(x) ? "我的自用主机" : "自用"}</span>`); }
  else if (borrowOf(x)) {
    tags.push(hostTags({id: x.id, borrow: hostBorrow(x), caps: {tenancy: "borrowed"}}, {only: ["tenancy"], now, borrowDetail: !selfView, borrowSelf: selfView}));
  }
  else {
    const mb = manageBadge(x);
    if (mb) tags.push(mb);
    if (fShare(x)) tags.push(fShare(x));
    if (x.idle_h >= FREE_H) tags.push(`<span class="badge b-ok" ${tip(selfView ? `最近连着 ${x.idle_h} 小时只有保活或空闲` : `最近连着 ${x.idle_h} 小时只有保活或空闲：可以问问 ${x.holder} 还用不用，不用就换给别人`)}>闲置 · ${x.idle_h >= 48 ? Math.floor(x.idle_h / 24) + " 天" : x.idle_h + " 小时"}</span>`);
    if (x.error && !x.down) tags.push(`<span class="sm" style="color:var(--warn)" ${tip(x.error)}>上次没连上</span>`);
    if (!selfView && !fops().boot?.[x.id]?.has_clone) tags.push(`<span class="sm" style="color:var(--warn)" ${tip("还没存平台克隆出的整份配置：开机、换人要用它。点「与平台核对」补存")}>开机参数不全</span>`);
  }
  if (x.lw?.risk) tags.push(heatTag(lwHeat(x.lw)));
  const skb = skipBadge(x);
  if (skb) tags.push(skb);
  const srb = skipRecoverBadge(x);
  if (srb) tags.push(srb);
  const lease = !x.lease_end ? "" : `<span ${tip(`${ts(x.lease_end)} 到期`)}>${leaseHtml(x.lease_end, "租期")}</span>`;
  const arBlk = autoRenewBlockText(x);
  const U = fUtil(x), nh = holdCount(x.holder), h = DH.srv(x.id);
  const num = `<div class="fc-gpu">${fleetGpuTiles(gs, x.state)}
      <div class="fc-num" ${tip(U.tip)}><b>${U.big}</b><span class="sm mut">GPU${U.ka || U.span ? " · " + esc(U.ka || U.span) : ""}</span></div>
      <div class="fc-num"><b>${vr[1] ? `${mb2g(vr[0])}<small> / ${mb2g(vr[1])} GiB</small>` : "—"}</b><span class="sm mut">显存（去掉保活）</span></div></div>`;
  return `<div class="fc${d?.k === "srv" && d.id === x.id ? " sel" : ""}" id="fc-${esc(x.id)}" data-drw="${esc(h)}" tabindex="0" role="button" aria-label="${esc(x.holder)}（${esc(x.id)}）的详情">
    <div class="fc-hd">${pfav(x.holder, `<span class="cdot" style="background:${fDot(x)}"></span>`)}
      <div class="fc-t"><span class="fc-n"><b>${esc(x.holder)}</b>${gdIcon(x)}</span><span class="sm mut fc-sub"><span class="fc-ad">${esc(fNode(x.ssh))}:${esc(x.port)}</span><span class="fc-more">${x.job && x.job !== x.holder ? ` · 作业 ${esc(x.job)}` : ""}${nh > 1 ? ` · <span ${tip(`${x.holder} 现在共占 ${nh} 台`)}>共 ${nh} 台</span>` : ""}</span></span></div>
      <div class="fc-st">${fBusy(x) || fBadge(x)}</div>${icon("chev")}</div>
    ${num}<div class="fc-what sm">${fWhat(x)}</div>
    ${arBlk ? `<div class="fc-ar sm" ${tip(arBlk)}>${esc(arBlk)}</div>` : ""}
    <div class="fc-hs">${hourStrip(x, false)}</div>
    <div class="fc-ft sm">${lease}${tags.join("")}</div></div>`;
}
function poolGroup([p, priv]) {
  const info = fops().pools?.[p] || {}, op = fops().op, {n, max, full} = poolQuota(priv);
  const specs = info.specs || [], sp = specs.find(x => x.specificationId === info.spec);
  const spText = specs.length > 1 ? `<span ${tip(`${ts(fops().pools_t)} 查询`)}>各规格空：${specs.map(s => `${esc(s.specificationName || s.specificationId)} ${esc(s.quantityAvailable)}/${esc(s.specificationAmount)}`).join(" · ")}</span>`
    : sp ? `<span ${tip(`${ts(fops().pools_t)} 查询`)}>平台上这种规格空 ${esc(sp.quantityAvailable)} / ${esc(sp.specificationAmount)}</span>`
    : fops().pools_t ? `<span ${tip(`${ts(fops().pools_t)} 查询`)}>暂无可用（可能已满）</span>` : "";
  const head = [(info.nodes || []).length ? `节点 ${esc(info.nodes.map(fNode).join("、"))}` : "", max != null ? `${priv ? "专用" : "公用"}池已开 ${n} / ${max} 台${priv ? "" : "（全组）"}${full ? `<span class="badge b-mute" style="margin-left:6px" ${tip("到上限了：要给别人用，在一台上点「换人」，或先关掉一台")}>已满</span>` : ""}` : "",
    spText].filter(Boolean).join(" · ");
  const add = !p || full || !canOps() ? "" : `<button class="fc add" data-fop="wiz" data-kind="open" data-pool="${esc(p)}" ${info.ref && !op?.active ? "" : "disabled"} ${info.ref ? "" : tip("这个池还没有模板作业：先与平台核对")}>
        <span class="plus">+</span><b>开新的</b><span class="sm mut">${max == null ? "没写上限" : `还能开 ${max - n} 台`}；端口自动挑</span></button>`;
  return `<div class="pg"><div class="pg-hd"><b>${esc(p || "没写资源池")}</b><span class="chip">${priv ? "专用" : "公用"}</span><span class="sm mut">${head}</span></div>
    <div class="fwall">${poolMembers(p).map(fleetCard).join("")}${add}</div></div>`;
}
// 独立主机元数据缓存（LIVE 下按需读 GET /api/hosts 补齐管理员可见的 users 与连接配置，供 hostDrawer「细节」与编辑抽屉使用）
const standaloneHosts = () => (D.hosts || []).filter(isLocalDiskHost);
const STANDALONE_META = {byId: {}, at: 0, load: false, err: null};
const STANDALONE_META_TTL_MS = 60000;
let SWK_MSG = null, SWK_ERR = null, SWK_T = 0;
function standaloneLeave(r) {
  const keepMeta = r.drw?.k === "host" || (r.kind === "hosts" && r.tab === "custom");
  if (!keepMeta) STANDALONE_META.at = 0;
  const keepPop = r.kind === "home" || r.kind === "host" || r.kind === "hosts" || r.drw?.k === "host";
  if (!keepPop && POP?.k === "swk-stop") popClose();
}
function standaloneMetaNeed() {
  const stale = !STANDALONE_META.at || (Date.now() - STANDALONE_META.at >= STANDALONE_META_TTL_MS);
  if (LIVE && ME && !STANDALONE_META.load && stale) standaloneLoad();
}
async function standaloneLoad() {
  if (STANDALONE_META.load || !LIVE || !ME) return;
  STANDALONE_META.load = true;
  STANDALONE_META.at = Date.now();
  let unchanged = false;
  try {
    const res = await etagFetch("api/hosts", "api/hosts", {retry: true});
    if (res.notModified) {
      unchanged = true;
      STANDALONE_META.err = null;
    } else {
      const byId = {};
      for (const h of res.body?.hosts || []) if (h?.id && h.standalone && !h.returned) byId[h.id] = h;
      STANDALONE_META.byId = byId;
      STANDALONE_META.err = null;
    }
  } catch (e) { STANDALONE_META.err = e.message || String(e); }
  STANDALONE_META.load = false;
  if (!unchanged) render(false);
}
// 独立主机 worker 启停（#448、#483、#481）：启动直接复用 storage.js 的唯一 workerStartBtn；停止严格排除他人个人主机
const canStopStandaloneWorker = h => !!(h && h.standalone && h.worker_up && LIVE && ME && !isOtherPersonalStandalone(h) && (ME.admin || canCtrlOwnExtWorker(h)));
function standaloneWkBtn(h) {
  if (!LIVE || !ME) return "";
  if (!h.worker_up) return workerStartBtn(h);
  if (!canStopStandaloneWorker(h)) return "";
  const open = popIs("swk-stop", h.id);
  const btn = `<button type="button" class="btn mini-btn danger" data-swk="open-stop" data-id="${esc(h.id)}" aria-haspopup="dialog" aria-expanded="${open}">停止 worker</button>`;
  const body = !open ? "" : `<b>停止 ${esc(h.label || h.id)} 的 worker？</b><div class="rn-note">将向该主机发送 <code>worker stop</code>，停止后不再自动拉起，运行中任务不受影响。</div>${POP?.err ? `<div class="rn-err">${esc(POP.err)}</div>` : ""}`;
  const go = `<button type="button" class="btn pri dz" data-swk="go-stop" data-id="${esc(h.id)}" ${POP?.busy ? "disabled" : ""}>${POP?.busy ? "执行中…" : "确认停止"}</button>`;
  return popConfirm(btn, open, body, go, true);
}
async function standaloneWkAct(act, id) {
  const h = standaloneHosts().find(x => x.id === id);
  if (!h || !canStopStandaloneWorker(h)) return;
  if (act === "open-stop") {
    popToggle("swk-stop", id, {busy: false, err: null});
    SWK_ERR = null;
    return render(false);
  }
  if (act === "go-stop" && popIs("swk-stop", id) && !POP.busy) {
    const pop = POP;
    pop.busy = true; pop.err = null; render(false);
    try {
      const r = await postJSON("api/worker/stop", {host: id});
      const j = await r.json().catch(() => ({}));
      if (!r.ok || (j.rc != null && j.rc !== 0)) throw new Error(j.error || j.out || "HTTP " + r.status);
      if (POP === pop) popClose();
      SWK_ERR = null;
      SWK_MSG = {id, m: j.msg || "已停止 worker"};
      clearTimeout(SWK_T);
      SWK_T = setTimeout(() => { SWK_MSG = null; render(false); }, 15000);
      render(false);
      collectNow(true);
    } catch (e) {
      if (POP === pop) { pop.busy = false; pop.err = e.message || String(e); }
      else SWK_ERR = {id, m: e.message || String(e)};
      render(false);
    }
  }
}
function standaloneQuotaTags(h, meta) {
  const src = {...h, ...(meta || {})}, tags = [];
  if (src.cpu_quota != null) tags.push(`CPU ≤ ${src.cpu_quota} 核`);
  if (src.mem_quota_gb != null) tags.push(`内存 ≤ ${src.mem_quota_gb} GiB`);
  if (src.vram_quota_gb != null) tags.push(`单卡显存 ≤ ${src.vram_quota_gb} GiB`);
  if (src.mps_vram_gb != null) tags.push(`MPS ≤ ${src.mps_vram_gb} GiB`);
  tags.push(src.allow_shared_gpu ? "外部占卡时共享放行" : "外部占卡暂停放行");
  return tags;
}
function standaloneFeedback(h) {
  return (SWK_MSG?.id === h.id ? `<div class="rn-state">${esc(SWK_MSG.m)}</div>` : "")
    + (WSTART_MSG?.host === h.id ? `<div class="rn-state">${esc(WSTART_MSG.m)}</div>` : "")
    + (SWK_ERR?.id === h.id ? `<div class="rn-err">${esc(SWK_ERR.m)}</div>` : "")
    + (WSTART_ERR?.host === h.id ? `<div class="rn-err">${esc(WSTART_ERR.m)}</div>` : "");
}
function colabTab() {
  if (LIVE && ME && !ACC.at.me) accLoad("me");
  const M = ACC.me || ME || (D.my_colab ? {colab: D.my_colab, admin: true, own: []} : null);
  if (!M) {
    return `<section class="card"><div class="chd wrap"><b>我的 Colab</b>${helpTip("colab_cu")}<span class="sm mut">仅本人可见</span></div>${hostsEmptyState("个人 Colab 仅在看板服务模式下可用", "经 labmon serve 登录后，可在此查看个人 CU 额度、Google Drive 空间与在线实例。")}</section>`;
  }
  const C = M.colab || {}, now = D.generated || Date.now() / 1000;
  const liveN = (D.hosts || []).filter(h => isEphemeralHost(h) && h.worker_up).length;
  const exp = colabExpireFor(C, now);
  const st = colabSyncStale(C);
  const dm = colabDriveMetrics(C.drive);
  const sum = summaryStrip([
    {k: "CU 余额", v: C.balance != null ? `${C.balance} CU` : "未同步",
      tip: st ? st.tip : (C.updated ? `最近同步 ${ts(C.updated)}` : "运行 labmon colab sync 同步余额"),
      warn: !!st || (C.balance != null && C.balance < 15)},
    {k: "在线实例", v: `${liveN} 台`, tip: "当前连入看板的本人 Colab 临时实例"},
    exp ? {k: "额度到期", v: esc(exp.text), tip: exp.tip || "", bad: exp.level === "bad", warn: exp.level === "warn"} : null,
    dm ? {k: "Google Drive 剩", v: `${dm.fmtGb(dm.free)} GiB`, tip: `已用 ${dm.usedPct}%`, bad: dm.usedPct >= 95, warn: dm.high && dm.usedPct < 95} : null,
  ]);
  return `${sum}<div class="colab-page">${ACC.loadError.me ? `<div class="rn-err">${esc(ACC.loadError.me)}</div>` : ""}${myColabBody(M, "colab-page", {page: true})}</div>`;
}
// 抽屉「现在」资源条单行（srvDrawer 与 hostDrawer 共用，唯一实现）
const resBarRow = (l, bar, v, spk = "", lt = "") => `<span class="l" ${lt ? tip(lt) : ""}>${l}</span>${bar}<span class="v">${v}</span><div class="spk">${spk}</div>`;

// SCM 主机「现在」资源条与 24h/7d 迷你折线图区块（srvDrawer 与 hostDrawer 共用，唯一实现）
function srvNowSec(x) {
  const id = x.id, now = D.generated, a = x.sample || {}, F = D.fleet || {}, sh = F.share || {};
  if (LIVE && (!SER[id] || (!SER[id].busy && Date.now() - SER[id].at > 120000))) setTimeout(() => loadSer(id));
  const rows = (SER[id]?.rows || []).filter(r => r.t >= now - FRANGE * 3600), grp = "f:" + id, t0 = now - FRANGE * 3600, gap = (F.interval || 600) * 2.5;
  SPKG[grp] = {t0, t1: now, at: t => { const r = nearest(rows, t); return r ? `${ts(r.t)} ${FSN[r.st] || ""}${r.sh ? "，可共享" : ""}` + (r.vt != null ? `\n显存 实际 ${mb2g(r.vr)} / ${mb2g(r.vt)} GiB（含保活 ${mb2g(r.v)}）` : "")
    + (r.u != null ? `\n利用率 ${Math.round(r.u)}%（实际 ${Math.round(r.ur)}%）` : "") + (r.cr != null ? `\nCPU 实际 ${g1(r.cr)} / ${g1(r.cq)} 核` : "") + (r.mr != null ? `\n内存 实际 ${g1(r.mr)} / ${g1(r.ml)} GiB` : "") : ""; }};
  const sp = (f, opt = {}) => rows.length > 1 ? spark(grp, t0, now, rows.map(r => [r.t, f(r)]), {gap, ...opt}) : `<span class="sm mut">${SER[id]?.err ? "曲线取不到" : "数据还不够"}</span>`;
  let r = "";
  if (a.vram_total) {
    const U = fUtil(x), kaB = a.state === "keepalive" ? a.util : 0;
    r += resBarRow("利用率", fbar([[U.v, "var(--accent)", "实际"], [kaB, KA, "保活", "hatch"]], 100, "big"),
      `${U.big}${U.sub ? `<span class="mut">${esc(U.sub)}</span>` : ""}`, sp(r => r.ur, {ref: sh.util}), U.tip + "\n小曲线是每次探测的实际利用率");
    r += resBarRow("显存", fbar([[a.vram_real, "var(--accent)", `实际 ${mb2g(a.vram_real)} GiB`], [a.vram_ka, KA, `保活 ${mb2g(a.vram_ka)} GiB`, "hatch"], [a.vram - a.vram_real - a.vram_ka, "var(--muted)", "其他（容器里找不到的进程）", "hatch"]], a.vram_total, "big"),
      `${mb2g(a.vram_real)} / ${mb2g(a.vram_total)} GiB<span class="mut">含保活 ${mb2g(a.vram)}</span>`, sp(r => r.vt ? 100 * r.vr / r.vt : null, {ref: sh.vram != null ? 100 * sh.vram : undefined}),
      (a.gpus || []).map(g => `GPU ${g.i}：${g.name}，${mb2g(g.used)} / ${mb2g(g.total)} GiB，利用率 ${fCardU(g, a.state).big}`).join("\n") + `\n曲线是实际显存；红虚线是可共享阈值`);
  }
  if (a.cpu_quota && a.cpu != null) r += resBarRow("CPU", fbar([[a.cpu_real, "var(--accent)", `实际 ${g1(a.cpu_real)} 核`], [a.cpu - a.cpu_real, KA, "保活", "hatch"]], a.cpu_quota, "big"),
    `${g1(a.cpu_real)} / ${g1(a.cpu_quota)} 核`, sp(r => r.cq ? 100 * r.cr / r.cq : null, {ref: sh.cpu != null ? 100 * sh.cpu : undefined}), `容器配额 ${g1(a.cpu_quota)} 核（nproc 显示的 ${a.nproc} 是宿主机的）`);
  if (a.mem) r += resBarRow("内存", fbar([[a.mem_real, "var(--accent)", `实际 ${g1(a.mem_real)} GiB`], [a.mem.used - a.mem_real, KA, "保活", "hatch"]], a.mem.limit, "big"),
    `${g1(a.mem_real)} / ${g1(a.mem.limit)} GiB`, sp(r => r.ml ? 100 * r.mr / r.ml : null, {ref: sh.mem != null ? 100 * sh.mem : undefined}),
    "工作集 = 用量 − 不活跃页缓存" + (a.mem_ka == null ? "；含保活（worker 状态里没有保活进程树单独的量），CPU 也一样" : "，再减去保活进程树的 PSS"));
  const L = x.lw, hm = x.mine && D.hosts.find(e => e.id === x.id);
  if (L) r += resBarRow("本地盘", lwBar(L, hm?.status?.storage?.local), lwVal(L), heatTag(lwHeat(L)) || "续租会清空", LW_TIP);
  return dSec("现在", r ? `<div class="rs">${r}</div>` : `<div class="empty">${x.error ? esc(x.error) : "还没探到。"}</div>`, `<span class="sm mut">深色是实际用量（去掉保活），斜纹是保活；本地盘的斜纹是 labmon 之外写的</span><span class="sp"></span>
    <span class="seg">${[[24, "24 小时"], [168, "7 天"]].map(([v, l]) => `<button data-frange="${v}" class="${v === FRANGE ? "on" : ""}">${l}</button>`).join("")}</span>`);
}

// SCM 主机「在跑什么」进程卡片区块（srvDrawer 与 hostDrawer 共用，唯一实现）
function srvWorkSec(x, {allowKaMark = true} = {}) {
  const a = x.sample || {}, ws = a.work || [];
  const kaPop = w => {
    if (!allowKaMark || !canOps() || w.kind !== "job" || !w.pid) return "";
    const key = `${x.id}:${w.pid}`, open = popIs("kamark", key), kw = w.ka_word || w.label || "";
    const btn = `<button class="btn mini-btn" data-fop="kamark" data-id="${esc(x.id)}" data-name="${w.pid}" aria-haspopup="dialog" aria-expanded="${open}" ${tip("把该负载的脚本加入保活匹配规则，以后命令行含该关键字的 GPU 进程都算保活")}>这是保活</button>`;
    const body = !open ? "" : `<b>将「${esc(w.label)}」标记为保活？</b>
      <div class="rn-note">将把匹配关键字 <code>${esc(kw)}</code> 写入保活规则，之后命令行含该关键字的 GPU 进程都将认作保活，并立即重新探测这台服务器。</div>
      ${POP?.err ? `<div class="rn-err">${esc(POP.err)}</div>` : ""}`;
    const go = `<button class="btn pri" data-fop="kamarkgo" data-id="${esc(x.id)}" data-name="${w.pid}" ${POP?.busy ? "disabled" : ""}>${POP?.busy ? "保存中…" : "确认标记"}</button>`;
    return `<span class="sp"></span>` + popConfirm(btn, open, body, go);
  };
  return dSec("在跑什么", (ws.length ? `<div class="dws">${ws.map(w => `<div class="dw"><div class="row"><span class="badge ${FSB[w.kind]}">${FSN[w.kind]}</span><b>${esc(w.label)}</b>${w.rule ? `<span class="sm mut" ${tip("命中规则 " + w.rule)}>规则</span>` : ""}
      ${w.owner ? `<span class="sm mut" ${tip("按工作目录与命令行里的共享盘路径归人（与「共享盘」同一张归属表）；对不上就算这台的使用人")}>${esc(w.owner)} 的</span>` : ""}
      ${kaPop(w)}</div>
      ${(w.names || []).filter(n => n !== w.label).length ? nameSum(w.names.filter(n => n !== w.label)) : ""}
      <div class="sm mut">显存 ${mb2g(w.mb)} GiB · ${w.n} 个 GPU 进程${w.etime != null ? ` · 已运行 ${dur(w.etime)}` : ""}</div>
      ${w.cwd ? `<div class="sm"><code>${esc(w.cwd)}</code></div>` : ""}${(w.chain || []).length ? `<details><summary class="sm">父进程链</summary><pre>${esc(w.chain.join("\n"))}</pre></details>` : ""}</div>`).join("")}</div>`
    : `<div class="empty">${a.work ? "GPU 上没有进程。" : x.error ? esc(x.error) : "还没探到。"}</div>`)
    + (a.vscode || a.terms ? `<div class="sm mut" style="margin-top:6px">${[a.vscode ? "有 VS Code 远程连着" : "", a.terms ? `${a.terms} 个 ssh 终端` : ""].filter(Boolean).join("，")}（说明有人在用，但不算 GPU 负载）</div>` : ""));
}

// 通用主机「现在」资源条与 6h/24h 曲线区块（复刻 srvNowSec 的 .rs + fbar + spark 视觉组件，复用 ensureHostSeries 按需 ETag 懒加载）
function hostNowSec(h) {
  const c = hostCaps(h), isEph = c.source === "ephemeral", isLoc = c.home?.[0] === "local";
  const hasInfo = !!h.status?.info, info = h.status?.info || {}, gs = info.gpus || [];
  const cpuTot = info.cpu_quota || info.nproc || 0, mem = info.mem;
  const now = D.generated || Date.now() / 1000, t0 = now - RANGE * 3600;
  const lazySer = hasInfo && !Array.isArray(h.series) && !!h.series_omitted && LIVE;
  if (lazySer) ensureHostSeries(h.id);
  const hser = HSER[h.id], serRows = Array.isArray(h.series) ? h.series : (hser?.rows || []);
  const hasSerCap = hasInfo && (Array.isArray(h.series) || !!h.series_omitted);
  const serLoading = lazySer && hser?.rows == null && !hser?.err, serErr = lazySer && hser?.rows == null && !!hser?.err;
  const rows = serRows.filter(x => x.t >= t0), grp = "hd:" + h.id;
  if (rows.length > 1) {
    SPKG[grp] = {t0, t1: now, at: t => {
      const r = nearest(rows, t);
      return r ? `${ts(r.t)}\n内存 ${g1(r.mem)} / ${g1(r.lim)} GiB${r.anon != null ? `（收不回的 ${g1(r.anon)}）` : ""}`
        + (r.gpu || []).map((g, k) => `\nGPU ${gs[k]?.i ?? k} 显存 ${mb2g(g[0])} / ${mb2g(g[1])} GiB · 近 10 分钟利用率 ${pctText(g[3])}`).join("")
        + (r.cpu != null ? `\nCPU ${g1(r.cpu)} 核${r.thr ? `，限流 ${g1(r.thr)}%` : ""}` : "") : "";
    }};
  }
  const sp = (f, opt = {}, fb = "") => rows.length > 1 ? spark(grp, t0, now, rows.map(x => [x.t, f(x)]), opt)
    : serLoading ? `<span class="sm mut">曲线加载中…</span>` : serErr ? `<span class="sm mut">曲线取不到</span>` : fb || `<span class="sm mut">数据还不够</span>`;
  let r = "";
  if (gs.length) {
    const allMps = gs.every(g => g.backend === "mps");
    const vUsed = gs.reduce((a, g) => a + (g.used || 0), 0);
    const vTot = gs.reduce((a, g) => a + (g.total || 0), 0);
    const anyUnacct = gs.some(g => unacctPaused(h, g));
    const nm0 = gs[0].name ? gs[0].name.replace(/^NVIDIA |^Tesla /, "") : "GPU";
    const nmHtml = `<b>${esc(nm0)}</b>${gs.length > 1 ? ` ×${gs.length}` : ""}`;
    const gpuTip = gs.map(g => {
      const mps = g.backend === "mps";
      const u = mps ? null : utilText(gpuBusy(h, g.i), g.util);
      const nm = g.name ? g.name.replace(/^NVIDIA |^Tesla /, "") : `GPU ${g.i}`;
      return `GPU ${g.i}：${nm}，显存 ${mb2g(g.used)} / ${mb2g(g.total)} GiB${u ? `，利用率 ${u.big}` : "，统一内存"}${unacctPaused(h, g) ? "（外部占卡暂停放行）" : ""}`;
    }).join("\n");
    if (!allMps) {
      const avg = utilAvg(gs.map(g => gpuBusy(h, g.i)), gs.map(g => g.util));
      const u = utilText(avg);
      const uNum = Math.max(0, Math.min(100, u.v != null ? u.v : (gs.reduce((a, g) => a + (g.util || 0), 0) / gs.length)));
      const uSpk = hasSerCap ? sp(x => {
        const vs = (x.gpu || []).map(g => g?.[3]).filter(v => v != null);
        return vs.length ? vs.reduce((a, b) => a + b, 0) / vs.length : null;
      }, {}, nmHtml) : nmHtml;
      r += resBarRow("利用率", fbar([[uNum, "var(--accent)", `利用率 ${u.big}`]], 100, "big"),
        `${esc(u.big)}${u.sub ? `<span class="mut">${esc(u.sub)}</span>` : ""}`, uSpk, u.tip + "\n" + gpuTip);
    }
    const extN = (h.status?.external || []).length;
    const vFb = allMps ? nmHtml : `${gs.length} 卡${extN ? ` · 外部 ${extN}` : ""}${anyUnacct ? ` · <span style="color:var(--warn)">外部占卡</span>` : ""}`;
    const vSpk = hasSerCap ? sp(x => {
      const gt = (x.gpu || []).reduce((a, g) => a + (g?.[1] || 0), 0);
      const gu = (x.gpu || []).reduce((a, g) => a + (g?.[0] || 0), 0);
      return gt ? 100 * gu / gt : null;
    }, {}, vFb) : vFb;
    r += resBarRow(allMps ? "统一内存" : "显存", fbar([[vUsed, "var(--accent)", `已用 ${mb2g(vUsed)} GiB`]], vTot || Math.max(vUsed, 1), "big"),
      vTot ? `${mb2g(vUsed)} / ${mb2g(vTot)} GiB${anyUnacct ? ` <span class="badge b-warn">外部占卡</span>` : ""}` : "—", vSpk, gpuTip);
  } else if (isEph && h.accel) {
    r += resBarRow("加速器", fbar([[0, "var(--accent)"]], 1, "big"), `<b>${esc(h.accel)}</b>`, `<span class="mut">等待采样</span>`);
  }
  if (info.cpu_used != null || cpuTot) {
    const thr = thrTag(h);
    const cFb = thr || (h.cpu_quota != null ? `上限 ${h.cpu_quota} 核` : "");
    const cSpk = hasSerCap && cpuTot ? sp(x => x.cpu != null ? 100 * x.cpu / cpuTot : null, {}, cFb) : cFb;
    r += resBarRow("CPU", fbar([[info.cpu_used || 0, "var(--accent)", `已用 ${g1(info.cpu_used)} 核`]], cpuTot || Math.max(info.cpu_used || 1, 1), "big"),
      `${info.cpu_used != null ? g1(info.cpu_used) : "—"} / ${cpuTot ? g1(cpuTot) : "—"} 核${thr ? ` ${thr}` : ""}`, cSpk);
  }
  if (mem) {
    const hi = mem.limit && (mem.anon ?? mem.used) / mem.limit >= 0.9;
    const mFb = h.mem_quota_gb != null ? `上限 ${h.mem_quota_gb} GiB` : (mem.anon != null ? `收不回 ${g1(mem.anon)}` : "");
    const mSpk = hasSerCap ? sp(x => x.lim ? 100 * (x.anon ?? x.mem) / x.lim : null, {ref: 90}, mFb) : mFb;
    r += resBarRow("内存", fbar([[mem.used || 0, hi ? "var(--bad)" : "var(--accent)", `已用 ${g1(mem.used)} GiB`]], mem.limit || Math.max(mem.used || 1, 1), "big"),
      `${g1(mem.used)} / ${g1(mem.limit)} GiB${mem.anon != null ? `<span class="mut">收不回 ${g1(mem.anon)}</span>` : ""}`, mSpk);
  }
  const dl = diskLine(h, {shared: (isEph || isLoc) ? null : sharedParts()});
  if (dl && dl.totalGb) {
    const usedGb = Math.max(0, dl.totalGb - (dl.freeGb || 0));
    const lbl = dl.kind === "ephemeral" ? "临时盘" : dl.kind === "local" ? "本机盘" : "共享盘";
    const recN = isLoc ? (h.work_disk?.reclaimable || []).length : 0;
    const dkRight = dl.gate ? `<span style="color:var(--bad)">已触发闸门</span>` : recN ? `<span style="color:var(--warn)">${recN} 处可回收</span>` : `<span class="mut">${esc(dl.scope)}</span>`;
    r += resBarRow(lbl, fbar([[usedGb, dl.warn ? "var(--bad)" : "var(--accent)", `已用 ${g1(usedGb)} GiB`]], dl.totalGb || 1, "big"),
      `<span style="${dl.warn ? "color:var(--bad);font-weight:600" : ""}">剩 ${g1(dl.freeGb)} / ${g1(dl.totalGb)} GiB</span>`,
      dkRight, dl.tip);
  }
  const opL = hostOpLabel(h);
  const emptyMsg = h.error && opL ? `${esc(opL)}，操作完成后自动恢复。` : h.error ? esc(h.error) : h.lan_off ? "不在内网，暂停采集。" : hasInfo ? "无 GPU（仅 CPU），暂无更多资源采样。" : "暂无采样。";
  const rangeSeg = hasSerCap ? `<span class="sp"></span><span class="seg">${[6, 24].map(v => `<button data-range="${v}" class="${v === RANGE ? "on" : ""}">${v} 小时</button>`).join("")}</span>` : "";
  return dSec("现在", r ? `<div class="rs">${r}</div>` : `<div class="empty">${emptyMsg}</div>`, rangeSeg);
}

// 通用主机「在跑什么」卡片区块（复刻 srvWorkSec 的 .dws > .dw 视觉组件，补齐显存/CPU/ETA/阶段/排队原因）
function hostWorkSec(h, {srv = null} = {}) {
  const now = D.generated || Date.now() / 1000, run = jobsOf(h), wait = h.status?.waiting || [];
  if (!run.length && !wait.length && srv) return srvWorkSec(srv, {allowKaMark: false});
  const gpuIdx = Object.fromEntries((h.status?.info?.gpus || []).map(g => [g.uuid, g.i]));
  const items = [];
  for (const j of run) {
    if (isOtherJob(j)) {
      const u = j.use || {};
      const om = [u.vram != null ? `显存 ${mb2gs(u.vram)} GiB` : "", u.cores != null ? `${g1s(u.cores)} 核` : ""].filter(Boolean).join(" · ");
      items.push(`<div class="dw"><div class="row"><span class="badge b-ok">在跑</span><span class="mut">他人占用</span></div>${om ? `<div class="sm mut">${esc(om)}</div>` : ""}</div>`);
    } else {
      const pn = j.project ? projName(j.project) : "", u = j.use || {}, e = etaOf({...j, h});
      const gList = (j.gpus || []).map(x => gpuIdx[x] ?? x).join(",");
      const ph = ephemeralPhaseBadge(j);
      const ex = j.excl ? `<span class="badge b-ok">独占${j.excl === "host" ? "整机" : "卡"}</span>` : "";
      const meta = [
        gList ? `卡 ${gList}` : "",
        u.vram != null ? `显存 ${mb2gs(u.vram)} GiB` : "",
        u.cores != null ? `${g1s(u.cores)} 核` : "",
        j.t0 ? `已跑 ${dur(now - j.t0)}` : "",
        e ? (e.rem < 0 ? `超时 ${dur(-e.rem)}` : `预计 ${tsHM(e.ts)} 完`) : "",
      ].filter(Boolean).join(" · ");
      items.push(`<div class="dw"><div class="row wrap"><span class="badge b-ok">在跑</span>${pn}<b>${esc(j.name || j.id || "任务")}</b>${ex}${ph}</div>${meta ? `<div class="sm mut">${esc(meta)}</div>` : ""}</div>`);
    }
  }
  for (const w of wait) {
    if (isOtherJob(w)) {
      items.push(`<div class="dw"><div class="row"><span class="badge b-warn">排队</span><span class="mut">他人排队</span></div></div>`);
    } else {
      const pn = w.project ? projName(w.project) : "";
      const pos = w.pos ? `<span class="sm mut">第 ${w.pos.n}${w.pos.barrier ? " · 屏障" : ""}</span>` : "";
      const ex = w.excl ? `<span class="badge b-warn">独占</span>` : "";
      const wMeta = [w.why || "", w.since ? `已等 ${dur(now - w.since)}` : "", w.start ? (w.start <= now + 60 ? "预计马上开始" : `预计 ${ts(w.start)} 开始`) : ""].filter(Boolean).join(" · ");
      items.push(`<div class="dw"><div class="row wrap"><span class="badge b-warn">排队</span>${pn}<b>${esc(w.name || w.job || "等待任务")}</b>${ex}${pos}</div>${wMeta ? `<div class="sm mut">${esc(wMeta)}</div>` : ""}</div>`);
    }
  }
  return dSec("在跑什么", items.length ? `<div class="dws">${items.join("")}</div>` : `<div class="empty">当前没有在跑或等待中的任务。</div>`);
}

// 主机详情「这台能做什么」能力区块（#690 U4，全由 labmon/caps.py FEATURE_NEEDS + supports() 单源生成）
function hostCapsSec(h) {
  const feats = hostFeatures(h);
  if (!feats.length) return "";
  const okList = feats.filter(f => f.ok), noList = feats.filter(f => !f.ok);
  const okHtml = okList.length
    ? `<div class="caps-ok">${okList.map(f => `<span class="chip caps-yes" ${tip(f.desc)}>✓ ${esc(f.label)}</span>`).join("")}</div>`
    : `<div class="sm mut">当前无常规 worker 能力</div>`;
  const noHtml = noList.length
    ? `<div class="caps-no-wrap"><div class="sm mut caps-sub">不支持（${noList.length} 项）</div><ul class="caps-no">${noList.map(f =>
        `<li><span class="caps-no-k" ${tip(f.desc)}>✕ ${esc(f.label)}</span><span class="caps-no-w">${esc(f.why)}</span></li>`
      ).join("")}</ul></div>`
    : `<div class="sm mut" style="margin-top:6px">全部能力均支持</div>`;
  return dSec("这台能做什么", okHtml + noHtml, `${helpTip("host_caps")}<span class="sm mut">支持 ${okList.length} · 不支持 ${noList.length}</span>`, "host-caps");
}
// 统一主机右侧详情抽屉（#/host-drw/<id>，#690 U3a / U4）：
// 只留一条统一分支：概况固定「状态 / 标签 / 到期 / 盘 / 归属与共享」，底层接入方式、平台、机主、防卡顿上限、实例号统一折进「细节」折叠
function hostDrawer(id) {
  const h = (D.hosts || []).find(x => x.id === id);
  if (!h) {
    const e = (D.ephemeral_ended || []).find(x => x.id === id);     // 已结束的临时实例不是主机（#677）
    return dHead(`<span class="fav">${icon(e ? "cloud" : "server")}</span>`, esc(e ? ephemeralSpec(e) : id), e ? "已结束的临时实例" : "主机详情")
      + `<div class="db">${e ? ephEndedCard(e, "host-drw") : `<div class="card"><div class="empty">当前列表里没有这台主机（可能已下线、已清理或无权查看）。</div></div>`}</div>`;
  }
  const now = D.generated || Date.now() / 1000;
  const c = hostCaps(h), isEph = c.source === "ephemeral", isLoc = c.home?.[0] === "local";
  const selfView = LIVE && ME && !ME.admin, isAdm = !LIVE || !!ME?.admin;
  const info = h.status?.info || {}, run = jobsOf(h), wait = h.status?.waiting || [];
  if (isLoc) standaloneMetaNeed();
  const meta = isLoc ? (STANDALONE_META.byId[h.id] || null) : null;
  const srv = !isEph && !isLoc ? srvById(h.id) : null;
  const canSrv = !!(srv && (!selfView || !h.pool_id));

  // 1. 概况固定 5 项：状态 / 标签 / 到期 / 盘 / 归属与共享
  const st = hostState(h, now), opL = hostOpLabel(h);
  const stExtra = [
    st.detail && st.detail !== st.label && !(h.worker_up && /^运行\s+\d+/.test(st.detail)) ? esc(st.detail) : "",
    h.worker_up ? `运行 ${run.length}${isEph ? "" : ` · 等待 ${wait.length}`}` : "",
    !isEph && h.error && opL ? "平台操作期间暂不可达，完成后自动恢复" : !isEph && h.error ? `<span style="color:var(--bad)">${esc(h.error)}</span>` : "",
  ].filter(Boolean).join(" · ");
  const tagsHtml = hostTags(h, {now});
  const ex = expiryOf(h, now);
  const expiryVal = ex
    ? `${expiryHtml(h, now)} <span class="sm mut">${ts(ex.t)} ${esc(ex.kindLabel)}</span>${!isEph && renewChip(h) ? " " + renewChip(h) : ""}`
    : `<span class="mut">常驻（无固定租期）</span>`;
  const dl = diskLine(h, {shared: (isEph || isLoc) ? null : sharedParts()});
  const diskVal = dl ? dl.html : `<span class="mut">—</span>`;

  // 归属与共享统一生成
  let ownerVal = "";
  if (c.pool || h.pool_id) {
    ownerVal = `共有算力池 <a href="#/pool">${esc(h.pool_label || c.pool || h.pool_id)}</a> <span class="sm mut">${h.pool_exclusive ? "独占 · 请经池入口提交" : "开放 · 允许直投单台"}</span>`;
  } else if (c.tenancy === "borrowed" || h.borrow) {
    const srvLink = !h.borrow?.swap && LIVE && srv ? ` · <a href="${esc(DH.srv(h.id))}" data-drw="${esc(DH.srv(h.id))}">借用详情</a>` : "";
    ownerVal = `${esc(h.borrow ? borrowText(h.borrow, now) : "借用主机")}${srvLink}`;
  } else if (isEph) {
    const projHtml = h.project ? (visibleProject(h.project) ? `<a href="#/p/${encodeURIComponent(h.project)}">${esc(h.project)}</a>` : esc(h.project)) : "个人";
    ownerVal = `${projHtml} <span class="sm mut">· 个人付费算力，不计入组内份额</span>`;
  } else if (c.source === "member") {
    ownerVal = `个人服务器 <span class="sm mut">· 本人名下自动接入调度</span>`;
  } else if (c.tenancy === "personal" || c.tenancy === "owner_shared") {
    const own = isOwnStandalone(h);
    const rawUsers = Array.isArray(meta?.users) ? meta.users : null;
    const ownerLow = (h.owner || "").toLowerCase();
    const sharedList = rawUsers ? (h.owner ? rawUsers.filter(u => String(u).toLowerCase() !== ownerLow) : rawUsers) : null;
    if (own || (isAdm && !isOtherPersonalStandalone(h))) {
      ownerVal = `机主 <b>${esc(h.owner || "本人")}</b>${sharedList ? (sharedList.length ? ` <span class="sm mut">· 共享给：${sharedList.map(esc).join("、")}</span>` : ` <span class="sm mut">· 未共享</span>`) : ""}`;
    } else {
      ownerVal = `机主 <b>${esc(h.owner || "机主")}</b> <span class="sm mut">· 仅可用本人项目与目录围栏，机主非抢占优先</span>`;
    }
  } else {
    const rawUsers = isAdm && Array.isArray(meta?.users) ? meta.users : null;
    ownerVal = isLoc
      ? `实验室公共机${rawUsers ? ` <span class="sm mut">· 授权：${rawUsers.length ? rawUsers.map(esc).join("、") : "未单独指定"}</span>` : ""}`
      : `实验室集群主机`;
  }

  const kv = [
    ["状态", `${hostStateBadge(h, now)}${stExtra ? ` <span class="sm mut">· ${stExtra}</span>` : ""}`],
    ["标签", tagsHtml || `<span class="mut">共享盘常驻主机</span>`],
    ["到期", expiryVal],
    ["盘", diskVal],
    ["归属与共享", ownerVal],
  ];

  // 2. 底层细节统一折进「细节」折叠（接入方式、平台、机主、防卡顿上限、实例号与速率余额）
  const detailKv = [];
  const linkLabel = c.link === "agent" ? "出站 HTTPS Agent（免开入站 SSH）"
    : c.link === "push" ? "推模式心跳"
    : `入站 SSH${meta?.ssh ? ` · <code>${esc(meta.ssh)}${meta.port && meta.port !== 22 ? ":" + esc(meta.port) : ""}</code>` : ""}`;
  detailKv.push(["接入方式", linkLabel]);
  const platLabel = c.platform_ops === "scm" ? "SCM 平台" : c.platform_ops === "remind" ? "外租平台（仅提醒）" : isEph ? "临时云实例" : "自有机器";
  detailKv.push(["平台类型", platLabel]);
  if (h.owner) detailKv.push(["机主", esc(h.owner)]);
  if (isLoc) {
    detailKv.push(["防卡顿上限", standaloneQuotaTags(h, meta).map(x => `<span class="chip">${esc(x)}</span>`).join(" ")]);
    if (h.work_disk?.root || h.data_root) detailKv.push(["工作目录", `<code>${esc(h.work_disk?.root || h.data_root)}</code>`]);
  }
  if (isEph) {
    detailKv.push(["硬件规格", esc(ephemeralSpec(h))]);
    if (h.instance_id) detailKv.push(["实例号", `<code>${esc(h.instance_id)}</code>`]);
    const up = ephemeralUptime(h, now), rt = ephemeralRateHtml(h, "");
    const M = ACC.me || ME || (D.my_colab ? {colab: D.my_colab} : null);
    const balTxt = M?.colab?.balance != null ? `剩余 <b>${M.colab.balance} CU</b>` : "";
    detailKv.push(["运行与心跳", `<span ${tip(up.tip)}>${up.html}</span>${h.status?.t ? ` · 心跳 ${tsNear(h.status.t)}` : ""}`]);
    if (rt || balTxt) detailKv.push(["消耗与余额", [rt, balTxt].filter(Boolean).join(" · ")]);
  } else if (info.started) {
    detailKv.push(["运行时间", `已运行 ${dur(now - info.started)} <span class="sm mut">（${ts(info.started)} 启动）</span>`]);
  }
  const detailFold = `<details class="dfold host-details" style="margin-top:8px"><summary class="sm mut">细节（接入方式、平台、上限与实例信息）</summary><div style="margin-top:6px">${kvHtml(detailKv)}</div></details>`;

  // 3. 统一操作栏与回执（主运维操作优先，完整主机页作为按需深潜入口；平台专属关机/换人/保活收在 srvDrawer 内经 DSTACK 互跳）
  const acts = [];
  let feedback = "";
  if (isEph) {
    const sp = ephStopPop(h, "host-drw");
    if (sp) acts.push(sp);
    if (EPH_STOP_MSG?.host === h.id && EPH_STOP_MSG?.where === "host-drw") feedback += `<div class="rn-state">${esc(EPH_STOP_MSG.m)}</div>`;
    if (EPH_STOP_ERR?.host === h.id && EPH_STOP_ERR?.where === "host-drw") feedback += `<div class="rn-err">${esc(EPH_STOP_ERR.m)}</div>`;
  } else {
    const lent = h.borrow && !h.borrow.swap && LIVE && srv;
    const scm = c.platform_ops === "scm" && h.platform;
    if (scm) {
      const rb = renewBtns(h);
      if (rb) acts.push(rb);
    } else if (lent) {
      const bb = borrowBtns(lent);
      if (bb) acts.push(bb);
      if (canOps() && lent.state !== "down") { const gr = goRenew(lent); if (gr) acts.push(gr); }
    }
    const wb = isLoc ? standaloneWkBtn(h) : workerStartBtn(h);
    if (wb) acts.push(wb);
    if (isLoc && canEditExt(h)) {
      if (isOwnStandalone(h)) acts.push(`<button type="button" class="btn mini-btn" data-drw="${esc(DH.extShare(h.id))}">${icon("users")}共享给…</button>`);
      acts.push(`<button type="button" class="btn mini-btn" data-drw="${esc(DH.ext(h.id))}">${icon("gear")}编辑配置</button>`);
    }
    if (canSrv) {
      acts.push(`<button type="button" class="btn mini-btn" data-drw="${esc(DH.srv(h.id))}">${icon("server")}${lent ? "借用与平台" : "平台与运维"}</button>`);
    }
    feedback += isLoc ? standaloneFeedback(h) : ((WSTART_MSG?.host === h.id ? `<div class="rn-state">${esc(WSTART_MSG.m)}</div>` : "")
      + (WSTART_ERR?.host === h.id ? `<div class="rn-err">${esc(WSTART_ERR.m)}</div>` : ""));
    if (RERR[h.id]) feedback += `<div class="rn-err">${esc(RERR[h.id])}</div>`;
    else if (scm || h.borrow) feedback += fErr();
  }
  acts.push(`<a class="btn mini-btn" href="#/host/${encodeURIComponent(h.id)}">打开完整主机页</a>`);

  const canQ = !isEph && hostSupports(h, "queue").ok;
  const alHtml = alertBox(alertsOf(h), ST.get("agal", false));
  const rnHtml = !isEph && hostSupports(h, "platform_renew").ok ? renewCard(h) : "";
  const adHtml = h.status && canQ ? adoptCard(h) : "";
  const av = `<span class="fav">${icon(c.link === "push" ? "cloud" : "server")}<span class="cdot" style="background:${hostDot(h)}"></span></span>`;
  return dHead(av, esc(h.label || h.id), esc(h.id), dNav(hostOrder(), h.id), ` ${hostStateBadge(h, now)}`)
    + `<div class="db">
      ${alHtml}${rnHtml}${adHtml}
      ${dSec("概况", kvHtml(kv) + detailFold + `<div class="rn">${acts.join("")}</div>` + feedback)}
      ${canSrv ? srvNowSec(srv) : hostNowSec(h)}
      ${hostWorkSec(h, {srv: canSrv ? srv : null})}
      ${recCard("host-drw", hostRecTabs(h))}
      ${hostCapsSec(h)}
    </div>`;
}
// 统一顶部指标摘要条（#775）：收敛平台服务器、全部主机、独立主机与 Colab 顶部指标到同一视觉规格（宽屏紧凑条、375px 窄屏 2 列卡片网格）
function summaryStrip(items, opts = {}) {
  const rows = (items || []).filter(Boolean).map(x =>
    `<span class="fs${x.bad ? " bad" : x.warn ? " warn" : ""}"${x.tip ? " " + tip(x.tip) : ""}><span class="mut">${x.k}</span><b style="${x.bad ? "color:var(--bad)" : x.warn ? "color:var(--warn)" : ""}">${x.v}</b></span>`
  );
  if (!rows.length) return "";
  return `<div class="fsum usum${opts.cls ? " " + opts.cls : ""}">${rows.join("")}</div>`;
}
// 统一空态组件（#775）：4 个主机选项卡共用一致的标题、说明与主操作按钮层级
function hostsEmptyState(title, desc = "", acts = []) {
  const btns = (acts || []).filter(Boolean);
  return `<div class="hosts-empty"><div class="he-t">${title}</div>${desc ? `<p class="sm mut he-d">${desc}</p>` : ""}${btns.length ? `<div class="row wrap he-acts">${btns.join("")}</div>` : ""}</div>`;
}
// 平台服务器选项卡可见性唯一判定（#775）：未配置 SCM 或普通用户名下无平台机时自动隐藏
function hasScmTab() {
  const F = D.fleet, selfView = LIVE && ME && !ME.admin;
  return selfView ? !!(F && !F.error && (F.servers.length + F.mine.length > 0)) : !!F;
}
// 统一「主机」页选项卡栏（#/hosts、#/hosts/scm、#/hosts/custom、#/hosts/colab，#775）：胶囊计数，窄屏横向可滑不折断
function hostsTabs(tab) {
  const allN = (D.hosts || []).length;
  const F = D.fleet;
  const customN = standaloneHosts().length;
  const colabN = (D.hosts || []).filter(h => isEphemeralHost(h) && h.worker_up).length;
  const flWarn = hasScmTab() && F && (!!F.error || fleetAlerts(true, false).length > 0);
  const tabs = [
    ["all", "全部", `<span class="ct">${allN}</span>`],
  ];
  if (hasScmTab()) {
    const scmN = F && !F.error ? F.servers.length + F.mine.length : (F?.error ? "!" : "");
    tabs.push(["scm", "平台服务器", scmN !== "" ? `<span class="ct${flWarn ? " bad" : ""}">${scmN}</span>` : ""]);
  }
  tabs.push(["custom", "独立主机", `<span class="ct">${customN}</span>`]);
  tabs.push(["colab", "Colab", colabN ? `<span class="ct">${colabN}</span>` : ""]);
  return `<nav class="ftabs" aria-label="主机类型">${tabs.map(([k, n, c]) =>
    `<a class="ftab${k === tab ? " on" : ""}" href="#/hosts${k === "all" ? "" : "/" + k}"${k === tab ? ' aria-current="page"' : ""}>${n}${c}</a>`
  ).join("")}</nav>`;
}
// 「主机 → 全部」（#/hosts，#775/#780）：统一列出当前用户可见的全部已接入主机，点卡片就地展开统一主机详情抽屉
function hostsAllTab() {
  const now = D.generated || Date.now() / 1000;
  const mainHosts = D.hosts || [], endedEphs = D.ephemeral_ended || [];
  const upN = mainHosts.filter(h => h.worker_up).length;
  const hsInfo = mainHosts.filter(h => h.status?.info);
  const gu = hsInfo.flatMap(h => (h.status.info.gpus || []).map(g => ({...g, h})));
  const gUsed = gu.reduce((a, g) => a + g.used, 0), gTot = gu.reduce((a, g) => a + g.total, 0);
  const runN = mainHosts.reduce((a, h) => a + jobsOf(h).length, 0);
  const waitN = mainHosts.reduce((a, h) => a + (h.status?.waiting || []).length, 0);
  const customN = standaloneHosts().length;
  const colabN = mainHosts.filter(isEphemeralHost).length;
  const sharedN = mainHosts.length - customN - colabN;
  const lease = mainHosts.filter(h => h.lease_end).sort((a, b) => a.lease_end - b.lease_end)[0];
  const typeParts = [sharedN ? `共享盘机 ${sharedN}` : "", customN ? `独立 ${customN}` : "", colabN ? `Colab ${colabN}` : ""].filter(Boolean).join(" · ") || "—";
  const al = allAlerts(), fal = fleetAlerts(false, false);
  let s = summaryStrip([
    {k: "在用主机", v: `${upN} / ${mainHosts.length} 台在线`, tip: `按形态：${typeParts}`, warn: mainHosts.length > 0 && upN < mainHosts.length},
    {k: "GPU 显存", v: gTot ? `${mb2g(gUsed)} / ${mb2g(gTot)} GiB` : "—", tip: gu.length ? `共 ${gu.length} 张卡` : "暂无 GPU 采样"},
    {k: "运行 / 等待", v: `${runN} / ${waitN}`, tip: "当前全部可见主机上的运行中与等待中任务数"},
    {k: "主机形态", v: esc(typeParts), tip: "可切上方选项卡按平台服务器、独立主机、Colab 分类管理"},
    lease ? {k: "最早到期", v: `${leaseHtml(lease.lease_end)} · ${esc(hostShort(lease))}`, tip: `${lease.label || lease.id} ${ts(lease.lease_end)} 到期`, bad: leaseSoon(lease.lease_end)} : null,
  ]);
  if (al.length || fal.length) {
    const flLbl = hasScmTab() ? `<a href="#/hosts/scm">平台服务器</a>` : "平台服务器";
    const flRows = fal.map(a => `<div>⚠ ${flLbl}：${esc(a)}</div>`);
    s += `<div class="alerts">${al.map(a => `<div>⚠ ${esc(a)}</div>`).join("")}${flRows.join("")}</div>`;
  }
  const sharedDk = sharedParts(), curDrw = route().drw;
  const hGroups = groupHostsByPool(mainHosts), hasPoolGrp = hGroups.some(g => g.pool), tblFold = ST.get("tblPoolFold", {});
  const hostWallHtml = !mainHosts.length ? "" : !hasPoolGrp
    ? `<div class="hwall">${mainHosts.map(h => hostCard(h, {mode: "hosts", where: "hosts", shared: sharedDk, curDrw})).join("")}</div>`
    : hGroups.map(pg => {
      const fk = pg.pool ? pg.id : "__other__", folded = !!tblFold[fk];
      const up = pg.hosts.filter(h => h.worker_up).length;
      const gpus = pg.hosts.reduce((a, h) => a + (h.status?.info?.gpus?.length || 0), 0);
      const runs = pg.hosts.reduce((a, h) => a + jobsOf(h).length, 0);
      return `<div class="hpool" data-mk="hp:${esc(fk)}"><div class="hpool-gh${folded ? " fold" : ""}" data-pfold="tbl:${esc(fk)}" role="button" tabindex="0" aria-expanded="${!folded}">`
        + `<span class="pgh-in">${icon("chev")}<b>${esc(pg.label)}</b>`
        + `<span class="sm mut">在线 ${up}/${pg.hosts.length} 台 · ${gpus} 卡${runs ? ` · 运行 ${runs}` : ""}</span>`
        + `${folded ? `<span class="sm mut">（已折叠）</span>` : ""}</span></div>`
        + (folded ? "" : `<div class="hwall">${pg.hosts.map(h => hostCard(h, {mode: "hosts", where: "hosts", shared: sharedDk, curDrw})).join("")}</div>`) + `</div>`;
    }).join("");
  const ephEndOpen = endedEphs.some(ephEndedLost) || !!(ST.get("cardOpen", {}).ephEnd || (POP?.k === "eph-clean" && String(POP?.id || "").endsWith(":hosts")));
  const endedFold = endedEphs.length ? `<div style="border-top:1px solid var(--line);padding:8px 14px"><details class="dfold" data-fold="ephEnd"${ephEndOpen ? " open" : ""}>
    <summary class="row wrap" style="gap:8px;align-items:center"><span class="sm mut">刚结束的临时实例（${endedEphs.length} 个）</span><span class="sm mut">关掉的开不回来，不算主机</span></summary>
    <div style="margin-top:8px">${ephEndedSec(endedEphs, "hosts", false)}</div></details></div>` : "";
  const selfView = LIVE && ME && !ME.admin, fleetN = (D.fleet?.servers || []).length;
  const emptyActs = [
    selfView && fleetN ? `<a class="btn mini-btn" href="#/hosts/scm">前往平台服务器</a>` : "",
    canAddHost() ? `<button type="button" class="btn pri mini-btn" data-drw="#/ext/new">+ 接入主机</button>` : "",
  ];
  const hdRight = homeSessionPill();
  s += `<div class="card"><div class="chd wrap"><b>全部主机</b>${helpTip("home_hosts")}<span class="sm mut">点击卡片展开详情抽屉；右侧可快捷管理</span>${hdRight ? `<span class="sp"></span>${hdRight}` : ""}</div>`
    + (hostWallHtml || hostsEmptyState(
      endedEphs.length ? "当前没有在线主机" : "当前没有在用的主机",
      endedEphs.length ? "下方保留刚结束的临时实例记录。" : (selfView ? "可接入个人电脑/外部服务器，或联系管理员分配主机、加入共有算力池。" : "可点右上角「+ 接入主机」添加独立机，或在主机清单配置实验室服务器。"),
      emptyActs
    )) + `${endedFold}</div>`;
  return s;
}
// 「主机 → 独立主机」（#/hosts/custom，#775）：集中展示独立 SSH 与个人电脑出站 Agent 主机
function hostsCustomTab() {
  standaloneMetaNeed();
  const list = standaloneHosts(), curDrw = route().drw;
  const upN = list.filter(h => h.worker_up).length;
  const agentN = list.filter(isAgentHost).length, sshN = list.length - agentN;
  const personalN = list.filter(h => { const t = hostCaps(h).tenancy; return t === "personal" || t === "owner_shared"; }).length;
  const publicN = list.length - personalN;
  const runN = list.reduce((a, h) => a + jobsOf(h).length, 0);
  const waitN = list.reduce((a, h) => a + (h.status?.waiting || []).length, 0);
  const wdStates = list.map(h => workDiskAlertState(h)).filter(Boolean);
  const diskBadN = wdStates.filter(x => x.level === "bad").length;
  const diskWarnN = wdStates.filter(x => x.level === "warn").length;
  const diskItem = diskBadN
    ? {k: "本地工作盘", v: diskWarnN ? `${diskBadN} 台告警 · ${diskWarnN} 台预警` : `${diskBadN} 台空间告警`, bad: true}
    : diskWarnN
    ? {k: "本地工作盘", v: `${diskWarnN} 台接近软配额`, warn: true}
    : {k: "本地工作盘", v: "正常"};
  const customAl = list.flatMap(h => forUser(alertsOf(h)));
  let s = list.length ? summaryStrip([
    {k: "独立主机", v: `${upN} / ${list.length} 台在线`, warn: upN < list.length},
    {k: "接入方式", v: `主动连 ${agentN} · SSH ${sshN}`, tip: "个人电脑与内网机推荐使用出站 Agent（免开 SSH）"},
    {k: "归属类型", v: `个人机 ${personalN} · 公共机 ${publicN}`},
    {k: "运行 / 等待", v: `${runN} / ${waitN}`},
    diskItem,
  ]) : "";
  if (customAl.length) s += `<div class="alerts">${customAl.map(a => `<div>⚠ ${esc(a)}</div>`).join("")}</div>`;
  if (STANDALONE_META.err) s += `<div class="rn-err" style="margin-bottom:10px">读取独立主机配置失败：${esc(STANDALONE_META.err)}</div>`;
  const wall = list.length
    ? `<div class="hwall custom-wall">${list.map(h => hostCard(h, {mode: "custom", where: "custom", curDrw, meta: STANDALONE_META.byId[h.id] || null})).join("")}</div>`
    : hostsEmptyState(
      "尚未接入独立主机",
      "支持接入个人电脑（推荐主动连 Agent，免开入站 SSH）与外部固定/短租 GPU 服务器（零私钥 SSH），集中管理在线状态、防卡顿上限与按人共享。",
      canAddHost() ? [`<button type="button" class="btn pri mini-btn" data-drw="#/ext/new">+ 接入主机</button>`] : []
    );
  s += `<div class="card"><div class="chd wrap"><b>独立主机</b>${helpTip("ext_transport")}<span class="sm mut">独立 SSH 服务器与个人电脑出站 Agent 集中视图；点击卡片展开详情抽屉</span></div>${wall}</div>`;
  return s;
}
// 「主机 → 平台服务器」（#/hosts/scm，#775）：承接原 SCM 平台服务器资源池卡片墙、配额、批量续租、平台核对、自动运维与组内借用
function hostsScmTab() {
  const F = D.fleet, r = route();
  if (LIVE && ME && !ME.admin) {
    if (!F || F.error || !(F.servers.length + F.mine.length)) {
      return `<div class="card">${hostsEmptyState("你名下当前没有持有的平台服务器", "可在「全部」查看已授权主机，或点右上角接入个人电脑/外部服务器。", [
        `<a class="btn mini-btn" href="#/hosts">查看全部主机</a>`,
        D.disk?.df ? `<a class="btn mini-btn" href="#/disk">查看共享盘</a>` : "",
      ])}</div>`;
    }
    const all = [...F.servers, ...F.mine], al = fleetAlerts(true, false), cnt = k => all.filter(x => x.state === k).length;
    const due = fleetDue(), dueIds = new Set(due.map(x => x.id));
    const lease = all.filter(x => x.lease_end && !dueIds.has(x.id)).sort((a, b) => a.lease_end - b.lease_end)[0];
    const other = ["keepalive", "unknown", "idle", "down"].filter(k => cnt(k)).map(k => `${FSN[k]} ${cnt(k)}`).join("，");
    const pools = fPools();
    let s = summaryStrip([
      {k: "平台服务器", v: `${cnt("job")} / ${all.length} 台在跑`, tip: other || "其余没有异常"},
      D.disk?.df ? {k: "共享盘剩", v: `${GB(D.disk.df.free)} GiB${D.disk.eta != null ? ` · 约 ${D.disk.eta} 天满` : ""}`,
        tip: `已用 ${GB(D.disk.df.used)} / ${GB(D.disk.df.total)} GiB（${D.disk.root}）${D.disk.eta != null ? `\n按近 24 小时的速度约 ${D.disk.eta} 天满` : ""}`, bad: D.disk.df.free < D.disk.warn_gb * GIB} : null,
      {k: due.length ? "下一个到期" : "最早到期", v: lease ? `${leaseHtml(lease.lease_end)} · ${esc(lease.id)}` : "—", tip: lease ? `${lease.id} ${ts(lease.lease_end)} 到期` : due.length ? "其余都没有租期" : "还没探到容器启动时间"},
    ]) + fleetAlertBox(al, false);
    s += `<div class="card"><div class="chd wrap"><b>平台服务器</b><span class="sm mut">按资源池分组，约 ${Math.round((F.interval || 600) / 60)} 分钟只读探一次；点卡片看详情与曲线</span></div>
      ${pools.map(poolGroup).join("") || hostsEmptyState("你名下当前没有持有的服务器")} ${fLegend()}</div>`;
    if (F.unknown?.length) s += `<div class="card"><div class="chd"><b>未识别的 GPU 进程</b><span class="sm mut">显卡上有这些进程，但在这台的容器里找不到</span></div><div class="scroll"><table>
      <tr><th>服务器</th><th>负载</th><th class="r">显存</th><th>目录</th></tr>${F.unknown.map(w => `<tr class="link" tabindex="0" data-drw="${esc(DH.srv(w.id))}"><td class="nw"><b>${esc(w.holder)}</b> <span class="mut sm">${esc(w.id)}</span></td>
        <td class="sm" ${tip((w.chain || []).join("\n"))}>${esc(w.label)}${(w.names || []).length ? nameSum(w.names) : ""}</td><td class="r">${mb2g(w.mb)} GiB</td><td class="sm"><code>${esc(w.cwd || "—")}</code></td></tr>`).join("")}</table></div></div>`;
    return s;
  }
  if (!F) {
    return `<div class="card">${hostsEmptyState("尚未配置 SCM 平台服务器管理", "请管理员完成组内服务器配置后再查看，或切回「全部」管理现有主机。", [
      `<a class="btn mini-btn" href="#/hosts">查看全部主机</a>`,
    ])}</div>`;
  }
  if (F.error) {
    return fleetAlertBox(fleetAlerts(true, false)) + `<div class="card">${hostsEmptyState("这一轮平台服务器的数据没读出来", "具体原因见上方提醒条，下一轮采集通常会自动恢复。")}</div>`;
  }
  const q = F.quota || {}, all = [...F.servers, ...F.mine], al = fleetAlerts(true, false);
  const cnt = k => all.filter(x => x.state === k).length;
  const sh = F.servers.filter(x => x.sample?.share && x.state !== "down"), free = F.servers.filter(x => x.idle_h >= FREE_H);
  const due = fleetDue(), dueIds = new Set(due.map(x => x.id));       // 24 小时内到期的已在提醒条里，指标卡给下一个
  const lease = all.filter(x => x.lease_end && !dueIds.has(x.id)).sort((a, b) => a.lease_end - b.lease_end)[0];
  const other = ["keepalive", "unknown", "idle", "down"].filter(k => cnt(k)).map(k => `${FSN[k]} ${cnt(k)}`).join("，");
  const pubFull = poolQuota(false).full;
  const o = fops(), P = fPanel(), pools = fPools(), act = o.op?.active ? "disabled" : "";
  let s = summaryStrip([
    {k: "专用池", v: `${q.private} / ${q.private_max ?? "—"} 台`, tip: (q.private_pools || []).join("\n")},
    {k: "公用池", v: `${q.public} / ${q.public_max ?? "—"} 台${pubFull && q.public <= q.public_max ? " · 已满" : ""}`, tip: q.public_max == null ? "没写上限" : q.public > q.public_max ? "超过全组上限，可能被强制关机" : pubFull ? "到全组上限了，再开会被警告" : `全组还能开 ${q.public_max - q.public} 台`, bad: q.public_max != null && q.public > q.public_max},
    {k: "在跑实验", v: `${cnt("job")} / ${all.length} 台`, tip: other || "其余没有异常"},
    {k: "可共享 · 闲置", v: `${sh.length} · ${free.length} 台`, tip: `可共享：${sh.map(x => x.holder).join("、") || "—"}\n闲置：${free.map(x => x.holder).join("、") || "—"}\n\n可共享：除保活外显存 < ${100 * F.share.vram}%、利用率 < ${F.share.util}%、CPU < ${100 * F.share.cpu}% 配额、内存 < ${100 * F.share.mem}% 上限\n闲置：最近连着 ${FREE_H} 小时以上只有保活或空闲`},
    D.disk?.df ? {k: "共享盘剩", v: `${GB(D.disk.df.free)} GiB${D.disk.eta != null ? ` · 约 ${D.disk.eta} 天满` : ""}`,
      tip: `已用 ${GB(D.disk.df.used)} / ${GB(D.disk.df.total)} GiB（${D.disk.root}）${D.disk.eta != null ? `\n按近 24 小时的速度约 ${D.disk.eta} 天满` : ""}`, bad: D.disk.df.free < D.disk.warn_gb * GIB} : null,
    {k: due.length ? "下一个到期" : "最早到期", v: lease ? `${leaseHtml(lease.lease_end)} · ${esc(lease.holder)}` : "—", tip: lease ? `${lease.holder} ${ts(lease.lease_end)} 到期${due.length ? `\n${due.map(x => x.holder).join("、")} 一天内到期，见提醒条` : ""}` : due.length ? "其余都没有租期" : "还没探到容器启动时间"},
  ]) + fleetAlertBox(al);
  const ph = P.h && (P.sid && srvById(P.sid) ? DH.srv(P.sid) : !P.sid && P.pool ? DH.new(P.pool) : null);   // 面板在哪个抽屉里；批量续租、核对不在抽屉里，放在页面上
  if (ph && !(r.drw && DH[r.drw.k](r.drw.id) === ph)) s += opStrip(P, ph);
  if (P.h && !ph) s += `<div class="card" id="fpanel">${P.h}</div>`;
  if (FERR && !P.h && !r.drw) s += `<div class="rn-err" style="margin:12px 0 0">${esc(FERR)}</div>`;
  s += `<div class="card"><div class="chd wrap"><b>平台服务器</b>${helpTip("scm_ops")}<span class="sm mut">按资源池分组，约 ${Math.round(F.interval / 60)} 分钟只读探一次；点卡片看详情与操作</span><span class="sp"></span>
    ${syncLine()}
    ${poolsPop()}
    ${autoOpsLink()}
    ${canOps() ? `${syncPop(`<button class="btn" data-fop="sync" id="fleet-sync" ${act} ${tip("读作业列表，逐台核对作业名、资源池、端口 22→port，更新开机参数，补存克隆配置；再读资源池规格、挂载卷与镜像。只读，不改平台上的作业。对不上的进提醒条，改了的进事件")}>${icon("cloud")}与平台核对</button>`)}
      <button class="btn" data-drw="${DH.renew()}" ${act} ${tip("选几台一起续租：只登录一次，逐台停旧作业、提交新作业、等运行，再 ssh 上去开保活")}>${icon("hourglass")}续租</button>` : opsNote()}</div>
    ${pools.map(poolGroup).join("") || hostsEmptyState("[fleet] 里还没有服务器")} ${fLegend()}</div>`;
  if (F.unknown.length) s += `<div class="card"><div class="chd"><b>未识别的 GPU 进程</b><span class="sm mut">显卡上有这些进程，但在这台的容器里找不到（多半是同一宿主机上别的容器在用这张卡）</span></div><div class="scroll"><table>
    <tr><th>服务器</th><th>负载</th><th class="r">显存</th><th>目录</th></tr>${F.unknown.map(w => `<tr class="link" tabindex="0" data-drw="${esc(DH.srv(w.id))}"><td class="nw"><b>${esc(w.holder)}</b> <span class="mut sm">${esc(w.id)}</span></td>
      <td class="sm" ${tip((w.chain || []).join("\n"))}>${esc(w.label)}${(w.names || []).length ? nameSum(w.names) : ""}</td><td class="r">${mb2g(w.mb)} GiB</td><td class="sm"><code>${esc(w.cwd || "—")}</code></td></tr>`).join("")}</table></div></div>`;
  return s;
}
// 统一「主机」顶层页入口（#/hosts[/scm|custom|colab]，#775）
function hostsPage() {
  const tab = route().tab || "all";
  if (tab === "scm") return hostsScmTab();
  if (tab === "custom") return hostsCustomTab();
  if (tab === "colab") return colabTab();
  return hostsAllTab();
}
// 独立顶层「共享盘」页（#/disk，管理员与普通用户入口完全一致，#775）
function diskPage() {
  return diskTab();
}
// 独立顶层「人员与账号」页（#/people，仅管理员，#775）
function peoplePage() {
  if (LIVE && ME && !ME.admin) return '<div class="card empty">组内人员与账号管理只有管理员看得到。</div>';
  const F = D.fleet;
  if (!F) return '<div class="card empty">还没有配置组内服务器。可以管理已登记人员的账号；如需新增人员，请管理员在看板主机登记。</div>' + peopleTab();
  if (F.error) return fleetAlertBox(fleetAlerts(true, false)) + peopleTab();
  const r = route(), P = fPanel();
  const ph = P.h && (P.sid && srvById(P.sid) ? DH.srv(P.sid) : !P.sid && P.pool ? DH.new(P.pool) : null);
  let s = fleetAlertBox(fleetAlerts(true, false), true, true);
  if (ph && !(r.drw && DH[r.drw.k](r.drw.id) === ph)) s += opStrip(P, ph);
  if (P.h && !ph) s += `<div class="card" id="fpanel">${P.h}</div>`;
  if (FERR && !P.h && !r.drw) s += `<div class="rn-err" style="margin:12px 0 0">${esc(FERR)}</div>`;
  return s + peopleTab();
}
// 操作面板在某个抽屉里而那个抽屉没开着：页面顶上缩成一条，点「查看」打开它
function opStrip(P, h) {
  const op = fops().op, x = P.sid ? srvById(P.sid) : null, st = op?.steps || [];
  const what = st.length ? `${opName(op.kind)}${op.active ? `进行中：第 ${Math.min(st.length, st.filter(v => v.state === "ok").length + 1)} / ${st.length} 步` : op.error ? "停下了" : "完成"}`
    : FCAP ? "等你输验证码" : FWIZ ? `${FWIZ.kind === "swap" ? "换人" : FWIZ.kind === "move" ? "换节点" : "开机"}向导开着` : "续租确认开着";
  return `<div class="fstrip${op?.error ? " bad" : ""}"><span>${esc(what)}${x ? `<span class="mut"> · ${esc(fName(x))}</span>` : P.pool ? `<span class="mut"> · ${esc(P.pool)}</span>` : ""}</span><a href="${esc(h)}" data-drw="${esc(h)}">查看</a></div>`;
}
async function loadSer(id) {
  SER[id] = {...(SER[id] || {}), busy: true};
  try {
    const r = await api(`fleet/${encodeURIComponent(id)}.json`, {cache: "no-store"}, {retry: true});
    if (!r.ok) throw new Error("HTTP " + r.status);
    SER[id] = {rows: (await r.json()).series, at: Date.now()};
  } catch (e) { SER[id] = {rows: SER[id]?.rows || [], at: Date.now(), err: e.message || String(e)}; }
  render(false);
}
async function probeNow(id) {
  PROBING = id; delete PERR[id]; render(false);
  try {
    const {ok, status, body: j} = await postJSON(`fleet/probe/${encodeURIComponent(id)}`, {}, {retry: true, json: true});
    if (!ok) throw new Error(j.error || "HTTP " + status);
    D.fleet = j; FKEEP = {t: Date.now() / 1000, fleet: j}; delete SER[id];
  } catch (e) {
    PERR[id] = "探测失败：" + (e.message || e);
    if (e.responseLost) poll();
  }
  PROBING = null; render(false);
}

/* ---------- 详情抽屉：桌面从右侧滑出、窄屏从底部升起，背后的卡片墙不动。地址写在 hash 里
   （#/hosts/scm/srv/<id>、#/people/<名字>、#/hosts/scm/new/<池>、#/hosts/scm/auto、#/hosts/scm/renew，不记历史），Esc、点空白处、右上角 × 都能关 ---------- */
const DH = {srv: id => "#/hosts/scm/srv/" + encodeURIComponent(id), person: n => "#/people/" + encodeURIComponent(n), new: p => "#/hosts/scm/new/" + encodeURIComponent(p), auto: () => "#/hosts/scm/auto",
  renew: (id = "") => "#/hosts/scm/renew" + (id ? "/" + encodeURIComponent(id) : ""),
            proj: id => `#/p/${encodeURIComponent(id)}/manage`, arch: () => "#/archived", newproj: () => "#/project/new", homeCustom: () => "#/home/custom", colab: () => "#/colab",
            host: id => "#/host-drw/" + encodeURIComponent(id),
            ext: (id = "") => id ? "#/ext/" + encodeURIComponent(id) : "#/ext/new",
            extShare: id => "#/ext/share/" + encodeURIComponent(id),
            pool: (id = "") => id ? "#/pool/edit/" + encodeURIComponent(id) : "#/pool/new",
            help: (sec = "") => sec ? "#/help/" + encodeURIComponent(sec) : "#/help"};
let DKEY = null, DLAST = "";
const dHead = (av, title, sub, right = "", mark = "", status = "") => { const b = dBack(), hov = !matchMedia("(hover: none)").matches;
  return `<header class="dh">${b ? `<button type="button" class="btn mini-btn dback-btn" data-dback aria-label="返回${esc(b)}"${hov ? " " + tip(`返回「${b}」`) : ""}>${icon("chevl")}<span>返回${esc(b)}</span></button>` : ""}${av}
  <div class="fc-t"><span class="fc-n"><b>${title}</b>${mark}</span>${sub ? `<span class="sm mut">${sub}</span>` : ""}${status}</div>${right}
  <button class="ib" data-dclose aria-label="关闭"${hov ? " " + tip("关闭（Esc）") : ""}>${icon("x")}</button></header>`; };
// 全站唯一抽屉返回名称表（#769，配合 core.js DSTACK 返回栈）：覆盖所有抽屉类型
function dBackLabel(hash) {
  const d = hash && route(hash).drw;
  if (!d) return "";
  if (d.k === "ext") return !d.id ? "接入主机" : d.mode === "share" ? "共享设置" : d.id;
  if (d.k === "newproj") return "新项目";
  if (d.k === "proj") return D.projects.find(x => x.id === d.id)?.title || "项目管理";
  if (d.k === "pool") return d.id ? `算力池 ${d.id}` : "新建算力池";
  if (d.k === "host") return D.hosts.find(x => x.id === d.id)?.label || d.id;
  if (d.k === "srv") return srvById(d.id)?.holder || d.id;
  if (d.k === "auto") return "自动运维";
  if (d.k === "renew") return "批量续租";
  if (d.k === "new") return "开新的";
  if (d.k === "colab") return "我的 Colab";
  if (d.k === "arch") return "已归档";
  if (d.k === "homecust") return "自定义总览";
  if (d.k === "help") return "使用说明";
  return d.id === "+" ? "新的人" : (d.id || "");
}
const dBack = () => {
  const h = DSTACK.length ? DSTACK[DSTACK.length - 1] : null;
  return !h || h === location.hash ? "" : dBackLabel(h);
};
const dNav = (ids, id) => { const hov = !matchMedia("(hover: none)").matches;
  return ids.length > 1 && ids.includes(id) ? `<span class="dnav"><button class="ib" data-dnav="-1" aria-label="上一个"${hov ? " " + tip("上一个（←）") : ""}>${icon("chevl")}</button><button class="ib" data-dnav="1" aria-label="下一个"${hov ? " " + tip("下一个（→）") : ""}>${icon("chevr")}</button></span>` : ""; };
const dSec = (title, body, extra = "", id = "") => `<section class="card"${id ? ` id="${id}"` : ""}><div class="chd wrap"><b>${title}</b>${extra}</div>${body}</section>`;
const kvHtml = kv => `<div class="kv">${kv.map(([k, v]) => `<span>${k}</span><span>${v}</span>`).join("")}</div>`;
const fSum = v => v?.n ? [...["job", "keepalive", "idle", "unknown", "down", "lent"].filter(k => v.frac[k] >= 0.01).map(k => `${PSN[k]} ${fpct(v.frac[k])}`), `可共享 ${fpct(v.share)}`,
  v.util_job != null ? `实验时利用率 ${Math.round(v.util_job)}%` : ""].filter(Boolean).join(" · ") + ` <span class="mut">（有数据 ${v.hours} 小时）</span>` : `<span class="mut">还没有数据</span>`;
const fErr = () => FERR ? `<div class="rn-err">${esc(FERR)}</div>` : "";
/* ---------- 借用（borrow.py）：借来的组内服务器、换给自己借来的自用主机 ---------- */
let BMSG = null;   // 借用刚做完的说明 {id, msg}
const borrowOf = x => x?.borrow?.since && !x.borrow.returned ? x.borrow : null;    // 组内服务器上记的借用（还没还的；since、until、returned 都是 epoch 秒）
const hostBorrow = x => D.hosts.find(e => e.id === x.id)?.borrow || {...borrowOf(x), holder: x.holder};   // borrow.check 算好的：截止、要还了、对方在用
// 借卡弹窗里给对方留多少的那句：勾了说好不用（要有约定时间）换成那一句，不再接“按近 7 天推荐、超出的部分不放”
function borrowSay(x, B) {
  const aw = B.away && whenT(B.until);
  return aw ? `${esc(keepText({...x.reserve, away: aw}))}。正在跑的照常跑完；真撞上容器内存上限时先杀我们的，被挤掉的重新排队。`
    : `${esc(keepText({...x.reserve, hold: !!x.using}))}：按 ${esc(x.holder)} 近 7 天空着或轻用时的用量推荐（这些时候最多用到显存 ${x.reserve.peak.vram} GiB、内存 ${x.reserve.peak.ram} GiB、CPU ${x.reserve.peak.cpu} 核）。
      对方超出的部分不放新任务；正在跑的照常跑完，快撞上限时提醒你和这人商量；真撞上容器内存上限时先杀我们的，被挤掉的重新排队。`;
}
// 借卡弹窗里跟着约定时间与勾选就地变的（焦点还在控件上，render(false) 会被 selecting 跳过）：说明句、「说好不用」能不能勾
function borrowSync() {
  const x = srvById(POP.id), say = document.getElementById("bfsay"), ck = document.getElementById("bfaway");
  if (say && x?.reserve) say.innerHTML = borrowSay(x, POP);
  if (ck) { ck.disabled = !POP.until; document.getElementById("bfawayno").hidden = !!POP.until; }
}
// 借来用、改约定的表单（在按钮旁的弹窗里，输入记在 POP：sel 给哪些项目、until 输入框里的时间、ok、busy、err）
function borrowForm(x) {
  const B = POP, edit = !!borrowOf(x), ps = D.projects || [];
  const rule = `约定时间前跑不完的任务不放行；到点不停正在跑的，跑完自动还回去、开保活。${x.lease_end ? `${esc(x.holder)} 的租期 ${ts(x.lease_end)} 到期，最晚截止到它前 1 小时。` : ""}`;
  return `<div class="rn-note">${edit ? `<b>改约定</b>：${rule}` : `<b>借 ${esc(x.holder)} 的这台</b>给自己的项目跑：在上面拉起 worker（环境与数据在共享盘上），平台作业还是 ${esc(x.holder)} 的。
      <span class="sm mut">${rule}</span>`}</div>
    <div class="rn"><span class="sm">给哪些项目用</span>${ps.map(p => `<label class="sm"><input type="checkbox" data-bfor="${esc(p.id)}" ${B.sel.has(p.id) ? "checked" : ""}> ${esc(p.title || p.id)}</label>`).join("")}
      <span class="sm mut">都不勾就是自己的项目都能用</span></div>
    ${whenPick("fbuntil", "约定还的时间", B.until, "不约定", `不约定：只按对方租期截止${x.lease_cut ? `（${tsNear(x.lease_cut)}）` : ""}`, {fresh: B.wnow, cap: x.lease_cut})}
    ${edit || !x.reserve ? "" : `<div class="sm mut" id="bfsay">${borrowSay(x, B)}</div>`}
    <label class="sm pop-ck"><input type="checkbox" id="bfaway" data-baway ${B.away && B.until ? "checked" : ""} ${B.until ? "" : "disabled"}> ${esc(x.holder)} 说好约定时间前不用：不给这人留余量，空着的都能用<span class="mut" id="bfawayno" ${B.until ? "hidden" : ""}>（说好不用要有个时限：先选约定时间）</span></label>
    ${edit ? "" : `<label class="sm pop-ck"><input type="checkbox" data-bok ${B.ok ? "checked" : ""}> 已和 ${esc(x.holder)} 说好</label>`}
    ${edit || !x.using ? "" : `<label class="sm pop-ck"><input type="checkbox" data-blight ${B.light ? "checked" : ""}> ${esc(x.holder)} 在轻用（${esc(x.using)}），也借</label>`}
    ${B.err ? `<div class="rn-err">${esc(B.err)}</div>` : ""}`;
}
const borrowGo = x => { const B = POP, edit = !!borrowOf(x);
  return `<button class="btn pri" data-fop="bgo" data-id="${esc(x.id)}" ${(edit || (B.ok && (!x.using || B.light))) && !B.busy && !fops().op?.active ? "" : "disabled"} ${edit ? "" : tip("在后台做，进度显示在这台的抽屉里：先探一次（对方空着，或轻用且勾了「也借」），查共享盘与 Python，写进主机清单、下指令（带给对方留的量），再拉起 worker")}>${B.busy ? (edit ? "正在保存…" : "正在开始…") : edit ? "保存" : "借来用"}</button>`; };
// 借来用（组内服务器抽屉）、改约定（借用的按钮）：点了在按钮旁弹出表单，缺省是现在的约定
const borrowPop = (x, btn) => { const open = popIs("bor", x.id); return popConfirm(btn, open, open ? borrowForm(x) : "", open ? borrowGo(x) : "", true); };
function borrowSec(x) {
  const b = borrowOf(x);
  if (!b) return BMSG?.id === x.id ? dSec("借用", `<div class="rn-state">${esc(BMSG.msg)}</div>`) : "";
  if (D.fleet?.scope === "self") {
    const say = `${b.by ? `已借给 ${b.by}` : "已借出"}${b.returning ? "（不再放新任务，在跑的跑完就还）" : ""}`;
    const kv = [["借出", ts(b.since)], ...(b.by ? [["借用人", esc(b.by)]] : []),
      ["约定还", b.until ? tsNear(b.until) : "没约定"]];
    return dSec("借用", `<div class="rn-state">${esc(say)}</div>` + kvHtml(kv));
  }
  const hb = hostBorrow(x), run = hostRun(x), wd = D.hosts.find(e => e.id === x.id)?.status?.watchdogs || {};
  const wdt = ws => ws.map(w => `PID ${w.pid}（${w.cmd}：${w.why}）`).join("、");   // worker 找到的保活看门狗
  const kv = [["借来", ts(b.since)], ...(b.by ? [["借用人", esc(b.by)]] : []), ["约定", b.until ? tsNear(b.until) : "没约定"], ["截止", hb.cutoff ? `${tsNear(hb.cutoff)} <span class="mut">${esc(hb.why || "")}</span>` : "—"],
    ["给", b.for ? b.for.map(esc).join("、") : "自己的项目"], ["在跑", run.length ? run.map(j => esc(j.name)).join("、") : `<span class="mut">没有任务</span>`],
    ...hb.keep ? [[hb.keep.away ? "说好不用" : "给对方留", esc(keepText(hb.keep, true)) + (hb.other ? ` <span class="mut">对方此刻：显存 ${mb2g(Object.values(hb.other.vram || {}).reduce((a, v) => a + v, 0))} GiB、内存 ${hb.other.ram ?? "—"} GiB、CPU ${hb.other.cpu ?? "—"} 核</span>` : "")]] : [],
    ...wd.frozen?.length || wd.seen?.length ? [["看门狗", [wd.frozen?.length ? `暂停着（还卡时恢复）：${esc(wdt(wd.frozen))}` : "",
      wd.seen?.length ? `<span class="mut">找到、没动：${esc(wdt(wd.seen))}</span>` : ""].filter(Boolean).join("<br>")]] : []];
  const dh = DH.host(x.id);
  const btns = !LIVE ? "" : `<div class="rn"><button type="button" class="btn" data-drw="${esc(dh)}">调度与任务详情</button><a class="btn" href="#/host/${encodeURIComponent(x.id)}">完整主机页</a>${borrowBtns(x)}</div>`;
  const downTip = x.state === "down" ? `<div class="rn-state bad">这台已掉线，ssh 连不上时无法直接归还或续租：若怀疑作业已被平台停掉，先在平台服务器页点「与平台核对」，确认作业不在运行后会自动按已停归还，之后即可续租。</div>` : "";
  return dSec("借用", `<div class="rn-state${hb.back?.length || hb.overdue ? " bad" : ""}">${esc(borrowText(hb, D.generated))}</div>`
    + downTip + (BMSG?.id === x.id ? `<div class="sm mut">${esc(BMSG.msg)}</div>` : "") + kvHtml(kv) + btns, helpTip("scm_borrow"));
}
// 按钮旁的小弹窗：点按钮在它下面弹出说明与「确认 / 取消」，同一时间只开一个（POP 记着是哪个）。点外面或按 Esc 等于取消（closePop）；
// 里面有输入的（表单、验证码：keep）点外面不关，只认 Esc 与「取消」。btn：触发按钮；open：开着；body：说明或表单；go：确认按钮。
// 宽屏：弹窗超出所在区域（抽屉、主内容区，再与视口取交）左右边时 fitPops 往回挪。窄屏（≤860）弹窗贴在屏幕底部（CSS 定 position: fixed），fitPops 只量软键盘
// 占掉的高度（--kb）与看得见的高度（--vvh），弹窗随之上移、变矮，确认键不被键盘挡住
let POP = null;    // 开着的弹窗 {k: 哪种, id: 哪台, ack: 勾了「可以中断」}；借用表单的输入也记在这里
let POP_LOCK = false, POP_LOCK_T = 0;   // 移动端 .pop 输入聚焦时按下弹窗内按钮：短时锁定底栏与 --kb，防第一下 click 因失焦位移被吞（#750）
const POP_IN_SEL = "input:not([type=checkbox]):not([type=radio]), textarea";
const POP_ACT_SEL = '.pop button, .pop [data-fop], .pop [data-pop-x], .pop [data-when], .pop [role="button"]';
function isPopTapAct(target) {
  const ae = document.activeElement, p = ae?.closest?.(".pop");
  if (!p || !ae.matches?.(POP_IN_SEL)) return false;
  const act = target?.closest?.(POP_ACT_SEL);
  return !!(act && act !== ae && act.closest(".pop") === p);
}
function popTapLock() {
  POP_LOCK = true;
  if (POP_LOCK_T) { clearTimeout(POP_LOCK_T); POP_LOCK_T = 0; }
  document.body?.classList?.add("pop-tap-lock");
}
function popTapUnlock(delay = 0, refit = true) {
  if (POP_LOCK_T) { clearTimeout(POP_LOCK_T); POP_LOCK_T = 0; }
  if (!POP_LOCK) return;
  const done = () => {
    POP_LOCK = false; POP_LOCK_T = 0;
    document.body?.classList?.remove("pop-tap-lock");
    if (refit) fitPops();
  };
  if (delay > 0) POP_LOCK_T = setTimeout(done, delay);
  else done();
}
const popIs = (k, id) => POP?.k === k && POP.id === id;
function popClose() { POP = null; if (FCAP?.pop) FCAP = null; popTapUnlock(0, false); }      // 弹窗里取的验证码随弹窗作废（批量续租抽屉里验证码的「取消」同样经它）
function popToggle(k, id, extra = {}) { const same = popIs(k, id); popClose(); if (!same) POP = {k, id, ack: false, ...extra}; }   // 再点一下收起
const popX = `<button type="button" class="btn" data-fop="popx" data-pop-x>取消</button>`;
const popConfirm = (btn, open, body, go, keep = false) => `<div class="popw">${btn}${open ? `<div class="pop${keep ? " keep" : ""}" role="dialog">${body}${go == null ? "" : `<div class="pop-b">${go}${popX}</div>`}</div>` : ""}</div>`;
const closePop = (all = true) => document.querySelector(`.pop${all ? "" : ":not(.keep)"} [data-pop-x]`)?.click();
// 弹窗里选一个将来的时刻（借卡的约定、改约定、优先的到期都用它）：日期框（type=date）+ 时、分两个下拉（分按 5 分钟一档；已有的值不在档上时另加它那一分），
// 下面一排小签：「现在」、往后加的相对量（在当前的值上累加，可连点）、清空（不约定、无期限）；再一句“到几点、还有多久”（tsNear、dur）。
// 不用 datetime-local：有的浏览器只弹日期、时分要手打（Issue #26）。
// 值记在 POP.until：完整的是 dtLocal 的写法（YYYY-MM-DDTHH:MM），空串是不约定，没填完的是缺了几段的同一写法（如 "T15:25"）；提交时经 whenT 换成 epoch 秒。
// 刚打开或点了「现在」时值是下一个 5 分钟档（whenNow），POP.wnow 为真：说明行写“请选一个将来的时刻”（不标红），点确认时照样拦下；手改或点 + 就清掉。
// o.fresh：上面的 POP.wnow；o.cap：最晚截止（借用是对方租期截止），晚于它的说明行写按它截止。
// 过去的、没填完的（日期只填一半时 value 为空、validity.badInput 为真，不能当成不约定）控件与说明行标红，点确认时 whenStop 拦下
const dtLocal = t => { if (!t) return ""; const d = new Date(t * 1000); return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`; };   // epoch 秒 → 控件的值
const whenT = v => { const t = v ? new Date(v).getTime() / 1000 : NaN; return t > 0 ? t : null; };
const whenHalf = v => !!v && !/^\d{4}-\d\d-\d\dT\d\d:\d\d$/.test(v);   // 没填完：日期、时、分缺了几段
const whenPast = v => !!v && !(whenT(v) > Date.now() / 1000);       // 填了、但没填完或已经过去
function whenNow() {                                                 // 现在（取整到分）的下一个 5 分钟档：控件的缺省值，也是「现在」小签
  const d = new Date(), m = d.getMinutes() + (d.getSeconds() || d.getMilliseconds() ? 1 : 0);
  d.setMinutes(Math.ceil(m / 5) * 5, 0, 0);
  return d.getTime() / 1000;
}
const whenInit = t => t ? {until: dtLocal(t), wnow: false} : {until: dtLocal(whenNow()), wnow: true};   // 打开弹窗时：已有的约定照旧，没有的从现在起
const WHEN_ADD = [["+1 小时", 1], ["+3 小时", 3], ["+1 天", 24], ["+3 天", 72]];   // 往后加的小签（小时）
function whenAdd(v, h) {                                             // 在当前的值上往后加 h 小时；空着、没填完、已经过去的从现在（下一个 5 分钟档）加
  const d = new Date(1000 * (whenPast(v) || !v ? whenNow() : whenT(v)));
  d.setHours(d.getHours() + h);
  return dtLocal(d.getTime() / 1000);
}
const whenBlur = () => { const a = document.activeElement; if (a?.closest?.(".when")) a.blur(); };   // 弹窗经回车或异步操作关掉后时刻控件失焦（点击的由 common.js 统一失焦）：焦点留在里面时 render(false) 被「正在操作」（editing）挡住
function whenTap(k) {                                               // 点了小签（data-wq / data-add）：「现在」回到下一个 5 分钟档，+ 在当前的值上往后加（可连点），清空的是不约定 / 无期限（时刻控件已由 common.js 的点击处理失焦，好重画）
  POP.until = k.add ? whenAdd(POP.until, +k.add) : k.wq === "now" ? dtLocal(whenNow()) : "";
  POP.wnow = k.wq === "now"; POP.err = null;
}
function whenSay(v, none, o = {}) {
  const t = whenT(v), now = Date.now() / 1000;
  return whenHalf(v) ? `<span class="bad">没填完：日期和时分都要选，或点「${esc(o.empty || "")}」</span>` : !v ? `<span class="mut">${esc(none)}</span>`
    : o.fresh ? `<span class="${o.stop ? "bad" : "mut"}">请选一个将来的时刻：点上面的 +1 小时、+1 天往后加（可连点），或改日期和时分</span>`
    : t <= now ? `<span class="bad">${tsNear(t)} 已经过去了，换一个更晚的时刻</span>`
    : `到 <b>${tsNear(t)}</b>，还有 ${dur(t - now)}` + (o.cap && t > o.cap ? `<span class="mut">；晚于 ${tsNear(o.cap)}（租期截止），按它截止</span>` : "");
}
const whenBad = (v, o) => whenHalf(v) || (o.fresh ? !!o.stop : whenPast(v));    // 控件标红：没填完、已经过去；停在「现在」的只在点确认被拦下时标红
function whenPick(id, label, v, empty, none, o = {}) {
  const [, d = "", h = "", m = ""] = /^([\d-]*)T(\d*):(\d*)$/.exec(v || "") || [];
  const mins = Array.from({length: 12}, (_, i) => pad(i * 5)).concat(m && +m % 5 ? [m] : []).sort();
  const sel = (sfx, vals, cur, name) => `<select id="${id}-${sfx}" class="when-in when-t" aria-label="${name}">${cur ? "" : `<option value="" selected>--</option>`}${
    vals.map(x => `<option${x === cur ? " selected" : ""}>${x}</option>`).join("")}</select>`;
  const chip = (text, attr, on, cls = "") => `<button type="button" class="wq${cls}${on ? " on" : ""}" data-when="${id}" ${attr}>${esc(text)}</button>`;
  return `<div class="when${whenBad(v, o) ? " bad" : ""}"><label class="sm" for="${id}">${label}</label>
    <div class="when-row"><input type="date" id="${id}" class="when-in when-d" min="${dtLocal(Date.now() / 1000).slice(0, 10)}" value="${esc(d)}">
      ${sel("h", Array.from({length: 24}, (_, i) => pad(i)), h, "时")}<span class="mut">:</span>${sel("m", mins, m, "分")}</div>
    <div class="wqs">${chip("现在", `data-wq="now" ${tip("回到现在（下一个 5 分钟），再点 + 往后加")}`, o.fresh)}${WHEN_ADD.map(([text, n]) => chip(text, `data-add="${n}"`, false)).join("")}${chip(empty, `data-wq="clr"`, !v, " clr")}</div>
    <div class="when-say" data-none="${esc(none)}" data-empty="${esc(empty)}" data-cap="${o.cap || ""}">${whenSay(v, none, o)}</div></div>`;
}
function whenRead(box) {                                             // 从控件拼出值；日期只填了一半（badInput）的那段当作没填
  const [d, h, m] = box.querySelectorAll(".when-in");
  return !d.value && !h.value && !m.value && !d.validity?.badInput ? "" : `${d.validity?.badInput ? "" : d.value}T${h.value}:${m.value}`;
}
function whenInput(el) {                                             // 改了日期、时或分：空着的另外几段从现在（下一个 5 分钟档）补上，值记进 POP，说明行就地跟上，不重画
  const box = el.closest(".when"), parts = [...box.querySelectorAll(".when-in")];
  if (el.value && parts.some(p => !p.value)) {
    const [, d, h, m] = /^(.*)T(\d\d):(\d\d)$/.exec(dtLocal(whenNow()));
    parts.forEach((p, i) => { if (!p.value && !p.validity?.badInput) p.value = [d, h, m][i]; });
  }
  if (POP) { POP.until = whenRead(box); POP.wnow = false; POP.err = null; }
  whenSync(box);
  if (POP?.k === "bor") borrowSync();
}
function whenSync(box, o = {}) {                                     // 说明行、红框与选中的小签就地跟上（o.fresh、o.stop 同 whenSay）
  const v = whenRead(box), say = box.querySelector(".when-say");
  say.innerHTML = whenSay(v, say.dataset.none, {...o, empty: say.dataset.empty, cap: +say.dataset.cap || null});
  box.classList.toggle("bad", whenBad(v, o));
  for (const c of box.querySelectorAll(".wq")) c.classList.toggle("on", c.dataset.wq === "now" ? !!o.fresh : c.dataset.wq === "clr" && !v);
}
function whenStop(id, v, fresh) {                                    // 提交前：没填完、已经过去、还停在「现在」的拦下（返回 true），就地标红并聚焦；说明行就是提示，不另写红字
  const el = document.getElementById(id);
  if (!el?.validity?.badInput && !whenHalf(v) && !fresh && !whenPast(v)) return false;
  const box = el?.closest?.(".when");
  if (box) { whenSync(box, {fresh, stop: true}); el.focus?.(); }
  return true;
}
// 平台操作（续租一台、关机）的弹窗：先说明与确认；没登录时点确认后弹窗里换成输验证码（FCAP.pop），输完开始，进度在操作面板
function opPop(k, x, btn, ask, go) {
  const open = popIs(k, x.id), cap = open && FCAP?.pop;
  return popConfirm(btn, open, !open ? "" : cap ? capBox() : ask(), cap ? null : open ? go() : "", cap);
}
function fitPops() {
  if (POP_LOCK) return;                                            // 手指正按在 .pop 按钮上：暂缓更新 --kb 与位置，等 click 触发或抬手解锁后再量（#750）
  const vv = window.visualViewport, root = document.documentElement.style;
  if (vv) { root.setProperty("--kb", `${Math.max(0, Math.round(innerHeight - vv.height - vv.offsetTop))}px`); root.setProperty("--vvh", `${Math.round(vv.height)}px`); }
  for (const p of document.querySelectorAll(".pop")) {
    p.style.left = p.style.right = p.style.top = p.style.bottom = "";                               // 每次从没挪过的位置量：宽屏挪过又转到窄屏的，不留着盖过贴底的样式
    if (getComputedStyle(p).position === "fixed") continue;          // 窄屏贴底的不挪
    // 所在区域（抽屉、主内容区）与视口取交，左右各留 8px：超出右边往左挪，超出左边往右挪（两边都超出时贴左）。
    // 统一改 left（right: auto）：向左开（right: 0）与向右开（.pop-l，left: 0）的都挪得动（#143）
    const a = (p.closest(".db") || document.getElementById("main")).getBoundingClientRect(), r = p.getBoundingClientRect();
    const lo = Math.max(a.left, 0) + 8, hi = Math.min(a.right, document.documentElement.clientWidth || innerWidth) - 8;
    const dx = Math.max(lo - r.left, Math.min(0, hi - r.right));
    const anchor = p.parentElement?.getBoundingClientRect(), bottom = window.visualViewport?.height || innerHeight;
    if (anchor && r.bottom > bottom - 8 && anchor.top > bottom - anchor.bottom) {
      p.style.top = "auto"; p.style.bottom = "calc(100% + 6px)";
    }
    if (dx) { p.style.left = `${p.offsetLeft + dx}px`; p.style.right = "auto"; }
  }
}
// 这一台上 worker 在跑的任务（去掉占位）：借用节、自用主机的 worker 节、借用按钮的确认共用
const hostRun = x => (D.hosts.find(e => e.id === x.id)?.status?.running || []).filter(j => !j.hold);
// 借用的操作按钮（组内服务器抽屉与主机页共用）：改约定（弹出表单）、跑完就还 ↔ 撤销还（原地换，还掉之前能撤）、现在停（不能撤）。
// 跑完就还、现在停先在按钮旁确认；过了约定时间的撤不了（下一轮又会要还），要先改约定。正在停下的不出按钮
function borrowBtns(x) {
  if (!canOps()) return opsNote();
  const b = hostBorrow(x), dis = fops().op?.active ? "disabled" : "", who = esc(x.holder);
  const run = hostRun(x), names = run.map(j => projName(j.project) + esc(j.name)).join("、"), past = b.cutoff && D.generated >= b.cutoff;
  const hh = D.hosts.find(e => e.id === x.id), aff = affects(hh), left = lwLeft(hh, x.holder);
  const btn = (act, cls, ic, text, hint) => `<button class="btn ${cls}" data-fop="${act}" data-id="${esc(x.id)}" ${dis} ${tip(hint)}>${icon(ic)}${text}</button>`;
  const go = (now, text) => `<button class="btn pri${now ? " dz" : ""}" data-fop="bretgo" data-id="${esc(x.id)}" ${dis}>${text}</button>`;
  if (b.now) return "";
  const ret = !b.returning ? popConfirm(btn("bret", "", "flag", "跑完就还", "不再放新任务，正在跑的跑完后自动还回去、开保活；还掉之前可以撤销"), popIs("bret", x.id),
      `不再放新任务，${run.length ? `${names} 跑完后` : "现在没有任务在跑，下一轮采集就"}还给 ${who}、开保活。还掉之前可以撤销。` + aff + left, go(false, "跑完就还"))
    : btn("bkeep", "undo", "undo", "撤销还", past ? "已过约定时间：先改约定到更晚，再撤销" : "照常放新任务，不还了");
  const now = popConfirm(btn("bnow", "danger", "stop", "现在停", "正在跑的按各自的停法停下，停完就还；不能撤销"), popIs("bnow", x.id),
    `${run.length ? `${names} 按各自的停法停下，这格白跑` : "现在没有任务在跑"}，停完就还给 ${who}。不能撤销。` + aff + left, go(true, "停下并还"));
  return borrowPop(x, btn("bedit", "", "pencil", "改约定", "改约定还的时间、给哪些项目用")) + ret + now;
}
const BACTS = new Set(["bpick", "bedit", "bgo", "bret", "bnow", "bretgo", "bkeep"]);
async function borrowAct(act, id) {
  const x = srvById(id);
  if (act === "bpick" || act === "bedit") {
    const b = borrowOf(x);
    return popToggle("bor", id, {sel: new Set(b?.for || []), ...b && !b.until ? {until: ""} : whenInit(b?.until), ok: false, light: true, away: !!b?.away});   // 改没约定的借用：缺省照旧不约定
  }
  if (act === "bret" || act === "bnow") return popToggle(act, id);
  const B = POP;
  try {
    if (act === "bgo") {
      if (whenStop("fbuntil", B.until, B.wnow)) return;
      B.busy = true; B.err = null; render(false);
      const body = {id, until: whenT(B.until), for: [...B.sel], ok: B.ok, light: B.light, away: !!(B.away && whenT(B.until))};
      if (!borrowOf(x)) { OPS = await fleetPost("borrow", body); POP = null; pollOps(); return; }    // 借来用在后台跑：进度和别的组内操作一样显示在抽屉顶上
      BMSG = {id, msg: (await fleetPost("borrow", body)).msg};
    } else BMSG = {id, msg: (await fleetPost("borrow_return", act === "bkeep" ? {id, cancel: true} : {id, now: B?.k === "bnow"})).msg};
    POP = null;
    await collectNow(true);
  } catch (e) { if (act === "bgo" && POP) { POP.busy = false; POP.err = e.message || String(e); } else { POP = null; FERR = e.message || String(e); } }
}
function srvDrawer(id) {
  const x = srvById(id), op = fops().op;
  if (!x) {                                            // 换人落到别的端口、或已从清单删掉：进度还在就接着给看
    const pr = op?.steps && (op.ids || []).includes(id) ? `<div class="card" id="fpanel">${opProgress(op)}</div>` : "";
    return dHead(`<span class="fav">?</span>`, esc(id), "组内服务器里已经没有这一台") + `<div class="db">${pr || `<div class="card empty">可能换人时换到了别的端口，或已从主机清单删掉。</div>`}</div>`;
  }
  const now = D.generated, a = x.sample || {}, F = D.fleet, selfView = LIVE && ME && !ME.admin, P = selfView ? {} : fPanel(x), nh = holdCount(x.holder), cmd = `ssh -p ${x.port} ${x.ssh}`, ph = DH.person(x.holder);
  const head = dHead(`${pfav(x.holder, `<span class="cdot" style="background:${fDot(x)}"></span>`)}`, esc(x.holder),
    `${esc(fNode(x.ssh))}:${esc(x.port)} · ${fKind(x)}`, `<span class="fc-st">${fBusy(x) || fBadge(x)}</span>${dNav(srvOrder(), id)}`, gdIcon(x));
  let s = fleetAlertBox(fleetAlerts(true, false).filter(m => m.startsWith(fName(x))), false) + (P.h ? `<div class="card" id="fpanel">${P.h}</div>` : "") + fErr();
  const holderVal = selfView ? esc(x.holder) : `<a href="${esc(ph)}" data-drw="${esc(ph)}">${esc(x.holder)}</a>`;
  const kv = [["使用人", `${holderVal}${nh > 1 ? ` <span class="mut">共占 ${nh} 台</span>` : ""}${x.job && x.job !== x.holder ? ` <span class="mut">· 作业 ${esc(x.job)}</span>` : ""}`],
    ["连接", `<code>${esc(cmd)}</code> <button class="lnk" data-copy="${esc(cmd)}">复制</button>`], ["资源池", esc(x.pool || "—")]];
  const e = selfView ? {} : fops().boot?.[id] || {}, wk = x.guard?.status === "worker";
  const arBlk = autoRenewBlockText(x);
  kv.push(["租期", x.lease_end ? `${leaseHtml(x.lease_end)} <span class="mut">${ts(x.lease_end)} 到期</span>` : "—"]);
  if (arBlk) kv.push(["自动续租", `<span style="color:var(--warn)">${esc(arBlk)}</span>`]);
  kv.push(
    ["容器", x.started ? `已运行 ${dur(now - x.started)} <span class="mut">${ts(x.started)} 启动${e.created ? ` · 作业 ${esc(fcr(e.created))} 创建` : ""}</span>` : "—"],
    ["上次探测", x.last ? `<span ${tip(x.mine ? "worker 最近一次写状态的时刻（自用主机不另外探，每轮采集读 worker 状态）" : "最近一次只读探测")}>${ts(x.last)}</span>${x.error ? ` <span style="color:var(--bad)">${esc(x.error)}</span>` : ""}` : "还没探过"],
    ["保活守护", `${esc(guardText(x))}${wk || selfView ? "" : ` <a href="${DH.auto()}">设置</a>`}`]);
  if (x.mine) kv.push(["调度接入", "已在主机清单 [[hosts]] 单独配置"]);
  else if (x.manage) kv.push(["调度接入", `<span class="row wrap" style="gap:6px;align-items:center"><span>${esc(x.manage.why)}</span>${managePop(x, "drw")}</span>`]);
  const manNote = MAN.id === id && MAN.where === "drw" ? (MAN.msg ? `<div class="rn-state">${esc(MAN.msg)}</div>` : MAN.err && !popIs("fman-drw", id) ? `<div class="rn-err">${esc(MAN.err)}</div>` : "") : "";
  const btns = LIVE && !selfView ? `<div class="rn">${srvBtns(x)}</div>${PERR[id] ? `<div class="rn-err">${esc(PERR[id])}</div>` : ""}${RERR[id] ? `<div class="rn-err">${esc(RERR[id])}</div>` : ""}` : "";
  s += dSec("概况", kvHtml(kv) + manNote + btns) + borrowSec(x) + workerSec(x);
  s += srvNowSec(x) + srvWorkSec(x, {allowKaMark: true});
  const L = x.lw, hm = x.mine && D.hosts.find(e => e.id === x.id);
  if (L?.ok) s += dSec("本地盘", lwBlock(L, {started: x.started, loc: hm?.status?.storage?.local, why: x.mine ? "worker 还没扫到：限速轮流扫，开机后头一轮要一会儿"
    : borrowOf(x) ? "借用中不扫：扫出来的混着我们的" : L.used < 0.0625 ? "开机以来几乎没写" : "下一次探测时扫"}),
    `${helpTip("host_local_disk")}<span class="sm mut">续租、关机、换人、换节点前要挪的</span>`);
  s += weekSec(x);
  if (!selfView) {
    s += dSec("开机参数", Object.keys(e).length ? `<details class="dfold"><summary class="sm">${esc((e.image || "").split("/").pop() || "—")} · ${esc(e.src || "")} ${ts(e.t)}</summary>${kvHtml([["镜像", `<code>${esc(e.image || "—")}</code>`],
      ...(e.spec ? [["规格", esc(specName(x.pool, e.spec))]] : []),
      ["端口", esc(Object.entries(e.ports || {}).map(([p, c]) => `${p}→${c}`).join(" ") || "—")], ["配置", esc(`${e.cpu ?? "—"} 核 · ${e.memory ?? "—"} GB 内存 · ${e.disk ?? "—"} GB 硬盘 · ${e.gpu ?? "—"} 卡`)],
      ["IP", esc(e.ip || "—")], ["作业", `${esc(e.job || "—")}${e.job_id ? ` <span class="mut">id ${esc(e.job_id)}</span>` : ""}`], ["启动命令", `<code>${esc(e.run_cmd || "—（与平台核对时补存）")}</code>`],
      ...((e.volumes || []).length ? [["挂载", e.volumes.map(esc).join("<br>")]] : [])])}</details>` : `<div class="empty">暂无开机参数，请在「平台服务器」选项卡点「与平台核对」同步。</div>`);
    s += dSec("事件", recSlice({host: id}, 15));
  } else if (D.hosts.some(h => h.id === id)) {
    s += dSec("事件", recSlice({host: id}, 15));
  }
  return head + `<div class="db">${s}</div>`;
}
// 服务器抽屉的「近 7 天」：逐小时条与 7 / 30 天统计（组内服务器与自用主机共用）
function weekSec(x) {
  const ax = [];
  for (let k = 0; k < 168; k++) { const t = x.h0 + k * 3600; if (new Date(t * 1000).getHours() === 0) ax.push(`<span style="left:${100 * k / 168}%">${tsMD(t)}</span>`); }
  return dSec("近 7 天", `${hourStrip(x, true)}<div class="hax">${ax.join("")}</div>${fLegend()}${kvHtml([["近 7 天", fSum(x.s7)], ["近 30 天", fSum(x.s30)]])}`, `<span class="sm mut">每小块一小时，悬停看那一小时</span>`);
}
// 自用主机与已自动接入调度的组员服务器的「worker」节（借来的组内服务器的 worker 在「借用」节）：worker 在不在、在跑与排队、预备续租、主机页上的告警，链到主机页
function workerSec(x) {
  const h = (x.mine || x.manage?.on) && D.hosts.find(e => e.id === x.id);
  if (!h) return "";
  const run = hostRun(x), wait = h.status?.waiting || [], al = forUser(alertsOf(h)), rc = renewChip(h), dh = DH.host(x.id), hp = `#/host/${encodeURIComponent(x.id)}`;
  const kv = [["状态", x.error || !h.worker_up ? `<span style="color:var(--warn)">${esc(x.error || wkDownWord(h))}</span>` : `在写状态 <span class="mut">${dur(h.age || 0)} 前</span>`],
    ["在跑", run.length ? run.map(j => isOtherJob(j) ? "他人占用" : projName(j.project) + esc(j.name)).join("、") : `<span class="mut">没有任务</span>`],
    ["排队", wait.length ? `${wait.length} 个` : `<span class="mut">没有</span>`], ...rc ? [["续租", rc]] : [],
    ...al.length ? [["告警", `<a href="${esc(dh)}" data-drw="${esc(dh)}" style="color:var(--bad)" ${tip(al.join("\n"))}>${al.length} 条</a>`]] : []];
  return dSec("worker", kvHtml(kv) + `<div class="rn"><button type="button" class="btn" data-drw="${esc(dh)}">调度与任务详情</button><a class="btn" href="${hp}">完整主机页</a></div>`, `<span class="sm mut">任务、队列、资源曲线可在抽屉就地查看或展开完整页</span>`);
}
// 在一个池开新的：向导与进度放在这个抽屉里
function newDrawer(pool) {
  const o = fops(), op = o.op, P = fPanel(), info = o.pools?.[pool] || {};
  const h = P.h && !P.sid && P.pool === pool ? P.h : op?.steps && op.kind === "open" && op.pool === pool && !(op.ids || []).length ? opProgress(op) : "";
  return dHead(`<span class="fav">+</span>`, "开新的", esc(pool)) + `<div class="db">${h ? `<div class="card" id="fpanel">${h}</div>${fErr()}`
    : `<div class="card"><div class="rn-note">在这个池开一台：选人，端口自动挑；提交前连平台再核一次。</div>
      <div class="rn">${canOps() ? `<button class="btn pri" data-fop="wiz" data-kind="open" data-pool="${esc(pool)}" ${info.ref && !op?.active ? "" : "disabled"}>选人</button>` : opsNote()}</div>${fErr()}</div>`}</div>`;
}
