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

  t("mobile", "#354 核心表格窄屏免横滑卡片化与主机首屏信息优先级", () => {
    for (const cls of [".htbl", ".schtbl", ".jobtbl", ".waittbl", ".projtbl", ".pooltbl", ".donetbl", ".ovrtbl"]) {
      has(ovHtml, cls, `overview.html 缺少响应式表格样式 ${cls}`);
    }
    has(ovHtml, ".htbl tr.link > td.hm-wrk-ok { display: none; }", "窄屏主机表应隐藏正常态冗余 worker 胶囊");
    ok(/\.htbl tr\.link > td:nth-child\(3\)[^}]*order:\s*3/.test(ovHtml), "窄屏主机表 GPU 应排第 3 位紧跟主机名");
    ok(/\.htbl tr\.link > td:nth-child\(6\)[^}]*order:\s*4/.test(ovHtml), "窄屏主机表 CPU 应排在内存/磁盘之前");
    ok(/\.dku\.wdt tr\s*\{\s*grid-template-columns:\s*repeat\(3,\s*minmax\(0,\s*1fr\)\)/.test(ovHtml), "独立主机工作盘表应匹配 3 列网格");
    has(pgHtml, ".jdet", "page.html 缺少任务明细窄屏响应式类 .jdet");
    ok(!pgHtml.includes('style="max-width:260px"'), "page.html 产物路径不应写死内联 max-width:260px");

    // 正常与恶意快照：所有渲染出的表格均包裹在 .scroll 内，且主机表带 hm-wrk-ok 区分正常与异常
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
    has(hNorm, '<table class="htbl">', "首页主机表应带 .htbl");
    has(hNorm, '<table class="projtbl">', "首页项目表应带 .projtbl 并由 .scroll 包裹");
    has(hNorm, '<td class="hm-wrk-ok"><span class="badge b-ok"', "正常在线主机应标记 hm-wrk-ok 供窄屏隐藏");
    const hSparse = page(OS, "#/");
    ok(!/<td class="hm-wrk-ok">[^<]*worker 不在/.test(hSparse), "异常 worker 主机不应标记 hm-wrk-ok");
    ok(!/<td class="hm-wrk-ok">[^<]*连不上/.test(hSparse), "掉线主机不应标记 hm-wrk-ok");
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
