// 移动端防溢出与首屏优先级布局回归（#354）检查。
"use strict";

module.exports = function register(ctx) {
  const {ok, t, text, clean, has, clone, pgSrc, ovHtml, pgHtml, lgHtml, OV, OVE, OVS, PJ, PJE, RR, RRE, EVN, EVE, NOW, mkCtx, run, ovCtx, pjCtx, el, app, drw, page, O, P} = ctx;

  /* ---------- 移动端防溢出与首屏优先级布局回归（#354） ---------- */
  // 检查一段渲染出的 HTML 里所有 <table 均位于 .scroll 容器内，防止裸表格在窄屏下撑爆视口
  function assertAllTablesInScroll(html, label) {
    let pos = 0, n = 0;
    while (true) {
      const i = html.indexOf("<table", pos);
      if (i < 0) break;
      n++;
      const before = html.slice(Math.max(0, i - 160), i);
      ok(/class="[^"]*\bscroll\b[^"]*"[^>]*>\s*$/.test(before), `${label} 第 ${n} 个 <table> 未包裹在 .scroll 容器内：${before.slice(-80)}`);
      pos = i + 6;
    }
    return n;
  }

  t("mobile", "#354 全局防整页横向滚动、.rchip 截断、抽屉/浮层触控与变量修复", () => {
    has(ovHtml, "overflow-x: clip;", "overview.html 须用 overflow-x: clip 防整页横滑");
    has(pgHtml, "overflow-x: clip;", "page.html 须用 overflow-x: clip 防整页横滑");
    has(lgHtml, "overflow-x: clip;", "login.html 须用 overflow-x: clip 防整页横滑");
    ok(/\.rchip\s*\{[^}]*max-width:\s*100%[^}]*text-overflow:\s*ellipsis/.test(ovHtml), ".rchip 须限制最大宽度并省略，防长名撑爆记录与抽屉");
    ok(!ovHtml.includes("var(--border)"), "overview.html 不应引用未定义变量 var(--border)");
    ok(/\.db\s*\{[^}]*overflow-x:\s*hidden/.test(ovHtml), "抽屉正文 .db 须禁用横向溢出");
    ok(/#drw \.pane\s*\{[^}]*max-width:\s*100vw/.test(ovHtml), "窄屏抽屉须限制 max-width: 100vw");
    ok(/\.pop-b \.btn\s*\{[^}]*min-height:\s*36px/.test(ovHtml), "窄屏浮窗按钮触控高度应 ≥ 36px");
    ok(/\.dft \.btn\s*\{[^}]*min-height:\s*36px/.test(ovHtml), "窄屏抽屉底栏按钮触控高度应 ≥ 36px");
    ok(/#tlbar\s*\{[^}]*flex-wrap:\s*wrap/.test(ovHtml), "overview.html #tlbar 须支持折行");
    ok(/#tlbar\s*\{[^}]*flex-wrap:\s*wrap/.test(pgHtml), "page.html #tlbar 须支持折行");
    ok(/\.lgq input,\s*\.lgsel select[^{]*\{\s*font-size:\s*16px/.test(ovHtml), "窄屏筛选输入字号应为 16px 防 iOS 放大");
    ok(/@media\s*\(max-width:\s*600px\)[\s\S]*input\s*\{\s*font-size:\s*16px/.test(lgHtml), "登录页窄屏输入框应为 16px");
  });

  t("mobile", "#354 & #404 & #789 核心表格窄屏免横滑卡片化、总览紧凑主机条与移动端防按压错误底纹", () => {
    for (const cls of [".schtbl", ".jobtbl", ".waittbl", ".donetbl", ".ovrtbl"]) {
      has(ovHtml, cls, `overview.html 缺少响应式表格样式 ${cls}`);
    }
    ok(!ovHtml.includes(".projtbl") && !ovHtml.includes(".pooltbl"), "overview.html 应已清理废弃的 .projtbl / .pooltbl 死样式（#789）");
    has(ovHtml, ".hwall", "overview.html 缺少总览主机卡片墙 .hwall");
    has(ovHtml, ".hrows", "overview.html 缺少总览紧凑主机列表 .hrows");
    has(ovHtml, ".prows", "overview.html 缺少总览项目与调度融合列表 .prows");
    has(ovHtml, ".hc {", "overview.html 缺少总览主机卡片 .hc");
    ok(/@media\s*\(hover:\s*hover\)\s*and\s*\(pointer:\s*fine\)\s*\{[\s\S]*?\.hc:has\(\.hc-main\[data-go\]:hover\)/.test(ovHtml), ".hc 悬停高亮须限定在 @media (hover: hover) and (pointer: fine) 防止触屏粘滞高亮");
    ok(/@media\s*\(hover:\s*hover\)\s*and\s*\(pointer:\s*fine\)\s*\{[\s\S]*?\.prow:hover,\s*\.hrow-main:hover/.test(ovHtml), ".prow / .hrow-main 悬停须限定在精确指针媒体查询内");
    ok(!/\n\.hc:hover\b/.test(ovHtml), ".hc:hover 不得暴露在无媒体查询保护的顶层");
    ok(/@media\s*\(max-width:\s*860px\)[\s\S]*?\.hc-acts\s*>\s*\.btn[^}]*width:\s*auto/.test(ovHtml), "窄屏主机卡独立操作区按钮须固定 width: auto，不得拉成整行防误触");
    ok(/@media\s*\(hover:\s*hover\)\s*and\s*\(pointer:\s*fine\)\s*\{\s*tr\.link:hover td/.test(ovHtml), "tr.link:hover td 须限定在 @media (hover: hover) and (pointer: fine) 防止手机端按压拼图底纹");
    ok(!/\ntr\.link:hover td/.test(ovHtml), "tr.link:hover td 不得暴露在无媒体查询保护的顶层");
    ok(/@media\s*\(hover:\s*hover\)\s*and\s*\(pointer:\s*fine\)\s*\{\s*\.fc:hover/.test(ovHtml), ".fc:hover 须限定在 @media (hover: hover) and (pointer: fine)");
    ok(/@media\s*\(hover:\s*hover\)\s*and\s*\(pointer:\s*fine\)\s*\{[\s\S]*?\.btn:hover:not\(:disabled\)/.test(ovHtml), ".btn:hover 须限定在 @media (hover: hover) and (pointer: fine)");
    ok(/@media\s*\(hover:\s*hover\)\s*and\s*\(pointer:\s*fine\)\s*\{\s*\.rtab:hover/.test(ovHtml), ".rtab:hover 须限定在 @media (hover: hover) and (pointer: fine)");
    ok(/a,\s*button,\s*summary,[^}]*-webkit-tap-highlight-color:\s*transparent/.test(ovHtml), "全站可交互元素须统一设置 -webkit-tap-highlight-color: transparent");
    ok(!ovHtml.includes(".phstbl") && !ovHtml.includes(".plistbl"), "overview.html 应已清理旧 .phstbl / .plistbl 表格死样式");
    ok(/@media\s*\(hover:\s*hover\)\s*and\s*\(pointer:\s*fine\)\s*\{[\s\S]*?\.prc\[data-go\]:hover/.test(ovHtml), ".prc[data-go]:hover 须限定在 @media (hover: hover) and (pointer: fine)");
    ok(/@media\s*\(hover:\s*hover\)\s*and\s*\(pointer:\s*fine\)\s*\{[\s\S]*?\.pslot:hover/.test(ovHtml), ".pslot:hover 须限定在 @media (hover: hover) and (pointer: fine)");
    ok(!/\n\.prc\[data-go\]:hover\b/.test(ovHtml) && !/\n\.pslot:hover\b/.test(ovHtml), ".prc / .pslot 的 :hover 不得暴露在顶层");
    ok(/\.hc\s*\{[^}]*-webkit-tap-highlight-color:\s*transparent/.test(ovHtml), ".hc 须设置 -webkit-tap-highlight-color: transparent");
    ok(/tr\.link\s*\{[^}]*-webkit-tap-highlight-color:\s*transparent/.test(ovHtml), "tr.link 须设置 -webkit-tap-highlight-color: transparent");
    ok(/\.dku\.wdt tr\s*\{\s*grid-template-columns:\s*repeat\(3,\s*minmax\(0,\s*1fr\)\)/.test(ovHtml), "独立主机工作盘表应匹配 3 列网格");
    has(pgHtml, ".jdet", "page.html 缺少任务明细窄屏响应式类 .jdet");
    ok(!pgHtml.includes('style="max-width:260px"'), "page.html 产物路径不应写死内联 max-width:260px");

    // 正常与恶意快照：所有渲染出的表格均包裹在 .scroll 内，且总览主机紧凑条与主机页卡片墙区分正常与异常 worker
    const OE = ovCtx(OVE, RRE);
    const OS = ovCtx(OVS, RR);
    for (const [label, ctx, routes] of [
      ["normal", O, ["#/", "#/hosts", "#/hosts/scm", "#/hosts/custom", "#/hosts/colab", "#/host/srv-a", "#/pool", "#/disk", "#/people"]],
      ["evil", OE, ["#/", "#/hosts", "#/hosts/scm", "#/hosts/custom", "#/hosts/colab", "#/host/srv-a", "#/pool", "#/disk", "#/people"]],
      ["sparse", OS, ["#/", "#/hosts", "#/hosts/custom", "#/host/srv-old", "#/host/srv-c"]],
    ]) {
      for (const r of routes) {
        const h = page(ctx, r);
        clean(h, `mobile ${label} ${r}`);
        assertAllTablesInScroll(h, `${label} ${r}`);
      }
    }
    const hNorm = page(O, "#/");
    has(hNorm, '<div class="hrows">', "首页主机区默认应渲染高密度紧凑列表 .hrows");
    has(hNorm, 'class="hrow"', "首页主机默认应渲染 .hrow 紧凑行");
    has(hNorm, 'class="hrow-main"', "紧凑主机行点击区应为独立 .hrow-main");
    has(hNorm, 'class="bar xs hrow-bar"', "总览主机紧凑行应使用 4px 极细水平显存微条");
    has(hNorm, '<div class="prows">', "首页项目与调度融合卡应渲染 .prows");
    const hHosts = page(O, "#/hosts");
    has(hHosts, '<div class="hwall">', "全部主机页应渲染响应式卡片墙 .hwall");
    has(hHosts, 'class="hc"', "全部主机页应渲染 .hc 卡片");
    has(hHosts, 'class="hc-main"', "统一主机卡点击区应为独立 .hc-main");
    ok(!hHosts.includes('class="hc-mk"'), "主机资源尾行应采用纯等宽数字行，不再堆叠多余进度条");
    const hSparse = page(OS, "#/");
    has(hSparse, 'class="hrow off"', "离线或异常 worker 主机在紧凑模式下应标记 .hrow.off");
    has(hSparse, ">掉线</span>", "离线或异常 worker 主机应显示统一状态词「掉线」");
    has(hSparse, "worker 不在", "异常 worker 主机应保留具体原因说明");
    const hSparseHosts = page(OS, "#/hosts");
    has(hSparseHosts, 'class="hc off"', "离线或异常 worker 主机在全部主机页应标记 .hc.off");
    const hHost = page(O, "#/host/srv-a");
    has(hHost, 'class="jobtbl no-host"', "主机页运行中任务表应带 no-host");
    has(hHost, 'class="waittbl no-host"', "主机页等待表应带 no-host");

    // 独立主机工作盘明细表应带 dku wdt 与 /<wbr>
    const wdHtml = run(O, `workDiskBlock({root:"/work",total:1e12,free:5e11,work_b:2e11,warn_gb:50,stop_gb:20,dirs:[{u:"projects/alpha/run1",b:1e10,d24:0,m:${NOW - 60}}]}, {id:"ext-1",standalone:true,worker_up:true,status:{}})`);
    has(wdHtml, '<table class="dku wdt">', "独立主机工作盘表应带 dku wdt");
    has(wdHtml, "projects/<wbr>alpha/<wbr>run1", "独立主机工作盘路径应支持 /<wbr> 断行");
    assertAllTablesInScroll(wdHtml, "workDiskBlock");

    // 项目页正常与恶意快照：任务明细表均在 .scroll 内且带 .jdet
    for (const [label, snap, ev] of [["project", PJ, EVN], ["project_evil", PJE, EVE]]) {
      const P = mkCtx(pgSrc, snap, {filename: "page.js"});
      run(P, `EV = ${JSON.stringify(ev)}; SS.set("jobsOpen", true); render();`);
      const ph = el(P, "app").innerHTML;
      clean(ph, `mobile ${label}`);
      has(ph, '<table class="jdet">', `${label} 任务明细表应带 .jdet`);
      assertAllTablesInScroll(ph, label);
    }
  });

  t("mobile", "#448/#775 手机端 4 主 + 1 窄更多底栏（默认统一：总览·项目·主机·我的）、项目浮层与可编辑底栏持久化及越权过滤", () => {
    const {ovSrc, OV, OVU, ADMIN_ME, OWNER_ME, accCtx} = ctx;
    has(ovHtml, ".tb.tb-more", "overview.html 须为稍窄「更多」定义 .tb.tb-more");
    has(ovHtml, 'id="projpop"', "overview.html 须包含底栏多项目浮层容器 #projpop");

    // 1. 管理员默认 4 主 + 1 窄更多：总览 / 项目 / 主机 / 我的 + 更多（#775）
    const A = accCtx(OV, ADMIN_ME, "#/");
    page(A, "#/");
    const aBar = el(A, "tabbar").innerHTML;
    clean(aBar, "#448/#775 管理员手机底栏");
    for (const lbl of ["<span>总览</span>", "<span>项目</span>", "<span>主机</span>", "<span>我的</span>", "<span>更多</span>"]) {
      has(aBar, lbl, `管理员默认底栏应包含 ${lbl}`);
    }
    has(aBar, 'class="tb tb-more"', "最右「更多」应使用稍窄样式 .tb-more");
    ok((aBar.match(/class="tb\b/g) || []).length === 5, "管理员默认底栏应为 4 主 + 1 更多共 5 格");

    // 2. 普通用户默认 4 主 + 1 窄更多同样统一为：总览 / 项目 / 主机 / 我的 + 更多（#775）
    const U = accCtx(OVU, OWNER_ME, "#/");
    page(U, "#/");
    const uBar = el(U, "tabbar").innerHTML;
    clean(uBar, "#448/#775 普通用户手机底栏");
    for (const lbl of ["<span>总览</span>", "<span>项目</span>", "<span>主机</span>", "<span>我的</span>", "<span>更多</span>"]) {
      has(uBar, lbl, `普通用户默认底栏应包含 ${lbl}`);
    }
    ok(!uBar.includes("人员"), "普通用户底栏不得出现人员与账号");

    // 3. 「项目」多项目浮层（管理员有 2 个项目，含底部 + 新项目）与单项目直达（普通用户有 1 个项目）
    run(A, `PROJ_POP = true; drawNav();`);
    const pp = el(A, "projpop").innerHTML;
    clean(pp, "#448 多项目浮层");
    has(pp, "选择项目"); has(pp, 'href="#/p/proj-a"'); has(pp, 'href="#/p/proj-b"'); has(pp, 'href="#/project/new"');
    ok(run(U, `tabbarCatalog(route()).find(x => x.id === "projects").href`) === "#/p/proj-a", "单可见项目时「项目」槽位应直达该项目");

    // 4. 编辑底栏：进入编辑态、增删（保留用户自定义换上共享盘）、满 4 提示、调序、持久化、恢复默认
    run(A, `tabbarEditAct("edit")`);
    const ed0 = el(A, "morep").innerHTML;
    clean(ed0, "#448 底栏编辑态");
    has(ed0, "编辑底栏"); has(ed0, "恢复默认"); has(ed0, "完成"); has(ed0, "固定");
    // 满 4 个时再加入应提示
    run(A, `tabbarEditAct("toggle", "disk")`);
    has(el(A, "morep").innerHTML, "底栏最多放 4 项");
    // 移出 me，加入共享盘（disk），左移 disk 调序
    run(A, `tabbarEditAct("rm", "me")`);
    run(A, `tabbarEditAct("toggle", "disk")`);
    run(A, `tabbarEditAct("left", "disk")`);
    const saved = run(A, `ST.get(tabbarKey())`);
    ok(JSON.stringify(saved) === JSON.stringify(["home", "projects", "disk", "hosts"]), "调序与增删结果应持久化进 ST：" + JSON.stringify(saved));
    has(el(A, "tabbar").innerHTML, "<span>共享盘</span>");
    // 恢复默认
    run(A, `tabbarEditAct("reset")`);
    ok(run(A, `ST.get(tabbarKey())`) === null, "恢复默认应清空自定义槽位");
    has(el(A, "tabbar").innerHTML, "<span>我的</span>");

    // 5. 越权/失效槽位自动过滤：普通用户若本地存了 people 与已删除项目，渲染时自动剔除；全失效则回退默认
    run(U, `ST.set(tabbarKey(), ["people", "p:deleted-proj", "host:gone"])`);
    const uFallback = run(U, `tabbarSlots(route()).ids`);
    ok(JSON.stringify(uFallback) === JSON.stringify(["home", "projects", "hosts", "me"]), "失效或越权槽位应自动过滤并回退默认：" + JSON.stringify(uFallback));

    // 6. Codex P1 回归：tabbarCatalog 必须直接复用 navModel 的主机状态（lan_off=true 且保留旧 worker_up=true 时必须显示「本机不在内网」而非「运行中」）
    const SLan = JSON.parse(JSON.stringify(OV));
    SLan.hosts[0].lan_off = true;
    SLan.hosts[0].worker_up = true;
    const ALan = accCtx(SLan, ADMIN_ME, "#/");
    const navSub = run(ALan, `navModel(route()).secs.find(g => g.id === "host").items[0].sub`);
    const catSub = run(ALan, `tabbarCatalog(route()).find(x => x.id === "host:" + D.hosts[0].id).sub`);
    ok(catSub === navSub && catSub.includes("掉线"), `tabbarCatalog 主机状态应与 navModel 唯一一致：got=${catSub} want=${navSub}`);

    // 7. Codex P2 回归：点击 #projpop 中项目链接后虽先重画清掉浮层，但仍须保留 fromBar=true 传给 nav(href, true)
    const {fire} = ctx;
    const AP = accCtx(OV, ADMIN_ME, "#/");
    page(AP, "#/");
    run(AP, `
      globalThis.__navCalls = [];
      const __origNav = nav;
      nav = (href, bar) => { globalThis.__navCalls.push([href, !!bar]); return __origNav(href, bar); };
      globalThis.__mkProjLink = href => {
        let detached = false;
        const a = {
          getAttribute: k => k === "href" ? href : null,
          closest: sel => {
            if (sel === "#projpop a") return detached ? null : a;
            if (sel === 'a[href^="#/"]') return a;
            if (sel.includes("#projpop")) return detached ? null : a;
            return null;
          },
        };
        const origDraw = drawNav;
        drawNav = (...args) => { detached = true; drawNav = origDraw; return origDraw(...args); };
        return a;
      };
      PROJ_POP = true;
    `);
    fire(AP, "click", run(AP, `__mkProjLink("#/p/proj-a")`));
    run(AP, `PROJ_POP = true;`);
    fire(AP, "click", run(AP, `__mkProjLink("#/p/proj-b")`));
    const navCalls = run(AP, `globalThis.__navCalls`);
    ok(JSON.stringify(navCalls) === JSON.stringify([["#/p/proj-a", true], ["#/p/proj-b", true]]), "点击 #projpop 链接须以 bar=true 调用 nav：" + JSON.stringify(navCalls));
  });
  /* ---------- 窄屏整页只有窗口一个竖向滚动容器（#660） ---------- */
  // 窄屏 CSS 里 #main 不限高（overflow 为 visible），滚的是窗口：换页滚回顶上、返回恢复位置都要作用在窗口上，不能写 #main.scrollTop
  t("mobile", "#660 窄屏换页滚回顶上作用在窗口上，宽屏仍是 #main", () => {
    const N = ovCtx(OV, RR, "#/");
    run(N, `getComputedStyle = () => ({overflowY: "visible"}); document.scrollingElement = document.createElement("html");
      document.scrollingElement.scrollTop = 1200; document.getElementById("main").scrollTop = 77;`);
    ok(run(N, `pageScroller() === document.scrollingElement`), "窄屏 pageScroller 应是窗口（document.scrollingElement）");
    run(N, `location.hash = "#/hosts/scm"; render(true)`);
    ok(run(N, `document.scrollingElement.scrollTop`) === 0, "窄屏换页后窗口应滚回顶上：" + run(N, `document.scrollingElement.scrollTop`));
    ok(run(N, `document.getElementById("main").scrollTop`) === 77, "窄屏换页不应去改 #main.scrollTop");
    const W = ovCtx(OV, RR, "#/");
    run(W, `document.scrollingElement = document.createElement("html"); document.scrollingElement.scrollTop = 300; document.getElementById("main").scrollTop = 900;`);
    ok(run(W, `pageScroller() === document.getElementById("main")`), "宽屏 pageScroller 应是 #main");
    run(W, `location.hash = "#/hosts/scm"; render(true)`);
    ok(run(W, `document.getElementById("main").scrollTop`) === 0 && run(W, `document.scrollingElement.scrollTop`) === 300, "宽屏换页只滚回 #main 的顶上");
    has(ovHtml, "pageScroller().scrollTop = y", "返回时滚回离开时的位置须经 pageScroller");
    ok(!/getElementById\("main"\)\.scrollTop/.test(ovHtml), "不应再直接读写 #main.scrollTop");
  });

  // 窄屏项目页的 iframe 跟内容一样高（iframe 自己的 ResizeObserver 量 body），宽屏或离开项目页时撤掉、交还 CSS 定高
  t("mobile", "#660 窄屏项目页 iframe 跟内容一样高，宽屏与离开项目页时复原", () => {
    const C = ovCtx(OV, RR, "#/p/proj-b");
    run(C, `
      globalThis.__ro = []; globalThis.__narrow = true;
      getComputedStyle = () => ({overflowY: __narrow ? "visible" : "auto"});
      document.scrollingElement = document.createElement("html");
      const mkFrame = (p, h) => ({dataset: {p}, style: {height: ""}, hidden: false,
        contentWindow: {location: {href: "http://127.0.0.1:8765/p/" + p + "/"},
          ResizeObserver: class { constructor(cb) { this.cb = cb; this.on = false; __ro.push(this); } observe(b) { this.on = true; this.b = b; } disconnect() { this.on = false; } }},
        contentDocument: {body: {h, getBoundingClientRect() { return {height: this.h}; }}}});
      globalThis.__fa = mkFrame("proj-b", 1234.2); globalThis.__fb = mkFrame("proj-a", 800);
      const qsa = document.querySelectorAll;
      document.querySelectorAll = sel => sel === "#frames iframe" ? [__fa, __fb] : qsa(sel);
      FRAME = "proj-b"; frameFit();`);
    ok(run(C, `__fa.style.height`) === "1235px", "窄屏 iframe 高度应等于内容高度（向上取整）：" + run(C, `__fa.style.height`));
    run(C, `__fa.contentDocument.body.h = 2000; __ro[0].cb()`);
    ok(run(C, `__fa.style.height`) === "2000px", "内容变高后 iframe 跟着变高");
    run(C, `frameFit()`);
    ok(run(C, `__ro.length`) === 1, "同一个 iframe、同一份 document 重复调用不重复挂观察者");
    run(C, `FRAME = "proj-a"; frameFit()`);
    ok(run(C, `__fa.style.height`) === "" && run(C, `__ro[0].on`) === false, "换到别的项目：原来的 iframe 撤掉观察者、交还 CSS 定高");
    ok(run(C, `__fb.style.height`) === "800px", "新显示的项目 iframe 跟内容一样高");
    run(C, `__fb.contentDocument = {body: {h: 900, getBoundingClientRect() { return {height: this.h}; }}}; frameFit()`);
    ok(run(C, `__fb.style.height`) === "900px" && run(C, `__ro[1].on`) === false, "iframe 重新载入换了 document：改挂到新的 body 上");
    run(C, `__narrow = false; frameFit()`);
    ok(run(C, `__fb.style.height`) === "", "宽屏（#main 自己滚）iframe 不定高");
    run(C, `__narrow = true; frameFit(); FRAME = null; frameFit()`);
    ok(run(C, `__fb.style.height`) === "", "离开项目页：iframe 交还 CSS 定高");
    run(C, `__fa.contentWindow.location.href = "about:blank"; FRAME = "proj-b"; frameFit()`);
    ok(run(C, `__fa.style.height`) === "", "iframe 还没载入（about:blank）不量，等 load");
    has(ovHtml, `f.addEventListener("load", frameFit)`, "新建项目页 iframe 时须在 load 后重新量高");
  });

  // 嵌在窄屏工作台里的项目页：悬停提示按外层窗口里露出来的那段放，不放到屏幕外
  t("mobile", "#660 嵌着的项目页提示限在外层可见范围内", () => {
    const P = mkCtx(pgSrc, PJ, {filename: "page.js"});
    run(P, `window.frameElement = {getBoundingClientRect: () => ({top: -1000})}; window.parent = {innerHeight: 800}; innerHeight = 3000;`);
    ok(JSON.stringify(run(P, `viewBand()`)) === "[1000,1800]", "iframe 视口里露出来的是 [1000, 1800]：" + JSON.stringify(run(P, `viewBand()`)));
    const Q = mkCtx(pgSrc, PJ, {filename: "page.js"});
    ok(JSON.stringify(run(Q, `viewBand()`)) === "[0,800]", "不在 iframe 里就是整个视口");
  });

  // 窄屏项目页 iframe 跟内容变高、手机工具栏收起只改高度：时间线不当成改宽去每帧重画；拖着时只画外层看得见的那段
  t("mobile", "#660 只改高度不触发时间线改宽重画，拖着时按外层可见范围画", () => {
    const P = pjCtx(clone(PJ), EVN);
    run(P, `innerWidth = 375; tlResize(); TL.rz = 0`);
    run(P, `innerHeight = 4000; tlResize()`);
    ok(run(P, `TL.rz`) === 0, "宽度没变不应算改宽");
    run(P, `innerWidth = 700; tlResize()`);
    ok(run(P, `TL.rz`) === 1, "宽度变了照常每帧跟着画");
    run(P, `window.frameElement = {getBoundingClientRect: () => ({top: -1000})}; window.parent = {innerHeight: 800}; innerHeight = 3000;`);
    const band = run(P, `JSON.stringify(tlBand({getBoundingClientRect: () => ({top: 600})}))`);
    ok(band === "[280,1320]", "拖着时画的是外层露出来的那段上下各多 120：" + band);
  });

  t("mobile", "#766/#775 统一共享盘与主机顶层入口、桌面侧栏定案、手机底栏固定 4 格、「更多」第一排直达共享盘与主机折叠、项目浮层 + 新项目", () => {
    const {OVU, OVUM, OVUP, ADMIN_ME, OWNER_ME, accCtx, side, clickOn} = ctx;

    // 1. 桌面侧栏顶层核心区（总览 / 主机 / 算力池 / 共享盘）：管理员与普通用户共享盘入口完全一致（#775）
    const A = accCtx(OV, ADMIN_ME, "#/hosts");
    page(A, "#/hosts");
    const aSide = side(A);
    const top1Match = aSide.match(/<div class="top1">([\s\S]*?)<\/div>/);
    ok(top1Match, "桌面侧栏应存在顶层核心区 .top1");
    has(top1Match[1], 'href="#/"');
    has(top1Match[1], 'href="#/hosts"');
    has(top1Match[1], 'href="#/pool"');
    has(top1Match[1], 'href="#/disk"', "管理员侧栏顶层应统一展示独立共享盘入口 #/disk");
    ok(!top1Match[1].includes('href="#/log"'), "「记录」应位于底部管理区而非顶层 .top1");
    has(aSide, 'data-sec="host"');
    has(aSide, 'href="#/ext/new"', "侧栏折叠「主机」组末尾应含轻量 + 接入主机");
    has(aSide, 'href="#/project/new"', "侧栏折叠「项目」组末尾应含轻量 + 新项目");
    has(aSide, 'data-sec="manage"');
    ok(/data-sec="manage"[^>]*>[\s\S]*?<span class="ct"><\/span>/.test(aSide), "底部管理区分组标题旁计数应为空");
    has(aSide, 'href="#/people"');
    has(aSide, 'href="#/log"');
    ok(!aSide.includes("#/fleet"), "侧栏不得残留任何旧 #/fleet 路由");
    const logItem = run(A, `navModel(route()).secs.find(g => g.id === "manage").items.find(x => x.k === "log")`);
    ok(logItem && logItem.sub === "系统事件", "「记录」应位于管理区且副说明为「系统事件」");
    has(aSide, 'class="sfoot"'); has(aSide, 'help-nav'); has(aSide, 'href="#/help"'); has(aSide, "使用说明");

    // 2. 普通用户与管理员顶层共享盘入口完全一致，且进入 #/disk 无冗余 ftabs
    const uWithSrv = clone(OVUM);
    uWithSrv.disk = clone(OVU.disk);
    const UM = accCtx(uWithSrv, {...OWNER_ME, fleet_person: "张三"}, "#/hosts");
    page(UM, "#/hosts");
    const umSide = side(UM);
    const umTop1 = umSide.match(/<div class="top1">([\s\S]*?)<\/div>/);
    ok(umTop1 && umTop1[1].includes('href="#/hosts"') && umTop1[1].includes('href="#/disk"'), "普通用户顶层应与管理员一致展示主机与共享盘");
    ok(!umSide.includes('href="#/people"'), "普通用户侧栏不应显示人员与账号");
    page(UM, "#/disk");
    ok(!el(UM, "top").innerHTML.includes("ftabs"), "共享盘页顶栏不应挂 ftabs");
    const umMore = run(UM, `morePanel(route())`);
    ok((umMore.match(/href="#\/disk"/g) || []).length === 1, "普通用户「更多」菜单共享盘应恰好出现 1 次");
    ok(run(UM, `tabbarCatalog(route()).filter(x => x.id === "disk").length`) === 1, "普通用户底栏候选 disk 应恰好出现 1 次");
    const aMore0 = run(A, `morePanel(route())`);
    ok((aMore0.match(/href="#\/disk"/g) || []).length === 1, "管理员「更多」菜单共享盘也应恰好出现 1 次");
    ok(run(A, `tabbarCatalog(route()).filter(x => x.id === "disk").length`) === 1, "管理员底栏候选 disk 应恰好出现 1 次");
    // 右下「更多」顶部 .mquick 第一排首位直达共享盘
    const mqMatch = aMore0.match(/<div class="mquick[^"]*">([\s\S]*?)<\/div>/);
    ok(mqMatch && mqMatch[1].indexOf('href="#/disk"') >= 0 && mqMatch[1].indexOf('href="#/disk"') < mqMatch[1].indexOf('href="#/help"'),
      "右下「更多」第一排应首位直达共享盘");

    // 3. 手机默认底栏全部场景统一固定为 4 格：总览 · 项目 · 主机 · 我的
    const ANoPool = accCtx(OVS, ADMIN_ME, "#/");
    ok(JSON.stringify(run(ANoPool, `tabbarSlots(route()).ids`)) === JSON.stringify(["home", "projects", "hosts", "me"]), "管理员无池默认底栏应为 home/projects/hosts/me");
    const uColabSnap = clone(OVU);
    uColabSnap.my_colab = {balance: 42.5, updated: NOW};
    const UColab = accCtx(uColabSnap, OWNER_ME, "#/");
    ok(JSON.stringify(run(UColab, `tabbarSlots(route()).ids`)) === JSON.stringify(["home", "projects", "hosts", "me"]), "普通用户有 Colab 默认底栏仍统一为 home/projects/hosts/me");
    const UPool = accCtx(OVUP, {...OWNER_ME, pools: ["pool"], pool_member: true}, "#/");
    ok(JSON.stringify(run(UPool, `tabbarSlots(route()).ids`)) === JSON.stringify(["home", "projects", "hosts", "me"]), "普通用户有池默认底栏仍统一为 home/projects/hosts/me");
    const uMinSnap = clone(OVU);
    uMinSnap.disk = null;
    const UMin = accCtx(uMinSnap, OWNER_ME, "#/");
    ok(JSON.stringify(run(UMin, `tabbarSlots(route()).ids`)) === JSON.stringify(["home", "projects", "hosts", "me"]), "普通用户无共享盘默认底栏仍为 4 格 home/projects/hosts/me");

    // 4. 手机「更多」菜单顶部紧凑横栏 + 主机超过 4 台折叠与原地展开/收起（末尾保留 + 接入主机）
    const multiSnap = clone(OV);
    const baseH = multiSnap.hosts[0];
    multiSnap.hosts = Array.from({length: 6}, (_, i) => ({...clone(baseH), id: `srv-m${i + 1}`, label: `主机 M${i + 1}`}));
    const AM = accCtx(multiSnap, ADMIN_ME, "#/");
    page(AM, "#/");
    run(AM, `MORE = true; drawNav();`);
    const m0 = el(AM, "morep").innerHTML;
    clean(m0, "#766/#775 手机更多面板（折叠态）");
    has(m0, 'class="mquick"', "「更多」菜单顶部应渲染紧凑横栏 .mquick");
    ok(m0.indexOf('class="mquick"') < m0.indexOf("工作台"), "顶部快捷横栏应位于工作台上方");
    has(m0, 'href="#/disk"');
    has(m0, 'href="#/me"');
    has(m0, 'href="#/help"');
    ok((m0.match(/href="#\/help"/g) || []).length === 1, "「使用说明」在「更多」面板中不应底部重复");
    has(m0, "主机 M4");
    ok(!m0.includes("主机 M5"), "超过 4 台主机时默认只展示前 4 台");
    has(m0, 'data-mhosts="1"');
    has(m0, "展开全部 6 台主机");
    has(m0, 'href="#/ext/new"', "主机组末尾应始终保留「+ 接入主机」");
    // 点击展开：原地展示全部 6 台且不关闭「更多」面板
    clickOn(AM, "[data-mhosts]", {mhosts: "1"});
    ok(run(AM, `MORE`) === true, "点击展开主机列表不应关闭「更多」面板");
    const m1 = el(AM, "morep").innerHTML;
    has(m1, "主机 M6");
    has(m1, "收起");
    // 再点收起
    clickOn(AM, "[data-mhosts]", {mhosts: "1"});
    ok(!el(AM, "morep").innerHTML.includes("主机 M5"), "点击收起后应回到仅展示前 4 台");

    // 5. 手机底栏「项目」弹出浮层：0 个项目也能弹出含「暂无项目 + 新项目」；只读用户不显示新项目
    const zeroSnap = clone(OVU);
    zeroSnap.projects = [];
    const UZ = accCtx(zeroSnap, OWNER_ME, "#/");
    page(UZ, "#/");
    clickOn(UZ, "[data-tbproj]", {tbproj: "tap"});
    ok(run(UZ, `PROJ_POP`) === true, "0 个项目点击底栏「项目」应弹出浮层");
    const zp = el(UZ, "projpop").innerHTML;
    clean(zp, "#766 0 项目浮层（有写权限）");
    has(zp, "暂无项目");
    has(zp, 'href="#/project/new"');
    has(zp, "新项目");
    const UZR = accCtx(zeroSnap, {...OWNER_ME, write: false, scopes: ["read"]}, "#/");
    page(UZR, "#/");
    clickOn(UZR, "[data-tbproj]", {tbproj: "tap"});
    const zrp = el(UZR, "projpop").innerHTML;
    has(zrp, "暂无项目");
    ok(!zrp.includes('href="#/project/new"'), "只读用户 0 项目浮层不应显示新项目入口");
  });

  t("mobile", "#768 手机端共享盘/Drive 明细表防重叠、Colab 页美化与 Drive 回收站快捷清理入口", () => {
    const {OV, OVU, ADMIN_ME, OWNER_ME, accCtx} = ctx;
    const css = ovHtml.replace(/\s+/g, " ");
    const narrow = css.slice(css.lastIndexOf("@media (max-width: 600px)"));

    // 1. CSS 窄屏防重叠规则与 Colab 页美化规则
    has(narrow, ".dku.storage-bktbl tr:not(:first-child) { display: grid; grid-template-columns: minmax(0, 1fr) auto;", "Drive 分布表窄屏首列全宽、次行两列");
    has(narrow, ".dku.storage-bktbl td:first-child { grid-column: 1 / -1; }", "Drive 分布表首列应全宽");
    has(narrow, ".dku.storage-bktbl td.dkb { min-width: 0; }", "Drive 分布表窄屏须清除 min-width: 140px");
    has(narrow, ".dku:not(.lwt):not(.wdt):not(.storage-bktbl) tr:not(:first-child) { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr));", "共享盘目录表窄屏 3 列带标签网格");
    has(narrow, ".dkp tr.link { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr));", "共享盘按人表窄屏 3 列带标签网格");
    has(narrow, "[data-storage-card] .kpi .v { font-size: 15px; white-space: normal;", "存储总览卡 KPI 数值窄屏应允许换行防截断");
    has(narrow, ".fsum.usum { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr));", "统一顶部指标摘要条窄屏 2 列卡片网格（#775）");
    has(narrow, ".colab-stat-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr));", "Colab 额度指标窄屏 2 列网格");
    has(narrow, ".colab-exp-form { width: 100%; flex-direction: column;", "到期日表单窄屏垂直整齐排布");
    has(narrow, ".colab-lbl-dsk { display: none; }", "30 天柱状图中间标签窄屏应抽稀防重叠");

    // 2. Drive 回收站快捷清理入口（有 remote、无 remote 占位、trash 为 0 隐藏）
    const dAlert = run(O, `colabDriveSec({
      total_gb: 200, used_gb: 175, free_gb: 25, live_gb: 168.8, trash_gb: 6.2, remote: "gdrive", at: ${NOW - 120},
      history: [[${NOW - 86400 * 10}, 150], [${NOW - 120}, 175]].map(([t, u]) => ({t, used_gb: u})),
      scan: {scope: "full", at: ${NOW - 600}, projects: {"proj-a": 80}, shared: {datasets: 20}, other_drive_gb: 68.8, trashed_gb: 6.2},
    }, {card: true})`);
    clean(dAlert, "#768 Drive 回收站告警 + 分布表");
    has(dAlert, 'class="drive-trash-acts"');
    has(dAlert, 'href="https://drive.google.com/drive/trash"', "应提供直达 Drive 回收站官方链接");
    has(dAlert, 'target="_blank" rel="noopener"');
    has(dAlert, "打开 Drive 回收站 ↗");
    has(dAlert, 'data-copy="labmon colab drive-cleanup --drive-remote gdrive"', "有 remote 时应带入真实远端名并复用本机 CLI");
    has(dAlert, "复制清空命令");
    has(dAlert, "看板不存 Google 凭据", "应附说明为何不由服务端代删");
    assertAllTablesInScroll(dAlert, "#768 colabDriveSec");

    const dNoRemote = run(O, `colabDriveSec({total_gb: 100, used_gb: 30, free_gb: 70, trash_gb: 0.2, at: ${NOW - 60}}, {card: true})`);
    clean(dNoRemote, "#768 Drive 未达告警线但有回收站且无 remote");
    has(dNoRemote, 'class="drive-trash-acts"', "未达告警线但回收站 > 0.01 GiB 时也应显示快捷按钮");
    has(dNoRemote, 'data-copy="labmon colab drive-cleanup"', "无 remote 时应复制无参本机清理命令");
    has(dNoRemote, "--drive-remote");

    const dZero = run(O, `colabDriveSec({total_gb: 100, used_gb: 30, free_gb: 70, trash_gb: 0, remote: "gdrive", at: ${NOW - 60}}, {card: true})`);
    ok(!dZero.includes("drive-trash-acts"), "回收站为 0 时不渲染清理入口");

    // 3. Colab 独立页结构与 30 天柱状图 X 轴标签防重叠抽稀
    const snap = clone(OV);
    const colabData = {
      balance: 82.5, rate: 1.96, active: 1, updated: NOW - 180, expire_at: "2026-12-20", pre_open: true,
      drive: {
        total_gb: 200, used_gb: 175, free_gb: 25, live_gb: 168.8, trash_gb: 6.2, remote: "gdrive", at: NOW - 180,
        history: [{t: NOW - 86400 * 7, used_gb: 160}, {t: NOW - 180, used_gb: 175}],
        scan: {scope: "full", at: NOW - 600, projects: {"proj-a": 80, "proj-b": 40}, shared: {datasets: 15}, other_drive_gb: 33.8, trashed_gb: 6.2},
      },
    };
    snap.my_colab = colabData;
    const daily30 = Array.from({length: 30}, (_, i) => ({
      date: `2026-11-${String(i + 1).padStart(2, "0")}`,
      label: `11-${String(i + 1).padStart(2, "0")}`,
      gpu_hours: (i % 5) + 1.2, cu: ((i % 5) + 1.2) * 1.96, unrated_hours: 0, jobs: 2,
    }));
    const A = accCtx(snap, {...ADMIN_ME, colab: colabData}, "#/hosts/colab");
    run(A, `ACC.colabUsageDays = 30; ACC.colabUsage = {days: 30, total_gpu_hours: 96, total_hours: 96, total_cu: 188, unrated_hours: 0, jobs_done: 50, jobs_failed: 2, jobs_running: 1, daily: ${JSON.stringify(daily30)}, specs: [{spec: "L4", hours: 96, gpu_hours: 96, cu: 188, unrated_hours: 0, jobs_done: 50, jobs_failed: 2, jobs_running: 1, online: 1, projects: [{id: "proj-a", hours: 96, cu: 188, unrated_hours: 0}]}]}; ACC.colabUsageAt = {days: 30, ts: Date.now()};`);
    const colabPage = page(A, "#/hosts/colab");
    clean(colabPage, "#768 Colab 独立页（30 天）");
    has(colabPage, 'class="sm colab-stats colab-stat-grid"', "Colab 额度卡应使用 .colab-stat-grid");
    has(colabPage, 'class="colab-exp-form"', "到期日表单应使用 .colab-exp-form");
    has(colabPage, 'class="colab-exp-row"', "到期日输入与按钮应位于 .colab-exp-row");
    has(colabPage, "colab-lbl-dsk", "30 天柱状图应给次要刻度加 .colab-lbl-dsk 以便窄屏抽稀");
    // 确认末尾第 25 格（索引 25，距 29 仅 4 格）不再输出标签，防与 edge-r 碰撞
    ok(!colabPage.includes(">11-26<"), "30 天柱状图距末尾不足 step 的刻度 11-26 不应显示以防叠字");
    has(colabPage, 'class="colab-bar-txt edge-l">11-01<');
    has(colabPage, 'class="colab-bar-txt edge-r">11-30<');
    assertAllTablesInScroll(colabPage, "#768 colabPage");

    // 4. 管理员共享盘页与普通用户共享盘页：表格均在 .scroll 内且零异常泄漏
    const admDisk = page(A, "#/disk");
    clean(admDisk, "#768 管理员共享盘页");
    has(admDisk, '<table class="dkp">');
    assertAllTablesInScroll(admDisk, "#768 admDisk");
    const U = accCtx(OVU, OWNER_ME, "#/disk");
    const usrDisk = page(U, "#/disk");
    clean(usrDisk, "#768 普通用户共享盘页");
    assertAllTablesInScroll(usrDisk, "#768 usrDisk");
  });

  t("mobile", "#789/#790 375px 手机端首屏优化：告警前 3 条折叠、时间线默认保留展开并支持按端折叠记忆、超 4 台主机按异常/快到期/在跑优先级露前 4 台", () => {
    const {ovSrc, ADMIN_ME, accCtx, clickOn} = ctx;
    const S = clone(OV);
    S.projects[0].alert_msgs = ["告警 A", "告警 B", "告警 C", "告警 D"];
    const base = clone(OV.hosts[0]);
    const mk = (id, label, mut) => {
      const h = clone(base);
      h.id = id; h.label = label; h.error = null; h.worker_up = true; h.lease_end = NOW + 10 * 86400;
      h.status.running = []; h.status.waiting = []; h.status.external = []; h.status.throttle = null;
      if (mut) mut(h);
      return h;
    };
    // 6 台主机：2 台空闲排在最前，后面依次是 在跑、快到期、掉线异常、再 1 台空闲
    S.hosts = [
      mk("h-idle-1", "空闲1"),
      mk("h-idle-2", "空闲2"),
      mk("h-run", "在跑机", h => { h.status.running = [clone(base.status.running[0])]; }),
      mk("h-due", "快到期机", h => { h.lease_end = NOW + 3 * 3600; }),
      mk("h-down", "掉线机", h => { h.worker_up = false; h.error = "ssh timeout"; h.health = {state: "down", since: NOW - 600, why: "连不上"}; }),
      mk("h-idle-3", "空闲3"),
    ];
    const M = mkCtx(ovSrc, S, {hash: "#/", filename: "overview.js", me: ADMIN_ME});
    M.innerWidth = 375;
    run(M, "render(true)");
    const mh = el(M, "view").innerHTML;
    clean(mh, "#789 375px 手机端总览");

    // 1. 告警框：4~5 条时通过 .al-dsk + .mob-only 在窄屏默认先露前 3 条 + 展开按钮
    has(mh, 'class="al-it al-dsk"', "第 4–5 条告警应标 .al-dsk 供窄屏默认折叠");
    has(mh, "展开其余 ", "窄屏超过 3 条告警应提供展开按钮");
    has(ovHtml, ".alerts:not(.al-open) .al-dsk { display: none; }", "窄屏 CSS 应默认折叠第 4 条起的告警");

    // 2. 手机端时间线默认保留展开（#790 维护者反馈），点击可一键折叠并按手机端 m 独立记忆，不污染桌面端
    has(mh, 'data-hact="tl-toggle" aria-expanded="true"', "375px 手机端空 localStorage 默认应保留展开时间线");
    ok(run(M, "!!TLH") && mh.includes('id="tlbox"'), "手机端默认展开时间线应构建 TLH 并渲染时间线绘图区");
    clickOn(M, "[data-hact]", {hact: "tl-toggle"});
    has(el(M, "view").innerHTML, 'data-hact="tl-toggle" aria-expanded="false"', "点击收起后手机端应切换为折叠态");
    ok(run(M, "!TLH") && !el(M, "view").innerHTML.includes('id="tlbox"'), "折叠后不应渲染时间线绘图区");
    ok(run(M, 'ST.get(homePrefsKey("m")).tlOpen === false && ST.get(homePrefsKey("d"), null) === null'), "手机端时间线折叠态应记在 homePrefsKey(m)，不污染桌面端");
    clickOn(M, "[data-hact]", {hact: "tl-toggle"});
    has(el(M, "view").innerHTML, 'data-hact="tl-toggle" aria-expanded="true"', "再次点击应重新展开时间线");
    ok(run(M, "!!TLH") && run(M, 'ST.get(homePrefsKey("m")).tlOpen === true'), "再次点击展开后手机端应记住 tlOpen=true");

    // 3. 超过 4 台主机时默认露前 4 台，且优先展示：掉线异常 > 快到期 > 在跑 > 空闲1；空闲2/空闲3 折起
    const shownIds = [...el(M, "view").innerHTML.matchAll(/class="hrow[^"]*" data-hid="([^"]+)"/g)].map(m => m[1]);
    ok(JSON.stringify(shownIds) === JSON.stringify(["h-down", "h-due", "h-run", "h-idle-1"]),
      "手机端超 4 台主机优先级排序不符：" + JSON.stringify(shownIds));
    has(el(M, "view").innerHTML, "展开其余 2 台主机", "折叠态应提示剩余台数");
    has(el(M, "view").innerHTML, 'href="#/hosts">全部主机 →</a>', "应附全部主机直达链接");
    // 点击展开其余主机
    clickOn(M, "[data-hact]", {hact: "hosts-more"});
    const allIds = [...el(M, "view").innerHTML.matchAll(/class="hrow[^"]*" data-hid="([^"]+)"/g)].map(m => m[1]);
    ok(allIds.length === 6 && allIds.includes("h-idle-3"), "点击展开后应显示全部 6 台主机：" + JSON.stringify(allIds));
    has(el(M, "view").innerHTML, "收起为精简 4 台");
    clickOn(M, "[data-hact]", {hact: "hosts-more"});
    ok([...el(M, "view").innerHTML.matchAll(/class="hrow[^"]*" data-hid="([^"]+)"/g)].length === 4, "再次点击应收回精简 4 台");

    // 4. 回归：同时临期且有其他异常告警（如不可回收内存 ≥ 90%）的主机须保留 3 分，不被前面 4 台仅临期主机（2 分）挤出前 4
    const hDueOnly = idx => mk(`h-due-${idx}`, `仅临期${idx}`, h => { h.lease_end = NOW + 3 * 3600; });
    const hDueAndOom = mk("h-due-oom", "临期且内存爆", h => {
      h.lease_end = NOW + 3 * 3600;
      h.status.info.mem = {used: 120, anon: 118, limit: 128};
    });
    const hIdleExtra = mk("h-idle-extra", "空闲补充");
    M.__hMix = [hDueOnly(1), hDueOnly(2), hDueOnly(3), hDueOnly(4), hDueAndOom, hIdleExtra];
    const mixRes = run(M, `({
      scOom: hostPriorityScore(__hMix[4], D.generated),
      scDue: hostPriorityScore(__hMix[0], D.generated),
      picked: pickMobileHosts(__hMix, D.generated, 4).map(h => h.id),
    })`);
    ok(mixRes.scOom === 3 && mixRes.scDue === 2, `临期+内存异常应为 3 分、仅临期应为 2 分，实际 ${JSON.stringify(mixRes)}`);
    ok(mixRes.picked[0] === "h-due-oom" && mixRes.picked.length === 4,
      "同时临期且有其他异常的主机须排在仅临期主机之前，不得被挤出前 4：" + JSON.stringify(mixRes.picked));
  });

  t("mobile", "#790 375px 手机端置顶主机始终优先露出（含超 4 台置顶）、PC/手机独立布局与触屏防粘滞悬停", () => {
    const {ovSrc, ADMIN_ME} = ctx;
    // 1. 悬停高亮全部限定在精确指针媒体查询内，防止移动端粘滞高亮
    for (const sel of [".pin-btn:hover", ".hcust-pre:hover", ".hcust-hd[data-hsort]:hover", ".hcust-x:hover"]) {
      ok(new RegExp(`@media\\s*\\(hover:\\s*hover\\)\\s*and\\s*\\(pointer:\\s*fine\\)\\s*\\{[\\s\\S]*?${sel.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}`).test(ovHtml),
        `${sel} 须限定在 @media (hover: hover) and (pointer: fine) 内`);
    }

    const S = clone(OV);
    const base = clone(OV.hosts[0]);
    const mk = (id, label, mut) => {
      const h = clone(base);
      h.id = id; h.label = label; h.error = null; h.worker_up = true; h.lease_end = NOW + 10 * 86400;
      h.status.running = []; h.status.waiting = []; h.status.external = []; h.status.throttle = null;
      if (mut) mut(h);
      return h;
    };
    S.hosts = [
      mk("h-idle-1", "空闲1"),
      mk("h-idle-2", "空闲2"),
      mk("h-run", "在跑机", h => { h.status.running = [clone(base.status.running[0])]; }),
      mk("h-due", "快到期机", h => { h.lease_end = NOW + 3 * 3600; }),
      mk("h-down", "掉线机", h => { h.worker_up = false; h.error = "ssh timeout"; h.health = {state: "down", since: NOW - 600, why: "连不上"}; }),
      mk("h-idle-3", "空闲3"),
    ];
    const M = mkCtx(ovSrc, S, {hash: "#/", filename: "overview.js", me: ADMIN_ME});
    M.innerWidth = 375;
    run(M, "render(true)");

    // 2. 置顶原本被折叠的空闲3：折叠态前 4 台首位必须是 h-idle-3，紧随掉线/快到期/在跑
    run(M, 'toggleHomePin("host", "h-idle-3")');
    const p1 = [...el(M, "view").innerHTML.matchAll(/class="hrow[^"]*" data-hid="([^"]+)"/g)].map(m => m[1]);
    ok(JSON.stringify(p1) === JSON.stringify(["h-idle-3", "h-down", "h-due", "h-run"]),
      "置顶 1 台空闲主机时，折叠态应排首位且按优先级补足 4 台：" + JSON.stringify(p1));

    // 3. 置顶 5 台主机（超过默认 4 台限制）：全部 5 台置顶主机必须始终露出，仅剩余 1 台折叠
    run(M, 'saveHomePins({projects: [], hosts: ["h-idle-1", "h-idle-2", "h-idle-3", "h-run", "h-due"]}); render("keep")');
    const p5 = [...el(M, "view").innerHTML.matchAll(/class="hrow[^"]*" data-hid="([^"]+)"/g)].map(m => m[1]);
    ok(p5.length === 5 && ["h-idle-1", "h-idle-2", "h-idle-3", "h-run", "h-due"].every(id => p5.includes(id)),
      "置顶 5 台主机时折叠态须全部露出这 5 台：" + JSON.stringify(p5));
    has(el(M, "view").innerHTML, "展开其余 1 台主机");

    // 4. 手机端切「极简盯屏」预设只影响 m 端，切回桌面 1200px 仍保持桌面 d 端独立默认布局
    run(M, 'homeCustomAct("preset", {id: "minimal"})');
    ok(!el(M, "view").innerHTML.includes('id="hmod-hosts"'), "手机端切极简盯屏应隐藏 hosts");
    M.innerWidth = 1200;
    run(M, 'render(false)');
    has(el(M, "view").innerHTML, 'id="hmod-hosts"', "切回桌面端仍应保持桌面端独立布局（hosts 可见）");
    ok(run(M, 'homeTlOpen("d") === true && homeTlOpen("m") === false'), "桌面与手机端偏好应完全独立");
  });

  t("mobile", "600px 主机抽屉与人员抽屉内宽表（doneTable/ovr/queues/deps/usgtbl/dku）免横滑卡片化及 .rtab 防溢出", () => {
    // 1. 桌面 1440px 下打开 600px 抽屉不会命中 @media (max-width: 860px)，#drw 规则必须位于顶层（@media 之前）
    const topCss = ovHtml.slice(0, ovHtml.indexOf("@media (max-width: 860px)"));
    for (const sel of [
      "#drw :is(.jobtbl, .waittbl, .donetbl, .ovrtbl, .qtbl, .deptbl, .usgtbl)",
      "#drw .donetbl tr:not(.m-hd):not(.m-empty)",
      "#drw .donetbl.no-host tr:not(.m-hd):not(.m-empty) > td:nth-child(9)::before",
      "#drw .ovrtbl tr:not(.m-hd):not(.m-empty)",
      "#drw .qtbl tr:not(.m-hd):not(.m-empty)",
      "#drw .deptbl tr:not(.m-hd):not(.m-empty)",
      "#drw .usgtbl tr:not(.m-hd):not(.m-empty)",
      "#drw .dku.lwt tr, #drw .dku.wdt tr",
      "#drw .rtab .mut",
    ]) {
      has(topCss, sel, `顶层 CSS（@media 之前）缺少抽屉表格卡片化规则 ${sel}`);
    }
    for (const lbl of ["结束", "用时", "同卡 / 同机", "显存峰值", "内存峰值", "平均核"]) {
      ok(topCss.includes(`content: "${lbl}"`), `#drw .donetbl 卡片化应完整标出指标「${lbl}」`);
    }
    ok(/\.rtab\s*\{[^}]*max-width:\s*100%[^}]*min-width:\s*0/.test(topCss), ".rtab 须限制最大宽度防长 note 撑出卡片");
    ok(/\.rtab \.mut\s*\{[^}]*text-overflow:\s*ellipsis/.test(topCss), ".rtab .mut 须省略过长摘要");
    ok(/\.dw b,\s*\.dw \.sm\s*\{[^}]*overflow-wrap:\s*anywhere/.test(topCss), "抽屉在跑/排队卡片任务名须支持任意处折行");

    // 2. 展开主机抽屉「记录」各选项卡（最近跑完 / 临时指令 / 队列 / 本地依赖），验证语义表格类与 .scroll 包裹
    const C = ovCtx(OV, RR);
    page(C, "#/hosts");
    run(C, 'ST.set("cardOpen", {"rec:host-drw": true});');
    for (const [tab, cls, mustHave] of [
      ["done", 'class="donetbl no-host"', ["显存峰值", "内存峰值", "平均核", "同卡 / 同机"]],
      ["ovr", 'class="ovrtbl no-host"', ["到期", "撤销"]],
      ["queues", 'class="qtbl"', []],
      ["deps", 'class="deptbl"', ["续租后"]],
    ]) {
      run(C, `ST.set("recTab", {"host-drw": "${tab}"}); nav("#/host-drw/srv-a");`);
      const h = el(C, "drwp").innerHTML;
      clean(h, `hostDrawer rec:${tab}`);
      assertAllTablesInScroll(h, `hostDrawer rec:${tab}`);
      if (h.includes("<table")) has(h, cls, `hostDrawer 记录「${tab}」应带类名 ${cls}`);
      for (const s of mustHave) if (h.includes("<table")) has(h, s, `hostDrawer 记录「${tab}」应包含关键列 ${s}`);
    }
    // 3. 人员抽屉近 30 天按服务器统计表带 usgtbl + m-hd
    const ph = run(C, `perHist({d: {name: "ME", days: [{t: ${NOW - 86400}, h: {job: 12}, util_job: 85}], total: {n: 12, hours: 12, frac: {job: 1}, h: {job: 12}, util_job: 85}, servers: [{id: "srv-a", first: ${NOW - 86400}, last: ${NOW}, hours: 12, frac: {job: 0.8, keepalive: 0.1}, util_job: 85}]}})`);
    has(ph, '<table class="usgtbl"><tr class="m-hd">', "人员抽屉服务器统计表应带 .usgtbl 与 .m-hd");
    assertAllTablesInScroll(ph, "perHist");
  });
};
