// 项目页主视图（project）、大量并行紧凑视图（compact）、收起行小方块（gsq）及项目页恶意/缺省快照检查。
"use strict";

module.exports = function register(ctx) {
  const {path, J, ok, t, ta, BAD, BADESC, raw, text, tips, clean, has, clone, pgSrc, ovHtml, pgHtml, OV, PJ, PJE, PJS, EVN, EVE, NOW, H, mkCtx, run, fire, leak, ADMIN_ME, pjCtx, el, app, page, accCtx} = ctx;

  /* ---------- 项目页 ---------- */
  let P;
  t("project", "正常快照渲染不报错、不漏 NaN/undefined，各块都在", () => {
    P = ctx.P = pjCtx(PJ, EVN); const h = app(P); clean(h, "项目页");
    for (const s of ["全部完成", "车道 1", "车道 2", "借 OWNER", "任务明细（12）", "alpha_*", "评估", "投稿截止", "<svg"]) has(h, s);
    has(h, "车道 2 还有 2 个任务不会在这台放行");                          // collect 的 host_cut 告警照常列在告警栏
    // 告警给谁看（#142）：红框与条数只算给用户的（host_cut 两边都要，列给用户的那句）；失败、空转、调 par 提示只给实验会话，
    // 收在红框下面默认折叠的「给实验会话的提示」里，不算告警数
    const box = h.slice(h.indexOf('<div class="alerts">'), h.indexOf("</div></div>", h.indexOf('<div class="alerts">')));
    has(box, "由实验会话换到别的在用主机", "红框里是给用户的那句（late_say）"); ok(!box.includes("labmon worker add"), "红框里不该有给会话的命令：" + box);
    for (const s of ["alpha_probe_s9", "GPU 利用率已 15 分钟", "并行窗口已占满"]) ok(!box.includes(s), "只给实验会话的进了红框：" + s);
    has(h, "⚠ 1 条告警", "告警数不算只给实验会话的");
    const ag = h.slice(h.indexOf('<details class="agal'), h.indexOf("</details>", h.indexOf('<details class="agal')));
    has(ag, "给实验会话的提示 3 条"); ok(!/<details class="agal[^>]*\bopen\b/.test(ag), "给实验会话的提示该默认折叠");
    for (const s of ["labmon queue retry srv-a jobs.txt --project proj-a --job alpha_probe_s9", "GPU 利用率已 15 分钟",
                     "labmon queue par srv-a jobs.txt 4 --project proj-a --root /data/a"]) has(ag, s, "折叠里该有：" + s);   // 调 par 提示（#671 PR3）
    ok(!ag.includes("不会在这台放行"), "两边都要的不该再进折叠");
    run(P, 'SS.set("agal", true); render()'); ok(/<details class="agal[^>]*\bopen\b/.test(app(P)), "展开过的重画后照旧展开");
    run(P, 'SS.set("agal", false); render()');
    ok(!h.includes("⇄"), "挪法图标已删（#671 PR4b）");
  });
  t("project", "会话的 wait 断了（#141）：wait_gone 只给用户，进红框、算告警数", () => {
    const msg = "实验会话 11-10 09:00 起没在挂 labmon wait：本项目还有任务没跑完，给会话的告警（失败、依赖卡住、借到卡等）送不到它。回到负责这个项目的会话，让它重挂 labmon wait";
    const Q = pjCtx({...PJ, alerts: [...PJ.alerts, {key: "wait_gone:1793600000", to: "user", msg}]}, EVN), h = app(Q); clean(h, "项目页");
    const box = h.slice(h.indexOf('<div class="alerts">'), h.indexOf("</div></div>", h.indexOf('<div class="alerts">')));
    has(box, "起没在挂 labmon wait"); has(h, "⚠ 2 条告警");
    const ag = h.slice(h.indexOf('<details class="agal'), h.indexOf("</details>", h.indexOf('<details class="agal')));
    ok(!ag.includes("没在挂 labmon wait"), "只给用户的不该进给会话的折叠");
  });
  t("project", "GPU 利用率（#51/#259/#665）：大字是近 10 分钟的吃满程度（保活按 0），≥ 4 卡走多机摘要模式、≤ 3 卡逐卡显示；没有 worker 数据的卡退回探针此刻值", () => {
    const h = app(P), i0 = h.lastIndexOf('<div class="kpi"', h.indexOf("GPU 利用率 · ")), kpi = h.slice(i0, h.indexOf('<div class="kpi"', i0 + 1));
    has(kpi, "GPU 利用率 · 4 卡 · 整机"); has(kpi, '65<small>% 近 10 分钟 平均');               // (88.4 + 0 + 90 + 80) / 4：srv-b 没有 busy，按探针此刻值逐卡补进平均（#54 审查）
    has(kpi, 'class="ch-band"', "≥ 4 卡应画包络带");
    has(kpi, "高 借 OWNER 90% · 低 srv-a·1 0%"); has(kpi, "本项目近 24 小时 63%");
    const tt = tips(kpi); has(tt, "近 10 分钟平均 65%"); has(tt, "其中 1 张卡没有 worker 数据"); has(tt, "保活按 0 算"); has(tt, "14.5 卡·时，平均把所用的卡用到 63%"); has(tt, "点击查看完整明细");
    run(P, 'openKpi("gpu")');
    const gMod = el(P, "kpi-modal-bd").innerHTML;
    has(gMod, "只有保活（顶到 99%）"); has(gMod, "GPU0"); has(gMod, "88%"); has(gMod, "近 10 分钟"); has(gMod, "90%"); has(gMod, "80%");
    run(P, "closeKpi()");
    // ≤ 3 卡保持逐卡展示
    const P3 = pjCtx({...PJ, hosts: PJ.hosts.filter(x => x.id !== "srv-h")}, EVN), h3 = app(P3);
    const k3 = h3.slice(h3.lastIndexOf('<div class="kpi"', h3.indexOf("GPU 利用率 · ")), h3.indexOf('<div class="kpi"', h3.lastIndexOf('<div class="kpi"', h3.indexOf("GPU 利用率 · ")) + 1));
    has(k3, "srv-a·0 88%"); has(k3, "srv-a·1 0%"); has(k3, "借 OWNER 90%"); ok(!k3.includes('class="ch-band"'), "≤ 3 卡不画包络带");
    has(h, '44%<span class="mut" style="font-weight:400"> 近 10 分钟</span>');                   // 主机小图
    // 大字是近 10 分钟（#665）；近 1 小时只进悬停，不满 1 小时写实际多久；worker 不满 10 分钟时大字写实际多久、悬停不另写 1 小时
    const u20 = run(P, "utilText({now: 0, m10: 0, h1: 4.2, cov: 1200, ka: 99})");
    ok(u20.span === "近 10 分钟" && u20.big === "0%" && u20.tip.includes("近 20 分钟 4%"), "起满 10 分钟：大字近 10 分钟，近 1 小时按实际多久进悬停：" + JSON.stringify(u20));
    has(u20.sub, "只有保活（顶到 99%）"); ok(!u20.sub.includes("4%"), "近 1 小时不进小字");
    const u5 = run(P, "utilText({now: 50, m10: 40, h1: 40, cov: 300})");
    ok(u5.span === "近 5 分钟" && u5.big === "40%" && !u5.tip.includes("近 5 分钟 40%\n近 5 分钟"), "worker 刚起不满 10 分钟该写实际多久：" + JSON.stringify(u5));
    const uh = run(P, "utilText({now: 50, m10: null, h1: 30, cov: 3600})");
    ok(uh.span === "近 1 小时" && uh.big === "30%", "近 10 分钟样本不够时退回近 1 小时：" + JSON.stringify(uh));
    const raw = run(P, "utilText(null, 55)"); ok(raw.span === "此刻" && raw.big === "55%" && raw.tip.includes("含保活"), "没有 worker 数据该退回探针此刻值并写明");
    // 多卡里有卡没有 worker 数据（#54 审查）：那张按探针此刻值算进平均，悬停写明，不把部分卡当整机
    const mix = run(P, "utilText(utilAvg([{now: 0, m10: 0, h1: 0, cov: 3600}, null], [0, 100]))");
    ok(mix.big === "50%" && mix.tip.includes("1 张卡没有 worker 数据"), "混合时该逐卡回退：" + JSON.stringify(mix));
    ok(run(P, "utilText(utilAvg([null], [40])).span") === "此刻", "全是探针值时按此刻写");
    ok(run(P, "utilText(utilAvg([{now: 30, m10: null, h1: null, cov: 20}]))").span === "此刻", "样本不够时不该冒充 10 分钟平均");
    ok(run(P, "utilText(null).big") === "—" && run(P, "utilMine(null)") === null, "没有数据该是空");
    // 本项目刚跑完、卡此刻空着（近 10 分钟平均还高）：不该说是别的项目在用（#54 审查：按此刻值判）
    const Q = pjCtx({...PJ, jobs: PJ.jobs.filter(j => j.status !== "running"), hosts: PJ.hosts.map(x => ({...x, gpus: (x.gpus || []).map(g => ({...g, util: 0})),
      busy: (x.busy || []).map(b => ({...b, now: 0, m10: 70, h1: 70}))}))}, EVN);
    ok(!app(Q).includes("是别的项目或进程在用"), "历史平均高、此刻空着也说别的项目在用");
    run(Q, "D.hosts[1].gpus[0].util = 60; render()"); has(app(Q), "是别的项目或进程在用");
    // 时间线主机行的浅底、利用率小图按 history 的 busy：前一半旧行没有 busy，不画
    ok(run(P, "HIST('srv-a').filter(r => r.busy).length") === 72, "history 的 busy 行数不对");
  });
  t("project", "单独打开的项目页顶栏有「管理」，链到工作台的管理抽屉；嵌在工作台里、file:// 打开时没有（#113）", () => {
    const top = app(P).split('class="project-feedback"')[0];
    has(top, `href="../../#/p/${PJ.id}/manage"`, "单独的项目页（看板服务上）");
    const E = mkCtx(pgSrc, PJ, {filename: "page.js", embed: true}); E.EVD = EVN; run(E, "EV = EVD; render()");
    ok(!app(E).includes("/manage"), "嵌在工作台里不该再有（工作台顶栏有）");
    const F = mkCtx(pgSrc, PJ, {filename: "page.js", protocol: "file:"}); F.EVD = EVN; run(F, "EV = EVD; render()");
    ok(!app(F).includes("/manage"), "file:// 打开的离线页不该有");
  });
  t("project", "顶栏“N 分钟未更新”按快照的 thresholds.stale_s 标红，与 labmon wait 的 collector_stale 同一门槛（#141）", () => {
    const top = ago => { const C = mkCtx(pgSrc, {...PJ, generated: NOW - ago}, {filename: "page.js"}); C.EVD = EVN; run(C, "EV = EVD; render()"); const h = app(C); return h.split('class="project-feedback"')[0]; };
    ok(PJ.thresholds.stale_s === 420, JSON.stringify(PJ.thresholds));
    ok(!top(6 * 60).includes("未更新"), "过了 stale_min（5 分钟）、没到实际门槛（7 分钟）不该标");
    has(top(8 * 60), "（8 分钟未更新）");
  });
  t("project", "容量一律 GiB（快照里挂载点的 *_gb 就是 GiB）；本机那一列去掉了（#164）", () => {
    const h = app(P), t2 = text(h);
    ok(!t2.includes("内存空闲"), "本机内存空闲还在");
    ok(!/\bGB\b/.test(t2), "正文里还有 GB：" + (/.{40}\bGB\b.{20}/.exec(t2) || [])[0]);
    ok(!t2.includes("内存空闲") && !t2.includes("交换 "), "项目页还有「本机」一栏");
    has(h, "余 787.6 GiB", "挂载点");
  });
  t("project", "KPI「全部完成」取快照的 all_done_ts，距里程碑的余量", () => {
    const h = app(P), end = run(P, `ts(${NOW + 7 * H})`);
    has(h, `<div class="v">${end}</div>`); has(h, `距投稿截止余 ${run(P, `dur(${3 * 86400 - 7 * H})`)}`);
    has(h, "1 条车道暂停，未计入");
  });
  t("project", "任务明细（全部）：预计时长、已用 / 实际、开始与结束按 tsNear", () => {
    run(P, 'SS.set("jobsOpen", true); LS.get = (k, d) => k === "filter" ? "all" : d; render()'); const h = app(P); clean(h, "任务明细");
    has(h, `<td class="r">${run(P, "dur(28.5 * 60)")}</td>`, "实际");
    has(h, `<td class="r hide-sm">${run(P, `tsNear(${NOW - 5 * H})`)}</td><td class="r">${run(P, `tsNear(${NOW - 4.5 * H})`)}</td>`, "开始 / 结束");
    has(h, `<td class="r">${run(P, "dur(120 * 60)")}</td>`, "已用"); has(h, `清单估时 ${run(P, "dur(300 * 60)")}，预计按同 tag alpha-train 近 11 个`, "估时提示");
    has(h, "被终止"); has(h, "暂停中");
    has(h, `<td class="r">—</td>`, "没有估时");
  });
  t("project", "任务明细计划项筛选条多类别自动换行（#337）：使用 .gfilt 标签组、保留色点与点击筛选、转义标签", () => {
    ok(/\.gfilt\s*\{[^}]*flex-wrap:\s*wrap[^}]*max-width:\s*100%/s.test(pgHtml), "page.html 应定义可换行的 .gfilt 样式");
    ok(/\.gfilt\s+button\s*\{[^}]*max-width:\s*100%[^}]*overflow-wrap:\s*anywhere/s.test(pgHtml), ".gfilt button 应限制最大宽度并允许超长词断行");
    const M = JSON.parse(JSON.stringify(PJ));
    M.groups = Array.from({length: 24}, (_, i) => ({
      id: `plan_${i}_`, label: i === 23 ? `超长计划项<tag>&"${"x".repeat(40)}` : `计划项 ${i + 1}`,
      color: i % 2 ? "#2f6fdd" : "#1D9E75", total: 1, done: 0, running: 0, failed: 0, queued: 1, ratios: [],
    }));
    M.jobs = M.groups.map((g, i) => ({
      id: `job_${i}`, est_min: 10, status: "queued", lane: M.lanes[0].id, hold: false, group: g.id, dur_min: 10,
    }));
    const A = pjCtx(M, EVN);
    run(A, 'SS.set("jobsOpen", true); render()');
    const h = app(A); clean(h, "多计划项任务明细");
    const i0 = h.indexOf('<div class="gfilt">'), i1 = h.indexOf("</div>", i0);
    ok(i0 >= 0 && i1 > i0, "计划项筛选条应使用 .gfilt 容器");
    const bar = h.slice(i0, i1);
    has(bar, '<button data-g="" class="on">全部计划项</button>', "默认选中全部计划项");
    const btns = [...bar.matchAll(/<button data-g="([^"]*)"/g)].map(m => m[1]);
    ok(btns.length === 25, `应有 1 个全部 + 24 个计划项按钮，实际 ${btns.length}`);
    has(bar, '<span class="dot" style="background:#2f6fdd"></span>', "应保留各组色点");
    has(bar, "超长计划项&lt;tag&gt;&amp;&quot;", "计划项标签应经 esc() 转义");
    ok(!bar.includes("<tag>"), "不能出现未转义标签");
    // 点击筛选某个计划项（#519：走 patchJobDetails 局部刷新 #jdet-body，不整页 rerender）
    const btn = {dataset: {g: "plan_5_"}, matches: s => s.includes("[data-g]"), closest(s) { return s.includes("[data-g]") ? this : null; }};
    fire(A, "click", btn);
    const body2 = el(A, "jdet-body").innerHTML; clean(body2, "筛选单计划项");
    ok(run(A, 'LS.get("gfilter", "")') === "plan_5_", "点击后应保存所选计划项筛选");
    has(body2, 'id="job-job_5"', "应保留所选计划项的任务");
    ok(!body2.includes('id="job-job_0"'), "其他计划项任务应被筛掉");
    // 点回全部计划项
    const allBtn = {dataset: {g: ""}, matches: s => s.includes("[data-g]"), closest(s) { return s.includes("[data-g]") ? this : null; }};
    fire(A, "click", allBtn);
    const body3 = el(A, "jdet-body").innerHTML;
    ok(run(A, 'LS.get("gfilter", "")') === "", "点回后应清空计划项筛选");
    has(body3, 'id="job-job_0"', "恢复后应显示全部计划项任务");
  });
  t("project", "已跑完的无编号车道（done_lane，#164）：KPI 标注已跑完数量、时间线默认折起可展开、任务明细折进 dlane-more", () => {
    const N = JSON.parse(JSON.stringify(PJ));
    N.lanes.push({id: "done/jobs/d.txt", label: "已跑完", host: "srv-a", type: "gpu_queue", stale: false, root: "/data/me/proj-a/done",
      queue: "jobs/d.txt", alive: false, managed: true, total: 2, done: 2, failed: 0, unfinished: 0, done_lane: true});
    N.jobs.push({id: "done_j1", est_min: 10, status: "done", start_ts: NOW - 2 * H, end_ts: NOW - 1.5 * H, lane: "done/jobs/d.txt", hold: false, group: "alpha_", dur_min: 10, actual_min: 30},
      {id: "done_j2", est_min: 10, status: "done", start_ts: NOW - 1.5 * H, end_ts: NOW - H, lane: "done/jobs/d.txt", hold: false, group: "alpha_", dur_min: 10, actual_min: 30});
    const A = pjCtx(N, EVN);
    run(A, 'SS.set("jobsOpen", true); LS.set("filter", "all"); render()');
    const h = app(A);
    has(h, "· 1 已跑完", "KPI 标出已跑完车道数");
    has(h, 'class="dlane-more"', "任务明细折起已跑完车道");
    has(h, "另有 1 条已跑完的车道（2 个任务）", "明细折叠汇总");
    run(A, "drawTimeline()");
    const tl1 = el(A, "tlbox").innerHTML;
    ok(!tl1.includes("done_j1"), "有未完成车道时时间线默认折起 done_lane");
    has(tl1, "另有 1 条已跑完的车道，显示", "时间线展开提示");
    run(A, 'LS.set("tlall", true); drawTimeline()');
    const tl2 = el(A, "tlbox").innerHTML;
    has(tl2, "done_j1", "点展开后显示已跑完车道");
    has(tl2, "收起已跑完与这段时间没有任务的车道", "展开后收起文案");
    // 第四轮主审意见 #2：点击时间线里的已跑完任务条时，必须同时展开外层 details.dlane-more，不能让目标行仍藏在折叠里
    run(A, 'LS.set("filter", "open"); render()');
    const jrect = {dataset: {id: "done_j1"}, matches: s => s.includes("rect.j"), closest(s) { return s.includes("rect.j") ? this : null; }};
    fire(A, "click", jrect);
    has(app(A), '<details class="dlane-more" open', "点击已跑完任务条应展开外层 dlane-more");
  });
  // 时间线上的依赖连线（depLines）：[[等的, 等它的, 类名]]
  const depOf = html => [...html.matchAll(/<g class="dl([^"]*)" data-a="([^"]*)" data-b="([^"]*)"/g)].map(m => [m[2], m[3], m[1].trim().split(" ").filter(Boolean)]);
  t("project", "依赖：时间线从本项目等的任务结束连一条线到它开始，悬停写等谁（别的项目的只写在悬停里），图例有依赖", () => {
    const A = pjCtx(PJ, EVN); app(A); run(A, "drawTimeline()");
    const tl = el(A, "tlbox").innerHTML, ds = depOf(tl);
    ok(ds.length === 1 && ds[0][0] === "alpha_train_s1" && ds[0][1] === "alpha_train_s3", `依赖连线应只有 1 条（alpha_train_s1 → alpha_train_s3），实际 ${JSON.stringify(ds)}`);
    ok(!ds[0][2].includes("k"), "同一车道上的依赖平时不该画（清单顺序已说明先后）");
    ok(tl.indexOf('<g class="dl') < tl.indexOf('class="j"'), "连线要压在任务条下面");
    has(tips(tl), "等 alpha_train_s1、proj-b 的 beta_eval_s7 跑完才开始", "任务条悬停");
    has(el(A, "tlkey").innerHTML, "依赖（after=）", "图例");
    // 前置都已满足（worker 不带 wait，#587）：连线照画，悬停与任务明细不写“等”
    const M = JSON.parse(JSON.stringify(PJ)); M.jobs.forEach(j => { delete j.wait; delete j.after; });
    const C = pjCtx(M, EVN); app(C); run(C, "drawTimeline()");
    const tc = el(C, "tlbox").innerHTML;
    ok(depOf(tc).length === 1, "前置满足后依赖连线照画");
    ok(!tips(tc).includes("跑完才开始"), "前置都满足了悬停不该再写等谁"); has(tips(tc), "依赖 alpha_train_s1、proj-b 的 beta_eval_s7", "悬停改写依赖谁");
    const jd = run(C, `jobOutCell(D.jobs.find(j => j.id === "alpha_train_s3")).txt`);
    ok(!String(jd).startsWith("等 "), "前置都满足了任务明细不该写等 X：" + jd);
    const N = JSON.parse(JSON.stringify(PJ)); N.jobs.forEach(j => delete j.deps);
    const B = pjCtx(N, EVN); app(B); run(B, "drawTimeline()");
    ok(!el(B, "tlbox").innerHTML.includes('class="dl') && !el(B, "tlkey").innerHTML.includes("依赖（after=）"), "没写依赖时不画连线、不列图例");
  });
  t("project", "依赖多、跨两台主机（#111）：平时只画跨车道、不能经别的依赖推出来的；悬停一格只高亮它的上下游", () => {
    const A = pjCtx(J("project_deps.json"), EVN); clean(app(A), "依赖多");
    run(A, `TL.v = {a: ${-10 * H}, b: ${8 * H}}; drawTimeline()`);
    const tl = el(A, "tlbox").innerHTML, ds = depOf(tl), cls = (a, b) => (ds.find(x => x[0] === a && x[1] === b) || [, , null])[2];
    clean(tl, "依赖多的时间线");
    ok(ds.length === 39, `39 条 after= 都该进图（平时藏起来的高亮时用），实际 ${ds.length}`);
    const tr = [1, 2, 3, 4, 5, 6, 7];
    const key = [...tr.map(i => `dp_prep2>dp_tr${i}`), ...tr.map(i => `dp_ev${i}>dp_merge`), "dp_merge>dp_report", "dp_side_a>dp_side_b"].sort();
    const got = ds.filter(x => x[2].includes("k")).map(x => x[0] + ">" + x[1]).sort();
    ok(JSON.stringify(got) === JSON.stringify(key), `平时画的应是跨车道的关键边，实际 ${got.join(" ")}`);
    ok(!cls("dp_prep", "dp_prep2").includes("k"), "同一车道前后相连的不该画");
    for (const i of tr) {
      ok(!cls(`dp_tr${i}`, `dp_ev${i}`).includes("k"), "同一车道的不该画");
      ok(!cls("dp_prep", `dp_tr${i}`).includes("k") && cls("dp_prep", `dp_tr${i}`).includes("t"), "传递边（prep → prep2 → tr）不该画");
      ok(!cls("dp_prep2", `dp_ev${i}`).includes("k"), "经跨车道的依赖再加车道顺序推得出来的不该画");
    }
    ok(!tl.includes(' on"') && !el(A, "tlbox").classList.contains("dh"), "没悬停时不该有高亮");
    ok(run(A, "depChain('dp_prep')") !== null && run(A, "depChain('alpha_train_s0')") === null, "没有上下游的格不高亮");
    run(A, "DEPH.id = 'dp_tr3'; drawTimeline()");
    const hl = el(A, "tlbox").innerHTML, hs = depOf(hl);
    ok(el(A, "tlbox").classList.contains("dh"), "悬停后 #tlbox 该加 dh");
    const onJ = [...hl.matchAll(/<g class="jg on" data-j="([^"]*)"/g)].map(m => m[1]).sort();
    const chain = ["dp_ev3", "dp_merge", "dp_prep", "dp_prep2", "dp_report", "dp_tr3"];
    ok(JSON.stringify(onJ) === JSON.stringify(chain), `高亮的格应是 dp_tr3 的上下游，实际 ${onJ.join(" ")}`);
    const onE = hs.filter(x => x[2].includes("on")).map(x => x[0] + ">" + x[1]).sort();
    const want = ["dp_ev3>dp_merge", "dp_merge>dp_report", "dp_prep2>dp_tr3", "dp_prep>dp_prep2", "dp_tr3>dp_ev3"].sort();
    ok(JSON.stringify(onE) === JSON.stringify(want), `高亮的线应只是这条链上的（传递边不算），实际 ${onE.join(" ")}`);
    ok(hl.includes('<g class="jg" data-j="dp_tr4"') && hl.includes('<g class="jg" data-j="dp_side_a"'), "链外的格不该高亮");
    run(A, "DEPH.id = null; drawTimeline()");
    ok(!el(A, "tlbox").classList.contains("dh"), "移开后取消高亮");
  });
  t("project", "时间线悬停提示自适应避让依赖线与视口边界（#362）", () => {
    const A = pjCtx(J("project_deps.json"), EVN); app(A);
    run(A, `TL.v = {a: ${-10 * H}, b: ${8 * H}}; drawTimeline()`);
    // 1) 项目页依赖链：dp_prep2 的下游与高亮折线分布在右下方，悬停时应自适应避开默认右下象限且不越界
    const res = run(A, `(() => {
      const prevW = innerWidth, prevH = innerHeight, prevQs = document.querySelector;
      innerWidth = 1200; innerHeight = 800;
      TIP.offsetWidth = 220; TIP.offsetHeight = 80;
      document.querySelector = s => s === "#tlbox svg" ? {getBoundingClientRect: () => ({left: 0, top: 260})} : prevQs.call(document, s);
      try {
        DEPH.id = "dp_prep2"; DEPH.ch = depChain("dp_prep2");
        const p = DEPH.pos.dp_prep2, e = {clientX: Math.round(p.x1), clientY: Math.round(260 + p.y)};
        const el = {closest: s => s === "#tlbox [data-j]" ? {dataset: {j: "dp_prep2"}} : null};
        const av = depAvoid(e, el);
        showTip(e, "dp_prep2", el);
        const x = parseFloat(TIP.style.left), y = parseFloat(TIP.style.top);
        // 精确象限避让：右下被占选右上，右下+右上都被占选左上，无避让贴边不越界
        const prevAv = TIPS.avoid;
        TIPS.avoid = () => [{x0: 410, y0: 310, x1: 660, y1: 420, w: 2}];
        showTip({clientX: 400, clientY: 300}, "t1", null);
        const r1 = [parseFloat(TIP.style.left), parseFloat(TIP.style.top)];
        TIPS.avoid = () => [{x0: 410, y0: 190, x1: 660, y1: 420, w: 2}];
        showTip({clientX: 400, clientY: 300}, "t2", null);
        const r2 = [parseFloat(TIP.style.left), parseFloat(TIP.style.top)];
        TIPS.avoid = null;
        showTip({clientX: 1180, clientY: 780}, "t3", null);
        const r3 = [parseFloat(TIP.style.left), parseFloat(TIP.style.top)];
        TIPS.avoid = prevAv;
        return {avN: av ? av.length : 0, e, x, y, r1, r2, r3};
      } finally {
        innerWidth = prevW; innerHeight = prevH; document.querySelector = prevQs;
      }
    })()`);
    ok(res.avN > 0, "有依赖链时 depAvoid 应返回高亮折线与关联块避让矩形");
    ok(res.x >= 4 && res.x + 220 <= 1196 && res.y >= 4 && res.y + 80 <= 796, `提示框越界：${JSON.stringify(res)}`);
    ok(res.y !== res.e.clientY + 14 || res.x !== res.e.clientX + 12, `右下有依赖线时不应仍停在默认右下角：${JSON.stringify(res)}`);
    ok(res.r1[0] > 400 && res.r1[1] < 300, `右下被挡应切到右上，实际 ${JSON.stringify(res.r1)}`);
    ok(res.r2[0] < 400 && res.r2[1] < 300, `右侧上下都被挡应切到左上，实际 ${JSON.stringify(res.r2)}`);
    ok(res.r3[0] >= 4 && res.r3[0] + 220 <= 1196 && res.r3[1] >= 4 && res.r3[1] + 80 <= 796, `贴边时应不越界，实际 ${JSON.stringify(res.r3)}`);
  });
  t("project", "时间线依赖悬停在移出文档/窗口失焦时清除，且平移后 depAvoid 含 TL.dx 偏移（#752）", () => {
    const A = pjCtx(J("project_deps.json"), EVN); app(A);
    run(A, `TL.v = {a: ${-10 * H}, b: ${8 * H}}; drawTimeline()`);
    // 1) mouseleave 清除 depHover
    run(A, 'depHover("dp_prep2")');
    ok(run(A, "DEPH.id") === "dp_prep2" && el(A, "tlbox").classList.contains("dh"), "悬停依赖任务应点亮 .dh");
    run(A, "(document.documentElement.on.mouseleave || []).forEach(fn => fn())");
    ok(run(A, "DEPH.id") === null && !el(A, "tlbox").classList.contains("dh"), "documentElement mouseleave 应清除依赖高亮");
    // 2) window blur 清除 depHover
    run(A, 'depHover("dp_prep2")');
    ok(el(A, "tlbox").classList.contains("dh"), "再次悬停应点亮 .dh");
    run(A, "(winOn.blur || []).forEach(fn => fn())");
    ok(run(A, "DEPH.id") === null && !el(A, "tlbox").classList.contains("dh"), "window blur 应清除依赖高亮");
    // 3) 平移 TL.dx 后，depAvoid 返回的所有避让矩形 x0/x1 均加上 TL.dx 偏移
    const diff = run(A, `(() => {
      const prevQs = document.querySelector, prevDx = TL.dx;
      document.querySelector = s => s === "#tlbox svg" ? {getBoundingClientRect: () => ({left: 10, top: 200})} : prevQs.call(document, s);
      try {
        const el = {closest: s => s === "#tlbox [data-j]" ? {dataset: {j: "dp_prep2"}} : null};
        TL.dx = 0; const a0 = depAvoid({}, el);
        TL.dx = -125; const a1 = depAvoid({}, el);
        return {n0: a0.length, n1: a1.length, ok: a0.every((r, i) => Math.abs((a1[i].x0 - r.x0) - (-125)) < 1e-6 && Math.abs((a1[i].x1 - r.x1) - (-125)) < 1e-6)};
      } finally {
        TL.dx = prevDx; document.querySelector = prevQs;
      }
    })()`);
    ok(diff.n0 > 0 && diff.n0 === diff.n1 && diff.ok, `平移后 depAvoid 坐标应带 TL.dx 偏移：${JSON.stringify(diff)}`);
  });
  t("project", "时间线长等待与多前置依赖提示去重截断且不撑满屏（#362）", () => {
    const N = JSON.parse(JSON.stringify(PJ));
    const lane = N.lanes[0];
    const j0 = N.jobs.find(j => j.lane === lane.id && j.status === "done");
    const j1 = N.jobs.find(j => j.lane === lane.id && j.status === "running");
    // 构造明确空档：j0 结束后隔 2 小时 j1 才开始
    j0.start_ts = NOW - 5 * H; j0.end_ts = NOW - 4 * H;
    j1.start_ts = NOW - 2 * H; j1.eta_ts = NOW + H;
    // 给排队任务设置 6 个前置依赖（含 1 个重复）
    const jq = N.jobs.find(j => j.status === "queued");
    jq.deps = jq.wait = ["job_a", "job_b", "job_c", "job_d", "job_e", "job_f", "job_a"].map(n => [N.id, n]);
    const ev = JSON.parse(JSON.stringify(EVN));
    ev.events = {[lane.host]: []};
    // 8 条重复的长前置等待事件（同一任务、同一原因，不同时间戳）+ 7 条不同的等待事件
    for (let i = 0; i < 8; i++) {
      ev.events[lane.host].push({t: NOW - 3.9 * H + i * 300, kind: "wait", root: lane.root, queue: lane.queue, name: "train_s9",
        why: "等 dep_1、dep_2、dep_3、dep_4、dep_5、dep_6 跑完（预计 12-01 18:00）"});
    }
    for (let i = 0; i < 7; i++) {
      ev.events[lane.host].push({t: NOW - 3.5 * H + i * 200, kind: "wait", root: lane.root, queue: lane.queue, name: `other_${i}`,
        why: `等显存空出（轮次 ${i}）`});
    }
    const A = pjCtx(N, ev); app(A);
    run(A, `TL.v = {a: ${-6 * H}, b: ${3 * H}}; drawTimeline()`);
    const tp = tips(el(A, "tlbox").innerHTML);
    has(tp, "等 job_a、job_b、job_c 等 6 个前置 跑完才开始", "任务条多前置依赖应去重并截断");
    ok(!tp.includes("job_d"), "被截断的前置任务名不应完整展开");
    has(tp, "等 dep_1、dep_2、dep_3 等 6 个前置 跑完", "空档等待原因中的长前置列表应截断");
    ok(!tp.includes("dep_4"), "空档等待原因中被截断的前置不应展开");
    has(tp, "（共 8 次）", "同原因重复等待事件应去重合并并标次数");
    has(tp, "其余 3 条已略", "超过 5 条的空档等待列表应折叠并注明剩余条数");
    for (const [html, what] of [[pgHtml, "项目页"], [ovHtml, "工作台"]]) {
      ok(/#tip\s*\{[^}]*max-height:\s*min\(72vh,\s*520px\)/.test(html) && /#tip\s*\{[^}]*overflow-y:\s*auto/.test(html), what + " #tip 缺少放宽高度与纵向滚动样式");
      ok(/#tip\.pin\s*\{[^}]*pointer-events:\s*auto/.test(html), what + " 缺少 #tip.pin 交互可滚动样式");
    }
  });
  t("project", "占位任务写了 after=：卡片写预计放行、提示写等谁，时间线与 KPI 不再说按估时猜；没写的照旧", () => {
    const A = pjCtx(PJ, EVN), h = app(A), tp = tips(h), who = "等 alpha_train_s1、proj-b 的 beta_eval_s7 跑完";
    has(h, `已等 <b>${run(A, "dur(30 * 60)")}</b> · 预计 ${run(A, `tsNear(${NOW + H})`)} 放行`, "运行中卡片");
    has(tp, `预计 ${run(A, `ts(${NOW + H})`)} 放行（${who}；放不放仍看它自己的条件）`, "卡片提示");
    run(A, "drawTimeline()"); const tl = tips(el(A, "tlbox").innerHTML);
    has(tl, `（${who}）`, "时间线"); has(tp, "含暂停任务，按它等的任务预计结束算", "KPI"); ok(!(tp + tl).includes("按估时猜"), "还写着按估时猜");
    const N = JSON.parse(JSON.stringify(PJ)), j = N.jobs.find(x => x.id === "hold_until_data");
    Object.assign(j, {deps: undefined, dur_min: null, dur_src: null, eta_source: "暂停（等条件放行，时长按估时猜）", eta_ts: NOW, remaining_min: 0});
    const B = pjCtx(N, EVN), hb = app(B), tb = tips(hb); clean(hb, "没写 after=");
    run(B, "drawTimeline()"); has(tb, "含暂停任务，没写 after= 的时长按估时猜", "KPI"); has(tips(el(B, "tlbox").innerHTML), "（时长按估时猜）", "时间线"); ok(!hb.includes(" 放行</span>"), "没写 after= 的不该写预计放行");
  });
  t("project", "运行中的条上百分比是现在线在条上的位置，不是当前这段的步数（Issue #33）", () => {
    const N = JSON.parse(JSON.stringify(PJ)), j = N.jobs.find(x => x.id === "alpha_train_s1");
    // 真数据里的多段任务：当前这段 500/7820（6%），预计结束按估时 − 已用，已用 138 分钟、还剩 119 分钟，现在线在条上 54% 处
    Object.assign(j, {progress: [500, 7820], start_ts: NOW - 138 * 60, elapsed_min: 138, dur_min: 257, remaining_min: 119, eta_ts: NOW + 119 * 60,
      eta_source: "估时（多段任务，进度只算当前这段）"});
    const A = pjCtx(N, EVN); run(A, "drawTimeline()"); const tl = el(A, "tlbox").innerHTML;
    has(tl, ">train_s1 · 54%<", "条上百分比"); ok(!tl.includes(">train_s1 · 6%<"), "条上还写着这一段的步数比例");
    has(tips(tl), "进度 500/7820\n预计 4.3 小时\n预计结束依据：估时（多段任务，进度只算当前这段）", "悬停写步数与依据，依据不紧挨着估时");
    // 没有进度行也没有估时：预计结束就是现在，不能写成 100%；进度到头的照写 100%
    Object.assign(j, {progress: null, dur_min: null, start_ts: NOW - 5 * 3600, eta_ts: NOW, remaining_min: 0, eta_source: "无估时"});
    const B = pjCtx(N, EVN); run(B, "drawTimeline()"); const tb = el(B, "tlbox").innerHTML;
    has(tb, ">train_s1 · 无估时<", "无估时"); ok(!tb.includes("· 100%"), "无估时写成了 100%");
    Object.assign(j, {progress: [100, 100], dur_min: 257, eta_source: "近期速度"});
    const C = pjCtx(N, EVN); run(C, "drawTimeline()"); has(el(C, "tlbox").innerHTML, ">train_s1 · 100%<", "进度到头");
    ok(!tips(app(C)).includes("ETA 依据"), "运行中卡片还写着 ETA 依据");
  });
  t("project", "时间线按主机分组：主机一行表头（利用率、事件都在里面），车道单行缩进，条上去掉自动分组的前缀", () => {
    const A = pjCtx(PJ, EVN); run(A, `TL.v = {a: ${-3 * H}, b: ${12 * H}}; drawTimeline()`);     // 固定 15 小时的视图：条宽与下面省略的写法对得上
    const tl = el(A, "tlbox").innerHTML, labs = [...tl.matchAll(/<text class="lab"[^>]*>(.*?)<\/text>/g)].map(m => m[1]);
    ok(JSON.stringify(labs) === JSON.stringify(["srv-a", "车道 1 · q1", "车道 2 · q2", "借 OWNER", "车道 1 · b2", "srv-h", "车道 1 · h"]), JSON.stringify(labs));   // 算力池不是主机，不画一行（#89）
    ok(!tl.includes("GPU 利用率") && !tl.includes(" 事件<") && !tl.includes("同机别的项目<"), "还有单独的利用率、事件行或主机前缀");
    ok((tl.match(/stroke-opacity="\.4"/g) || []).length === 2, "三组之间该各有一条分隔线");
    has(tl, ">train_s1 · 44%<", "条上去掉 alpha_"); has(tl, ">⏸ unt…ata<", "占位任务"); has(tips(tl), "alpha_train_s1", "悬停是全名");
    ok(!tl.includes('r="2.5"'), "图上只有一个计划项时不该画计划项圆点");
    run(A, 'TL.v = null; LS.set("tl", "week"); drawTimeline()');
    ok((el(A, "tlbox").innerHTML.match(/r="2.5"/g) || []).length === 3, "7 天里 srv-a 车道 1 跑了 probe、alpha，借 OWNER 车道 1 跑了 eval");
  });
  t("project", "#147 并行清单：车道名后标「并行 k/N」，同时在跑与排队的重叠格分道画（一行变高），串行车道照旧一道", () => {
    const N = JSON.parse(JSON.stringify(PJ)), ld = "sw/jobs/sweep.txt", base = N.lanes[0];
    N.lanes.push({...base, id: ld, label: "车道 3", root: "/data/me/proj-a/sw", queue: "jobs/sweep.txt", alive: true, paused: null, held: null, waiting: null, stuck: null,
      par: 3, running_n: 2, total: 4, done: 0, failed: 0, unfinished: 4, eta_ts: NOW + 600});
    const job = (i, st, kw) => ({id: `sweep_s${i}`, est_min: 8, status: st, lane: ld, hold: false, group: null, dur_min: 8, dur_src: "清单估时", ...kw});
    N.jobs.push(job(1, "running", {start_ts: NOW - 360, elapsed_min: 6, speed: [], eta_source: "清单估时", remaining_min: 2, eta_ts: NOW + 120}),
                job(2, "running", {start_ts: NOW - 180, elapsed_min: 3, speed: [], eta_source: "清单估时", remaining_min: 5, eta_ts: NOW + 300}),
                job(3, "queued", {plan_start_ts: NOW + 120, eta_ts: NOW + 600}), job(4, "queued", {plan_start_ts: NOW + 300, eta_ts: NOW + 780}));
    const A = pjCtx(N, EVN); run(A, `TL.v = {a: ${-1 * H}, b: ${1 * H}}; drawTimeline()`);
    const tl = el(A, "tlbox").innerHTML; clean(tl, "时间线");
    const labs = [...tl.matchAll(/<text class="lab"[^>]*>(.*?)<\/text>/g)].map(m => m[1]);
    ok(labs.includes("车道 3 · sweep"), JSON.stringify(labs));                     // 分了两道：「并行 2/3」写在车道名下面一行
    has(tl, ">并行 2/3</text>", "车道名下面的并行 k/N");
    N.jobs = N.jobs.filter(j => j.id !== "sweep_s2" && j.id !== "sweep_s4"); N.lanes[N.lanes.length - 1].running_n = 1;
    const B = pjCtx(N, EVN); run(B, `TL.v = {a: ${-1 * H}, b: ${1 * H}}; drawTimeline()`);
    const lb = [...el(B, "tlbox").innerHTML.matchAll(/<text class="lab"[^>]*>(.*?)<\/text>/g)].map(m => m[1]);
    ok(lb.includes("车道 3 · sweep（并行 1/3）"), "只有一道时接在车道名后面：" + JSON.stringify(lb));
    has(tips(tl), "并行清单：同时最多 3 行，此刻在跑 2 行", "行名的悬停");
    const P2 = run(A, `(() => { const l = D.lanes.find(x => x.id === ${JSON.stringify(ld)}); const p = parPack(l, rowJobs(l, l.host)); return [p.n, ...["sweep_s1", "sweep_s2", "sweep_s3", "sweep_s4"].map(i => p.k.get(parKey({lane: l.id, id: i})))]; })()`);
    ok(JSON.stringify(P2) === JSON.stringify([2, 0, 1, 0, 1]), "两格同时在跑分两道、后面的接在先空出的那道：" + JSON.stringify(P2));
    ok(run(A, `parPack(D.lanes[0], rowJobs(D.lanes[0], D.lanes[0].host)).n`) === 1, "串行车道该只有一道");
  });
  t("project", "#100 清单搬走后原主机在跑完的那一格：画在原主机下另起一行（只画那一格），登记所在主机那行不画它；运行中与明细标「在 X 上跑完」", () => {
    const A = pjCtx(J("project_moved.json"), EVN); run(A, `TL.v = {a: ${-3 * H}, b: ${12 * H}}; drawTimeline()`);
    const tl = el(A, "tlbox").innerHTML, labs = [...tl.matchAll(/<text class="lab"[^>]*>(.*?)<\/text>/g)].map(m => m[1]);
    ok(JSON.stringify(labs) === JSON.stringify(["srv-a", "车道 1 · q1", "车道 2 · q2", "车道 1 · b2（在这台跑完）", "借 OWNER", "车道 1 · b2", "srv-h", "车道 1 · h",
      "srv-z", "车道 1 · b2（在这台跑完）"]), JSON.stringify(labs));
    clean(tl, "时间线");
    const rows = tl.split('stroke-opacity=".4"'), at = id => rows.findIndex(r => r.includes(`data-id="${id}"`));
    ok(at("alpha_eval_s5") === 0 && at("alpha_train_s1") === 0, "alpha_eval_s5 该画在 srv-a 那组：" + at("alpha_eval_s5"));
    ok(at("alpha_eval_s4") === rows.length - 1, "主机表里没有的 srv-z 另起一组：" + at("alpha_eval_s4"));
    ok((tl.match(/data-id="alpha_eval_s5"/g) || []).length === 1, "这一格只该画一次（登记所在的 srv-b 那行不画）");
    has(tips(tl), "在 srv-a 上跑完（清单已搬到 借 OWNER）", "条的悬停");
    has(tips(tl), "这一格是登记搬走前 srv-a（A6000） 放行的，在这台跑完", "行名的悬停");
    const h = app(A); clean(h, "项目页");
    has(h, "借 OWNER 车道 1 · b2（在 srv-a 上跑完）", "运行中卡片");
    run(A, 'SS.set("jobsOpen", true); render()'); has(app(A), '<span class="sm mut nw">在 srv-a 上跑完</span>', "任务明细"); has(app(A), "在 srv-z 上跑完", "任务明细");
  });
  t("project", "#108 车道名的清单名长、计划项多：左栏按行名放宽，放不下时留住「车道 N」与清单名末段，圆点收成个数，悬停是全名", () => {
    const A = pjCtx(J("project_longq.json"), EVN), labs = () => [...el(A, "tlbox").innerHTML.matchAll(/<text class="lab"[^>]*>(.*?)<\/text>/g)].map(m => m[1]);
    for (const w of [1200, 375, 330]) {
      el(A, "tlbox").clientWidth = w; run(A, 'TL.v = null; LS.set("tl", "week"); drawTimeline()');
      const tl = el(A, "tlbox").innerHTML, L = run(A, "TL.g.L"), ls = labs(), a = ls.find(x => x.startsWith("车道 1")), b = ls.find(x => x.startsWith("车道 2"));
      ok(L > (w < 600 ? 82 : 116) && L <= (w < 600 ? 128 : 200), w + " 宽左栏该放宽到上限之内：" + L);
      const e = w > 340 ? "part0" : "0";     // 手机宽（330）最窄：至少留住序号
      ok(a && a.endsWith(e + "7") && b && b.endsWith(e + "8") && a.startsWith("车道 1") && b.startsWith("车道 2"), w + " 宽车道名该留住「车道 N」与清单名的末段：" + JSON.stringify(ls));
      if (w > 600) ok(a.startsWith("车道 1 · gpu") && b.startsWith("车道 2 · cpu"), "宽屏车道名该留住「车道 N · 」与 gpu/cpu：" + JSON.stringify(ls));
      ok(ls.every(x => run(A, `textW(${JSON.stringify(x)})`) <= L - 18), w + " 宽车道名超出了左栏：" + JSON.stringify(ls));
      has(tl, '<text x="', "圆点收成个数"); ok(/fill:var\(--muted\)">4<\/text>/.test(tl), w + " 宽车道 1 跑了四个计划项，该收成一个点加 4");
      has(tips(tl), "车道 1 · gpu_srvx_sweep_part07", "悬停是全名");
    }
    el(A, "tlbox").clientWidth = 900; run(A, 'drawTimeline()');
    ok(run(A, 'laneFit({label: "车道 2", queue: "q.txt"}, 200)') === "车道 2 · q", "放得下照原样");
  });
  t("project", "fit：缺省从尾部截，mid 省略中间，字符串是原样留着的前缀", () => {
    ok(run(P, 'fit("p1_cifar_vit_wu_nz_exampleb_s42_memfix", 120)') === "p1_cifar_vit_wu_nz…");
    ok(run(P, 'fit("p1_cifar_vit_wu_nz_exampleb_s42_memfix", 120, true)') === "p1_cifar_…42_memfix");
    ok(run(P, 'fit("短", 120, true)') === "短" && run(P, 'fit("abc", 100, "proj-b ")') === "proj-b abc");
    ok(run(P, 'fit("beta_eval_s8_long_name", 60, "proj-b ")') === "proj-b b…e");
  });
  t("project", "hostBands：换容器只按带 started 的事件画，掉线区间、drain 与约定归还的区间", () => {
    const a = run(P, 'hostBands("srv-a")'), b = run(P, 'hostBands("srv-b")');
    const rs = a.ticks.filter(x => x.k === "restart"); ok(rs.length === 1 && rs[0].t === NOW - 9.45 * H, JSON.stringify(rs));
    ok(a.iv.some(x => x.k === "down" && x.t0 === NOW - 10 * H && x.t1 === NOW - 9.5 * H), JSON.stringify(a.iv));
    ok(a.iv.some(x => x.k === "drain" && x.t0 === NOW - 5 * H && x.t1 === NOW - 4 * H), JSON.stringify(a.iv));
    ok(a.ticks.filter(x => x.k === "renew").length === 4, "续租、重新拉起、作废、中断各一个刻度：" + JSON.stringify(a.ticks.map(x => x.short)));
    ok(!b.iv.some(x => x.k === "deadline"), "约定归还在到点之前不该画成区间：" + JSON.stringify(b.iv));
    ok(!leak(JSON.stringify([a, b])));
  });
  t("project", "#103 借来的主机过了约定时间：约定归还与到点自动下的 drain 并成一条「约定归还 → 跑完就还」，画到在跑的预计跑完，标签不叠", () => {
    const A = pjCtx(J("project_overdue.json"), J("events_overdue.json")), cut = NOW - 30 * 60;
    const b = run(A, 'hostBands("srv-b")').iv.filter(x => x.k !== "nospan");
    ok(b.length === 1 && b[0].k === "ret" && b[0].t0 === cut && b[0].t1 === NOW + 15 * 60, JSON.stringify(b));
    ok(b[0].short === "约定归还 → 跑完就还", b[0].short);
    has(b[0].text, `约定 ${run(A, `ts(${cut})`)} 还给 OWNER：到点不再放新任务`, "悬停写约定");
    has(b[0].text, "到了约定时间：不再放新任务，正在跑的跑完就还给 OWNER", "悬停写跑完就还"); has(b[0].text, `预计 ${run(A, `ts(${NOW + 15 * 60})`)} 跑完归还`);
    // 用户先点了「跑完就还」、后到约定时间：仍是一条，先写跑完就还
    const r = run(A, `(() => { const E0 = EV; EV = {...EV, events: {...EV.events, "srv-b": [...EV.events["srv-b"].slice(0, 2),
        {t: ${NOW - 2 * H + 30}, kind: "override", msg: "临时指令：drain 主机", act: "add", okind: "drain", target: null, until: null, at: ${NOW - 2 * H + 30}},
        {t: ${NOW - 2 * H + 31}, kind: "borrow", act: "return", now: false, host: "srv-b", msg: "要还"}]}};
      const b = hostBands("srv-b").iv.filter(x => x.k !== "nospan"); EV = E0; return b.map(x => [x.k, x.t0, x.short]); })()`);
    ok(JSON.stringify(r) === JSON.stringify([["ret", NOW - 2 * H + 30, "跑完就还 · 约定 " + run(A, `tsHM(${cut})`)]]), JSON.stringify(r));
    // 主机行底边：两条带起点重叠时只写一个标签（别的指令同理）
    for (const w of [1200, 375]) {
      el(A, "tlbox").clientWidth = w; run(A, `TL.v = {a: ${-3 * H}, b: ${H}}; EV.events["srv-b"].push({t: ${cut + 100}, kind: "override", msg: "x", act: "add", okind: "pause", target: "proj-a", until: null, at: ${cut + 100}}); drawTimeline()`);
      const tl = el(A, "tlbox").innerHTML, xs = [...tl.matchAll(/<text x="([\d.]+)" y="[\d.]+" style="font-size:9.5px[^>]*>(.*?)<\/text>/g)].map(m => [+m[1], m[2]]);
      ok(xs.some(([, t]) => t.startsWith("约定归")), w + " 宽缺约定归还的标签：" + JSON.stringify(xs));
      ok(!xs.some(([, t]) => t === "drain"), w + " 宽不该再有单独的 drain 标签：" + JSON.stringify(xs));
      const sorted = xs.sort((a, b) => a[0] - b[0]);
      ok(sorted.every(([x, t], i) => !i || x >= sorted[i - 1][0] + run(A, `textW(${JSON.stringify(sorted[i - 1][1])})`)), w + " 宽标签叠在一起：" + JSON.stringify(xs));
      run(A, 'EV.events["srv-b"].pop()');
    }
  });
  t("project", "#96 hostBands：项目级的暂停（glob）与这台单独下的各自配对，撤一个不关另一个的区间（Codex P2）", () => {
    const r = run(P, `(() => { const E0 = EV; EV = {...EV, events: {...EV.events, "srv-a": [
        {t: ${NOW - 3 * H}, kind: "override", msg: "全局暂停", act: "add", okind: "pause", target: "proj-a", glob: true},
        {t: ${NOW - 2 * H}, kind: "override", msg: "单台暂停", act: "add", okind: "pause", target: "proj-a"},
        {t: ${NOW - H}, kind: "override", msg: "撤单台", act: "rm", okind: "pause", target: "proj-a"},
        {t: ${NOW - 0.5 * H}, kind: "borrow_return", msg: "还了"}]}};
      const b = hostBands("srv-a"); EV = E0; return b.iv.filter(x => x.k === "pause").map(x => [x.t0, x.t1, !!x.open]); })()`);
    // 归还只关这台的指令（finish 删的是这台的文件），项目级的照旧开着（Codex 审查）
    ok(JSON.stringify(r) === JSON.stringify([[NOW - 2 * H, NOW - H, false], [NOW - 3 * H, NOW, true]]), JSON.stringify(r));
  });
  t("project", "#421 hostBands：外租短租机租期截止（target=lease）到点前不画、过点起画、续租更新关闭旧区间、撤销关闭区间", () => {
    const r = run(P, `(() => { const E0 = EV;
      const runCase = evs => { EV = {...EV, events: {...EV.events, "srv-a": evs}}; const b = hostBands("srv-a"); return b.iv.filter(x => x.k === "deadline").map(x => [x.t0, x.t1, x.short, !!x.open]); };
      // 1) 到点前不画区间
      const before = runCase([{t: ${NOW - 2 * H}, kind: "override", msg: "租期截止", act: "add", okind: "deadline", target: "lease", until: null, at: ${NOW + H}}]);
      // 2) 过点后画 [at, NOW] 区间
      const active = runCase([{t: ${NOW - 2 * H}, kind: "override", msg: "租期截止", act: "add", okind: "deadline", target: "lease", until: null, at: ${NOW - 1800}}]);
      // 3) 续租更新为更晚 at：旧区间在续租事件时刻关闭，新区间未到点不画
      const renewed = runCase([
        {t: ${NOW - 2 * H}, kind: "override", msg: "租期截止", act: "add", okind: "deadline", target: "lease", until: null, at: ${NOW - 1800}},
        {t: ${NOW - 600}, kind: "override", msg: "租期截止更新", act: "add", okind: "deadline", target: "lease", until: null, at: ${NOW + 2 * H}}
      ]);
      // 4) 撤销（rm）：旧区间在撤销时刻关闭
      const removed = runCase([
        {t: ${NOW - 2 * H}, kind: "override", msg: "租期截止", act: "add", okind: "deadline", target: "lease", until: null, at: ${NOW - 1800}},
        {t: ${NOW - 300}, kind: "override", msg: "租期截止撤销", act: "rm", okind: "deadline", target: "lease", until: null, at: ${NOW - 1800}}
      ]);
      EV = E0; return {before, active, renewed, removed}; })()`);
    ok(JSON.stringify(r.before) === "[]", "到点前不画租期截止区间：" + JSON.stringify(r.before));
    ok(JSON.stringify(r.active) === JSON.stringify([[NOW - 1800, NOW, "租期截止", true]]), "过点后画租期截止区间：" + JSON.stringify(r.active));
    ok(JSON.stringify(r.renewed) === JSON.stringify([[NOW - 1800, NOW - 600, "租期截止", false]]), "续租更新应关闭旧区间：" + JSON.stringify(r.renewed));
    ok(JSON.stringify(r.removed) === JSON.stringify([[NOW - 1800, NOW - 300, "租期截止", false]]), "撤销应关闭区间：" + JSON.stringify(r.removed));
  });
  t("project", "ovrOf：读事件带的字段，只有文字的不认", () => {
    const r = run(P, `[ovrOf({t: 1, kind: "override", msg: "x", act: "add", okind: "drain", target: null, until: 5, at: 4}),
      ovrOf({t: 1, kind: "override", msg: "撤销临时指令：pause p0", act: "rm", okind: "pause", target: "p0"}), ovrOf({t: 1, kind: "override", msg: "临时指令：暂停 p0"})]`);
    ok(r[0].act === "add" && r[0].until === 5 && r[0].at === 4, JSON.stringify(r[0]));
    ok(r[1].act === "rm" && r[1].okind === "pause" && r[1].target === "p0", JSON.stringify(r[1]));
    ok(r[2] === null, JSON.stringify(r[2]));
  });
  t("project", "项目页顶栏反馈和嵌入状态", () => {
    ok(run(P, "embedState().now") === NOW);
    run(P, "BUSY = true; render()"); has(app(P), 'role="status"><span class="sm mut">采集中…');
    ok(run(P, "embedState().busy"));
    run(P, 'BUSY = false; OFFLINE = "ECONNREFUSED"; render()');
    has(app(P), `显示的是 ${run(P, `tsNear(${NOW})`)} 的数据`); run(P, "OFFLINE = null");
  });
  t("project", "刷新不冲掉输入：正文里选着字时 redraw 只记 PENDING", () => {
    run(P, 'SEL_T = Date.now(); getSelection = () => ({isCollapsed: false, anchorNode: {}}); document.getElementById("app").contains = () => true; lastDraw = 0; redraw()');
    ok(run(P, "PENDING") === true && run(P, "lastDraw") === 0);
    run(P, "SEL_T = Date.now() - SEL_HOLD - 1; lastDraw = 0; redraw()"); ok(run(P, "PENDING") === false && run(P, "lastDraw") > 0, "选区放久了仍挡着重画（#66）");
    run(P, "SEL_T = Date.now(); lastDraw = 0; redraw()"); ok(run(P, "PENDING") === true);
    run(P, 'getSelection = () => ({isCollapsed: true, anchorNode: null}); document.getElementById("app").contains = () => false; redraw()');
    ok(run(P, "PENDING") === false && run(P, "lastDraw") > 0);
    run(P, 'document.activeElement = {closest: s => s.includes("select") ? {} : null}; lastDraw = 0; redraw()'); ok(run(P, "PENDING") === true);
    run(P, "document.activeElement = document.body; redraw()"); ok(run(P, "PENDING") === false);
  });
  t("project", "时间线：全部视图没有任务时范围照样有限", () => {
    run(P, 'LS.set("tl", "all"); TL.v = null'); const r = run(P, "tlRange()"); ok(Number.isFinite(r.t0) && r.t1 > r.t0);
    ok(run(P, "TL.cfg.all()").every(Number.isFinite));
    run(P, "D.jobs = []; D.attempts = []"); ok(run(P, "TL.cfg.all()").every(x => x === null));
    const r2 = run(P, "tlRange()"); ok(Number.isFinite(r2.t0) && r2.t1 > r2.t0, JSON.stringify(r2));
    run(P, "render()"); clean(app(P), "没有任务时");
  });
  /* ---------- 大量小规模并行：计划项与运行中的紧凑视图（Issue #69） ---------- */
  const PJM = J("project_many.json");
  const cardOf = (h, hd) => h.split('<div class="card"').find(x => x.includes(`<span class="hd">${hd}</span>`)) || "";
  t("compact", "计划项多：完成的全收进一行（项数、任务数、配色小方块），只列未完成的", () => {
    const A = pjCtx(PJM, EVN), h = app(A); clean(h, "大量并行");
    const g = cardOf(h, "计划项"), [top, fold] = g.split('<details class="gdone"');
    ok((top.match(/class="grow"/g) || []).length === 4, "外面应只列 4 个没完成的计划项");
    has(fold, "已完成 26 项 · 286 个任务<span class=\"sqs\">", "收起那一行"); ok(!fold.includes("一天前就跑完的"), "多的时候不该再写一天前");
    ok((fold.split("</summary>")[0].match(/class="gsq"/g) || []).length === 26, "每项一个小方块");
    has(tips(fold), "计划项多于 8 个，完成的都收在这里", "悬停");
    const B = pjCtx(PJ, EVN), gb = cardOf(app(B), "计划项");          // 正常快照 4 个计划项：照旧只收一天前的（old_ 没有任务，算一天前）
    has(gb, "已完成 1 项 · 3 个任务（一天前就跑完的）");
  });
  /* ---------- 收起行的小方块（#115）：每格自己的悬停、按跑完时刻排、点一格定位 ---------- */
  const sqOf = h => { const f = cardOf(h, "计划项").split('<details class="gdone"')[1] || "", [sm, list] = f.split("</summary>");
    return {sm, list, ids: [...sm.matchAll(/data-gsq="([^"]*)"/g)].map(m => m[1]), rows: [...list.matchAll(/data-gid="([^"]*)"/g)].map(m => m[1])}; };
  const finOf = (snap, g) => Math.max(0, ...snap.jobs.filter(j => j.group === g.id).map(j => j.end_ts || 0));
  t("gsq", "每格一个悬停（名字、完成数、几点跑完）；整行只一句话；配色重复也认得出", () => {
    const A = pjCtx(PJM, EVN), {sm} = sqOf(app(A));
    const sqTips = [...sm.matchAll(/class="gsq"[^>]*data-tip="([^"]*)"/g)].map(m => m[1]);
    ok(sqTips.length === 26 && new Set(sqTips).size === 26, "每格的悬停应各不相同：" + sqTips.length);
    const g = PJM.groups.find(x => x.id === "p1_v03_");
    has(sqTips.join("\n"), `p1_v03_*\n完成 11/11 · ${run(A, `ts(${finOf(PJM, g)})`)} 跑完\n点一下定位到下面那一行`, "一格的悬停");
    const colors = new Set([...sm.matchAll(/class="gsq"[^>]*style="background:([^"]*)"/g)].map(m => m[1]));
    ok(colors.size < 26, "快照应有重复的配色：" + colors.size);
    const sumTip = /<summary [^>]*data-tip="([^"]*)"/.exec(sm)[1];
    ok(!sumTip.includes("\n") && sumTip.includes("移到小方块上看那一项"), "整行悬停应缩成一句话：" + sumTip);
    ok(!sumTip.includes("p1_v"), "整行悬停不再列各项");
  });
  t("gsq", "按跑完时刻从早到晚排，展开后的列表同一顺序", () => {
    const A = pjCtx(PJM, EVN), folded = sqOf(app(A));
    ok(folded.rows.length === 0, "折叠态 .gdl 应懒渲染为空");
    run(A, 'SS.set("gdone", true); render()');
    const {ids, rows} = sqOf(app(A));
    const want = PJM.groups.filter(g => g.status === "完成").sort((a, b) => finOf(PJM, a) - finOf(PJM, b)).map(g => g.id);
    ok(JSON.stringify(ids) === JSON.stringify(want), "方块顺序：" + ids.slice(0, 5).join(","));
    ok(JSON.stringify(rows) === JSON.stringify(want), "列表顺序：" + rows.slice(0, 5).join(","));
    ok(JSON.stringify(ids) !== JSON.stringify([...ids].sort()), "快照里跑完的先后应与编号错开");
  });
  t("gsq", "多于上限只画最近跑完的那些，最前面一个“…”写着更早的几项", () => {
    const A = pjCtx(PJM, EVN); run(A, 'COMPACT.sq = 10; SS.set("gdone", true); render()');
    const {sm, ids, rows} = sqOf(app(A));
    ok(ids.length === 10 && JSON.stringify(ids) === JSON.stringify(rows.slice(-10)), "应是最后 10 个：" + ids.join(","));
    ok(rows.length === 26, "展开列表照样列全"); has(tips(sm), "更早跑完的还有 16 项，点开看");
    ok(sm.indexOf("…") < sm.indexOf("data-gsq"), "“…”在最前面");
  });
  t("gsq", "点一格：展开列表、滚到那一行并闪一下；触屏第一次点只看悬停，再点同一格才定位", () => {
    const A = pjCtx(PJM, EVN);
    run(A, `var ROW = {cls: new Set(), sc: 0, scrollIntoView() { this.sc++; }}; ROW.classList = {add: c => ROW.cls.add(c), remove: c => ROW.cls.delete(c)};
      var DET = {open: false, q: null, querySelector(s) { this.q = s; return ROW; }};
      document.querySelector = s => s === "details.gdone" ? DET : null;`);
    ok(run(A, 'gsqClick("p1_v03_")') === true, "鼠标：点一下就定位");
    ok(run(A, "DET.open") === true && run(A, 'SS.get("gdone", false)') === true, "应展开并记住");
    ok(run(A, "DET.q") === '[data-gid="p1_v03_"]' && run(A, "ROW.sc") === 1 && run(A, 'ROW.cls.has("hl")'), "应滚到那一行并闪");
    run(A, 'matchMedia = () => ({matches: true}); DET.open = false; ROW.sc = 0; render()');
    has(tips(sqOf(app(A)).sm), "再点一下定位到下面那一行", "触屏的悬停文字");
    ok(run(A, 'gsqClick("p1_v03_")') === false && run(A, "DET.open") === false && run(A, "ROW.sc") === 0, "触屏第一次只显示悬停");
    ok(run(A, 'gsqClick("p1_v04_")') === false, "换一格又是第一次");
    ok(run(A, 'gsqClick("p1_v04_")') === true && run(A, "DET.open") === true, "再点同一格才定位");
    run(A, 'document.querySelector = () => null'); ok(run(A, 'gsqClick("p1_v04_") || gsqClick("p1_v04_")') === false, "没有收起行时什么都不做");
  });
  t("compact", "在跑的多：运行中按计划项分组、一个任务一行，不画速度小图；没在跑的车道合成一行", () => {
    const A = pjCtx(PJM, EVN), r = cardOf(app(A), "运行中");
    has(r, 'data-rv="compact" class="on"', "缺省紧凑"); has(r, "11 个", "卡头写在跑数");
    ok((r.match(/class="jr"/g) || []).length === 11, "每个在跑任务一行");
    ok(!r.includes('class="mini"') && !r.includes("速度 · 近"), "紧凑视图不该画速度小图");
    const heads = [...r.matchAll(/<summary [^>]*>[\s\S]*?<b class="ell">(.*?)<\/b>/g)].map(m => m[1]);
    ok(JSON.stringify(heads) === JSON.stringify(["p1_v26_*", "p1_v27_*", "未分组"]), "组按最早结束排：" + JSON.stringify(heads));
    has(r, `6 个在跑 · 最早 ${run(A, `tsNear(${NOW + 4 * 60})`)} 结束`, "组头");
    has(r, '<span class="mono ell">s0</span>', "任务名去掉计划项前缀"); has(r, "超估时 +6 分钟"); has(r, "⏸ 已等 20 分钟", "占位任务");
    has(tips(r), "速度 现在 1.5 · 近 4 分钟 均 1.4 步/分", "速度放悬停");
    has(r, "另有 2 条车道没在跑：等待 1 · 暂停 1"); has(tips(r), "车道 13 · m12：已暂停：临时指令 pause", "悬停逐条列车道状态");
  });
  t("compact", "没在跑那一行的车道类别与悬停同一个判断（laneKind）：队列进程在、又在等资源的算排队（#86）", () => {
    const A = pjCtx(PJM, EVN);
    run(A, 'Object.assign(D.lanes.find(l => l.waiting && l.unfinished && !D.jobs.some(j => j.lane === l.id && j.status === "running")), {alive: true, pid: 4321}); render()');
    const r = cardOf(app(A), "运行中");
    has(r, "另有 2 条车道没在跑：排队 1 · 暂停 1", "计数与悬停应同序：alive 在 waiting 前"); has(tips(r), "队列在跑（PID 4321）");
  });
  t("compact", "「未分组」组头的最早结束不算占位任务；占位任务紧凑行的悬停与详细视图同一句（#86）", () => {
    const A = pjCtx(PJM, EVN), r = cardOf(app(A), "运行中");
    const un = r.slice(r.indexOf('data-rg=""'));
    has(un, '<b class="ell">未分组</b><span class="sm mut nw">1 个在跑</span>', "只有占位任务的组头不该写最早几点结束");
    ok(!tips(un).includes("结束"), "组头悬停也不该把占位任务的放行当结束");
    has(tips(r), "hold_merge（"); has(tips(r), `估时 ${run(A, "dur(3600)")}（等条件放行，实际可长可短）`, "没写依赖的占位任务悬停写估时");
  });
  t("compact", "手动切回「详细」存本机，回到原来的样子；组头收起的存这一次浏览", () => {
    const A = pjCtx(PJM, EVN);
    run(A, 'LS.set("runview", "full"); render()'); const r = cardOf(app(A), "运行中");
    has(r, 'data-rv="full" class="on"'); ok(!r.includes('class="jr"'), "详细视图不该有紧凑行"); has(r, "速度 · 近", "详细视图有速度小图");
    run(A, 'LS.set("runview", "compact"); SS.set("rclosed", ["p1_v26_"]); render()');
    const r2 = cardOf(app(A), "运行中"); has(r2, '<details class="rgrp" data-rg="p1_v26_" >', "收起的组"); has(r2, '<details class="rgrp" data-rg="p1_v27_" open>', "别的组照开");
  });
  t("compact", "不到阈值（正常快照）：没有切换，照旧详细；恶意字符串强制紧凑时都转义", () => {
    const A = pjCtx(PJ, EVN), r = cardOf(app(A), "运行中");
    ok(!r.includes("data-rv") && !r.includes('class="jr"'), "正常快照不该触发紧凑视图"); has(r, "进度 · 速度");
    const E = pjCtx(PJE, EVE); run(E, "COMPACT.run = 0; COMPACT.groups = 0; render()"); const h = app(E);
    clean(h, "恶意快照的紧凑视图"); ok(h.includes('class="jr"') && h.includes("gdone"), "应走紧凑视图");
  });
  t("project", "计划项与运行中布局防不等高留白与全宽多任务排布（#758）", () => {
    // 1) CSS 规则：.cols 顶对齐不拉长；.cols.stack 全宽单列；全宽下紧凑 .rjobs 与详细 .rfull 自适应多列、窄屏回单列
    ok(/\.cols\s*\{[^}]*align-items:\s*start/s.test(pgHtml), ".cols 应设置 align-items: start 避免短卡片拉长留白");
    ok(/\.cols\.stack\s*\{[^}]*grid-template-columns:\s*minmax\(0,\s*1fr\)/s.test(pgHtml), "应定义 .cols.stack 全宽单列样式");
    ok(/\.cols\.stack\s+\.rjobs\s*\{[^}]*repeat\(auto-fill,\s*minmax\(/s.test(pgHtml), "全宽紧凑模式组内任务容器 .rjobs 应采用自适应多列网格");
    ok(/\.cols\.stack\s+\.rfull\s*\{[^}]*repeat\(auto-fill,\s*minmax\(/s.test(pgHtml), "全宽详细模式任务容器 .rfull 应采用自适应多列网格");
    const mob = pgHtml.slice(pgHtml.indexOf("@media (max-width: 760px)"));
    ok(/\.cols\.stack\s+\.rjobs\s*\{[^}]*grid-template-columns:\s*minmax\(0,\s*1fr\)/s.test(mob), "窄屏下 .cols.stack .rjobs 应退回单列");
    ok(/\.cols\.stack\s+\.rfull\s*\{[^}]*grid-template-columns:\s*minmax\(0,\s*1fr\)/s.test(mob), "窄屏下 .cols.stack .rfull 应退回单列");
    // 2) 正常快照（双侧体量接近）：保持并排 .cols，不加 stack
    const N0 = pjCtx(PJ, EVN), h0 = app(N0);
    has(h0, '<div class="cols">', "正常快照双侧接近时应保持并排 .cols");
    ok(!h0.includes('class="cols stack"'), "正常快照不应触发 .cols.stack");
    // 3) 少计划项（≤ 2）+ 多在跑任务（4 个）：自动加 .cols.stack 全宽上下排布，且详细模式包在 .rfull 里
    const mkRun = i => ({id: `run_${i}`, est_min: 30, status: "running", start_ts: NOW - 600, elapsed_min: 10, remaining_min: 20, eta_ts: NOW + 1200,
      eta_source: "清单估时", dur_min: 30, lane: PJ.lanes[0].id, hold: false, group: "g1_", speed: []});
    const S1 = JSON.parse(JSON.stringify(PJ));
    S1.groups = [{id: "g1_", label: "g1_*", color: "#2f6fdd", status: "运行中", total: 4, done: 0, running: 4, failed: 0, queued: 0, eta_ts: NOW + 1200, ratios: []}];
    S1.jobs = [1, 2, 3, 4].map(mkRun);
    const A1 = pjCtx(S1, EVN), h1 = app(A1); clean(h1, "少计划项多在跑");
    has(h1, '<div class="cols stack">', "可见计划项 ≤ 2 且在跑 ≥ 4 时应自动切 .cols.stack");
    has(h1, '<div class="rfull">', "详细模式任务列表应包裹在 .rfull 中以便全宽多列铺开");
    // 4) 双侧接近（3 个可见计划项 + 4 个在跑任务）：保持并排 .cols
    const S2 = JSON.parse(JSON.stringify(S1));
    S2.groups.push(
      {id: "g2_", label: "g2_*", color: "#1D9E75", status: "排队中", total: 2, done: 0, running: 0, failed: 0, queued: 2, eta_ts: NOW + 2400, ratios: []},
      {id: "g3_", label: "g3_*", color: "#a86400", status: "排队中", total: 2, done: 0, running: 0, failed: 0, queued: 2, eta_ts: NOW + 3600, ratios: []},
    );
    const A2 = pjCtx(S2, EVN), h2 = app(A2);
    has(h2, '<div class="cols">', "可见计划项 3 行且在跑 4 个时双侧接近，应保持并排 .cols");
    ok(!h2.includes('class="cols stack"'), "3 计划项 + 4 在跑不应切 stack");
    // 5) 高并发快照（PJM，11 个在跑 ≥ 8）：自动加 .cols.stack，紧凑模式包 .rjobs，切详细模式包 .rfull
    const AM = pjCtx(PJM, EVN), hm = app(AM); clean(hm, "高并发全宽紧凑");
    has(hm, '<div class="cols stack">', "在跑 ≥ 8 时应自动切 .cols.stack");
    has(hm, '<div class="rjobs">', "紧凑模式组内任务应包裹在 .rjobs 容器中");
    run(AM, 'LS.set("runview", "full"); render()');
    const hmFull = app(AM); clean(hmFull, "高并发全宽详细");
    has(hmFull, '<div class="cols stack">', "切回详细视图仍保持 .cols.stack");
    has(hmFull, '<div class="rfull">', "高并发详细视图应包裹在 .rfull 中");
    // 6) 仅单侧卡片存在（无计划项或无车道）：自动加 .cols.stack 全宽展开
    const NoG = pjCtx({...PJ, groups: []}, EVN);
    has(app(NoG), '<div class="cols stack">', "无计划项仅运行中时应全宽 .cols.stack");
    const NoL = pjCtx({...PJ, lanes: [], jobs: []}, EVN);
    has(app(NoL), '<div class="cols stack">', "无车道仅计划项时应全宽 .cols.stack");
  });
  t("escape", "恶意项目快照与事件：转义", () => {
    const E = pjCtx(PJE, EVE); run(E, 'LS.get = (k, d) => k === "filter" ? "all" : d; render()');
    const h = app(E); ok(!raw(h), "项目页没转义"); has(h, BADESC);
    for (const s of ["题", "任务", "行", "组", "主机", "检", "盘", "道", "告警", "碑"]) has(h, s + BADESC, s);
    for (const s of ["目录", "写", "顶"]) has(tips(h), s + BADESC, "本项目占用的悬停：" + s);
    const hb = run(E, 'hostBands("srv-a")'); ok(hb.iv.some(x => x.text.includes("事" + BAD)), "hostBands 的提示是纯文字，经 tip() 再转义");
    run(E, 'LS.set("tl", "all"); TL.v = null; render()'); ok(!raw(app(E)), "全部视图");
  });
  t("project", "本项目占用（#53）：项目快照的 storage，按项目根下的一级目录列占用与增量、删掉的、写得多的任务；涨得快标色；没有 storage 不画", () => {
    const A = pjCtx(PJ, EVN), h = app(A), tp = tips(h);
    has(h, "本项目占用 53.1 GiB · 24 小时 +32.6 · 本地 15.8 GiB");
    has(h, 'style="color:var(--warn);font-weight:600">本项目占用', "burst 时标色");
    has(tp, "本项目在共享盘上（/data/share/me/proj-a；");
    has(tp, "cache  39.1 GiB · 24 小时 +30.7 · 7 天 +36.3");
    has(tp, "项目根下的文件  0.9 GiB · 24 小时 0 · 7 天 0");
    has(tp, "tmp_old（已删）  7 天 −4.7"); has(tp, "还有 1 个目录没扫到");
    has(tp, "alpha_train_s0  +6.9 GiB（cache +6.4）"); has(tp, "alpha_probe_s9  +0.2 GiB（out +0.2） · 还在等重扫");
    has(tp, "共享盘剩 205 GiB，按近 24 小时约 6.3 天满");
    ok((h.match(/本项目占用/g) || []).length === 1, "共享盘只在第一台主机写一次");
    const B = pjCtx({...PJ, storage: undefined}, EVN), hb = app(B); clean(hb, "旧快照没有 storage"); ok(!hb.includes("本项目占用"), "没有 storage 也画了占用");
  });
  t("sparse", "项目缺省快照：探针失败、已归还、缺清单、没有任务、暂时没实验", () => {
    const Q = pjCtx(PJS, {colors: {}, events: {}, occ: {}}); const h = app(Q); clean(h, "项目页");
    has(h, "已归还"); has(h, run(Q, "NO_WORK")); has(h, "探针超时"); has(h, "没跑完");
    has(h, `<div class="v">—</div>`, "全部完成没有预计");
    const Q2 = pjCtx(PJS, {}); clean(app(Q2), "events 为空对象");
  });
  t("sparse", "车道都收起了（#117：清单都跑完一天以上，快照里一条车道、一个任务也没有，主机还在）：照常画、标暂时没实验", () => {
    const Q = pjCtx({...PJS, lanes: [], jobs: [], alerts: []}, {colors: {}, events: {}, occ: {}}); const h = app(Q); clean(h, "项目页");
    has(h, run(Q, "NO_WORK")); has(h, "探针超时", "主机照列");
    run(Q, 'LS.get = (k, d) => k === "filter" ? "all" : d; render()'); clean(app(Q), "任务明细筛全部");
  });
  t("project", "项目页的算力池（#24、#671）：池里没有这个项目的共享清单时顶栏不列它，不画进时间线，资源小图不画它", () => {
    const C = pjCtx(PJ, EVN), h = app(C);
    ok(!h.includes("等迁进共享队列"), "部署那次的迁移删了：顶栏不再写等迁移");
    const pl = '{id: "pq/jobs/p.txt", host: "pool", pool: true, label: "车道 1", queue: "jobs/p.txt", root: "/data/me/proj-a/pq"}';
    ok(run(C, `laneName(${pl}, D.hosts)`) === "算力池 车道 1 · p", "池车道名前写算力池");
    ok(run(C, `laneName(${pl}, [{id: "srv-a"}, {id: "pool", pool: true, label: "算力池"}])`) === "算力池 车道 1 · p", "只有一台真主机时池车道也写算力池");
    ok(run(C, 'laneName(D.lanes.find(l => l.host === "srv-a"), [{id: "srv-a"}, {id: "pool", pool: true, label: "算力池"}])') === "车道 1 · q1", "算力池不算进几台主机");
    ok(!h.includes("共享清单 0 条"), "没有共享清单时不写“共享清单 0 条”");
    run(C, "drawTimeline()"); const tl = el(C, "tlbox").innerHTML;
    ok(![...tl.matchAll(/<text class="lab"[^>]*>(.*?)<\/text>/g)].some(m => m[1].includes("算力池") || m[1] === "车道 1 · p"), "时间线不该有算力池行（#89）");
    ok(!tl.includes("不在图上"), "时间线下不再写池里待放");
    const rc = run(C, "resourcesCard()");
    ok(!rc.includes("</span> 算力池</b>"), "资源小图不该画算力池"); has(rc, "srv-h", "项目主机照常画");
    ok(run(C, 'hostShort(D.hosts.find(h => h.pool))') === "算力池", "短名");
  });
  t("project", "项目页共有算力池主机统一标签（#251、#690 U3a）：顶栏、资源卡经 hostTags 一处生成池标签，时间线表头复用 poolBadgeSvg，非池主机不受影响且转义恶意字符", () => {
    const C = pjCtx(PJ, EVN), h = app(C);
    const top = run(C, "topline()"), rc = run(C, "resourcesCard()");
    has(top, 'class="badge b-pool tag-sm" data-tag-k="tenancy" data-tip="所属共有算力池：A6000 共有池">池·A6000 共有池</span>', "顶栏入池主机应经 hostTags 展示统一池标签且悬停含池名");
    ok((top.match(/class="badge b-pool\b/g) || []).length === 1, "顶栏只有入池主机 srv-h 出池标签");
    has(rc, 'class="badge b-pool" data-tag-k="tenancy" data-tip="所属共有算力池：A6000 共有池">池·A6000 共有池</span>', "资源卡标题处应经 hostTags 展示统一池标签且悬停含池名");
    ok((rc.match(/class="badge b-pool\b/g) || []).length === 1, "资源卡只有入池主机 srv-h 出池标签");
    run(C, "drawTimeline()");
    const tl = el(C, "tlbox").innerHTML;
    has(tl, '<g class="pbadge-svg" data-tip="所属共有算力池：A6000 共有池">', "时间线入池主机表头应展示紧凑池角标且悬停含池名");
    ok((tl.match(/class="pbadge-svg"/g) || []).length === 1, "时间线只有入池主机 srv-h 出池角标");
    has(tips(tl), "srv-h\n所属共有算力池：A6000 共有池", "时间线主机表头悬停应写明所属共有池名称");
    ok(!tips(tl).includes("srv-a（A6000）\n所属共有算力池"), "未入池主机 srv-a 不应带共有池提示");
    // 时间线折线悬停读数（srv-h 补一个采样以触发 TLH 命中）
    const H2 = pjCtx({...PJ, history: [...PJ.history, {t: NOW - 600, host: "srv-h", ok: true, util: [80], busy: [80], cpu_pct: 3.0}, {t: NOW - 300, host: "srv-h", ok: true, util: [80], busy: [80], cpu_pct: 3.0}]}, EVN);
    run(H2, "drawTimeline()");
    const hov = run(H2, '(() => { const b = document.getElementById("tlbox"); b.getBoundingClientRect = () => ({left: 0, width: 800}); return tlHostHover({dataset: {thost: "srv-h"}}, {clientX: TL.g.L + TL.g.PW * 0.5}); })()');
    has(hov, "srv-h（共有算力池：A6000 共有池）", "时间线折线悬停应带所属共有池名称");
    // 恶意字符串转义
    const E = pjCtx(PJE, EVE), eh = app(E);
    clean(eh, "evil 共有池小角标");
    has(eh, `data-tip="所属共有算力池：池${BADESC}"`, "evil 共有池名称在悬停提示中应正确转义");
    run(E, "drawTimeline()");
    const etl = el(E, "tlbox").innerHTML;
    clean(etl, "evil 时间线共有池小角标");
    has(etl, `class="pbadge-svg" data-tip="所属共有算力池：池${BADESC}"`, "evil 时间线池角标应正确转义");
    // 工作台首页：紧凑模式在共有池分组下不重复贴「池·xxx」胶囊（#833），卡片模式复用同一套 hostTags 完整展示
    const ovSnap = JSON.parse(JSON.stringify(OV));
    ovSnap.hosts[0].pool_id = "shared"; ovSnap.hosts[0].pool_label = "A6000 共有池"; ovSnap.hosts[0].pool_exclusive = true;
    delete ovSnap.hosts[0].tags;
    const ovC = accCtx(ovSnap, ADMIN_ME);
    const ovHome = run(ovC, 'homeHostsCard({hostMode: "compact"})');
    ok(!ovHome.includes('class="badge b-pool'), "工作台首页紧凑模式在共有池分组下不应重复贴池胶囊");
    const ovCard = run(ovC, 'homeHostsCard({hostMode: "card"})');
    has(ovCard, 'class="badge b-pool" data-tag-k="tenancy" data-tip="所属共有算力池：A6000 共有池（独占，请经池入口提交）">池·A6000 共有池</span>', "工作台首页主机卡片模式应复用 hostTags 并在悬停说明独占/开放");
    ok((ovCard.match(/class="badge b-pool\b/g) || []).length === 1, "工作台首页主机卡片模式只有入池主机出池标签");
  });
  t("project", "项目页 CPU 占用监控（#208）：顶部 CPU 卡片展示核数/配额与限流，时间线主机行同轴叠画不同颜色 CPU 折线与图例、悬停读数，兼容旧快照", () => {
    const C = pjCtx(PJ, EVN), h = app(C);
    has(h, "CPU 占用", "顶部指标区应有 CPU 占用卡片");
    has(h, "12.4/17 核（73%）", "有配额主机应展示 核数/配额（百分比）");
    has(h, "限流 29%", "限流主机应给出限流提示");
    has(h, "1.1 核（7%）", "无配额主机应展示核数与按可用核数换算的百分比");
    has(h, "配额 8 核（3%）", "缺失 cpu 字段的旧快照主机应向后兼容");
    run(C, "drawTimeline()");
    const tl = el(C, "tlbox").innerHTML, tk = el(C, "tlkey").innerHTML;
    has(tl, 'stroke="var(--accent)"', "时间线应保留蓝色 GPU 折线");
    has(tl, 'stroke="var(--cpu)"', "时间线主机行应同轴叠画青绿色 CPU 折线");
    has(tl, 'class="tl-h" data-thost="srv-a"', "时间线主机行应有折线悬停命中层");
    has(tk, "GPU 利用率", "图例应精简为短词 GPU 利用率");
    has(tk, "整机 GPU 利用率（蓝底蓝线", "图例悬停应含 GPU 折线颜色说明");
    has(tk, "CPU 占用（青绿线）", "图例应写明 CPU 折线为青绿线");
    has(tk, "整机 CPU 占用率（青绿线", "图例悬停应写明 CPU 折线详细说明");
    // 悬停主机表头折线区域应返回 GPU + CPU 读数
    const hov = run(C, '(() => { const b = document.getElementById("tlbox"); b.getBoundingClientRect = () => ({left: 0, width: 800}); return tlHostHover({dataset: {thost: "srv-a"}}, {clientX: TL.g.L + TL.g.PW * 0.25}); })()');
    has(hov, "GPU 利用率", "悬停应含 GPU 读数"); has(hov, "CPU 占用", "悬停应含 CPU 读数"); has(hov, "此刻 CPU 12.4/17 核（73%）", "悬停应含此刻 CPU 读数");
    // 长窗口（7 天）应使用 cpu_hourly 正常画出 CPU 折线；悬停在无采样断档区时不得用视窗跨度误填数小时前的旧值
    run(C, 'LS.set("tl", "week"); drawTimeline()');
    has(el(C, "tlbox").innerHTML, 'stroke="var(--cpu)"', "7 天视图应由 cpu_hourly 画出 CPU 折线");
    const gapSnap = {...PJ, history: [], util_hourly: {"srv-a": [[NOW - 24 * H, 80.0], [NOW - 12 * H, 70.0]]}, cpu_hourly: {"srv-a": [[NOW - 24 * H, 50.0], [NOW - 12 * H, 60.0]]}};
    const G = pjCtx(gapSnap, EVN); run(G, 'LS.set("tl", "week"); drawTimeline()');
    const gapHov = run(G, `(() => { const b = document.getElementById("tlbox"); b.getBoundingClientRect = () => ({left: 0, width: 800}); const t = ${NOW - 18 * H}; const x = TL.g.L + (t - TL.g.t0) / (TL.g.t1 - TL.g.t0) * TL.g.PW; return tlHostHover({dataset: {thost: "srv-a"}}, {clientX: x}); })()`);
    has(gapHov, "该时刻无 GPU / CPU 采样", "7 天视图断档空白区悬停不应误填数小时前旧值：" + gapHov);
    ok(!gapHov.includes("GPU 利用率") && !gapHov.includes("CPU 占用"), "断档空白区悬停混入了旧采样：" + gapHov);
    // 兼容旧快照：删掉 hosts[].cpu 与 cpu_hourly 不报错、不漏 NaN/undefined
    const oldSnap = {...PJ, cpu_hourly: undefined, hosts: PJ.hosts.map(x => { const y = {...x}; delete y.cpu; return y; })};
    const O2 = pjCtx(oldSnap, EVN); clean(app(O2), "旧快照项目页");
  });
  t("project", "多主机（8 台/16 卡）承载力优化（#259）：摘要模式、异常前置、悬停收敛、顶栏按池聚合、时间线筛选、HIST_MAP 与资源卡折叠", () => {
    // 构造 8 台虚拟双卡主机（16 卡）：前 6 台属 pool-alpha（其中 node-1 正常、node-2..6 正常，node-7 限流告警、node-8 高占用；另加 1 台同池离线、1 台同池借用）
    const mkHost = (i, extra = {}) => ({
      id: `node-${i}`, label: `node-${i}`, ok: true, pool_label: "pool-alpha",
      gpus: [
        {index: 0, name: "SimGPU-80G", util: 10 + i * 8, mem_used: i <= 2 ? 78000 : i <= 5 ? 36000 : 2000, mem_total: 81920, temp: 55 + i, power: 180, power_limit: 350},
        {index: 1, name: "SimGPU-80G", util: 15 + i * 7, mem_used: i === 1 ? 76000 : i <= 4 ? 32000 : 1500, mem_total: 81920, temp: 52 + i, power: 160, power_limit: 350},
      ],
      busy: [
        {now: 10 + i * 8, m10: 10 + i * 8, h1: 10 + i * 8, cov: 3600},
        {now: 15 + i * 7, m10: 15 + i * 7, h1: 15 + i * 7, cov: 3600},
      ],
      cpu: {used: 4 + i, quota: 16, pct: 25 + i * 5, thr: 0, throttled: false, throttle_alert: false},
      gpu_procs: [{pid: 1000 + i, mem: (10 + i) * 1024, cmd: `python train.py --node ${i}`}, {pid: 2000 + i, mem: (5 + i) * 1024, cmd: `python eval.py --node ${i}`}],
      mounts: [{label: "数据盘", path: "/data", avail_gb: 500, total_gb: 1000, used_pct: 50, min_gb: 50}],
      ...extra,
    });
    const hosts = [];
    for (let i = 1; i <= 8; i++) {
      const extra = i === 7 ? {cpu: {used: 15.2, quota: 16, pct: 95, thr: 42, throttled: true, throttle_alert: true, throttle_for: 720}}
        : i === 8 ? {cpu: {used: 14.4, quota: 16, pct: 90, thr: 0, throttled: false, throttle_alert: false}}
        : {};
      hosts.push(mkHost(i, extra));
    }
    // 再加 1 台同池离线机、1 台同池借用机，验证异常/借用单独前置不进聚合胶囊
    hosts.push({id: "node-off", label: "node-off", ok: false, error: "SSH 超时", pool_label: "pool-alpha", gpus: [], mounts: []});
    hosts.push(mkHost(9, {id: "node-brw", label: "node-brw", borrow: {holder: "PEER", until: NOW + 3600}, pool_label: "pool-alpha", gpus: [], gpu_procs: [], cpu: {used: 2, quota: 16, pct: 12}}));

    const history = [];
    for (let k = 12; k >= 1; k--) {
      const t = NOW - k * 600;
      for (let i = 1; i <= 8; i++) {
        history.push({t, host: `node-${i}`, ok: true, busy: [10 + i * 8, 15 + i * 7], cpu_pct: i === 7 ? 95 : i === 8 ? 90 : 25 + i * 5});
      }
      history.push({t, host: "node-1", ok: false, busy: [0, 0], cpu_pct: 0}); // ok:false 应被 HIST_MAP 跳过
    }
    const lanes = [], jobs = [];
    for (let i = 1; i <= 8; i++) {
      const lid = `lane-${i}`;
      const running = i <= 3;
      lanes.push({id: lid, label: `车道 ${i}`, host: `node-${i}`, type: "gpu_queue", alive: running, pid: running ? 3000 + i : null, managed: true, total: 2, done: running ? 0 : 2, failed: 0, unfinished: running ? 1 : 0});
      jobs.push({
        id: `job_${i}`, lane: lid, group: "g1", hold: false,
        status: running ? "running" : "done",
        start_ts: NOW - 3600, end_ts: running ? null : NOW - 1200, eta_ts: running ? NOW + 3600 : NOW - 1200,
        est_min: 120, dur_min: 120, dur_src: "清单估时", elapsed_min: 60, remaining_min: 60, eta_source: "清单估时",
      });
    }
    const S8 = {
      id: "proj-scale", title: "多机压测项目", generated: NOW, interval: 120, refresh: 60,
      thresholds: {stale_s: 420}, alerts: [], markers: [],
      groups: [{id: "g1", label: "实验组 A", color: "#2f6fdd", status: "运行中", total: 8, done: 5, running: 3, queued: 0, failed: 0, ratios: []}],
      gpu_mine: {util: 71.2, card_s: 117000, n: 12},
      hosts, lanes, jobs, history, attempts: [],
    };
    const A = pjCtx(S8, {events: {}, occ: {}, colors: {}});
    const h = app(A);
    clean(h, "8 台 16 卡项目页");

    // 1. 顶栏按池聚合：pool-alpha 有 7 台正常在线（node-1..6 + node-8，node-7 因 throttle_alert 前置），离线/借用/限流告警前置单列
    const top = h.split('<div class="kpis">')[0];
    has(top, 'class="badge b-pool tag-sm"', "聚合摘要应复用 hostTags 池标签");
    has(top, "池·pool-alpha</span> · 7台", "同池 >= 2 台正常在线应按池聚合为紧凑药丸");
    has(tips(top), "共有算力池：pool-alpha（7 台在线）", "聚合悬停含池摘要");
    has(tips(top), "node-1：在线", "聚合悬停含完整主机清单");
    has(tips(top), "node-6：在线", "聚合悬停含完整主机清单");
    const idxOff = top.indexOf("node-off"), idxBrw = top.indexOf("借 PEER"), idxThr = top.indexOf("node-7"), idxAgg = top.indexOf("池·pool-alpha</span> · 7台");
    ok(idxOff > 0 && idxBrw > 0 && idxThr > 0 && idxAgg > 0, "离线、借用、限流告警与聚合胶囊都应出现");
    ok(idxOff < idxAgg && idxBrw < idxAgg && idxThr < idxAgg, "离线、借用与限流告警主机应排在聚合胶囊之前");

    // 2. 顶部三张资源卡：多机摘要模式
    const kpiHtml = h.slice(h.indexOf('<div class="kpis">'), h.indexOf('<div class="card" style="margin-top:10px">'));
    const cards = kpiHtml.split('<div class="kpi"').slice(1).map(s => '<div class="kpi"' + s);
    const gpuCard = cards.find(c => c.includes("GPU 利用率 · 16 卡"));
    const memCard = cards.find(c => c.includes("显存 · 16 卡"));
    const cpuCard = cards.find(c => c.includes("CPU 占用 · 9 台"));
    ok(gpuCard && memCard && cpuCard, "三张多机资源卡都应存在");

    // GPU 卡：包络带 + 极值摘要 + 24h 本项目利用率保底；悬停为精简摘要，点击弹层完整展示全部 16 卡无截断（#733）
    has(gpuCard, 'class="ch-band"', "GPU 卡 16 卡应画包络带");
    has(gpuCard, "高 node-8·0 74% · 低 node-1·0 18%", "GPU 卡应给精简极值摘要");
    has(gpuCard, "本项目近 24 小时 71%", "GPU 卡必须保底保留本项目近 24 小时利用率");
    has(tips(gpuCard), "点击查看完整明细", "GPU 卡悬停应提示点击查看完整明细");
    ok(!tips(gpuCard).includes("… 另 4 卡"), "GPU 卡悬停不再堆砌并截断逐卡列表");

    // GPU 卡无本项目任务在跑时：保底保留「本项目没有任务在跑」提示
    const S8Idle = {...S8, jobs: S8.jobs.map(j => ({...j, status: "done", end_ts: NOW - 600}))};
    const AI = pjCtx(S8Idle, {events: {}, occ: {}, colors: {}});
    const hIdle = app(AI);
    has(hIdle, "本项目没有任务在跑：是别的项目或进程在用", "多机摘要模式下必须保底保留非本项目在跑提示");
    has(hIdle, "本项目近 24 小时 71%", "多机摘要模式下非本项目在跑与 24h 利用率共存于 2 行内");

    // 显存卡：16 卡（> 4 卡）用总进度条 .meter 而非 .segs，且展示紧凑分桶摘要与紧/宽余量；悬停为精简摘要，点击弹层展示全部 16 卡与 16 进程无截断（#733）
    ok(!memCard.includes('class="segs"') && memCard.includes('class="meter"'), "> 4 卡显存卡应切换总进度条而非逐卡分段条");
    has(memCard, "满 3", "显存卡应统计满载(>90%)卡数");
    has(memCard, "用 6 · 闲 7", "显存卡应统计在用与空闲卡数");
    has(memCard, "紧 ", "显存卡应显示余量最紧");
    has(tips(memCard), "满载(&gt;90%) 3 · 在用 6 · 空闲 7", "显存卡悬停应写明分桶完整口径");
    has(tips(memCard), "点击查看完整明细", "显存卡悬停应提示点击查看完整明细");
    ok(!tips(memCard).includes("… 另 4 卡") && !tips(memCard).includes("… 另 4 个进程"), "显存卡悬停不再堆砌并截断列表");

    // CPU 卡：限流/高占用主机强制前置，绝不被前 6 台正常主机挤出 2 行，且叠画异常折线
    has(cpuCard, 'class="ch-band"', "CPU 卡 ≥ 4 台应画包络带");
    has(cpuCard, 'stroke="var(--bad)"', "CPU 限流告警主机应叠画红色异常线");
    has(cpuCard, 'stroke="var(--warn)"', "CPU 高占用主机应叠画橙色异常线");
    has(cpuCard, "1 台限流（node-7）", "限流主机必须前置显示");
    has(cpuCard, "1 台高占用（node-8）", "高占用主机必须前置显示");
    has(cpuCard, "高 node-7 95% · 低 借 PEER 12%", "CPU 卡第二行应给精简极值摘要");

    // 3. chartHover 悬停收敛：16 卡超 12 行截断 + 平均/最小/最大摘要行
    const svgId = /svg class="ch" id="(ch\d+)"/.exec(gpuCard)[1];
    const hov = run(A, `chartHover({id: "${svgId}", getBoundingClientRect: () => ({left: 0, width: 300}), querySelector: () => ({setAttribute() {}})}, {clientX: 250})`);
    has(hov, "平均 ", "包络图悬停首行应含平均摘要");
    has(hov, "… 另 4 项，其余见下方资源区", "chartHover 超 12 项应截断并提示见下方资源区");

    // 4. 少机模式（2 台）同台主机三卡同色（唯一常量 CC）
    const S2 = {...S8, hosts: S8.hosts.slice(0, 2).map(x => ({...x, gpus: x.gpus.slice(0, 1), busy: x.busy.slice(0, 1)})), lanes: S8.lanes.slice(0, 2), jobs: S8.jobs.slice(0, 2)};
    const A2 = pjCtx(S2, {events: {}, occ: {}, colors: {}});
    const h2 = app(A2);
    const k2 = h2.slice(h2.indexOf('<div class="kpis">'), h2.indexOf('<div class="card" style="margin-top:10px">')).split('<div class="kpi"').slice(1);
    const g2 = k2.find(c => c.includes("GPU 利用率")), c2 = k2.find(c => c.includes("CPU 占用"));
    has(g2, 'background:var(--accent)"></span> node-1', "2 台模式 GPU 卡 node-1 用 CC[0]");
    has(c2, 'background:var(--accent)"></span> node-1', "2 台模式 CPU 卡 node-1 与 GPU 卡同色");
    has(g2, 'background:#1D9E75"></span> node-2', "2 台模式 GPU 卡 node-2 用 CC[1]");
    has(c2, 'background:#1D9E75"></span> node-2', "2 台模式 CPU 卡 node-2 与 GPU 卡同色");

    // 5. 时间线轻量主机筛选（≥ 6 台显示，全部 / 仅运行中 / 单台）
    run(A, "drawTimeline()");
    const bar0 = el(A, "tlbar").innerHTML;
    has(bar0, 'data-tlhf="all" class="on">全部 8', "≥ 6 台时间线应显示全部筛选按钮");
    has(bar0, 'data-tlhf="run" class="">仅运行中 3', "≥ 6 台时间线应显示仅运行中计数");
    has(bar0, 'data-tlhsel', "≥ 6 台时间线应提供单台主机下拉筛选");
    run(A, 'LS.set("tlhost", "run"); drawTimeline()');
    const tlRun = el(A, "tlbox").innerHTML;
    has(tlRun, 'data-thost="node-1"', "仅运行中应保留运行中主机");
    ok(!tlRun.includes('data-thost="node-5"'), "仅运行中应过滤掉无运行任务的空闲主机");
    run(A, 'LS.set("tlhost", "h:node-6"); drawTimeline()');
    const tlOne = el(A, "tlbox").innerHTML;
    has(tlOne, 'data-thost="node-6"', "单台筛选应仅保留选中主机");
    ok(!tlOne.includes('data-thost="node-1"'), "单台筛选应隐藏其他主机");
    // 无运行中任务时选「仅运行中」给出可一键恢复的空态提示
    run(AI, 'LS.set("tlhost", "run"); drawTimeline()');
    has(el(AI, "tlbox").innerHTML, 'data-tlhf="all"', "无运行中主机时应给出切回全部的提示");
    // < 6 台（S2）不显示主机筛选
    run(A2, "drawTimeline()");
    ok(!el(A2, "tlbar").innerHTML.includes("data-tlhf"), "< 6 台不显示时间线主机筛选");

    // 6. HIST_MAP 预索引与 setData 重建
    ok(run(A, 'HIST("node-1").length === 12 && HIST("node-1") === HIST_MAP.get("node-1")'), "初始化应预建 HIST_MAP 并跳过 ok:false");
    run(A, 'setData({...D, history: [{t: NOW - 60, host: "node-1", ok: true, busy: [50, 50], cpu_pct: 40}]})');
    ok(run(A, 'HIST("node-1").length === 1 && HIST("node-2").length === 0'), "setData 应重建 HIST_MAP");

    // 7. 独立项目页 ≥ 4 台主机时底部资源卡默认折叠并提示告警主机；< 4 台保持展开
    has(h, '<details class="res" data-lazy="res"><summary>资源 · 10 台主机', "独立页 ≥ 4 台主机资源卡应默认折叠且懒渲染");
    has(h, "3 台有告警（node-7、node-8、node-off）", "折叠摘要应标出告警台数与主机名");
    ok(!h2.includes('<details class="res"'), "独立页 < 4 台主机资源卡保持默认展开");
  });
  t("project", "项目页可用算力收口与范围外活跃主机标记（#417）：范围外活跃主机展示「范围外」徽章且不随池折叠、移除旧「已还 N 台」尾巴、空范围显示友好空态", () => {
    const oosHost = {...PJ.hosts[0], id: "srv-oos", label: "srv-oos（范围外）", out_of_scope: true, pool_id: "shared", pool_label: "A6000 共有池"};
    const deadRet = {id: "srv-dead", label: "srv-dead", ok: false, returned: NOW - 86400, error: "已归还"};
    const mkPool = i => ({...PJ.hosts[0], id: `p-${i}`, label: `p-${i}`, pool_id: "shared", pool_label: "A6000 共有池", borrow: null, tags: undefined});
    const S = {...PJ, hosts: [oosHost, deadRet, ...[1, 2, 3, 4, 5].map(mkPool)]};
    const C = pjCtx(S, EVN);
    const top = run(C, "topline()"), rc = run(C, 'SS.set("resOpen", true); resourcesCard()');
    clean(top, "范围外顶栏"); clean(rc, "范围外资源卡");
    has(top, '<span class="badge b-warn"', "顶栏范围外活跃主机应有警告徽章");
    has(top, ">范围外</span>", "顶栏范围外活跃主机应标「范围外」");
    has(top, "池·A6000 共有池</span> · 5台", "正常池主机 >= 2 台照常聚合，范围外主机不计入正常池聚合");
    ok(!top.includes("已还 1 台"), "顶栏不再展示旧的「已还 N 台」僵尸尾巴");
    has(rc, "srv-oos（范围外）", "资源卡展示范围外活跃主机");
    has(rc, ">范围外</span>", "资源卡范围外活跃主机同样复用「范围外」徽章");
    // 空可用算力范围：顶栏与资源区均显示清晰空态，不出现空串或 NaN
    const SE = pjCtx({...PJ, hosts: [], lanes: [], jobs: [], alerts: []}, {events: {}, occ: {}, colors: {}});
    const topE = run(SE, "topline()"), rcE = run(SE, "resourcesCard()");
    clean(topE, "空范围顶栏"); clean(rcE, "空范围资源卡");
    has(topE, "暂无可用主机", "空范围顶栏应显示「暂无可用主机」");
    has(rcE, "当前可用算力范围内暂无活跃主机。", "空范围资源卡应显示空态提示");
    // 范围外主机已从 D.hosts 移除，但其已完成的历史车道仍保留在 D.lanes 且任务无显式 host：时间线应通过 lane.host 保留入口，点「全部」可见
    const SH = pjCtx({
      ...PJ,
      hosts: [PJ.hosts[0]],
      lanes: [{id: "old/jobs.txt", label: "车道 1", host: "srv-removed", type: "gpu_queue", total: 1, done: 1, failed: 0, unfinished: 0}],
      jobs: [{id: "done_job", lane: "old/jobs.txt", status: "done", start_ts: NOW - 1800, end_ts: NOW - 600}],
    }, {events: {}, occ: {}, colors: {}});
    run(SH, 'LS.set("tlall", true); drawTimeline()');
    const tlRemoved = el(SH, "tlbox").innerHTML;
    has(tlRemoved, ">srv-removed</text>", "已从 D.hosts 移除但保留历史车道的主机应在时间线中可见");
    has(tlRemoved, "done_job", "历史车道已完成任务应在时间线中可见");
  });
  t("project", "项目页时间线 othersRow 兼容普通用户脱敏 occ（#442）：无 null/undefined 且显示他人占用", () => {
    const anonEv = {
      events: {},
      occ: {
        "srv-a": [
          {p: null, n: "他人占用", lane: null, t0: NOW - 1800, t1: NOW + 900, g: [0], st: "run", other: true},
          {p: null, n: "他人占用", lane: null, t0: NOW + 900, t1: NOW + 2400, g: [], st: "plan", other: true},
        ],
      },
      colors: {"proj-a": "#378ADD"},
    };
    const C = pjCtx(PJ, anonEv);
    run(C, "drawTimeline()");
    const tl = el(C, "tlbox").innerHTML;
    clean(tl, "项目页脱敏 othersRow 时间线");
    has(tl, "他人占用", "项目页 othersRow 应显示「他人占用」");
    const tipStr = tips(tl);
    has(tipStr, "他人占用", "项目页 othersRow 提示应含他人占用");
    ok(!tipStr.includes("null ·") && !tipStr.includes("null [CPU]") && !tipStr.includes("null 他人占用") && !tipStr.includes("情况：null"), "项目页脱敏 othersRow 提示不得拼出 null：" + tipStr);
    ok(!tl.includes("null ·") && !tl.includes("null [CPU]") && !tl.includes("null 他人占用"), "项目页脱敏 othersRow 标签不得拼出 null");
  });
  t("project", "项目页多机顶栏同池 >= 2 折叠、单机短名与 KPI 显存 > 4 卡摘要（#473）", () => {
    const mkG = (i, used, tot = 49152) => ({index: i, name: "SimGPU-48G", util: 20 + i * 10, mem_used: used, mem_total: tot, temp: 55, power: 180, power_limit: 300});
    const hosts = [
      {id: "win-34", label: "34（RTX 3090 原生 Win）", ok: true, gpus: [mkG(0, 45000)], busy: [{i: 0, now: 61, m10: 61, h1: 61, cov: 3600}], cpu: {used: 4, quota: 16, pct: 25}, mounts: []},
      {id: "pool-1", label: "pool-1（A100 节点）", ok: true, pool_label: "共有池A", gpus: [mkG(0, 20000), mkG(1, 2000)], busy: [{i: 0, now: 40, m10: 40, h1: 40, cov: 3600}, {i: 1, now: 10, m10: 10, h1: 10, cov: 3600}], cpu: {used: 6, quota: 16, pct: 38}, mounts: []},
      {id: "pool-2", label: "pool-2（A100 节点）", ok: true, pool_label: "共有池A", gpus: [mkG(0, 20000), mkG(1, 1000)], busy: [{i: 0, now: 30, m10: 30, h1: 30, cov: 3600}, {i: 1, now: 0, m10: 0, h1: 0, cov: 3600}], cpu: {used: 5, quota: 16, pct: 31}, mounts: []},
      {id: "pool-3", label: "pool-3（A100 节点）", ok: false, error: "SSH 断线", pool_label: "共有池A", gpus: [], mounts: []},
      {id: "brw-1", label: "brw-1（借自 PEER）", ok: true, borrow: {holder: "PEER", until: NOW + 3600}, pool_label: "共有池A", gpus: [], cpu: {used: 1, quota: 8, pct: 12}, mounts: []},
    ];
    const S = {
      id: "proj-473", title: "多机精简测试", generated: NOW, interval: 120, refresh: 60,
      thresholds: {stale_s: 420}, alerts: [], markers: [], groups: [], hosts,
      lanes: [{id: "l1", label: "车道 1", host: "win-34", type: "gpu_queue", alive: true, pid: 2345, managed: true, total: 1, done: 0, failed: 0, unfinished: 1}],
      jobs: [{id: "j1", lane: "l1", status: "running", hold: false, start_ts: NOW - 600, eta_ts: NOW + 1800, est_min: 40, dur_min: 40, elapsed_min: 10, remaining_min: 30, eta_source: "清单估时"}],
      history: [], attempts: [],
    };
    const C = pjCtx(S, {events: {}, occ: {}, colors: {}});
    const h = app(C); clean(h, "#473 顶栏与 KPI");
    const top = h.split('<div class="kpis">')[0];
    // 1. 同池仅 2 台正常在线即折叠为紧凑药丸；离线与借用仍前置单列
    has(top, 'data-pool-jump="共有池A"', "同池 2 台正常在线即应折叠为可点击药丸");
    has(top, "池·共有池A</span> · 2台", "折叠药丸文案应为紧凑格式");
    has(tips(top), "共有算力池：共有池A（2 台在线）", "折叠药丸悬停应含逐台在线摘要");
    has(tips(top), "pool-1（A100 节点）：在线", "折叠药丸悬停应含完整主机名");
    ok(!top.includes("pool-1（A100 节点）</span>"), "折叠后的同池正常主机不应再单列在顶栏");
    ok(top.indexOf("pool-3") < top.indexOf("池·共有池A</span> · 2台") && top.indexOf("借 PEER") < top.indexOf("池·共有池A</span> · 2台"), "离线与借用主机应前置在折叠药丸之前，且借用主机顶栏统一用 hostShort 的「借 PEER」");
    has(tips(top), "brw-1（借自 PEER）", "借用主机完整 h.label 仍保留在悬停 tip 中");
    // 2. 顶栏单机用短名去掉括号备注，完整 h.label 放 tip，资源卡仍显示完整 h.label
    has(top, "> 34</span>", "顶栏单机应去掉括号内长备注");
    ok(!top.includes("RTX 3090 原生 Win</span>"), "顶栏正文不应出现括号备注");
    has(tips(top), "34（RTX 3090 原生 Win）", "完整 h.label 应保留在顶栏悬停 tip 中");
    has(run(C, 'SS.set("resOpen", true); resourcesCard()'), "34（RTX 3090 原生 Win）", "下方资源区展开后仍保留完整主机名");
    // 3. 点击聚合药丸自动展开 details.res 并定位
    let scrolled = false;
    run(C, 'document.querySelector = s => s === "details.res" ? {open: false} : null; document.querySelectorAll = () => [{dataset: {pool: "共有池A"}, scrollIntoView() { globalThis._sc473 = true; }}];');
    const jumpBtn = {dataset: {poolJump: "共有池A"}, matches: s => s.includes("[data-pool-jump]"), closest(s) { return s.includes("[data-pool-jump]") ? this : null; }};
    fire(C, "click", jumpBtn);
    ok(run(C, 'SS.get("resOpen", false) === true && globalThis._sc473 === true'), "点击聚合药丸应展开资源区并滚动定位");
    // 4. 5 卡（> 4 卡）显存 KPI 切换为总进度条 + 紧凑分桶摘要 + 紧/宽极值
    const kpiHtml = h.slice(h.indexOf('<div class="kpis">'), h.indexOf('<details class="res"'));
    const memCard = kpiHtml.split('<div class="kpi"').slice(1).map(s => '<div class="kpi"' + s).find(c => c.includes("显存 · 5 卡"));
    ok(memCard && !memCard.includes('class="segs"') && memCard.includes('class="meter"'), "5 卡（> 4 卡）显存卡应切换为总进度条");
    has(memCard, "满 1", "5 卡显存卡应展示紧凑分桶摘要");
    has(memCard, "用 2 · 闲 2", "5 卡显存卡应展示在用与空闲数");
    has(memCard, "紧 win-34 4G · 宽 pool-2·1 47G", "显存极值副标题应精简为「紧/宽」");
    const gpuCard = kpiHtml.split('<div class="kpi"').slice(1).map(s => '<div class="kpi"' + s).find(c => c.includes("GPU 利用率 · 5 卡"));
    has(gpuCard, "高 win-34 61% · 低 pool-2·1 0%", "GPU 极值副标题应精简为「高/低」");
  });
  t("project", "项目页任务明细优化（#473）：空车道隐藏、状态计数与关键词搜索、排障信息、分批展开/收起", () => {
    const lanes = [
      {id: "lane-a", label: "车道 A", host: "srv-a", type: "gpu_queue", alive: true, pid: 1234, managed: true, total: 68, done: 64, failed: 2, unfinished: 4},
      {id: "lane-b", label: "车道 B", host: "srv-a", type: "gpu_queue", alive: false, managed: true, total: 2, done: 2, failed: 0, unfinished: 0},
    ];
    const jobs = [
      {id: "train_run_1", lane: "lane-a", group: "g1", status: "running", progress: [120, 500], start_ts: NOW - 600, eta_ts: NOW + 1800, est_min: 40, dur_min: 40, elapsed_min: 10, remaining_min: 30, eta_source: "清单估时", artifact_dir: "out/run1", last_line: "step 120 loss=0.31"},
      {id: "train_fail_reason", lane: "lane-a", group: "g1", status: "failed", end_ts: NOW - 300, est_min: 20, dur_min: 20, fail_reason: "CUDA OOM at batch 8", last_line: "RuntimeError: out of memory"},
      {id: "train_fail_rc", lane: "lane-a", group: "g1", status: "failed", end_ts: NOW - 200, est_min: 20, dur_min: 20, rc: 137, last_line: "Killed"},
      {id: "train_wait_dep", lane: "lane-a", group: "g1", status: "queued", plan_start_ts: NOW + 1800, eta_ts: NOW + 3600, est_min: 30, dur_min: 30, after: [["proj-det", "train_run_1"], ["other-p", "prep_data"]]},
      ...Array.from({length: 64}, (_, i) => ({id: `hist_done_${String(i + 1).padStart(2, "0")}`, lane: "lane-a", group: "g1", status: "done", start_ts: NOW - (i + 2) * 600, end_ts: NOW - (i + 1) * 600, est_min: 10, dur_min: 10, actual_min: 10, artifact_dir: i === 55 ? "out/needle_dir" : ""})),
      {id: "b_done_1", lane: "lane-b", group: "g1", status: "done", start_ts: NOW - 3600, end_ts: NOW - 3000, est_min: 10, dur_min: 10, actual_min: 10},
      {id: "b_done_2", lane: "lane-b", group: "g1", status: "done", start_ts: NOW - 3000, end_ts: NOW - 2400, est_min: 10, dur_min: 10, actual_min: 10},
    ];
    const S = {
      id: "proj-det", title: "任务明细测试", generated: NOW, interval: 120, refresh: 60,
      thresholds: {stale_s: 420}, alerts: [], markers: [],
      groups: [{id: "g1", label: "主实验", color: "#2f6fdd", status: "运行中", total: 70, done: 66, running: 1, queued: 1, failed: 2, ratios: []}],
      hosts: [PJ.hosts[0]], lanes, jobs, history: [], attempts: [],
    };
    const C = pjCtx(S, {events: {}, occ: {}, colors: {}});
    ok(!app(C).includes('id="jdet-body"'), "默认折叠态不应构建任务明细重型 DOM");
    run(C, 'SS.set("jobsOpen", true); render()');
    const h0 = app(C); clean(h0, "任务明细默认未完成视图");
    // 1. 状态按钮补计数 + 隐藏 0 匹配车道（lane-b 全是 done，在 open 视图下应隐藏）
    has(h0, 'data-f="open" class="on">未完成 (4)<', "未完成按钮应带计数");
    has(h0, 'data-f="all" class="">全部 (70)<', "全部按钮应带计数");
    has(h0, 'data-f="failed" class="">失败 (2)<', "失败按钮应带计数");
    has(h0, 'data-lane="lane-a"', "有匹配任务的车道应渲染");
    ok(!h0.includes('data-lane="lane-b"'), "0 匹配车道应被隐藏，不空表刷屏");
    has(h0, "另有 1 条车道无匹配", "应展示隐藏车道数提示");
    // 2. 现有列内补齐排障信息：progress、fail_reason、退出码、after 依赖
    has(h0, "120/500", "运行中有 progress 应在状态旁展示 step/total");
    has(h0, "CUDA OOM at batch 8", "失败行应优先展示 fail_reason");
    has(h0, "退出码 137 · Killed", "无 fail_reason 的失败行应展示退出码");
    has(h0, "等 train_run_1、other-p 的 prep_data", "排队带 after 依赖的行应展示「等 <依赖>」");
    // 3. 关键词搜索（按产物目录匹配）+ 局部刷新 + 0 匹配统一空态
    run(C, 'SS.set("jq", "needle_dir"); LS.set("filter", "all"); render()');
    const hSearch = app(C);
    has(hSearch, 'data-f="all" class="on">全部 (1)<', "关键词搜索应同步更新状态按钮计数");
    has(hSearch, 'id="job-hist_done_56"', "关键词搜索应匹配产物目录");
    ok(!hSearch.includes('id="job-train_run_1"'), "不匹配关键词的任务应被过滤");
    run(C, 'SS.set("jq", "no_such_keyword_xyz"); render()');
    const hEmpty = app(C);
    has(hEmpty, "没有符合条件的任务（可切换状态或清空搜索）", "全无匹配时应展示统一空态");
    ok(!hEmpty.includes("另有 "), "全无匹配时不应再拼隐藏车道尾巴");
    // 搜索框聚焦时受 editing("app") 保护，15 秒轮询 redraw() 暂缓重绘
    run(C, 'document.activeElement = {tagName: "INPUT", type: "search", closest(s) { return s.includes("input") ? this : null; }}; PENDING = false; redraw();');
    ok(run(C, 'PENDING === true'), "搜索框聚焦时 redraw 应被 editing 拦住并记 PENDING");
    run(C, 'document.activeElement = null;');
    // 4. 分批展开（默认 12，每次 +50）与收起
    run(C, 'SS.set("jq", ""); LS.set("filter", "all"); render()');
    const hAll1 = app(C);
    has(hAll1, 'data-more="lane-a">再显示 50 个（剩余 56）<', "默认 12 条，68 条任务应提示再显示 50 个（剩余 56）");
    ok(!hAll1.includes('data-less="lane-a"'), "未展开时不应显示收起按钮");
    const moreBtn = {dataset: {more: "lane-a"}, matches: s => s.includes("[data-more]"), closest(s) { return s.includes("[data-more]") ? this : null; }};
    let rrCount = 0;
    run(C, 'const _rr519 = rerender; globalThis._rr519Cnt = 0; rerender = () => { globalThis._rr519Cnt++; return _rr519(); };');
    fire(C, "click", moreBtn);
    const hAll2 = el(C, "jdet-body").innerHTML;
    has(hAll2, 'data-more="lane-a">再显示 6 个（剩余 6）<', "点击一次 +50 后应局部刷新 #jdet-body 显示 62 条，剩余 6 条");
    has(hAll2, 'data-less="lane-a">收起<', "展开后应提供收起按钮");
    ok(run(C, "globalThis._rr519Cnt === 0"), "分页按钮应走 patchJobDetails 局部刷新，不触发整页 rerender");
    fire(C, "click", moreBtn);
    const hAll3 = el(C, "jdet-body").innerHTML;
    ok(!hAll3.includes('data-more="lane-a"'), "全部展开后不再显示再显示按钮");
    has(hAll3, 'data-less="lane-a">收起<', "全部展开后仍保留收起按钮");
    const lessBtn = {dataset: {less: "lane-a"}, matches: s => s.includes("[data-less]"), closest(s) { return s.includes("[data-less]") ? this : null; }};
    fire(C, "click", lessBtn);
    has(el(C, "jdet-body").innerHTML, 'data-more="lane-a">再显示 50 个（剩余 56）<', "点击收起后应还原为默认 12 条");
    ok(run(C, "globalThis._rr519Cnt === 0"), "收起按钮同样不触发整页 rerender");
    // 5. #519：JOBS_BY_LANE 索引、CH 清理、折叠区 toggle 展开补渲染与搜索按帧刷新（#650）
    ok(run(C, 'JOBS_BY_LANE instanceof Map && jobsOf("lane-a").length === 68'), "setData/初始化应预建 JOBS_BY_LANE 索引");
    run(C, 'CH.staleKey = {dummy: true}; render();');
    ok(run(C, '!("staleKey" in CH)'), "render() 应清空旧 CH 引用");
    run(C, `
      globalThis._jqTimers = []; globalThis._jqFrames = [];
      setTimeout = (fn, ms) => { globalThis._jqTimers.push({fn, ms}); return globalThis._jqTimers.length; };
      clearTimeout = () => {};
      requestAnimationFrame = fn => { globalThis._jqFrames.push(fn); return globalThis._jqFrames.length; };
    `);
    const inp = {value: "needle_dir", closest: s => s.includes("[data-jq]") ? inp : null};
    fire(C, "input", inp); fire(C, "input", inp);
    // #650：不等停手，下一帧就筛；同一帧里连敲的合成一次
    ok(run(C, 'globalThis._jqTimers.length === 0 && globalThis._jqFrames.length === 1'), "搜索框 input 应排到下一帧、不走定时器防抖，同一帧连敲只排一次");
    run(C, 'globalThis._jqFrames[0]()');
    has(el(C, "jdet-body").innerHTML, 'id="job-hist_done_56"', "下一帧应局部刷新匹配结果");
    // 折叠区展开补渲染（hydrateLazy）
    const lazyJobs = {open: true, dataset: {lazy: "jobs"}, removed: false, body: {innerHTML: ""}, matches: s => s === "details",
      removeAttribute(k) { if (k === "data-lazy") { delete this.dataset.lazy; this.removed = true; } },
      querySelector(s) { return s.includes(".lazy-body") ? this.body : null; }};
    fire(C, "toggle", lazyJobs);
    ok(lazyJobs.removed && lazyJobs.body.innerHTML.includes('id="jdet-body"'), "details.jobs 首次展开 toggle 应按需补渲染内部 DOM");
  });

  t("project", "降采样快照带 history_step 时，chart/summaryChart/hostSeries 按 history_step 计算断档门槛不误断且真实掉线仍断开（#504）", () => {
    const t0 = NOW - 3600;
    // interval=30 但 history_step=240：相邻点间隔 240s（远大于 30*3.5=105s，但小于 240*3.5=840s）应连续不断；间隔 1000s 应断开
    const hist = [
      {t: t0, host: "srv-a", ok: true, util: [80], busy: [80], cpu_pct: 40},
      {t: t0 + 240, host: "srv-a", ok: true, util: [82], busy: [82], cpu_pct: 42},
      {t: t0 + 480, host: "srv-a", ok: true, util: [84], busy: [84], cpu_pct: 44},
      {t: t0 + 1480, host: "srv-a", ok: true, util: [60], busy: [60], cpu_pct: 30},
      {t: t0 + 1720, host: "srv-a", ok: true, util: [62], busy: [62], cpu_pct: 32},
    ];
    const DS = {...PJ, interval: 30, history_step: 240, history: hist};
    const A = pjCtx(DS, EVN);
    ok(run(A, "histStep()") === 240, "histStep 应取 max(interval, history_step)");
    const svg = run(A, `chart({series: [{name: "g", color: "#2f6fdd", pts: HIST("srv-a").map(p => [p.t, p.busy[0]])}], t0: ${t0}, t1: ${NOW}, ymax: 100, area: false})`);
    const m = svg.match(/<path d="([^"]+)" fill="none"/);
    ok(m && (m[1].match(/M/g) || []).length === 2, `应恰有 2 段折线（前 3 点连续、1000s 后真实断档另起一段），实际：${m?.[1]}`);
    const hs = run(A, `hostSeries(HIST("srv-a"), [], p => p.busy[0], {t0: ${t0}, t1: ${NOW}}, false)`);
    ok(hs.segs.length === 2 && hs.segs[0].length === 3 && hs.segs[1].length === 2, `hostSeries 分段不对：${JSON.stringify(hs.segs.map(s => s.length))}`);
    const sumSvg = run(A, `summaryChart([{name: "srv-a", pts: HIST("srv-a").map(p => [p.t, p.busy[0]])}], {t0: ${t0}, t1: ${NOW}})`);
    clean(sumSvg, "降采样 summaryChart");
    has(sumSvg, "<path", "降采样 summaryChart 应正常产出路径");
  });

  ta("project", "首屏同步渲染不等待 events.json，按时间线窗口按需拉取 ?days=N 且切窗口清 ETag（#509）", async () => {
    const P = mkCtx(pgSrc, PJ, {filename: "page.js"});
    // 1. 启动时立即同步渲染（即使 events.json 尚未 resolve）
    ok(P.document.getElementById("app").innerHTML.includes("时间线"), "LIVE 模式下首屏应同步完成渲染，不应等待 events.json");
    // 2. 验证默认近景窗口拉取 events.json?days=2，切 7 天补拉 days=7，切回近景不重发，切全部补拉 days=30
    run(P, `
      CALLS = []; TL_DRAWS = 0;
      const _draw0 = drawTimeline;
      drawTimeline = () => { TL_DRAWS++; return _draw0(); };
      EVOK = false; EV_DAYS = 0; EV_INFLIGHT = 0; etagClear();
      fetch = (u, o) => {
        CALLS.push([u, o?.headers?.["If-None-Match"] || null]);
        if (u === "events.json?days=2" && o?.headers?.["If-None-Match"] === '"e2"') {
          return Promise.resolve({ok: false, status: 304, headers: {get: () => '"e2"'}, json: async () => { throw new Error("304"); }});
        }
        const tag = u.includes("days=2") ? '"e2"' : u.includes("days=7") ? '"e7"' : '"e30"';
        return Promise.resolve({
          ok: true, status: 200,
          headers: {get: k => k.toLowerCase() === "etag" ? tag : null},
          json: async () => (${JSON.stringify(EVN)}),
        });
      };
    `);
    await run(P, "loadEvents()");
    ok(run(P, "CALLS.length === 1 && CALLS[0][0] === 'events.json?days=2' && EV_DAYS === 2 && EVOK"), "默认窗口应只拉 events.json?days=2：" + run(P, "JSON.stringify(CALLS)"));
    // 同窗口再次 loadEvents 应携带 If-None-Match 并命中 304
    const changed304 = await run(P, "loadEvents()");
    ok(!changed304 && run(P, "CALLS.length === 2 && CALLS[1][1] === '\"e2\"'"), "同窗口应带 ETag 并命中 304：" + run(P, "JSON.stringify(CALLS)"));
    // 切换到 7 天：自动触发 events.json?days=7 且不带旧 ETag，到达后局部刷新时间线
    run(P, `TL_DRAWS = 0; tlClick({dataset: {tl: "week"}})`);
    for (let i = 0; i < 20; i++) await Promise.resolve();
    ok(run(P, "CALLS.length === 3 && CALLS[2][0] === 'events.json?days=7' && CALLS[2][1] === null && EV_DAYS === 7"), "切 7 天应补拉 events.json?days=7 且清旧 ETag：" + run(P, "JSON.stringify(CALLS)"));
    ok(run(P, "TL_DRAWS >= 2"), "补拉完成后应局部重绘时间线");
    // 切回近景：已加载 7 天覆盖 2 天，不应重发请求
    run(P, `tlClick({dataset: {tl: "near"}})`);
    for (let i = 0; i < 10; i++) await Promise.resolve();
    ok(run(P, "CALLS.length === 3"), "切回更短窗口不应重复发请求：" + run(P, "JSON.stringify(CALLS)"));
    // 切换到全部（或拖动到 15 天前）：按需补拉 events.json?days=30
    run(P, `TL.v = {a: -20 * 86400, b: 3600}; drawTimeline()`);
    for (let i = 0; i < 20; i++) await Promise.resolve();
    ok(run(P, "CALLS.length === 4 && CALLS[3][0] === 'events.json?days=30' && CALLS[3][1] === null && EV_DAYS === 30"), "拖到 20 天前应补拉 events.json?days=30：" + run(P, "JSON.stringify(CALLS)"));
    // 3. 慢响应合并同窗口在途请求：首次 loadEvents 尚未完成时 poll() 复用在途 Promise，不递增 EV_REQ 作废它
    run(P, `
      TL.v = null; LS.set("tl", "near");
      EVOK = false; EV_DAYS = 0; EV_INFLIGHT = 0; EV_PROM = null; etagClear();
      SLOW_EV_CALLS = 0; SLOW_RESOLVE = null;
      fetch = u => {
        if (u.startsWith("snapshot.json")) {
          return Promise.resolve({ok: false, status: 304, headers: {get: () => null}, json: async () => ({})});
        }
        SLOW_EV_CALLS++;
        return new Promise(res => { SLOW_RESOLVE = () => res({ok: true, status: 200, headers: {get: () => '"e2s"'}, json: async () => (${JSON.stringify(EVN)})}); });
      };
      P1 = loadEvents();
      P2 = poll();
    `);
    for (let i = 0; i < 10; i++) await Promise.resolve();
    ok(run(P, "SLOW_EV_CALLS === 1"), "同窗口在途请求期间 poll() 应复用在途 Promise 而非重发：" + run(P, "SLOW_EV_CALLS"));
    run(P, "SLOW_RESOLVE()");
    await run(P, "Promise.all([P1, P2])");
    ok(run(P, "EVOK === true && EV_DAYS === 2 && EV_PROM === null"), "慢响应完成后应正常置位 EVOK 与 EV_DAYS");
  });
  t("project", "项目页存储 tooltip 按角色区分我的服务器 / 组内服务器（#549）", () => {
    const PUser = pjCtx(PJ, EVN);
    run(PUser, 'ME = {name: "pooluser", role: "user", admin: false, write: true}; render();');
    const hUser = app(PUser);
    clean(hUser, "#549 普通用户项目页");
    has(hUser, "按人看在我的服务器的「共享盘」");
    ok(!hUser.includes("按人看在组内服务器的「共享盘」"), "普通用户项目页存储提示不应写组内服务器");
    const PAdmin = pjCtx(PJ, EVN);
    run(PAdmin, 'ME = {name: "boss", role: "admin", admin: true, write: true}; render();');
    const hAdmin = app(PAdmin);
    clean(hAdmin, "#549 管理员项目页");
    has(hAdmin, "按人看在组内服务器的「共享盘」");
  });
  t("project", "项目页主机在途平台操作期间连不上展示温和操作徽标，不标红报错（#562）", () => {
    const M = JSON.parse(JSON.stringify(PJ));
    const h0 = M.hosts.find(x => !x.pool && !x.ephemeral && !x.returned);
    h0.ok = false;
    h0.stale = true;
    h0.last_ok = NOW - 120;
    h0.error = "ssh timeout";
    h0.op_kind = "maint";
    h0.op_label = "维护中";
    const Q = pjCtx(M, EVN);
    run(Q, 'SS.set("resOpen", true); render();');
    const h = app(Q);
    clean(h, "#562 项目页维护中");
    has(h, '<span class="badge b-warn', "项目页顶栏与资源卡应显示温和琥珀状态徽标");
    has(h, ">准备中</span>", "在途平台操作应归入全站统一 5 状态词「准备中」");
    has(tips(h), "维护中", "具体原因「维护中」应保留在悬停提示中");
    ok(!h.includes('style="color:var(--bad)">（显示 '), "操作中旧数据提示不应标红");
  });
  t("project", "#581 算力池共享清单：一条稳定的逻辑车道画在池那一组下，在跑的行写认领它的那台，失联的标冻结，待核验的不排", () => {
    const A = pjCtx(J("project_shared.json"), EVN), h = app(A); clean(h, "项目页");
    has(h, "算力池共享清单 1 条"); has(tips(h), "合计同时最多 2 行"); ok(!h.includes("等迁进"), "顶栏只写共享清单");
    ok(run(A, "awayText(D.jobs.find(j => j.id === 'sh_1'))") === "由 srv-a 认领", "在跑的行写认领它的那台");
    has(run(A, "awayText(D.jobs.find(j => j.id === 'sh_2'))"), "所有权冻结", "失联主机认领的行标冻结");
    ok(run(A, "stOf(D.jobs.find(j => j.id === 'sh_v'))[0]") === "待核验" && run(A, "stOf(D.jobs.find(j => j.id === 'sh_2'))[0]") === "冻结", "状态徽标");
    run(A, 'SS.set("jobsOpen", true); render()'); const hj = app(A); clean(hj, "任务明细"); has(hj, "待核验"); has(hj, "由 srv-a 认领");
    run(A, `TL.v = {a: ${-4 * H}, b: ${4 * H}}; drawTimeline()`);
    const tl = el(A, "tlbox").innerHTML; clean(tl, "时间线");
    const labs = [...tl.matchAll(/<text class="lab"[^>]*>(.*?)<\/text>/g)].map(m => m[1]);
    ok(labs.filter(x => x.includes("车道 1 · s")).length === 1, "共享清单只画一条车道：" + JSON.stringify(labs));
    for (const id of ["sh_1", "sh_2", "sh_3"]) ok((tl.match(new RegExp(`data-id="${id}"`, "g")) || []).length === 1, id + " 该画一次");
    ok(!tl.includes('data-id="sh_v"'), "待核验的没有预计时刻、不画");
    has(tips(tl), "算力池共享清单：池内各台逐行认领，全池同时最多 2 行", "行名悬停");
    has(tips(tl), "由 srv-a 认领（算力池共享清单，池内各台逐行认领）", "条的悬停");
    // #671 B4 同盘域 domain：顶栏、车道与条的悬停都写同盘，不写算力池、池内各台
    has(h, "同盘共享清单 1 条", "顶栏另列同盘共享清单"); ok(!h.includes("算力池共享清单 2 条"), "域的清单不算进算力池");
    has(tips(h), "同盘共享清单：同一共享盘上这个项目能用的几台逐行认领，par 是各台合计同时跑几行", "顶栏悬停写同盘");
    ok(labs.filter(x => x.includes("车道 1 · d")).length === 1, "域的共享清单也只画一条车道：" + JSON.stringify(labs));
    has(tips(tl), "同盘共享清单：同一共享盘上这个项目能用的几台逐行认领，各台合计同时最多 3 行", "域车道的行名悬停");
    has(tips(tl), "由 srv-a 认领（同盘共享清单，同一共享盘上这个项目能用的几台逐行认领）", "域任务条的悬停");
    has(tips(tl), "同盘共享清单\n同盘共享清单：同一共享盘上这个项目能用的几台逐行认领，不是一台主机", "域那一组的表头悬停");
    has(tips(tl), "算力池\n算力池共享清单：池内各台逐行认领，不是一台主机", "池那一组的表头悬停");
    ok(!tips(tl).includes("同盘共享清单\n蓝底蓝线") && !tips(tl).includes("算力池\n蓝底蓝线"), "伪主机的表头不写整机 GPU 与 CPU");
  });
  t("project", "#649 共享清单的失败尝试画在池那条逻辑车道上，不在认领它的成员下另起一行", () => {
    const d = J("project_shared.json"), sl = "ps/jobs/s.txt";
    // srv-m：池成员，本项目在它上面没有自己的车道；srv-b：本项目另有车道的成员。两台都有共享清单的失败尝试
    d.hosts.push({...d.hosts[0], id: "srv-m", label: "srv-m（池成员）", pool_id: "shared", pool_label: "共有算力池"});
    d.attempts = [...d.attempts, {name: "sh_x", lane: sl, t0: NOW - 2.5 * H, t1: NOW - 2.5 * H + 90, host: "srv-m"},
      {name: "sh_y", lane: sl, t0: NOW - 1.5 * H, t1: NOW - 1.5 * H + 60, host: "srv-b"}];
    const A = pjCtx(d, EVN), rows = [];
    run(A, "const __ts = tlShow; tlShow = (b, rs, o) => { __rows = rs.map(r => r.key); return __ts(b, rs, o); }");
    for (const all of [false, true]) {
      run(A, `LS.set("tlall", ${all}); TL.v = {a: ${-4 * H}, b: ${4 * H}}; drawTimeline()`);
      const keys = run(A, "__rows"), tl = el(A, "tlbox").innerHTML;
      clean(tl, "时间线");
      ok(!keys.includes("host:srv-m"), `池成员只因共享清单的尝试不该单列一组（显示全部=${all}）：` + JSON.stringify(keys));
      ok(keys.filter(k => k.endsWith(":" + sl)).length === 1 && keys.includes("lane:pool:" + sl), `共享清单只画池那一条（显示全部=${all}）：` + JSON.stringify(keys));
      rows.push(tl);
    }
    const tp = tips(rows[1]);
    // 尝试只有起止（collect._attempts），时长按 t1 - t0 算，不再写成「—」
    const dx = run(A, "dur(90)"), dy = run(A, "dur(60)");
    has(tp, `sh_x（${dx} · srv-m）`, "尝试画在池那条车道上，悬停写是哪台");
    has(tp, `sh_y（${dy} · ${run(A, "hostShort(hostOf(\"srv-b\"))")}）`, "在别的成员上的尝试同样画在池那条车道上：" + (tp.match(/.{0,80}sh_y.{0,40}/) || [""])[0]);
    ok(run(A, `rowAtt(D.lanes.find(l => l.id === "${sl}"), "srv-b").length`) === 0 && run(A, `rowAtt(D.lanes.find(l => l.id === "${sl}"), "pool").length`) === 2, "rowAtt 按 onRow 归到池那一行");
  });
  t("project", "#732 项目页时间线「按车道 / 按主机」视图切换、池外借用机展开与共享清单表头提示", () => {
    // 1. 无共享清单的项目页：不出现「按车道 / 按主机」切换控件
    const Plain = pjCtx(PJ, EVN);
    run(Plain, "drawTimeline()");
    ok(!el(Plain, "tlbar").innerHTML.includes("data-tlmode"), "无共享清单时不显示视图切换控件");

    // 2. 共享清单 + 池成员 + 池外借用机 + 排队未认领 + 失败尝试 + 跨任务依赖
    const d = J("project_shared.json"), sl = "ps/jobs/s.txt";
    // 给池成员 srv-a / srv-b 补齐 caps.pool 与历史采样；新增池外借用机 srv-ext（带 borrow 与 lease_end、历史曲线）
    for (const h of d.hosts) {
      if (h.id === "srv-a" || h.id === "srv-b") {
        h.pool_id = "shared";
        h.pool_label = "共有算力池";
        h.caps = {source: "hosts", link: "ssh", ops: [], runner: "worker", home: ["shared", ""], disk_scan: "shared", claim: true, lifetime: "owned", deadline: false, billing: "none", platform_ops: "none", tenancy: "public", keepalive: "none", pool: "shared"};
      }
    }
    d.hosts.push({
      id: "srv-ext", label: "srv-ext（池外借用）", ok: true,
      gpus: [{index: 0, name: "RTX", util: 65, mem_used: 8192, mem_total: 24576, temp: 60, power: 200, power_limit: 350}],
      cpu: {used: 4, quota: 16, cpus: 16, pct: 25},
      borrow: {holder: "组员乙", until: NOW + 2 * H},
      lease_end: NOW + 3 * H,
      caps: {source: "hosts", link: "ssh", ops: [], runner: "worker", home: ["shared", ""], disk_scan: "shared", claim: true, lifetime: "borrowed", deadline: true, billing: "none", platform_ops: "none", tenancy: "borrowed", keepalive: "none", pool: null},
    });
    d.history = [
      ...(d.history || []),
      {t: NOW - 3 * H, host: "srv-a", ok: true, busy: [80], cpu_pct: 40},
      {t: NOW - 1 * H, host: "srv-a", ok: true, busy: [90], cpu_pct: 55},
      {t: NOW - 3 * H, host: "srv-ext", ok: true, busy: [50], cpu_pct: 20},
      {t: NOW - 1 * H, host: "srv-ext", ok: true, busy: [70], cpu_pct: 35},
    ];
    // 增加池外借用机认领的已完成任务与失败尝试，以及跨机依赖 sh_1 -> sh_3
    d.jobs.push({
      id: "sh_ext_done", lane: sl, group: d.groups[0]?.id || "g1", status: "done",
      start_ts: NOW - 2.5 * H, end_ts: NOW - 1.5 * H, est_min: 60, actual_min: 60, host: "srv-ext",
    });
    const sh3 = d.jobs.find(j => j.id === "sh_3");
    if (sh3) sh3.deps = [[d.id, "sh_1"]];
    d.attempts = [...(d.attempts || []), {name: "sh_ext_fail", lane: sl, t0: NOW - 2.8 * H, t1: NOW - 2.7 * H, host: "srv-ext"}];

    const A = pjCtx(d, EVN);
    run(A, "const __ts = tlShow; tlShow = (b, rs, o) => { __rows = rs.map(r => r.key); return __ts(b, rs, o); }");
    run(A, `TL.v = {a: ${-4 * H}, b: ${4 * H}}; drawTimeline()`);

    // 2a. 默认「按车道」视图
    const barLane = el(A, "tlbar").innerHTML;
    has(barLane, 'data-tlmode="lane" class="on"', "默认选中按车道");
    has(barLane, 'data-tlmode="host"', "提供按主机切换按钮");
    const tlLane = el(A, "tlbox").innerHTML;
    clean(tlLane, "#732 按车道时间线");
    has(tlLane, "算力池 +借 组员乙", "按车道表头提示池外借用机短名");
    const tipLane = tips(tlLane);
    ok(!tipLane.includes("卡与 CPU 看那台的表头"), "不应再包含过时的卡与 CPU 文案");
    has(tipLane, "切到时间线右上「按主机」视图", "按车道悬停引导切换到按主机视图");
    has(tipLane, "借 组员乙（池外借用）：完成 1", "按车道悬停列出池外借用机认领统计");
    has(tipLane, "srv-a：在跑 1", "按车道悬停列出池成员认领统计");
    ok(!run(A, "__rows").includes("host:srv-ext"), "按车道下池外借用机不单列物理机行");
    for (const id of ["sh_1", "sh_2", "sh_3", "sh_ext_done"]) {
      ok((tlLane.match(new RegExp(`data-id="${id}"`, "g")) || []).length === 1, "按车道下 " + id + " 恰画一次");
    }

    // 2b. 切换到「按主机」视图
    run(A, 'LS.set("tlmode", "host"); drawTimeline()');
    const barHost = el(A, "tlbar").innerHTML;
    has(barHost, 'data-tlmode="host" class="on"', "切到按主机后按钮高亮");
    const rowsHost = run(A, "__rows"), tlHost = el(A, "tlbox").innerHTML;
    clean(tlHost, "#732 按主机时间线");
    ok(rowsHost.includes("host:srv-a") && rowsHost.includes("host:srv-ext"), "按主机下展开池成员与池外借用机物理机行：" + JSON.stringify(rowsHost));
    ok(rowsHost.includes("lane:srv-ext:" + sl), "池外借用机行下挂载共享清单认领行：" + JSON.stringify(rowsHost));
    ok(rowsHost.includes("host:pool") && rowsHost.includes("lane:pool:" + sl), "存在未认领排队任务 sh_3 时保留共享池待认领行");
    has(tlHost, "算力池 · 待认领", "按主机下伪主机表头标注待认领");
    ok(!tlHost.includes("（共享）"), "物理机下的共享认领行不再重复标注（共享），把左栏宽度还给清单名");
    ok(!tlHost.includes("在这台跑完"), "共享认领行不应误写「在这台跑完」");
    has(tlHost, 'class="tl-expiry"', "池外借用机行复用 U3a expiryLine 绘制到期截止线");
    ok(run(A, "!!TLH['srv-a'] && !!TLH['srv-ext']"), "展开后的池成员与池外借用机均渲染 GPU/CPU 曲线并填充 TLH");
    const tipHost = tips(tlHost);
    has(tipHost, "由 srv-ext（池外借用） 认领", "物理机下共享认领行悬停写明认领关系");
    has(tipHost, "sh_ext_fail", "失败尝试按 x.host 归入池外借用机行");
    has(tlHost, 'data-a="sh_1" data-b="sh_3"', "按主机下跨物理机与待认领行的依赖连线正常绘制");
    // 严格分区：每个任务恰好画一次，无丢失无重复
    for (const id of ["sh_1", "sh_2", "sh_3", "sh_ext_done"]) {
      ok((tlHost.match(new RegExp(`data-id="${id}"`, "g")) || []).length === 1, "按主机下 " + id + " 恰画一次");
    }

    // 2c. 所有共享任务均已认领（无未认领排队）时，按主机视图自动收起空的伪主机待认领行
    run(A, `D.jobs.find(j => j.id === "sh_3").host = "srv-b"; D.jobs = D.jobs.filter(j => j.id !== "sh_v"); indexJobs(D); drawTimeline()`);
    ok(!run(A, "__rows").includes("host:pool"), "无未认领任务时按主机视图不显示空伪主机行：" + JSON.stringify(run(A, "__rows")));

    // 2d. 多个池外主机认领时，按车道表头紧凑显示 +2外部
    run(A, `D.jobs.push({id: "sh_ext2", lane: "${sl}", group: D.groups[0]?.id || "g1", status: "done", start_ts: NOW - ${2 * H}, end_ts: NOW - ${H}, host: "srv-ext2"}); indexJobs(D); LS.set("tlmode", "lane"); drawTimeline()`);
    has(el(A, "tlbox").innerHTML, "算力池 +2外部", "多台池外主机认领时表头紧凑显示 +N外部");
  });
  t("project", "#760 项目页时间线按车道/按主机 5 项细节：满载绿灯、按主机折起已跑完、尾注保护与待认领副标签、按车道分摊台数", () => {
    // 1. laneFit 保护尾注不被截断：只截正文、完整保留 tail
    const P0 = pjCtx(PJ, EVN);
    const lf1 = run(P0, 'laneFit({label: "车道 1", queue: "very_long_shared_sweep_queue_part07.txt"}, 160, "（待认领 150）")');
    ok(lf1.endsWith("（待认领 150）"), "laneFit 应完整保留尾注不被切碎：" + lf1);
    ok(run(P0, `textW(${JSON.stringify(lf1)})`) <= 160 + 0.1, "laneFit 保留尾注后总宽不超限：" + lf1);
    const lf2 = run(P0, 'laneFit({label: "车道 1", queue: "very_long_shared_sweep_queue_part07.txt"}, 110, "（待认领 150）")');
    ok(lf2.endsWith("（待认领 150）"), "极窄宽下仍完整保留尾注：" + lf2);

    // 2. 构造高并发共享清单场景：活跃共享清单（2 台物理机同时在跑 + 多条未认领排队 + 满载 waiting）+ 1 条已跑完共享清单（曾在 2 台物理机跑过）
    const d = J("project_shared.json"), sl = "ps/jobs/s.txt", slDone = "ps/jobs/done_old.txt";
    const activeLane = d.lanes.find(l => l.id === sl);
    activeLane.par = 4;
    activeLane.running_n = 4;
    activeLane.waiting = "并行上限已满（4/4）";
    activeLane.paused = null;
    activeLane.holding = false;
    activeLane.unfinished = true;
    activeLane.done_lane = false;
    // 增加多台物理机在跑任务（srv-a 2 个、srv-b 2 个）+ 3 条重叠未认领排队任务（触发 pk.n > 1）
    d.jobs = [
      {id: "sh_r1", lane: sl, group: "g1", status: "running", start_ts: NOW - H, eta_ts: NOW + H, est_min: 120, dur_min: 120, host: "srv-a"},
      {id: "sh_r2", lane: sl, group: "g1", status: "running", start_ts: NOW - 0.8 * H, eta_ts: NOW + 1.2 * H, est_min: 120, dur_min: 120, host: "srv-a"},
      {id: "sh_r3", lane: sl, group: "g1", status: "running", start_ts: NOW - 0.6 * H, eta_ts: NOW + 1.4 * H, est_min: 120, dur_min: 120, host: "srv-b"},
      {id: "sh_r4", lane: sl, group: "g1", status: "running", start_ts: NOW - 0.5 * H, eta_ts: NOW + 1.5 * H, est_min: 120, dur_min: 120, host: "srv-b"},
      {id: "sh_q1", lane: sl, group: "g1", status: "queued", plan_start_ts: NOW + 1.2 * H, eta_ts: NOW + 2.5 * H, est_min: 78, dur_min: 78},
      {id: "sh_q2", lane: sl, group: "g1", status: "queued", plan_start_ts: NOW + 1.2 * H, eta_ts: NOW + 2.6 * H, est_min: 84, dur_min: 84},
      {id: "sh_q3", lane: sl, group: "g1", status: "queued", plan_start_ts: NOW + 1.3 * H, eta_ts: NOW + 2.7 * H, est_min: 84, dur_min: 84},
      // 已跑完共享清单在 srv-a 与 srv-b 各跑过 1 条
      {id: "old_1", lane: slDone, group: "g1", status: "done", start_ts: NOW - 3 * H, end_ts: NOW - 2 * H, est_min: 60, actual_min: 60, host: "srv-a"},
      {id: "old_2", lane: slDone, group: "g1", status: "done", start_ts: NOW - 2.5 * H, end_ts: NOW - 1.5 * H, est_min: 60, actual_min: 60, host: "srv-b"},
    ];
    d.lanes = [
      activeLane,
      {
        id: slDone, host: "pool", label: "车道 2", queue: "done_old.txt", shared: "shared", pool: true,
        par: 4, running_n: 0, done: 2, total: 2, failed: 0, unfinished: false, done_lane: true, alive: true, managed: true,
      },
    ];
    const A = pjCtx(d, EVN);
    run(A, "const __ts = tlShow; tlShow = (b, rs, o) => { __rows = rs.map(r => r.key); return __ts(b, rs, o); }");
    run(A, `TL.v = {a: ${-4 * H}, b: ${4 * H}}; drawTimeline()`);

    // 2a. 「按车道」：满载运行亮绿灯 + 副标签显示分摊台数 + 悬停列出在跑分布
    const tlLane = el(A, "tlbox").innerHTML;
    clean(tlLane, "#760 按车道时间线");
    has(tlLane, 'r="3.5" fill="var(--ok)"', "满载运行中的并行车道状态灯应亮绿灯");
    ok(!tlLane.includes('r="3.5" fill="var(--warn)"'), "仅满载 waiting 且正在跑任务时不应亮橙灯");
    has(tlLane, ">并行 4/4 · 2 台</text>", "按车道共享车道副标签应显示当前分摊物理机台数");
    const tipLane = tips(tlLane);
    has(tipLane, "在跑分布：srv-a 2、借 OWNER 2", "按车道共享车道悬停应列出各物理机在跑任务数");

    // 2b. 状态灯边界：手动暂停亮橙、holding 亮橙、无在跑且 waiting 亮橙
    run(A, `D.lanes.find(l => l.id === "${sl}").paused = "手动暂停"; drawTimeline()`);
    has(el(A, "tlbox").innerHTML, 'r="3.5" fill="var(--warn)"', "手动暂停时仍应亮橙灯");
    run(A, `(() => { const ln = D.lanes.find(l => l.id === "${sl}"); ln.paused = null; ln.holding = true; drawTimeline(); })()`);
    has(el(A, "tlbox").innerHTML, 'r="3.5" fill="var(--warn)"', "暂停占位 holding 时仍应亮橙灯");
    run(A, `(() => { const ln = D.lanes.find(l => l.id === "${sl}"); ln.holding = false; ln.running_n = 0; D.jobs.forEach(j => { if (j.status === "running") j.status = "queued"; }); drawTimeline(); })()`);
    has(el(A, "tlbox").innerHTML, 'r="3.5" fill="var(--warn)"', "无在跑任务且 waiting 时应亮橙灯");
    // 恢复正常满载运行态
    run(A, `(() => { const ln = D.lanes.find(l => l.id === "${sl}"); ln.running_n = 4; for (const id of ["sh_r1","sh_r2","sh_r3","sh_r4"]) D.jobs.find(j => j.id === id).status = "running"; })()`);

    // 2c. 「按主机」：已跑完共享认领行遵守 foldDone 折起，底部按车道去重计为 1 条；点显示后一并展开
    run(A, 'LS.set("tlmode", "host"); LS.set("tlall", false); drawTimeline()');
    const rowsFold = run(A, "__rows"), tlHost = el(A, "tlbox").innerHTML;
    clean(tlHost, "#760 按主机折起");
    ok(!rowsFold.includes("lane:srv-a:" + slDone) && !rowsFold.includes("lane:srv-b:" + slDone), "按主机默认应折起已跑完的共享认领行：" + JSON.stringify(rowsFold));
    has(tlHost, "另有 1 条已跑完的车道，显示", "多台物理机跑过的同一条已跑完共享车道应去重计为 1 条");
    // 多行待认领时「待认领 3」落在第二行灰字副标签
    has(tlHost, ">待认领 3</text>", "按主机待认领行多道时应将待认领数放到第二行副标签");
    ok(!tlHost.includes("（待认领 3）"), "多道时行名尾部不再重复写（待认领 3）");
    // 展开所有车道后两台物理机下的已跑完共享认领行一并显示
    run(A, 'LS.set("tlall", true); drawTimeline()');
    const rowsAll = run(A, "__rows");
    ok(rowsAll.includes("lane:srv-a:" + slDone) && rowsAll.includes("lane:srv-b:" + slDone), "点击显示后应展开已跑完的共享认领行：" + JSON.stringify(rowsAll));

    // 2d. 单行待认领（pk.n === 1）时，尾注完整显示（待认领 1）
    run(A, `D.jobs = D.jobs.filter(j => j.id !== "sh_q2" && j.id !== "sh_q3"); indexJobs(D); LS.set("tlall", false); drawTimeline()`);
    const tlSingle = el(A, "tlbox").innerHTML;
    has(tlSingle, "（待认领 1）", "单行窄高待认领时应完整保留尾注（待认领 1）");
  });
  t("project", "顶部 KPI 卡片点击打开完整可滚动详情弹层：6 类卡片超 12 项零截断、关闭重开、嵌入视口定位与刷新选区保护（#733）", () => {
    const longCmd = "python -m train.runner --config configs/very_long_experiment_name_for_copy_verification_0123456789.yaml --seed 42";
    const mkHost = i => ({
      id: `n-${i}`, label: `主机 ${i}`, ok: true, stale: false,
      gpus: [0, 1].map(g => ({index: g, name: "H100", util: 10 + i * 5 + g, temp: 50 + i, power: 180 + i * 5, power_limit: 350,
        mem_used: (i === 1 && g === 0 ? 76 : 20 + i * 2) * 1024, mem_total: 80 * 1024})),
      busy: [0, 1].map(g => ({now: 10 + i * 5 + g, m10: 10 + i * 5 + g, h1: 15 + i * 4, cov: 3600})),
      gpu_procs: [0, 1].map(g => ({pid: 10000 + i * 10 + g, mem: (10 + i) * 1024, cmd: `${longCmd} --host n-${i} --gpu ${g}`})),
      cpu: {used: 8 + i, quota: 16, nproc: 16, pct: Math.min(99, 45 + i * 6), thr: i === 7 ? 32.5 : 0, throttled: i === 7, throttle_alert: i === 7, throttle_for: i === 7 ? 900 : 0},
      loadavg: [4.2, 3.8, 3.5],
      mounts: [
        {label: "/workspace", avail_gb: i === 1 ? 8 : 50 + i * 10, total_gb: 200, used_pct: i === 1 ? 96 : 60, min_gb: 20},
        {label: "/tmp", avail_gb: 40 + i * 5, total_gb: 100, used_pct: 55, min_gb: 10},
      ],
    });
    const hosts = Array.from({length: 8}, (_, idx) => mkHost(idx + 1));
    const lanes = [
      ...Array.from({length: 13}, (_, idx) => ({
        id: `L${idx + 1}`, label: `车道 ${idx + 1}`, host: `n-${(idx % 8) + 1}`, root: `/w/l${idx + 1}`, queue: "jobs.txt",
        alive: true, pid: 2000 + idx, unfinished: 2, done: 3, total: 5, eta_ts: NOW + (idx + 1) * 1800, overrun: idx === 0,
      })),
      {id: "Lp", label: "暂停车道 P", host: "n-1", root: "/w/lp", queue: "p.txt", paused: "手动暂停", unfinished: 1, done: 0, total: 1},
      {id: "Ld", label: "已跑完车道 D", host: "n-2", root: "/w/ld", queue: "d.txt", done_lane: true, unfinished: 0, done: 4, total: 4},
    ];
    const jobs = [
      {id: "j_run", lane: "L1", status: "running", start_ts: NOW - 600, eta_ts: NOW + 1200, elapsed_min: 10, remaining_min: 20, eta_source: "估时"},
      {id: "j_q", lane: "L2", status: "queued", eta_ts: NOW + 3600},
      {id: "j_done", lane: "Ld", status: "done", start_ts: NOW - 3600, end_ts: NOW - 1800},
    ];
    const S = {...PJ, hosts, lanes, jobs, all_done_ts: NOW + 13 * 1800, history: [], storage: {total: 1000 * 2 ** 30, free: 180 * 2 ** 30, warn_gb: 200}};
    const C = pjCtx(S, {events: {}, occ: {}, colors: {}});
    const h = app(C); clean(h, "#733 KPI 卡片");

    // 6 张卡片均具备 data-kpi 与轻提示
    for (const id of ["done", "gpu", "mem", "cpu", "jobs", "disk"]) {
      has(h, `data-kpi="${id}"`, `缺少 ${id} KPI 卡片`);
    }

    // 嵌入模式视口定位与父窗口滚动锁/同步：模拟窄屏 iframe 滚到中间（frame top=-420，父窗口高 760 -> viewBand=[420, 1180]）
    const kpopEl = {style: {}};
    const closeBtnEl = {focus() { C.document.activeElement = this; }};
    const trigEl = {dataset: {kpi: "done"}, isConnected: true, focus() { C.document.activeElement = this; }};
    run(C, `(() => {
      const bg = document.getElementById("kpi-modal"), bd = document.getElementById("kpi-modal-bd");
      bd.focus = () => { document.activeElement = bd; };
      bg.querySelector = s => s === ".kpop" ? globalThis.__kpop : s === "[data-kpi-close]" ? globalThis.__closeBtn : null;
      globalThis.__frameTop = -420;
      globalThis.__pListeners = {scroll: [], resize: []};
      window.frameElement = {getBoundingClientRect: () => ({top: globalThis.__frameTop})};
      parent = {
        innerHeight: 760,
        document: {documentElement: {style: {overflow: ""}}, body: {style: {overflow: ""}}},
        addEventListener(type, fn) { (globalThis.__pListeners[type] ||= []).push(fn); },
        removeEventListener(type, fn) { globalThis.__pListeners[type] = (globalThis.__pListeners[type] || []).filter(x => x !== fn); },
        frameChanged() {},
      };
      window.innerHeight = 2400;
    })()`);
    C.__kpop = kpopEl;
    C.__closeBtn = closeBtnEl;

    // 抽屉样式契约：宽屏右侧抽屉、窄屏底部抽屉
    ok(/\.kpop-bg\s*\{[^}]*justify-content:\s*flex-end/.test(pgHtml), "宽屏 KPI 详情应采用右侧抽屉布局");
    ok(/@media\s*\(max-width:\s*760px\)[\s\S]*\.kpop-bg\s*\{[^}]*align-items:\s*flex-end/.test(pgHtml), "窄屏 KPI 详情应采用底部抽屉布局");

    // 逐个打开 6 类抽屉，断言全部项完整呈现、零截断
    const clickKpi = id => fire(C, "click", {closest: s => s === "[data-kpi]" ? (id === "done" ? trigEl : {dataset: {kpi: id}, isConnected: true, focus() {}}) : null});

    clickKpi("done");
    ok(run(C, 'KPI_OPEN === "done" && !document.getElementById("kpi-modal").hidden'), "点击全部完成卡应打开抽屉");
    ok(run(C, 'document.getElementById("kpi-modal").style.top === "420px" && document.getElementById("kpi-modal").style.height === "760px"'), "嵌入模式抽屉遮罩应按 viewBand 定位到可见区");
    ok(run(C, 'document.body.style.overflow === "hidden" && parent.document.documentElement.style.overflow === "hidden" && parent.document.body.style.overflow === "hidden"'), "嵌入模式打开抽屉应锁住本页与父窗口滚动");
    run(C, 'globalThis.__frameTop = -680; globalThis.__pListeners.scroll.forEach(fn => fn());');
    ok(run(C, 'document.getElementById("kpi-modal").style.top === "680px"'), "父窗口滚动时抽屉应实时同步校正位置：" + run(C, 'document.getElementById("kpi-modal").style.top'));
    run(C, 'globalThis.__frameTop = -420; globalThis.__pListeners.resize.forEach(fn => fn());');
    ok(kpopEl.style.maxHeight === "100%", "宽屏右侧抽屉 maxHeight 应为 100%：" + kpopEl.style.maxHeight);
    ok(run(C, 'document.getElementById("app").inert === true && document.getElementById("app").getAttribute("aria-hidden") === "true"'), "打开抽屉时背景 #app 应设为 inert");
    ok(run(C, 'document.activeElement === document.getElementById("kpi-modal-bd")'), "打开抽屉时焦点应移入可滚动内容区");

    // 键盘焦点陷阱：Tab 与 Shift+Tab 在关闭按钮和内容区之间循环
    fire(C, "keydown", {}, {key: "Tab"});
    ok(C.document.activeElement === closeBtnEl, "Tab 应从内容区切到关闭按钮");
    fire(C, "keydown", {}, {key: "Tab"});
    ok(run(C, 'document.activeElement === document.getElementById("kpi-modal-bd")'), "再按 Tab 应循环回内容区，不逃逸到背景");
    fire(C, "keydown", {}, {key: "Tab", shiftKey: true});
    ok(C.document.activeElement === closeBtnEl, "Shift+Tab 应反向切回关闭按钮");

    // 窄屏底部抽屉高度限制（82% 可见视口）
    run(C, "innerWidth = 375; placeKpiModal();");
    ok(kpopEl.style.maxHeight === "623px", "窄屏底部抽屉 maxHeight 应按 82% 可见视口限制：" + kpopEl.style.maxHeight);
    run(C, "innerWidth = 1200; placeKpiModal();");

    // 关闭后解除背景 inert、恢复本页与父窗口滚动并移除父窗口监听、恢复焦点到原触发卡片
    fire(C, "keydown", {}, {key: "Escape"});
    ok(run(C, 'KPI_OPEN === null && document.getElementById("app").inert === false && document.getElementById("app").getAttribute("aria-hidden") === null'), "关闭抽屉应解除 #app inert");
    ok(run(C, 'document.body.style.overflow === "" && parent.document.documentElement.style.overflow === "" && parent.document.body.style.overflow === ""'), "关闭抽屉应恢复本页与父窗口滚动");
    ok(run(C, 'globalThis.__pListeners.scroll.length === 0 && globalThis.__pListeners.resize.length === 0'), "关闭抽屉应移除父窗口滚动与尺寸监听");
    ok(C.document.activeElement === trigEl, "关闭抽屉应将焦点恢复到原触发 KPI 卡片");

    // 切走工作台项目页（setActive(false) 缓存隐藏 iframe）时应关闭抽屉并释放父窗口滚动锁
    clickKpi("gpu");
    ok(run(C, 'KPI_OPEN === "gpu" && parent.document.body.style.overflow === "hidden"'), "重开抽屉应再次锁住父窗口滚动");
    run(C, "window.setActive(false)");
    ok(run(C, 'KPI_OPEN === null && document.getElementById("kpi-modal").hidden && document.getElementById("app").inert === false'), "setActive(false) 应关闭抽屉并解除 inert");
    ok(run(C, 'document.body.style.overflow === "" && parent.document.documentElement.style.overflow === "" && parent.document.body.style.overflow === "" && globalThis.__pListeners.scroll.length === 0'), "setActive(false) 应释放本页与父窗口滚动锁及监听");
    run(C, "window.setActive(true)");

    clickKpi("done");
    let bd = el(C, "kpi-modal-bd").innerHTML; clean(bd, "#733 done 抽屉");
    for (let i = 1; i <= 13; i++) has(bd, `车道 ${i}`, `全部完成弹层漏了车道 ${i}`);
    has(bd, "暂停车道 P", "全部完成弹层应列出暂停车道");
    ok(!bd.includes("其余见下方资源区") && !bd.includes("… 另"), "全部完成弹层不应截断");

    clickKpi("gpu");
    bd = el(C, "kpi-modal-bd").innerHTML; clean(bd, "#733 gpu 弹层");
    for (let i = 1; i <= 8; i++) { has(bd, `主机 ${i} · GPU0`); has(bd, `主机 ${i} · GPU1`); }
    ok(!bd.includes("其余见下方资源区") && !bd.includes("… 另"), "GPU 弹层 16 卡不应截断");

    clickKpi("mem");
    bd = el(C, "kpi-modal-bd").innerHTML; clean(bd, "#733 mem 弹层");
    for (let i = 1; i <= 8; i++) {
      has(bd, `主机 ${i} · GPU0`); has(bd, `主机 ${i} · GPU1`);
      has(bd, `PID ${10000 + i * 10}`); has(bd, `--host n-${i} --gpu 1`);
    }
    has(bd, "very_long_experiment_name_for_copy_verification_0123456789.yaml", "GPU 进程完整命令不应按 60 字符截断");
    ok(!bd.includes("其余见下方资源区") && !bd.includes("… 另"), "显存弹层 16 卡与 16 进程不应截断");

    clickKpi("cpu");
    bd = el(C, "kpi-modal-bd").innerHTML; clean(bd, "#733 cpu 弹层");
    for (let i = 1; i <= 8; i++) has(bd, `主机 ${i}`);
    has(bd, "近 1 分钟被配额限流 32.5%", "CPU 弹层应展示限流明细");
    has(bd, 'class="kpop-item bad"', "CPU 限流告警主机应标红");

    clickKpi("jobs");
    bd = el(C, "kpi-modal-bd").innerHTML; clean(bd, "#733 jobs 弹层");
    for (let i = 1; i <= 13; i++) has(bd, `车道 ${i}`);
    has(bd, "已跑完车道 D", "任务弹层应列出已跑完车道");

    clickKpi("disk");
    bd = el(C, "kpi-modal-bd").innerHTML; clean(bd, "#733 disk 弹层");
    for (let i = 1; i <= 8; i++) { has(bd, `主机 ${i} /workspace`); has(bd, `主机 ${i} /tmp`); }
    has(bd, "共享盘", "磁盘弹层应包含共享盘");
    has(bd, "低于告警线", "磁盘弹层应高亮低于告警线的挂载点");

    // 定时刷新保留打开态与滚动位置；选字时暂停重画
    run(C, 'document.getElementById("kpi-modal-bd").scrollTop = 180; render();');
    ok(run(C, 'KPI_OPEN === "disk" && !document.getElementById("kpi-modal").hidden && document.getElementById("kpi-modal-bd").scrollTop === 180'), "刷新后应保持弹层打开与滚动位置");
    run(C, `(() => {
      const m = document.getElementById("kpi-modal");
      m.contains = x => x === globalThis.__selNode;
      globalThis.__selNode = {};
      getSelection = () => ({isCollapsed: false, anchorNode: globalThis.__selNode});
      SEL_T = Date.now();
    })()`);
    ok(run(C, 'editing("app", "kpi-modal") === true'), "在 KPI 弹层选字时 editing 应为真，暂缓定时刷新");

    // 关闭方式：再点原卡、点关闭按钮、点遮罩、按 Esc
    clickKpi("disk");
    ok(run(C, 'KPI_OPEN === null && document.getElementById("kpi-modal").hidden'), "再点原卡片应关闭弹层");
    clickKpi("gpu");
    fire(C, "click", {closest: s => s.includes("data-kpi-close") ? {} : null});
    ok(run(C, 'KPI_OPEN === null && document.getElementById("kpi-modal").hidden'), "点关闭按钮应关闭弹层");
    clickKpi("mem");
    fire(C, "click", {id: "kpi-modal", closest: () => null});
    ok(run(C, 'KPI_OPEN === null && document.getElementById("kpi-modal").hidden'), "点遮罩空白应关闭弹层");
    clickKpi("cpu");
    fire(C, "keydown", {}, {key: "Escape"});
    ok(run(C, 'KPI_OPEN === null && document.getElementById("kpi-modal").hidden'), "按 Esc 应关闭弹层");
  });

  t("project", "#875 算力池共享车道时间线空档归因：聚合去重成员机 qend/wait、整池停摆交集与 rowAtt 口径", () => {
    const d = J("project_shared.json"), sl = "ps/jobs/s.txt", dl = "pd/jobs/d.txt";
    // 给 srv-a / srv-b 标注共有算力池归属，验证池成员与认领主机解析
    for (const h of d.hosts) {
      if (h.id === "srv-a" || h.id === "srv-b") {
        h.pool_id = "shared";
        h.pool_label = "共有算力池";
        h.caps = {source: "hosts", link: "ssh", ops: [], runner: "worker", home: ["shared", ""], disk_scan: "shared", claim: true, lifetime: "owned", deadline: false, billing: "none", platform_ops: "none", tenancy: "public", keepalive: "none", pool: "shared"};
      }
    }
    const ev = clone(EVN);
    // 1. 多台消费机先后写出 qend：应聚合去重只展示 1 条「队列空」而非「原因未记录」
    const A = pjCtx(d, ev);
    run(A, `TL.v = {a: ${-4 * H}, b: ${2 * H}}; drawTimeline()`);
    const tlQ = el(A, "tlbox").innerHTML;
    clean(tlQ, "#875 共享车道 qend 时间线");
    has(tlQ, "队列空", "共享车道 >10 分钟空档存在成员机 qend 时应显示「队列空」");
    const qWhy = run(A, `gapWhy(D.lanes.find(l => l.id === "${sl}"), ${NOW - 2 * H}, ${NOW - 50 * 60}, hostBands("pool"))`);
    const qEnds = qWhy.filter(x => x.short === "队列空");
    ok(qEnds.length === 1, "多台消费机先后写 qend 应聚合去重为 1 条，实际：" + JSON.stringify(qEnds));
    ok(qEnds[0].text.includes("srv-a") && qEnds[0].text.includes("确认"), "队列空悬停应标注确认主机：" + qEnds[0].text);

    // 2. 成员机上报 wait 事件（含多机重复与跨机去重）：应展示「等待：…」并标注来源主机与次数
    const evW = clone(EVN);
    evW.events["srv-a"] = [
      ...(evW.events["srv-a"] || []),
      {t: NOW - 1.6 * H, kind: "wait", host: "srv-a", project: "proj-a", root: "/data/me/proj-a/ps", queue: "jobs/s.txt", name: "sh_2", why: "显存不够"},
    ];
    evW.events["srv-b"] = [
      ...(evW.events["srv-b"] || []),
      {t: NOW - 1.5 * H, kind: "wait", host: "srv-b", project: "proj-a", root: "/data/me/proj-a/ps", queue: "jobs/s.txt", name: "sh_2", why: "显存不够"},
    ];
    const AW = pjCtx(d, evW);
    run(AW, `TL.v = {a: ${-4 * H}, b: ${2 * H}}; drawTimeline()`);
    const tlW = el(AW, "tlbox").innerHTML;
    clean(tlW, "#875 共享车道 wait 时间线");
    has(tlW, "等待：显存不够", "共享车道存在成员机 wait 时时间线应展示等待原因而非原因未记录");
    const wWhy = run(AW, `gapWhy(D.lanes.find(l => l.id === "${sl}"), ${NOW - 2 * H}, ${NOW - 50 * 60}, hostBands("pool"))`);
    ok(wWhy[0] && wWhy[0].short === "等待：显存不够", "wait 优先级高于 qend：" + JSON.stringify(wWhy[0]));
    ok(wWhy[0].text.includes("共 2 次") && wWhy[0].text.includes("srv-a"), "wait 悬停应去重并标注来源主机与次数：" + wWhy[0].text);

    // 3. 单台成员机掉线不误标整池停摆；全池消费机重叠掉线才归因「全池掉线」；不同原因重叠归因「全池停摆」
    const evOneDown = {colors: ev.colors, occ: {}, events: {
      "srv-a": [{t: NOW - 1.8 * H, kind: "host_down", host: "srv-a", msg: "srv-a 掉线"}, {t: NOW - 1.2 * H, kind: "host_up", host: "srv-a", msg: "srv-a 恢复"}],
      "srv-b": [],
    }};
    const A1 = pjCtx(d, evOneDown);
    const whyOne = run(A1, `gapWhy(D.lanes.find(l => l.id === "${sl}"), ${NOW - 2 * H}, ${NOW - 50 * 60}, hostBands("pool"))`);
    ok(!whyOne.some(x => /全池|掉线/.test(x.short || "")), "单台成员机掉线不应误标成整池停摆：" + JSON.stringify(whyOne));

    const evAllDown = {colors: ev.colors, occ: {}, events: {
      "srv-a": [{t: NOW - 1.8 * H, kind: "host_down", host: "srv-a", msg: "srv-a 掉线"}, {t: NOW - 1.2 * H, kind: "host_up", host: "srv-a", msg: "srv-a 恢复"}],
      "srv-b": [{t: NOW - 1.6 * H, kind: "host_down", host: "srv-b", msg: "srv-b 掉线"}, {t: NOW - 1.0 * H, kind: "host_up", host: "srv-b", msg: "srv-b 恢复"}],
    }};
    const A2 = pjCtx(d, evAllDown);
    const whyAll = run(A2, `gapWhy(D.lanes.find(l => l.id === "${sl}"), ${NOW - 2 * H}, ${NOW - 50 * 60}, hostBands("pool"))`);
    ok(whyAll.length === 1 && whyAll[0].short === "全池掉线", "全池成员机同时掉线应按交集归因为全池掉线：" + JSON.stringify(whyAll));
    ok(whyAll[0].t0 === NOW - 1.6 * H && whyAll[0].t1 === NOW - 1.2 * H, "交集起止时刻应准确：" + JSON.stringify(whyAll[0]));

    const evMix = {colors: ev.colors, occ: {}, events: {
      "srv-a": [{t: NOW - 1.8 * H, kind: "host_down", host: "srv-a", msg: "srv-a 掉线"}, {t: NOW - 1.2 * H, kind: "host_up", host: "srv-a", msg: "srv-a 恢复"}],
      "srv-b": [{t: NOW - 1.7 * H, kind: "override", host: "srv-b", msg: "临时指令：drain 主机", act: "add", okind: "drain", target: null, until: NOW - 1.1 * H, at: NOW - 1.7 * H}],
    }};
    const A3 = pjCtx(d, evMix);
    const whyMix = run(A3, `gapWhy(D.lanes.find(l => l.id === "${sl}"), ${NOW - 2 * H}, ${NOW - 50 * 60}, hostBands("pool"))`);
    ok(whyMix.length === 1 && whyMix[0].short === "全池停摆" && whyMix[0].text.includes("2 台消费机均不可用"), "不同停摆原因重叠应归因全池停摆：" + JSON.stringify(whyMix));

    // 4. 同盘共享域 domain 车道与按主机模式下的 rowAtt 失败尝试口径一致
    const dAtt = clone(d);
    dAtt.attempts = [...(dAtt.attempts || []), {name: "sh_retry", lane: sl, t0: NOW - 1.5 * H, t1: NOW - 1.5 * H + 60, host: "srv-a"}];
    const evDom = {colors: ev.colors, occ: {}, events: {
      "srv-a": [{t: NOW - 1.4 * H, kind: "wait", host: "srv-a", project: "proj-a", root: "/data/me/proj-a/pd", queue: "jobs/d.txt", name: "dm_1", why: "等卡"}],
    }};
    const AD = pjCtx(dAtt, evDom);
    run(AD, 'LS.set("tlmode", "host")');
    const whyHostMode = run(AD, `gapWhy(D.lanes.find(l => l.id === "${sl}"), ${NOW - 2 * H}, ${NOW - 50 * 60}, hostBands("pool"))`);
    ok(whyHostMode.some(x => x.short === "1 次失败"), "tlMode=host 下 gapWhy 仍应按逻辑车道计入成员机失败尝试：" + JSON.stringify(whyHostMode));
    const whyDom = run(AD, `gapWhy(D.lanes.find(l => l.id === "${dl}"), ${NOW - 2 * H}, ${NOW - 50 * 60}, hostBands("domain"))`);
    ok(whyDom.some(x => x.short === "等待：等卡"), "domain 共享车道应能聚合消费机 wait 事件：" + JSON.stringify(whyDom));

    // 5. 单机车道原行为不变（仍只查 evs(l.host)，文案不含额外主机标注）
    const singleWhy = run(A, `gapWhy(D.lanes.find(l => l.host === "srv-a"), ${NOW - 6 * H}, ${NOW - 4 * H}, hostBands("srv-a"))`);
    ok(singleWhy.some(x => x.short === "等待：显存不够" && !x.text.includes("srv-a")), "单机车道 wait 文案应保持原行为：" + JSON.stringify(singleWhy));
    ok(singleWhy.some(x => x.short === "队列空" && x.text.includes("队列跑完，清单里没有待办（之后新加的任务才接着跑）")), "单机车道 qend 文案应保持原行为：" + JSON.stringify(singleWhy));

    // 6. Codex P1：后端下发 lane.consumers 含尚未认领过任务的同盘借用机 srv-ext，池成员 srv-a 掉线时不误标全池掉线且能归因 srv-ext 的 wait
    const dBrw = clone(d);
    dBrw.hosts.push({id: "srv-ext", label: "srv-ext（同盘借用）", ok: true, borrow: {holder: "组员丙", until: NOW + 2 * H}});
    const brwLane = dBrw.lanes.find(l => l.id === sl);
    brwLane.consumers = ["srv-a", "srv-ext"];
    dBrw.jobs = dBrw.jobs.filter(j => !(j.lane === sl && j.host === "srv-b"));
    const evBrw = {colors: ev.colors, occ: {}, events: {
      "srv-a": [{t: NOW - 1.8 * H, kind: "host_down", host: "srv-a", msg: "srv-a 掉线"}, {t: NOW - 1.2 * H, kind: "host_up", host: "srv-a", msg: "srv-a 恢复"}],
      "srv-ext": [{t: NOW - 1.5 * H, kind: "wait", host: "srv-ext", project: "proj-a", root: "/data/me/proj-a/ps", queue: "jobs/s.txt", name: "sh_2", why: "借用机等卡"}],
    }};
    const AB = pjCtx(dBrw, evBrw);
    const whyBrw = run(AB, `gapWhy(D.lanes.find(l => l.id === "${sl}"), ${NOW - 2 * H}, ${NOW - 50 * 60}, hostBands("pool"))`);
    ok(!whyBrw.some(x => /全池|掉线/.test(x.short || "")), "在线借用机在 lane.consumers 中时不应误标全池掉线：" + JSON.stringify(whyBrw));
    ok(whyBrw.some(x => x.short === "等待：借用机等卡"), "应聚合尚未认领过任务的借用机 wait 原因：" + JSON.stringify(whyBrw));

    // 7. Codex P2-1：按 returned 时刻保留历史空档中的消费机，归还前的历史空档不因单机掉线误标全池掉线
    const dRet = clone(d);
    dRet.hosts.find(h => h.id === "srv-b").returned = NOW - 1.3 * H;
    const evRet = {colors: ev.colors, occ: {}, events: {
      "srv-a": [{t: NOW - 1.9 * H, kind: "host_down", host: "srv-a", msg: "srv-a 掉线"}, {t: NOW - 1.0 * H, kind: "host_up", host: "srv-a", msg: "srv-a 恢复"}],
      "srv-b": [],
    }};
    const AR = pjCtx(dRet, evRet);
    const whyRet = run(AR, `gapWhy(D.lanes.find(l => l.id === "${sl}"), ${NOW - 2 * H}, ${NOW - 50 * 60}, hostBands("pool"))`);
    ok(whyRet.length === 1 && whyRet[0].short === "全池掉线" && whyRet[0].t0 === NOW - 1.3 * H && whyRet[0].t1 === NOW - 1.0 * H,
      "srv-b 归还前在线，仅归还后的 [NOW-1.3H, NOW-1.0H] 应标全池掉线：" + JSON.stringify(whyRet));
    const dRetAfter = clone(d);
    dRetAfter.hosts.find(h => h.id === "srv-b").returned = NOW - 10 * 60;
    const AR2 = pjCtx(dRetAfter, evRet);
    const whyRetAfter = run(AR2, `gapWhy(D.lanes.find(l => l.id === "${sl}"), ${NOW - 2 * H}, ${NOW - 50 * 60}, hostBands("pool"))`);
    ok(!whyRetAfter.some(x => /全池|掉线/.test(x.short || "")), "srv-b 在整段历史空档之后才归还时，不应误标全池掉线：" + JSON.stringify(whyRetAfter));

    // 8. Codex P2-2：消费机停摆原因交替变化时保留边界分段，不把从未同时掉线的两段合并误标为「全池掉线」
    const evAlt = {colors: ev.colors, occ: {}, events: {
      "srv-a": [
        {t: NOW - 1.8 * H, kind: "host_down", host: "srv-a", msg: "srv-a 掉线"},
        {t: NOW - 1.5 * H, kind: "host_up", host: "srv-a", msg: "srv-a 恢复"},
        {t: NOW - 1.5 * H, kind: "override", host: "srv-a", msg: "临时指令：暂停 proj-a", act: "add", okind: "pause", target: "proj-a", until: NOW - 1.2 * H, at: NOW - 1.5 * H},
      ],
      "srv-b": [
        {t: NOW - 1.8 * H, kind: "override", host: "srv-b", msg: "临时指令：暂停 proj-a", act: "add", okind: "pause", target: "proj-a", until: NOW - 1.5 * H, at: NOW - 1.8 * H},
        {t: NOW - 1.5 * H, kind: "host_down", host: "srv-b", msg: "srv-b 掉线"},
        {t: NOW - 1.2 * H, kind: "host_up", host: "srv-b", msg: "srv-b 恢复"},
      ],
    }};
    const AA = pjCtx(d, evAlt);
    const whyAlt = run(AA, `gapWhy(D.lanes.find(l => l.id === "${sl}"), ${NOW - 2 * H}, ${NOW - 50 * 60}, hostBands("pool"))`);
    ok(whyAlt.length === 2 && whyAlt.every(x => x.short === "全池停摆"), "原因交替变化的两段均应标为全池停摆而非全池掉线：" + JSON.stringify(whyAlt));
    ok(whyAlt.every(x => x.text.includes("暂停") && x.text.includes("掉线")), "悬停应同时保留暂停与掉线原因：" + JSON.stringify(whyAlt));

    // 9. Codex 第2轮 P2-1：曾认领过任务的已出池旧机不在 lane.consumers 也不在 D.hosts 时，仅参与事件查找，不阻塞当前消费机全掉线的「全池掉线」归因
    const dEx = clone(d);
    const exLane = dEx.lanes.find(l => l.id === sl);
    exLane.consumers = ["srv-a", "srv-b"];
    dEx.jobs.push({id: "sh_old_ex", lane: sl, group: null, status: "done", host: "srv-exited", start_ts: NOW - 4 * H, end_ts: NOW - 3.5 * H, est_min: 30, actual_min: 30});
    const AEx = pjCtx(dEx, evAllDown);
    const whyEx = run(AEx, `gapWhy(D.lanes.find(l => l.id === "${sl}"), ${NOW - 2 * H}, ${NOW - 50 * 60}, hostBands("pool"))`);
    ok(whyEx.length === 1 && whyEx[0].short === "全池掉线", "已出池历史认领机不应阻塞有效消费机全掉线的归因：" + JSON.stringify(whyEx));

    // 10. Codex 第2轮 P2-2：按 borrow.since 裁剪借用机参与区间（空档结束后才借入不抹掉历史全池掉线；空档中段借入仅借入前标全池掉线；全员未借入空活跃护栏不误判）
    const dJoinAfter = clone(dBrw);
    dJoinAfter.hosts.find(h => h.id === "srv-ext").borrow = {holder: "组员丙", since: NOW - 30 * 60, until: NOW + 2 * H};
    const evOnlyADown = {colors: ev.colors, occ: {}, events: {
      "srv-a": [{t: NOW - 1.8 * H, kind: "host_down", host: "srv-a", msg: "srv-a 掉线"}, {t: NOW - 1.2 * H, kind: "host_up", host: "srv-a", msg: "srv-a 恢复"}],
      "srv-ext": [],
    }};
    const AJA = pjCtx(dJoinAfter, evOnlyADown);
    const whyJA = run(AJA, `gapWhy(D.lanes.find(l => l.id === "${sl}"), ${NOW - 2 * H}, ${NOW - 50 * 60}, hostBands("pool"))`);
    ok(whyJA.length === 1 && whyJA[0].short === "全池掉线" && whyJA[0].t0 === NOW - 1.8 * H && whyJA[0].t1 === NOW - 1.2 * H,
      "空档结束后才借入的借用机不应抹掉历史全池掉线：" + JSON.stringify(whyJA));

    const dJoinMid = clone(dBrw);
    dJoinMid.hosts.find(h => h.id === "srv-ext").borrow = {holder: "组员丙", since: NOW - 1.5 * H, until: NOW + 2 * H};
    const AJM = pjCtx(dJoinMid, evOnlyADown);
    const whyJM = run(AJM, `gapWhy(D.lanes.find(l => l.id === "${sl}"), ${NOW - 2 * H}, ${NOW - 50 * 60}, hostBands("pool"))`);
    ok(whyJM.length === 1 && whyJM[0].short === "全池掉线" && whyJM[0].t0 === NOW - 1.8 * H && whyJM[0].t1 === NOW - 1.5 * H,
      "空档中段借入的借用机仅应保留借入前的全池掉线区间：" + JSON.stringify(whyJM));

    const dAllFuture = clone(dBrw);
    dAllFuture.lanes.find(l => l.id === sl).consumers = ["srv-ext"];
    dAllFuture.hosts.find(h => h.id === "srv-ext").borrow = {holder: "组员丙", since: NOW - 30 * 60, until: NOW + 2 * H};
    const AAF = pjCtx(dAllFuture, evOnlyADown);
    const whyAF = run(AAF, `gapWhy(D.lanes.find(l => l.id === "${sl}"), ${NOW - 2 * H}, ${NOW - 50 * 60}, hostBands("pool"))`);
    ok(!whyAF.some(x => /全池|掉线/.test(x.short || "")), "空活跃护栏：时段内无已借入消费机时绝不误标全池掉线：" + JSON.stringify(whyAF));

    // 11. 独立兜底审查 P2-1：已归还借用机不在 D.hosts 时，通过后端下发的 lane.consumer_spans 仍能精确按 [since, returned) 裁剪历史空档
    const dSpan = clone(d);
    const spLane = dSpan.lanes.find(l => l.id === sl);
    spLane.consumers = ["srv-a", "srv-ret-ghost"];
    spLane.consumer_spans = {"srv-ret-ghost": [NOW - 5 * H, NOW - 1.3 * H]};
    const ASp = pjCtx(dSpan, evRet);
    const whySp = run(ASp, `gapWhy(D.lanes.find(l => l.id === "${sl}"), ${NOW - 2 * H}, ${NOW - 50 * 60}, hostBands("pool"))`);
    ok(whySp.length === 1 && whySp[0].short === "全池掉线" && whySp[0].t0 === NOW - 1.3 * H && whySp[0].t1 === NOW - 1.0 * H,
      "不在 D.hosts 中的已归还借用机经 consumer_spans 应精准在归还前不误标、归还后标全池掉线：" + JSON.stringify(whySp));
  });
};
