// 推模式临时主机、个人 Colab 与项目页云盘存储检查。
"use strict";

module.exports = function register(ctx) {
  const {path, J, R, ok, t, ta, BAD, clean, has, ovSrc, OV, ADMIN_ME, RR, EVN, mkCtx, run, ovCtx, pjCtx, el, app, drw, page} = ctx;

  /* ---------- #213 推模式临时主机与云盘存储 ---------- */
  const OVEPH = J("overview_ephemeral.json"), PJEPH = J("project_ephemeral.json");
  t("overview", "推模式临时主机与个人 Colab（#213、#281）：Colab 徽标、已跑 Xh/24h、云盘低余量标红、个人摘要默认隐藏与开启展示、主机页运行时小条", () => {
    const C = ovCtx(OVEPH, RR);
    ok(run(C, 'hostShort({id: "colab-t4-01", caps: {source: "ephemeral", link: "push"}})') === "临时 colab-t4-01", "hostShort 临时前缀");
    const home = page(C, "#/"); clean(home, "ephemeral #/");
    has(home, ">临时实例</span>");
    ok(!home.includes(">限时计费</span>"), "总览紧凑行对 Colab 仅保留最多 1 个主类标识，不平铺冗余能力胶囊（#833）");
    has(run(C, 'hostCard(D.hosts.find(isEphemeralHost), {mode: "colab"})'), ">限时计费</span>", "卡片模式下仍保留完整「限时计费」能力胶囊");
    has(home, "T4");
    has(home, "TPU v6e-1");
    has(home, "剩 20.5 小时");
    has(home, '<span class="mut">约 1.96 CU/hr</span>', "总览在线临时主机行应直接显示 CU/hr");
    has(home, '<span class="mut">约 2.4 CU/hr</span>', "总览在线 TPU 临时主机行应直接显示 CU/hr");
    has(home, "共跑 0.8h</span> · <span>约 4.82 CU/hr</span>", "总览刚结束临时实例行应直接显示 CU/hr");
    ok(!home.includes('class="card colab-bar"') && !home.includes("<b>我的 Colab</b>"), "从未用过 Colab（无 my_colab）时总览完全隐藏个人摘要");
    has(home, "Google Drive 剩 12.4G");
    has(home, 'style="color:var(--bad);font-weight:600"', "云盘 < 1 GiB 标红");
    has(home, "剩 0.6G");
    // #677：已结束的实例不是主机——主机墙、侧栏、时间线、主机链接里都没有；只在卡片墙下面留「刚结束的临时实例」，主名是规格
    ok(!home.includes("已释放的临时主机"), "总览不应再有「已释放的临时主机」折叠");
    has(home, "刚结束的临时实例（2 个）");
    has(home, '<details class="dfold" data-fold="ephEnd" open>', "有中断任务的记录时折叠默认展开");
    has(home, "<b ", "规格名带悬停"); has(home, "L4 高内存"); has(home, "意外掉线"); has(home, "中断的任务：colab_lost_1");
    has(home, "任务完成并释放（--unassign）");
    has(home, "L4 高内存（已关闭）", "最近完成的任务里，已关闭实例的主机列写规格");
    for (const id of ["colab-l4-down", "colab-l4-rel"]) {
      ok(!run(C, `D.hosts.some(h => h.id === ${JSON.stringify(id)})`), `${id} 不应在 hosts 里`);
      ok(!home.includes(`href="#/host/${id}"`), `总览不应再链到已结束实例 ${id} 的主机页`);
      ok(!home.includes(`Colab L4 ${id === "colab-l4-down" ? "离线" : "已释放"}`), `已结束实例 ${id} 的主机名不应作主名出现`);
    }
    ok(!run(C, 'alertsOf(D.hosts.find(h => h.id === "colab-t4-01"))').some(a => a.msg.includes("worker 不在")), "在线临时主机不报 worker 不在");
    const al = run(C, "allAlerts()");
    ok(al.some(a => a.includes("L4 高内存 临时实例") && a.includes("意外掉线")), "中断了任务的已结束实例仍要提示意外掉线");
    ok(!al.some(a => a.includes("labmon worker start")), "已结束实例不提示 labmon worker start");
    ok(al.filter(a => a.includes("临时实例")).length === 1, "正常释放的实例不产生告警");
    // 用过 Colab（快照带 my_colab，无需 enabled 字段）时，主机表上方自动渲染独立紧凑 .colab-bar（不复用 .strip，避免窄屏底部孤行）
    const withColab = JSON.parse(JSON.stringify(OVEPH));
    withColab.my_colab = {balance: 85.5, rate: 1.96, active: 1, updated: withColab.generated - 120, expire_at: "2026-12-01"};
    const homeC = page(ovCtx(withColab, RR), "#/"); clean(homeC, "ephemeral my_colab #/");
    has(homeC, "我的 Colab"); has(homeC, "85.5 CU"); has(homeC, "1.96 CU/hr"); has(homeC, "活跃 <b>1</b> 台");
    has(homeC, 'class="card colab-bar"'); has(homeC, 'class="colab-hd"'); has(homeC, 'class="colab-stats"'); has(homeC, 'class="colab-stat"');
    has(homeC, 'data-drw="#/colab"', "总览我的 Colab 管理按钮应打开右侧抽屉 #/colab");
    ok(!homeC.includes('class="btn mini-btn colab-act" href="#/me"'), "总览我的 Colab 管理按钮不应再跳转到 #/me");
    ok(!homeC.includes('class="card strip"'), "总览 Colab 摘要条不应再复用 .strip");
    // 主机页：复用唯一主机卡展示硬件、已跑时长、Drive/本地盘余量、个人付费不计份额说明，隐藏续租/借用/临时指令
    const hp = page(C, "#/host/colab-t4-01"); clean(hp, "ephemeral #/host/colab-t4-01");
    has(hp, "inst-t4-01"); has(hp, "已跑 3.5h / 24h"); has(hp, "约 1.96 CU/hr"); has(hp, "个人付费算力，不计入组内份额");
    ok(!hp.includes("--resume") && !hp.includes("--unassign"), "临时主机在线态卡片不应再显示 --resume / --unassign"); has(hp, ">在跑</span>"); has(hp, "Google Drive"); has(hp, "Colab 本地盘");
    has(hp, "colab_s1"); ok(!hp.includes("旧队列"), "临时主机任务不应标成旧队列");
    has(hp, "临时主机整卡显存");
    ok(!hp.includes("没有对应进程的显存"), "临时主机有运行中任务时显存条应按任务画彩色段，不得误标灰色无对应进程");
    ok(!hp.includes("续租"), "临时主机页不应出现续租");
    ok(!hp.includes("借用详情"), "临时主机页不应出现借用详情");
    ok(!hp.includes("临时指令"), "临时主机页记录卡不应出现临时指令选项卡");
    ok(!hp.includes("接上原来的项目"), "临时主机页不应出现接上卡");
    const hpLow = page(C, "#/host/colab-t4-02"); clean(hpLow, "ephemeral #/host/colab-t4-02");
    has(hpLow, "低于 1 GiB");
    // 旧的主机地址（#677）：已结束实例给一张说明卡，不再渲染主机页（没有曲线、任务表与停止按钮）
    const hpDown = page(C, "#/host/colab-l4-down"); clean(hpDown, "ephemeral #/host/colab-l4-down");
    has(hpDown, "这台临时实例已结束"); has(hpDown, "L4 高内存"); has(hpDown, "意外掉线"); has(hpDown, "中断的任务：colab_lost_1");
    has(hpDown, "/content/drive/MyDrive/labmon/proj-a/runs/colab_lost_1"); has(hpDown, "我的 Colab → 近期使用情况");
    ok(!hpDown.includes("<svg class=\"spark\"") && !hpDown.includes("Colab 运行时"), "已结束实例不再渲染主机页");
    const hpRel = page(C, "#/host/colab-l4-rel"); clean(hpRel, "ephemeral #/host/colab-l4-rel");
    has(hpRel, "这台临时实例已结束"); has(hpRel, ">已释放</span>"); has(hpRel, "任务完成并释放（--unassign）"); has(hpRel, "共跑 0.8h");
    ok(!hpRel.includes("worker 不在") && !hpRel.includes("b-bad"), "已释放临时实例必须渲染中性「已释放」徽标，不得退化为红色「worker 不在」");
    has(page(C, "#/host/no-such"), "没有这台主机");
    // 任务详情展示产物目录与临时实例来源
    const det = run(C, '(() => { const h = D.hosts.find(x => x.id === "colab-t4-01"); return jobDetail({...h.status.running[0], h}); })()');
    has(det, "产物目录"); has(det, "/content/drive/MyDrive/labmon/proj-a/runs/colab_s1"); has(det, "proj-a 的临时主机上报");
    // 恶意字符串在临时主机字段里必须全部转义
    const badSnap = JSON.parse(JSON.stringify(OVEPH));
    const bh = badSnap.hosts.find(h => h.id === "colab-t4-01");
    bh.label = "云" + BAD; bh.instance_id = "id" + BAD; bh.accel = "T4" + BAD;
    bh.storage[0].label = "盘" + BAD; bh.storage[0].path = "/drv/" + BAD;
    bh.status.running[0].artifact_dir = "/art/" + BAD;
    const be = badSnap.ephemeral_ended[0];
    be.spec = "L4" + BAD; be.project = "p" + BAD; be.error = "err" + BAD; be.release_reason = "r" + BAD; be.instance_id = "i" + BAD;
    be.lost_jobs[0].id = "j" + BAD; be.lost_jobs[0].artifact_dir = "/a/" + BAD; be.done[0].name = "n" + BAD;
    const BC = ovCtx(badSnap, RR);
    clean(page(BC, "#/host/colab-l4-down"), "ephemeral evil ended card");
    clean(page(BC, "#/"), "ephemeral evil #/");
    clean(page(BC, "#/host/colab-t4-01"), "ephemeral evil #/host/colab-t4-01");
  });
  t("overview", "#695/#740 推模式单任务临时实例用量口径：独占整台/整卡直报，小值写 <0.1，基本没用 GPU 直说并展示滑窗", () => {
    // 1) 正常 GPU 训练任务：用量口径写整台容器、整卡；GPU 活动写所用卡近 10 分钟、1 小时
    const C0 = ovCtx(OVEPH, RR);
    const d0 = run(C0, '(() => { const h = D.hosts.find(x => x.id === "colab-t4-01"); return jobDetail({...h.status.running[0], h}); })()');
    has(d0, "这一路独自在这台实例上跑"); has(d0, "所用卡近 10 分钟平均 86.0%、近 1 小时 84.0%"); ok(!d0.includes("基本没用 GPU"), "运行期平均 85% 不该说没用 GPU");
    // 2) 低 GPU 利用率 I/O 任务（平均 0.2%、0.02 核）：小值写 <0.1，GPU 活动直说「这一路基本没用 GPU」
    const S = JSON.parse(JSON.stringify(OVEPH));
    const h = S.hosts.find(x => x.id === "colab-t4-01"), st = h.status, g = st.info.gpus[0];
    g.used = 337.0; g.free = g.total - 337.0; g.util = 0.0;
    st.info.cpu_used = 0.02; st.info.mem.used = 3.0; st.info.mem.anon = 3.0;
    st.gpu_busy[g.uuid] = {now: 0.0, m10: 0.3, h1: 0.2, cov: 1800};
    st.running[0].use = {t: S.generated - 12, nproc: null, ram: 3.0, ram_peak: 3.1, vram: 337.0, vram_peak: 337.0, cores: 0.02, util_mean: 0.2};
    const C = ovCtx(S, RR), hp = page(C, "#/host/colab-t4-01"); clean(hp, "ephemeral low-gpu #/host/colab-t4-01");
    has(hp, "&lt;0.1", "小于 0.1 核应写 <0.1");
    const gs = run(C, '(() => { const hh = D.hosts.find(x => x.id === "colab-t4-01"); return gpuSegs(hh, hh.status.info.gpus[0]).segs; })()');
    ok(gs.length === 1 && gs[0].label === "colab_s1", "单任务显存条画单任务名：" + JSON.stringify(gs));
    const d = run(C, '(() => { const hh = D.hosts.find(x => x.id === "colab-t4-01"); return jobDetail({...hh.status.running[0], h: hh}); })()');
    has(d, "这一路独自在这台实例上跑");
    has(d, "这一路基本没用 GPU：运行期平均 0.2%，峰值显存 0.3 GiB");
    has(d, "近 10 分钟内用过 GPU");
  });
  ta("overview", "#288/#395 我的 Colab 在线实例聚合、近期使用情况图表与心跳单向远程停机 UI", async () => {
    const S = JSON.parse(JSON.stringify(OVEPH));
    const usage7 = structuredClone(S.ephemeral_usage);
    const usage30 = {
      ...structuredClone(usage7),
      days: 30, total_gpu_hours: 14.5, total_cu: 28.4, unrated_hours: 1.5,
      jobs_done: 7, jobs_failed: 2, jobs_running: 1, total_hours: 15.5,
      daily: Array.from({length: 30}, (_, i) => ({
        date: `2026-11-${String((i % 28) + 1).padStart(2, "0")}`,
        label: `11-${String((i % 28) + 1).padStart(2, "0")}`,
        gpu_hours: i === 29 ? 2.5 : (i % 6 === 0 ? 1.0 : 0.0),
        cu: i === 29 ? 4.9 : (i % 6 === 0 ? 1.96 : 0.0),
        unrated_hours: i === 5 ? 1.5 : 0.0,
        jobs: i === 29 ? 2 : (i % 6 === 0 ? 1 : 0),
      })),
    };
    const calls = [];
    const fakeFetch = async (u, o) => {
      const body = o?.body ? JSON.parse(o.body) : null;
      if (u.startsWith("api/")) calls.push([u, body]);
      if (u === "api/me") return {ok: true, status: 200, json: async () => structuredClone(meUser)};
      if (u === "api/ephemeral/usage?days=7") return {ok: true, status: 200, json: async () => structuredClone(usage7)};
      if (u === "api/ephemeral/usage?days=30") return {ok: true, status: 200, json: async () => structuredClone(usage30)};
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
                    colab: {balance: 85.5, rate: 1.96, active: 1}};
    const A = mkCtx(ovSrc, S, {hash: "#/hosts/colab", filename: "overview.js", path: "/pfx/", fetch: fakeFetch, me: meUser});
    A.RR = RR;
    page(A, "#/hosts/colab");
    await new Promise(r => setTimeout(r, 0));
    const meHtml = el(A, "view").innerHTML;
    clean(meHtml, "#288/#395 我的 Colab 聚合与近期用量");
    has(meHtml, "本人在线 Colab 实例");
    has(meHtml, "个人付费算力，不计入组内份额");
    has(meHtml, 'data-hcard="colab"', "我的 Colab 必须复用唯一主机卡组件 hostCard");
    has(meHtml, "Colab T4 #1"); has(meHtml, ">临时实例</span>"); has(meHtml, "约 1.96 CU/hr"); has(meHtml, "Google Drive 剩 12.4G");
    has(meHtml, "剩 85.5 CU · 1.96 CU/hr");
    has(meHtml, 'data-go="#/host-drw/colab-t4-01"');
    has(meHtml, 'data-ephstop="open"');
    // #395：彻底移除无头 CLI 接入命令块，原地替换为近期使用情况图表与实例明细
    ok(!meHtml.includes("google-colab-cli 无头接入"), "我的 Colab 不应再显示 google-colab-cli 无头接入命令块");
    ok(!meHtml.includes("data-colabproj"), "不应再有 Colab 接入项目下拉");
    ok(!meHtml.includes("api/client/ephemeral.py"), "不应再在我的 Colab 放 labmon_ephemeral.py 下载按钮");
    has(meHtml, "近期使用情况");
    has(meHtml, "近 7 天"); has(meHtml, "近 30 天");
    has(meHtml, "6.5</b> 卡·时"); has(meHtml, "14.8</b> CU"); has(meHtml, "另 0.5 卡·时未计入速率");
    has(meHtml, 'class="colab-usage-chart"');
    has(meHtml, 'class="colab-bar-fill"');
    ok(!meHtml.includes('class="colab-usage-svg"'), "柱状图应改用纯 CSS Flex 实现，不再使用等比拉伸 SVG");
    // #677：用量明细按规格一行，下一行列各项目用了多久、多少 CU；不再按实例名列
    has(meHtml, 'class="ulist colab-usage-specs"'); has(meHtml, "规格 <b>2</b> 种"); has(meHtml, "实例运行 <b>7</b> 小时");
    has(meHtml, "<b>T4</b> <span class=\"badge b-ok\">在线 1 台</span>"); has(meHtml, "<b>L4 高内存</b>");
    has(meHtml, "proj-b</a> 2 小时 · 约 4 CU"); has(meHtml, "约 4.82 CU（另 0.5 小时未计速率）");
    ok(!meHtml.includes("colab-usage-insts"), "用量不应再按实例列");
    ok(calls.some(([u]) => u === "api/ephemeral/usage?days=7"), "进入我的 Colab 应自动请求近 7 天用量");
    // 切换近 30 天应请求 api/ephemeral/usage?days=30 并刷新汇总与柱状图
    await run(A, `accAct("colab-days", {days: "30"})`);
    await new Promise(r => setTimeout(r, 0));
    ok(calls.some(([u]) => u === "api/ephemeral/usage?days=30"), "切换近 30 天应请求 api/ephemeral/usage?days=30");
    has(el(A, "view").innerHTML, "14.5</b> 卡·时");
    has(el(A, "view").innerHTML, "28.4</b> CU");
    // 恶意字符串在用量实例明细里必须全部转义
    run(A, `ACC.colabUsage = {...ACC.colabUsage, specs: [{spec: "T4" + ${JSON.stringify(BAD)}, accel: "T4", hours: 1, gpu_hours: 1, cu: 2, unrated_hours: 0, jobs_done: 1, jobs_failed: 0, jobs_running: 0, online: 0, projects: [{id: "p" + ${JSON.stringify(BAD)}, hours: 1, gpu_hours: 1, cu: 2, unrated_hours: 0, jobs: 1}], last_active: D.generated}]}; render(false);`);
    clean(el(A, "view").innerHTML, "#395 evil usage");
    // 主机详情页：有写权限在线 Colab 实例显示停止按钮，二次确认后调用 POST api/ephemeral/colab-t4-01/stop 并切换为等待生效禁用态
    const hp = page(A, "#/host/colab-t4-01");
    clean(hp, "#288 主机页停止按钮");
    has(hp, "停止实例");
    run(A, `ephStopAct("open", {host: "colab-t4-01", where: "host"});`);
    has(el(A, "view").innerHTML, "确认停止");
    has(el(A, "view").innerHTML, "优雅终止并等待保存检查点");
    ok(!el(A, "view").innerHTML.includes("SIGTERM") && !el(A, "view").innerHTML.includes("--grace") && !el(A, "view").innerHTML.includes("unassign()"), "停止弹窗不应暴露 SIGTERM/--grace/unassign()");
    await run(A, `ephStopAct("go", {host: "colab-t4-01", where: "host"})`);
    ok(calls.some(([u]) => u === "api/ephemeral/colab-t4-01/stop"), "应调用 POST api/ephemeral/colab-t4-01/stop");
    has(el(A, "view").innerHTML, "已下发停止，等待下次心跳生效（≤30s）");
    // 已结束实例不显示停止按钮，旧主机地址的说明卡里能清除；清除经二次确认调用 POST api/ephemeral/cleanup（#366、#677）
    const hpDown = page(A, "#/host/colab-l4-down");
    ok(!hpDown.includes('data-ephstop="open"'), "已结束 Colab 实例不应显示停止按钮");
    has(hpDown, 'data-ephclean="open"');
    has(meHtml, "刚结束的临时实例");
    has(meHtml, "<span>约 4.82 CU/hr</span>", "我的 Colab 已结束实例行也应显示 CU/hr");
    has(meHtml, 'data-ephclean="open-all"');
    run(A, `ephCleanAct("open", {host: "colab-l4-down", where: "host"});`);
    has(el(A, "view").innerHTML, "确认清除");
    has(el(A, "view").innerHTML, "保留 30 天用量历史");
    ok(!el(A, "view").innerHTML.includes("usage.jsonl"), "清理弹窗不应暴露底层文件名 usage.jsonl");
    await run(A, `ephCleanAct("go", {host: "colab-l4-down", where: "host"})`);
    ok(calls.some(([u, b]) => u === "api/ephemeral/cleanup" && b?.host_id === "colab-l4-down"), "应调用 POST api/ephemeral/cleanup 清理单台");
    ok(!run(A, 'D.ephemeral_ended.some(e => e.id === "colab-l4-down")'), "清除后应立即从刚结束的记录里移除");
    // 总览「刚结束的临时实例」打开清除确认框时，重绘后折叠块必须保持展开（#366 Codex P2；剩下的已释放记录本身不会让它默认展开）
    page(A, "#/");
    ok(!el(A, "view").innerHTML.includes('data-fold="ephEnd" open'), "只剩已释放记录时折叠默认收起");
    run(A, `ephCleanAct("open", {host: "colab-l4-rel", where: "home"});`);
    has(el(A, "view").innerHTML, '<details class="dfold" data-fold="ephEnd" open>');
    has(el(A, "view").innerHTML, "确认清除");
    const roUser = {...meUser, write: false, own: []};
    const R = mkCtx(ovSrc, JSON.parse(JSON.stringify(OVEPH)), {hash: "#/host/colab-t4-01", filename: "overview.js", me: roUser});
    ok(!page(R, "#/host/colab-t4-01").includes('data-ephstop="open"'), "无项目写权限用户不应显示停止按钮");
    ok(!page(R, "#/host/colab-l4-rel").includes('data-ephclean="open"'), "无项目写权限用户不应显示清理按钮");
  });
  ta("overview", "#364 #468 poll 仅 D.my_colab 变化触发重绘并同步 ME.colab，去掉手动开关后按实际数据自动展示", async () => {
    const S0 = JSON.parse(JSON.stringify(OVEPH));
    S0.my_colab = {balance: 85.5, rate: 1.96, active: 1, updated: S0.generated - 60, expire_at: "2026-12-15"};
    let nextSnap = JSON.parse(JSON.stringify(S0));
    let savedColab = {...S0.my_colab};
    const meUser = {name: "boss", role: "admin", role_name: "管理员", account: true, admin: true, write: true, entry: "lan", entry_name: "内网",
                    own: [], hosts: [], scopes: ["read", "project", "admin"], token_scopes: ["read", "project", "admin"], colab: {...S0.my_colab}};
    const fakeFetch = async (u, o) => {
      const body = o?.body ? JSON.parse(o.body) : null;
      if (u === "overview.json") return {ok: true, status: 200, json: async () => structuredClone(nextSnap)};
      if (u === "api/me") return {ok: true, status: 200, json: async () => ({...structuredClone(meUser), colab: {...savedColab}})};
      if (u === "api/ephemeral/usage?days=7") return {ok: true, status: 200, json: async () => structuredClone(S0.ephemeral_usage)};
      if (u === "api/ephemeral/usage?days=30") return {ok: true, status: 200, json: async () => ({...structuredClone(S0.ephemeral_usage), days: 30, total_gpu_hours: 12.0})};
      if (u === "api/ephemeral/colab") {
        savedColab = {...savedColab, ...body};
        if (savedColab.balance != null || savedColab.expire_at) nextSnap.my_colab = {...savedColab}; else delete nextSnap.my_colab;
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
    // 2) 另一端清空个人摘要（D.my_colab 消失）：poll() 自动隐藏摘要条并同步清空 ME.colab / ACC.me.colab 缓存
    run(C, "ACC.me = {...ME};");
    delete nextSnap.my_colab;
    await run(C, "poll()");
    ok(!el(C, "view").innerHTML.includes('class="card colab-bar"'), "无 my_colab 时总览应自动隐藏 Colab 摘要条");
    ok(run(C, "ME.colab?.balance === null && ME.colab?.expire_at === null"), "my_colab 消失时应清空 ME.colab 缓存");
    ok(run(C, "ACC.me?.colab?.balance === null && ACC.me?.colab?.expire_at === null"), "my_colab 消失时应清空 ACC.me.colab 缓存");
    // 3) 在「Colab」独立子页不再出现手动开关与冗余说明；保存到期日后 D.my_colab 与 ME.colab 立即同步，切回总览立刻可见
    const colabSub = page(C, "#/hosts/colab");
    ok(!colabSub.includes("colab-toggle") && !colabSub.includes("开启总览摘要") && !colabSub.includes("关闭总览摘要"), "Colab 子页不应再显示手动开关");
    ok(!colabSub.includes("关闭时总览完全隐藏") && !colabSub.includes("也不替你抢卡"), "Colab 子页不应再显示冗余说明文字");
    savedColab = {balance: null, rate: null, active: null, updated: null, expire_at: null};
    await run(C, 'accPost("ephemeral/colab", {expire_at: "2026-12-28"}, "colab", "me", j => { if (j?.colab) { ME = {...ME, colab: j.colab}; D.my_colab = j.colab; } poll(); })');
    ok(run(C, "D.my_colab?.expire_at") === "2026-12-28", "保存到期日后应即时同步 D.my_colab");
    has(page(C, "#/"), "我的 Colab");
  });
  ta("overview", "#386 全站统一 CU/hr 速率辅助函数与总览「我的 Colab」右侧抽屉（按需加载、共享交互与即时同步）", async () => {
    const S0 = JSON.parse(JSON.stringify(OVEPH));
    S0.access = {own: ["proj-a", "proj-b"], hosts: [], pools: []};
    S0.my_colab = {balance: 85.5, rate: 1.96, active: 1, updated: S0.generated - 60, expire_at: "2026-12-15"};
    let savedColab = {...S0.my_colab};
    const calls = [];
    const meUser = {name: "alice", role: "user", role_name: "普通用户", account: true, admin: false, write: true, entry: "lan", entry_name: "内网",
                    own: ["proj-a", "proj-b"], hosts: [], scopes: ["read", "project"], token_scopes: ["read", "project"], colab: {...S0.my_colab}};
    const fakeFetch = async (u, o) => {
      const body = o?.body ? JSON.parse(o.body) : null;
      calls.push([u, body]);
      if (u === "api/me") return {ok: true, status: 200, json: async () => ({...structuredClone(meUser), colab: {...savedColab}})};
      if (u === "api/ephemeral/usage?days=7") return {ok: true, status: 200, json: async () => structuredClone(S0.ephemeral_usage)};
      if (u === "api/ephemeral/usage?days=30") return {ok: true, status: 200, json: async () => ({...structuredClone(S0.ephemeral_usage), days: 30, total_gpu_hours: 12.0})};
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
        S0.ephemeral_ended = S0.ephemeral_ended.filter(x => !rem.includes(x.id));
        return {ok: true, status: 200, json: async () => ({ok: true, removed: rem, projects: ["proj-a"], skipped_online: ["colab-t4-01"], msg: "已清理临时主机记录"})};
      }
      const nextSnap = JSON.parse(JSON.stringify(S0));
      nextSnap.my_colab = {...savedColab};
      return {ok: true, status: 200, json: async () => nextSnap};
    };
    const C = mkCtx(ovSrc, S0, {hash: "#/", filename: "overview.js", fetch: fakeFetch, me: meUser});
    C.RR = RR;
    ok(run(C, 'ephemeralRateText({cu_rate: 1.96})') === "约 1.96 CU/hr", "ephemeralRateText 正常格式化");
    ok(run(C, 'ephemeralRateText({cu_rate: 0})') === "约 0 CU/hr", "ephemeralRateText 0 速率不误判为空");
    ok(run(C, 'ephemeralRateText({})') === "", "ephemeralRateText 缺省返回空串");
    ok(run(C, 'ephemeralRateHtml({cu_rate: 2.4})') === '<span class="mut">约 2.4 CU/hr</span>', "ephemeralRateHtml 正常包裹");
    // #700：到期提醒读服务端批次账最近到期的一批；记账前余额用完（pre_open=false）后不再显示手填日期与补录框
    const lotItems = run(C, 'colabStatItems({balance: 120, next_lot: {cu: 100, exp_date: "2099-01-01", pre: false}, pre_open: false, expire_at: "2000-01-01"}, D.generated).join(" ")');
    ok(lotItems.includes("最近一批约 100 CU 2099-01-01 到期") && !lotItems.includes("已过期"), "到期提醒应按最近一批写，不用手填日期");
    ok(lotItems.includes("90 天到期"), "推算批次的悬停应写明按发放 + 90 天推算");
    ok(!run(C, 'colabStatItems({balance: 5, pre_open: false, expire_at: "2000-01-01"}, D.generated).join(" ")').includes("过期"), "记账前余额用完后手填日期不再提醒");
    ok(run(C, 'colabStatItems({balance: 5, expire_at: "2000-01-01"}, D.generated).join(" ")').includes("已过期"), "还没开始记账时仍按手填日期提醒");
    ok(!run(C, 'myColabBody({colab: {balance: 5, pre_open: false}}, "me")').includes("accolabexp"), "记账前余额用完后不显示补录到期日");
    // #775 复审回归：「主机 → Colab」顶部 summaryStrip 必须经 colabExpireFor 与 colabStatItems 保持同口径（next_lot 优先、pre_open 门控、bad/warn 着色）
    const ctLot = run(C, '(() => { const prev = ACC.me; ACC.me = {colab: {balance: 120, next_lot: {cu: 100, exp_date: "2000-01-01", pre: false}, pre_open: false, expire_at: "2099-01-01"}, admin: false, own: []}; const h = colabTab(); ACC.me = prev; return h; })()');
    has(ctLot, "额度到期", "#/hosts/colab 摘要条存在 next_lot 时必须展示额度到期");
    has(ctLot, "最近一批约 100 CU 已过期", "#/hosts/colab 摘要条应按 next_lot 口径渲染");
    has(ctLot, 'class="fs bad"', "已过期批次在摘要条应标 bad 告警色");
    const ctPreClosed = run(C, '(() => { const prev = ACC.me; ACC.me = {colab: {balance: 5, pre_open: false, expire_at: "2000-01-01"}, admin: false, own: []}; const h = colabTab(); ACC.me = prev; return h; })()');
    ok(!ctPreClosed.includes("额度到期"), "pre_open=false 且无 next_lot 时摘要条不应展示手填过期日");
    const ctWarn = run(C, '(() => { const prev = ACC.me; const d2 = new Date((D.generated + 2 * 86400) * 1000); const iso = d2.getFullYear() + "-" + String(d2.getMonth() + 1).padStart(2, "0") + "-" + String(d2.getDate()).padStart(2, "0"); ACC.me = {colab: {balance: 40, expire_at: iso, drive: {total_gb: 100, free_gb: 10}}, admin: false, own: []}; const h = colabTab(); ACC.me = prev; return h; })()');
    has(ctWarn, 'class="fs warn"', "3 天内到期与高占比 Drive 在摘要条应标 warn");
    has(ctWarn, "已用 90%", "仅给 free_gb 时 Drive 摘要条应按 colabDriveMetrics 反推已用百分比");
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
    has(drwHtml, "我的 Colab"); has(drwHtml, 'id="accolabexp"'); has(drwHtml, "记账前余额到期日");
    ok(!drwHtml.includes("colab-toggle") && !drwHtml.includes("开启总览摘要") && !drwHtml.includes("关闭总览摘要"), "抽屉内不应再显示手动开关按钮");
    ok(!drwHtml.includes("关闭时总览完全隐藏") && !drwHtml.includes("也不替你抢卡"), "抽屉内不应再显示冗余说明");
    has(drwHtml, "85.5 CU"); has(drwHtml, "约 1.96 CU/hr"); has(drwHtml, "约 4.82 CU/hr");
    ok(!drwHtml.includes("google-colab-cli 无头接入"), "抽屉内不应再显示无头 CLI 接入命令块");
    has(drwHtml, "近期使用情况"); has(drwHtml, 'class="colab-usage-chart"'); has(drwHtml, 'class="colab-bar-fill"');
    ok(!drwHtml.includes('class="colab-usage-svg"'), "抽屉内柱状图应复用纯 CSS Flex 实现");
    has(drwHtml, 'data-ephstop="open"'); has(drwHtml, 'data-ephclean="open"');
    // #519：近期用量按 60s TTL + ETag 刷新，快照生成时间戳每 15s 变化时不强刷，超 TTL 后自动刷新
    const usageCallsBefore = calls.filter(([u]) => u === "api/ephemeral/usage?days=7").length;
    run(C, "D.generated += 15; render(false);");
    await new Promise(r => setTimeout(r, 0));
    ok(calls.filter(([u]) => u === "api/ephemeral/usage?days=7").length === usageCallsBefore, "TTL 内快照更新不应强刷近期用量");
    run(C, "ACC.colabUsageAt.ts -= COLAB_USAGE_TTL_MS + 1000; render(false);");
    await new Promise(r => setTimeout(r, 0));
    ok(calls.filter(([u]) => u === "api/ephemeral/usage?days=7").length > usageCallsBefore, "超过 TTL 后保持打开的抽屉应自动刷新近期用量");
    // 抽屉内停机与清理使用 where="colab"
    run(C, 'ephStopAct("open", {host: "colab-t4-01", where: "colab"})');
    has(el(C, "drwp").innerHTML, "确认停止");
    await run(C, 'ephStopAct("go", {host: "colab-t4-01", where: "colab"})');
    ok(calls.some(([u]) => u === "api/ephemeral/colab-t4-01/stop"), "抽屉内应能发起远程停机");
    has(el(C, "drwp").innerHTML, "已下发停止，等待下次心跳生效（≤30s）");
    run(C, 'ephCleanAct("open", {host: "colab-l4-rel", where: "colab"})');
    has(el(C, "drwp").innerHTML, "确认清除");
    await run(C, 'ephCleanAct("go", {host: "colab-l4-rel", where: "colab"})');
    ok(calls.some(([u, b]) => u === "api/ephemeral/cleanup" && b?.host_id === "colab-l4-rel"), "抽屉内应能清理已结束实例");
    ok(!run(C, 'D.ephemeral_ended.some(e => e.id === "colab-l4-rel")'), "抽屉内清除后应立即从刚结束的记录里移除");
    // 关闭抽屉回到总览
    run(C, "closeDrw()");
    ok(run(C, "DKEY") === null && !el(C, "drw").classList.contains("on"), "closeDrw 应关闭 #/colab 抽屉");
  });
  ta("overview", "#453 服务器子页顶栏选项卡去重、Colab PC 宽屏卡片化与独立主机/Colab 就地右侧详情抽屉", async () => {
    const S = JSON.parse(JSON.stringify(OV));
    const pubExt = JSON.parse(JSON.stringify(OV.hosts[0]));
    Object.assign(pubExt, {
      id: "ext-pub-1", label: "公共固定机-1", standalone: true, transport: "agent", worker_up: true, error: null,
      owner: null, platform: null, platform_kind: "none", lw: null, lease_end: null, borrow: null,
      caps: {...OV.hosts[0].caps, link: "agent", home: ["local", "ext-pub-1"], disk_scan: "work", claim: false, lifetime: "owned", deadline: false, platform_ops: "none", tenancy: "public", keepalive: "none", pool: null},
      tags: [{k: "disk", text: "本机盘", tip: "独立工作盘"}, {k: "link", text: "仅出站", tip: "出站 Agent"}],
      status: {
        ...pubExt.status,
        running: [{name: "secret-job", project: "", other: true, t0: S.generated - 300, gpus: [pubExt.status.info.gpus[0].uuid]}],
        waiting: [{name: "other-wait", project: "", other: true}],
      },
    });
    const ownExt = JSON.parse(JSON.stringify(OV.hosts[0]));
    Object.assign(ownExt, {
      id: "ext-own-1", label: "我的本机-1", standalone: true, transport: "ssh", worker_up: true, error: null,
      owner: "alice", platform: null, platform_kind: "other", lease_end: S.generated + 7200,
      caps: {...OV.hosts[0].caps, link: "ssh", home: ["local", "ext-own-1"], disk_scan: "work", claim: false, lifetime: "leased", deadline: true, platform_ops: "remind", tenancy: "personal", keepalive: "none", pool: null},
      tags: [{k: "tenancy", text: "个人", tip: "个人私有主机"}, {k: "lifetime", text: "外租限时", tip: "外平台租用"}, {k: "disk", text: "本机盘", tip: "独立工作盘"}],
    });
    const colabLive = {
      id: "colab-t4-live", label: "Colab T4 在线", ephemeral: true, kind: "colab", accel: "T4", cu_rate: 1.96,
      instance_id: "inst-453", project: "proj-a", started_at: S.generated - 3600, worker_up: true, error: null,
      caps: {source: "ephemeral", link: "push", ops: ["stop"], runner: "external", home: ["ephemeral", "colab-t4-live"], disk_scan: "none", claim: false, lifetime: "ttl", deadline: true, billing: "hourly", platform_ops: "none", tenancy: "ephemeral", keepalive: "none", pool: null},
      tags: [{k: "tenancy", text: "临时实例", tip: "个人付费临时实例"}, {k: "lifetime", text: "限时计费", tip: "按时计费"}, {k: "disk", text: "临时盘", tip: "实例结束清空"}, {k: "link", text: "推模式", tip: "推模式心跳"}],
      storage: [{kind: "cloud", label: "Google Drive", path: "/content/drive", total_gb: 15, avail_gb: 10.5}],
      status: {
        t: S.generated - 10,
        info: {gpus: [{i: 0, uuid: "GPU-453", name: "Tesla T4", used: 4096, total: 15360, util: 62}], nproc: 2, cpu_quota: 2, cpu_used: 0.8, mem: {used: 3.2, limit: 12.7}},
        running: [{name: "train-453", project: "proj-a", t0: S.generated - 1200, gpus: ["GPU-453"]}],
        external: [],
        waiting: [],
      },
    };
    S.hosts.push(pubExt, ownExt, colabLive);
    S.my_colab = {balance: 66.5, rate: 1.96, active: 1, expire_at: "2026-12-31"};
    const usageResp = {
      days: 7, total_gpu_hours: 4.5, total_cu: 8.8, unrated_hours: 0, jobs_done: 3, jobs_failed: 0, jobs_running: 1, total_hours: 4.5,
      daily: [{date: "2026-11-26", label: "11-26", gpu_hours: 1.5, cu: 2.9, unrated_hours: 0, jobs: 1}, {date: "2026-11-27", label: "11-27", gpu_hours: 3.0, cu: 5.9, unrated_hours: 0, jobs: 2}],
      specs: [{spec: "T4", accel: "T4", hours: 4.5, gpu_hours: 4.5, cu: 8.8, unrated_hours: 0, jobs_done: 3, jobs_failed: 0, jobs_running: 1, online: 1,
               projects: [{id: "proj-a", hours: 4.5, gpu_hours: 4.5, cu: 8.8, unrated_hours: 0, jobs: 4}], last_active: S.generated - 10}],
    };
    let hostMetaCalls = 0;
    const mkFetch = (isAdm) => async u => {
      if (u.startsWith("api/ephemeral/usage")) return {ok: true, status: 200, json: async () => structuredClone(usageResp)};
      if (u === "api/hosts") { hostMetaCalls++; return {ok: true, status: 200, json: async () => ({hosts: [{id: "ext-pub-1", standalone: true, users: isAdm ? ["alice", "bob"] : undefined}, {id: "ext-own-1", standalone: true, ssh: "u@h.test", port: 2222}]})}; }
      if (u === "api/users") return {ok: true, status: 200, json: async () => ({users: [], people: [], roles: {}})};
      if (u === "api/me") return {ok: true, status: 200, json: async () => isAdm ? {...ADMIN_ME, colab: S.my_colab} : {name: "alice", role: "user", account: true, admin: false, write: true, own: ["proj-a"], colab: S.my_colab}};
      return {ok: true, status: 200, json: async () => structuredClone(S)};
    };
    // 1. 统一「主机」页顶栏选项卡（#/hosts*）与独立「共享盘（#/disk）」「人员与账号（#/people）」页无跨页 ftabs（#775）
    const Adm = mkCtx(ovSrc, S, {hash: "#/hosts/scm", filename: "overview.js", path: "/pfx/", fetch: mkFetch(true), me: ADMIN_ME});
    page(Adm, "#/hosts/scm");
    const topScm = el(Adm, "top").innerHTML;
    has(topScm, 'class="ftabs"'); has(topScm, ">全部<"); has(topScm, ">平台服务器<"); has(topScm, ">独立主机<"); has(topScm, ">Colab<");
    has(topScm, 'data-drw="#/ext/new"', "主机页顶栏右上角应常驻 + 接入主机");
    ok(!topScm.includes(">共享盘<") && !topScm.includes(">人员与账号<"), "主机页顶栏不应混入共享盘或人员选项卡");
    for (const [r, t] of [["#/disk", "共享盘"], ["#/people", "人员与账号"]]) {
      page(Adm, r);
      const tp = el(Adm, "top").innerHTML;
      ok(!tp.includes('class="ftabs"'), `${r} 顶栏不应展示跨页选项卡`);
      has(tp, `<h1>${t}</h1>`);
    }
    // 2. 普通用户无平台服务器：进入 #/disk 无 ftabs，进入 #/hosts 选项卡栏自动隐藏「平台服务器」
    const SNoScm = JSON.parse(JSON.stringify(S));
    SNoScm.fleet = {servers: [], mine: [], interval: 600};
    const Usr = mkCtx(ovSrc, SNoScm, {
      hash: "#/disk", filename: "overview.js", path: "/pfx/", fetch: mkFetch(false),
      me: {name: "alice", role: "user", account: true, admin: false, write: true, own: ["proj-a"], hosts: [], scopes: ["read", "project"], colab: S.my_colab},
    });
    page(Usr, "#/disk");
    ok(!el(Usr, "top").innerHTML.includes('class="ftabs"'), "普通用户进入 #/disk 顶栏不应有选项卡");
    page(Usr, "#/hosts");
    const usrHostsTop = el(Usr, "top").innerHTML;
    has(usrHostsTop, ">全部<"); has(usrHostsTop, ">独立主机<"); has(usrHostsTop, ">Colab<");
    ok(!usrHostsTop.includes(">平台服务器<"), "普通用户名下无平台服务器时选项卡栏应自动隐藏平台服务器");
    // 3. Colab 独立子页 PC 宽屏卡片化分区 + 复用唯一主机卡
    page(Usr, "#/hosts/colab");
    await new Promise(r => setTimeout(r, 0));
    const colabPageHtml = el(Usr, "view").innerHTML;
    clean(colabPageHtml, "#453 Colab 独立页");
    has(colabPageHtml, 'class="colab-page"');
    has(colabPageHtml, "colab-overview-card");
    has(colabPageHtml, "colab-inst-card");
    has(colabPageHtml, "colab-usage-card");
    has(colabPageHtml, 'class="colab-usage-chart"');
    has(colabPageHtml, 'data-go="#/host-drw/colab-t4-live"');
    // 4. Colab 在线实例卡片就地弹出统一主机抽屉，关闭回原页 #/hosts/colab
    run(Usr, 'nav("#/host-drw/colab-t4-live")');
    ok(el(Usr, "drw").classList.contains("on"), "点击 Colab 实例应打开右侧详情抽屉");
    const colabDrw = el(Usr, "drwp").innerHTML;
    clean(colabDrw, "#453 Colab 实例抽屉");
    has(colabDrw, "Colab T4 在线"); has(colabDrw, "T4"); has(colabDrw, "train-453");
    has(colabDrw, 'href="#/host/colab-t4-live"'); has(colabDrw, "打开完整主机页");
    has(colabDrw, 'data-ephstop="open"');
    run(Usr, "closeDrw()");
    ok(Usr.location.hash === "#/hosts/colab", "关闭 Colab 实例抽屉应留在 #/hosts/colab：" + Usr.location.hash);
    // 5. 独立主机并入总览，点击卡片主体就地弹出统一主机抽屉：管理员可见 users 授权与编辑，普通用户对公共机脱敏且隐藏无权按钮
    page(Adm, "#/");
    await new Promise(r => setTimeout(r, 10));
    has(el(Adm, "view").innerHTML, 'data-go="#/host-drw/ext-pub-1"');
    run(Adm, 'nav("#/host-drw/ext-pub-1")');
    await new Promise(r => setTimeout(r, 10));
    const admHostDrw = el(Adm, "drwp").innerHTML;
    clean(admHostDrw, "#453 管理员独立主机抽屉");
    has(admHostDrw, "公共固定机-1"); has(admHostDrw, "alice、bob");
    has(admHostDrw, "打开完整主机页"); has(admHostDrw, "#/ext/ext-pub-1");
    run(Adm, "closeDrw()");
    ok(Adm.location.hash === "#/", "关闭独立主机抽屉应留在 #/：" + Adm.location.hash);
    page(Usr, "#/");
    await new Promise(r => setTimeout(r, 0));
    run(Usr, 'nav("#/host-drw/ext-pub-1")');
    const usrHostDrw = el(Usr, "drwp").innerHTML;
    clean(usrHostDrw, "#453 普通用户公共机抽屉脱敏");
    has(usrHostDrw, "实验室公共机"); has(usrHostDrw, "他人占用");
    ok(!usrHostDrw.includes("bob") && !usrHostDrw.includes("secret-job") && !usrHostDrw.includes("编辑配置"), "普通用户查看公共固定机抽屉不得泄露授权名单、他人任务或编辑按钮");
    run(Usr, "closeDrw()");
    ok(Usr.location.hash === "#/", "普通用户关闭抽屉应留在 #/");
    // 6. Codex P2 回归：在总览底页打开 #/host-drw/<id> 时，standaloneLeave 不得反复清空缓存导致 api/hosts 请求循环
    page(Adm, "#/");
    hostMetaCalls = 0;
    run(Adm, 'nav("#/host-drw/ext-pub-1")');
    await new Promise(r => setTimeout(r, 30));
    ok(hostMetaCalls === 1, `总览底页打开独立主机抽屉 api/hosts 应只请求 1 次，实际 ${hostMetaCalls} 次`);
    has(el(Adm, "drwp").innerHTML, "alice、bob");
    run(Adm, "closeDrw()");
    ok(Adm.location.hash === "#/", "从总览打开的抽屉关闭后应留在 #/");
  });
  t("project", "项目页临时主机与云盘存储（#213、#281、#366）：Colab 徽标、已释放与已离线区分、资源卡区隔实验室共享盘与云盘、云盘 < 1 GiB 标红、时间线与明细展示 artifact_dir 及三类告警", () => {
    const C = pjCtx(PJEPH, EVN), h = app(C);
    clean(h, "ephemeral project");
    has(h, "Colab T4 #1"); has(h, ">临时实例</span>");
    has(h, "/content/drive/MyDrive/labmon/proj-a/runs/colab_s1");
    has(h, "临时主机 Colab L4 离线（colab-l4-down）心跳超时离线");
    // 资源卡：第一台实验室主机（srv-a）仍展示共享盘，临时主机展示云盘与本地盘且 < 1 GiB 标红（4 台默认折叠懒渲染，展开后核对）
    const rc = run(C, 'SS.set("resOpen", true); resourcesCard()'); clean(rc, "ephemeral resourcesCard");
    has(rc, "Google Drive"); has(rc, "Colab 本地盘"); has(rc, "云盘"); has(rc, "余 0.6 GiB");
    has(rc, "84%", "项目页临时主机资源卡应按 hd.busy 展示滑窗平均 GPU 利用率");
    has(rc, 'style="color:var(--bad)">余 0.6 GiB</span>', "云盘低于 1 GiB 标红");
    // 时间线渲染临时车道不报错
    run(C, "drawTimeline()");
    const tl = el(C, "tlbox").innerHTML; clean(tl, "ephemeral timeline");
    has(tl, "colab_s1");
    has(rc, "Colab L4 已释放"); has(rc, "已释放");
    // 恶意字符串在项目页临时主机与 artifact_dir 中必须转义
    const badPj = JSON.parse(JSON.stringify(PJEPH));
    badPj.hosts.find(x => x.id === "colab-t4-01").mounts[0].label = "云" + BAD;
    badPj.jobs.find(j => j.id === "colab_s1").artifact_dir = "/p/" + BAD;
    clean(app(pjCtx(badPj, EVN)), "ephemeral evil project");
  });
  t("project", "#466/#816 临时主机存量缺 host_up 时 hostBands 画中性灰已关机/无实例并留异常结束标，常驻主机仍画红色掉线", () => {
    const pj = JSON.parse(JSON.stringify(PJEPH));
    const hOnline = pj.hosts.find(x => x.id === "colab-t4-01");
    const ev = JSON.parse(JSON.stringify(EVN));
    const downT = hOnline.started_at - 7200;
    ev.events["colab-t4-01"] = [{t: downT, kind: "host_down", host: "colab-t4-01", msg: "临时主机 Colab T4 #1 心跳超时离线，中断任务：old_job"}];
    ev.events["colab-l4-down"] = [{t: pj.generated - 1800, kind: "host_down", host: "colab-l4-down", msg: "临时主机 Colab L4 离线 心跳超时离线，中断任务：colab_lost_1"}];
    ev.events["srv-a"] = [{t: pj.generated - 3600, kind: "host_down", host: "srv-a", msg: "srv-a 掉线：连不上"}];
    const C = pjCtx(pj, ev);
    app(C);
    const bOn = run(C, 'hostBands("colab-t4-01")');
    ok(bOn.iv.filter(x => x.k === "down").length === 0, "在线临时主机跨实例旧掉线不再画红色掉线区间");
    const offOn = bOn.iv.filter(x => x.k === "ephoff");
    ok(offOn.length === 1 && offOn[0].t0 === downT && offOn[0].t1 === hOnline.started_at, `在线临时主机旧掉线空窗应画中性灰并收口到 started_at (${hOnline.started_at})，实际=${JSON.stringify(offOn)}`);
    ok(bOn.ticks.some(x => x.k === "eph_down" && x.t === downT), "旧实例失联应在 down.t 保留轻量异常结束标");
    // 仍处于离线的临时主机同样画中性灰已关机/无实例到 NOW + 失联标，不拉大红条
    const bDown = run(C, 'hostBands("colab-l4-down")');
    ok(bDown.iv.filter(x => x.k === "down").length === 0, "离线临时主机不拉红色掉线横条");
    const offDown = bDown.iv.filter(x => x.k === "ephoff");
    ok(offDown.length === 1 && offDown[0].t1 === pj.generated && offDown[0].short === "已关机/无实例", "离线临时主机未闭合失联应画中性灰到 NOW");
    ok(bDown.ticks.some(x => x.k === "eph_down" && x.t === pj.generated - 1800), "离线临时主机应在失联时刻留标");
    // 非临时常驻主机不受影响，继续画红色掉线到 NOW
    const bSrv = run(C, 'hostBands("srv-a").iv.filter(x => x.k === "down")');
    ok(bSrv.length === 1 && bSrv[0].t1 === pj.generated && bSrv[0].text.includes("起连不上"), "常驻主机未闭合掉线仍应画到 NOW");
    // 渲染时间线无泄露且不报错
    run(C, "drawTimeline()");
    clean(el(C, "tlbox").innerHTML, "#466/#816 timeline");
  });
  t("project", "#816 临时主机时间线区分同实例掉线恢复、跨实例关机空窗与正常释放关机，gapWhy 不误标掉线或原因未记录", () => {
    const pj = JSON.parse(JSON.stringify(PJEPH));
    const now = pj.generated;
    const ev = JSON.parse(JSON.stringify(EVN));
    // 1) 同实例断线重连（same_inst=true）→ 画红色 down
    // 2) 跨实例失联→新实例上线（same_inst=false）→ 画中性灰 ephoff + eph_down 标
    // 3) 正常释放关机（ephemeral_closed）→ 新实例上线 → 画中性灰 ephoff
    ev.events["colab-t4-01"] = [
      {t: now - 10800, kind: "host_down", host: "colab-t4-01", ephemeral: true, instance_id: "inst-1", msg: "临时主机 Colab T4 #1 心跳超时离线，中断任务：j1"},
      {t: now - 10200, kind: "host_up", host: "colab-t4-01", ephemeral: true, instance_id: "inst-1", same_inst: true, msg: "临时主机 Colab T4 #1（inst-1）恢复心跳"},
      {t: now - 9000, kind: "host_down", host: "colab-t4-01", ephemeral: true, instance_id: "inst-1", msg: "临时主机 Colab T4 #1 心跳超时离线，中断任务：j2"},
      {t: now - 6000, kind: "host_up", host: "colab-t4-01", ephemeral: true, instance_id: "inst-2", same_inst: false, msg: "临时主机 Colab T4 #1（inst-2）新实例上线"},
      {t: now - 4800, kind: "ephemeral_closed", host: "colab-t4-01", ephemeral: true, instance_id: "inst-2", msg: "临时主机 Colab T4 #1（inst-2）已释放关机"},
      {t: now - 3000, kind: "host_up", host: "colab-t4-01", ephemeral: true, instance_id: "inst-3", same_inst: false, msg: "临时主机 Colab T4 #1（inst-3）新实例上线"},
    ];
    const C = pjCtx(pj, ev);
    app(C);
    const hb = run(C, 'hostBands("colab-t4-01")');
    const downs = hb.iv.filter(x => x.k === "down");
    const offs = hb.iv.filter(x => x.k === "ephoff");
    ok(downs.length === 1 && downs[0].t0 === now - 10800 && downs[0].t1 === now - 10200, "仅同 instance_id 恢复应画红色掉线区间");
    ok(offs.length === 2, "跨实例失联空窗与正常释放关机空窗均应画中性灰已关机/无实例");
    ok(offs[0].t0 === now - 9000 && offs[0].t1 === now - 6000, "跨实例空窗起止应精确匹配 down→up");
    ok(offs[1].t0 === now - 4800 && offs[1].t1 === now - 3000, "正常关机空窗起止应精确匹配 ephemeral_closed→up");
    ok(hb.ticks.filter(x => x.k === "eph_down").length === 1 && hb.ticks.find(x => x.k === "eph_down").t === now - 9000, "跨实例旧实例失联保留轻量异常结束标");
    const whySame = run(C, `gapWhy(D.lanes.find(l => l.host === "colab-t4-01"), ${now - 10900}, ${now - 10100}, hostBands("colab-t4-01"))`);
    ok(whySame[0]?.short === "掉线", "同实例掉线区间空档归因应为掉线");
    const whyCross = run(C, `gapWhy(D.lanes.find(l => l.host === "colab-t4-01"), ${now - 9100}, ${now - 5900}, hostBands("colab-t4-01"))`);
    ok(whyCross[0]?.short === "已关机/无实例", "跨实例空窗归因应为已关机/无实例而非掉线");
    const whyClosed = run(C, `gapWhy(D.lanes.find(l => l.host === "colab-t4-01"), ${now - 4900}, ${now - 2900}, hostBands("colab-t4-01"))`);
    ok(whyClosed[0]?.short === "已关机/无实例", "正常释放关机空窗归因应为已关机/无实例");
    // 4) 升级前存量历史仅有 same_inst=false 的 host_up 无 ephemeral_closed 时，gapWhy 兜底归因「已关机/无实例」
    const evLeg = JSON.parse(JSON.stringify(EVN));
    evLeg.events["colab-t4-01"] = [{t: now - 3000, kind: "host_up", host: "colab-t4-01", ephemeral: true, instance_id: "inst-4", same_inst: false, msg: "临时主机 Colab T4 #1（inst-4）新实例上线"}];
    const C2 = pjCtx(pj, evLeg);
    app(C2);
    const whyLeg = run(C2, `gapWhy(D.lanes.find(l => l.host === "colab-t4-01"), ${now - 5000}, ${now - 2900}, hostBands("colab-t4-01"))`);
    ok(whyLeg[0]?.short === "已关机/无实例", "缺 ephemeral_closed 的存量跨实例空窗应兜底归因已关机/无实例");
    run(C, "drawTimeline()");
    const html = el(C, "tlbox").innerHTML;
    clean(html, "#816 timeline");
    has(html, "已关机/无实例");
  });
  t("overview", "#520 Colab 实例释放后或同步快照过时时弱化历史速率与活跃数并提示重新 labmon colab sync", () => {
    const base = JSON.parse(JSON.stringify(OVEPH));
    const now = base.generated;
    // 仅保留已释放/已离线实例（无在线 Colab）模拟释机后未 sync
    const endedHosts = base.hosts.filter(h => !h.ephemeral || !h.worker_up);
    const snapEnded = {...JSON.parse(JSON.stringify(base)), hosts: endedHosts};
    const tSync = now - 300;
    const tEnd = now - 60;
    snapEnded.my_colab = {balance: 85.5, rate: 1.96, active: 1, updated: tSync, expire_at: "2026-12-15", last_ended_at: tEnd, sync_stale: {reason: "ended", age_s: 300}};
    const meStale = {
      name: "alice", role: "user", role_name: "普通用户", account: true, admin: false, write: true, entry: "lan", entry_name: "内网",
      own: ["proj-a"], hosts: [], scopes: ["read", "project"], token_scopes: ["read", "project"],
      colab: {...snapEnded.my_colab},
    };
    const C = mkCtx(ovSrc, snapEnded, {hash: "#/", filename: "overview.js", me: meStale});
    C.RR = RR;
    // 1) colabSyncStale 只读服务端 sync_stale（判定在 ephemeral.colab_sync_stale，#676），这里只核文案与无字段时不标
    const rA = run(C, `colabSyncStale({balance: 85.5, rate: 1.96, active: 1, updated: ${tSync}, last_ended_at: ${tEnd}, sync_stale: {reason: "ended", age_s: 300}})`);
    ok(rA && rA.stale && rA.reason === "ended" && rA.tip.includes("1.96 CU/hr") && rA.tip.includes("活跃 1 台") && rA.tip.includes("已结束"), "sync_stale.reason=ended 应给释机后未同步的提示");
    const rNo = run(C, `colabSyncStale({balance: 85.5, rate: 1.96, active: 1, updated: ${tSync}, last_ended_at: ${tEnd}, sync_stale: null})`);
    ok(rNo === null, "服务端没标过时（sync_stale 为空）页面不自行判过时");
    const rB = run(C, `colabSyncStale({balance: 85.5, rate: 1.96, active: 1, updated: ${now - 1800}, sync_stale: {reason: "age", age_s: 1800}})`);
    ok(rB && rB.stale && rB.reason === "age" && rB.tip.includes("已过 30 分钟"), "sync_stale.reason=age 应写距上次同步多久");

    // 2) 总览 .colab-bar：保留余额（hover 注明时间），弱化隐藏过期速率与活跃数
    const homeHtml = page(C, "#/");
    clean(homeHtml, "#520 home stale");
    has(homeHtml, "剩余 <b>85.5 CU</b>");
    has(homeHtml, "快照已过时 · 运行 <code>labmon colab sync</code> 刷新");
    has(homeHtml, "上次同步于");
    ok(!homeHtml.includes("速率 <b>1.96 CU/hr</b>"), "过时态总览 .colab-bar 不应粗体展示过期速率");
    ok(!homeHtml.includes("活跃 <b>1</b> 台"), "过时态总览 .colab-bar 不应粗体展示过期活跃数");

    // 3) #/colab 抽屉与 #/hosts/colab 子页及标题徽标同步弱化
    page(C, "#/");
    const dHtml = drw(C, "#/colab");
    clean(dHtml, "#520 drawer stale");
    has(dHtml, "快照已过时 · 运行 <code>labmon colab sync</code> 刷新");
    has(dHtml, 'class="badge b-mute"');
    has(dHtml, "剩 85.5 CU · 快照已过时");
    ok(!dHtml.includes("剩 85.5 CU · 1.96 CU/hr"), "过时态抽屉标题徽标不应展示过期速率");
    ok(!dHtml.includes("速率 <b>1.96 CU/hr</b>"), "过时态抽屉主体不应粗体展示过期速率");

    const subHtml = page(C, "#/hosts/colab");
    clean(subHtml, "#520 fleet/colab stale");
    has(subHtml, "快照已过时 · 运行 <code>labmon colab sync</code> 刷新");
    has(subHtml, "剩 85.5 CU · 快照已过时");
    ok(!subHtml.includes("剩 85.5 CU · 1.96 CU/hr"), "过时态子页标题徽标不应展示过期速率");
    ok(!subHtml.includes("活跃 <b>1</b> 台"), "过时态子页主体不应粗体展示过期活跃数");

    // 4) 重新 labmon colab sync 归零后立即恢复正常展示（总览、抽屉、子页一致）
    const freshColab = {balance: 82.0, rate: 0, active: 0, updated: now, expire_at: "2026-12-15", last_ended_at: tEnd};
    run(C, `D.my_colab = ${JSON.stringify(freshColab)}; ME = {...ME, colab: ${JSON.stringify(freshColab)}}; ACC.me = {...ME};`);
    const homeOk = page(C, "#/");
    clean(homeOk, "#520 home recovered");
    has(homeOk, "剩余 <b>82 CU</b>");
    has(homeOk, "速率 <b>0 CU/hr</b>");
    has(homeOk, "活跃 <b>0</b> 台");
    ok(!homeOk.includes("快照已过时"), "归零同步后总览不应再提示快照已过时");

    const subOk = page(C, "#/hosts/colab");
    clean(subOk, "#520 fleet/colab recovered");
    has(subOk, 'class="badge b-ok"');
    has(subOk, "剩 82 CU · 0 CU/hr");
    ok(!subOk.includes("快照已过时"), "归零同步后子页标题徽标应恢复正常");
  });

  t("overview", "#561 临时主机 24h 参考释放屏障、时间线图例与悬停文案（工作台 + 项目页）", () => {
    const snap561 = JSON.parse(JSON.stringify(OVEPH));
    const now = snap561.generated;
    const labHost = snap561.hosts.find(h => !h.ephemeral && !h.pool && h.status?.info?.gpus?.length);
    if (labHost) labHost.lease_end = now + 10 * 3600;
    const C = ovCtx(snap561, RR);
    // 1) common.js 唯一实现 ephemeralTtlEnd / ephemeralUptime 口径验证
    ok(run(C, 'EPHEMERAL_MAX_H === 24 && EPHEMERAL_MAX_S === 86400'), "前端统一 24h 常量");
    const t1 = run(C, 'ephemeralTtlEnd(D.hosts.find(h => h.id === "colab-t4-01"))');
    ok(Math.abs(t1 - (now + 20.5 * 3600)) < 2, "在线临时主机应返回 ttl_end");
    ok(run(C, 'ephemeralTtlEnd(D.ephemeral_ended.find(e => e.id === "colab-l4-down"))') === null, "离线临时主机不返回 ttl_end");
    ok(run(C, 'ephemeralTtlEnd(D.ephemeral_ended.find(e => e.id === "colab-l4-rel"))') === null, "已释放临时主机不返回 ttl_end");
    ok(run(C, `ephemeralTtlEnd({caps: {source: "ephemeral", link: "push"}, ok: true, started_at: ${now - 3600}})` ) === now + 23 * 3600, "缺失 ttl_end 时按 started_at + 24h 回退");
    const upOnline = run(C, `ephemeralUptime(D.hosts.find(h => h.id === "colab-t4-01"), ${now})`);
    ok(upOnline.end === t1 && upOnline.rem > 0 && upOnline.tip.includes("参考 24h 释放时刻") && upOnline.tip.includes("剩余约"), "ephemeralUptime 在线返回 end/rem 与参考释放悬停");
    const upOver = run(C, `ephemeralUptime({caps: {source: "ephemeral", link: "push"}, ok: true, started_at: ${now - 25 * 3600}}, ${now})`);
    ok(upOver.tip.includes("已达 24h 参考上限"), "超过 24h 时悬停说明已达参考上限而非负数");

    // 2) 工作台时间线：统一只画一种到期线（expiryLine / expiryLegend），同时覆盖租期到期与 24h 参考释放
    page(C, "#/");
    run(C, 'ST.set("tlIdle", false); TL.cfg.set("tl", "all"); tlFollow();');
    const ovTl = el(C, "tlbox").innerHTML;
    const ovKey = el(C, "tlkey").innerHTML;
    clean(ovTl, "#561 overview timeline");
    has(ovTl, 'class="tl-expiry"', "工作台时间线应绘制统一到期虚线");
    has(ovTl, "24h 上限", "工作台时间线到期线悬停应含 24h 上限说明");
    has(ovTl, "（剩 ", "工作台时间线到期线悬停应含剩余时长");
    has(ovKey, "到期截止", "工作台时间线图例应展示统一「到期截止」线");
    has(ovTl, "租期到期", "工作台时间线实验室服务器到期线悬停应保留租期到期说明");

    // 3) 项目页时间线：在线临时主机（colab-t4-01）渲染统一到期线，离线/已释放不渲染
    const P = pjCtx(PJEPH, EVN);
    run(P, 'TL.cfg.set("tl", "all"); tlFollow();');
    const pjTl = el(P, "tlbox").innerHTML;
    const pjKey = el(P, "tlkey").innerHTML;
    clean(pjTl, "#561 project timeline");
    has(pjTl, 'class="tl-expiry"', "项目页时间线应绘制统一到期虚线");
    has(pjTl, "临时 colab-t4-01 24h 上限", "项目页时间线悬停应标明在线临时主机 24h 上限");
    ok(!pjTl.includes("临时 colab-l4-down 24h 上限"), "离线临时主机不应绘制到期线");
    ok(!pjTl.includes("临时 colab-l4-rel 24h 上限"), "已释放临时主机不应绘制到期线");
    has(pjKey, "到期截止", "项目页时间线图例应展示统一「到期截止」线");
  });

  t("overview", "#570 推模式临时主机失败热停保修窗口渲染与提前止损", () => {
    const snap570 = JSON.parse(JSON.stringify(OVEPH));
    const now = snap570.generated;
    const hGrace = snap570.hosts.find(h => h.id === "colab-t4-01");
    hGrace.grace_until = now + 720;
    const C = ovCtx(snap570, RR);

    // 1) common.js 唯一实现 ephemeralGrace / hostState 口径
    const stG = run(C, `hostState(D.hosts.find(h => h.id === "colab-t4-01"), ${now})`);
    ok(stG.kind === "grace" && stG.code === "prep" && stG.label === "准备中" && stG.cls === "b-warn", "带有效 grace_until 的在线临时主机应归入准备中琥珀态");
    ok(stG.grace && stG.grace.text.includes("失败保修中") && stG.grace.text.includes("12 分钟"), "保修文案应复用 dur() 展示剩余时长");
    ok(run(C, `ephemeralGrace(D.ephemeral_ended.find(e => e.id === "colab-l4-down"), ${now})`) === null, "离线临时主机不进入保修态");

    // 2) 总览主机卡片与主机详情页：展示失败保修状态且保留停止实例按钮
    const homeHtml = page(C, "#/");
    clean(homeHtml, "#570 home");
    has(homeHtml, ">准备中</span>", "总览主机卡片应展示统一状态词「准备中」");
    has(homeHtml, "失败保修 剩 12 分钟", "总览主机卡片应展示失败保修明细");

    const hostHtml = page(C, "#/host/colab-t4-01");
    clean(hostHtml, "#570 host");
    has(hostHtml, "失败保修中（剩余 12 分钟，可点停止实例提前止损）", "主机详情页顶部卡应温和展示失败保修倒计时");
    has(hostHtml, "停止实例", "保修期内主机详情页应保留停止实例按钮以提前止损");

    // 3) 项目页顶栏与主机卡同样联动
    const pj570 = JSON.parse(JSON.stringify(PJEPH));
    pj570.hosts.find(h => h.id === "colab-t4-01").grace_until = pj570.generated + 600;
    const P = pjCtx(pj570, EVN);
    const pjBody = app(P);
    clean(pjBody, "#570 project");
    has(pjBody, ">准备中</span>", "项目页应展示统一状态词「准备中」");
    has(pjBody, "失败保修中（剩余 10 分钟", "项目页悬停提示应保留失败保修倒计时");
  });

  t("overview", "#576 推模式临时主机 phase 阶段标签与非 running 任务卡片渲染", () => {
    const snap576 = JSON.parse(JSON.stringify(OVEPH));
    const now = snap576.generated;
    const hStage = snap576.hosts.find(h => h.id === "colab-t4-01");
    hStage.phase = "staging";
    hStage.status.running[0].phase = "staging";
    const C = ovCtx(snap576, RR);

    // 1) common.js 唯一实现 ephemeralPhase / ephemeralPhaseBadge / hostState 口径
    const ph = run(C, `ephemeralPhase(D.hosts.find(h => h.id === "colab-t4-01"))`);
    ok(ph && ph.key === "staging" && ph.label === "准备中", "ephemeralPhase 应识别 staging 为「准备中」");
    const stP = run(C, `hostState(D.hosts.find(h => h.id === "colab-t4-01"), ${now})`);
    ok(stP.kind === "phase" && stP.code === "prep" && stP.label === "准备中" && stP.cls === "b-warn", "非 running 阶段在线临时主机应判定为准备中琥珀态");
    const bRun = run(C, `ephemeralPhaseBadge({phase: "running"})`);
    ok(bRun === "", "running 阶段不额外渲染冗余阶段徽标");
    // #786：显式收尾阶段 postprocess 展示为「收尾中」（b-info），主机状态保持「在跑 · 收尾中」
    const phPP = run(C, `ephemeralPhase({phase: "postprocess"})`);
    ok(phPP && phPP.key === "postprocess" && phPP.label === "收尾中" && phPP.badgeCls === "b-info", "ephemeralPhase 应识别 postprocess 为「收尾中」");
    const bPP = run(C, `ephemeralPhaseBadge({phase: "postprocess"})`);
    ok(bPP.includes("收尾中") && bPP.includes("b-info"), `postprocess 应渲染收尾中徽标：${bPP}`);
    const stPP = run(C, `hostState({...D.hosts.find(h => h.id === "colab-t4-01"), phase: "postprocess"}, ${now})`);
    ok(stPP.kind === "phase" && stPP.code === "run" && stPP.label === "在跑" && stPP.detail === "收尾中", `postprocess 主机状态应为在跑·收尾中：${JSON.stringify(stPP)}`);
    // 总览任务表与调度卡共用的 etaOf：准备阶段不拿 worker 推演或估时补一个预计结束（#576 审查）
    const etaRun = run(C, `(() => { const h = D.hosts.find(h => h.id === "colab-t4-01"); return etaOf({...h.status.running[0], phase: "running", h}); })()`);
    ok(etaRun && etaRun.ts > 0, "running 阶段照常有预计结束（对照）");
    const etaStage = run(C, `(() => { const h = D.hosts.find(h => h.id === "colab-t4-01"); return etaOf({...h.status.running[0], h}); })()`);
    ok(etaStage === null, `准备阶段 etaOf 应为空：${JSON.stringify(etaStage)}`);

    // 总览“预计全部跑完”（指标块、任务卡标题、项目表）：准备中的推演车道带 prep（上游契约见 test_overview_plan_lane_marks_prep_through_lite_view），
    // 完成汇总写未知，不拿估时凑一个结束（#576 审查）；对照：没有 prep 时照常写时刻
    const homeCtl = page(C, "#/");
    ok(!homeCtl.includes("临时主机准备中，暂不推演"), "车道没有 prep 时不应写暂不推演（对照）");
    has(homeCtl, "全部跑完", "对照：任务卡标题照常写预计全部跑完");
    hStage.status.plan.lanes[0].prep = true;
    // 占用时间线：准备中的在跑条只画到现在、悬停写阶段（上游契约见 test_overview_timeline_prep_bar_ends_now_with_phase）
    const occRun = snap576.occ["colab-t4-01"].find(x => x.n === "colab_s1");
    Object.assign(occRun, {t1: now, ph: "staging"});
    const CP = ovCtx(snap576, RR);
    ok(run(CP, `occState({st: "run", ph: "staging"})`) === "在跑 · 准备中（暂不推演结束，画到现在）", "准备阶段占用条悬停应写阶段");
    ok(run(CP, `occState({st: "run"})`) === "在跑（预计结束）", "对照：普通在跑条照旧写预计结束");
    const homePrep = page(CP, "#/");
    clean(homePrep, "#576 home prep");
    const kpi = (homePrep.match(/<div class="k">预计全部跑完<\/div>[\s\S]*?<\/div><\/div>/) || [""])[0];
    ok(kpi.includes("临时主机准备中，暂不推演") && kpi.includes("—"), `总览指标“预计全部跑完”准备期应为未知：${kpi.slice(0, 300)}`);
    has(homePrep, "全部跑完：临时主机准备中，暂不推演", "任务卡标题准备期应写暂不推演");
    const prow = (homePrep.match(/data-go="#\/p\/proj-a"[\s\S]*?<\/tr>/) || [""])[0];
    ok(prow.includes("临时主机准备中，暂不推演"), `项目表“预计全部跑完”准备期应写暂不推演：${prow.slice(0, 300)}`);
    run(CP, 'ST.set("tlIdle", false); TL.cfg.set("tl", "all"); tlFollow();');
    const prepTl = el(CP, "tlbox").innerHTML;
    clean(prepTl, "#576 overview timeline prep");
    has(prepTl, "在跑 · 准备中（暂不推演结束，画到现在）", "总览时间线准备中的在跑条悬停应写阶段");
    const hostPrep = page(CP, "#/host/colab-t4-01");
    has(hostPrep, "全部跑完：临时主机准备中，暂不推演", "主机页任务卡标题准备期应写暂不推演");

    // 2) 总览主机卡片、主机详情页顶部条与我的 Colab 列表展示阶段标签
    const homeHtml = page(C, "#/");
    clean(homeHtml, "#576 home");
    has(homeHtml, "准备中", "总览主机卡片应展示阶段标签「准备中」");

    const hostHtml = page(C, "#/host/colab-t4-01");
    clean(hostHtml, "#576 host");
    has(hostHtml, "当前阶段：准备中（暂停 noprogress 与 ETA 推演）", "主机详情页顶部条应展示当前阶段与暂停提示");

    const colabHtml = page(C, "#/hosts/colab");
    clean(colabHtml, "#576 colab");
    has(colabHtml, "准备中", "我的 Colab 列表应展示在线实例当前阶段标签");

    // 3) 项目页顶栏、资源区与运行中任务卡片（无 eta_ts / remaining_min 时零 NaN 且展示阶段标签）
    const pj576 = JSON.parse(JSON.stringify(PJEPH));
    const phHost = pj576.hosts.find(h => h.id === "colab-t4-01");
    phHost.phase = "provisioning";
    const phJob = pj576.jobs.find(j => j.id === "colab_s1");
    phJob.phase = "provisioning";
    phJob.eta_ts = null;
    phJob.remaining_min = null;
    phJob.speed = [];
    phJob.eta_source = "阶段：抢卡中（暂不推演 ETA）";
    const P = pjCtx(pj576, EVN);
    const pjBody = app(P);
    clean(pjBody, "#576 project");
    has(pjBody, "抢卡中", "项目页顶栏与任务卡片应展示阶段标签「抢卡中」");
    has(pjBody, "暂不推演 ETA", "非 running 阶段任务卡片应提示暂不推演 ETA 而非渲染 NaN");
    // 4) 准备阶段没有 eta_ts：项目页时间线仍画出从开始到现在的占用条（#576 审查）
    run(P, 'TL.cfg.set("tl", "all"); tlFollow();');
    const phTl = el(P, "tlbox").innerHTML;
    clean(phTl, "#576 project timeline");
    has(phTl, "colab_s1", "准备阶段的在跑任务在时间线上不应消失");
    ok(!/colab_s1[^<]*· 100%/.test(phTl), "准备阶段占用条上不应写成 100%（写阶段）");
    // 5) “到现在”的兜底只给占用条：任务明细“结束 / 预计”列保持未知，不随刷新变成当前时刻（#576 审查）
    const det = run(P, `jobDetailsBody("all", "", "")`);
    const row = (det.match(/<tr id="job-colab_s1"[\s\S]*?<\/tr>/) || [""])[0];
    ok(row, "任务明细应有准备阶段任务这一行");
    const cells = [...row.matchAll(/<td class="r">([^<]*)<\/td>/g)].map(m => m[1]);
    ok(cells[cells.length - 1] === "—", `准备阶段任务的“结束 / 预计”应为 —：${JSON.stringify(cells)}`);
    // 6) 项目级“全部完成”：有临时主机还在准备时完成时刻未知，写明暂不推演，不写“没有未完成的任务”（#576 审查）
    const pjK = JSON.parse(JSON.stringify(pj576));
    pjK.all_done_ts = null;
    const kl = pjK.lanes.find(l => l.host === "colab-t4-01");
    Object.assign(kl, {prep: true, unfinished: Math.max(1, kl.unfinished || 0), eta_ts: null, paused: null});
    const PK = pjCtx(pjK, EVN);
    const kHtml = app(PK);
    clean(kHtml, "#576 project kpis");
    has(kHtml, "临时主机准备中，暂不推演", "项目页“全部完成”指标在准备期应写暂不推演");
    ok(!kHtml.includes("没有未完成的任务"), "准备期不应写“没有未完成的任务”");
  });

  t("overview", "#578/#740 临时主机 --keep-vm 交棒待命渲染（工作台 + 主机页 + 项目页，已删退役 task_progress 分支）", () => {
    const snap578 = JSON.parse(JSON.stringify(OVEPH));
    const now = snap578.generated;
    const hHo = snap578.hosts.find(h => h.id === "colab-t4-02");
    hHo.handover_until = now + 540;
    const C = ovCtx(snap578, RR);

    // 1) common.js 唯一实现 ephemeralHandover / hostState 口径（ephemeralTasksInfo 已在 #740 随第二执行器拆除）
    ok(run(C, 'typeof ephemeralTasksInfo === "undefined" && typeof ephemeralTasksBadge === "undefined"'), "已退役的多任务徽标函数应已删除");
    const stHo = run(C, `hostState(D.hosts.find(h => h.id === "colab-t4-02"), ${now})`);
    ok(stHo.kind === "handover" && stHo.code === "idle" && stHo.label === "空闲" && stHo.cls === "b-info", "交棒待命应归入空闲蓝色态");
    ok(stHo.handover && stHo.handover.text.includes("交棒待命中") && stHo.handover.text.includes("9 分钟"), "交棒文案应展示剩余时长");
    ok(run(C, 'hostDot(D.hosts.find(h => h.id === "colab-t4-02"))') === "var(--ok)", "交棒待命期 hostDot 保持绿点不误告警");
    ok(run(C, 'alertsOf(D.hosts.find(h => h.id === "colab-t4-02"))').length === 0, "交棒待命期不应产生任何掉线或异常告警");
    // 失败保修优先级高于交棒待命
    ok(run(C, `ephemeralHandover({caps: {source: "ephemeral", link: "agent"}, worker_up: true, grace_until: ${now + 300}, handover_until: ${now + 600}}, ${now})`) === null, "失败保修态优先级应高于交棒态");
    ok(run(C, `ephemeralHandover(D.ephemeral_ended.find(e => e.id === "colab-l4-down"), ${now})`) === null, "离线临时主机不进入交棒态");

    // 2) 总览主机卡片展示待交棒状态
    const homeHtml = page(C, "#/");
    clean(homeHtml, "#578 home");
    has(homeHtml, "待交棒", "交棒中临时主机卡片应展示待交棒提示");

    // 3) 主机详情页顶部卡展示交棒状态，并保留停止实例按钮
    const hostHoHtml = page(C, "#/host/colab-t4-02");
    clean(hostHoHtml, "#578 host handover");
    has(hostHoHtml, "交棒待命中（剩余 9 分钟，等待下一条任务接入）", "交棒中临时主机详情页应温和展示交棒提示");
    has(hostHoHtml, "停止实例", "交棒期主机详情页仍应保留停止实例按钮以随时止损");

    // 4) 项目页顶栏与资源卡联动展示待交棒
    const pj578 = JSON.parse(JSON.stringify(PJEPH));
    const pjHo = pj578.hosts.find(h => h.id === "colab-t4-02");
    pjHo.handover_until = pj578.generated + 480;
    const P = pjCtx(pj578, EVN);
    const pjBody = app(P);
    clean(pjBody, "#578 project");
    const top578 = run(P, "topline()");
    has(top578, "交棒待命中（剩余 8 分钟", "项目页顶栏悬停应展示交棒待命倒计时");
    const rc578 = run(P, 'SS.set("resOpen", true); resourcesCard()');
    clean(rc578, "#578 project res");
    has(rc578, "交棒待命中（剩余 8 分钟", "项目页资源卡悬停应展示交棒待命倒计时");
  });

  t("project", "#674 Colab 多任务进项目页时间线：同一实例同时跑的几条分道画、排队的接在后面，已关闭的实例按规格归一行，顶栏不再另列", () => {
    const C = pjCtx(PJEPH, EVN);
    app(C);
    // 规格名唯一入口（common.js，#677）：只读后端给的 spec（ephemeral.spec_of 已去厂商前缀、空白合一、加高内存后缀），旧快照没有时退回 accel
    ok(run(C, 'ephemeralSpec({ephemeral: true, id: "colab-x", spec: "L4 高内存", accel: "L4"})') === "L4 高内存", "spec 优先");
    ok(run(C, 'ephemeralSpec({ephemeral: true, id: "colab-x", accel: "A100"})') === "A100", "没有 spec 退回 accel");
    ok(run(C, 'ephemeralSpec({ephemeral: true, id: "kg-1"})') === "未知规格", "缺规格的写未知规格");
    // 顶栏：在线实例照常列，已关闭的不列；CU/hr 不再另写
    const top = run(C, 'topline().replace(alertBox(D.alerts, SS.get("agal", false)), "")');     // 告警框里照样写离线的那台，不算
    has(top, "Colab T4 #1");
    for (const x of ["Colab L4 离线", "Colab L4 已释放", ">约 1.96 CU/hr<"]) ok(!top.includes(x), "项目页顶栏不应再有：" + x);
    // 时间线：同一实例同时跑 3 条分 3 道、车道名写「并行 3/3」（par=1 时写「同时 3 个」）；排队的那条画在后面
    run(C, 'TL.cfg.set("tl", "all"); tlFollow();');
    const tl = el(C, "tlbox").innerHTML; clean(tl, "#674 timeline");
    const lane = 'D.lanes.find(l => l.id === "ephemeral:colab-t4-01")';
    ok(run(C, `parPack(${lane}, rowJobs(${lane}, "colab-t4-01")).n`) === 3, "同时跑 3 条应分 3 道");
    const ks = run(C, `(() => { const pk = parPack(${lane}, rowJobs(${lane}, "colab-t4-01")); return ["colab_s1", "colab_s2", "colab_s3"].map(id => pk.k.get(parKey({lane: "ephemeral:colab-t4-01", id}))); })()`);
    ok(new Set(ks).size === 3, "同时跑的 3 条应各在一道：" + JSON.stringify(ks));
    has(tl, "并行 3/3", "par=3 的车道名写并行几路，与 worker 并行清单同一口径");
    const noPar = JSON.parse(JSON.stringify(PJEPH));
    noPar.lanes.find(l => l.id === "ephemeral:colab-t4-01").par = 1;
    const NP = pjCtx(noPar, EVN); app(NP);
    run(NP, 'TL.cfg.set("tl", "all"); tlFollow();');
    has(el(NP, "tlbox").innerHTML, "同时 3 个", "par=1 时照旧写同时几个");
    for (const id of ["colab_s1", "colab_s2", "colab_s3", "colab_s4", "colab_s0"]) has(tl, `data-id="${id}"`, "时间线应画出 " + id);
    // 已关闭的两台 L4（离线、已释放）归成一行，不各占一个主机行；任务条悬停写原来的实例
    has(tl, "临时 L4 · 已关闭");
    ok(!tl.includes(">临时 colab-l4-down<") && !tl.includes(">临时 colab-l4-rel<"), "已关闭的实例不应各占一个主机行");
    has(tl, 'data-id="colab_lost_1"'); has(tl, 'data-id="colab_done_1"');
    has(tl, "实例：Colab L4 离线（已关闭）"); has(tl, "实例：Colab L4 已释放（已关闭）");
    ok(run(C, 'EPH_GRP.size') === 1 && run(C, '[...EPH_GRP.values()][0].host.members.length') === 2, "两台已关闭的 L4 归成一组");
    // 同规格两台已关闭实例里有同名、时间重叠的任务：分道按「车道 + 任务」认，各占一道，不互相盖住
    const dup = JSON.parse(JSON.stringify(PJEPH));
    const rel = dup.jobs.find(j => j.id === "colab_done_1");
    dup.jobs.push({...rel, lane: "ephemeral:colab-l4-down", status: "failed", start_ts: rel.start_ts + 600, end_ts: rel.end_ts - 600});
    const D2 = pjCtx(dup, EVN); app(D2);
    const dk = run(D2, '(() => { const l = [...EPH_GRP.values()][0].lane, pk = parPack(l, rowJobs(l, l.host)); return [pk.n, pk.k.get(parKey({lane: "ephemeral:colab-l4-rel", id: "colab_done_1"})), pk.k.get(parKey({lane: "ephemeral:colab-l4-down", id: "colab_done_1"}))]; })()');
    ok(dk[0] === 2 && dk[1] !== dk[2], "同名重叠的两条应各占一道：" + JSON.stringify(dk));
    run(D2, 'TL.cfg.set("tl", "all"); tlFollow();');
    const ys = [...el(D2, "tlbox").innerHTML.matchAll(/<g class="jg[^"]*" data-j="colab_done_1">.*?<rect[^>]*?\by="([\d.]+)"/g)].map(m => m[1]);
    ok(ys.length === 2 && ys[0] !== ys[1], "同名的两条应画在不同的道上：" + JSON.stringify(ys));
    // 运行中卡：同一车道同时跑的每一条都列
    const rc = run(C, "runningCard()"); clean(rc, "#674 runningCard");
    for (const id of ["colab_s1", "colab_s2", "colab_s3"]) has(rc, id, "运行中卡应列出 " + id);
    // 恶意字符串：规格、实例名都转义
    const bad = JSON.parse(JSON.stringify(PJEPH));
    bad.hosts.find(h => h.id === "colab-l4-rel").accel = "L4" + BAD;
    bad.hosts.find(h => h.id === "colab-l4-down").label = "离" + BAD;
    const B = pjCtx(bad, EVN); clean(app(B), "#674 evil project");
    run(B, 'TL.cfg.set("tl", "all"); tlFollow();'); clean(el(B, "tlbox").innerHTML, "#674 evil timeline");
  });

  t("overview", "#736 U3b Q17：Colab 页与抽屉「Google Drive」存储块（full / labmon_only 口径、回收站提示、走势图、脱敏分布与共源组件）", () => {
    const now = OVEPH.generated;
    const mkColabMe = drive => ({
      ...ADMIN_ME,
      own: ["proj-a", "proj-b"],
      colab: {balance: 62.5, rate: 1.96, active: 1, updated: now - 120, drive},
    });
    const mkCtxColab = drive => {
      const S = JSON.parse(JSON.stringify(OVEPH));
      S.my_colab = {balance: 62.5, rate: 1.96, active: 1, updated: now - 120, drive};
      const C = mkCtx(ovSrc, S, {hash: "#/hosts/colab", filename: "overview.js", me: mkColabMe(drive)});
      C.RR = RR;
      run(C, "ACC.at.me = 1; ACC.me = ME; ACC.colabUsageLoad = true;");
      return C;
    };

    // 1. 无 drive 数据空态
    const C0 = mkCtxColab(null);
    const h0 = page(C0, "#/hosts/colab");
    clean(h0, "#736 drive 空态");
    has(h0, "Google Drive");
    has(h0, "尚未同步 Google Drive 额度");
    has(h0, "--scan-drive");

    // 2. 仅 about 额度（无 scan、有回收站可清理）
    const C1 = mkCtxColab({remote: "gdrive", total_gb: 100.0, used_gb: 88.0, trash_gb: 9.5, free_gb: 12.0, at: now - 180});
    const h1 = page(C1, "#/hosts/colab");
    clean(h1, "#736 drive 仅 about");
    has(h1, "仅额度");
    has(h1, "88.0<small> / 100 GiB</small>");
    has(h1, "78.5<small> GiB</small>", "活跃占用应为 used - trash");
    has(h1, "回收站占用 <b>9.5 GiB</b>");
    has(h1, "labmon colab sync --scan-drive");

    // 3. full 口径：含 projects / shared / other_drive / trashed + 30 天走势折线图 + 回收站提示
    const driveFull = {
      remote: "gdrive",
      total_gb: 100.0,
      used_gb: 68.4,
      trash_gb: 6.2,
      free_gb: 31.6,
      at: now - 90,
      scan: {
        at: now - 600,
        scope: "full",
        projects: {"proj-a": 24.5, "proj-b": 11.2, "proj-hidden": 4.0},
        shared: {datasets: 8.0, weights: 4.5, envs: 0.0, cache: 1.2, "tmp-transfer": 0.3},
        other_drive_gb: 8.5,
        trashed_gb: 6.2,
      },
      history: [
        {t: now - 7 * 86400, used_gb: 42.0, trash_gb: 2.0, free_gb: 58.0, total_gb: 100.0},
        {t: now - 3 * 86400, used_gb: 55.5, trash_gb: 4.0, free_gb: 44.5, total_gb: 100.0},
        {t: now - 90, used_gb: 68.4, trash_gb: 6.2, free_gb: 31.6, total_gb: 100.0},
      ],
    };
    const C2 = mkCtxColab(driveFull);
    const h2 = page(C2, "#/hosts/colab");
    clean(h2, "#736 drive full 子页");
    has(h2, 'data-storage-card="card"', "应复用唯一 storageOverviewCard 组件");
    has(h2, "全盘扫描");
    has(h2, 'data-storage-trend="1"', "应展示近 30 天容量走势折线图");
    has(h2, "42.0 GiB → <b>68.4 GiB</b>");
    has(h2, "回收站占用 <b>6.2 GiB</b>");
    has(h2, 'href="#/p/proj-a"', "可见项目应渲染项目链接");
    has(h2, "<b>proj-hidden</b>", "不可见项目不渲染无效链接但保留纯文本");
    ok(!h2.includes('href="#/p/proj-hidden"'), "不可见项目不应加项目链接");
    has(h2, "共享数据集（datasets）");
    has(h2, "共享权重（weights）");
    has(h2, "Drive 其他文件");
    has(h2, "非 labmon · 脱敏汇总");
    has(h2, "回收站（可清理）");
    // 所有表格必须包裹在 .scroll 内（移动端防溢出）
    const tblPos = h2.indexOf("storage-bktbl");
    ok(tblPos > 0 && h2.slice(Math.max(0, tblPos - 120), tblPos).includes('class="scroll"'), "Drive 分布表必须包裹在 .scroll 内");
    // 右侧抽屉 #/colab 同样渲染紧凑版 Drive 存储块
    const d2 = drw(C2, "#/colab");
    clean(d2, "#736 drive full 抽屉");
    has(d2, 'data-storage-card="inline"');
    has(d2, "全盘扫描");
    has(d2, "回收站占用 <b>6.2 GiB</b>");

    // 4. labmon_only 降级口径：仅扫描 labmon/ + 反推 Drive 其他 + --scan-drive 重扫提示
    const driveDegraded = {
      remote: "gdrive",
      total_gb: 100.0,
      used_gb: 60.0,
      trash_gb: 1.0,
      free_gb: 40.0,
      at: now - 60,
      scan: {
        at: now - 300,
        scope: "labmon_only",
        projects: {"proj-a": 15.0},
        shared: {datasets: 5.0, weights: 0.0, envs: 0.0, cache: 0.0, "tmp-transfer": 0.0},
        other_drive_gb: null,
        trashed_gb: 1.0,
      },
      history: [{t: now - 60, used_gb: 60.0, trash_gb: 1.0, free_gb: 40.0, total_gb: 100.0}],
    };
    const C3 = mkCtxColab(driveDegraded);
    const h3 = page(C3, "#/hosts/colab");
    clean(h3, "#736 drive labmon_only");
    has(h3, "仅扫描 labmon/");
    has(h3, "未扫全盘 · 总额反推");
    has(h3, "39.0 GiB", "other_drive_gb 为 null 时应按 live - labmonSum = 59 - 20 = 39 GiB 反推");
    has(h3, "labmon colab sync --scan-drive");
    has(h3, "攒数据中", "历史不足 2 点应展示攒数据中");

    // 5. 回归（#736 Codex P2）：缓存分布与最新额度存在正向/负向漂移时，总占用条宽度必须严格对齐最新 used/total
    // 5a. 新增写入（total=100, used=90, trash=0，缓存分布仅 10 GiB）：总条宽度 = 90%（越过 85% 预警线）且标出「未统计变动」
    const driveGrow = {
      remote: "gdrive", total_gb: 100.0, used_gb: 90.0, trash_gb: 0.0, free_gb: 10.0, at: now - 30,
      scan: {at: now - 1800, scope: "full", projects: {"proj-a": 10.0}, shared: {datasets: 0, weights: 0, envs: 0, cache: 0, "tmp-transfer": 0}, other_drive_gb: 0.0, trashed_gb: 0.0},
    };
    const hGrow = page(mkCtxColab(driveGrow), "#/hosts/colab");
    clean(hGrow, "#736 drive 正向漂移");
    const growBarM = /class="bar big"[^>]*><span class="bar-fill" style="width:([\d.]+)%"/.exec(hGrow);
    ok(growBarM && Math.abs(Number(growBarM[1]) - 90) < 0.2, "正向漂移时总占用条宽应为 90%，实际：" + (growBarM && growBarM[1]));
    has(hGrow, "未统计变动");
    has(hGrow, "80.0 GiB");
    // 5b. 删除文件（total=100, used=30, trash=0，缓存分布 60 GiB）：总条宽度必须缩放到 30%，不超最新额度
    const driveShrink = {
      remote: "gdrive", total_gb: 100.0, used_gb: 30.0, trash_gb: 0.0, free_gb: 70.0, at: now - 30,
      scan: {at: now - 1800, scope: "full", projects: {"proj-a": 40.0}, shared: {datasets: 0, weights: 0, envs: 0, cache: 0, "tmp-transfer": 0}, other_drive_gb: 20.0, trashed_gb: 0.0},
    };
    const hShrink = page(mkCtxColab(driveShrink), "#/hosts/colab");
    clean(hShrink, "#736 drive 负向漂移");
    const shrinkBarM = /class="bar big"[^>]*><span class="bar-fill" style="width:([\d.]+)%"/.exec(hShrink);
    ok(shrinkBarM && Math.abs(Number(shrinkBarM[1]) - 30) < 0.2, "负向漂移时总占用条宽应缩放为 30%，实际：" + (shrinkBarM && shrinkBarM[1]));
    has(hShrink, "进度条按最新占比缩放");

    // 6. 恶意字符串转义（remote、projects key）
    const driveEvil = JSON.parse(JSON.stringify(driveFull));
    driveEvil.remote = "gd" + BAD;
    driveEvil.scan.projects["p" + BAD] = 3.2;
    const CE = mkCtxColab(driveEvil);
    clean(page(CE, "#/hosts/colab"), "#736 drive evil 子页");
    clean(drw(CE, "#/colab"), "#736 drive evil 抽屉");
  });
};
