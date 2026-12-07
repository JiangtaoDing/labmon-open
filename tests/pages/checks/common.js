// 脚本语法、common.js 唯一实现、postJSON / 断连重试与通用交互检查。
"use strict";

module.exports = function register(ctx) {
  const {vm, W, J, R, ok, t, ta, has, ovSrc, pgSrc, ovHtml, pgHtml, OV, OVU, PJ, RR, EVN, mkCtx, run, fire, ADMIN_ME, USER_ME, ovCtx, accCtx, el, app, drw, focusText, clickOn, page, once, O, P} = ctx;

  /* ---------- 语法：与 node --check 同一件事（vm.Script 只编译不执行） ---------- */
  t("syntax", "overview.html 的脚本能编译", () => new vm.Script(ovSrc, {filename: "overview.js"}));
  t("syntax", "page.html 的脚本能编译", () => new vm.Script(pgSrc, {filename: "page.js"}));
  t("syntax", "渲染出的页面各只有一个 <script>（数据里的 </script> 已转义）", () => {
    ok((ovHtml.match(/<script/g) || []).length === 1 && (pgHtml.match(/<script/g) || []).length === 1);
  });
  t("syntax", "总览五格指标的样式还在（k5 最后一格跨两列）", () => ok(/\.kpis\.k5 > :last-child \{ grid-column: span 2; \}/.test(ovHtml)));
  t("syntax", "dom.js 预编译脚本缓存在不同 mkCtx 间状态隔离且报错行号不偏移", () => {
    const mini = "let ME = /*__ME__*/null;\nlet D = /*__DATA__*/null;\nlet N = 0;\n";
    const snap = {xs: [1]};
    const c1 = mkCtx(mini, snap, {filename: "mini.js"});
    run(c1, 'D.xs.push(2); ME.name = "mutated"; N = 99;');
    const c2 = mkCtx(mini, snap, {filename: "mini.js"});
    ok(snap.xs.length === 1 && ADMIN_ME.name === "boss", "mkCtx 污染了外部传入的快照或 ADMIN_ME");
    ok(run(c2, 'D.xs.length === 1 && D.xs instanceof Array && ME.name === "boss" && N === 0 && !("__takeInit" in window)'), "预编译缓存跨上下文串状态或残留临时属性");
    const filled = 'let ME = {"name":"preset"};        // 已填好\nlet D = null;\n';
    const cf1 = mkCtx(filled, {ok: 1}, {filename: "filled.js"});
    const cf2 = mkCtx(filled, {ok: 1}, {filename: "filled.js", me: {name: "override"}});
    ok(run(cf1, 'ME.name === "preset"') && run(cf2, 'ME.name === "override"'), "已填 ME 的保留/覆盖语义不对");
    let stack = "";
    try { mkCtx('let ME = null;\nlet D = null;\nthrow new Error("boom");\n', {}, {filename: "linecheck.js"}); }
    catch (e) { stack = String(e && e.stack || e); }
    ok(/linecheck\.js:3\b/.test(stack), "预编译脚本报错行号偏移：" + stack);
  });
  t("overview", "Safari 点按钮、勾选框不挪焦点：common.js 的点击处理先让输入框失焦，点完当场重画（#129、#131）", () => {
    // 项目配置：焦点在表单的输入框里点下移、保存，抽屉不经整页渲染就重画
    const C = ovCtx(OV, RR, "#/p/proj-a/manage"); let f;
    drw(C, "#/p/proj-a/manage"); run(C, `CFE = Object.create(null); cfgInput({dataset: {cf: "title", p: "proj-a"}, value: "Alpha 2"}, "input"); render(false)`);
    focusText(C, `dataset: {cf: "title", p: "proj-a"},`); clickOn(C, "[data-cfb]", {cfb: "down:0", p: "proj-a"});
    ok(run(C, "BL === 1 && document.activeElement === document.body && PENDING === false"), "点上移下移后焦点还在输入框里、重画被挡住");
    f = run(C, 'document.getElementById("drwp").innerHTML'); ok(f.indexOf('value="消融 B"') < f.indexOf('value="E1 主实验"'), "下移后抽屉没重画");
    run(C, `fetch = () => new Promise(() => {})`);
    focusText(C, `dataset: {cf: "title", p: "proj-a"},`); clickOn(C, "[data-cfb]", {cfb: "save", p: "proj-a"});
    ok(run(C, "BL === 1 && PENDING === false"), "保存后焦点还在输入框里、重画被挡住");
    has(run(C, 'document.getElementById("drwp").innerHTML'), "正在保存…", "保存时抽屉没重画");
    // 暂停的弹窗：焦点在到期的输入框里点「暂停」，弹窗当场换成「正在保存…」
    run(C, `CFE = Object.create(null); location.hash = "#/"; render(true); schedAct("p", "proj-a"); whenTap({wq: "clr"}); render(false)`); has(el(C, "view").innerHTML, `id="schp"`, "暂停弹窗");
    focusText(C, `id: "schp",`); clickOn(C, "[data-sch]", {sch: "pgo", p: "proj-a"});
    ok(run(C, "BL === 1 && PENDING === false"), "点暂停的确认后焦点还在输入框里、重画被挡住"); has(el(C, "view").innerHTML, "正在保存…", "点确认后弹窗没重画");
    // 勾选框（保活守护的开关）：点它的 click 先于 change，change 里的 render(false) 不被挡
    run(C, `POP = null; location.hash = "#/hosts/scm/auto"; render(true)`);
    focusText(C, `id: "gdidle",`);
    const cb = {dataset: {gd: "srv-d"}, type: "checkbox", checked: true, closest(q) { return /input/.test(q) ? this : null; }};
    fire(C, "click", cb); ok(run(C, "BL === 1"), "点勾选框没让输入框失焦"); fire(C, "change", cb); ok(run(C, "PENDING === false"), "勾选框的 change 重画被挡住");
    // 点的就是能打字的控件（焦点所在的那个、另一个输入框、指向输入框的 label）：不动，浏览器自己给焦点
    focusText(C); fire(C, "click", run(C, "document.activeElement")); ok(run(C, "BL === 0"), "点输入框自己也失焦了");
    fire(C, "click", {type: "number", closest(q) { return /input/.test(q) ? this : null; }}); ok(run(C, "BL === 0"), "点另一个输入框时先失焦了");
    const lab = {type: "", closest(q) { return q === "label" ? lab : null; }, control: {type: "date", closest(q) { return /input/.test(q) ? this : null; }}};
    fire(C, "click", lab); ok(run(C, "BL === 0"), "点时刻控件的 label 时先失焦了");
    lab.control = {type: "checkbox", closest(q) { return /input/.test(q) ? this : null; }};
    fire(C, "click", lab); ok(run(C, "BL === 1"), "点勾选框的 label 没让输入框失焦");
    run(C, "document.activeElement = document.body");
  });
  /* ---------- 第 4 批：两页的平行实现收进 common.js（源码上只定义一次且两页同一行；行为上各一条） ---------- */
  // name 在 src 里的顶层定义行（function / const / let）；common.js 内联进两页，所以两页里的定义行必须一样且只有一行
  t("common", "悬停提示的外壳只在 common.js：showTip / pinTip / hideTip / flashTip / tipCheck / tipBind，两页不再各自定义，tipGuards、TOUCH、TIPEL 已删", () => {
    for (const n of ["placeTip", "showTip", "pinTip", "hideTip", "flashTip", "tipCheck", "tipBind", "TIP", "TIPS", "clipNames"]) once(n);
    for (const [src, what] of [[ovSrc, "工作台"], [pgSrc, "项目页"]]) {
      ok(!/tipGuards|\bTIPEL\b|\bTOUCH\b|\btipT\b/.test(src), what + " 还有旧外壳的名字");
      ok((src.match(/addEventListener\("mousemove"/g) || []).length === 1, what + " mousemove 绑了不止一次");
      ok((src.match(/addEventListener\("mouseout"/g) || []).length === 1, what + " mouseout 绑了不止一次");
    }
    // 行为：显示记下元素，元素不在页面上了 tipCheck 收起；flashTip 也显示
    const r = run(O, `(() => { const el = {isConnected: true}; showTip({clientX: 10, clientY: 10}, "文字", el); const a = [TIP.style.display, TIP.textContent, TIPS.el === el];
      tipCheck(); a.push(TIP.style.display); el.isConnected = false; tipCheck(); a.push(TIP.style.display, TIPS.el);
      flashTip({clientX: 10, clientY: 10}, "闪", null); a.push(TIP.style.display); hideTip(); a.push(TIP.style.display); return a; })()`);
    ok(JSON.stringify(r) === JSON.stringify(["block", "文字", true, "block", "none", null, "block", "none"]), JSON.stringify(r));
    ok(run(P, 'showTip({clientX: 1, clientY: 1}, "p"); TIP.style.display') === "block");
  });
  t("common", "触屏（hover: none）下按钮不弹悬停提示、忽略兼容 mousemove，抽屉关闭立即 hideTip 且触屏不渲染 Esc 键盘提示（#411）", () => {
    const C = ovCtx(OV, RR, "#/");
    run(C, `matchMedia = () => ({matches: false})`);
    const deskHead = run(C, 'dHead("", "测试", "")');
    const deskNav = run(C, 'dNav(["a", "b"], "a")');
    ok(deskHead.includes('data-tip="关闭（Esc）"'), "桌面端抽屉关闭按钮应保留 Esc 提示");
    ok(deskNav.includes('data-tip="上一个（←）"') && deskNav.includes('data-tip="下一个（→）"'), "桌面端抽屉翻页按钮应保留方向键提示");

    run(C, `matchMedia = q => ({matches: q === "(hover: none)"}); hideTip()`);
    const touchHead = run(C, 'dHead("", "测试", "")');
    const touchNav = run(C, 'dNav(["a", "b"], "a")');
    ok(!touchHead.includes("关闭（Esc）") && !touchHead.includes("data-tip="), "触屏端抽屉关闭按钮不应渲染 data-tip：" + touchHead);
    ok(!touchNav.includes("（←）") && !touchNav.includes("（→）"), "触屏端抽屉翻页按钮不应渲染方向键提示：" + touchNav);

    const btn = {dataset: {tip: "关闭（Esc）"}, closest(s) { return s.includes("data-tip") || s.includes("button") ? this : null; }};
    const badge = {dataset: {tip: "状态说明"}, closest(s) { return s.includes("data-tip") ? this : null; }};
    fire(C, "mousemove", btn, {clientX: 20, clientY: 20});
    ok(run(C, "TIP.style.display") === "none", "触屏兼容 mousemove 不应显示 #tip");

    fire(C, "click", badge, {clientX: 20, clientY: 20});
    ok(run(C, 'TIP.style.display === "block" && TIP.textContent === "状态说明" && TIP.classList.contains("pin") && TIPS.pin === true && TIPS.t === 0'), "触屏点非按钮 [data-tip] 应 pinTip 固定可滚动且不设 3 秒自动关闭");
    ok(run(C, 'TIP.style.maxHeight.endsWith("px")'), "placeTip 应按 viewBand 设置 maxHeight");

    // 固定态下点 #tip 内部或在其内滚动不应关闭；再点同一元素或按 Esc 关闭
    const tipInner = {closest() { return null; }};
    run(C, "TIP.contains = x => x === globalThis.__ti");
    C.__ti = tipInner;
    fire(C, "click", tipInner, {clientX: 25, clientY: 25});
    ok(run(C, 'TIP.style.display === "block" && TIPS.pin === true'), "固定态点 #tip 内部不应关闭");
    fire(C, "scroll", tipInner);
    ok(run(C, 'TIP.style.display === "block" && TIPS.pin === true'), "固定态在 #tip 内部滚动不应关闭");
    fire(C, "click", badge, {clientX: 20, clientY: 20});
    ok(run(C, 'TIP.style.display === "none" && TIPS.pin === false && !TIP.classList.contains("pin")'), "触屏再点同一 [data-tip] 应关闭 #tip");

    // 再次打开后按 Esc 关闭；点 [data-kpi] 卡片不弹 #tip
    fire(C, "click", badge, {clientX: 20, clientY: 20});
    ok(run(C, 'TIP.style.display === "block" && TIPS.pin === true'), "重开固定态失败");
    fire(C, "keydown", badge, {key: "Escape"});
    ok(run(C, 'TIP.style.display === "none" && TIPS.pin === false'), "按 Esc 应关闭 #tip");

    const kpiCard = {dataset: {kpi: "gpu", tip: "摘要"}, closest(s) { return s.includes("data-kpi") || s.includes("data-tip") ? this : null; }};
    fire(C, "click", kpiCard, {clientX: 20, clientY: 20});
    ok(run(C, 'TIP.style.display === "none" && TIPS.el === null'), "触屏点 KPI 卡片不应弹 #tip");

    fire(C, "click", badge, {clientX: 20, clientY: 20});
    fire(C, "click", btn, {clientX: 20, clientY: 20});
    ok(run(C, 'TIP.style.display === "none" && TIPS.el === null && TIPS.t === 0'), "触屏点按钮应隐藏 #tip 且清理定时器");

    // 打开抽屉后显示 #tip，再 closeDrw()：即使 320ms 尚未清空 DOM，#tip 也必须立即隐藏
    run(C, `history.replaceState = (s, t, h) => { location.hash = h; }; nav("#/colab"); flashTip({clientX: 10, clientY: 10}, "残留检查", {isConnected: true})`);
    ok(run(C, 'document.getElementById("drw").classList.contains("on") && TIP.style.display === "block"'), "打开抽屉并显示提示前置失败");
    run(C, "closeDrw()");
    ok(run(C, 'TIP.style.display === "none" && TIPS.el === null && TIPS.t === 0 && !document.getElementById("drw").classList.contains("on")'), "关闭抽屉应立即隐藏 #tip");
    ok(/#drw\s*\{[^}]*overflow:\s*hidden[^}]*visibility:\s*hidden/.test(ovHtml), "#drw 关闭态应有 overflow: hidden 与 visibility: hidden");
    ok(/#drw\.on\s*\{[^}]*visibility:\s*visible/.test(ovHtml), "#drw.on 应切回 visibility: visible");
  });
  t("common", "全站右侧抽屉在当前页就地叠加不跳转背景页、保留滚动位置、关闭回原页，直达书签优雅回退默认底页（#446）", () => {
    const installHist = C => run(C, `(() => {
      const st0 = history.state;
      const stack = [{h: location.hash, s: st0}];
      let idx = 0;
      Object.defineProperty(history, "state", {get: () => stack[idx].s, configurable: true});
      history.replaceState = (s, t, h) => { stack[idx] = {h: h ?? stack[idx].h, s}; if (h != null) location.hash = h; };
      history.pushState = (s, t, h) => { stack.splice(idx + 1); stack.push({h, s}); idx = stack.length - 1; location.hash = h; };
      globalThis.__histBack = () => { if (idx > 0) { idx--; location.hash = stack[idx].h; firePop(); } };
      globalThis.__histFwd = () => { if (idx + 1 < stack.length) { idx++; location.hash = stack[idx].h; firePop(); } };
      globalThis.__stack = stack;
    })()`);
    // 1) 在主机页 #/host/srv-a（含滚动位置）打开多类抽屉：背景始终为主机页、不丢滚动、关闭回 #/host/srv-a
    const C = accCtx(OV, ADMIN_ME, "#/host/srv-a");
    installHist(C);
    run(C, `document.getElementById("main").scrollTop = 260`);
    for (const [href, dk] of [["#/ext/srv-a", "ext:srv-a"], ["#/ext/edit/srv-a", "ext:srv-a"], ["#/colab", "colab:"], ["#/hosts/scm/auto", "auto:"], ["#/archived", "arch:"], ["#/pool/new", "pool:"]]) {
      run(C, `nav(${JSON.stringify(href)})`);
      ok(run(C, `route().kind === "host" && route().id === "srv-a"`), `${href} 不应跳走主机底页`);
      ok(run(C, `DKEY === ${JSON.stringify(dk)} && document.getElementById("drw").classList.contains("on")`), `${href} 未打开抽屉 ${dk}`);
      ok(run(C, `document.getElementById("main").scrollTop === 260`), `${href} 打开时丢失滚动位置`);
      ok(run(C, `history.state?.bg === "#/host/srv-a"`), `${href} 未在 history.state 记底页`);
      run(C, "closeDrw()");
      ok(run(C, `location.hash === "#/host/srv-a" && !DKEY && !document.getElementById("drw").classList.contains("on")`), `${href} 关闭后未停回原主机页`);
      ok(run(C, `document.getElementById("main").scrollTop === 260`), `${href} 关闭后丢失滚动位置`);
    }
    // 2) 在 #/me/security 打开 #/ext/new 与 #/hosts/scm/srv/srv-a：背景保持 #/me/security，关闭回 #/me/security（#756：#/me/tokens 已归并进 security）
    run(C, `nav("#/me/security"); nav("#/ext/new")`);
    ok(run(C, `route().kind === "me" && route().tab === "security" && DKEY === "ext:"`), "我的账号页打开外部机抽屉不应跳走");
    run(C, "closeDrw()");
    ok(run(C, `location.hash === "#/me/security" && !DKEY`), "关闭外部机抽屉应回到 #/me/security");
    run(C, `nav("#/hosts/scm/srv/srv-a")`);
    ok(run(C, `route().kind === "me" && route().tab === "security" && DKEY === "srv:srv-a"`), "我的账号页打开服务器详情抽屉不应跳走");
    run(C, "closeDrw()");
    ok(run(C, `location.hash === "#/me/security" && !DKEY`), "关闭服务器详情抽屉应回到 #/me/security");
    // 3) 在总览 #/ 打开 #/pool/new：背景保持总览，关闭回 #/
    run(C, `nav("#/"); nav("#/pool/new")`);
    ok(run(C, `route().kind === "home" && DKEY === "pool:"`), "总览页新建算力池不应跳到 #/pool");
    run(C, "closeDrw()");
    ok(run(C, `location.hash === "#/" && !DKEY`), "总览页关闭算力池抽屉应回到 #/");
    // 4) 在 #/people 打开 #/hosts/scm/auto：背景保持人员页，关闭回 #/people
    run(C, `nav("#/people"); nav("#/hosts/scm/auto")`);
    ok(run(C, `route().kind === "people" && DKEY === "auto:"`), "人员页打开自动运维不应切回主机页");
    run(C, "closeDrw()");
    ok(run(C, `location.hash === "#/people" && !DKEY`), "关闭自动运维抽屉应回到 #/people");
    // 5) 在项目页 #/p/proj-a 打开 #/archived：背景保持项目页 iframe，关闭回 #/p/proj-a
    run(C, `nav("#/p/proj-a"); nav("#/archived")`);
    ok(run(C, `route().kind === "p" && route().id === "proj-a" && FRAME === "proj-a" && DKEY === "arch:"`), "项目页打开已归档抽屉不应跳走");
    run(C, "closeDrw()");
    ok(run(C, `location.hash === "#/p/proj-a" && FRAME === "proj-a" && !DKEY`), "关闭已归档抽屉应留在项目页");
    // 6) 直达抽屉书签（无底页 BG===null）：回退各自默认底页，不白屏，关闭停在默认底页
    for (const [href, kind, tab, back] of [
      ["#/ext/srv-a", "home", undefined, "#/"],
      ["#/colab", "home", undefined, "#/"],
      ["#/hosts/scm/auto", "hosts", "scm", "#/hosts/scm"],
      ["#/pool/new", "pool", undefined, "#/pool"],
      ["#/people/OWNER", "people", undefined, "#/people"],
    ]) {
      const D0 = accCtx(OV, ADMIN_ME, href);
      installHist(D0);
      ok(run(D0, `route().kind === ${JSON.stringify(kind)} && route().tab === ${JSON.stringify(tab)} && !!DKEY`), `直达 ${href} 应回退默认底页 ${kind}`);
      run(D0, "closeDrw()");
      ok(run(D0, `location.hash === ${JSON.stringify(back)} && !DKEY`), `直达 ${href} 关闭后应停在 ${back}`);
    }
    // 7) 权限按抽屉类型校验，不因底页是 home 而绕过
    const U = accCtx(OVU, USER_ME, "#/");
    installHist(U);
    run(U, `nav("#/pool/new")`);
    ok(run(U, `!DKEY && !document.getElementById("drw").classList.contains("on")`), "普通用户在总览打开 #/pool/new 不应绕过管理员校验");
    run(U, `nav("#/hosts/scm/auto")`);
    ok(run(U, `!DKEY && !document.getElementById("drw").classList.contains("on")`), "普通用户在总览打开 #/hosts/scm/auto 不应绕过管理员校验");
    // 8) 在非 fleet 底页打开人员账号抽屉时，accLeave 同样按抽屉类型追踪并清理一次性设置码原文
    const P1 = accCtx(OV, ADMIN_ME, "#/host/srv-a");
    installHist(P1);
    run(P1, `nav("#/people/OWNER/account"); ACC.show = {page: "users", k: "code", where: "list", name: "amy", v: "host-bg-secret"}; const v0 = ACC.visit; closeDrw(); globalThis.__v1 = ACC.visit; nav("#/people/OWNER/account"); globalThis.__v2 = ACC.visit; globalThis.__v0 = v0;`);
    ok(run(P1, `ACC.show === null && __v1 > __v0 && __v2 > __v1`), "非 fleet 底页关闭人员账号抽屉应清理 ACC.show 并推进 ACC.visit");
  });
  t("common", "租期：「一天内到期」只由 leaseSoon 判，带配色的只由 leaseHtml 出；页面上别处不再算 lease_end - now", () => {
    ok(!/lease_end\s*-\s*(now|D\.generated)\b/.test(ovSrc), "还有自己算租期剩余的：" + (/.{0,60}lease_end\s*-\s*(now|D\.generated).{0,40}/.exec(ovSrc) || [])[0]);
    ok((ovSrc.match(/< 86400/g) || []).length === 1, "「< 86400」出现在 leaseSoon 之外");
    const tinted = ovSrc.split("\n").filter(l => /lease/i.test(l) && l.includes("color:var(--bad)"));
    ok(tinted.length === 1 && tinted[0].startsWith("const leaseHtml"), "租期的红色配色不只在 leaseHtml：\n" + tinted.map(l => l.slice(0, 120)).join("\n"));
    const r = run(O, `[leaseSoon(D.generated + 3600), leaseSoon(D.generated + 3 * 86400), leaseSoon(D.generated - 5), leaseSoon(null), leaseSoon(undefined),
      leaseHtml(D.generated + 3600), leaseHtml(D.generated + 3 * 86400, "租期"), leaseHtml(D.generated - 5, "租期"), leaseRem(D.generated + 3600), leaseText({lease_end: null}), leaseLeft(D.generated + 7)]`);
    ok(r[0] === true && r[1] === false && r[2] === true && r[3] === false && r[4] === false, "leaseSoon：" + JSON.stringify(r.slice(0, 5)));
    ok(r[5] === `剩 <b style="color:var(--bad)">${run(O, "dur(3600)")}</b>`, r[5]);
    ok(r[6] === `租期剩 <b style="">${run(O, "dur(3 * 86400)")}</b>`, r[6]);
    ok(r[7] === `<b style="color:var(--bad)">租期已过</b>` && r[8] === `剩 ${run(O, "dur(3600)")}` && r[9] === "" && r[10] === 7, JSON.stringify(r.slice(7)));
    // 总览 KPI、主机表、组内指标与卡片都经 leaseHtml
    const h = page(O, "#/"); has(h, `<div class="k">最早到期的租期</div><div class="v">${run(O, "leaseHtml(D.hosts.filter(h => h.lease_end).sort((a, b) => a.lease_end - b.lease_end)[0].lease_end)")}</div>`, "KPI");
    has(h, run(O, 'leaseHtml(D.hosts[0].lease_end, "租期")'), "主机表");
    const f = page(O, "#/hosts/scm"); ok(f.includes("租期剩 <b"), "组内卡片的租期不经 leaseHtml");
    ok(/(下一个到期|最早到期)<\/span><b style="">(剩 <b style="[^"]*">[^<]+<\/b> · |<b style="color:var\(--bad\)">已过<\/b> · |—)/.test(f), "组内指标「下一个到期」不经 leaseHtml");
  });
  t("common", "主机名只有三种：短名 hostShort（表格的主机列、时间线、KPI 的注）、全名 h.label、组内 fName；表格里借来的主机写「借 EVA」", () => {
    once("hostShort");
    // srv-a 的任务、等待、已跑完与临时指令都挂到借来的 srv-b 上：主机列该写「借 OWNER」
    const r = run(O, `(() => { const [a, b] = D.hosts; const jb = {...a.status.running[0], h: b}; const ws = a.status.waiting.map(w => ({...w, h: b}));
      return [jobsTable([jb], true), waitingTable(ws, true), doneTable([{...a.done[0], h: b}], true), rankTip(ws[1], ws), ovrTable([{...a.status.overrides[0], h: b}], true)]; })()`);
    has(r[0], `>${run(O, "hostShort(D.hosts[1])")}</a>`, "jobsTable 主机列"); ok(!r[0].includes(">srv-b</a>"), "jobsTable 还写 id");
    has(r[1], `<td class="nw">借 OWNER</td>`, "waitingTable 主机列"); has(r[2], `<td class="nw">借 OWNER</td>`, "doneTable 主机列"); has(r[3], "借 OWNER 上在等的", "rankTip");
    has(r[4], `<td class="nw">借 OWNER</td>`, "ovrTable 主机列");
    has(page(O, "#/"), `${run(O, "esc(hostShort(D.hosts.filter(h => h.lease_end).sort((a, b) => a.lease_end - b.lease_end)[0]))")} · `, "KPI 的注");
  });
  t("common", "车道名只有 common.js 的 laneName(车道, 主机表)：几台主机时加主机短名、后面接清单名（laneLabel）；工作台的车道标签取快照里 projects[].lanes 的 label", () => {
    once("laneName"); once("laneLabel");
    ok(!/\blname\b/.test(ovSrc) && !/const laneName = l =>/.test(pgSrc), "旧的 lname / 单参数 laneName 还在");
    ok(!/\blaneName\((?![^)]*D\.hosts\))/.test(pgSrc.replace(/^const laneName = .*$/m, "")), "项目页有没带主机表的 laneName 调用：" + (/laneName\([^)]*\)/.exec(pgSrc.replace(/^const laneName = .*$/m, "")) || [])[0]);
    ok(run(O, 'laneName({host: "srv-b", label: "车道 1"}, D.hosts)') === "借 OWNER 车道 1");
    ok(run(O, 'laneName({host: "srv-a", label: "车道 1"}, D.hosts)') === "srv-a 车道 1");
    ok(run(O, 'laneName({host: "srv-a", label: "车道 1"}, [D.hosts[0]])') === "车道 1", "只有一台主机还加了前缀");
    ok(run(O, 'laneName({host: "没有的", label: "车道 9"}, D.hosts)') === "没有的 车道 9", "主机表里没有的按 id");
    // 车道名后面接清单名（清单文件名去掉扩展名，#47）；没有清单路径的（对不上快照的、自动发现还没读到的）只写 label
    ok(run(O, 'laneName({host: "srv-a", label: "车道 2 训练", queue: "jobs/a6000.txt"}, D.hosts)') === "srv-a 车道 2 训练 · a6000");
    ok(run(O, 'laneLabel({host: "srv-a", label: "车道 2", queue: "q.v2.txt"})') === "车道 2 · q.v2", "laneLabel 不带主机、只去最后一个扩展名");
    // 任务卡头部「推演里排不上」的提示：车道按快照的 label 加清单名写（proj-b 在 srv-a 的车道 2）
    const h = page(O, "#/"); has(h, "srv-a 车道 2 · b：推演到 7 天后还没轮到", "stuck 文字");
    has(page(O, "#/host/srv-a"), "车道 2 · b：推演到 7 天后还没轮到", "主机页只有一台：不加主机名");
    ok(run(P, "D.lanes.map(l => laneName(l, D.hosts) === (D.hosts.length > 1 ? hostShort(D.hosts.find(h => h.id === l.host) || {id: l.host}) + ' ' : '') + laneLabel(l)).every(Boolean)"));
    has(app(P), run(P, "esc(laneName(D.lanes[0], D.hosts))"), "项目页车道名");
  });
  t("common", "本机存的设置只有 common.js 的 mkStore；两页的键名不变（labmon:… 与 labmon:<标题>…），sessionStorage 与 localStorage 分开", () => {
    once("mkStore");
    for (const [src, what] of [[ovSrc, "工作台"], [pgSrc, "项目页"]]) ok(!/(localStorage|sessionStorage)\.(getItem|setItem)\(/.test(src), what + " 还直接读写 Storage");
    ok(!/\bstore\.(l?get|l?set)\b/.test(pgSrc), "项目页还有旧的 store.*");
    const a = run(O, '(() => { const s = mkStore("t:"); s.set("k", [1]); return [localStorage.getItem("t:k"), s.get("k")[0], s.get("z", 9)]; })()');
    ok(JSON.stringify(a) === '["[1]",1,9]', JSON.stringify(a));
    run(O, 'ST.set("fold", {home: true})'); ok(O.localStorage.getItem("labmon:fold") === '{"home":true}', "工作台的键名变了");
    run(P, 'LS.set("filter", "all"); SS.set("scroll", 5)');
    const key = run(P, "KEY"); ok(key === "labmon:" + PJ.title, key);
    ok(P.localStorage.getItem(key + "filter") === '"all"' && P.localStorage.getItem(key + "scroll") == null, "项目页 localStorage 的键名或分工变了");
    ok(P.sessionStorage.getItem(key + "scroll") === "5" && P.sessionStorage.getItem(key + "filter") == null, "项目页 sessionStorage 的键名或分工变了");
    ok(run(P, 'SS.get("scroll", 0)') === 5 && run(P, 'LS.get("nope", 7)') === 7);
  });

  ta("overview", "权重胶囊（#143、#280）：连点不锁按钮并 350ms 防抖合并、立即联动应得份额、不强制整页 collect、旧回包不覆盖新值、失败优雅回滚、支持内联输入自定义权重", async () => {
    const O = ovCtx(OV, RR);
    run(O, `SF = []; REQS = []; WTM = new Map(); WID = 0;
      setTimeout = (f, ms) => { if (ms === W_DEBOUNCE_MS) { const id = ++WID; WTM.set(id, f); return id; } return 0; };
      clearTimeout = id => { WTM.delete(id); };
      fetch = (u, o) => {
        const body = o?.body ? JSON.parse(o.body) : null;
        SF.push([u, body]);
        return new Promise(res => REQS.push({u, body, res}));
      };`);
    const wVal = () => run(O, `swVal(D.sched.projects.find(p => p.id === "proj-a"))`);
    const due = id => run(O, `(/\\/ (\\d+)%/.exec(shareBar(D.sched.projects.find(p => p.id === "${id}"))) || [])[1]`);
    const drain = () => new Promise(r => setImmediate(r));
    // 1) 连点 + 三次（1 -> 1.5 -> 2 -> 3）：不锁按钮、份额立即联动（3 ÷ (3+2) = 60%），防抖只保留最后一次
    run(O, `schedAct("wu", "proj-a"); schedAct("wu", "proj-a"); schedAct("wu", "proj-a")`);
    ok(wVal() === 3, "连点 3 次应立即乐观更新到 3：" + wVal());
    ok(due("proj-a") === "60" && due("proj-b") === "40", `份额未即时联动：a=${due("proj-a")}% b=${due("proj-b")}%`);
    ok(run(O, "SF.length") === 0 && run(O, "WTM.size") === 1, "防抖合并后应只剩 1 个待发定时");
    // 防抖触发：只发一次 weight=3
    run(O, `[...WTM.values()].forEach(f => f()); WTM.clear()`);
    ok(run(O, "JSON.stringify(SF)") === JSON.stringify([["sched/weight", {project: "proj-a", weight: 3}]]), "防抖后应只发最后目标值：" + run(O, "JSON.stringify(SF)"));
    // 2) 请求在途期间继续点 + 到 4：按钮不锁、乐观值立即变成 4；此时旧请求(3)失败回包绝不覆盖新值(4)
    run(O, `schedAct("wu", "proj-a")`);
    ok(wVal() === 4, "在途期间继续点击应立即升到 4：" + wVal());
    run(O, `REQS.shift().res({ok: false, json: () => Promise.resolve({error: "旧请求超时"})})`);
    await drain();
    ok(wVal() === 4 && run(O, "SMSG") === null, "旧请求失败回包覆盖了新值或提示");
    // 防抖触发发 weight=4 并成功：不触发 collectNow(true)
    run(O, `[...WTM.values()].forEach(f => f()); WTM.clear()`);
    run(O, `REQS.shift().res({ok: true, json: () => Promise.resolve({msg: "把 proj-a 的调度权重改成 4：worker 约 1 分钟内生效"})})`);
    await drain();
    ok(!run(O, "SF.some(x => x[0].startsWith('collect'))"), "写回成功后不应强制调用 collectNow(true)");
    ok(wVal() === 4 && /改成 4/.test(run(O, "SMSG")), "成功回执异常：" + run(O, "SMSG"));
    // 3) 再点 + 到 5 但后端失败：优雅回滚到上一次已确认权重 4，份额同步回滚
    run(O, `schedAct("wu", "proj-a"); [...WTM.values()].forEach(f => f()); WTM.clear()`);
    run(O, `REQS.shift().res({ok: false, json: () => Promise.resolve({error: "写不了"})})`);
    await drain();
    ok(wVal() === 4 && /改权重没成：写不了/.test(run(O, "SMSG")), "失败未回滚到上一次确认值 4：" + wVal() + " / " + run(O, "SMSG"));
    ok(due("proj-a") === "67", "回滚后应得份额应恢复 4 ÷ 6 ≈ 67%：" + due("proj-a"));
    // 4) 快照同步到 4 后 swCur 自动清理 SWB
    run(O, `D.sched.projects.find(p => p.id === "proj-a").w = 4`);
    ok(wVal() === 4 && !run(O, 'SWB.has("proj-a")'), "快照确认后应自动收掉 SWB");
    // 5) 内联输入自定义权重：点击数值渲染输入框、Esc 取消、非法值拦截、合法值生效
    run(O, `schedAct("we", "proj-a")`);
    has(run(O, `schedW(D.sched.projects.find(p => p.id === "proj-a"))`), 'data-win="proj-a"', "点击权重数值应出现内联输入框");
    run(O, `schedWCancel()`);
    ok(run(O, "WED") === null && wVal() === 4, "Esc 取消应退出编辑且不改值");
    run(O, `schedAct("we", "proj-a"); schedWCommit("proj-a", "0")`);
    ok(wVal() === 4 && /0 到 1000/.test(run(O, "SMSG")), "非法权重 0 应拦截并提示");
    run(O, `schedAct("we", "proj-a"); schedWCommit("proj-a", "×2.5")`);
    ok(wVal() === 2.5, "内联输入 2.5 应立即乐观生效：" + wVal());
    run(O, `[...WTM.values()].forEach(f => f()); WTM.clear()`);
    ok(run(O, "SF.at(-1)[1].weight") === 2.5, "内联输入防抖后应提交 2.5");
  });

  t("overview", "写请求经 postJSON：带 JSON 类型与 JSON 请求体，看板只认 application/json 的 POST（#158）；原来没带类型的立即采集（两页）、续租预备、探测也经它", () => {
    const O2 = ovCtx(OV, RR), P2 = mkCtx(pgSrc, PJ, {filename: "page.js"});
    const spy = `SF = []; fetch = (u, o) => { SF.push([u, o.method, o.headers?.["Content-Type"], o.body]); return new Promise(() => {}); };`;
    run(O2, spy + `collectNow(); collectNow(true); renewAct("reserve", "srv-a"); probeNow("srv-a")`);
    run(P2, spy + `collectNow()`);
    const got = C => run(C, "JSON.stringify(SF)");
    ok(got(O2) === JSON.stringify([["collect", "POST", "application/json", "{}"], ["collect?fresh=1", "POST", "application/json", "{}"],
      ["renew/srv-a/reserve", "POST", "application/json", "{}"], ["fleet/probe/srv-a", "POST", "application/json", "{}"]]), "工作台：" + got(O2));
    ok(got(P2) === JSON.stringify([["collect", "POST", "application/json", "{}"]]), "项目页：" + got(P2));
  });

  // 看板服务重启的那几秒（#177）：fetch 抛 TypeError（Safari「Load failed」）。页面上不露原始报错，说人话；
  // 定时取数只在顶栏标连不上、提早再试，连上自动恢复；立即采集与读数据自动重试；会改状态的写请求只发一次、提示再点
  const NETFAIL = `fetch = (u, o) => { SF.push(u); return Promise.reject(new TypeError("Load failed")); }`;
  const NETTIMERS = `T = []; setTimeout = (f, ms) => { T.push(ms); if (ms < 15000 && !NOT) Promise.resolve().then(f); return 0; }; NOT = false;`;
  ta("overview", "立即探测读响应体时断开，提示等待页面刷新；收到响应后不重发", async () => {
    const O = ovCtx(OV, RR);
    run(O, `N = 0; ${NETTIMERS}
      fetch = () => {
        if (++N === 1) return Promise.reject(new TypeError("Load failed"));
        return Promise.resolve({ok: true, json: async () => D.fleet});
      };`);
    await run(O, 'probeNow("srv-a")');
    ok(run(O, 'N === 2 && !PERR["srv-a"] && !PROBING'), "收响应前断开后没有自动恢复");
    run(O, `N = 0; R = 0; fetch = u => {
      if (u === "overview.json") { R++; return Promise.resolve({ok: true, json: async () => D}); }
      N++; return Promise.resolve({ok: true, json: async () => { throw new TypeError("Load failed"); }});
    };`);
    await run(O, 'probeNow("srv-a")');
    ok(run(O, 'N === 1 && R === 1 && PERR["srv-a"] === "探测失败：" + netText("write")'), "读响应体断开后没有刷新概览，重发了探测或露出原始错误");
    run(O, `N = 0; fetch = () => { N++; return Promise.resolve({ok: false, status: 409, json: async () => ({error: "回到内网再操作"})}); };`);
    await run(O, 'probeNow("srv-a")');
    ok(run(O, 'N === 1 && PERR["srv-a"] === "探测失败：回到内网再操作"'), "HTTP 拒绝应直接显示服务端原因");
  });
  ta("overview", "看板服务连不上（#177）：顶栏一句人话、提早重试、连上恢复；立即采集与读数自动重试；会改状态的写请求不重发", async () => {
    const O = ovCtx(OV, RR);
    run(O, `SF = []; NOT = true; ${NETTIMERS.replace("NOT = false;", "")} ${NETFAIL}`);
    await run(O, "poll()");
    const off = run(O, "OFFLINE");
    ok(off === run(O, 'netText("poll")') && !/Load failed/.test(off), "定时取数连不上：" + off);
    run(O, "render(true)"); const top = el(O, "top").innerHTML;
    has(top, run(O, 'netText("poll")'), "顶栏"); ok(!/Load failed/.test(top), "顶栏露了浏览器的原始报错");
    ok(run(O, "T.some(ms => ms < 15000)"), "连不上时没有提早再取：" + run(O, "JSON.stringify(T)"));
    run(O, `fetch = u => { SF.push(u); return Promise.resolve({ok: true, json: () => Promise.resolve(JSON.parse(JSON.stringify(D)))}); }`);
    await run(O, "poll()"); ok(run(O, "OFFLINE") === null, "连上了还标着连不上");
    // 立即采集：连不上两次后连上，自动重试到成
    run(O, `SF = []; NOT = false; N = 0; fetch = u => { SF.push(u); return ++N <= 2 ? Promise.reject(new TypeError("Load failed")) : Promise.resolve({ok: true, json: () => Promise.resolve(JSON.parse(JSON.stringify(D)))}); }`);
    await run(O, "collectNow()");
    ok(run(O, "SF.filter(u => u === 'collect').length") === 3 && run(O, "OFFLINE") === null && !run(O, "BUSY"), "立即采集没自动重试到成：" + run(O, "JSON.stringify([SF, OFFLINE])"));
    // 一直连不上：重试完说一句，不露原始报错
    run(O, `SF = []; ${NETFAIL}`); await run(O, "collectNow()");
    ok(run(O, "SF.length") === run(O, "NET_WAIT.length") + 1, "立即采集重试次数：" + run(O, "SF.length"));
    ok(run(O, "OFFLINE") === "立即采集失败：" + run(O, 'netText("gave")'), "重试完的说法：" + run(O, "OFFLINE"));
    // 读数据（记录）：连不上一次后连上
    run(O, `SF = []; N = 0; fetch = u => { SF.push(u); return ++N <= 1 ? Promise.reject(new TypeError("Load failed")) : Promise.resolve({ok: true, json: () => Promise.resolve({rows: [], more: false})}); }`);
    await run(O, `loadRecs("host=srv-a")`); ok(run(O, "SF.length") === 2 && !run(O, 'RECS["host=srv-a"].err'), "读记录没自动重试：" + run(O, "JSON.stringify(RECS)"));
    // 会改状态的写请求：只发一次，说法是 netText("write")
    const W = run(O, 'netText("write")');
    run(O, `SF = []; POP = null; ${NETFAIL}`);
    await run(O, `schedAct("wu", "proj-a")`);
    await new Promise(r => setImmediate(r));
    ok(run(O, "SF.filter(u => u.startsWith('sched/')).length") === 1, "改权重连不上时重发了：" + run(O, "JSON.stringify(SF)"));
    ok(run(O, "SMSG") === "改权重没成：" + W, "改权重的提示：" + run(O, "SMSG"));
    await run(O, `renewAct("reserve", "srv-a")`);
    ok(run(O, "SF.filter(u => u.startsWith('renew/')).length") === 1, "预备续租连不上时重发了");
    ok(run(O, 'RERR["srv-a"]') === W, "预备续租的提示：" + run(O, 'RERR["srv-a"]'));
    let err = null; try { await run(O, `regPost("rm", {items: []})`); } catch (e) { err = e; }
    ok(err && err.message === W && run(O, "SF.filter(u => u.startsWith('reg/')).length") === 1, "移除登记连不上时重发了或说法不对");
    err = null; try { await run(O, `fleetPost("renew", {})`); } catch (e) { err = e; }
    ok(err && err.message === W && run(O, "SF.filter(u => u.startsWith('fleet/op/')).length") === 1, "平台操作连不上时重发了或说法不对");
  });
  ta("project", "项目页：看板服务连不上（#177）时顶栏一句人话、提早重试、连上恢复；立即采集自动重试", async () => {
    const P = mkCtx(pgSrc, PJ, {filename: "page.js"});
    run(P, `SF = []; NOT = true; ${NETTIMERS.replace("NOT = false;", "")} ${NETFAIL}`);
    await run(P, "poll()");
    ok(run(P, "OFFLINE") === run(P, 'netText("poll")'), "项目页定时取数连不上：" + run(P, "OFFLINE"));
    run(P, "render()"); const app = P.document.getElementById("app").innerHTML;
    has(app, run(P, 'netText("poll")'), "项目页顶栏"); ok(!/Load failed/.test(app), "项目页露了浏览器的原始报错");
    ok(run(P, "T.some(ms => ms < 15000)"), "项目页连不上时没有提早再取");
    run(P, `SF = []; NOT = false; N = 0; fetch = u => { SF.push(u); return ++N <= 2 ? Promise.reject(new TypeError("Load failed"))
      : Promise.resolve({ok: true, json: () => Promise.resolve(u === "collect" ? JSON.parse(JSON.stringify(D)) : {})}); }`);
    await run(P, "collectNow()");
    ok(run(P, "SF.filter(u => u === 'collect').length") === 3 && run(P, "OFFLINE") === null, "项目页立即采集没自动重试到成：" + run(P, "JSON.stringify([SF, OFFLINE])"));
  });
  ta("project", "项目页打开时 events.json 连不上（#177，Codex 审查 #179）：不等重试，先用页面里的快照画出来；取不到的事件交给下一轮定时取数补", async () => {
    const P = mkCtx(pgSrc, PJ, {filename: "page.js"});      // 桩里的 setTimeout 不触发：要是等重试，loadEvents 永远不回来
    run(P, `SF = []; EV_PROM = null; EV_INFLIGHT = 0; ${NETFAIL}; DONE = false; loadEvents().then(() => { DONE = true; })`);
    for (let i = 0; i < 20; i++) await Promise.resolve();
    ok(run(P, "DONE"), "events.json 连不上时 loadEvents 在等重试，首次渲染被挡住");
    run(P, `SF = []; EVJ = ${JSON.stringify(JSON.stringify(EVN))}; fetch = u => { SF.push(u); return Promise.resolve({ok: true, json: () => Promise.resolve(u.startsWith("events") ? JSON.parse(EVJ) : JSON.parse(JSON.stringify(D)))}); }`);
    await run(P, "poll()");
    await run(P, "EV_PROM");
    ok(run(P, "SF.some(u => u.startsWith('events.json?days='))") && run(P, "EVOK"), "快照没变时下一轮没补取事件：" + run(P, "JSON.stringify(SF)"));
  });

  t("common", "etagFetch / etagClear / visPoll 只在 common.js 定义一次（#460）", () => {
    for (const fn of ["etagFetch", "etagClear", "visPoll"]) once(fn);
  });

  ta("overview", "工作台 ETag/304 跳过解析与重绘、collectNow 清 ETag、visibilitychange 后台暂停与切回前台补拉（#460）", async () => {
    const O = ovCtx(OV, RR);
    run(O, `
      CALLS = []; RENDERS = 0;
      const _render0 = render;
      render = how => { RENDERS++; return _render0(how); };
      fetch = (u, o) => {
        CALLS.push([u, o?.headers?.["If-None-Match"] || null]);
        if (CALLS.length === 1) {
          return Promise.resolve({
            ok: true, status: 200,
            headers: {get: k => k.toLowerCase() === "etag" ? '"ov-v1"' : null},
            json: async () => ({...JSON.parse(JSON.stringify(D)), generated: D.generated + 10}),
          });
        }
        return Promise.resolve({
          ok: false, status: 304,
          headers: {get: k => k.toLowerCase() === "etag" ? '"ov-v1"' : null},
          json: async () => { throw new Error("304 不应调用 json()"); },
        });
      };
    `);
    await run(O, "poll()");
    ok(run(O, "RENDERS") === 1 && run(O, 'ETAGS["overview.json"]') === '"ov-v1"', "首次 200 应记录 ETag 并重画");
    await run(O, "poll()");
    ok(run(O, "RENDERS") === 1, "304 不应触发重绘：" + run(O, "RENDERS"));
    ok(run(O, "CALLS[1][1]") === '"ov-v1"', "第二次轮询应带 If-None-Match：" + run(O, "JSON.stringify(CALLS)"));
    // 离线后收到 304 应清除 OFFLINE 并重画一次
    run(O, 'OFFLINE = "暂时连不上"');
    await run(O, "poll()");
    ok(run(O, "OFFLINE") === null && run(O, "RENDERS") === 2, "离线恢复收到 304 应清除离线状态并重画");
    // visibilitychange 后台暂停与切回前台立即补拉（带当前 ETag）
    run(O, `
      IVS = new Map(); NID = 0; CLEARED = [];
      setInterval = (fn, ms) => { const id = ++NID; IVS.set(id, {fn, ms}); return id; };
      clearInterval = id => { CLEARED.push(id); IVS.delete(id); };
      CALLS = [];
      document.hidden = true;
    `);
    fire(O, "visibilitychange", O.document);
    ok(run(O, "IVS.size") === 0, "切后台不应存在活跃轮询定时器");
    run(O, "document.hidden = false");
    fire(O, "visibilitychange", O.document);
    await new Promise(r => setImmediate(r));
    ok(run(O, "CALLS.length") === 1 && run(O, "CALLS[0][0]") === "overview.json" && run(O, "CALLS[0][1]") === '"ov-v1"',
      "切回前台应立即带 If-None-Match 补拉一次：" + run(O, "JSON.stringify(CALLS)"));
    ok(run(O, "IVS.size") === 1 && [...O.IVS.values()][0].ms === 15000, "切回前台应恢复 15s 定时器");
    run(O, "document.hidden = true");
    fire(O, "visibilitychange", O.document);
    ok(run(O, "IVS.size") === 0 && run(O, "CLEARED.length") >= 1, "再次切后台应暂停轮询定时器");
    // 手动立即采集成功后清除旧 ETag
    run(O, `fetch = (u, o) => {
      CALLS.push([u, o?.headers?.["If-None-Match"] || null]);
      return Promise.resolve({ok: true, status: 200, headers: {get: () => null}, json: async () => JSON.parse(JSON.stringify(D))});
    }`);
    await run(O, "collectNow()");
    ok(!run(O, 'ETAGS["overview.json"]'), "collectNow 成功后应清除旧 ETag");
    // 响应体读取/解析失败时不得提前写入 ETag（Codex P2）
    run(O, `
      ETAGS["overview.json"] = '"ov-old"';
      fetch = () => Promise.resolve({
        ok: true, status: 200,
        headers: {get: k => k.toLowerCase() === "etag" ? '"ov-broken"' : null},
        json: async () => { throw new TypeError("Load failed"); },
      });
    `);
    await run(O, "poll()");
    ok(run(O, 'ETAGS["overview.json"]') === '"ov-old"', "响应体读取失败不应写入新 ETag：" + run(O, 'ETAGS["overview.json"]'));
    // 后台状态下在途请求断连失败时不得重新安排 pollNet 重试定时器（Codex P2）
    run(O, `
      RETRY_T = [];
      setTimeout = (fn, ms) => { RETRY_T.push(ms); return 1; };
      document.hidden = true;
      fetch = () => Promise.reject(new TypeError("Load failed"));
    `);
    await run(O, "poll()");
    ok(run(O, "RETRY_T.length") === 0, "隐藏页断连失败不应启动重试定时器：" + run(O, "JSON.stringify(RETRY_T)"));
  });

  ta("project", "项目页 ETag/304 跳过解析与重绘、visibilitychange 后台暂停与切回前台补拉（#460）", async () => {
    const P = mkCtx(pgSrc, PJ, {filename: "page.js"});
    run(P, `
      CALLS = []; REDRAWS = 0; EVOK = true; lastDraw = Date.now();
      const _rd0 = redraw;
      redraw = () => { REDRAWS++; return _rd0(); };
      fetch = (u, o) => {
        CALLS.push([u, o?.headers?.["If-None-Match"] || null]);
        if (CALLS.length === 1) {
          return Promise.resolve({
            ok: true, status: 200,
            headers: {get: k => k.toLowerCase() === "etag" ? '"pg-v1"' : null},
            json: async () => ({...JSON.parse(JSON.stringify(D)), generated: D.generated + 5}),
          });
        }
        return Promise.resolve({
          ok: false, status: 304,
          headers: {get: k => k.toLowerCase() === "etag" ? '"pg-v1"' : null},
          json: async () => { throw new Error("304 不应调用 json()"); },
        });
      };
    `);
    await run(P, "poll()");
    ok(run(P, "REDRAWS") === 1 && run(P, 'ETAGS["snapshot.json"]') === '"pg-v1"', "项目页首次 200 应记录 ETag 并重画");
    await run(P, "poll()");
    ok(run(P, "REDRAWS") === 1 && run(P, 'CALLS.at(-1)[1]') === '"pg-v1"', "项目页 304 应带 If-None-Match 并跳过重画");
    run(P, `
      IVS = new Map(); NID = 0; CALLS = [];
      setInterval = (fn, ms) => { const id = ++NID; IVS.set(id, {fn, ms}); return id; };
      clearInterval = id => { IVS.delete(id); };
      document.hidden = true;
    `);
    fire(P, "visibilitychange", P.document);
    ok(run(P, "IVS.size") === 0, "项目页切后台应暂停轮询");
    run(P, "document.hidden = false");
    fire(P, "visibilitychange", P.document);
    await new Promise(r => setImmediate(r));
    ok(run(P, "CALLS.length") >= 1 && run(P, "CALLS[0][0]") === "snapshot.json" && run(P, "CALLS[0][1]") === '"pg-v1"',
      "项目页切回前台应立即带 If-None-Match 补拉：" + run(P, "JSON.stringify(CALLS)"));
    ok(run(P, "IVS.size") === 1, "项目页切回前台应恢复轮询");
    run(P, "document.hidden = true");
    fire(P, "visibilitychange", P.document);
    ok(run(P, "IVS.size") === 0, "项目页再次切后台应暂停轮询");
  });

  ta("project", "#519 隐藏项目 iframe 暂停 15s 轮询、切回超 15s 立即补拉、poll/collectNow 异步刷新 events 不阻塞 UI", async () => {
    const P = mkCtx(pgSrc, PJ, {filename: "page.js"});
    run(P, `
      IVS = new Map(); NID = 0; CALLS = []; REDRAWS = 0; EVOK = true;
      setInterval = (fn, ms) => { const id = ++NID; IVS.set(id, {fn, ms}); return id; };
      clearInterval = id => { IVS.delete(id); };
      const _rd0 = redraw; redraw = () => { REDRAWS++; return _rd0(); };
      let evResolve;
      globalThis._evPending = new Promise(r => { evResolve = r; });
      globalThis._evResolve = evResolve;
      fetch = (u, o) => {
        CALLS.push(u);
        if (u.startsWith("events.json")) return globalThis._evPending;
        if (u === "collect") return Promise.resolve({ok: true, status: 200, json: async () => ({...JSON.parse(JSON.stringify(D)), generated: D.generated + 20})});
        return Promise.resolve({ok: true, status: 200, headers: {get: () => null}, json: async () => ({...JSON.parse(JSON.stringify(D)), generated: D.generated + 10})});
      };
      POLL_CTL = visPoll(poll, 15000, frameVisible);
    `);
    ok(run(P, "IVS.size") === 1, "可见 iframe 应开启轮询");
    run(P, "window.setActive(false)");
    ok(run(P, "IVS.size") === 0, "隐藏 iframe 应暂停 15s 轮询");
    await run(P, "poll()");
    ok(run(P, "CALLS.length") === 0, "隐藏态直接调 poll() 不应发请求");
    run(P, "lastPollOk = Date.now() - 20000; window.setActive(true)");
    await new Promise(r => setImmediate(r));
    ok(run(P, "IVS.size") === 1 && run(P, "CALLS.includes('snapshot.json')") && run(P, "REDRAWS >= 1"),
      "切回可见且超 15s 应立即补拉并完成 redraw（不死等挂起的 events.json）");
    // collectNow 拿到新快照后立即解除 BUSY，不死等 events.json
    await run(P, "collectNow()");
    ok(run(P, "BUSY === false"), "collectNow 收到快照后应立即解除 BUSY，不等待 events.json");
  });

  ta("overview", "#519 折叠记录卡不偷跑 /records.json、记录页 etagFetch 304 跳过重绘与顶栏/侧栏 diff 防回流", async () => {
    const reqs = [];
    const O = mkCtx(ovSrc, OV, {
      hash: "#/", filename: "overview.js",
      fetch: (u, o) => {
        reqs.push([u, o?.headers?.["If-None-Match"] || null]);
        if (u.startsWith("records.json")) {
          if (o?.headers?.["If-None-Match"] === '"log-v1"') {
            return Promise.resolve({ok: false, status: 304, headers: {get: () => '"log-v1"'}, json: async () => { throw new Error("304"); }});
          }
          return Promise.resolve({ok: true, status: 200, headers: {get: k => k.toLowerCase() === "etag" ? '"log-v1"' : null},
            json: async () => ({rows: RR.rows || [], more: false, cats: RR.cats || {}})});
        }
        return new Promise(() => {});
      },
    });
    ok(!reqs.some(([u]) => u.startsWith("records.json")), "首页记录卡默认折叠时不应发 /records.json：" + JSON.stringify(reqs));
    // 切到记录页：首次拉取带 cats=1，定时刷新（mode="new"）60s 内不带 cats=1，超 60s 定期刷新 cats=1；换筛选 A→B→A 清除旧 ETag 不因 304 错留 B 的数据
    run(O, 'location.hash = "#/log"; render(true)');
    await new Promise(r => setImmediate(r));
    const firstLog = reqs.find(([u]) => u.startsWith("records.json"));
    ok(firstLog && firstLog[0].includes("cats=1"), "首次进记录页应带 cats=1：" + JSON.stringify(firstLog));
    run(O, 'D.generated += 15; render(false)');
    await new Promise(r => setImmediate(r));
    const nextLog = reqs.filter(([u]) => u.startsWith("records.json")).at(-1);
    ok(nextLog && !nextLog[0].includes("cats=1"), "记录页 60s 内定时增量刷新不应重复带 cats=1：" + JSON.stringify(nextLog));
    run(O, 'LOG.catsAt -= LOG_CATS_TTL_MS + 1000; D.generated += 15; render(false)');
    await new Promise(r => setImmediate(r));
    const catsRefresh = reqs.filter(([u]) => u.startsWith("records.json")).at(-1);
    ok(catsRefresh && catsRefresh[0].includes("cats=1"), "超过 60s 后定时刷新应限频补刷 cats=1：" + JSON.stringify(catsRefresh));
    run(O, 'location.hash = "#/log?cat=op"; render(true)');
    await new Promise(r => setImmediate(r));
    run(O, 'location.hash = "#/log"; render(true)');
    await new Promise(r => setImmediate(r));
    const backA = reqs.filter(([u]) => u.startsWith("records.json")).at(-1);
    ok(backA && backA[1] === null, "A→B→A 切回原筛选应清除旧 ETag 重新拉取，避免 304 误显 B 的记录：" + JSON.stringify(backA));
    // 重复渲染同一路由时不重复读取 #top.offsetHeight
    let reads = 0;
    const topEl = el(O, "top");
    Object.defineProperty(topEl, "offsetHeight", {get() { reads++; return 48; }, configurable: true});
    run(O, "render(false); render(false);");
    ok(reads === 0, "顶栏内容未变化时不应重复读 offsetHeight 触发强制回流：" + reads);
  });

  ta("common", "#559/#823 前端版本指纹自动刷新：绕缓存导航、防重绘吞点击、防死循环与 pageshow bfcache 核对", async () => {
    const mkResp = (status, ver, body = {}) => ({
      ok: status >= 200 && status < 300,
      status,
      headers: {get: k => k.toLowerCase() === "x-labmon-ui-version" ? ver : null},
      json: async () => body,
    });
    const hookNav = C => {
      const rec = {replaces: [], reloads: 0};
      C.location.replace = u => { rec.replaces.push(u); C.location.href = u; };
      C.location.reload = () => { rec.reloads++; };
      return rec;
    };

    // 1. 页面空闲时，304 响应头版本变化立即经 location.replace 带 _ui=<target> 绕缓存刷新（保留 query 与 hash），并写入 sessionStorage 防循环标记
    let ver = "111111111111";
    const O = mkCtx(ovSrc, OV, {
      hash: "#/host/srv-a", search: "?foo=1", filename: "overview.js",
      fetch: () => Promise.resolve(mkResp(304, ver)),
    });
    const n1 = hookNav(O);
    await run(O, 'etagFetch("overview.json")');
    ok(n1.replaces.length === 0 && n1.reloads === 0 && run(O, "UI_VER") === "111111111111", "首次响应建立版本基准，不误刷");
    ver = "222222222222";
    await run(O, 'etagFetch("overview.json")');
    ok(n1.replaces.length === 1, "页面空闲且 304 响应头版本变化应立即触发绕缓存刷新：" + JSON.stringify(n1));
    const u1 = new URL(n1.replaces[0]);
    ok(u1.searchParams.get("_ui") === "222222222222" && u1.searchParams.get("foo") === "1" && u1.hash === "#/host/srv-a",
      "自动刷新 URL 应带 _ui=<target> 并保留原 query 与 hash：" + n1.replaces[0]);
    ok(run(O, "uiReloadStored()") === "222222222222", "自动刷新前应写入 sessionStorage 目标版本");

    // 2. sessionStorage 防死循环：刷新回来仍是旧版且目标版本相同，不再自动刷新，显示手动提示条；重复调用 uiReloadBar 不重建按钮 DOM；点「立即刷新」强制带时间戳绕缓存刷新并清标记
    const O2 = mkCtx(ovSrc, OV, {
      hash: "#/hosts/scm", filename: "overview.js",
      fetch: () => Promise.resolve(mkResp(200, ver, OV)),
    });
    const n2 = hookNav(O2);
    run(O2, 'UI_VER = "111111111111"; uiReloadStore("222222222222");');
    await run(O2, 'api("overview.json")');
    ok(n2.replaces.length === 0 && n2.reloads === 0, "命中同目标防循环标记不得再次自动刷新");
    const bar2 = run(O2, "UI_BAR");
    ok(bar2 && !bar2.hidden && bar2.innerHTML.includes("立即刷新"), "熔断后应展示温和提示条与立即刷新按钮");
    // 模拟轮询再次到达：不应重设 innerHTML 销毁正在按下的按钮
    let htmlWrites = 0;
    const html0 = bar2.innerHTML;
    Object.defineProperty(bar2, "innerHTML", {get: () => html0, set: () => { htmlWrites++; }, configurable: true});
    run(O2, "uiReloadBar()");
    ok(htmlWrites === 0, "提示条文案未变时不得覆写 UI_BAR.innerHTML 导致按钮被销毁：" + htmlWrites);
    // 直接触发 UI_BAR 自身 click 监听，验证不冒泡且携带 _ui=<target>-<ts> 绕缓存
    let stopped = false;
    const btnTarget = {closest: s => s === "[data-ui-reload]" ? {} : null};
    for (const fn of bar2.on.click || []) fn({target: btnTarget, preventDefault() {}, stopPropagation() { stopped = true; }});
    ok(stopped === true, "点击立即刷新应 stopPropagation 避免触发全局无关点击处理");
    ok(n2.replaces.length === 1 && run(O2, "uiReloadStored()") === null, "点击立即刷新应清防循环标记并执行绕缓存刷新");
    const u2 = new URL(n2.replaces[0]);
    ok(/^222222222222-[0-9a-z]+$/.test(u2.searchParams.get("_ui") || "") && u2.hash === "#/hosts/scm",
      "手动刷新 URL 应带 _ui=<target>-<ts> 并保留 hash：" + n2.replaces[0]);
    // 连续重复点击应防重入
    fire(O2, "click", btnTarget);
    ok(n2.replaces.length === 1, "刷新进行中再次点击不应重复触发导航");

    // 2b. 页面初始化时自动清理地址栏中的 _ui 参数，保留其它 query 与 hash；无 location.replace 时降级回 location.reload
    const OC = mkCtx(ovSrc, OV, {
      hash: "#/pool", search: "?_ui=222222222222-xyz&tab=1", filename: "overview.js",
    });
    ok(OC.location.search === "?tab=1" && OC.location.hash === "#/pool",
      "初始化应清理 _ui 参数并保留其余 query 与 hash：" + OC.location.href);
    const OFB = mkCtx(ovSrc, OV, {
      hash: "#/", filename: "overview.js",
      fetch: () => Promise.resolve(mkResp(304, "888888888888")),
    });
    let fbReloads = 0;
    OFB.location.replace = null;
    OFB.location.reload = () => { fbReloads++; };
    run(OFB, 'UI_VER = "111111111111";');
    await run(OFB, 'etagFetch("overview.json")');
    ok(fbReloads === 1, "无 location.replace 时应降级调用 location.reload()");

    // 3. 用户正在操作（打开弹窗 / 抽屉 / 焦点在 INPUT/TEXTAREA/SELECT/contentEditable）时不打断，展示提示条；结束操作后自动刷新
    let timers = [];
    const O3 = mkCtx(ovSrc, OV, {
      hash: "#/", filename: "overview.js",
      fetch: () => Promise.resolve(mkResp(304, "333333333333")),
    });
    const n3 = hookNav(O3);
    O3.setTimeout = (fn) => { timers.push(fn); return timers.length; };
    run(O3, 'UI_VER = "111111111111"; POP = {k: "test", id: "h1"};');
    await run(O3, 'etagFetch("overview.json")');
    ok(n3.replaces.length === 0 && n3.reloads === 0, "弹窗打开时不得打断刷新");
    const bar3 = run(O3, "UI_BAR");
    ok(bar3 && !bar3.hidden && bar3.innerHTML.includes("关闭弹窗或结束编辑后将自动刷新"), "操作中应显示顶部温和提示条");
    // 关闭弹窗但焦点仍在 INPUT 上：仍不刷新
    O3.document.activeElement = {tagName: "INPUT", isContentEditable: false, closest: () => null};
    run(O3, "POP = null;");
    ok(run(O3, "uiReloadBusy()") === true && run(O3, "uiReloadTry()") === false && n3.replaces.length === 0, "焦点在 INPUT 上不得自动刷新");
    // 同样覆盖 TEXTAREA、SELECT 与 contentEditable
    for (const ae of [
      {tagName: "TEXTAREA", isContentEditable: false, closest: () => null},
      {tagName: "SELECT", isContentEditable: false, closest: () => null},
      {tagName: "DIV", isContentEditable: true, closest: () => null},
    ]) {
      O3.document.activeElement = ae;
      ok(run(O3, "uiReloadBusy()") === true, `${ae.tagName}/contentEditable 聚焦时应判忙`);
    }
    // 失焦后触发 focusout 调度，应自动刷新
    O3.document.activeElement = O3.document.body;
    timers = [];
    fire(O3, "focusout", O3.document.body);
    ok(timers.length >= 1, "失焦应触发延后刷新检查");
    for (const fn of timers) fn();
    ok(n3.replaces.length === 1, "弹窗关闭且失焦后应自动执行绕缓存刷新");

    // 4. 嵌在工作台 iframe 里的项目页发现新版本时，交给 window.top.uiVerSeen 统一处理
    let topSeen = null;
    const PE = mkCtx(pgSrc, PJ, {
      path: "/p/proj-a/", filename: "page.js", embed: true,
      fetch: () => Promise.resolve(mkResp(304, "444444444444")),
    });
    PE.top.uiVerSeen = v => { topSeen = v; return true; };
    run(PE, 'UI_VER = "111111111111";');
    await run(PE, 'etagFetch("snapshot.json")');
    ok(topSeen === "444444444444", "嵌入工作台的项目页应把新版本上报给 window.top.uiVerSeen：" + topSeen);

    // 5. pageshow (event.persisted=true) bfcache 恢复触发轻量 HEAD api/me 核对版本
    const probeUrls = [];
    const PP = mkCtx(pgSrc, PJ, {
      path: "/p/proj-a/", filename: "page.js",
      fetch: (u, o) => { probeUrls.push([u, o?.method]); return Promise.resolve(mkResp(200, "555555555555")); },
    });
    const np = hookNav(PP);
    run(PP, 'UI_VER = "111111111111";');
    probeUrls.length = 0;
    for (const fn of PP.winOn.pageshow || []) fn({persisted: false});
    ok(probeUrls.length === 0, "非 bfcache pageshow 不应发额外探测");
    for (const fn of PP.winOn.pageshow || []) fn({persisted: true});
    await new Promise(r => setImmediate(r));
    ok(probeUrls.length === 1 && probeUrls[0][0] === "../../api/me" && probeUrls[0][1] === "HEAD",
      "项目页 bfcache 恢复应发 HEAD ../../api/me：" + JSON.stringify(probeUrls));
    ok(np.replaces.length === 1, "bfcache 恢复探测到新版本后应自动刷新");

    // 6. 离线 file:// 打开时不激活版本检测与刷新
    const OF = mkCtx(ovSrc, OV, {protocol: "file:", filename: "overview.js"});
    const nof = hookNav(OF);
    ok(run(OF, 'uiVerSeen("666666666666")') === false && nof.replaces.length === 0 && nof.reloads === 0, "file:// 离线打开不应触发自动刷新");

    // 7. 待提交防抖写入（SWB）与在途写请求（UI_WRITES）阻塞刷新；结束后自动触发刷新；收到同版本时清除待刷新与提示条
    let timers7 = [], resolvePost = null;
    const O7 = mkCtx(ovSrc, OV, {
      hash: "#/", filename: "overview.js",
      fetch: (u, o) => {
        if (o?.method === "POST") return new Promise(res => { resolvePost = () => res(mkResp(200, "777777777777", {ok: true})); });
        return Promise.resolve(mkResp(304, "777777777777"));
      },
    });
    const n7 = hookNav(O7);
    O7.setTimeout = (fn) => { timers7.push(fn); return timers7.length; };
    run(O7, 'UI_VER = "111111111111"; SWB.set("proj-a", {w: 2, base: 1, timer: 99, seq: 1, post: false, t: Date.now()});');
    await run(O7, 'etagFetch("overview.json")');
    ok(n7.replaces.length === 0 && run(O7, "uiReloadBusy()") === true && run(O7, "UI_PENDING") === "777777777777",
      "SWB 有待提交防抖写入时不得刷新");
    // 收到与当前 UI_VER 一致的版本时应清除待刷新状态并隐藏提示条
    run(O7, 'uiVerSeen("111111111111")');
    ok(run(O7, "UI_PENDING") === null && run(O7, "UI_BAR?.hidden") === true,
      "收到与当前 UI_VER 一致的版本应清除待刷新状态与提示条");
    // 在途 POST 写请求阻塞自动刷新，写请求结束后触发延后刷新检查
    run(O7, "SWB.clear();");
    const postP = run(O7, 'postJSON("sched/weight", {project: "proj-a", weight: 2})');
    ok(run(O7, "UI_WRITES") === 1 && run(O7, "uiReloadBusy()") === true, "在途写请求期间 UI_WRITES 应判忙");
    run(O7, 'uiVerSeen("777777777777")');
    ok(n7.replaces.length === 0 && run(O7, "UI_PENDING") === "777777777777", "在途写请求期间不得打断刷新");
    timers7 = [];
    resolvePost();
    await postP;
    ok(run(O7, "UI_WRITES") === 0 && timers7.length >= 1, "写请求完成后应归零并调度延后刷新检查");
    for (const fn of timers7) fn();
    ok(n7.replaces.length === 1, "写请求完成后空闲应自动执行绕缓存刷新");
  });

  t("common", "hostCaps(h) 为唯一前端能力读取入口且 11 类全档案快照契约完整可渲染（#690 U2 + S5 + C4）", () => {
    once("DEFAULT_HOST_CAPS");
    once("hostCaps");
    const OVP = J("overview_profiles.json");
    ok(Array.isArray(OVP.hosts) && OVP.hosts.length === 11, `全档案快照应含 11 台主机，实际 ${OVP.hosts?.length}`);
    const KEYS = ["source", "link", "ops", "runner", "home", "disk_scan", "claim", "lifetime", "deadline", "billing", "platform_ops", "tenancy", "keepalive", "pool"];
    const C = ovCtx(OVP, RR, "#/");
    // 缺省/空值安全回退到冻结默认能力对象
    ok(run(C, 'Object.isFrozen(DEFAULT_HOST_CAPS) && hostCaps(null) === DEFAULT_HOST_CAPS && hostCaps(undefined) === DEFAULT_HOST_CAPS && hostCaps({}) === DEFAULT_HOST_CAPS && hostCaps({caps: null}) === DEFAULT_HOST_CAPS'),
      "hostCaps 缺省回退异常");
    for (const h of OVP.hosts) {
      ok(h.caps && typeof h.caps === "object", `${h.id} 缺少 caps`);
      for (const k of KEYS) ok(k in h.caps, `${h.id}.caps 缺少键 ${k}`);
      ok(Array.isArray(h.caps.ops) && Array.isArray(h.caps.home) && h.caps.home.length === 2, `${h.id}.caps 结构非法`);
      ok(Array.isArray(h.tags) && h.tags.length <= 4, `${h.id}.tags 应为长度 ≤ 4 的数组`);
      ok(run(C, `(() => { const h = D.hosts.find(x => x.id === ${JSON.stringify(h.id)}); return hostCaps(h) === h.caps; })()`),
        `hostCaps(${h.id}) 应直接返回 h.caps`);
    }
    // 离线渲染首页与全部 10 台主机详情页零报错
    run(C, 'location.hash = "#/"; render(true)');
    ok(el(C, "view").innerHTML.length > 0, "全档案快照首页渲染为空");
    for (const h of OVP.hosts) {
      run(C, `location.hash = ${JSON.stringify("#/host/" + h.id)}; render(true)`);
      ok(el(C, "view").innerHTML.includes(h.id), `全档案主机详情 ${h.id} 渲染缺失`);
    }
  });

  t("common", "U3a 核心契约（#690 / #723）：唯一展示原语、删旧实现、三处统一主机卡物理防误触、统一抽屉、侧栏接入与管理、账户算力表及 S1/S2/S9/Q13", () => {
    // 1. 唯一展示原语只在 common.js 有一份
    for (const fn of ["isEphemeralHost", "isLocalDiskHost", "isAgentHost", "isMemberHost", "hostTagList", "hostTags", "HOST_STATE_WORDS", "hostState", "hostStateBadge", "expiryOf", "expiryHtml", "expiryLine", "expiryLegend", "diskLine", "poolBadgeSvg"]) {
      once(fn);
    }
    // 2. 旧平行实现已彻底删除，不留兼容层
    for (const dead of ["borrowBadge", "poolBadge", "isColabHost", "ephemeralState", "ephemeralBadge", "ephemeralTtlLine", "ephemeralTtlLegend", "standaloneKindInfo", "standaloneBadge", "workerBadge", "standaloneTab", "standaloneKv", "hostStrip", "myServersSec"]) {
      ok(run(O, `typeof ${dead} === "undefined"`), `工作台不应再残留已删旧实现 ${dead}`);
    }
    for (const dead of ["borrowBadge", "poolBadge", "isColabHost", "ephemeralState", "ephemeralBadge", "ephemeralTtlLine", "ephemeralTtlLegend"]) {
      ok(run(P, `typeof ${dead} === "undefined"`), `项目页不应再残留已删旧实现 ${dead}`);
    }

    // 3. 10 类全档案：5 个唯一状态词、至多 4 个标签、默认共享盘常驻机 0 标签、统一主机抽屉与全部路由零报错
    const OVP = J("overview_profiles.json");
    const C = accCtx(OVP, ADMIN_ME, "#/");
    const WORDS = new Set(run(C, "HOST_STATE_WORDS"));
    ok(JSON.stringify([...WORDS]) === JSON.stringify(["在跑", "空闲", "准备中", "暂停接新", "掉线"]), "全站状态词必须严格为 5 个：" + JSON.stringify([...WORDS]));
    for (const h of OVP.hosts) {
      const st = run(C, `hostState(D.hosts.find(x => x.id === ${JSON.stringify(h.id)}), D.generated)`);
      ok(WORDS.has(st.label), `${h.id} 状态词「${st.label}」不在 5 词表内`);
      const tgs = run(C, `hostTagList(D.hosts.find(x => x.id === ${JSON.stringify(h.id)}))`);
      ok(tgs.length <= 4, `${h.id} 标签超过 4 个：${tgs.length}`);
      const dHtml = drw(C, `#/host-drw/${encodeURIComponent(h.id)}`);
      has(dHtml, "<span>状态</span>", `${h.id} 抽屉应含概况「状态」`);
      has(dHtml, "<span>标签</span>", `${h.id} 抽屉应含概况「标签」`);
      has(dHtml, "<span>到期</span>", `${h.id} 抽屉应含概况「到期」`);
      has(dHtml, "<span>盘</span>", `${h.id} 抽屉应含概况「盘」`);
      has(dHtml, "<span>归属与共享</span>", `${h.id} 抽屉应含概况「归属与共享」`);
      has(dHtml, 'class="dfold host-details"', `${h.id} 抽屉应把底层细节折进「细节」`);
    }
    ok(run(C, 'hostTagList(D.hosts.find(x => x.id === "srv-self")).length === 0'), "常见默认共享盘常驻自用机应 0 个冗余标签");

    // 4. 三处统一主机卡（总览、主机页、我的 Colab）与物理防误触断言：危险按钮严禁落入 data-go / data-drw 点击区内
    const assertNoDangerInClickArea = (html, where) => {
      const mains = [...html.matchAll(/<div class="hc-main"[\s\S]*?(?=<div class="hc-acts"|<div class="hc-fb"|<\/article>)/g)].map(m => m[0]);
      ok(mains.length >= 1, `${where} 应渲染 .hc-main 点击区`);
      for (const m of mains) {
        for (const bad of ['data-ephstop="open"', 'data-swk="open-stop"', 'data-fop="bret"', 'data-fop="bstop"', "停止实例", "现在停", "停止 worker"]) {
          ok(!m.includes(bad), `${where} 危险操作「${bad}」不得落入 .hc-main 点击区`);
        }
      }
    };
    const homeH = page(C, "#/");
    has(homeH, 'class="hrows"', "总览默认应使用高密度紧凑主机条 .hrows");
    has(homeH, 'class="hrow-main"', "紧凑主机条点击区应为独立 .hrow-main");
    // 总览切换为卡片模式时，复用唯一主机卡 hostCard(wall) 并物理隔离危险操作
    clickOn(C, "[data-hact]", {hact: "host-mode", v: "card"});
    const homeCardH = el(C, "view").innerHTML;
    has(homeCardH, 'data-hcard="wall"', "总览切到卡片模式应使用唯一主机卡 hostCard(wall)");
    assertNoDangerInClickArea(homeCardH, "总览主机墙（卡片模式）");
    clickOn(C, "[data-hact]", {hact: "host-mode", v: "compact"});
    const colabHostH = page(C, "#/host/colab-l4-1");
    has(colabHostH, 'data-hcard="page"', "主机页顶部应复用唯一主机卡 hostCard(page)");
    assertNoDangerInClickArea(colabHostH, "主机页 colab-l4-1");
    const colabPageH = page(C, "#/hosts/colab");
    has(colabPageH, 'data-hcard="colab"', "我的 Colab 应复用唯一主机卡 hostCard(colab)");
    has(colabPageH, "个人付费算力，不计入组内份额", "我的 Colab 应写明 Q13 个人付费算力不计入组内份额");
    ok(!colabPageH.includes('class="urow"'), "我的 Colab 在线实例不应再手写旧 .urow 行");
    assertNoDangerInClickArea(colabPageH, "我的 Colab");

    // 5. S1（总览卡 + 侧栏借用徽标）、S2（加主机按钮统一叫「接入主机」）、顶层统一「主机」与底部「管理」（#775）
    const sideAdm = el(C, "side").innerHTML;
    has(sideAdm, 'href="#/hosts"', "侧栏顶层应提供统一「主机」入口");
    has(sideAdm, 'href="#/ext/new"', "侧栏「主机」组末尾应提供「接入主机」入口");
    has(sideAdm, ">接入主机<");
    has(sideAdm, 'data-sec="manage"', "侧栏底部应保留「管理」分组");
    has(sideAdm, 'href="#/people"', "管理员侧栏底部应提供「人员与账号」入口");
    has(sideAdm, 'class="nav-tag"', "S1：侧栏借用机应显示借用徽标");
    has(homeH, "借自 ", "S1：总览借用主机卡应显示借用徽标");
    has(homeH, 'data-drw="#/ext/new">接入主机</button>', "S2：总览加主机按钮应统一叫「接入主机」");
    ok(!homeH.includes("添加外部主机") && !sideAdm.includes("#/fleet"), "旧文案与旧 #/fleet 路由应彻底清除");

    // 6. S9 + Q13：项目「可用算力」列本项目在线临时实例只读行且注明不计入组内份额
    const S9 = JSON.parse(JSON.stringify(OVP));
    const colabH = S9.hosts.find(h => h.id === "colab-l4-1");
    if (colabH) colabH.project = "proj-a";
    const CS9 = accCtx(S9, ADMIN_ME, "#/p/proj-a/manage");
    const mg9 = drw(CS9, "#/p/proj-a/manage");
    has(mg9, "本项目的临时实例", "S9：项目可用算力应列本项目在线临时实例只读行");
    has(mg9, "个人付费算力，不计入组内份额", "Q13：项目可用算力应注明 Colab 个人付费不计入组内份额");
    has(mg9, "colab-l4-1", "S9：应列出本项目在线临时实例");

    // 7. 账户页瘦身（#756）：删重复「我的算力」大表，保留 3 个 Tab、页头紧凑摘要与命令行卡片；普通用户隐藏「从…来」徽章，管理员保留
    for (const [label, snap, me, isAdm] of [
      ["管理员", OVP, ADMIN_ME, true],
      ["普通用户", OVU, USER_ME, false],
      ["公网管理员", OVP, {...ADMIN_ME, entry: "public", entry_name: "公网", ops: false}, true],
    ]) {
      const X = accCtx(snap, me, "#/me");
      run(X, "ACC.at.me = 1");
      const mh = page(X, "#/me");
      ok(!mh.includes("<b>我的算力</b>") && !mh.includes('class="mycomp-tbl"'), `${label} 账户页不应再渲染重复的「我的算力」表`);
      has(mh, 'class="sm mut acc-summary"', `${label} 账户页页头应保留紧凑数字摘要`);
      has(mh, "发给 AI 自动装", `${label} 账户页应展示两块清晰的命令行安装`);
      const topH = el(X, "top").innerHTML;
      has(topH, "账号与安装"); has(topH, "通知推送"); has(topH, "安全与令牌");
      ok(!topH.includes('href="#/me/tokens"'), `${label} 账户页不应再留单独的「令牌」Tab`);
      if (isAdm) has(mh, `从${me.entry_name}来`, `${label} 页头应保留入口徽章`);
      else ok(!mh.includes(`从${me.entry_name}来`), `${label} 页头应隐藏入口徽章`);
    }

    // 8. 平台卡借用徽标收口到 hostTags 唯一实现（#723 Codex P1）：详版、警示标红、机主借出态与 fleet.js 源码静态防回退
    const nowT = OVP.generated;
    const bNormal = run(C, `hostTags({id: "f1", caps: {tenancy: "borrowed"}, borrow: {holder: "EVA", since: ${nowT - 3600}, cutoff: ${nowT + 7200}, for: ["proj-a"]}}, {only: ["tenancy"], now: ${nowT}, borrowDetail: true})`);
    has(bNormal, "b-warn", "常规借用详版徽标应为警告色"); has(bNormal, "借用中 · 到 ", "常规借用详版应含截止时刻"); has(bNormal, "proj-a", "常规借用详版应含借用项目");
    const bBack = run(C, `hostTags({id: "f2", caps: {tenancy: "borrowed"}, borrow: {holder: "EVA", since: ${nowT - 3600}, back: ["python train.py"]}}, {only: ["tenancy"], now: ${nowT}, borrowDetail: true})`);
    has(bBack, "b-bad", "对方在用时详版借用徽标应标红"); has(bBack, "借用中 · EVA 在用");
    const bOver = run(C, `hostTags({id: "f3", caps: {tenancy: "borrowed"}, borrow: {holder: "EVA", since: ${nowT - 7200}, overdue: true}}, {only: ["tenancy"], now: ${nowT}, borrowDetail: true})`);
    has(bOver, "b-bad", "超期时详版借用徽标应标红"); has(bOver, "过了约定时间");
    const bSelf = run(C, `hostTags({id: "f4", caps: {tenancy: "borrowed"}, borrow: {holder: "EVA", by: "boss", since: ${nowT - 3600}, until: ${nowT + 3600}, returning: true}}, {only: ["tenancy"], now: ${nowT}, borrowSelf: true})`);
    has(bSelf, "b-warn"); has(bSelf, "借给 boss · 跑完就还");
    const fcMatch = ovSrc.match(/function fleetCard\(x\) \{[\s\S]*?\n\}/);
    ok(!!fcMatch && fcMatch[0].includes("hostTags(") && !fcMatch[0].includes("过了约定时间"), "fleetCard 必须调用唯一 hostTags() 生成借用徽标，严禁内联第二套借用判定逻辑");

    // 9. 租期与到期唯一格式化（#723 Codex P1）：leaseLeft/leaseSoon/leaseRem/leaseText/leaseHtml 收口在 common.js，expiryOf/expiryHtml 复用它们且无第二套配色逻辑
    const expMatch = ovSrc.match(/function expiryOf\(h, now\) \{[\s\S]*?\n\}/);
    const expHMatch = ovSrc.match(/function expiryHtml\(h, now,[\s\S]*?\n\}/);
    ok(!!expMatch && expMatch[0].includes("leaseHtml(") && expMatch[0].includes("leaseRem(") && !expMatch[0].includes("color:var(--bad)"),
      "expiryOf 必须复用唯一 leaseHtml/leaseRem，不得保留第二套租期配色实现");
    ok(!!expHMatch && expHMatch[0].includes("leaseHtml(") && !expHMatch[0].includes("color:var(--bad)"),
      "expiryHtml 必须复用唯一 leaseHtml，不得保留第二套租期配色实现");
    ok(run(C, `expiryOf({id: "x", lease_end: ${nowT + 3600}}, ${nowT}).html === leaseHtml(${nowT + 3600}, "租期", {now: ${nowT}})`),
      "普通租期 expiryOf().html 必须与 leaseHtml() 字节一致");
    ok(run(C, `expiryOf({id: "x", lease_end: ${nowT - 60}}, ${nowT}).html === leaseHtml(${nowT - 60}, "租期", {now: ${nowT}})`),
      "已过租期 expiryOf().html 必须与 leaseHtml() 字节一致");

    // 10. #690 U4：hostSupports / hostFeatures 单源读取与 hostDrawer「这台能做什么」块
    once("hostSupports"); once("hostFeatures");
    ok(run(C, "Array.isArray(FEATURE_META) && FEATURE_META.length >= 20"), "FEATURE_META 应由后端 _py_consts 单源注入");
    const drwSelf = run(C, "hostDrawer(D.hosts[0].id)");
    has(drwSelf, "这台能做什么", "hostDrawer 应渲染「这台能做什么」能力区块");
    has(drwSelf, 'id="host-caps"', "hostDrawer 能力区块应带 host-caps 标识");
    const noFeat = run(C, `hostFeatures(D.hosts[0]).find(x => !x.ok)`);
    if (noFeat) has(drwSelf, run(C, `esc(${JSON.stringify(noFeat.why)})`), "hostDrawer 应展示单源生成的不支持中文原因");
  });
};
