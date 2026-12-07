/* ---------- 临时指令、调度设置与事件 ---------- */
const OVR = {pause: "暂停", focus: "优先", drain: "drain 主机", deadline: "续租截止", guest: "借来的主机"};
const UNDO = {pause: "resume", focus: "unfocus", drain: "undrain"};
// 指令的目标：暂停、优先写项目（配色点 + 标题，悬停 id），借来的主机写只给哪些项目用
function ovrTarget(o) {
  return o.kind === "pause" || o.kind === "focus" || o.kind === "guest"
    ? o.target.split(",").filter(Boolean).map(id => `<b>${projName(id, {always: true}).trim()}</b>`).join("、") : `<b>${esc(o.target)}</b>`;
}
let OMSG = null, OMT = 0;
const omsg = m => { OMSG = m; clearTimeout(OMT); OMT = setTimeout(() => { OMSG = null; render(false); }, 30000); };
// 临时指令表单机撤销权限（#241、#396、#535）：单机 drain 仅管理员，单机 focus 管理员或有权使用该机的项目主人（POST /api/override/unfocus），单机 pause 管理员或符合 pauseMine 的项目主人（POST /api/override/resume）
function canOvrUndo(o) {
  if (!LIVE || !ME || o.global || !o.h?.id) return false;
  if (o.kind === "drain") return canWeight();
  if (o.kind === "focus") return !!o.target && canWrite(o.target) && (!!ME.admin || canUseHost(o.h.id));
  if (o.kind === "pause") return !!o.target && canWrite(o.target) && (!!ME.admin || (canUseHost(o.h.id) && pauseMine(o)));
  return false;
}
function ovrUndoPop(o) {
  const key = `${o.kind}:${o.h.id}:${o.target || ""}`, open = popIs("ovru", key);
  const hint = o.kind === "drain" ? "撤销这台主机的 drain 状态" : o.kind === "focus" ? "撤销该项目在这台主机上的优先" : "撤销该项目在这台主机上的暂停";
  const btn = `<button type="button" class="btn mini-btn undo" data-ovr="open" data-kind="${esc(o.kind)}" data-host="${esc(o.h.id)}" data-target="${esc(o.target || "")}" aria-haspopup="dialog" aria-expanded="${open}" ${tip(hint)}>撤销</button>`;
  const body = !open ? "" : (o.kind === "drain"
    ? `<b>撤销 ${esc(hostShort(o.h))} 的 drain？</b><div class="rn-note">该主机下一轮起恢复放行新任务。</div>`
    : o.kind === "focus"
    ? `<b>撤销 ${esc(pname(o.target))} 在 ${esc(hostShort(o.h))} 上的优先？</b><div class="rn-note">该主机下一轮起在同一人的项目之间按份额排。</div>`
    : `<b>撤销 ${esc(pname(o.target))} 在 ${esc(hostShort(o.h))} 上的暂停？</b><div class="rn-note">该主机下一轮起恢复放行此项目的新任务。</div>`)
    + (POP?.err ? `<div class="rn-err">${esc(POP.err)}</div>` : "");
  const go = !open ? "" : `<button type="button" class="btn pri" data-ovr="go" data-kind="${esc(o.kind)}" data-host="${esc(o.h.id)}" data-target="${esc(o.target || "")}" ${POP?.busy ? "disabled" : ""}>${POP?.busy ? "撤销中…" : "确认撤销"}</button>`;
  return popConfirm(btn, open, body, go);
}
async function ovrUndoAct(act, d = {}) {
  const kind = d.kind || "", host = d.host || "", target = d.target || "";
  if (kind !== "drain" && kind !== "pause" && kind !== "focus" || !host) return;
  const h = D.hosts.find(x => x.id === host);
  const row = h?.status?.overrides?.find(x => x.kind === kind && !x.global && (x.target || "") === target);
  if (!canOvrUndo({kind, target: target || null, by: row?.by, h: h || {id: host}})) return;
  const key = `${kind}:${host}:${target}`;
  if (act === "open") { popToggle("ovru", key); return render(false); }
  if (act !== "go" || !popIs("ovru", key) || POP.busy) return;
  POP.busy = true; POP.err = null; render(false);
  try {
    const url = kind === "drain" ? "api/override/undrain" : kind === "focus" ? "api/override/unfocus" : "api/override/resume";
    const body = kind === "drain" ? {target: host} : {target, hosts: [host]};
    const r = await postJSON(url, body);
    const j = await r.json().catch(() => ({}));
    if (!r.ok || (j.rc != null && j.rc !== 0)) throw new Error(j.error || (j.err || j.out || "").trim() || ("HTTP " + r.status));
    omsg((j.out || "").trim() || (kind === "drain" ? `已撤销 ${host} 的 drain` : kind === "focus" ? `已撤销 ${target} 的优先（${host}）` : `已恢复 ${target}（${host}）`));
    POP = null;
    return collectNow(true);
  } catch (e) {
    if (popIs("ovru", key)) { POP.busy = false; POP.err = e.message || String(e); }
    render(false);
  }
}
// 临时指令表（总览各主机合起来、主机页这一台）：项目级的暂停、优先（global，主机清单 [sched.*]，所有主机）主机写“全部”、撤销不带 --host；
// 只给这台下的撤销命令带 --host；单机 drain / pause 对有权用户给出直接撤销按钮，无权用户保留只读显示（#241）
function ovrTable(rows, showHost) {
  if (!rows.length) return (OMSG ? `<div class="rn-state" style="margin-bottom:6px">${esc(OMSG)}</div>` : "")
    + `<div class="empty">没有生效中的临时指令。</div>`;
  const canGlobalUndo = o => {
    if (!LIVE || !ME) return false;
    if (o.kind === "focus") return canWrite(o.target);
    if (o.kind === "pause") return canWrite(o.target) && (canWeight() || pauseMine(o));
    return false;
  };
  const undo = o => {
    if (o.global) return canGlobalUndo(o) ? `<span class="sm mut">可在调度卡撤销</span>` : `<span class="sm mut">联系管理员</span>`;
    if (canOvrUndo(o)) return ovrUndoPop(o);
    return `<span class="sm mut">联系管理员</span>`;
  };
  return (OMSG ? `<div class="rn-state" style="margin-bottom:6px">${esc(OMSG)}</div>` : "")
    + `<div class="scroll"><table class="ovrtbl${showHost ? "" : " no-host"}"><tr class="m-hd"><th>指令</th>${showHost ? "<th>主机</th>" : ""}<th>到期</th><th>撤销</th></tr>` + rows.map(o => `<tr>
    <td>${o.kind === "deadline" && o.target === "borrow" ? "约定归还" : o.kind === "deadline" && o.target === "lease" ? "租期截止" : `${OVR[o.kind] || esc(o.kind)} ${o.target ? ovrTarget(o) : ""}`}${o.now ? ` <span class="badge b-warn">立即停</span>` : ""}${o.keep ? ` <span class="sm mut">${esc(keepText(o.keep))}</span>` : ""}</td>
    ${showHost ? `<td class="nw">${o.global ? "全部" : esc(hostShort(o.h))}</td>` : ""}<td class="sm">${o.until ? tsNear(o.until) : "无期限"}${o.global && !showHost ? ` <span class="mut">· 所有主机</span>` : ""}</td>
    <td>${o.kind === "guest" || o.target === "borrow" ? `<span class="sm">还了就撤（看板按借用的约定下）</span>${o.at ? ` <span class="sm mut">截止 ${tsNear(o.at)}</span>` : ""}`
      : o.kind === "deadline" && o.target === "lease" ? `<span class="sm">随主机租期自动生效</span>${o.at ? ` <span class="sm mut">截止 ${tsNear(o.at)}</span>` : ""}`
      : o.kind === "deadline" ? `<span class="sm">主机页“取消预备”</span>${o.at ? ` <span class="sm mut">截止 ${tsNear(o.at)}</span>` : ""}` : undo(o)}</td></tr>`).join("") + `</table></div>`;
}

// 调度卡（总览）：放行规则一句话，各项目的份额（权重占比，按近期用了卡或此刻有任务的项目算）与近期用量占比、此刻占几张卡、排队与在等几个、
// 近 1 天平均等多久（D.sched，overview.sched_view）。权重在胶囊上点 −、+ 直接改（schedW）；加撤优先与暂停在按钮旁的弹窗里，输入记在 POP。都经 POST /sched/…（schedPost）。
// 优先、暂停（p.focus、p.paused）为 null 或 {until, hosts}：hosts 为 null 是项目级的（主机清单 [sched.focus]、[sched.pause]，所有主机），按钮撤的是它；
// 只在几台单独下的（labmon pause … --host）列出主机，徽标悬停写撤销命令
let SMSG = null;                   // 调度卡刚做完的说明
const wtxt = w => String(+(+w).toFixed(2));
const pname = id => projName(id, {always: true, plain: true}).trim();
const SFLAG = {focus: ["优先", "unfocus"], paused: ["暂停", "resume"]};
const flagHosts = f => f.hosts.map(h => hostShort(D.hosts.find(x => x.id === h) || {id: h})).join("、");
// 项目级暂停是不是看页面的人自己下的（快照 paused.by，#16）：普通用户只能恢复、改自己下的；没记是谁的当管理员下的
const pauseMine = f => !!f?.by && String(f.by).toLowerCase() === String(ME?.name || "").toLowerCase();
// 优先、暂停的说明：到期，或只在哪几台（单独下的）与撤销命令；暂停另写谁下的，普通用户恢复不了的写找管理员（项目级 #16；
// 按主机的 paused.by 是 {主机: 谁下的}，#27：不是他下的那几台不给命令）
function flagTip(k, p) {
  const f = p[k], [what] = SFLAG[k];
  const blocked = !f.hosts ? []
    : k === "focus" && canWrite(p.id) && !canWeight() ? f.hosts.filter(h => !canUseHost(h))
    : k === "paused" && f.by && canWrite(p.id) && !canWeight() ? f.hosts.filter(h => h in f.by && !pauseMine({by: f.by[h]}))
    : [];
  if (f.hosts) {
    if (!canWrite(p.id)) {
      return `只在 ${flagHosts(f)} 上单独下的${what}${f.until ? `，到 ${tsNear(f.until)}` : ""}；撤销请联系管理员`;
    }
    const mine = f.hosts.filter(h => !blocked.includes(h));
    const parts = [];
    if (mine.length) parts.push(`可在 ${flagHosts({hosts: mine})} 主机页的「临时指令」撤销`);
    if (blocked.length) parts.push(k === "focus" ? `${flagHosts({hosts: blocked})} 未开放给你，撤销请联系管理员` : `${flagHosts({hosts: blocked})} 上的不是你下的，撤销请联系管理员`);
    return `只在 ${flagHosts(f)} 上单独下的${what}${f.until ? `，到 ${tsNear(f.until)}` : ""}${parts.length ? "；" + parts.join("；") : ""}`;
  }
  return (f.until ? `到 ${tsNear(f.until)}` : "无期限") + "，所有主机（含之后加入的）"
      + (k !== "paused" ? "" : (f.by ? `；${f.by} 下的` : canWeight() ? "；没记是谁下的" : "") + (canWrite(p.id) && !canWeight() && !pauseMine(f) ? "：不是你下的，恢复找管理员" : ""));
}
const flagText = (k, p) => p[k].hosts ? `（只在 ${flagHosts(p[k])}）` : p[k].until ? `（到 ${tsNear(p[k].until)}）` : "";
const schSb = (p, act, cls, ic, text, hint) => `<button class="btn mini-btn ${cls}" data-sch="${act}" data-p="${esc(p.id)}" ${tip(hint)}>${ic ? icon(ic) : ""}${text}</button>`;
const schGo = (p, act, text) => `<button class="btn pri" data-sch="${act}" data-p="${esc(p.id)}" ${POP?.busy ? "disabled" : ""}>${POP?.busy ? "正在保存…" : text}</button>`;
const schErr = () => POP?.err ? `<div class="rn-err">${esc(POP.err)}</div>` : "";
// 一个项目的权重胶囊「权重 − ×1 +」（调度卡的权重格、项目「管理」抽屉的调度节同一个；#143、#280：不弹浮窗，点一下就改，点数值可内联输入）。
// −、+ 在 W_STEPS 的相邻档间走（set_weight 认 0 到 1000），现值不在档上的往最近的那一档走；到头的那个键禁用。
// 点击 −、+ 不锁按钮，立即乐观更新 SWB 并联动 schedOn / shareBar 的「应得份额」，连续点击按 W_DEBOUNCE_MS（350ms）防抖合并成一次 POST /sched/weight；
// 请求期间若用户又改了新值，旧请求回包（按 seq 核对）不覆盖新值；失败时回滚到上一次已确认权重并提示。写回成功后不强制 collectNow(true)，避免整页闪卡。
// 后端 sched_view 已优先合并主机清单 [sched.weight]，下次轮询快照确认后 swCur 自动收掉乐观值（最多留 W_HOLD_MS）。
const W_HOLD_MS = 5 * 60000;
const W_DEBOUNCE_MS = 350;
const W_STEPS = [0.1, 0.25, 0.5, 0.75, 1, 1.5, 2, 3, 4, 5, 6, 8, 10, 15, 20, 30, 50, 100, 200, 500, 1000];
const wStep = (w, d) => d < 0 ? W_STEPS.filter(s => s < w - 1e-9).pop() : W_STEPS.find(s => s > w + 1e-9);
const SWB = new Map();
let WED = null;                    // 正在内联输入权重的项目：{pid, val}
function swCur(p) {
  const e = SWB.get(p.id);
  if (e && !e.post && !e.timer && (Math.abs(p.w - e.w) < 1e-9 || Date.now() - e.t > W_HOLD_MS)) { SWB.delete(p.id); return null; }
  return e;
}
const swVal = p => { const e = swCur(p); return e ? e.w : p.w; };
function schedW(p) {
  const w = swVal(p), ed = canWeight() && WED?.pid === p.id;
  const b = (act, d, ch, what) => { const to = wStep(w, d);
    return `<button type="button" class="btn wb" data-sch="${act}" data-p="${esc(p.id)}" aria-label="权重${what}" ${to == null ? "disabled" : ""} ${tip(to == null ? `已是最${d < 0 ? "低" : "高"}的一档` : `${what}到 ×${wtxt(to)}`)}>${ch}</button>`; };
  const mid = !canWeight() ? `<b class="num">×${wtxt(w)}</b>`
    : ed ? `<input type="text" inputmode="decimal" class="num win" data-win="${esc(p.id)}" value="${esc(WED.val)}" aria-label="自定义权重（0 到 1000）" autocomplete="off">`
    : `<button type="button" class="num wval" data-sch="we" data-p="${esc(p.id)}" aria-label="输入权重" ${tip("点击直接输入自定义权重（0–1000，不含 0）")}>×${wtxt(w)}</button>`;
  return `<span class="flag wcap"><span class="k" ${tip("同一人的几个项目之间：近期用量除以它再比，小的先放，所以权重大的能在这人的份额里多用（不改这人和别人之间的份额）。没写的项目为 1；调整后自动保存，各主机约 1 分钟内按新权重放行")}>权重</span>`
    + (canWeight() ? b("wd", -1, "−", "调低") : "") + mid + (canWeight() ? b("wu", 1, "+", "调高") : "") + `</span>`;
}
// 一个项目的优先或暂停按钮（k：focus / paused）与弹窗（调度卡每行末尾、项目「管理」抽屉的调度节）：项目级的有了就换成撤销、恢复；暂停、恢复会给实验会话一条消息。
// 优先、撤销优先向项目主人与管理员开放（仅在同一人名下项目间排前，#535）；项目级暂停有了时，「恢复」只给管理员与下暂停的本人（pauseMine，#16）
function schedFlag(p, k) {
  const sb = (...a) => schSb(p, ...a), go = (...a) => schGo(p, ...a), err = schErr, glob = p[k] && !p[k].hosts;
  if (k === "paused" && glob && !canWeight() && !pauseMine(p[k])) return "";
  if (k === "focus") return glob ? popConfirm(sb("uf", "undo", "undo", "撤销优先", "各主机下一轮起按份额排"), popIs("su", p.id),
      `撤销 ${esc(pname(p.id))} 的优先：各主机下一轮起在同一人的项目之间按份额排。${err()}`, go("ufgo", "撤销优先"))
    : popConfirm(sb("f", "", "flag", "优先", "排到同一人不优先的项目前面（所有主机，含之后加入的），如截稿前；不越过别人的项目"), popIs("sf", p.id), !popIs("sf", p.id) ? "" :
      `<div class="rn-note"><b>${esc(pname(p.id))} 优先</b>：在所有主机上（含之后加入的）排到同一人不优先的项目前面；份额按人算，不越过别人的项目。不停正在跑的，只影响之后放谁。</div>
      ${whenPick("schu", "到期", POP.until, "无期限", "无期限：用完点「撤销优先」", {fresh: POP.wnow})}${err()}`, go("fgo", "优先"), true);
  return glob ? popConfirm(sb("ur", "undo", "play", "恢复", "各主机下一轮起照常放行它的任务"), popIs("sr", p.id),
      `恢复 ${esc(pname(p.id))}：各主机下一轮起照常放行它的任务。${err()}`, go("urgo", "恢复"))
    : popConfirm(sb("p", "", "pause", "暂停", "不再放行它的新任务（所有主机，含之后加入的）；正在跑的跑完"), popIs("sp", p.id), !popIs("sp", p.id) ? "" :
      `<div class="rn-note"><b>暂停 ${esc(pname(p.id))}</b>：所有主机（含之后加入的）不再放行它的新任务，正在跑的自然跑完。如需立即中止在跑任务，请在实验会话中操作。</div>
      ${whenPick("schp", "到期", POP.until, "无期限", "无期限：用完点「恢复」", {fresh: POP.wnow})}${err()}`, go("pgo", "暂停"), true);
}
const schedBtns = p => { const bs = [schedFlag(p, "focus"), schedFlag(p, "paused")].filter(Boolean); return bs.length ? `<span class="sched-acts">${bs.join("")}</span>` : ""; };
// 份额（调度卡、总览「项目与调度」与项目「管理」抽屉共用；#23 按人，#455 池成员权重，#797/#832 人层竞争期与项目层本人内部分配解耦）：
// - 全量活跃项目 on（用过卡、占着卡、排着队），全量活跃人数 n 与总权重 totW；
// - 竞争期活跃项目 con（有竞争期用量 puse > 0.005，或当前 contended 态在跑/排队），竞争期活跃人数 cn 与总权重 ctotW（合并后端匿名 cpeople_n/cpeople_w）；
// - 同一人（pk）的项目层 shareBar 只比本人名下多项目全量内部分配（p.use / myUse(pk) 对比 w / sw(pk)），单活跃项目收起项目条；
// - 人层 personBar 只比竞争期用量占比（puse / cuse_sum 对比 pw / ctotW），低于有效基数 CUSE_MIN_BASE（2 卡·时）时降噪为中性文字。
const pkOf = p => p.pk ?? null;
const pwOf = p => (typeof p?.pw === "number" && Number.isFinite(p.pw) && p.pw > 0) ? p.pw : 1;
const who = p => p.person || (p.pk ? "其他人" : "看板上没有的项目");
const CUSE_MIN_BASE = 2;
function schedOn() {
  const ps = D.sched?.projects || [], contended = !!D.sched?.contended;
  const on = ps.filter(p => p.use > 0.005 || p.cards || p.queued || p.waiting);
  const byPk = new Map();
  for (const p of on) { const k = pkOf(p); if (!byPk.has(k)) byPk.set(k, pwOf(p)); }
  const localN = byPk.size;
  const localW = [...byPk.values()].reduce((a, v) => a + v, 0);
  const n = Number.isInteger(D.sched?.people_n) && D.sched.people_n > 0 ? Math.max(D.sched.people_n, localN) : localN;
  const totW = typeof D.sched?.people_w === "number" && Number.isFinite(D.sched.people_w) && D.sched.people_w > 0
    ? Math.max(D.sched.people_w, localW) : (n > localN ? localW + (n - localN) : localW);
  const con = ps.filter(p => (p.puse || 0) > 0.005 || (contended && (p.cards || p.queued || p.waiting)));
  const cByPk = new Map();
  for (const p of con) { const k = pkOf(p); if (!cByPk.has(k)) cByPk.set(k, pwOf(p)); }
  const localCN = cByPk.size;
  const localCW = [...cByPk.values()].reduce((a, v) => a + v, 0);
  const cn = Number.isInteger(D.sched?.cpeople_n) && D.sched.cpeople_n >= 0 ? Math.max(D.sched.cpeople_n, localCN) : localCN;
  const ctotW = typeof D.sched?.cpeople_w === "number" && Number.isFinite(D.sched.cpeople_w) && D.sched.cpeople_w > 0
    ? Math.max(D.sched.cpeople_w, localCW) : (cn > localCN ? localCW + (cn - localCN) : localCW);
  const myOn = pk => on.filter(p => pkOf(p) === pk);
  const myUse = pk => ps.filter(p => pkOf(p) === pk).reduce((a, p) => a + (p.use || 0), 0);
  return {on, su: D.sched?.use_sum || 0, n, totW, con, cn, ctotW, contended,
          myOn, myUse,
          sw: pk => myOn(pk).reduce((a, p) => a + swVal(p), 0)};
}
// 几个人在用卡（调度卡按人分组、排位解释写不写人都看它）：近期在用的人超过一个
const schedPeople = () => schedOn().n > 1;
// 本人名下存在 ≥2 个活跃项目时才展示项目层内部分配条（#832）
function hasMultiProjShare(p) {
  if (!p) return false;
  const {on, myOn} = schedOn();
  return on.some(x => x.id === p.id) && myOn(pkOf(p)).length > 1;
}
function shareBar(p) {
  const {on, myOn, myUse, sw} = schedOn(), pk = pkOf(p);
  if (!on.some(x => x.id === p.id)) return `<span class="sm mut">近期没用卡</span>`;
  if (myOn(pk).length <= 1) {
    return `<span class="sm mut" ${tip(`${who(p)} 名下仅 1 个活跃项目（近期全量用量 ${g1(p.use)} 卡·时），无需在本人项目间再分配；跨人份额见人层竞争期条`)}>—</span>`;
  }
  const w = swVal(p), ws = sw(pk), pu = myUse(pk), u = pu > 0 ? 100 * p.use / pu : 0;
  const d = ws > 0 ? 100 * w / ws : null;
  return d == null ? `<span class="sm mut">近期没用卡</span>` : `<div class="row" style="flex-wrap:nowrap">${segBar([{w: u, bg: color(p.id)}], {
    cls: "bar thin", style: "flex:1;min-width:90px",
    tip: `${who(p)} 名下全量用量 ${g1(p.use)} / ${g1(pu)} 卡·时，占本人 ${Math.round(u)}%；权重 ${wtxt(w)}，本人内应得 ${Math.round(d)}%（${wtxt(w)} ÷ ${wtxt(ws)}）\n同一人的项目之间比全量用量 ÷ 权重（${g1(p.use / w)}），小的先放；跨人份额看上方人层竞争期条\n竖线是应得的位置`,
    marks: `<b class="due" style="left:${d}%"></b>`})}
    <span class="sm num nw">${Math.round(u)}% <span class="mut">/ ${Math.round(d)}%</span></span></div>`;
}
// 一个人的「已用 / 应得」（人层竞争期份额唯一实现，#797/#832）：
// 分子分母严格按竞争期用量（puse / cuse_sum），应得竖线分母仅计竞争期活跃人员（cn / ctotW）；
// cuse_sum == 0 显式提示独用免记账，低于 CUSE_MIN_BASE（2 卡·时）改中性文字避免小样本极度放大。
function personBar(ps) {
  const {su, con, cn, ctotW, contended} = schedOn(), csu = D.sched?.cuse_sum ?? su, use = ps[0].puse || 0, pw = pwOf(ps[0]);
  const inComp = ps.some(p => con.includes(p));
  if (csu <= 0.005) {
    if (contended && inComp) {
      return `<span class="sm mut num" ${tip(`${who(ps[0])} 刚进入多人竞争（当前累计 ${g1(use)} / ${g1(csu)} 卡·时，满 ${CUSE_MIN_BASE} 卡·时后展示比例条）\n人层仅在全池 ≥2 人在跑或排队时按动态切片记账，单人独用不攒人层债`)}>刚进入竞争 · ${g1(use)} / ${g1(csu)} 卡·时</span>`;
    }
    return `<span class="sm mut" ${tip(`${who(ps[0])} 近期无多人竞争（人层仅在全池 ≥2 人在跑或排队时按动态切片记账，单人独用免记人层账）`)}>暂无竞争（独用免记账）</span>`;
  }
  if (!inComp || !ctotW) {
    return `<span class="sm mut" ${tip(`${who(ps[0])} 近期仅单人独用，未参与多人竞争（不计入人层分母，独用免记人层账）`)}>未参与竞争（独用免记账）</span>`;
  }
  const d = 100 * pw / ctotW;
  const weighted = Math.abs(pw - 1) > 1e-6 || (cn > 0 && Math.abs(ctotW - cn) > 1e-6);
  const rule = weighted ? `人员权重 ×${wtxt(pw)}（占竞争期活跃 ${cn} 人总权重 ${wtxt(ctotW)} 的 ${Math.round(d)}%）` : `份额按人算，竞争期活跃的 ${cn} 人各应得 ${Math.round(d)}%`;
  if (csu < CUSE_MIN_BASE) {
    return `<span class="sm mut num" ${tip(`${who(ps[0])} 名下竞争期用量合计 ${g1(use)} / ${g1(csu)} 卡·时（低于 ${CUSE_MIN_BASE} 卡·时有效基数，暂不画百分比条）；${rule}\n人层仅在全池 ≥2 人在跑或排队时按动态切片记账，单人独用不攒人层债`)}>刚进入竞争 · ${g1(use)} / ${g1(csu)} 卡·时</span>`;
  }
  const u = 100 * use / csu;
  return `<div class="row" style="flex-wrap:nowrap">${segBar([{w: u, bg: "var(--muted)"}], {
    cls: "bar thin", style: "flex:1;min-width:90px",
    tip: `${who(ps[0])} 名下竞争期用量合计 ${g1(use)} / ${g1(csu)} 卡·时（含已归档的项目），占 ${Math.round(u)}%；${rule}\n人层仅在全池 ≥2 人在跑或排队时按动态切片记账，单人独用不攒人层债\n竖线是应得的位置`,
    marks: `<b class="due" style="left:${d}%"></b>`})}
    <span class="sm num nw">${Math.round(u)}% <span class="mut">/ ${Math.round(d)}%</span></span></div>`;
}
function mySchedGroup(ps) {
  if (!ps?.length) return [];
  const mePerson = String(ME?.fleet_person || "").trim().toLowerCase();
  if (mePerson) {
    const hit = ps.filter(p => String(p.person || "").trim().toLowerCase() === mePerson);
    if (hit.length) return hit;
    // 已绑定 fleet_person 的管理员若名下无匹配项目（仅有其他默认管理员/历史无主项目），绝不冒用首组
    if (ME?.admin) return [];
  }
  // 普通用户（后端 _clean_sched 已裁剪仅含本人项目）或未绑定人员/离线预览：仅当列表只含单一人员键时返回该组
  const pks = new Set(ps.map(pkOf));
  if (pks.size === 1) return ps;
  if (ME && !ME.admin) {
    const first = ps.find(p => p.pk != null) || ps[0];
    const pk = pkOf(first);
    return ps.filter(p => pkOf(p) === pk);
  }
  return [];
}
// 总览「项目与调度」卡与普通用户算力池页调度卡共用（#832）：多人活跃或存在竞争时顶部紧凑露出「我的竞争期份额」（复用唯一 personBar）
function myPersonShareStrip(ps) {
  const S = D.sched;
  if (!S || !ps?.length) return "";
  const {n, cn} = schedOn();
  if (!(n > 1 || cn > 1 || S.contended)) return "";
  const g = mySchedGroup(ps);
  if (!g.length) return "";
  const pw = pwOf(g[0]);
  const pwBadge = Math.abs(pw - 1) > 1e-6 ? ` <span class="badge b-ok" ${tip(`你在算力池中的调度权重为 ×${wtxt(pw)}`)}>×${wtxt(pw)}</span>` : "";
  return `<div class="my-cshare"><span class="sm nw"><b>我的竞争期份额</b>${pwBadge}</span><div class="my-cshare-bar">${personBar(g)}</div></div>`;
}
// 共有型算力池：独立页（poolPage，#/pool）与管理员新建/编辑抽屉（poolDrawer，#/pool/new、#/pool/edit/<id>）；总览页水位条并入「主机概况」（home.js 的 homePoolStrip）。
// 池管理严格仅限内网管理员（canPoolManage），公网灰显提示不开放；非池成员普通用户 D.pool 为 null 且隐藏入口。
const canPoolManage = () => LIVE && !!ME?.admin && ME.entry === "lan" && !!ME.scopes?.includes("admin");
const POOL_LAN_TIP = "仅内网入口可新建、编辑或删除算力池（不随公网平台操作开放）";
const POOL_ID_RE = /^[A-Za-z][A-Za-z0-9_-]{0,31}$/;
const POOL_RESERVED = new Set(["new", "edit", "options", "save", "remove"]);
let PM = null, PMSG = null, PM_TMR = 0;

function poolMsg(m) {
  PMSG = m;
  clearTimeout(PM_TMR);
  PM_TMR = setTimeout(() => { PMSG = null; render(false); }, 60000);
}
function poolNewBtn(cls = "pri") {
  if (!LIVE || !ME?.admin) return "";
  if (canPoolManage()) return `<button class="btn ${cls}" type="button" data-drw="#/pool/new">+ 新建算力池</button>`;
  const mini = cls.includes("mini-btn") ? " mini-btn" : "";
  return `<button class="btn${mini}" type="button" disabled ${tip(POOL_LAN_TIP)}>+ 新建算力池</button>`;
}
function poolEditBtn(pid) {
  if (!LIVE || !ME?.admin) return "";
  if (canPoolManage()) return `<button class="btn mini-btn" type="button" data-drw="${esc(DH.pool(pid))}">${icon("pencil")}编辑</button>`;
  return `<button class="btn mini-btn" type="button" disabled ${tip(POOL_LAN_TIP)}>${icon("pencil")}编辑</button>`;
}

// 算力池多用户调度权重可视化唯一实现（#455）：成员配色、分段份额预览条（算力池页卡片与抽屉共用）、滑块刻度与快捷档
const POOL_PALETTE = ["#7F77DD", "#1D9E75", "#D85A30", "#378ADD", "#D4537E", "#BA7517", "#639922", "#0E8A9B"];
const PW_SLIDER_MARKS = [0.25, 0.5, 0.75, 1, 1.5, 2, 3, 4, 5, 6, 8, 10];
const PW_QUICK = [0.5, 1, 2, 3];
function poolMemColor(name, idx = 0) {
  const s = String(name || "");
  if (s && D.disk?.colors?.[s]) return D.disk.colors[s];
  let h = 0;
  for (let i = 0; i < s.length; i++) h = (h * 31 + s.charCodeAt(i)) >>> 0;
  return POOL_PALETTE[(s ? h : idx) % POOL_PALETTE.length];
}
function pwSliderIdx(w) {
  let best = 0, dist = Infinity;
  for (let i = 0; i < PW_SLIDER_MARKS.length; i++) {
    const d = Math.abs(PW_SLIDER_MARKS[i] - w);
    if (d < dist) { dist = d; best = i; }
  }
  return best;
}
function poolWeightBar(rows, gpus, {compact = false, meName = "", actionHtml = "", id = ""} = {}) {
  if (!Array.isArray(rows) || !rows.length) return "";
  const totW = rows.reduce((a, r) => a + (r.weight > 0 ? r.weight : 1), 0);
  if (totW <= 0) return "";
  const meLow = String(meName || "").toLowerCase();
  const hasCustom = rows.some(r => Math.abs((r.weight || 1) - 1) > 1e-6);
  const segs = [], leg = [];
  rows.forEach((r, i) => {
    const w = r.weight > 0 ? r.weight : 1, pctV = 100 * w / totW, pctTxt = `${Math.round(pctV)}%`;
    const bg = poolMemColor(r.name || r.user, i);
    const estCards = gpus > 0 ? `约 ${(gpus * w / totW).toFixed(1)} 卡` : "";
    const isMe = meLow && String(r.user || "").toLowerCase() === meLow;
    const whoLabel = r.name || r.user || "?";
    const acctNote = r.user && whoLabel.toLowerCase() !== String(r.user).toLowerCase() ? `（${r.user}）` : "";
    const tipStr = `${whoLabel}${acctNote}：权重 ×${wtxt(w)} · 占 ${pctV.toFixed(1)}%${gpus > 0 ? `（约 ${(gpus * w / totW).toFixed(1)} / ${gpus} 卡）` : ""}\n按人公平公式：竞争期用量 ÷ 权重，越小越先放行（单人独用不计入人层）`;
    segs.push({w: pctV, bg, tip: tipStr});
    const avHtml = r.raw || r.user
      ? (avatarInfo(r.raw || r.user, "user") ? accAv(r.raw || r.user, " xs") : "")
      : (avatarInfo(r.name, "person") ? pfav(r.name, "", "uav xs") : "");
    leg.push(`<span ${tip(tipStr)}><i class="dot" style="background:${bg}"></i>${avHtml}<b>${esc(whoLabel)}</b>${isMe ? `<span class="badge b-ok">你</span>` : ""}<span class="num">×${wtxt(w)}</span><span class="mut num">（${pctTxt}${estCards ? ` · ${estCards}` : ""}）</span></span>`);
  });
  const barTip = `${rows.length} 位成员调度份额（总权重 ${wtxt(totW)}${gpus > 0 ? ` · ${gpus} 卡` : ""}）`;
  const hd = compact
    ? `<div class="pw-hd"><b>成员调度份额</b>${helpTip("pool_weight")}<span class="badge ${hasCustom ? "b-ok" : "b-mute"}">${hasCustom ? "加权分配" : "均分"}</span>${gpus > 0 ? `<span class="sm mut num">${gpus} 卡</span>` : ""}<span class="sp"></span>${actionHtml}</div>`
    : `<div class="pw-hd"><b>份额预览</b>${helpTip("pool_weight")}<span class="sm mut num">${rows.length} 人 · 总权重 ${wtxt(totW)}${gpus > 0 ? ` · ${gpus} 卡` : ""}</span><span class="sp"></span>${actionHtml}</div>`;
  return `<div class="pw-box${compact ? " compact" : ""}"${id ? ` id="${id}"` : ""}>${hd}${segBar(segs, {cls: `bar pool-wbar${compact ? " compact" : ""}`, tip: barTip})}<div class="pw-leg">${leg.join("")}</div></div>`;
}

// 算力池可视化辅助（#437、#548、#662）：型号简写、项目归属人标签、逐卡归属、全池四行水位条、机架卡、池外候选轻量条
function poolProjLabel(pid) {
  const nm = pname(pid);
  const person = D?.proj_meta?.[pid]?.person;
  return person && !nm.startsWith(`${person} ·`) ? `${person} · ${nm}` : nm;
}
function poolGpuShort(name) {
  if (!name) return "";
  return String(name).trim()
    .replace(/^NVIDIA\s+/i, "")
    .replace(/^GeForce\s+/i, "")
    .replace(/^Tesla\s+/i, "")
    .replace(/^RTX\s+(A\d{4}\b)/i, "$1")
    .replace(/\s+\d+GB\b.*$/i, "")
    .replace(/-(SXM\d*|PCIE|PCIe)(-\d+GB)?$/i, "")
    .trim();
}
function poolCardStates(h, eh, admin) {
  if (!h.online || !eh?.status?.info) return null;
  const st = eh.status, gs = st.info.gpus || [], running = st.running || [], external = st.external || [], gprocs = st.gpu_procs || [];
  return gs.map(g => {
    const runs = running.filter(j => !j.hold && (j.gpus || []).includes(g.uuid));
    const exts = external.filter(j => (j.gpus || []).includes(g.uuid));
    const otherP = gprocs.filter(p => p.uuid === g.uuid && p.owner !== "keepalive" && p.owner !== "job" && p.owner !== "other_job");
    const otherJobP = gprocs.filter(p => p.uuid === g.uuid && p.owner === "other_job");
    const hasKa = gprocs.some(p => p.uuid === g.uuid && p.owner === "keepalive");
    const unacct = typeof unacctPaused === "function" && unacctPaused(eh, g);
    const u = utilText(gpuBusy(eh, g.i), g.util);
    const vPct = pct(g.used, g.total) ?? 0;
    const headLine = `GPU ${g.i}${g.name ? " · " + g.name : ""}`;
    const statLine = `显存 ${mb2g(g.used)} / ${mb2g(g.total)} GiB（${vPct}%）· 利用率 ${u.big}${u.span ? `（${u.span}）` : ""}`;
    if (runs.length) {
      const vis = runs.filter(j => !isOtherJob(j) && visibleProject(j.project));
      const etas = runs.map(j => etaOf({...j, h: eh})?.ts).filter(t => t != null);
      const maxEta = etas.length ? Math.max(...etas) : null;
      if (vis.length) {
        const visPids = [...new Set(vis.map(j => j.project))];
        const lead = vis[0], pid = lead.project, hideN = runs.length - vis.length;
        const visNames = visPids.map(p => poolProjLabel(p));
        const baseLbl = visNames.length <= 2 ? visNames.join("、") : `${visNames[0]} 等${visNames.length}项`;
        const lbl = hideN > 0 ? `${baseLbl} +他人` : baseLbl;
        const jobLines = vis.map(j => {
          const e = etaOf({...j, h: eh});
          return `· ${poolProjLabel(j.project)} / ${j.name}${e ? `（预计 ${tsNear(e.ts)} 完成）` : ""}`;
        });
        if (hideN > 0) jobLines.push(`· 另有 ${hideN} 个他人任务同卡运行`);
        return {i: g.i, name: g.name, kind: "run", pid, pids: visPids, label: lbl, bg: color(pid), used: g.used, total: g.total, vPct, util: u.big, utilV: u.v,
          tip: [headLine, ...jobLines, statLine].join("\n")};
      }
      const lines = [headLine, "他人占用", maxEta ? `预计完成：${tsNear(maxEta)}` : "", statLine].filter(Boolean);
      return {i: g.i, name: g.name, kind: "other_proj", pid: null, label: "他人占用", bg: "var(--faint)", used: g.used, total: g.total, vPct, util: u.big, utilV: u.v,
        tip: lines.join("\n")};
    }
    if (exts.length || otherJobP.length || otherP.length || unacct) {
      const ownExts = exts.filter(j => !isOtherJob(j) && visibleProject(j.project));
      if (exts.length && !ownExts.length) {
        return {i: g.i, name: g.name, kind: "other_proj", pid: null, label: "他人占用", bg: "var(--faint)", used: g.used, total: g.total, vPct, util: u.big, utilV: u.v,
          tip: [headLine, "他人占用", statLine].join("\n")};
      }
      if (!ownExts.length && otherJobP.length && !otherP.length && !unacct) {
        return {i: g.i, name: g.name, kind: "other_proj", pid: null, label: "他人占用", bg: "var(--faint)", used: g.used, total: g.total, vPct, util: u.big, utilV: u.v,
          tip: [headLine, "他人占用", statLine].join("\n")};
      }
      const lbl = ownExts.length ? "旧队列" : "外部";
      const namedOther = otherP.filter(p => p.comm);
      const det = ownExts.length ? `旧队列：${ownExts.map(j => j.name || "任务").join("、")}`
        : (admin && namedOther.length) ? `外部进程：${namedOther.map(p => `${p.comm}(${Math.round((p.mb || 0) / 1024 * 10) / 10}G)`).join("、")}`
        : (unacct && g.unacct_why) ? `外部占卡：${g.unacct_why}`
        : "外部 / 占位占用";
      return {i: g.i, name: g.name, kind: "ext", pid: null, label: lbl, bg: "var(--muted)", used: g.used, total: g.total, vPct, util: u.big, utilV: u.v,
        tip: [headLine, det, statLine].join("\n")};
    }
    return {i: g.i, name: g.name, kind: "free", pid: null, label: "空闲", bg: "var(--ok)", used: g.used, total: g.total, vPct, util: u.big, utilV: u.v, hasKa,
      tip: [headLine, hasKa ? "空闲可调度（保活运行中，放行任务时自动让出）" : "空闲可调度", statLine].join("\n")};
  });
}
function poolVramState(h, eh) {
  if (!h.online || !eh?.status?.info) return null;
  const st = eh.status, gs = st.info.gpus || [], running = (st.running || []).filter(j => !j.hold), gprocs = st.gpu_procs || [];
  const byProj = new Map();
  let totMb = 0, usedMb = 0, freeMb = 0, otherMb = 0, extMb = 0;
  for (const g of gs) {
    const gTot = Math.max(0, Number(g.total || 0));
    if (!(gTot > 0)) continue;
    const gUsedRaw = Math.max(0, Number(g.used || 0));
    const gUnacct = Math.max(0, Number(g.unacct_mb || 0));
    const effUsed = Math.min(gTot, Math.max(gUsedRaw, gUnacct));
    const mine = gprocs.filter(p => p.uuid === g.uuid);
    const cardRuns = running.filter(j => (j.gpus || []).includes(g.uuid));
    const cardProj = new Map();
    let cardOther = 0;
    const jobProcs = mine.filter(p => p.owner === "job" || p.owner === "other_job");
    const nonJobMb = mine.filter(p => p.owner !== "job" && p.owner !== "other_job").reduce((a, p) => a + Math.max(0, Number(p.mb || 0)), 0);
    if (jobProcs.length) {
      for (const p of jobProcs) {
        const mb = Math.max(0, Number(p.mb || 0));
        if (!(mb > 0)) continue;
        if (p.owner === "other_job") {
          cardOther += mb;
          continue;
        }
        if (p.project) {
          if (visibleProject(p.project)) cardProj.set(p.project, (cardProj.get(p.project) || 0) + mb);
          else cardOther += mb;
          continue;
        }
        // 兼容老版本 worker 未下发 gpu_procs[].project：优先按 pid 精确匹配；同名跨项目歧义时按各同名任务 use.vram（缺省均分）分摊，避免全算给第一个项目
        const pidHit = p.pid != null ? (cardRuns.find(j => !isOtherJob(j) && j.pid === p.pid) || running.find(j => !isOtherJob(j) && j.pid === p.pid)) : null;
        if (pidHit) {
          if (visibleProject(pidHit.project)) cardProj.set(pidHit.project, (cardProj.get(pidHit.project) || 0) + mb);
          else cardOther += mb;
          continue;
        }
        const byName = cardRuns.filter(j => !isOtherJob(j) && j.name === p.job);
        const cands = byName.length ? byName : running.filter(j => !isOtherJob(j) && j.name === p.job);
        const uniqPids = [...new Set(cands.map(j => j.project).filter(Boolean))];
        if (uniqPids.length === 1) {
          const pid = uniqPids[0];
          if (visibleProject(pid)) cardProj.set(pid, (cardProj.get(pid) || 0) + mb);
          else cardOther += mb;
        } else if (uniqPids.length > 1) {
          const weights = cands.map(j => {
            const ng = Math.max(1, (j.gpus || []).length);
            const raw = Number(j.use?.vram || 0) / ng;
            return Number.isFinite(raw) && raw > 0 ? raw : 0;
          });
          const hasVram = weights.some(x => x > 0);
          const ws = hasVram ? weights : cands.map(() => 1);
          const wSum = ws.reduce((a, x) => a + x, 0);
          cands.forEach((j, idx) => {
            const share = wSum > 0 ? mb * ws[idx] / wSum : 0;
            if (!(share > 0)) return;
            if (visibleProject(j.project)) cardProj.set(j.project, (cardProj.get(j.project) || 0) + share);
            else cardOther += share;
          });
        } else {
          cardOther += mb;
        }
      }
    } else if (cardRuns.length) {
      // gpu_procs 缺失或未采到任务进程时，按各任务实测 use.vram（多卡按卡数均分；缺省均分）分摊扣除外部/保活后的已用显存
      const avail = Math.max(0, effUsed - nonJobMb - gUnacct);
      if (avail > 0) {
        const shares = cardRuns.map(j => {
          const ng = Math.max(1, (j.gpus || []).length);
          const raw = Number(j.use?.vram || 0) / ng;
          return Number.isFinite(raw) && raw > 0 ? raw : 0;
        });
        const hasVram = shares.some(x => x > 0);
        const weights = hasVram ? shares : cardRuns.map(() => 1);
        const wSum = weights.reduce((a, x) => a + x, 0);
        if (wSum > 0) {
          cardRuns.forEach((j, idx) => {
            const mb = avail * weights[idx] / wSum;
            if (!(mb > 0)) return;
            if (!isOtherJob(j) && visibleProject(j.project)) cardProj.set(j.project, (cardProj.get(j.project) || 0) + mb);
            else cardOther += mb;
          });
        }
      }
    }
    // 逐卡归一化：确保可见项目 + 他人占用不超过该卡有效已用显存，剩余归入外部/保活/占位
    const rawJobSum = [...cardProj.values()].reduce((a, x) => a + x, 0) + cardOther;
    const jobCap = Math.min(effUsed, rawJobSum);
    const scale = rawJobSum > 0 ? jobCap / rawJobSum : 0;
    for (const [pid, mb] of cardProj.entries()) byProj.set(pid, (byProj.get(pid) || 0) + mb * scale);
    otherMb += cardOther * scale;
    extMb += Math.max(0, effUsed - jobCap);
    totMb += gTot;
    usedMb += effUsed;
    freeMb += Math.max(0, gTot - effUsed);
  }
  return {totMb, usedMb, freeMb, byProj, otherMb, extMb, gpuCount: gs.length};
}
// 水位条分段按顺序累加、超过 100% 的截掉（显存、CPU、内存三行与机架卡共用）
function poolClipSegs(raw) {
  const segs = [];
  let sum = 0;
  for (const s of raw) {
    if (sum >= 100) break;
    const w = Math.min(s.w, 100 - sum);
    if (w <= 0) continue;
    sum += w;
    segs.push({...s, w});
  }
  return segs;
}
function poolVramSegs(totMb, byProj, otherMb, extMb, showLabels) {
  if (!(totMb > 0)) return [];
  const raw = [];
  const projs = [...byProj.entries()].sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]));
  for (const [pid, mb] of projs) {
    if (mb < 10) continue;
    const w = 100 * mb / totMb, nm = poolProjLabel(pid);
    raw.push({w, bg: color(pid), label: showLabels ? `${nm} ${mb2g(mb)}G` : "",
      tip: `${nm}：${mb2g(mb)} / ${mb2g(totMb)} GiB（${Math.round(Math.min(100, w))}%）`});
  }
  if (otherMb >= 10) {
    const w = 100 * otherMb / totMb;
    raw.push({w, bg: "var(--faint)", label: showLabels ? `他人 ${mb2g(otherMb)}G` : "",
      tip: `他人占用：${mb2g(otherMb)} / ${mb2g(totMb)} GiB（${Math.round(Math.min(100, w))}%）`});
  }
  if (extMb >= 10) {
    const w = 100 * extMb / totMb;
    raw.push({w, bg: "var(--muted)", cls: "hatch", label: showLabels ? `外部 ${mb2g(extMb)}G` : "",
      tip: `外部 / 保活 / 占位：${mb2g(extMb)} / ${mb2g(totMb)} GiB（${Math.round(Math.min(100, w))}%）`});
  }
  return poolClipSegs(raw);
}
function poolCpuState(h, eh) {
  if (!h.online || !eh?.status?.info) return null;
  const st = eh.status, info = st.info;
  const rawTot = Number(info.cpu_quota || info.nproc || 0);
  const tot = Number.isFinite(rawTot) && rawTot > 0 ? rawTot : 0;
  const rawUsed = info.cpu_used;
  const used = rawUsed != null && Number.isFinite(Number(rawUsed)) ? Math.max(0, Number(rawUsed)) : null;
  const running = (st.running || []).filter(j => !j.hold);
  const gpuJobs = running.filter(j => (j.gpus || []).length > 0);
  const cpuJobs = running.filter(j => !(j.gpus || []).length);
  const byProj = new Map();
  let otherN = 0, otherPureN = 0, otherCores = 0, jobCores = 0;
  // 遍历全部非占位在跑任务（GPU 任务 + 纯 CPU 任务一并按项目拆核，不再把 GPU 任务核数混进灰色系统项）
  for (const j of running) {
    const c = Math.max(0, Number(j.use?.cores || 0));
    const isPure = !(j.gpus || []).length;
    jobCores += c;
    if (!isOtherJob(j) && visibleProject(j.project)) {
      const pid = j.project;
      const cur = byProj.get(pid) || {n: 0, pureN: 0, cores: 0, barCores: 0, jobs: [], pureJobs: []};
      cur.n++;
      if (isPure) { cur.pureN++; cur.pureJobs.push(j); }
      cur.cores += c;
      cur.jobs.push(j);
      byProj.set(pid, cur);
    } else {
      otherN++;
      if (isPure) otherPureN++;
      otherCores += c;
    }
  }
  // 逐机归一化分段核数：仅对已知 cpu_used 的主机生效，确保单机与全池各分段之和不超过该机有效已用核数（min(tot, used)）
  const effUsed = used != null && tot > 0 ? Math.min(tot, used) : 0;
  const jobCap = used != null ? Math.min(effUsed, jobCores) : 0;
  const jobScale = jobCores > 0 ? jobCap / jobCores : 0;
  for (const infoP of byProj.values()) infoP.barCores = infoP.cores * jobScale;
  const otherBarCores = otherCores * jobScale;
  const sysCores = used != null ? Math.max(0, effUsed - jobCap) : 0;
  const freeCores = used != null && tot > 0 ? Math.max(0, tot - used) : 0;
  return {tot, used, effUsed, freeCores, gpuJobN: gpuJobs.length, cpuJobN: cpuJobs.length, jobN: running.length,
    byProj, otherN, otherPureN, otherCores, otherBarCores, jobCores, sysCores};
}
function poolCpuSegs(tot, hasUsed, byProj, otherN, otherBarCores, sysCores, unknownCores, showLabels) {
  if (!(tot > 0)) return [];
  const raw = [];
  if (hasUsed) {
    const projs = [...byProj.entries()].sort((a, b) => b[1].barCores - a[1].barCores || b[1].n - a[1].n || a[0].localeCompare(b[0]));
    for (const [pid, info] of projs) {
      const c = info.barCores;
      if (c <= 0.01) continue;
      const w = 100 * c / tot, nm = poolProjLabel(pid);
      const pureTxt = info.pureN > 0 ? `，含纯 CPU ${info.pureN}` : "";
      raw.push({w, bg: color(pid), label: showLabels ? `${nm} ${g1(c)}核` : "",
        tip: `${nm}（${info.n} 任务${pureTxt}）：${g1(c)} / ${g1(tot)} 核（${Math.round(Math.min(100, w))}%）`});
    }
    if (otherBarCores > 0.01) {
      const w = 100 * otherBarCores / tot;
      raw.push({w, bg: "var(--faint)", label: showLabels ? `他人 ${g1(otherBarCores)}核` : "",
        tip: `他人占用（${otherN} 任务）：${g1(otherBarCores)} / ${g1(tot)} 核（${Math.round(Math.min(100, w))}%）`});
    }
    if (sysCores > 0.05) {
      const w = 100 * sysCores / tot;
      raw.push({w, bg: "var(--muted)", label: "",
        tip: `系统与其他：${g1(sysCores)} / ${g1(tot)} 核（${Math.round(Math.min(100, w))}%）`});
    }
  }
  if (unknownCores > 0.05) {
    const w = 100 * unknownCores / tot;
    raw.push({w, bg: "var(--faint)", cls: "hatch", label: "",
      tip: `待采集（暂无实时用量）：${g1(unknownCores)} / ${g1(tot)} 核（${Math.round(Math.min(100, w))}%）`});
  }
  return poolClipSegs(raw);
}
// 单台池主机的内存拆分（#662）：非占位在跑任务的实测 use.ram 按可见项目累加，他人与不可见项目合为他人占用，再经 memParts 逐机归一化
function poolMemState(h, eh) {
  const m = eh?.status?.info?.mem;
  if (!h.online || !m || !(Number(m.limit) > 0)) return null;
  const byProj = new Map();
  let otherRam = 0, jobRam = 0;
  for (const j of (eh.status.running || [])) {
    if (j.hold) continue;
    const r = Math.max(0, Number(j.use?.ram || 0));
    if (!(r > 0)) continue;
    jobRam += r;
    if (!isOtherJob(j) && visibleProject(j.project)) byProj.set(j.project, (byProj.get(j.project) || 0) + r);
    else otherRam += r;
  }
  const mp = memParts(m, jobRam);
  for (const [pid, r] of byProj.entries()) byProj.set(pid, r * mp.scale);
  return {...mp, byProj, otherRam: otherRam * mp.scale};
}
const POOL_CACHE_BG = "color-mix(in srgb, var(--muted) 32%, var(--card))";   // 页缓存：可回收，比「系统与其他」浅，又要和空闲底色分得开
const poolMemSort = byProj => [...byProj.entries()].sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]));
// 单机内存明细（全池内存行逐机悬停与机架卡内存栏悬停共用）
const poolMemDets = M => [...poolMemSort(M.byProj).map(([pid, r]) => [poolProjLabel(pid), r]),
  ["他人占用", M.otherRam], ["系统与其他", M.sys], ["页缓存", M.cache]].filter(([, r]) => r >= 0.05).map(([nm, r]) => `${nm} ${g1(r)}G`);
function poolMemSegs(M) {
  if (!(M.lim > 0)) return [];
  const raw = [], pc = v => Math.round(Math.min(100, 100 * v / M.lim));
  for (const [pid, r] of poolMemSort(M.byProj)) {
    if (r < 0.05) continue;
    const nm = poolProjLabel(pid);
    raw.push({w: 100 * r / M.lim, bg: color(pid), tip: `${nm}：${g1(r)} / ${g1(M.lim)} GiB（${pc(r)}%）`});
  }
  if (M.otherRam >= 0.05) raw.push({w: 100 * M.otherRam / M.lim, bg: "var(--faint)", tip: `他人占用：${g1(M.otherRam)} / ${g1(M.lim)} GiB（${pc(M.otherRam)}%）`});
  if (M.sys >= 0.05) raw.push({w: 100 * M.sys / M.lim, bg: "var(--muted)", tip: `系统与其他（保活、其他进程与内核）：${g1(M.sys)} / ${g1(M.lim)} GiB（${pc(M.sys)}%）`});
  if (M.cache >= 0.05) raw.push({w: 100 * M.cache / M.lim, bg: POOL_CACHE_BG, tip: `页缓存：${g1(M.cache)} / ${g1(M.lim)} GiB（${pc(M.cache)}%）\n读写文件留下的，内核要内存时先回收；放行与内存闸门不算它`});
  return poolClipSegs(raw);
}
function poolWaterBar(p, hostsById, cpuByHost, memByHost, admin) {
  let totGpus = 0, freeGpus = 0, mpsGpus = 0, gpuRunTot = 0;
  const allBs = [], allRaws = [], utilHostLines = [];
  let vramTotMb = 0, vramUsedMb = 0, vramFreeMb = 0, vramOtherMb = 0, vramExtMb = 0;
  const vramByProj = new Map(), vramHostLines = [];
  let cpuTot = 0, cpuUsed = 0, cpuFree = 0, cpuUnknownTot = 0, hasCpuUsed = false;
  let cpuOtherN = 0, cpuOtherPureN = 0, cpuOtherBarCores = 0, cpuJobTot = 0, cpuPureN = 0, cpuSys = 0;
  const cpuByProj = new Map(), cpuHostLines = [];
  const memAll = {lim: 0, used: 0, anon: 0, sys: 0, cache: 0, free: 0, otherRam: 0, byProj: new Map()}, memHostLines = [];
  let onlineN = 0;
  for (const h of p.hosts || []) {
    if (!h.online) continue;
    onlineN++;
    const hName = h.label || h.id;
    const eh = hostsById?.get(h.id);
    const gs = eh?.status?.info?.gpus;
    if (Array.isArray(gs)) {
      const nG = gs.length;
      if (nG > 0) {
        totGpus += nG;
        freeGpus += Math.max(0, Math.min(nG, h.free_gpus || 0));
        const running = (eh.status.running || []).filter(j => !j.hold);
        const hGpuRuns = running.filter(j => (j.gpus || []).length > 0).length;
        gpuRunTot += hGpuRuns;
        const hBs = [], hRaws = [], cardParts = [];
        let hMps = 0;
        for (const g of gs) {
          if (g.backend === "mps") {
            hMps++; mpsGpus++;
            cardParts.push(`#${g.i} MPS`);
          } else {
            const b = gpuBusy(eh, g.i);
            allBs.push(b); allRaws.push(g.util);
            hBs.push(b); hRaws.push(g.util);
            const cu = utilText(b, g.util);
            cardParts.push(`#${g.i} ${cu.big}`);
          }
        }
        const hU = hBs.length ? utilText(utilAvg(hBs, hRaws)) : null;
        const uLabel = hMps === nG ? "MPS" : (hU ? hU.big : "—");
        utilHostLines.push(`· ${hName}：${uLabel}（${nG} 卡，在跑 ${hGpuRuns} 任务）— ${cardParts.join(" · ")}`);
      }
      const vr = poolVramState(h, eh);
      if (vr && vr.totMb > 0) {
        vramTotMb += vr.totMb;
        vramUsedMb += vr.usedMb;
        vramFreeMb += vr.freeMb;
        vramOtherMb += vr.otherMb;
        vramExtMb += vr.extMb;
        for (const [pid, mb] of vr.byProj.entries()) vramByProj.set(pid, (vramByProj.get(pid) || 0) + mb);
        const vDets = [];
        for (const [pid, mb] of [...vr.byProj.entries()].sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]))) {
          if (mb >= 10) vDets.push(`${poolProjLabel(pid)} ${mb2g(mb)}G`);
        }
        if (vr.otherMb >= 10) vDets.push(`他人占用 ${mb2g(vr.otherMb)}G`);
        if (vr.extMb >= 10) vDets.push(`外部/占位 ${mb2g(vr.extMb)}G`);
        vramHostLines.push(`· ${hName}：${mb2g(vr.usedMb)} / ${mb2g(vr.totMb)} GiB${vDets.length ? `（${vDets.join("、")}）` : ""}`);
      }
    } else if (h.gpus > 0) {
      // 仅含 p.hosts 摘要（缺少 D.hosts 详情）时的优雅降级
      totGpus += h.gpus;
      freeGpus += Math.max(0, Math.min(h.gpus, h.free_gpus || 0));
      gpuRunTot += h.running || 0;
      if (h.util != null) {
        for (let k = 0; k < h.gpus; k++) { allBs.push({now: h.util}); allRaws.push(null); }
      }
      utilHostLines.push(`· ${hName}：${h.util != null ? pctText(h.util) : "—"}（${h.gpus} 卡，在跑 ${h.running || 0} 任务）`);
      const vt = Math.max(0, Number(h.vram_total_mb || 0));
      const vu = Math.min(vt, Math.max(0, Number(h.vram_used_mb || 0)));
      if (vt > 0) {
        vramTotMb += vt;
        vramUsedMb += vu;
        vramFreeMb += Math.max(0, vt - vu);
        if (admin) vramExtMb += vu;
        else vramOtherMb += vu;
        vramHostLines.push(`· ${hName}：${mb2g(vu)} / ${mb2g(vt)} GiB`);
      }
    }
    const cpu = cpuByHost?.get(h.id);
    if (cpu && cpu.tot > 0) {
      cpuTot += cpu.tot;
      cpuJobTot += cpu.jobN;
      cpuPureN += cpu.cpuJobN;
      cpuOtherN += cpu.otherN;
      cpuOtherPureN += cpu.otherPureN;
      if (cpu.used != null) {
        hasCpuUsed = true;
        cpuUsed += cpu.used;
        cpuFree += cpu.freeCores;
        cpuOtherBarCores += cpu.otherBarCores;
        cpuSys += cpu.sysCores;
      } else {
        cpuUnknownTot += cpu.tot;
      }
      for (const [pid, info] of cpu.byProj.entries()) {
        const cur = cpuByProj.get(pid) || {n: 0, pureN: 0, cores: 0, barCores: 0};
        cur.n += info.n;
        cur.pureN += info.pureN;
        cur.cores += info.cores;
        if (cpu.used != null) cur.barCores += info.barCores;
        cpuByProj.set(pid, cur);
      }
      const dets = [];
      for (const [pid, info] of [...cpu.byProj.entries()].sort((a, b) => b[1].barCores - a[1].barCores || b[1].n - a[1].n || a[0].localeCompare(b[0]))) {
        const showC = cpu.used != null ? info.barCores : info.cores;
        dets.push(`${poolProjLabel(pid)} ${showC >= 0.05 ? `${g1(showC)}核` : `×${info.n}`}`);
      }
      if (cpu.otherN > 0) {
        const showO = cpu.used != null ? cpu.otherBarCores : cpu.otherCores;
        dets.push(`他人占用 ${showO >= 0.05 ? `${g1(showO)}核` : `×${cpu.otherN}`}`);
      }
      const uTxt = cpu.used != null ? `${g1(cpu.used)} / ${g1(cpu.tot)} 核` : `暂无用量 / ${g1(cpu.tot)} 核`;
      const pureNote = cpu.cpuJobN > 0 ? `；纯 CPU ${cpu.cpuJobN}` : "";
      cpuHostLines.push(`· ${hName}：${uTxt}${dets.length ? `（${dets.join("、")}${pureNote}）` : (cpu.cpuJobN > 0 ? `（纯 CPU ${cpu.cpuJobN}）` : "")}`);
    }
    const mem = memByHost?.get(h.id);
    if (mem) {
      for (const k of ["lim", "used", "anon", "sys", "cache", "free", "otherRam"]) memAll[k] += mem[k];
      for (const [pid, r] of mem.byProj.entries()) memAll.byProj.set(pid, (memAll.byProj.get(pid) || 0) + r);
      const dets = poolMemDets(mem);
      memHostLines.push(`· ${hName}：${g1(mem.used)} / ${g1(mem.lim)} GiB${dets.length ? `（${dets.join("、")}）` : ""}`);
    }
  }
  // 1. GPU 利用率行（去保活全池吃满度）
  let utilRow = "";
  if (!totGpus) {
    utilRow = `<div class="pool-wb-row pool-wb-util"><span class="pool-wb-lbl">算力</span><div class="pool-wb-main"><div class="bar pool-bar pool-bar-util empty-bar" ${tip("当前池内无在线 GPU")}></div><div class="pool-leg pool-leg-util sm mut">当前无在线 GPU</div></div></div>`;
  } else if (mpsGpus === totGpus) {
    const mpsTip = [`MPS 逻辑卡（${totGpus} 张）：不采集实时利用率`, ...utilHostLines].join("\n");
    utilRow = `<div class="pool-wb-row pool-wb-util"><span class="pool-wb-lbl">算力</span><div class="pool-wb-main"><div class="bar pool-bar pool-bar-util empty-bar" ${tip(mpsTip)}></div><div class="pool-leg pool-leg-util"><span class="mut">MPS 不采集实时利用率</span><span class="pool-leg-free">在线 <b class="num">${totGpus}</b> 卡 · 空闲 <b class="num">${freeGpus}</b></span></div></div></div>`;
  } else {
    const U = utilText(utilAvg(allBs, allRaws));
    const uSegs = U.v != null ? [{w: Math.max(0, Math.min(100, U.v)), bg: "var(--accent)", op: 0.72}] : [];
    const uTip = [U.tip, ...utilHostLines].filter(Boolean).join("\n");
    const uBarCls = U.v != null ? "bar pool-bar pool-bar-util" : "bar pool-bar pool-bar-util empty-bar";
    const uHead = U.v != null
      ? `<span><i class="dot" style="background:var(--accent)"></i>${U.span ? `${esc(U.span)}平均` : "利用率"} <b class="num">${esc(U.big)}</b>${U.sub ? `<span class="mut"> · ${esc(U.sub)}</span>` : ""}</span>`
      : `<span class="mut">暂无利用率数据</span>`;
    const uRight = `<span class="pool-leg-free">在线 <b class="num">${totGpus}</b> 卡 · 空闲 <b class="num">${freeGpus}</b>${gpuRunTot > 0 ? ` · 在跑 <b class="num">${gpuRunTot}</b> 任务` : ""}</span>`;
    utilRow = `<div class="pool-wb-row pool-wb-util"><span class="pool-wb-lbl">算力</span><div class="pool-wb-main">${segBar(uSegs, {cls: uBarCls, tip: uTip})}<div class="pool-leg pool-leg-util">${uHead}${uRight}</div></div></div>`;
  }
  // 2. 显存行（分项目 / 他人 / 外部 / 空闲）
  let vramRow = "";
  if (totGpus > 0 && vramTotMb > 0) {
    const vSegs = poolVramSegs(vramTotMb, vramByProj, vramOtherMb, vramExtMb, true);
    const vLeg = [];
    const vProjs = [...vramByProj.entries()].sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]));
    for (const [pid, mb] of vProjs) {
      if (mb < 10) continue;
      const nm = poolProjLabel(pid), bg = color(pid);
      vLeg.push(`<span><i class="dot" style="background:${bg}"></i>${esc(nm)} <b class="num">${mb2g(mb)}</b><span class="mut"> GiB</span></span>`);
    }
    if (vramOtherMb >= 10) {
      vLeg.push(`<span><i class="dot" style="background:var(--faint)"></i>他人占用 <b class="num">${mb2g(vramOtherMb)}</b><span class="mut"> GiB</span></span>`);
    }
    if (vramExtMb >= 10) {
      vLeg.push(`<span><i class="dot hatch" style="background:var(--muted)"></i>外部/占位 <b class="num">${mb2g(vramExtMb)}</b><span class="mut"> GiB</span></span>`);
    }
    vLeg.push(`<span class="pool-leg-free"><i class="dot free-dot"></i>空闲 <b class="num">${mb2g(vramFreeMb)}</b><span class="mut"> / ${mb2g(vramTotMb)} GiB</span></span>`);
    const vHeadTip = `全池在线显存：已用 ${mb2g(vramUsedMb)} / ${mb2g(vramTotMb)} GiB（${pct(vramUsedMb, vramTotMb) ?? 0}%），空闲 ${mb2g(vramFreeMb)} GiB`;
    const vTip = [vHeadTip, ...vramHostLines].join("\n");
    vramRow = `<div class="pool-wb-row pool-wb-vram"><span class="pool-wb-lbl">显存</span><div class="pool-wb-main">${segBar(vSegs, {cls: "bar big pool-bar pool-bar-vram", tip: vTip})}<div class="pool-leg pool-leg-vram">${vLeg.join("")}</div></div></div>`;
  } else if (totGpus > 0) {
    vramRow = `<div class="pool-wb-row pool-wb-vram"><span class="pool-wb-lbl">显存</span><div class="pool-wb-main"><div class="bar big pool-bar pool-bar-vram empty-bar" ${tip("在线 GPU 暂未上报显存数据")}></div><div class="pool-leg pool-leg-vram sm mut">暂无显存数据</div></div></div>`;
  }
  // 3. CPU 行（全部在跑任务按项目/他人拆核 + 系统与其他 + 待采集 + 空闲）
  let cpuRow = "";
  if (cpuTot > 0) {
    const cSegs = poolCpuSegs(cpuTot, hasCpuUsed, cpuByProj, cpuOtherN, cpuOtherBarCores, cpuSys, hasCpuUsed ? cpuUnknownTot : 0, false);
    const cLeg = [];
    const cProjs = [...cpuByProj.entries()].sort((a, b) => b[1].barCores - a[1].barCores || b[1].n - a[1].n || a[0].localeCompare(b[0]));
    for (const [pid, info] of cProjs) {
      const nm = poolProjLabel(pid), bg = color(pid);
      const showC = info.barCores >= 0.05 ? info.barCores : info.cores;
      if (showC >= 0.05) {
        cLeg.push(`<span><i class="dot" style="background:${bg}"></i>${esc(nm)} <b class="num">${g1(showC)}</b><span class="mut"> 核</span></span>`);
      } else {
        cLeg.push(`<span><i class="dot" style="background:${bg}"></i>${esc(nm)} <b class="num">${info.n}</b><span class="mut"> 任务</span></span>`);
      }
    }
    if (cpuOtherN > 0) {
      if (cpuOtherBarCores >= 0.05) {
        cLeg.push(`<span><i class="dot" style="background:var(--faint)"></i>他人占用 <b class="num">${g1(cpuOtherBarCores)}</b><span class="mut"> 核</span></span>`);
      } else {
        cLeg.push(`<span><i class="dot" style="background:var(--faint)"></i>他人占用 <b class="num">${cpuOtherN}</b><span class="mut"> 任务</span></span>`);
      }
    }
    if (hasCpuUsed && cpuSys >= 0.1) {
      cLeg.push(`<span><i class="dot" style="background:var(--muted)"></i>系统与其他 <b class="num">${g1(cpuSys)}</b><span class="mut"> 核</span></span>`);
    }
    if (hasCpuUsed && cpuUnknownTot >= 0.1) {
      cLeg.push(`<span><i class="dot hatch" style="background:var(--faint)"></i>待采集 <b class="num">${g1(cpuUnknownTot)}</b><span class="mut"> 核</span></span>`);
    }
    if (hasCpuUsed) {
      cLeg.push(`<span class="pool-leg-free"><i class="dot free-dot"></i>空闲 <b class="num">${g1(cpuFree)}</b><span class="mut"> / ${g1(cpuTot)} 核</span></span>`);
    } else {
      cLeg.push(`<span class="pool-leg-free mut num">共 ${g1(cpuTot)} 核（暂无用量）</span>`);
    }
    const unkPart = cpuUnknownTot >= 0.1 ? `，待采集 ${g1(cpuUnknownTot)} 核` : "";
    const jobPart = cpuJobTot > 0 ? ` · 在跑 ${cpuJobTot} 任务${cpuPureN > 0 ? `（含纯 CPU ${cpuPureN}）` : ""}` : "";
    const headTip = hasCpuUsed
      ? `全池在线 CPU：已用 ${g1(cpuUsed)} / ${g1(cpuTot)} 核，已知空闲 ${g1(cpuFree)} 核${unkPart}${jobPart}`
      : `全池在线 CPU：共 ${g1(cpuTot)} 核（暂无实时用量）${jobPart}`;
    const cTip = [headTip, ...cpuHostLines].join("\n");
    const cpuBarCls = hasCpuUsed ? "bar pool-bar pool-bar-cpu" : "bar pool-bar pool-bar-cpu empty-bar";
    cpuRow = `<div class="pool-wb-row pool-wb-cpu"><span class="pool-wb-lbl">CPU</span><div class="pool-wb-main">${segBar(cSegs, {cls: cpuBarCls, tip: cTip})}<div class="pool-leg pool-leg-cpu">${cLeg.join("")}</div></div></div>`;
  } else if (onlineN > 0) {
    cpuRow = `<div class="pool-wb-row pool-wb-cpu"><span class="pool-wb-lbl">CPU</span><div class="pool-wb-main"><div class="bar pool-bar pool-bar-cpu empty-bar" ${tip("在线主机暂未上报 CPU 配额或核数")}></div><div class="pool-leg pool-leg-cpu sm mut">暂无 CPU 数据</div></div></div>`;
  }
  // 4. 内存行（#662：在跑任务实测按项目 / 他人 + 系统与其他 + 页缓存 + 空闲，与主机页 memSegs 同一拆分 memParts）
  let memRow = "";
  if (memAll.lim > 0) {
    const mLeg = [];
    for (const [pid, r] of poolMemSort(memAll.byProj)) {
      if (r < 0.05) continue;
      mLeg.push(`<span><i class="dot" style="background:${color(pid)}"></i>${esc(poolProjLabel(pid))} <b class="num">${g1(r)}</b><span class="mut"> GiB</span></span>`);
    }
    if (memAll.otherRam >= 0.05) mLeg.push(`<span><i class="dot" style="background:var(--faint)"></i>他人占用 <b class="num">${g1(memAll.otherRam)}</b><span class="mut"> GiB</span></span>`);
    if (memAll.sys >= 0.1) mLeg.push(`<span><i class="dot" style="background:var(--muted)"></i>系统与其他 <b class="num">${g1(memAll.sys)}</b><span class="mut"> GiB</span></span>`);
    if (memAll.cache >= 0.1) mLeg.push(`<span><i class="dot" style="background:${POOL_CACHE_BG}"></i>页缓存 <b class="num">${g1(memAll.cache)}</b><span class="mut"> GiB</span></span>`);
    mLeg.push(`<span class="pool-leg-free"><i class="dot free-dot"></i>空闲 <b class="num">${g1(memAll.free)}</b><span class="mut"> / ${g1(memAll.lim)} GiB</span></span>`);
    const mHead = `全池在线内存：已用 ${g1(memAll.used)} / ${g1(memAll.lim)} GiB（${pct(memAll.used, memAll.lim) ?? 0}%），其中收不回 ${g1(memAll.anon)} GiB、页缓存 ${g1(memAll.cache)} GiB；空闲 ${g1(memAll.free)} GiB`;
    memRow = `<div class="pool-wb-row pool-wb-mem"><span class="pool-wb-lbl">内存</span><div class="pool-wb-main">${segBar(poolMemSegs(memAll), {cls: "bar pool-bar pool-bar-mem", tip: [mHead, ...memHostLines].join("\n")})}<div class="pool-leg pool-leg-mem">${mLeg.join("")}</div></div></div>`;
  } else if (onlineN > 0) {
    memRow = `<div class="pool-wb-row pool-wb-mem"><span class="pool-wb-lbl">内存</span><div class="pool-wb-main"><div class="bar pool-bar pool-bar-mem empty-bar" ${tip("在线主机暂未上报内存数据")}></div><div class="pool-leg pool-leg-mem sm mut">暂无内存数据</div></div></div>`;
  }
  return `<div class="pool-wb">${utilRow}${vramRow}${cpuRow}${memRow}</div>`;
}
function poolRackCard(h, eh, cards, cpu, mem, admin, now) {
  const canGo = !!eh;
  const goAttr = canGo ? ` data-go="${esc(DH.host(h.id))}" tabindex="0" role="button" aria-label="${esc(h.label || h.id)} 的主机详情"` : "";
  const dotBg = eh ? hostDot(eh) : h.returned ? "var(--faint)" : h.online ? "var(--ok)" : "var(--bad)";
  const model = cards?.length ? poolGpuShort(cards[0].name) : "";
  const specTxt = h.gpus > 0 ? (model ? `${model} ×${h.gpus}` : `${h.gpus} 卡`) : "";
  const stBadge = h.returned ? `<span class="badge b-mute">已归还</span>`
    : !h.online ? `<span class="badge b-bad">离线</span>`
    : h.drain ? `<span class="badge b-warn">drain</span>`
    : h.deadline ? `<span class="badge b-warn">预备续租</span>` : "";
  const etaTag = h.online && h.gpus > 0
    ? (h.free_gpus > 0
      ? `<span class="prc-free num">空 ${h.free_gpus}/${h.gpus}</span>`
      : h.until && h.until > now
      ? `<span class="prc-eta num" ${tip(`整机预计忙至：${ts(h.until)}（含在跑与排队推演）`)}>忙约 ${esc(dur(h.until - now))}</span>`
      : `<span class="prc-busy num">满载</span>`)
    : "";
  let slotsHtml = "";
  if (h.returned) slotsHtml = `<div class="prc-empty sm mut">已归还 · 不再调度</div>`;
  else if (!h.online) slotsHtml = `<div class="prc-empty sm mut">离线 · 暂不可调度</div>`;
  else if (cards && !cards.length) slotsHtml = `<div class="prc-empty sm mut">无 GPU（仅 CPU）</div>`;
  else if (cards && cards.length) {
    const colCls = cards.length <= 2 ? " c2" : cards.length <= 4 ? " c4" : " c8";
    slotsHtml = `<div class="pslots${colCls}">${cards.map(c => {
      if (c.kind === "free") {
        return `<div class="pslot free" ${tip(c.tip)}><div class="ps-top"><span class="ps-id num">#${c.i}</span><span class="ps-nm">空闲</span>${c.hasKa ? `<span class="ps-ka">保活</span>` : ""}</div></div>`;
      }
      const cls = c.kind === "run" ? "run" : c.kind === "other_proj" ? "other" : "ext";
      const sty = c.kind === "run" ? ` style="--sc:${c.bg}"` : "";
      const memTxt = c.total
        ? (cards.length > 4 ? `${Math.round((c.used || 0) / 1024)}G` : `${Math.round((c.used || 0) / 1024)}/${Math.round(c.total / 1024)}G`)
        : "—";
      const uPct = c.utilV != null ? Math.max(0, Math.min(100, c.utilV)) : 0;
      const utilTxt = c.utilV != null ? c.util : "—";
      const ubar = segBar([{w: uPct, bg: c.bg}], {cls: "bar ps-bar ps-bar-u"});
      const vbar = segBar([{w: c.vPct, bg: c.bg, op: 0.52}], {cls: "bar ps-bar"});
      return `<div class="pslot ${cls}"${sty} ${tip(c.tip)}><div class="ps-top"><span class="ps-id num">#${c.i}</span><span class="ps-nm">${esc(c.label)}</span></div><div class="ps-bars"><div class="ps-brow"><span class="ps-blbl">算</span>${ubar}<span class="ps-bval num">${utilTxt}</span></div><div class="ps-brow"><span class="ps-blbl">存</span>${vbar}<span class="ps-bval num">${memTxt}</span></div></div></div>`;
    }).join("")}</div>`;
  } else {
    slotsHtml = `<div class="prc-empty sm mut">在线 · 空 ${h.free_gpus}/${h.gpus} 卡</div>`;
  }
  let cpuRowHtml = "", cpuTagsHtml = "", memRowHtml = "";
  if (h.online && cpu && cpu.tot > 0) {
    const cSegs = poolCpuSegs(cpu.tot, cpu.used != null, cpu.byProj, cpu.otherN, cpu.otherBarCores, cpu.sysCores, 0, false);
    const valTxt = `${cpu.used != null ? g1(cpu.used) : "—"}/${g1(cpu.tot)} 核`;
    const tipLines = [`CPU：${cpu.used != null ? `${g1(cpu.used)} / ${g1(cpu.tot)} 核` : `共 ${g1(cpu.tot)} 核（暂无用量）`}`];
    const tags = [];
    for (const [pid, info] of [...cpu.byProj.entries()].sort((a, b) => b[1].barCores - a[1].barCores || b[1].n - a[1].n || a[0].localeCompare(b[0]))) {
      const nm = poolProjLabel(pid), bg = color(pid);
      const jLines = info.jobs.map(j => {
        const e = etaOf({...j, h: eh});
        const c = j.use?.cores ? ` ${g1(j.use.cores)} 核` : "";
        return `· ${nm} / ${j.name}${c}${e ? `（预计 ${tsNear(e.ts)} 完成）` : ""}`;
      });
      tipLines.push(...jLines);
      if (info.pureN > 0) {
        const pLines = info.pureJobs.map(j => {
          const e = etaOf({...j, h: eh});
          const c = j.use?.cores ? ` ${g1(j.use.cores)} 核` : "";
          return `· ${nm} / ${j.name}${c}${e ? `（预计 ${tsNear(e.ts)} 完成）` : ""}`;
        });
        tags.push(`<span class="prc-ctag" style="--sc:${bg}" ${tip([`${nm} 纯 CPU（${info.pureN} 个）`, ...pLines].join("\n"))}>${esc(nm)}${info.pureN > 1 ? ` ×${info.pureN}` : ""}</span>`);
      }
    }
    if (cpu.otherN > 0) {
      const oTip = `他人占用：${cpu.otherN} 个任务${cpu.otherPureN > 0 ? `（含纯 CPU ${cpu.otherPureN} 个）` : ""}${cpu.otherCores >= 0.05 ? `，共 ${g1(cpu.otherCores)} 核` : ""}`;
      tipLines.push(`· ${oTip}`);
    }
    if (cpu.otherPureN > 0) {
      const opTip = `他人占用：${cpu.otherPureN} 个纯 CPU 任务`;
      tags.push(`<span class="prc-ctag other" ${tip(opTip)}>他人纯 CPU ×${cpu.otherPureN}</span>`);
    }
    const cBar = segBar(cSegs, {cls: cpu.used != null ? "bar prc-cpu-bar" : "bar prc-cpu-bar empty-bar", tip: tipLines.join("\n")});
    cpuRowHtml = `<div class="prc-cpu-row"><span class="prc-cpu-lbl">CPU</span>${cBar}<span class="prc-cpu-val num">${valTxt}</span></div>`;
    if (tags.length) cpuTagsHtml = `<div class="prc-cpu-tags">${tags.join("")}</div>`;
  }
  // 单机内存栏（#662）：与 CPU 栏同框同高，分段同全池内存行
  if (mem) {
    const mTip = [`内存：${g1(mem.used)} / ${g1(mem.lim)} GiB（收不回 ${g1(mem.anon)}），空闲 ${g1(mem.free)} GiB`, ...poolMemDets(mem).map(x => `· ${x}`)];
    memRowHtml = `<div class="prc-cpu-row"><span class="prc-cpu-lbl">内存</span>${segBar(poolMemSegs(mem), {cls: "bar prc-cpu-bar", tip: mTip.join("\n")})}<span class="prc-cpu-val num">${g1(mem.used)}/${g1(mem.lim)} G</span></div>`;
  }
  const cpuHtml = cpuRowHtml || memRowHtml ? `<div class="prc-cpu">${cpuRowHtml}${memRowHtml}${cpuTagsHtml}</div>` : "";
  // 紧凑项目摘要行（#548）：仅统计当前视图下后端放行的可见项目（在跑/排队），普通用户仅见本人项目，管理员在 #550 后可见全池各人项目
  let projsHtml = "";
  if (h.online && eh?.status) {
    const st = eh.status, projSum = new Map();
    for (const j of (st.running || [])) {
      if (j.hold || isOtherJob(j) || !visibleProject(j.project)) continue;
      const cur = projSum.get(j.project) || {run: 0, wait: 0};
      cur.run++;
      projSum.set(j.project, cur);
    }
    for (const w of (st.waiting || [])) {
      if (isOtherJob(w) || !visibleProject(w.project)) continue;
      const cur = projSum.get(w.project) || {run: 0, wait: 0};
      cur.wait++;
      projSum.set(w.project, cur);
    }
    if (projSum.size) {
      const pTags = [...projSum.entries()]
        .sort((a, b) => b[1].run - a[1].run || b[1].wait - a[1].wait || a[0].localeCompare(b[0]))
        .map(([pid, stP]) => {
          const nm = poolProjLabel(pid), bg = color(pid);
          const cnt = [stP.run ? `${stP.run}运` : "", stP.wait ? `${stP.wait}等` : ""].filter(Boolean).join("·");
          const pTip = `${nm}：在跑 ${stP.run} 个${stP.wait ? `，排队 ${stP.wait} 个` : ""}`;
          return `<span class="prc-ptag" style="--sc:${bg}" ${tip(pTip)}><i class="dot" style="background:${bg}"></i>${esc(nm)}<span class="prc-pcnt num">${cnt}</span></span>`;
        });
      projsHtml = `<div class="prc-projs">${pTags.join("")}</div>`;
    }
  }
  let footL = `<span class="sm mut">${esc(h.id)}</span>`;
  if (h.online) {
    if (cpu && cpu.cpuJobN > 0) {
      footL = `<span class="sm mut num">GPU ${cpu.gpuJobN} · CPU ${cpu.cpuJobN} · 排队 ${h.queued}</span>`;
    } else if (cpu && cpu.gpuJobN > 0) {
      footL = `<span class="sm mut num">GPU ${cpu.gpuJobN} · 排队 ${h.queued}</span>`;
    } else if (cpu) {
      footL = `<span class="sm mut num">运行 0 · 排队 ${h.queued}</span>`;
    } else {
      footL = `<span class="sm mut num">运行 ${h.running} · 排队 ${h.queued}</span>`;
    }
  }
  const footR = h.lease_end ? `<span class="sm nw">${leaseHtml(h.lease_end, "租期")}</span>` : "";
  return `<div class="prc${!h.online || h.returned ? " off" : ""}"${goAttr}>
    <div class="prc-hd"><span class="cdot" style="background:${dotBg}"></span><b class="prc-nm">${esc(h.label || h.id)}</b>${specTxt ? `<span class="prc-sp num">${esc(specTxt)}</span>` : ""}<span class="sp"></span>${stBadge}${etaTag}</div>
    ${slotsHtml}${cpuHtml}${projsHtml}
    <div class="prc-ft">${footL}${footR}</div></div>`;
}
function poolCandBar(admin) {
  if (!admin) return "";
  const hostIds = new Set((D.hosts || []).map(h => h.id));
  const outHosts = (D.hosts || []).filter(h => !h.pool_id && !isEphemeralHost(h) && !h.borrow && !isLocalDiskHost(h));
  const outFleet = (D.fleet?.servers || []).filter(s => s.manage ? !s.manage.hosted : !hostIds.has(s.id));
  if (!outHosts.length && !outFleet.length) return "";
  const parts = [
    outHosts.length ? `未入池常驻主机 <b>${outHosts.length}</b> 台` : "",
    outFleet.length ? `未登记常驻的组内服务器 <b>${outFleet.length}</b> 台` : "",
  ].filter(Boolean).join(" · ");
  const hostChips = outHosts.map(h => {
    const ng = h.status?.info?.gpus?.length, dh = DH.host(h.id);
    return `<a class="pcand-chip" href="${esc(dh)}" data-drw="${esc(dh)}"><span class="cdot" style="background:${hostDot(h)}"></span><b>${esc(h.label || h.id)}</b>${ng != null ? `<span class="mut num">${ng}卡</span>` : ""}</a>`;
  }).join("");
  const fleetChips = outFleet.map(s => {
    const h = DH.srv(s.id);
    return `<a class="pcand-chip" href="${esc(h)}" data-drw="${esc(h)}"><b>${esc(s.label || s.id)}</b>${s.holder ? `<span class="mut">${esc(s.holder)}</span>` : ""}</a>`;
  }).join("");
  return `<details class="card pool-cand"><summary class="pcand-sum">
    <span class="pcand-t">池外候选资源：<span class="mut">${parts}</span></span>
    <span class="sp"></span>
    <span class="sm mut nw">展开</span></summary>
    <div class="pcand-body">
      ${outHosts.length ? `<div class="pcand-grp"><span class="sm mut">常驻主机（可直接在新建/编辑算力池中勾选入池）：</span><div class="pcand-chips">${hostChips}</div></div>` : ""}
      ${outFleet.length ? `<div class="pcand-grp"><span class="sm mut">组内服务器（需先在平台服务器页登记为常驻主机后方可入池）：</span><div class="pcand-chips">${fleetChips}</div></div>` : ""}
      <div class="row wrap" style="gap:8px;margin-top:6px">${poolNewBtn("mini-btn")}<a class="btn mini-btn" href="#/hosts/scm">前往平台服务器</a></div>
    </div></details>`;
}

// 池的共享队列一句话（#581、#671，pool.queue_text 同一说法）：共享清单几条、认领中几行、借来的卡、积压几行
function poolQueueText(p) {
  const q = p.queue || {};
  const cl = Object.entries(q.claims || {}).sort(([a], [b]) => a < b ? -1 : 1);
  return [`共享清单 ${q.lists || 0} 条`, cl.length ? "认领中 " + cl.map(([h, n]) => `${h} ${n} 行`).join("、") : "",
    q.aid ? `借来的卡 ${q.aid.n} 台认领 ${q.aid.rows} 行` : "", q.backlog ? `积压 ${q.backlog} 行` : ""].filter(Boolean).join("；");
}
function poolPage() {
  const P = D.pool, admin = LIVE && !!ME?.admin, msg = PMSG ? `<div class="rn-state" style="margin-bottom:12px">${esc(PMSG)}</div>` : "";
  if (!P || (!P.error && !(P.pools || []).length)) {
    if (!admin) return `<div class="card empty">当前没有可用的共有型算力池（或你的账号不在任何共有池成员列表中）。</div>`;
    return msg + `<div class="card"><div class="chd wrap"><b>共有型算力池</b>${helpTip("pool_mode")}<span class="sp"></span>${poolNewBtn("pri")}</div>
      <div class="rn-note">还没有配置共有型算力池。将多台共用同一共享盘的常驻集群主机组成算力池后，组员只需向算力池提交清单，池内各台按人公平份额逐行认领其中的任务。</div>
      ${!canPoolManage() ? `<div class="sm mut" style="margin-top:8px">${POOL_LAN_TIP}</div>` : ""}</div>` + poolCandBar(admin) + schedCard();
  }
  if (P.error) return msg + `<div class="alerts"><div>⚠ 共有算力池配置错误：${esc(P.error)}</div></div>`
    + (admin ? `<div class="card"><div class="rn">${poolNewBtn("pri")}<span class="sm mut">${canPoolManage() ? "可在内网新建或修复算力池配置。" : POOL_LAN_TIP}</span></div></div>` : "");
  const ps = P.pools || [], now = D.generated;
  const showFull = !LIVE;
  const hostsById = new Map((D.hosts || []).map(h => [h.id, h]));
  const totOnline = ps.reduce((a, p) => a + (p.online || 0), 0), totHosts = ps.reduce((a, p) => a + (p.total || 0), 0);
  const totFree = ps.reduce((a, p) => a + (p.free_gpus || 0), 0), totGpus = ps.reduce((a, p) => a + (p.gpus || 0), 0);
  const totRun = ps.reduce((a, p) => a + (p.running || 0), 0), totQ = ps.reduce((a, p) => a + (p.queued || 0), 0);
  const totLists = ps.reduce((a, p) => a + (p.queue?.lists || 0), 0), totBacklog = ps.reduce((a, p) => a + (p.queue?.backlog || 0), 0);
  let s = msg + `<div class="kpis">
    <div class="kpi"><div class="k">共有算力池</div><div class="v">${ps.length}<small> 个</small></div><div class="s">${ps.map(p => esc(p.host_id)).join(" · ")}</div></div>
    <div class="kpi"><div class="k">在线主机</div><div class="v">${totOnline}<small> / ${totHosts} 台</small></div><div class="s">运行 ${totRun} · 排队 ${totQ}</div></div>
    <div class="kpi"><div class="k">空闲 GPU</div><div class="v">${totFree}<small> / ${totGpus} 张</small></div><div class="s">池内各台空出卡就认领下一行</div></div>
    <div class="kpi"><div class="k">共享清单</div><div class="v">${totLists}<small> 条</small></div><div class="s">积压 ${totBacklog} 行</div></div></div>`;
  for (const p of ps) {
    const memTag = Array.isArray(p.members)
      ? `<span class="sm mut">成员：${p.members.includes("*") ? "全部用户（*）" : esc(p.members.join("、") || "仅管理员")}</span>` : "";
    const modeTag = p.exclusive
      ? `<span class="badge b-mute" ${tip("独占模式：禁止向池内单台主机直投，请经算力池统一提交")}>独占 · 仅经 ${esc(p.host_id)}</span>`
      : `<span class="badge b-ok" ${tip("开放模式：既可经算力池提交也可直投单台")}>开放 · 允许直投</span>`;
    const cardsByHost = new Map(), cpuByHost = new Map(), memByHost = new Map();
    for (const h of p.hosts || []) {
      const eh = hostsById.get(h.id);
      cardsByHost.set(h.id, poolCardStates(h, eh, showFull));
      cpuByHost.set(h.id, poolCpuState(h, eh));
      memByHost.set(h.id, poolMemState(h, eh));
    }
    const shareAct = canPoolManage() ? `<button class="btn mini-btn" type="button" data-drw="${esc(DH.pool(p.id))}">调权重</button>` : "";
    const weightHtml = Array.isArray(p.shares) && p.shares.length
      ? poolWeightBar(p.shares, p.gpus, {compact: true, meName: ME?.name || "", actionHtml: shareAct}) : "";
    const waterHtml = poolWaterBar(p, hostsById, cpuByHost, memByHost, showFull);
    const racksHtml = (p.hosts || []).length
      ? `<div class="pracks">${(p.hosts || []).map(h => poolRackCard(h, hostsById.get(h.id), cardsByHost.get(h.id), cpuByHost.get(h.id), memByHost.get(h.id), showFull, now)).join("")}</div>`
      : `<div class="empty">这个池里还没有配置主机。</div>`;
    const q = p.queue || {};
    const qItems = Array.isArray(q.items) ? q.items : [];
    const qTotal = q.items_total ?? qItems.length;
    const qOther = qItems.filter(isOtherJob).length, qOwn = qItems.length - qOther;
    const qTrunc = !!(q.items_truncated || qTotal > qItems.length);
    const qCntText = qOther > 0
      ? (qTrunc ? `共 ${qTotal}（仅显示前 ${qItems.length}：本人 ${qOwn} / 他人 ${qOther}）` : `共 ${qTotal} · 本人 ${qOwn} / 他人 ${qOther}`)
      : (qTrunc ? `共 ${qTotal}（仅显示前 ${qItems.length}）` : `共 ${qTotal}`);
    let queueHtml = "";
    if (qItems.length) {
      const qRows = qItems.map(item => ({...item, h: item.host ? (hostsById.get(item.host) || {id: item.host, label: item.host}) : null, pool_id: p.id, pool_label: p.label}));
      const qMeta = qTrunc ? {truncatedPools: [{id: p.id, label: p.label || p.id, shown: qItems.length, total: qTotal}]} : null;
      queueHtml = `<div class="pq-sec"><div class="pq-hd"><span class="sub" style="margin:0">排队中</span><span class="badge b-mute pq-cnt num">${esc(qCntText)}</span><span class="sp"></span><span class="sm mut">${esc(poolQueueText({queue: q}))}</span></div>`
        + waitingTable(qRows, true, {fold: true, limit: 8, keyPrefix: "pq:" + p.id, flat: true, poolRank: true, waitMeta: qMeta}) + `</div>`;
    } else if (q.lists || q.backlog) {
      queueHtml = `<div class="pq-empty sm mut">当前无排队任务 · ${esc(poolQueueText({queue: q}))}</div>`;
    } else {
      queueHtml = `<div class="pq-empty sm mut">当前没有共享清单 · 可向 <code>${esc(p.host_id)}</code> 提交实验清单，池内各台按公平份额逐行认领</div>`;
    }
    const metaParts = [memTag, `<span class="sm mut">${esc(poolQueueText(p))}</span>`].filter(Boolean);
    s += `<div class="card pool-card"><div class="chd wrap"><b>${esc(p.label)}</b><code class="sm">${esc(p.host_id)}</code>${modeTag}${helpTip("pool_mode")}<span class="sp"></span>
      <span class="sm mut num">在线 ${p.online}/${p.total} 台 · 空 ${p.free_gpus}/${p.gpus} 卡</span>${poolEditBtn(p.id)}</div>
      <div class="row wrap" style="gap:4px 12px;margin:-4px 0 8px">${metaParts.join("")}</div>
      ${weightHtml}${waterHtml}${racksHtml}${queueHtml}</div>`;
  }
  return s + poolCandBar(admin) + schedCard();
}

function poolLeave() {
  PM = null;
  if (POP?.k === "pl-del" || POP?.k === "pl-prom" || POP?.k === "pl-dem") popClose();
}
function poolFillForm(st, p) {
  const mems = Array.isArray(p?.members) ? p.members.map(x => String(x).toLowerCase()) : [];
  const all = mems.includes("*");
  const hs = (p?.hosts || []).map(h => typeof h === "string" ? h : h.id).filter(Boolean);
  const weights = {};
  if (p?.member_weights && typeof p.member_weights === "object") {
    for (const [k, v] of Object.entries(p.member_weights)) {
      const n = Number(v);
      if (k && Number.isFinite(n) && n > 0 && n <= 1000 && Math.abs(n - 1) >= 1e-9) weights[String(k).toLowerCase()] = +(n.toFixed(3));
    }
  }
  const admSet = new Set((st.opts?.admins || []).map(a => a.name.toLowerCase()));
  const weightAdmins = new Set(Object.keys(weights).filter(k => admSet.has(k)));
  st.form = {
    id: p ? p.id : "",
    label: p ? (p.label || "") : "",
    exclusive: p ? p.exclusive !== false : true,
    user_root_prefix: p ? (p.user_root_prefix || "") : "",
    hosts: new Set(hs),
    members: new Set(all ? [] : mems),
    allMembers: all,
    weights,
    weightAdmins,
    editW: null,
    forceDel: false,
    promAck: false,
  };
  st.origHosts = new Set(hs);
}
function poolSelectedGpus(st) {
  const optMap = new Map((st.opts?.hosts || []).map(h => [h.id, h]));
  const snapMap = new Map((D.hosts || []).map(h => [h.id, h]));
  let tot = 0;
  for (const hid of st.form.hosts) {
    const oh = optMap.get(hid), sh = snapMap.get(hid);
    const n = typeof oh?.gpus === "number" ? oh.gpus : (sh?.status?.info?.gpus?.length || 0);
    if (n > 0) tot += n;
  }
  return tot;
}
function poolWeightItems(st) {
  const f = st.form, users = st.opts?.users || [], admins = st.opts?.admins || [];
  const byLow = new Map();
  for (const u of users) byLow.set(u.name.toLowerCase(), {user: u.name.toLowerCase(), raw: u.name, name: u.fleet_person || u.name, admin: false});
  for (const a of admins) byLow.set(a.name.toLowerCase(), {user: a.name.toLowerCase(), raw: a.name, name: a.fleet_person || a.name, admin: true});
  const list = [];
  const seen = new Set();
  const add = low => {
    if (!low || seen.has(low)) return;
    seen.add(low);
    const meta = byLow.get(low) || {user: low, raw: low, name: low, admin: false};
    const w = f.weights[low] > 0 ? f.weights[low] : 1;
    list.push({...meta, weight: w});
  };
  if (f.allMembers) for (const u of users) add(u.name.toLowerCase());
  else for (const m of f.members) add(m);
  for (const a of admins) {
    const low = a.name.toLowerCase();
    if (f.weightAdmins.has(low) || (f.weights[low] > 0 && Math.abs(f.weights[low] - 1) >= 1e-9)) add(low);
  }
  const tot = list.reduce((acc, r) => acc + r.weight, 0);
  for (const r of list) r.pct = tot > 0 ? +(100 * r.weight / tot).toFixed(1) : 0;
  return list;
}
function poolWeightSyncDom() {
  if (!PM || typeof document === "undefined") return;
  const rows = poolWeightItems(PM), gpus = poolSelectedGpus(PM), tot = rows.reduce((a, r) => a + r.weight, 0);
  const wrap = document.getElementById("plwbar");
  if (wrap) {
    const html = poolWeightBar(rows, gpus, {id: "plwbar"});
    wrap.outerHTML = html;
  }
  const anyCustom = rows.some(r => Math.abs(r.weight - 1) >= 1e-9);
  const rst = document.querySelector('[data-pl="pwreset"]');
  if (rst) rst.disabled = !canPoolManage() || PM.busy || PM.loading || !anyCustom;
  for (const r of rows) {
    const pctTxt = tot > 0 ? `${Math.round(100 * r.weight / tot)}%` : "0%";
    const est = gpus > 0 && tot > 0 ? ` · 约 ${(gpus * r.weight / tot).toFixed(1)} 卡` : "";
    const escU = typeof CSS !== "undefined" && CSS.escape ? CSS.escape(r.user) : r.user;
    const sh = document.querySelector(`[data-pw-share="${escU}"]`);
    if (sh) sh.textContent = pctTxt + est;
    const valBtn = document.querySelector(`button[data-pl="pwe"][data-v="${escU}"]`);
    if (valBtn) valBtn.textContent = `×${wtxt(r.weight)}`;
    const dn = document.querySelector(`button[data-pl="pwd"][data-v="${escU}"]`);
    if (dn) dn.disabled = !canPoolManage() || PM.busy || wStep(r.weight, -1) == null;
    const up = document.querySelector(`button[data-pl="pwu"][data-v="${escU}"]`);
    if (up) up.disabled = !canPoolManage() || PM.busy || wStep(r.weight, 1) == null;
    for (const q of document.querySelectorAll(`button[data-pl="pwset"][data-v="${escU}"]`)) {
      q.classList.toggle("on", Math.abs(Number(q.dataset.w) - r.weight) < 1e-9);
    }
  }
}
function poolWeightSet(user, w, {domOnly = false} = {}) {
  if (!PM) return;
  const low = String(user || "").toLowerCase(), n = +(Number(w).toFixed(3));
  if (!low || !Number.isFinite(n) || n <= 0 || n > 1000) return;
  if (Math.abs(n - 1) < 1e-9) delete PM.form.weights[low];
  else PM.form.weights[low] = n;
  PM.dirty = true;
  PM.err = null;
  if (domOnly) { PENDING = true; poolWeightSyncDom(); }
  else render(false);
}
function poolWCancel() {
  if (!PM?.form?.editW) return;
  PM.form.editW = null;
  render(false);
}
function poolWCommit(user, raw) {
  if (!PM?.form?.editW || PM.form.editW.user !== user) return;
  PM.form.editW = null;
  const s = String(raw ?? "").trim().replace(/^[×xX]\s*/, "");
  if (!s) return render(false);
  const v = Number(s);
  if (!Number.isFinite(v) || v <= 0 || v > 1000) {
    PM.err = "成员调度权重要写 0 到 1000 之间的正数";
    return render(false);
  }
  poolWeightSet(user, v);
}
async function poolLoadOpts(st, quiet = false) {
  const visit = st.visit;
  if (!quiet) st.loading = true;
  st.optsErr = null;
  try {
    const r = await api("api/pools/options", {cache: "no-store"});
    const j = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(j.error || "HTTP " + r.status);
    if (PM !== st || st.visit !== visit) return;
    st.opts = j;
    if (!st.isNew && !st.dirty) {
      const p = (j.pools || []).find(x => x.id === st.id);
      if (p) poolFillForm(st, p);
    }
  } catch (e) {
    if (PM === st && st.visit === visit) st.optsErr = "读取候选主机与成员失败：" + (e.message || e);
  }
  if (PM === st && st.visit === visit) { st.loading = false; render(false); }
}
function poolValidation(st) {
  const f = st.form, pid = f.id.trim();
  if (st.isNew) {
    if (!pid) return "请填写算力池 ID";
    if (!POOL_ID_RE.test(pid)) return "池 ID 须字母开头，仅含字母、数字、_ 或 -，最多 32 位";
    if (POOL_RESERVED.has(pid.toLowerCase())) return `池 ID 不能使用保留名 ${pid}`;
    if ((st.opts?.pools || D.pool?.pools || []).some(p => p.id === pid)) return `算力池 ${pid} 已存在`;
    if ((st.opts?.hosts || []).some(h => h.id === pid)) return `池 ID 不能与主机 ${pid} 重名`;
  }
  if (f.label.trim().length > 40) return "显示名称最多 40 个字";
  const urp = (f.user_root_prefix || "").trim();
  if (urp && (!urp.startsWith("/") || urp.split("/").includes("..") || /[\r\n\0]/.test(urp))) {
    return "成员项目目录围栏须为绝对路径，且不能含 .. 或换行";
  }
  if (!f.hosts.size) return "至少选择一台同 worker_home 的常驻集群主机";
  return "";
}
function poolDrawer(id) {
  const isNew = !id;
  if (!PM || PM.isNew !== isNew || PM.id !== id) {
    const snapP = !isNew ? (D.pool?.pools || []).find(x => x.id === id) : null;
    PM = {id, isNew, visit: Date.now(), loading: false, opts: null, optsErr: null, busy: false, err: null, note: null, dirty: false, form: null, origHosts: new Set()};
    poolFillForm(PM, snapP);
    if (canPoolManage()) poolLoadOpts(PM);
  }
  const st = PM, f = st.form, can = canPoolManage(), dis = !can || st.busy || st.loading ? " disabled" : "";
  const curPool = !isNew ? ((st.opts?.pools || []).find(x => x.id === id) || (D.pool?.pools || []).find(x => x.id === id)) : null;
  if (!isNew && !curPool && !st.loading) {
    return dHead(`<span class="fav">${icon("zap")}</span>`, `编辑算力池 · ${esc(id)}`, "找不到这个算力池")
      + `<div class="db"><div class="card empty">hosts.toml 中没有算力池 <code>${esc(id)}</code>（可能已被删除）。</div></div>`
      + `<footer class="dft"><div class="rn"><button class="btn" type="button" data-dclose>关闭</button></div></footer>`;
  }
  const pidTrim = f.id.trim();
  const entryPreview = pidTrim ? (pidTrim === "pool" ? "pool" : `pool:${pidTrim}`) : "pool:<id>";
  const basic = `<div class="aform">
      <label>算力池 ID<input class="ain" data-plf="id" value="${esc(f.id)}" placeholder="如 a100 或 pool" maxlength="32" autocomplete="off"${isNew ? dis : " readonly"}></label>
      <label>显示名称（可选）<input class="ain" data-plf="label" value="${esc(f.label)}" placeholder="如 A100 共有池（留空默认用池 ID）" maxlength="40" autocomplete="off"${dis}></label>
    </div>
    <div class="sm mut" style="margin-top:6px">${isNew ? `字母开头，仅含字母、数字、_ 或 -；提交入口将为 <code id="plentry">${esc(entryPreview)}</code>（填 <code>pool</code> 为默认池）。` : `提交入口：<code>${esc(entryPreview)}</code>（池 ID 创建后不可更改）。`}</div>
    <div style="margin-top:10px">
      <div class="sm mut" style="margin-bottom:5px">提交模式</div>
      <div class="seg form-seg" role="radiogroup" aria-label="提交模式">
        <button type="button" role="radio" aria-checked="${f.exclusive}" class="${f.exclusive ? "on" : ""}" data-pl="mode" data-v="1"${dis}>独占模式</button>
        <button type="button" role="radio" aria-checked="${!f.exclusive}" class="${!f.exclusive ? "on" : ""}" data-pl="mode" data-v="0"${dis}>开放模式</button>
      </div>
      <div class="sm mut" style="margin-top:5px">${f.exclusive
        ? "推荐：禁止对池内单台主机直接 <code>worker add</code>，所有任务统一经池入口公平调度。"
        : "开放：既可经池入口提交，也允许有权限的用户直投池内单台主机。"}</div>
    </div>
    <div style="margin-top:10px">
      <label>成员项目目录围栏 <code>user_root_prefix</code>（多人池推荐）
        <input class="ain" data-plf="user_root_prefix" value="${esc(f.user_root_prefix)}" placeholder="如 /root/data1/{user}、{person} 或 {disk_dir}（留空不限制）" autocomplete="off"${dis}>
      </label>
      <div class="sm mut" style="margin-top:5px">仅约束普通用户经本池提交的清单目录前缀（管理员不受限），与池调度目录 <code>worker_home</code> 互不锁死；支持 <code>{user}</code>（账号名）、<code>{user_lower}</code>、<code>{person}</code>（组内人员名）与 <code>{disk_dir}</code>（共享盘个人目录）按用户各自隔离。</div>
      <div class="rn-state" id="plurpwarn" style="margin-top:6px${(f.allMembers || f.members.size > 0) && !f.user_root_prefix.trim() ? "" : ";display:none"}">推荐多人共享盘算力池配置 <code>user_root_prefix</code>（如 <code>/root/data1/{user}</code>、<code>{person}</code> 或 <code>{disk_dir}</code>）；留空时普通成员可向共享盘他人未登记目录提交路径（单人或无需隔离可留空）。</div>
    </div>`;

  // 池内主机复选列表：按已选主机自动约束同域 worker_home，异域或已归属他池主机自动标灰说明原因；
  // 编辑已有池且仍有未完成清单时，保持锁定原池共享域（与后端 save_pool 一致，防误切域丢共享清单）
  // 没跑完的清单数：管理接口（pool.manage_data 的 lists，同 pool_activity：共享队列里没跑完的）；没取到时按池卡统计
  const listsN = curPool?.lists ?? (curPool?.queue?.lists || 0), hasAct = listsN > 0;
  const lockedHome = !isNew && hasAct && curPool?.worker_home ? curPool.worker_home : null;
  const allHosts = st.opts?.hosts || [];
  const fleetSrvs = st.opts?.fleet_servers || [];
  let targetHome = lockedHome;
  if (!targetHome) for (const h of allHosts) if (f.hosts.has(h.id) && h.worker_home) { targetHome = h.worker_home; break; }
  const poolHostOpt = h => {
    const checked = f.hosts.has(h.id);
    if (h.pool_id && h.pool_id !== (isNew ? "" : id)) return {checked, disabled: true, why: `已归属「${h.pool_label || h.pool_id}」（单机单池互斥）`, ord: 2};
    if (!h.eligible && !checked) return {checked, disabled: true, why: h.why || "不可入池", ord: 3};
    if (targetHome && h.worker_home !== targetHome && !checked) {
      const rsn = lockedHome ? `与原池共享域不同（${h.worker_home}），有未完成清单时不可切换` : `worker_home 不同（${h.worker_home}，当前已选 ${targetHome}）`;
      return {checked, disabled: true, why: rsn, ord: 2};
    }
    return {checked, disabled: false, why: h.returned ? "已归还（取消勾选即可移出池）" : "", ord: checked ? 0 : 1};
  };
  const sortedHosts = [...allHosts].sort((a, b) => poolHostOpt(a).ord - poolHostOpt(b).ord || a.id.localeCompare(b.id));
  const hostRows = sortedHosts.map(h => {
    const s = poolHostOpt(h), lock = !can || st.busy || s.disabled;
    const demOpen = can && h.from_fleet && !h.pool_id && h.can_demote && popIs("pl-dem", h.id);
    const demBtn = can && h.from_fleet && !h.pool_id
      ? (h.can_demote
        ? popConfirm(
          `<button class="btn mini-btn" type="button" data-pl="demask" data-v="${esc(h.id)}"${st.busy ? " disabled" : ""}>撤回常驻</button>`,
          demOpen,
          !demOpen ? "" : `<div class="rk-say"><b>撤回常驻主机「${esc(h.label || h.id)}」（<code>${esc(h.id)}</code>）</b>：将从 <code>hosts.toml</code> 的 <code>[[hosts]]</code> 移除，恢复按组内服务器管理。</div>
            ${POP?.err ? `<div class="rn-err">${esc(POP.err)}</div>` : ""}`,
          `<button class="btn pri dz" type="button" data-pl="demgo" data-v="${esc(h.id)}"${st.busy ? " disabled" : ""}>${st.busy ? "撤回中…" : "确认撤回"}</button>`,
          true
        )
        : `<button class="btn mini-btn" type="button" disabled ${tip(h.demote_why || "当前不可撤回常驻")}>撤回常驻</button>`)
      : "";
    return `<div class="pl-row${s.disabled ? " mut" : ""}">
      <label class="pl-lbl"><input type="checkbox" data-plf="host" data-v="${esc(h.id)}"${s.checked ? " checked" : ""}${lock ? " disabled" : ""}>
      <span class="pl-m"><span class="pl-t"><b>${esc(h.label || h.id)}</b><code class="sm">${esc(h.id)}</code><span class="chip">${esc(h.worker_home || "—")}</span>${h.from_fleet ? `<span class="badge b-mute">源自组内</span>` : ""}</span>
      ${s.why ? `<span class="sm mut">${esc(s.why)}</span>` : ""}</span></label>${demBtn ? `<span class="pl-ops">${demBtn}</span>` : ""}</div>`;
  }).join("");
  const multiHomes = new Set(allHosts.filter(h => h.eligible && h.worker_home).map(h => h.worker_home)).size > 1;
  const multiHomeTip = multiHomes
    ? `<div class="sm mut" style="margin-top:6px">检测到多个不同 <code>worker_home</code> 的候选主机；如需合并入同一算力池，请在 <code>hosts.toml</code> 中将相关主机的 <code>worker_home</code> 统一设为多用户公共路径（如 <code>/root/data1/labmon</code>）并重启对应 worker。</div>` : "";
  const fleetBadge = fs => fs.state === "borrowed" ? `<span class="badge b-warn">${esc(fs.status)}</span>`
    : fs.state && fs.state !== "monitor_only" && fs.state !== "no_account" ? `<span class="badge b-ok">${esc(fs.status)}</span>`
    : `<span class="badge b-mute">${esc(fs.status || "仅监控")}</span>`;
  const fleetRows = fleetSrvs.map(fs => {
    const h = DH.srv(fs.id);
    const canProm = can && !!fs.can_promote;
    const promOpen = canProm && popIs("pl-prom", fs.id);
    const promPop = canProm ? popConfirm(
      `<button class="btn mini-btn" type="button" data-pl="promask" data-v="${esc(fs.id)}"${st.busy ? " disabled" : ""}>登记为常驻</button>`,
      promOpen,
      !promOpen ? "" : `<div class="rk-say"><b>将「${esc(fs.label || fs.id)}」（<code>${esc(fs.id)}</code>）登记为常驻主机</b>：将写入 <code>hosts.toml</code>（<code>worker = "auto"</code>、<code>share = "pool"</code>）并唤醒采集，随后可在上方勾选入池。</div>
        <div class="rk-need"><label class="sm pop-ck"><input type="checkbox" data-plf="promAck"${f.promAck ? " checked" : ""}${st.busy ? " disabled" : ""}> 已与持有人${fs.holder ? `（${esc(fs.holder)}）` : ""}说好，同意纳入常驻调度</label></div>
        ${POP?.err ? `<div class="rn-err">${esc(POP.err)}</div>` : ""}`,
      `<button class="btn pri" type="button" data-pl="promgo" data-v="${esc(fs.id)}"${st.busy || !f.promAck ? " disabled" : ""}>${st.busy ? "登记中…" : "确认登记"}</button>`,
      true
    ) : "";
    return `<div class="pl-row${canProm ? "" : " mut"}" style="cursor:default">
      <span class="pl-m"><span class="pl-t"><b>${esc(fs.label || fs.id)}</b><code class="sm">${esc(fs.id)}</code>${fleetBadge(fs)}${fs.holder ? `<span class="sm mut">${esc(fs.holder)}</span>` : ""}${fs.pool ? `<span class="chip">${esc(fs.pool)}</span>` : ""}</span>
      <span class="sm mut">${esc(fs.why || "暂不可直接入池")}</span></span>
      <span class="pl-ops">${promPop}<a class="btn mini-btn" href="${esc(h)}" data-drw="${esc(h)}">去组内页</a></span></div>`;
  }).join("");
  const fleetSec = fleetSrvs.length
    ? `<div class="sub" style="margin-top:12px;display:flex;align-items:center;gap:8px"><span>组内服务器（未登记为常驻 · ${fleetSrvs.length} 台）</span><span class="sp"></span><a class="btn mini-btn" href="#/hosts/scm">打开平台服务器</a></div>
       <div class="pl-list">${fleetRows}</div>` : "";
  const removedHosts = !isNew ? [...st.origHosts].filter(x => !f.hosts.has(x)) : [];
  const homeIntro = `<div class="sm mut" style="margin-bottom:6px">池内调度元数据目录 <code>worker_home</code>（同池主机须共用；建议设为多用户公共路径如 <code>/root/data1/labmon</code>，各成员项目代码与数据目录由上方 <code>user_root_prefix</code> 按用户各自隔离）。</div>`;
  const hostsBody = st.loading ? `<div class="empty">正在读取主机清单…</div>`
    : st.optsErr ? `<div class="rn-err">${esc(st.optsErr)}</div>`
    : !can ? `<div class="empty">${POOL_LAN_TIP}</div>`
    : (st.note ? `<div class="rn-state" style="margin-bottom:8px">${esc(st.note)}</div>` : "")
      + homeIntro
      + (fleetSrvs.length ? `<div class="sub" style="margin-top:4px">可选调度主机（<code>[[hosts]]</code>）</div>` : "")
      + (hostRows ? `<div class="pl-list">${hostRows}</div>` : `<div class="empty">主机清单里还没有可加入算力池的常驻集群主机。</div>`)
      + multiHomeTip
      + (removedHosts.length ? `<div class="rn-state">已取消勾选 ${esc(removedHosts.join("、"))}：移出主机不会中断在跑任务，移出后它不再认领本池的共享清单，由池内其他主机接着认领。</div>` : "")
      + fleetSec;
  const hostsExtra = targetHome
    ? `<span class="sm mut">池调度目录 <code>worker_home</code>：<code>${esc(targetHome)}</code></span>`
    : `<span class="sm mut">同池主机须共用同一 <code>worker_home</code></span>`;

  // 池成员复选列表：管理员默认有权，此处配置普通用户或 *
  const users = st.opts?.users || [];
  const extraMems = [...f.members].filter(m => !users.some(u => u.name.toLowerCase() === m));
  const userItems = [...users, ...extraMems.map(name => ({name, fleet_person: null, unknown: true}))];
  const memRows = userItems.map(u => {
    const low = u.name.toLowerCase(), ck = f.allMembers || f.members.has(low), lock = !can || st.busy || f.allMembers;
    return `<label class="pl-row${f.allMembers ? " mut" : ""}">
      <input type="checkbox" data-plf="member" data-v="${esc(low)}"${ck ? " checked" : ""}${lock ? " disabled" : ""}>
      <span class="pl-m"><span class="pl-t"><b>${esc(u.name)}</b>${u.fleet_person ? `<span class="sm mut">${esc(u.fleet_person)}</span>` : ""}${u.unknown ? `<span class="badge b-warn">账号不存在</span>` : ""}</span></span></label>`;
  }).join("");
  const memBody = st.loading ? `<div class="empty">正在读取账号列表…</div>`
    : !can ? `<div class="empty">${POOL_LAN_TIP}</div>`
    : `<div class="sm mut" style="margin-bottom:6px">管理员默认有权使用所有算力池，此处仅配置普通用户成员。</div>
       <div class="pl-list">
         <label class="pl-row"><input type="checkbox" data-plf="allMembers"${f.allMembers ? " checked" : ""}${dis}>
           <span class="pl-m"><span class="pl-t"><b>全部普通用户（<code>*</code>）</b></span><span class="sm mut">允许所有已开通的普通用户经池入口提交任务</span></span></label>
         ${memRows || `<div class="empty">还没有已开通的普通用户账号（可在「人员与账号」开通）。</div>`}
       </div>`;

  // 多用户调度权重可视化区（#455）：选好成员后实时预览彩色分段条，支持步进、点击直输、滑块、快捷档与一键恢复均分
  const wRows = !st.loading && can ? poolWeightItems(st) : [];
  const selGpus = poolSelectedGpus(st);
  const totW = wRows.reduce((a, r) => a + r.weight, 0);
  const anyCustomW = wRows.some(r => Math.abs(r.weight - 1) >= 1e-9);
  const adminsLeft = (st.opts?.admins || []).filter(a => !wRows.some(r => r.user === a.name.toLowerCase()));
  const admAddHtml = can && !st.loading && adminsLeft.length
    ? `<div class="pw-adms">${adminsLeft.map(a => `<button type="button" class="btn mini-btn" data-pl="pwaddadm" data-v="${esc(a.name.toLowerCase())}"${dis}>+ 为管理员 ${esc(a.fleet_person || a.name)} 设权重</button>`).join("")}</div>` : "";
  const wListHtml = wRows.map((r, i) => {
    const c = poolMemColor(r.name, i), w = r.weight, pctTxt = totW > 0 ? `${Math.round(100 * w / totW)}%` : "0%";
    const est = selGpus > 0 && totW > 0 ? ` · 约 ${(selGpus * w / totW).toFixed(1)} 卡` : "";
    const avIn = avatarInner(r.raw || r.user);
    const av = `<span class="fav sm${avIn.has ? " has-av" : ""}" style="--pc:${esc(c)}" aria-hidden="true">${avIn.has ? avIn.html : esc(pabbr(r.name))}</span>`;
    const ed = f.editW?.user === r.user;
    const dnTo = wStep(w, -1), upTo = wStep(w, 1);
    const mid = ed
      ? `<input type="text" inputmode="decimal" class="num win" data-plwin="${esc(r.user)}" value="${esc(f.editW.val)}" aria-label="${esc(r.name)} 的权重（0 到 1000）" autocomplete="off">`
      : `<button type="button" class="num wval" data-pl="pwe" data-v="${esc(r.user)}" aria-label="输入 ${esc(r.name)} 权重"${dis} ${tip("点击直接输入自定义权重（0–1000，不含 0）")}>×${wtxt(w)}</button>`;
    const cap = `<span class="flag wcap pw-cap"><button type="button" class="btn wb" data-pl="pwd" data-v="${esc(r.user)}" aria-label="调低权重"${!can || st.busy || dnTo == null ? " disabled" : ""} ${tip(dnTo == null ? "已是最低一档" : `调低到 ×${wtxt(dnTo)}`)}>−</button>${mid}<button type="button" class="btn wb" data-pl="pwu" data-v="${esc(r.user)}" aria-label="调高权重"${!can || st.busy || upTo == null ? " disabled" : ""} ${tip(upTo == null ? "已是最高一档" : `调高到 ×${wtxt(upTo)}`)}>+</button></span>`;
    const rng = `<input type="range" class="pw-rng" min="0" max="${PW_SLIDER_MARKS.length - 1}" step="1" value="${pwSliderIdx(w)}" data-plf="pwrange" data-v="${esc(r.user)}" aria-label="${esc(r.name)} 权重滑块"${dis}>`;
    const qks = `<span class="pw-qks">${PW_QUICK.map(q => `<button type="button" class="pw-qk${Math.abs(w - q) < 1e-9 ? " on" : ""}" data-pl="pwset" data-v="${esc(r.user)}" data-w="${q}"${dis}>×${wtxt(q)}</button>`).join("")}</span>`;
    const rmAdm = r.admin ? `<button type="button" class="btn mini-btn" data-pl="pwrmadm" data-v="${esc(r.user)}"${dis} ${tip("移除管理员自定义权重并恢复默认 ×1")}>移除</button>` : "";
    return `<div class="pw-row">
      <div class="pw-top"><span class="pw-who">${av}<span class="pw-nm">${esc(r.name)}</span>${r.raw && r.name !== r.raw ? `<span class="sm mut">${esc(r.raw)}</span>` : ""}${r.admin ? `<span class="badge b-mute">管理员</span>` : ""}</span>
        <span class="pw-share num" data-pw-share="${esc(r.user)}">${pctTxt}${est}</span>${rmAdm}</div>
      <div class="pw-ctrl">${cap}${rng}${qks}</div></div>`;
  }).join("");
  const weightResetBtn = can && !st.loading && wRows.length
    ? `<button type="button" class="btn mini-btn" data-pl="pwreset"${st.busy || !anyCustomW ? " disabled" : ""} ${tip(anyCustomW ? "把本池所有成员权重重置为 ×1（均分）" : "当前已全部均分")}>恢复均分</button>` : "";
  const weightBody = st.loading ? `<div class="empty">正在读取成员列表…</div>`
    : !can ? `<div class="empty">${POOL_LAN_TIP}</div>`
    : !wRows.length ? `<div class="sm mut">选择池成员后可按人配置调度权重（未设置或等于 1 默认均分）。</div>${admAddHtml}`
    : `<div class="sm mut" style="margin-bottom:6px">仅对本算力池生效：按「近期用量 ÷ 权重」比较先后，权重越大分得卡时越多（省略或 1 为均分，范围 0–1000）。</div>`
      + poolWeightBar(wRows, selGpus, {id: "plwbar"})
      + `<div class="pw-list">${wListHtml}</div>`
      + admAddHtml;

  // 固定底栏 + 编辑态 popConfirm 删除确认
  const vErr = can && !st.loading ? poolValidation(st) : "";
  const delOpen = !isNew && popIs("pl-del", id);
  const delWarn = hasAct ? `<div class="rk-need"><div>该算力池当前仍有 ${listsN} 条没跑完的清单。</div>
    <label class="sm pop-ck"><input type="checkbox" data-plf="forceDel"${f.forceDel ? " checked" : ""}${st.busy ? " disabled" : ""}> 强制删除（不中断已在主机上运行的任务，在跑的行原样跑完）</label></div>` : "";
  const delPop = !isNew && can ? popConfirm(
    `<button class="btn danger" type="button" data-pl="delask"${st.busy ? " disabled" : ""}>删除算力池</button>`,
    delOpen,
    !delOpen ? "" : `<div class="rk-say"><b>删除算力池「${esc(curPool?.label || id)}」（<code>${esc(entryPreview)}</code>）</b>：将从 <code>hosts.toml</code> 移除该池配置。</div>
      ${delWarn}${POP?.err ? `<div class="rn-err">${esc(POP.err)}</div>` : ""}`,
    `<button class="btn pri dz" type="button" data-pl="delgo"${st.busy || (hasAct && !f.forceDel) ? " disabled" : ""}>${st.busy ? "删除中…" : "确认删除"}</button>`,
    true
  ) : "";
  const foot = can
    ? `<div class="rn"><button class="btn pri" type="button" data-pl="save"${st.busy || st.loading || !!vErr ? " disabled" : ""}>${st.busy ? "保存中…" : isNew ? "新建算力池" : "保存"}</button>
       <button class="btn" type="button" data-dclose${st.busy ? " disabled" : ""}>关闭</button>
       <span class="sm mut" id="plverr">${esc(vErr)}</span><span class="sp"></span>${delPop}</div>${st.err ? `<div class="rn-err">${esc(st.err)}</div>` : ""}`
    : `<div class="rn"><button class="btn" type="button" data-dclose>关闭</button><span class="sm mut">${POOL_LAN_TIP}</span></div>`;
  return dHead(`<span class="fav">${icon("zap")}</span>`, isNew ? "新建算力池" : `编辑算力池 · ${esc(curPool?.label || id)}`,
      isNew ? "组合同共享盘常驻集群主机，提供统一公平调度入口" : `${esc(entryPreview)} · 改完自动写入 hosts.toml 并唤醒采集`)
    + `<div class="db">${dSec("基本设置", basic)}${dSec("池内主机", hostsBody, hostsExtra)}${dSec("池成员", memBody)}${dSec("多用户调度权重", weightBody, weightResetBtn)}</div>`
    + `<footer class="dft">${foot}</footer>`;
}
function poolInput(t, how) {
  if (!PM || !canPoolManage()) return;
  const k = t.dataset.plf, f = PM.form;
  PM.err = null;
  if (k === "id" || k === "label" || k === "user_root_prefix") {
    f[k] = t.value; PM.dirty = true;
    if (how === "input") {
      PENDING = true;
      const err = poolValidation(PM), sb = document.querySelector('[data-pl="save"]'), ve = document.getElementById("plverr"), en = document.getElementById("plentry"), uw = document.getElementById("plurpwarn");
      if (sb) sb.disabled = PM.busy || PM.loading || !!err;
      if (ve) ve.textContent = err;
      if (en && k === "id") { const p = f.id.trim(); en.textContent = p ? (p === "pool" ? "pool" : `pool:${p}`) : "pool:<id>"; }
      if (uw && k === "user_root_prefix") uw.style.display = (f.allMembers || f.members.size > 0) && !f.user_root_prefix.trim() ? "" : "none";
      return;
    }
  } else if (k === "host") {
    const v = t.dataset.v;
    t.checked ? f.hosts.add(v) : f.hosts.delete(v);
    PM.dirty = true;
  } else if (k === "allMembers") {
    f.allMembers = t.checked;
    PM.dirty = true;
  } else if (k === "member") {
    const v = t.dataset.v;
    t.checked ? f.members.add(v) : f.members.delete(v);
    PM.dirty = true;
  } else if (k === "pwrange") {
    const v = t.dataset.v, idx = Number(t.value), val = PW_SLIDER_MARKS[idx];
    if (v && val != null) poolWeightSet(v, val, {domOnly: how === "input"});
    return;
  } else if (k === "forceDel") {
    f.forceDel = t.checked;
  } else if (k === "promAck") {
    f.promAck = t.checked;
  }
  render(false);
}
async function poolAct(act, d) {
  if (!PM || !canPoolManage() || PM.busy) return;
  const st = PM, f = st.form, visit = st.visit;
  if (act === "mode") {
    f.exclusive = d.v === "1"; st.dirty = true; st.err = null;
    return render(false);
  }
  if (act === "pwe" && d.v) {
    const low = String(d.v).toLowerCase(), cur = f.weights[low] > 0 ? f.weights[low] : 1;
    f.editW = {user: low, val: wtxt(cur)};
    render(false);
    const escU = typeof CSS !== "undefined" && CSS.escape ? CSS.escape(low) : low;
    const inp = document.querySelector?.(`input[data-plwin="${escU}"]`);
    if (inp) { inp.focus?.(); inp.select?.(); }
    return;
  }
  if ((act === "pwd" || act === "pwu") && d.v) {
    const low = String(d.v).toLowerCase(), cur = f.weights[low] > 0 ? f.weights[low] : 1;
    f.editW = null;
    const to = wStep(cur, act === "pwd" ? -1 : 1);
    if (to != null) poolWeightSet(low, to);
    return;
  }
  if (act === "pwset" && d.v && d.w != null) {
    f.editW = null;
    poolWeightSet(d.v, Number(d.w));
    return;
  }
  if (act === "pwreset") {
    f.editW = null;
    f.weights = {};
    st.dirty = true; st.err = null;
    return render(false);
  }
  if (act === "pwaddadm" && d.v) {
    f.weightAdmins.add(String(d.v).toLowerCase());
    st.dirty = true;
    return render(false);
  }
  if (act === "pwrmadm" && d.v) {
    const low = String(d.v).toLowerCase();
    f.weightAdmins.delete(low);
    delete f.weights[low];
    if (f.editW?.user === low) f.editW = null;
    st.dirty = true;
    return render(false);
  }
  if (act === "delask" && !st.isNew) {
    f.forceDel = false;
    popToggle("pl-del", st.id);
    return render(false);
  }
  if (act === "promask" && d.v) {
    f.promAck = false; st.err = null;
    popToggle("pl-prom", d.v);
    return render(false);
  }
  if (act === "demask" && d.v) {
    st.err = null;
    popToggle("pl-dem", d.v);
    return render(false);
  }
  if (act === "promgo" && d.v) {
    if (!f.promAck) return;
    st.busy = true; st.err = null;
    if (POP?.k === "pl-prom") POP.err = null;
    render(false);
    try {
      const r = await postJSON("api/fleet/promote", {id: d.v, confirmed: true});
      const j = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(j.error || "HTTP " + r.status);
      if (PM === st && st.visit === visit) {
        popClose();
        f.promAck = false;
        st.busy = false;
        st.note = j.msg || `已将 ${d.v} 登记为常驻主机`;
        await poolLoadOpts(st, true);
        collectNow(false);                             // 后端已 wake_dirty() 唤醒新配置采集，复用该轮不逼出第二轮（#554）
      }
    } catch (e) {
      if (PM === st && st.visit === visit) {
        st.busy = false;
        if (POP?.k === "pl-prom") POP.err = e.message || String(e);
        else st.err = e.message || String(e);
        render(false);
      }
    }
    return;
  }
  if (act === "demgo" && d.v) {
    st.busy = true; st.err = null;
    if (POP?.k === "pl-dem") POP.err = null;
    render(false);
    try {
      const r = await postJSON("api/fleet/demote", {id: d.v});
      const j = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(j.error || "HTTP " + r.status);
      if (PM === st && st.visit === visit) {
        popClose();
        f.hosts.delete(d.v);
        st.busy = false;
        st.note = j.msg || `已撤回 ${d.v} 的常驻主机登记`;
        await poolLoadOpts(st, true);
        collectNow(false);                             // 复用后端刚唤醒的新配置采集轮次（#554）
      }
    } catch (e) {
      if (PM === st && st.visit === visit) {
        st.busy = false;
        if (POP?.k === "pl-dem") POP.err = e.message || String(e);
        else st.err = e.message || String(e);
        render(false);
      }
    }
    return;
  }
  if (act === "save") {
    const verr = poolValidation(st);
    if (verr) { st.err = verr; return render(false); }
    st.busy = true; st.err = null; render(false);
    try {
      const mw = {};
      for (const r of poolWeightItems(st)) {
        if (Math.abs(r.weight - 1) >= 1e-9) mw[r.user] = r.weight;
      }
      const payload = {
        id: st.isNew ? f.id.trim() : st.id,
        label: f.label.trim() || null,
        hosts: [...f.hosts],
        members: f.allMembers ? ["*"] : [...f.members],
        member_weights: mw,
        exclusive: !!f.exclusive,
        user_root_prefix: f.user_root_prefix.trim() || null,
        create: st.isNew,
      };
      const r = await postJSON("api/pools/save", payload);
      const j = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(j.error || "HTTP " + r.status);
      if (PM === st && st.visit === visit) {
        poolLeave();
        poolMsg(j.msg || "已保存算力池配置");
        closeDrw();
        return collectNow(false);                      // 后端已 wake_dirty() 唤醒新配置采集，复用该轮避免双轮叠加等待（#554）
      }
    } catch (e) {
      if (PM === st && st.visit === visit) { st.busy = false; st.err = e.message || String(e); render(false); }
    }
    return;
  }
  if (act === "delgo" && !st.isNew) {
    st.busy = true; st.err = null;
    if (POP?.k === "pl-del") POP.err = null;
    render(false);
    try {
      const r = await postJSON("api/pools/remove", {id: st.id, force: !!f.forceDel});
      const j = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(j.error || "HTTP " + r.status);
      if (PM === st && st.visit === visit) {
        poolLeave();
        poolMsg(j.msg || "已删除算力池");
        closeDrw();
        return collectNow(false);                      // 复用后端刚唤醒的新配置采集轮次，避免双轮叠加等待（#554）
      }
    } catch (e) {
      if (PM === st && st.visit === visit) {
        st.busy = false;
        if (POP?.k === "pl-del") POP.err = e.message || String(e);
        else st.err = e.message || String(e);
        render(false);
      }
    }
  }
}

// 调度规则短句与算法说明唯一生成（#789：总览「项目与调度」融合卡与算力池页「调度」卡共用）
function schedRuleMeta(ps, {hid = false} = {}) {
  const S = D.sched || {}, {on: allOn} = schedOn();
  const on = allOn.filter(p => ps.includes(p)), fo = ps.filter(p => p.focus), pa = ps.filter(p => p.paused), many = schedPeople();
  // 按人分组（#23）：pk 相同的排在一起，组按这人近期用量合计从小到大（与放行的先后一致），组内照原顺序
  // 普通用户只下发本人项目（#441），groups.length <= 1 时不再渲染多余的人分组头与空「按人轮流」副标题
  const groups = [];
  for (const p of ps) { const g = groups.find(g => pkOf(g[0]) === pkOf(p)); g ? g.push(p) : groups.push([p]); }
  const grouped = many && groups.length > 1;
  const gUse = g => g[0].puse;
  if (grouped) groups.sort((a, b) => gUse(a) / pwOf(a[0]) - gUse(b) / pwOf(b[0]));
  const list = g => (g.some(p => on.includes(p)) ? g.filter(p => on.includes(p)) : g).map(p => `${esc(pname(p.id))} ×${wtxt(swVal(p))}`).join("、");
  const activeGroups = groups.filter(g => g.some(p => on.includes(p)));
  const rule = [fo.length ? `${fo.map(p => esc(pname(p.id) + flagText("focus", p))).join("、")} 优先${many ? "（在各自主人的项目里）" : ""}` : "",
    grouped && activeGroups.length ? `按人轮流（${activeGroups.map(g => `${esc(who(g[0]))}${Math.abs(pwOf(g[0]) - 1) > 1e-6 ? ` ×${wtxt(pwOf(g[0]))}` : ""}：${list(g)}`).join("；")}）`
      : `${fo.length ? "其余" : ""}按份额轮流（${(on.length ? on : ps).map(p => `${esc(pname(p.id))} ×${wtxt(swVal(p))}`).join("、")}）`,
    pa.length ? `${pa.map(p => esc(pname(p.id) + flagText("paused", p))).join("、")} 暂停中` : ""].filter(Boolean).join("；");
  const how = `份额按人算（分人/项目两层）：先比人，仅在全池 ≥2 人在跑或排队（竞争态）时按动态切片累计各人 GPU 用量 ÷ 人员权重（默认 1，可在算力池按成员调整，单人独用不攒人层债；无估时任务按保守 30 分钟预记），小的先放；同一人的项目之间优先的先，照旧按全量卡·时 ÷ 项目权重，小的先（用量${S.pool_only ? "只算算力池成员主机上的卡·时，借来的卡与池外主机不算" : "是同一共享盘各主机上的卡·时"}，${wtxt(S.hl_h)} 小时减半）。卡在资源上等满 ${wtxt(S.cap_min)} 分钟的成为屏障，后面只放它放行前跑得完的。`
    + "\nworker 每轮按这套规则放行，推演也用它（排位与预计开始见任务卡的等待）。不抢占：正在跑的不停。\n权重、优先与暂停可在此调整，对所有主机（含之后加入的）生效。"
    + (hid ? "\n这里只列你的项目；全部项目的调度在算力池页。" : "");
  return {on, fo, pa, many, groups, grouped, gUse, rule, how};
}

// 算力池页全量调度卡（列全站可见项目、按人分组与改他人权重）；总览本人项目调度已并入 home.js 的 projectsSchedCard（#789）
function schedCard() {
  const S = D.sched, known = p => D.projects.some(x => x.id === p.id);
  const ps = S?.projects || [];
  if (!ps.length) return "";
  const {groups, grouped, gUse, rule, how} = schedRuleMeta(ps);
  const edit = ps.some(p => canWrite(p.id));
  const row = p => {
    const now = [p.cards ? `占 ${wtxt(p.cards)} 张卡` : "", p.queued ? `排队 ${p.queued}` : "", p.waiting ? `${p.waiting} 个在等` : ""].filter(Boolean).join(" · ");
    return `<tr><td><span class="nw"><span class="dot" style="background:${color(p.id)}"></span> ${known(p) ? `<a href="#/p/${encodeURIComponent(p.id)}">${esc(pname(p.id))}</a>` : esc(p.id)}</span>
        ${p.focus ? ` <span class="badge b-ok" ${tip(flagTip("focus", p))}>优先${p.focus.hosts ? "（部分主机）" : ""}</span>` : ""}${p.paused ? ` <span class="badge b-mute" ${tip(flagTip("paused", p))}>暂停中${p.paused.hosts ? "（部分主机）" : ""}</span>` : ""}</td>
      <td class="nw">${schedW(p)}</td><td style="min-width:170px">${shareBar(p)}</td><td class="sm">${now || `<span class="mut">—</span>`}</td>
      <td class="sm nw" ${p.wait_n ? tip(`近 1 天开始的 ${p.wait_n} 个任务，从排到队首（单元：申请）到放行平均等的时间`) : ""}>${p.wait_avg == null ? `<span class="mut">—</span>` : dur(p.wait_avg * 60)}</td>
      ${edit ? `<td class="r nw">${canWrite(p.id) ? schedBtns(p) : ""}</td>` : ""}</tr>`;
  };
  const head = g => {
    const pw = pwOf(g[0]);
    const pwBadge = Math.abs(pw - 1) > 1e-6 ? ` <span class="badge b-ok" ${tip(`该成员在算力池中的调度权重为 ×${wtxt(pw)}`)}>×${wtxt(pw)}</span>` : "";
    return `<tr class="sch-pp"><td><b>${esc(who(g[0]))}</b>${pwBadge} <span class="sm mut">${g.length} 个项目</span></td><td></td><td style="min-width:170px">${personBar(g)}</td>
      <td class="sm mut" colspan="${edit ? 3 : 2}">竞争期合计 ${g1(gUse(g))} 卡·时</td></tr>`;
  };
  return `<div class="card"><div class="chd wrap"><b>调度</b>${helpTip("sched")}<span class="sm mut">${rule}
      <span class="ii" ${tip(how)}>ⓘ</span></span></div>
    ${SMSG ? `<div class="rn-state">${esc(SMSG)}</div>` : ""}
    ${grouped ? "" : myPersonShareStrip(ps)}
    <div class="scroll"><table class="schtbl"><tr class="m-hd"><th>项目</th><th ${tip("同一人的项目之间，用量除以它再比；没写的为 1")}>权重</th><th ${tip("人行：竞争期用量占全员竞争期总用量的比例（竖线为按人员权重应得）；项目行：本人名下多项目间的全量用量占比（竖线为按项目权重应得，仅 1 个活跃项目时收起）")}>已用 / 应得</th><th>此刻</th><th>平均等</th>${edit ? "<th></th>" : ""}</tr>
    ${grouped ? groups.map(g => head(g) + g.map(row).join("")).join("") : ps.map(row).join("")}</table></div></div>`;
}
// 调度的写回（POST /sched/<what>）：回执写进 SMSG（smsg），1 分钟后收起
let SMT = 0;
const smsg = m => { SMSG = m; clearTimeout(SMT); SMT = setTimeout(() => { SMSG = null; render(false); }, 60000); };
async function schedPost(what, body, quiet = false) {
  const r = await postJSON(`sched/${what}`, body);
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(j.error || "HTTP " + r.status);
  if (!quiet) smsg(j.msg);
  return j;
}
function schedWeightSet(pid, to) {
  const p = D.sched?.projects.find(x => x.id === pid);
  if (!p) return;
  const norm = +(Number(to).toFixed(3));
  if (!Number.isFinite(norm) || norm <= 0 || norm > 1000) return;
  const prev = swCur(p);
  if (prev?.timer) clearTimeout(prev.timer);
  const seq = (prev?.seq || 0) + 1;
  const base = prev ? prev.base : p.w;
  const e = {w: norm, base, timer: 0, seq, post: !!prev?.post, t: Date.now()};
  SWB.set(pid, e);
  render(false);
  e.timer = setTimeout(() => schedWeightFlush(pid, seq), W_DEBOUNCE_MS);
}
async function schedWeightFlush(pid, seq) {
  const e = SWB.get(pid);
  if (!e || e.seq !== seq) return;
  e.timer = 0; e.post = true;
  const to = e.w;
  try {
    const j = await schedPost("weight", {project: pid, weight: to}, true);
    const cur = SWB.get(pid);
    if (cur && cur.seq === seq) {
      cur.post = false; cur.base = to; cur.t = Date.now();
      smsg(j.msg);
      render(false);
    } else if (cur) {
      // 期间用户又调了新值：不覆盖新值与提示，只刷新回滚基准
      cur.base = to;
    }
  } catch (err) {
    const cur = SWB.get(pid);
    if (cur && cur.seq === seq) {
      smsg("改权重没成：" + (err.message || err));
      const p = D.sched?.projects.find(x => x.id === pid);
      if (cur.base != null && (!p || Math.abs(p.w - cur.base) >= 1e-9)) {
        SWB.set(pid, {w: cur.base, base: cur.base, timer: 0, seq, post: false, t: Date.now()});
      } else {
        SWB.delete(pid);
      }
      render(false);
    }
  } finally {
    if (typeof uiReloadSchedule === "function" && UI_PENDING) uiReloadSchedule();
  }
}
function schedWCancel() {
  if (!WED) return;
  WED = null;
  render(false);
}
function schedWCommit(pid, raw) {
  if (!WED || WED.pid !== pid) return;
  WED = null;
  const s = String(raw ?? "").trim().replace(/^[×xX]\s*/, "");
  if (!s) return render(false);
  const v = Number(s);
  if (!Number.isFinite(v) || v <= 0 || v > 1000) {
    smsg("权重要写 0 到 1000 之间的正数");
    return render(false);
  }
  const p = D.sched?.projects.find(x => x.id === pid), norm = +(v.toFixed(3));
  if (p && Math.abs(norm - swVal(p)) < 1e-9) return render(false);
  schedWeightSet(pid, norm);
}
async function schedAct(act, pid) {
  if (!canWrite(pid)) return;
  const P = POP;
  if (act === "we") {
    if (!canWeight()) return;
    const p = D.sched?.projects.find(x => x.id === pid);
    if (!p) return;
    WED = {pid, val: wtxt(swVal(p))};
    render(false);
    const inp = document.querySelector?.(`input[data-win="${typeof CSS !== "undefined" && CSS.escape ? CSS.escape(pid) : pid}"]`);
    if (inp) { inp.focus?.(); inp.select?.(); }
    return;
  }
  if (act === "wd" || act === "wu") {
    if (!canWeight()) return;
    WED = null;
    const p = D.sched?.projects.find(x => x.id === pid), to = p && wStep(swVal(p), act === "wd" ? -1 : 1);
    if (to == null) return;
    return schedWeightSet(pid, to);
  }
  if (act === "f") popToggle("sf", pid, whenInit());
  else if (act === "uf") popToggle("su", pid);
  else if (act === "p") popToggle("sp", pid, whenInit());
  else if (act === "ur") popToggle("sr", pid);
  else {
    if (act === "fgo" && whenStop("schu", P.until, P.wnow)) return;
    if (act === "pgo" && whenStop("schp", P.until, P.wnow)) return;
    const body = act === "fgo" || act === "pgo" ? {project: pid, until: whenT(P.until)} : {project: pid};
    P.busy = true; P.err = null; render(false);
    try {
      await schedPost({fgo: "focus", ufgo: "unfocus", pgo: "pause", urgo: "resume"}[act], body);
      POP = null; whenBlur();
      return collectNow(false);                      // 后端 _sched 已 wake_dirty() 唤醒采集，复用本轮不逼出第二轮（#554）
    } catch (e) { if (POP) { POP.busy = false; POP.err = e.message || String(e); } }
  }
  render(false);
}
// 等待表的排位解释：worker 的 admit 逐条比的（fair_key：这人的用量、同一人里的优先、用量 ÷ 权重、先来先跑；屏障），同一台主机上排在它前面的是谁
// 普通用户视角下 D.sched.projects 不含他人项目（#441）：元数据不可见时省略权重与归属，不误写默认「权重 1」或「看板上没有的项目」
function rankTip(x, ws) {
  const cap = D.sched?.cap_min ?? 30;
  const isPoolRow = x.pool_id != null;
  if (isOtherJob(x)) {
    const sm = waitStateMeta(x);
    const rN = isPoolRow ? (x.pool_rank ?? null) : (x.pos?.n ?? null);
    const lines = [rN != null ? `他人排队 · 排第 ${rN}` : "他人排队"];
    if (x.pos?.barrier) lines.push(`等满 ${cap} 分钟已成屏障：后面的仅放其放行前跑得完的任务`);
    if (x.since) lines.push(`已等 ${dur(D.generated - x.since)}`);
    lines.push(`状态：${sm.why}`);
    return lines.join("\n");
  }
  if (!x.pos) {
    if (x.held) return x.held === "paused" ? "清单已暂停，不参与排队" : "被临时指令挡住，不参与排队";
    if (x.dep) return "依赖还没满足，不参与排队（满足后从那时起排）";
    if (x.backlog) return x.pool_rank != null ? `池内待认领积压 · 顺位 #${x.pool_rank}，按公平份额与空卡顺序自动认领` : "池内待认领积压，按公平份额与空卡顺序自动认领";
    return "";
  }
  const P = x.pos;
  const rankN = isPoolRow ? (x.pool_rank ?? P.n) : P.n;
  const same = isPoolRow
    ? ws.filter(y => y.pool_id === x.pool_id && (y.pool_rank != null || y.pos))
    : ws.filter(y => !y.pool_id && y.h && y.h === x.h && y.pos);
  const prev = isPoolRow && x.pool_rank != null
    ? same.find(y => y.pool_rank === x.pool_rank - 1)
    : same.find(y => y.pos?.n === P.n - 1);
  const sp = y => !isOtherJob(y) && D.sched?.projects?.find(p => p.id === y.project), sx = sp(x), sprev = prev && sp(prev), many = schedPeople();
  const mate = !!prev && !isOtherJob(prev) && (prev.project === x.project || (!!sx && !!sprev && pkOf(sprev) === pkOf(sx)));
  const prevName = !prev ? "" : isOtherJob(prev) ? "他人排队" : (prev.project === x.project ? prev.name : pname(prev.project));
  const pp = prev?.pos;
  const ahead = !prev ? "没有排在它前面的"
    : isOtherJob(prev) ? `前面是他人排队${pp?.barrier ? "（已成屏障）" : ""}`
    : !pp ? `前面是 ${prevName}`
    : pp.starve && !P.starve ? `前面的 ${prevName} 已等满 ${dur(pp.starve * 60)}，排到最前（防饿死）`
    : pp.owner_prio && !P.owner_prio ? `前面的 ${pname(prev.project)} 属于本机机主，个人共享机有空资源时机主优先放行`
    : !mate && (pp.puse ?? 0) < (P.puse ?? 0) - 1e-9
      ? (sprev ? `前面的 ${pname(prev.project)} 是${who(sprev)}的，这人近期${pp.pw || P.pw ? "按权重折算" : ""}用得更少（${g1(pp.puse)} < ${g1(P.puse)} 卡·时）`
               : `前面的 ${pname(prev.project)} 所属人员近期${P.pw ? "按权重折算" : ""}用得更少（${g1(pp.puse)} < ${g1(P.puse)} 卡·时）`)
    : pp.focus && !P.focus ? `前面的 ${pname(prev.project)} 优先`
    : prev.project === x.project ? `前面的 ${prev.name} 是同一项目、先来的` : (pp.ratio != null && P.ratio != null && pp.ratio < P.ratio) ? `前面的 ${pname(prev.project)} 是 ${pp.ratio}，更小` : `前面的 ${pname(prev.project)} 也是 ${pp.ratio ?? P.ratio}，它先来`;
  const hostObj = x.h || waitHostById(x.host);
  const where = isPoolRow ? (x.pool_label || "算力池") : (hostObj ? hostShort(hostObj) : "主机");
  const headLine = isPoolRow
    ? `${where} 池内排队第 ${rankN} 位（共 ${same.length} 个${x.pool_rank != null && P.n != null && x.pool_rank !== P.n ? `；单机排位 #${P.n}` : ""}）`
    : `${where} 上在等的 ${same.length} 个里排第 ${P.n}`;
  return [headLine,
    ...(P.owner_prio ? ["机主优先：个人共享机上有空资源时机主本人项目非抢占优先放行"] : []),
    ...(many && P.puse != null ? [P.pw && Math.abs(P.pw - 1) > 1e-9
      ? `先比人：${sx ? who(sx) : "所属人员"}名下竞争期用量 ÷ 人员权重（×${wtxt(P.pw)}）= ${g1(P.puse)} 卡·时，比别人小的先`
      : `先比人：${sx ? who(sx) : "所属人员"}名下几个项目的竞争期用量合计 ${g1(P.puse)} 卡·时，比别人小的先`] : []),
    P.focus ? `${pname(x.project)} 优先（focus），排在${many ? "同一人" : ""}不优先的项目前面` : "没有优先（focus）",
    ...(P.ratio != null ? [`轮到它时 ${pname(x.project)} 的用量 ÷ 权重 = ${P.ratio}${sx ? `（权重 ${wtxt(swVal(sx))}）` : ""}；${ahead}`] : [ahead]),
    `已等 ${x.since ? dur(D.generated - x.since) : "—"}` + (P.starve ? `，等满 ${dur(P.starve * 60)}，排到所有没等这么久的前面（防饿死）` : "")
      + (P.barrier ? `，等满 ${cap} 分钟又卡在资源上，成了屏障：${P.starve ? "前后的" : "后面的"}都只放它放行前跑得完的`
      : P.behind ? `${P.behind[0] ? `；${pname(P.behind[0])} 的 ${P.behind[1]}` : `；${P.behind[1] || "他人任务"}`} 等满 ${cap} 分钟成了屏障，这个在它放行前跑不完，让它先` : (x.since && D.generated - x.since < cap * 60) ? `，还没等满 ${cap} 分钟` : ""),
    `在等：${x.why}`].join("\n");
}

// 记录（overview.records，经 /records.json 取）：每种事件的中文名、色调与分类见 overview.py 的 EVENT_KINDS，随快照带来
const evk = k => D.event_kinds?.[k] || [k, "mute", "queue"];
const RECS = {};                   // 记录片段：查询串 → {rows, more, gen, busy, err}；全局页采集了新的一轮才重取
const recQ = (f, n) => new URLSearchParams({...f, limit: n}).toString();
function recs(q) {
  if (!LIVE) return {rows: [], off: true};
  const c = RECS[q];
  if (!c || (c.gen !== D.generated && !c.busy)) loadRecs(q);
  return c || {rows: null};
}
async function loadRecs(q) {
  RECS[q] = {...(RECS[q] || {}), busy: true};
  let unchanged = false;
  try {
    const res = await etagFetch("records.json?" + q, "recs:" + q, {retry: true});
    if (res.notModified) {
      unchanged = true;
      RECS[q] = {...(RECS[q] || {}), gen: D.generated, busy: false, err: null};
    } else {
      RECS[q] = {...res.body, gen: D.generated};
    }
  } catch (e) { RECS[q] = {rows: RECS[q].rows || [], err: "记录读不了：" + (e.message || e), gen: D.generated}; }
  if (!unchanged) render(false);
}
// 一段记录（总览的记录卡、主机页、服务器与人员的抽屉、我的账号最近推送）：最近 n 条，末尾链到记录页的同一筛选
function recSlice(f, n, empty = "还没有记录。", o = {}) {
  const c = recs(recQ(f, n)), qs = new URLSearchParams(f).toString();
  const href = o.moreHref || `#/log${qs ? "?" + qs : ""}`, moreLabel = o.moreLabel || "全部记录 →";
  if (c.off) return `<div class="empty">记录要经看板服务（labmon serve）打开才看得到。</div>`;
  if (!c.rows) return `<div class="empty">读取中…</div>`;
  return (c.rows.length ? recList(c.rows, {showHost: !f.host && !o.hideHost, hideTo: !!o.hideTo}) : `<div class="empty">${esc(empty)}</div>`)
    + `<div class="sm" style="margin-top:6px"><a href="${esc(href)}">${esc(moreLabel)}</a>${c.err ? ` <span class="rn-err">${esc(c.err)}</span>` : ""}</div>`;
}
// 折叠态仅读已有缓存不发请求（#519），展开后由 recSlice 按需拉取
const recNote = (f, n) => { const r = RECS[recQ(f, n)]?.rows; return r?.length ? tsHM(r[0].t) : r ? "无" : ""; };
// 一串记录（记录页、总览的记录卡、主机页、抽屉里的片段同用）。合成事：一次平台操作（开始到完成或停下；平台操作一次只做一个）
// 连同期间与结束后 5 分钟里这几台的连接、平台类记录合成一条；挨着的同一类、同一台的合成一条（×N）。点 ×N 展开
const RCAT = {link: "wifi", op: "cloud", config: "gear", lease: "hourglass", keepalive: "shield", disk: "db", sched: "zap", queue: "list", notify: "bell", board: "dash"};
const REXP = new Set();            // 展开着的合并记录（按其中最新一条的 rowKey）
const hostsOf = e => e.hosts || (e.host ? [e.host] : []);
function recGroup(rows) {
  const ops = [], inOp = new Map(), out = [];
  for (let i = rows.length - 1; i >= 0; i--) {                       // 从旧到新：开始配上随后的完成或停下
    const e = rows[i], o = ops.at(-1);
    if (e.kind === "op_start") ops.push({start: e, end: null, rows: []});
    else if ((e.kind === "op_done" || e.kind === "op_fail") && o && !o.end) o.end = e;
  }
  ops.forEach((o, i) => {
    const hs = hostsOf(o.start), t1 = o.end ? o.end.t + 300 : ops[i + 1]?.start.t ?? Infinity;
    for (const e of rows) {
      const mine = e === o.start || e === o.end || !inOp.has(e) && !e.kind.startsWith("op_") && e.t >= o.start.t && e.t <= t1
        && (e.kind === "login" ? e.t <= (o.end?.t ?? t1) : ["link", "op"].includes(evk(e.kind)[2]) && hostsOf(e).length && hostsOf(e).every(h => hs.includes(h)));
      if (mine) { inOp.set(e, o); o.rows.push(e); }
    }
  });
  for (const e of rows) {
    const o = inOp.get(e);
    if (o) { if (e === (o.end || o.start)) out.push({op: o}); continue; }
    const isNotify = e.kind === "notify" || e.kind === "session_notify";
    const p = out.at(-1), k = isNotify ? `notify|${out.length}|${rowKey(e)}` : e.report_id ? `${e.kind}|${e.report_id}` : e.kind + "|" + hostsOf(e).join(",");
    if (!isNotify && p?.k === k && new Date(p.rows[0].t * 1000).toDateString() === new Date(e.t * 1000).toDateString()) p.rows.push(e);
    else out.push({k, rows: [e]});
  }
  return out;
}
// 这条记录说的是哪台：组内服务器取当时的使用人（who），自用主机取标签
function recName(id, e) {
  const h = D.hosts.find(x => x.id === id), x = D.fleet && [...D.fleet.servers, ...D.fleet.mine].find(v => v.id === id);
  return h ? h.label : x ? (e?.who || x.holder) : id;
}
// 正文：只说一台的，去掉正文开头重复的「名字（id）」（记录页前面有它的小签，主机页、抽屉里本来就是它）
function recText(e) {
  const hs = hostsOf(e);
  if (hs.length !== 1) return e.msg;
  const x = D.fleet && [...D.fleet.servers, ...D.fleet.mine].find(v => v.id === hs[0]), h = D.hosts.find(v => v.id === hs[0]);
  const ns = [hs[0], e.who, x?.holder, h?.label].filter(Boolean).map(n => n.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"));
  const t = e.msg.replace(new RegExp(`^(?:${ns.join("|")})(?:（[^）]*）)?\\s*`), "");
  return t || e.msg;
}
// 点一行去哪：在用主机打开主机详情抽屉，未登记的组内服务器开平台服务器抽屉，保活守护的设置开守护抽屉，人员的改动开这人的抽屉；已经在那儿了就不链（recDest 是不看当前地址的去处）
const recTarget = e => { const h = recDest(e); return h && h !== location.hash ? h : null; };
function recDest(e) {
  const hs = hostsOf(e), id = hs[0];
  let h = null;
  if (hs.length === 1) h = D.hosts.some(x => x.id === id) ? DH.host(id) : D.fleet?.servers.some(x => x.id === id) ? DH.srv(id) : null;
  else if (!hs.length) h = evk(e.kind)[2] === "keepalive" || /保活守护/.test(e.msg) ? DH.auto() : e.who && fops().people?.[e.who] ? DH.person(e.who)
    : e.project && D.projects.some(p => p.id === e.project) ? "#/p/" + encodeURIComponent(e.project) : null;
  return h;
}
const recNav = h => !h ? "" : `${parseDrw(h) ? "data-drw" : "data-go"}="${esc(h)}" tabindex="0" role="link"`;
function reportTriagePop(e) {
  if (!LIVE || !ME?.admin || !e.report_id) return "";
  const rid = e.report_id, open = popIs("rtriage", rid), d = open ? POP.draft : {};
  const btn = `<button class="mini-btn" data-rtriage="open" data-rid="${esc(rid)}">${e.triage ? "改处置" : "处置"}</button>`;
  const opts = Object.entries(REPORT_TRIAGE_META).map(([k, [lab]]) => `<option value="${esc(k)}"${d.status === k ? " selected" : ""}>${esc(lab)}</option>`).join("");
  const body = open ? `<div class="rt-form"><b>处置回执 · ${esc(rid)}</b>
    <label>状态<select data-pop-field="status">${opts}</select></label>
    <span class="sm mut">${esc(REPORT_TRIAGE_META.fixed?.[0] || "")}、${esc(REPORT_TRIAGE_META.deployed?.[0] || "")}随合并与部署自动推进，这里只用来更正</span>
    <label>关联公开单号（可选）<input type="number" min="1" step="1" inputmode="numeric" data-pop-field="issue" placeholder="例如 379" value="${esc(d.issue ?? "")}"></label>
    <label>一句话说明（可选，留空清空）<input type="text" maxlength="200" data-pop-field="note" placeholder="简述原因或处理方式" value="${esc(d.note ?? "")}"></label>
    ${POP.err ? `<div class="rn-err">${esc(POP.err)}</div>` : ""}</div>` : "";
  const go = open ? `<button class="btn pri" data-rtriage="save" data-rid="${esc(rid)}" ${POP.busy ? "disabled" : ""}>${POP.busy ? "保存中…" : "保存"}</button>` : "";
  return popConfirm(btn, open, body, go, true);
}
function _findReportRow(rid) {
  const fromLog = LOG?.rows?.find(x => x.kind === "report" && x.report_id === rid);
  if (fromLog) return fromLog;
  for (const c of Object.values(RECS)) {
    const hit = c?.rows?.find(x => x.kind === "report" && x.report_id === rid);
    if (hit) return hit;
  }
  return null;
}
function _patchReportTriage(rid, tr) {
  if (LOG?.rows) for (const x of LOG.rows) if (x.kind === "report" && x.report_id === rid) x.triage = tr;
  for (const c of Object.values(RECS)) if (c?.rows) for (const x of c.rows) if (x.kind === "report" && x.report_id === rid) x.triage = tr;
}
async function reportTriageAct(act, rid) {
  if (!LIVE || !ME?.admin || !rid) return;
  if (act === "open") {
    const cur = _findReportRow(rid)?.triage;
    popToggle("rtriage", rid, {draft: {status: cur?.status || "accepted", issue: cur?.issue != null ? String(cur.issue) : "", note: cur?.note || ""}});
    return render(false);
  }
  if (act !== "save" || !popIs("rtriage", rid) || POP.busy) return;
  const ref = POP, d = ref.draft || {}, rawIssue = String(d.issue ?? "").trim();
  let issue = null;
  if (rawIssue) {
    if (!/^[1-9]\d*$/.test(rawIssue) || +rawIssue > 1e7) { ref.err = "关联单号要是正整数"; return render(false); }
    issue = Number(rawIssue);
  }
  const note = String(d.note ?? "").trim();
  if (note.length > 200) { ref.err = "说明最多 200 字"; return render(false); }
  ref.busy = true; ref.err = null; render(false);
  try {
    const r = await postJSON("api/report/triage", {report_id: rid, status: d.status || "accepted", issue, note}, {json: true});
    if (!r.ok) throw new Error(r.body?.error || "HTTP " + r.status);
    if (r.body?.triage) _patchReportTriage(rid, r.body.triage);
    if (POP === ref) POP = null;
  } catch (e) {
    if (POP === ref) { ref.busy = false; ref.err = e.message || String(e); }
  }
  render(false);
}
function recList(rows, o = {}) {
  const tm = t => o.day ? tsHM(t) : ts(t);
  const chips = e => o.showHost ? hostsOf(e).map(id => `<button class="rchip" data-rf="${esc(id)}" ${tip(`只看 ${recName(id, e)}（${id}）的记录`)}>${esc(recName(id, e))}</button>`).join("") : "";
  const proj = e => e.project ? projCell({...e, link: D.projects.some(p => p.id === e.project) ? e.project : null}) : "";
  const kids = rs => rs.map(e => { const [k, c] = evk(e.kind);
    return `<span class="nw">${tm(e.t)}</span><span class="k" style="color:var(--${c === "mute" ? "muted" : c})">${e.msg.startsWith(k) ? "" : esc(k)}</span><span>${esc(e.msg)}${e.detail ? `<span class="mut"> · ${esc(e.detail)}</span>` : ""}</span>`; }).join("");
  const row = r => {
    const open = r.kids && REXP.has(r.key), go = recNav(r.target);
    return `<div class="rr ${r.tone}${r.tone === "mute" ? " dim" : ""}" data-mk="r:${esc(r.key)}" ${go}><span class="rr-tm">${r.time}</span><span class="rr-ic">${icon(RCAT[r.cat] || "list")}</span>
      <div class="rr-b"><div class="rr-m">${r.label ? `<span class="rr-k">${esc(r.label)}</span>` : ""}${r.chips}<span class="rr-x">${r.text}</span>${r.badge || ""}${r.kids
        ? `<button class="rr-n${open ? " on" : ""}" data-rexp="${esc(r.key)}" aria-expanded="${open}">${r.more}${icon("chev")}</button>` : ""}</div>
      ${r.extra || ""}${r.detail ? `<div class="rr-d">${esc(r.detail)}</div>` : ""}${open ? `<div class="rr-kids">${r.kids}</div>` : ""}</div>${go ? icon("chevr") : ""}</div>`;
  };
  return `<div class="rl${o.day ? "" : " long"}">` + recGroup(rows).map(it => {
    if (it.op) {
      const {start, end, rows: rs} = it.op, name = start.msg.replace(/^开始/, "").split("：")[0], [lab, tone] = end ? evk(end.kind) : ["进行中", "warn"];
      const tail = end ? end.msg.slice(end.msg.indexOf(name) + name.length).replace(/^（[^）]*）/, "").replace(/^完成：?/, "") : "";
      return row({tone, cat: "op", label: name, chips: chips(start), text: "", badge: `<span class="badge b-${tone}">${esc(lab)}</span>`, detail: tail,
                  time: tm(start.t), key: rowKey(end || start), target: recTarget(start), more: `${rs.length} 条`, kids: kids([...rs].reverse())});
    }
    const e = it.rows[0], [lab, tone, cat] = evk(e.kind), text = recText(e), n = it.rows.length;
    if (e.kind === "notify" || e.kind === "session_notify") {
      const [nLab, nTone] = notifyResultMeta(e), catId = notifyCategoryOf(e);
      const catBadge = pushCatBadge(catId);
      const chBadge = e.channel ? `<span class="badge b-mute">${esc(NOTIFY_CHAN_LABEL[e.channel] || e.channel)}</span>` : "";
      const toChip = !o.hideTo && ME?.admin && e.to
        ? `<button class="rchip" data-rto="${esc(e.to)}" ${tip(`只看推给 ${e.to} 的推送记录`)}>→ ${esc(e.to)}</button>` : "";
      const rawDet = String(e.detail || "").trim();
      const titleTxt = e.title && e.title !== "labmon" ? String(e.title).trim() : "";
      const firstLine = rawDet ? rawDet.split("\n")[0] : "";
      const restLines = rawDet.includes("\n") ? rawDet.split("\n").slice(1).join("\n").trim() : "";
      const headTxt = titleTxt || firstLine || text;
      const bodyDet = titleTxt ? rawDet : restLines;
      const why = e.reason || e.error || "";
      const nExtra = why ? `<div class="rr-nwhy ${nTone}">${esc(why)}</div>` : "";
      return row({tone: nTone, cat: "notify", label: nLab, chips: toChip,
                  text: proj(e) + (e.project ? " " : "") + esc(headTxt),
                  badge: `${catBadge}${chBadge}`, extra: nExtra, detail: bodyDet,
                  time: tm(e.t), key: rowKey(e), target: recTarget(e)});
    }
    const isRep = e.kind === "report";
    const repBadge = isRep ? `${reportKindBadge(e.report_kind)}${reportTriagePop(e)}` : "";
    const repExtra = isRep ? `<div class="rr-tr">${reportTriageHtml(e.triage, {showPending: true})}</div>` : "";
    return row({tone, cat, label: text.startsWith(lab) ? "" : lab, chips: chips(e), text: proj(e) + (e.project ? " " : "") + esc(text), badge: repBadge, extra: repExtra,
                detail: [e.occurred != null ? `发生于 ${ts(e.occurred)}` : "", e.detail].filter(Boolean).join("\n"),
                time: tm(e.t), key: rowKey(e), target: recTarget(e),
                ...(n > 1 ? {more: `×${n} · ${tm(it.rows.at(-1).t)} 起`, kids: kids(it.rows)} : {})});
  }).join("") + `</div>`;
}

/* ---------- 平台续租：预备 → 跑完这格 → 续租（与组内服务器同一条操作：fopAct("renewone")，进度、验证码都用组内的） ---------- */
let RERR = {};                     // 按主机的上次预备、取消预备出错
// 这台主机正在续租或续租结束后还没点「知道了」的组内操作（续租、继续）
const renewOp = id => { const op = fops().op; return op?.steps && ["renew", "ka"].includes(op.kind) && (op.ids || []).includes(id) ? op : null; };
const RICON = {wait: "○", run: "…", ok: "✓", err: "✕"};
// 运行中任务的一行：进度、已跑多久、预计结束（项目看板按日志算的）
// 整台主机的操作（预备续租、续租、跑完就还、现在停）：这台上有几个项目在跑或在等时，写明都受影响
function affects(h) {
  const ps = [...new Set([...(h?.status?.running || []), ...(h?.status?.waiting || [])].map(j => j.project).filter(Boolean))];
  return ps.length > 1 ? `<div class="pop-w">管整台主机：${ps.map(p => esc(projName(p, {plain: true}).trim())).join("、")} 都受影响</div>` : "";
}
function jobLine(j) {
  const p = j.prog?.progress, t0 = j.t0, eta = j.prog?.eta_ts;
  return `${projName(j.project)}<b>${esc(j.name)}</b>${p ? ` ${p[0]}/${p[1]}` : ""}${t0 ? `，已跑 ${dur(D.generated - t0)}` : ""}${eta ? `，预计 ${tsHM(eta)}` : ""}`;
}
const CAP_OLD = 180;               // 验证码取来超过这么多秒就提示可能过期
const capAge = () => { const s = (Date.now() - FCAP.t) / 1000; return s < 60 ? "刚取的" : `${Math.floor(s / 60)} 分钟前取的` + (s > CAP_OLD ? "，可能已过期：点验证码换一张" : ""); };
setInterval(() => { const el = document.getElementById("capage"); if (el && FCAP) { el.textContent = capAge(); el.classList.toggle("rn-err", (Date.now() - FCAP.t) / 1000 > CAP_OLD); } }, 10000);
// 缺本地文件又补不了的等待项（worker 等待项的 miss）：提醒、概况条与本地依赖表都按它认
const missW = h => (h.status?.waiting || []).filter(w => !w.other && w.miss);
// 本地依赖续租、换容器后怎么补（worker 的 local.jobs 的 how：copy 从共享盘主副本拷 / redo 命令自己重算 / mixed 两种都有 / null 补不了）
// 拷贝按共享盘约 100 MB/s 估时
const healText = rs => { const how = new Set(rs.map(r => r.heal ? r.how || "redo" : "fail")), b = rs.reduce((s, r) => s + (r.how === "copy" ? r.bytes : 0), 0);
  return how.size > 1 || how.has("mixed") ? "拷贝与重算" : how.has("copy") ? `从共享盘拷，约 ${dur(b / 1e8)}` : how.has("redo") ? "能自愈：重算" : "会失败"; };
// 续租会重启容器、清空本地盘：worker 扫出的待跑任务依赖的本地文件（会失败的 / 有主副本拷回的 / 命令能自己补的）
function lossNote(h, {hold = true} = {}) {
  const rows = h.status?.local?.jobs || [];
  if (!rows.length) return "";
  const bad = rows.filter(r => !r.heal), cp = rows.filter(r => r.how === "copy"), ok = rows.filter(r => r.heal && r.how !== "copy");
  const nm = rs => rs.slice(0, 3).map(r => `<b>${esc(r.job)}</b>`).join("、") + (rs.length > 3 ? ` 等 ${rs.length} 格` : "");
  const dirs = [...new Set(bad.flatMap(r => r.files.map(f => f.replace(/\/[^/]*$/, ""))))].slice(0, 3).map(esc).join("、");
  return (bad.length ? `<div class="rn-state bad">续租会重启容器、清空本地盘：${nm(bad)} 要用的本地文件（${dirs}）会丢，这些任务会失败。
      ${hold ? "续租完先不恢复放行，等你处理。" : "续租完会直接拉起借用 worker 放行，请提前处理或先暂停相关队列。"}最好提前让命令能自己补（先 <code>[ -f 文件 ] ||</code> 重新生成），或在共享盘留主副本（needs=本地&lt;主副本）。</div>` : "")
    + (cp.length ? `<div class="rn-state">${nm(cp)} 的本地文件会丢，共享盘有主副本，续租后放行前拷回来（${healText(cp)}）。</div>` : "")
    + (ok.length ? `<div class="rn-state">${nm(ok)} 的本地文件会丢，命令能自己补，续租后重新生成（要多花些时间）。</div>` : "");
}
function renewChip(h) {
  const run = renewOp(h.id), r = h.renew;
  const why = r ? `${r.auto ? "已自动预备" : "已预备"}：${r.why || ""}${r.deadline && r.mode !== "deadline" ? `\n截止 ${ts(r.deadline)}（到期前 1 小时）` : ""}` : "";
  return run?.active ? `<span class="badge b-warn">续租中</span>` : run?.error ? `<span class="badge b-bad">续租停下</span>`
    : r?.state === "held" ? `<span class="badge b-warn" ${tip(r.why || "")}>待恢复放行</span>`
    : r?.state === "ready" ? `<span class="badge b-warn" ${tip(r.why || "")}>可续租</span>` : r ? `<span class="badge b-mute" ${tip(why)}>预备续租</span>`
    : h.auto_res?.off ? `<span class="badge b-mute" ${tip("这一期在自动预备的时段里取消过预备，到期前不再自动预备；要预备就点「预备续租」")}>不自动预备</span>` : "";
}
const RENEW_TIP = "停止作业、克隆重开、拉起 worker；作业已被平台停掉的直接重开。48 小时内登录过平台就不用再输验证码";
// 续租一台（主机页与组内服务器抽屉共用）：点了先在按钮旁确认，会中断在跑的要勾上。会中断是红框，可以续租了（primary）是主色
const goRenew = (x, primary = false) => !x ? "" : opPop("renew", x,
  `<button class="btn ${FRISKY(x) ? "danger" : primary ? "pri" : ""}" data-fop="renewone" data-id="${esc(x.id)}" ${fops().op?.active ? "disabled" : ""} ${tip(RENEW_TIP)}>${icon("renew")}续租</button>`,
  () => renewAsk(x),
  () => `<button class="btn pri${FRISKY(x) ? " dz" : ""}" data-fop="renew1" data-id="${esc(x.id)}" ${FRISKY(x) && !POP.ack || fops().op?.active ? "disabled" : ""}>${FBUSY(x) ? "中断并续租" : "续租"}</button>`);
// 续租一台的确认（分层见 riskSay）：自用主机补不了的本地文件也进结论，明细（lossNote）与管整台主机的项目折在「细节」里
function renewAsk(x) {
  const br = rpBorrowed(x), h = (x.mine || br) ? D.hosts.find(e => e.id === x.id) : null, fatal = (h?.status?.local?.jobs || []).filter(r => !r.heal);
  return `<div class="rk-say"><b>续租${myFleetHost(x) ? "" : " " + esc(x.holder)}</b>：${esc(riskSay(x, fatal.length ? [`丢掉 ${fatal.length} 格待跑任务要的本地文件`] : []))}</div>`
    + riskNeed(x, "续租", "data-pack", POP.ack)
    + riskMore(`<div>停旧作业 → 提交新作业、等运行 → ${x.mine || br ? "等 ssh、拉起 worker（ssh 断开约 2 分钟）" : "ssh 上去开保活"}。${br ? "续租后保持借用状态不归还。" : ""}开始前会再${x.mine || br ? "看" : "探"}一次，在跑而这里没确认的就不动。</div>`
      + renewWarn(x, {local: false, risk: false}).map(t => `<div class="pop-w">${esc(t)}</div>`).join("") + (h ? affects(h) + lossNote(h, {hold: !br}) : ""));
}
// 自用主机的续租按钮（概况条）：预备续租 ↔ 取消预备原地换，续租；续租完保持不放行时只有「恢复放行」。
// 预备续租先在按钮旁确认；取消预备一点就生效，只有在自动预备的时段里（取消后这一期不再自动预备）才先确认
function renewBtns(h) {
  if (!hostSupports(h, "platform_renew").ok || (h.platform_kind && h.platform_kind !== "scm")) return "";
  if (!canOps()) return opsNote();
  const r = h.renew, id = esc(h.id), dis = fops().op?.active ? "disabled" : "";
  const rb = (act, cls, ic, text, hint = "") => `<button class="btn ${cls}" data-renew="${act}" data-host="${id}" ${dis} ${hint ? tip(hint) : ""}>${ic ? icon(ic) : ""}${text}</button>`;
  const pb = (k, cls, ic, text, hint) => `<button class="btn ${cls}" data-fop="rpop" data-kind="${k}" data-id="${id}" ${dis} ${tip(hint)}>${icon(ic)}${text}</button>`;
  if (r?.state === "held") return rb("cancel", "pri", "play", "恢复放行", `${r.why ? r.why + "\n" : ""}撤掉 drain，worker 照常放行排队任务`);
  const run = (h.status?.running || []).filter(j => !j.hold);     // 暂停占位不等（同 renew.py）
  if (!r) return popConfirm(pb("reserve", "", "hourglass", "预备续租", "不再放新任务，正在跑的跑完后开保活，到时通知你续租"), popIs("reserve", h.id),
      `<b>预备续租</b>：不再放新任务，${run.length ? "下面这些跑完后" : "现在没有任务在跑，"}开保活、通知你来续租；离到期不到 1 小时就不再等。可以取消。`
      + (run.length ? `<ul class="rn-jobs">${run.map(j => `<li>${jobLine(j)}</li>`).join("")}</ul>` : "") + affects(h) + lossNote(h)
      + (h.lw?.risk ? `<div class="pop-w">${esc(lwText(h.lw))}</div>` : ""),
      rb("reserve", "pri", "", "预备续租")) + goRenew(srvById(h.id)) + skipRenewBtn(srvById(h.id) || h) + skipRecoverBtn(srvById(h.id) || h);
  const late = h.auto_res && D.generated >= h.auto_res.at;
  const undo = late ? popConfirm(pb("cancel", "undo", "undo", "取消预备", "撤掉预备，恢复放行新任务"), popIs("cancel", h.id),
      `撤掉预备，恢复放行新任务。这一期不再自动预备：${h.lease_end ? ts(h.lease_end) + " " : ""}到期时还在跑的会随作业被平台停掉。`, rb("cancel", "pri", "", "取消预备"))
    : rb("cancel", "undo", "undo", "取消预备", "撤掉预备时下的指令，恢复放行新任务");
  return undo + goRenew(srvById(h.id), r.state === "ready") + skipRenewBtn(srvById(h.id) || h) + skipRecoverBtn(srvById(h.id) || h);
}
// 续租卡：只在续租进行中、停下了、在面板里输验证码时出现（进度与「继续」）；按钮都在概况条里
function renewCard(h) {
  const lent = h.borrow && !h.borrow.swap && LIVE && srvById(h.id);
  if ((!h.platform && !lent) || !hostSupports(h, "platform_renew").ok || (h.platform_kind && h.platform_kind !== "scm")) return "";
  const run = renewOp(h.id), P = fPanel(srvById(h.id) || {id: h.id});
  if (!P.h) return "";
  const lease = h.lease_end ? `${ts(h.lease_end)} 到期（${leaseRem(h.lease_end)}）` : "租期未知";
  const k = P.h.lastIndexOf('<div class="rn">'), go = `<button class="btn pri" data-fop="ka" data-id="${esc(h.id)}" ${tip("只等 ssh、拉起 worker，不碰平台")}>${icon("renew")}继续</button>`;
  const body = !lent && run?.error && run.servers?.[h.id]?.up && k >= 0 ? P.h.slice(0, k + 16) + go + P.h.slice(k + 16) : P.h;     // 「继续」放在「知道了」前面
  return `<div class="card"><div class="chd"><b style="display:inline-flex;align-items:center;gap:6px">${icon("cloud")}平台续租</b>${helpTip("scm_renew")}<span class="sm mut">${lease}</span></div>${body}</div>`;
}
async function renewAct(act, id) {               // 预备续租、取消预备（续租本身走组内操作）
  delete RERR[id];
  try {
    const r = await postJSON(`renew/${encodeURIComponent(id)}/${act}`);
    const j = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(j.error || "HTTP " + r.status);
    return collectNow(true);
  } catch (e) { RERR[id] = e.message; render(false); }
}
