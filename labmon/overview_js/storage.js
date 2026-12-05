// 存储。共享盘（组里各服务器挂的同一块盘，数据是 D.disk）：容量条（我们各项目、公共目录、我们的其他目录、别人、剩余）＋近 7 天剩余量；
// 按人的明细在组内服务器的「共享盘」。本地盘（续租、关机、换人清空）：开机以来写的构成（各项目缓存、单格临时、labmon 之外按目录，lwBar）＋ needs= 声明的本地依赖。
const COMMON = new Set(["envs", "datasets", "weights", "archive", "labmon"]);
function sharedParts() {
  const K = D.disk;
  if (!K?.df) return null;
  const dk = {total: K.df.total / GIB, free: K.df.free / GIB, warn_gb: K.warn_gb, eta_days: K.eta, path: K.root};
  const rows = ((K.ours || {}).dirs || []).map(r => ({d: r.u, name: r.name, gb: r.b / GIB, p: r.p}));
  const byP = {};
  rows.filter(r => r.p).forEach(r => (byP[r.p] ||= []).push(r));
  const common = rows.filter(r => !r.p && COMMON.has(r.name)), rest = rows.filter(r => !r.p && !COMMON.has(r.name)).sort((a, b) => b.gb - a.gb);
  const sum = rs => rs.reduce((a, r) => a + r.gb, 0), ours = sum(rows), used = dk.total - dk.free;
  return {dk, byP, common, rest, ours, used, others: rows.length && !K.pending ? Math.max(0, used - ours) : null, sum, pending: K.pending};
}
const dirList = rs => rs.slice(0, 6).map(r => `${r.name} ${g1(r.gb)} GiB`).join("\n") + (rs.length > 6 ? `\n… 共 ${rs.length} 个目录` : "");
function sharedBar(x, thin) {
  const P = gb => 100 * gb / x.dk.total;
  const segs = Object.entries(x.byP).map(([p, rs]) => seg(P(x.sum(rs)), color(p), `${p}：${g1(x.sum(rs))} GiB\n${dirList(rs)}`, thin ? "" : p));
  if (x.common.length) segs.push(seg(P(x.sum(x.common)), "var(--faint)", `公共目录 ${g1(x.sum(x.common))} GiB\n${dirList(x.common)}`, thin ? "" : "公共"));
  if (x.rest.length) segs.push(seg(P(x.sum(x.rest)), "var(--muted)", `我们的其他目录 ${g1(x.sum(x.rest))} GiB（没登记队列的项目、旧目录）\n${dirList(x.rest)}`, thin ? "" : "其他目录"));
  const oc = "color-mix(in srgb, var(--muted) 45%, var(--soft))";          // 别人的用量淡一些，突出我们自己的
  segs.push(x.others == null ? seg(P(Math.max(0, x.used - x.ours)), oc, `其余已用 ${g1(Math.max(0, x.used - x.ours))} GiB（还有 ${x.pending} 个目录没统计完，暂不区分我们的与别人的）`, "", "hatch")
    : seg(P(x.others), oc, `其他人的 ${g1(x.others)} GiB（总已用 − 我们目录下的）；按人看在组内服务器的「共享盘」`, thin ? "" : "其他人", "hatch"));
  const marks = x.dk.warn_gb ? `<b style="left:${100 - P(x.dk.warn_gb)}%" ${tip(`剩余低于 ${x.dk.warn_gb} GiB 告警`)}></b>` : "";
  return segBar(segs, {cls: `bar ${thin ? "thin" : "big"}`, style: "flex:1", marks});
}
const G = b => b == null ? "—" : b >= GIB ? g1(b / GIB) + " GiB" : Math.round(b / 2 ** 20) + " MiB";

/* ---------- 共享盘（组内服务器 · 共享盘、人员卡与抽屉）：D.disk 是按人汇总好的；各人的颜色记在看板里，不随排名变 ---------- */
// HTTP 轻量化视图下（D.disk.detail_omitted: true，#528）owners[].units 与 30 天 hist 经 api/disk/detail.json 按需拉取并按 D.generated 缓存刷新
let DISK_DET = {d: null, gen: null, busy: false, err: null, errGen: null, req: 0};
function diskDetailVisible() {
  const r = route();
  return (r.kind === "fleet" && r.tab === "disk") || r.kind === "host" || r.drw?.k === "person";
}
function diskDetailData() {
  const K = D.disk;
  if (!K || !K.detail_omitted) return K;
  if (!DISK_DET.d) return K;
  if (DISK_DET.gen === D.generated || diskDetailVisible()) return DISK_DET.d;
  return K;
}
function ensureDiskDetail() {
  const K = D.disk;
  if (!LIVE || !K?.detail_omitted) return;
  const gen = D.generated;
  if (DISK_DET.busy || DISK_DET.gen === gen || (DISK_DET.err && DISK_DET.errGen === gen)) return;
  setTimeout(() => loadDiskDetail());
}
async function loadDiskDetail() {
  const K = D.disk, gen = D.generated;
  if (!LIVE || !K?.detail_omitted) return;
  if (DISK_DET.busy || DISK_DET.gen === gen || (DISK_DET.err && DISK_DET.errGen === gen)) return;
  const key = "disk:detail";
  if (!DISK_DET.d) etagClear(key);
  const seq = ++DISK_DET.req;
  const prev = DISK_DET.d, hadErr = !!DISK_DET.err;
  DISK_DET.busy = true; DISK_DET.err = null;
  let changed = false;
  try {
    const res = await etagFetch("api/disk/detail.json", key, {retry: true});
    if (seq !== DISK_DET.req) return;
    if (res.notModified) {
      DISK_DET.gen = gen; DISK_DET.err = null; DISK_DET.errGen = null;
      changed = !prev || hadErr;
    } else {
      DISK_DET.d = res.body?.disk || null;
      DISK_DET.gen = gen;
      DISK_DET.err = null; DISK_DET.errGen = null;
      changed = true;
    }
  } catch (e) {
    if (seq !== DISK_DET.req) return;
    DISK_DET.err = e.message || String(e);
    DISK_DET.errGen = gen;
    changed = !prev;
  } finally {
    if (seq === DISK_DET.req) DISK_DET.busy = false;
  }
  if (changed && diskDetailVisible()) render(false);
}
const DKC = n => n === "公共" ? "var(--faint)" : D.disk?.colors?.[n] || "var(--muted)";
const diskOf = (n, K = diskDetailData()) => (K?.owners || []).find(o => o.name === n);
const ago = t => t ? dur(D.generated - t) + "前" : "—";
// 共享盘增长的关注档（#108，按人表、人员卡、抽屉里的各目录共用）：照近 24 小时与近 7 天里快的那个速度，多少天占满剩余；
// HEAT_HI 天内或这人的暴涨告警在（burst:）记「暴涨」，HEAT_MID 天内且每天至少涨 1 GiB 记「在涨」，其余不标。配色用 --heat，不借告警红
const HEAT_HI = 7, HEAT_MID = 30;
function diskHeat(x, burst = false) {
  const free = D.disk?.df?.free, d7 = (x.d7 || 0) / 7, r = Math.max(x.d24 || 0, d7), days = free > 0 && r > 0 ? free / r : null;
  const lv = burst || (days != null && days < HEAT_HI) ? "hi" : days != null && days < HEAT_MID && r >= GIB ? "mid" : null;
  if (!lv) return null;
  const why = [`近 24 小时 ${dGB(x.d24)} GiB，近 7 天 ${dGB(x.d7)} GiB`,
    days != null ? `照${r > (x.d24 || 0) ? "近 7 天" : "近 24 小时"}的速度（每天 ${g1(r / GIB)} GiB）约 ${days < 1 ? "不到 1" : Math.round(days)} 天占满剩余的 ${GB(free)} GiB` : "",
    burst ? "已触发暴涨告警" : "", `${HEAT_HI} 天内会占满或有暴涨告警记「暴涨」，${HEAT_MID} 天内记「在涨」`].filter(Boolean).join("\n");
  return {lv, txt: lv === "hi" ? "暴涨" : "在涨", why};
}
const heatTag = h => h ? ` <span class="heat ${h.lv}" ${tip(h.why)}>${h.ic ?? (h.lv === "hi" ? "⇈" : "↑")}${h.txt}</span>` : "";
const heatNum = (h, v) => `<span class="${h ? "heat-n " + h.lv : ""}">${v}</span>`;
const burstOf = n => (D.disk?.alerts || []).some(a => a.key === "burst:" + n);

/* ---------- 本地盘开机以来的新写入（#149）：L 是 fleet.local_writes 算好的（GiB；自用与借来的主机 h.lw，组内服务器与组内页的自用主机 x.lw）。
   续租、关机、换人会清空它。画法与共享盘同一套：分段条 seg、斜纹是 labmon 之外的，关注档用 heatTag / heatNum 与 --heat ---------- */
const lwOut = L => (L?.user || 0) + (L?.shm || 0);          // labmon 之外的新写入加容器私有的 /dev/shm：门槛（risk）与提醒说的都是它
const lwPath = p => p.endsWith("/.") ? (p.slice(0, -2) || "/") + "（本层）" : p;    // 一、二级目录本层的文件记成 <目录>/.
// 过门槛（risk）时的一句话（同 fleet.lw_text，口径相同）：写了多少、大头在哪、verb 会清空
function lwText(L, verb = "续租") {
  if (!L?.risk) return "";
  const top = (L.scan?.top || []).slice(0, 3).map(x => lwPath(x[0])).join("、");
  return `本地盘开机以来 labmon 之外写了 ${g1(lwOut(L))} GiB${top ? `（${top}）` : ""}，${verb}会清空，要留的先挪到共享盘`;
}
// 关注档：labmon 之外写的过门槛记 hi（组内卡片、主机页、抽屉的小标与数字）
const lwHeat = L => L?.risk ? {lv: "hi", ic: "", txt: `本地盘 ${g1(lwOut(L))} GiB`, why: lwText(L, "续租、关机、换人")} : null;
// labmon 之外的各段：扫出的目录一段一段（过门槛用 --heat，否则灰），其余几处、没分到目录的淡一些；P 把 GiB 换成条上的百分比；shm 带上 /dev/shm 一段
function lwSegs(L, P, shm = false) {
  const sc = L.scan, hot = L.risk ? "var(--heat)" : "var(--muted)", pale = `color-mix(in srgb, ${hot} 45%, var(--soft))`;
  const segs = (sc?.top || []).map(([p, g, m]) => seg(P(g), hot, `${lwPath(p)}\n${G(g * GIB)}${m ? `，最近写入 ${ago(m)}` : ""}`, lwPath(p).split("/").filter(Boolean).pop() || "/", "hatch"));
  if (sc?.more?.[1] > 0) segs.push(seg(P(sc.more[1]), pale, `其余 ${sc.more[0]} 处 ${G(sc.more[1] * GIB)}`, "", "hatch"));
  const rest = L.user - (sc?.b || 0);
  if (rest > 0.05) segs.push(seg(P(rest), pale, sc ? `没分到目录的 ${G(rest * GIB)}：扫过以后新写的、还没扫到的，或起算以前写的` : `labmon 之外 ${G(rest * GIB)}：还没扫路径`, "", "hatch"));
  if (shm && L.shm) segs.push(seg(P(L.shm), hot, `/dev/shm（容器私有的内存盘）${G(L.shm * GIB)}：续租同样清空`, "/dev/shm", "hatch"));
  return segs;
}
// 总量条：labmon 的缓存与单格临时用项目色（loc：worker 的 storage.local，字节，主机才有），labmon 之外的见 lwSegs（斜纹，过门槛变 --heat）；
// 测不准的（不是有配额的 overlay）其余已用一段灰。资源行（主机页资源卡、组内服务器抽屉）按根盘总量（容器配额）画，与别的资源行一样满了就是满了；
// whole：明细（lwBlock）里按开机以来写的总量（加 /dev/shm）画，看得出各部分的比例
function lwBar(L, loc = {}, whole = false) {
  const P = g => 100 * g / (whole ? Math.max(L.used + (L.shm || 0), 0.001) : L.total || 1);
  const segs = [];
  let m = 0;
  for (const [p, v] of Object.entries(loc || {})) {
    if (v.cache) segs.push(seg(P(v.cache / GIB), color(p), `${p} 缓存 $LABMON_CACHE：${G(v.cache)}`, p));
    if (v.scratch) segs.push(seg(P(v.scratch / GIB), color(p), `${p} 单格临时 $LABMON_SCRATCH：${G(v.scratch)}`, "", "resv"));
    m += (v.cache + v.scratch) / GIB;
  }
  if ((L.own || 0) - m > 0.05) segs.push(seg(P(L.own - m), "var(--faint)", `labmon 的其他文件 ${G((L.own - m) * GIB)}（扫描索引等）`));
  if (L.ok) segs.push(...lwSegs(L, P, whole));
  else segs.push(seg(P(L.user), "var(--line)", `其余已用 ${G(L.user * GIB)}：根盘不是有配额的 overlay，含镜像自带的，测不准开机以来写了多少`));
  return segBar(segs, {cls: "bar big", style: whole ? "margin:6px 0" : "flex:1"});
}
// 资源行右边的数字：已用 / 总量，labmon 之外的（过门槛用 --heat）
const lwVal = L => `${g1(L.used)} / ${Math.round(L.total)} GiB${L.ok ? `<span class="mut">labmon 之外 ${heatNum(lwHeat(L), g1(L.user))}</span>` : `<span class="mut">测不准</span>`}`;
const LW_TIP = "容器根盘（overlay，平台给的配额）：已用就是开机以来写进来的，续租、关机、换人都会清空；条按配额画\n不是有配额的 overlay 时已用含镜像自带的，测不准";
// 明细（组内服务器抽屉的「本地盘」、主机页的「本地盘」选项卡共用）：按写的总量画的总量条（lwBar whole，宽窄看得出大头）＋ 目录表（大小、最近写入）、
// 扫描进度与没扫的原因。o.started：容器启动时刻（扫的起点晚于它的是借来的主机，只数借来以后的）；o.why：还没扫时的原因；o.loc：worker 的 storage.local
function lwBlock(L, o = {}) {
  if (!L) return `<div class="empty">还没读到根盘。</div>`;
  if (!L.ok) return `<div class="empty">根盘不是有配额的 overlay：已用 ${g1(L.used)} / ${Math.round(L.total)} GiB 含镜像自带的，测不准开机以来写了多少，不扫路径。</div>`;
  const sc = L.scan, hh = lwHeat(L);
  const since = sc?.since && o.started && sc.since > o.started + 60 ? `${ts(sc.since)} 以后` : "开机以来";
  const head = `<div class="sm">开机以来写了 <b>${g1(L.used)} GiB</b>（labmon 之外 ${heatNum(hh, g1(L.user) + " GiB")}${L.own != null ? `，labmon 的缓存与临时 ${g1(L.own)} GiB` : ""}）${L.shm ? `，/dev/shm ${g1(L.shm)} GiB` : ""}；续租、关机、换人都会清空${heatTag(hh)}</div>`;
  const dot = (c, t, k = "") => `<span><span class="dot ${k}" style="background:${c}"></span>${t}</span>`, loc = Object.entries(o.loc || {});
  const bar = L.used + (L.shm || 0) > 0.001 ? lwBar(L, o.loc, true) + `<div class="legend">${loc.filter(([, v]) => v.cache).map(([p]) => dot(color(p), `${esc(p)} 的缓存`)).join("")}
    ${loc.some(([, v]) => v.scratch) ? dot("var(--muted);opacity:.4", "淡色：单格临时") : ""}${dot(L.risk ? "var(--heat)" : "var(--muted)", `斜纹：labmon 之外，按目录${L.risk ? "（过 1 GiB 变紫）" : ""}`, "hatch")}<span>条上悬停看明细</span></div>` : "";
  const rows = (sc?.top || []).map(([p, g, m]) => `<tr><td class="sm"><code>${esc(lwPath(p)).replaceAll("/", "/<wbr>")}</code></td><td class="r">${G(g * GIB)}</td><td class="r sm">${ago(m)}</td></tr>`).join("")
    + (sc?.more?.[0] ? `<tr><td class="sm mut">其余 ${sc.more[0]} 处</td><td class="r">${G(sc.more[1] * GIB)}</td><td></td></tr>` : "");
  const st = !sc ? o.why || "还没扫路径"
    : [sc.err === "nofind" ? "这台没有 GNU find，扫不了路径，只有总量" : "",
       sc.partial ? "上次没扫完（限时），数字只算扫到的；间隔翻倍再扫" : "",
       sc.pending ? `还有 ${sc.pending} 个目录没扫，数字只算扫过的` : "",
       sc.t ? `扫于 ${ago(sc.t)}：只看文件的大小与时间，不读内容；变了才重扫` : ""].filter(Boolean).join("；");
  return head + bar + (rows ? `<div class="scroll"><table class="dku lwt"><tr><th>${esc(since)}新写的目录</th><th class="r">大小</th><th class="r">最近写入</th></tr>${rows}</table></div>` : "")
    + `<div class="sm mut" style="margin-top:4px">${esc(st)}</div>`;
}
// 主机页上的（资源行、「本地盘」选项卡）：借来的主机续租是对方的事，不标关注档
const hostLw = h => h.borrow && h.lw ? {...h.lw, risk: false} : h.lw;
// 借来的主机归还前（跑完就还、现在停的确认）：借用期间 labmon 目录之外新写的（worker 只数借来以后的）。归还只删 /tmp/labmon，
// 这些留在对方那边、我们拿不到（同 borrow.wrote_note 的口径，不到 1 MiB 不说）；对方原有的不在这里列（续租对方的服务器时列）
function lwLeft(h, who) {
  const sc = h?.lw?.scan;
  if (!sc || sc.b * GIB < 2 ** 20) return "";
  const top = sc.top.slice(0, 3).map(x => lwPath(x[0])).join("、");
  return `<div class="pop-w">借用期间本地盘 labmon 目录之外新写了 ${G(sc.b * GIB)}（多半是我们的任务写的${top ? "：" + esc(top) : ""}）。归还只删 /tmp/labmon，这些留在 ${esc(who)} 那边、我们拿不到；要留的先挪到共享盘。</div>`;
}
// 统计进度（主机页、共享盘页的说明）
const diskProg = K => (K.pending ? `各目录由 ${K.scanner || "—"} 的 worker 限速轮流统计：还有 ${K.pending} / ${K.units} 个没扫${K.now ? `，正在扫 ${K.now.slice((K.root || "").length + 1)}` : ""}`
  : `各目录由 ${K.scanner || "—"} 的 worker 限速轮流统计，变了的每小时、没变的最长一周再扫；索引更新于 ${ts(K.at)}`)
  + (K.yield ? `\n此刻${K.yield}：先不开始新的扫描，同一件最多推迟 30 分钟` : "");
// 30 天小曲线（各人每天的占用）
function mini(pts, c) {
  const v = pts.filter(p => p[1] != null);
  if (v.length < 2) return `<span class="sm mut nw">攒数据中</span>`;
  const lo = Math.min(...v.map(p => p[1])), hi = Math.max(...v.map(p => p[1])), t0 = v[0][0], t1 = v[v.length - 1][0];
  const xy = v.map(([t, b]) => `${(70 * (t - t0) / (t1 - t0 || 1)).toFixed(1)},${(14 - 12 * (b - lo) / (hi - lo || 1)).toFixed(1)}`).join(" ");
  return `<svg width="70" height="16" viewBox="0 0 70 16" ${tip(`${ts(t0)} ${GB(v[0][1])} GiB → ${ts(t1)} ${GB(v[v.length - 1][1])} GiB`)}><polyline fill="none" stroke="${c}" stroke-width="1.5" points="${xy}"/></svg>`;
}
function diskBar(K) {
  const T = K.df.total, os = K.owners.filter(o => o.b > 0), main = os.slice(0, 7), rest = os.slice(7), rb = rest.reduce((a, o) => a + o.b, 0);
  const segs = main.map(o => seg(100 * o.b / T, DKC(o.name), `${o.name}：${GB(o.b)} GiB（${o.dirs.map(d => d + "/").join("、")}）`, o.name));
  if (rb) segs.push(seg(100 * rb / T, "var(--muted)", `其他 ${rest.length} 个：${GB(rb)} GiB\n` + rest.map(o => `${o.name} ${GB(o.b)}`).join("\n"), "其他"));
  if (K.unscanned > GIB) segs.push(seg(100 * K.unscanned / T, "var(--muted)", `未统计 ${GB(K.unscanned)} GiB：df 已用 − 已统计的各目录${K.pending ? `（还有 ${K.pending} 个目录没扫）` : "（统计以后的变化）"}`, "", "hatch"));
  const lg = [...main.map(o => [DKC(o.name), `${o.name} ${GB(o.b)}`, ""]), ...(rb ? [["var(--muted)", `其他 ${GB(rb)}`, ""]] : []),
    ...(K.unscanned > GIB ? [["var(--muted)", `未统计 ${GB(K.unscanned)}`, "hatch"]] : []), ["var(--bad)", `剩 ${K.warn_gb} GiB 告警线`, ""]];
  return `${segBar(segs, {cls: "bar big", marks: `<b style="left:${100 - 100 * K.warn_gb * GIB / T}%" ${tip(`剩余低于 ${K.warn_gb} GiB 告警`)}></b>`})}
    <div class="legend">${lg.map(([c, t, cl]) => `<span><i class="dot ${cl}" style="background:${c}"></i>${esc(t)}</span>`).join("")}</div>`;
}
function diskBarSelf(K, me) {
  const T = K.df.total, myB = me?.b || 0, other = Math.max(0, K.df.used - myB);
  const segs = [];
  if (myB > 0) segs.push(seg(100 * myB / T, DKC(me.name), `${me.name}：${GB(myB)} GiB（${(me.dirs || []).map(d => d + "/").join("、")}）`, me.name));
  if (other > 0) segs.push(seg(100 * other / T, "var(--muted)", `其他已用：${GB(other)} GiB（总已用 − 本人已统计目录）`, "其他已用", "hatch"));
  const lg = [...(myB > 0 ? [[DKC(me.name), `${me.name} ${GB(myB)} GiB`, ""]] : []),
    ...(other > 0 ? [["var(--muted)", `其他已用 ${GB(other)} GiB`, "hatch"]] : []), ["var(--bad)", `剩 ${K.warn_gb} GiB 告警线`, ""]];
  return `${segBar(segs, {cls: "bar big", marks: `<b style="left:${100 - 100 * K.warn_gb * GIB / T}%" ${tip(`剩余低于 ${K.warn_gb} GiB 告警`)}></b>`})}
    <div class="legend">${lg.map(([c, t, cl]) => `<span><i class="dot ${cl}" style="background:${c}"></i>${esc(t)}</span>`).join("")}</div>`;
}
function diskTab() {
  if (D.disk?.detail_omitted && LIVE) ensureDiskDetail();
  const K = diskDetailData();
  if (!K) return `<div class="card empty">还没有共享盘数据：${LIVE && ME && !ME.admin ? "等待管理员在自用主机启用统计。" : "在自用主机拉起新版 worker 后自动开始统计。"}</div>`;
  if (!K.df) return `<div class="card rn-err">${esc(K.error || "共享盘数据读不了")}</div>`;
  const df = K.df, eta = K.eta ?? K.eta7;
  const kpi = (k, v, sub, bad = false) => `<div class="kpi"><div class="k">${k}</div><div class="v" style="${bad ? "color:var(--bad)" : ""}">${v}</div><div class="s">${sub}</div></div>`;
  if (LIVE && ME && !ME.admin) {
    const me = (K.owners || [])[0] || null, al = K.alerts || [];
    const s = `<div class="card"><div class="chd wrap"><b>共享盘</b><span class="sm mut">${esc(K.root)} · 组里各服务器挂的同一块盘；以下为总盘余量与本人目录用量</span></div>
      <div class="kpis">${kpi("总盘已用", `${GB(df.used)}<small> / ${GB(df.total)} GiB</small>`, `剩 ${GB(df.free)} GiB${eta != null ? `，按近 ${K.eta != null ? "24 小时" : "7 天"}的速度约 ${eta} 天满` : "，最近没在涨"}`, df.free < K.warn_gb * GIB || (K.eta != null && K.eta < K.soon_days))}
        ${kpi("本人占用", me ? (me.t0 == null ? "待扫描" : `${GB(me.b)}<small> GiB</small>`) : "—", me ? (me.t0 == null ? `还有 ${me.pending} 个目录排着` : `占全盘 ${Math.round(100 * me.b / df.total)}%${me.limit ? ` · 提醒线 ${me.limit} GiB` : ""}`) : "名下暂无目录", !!me?.over)}
        ${kpi("本人近 24 小时", me && me.t0 != null ? `${dGB(me.d24)}<small> GiB</small>` : "—", me && me.t0 != null ? `近 7 天 ${dGB(me.d7)} GiB` : "—", !!(me && burstOf(me.name)))}
        ${kpi("本人 90 天没改过", me && me.t0 != null ? `${GB(me.cold)}<small> GiB</small>` : "—", me && me.t0 != null ? `${me.n.toLocaleString()} 个文件` : "—")}</div>
      ${diskBarSelf(K, me)}<div class="sm mut" style="margin-top:6px">${esc(diskProg(K))}</div>
      ${al.length ? `<div class="alerts" style="margin-top:8px">${al.map(a => `<div>⚠ ${esc(a.msg)}</div>`).join("")}</div>` : ""}</div>`;
    return s + (me ? `<div class="card"><div class="chd wrap"><b>本人目录</b><span class="sm mut">按归属汇总的本人共享盘目录（只读）；悬停目录名看里面最大的几项</span></div>${diskOwner(me.name, false)}</div>`
      : `<div class="card empty">${K.person ? `共享盘上暂无归属 ${esc(K.person)} 的目录。` : "共享盘上暂无本人目录。"}</div>`);
  }
  const al = (K.alerts || []).filter(a => !a.notify);
  const top = (k, n = 2) => K.owners.filter(o => o[k] > GIB / 20).sort((a, b) => b[k] - a[k]).slice(0, n).map(o => `${esc(o.name)} ${dGB(o[k])}`).join(" · ") || "没有明显增长";
  let s = `<div class="card"><div class="chd wrap"><b>共享盘</b><span class="sm mut">${esc(K.root)} · 组里各服务器挂的同一块盘；总量与剩余每分钟读 df，按人的用量见下表</span></div>
    <div class="kpis">${kpi("已用", `${GB(df.used)}<small> / ${GB(df.total)} GiB</small>`, `剩 ${GB(df.free)} GiB${eta != null ? `，按近 ${K.eta != null ? "24 小时" : "7 天"}的速度约 ${eta} 天满` : "，最近没在涨"}`, df.free < K.warn_gb * GIB || (K.eta != null && K.eta < K.soon_days))}
      ${kpi("近 24 小时", `${dGB(K.d24)}<small> GiB</small>`, top("d24"), (K.alerts || []).some(a => a.key.startsWith("burst:")))}
      ${kpi("近 7 天", `${dGB(K.d7)}<small> GiB</small>`, top("d7"))}
      ${kpi("90 天没改过", `${GB(K.cold)}<small> GiB</small>`, K.owners.filter(o => o.cold > GIB).sort((a, b) => b.cold - a.cold).slice(0, 2).map(o => `${esc(o.name)} ${GB(o.cold)}`).join(" · ") || "—")}</div>
    ${diskBar(K)}<div class="sm mut" style="margin-top:6px">${esc(diskProg(K))}</div>
    ${al.length ? `<div class="alerts" style="margin-top:8px">${al.map(a => `<div>⚠ ${esc(a.msg)}</div>`).join("")}</div>` : ""}</div>`;
  const rows = K.owners.filter(o => o.t0 != null || o.pending > 0).map(o => { const h = o.t0 == null ? null : diskHeat(o, burstOf(o.name));
    return o.t0 == null ? `<tr class="link" tabindex="0" data-drw="${esc(DH.person(o.name))}">
      <td><i class="dot" style="background:${DKC(o.name)}"></i> <b>${esc(o.name)}</b>${o.person || o.public ? "" : ` <span class="sm mut nw">目录</span>`}</td>
      <td colspan="8" class="sm mut">还没扫（${o.pending} 个目录排着）</td></tr>` : `<tr class="link${h ? " heat-" + h.lv : ""}" tabindex="0" data-drw="${esc(DH.person(o.name))}">
      <td><i class="dot" style="background:${DKC(o.name)}"></i> <b>${esc(o.name)}</b>${o.person || o.public ? "" : ` <span class="sm mut nw" ${tip("不在人员名单里：按目录名列出；点开可以归给某人或「公共」")}>目录</span>`}${o.over ? ` <span class="badge b-bad nw" ${tip(`超过提醒线 ${o.limit} GiB`)}>超线</span>` : ""}${heatTag(h)}</td>
      <td class="dkb"><div class="row" style="flex-wrap:nowrap">${segBar([{w: 100 * o.b / (K.owners[0]?.b || 1), bg: DKC(o.name)}], {cls: "bar thin", style: "flex:1"})}<span class="sm num nw">${GB(o.b)}</span></div></td>
      <td class="r">${heatNum(h, dGB(o.d24))}</td><td class="r hide-sm">${heatNum(h, dGB(o.d7))}</td><td class="hide-sm">${mini(o.spark, DKC(o.name))}</td>
      <td class="r" ${tip("最后修改在 90 天以前的文件")}>${GB(o.cold)}</td><td class="r hide-sm">${o.n.toLocaleString()}</td><td class="r sm hide-sm">${ago(o.m)}</td>
      <td class="r sm mut" ${tip(o.pending ? `还有 ${o.pending} 个目录没扫` : "这人各目录里最久没重扫的那个")}>${o.pending ? `还差 ${o.pending} 个` : ago(o.t0)}</td></tr>`; }).join("");
  s += `<div class="card"><div class="chd wrap"><b>按人</b><span class="sm mut">共享盘根下的一级目录按名字归人（不分大小写），对不上的按目录名列出；点一行看这人的各目录、改归属与提醒线。数字的单位是 GiB；「⇈暴涨」「↑在涨」：照最近的速度 ${HEAT_HI} 天、${HEAT_MID} 天内会占满剩余（悬停看怎么算的）</span></div>
    <div class="scroll"><table class="dkp"><tr><th>人</th><th>占用</th><th class="r">24 小时</th><th class="r hide-sm">7 天</th><th class="hide-sm">近 30 天</th><th class="r">90 天没改</th><th class="r hide-sm">文件数</th><th class="r hide-sm">最近修改</th><th class="r">统计于</th></tr>${rows}</table></div></div>`;
  return s;
}
// 人员卡上的一行
function diskLine(n) {
  const o = diskOf(n);
  if (!o || (o.t0 == null && !(o.pending > 0))) return "";
  const total = o.t0 == null ? "待扫描" : `${GB(o.b)} GiB`;
  const title = `共享盘：${o.dirs.map(d => d + "/").join("、")}${o.pending ? `\n还有 ${o.pending} 个目录没扫` : ""}`;
  const alert = o.over ? '<span style="color:var(--bad)">超线</span>' : heatTag(diskHeat(o, burstOf(n)));
  return `<div class="sm mut people-disk" ${tip(title)}>${alert ? alert + " · " : ""}共享盘 ${total}</div>`;
}
// 人员抽屉里的「共享盘」：各目录（占用、增量、最近修改、多久重扫），一级目录归给谁，提醒线
function diskOwner(n, manage = true) {
  if (D.disk?.detail_omitted && LIVE) ensureDiskDetail();
  const K = diskDetailData(), o = diskOf(n, K), edit = manage && canOps();
  if (!K?.df) return `<div class="empty">还没有共享盘数据。</div>`;
  const lim = edit ? `<div class="row" style="gap:6px;margin-top:8px"><span class="sm mut">提醒线</span><input id="dklim" class="cap-in" style="width:80px" value="${esc(FDK.limit ?? o?.limit ?? "")}" placeholder="不设" inputmode="decimal" autocomplete="off">
      <span class="sm mut">GiB</span>${fopBtn("dklim", "保存")}<span class="sm mut">超过只在页面上标红、记事件，不弹通知</span></div>` : o?.limit ? `<div class="sm mut">提醒线 ${o.limit} GiB</div>` : "";
  if (!o) return `<div class="empty">共享盘上没有归到 ${esc(n)} 的目录。</div>${lim}`;
  const names = [...new Set([...(K.names || []), "公共"])];
  const own = d => edit ? `<select class="ain sm-sel" data-dkown="${esc(d)}" aria-label="${esc(d)}/ 归给谁"><option value="">按名字（缺省）</option>${names.map(m => `<option value="${esc(m)}"${K.owners_set?.[d] === m ? " selected" : ""}>${esc(m)}</option>`).join("")}</select>` : "";
  const hasUnits = Array.isArray(o.units);
  const units = hasUnits ? o.units.map(u => { const h = u.b == null ? null : diskHeat(u);
    return `<tr${h ? ` class="heat-${h.lv}"` : ""}><td class="sm" ${tip([u.u, ...(u.top || []).map(([k, b]) => `${k}  ${GB(b)} GiB`)].join("\n"))}><code>${esc(u.u).replaceAll("/", "/<wbr>")}</code>${u.err ? ` <span style="color:var(--bad)" ${tip(u.err)}>出错</span>` : ""}${heatTag(h)}</td>
      ${u.b == null ? `<td class="r mut">还没扫</td><td></td><td></td><td></td>` : `<td class="r">${GB(u.b)}</td><td class="r">${heatNum(h, dGB(u.d24))}</td><td class="r">${GB(u.cold)}</td><td class="r sm">${ago(u.m)}</td>`}
      <td class="r sm mut" ${u.s != null ? tip(`扫了 ${u.s} 秒；下次 ${ts(u.due)}`) : ""}>${u.t ? ago(u.t) : "—"}</td></tr>`; }).join("") : "";
  const pendNote = o.pending ? `<span class="mut">（还有 ${o.pending}${hasUnits ? ` / ${o.units.length}` : ""} 个目录没扫，数字只算扫过的）</span>` : "";
  const body = hasUnits
    ? `<div class="scroll" style="margin-top:6px"><table class="dku"><tr><th>目录</th><th class="r">占用</th><th class="r">24 小时</th><th class="r">90 天没改</th><th class="r">最近修改</th><th class="r">统计于</th></tr>${units}</table></div>
      <div class="sm mut" style="margin-top:4px">单位 GiB；悬停目录名看全名与它里面最大的几项，悬停「暴涨」「在涨」看怎么算的</div>`
    : `<div class="empty">${D.disk?.detail_omitted && LIVE ? (DISK_DET.err ? "目录明细取不到：" + esc(DISK_DET.err) : "目录明细加载中…") : "暂无目录明细。"}</div>`;
  return `<div class="sm" style="margin-bottom:8px">占 <b>${GB(o.b)} GiB</b>（全盘的 ${Math.round(100 * o.b / K.df.total)}%）· 24 小时 ${dGB(o.d24)} · 7 天 ${dGB(o.d7)} · 90 天没改过 ${GB(o.cold)} GiB · ${o.n.toLocaleString()} 个文件${pendNote}${heatTag(diskHeat(o, burstOf(n)))}</div>
    ${o.dirs.map(d => `<div class="row sm" style="gap:6px;margin-bottom:4px"><code>${esc(d === "." ? "（根目录下的文件）" : d + "/")}</code>${d === "." || !edit ? "" : `<span class="mut">归给</span>${own(d)}`}</div>`).join("")}
    ${body}${lim}${fErr()}`;
}
async function diskSet(body) {
  try { await fleetPost("disk", body); FDK = {}; etagClear("disk:detail"); DISK_DET.gen = null; DISK_DET.errGen = null; await collectNow(true); } catch (e) { FERR = e.message || String(e); render(false); }
}
// 独立主机的本地工作盘（#114）：h.work_disk（disk.host_work_disk 生成，唯一实现）。
// 持久保存、不会随续租清空，且 labmon 绝不自动删除 projects/ 下的产物与日志；仅标出 14 天闲置可回收目录。
function workDiskBar(wd, thin = false) {
  if (!wd?.total) return "";
  const T = wd.total / GIB, P = gb => Math.max(0, Math.min(100, 100 * gb / T));
  const projs = Object.entries(wd.projects || {}).sort((a, b) => (b[1].b || 0) - (a[1].b || 0));
  const common = (wd.dirs || []).filter(d => !d.p && COMMON.has(d.name));
  const rest = (wd.dirs || []).filter(d => !d.p && !COMMON.has(d.name));
  const sumB = xs => xs.reduce((a, d) => a + (d.b || 0), 0);
  const segs = projs.map(([p, v]) => seg(P((v.b || 0) / GIB), color(p), `${p}：${GB(v.b)} GiB${v.d24 ? `（24 小时 ${dGB(v.d24)}）` : ""}`, thin ? "" : p));
  const cb = sumB(common);
  if (cb > 0) segs.push(seg(P(cb / GIB), "var(--faint)", `公共目录 ${GB(cb)} GiB（${common.map(d => d.name).join("、")}）`, thin ? "" : "公共"));
  const rb = sumB(rest);
  if (rb > 0) segs.push(seg(P(rb / GIB), "var(--muted)", `工作盘其他目录 ${GB(rb)} GiB`, thin ? "" : "其他"));
  const diskUsed = Math.max(0, (wd.total - (wd.free || 0)) / GIB), workUsed = (wd.work_b || 0) / GIB;
  const outside = Math.max(0, diskUsed - workUsed);
  if (outside > 0.1) segs.push(seg(P(outside), "color-mix(in srgb, var(--muted) 45%, var(--soft))", `盘上其他文件 ${g1(outside)} GiB（工作根目录之外，不扫描）`, thin ? "" : "盘上其他", "hatch"));
  let marks = "";
  if (wd.stop_gb > 0 && wd.stop_gb < T) marks += `<b style="left:${100 - P(wd.stop_gb)}%" ${tip(`剩余低于 ${wd.stop_gb} GiB 触发磁盘闸门暂停放新任务`)}></b>`;
  else if (wd.warn_gb > 0 && wd.warn_gb < T) marks += `<b style="left:${100 - P(wd.warn_gb)}%" ${tip(`剩余低于 ${wd.warn_gb} GiB 告警`)}></b>`;
  return segBar(segs, {cls: `bar ${thin ? "thin" : "big"}`, style: "flex:1", marks});
}
let WCLEAN_MSG = null, WCLEAN_T = 0, WCLEAN_SEQ = 0;
const wcleanMsg = (host, msg) => { WCLEAN_MSG = {host, msg}; clearTimeout(WCLEAN_T); WCLEAN_T = setTimeout(() => { WCLEAN_MSG = null; render(false); }, 30000); };
// 独立主机本地工作盘清理（POST /api/worker/clean，#241）：先 dry_run 预览 .tmp/{cache,jobs} 清单与体积，再二次确认 yes: true 清理；绝不触碰 projects/
function cleanProjectsOf(h) {
  const own = ME?.own || [];
  const pref = own.filter(p => h?.work_disk?.projects?.[p] || h?.status?.storage?.local?.[p]);
  return pref.length ? [...pref, ...own.filter(p => !pref.includes(p))] : own;
}
function canWorkClean(h) {
  if (!LIVE || !ME?.write || !h?.standalone) return false;
  if (ME.admin) return true;
  return canUseHost(h.id) && cleanProjectsOf(h).length > 0;
}
function workCleanPop(h, where = "block") {
  if (!canWorkClean(h)) return "";
  const off = !h.worker_up || !!h.error;
  if (off) return `<button type="button" class="btn mini-btn" disabled ${tip("worker 未运行或主机离线，无法清理缓存")}>预览清理缓存</button>`;
  const key = `${h.id}:${where}`, open = popIs("wclean", key);
  const btn = `<button type="button" class="btn mini-btn" data-wclean="open" data-host="${esc(h.id)}" data-where="${esc(where)}" aria-haspopup="dialog" aria-expanded="${open}" ${tip("先预览 .tmp/{cache,jobs} 可释放项数与体积，确认后再清理；绝不触碰 projects/")}>预览清理缓存</button>`;
  let body = "", go = "";
  if (open) {
    const projs = ME.admin ? [] : cleanProjectsOf(h);
    const pick = projs.length > 1
      ? `<div class="field" style="margin:6px 0"><span class="sm mut">项目</span><div class="seg form-seg" role="radiogroup" aria-label="选择清理项目">${projs.map(p => `<button type="button" role="radio" aria-checked="${POP.project === p}" class="${POP.project === p ? "on" : ""}" data-wclean="proj" data-host="${esc(h.id)}" data-where="${esc(where)}" data-p="${esc(p)}" ${POP.busy ? "disabled" : ""}>${esc(p)}</button>`).join("")}</div></div>`
      : projs.length === 1 ? `<div class="sm mut" style="margin:4px 0">范围：项目 <code>${esc(POP.project)}</code></div>` : "";
    const status = POP.busy && !POP.out ? `<div class="sm mut" style="margin:6px 0">正在扫描 <code>.tmp/{cache,jobs}</code>…</div>`
      : POP.out ? `<pre style="margin:6px 0;max-height:180px;overflow:auto;font-size:11px;white-space:pre-wrap">${esc(POP.out)}</pre>` : "";
    const scope = ME.admin ? "此主机全部项目的" : `项目 <code>${esc(POP.project)}</code> 的`;
    const ack = POP.hasTargets && !POP.busy ? `<label class="ack"><input type="checkbox" data-pack ${POP.ack ? "checked" : ""}><span>我已核对上方清空范围，确认删除不可恢复</span></label>` : "";
    body = `<b>清理 ${esc(hostShort(h))} 自管缓存</b>${pick}${status}
      <div class="rn-note">清空范围：${scope} <code>.tmp/{cache,jobs}</code>。删除后不可恢复；单格临时会跳过在跑任务，但 <code>cache/</code> 目录会直接删除（若在跑任务正读取缓存将受影响），绝不触碰 <code>projects/</code> 下的产物与日志。</div>
      ${ack}${POP.err ? `<div class="rn-err">${esc(POP.err)}</div>` : ""}`;
    go = `<button type="button" class="btn pri dz" data-wclean="go" data-host="${esc(h.id)}" data-where="${esc(where)}" ${POP.busy || !POP.hasTargets || !POP.ack ? "disabled" : ""}>${POP.busy && POP.running ? "清理中…" : "确认清理"}</button>`;
  }
  return popConfirm(btn, open, body, go, true);
}
async function wcleanFetch(host, key, project, yes) {
  const seq = ++WCLEAN_SEQ;
  if (!popIs("wclean", key)) return;
  POP.busy = true; POP.running = yes; POP.err = null; POP.project = project || null;
  if (!yes) { POP.out = null; POP.hasTargets = false; POP.ack = false; }
  render(false);
  try {
    const body = {host, ...(project ? {project} : {}), ...(yes ? {yes: true} : {dry_run: true})};
    const r = await postJSON("api/worker/clean", body);
    const j = await r.json().catch(() => ({}));
    if (!popIs("wclean", key) || WCLEAN_SEQ !== seq) return;
    if (!r.ok || (j.rc != null && j.rc !== 0)) throw new Error(j.error || (j.err || j.out || "").trim() || ("HTTP " + r.status));
    const out = (j.out || "").trim();
    if (yes) {
      wcleanMsg(host, out || "已完成自管缓存清理");
      POP = null;
      return collectNow(true);
    }
    POP.busy = false; POP.running = false; POP.out = out || "没有可清理的自管缓存或已结束单格临时目录";
    POP.hasTargets = !!out && !/没有可清理的/.test(out);
  } catch (e) {
    if (!popIs("wclean", key) || WCLEAN_SEQ !== seq) return;
    POP.busy = false; POP.running = false; POP.err = e.message || String(e);
  }
  render(false);
}
function wcleanAct(act, d = {}) {
  const host = d.host || "", where = d.where || "block", h = D.hosts.find(x => x.id === host);
  if (!h || !canWorkClean(h) || !h.worker_up || h.error) return;
  const key = `${host}:${where}`;
  if (act === "open") {
    const same = popIs("wclean", key);
    popToggle("wclean", key, {busy: false, running: false, project: ME.admin ? null : cleanProjectsOf(h)[0] || null, out: null, err: null, hasTargets: false});
    if (same) return render(false);
    return wcleanFetch(host, key, POP.project, false);
  }
  if (act === "proj") {
    if (!popIs("wclean", key) || POP.busy) return;
    const p = d.p || "";
    if (!cleanProjectsOf(h).includes(p)) return;
    return wcleanFetch(host, key, p, false);
  }
  if (act === "go") {
    if (!popIs("wclean", key) || POP.busy || !POP.hasTargets || !POP.ack) return;
    return wcleanFetch(host, key, POP.project, true);
  }
}
function workDiskBlock(wd, h) {
  if (!wd) return `<div class="empty">还没读到这台独立主机的本地工作盘（等待 worker 下一轮上报）。</div>`;
  const gateOn = !!(wd.disk_gate?.on || h?.status?.disk_gate?.on);
  const gate = gateOn ? `<span class="badge b-bad">磁盘闸门已触发：暂停放新任务</span>` : "";
  const quota = wd.quota_gb ? ` · 软配额 ${wd.quota_gb} GiB` : "";
  const wbText = wd.work_b != null ? `${GB(wd.work_b)} GiB` : "待扫描";
  const head = `<div class="sm" style="margin-bottom:6px">本地工作盘 <code>${esc(wd.root)}</code>：工作区 <b>${wbText}</b>，整盘剩 <b style="${wd.low || gateOn ? "color:var(--bad)" : ""}">${GB(wd.free)}</b> / ${GB(wd.total)} GiB${quota}（预警 ${wd.warn_gb} GiB / 停止线 ${wd.stop_gb} GiB）${gate ? " " + gate : ""}</div>
    <div class="sm mut" style="margin-bottom:6px">本地工作盘数据持久保存，不会随续租清空；labmon 绝不自动删除 <code>projects/</code> 下的产物与日志。14 天未修改且无活跃队列的大目录会标注「可回收」。</div>`;
  const reclaimSet = new Set((wd.reclaimable || []).map(x => x.u));
  const dirs = [...(wd.dirs || [])].sort((a, b) => (b.b || 0) - (a.b || 0));
  const rows = dirs.map(d => {
    const rec = reclaimSet.has(d.u);
    const lbl = d.p ? `<span class="dot" style="background:${color(d.p)}"></span> <code>${esc(d.u).replaceAll("/", "/<wbr>")}</code>` : `<code>${esc(d.u).replaceAll("/", "/<wbr>")}</code>`;
    return `<tr><td class="sm">${lbl}${rec ? ` <span class="badge b-warn" ${tip("超过 14 天未修改、占用 ≥ 1 GiB 且无活跃队列，请确认后手动清理")}>可回收</span>` : ""}</td>
      <td class="r">${G(d.b)}</td><td class="r">${d.d24 != null ? dGB(d.d24) : "—"}</td><td class="r sm">${d.m ? ago(d.m) : "—"}</td></tr>`;
  }).join("");
  const localCache = h.status?.storage?.local || {};
  const cacheBytes = Object.values(localCache).reduce((a, v) => a + (v.cache || 0) + (v.scratch || 0), 0);
  const cleanBtn = workCleanPop(h, "block");
  const msg = WCLEAN_MSG?.host === h.id ? `<div class="rn-state" style="margin-top:6px">${esc(WCLEAN_MSG.msg)}</div>` : "";
  const foot = `<div class="row wrap" style="margin-top:6px;gap:8px;align-items:center"><span class="sm mut">自管缓存与单格临时：${G(cacheBytes)}（仅清自管缓存，不动项目产物与日志）${wd.pending ? ` · 还有 ${wd.pending} 个目录待扫` : ""}</span>${cleanBtn}</div>${msg}`;
  return head + workDiskBar(wd, false)
    + (rows ? `<div class="scroll" style="margin-top:8px"><table class="dku wdt"><tr><th>工作目录</th><th class="r">大小</th><th class="r">24 小时</th><th class="r">最近修改</th></tr>${rows}</table></div>` : `<div class="empty" style="margin-top:6px">工作目录下还没有已统计的子目录。</div>`)
    + foot;
}
// 独立主机个人归属与管理权前端唯一判断（#481/#483，与后端 users.can_manage_host 严格对齐）：
// 个人独立机严格仅机主本人有管理权（被共享管理员一律无管理权）；公共固定机仅管理员有管理权
const isPersonalStandalone = h => !!(h?.standalone && (h.host_kind === "personal" || h.host_kind === "owner_shared" || !!h.owner));
const isOwnStandalone = h => !!(h?.standalone && ME?.name && h.owner && h.owner.toLowerCase() === ME.name.toLowerCase());
const isOtherPersonalStandalone = h => isPersonalStandalone(h) && !isOwnStandalone(h);
const canEditExt = h => !!(h?.standalone && LIVE && ME && !isOtherPersonalStandalone(h) && (ME.admin ? canOps() : ME.write && isOwnStandalone(h)));
// 本人名下独立外部主机可自助启停 worker（#483，不限内网入口）；管理员仍受原内网 + deploy/admin 规则约束且对他人个人机无权
const canCtrlOwnExtWorker = h => !!(h && !h.ephemeral && isOwnStandalone(h) && LIVE && ME && !ME.admin && (ME.write || ME.account));
// 主机页手动拉起 worker（POST /api/worker/start，#445、#483、#481）：与后端双路径鉴权严格对齐
let WSTART_BUSY = null, WSTART_MSG = null, WSTART_ERR = null, WSTART_T = 0;
const canStartWorker = h => !!(h && !h.ephemeral && !h.worker_up && LIVE && ME && !isOtherPersonalStandalone(h) && (
  (ME.admin && ME.entry === "lan" && (ME.scopes?.includes("deploy") || ME.scopes?.includes("admin")))
  || canCtrlOwnExtWorker(h)
));
function workerStartBtn(h) {
  if (!canStartWorker(h)) return "";
  const busy = WSTART_BUSY === h.id, off = !!(h.error || h.lan_off);
  const why = off ? (h.lan_off ? "看板当前不在内网，暂无法启动 worker" : `主机当前不可达（${h.error}），连上后可启动 worker`)
    : "调用看板拉起这台主机的 labmon_worker（手动停用过也会恢复）";
  return `<button type="button" class="btn mini-btn pri" data-wstart="${esc(h.id)}" ${busy || off ? "disabled" : ""} ${tip(why)}>${busy ? "启动中…" : "启动 worker"}</button>`;
}
async function startWorkerAct(hid) {
  const h = (D.hosts || []).find(x => x.id === hid);
  if (!h || !canStartWorker(h) || h.error || h.lan_off || WSTART_BUSY) return;
  WSTART_BUSY = hid; WSTART_MSG = null; WSTART_ERR = null;
  render("keep");
  try {
    const r = await postJSON("api/worker/start", {host: hid});
    const j = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(j.error || "HTTP " + r.status);
    if (j.rc && j.rc !== 0) {
      const tail = String(j.out || "").trim().split("\n").filter(Boolean).pop() || `启动失败（退出码 ${j.rc}）`;
      WSTART_ERR = {host: hid, m: tail};
    } else {
      WSTART_MSG = {host: hid, m: "已启动 worker，正在刷新状态…"};
      clearTimeout(WSTART_T);
      WSTART_T = setTimeout(() => { WSTART_MSG = null; render(false); }, 15000);
      await collectNow(true);
    }
  } catch (e) {
    WSTART_ERR = {host: hid, m: e.message || String(e)};
  } finally {
    WSTART_BUSY = null;
    render("keep");
  }
}
// 临时主机单向远程安全停止（POST /api/ephemeral/<id>/stop，#288）：主机详情页与「我的 Colab」共用唯一实现
let EPH_STOP_MSG = null, EPH_STOP_ERR = null, EPH_STOP_T = 0;
function canStopEphemeral(h) {
  if (!LIVE || !ME?.write || !h?.ephemeral || !h.worker_up) return false;
  if (ME.admin) return true;
  return !!(h.project && (ME.own || []).includes(h.project));
}
function ephStopPop(h, where = "host") {
  if (!canStopEphemeral(h)) return "";
  if (h.want_stop) {
    return `<button type="button" class="btn mini-btn" disabled ${tip("已下发停止指令，客户端将在下次心跳（≤30s）触发优雅终止并尝试释放运行时")}>已下发停止，等待下次心跳生效（≤30s）</button>`;
  }
  const key = `${h.id}:${where}`, open = popIs("eph-stop", key);
  const btn = `<button type="button" class="btn mini-btn danger" data-ephstop="open" data-host="${esc(h.id)}" data-where="${esc(where)}" aria-haspopup="dialog" aria-expanded="${open}">停止实例</button>`;
  const body = open ? `<b>停止临时实例 ${esc(h.label || h.id)}？</b>
    <div class="rn-note">将向该实例下发远程停止指令：下次心跳（≤30s）会通知训练进程优雅终止并等待保存检查点，上报完成后自动尝试释放运行时实例止损。</div>
    ${POP.err ? `<div class="rn-err">${esc(POP.err)}</div>` : ""}` : "";
  const go = `<button type="button" class="btn pri dz" data-ephstop="go" data-host="${esc(h.id)}" data-where="${esc(where)}" ${POP?.busy ? "disabled" : ""}>${POP?.busy ? "下发中…" : "确认停止"}</button>`;
  return popConfirm(btn, open, body, go, true);
}
async function ephStopAct(act, d = {}) {
  const host = d.host || "", where = d.where || "host", h = (D.hosts || []).find(x => x.id === host);
  if (!h || !canStopEphemeral(h) || h.want_stop) return;
  const key = `${host}:${where}`;
  if (act === "open") {
    popToggle("eph-stop", key, {busy: false, err: null});
    EPH_STOP_ERR = null;
    return render(false);
  }
  if (act === "go" && popIs("eph-stop", key) && !POP.busy) {
    const pop = POP;
    pop.busy = true; pop.err = null; render(false);
    try {
      const r = await postJSON(`api/ephemeral/${encodeURIComponent(host)}/stop`, {});
      const j = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(j.error || "HTTP " + r.status);
      const cur = (D.hosts || []).find(x => x.id === host) || h;
      cur.want_stop = true;
      cur.stop_by = j.stop_by || ME?.name || null;
      cur.stop_at = j.stop_at || Date.now() / 1000;
      if (POP === pop) popClose();
      EPH_STOP_ERR = null;
      EPH_STOP_MSG = {host, where, m: j.msg || "已下发停止，等待下次心跳生效（≤30s）"};
      clearTimeout(EPH_STOP_T);
      EPH_STOP_T = setTimeout(() => { EPH_STOP_MSG = null; render(false); }, 30000);
      render(false);
      if (ME?.admin) collectNow(true); else poll();
    } catch (e) {
      if (POP === pop) { pop.busy = false; pop.err = e.message || String(e); }
      else EPH_STOP_ERR = {host, where, m: e.message || String(e)};
      render(false);
    }
  }
}
// 刚结束的临时实例（#677）：关掉的实例开不回来，不再作为主机（快照 ephemeral_ended，不在 hosts）。总览、「我的 Colab」与旧主机地址共用这一份列表：
// 主名是规格，实例名只在悬停里；中断了任务的标红并列出任务与产物目录（意外掉线的提示也从这里出：endedAlerts）
const ephEndedLost = e => !e?.released && !!(e?.lost_jobs || []).length;
const endedAlerts = () => (D.ephemeral_ended || []).filter(ephEndedLost)
  .map(e => ({to: "user", msg: `${ephemeralSpec(e)} 临时实例（${pname(e.project)}）意外掉线：${e.error || "心跳超时"}`}));
function ephEndedRows(es, where) {
  const now = D.generated || Date.now() / 1000;
  return `<div class="ulist colab-inst-list">${es.map(e => {
    const st = ephemeralState(e), up = ephemeralUptime(e, now), rt = ephemeralRateHtml(e, ""), lostRun = ephEndedLost(e);
    const projHtml = e.project ? ` <span class="sm mut">· ${visibleProject(e.project) ? `<a href="#/p/${encodeURIComponent(e.project)}">${esc(e.project)}</a>` : esc(e.project)}</span>` : "";
    const lost = (e.lost_jobs || []).map(j => `${esc(j.id)}${j.artifact_dir ? `（产物 <code>${esc(j.artifact_dir)}</code>）` : ""}`).join("、");
    const note = e.released ? (e.release_reason || "已正常释放") : (e.error || "已离线");
    const nameTip = `实例 ${e.id}${e.instance_id ? `（${e.instance_id}）` : ""}\n关掉的实例开不回来，再要卡重新抢；用量按规格记在「我的 Colab → 近期使用情况」`;
    return `<div class="urow sm-row"><div class="u">${icon("cloud")}<div class="t">
      <b ${tip(nameTip)}>${esc(ephemeralSpec(e))}</b> <span class="badge ${lostRun ? "b-bad" : st.badgeCls}" ${tip(st.tip)}>${lostRun ? "意外掉线" : esc(st.label)}</span>${projHtml}
      <div class="sm mut" ${tip(up.tip)}>${up.html}${rt ? ` · ${rt}` : ""}${e.down_at ? ` · ${tsNear(e.down_at)} 结束` : ""} · ${esc(note)}</div>
      ${lost ? `<div class="sm eph-lost">中断的任务：${lost}</div>` : ""}</div></div>
      <div class="acts">${ephCleanPop(e, where, "清除")}</div></div>`;
  }).join("")}</div>`;
}
// 一段「刚结束的临时实例」：标题、清除全部、反馈与列表（总览与「我的 Colab」共用；总览的折叠标题已写了名字与个数，title=false 时只留中断数）
function ephEndedSec(es, where, title = true) {
  if (!es.length) return "";
  const lostN = es.filter(ephEndedLost).length;
  const lostHtml = lostN ? `<span style="color:var(--bad)">${lostN} 个中断了任务</span>` : "";
  return `<div class="row wrap" style="gap:8px;align-items:center;margin-bottom:6px">${title ? `<b class="sm">刚结束的临时实例</b><span class="sm mut">${es.length} 个${lostHtml ? `，${lostHtml}` : ""}</span>` : lostHtml ? `<span class="sm">${lostHtml}</span>` : ""}
      <span class="sm mut" ${tip("关掉的临时实例开不回来，不再作为主机显示；已释放的留 1 小时，中断了任务的留 24 小时。用量按规格记在「我的 Colab → 近期使用情况」")}>ⓘ</span><span class="sp"></span>${ephCleanAllPop(es, where)}</div>
    ${EPH_CLEAN_MSG?.where === where ? `<div class="rn-state">${esc(EPH_CLEAN_MSG.m)}</div>` : ""}
    ${EPH_CLEAN_ERR?.where === where ? `<div class="rn-err">${esc(EPH_CLEAN_ERR.m)}</div>` : ""}
    ${ephEndedRows(es, where)}`;
}
// 旧的主机地址（#/host/<已结束实例>）：给一张已结束说明，不再当主机页渲染
function ephEndedCard(e, where = "host") {
  return `<div class="card"><div class="chd wrap"><b>这台临时实例已结束</b><span class="sm mut">关掉的实例开不回来，不再作为主机显示</span></div>
    <div style="padding:0 14px 12px">${ephEndedSec([e], where, false)}
    <div class="sm mut" style="margin-top:6px">再要卡请重新抢；这次的用量按规格记在 <a href="${esc(DH.colab())}" data-drw="${esc(DH.colab())}">我的 Colab → 近期使用情况</a>。<a href="#/">回总览</a></div></div></div>`;
}
// 清除刚结束临时实例的记录（POST /api/ephemeral/cleanup，#366）：只删看板上的状态与曲线文件，保留 30 天用量
let EPH_CLEAN_MSG = null, EPH_CLEAN_ERR = null, EPH_CLEAN_T = 0;
function canCleanEphemeral(e) {
  if (!LIVE || !ME?.write || !e?.project) return false;
  if (ME.admin) return true;
  return (ME.own || []).includes(e.project);
}
function ephCleanPop(e, where = "host", label = "清除") {
  if (!canCleanEphemeral(e)) return "";
  const key = `${e.id}:${where}`, open = popIs("eph-clean", key);
  const btn = `<button type="button" class="btn mini-btn" data-ephclean="open" data-host="${esc(e.id)}" data-where="${esc(where)}" aria-haspopup="dialog" aria-expanded="${open}">${esc(label)}</button>`;
  const body = open ? `<b>清除这条 ${esc(ephemeralSpec(e))} 临时实例记录？</b>
    <div class="rn-note">只从看板移除这条已结束记录（实例 ${esc(e.id)} 的状态与曲线文件），<b>保留 30 天用量历史</b>。</div>
    ${POP.err ? `<div class="rn-err">${esc(POP.err)}</div>` : ""}` : "";
  const go = `<button type="button" class="btn pri" data-ephclean="go" data-host="${esc(e.id)}" data-where="${esc(where)}" ${POP?.busy ? "disabled" : ""}>${POP?.busy ? "清除中…" : "确认清除"}</button>`;
  return popConfirm(btn, open, body, go, true);
}
function ephCleanAllPop(es, where = "home") {
  const cands = (es || []).filter(canCleanEphemeral);
  if (cands.length < 2) return "";
  const key = `all:${where}`, open = popIs("eph-clean", key);
  const btn = `<button type="button" class="btn mini-btn" data-ephclean="open-all" data-where="${esc(where)}" aria-haspopup="dialog" aria-expanded="${open}">全部清除（${cands.length}）</button>`;
  const body = open ? `<b>清除全部刚结束的临时实例记录？</b>
    <div class="rn-note">移除你有权管理的项目下所有已结束临时实例的看板记录，在线实例不动，<b>保留 30 天用量历史</b>。</div>
    ${POP.err ? `<div class="rn-err">${esc(POP.err)}</div>` : ""}` : "";
  const go = `<button type="button" class="btn pri" data-ephclean="go-all" data-where="${esc(where)}" ${POP?.busy ? "disabled" : ""}>${POP?.busy ? "清除中…" : "确认清除"}</button>`;
  return popConfirm(btn, open, body, go, true);
}
async function ephCleanAct(act, d = {}) {
  const host = d.host || "", where = d.where || "host";
  const isAll = act === "open-all" || act === "go-all";
  const key = isAll ? `all:${where}` : `${host}:${where}`;
  if (act === "open" || act === "open-all") {
    if (!isAll) {
      const e = (D.ephemeral_ended || []).find(x => x.id === host);
      if (!e || !canCleanEphemeral(e)) return;
    }
    popToggle("eph-clean", key, {busy: false, err: null});
    EPH_CLEAN_ERR = null;
    return render(false);
  }
  if ((act === "go" || act === "go-all") && popIs("eph-clean", key) && !POP.busy) {
    const pop = POP;
    pop.busy = true; pop.err = null; render(false);
    try {
      const payload = isAll ? {} : {host_id: host};
      const r = await postJSON("api/ephemeral/cleanup", payload);
      const j = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(j.error || "HTTP " + r.status);
      const removed = new Set(j.removed || (isAll ? [] : [host]));
      if (removed.size && Array.isArray(D.ephemeral_ended)) {
        D.ephemeral_ended = D.ephemeral_ended.filter(x => !removed.has(x.id));
      }
      if (POP === pop) popClose();
      EPH_CLEAN_ERR = null;
      EPH_CLEAN_MSG = {where, m: j.msg || "已清除临时实例记录"};
      clearTimeout(EPH_CLEAN_T);
      EPH_CLEAN_T = setTimeout(() => { EPH_CLEAN_MSG = null; render(false); }, 15000);
      const curHost = /^#\/host\/([^/?#]+)/.exec(location.hash || "");
      if (curHost && removed.has(decodeURIComponent(curHost[1]))) {
        nav("#/");
      } else {
        render(false);
      }
      if (ME?.admin) collectNow(true); else poll();
    } catch (e) {
      if (POP === pop) { pop.busy = false; pop.err = e.message || String(e); }
      else EPH_CLEAN_ERR = {where, m: e.message || String(e)};
      render(false);
    }
  }
}
// 概况条：租期、容器、本地依赖（续租会清空本地盘），空闲时续租按钮也在这里
function hostStrip(h) {
  const info = h.status?.info || {}, now = D.generated;
  const it = (ic, html, t = "") => `<span class="it" ${t ? tip(t) : ""}>${icon(ic)}<span>${html}</span></span>`;
  if (h.ephemeral) {
    const colab = isColabHost(h), acc = ephemeralSpec(h);
    const up = ephemeralUptime(h, now), rt = ephemeralRateHtml(h);
    let es = it("cloud", `${colab ? "Colab 运行时" : "推模式临时主机"}${acc ? ` <b>${esc(acc)}</b>` : ""}${rt ? ` ${rt}` : ""}${h.instance_id ? ` <span class="mut">实例 ${esc(h.instance_id)}</span>` : ""}${h.project && visibleProject(h.project) ? ` · <a href="#/p/${encodeURIComponent(h.project)}">${esc(h.project)}</a>` : ""}`,
      "仅监控上报，不接入队列调度、平台操作与实验室共享盘");
    es += it("clock", `${up.html}${h.started_at || info.started ? ` <span class="mut">${ts(h.started_at || info.started)} 起</span>` : ""}`, up.tip);
    const stos = h.storage || [];
    if (stos.length) {
      const stoHtml = stos.map(x => {
        const low = x.kind === "cloud" && x.avail_gb < 1;
        return `<span style="${low ? "color:var(--bad);font-weight:600" : ""}">${esc(x.label)} 剩 ${g1(x.avail_gb)}/${g1(x.total_gb)} GiB</span>`;
      }).join(" · ");
      es += it("db", stoHtml, stos.map(x => `${x.label}（${x.path}）：剩 ${g1(x.avail_gb)} / ${g1(x.total_gb)} GiB`).join("\n"));
    }
    const st = ephemeralState(h, now), tp = ephemeralTasksInfo(h);
    if (tp) {
      es += it("flag", `<b>${esc(tp.text)}</b>`, tp.tip);
    }
    if (st.kind === "grace") {
      es += it("hourglass", `<span style="color:var(--warn);font-weight:600">${esc(st.grace.text)}</span>`, st.tip);
    } else if (st.kind === "handover") {
      es += it("hourglass", `<span style="color:var(--accent);font-weight:600">${esc(st.handover.text)}</span>`, st.tip);
    } else if (st.kind === "phase") {
      es += it("hourglass", `<span style="color:var(--warn);font-weight:600">当前阶段：${esc(st.label)}（暂停 noprogress 与 ETA 推演）</span>`, st.tip);
    }
    const actBtn = ephStopPop(h, "host");     // 主机里的临时实例都在线（#677：已结束的不是主机）
    const msg = EPH_STOP_MSG?.host === h.id && EPH_STOP_MSG?.where === "host" ? `<div class="rn-state">${esc(EPH_STOP_MSG.m)}</div>` : "";
    const err = EPH_STOP_ERR?.host === h.id && EPH_STOP_ERR?.where === "host" ? `<div class="rn-err">${esc(EPH_STOP_ERR.m)}</div>` : "";
    return `<div class="card strip"><div class="info"><div class="line">${es}</div></div>${actBtn ? `<div class="rn">${actBtn}</div>` : ""}${msg}${err}</div>`;
  }
  const deps = h.status?.local?.jobs || [], bad = deps.filter(r => !r.heal), miss = missW(h);
  let s = "";
  if (h.standalone) {
    const sk = standaloneKindInfo(h);
    s += it("server", `${h.platform_kind === "other" ? "外平台独立主机" : "独立主机"}${standaloneBadge(h)} <span class="mut">不共享集群盘${h.owner ? ` · 机主 ${esc(h.owner)}` : ""}</span>`,
      sk?.tip || "不共享集群 worker_home：不支持借用、算力池与跨主机搬登记");
  }
  if (h.status?.disk_gate?.on) s += it("db", `<b style="color:var(--bad)">磁盘闸门已触发</b> <span class="mut">${esc(h.status.disk_gate.why || "已暂停放新任务")}</span>`);
  if (h.pool_id) s += it("zap", `共有算力池 <a href="#/pool">${esc(h.pool_label || h.pool_id)}</a> <span class="mut">${h.pool_exclusive ? "独占 · 请经池入口提交" : "开放 · 允许直投单台"}</span>`,
    h.pool_exclusive ? "这台主机归属独占共有算力池，请经算力池统一提交任务" : "这台主机归属开放共有算力池，既可经算力池提交也可直投单台");
  if (h.borrow) s += it("users", `${esc(borrowText(h.borrow, D.generated))}${!h.borrow.swap && LIVE && srvById(h.id) ? ` <a href="${DH.srv(h.id)}">借用详情</a>` : ""}`
      + (BMSG?.id === h.id ? `<span class="mut">（${esc(BMSG.msg)}）</span>` : ""),
    h.borrow.swap ? "如需修改借用约定，请联系管理员调整" : "");
  if (h.lease_end) s += it("hourglass", `${leaseHtml(h.lease_end, "租期")} <span class="mut">${ts(h.lease_end)} 到期${h.platform_kind === "other" ? "（外平台手动续租）" : ""}</span> ${renewChip(h)}`);
  const arBlk = autoRenewBlockText(srvById(h.id) || h);
  if (arBlk) s += it("clock", `<span style="color:var(--warn)">${esc(arBlk)}</span>`);
  if (info.started) s += it("clock", `容器已运行 ${dur(now - info.started)} <span class="mut">${ts(info.started)} 启动</span>`);
  const L = h.lw;
  if (L?.risk && !h.borrow) s += it("db", `${heatNum(lwHeat(L), `本地盘 labmon 之外写了 ${g1(lwOut(L))} GiB`)}，续租会清空`, lwText(L) + "\n各目录在下方「记录 · 本地盘」");
  if (deps.length || miss.length) s += it("db", (bad.length ? `<b style="color:var(--bad)">本地依赖 ${deps.length} 格，${bad.length} 格续租后会失败</b>` : `本地依赖 ${deps.length} 格，续租后都能自愈`)
      + (miss.length ? `，<b style="color:var(--bad)">${miss.length} 格缺文件</b>` : ""),
    deps.map(r => `${r.project} ${r.job}：${r.files.length} 个文件 ${G(r.bytes)}，${healText([r])}`).join("\n") + "\n（明细在下方「记录 · 本地依赖」）");
  const lent = h.borrow && !h.borrow.swap && LIVE && srvById(h.id);     // 借来的组内服务器：改约定、还，以及在线时可直接续租
  const scm = h.platform && (!h.platform_kind || h.platform_kind === "scm");
  const extShareBtn = canEditExt(h) && isOwnStandalone(h) ? `<button class="btn mini-btn" data-drw="${esc(DH.extShare(h.id))}">${icon("users")}共享给…</button>` : "";
  const extBtn = canEditExt(h) ? `${extShareBtn}<button class="btn mini-btn" data-drw="${esc(DH.ext(h.id))}">${icon("gear")}管理外部机</button>` : "";
  const wStartBtn = workerStartBtn(h);
  const baseBtn = scm ? renewBtns(h) : lent ? borrowBtns(lent) + (canOps() && lent.state !== "down" ? goRenew(lent) : "") : extBtn;
  const b = baseBtn + wStartBtn, btn = b ? `<div class="rn">${b}</div>` : "";
  const wMsg = WSTART_MSG?.host === h.id ? `<div class="rn-state">${esc(WSTART_MSG.m)}</div>` : "";
  const wErr = WSTART_ERR?.host === h.id ? `<div class="rn-err">${esc(WSTART_ERR.m)}</div>` : "";
  if (!s && !btn && !wMsg && !wErr) return "";
  return `<div class="card strip"><div class="info"><div class="line">${s}</div></div>${btn}${wMsg}${wErr}${RERR[h.id] ? `<div class="rn-err">${esc(RERR[h.id])}</div>` : baseBtn && !extBtn ? fErr() : ""}</div>`;
}
function depsTable(h) {
  const deps = h.status?.local?.jobs || [], miss = missW(h);
  if (!deps.length && !miss.length) return `<div class="empty">没有待跑任务声明本地依赖（清单行尾 needs=）。</div>`;
  return `<div class="scroll"><table><tr><th>任务</th><th class="r">文件</th><th class="r">大小</th><th>续租后</th></tr>
    ${miss.map(w => `<tr><td>${projCell(w)} <b>${esc(w.name)}</b></td><td colspan="2" class="sm mut">缺文件，挡在队首</td><td><span class="badge b-bad">缺文件</span></td></tr>`).join("")}
    ${deps.map(j => `<tr><td>${esc(j.project)} <b>${esc(j.job)}</b></td><td class="r" ${tip(j.files.join("\n"))}>${j.files.length}</td><td class="r num">${G(j.bytes)}</td>
      <td>${j.heal ? `<span class="badge b-mute" ${tip(j.how === "redo" ? "命令会先 [ -f … ] || 重新生成" : "needs= 写了共享盘主副本：放行前先拷到本地盘" + (j.how === "copy" ? "" : "，没有主副本的重新生成"))}>${esc(healText([j]))}</span>`
        : `<span class="badge b-bad" ${tip("续租完先不恢复放行，等你处理")}>会失败</span>`}</td></tr>`).join("")}</table></div>`;
}
// 主机页「队列」的一行（只读）：项目、清单（限定卡）、状态；按项目换到别的主机、不用这台在项目的「管理」抽屉里（#121、#133）
function queueRow(h, q) {
  const x = (D.regs || []).find(y => y.host === h.id), L = x ? regLeft(x, q, D.projects.find(p => p.id === q.project)) : null, gp = regGpus(q);
  return `<tr><td>${projCell(q)}</td><td class="sm">${esc(q.root)}/<b>${esc(q.jobs)}</b>${gp ? ` <span class="chip">卡 ${esc(gp)}</span>` : ""}</td>
    <td class="sm nw">${L ? regState(L) : q.empty ? regState({idle: true}) : ""}</td></tr>`;
}
function hostPage(id) {
  const h = D.hosts.find(x => x.id === id);
  if (!h) {
    const e = (D.ephemeral_ended || []).find(x => x.id === id);
    return e ? ephEndedCard(e) : `<div class="card empty">没有这台主机（可能已归还，或是已结束的临时实例）。<a href="#/">回总览</a></div>`;
  }
  const st = h.status;
  let s = alertBox(alertsOf(h), ST.get("agal", false)) + hostStrip(h) + (h.ephemeral ? "" : renewCard(h));
  const evTab = {id: "events", name: "事件", note: recNote({host: h.id}, 40), body: () => recSlice({host: h.id}, 40)};
  const opL = hostOpLabel(h);
  if (!st) return s + `<div class="card empty">${esc(h.error && opL ? `${opL}，平台操作期间暂时连不上，完成后自动恢复。` : h.error || h.status_error || "这台主机上还没有 worker 状态。")}</div>` + recCard("host", [evTab]);
  s += (h.ephemeral ? "" : adoptCard(h)) + resCard(h);
  s += tasksCard([h], jobsOf(h).map(j => ({...j, h})), (st.waiting || []).map(w => ({...w, h})), false);
  const done = (h.done || []).slice(-15).reverse(), ho = st.overrides || [], qs = st.queues || [], tags = Object.entries(st.limits?.tags || {});
  const deps = st.local?.jobs || [];
  const tabs = [{id: "done", name: "最近跑完", note: done.length ? `${ts(done[0].t1)} ${esc(done[0].name || "")}` : "无", body: () => doneTable(done.map(r => ({...r, h})), false)}, evTab];
  if (!h.ephemeral) {
    tabs.push(
      {id: "ovr", name: "临时指令", note: [ho.length ? `${ho.length} 条` : "无", ...tags.map(([k, v]) => `${esc(k)} ≤ ${v}`)].join("，"), body: () => ovrTable(ho.map(o => ({...o, h})), false)},
      {id: "queues", name: "队列", note: nOf(qs.length), body: () => (qs.length ? `<table>${qs.map(q => queueRow(h, q)).join("")}</table>` : `<div class="empty">没有登记队列。</div>`)
        + (qs.length && LIVE ? `<div class="sm mut" style="margin-top:6px">按项目换到别的主机、不用这台，在项目页的「管理」里。</div>` : "")},
      {id: "deps", name: "本地依赖", note: deps.length ? `${deps.length} 格` : "无", body: () => depsTable(h)},
      {id: "lw", name: h.standalone ? "本地工作盘" : "本地盘",
        note: h.standalone ? (h.work_disk ? (h.work_disk.disk_gate?.on || h.status?.disk_gate?.on ? "已暂停放行" : `剩 ${GB(h.work_disk.free)} GiB${(h.work_disk.reclaimable || []).length ? ` · ${h.work_disk.reclaimable.length} 处可回收` : ""}`) : "无")
          : (h.lw?.ok ? `labmon 之外 ${g1(h.lw.user)} GiB` : h.lw ? "测不准" : "无"),
        body: () => h.standalone ? workDiskBlock(h.work_disk, h)
          : lwBlock(hostLw(h), {started: st.info?.started, loc: st.storage?.local, why: "worker 还没扫到：限速轮流扫，开机或借来后头一轮要一会儿"})});
    if (!(LIVE && ME && !ME.admin)) tabs.push(
      {id: "log", name: "worker 日志", note: h.log.length ? `${Math.min(40, h.log.length)} 行` : "无", body: () => h.log.length ? `<pre>${esc(h.log.slice(-40).join("\n"))}</pre>` : `<div class="empty">没有日志。</div>`});
  }
  s += recCard("host", tabs);
  return s;
}
