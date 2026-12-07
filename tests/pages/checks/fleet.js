// 组内服务器、人员与共享盘、保活守护、批量续租、选规格/池余量/共有池 GUI 与自动运维检查。
"use strict";

module.exports = function register(ctx) {
  const {fs, path, ok, t, ta, BAD, text, tips, clean, has, ovHtml, ovSrc, mkCtx, OV, OVE, RR, OVU, OVUP, NOW, H, run, fire, leak, ADMIN_ME, ovCtx, el, side, drw, focusText, page, OWNER_ME, accCtx, O, J} = ctx;

  // #72：换人登记了新的一台、旧的从列表去掉后，开着旧那台的抽屉跟到新的那台（地址原地换掉），不停在“已经没有这一台”
  t("overview", "换人后抽屉跟到新的那台", () => {
    run(O, `SAVED = [D, OPS, history.replaceState]; history.replaceState = (s, t, h) => { location.hash = h; };
      D = {...D, fleet: {...D.fleet, servers: D.fleet.servers.filter(s => s.id !== "srv-d")}};
      OPS = {t: D.generated + 1, op: {kind: "swap", person: "PERSON4", active: true, ids: ["srv-d"], t0: D.generated, steps: [{name: "登录", state: "ok"}], conn: {sid: "srv-e", holder: "PERSON4", cmd: "ssh -p 1 x"}}}`);
    const h = page(O, "#/hosts/scm/srv/srv-d");
    ok(O.location.hash === "#/hosts/scm/srv/srv-e", "抽屉没跟到新的那台：" + O.location.hash);
    ok(!h.includes("组内服务器里已经没有这一台"), "换人后抽屉停在“已经没有这一台”");
    has(h, "swap（→ PERSON4）进行中", "新的那台抽屉里接着给进度");
    run(O, 'OPS = {...OPS, op: {...OPS.op, conn: null}}');            // 不知道换到了哪台：照旧说一句
    has(page(O, "#/hosts/scm/srv/srv-d"), "组内服务器里已经没有这一台"); ok(O.location.hash === "#/hosts/scm/srv/srv-d");
    run(O, 'OPS = {...OPS, op: {...OPS.op, ids: ["srv-x"], conn: {sid: "srv-e", holder: "PERSON4", cmd: "ssh -p 1 x"}}}');   // 别的操作的 conn：不把无关的抽屉带走
    has(page(O, "#/hosts/scm/srv/srv-d"), "组内服务器里已经没有这一台"); ok(O.location.hash === "#/hosts/scm/srv/srv-d", "op.ids 不含这一台也跳走了：" + O.location.hash);
    run(O, "[D, OPS, history.replaceState] = SAVED");
  });
  t("overview", "short：去掉括号、超过 5 个字截成 4 个加省略号", () => { ok(run(O, 'short("abcdefg")') === "abcd…"); ok(run(O, 'short("主机（A6000）")') === "主机"); });
  t("overview", "组内服务器页：指标、各状态的卡片、未识别进程；人员与共享盘选项卡", () => {
    const h = page(O, "#/hosts/scm");
    has(h, "2 / 4 台", "专用池"); has(h, "3 / 2 台", "公用池"); has(h, "超过全组上限"); has(h, "未识别的 GPU 进程"); has(h, "宿主机 PID 777");
    has(h, "PERSON4 的作业在平台上找不到", "核对的提醒"); has(h, "掉线");
    const p = page(O, "#/people"); has(p, "NEWBIE"); has(page(O, "#/people/NEWBIE"), "下个月来");
    const d = page(O, "#/disk"); has(d, "OWNER"); has(d, "stray_dir");
  });
  // #632：关机即删掉登记，页面上不再有“已关机”的卡、收起折叠与按 id 的「开机」；要用只在池里「+ 开新的」
  t("overview", "关机删登记：没有已关机的卡与收起，开机只剩「+ 开新的」，关机确认说清删登记（#632）", () => {
    const O = ovCtx(OV, RR);
    ok(run(O, "canOps()") === true, "离线预览里应能看到平台操作");
    ok(run(O, 'typeof offHidden === "undefined" && typeof OFF_FULL_TIP === "undefined"'), "#591 的收起判定还在");
    ok(run(O, "D.fleet.servers.every(x => !('off' in x))"), "快照里组内服务器还带 off");
    const h = page(O, "#/hosts/scm");
    ok(!h.includes("已收起") && !h.includes("fleetoff:") && !h.includes("pg-off"), "卡片墙还有收起已关机的折叠");
    ok(!h.includes("已关机"), "卡片墙还有“已关机”");
    ok(!/data-kind="open" data-id=/.test(h), "卡片上还有按 id 的「开机」");
    has(h, 'data-kind="open" data-pool="pool-private"', "专用池没满时应有「+ 开新的」");
    ok(!/data-kind="open" data-pool="pool-public"/.test(h), "公用池已满（3/2）不该有「+ 开新的」");
    const gp = run(O, 'givePicker("NEWBIE")');
    ok(!/data-kind="open" data-id=/.test(gp), "分配一台里还有按 id 的「开机」");
    has(gp, 'data-kind="open" data-pool="pool-private"', "分配一台里应有专用池的开新的");
    const dr = page(O, "#/hosts/scm/srv/srv-b");
    ok(!/data-kind="open" data-id=/.test(dr), "抽屉里还有「开机」");
    has(tips(run(O, 'srvBtns(D.fleet.servers.find(x => x.id === "srv-h"))')), "并从清单删掉这台的登记", "关机按钮的提示没说删登记");
    const ask = run(O, '(() => { const P0 = POP; POP = {k: "off", id: "srv-h", ack: false}; const r = offAsk(D.fleet.servers.find(x => x.id === "srv-h")); POP = P0; return r; })()');
    has(ask, "停掉作业，这台从清单删掉"); has(ask, "要用就在这个池点「开新的」");
    ok(run(O, "rpList().length") === run(O, "D.fleet.servers.length + D.fleet.mine.length"), "续租抽屉应列出全部登记着的");
    has(ovSrc, 'if (k.startsWith("rec:")) render(false);', "展开折叠的重画只剩记录卡");
  });
  t("overview", "人员页（#15）：头像分得清人、卡上没有无字图标、账号与服务器分两行标、提醒在人员选项卡收成一行、设置浮窗够宽", () => {
    const O = ovCtx(OV, RR);
    const ab = run(O, '["PERSON3", "PERSON4", "PERSON12", "OWNER", "alice-2", "ab_cd", "张三丰", ""].map(pabbr).join(",")');
    ok(ab === "P3,P4,P12,OW,A2,AC,张三,?", "缩写：" + ab);
    const p = page(O, "#/people");
    has(p, ">P3</span>"); has(p, ">P4</span>"); ok(!p.includes(">PER</span>"), "人员卡头像还是 PER");
    has(p, 'style="--pc:', "共享盘上有配色的人，头像沿用那份配色");
    const grid = p.slice(p.indexOf("people-grid"));
    ok(!/class="ib"|data-place="card"/.test(grid), "人员卡上还有没文字的图标按钮");
    has(grid, '<span class="pk sm">服务器</span>'); has(grid, '<span class="pk">看板账号</span>');
    has(p, ">修改默认设置</button>", "默认设置是带文字的按钮");
    has(page(O, "#/people/OWNER"), "分配一台</button>", "分配一台在人员抽屉里");
    // 提醒：平台服务器选项卡完整显示、指标条在；人员页收成一行可展开不放指标条；共享盘页独立无平台提醒条（#775）
    const sv = page(O, "#/hosts/scm"); has(sv, '<div class="fsum usum">'); has(sv, '<div class="alerts"><div>⚠');
    const ph = page(O, "#/people"); ok(!ph.includes('<div class="fsum'), "#/people 还有指标条");
    ok(/<details class="alerts fold fleet-al" data-fold="fleetal" ><summary>[\s\S]*?⚠ 组内 \d+ 条提醒/.test(ph), "#/people 的提醒没收成一行");
    const dh = page(O, "#/disk"); ok(!dh.includes('<div class="fsum'), "#/disk 还有指标条"); has(dh, "data-storage-card");
    // 独立共享盘页（#/disk）必须完整保留 notify: true 与 notify: false 两类告警，与侧栏告警角标一致（#775 复审回归）
    has(dh, "共享盘：OWNER 24 小时涨了 40 GiB", "管理员共享盘页必须显示 notify:true 的暴涨告警");
    has(dh, "ME 超过提醒线 100 GiB", "管理员共享盘页必须同时保留 notify:false 的提醒线告警");
    const dkBadge = run(O, 'navModel(route()).top.find(x => x.k === "disk").bad');
    ok(dkBadge === 1, "共享盘侧栏角标应计入 notify:true 告警：" + dkBadge);
    // 统一主机页（#/hosts）顶部提醒条与侧栏「主机」角标口径一致：无重复自用机，但展示平台服务器非重复告警并链向 #/hosts/scm
    const ha = page(O, "#/hosts");
    has(ha, '<a href="#/hosts/scm">平台服务器</a>', "#/hosts 应展示平台服务器告警并链向平台选项卡");
    run(O, 'const G0 = ST.get; ST.get = (k, d) => k === "cardOpen" ? {fleetal: true} : G0(k, d)');
    has(page(O, "#/people"), 'data-fold="fleetal" open>', "展开后重画又收起");
    has(ovHtml, ".pop:has(> .pform) { width: min(560px", "人员设置浮窗的宽度");
  });
  t("overview", "人员卡按当前管理员显示我（#70）", () => {
    const O = ovCtx(OV, RR);
    run(O, 'ME = {...ME, fleet_person: "ME"}');
    has(page(O, "#/people"), '>ME</b><span class="chip">我</span>');
    run(O, 'ME = {...ME, fleet_person: "PERSON3"}');
    has(page(O, "#/people"), '>PERSON3</b><span class="chip">我</span>');
    ok(!page(O, "#/people").includes('>ME</b><span class="chip">我</span>'));
  });

  t("overview", "人员卡（#52）：借卡的用量算给借的人，主人那边记“借出”；自用主机也有占比条与逐小时条", () => {
    const p = page(O, "#/people");
    ok(!p.includes("看主机页") && !p.includes("自用主机的用量"), "自用主机不再特殊化");
    const card = n => { const i = p.indexOf(`aria-label="${n} 的详情"`); const j = p.indexOf('class="fc pc', i); return p.slice(i, j < 0 ? undefined : j); };
    const me = card("ME"), ow = card("OWNER");
    has(me, "实验 88%"); has(me, "+1 台"); has(page(O, "#/people/ME"), "借 OWNER · 15105"); has(me, "借 OWNER 的 15105 16 小时");
    has(ow, "借出 16 小时（35%）"); has(ow, "借给 ME 16 小时（15105）"); ok(!ow.includes("实验时利用率"), "借出不算进主人的利用率");
    has(page(O, "#/hosts/scm"), "fc-hs", "卡片墙"); ok((page(O, "#/hosts/scm").match(/class="fc-hs"/g) || []).length === 6, "自用主机的卡也有逐小时条（关机的那台没有）");
    const sa = page(O, "#/hosts/scm/srv/srv-a"); has(sa, "近 7 天"); has(sa, "近 30 天");
    has(run(O, 'hourStrip(D.fleet.servers[0], true)'), "借给 ME");
    const hsCard = run(O, 'hourStrip(D.fleet.servers[0], false)');
    has(hsCard, '<svg class="hs-svg" viewBox="0 0 168 10" preserveAspectRatio="none"', "#519 卡片态 hourStrip 应输出合并段 SVG");
    ok(!hsCard.includes("<i ") && (hsCard.match(/<rect /g) || []).length < 40, "#519 卡片态 hourStrip 应大幅压缩 DOM 节点数：" + (hsCard.match(/<rect /g) || []).length);
    const ph = run(O, `perHist({d: {name: "ME", days: [{t: ${NOW - 86400}, h: {job: 20, lent: 0}, util_job: 90}], total: {...D.fleet.holders.find(h => h.holder === "ME")},
      servers: [{id: "srv-b", from: "OWNER", first: ${NOW - 86400}, last: ${NOW}, hours: 16, frac: {job: 1}, util_job: 95}, {id: "srv-a", first: ${NOW - 86400}, last: ${NOW}, hours: 46, frac: {job: 0.9}, util_job: 90}]}})`);
    has(ph, "借 OWNER 的"); has(ph, "借来 / 借出"); clean(ph, "人员抽屉的近 30 天");
    const po = run(O, `perHist({d: {name: "OWNER", days: [{t: ${NOW - 86400}, h: {keepalive: 8, lent: 16}, util_job: null}], total: {...D.fleet.holders.find(h => h.holder === "OWNER")},
      servers: [{id: "srv-b", first: ${NOW - 86400}, last: ${NOW}, hours: 24, frac: {job: 0, lent: 0.66}, util_job: null, lent: 16, lent_to: [{id: "srv-b", to: "ME", h: 16}]}]}})`);
    has(po, "借出 16 小时"); has(po, "借出</span>", "图例"); clean(po, "主人的近 30 天");
    // #716：人员页与人员抽屉标注三套按人用量口径；公共固定机在 perHist 中标注「公共固定机」并链向主机页，不误标「已不在清单里」
    has(p, 'data-help="usage_scopes"', "人员页应挂三套用量口径问号提示");
    has(page(O, "#/people/ME"), 'data-help="usage_scopes"', "人员抽屉近 30 天应挂三套用量口径问号提示");
    const pubHist = run(O, `(() => {
      const prev = D.hosts.slice();
      D.hosts.push({id: "pub-4090", label: "公共 4090", standalone: true, host_kind: "public"});
      const html = perHist({d: {name: "ME", days: [{t: ${NOW - 86400}, h: {job: 6}, util_job: 85}], total: {n: 6, hours: 6, frac: {job: 1}, h: {job: 6}, util_job: 85},
        servers: [{id: "pub-4090", first: ${NOW - 86400}, last: ${NOW}, hours: 6, frac: {job: 1}, util_job: 85}]}});
      D.hosts = prev;
      return html;
    })()`);
    has(pubHist, "公共固定机", "在用公共固定机应标注「公共固定机」");
    has(pubHist, 'data-drw="#/host-drw/pub-4090"', "公共固定机行应支持点击就地展开主机抽屉（保留 DSTACK）");
    ok(!pubHist.includes("已不在清单里"), "在用公共固定机不应误标「已不在清单里」");
    clean(pubHist, "公共固定机人员近 30 天明细");
  });
  // 自用主机的抽屉与组内服务器同一套（#58）：节一一对应（借用换成 worker），概况的行同名；按钮按这台能做什么给，续租是主机页那一组（renewBtns）
  t("overview", "自用主机抽屉（#58）：与组内服务器同一套模板；按钮按能力给；三处小问题", () => {
    const secs = h => [...h.matchAll(/<section class="card"[^>]*><div class="chd wrap"><b>([^<]*)<\/b>/g)].map(m => m[1]);
    const keys = h => { const i = h.indexOf("<b>概况</b>"), j = h.indexOf("</section>", i); return [...h.slice(i, j).matchAll(/<div class="kv">([\s\S]*?)<\/div>/g)]
      .flatMap(m => [...m[1].matchAll(/<span>([^<]*)<\/span><span>/g)].map(x => x[1])); };     // kvHtml：<span>键</span><span>值…
    const sa = page(O, "#/hosts/scm/srv/srv-a"), sd = page(O, "#/hosts/scm/srv/srv-d");
    ok(JSON.stringify(secs(sa)) === JSON.stringify(["概况", "worker", "现在", "在跑什么", "本地盘", "近 7 天", "开机参数", "事件"]), "自用主机的节：" + JSON.stringify(secs(sa)));
    ok(JSON.stringify(secs(sd).filter(s => s !== "借用")) === JSON.stringify(secs(sa).filter(s => s !== "worker")), "与组内服务器的节对不上：" + JSON.stringify(secs(sd)));
    // 「算力池」（入池，#24）：自用主机也能入池（#79），两边同一行
    ok(JSON.stringify(keys(sa)) === JSON.stringify(keys(sd)), `概况的行不一样：${JSON.stringify(keys(sa))} / ${JSON.stringify(keys(sd))}`);
    has(sa, "保活由 worker 停启"); ok(!sa.includes("资源曲线、续租与开保活在主机页"), "旧的那句还在");
    for (const b of ["预备续租", "续租", "换人", "关机"]) has(sa, `${b}</button>`, "自用主机的按钮：");
    for (const b of ["立即探测", "开保活", "这是保活", "借来用"]) ok(!sa.includes(b + "</button>"), "自用主机不该有：" + b);
    has(sd, "立即探测", "组内服务器照旧能立即探测");
    for (const l of ["利用率", "显存", "CPU", "内存", "本地盘"]) has(text(sa.slice(sa.indexOf("<b>现在</b>"))), l, "现在：");
    has(tips(sa), "含保活", "内存悬停：worker 状态里没有保活进程树单独的量");
    has(sa, "alpha_train_s1"); has(sa, "labmon 之外：jupyter"); has(sa, 'href="#/host/srv-a"', "worker 节链到主机页");
    ok(!/<b>worker<\/b>[\s\S]*?hold_until_data[\s\S]*?<\/section>/.test(sa.slice(0, sa.indexOf("<b>现在</b>"))), "worker 节的在跑不列占位任务");
    has(sa, "registry.local/lab/ubuntu:me", "开机参数");
    clean(sa, "自用主机抽屉");
    // 人员抽屉里的那一行与抽屉标题同一句池类型（fKind）：以前写成“自用 srv-a 专用”
    const pm = page(O, "#/people/ME"), r0 = pm.indexOf('class="drow" data-drw="#/hosts/scm/srv/srv-a"'), row = pm.slice(r0, pm.indexOf("</div>", r0));
    ok(r0 >= 0, "人员抽屉里没有 srv-a 那一行"); has(row, "自用"); ok(!row.includes("专用"), "人员抽屉把自用主机写成专用：" + row);
    ok(run(O, "D.fleet.servers.concat(D.fleet.mine).map(fKind).join()") === "公用,公用,公用,专用,公用,自用");
    // 掉线的自用主机：红点、提醒条有它（以前 fleetAlerts 只看组内服务器）；租期快到的也提醒
    const dn = run(O, `(() => { const m = D.fleet.mine[0], o = {...m}; Object.assign(m, {state: "down", down: "连不上", since: ${NOW - 600}, sample: null, lease_end: ${NOW + 3 * H}});
      const r = [fDot(m), fleetAlerts().filter(a => a.startsWith("ME（srv-a）")), fleetDue().map(x => x.id)]; Object.assign(m, o); return r; })()`);
    ok(dn[0] === "var(--bad)", "掉线的自用主机该是红点：" + dn[0]);
    ok(dn[1].some(a => a.includes("掉线")) && dn[1].some(a => a.includes("续租")), "提醒条该有自用主机的掉线与租期：" + JSON.stringify(dn[1]));
    ok(dn[2].includes("srv-a"), "租期快到的自用主机也进批量续租的缺省勾选");
    // 卡片：显存同一个口径（去掉保活），利用率取样本；worker 状态过期（没有样本）时写“—”，不拿旧数
    const fw = page(O, "#/hosts/scm"), ca = fw.slice(fw.indexOf('id="fc-srv-a"'), fw.indexOf('id="fc-', fw.indexOf('id="fc-srv-a"') + 5));
    has(ca, "显存（去掉保活）"); ok(!fw.includes("显存（实验）"));
    ok(run(O, "fUtil({...D.fleet.mine[0], sample: null}).v") === null, "没有样本时利用率该是空");
    // 首页只列一次（审查 B1）：自用主机的掉线、租期快到由主机自己的告警（alertsOf）报，组内提醒不再重复；「告警」指标卡同一口径
    const hm = run(O, `(() => { const m = D.fleet.mine[0], h = D.hosts.find(e => e.id === "srv-a"), om = {...m}, oh = {...h};
      Object.assign(m, {state: "down", down: "连不上", since: ${NOW - 600}, lease_end: ${NOW + 3 * H}});
      Object.assign(h, {health: {...h.health, state: "down", since: ${NOW - 600}, why: "连不上"}, lease_end: ${NOW + 3 * H}});
      location.hash = "#/"; render(true); const v = document.getElementById("view").innerHTML;
      const alStart = v.indexOf('id="home-alerts"');
      const al = v.slice(alStart, v.indexOf('<section class="home-mod"', alStart));
      const n = (allAlerts().length + fleetAlerts(false).length + projAlerts().length), kpi = v.match(/<div class="k">告警<\\/div><div class="v"[^>]*>(\\d+)/)[1];
      const r = [al, n, +kpi, fleetAlerts().filter(a => a.startsWith("ME（srv-a）")).length]; Object.assign(m, om); Object.assign(h, oh); return r; })()`);
    const rows = hm[0].split("⚠").filter(a => a.includes("srv-a"));
    ok(rows.filter(a => a.includes("租期")).length === 1, "首页 srv-a 的租期该只列一条：" + JSON.stringify(rows));
    ok(rows.filter(a => a.includes("掉线")).length === 1, "首页 srv-a 的掉线该只列一条：" + JSON.stringify(rows));
    ok(hm[2] === hm[1], `「告警」指标卡多算了：${hm[2]} / ${hm[1]}`);
    ok(hm[3] === 2, "组内页、侧栏、抽屉的提醒照旧带自用主机：" + hm[3]);
    // 本机不在内网时 worker 节先写错误，不拿旧时钟写“在写状态 N 秒前”（审查 N1）
    const lo = run(O, `(() => { const m = D.fleet.mine[0], h = D.hosts.find(e => e.id === "srv-a"), om = {...m}, oh = {...h};
      Object.assign(h, {lan_off: true}); Object.assign(m, {error: "本机不在内网"}); const r = workerSec(m); Object.assign(m, om); Object.assign(h, oh); return r; })()`);
    has(lo, "本机不在内网"); ok(!lo.includes("在写状态"), "不在内网时还写在写状态：" + lo);
    has(run(O, "workerSec(D.fleet.mine[0])"), "在写状态");
    // 有任务时续租是红框、确认要勾「可以中断」，没勾时确认键禁用（审查 N3；renewBtns / goRenew 共用，抽屉里守着）
    const rn = run(O, `(() => { const m = D.fleet.mine[0], os = m.state; m.state = "job"; const b = srvBtns(m); POP = {k: "renew", id: m.id, ack: false};
      const pop = srvBtns(m); POP.ack = true; const ok2 = srvBtns(m); m.state = "keepalive"; POP = null; const lw = m.lw; m.lw = null; const ka = srvBtns(m); m.lw = lw; m.state = os;
      return [b, pop, ok2, ka]; })()`);
    has(rn[0], 'class="btn danger" data-fop="renewone"', "有任务时续租该是红框");
    has(rn[1], "确认可以中断"); ok(/data-fop="renew1"[^>]*disabled/.test(rn[1]), "没勾确认时「中断并续租」该禁用");
    ok(!/data-fop="renew1"[^>]*disabled/.test(rn[2]), "勾了确认后该能点");
    ok(!rn[3].includes('class="btn danger" data-fop="renewone"'), "只有保活（本地盘也没写多少）时续租不该是红框");
  });
  t("overview", "fleetAlerts / guardText / gdIcon", () => {
    const al = run(O, "fleetAlerts()"); ok(al.some(a => a.includes("PERSON3")), "srv-d 20 小时内到期该提醒：" + JSON.stringify(al)); ok(!leak(al.join("\n")));
    const g = run(O, "D.fleet.servers.map(guardText)"); has(g[1], `（${run(O, `tsHM(${NOW - H})`)} 开）`); has(g[0], "借来在用"); has(g[2], "没开成：ssh 失败"); has(g[4], "没开守护"); has(run(O, "guardText({...D.fleet.servers[4], guard: null})"), "掉线或还没探到");
    const manual = run(O, `guardText({...D.fleet.servers[2], guard: {on: true, status: "fail", fail: {msg: "保活持续空转，请核对脚本"}}})`);
    ok(manual === "保活持续空转，请核对脚本", manual);
    ok(!leak(g.join("\n")), JSON.stringify(g));
    ok(!leak(run(O, "D.fleet.servers.map(gdIcon).join('')")));
  });
  t("overview", "人员抽屉：共享盘提醒线输入框，重画后填回还没保存的值", () => {
    let h = run(O, 'diskOwner("ME")'); has(h, 'id="dklim"'); has(h, 'value="100"');
    run(O, 'FDK.limit = "12"'); h = run(O, 'diskOwner("ME")'); has(h, 'value="12"');
    ok(run(O, 'FIN.dklim[0] === "K" && finOf(FIN.dklim) === FDK'), "dklim 的值没记在 FDK");
    run(O, "FDK = {}");
    has(run(O, 'diskOwner("NOBODY")'), "没有归到 NOBODY 的目录");
  });
  t("overview", "共享盘的两张表（#108）：长目录名折行、不把「统计于」挤出去；窄屏目录名独占一行、按人只留五列", () => {
    const long = "me/codex-remote-batch/snapshots/run_20261107_seed0_lr3e4_bs256_warmup2000_long";
    const h = run(O, 'diskOwner("ME")');
    has(h, '<table class="dku">'); has(h, `<code>${long.replaceAll("/", "/<wbr>")}</code>`, "目录名在 / 处可折行");
    has(tips(h), long + "\nstep_120000.ckpt", "悬停第一行是全名");
    has(tips(h), "me/archives\nbig.tar", "原来的最大几项照样在");
    const css = ovHtml.replace(/\s+/g, " ");
    has(css, ".dku code { overflow-wrap: anywhere; }"); has(css, ".dkp td:first-child b { overflow-wrap: anywhere; }");
    const narrow = css.slice(css.indexOf("@media (max-width: 600px)"));
    has(narrow, ".dku:not(.lwt):not(.wdt):not(.storage-bktbl) tr:not(:first-child) { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr));", "窄屏 3 列带标签网格行");
    has(narrow, ".dku.storage-bktbl tr:not(:first-child) { display: grid; grid-template-columns: minmax(0, 1fr) auto;", "Drive 分布表窄屏专用 2 列网格");
    has(narrow, ".dkp tr.link { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr));", "按人表窄屏 3 列带标签网格行");
    const d = page(O, "#/disk"), hd = d.slice(d.indexOf('<table class="dkp">'));
    ok(hd.length > 20, "按人表没有 dkp");
    for (const c of ["7 天", "近 30 天", "文件数", "最近修改"]) has(hd, `hide-sm">${c}</th>`, "窄屏收起 " + c);
    for (const c of ["24 小时", "90 天没改", "统计于"]) has(hd, `<th class="r">${c}</th>`, "窄屏留着 " + c);
    ok(!/<td class="nw"><i class="dot"/.test(hd), "按人表第一列不该 nowrap：长目录名会把右边几列挤出去");
    // #179：只剩已删除单位、没有现存单位（t0 为空且 pending 为 0）的行不出现在「按人」表里，不出现「还没扫（0 个」
    ok(!hd.includes("EXPORT_GONE"), "只剩已删除单位的行不该出现在按人表里");
    ok(!hd.includes("还没扫（0 个"), "不该出现自相矛盾的「还没扫（0 个」");
    has(hd, "stray_dir", "仍有待扫目录的行照常显示");
    has(hd, "还没扫（3 个目录排着）", "pending > 0 时照常写还没扫");
    ok(run(O, 'personDiskLine("EXPORT_GONE")') === "", "人员卡不该把只剩已删除单位的行写成待扫描");
  });
  t("overview", "共享盘增长的关注档（#108）：7 天内占满或暴涨告警「暴涨」，30 天内「在涨」，不只靠颜色、不借告警红", () => {
    const G = 2 ** 30, free = run(O, "D.disk.df.free"), lv = x => run(O, `diskHeat(${JSON.stringify(x)})?.lv ?? null`);
    ok(lv({d24: free / 3, d7: 0}) === "hi", "3 天占满");
    ok(lv({d24: free / 20, d7: 0}) === "mid", "20 天占满");
    ok(lv({d24: 0, d7: 7 * free / 20}) === "mid", "近 7 天的速度也算");
    ok(lv({d24: free / 60, d7: free / 60}) === null, "60 天才占满不标");
    ok(lv({d24: -5 * G, d7: -5 * G}) === null, "在减少不标");
    ok(run(O, `diskHeat({d24: 0, d7: 0}, true)?.lv`) === "hi", "暴涨告警在就是高");
    run(O, "SAVED = D.disk.df.free; D.disk.df.free = 2 ** 39");                 // 剩 512 GiB：每天不到 1 GiB 的不算在涨
    ok(lv({d24: 0.9 * G, d7: 0}) === null, "每天不到 1 GiB 不标");
    run(O, "D.disk.df.free = SAVED");
    const h = run(O, `diskHeat({d24: ${free / 3}, d7: 0})`);
    has(h.why, "约 3 天占满剩余"); has(h.why, "照近 24 小时的速度");
    const d = page(O, "#/disk"), hd = d.slice(d.indexOf('<table class="dkp">'));
    const own = hd.slice(hd.indexOf('data-drw="#/people/OWNER"') - 80); ok(own.slice(0, 80).includes("heat-hi"), "OWNER 有暴涨告警：行标高");
    has(own, '⇈暴涨</span>', "带文字与箭头"); has(own, '<span class="heat-n hi">+6.5</span>', "24 小时数字同色加粗");
    ok(!hd.includes("color:var(--bad)\">+"), "增量不再用告警红");
    const people = page(O, "#/people");
    has(people, "⇈暴涨</span> · 共享盘", "人员卡把增长标记放在共享盘读数前");
    const css = ovHtml.replace(/\s+/g, " ");
    ok(/--heat: #[0-9a-f]{6}/.test(css) && !/--heat: var\(--(bad|warn|ok|accent)\)/.test(css), "关注档有自己的颜色");
  });
  t("overview", "afterText / occItems / hostTags / hostShort / noWorkBadge", () => {
    ok(run(O, 'afterText([["proj-b", "x"], ["proj-a", "y"]], "proj-a")') === "proj-b 的 x、y");
    ok(run(O, 'afterText([["proj-a", "a"], ["proj-a", "b"], ["proj-a", "c"], ["proj-a", "d"], ["proj-a", "e"], ["proj-a", "f"]], "proj-a")') === "a、b、c 等 6 个前置");
    ok(run(O, "hostShort(D.hosts[1])") === "借 OWNER" && run(O, "hostShort(D.hosts[0])") === "srv-a");
    const b = run(O, "hostTags(D.hosts[1], {now: D.generated})"); clean(b, "hostTags"); has(b, "OWNER");
    const nw = run(O, `noWorkBadge(${NOW - 86400})`); has(nw, run(O, "NO_WORK")); has(nw, run(O, `ts(${NOW - 86400})`));
    ok(run(O, "noWorkBadge(null)") === "");
  });
  ta("overview", "保活守护时间：草稿有效且有变化才可点保存或按回车，不合法时当场写范围", async () => {
    const C = accCtx(OV, ADMIN_ME, "#/hosts/scm/auto");
    run(C, `D.fleet.interval = 635; render(true);
      POSTS = []; fleetPost = async (kind, body) => { POSTS.push([kind, body]); throw new Error("测试保存失败"); };
      SAVE = {disabled: true, toggleAttribute(k, on) { if (k === "disabled") this.disabled = on; }};
      HINT = {hidden: true, textContent: ""};
      oldQuery = document.querySelector.bind(document);
      document.querySelector = q => q === "[data-gdsave]" ? SAVE : q === "[data-gdhint]" ? HINT : oldQuery(q);`);
    const enter = (isComposing = false) => fire(C, "keydown", {id: "gdidle"}, {key: "Enter", isComposing});
    const input = (id, value, disabled) => {
      fire(C, "input", {id, value});
      ok(run(C, "SAVE.disabled") === disabled, id + " 输入 " + value + " 的保存状态不符");
    };
    for (const v of ["", "3", "30.5", "1441", "060"]) { input("gdidle", v, true); enter(); }
    ok(run(C, "POSTS.length") === 0, "无效或等价草稿被回车提交");
    ok(run(C, "HINT.hidden && document.getElementById('gdidle').attrs['aria-invalid'] === 'false'"), "等价草稿也出了范围提示");
    // 不合法：范围提示当场出现（只列不合法的那项），回车把焦点留在那个框里（#26）
    input("gdidle", "1441", true);
    ok(run(C, "!HINT.hidden && HINT.textContent === '空闲多久开填 10 到 1440 的整数分钟'"), "不合法时没有范围提示：" + run(C, "HINT.textContent"));
    ok(run(C, "document.getElementById('gdidle').attrs['aria-invalid'] === 'true'"), "不合法的框没标 aria-invalid");
    run(C, `FOCUSED = null; document.getElementById("gdidle").focus = () => { FOCUSED = "gdidle"; }`);
    enter();
    ok(run(C, "FOCUSED === 'gdidle' && POSTS.length === 0"), "回车没把焦点留在不合法的框");
    has(run(C, "autoOpsDrawer()"), "空闲多久开填 10 到 1440 的整数分钟</div>", "重画后范围提示没了");
    has(run(C, "autoOpsDrawer()"), 'min="10" max="1440"');
    input("gdidle", "30", false); input("gdwatch", "61", true); input("gdwatch", "5", false);
    focusText(C, 'id: "gdidle",');
    run(C, "fops().guard.idle_min = 30; render(false)");
    ok(run(C, "SAVE.disabled && BL === 0"), "刷新后保存状态未更新或打断了输入");
    input("gdwatch", "0", false); enter(true);
    ok(run(C, "POSTS.length") === 0, "输入法选词触发了保存");
    enter();
    ok(run(C, "POSTS.length === 1 && GDDRAFT.busy && POSTS[0][0] === 'guard' && POSTS[0][1].idle_min === 30 && POSTS[0][1].watch_min === 0"), "有效草稿没有按整数提交");
    enter(); await Promise.resolve();
    ok(run(C, "POSTS.length === 1 && !GDDRAFT.busy && GDDRAFT.err === '测试保存失败'"), "重复提交或丢了失败提示");
    has(run(C, "autoOpsDrawer()"), 'value="0"', "保存失败后丢草稿");
  });
  ta("overview", "批量续租：验证码回来前抽屉关了或换了一份勾选，旧回执作废（Codex 审查 #20）", async () => {
    const C = accCtx(OV, ADMIN_ME, "#/hosts/scm/renew/srv-d");
    run(C, `render(true); OPS = {...fops(), session: {logged_in: false}}; RPICK.ack.add("srv-d");
      fleetPost = async k => { if (k === "captcha") { RPICK = {key: DH.renew("srv-e"), sel: new Set(["srv-e"]), ack: new Set()}; return {code: "c1", tok: "t1"}; } return {}; }`);
    await run(C, 'startOp("renew", rpBody(RPICK), "renew")');
    ok(run(C, "FCAP") === null, "抽屉换了一份勾选，旧的验证码回执还是记进了 FCAP");
    run(C, 'fleetPost = async k => k === "captcha" ? {code: "c2", tok: "t2"} : {}');
    await run(C, 'startOp("renew", rpBody(RPICK), "renew")');
    ok(run(C, 'FCAP?.next.body.ids.join()') === "srv-e", "同一份勾选的验证码该记下");
    // 验证码已出来、不关抽屉直接换地址（换了一份勾选）：旧验证码作废，底部回到「续租所选」（Codex 审查 #20）
    const h = run(C, 'RPICK = {key: DH.renew("srv-d"), sel: new Set(["srv-d"]), ack: new Set(["srv-d"])}; FCAP = {code: "c3", tok: "t3", input: "", t: Date.now(), next: {act: "renew", body: rpBody(RPICK)}, pop: "renew"}; renewDrawer("srv-e")');
    ok(run(C, "FCAP") === null && h.includes('data-fop="renewgo"') && !h.includes("fcapin"), "换了抽屉地址，旧的验证码还留着");
    // 从续租抽屉切到别的抽屉（服务器抽屉）再关：离开续租那一刻就作废，在途的回执也不再记下（Codex 审查 #20）
    drw(C, "#/hosts/scm/renew/srv-d");
    run(C, 'RPICK.ack.add("srv-d"); FCAP = {code: "c4", tok: "t4", input: "", t: Date.now(), next: {act: "renew", body: rpBody(RPICK)}, pop: "renew"}');
    drw(C, "#/hosts/scm/srv/srv-e");
    ok(run(C, "RPICK") === null && run(C, "FCAP") === null, "切到服务器抽屉后，续租的勾选与验证码还留着");
    drw(C, "#/hosts/scm/renew/srv-d");
    run(C, 'RPICK.ack.add("srv-d"); fleetPost = async k => { if (k === "captcha") { location.hash = "#/hosts/scm/srv/srv-e"; render(true); return {code: "c5", tok: "t5"}; } return {}; }');
    await run(C, 'startOp("renew", rpBody(RPICK), "renew")');
    drw(C, "#/hosts/scm");
    ok(run(C, "FCAP") === null && run(C, "RPICK") === null, "离开续租抽屉后回来的验证码回执还是记进了 FCAP");
    ok(!drw(C, "#/hosts/scm/renew/srv-d").includes("fcapin"), "重新打开续租抽屉恢复了旧的验证码");
  });
  ta("overview", "与平台核对的验证码在原按钮旁，取消后不接收旧请求", async () => {
    const A = accCtx(OV, ADMIN_ME, "#/hosts/scm");
    page(A, "#/hosts/scm");
    run(A, `D.fleet.ops = {...D.fleet.ops, session: {logged_in: false}};
      ANSWER = null; fleetPost = () => new Promise(resolve => { ANSWER = resolve; });`);
    const start = run(A, 'fopAct("sync")');
    await run(A, 'fopAct("popx")');
    run(A, 'ANSWER({code:"已取消的验证码", tok:"t1"})');
    await start;
    ok(run(A, "FCAP === null"), "取消后接收了旧验证码");
    run(A, 'fleetPost = async () => ({code: "测试验证码", tok:"t2"})');
    await run(A, 'fopAct("sync")');
    const h = page(A, "#/hosts/scm");
    has(h, 'role="dialog"'); has(h, "测试验证码");
    ok(run(A, "FCAP.pop && !fPanel().h"), "验证码出现在页面内的操作面板");
  });
  /* ---------- 旧借用型算力池 UI 已彻底移除（#212 PR 1） ---------- */
  t("overview", "旧借用型算力池 UI 已移除（#212）：组内页、服务器抽屉、主机页、我的账号与侧栏不再出现入池/收回/旧池抽屉", () => {
    const C = ovCtx(OV, RR, "#/hosts/scm");
    const fl = page(C, "#/hosts/scm"); clean(fl, "组内页");
    for (const bad of ['data-drw="#/fleet/pool"', "台入池", "没有服务器入池", ">入池</span>"]) {
      ok(!fl.includes(bad), "组内页残留旧池 UI：" + bad);
    }
    ok(!run(C, "morePanel(route())").includes("#/fleet/pool"), "「更多」里不该再有旧算力池子项");
    for (const id of ["srv-a", "srv-g", "srv-h"]) {
      const dr = page(C, "#/hosts/scm/srv/" + id); clean(dr, "抽屉 " + id);
      ok(!dr.includes('data-lend=') && !dr.includes("入池设置") && !dr.includes("算力池借着"), `${id} 抽屉残留旧入池/收回 UI`);
    }
    const hp = page(C, "#/host/srv-a"); clean(hp, "主机页");
    ok(!hp.includes('data-lend=') && !hp.includes("入池设置"), "自用主机页残留旧入池 UI");
    // 直接访问已删除的 #/fleet/pool 安全降级，不报错也不打开抽屉
    page(C, "#/fleet/pool"); ok(!run(C, "DKEY"), "访问已删除的 #/fleet/pool 不该打开抽屉");
    // 我的账号页不再渲染旧入池「我的服务器」
    const U = accCtx(OVU, OWNER_ME, "#/me"); run(U, "ACC.at.me = 1");
    const m = page(U, "#/me"); clean(m, "我的账号");
    ok(!m.includes("我的服务器") && !m.includes("入池设置"), "我的账号页残留旧入池节");
  });
  t("overview", "选规格与同池换节点（#172）：多规格池分组显示各规格空位、换节点按钮按池规格显隐、开机/换人/换节点向导选规格与空位拦截、进度条新连接命令", () => {
    const C = ovCtx(OV, RR, "#/hosts/scm");
    const fl = page(C, "#/hosts/scm");
    has(fl, "各规格空：nodeA-1GPU 2/4 · nodeB-1GPU 0/4");
    has(fl, "平台上这种规格空 2 / 4");
    // 多规格池（pool-public）显示可用「换节点」按钮；单规格池（pool-private）不显示；未核对过规格时置灰提示先核对
    const bd = run(C, 'srvBtns(srvById("srv-d"))');
    has(bd, 'data-kind="move"'); ok(!/data-kind="move"[^>]*disabled/.test(bd), "多规格池的换节点按钮不该灰着");
    ok(!run(C, 'srvBtns(srvById("srv-a"))').includes('data-kind="move"'), "单规格池不该显示换节点");
    const bNoSpecsFull = run(C, '(() => { const p = D.fleet.ops.pools["pool-public"], old = p.specs; p.specs = []; const h = srvBtns(srvById("srv-d")); p.specs = old; return h; })()');
    has(bNoSpecsFull, 'data-kind="move"'); ok(/data-kind="move"[^>]*disabled/.test(bNoSpecsFull), "暂无可用规格时换节点该置灰");
    has(tips(bNoSpecsFull), "暂无可用规格（可能已满）");
    const bNoSpecsNever = run(C, '(() => { const o = D.fleet.ops, p = o.pools["pool-public"], old = p.specs, oldT = o.pools_t; p.specs = []; o.pools_t = null; const h = srvBtns(srvById("srv-d")); p.specs = old; o.pools_t = oldT; return h; })()');
    has(tips(bNoSpecsNever), "先点「与平台核对」或在「池余量」里点「刷新余量」");
    // 服务器抽屉开机参数显示规格
    has(run(C, 'srvDrawer("srv-d")'), "<span>规格</span><span>nodeA-1GPU</span>");
    // 换人向导：同时列选人与各规格空位，缺省原规格，改选无空位规格时标错禁用
    const pvBad = {kind: "swap", pool: "pool-public", person: "PERSON5", job: "PERSON5", name: "PERSON5", spec: "s2b", orig_spec: "s2a", spec_name: "nodeB-1GPU",
      port: "15003", image: "registry.local/lab/ubuntu:base", image_src: "这人的设置", run_cmd: "sleep infinity", nodes: ["root@192.0.2.9", "root@192.0.2.10"],
      specs: OV.fleet.ops.pools["pool-public"].specs,
      items: [{item: "作业名", ok: true, note: "PERSON5"}, {item: "端口", ok: true, note: "15003（沿用原端口）"}, {item: "镜像", ok: true, note: "img"},
        {item: "配额", ok: true, note: "公用池开完 2 台"}, {item: "规格", ok: false, note: "nodeB-1GPU，上次核对时空 0 / 4"}]};
    const sw = run(C, `FWIZ = {kind: "swap", sid: "srv-d", pool: "pool-public", person: "PERSON5", spec: "s2b", ack: true, newp: "", adv: true, pv: ${JSON.stringify(pvBad)}}; wizForm()`);
    has(sw, 'data-ws="s2a"'); has(sw, 'data-ws="s2b"'); has(sw, "原规格 · 空 2/4"); has(sw, "空 0/4");
    has(sw, "规格不对，改好才能开始"); has(sw, "<span>规格</span><span>nodeB-1GPU</span>");
    ok(/data-fop="wizgo" disabled/.test(sw), "无空位规格不该允许提交");
    // 换节点向导：无选人区、当前规格禁用标「当前」、未选目标规格提示先选、带本地盘风险确认、换节点标题与进度条
    const mv0 = run(C, 'FWIZ = {kind: "move", sid: "srv-d", pool: "pool-public", person: "PERSON3", spec: null, ack: false, newp: "", adv: false, pv: {orig_spec: "s2a", specs: D.fleet.ops.pools["pool-public"].specs, items: [{item: "规格", ok: false, note: "要选目标规格"}]}}; wizForm()');
    has(mv0, "换到哪个节点（规格）？"); ok(!mv0.includes('data-wp='), "换节点不该出现选人按钮");
    ok(/data-ws="s2a" disabled/.test(mv0), "换节点里当前规格必须禁用"); has(mv0, "当前 · 空 2/4");
    has(mv0, "先选一个目标规格"); has(mv0, "换节点会清空"); has(mv0, "已和 PERSON3 说好，本地盘可以清空");
    has(run(C, 'opStrip(fPanel(), DH.srv("srv-d"))'), "换节点向导开着");
    // 换节点完成进度条：显示新规格与新连接命令
    const prog = run(C, 'opProgress({kind: "move", t0: D.generated - 60, active: false, error: null, ids: ["srv-d"], spec: "s2b", spec_name: "nodeB-1GPU", steps: [{name: "登录", state: "ok", note: "u"}], conn: {sid: "10-15003", holder: "PERSON3", cmd: "ssh -p 15003 root@192.0.2.10", spec: "nodeB-1GPU", mine: false}})');
    has(prog, "换节点（→ nodeB-1GPU）完成"); has(prog, "ssh -p 15003 root@192.0.2.10");
    run(C, "FWIZ = null");
  });
  t("overview", "资源池实时余量弹窗（#328）：操作栏入口、各池规格与满池提示、未登录不触发验证码、刷新同步更新状态", () => {
    const C = ovCtx(OV, RR, "#/hosts/scm");
    const fl = page(C, "#/hosts/scm");
    has(fl, 'id="fleet-pools"');
    has(fl, "池余量");
    // 打开弹窗：展示所有池与规格余量、不可排队/排队数与满池空规格提示
    const popOpen = run(C, `(() => {
      D.fleet.ops.pools["pool-full"] = {private: false, specs: []};
      D.fleet.ops.pools["pool-public"].specs[1].isSchedule = "0";
      D.fleet.ops.session = {logged_in: true, state: "ok"};
      POP = {k: "pools", id: "", route: "#/hosts/scm", trigger: "fleet-pools"};
      return poolsPop();
    })()`);
    has(popOpen, "pool-public");
    has(popOpen, "pool-full");
    has(popOpen, "空 2 / 4");
    has(popOpen, "不可排队");
    has(popOpen, "暂无可用（可能已满）");
    has(popOpen, 'data-fop="pools-refresh"');
    ok(!/data-fop="pools-refresh"[^>]*disabled/.test(popOpen), "已登录时刷新余量按钮应可点");
    // 未登录态：提示先补登且禁用刷新，绝不触发验证码
    const popNoSess = run(C, 'D.fleet.ops.session = {logged_in: false, state: "none"}; poolsPop()');
    has(popNoSess, "平台未登录或已失效，请先在首页补登后再刷新");
    ok(/data-fop="pools-refresh"[^>]*disabled/.test(popNoSess), "未登录时刷新按钮应禁用");
    // syncPoolsState 同步更新 OPS 与 D.fleet.ops
    const synced = run(C, 'syncPoolsState({t: 1794000999, pools: {"pool-x": {known: false, private: true, specs: [{specificationId: "sx", specificationName: "gpu-x", quantityAvailable: 3, specificationAmount: 4}]}}, session: {logged_in: true, state: "ok"}}); JSON.stringify({t: fops().pools_t, n: Object.keys(fops().pools).length, sp: poolSpecs("pool-x")[0]?.quantityAvailable})');
    ok(synced === JSON.stringify({t: 1794000999, n: 1, sp: 3}), `syncPoolsState 结果不符：${synced}`);
    // known: false 的陌生池出现在 poolsPop() 中，但绝不污染卡片墙 fPools() / hostsPage()
    const fpNames = run(C, 'JSON.stringify(fPools().map(x => x[0]))');
    ok(!JSON.parse(fpNames).includes("pool-x"), `known:false 池不应进入卡片墙 fPools：${fpNames}`);
    has(run(C, "poolsPop()"), "pool-x");
    ok(!run(C, "POP = null; hostsPage()").includes("pool-x"), "known:false 池不应在卡片墙渲染空分组");
  });
  ta("overview", "refreshPools（#328）：正确解析 postJSON Response（成功同步状态、HTTP 409/403 报错且不误报成功）", async () => {
    const C = ovCtx(OV, RR, "#/hosts/scm");
    // 1) 成功分支：Response.json() 解析并同步 OPS / D.fleet.ops
    await run(C, `(() => {
      POP = {k: "pools", id: "", route: "#/hosts/scm", trigger: "fleet-pools"};
      fetch = async (u, o) => {
        if (u !== "fleet/pools/refresh" || o.method !== "POST") throw new Error("unexpected " + u);
        return {ok: true, status: 200, json: async () => ({
          t: 1794001234, cached: false, stale: false, note: null,
          pools: {"pool-refreshed": {known: false, private: false, specs: [{specificationId: "sr", specificationName: "gpu-r", quantityAvailable: 5, specificationAmount: 8}]}},
          session: {logged_in: true, state: "ok"}
        })};
      };
      return refreshPools();
    })()`);
    ok(run(C, 'fops().pools_t') === 1794001234, "refreshPools 未更新 pools_t");
    ok(run(C, 'poolSpecs("pool-refreshed")[0]?.quantityAvailable') === 5, "refreshPools 未更新 pools.specs");
    ok(run(C, 'POP.note') === "已从平台刷新最新余量" && !run(C, 'POP.err'), "成功刷新提示不符");

    // 2) HTTP 409 报错分支：显示服务端 error，绝不误报成功
    await run(C, `(() => {
      fetch = async () => ({ok: false, status: 409, json: async () => ({error: "这台看板服务是备用"})});
      return refreshPools();
    })()`);
    ok(run(C, 'POP.err') === "这台看板服务是备用", "HTTP 409 错误未显示：" + run(C, 'POP.err'));
    ok(!run(C, 'POP.note'), "HTTP 409 不应设置成功 note");
  });
  ta("overview", "kamark 二次确认（#396）：点「这是保活」弹出 popConfirm 展示匹配关键字，确认后才 POST fleet/keepalive", async () => {
    const C = ovCtx(OV, RR, "#/hosts/scm/srv/srv-h"), sent = [];
    run(C, "probeNow = async () => {};");
    C.fetch = async (u, o) => {
      sent.push([u, o?.body ? JSON.parse(o.body) : null]);
      if (u === "fleet/op/keepalive") return {ok: true, status: 200, json: async () => ({ok: true})};
      return {ok: true, status: 200, json: async () => structuredClone(OV)};
    };
    const d0 = drw(C, "#/hosts/scm/srv/srv-h");
    has(d0, 'data-fop="kamark" data-id="srv-h" data-name="100"');
    ok(!d0.includes('data-fop="kamarkgo"'), "未点按钮前不应展开确认弹窗");
    // 点击「这是保活」只打开确认弹窗，不直接发 POST
    await run(C, 'fopAct("kamark", {ids: ["srv-h"], name: "100"})');
    ok(sent.length === 0, "点「这是保活」不应绕过二次确认直接 POST");
    const d1 = drw(C, "#/hosts/scm/srv/srv-h");
    has(d1, "将「train.py」标记为保活？");
    has(d1, "<code>/data/share/person7/exp/train.py</code>", "弹窗应明确展示要写入的匹配关键字");
    has(d1, 'data-fop="kamarkgo" data-id="srv-h" data-name="100"');
    // 点击「确认标记」后发 POST fleet/op/keepalive 并关闭弹窗
    await run(C, 'fopAct("kamarkgo", {ids: ["srv-h"], name: "100"})');
    ok(sent.some(([u, b]) => u === "fleet/op/keepalive" && b?.id === "srv-h" && b?.pid === 100), "确认后应 POST fleet/op/keepalive：" + JSON.stringify(sent));
    ok(run(C, "POP") === null, "提交成功后应关闭确认弹窗");
  });
  ta("overview", "共有型算力池管理员 GUI 新建/编辑/删除与公网/普通用户权限隔离（#240、#330）", async () => {
    const OPTS = {
      pools: [{id: "shared", host_id: "pool", label: "共有算力池", hosts: ["srv-a"], members: ["amy", "bob"], exclusive: false, worker_home: "/data/me/labmon", user_root_prefix: "/data/{user}", lists: 2},
              {id: "otherp", host_id: "pool:otherp", label: "另一个池", hosts: ["srv-busy"], members: ["bob"], exclusive: true, worker_home: "/data/me/labmon", user_root_prefix: null, lists: 0}],
      hosts: [
        {id: "srv-a", label: "srv-a（A6000）", worker_home: "/data/me/labmon", returned: false, standalone: false, borrow: false, share_host: true, eligible: true, why: "", pool_id: "shared", pool_label: "共有算力池", from_fleet: false, fleet_holder: "", can_demote: false, demote_why: ""},
        {id: "srv-c", label: "srv-c（同域空闲）", worker_home: "/data/me/labmon", returned: false, standalone: false, borrow: false, share_host: true, eligible: true, why: "", pool_id: null, pool_label: null, from_fleet: true, fleet_holder: "OWNER", can_demote: true, demote_why: ""},
        {id: "srv-busy", label: "srv-busy（他池）", worker_home: "/data/me/labmon", returned: false, standalone: false, borrow: false, share_host: true, eligible: true, why: "", pool_id: "otherp", pool_label: "另一个池", from_fleet: false, fleet_holder: "", can_demote: false, demote_why: ""},
        {id: "srv-diff", label: "srv-diff（异域）", worker_home: "/data/other/labmon", returned: false, standalone: false, borrow: false, share_host: true, eligible: true, why: "", pool_id: null, pool_label: null, from_fleet: true, fleet_holder: "PERSON3", can_demote: false, demote_why: "主机上仍有 1 个在跑任务，暂不可撤回常驻"},
        {id: "srv-ind", label: "srv-ind（独立）", worker_home: "~/.local/work/labmon", returned: false, standalone: true, borrow: false, share_host: true, eligible: false, why: "独立主机不共享集群 worker_home，不可入池", pool_id: null, pool_label: null, from_fleet: false, fleet_holder: "", can_demote: false, demote_why: ""},
      ],
      fleet_servers: [
        {id: "srv-d", label: "srv-d", holder: "OWNER", pool: "pool-public", state: "monitor_only", status: "仅监控", why: "仅监控，尚未登记为常驻主机（可点击右侧「登记为常驻」以加入算力池）", can_manage: true, can_promote: true},
        {id: "srv-e", label: "srv-e", holder: "PERSON2", pool: "pool-public", state: "borrowed", status: "借用中", why: "借用中，不可入池（共有算力池仅支持常驻主机，与借卡解耦）", can_manage: false, can_promote: false},
      ],
      users: [{name: "amy", fleet_person: "OWNER"}, {name: "bob", fleet_person: "PERSON3"}],
      error: null,
    };
    // 1. 空池态：管理员侧栏始终显示「算力池」，打开 #/pool 显示空态与「+ 新建算力池」；非池成员普通用户严格隐藏
    const S0 = JSON.parse(JSON.stringify(OV)); S0.pool = null;
    const A0 = accCtx(S0, ADMIN_ME);
    page(A0, "#/pool");
    has(el(A0, "side").innerHTML, 'href="#/pool"', "管理员空池态侧栏必须常驻算力池入口");
    const p0 = [el(A0, "top").innerHTML, el(A0, "view").innerHTML].join("\n");
    clean(p0, "#240 管理员空池态");
    has(p0, "还没有配置共有型算力池"); has(p0, 'data-drw="#/pool/new"');
    const U0 = accCtx(S0, {...OWNER_ME, admin: false, pools: [], pool_member: false});
    page(U0, "#/");
    ok(!el(U0, "side").innerHTML.includes('href="#/pool"'), "非池成员普通用户侧栏不应显示算力池");
    page(U0, "#/pool/new");
    ok(!run(U0, "DKEY"), "普通用户不能打开算力池管理抽屉");

    // 2. 普通池成员：#/pool 无新建、无编辑按钮
    const UM = accCtx(OV, {...OWNER_ME, admin: false, pools: ["pool"], pool_member: true});
    const umHtml = page(UM, "#/pool");
    clean(umHtml, "#240 普通池成员视图");
    ok(!umHtml.includes("新建算力池") && !umHtml.includes('data-drw="#/pool/edit/'), "普通池成员不应出现新建或编辑按钮");

    // 3. 公网管理员（即便 ops=true）：新建与编辑按钮灰显并提示仅内网可改，抽屉只读不发请求
    const PUB = accCtx(OV, {...ADMIN_ME, entry: "public", ops: true});
    let pubFetched = false;
    PUB.fetch = () => { pubFetched = true; return Promise.resolve({ok: false, status: 404, json: async () => ({})}); };
    const pubHtml = page(PUB, "#/pool");
    clean(pubHtml, "#240 公网管理员算力池页");
    ok(/disabled[^>]*>\+ 新建算力池/.test(pubHtml), "公网管理员新建按钮必须灰显禁用");
    ok(/disabled[^>]*>.*编辑/.test(pubHtml), "公网管理员编辑按钮必须灰显禁用");
    has(tips(pubHtml), "仅内网入口可新建、编辑或删除算力池");
    const pubDrw = page(PUB, "#/pool/new");
    clean(pubDrw, "#240 公网管理员新建抽屉只读");
    ok(!pubFetched, "公网管理员打开抽屉不应请求 /api/pools/options");
    ok(!pubDrw.includes('data-pl="save"'), "公网管理员抽屉不应出现保存按钮");

    // 4. 内网管理员新建/编辑/删除全流程：无 <select>、2 项分段按钮、异域与他池主机标灰、popConfirm 删除
    const A = accCtx(OV, ADMIN_ME);
    run(A, `POSTED = []; collectNow = () => {};`);
    A.fetch = (u, o) => {
      if (u.startsWith("api/pools/options")) return Promise.resolve({ok: true, json: async () => OPTS});
      A.POSTED.push([u, o?.body ? JSON.parse(o.body) : null]);
      return Promise.resolve({ok: true, json: async () => ({msg: "操作成功"})});
    };
    page(A, "#/pool/new");
    await new Promise(r => setTimeout(r, 0));
    const drwNew = el(A, "drwp").innerHTML;
    clean(drwNew, "#240 新建算力池抽屉");
    ok(!/<select\b/i.test(drwNew), "新建/编辑算力池抽屉绝不使用 <select>");
    has(drwNew, 'class="seg form-seg"');
    has(drwNew, 'role="radiogroup"'); has(drwNew, "独占模式"); has(drwNew, "开放模式");
    has(drwNew, '<footer class="dft">');
    has(drwNew, "已归属「另一个池」"); has(drwNew, "独立主机不共享集群 worker_home");
    has(drwNew, "管理员默认有权使用所有算力池"); has(drwNew, "全部普通用户");
    // #330 / #434：明确区分 worker_home 与 user_root_prefix，分节展示组内服务器并提供一键登记/撤回常驻按钮
    ok(!drwNew.includes("已锁定共享目录"), "不应再出现易混淆的「已锁定共享目录」文案");
    ok(!drwNew.includes("请先在 hosts.toml 登记为常驻"), "旧静态提示文案应已移除");
    has(drwNew, "池内调度元数据目录"); has(drwNew, "user_root_prefix"); has(drwNew, "{user}"); has(drwNew, "{person}"); has(drwNew, "{disk_dir}");
    ok(/id="plurpwarn"[^>]*display:none/.test(drwNew), "#800：未选普通成员时不应显示多人池目录围栏提醒");
    has(drwNew, "可选调度主机"); has(drwNew, "组内服务器（未登记为常驻 · 2 台）");
    has(drwNew, "借用中，不可入池"); ok(!drwNew.includes("已关机"), "入池候选里不该再有已关机的组内服务器（#632）");
    has(drwNew, 'data-pl="promask" data-v="srv-d"');
    ok(!drwNew.includes('data-pl="promask" data-v="srv-e"'), "借用中组内服务器不应出现登记为常驻按钮");
    has(drwNew, 'data-pl="demask" data-v="srv-c"', "源自组内且未入池空闲主机应出现撤回常驻按钮");
    has(tips(drwNew), "主机上仍有 1 个在跑任务，暂不可撤回常驻");
    has(drwNew, 'href="#/hosts/scm/srv/srv-d"'); has(drwNew, 'href="#/hosts/scm"');
    has(drwNew, "检测到多个不同");
    // #434：测试「登记为常驻」二次确认勾选与提交后刷新 options，以及「撤回常驻」流程
    run(A, `poolAct("promask", {v: "srv-d"})`);
    const drwProm = el(A, "drwp").innerHTML;
    clean(drwProm, "#434 登记为常驻二次确认弹窗");
    has(drwProm, "已与持有人（OWNER）说好");
    ok(/data-pl="promgo"[^>]*disabled/.test(drwProm), "未勾选已与持有人说好时确认登记按钮应禁用");
    run(A, `poolInput({dataset: {plf: "promAck"}, checked: true}, "change")`);
    ok(!/data-pl="promgo"[^>]*disabled/.test(el(A, "drwp").innerHTML), "勾选确认后应可提交登记");
    await run(A, `poolAct("promgo", {v: "srv-d"})`);
    const promReq = run(A, "POSTED.find(x => x[0] === 'api/fleet/promote')");
    ok(promReq && promReq[1]?.id === "srv-d" && promReq[1]?.confirmed === true, "登记载荷不对：" + JSON.stringify(promReq));
    run(A, `poolAct("demask", {v: "srv-c"})`);
    const drwDem = el(A, "drwp").innerHTML;
    clean(drwDem, "#434 撤回常驻确认弹窗");
    has(drwDem, 'data-pl="demgo" data-v="srv-c"');
    await run(A, `poolAct("demgo", {v: "srv-c"})`);
    const demReq = run(A, "POSTED.find(x => x[0] === 'api/fleet/demote')");
    ok(demReq && demReq[1]?.id === "srv-c", "撤回载荷不对：" + JSON.stringify(demReq));
    run(A, "POSTED = []");
    // 勾选 srv-c 后，异域 srv-diff 自动标灰并显示 worker_home 不同原因；测试 user_root_prefix 校验与保存
    run(A, `poolInput({dataset: {plf: "id"}, value: "gpu2"}, "change");
      poolInput({dataset: {plf: "label"}, value: "GPU 池 2"}, "change");
      poolInput({dataset: {plf: "user_root_prefix"}, value: "relative/path"}, "change");
      poolInput({dataset: {plf: "host", v: "srv-c"}, checked: true}, "change");
      poolInput({dataset: {plf: "member", v: "amy"}, checked: true}, "change");
      poolAct("mode", {v: "0"});`);
    has(el(A, "drwp").innerHTML, "成员项目目录围栏须为绝对路径", "相对路径 user_root_prefix 应被前端校验拦截");
    // #800：多人池勾选普通成员且 user_root_prefix 留空时给出非阻断推荐提示，不禁用保存；填入合法路径后提示收起
    run(A, `poolInput({dataset: {plf: "user_root_prefix"}, value: ""}, "change");`);
    const blankUrp = el(A, "drwp").innerHTML;
    has(blankUrp, "推荐多人共享盘算力池配置", "选中普通成员且留空 user_root_prefix 时应展示推荐提示");
    ok(!/id="plurpwarn"[^>]*display:none/.test(blankUrp), "多人池留空时 plurpwarn 应可见");
    ok(!/data-pl="save"[^>]*disabled/.test(blankUrp), "留空 user_root_prefix 为推荐引导，不得阻断保存");
    run(A, `poolInput({dataset: {plf: "user_root_prefix"}, value: "/root/data1/{user}"}, "change");`);
    ok(/id="plurpwarn"[^>]*display:none/.test(el(A, "drwp").innerHTML), "填写 user_root_prefix 后推荐提示应收起");
    const afterPick = el(A, "drwp").innerHTML;
    clean(afterPick, "#240/#330 选机后异域主机标灰");
    ok(!afterPick.includes('data-pl="smode"') && !afterPick.includes("调度方式"), "#671 PR4a：池只用共享队列，抽屉没有调度方式开关");
    has(afterPick, "worker_home 不同"); has(afterPick, "池调度目录");
    ok(!afterPick.includes("已锁定共享目录"), "选机后也不应出现「已锁定共享目录」");
    await run(A, `poolAct("save", {})`);
    const saved = run(A, "POSTED[0]");
    ok(saved && saved[0] === "api/pools/save" && saved[1].id === "gpu2" && saved[1].create === true && saved[1].exclusive === false
       && saved[1].hosts[0] === "srv-c" && saved[1].members[0] === "amy" && saved[1].user_root_prefix === "/root/data1/{user}",
       "保存载荷不对：" + JSON.stringify(saved));
    ok(!("shared" in saved[1]), "保存载荷不再带 shared");

    // 编辑态：ID 只读，删除走 popConfirm，有活跃清单时默认禁用确认、勾强制删除后提交 api/pools/remove
    page(A, "#/pool/edit/shared");
    await new Promise(r => setTimeout(r, 0));
    const drwEdit = el(A, "drwp").innerHTML;
    clean(drwEdit, "#240 编辑算力池抽屉");
    ok(!/<select\b/i.test(drwEdit), "编辑抽屉也不使用 <select>");
    ok(/data-plf="id"[^>]*readonly/.test(drwEdit), "编辑态池 ID 必须只读");
    // 有未完成清单的池即使取消勾选原机，仍锁定原共享域防止误切到异域
    run(A, `poolInput({dataset: {plf: "host", v: "srv-a"}, checked: false}, "change")`);
    has(el(A, "drwp").innerHTML, "有未完成清单时不可切换", "有未完成清单的池清空勾选后仍应锁定原共享域");
    run(A, `poolInput({dataset: {plf: "host", v: "srv-a"}, checked: true}, "change")`);
    has(drwEdit, 'data-pl="delask"');
    run(A, `poolAct("delask", {})`);
    const drwDel = el(A, "drwp").innerHTML;
    clean(drwDel, "#240 删除二次确认弹窗");
    has(drwDel, "该算力池当前仍有 2 条没跑完的清单");
    ok(/data-pl="delgo"[^>]*disabled/.test(drwDel), "有活跃清单未勾强制删除时确认按钮应禁用");
    run(A, `poolInput({dataset: {plf: "forceDel"}, checked: true}, "change")`);
    ok(!/data-pl="delgo"[^>]*disabled/.test(el(A, "drwp").innerHTML), "勾选强制删除后确认按钮应可点");
    await run(A, `poolAct("delgo", {})`);
    const removed = run(A, "POSTED[1]");
    ok(removed && removed[0] === "api/pools/remove" && removed[1].id === "shared" && removed[1].force === true, "删除载荷不对：" + JSON.stringify(removed));

    // 5. 恶意字符串在候选主机名、worker_home、成员名、user_root_prefix 与 fleet_servers 中全部转义
    const EVIL_OPTS = JSON.parse(JSON.stringify(OPTS));
    EVIL_OPTS.hosts[1].label = "机" + BAD;
    EVIL_OPTS.hosts[3].worker_home = "/d/" + BAD;
    EVIL_OPTS.users[0].fleet_person = "人" + BAD;
    EVIL_OPTS.fleet_servers[0].label = "组" + BAD;
    EVIL_OPTS.fleet_servers[0].holder = "持" + BAD;
    EVIL_OPTS.fleet_servers[0].why = "因" + BAD;
    const AE = accCtx(OVE, ADMIN_ME);
    AE.fetch = () => Promise.resolve({ok: true, json: async () => EVIL_OPTS});
    page(AE, "#/pool/new");
    await new Promise(r => setTimeout(r, 0));
    clean(el(AE, "drwp").innerHTML, "#240 恶意候选数据转义");
  });
  t("overview", "#319 首页平台登录态提示条（仅 canOps 管理员）与「本期不续」徽标/按钮", () => {
    // 1. 正常登录态（state="ok"）：首页不占版面，无 #sessbar
    const okHtml = page(O, "#/");
    ok(!okHtml.includes('id="sessbar"'), "正常登录态首页不应渲染 #sessbar");

    // 2. 快过期（state="expiring"）：仅对 canOps 管理员显示温和提示条与「续登」
    const OV_EXP = structuredClone(OV);
    OV_EXP.fleet.ops.session = {logged_in: true, at: OV.generated - 38 * 3600, until: OV.generated + 6 * 3600, state: "expiring", probe_t: OV.generated - 1800, probe_err: null, lost_at: null, lost_why: null};
    const OE = ovCtx(OV_EXP, RR, "#/");
    run(OE, 'ME = {name: "boss", admin: true, ops: true, write: true, scopes: ["admin", "read", "project"]}; render(true)');
    const hExp = el(OE, "view").innerHTML;
    clean(hExp, "sessionBar expiring");
    has(hExp, 'id="sessbar"', "expiring 应渲染 #sessbar");
    has(hExp, "平台登录即将过期", "expiring 应显示温和提示文案");
    has(hExp, ">续登</button>", "expiring 应提供「续登」按钮");
    ok(!hExp.includes('class="lanbar bad"'), "expiring 不应使用醒目红条样式");

    // 普通用户（非 canOps）：即使 expiring/expired 也不渲染 #sessbar
    run(OE, 'ME = {name: "amy", admin: false, ops: false, write: true, scopes: ["read", "project"]}; render(true)');
    ok(!el(OE, "view").innerHTML.includes('id="sessbar"'), "普通用户首页不应渲染 #sessbar");

    // 3. 已失效（state="expired"）+ 开启 auto_renew + 单台「本期不续」豁免
    const OV_LOST = structuredClone(OV);
    OV_LOST.fleet.ops.session = {logged_in: false, at: null, until: null, state: "expired", probe_t: OV.generated - 600, probe_err: null, lost_at: OV.generated - 600, lost_why: "令牌失效"};
    const srvB = OV_LOST.fleet.servers.find(x => x.id === "srv-b");
    OV_LOST.fleet.ops.auto_renew = {enabled: true, window_h: 24, force_warn_min: 60, force_renew_min: 30,
      skip: {"srv-b": {lease_end: srvB.lease_end, by: "boss", t: OV.generated - 300}}, tried: {}};
    const OL = ovCtx(OV_LOST, RR, "#/");
    run(OL, 'ME = {name: "boss", admin: true, ops: true, write: true, scopes: ["admin", "read", "project"]}; render(true)');
    const hLost = el(OL, "view").innerHTML;
    clean(hLost, "sessionBar expired");
    has(hLost, 'class="lanbar bad" id="sessbar"', "expired 应渲染醒目红条");
    has(hLost, ">立即登录</button>", "expired 应提供「立即登录」按钮");

    // 组内卡片与抽屉展示「本期不续」徽标与「恢复自动续租」/「本期不续」切换按钮
    const hFleet = page(OL, "#/hosts/scm");
    clean(hFleet, "fleet skipBadge");
    has(hFleet, ">本期不续</span>", "标了本期不续的服务器卡片应显示「本期不续」徽标");
    const hDrwB = page(OL, "#/hosts/scm/srv/srv-b");
    clean(hDrwB, "fleet srv-b drawer");
    has(hDrwB, ">恢复自动续租</button>", "已豁免服务器抽屉应显示「恢复自动续租」按钮");
    const hDrwD = page(OL, "#/hosts/scm/srv/srv-d");
    clean(hDrwD, "fleet srv-d drawer");
    has(hDrwD, ">本期不续</button>", "开启自动续租后未豁免服务器抽屉应显示「本期不续」按钮");
  });

  t("overview", "#321 异常停机自动拉起单台「不自动拉起」徽标/按钮与未登录补登条", () => {
    const OV_REC = structuredClone(OV);
    OV_REC.fleet.ops.session = {logged_in: false, at: null, until: null, state: "none", probe_t: null, probe_err: null, lost_at: null, lost_why: null};
    OV_REC.fleet.ops.auto_renew = {enabled: false, window_h: 24, force_warn_min: 60, force_renew_min: 30, skip: {}, tried: {}};
    OV_REC.fleet.ops.auto_recover = {enabled: true, down_min: 3, cool_min: 30,
      skip: {"srv-d": {by: "boss", t: OV.generated - 300}}, tried: {}, cooldown: {}};
    const OR = ovCtx(OV_REC, RR, "#/");
    run(OR, 'ME = {name: "boss", admin: true, ops: true, write: true, scopes: ["admin", "read", "project"]}; render(true)');
    const hHome = el(OR, "view").innerHTML;
    clean(hHome, "sessionBar auto_recover");
    has(hHome, 'class="lanbar bad" id="sessbar"', "仅开 auto_recover 且未登录时首页应渲染醒目补登条");
    has(hHome, "自动拉起已暂停", "补登条文案应提及自动拉起");
    has(hHome, ">立即登录</button>", "应提供「立即登录」按钮");

    const hFleet = page(OR, "#/hosts/scm");
    clean(hFleet, "fleet skipRecoverBadge");
    has(hFleet, ">不自动拉起</span>", "已豁免主机卡片应显示「不自动拉起」徽标");
    const hDrwD = page(OR, "#/hosts/scm/srv/srv-d");
    clean(hDrwD, "fleet srv-d recover drawer");
    has(hDrwD, ">恢复自动拉起</button>", "已豁免主机抽屉应显示「恢复自动拉起」按钮");
    const hDrwE = page(OR, "#/hosts/scm/srv/srv-e");
    clean(hDrwE, "fleet srv-e recover drawer");
    has(hDrwE, ">不自动拉起</button>", "掉线未豁免主机抽屉也应显示「不自动拉起」按钮");
    const hHostA = page(OR, "#/host/srv-a");
    clean(hHostA, "host srv-a recover button");
    has(hHostA, ">不自动拉起</button>", "自用主机页概况条应显示「不自动拉起」按钮");
  });

  t("overview", "#750 总览常驻平台登录有效期胶囊（唯一 plogin 弹窗）与移动端 .pop 防失焦位移及表单提交", () => {
    const count = (s, sub) => s.split(sub).length - 1;
    // 1. 正常登录态（state="ok"）：无 #sessbar，总览顶栏显示剩余有效期胶囊与唯一 plogin 续登按钮
    const OV_OK = structuredClone(OV);
    OV_OK.fleet.ops.session = {logged_in: true, at: OV.generated - 12 * 3600, until: OV.generated + 36 * 3600, state: "ok", probe_t: OV.generated - 900, probe_err: null, lost_at: null, lost_why: null};
    const OO = ovCtx(OV_OK, RR, "#/");
    run(OO, 'ME = {name: "boss", admin: true, ops: true, write: true, scopes: ["admin", "read", "project"]}; render(true)');
    const topOk = el(OO, "top").innerHTML, viewOk = el(OO, "view").innerHTML, hOk = topOk + viewOk;
    clean(hOk, "#750 home ok");
    ok(!hOk.includes('id="sessbar"'), "正常态不渲染 #sessbar");
    has(topOk, 'id="home-psess"', "正常态应在总览顶栏渲染平台登录有效期胶囊");
    ok(!viewOk.includes('id="home-psess"'), "正常态平台登录有效期胶囊不应留在内容区");
    has(topOk, "平台登录 · 剩 ", "正常态应显示剩余有效期");
    has(topOk, run(OO, `ts(${OV_OK.fleet.ops.session.until})`), "悬停提示应含精确到期时刻");
    has(topOk, run(OO, `ts(${OV_OK.fleet.ops.session.probe_t})`), "悬停提示应含最近探活时刻");
    ok(count(hOk, 'id="home-plogin"') === 1, "正常态全页应仅渲染 1 处 home-plogin 按钮");
    has(topOk, ">续登</button>", "正常态胶囊应提供「续登」按钮");

    // 打开 plogin 弹窗：全页仅 1 处弹窗，且 capBox 为语义化 <form method="post" data-fop-form="go">
    run(OO, 'POP = {k: "plogin", id: "", route: "#/", trigger: "home-plogin"}; FCAP = {code: "AB12", tok: "t1", input: "", t: Date.now(), next: {act: "login", body: {}}, pop: "plogin"}; render(false)');
    const hCap = el(OO, "top").innerHTML + el(OO, "view").innerHTML;
    clean(hCap, "#750 plogin capBox");
    ok(count(hCap, 'id="home-plogin"') === 1, "展开弹窗时全页仍仅 1 处 home-plogin");
    ok(count(hCap, 'id="fcapin"') === 1, "展开弹窗时全页应仅 1 处验证码输入框");
    has(hCap, '<form method="post" data-fop-form="go">', "capBox 应包裹语义化 post form");
    has(hCap, '<button type="submit" class="btn pri" data-fop="go"', "登录按钮应为 type=submit");
    has(hCap, '<button type="button" class="btn" data-fop="popx" data-pop-x>取消</button>', "弹窗取消按钮应为 type=button");
    // 非弹窗态 capBox 的取消按钮同样显式 type="button"
    const hNonPopCap = run(OO, 'FCAP = {code: "CD34", tok: "t2", input: "", t: Date.now(), next: {act: "renew", body: {}}, pop: false}; capBox()');
    has(hNonPopCap, '<button type="button" class="btn " data-fop="close"', "非弹窗取消按钮也应显式 type=button");

    // 2. expiring（#sessbar 展开）：胶囊标橙，不重复挂第二个 plogin 弹窗 / 重复 id
    const OV_EX = structuredClone(OV_OK);
    OV_EX.fleet.ops.session = {logged_in: true, at: OV.generated - 40 * 3600, until: OV.generated + 8 * 3600, state: "expiring", probe_t: OV.generated - 600, probe_err: null, lost_at: null, lost_why: null};
    const OEX = ovCtx(OV_EX, RR, "#/");
    run(OEX, 'ME = {name: "boss", admin: true, ops: true, write: true, scopes: ["admin", "read", "project"]}; POP = {k: "plogin", id: ""}; FCAP = {code: "EF56", tok: "t3", input: "", t: Date.now(), next: {act: "login", body: {}}, pop: "plogin"}; render(true)');
    const topEx = el(OEX, "top").innerHTML, viewEx = el(OEX, "view").innerHTML, hEx = topEx + viewEx;
    has(viewEx, 'id="sessbar"', "expiring 应显示 #sessbar");
    has(topEx, 'class="psess warn" id="home-psess"', "expiring 胶囊应标橙且位于顶栏");
    ok(count(hEx, 'id="home-plogin"') === 1, "expiring 时全页只能有 1 处 home-plogin（不重复）");
    ok(count(hEx, 'id="fcapin"') === 1, "expiring 展开弹窗时全页只能有 1 处 fcapin（无双弹窗）");

    // 3. none 且自动运维关闭：无 #sessbar，胶囊标红并可点「登录」复用唯一 plogin 弹窗
    const OV_NONE = structuredClone(OV_OK);
    OV_NONE.fleet.ops.session = {logged_in: false, at: null, until: null, state: "none", probe_t: null, probe_err: null, lost_at: null, lost_why: null};
    OV_NONE.fleet.ops.auto_renew = {enabled: false, window_h: 24, force_warn_min: 60, force_renew_min: 30, skip: {}, tried: {}};
    OV_NONE.fleet.ops.auto_recover = {enabled: false, down_min: 3, cool_min: 30, skip: {}, tried: {}, cooldown: {}};
    const ON = ovCtx(OV_NONE, RR, "#/");
    run(ON, 'ME = {name: "boss", admin: true, ops: true, write: true, scopes: ["admin", "read", "project"]}; render(true)');
    const topNone = el(ON, "top").innerHTML, viewNone = el(ON, "view").innerHTML, hNone = topNone + viewNone;
    ok(!hNone.includes('id="sessbar"'), "自动运维关闭且未登录时不渲染 #sessbar");
    has(topNone, 'class="psess bad" id="home-psess"', "未登录胶囊应标红且位于顶栏");
    has(topNone, "平台未登录", "未登录应显示「平台未登录」");
    ok(count(hNone, 'id="home-plogin"') === 1, "未登录胶囊应提供唯一 home-plogin 按钮");
    has(topNone, ">登录</button>", "未登录胶囊按钮文案应为「登录」");

    // 4. 非管理员或无平台操作许可的管理员不展示胶囊
    run(OO, 'ME = {name: "amy", admin: false, ops: false, write: true, scopes: ["read", "project"]}; render(true)');
    ok(!(el(OO, "top").innerHTML + el(OO, "view").innerHTML).includes('id="home-psess"'), "普通用户不应展示平台登录有效期胶囊");
    run(OO, 'ME = {name: "boss", admin: true, ops: false, write: true, scopes: ["admin", "read", "project"]}; render(true)');
    ok(!(el(OO, "top").innerHTML + el(OO, "view").innerHTML).includes('id="home-psess"'), "无 ops 许可的管理员不应展示平台登录有效期胶囊");

    // 4b. #775 统一「主机」页（#/hosts 及全部 4 个子 Tab）的平台登录提示条与唯一 #home-plogin 契约
    const OV_LOST2 = structuredClone(OV_OK);
    OV_LOST2.fleet.ops.session = {logged_in: false, at: null, until: null, state: "expired", probe_t: OV.generated - 300, probe_err: "401", lost_at: OV.generated - 300, lost_why: "会话已失效"};
    for (const [label, snap, barExpected] of [["ok", OV_OK, false], ["expiring", OV_EX, true], ["expired", OV_LOST2, true]]) {
      for (const tabHash of ["#/hosts", "#/hosts/scm", "#/hosts/custom", "#/hosts/colab"]) {
        const OH = ovCtx(snap, RR, tabHash);
        run(OH, 'ME = {name: "boss", admin: true, ops: true, write: true, scopes: ["admin", "read", "project"]}; render(true)');
        const hh = el(OH, "view").innerHTML;
        ok(hh.includes('id="sessbar"') === barExpected, `${tabHash} (${label}) #sessbar 预期=${barExpected}`);
        const wantBtn = barExpected || tabHash === "#/hosts" ? 1 : 0;
        ok(count(hh, 'id="home-plogin"') === wantBtn, `${tabHash} (${label}) #home-plogin 数量应为 ${wantBtn}，实际 ${count(hh, 'id="home-plogin"')}`);
      }
    }
    // 普通用户与未配 SCM 环境在 #/hosts 各 Tab 绝不误显 #sessbar 或 #home-plogin
    const OHU = ovCtx(OV_EX, RR, "#/hosts");
    run(OHU, 'ME = {name: "amy", admin: false, ops: false, write: true, scopes: ["read", "project"]}; render(true)');
    ok(!el(OHU, "view").innerHTML.includes('id="sessbar"') && !el(OHU, "view").innerHTML.includes('id="home-plogin"'), "普通用户在 #/hosts 不得误显平台补登入口");
    const OV_NOSCM = structuredClone(OV_EX);
    OV_NOSCM.fleet = null;
    const OHN = ovCtx(OV_NOSCM, RR, "#/hosts");
    run(OHN, 'ME = {name: "boss", admin: true, ops: true, write: true, scopes: ["admin", "read", "project"]}; render(true)');
    ok(!el(OHN, "view").innerHTML.includes('id="sessbar"') && !el(OHN, "view").innerHTML.includes('id="home-plogin"'), "未配置 SCM 时 #/hosts 不得误显平台补登入口");

    // 4c. #775 独立主机工作盘告警唯一实现 workDiskAlertState：软配额预警（quota_warn）与 work_disk.disk_gate 均同步反映到 #/hosts/custom 摘要与告警条
    const OV_WD = structuredClone(OV_OK);
    OV_WD.hosts.push({
      id: "ext-quota-1", label: "EXT-Q1", worker_up: true, standalone: true, transport: "agent", log: [],
      caps: {source: "hosts", link: "agent", ops: ["status", "queue", "log"], runner: "worker", home: ["local", "ext-quota-1"], disk_scan: "work", claim: false, lifetime: "owned", deadline: false, billing: "none", platform_ops: "none", tenancy: "personal", keepalive: "none", pool: null},
      tags: [{k: "tenancy", text: "个人", cls: "b-mute"}],
      status: {t: OV.generated, running: [], waiting: [], info: {nproc: 8, gpus: []}},
      work_disk: {root: "/data/work", total: 600 * 1073741824, free: 500 * 1073741824, used: 100 * 1073741824, work_b: 95 * 1073741824, warn_gb: 20, stop_gb: 10, quota_gb: 100, low: false, quota_warn: true, projects: {}, dirs: [], reclaimable: []},
    });
    const OWD = ovCtx(OV_WD, RR, "#/hosts/custom");
    const hCustomQ = el(OWD, "view").innerHTML;
    has(hCustomQ, "1 台接近软配额", "quota_warn 独立机在 #/hosts/custom 摘要条应显示接近软配额");
    has(hCustomQ, 'class="fs warn"', "quota_warn 摘要项应标 warn 色");
    has(hCustomQ, "接近软配额 100 GiB", "#/hosts/custom 应渲染独立主机软配额告警正文");
    // work_disk.disk_gate.on 且 status.disk_gate = {on: false} 时不得被真值对象短路漏判（#775 预审回归）
    run(OWD, 'const h = D.hosts.find(x => x.id === "ext-quota-1"); h.status.disk_gate = {on: false, free_gb: 500}; h.work_disk.disk_gate = {on: true, why: "可用空间不足 10 GiB"}; render(true)');
    const hCustomG = el(OWD, "view").innerHTML;
    has(hCustomG, "1 台空间告警", "status.disk_gate.on=false 而 work_disk.disk_gate.on=true 时应标为空间告警");
    has(hCustomG, 'class="fs bad"', "disk_gate 摘要项应标 bad 色");
    has(page(OWD, "#/host/ext-quota-1"), "磁盘闸门已触发", "单机页应共用 workDiskAlertState 显示 work_disk.disk_gate");
    // fleetops onFleetPage()：#/hosts/scm 与 #/people 上触发 #fpanel 自动滚动，其余页不误触发（#775 预审回归）
    for (const [hsh, want] of [["#/hosts/scm", true], ["#/people", true], ["#/hosts", false], ["#/", false]]) {
      const OFP = ovCtx(OV_OK, RR, hsh);
      ok(run(OFP, "onFleetPage()") === want, `onFleetPage() 在 ${hsh} 预期=${want}`);
    }

    // 5. 移动端 .pop 锁定防位移：CSS 规则 + pointerdown/mousedown 锁住 fitPops 与 body.pop-tap-lock，解锁后恢复
    has(ovHtml, "body.pop-tap-lock #tabbar", "CSS 应在 pop-tap-lock 期间保持隐藏底栏");
    has(ovHtml, "body.pop-tap-lock .pop", "移动端 CSS 应在 pop-tap-lock 期间保持 .pop 贴底");
    has(ovHtml, "body.pop-tap-lock #drw .pane", "移动端 CSS 应在 pop-tap-lock 期间保持抽屉底部对齐 --kb");
    const OLK = ovCtx(OV_OK, RR, "#/");
    const lkRes = run(OLK, `(() => {
      const popNode = {kind: "pop"};
      const inp = {matches: s => s.includes("input"), closest: q => q === ".pop" ? popNode : null};
      const btn = {closest: q => q === ".pop" ? popNode : q.includes("button") ? btn : null};
      const out = {closest: () => null};
      document.activeElement = inp;
      const hitBtn = isPopTapAct(btn), hitInp = isPopTapAct(inp), hitOut = isPopTapAct(out);
      const SP = {};
      document.documentElement.style.setProperty = (k, v) => { SP[k] = v; };
      document.querySelectorAll = () => [];
      visualViewport = {height: 500, offsetTop: 0}; innerHeight = 800;
      fitPops();
      const kbBefore = SP["--kb"];
      popTapLock();
      const lockedCls = document.body.classList.contains("pop-tap-lock");
      visualViewport = {height: 800, offsetTop: 0};
      fitPops();
      const kbWhileLocked = SP["--kb"];
      popTapUnlock(0);
      const unlockedCls = document.body.classList.contains("pop-tap-lock");
      const kbAfterUnlock = SP["--kb"];
      return {hitBtn, hitInp, hitOut, kbBefore, lockedCls, kbWhileLocked, unlockedCls, kbAfterUnlock};
    })()`);
    ok(lkRes.hitBtn && !lkRes.hitInp && !lkRes.hitOut, "isPopTapAct 应仅匹配同一 .pop 内的非输入按钮: " + JSON.stringify(lkRes));
    ok(lkRes.kbBefore === "300px" && lkRes.lockedCls && lkRes.kbWhileLocked === "300px", "锁定期应加 body.pop-tap-lock 并冻结 --kb 更新: " + JSON.stringify(lkRes));
    ok(!lkRes.unlockedCls && lkRes.kbAfterUnlock === "0px", "解锁后应移除 pop-tap-lock 并重新量 --kb: " + JSON.stringify(lkRes));
  });

  ta("overview", "#356 组内统一「自动运维」右侧抽屉渲染、权限控制、保存交互与移动端响应式样式", async () => {
    const OV_AC = structuredClone(OV);
    OV_AC.fleet.ops.session = {logged_in: false, at: null, until: null, state: "none", probe_t: null, probe_err: null, lost_at: null, lost_why: null};
    OV_AC.fleet.ops.auto_renew = {enabled: false, window_h: 24, force_warn_min: 60, force_renew_min: 30, skip: {}, tried: {}};
    OV_AC.fleet.ops.auto_recover = {enabled: false, down_min: 3, cool_min: 30, skip: {}, tried: {}, cooldown: {}};

    // 1. 管理员+ops：首页顶栏不再渲染自动运维入口（#388），平台服务器页保留「自动运维」抽屉入口（#775）；默认关闭且未登录时不弹 #sessbar
    const OA = accCtx(OV_AC, {name: "boss", admin: true, ops: true, write: true, scopes: ["admin", "read", "project"]}, "#/");
    run(OA, "render(true)");
    const topHome = el(OA, "top").innerHTML;
    clean(topHome, "home topbar without auto-ops-home");
    ok(!topHome.includes('id="auto-ops-home"') && !topHome.includes("auto-ops-"), "管理员首页顶栏不应再显示「自动运维」按钮");
    ok(!topHome.includes("auto-cfg-") && !topHome.includes("auto-form"), "首页顶栏不应再挂复杂下拉表单浮层");
    ok(run(OA, 'navModel({kind: "home"}).top.some(x => x.k === "hosts" && x.href === "#/hosts")'), "导航模型顶层应提供统一「主机」入口");
    ok(!el(OA, "view").innerHTML.includes('id="sessbar"'), "自动续租与自动拉起均关闭且未登录时首页不应显示补登条");

    // 2. 组内服务器页：删除旧页内折叠卡片，点击标题行「自动运维」按钮走通用抽屉机制（#/hosts/scm/auto 与 #/hosts/scm/auto 均打开右侧抽屉）
    const hFleet = page(OA, "#/hosts/scm");
    clean(hFleet, "fleet page without inline autoOpsCard");
    has(hFleet, 'id="auto-ops-fleet"', "组内服务器标题行应显示「自动运维」抽屉入口按钮");
    has(hFleet, 'data-drw="#/hosts/scm/auto"', "组内「自动运维」按钮应通过 data-drw 打开抽屉");
    ok(!hFleet.includes("展开并定位到下方"), "组内「自动运维」按钮提示文案不应再提下方折叠模块");
    ok(!hFleet.includes('id="fleet-auto-ops"'), "组内服务器页正文不应再渲染旧页内折叠模块");
    ok(!hFleet.includes("auto-cfg-"), "组内操作区不应残留旧 autoCfgPop 按钮");

    const openHtml = drw(OA, "#/hosts/scm/auto");
    clean(openHtml, "fleet autoOpsDrawer");
    has(openHtml, 'id="fleet-auto-ops"', "打开 #/hosts/scm/auto 应在抽屉内渲染自动运维主体");
    has(openHtml, 'id="ao-guard"', "自动运维抽屉应包含保活守护区块");
    has(openHtml, 'id="ao-renew"', "自动运维抽屉应包含自动续租区块");
    has(openHtml, 'id="ao-recover"', "自动运维抽屉应包含平台异常停机自动拉起区块");
    has(openHtml, "自动续租（空闲温和 + 临期强续）", "应包含自动续租分组标题");
    has(openHtml, "平台异常停机自动拉起", "应包含平台异常停机自动拉起分组标题");
    has(openHtml, "默认关闭，保存后立即热生效，无需重启看板服务", "应说明默认关闭且热生效");
    has(openHtml, 'data-acsw="auto_renew"', "应包含 auto_renew 开关");
    has(openHtml, 'data-acsw="auto_renew_ignore_mine_lw"', "应包含自用机本地盘忽略勾选框");
    has(openHtml, "仅对自用机生效，组内他人机仍严格拦住本地盘大写入", "应说明仅对自用机生效");
    has(openHtml, 'data-acsw="auto_recover"', "应包含 auto_recover 开关");
    has(openHtml, 'data-gdsave', "应包含保活守护时间保存按钮");
    has(openHtml, 'class="dft ao-dft"', "抽屉底部应包含固定操作栏");
    has(openHtml, 'data-acsave', "应包含自动运维保存按钮");
    has(drw(OA, "#/hosts/scm/auto"), 'id="fleet-auto-ops"', "历史地址 #/hosts/scm/auto 也应直接打开自动运维抽屉");
    drw(OA, "#/hosts/scm/auto");

    // 3. 草稿校验、保存交互（POST /fleet/op/auto_config）、重置与关闭抽屉清理
    ok(run(OA, "autoPayload() === null"), "未修改任何配置时保存 payload 应为空");
    fire(OA, "change", {dataset: {acsw: "auto_renew_ignore_mine_lw"}, checked: true});
    ok(run(OA, "autoPayload()?.auto_renew_ignore_mine_lw === true"), "勾选忽略自用机本地盘风险后应产出保存 payload");
    run(OA, "autoReset()");
    ok(run(OA, "ACFG === null && autoPayload() === null"), "点击重置应清空未保存草稿");
    fire(OA, "input", {dataset: {acnum: "force_warn_min"}, value: "20"});
    fire(OA, "input", {dataset: {acnum: "force_renew_min"}, value: "30"});
    ok(run(OA, 'autoCheck().errs.some(e => e.includes("临期强续门槛不能大于临期强续预警"))'), "强续门槛大于预警时应报错");
    ok(run(OA, "autoPayload() === null"), "强续门槛大于预警时不应允许保存");
    fire(OA, "change", {dataset: {acsw: "auto_renew"}, checked: true});
    fire(OA, "input", {dataset: {acnum: "force_warn_min"}, value: "60"});
    fire(OA, "input", {dataset: {acnum: "force_renew_min"}, value: "30"});
    ok(run(OA, "autoPayload()?.auto_renew === true"), "修正为合法改动后应产出保存 payload");
    run(OA, `AC_POSTS = []; fleetPost = async (act, body) => { AC_POSTS.push([act, body]); return {...fops(), t: D.generated + 10, auto_renew: {...fops().auto_renew, enabled: true}}; }; collectNow = async () => {};`);
    await run(OA, "autoSave()");
    ok(run(OA, "AC_POSTS.length === 1 && AC_POSTS[0][0] === 'auto_config' && AC_POSTS[0][1].auto_renew === true"), "保存应提交至 POST /fleet/op/auto_config");
    has(el(OA, "drwp").innerHTML, "自动运维设置已保存并热生效", "保存成功后抽屉内应展示热生效反馈");
    run(OA, "closeDrw()");
    ok(run(OA, "DKEY === null && ACFG === null && GDDRAFT === null"), "关闭自动运维抽屉应清理非 busy 草稿与旧提示");

    // 热生效后跳回首页，未登录平台立即出现补登条
    const hHomeAfter = page(OA, "#/");
    has(hHomeAfter, 'class="lanbar bad" id="sessbar"', "开启自动续租后首页应立即显示平台补登提示条");

    // 4. 权限控制：普通用户完全不可见且打不开抽屉；无 ops 管理员只读（控件禁用且无保存按钮）
    run(OA, 'ME = {name: "amy", admin: false, ops: false, write: true, scopes: ["read", "project"]}; render(true)');
    ok(!el(OA, "top").innerHTML.includes("auto-ops-"), "普通用户首页顶栏不应看到自动运维入口");
    const hFleetUser = page(OA, "#/hosts/scm");
    ok(!hFleetUser.includes("fleet-auto-ops") && !hFleetUser.includes("auto-ops-"), "普通用户组内页不应看到自动运维入口");
    page(OA, "#/hosts/scm/auto");
    ok(run(OA, "DKEY === null"), "普通用户访问 #/hosts/scm/auto 不应打开自动运维抽屉");
    run(OA, 'ME = {name: "boss", admin: true, ops: false, write: true, scopes: ["admin", "read", "project"]}; render(true)');
    ok(!el(OA, "top").innerHTML.includes("auto-ops-home"), "无 ops 权限管理员首页顶栏不应看到自动运维跳转入口");
    const hNoOps = page(OA, "#/hosts/scm");
    has(hNoOps, 'id="auto-ops-fleet"', "无 ops 权限管理员组内页应保留只读入口按钮");
    const dNoOps = drw(OA, "#/hosts/scm/auto");
    has(dNoOps, 'id="fleet-auto-ops"', "无 ops 权限管理员可只读打开自动运维抽屉");
    ok(!dNoOps.includes("data-acsave") && !dNoOps.includes("data-gdsave"), "无 ops 权限管理员不应看到保存按钮");
    ok(run(OA, "autoPayload() === null && gdPayload() === null"), "无 ops 权限管理员不能产出保存 payload");

    // 5. 移动端响应式排版样式断言（@media (max-width: 720px)）
    const ovHtml = fs.readFileSync(path.join(__dirname, "../../../labmon/overview.html"), "utf8");
    const m720 = ovHtml.slice(ovHtml.indexOf("@media (max-width: 720px)"));
    has(m720, ".ao-grid { grid-template-columns: minmax(0, 1fr);", "窄屏下自动运维表单网格应为单列纵向布局");
    has(m720, "text-align: left;", "窄屏下数字输入框应左对齐");
    has(m720, "width: 100%;", "窄屏下数字输入框应全宽自适应");
    has(m720, ".ao-body .sw { width: 44px; height: 26px; }", "窄屏下开关应增大触控点击区");
    has(m720, ".ao-foot-acts .btn { min-height: 40px;", "窄屏下底部操作栏按钮应具备足够触控区");
    ok(!ovHtml.includes(".auto-ops > summary.ao-sum"), "旧页内折叠卡片样式应已清理");
    ok(!ovHtml.includes(".pop:has(> .auto-form)"), "旧 autoCfgPop 浮层样式应已清理");
  });

  t("overview", "#326 窗口内暂未自动续租原因卡片与主机概况条展示", () => {
    const OV_UX = structuredClone(OV);
    const s0 = OV_UX.fleet.servers[0];
    const m0 = OV_UX.fleet.mine[0];
    const s1 = OV_UX.fleet.servers[1];
    OV_UX.fleet.ops.auto_renew = {
      enabled: true, window_h: 24, force_warn_min: 60, force_renew_min: 30, ignore_mine_lw: false,
      skip: s1 ? {[s1.id]: {lease_end: s1.lease_end, by: "boss", t: OV_UX.generated - 60}} : {},
      tried: {},
      blocked: {
        [s0.id]: "本地盘写入 4.2 GiB",
        ...(m0 ? {[m0.id]: "在跑任务（train）"} : {}),
        ...(s1 ? {[s1.id]: "平台未登录"} : {}),
      },
    };
    const OUX = ovCtx(OV_UX, RR, "#/hosts/scm");
    run(OUX, 'ME = {name: "boss", admin: true, ops: true, write: true, scopes: ["admin", "read", "project"]}; render(true)');
    const hFleet = el(OUX, "view").innerHTML;
    clean(hFleet, "fleet blocked line");
    has(hFleet, "暂未自动续租：本地盘写入 4.2 GiB；将于到期前 30 分钟强续", "组内服务器卡片应展示暂未自动续租原因与强续时间");
    if (m0) has(hFleet, "暂未自动续租：在跑任务（train）；将于到期前 30 分钟强续", "自用主机卡片应展示暂未自动续租原因");
    if (s1) ok(!hFleet.includes("暂未自动续租：平台未登录"), "已标本期不续的主机卡片不应展示暂未自动续租提示");

    // 自用主机页概况条也应展示原因
    if (m0) {
      const hHost = page(OUX, `#/host/${encodeURIComponent(m0.id)}`);
      clean(hHost, "host strip blocked line");
      has(hHost, "暂未自动续租：在跑任务（train）；将于到期前 30 分钟强续", "主机页概况条应展示暂未自动续租原因");
    }

    // force_renew_min === 0 时不写强续尾巴
    run(OUX, 'OPS = {...fops(), t: D.generated + 20, auto_renew: {...fops().auto_renew, force_renew_min: 0}};');
    const hNoForce = page(OUX, "#/hosts/scm");
    has(hNoForce, "暂未自动续租：本地盘写入 4.2 GiB", "force_renew_min 为 0 时仍应展示未触发原因");
    ok(!hNoForce.includes("将于到期前 0 分钟强续"), "force_renew_min 为 0 时不应出现强续尾巴");
  });

  t("overview", "#437 算力池页可视化改版（全池水位条 + 实体 GPU 卡槽矩阵 + 共享队列统计 + 池外候选条 + 普通用户隐私隔离）", () => {
    // 构造多形态算力池快照：单池含 2 卡主机（在跑 + 外部进程）、4 卡全忙主机（带 until 预计空出）、8 卡主机、无 GPU 主机、离线主机、池外常驻主机
    const S = JSON.parse(JSON.stringify(OV));
    const hA = S.hosts[0];
    hA.pool_id = "shared"; hA.pool_label = "共有算力池";
    // 4 卡全忙主机（含他人项目 proj-other，用于检验普通用户隐私脱敏）
    const mkGpu = (i, prefix, name, used, total, util) => ({i, uuid: `${prefix}-${i}`, name, used, total, free: total - used, util});
    const h4 = {
      id: "srv-4g", label: "srv-4g（4卡）", pool_id: "shared", pool_label: "共有算力池",
      worker_up: true, error: null, lease_end: NOW + 48 * 3600,
      status: {
        t: NOW - 5,
        info: {gpus: [0, 1, 2, 3].map(i => mkGpu(i, "GPU-4G", "NVIDIA A100-SXM4-80GB", 60000, 81920, 92))},
        running: [
          {project: "proj-a", name: "alpha_4g_0", gpus: ["GPU-4G-0"], hold: false, t0: NOW - 1800, est_min: 60},
          {project: "proj-secret", name: "secret_job_1", gpus: ["GPU-4G-1", "GPU-4G-2"], hold: false, t0: NOW - 1200, est_min: 90},
          {project: "proj-b", name: "beta_4g_3", gpus: ["GPU-4G-3"], hold: false, t0: NOW - 600, est_min: 45},
        ],
        external: [], gpu_procs: [], queues: [], waiting: [], overrides: [],
      },
      busy: [0, 1, 2, 3].map(i => ({i, now: 92, m10: 90, h1: 88, cov: 3600})),
    };
    const h8 = {
      id: "srv-8g", label: "srv-8g（8卡）", pool_id: "shared", pool_label: "共有算力池",
      worker_up: true, error: null, lease_end: null,
      status: {
        t: NOW - 5,
        info: {gpus: [0, 1, 2, 3, 4, 5, 6, 7].map(i => mkGpu(i, "GPU-8G", "NVIDIA H100 80GB HBM3", i < 2 ? 40000 : 800, 81920, i < 2 ? 80 : 0))},
        running: [{project: "proj-a", name: "alpha_h100", gpus: ["GPU-8G-0", "GPU-8G-1"], hold: false, t0: NOW - 600, est_min: 30}],
        external: [], gpu_procs: [{uuid: "GPU-8G-2", owner: "keepalive", mb: 700, comm: "python"}], queues: [], waiting: [], overrides: [],
      },
      busy: [],
    };
    const h0 = {
      id: "srv-cpu", label: "srv-cpu（无卡）", pool_id: "shared", pool_label: "共有算力池",
      worker_up: true, error: null, lease_end: null,
      status: {t: NOW - 5, info: {gpus: []}, running: [], external: [], gpu_procs: [], queues: [], waiting: [], overrides: []},
      busy: [],
    };
    const hOut = {
      id: "srv-free-cand", label: "srv-free-cand（未入池）", pool_id: null, pool_label: null,
      worker_up: true, error: null, ephemeral: false, borrow: null, standalone: false,
      status: {t: NOW - 5, info: {gpus: [mkGpu(0, "GPU-C", "NVIDIA RTX A6000", 0, 46068, 0)]}, running: [], external: [], gpu_procs: []},
    };
    S.hosts.push(h4, h8, h0, hOut);
    S.colors["proj-secret"] = "#22aa88";
    S.pool.pools[0].online = 4; S.pool.pools[0].total = 5; S.pool.pools[0].gpus = 14; S.pool.pools[0].free_gpus = 6;
    S.pool.pools[0].hosts = [
      S.pool.pools[0].hosts[0],
      {id: "srv-4g", label: h4.label, online: true, returned: false, drain: false, deadline: false, gpus: 4, free_gpus: 0, running: 3, queued: 2, until: NOW + 18 * 60, lease_end: h4.lease_end},
      {id: "srv-8g", label: h8.label, online: true, returned: false, drain: false, deadline: false, gpus: 8, free_gpus: 6, running: 1, queued: 0, until: null, lease_end: null},
      {id: "srv-cpu", label: h0.label, online: true, returned: false, drain: true, deadline: false, gpus: 0, free_gpus: 0, running: 0, queued: 0, until: null, lease_end: null},
      {id: "srv-off-p", label: "srv-off-p（离线）", online: false, returned: false, drain: false, deadline: false, gpus: 2, free_gpus: 0, running: 0, queued: 0, until: null, lease_end: null},
    ];

    // 1. 管理员视角：完整水位条、机架卡与卡槽矩阵、until 空出时间、共享队列统计与池外候选条，且无旧表格类名
    const A = accCtx(S, ADMIN_ME);
    const hAdmin = page(A, "#/pool");
    clean(hAdmin, "#437 管理员算力池页");
    ok(!hAdmin.includes("phstbl") && !hAdmin.includes("plistbl"), "算力池页不应再渲染旧 .phstbl / .plistbl 表格");
    has(hAdmin, 'class="bar pool-bar pool-bar-util"', "池顶应复用 segBar 渲染全池 GPU 利用率水位条");
    has(hAdmin, 'class="bar big pool-bar pool-bar-vram"', "池顶应复用 segBar 渲染全池显存分段水位条");
    has(hAdmin, "pool-leg", "全池水位条下方应带紧凑图例");
    has(hAdmin, 'class="pracks"', "池内主机应渲染自适应机架卡网格");
    has(hAdmin, 'data-go="#/host-drw/srv-4g"', "机架卡应支持整卡点击就地打开主机抽屉");
    has(hAdmin, 'class="pcand-chip" href="#/host-drw/srv-free-cand" data-drw="#/host-drw/srv-free-cand"', "池外常驻主机 chip 应打开就地主机抽屉");
    has(hAdmin, "A100 ×4", "机架卡头应展示 GPU 型号简写与卡数");
    has(hAdmin, "H100 ×8", "8 卡机架卡应展示 H100 ×8");
    has(hAdmin, "忙约 18 分钟", "全忙且有 until 的主机应明确展示整机预计忙至时长");
    has(tips(hAdmin), "整机预计忙至：", "until 悬停应写明整机预计忙至口径（含在跑与排队推演）");
    has(hAdmin, 'class="bar ps-bar"', "卡槽显存微条必须复用 segBar（class=bar ps-bar）");
    ok(!hAdmin.includes('<span class="ps-bar">'), "卡槽显存微条不得手写平行 .ps-bar DOM");
    has(hAdmin, 'class="pslots c4"', "4 卡主机应使用 2x2 矩阵类 .c4");
    has(hAdmin, 'class="pslots c8"', "8 卡主机应使用 4 列矩阵类 .c8");
    has(hAdmin, 'class="pslot run"', "在跑卡应渲染 .pslot.run");
    has(hAdmin, 'class="pslot free"', "空闲卡应渲染 .pslot.free");
    has(hAdmin, 'class="pslot ext"', "外部/占位卡应渲染 .pslot.ext");
    has(hAdmin, "无 GPU（仅 CPU）", "无 GPU 主机应优雅展示无 GPU 提示");
    has(hAdmin, "离线 · 暂不可调度", "离线主机应优雅展示离线灰态");
    has(hAdmin, "他人占用", "#479 管理员看无 proj_meta 的非本人项目占卡保持中性回退");
    has(hAdmin, 'class="pslot other"', "#479 无 proj_meta 时看他人占卡槽使用中性 .pslot.other");
    ok(!hAdmin.includes("proj-secret") && !hAdmin.includes("secret_job_1"), "无 proj_meta 时不泄露他人项目名或任务名");
    // 1b. #550 管理员携带后端下发的 proj_meta + colors 时，公共/算力池页直接展示他人项目中文标题与所属人（不把他人项目塞进 D.projects）
    const S550 = JSON.parse(JSON.stringify(S));
    S550.colors["proj-secret"] = "#D85A30";
    S550.proj_meta = {
      "proj-a": {title: "项目 A", person: "OWNER"},
      "proj-secret": {title: "秘密视觉", person: "DJT"},
    };
    const A550 = accCtx(S550, ADMIN_ME);
    const hAdmin550 = page(A550, "#/pool");
    clean(hAdmin550, "#550 管理员携带 proj_meta 算力池页");
    has(hAdmin550, "DJT · 秘密视觉", "#550 管理员算力池页应直接显示他人项目的所属人与中文标题");
    has(tips(hAdmin550), "secret_job_1", "#550 管理员算力池页悬停应显示他人真实任务名");
    ok(!hAdmin.includes("pqlist") && !hAdmin.includes("待放"), "#671 PR4a：池页不再有待放清单流");
    has(hAdmin, "共享清单 1 条；认领中 srv-a 2 行；积压 3 行", "池卡写共享队列统计");
    has(hAdmin, 'class="card pool-cand"', "管理员应看到池外候选资源轻量条");
    has(hAdmin, "srv-free-cand", "池外候选条应列出未入池常驻主机");

    // 2. 普通池成员视角：他人项目（proj-secret、proj-b）严格脱敏为「他人占用」，不泄露他人项目/任务名，且隐藏池外候选条
    const SU = JSON.parse(JSON.stringify(S));
    SU.projects = SU.projects.filter(p => p.id === "proj-a");
    SU.colors = {"proj-a": "#7F77DD"};
    delete SU.pool.pools[0].members;
    const U = accCtx(SU, {...OWNER_ME, admin: false, own: ["proj-a"], pools: ["pool"], pool_member: true});
    const hUser = page(U, "#/pool");
    clean(hUser, "#437 普通池成员算力池页");
    has(hUser, "他人占用", "普通用户看他人项目占卡应归为「他人占用」");
    has(hUser, 'class="pslot other"', "普通用户看他人占卡槽应使用柔和中性 .pslot.other");
    ok(!hUser.includes("proj-secret") && !hUser.includes("secret_job_1"), "普通用户页面与悬停绝不能泄露他人项目名或任务名");
    ok(!hUser.includes("pool-cand"), "普通用户不应看到管理员池外候选资源条");
  });

  t("overview", "#496 算力池页区分 GPU 与 CPU 占用：双水位条、卡槽算力/显存双微条、机架卡 CPU 栏与纯 CPU 任务脱敏", () => {
    const S = JSON.parse(JSON.stringify(OV));
    const mkGpu = (i, prefix, name, used, total, util) => ({i, uuid: `${prefix}-${i}`, name, used, total, free: total - used, util});
    // 1. 混跑主机：1 张 GPU 被 proj-a 占用（算力 62%、显存 12/48G）+ 2 个纯 CPU 任务（1 个 proj-a、1 个他人匿名）
    const hMix = {
      id: "srv-mix", label: "srv-mix（混跑）", pool_id: "shared", pool_label: "共有算力池",
      worker_up: true, error: null, lease_end: NOW + 24 * 3600,
      status: {
        t: NOW - 5,
        info: {
          cpu_quota: 17, nproc: 32, cpu_used: 8.2,
          gpus: [
            mkGpu(0, "GPU-M", "NVIDIA RTX A6000", 12288, 49152, 62),
            mkGpu(1, "GPU-M", "NVIDIA RTX A6000", 0, 49152, 0),
          ],
        },
        running: [
          {project: "proj-a", name: "alpha_gpu", gpus: ["GPU-M-0"], hold: false, t0: NOW - 1200, est_min: 40, use: {cores: 2.0}},
          {project: "proj-a", name: "alpha_cpu_prep", gpus: [], hold: false, t0: NOW - 600, est_min: 20, use: {cores: 3.1}},
          {project: "proj-secret", name: "secret_cpu_etl", gpus: [], hold: false, t0: NOW - 500, est_min: 30, use: {cores: 2.5}},
          {project: "proj-a", name: "hold_wait", gpus: [], hold: true, t0: NOW - 100},
        ],
        external: [], gpu_procs: [], queues: [], waiting: [], overrides: [],
      },
      busy: [{i: 0, now: 62, m10: 62, h1: 62, cov: 3600}, {i: 1, now: 0, m10: 0, h1: 0, cov: 3600}],
    };
    // 2. 纯 CPU 无卡主机：高核数超过配额，检验总宽 clamp 不溢出
    const hCpuOnly = {
      id: "srv-cpu-only", label: "srv-cpu-only（纯CPU）", pool_id: "shared", pool_label: "共有算力池",
      worker_up: true, error: null, lease_end: null,
      status: {
        t: NOW - 5,
        info: {cpu_quota: 8, nproc: 16, cpu_used: 9.5, gpus: []},
        running: [
          {other: true, project: null, name: null, gpus: [], hold: false, t0: NOW - 300, use: {cores: 10.2}},
        ],
        external: [], gpu_procs: [], queues: [], waiting: [], overrides: [],
      },
      busy: [],
    };
    // 3. 8 卡主机：检验 8 卡紧凑显存与算力双微条
    const h8 = {
      id: "srv-8c", label: "srv-8c（8卡）", pool_id: "shared", pool_label: "共有算力池",
      worker_up: true, error: null, lease_end: null,
      status: {
        t: NOW - 5,
        info: {cpu_quota: 64, nproc: 128, cpu_used: 16.0, gpus: [0, 1, 2, 3, 4, 5, 6, 7].map(i => mkGpu(i, "GPU-8C", "NVIDIA H100 80GB HBM3", i === 0 ? 40960 : 0, 81920, i === 0 ? 75 : 0))},
        running: [{project: "proj-a", name: "alpha_h100_0", gpus: ["GPU-8C-0"], hold: false, t0: NOW - 300, use: {cores: 4.0}}],
        external: [], gpu_procs: [], queues: [], waiting: [], overrides: [],
      },
      busy: [{i: 0, now: 75, m10: 75, h1: 75, cov: 3600}],
    };
    S.hosts = [hMix, hCpuOnly, h8];
    S.pool.pools[0].online = 3; S.pool.pools[0].total = 3; S.pool.pools[0].gpus = 10; S.pool.pools[0].free_gpus = 8;
    S.pool.pools[0].hosts = [
      {id: "srv-mix", label: hMix.label, online: true, returned: false, drain: false, deadline: false, gpus: 2, free_gpus: 1, running: 3, queued: 1, until: null, lease_end: hMix.lease_end},
      {id: "srv-cpu-only", label: hCpuOnly.label, online: true, returned: false, drain: false, deadline: false, gpus: 0, free_gpus: 0, running: 1, queued: 0, until: null, lease_end: null},
      {id: "srv-8c", label: h8.label, online: true, returned: false, drain: false, deadline: false, gpus: 8, free_gpus: 7, running: 1, queued: 0, until: null, lease_end: null},
    ];

    // 管理员视角（LIVE 下仅本人项目可见，proj-secret 严格脱敏）
    const A = accCtx(S, ADMIN_ME);
    const hAdmin = page(A, "#/pool");
    clean(hAdmin, "#496 管理员算力池页");
    has(hAdmin, '<span class="pool-wb-lbl">算力</span>', "池顶应有算力（GPU 利用率）标签行");
    has(hAdmin, '<span class="pool-wb-lbl">显存</span>', "池顶应有显存标签行");
    has(hAdmin, '<span class="pool-wb-lbl">CPU</span>', "池顶应有 CPU 标签行");
    has(hAdmin, 'class="bar pool-bar pool-bar-cpu"', "池顶应渲染纤细 CPU 水位条");
    has(hAdmin, "pool-leg-cpu", "池顶 CPU 水位条下方应带图例");
    has(tips(hAdmin), "srv-mix（混跑）：8.2 / 17.0 核（", "CPU 水位条悬停应包含逐机核数与按项目拆核明细");
    has(tips(hAdmin), "纯 CPU 2", "CPU 水位条悬停应保留纯 CPU 任务数备注");
    ok(!hAdmin.includes("系统与 GPU 任务"), "CPU 水位条不应再把 GPU 任务核数混进「系统与 GPU 任务」");
    has(hAdmin, 'class="bar ps-bar ps-bar-u"', "已占用 GPU 卡槽应渲染算力利用率微条");
    has(hAdmin, '<span class="ps-blbl">算</span>', "已占用 GPU 卡槽应标示算力微条");
    has(hAdmin, '<span class="ps-blbl">存</span>', "已占用 GPU 卡槽应标示显存微条");
    has(hAdmin, '<span class="ps-bval num">62%</span>', "已占用 GPU 卡槽应展示去保活算力百分比");
    has(hAdmin, '<span class="ps-bval num">12/48G</span>', "2/4 卡槽应展示显存已用/总量");
    has(hAdmin, '<span class="ps-bval num">40G</span>', "8 卡槽应紧凑展示显存用量避免压字");
    has(hAdmin, 'class="prc-cpu"', "在线机架卡应渲染紧凑 CPU 占用栏");
    has(hAdmin, 'class="bar prc-cpu-bar"', "机架卡 CPU 栏应复用 segBar");
    has(hAdmin, "8.2/17.0 核", "混跑主机应展示 CPU 已用/总核数");
    has(hAdmin, "他人纯 CPU ×1", "他人纯 CPU 任务在机架卡上应匿名显示");
    has(hAdmin, "GPU 1 · CPU 2 · 排队 1", "存在纯 CPU 任务时底部应明确区分 GPU 与 CPU 运行数");
    has(hAdmin, "GPU 1 · 排队 0", "无纯 CPU 任务但有 GPU 任务时底部保持紧凑");
    ok(!hAdmin.includes("proj-secret") && !hAdmin.includes("secret_cpu_etl"), "管理员算力池页与悬停不得泄露非本人纯 CPU 任务或项目名");
    // 总宽 clamp 核验：所有 bar-fill width 不得超过 100%
    for (const m of hAdmin.matchAll(/class="bar-fill" style="width:([\d.]+)%"/g)) {
      ok(parseFloat(m[1]) <= 100.0001, "进度条总宽溢出 100%：" + m[0]);
    }

    // 普通池成员视角：他人纯 CPU 任务严格脱敏零泄露
    const SU = JSON.parse(JSON.stringify(S));
    SU.projects = SU.projects.filter(p => p.id === "proj-a");
    SU.colors = {"proj-a": "#7F77DD"};
    delete SU.pool.pools[0].members;
    const U = accCtx(SU, {...OWNER_ME, admin: false, own: ["proj-a"], pools: ["pool"], pool_member: true});
    const hUser = page(U, "#/pool");
    clean(hUser, "#496 普通池成员算力池页");
    has(hUser, 'class="bar pool-bar pool-bar-cpu"', "普通成员应看到全池 CPU 水位条");
    has(hUser, "他人纯 CPU ×1", "普通成员应看到匿名他人纯 CPU 徽标");
    has(hUser, "他人占用", "普通成员悬停与图例中他人纯 CPU 应统一脱敏为他人占用");
    ok(!hUser.includes("proj-secret") && !hUser.includes("secret_cpu_etl"), "普通成员页面与悬停绝不能泄露他人纯 CPU 项目名或任务名");

    // 无 CPU 数据回退：在线主机无 cpu_quota / nproc 时不报错并优雅降级
    const SN = JSON.parse(JSON.stringify(S));
    SN.hosts = [{
      id: "srv-nocpu", label: "srv-nocpu", pool_id: "shared", pool_label: "共有算力池",
      worker_up: true, error: null, lease_end: null,
      status: {t: NOW - 5, info: {gpus: []}, running: [], external: [], gpu_procs: [], queues: [], waiting: [], overrides: []},
      busy: [],
    }];
    SN.pool.pools[0].online = 1; SN.pool.pools[0].total = 1; SN.pool.pools[0].gpus = 0; SN.pool.pools[0].free_gpus = 0;
    SN.pool.pools[0].hosts = [{id: "srv-nocpu", label: "srv-nocpu", online: true, returned: false, drain: false, deadline: false, gpus: 0, free_gpus: 0, running: 0, queued: 0, until: null, lease_end: null}];
    const N = accCtx(SN, ADMIN_ME);
    const hNoCpu = page(N, "#/pool");
    clean(hNoCpu, "#496 无 CPU 数据回退");
    has(hNoCpu, "暂无 CPU 数据", "无 CPU 数据时池顶应优雅回退提示");
    has(hNoCpu, "运行 0 · 排队 0", "无任务时底部应保持运行 0 · 排队 0");
    ok(!hNoCpu.includes('class="prc-cpu"'), "无 CPU 配额/核数时单机架卡不渲染空 CPU 栏");

    // Codex P2 回归：1) 逐机归一化后再汇总全池 CPU；2) 尚未上报 cpu_used 的主机核数记为「待采集」而不计为空闲
    const SP = JSON.parse(JSON.stringify(S));
    SP.hosts = [
      {
        id: "srv-n1", label: "srv-n1", pool_id: "shared", pool_label: "共有算力池",
        worker_up: true, error: null, lease_end: null,
        status: {
          t: NOW - 5,
          info: {cpu_quota: 10, nproc: 10, cpu_used: 2.0, gpus: []},
          running: [{project: "proj-a", name: "alpha_burst", gpus: [], hold: false, t0: NOW - 60, use: {cores: 4.0}}],
          external: [], gpu_procs: [], queues: [], waiting: [], overrides: [],
        },
        busy: [],
      },
      {
        id: "srv-n2", label: "srv-n2", pool_id: "shared", pool_label: "共有算力池",
        worker_up: true, error: null, lease_end: null,
        status: {t: NOW - 5, info: {cpu_quota: 10, nproc: 10, cpu_used: 8.0, gpus: []}, running: [], external: [], gpu_procs: [], queues: [], waiting: [], overrides: []},
        busy: [],
      },
      {
        id: "srv-n3", label: "srv-n3", pool_id: "shared", pool_label: "共有算力池",
        worker_up: true, error: null, lease_end: null,
        status: {t: NOW - 5, info: {cpu_quota: 10, nproc: 10, cpu_used: null, gpus: []}, running: [], external: [], gpu_procs: [], queues: [], waiting: [], overrides: []},
        busy: [],
      },
    ];
    SP.pool.pools[0].online = 3; SP.pool.pools[0].total = 3; SP.pool.pools[0].gpus = 0; SP.pool.pools[0].free_gpus = 0;
    SP.pool.pools[0].hosts = SP.hosts.map(x => ({id: x.id, label: x.label, online: true, returned: false, drain: false, deadline: false, gpus: 0, free_gpus: 0, running: 0, queued: 0, until: null, lease_end: null}));
    const P = accCtx(SP, ADMIN_ME);
    const hNorm = page(P, "#/pool");
    clean(hNorm, "#496 逐机归一化与待采集核数回归");
    // srv-n1 归一化后纯 CPU 为 2.0 核（非 4.0），srv-n2 系统 8.0 核，srv-n3 10.0 核待采集 -> 已知空闲 10.0 / 30.0 核（非 20.0），bar-fill 总宽 = (2+8+10)/30 = 66.67%
    has(hNorm, "待采集 <b class=\"num\">10.0</b>", "未上报 cpu_used 的主机核数应标示为待采集");
    has(hNorm, "空闲 <b class=\"num\">10.0</b><span class=\"mut\"> / 30.0 核</span>", "未知用量主机核数不得计为空闲");
    has(hNorm, 'class="bar prc-cpu-bar empty-bar"', "单机暂无用量时 CPU 条应使用灰色空态");
    const cpuBarM = hNorm.match(/class="bar pool-bar pool-bar-cpu"[\s\S]*?class="bar-fill" style="width:([\d.]+)%"/);
    ok(cpuBarM && Math.abs(parseFloat(cpuBarM[1]) - (20 / 30 * 100)) < 0.2, "全池 CPU 条应先逐机归一化并含待采集段，实际宽：" + (cpuBarM?.[1] || "none"));
  });

  t("overview", "#548 算力池三行水位条：GPU 去保活利用率 + 显存同卡多项目实测拆分 + CPU 含 GPU 任务按项目拆核与脱敏", () => {
    const S = JSON.parse(JSON.stringify(OV));
    const mkGpu = (i, prefix, name, used, total, util) => ({i, uuid: `${prefix}-${i}`, name, used, total, free: total - used, util});
    // 单台 2 卡机：
    // - GPU 0（80 GiB）：同卡多项目并发：proj-a 16 GiB、proj-b 24 GiB、他人匿名 other_job 20 GiB、外部进程 4 GiB，空闲 16 GiB；利用率 h1=80%
    // - GPU 1（80 GiB）：仅保活 1 GiB（去保活利用率 now=0, ka=85）；整机平均去保活利用率 = (80 + 0) / 2 = 40%
    // - CPU 32 核，实测已用 16.0 核：proj-a GPU 任务占 8.0 核，他人 GPU 任务占 6.0 核，系统与其他占 2.0 核，空闲 16.0 核
    const hShare = {
      id: "srv-share", label: "srv-share（同卡共享）", pool_id: "shared", pool_label: "共有算力池",
      worker_up: true, error: null, lease_end: NOW + 48 * 3600,
      status: {
        t: NOW - 5,
        info: {
          cpu_quota: 32, nproc: 64, cpu_used: 16.0,
          gpus: [
            mkGpu(0, "GPU-SH", "NVIDIA A100-SXM4-80GB", 65536, 81920, 90),
            mkGpu(1, "GPU-SH", "NVIDIA A100-SXM4-80GB", 1024, 81920, 85),
          ],
        },
        running: [
          {project: "proj-a", name: "train", gpus: ["GPU-SH-0"], pid: 101, hold: false, t0: NOW - 1200, est_min: 60, use: {cores: 8.0, vram: 16384}},
          {project: "proj-b", name: "train", gpus: ["GPU-SH-0"], pid: 102, hold: false, t0: NOW - 900, est_min: 45, use: {cores: 3.0, vram: 24576}},
          {other: true, project: null, name: null, gpus: ["GPU-SH-0"], hold: false, t0: NOW - 600, use: {cores: 3.0, vram: 20480}},
        ],
        external: [],
        gpu_procs: [
          {uuid: "GPU-SH-0", owner: "job", project: "proj-a", job: "train", mb: 16384, pid: 101},
          {uuid: "GPU-SH-0", owner: "job", project: "proj-b", job: "train", mb: 24576, pid: 102},
          {uuid: "GPU-SH-0", owner: "other_job", mb: 20480},
          {uuid: "GPU-SH-0", owner: "other", mb: 4096},
          {uuid: "GPU-SH-1", owner: "keepalive", mb: 1024},
        ],
        queues: [],
        waiting: [
          {project: "proj-a", name: "alpha_wait", gpus: 1},
          {project: "proj-b", name: "beta_wait", gpus: 1},
        ],
        overrides: [],
      },
      busy: [
        {i: 0, now: 90, m10: 84, h1: 80, cov: 3600},
        {i: 1, now: 0, m10: 0, h1: 0, cov: 3600, ka: 85},
      ],
    };
    S.hosts = [hShare];
    S.proj_meta = {
      "proj-a": {title: "实验 A", person: "Alice"},
      "proj-b": {title: "实验 B", person: "Bob"},
    };
    S.pool.pools[0].online = 1; S.pool.pools[0].total = 1; S.pool.pools[0].gpus = 2; S.pool.pools[0].free_gpus = 1;
    S.pool.pools[0].hosts = [
      {id: "srv-share", label: hShare.label, online: true, returned: false, drain: false, deadline: false, gpus: 2, free_gpus: 1, running: 3, queued: 2, until: null, lease_end: hShare.lease_end, util: 40.0, vram_used_mb: 66560, vram_total_mb: 163840},
    ];

    // 1. 管理员（proj-a 与 proj-b 均可见）视角：同卡并发显存按项目/他人/外部/空闲精确拆分；去保活算力 40%；CPU 按全部任务拆核；卡槽多项目与机架卡项目摘要含归属人
    const A = accCtx(S, ADMIN_ME);
    const hAdmin = page(A, "#/pool");
    clean(hAdmin, "#548 管理员算力池三行水位条");
    has(hAdmin, '<span class="pool-wb-lbl">算力</span>', "应渲染 GPU 利用率（算力）行");
    has(hAdmin, '<span class="pool-wb-lbl">显存</span>', "应渲染显存分段行");
    has(hAdmin, '<span class="pool-wb-lbl">CPU</span>', "应渲染 CPU 行");
    // 算力行：全池近 10 分钟平均去保活 42%（近 1 小时 40% 在悬停），悬停含逐卡明细（#0 84% · #1 0%）与保活按 0 算说明
    has(hAdmin, 'class="bar pool-bar pool-bar-util"', "算力行应复用 segBar");
    has(hAdmin, "近 10 分钟平均 <b class=\"num\">42%</b>", "全池去保活 GPU 利用率应为近 10 分钟 42%（保活按 0 算，#665）");
    has(tips(hAdmin), "srv-share（同卡共享）：42%（2 卡，在跑 3 任务）— #0 84% · #1 0%", "算力行悬停应列出逐机与逐卡利用率及任务数");
    has(tips(hAdmin), "近 1 小时 40%", "近 1 小时平均进悬停（#665）");
    has(tips(hAdmin), "1 张卡只有保活", "算力行应复用 utilText 保留保活口径说明");
    // 显存行：proj-a 16.0 GiB、proj-b 24.0 GiB、他人占用 20.0 GiB、外部/占位 5.0 GiB（GPU0 外部 4G + GPU1 保活 1G）、空闲 95.0 / 160.0 GiB
    has(hAdmin, "Alice · ", "带 proj_meta 时应展示项目归属人 Alice");
    has(hAdmin, "Bob · ", "带 proj_meta 时应展示项目归属人 Bob");
    has(hAdmin, "16.0</b><span class=\"mut\"> GiB</span>", "显存行应展示 proj-a 实测 16.0 GiB");
    has(hAdmin, "24.0</b><span class=\"mut\"> GiB</span>", "显存行应展示 proj-b 实测 24.0 GiB");
    has(hAdmin, "他人占用 <b class=\"num\">20.0</b><span class=\"mut\"> GiB</span>", "显存行应展示他人占用 20.0 GiB");
    has(hAdmin, "外部/占位 <b class=\"num\">5.0</b><span class=\"mut\"> GiB</span>", "显存行应展示外部/保活 5.0 GiB");
    has(hAdmin, "空闲 <b class=\"num\">95.0</b><span class=\"mut\"> / 160.0 GiB</span>", "显存行应展示全池空闲/总量 GiB");
    // CPU 行：GPU 任务按项目拆核（proj-a 8.0 核、proj-b 3.0 核、他人占用 3.0 核、系统与其他 2.0 核、空闲 16.0 / 32.0 核）
    has(hAdmin, "8.0</b><span class=\"mut\"> 核</span>", "CPU 行应将 GPU 任务核数归入 proj-a（8.0 核）");
    has(hAdmin, "3.0</b><span class=\"mut\"> 核</span>", "CPU 行应将 GPU 任务核数归入 proj-b（3.0 核）");
    has(hAdmin, "他人占用 <b class=\"num\">3.0</b><span class=\"mut\"> 核</span>", "CPU 行应展示他人占用 3.0 核");
    has(hAdmin, "系统与其他 <b class=\"num\">2.0</b><span class=\"mut\"> 核</span>", "CPU 行应展示剩余核数归入「系统与其他」2.0 核");
    has(hAdmin, "空闲 <b class=\"num\">16.0</b><span class=\"mut\"> / 32.0 核</span>", "CPU 行应展示空闲 16.0 / 32.0 核");
    ok(!hAdmin.includes("系统与 GPU 任务"), "不应残留旧的「系统与 GPU 任务」文案");
    // 机架卡：同卡多项目卡槽展示全部可见项目 + +他人，且紧凑项目摘要行展示在跑/排队
    has(hAdmin, "+他人</span>", "同卡并跑他人任务时卡槽应标示 +他人");
    has(hAdmin, 'class="prc-projs"', "机架卡应渲染紧凑项目摘要行");
    has(hAdmin, '<span class="prc-pcnt num">1运·1等</span>', "机架卡项目摘要行应展示在跑与排队计数");

    // 2. 普通池成员视角（仅 proj-a 可见，无 proj_meta）：proj-b 归入「他人占用」（显存 24+20=44.0 GiB，CPU 3+3=6.0 核），零泄露 proj-b
    const SU = JSON.parse(JSON.stringify(S));
    delete SU.proj_meta;
    SU.projects = SU.projects.filter(p => p.id === "proj-a");
    SU.colors = {"proj-a": "#7F77DD"};
    SU.hosts[0].status.waiting = SU.hosts[0].status.waiting.filter(w => w.project === "proj-a");
    if (SU.sched?.projects) SU.sched.projects = SU.sched.projects.filter(p => p.id === "proj-a");
    delete SU.pool.pools[0].members;
    const U = accCtx(SU, {...OWNER_ME, admin: false, own: ["proj-a"], pools: ["pool"], pool_member: true});
    const hUser = page(U, "#/pool");
    clean(hUser, "#548 普通池成员算力池三行水位条");
    has(hUser, "16.0</b><span class=\"mut\"> GiB</span>", "普通成员应看到本人 proj-a 实测显存 16.0 GiB");
    has(hUser, "他人占用 <b class=\"num\">44.0</b><span class=\"mut\"> GiB</span>", "普通成员看他人项目显存应准确合并归入他人占用 44.0 GiB");
    has(hUser, "他人占用 <b class=\"num\">6.0</b><span class=\"mut\"> 核</span>", "普通成员看他人项目 CPU 核数应准确合并归入他人占用 6.0 核");
    has(hUser, 'class="prc-projs"', "普通成员机架卡应仅展示本人项目摘要");
    ok(!hUser.includes("proj-b") && !hUser.includes("beta_s0") && !hUser.includes("Bob"), "普通成员页面与悬停绝不得泄露他人项目名、任务名或归属人");

    // 3. 老版本 worker（gpu_procs 无 project 字段、仅含同名 job="train" 且子进程 pid 不等于任务根 pid）兼容回归：不得把两项目全算给第一个项目
    const SL = JSON.parse(JSON.stringify(S));
    SL.hosts[0].status.gpu_procs = SL.hosts[0].status.gpu_procs.map(p => {
      const q = {...p};
      delete q.project;
      if (q.pid) q.pid += 9000;
      return q;
    });
    const L = accCtx(SL, ADMIN_ME);
    const hLegacy = page(L, "#/pool");
    clean(hLegacy, "#548 老 worker 同名跨项目显存分摊兼容");
    has(hLegacy, "16.0</b><span class=\"mut\"> GiB</span>", "老 worker 无 project 时同名任务应按 use.vram 准确分摊 proj-a 16.0 GiB");
    has(hLegacy, "24.0</b><span class=\"mut\"> GiB</span>", "老 worker 无 project 时同名任务应按 use.vram 准确分摊 proj-b 24.0 GiB");

    // 4. 缺少 D.hosts 主机详情（仅 p.hosts 摘要）的优雅降级：使用 h.util 与 h.vram_used_mb / h.vram_total_mb
    const SF = JSON.parse(JSON.stringify(SU));
    SF.hosts = [];
    const F = accCtx(SF, {...OWNER_ME, admin: false, own: ["proj-a"], pools: ["pool"], pool_member: true});
    const hFall = page(F, "#/pool");
    clean(hFall, "#548 仅摘要降级算力池水位条");
    has(hFall, "40%</b>", "仅摘要降级时应复用 h.util 展示全池平均利用率");
    has(hFall, "他人占用 <b class=\"num\">65.0</b><span class=\"mut\"> GiB</span>", "仅摘要降级时普通成员应把 vram_used_mb 归入他人占用");
    has(hFall, "空闲 <b class=\"num\">95.0</b><span class=\"mut\"> / 160.0 GiB</span>", "仅摘要降级时应展示总显存与空闲显存");
  });

  t("overview", "#662 算力池第四行内存水位：任务实测按项目 / 他人 + 系统与其他 + 页缓存 + 空闲，机架卡加内存栏，普通成员脱敏", () => {
    const S = JSON.parse(JSON.stringify(OV));
    // 单台池主机：内存上限 64 GiB，用量 40 GiB，收不回 30 GiB（页缓存 10 GiB）；
    // 在跑：proj-a 8.0 GiB、proj-b 6.0 GiB、他人匿名 4.0 GiB、占位任务 1.0 GiB（不计入项目）→ 系统与其他 = 30 − 18 = 12 GiB，空闲 24 GiB
    const hMem = {
      id: "srv-mem", label: "srv-mem（内存）", pool_id: "shared", pool_label: "共有算力池", worker_up: true, error: null, lease_end: NOW + 48 * 3600,
      status: {
        t: NOW - 5,
        info: {cpu_quota: 16, nproc: 32, cpu_used: 4.0, mem: {limit: 64.0, used: 40.0, anon: 30.0, src: "cgroup"},
          gpus: [{i: 0, uuid: "GPU-M-0", name: "NVIDIA A100-SXM4-80GB", used: 2048, total: 81920, free: 79872, util: 50}]},
        running: [
          {project: "proj-a", name: "train", gpus: ["GPU-M-0"], pid: 101, hold: false, t0: NOW - 1200, use: {cores: 1.0, ram: 8.0, vram: 1024}},
          {project: "proj-b", name: "prep", gpus: [], pid: 102, hold: false, t0: NOW - 900, use: {cores: 1.0, ram: 6.0}},
          {other: true, project: null, name: null, gpus: [], hold: false, t0: NOW - 600, use: {cores: 1.0, ram: 4.0}},
          {project: "proj-a", name: "_hold", gpus: [], hold: true, t0: NOW - 600, use: {cores: 0, ram: 1.0}},
        ],
        external: [], gpu_procs: [], queues: [], waiting: [], overrides: [],
      },
      busy: [{i: 0, now: 50, m10: 50, h1: 50, cov: 3600}],
    };
    S.hosts = [hMem];
    S.proj_meta = {"proj-a": {title: "实验 A", person: "Alice"}, "proj-b": {title: "实验 B", person: "Bob"}};
    Object.assign(S.pool.pools[0], {online: 1, total: 1, gpus: 1, free_gpus: 0});
    S.pool.pools[0].hosts = [{id: "srv-mem", label: hMem.label, online: true, returned: false, drain: false, deadline: false, gpus: 1, free_gpus: 0,
      running: 3, queued: 0, until: null, lease_end: hMem.lease_end, util: 50.0, vram_used_mb: 2048, vram_total_mb: 81920}];
    const memLeg = h => (h.match(/<div class="pool-leg pool-leg-mem">([\s\S]*?)<\/div><\/div><\/div>/) || [])[1] || "";

    // 1. 管理员：各项目实测、他人、系统与其他、页缓存、空闲；占位任务不算进项目
    const hAdmin = page(accCtx(S, ADMIN_ME), "#/pool");
    clean(hAdmin, "#662 管理员算力池内存水位");
    has(hAdmin, '<span class="pool-wb-lbl">内存</span>', "池顶应有内存行");
    has(hAdmin, 'class="bar pool-bar pool-bar-mem"', "内存行应复用 segBar 细条");
    const lA = memLeg(hAdmin);
    has(lA, "8.0</b><span class=\"mut\"> GiB</span>", "proj-a 实测 8.0 GiB（不含占位任务）");
    has(lA, "6.0</b><span class=\"mut\"> GiB</span>", "纯 CPU 任务 proj-b 6.0 GiB 也按项目拆");
    has(lA, "Alice · ", "带 proj_meta 时标归属人");
    has(lA, "他人占用 <b class=\"num\">4.0</b>", "他人任务 4.0 GiB");
    has(lA, "系统与其他 <b class=\"num\">12.0</b>", "收不回 30 − 任务 18 = 12.0 GiB");
    has(lA, "页缓存 <b class=\"num\">10.0</b>", "用量 40 − 收不回 30 = 页缓存 10.0 GiB");
    has(lA, "空闲 <b class=\"num\">24.0</b><span class=\"mut\"> / 64.0 GiB</span>", "空闲 = 上限 − 用量");
    has(tips(hAdmin), "全池在线内存：已用 40.0 / 64.0 GiB（63%），其中收不回 30.0 GiB、页缓存 10.0 GiB；空闲 24.0 GiB", "悬停总览");
    has(tips(hAdmin), "· srv-mem（内存）：40.0 / 64.0 GiB（", "悬停逐机明细");
    has(hAdmin, '<span class="prc-cpu-lbl">内存</span>', "机架卡应有内存栏");
    has(hAdmin, '<span class="prc-cpu-val num">40.0/64.0 G</span>', "机架卡内存栏右侧写已用/上限");
    // 与主机页同一拆分：memParts 是唯一实现
    const mp = run(accCtx(S, ADMIN_ME), "memParts({limit: 64, used: 40, anon: 30}, 18)");
    ok(mp.sys === 12 && mp.cache === 10 && mp.free === 24 && mp.jobCap === 18, "memParts 拆分不对：" + JSON.stringify(mp));

    // 2. 普通成员（只见 proj-a）：proj-b 与匿名任务合为他人占用 10.0 GiB，零泄露
    const SU = JSON.parse(JSON.stringify(S));
    delete SU.proj_meta;
    SU.projects = SU.projects.filter(p => p.id === "proj-a");
    SU.colors = {"proj-a": "#7F77DD"};
    if (SU.sched?.projects) SU.sched.projects = SU.sched.projects.filter(p => p.id === "proj-a");
    delete SU.pool.pools[0].members;
    const hUser = page(accCtx(SU, {...OWNER_ME, admin: false, own: ["proj-a"], pools: ["pool"], pool_member: true}), "#/pool");
    clean(hUser, "#662 普通成员算力池内存水位");
    const lU = memLeg(hUser);
    has(lU, "8.0</b><span class=\"mut\"> GiB</span>", "普通成员看到本人 proj-a 8.0 GiB");
    has(lU, "他人占用 <b class=\"num\">10.0</b>", "他人项目与匿名任务合并为他人占用 10.0 GiB");
    ok(!hUser.includes("proj-b") && !hUser.includes("Bob") && !hUser.includes("prep"), "普通成员不得看到他人项目、归属人或任务名");

    // 3. 任务实测合计超过收不回（采样时差）：按比例压回，系统与其他为 0，各段之和不超过上限
    const SO = JSON.parse(JSON.stringify(S));
    SO.hosts[0].status.info.mem = {limit: 64.0, used: 12.0, anon: 9.0, src: "cgroup"};
    const hOver = page(accCtx(SO, ADMIN_ME), "#/pool");
    clean(hOver, "#662 任务合计超过收不回");
    const lO = memLeg(hOver);
    has(lO, "4.0</b><span class=\"mut\"> GiB</span>", "proj-a 8 × 9/18 = 4.0 GiB");
    has(lO, "3.0</b><span class=\"mut\"> GiB</span>", "proj-b 6 × 9/18 = 3.0 GiB");
    has(lO, "他人占用 <b class=\"num\">2.0</b>", "他人 4 × 9/18 = 2.0 GiB");
    ok(!lO.includes("系统与其他"), "压回后系统与其他应为 0，不写进图例");

    // 4. 主机没上报内存：内存行写暂无，机架卡不画内存栏
    const SN = JSON.parse(JSON.stringify(S));
    delete SN.hosts[0].status.info.mem;
    const hNo = page(accCtx(SN, ADMIN_ME), "#/pool");
    clean(hNo, "#662 无内存数据");
    has(hNo, "暂无内存数据", "没有内存数据时内存行写暂无");
    ok(!hNo.includes('<span class="prc-cpu-lbl">内存</span>'), "没有内存数据时机架卡不画内存栏");
  });

  ta("overview", "#448/#483 组内服务器侧栏平级子页、独立主机权限隔离、本人主机 worker 启停、Colab 子页与 #/me 收口", async () => {
    const S = JSON.parse(JSON.stringify(OV));
    const baseH = JSON.parse(JSON.stringify(OV.hosts[0]));
    const ownExt = {...baseH, id: "mac-alice", label: "Alice 的 Mac", standalone: true, transport: "agent", platform_kind: "none",
      owner: "alice", host_kind: "personal", shared_count: 0, worker_up: true, lease_end: null, cpu_quota: 6, mem_quota_gb: 24, mps_vram_gb: 16, allow_shared_gpu: false,
      caps: {...baseH.caps, link: "agent", home: ["local", "mac-alice"], disk_scan: "work", claim: false, lifetime: "owned", deadline: false, platform_ops: "none", tenancy: "personal", keepalive: "none", pool: null},
      tags: [{k: "tenancy", text: "个人", tip: "个人私有主机"}, {k: "disk", text: "本机盘", tip: "独立工作盘"}, {k: "link", text: "仅出站", tip: "出站 Agent"}],
      work_disk: {root: "/Users/alice/work", total: 500 * 2 ** 30, free: 180 * 2 ** 30, work_b: 20 * 2 ** 30, warn_gb: 20, stop_gb: 10}};
    const adminExt = {...baseH, id: "mac-admin", label: "管理员 Mac", standalone: true, transport: "agent", platform_kind: "none",
      owner: ADMIN_ME.name, host_kind: "personal", shared_count: 0, worker_up: true, lease_end: null, cpu_quota: 6, mem_quota_gb: 24, mps_vram_gb: 16, allow_shared_gpu: false,
      caps: {...baseH.caps, link: "agent", home: ["local", "mac-admin"], disk_scan: "work", claim: false, lifetime: "owned", deadline: false, platform_ops: "none", tenancy: "personal", keepalive: "none", pool: null},
      tags: [{k: "tenancy", text: "个人", tip: "个人私有主机"}, {k: "disk", text: "本机盘", tip: "独立工作盘"}, {k: "link", text: "仅出站", tip: "出站 Agent"}],
      work_disk: {root: "/Users/admin/work", total: 500 * 2 ** 30, free: 180 * 2 ** 30, work_b: 20 * 2 ** 30, warn_gb: 20, stop_gb: 10}};
    const pubExt = {...baseH, id: "lab-fix-1", label: "实验室固定机-1", standalone: true, transport: "ssh", platform_kind: "other",
      owner: null, host_kind: "public", shared_count: 0, worker_up: false, error: null, lease_end: NOW + 12 * 3600, cpu_quota: 16, mem_quota_gb: 64, vram_quota_gb: 24, allow_shared_gpu: true,
      caps: {...baseH.caps, link: "ssh", home: ["local", "lab-fix-1"], disk_scan: "work", claim: false, lifetime: "leased", deadline: true, platform_ops: "remind", tenancy: "public", keepalive: "none", pool: null},
      tags: [{k: "lifetime", text: "外租限时", tip: "外平台租用"}, {k: "disk", text: "本机盘", tip: "独立工作盘"}],
      work_disk: {root: "/data/work", total: 1000 * 2 ** 30, free: 400 * 2 ** 30, work_b: 50 * 2 ** 30, warn_gb: 20, stop_gb: 10}};
    S.hosts = [adminExt, pubExt];

    const calls = [];
    const adminApiHosts = {hosts: [
      {id: "mac-admin", standalone: true, transport: "agent", owner: ADMIN_ME.name, host_kind: "personal", shared_count: 0, users: [ADMIN_ME.name]},
      {id: "lab-fix-1", standalone: true, transport: "ssh", ssh: "lab@192.0.2.88", port: 2222, owner: null, host_kind: "public", shared_count: 0, users: ["alice", "bob", "charlie"]},
    ]};
    const userApiHosts = {hosts: [
      {id: "mac-alice", standalone: true, transport: "agent", owner: "alice", host_kind: "personal", shared_count: 0, users: ["alice"]},
      {id: "lab-fix-1", standalone: true, transport: "ssh", owner: null, host_kind: "public", shared_count: 0},
    ]};
    const mkFetch = (isAdm) => async (u, o) => {
      calls.push([u, o?.body ? JSON.parse(o.body) : null]);
      if (u === "api/hosts") return {ok: true, status: 200, json: async () => isAdm ? adminApiHosts : userApiHosts};
      if (u === "api/worker/stop") return {ok: true, status: 200, json: async () => ({rc: 0, msg: "已停止 worker"})};
      if (u === "api/worker/start") return {ok: true, status: 200, json: async () => ({rc: 0, out: "started"})};
      if (u === "api/me") return {ok: true, status: 200, json: async () => ({...(isAdm ? ADMIN_ME : {...OWNER_ME, name: "alice"}), colab: {balance: null, rate: null, active: null, updated: null, expire_at: null}})};
      if (u.startsWith("api/ephemeral/usage")) return {ok: true, status: 200, json: async () => ({days: 7, total_gpu_hours: 0, total_cu: 0, unrated_hours: 0, jobs_done: 0, jobs_failed: 0, jobs_running: 0, total_hours: 0, daily: [], specs: []})};
      if (u.startsWith("collect") || u.startsWith("overview.json")) return {ok: true, status: 200, json: async () => structuredClone(S)};
      return {ok: true, status: 200, json: async () => ({ok: true})};
    };

    // 1. 管理员视角：侧栏顶层「总览 / 主机 / 算力池 / 共享盘」，折叠「主机」末含「+ 接入主机」，底部「管理」含「人员与账号」「记录」（#775）
    const A = mkCtx(ovSrc, S, {hash: "#/", filename: "overview.js", me: {...ADMIN_ME, scopes: ["read", "project", "admin", "deploy"]}, fetch: mkFetch(true)});
    A.RR = RR;
    page(A, "#/");
    await new Promise(r => setTimeout(r, 0));
    const aSide = el(A, "side").innerHTML;
    for (const [href, lbl] of [["#/hosts", "主机"], ["#/ext/new", "接入主机"], ["#/people", "人员与账号"]]) {
      has(aSide, `href="${href}"`, `管理员侧栏缺少 ${href}`);
      has(aSide, lbl, `管理员侧栏缺少 ${lbl}`);
    }
    ok(!aSide.includes("#/fleet"), "侧栏不得残留旧 #/fleet 路由");
    // 统一主机页「独立主机」选项卡（#/hosts/custom）集中展示独立 SSH 与出站 Agent 主机
    const aCustom = page(A, "#/hosts/custom");
    await new Promise(r => setTimeout(r, 0));
    const aCustom2 = el(A, "view").innerHTML;
    clean(aCustom2, "#775 管理员独立主机选项卡");
    has(aCustom2, 'class="fsum usum"');
    has(aCustom2, "主动连 Agent");
    has(aCustom2, "lab@192.0.2.88:2222");
    has(aCustom2, 'data-hcard="custom"');
    has(aCustom2, 'data-go="#/host-drw/mac-admin"');
    ok(!aCustom2.includes('data-drw="#/host-drw/mac-admin"'), "独立主机卡片点击主区已打开抽屉，不应再渲染冗余「详情」按钮");
    // 全部主机选项卡（#/hosts）点击卡片主区统一展开主机详情抽屉（#780）
    const aAll = page(A, "#/hosts");
    clean(aAll, "#775 管理员全部主机选项卡");
    has(aAll, 'class="fsum usum"');
    has(aAll, 'data-hcard="hosts"');
    has(aAll, 'data-go="#/host-drw/mac-admin"');
    ok(!aAll.includes('data-drw="#/host-drw/mac-admin"'), "全部主机卡片点击主区已打开抽屉，不应再渲染冗余「详情」按钮");
    page(A, "#/");
    run(A, 'setHomeHostMode("card"); render(false)');
    await new Promise(r => setTimeout(r, 0));
    const aHome = el(A, "view").innerHTML;
    clean(aHome, "#448/#723 管理员总览独立主机（卡片模式）");
    has(aHome, "接入主机");
    has(aHome, 'data-swk="open-stop"', "管理员对本人在线独立机应在独立操作区显示停止 worker 按钮");
    has(aHome, 'data-wstart="lab-fix-1"', "管理员对离线公共机应复用唯一启动 worker 按钮");
    has(aHome, 'data-drw="#/ext/mac-admin"'); has(aHome, 'data-drw="#/ext/lab-fix-1"');
    // 统一主机抽屉「细节」折叠含接入方式、防卡顿上限与公共机授权名单
    const admMacDrw = drw(A, "#/host-drw/mac-admin");
    await new Promise(r => setTimeout(r, 0));
    const admMacDrw2 = el(A, "drwp").innerHTML;
    has(admMacDrw2, "出站 Agent"); has(admMacDrw2, "CPU ≤ 6 核"); has(admMacDrw2, "MPS ≤ 16 GiB"); has(admMacDrw2, "外部占卡暂停放行");
    const admPubDrw = drw(A, "#/host-drw/lab-fix-1");
    await new Promise(r => setTimeout(r, 0));
    const admPubDrw2 = el(A, "drwp").innerHTML;
    has(admPubDrw2, "入站 SSH"); has(admPubDrw2, "外部占卡时共享放行"); has(admPubDrw2, "lab@192.0.2.88:2222");
    has(admPubDrw2, "alice、bob、charlie", "管理员抽屉应看到公共固定机授权名单");
    run(A, "closeDrw()");
    // 停止 worker 二次确认调用 POST api/worker/stop
    run(A, `standaloneWkAct("open-stop", "mac-admin")`);
    has(el(A, "view").innerHTML, "确认停止");
    await run(A, `standaloneWkAct("go-stop", "mac-admin")`);
    ok(calls.some(([u, b]) => u === "api/worker/stop" && b?.host === "mac-admin"), "应调用 POST api/worker/stop");

    // 2. 普通用户视角（无平台服务器）：顶层「总览 / 主机」，折叠「主机」末含「+ 接入主机」，隐藏人员与账号且主机页隐藏「平台服务器」选项卡；公共固定机纯只读且绝不泄露 users
    const SU = JSON.parse(JSON.stringify(S));
    SU.hosts = [ownExt, pubExt];
    SU.fleet = null;
    SU.access = {own: ["proj-a"], hosts: ["mac-alice", "lab-fix-1"], pools: []};
    const uMe = {...OWNER_ME, name: "alice", admin: false, write: true, hosts: ["mac-alice", "lab-fix-1"], colab: {balance: null, rate: null, active: null, updated: null, expire_at: null}};
    const U = mkCtx(ovSrc, SU, {hash: "#/", filename: "overview.js", me: uMe, fetch: mkFetch(false)});
    U.RR = RR;
    page(U, "#/");
    await new Promise(r => setTimeout(r, 0));
    const uSide = el(U, "side").innerHTML;
    has(uSide, 'href="#/hosts"');
    has(uSide, 'href="#/ext/new"');
    ok(!uSide.includes("#/fleet"), "普通用户侧栏不得残留任何 #/fleet 路由");
    ok(!uSide.includes("#/people"), "普通用户侧栏绝不能出现人员与账号");
    // 普通用户进入 #/hosts/custom 查看本人私有机与公共固定机，且进入 #/hosts/scm 自动显示空态
    const uCustom = page(U, "#/hosts/custom");
    clean(uCustom, "#775 普通用户独立主机选项卡");
    has(uCustom, "mac-alice"); has(uCustom, "lab-fix-1");
    ok(!uCustom.includes("charlie"), "普通用户独立主机页不得泄露公共机 users 名单");
    const uScmEmpty = page(U, "#/hosts/scm");
    clean(uScmEmpty, "#775 普通用户无平台机直访 #/hosts/scm 空态");
    has(uScmEmpty, "你名下当前没有持有的平台服务器");
    // 0 台独立主机时 #/hosts/custom 渲染统一引导空态
    const SU0 = JSON.parse(JSON.stringify(SU));
    SU0.hosts = [];
    const U0 = mkCtx(ovSrc, SU0, {hash: "#/hosts/custom", filename: "overview.js", me: uMe, fetch: mkFetch(false)});
    const emptyCustom = page(U0, "#/hosts/custom");
    clean(emptyCustom, "#775 0 台独立主机空态");
    has(emptyCustom, 'class="hosts-empty"'); has(emptyCustom, "尚未接入独立主机"); has(emptyCustom, 'data-drw="#/ext/new"');
    page(U, "#/");
    run(U, 'setHomeHostMode("card"); render(false)');
    await new Promise(r => setTimeout(r, 0));
    const uHome = el(U, "view").innerHTML;
    clean(uHome, "#448/#723 普通用户总览独立主机（卡片模式）");
    has(uHome, ">个人</span>"); has(uHome, ">本机盘</span>");
    has(uHome, 'data-drw="#/ext/mac-alice"', "本人私有独立主机应允许编辑");
    has(uHome, 'data-drw="#/ext/share/mac-alice"', "本人私有独立主机应提供快捷共享入口");
    ok(!uHome.includes('data-drw="#/ext/lab-fix-1"'), "公共固定机绝不能给普通用户编辑按钮");
    ok(!uHome.includes("bob") && !uHome.includes("charlie"), "普通用户绝不能看到公共固定机 users 授权名单");
    // #483：普通用户对本人私有独立主机可自助启停 worker，公共固定机严格无启停按钮
    has(uHome, 'data-swk="open-stop" data-id="mac-alice"', "普通用户对本人在线私有独立机应看到停止 worker 按钮");
    ok(!uHome.includes('data-wstart="lab-fix-1"') && !uHome.includes('data-id="lab-fix-1"'), "公共固定机绝不能给普通用户 worker 启停按钮");
    run(U, `standaloneWkAct("open-stop", "mac-alice")`);
    has(el(U, "view").innerHTML, "确认停止");
    calls.length = 0;
    await run(U, `standaloneWkAct("go-stop", "mac-alice")`);
    ok(calls.some(([u, b]) => u === "api/worker/stop" && b?.host === "mac-alice"), "普通用户停止本人主机应调用 POST api/worker/stop");
    // 本人私有独立主机未启动时，总览主机卡与主机抽屉均应显示「启动 worker」按钮（公网入口同样可用）
    run(U, `D.hosts[0].worker_up = false; ME.entry = "public"; render(false);`);
    has(el(U, "view").innerHTML, 'data-wstart="mac-alice"', "普通用户对本人未启动独立主机应看到启动 worker 按钮");
    has(drw(U, "#/host-drw/mac-alice"), 'data-wstart="mac-alice"', "普通用户在本人独立主机抽屉应看到启动 worker 按钮");
    const uPubDrw = drw(U, "#/host-drw/lab-fix-1");
    ok(!uPubDrw.includes('data-wstart="lab-fix-1"'), "普通用户在公共固定机抽屉绝不能看到启动 worker 按钮");
    ok(!uPubDrw.includes("bob") && !uPubDrw.includes("charlie"), "普通用户在公共固定机抽屉绝不能看到授权名单");
    // 彻底拦截 #/people 与 #/people/OWNER
    has(page(U, "#/people"), "组内人员与账号管理只有管理员看得到");
    page(U, "#/people/OWNER");
    ok(!run(U, "DKEY"), "普通用户访问 #/people/OWNER 不得打开人员抽屉");
    // #/me 收口（#756）：移除重复的「我的算力」表、外部主机卡片墙与 Colab 区块，保留页头紧凑摘要与命令行
    const uMeHtml = page(U, "#/me");
    clean(uMeHtml, "#448/#756 我的账号瘦身");
    ok(!uMeHtml.includes("我的外部主机") && !uMeHtml.includes("我的 Colab") && !uMeHtml.includes("<b>我的算力</b>"), "#/me 不应再重复渲染外部主机、Colab 或我的算力大表");
    has(uMeHtml, "命令行");
  });

  ta("overview", "#455 算力池多用户调度权重可视化 GUI（抽屉实时调权、池卡片只读/管理份额条与调度卡加权）", async () => {
    const OPTS = {
      pools: [{id: "shared", host_id: "pool", label: "共有算力池", hosts: ["srv-a"], members: ["amy", "bob"],
               member_weights: {amy: 2}, exclusive: false, worker_home: "/root/data1/labmon", lists: 1}],
      hosts: [
        {id: "srv-a", label: "srv-a（A6000）", worker_home: "/root/data1/labmon", gpus: 4, returned: false, standalone: false, borrow: false, share_host: true, eligible: true, why: "", pool_id: "shared", pool_label: "共有算力池"},
        {id: "srv-c", label: "srv-c（A6000）", worker_home: "/root/data1/labmon", gpus: 4, returned: false, standalone: false, borrow: false, share_host: true, eligible: true, why: "", pool_id: null, pool_label: null},
      ],
      fleet_servers: [],
      users: [{name: "amy", fleet_person: "OWNER"}, {name: "bob", fleet_person: "PERSON3"}],
      admins: [{name: "boss", fleet_person: "BOSS"}],
      error: null,
    };

    // 1. 管理员算力池页：展示紧凑成员份额分布条（加权分配、折算卡数）与「调权重」按钮
    const A = accCtx(OV, ADMIN_ME);
    run(A, `POSTED = []; collectNow = () => {};`);
    A.fetch = (u, o) => {
      if (u.startsWith("api/pools/options")) return Promise.resolve({ok: true, json: async () => OPTS});
      A.POSTED.push([u, o?.body ? JSON.parse(o.body) : null]);
      return Promise.resolve({ok: true, json: async () => ({msg: "已保存"})});
    };
    const admPool = page(A, "#/pool");
    clean(admPool, "#455 管理员算力池页");
    has(admPool, "成员调度份额"); has(admPool, "加权分配");
    has(admPool, "OWNER"); has(admPool, "×2"); has(admPool, "PERSON3");
    const wbarM = admPool.match(/<div class="bar pool-wbar[^"]*"[^>]*>[\s\S]*?<\/div>/);
    ok(wbarM && !wbarM[0].includes("<span>"),
       "成员调度份额分段条内不应再强塞 <span> 截断文字");
    has(admPool, 'data-drw="#/pool/edit/shared">调权重</button>');
    // #581、#671 池卡上的共享队列：认领中几行、借来的卡、积压几行（pool.queue_text 同一说法）
    const SM = accCtx(J("overview_shared.json"), ADMIN_ME);
    const smPool = page(SM, "#/pool"); clean(smPool, "#581 共享队列池卡");
    has(smPool, "共享清单 1 条；认领中 srv-a 2 行；借来的卡 1 台认领 1 行；积压 3 行");
    ok(!smPool.includes("待迁") && !page(SM, "#/").includes("待迁"), "部署那次的迁移删了：池卡与总览不再写待迁");
    ok(!admPool.includes("调度方式"), "池卡没有调度方式");

    // 2. 本池普通成员（OVUP）算力池页：只读可见本池权重分布条与「你」标示，绝无编辑/调权重按钮，仍无他人项目泄露
    const UM = accCtx(OVUP, {...OWNER_ME, name: "amy", admin: false, pools: ["pool"], pool_member: true});
    const uPool = page(UM, "#/pool");
    clean(uPool, "#455 普通池成员算力池页");
    has(uPool, "成员调度份额"); has(uPool, "OWNER"); has(uPool, "×2"); has(uPool, ">你</span>");
    ok(!uPool.includes("调权重") && !uPool.includes('data-drw="#/pool/edit/'), "普通池成员不应出现编辑或调权重按钮");
    ok(!uPool.includes("amy、bob"), "普通池成员仍不得看到成员名单");

    // 3. 管理员打开编辑抽屉：多用户调度权重可视化区完整交互（快捷档、步进、滑块、点击直输、管理员纳入、恢复均分与保存载荷）
    page(A, "#/pool/edit/shared");
    await new Promise(r => setTimeout(r, 0));
    const drw0 = el(A, "drwp").innerHTML;
    clean(drw0, "#455 编辑抽屉权重区");
    has(drw0, "多用户调度权重"); has(drw0, 'id="plwbar"'); has(drw0, "约 2.7 卡"); has(drw0, "约 1.3 卡");
    has(drw0, 'data-pl="pwreset"'); has(drw0, 'data-pl="pwaddadm" data-v="boss"');
    // 勾上 srv-c 变 8 卡，折算卡数即时联动（67% * 8 ≈ 5.3 卡）
    run(A, `poolInput({dataset: {plf: "host", v: "srv-c"}, checked: true}, "change")`);
    has(el(A, "drwp").innerHTML, "约 5.3 卡");
    // 点击快捷档把 bob 设为 ×2（变 2:2 即 50% / 约 4.0 卡）
    run(A, `poolAct("pwset", {v: "bob", w: "2"})`);
    has(el(A, "drwp").innerHTML, "约 4.0 卡");
    // 步进调高 amy（2 → 3），滑块调低 bob（下标 1 → ×0.5），点击直输 amy 为 4.5
    run(A, `poolAct("pwu", {v: "amy"})`);
    ok(run(A, `PM.form.weights.amy === 3`), "步进调高应从 2 到 3");
    run(A, `poolInput({dataset: {plf: "pwrange", v: "bob"}, value: "1"}, "change")`);
    ok(run(A, `PM.form.weights.bob === 0.5`), "滑块档位 1 应为 0.5");
    run(A, `poolAct("pwe", {v: "amy"})`);
    has(el(A, "drwp").innerHTML, 'data-plwin="amy"');
    run(A, `poolWCommit("amy", "4.5")`);
    ok(run(A, `PM.form.weights.amy === 4.5`), "直输提交 4.5 应生效");
    // 纳入管理员 boss 并设权重 ×2
    run(A, `poolAct("pwaddadm", {v: "boss"})`);
    run(A, `poolAct("pwset", {v: "boss", w: "2"})`);
    has(el(A, "drwp").innerHTML, "BOSS");
    // 提交保存：载荷含准确 member_weights
    await run(A, `poolAct("save", {})`);
    const req1 = run(A, "POSTED[0]");
    ok(req1 && req1[0] === "api/pools/save"
       && req1[1].member_weights?.amy === 4.5 && req1[1].member_weights?.bob === 0.5 && req1[1].member_weights?.boss === 2,
       "保存载荷 member_weights 不对：" + JSON.stringify(req1));
    // 重新打开抽屉，测试一键恢复均分（传 {}）
    run(A, "POSTED = []");
    page(A, "#/pool/edit/shared");
    await new Promise(r => setTimeout(r, 0));
    run(A, `poolAct("pwreset", {})`);
    ok(/data-pl="pwreset"[^>]*disabled/.test(el(A, "drwp").innerHTML), "恢复均分后恢复均分按钮应禁用");
    await run(A, `poolAct("save", {})`);
    const req2 = run(A, "POSTED[0]");
    ok(req2 && JSON.stringify(req2[1].member_weights) === "{}", "恢复均分保存应提交空对象 {}：" + JSON.stringify(req2));

    // 4. 调度卡加权应得份额：管理员多用户按 pw / totW 计算；普通用户按后端纯匿名 people_w 分母计算
    const SW = JSON.parse(JSON.stringify(OV));
    SW.sched.projects = [
      {...OV.sched.projects[0], id: "proj-a", person: "AMY", pk: "k1", puse: 10, pw: 2, w: 1, use: 10, cards: 1, queued: 0, waiting: 0},
      {...OV.sched.projects[1], id: "proj-b", person: "BOB", pk: "k2", puse: 5, pw: 1, w: 1, use: 5, cards: 1, queued: 0, waiting: 0},
    ];
    SW.sched.use_sum = 15;
    const AW = accCtx(SW, ADMIN_ME);
    const scAdmin = run(AW, "schedCard()");
    clean(scAdmin, "#455 管理员加权调度卡");
    has(scAdmin, "/ 67%", "权重 2/(2+1) 应得 67%");
    has(scAdmin, "/ 33%", "权重 1/(2+1) 应得 33%");
    has(scAdmin, "×2");
    const SWU = JSON.parse(JSON.stringify(OVU));
    SWU.sched.projects = [{...SW.sched.projects[0]}];
    SWU.sched.people_n = 2;
    SWU.sched.people_w = 3;
    SWU.sched.cpeople_n = 2;
    SWU.sched.cpeople_w = 3;
    SWU.sched.use_sum = 15;
    SWU.sched.cuse_sum = 15;
    const UW = accCtx(SWU, OWNER_ME);
    const scUserCard = run(UW, "schedCard()");
    const scUserBar = run(UW, "personBar([D.sched.projects[0]])");
    has(scUserCard, "我的竞争期份额", "普通用户算力池页应顶部露出我的竞争期份额");
    has(scUserBar, "/ 67%", "普通用户按 cpeople_w=3 与本人 pw=2 应得 67%");
    has(tips(scUserBar), "总权重 3");
  });
};
