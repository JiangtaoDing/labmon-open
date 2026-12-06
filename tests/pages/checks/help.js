// 看板两层内嵌使用说明（#456）：问号微提示 helpTip(key) + 角色感知就地抽屉 #/help[/<section>] 契约与权限隔离检查。
"use strict";

module.exports = function register(ctx) {
  const {ok, t, text, clean, has, ovSrc, ovHtml, OV, mkCtx, run} = ctx;
  const drwHtml = C => C.document.getElementById("drwp").innerHTML;

  function makeOv(opts = {}) {
    return mkCtx(ovSrc, OV, {hash: "#/", filename: "overview.js", ...opts});
  }

  function routeValid(C, href) {
    if (href === "#/") return true;
    const isDrw = run(C, `!!parseDrw(${JSON.stringify(href)})`);
    if (isDrw) return true;
    const pg = run(C, `parsePage(${JSON.stringify(href)})`);
    return !!pg && pg.kind !== "home";
  }

  t("help", "#456 帮助字典自洽、站内路由有效与核心页面全覆盖", () => {
    const C = makeOv({hash: "#/"});
    const secs = run(C, "HELP_SECTIONS");
    const tips = run(C, "HELP_TIPS");
    ok(Array.isArray(secs) && secs.length === 7, `HELP_SECTIONS 应包含 4 个普通用户章节与 3 个管理员章节，实际 ${secs.length} 个`);
    const secIds = new Set(secs.map(s => s.id));
    ok(secIds.size === secs.length, "HELP_SECTIONS 中存在重复章节 id");

    // 校验所有微提示定义完整且目标章节存在
    for (const [k, v] of Object.entries(tips)) {
      ok(v.title && v.def && Array.isArray(v.pts) && v.pts.length >= 1, `HELP_TIPS.${k} 缺少 title/def/pts`);
      ok(secIds.has(v.sec), `HELP_TIPS.${k}.sec 指向不存在的章节：${v.sec}`);
      if (v.userSec) ok(secIds.has(v.userSec), `HELP_TIPS.${k}.userSec 指向不存在的章节：${v.userSec}`);
    }

    // 校验所有章节链接路由均有效
    for (const s of secs) {
      ok(s.title && s.intro && Array.isArray(s.blocks) && s.blocks.length >= 1, `章节 ${s.id} 内容不完整`);
      for (const [lbl, href] of s.links || []) {
        ok(typeof href === "string" && href.startsWith("#/"), `章节 ${s.id} 链接「${lbl}」必须为站内 hash 路由：${href}`);
        ok(routeValid(C, href), `章节 ${s.id} 链接「${lbl}」指向无效路由：${href}`);
      }
    }

    // 校验核心页面均有对应帮助章节
    const covered = new Set(secs.flatMap(s => s.pages || []));
    for (const pg of ["home", "pool", "log", "fleet:slots", "fleet:colab", "fleet:people", "me"]) {
      ok(covered.has(pg), `核心页面 ${pg} 缺少对应的帮助章节映射`);
    }
  });

  t("help", "#456 管理员视角：抽屉滑出、上下文默认章节与保留底页 BG", () => {
    const C = makeOv({
      hash: "#/fleet/colab",
      live: true,
      me: {name: "ADMIN", role: "admin", role_name: "管理员", entry: "lan", entry_name: "内网", admin: true, write: true, ops: true, account: true, scopes: ["read", "write", "admin"], own: [], hosts: []},
    });
    const sideHtml = C.document.getElementById("side").innerHTML;
    has(sideHtml, 'href="#/help"', "桌面侧栏底部应有使用说明入口");
    has(sideHtml, "使用说明", "桌面侧栏底部应显示「使用说明」");

    // 从 Colab 额度页打开 #/help，应自动定位到 standalone 且保留 BG
    run(C, 'nav("#/help")');
    const h = drwHtml(C);
    clean(h, "#/help（管理员）");
    has(h, 'data-help-sec="standalone"', "从 Colab 页打开 #/help 应默认定位到 standalone 章节");
    has(h, 'href="intro.html"', "LIVE 看板帮助抽屉底部应包含按需打开 intro.html 的入口");
    has(h, "查看完整架构与算法介绍（图文版）↗", "按需入口文案应准确");
    has(h, "平台与运维", "管理员应看到平台服务器与自动运维章节");
    has(h, "算力池", "管理员应看到算力池章节");
    has(h, "人员与权限", "管理员应看到人员与公网权限章节");

    // 旧书签 #/help/colab 与 #/help/account 应平滑落到新章节，并带按需图文锚点入口
    run(C, 'nav("#/help/colab")');
    const colabH = drwHtml(C);
    has(colabH, 'data-help-sec="standalone"', "旧书签 #/help/colab 应映射到 standalone");
    has(colabH, 'href="intro.html#colab-guide"', "接入主机/Colab 章节应带按需 Colab 图文教程链接");
    run(C, 'nav("#/help/account")');
    const faqH = drwHtml(C);
    has(faqH, 'data-help-sec="faq"', "旧书签 #/help/account 应映射到 faq");
    has(faqH, 'href="intro.html#push-guide"', "常见问题章节应带按需手机推送配置图解链接");
    run(C, 'nav("#/help/overview")');
    has(drwHtml(C), 'href="intro.html#algo"', "看懂排队与状态末尾应提供直达算法区的 intro.html#algo 入口");

    // 关闭抽屉应回到 Colab 底页
    run(C, "closeDrw()");
    ok(C.location.hash === "#/fleet/colab", `关闭帮助抽屉后应回到原底页，实际为 ${C.location.hash}`);

    // 离线快照模式不输出 intro.html 死链
    const off = makeOv({hash: "#/help/overview", protocol: "file:"});
    ok(!drwHtml(off).includes("intro.html"), "离线快照预览不应输出 intro.html 链接");

    // 逐个渲染所有章节确认零报错与零泄漏
    const secs = run(C, "HELP_SECTIONS");
    for (const s of secs) {
      run(C, `nav("#/help/${s.id}")`);
      const sh = drwHtml(C);
      clean(sh, `#/help/${s.id}`);
      has(sh, `data-help-sec="${s.id}"`, `打开 #/help/${s.id} 应定位到对应章节`);
      has(sh, s.title, `#/help/${s.id} 应渲染章节标题`);
    }
  });

  t("help", "#456 普通用户视角：严格隔离管理员章节与专属词条", () => {
    const userMe = {
      name: "ALICE", role: "user", role_name: "成员", entry: "lan", entry_name: "内网",
      admin: false, write: true, ops: false, account: true, scopes: ["read", "write"],
      own: ["proj-a"], hosts: ["srv-a"], pools: ["pool-a"], pool_member: true,
    };
    const C = makeOv({hash: "#/", live: true, me: userMe});
    const sideHtml = C.document.getElementById("side").innerHTML;
    has(sideHtml, 'href="#/help"', "普通用户侧栏也应有使用说明入口");

    // 移动端「更多」面板应包含使用说明入口
    const moreHtml = run(C, "morePanel(route())");
    has(moreHtml, 'href="#/help"', "移动端「更多」面板底部应有使用说明入口");

    const vis = run(C, "helpVisibleSections()");
    ok(vis.length === 4, `普通用户应只看到 4 个章节，实际 ${vis.length} 个`);
    ok(vis.every(s => !s.admin), "普通用户可见章节中不得混入 admin 章节");

    // 尝试直访管理员章节 URL 必须回退到普通用户章节，不得泄露
    for (const admSec of ["scm", "pool", "people"]) {
      run(C, `nav("#/help/${admSec}")`);
      const dh = drwHtml(C);
      clean(dh, `普通用户直访 #/help/${admSec}`);
      ok(!dh.includes(`data-help-sec="${admSec}"`), `普通用户直访 #/help/${admSec} 不得渲染管理员章节`);
    }

    // 扫描普通用户所有可见章节内容，确保零管理员专属词条与路由
    const banned = [
      "自动续租", "自动拉起", "保活守护", "公网平台操作许可", "public_ops",
      "调权重", "批量续租", "与平台核对", "新建算力池", "人员与账号",
      "#/fleet/auto", "#/fleet/renew", "#/fleet/people", "#/pool/new",
    ];
    let allUserHtml = "";
    for (const s of vis) {
      run(C, `nav("#/help/${s.id}")`);
      const dh = drwHtml(C);
      clean(dh, `普通用户 #/help/${s.id}`);
      allUserHtml += "\n" + dh;
    }
    const allUserText = text(allUserHtml);
    for (const w of banned) {
      ok(!allUserHtml.includes(w) && !allUserText.includes(w), `普通用户使用说明中泄露了管理员专属词条或路由：${w}`);
    }
  });

  t("help", "#456 微提示 helpTip 渲染、点击开关与角色适配跳转", () => {
    const userMe = {
      name: "ALICE", role: "user", role_name: "成员", entry: "lan", entry_name: "内网",
      admin: false, write: true, ops: false, account: true, scopes: ["read", "write"],
      own: ["proj-a"], hosts: ["srv-a"], pools: ["pool-a"], pool_member: true,
    };
    const C = makeOv({hash: "#/", live: true, me: userMe});
    const btnHtml = run(C, 'helpTip("sched")');
    has(btnHtml, 'data-help="sched"', "helpTip 应输出 data-help 属性");
    has(btnHtml, 'aria-expanded="false"', "helpTip 默认 aria-expanded 应为 false");

    // 模拟点击打开微提示气泡
    run(C, `(() => {
      const btn = {dataset: {help: "sched"}, attrs: {}, setAttribute(k, v) { this.attrs[k] = String(v); }, getAttribute(k) { return this.attrs[k]; }};
      globalThis.__tbtn = btn;
      helpTipToggle(btn);
    })()`);
    const popHidden1 = run(C, 'document.getElementById("htip").hidden');
    const popHtml1 = run(C, 'document.getElementById("htip").innerHTML');
    ok(popHidden1 === false, "点击 ? 后 #htip 应显示");
    has(popHtml1, "调度与公平份额", "#htip 应显示对应微提示标题");
    has(popHtml1, 'href="#/help/overview"', "#htip 应包含跳转抽屉章节的链接");
    ok(run(C, '__tbtn.getAttribute("aria-expanded")') === "true", "打开后按钮 aria-expanded 应为 true");

    // 再次点击同一按钮应关闭
    run(C, "helpTipToggle(__tbtn)");
    ok(run(C, 'document.getElementById("htip").hidden') === true, "再次点击同一 ? 应关闭气泡");
    ok(run(C, '__tbtn.getAttribute("aria-expanded")') === "false", "关闭后按钮 aria-expanded 应恢复 false");

    // 普通用户打开 pool_mode 微提示时，「查看详细说明」应回退到 overview 而非管理员专属 pool
    run(C, `(() => {
      const btn = {dataset: {help: "pool_mode"}, attrs: {}, setAttribute(k, v) { this.attrs[k] = String(v); }, getAttribute(k) { return this.attrs[k]; }};
      helpTipToggle(btn);
    })()`);
    const popHtml2 = run(C, 'document.getElementById("htip").innerHTML');
    has(popHtml2, 'href="#/help/overview"', "普通用户打开 pool_mode 微提示时详细链接应指向 #/help/overview");
    ok(!popHtml2.includes("#/help/pool"), "普通用户微提示不得露出管理员章节 #/help/pool");

    // #htip 内部滚动不得关闭气泡，外部滚动才关闭（Codex 审查回归）
    ok(!ovHtml.includes("var(--acc)"), "overview.html 不得引用未定义变量 var(--acc)，应统一使用 var(--accent)");
    run(C, `(() => {
      for (const h of document.on.scroll || []) h.fn({target: {id: "htip", closest: s => s === "#htip" ? {} : null}});
    })()`);
    ok(run(C, 'document.getElementById("htip").hidden') === false, "#htip 自身滚动不得关闭气泡");
    run(C, `(() => {
      for (const h of document.on.scroll || []) h.fn({target: {id: "main", closest: () => null}});
    })()`);
    ok(run(C, 'document.getElementById("htip").hidden') === true, "背景页面滚动应关闭气泡");
  });
};
