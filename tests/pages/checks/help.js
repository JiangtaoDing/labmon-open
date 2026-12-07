// 看板两层内嵌使用说明（#456、#757、#769）：问号微提示 helpTip(key) + 角色感知就地抽屉 #/help[/<section>] + 原地按需图文展开与项目页复用。
"use strict";

module.exports = function register(ctx) {
  const {ok, t, ta, text, clean, has, ovSrc, ovHtml, PJ, EVN, OV, mkCtx, pjCtx, run} = ctx;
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

  t("help", "#456/#769 帮助字典自洽、站内路由有效与核心页面全覆盖", () => {
    const C = makeOv({hash: "#/"});
    const secs = run(C, "HELP_SECTIONS");
    const tips = run(C, "HELP_TIPS");
    const deeps = run(C, "HELP_DEEP_SPECS");
    ok(Array.isArray(secs) && secs.length === 7, `HELP_SECTIONS 应包含 4 个普通用户章节与 3 个管理员章节，实际 ${secs.length} 个`);
    const secIds = new Set(secs.map(s => s.id));
    ok(secIds.size === secs.length, "HELP_SECTIONS 中存在重复章节 id");

    // 校验所有微提示定义完整且目标章节/展开规格存在（同时覆盖管理员与普通用户双角色落点）
    const secById = Object.fromEntries(secs.map(s => [s.id, s]));
    for (const [k, v] of Object.entries(tips)) {
      ok(v.title && v.def && Array.isArray(v.pts) && v.pts.length >= 1, `HELP_TIPS.${k} 缺少 title/def/pts`);
      ok(secIds.has(v.sec), `HELP_TIPS.${k}.sec 指向不存在的章节：${v.sec}`);
      if (v.userSec) ok(secIds.has(v.userSec), `HELP_TIPS.${k}.userSec 指向不存在的章节：${v.userSec}`);
      if (v.deep) {
        ok(!!deeps[v.deep], `HELP_TIPS.${k}.deep 指向不存在的展开规格：${v.deep}`);
        for (const sid of [v.sec, v.userSec].filter(Boolean)) {
          ok(v.deep === "full" || (secById[sid]?.deeps || []).includes(v.deep),
            `HELP_TIPS.${k} 的目标章节 ${sid} 缺少展开块 ${v.deep}`);
        }
      }
    }

    // 校验所有章节链接路由均有效、展开规格有效
    for (const s of secs) {
      ok(s.title && s.intro && Array.isArray(s.blocks) && s.blocks.length >= 1, `章节 ${s.id} 内容不完整`);
      for (const dk of s.deeps || []) ok(!!deeps[dk], `章节 ${s.id} 引用了不存在的展开规格：${dk}`);
      for (const [lbl, href] of s.links || []) {
        ok(typeof href === "string" && href.startsWith("#/"), `章节 ${s.id} 链接「${lbl}」必须为站内 hash 路由：${href}`);
        ok(routeValid(C, href), `章节 ${s.id} 链接「${lbl}」指向无效路由：${href}`);
      }
    }

    // 校验核心页面均有对应帮助章节
    const covered = new Set(secs.flatMap(s => s.pages || []));
    for (const pg of ["home", "pool", "log", "hosts:all", "hosts:scm", "hosts:custom", "hosts:colab", "disk", "people", "me"]) {
      ok(covered.has(pg), `核心页面 ${pg} 缺少对应的帮助章节映射`);
    }
  });

  t("help", "#456/#769 管理员视角：原地展开图文块（无 target=_blank 跳 intro.html）、保留底页 BG 与离线降级", () => {
    const C = makeOv({
      hash: "#/hosts/colab",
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
    has(h, 'data-help-deep="colab"', "接入主机/Colab 章节应含原地展开的 Colab 图文块");
    has(h, 'data-help-deep="full"', "帮助抽屉底部应含原地展开的完整架构与算法全集");
    has(h, "展开完整架构、算法与全套图文指南", "底部全集展开文案应准确");
    ok(!h.includes('target="_blank"') && !h.includes('href="intro.html'), "帮助抽屉不得再出现 target=_blank 跳去 intro.html 的按钮");
    has(h, "平台与运维", "管理员应看到平台服务器与自动运维章节");
    has(h, "算力池", "管理员应看到算力池章节");
    has(h, "人员与权限", "管理员应看到人员与公网权限章节");

    // 校验各页签的定向原地展开块与旧书签兼容
    run(C, 'nav("#/help/quickstart")');
    has(drwHtml(C), 'data-help-deep="quick"', "快速开始章节应含 AI 3 步上手图文展开块");
    run(C, 'nav("#/help/colab")');
    has(drwHtml(C), 'data-help-sec="standalone"', "旧书签 #/help/colab 应映射到 standalone");
    has(drwHtml(C), 'data-help-deep="colab"', "旧书签 #/help/colab 应含 Colab 图文展开块");
    run(C, 'nav("#/help/account")');
    has(drwHtml(C), 'data-help-sec="faq"', "旧书签 #/help/account 应映射到 faq");
    has(drwHtml(C), 'data-help-deep="push"', "常见问题章节应含手机推送图文展开块");
    run(C, 'nav("#/help/overview")');
    const ovH = drwHtml(C);
    has(ovH, 'data-help-deep="arch"', "看懂排队与状态应含整体架构图文展开块");
    has(ovH, 'data-help-deep="algo"', "看懂排队与状态应含调度与算法原理展开块");
    run(C, 'nav("#/help/pool")');
    has(drwHtml(C), 'data-help-deep="algo"', "管理员算力池章节应含算法原理展开块以匹配 pool_mode 微提示");
    run(C, `(() => {
      const btn = {dataset: {help: "pool_mode"}, isConnected: true, attrs: {}, setAttribute(a, v) { this.attrs[a] = String(v); }, getAttribute(a) { return this.attrs[a]; }};
      helpTipToggle(btn);
    })()`);
    const admPoolPop = run(C, 'document.getElementById("htip").innerHTML');
    has(admPoolPop, 'href="#/help/pool"', "管理员打开 pool_mode 微提示应指向 #/help/pool");
    has(admPoolPop, 'data-help-deep="algo"', "管理员打开 pool_mode 微提示应联动展开 algo");
    run(C, "helpTipClose()");

    // 关闭抽屉应回到 Colab 底页
    run(C, "closeDrw()");
    ok(C.location.hash === "#/hosts/colab", `关闭帮助抽屉后应回到原底页，实际为 ${C.location.hash}`);

    // 离线快照模式：不输出外链，展开时展示清晰降级提示
    const off = makeOv({hash: "#/help/overview", protocol: "file:"});
    const offH = drwHtml(off);
    ok(!offH.includes('href="intro.html'), "离线快照预览不应输出 intro.html 外链");
    run(off, `(() => {
      const body = {dataset: {}, innerHTML: ""};
      const det = {open: true, isConnected: true, dataset: {helpDeep: "algo"}, querySelector: () => body};
      globalThis.__offBody = body;
      helpDeepOnToggle(det);
    })()`);
    has(run(off, "__offBody.innerHTML"), "离线快照模式无法按需拉取图文指南", "离线快照展开应显示清晰降级提示");

    // 逐个渲染所有章节确认零报错、零外链
    const secs = run(C, "HELP_SECTIONS");
    for (const s of secs) {
      run(C, `nav("#/help/${s.id}")`);
      const sh = drwHtml(C);
      clean(sh, `#/help/${s.id}`);
      has(sh, `data-help-sec="${s.id}"`, `打开 #/help/${s.id} 应定位到对应章节`);
      has(sh, s.title, `#/help/${s.id} 应渲染章节标题`);
      ok(!sh.includes('target="_blank"'), `#/help/${s.id} 不得出现 target=_blank 外链`);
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
      "#/hosts/scm/auto", "#/hosts/scm/renew", "#/people", "#/pool/new",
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

  t("help", "#456/#769 微提示 helpTip 渲染、全站新增 key 与项目页 page.html 复用", () => {
    const userMe = {
      name: "ALICE", role: "user", role_name: "成员", entry: "lan", entry_name: "内网",
      admin: false, write: true, ops: false, account: true, scopes: ["read", "write"],
      own: ["proj-a"], hosts: ["srv-a"], pools: ["pool-a"], pool_member: true,
    };
    const C = makeOv({hash: "#/", live: true, me: userMe});
    const btnHtml = run(C, 'helpTip("sched")');
    has(btnHtml, 'data-help="sched"', "helpTip 应输出 data-help 属性");
    has(btnHtml, 'aria-expanded="false"', "helpTip 默认 aria-expanded 应为 false");

    // 模拟点击打开微提示气泡（带 data-help-deep 联动）
    run(C, `(() => {
      const btn = {dataset: {help: "sched"}, attrs: {}, setAttribute(k, v) { this.attrs[k] = String(v); }, getAttribute(k) { return this.attrs[k]; }};
      globalThis.__tbtn = btn;
      helpTipToggle(btn);
    })()`);
    const popHidden1 = run(C, 'document.getElementById("htip").hidden');
    const popHtml1 = run(C, 'document.getElementById("htip").innerHTML');
    ok(popHidden1 === false, "点击 ? 后 #htip 应显示");
    has(popHtml1, "公平份额怎么决定谁先跑", "#htip 应显示对应微提示标题");
    has(popHtml1, 'href="#/help/overview"', "#htip 应包含跳转抽屉章节的链接");
    has(popHtml1, 'data-help-deep="algo"', "带 deep 的微提示应附带 data-help-deep 联动属性");
    has(popHtml1, "查看图文步骤 →", "带 deep 的微提示应显示「查看图文步骤 →」");
    ok(run(C, '__tbtn.getAttribute("aria-expanded")') === "true", "打开后按钮 aria-expanded 应为 true");

    // 再次点击同一按钮应关闭
    run(C, "helpTipToggle(__tbtn)");
    ok(run(C, 'document.getElementById("htip").hidden') === true, "再次点击同一 ? 应关闭气泡");
    ok(run(C, '__tbtn.getAttribute("aria-expanded")') === "false", "关闭后按钮 aria-expanded 应恢复 false");

    // 普通用户打开 pool_mode / disk_overview / scm_renew 微提示时，「查看详细说明」应回退到 overview 而非管理员章节
    for (const k of ["pool_mode", "disk_overview", "scm_renew", "proj_owner"]) {
      run(C, `(() => {
        const btn = {dataset: {help: ${JSON.stringify(k)}}, attrs: {}, setAttribute(a, v) { this.attrs[a] = String(v); }, getAttribute(a) { return this.attrs[a]; }};
        helpTipToggle(btn);
      })()`);
      const popH = run(C, 'document.getElementById("htip").innerHTML');
      has(popH, 'href="#/help/overview"', `普通用户打开 ${k} 微提示时详细链接应指向 #/help/overview`);
      ok(!popH.includes("#/help/pool") && !popH.includes("#/help/scm") && !popH.includes("#/help/people"), `普通用户微提示 ${k} 不得露出管理员章节`);
    }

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

    // 总览页与项目页应挂上新增 ? 微提示按钮
    const homeHtml = C.document.getElementById("view").innerHTML;
    has(homeHtml, 'data-help="home_hosts"', "总览页主机卡片应包含 home_hosts 微提示");
    has(homeHtml, 'data-help="home_tl"', "总览页任务卡应包含 home_tl 微提示");

    // 项目页（page.html）复用 common.js 微提示引擎，能正常渲染与点击开关
    const P = pjCtx(PJ, EVN);
    const appHtml = P.document.getElementById("app").innerHTML;
    has(appHtml, 'data-help="p_tl"', "项目页时间线应包含 p_tl 微提示");
    has(appHtml, 'data-help="p_groups"', "项目页计划项应包含 p_groups 微提示");
    has(appHtml, 'data-help="p_running"', "项目页运行中应包含 p_running 微提示");
    run(P, `(() => {
      const btn = {dataset: {help: "p_tl"}, attrs: {}, setAttribute(a, v) { this.attrs[a] = String(v); }, getAttribute(a) { return this.attrs[a]; }};
      globalThis.__pbtn = btn;
      helpTipToggle(btn);
    })()`);
    ok(run(P, 'document.getElementById("htip").hidden') === false, "项目页点击 ? 后 #htip 应显示");
    has(run(P, 'document.getElementById("htip").innerHTML'), "时间线「按车道 / 按主机」与依赖线", "项目页 #htip 应显示对应标题");
    run(P, "helpTipToggle(__pbtn)");
    ok(run(P, 'document.getElementById("htip").hidden') === true, "项目页再次点击 ? 应关闭气泡");

    // 推送配置弹窗（pushSec）应包含 Bark / ntfy 分步拿值指引与直达图文步骤链接（#769）
    const M = makeOv({hash: "#/me/push", live: true, me: userMe});
    run(M, `(() => {
      ACC.at.me = Date.now();
      ACC.me = {...ME, push: {set: false, cats: PUSH_CATS_DEF.filter(c => !c.admin)}};
      POP = {k: "acc-push", id: ME.name, kind: "bark", mute: new Set()};
      render(false);
    })()`);
    const barkHtml = M.document.getElementById("view").innerHTML;
    has(barkHtml, 'data-push-guide="bark"', "Bark 模式应渲染分步拿值指引块");
    has(barkHtml, "https://api.day.app/AbCdEf123456/", "Bark 指引应给出直观示例 URL");
    has(barkHtml, 'data-help-deep="push"', "推送指引块应附带自动展开图文步骤的链接");
    run(M, `(() => { POP.kind = "ntfy"; render(false); })()`);
    const ntfyHtml = M.document.getElementById("view").innerHTML;
    has(ntfyHtml, 'data-push-guide="ntfy"', "切到 ntfy 模式应实时切换为 ntfy 拿值指引");
    has(ntfyHtml, "labmon-alice-9x4k", "ntfy 指引应给出随机主题名示例");
  });

  ta("help", "#769 按需拉取 intro.html、内存缓存复用、失败重试与主题同步", async () => {
    const C = makeOv({hash: "#/help/overview", live: true});
    const fakeIntro = '<style>:root,.intro-embed{--ink:#111}</style><div class="wrap"><section id="what"><h2>它是什么</h2></section><section id="parts"><h2>各部分怎么配合</h2><svg></svg></section><section id="algos"><h2>调度与算法原理</h2><div class="algo" id="a-place"><h3>准入</h3></div></section></div>';
    run(C, `(() => {
      globalThis.__calls = 0;
      globalThis.__failOnce = true;
      globalThis.api = async (url) => {
        globalThis.__calls++;
        if (url !== "intro.html") throw new Error("unexpected url: " + url);
        if (globalThis.__failOnce) { globalThis.__failOnce = false; return {ok: false, status: 503, text: async () => ""}; }
        return {ok: true, status: 200, text: async () => ${JSON.stringify(fakeIntro)}};
      };
      globalThis.__body1 = {dataset: {}, innerHTML: ""};
      globalThis.__det1 = {open: true, isConnected: true, dataset: {helpDeep: "arch"}, querySelector: () => globalThis.__body1};
      globalThis.__body2 = {dataset: {}, innerHTML: ""};
      globalThis.__det2 = {open: true, isConnected: true, dataset: {helpDeep: "algo"}, querySelector: () => globalThis.__body2};
    })()`);

    // 首次展开失败：应显示重试按钮且不污染缓存
    await run(C, "helpDeepLoad(__det1)");
    ok(run(C, "__calls") === 1, "首次展开应发起 1 次 intro.html 请求");
    has(run(C, "__body1.innerHTML"), "data-help-deep-retry", "加载失败应提供重试按钮");

    // 点击重试成功：加载内容并写入内存缓存
    await run(C, "helpDeepLoad(__det1, {retry: true})");
    ok(run(C, "__calls") === 2, "重试应再发起 1 次请求");
    has(run(C, "__body1.innerHTML"), "各部分怎么配合", "重试成功后应挂载图文内容");

    // 展开第二个块：直接复用内存缓存，不再发起网络请求
    await run(C, "helpDeepLoad(__det2)");
    ok(run(C, "__calls") === 2, "同会话展开第二个图文块应命中内存缓存、零额外请求");
    has(run(C, "__body2.innerHTML"), "调度与算法原理", "第二个图文块应直接渲染缓存内容");
  });

  t("help", "#769 全站抽屉返回栈 DSTACK、帮助内切页签不丢来路与跨跳保留草稿", () => {
    const C = makeOv({
      hash: "#/",
      live: true,
      me: {name: "ADMIN", role: "admin", role_name: "管理员", entry: "lan", entry_name: "内网", admin: true, write: true, ops: true, account: true, scopes: ["read", "write", "admin"], own: [], hosts: []},
    });
    // 1. 接入主机（#/ext/new）→ 填写草稿 → 跳去帮助（#/help/standalone）→ 切页签（#/help/faq）→ 返回接入主机且草稿保留
    run(C, 'nav("#/ext/new")');
    run(C, 'EXT.form.id = "my-draft-host"; EXT.manualOpen = true;');
    run(C, 'nav("#/help/standalone")');
    const h1 = drwHtml(C);
    has(h1, 'data-dback', "从接入主机跳去帮助应显示返回按钮");
    has(h1, "返回接入主机", "返回按钮应明确标出「返回接入主机」");
    run(C, 'nav("#/help/faq")');
    const h2 = drwHtml(C);
    has(h2, "返回接入主机", "在帮助抽屉内切换页签不应丢失原来源抽屉");
    run(C, '(() => { const h = DSTACK.pop(); nav(h, false, {back: true}); })()');
    ok(C.location.hash === "#/ext/new", `点返回应回到 #/ext/new，实际为 ${C.location.hash}`);
    ok(run(C, 'EXT?.form?.id') === "my-draft-host", "从帮助返回接入主机后，未提交草稿应保留");
    ok(run(C, 'EXT?.manualOpen') === true, "从帮助返回接入主机后，手动表单展开状态应保留");

    // 2. 新项目抽屉（#/project/new）→ 跳去帮助（#/help/quickstart）→ 显示「返回新项目」
    run(C, 'nav("#/project/new", true)');
    run(C, 'nav("#/help/quickstart")');
    has(drwHtml(C), "返回新项目", "从新项目抽屉跳去帮助应显示「返回新项目」");

    // 3. 顶层导航打开帮助或关闭抽屉时清空 DSTACK 与暂存草稿
    run(C, 'nav("#/help/faq", true)');
    ok(!drwHtml(C).includes("data-dback"), "从顶层侧栏打开帮助抽屉不应显示返回按钮");
    ok(run(C, "EXT === null"), "离开接入主机且不再保留来路时应清理 EXT 草稿");

    // 4. 普通页面（#/me/push）跳去帮助再关闭，回到 #/me/push
    const M2 = makeOv({hash: "#/me/push", live: true, me: {name: "ADMIN", role: "admin", role_name: "管理员", entry: "lan", entry_name: "内网", admin: true, write: true, ops: true, account: true, scopes: ["read", "write", "admin"], own: [], hosts: []}});
    run(M2, 'nav("#/help/faq")');
    ok(!drwHtml(M2).includes("data-dback"), "从普通页面跳去帮助不应显示抽屉返回按钮");
    run(M2, "closeDrw()");
    ok(M2.location.hash === "#/me/push", `从 #/me/push 打开帮助后关闭应回到 #/me/push，实际为 ${M2.location.hash}`);

    // 5. dBackLabel 覆盖所有抽屉类型（含 auto / help / ext 共享设置）
    ok(run(C, 'dBackLabel("#/hosts/scm/auto")') === "自动运维", "dBackLabel 应覆盖 auto");
    ok(run(C, 'dBackLabel("#/help/faq")') === "使用说明", "dBackLabel 应覆盖 help");
    ok(run(C, 'dBackLabel("#/ext/new")') === "接入主机", "dBackLabel 应覆盖接入主机");
    ok(run(C, 'dBackLabel(DH.extShare("h1"))') === "共享设置", "dBackLabel 应覆盖共享设置");
    ok(run(C, 'dBackLabel(DH.homeCustom())') === "自定义总览", "dBackLabel 应覆盖自定义总览");
  });

  t("help", "#769 Codex P2 回归：iframe 可见视口 viewBand() 定位与 HELP_SHADOWS 卸载释放", () => {
    // 1. 窄屏 iframe 被 frameFit() 撑到 3000px 高、外层可见区为 1000..1600px，按钮在 1546..1570px 时，180px 气泡必须落在上方可见区内
    const P = pjCtx(PJ, EVN);
    const placed = run(P, `(() => {
      window.innerWidth = 375;
      window.innerHeight = 3000;
      window.frameElement = {getBoundingClientRect: () => ({top: -1000})};
      globalThis.parent = {innerHeight: 600};
      const pop = document.getElementById("htip");
      pop.offsetHeight = 180;
      const btn = {
        dataset: {help: "p_tl"}, isConnected: true, attrs: {},
        setAttribute(k, v) { this.attrs[k] = String(v); },
        getAttribute(k) { return this.attrs[k]; },
        getBoundingClientRect: () => ({left: 100, right: 118, top: 1546, bottom: 1570}),
      };
      helpTipToggle(btn);
      return {top: parseInt(pop.style.top, 10), maxH: parseInt(pop.style.maxHeight, 10)};
    })()`);
    ok(placed.top >= 1010 && placed.top + 180 <= 1590, `iframe 可见区 1000..1600 内气泡应放在按钮上方，实际 top=${placed.top}`);
    ok(placed.maxH === 580, `气泡 maxHeight 应按 viewBand 可见高度限制为 580px，实际 ${placed.maxH}`);

    // 2. HELP_SHADOWS 在卸载/切章节/重挂载时立即清理已断开节点，不依赖主题切换
    const C = makeOv({hash: "#/help/overview", live: true});
    const sz = run(C, `(() => {
      HELP_SHADOWS.clear();
      const stale1 = {isConnected: false, setAttribute() {}};
      const stale2 = {isConnected: false, setAttribute() {}};
      const live1 = {isConnected: true, setAttribute() {}};
      HELP_SHADOWS.add(stale1); HELP_SHADOWS.add(stale2); HELP_SHADOWS.add(live1);
      helpDrawer("faq");
      return {afterSwitch: HELP_SHADOWS.size, hasLive: HELP_SHADOWS.has(live1)};
    })()`);
    ok(sz.afterSwitch === 1 && sz.hasLive, `切换章节后应仅保留已连接节点，实际 size=${sz.afterSwitch}`);
  });
};
