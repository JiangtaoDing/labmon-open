// 项目管理抽屉（manage）、主机队列搬/移除登记与可用算力（reg）、归档与恢复（archive）检查。
"use strict";

module.exports = function register(ctx) {
  const {path, J, R, ok, t, ta, BAD, BADESC, raw, text, tips, clean, has, ovSrc, ovHtml, OV, OVE, OVS, RR, RRE, OVU, NOW, H, mkCtx, run, fire, ovCtx, el, side, drw, page, OWNER_ME, accCtx, O, P} = ctx;

  /* ---------- 项目的「管理」抽屉（#93） ---------- */
  // 只取抽屉（项目页的正文是 iframe，#view 里留着上一个路由的内容）
  t("manage", "路由：#/p/<id>/manage 是项目页加抽屉（同一页、换抽屉不记历史），id 里的 / 照样认；关掉回到项目页", () => {
    const r = run(O, 'route("#/p/a%2Fb/manage")'); ok(r.kind === "p" && r.id === "a/b" && r.drw.k === "proj" && r.drw.id === "a/b", JSON.stringify(r));
    ok(run(O, 'route("#/p/a%2Fb").drw') === undefined, "没有 /manage 的不开抽屉");
    ok(run(O, 'samePage(route("#/p/proj-a"), route("#/p/proj-a/manage"))'), "开抽屉该算同一页");
    page(O, "#/p/proj-a/manage"); ok(run(O, "DKEY") === "proj:proj-a", "抽屉没开：" + run(O, "DKEY"));
    run(O, "SAVED = history.replaceState; history.replaceState = (s, t, h) => { location.hash = h; }; closeDrw(); history.replaceState = SAVED");
    ok(O.location.hash === "#/p/proj-a", "关掉没回到项目页：" + O.location.hash);
    page(O, "#/p/proj-a"); ok(!run(O, "DKEY"), "回到项目页抽屉没收");
  });
  t("manage", "顶栏：项目页有「管理」（只在看板服务上），别的页没有", () => {
    has(page(O, "#/p/proj-a"), 'data-drw="#/p/proj-a/manage"', "项目页顶栏");
    ok(!page(O, "#/").includes("/manage"), "总览不该有「管理」");
    const F = mkCtx(ovSrc, OV, {hash: "#/p/proj-a", filename: "overview.js", protocol: "file:"});
    run(F, "render(true)");
    ok(!el(F, "top").innerHTML.includes("/manage"), "file:// 打开的离线页不该有「管理」");
  });
  t("manage", "主机与队列：每台主机一行（清单数按状态分），逐条折在「展开 N 条」里只读，项目页收起的不列；已归还的灰显、标没读到；没登记的单列“只显示”", () => {
    const b = drw(O, "#/p/proj-b/manage"), sec = b.slice(b.indexOf("主机与队列"), b.indexOf("<b>调度</b>"));
    const starts = [...sec.matchAll(/<div class="rg( rg-off)?">/g)].map(m => m.index);       // 每台主机一组
    const grp = h => { const k = sec.indexOf(`data-h="${h}"`), i = starts.filter(x => x < k).pop(); return k < 0 ? "" : sec.slice(i, starts.find(x => x > k)); };
    // srv-a：jobs/b.txt 车道 2 在跑（占位任务）、限定卡 0；jobs/bd.txt 空满 2 天已休眠，项目页已收起（quiet）：数进“跑完”，展开里不列并标含已休眠
    const a = grp("srv-a");
    has(a, 'href="#/host-drw/srv-a"'); has(a, 'data-drw="#/host-drw/srv-a"'); has(a, "2 条清单"); has(a, "1 在跑"); has(a, "1 跑完"); has(a, "展开 1 条"); has(a, "<b>车道 2</b>"); has(a, "限定卡 0");
    has(a, "另有 1 条已收起，不列（含 1 条已休眠）"); ok(!a.includes("jobs/bd.txt"), "项目页收起的清单不该列出");
    has(tips(a), "其中 1 条空满 2 天已自动休眠：worker 只检查清单文件是否变动，不读状态目录", "休眠登记提示（quiet 的 sleeping，#164）");
    ok(/<details class="dfold rg-q"><summary/.test(a), "逐条清单该折起来");
    // srv-b（借来的，短名“借 OWNER”）：jobs/b2.txt 在跑、jobs/b4.txt 刚登记（下一轮采集后显示）；停法 file:STOP
    const bb = grp("srv-b");
    has(bb, ">借 OWNER</a>"); has(bb, "下一轮采集后显示"); has(bb, "暂停时写停止文件 STOP"); has(bb, "1 在跑");
    ok(sec.indexOf('data-h="srv-b"') < sec.indexOf('data-h="srv-old2"'), "在用的该排在已归还的前面");
    // srv-old2 已归还、这轮没读到：灰显、写读的时刻；车道取项目快照（还有 3 个没跑 → 在等）；限定卡与登记时刻
    const o2 = grp("srv-old2");
    has(o2, 'class="rg rg-off"'); has(o2, "已归还 " + run(O, `ts(${NOW - 30 * H})`)); has(o2, "这轮没读到，用的是 " + run(O, `ts(${NOW - 600})`) + " 的");
    has(o2, "1 在等"); has(o2, "还有 3 个没跑"); has(o2, "暂停时优雅终止进程"); has(o2, "限定卡 0,1"); has(o2, "2026-11-08 10:00 登记");
    has(grp("srv-old3"), "1 跑完");
    // 项目配置写着 srv-b 的 jobs/b3.txt、哪台都没登记：只显示；srv-gone 的登记读不到：不算没登记，另写一句
    has(sec, "只显示（配置列着、未分配主机）1 条"); has(sec, "jobs/b3.txt"); ok(!sec.includes("jobs/b7.txt"), "读不到登记的车道不该进“只显示”");
    has(sec, "另有 1 条车道所在主机的登记读不到"); has(tips(sec), "srv-gone 车道 1");
    ok(!sec.includes("jobs/z.txt") && !sec.includes("jobs/q1.txt"), "别的项目的登记混进来了");
    ok(!sec.includes("labmon worker add") && !sec.includes("labmon host list"), "主机与队列不应再暴露裸 CLI 占位命令");
    has(sec, "由实验会话按上方可用算力范围提交");
    ok(!/data-reg="(mv|rm)" data-h="[^"]*" data-r=/.test(sec), "逐条的搬、移除该去掉了");
    clean(b, "proj-b 的抽屉");
    // proj-a：主机清单里已没有的 old-id 上的登记
    const pa = drw(O, "#/p/proj-a/manage"); has(pa, "主机清单里没有"); has(pa, "jobs/z.txt"); has(pa, "运行中 2 个"); has(pa, "还有 2 个没跑"); clean(pa, "proj-a 的抽屉");
  });
  t("manage", "主机与队列：对不上车道时在用主机按 worker 状态数（todo 里这条清单还会跑的、running）；没有登记数据、没有登记时各有说明", () => {
    const n = run(O, `regRow(D.regs[0], D.regs[0].queues[0], {id: "proj-a", lanes: []})`);
    has(n, "下一轮采集后显示"); has(n, "运行中 2 个");
    has(run(O, `regRow(D.regs[0], {root: "/data/me/none", jobs: "x.txt", project: "proj-b", empty: true}, {id: "proj-b", lanes: []})`), "空着");
    has(run(O, `regRow(D.regs[0], {root: "/data/me/none", jobs: "s.txt", project: "proj-b", empty: true, sleeping: true}, {id: "proj-b", lanes: []})`), "已休眠");
    ok(run(O, `regTally(D.regs[0], [{root: "/data/me/none", jobs: "x.txt", project: "proj-b", empty: true}], {id: "proj-b", lanes: []}).done`) === 1, "状态里 empty 的登记该算跑完");
    has(run(O, `regRow({host: "x", state: "returned"}, {root: "/r", jobs: "j.txt"}, {id: "p", lanes: []})`), "进度没读到");
    // 暂停、drain 的清单推演里没有（forecast 排除），todo 里照样列着：按 todo 数，不当成空着；todo 里也没有、又没标 empty 的说不出（Codex 审查 #105）
    run(O, `SAVEDT = D.hosts[0].status.todo; D.hosts[0].status.todo = [{project: "proj-b", root: "/data/me/proj-b/q2", queue: "jobs/b5.txt", jobs: ["x1", "x2", "x3"], held: "pause"}]`);
    const Q5 = `{root: "/data/me/proj-b/q2/", jobs: "jobs/b5.txt", project: "proj-b", empty: false}`, NQ = `{root: "/x", jobs: "jobs/none.txt", project: "proj-b", empty: false}`;
    has(run(O, `regRow(D.regs[0], ${Q5}, {id: "proj-b", lanes: []})`), "还有 3 个没跑");
    const ty = run(O, `regTally(D.regs[0], [${Q5}, ${NQ}], {id: "proj-b", lanes: []})`);
    ok(ty.wait === 1 && ty.unk === 1 && !ty.done, "todo 里还有的算在等、说不出的单列：" + JSON.stringify(ty));
    has(run(O, `tallyHtml(${JSON.stringify(ty)}, 2)`), "1 条没读到进度");
    has(run(O, `regRow(D.regs[0], ${NQ}, {id: "proj-b", lanes: []})`), "进度没读到");
    // 对上了车道、但项目探针没读到它（serve 给的 run、unfinished 是空值）：退回 worker 状态，按 todo 数（Codex 审查 #105）
    const LN = `{id: "proj-b", lanes: [{host: D.regs[0].host, root: "/data/me/proj-b/q2", queue: "jobs/b5.txt", label: "车道 9", run: null, unfinished: null}]}`;
    const mv = run(O, `regRow(D.regs[0], ${Q5}, ${LN})`);
    has(mv, "还有 3 个没跑"); has(mv, "车道 9");
    run(O, `SAVEDR = D.hosts[0].status.running; D.hosts[0].status.running = [{project: "proj-b", root: "/data/me/proj-b/q2", queue: "jobs/b5.txt", name: "x1"}]`);
    const mr = run(O, `regRow(D.regs[0], ${Q5}, ${LN})`);
    has(mr, "运行中 1 个"); has(mr, "还有 2 个没跑");
    run(O, "D.hosts[0].status.running = SAVEDR");
    run(O, "D.hosts[0].status.todo = SAVEDT");
    has(run(O, 'projRegSec({id: "nobody", lanes: []})'), "哪台主机上都没有登记这个项目的清单");
    const R = run(O, "JSON.stringify(D.regs)");
    has(run(O, 'delete D.regs; projRegSec(D.projects[0])'), "还没有登记数据"); run(O, `D.regs = ${R}`);
  });
  // 项目配置的一次输入（页面上 input / change 事件经 cfgInput 记进草稿）
  const cfIn = (C, k, v, p = "proj-a", how = "input") => run(C, `cfgInput({dataset: {cf: ${JSON.stringify(k)}, p: ${JSON.stringify(p)}}, value: ${JSON.stringify(v)}}, ${JSON.stringify(how)})`);
  const cfSec = h => h.slice(h.indexOf("<b>项目配置</b>"), h.indexOf("<b>归档这个项目</b>"));
  t("manage", "项目配置（#133）：控件一直显示、从现值起（没有「修改」）；档位与范围取 cfg.spec；只读的三块；计划项的进度、自动归出来的、没归组的；没改时没有保存条", () => {
    run(O, "CFE = Object.create(null); CFMSG = null");
    const sc = cfSec(drw(O, "#/p/proj-a/manage"));
    ok(!sc.includes('data-cfb="edit"'), "不该再有「修改」");
    has(sc, 'data-cf="title" data-p="proj-a" value="Alpha 实验" maxlength="60"');
    has(sc, 'data-cf="interval" data-p="proj-a" value="120" min="30" max="3600" step="1"'); has(sc, 'data-cf="hide_done_hours" data-p="proj-a" value="24" min="1" max="720" step="any"');
    ok(new RegExp(`class="cf-chip on" data-cfb="set:interval:120" data-p="proj-a"[^>]*>${run(O, `cfDur("interval", 120)`)}<span class="cf-dft">缺省</span>`).test(sc), "现值那档该亮、缺省那档标出");
    has(sc, 'data-cfb="set:interval:30"'); has(sc, 'data-cfb="set:hide_done_hours:168"'); has(sc, 'class="rhy"');
    // 取值范围、缺省取 cfg.spec（config.cfg_spec），页面不另抄一份
    run(O, "D.projects[0].cfg.spec.interval.lo = 45; D.projects[0].cfg.spec.interval.dft = 60");
    const s2 = cfSec(drw(O, "#/p/proj-a/manage")); has(s2, 'value="120" min="45" max="3600"'); ok(/data-cfb="set:interval:60"[^>]*>[^<]*<span class="cf-dft">缺省/.test(s2), "缺省档没跟着 spec");
    run(O, "D.projects[0].cfg.spec.interval.lo = 30; D.projects[0].cfg.spec.interval.dft = 120");
    // #396：移除暴露宿主机路径的 .idg 卡片与 monitor.toml 路径复制框，保留简洁说明（项目 id 已在抽屉副标题展示）
    ok(!sc.includes('class="idg"'), "项目配置顶部不应再渲染暴露宿主机路径的 .idg 卡片");
    ok(!sc.includes("/Users/me/.local/state/labmon/projects/proj-a/monitor.toml"), "项目配置不应暴露宿主机配置路径");
    ok(!sc.includes("/Users/me/.local/state/labmon/projects/proj-a/out"), "项目配置不应暴露宿主机输出目录");
    has(sc, "配置以看板为准，保存后自动同步给实验会话"); ok(!sc.includes("重启看板服务才生效"), "#161 后 id 与输出目录不再靠重启生效");
    // 计划项：写明的能改名、换色、排顺序，带这组的进度；自动归出来的名字与颜色只读、标「自动」，也能排顺序（#150）；没归组的另写
    has(sc, 'data-cf="g:0" data-p="proj-a" value="E1 主实验"'); has(sc, 'type="color" data-cf="gc:0" data-p="proj-a" value="#7F77DD"'); has(sc, "6 个 · 跑完 3 · ");
    has(sc, "失败 1"); has(sc, "在跑 1"); has(sc, "2 个 · 跑完 0"); has(sc, '<span class="gp-l">ext_</span>'); has(sc, ">自动</span>"); has(sc, "另有 2 个任务没归进任何组（名字里没有 _ 或 - 前缀）");
    has(sc, 'data-cfb="up:0" data-p="proj-a" class="cf-x" aria-label="上移" disabled', "第一项不能再上移"); has(sc, 'data-cfb="down:2" data-p="proj-a" class="cf-x" aria-label="下移" disabled');
    has(sc, 'data-cf="auto_groups" data-p="proj-a" checked');
    // 里程碑：日期框 + 可不填的时刻框 + 名字；告警：数字嵌在句子里，日志静默关着时置灰
    has(sc, 'type="date" data-cf="md:0" data-p="proj-a" value="2026-11-07"'); has(sc, 'type="time" data-cf="mt:0" data-p="proj-a" value=""'); has(sc, 'data-cf="mt:1" data-p="proj-a" value="12:00"');
    has(sc, 'data-cf="ml:1" data-p="proj-a" value="投稿截止"'); has(sc, 'class="mtl"');
    has(sc, 'data-cf="a:gpu_idle_util" data-p="proj-a" value="5"'); has(sc, "关着：不报"); ok(!/data-cf="logon"[^>]*checked/.test(sc), "log_silent_min 为 0 时开关该关着");
    has(sc, '<div class="cf-save" data-cfv="save"></div>', "没改动时保存条该空着"); ok(!sc.includes("锁定了采集间隔"), "没定死间隔的不该提示");
    // 启动参数定了间隔的：那一行整排置灰、写明；日志静默开着
    const sb = cfSec(drw(O, "#/p/proj-b/manage"));
    has(sb, "看板服务启动时锁定了采集间隔"); has(sb, 'class="fr off" data-f="interval"'); has(sb, 'data-cf="interval" data-p="proj-b" value="300" min="30" max="3600" step="1" aria-label="采集间隔（秒）" disabled');
    ok(/data-cf="logon" data-p="proj-b" checked/.test(sb), "日志静默开着"); has(sb, 'data-cf="a:log_silent_min" data-p="proj-b" value="30"'); has(sb, 'data-cf="auto_groups" data-p="proj-b" >');
    has(sb, "还没有计划项");
    ok(/@media \(max-width: 600px\) \{[^}]*\.rg, \.fr \{ grid-template-columns: minmax\(0, 1fr\); \}/.test(ovHtml), "窄屏抽屉的行该上下排");
    // 窄屏按钮占满一行只给行上的按钮，弹窗里的「换过去」「取消」不撑满（不然挤出弹窗）；没有名字的行（里程碑、计划项、告警）只有一列，不挤进名字那列
    has(ovHtml, ".rg-b > .popw > .btn { width: 100%"); has(ovHtml, ".dz-r > .pop-l > .popw > .btn { width: 100%"); ok(!/\n {2}\.(rg-b|dz-r) \.btn \{/.test(ovHtml), "窄屏的按钮规则别管到弹窗里");
    for (const f of ["title", "markers", "groups", "al-gpu", "al-stale", "al-log"]) ok(new RegExp(`class="fr wide" data-f="${f}"`).test(sc), f + " 该占整行");
  });
  t("manage", "项目配置：“数据过期”那行写实际门槛（cfg.stale，与 labmon wait 同一个），填的值小于下限时说明不起作用、不再标“易误报”；草稿改采集间隔或这项时跟着变（#141）", () => {
    run(O, "CFE = Object.create(null); CFMSG = null");
    const al = id => { const h = cfSec(drw(O, `#/p/${id}/manage`)); return text(h.slice(h.indexOf('data-f="al-stale"'), h.indexOf('data-f="al-log"'))); };
    has(al("proj-a"), "实际按 7 分钟：至少等 3 次采集（每 2 分钟）加 1 分钟，填的 5 分钟不起作用", "采集 2 分钟、填 5：" + al("proj-a"));
    ok(!/误报|约 [\d.]+ 次采集/.test(al("proj-a")), "旧说法还在：" + al("proj-a"));
    has(al("proj-b"), "实际按 6 分钟：填的 5 分钟加 1 分钟", "--interval 定死时按 monitor.toml 的间隔（cfg.stale.iv）：");
    run(O, "D.projects[0].cfg.stale.s = 999");                        // 没改草稿时直接用后端算好的
    has(al("proj-a"), "实际按 17 分钟"); run(O, "D.projects[0].cfg.stale.s = 420");
    cfIn(O, "a:stale_min", "10"); has(al("proj-a"), "实际按 11 分钟：填的 10 分钟加 1 分钟");
    run(O, `cfgAct("set:interval:300", "proj-a")`); has(al("proj-a"), "实际按 16 分钟：至少等 3 次采集（每 5 分钟）加 1 分钟，填的 10 分钟不起作用");
    cfIn(O, "a:stale_min", "1", "proj-b"); has(al("proj-b"), "实际按 4 分钟：至少等 3 次采集（每 1 分钟）");
    run(O, "CFE = Object.create(null)");
  });
  t("manage", "项目配置（#133）：打字只记草稿，改了的行标出、「原 X ↺」单项还原，保存条写改了几项与对照；档位、上下移、换色、加删里程碑；只交改了的项", () => {
    run(O, "CFE = Object.create(null); CFMSG = null");
    cfIn(O, "title", " 新标题 ");
    let f = cfSec(drw(O, "#/p/proj-a/manage"));
    ok(/class="fr wide dirty" data-f="title"/.test(f), "改了的行没标出"); has(f, "改了 <b>1</b> 项：标题"); has(f, "保存配置"); has(f, "原 「Alpha 实验」 ↺");
    ok(!cfSec(drw(O, "#/p/proj-b/manage")).includes("改了 <b>"), "草稿按项目各存一份");
    run(O, `cfgAct("undo:title", "proj-a")`); f = cfSec(drw(O, "#/p/proj-a/manage"));
    has(f, 'data-cf="title" data-p="proj-a" value="Alpha 实验"'); ok(!run(O, '"proj-a" in CFE'), "还原后没改动了，草稿该丢掉");
    run(O, `cfgAct("set:interval:300", "proj-a")`); cfIn(O, "a:gpu_idle_min", "30"); cfIn(O, "g:1", "消融 B"); cfIn(O, "gc:0", "#112233", "proj-a", "change");
    cfIn(O, "md:0", "2026-11-08"); run(O, `cfgInput({dataset: {cf: "auto_groups", p: "proj-a"}, checked: false}, "change")`);
    run(O, `cfgAct("down:0", "proj-a"); cfgAct("mdel:1", "proj-a"); cfgAct("madd", "proj-a")`); cfIn(O, "md:1", "2026-12-01"); cfIn(O, "mt:1", "18:30"); cfIn(O, "ml:1", "答辩");
    f = cfSec(drw(O, "#/p/proj-a/manage"));
    ok(f.indexOf('value="消融 B"') < f.indexOf('value="E1 主实验"'), "下移后顺序没变"); has(f, 'data-cf="ml:1" data-p="proj-a" value="答辩"'); has(f, 'data-cf="mt:1" data-p="proj-a" value="18:30"');
    ok(/class="cf-chip on" data-cfb="set:interval:300"/.test(f), "点的那档没亮"); has(f, "改了 <b>5</b> 项");
    run(O, `cfgAct("diff", "proj-a")`); f = cfSec(drw(O, "#/p/proj-a/manage"));
    has(f, '<pre class="cf-diff">'); has(f, "- interval = 120"); ok(!f.includes("/Users/me/.local/state/labmon"), "改动预览不应暴露宿主机路径"); has(f, "+ interval = 300"); has(f, "[[groups]] id = &quot;E1&quot;"); has(f, "+ color = &quot;#112233&quot;"); has(f, "收起改动");
    run(O, `SF = []; fetch = (u, o) => { SF.push([u, JSON.parse(o.body)]); return new Promise(() => {}); }; cfgAct("save", "proj-a")`);
    ok(run(O, "JSON.stringify(SF)") === JSON.stringify([["project/config", {project: "proj-a", set: {interval: "300", auto_groups: false, alerts: {gpu_idle_min: "30"},
      groups: [{id: "abl", label: "消融 B"}, {id: "E1", label: "E1 主实验", color: "#112233"}], markers: [{date: "2026-11-08", label: "开题"}, {date: "2026-12-01 18:30", label: "答辩"}]}}]]), run(O, "JSON.stringify(SF)"));
    has(drw(O, "#/p/proj-a/manage"), "正在保存…", "提交中按钮置灰");      // 回执要等 fetch 的 promise（check.js 同步跑，不等），这里直接放
    run(O, `CFE = Object.create(null); CFMSG = "改了 proj-a 的 monitor.toml"`); has(drw(O, "#/p/proj-a/manage"), "改了 proj-a 的 monitor.toml"); run(O, "CFMSG = null");
    // 日志静默的开关：打开取原值或 30
    run(O, `cfgInput({dataset: {cf: "logon", p: "proj-a"}, checked: true}, "change")`); has(cfSec(drw(O, "#/p/proj-a/manage")), 'data-cf="a:log_silent_min" data-p="proj-a" value="30"');
    run(O, `SF = []; cfgAct("save", "proj-a")`); ok(JSON.stringify(run(O, "SF[0][1].set")) === JSON.stringify({alerts: {log_silent_min: "30"}}), JSON.stringify(run(O, "SF")));
    run(O, "CFE = Object.create(null)");
  });
  t("manage", "计划项拖动排顺序（#146）：只从把手起拖，拖着时其余行让位、占位跟着落点走，松手按占位改草稿顺序；Esc、拖出列表、行被换掉都取消；拖着时定时刷新不重画；列表滚了落点跟着算", () => {
    run(O, "CFE = Object.create(null); CFMSG = null");
    const sc = cfSec(drw(O, "#/p/proj-a/manage"));
    has(sc, '<div class="gp-list"><div class="gp-row" data-f="g:0"', "写明的计划项包在一个列表里"); has(sc, '<span class="gp-hd" data-sort'); ok(!sc.includes("draggable"), "原生 drag 该删掉");
    has(sc, "按住 ⋮⋮ 拖动或 ↑↓ 排顺序");
    has(ovHtml, ".gp-hd[data-sort] { cursor: grab; touch-action: none;", "触屏从把手拖时不滚页面");
    // 列表 3 行：高 30、间距 4（每行占 34），列表顶在 100 - SCR（SCR 是滚过的距离）
    run(O, `D.projects[0].cfg.groups.push({id: "x3", label: "第三组", color: "#123456"}); SCR = 0;
      SL = document.createElement("div"); SL.getBoundingClientRect = () => ({left: 0, right: 400, top: 100 - SCR, bottom: 198 - SCR, width: 400, height: 98});
      SR = [0, 1, 2].map(i => { const r = document.createElement("div"); r.dataset = {gi: String(i), p: "proj-a"}; r.matches = s => s === ".gp-row[data-gi]"; r.closest = s => s === ".gp-row[data-gi]" ? r : null;
        r.getBoundingClientRect = () => ({left: 0, right: 400, top: 100 - SCR + 34 * i, bottom: 130 - SCR + 34 * i, width: 400, height: 30});
        r.hd = {closest: s => s === ".gp-hd[data-sort]" ? r.hd : s === ".gp-row[data-gi]" ? r : null, setPointerCapture() {}, releasePointerCapture() {}};
        return r; });
      SL.append(...SR);
      order = () => cfgEdit(D.projects[0]).v.groups.filter(g => !g.auto).map(g => g.id).join(",");
      ph = () => SL.children.find(x => x.className === "sort-ph");
      tf = () => SR.map(r => r.style.transform || "").join("|");`);
    const P = (type, tgt, x, y) => fire(O, type, tgt, {clientX: x, clientY: y, pointerId: 1, button: 0});
    const row = i => run(O, `SR[${i}]`), hd = i => run(O, `SR[${i}].hd`), S = k => run(O, `SORT && SORT.${k}`);
    ok(run(O, "order()") === "E1,abl,x3", run(O, "order()"));
    P("pointerdown", row(0), 50, 115); ok(run(O, "SORT") === null, "从行上别处按下不该起拖（点名字改名）");
    P("pointerdown", hd(0), 50, 115); P("pointermove", hd(0), 51, 117);
    ok(run(O, "SORT && !SORT.on && !ph() && !editing()"), "挪不到 4 像素不算拖");
    P("pointermove", hd(0), 50, 140);
    ok(S("on") && run(O, "editing()"), "拖着时 editing() 该为真"); ok(run(O, 'SR[0].classList.contains("sort-lift") && SR[1].classList.contains("sort-shift")'), "被拖的行该抬起、其余行该能让位");
    ok(S("to") === 0 && run(O, "ph().style.top") === "0px" && run(O, "SR[0].style.transform") === "translateY(25px)", `还没过下一行的中线：${S("to")} ${run(O, "ph().style.top")} ${run(O, "SR[0].style.transform")}`);
    P("pointermove", hd(0), 50, 150);
    ok(S("to") === 1 && run(O, "ph().style.top") === "34px" && run(O, "tf()") === "translateY(35px)|translateY(-34px)|", `过了第二行中线：第二行上移让位、占位挪到第二格：${S("to")} ${run(O, "ph().style.top")} ${run(O, "tf()")}`);
    ok(run(O, "PENDING = false; render(false); PENDING") === true, "拖着时定时刷新该挡下（记 PENDING），不换掉拖着的行");
    P("pointermove", hd(0), 50, 190);
    ok(S("to") === 2 && run(O, "ph().style.top") === "68px" && run(O, "tf()") === "translateY(75px)|translateY(-34px)|translateY(-34px)", `拖到最后：${S("to")} ${run(O, "ph().style.top")} ${run(O, "tf()")}`);
    P("pointermove", hd(0), 50, 115);
    ok(S("to") === 0 && run(O, "ph().style.top") === "0px" && run(O, "tf()") === "translateY(0px)||", `拖回原处，让位的行回去：${run(O, "tf()")}`);
    P("pointermove", hd(0), 50, 150); ok(S("to") === 1);
    run(O, "SCR = 34"); fire(O, "scroll", run(O, "document.body"));          // 指针不动、只滚了列表（滚轮、触控板）：不等下一次 pointermove（Codex 审查 #148）
    ok(S("to") === 2 && run(O, "SR[0].style.transform") === "translateY(69px)", `列表往上滚了一行、指针不动：落点跟着往下一格 ${S("to")} ${run(O, "SR[0].style.transform")}`);
    run(O, "SCR = 0"); fire(O, "scroll", run(O, "document.body")); ok(S("to") === 1, "滚回来落点跟着回来：" + S("to"));
    P("pointermove", hd(0), 50, 190); P("pointerup", hd(0), 50, 190);
    ok(run(O, "order()") === "abl,x3,E1", "松手该落在占位处：" + run(O, "order()"));
    ok(run(O, "SORT === null && !ph() && !editing() && tf() === '||' && !SR[0].classList.contains('sort-lift') && !SR[1].classList.contains('sort-shift')"), "松手后样式与占位该清掉");
    has(cfSec(drw(O, "#/p/proj-a/manage")), "改了 <b>1</b> 项：计划项", "落下只改草稿、进保存条");
    // Esc 取消：回原位，抽屉不跟着关
    P("pointerdown", hd(2), 50, 183); P("pointermove", hd(2), 50, 110); ok(S("to") === 0, "从第三行拖到最上：" + S("to"));
    fire(O, "keydown", run(O, "document.body"), {key: "Escape"});
    ok(run(O, "SORT === null && !ph() && tf() === '||'") && run(O, "order()") === "abl,x3,E1", "Esc 该取消拖动：" + run(O, "order()"));
    ok(run(O, "DKEY") === "proj:proj-a", "Esc 只取消拖动，不连带关抽屉");
    // 拖出列表：被拖的行变淡、占位收起，松手不改
    P("pointerdown", hd(0), 50, 115); P("pointermove", hd(0), 50, 190); ok(S("to") === 2);
    P("pointermove", hd(0), 520, 190);
    ok(S("out") && S("to") === 0 && run(O, "ph().hidden") && run(O, "SR[0].classList.contains('sort-out')") && run(O, "tf()").endsWith("||"), "拖出列表：落点回原位、占位收起");
    P("pointerup", hd(0), 520, 190); ok(run(O, "SORT === null") && run(O, "order()") === "abl,x3,E1", "拖出列表松手不该改顺序：" + run(O, "order()"));
    // 拖着时行被别的重画换掉了：取消
    P("pointerdown", hd(0), 50, 115); P("pointermove", hd(0), 50, 190); run(O, "SR[0].isConnected = false"); P("pointermove", hd(0), 50, 191);
    ok(run(O, "SORT === null") && run(O, "order()") === "abl,x3,E1", "行没了该取消");
    run(O, "D.projects[0].cfg.groups.pop(); CFE = Object.create(null)");
  });
  t("manage", "自动归出的计划项也能排顺序（#150）：和写明的同一个列表、有把手与 ↑↓；挪到写明的之间的（及排到别的自动组前面的）保存时写成 [[groups]]，末尾照原先后的留给自动归组；「看改动」列出新块", () => {
    run(O, "CFE = Object.create(null); CFMSG = null");
    let f = cfSec(drw(O, "#/p/proj-a/manage"));
    ok(/<div class="gp-row auto" data-f="g:2" data-gi="2" data-p="proj-a"><span class="gp-hd" data-sort/.test(f), "自动组该在同一个列表里、带把手");
    has(f, 'data-cfb="up:2" data-p="proj-a" class="cf-x" aria-label="上移"'); ok(!f.includes("保存后写明") && !f.includes('data-cf="g:2"'), "没挪时不写、名字只读");
    run(O, `cfgAct("up:2", "proj-a")`); f = cfSec(drw(O, "#/p/proj-a/manage"));
    ok(/<div class="gp-row auto new" data-f="g:1"[^]*?ext_[^]*?保存后写明/.test(f), "挪到写明的之间该标「保存后写明」"); has(f, "改了 <b>1</b> 项：计划项");
    run(O, `cfgAct("diff", "proj-a")`); f = cfSec(drw(O, "#/p/proj-a/manage"));
    for (const x of ["+ [[groups]]", "+ id = &quot;ext_&quot;", "+ label = &quot;ext_&quot;", "+ prefix = &quot;ext_&quot;", "+ color = &quot;#BA7517&quot;", "[[groups]] 顺序改成 <span class=\"a\">E1 主实验、ext_、消融</span>"]) has(f, x);
    run(O, `SF = []; fetch = (u, o) => { SF.push([u, JSON.parse(o.body)]); return new Promise(() => {}); }; cfgAct("save", "proj-a")`);
    ok(JSON.stringify(run(O, "SF[0][1].set")) === JSON.stringify({groups: [{id: "E1", label: "E1 主实验"}, {id: "ext_", label: "ext_", color: "#BA7517", auto: true}, {id: "abl", label: "消融"}]}), JSON.stringify(run(O, "SF")));
    // 挪回去：没改动，草稿丢掉
    run(O, `Object.assign(CFE["proj-a"], {busy: false, show: false}); cfgAct("down:1", "proj-a")`); cfSec(drw(O, "#/p/proj-a/manage")); ok(!run(O, '"proj-a" in CFE'), "挪回原处该没改动");
    // 两个自动组：后一个排到前一个前面，只写它（接在写明的末尾，不算换顺序）；末尾照原先后的 ext_ 留给自动归组
    run(O, `D.projects[0].groups = [...D.projects[0].groups, {id: "zz_", label: "zz_*", color: "#123123", auto: true, total: 1, done: 0, failed: 0, running: 1, queued: 0}]`);
    run(O, `cfgAct("up:3", "proj-a"); cfgAct("diff", "proj-a")`); f = cfSec(drw(O, "#/p/proj-a/manage"));
    ok(/data-f="g:2"[^]*?保存后写明[^]*?data-f="g:3"[^]*?>自动<\/span>/.test(f), "zz_ 该写、ext_ 不写"); has(f, "+ id = &quot;zz_&quot;"); ok(!f.includes("顺序改成") && !f.includes("&quot;ext_&quot;"), "只接在末尾不算换顺序");
    run(O, `SF = []; cfgAct("save", "proj-a")`);
    ok(JSON.stringify(run(O, "SF[0][1].set.groups")) === JSON.stringify([{id: "E1", label: "E1 主实验"}, {id: "abl", label: "消融"}, {id: "zz_", label: "zz_", color: "#123123", auto: true}]), JSON.stringify(run(O, "SF")));
    // 改着时新归出来的自动组：不进草稿，只读列在后面
    run(O, `CFE["proj-a"].busy = false; D.projects[0].groups = [...D.projects[0].groups, {id: "new_", label: "new_*", color: "#321321", auto: true, total: 1, done: 0, failed: 0, running: 0, queued: 1}]`);
    f = cfSec(drw(O, "#/p/proj-a/manage")); ok(/<div class="gp-row auto"><span class="gp-hd"><\/span>[^]*?new_\*/.test(f), "改着时新归出来的该只读列在后面");
    // 保存后快照里已是写明的（cfg.groups 有了、项目快照还标 auto）：不重复列
    run(O, `CFE = Object.create(null); D.projects[0].cfg.groups.push({id: "zz_", label: "zz_", color: "#123123"})`);
    ok(run(O, `cfgDraft(D.projects[0].cfg, D.projects[0]).groups.map(g => g.id + (g.auto ? "*" : "")).join(",")`) === "E1,abl,zz_,ext_*,new_*", run(O, `cfgDraft(D.projects[0].cfg, D.projects[0]).groups.map(g => g.id).join(",")`));
    run(O, `D.projects[0].cfg.groups.pop(); D.projects[0].groups = D.projects[0].groups.filter(g => !["zz_", "new_"].includes(g.id)); CFE = Object.create(null)`);
  });
  t("manage", "项目配置（#133）：当场校验改了的项（说法与范围同 config），出错的行标红、不能保存；服务端按 field 报的标到那一行；撤销；保存只交改过的项（Codex 审查 #128）", () => {
    run(O, "CFE = Object.create(null); CFMSG = null");
    cfIn(O, "interval", "5"); let f = cfSec(drw(O, "#/p/proj-a/manage"));
    has(f, 'class="fr dirty err" data-f="interval"'); has(f, "采集间隔要在 30–3600 秒之间"); ok(/<button class="btn pri" data-cfb="save" data-p="proj-a" disabled/.test(f), "有错时保存该置灰");
    run(O, `SF = []; fetch = (u, o) => { SF.push([u, JSON.parse(o.body)]); return new Promise(() => {}); }; cfgAct("save", "proj-a")`); ok(run(O, "SF.length") === 0, "有错还发了请求");
    cfIn(O, "interval", "90.5"); has(cfSec(drw(O, "#/p/proj-a/manage")), "采集间隔要填整数");
    cfIn(O, "g:0", ""); has(cfSec(drw(O, "#/p/proj-a/manage")), "名字不能空，最多 40 个字");
    run(O, `cfgAct("reset", "proj-a")`); f = cfSec(drw(O, "#/p/proj-a/manage")); ok(!run(O, '"proj-a" in CFE'), "撤销后草稿该丢掉"); has(f, 'data-cf="interval" data-p="proj-a" value="120"');
    // 服务端校验不过：带 field 的标到那一行，不带的写在保存条里；草稿留着
    cfIn(O, "refresh", "20"); run(O, `Object.assign(CFE["proj-a"], {err: "页面刷新改不了", field: "refresh"})`);
    f = cfSec(drw(O, "#/p/proj-a/manage")); has(f, 'class="fr dirty err" data-f="refresh"'); has(f, '<span class="cf-err">页面刷新改不了</span>'); has(f, 'data-cf="refresh" data-p="proj-a" value="20"');
    run(O, `Object.assign(CFE["proj-a"], {err: "monitor.toml 写不进去", field: null})`); has(cfSec(drw(O, "#/p/proj-a/manage")), '<div class="rn-err">monitor.toml 写不进去</div>');
    run(O, "CFE = Object.create(null)");
    // Codex 审查 #128：改着的时候快照里的配置被别处改了，保存只交草稿相对第一次输入时改过的项，不把别处的改动改回去
    cfIn(O, "title", "只改标题"); run(O, "D.projects[0].cfg = {...D.projects[0].cfg, interval: 60, groups: [...D.projects[0].cfg.groups].reverse()}");
    run(O, `SF = []; cfgAct("save", "proj-a")`);
    ok(run(O, "JSON.stringify(SF)") === JSON.stringify([["project/config", {project: "proj-a", set: {title: "只改标题"}}]]), run(O, "JSON.stringify(SF)"));
    run(O, "CFE = Object.create(null); D.projects[0].cfg = {...D.projects[0].cfg, interval: 120, groups: [...D.projects[0].cfg.groups].reverse()}");
    // Codex 审查 #136：文件里不带年份的里程碑（load 经 parse_time 认得）按 cfg 带的 ts 填日期框，改别的里程碑不被它挡住，提交时补上年份
    const M0 = run(O, "JSON.stringify(D.projects[0].cfg.markers)");
    run(O, `D.projects[0].cfg.markers[0] = {date: "11-07", label: "开题", ts: new Date(2026, 10, 7, 23, 59, 59).getTime() / 1000}`);
    f = cfSec(drw(O, "#/p/proj-a/manage")); has(f, 'type="date" data-cf="md:0" data-p="proj-a" value="2026-11-07"'); has(f, 'data-cf="mt:0" data-p="proj-a" value=""'); has(f, "<em>11-07</em>");
    cfIn(O, "ml:1", "截稿"); f = cfSec(drw(O, "#/p/proj-a/manage")); ok(!f.includes("要选日期"), "不带年份的里程碑被当成没选日期");
    run(O, `SF = []; cfgAct("save", "proj-a")`);
    ok(JSON.stringify(run(O, "SF[0][1].set")) === JSON.stringify({markers: [{date: "2026-11-07", label: "开题"}, {date: "2026-11-13 12:00", label: "截稿"}]}), JSON.stringify(run(O, "SF")));
    run(O, `CFE = Object.create(null); D.projects[0].cfg.markers = ${M0}`);
    // Codex 审查 #136：项目 id 叫 constructor、toString、__proto__ 的，草稿不读到原型上的东西，抽屉照样画、照样能改
    for (const id of ["constructor", "toString", "__proto__"]) {
      const h = run(O, `D.projects.push({...D.projects[1], id: ${JSON.stringify(id)}}); projCfgSec(D.projects.at(-1))`); has(h, `data-cf="title" data-p="${id}"`); has(h, '<div class="cf-save" data-cfv="save"></div>');
      cfIn(O, "title", "改一下", id); has(run(O, "projCfgSec(D.projects.at(-1))"), "改了 <b>1</b> 项：标题", id);
      run(O, `cfgAct("reset", ${JSON.stringify(id)}); D.projects.pop()`); ok(!Object.keys(run(O, "CFE")).length, id + " 的草稿没丢掉");
    }
    // file:// 打开的离线页：同一版面、控件全置灰，点了也不记草稿
    const F = mkCtx(ovSrc, OV, {hash: "#/p/proj-a/manage", filename: "overview.js", protocol: "file:"});
    run(F, "render(true)"); const fh = cfSec(run(F, 'document.getElementById("drwp").innerHTML'));
    const ins = [...fh.matchAll(/<input [^>]*data-cf="[^"]*"[^>]*>/g)].map(m => m[0]); ok(ins.length > 10 && ins.every(x => / disabled>$/.test(x)), "离线页的控件该全置灰：" + ins.find(x => !/ disabled>$/.test(x)));
    has(fh, "只读：离线页面不能保存修改，请在看板服务中调整"); ok(!fh.includes("保存配置"));
    run(F, `cfgAct("set:interval:300", "proj-a"); cfgInput({dataset: {cf: "title", p: "proj-a"}, value: "x"}, "input")`); ok(!Object.keys(run(F, "CFE")).length, "离线页记了草稿");
  });
  t("manage", "调度（可改，与调度卡同一套按钮与同一个「已用 / 应得」条 shareBar）；没有配置、调度数据时各有说明", () => {
    const a = drw(O, "#/p/proj-a/manage"), sa = a.slice(a.indexOf("<b>调度</b>"), a.indexOf("<b>项目配置</b>"));
    has(sa, "×1"); has(sa, "优先中（到 " + run(O, `tsNear(${NOW + 6 * H})`)); has(tips(sa), "所有主机（含之后加入的）"); ok(!sa.includes("总览的调度卡</a>"), "不该再让去总览改");
    has(sa, '<div class="flags"><span class="flag wcap">', "权重胶囊与「优先」「暂停」并列（#143）");
    has(sa, 'data-sch="wd" data-p="proj-a"', "权重 −"); has(sa, 'data-sch="wu" data-p="proj-a"', "权重 +"); ok(!sa.includes('data-sch="w"'), "权重不该再是弹窗按钮"); has(sa, 'data-sch="uf" data-p="proj-a"', "项目级优先：撤销优先"); has(sa, 'data-sch="p" data-p="proj-a"', "暂停按钮");
    ok(!sa.includes('data-p="proj-b"'), "只该有这一个项目的按钮");
    const bar = run(O, "shareBar(D.sched.projects[0])"); has(bar, 'class="due"'); has(sa, bar, "抽屉的份额条"); has(sa, "已用 / 应得（竖线）· 此刻占 1 张卡 · 排队 2 个");
    has(page(O, "#/"), bar, "调度卡的份额条该是同一个"); page(O, "#/p/proj-a/manage");
    // 点权重 +（#280）：不出弹窗、不锁按钮，立即乐观更新胶囊与份额条，350ms 防抖后发 POST /sched/weight；回执写在调度节
    run(O, `POP = null; SF = []; WTM = []; const _st2 = setTimeout; setTimeout = (f, ms) => { if (ms === W_DEBOUNCE_MS) { WTM.push(f); return WTM.length; } return _st2(f, ms); };
      fetch = (u, o) => { SF.push([u, JSON.parse(o.body)]); return new Promise(() => {}); }; schedAct("wu", "proj-a")`);
    ok(run(O, "POP") === null, "点权重不该再开弹窗");
    const pend = drw(O, "#/p/proj-a/manage");
    has(pend, "×1.5", "乐观更新立刻显示新值");
    ok(!/data-sch="wu" data-p="proj-a" aria-label="权重调高" disabled/.test(pend), "调整期间 + 不应锁死");
    has(pend, "/ 43%", "应得份额应随乐观权重立即联动（1.5 ÷ 3.5 ≈ 43%）");
    run(O, "WTM.pop()()");
    ok(run(O, "JSON.stringify(SF)") === JSON.stringify([["sched/weight", {project: "proj-a", weight: 1.5}]]), run(O, "JSON.stringify(SF)"));
    run(O, `SWB.clear(); WED = null; SMSG = "改好了"`); has(drw(O, "#/p/proj-a/manage"), "改好了"); run(O, "SMSG = null");
    const b = drw(O, "#/p/proj-b/manage"); has(b, "暂停中</span>（只在 "); has(tips(b), "主机页的「临时指令」撤销", "单独下的暂停悬停引导到主机页临时指令撤销"); ok(!tips(b).includes("labmon resume"), "悬停不应再暴露裸 CLI 命令");
    has(b, "×2");
    has(drw(O, "#/p/没有的项目/manage"), "看板服务里没有这个项目");
    const F = mkCtx(ovSrc, OV, {hash: "#/p/proj-a/manage", filename: "overview.js", protocol: "file:"});
    run(F, "render(true)"); const fh = run(F, 'document.getElementById("drwp").innerHTML');
    ok(!fh.includes("data-sch"), "file:// 打开的离线页不该有调度按钮"); ok(/>权重<\/span><b class="num">×1<\/b><\/span>/.test(fh), "离线页的权重胶囊只读、没有 −、+");
    const P = run(O, "JSON.stringify(D.projects[0].cfg)");
    has(run(O, "delete D.projects[0].cfg; projCfgSec(D.projects[0])"), "还没有配置摘要"); run(O, `D.projects[0].cfg = ${P}`);
    const S = run(O, "JSON.stringify(D.sched)");
    has(run(O, "D.sched = null; projSchedSec(D.projects[0])"), "还没有调度数据"); run(O, `D.sched = ${S}`);
  });
  t("manage", "恶意快照：抽屉里的登记、车道、配置都转义", () => {
    const E = ovCtx(OVE, RRE), h = drw(E, "#/p/evil/manage");
    clean(h, "evil 的抽屉"); has(h, "/r/" + BADESC); has(h, "加" + BADESC); has(h, "暂停时写停止文件 " + BADESC); has(h, "组" + BADESC); has(h, "g" + BADESC); has(h, "自" + BADESC); has(h, "题" + BADESC);
    ok(!raw(tips(h)), "悬停提示没转义");
  });
  /* ---------- 按主机搬、移除登记（#95，#121 改成按主机）与接上原来的项目 ---------- */
  t("reg", "抽屉每台主机一行（#133）：「换到其他主机」（只有一台能去时写它的名字）、「不用这台」；这项目在这台有任务在跑时置灰；悬停不写“登记”“整台”；主机页「队列」只读；file:// 打开的没有按钮", () => {
    const b = drw(O, "#/p/proj-b/manage"), sec = b.slice(b.indexOf("主机与队列"), b.indexOf("<b>调度</b>"));
    has(b, 'data-reg="mv" data-h="srv-old2" data-p="proj-b"'); has(b, 'data-reg="rm" data-h="srv-old3" data-p="proj-b"'); has(b, "换到其他主机"); has(b, ">换到 借 OWNER</button>"); has(b, ">不用这台</button>");
    ok(!/整台搬|从这台移除/.test(b), "旧按钮名还在"); ok(!/登记|整台/.test(tips(sec.replace(/<details[\s\S]*?<\/details>/g, ""))), "按钮与主机行的悬停不该写内部词：" + tips(sec));
    ok(/data-reg="rm" data-h="srv-a" data-p="proj-b" disabled/.test(b), "srv-a 上 proj-b 有任务在跑：「不用这台」该置灰"); has(tips(b), "有 1 个任务在跑：先暂停或等跑完");
    has(sec, 'class="rg-lg"'); has(sec, 'class="bar thin rg-bar"');
    ok(!/data-reg="rm" data-h="srv-old3" data-p="proj-b" disabled/.test(b), "没在跑的不该置灰");
    page(O, "#/host/srv-a"); run(O, `ST.get = (k, d) => k === "cardOpen" ? {"rec:host": 1} : k === "recTab" ? {host: "queues"} : d; render(true)`);
    const q = el(O, "view").innerHTML, qs = q.slice(q.indexOf("jobs/q1.txt"));
    has(qs, "运行中 2 个"); ok(!qs.includes(`data-reg="mv"`) && !qs.includes(`data-reg="rm"`), "主机页「队列」该只读"); has(qs, "在项目页的「管理」里");
    run(O, `ST.get = (k, d) => k === "cardOpen" ? {"rec:home": 1, "rec:host": 1} : k === "recTab" ? {home: RTAB, host: RTAB} : d`);
    const F = mkCtx(ovSrc, OV, {hash: "#/p/proj-b/manage", filename: "overview.js", protocol: "file:"});
    run(F, "render(true)"); ok(!run(F, 'document.getElementById("drwp").innerHTML').includes("data-reg"), "file:// 打开的离线页不该有搬、移除");
  });
  t("reg", "换到别的主机：能去的是同一 worker 目录的别的在用主机，借来的只给别的项目用的置灰；几台能去时弹窗里单选（写空几张卡、租期）；卡号不带、在跑的跑完再走；提交这台这项目的全部清单", () => {
    const to = run(O, `regTo(D.regs[0], "proj-a")`);           // srv-a 上的 proj-a：srv-b 借来只给 proj-b
    ok(to.length === 1 && to[0].id === "srv-b" && to[0].no, JSON.stringify(to));
    const tb = run(O, `regTo(D.regs.find(x => x.host === "srv-old2"), "proj-b")`);
    ok(tb.map(t => t.id).join() === "srv-a,srv-b" && !tb.some(t => t.no), "已归还主机上 proj-b 的登记该能搬到 srv-a、srv-b：" + JSON.stringify(tb));
    ok(run(O, `regTo({...D.regs[0], home: "/别的盘"}, "proj-a").length`) === 0, "worker 目录不同的不该列");
    run(O, `POP = null; regAct("mv", {h: "srv-old2", p: "proj-b"})`);
    const p = drw(O, "#/p/proj-b/manage"), pop = p.slice(p.indexOf('role="dialog"'));
    has(pop, 'type="radio" name="regto" data-regto="srv-a" checked'); has(pop, 'data-regto="srv-b"'); has(pop, "张卡"); ok(!pop.includes("<select"), "该是单选，不是下拉");
    has(pop, "1 条原来限定了 srv-old2（借 X） 的卡号，换过去不限"); has(pop, "把 <b>Beta 实验</b> 在 <b>srv-old2（借 X）</b> 上的 1 条清单改到哪台跑："); has(pop, "实验会话会收到一条消息"); has(pop, "换过去");
    const pin = pop.slice(0, pop.indexOf("pop-b")); ok(!/登记|整台/.test(text(pin)), "确认弹窗不该写内部词：" + text(pin));
    ok(run(O, "POP.to") === "srv-a", "缺省该选第一台能去的：" + run(O, "POP.to"));
    fire(O, "change", {dataset: {regto: "srv-b"}, classList: {contains: () => false}}); ok(run(O, "POP.to") === "srv-b", "点单选没换目标");
    has(drw(O, "#/p/proj-b/manage"), "没跑的到 <b>借 OWNER</b> 接着跑");
    run(O, `SF = []; fetch = (u, o) => { SF.push([u, JSON.parse(o.body)]); return new Promise(() => {}); }`);
    run(O, `POP = null; regAct("mv", {h: "srv-a", p: "proj-b"}); POP.to = "srv-b"; regAct("mvgo", {h: "srv-a", p: "proj-b"})`);
    const sent = run(O, "SF[0]");
    ok(sent[0] === "reg/move" && sent[1].to === "srv-b" && sent[1].items.map(i => i.jobs).join() === "jobs/b.txt,jobs/bd.txt" && sent[1].items.every(i => i.host === "srv-a" && i.project === "proj-b"),
      "整台搬该带这台这项目的全部登记（收起的也搬）：" + JSON.stringify(sent));
    run(O, `POP = null; SF = []; regAct("rm", {h: "srv-old3", p: "proj-b"})`);
    const rp = drw(O, "#/p/proj-b/manage"); has(rp, "经在用主机代办"); has(rp, "不再跑 <b>Beta 实验</b> 的 1 条清单"); ok(!/登记|整台/.test(text(rp.slice(rp.indexOf(`role="dialog"`), rp.indexOf("pop-b")))), "确认弹窗不该写内部词");
    run(O, `regAct("rmgo", {h: "srv-old3", p: "proj-b"})`);
    ok(JSON.stringify(run(O, "SF[0]")) === JSON.stringify(["reg/rm", {host: "srv-old3", home: "/data/me/labmon", project: "proj-b", items: [{root: "/data/me/proj-b/q8", jobs: "jobs/b8.txt"}]}]),
      "移除该成批发这台这项目的登记：" + JSON.stringify(run(O, "SF")));
    run(O, "POP = null");
  });
  t("reg", "#699 同盘域：两个项目各在一块盘上有域登记（登记视图里两项都叫 domain），各自的「撤回共享清单」都按自己项目那一项发，不取第一项", () => {
    const S = ovCtx(J("overview_shared.json"), RR);
    for (const [pid, home, jobs] of [["proj-a", "/data/me/labmon", "jobs/d.txt"], ["proj-b", "/data/other/labmon", "jobs/e.txt"]]) {
      const b = drw(S, `#/p/${pid}/manage`);
      has(b, `data-reg="rm" data-h="domain" data-p="${pid}"`); has(b, ">撤回共享清单</button>");
      run(S, `POP = null; SF = []; fetch = (u, o) => { SF.push([u, JSON.parse(o.body)]); return new Promise(() => {}); }`);
      run(S, `regAct("rm", {h: "domain", p: "${pid}"})`);
      ok(run(S, "POP && POP.id") === `domain\n${pid}`, `${pid}：点「撤回共享清单」该打开确认：` + JSON.stringify(run(S, "POP")));
      has(drw(S, `#/p/${pid}/manage`), "条同盘共享清单撤回");
      run(S, `regAct("rmgo", {h: "domain", p: "${pid}"})`);
      const sent = run(S, "SF[0]");
      ok(sent && sent[0] === "reg/rm" && sent[1].host === "domain" && sent[1].project === pid && sent[1].home === home && sent[1].items.map(i => i.jobs).join() === jobs,
        `${pid}：撤回该发自己项目那一项的清单：` + JSON.stringify(sent));
      run(S, "POP = null");
    }
    ok(run(S, `regTo(regOf("domain", "proj-b"), "proj-b").length`) === 0, "proj-b 的域在另一块盘上，那块盘上没有在用主机：没有能换去的");
    ok(run(S, `regOf("domain", "proj-b").home`) === "/data/other/labmon" && run(S, `regOf("srv-a", "proj-b").host`) === "srv-a", "regOf 域按项目取、别的按主机取");
  });
  t("reg", "接上原来的项目：这台没有登记时出现，上一台排第一、别的折叠，按项目分组，有没跑完的默认勾上，借来的只能勾给它用的项目", () => {
    const SV = run(O, "JSON.stringify([0, 1].map(i => [D.regs[i].queues, D.hosts[i].status.queues]))");
    ok(!run(O, 'hostPage("srv-a")').includes("接上原来的项目"), "有登记时不该出");
    run(O, "D.regs[0].queues = []; D.hosts[0].status.queues = []; ADOPT = null");
    const h = run(O, 'hostPage("srv-a")'), card = h.slice(h.indexOf("接上原来的项目"), h.indexOf("搬到这台") + 40);
    has(card, "上一台自用主机 <b>srv-old3</b>"); ok(card.indexOf("srv-old3") < card.indexOf("别的已归还主机上还有 2 条"), "上一台该排第一、别的折叠");
    has(card, "jobs/b9.txt"); has(card, "jobs/z.txt"); has(card, "Beta 实验");
    const sel = run(O, "ADOPT.sel"), id = (hh, r, j) => `${hh}\n${r}\n${j}`;
    ok(sel[id("srv-old2", "/data/me/proj-b/q9", "jobs/b9.txt")] === true, "还有没跑完的该默认勾上：" + JSON.stringify(sel));
    ok(sel[id("srv-old3", "/data/me/proj-b/q8", "jobs/b8.txt")] === false, "空着的不该勾");
    ok(sel[id("old-id", "/data/me/proj-a/z", "jobs/z.txt")] === false, "进度说不出的不该勾");
    has(card, "搬到这台（1 条）"); clean(card, "接上卡");
    has(run(O, 'adoptHint("srv-a")'), "上一台 srv-old3 上登记着 1 条队列"); ok(run(O, 'adoptHint("srv-b")') === "", "有登记的不该提示");
    // 借来的主机（只给 proj-b）：proj-a 的那条置灰、不算进去
    run(O, "D.regs[1].queues = []; D.hosts[1].status.queues = []; ADOPT = null");
    const hb = run(O, 'hostPage("srv-b")'); has(hb, "已归还的主机 <b>srv-old2（借 X）</b>"); has(tips(hb), "只给 proj-b 用"); ok(/data-adopt="old-id[^"]*"[^>]*disabled/.test(hb), "别的项目该置灰");
    run(O, `${SV}.forEach(([q, s], i) => { D.regs[i].queues = q; D.hosts[i].status.queues = s; }); ADOPT = null`);
    const F = mkCtx(ovSrc, OV, {hash: "#/", filename: "overview.js", protocol: "file:"});
    run(F, "D.regs[0].queues = []; D.hosts[0].status.queues = []"); ok(!run(F, 'hostPage("srv-a")').includes("接上原来的项目"), "file:// 打开的不该有接上卡");
  });
  t("reg", "恶意快照：换到、不用这台的弹窗与接上卡都转义", () => {
    const E = ovCtx(OVE, RRE);
    run(E, `regAct("mv", {h: "srv-a", p: "evil"})`);
    const a = run(E, `projRegSec(D.projects.find(p => p.id === "evil"))`); clean(a, "换到的弹窗"); ok(!raw(tips(a)), "悬停没转义"); has(a, 'class="pop');
    run(E, `POP = null; regAct("rm", {h: D.regs.find(y => y.host.startsWith("坏")).host, p: D.regs.find(y => y.host.startsWith("坏")).queues[0].project})`);
    const x = run(E, `(() => { const r = D.regs.find(y => y.host.startsWith("坏")); return regHostBtns(r, r.queues, {id: r.queues[0].project, lanes: []}); })()`); clean(x, "不用这台的弹窗"); has(x, "不再跑 <b>");
    run(E, "POP = null; D.regs[0].queues = []; D.hosts[0].status.queues = []; D.regs.at(-1).home = D.regs[0].home; ADOPT = null");
    const c = run(E, 'hostPage("srv-a")'); clean(c, "接上卡"); has(c, "坏" + BADESC);
  });
  t("reg", "项目可用算力（#357）：抽屉「主机与队列」上半区展示不限/指定范围、静态机与共有池勾选、借用机只读区、失效项清理、联动 regTo/adoptCard，且旧给项目用入口已删除", () => {
    const S = ovCtx(OV, RR);
    // 1. 旧「给项目用」卡片与函数已彻底删除
    run(S, "D.regs[0].queues = []; D.hosts[0].status.queues = []");
    ok(!run(S, 'hostPage("srv-a")').includes("给项目用"), "旧给项目用卡片应已删除");
    ok(run(S, 'typeof assignCard === "undefined" && typeof assignDrawer === "undefined" && typeof assignSrc === "undefined" && typeof assignAct === "undefined"'), "旧 assign* 函数应全部删除");
    // 2. proj-a 默认「不限」
    const da = drw(S, "#/p/proj-a/manage");
    has(da, "可用算力"); has(da, "不限"); has(da, "已登记清单"); ok(!da.includes("labmon host list --project proj-a"), "抽屉不应暴露 labmon host list 命令"); clean(da, "proj-a 可用算力不限");
    // 3. proj-b「指定范围」：勾选静态机与逻辑池 pool:shared，下方只读展示自动关联的借用机 srv-b 及组内详情链接
    const db = drw(S, "#/p/proj-b/manage");
    has(db, "指定 2 项"); has(db, 'data-csel="srv-a"'); has(db, 'data-csel="pool:shared"');
    has(db, "自动关联的借用主机（只读）"); has(db, "自动关联"); has(db, "#/hosts/scm/srv/srv-b"); clean(db, "proj-b 可用算力指定范围");
    // 4. 失效项温和提示与清理按钮
    const S2 = ovCtx(OV, RR);
    run(S2, 'D.projects[1].compute = {restricted: true, configured: ["srv-a", "srv-dead", "pool:gone"], static_hosts: ["srv-a"], pools: [], pool_hosts: [], borrowed_hosts: ["srv-b"], hosts: ["srv-a", "srv-b"], stale: ["srv-dead", "pool:gone"]}');
    const dStale = drw(S2, "#/p/proj-b/manage");
    has(dStale, "已自动忽略失效项"); has(dStale, "srv-dead"); has(dStale, "pool:gone"); has(dStale, 'data-cs="clear-stale"');
    // 5. regTo 与 adoptCard 联动：主机不在项目 compute 范围内时置灰提示
    run(S2, 'D.projects[1].compute = {restricted: true, configured: [], static_hosts: [], pools: [], pool_hosts: [], borrowed_hosts: [], hosts: [], stale: []}');
    const rto = run(S2, 'regTo(D.regs[1], "proj-b")');
    ok(rto.some(t => t.id === "srv-a" && t.no && t.note.includes("可用算力")), "不在项目可用算力范围的目标机应在 regTo 置灰：" + JSON.stringify(rto));
    run(S2, "D.regs[0].queues = []; D.hosts[0].status.queues = []; ADOPT = null");
    const had = run(S2, 'hostPage("srv-a")');
    has(tips(had), "可用算力范围内");
    // 6. 离线 file:// 只读态不显示模式切换与保存按钮
    const F = mkCtx(ovSrc, OV, {hash: "#/p/proj-b/manage", filename: "overview.js", protocol: "file:"});
    const df = drw(F, "#/p/proj-b/manage");
    has(df, "可用算力"); ok(!df.includes('data-cs="save"'), "file:// 不应有保存按钮");
    // 7. 恶意快照转义（含恶意 stale 项）
    const E = ovCtx(OVE, RRE);
    run(E, `D.projects[0].compute = {restricted: true, configured: ["srv-a", ${JSON.stringify(BAD)}], static_hosts: ["srv-a"], pools: [], pool_hosts: [], borrowed_hosts: [], hosts: ["srv-a"], stale: [${JSON.stringify(BAD)}]}`);
    clean(drw(E, "#/p/evil/manage"), "恶意快照项目可用算力抽屉");
  });
  ta("reg", "项目可用算力（#357）：切换模式、勾选主机/池、一键清理失效项并提交 POST project/compute", async () => {
    const S = ovCtx(OV, RR, "#/p/proj-a/manage"), sent = [];
    S.fetch = async (u, o) => {
      const b = JSON.parse(o.body); sent.push([u, b]);
      if (b.compute && b.compute.includes("bad")) return {ok: false, status: 409, json: async () => ({error: "主机不在清单中"})};
      return {ok: true, status: 200, json: async () => ({msg: "已更新 proj-a 的可用算力范围", compute: {restricted: b.compute !== null, configured: b.compute, static_hosts: b.compute || ["srv-a"], pools: (b.compute || []).includes("pool:shared") ? ["shared"] : [], pool_hosts: [], borrowed_hosts: [], hosts: ["srv-a"], stale: []}})};
    };
    run(S, "collectNow = () => {};");
    // 从不限切到指定范围，勾选 srv-a 与 pool:shared 并保存
    drw(S, "#/p/proj-a/manage");
    run(S, 'csAct("mode:pick", "proj-a")');
    run(S, 'csInput({dataset: {p: "proj-a", csel: "srv-a"}, checked: true}); csInput({dataset: {p: "proj-a", csel: "pool:shared"}, checked: true})');
    has(drw(S, "#/p/proj-a/manage"), "保存可用算力");
    await run(S, 'csAct("save", "proj-a")');
    ok(sent.length === 1 && sent[0][0] === "project/compute" && sent[0][1].project === "proj-a" && JSON.stringify(sent[0][1].compute) === JSON.stringify(["srv-a", "pool:shared"]), "提交负载不对：" + JSON.stringify(sent));
    has(drw(S, "#/p/proj-a/manage"), "已更新 proj-a 的可用算力范围");
    // 清理失效项并保存
    run(S, 'D.projects[0].compute = {restricted: true, configured: ["srv-a", "bad"], static_hosts: ["srv-a"], pools: [], pool_hosts: [], borrowed_hosts: [], hosts: ["srv-a"], stale: ["bad"]}; delete CSE["proj-a"]');
    // 直接保存失败时保留草稿并显示错误
    run(S, 'csEdit(D.projects[0]).sel.add("pool:shared")');
    await run(S, 'csAct("save", "proj-a")');
    has(drw(S, "#/p/proj-a/manage"), "主机不在清单中");
    // 点一键清理失效项后再保存成功
    run(S, 'csAct("clear-stale", "proj-a")');
    await run(S, 'csAct("save", "proj-a")');
    ok(JSON.stringify(sent.at(-1)[1].compute) === JSON.stringify(["srv-a", "pool:shared"]), "清理失效项后不应带 bad：" + JSON.stringify(sent.at(-1)));
  });
  t("manage", "缺省快照（没有 regs、项目没有 cfg）：抽屉照样画、写明还没有数据", () => {
    const S = ovCtx(OVS, RR), h = drw(S, "#/p/proj-a/manage");
    clean(h, "缺省快照的抽屉"); has(h, "还没有登记数据"); has(h, "还没有配置摘要"); has(h, "还没有调度数据");
  });
  /* ---------- 归档与恢复（#97） ---------- */
  t("archive", "管理抽屉最下面的危险区（#133）：红框、一句话、「归档项目」；能归档的给确认弹窗（这一轮读到几条登记、删什么留什么），不能的置灰写 archive_block 的原因；离线页、没数据时各有说明", () => {
    const a = drw(O, "#/p/proj-a/manage"), sa = a.slice(a.indexOf("<b>归档这个项目</b>"));
    ok(a.indexOf("<b>项目配置</b>") < a.indexOf("<b>归档这个项目</b>"), "「归档」该在最后"); has(a, '<section class="card dz">'); has(sa, 'class="btn danger" data-pj="a"'); has(sa, "归档项目");
    has(sa, "现在不能归档：还有实验：2 个任务在跑，2 个在等，清单里还有 4 个没跑完"); ok(/data-pj="a" data-p="proj-a" disabled/.test(sa), "有实验时按钮该置灰");
    has(sa, "数据与配置都留着，能恢复"); clean(a, "proj-a 的归档节");
    const b = drw(O, "#/p/proj-b/manage"), sb = b.slice(b.indexOf("<b>归档这个项目</b>"));
    ok(/data-pj="a" data-p="proj-b" >/.test(sb), "能归档时按钮不该置灰：" + sb.slice(0, 600)); ok(!sb.includes("现在不能归档"));
    run(O, 'pjAct("a", "proj-b")');
    const bp = drw(O, "#/p/proj-b/manage");
    has(bp, "<b>归档 Beta 实验</b>"); has(bp, 'data-pj="ago" data-p="proj-b"'); has(bp, "这一轮读到 4 台主机上有它的 6 条登记"); has(bp, "不删：看板上的配置与输出目录");
    run(O, "POP = null");
    const F = mkCtx(ovSrc, OV, {hash: "#/p/proj-b/manage", filename: "overview.js", protocol: "file:"});
    run(F, "render(true)"); const fh = run(F, 'document.getElementById("drwp").innerHTML');
    ok(!fh.includes("data-pj"), "file:// 打开的离线页不该有归档按钮"); has(fh, "在本机的看板服务上归档");
    has(drw(ovCtx(OVS, RR), "#/p/proj-a/manage"), "还不知道能不能归档");
  });
  t("archive", "侧栏「已归档 N 个」与已归档的抽屉：路由、列出（移除的登记折起、没动的）、恢复弹窗、关掉回到总览；归档了的项目的管理抽屉指过去", () => {
    page(O, "#/");
    const sd = el(O, "side").innerHTML; has(sd, "已归档 2 个"); has(sd, 'href="#/archived"'); has(tips(sd) + run(O, 'JSON.stringify(navModel(route()).secs[1].items.find(x => x.href === "#/archived"))'), "Gamma 旧实验、proj-older"); has(run(O, 'JSON.stringify(navModel(route()).secs[1].items.at(-1))'), "#/project/new");
    const r = run(O, 'route("#/archived")'); ok(r.kind === "home" && r.drw.k === "arch", JSON.stringify(r));
    const h = drw(O, "#/archived");
    has(h, "已归档的项目"); has(h, "<b>Gamma 旧实验</b>"); has(h, "<b>proj-older</b>"); has(h, run(O, `ts(${NOW - 3 * 86400})`));
    has(h, "<summary class=\"sm\">2 条</summary>"); has(h, "<code>/data/me/gamma/q/<b>jobs/g.txt</b></code>"); has(h, "srv-x（登记没读到）");
    ok(h.indexOf("Gamma") < h.indexOf("proj-older"), "按快照的顺序（新的在前）"); clean(h, "已归档的抽屉");
    run(O, 'pjAct("r", "proj-old")');
    const hp = drw(O, "#/archived"); has(hp, "<b>恢复 Gamma 旧实验</b>"); has(hp, 'data-pj="rgo" data-p="proj-old"'); has(hp, "恢复后需由实验会话重新提交"); ok(!hp.includes("labmon worker add"), "恢复弹窗不应再写裸 CLI");
    run(O, "POP = null; PJMSG = '恢复 proj-old：看板接着采集它'"); has(drw(O, "#/archived"), '<div class="rn-state">恢复 proj-old：看板接着采集它</div>'); run(O, "PJMSG = null");
    run(O, "SAVED = history.replaceState; history.replaceState = (s, t, h) => { location.hash = h; }; closeDrw(); history.replaceState = SAVED");
    ok(O.location.hash === "#/", "关掉没回到总览：" + O.location.hash);
    has(drw(O, "#/p/proj-old/manage"), "已经归档了");
    page(O, "#/");
    const S = ovCtx(OVS, RR); page(S, "#/"); ok(!el(S, "side").innerHTML.includes("已归档"), "没有归档的项目时不该有这一行");
    has(drw(S, "#/archived"), "没有归档的项目");
  });
  ta("archive", "永久删除要求管理员和当前归档批次的确认", async () => {
    const A = ovCtx(OV, RR, "#/archived"), U = ovCtx(OV, RR, "#/archived");
    run(U, 'ME = {...ME, admin: false, scopes: ["project", "read"], own: ["proj-old"]}');
    has(drw(U, "#/archived"), 'data-pj="r" data-p="proj-old"');
    ok(!drw(U, "#/archived").includes("永久删除"), "普通用户的归档抽屉不应有删除入口");
    has(drw(A, "#/archived"), 'data-pj="d" data-p="proj-old"');
    run(A, 'poll = async () => {}; fetch = async (path, opts) => { globalThis.RESULT = [path, JSON.parse(opts.body)]; return {ok: true, json: async () => ({msg: "已删除"})}; }');
    await run(A, 'pjAct("dgo", "proj-old")');
    ok(!A.RESULT, "未打开浮窗不能提交");
    await run(A, 'pjAct("d", "proj-old")');
    const h = drw(A, "#/archived");
    has(h, "<b>永久删除 Gamma 旧实验</b>");
    has(h, "共享实验文件、用量和审计记录会保留");
    await run(A, 'pjAct("dgo", "proj-old")');
    ok(A.RESULT[0] === "project/delete" && A.RESULT[1].revision === "demo-archive-100");
    const rest = drw(A, "#/archived");
    has(rest, "proj-older"); has(rest, "已删除"); ok(!rest.includes("Gamma 旧实验"));
  });
  t("archive", "恶意快照：已归档的抽屉、归档节、侧栏都转义", () => {
    const E = ovCtx(OVE, RRE), h = drw(E, "#/archived");
    clean(h, "已归档的抽屉"); has(h, "档" + BADESC); has(h, "没" + BADESC); has(h, "/r/" + BADESC);
    const m = drw(E, "#/p/evil/manage"); clean(m, "evil 的归档节"); has(m, "因" + BADESC);
    page(E, "#/"); clean(el(E, "side").innerHTML, "侧栏"); ok(!raw(tips(el(E, "side").innerHTML)), "侧栏悬停没转义");
  });
  t("reg", "交给算力池的清单（#24、#671）：项目抽屉里一行「算力池 · 共享队列」、能撤回；接上卡不搬池里的；池成员能撤", () => {
    const C = ovCtx(OV, RR);
    const h = page(C, "#/p/proj-a/manage"); has(h, "算力池"); has(h, ">共享队列</span>"); has(h, "jobs/p.txt"); has(h, "从算力池撤回");
    ok(!h.includes("等着放到某台"), "池里的清单不再写等着放到某台");
    const i = h.indexOf(">共享队列</span>"); ok(i > 0 && i < h.indexOf("主机清单里没有"), "池里的该排在已不在用的前面");
    run(C, "D.regs[0].queues = []; D.hosts[0].status.queues = []; ADOPT = null");
    ok(!run(C, 'hostPage("srv-a")').includes("jobs/p.txt"), "接上卡不该列池里的清单");
    const U = accCtx(OVU, {...OWNER_ME, pool_member: true}); ok(run(U, 'canUseHost("pool")'), "池成员该能用 pool");
    ok(!run(accCtx(OVU, OWNER_ME), 'canUseHost("pool")'), "不是池成员不该能用 pool");
  });
};
