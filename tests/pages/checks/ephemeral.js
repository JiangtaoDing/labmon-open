// 推模式临时主机、个人 Colab 与项目页云盘存储检查。
"use strict";

module.exports = function register(ctx) {
  const {path, J, R, ok, t, ta, BAD, clean, has, ovSrc, RR, EVN, mkCtx, run, ovCtx, pjCtx, el, app, drw, page} = ctx;

  /* ---------- #213 推模式临时主机与云盘存储 ---------- */
  const OVEPH = J("overview_ephemeral.json"), PJEPH = J("project_ephemeral.json");
  t("overview", "推模式临时主机与个人 Colab（#213、#281）：Colab 徽标、已跑 Xh/24h、云盘低余量标红、个人摘要默认隐藏与开启展示、主机页运行时小条", () => {
    const C = ovCtx(OVEPH, RR);
    ok(run(C, 'hostShort({id: "colab-t4-01", ephemeral: true})') === "临时 colab-t4-01", "hostShort 临时前缀");
    const home = page(C, "#/"); clean(home, "ephemeral #/");
    has(home, "Colab · T4");
    has(home, "Colab · TPU v6e-1");
    has(home, "已跑 3.5h / 24h");
    has(home, "已跑 21h / 24h");
    has(home, '<span class="mut">约 1.96 CU/hr</span>', "总览在线临时主机行应直接显示 CU/hr");
    has(home, '<span class="mut">约 2.4 CU/hr</span>', "总览在线 TPU 临时主机行应直接显示 CU/hr");
    has(home, "共跑 0.8h</span> · <span>约 4.82 CU/hr</span>", "总览已释放临时主机折叠行应直接显示 CU/hr");
    ok(!home.includes("我的 Colab"), "未启用 my_colab 时总览完全隐藏个人摘要");
    has(home, "Google Drive 剩 12.4 GiB");
    has(home, 'style="color:var(--bad);font-weight:600"', "云盘 < 1 GiB 标红");
    has(home, "Google Drive 剩 0.6 GiB");
    has(home, "已离线");
    has(home, "已释放的临时主机（1 台）");
    has(home, "任务完成并释放（--unassign）");
    ok(!run(C, 'alertsOf(D.hosts.find(h => h.id === "colab-t4-01"))').some(a => a.msg.includes("worker 不在")), "在线临时主机不报 worker 不在");
    ok(!run(C, 'alertsOf(D.hosts.find(h => h.id === "colab-l4-down"))').some(a => a.msg.includes("labmon worker start")), "离线临时主机不提示 labmon worker start");
    ok(run(C, 'alertsOf(D.hosts.find(h => h.id === "colab-l4-rel")).length') === 0, "已释放临时主机不应产生任何告警");
    // 开启个人 my_colab 且有数据时，主机表上方渲染独立紧凑 .colab-bar（不复用 .strip，避免窄屏底部孤行）
    const withColab = JSON.parse(JSON.stringify(OVEPH));
    withColab.my_colab = {enabled: true, balance: 85.5, rate: 1.96, active: 1, updated: withColab.generated - 120, expire_at: "2026-12-01"};
    const homeC = page(ovCtx(withColab, RR), "#/"); clean(homeC, "ephemeral my_colab #/");
    has(homeC, "我的 Colab"); has(homeC, "85.5 CU"); has(homeC, "1.96 CU/hr"); has(homeC, "活跃 <b>1</b> 台");
    has(homeC, 'class="card colab-bar"'); has(homeC, 'class="colab-hd"'); has(homeC, 'class="colab-stats"'); has(homeC, 'class="colab-stat"');
    has(homeC, 'data-drw="#/colab"', "总览我的 Colab 管理按钮应打开右侧抽屉 #/colab");
    ok(!homeC.includes('class="btn mini-btn colab-act" href="#/me"'), "总览我的 Colab 管理按钮不应再跳转到 #/me");
    ok(!homeC.includes('class="card strip"'), "总览 Colab 摘要条不应再复用 .strip");
    // 主机页：展示紧凑 Colab 运行时信息条（硬件、已跑时长、Drive/本地盘余量、断连续跑提示），隐藏续租/借用/临时指令
    const hp = page(C, "#/host/colab-t4-01"); clean(hp, "ephemeral #/host/colab-t4-01");
    has(hp, "Colab 运行时"); has(hp, "inst-t4-01"); has(hp, "已跑 3.5h / 24h"); has(hp, "约 1.96 CU/hr");
    has(hp, "断连后挂载 Drive"); has(hp, "临时在线"); has(hp, "Google Drive"); has(hp, "Colab 本地盘");
    has(hp, "colab_s1"); ok(!hp.includes("旧队列"), "临时主机任务不应标成旧队列");
    has(hp, "临时主机整卡显存");
    ok(!hp.includes("没有对应进程的显存"), "临时主机有运行中任务时显存条应按任务画彩色段，不得误标灰色无对应进程");
    ok(!hp.includes("续租"), "临时主机页不应出现续租");
    ok(!hp.includes("借用详情"), "临时主机页不应出现借用详情");
    ok(!hp.includes("临时指令"), "临时主机页记录卡不应出现临时指令选项卡");
    ok(!hp.includes("接上原来的项目"), "临时主机页不应出现接上卡");
    const hpLow = page(C, "#/host/colab-t4-02"); clean(hpLow, "ephemeral #/host/colab-t4-02");
    has(hpLow, "低于 1 GiB");
    const hpDown = page(C, "#/host/colab-l4-down"); clean(hpDown, "ephemeral #/host/colab-l4-down");
    has(hpDown, "已离线");
    has(hpDown, "<svg class=\"spark\"", "离线保留期临时主机详情页应展示只读历史小曲线");
    const hpRel = page(C, "#/host/colab-l4-rel"); clean(hpRel, "ephemeral #/host/colab-l4-rel");
    has(hpRel, "已释放"); has(hpRel, "任务完成并释放（--unassign）"); has(hpRel, "共跑 0.8h");
    // 任务详情展示产物目录与临时实例来源
    const det = run(C, '(() => { const h = D.hosts.find(x => x.id === "colab-t4-01"); return jobDetail({...h.status.running[0], h}); })()');
    has(det, "产物目录"); has(det, "/content/drive/MyDrive/labmon/proj-a/runs/colab_s1"); has(det, "proj-a 的临时主机上报");
    // 恶意字符串在临时主机字段里必须全部转义
    const badSnap = JSON.parse(JSON.stringify(OVEPH));
    const bh = badSnap.hosts.find(h => h.id === "colab-t4-01");
    bh.label = "云" + BAD; bh.instance_id = "id" + BAD; bh.accel = "T4" + BAD;
    bh.storage[0].label = "盘" + BAD; bh.storage[0].path = "/drv/" + BAD;
    bh.status.running[0].artifact_dir = "/art/" + BAD;
    const BC = ovCtx(badSnap, RR);
    clean(page(BC, "#/"), "ephemeral evil #/");
    clean(page(BC, "#/host/colab-t4-01"), "ephemeral evil #/host/colab-t4-01");
  });
  ta("overview", "#288 我的 Colab 在线实例聚合、项目下拉一键复制与心跳单向远程停机 UI", async () => {
    const S = JSON.parse(JSON.stringify(OVEPH));
    const calls = [];
    const fakeFetch = async (u, o) => {
      const body = o?.body ? JSON.parse(o.body) : null;
      if (u.startsWith("api/")) calls.push([u, body]);
      if (u === "api/me") return {ok: true, status: 200, json: async () => structuredClone(meUser)};
      if (u === "api/ephemeral/colab-t4-01/stop") {
        return {ok: true, status: 200, json: async () => ({ok: true, host_id: "colab-t4-01", want_stop: true, stop_by: "alice", stop_at: S.generated, msg: "已下发停止指令"})};
      }
      if (u === "api/ephemeral/cleanup") {
        const rem = body?.host_id ? [body.host_id] : ["colab-l4-down", "colab-l4-rel"];
        return {ok: true, status: 200, json: async () => ({ok: true, removed: rem, projects: ["proj-a"], skipped_online: ["colab-t4-01"], msg: "已清理临时主机记录"})};
      }
      return {ok: true, status: 200, json: async () => structuredClone(S)};
    };
    const meUser = {name: "alice", role: "user", role_name: "普通用户", account: true, admin: false, write: true, entry: "public", entry_name: "公网",
                    own: ["proj-a", "proj-b"], hosts: [], scopes: ["read", "project"], token_scopes: ["read", "project"],
                    colab: {enabled: false, balance: 85.5, rate: 1.96, active: 1}};
    const A = mkCtx(ovSrc, S, {hash: "#/me", filename: "overview.js", path: "/pfx/", fetch: fakeFetch, me: meUser});
    A.RR = RR;
    const meHtml = page(A, "#/me");
    clean(meHtml, "#288 我的 Colab 聚合");
    has(meHtml, "本人在线 Colab 实例");
    has(meHtml, "Colab T4 #1"); has(meHtml, "Colab · T4"); has(meHtml, "已跑 3.5h / 24h"); has(meHtml, "约 1.96 CU/hr"); has(meHtml, "Google Drive 剩 12.4/15.0 GiB");
    has(meHtml, "默认关闭 · 1.96 CU/hr");
    has(meHtml, 'href="#/host/colab-t4-01"');
    has(meHtml, 'data-ephstop="open"');
    has(meHtml, 'data-colabproj');
    has(meHtml, "--project proj-a --job");
    has(meHtml, "labmon colab sync");
    // 切换项目下拉应更新一键复制命令中的 --project
    run(A, `ACC.colabProj = "proj-b"; render(false);`);
    has(el(A, "view").innerHTML, "--project proj-b --job");
    // 主机详情页：有写权限在线 Colab 实例显示停止按钮，二次确认后调用 POST api/ephemeral/colab-t4-01/stop 并切换为等待生效禁用态
    const hp = page(A, "#/host/colab-t4-01");
    clean(hp, "#288 主机页停止按钮");
    has(hp, "停止实例");
    run(A, `ephStopAct("open", {host: "colab-t4-01", where: "host"});`);
    has(el(A, "view").innerHTML, "确认停止");
    has(el(A, "view").innerHTML, "google.colab.runtime.unassign()");
    await run(A, `ephStopAct("go", {host: "colab-t4-01", where: "host"})`);
    ok(calls.some(([u]) => u === "api/ephemeral/colab-t4-01/stop"), "应调用 POST api/ephemeral/colab-t4-01/stop");
    has(el(A, "view").innerHTML, "已下发停止，等待下次心跳生效（≤30s）");
    // 离线实例与无写权限用户不显示停止按钮；已结束实例显示清理按钮并经二次确认调用 POST api/ephemeral/cleanup（#366）
    const hpDown = page(A, "#/host/colab-l4-down");
    ok(!hpDown.includes('data-ephstop="open"'), "离线 Colab 实例不应显示停止按钮");
    has(hpDown, 'data-ephclean="open"');
    has(meHtml, "已结束的临时实例");
    has(meHtml, "<span>约 4.82 CU/hr</span>", "我的 Colab 已结束实例行也应显示 CU/hr");
    has(meHtml, 'data-ephclean="open-all"');
    run(A, `ephCleanAct("open", {host: "colab-l4-down", where: "host"});`);
    has(el(A, "view").innerHTML, "确认清理");
    has(el(A, "view").innerHTML, "usage.jsonl");
    await run(A, `ephCleanAct("go", {host: "colab-l4-down", where: "host"})`);
    ok(calls.some(([u, b]) => u === "api/ephemeral/cleanup" && b?.host_id === "colab-l4-down"), "应调用 POST api/ephemeral/cleanup 清理单台");
    ok(!run(A, 'D.hosts.some(h => h.id === "colab-l4-down")'), "清理后应立即从当前 hosts 列表移除");
    // 总览展开「已释放的临时主机」并打开清理确认框时，重绘后折叠块必须保持展开（#366 Codex P2）
    page(A, "#/");
    run(A, `ephCleanAct("open", {host: "colab-l4-rel", where: "home"});`);
    has(el(A, "view").innerHTML, '<details class="dfold" data-fold="ephRel" open>');
    has(el(A, "view").innerHTML, "确认清理");
    const roUser = {...meUser, write: false, own: []};
    const R = mkCtx(ovSrc, JSON.parse(JSON.stringify(OVEPH)), {hash: "#/host/colab-t4-01", filename: "overview.js", me: roUser});
    ok(!page(R, "#/host/colab-t4-01").includes('data-ephstop="open"'), "无项目写权限用户不应显示停止按钮");
    ok(!page(R, "#/host/colab-l4-rel").includes('data-ephclean="open"'), "无项目写权限用户不应显示清理按钮");
  });
  ta("overview", "#364 poll 仅 D.my_colab 变化触发重绘并同步 ME.colab，account 开关保存即时同步 D.my_colab", async () => {
    const S0 = JSON.parse(JSON.stringify(OVEPH));
    S0.my_colab = {enabled: true, balance: 85.5, rate: 1.96, active: 1, updated: S0.generated - 60, expire_at: "2026-12-15"};
    let nextSnap = JSON.parse(JSON.stringify(S0));
    let savedColab = {...S0.my_colab};
    const meUser = {name: "boss", role: "admin", role_name: "管理员", account: true, admin: true, write: true, entry: "lan", entry_name: "内网",
                    own: [], hosts: [], scopes: ["read", "project", "admin"], token_scopes: ["read", "project", "admin"], colab: {...S0.my_colab}};
    const fakeFetch = async (u, o) => {
      const body = o?.body ? JSON.parse(o.body) : null;
      if (u === "overview.json") return {ok: true, status: 200, json: async () => structuredClone(nextSnap)};
      if (u === "api/me") return {ok: true, status: 200, json: async () => ({...structuredClone(meUser), colab: {...savedColab}})};
      if (u === "api/ephemeral/colab") {
        savedColab = {...savedColab, ...body};
        if (savedColab.enabled) nextSnap.my_colab = {...savedColab}; else delete nextSnap.my_colab;
        return {ok: true, status: 200, json: async () => ({ok: true, colab: {...savedColab}})};
      }
      return {ok: true, status: 200, json: async () => ({ok: true})};
    };
    const C = mkCtx(ovSrc, S0, {hash: "#/", filename: "overview.js", fetch: fakeFetch, me: meUser});
    C.RR = RR;
    has(page(C, "#/"), "85.5 CU");
    // 1) D.generated 不变，仅 D.my_colab 更新（模拟 labmon colab sync）：poll() 必须触发重绘并同步 ME.colab
    nextSnap.my_colab = {...S0.my_colab, balance: 71.2, rate: 2.4, active: 2};
    await run(C, "poll()");
    has(el(C, "view").innerHTML, "71.2 CU");
    has(el(C, "view").innerHTML, "2.4 CU/hr");
    ok(run(C, "ME.colab.balance") === 71.2 && run(C, "ME.colab.rate") === 2.4, "poll 应同步更新 ME.colab");
    // 2) 另一端关闭总览摘要（D.my_colab 消失）：poll() 隐藏摘要条且保留 ME.colab 历史余额，仅置 enabled=false
    delete nextSnap.my_colab;
    await run(C, "poll()");
    ok(!el(C, "view").innerHTML.includes("我的 Colab"), "关闭后总览应立即隐藏 Colab 摘要条");
    ok(run(C, "ME.colab.enabled") === false && run(C, "ME.colab.balance") === 71.2, "关闭时应保留 ME.colab 已有余额");
    // 3) 在「我的账号」点击开启总览摘要：不等下次采集，D.my_colab 与 ME.colab 立即同步，切回总览立刻可见
    page(C, "#/me");
    await run(C, `accAct("colab-toggle")`);
    ok(run(C, "D.my_colab?.enabled") === true && run(C, "ME.colab?.enabled") === true, "colab-toggle 后应即时同步 D.my_colab 与 ME.colab");
    has(page(C, "#/"), "我的 Colab");
  });
  ta("overview", "#386 全站统一 CU/hr 速率辅助函数与总览「我的 Colab」右侧抽屉（按需加载、共享交互与即时同步）", async () => {
    const S0 = JSON.parse(JSON.stringify(OVEPH));
    S0.access = {own: ["proj-a", "proj-b"], hosts: [], pools: []};
    S0.my_colab = {enabled: true, balance: 85.5, rate: 1.96, active: 1, updated: S0.generated - 60, expire_at: "2026-12-15"};
    let savedColab = {...S0.my_colab};
    const calls = [];
    const meUser = {name: "alice", role: "user", role_name: "普通用户", account: true, admin: false, write: true, entry: "lan", entry_name: "内网",
                    own: ["proj-a", "proj-b"], hosts: [], scopes: ["read", "project"], token_scopes: ["read", "project"], colab: {...S0.my_colab}};
    const fakeFetch = async (u, o) => {
      const body = o?.body ? JSON.parse(o.body) : null;
      calls.push([u, body]);
      if (u === "api/me") return {ok: true, status: 200, json: async () => ({...structuredClone(meUser), colab: {...savedColab}})};
      if (u === "api/ephemeral/colab") {
        savedColab = {...savedColab, ...body};
        return {ok: true, status: 200, json: async () => ({ok: true, colab: {...savedColab}, msg: "已保存"})};
      }
      if (u === "api/ephemeral/colab-t4-01/stop") {
        const th = S0.hosts.find(x => x.id === "colab-t4-01");
        if (th) th.want_stop = true;
        return {ok: true, status: 200, json: async () => ({ok: true, host_id: "colab-t4-01", want_stop: true, stop_by: "alice", stop_at: S0.generated, msg: "已下发停止指令"})};
      }
      if (u === "api/ephemeral/cleanup") {
        const rem = body?.host_id ? [body.host_id] : ["colab-l4-down", "colab-l4-rel"];
        S0.hosts = S0.hosts.filter(x => !rem.includes(x.id));
        return {ok: true, status: 200, json: async () => ({ok: true, removed: rem, projects: ["proj-a"], skipped_online: ["colab-t4-01"], msg: "已清理临时主机记录"})};
      }
      const nextSnap = JSON.parse(JSON.stringify(S0));
      if (savedColab.enabled) nextSnap.my_colab = {...savedColab}; else delete nextSnap.my_colab;
      return {ok: true, status: 200, json: async () => nextSnap};
    };
    const C = mkCtx(ovSrc, S0, {hash: "#/", filename: "overview.js", fetch: fakeFetch, me: meUser});
    C.RR = RR;
    ok(run(C, 'ephemeralRateText({cu_rate: 1.96})') === "约 1.96 CU/hr", "ephemeralRateText 正常格式化");
    ok(run(C, 'ephemeralRateText({cu_rate: 0})') === "约 0 CU/hr", "ephemeralRateText 0 速率不误判为空");
    ok(run(C, 'ephemeralRateText({})') === "", "ephemeralRateText 缺省返回空串");
    ok(run(C, 'ephemeralRateHtml({cu_rate: 2.4})') === '<span class="mut">约 2.4 CU/hr</span>', "ephemeralRateHtml 正常包裹");
    // 打开总览：管理按钮指向右侧抽屉 #/colab
    const homeHtml = page(C, "#/");
    has(homeHtml, 'data-drw="#/colab"');
    // 打开右侧抽屉 #/colab：停留在总览页，按需加载 /api/me，渲染完整共用主体
    run(C, 'nav("#/colab")');
    await new Promise(r => setTimeout(r, 0));
    ok(calls.some(([u]) => u === "api/me"), "首次打开 #/colab 抽屉应按需请求 api/me");
    ok(run(C, 'DKEY') === "colab:", "抽屉 DKEY 应为 colab:");
    ok(el(C, "drw").classList.contains("on"), "打开 #/colab 后抽屉应展开");
    const drwHtml = el(C, "drwp").innerHTML;
    clean(drwHtml, "#386 #/colab drawer");
    has(drwHtml, "我的 Colab"); has(drwHtml, "关闭总览摘要"); has(drwHtml, 'id="accolabexp"');
    has(drwHtml, "85.5 CU"); has(drwHtml, "约 1.96 CU/hr"); has(drwHtml, "约 4.82 CU/hr");
    has(drwHtml, "google-colab-cli 无头接入"); has(drwHtml, 'data-ephstop="open"'); has(drwHtml, 'data-ephclean="open"');
    // 抽屉内切换开关：即时同步 D.my_colab 并隐藏背景总览 .colab-bar，抽屉保持打开
    await run(C, 'accAct("colab-toggle")');
    ok(!run(C, "D.my_colab"), "抽屉关闭总览摘要后应立即清除 D.my_colab");
    ok(!el(C, "view").innerHTML.includes('class="card colab-bar"'), "背景总览 .colab-bar 应即时隐藏");
    has(el(C, "drwp").innerHTML, "开启总览摘要");
    // 抽屉内停机与清理使用 where="colab"
    run(C, 'ephStopAct("open", {host: "colab-t4-01", where: "colab"})');
    has(el(C, "drwp").innerHTML, "确认停止");
    await run(C, 'ephStopAct("go", {host: "colab-t4-01", where: "colab"})');
    ok(calls.some(([u]) => u === "api/ephemeral/colab-t4-01/stop"), "抽屉内应能发起远程停机");
    has(el(C, "drwp").innerHTML, "已下发停止，等待下次心跳生效（≤30s）");
    run(C, 'ephCleanAct("open", {host: "colab-l4-rel", where: "colab"})');
    has(el(C, "drwp").innerHTML, "确认清理");
    await run(C, 'ephCleanAct("go", {host: "colab-l4-rel", where: "colab"})');
    ok(calls.some(([u, b]) => u === "api/ephemeral/cleanup" && b?.host_id === "colab-l4-rel"), "抽屉内应能清理已结束实例");
    ok(!run(C, 'D.hosts.some(h => h.id === "colab-l4-rel")'), "抽屉内清理后应立即从总览 hosts 移除");
    // 关闭抽屉回到总览
    run(C, "closeDrw()");
    ok(run(C, "DKEY") === null && !el(C, "drw").classList.contains("on"), "closeDrw 应关闭 #/colab 抽屉");
  });
  t("project", "项目页临时主机与云盘存储（#213、#281、#366）：Colab 徽标、已释放与已离线区分、资源卡区隔实验室共享盘与云盘、云盘 < 1 GiB 标红、时间线与明细展示 artifact_dir 及三类告警", () => {
    const C = pjCtx(PJEPH, EVN), h = app(C);
    clean(h, "ephemeral project");
    has(h, "Colab T4 #1"); has(h, "Colab · T4");
    has(h, '<span class="mut sm">约 1.96 CU/hr</span>', "项目页顶部临时主机条目应直接显示 CU/hr");
    has(h, "Colab L4 已释放"); has(h, "已释放");
    has(h, "/content/drive/MyDrive/labmon/proj-a/runs/colab_s1");
    has(h, "临时主机 Colab L4 离线（colab-l4-down）心跳超时离线");
    // 资源卡：第一台实验室主机（srv-a）仍展示共享盘，临时主机展示云盘与本地盘且 < 1 GiB 标红
    const rc = run(C, "resourcesCard()"); clean(rc, "ephemeral resourcesCard");
    has(rc, "Google Drive"); has(rc, "Colab 本地盘"); has(rc, "云盘"); has(rc, "余 0.6 GiB");
    has(rc, "84%", "项目页临时主机资源卡应按 hd.busy 展示滑窗平均 GPU 利用率");
    has(rc, 'style="color:var(--bad)">余 0.6 GiB</span>', "云盘低于 1 GiB 标红");
    // 时间线渲染临时车道不报错
    run(C, "drawTimeline()");
    const tl = el(C, "tlbox").innerHTML; clean(tl, "ephemeral timeline");
    has(tl, "colab_s1");
    // 恶意字符串在项目页临时主机与 artifact_dir 中必须转义
    const badPj = JSON.parse(JSON.stringify(PJEPH));
    badPj.hosts.find(x => x.id === "colab-t4-01").mounts[0].label = "云" + BAD;
    badPj.jobs.find(j => j.id === "colab_s1").artifact_dir = "/p/" + BAD;
    clean(app(pjCtx(badPj, EVN)), "ephemeral evil project");
  });
};
