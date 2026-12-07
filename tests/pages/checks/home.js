// 工作台总览、全路由与记录卡冒烟、调度卡、看板服务小卡、多主机、全站分段条及工作台恶意/缺省快照检查。
"use strict";

module.exports = function register(ctx) {
  const {R, ok, t, ta, BAD, BADESC, raw, text, tips, clean, has, clone, ovSrc, pgSrc, ovHtml, pgHtml, OV, OVE, OVS, PJ, RR, RRE, EVN, NOW, H, ROUTES, TABS, mkCtx, run, fire, leak, ADMIN_ME, ovCtx, el, app, side, drw, clickOn, page, defs, USERS, accCtx} = ctx;
  let O = null;

  t("overview", "正常快照装得起来，打开就是总览", () => { O = ctx.O = ovCtx(OV, RR); has(el(O, "view").innerHTML, "运行 / 等待", "总览"); });
  for (const r of ROUTES) t("overview", `路由 ${r} 渲染不报错、不漏 NaN/undefined`, () => clean(page(O, r), r));
  t("overview", "#581 算力池共享清单的积压只在积压推演机的推演里：全部跑完照算，按主机算（租期前跑不完）只算本机在跑的", () => {
    const h = {status: {plan: {lanes: [{shared: "a100", jobs: [{name: "s1", run: true, t1: NOW + H}, {name: "s2", t0: NOW + H, t1: NOW + 9 * H}]},
                                       {jobs: [{name: "q1", t0: NOW, t1: NOW + 2 * H}]}]}}};
    ok(run(O, `planEnd(${JSON.stringify(h)})`) === NOW + 9 * H, "全局与项目的全部跑完算上积压");
    ok(run(O, `planEnd(${JSON.stringify(h)}, true)`) === NOW + 2 * H, "按主机算只算本机在跑的与本机的清单");
    const D2 = clone(OV), a = D2.hosts.find(x => x.id === "srv-a");
    a.lease_end = NOW + 3 * H; a.status.plan = {t: NOW, lanes: [...(a.status.plan?.lanes || []).map(l => ({...l, jobs: l.jobs.filter(j => (j.t1 || 0) < NOW + 3 * H)})), h.status.plan.lanes[0]]};
    const X = ovCtx(D2, RR), hp = page(X, "#/host/srv-a"); clean(hp, "#581 主机页");
    ok(!hp.includes("（晚于租期）"), "积压不算这台租期前跑不完");
  });
  t("overview", "#603 /overview.json 的推演与 todo 只带汇总：总览（预计全部跑完、项目表、任务卡）与主机页和全量快照逐字一致，regLeft 读 n", () => {
    const OVL = ctx.J("overview_lite.json"), L = ovCtx(OVL, RR);
    ok(OVL.hosts.every(h => (h.status?.plan?.lanes || []).every(l => typeof l.end === "number" && l.jobs.every(j => j.run))), "lite 车道带 end、只留在跑的行");
    ok(OVL.hosts.some(h => (h.status?.plan?.lanes || []).some(l => l.end > Math.max(0, ...l.jobs.map(j => j.t1 || 0)))), "快照里得有排队行决定最晚结束的车道，否则比不出差别");
    for (const r of ["#/", "#/host/srv-a", "#/host/srv-b"]) ok(page(L, r) === page(O, r), `${r} 与全量快照渲染不一致`);
    for (const h of OV.hosts) ok(run(L, `planEnd(D.hosts.find(x => x.id === ${JSON.stringify(h.id)}), true)`) === run(O, `planEnd(D.hosts.find(x => x.id === ${JSON.stringify(h.id)}), true)`), `${h.id} 按主机的全部跑完`);
    const sh = {shared: "a100", end: NOW + 9 * H, jobs: [{name: "s1", run: true, t1: NOW + H}]};
    ok(run(L, `laneEnd(${JSON.stringify(sh)})`) === NOW + 9 * H && run(L, `laneEnd(${JSON.stringify(sh)}, true)`) === NOW + H, "共享清单：全局取 end、按主机只算在跑的");
    const args = JSON.stringify({host: "srv-a", state: "active"}) + ", " + JSON.stringify({root: "/r", jobs: "q.txt"}) + ", null";
    run(L, `D.hosts.find(x => x.id === "srv-a").status.todo = [{project: "proj-a", root: "/r", queue: "q.txt", n: 3}]`);
    run(O, `D.hosts.find(x => x.id === "srv-a").status.todo = [{project: "proj-a", root: "/r", queue: "q.txt", jobs: ["a", "b", "c"]}]`);
    ok(run(L, `regLeft(${args}).left`) === 3 && run(O, `regLeft(${args}).left`) === 3, "regLeft：lite 读 n、全量数 jobs");
    run(O, `delete D.hosts.find(x => x.id === "srv-a").status.todo`);
  });
  for (const tab of TABS) t("overview", `总览与主机页的记录卡：${tab}`, () => {
    O.RTAB = tab;
    for (const r of ["#/", "#/host/srv-a", "#/host/srv-b"]) { const h = page(O, r); clean(h, r + " " + tab); if (tab === "events") has(h, 'class="rl', r); }
    O.RTAB = "done";
  });
  t("overview", "GPU 利用率（#51）：首页、主机表、资源卡、组内卡片都由 utilText 出字，保活按 0、带此刻值与 24 小时平均", () => {
    const home = page(O, "#/");
    has(home, "近 10 分钟利用率 58%");                                                         // 三张卡 m10 平均（#665：大字是近 10 分钟）；srv-b 的 worker 起了 20 分钟，已满 10 分钟
    has(tips(home), "近 20 分钟 54%");                                                          // 近 1 小时进悬停：srv-b 不满 1 小时，按覆盖最短的写实际多久
    const a = page(O, "#/host/srv-a");
    has(a, '88%<span class="mut">此刻 95% · 4.8 小时 74%</span>'); has(a, "只有保活（顶到 99%）"); has(tips(a), "近 10 分钟平均 88%"); has(tips(a), "近 1 小时 72%");
    has(run(O, `SPKG["h:srv-a"].at(${NOW})`), "近 10 分钟利用率 0%");                                // 曲线悬停按 series 卡的第 4 项
    const m = run(O, "fUtil(D.fleet.mine[0])"); ok(m.span === "近 10 分钟" && m.big === "44%", "自用主机该取 worker 的近 10 分钟平均：" + JSON.stringify(m));
    const ka = run(O, "fUtil(D.fleet.servers.find(x => x.id === 'srv-d'))");
    ok(ka.big === "0%" && ka.span === "此刻" && ka.sub.includes("只有保活（顶到 82%）") && ka.tip.includes("探针此刻的样本"), "组内服务器只有保活：" + JSON.stringify(ka));
    has(run(O, "fleetGpuTiles(D.fleet.mine[0].sample.gpus, 'job')"), "利用率 0%（近 10 分钟）· 显存");
  });
  t("overview", "总览：告警链到项目页 #/p/<id>，没有 /p/ 的绝对链接", () => {
    const h = page(O, "#/"); has(h, 'href="#/p/proj-a"', "总览"); ok(!/href="\/p\//.test(h), "有 href=\"/p/…\"");
  });
  t("overview", "总览的 KPI「预计全部跑完」只取 worker 推演（不是项目看板按进度算的）", () => {
    const h = page(O, "#/"), want = run(O, `ts(${NOW + 8 * H})`);
    has(h, `预计全部跑完</div><div class="v" style="font-size:19px">${want}`);
    ok(!h.includes(`font-size:19px">${run(O, `ts(${NOW + 9 * H})`)}`), "取了 prog.eta_ts");
    has(h, `预计 ${want} 全部跑完`, "任务卡标题");
  });
  t("overview", "总览：各项目的预计全部跑完、里程碑、最近跑完的时刻与时长格式", () => {
    const h = page(O, "#/");
    has(h, `预计 ${run(O, `ts(${NOW + 8 * H})`)}</span>`, "proj-a 预计全部跑完");
    has(h, `投稿截止 ${run(O, `tsMD(${NOW + 3 * 86400})`)} <span class="mut">（3.0 天后）</span>`, "里程碑");
    has(h, `${run(O, `ts(${NOW - 1.2 * H})`)} beta_eval_s6`, "最近跑完的注");
    has(h, `<td class="sm nw">${run(O, `ts(${NOW - 1.2 * H})`)}</td>`, "doneTable 结束列");
    has(h, `<td class="r">${run(O, `dur(${2 * H})`)}</td>`, "jobsTable 已运行");
    has(h, "4<small> / 7 个任务</small>", "运行 / 等待");   // srv-b 上多一条约定归还挡住的
    has(h, "1 条队列受阻"); has(h, "1 个独占在等"); has(h, `<span class="badge b-warn w-cap">独占</span>`, "等待表的独占");
  });
  t("overview", "总览的「看板服务」小卡（#166）：八格、成立的提醒那格染色并逐条列出原文，悬停写门槛与待装更新的标题；不是 WSL（快照没有 hostcheck）时整张卡不出现", () => {
    const h = page(O, "#/"), V = OV.hostcheck, tp = tips(h);
    has(h, "<b>看板服务</b>"); has(h, "DASHBOARD-HOST · Windows + WSL · 体检于"); has(h, '<span class="badge b-warn">3 项要处理</span>');
    ok((h.match(/class="svc-t/g) || []).length === 8, "不是八格");
    ok((h.match(/class="svc-t hit/g) || []).length === 3, "成立的不是三格（开机、待装更新、更新方式）");
    has(h, `<div class="v">2<small>个</small></div><div class="s">安全更新 1 个</div>`, "待装更新");
    has(h, `<div class="v">${run(O, `dur(${31.2 * 86400})`)}</div>`, "开机多久");
    has(h, `暂停到 ${run(O, `tsMD(${V.pause_until})`)}`, "暂停到期");
    has(h, `<div class="svc-t off"`, "隧道没装是灰的"); has(h, "<div class=\"v\">没装</div>");
    has(h, `<div class="v">74<small>MiB</small></div>`, "服务进程");
    for (const m of Object.values(V.warn)) has(h, `<div class="w">⚠ ${run(O, `esc(${JSON.stringify(m)})`)}</div>`, "提醒原文");
    has(tp, "[安全] 2026-11 Windows 11 累积更新（KB5050505）（已挂 4.0 天）"); has(tp, "开机超过 30 天提醒"); has(tp, "白天 9–22 点推");
    ok(!page(ovCtx(OVS, RR), "#/").includes("看板服务"), "sparse 出了卡");
  });
  t("overview", "「看板服务」小卡：体检停了、还没体检过、更新方式是自动装、隧道断开、读不了 Windows 各有说法", () => {
    const S = JSON.parse(JSON.stringify(OV));
    Object.assign(S.hostcheck, {t: NOW - 3600, au: {manual: false, text: "自动安装（Windows 缺省）"}, tunnel: {state: "down", since: NOW - 1800, unit: "u"}, err: {win: "拒绝访问"}, warn: {}});
    const h = page(ovCtx(S, RR), "#/");
    has(h, `体检停在 ${run(O, `tsNear(${NOW - 3600})`)}`); has(h, '<span class="badge b-ok">正常</span>');
    has(h, `<div class="svc-t cau subhit"`, "自动装标黄"); has(h, "<div class=\"v\">自动装</div>");
    has(h, `<div class="v">断开</div><div class="s">已断 ${run(O, `dur(1800)`)}</div>`); has(h, "读不了 Windows：拒绝访问");
    S.hostcheck = {t: null}; has(page(ovCtx(S, RR), "#/"), "还没体检过");
  });
  t("overview", "「看板服务」小卡：正常无维护默认折叠，有告警或计划维护自动展开（#165、#396），且不含内部字样", () => {
    const h0 = page(O, "#/");
    ok(!h0.includes("计划维护"), "没在维护也写了");
    ok(!h0.includes("#157") && !h0.includes("TX 的看门狗") && !h0.includes("到 TX 公网入口"), "不应包含内部字样 #157 或 TX");
    // OV 默认有 hostcheck 告警（warn 非空），应自动展开；清空 warn 与 err 后默认折叠
    has(h0, '<details class="dfold svc-fold" open>', "有告警时宿主机体检卡应自动展开");
    const S0 = JSON.parse(JSON.stringify(OV)); S0.hostcheck.warn = {}; S0.hostcheck.err = {}; S0.hostcheck.maint = null;
    const hc = page(ovCtx(S0, RR), "#/");
    has(hc, '<details class="dfold svc-fold">', "正常无告警无维护时应默认折叠");
    ok(!hc.includes('<details class="dfold svc-fold" open>'), "正常无告警无维护时不应默认展开");
    // 计划维护中自动展开，且不含 TX 与 labmon server maint off
    const S = JSON.parse(JSON.stringify(S0)); S.hostcheck.maint = NOW + 1800;
    const h = page(ovCtx(S, RR), "#/");
    has(h, '<details class="dfold svc-fold" open>', "计划维护中应自动展开");
    has(h, `<div class="svc-m sm">计划维护到 ${run(O, `tsNear(${NOW + 1800})`)}：期间暂停体检提醒与外部探活告警`);
    ok(!h.includes("labmon server maint off"), "维护提示不应暴露裸 CLI");
    S.hostcheck.maint = NOW - 60; ok(!page(ovCtx(S, RR), "#/").includes("计划维护"), "到期了还写");
  });
  t("overview", "备用（服务租约 #163）：各页顶上一条横幅，写 lease.text 给的那句；是主、没跑过租约都不出", () => {
    ok(!page(O, "#/").includes("<b>备用</b>"), "是主也出了横幅"); ok(!page(ovCtx(OVS, RR), "#/").includes("<b>备用</b>"), "没跑过租约也出了横幅");
    const S = JSON.parse(JSON.stringify(OV));
    S.server = {role: "standby", id: "mac-1", holder: "dashboard-host-1", say: "这台看板服务是备用：主是 dashboard-host-1"};
    for (const r of ["#/", "#/host/srv-a", "#/hosts/scm", "#/log"]) has(page(ovCtx(S, RR), r), '<div class="lanbar"><b>备用</b><span>这台看板服务是备用：主是 dashboard-host-1</span></div>', r);
    const e = page(ovCtx(OVE, RRE), "#/"); clean(e, "evil 横幅"); has(e, "<b>备用</b><span>主是 " + BADESC);
  });
  t("overview", "「看板服务」小卡：恶意字符串都转义", () => {
    const h = page(ovCtx(OVE, RRE), "#/"); clean(h, "evil #/"); has(h, "机" + BADESC); has(h, "隧道" + BADESC); has(h, "错" + BADESC);
    has(h, '<span class="badge b-mute">备用</span>');
  });
  t("overview", "顶栏：更新时刻 = tsMD + tsHM 两段（窄屏只留时分）", () => {
    const top = el(O, "top").innerHTML;
    has(top, `<span class="dsk">${run(O, `tsMD(${NOW})`)} </span>${run(O, `tsHM(${NOW})`)}<span class="dsk"> 更新</span>`);
  });
  t("overview", "等待表：排位、屏障、预计开始；排不上的写原因、被指令挡住的不推演", () => {
    const h = page(O, "#/");
    has(h, `#1 <span class="badge b-warn">屏障</span>`, "alpha_train_s2");
    has(h, `<td class="sm nw num" >${run(O, `ts(${NOW + 3 * H})`)}</td>`, "预计开跑");
    has(h, 'data-tip="推演里排不上：推演到 7 天后还没轮到"', "beta_eval_s1");
    has(h, 'data-tip="被临时指令挡住的不推演"', "beta_eval_s2");
    has(h, "被旧 gpu_queue 占着", "队列受阻");
    const w = run(O, `(() => { const h = D.hosts[0]; const ws = h.status.waiting.map(w => ({...w, h})); return [rankTip(ws[1], ws), rankTip(ws[2], ws), rankTip(ws[3], ws), rankTip({...ws[2], since: null}, ws), rankTip(ws[4], ws)]; })()`);
    has(w[0], "成了屏障，这个在它放行前跑不完，让它先", "alpha_train_s3 的排位解释"); has(w[0], "是同一项目、先来的");
    has(w[1], "排第 3"); has(w[2], "被临时指令挡住，不参与排队"); has(w[3], "已等 —"); has(w[4], "依赖还没满足，不参与排队");
    has(h, "等的 beta_prep 跑失败了", "等待表写依赖原因");
    ok(!leak(w.join("\n")), "rankTip 漏 NaN/undefined");
    // #586 防饿死：等满门槛排到最前的屏障，与排在它后面、原本更优先的
    const sv = run(O, `(() => { const h = D.hosts[0]; const ws = h.status.waiting.map(w => ({...w, h}));
      ws[0] = {...ws[0], pos: {...ws[0].pos, starve: 240}}; return [rankTip(ws[0], ws), rankTip(ws[1], ws)]; })()`);
    has(sv[0], "等满 4.0 小时，排到所有没等这么久的前面（防饿死）"); has(sv[0], "成了屏障：前后的都只放它放行前跑得完的");
    has(sv[1], "前面的 alpha_train_s2 已等满 4.0 小时，排到最前（防饿死）");
    ok(!leak(sv.join("\n")), "防饿死 rankTip 漏 NaN/undefined");
  });
  t("overview", "调度卡：规则一句话短，算法细节（减半）只在 ⓘ 的提示里；权重、优先、暂停", () => {
    const h = run(O, "schedCard()"); clean(h, "调度卡");
    has(h, "按份额轮流（"); has(h, " 优先"); has(h, "暂停中");
    ok(!text(h).includes("减半"), "「减半」出现在正文里"); ok(tips(h).includes("减半"), "ⓘ 里没有算法细节");
    has(h, `到 ${run(O, `tsNear(${NOW + 6 * H})`)}`, "优先到期");
    has(h, run(O, "dur(12.5 * 60)"), "平均等");
    // 权重（#143）：与管理抽屉同一个胶囊「权重 − ×1 +」，不弹窗；−、+ 在档间走，现值不在档上的走到最近的档，到头的禁用
    has(h, '<td class="nw"><span class="flag wcap">', "调度卡的权重格该是胶囊"); has(h, 'data-sch="wd" data-p="proj-a"'); has(h, 'data-sch="wu" data-p="proj-b"');
    ok(!/data-sch="w"[ >]/.test(h), "调度卡的权重不该再是弹窗按钮"); has(h, run(O, "schedW(D.sched.projects[0])"), "调度卡与抽屉该是同一个 schedW");
    ok(run(O, "[wStep(2.5, -1), wStep(2.5, 1), wStep(1, -1), wStep(0.1, -1), wStep(1000, 1)].join()") === "2,3,0.75,,", run(O, "[wStep(2.5, -1), wStep(2.5, 1), wStep(1, -1)].join()"));
    const top = run(O, "schedW({id: 'x', w: 1000})"); ok(/data-sch="wu" data-p="x" aria-label="权重调高" disabled/.test(top) && !/data-sch="wd" data-p="x" aria-label="权重调低" disabled/.test(top), "到最高档时 + 该禁用、− 不禁用");
    run(O, `POP = null; SF = []; WTM = []; const _st = setTimeout; setTimeout = (f, ms) => { if (ms === W_DEBOUNCE_MS) { WTM.push(f); return WTM.length; } return _st(f, ms); };
      fetch = (u, o) => { SF.push([u, JSON.parse(o.body)]); return new Promise(() => {}); }; schedAct("wd", "proj-b")`);
    ok(run(O, "POP") === null && run(O, "SF.length") === 0 && run(O, "WTM.length") === 1, "点 − 先防抖不立刻发请求");
    run(O, "WTM.pop()()");
    ok(run(O, "JSON.stringify(SF)") === JSON.stringify([["sched/weight", {project: "proj-b", weight: 1.5}]]), "防抖到期后发 POST：" + run(O, "JSON.stringify(SF)"));
    run(O, "SWB.clear(); WED = null");
  });
  t("overview", "#23 份额按人：几个人在用卡时调度卡按人分组、应得按人均分再按权重分，排位解释先比人；只有一人时照旧", () => {
    const r = run(O, `(() => { const S = D.sched, old = JSON.stringify(S.projects), h = D.hosts[0];
      Object.assign(S.projects[0], {person: "张三", pk: "k1", puse: 20.9}); Object.assign(S.projects[1], {person: null, pk: "k2", puse: 3.2});
      S.projects.push({id: "proj-c", person: "张三", pk: "k1", puse: 20.9, w: 1, use: 2.0, cards: 0, queued: 1, waiting: 0, wait_avg: null, wait_n: 0, focus: null, paused: null});
      const prev = {project: "proj-a", name: "a9", h, pos: {n: 1, puse: 0.5, focus: false, ratio: 1.0}, since: D.generated - 60, why: "放不下"};
      const x = {project: "proj-b", name: "b9", h, pos: {n: 2, puse: 1.0, focus: false, ratio: 0.5}, since: D.generated - 60, why: "放不下"};
      const out = [schedCard(), shareBar(S.projects[1]), shareBar(S.projects[0]), rankTip(x, [prev, x])];
      S.projects = JSON.parse(old); return out; })()`);
    clean(r[0], "按人的调度卡");
    has(r[0], "按人轮流（"); has(r[0], 'class="sch-pp"'); has(r[0], "<b>张三</b>"); has(r[0], "<b>其他人</b>", "普通用户看别人的项目没有主人名");
    has(r[0], "在各自主人的项目里", "优先只在同一人的项目里排前");
    ok(r[0].indexOf("<b>其他人</b>") < r[0].indexOf("<b>张三</b>"), "人按近期用量合计从小到大排（与放行先后一致）");
    has(r[1], "—", "其他人名下仅 1 个活跃项目时 shareBar 应收起为 —");
    has(r[2], "/ 50%", "张三名下 2 个同权重活跃项目，proj-a 本人内应得 50%（1 ÷ 2）");
    has(tips(r[2]), "本人内应得 50%"); ok(tips(r[0]).includes("份额按人算"), "ⓘ 说明份额按人算");
    has(r[3], "先比人：其他人名下几个项目的竞争期用量合计 1.0 卡·时"); has(r[3], "这人近期用得更少（0.5 < 1.0 卡·时）");
    // #797/#832：人层竞争期份额（cuse_sum + 竞争期活跃分母）与小样本降噪、独用免记账、项目层本人内部分配
    const pb = run(O, `(() => { const S = D.sched, old = JSON.stringify(S);
      S.use_sum = 154.0; S.cuse_sum = 4.0; S.contended = true;
      S.projects = [
        {...S.projects[0], id: "proj-a", person: "张三", pk: "k1", puse: 2.0, pw: 1, w: 1, use: 102.0, cards: 1, queued: 0, waiting: 0},
        {...S.projects[1], id: "proj-b", person: "李四", pk: "k2", puse: 2.0, pw: 1, w: 1, use: 2.0, cards: 1, queued: 0, waiting: 0},
        {...S.projects[1], id: "proj-solo", person: "王五", pk: "k3", puse: 0.0, pw: 1, w: 1, use: 50.0, cards: 0, queued: 0, waiting: 0},
      ];
      const pA = personBar([S.projects[0]]), pSolo = personBar([S.projects[2]]);
      // 小样本（cuse_sum < 2 卡·时）降噪
      S.cuse_sum = 0.52; S.projects[0].puse = 0.5; S.projects[1].puse = 0.02;
      const pSmall = personBar([S.projects[0]]);
      // 无竞争（cuse_sum == 0, contended = false）显式提示独用免记账
      S.cuse_sum = 0; S.contended = false; S.projects[0].puse = 0; S.projects[1].puse = 0;
      const pZero = personBar([S.projects[0]]);
      Object.assign(S, JSON.parse(old)); return [pA, pSolo, pSmall, pZero]; })()`);
    has(pb[0], "50% ", "人层占比应按竞争期 cuse_sum=4.0 计算（2/4=50%），不被独用全量 104 压扁");
    has(pb[0], "/ 50%", "曾独用但无竞争期用量的王五不应稀释张三/李四的竞争期应得（仍为 50% 而非 33%）");
    has(tips(pb[0]), "竞争期用量合计 2.0 / 4.0 卡·时");
    has(pb[1], "未参与竞争（独用免记账）", "仅独用未参与竞争的人行不画空条");
    has(pb[2], "刚进入竞争 · 0.5 / 0.5 卡·时", "cuse_sum < 2 卡·时应降噪为中性文字而非夸张百分比条");
    ok(!pb[2].includes('class="due"'), "小样本降噪态不应画进度条");
    has(pb[3], "暂无竞争（独用免记账）", "cuse_sum == 0 时应显示暂无竞争（独用免记账）");
    ok(!pb[3].includes('class="due"'), "无竞争态不应画 0% / 50% 空条");
    ok(!leak(r.join("\n")), "按人的调度卡漏 NaN/undefined");
    const one = run(O, "schedCard()"); has(one, "按份额轮流（"); ok(!one.includes("sch-pp"), "只有一个人时不分组");
    // #683：份额的口径写在 ⓘ 里：池成员算的只含池内用量（pool_only），池外主机算的含同一共享盘各主机
    const sc = run(O, `(() => { const S = D.sched, old = S.pool_only; S.pool_only = true; const a = schedCard(); S.pool_only = false; const b = schedCard(); S.pool_only = old; return [a, b]; })()`);
    has(tips(sc[0]), "只算算力池成员主机上的卡·时，借来的卡与池外主机不算"); has(tips(sc[1]), "是同一共享盘各主机上的卡·时");
  });
  t("overview", "#645/#789 管理员总览「项目与调度」融合卡只列本人项目（与普通用户 #441 同口径），应得照旧按全站人数；算力池页的调度卡仍列全部、能改他人权重", () => {
    const snap = clone(OV);
    snap.sched.projects[0].person = "ME";
    snap.sched.projects[1].person = "ME";
    snap.sched.projects.push({id: "proj-x", person: "bob", pk: "kb", puse: 9.0, pw: 1, w: 3, use: 9.0, cards: 2, queued: 1, waiting: 1, wait_avg: null, wait_n: 0, focus: null, paused: null});
    snap.sched.use_sum += 9.0;
    const A = accCtx(snap, ADMIN_ME);
    const home = page(A, "#/"); clean(home, "管理员总览");
    const card = run(A, "projectsSchedCard()");
    has(card, 'href="#/p/proj-a"'); has(card, 'data-sch="wu" data-p="proj-b"', "本人项目照旧能改权重");
    ok(!card.includes("proj-x") && !card.includes("bob"), "管理员总览项目与调度融合卡不该出现他人项目或人名：" + card);
    ok(!home.includes('data-p="proj-x"') && !/<b>bob<\/b>/.test(home), "总览页面上不该有他人项目的调度行");
    has(card, 'href="#/pool">全部项目 →</a>', "藏了他人项目时给出去算力池页的入口");
    has(card, "我的竞争期份额", "多人活跃时管理员总览项目与调度融合卡顶部应紧凑露出我的竞争期份额");
    has(tips(run(A, "shareBar(D.sched.projects[0])")), "本人内应得 33%", "项目层 shareBar 应按本人名下多项目内部分配（1 ÷ 3）");
    has(tips(run(A, "personBar([D.sched.projects[0]])")), "竞争期活跃的 2 人各应得 50%", "人层 personBar 应按竞争期活跃两人算 50%");
    ok(run(A, "D.sched.projects.length") === 3, "快照里的调度数据不能被裁剪");
    const pool = page(A, "#/pool"); clean(pool, "管理员算力池页");
    has(pool, 'data-sch="wu" data-p="proj-x"', "算力池页的调度卡仍能改他人项目的权重"); has(pool, "<b>bob</b>");
    ok(!run(accCtx(OV, ADMIN_ME), "projectsSchedCard()").includes("全部项目 →</a>"), "没藏项目时不写入口");
    // #832：真实 /api/me 字段为 fleet_person（无 person）：管理员总览含排在前面的历史无主项目（归属另一默认管理员人员）时，
    // mySchedGroup 必须严格按 ME.fleet_person 匹配本人组，绝不冒用首组；无匹配本人项目时不渲染错误的「我的竞争期份额」
    const snapMix = clone(OV);
    snapMix.projects = [
      {...OV.projects[0], id: "proj-legacy", title: "历史无主", owner: null},
      {...OV.projects[1], id: "proj-mine", title: "管理员本人", owner: "boss"},
    ];
    snapMix.sched = {
      ...OV.sched, use_sum: 20.0, cuse_sum: 20.0, contended: true, people_n: 2, cpeople_n: 2, cpeople_w: 3.0,
      projects: [
        {...OV.sched.projects[0], id: "proj-legacy", person: "LEGACY_ADMIN", pk: "k-leg", puse: 16.0, pw: 1, w: 1, use: 16.0, cards: 1},
        {...OV.sched.projects[1], id: "proj-mine", person: "ME", pk: "k-me", puse: 4.0, pw: 2, w: 1, use: 4.0, cards: 1},
      ],
    };
    const A2 = accCtx(snapMix, ADMIN_ME);
    const cardMix = run(A2, "projectsSchedCard()");
    has(cardMix, "我的竞争期份额", "匹配到 ME.fleet_person 组时应展示本人竞争期份额");
    has(cardMix, "20% ", "应取 ME(4/20=20%) 而非首组 LEGACY_ADMIN(16/20=80%)");
    has(cardMix, "/ 67%", "应取 ME 权重 2/(1+2)=67% 而非首组 33%");
    ok(!cardMix.includes("80% "), "绝不能冒用排在前面的历史无主项目组份额");
    const snapNoMe = clone(snapMix);
    snapNoMe.projects = [snapMix.projects[0]];
    snapNoMe.sched.projects = [snapMix.sched.projects[0]];
    const A3 = accCtx(snapNoMe, ADMIN_ME);
    ok(!run(A3, "projectsSchedCard()").includes("我的竞争期份额"), "管理员名下无匹配 fleet_person 的项目时，不应冒用历史无主项目组展示我的竞争期份额");
  });
  t("overview", "#23 人的用量合计取看板按完整用量算的 puse（含已归档、卡上不列的项目），不只加卡上列着的几行", () => {
    const r = run(O, `(() => { const S = D.sched, old = JSON.stringify(S), save = JSON.stringify(S.projects);
      Object.assign(S.projects[0], {person: "张三", pk: "k1", puse: 22.1}); Object.assign(S.projects[1], {person: "李四", pk: "k2", puse: 33.2});   // 李四已归档的项目还有 30 卡·时
      S.use_sum = 52.1; S.cuse_sum = 52.1;
      const out = [schedCard(), personBar([S.projects[1]])]; S.projects = JSON.parse(save); Object.assign(D, {sched: JSON.parse(old)}); return out; })()`);
    clean(r[0], "按人的调度卡（含已归档用量）");
    ok(r[0].indexOf("<b>张三</b>") < r[0].indexOf("<b>李四</b>"), "李四名下合计更多（含已归档的），排在张三后面，与 worker 放行先后一致");
    has(r[0], "合计 33.2 卡·时", "人那一行写完整的合计");
    has(r[1], "64% <span", "占比的分母是所有项目的用量和（use_sum）");
    ok(!leak(r.join("\n")), "漏 NaN/undefined");
  });
  t("overview", "#96 调度卡的暂停与恢复：项目级的（所有主机）按钮撤它，只在几台单独下的徽标写主机与带 --host 的撤销命令", () => {
    const h = run(O, "POP = null; schedCard()"); clean(h, "调度卡");
    has(h, `data-sch="uf" data-p="proj-a"`, "proj-a 项目级优先：撤销优先"); has(h, `data-sch="p" data-p="proj-a"`, "proj-a 没暂停：暂停按钮");
    has(h, `data-sch="f" data-p="proj-b"`); has(h, `data-sch="p" data-p="proj-b"`, "只在 srv-a 单独暂停的：按钮仍是项目级的暂停");
    has(h, "暂停中（部分主机）"); has(tips(h), "主机页的「临时指令」撤销"); ok(!tips(h).includes("labmon resume"), "调度卡悬停不应暴露裸 CLI"); has(h, `（只在 ${run(O, "hostShort(D.hosts[0])")}）`, "规则一句写只在哪台");
    ok(!tips(h).includes("[sched."), "调度卡说明不应暴露 [sched.*] 配置节名");
    const g = run(O, "(() => { const p1 = D.sched.projects[1].paused; D.sched.projects[1].paused = {until: null, hosts: null}; const r = schedCard(); D.sched.projects[1].paused = p1; return r; })()");
    has(g, `data-sch="ur" data-p="proj-b"`, "项目级暂停：恢复按钮"); ok(!g.includes("部分主机"), "项目级的不该写部分主机"); has(tips(g), "无期限，所有主机（含之后加入的）");
    run(O, `POP = null; schedAct("p", "proj-a")`); ok(run(O, "POP.k") === "sp" && run(O, "POP.wnow") === true, "暂停的弹窗与到期缺省");
    const pp = run(O, "schedCard()"); has(pp, `id="schp"`); ok(!pp.includes("labmon pause"), "暂停弹窗不应再写裸 CLI"); clean(pp, "暂停弹窗");
    run(O, `SF = []; fetch = (u, o) => { SF.push([u, JSON.parse(o.body)]); return new Promise(() => {}); }; whenTap({wq: "clr"}); schedAct("pgo", "proj-a")`);
    ok(JSON.stringify(run(O, "SF")) === JSON.stringify([["sched/pause", {project: "proj-a", until: null}]]), JSON.stringify(run(O, "SF")));
    run(O, `POP = null; SF = []; schedAct("ur", "proj-b"); schedAct("urgo", "proj-b")`);
    ok(JSON.stringify(run(O, "SF")) === JSON.stringify([["sched/resume", {project: "proj-b"}]]), JSON.stringify(run(O, "SF")));
    run(O, "POP = null");
    // 临时指令表：项目级的主机写“全部”、引导到调度卡撤销；单机 pause/drain 对管理员给撤销按钮（#241、#396，不暴露裸 CLI）；总览各主机合起来时项目级的只列一次
    const ot = run(O, `ovrTable([{kind: "focus", target: "proj-a", global: true, h: D.hosts[0]}, {kind: "pause", target: "proj-b", h: D.hosts[0]}], true)`);
    has(ot, `<td class="nw">全部</td>`); has(ot, "可在调度卡撤销"); ok(!ot.includes("labmon unfocus") && !ot.includes("labmon resume"), "临时指令表不应暴露裸 CLI"); has(ot, 'data-ovr="open" data-kind="pause" data-host="srv-a" data-target="proj-b"');
    const dt = run(O, `ovrTable([{kind: "drain", target: null, h: D.hosts[0]}], false)`);
    has(dt, 'data-ovr="open" data-kind="drain" data-host="srv-a" data-target=""', "drain 的撤销按钮"); ok(!dt.includes("labmon undrain"), "drain 撤销按钮悬停不应暴露裸 CLI");
    // 外租短租机自动租期截止（#421）：显示「租期截止」与「随主机租期自动生效」，不误显“取消预备”
    const lt = run(O, `ovrTable([{kind: "deadline", target: "lease", at: ${NOW + 3600}, until: null, h: D.hosts[0]}], true)`);
    has(lt, "租期截止", "外租机租期截止文案"); has(lt, "随主机租期自动生效", "外租机租期截止撤销列说明");
    has(lt, `截止 ${run(O, `tsNear(${NOW + 3600})`)}`, "外租机租期截止时刻"); ok(!lt.includes("取消预备"), "外租机租期截止不应显示取消预备");
    // 单机 focus 对管理员同样给出 GUI 撤销按钮（经 POST api/override/unfocus）
    const ft = run(O, `ovrTable([{kind: "focus", target: "proj-b", h: D.hosts[0]}], false)`);
    has(ft, 'data-ovr="open" data-kind="focus" data-host="srv-a" data-target="proj-b"', "单机 focus 应对管理员提供撤销按钮");
    run(O, `POP = null; SF = []; fetch = (u, o) => { SF.push([u, JSON.parse(o.body)]); return new Promise(() => {}); }; ovrUndoAct("open", {kind: "focus", host: "srv-a", target: "proj-b"}); ovrUndoAct("go", {kind: "focus", host: "srv-a", target: "proj-b"})`);
    ok(JSON.stringify(run(O, "SF")) === JSON.stringify([["api/override/unfocus", {target: "proj-b", hosts: ["srv-a"]}]]), "单机 focus 撤销应调用 api/override/unfocus：" + JSON.stringify(run(O, "SF")));
    run(O, "POP = null");
    has(run(O, `(() => { ST.set("cardOpen", {"rec:home": true}); ST.set("recTab", {home: "ovr"}); const r = home(); ST.set("cardOpen", {}); return r; })()`), `临时指令<span class="mut">4 条</span>`, "项目级的只列一次");
  });
  t("overview", "记录：按天分组只写时分，片段写月-日 时分；平台操作合成一事；同类合并 ×N", () => {
    const h = page(O, "#/log");
    const last = RR[0].t;                  // 最新一条在 NOW - 60：快照在 0 点后一分钟内生成时它是昨天的，标题不带“今天”
    has(h, `${new Date(last * 1000).toDateString() === new Date(NOW * 1000).toDateString() ? "今天 · " : ""}${run(O, `tsMD(${last})`)} 周`, "日期标题");
    ok(!/class="rr-tm">\d\d-\d\d /.test(h), "记录页的行写了月-日");
    has(h, `class="rr-tm">${run(O, `tsHM(${NOW - 60})`)}</span>`);
    has(h, "续租", "合成事"); has(h, `<span class="badge b-`, "合成事的结果");
    const frag = run(O, "recSlice({}, 20)"); has(frag, `class="rr-tm">${run(O, `ts(${NOW - 60})`)}</span>`, "片段");
    has(frag, 'href="#/log"', "链到记录页"); has(run(O, "recSlice({host: 'srv-a'}, 40)"), 'href="#/log?host=srv-a"');
    has(h, "worker 新加的事件", "未知种类照样列出");
  });
  // #605：总览任务卡的行数上限。srv-a 再加 12 条普通等待、40 个在跑；告警行（缺文件、依赖失败、因 CPU 被挡）与展开着的照列
  t("overview", "总览任务卡：等待表每台先列前 3 条、在跑超 30 行折起，告警行照列，展开不丢行，主机页不折（#605）", () => {
    const S = clone(OV), a = S.hosts.find(h => h.id === "srv-a"), w0 = a.status.waiting.find(w => w.name), r0 = a.status.running[0];
    a.status.waiting.push(...Array.from({length: 12}, (_, i) => ({...w0, name: `extra_w${i}`, miss: false, dep: null, cpu_wait: null, pos: {n: 20 + i}})));
    a.status.running.push(...Array.from({length: 40}, (_, i) => ({...r0, name: `extra_r${i}`, pid: 9000 + i, excl: null, use: {...r0.use, with_gpu: []}})));
    const named = h => (h.status.waiting || []).filter(w => w.name), pin = w => !!(w.miss || (w.dep && w.dep !== "wait") || w.cpu_wait);
    const C = ovCtx(S, RR, "#/");
    run(C, 'OPEN.clear(); CO = {}; const g0 = ST.get, s0 = ST.set; ST.get = (k, d) => k === "cardOpen" ? CO : g0(k, d); ST.set = (k, v) => k === "cardOpen" ? (CO = v) : s0(k, v)');   // ovCtx 把 cardOpen 钉死了：换成可写的
    const v = () => el(C, "view").innerHTML, rows = (h, id) => (h.match(new RegExp(`data-mk="w:${id}\\|`, "g")) || []).length;
    let h = page(C, "#/");
    for (const x of S.hosts) {
      const all = named(x), want = all.filter((w, i) => i < 3 || pin(w)).length, shown = rows(h, x.id);
      const fold = all.length - want >= 2;
      ok(shown === (fold ? want : all.length), `${x.id}：应列 ${fold ? want : all.length} 条，实列 ${shown}`);
      if (fold) has(h, `${run(C, `hostShort(D.hosts.find(h => h.id === "${x.id}"))`)} 还有 ${all.length - want} 条`, `${x.id} 的折叠行`);
    }
    for (const w of named(a).filter(pin)) has(h, w.name, "告警行照列");
    const jobsN = S.hosts.reduce((n, x) => n + (x.status.running || []).length + (x.status.external || []).length, 0);
    ok((h.match(/<tr class="link job/g) || []).length <= 30 + 3 && /在跑的还有 \d+ 条/.test(h), `在跑表应折到 30 行左右：${(h.match(/<tr class="link job/g) || []).length} / ${jobsN}`);
    ok(h.length < 300 * 1024, `总览 HTML 应在 300 KB 内：${Math.round(h.length / 1024)} KB`);
    clickOn(C, "[data-tkopen]", {tkopen: "w:srv-a"});
    ok(rows(v(), "srv-a") === named(a).length && /data-tkopen="w:srv-a"[^>]*>收起/.test(v()), `展开后 srv-a 的 ${named(a).length} 条应都在：${rows(v(), "srv-a")}`);
    clickOn(C, "[data-tkopen]", {tkopen: "run"});
    const mine = S.hosts.flatMap(x => [...(x.status.running || []), ...(x.status.external || [])]).filter(j => j.project && !j.other).length;
    ok((v().match(/<tr class="link job/g) || []).length === mine && !/在跑的还有/.test(v()), `展开在跑表后 ${mine} 行应都列出：${(v().match(/<tr class="link job/g) || []).length}`);
    clickOn(C, "[data-tkopen]", {tkopen: "w:srv-a"});
    ok(rows(v(), "srv-a") < named(a).length, "再点收起");
    const hp = page(C, "#/host/srv-a");
    ok(rows(hp, "srv-a") === named(a).length && !hp.includes("tkmore"), "主机页是完整明细，不折");
    // 原快照的 srv-a：折起来只能藏 1 条，不折；记着展开也不该出「收起」
    const C2 = ovCtx(clone(OV), RR, "#/"), a2 = OV.hosts.find(h => h.id === "srv-a");
    ok(named(a2).length > 4 && named(a2).length - named(a2).filter((w, i) => i < 3 || pin(w)).length < 2, "前提：原快照 srv-a 只多出 1 条");
    run(C2, 'ST.get = (k, d) => k === "cardOpen" ? {"tk:w:srv-a": true} : d');
    ok(!page(C2, "#/").includes('data-mk="tm:w:srv-a"'), "只多一条时展开着也不该有折叠行");
  });
  // #604：翻得深时每轮刷新不重拼整张表。DOM 桩里没有真 DOM：给 #lglist 一个只认按天块的假容器，morphHtml、template 换成计数的，看 logSync 动了哪些块
  t("overview", "记录页：来了新的一轮只动最前那天，加载更早只接末尾，别的刷新不动列表（#604）", () => {
    const L = ovCtx(clone(OV), RR, "#/log");
    const row = (k, msg) => ({t: NOW - 120 - k * 400, kind: "queue", msg: msg || `第 ${k} 条`, host: k % 3 ? "srv-a" : "srv-b"});
    const rows = Array.from({length: 1000}, (_, k) => row(k)), days = rs => new Set(rs.map(e => new Date(e.t * 1000).toDateString())).size;
    const W = {morph: [], mk: 0, rm: 0, ins: 0, inner: 0}, reset = () => Object.assign(W, {morph: [], mk: 0, rm: 0, ins: 0, inner: 0});
    class Blk {
      constructor(mk) { this.mk = mk; this.parent = null; }
      getAttribute(k) { return k === "data-mk" ? this.mk : null; }
      get nextElementSibling() { const p = this.parent; return p ? p.kids[p.kids.indexOf(this) + 1] || null : null; }
      remove() { W.rm++; this.parent.kids.splice(this.parent.kids.indexOf(this), 1); this.parent = null; }
    }
    const parse = h => [...h.matchAll(/<section class="lgblk" data-mk="([^"]*)">/g)].map(m => new Blk(m[1]));
    const box = {kids: [], get children() { return this.kids; }, get firstElementChild() { return this.kids[0] || null; },
      set innerHTML(h) { W.inner++; this.kids = parse(h); this.kids.forEach(k => { k.parent = this; }); },
      insertBefore(n, ref) { W.ins++; if (n.parent) n.parent.kids.splice(n.parent.kids.indexOf(n), 1); n.parent = this; this.kids.splice(ref ? this.kids.indexOf(ref) : this.kids.length, 0, n); return n; }};
    Object.assign(L, {__box: box, __W: W, __parse: parse});
    run(L, `MORPH_OK = true; LOG = {key: "", rows: ${JSON.stringify(rows)}, cats: {queue: 1000}, gen: D.generated, more: true};
      const gid = document.getElementById; document.getElementById = id => id === "lglist" ? __box : gid(id);
      const ce = document.createElement; document.createElement = tag => tag === "template" ? {set innerHTML(h) { __W.mk++; this.content = {firstElementChild: __parse(h)[0]}; }} : ce(tag);
      morphHtml = (el, h) => { if (el.mk) __W.morph.push(el.mk); }`);
    run(L, "render(true)");
    const n0 = days(rows), first = [...box.kids];
    ok(W.inner === 1 && box.kids.length === n0 && n0 >= 4, `首屏应一次写进 ${n0} 天：写 ${W.inner} 次、${box.kids.length} 块`);
    reset(); run(L, "render(false); render('keep'); render(false)");
    ok(!W.morph.length && !W.mk && !W.ins && !W.rm && !W.inner, "数据没变的刷新不该动列表：" + JSON.stringify(W));
    reset(); run(L, `LOG.rows = [${JSON.stringify([-3, -2, -1].map(k => row(k / 10, "新来的 " + k)))}, ...LOG.rows].flat(); render(false)`);
    ok(W.morph.length === 1 && W.morph[0] === first[0].mk && !W.mk && !W.ins && !W.rm && !W.inner, "来了 3 条只该局部更新最前那天：" + JSON.stringify(W));
    ok(box.kids.every((b, i) => b === first[i]), "别的天应原样留着");
    const older = Array.from({length: 400}, (_, k) => row(1000 + k)), add = days([...rows, ...older]) - n0;
    reset(); run(L, `LOG.rows = [...LOG.rows, ...${JSON.stringify(older)}]; render(false)`);
    ok(W.morph.length <= 1 && W.mk === add && W.ins === add && !W.rm && !W.inner && add >= 1, `加载更早只接末尾 ${add} 天（最后那天可能续上）：` + JSON.stringify(W));
    ok(first.slice(0, -1).every((b, i) => box.kids[i] === b), "前面的天应原样留着");
    reset(); run(L, `REXP.add(rowKey(LOG.rows[600])); render("keep")`);
    ok(W.morph.length === 1 && W.morph[0] === run(L, `"d:" + new Date(LOG.rows[600].t * 1000).toDateString()`), "展开一条只该动它那天：" + JSON.stringify(W));
    reset(); run(L, `D.hosts[0].label = "改名了"; render(false)`);
    ok(W.morph.length === box.kids.length, "服务器改名后各天都该更新：" + JSON.stringify(W));
  });
  t("overview", "记录页：按天块的 content-visibility 包含不困住处置浮窗，开着浮窗的那天解除（#604 审查）", () => {
    // content-visibility: auto 带布局与绘制包含：浮窗（.pop，窄屏 position: fixed）会被这天裁掉、定位参照变成这块
    ok(/\.lgblk\s*\{[^}]*content-visibility:\s*auto/.test(ovHtml), "按天块应有 content-visibility: auto");
    ok(/\.lgblk:has\(\.pop\)\s*\{\s*content-visibility:\s*visible;?\s*\}/.test(ovHtml), "开着浮窗的那天应解除包含（.lgblk:has(.pop)）");
    const adm = ovCtx(OV, [{kind: "report", report_id: "R-x", reporter: "amy", host: "srv-a", t: NOW - 5, msg: "R-x · 现象"}], "#/log");
    run(adm, 'ME = {name: "boss", admin: true, write: true, ops: true, own: [], hosts: [], entry: "lan"}; LOG = {key: "", rows: [{kind: "report", report_id: "R-x", reporter: "amy", host: "srv-a", t: ' + (NOW - 5) + ', msg: "R-x · 现象"}], gen: D.generated}; popToggle("rtriage", "R-x", {draft: {status: "accepted"}}); render(false)');
    ok(/<section class="lgblk"[^>]*>(?:(?!<\/section>)[\s\S])*class="pop[ "]/.test(el(adm, "view").innerHTML), "处置浮窗应在它那天的块里（由上面的样式解除包含）");
  });
  t("overview", "问题报告可在记录页逐条查看，现象和多行证据转义，分类徽标、处置回执与管理员弹窗隔离正确", () => {
    const evidence = "<img src=x>\n第二行";
    const rows = [
      {kind: "report", report_id: "R-a", reporter: "amy", report_kind: "bug", host: "srv-a", project: "proj-a",
       t: NOW, occurred: NOW - H, msg: "R-a · reporter：<script>", detail: evidence,
       triage: {status: "accepted", issue: 379, note: "已采纳 <b>ok</b>", by: "boss", t: NOW - 30}},
      {kind: "report", report_id: "R-b", reporter: "amy", host: "srv-a", project: "proj-a",
       t: NOW - 1, occurred: NOW - H, msg: "R-b · reporter：<script>", detail: evidence},
      {kind: "report", report_id: "R-c", reporter: "amy", report_kind: "idea", project: "proj-a",
       t: NOW - 2, msg: "R-c · reporter：改进建议", detail: "建议内容",
       triage: {status: "need_info", note: "请补充日志", by: "boss", t: NOW - 10}},
      {kind: "report", report_id: "R-d", reporter: "amy", project: "proj-a", t: NOW - 3, msg: "R-d · reporter：已上线的修复",
       triage: {status: "deployed", issue: 380, note: "修复已随部署上线", by: "boss", t: NOW - 5}},
      {kind: "report", report_id: "R-e", reporter: "amy", project: "proj-a", t: NOW - 4, msg: "R-e · reporter：合并待上线",
       triage: {status: "fixed", issue: 381, by: "boss", t: NOW - 6}},
      {kind: "report", report_id: "R-f", reporter: "amy", project: "proj-a", t: NOW - 5, msg: "R-f · reporter：上线前的旧报告",
       triage: {status: "closed", by: "boss", t: NOW - 7}},
    ];
    // 管理员视角：可见分类徽标、回执状态、单号、转义后说明、待处理，以及「处置 / 改处置」按钮与弹窗
    const adm = ovCtx(OV, rows);
    run(adm, 'ME = {name: "boss", admin: true, write: true, ops: true, own: [], hosts: [], entry: "lan"}');
    const out = page(adm, "#/log?cat=report");
    has(out, "问题报告");
    has(out, "R-a · reporter：&lt;script&gt;");
    has(out, "R-b · reporter：&lt;script&gt;");
    has(out, "发生于 ");
    has(out, "&lt;img src=x&gt;\n第二行");
    ok(!out.includes(evidence), "证据必须转义");
    has(out, ">故障</span>", "bug 分类徽标");
    has(out, ">建议</span>", "idea 分类徽标");
    has(out, ">已采纳</span>", "accepted 回执徽标");
    has(out, "#379", "关联公开单号");
    has(out, "已采纳 &lt;b&gt;ok&lt;/b&gt;", "处置说明必须转义");
    ok(!out.includes("<b>ok</b>"), "处置说明未转义");
    has(out, ">待处理</span>", "历史无处置记录显示待处理");
    has(out, ">待补充</span>", "need_info 回执徽标");
    has(out, 'data-rtriage="open" data-rid="R-a">改处置</button>', "已处置显示改处置");
    has(out, 'data-rtriage="open" data-rid="R-b">处置</button>', "未处置显示处置");
    // 生命周期各状态（#657）：文字来自后端注入的唯一定义
    has(out, ">已部署</span>", "deployed 回执徽标");
    has(out, ">已修复</span>", "fixed 回执徽标");
    has(out, ">已完成</span>", "closed 回执徽标");
    has(out, "#380", "已部署的关联单号");
    run(adm, 'reportTriageAct("open", "R-a")');
    const popHtml = el(adm, "view").innerHTML;
    has(popHtml, "处置回执 · R-a", "管理员可打开处置弹窗");
    has(popHtml, 'data-rtriage="save" data-rid="R-a"', "弹窗含保存按钮");
    const optOrder = [...popHtml.matchAll(/<option value="([a-z_]+)"/g)].map(m => m[1]).join(",");
    ok(optOrder === "accepted,fixed,deployed,closed,duplicate,out_of_scope,wontfix,need_info", "下拉按生命周期列全部 8 种：" + optOrder);
    has(popHtml, "已修复、已部署随合并与部署自动推进", "弹窗说明自动推进的两种");
    // 全部记录中 report_triage 审计行与同 report_id 的原报告相邻时，不得合并为同一行导致分类/回执/改处置按钮丢失
    const mixed = [
      {kind: "report_triage", report_id: "R-a", reporter: "amy", status: "accepted", issue: 379, by: "boss",
       t: NOW + 10, msg: "R-a · boss 标为已采纳（#379）"},
      rows[0],
    ];
    const admAll = ovCtx(OV, mixed);
    run(admAll, 'ME = {name: "boss", admin: true, write: true, ops: true, own: [], hosts: [], entry: "lan"}');
    const allOut = page(admAll, "#/log");
    has(allOut, "R-a · boss 标为已采纳（#379）", "审计行照常显示");
    has(allOut, ">故障</span>", "原报告分类徽标未因相邻审计行被合并丢失");
    has(allOut, 'data-rtriage="open" data-rid="R-a">改处置</button>', "原报告改处置入口未因相邻审计行被合并丢失");
    // 普通用户视角：可见自己的报告分类与处置回执，但绝无「处置 / 改处置」入口
    const usr = ovCtx(OV, rows);
    run(usr, 'ME = {name: "amy", admin: false, write: true, ops: false, own: ["proj-a"], hosts: ["srv-a"], entry: "lan"}');
    const uout = page(usr, "#/log?cat=report");
    has(uout, ">故障</span>", "普通用户可见分类徽标");
    has(uout, ">已采纳</span>", "普通用户可见处置回执");
    has(uout, "#379", "普通用户可见关联单号");
    has(uout, ">待处理</span>", "普通用户可见待处理");
    ok(!uout.includes("data-rtriage="), "普通用户不得出现处置按钮");
  });
  t("overview", "#812 记录页独立「推送」分类色标、中文类别 tag 徽标、筛选栏与角色可见性", () => {
    const nRows = [
      {t: NOW - 10, kind: "notify", category: "host_lease", channel: "bark", result: "sent", sent: true, suppressed: false, code: "ok",
       to: "boss", title: "srv-a 掉线", msg: "主机掉线与租期推送已发送（boss）", detail: "10:12 起连不上"},
      {t: NOW - 20, kind: "notify", category: "host_lease", channel: "ntfy", result: "suppressed", sent: false, suppressed: true, code: "muted",
       reason: "已关闭「主机掉线与租期」推送类别", to: "amy", title: "srv-a 掉线", msg: "静音跳过", detail: "10:12 起连不上"},
      {t: NOW - 30, kind: "session_notify", category: "session_action", channel: "ntfy", result: "suppressed", sent: false, suppressed: true, code: "cooldown",
       reason: "每项目 10 分钟最多 1 条", project: "proj-a", by: "amy", to: "amy", title: "需人工确认", msg: "限流拦截", detail: "等待拍板"},
      {t: NOW - 40, kind: "notify", category: "project_alert", channel: "bark", result: "failed", sent: false, suppressed: false, code: "send_failed",
       error: "HTTP 502", to: "bob", title: "磁盘不足", msg: "发送失败", detail: "剩余 8 GiB"},
      {t: NOW - 50, kind: "notify", category: "test", channel: "ntfy", result: "sent", sent: true, suppressed: false, code: "ok",
       to: "amy", title: "labmon 试推", msg: "试推已发送", detail: "手机推送已连通"},
    ];
    const admSnap = {...clone(OV), accounts: [{name: "boss", person: "boss"}, {name: "amy", person: "OWNER"}, {name: "bob", person: "PERSON3"}]};
    const adm = ovCtx(admSnap, nRows);
    run(adm, 'ME = {name: "boss", admin: true, write: true, ops: true, own: [], hosts: [], entry: "lan"}');
    const aout = page(adm, "#/log?cat=notify");
    clean(aout, "#812 管理员推送记录页");
    has(aout, 'data-lg="to"', "管理员见成员筛选");
    has(aout, 'data-lg="ncat"', "见推送类别筛选");
    has(aout, 'data-lg="nres"', "见推送状态筛选");
    has(aout, "主机掉线与租期", "见中文类别 tag 徽标");
    has(aout, "实验会话请求操作", "见会话类别 tag 徽标");
    has(aout, "测试推送", "见测试推送类别 tag 徽标");
    has(aout, "rr ok", "成功行着色 ok");
    has(aout, "rr warn", "静音/限流行着色 warn");
    has(aout, "rr bad", "失败行着色 bad");
    has(aout, "静音跳过", "区分静音跳过状态名");
    has(aout, "限流拦截", "区分限流拦截状态名");
    has(aout, 'data-rto="amy"', "管理员见目标成员快捷筛选小签");
    has(aout, "Bark", "见 Bark 通道");
    has(aout, "ntfy", "见 ntfy 通道");
    has(aout, "HTTP 502", "见失败原因");
    ok(!aout.includes("×2"), "相邻推送行不得被 recGroup 折叠合并");
    // 普通用户视角：无「全部成员」下拉、无 data-rto 目标成员小签，保留类别与状态筛选
    const usr = ovCtx(clone(OV), nRows.filter(r => r.to === "amy"));
    run(usr, 'ME = {name: "amy", admin: false, write: true, ops: false, own: ["proj-a"], hosts: ["srv-a"], entry: "lan"}');
    const uout = page(usr, "#/log?cat=notify");
    clean(uout, "#812 普通用户推送记录页");
    ok(!uout.includes('data-lg="to"'), "普通用户不应出现成员筛选下拉");
    ok(!uout.includes("data-rto="), "普通用户不应出现他人成员小签");
    has(uout, 'data-lg="ncat"', "普通用户保留推送类别筛选");
    has(uout, 'data-lg="nres"', "普通用户保留状态筛选");
    has(uout, "实验会话请求操作", "普通用户见类别徽标");
    // 回归（#812 Codex P2）：同秒、同标题、不同正文的两条推送（无论带 nid 还是历史无 nid）rowKey 必须互异且不因 logLoad 去重丢失
    const sameSec = [
      {t: NOW - 15, kind: "notify", category: "project_alert", channel: "ntfy", result: "sent", sent: true, code: "ok",
       to: "amy", title: "实验项目", msg: "项目异常与告警推送已发送（amy）：实验项目", detail: "任务 A 失败"},
      {t: NOW - 15, kind: "notify", category: "project_alert", channel: "ntfy", result: "sent", sent: true, code: "ok",
       to: "amy", title: "实验项目", msg: "项目异常与告警推送已发送（amy）：实验项目", detail: "任务 B 磁盘不足"},
      {t: NOW - 15, kind: "notify", nid: "n1", category: "project_alert", channel: "ntfy", result: "sent", sent: true, code: "ok",
       to: "amy", title: "实验项目", msg: "项目异常与告警推送已发送（amy）：实验项目", detail: "完全同文第 1 条"},
      {t: NOW - 15, kind: "notify", nid: "n2", category: "project_alert", channel: "ntfy", result: "sent", sent: true, code: "ok",
       to: "amy", title: "实验项目", msg: "项目异常与告警推送已发送（amy）：实验项目", detail: "完全同文第 1 条"},
    ];
    const dedupCtx = ovCtx(clone(OV), sameSec);
    run(dedupCtx, 'ME = {name: "amy", admin: false, write: true, ops: false, own: ["proj-a"], hosts: ["srv-a"], entry: "lan"}');
    const keys = sameSec.map((_, i) => run(dedupCtx, `rowKey(${JSON.stringify(sameSec[i])})`));
    ok(new Set(keys).size === 4, "同秒同标题不同正文或不同 nid 的 4 条推送必须生成 4 个唯一 rowKey：" + JSON.stringify(keys));
    const dout = page(dedupCtx, "#/log?cat=notify");
    has(dout, "任务 A 失败", "同秒同标题第 1 条保留");
    has(dout, "任务 B 磁盘不足", "同秒同标题第 2 条保留");
  });
  t("overview", "刷新不冲掉输入：焦点在输入框或正文里选着字时定时刷新只记 PENDING", () => {
    O.location.hash = "#/"; run(O, "render(true)");
    run(O, 'document.activeElement = {closest: s => s.includes("input") ? {} : null}; PENDING = false; render(false)');
    ok(run(O, "PENDING") === true && run(O, "selecting()") === true, "输入框里没有挡住重画");
    run(O, "document.activeElement = document.body; render(false)"); ok(run(O, "PENDING") === false);
    run(O, 'SEL_T = Date.now(); getSelection = () => ({isCollapsed: false, anchorNode: {}}); document.getElementById("main").contains = () => true; render(false)');
    ok(run(O, "PENDING") === true, "选着字没有挡住重画");
    // #66：选区放着超过 SEL_HOLD（复制完告警不取消选区）照常重画；勾选框、开关点过以后焦点留在上面不算正在操作
    run(O, "SEL_T = Date.now() - SEL_HOLD - 1; render(false)"); ok(run(O, "PENDING") === false, "选区放久了仍挡着重画，告警一直挂着（#66）");
    run(O, 'getSelection = () => ({isCollapsed: true, anchorNode: null}); document.getElementById("main").contains = () => false; render(false)');
    ok(run(O, "PENDING") === false);
    for (const ty of ["checkbox", "radio", "button"]) {
      run(O, `document.activeElement = {closest: s => s.includes("input") ? {type: "${ty}"} : null}; render(false)`);
      ok(run(O, "PENDING") === false, `焦点在 ${ty} 上挡住了重画（#66）`);
    }
    for (const ty of ["text", "number", "search", "select-one"]) {
      run(O, `document.activeElement = {closest: s => s.includes("input") ? {type: "${ty}"} : null}; render(false)`);
      ok(run(O, "PENDING") === true, `焦点在 ${ty} 上没挡住重画`);
    }
    run(O, "document.activeElement = document.body; render(false)");
  });
  t("overview", "嵌着项目页时更新时间、动作和反馈分开", () => {
    O.FR = {dataset: {p: "proj-a"}, hidden: false, contentWindow: {embedState: () => ({now: NOW - 3, offline: null, cached: true}), drawTimeline() {}}};
    run(O, 'document.querySelectorAll = s => s.includes("iframe") ? [FR] : []');
    O.location.hash = "#/p/proj-a"; run(O, "render(true)"); run(O, "render(false)");
    const top = el(O, "top").innerHTML;
    has(top, "Alpha 实验");
    has(top, `<span class="dsk">${run(O, `tsMD(${NOW - 3})`)} </span>${run(O, `tsHM(${NOW - 3})`)}<span class="dsk"> 更新</span>`, "取嵌着的页面的时刻并与其它顶栏一致");
    ok(!top.includes("project-update"), "更新时间不应再用独占一行的 project-update");
    ok(!top.includes("刚采过"));
    const actions = html => html.match(/<div class="project-actions">([\s\S]*?)<\/div>/)?.[1];
    O.FR.contentWindow.embedState = () => ({now: NOW, offline: "ECONNREFUSED", busy: true}); run(O, "render(true)");
    const fail = el(O, "top").innerHTML;
    has(fail, ">ECONNREFUSED</span>");
    ok(actions(top) === actions(fail)?.replace("disabled", ""), "反馈挤进动作区或更改了按钮文字");
    O.FR.contentWindow.embedState = () => ({now: NOW, offline: null, busy: true}); run(O, "render(true)");
    has(el(O, "top").innerHTML, 'role="status"><span class="sm mut">采集中…');
    run(O, "document.querySelectorAll = () => []");
  });
  /* ---------- 工作台：恶意字符串 ---------- */
  t("escape", "恶意快照：各路由与记录卡都转义", () => {
    const E = ovCtx(OVE, RRE);
    for (const r of ROUTES) { const h = page(E, r); ok(!raw(h), r + " 没转义"); }
    for (const tab of TABS) { E.RTAB = tab; for (const r of ["#/", "#/host/srv-a", "#/host/srv-b"]) ok(!raw(page(E, r)), `${r} ${tab} 没转义`); }
    E.RTAB = "done";
    for (const [r, what] of [["#/", "总览"], ["#/host/srv-a", "主机页"], ["#/hosts/scm", "组内"], ["#/disk", "共享盘"], ["#/hosts/scm/srv/srv-d", "服务器抽屉"], ["#/hosts/scm/srv/srv-a", "自用主机抽屉"], ["#/people/NEWBIE", "人员抽屉"], ["#/log", "记录页"], ["#/hosts/scm/auto", "保活守护"], ["#/hosts/scm/renew", "批量续租抽屉"]])
      has(page(E, r), BADESC, what + " 没把恶意串转义后写出来：");
    E.RTAB = "log"; has(page(E, "#/host/srv-a"), BADESC, "worker 日志");
    E.RTAB = "ovr"; has(page(E, "#/host/srv-a"), "proj-b", "临时指令");
    run(E, 'ST.get = (k, d) => k === "open" ? d : k === "cardOpen" ? {} : d; OPEN.add(jobKey({h: D.hosts[0], ...D.hosts[0].status.running[0]}))');
    const h = page(E, "#/host/srv-a"); has(h, `<pre class="tail">行${BADESC}`, "展开的日志末尾"); ok(!raw(h));
    ok(!raw(run(E, "schedCard()")) && run(E, "schedCard()").includes(BADESC));
    ok(!raw(run(E, "diskOwner('人' + BAD)".replace("BAD", JSON.stringify(BAD)))), "diskOwner");
    const tl = run(E, 'TLH = {hs: D.hosts, showHost: true}; drawTimeline(); document.getElementById("tlbox").innerHTML'); ok(!raw(tl), "时间线");
    const w = run(E, `(() => { const h = D.hosts[0]; const ws = h.status.waiting.map(w => ({...w, h})); return waitingTable(ws, true); })()`); ok(!raw(w), "等待表"); has(w, "因" + BADESC, "排位提示里的原因");
    // 本地盘的路径（#149）：主机页选项卡、抽屉、续租与关机的确认、借用归还的确认（上面把 ST.get 换了，记录卡收着：另起一份）
    const E2 = ovCtx(OVE, RRE); E2.RTAB = "lw"; has(page(E2, "#/host/srv-a"), "/<wbr>root/<wbr>" + BADESC.replaceAll("/", "/<wbr>"), "本地盘选项卡");
    has(page(E2, "#/hosts/scm/srv/srv-d"), "/<wbr>root/<wbr>" + BADESC.replaceAll("/", "/<wbr>") + "（本层）", "抽屉的本地盘");
    for (const [js, what] of [['POP = {k: "renew", id: "srv-d", ack: false}; renewAsk(srvById("srv-d"))', "续租确认"], ['POP = {k: "off", id: "srv-d", ack: false}; offAsk(srvById("srv-d"))', "关机确认"],
      ['POP = {k: "bret", id: "srv-b"}; borrowBtns(srvById("srv-b"))', "归还确认"], ['POP = {k: "renew", id: "srv-a", ack: false}; renewAsk(srvById("srv-a"))', "自用主机续租确认"]]) {
      const h = run(E2, js); ok(!raw(h), what + " 没转义"); has(h, BADESC, what + " 没写出路径：");
    }
  });

  /* ---------- 工作台：字段大量缺省 ---------- */
  let S;
  t("sparse", "缺省快照装得起来", () => { S = ovCtx(OVS, RR); has(el(S, "view").innerHTML, "运行 / 等待"); });
  for (const r of ["#/", "#/host/srv-c", "#/host/srv-old", "#/host/srv-lan", "#/host/srv-bad", "#/host/srv-slow", "#/log"])
    t("sparse", `路由 ${r} 渲染不报错、不漏 NaN/undefined`, () => clean(page(S, r), r));
  t("sparse", "总览：不在内网、组内与共享盘读不了的错误都写出来；没有调度卡", () => {
    const h = page(S, "#/"); has(h, "组内服务器数据读不了：boom"); has(h, "共享盘数据读不了：boom"); has(h, "没有排队的任务"); ok(!h.includes("按份额轮流"));
    has(h, "暂时没实验"); has(h, "到期");
  });
  // overview.collect 读不了组内数据时给的兜底是 {error, servers: [], mine: []}：hostsScmTab 只写原因，抽屉不开（以前取 F.share.vram 报错、写 NaN）
  t("sparse", "平台服务器页在 fleet 兜底（只有 error）时渲染：写出原因，共享盘照看，抽屉不开", () => {
    for (const r of ["#/hosts/scm", "#/people", "#/disk", "#/hosts/scm/srv/x", "#/people/x", "#/hosts/scm/auto"]) clean(page(S, r), r);
    has(page(S, "#/hosts/scm"), "这一轮平台服务器的数据没读出来"); ok(!run(S, "DKEY"), "兜底时不该开抽屉");
  });
  t("overview", "前端 UI 打磨（#237）：分段按钮组、外部机抽屉重构、窄屏磁盘徽标、算力池标题与告警折叠等 10 项回归", () => {
    // P0-1 & P0-2：推送方式、开通账号角色、外部机平台/密钥分段按钮组；外部机抽屉固定底栏、高级选项默认折叠/非默认展开、独立危险区 popConfirm
    const A = accCtx(OV, ADMIN_ME, "#/me/push"); run(A, "ACC.at.me = 1; ACC.at.users = 1; ACC.users = " + JSON.stringify(USERS));
    run(A, 'accAct("push")');
    const pushH = page(A, "#/me/push");
    has(pushH, 'class="seg form-seg"', "推送方式应改用分段按钮组");
    has(pushH, 'data-pushkind="bark"'); has(pushH, 'data-pushkind="ntfy"');
    ok(!pushH.includes("<select"), "推送配置弹窗不应再包含 select");
    run(A, 'accAct("open-onboard", {n:"OWNER"})');
    const obH = run(A, 'onboardPop("OWNER")');
    has(obH, 'data-pop-seg="ur" data-val="user"'); has(obH, 'data-pop-seg="ur" data-val="admin"');
    ok(!obH.includes('<select class="ain" id="acur"'), "开通账号角色不应再是 select");
    // 外部主机新增抽屉：默认高级选项折叠、固定底栏、无 <select>、无英文 managed/system 选项
    const extNew = page(A, "#/ext/new");
    has(extNew, '<footer class="dft">', "外部机抽屉主操作应固定在底部 dft");
    has(extNew, 'class="aform ext-grid"', "外部机抽屉应使用 2 列栅格");
    has(extNew, '<details class="dfold" data-extadv>', "默认参数时高级选项应折叠");
    has(extNew, 'data-extseg="platform_kind"');
    ok(!extNew.includes("<select"), "外部机抽屉不应再包含 select");
    // 切到外部服务器（SSH）模式后展示 SSH 密钥分段且无英文 managed/system 选项
    run(A, 'extSegAct("ai_group", "server")');
    const extSrv = el(A, "drwp").innerHTML;
    has(extSrv, 'data-extseg="ssh_key"');
    ok(!extSrv.includes("（managed"), "SSH 密钥选项应去掉英文词");
    // 触发 /mnt/c 时高级选项自动展开
    run(A, 'EXT.form.data_root = "/mnt/c/work"; render(false)');
    has(el(A, "drwp").innerHTML, '<details class="dfold" data-extadv open>', "触发 9p 警告时高级选项应自动展开");
    // 编辑态抽屉：独立危险区 .card.dz + popConfirm 删除
    const S = JSON.parse(JSON.stringify(OV));
    const ext = JSON.parse(JSON.stringify(OV.hosts[0]));
    Object.assign(ext, {id: "ext-4090", label: "ext-4090", standalone: true, platform: null, platform_kind: "other", owner: "admin",
      work_disk: {root: "/home/u/work", total: 500 * 2 ** 30, free: 8 * 2 ** 30, work_b: 120 * 2 ** 30, warn_gb: 20, stop_gb: 10, low: true,
        disk_gate: {on: true, why: "剩余不足"}, dirs: [], projects: {}, reclaimable: [{u: "projects/old"}]}});
    ext.caps = {...OV.hosts[0].caps, home: ["local", "ext-4090"], disk_scan: "work", claim: false, platform_ops: "none", keepalive: "none", pool: null};
    ext.status.disk_gate = ext.work_disk.disk_gate;
    S.hosts.push(ext);
    const C = accCtx(S, ADMIN_ME, "#/ext/ext-4090"); run(C, "ACC.at.me = 1");
    const extEd = page(C, "#/ext/ext-4090");
    has(extEd, '<section class="card dz">', "编辑态外部机抽屉应有独立危险区");
    run(C, 'extAct("delask")');
    has(el(C, "drwp").innerHTML, 'data-ext="delgo"', "点击删除应弹出 popConfirm 确认删除");
    // P1-5 / #396：本地工作盘徽标在 .v 中（不被窄屏隐藏），workDiskBlock 移除冗余 CLI 复制框、保留 GUI 预览清理缓存按钮
    const hp = page(C, "#/host/ext-4090");
    const wdb = run(C, '(() => { const h = D.hosts.find(x => x.id === "ext-4090"); return workDiskBlock(h.work_disk, h); })()');
    ok(!wdb.includes("labmon worker clean"), "workDiskBlock 不应再展示 labmon worker clean 复制框");
    has(wdb, "预览清理缓存", "workDiskBlock 应保留右侧 GUI 预览清理缓存按钮");
    const wdRes = run(C, 'resCard(D.hosts.find(x => x.id === "ext-4090"))');
    has(wdRes, '<span class="badge b-bad">已暂停放新任务</span></span><div class="spk"><span class="sm mut">仅这一台</span></div>', "本地工作盘告警徽标应位于 .v 数值列而非隐藏的 .spk");
    // P1-6 / #789：总览算力池并入「主机概况」顶部一行水位条；池页写共享队列的统计（#671 PR4a：池只用共享队列）
    const SP = JSON.parse(JSON.stringify(OV));
    SP.pool = {pools: [{id: "p1", label: "共有池", host_id: "pool:p1", exclusive: true, online: 1, total: 1, free_gpus: 1, gpus: 2, running: 1, queued: 0,
      queue: {lists: 1, claims: {}, backlog: 2}, members: ["*"], hosts: []}]};
    const CP = ovCtx(SP, RR);
    const homeP = page(CP, "#/");
    has(homeP, 'class="hpool-strip"', "总览算力池应以一行水位条并入主机概况");
    has(homeP, "空 <b>1</b>/2 卡", "总览算力池水位条应展示空闲/总卡数");
    has(homeP, "积压 <b>2</b> 行", "总览算力池水位条应展示积压行数");
    has(homeP, 'href="#/pool">算力池详情 →</a>', "总览算力池水位条应附详情入口");
    ok(!homeP.includes("未落机") && !homeP.includes("窃取") && !/class="hpool-strip"[\s\S]*?(?:落机|窃取)/.test(homeP), "总览算力池不该再写落机、窃取");
    const poolP = page(CP, "#/pool");
    has(poolP, "共享清单 1 条；积压 2 行", "池页写共享队列统计");
    // P1-8（已由 #357 项目抽屉「可用算力」取代）：项目抽屉上半区「可用算力」包含模式切换与借用机只读区
    const CA = accCtx(JSON.parse(JSON.stringify(OV)), ADMIN_ME, "#/p/proj-b/manage");
    const dCs = drw(CA, "#/p/proj-b/manage");
    has(dCs, '<div class="cs-box" id="csbox-proj-b">', "项目抽屉应包含可用算力配置区");
    has(dCs, "自动关联的借用主机（只读）", "项目抽屉应包含借用机只读展示区");
    // P2-10 / #789：总览告警宽屏默认前 5 条折叠（窄屏前 3 条）、可展开；storage.js 归属 select 补紧凑样式；project.js 归属表单包入 .aform
    const SAL = JSON.parse(JSON.stringify(OV));
    SAL.projects[0].alert_msgs = ["告警1", "告警2", "告警3", "告警4", "告警5", "告警6", "告警7"];
    const CAL = ovCtx(SAL, RR);
    const hFold = page(CAL, "#/");
    has(hFold, 'class="alerts" id="home-alerts"', "默认收起态告警框不应带 al-open");
    has(hFold, 'class="al-it al-more"', "超过 5 条的告警应标记 .al-more 默认收起");
    has(hFold, 'data-alexp aria-expanded="false"');
    run(CAL, "AL_EXP = true; render(false)");
    const hOpen = el(CAL, "view").innerHTML;
    has(hOpen, 'class="alerts al-open" id="home-alerts"', "展开态告警框应带 al-open");
    has(hOpen, 'data-alexp aria-expanded="true"');
    has(hOpen, "收起告警");
    // storage.js select 样式与 project.js 归属表单 .aform
    const dOwn = run(A, 'diskOwner("ME")');
    if (dOwn.includes("data-dkown")) has(dOwn, 'class="ain sm-sel" data-dkown');
    page(A, "#/p/proj-a/manage"); run(A, 'pjAct("owner", "proj-a")');
    has(el(A, "drwp").innerHTML, '<div class="aform acc-pop-form"><label>归属给谁<select class="ain" data-owner', "归属表单应包入 .aform");
    // 总览时间线 GPU/CPU 分车道紧凑密度：单行高 15px、同主机行零间隙
    const OT = ovCtx(clone(OV), RR); page(OT, "#/");
    run(OT, `D.occ["srv-a"].push({p: "proj-a", n: "cpu_job", lane: "CPU", t0: ${NOW - 1800}, t1: ${NOW + 1800}, g: [], st: "run"}); drawTimeline()`);
    const tlH = Number((el(OT, "tlbox").innerHTML.match(/<svg[^>]*height="([^"]+)"/) || [])[1]);
    ok(run(OT, "OCC_CARD_LAY.base") === 15 && tlH > 0 && tlH < 120, `总览时间线应紧凑：base=${run(OT, "OCC_CARD_LAY.base")}, svgH=${tlH}`);
    // 账号表单 data-pop-field 的 change 事件：文本框失焦不触发重绘，radio 仅更新草稿不重绘
    const AT = accCtx(OV, ADMIN_ME, "#/me/tokens"); run(AT, "ACC.at.me = 1");
    page(AT, "#/me/tokens"); run(AT, 'accAct("open-tok")');
    run(AT, "RN = 0; ORIG_R = render; render = (...a) => { RN++; return ORIG_R(...a); }");
    fire(AT, "change", {type: "text", value: "新名称", dataset: {popField: "tokn"}, classList: {contains: () => false}});
    const rText = run(AT, "RN");
    fire(AT, "change", {type: "radio", value: "admin", dataset: {popField: "toks"}, classList: {contains: () => false}});
    const rRadio = run(AT, "RN"), toks = run(AT, "POP.draft.toks");
    run(AT, "render = ORIG_R");
    ok(rText === 0 && rRadio === 0 && toks === "admin", `data-pop-field change 不应重建表单且应更新 radio 草稿：rText=${rText}, rRadio=${rRadio}, toks=${toks}`);
  });
  t("overview", "#257 多主机（8 台+）：总览时间线隐藏空闲卡与按池筛选、主机表按池分组折叠与 >=4 卡紧凑列、侧边栏 >6 台按池二级折叠", () => {
    const S = JSON.parse(JSON.stringify(OV));
    const base = JSON.parse(JSON.stringify(OV.hosts[0]));
    const mkGpu = (i, used) => ({i, uuid: `GPU-${i}`, name: "GPU-X", used, total: 24576, util: used > 1000 ? 60 : 0});
    const mkHost = (id, label, poolId, poolLabel, nGpu, up = true, err = null) => {
      const h = JSON.parse(JSON.stringify(base));
      h.id = id; h.label = label; h.pool_id = poolId || null; h.pool_label = poolLabel || null;
      h.worker_up = up; h.error = err;
      h.status.info.gpus = Array.from({length: nGpu}, (_, i) => mkGpu(i, i === 0 && id === "srv-p1" ? 12000 : 100));
      h.busy = h.status.info.gpus.map(g => ({i: g.i, now: g.util, m10: g.util, h1: g.util, cov: 3600}));
      h.status.running = []; h.status.waiting = []; h.status.external = [];
      return h;
    };
    // 构造 8 台主机：alpha 池 4 台（含 1 台 4 卡主机 srv-p1、1 台有告警的 srv-p4），beta 池 3 台，未入池 1 台
    S.hosts = [
      mkHost("srv-p1", "节点 P1", "alpha", "Alpha 池", 4, true),
      mkHost("srv-p2", "节点 P2", "alpha", "Alpha 池", 2, true),
      mkHost("srv-p3", "节点 P3", "alpha", "Alpha 池", 2, true),
      mkHost("srv-p4", "节点 P4", "alpha", "Alpha 池", 2, false, "ssh timeout"),
      mkHost("srv-b1", "节点 B1", "beta", "Beta 池", 2, true),
      mkHost("srv-b2", "节点 B2", "beta", "Beta 池", 2, true),
      mkHost("srv-b3", "节点 B3", "beta", "Beta 池", 2, true),
      mkHost("srv-u1", "独立节点 U1", null, null, 2, true),
    ];
    // 仅 srv-p1 的卡 0 与 srv-b1 的卡 0 有任务占用，其余 16 张卡在当前窗口空闲（总计 18 张卡 > 12）
    S.occ = {
      "srv-p1": [{p: "proj-a", n: "job_alpha", st: "run", g: [0], t0: NOW - 1800, t1: NOW + 3600}],
      "srv-b1": [{p: "proj-b", n: "job_beta", st: "plan", g: [0], t0: NOW + 600, t1: NOW + 4200}],
    };
    const C = mkCtx(ovSrc, S, {hash: "#/", filename: "overview.js"});
    const homeHtml = el(C, "view").innerHTML;
    clean(homeHtml, "#257 多主机总览");

    // 1. 总览主机概况（#257 + #404 + #415 + #789）：默认高密度紧凑行 .hrows，按算力池分组折叠头（带在线/卡数汇总）+ 4px 水平显存微条；一键切卡片模式复用 .hwall / .hc
    has(homeHtml, 'class="hrows"', "总览默认应渲染紧凑主机列表 .hrows");
    has(homeHtml, 'class="hrow"', "总览默认主机应渲染 .hrow 紧凑行");
    has(homeHtml, 'data-pfold="tbl:alpha"', "alpha 池分组头");
    has(homeHtml, "在线 3/4 台 · 10 卡", "alpha 池汇总");
    has(homeHtml, 'data-pfold="tbl:beta"', "beta 池分组头");
    has(homeHtml, 'class="bar xs hrow-bar"', "总览主机 GPU 行应使用 4px 极细水平显存微条");
    ok(!homeHtml.includes('class="gt'), "总览主机卡片不应再堆叠厚重 gpuTiles 竖柱阵");
    // 一键切换卡片模式，复用唯一 hostCard 墙
    clickOn(C, "[data-hact]", {hact: "host-mode", v: "card"});
    const cardHtml = el(C, "view").innerHTML;
    has(cardHtml, 'class="hwall"', "切到卡片模式应渲染主机卡片墙 .hwall");
    has(cardHtml, 'class="hc"', "切到卡片模式应渲染 .hc 卡片");
    clickOn(C, "[data-hact]", {hact: "host-mode", v: "compact"});
    // 补充 8 卡与无 GPU 形态检查：8 卡紧凑单行卡数+显存+细条，无 GPU 渲染紧凑提示
    const S8 = JSON.parse(JSON.stringify(S));
    S8.hosts = [
      mkHost("srv-8g", "八卡节点", null, null, 8, true),
      mkHost("srv-0g", "纯 CPU 节点", null, null, 0, true),
    ];
    const C8 = mkCtx(ovSrc, S8, {hash: "#/", filename: "overview.js"});
    const h8 = el(C8, "view").innerHTML;
    clean(h8, "#415 8 卡与无 GPU 主机卡片");
    has(h8, "8卡", "8 卡主机应紧凑展示卡数");
    has(h8, 'class="bar xs hrow-bar"', "8 卡主机应使用 4px 水平显存微条");
    has(h8, "无 GPU（仅 CPU）", "无 GPU 主机应显示紧凑无 GPU 提示");
    // 点击折叠 alpha 池
    clickOn(C, "[data-pfold]", {pfold: "tbl:alpha"});
    const foldedHtml = el(C, "view").innerHTML;
    has(foldedHtml, "（已折叠）", "折叠后池头提示");
    ok(!foldedHtml.includes('data-go="#/host-drw/srv-p1"'), "折叠后 alpha 池主机行应隐藏");
    has(foldedHtml, 'data-go="#/host-drw/srv-b1"', "未折叠的 beta 池主机行仍在");
    // 再次点击展开
    clickOn(C, "[data-pfold]", {pfold: "tbl:alpha"});
    has(el(C, "view").innerHTML, 'data-go="#/host-drw/srv-p1"', "再次点击应重新展开");

    // 2. 总览任务时间线：> 12 行默认隐藏空闲卡（16 张空闲卡）+ 按算力池筛选
    const ctl1 = el(C, "tlctl").innerHTML, tl1 = el(C, "tlbox").innerHTML;
    has(ctl1, "已隐藏 16 张空闲卡，点此展开", "默认隐藏空闲卡提示");
    has(ctl1, 'data-tlpool="alpha"', "按池筛选按钮 alpha");
    has(ctl1, 'data-tlpool="beta"', "按池筛选按钮 beta");
    has(tl1, "srv-p1 卡 0", "活跃卡保留");
    has(tl1, "srv-b1 卡 0", "活跃卡保留");
    ok(!tl1.includes("srv-p2 卡 0"), "空闲卡已隐藏");
    // 点击展开空闲卡 -> 18 行全部显示，且高度 > 400 触发双刻度轴
    clickOn(C, "[data-tlidle]", {});
    const ctl2 = el(C, "tlctl").innerHTML, tl2 = el(C, "tlbox").innerHTML;
    has(ctl2, "隐藏空闲卡（16 张）", "展开后切换为隐藏按钮");
    has(tl2, "srv-p2 卡 0", "展开后显示空闲卡");
    // 切回隐藏并按 beta 池筛选（beta 池仅 6 张卡 <= 12，不再触发隐藏空闲卡开关，只显示 beta 主机）
    clickOn(C, "[data-tlidle]", {});
    clickOn(C, "[data-tlpool]", {tlpool: "beta"});
    const tlBeta = el(C, "tlbox").innerHTML;
    has(tlBeta, "srv-b1 卡 0", "beta 池主机保留");
    ok(!tlBeta.includes("srv-p1 卡 0"), "筛选 beta 池后不显示 alpha 主机");

    // 3. 侧边栏（#756）：拆除二级池折叠，全部主机平铺为一级列表（同池相邻在前、池外在后，组间 .nav-sep 分隔），池成员右侧带浅蓝 .nav-pool-tag 胶囊
    const side1 = el(C, "side").innerHTML;
    clean(side1, "#257/#756 侧边栏平级池胶囊");
    ok(!side1.includes('class="npool') && !side1.includes('data-pfold="side:'), "侧边栏不得再有二级池折叠 .npool / data-pfold=side");
    has(side1, 'class="nav-sep"', "多组主机间应有 1px 轻分隔线 .nav-sep");
    has(side1, 'class="badge b-pool tag-sm nav-pool-tag"', "池成员右侧应有浅蓝池胶囊");
    has(side1, ">Alpha 池</span>", "多池时侧栏胶囊应显示池名 Alpha 池");
    has(side1, ">Beta 池</span>", "多池时侧栏胶囊应显示池名 Beta 池");
    has(side1, 'href="#/host-drw/srv-u1"', "未入池主机直接列出且默认打开主机抽屉");
    ok(side1.indexOf('href="#/host-drw/srv-p1"') < side1.indexOf('href="#/host-drw/srv-u1"'), "同池主机应排在池外主机之前");
    // 仅 1 个算力池时，侧栏池胶囊克制显示「池」，悬停提示完整所属算力池名
    const S1Pool = JSON.parse(JSON.stringify(S));
    S1Pool.hosts = S1Pool.hosts.filter(h => h.pool_id !== "beta");
    const C1Pool = mkCtx(ovSrc, S1Pool, {hash: "#/", filename: "overview.js"});
    const side1Pool = el(C1Pool, "side").innerHTML;
    clean(side1Pool, "#756 单池侧栏胶囊");
    has(side1Pool, ">池</span>", "仅 1 个算力池时侧栏池胶囊应显示「池」");
    has(tips(side1Pool), "所属算力池：Alpha 池", "单池侧栏胶囊悬停应显示完整池名");
    // 无任何主机含 lease_end 时，总览隐藏「最早到期的租期」KPI 卡，网格从 k5 切为 k4
    const SNoLease = JSON.parse(JSON.stringify(S));
    for (const h of SNoLease.hosts) delete h.lease_end;
    const CNoLease = mkCtx(ovSrc, SNoLease, {hash: "#/", filename: "overview.js"});
    const hNoLease = el(CNoLease, "view").innerHTML;
    clean(hNoLease, "#756 无租期主机 4 列 KPI");
    has(hNoLease, 'class="kpis k4"', "无租期主机时 KPI 应切为 k4");
    ok(!hNoLease.includes("最早到期的租期"), "无租期主机时不应显示「最早到期的租期」KPI 卡");

    // 4. 恶意池名转义
    const SE = JSON.parse(JSON.stringify(S));
    SE.hosts[0].pool_label = "池" + BAD;
    const CE = mkCtx(ovSrc, SE, {hash: "#/", filename: "overview.js"});
    clean(el(CE, "view").innerHTML, "#257 恶意池名总览");
    clean(el(CE, "side").innerHTML, "#257 恶意池名侧栏");
    clean(el(CE, "tlctl").innerHTML, "#257 恶意池名时间线筛选");
  });
  t("overview", "#367 全站分段条定宽 .bar-fill（无 gap/无 0% 细线/多段无溢出）与主机页实测条/记账竖标分离", () => {
    // 1. 唯一实现与 CSS 规范：segBar 在 common.js 只定义一次；.bar 与 .meter 去掉 gap: 2px，使用 .bar-fill 定宽 + inset 1px 分隔
    const ovDefs = defs(ovSrc, "segBar"), pgDefs = defs(pgSrc, "segBar");
    ok(ovDefs.length === 1 && pgDefs.length === 1 && ovDefs[0] === pgDefs[0], "segBar 应只在 common.js 定义一次并内联进两页");
    ok(!/\.bar\s*\{[^}]*gap:\s*2px/.test(ovHtml), "overview.html .bar 不应再有 gap: 2px");
    ok(!/\.meter\s*\{[^}]*gap:\s*2px/.test(pgHtml), "page.html .meter 不应再有 gap: 2px");
    has(ovHtml, ".bar-fill {", "overview.html 应定义 .bar-fill");
    has(ovHtml, ".bar > b.acct-mark", "overview.html 应定义记账竖标 .bar > b.acct-mark");
    has(pgHtml, ".meter .bar-fill", "page.html 应定义 .meter .bar-fill");

    // 2. segBar 单元契约：过滤 w <= 0 与非有限值、0% 不渲染 .bar-fill / <i>、总宽严格等于 Math.min(100, sumW)%、35 段总宽封顶不溢出
    const emptyBar = run(O, `segBar([{w: 0, bg: "red"}, {w: -5, bg: "blue"}, {w: NaN, bg: "green"}], {cls: "bar thin"})`);
    ok(!emptyBar.includes("bar-fill") && !emptyBar.includes("<i"), "全空/0% 段不应渲染 .bar-fill 或 <i>");
    const exactBar = run(O, `segBar([{w: 12.5, bg: "#111"}, {w: 0, bg: "#222"}, {w: 25.5, bg: "#333"}], {cls: "bar big"})`);
    has(exactBar, '<span class="bar-fill" style="width:38%">', "总宽应严格等于有效段之和 38%");
    has(exactBar, "flex:12.5 1 0", "子段应按 flex 权重分配而非 width:%");
    has(exactBar, "flex:25.5 1 0", "有效第二段应按 flex 权重分配");
    has(exactBar, "background-color:#111", "子段应只设 background-color，避免 background 简写覆盖 .ovr/.hatch/.resv 条纹背景图");
    ok(!exactBar.includes(";background:"), "子段不应使用 background 简写覆盖 background-image");
    ok((exactBar.match(/<i\b/g) || []).length === 2, "0% 空段应被过滤");
    const manyBar = run(O, `segBar(Array.from({length: 35}, (_, i) => ({w: 1, bg: "#444"})), {cls: "bar big"})`);
    has(manyBar, '<span class="bar-fill" style="width:35%">', "35 段各 1% 的总宽应严格为 35%，不因 gap/min-width 撑宽");
    const capBar = run(O, `segBar([{w: 70, bg: "#111"}, {w: 60, bg: "#222"}], {cls: "bar big"})`);
    has(capBar, '<span class="bar-fill" style="width:100%">', "段宽之和超过 100% 时 .bar-fill 总宽应封顶 100%");

    // 3. 主机页实测条与记账预留分离（方案 A）：
    // 构造合成快照：
    //   - GPU 0：48 GiB，两项目同名任务（alpha/run1 实测 10 GiB、记账 26 GiB；beta/run1 实测 2 GiB、记账 2 GiB）+ 外部 0.5 GiB；
    //     总实测 12.5 GiB（26.04%），记账 28.5 GiB（59.375%）
    //   - 内存：100 GiB，任务实测 15 GiB、记账 35 GiB（预留 20 GiB）；先测大页缓存场景（anon=20, used=50 → acctRam=40 <= used=50，不应画 acct-mark）；
    //     再测低页缓存场景（anon=25, used=30 → acctRam=45 > used=30，应在 45% 画 acct-mark）
    //   - CPU：16 核，任务实测 2 核、记账 6 核（预留 4 核），cpu_used=2 核（其他进程 0 核应过滤），记账位置 6/16=37.5%
    const OV367 = structuredClone(OV);
    const h = OV367.hosts.find(x => x.id === "srv-a");
    h.status.info.gpus = [{i: 0, uuid: "GPU-367-0", name: "RTX 4090", used: 12800, total: 49152, util: 50}];
    h.status.gpu_procs = [
      {hpid: 9001, pid: 1001, mb: 10240, uuid: "GPU-367-0", comm: "python", owner: "job", project: "alpha", job: "same_name"},
      {hpid: 9002, pid: 1002, mb: 2048, uuid: "GPU-367-0", comm: "python", owner: "job", project: "beta", job: "same_name"},
    ];
    h.status.running = [
      {project: "alpha", name: "same_name", root: "/r/a", queue: "q", src: "worker", t0: NOW - 120, pid: 1001, gpus: ["GPU-367-0"],
        use: {vram: 10240, vram_peak: 10240, ram: 15, ram_peak: 15, cores: 2.0, nproc: 1},
        acct: {vram: 26624, ram: 35, cpu: 6.0}, est: {vram: 26, ram: 35, cpus: 6, src: "历史峰值", ram_src: "历史峰值", cpu_src: "清单提示"}},
      {project: "beta", name: "same_name", root: "/r/b", queue: "q", src: "worker", t0: NOW - 120, pid: 1002, gpus: ["GPU-367-0"],
        use: {vram: 2048, vram_peak: 2048, ram: 0, ram_peak: 0, cores: 0, nproc: 1},
        acct: {vram: 2048, ram: 0, cpu: 0}, est: null},
    ];
    h.status.external = [];
    h.status.info.mem = {used: 50, anon: 20, limit: 100, src: "cgroup"};
    h.status.info.cpu_used = 2.0;
    h.status.info.cpu_quota = 16;
    h.status.storage = {local: {}};
    const O367 = ovCtx(OV367, RR);
    const hh = page(O367, "#/host/srv-a");
    clean(hh, "#367 host page high cache");

    // 资源卡图例更新：用竖标标记账位置，不再写「淡色：记账预留、单格临时」
    has(hh, "竖标：记账位置（含预留）", "主机页图例应改为说明记账竖标");
    ok(!hh.includes("淡色：记账预留"), "主机页图例不应再写淡色记账预留");

    // GPU 行：无 resv 淡色段；alpha 只算 10 GiB、beta 只算 2 GiB（项目名校验生效，不串算）；存在 acct-mark 在 59.375%
    const gpuRes = run(O367, `gpuSegs(D.hosts.find(x => x.id === "srv-a"), D.hosts.find(x => x.id === "srv-a").status.info.gpus[0])`);
    ok(!gpuRes.segs.some(s => s.cls === "resv"), "GPU 实测条不应串联 resv 记账预留段");
    const gpuSum = gpuRes.segs.reduce((a, s) => a + s.w, 0);
    ok(Math.abs(gpuSum - 100 * 12800 / 49152) < 0.05, `GPU 实测段总宽应精确等于实际占用占比，实际 ${gpuSum}`);
    has(gpuRes.mark, 'class="acct-mark"', "GPU 存在记账预留时应渲染 acct-mark 竖标");
    has(gpuRes.mark, `left:${100 * (12800 + 16384) / 49152}%`, "GPU 记账竖标应定位在 (used + resv) / total");
    has(gpuRes.mark, "same_name：记账还没占上的", "GPU 记账竖标悬停应含任务预留明细");

    // 内存行（大页缓存 anon=20, used=50, resv=20 → 放行口径 40 <= 实际 50）：不叠加页缓存，且 acctPct <= sumW 不画 acct-mark
    const memHigh = run(O367, `memSegs(D.hosts.find(x => x.id === "srv-a"))`);
    ok(!memHigh.segs.some(s => s.cls === "resv"), "内存实测条不应串联 resv 记账预留段");
    const memHighSum = memHigh.segs.reduce((a, s) => a + s.w, 0);
    ok(Math.abs(memHighSum - 50) < 0.05, `内存实测段总宽应精确等于 used/limit=50%，实际 ${memHighSum}`);
    ok(memHigh.mark === "", "内存放行口径 (anon+resv=40) 未超过实际 used(50) 时不应画 acct-mark");

    // 内存行（低页缓存 anon=25, used=30, resv=20 → 放行口径 45 > 实际 30）：在 45% 画 acct-mark（绝不是 used+resv=50%）
    run(O367, `D.hosts.find(x => x.id === "srv-a").status.info.mem = {used: 30, anon: 25, limit: 100, src: "cgroup"};`);
    const memLow = run(O367, `memSegs(D.hosts.find(x => x.id === "srv-a"))`);
    has(memLow.mark, 'class="acct-mark" style="left:45%"', "内存记账竖标应按放行口径 anon+resv=45% 定位（不叠加页缓存）");
    has(memLow.mark, "不含页缓存", "内存记账竖标提示应说明不含页缓存");

    // CPU 行：过滤 0 核“其他进程”空段，且在 37.5% 画 acct-mark
    const hhLow = page(O367, "#/host/srv-a");
    clean(hhLow, "#367 host page low cache");
    ok(!hhLow.includes("其他进程 0"), "CPU 行应过滤 0 核其他进程空段");
    has(hhLow, 'class="acct-mark" style="left:37.5%"', "CPU 记账竖标应定位在 (2+4)/16 = 37.5%");
    has(hhLow, "same_name：记账还没占上的 4.0 核", "CPU 记账竖标悬停应含预留核数明细");

    // 4. 全站其他分段条（fbar / useBar / tallyBar / page.html .meter）均使用 .bar-fill
    const fleetHtml = page(O, "#/hosts/scm/srv/srv-b");
    has(fleetHtml, 'class="bar-fill"', "组内服务器抽屉 fbar 应走 .bar-fill");
    const projHtml = page(O, "#/p/alpha");
    clean(projHtml, "#367 project overview");
    const P367 = mkCtx(pgSrc, PJ, {filename: "page.js"});
    run(P367, `EV = ${JSON.stringify(EVN)}; render();`);
    const pgOut = el(P367, "app").innerHTML;
    clean(pgOut, "#367 page.html");
    has(pgOut, '<div class="meter"', "项目页应渲染 .meter");
    has(pgOut, 'class="bar-fill"', "项目页 .meter 应走 .bar-fill");

    // 5. 恶意字符串在记账竖标 tip 中转义
    const OVE367 = structuredClone(OV367);
    OVE367.hosts.find(x => x.id === "srv-a").status.running[0].name = "job" + BAD;
    const OE367 = ovCtx(OVE367, RRE);
    clean(page(OE367, "#/host/srv-a"), "#367 evil job name in acct-mark");
  });

  ta("overview", "#474 总览与算力池主机卡片统一就地打开右侧详情抽屉及集群/算力池/借用机抽屉渲染", async () => {
    const {ovSrc, OV, OVE, OVS, RRE, ADMIN_ME, accCtx} = ctx;
    let hostMetaCalls = 0;
    const fx = async url => {
      if (String(url).includes("api/hosts")) { hostMetaCalls++; return {ok: true, status: 200, json: async () => ({hosts: []})}; }
      return {ok: true, status: 200, json: async () => ({})};
    };
    const S = structuredClone(OV);
    S.hosts[0].pool_id = "pool-a";
    S.hosts[0].pool_label = "公共池 A";
    S.hosts[0].pool_exclusive = true;
    const C = mkCtx(ovSrc, S, {hash: "#/", filename: "overview.js", me: ADMIN_ME, fetch: fx});

    // 1. 总览页主机卡片 .hc 与侧栏主机统一使用 #/host-drw/<id>（#780）
    const homeHtml = el(C, "view").innerHTML;
    clean(homeHtml, "#474 总览页");
    has(homeHtml, 'data-go="#/host-drw/srv-a"', "总览主机卡片应指向就地抽屉 #/host-drw/srv-a");
    has(el(C, "side").innerHTML, 'href="#/host-drw/srv-a"', "侧边栏主机入口应统一展开主机抽屉 #/host-drw/srv-a");

    // 2. 总览页打开算力池集群机抽屉：底页保持 #/，不请求独立主机 api/hosts，复用 srvNowSec（.rs + 24h/7d）与 .dws/.dw 卡片，不含 SCM 平台按钮
    run(C, 'nav("#/host-drw/srv-a")');
    await new Promise(r => setTimeout(r, 15));
    ok(run(C, `route().kind === "home" && DKEY === "host:srv-a"`), "总览页打开主机抽屉应保持底页为 home");
    ok(el(C, "drw").classList.contains("on"), "总览页点击主机卡应滑出右侧抽屉");
    ok(hostMetaCalls === 0, `集群机/算力池机打开抽屉不应请求独立主机 api/hosts，实际 ${hostMetaCalls} 次`);
    const drwA = el(C, "drwp").innerHTML;
    clean(drwA, "#474 算力池集群机抽屉");
    has(drwA, 'href="#/host/srv-a"', "抽屉应含打开完整主机页链接");
    has(drwA, "打开完整主机页");
    has(drwA, "公共池 A");
    has(drwA, "独占");
    has(drwA, 'class="rs"', "抽屉应复用 srvDrawer 的 .rs 资源条卡片");
    has(drwA, "在跑什么");
    has(drwA, 'class="dws"', "抽屉应复用 .dws / .dw 任务卡片样式");
    has(drwA, 'data-frange="24"', "有 SCM 记录的主机抽屉应复用 24小时/7天 切换");
    has(drwA, 'class="dfold host-details"', "统一主机抽屉应把底层细节折进「细节」折叠");
    has(drwA, "细节（接入方式、平台、上限与实例信息）", "统一主机抽屉细节折叠摘要应写明收纳内容");
    ok(!drwA.includes("防卡顿上限"), "集群机抽屉不应混入防卡顿上限");
    ok(!drwA.includes('data-fop="off"') && !drwA.includes('data-fop="kamark"'), "主机抽屉应省略 SCM 关机/标保活等专属平台操作");
    run(C, "closeDrw()");
    ok(C.location.hash === "#/", "从总览打开的主机抽屉关闭后应停留在 #/");

    // 3. 借用机抽屉渲染统一概况与借用说明，且不请求独立主机元数据
    run(C, 'nav("#/host-drw/srv-b")');
    await new Promise(r => setTimeout(r, 15));
    ok(hostMetaCalls === 0, "借用机打开抽屉不应请求独立主机 api/hosts");
    const drwB = el(C, "drwp").innerHTML;
    clean(drwB, "#474 借用机抽屉");
    has(drwB, "归属与共享"); has(drwB, "借 OWNER"); has(drwB, 'href="#/host/srv-b"'); has(drwB, 'class="rs"');
    run(C, "closeDrw()");

    // 4. 普通用户看共有池机抽屉：不触发 SCM 曲线与他人详情，走脱敏任务卡片
    const SU = structuredClone(S);
    SU.fleet = null;
    SU.hosts[0].status.running = [{id: "j-other", other: true, project: "", name: "", gpus: [0]}];
    const CU = mkCtx(ovSrc, SU, {hash: "#/", filename: "overview.js", me: {...ADMIN_ME, admin: false, name: "alice", own: []}});
    run(CU, 'nav("#/host-drw/srv-a")');
    const drwU = el(CU, "drwp").innerHTML;
    clean(drwU, "#474 普通用户池机抽屉");
    has(drwU, 'class="rs"'); has(drwU, 'class="dw"'); has(drwU, "他人占用");
    ok(!drwU.includes('data-frange="24"'), "无 SCM 记录的普通用户视角不应渲染 7 天曲线切换");
    run(CU, "closeDrw()");

    // 5. 算力池页打开主机抽屉：底页保持 #/pool，关闭回到 #/pool
    page(C, "#/pool");
    run(C, 'nav("#/host-drw/srv-a")');
    ok(run(C, `route().kind === "pool" && DKEY === "host:srv-a"`), "算力池页打开主机抽屉应保持底页为 pool");
    run(C, "closeDrw()");
    ok(C.location.hash === "#/pool", "从算力池页打开的主机抽屉关闭后应停留在 #/pool");

    // 6. 离线无采样主机：不误报「无 GPU（仅 CPU）」，展示错误原因
    const CS = ovCtx(OVS, RR);
    run(CS, 'nav("#/host-drw/srv-c")');
    const drwOff = el(CS, "drwp").innerHTML;
    clean(drwOff, "#474 离线主机抽屉");
    has(drwOff, "ssh: connect");
    ok(!drwOff.includes("无 GPU（仅 CPU）"), "离线无采样主机不应误报无 GPU");

    // 7. 恶意快照下抽屉渲染安全无未转义标签
    const CE = ovCtx(OVE, RRE);
    run(CE, 'nav("#/host-drw/srv-a")');
    clean(el(CE, "drwp").innerHTML, "#474 恶意快照主机抽屉");

    // 8. 直接访问 #/host-drw/<id>（无 BG）按主机类型回退底页（#780：非池机回退主机页）
    const DPool = accCtx(S, ADMIN_ME, "#/host-drw/srv-a");
    ok(run(DPool, `route().kind === "pool" && DKEY === "host:srv-a"`), "直达算力池机抽屉应回退到 pool 底页");
    const DHosts = accCtx(S, ADMIN_ME, "#/host-drw/srv-b");
    ok(run(DHosts, `route().kind === "hosts" && DKEY === "host:srv-b"`), "直达借用机/普通集群机抽屉应回退到 hosts 底页");

    // 9. Codex P1 回归：首次打开在线 srvDrawer 时，仅由共用组件 srvNowSec 调度 1 次七天曲线加载（不重复安排）
    const serSched = run(C, `(() => {
      delete SER["srv-a"];
      let n = 0;
      const orig = setTimeout;
      setTimeout = fn => { if (String(fn).includes("loadSer")) n++; return 0; };
      try { nav("#/hosts/scm/srv/srv-a"); } finally { setTimeout = orig; }
      return n;
    })()`);
    ok(serSched === 1, `首次打开 srvDrawer 应仅安排 1 次 loadSer，实际 ${serSched} 次`);
  });

  /* ---------- #528 总览轻量化与 hosts[].series / 7 天 occ / disk 明细按需 ETag 懒加载 ---------- */
  ta("overview", "#528 HTTP 轻量化视图按需 etagFetch 补绘、15s 刷新不闪回，离线模式全量零请求", async () => {
    const mkLite = srcSnap => {
      const s = clone(srcSnap);
      for (const h of s.hosts || []) {
        if (Array.isArray(h.series) && h.series.length) { delete h.series; h.series_omitted = true; }
      }
      const cut = s.generated - 48 * H;
      const occ = {};
      for (const [hid, xs] of Object.entries(s.occ || {})) {
        occ[hid] = (xs || []).filter(x => x.st === "run" || x.st === "plan" || x.t1 == null || x.t1 >= cut);
      }
      s.occ = occ;
      s.occ_days = 2;
      if (s.disk) {
        let om = false;
        if ("hist" in s.disk) { delete s.disk.hist; om = true; }
        if (Array.isArray(s.disk.owners)) {
          s.disk.owners = s.disk.owners.map(o => {
            if (!("units" in o)) return o;
            om = true;
            const c = {...o}; delete c.units; return c;
          });
        }
        if (om) s.disk.detail_omitted = true;
      }
      return s;
    };

    const fullOcc = clone(OV.occ || {});
    (fullOcc["srv-a"] ||= []).push({
      p: "proj-a", n: "occ_old_5d", lane: "车道 1",
      t0: NOW - 5 * 86400, t1: NOW - 4.7 * 86400, g: [0], st: "done",
    });
    const fullDisk = clone(OV.disk);
    const fullSerA = clone(OV.hosts.find(h => h.id === "srv-a").series);
    const LITE = mkLite(OV);

    const calls = [];
    const tags = {"api/overview/occ.json?days=7": '"occ-v1"', "api/host/srv-a/series.json": '"ser-v1"', "api/disk/detail.json": '"dk-v1"'};
    const mkFetch = (tagMap, onCall) => (url, opts) => {
      const inm = opts?.headers?.["If-None-Match"] || null;
      onCall.push([url, inm]);
      const tag = tagMap[url];
      if (tag && inm === tag) {
        return Promise.resolve({ok: false, status: 304, headers: {get: k => k.toLowerCase() === "etag" ? tag : null}, json: async () => { throw new Error("304"); }});
      }
      if (url === "api/overview/occ.json?days=7") {
        return Promise.resolve({ok: true, status: 200, headers: {get: k => k.toLowerCase() === "etag" ? tag : null},
          json: async () => ({occ: fullOcc, days: 7, generated: LITE.generated})});
      }
      if (url === "api/host/srv-a/series.json") {
        return Promise.resolve({ok: true, status: 200, headers: {get: k => k.toLowerCase() === "etag" ? tag : null},
          json: async () => ({id: "srv-a", series: fullSerA, generated: LITE.generated})});
      }
      if (url === "api/disk/detail.json") {
        return Promise.resolve({ok: true, status: 200, headers: {get: k => k.toLowerCase() === "etag" ? tag : null},
          json: async () => ({disk: fullDisk, generated: LITE.generated})});
      }
      if (url === "api/users") {
        return Promise.resolve({ok: true, status: 200, headers: {get: () => null}, json: async () => ({users: [], people: [], hosts: []})});
      }
      if (url.startsWith("fleet/person/")) {
        return Promise.resolve({ok: true, status: 200, headers: {get: () => null}, json: async () => ({days: [], servers: [], tot: {}})});
      }
      return Promise.resolve({ok: true, status: 200, headers: {get: () => null}, json: async () => ({})});
    };

    // 1. 首屏 #/ 默认 near：零按需接口调用、无 NaN/undefined
    const timers = [];
    const C = mkCtx(ovSrc, LITE, {hash: "#/", filename: "overview.js", me: ADMIN_ME, fetch: mkFetch(tags, calls)});
    C.setTimeout = fn => { timers.push(fn); return timers.length; };
    const flushTimers = async () => { while (timers.length) timers.shift()(); await new Promise(r => setTimeout(r, 0)); await new Promise(r => setTimeout(r, 0)); };
    const homeHtml = page(C, "#/");
    await flushTimers();
    clean(homeHtml, "#528 轻量化首页");
    const lazyCalls = () => calls.filter(([u]) => u.startsWith("api/host/") || u.startsWith("api/overview/occ.json") || u.startsWith("api/disk/detail.json"));
    ok(lazyCalls().length === 0, "默认近景首页不应触发任何按需接口：" + JSON.stringify(lazyCalls()));

    // 2. 切到 7 天时间线：触发 1 次 api/overview/occ.json?days=7（合并在途），到达后局部补绘 5 天前历史条
    run(C, 'TL.cfg.set("tl", "week"); TL.v = null; drawTimeline(); drawTimeline();');
    await flushTimers();
    const occCalls1 = calls.filter(([u]) => u === "api/overview/occ.json?days=7");
    ok(occCalls1.length === 1, "连续两次 drawTimeline 应合并为 1 次 occ 懒加载，实际 " + occCalls1.length);
    has(el(C, "tlbox").innerHTML, "occ_old_5d", "7 天时间线应补绘 5 天前任务条");

    // 3. 模拟 15s 轮询推进 D.generated（D.occ 仍是 2 天裁剪版）：渲染瞬间绝不闪回 2 天，后台带 ETag 刷新命中 304 后停止重试
    const LITE2 = clone(LITE); LITE2.generated = NOW + 15;
    C._LITE2 = LITE2;
    run(C, "D = _LITE2; render(false)");
    has(el(C, "tlbox").innerHTML, "occ_old_5d", "15s 轮询新 2 天快照期间，7 天时间线绝不能闪回 2 天");
    await flushTimers();
    const occCalls2 = calls.filter(([u]) => u === "api/overview/occ.json?days=7");
    ok(occCalls2.length === 2 && occCalls2[1][1] === '"occ-v1"', "新 generated 应携 ETag 校验 7 天 occ：" + JSON.stringify(occCalls2));
    ok(run(C, "OCC_FULL.gen === D.generated"), "304 后 OCC_FULL.gen 应推进至最新 D.generated");
    run(C, "drawTimeline()");
    await flushTimers();
    ok(calls.filter(([u]) => u === "api/overview/occ.json?days=7").length === 2, "已同步的 generated 不应重复请求 occ");

    // 4. 单机页 #/host/srv-a：首帧显示加载占位，拉取 series + disk detail 后补绘曲线，切 6h/24h 不重发
    const hostFirst = page(C, "#/host/srv-a");
    clean(hostFirst, "#528 单机页加载中占位");
    has(hostFirst, "曲线加载中…", "series 到达前单机页应展示曲线加载占位");
    has(hostFirst, "7 天曲线加载中…", "disk.hist 到达前应展示 7 天共享盘曲线加载占位");
    await flushTimers();
    const hostReady = el(C, "view").innerHTML;
    clean(hostReady, "#528 单机页补绘完成");
    has(hostReady, 'class="spark"', "series 到达后应补绘单机小曲线");
    ok(!hostReady.includes("曲线加载中…"), "series 到达后加载占位应消失");
    const serCount1 = calls.filter(([u]) => u === "api/host/srv-a/series.json").length;
    ok(serCount1 === 1, "单机页应只拉 1 次 series.json，实际 " + serCount1);
    run(C, "RANGE = 6; render(false)");
    await flushTimers();
    ok(calls.filter(([u]) => u === "api/host/srv-a/series.json").length === 1, "切换 6 小时窗口应复用缓存不重发");

    // 5. 共享盘页 #/disk 与人员抽屉：首帧汇总表无 NaN、人员抽屉显加载占位，到达后自动补绘 units 目录表
    const dkCalls = [], dkTimers = [];
    const DK = mkCtx(ovSrc, LITE, {hash: "#/disk", filename: "overview.js", me: ADMIN_ME, fetch: mkFetch(tags, dkCalls)});
    DK.setTimeout = fn => { dkTimers.push(fn); return dkTimers.length; };
    const flushDk = async () => { while (dkTimers.length) dkTimers.shift()(); await new Promise(r => setTimeout(r, 0)); await new Promise(r => setTimeout(r, 0)); };
    const dkFirst = page(DK, "#/disk");
    clean(dkFirst, "#528 共享盘页首帧");
    const firstOwner = fullDisk.owners.find(o => o.units?.length)?.name;
    ok(!!firstOwner, "测试快照应含带 units 的 owner");
    const pDrwBefore = drw(DK, "#/people/" + encodeURIComponent(firstOwner));
    clean(pDrwBefore, "#528 人员抽屉加载占位");
    has(pDrwBefore, "目录明细加载中…", "units 到达前人员抽屉应显示目录明细加载占位");
    await flushDk();
    ok(dkCalls.filter(([u]) => u === "api/disk/detail.json").length === 1, "共享盘页与人员抽屉应合并拉取 1 次 api/disk/detail.json");
    const pDrwAfter = el(DK, "drwp").innerHTML;
    clean(pDrwAfter, "#528 人员抽屉目录明细补绘完成");
    ok(!pDrwAfter.includes("目录明细加载中…"), "目录明细到达后占位应消失");
    const firstUnit = fullDisk.owners.find(o => o.name === firstOwner).units[0];
    const firstUnitLabel = firstUnit.name || firstUnit.u.split("/").filter(Boolean).pop();
    has(pDrwAfter, firstUnitLabel, "人员抽屉应展示按需加载后的目录名");

    // 6. 离线 file:// 模式（完整内联快照）：全路由零 fetch 直接用内联数据渲染
    const offCalls = [];
    const OFF = mkCtx(ovSrc, {...OV, occ: fullOcc}, {hash: "#/", filename: "overview.js", protocol: "file:", me: ADMIN_ME, fetch: mkFetch(tags, offCalls)});
    OFF.setTimeout = fn => { fn(); return 0; };
    page(OFF, "#/");
    run(OFF, 'TL.cfg.set("tl", "week"); TL.v = null; drawTimeline();');
    has(el(OFF, "tlbox").innerHTML, "occ_old_5d", "离线模式应直接用内联 7 天 occ 绘制");
    const offHost = page(OFF, "#/host/srv-a");
    has(offHost, 'class="spark"', "离线模式应直接用内联 series 绘制单机曲线");
    const offDisk = page(OFF, "#/disk");
    clean(offDisk, "#528 离线共享盘页");
    ok(offCalls.length === 0, "离线 file:// 模式绝不应发出任何按需 HTTP 请求：" + JSON.stringify(offCalls));

    // 7. Codex P2 回归：纯 CPU 主机仅有 2~7 天前历史且近 48h 空闲时，保留时间线加载入口并可切 7 天或按预设自动拉取
    const CPU_LITE = clone(LITE);
    const cpuH = clone(CPU_LITE.hosts.find(h => h.id === "srv-a"));
    cpuH.id = "cpu-only"; cpuH.label = "纯 CPU 主机";
    cpuH.status.info.gpus = [];
    cpuH.status.running = []; cpuH.status.waiting = [];
    cpuH.occ_cpu_omitted = true;
    CPU_LITE.hosts = [cpuH];
    CPU_LITE.occ = {"cpu-only": []};
    const cpuFullOcc = {"cpu-only": [
      {p: "proj-a", n: "cpu_old_4d", lane: "CPU 车道", t0: NOW - 4 * 86400, t1: NOW - 3.8 * 86400, g: [], st: "done"},
    ]};
    const cpuCalls = [], cpuTimers = [];
    const cpuFetch = (url, opts) => {
      cpuCalls.push([url, opts?.headers?.["If-None-Match"] || null]);
      if (url === "api/overview/occ.json?days=7") {
        return Promise.resolve({ok: true, status: 200, headers: {get: k => k.toLowerCase() === "etag" ? '"cpu-occ"' : null},
          json: async () => ({occ: cpuFullOcc, days: 7, generated: CPU_LITE.generated})});
      }
      return Promise.resolve({ok: true, status: 200, headers: {get: () => null}, json: async () => ({})});
    };
    const CC = mkCtx(ovSrc, CPU_LITE, {hash: "#/host/cpu-only", filename: "overview.js", me: ADMIN_ME, fetch: cpuFetch});
    CC.setTimeout = fn => { cpuTimers.push(fn); return cpuTimers.length; };
    const flushCpu = async () => { while (cpuTimers.length) cpuTimers.shift()(); await new Promise(r => setTimeout(r, 0)); await new Promise(r => setTimeout(r, 0)); };
    const cpuNear = page(CC, "#/host/cpu-only");
    clean(cpuNear, "#528 纯 CPU 主机近景保留时间线入口");
    ok(run(CC, "!!TLH"), "仅有较早 CPU 历史的主机不应隐藏 TLH");
    has(el(CC, "tlbar").innerHTML, "7 天", "纯 CPU 主机应保留「7 天」时间线切换按钮");
    has(el(CC, "tlbox").innerHTML, "近 48 小时无任务记录", "近景为空时应引导切换 7 天查看更早历史");
    // 切到 7 天 → 自动拉取 api/overview/occ.json?days=7 并画出 cpu_old_4d
    run(CC, 'TL.cfg.set("tl", "week"); TL.v = null; drawTimeline();');
    await flushCpu();
    ok(cpuCalls.some(([u]) => u === "api/overview/occ.json?days=7"), "纯 CPU 主机切 7 天应拉取 occ.json?days=7");
    has(el(CC, "tlbox").innerHTML, "cpu_old_4d", "纯 CPU 主机拉回 7 天历史后应渲染 CPU 任务条");
    // 预设已保存为「7 天」直接打开该纯 CPU 主机页：首帧即自动拉取并渲染 cpu_old_4d
    const cpuCalls2 = [], cpuTimers2 = [];
    const CC2 = mkCtx(ovSrc, CPU_LITE, {hash: "#/host/cpu-only", filename: "overview.js", me: ADMIN_ME, fetch: (u, o) => { cpuCalls2.push(u); return cpuFetch(u, o); }});
    CC2.setTimeout = fn => { cpuTimers2.push(fn); return cpuTimers2.length; };
    run(CC2, 'ST.set("ovtl", "week"); TL.v = null;');
    page(CC2, "#/host/cpu-only");
    while (cpuTimers2.length) cpuTimers2.shift()();
    await new Promise(r => setTimeout(r, 0)); await new Promise(r => setTimeout(r, 0));
    ok(cpuCalls2.includes("api/overview/occ.json?days=7"), "预设 7 天打开纯 CPU 主机页应立即自动拉取 occ.json?days=7");
    has(el(CC2, "tlbox").innerHTML, "cpu_old_4d", "预设 7 天首帧拉回后应直接画出 CPU 任务条");
  });
  t("overview", "主机在途平台操作期间连不上不报掉线告警，工作台卡片与抽屉展示温和操作徽标（#562）", () => {
    const S = clone(OV);
    S.hosts[0].error = "ssh: connect timeout";
    S.hosts[0].worker_up = false;
    S.hosts[0].status = null;
    S.hosts[0].op_kind = "renew";
    S.hosts[0].op_label = "续租中";
    S.hosts[0].health = {state: "renew", fails: 0, since: null, why: "正在续租"};
    const C = ovCtx(S, RR);
    const home = page(C, "#/");
    clean(home, "#562 工作台首页续租中");
    has(home, '<span class="badge b-warn"', "续租中应显示温和琥珀徽标");
    has(home, ">续租中</span>", "续租中徽标文案");
    has(home, "续租中，完成后自动恢复", "卡片正文应显示温和恢复提示");
    ok(!home.includes("连不上（ssh: connect timeout）"), "在途操作期间不应产生连不上告警");
    ok(!home.includes('<span class="badge b-bad">连不上</span>'), "在途操作期间不应显示红色连不上徽标");
    const als = run(C, "alertsOf(D.hosts[0])");
    ok(!als.some(a => a.msg.includes("连不上") || a.msg.includes("掉线")), "alertsOf 不应包含连不上/掉线告警：" + JSON.stringify(als));
    ok(run(C, "hostDot(D.hosts[0])") === "var(--warn)", "在途操作期间圆点应为温和琥珀色");
    const hp = page(C, "#/host/" + S.hosts[0].id);
    clean(hp, "#562 主机页续租中");
    has(hp, "续租中，平台操作期间暂时连不上，完成后自动恢复。");
  });

  t("overview", "#789 总览首屏信息层级重构：标准 7 模块顺序与接口、KPI 直达、登录胶囊解耦、项目调度融合（单项目收份额条）、时间线与主机密度记忆及池错误并入告警", () => {
    const S = clone(OV);
    S.my_colab = {balance: 66.0, rate: 1.96, active: 1, updated: NOW - 120, expire_at: "2026-12-20"};
    S.pool = {pools: [{id: "p1", label: "主池", host_id: "pool:p1", exclusive: false, online: 2, total: 2, free_gpus: 1, gpus: 4, running: 3, queued: 1,
      queue: {lists: 2, claims: {}, backlog: 5}, members: ["*"], hosts: ["srv-a", "srv-b"]}]};
    S.fleet.ops.session = {logged_in: true, at: NOW - 3600, until: NOW + 24 * 3600, state: "ok", probe_t: NOW - 300, probe_err: null, lost_at: null, lost_why: null};
    const C = accCtx(S, ADMIN_ME, "#/");
    const h = page(C, "#/");
    clean(h, "#789 重构总览（PC 宽屏）");

    // 1. 标准 7 模块 ID 与默认首屏顺序：kpi -> #home-alerts -> projects -> tasks -> hosts -> colab -> svc -> rec
    const modOrder = [...h.matchAll(/data-hmod="([a-z]+)"/g)].map(m => m[1]);
    ok(JSON.stringify(modOrder) === JSON.stringify(["kpi", "projects", "tasks", "hosts", "colab", "svc", "rec"]),
      "总览 7 个标准模块顺序不符：" + JSON.stringify(modOrder));
    ok(!h.includes('class="home-sbar"'), "不应再渲染独立整行 .home-sbar 状态微条");
    const idxKpi = h.indexOf('id="hmod-kpi"');
    const idxAl = h.indexOf('id="home-alerts"');
    const idxProj = h.indexOf('id="hmod-projects"');
    const idxTasks = h.indexOf('id="hmod-tasks"');
    const idxHosts = h.indexOf('id="hmod-hosts"');
    const idxColab = h.indexOf('id="hmod-colab"');
    const idxSvc = h.indexOf('id="hmod-svc"');
    const idxRec = h.indexOf('id="hmod-rec"');
    ok(idxKpi >= 0 && idxKpi < idxAl && idxAl < idxProj && idxProj < idxTasks && idxTasks < idxHosts && idxHosts < idxColab && idxColab < idxSvc && idxSvc < idxRec,
      "总览模块位置顺序应严格满足 KPI < 告警 < 项目与调度 < 任务 < 主机概况 < Colab < 看板服务 < 记录");

    // 2. 管理员 homeSessionPill 嵌入总览顶栏标题右侧（不再单占一行）；隐藏 hosts 模块时胶囊仍在顶栏
    const topH = el(C, "top").innerHTML, viewH = el(C, "view").innerHTML;
    clean(topH, "#789 总览顶栏");
    ok(!viewH.includes('id="home-psess"'), "homeSessionPill 不应再落在 #view 内容区");
    const idxH1 = topH.indexOf("<h1>调度总览</h1>");
    const idxPsess = topH.indexOf('id="home-psess"');
    const idxSp = topH.indexOf('class="sp"');
    ok(idxH1 >= 0 && idxPsess > idxH1 && idxPsess < idxSp, "homeSessionPill 应嵌入顶栏 <h1>调度总览</h1> 右侧");
    has(ovHtml, ".bar-top:has(.pop) { z-index: 9; }", "顶栏展开浮窗时应抬升 z-index 防被下方卡片遮挡");
    ok(!ovHtml.includes(".home-sbar"), "不再残留旧 .home-sbar 样式规则");
    const hNoHosts = run(C, 'home({hidden: ["hosts", "kpi"]})');
    has(el(C, "top").innerHTML, 'id="home-psess"', "隐藏 hosts/kpi 模块后，顶栏中的平台登录胶囊仍保留");
    has(hNoHosts, 'id="home-alerts"', "隐藏 kpi 后，安全告警框必须始终置顶且不可隐藏");
    ok(hNoHosts.indexOf('id="home-alerts"') < hNoHosts.indexOf('id="hmod-projects"'), "隐藏 kpi 时告警框应置顶于所有模块最前");
    const hReorder = run(C, 'home({order: ["hosts", "projects", "tasks"]})');
    ok(hReorder.indexOf('id="hmod-hosts"') < hReorder.indexOf('id="hmod-projects"'), "home({order}) 应支持为 #790 按序编排模块");

    // 3. KPI 支持点击直达（任务 / #/hosts / 最早到期主机抽屉 / 项目与调度 / 告警）
    has(h, 'data-hjump="hmod-tasks"', "运行/等待 KPI 应定位任务区");
    has(h, 'data-go="#/hosts"', "显存 KPI 应直达 #/hosts");
    has(h, 'data-drw="#/host-drw/srv-a"', "最早到期租期 KPI 应打开对应主机抽屉");
    has(h, 'data-hjump="hmod-projects"', "预计全部跑完 KPI 应定位项目与调度");
    has(h, 'data-hjump="home-alerts"', "有告警时告警 KPI 应定位告警框");

    // 4. 项目与调度融合卡：多项目时展开本人内部分配条；本人仅 1 个活跃项目时一律收起项目条（#832），不再画无意义的 100%/100%
    has(h, 'class="prow-share"', "本人多项目时应展示本人内部分配条");
    const S1 = clone(S);
    S1.projects = [S1.projects[0]];
    S1.sched.projects = [{...S1.sched.projects[0], w: 1, pk: "k1"}];
    S1.sched.people_n = 1; S1.sched.people_w = 1; S1.sched.cpeople_n = 1; S1.sched.cpeople_w = 1;
    C.__S1 = S1;
    const h1 = run(C, "(() => { const old = D; D = __S1; const r = home(); D = old; return r; })()");
    clean(h1, "#789/#832 单项目收起项目条");
    ok(!h1.includes('class="prow-share"'), "本人仅 1 个活跃项目时应自动收起项目份额对比条");
    ok(!h1.includes('class="my-cshare"'), "单人无竞争时不露出冗余的我的竞争期份额条");
    has(h1, 'data-sch="wu" data-p="proj-a"', "收起份额条后仍保留权重胶囊与优先/暂停按钮");
    S1.sched.projects[0].w = 2;
    const h1w = run(C, "(() => { const old = D; D = __S1; const r = home(); D = old; return r; })()");
    ok(!h1w.includes('class="prow-share"'), "本人仅 1 个活跃项目时即使权重 ×2 也无需内部分配条");

    // 5. 任务卡时间线一键折叠并按端形态记忆（宽屏默认展开）
    has(h, 'data-hact="tl-toggle" aria-expanded="true"', "宽屏时间线应默认展开");
    ok(run(C, "!!TLH"), "宽屏展开态应构建 TLH");
    clickOn(C, "[data-hact]", {hact: "tl-toggle"});
    has(el(C, "view").innerHTML, 'data-hact="tl-toggle" aria-expanded="false"', "点击收起时间线后应切换为折叠态");
    ok(run(C, "!TLH") && !el(C, "view").innerHTML.includes('id="tlbox"'), "折叠态不应渲染时间线 DOM 或构建 TLH");
    ok(run(C, 'ST.get(homePrefsKey("d")).tlOpen === false && ST.get("homeTlOpen", null) === null'), "宽屏时间线折叠态应持久化在唯一 homePrefsKey(d)，不写旧键");
    clickOn(C, "[data-hact]", {hact: "tl-toggle"});
    ok(run(C, "!!TLH") && run(C, 'ST.get(homePrefsKey("d")).tlOpen === true'), "再次点击应重新展开并记住");

    // 6. 主机概况：紧凑/卡片模式切换与按端形态记忆，池配置错误并入 #home-alerts 告警红框
    ok(run(C, 'homeHostMode() === "compact"'), "总览主机概况默认应为紧凑模式");
    clickOn(C, "[data-hact]", {hact: "host-mode", v: "card"});
    ok(run(C, 'ST.get(homePrefsKey("d")).hostMode === "card" && ST.get("homeHostMode", null) === null'), "卡片模式应按桌面端记入唯一 homePrefsKey(d)");
    has(el(C, "view").innerHTML, 'data-hcard="wall"', "切为卡片模式应渲染唯一 hostCard(wall)");
    const SErr = clone(S);
    SErr.pool = {error: "hosts.toml 中池配置冲突", pools: []};
    C.__SErr = SErr;
    const hErr = run(C, "(() => { const old = D; D = __SErr; const r = home(); D = old; return r; })()");
    has(hErr, "共有算力池配置错误：hosts.toml 中池配置冲突", "删除 poolSummaryCard 后池配置错误必须并入总览告警红框");

    // 7. 点击融合卡内的 input（权重内联编辑）不得触发 .prow[data-go] 跳转
    let jumped = false;
    run(C, 'globalThis.__j789 = 0; const _n789 = nav; nav = (...a) => { globalThis.__j789++; return _n789(...a); };');
    const fakeInput = {
      closest: sel => sel.includes("input") ? fakeInput : sel.includes(".prow[data-go]") ? {dataset: {go: "#/p/proj-a"}} : null,
    };
    fire(C, "click", fakeInput);
    jumped = run(C, "globalThis.__j789 > 0");
    ok(!jumped, "在项目融合卡权重输入框点击不得误触 .prow[data-go] 跳页");

    // 8. 唯一实现 hostGpuBlock 紧凑/卡片口径一致：MPS 与外部未归因显存/外部占卡共用同一悬停文案与标签
    const gUnacct = clone(S.hosts[0]);
    gUnacct.status.info.gpus = [{i: 0, uuid: "GPU-789", name: "RTX 4090", used: 12288, total: 24576, util: 35, unacct_mb: 2048, unacct_why: "桌面占用"}];
    gUnacct.status.room = {unacct: ["GPU-789"]};
    C.__g789 = gUnacct;
    const [cardG, compG] = run(C, "[hostGpuBlock(__g789, __g789.status.info.gpus), hostGpuBlock(__g789, __g789.status.info.gpus, {compact: true})]");
    const tipOf = html => (html.match(/data-tip="([^"]*)"/) || [])[1] || "";
    ok(tipOf(cardG) && tipOf(cardG) === tipOf(compG), "hostGpuBlock 卡片态与紧凑态逐卡悬停文案必须完全一致");
    has(compG, '<span class="badge b-warn">外部占卡</span>', "紧凑态须复用唯一外部占卡徽标");
    const gMps = clone(S.hosts[0]);
    gMps.status.info.gpus = [{i: 0, name: "Apple M3 Max", backend: "mps", used: 4096, total: 36864, util: 0}];
    C.__g789m = gMps;
    const [cardM, compM] = run(C, "[hostGpuBlock(__g789m, __g789m.status.info.gpus), hostGpuBlock(__g789m, __g789m.status.info.gpus, {compact: true})]");
    ok(tipOf(cardM) && tipOf(cardM) === tipOf(compM), "MPS 主机在卡片态与紧凑态悬停文案必须完全一致");
    has(compM, "MPS 1卡", "MPS 紧凑态须显示 MPS 卡数");
    has(compM, "统一内存", "MPS 紧凑态须显示统一内存文案");

    // 9. #833 紧凑主机行统一 Grid 固定列槽与精简胶囊：外部占卡分流至副指标列、无 GPU/离线行保留列槽、池分组去重、独立/Colab 限 1 标识
    const rowUnacct = run(C, "hostCompactRow(__g789, {inPoolGroup: false})");
    has(rowUnacct, 'class="hrow-vram"', "紧凑行须输出显存列槽 .hrow-vram");
    has(rowUnacct, 'class="hrow-bar-col"', "紧凑行须输出进度条列槽 .hrow-bar-col");
    has(rowUnacct, 'class="hrow-util"', "紧凑行须输出利用率列槽 .hrow-util");
    has(rowUnacct, '<div class="hrow-sub"><span class="badge b-warn">外部占卡</span>', "外部占卡徽标须分流至副指标列 .hrow-sub 而不撑歪 GPU 3 列");
    const gOff = clone(S.hosts[0]);
    gOff.status = null; gOff.worker_up = false; gOff.error = "SSH 超时";
    C.__g833off = gOff;
    const rowOff = run(C, "hostCompactRow(__g833off, {inPoolGroup: false})");
    has(rowOff, 'class="hrow-gpu hrow-off-gpu"', "离线行须保留 .hrow-gpu 列槽占位");
    has(rowOff, 'class="hrow-sub hrow-off-sub sm"', "离线行须将离线原因放入副指标列 .hrow-sub");
    const gPool = clone(S.hosts[0]);
    gPool.pool_id = "p1"; gPool.pool_label = "A6000 共有池";
    gPool.tags = [{k: "tenancy", text: "池·A6000 共有池", tip: "池"}, {k: "disk", text: "共享盘", tip: "共享"}];
    C.__g833pool = gPool;
    const rowInPool = run(C, "hostCompactRow(__g833pool, {inPoolGroup: true})");
    const rowOutPool = run(C, "hostCompactRow(__g833pool, {inPoolGroup: false})");
    ok(!rowInPool.includes("池·A6000 共有池"), "共有池分组下的紧凑行不应重复贴池胶囊");
    has(rowOutPool, "池·A6000 共有池", "非分组紧凑行应保留池主类标识");
    const gColab = clone(S.hosts[0]);
    gColab.caps = {...gColab.caps, source: "ephemeral", link: "push", home: ["ephemeral", ""], lifetime: "ttl", billing: "hourly", tenancy: "ephemeral"};
    gColab.tags = [
      {k: "tenancy", text: "临时实例", tip: "临时"},
      {k: "lifetime", text: "限时计费", tip: "计费"},
      {k: "disk", text: "临时盘", tip: "临时盘"},
      {k: "link", text: "推模式", tip: "推模式"},
    ];
    C.__g833colab = gColab;
    const rowColab = run(C, "hostCompactRow(__g833colab, {inPoolGroup: false})");
    has(rowColab, ">临时实例</span>", "Colab 紧凑行保留 1 个主类标识");
    ok(!rowColab.includes(">限时计费</span>") && !rowColab.includes(">临时盘</span>") && !rowColab.includes(">推模式</span>"), "Colab 紧凑行不得平铺 4 个能力胶囊");
    const ovCss = require("fs").readFileSync(require("path").join(__dirname, "../../../labmon/overview.html"), "utf8");
    ok(/\.hrow-main\s*\{[^}]*font-variant-numeric:\s*tabular-nums/.test(ovCss), ".hrow-main 须启用 tabular-nums 等宽数字对齐");
    const medCss = ovCss.match(/@media\s*\(max-width:\s*1120px\)\s*and\s*\(min-width:\s*861px\)\s*\{([\s\S]*?)\n\}/);
    ok(!!medCss && /grid-template-columns:\s*minmax\(120px,\s*1\.2fr\)\s+206px\s+minmax\(54px,\s*0\.45fr\)\s+138px/.test(medCss[1]), "861–1120px 中等桌面轨道最小总宽须适配 861px 侧栏展开净宽（≤ 567px）");
  });

  t("overview", "#790 总览页轻量自定义：抽屉入口、3 档预设、模块显隐调序与 sortBind、安全硬保护、密度同源、旧键迁移与关注置顶", () => {
    const S = clone(OV);
    S.my_colab = {balance: 66.0, rate: 1.96, active: 1, updated: NOW - 120, expire_at: "2026-12-20"};
    const C = accCtx(S, ADMIN_ME, "#/");
    page(C, "#/");

    // 1. 总览顶栏右侧「自定义」入口与抽屉实时渲染
    const topHtml = el(C, "top").innerHTML;
    has(topHtml, 'data-drw="#/home/custom"', "总览顶栏应包含自定义抽屉入口");
    has(topHtml, ">自定义</span>", "桌面端按钮应含「自定义」文案");
    const d0 = drw(C, "#/home/custom");
    clean(d0, "#790 自定义总览抽屉");
    has(d0, "自定义总览");
    has(d0, "PC 与手机端布局独立保存");
    has(d0, "恢复本端默认");
    for (const pre of ["实验聚焦", "全局运维", "极简盯屏"]) has(d0, pre, `缺少场景预设：${pre}`);
    has(d0, "告警与系统横幅", "抽屉应展示不可隐藏的安全保护行");
    has(d0, "固定置顶 · 不可隐藏");
    has(d0, 'data-hsort', "模块行应接入 sortBind 拖拽把手");
    const rowMods = [...d0.matchAll(/data-hmod-row="([a-z]+)"/g)].map(m => m[1]);
    ok(JSON.stringify(rowMods) === JSON.stringify(["kpi", "projects", "tasks", "hosts", "colab", "svc", "rec"]),
      "抽屉默认模块顺序应与 HOME_MOD_IDS 一致：" + JSON.stringify(rowMods));
    ok(run(C, 'matchHomePreset(homePrefs()) === "focus" && isDefaultHomePrefs(homePrefs())'), "默认应命中「实验聚焦」预设");

    // 2. 切换「全局运维」预设：主机概况前置、卡片模式、展开时间线，背后总览实时预览生效
    run(C, 'homeCustomAct("preset", {id: "ops"})');
    const vOps = el(C, "view").innerHTML;
    ok(vOps.indexOf('id="hmod-hosts"') < vOps.indexOf('id="hmod-projects"'), "全局运维预设应把主机概况前置到项目与调度之前");
    has(vOps, 'data-hcard="wall"', "全局运维预设应切为主机卡片模式");
    has(vOps, 'data-hact="tl-toggle" aria-expanded="true"', "全局运维预设应展开时间线");
    const savedOps = run(C, 'ST.get(homePrefsKey("d"))');
    ok(savedOps.v === 1 && savedOps.hostMode === "card" && savedOps.tlOpen === true && savedOps.order[1] === "hosts",
      "预设偏好应按 v:1 schema 存入桌面端键：" + JSON.stringify(savedOps));

    // 3. 切换「极简盯屏」预设：隐藏 hosts/colab/svc/rec、折叠时间线；安全硬保护确保 #home-alerts 与隐藏 svc 异常提醒条自动露出
    run(C, 'homeCustomAct("preset", {id: "minimal"})');
    const vMin = el(C, "view").innerHTML;
    ok(!vMin.includes('id="hmod-hosts"') && !vMin.includes('id="hmod-svc"') && !vMin.includes('id="hmod-rec"'),
      "极简盯屏预设应隐藏低频与主机模块");
    has(vMin, 'id="home-alerts"', "极简盯屏仍必须保留安全告警红框");
    has(vMin, 'id="home-svc-alert"', "OV 默认含 hostcheck 异常提醒，隐藏 svc 后必须自动露出看板服务异常提醒条");
    has(vMin, 'data-hact="svc-show"', "看板服务异常提醒条应附「显示看板服务」恢复按钮");
    has(vMin, 'data-hact="tl-toggle" aria-expanded="false"', "极简盯屏应默认折叠时间线");

    // 点「显示看板服务」一键取消隐藏，恢复显示 svc 卡且隐藏提醒条消失
    clickOn(C, "[data-hact]", {hact: "svc-show"});
    has(el(C, "view").innerHTML, 'id="hmod-svc"', "点击显示看板服务后应恢复渲染 svc 模块");
    ok(!el(C, "view").innerHTML.includes('id="home-svc-alert"'), "svc 可见时不应重复渲染隐藏提醒条");

    // 正常无异常的 hostcheck 隐藏后不应误露提醒条；体检停更超时（old）或报错（err）时应露出
    run(C, 'homeCustomAct("vis", {id: "svc", on: false})');
    const svcClean = clone(S.hostcheck);
    svcClean.warn = {}; svcClean.err = {}; svcClean.maint = null;
    C.__svc0 = svcClean;
    ok(!run(C, '(() => { const old = D.hostcheck; D.hostcheck = __svc0; const h = home(); D.hostcheck = old; return h; })()').includes('id="home-svc-alert"'),
      "看板服务正常无异常时隐藏不应露出提醒条");
    const svcOld = {...clone(svcClean), t: NOW - 3600};
    C.__svcOld = svcOld;
    has(run(C, '(() => { const old = D.hostcheck; D.hostcheck = __svcOld; const h = home(); D.hostcheck = old; return h; })()'),
      "体检停在", "体检停更超时且隐藏 svc 时应露出提醒条");
    const svcErr = {...clone(svcClean), err: {wsl: "读状态失败"}};
    C.__svcErr = svcErr;
    has(run(C, '(() => { const old = D.hostcheck; D.hostcheck = __svcErr; const h = home(); D.hostcheck = old; return h; })()'),
      "读不了 WSL：读状态失败", "宿主机体检报错且隐藏 svc 时应露出提醒条");

    // 4. 全部 7 个模块都隐藏时：兜底空态防白屏，告警框与异常提醒条仍在
    run(C, 'saveHomePrefs({...homePrefs(), hidden: [...HOME_MOD_IDS]}); render("keep")');
    const vAllHid = el(C, "view").innerHTML;
    has(vAllHid, 'id="home-alerts"', "全部模块隐藏时告警框仍不可隐藏");
    has(vAllHid, 'class="card home-all-hidden"', "全部模块隐藏时应展示兜底引导卡防白屏");
    has(vAllHid, 'data-hact="reset-prefs"', "兜底卡应提供恢复本端默认按钮");

    // 5. 恢复本端默认 + 上下按钮调序 + sortBind 拖拽回调
    run(C, 'homeCustomAct("reset")');
    ok(run(C, 'isDefaultHomePrefs(homePrefs()) && ST.get(homePrefsKey("d"), null) === null'), "恢复默认应清除桌面端自定义键");
    run(C, 'homeCustomAct("up", {id: "hosts"})');
    ok(JSON.stringify(run(C, "homePrefs().order.slice(0, 4)")) === JSON.stringify(["kpi", "projects", "hosts", "tasks"]),
      "上移 hosts 后顺序应为 kpi/projects/hosts/tasks");
    // 模拟 sortBind drop(row, from=2(hosts), to=0)
    run(C, 'SORTS.find(x => x.handle === ".hcust-hd[data-hsort]").drop({}, 2, 0)');
    ok(run(C, "homePrefs().order[0] === 'hosts'"), "sortBind 拖拽 drop 应立刻更新模块顺序并重绘");

    // 6. 密度开关双向同步且与总览卡片共享同一份键
    run(C, 'homeCustomAct("host-mode", {v: "card"}); homeCustomAct("tl", {on: false})');
    ok(run(C, 'homeHostMode() === "card" && homeTlOpen() === false'), "抽屉修改密度应同步反映在 homeHostMode/homeTlOpen");
    clickOn(C, "[data-hact]", {hact: "tl-toggle"});
    ok(run(C, 'homePrefs().tlOpen === true') && el(C, "drwp").innerHTML.includes('data-hcm="tl" checked'),
      "点击任务卡按钮应与自定义抽屉实时双向同步");

    // 7. 关注置顶（星标）：项目与主机均排最前，点击星标不误触跳转，抽屉展示并可取消/清空；不区分桌面与手机端
    run(C, 'homeCustomAct("reset")');
    const beforeProj = [...el(C, "view").innerHTML.matchAll(/data-pid="([^"]+)"/g)].map(m => m[1]);
    ok(beforeProj[0] === "proj-a" && beforeProj[1] === "proj-b", "置顶前顺序应为 proj-a, proj-b：" + JSON.stringify(beforeProj));
    run(C, 'globalThis.__pinNav = 0; const _np = nav; nav = (...a) => { globalThis.__pinNav++; return _np(...a); };');
    const fakePin = {dataset: {hpin: "project", pinId: "proj-b"}, closest: sel => sel.includes("data-hpin") ? fakePin : sel.includes(".prow[data-go]") ? {dataset: {go: "#/p/proj-b"}} : null};
    fire(C, "click", fakePin);
    ok(run(C, "globalThis.__pinNav === 0"), "点击项目星标按钮不得误触 .prow[data-go] 跳页");
    const afterProj = [...el(C, "view").innerHTML.matchAll(/data-pid="([^"]+)"/g)].map(m => m[1]);
    ok(afterProj[0] === "proj-b" && afterProj[1] === "proj-a", "星标 proj-b 后应排在项目列表最前：" + JSON.stringify(afterProj));
    run(C, 'toggleHomePin("host", "srv-b")');
    const afterHost = [...el(C, "view").innerHTML.matchAll(/class="hrow[^"]*" data-hid="([^"]+)"/g)].map(m => m[1]);
    ok(afterHost[0] === "srv-b", "星标 srv-b 后应排在主机列表最前：" + JSON.stringify(afterHost));
    // 切到手机视口：星标置顶不区分端，仍然生效
    C.innerWidth = 375;
    run(C, 'render("keep")');
    ok(run(C, 'homePins().projects.includes("proj-b") && homePins().hosts.includes("srv-b")'), "星标置顶应跨桌面/手机端共享");
    const projBTitle = S.projects.find(p => p.id === "proj-b").title || "proj-b";
    has(el(C, "drwp").innerHTML, `项目：${projBTitle}`, "抽屉关注置顶区应列出已置顶项目");
    has(el(C, "drwp").innerHTML, "主机：", "抽屉关注置顶区应列出已置顶主机");
    // 越权/不存在的旧置顶 ID 不应出现在抽屉中
    run(C, 'saveHomePins({projects: ["proj-b", "secret-other-proj"], hosts: ["srv-b", "secret-host"]}); render("keep")');
    ok(!el(C, "drwp").innerHTML.includes("secret-other-proj") && !el(C, "drwp").innerHTML.includes("secret-host"),
      "抽屉不得渲染不可见或越权的置顶 ID");
    run(C, 'homeCustomAct("clear-pins")');
    ok(run(C, 'ST.get(homePinsKey(), null) === null'), "清空置顶应删除 homePins 存储键");
    C.innerWidth = 1200;

    // 8. 一次性平滑迁移 #789 临时单键（homeHostMode / homeTlOpen）并清盘旧键
    const M = accCtx(S, ADMIN_ME, "#/");
    run(M, 'ST.set("homeHostMode", {d: "card", m: "compact"}); ST.set("homeTlOpen", {d: false, m: true});');
    const migD = run(M, 'homePrefs("d")'), migM = run(M, 'homePrefs("m")');
    ok(migD.v === 1 && migD.hostMode === "card" && migD.tlOpen === false, "桌面端应无损迁入旧键：" + JSON.stringify(migD));
    ok(migM.v === 1 && migM.hostMode === "compact" && migM.tlOpen === true, "手机端应无损迁入旧键：" + JSON.stringify(migM));
    ok(run(M, 'ST.get("homeHostMode", null) === null && ST.get("homeTlOpen", null) === null'), "迁移完成后必须清除 #789 临时单键，杜绝双键");

    // 9. 账号隔离（管理员与普通用户键名独立）与恶意快照零 XSS
    const U = accCtx(ctx.OVU, ctx.OWNER_ME, "#/");
    ok(run(U, 'homePrefsKey("d")') !== run(C, 'homePrefsKey("d")'), "不同角色/账号偏好键必须隔离");
    const E = ovCtx(OVE, RRE, "#/");
    clean(drw(E, "#/home/custom"), "#790 恶意快照自定义抽屉");

    // 10. Codex 复审回归：
    // (a) P1：默认场景预设「实验聚焦」必须复用 defaultHomePrefs，不得维护双份默认定义
    ok(run(C, '(() => { let hits = 0; const orig = defaultHomePrefs; defaultHomePrefs = vp => { hits++; return orig(vp); }; const r = HOME_PRESETS.find(p => p.id === "focus").build("d"); defaultHomePrefs = orig; return hits === 1 && sameHomePrefs(r, defaultHomePrefs("d")); })()'),
      "实验聚焦预设 build 必须调用 defaultHomePrefs 唯一生成入口");

    // (b) P2：隐藏 tasks / projects 时，点击指向隐藏模块的 KPI 应先自动恢复模块再定位，悬停提示同步说明
    run(C, 'saveHomePrefs({...defaultHomePrefs("d"), hidden: ["tasks", "projects"]}); render("keep")');
    const vHidKpi = el(C, "view").innerHTML;
    ok(!vHidKpi.includes('id="hmod-tasks"') && !vHidKpi.includes('id="hmod-projects"'), "隐藏后不应渲染 tasks 与 projects");
    has(vHidKpi, "点击显示并定位到任务列表", "tasks 隐藏时 KPI 悬停应提示点击显示并定位");
    has(vHidKpi, "点击显示并定位到项目与调度", "projects 隐藏时 KPI 悬停应提示点击显示并定位");
    for (const mod of ["tasks", "projects"]) {
      const fakeKpi = {dataset: {hjump: `hmod-${mod}`}, closest: sel => sel === "[data-hjump]" ? fakeKpi : null};
      fire(C, "click", fakeKpi);
      ok(!run(C, "homePrefs().hidden").includes(mod) && el(C, "view").innerHTML.includes(`id="hmod-${mod}"`),
        `点击指向隐藏模块 ${mod} 的 KPI 应自动恢复显示该模块`);
    }

    // (c) P2：可置顶重排列表项（.prow / .hrow / .hc / .hpool / .hcust-chip）均须带基于实体 ID 的稳定 data-mk，morphKids 重排保持节点与焦点实体一致
    run(C, 'homeCustomAct("reset"); toggleHomePin("project", "proj-b"); toggleHomePin("host", "srv-b");');
    const vMk = el(C, "view").innerHTML;
    has(vMk, 'data-pid="proj-b" data-mk="p:proj-b"', "项目行须带稳定 data-mk");
    has(vMk, 'data-hid="srv-b" data-mk="hr:srv-b"', "紧凑主机行须带稳定 data-mk");
    run(C, 'setHomeHostMode("card"); render("keep")');
    has(el(C, "view").innerHTML, 'data-hcard="wall" data-mk="hc:srv-b"', "卡片主机须带稳定 data-mk");
    const dMk = drw(C, "#/home/custom");
    has(dMk, 'class="hcust-chip" data-mk="pin:p:proj-b"', "置顶项目芯片须带稳定 data-mk");
    has(dMk, 'class="hcust-chip" data-mk="pin:h:srv-b"', "置顶主机芯片须带稳定 data-mk");
    // 用最小 DOM 树直接喂 morphKids 验证：置顶 proj-b 后，原聚焦在 proj-b 按钮上的节点随行挪到首位，data-pin-id 不被改写成 proj-a
    const movedOk = run(C, `(() => {
      class N {
        constructor(tag, a = {}, k = []) {
          this.nodeType = 1; this.nodeName = tag.toUpperCase(); this._a = new Map(Object.entries(a));
          this.parentNode = null; this.kids = [];
          for (const c of k) { c.parentNode = this; this.kids.push(c); }
        }
        get id() { return this._a.get("id") || ""; }
        get attributes() { return [...this._a].map(([name, value]) => ({name, value})); }
        hasAttribute(n) { return this._a.has(n); }
        getAttribute(n) { return this._a.has(n) ? this._a.get(n) : null; }
        setAttribute(n, v) { this._a.set(n, String(v)); }
        removeAttribute(n) { this._a.delete(n); }
        get firstChild() { return this.kids[0] || null; }
        get nextSibling() { const p = this.parentNode; return p ? p.kids[p.kids.indexOf(this) + 1] || null : null; }
        insertBefore(n, ref) {
          if (n.parentNode) n.parentNode.kids.splice(n.parentNode.kids.indexOf(n), 1);
          n.parentNode = this;
          this.kids.splice(ref ? this.kids.indexOf(ref) : this.kids.length, 0, n);
          return n;
        }
        removeChild(n) { this.kids.splice(this.kids.indexOf(n), 1); n.parentNode = null; return n; }
      }
      const mkRow = (id, on) => new N("div", {class: on ? "prow pinned" : "prow", "data-pid": id, "data-mk": "p:" + id},
        [new N("button", {class: on ? "pin-btn on" : "pin-btn", "data-hpin": "project", "data-pin-id": id})]);
      const from = new N("div", {class: "prows"}, [mkRow("proj-a", false), mkRow("proj-b", false)]);
      const focusedBtn = from.kids[1].kids[0];
      const to = new N("div", {class: "prows"}, [mkRow("proj-b", true), mkRow("proj-a", false)]);
      morphKids(from, to);
      return from.kids[0].kids[0] === focusedBtn && focusedBtn.getAttribute("data-pin-id") === "proj-b";
    })()`);
    ok(movedOk, "morphKids 置顶重排后，原焦点按钮节点必须随 proj-b 移动到首位且保持 data-pin-id=proj-b");
  });

  t("overview", "#836 总览「任务」模块：占用时间线与任务列表独立开关（四组合、向后兼容、抽屉/卡头双向同步、KPI 恢复与主机页隔离）", () => {
    const S = clone(OV);
    const C = accCtx(S, ADMIN_ME, "#/");
    page(C, "#/");

    // 1. 组合一（默认两开）：时间线与运行/等待任务列表同时渲染，卡头带双快捷按钮
    ok(run(C, "homeTlOpen() === true && homeTaskListOpen() === true"), "默认偏好应同时开启 tlOpen 与 taskListOpen");
    const vBoth = el(C, "view").innerHTML;
    has(vBoth, 'id="hmod-tasks"', "两开态应渲染任务模块");
    has(vBoth, 'id="tlbox"', "两开态应渲染时间线绘图区");
    has(vBoth, 'data-hact="tl-toggle" aria-expanded="true"', "两开态应展示收起时间线按钮");
    has(vBoth, 'data-hact="tasklist-toggle" aria-expanded="true"', "两开态应展示收起列表按钮");
    has(vBoth, 'data-job="', "两开态应渲染运行中任务表");
    has(vBoth, '<div class="sub">等待</div>', "两开态应渲染等待中任务表");
    ok(run(C, "!!TLH"), "两开态应构建 TLH");

    // 2. 组合二（仅开时间线、关闭任务列表）：不渲染运行/等待表，保留时间线与卡头快捷按钮，且仅写入唯一 homePrefsKey
    clickOn(C, "[data-hact]", {hact: "tasklist-toggle"});
    const vTlOnly = el(C, "view").innerHTML;
    has(vTlOnly, 'id="hmod-tasks"', "仅时间线态应保留任务模块");
    has(vTlOnly, 'id="tlbox"', "仅时间线态应渲染时间线绘图区");
    ok(run(C, "!!TLH"), "仅时间线态应构建 TLH");
    has(vTlOnly, 'data-hact="tasklist-toggle" aria-expanded="false"', "仅时间线态按钮应切换为展开列表");
    ok(!vTlOnly.includes('data-job="') && !vTlOnly.includes('<div class="sub">等待</div>'),
      "关闭任务列表后不得渲染运行中或等待中任务表");
    ok(run(C, 'ST.get(homePrefsKey("d")).taskListOpen === false && ST.get(homePrefsKey("d")).tlOpen === true'),
      "仅时间线态应持久化在唯一 homePrefsKey(d)");
    has(vTlOnly, "点击定位到任务时间线", "仅开时间线时 KPI 悬停提示应准确指向任务时间线");

    // 3. 组合四（两项均关）：自动隐藏任务卡防空框，TLH 清空，抽屉同步反映状态
    clickOn(C, "[data-hact]", {hact: "tl-toggle"});
    const vNone = el(C, "view").innerHTML;
    ok(!vNone.includes('id="hmod-tasks"') && !vNone.includes('id="tlbox"') && !vNone.includes('data-job="'),
      "时间线与列表均关闭时应自动隐藏任务卡防空框");
    ok(run(C, "!TLH && homeTlOpen() === false && homeTaskListOpen() === false"), "两关态 TLH 必须为空且偏好双 false");
    has(vNone, "点击显示并定位到任务列表", "两子项全关时 KPI 悬停应提示点击显示并定位");

    // 打开自定义抽屉：确认独立双开关与任务模块行「时间线与列表均已关」标注
    const dNone = drw(C, "#/home/custom");
    clean(dNone, "#836 自定义总览抽屉两关态");
    has(dNone, 'data-hcm="tl"', "抽屉应提供占用时间线开关");
    has(dNone, 'data-hcm="task-list"', "抽屉应提供任务列表（在跑/等待）开关");
    has(dNone, "时间线与列表均已关", "两子项全关且任务模块未隐藏时应在模块行给出提示");
    ok(!dNone.includes('data-hcm="tl" checked') && !dNone.includes('data-hcm="task-list" checked'),
      "两关态抽屉两个开关均应处于关闭状态");

    // 4. 组合三（仅开任务列表、关闭时间线）：抽屉打开 task-list，实时预览仅渲染列表并跳过时间线 DOM/TLH
    run(C, 'homeCustomAct("task-list", {on: true})');
    const vListOnly = el(C, "view").innerHTML;
    has(vListOnly, 'id="hmod-tasks"', "仅列表态应渲染任务模块");
    ok(!vListOnly.includes('id="tlbox"') && run(C, "!TLH"), "仅列表态必须跳过时间线 DOM 与 TLH");
    has(vListOnly, 'data-job="', "仅列表态应渲染运行中任务表");
    has(vListOnly, '<div class="sub">等待</div>', "仅列表态应渲染等待中任务表");
    has(vListOnly, 'data-hact="tl-toggle" aria-expanded="false"', "仅列表态应展示展开时间线按钮");
    has(vListOnly, 'data-hact="tasklist-toggle" aria-expanded="true"', "仅列表态应展示收起列表按钮");
    has(el(C, "drwp").innerHTML, 'data-hcm="task-list" checked', "抽屉任务列表开关应同步为勾选");

    // 5. KPI 点击恢复：两子项全关时点运行/等待 KPI 应经唯一 homeCustomAct("vis") 自动恢复两项并重新渲染 #hmod-tasks
    run(C, 'homeCustomAct("task-list", {on: false})');
    ok(!el(C, "view").innerHTML.includes('id="hmod-tasks"'), "再次两关后应隐藏任务卡");
    run(C, 'globalThis.__hcmVis836 = []; const _hcmOrig = homeCustomAct; homeCustomAct = (a, d) => { globalThis.__hcmVis836.push([a, d]); return _hcmOrig(a, d); };');
    const fakeKpi = {dataset: {hjump: "hmod-tasks"}, closest: sel => sel === "[data-hjump]" ? fakeKpi : null};
    fire(C, "click", fakeKpi);
    const visCalls = run(C, 'const r = globalThis.__hcmVis836; homeCustomAct = _hcmOrig; r');
    ok(visCalls.length === 1 && visCalls[0][0] === "vis" && visCalls[0][1]?.id === "tasks" && visCalls[0][1]?.on === true,
      "KPI 恢复任务卡必须复用唯一 homeCustomAct(\"vis\", {id: \"tasks\", on: true})：" + JSON.stringify(visCalls));
    ok(run(C, "homeTlOpen() === true && homeTaskListOpen() === true") && el(C, "view").innerHTML.includes('id="hmod-tasks"'),
      "两子项全关时点击运行/等待 KPI 应自动恢复显示任务卡");

    // 6. 模块联动：隐藏 tasks 后打开任一子开关应自动取消隐藏；或两关+隐藏后点开 tasks 模块应恢复两项
    run(C, 'homeCustomAct("vis", {id: "tasks", on: false})');
    ok(run(C, 'homePrefs().hidden.includes("tasks")'), "tasks 应进入 hidden");
    run(C, 'homeCustomAct("task-list", {on: true})');
    ok(!run(C, 'homePrefs().hidden.includes("tasks")') && el(C, "view").innerHTML.includes('id="hmod-tasks"'),
      "在抽屉开启任务列表开关时应自动取消 tasks 隐藏以实时预览");
    run(C, 'saveHomePrefs({...homePrefs(), hidden: ["tasks"], tlOpen: false, taskListOpen: false}); render("keep")');
    run(C, 'homeCustomAct("vis", {id: "tasks", on: true})');
    ok(run(C, "homeTlOpen() === true && homeTaskListOpen() === true") && el(C, "view").innerHTML.includes('id="hmod-tasks"'),
      "重新打开 tasks 模块且两子项全关时应自动恢复双开防空框");

    // 7. 3 档预设与「恢复本端默认」均同步覆盖 taskListOpen
    run(C, 'homeCustomAct("task-list", {on: false})');
    ok(run(C, 'matchHomePreset(homePrefs()) === ""'), "关闭任务列表后不应再命中默认预设");
    run(C, 'homeCustomAct("preset", {id: "ops"})');
    ok(run(C, 'homePrefs().taskListOpen === true && homePrefs().tlOpen === true'), "全局运维预设应同步恢复 taskListOpen=true");
    run(C, 'homeCustomAct("task-list", {on: false})');
    run(C, 'homeCustomAct("preset", {id: "minimal"})');
    ok(run(C, 'homePrefs().taskListOpen === true && homePrefs().tlOpen === false'), "极简盯屏预设应同步恢复 taskListOpen=true 且 tlOpen=false");
    run(C, 'homeCustomAct("task-list", {on: false})');
    run(C, 'homeCustomAct("reset")');
    ok(run(C, 'isDefaultHomePrefs(homePrefs()) && homePrefs().taskListOpen === true && homePrefs().tlOpen === true'),
      "恢复本端默认应同步恢复 taskListOpen=true");

    // 8. 向后兼容缺 taskListOpen 的存量 localStorage，且 PC/手机端按 860px 断点独立保存
    run(C, 'ST.set(homePrefsKey("d"), {v: 1, order: [...HOME_MOD_IDS], hidden: [], hostMode: "compact", tlOpen: false});');
    ok(run(C, 'homePrefs("d").tlOpen === false && homePrefs("d").taskListOpen === true'),
      "旧 localStorage 缺 taskListOpen 时必须缺省回落为 true");
    C.innerWidth = 375;
    run(C, 'setHomeTaskListOpen(false); render("keep")');
    ok(run(C, 'homePrefs("m").taskListOpen === false && homePrefs("d").taskListOpen === true'),
      "手机端关闭任务列表不得污染桌面端偏好");
    C.innerWidth = 1200;

    // 9. 主机详情页（showHost=false）不受总览 taskListOpen/tlOpen 隐藏影响
    run(C, 'saveHomePrefs({...defaultHomePrefs("d"), tlOpen: false, taskListOpen: false});');
    const hostHtml = page(C, "#/host/srv-a");
    has(hostHtml, 'id="tlbox"', "主机详情页不受总览 tlOpen=false 影响，应始终展示时间线");
    has(hostHtml, 'data-job="', "主机详情页不受总览 taskListOpen=false 影响，应始终展示任务列表");
    ok(!hostHtml.includes('data-hact="tasklist-toggle"'), "主机详情页不应渲染总览专属收起列表按钮");
  });

  t("overview", "#859 算力池页与总览页统一 6 列排队表：池级去重、管理员/普通用户双视角、匿名他人排队零泄露、默认前 8 条折叠展开", () => {
    const mkPoolItems = (nExtra = 0) => [
      {kind: "queue", project: "proj-a", name: "pool_head_excl", root: "/data/me/proj-a/ps", queue: "jobs/s.txt", link: "proj-a",
       host: null, est_host: "srv-a", shared: "shared", backlog: false, gpu_n: 2, excl: "gpu",
       state: "excl", why: "独占：等卡 0 腾空", since: NOW - 40 * 60, start: NOW + 25 * 60,
       pos: {n: 1, ratio: 0.4, barrier: true}, pool_rank: 1},
      {kind: "queue", project: "proj-b", name: "pool_other_secret", root: "/data/bob/proj-b/ps", queue: "jobs/secret.txt", link: "proj-b",
       host: null, est_host: null, shared: "shared", backlog: false, gpu_n: 4, excl: "host",
       state: "vram", why: "显存不够：/data/bob/secret_ckpt", since: NOW - 20 * 60, start: NOW + H,
       pos: {n: 1, ratio: 0.8, barrier: false}, pool_rank: 2},
      // 回归 P1：未绑定主机（host: null）且尚无预计开跑时刻（start: null）、无 stuck 的正常积压项不得触发 stuckWhy TypeError
      {kind: "queue", project: "proj-a", name: "pool_unscheduled_bl", root: "/data/me/proj-a/ps", queue: "jobs/s.txt", link: "proj-a",
       host: null, est_host: null, shared: "shared", backlog: true, gpu_n: 1, excl: null,
       state: "backlog", why: "共享队列待认领", since: null, start: null, pos: null, pool_rank: 3},
      ...Array.from({length: nExtra}, (_, i) => ({
        kind: "queue", project: "proj-a", name: `pool_extra_${i}`, root: "/data/me/proj-a/ps", queue: "jobs/s.txt", link: "proj-a",
        host: null, est_host: null, shared: "shared", backlog: true, gpu_n: 1, excl: null,
        state: "backlog", why: "共享队列待认领", since: null, start: NOW + (2 + i) * H, pos: null, pool_rank: 4 + i,
      })),
      {kind: "queue", project: "proj-a", name: "pool_dep_broken", root: "/data/me/proj-a/ps", queue: "jobs/s.txt", link: "proj-a",
       host: "srv-a", est_host: null, shared: null, backlog: false, gpu_n: 0, excl: null,
       dep: "failed", state: "dep_fail", why: "等 prep_x 跑成功，但它失败了", since: NOW - 10 * 60, start: null, pos: null, pool_rank: null},
    ];

    // 1. 管理员视角：算力池页展示「排队中（共 12）」+ 6 列排队表，默认折叠前 8 条（异常阻塞行 pool_dep_broken 自动钉住可见），支持展开/收起；
    //    总览页按池去重（含池外借来代领机 srv-aid 的共享等待项）且与池页顺位一致（#1/#2，不再因两台成员机 pos.n 同为 1 错显 #1/#1）
    const SA = clone(OV);
    const p0 = SA.pool.pools[0];
    p0.hosts = [
      {id: "srv-a", label: "主卡 1", online: true, returned: false, gpus: 2, free_gpus: 0, running: 2, queued: 3},
      {id: "srv-b", label: "借 OWNER", online: true, returned: false, gpus: 1, free_gpus: 0, running: 1, queued: 2},
    ];
    SA.hosts.forEach(h => { if (h.id === "srv-a" || h.id === "srv-b") { h.pool_id = p0.id; h.pool_label = p0.label; } });
    // 两台成员机 + 1 台池外代领借用机 srv-aid 都报告共享队头 pool_head_excl，外加 srv-aid 自己的非共享任务 aid_local_job
    const dupW = {kind: "queue", project: "proj-a", name: "pool_head_excl", root: "/data/me/proj-a/ps", queue: "jobs/s.txt", shared: p0.id,
      gpu_n: 2, excl: "gpu", state: "excl", why: "独占：等卡 0 腾空", since: NOW - 40 * 60, start: NOW + 25 * 60, pos: {n: 1, barrier: true}};
    const aidHost = clone(SA.hosts[1]);
    aidHost.id = "srv-aid"; aidHost.label = "池外代领"; aidHost.pool_id = null; aidHost.pool_label = null;
    aidHost.status.running = [];
    aidHost.status.waiting = [
      {...dupW, code: "pool_hold_other", why: "由主机 srv-a 预约排空"},
      {kind: "queue", project: "proj-a", name: "aid_local_job", root: "/data/me/proj-a/local", queue: "jobs/local.txt",
       gpu_n: 1, state: "vram", why: "显存不够", since: NOW - 5 * 60, start: NOW + 30 * 60, pos: {n: 1, barrier: false}},
    ];
    SA.hosts.push(aidHost);
    SA.hosts[0].status.waiting = [dupW];
    SA.hosts[1].status.waiting = [dupW];
    p0.queue = {lists: 2, claims: {"srv-a": 2}, backlog: 10, items: mkPoolItems(8)};

    const CA = accCtx(SA, ADMIN_ME, "#/pool");
    run(CA, 'CO = {}; const g0 = ST.get, s0 = ST.set; ST.get = (k, d) => k === "cardOpen" ? CO : g0(k, d); ST.set = (k, v) => k === "cardOpen" ? (CO = v) : s0(k, v)');
    const poolAdm = page(CA, "#/pool");
    clean(poolAdm, "#859 管理员算力池页");
    has(poolAdm, '<div class="pq-sec">', "池卡应渲染排队面板");
    has(poolAdm, "排队中", "池卡排队标题");
    has(poolAdm, "共 12", "管理员池卡排队总数");
    has(poolAdm, "#1 <span class=\"badge b-warn\">屏障</span>", "排位与屏障");
    has(poolAdm, "pool_head_excl", "管理员可见任务名");
    has(poolAdm, "pool_other_secret", "管理员可见他人任务名");
    has(poolAdm, "pool_unscheduled_bl", "无预计时刻且未绑定主机的正常积压行应安全渲染不崩溃");
    has(poolAdm, '<span class="badge b-mute w-cap num">2卡</span>', "卡数胶囊");
    has(poolAdm, '<span class="badge b-warn w-cap">独占整机</span>', "独占整机胶囊");
    has(poolAdm, '<span class="badge b-mute w-cap">纯CPU</span>', "纯 CPU 胶囊");
    has(poolAdm, `<span class="mut">预计</span> ${run(CA, 'esc(hostShort(D.hosts.find(h => h.id === "srv-a")))')}`, "预计落机主机");
    has(poolAdm, '<td class="nw sm mut">池内自动</td>', "池内自动落机");
    has(poolAdm, '<span class="badge b-warn">等独占排空</span>', "状态短标签");
    has(poolAdm, '<span class="badge b-bad">依赖失败</span>', "异常阻塞红标");
    has(poolAdm, "pool_dep_broken", "超过 8 条折叠时异常阻塞行应自动钉住可见");
    ok(!poolAdm.includes("pool_extra_7"), "超过 8 条时后排积压默认折叠");
    has(poolAdm, `data-tkopen="pq:${p0.id}"`, "一键展开按钮");
    clickOn(CA, "[data-tkopen]", {tkopen: `pq:${p0.id}`});
    has(el(CA, "view").innerHTML, "pool_extra_7", "展开后所有 12 条应全部可见");
    // 总览页按池去重（含池外代领机 srv-aid），同时保留 srv-aid 非共享本地等待任务 aid_local_job；
    // 且总览页里 pool_other_secret（pos.n=1, pool_rank=2）必须与池页一致显示 #2 而非重复 #1
    const homeAdm = page(CA, "#/");
    clean(homeAdm, "#859 管理员总览页");
    ok((homeAdm.match(/class="w-nm">pool_head_excl</g) || []).length === 1, "总览页共有池共享排队任务（含池外代领机）应去重只出现 1 行");
    has(homeAdm, "aid_local_job", "池外代领机自己的非共享等待任务应完整保留");
    has(homeAdm, "pool_unscheduled_bl", "总览页无预计时刻且未绑定主机的共享积压行应安全渲染");
    const mRank2 = homeAdm.match(/<tr data-mk="[^"]*pool_other_secret"><td[^>]*>#(\d+)/);
    ok(mRank2 && mRank2[1] === "2", `总览池级排队项应使用 pool_rank (#2) 而非本机 pos.n (#1)：${mRank2 && mRank2[0]}`);

    // 2. 普通用户视角：他人排队匿名显示「他人排队」+ 卡数/独占 + 安全短状态，绝不泄露他人明细且不误归为队列受阻、不误告警；
    //    池外代领机 srv-aid 上的匿名共享等待项（shared: p0.id）也须与池队列去重不双计
    const SU = clone(SA);
    SU.pool.pools[0].queue.items = [
      {other: true, kind: "queue", project: null, name: null, gpu_n: 2, excl: "gpu", state: "excl",
       why: "等待独占资源排空", since: NOW - 40 * 60, start: NOW + 25 * 60, pos: {n: 1, barrier: true}, shared: p0.id, est_host: "srv-a", pool_rank: 1},
      {kind: "queue", project: "proj-a", name: "my_pool_task", root: "/data/me/proj-a/ps", queue: "jobs/s.txt", link: "proj-a",
       host: null, est_host: null, shared: p0.id, backlog: false, gpu_n: 1, excl: null, state: "vram",
       why: "显存不够：要 24 GiB", since: NOW - 15 * 60, start: NOW + 50 * 60, pos: {n: 2, barrier: false, behind: [null, "他人任务"]}, pool_rank: 2},
      {other: true, kind: "queue", project: null, name: null, gpu_n: 4, excl: "host", state: "backlog",
       why: "共享队列待认领排队", since: null, start: null, pos: null, shared: p0.id, backlog: true, pool_rank: 3},
    ];
    SU.hosts[0].status.waiting = [
      {other: true, kind: "queue", project: null, name: null, gpu_n: 2, excl: "gpu", state: "excl", shared: p0.id,
       why: "等待独占资源排空", since: NOW - 40 * 60, start: NOW + 25 * 60, pos: {n: 1, barrier: true}},
      {kind: "queue", project: "proj-a", name: "my_pool_task", root: "/data/me/proj-a/ps", queue: "jobs/s.txt", link: "proj-a", shared: p0.id,
       gpu_n: 1, excl: null, state: "vram", why: "显存不够：要 24 GiB", since: NOW - 15 * 60, start: NOW + 50 * 60, pos: {n: 2, barrier: false, behind: [null, "他人任务"]}},
    ];
    SU.hosts[1].status.waiting = [];
    SU.hosts[2].status.waiting = [
      {other: true, kind: "queue", project: null, name: null, gpu_n: 2, excl: "gpu", state: "excl", shared: p0.id,
       why: "等待独占资源排空", since: NOW - 40 * 60, start: NOW + 25 * 60, pos: {n: 1, barrier: true}},
      {kind: "queue", project: "proj-a", name: "aid_local_job", root: "/data/me/proj-a/local", queue: "jobs/local.txt",
       gpu_n: 1, state: "vram", why: "显存不够", since: NOW - 5 * 60, start: NOW + 30 * 60, pos: {n: 1, barrier: false}},
    ];
    const USER_ME = {name: "alice", role: "user", admin: false, ops: false, write: true, own: ["proj-a"], hosts: ["srv-a", "srv-b", "srv-aid"], pools: [p0.host_id], pool_member: true};
    const CU = accCtx(SU, USER_ME, "#/pool");
    const poolUser = page(CU, "#/pool");
    clean(poolUser, "#859 普通用户算力池页");
    has(poolUser, "共 3 · 本人 1 / 他人 2", "普通用户池卡排队标题应分本人与他人计数");
    has(poolUser, "他人排队", "普通用户应看到匿名他人排队占位");
    has(poolUser, "my_pool_task", "普通用户本人任务应完整展示");
    has(poolUser, "等待独占资源排空", "匿名行悬停仅含安全通用短文案");
    ok(!poolUser.includes("pool_other_secret") && !poolUser.includes("secret_ckpt"), "普通用户视图严禁泄露他人任务明细");
    const homeUser = page(CU, "#/");
    clean(homeUser, "#859 普通用户总览页");
    has(homeUser, "他人排队", "总览页应展示普通用户前方匿名占位行");
    has(homeUser, "aid_local_job", "普通用户总览应保留池外代领机非共享本地任务");
    ok((homeUser.match(/>他人排队</g) || []).length === 2, "普通用户总览池外代领机匿名共享等待项应去重不双计（仅保留池内 2 条匿名行）");
    ok(!homeUser.includes("队列受阻"), "匿名等待项（other:true, name:null）不得误归为队列受阻");
    const userAlerts = run(CU, "alertsOf(D.hosts[0])");
    ok(!userAlerts.some(a => /null|undefined|他人排队/.test(a.msg)), "匿名等待项不得误触发主机告警");

    // 3. 截断回归：单池排队超 POOL_QUEUE_ITEMS_MAX（items_total=3000, items_truncated=true）时，总览 KPI、tasksCard 标题与等待表均保留真实总数并展示截断提示；算力池页普通用户角标语义一致
    const ST = clone(SA);
    ST.pool.pools[0].queue = {lists: 2, claims: {"srv-a": 2}, backlog: 2998, items: mkPoolItems(8), items_total: 3000, items_truncated: true};
    const CT = accCtx(ST, ADMIN_ME, "#/");
    const homeTrunc = page(CT, "#/");
    clean(homeTrunc, "#859 管理员总览截断总数");
    has(homeTrunc, "/ 3001 个任务", "总览 KPI 应显示截断前池排队总数 3000 + 池外本地任务 1 = 3001（不得误显 13）");
    has(homeTrunc, "明细仅显示前 13 条", "总览 KPI 副行应提示明细截断");
    has(homeTrunc, "等待 3001（仅显示前 13）", "总览 tasksCard 标题应显示截断前总数与明细条数");
    has(homeTrunc, "共 3000 条排队，快照仅保留前 12 条明细（另有 2988 条未载入）", "总览等待表底部应展示池截断提示行");
    const STU = clone(SU);
    STU.pool.pools[0].queue.items_total = 3000;
    STU.pool.pools[0].queue.items_truncated = true;
    const poolUserTrunc = page(accCtx(STU, USER_ME, "#/pool"), "#/pool");
    clean(poolUserTrunc, "#859 普通用户池页截断总数");
    has(poolUserTrunc, "共 3000（仅显示前 3：本人 1 / 他人 2）", "普通用户截断态标题角标应明确前 N 条中的本人/他人构成");

    // 4. 开放池成员机 + 同盘池外机同时认领 domain 共享清单：总览保留且去重只出现 1 行（不被 managedByPool 静默吞掉，也不按 3 台重复刷）
    const SD = clone(SA);
    const domW = {kind: "queue", project: "proj-a", name: "dom_shared_job", root: "/data/me/proj-a/dom", queue: "jobs/dom.txt", shared: "domain",
      gpu_n: 1, state: "vram", why: "显存不够", since: NOW - 120, start: NOW + 600, pos: {n: 1, barrier: false}};
    SD.hosts[0].status.waiting.push(domW);
    SD.hosts[1].status.waiting.push(domW);
    SD.hosts[2].status.waiting.push(domW);
    const homeDom = page(accCtx(SD, ADMIN_ME, "#/"), "#/");
    clean(homeDom, "#859 开放池成员认领 domain 共享清单总览去重");
    ok((homeDom.match(/class="w-nm">dom_shared_job</g) || []).length === 1, "开放池成员与池外机同领 domain 共享任务时总览应保留且去重只出 1 行");

    // 5. 状态过期成员机（worker_up=false）直投等待标 stale=true：在算力池页与总览页均保留并标出「状态过期」
    const SS = clone(SA);
    SS.hosts[0].worker_up = false;
    SS.pool.pools[0].queue = {
      lists: 0, claims: {}, backlog: 0,
      items: [{kind: "queue", project: "proj-a", name: "stale_direct_only", root: "/data/me/proj-a/q", queue: "jobs/d.txt",
               link: "proj-a", host: "srv-a", est_host: null, shared: null, backlog: false, gpu_n: 1, excl: null,
               state: "vram", why: "显存不够", since: NOW - 3600, start: null, pos: {n: 1, barrier: false}, pool_rank: 1, stale: true}],
    };
    SS.hosts[2].status.waiting = [];
    const poolStale = page(accCtx(SS, ADMIN_ME, "#/pool"), "#/pool");
    const homeStale = page(accCtx(SS, ADMIN_ME, "#/"), "#/");
    has(poolStale, "stale_direct_only", "算力池页应保留状态过期成员机的最后已知直投等待");
    has(poolStale, "状态过期", "算力池页应标明过期等待项状态不新鲜");
    has(homeStale, "stale_direct_only", "总览页应保留状态过期成员机的最后已知直投等待");
    has(homeStale, "状态过期", "总览页应标明过期等待项状态不新鲜");

    // 6. 无排队态：保持单行轻量提示不占高度
    const SE = clone(SA);
    SE.pool.pools[0].queue = {lists: 1, claims: {"srv-a": 1}, backlog: 0, items: []};
    const poolEmpty = page(accCtx(SE, ADMIN_ME, "#/pool"), "#/pool");
    has(poolEmpty, "当前无排队任务 · 共享清单 1 条；认领中 srv-a 1 行", "有活跃共享清单但无排队时应展示单行轻量提示");
    ok(!poolEmpty.includes('<table class="waittbl'), "无排队时不应渲染空排队表");
  });
};
