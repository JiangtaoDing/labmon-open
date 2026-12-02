// 移动端防溢出与首屏优先级布局回归（#354）检查。
"use strict";

module.exports = function register(ctx) {
  const {ok, t, text, clean, has, pgSrc, ovHtml, pgHtml, lgHtml, OVE, OVS, PJ, PJE, RR, RRE, EVN, EVE, NOW, mkCtx, run, ovCtx, el, app, drw, page, O, P} = ctx;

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

  t("mobile", "#354 & #404 核心表格窄屏免横滑卡片化、总览主机卡片墙与移动端防按压错误底纹", () => {
    for (const cls of [".schtbl", ".jobtbl", ".waittbl", ".projtbl", ".pooltbl", ".donetbl", ".ovrtbl"]) {
      has(ovHtml, cls, `overview.html 缺少响应式表格样式 ${cls}`);
    }
    has(ovHtml, ".hwall", "overview.html 缺少总览主机卡片墙 .hwall");
    has(ovHtml, ".hc {", "overview.html 缺少总览主机卡片 .hc");
    ok(/@media\s*\(hover:\s*hover\)\s*and\s*\(pointer:\s*fine\)\s*\{[\s\S]*?\.hc:hover/.test(ovHtml), ".hc:hover 须限定在 @media (hover: hover) and (pointer: fine) 防止触屏粘滞高亮");
    ok(!/\n\.hc:hover\b/.test(ovHtml), ".hc:hover 不得暴露在无媒体查询保护的顶层");
    ok(/@media\s*\(hover:\s*hover\)\s*and\s*\(pointer:\s*fine\)\s*\{\s*tr\.link:hover td/.test(ovHtml), "tr.link:hover td 须限定在 @media (hover: hover) and (pointer: fine) 防止手机端按压拼图底纹");
    ok(!/\ntr\.link:hover td/.test(ovHtml), "tr.link:hover td 不得暴露在无媒体查询保护的顶层");
    ok(/@media\s*\(hover:\s*hover\)\s*and\s*\(pointer:\s*fine\)\s*\{\s*\.fc:hover/.test(ovHtml), ".fc:hover 须限定在 @media (hover: hover) and (pointer: fine)");
    ok(/@media\s*\(hover:\s*hover\)\s*and\s*\(pointer:\s*fine\)\s*\{[\s\S]*?\.btn:hover:not\(:disabled\)/.test(ovHtml), ".btn:hover 须限定在 @media (hover: hover) and (pointer: fine)");
    ok(/@media\s*\(hover:\s*hover\)\s*and\s*\(pointer:\s*fine\)\s*\{\s*\.rtab:hover/.test(ovHtml), ".rtab:hover 须限定在 @media (hover: hover) and (pointer: fine)");
    ok(/a,\s*button,\s*summary,[^}]*-webkit-tap-highlight-color:\s*transparent/.test(ovHtml), "全站可交互元素须统一设置 -webkit-tap-highlight-color: transparent");
    ok(/\.pooltbl tr:not\(\.m-hd\):not\(\.m-empty\)\s*\{\s*display:\s*grid;\s*grid-template-columns:\s*repeat\(5,\s*minmax\(0,\s*1fr\)\)/.test(ovHtml), "手机端算力池表 5 个短指标应同行 5 列紧凑排布");
    ok(!ovHtml.includes(".phstbl") && !ovHtml.includes(".plistbl"), "overview.html 应已清理旧 .phstbl / .plistbl 表格死样式");
    ok(/@media\s*\(hover:\s*hover\)\s*and\s*\(pointer:\s*fine\)\s*\{[\s\S]*?\.prc\[data-go\]:hover/.test(ovHtml), ".prc[data-go]:hover 须限定在 @media (hover: hover) and (pointer: fine)");
    ok(/@media\s*\(hover:\s*hover\)\s*and\s*\(pointer:\s*fine\)\s*\{[\s\S]*?\.pslot:hover/.test(ovHtml), ".pslot:hover 须限定在 @media (hover: hover) and (pointer: fine)");
    ok(!/\n\.prc\[data-go\]:hover\b/.test(ovHtml) && !/\n\.pslot:hover\b/.test(ovHtml), ".prc / .pslot 的 :hover 不得暴露在顶层");
    ok(/\.hc\s*\{[^}]*-webkit-tap-highlight-color:\s*transparent/.test(ovHtml), ".hc 须设置 -webkit-tap-highlight-color: transparent");
    ok(/tr\.link\s*\{[^}]*-webkit-tap-highlight-color:\s*transparent/.test(ovHtml), "tr.link 须设置 -webkit-tap-highlight-color: transparent");
    ok(/\.dku\.wdt tr\s*\{\s*grid-template-columns:\s*repeat\(3,\s*minmax\(0,\s*1fr\)\)/.test(ovHtml), "独立主机工作盘表应匹配 3 列网格");
    has(pgHtml, ".jdet", "page.html 缺少任务明细窄屏响应式类 .jdet");
    ok(!pgHtml.includes('style="max-width:260px"'), "page.html 产物路径不应写死内联 max-width:260px");

    // 正常与恶意快照：所有渲染出的表格均包裹在 .scroll 内，且总览主机卡片墙区分正常与异常 worker
    const OE = ovCtx(OVE, RRE);
    const OS = ovCtx(OVS, RR);
    for (const [label, ctx, routes] of [
      ["normal", O, ["#/", "#/host/srv-a", "#/pool", "#/fleet/disk"]],
      ["evil", OE, ["#/", "#/host/srv-a", "#/pool", "#/fleet/disk"]],
      ["sparse", OS, ["#/", "#/host/srv-old", "#/host/srv-c"]],
    ]) {
      for (const r of routes) {
        const h = page(ctx, r);
        clean(h, `mobile ${label} ${r}`);
        assertAllTablesInScroll(h, `${label} ${r}`);
      }
    }
    const hNorm = page(O, "#/");
    has(hNorm, '<div class="hwall">', "首页主机区应渲染响应式卡片墙 .hwall");
    has(hNorm, 'class="hc"', "首页主机应渲染 .hc 卡片");
    has(hNorm, '<div class="hc-st"></div>', "正常在线主机应隐藏冗余 worker 运行中胶囊");
    has(hNorm, 'class="bar xs"', "总览主机卡片应使用 4px 极细水平显存微条");
    ok(!hNorm.includes('class="hc-mk"'), "总览主机资源尾行应采用纯等宽数字行，不再堆叠多余进度条");
    has(hNorm, '<table class="projtbl">', "首页项目表应带 .projtbl 并由 .scroll 包裹");
    const hSparse = page(OS, "#/");
    has(hSparse, 'class="hc off"', "离线或异常 worker 主机应标记 .hc.off");
    has(hSparse, "worker 不在", "异常 worker 主机应保留异常状态胶囊");
    has(hSparse, "连不上", "掉线主机应保留掉线状态胶囊");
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
};
