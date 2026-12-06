// 时间线近景定宽、分位/长尾、滞回、拖动、防叠、纯 CPU 行与双刻度轴检查。
"use strict";

module.exports = function register(ctx) {
  const {J, ok, t, text, tips, clean, has, clone, ovSrc, pgHtml, OV, PJ, RR, EVN, NOW, H, mkCtx, run, fire, ovCtx, pjCtx, el, app, page, O, P} = ctx;

  t("overview", "时间线：里程碑在视野内画线、在视野外写「远处」；全部视图没有数据时范围照样有限", () => {
    O.location.hash = "#/"; run(O, "render(true)");
    const box = run(O, `(() => { const box = document.getElementById("tlbox"); return [tlSvg(box, [], {markers: [{label: "近碑", ts: D.generated + 3600}]}), tlSvg(box, [], {markers: [{label: "远碑", ts: D.generated + 30 * 86400}]})]; })()`);
    has(box[0], ">近碑</text>"); has(box[1], `>远碑 ${run(O, `tsMD(${NOW + 30 * 86400})`)} ›</text>`);
    run(O, 'TLH = null; ST.get = (k, d) => k === "ovtl" ? "all" : d; TL.v = null');
    ok(run(O, "TL.cfg.all()").every(x => x === null)); const r = run(O, "tlRange()"); ok(Number.isFinite(r.t0) && Number.isFinite(r.t1) && r.t1 > r.t0, JSON.stringify(r));
    run(O, "TLH = {hs: D.hosts, showHost: true}"); const r2 = run(O, "tlRange()"); ok(Number.isFinite(r2.t0) && r2.t1 > r2.t0);
    ok(run(O, "TL.cfg.all()").every(Number.isFinite));
    run(O, "drawTimeline()"); clean(el(O, "tlbox").innerHTML, "时间线"); has(el(O, "tlbox").innerHTML, "<svg");
    ok((el(O, "tlbox").innerHTML.match(/stroke-opacity="\.4"/g) || []).length === 1, "srv-a 有两张卡：srv-b 的卡上面该有一条主机分隔线");
    run(O, `ST.get =(k, d) => k === "cardOpen" ? {"rec:home": 1, "rec:host": 1} : k === "recTab" ? {home: RTAB, host: RTAB} : d`);
  });
  /* ---------- 时间线的近景：按现在前后的任务定宽（Issue #49） ---------- */
  // 高并行短任务的快照（snapshots.project_dense / overview_dense）：旧的近景固定 −3/+12 小时，最晚结束只落在视图 25% 处
  const PJD = J("project_dense.json"), OVD = J("overview_dense.json");
  const DEND = Math.max(...PJD.jobs.filter(j => j.status !== "done").map(j => j.eta_ts));
  const fitOf = (X, end) => { const r = run(X, "tlRange()"), w = r.t1 - r.t0; return {w, at: (end - r.t0) / w, now: (NOW - r.t0) / w, r}; };
  const near = (x, y) => Math.abs(x - y) < 1e-6;
  t("timeline", "项目页高并行短任务：近景按内容放大，最晚结束落在视图 60%–95%，现在线在左起 1/3", () => {
    const A = pjCtx(PJD, EVN); run(A, "TL.v = null; TL.fw = 0");
    const f = fitOf(A, DEND);
    ok(f.w <= 2 * H, `近景宽 ${f.w / H} 小时，应不超过 2 小时`); ok(f.at >= .6 && f.at <= .95, `最晚结束落在视图 ${f.at.toFixed(3)} 处`);
    ok(near(f.now, 1 / 3), `现在线在 ${f.now}`);
    run(A, "drawTimeline()"); clean(el(A, "tlbox").innerHTML, "高并行时间线"); has(el(A, "tlbar").innerHTML, 'data-tl="near" class="on"', "近景按钮");
  });
  // 工作台的 overview_dense 在高并行短任务之外还有原来的长任务：srv-a 在跑到 +8 小时、排队到 +5、+7 小时，srv-b 在跑到 +2、排队到 +4 小时
  t("timeline", "工作台高并行短任务带几条长任务：总览与主机页同一口径（主机页只算那一台），长尾按 90% 分位判", () => {
    const O = ovCtx(OVD, RR); page(O, "#/"); run(O, "TL.v = null; TL.fw = 0");
    // 两台 41 条：90% 分位落在第一条长任务（+2 小时），最晚的 +8 小时超过它的 2 倍，算长尾 → 包住 +2 小时，取 4 小时一档
    const f = fitOf(O, NOW + 2 * H);
    ok(f.w === 4 * H && f.at <= .95 && near(f.now, 1 / 3), JSON.stringify(f));
    page(O, "#/host/srv-a"); run(O, "TL.fw = 0");
    // srv-a 21 条里 3 条长的（多于一成），90% 分位已是 +5 小时，+8 小时不算长尾：全包住，取 16 小时一档
    const a = fitOf(O, NOW + 8 * H); ok(a.w === 16 * H && a.at <= .95, `srv-a：${JSON.stringify(a)}`);
    page(O, "#/host/srv-b"); run(O, "TL.fw = 0");
    // srv-b 20 条里 2 条长的（一成），+2、+4 小时都算长尾：只包住这批短任务
    const eb = Math.max(...OVD.occ["srv-b"].filter(x => x.st !== "done" && x.t1 < NOW + H).map(x => x.t1)), g = fitOf(O, eb);
    ok(g.w <= 2 * H && g.at >= .6 && g.at <= .95, `srv-b：${JSON.stringify(g)}`);
    run(O, "drawTimeline()"); clean(el(O, "tlbox").innerHTML, "工作台高并行时间线");
  });
  t("timeline", "无估时的在跑任务（预计结束就是现在）不进分位：后面真有的排队照样包住", () => {
    const N = clone(PJD), ln = N.lanes.map(l => l.id);
    N.jobs = [...Array(10)].map((_, i) => ({id: `p1_x${i}`, est_min: null, status: "running", lane: ln[i], hold: false, group: "alpha_", dur_min: null, dur_src: null,
      start_ts: NOW - 20 * 60, elapsed_min: 20, remaining_min: 0, eta_ts: NOW, eta_source: "无估时", speed: []}));
    N.jobs.push({id: "p1_next", est_min: 120, status: "queued", lane: ln[10], hold: false, group: "alpha_", dur_min: 120, dur_src: "清单估时",
      plan_start_ts: NOW + H, eta_ts: NOW + 3 * H});
    const A = pjCtx(N, EVN); run(A, "TL.v = null; TL.fw = 0"); const f = fitOf(A, NOW + 3 * H);
    ok(f.at <= .95 && near(f.now, 1 / 3), `排到 +3 小时的任务落在视图 ${f.at.toFixed(2)} 处：${JSON.stringify(f)}`);
    run(A, "D.jobs = D.jobs.slice(0, 10); TL.fw = 0"); const e = fitOf(A, NOW);
    ok(e.w === H && near(e.now, 1 / 3), `只有无估时的在跑任务时取最窄一档：${JSON.stringify(e)}`);
  });
  t("timeline", "长尾：再加一个两天后才跑的排队任务，近景不跟着拉宽", () => {
    const N = clone(PJD);
    N.jobs.push({id: "p1_tail", est_min: 180, status: "queued", lane: N.lanes[0].id, hold: false, group: "alpha_", dur_min: 180, dur_src: "清单估时",
      plan_start_ts: NOW + 2 * 86400, eta_ts: NOW + 2 * 86400 + 3 * H});
    const A = pjCtx(N, EVN); run(A, "TL.v = null; TL.fw = 0"); const f = fitOf(A, DEND);
    ok(f.w <= 2 * H, JSON.stringify(f));            // 算长尾时改取 90% 分位：这批里最晚的几个可能出右边缘，条照旧画到边上
  });
  t("timeline", "任务跨几小时（正常快照）：宽度取到档上，最晚结束落在视图里、右边留边", () => {
    const A = pjCtx(PJ, EVN); run(A, "TL.v = null; TL.fw = 0");
    const end = Math.max(...PJ.jobs.filter(j => j.status === "running" || j.status === "queued").map(j => j.eta_ts || 0)), f = fitOf(A, end);
    ok(run(A, "TL_FIT.lad").includes(f.w) && f.w <= 24 * H, `宽 ${f.w / H} 小时`); ok(f.at > .5 && f.at <= .95, `最晚结束落在 ${f.at}`);
  });
  // 构造全部完成、历史较长的页面（Issue #85）：车道多、全跑完了，最后一批 15 小时前跑完、开始在 24 小时以前；旧的近景看过去，现在线在 90% 处、包进一天的历史任务
  t("timeline", "没有在跑、排队的：近景取 24 小时，现在线照样在 1/3，不为包住已跑完的任务缩放；什么都没有时同样", () => {
    const N = clone(PJD); N.jobs = N.jobs.filter(j => j.status === "done").map((j, i) => ({...j, start_ts: NOW - 26 * H + i * 60, end_ts: NOW - 15 * H - i * 60}));
    N.attempts = [{lane: N.lanes[0].id, name: N.jobs[0].id, t0: NOW - 16 * H, t1: NOW - 16 * H + 30}];
    const A = pjCtx(N, EVN); run(A, "TL.v = null; TL.fw = 0"); const f = fitOf(A, NOW);
    ok(f.w === 24 * H && near(f.now, 1 / 3), JSON.stringify(f));
    run(A, "drawTimeline()"); clean(el(A, "tlbox").innerHTML, "全跑完了时");
    run(A, `D.jobs = D.jobs.map(j => ({...j, start_ts: j.start_ts + ${24 * H}, end_ts: j.end_ts + ${14 * H}})); TL.fw = 0`); const g = fitOf(A, NOW);     // 1 小时前才跑完：宽度照旧
    ok(g.w === 24 * H && near(g.now, 1 / 3), JSON.stringify(g));
    run(A, "D.jobs = []; D.attempts = []; TL.fw = 0"); const e = fitOf(A, NOW);
    ok(e.w === 24 * H && near(e.now, 1 / 3), JSON.stringify(e));
    run(A, "drawTimeline()"); clean(el(A, "tlbox").innerHTML, "没有任务时");
    const O = ovCtx(clone(OVD), RR); page(O, "#/"); run(O, 'for (const k in D.occ) D.occ[k] = D.occ[k].filter(x => x.st === "done"); TL.v = null; TL.fw = 0');
    const o = fitOf(O, NOW); ok(o.w === 24 * H && near(o.now, 1 / 3), `工作台：${JSON.stringify(o)}`);
  });
  t("timeline", "滞回：最晚结束在档边界两侧来回时宽度不来回跳，缩小要等到下一档的 85% 以下", () => {
    const ws = [36, 38, 36, 32, 30].map(m => run(P, `(r => (r.t1 - r.t0) / 3600)(tlFit(${NOW}, [[${NOW}, ${NOW + m * 60}, true]]))`));
    run(P, "TL.fw = 0");
    ok(JSON.stringify(ws) === JSON.stringify([1, 1.5, 1.5, 1.5, 1]), JSON.stringify(ws));
  });
  t("timeline", "拖过以后刷新不改视图；点「回到现在」回到近景、按最新任务算", () => {
    const A = pjCtx(PJD, EVN); run(A, `TL.fw = 0; tlView({t0: ${NOW - 5 * H}, t1: ${NOW - 4 * H}}, false)`);
    run(A, `D.jobs.push({id: "p1_late", status: "queued", lane: D.lanes[0].id, hold: false, group: "alpha_", plan_start_ts: ${NOW + H}, eta_ts: ${NOW + 2 * H}}); drawTimeline()`);
    const v = run(A, "tlRange()"); ok(v.t0 === NOW - 5 * H && v.t1 === NOW - 4 * H, JSON.stringify(v));
    run(A, 'tlClick({dataset: {tz: "now"}})'); ok(run(A, "TL.v") === null, "回到现在没清掉拖过的视图");
    const r = run(A, "tlRange()"), e = run(A, `tlFit(${NOW}, TL.cfg.near())`);
    ok(r.t0 === e.t0 && r.t1 === e.t1 && r.t1 - r.t0 <= 2 * H && near((NOW - r.t0) / (r.t1 - r.t0), 1 / 3), JSON.stringify([r, e]));
  });
  // 页面一直开着：每轮刷新换上新快照（“现在”往后走），现在线在视图里的位置不变（维护者 11-09：拖过以后视图锁在绝对时刻，过一阵只剩历史）
  const nowAt = X => { const r = run(X, "tlRange()"), now = run(X, "TL.cfg.now()"); return {at: (now - r.t0) / (r.t1 - r.t0), w: r.t1 - r.t0, r, now}; };
  t("timeline", "在 7 天或全部预设下拖动后点「回到现在」，切回近景且现在线回到左起 1/3", () => {
    for (const tl of ["week", "all"]) {
      const A = pjCtx(PJD, EVN);
      run(A, `TL.fw = 0; tlClick({dataset: {tl: "${tl}"}}); tlView({t0: ${NOW - 5 * H}, t1: ${NOW - 4 * H}}, false)`);
      run(A, 'tlClick({dataset: {tz: "now"}})');
      ok(run(A, 'TL.cfg.get("tl")') === "near", `${tl}：回到现在没切回 near`);
      ok(run(A, "TL.v") === null, `${tl}：回到现在没清掉拖过的视图`);
      const a = nowAt(A);
      ok(near(a.at, 1 / 3), `${tl}：现在线不在左起 1/3：${JSON.stringify(a)}`);
    }
  });
  t("timeline", "页面一直开着、选着预设：每轮刷新按新的现在定视图，现在线位置不变", () => {
    for (const tl of ["near", "day", "week"]) {
      const A = pjCtx(PJD, EVN); run(A, `TL.v = null; TL.fw = 0; LS.set("tl", "${tl}"); drawTimeline()`); const a = nowAt(A);
      run(A, "setData({...D, generated: D.generated + 600}); drawTimeline()"); const b = nowAt(A);
      ok(b.now === NOW + 600 && near(a.at, b.at) && a.w === b.w, `${tl}：${JSON.stringify([a, b])}`);
    }
  });
  t("timeline", "页面一直开着、拖过或缩放过：宽度不变、随现在平移，现在线停在原来的屏幕位置；两页同一处", () => {
    const A = pjCtx(PJD, EVN); run(A, `tlView({t0: ${NOW - 5 * H}, t1: ${NOW + H}}, false); drawTimeline()`); const a = nowAt(A);
    ok(near(a.at, 5 / 6), JSON.stringify(a));
    run(A, "setData({...D, generated: D.generated + 1800}); drawTimeline()"); const b = nowAt(A);
    ok(near(b.at, 5 / 6) && b.w === a.w && b.r.t0 === a.r.t0 + 1800, `刷新后现在线在 ${b.at.toFixed(3)} 处：${JSON.stringify(b)}`);
    run(A, `tlZoom(0.5, ${NOW + 1800})`); const c = nowAt(A);          // 以现在为中心放大一倍：之后照样随现在平移
    run(A, "setData({...D, generated: D.generated + 600}); drawTimeline()"); const d = nowAt(A);
    ok(near(c.at, d.at) && c.w === d.w, JSON.stringify([c, d]));
    const O = ovCtx(OVD, RR); page(O, "#/"); run(O, `tlView({t0: ${NOW - 2 * H}, t1: ${NOW + 2 * H}}, false)`); const e = nowAt(O);
    run(O, "D.generated += 3600; drawTimeline()"); const f = nowAt(O);
    ok(near(e.at, .5) && near(f.at, .5) && e.w === f.w, `工作台：${JSON.stringify([e, f])}`);
  });
  t("timeline", "拖过的视图存本机的是相对现在的偏移，重开页面照样跟着现在；旧的绝对区间不认", () => {
    const A = pjCtx(PJD, EVN);
    run(A, `TL.cfg.set("tlv", {a: ${-2 * H}, b: ${H}}); tlInit(TL.cfg)`); const a = nowAt(A); ok(near(a.at, 2 / 3) && a.w === 3 * H, JSON.stringify(a));
    run(A, `TL.cfg.set("tlv", {t0: ${NOW - 30 * 86400}, t1: ${NOW - 29 * 86400}}); tlInit(TL.cfg)`); ok(run(A, "TL.v") === null, "旧的绝对区间还被当成拖过的视图");
  });
  t("timeline", "窄屏（343 宽）：近景同一比例，渲染不漏 NaN/undefined", () => {
    const A = pjCtx(PJD, EVN); el(A, "tlbox").clientWidth = 343; run(A, "TL.v = null; TL.fw = 0; drawTimeline()");
    const tl = el(A, "tlbox").innerHTML; clean(tl, "窄屏时间线"); has(tl, 'viewBox="0 0 343 ');
    const f = fitOf(A, DEND); ok(f.w <= 2 * H && near(f.now, 1 / 3), JSON.stringify(f));
  });
  t("timeline", "#178 并行车道 par=10 重叠 7 层不重叠、超 4 道压细不写字；超上限最后一道合成「+N 个」聚合条", () => {
    const A = pjCtx(J("project_par10.json"), EVN);
    run(A, `TL.v = {a: ${-2 * H}, b: ${2 * H}}; drawTimeline()`);
    const tl = el(A, "tlbox").innerHTML; clean(tl, "par10 时间线");
    // 提取 p10_r0..r6 的主矩形（class="j"）的 y 与 height，验证 7 层互不重叠且无条内文字
    const rects = id => {
      const m = tl.match(new RegExp(`<g class="jg[^"]*" data-j="${id}">([\\s\\S]*?)</g>`));
      ok(m, "缺少任务条 " + id);
      const r = m[1].match(/<rect x="([^"]+)" y="([^"]+)" width="([^"]+)" height="([^"]+)"[^>]*class="j"/);
      ok(r, "缺少主矩形 " + id);
      return {x: +r[1], y: +r[2], w: +r[3], h: +r[4], hasText: m[1].includes("<text ")};
    };
    const rs = Array.from({length: 7}, (_, i) => rects(`p10_r${i}`)).sort((a, b) => a.y - b.y);
    for (let i = 1; i < rs.length; i++) ok(rs[i - 1].y + rs[i - 1].h <= rs[i].y + 0.01, `p10 第 ${i} 层与前一层重叠：${JSON.stringify(rs)}`);
    ok(rs.every(r => !r.hasText), "超过 4 道时条上不该写字：" + JSON.stringify(rs));
    const pk10 = run(A, 'parPack(D.lanes.find(x => x.id === "par/jobs/p10.txt"), rowJobs(D.lanes.find(x => x.id === "par/jobs/p10.txt"), "srv-a"))');
    ok(pk10.n === 7 && pk10.h <= 86 && !pk10.over, "par=10 7 层应分 7 道且行高 <= 86：" + JSON.stringify(pk10));
    // par=6 但重叠 8 层：前 5 道正常画，第 6 道合成 +3 个聚合条，悬停列明细
    const pk6 = run(A, 'parPack(D.lanes.find(x => x.id === "par/jobs/p6.txt"), rowJobs(D.lanes.find(x => x.id === "par/jobs/p6.txt"), "srv-a"))');
    ok(pk6.n === 6 && pk6.over && pk6.h <= 86, "par=6 8 层应封顶 6 道并触发聚合：" + JSON.stringify(pk6));
    has(tl, 'class="tl-more"', "缺少溢出聚合条");
    has(tl, 'class="tl-more-bg"', "溢出聚合条 +N 个文字应配圆角底衬提升对比度（#760）");
    has(tl, ">+3 个</text>", "聚合条应标 +3 个");
    // 验证 tlMoreBar 底衬样式与窄条不画文字/底衬
    const mbWide = run(A, 'tlMoreBar(10, 20, 80, 12, ["a", "b", "c"])');
    has(mbWide, 'class="tl-more-bg"', "宽聚合条应渲染底衬");
    has(mbWide, 'fill="var(--card)"', "底衬应使用 var(--card) 适配深浅色主题");
    has(mbWide, 'pointer-events:none', "底衬不阻挡悬停提示");
    const mbNarrow = run(A, 'tlMoreBar(10, 20, 16, 12, ["a", "b", "c"])');
    ok(!mbNarrow.includes("tl-more-bg") && !mbNarrow.includes("<text"), "窄聚合条不画文字也不画底衬：" + mbNarrow);
    const tp = tips(tl);
    has(tp, "另有 3 个重叠任务", "聚合条悬停应列明细");
    for (const id of ["p6_j5", "p6_j6", "p6_j7"]) has(tp, id, "聚合条悬停应包含 " + id);
    // 聚合簇内先结束的任务被另一车道后继依赖时，保留真实端点坐标，依赖连线不丢失
    const Ndep = J("project_par10.json");
    Ndep.jobs.push({id: "after_p6_j5", est_min: 10, status: "queued", lane: Ndep.lanes[0].id, hold: false, group: "alpha_",
      plan_start_ts: NOW + 1860, eta_ts: NOW + 2460, dur_min: 10, deps: [[Ndep.id, "p6_j5"]]});
    const Adep = pjCtx(Ndep, EVN); run(Adep, `TL.v = {a: ${-2 * H}, b: ${2 * H}}; drawTimeline()`);
    has(el(Adep, "tlbox").innerHTML, 'data-a="p6_j5" data-b="after_p6_j5"', "聚合簇内任务的依赖连线不该丢失");
    // 窄屏渲染不漏 NaN/undefined
    el(A, "tlbox").clientWidth = 343; run(A, "drawTimeline()");
    clean(el(A, "tlbox").innerHTML, "窄屏 par10 时间线");
  });
  t("timeline", "#178 占用行（工作台卡行与项目页同机别的项目）共用防叠与聚合，超 6 道合成「+N 个」", () => {
    const mkOcc = n => Array.from({length: n}, (_, i) => ({p: "proj-b", n: `occ_${i}`, lane: "车道 1", t0: NOW - 1800 + i * 30, t1: NOW + 1800 + i * 30, g: [0], st: "run"}));
    const O = ovCtx(clone(OV), RR); page(O, "#/");
    run(O, `D.occ["srv-a"] = ${JSON.stringify(mkOcc(8))}; TL.v = {a: ${-2 * H}, b: ${2 * H}}; drawTimeline()`);
    const otl = el(O, "tlbox").innerHTML; clean(otl, "工作台高重叠占用");
    has(otl, 'class="tl-more"', "工作台占用行应出聚合条");
    has(otl, ">+3 个</text>", "工作台占用行应聚合多出的 3 条");
    has(tips(otl), "另有 3 个重叠任务", "工作台聚合条悬停明细");
    const P2 = pjCtx(clone(PJ), {...EVN, occ: {"srv-a": mkOcc(8)}});
    run(P2, `TL.v = {a: ${-2 * H}, b: ${2 * H}}; drawTimeline()`);
    const ptl = el(P2, "tlbox").innerHTML; clean(ptl, "项目页同机别的项目高重叠");
    has(ptl, 'class="tl-more"', "项目页 othersRow 应出聚合条");
    has(ptl, ">+3 个</text>", "项目页 othersRow 应聚合多出的 3 条");
  });
  t("timeline", "#143 左右平移视图时道号与行高不变；项目页拖动期间锁行结构、松手后收紧", () => {
    // 1. 工作台：srv-a 卡 0 有多条重叠任务，只平移视图（不触发拖动）使最早一条滑出窗口，同一条任务的 y 与整图高度不变
    const O = ovCtx(clone(OV), RR); page(O, "#/");
    const ovOcc = [
      {p: "proj-a", n: "early_0", lane: "车道 1", t0: NOW - 7200, t1: NOW - 3000, g: [0], st: "done"},
      {p: "proj-b", n: "mid_1", lane: "车道 1", t0: NOW - 5400, t1: NOW - 1200, g: [0], st: "done"},
      {p: "proj-a", n: "late_2", lane: "车道 1", t0: NOW - 4800, t1: NOW + 600, g: [0], st: "run"},
    ];
    run(O, `D.occ["srv-a"] = ${JSON.stringify(ovOcc)}; TL.v = {a: ${-3 * H}, b: ${H}}; drawTimeline()`);
    const svgH = X => Number((el(X, "tlbox").innerHTML.match(/<svg[^>]*height="([^"]+)"/) || [])[1]);
    const barY = (X, name) => {
      const m = el(X, "tlbox").innerHTML.match(new RegExp(`<rect x="[^"]+" y="([^"]+)"[^>]*data-tip="[^"]*${name}`));
      ok(m, "找不到任务条 " + name); return +m[1];
    };
    const h1 = svgH(O), y1 = barY(O, "late_2");
    // 向右平移使 early_0 完全滑出视图
    run(O, `TL.v = {a: ${-2600}, b: ${-2600 + 4 * H}}; drawTimeline()`);
    const h2 = svgH(O), y2 = barY(O, "late_2");
    ok(h1 === h2 && y1 === y2, `工作台平移后高度或道号跳动：h ${h1}→${h2}, y ${y1}→${y2}`);
    // 2. 项目页：拖动锁期间平移到无任务区间，行数、图高与左栏宽不收缩；松手解锁后收紧
    const A = pjCtx(clone(PJ), EVN);
    run(A, `TL.v = {a: ${-4 * H}, b: ${4 * H}}; drawTimeline()`);
    const ph0 = svgH(A), pl0 = run(A, "TL.g.L"), rows0 = (el(A, "tlbox").innerHTML.match(/<text class="lab"/g) || []).length;
    run(A, `tlLock(); TL.v = {a: ${20 * H}, b: ${28 * H}}; drawTimeline()`);
    const ph1 = svgH(A), pl1 = run(A, "TL.g.L"), rows1 = (el(A, "tlbox").innerHTML.match(/<text class="lab"/g) || []).length;
    ok(ph1 >= ph0 && pl1 >= pl0 && rows1 >= rows0, `项目页拖动中不该收缩：h ${ph0}→${ph1}, L ${pl0}→${pl1}, rows ${rows0}→${rows1}`);
    // 松手解锁后重画，允许收紧
    run(A, "TL.lk = null; drawTimeline()");
    const ph2 = svgH(A);
    ok(ph2 <= ph1, `松手后应允许收紧：${ph1}→${ph2}`);
  });
  t("timeline", "#207 总览与主机页时间线：有纯 CPU 任务的主机动态显示 CPU 行，无则不画，仅纯 CPU 主机可渲染", () => {
    const O = ovCtx(clone(OV), RR);
    page(O, "#/");
    const tl = el(O, "tlbox").innerHTML;
    clean(tl, "总览含纯 CPU 时间线");
    has(tl, 'aria-label="srv-a CPU"', "总览有纯 CPU 任务的主机应画 CPU 行");
    ok(!tl.includes('aria-label="借 OWNER CPU"'), "总览无纯 CPU 任务的主机不该画 CPU 行");
    has(tl, 'class="tl-hgrp"', "总览时间线应按主机分组渲染");
    has(tl, 'class="tl-hgrp alt"', "总览多主机时间线应有交替斑马底纹分组");
    has(tl, 'class="tl-hbg"', "总览主机分组应含整组底纹矩形");
    has(tl, 'class="tl-hind"', "总览主机分组应含左侧竖向指示条");
    has(tl, 'class="tl-hn"', "总览主机短名应有主文字层级");
    has(tl, 'class="tl-hs"', "总览轨道后缀应有次级文字层级");
    const tp = tips(tl);
    has(tp, "cpu_eval_s1", "总览 CPU 行应画在跑的纯 CPU 任务");
    has(tp, "· 纯 CPU", "纯 CPU 任务悬停应写「纯 CPU」");
    ok(!tp.includes("· 卡 \n") && !tp.endsWith("· 卡 "), "纯 CPU 任务悬停不该出现空的「卡 」");
    // 主机页：srv-a 有 CPU 行，srv-b 无 CPU 行
    page(O, "#/host/srv-a");
    const ha = el(O, "tlbox").innerHTML;
    clean(ha, "srv-a 主机页时间线");
    has(ha, ">CPU</text>", "主机页有纯 CPU 任务应画 CPU 行");
    has(tips(ha), "cpu_eval_s1", "主机页 CPU 行含纯 CPU 任务条");
    page(O, "#/host/srv-b");
    const hb = el(O, "tlbox").innerHTML;
    clean(hb, "srv-b 主机页时间线");
    ok(!hb.includes(">CPU</text>"), "主机页无纯 CPU 任务不该画 CPU 行");
    // 仅有纯 CPU 任务且无 GPU 卡的主机：TLH 仍成立并正常渲染 CPU 行
    const D0 = clone(OV);
    D0.hosts = [D0.hosts[0]];
    D0.hosts[0].status.info.gpus = [];
    D0.occ = {"srv-a": [{p: "proj-a", n: "cpu_only_job", lane: "车道 1", t0: NOW - H, t1: NOW + H, g: [], st: "run"}]};
    const O0 = ovCtx(D0, RR);
    page(O0, "#/host/srv-a");
    const h0 = el(O0, "tlbox")?.innerHTML || "";
    clean(h0, "仅纯 CPU 主机时间线");
    has(h0, ">CPU</text>", "仅纯 CPU 主机应正常渲染 CPU 行");
    has(tips(h0), "cpu_only_job", "仅纯 CPU 主机应含任务条");
    has(tips(h0), "· 纯 CPU", "仅纯 CPU 主机悬停应写「纯 CPU」");
  });
  t("timeline", "#244 项目页「别的项目」行包含纯 CPU 任务，条标签与悬停清晰区分纯 CPU 与 GPU 卡号", () => {
    const oc = [
      {p: "proj-b", n: "beta_gpu_s0", lane: "车道 1", t0: NOW - 3 * H, t1: NOW - H, g: [0], st: "done"},
      {p: "proj-b", n: "beta_cpu_s1", lane: "车道 2", t0: NOW - H, t1: NOW + 2 * H, g: [], st: "run"},
    ];
    const P = pjCtx(clone(PJ), {...EVN, occ: {"srv-a": oc}});
    run(P, `TL.v = {a: ${-3 * H}, b: ${3 * H}}; drawTimeline()`);
    const tl = el(P, "tlbox").innerHTML, tp = tips(tl);
    clean(tl, "项目页别的项目含纯 CPU 任务");
    has(tl, "proj-b [CPU] beta_cpu_s1", "项目页别的项目行纯 CPU 任务条应标 [CPU]");
    has(tp, "含 GPU 与纯 CPU 任务", "项目页别的项目行标题悬停应注明含纯 CPU 任务");
    has(tp, "beta_gpu_s0", "项目页别的项目行应含 GPU 任务悬停");
    has(tp, "· 卡 0", "项目页别的项目行 GPU 任务悬停应写卡序号");
    has(tp, "beta_cpu_s1", "项目页别的项目行应含纯 CPU 任务悬停");
    has(tp, "· 纯 CPU", "项目页别的项目行纯 CPU 任务悬停应写「纯 CPU」");
    ok(!tp.includes("· 卡 \n") && !tp.endsWith("· 卡 "), "项目页别的项目行纯 CPU 任务悬停不该出现空的「卡 」");
  });
  t("timeline", "#247 历史多道并发但当前窗口仅 1 道时 othersRow 紧凑居中、事件带留微间距、依赖线柔化并可一键开关", () => {
    // 1. 30 天内历史曾有 6 道并发，但当前 24h 窗口仅 1 道时，othersRow 按可见任务收紧为 16px、单条居中贴合灰线与标签
    const hist6 = Array.from({length: 6}, (_, i) => ({p: "proj-b", n: `old_${i}`, lane: "车道 1", t0: NOW - 15 * 86400 - 3600, t1: NOW - 15 * 86400 + 3600, g: [0], st: "done"}));
    const cur1 = [{p: "proj-b", n: "now_one", lane: "车道 1", t0: NOW - 3600, t1: NOW + 3600, g: [0], st: "run"}];
    const P = pjCtx(clone(PJ), {...EVN, occ: {"srv-a": [...hist6, ...cur1]}});
    run(P, `TL.v = {a: ${-6 * H}, b: ${18 * H}}; drawTimeline()`);
    const tl = el(P, "tlbox").innerHTML; clean(tl, "#247 紧凑 othersRow");
    const ocH = run(P, 'TL.last.rows.get("occ:srv-a")');
    ok(ocH === 16, `当前窗口仅 1 道时 othersRow 应为 16px，实际 ${ocH}`);
    const lineY = Number((tl.match(/<rect x="[^"]+" y="([^"]+)" width="[^"]+" height="1" fill="var\(--line\)"\/>/) || [])[1]);
    const barM = tl.match(/<rect x="[^"]+" y="([^"]+)" width="[^"]+" height="([^"]+)" rx="3" fill="transparent" stroke="var\(--fg\)"[^>]*data-tip="[^"]*now_one/);
    ok(barM && Number.isFinite(lineY), "找不到 now_one 任务条或灰线");
    const barMid = Number(barM[1]) + Number(barM[2]) / 2;
    ok(Math.abs(barMid - (lineY + 0.5)) <= 1, `单道任务条中心(${barMid})应贴合灰线(${lineY + 0.5})`);
    // 切到包含历史 6 道并发的窗口时照常展开为多道
    run(P, `TL.v = {a: ${-16 * 86400}, b: ${-14 * 86400}}; drawTimeline()`);
    const ocH6 = run(P, 'TL.last.rows.get("occ:srv-a")');
    ok(ocH6 >= 44, `历史 6 道并发窗口应展开多道，实际 ${ocH6}`);
    // 拖动期间部分并发任务滑出窗口，剩余任务的道号 y 与条高不跳动不膨胀；松手后再收紧为 16px
    const dragOcc = [
      ...Array.from({length: 5}, (_, i) => ({p: "proj-b", n: `short_${i}`, lane: "车道 1", t0: NOW - 7200, t1: NOW - 3600, g: [0], st: "done"})),
      {p: "proj-b", n: "long_5", lane: "车道 1", t0: NOW - 7200, t1: NOW + 3600, g: [0], st: "run"},
    ];
    const PD = pjCtx(clone(PJ), {...EVN, occ: {"srv-a": dragOcc}});
    run(PD, `TL.v = {a: ${-3 * H}, b: ${2 * H}}; drawTimeline()`);
    const longRect = X => {
      const m = el(X, "tlbox").innerHTML.match(/<rect x="[^"]+" y="([^"]+)" width="[^"]+" height="([^"]+)" rx="3" fill="transparent" stroke="var\(--fg\)"[^>]*data-tip="[^"]*long_5/);
      ok(m, "找不到 long_5 任务条"); return [+m[1], +m[2]];
    };
    const [y0, bh0] = longRect(PD), hDrag0 = run(PD, 'TL.last.rows.get("occ:srv-a")');
    run(PD, `tlLock(); TL.v = {a: ${-1800}, b: ${3 * H}}; drawTimeline()`);
    const [y1, bh1] = longRect(PD), hDrag1 = run(PD, 'TL.last.rows.get("occ:srv-a")');
    ok(y1 === y0 && bh1 === bh0 && hDrag1 === hDrag0, `拖动中 long_5 不该跳道或膨胀：y ${y0}→${y1}, bh ${bh0}→${bh1}, rowH ${hDrag0}→${hDrag1}`);
    run(PD, "TL.lk = null; drawTimeline()");
    const hDrag2 = run(PD, 'TL.last.rows.get("occ:srv-a")');
    ok(hDrag2 === 16, `松手后应按当前可见 1 道收紧为 16px，实际 ${hDrag2}`);
    // 同一次拖动先往前滑出 A、滑入与 A 重叠的 B，再不松手拖回同时看到 A 与 B 时，B 不得复用 A 的道号导致重叠遮盖
    const abOcc = [
      {p: "proj-b", n: "ov_A", lane: "车道 1", t0: NOW - 4 * H, t1: NOW - 2 * H, g: [0], st: "done"},
      {p: "proj-b", n: "ov_B", lane: "车道 1", t0: NOW - 3 * H, t1: NOW, g: [0], st: "done"},
    ];
    const PAB = pjCtx(clone(PJ), {...EVN, occ: {"srv-a": abOcc}});
    run(PAB, `TL.v = {a: ${-5 * H}, b: ${-3.5 * H}}; drawTimeline()`);           // 仅见 A（k=0）
    run(PAB, `tlLock(); TL.v = {a: ${-1.5 * H}, b: ${H}}; drawTimeline()`);      // 拖到仅见 B（应避开 A 的道 0 → k=1）
    run(PAB, `TL.v = {a: ${-4 * H}, b: ${-H}}; drawTimeline()`);                 // 不松手拖回同时见 A 与 B
    const yOf = name => {
      const m = el(PAB, "tlbox").innerHTML.match(new RegExp(`<rect x="[^"]+" y="([^"]+)"[^>]*data-tip="[^"]*${name}`));
      ok(m, "找不到 " + name); return +m[1];
    };
    ok(yOf("ov_A") !== yOf("ov_B") && run(PAB, 'TL.last.rows.get("occ:srv-a")') >= 26, `同次拖动往返后 A 与 B 不应撞在同一道：yA=${yOf("ov_A")}, yB=${yOf("ov_B")}`);
    // 2. 主机表头事件带（ev）底部留出微间距：hostRow 高 36px，事件带画在 y + 23（高 8px），距行底留 5px
    const evH = run(P, `TL.v = {a: ${-6 * H}, b: ${18 * H}}; drawTimeline(); TL.last.rows.get("host:srv-a")`);
    ok(evH === 36, `有事件的主机表头应为 36px，实际 ${evH}`);
    // 3. 依赖线默认极淡虚线且工具栏有「依赖线」开关；无依赖项目不显示开关；关掉常驻线后悬停仍高亮上下游
    has(pgHtml, "stroke-opacity: .14; stroke-dasharray: 2 2;", "默认依赖线应柔化为极淡虚线");
    has(pgHtml, "#tlbox.nodep:not(.dh) .dl.k { display: none; }", "关闭常驻线且未悬停时隐藏关键线");
    has(pgHtml, "stroke-dasharray: none;", "悬停高亮上下游应恢复实线");
    const D1 = pjCtx(J("project_deps.json"), EVN); app(D1);
    run(D1, `TL.v = {a: ${-10 * H}, b: ${8 * H}}; drawTimeline()`);
    has(el(D1, "tlbar").innerHTML, 'data-tldep aria-pressed="true"', "有依赖时工具栏应显示「依赖线」按钮且默认开启");
    ok(!el(D1, "tlbox").classList.contains("nodep"), "默认开启时不该带 nodep");
    const depBtn = {dataset: {tldep: ""}, matches: s => s.includes("data-tldep"), closest(s) { return s.includes("data-tldep") ? this : null; }};
    fire(D1, "click", depBtn);
    ok(el(D1, "tlbox").classList.contains("nodep"), "点「依赖线」后应隐藏常驻线（加 nodep）");
    has(el(D1, "tlbar").innerHTML, 'data-tldep aria-pressed="false"', "关闭后 aria-pressed 应为 false");
    run(D1, "DEPH.id = 'dp_tr3'; drawTimeline()");
    ok(el(D1, "tlbox").classList.contains("nodep") && el(D1, "tlbox").classList.contains("dh"), "关闭常驻线时悬停仍应加 dh 高亮上下游");
    const N = clone(PJ); N.jobs.forEach(j => delete j.deps);
    const D0 = pjCtx(N, EVN); app(D0); run(D0, "drawTimeline()");
    ok(!el(D0, "tlbar").innerHTML.includes("data-tldep"), "无依赖项目不该显示「依赖线」按钮");
  });
  /* ---------- #257 时间线双刻度轴与工作台多主机（8 台+）浏览效率优化 ---------- */
  t("timeline", "#257 高时间线（H > 400）顶部与底部共用 tlTicks 渲染双刻度轴，矮时间线仅底部刻度", () => {
    const C = mkCtx(ovSrc, OV, {hash: "#/", filename: "overview.js"});
    const mkRows = n => Array.from({length: n}, (_, i) => ({key: `r:${i}`, h: 20, gap: 2, sep: false, draw: () => ""}));
    // 矮时间线（4 行，H <= 400）：仅底部刻度
    const low = run(C, `tlSvg(document.getElementById("tlbox"), ${JSON.stringify(mkRows(4))}.map(r => ({...r, draw: () => ""})))`);
    ok(!low.includes("tl-tick-top"), "矮时间线不应出现顶部刻度");
    ok(low.includes("tl-tick-bot"), "矮时间线应有底部刻度");
    // 高时间线（22 行，H > 400）：顶部与底部双刻度，且刻度数量与文字完全一致
    const high = run(C, `tlSvg(document.getElementById("tlbox"), ${JSON.stringify(mkRows(22))}.map(r => ({...r, draw: () => ""})))`);
    const topTicks = [...high.matchAll(/class="tl-tick tl-tick-top"[^>]*>([^<]+)<\/text>/g)].map(m => m[1]);
    const botTicks = [...high.matchAll(/class="tl-tick tl-tick-bot"[^>]*>([^<]+)<\/text>/g)].map(m => m[1]);
    ok(topTicks.length >= 2, "高时间线应渲染顶部刻度：" + topTicks.length);
    ok(JSON.stringify(topTicks) === JSON.stringify(botTicks), "顶底刻度应完全一致：" + JSON.stringify({topTicks, botTicks}));
    clean(high, "#257 高时间线双刻度");
  });

  // #602：图没变不重写。#650：拖动、滚轮、缩放、改窗口宽时每帧按当前窗口画。给 tlbox 的 innerHTML 加计数，定时器与下一帧排进队列手动跑（桩里的 setTimeout、requestAnimationFrame 不触发）
  function tlCount(C) {
    const box = el(C, "tlbox"), L = {};
    let n = 0, v = box.innerHTML;
    Object.defineProperty(box, "innerHTML", {get: () => v, set: x => { n++; v = x; }});
    box.addEventListener = (type, fn) => { (L[type] ||= []).push(fn); };
    box.setPointerCapture = () => {};
    box._tl = 0; box._tlh = null;                     // 页面装进来时已画过、绑过：重新绑到计数的监听上，下一次照画
    run(C, `Q = []; QI = 0; const q = raf => f => { const e = {f, raf, id: ++QI}; Q.push(e); return e.id; };
      setTimeout = q(false); requestAnimationFrame = q(true); clearTimeout = cancelAnimationFrame = id => { for (const e of Q) if (e.id === id) e.f = null; };
      flush = () => { while (Q.length) { const e = Q.shift(); if (e.f) e.f(); } };
      frame = () => { const fs = Q.filter(e => e.raf); Q = Q.filter(e => !e.raf); for (const e of fs) if (e.f) e.f(); };`);     // frame：只跑排到下一帧的
    return {n: () => n, L};
  }
  t("timeline", "时间线：数据与窗口没变时 render(false)、render(\"keep\") 不重写图，换一轮数据才重画（#602）", () => {
    const C = ovCtx(clone(OV), RR, "#/");
    const c = tlCount(C);
    run(C, "render(true); flush()");
    const n0 = c.n();
    ok(n0 >= 1, "首屏应画一次");
    run(C, "render(false); render('keep'); render(false); flush()");
    ok(c.n() === n0, `没变却重写了 ${c.n() - n0} 次`);
    run(C, `D.generated = ${NOW} + 600; render(false); flush()`);
    ok(c.n() === n0 + 1, `换一轮数据应重画一次：${c.n() - n0}`);
    const P2 = pjCtx(clone(PJ), EVN), p = tlCount(P2);
    run(P2, "drawTimeline()"); const m = p.n(); run(P2, "drawTimeline(); drawTimeline()");
    ok(p.n() === m, `项目页图没变却重写了 ${p.n() - m} 次`);
  });
  t("timeline", "时间线：拖动中每帧按当前窗口画（左右多画一个窗口宽），松手后照看的窗口整张画一次（#650）", () => {
    const C = ovCtx(clone(OV), RR, "#/");
    const c = tlCount(C);
    run(C, "render(true); flush()");
    const n0 = c.n(), r0 = run(C, "tlRange()"), tgt = {closest: () => null};
    c.L.pointerdown[0]({button: 0, clientX: 600, target: tgt});
    for (let i = 1; i <= 10; i++) {
      c.L.pointermove[0]({clientX: 600 - 20 * i, pointerId: 1, target: tgt}); run(C, "flush()");
      const g = run(C, "[TL.g.t0, TL.g.t1, tlRange().t0, tlRange().t1, TL.pb.k]");
      ok(Math.abs(g[0] - g[2]) < 1 && Math.abs(g[1] - g[3]) < 1, `第 ${i} 帧画的窗口没跟上：${JSON.stringify(g)}`);
      ok(g[4] === 1, `拖着平移时应左右各多画一个窗口宽：k=${g[4]}`);
    }
    ok(c.n() >= n0 + 10, `拖动 10 帧应每帧都画：写了 ${c.n() - n0} 次`);
    const html = el(C, "tlbox").innerHTML;
    ok(html.includes('class="tl-pan"'), "绘图区应包在平移层里");
    const r1 = run(C, "tlRange()");
    ok(r1.t0 > r0.t0, "往左拖应看更晚的");
    c.L.pointerup[0]({}); run(C, "flush()");
    ok(run(C, "TL.pb.k") === 0 && !run(C, "tlBusy()"), "松手后应按看的窗口整张画（不再多画）");
  });
  t("timeline", "时间线：拖着平移在多画的范围内只挪平移层不重画，用完七成再画；缩放每帧重画（#650）", () => {
    const C = ovCtx(clone(OV), RR, "#/");
    const c = tlCount(C), box = el(C, "tlbox");
    run(C, "render(true); flush()");
    const tgt = {closest: () => null};
    c.L.pointerdown[0]({button: 0, clientX: 600, target: tgt});
    c.L.pointermove[0]({clientX: 590, pointerId: 1, target: tgt}); run(C, "flush()");
    // 桩里找不到各块（querySelector 给 null）：装上假的块与平移层，走浏览器里的那条路
    const pan = {attrs: {}, setAttribute(k, v) { this.attrs[k] = v; }, removeAttribute(k) { delete this.attrs[k]; }};
    box._tle = new Map([["", {setAttribute() {}}], ...[...box._tlp.keys()].map(k => [k, {innerHTML: ""}])]); box._tlpan = [pan]; box.isConnected = true;
    run(C, "DRAWS = 0; { const d0 = TL.cfg.draw; TL.cfg.draw = () => { DRAWS++; d0(); }; }");
    const g = run(C, "TL.g"), span = g.t1 - g.t0;
    c.L.pointermove[0]({clientX: 590 - g.PW * .3, pointerId: 1, target: tgt}); run(C, "flush()");
    ok(run(C, "DRAWS") === 0, "多画的范围内平移不该重画");
    const dx = run(C, "TL.dx"), want = -g.PW * (run(C, "tlRange().t0") - g.t0) / span;
    ok(Math.abs(dx - want) < .01 && /^translate\(-?[\d.]+,0\)$/.test(pan.attrs.transform || ""), `平移层应挪 ${want}：${dx}，${pan.attrs.transform}`);
    c.L.pointermove[0]({clientX: 590 - g.PW * .8, pointerId: 1, target: tgt}); run(C, "flush()");
    ok(run(C, "DRAWS") === 1 && !pan.attrs.transform, "用过七成应按新窗口重画一次，平移归零");
    c.L.pointerup[0]({}); run(C, "flush()");
    const d1 = run(C, "DRAWS"), ev = o => ({deltaMode: 0, deltaX: 0, deltaY: 0, preventDefault() {}, ...o});
    for (let i = 0; i < 3; i++) { c.L.wheel[0](ev({ctrlKey: true, deltaY: -20, clientX: 600})); run(C, "frame()"); }
    ok(run(C, "DRAWS") === d1 + 3, `缩放 3 下应各画一次：${run(C, "DRAWS") - d1}`);
    ok(Math.abs(run(C, "TL.g.t1 - TL.g.t0") - run(C, "tlRange().t1 - tlRange().t0")) < 1, "缩放后画的宽度应与看的窗口一致（条与刻度不变形）");
  });
  t("timeline", "时间线：tlSvg 多画时行名与右边距按看的窗口、绘图区按多画的范围，块各自包一层 data-tp（#650）", () => {
    const C = ovCtx(clone(OV), RR, "#/");
    run(C, "render(true)");
    const r = run(C, `(() => { const box = document.getElementById("tlbox"), R = tlRange(), span = R.t1 - R.t0, got = {};
      const rows = [{key: "a", h: 20, sep: true, draw: (y, h, c) => { got.d = [c.t0, c.t1, c.vt0, c.vt1]; return '<rect class="pl"/>'; }, lab: (y, h, c) => { got.l = [c.t0, c.t1]; return '<text class="lb">名</text>'; }},
                    {key: "b", h: 20, draw: () => '<rect class="pl2"/>'}];
      const out = {}, html = tlSvg(box, rows, {range: R, ov: 1, out});
      return {span, R, got, html, parts: out.parts.map(([k]) => k)}; })()`);
    ok(Math.abs(r.got.d[0] - (r.R.t0 - r.span)) < 1 && Math.abs(r.got.d[1] - (r.R.t1 + r.span)) < 1, "draw 应拿多画的范围：" + JSON.stringify(r.got.d));
    ok(Math.abs(r.got.d[2] - r.R.t0) < 1 && Math.abs(r.got.l[0] - r.R.t0) < 1 && Math.abs(r.got.l[1] - r.R.t1) < 1, "lab 与 vt0/vt1 应是看的窗口：" + JSON.stringify(r.got));
    ok(JSON.stringify(r.parts) === JSON.stringify(["cp", "ax", "al", "un", "r0", "r1", "l0", "l1", "mk", "ms"]), JSON.stringify(r.parts));
    const pans = r.html.split('class="tl-pan"').slice(1);
    ok(pans.some(x => x.includes('class="pl"')) && !pans.some(x => x.split("</g></g>")[0].includes('class="lb"')), "绘图区的条该在平移层里，行名不在");
    ok(r.html.indexOf('data-tp="l0"') < r.html.indexOf('data-tp="r0"'), "行名先于绘图区");
    clean(r.html, "多画的 tlSvg");
  });
  t("timeline", "时间线：逐块更新只写变了的块，拖着平移时左栏行名不重写；忙时图例不因只画看得见的行而少项（#650）", () => {
    const C = ovCtx(clone(OV), RR, "#/");
    const c = tlCount(C), box = el(C, "tlbox");
    // 桩里没有选择器：按 innerHTML 里的 data-tp 造各块的假元素，记每块写了几次
    const W = {};
    const mk = k => { let v = ""; const e = {dataset: {tp: k}, setAttribute() {}, removeAttribute() {}}; Object.defineProperty(e, "innerHTML", {get: () => v, set: x => { W[k] = (W[k] || 0) + 1; v = x; }}); return e; };
    box.querySelector = q => q === "svg" ? {setAttribute() {}} : null;
    box.querySelectorAll = q => q === "[data-tp]" ? [...box.innerHTML.matchAll(/data-tp="([^"]+)"/g)].map(m => mk(m[1])) : [];
    run(C, "render(true); flush()");
    ok(box._tle && box._tle.size > 5, "各块应找得到");
    const n0 = c.n();
    for (const k in W) delete W[k];
    run(C, "drawTimeline(); flush()");
    ok(c.n() === n0 && !Object.keys(W).length, "没变时一块都不该写：" + JSON.stringify(W));
    run(C, "TL.wh = 1; tlZoom(0.9); flush()");
    ok(c.n() === n0, "结构没变时缩放不该整张写");
    ok(Object.keys(W).some(k => /^r\d+$/.test(k)) && W.ax, "缩放应改绘图区与刻度：" + JSON.stringify(W));
    ok(!Object.keys(W).some(k => /^l\d+$/.test(k)), "缩放、平移不该重写左栏行名：" + JSON.stringify(W));
    run(C, "TL.seen.add('zz_test')");
    run(C, "drawTimeline(); flush()");
    ok(run(C, "TL.seen.has('zz_test')"), "忙时图例应并上之前画到的");
    run(C, "TL.wh = 0; drawTimeline(); flush()");
    ok(!run(C, "TL.seen.has('zz_test')"), "静下来整张画后图例按这次的");
  });
  t("timeline", "时间线：改窗口宽时每帧跟着画，停下后再整张画一次（#650）", () => {
    const C = ovCtx(clone(OV), RR, "#/");
    const c = tlCount(C);
    run(C, "render(true); flush()");
    const n0 = c.n(), box = el(C, "tlbox");
    box.clientWidth = 700; run(C, "tlResize()");
    ok(run(C, "tlBusy()") === true, "改宽中应算忙");
    run(C, "frame()");
    ok(c.n() === n0 + 1 && run(C, "TL.g.W") === 700, `改宽的那一帧就应按新宽画：${c.n() - n0}，W=${run(C, "TL.g.W")}`);
    run(C, "flush()");
    ok(run(C, "tlBusy()") === false, "停下后不再算忙");
  });
  t("timeline", "时间线：拖着往前看超出已取的天数时马上去取，不等松手（#650）", () => {
    const P2 = pjCtx(clone(PJ), EVN);
    run(P2, `EVOK = true; EV_DAYS = 2; EV_INFLIGHT = 0; CALLS = []; loadEvents = n => { CALLS.push(n); return Promise.resolve(false); };
      TL.v = {a: -5 * 86400, b: -4 * 86400}; TL.d = {x: 0, r: tlRange(), moved: true}; tlLock(); ensureEvents()`);
    ok(run(P2, "CALLS.length") === 1 && run(P2, "CALLS[0]") === 7, "项目页拖着时应去取 7 天的事件：" + JSON.stringify(run(P2, "CALLS")));
    const C = ovCtx(clone(OV), RR, "#/");
    run(C, `D.occ_days = 2; CALLS = []; loadOverviewOcc = n => { CALLS.push(n); return Promise.resolve(false); };
      TL.v = {a: -5 * 86400, b: -4 * 86400}; TL.d = {x: 0, r: tlRange(), moved: true}; tlLock(); ensureOverviewOcc()`);
    ok(run(C, "CALLS.length") === 1, "工作台拖着时应去取 7 天的占用：" + JSON.stringify(run(C, "CALLS")));
  });

  // #619 审查：滚轮后 250ms 内点预设，忙碌标记要一并清掉；预览只移动绘图区；预览期间滚轮缩放的锚点按当前窗口换算
  t("timeline", "时间线：滚轮后马上点预设，忙碌标记清掉、照常重画（#602 审查）", () => {
    const C = ovCtx(clone(OV), RR, "#/");
    const c = tlCount(C);
    run(C, "render(true); flush()");
    c.L.wheel[0]({ctrlKey: true, deltaY: -40, deltaX: 0, deltaMode: 0, clientX: 600, preventDefault() {}});
    ok(run(C, "tlBusy()") === true, "滚轮中应算忙");
    run(C, "tlClick({dataset: {tl: 'day'}}); flush()");
    ok(run(C, "tlBusy()") === false, "点了预设后仍算忙：之后的刷新都画不出来");
    const n = c.n(); run(C, `D.generated = ${NOW} + 600; render(false); flush()`);
    ok(c.n() === n + 1, `点预设后换一轮数据应重画：${c.n() - n}`);
  });
  t("timeline", "时间线：横向平移预览中缩放，锚点按当前窗口换算（#602 审查）", () => {
    const C = ovCtx(clone(OV), RR, "#/");
    const c = tlCount(C);
    run(C, "render(true); flush()");
    const g = run(C, "TL.g"), ev = o => ({deltaMode: 0, deltaX: 0, deltaY: 0, preventDefault() {}, ...o});
    c.L.wheel[0](ev({deltaX: 160, clientX: 600}));
    const r1 = run(C, "tlRange()"), anchor = (r1.t0 + r1.t1) / 2;
    ok(Math.abs(r1.t0 - g.t0) > 600, "横向滚动应平移了窗口");
    c.L.wheel[0](ev({ctrlKey: true, deltaY: 30, clientX: g.L + g.PW / 2}));
    const r2 = run(C, "tlRange()"), mid = (r2.t0 + r2.t1) / 2;
    ok(Math.abs(mid - anchor) < 2, `缩放应以光标处（当前窗口中点）为锚：差 ${Math.round(mid - anchor)} 秒`);
  });
  t("timeline", "时间线拖动防误选下方文字（#752）：鼠标 pointerdown 拦默认选区、触屏不拦、tlCover 禁选字", () => {
    const C = ovCtx(clone(OV), RR, "#/");
    const c = tlCount(C);
    run(C, "render(true); flush()");
    const mkEvt = (extra = {}) => {
      const ev = {button: 0, pointerType: "mouse", pointerId: 1, clientX: 400, prevented: false,
                  target: {closest: () => null}, preventDefault() { this.prevented = true; }, ...extra};
      return ev;
    };
    // 1) 鼠标按下时间线主体：应调用 preventDefault()，避免拖出边界选中下方文字
    const em = mkEvt();
    c.L.pointerdown[0](em);
    ok(em.prevented === true, "鼠标 pointerdown 应调用 preventDefault()");
    // 2) 拖动越过 4px：tlCover 罩子样式应包含 user-select:none 与 -webkit-user-select:none
    c.L.pointermove[0](mkEvt({clientX: 420}));
    const css = run(C, "TL.cv && TL.cv.style.cssText || ''");
    ok(css.includes("user-select:none") && css.includes("-webkit-user-select:none"), `tlCover 缺少禁选样式：${css}`);
    c.L.pointerup[0](mkEvt());
    // 3) 触屏 pointerdown：绝不调用 preventDefault()，保留 touch-action: pan-y 纵向滚动
    const et = mkEvt({pointerType: "touch"});
    c.L.pointerdown[0](et);
    ok(et.prevented === false, "触屏 pointerdown 不应调用 preventDefault()");
    c.L.pointerup[0](et);
    // 4) 点在时间线按钮上或右键：不调用 preventDefault()
    const eb = mkEvt({target: {closest: s => s.includes("[data-tz]") ? {} : null}});
    c.L.pointerdown[0](eb);
    ok(eb.prevented === false, "点在 [data-tz] 按钮上不应拦默认行为");
    const er = mkEvt({button: 2});
    c.L.pointerdown[0](er);
    ok(er.prevented === false, "右键 pointerdown 不应拦默认行为");
  });
};
