// 看板账号权限、登录页、我的账号、人员管理、路径前缀与推送配置（auth）检查。
"use strict";

module.exports = function register(ctx) {
  const {path, vm, R, ok, t, ta, BAD, BADESC, tips, clean, has, ovSrc, pgSrc, lgSrc, lgHtml, OV, OVE, OVS, PJ, RR, RRE, EVN, OVU, OVUM, OVUP, mkCtx, run, fire, ADMIN_ME, ovCtx, el, app, side, drw, page, USER_ME, PUB_ME, OWNER_ME, USERS, accCtx, O, P} = ctx;

  /* ---------- 看板账号（#160）：普通用户、从公网入口来的管理员看到什么；「我的账号」「管理 → 账号」；会话失效回登录页；登录页 ---------- */
  t("auth", "共有型算力池入口与旧借用池隔离（#212、#240）：管理员空池态侧栏常驻并显示空态新建入口，普通用户非池成员严格隐藏；项目管理抽屉不再出现旧池字样", () => {
    const O = accCtx(OV, ADMIN_ME);
    has(side(O), 'href="#/pool"', "有共有池时侧栏该有算力池入口");
    const html = page(O, "#/p/proj-a/manage");
    for (const word of ["运行资源", "池任务记录"]) ok(!html.includes(word), "项目管理抽屉不该再有" + word);
    has(html, ">共享队列</span>"); has(html, "从算力池撤回");
    const pp = page(O, "#/pool"); clean(pp, "管理员 #/pool");
    has(pp, "共有算力池"); has(pp, "amy、bob"); has(pp, "共享清单 1 条；认领中 srv-a 2 行；积压 3 行");
    // 无共有池的快照（sparse）：管理员侧栏常驻算力池入口并显示空态新建；普通用户非池成员严格隐藏
    const S = accCtx(OVS, ADMIN_ME);
    has(side(S), 'href="#/pool"', "管理员无共有池时侧栏应常驻算力池入口（#240）");
    const spAdmin = page(S, "#/pool");
    has(spAdmin, "还没有配置共有型算力池"); has(spAdmin, 'data-drw="#/pool/new"');
    const SU = accCtx(OVS, USER_ME);
    ok(!side(SU).includes('href="#/pool"'), "普通用户非池成员无共有池时侧栏不该出现算力池");
    has(page(SU, "#/pool"), "没有可用的共有型算力池");
  });

  t("auth", "普通用户：侧栏没有组内服务器与「管理」，有「我」；没有立即采集、调度按钮与平台操作；组内页只说要管理员；记录没有平台操作这类", () => {
    ok(OVU.fleet === null && !OVU.notices.length, "users.view 没去掉组内");
    ok(OV.hostcheck && OVU.hostcheck === null, "users.view 没去掉看板服务所在机的体检（#166）");
    // #17：普通用户的快照按白名单取：别的项目的配色、正在扫的路径、别人的目录、主备细节都不给，页面照常画
    ok(Object.keys(OVU.colors).every(k => OVU.access.own.includes(k)), "配色里还有别人的项目：" + Object.keys(OVU.colors));
    ok(!("now" in (OVU.disk || {})) && !("colors" in (OVU.disk || {})) && (OVU.disk?.ours?.dirs || []).every(d => OVU.access.own.includes(d.p)), "共享盘给多了");
    ok(!OVU.server || Object.keys(OVU.server).every(k => ["role", "say"].includes(k)), "主备给多了");
    ok(!("pool_observed" in OVU) && !("host_notices" in OVU), "派单库存或主机提醒给了普通用户");
    ok(!page(accCtx(OVU, USER_ME), "#/").includes("svc-t"), "普通用户的总览不该有「看板服务」小卡");
    const U = accCtx(OVU, USER_ME);
    for (const r of ["#/", "#/host/srv-a", "#/host/srv-b", "#/p/proj-a/manage", "#/hosts/scm", "#/hosts/scm/srv/srv-a", "#/log", "#/me", "#/admin/users"]) {
      const h = page(U, r); clean(h + side(U), r);
      ok(!/data-sec="fleet"|data-sec="admin"|#\/admin\/users/.test(side(U)), r + "：侧栏有组内或管理");
      ok(!/data-now|data-renew|data-fop="(rpop|renewone|wiz|bpick|sync)"|data-sch="(f|p|wu|wd)"|data-reg=|data-pj="a"/.test(h), r + "：有写或平台操作的按钮");
      ok(!h.includes("请从内网入口操作，或为此管理员开启公网平台操作"), r + "：普通用户不该看到入口的说法");
    }
    has(side(U), 'href="#/me"', "侧栏的「我」");
    has(page(U, "#/hosts/scm"), "你名下当前没有持有的平台服务器");
    has(page(U, "#/people"), "组内人员与账号管理只有管理员看得到");
    has(page(U, "#/admin/users"), "组内人员与账号管理只有管理员看得到");
    page(U, "#/log"); ok(!/平台操作/.test(el(U, "top").innerHTML), "记录的分类里还有平台操作");
    const m = page(U, "#/p/proj-a/manage"); has(m, "只读：你的账号没有项目的写权限"); has(m, " disabled"); ok(!m.includes("归档这个项目"), "普通用户的管理抽屉里有归档");
    const P = mkCtx(pgSrc, PJ, {filename: "page.js", me: USER_ME});
    ok(!/data-now|立即采集/.test(el(P, "app").innerHTML), "项目页还有立即采集");
  });

  t("auth", "普通用户只改自己的项目，调度卡严格隔离他人项目并按 people_n 算应得份额（#441）", () => {
    const U = accCtx(OVU, OWNER_ME);
    const h = page(U, "#/"); clean(h, "普通用户总览");
    const sched = run(U, "schedCard()");
    has(sched, 'href="#/p/proj-a"');
    ok(!sched.includes("proj-b"), "普通用户调度卡绝不能出现他人项目 ID：" + sched);
    ok(!OVU.sched.projects.some(p => p.id === "proj-b"), "users.view 输出的 sched.projects 绝不能含他人项目");
    ok(/data-sch="[^"]*" data-p="proj-a"/.test(sched), "自己的项目没有调度按钮");
    ok(!/data-sch="(wu|wd)"|data-now/.test(sched + el(U, "top").innerHTML), "普通用户可以改权重或采集全局");
    // #535：普通用户可对自己名下项目加撤优先（调度卡与项目管理抽屉，仅同人名下排前），临时指令表同样可撤本人项目的全局/有权主机单机优先
    has(sched, 'data-sch="uf" data-p="proj-a"', "普通用户调度卡应对已优先的自己项目开放撤销优先按钮");
    has(drw(U, "#/p/proj-a/manage"), 'data-sch="uf" data-p="proj-a"', "普通用户项目管理抽屉应对已优先的自己项目开放撤销优先按钮");
    const noFocus = run(U, `(() => { const x = D.sched.projects[0], f0 = x.focus; x.focus = null; const r = schedCard() + projSchedSec(D.projects[0]); x.focus = f0; return r; })()`);
    has(noFocus, 'data-sch="f" data-p="proj-a"', "普通用户对自己未优先项目应开放优先按钮");
    const uOvr = run(U, `ovrTable([{kind: "focus", target: "proj-a", global: true, h: D.hosts[0]}, {kind: "focus", target: "proj-a", h: D.hosts[0]}, {kind: "focus", target: "proj-a", h: {id: "srv-unauth"}}], true)`);
    has(uOvr, "可在调度卡撤销", "普通用户本人项目的全局 focus 应提示可在调度卡撤销");
    has(uOvr, 'data-ovr="open" data-kind="focus" data-host="srv-a" data-target="proj-a"', "普通用户本人项目在有权主机上的单机 focus 应有撤销按钮");
    ok(!uOvr.includes('data-host="srv-unauth"'), "无权主机上的单机 focus 不应给普通用户撤销按钮");
    // 全站多人参与时（people_n = 2, cpeople_n = 2），普通用户只见自己项目行、不渲染多余分组头，顶部紧凑露出「我的竞争期份额」（复用 personBar），本人单活跃项目收起项目条（#441/#832）
    const multi = run(U, `(() => { const S = D.sched, old = JSON.stringify({people_n: S.people_n, cpeople_n: S.cpeople_n, cpeople_w: S.cpeople_w, cuse_sum: S.cuse_sum, contended: S.contended, p0: S.projects[0].puse});
      S.people_n = 2; S.cpeople_n = 2; S.cpeople_w = 2; S.cuse_sum = 10; S.contended = true; S.projects[0].puse = 5;
      const out = [schedCard(), shareBar(S.projects[0]), personBar([S.projects[0]])];
      const o = JSON.parse(old); S.people_n = o.people_n; S.cpeople_n = o.cpeople_n; S.cpeople_w = o.cpeople_w; S.cuse_sum = o.cuse_sum; S.contended = o.contended; S.projects[0].puse = o.p0; return out; })()`);
    ok(!multi[0].includes("sch-pp"), "普通用户仅 1 组本人项目时不渲染按人分组头");
    ok(!multi[0].includes("proj-b"), "多人场景下普通用户调度卡仍不得含他人项目");
    has(multi[0], "按份额轮流（");
    has(multi[0], "我的竞争期份额", "多人竞争时普通用户算力池页顶部应紧凑露出我的竞争期份额");
    has(multi[0], "/ 50%", "cpeople_n=2 时本人竞争期应得份额应为 50%");
    ok(!multi[1].includes('class="due"'), "本人仅 1 个活跃项目时 shareBar 应收起项目条");
    has(multi[2], "50% ", "personBar 竞争期已用应为 50%");
    has(multi[2], "/ 50%", "personBar 竞争期应得应为 50%");
    has(tips(multi[2]), "竞争期活跃的 2 人各应得 50%");
    // 共享主机上他人等待任务的 rankTip（#441）：他人调度条目不在 D.sched.projects 时，省略不可见的权重与归属，不误写「权重 1」或「看板上没有的项目」
    const rt = run(U, `(() => { const old = D.sched.people_n, h = D.hosts[0]; D.sched.people_n = 2;
      const other1 = {project: "proj-b", name: "b1", h, pos: {n: 1, puse: 0.5, focus: false, ratio: 0.2}, since: D.generated - 60, why: "放不下"};
      const mine = {project: "proj-a", name: "a1", h, pos: {n: 2, puse: 1.0, focus: false, ratio: 1.0}, since: D.generated - 60, why: "放不下"};
      const out = [rankTip(other1, [other1, mine]), rankTip(mine, [other1, mine])]; D.sched.people_n = old; return out; })()`);
    ok(!rt[0].includes("权重 1") && !rt[0].includes("看板上没有的项目"), "他人任务的 rankTip 不应回退写权重 1 或看板上没有的项目：" + rt[0]);
    has(rt[0], "所属人员名下几个项目的竞争期用量合计 0.5 卡·时");
    ok(!rt[1].includes("看板上没有的项目"), "排在他人后面的本人任务 rankTip 不应把他人项目标成看板上没有的项目：" + rt[1]);
    has(rt[1], "前面的 proj-b 所属人员近期用得更少（0.5 < 1.0 卡·时）");
    has(rt[1], "（权重 1）", "本人项目元数据可见时仍显示准确权重");
    // 名下无任何调度项目的普通用户：总览页与算力池页均隐藏调度卡
    const U0 = accCtx({...JSON.parse(JSON.stringify(OVU)), projects: [], sched: {...OVU.sched, projects: [], people_n: 2}}, {...OWNER_ME, own: []});
    ok(run(U0, "schedCard()") === "", "无项目的普通用户应隐藏调度卡");
    ok(!page(U0, "#/").includes("schtbl"), "无项目普通用户总览页不应渲染调度表");
    const UP0 = accCtx({...JSON.parse(JSON.stringify(OVUP)), projects: [], sched: {...OVUP.sched, projects: [], people_n: 2}}, {...OWNER_ME, own: [], pools: ["pool"], pool_member: true});
    ok(!page(UP0, "#/pool").includes("schtbl"), "无项目普通用户算力池页不应渲染调度表");
    const paused = by => run(U, `(() => { const x = D.sched.projects[0], p0 = x.paused; x.paused = {until: null, hosts: null, by: ${JSON.stringify(by)}};
      const r = schedCard() + projSchedSec(D.projects[0]); x.paused = p0; return r; })()`);
    const theirs = paused(null), mine = paused("AMY");
    ok(!theirs.includes('data-sch="ur"'), "没记是谁（当管理员）下的暂停，普通用户有恢复按钮"); has(tips(theirs), "不是你下的，恢复找管理员");
    ok(!paused("boss").includes('data-sch="ur"'), "管理员下的暂停，普通用户有恢复按钮"); has(tips(paused("boss")), "boss 下的");
    has(mine, 'data-sch="ur" data-p="proj-a"', "自己下的暂停该能恢复"); ok(!tips(mine).includes("找管理员"), "自己下的暂停不该叫找管理员");
    // #27、#396：只在几台单独下的暂停，去掉裸 CLI 命令，自己下的引导到主机页「临时指令」撤销，别人下的写联系管理员
    const hostTip = (who, by) => run(who, `(() => { const x = D.sched.projects[0], p0 = x.paused; x.paused = {until: null, hosts: ["srv-a", "srv-b"], by: ${JSON.stringify(by)}};
      const r = flagTip("paused", x); x.paused = p0; return r; })()`);
    const ht = hostTip(U, {"srv-a": "boss", "srv-b": "amy"});
    ok(!ht.includes("labmon resume"), "暂停悬停不应暴露裸 CLI：" + ht);
    has(ht, "可在 srv-b 主机页的「临时指令」撤销");
    has(ht, "srv-a 上的不是你下的，撤销请联系管理员");
    ok(!hostTip(U, {"srv-a": "AMY", "srv-b": "amy"}).includes("联系管理员"), "自己在几台下的暂停不该叫联系管理员");
    has(hostTip(accCtx(OV, ADMIN_ME), {"srv-a": "boss", "srv-b": null}), "主机页的「临时指令」撤销", "管理员悬停应引导到主机页临时指令");
    const p = page(U, "#/p/proj-a/manage");
    has(p, "改完保存后立即生效并同步"); has(p, "归档这个项目");
    has(p, "<b>项目归属</b>"); ok(!p.includes('data-pj="owner"'), "普通用户可以换项目主人");
    has(el(U, "top").innerHTML, "data-now", "自己的项目可以立即采集");
    has(run(U, "archDrawer()"), 'data-pj="r" data-p="proj-old"');
    ok(!h.includes('href="#/p/proj-b"'), "主机上别人的任务有项目页链接");
  });

  ta("auth", "可把自己项目的清单从未授权主机搬到获授权主机", async () => {
    const snap = {...OV, fleet: null, projects: OV.projects.filter(p => p.id === "proj-b"),
      regs: OV.regs.map(r => ({...r, queues: r.queues?.filter(q => q.project === "proj-b")}))};
    const U = accCtx(snap, {...OWNER_ME, own: ["proj-b"], hosts: ["srv-a"]});
    const h = drw(U, "#/p/proj-b/manage");
    ok(/data-reg="mv" data-h="srv-old2" data-p="proj-b"\s+data-tip=/.test(h), "来源主机未授权时，「换到其他主机」应该仍可用");
    ok(!h.includes('data-reg="rm" data-h="srv-old2"'), "来源主机未授权时不能移除登记");
    run(U, `SF = []; fetch = (u, o) => { if (o?.body) SF.push([u, JSON.parse(o.body)]);
      return Promise.resolve({ok: true, json: async () => u === "overview.json" ? D : {msg: "搬好了"}}); };`);
    await run(U, 'regAct("rm", {h:"srv-old2", p:"proj-b"})');
    ok(run(U, "POP") === null, "未授权来源仍打开移除弹窗");
    await run(U, 'regAct("mv", {h:"srv-old2", p:"proj-b"})');
    ok(run(U, "POP?.to") === "srv-a", "没有选唯一获授权的目标");
    run(U, 'ME.hosts = []');
    await run(U, 'regAct("mvgo", {h:"srv-old2", p:"proj-b"})');
    ok(run(U, "SF.length") === 0, "目标权限撤销后仍发了搬动请求");
    run(U, 'ME.hosts = ["srv-a"]');
    await run(U, 'regAct("mvgo", {h:"srv-old2", p:"proj-b"})');
    const posts = run(U, "SF");
    ok(posts.length === 1 && posts[0][0] === "reg/move" && posts[0][1].to === "srv-a" &&
       posts[0][1].items[0].host === "srv-old2", "搬动请求写错：" + JSON.stringify(posts));
  });

  t("auth", "刚加入的普通用户有入门提示，命令行下载保留公网路径前缀", () => {
    const U = accCtx({...OVU, hosts: [], projects: []}, {...OWNER_ME, own: [], hosts: [], tokens: [], entry: "public"}, "#/", {path: "/pfx/"});
    const h = page(U, "#/"); has(h, "请管理员给你开通能用的服务器，或把你加入共有算力池"); has(h, "复制给 AI 开始上手"); ok(!h.includes("如使用实验室 SSH 服务器") && !h.includes("配好本机 SSH"), "默认 ssh_setup=false 时首页步骤 4 不应提配本机 SSH"); has(h, "<code>labmon login</code>");
    for (const inner of ["入口机", "pool[:", "共享盘", "计算走算力池"]) ok(!h.includes(inner), "首页上手提示不应写内部细节：" + inner); ok(!h.includes("「账号」"), "入门提示还指向已并进人员的「账号」");
    run(U, "ACC.at.me = 1");
    const m = page(U, "#/me");
    ok(!m.includes("看板版本 <code>a1b2c3d</code>"), "正常看板版本 commit hash 应收入 tooltip 而不直接裸露");
    has(tips(m), "看板版本 a1b2c3d");
    // #756：命令行卡片去掉外层 client-fold 折叠嵌套，直接清晰分为「发给 AI 自动装」与「手动安装」两块
    ok(!m.includes("client-fold"), "命令行卡片不应再有外层多余 client-fold 折叠");
    has(m, "发给 AI 自动装"); has(m, "手动安装");
    // accClient 正常未落后状态 commit hash 收入 tooltip，落后状态保留提示
    const okCli = run(U, 'accClient({client_commit: "a1b2c3d4e5", client_status: "ok", client_seen: D.generated - 60})');
    ok(!okCli.includes("<code>a1b2c3d</code>"), "正常未落后客户端不应裸露 7 位 commit hash");
    has(tips(okCli), "客户端版本 a1b2c3d");
    const push = page(U, "#/me/push"); has(push, "Bark · abc…xyz"); has(push, 'data-acc="pushtest"');
    ok(!push.includes("cn_holidays.toml"), "节假日说明不应暴露宿主机路径 cn_holidays.toml");
    has(m, "api/client/install.sh?base=http%3A%2F%2F127.0.0.1%3A8765%2Fpfx%2F");
    has(m, "无 GitHub / 离线环境备用");
    has(m, "https://raw.githubusercontent.com/SmallSpider0/labmon-open/main/install.sh");
    has(m, 'data-acc="cli-os" data-os="win"');
    ok(!m.includes("公网连接需向管理员申请客户端证书"), "公网入口不应再出现过时的申请客户端证书提示");
    ok(!m.includes("api/client/ca.crt"), "公网入口不应展示内网自签 CA 下载链接");
    // 切换为 Windows PowerShell 命令（#818：剥离 UTF-8 BOM 以兼容 PS 5.1；#824：Windows 备用区不显示无法运行的 labmon-install.sh）
    run(U, 'accAct("cli-os", {os: "win"})');
    const mw = page(U, "#/me");
    has(mw, "https://raw.githubusercontent.com/SmallSpider0/labmon-open/main/install.ps1).TrimStart([char]0xFEFF)");
    has(mw, '-Url &quot;http://127.0.0.1:8765/pfx&quot;');
    ok(!mw.includes("labmon-install.sh"), "Windows 模式折叠备用区不应展示无法运行的 labmon-install.sh");
    has(mw, "-ExecutionPolicy Bypass");
    // 内网入口且 has_ca + 双入口 board_urls：ca.crt 下载按钮前置到手动安装主区，主命令自动带 --public-url 与 --ca-file
    const lanU = accCtx({...OVU, hosts: [], projects: []}, {...OWNER_ME, own: [], hosts: [], tokens: [], entry: "lan", has_ca: true, board_urls: {lan: "http://127.0.0.1:8765", public: "https://pub.example"}});
    run(lanU, "ACC.at.me = 1");
    const mLan = page(lanU, "#/me");
    has(mLan, 'href="api/client/ca.crt"');
    has(mLan, "下载内网 CA 证书（ca.crt）");
    ok(mLan.indexOf('href="api/client/ca.crt"') < mLan.indexOf("无 GitHub / 离线环境备用"), "内网 CA 下载按钮应前置到折叠区之外的主区域");
    has(mLan, '--public-url &quot;https://pub.example&quot;');
    has(mLan, '--ca-file &quot;~/Downloads/labmon-ca.crt&quot;');
    run(lanU, 'accAct("cli-os", {os: "win"})');
    const mLanWin = page(lanU, "#/me");
    has(mLanWin, '-PublicUrl &quot;https://pub.example&quot;');
    has(mLanWin, '-CaFile &quot;~\\Downloads\\labmon-ca.crt&quot;');
    ok(!mLanWin.includes("labmon-install.sh"), "内网 Windows 模式同样不应展示 labmon-install.sh");
    // 复用 lanU 沙盒测内网 has_ca === false（不新建 vm 上下文，控时）
    run(lanU, 'ME = {...ME, has_ca: false}; ACC.me = ME; ACC.cliOs = "unix"');
    ok(!page(lanU, "#/me").includes("api/client/ca.crt"), "服务端未配置 CA 时不应展示 ca.crt 下载链接");
    // #852：复用 lanU 沙盒验证全站 6 处 AI 提示词与安装命令双入口（含带路径前缀 public_url，不新建 vm 上下文控时）
    {
      const lan852 = "https://192.0.2.10:8443", pub852 = "https://board.example.com/prefix";
      const dualStr = `看板内网：${lan852}；公网：${pub852}`;
      run(lanU, `ME = {...ME, own: [], hosts: [], pools: [], tokens: [], entry: "lan", has_ca: true, board_urls: {lan: "${lan852}", public: "${pub852}", public_exact: true}}; ACC.me = ME; ACC.cliOs = "unix";`);
      const me852 = page(lanU, "#/me");
      has(me852, dualStr, "「我的 → 账号与安装」AI 提示词应包含完整内网 + 公网双入口");
      has(me852, `--url &quot;${lan852}&quot; --public-url &quot;${pub852}&quot;`, "macOS/Linux 手动命令应完整带出含路径前缀的 --public-url");
      run(lanU, 'accAct("cli-os", {os: "win"})');
      has(page(lanU, "#/me"), `-Url &quot;${lan852}&quot; -PublicUrl &quot;${pub852}&quot;`, "Windows 手动命令应完整带出含路径前缀的 -PublicUrl");
      has(page(lanU, "#/ext/new"), dualStr, "接入主机抽屉 AI 提示词应包含完整内网 + 公网双入口");
      has(page(lanU, "#/project/new"), dualStr, "新建项目抽屉 AI 提示词应包含完整内网 + 公网双入口");
      const home852 = page(lanU, "#/");
      const m852 = home852.match(new RegExp(dualStr.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"), "g")) || [];
      ok(m852.length >= 2, `首页新手 4 步卡的上手与登记项目两处提示词都应带双入口（命中 ${m852.length} 次）`);
      const exactGuide = run(lanU, `setupGuideText("amy", undefined, {board: {lan: "${lan852}", public: "${pub852}", public_exact: true, has_ca: true}})`);
      has(exactGuide, `${lan852}/login?setup&name=amy`);
      has(exactGuide, `${pub852}/login?setup&name=amy`);
      ok(!exactGuide.includes("如管理员另告知公网路径前缀"), "配置了精确 public_url 时不应再提示口头补充公网路径前缀");
      const fallbackGuide = run(lanU, `setupGuideText("amy", undefined, {board: {lan: "${lan852}", public: "https://board.example.com", public_exact: false, has_ca: true}})`);
      has(fallbackGuide, "如管理员另告知公网路径前缀，请补在域名后", "未配置 public_url 仅回退 public_hosts 时应保留路径前缀提示");
    }
    // 复用 U 沙盒（公网 /pfx/）测双入口 board_urls：HTTP 内网不展示 CA，HTTPS 内网 + has_ca 前置展示 CA 与 --ca-file / -CaFile
    run(U, 'ME = {...ME, entry: "public", has_ca: false, board_urls: {lan: "http://192.0.2.10:8765", public: "http://127.0.0.1:8765/pfx"}}; ACC.me = ME; ACC.cliOs = "unix"');
    const mPubDual = page(U, "#/me");
    has(mPubDual, '--url &quot;http://192.0.2.10:8765&quot; --public-url &quot;http://127.0.0.1:8765/pfx&quot;');
    ok(!mPubDual.includes("api/client/ca.crt"), "内网为 HTTP 且未配 CA 时不应展示 ca.crt 下载");
    run(U, 'ME = {...ME, entry: "public", has_ca: true, board_urls: {lan: "https://192.0.2.10:8443", public: "http://127.0.0.1:8765/pfx"}}; ACC.me = ME; ACC.cliOs = "unix"');
    const mPubHttps = page(U, "#/me");
    has(mPubHttps, 'href="api/client/ca.crt"');
    ok(mPubHttps.indexOf('href="api/client/ca.crt"') < mPubHttps.indexOf("无 GitHub / 离线环境备用"), "公网双入口含内网自签 HTTPS 时同样应前置 CA 下载按钮");
    has(mPubHttps, '--url &quot;https://192.0.2.10:8443&quot; --public-url &quot;http://127.0.0.1:8765/pfx&quot; --ca-file &quot;~/Downloads/labmon-ca.crt&quot;');
    run(U, 'accAct("cli-os", {os: "win"})');
    const mPubHttpsWin = page(U, "#/me");
    has(mPubHttpsWin, '-Url &quot;https://192.0.2.10:8443&quot; -PublicUrl &quot;http://127.0.0.1:8765/pfx&quot; -CaFile &quot;~\\Downloads\\labmon-ca.crt&quot;');
    has(run(U, 'aiOnboardPrompt("https://board.example/pfx/", "public", {hasCa: true, peerBase: "https://192.0.2.10:8443"})'), "本地 CA 公钥证书");
    has(m, "复制给 AI 的上手指令");
    has(m, "account-ai-preview");
    const prompt = run(U, 'aiOnboardPrompt("https://board.example/pfx/", "public")');
    for (const kw of [
      "https://board.example/pfx",
      "macOS / Linux / Windows",
      "https://github.com/SmallSpider0/labmon-open",
      "独立虚拟环境",
      "labmon --version",
      "labmon skill status",
      "labmon login",
      "绝不要向我索要看板口令",
      "lab-experiments",
      "labmon host list",
      "共有算力池",
      "上传代码沿用本机已配好的 SSH 连接即可（绝不向我索要或读取私钥内容）",
      "ask_question",
      "AskUserQuestion",
      "request_user_input",
      "推荐项放第一位",
      "纯终端 CLI",
      "labmon update",
      "nohup",
      "tmux",
      "不再绕过 labmon",
    ]) {
      ok(prompt.includes(kw), "AI 上手指令缺少关键内容：" + kw);
    }
    for (const stale of ["~/Downloads/labmon-install.sh", "bash ~/Downloads", "申请客户端证书", "客户端证书私钥", "入口机", "pool[:", "共享盘"]) {
      ok(!prompt.includes(stale), "通用跨平台 AI 上手指令不应包含过时或绑定 POSIX 的细节：" + stale);
    }
    for (const dup of ["labmon project init", "labmon project push", "labmon queue", "labmon wait"]) {
      ok(!prompt.includes(dup), "精简后 AI 上手指令不应重复 SKILL.md 子命令：" + dup);
    }
    for (const bad of ["Bearer ", "BEGIN PRIVATE KEY", "password=", "token="]) {
      ok(!prompt.includes(bad), "AI 上手指令不应包含敏感凭据字样：" + bad);
    }
    const lanPrompt = run(U, 'aiOnboardPrompt("https://192.0.2.10:8443/", "lan")');
    has(lanPrompt, "本地 CA 公钥证书");
    ok(!prompt.includes("本地 CA 公钥证书"), "公网入口上手指令不应提本地 CA 证书");
    // #655/#861 首页、接入指引、帮助「快速上手」的上手说法同出 ONBOARD 一处，且不写内部细节
    const ob = run(U, "[ONBOARD.ssh, ...ONBOARD.ai, ONBOARD.never]");
    const qs = JSON.stringify(run(U, 'HELP_SECTIONS.find(s => s.id === "quickstart")'));
    const g655 = run(U, 'setupGuideText("amy", "https://board.example/")');
    for (const x of ob) {
      ok(qs.includes(x), "帮助快速上手没取 ONBOARD：" + x);
    }
    ok(g655.includes(run(U, "ONBOARD.never")), "精简接入指引应复用 ONBOARD.never");
    ok(qs.includes(run(U, "ONBOARD.account")) && qs.includes(run(U, "ONBOARD.hosts")), "帮助快速上手缺要向管理员拿的账号或主机");
    has(h, run(U, "esc(ONBOARD.never)"));
    for (const inner of ["入口机", "pool[:", "共享盘"]) ok(!qs.includes(inner), "帮助快速上手不应写内部细节：" + inner);
  });

  ta("auth", "同一轮概览刷新更新项目和主机权限", async () => {
    const U = accCtx(OVU, OWNER_ME);
    run(U, `fetch = () => Promise.resolve({ok: true, json: async () => ({...D,
      access: {own: [], hosts: []}, projects: [], archived: [], hosts: []})});`);
    await run(U, "poll()");
    ok(!run(U, 'canWrite("proj-a") || canUseHost("srv-a")'), "权限改动到下一轮仍没刷新");
    has(page(U, "#/"), "请管理员给你开通能用的服务器，或把你加入共有算力池");
  });

  t("auth", "已能用主机的普通用户不再看到「开始使用」的开主机提示（#15）", () => {
    // 没单独分配主机、但自己项目的任务已在 srv-a 上（快照给他看 srv-a）：不算没有主机
    const U = accCtx(OVU, {...OWNER_ME, hosts: []});
    const h = page(U, "#/"); ok(!h.includes("开始使用") && !h.includes("还没有能用的主机"), "有可用主机仍提示开主机");
    run(U, "ACC.at.me = 1");
    const m = page(U, "#/me"); ok(!m.includes("<b>我的算力</b>"), "已删除重复的我的算力表"); has(m, "可用 1 台主机");
    const A = accCtx(OVU, OWNER_ME); ok(!page(A, "#/").includes("开始使用"), "分配了主机仍有开始使用");
  });

  ta("auth", "管理员换主人、开主机走对应接口，普通用户可以试推", async () => {
    const U = accCtx(OVU, OWNER_ME, "#/me");
    run(U, `ACC.at.me = 1; SF = []; fetch = (u, o) => { if (o?.body) SF.push([u, JSON.parse(o.body)]);
      return Promise.resolve({ok: true, json: async () => ME}); };`);
    await run(U, 'accAct("pushtest")');
    ok(JSON.stringify(run(U, "SF")) === JSON.stringify([["api/push/test", {}]]), "试推接口写错");
    const A = accCtx(OV, ADMIN_ME, "#/admin/users");
    run(A, `ACC.at.users = 1; ACC.users = ${JSON.stringify({...USERS, hosts: [{id: "srv-a", label: "A"}]})}; SF = [];
      fetch = (u, o) => { if (o?.body) SF.push([u, JSON.parse(o.body)]);
        return Promise.resolve({ok: true, json: async () => u === "overview.json" || u.startsWith("collect") ? D : ACC.users}); };`);
    page(A, "#/admin/users/amy");
    await run(A, 'accAct("hosts", {n:"amy"})');
    has(run(A, 'directoryDrawer(route().drw)'), 'data-achost="srv-a"');
    run(A, 'POP.sel.add("srv-a")');
    await run(A, 'accAct("hostsgo", {n:"amy"})');
    page(A, "#/p/proj-a/manage");
    await run(A, 'pjAct("owner", "proj-a")');
    has(run(A, 'projDrawer("proj-a")'), 'data-owner');
    run(A, 'POP.owner = "bob"');
    await run(A, 'pjAct("ownergo", "proj-a")');
    const posts = run(A, "SF").filter(([u]) => !u.startsWith("collect"));
    ok(JSON.stringify(posts) === JSON.stringify([
      ["api/users/hosts", {name: "amy", hosts: ["srv-a"]}],
      ["project/owner", {project: "proj-a", owner: "bob"}]
    ]), "授权接口写错：" + JSON.stringify(posts));
  });

  t("auth", "获准管理员公网显示平台操作", () => {
    const A = accCtx(OV, {...PUB_ME, ops: true});
    const h = page(A, "#/host/srv-a");
    ok(/data-fop="rpop"|data-renew=/.test(h), "获准公网管理员缺续租按钮");
  });

  t("auth", "管理员从公网入口来：平台操作的按钮换成一句「请从内网入口操作，或为此管理员开启公网平台操作」，项目的写操作照常", () => {
    const A = accCtx(OV, ADMIN_ME), Pb = accCtx(OV, PUB_ME);
    const a = page(A, "#/host/srv-a"), b = page(Pb, "#/host/srv-a");
    ok(/data-fop="rpop"|data-renew=/.test(a), "内网入口的主机页没有续租按钮");
    ok(!/data-fop="rpop"|data-renew=|data-fop="renewone"/.test(b), "公网入口的主机页还有续租按钮"); has(b, "请从内网入口操作，或为此管理员开启公网平台操作");
    has(b, "data-now", "公网入口的立即采集");
    for (const r of ["#/hosts/scm", "#/hosts/scm/srv/srv-a", "#/people", "#/hosts/scm/auto", "#/hosts/scm/renew"]) {
      const h = page(Pb, r); clean(h, r);
      ok(!/data-fop="(sync|renewgo|wiz|offpick|bpick|ka|padd|pgive|pdef|pedit|logout)"|data-gdsave|data-drw="#\/fleet\/renew/.test(h), r + "：公网入口还有平台操作按钮");
    }
    has(page(Pb, "#/hosts/scm"), "请从内网入口操作，或为此管理员开启公网平台操作"); has(page(Pb, "#/hosts/scm/srv/srv-a"), "请从内网入口操作，或为此管理员开启公网平台操作");
    has(page(A, "#/hosts/scm"), 'data-fop="sync"', "内网入口的核对按钮");
    ok(!side(A).includes("#/admin/users"), "管理员侧栏仍有独立账号入口"); has(side(A), 'href="#/me"');
  });

  t("auth", "管理员从公网入口来：账号管理只在内网入口，人员页不取账号列表、说一句不标红（#17）", () => {
    for (const [me, lan] of [[PUB_ME, false], [{...PUB_ME, ops: true}, false], [ADMIN_ME, true]]) {
      const O = accCtx(OV, me);
      run(O, `SF = []; fetch = (u, o) => { SF.push(u); return new Promise(() => {}); }`);
      const people = page(O, "#/people"), drawer = page(O, "#/people/OWNER/account");
      const got = run(O, "SF.filter(u => String(u).includes('api/users')).length");
      ok(lan ? got > 0 : got === 0, `${me.entry}：取了 ${got} 次 /api/users`);
      for (const h of [people, drawer]) {
        ok(h.includes("账号管理只在内网入口") === !lan, me.entry + "：提示不对");
        ok(lan || !h.includes('data-acc="reload"'), "公网入口还给了重试");
      }
      ok(lan || !people.includes("未开通") && people.includes("在内网入口查看"), "没取账号列表却说未开通");
    }
  });
  t("auth", "「我的账号」四区共用正文布局，采集只留在看板", () => {
    const U = accCtx(OV, ADMIN_ME, "#/me");
    run(U, "ACC.at.me = 1");
    for (const r of ["#/me", "#/me/security", "#/me/tokens", "#/me/push"]) {
      has(page(U, r), 'class="account-content"');
      const top = el(U, "top").innerHTML;
      has(top, 'class="account-content account-top"');
      ok(!top.includes("data-now"), r + " 不显示采集动作");
    }
    has(page(U, "#/me"), 'class="account-command"');
    page(U, "#/");
    has(el(U, "top").innerHTML, "data-now");
  });

  t("auth", "「我的账号」四区保留看板断连与恢复提示", () => {
    const U = accCtx(OV, ADMIN_ME, "#/me");
    run(U, "ACC.at.me = 1");
    const offline = run(U, 'netText("poll")');
    for (const r of ["#/me", "#/me/security", "#/me/tokens", "#/me/push"]) {
      run(U, 'OFFLINE = netText("poll")');
      page(U, r);
      has(el(U, "top").innerHTML, offline, r);
      run(U, "OFFLINE = null; render(true)");
      ok(!el(U, "top").innerHTML.includes(offline), r + " 恢复后清除提示");
    }
  });

  t("auth", "「我的账号」：角色、入口、能做什么；改口令表单（口令管理认得出）；登录的浏览器（这个浏览器不给吊销）与令牌；转义", () => {
    const U = accCtx(OVU, USER_ME, "#/me");
    run(U, "ACC.at.me = 1");
    const h = page(U, "#/me"); clean(h, "#/me");
    has(h, "普通用户"); ok(!h.includes("从内网入口来"), "普通用户页头应隐藏入口徽章"); has(h, "他人服务器、人员管理与平台操作只有管理员看得到"); has(el(U, "top").innerHTML, "我的账号");
    has(h, "发给 AI 自动装"); has(h, "手动安装"); has(h, "复制命令"); has(h, 'data-acc="open-pw"'); has(h, 'data-acc="out"'); ok(!h.includes("acpo") && !h.includes("acn"), "概览展开了表单");
    let sec = page(U, "#/me/security"); has(sec, "Safari · macOS"); has(sec, "这个浏览器");
    has(sec, '<details class="dfold tok-fold" data-tokfold>', "普通用户安全与令牌页应默认收起手动脚本令牌");
    has(sec, "高级：手动创建脚本令牌");
    ok(!sec.includes('data-id="s1"') && !sec.includes("acpo"), "当前会话不吊销，口令表单按需展开");
    run(U, 'accAct("open-pw")');
    sec = page(U, "#/me/security"); has(sec, 'class="pop keep"'); has(sec, 'autocomplete="current-password"'); has(sec, 'autocomplete="new-password"'); has(sec, 'method="post"');
    let tok = page(U, "#/me/tokens");
    has(tok, '<details class="dfold tok-fold" data-tokfold open>', "旧路由 #/me/tokens 归并进 security 并默认展开令牌区");
    has(tok, "低于最低版本"); has(tok, "aaaaaaa"); has(tok, "运行 <code>labmon update</code>");
    has(tok, BADESC, "令牌名转义"); has(tok, 'data-acc="rv"');
    run(U, 'accAct("open-tok")');
    tok = page(U, "#/me/tokens");
    has(tok, 'type="radio" name="acs" data-pop-field="toks" value="read" checked', "普通用户只能建只读令牌");
    has(tok, "<b>只读</b>", "令牌权限单选行应显示标签");
    ok(!tok.includes('value="admin"'), "普通用户的选项里有 admin");
    const tb = run(U, `(() => { const n = navModel(route()); return tabbar(route()) + morePanel(route()); })()`);
    has(tb, 'href="#/me"', "窄屏「更多」里的「我」");
  });

  ta("auth", "「我的账号」：改口令两遍不一样不发；建令牌发 /api/tokens/add、原文只显示一次（复制、知道了），离开这页就收起；退出发 /api/logout 后回登录页", async () => {
    const U = accCtx(OVU, USER_ME, "#/me");
    run(U, `ACC.at.me = 1; SF = []; fetch = (u, o) => { SF.push([u, o?.body ? JSON.parse(o.body) : null]);
      if (u === "api/tokens/add") return Promise.resolve({ok: true, status: 200, json: () => Promise.resolve({token: "lm_原文只此一次", id: "t9", name: "部署", scopes: ["read"], until: null, msg: "建好了"})});
      if (u === "api/me") return Promise.resolve({ok: true, status: 200, json: () => Promise.resolve(ME)});
      return Promise.resolve({ok: true, status: 200, json: () => Promise.resolve({msg: "好了"})}); }`);
    page(U, "#/me/security"); run(U, 'accAct("open-pw")');
    el(U, "acpo").value = "old-pass"; el(U, "acpn").value = "new-pass-1"; el(U, "acpn2").value = "new-pass-2";
    await run(U, `accAct("pw")`);
    ok(run(U, "SF.length") === 0, "两遍不一样还发了"); has(page(U, "#/me/security"), "两遍新口令不一样");
    el(U, "acpo").value = "old-pass"; el(U, "acpn").value = "new-pass-1"; el(U, "acpn2").value = "new-pass-1";
    await run(U, `accAct("pw")`);
    ok(run(U, `JSON.stringify(SF[0])`) === JSON.stringify(["api/password", {old: "old-pass", new: "new-pass-1"}]), "改口令：" + run(U, "JSON.stringify(SF[0])"));
    page(U, "#/me/tokens"); run(U, 'accAct("open-tok")');
    el(U, "acn").value = "部署"; run(U, 'POP.draft.toks = "read"');
    await run(U, `accAct("tok")`);
    ok(run(U, `JSON.stringify(SF.find(x => x[0] === "api/tokens/add")[1])`) === JSON.stringify({name: "部署", scopes: ["read"]}), "建令牌的请求体");
    const h = page(U, "#/me/tokens"); has(h, "lm_原文只此一次"); has(h, 'data-copy="lm_原文只此一次"'); has(h, 'data-acc="showx"');
    page(U, "#/me/security"); ok(!page(U, "#/me/tokens").includes("lm_原文只此一次"), "切换选项卡后原文还在");
    const tId = USER_ME.tokens[0].id;
    await run(U, `accAct("rv", {id:${JSON.stringify(tId)}})`);
    has(page(U, "#/me/tokens"), "确认吊销");
    ok(run(U, 'SF.every(x => x[0] !== "api/revoke")'), "未确认就提交了吊销");
    await run(U, `accAct("revokego", {id:${JSON.stringify(tId)}, where:"tok"})`);
    has(run(U, 'SF.map(x => x[0]).join(",")'), "api/revoke");
    run(U, `toLogin = () => { WENT = 1; }`);
    await run(U, `accAct("out")`);
    ok(run(U, `SF.at(-1)[0]`) === "api/logout" && run(U, "WENT") === 1, "退出没回登录页");
  });

  ta("auth", "令牌创建响应晚到时，切走再回来也不显示原文", async () => {
    const U = accCtx(OVU, USER_ME, "#/me/tokens");
    run(U, `ACC.at.me = 1; ANSWER = null; fetch = u => u === "api/tokens/add"
      ? new Promise(resolve => { ANSWER = resolve; })
      : Promise.resolve({ok: true, status: 200, json: async () => ME});`);
    page(U, "#/me/tokens"); run(U, 'accAct("open-tok")');
    el(U, "acn").value = "脚本"; run(U, 'POP.draft.toks = "read"');
    const req = run(U, 'accAct("tok")');
    page(U, "#/me/security"); page(U, "#/me/tokens");
    run(U, 'ANSWER({ok: true, status: 200, json: async () => ({name: "脚本", token: "lm_晚到原文"})})');
    await req;
    ok(!page(U, "#/me/tokens").includes("lm_晚到原文"), "导航后还显示晚到的原文");
  });

  ta("auth", "关闭口令浮窗后，迟到的错误不会显示在另一个浮窗", async () => {
    const U = accCtx(OVU, USER_ME, "#/me/tokens");
    run(U, `ACC.at.me = 1; ANSWER = null; fetch = u => u === "api/password"
      ? new Promise(resolve => { ANSWER = resolve; })
      : Promise.resolve({ok: true, json: async () => ME});`);
    page(U, "#/me/tokens"); run(U, 'accAct("open-pw")');
    el(U, "acpo").value = "old-pass"; el(U, "acpn").value = el(U, "acpn2").value = "new-pass";
    const req = run(U, 'accAct("pw")');
    await run(U, 'fopAct("popx")');
    run(U, 'accAct("open-tok")');
    run(U, 'ANSWER({ok: false, json: async () => ({error: "迟到的口令错误"})})');
    await req;
    const h = page(U, "#/me/tokens");
    has(h, 'data-accf="tok"');
    ok(!h.includes("迟到的口令错误") && !h.includes('data-accf="pw"'), "关闭后的请求改变了当前浮窗");
  });

  t("auth", "「我的账号」能做什么说人话、不列作用域名；项目归属写人员名、账号放悬停（#15）", () => {
    const U = accCtx(OVU, OWNER_ME, "#/me"); run(U, "ACC.at.me = 1");
    const h = page(U, "#/me"); has(h, "可以查看能用的主机、本人共享盘与自己持有的服务器，管理自己的项目"); ok(!/能做：|只读、项目/.test(h), "还在列作用域名");
    has(h, '<div class="acc-name"><b>amy</b>', "角色、入口的标签与名字同一行");
    const A = accCtx(OV, ADMIN_ME, "#/me"); run(A, "ACC.at.me = 1");
    has(page(A, "#/me"), "可以管理全部项目、主机与账号");
    ok(run(A, 'meCan({account: false, scopes: ["deploy", "read"]}, ME.scope_info)').startsWith("这个令牌能做：看页面与数据"), "令牌打开的说法");
    run(A, `ACC.at.users = 1; ACC.users = ${JSON.stringify(USERS)}`);
    const m = page(A, "#/p/proj-a/manage"); has(m, ">OWNER</b>", "项目归属写人员名"); has(m, "看板账号 amy");
    run(A, 'popToggle("owner", "proj-a", {owner: "amy"})'); has(page(A, "#/p/proj-a/manage"), ">OWNER（账号 amy）</option>");
    const N = accCtx(OV, ADMIN_ME, "#/p/proj-a/manage"); run(N, "ACC.at.users = 1; ACC.users = null");
    has(page(N, "#/p/proj-a/manage"), ">amy</b>", "读不到账号库时写账号名");
  });

  t("auth", "「管理 → 账号」：自己不能重置、删除，最后一个管理员撤不掉；等设口令、锁定的状态；确认弹窗；转义", () => {
    const A = accCtx(OV, ADMIN_ME, "#/admin/users");
    run(A, `ACC.at.users = 1; ACC.users = ${JSON.stringify(USERS)}`);
    const h = page(A, "#/admin/users"); clean(h, "#/admin/users");
    has(el(A, "top").innerHTML, "人员与账号"); ok(!h.includes("添加账号")); has(run(A, 'accountCardStatus({...ACC.users.users.find(u => u.name === "bob"), lock: null}, ACC.users.roles)'), "1 个待更新");
    has(h, "等设口令"); has(h, "已锁定"); has(h, 'data-drw="#/people/OWNER"');
    ok(!h.includes('data-acc="rm"') && !h.includes('data-accf="add"'), "名单展开了添加表单或危险操作");
    const boss = page(A, "#/admin/users/boss");
    has(boss, 'data-acc="role" data-n="boss" disabled', "最后一个管理员的撤销该置灰");
    ok(!boss.includes('data-acc="reset"') && !boss.includes('data-acc="rm"'), "自己不该有重置、删除");
    has(page(A, "#/admin/users/amy"), 'data-acc="rm" data-n="amy"');
    run(A, `accAct("rm", {n: "amy"})`);
    const p = page(A, "#/admin/users/amy"); has(p, "删除账号 amy"); has(p, 'data-acc="rmgo" data-n="amy"');
    const U = accCtx(OVU, USER_ME, "#/admin/users");
    ok(!/data-acc=/.test(page(U, "#/admin/users")), "普通用户在账号页有按钮");
  });

  t("auth", "人员目录：同一人只一张卡，双入口切换详情，冲突与只读权限分别显示", () => {
    const L = {...USERS, users: USERS.users.map(u => u.name === "amy" ? {...u, fleet_person: "OWNER"}
      : u.name === "bob" ? {...u, fleet_person: null, fleet_person_error: "人员对应多个账号"} : {...u, fleet_person: "candidate"})};
    const A = accCtx(OV, ADMIN_ME, "#/admin/users");
    run(A, `ACC.at.users = 1; ACC.users = ${JSON.stringify(L)};`);
    const list = page(A, "#/admin/users");
    has(list, "OWNER"); has(page(A, "#/admin/users/bob"), "暂无可确认的组内人员");
    has(list, '<span class="pk">看板账号</span><span class="mut">未开通</span>'); has(list, "暂无用量记录");
    ok((list.match(/data-drw="#\/people\/OWNER"/g) || []).length === 1, "同一人重复列在目录");
    ok(!list.includes("candidate"), "仅有名字的候选人员被当成已有人员");
    const detail = page(A, "#/admin/users/amy");
    has(detail, "账号与权限"); has(detail, "服务器与用量"); has(detail, "访问权限");
    run(A, 'ACC.show = {page:"users", k:"code", where:"list", name:"amy", v:"测试设置码原文"}');
    const usage = page(A, "#/admin/users/amy/usage");
    has(usage, "近 30 天"); ok(!usage.includes("测试设置码原文"), "切换区仍显示设置码");
    ok(!page(A, "#/admin/users/amy").includes("测试设置码原文"), "切回后仍显示设置码");
    const accountPanel = page(A, "#/people/OWNER/account");
    const usagePanel = page(A, "#/people/OWNER");
    has(accountPanel, "直接归属项目");
    const header = html => html.match(/<header class="dh">[\s\S]*?<\/header>/)?.[0];
    ok(header(accountPanel) && header(accountPanel) === header(usagePanel), "分区切换改变了人员抽屉标题");
    ok(/<\/header><nav class="ftabs drawer-tabs"/.test(usagePanel), "人员抽屉分区导航随正文滚动");
    const P = accCtx(OV, PUB_ME, "#/people/OWNER");
    run(P, `ACC.at.users = 1; ACC.users = ${JSON.stringify(L)};`);
    const pub = page(P, "#/people/OWNER");
    has(pub, "账号与权限"); ok(!pub.includes('data-fop="pedit"'), "公网能改人员设置");
    const R = accCtx(OV, {...ADMIN_ME, scopes: ["read"], via: "token", account: false, ops: false}, "#/people/OWNER");
    const readonly = page(R, "#/people/OWNER");
    has(readonly, "近 30 天"); ok(!readonly.includes("账号与权限"), "只读令牌能看账号区");
    ok(!page(R, "#/admin/users/amy").includes("访问权限"), "只读令牌直达账号详情");
    const N = accCtx({...OV, fleet: null}, ADMIN_ME, "#/admin/users/amy");
    run(N, `ACC.at.users = 1; ACC.users = ${JSON.stringify(L)};`);
    const noFleet = page(N, "#/admin/users/amy");
    has(noFleet, "访问权限"); has(noFleet, "可以管理已登记人员的账号"); ok(!noFleet.includes("labmon user person"), "无组内服务器空态不应再暴露裸 CLI");
  });

  t("auth", "从组内服务器和共享盘打开人员抽屉，离开账号区会清除设置码", () => {
    for (const origin of ["#/hosts/scm", "#/disk"]) {
      const A = accCtx(OV, ADMIN_ME, origin);
      page(A, origin);
      run(A, `ACC.at.users = 1; ACC.users = ${JSON.stringify(USERS)};
        ACC.users.users.push(${JSON.stringify(USERS.users.find(u => u.name === "amy"))});`);
      has(page(A, "#/people/OWNER/account"), "访问权限");
      run(A, 'ACC.show = {page:"users", k:"code", where:"list", name:"amy", v:"来自人员抽屉的设置码"}');
      has(page(A, "#/people/OWNER/account"), "来自人员抽屉的设置码");
      page(A, "#/people/OWNER");
      ok(!page(A, "#/people/OWNER/account").includes("来自人员抽屉的设置码"), "切回仍显示原文");
      run(A, 'ACC.show = {page:"users", k:"code", where:"list", name:"amy", v:"来自人员抽屉的设置码"}');
      page(A, origin);
      ok(!page(A, "#/people/OWNER/account").includes("来自人员抽屉的设置码"), "关了再开仍显示原文");
    }
  });

  ta("auth", "从组内人员开通账号，设置码跟随原抽屉并在离开后清空", async () => {
    const A = accCtx(OV, ADMIN_ME, "#/people/OWNER");
    run(A, `ACC.at.users = 1; ACC.users = ${JSON.stringify({...USERS, users: USERS.users.filter(u => u.name !== "amy"), person_choices: ["OWNER"]})}; SF = [];
      fetch = (url, opts) => {
        if (url === "api/users/add") {
          SF.push(JSON.parse(opts.body));
          ACC.users.users.push(${JSON.stringify(USERS.users.find(u => u.name === "amy"))});
          return Promise.resolve({ok:true, json:async () => ({code:"开户设置码"})});
        }
        return Promise.resolve({ok:true, json:async () => ACC.users});
      };`);
    has(page(A, "#/people/OWNER"), "开通账号");
    run(A, 'accAct("open-onboard", {n:"OWNER"})');
    const opened = page(A, "#/people/OWNER");
    has(opened, "<b>OWNER</b>"); has(opened, 'data-accf="onboard"'); has(opened, 'class="pop keep"');
    has(opened, "配本机 SSH"); has(opened, "不要（已配好）"); has(opened, "要（需配固定私钥）");
    has(opened, 'aria-checked="true" class="on" data-pop-seg="ss" data-val="0"', "开通弹窗配本机 SSH 默认应为不要（已配好）");
    el(A, "acun").value = "amy";
    await run(A, 'accAct("onboard")');
    ok(run(A, "SF[0].person") === "OWNER" && run(A, "SF[0].ssh_setup") === false, "默认开户应提交 ssh_setup: false");
    has(page(A, "#/people/OWNER"), "开户设置码");
    page(A, "#/people/OWNER/account");
    ok(!page(A, "#/people/OWNER").includes("开户设置码"), "切走后设置码仍显示");
  });

  ta("auth", "人员详情：重置口令确认后发 /api/users/reset 并显示新的设置码；出错写在弹窗里", async () => {
    const A = accCtx(OV, ADMIN_ME, "#/admin/users");
    run(A, `ACC.at.users = 1; ACC.users = ${JSON.stringify(USERS)}; SF = []; FAIL = false; fetch = (u, o) => { SF.push([u, o?.body ? JSON.parse(o.body) : null]);
      if (FAIL) return Promise.resolve({ok: false, status: 409, json: () => Promise.resolve({error: "删不掉：" + ${JSON.stringify(BAD)}})});
      if (u === "api/users/add" || u === "api/users/reset") return Promise.resolve({ok: true, status: 200, json: () => Promise.resolve({code: "ABCD-EFGH-JKLM", msg: "好了"})});
      if (u === "api/users") return Promise.resolve({ok: true, status: 200, json: () => Promise.resolve(ACC.users)});
      return Promise.resolve({ok: true, status: 200, json: () => Promise.resolve(ME)}); }`);
    page(A, "#/admin/users/bob");
    run(A, `accAct("reset", {n: "bob"})`); has(page(A, "#/admin/users/bob"), "重置 bob 的口令");
    await run(A, `accAct("resetgo", {n: "bob"})`);
    ok(run(A, `JSON.stringify(SF.find(x => x[0] === "api/users/reset")[1])`) === '{"name":"bob"}');
    let h = page(A, "#/admin/users/bob"); has(h, "bob 的设置码"); ok(!run(A, "POP"), "成功后弹窗没关");
    page(A, "#/admin/users/amy");
    ok(!page(A, "#/admin/users/bob").includes("ABCD-EFGH-JKLM"), "关闭详情后设置码还在");
    page(A, "#/admin/users/amy");
    run(A, `FAIL = true; accAct("rm", {n: "amy"})`);
    await run(A, `accAct("rmgo", {n: "amy"})`);
    h = page(A, "#/admin/users/amy"); has(h, "删除账号 amy"); has(h, "删不掉：" + BADESC, "错误写在弹窗里、转义");
  });

  ta("auth", "会话失效：取数据拿到 401 就回登录页（带着视图）；项目页从 p/<id>/ 回看板根的登录页", async () => {
    const fx = () => Promise.resolve({ok: false, status: 401, json: () => Promise.resolve({error: "登录已过期或已退出，请重新登录"})});
    const O = mkCtx(ovSrc, OV, {hash: "#/host/srv-a", filename: "overview.js", fetch: fx});
    await run(O, `fetch("/overview.json")`);
    ok(O.location.href === "http://127.0.0.1:8765/login?next=#/host/srv-a", "工作台：" + O.location.href);
    const P = mkCtx(pgSrc, PJ, {filename: "page.js", fetch: fx, hash: "#x"});
    P.location.pathname = "/p/proj-a/"; P.location.href = "http://127.0.0.1:8765/p/proj-a/#x";
    await run(P, `fetch("snapshot.json")`);
    ok(P.location.href === "http://127.0.0.1:8765/login?next=p%2Fproj-a%2F#x", "项目页：" + P.location.href);
    const F = mkCtx(ovSrc, OV, {filename: "overview.js", fetch: fx, protocol: "file:"});
    await run(F, `fetch("x")`); ok(F.location.href.startsWith("file:"), "file:// 打开的不该跳");
  });

  t("auth", "登录页：一个 <script>、能编译；有账号时是登录，名字口令带 autocomplete；没有账号时直接是设口令，写着怎么建第一个管理员", () => {
    new vm.Script(lgSrc, {filename: "login.js"});
    ok((lgHtml.match(/<script/g) || []).length === 1, "登录页不止一个 <script>");
    const L = mkCtx(lgSrc, {empty: false, entry: "lan", entry_name: "内网入口", next: "p/proj-a/", pw_min: 8, lock_min: 15, fails: 5}, {filename: "login.js", hash: ""});
    let h = el(L, "app").innerHTML; clean(h, "登录页");
    has(h, 'autocomplete="username"'); has(h, 'autocomplete="current-password"'); has(h, "内网入口"); has(h, 'method="post"'); ok(!h.includes("labmon user add &lt;"), "有账号还写着建第一个");
    const E = mkCtx(lgSrc, {empty: true, entry: "public", entry_name: "公网入口<b>", next: "", pw_min: 8, lock_min: 15, fails: 5}, {filename: "login.js", hash: ""});
    h = el(E, "app").innerHTML; clean(h, "登录页（没有账号）");
    has(h, "labmon user add &lt;账号&gt; --person &lt;人员名&gt; --admin"); has(h, 'autocomplete="one-time-code"'); has(h, "公网入口&lt;b&gt;");
  });

  ta("auth", "登录页：提交发 api/login，成功回 next（带着视图）；失败写原因、清掉口令", async () => {
    const L = mkCtx(lgSrc, {empty: false, entry: "lan", entry_name: "内网入口", next: "p/proj-a/", pw_min: 8, lock_min: 15, fails: 5}, {filename: "login.js", hash: "#/host/srv-a"});
    L.location.href = "http://127.0.0.1:8765/login?next=p%2Fproj-a%2F#/host/srv-a";
    run(L, `SF = []; OK = false; fetch = (u, o) => { SF.push([u, JSON.parse(o.body)]);
      return Promise.resolve(OK ? {ok: true, status: 200, json: () => Promise.resolve({name: "boss", msg: "已登录"})} : {ok: false, status: 401, json: () => Promise.resolve({error: "登录名或口令不对"})}); }`);
    el(L, "name").value = "boss"; el(L, "pw").value = "wrong";
    fire(L, "submit", {closest: () => null});
    await new Promise(r => setImmediate(r));
    ok(run(L, "JSON.stringify(SF[0])") === JSON.stringify(["api/login", {name: "boss", password: "wrong"}]), "请求：" + run(L, "JSON.stringify(SF)"));
    ok(el(L, "msg").textContent === "登录名或口令不对" && el(L, "pw").value === "", "失败：" + el(L, "msg").textContent);
    // 看板服务正在重启（#177）：不自动重发（输错要计数、设置码只能用一次），说一句再点，不露浏览器的原始报错
    run(L, `F0 = fetch; NF = 0; fetch = () => { NF++; return Promise.reject(new TypeError("Load failed")); }`); el(L, "pw").value = "right-pass";
    fire(L, "submit", {closest: () => null});
    for (let i = 0; i < 20; i++) await Promise.resolve();
    ok(run(L, "NF") === 1 && el(L, "msg").textContent === run(L, "netText()") + "，过几秒再点一次" && !run(L, "document.getElementById('go').disabled"),
       "连不上时：" + run(L, "NF") + " 次，" + el(L, "msg").textContent);
    run(L, "fetch = F0; OK = true"); el(L, "pw").value = "right-pass";
    fire(L, "submit", {closest: () => null});
    await new Promise(r => setImmediate(r));
    ok(L.location.href === "http://127.0.0.1:8765/p/proj-a/#/host/srv-a", "成功后去：" + L.location.href);
  });

  // 反代在前面加了路径前缀（TX 的 nginx：/<前缀>/ → 公网入口，#165）：页面上的请求、链接与跳转都是相对地址，留在前缀下
  ta("auth", "路径前缀（#165）：工作台在 /pfx/、项目页在 /pfx/p/<id>/ 时，取数、写请求、iframe、链接、回登录页与登录后的跳转都留在 /pfx/ 下", async () => {
    const base = "http://127.0.0.1:8765", at = (C, u) => new URL(u, C.location.href).pathname;
    const O = mkCtx(ovSrc, OV, {path: "/pfx/", filename: "overview.js"});
    run(O, `SF = []; fetch = (u, o) => { SF.push(u); return new Promise(() => {}); }`);
    run(O, `collectNow(); collectNow(true); renewAct("reserve", "srv-a"); probeNow("srv-a"); poll()`);
    const sent = run(O, "SF");
    ok(sent.length >= 5 && sent.every(u => at(O, u).startsWith("/pfx/")), "工作台的请求出了前缀：" + JSON.stringify(sent));
    run(O, `CE = document.createElement; FRS = []; document.createElement = t => { const e = CE(t); if (t === "iframe") FRS.push(e); return e; }`);
    page(O, "#/p/proj-a");
    const fr = run(O, `FRS[0]?.src || ""`);
    ok(at(O, fr) === "/pfx/p/proj-a/", "嵌的项目页：" + fr);
    const P = mkCtx(pgSrc, PJ, {path: "/pfx/p/proj-a/", filename: "page.js"}); P.EVD = EVN; run(P, "EV = EVD; render()");
    const top = app(P).split('class="project-feedback"')[0];
    const hrefs = [...top.matchAll(/href="([^"#][^"]*)"/g)].map(m => m[1]);
    ok(hrefs.length >= 2 && hrefs.every(h => at(P, h) === "/pfx/"), "项目页的链接出了前缀：" + JSON.stringify(hrefs));
    const fx = () => Promise.resolve({ok: false, status: 401, json: () => Promise.resolve({error: "登录已过期或已退出，请重新登录"})});
    const O4 = mkCtx(ovSrc, OV, {path: "/pfx/", hash: "#/host/srv-a", filename: "overview.js", fetch: fx});
    await run(O4, `fetch("overview.json")`);
    ok(O4.location.href === base + "/pfx/login?next=#/host/srv-a", "工作台回登录页：" + O4.location.href);
    const P4 = mkCtx(pgSrc, PJ, {path: "/pfx/p/proj-a/", hash: "#x", filename: "page.js", fetch: fx});
    await new Promise(r => setImmediate(r)); P4.location.href = base + "/pfx/p/proj-a/#x";   // 装进来时自己取的那次已经跳过一回（桩里 href 跟着变，浏览器里跳转前不变）
    await run(P4, `fetch("snapshot.json")`);
    ok(P4.location.href === base + "/pfx/login?next=p%2Fproj-a%2F#x", "项目页回登录页：" + P4.location.href);
    const L = mkCtx(lgSrc, {empty: false, entry: "public", entry_name: "公网入口", next: "p/proj-a/", pw_min: 8, lock_min: 15, fails: 5},
                    {path: "/pfx/login", filename: "login.js", hash: "#/host/srv-a"});
    run(L, `SF = []; fetch = (u, o) => { SF.push(u); return Promise.resolve({ok: true, status: 200, json: () => Promise.resolve({name: "boss", msg: "已登录"})}); }`);
    el(L, "name").value = "boss"; el(L, "pw").value = "right-pass";
    fire(L, "submit", {closest: () => null});
    await new Promise(r => setImmediate(r));
    ok(new URL(run(L, "SF[0]"), base + "/pfx/login").pathname === "/pfx/api/login", "登录请求：" + run(L, "SF[0]"));
    ok(L.location.href === base + "/pfx/p/proj-a/#/host/srv-a", "登录后去：" + L.location.href);
  });
  ta("auth", "普通用户入口开放（#211，无池数据时安全降级）：我的资源侧栏、本人服务器/抽屉、本人共享盘与防泄密；poll 带 D.fleet 不误刷", async () => {
    const MEMBER_ME = {...OWNER_ME, fleet_person: "OWNER", pool_member: false};
    const U = accCtx(OVUM, MEMBER_ME);
    // 1. 侧栏顶层含「主机」「共享盘」，折叠「主机」末含「+ 接入主机」，底部「管理」含「记录」，不含「人员」「保活守护」与旧路由（#775）
    const sd = side(U);
    has(sd, 'href="#/hosts"'); has(sd, 'href="#/disk"'); has(sd, 'href="#/ext/new"'); has(sd, 'data-sec="manage"');
    ok(!sd.includes("#/fleet/"), "侧栏不得残留任何旧 #/fleet/ 路由");
    ok(!sd.includes("#/people"), "普通用户侧栏不得出现人员与账号");
    // 2. 我的服务器页：含本人 srv-b、保留借用人名 ME、屏蔽对方项目 proj-b 与他人服务器、无平台操作与旧入池按钮
    const fl = page(U, "#/hosts/scm"); clean(fl, "普通用户我的服务器");
    has(fl, "OWNER"); has(fl, "借给 ME");
    for (const bad of ["PERSON3", "PERSON4", "PERSON7", "srv-d", "srv-e", "srv-h", "proj-b", 'data-fop="sync"', 'data-drw="#/hosts/scm/renew"', "入池设置"]) {
      ok(!fl.includes(bad), "我的服务器页泄露或多余：" + bad);
    }
    // 3. 本人服务器抽屉：可打开且不含平台操作按钮/开机参数/人员链接/旧入池按钮
    const drw = (X, r) => { page(X, r); return run(X, 'DKEY ? document.getElementById("drwp").innerHTML : ""'); };
    const srv = drw(U, "#/hosts/scm/srv/srv-b"); clean(srv, "普通用户本人服务器抽屉");
    has(srv, "OWNER"); has(srv, "已借给 ME"); has(srv, "<span>借用人</span><span>ME</span>");
    for (const bad of ['data-fop="wiz"', 'data-probe=', 'data-drw="#/people', "开机参数", "proj-b", 'data-lend=']) {
      ok(!srv.includes(bad), "本人服务器抽屉泄露或多余：" + bad);
    }
    // 4. 共享盘页：仅总盘 + 本人 OWNER 目录，无他人目录与归属表单
    const dk = page(U, "#/disk"); clean(dk, "普通用户共享盘");
    has(dk, "OWNER"); has(dk, "owner/archives"); has(dk, "其他已用");
    for (const bad of ["PERSON3", "stray_dir", 'data-disk="own"', "设置提醒线"]) {
      ok(!dk.includes(bad), "普通用户共享盘泄露或多余：" + bad);
    }
    // 5. #/fleet/pool 访问安全降级不报错
    clean(page(U, "#/fleet/pool"), "普通用户访问旧 #/fleet/pool 安全降级");
    ok(!run(U, "DKEY"), "访问已删除的 #/fleet/pool 不该打开抽屉");
    // 6. #/people 拦截
    has(page(U, "#/people"), "组内人员与账号管理只有管理员看得到");
    // 7. poll() 角色变化判定回归：普通用户收到含 D.fleet(scope=self) 的快照不 reload；收到管理员快照（无 access）触发 reload
    run(U, `RELOADED = 0; location.reload = () => { RELOADED++; };
      fetch = () => Promise.resolve({ok: true, json: async () => JSON.parse(JSON.stringify(D))});`);
    await run(U, "poll()");
    ok(run(U, "RELOADED") === 0, "普通用户收到含本人 D.fleet 的快照误触发了 location.reload");
    run(U, `fetch = () => Promise.resolve({ok: true, json: async () => (${JSON.stringify(OV)})});`);
    await run(U, "poll()");
    ok(run(U, "RELOADED") === 1, "普通用户变成管理员快照时未触发 location.reload");
    // 管理员收到降级后的普通用户快照（fleet.ops 缺失）应触发 reload
    const A = accCtx(OV, ADMIN_ME);
    run(A, `RELOADED = 0; location.reload = () => { RELOADED++; };
      fetch = () => Promise.resolve({ok: true, json: async () => (${JSON.stringify(OVUM)})});`);
    await run(A, "poll()");
    ok(run(A, "RELOADED") === 1, "管理员被降级为普通用户快照时未触发 location.reload");
  });
  ta("auth", "共有型算力池前端权限隔离、独占池屏蔽与首页 noHost 提示收口（#212）", async () => {
    // 1. 普通池成员（OVUP）：侧栏见「算力池」，#/pool 见所属池与共享队列的统计数，绝不泄露 members
    const P_ME = {...OWNER_ME, hosts: [], pools: ["pool"], pool_member: true};
    const UP = accCtx(OVUP, P_ME);
    has(side(UP), 'href="#/pool"', "池成员侧栏应有算力池入口");
    const pp = page(UP, "#/pool"); clean(pp, "池成员 #/pool");
    has(pp, "共有算力池"); has(pp, "共享清单 1 条；认领中 srv-a 2 行；积压 3 行");
    ok(!pp.includes("amy、bob"), "池成员 #/pool 泄露成员名单");
    // 2. 非池成员（OVU）：侧栏无算力池入口，#/pool 提示无可用共有池
    const UN = accCtx(OVU, {...OWNER_ME, pools: [], pool_member: false});
    ok(!side(UN).includes('href="#/pool"'), "非池成员侧栏不该出现算力池");
    has(page(UN, "#/pool"), "没有可用的共有型算力池");
    // 3. 首页 noHost 收口：① 算力池成员（无单独分配主机、D.hosts 为空）不算缺主机，不弹“你的账号还没有能用的主机”
    const poolOnlySnap = {...JSON.parse(JSON.stringify(OVUP)), hosts: [], projects: []};
    const hpPool = page(accCtx(poolOnlySnap, P_ME), "#/"); clean(hpPool, "仅池成员首页");
    ok(!hpPool.includes("你的账号还没有能用的主机"), "池成员不该弹无可用主机提示");
    has(hpPool, "共有算力池");
    // 4. 首页 noHost 收口：② 无分配主机、不在共有池，但名下持有 1 台组内服务器时给明确提示（#212、#224）
    const fleetOnlySnap = {...JSON.parse(JSON.stringify(OVUM)), hosts: [], projects: [], pool: null};
    const hpFleet = page(accCtx(fleetOnlySnap, {...OWNER_ME, hosts: [], pools: [], pool_member: false}), "#/"); clean(hpFleet, "仅名下有组内服务器首页");
    has(hpFleet, '你名下有 1 台组内服务器（当前暂未接入调度，可在<a href="#/hosts/scm">平台服务器</a>查看）');
    ok(!hpFleet.includes("你的账号还没有能用的主机"), "名下有组内服务器时不该再笼统说没有能用的主机");
    // 5. 首页 noHost 收口：③ 既无主机、不在池、名下也无组内服务器时保留原提示并补充加入共有池引导
    const emptySnap = {...JSON.parse(JSON.stringify(OVU)), hosts: [], projects: [], pool: null, fleet: null};
    const hpEmpty = page(accCtx(emptySnap, {...OWNER_ME, hosts: [], pools: [], pool_member: false}), "#/");
    has(hpEmpty, "你的账号还没有能用的主机"); has(hpEmpty, "加入共有算力池");
    // 6. 独占共有池主机：regTo / csStaticOpts / adoptSrc 全部屏蔽单台直投
    const exSnap = JSON.parse(JSON.stringify(OV));
    exSnap.hosts[0].pool_id = "shared"; exSnap.hosts[0].pool_label = "共有池"; exSnap.hosts[0].pool_exclusive = true;
    exSnap.hosts[0].status.queues = []; exSnap.regs[0].queues = [];
    const EX = accCtx(exSnap, ADMIN_ME);
    ok(!run(EX, 'csStaticOpts().some(h => h.id === "srv-a")'), "独占池单台主机不应出现在可用算力静态主机勾选列表");
    ok(run(EX, 'adoptSrc(D.hosts[0])') === null, "独占池单台主机不应出接上卡");
    ok(!run(EX, 'regTo(D.regs[1], "proj-b").some(t => t.id === "srv-a")'), "独占池单台主机不应出现在换到目标列表");
    has(page(EX, "#/host/srv-a"), "独占 · 请经池入口提交");
    // 7. canUseHost 多池与单池别名 + evil 转义 + poll 同步 access.pools
    const M1 = accCtx(OVUP, {...OWNER_ME, pools: ["pool:a100"], pool_member: true});
    ok(run(M1, 'canUseHost("pool:a100") && canUseHost("pool") && !canUseHost("pool:other")'), "单命名池权限判定不对");
    const M2 = accCtx(OVUP, {...OWNER_ME, pools: ["pool:a100", "pool:4090"], pool_member: true});
    ok(run(M2, 'canUseHost("pool:a100") && canUseHost("pool:4090") && !canUseHost("pool")'), "多命名池权限判定不对");
    clean(page(ovCtx(OVE, RRE), "#/pool"), "evil #/pool");
    run(UN, `fetch = () => Promise.resolve({ok: true, json: async () => (${JSON.stringify(OVUP)})});`);
    await run(UN, "poll()");
    ok(run(UN, 'ME.pool_member === true && JSON.stringify(ME.pools) === JSON.stringify(["pool"])'), "poll 未同步 D.access.pools 到 ME");
  });
  ta("auth", "已开账号的组员服务器自动接入调度、我的服务器切换与首页 noHost 仅监控收口（#224）", async () => {
    const S = JSON.parse(JSON.stringify(OVUM));
    const srv = S.fleet.servers[0];
    srv.id = "srv-own"; srv.holder = "OWNER"; srv.borrow = null;
    srv.manage = {on: true, auto: true, opt_out: false, hosted: false, account: "owner", can_toggle: true, worker_up: true, why: "已接入本人调度（worker 运行中）"};
    const hostObj = {...JSON.parse(JSON.stringify(OV.hosts[0])), id: "srv-own", label: "node9（OWNER）", member_auto: true,
      caps: {...OV.hosts[0].caps, source: "member", tenancy: "member_auto"}, tags: [{k: "tenancy", text: "个人", tip: "组员本人自动接入的服务器，仅运行本人项目"}]};
    S.hosts = [hostObj];
    S.projects = [];
    S.pool = null;
    const U_ME = {...OWNER_ME, hosts: ["srv-own"], fleet_person: "OWNER", pools: [], pool_member: false, write: true, admin: false};
    const UC = accCtx(S, U_ME);
    // 1. 总览：自动接入后不再报 noHost，主机卡展示统一标签「个人」
    const hp = page(UC, "#/"); clean(hp, "#224 自动接入总览");
    ok(!hp.includes("你的账号还没有能用的主机"), "自动接入后不应出现无可用主机提示");
    has(hp, ">个人</span>"); has(hp, "node9（OWNER）");
    // 2. 「平台服务器」卡片与抽屉展示「已接入调度」、调度接入行、切为仅监控弹窗与 worker 节
    const fl = page(UC, "#/hosts/scm"); clean(fl, "#224 平台服务器卡片");
    has(fl, "已接入调度");
    const drw = page(UC, "#/hosts/scm/srv/srv-own"); clean(drw, "#224 服务器抽屉");
    has(drw, "调度接入"); has(drw, "已接入本人调度（worker 运行中）"); has(drw, "切为仅监控"); has(drw, "<b>worker</b>"); has(drw, "#/host/srv-own");
    // 3. 「我的账号」页头保留紧凑数字摘要，不再重复「我的算力」表；在平台服务器抽屉操作切为仅监控
    const me = page(UC, "#/me"); clean(me, "#224/#756 我的账号瘦身");
    ok(!me.includes("<b>我的算力</b>"), "#/me 不应再渲染重复的「我的算力」表");
    has(me, "可用 1 台主机");
    // 4. 在平台服务器抽屉点开弹窗并确认提交 POST api/fleet/manage（切为仅监控）
    run(UC, `POSTED = []; fetch = (u, o) => { POSTED.push([u, o?.body]); return Promise.resolve({ok: true, json: async () => ({id: "srv-own", on: false, msg: "已切为仅监控", manage: {on: false, auto: false, opt_out: true, hosted: false, account: "owner", can_toggle: true, worker_up: false, why: "已切为仅监控（不自动拉起 worker）"}})}); }; poll = () => {};`);
    await run(UC, 'manageAct("pick", {id: "srv-own", where: "drw"})');
    const drwPop = page(UC, "#/hosts/scm/srv/srv-own"); clean(drwPop, "#224 切为仅监控弹窗");
    has(drwPop, "容器内正在跑的任务不受影响"); has(drwPop, "确认切为仅监控");
    await run(UC, 'manageAct("go", {id: "srv-own", on: "0", where: "drw"})');
    ok(run(UC, 'POSTED.length === 1 && POSTED[0][0] === "api/fleet/manage" && JSON.parse(POSTED[0][1]).on === false'), "未正确发送 POST api/fleet/manage");
    ok(run(UC, 'D.fleet.servers[0].manage.opt_out === true'), "切为仅监控后未原地更新 manage 状态");
    // 5. 切为仅监控后若无其他主机，首页 noHost 精准提示「处于仅监控状态」并引导去「我的服务器」或「我的账号」一键重接
    const S2 = JSON.parse(JSON.stringify(S));
    S2.hosts = [];
    S2.fleet.servers[0].manage = {on: false, auto: false, opt_out: true, hosted: false, account: "owner", can_toggle: true, worker_up: false, why: "已切为仅监控（不自动拉起 worker）"};
    const UC2 = accCtx(S2, {...U_ME, hosts: []});
    const hp2 = page(UC2, "#/"); clean(hp2, "#224 仅监控首页 noHost");
    has(hp2, "处于仅监控状态"); has(hp2, "一键重新接入本人调度");
    has(page(UC2, "#/hosts/scm"), "仅监控");
    has(page(UC2, "#/hosts/scm/srv/srv-own"), "接入调度");
    // 6. 管理员在组内页与抽屉可看到并代切换，恶意 why 必须转义
    const S3 = JSON.parse(JSON.stringify(OV));
    S3.fleet.servers.find(x => x.id === "srv-d").manage.why = "原因" + BAD;
    const AC = accCtx(S3, ADMIN_ME);
    clean(page(AC, "#/hosts/scm"), "#224 管理员组内页转义");
    clean(page(AC, "#/hosts/scm/srv/srv-d"), "#224 管理员抽屉转义");
    has(page(AC, "#/hosts/scm/srv/srv-d"), "接入调度");
    // 7. #236：manage 受阻（manual_stopped）与拉起失败（relaunch_failed）徽标、恢复拉起弹窗，以及他人 member_auto 不进管理员可用算力/adoptCard/regTo
    const S4 = JSON.parse(JSON.stringify(OV));
    S4.fleet.servers.find(x => x.id === "srv-d").manage = {
      on: true, auto: true, opt_out: false, hosted: false, account: "person3", can_toggle: true, worker_up: false,
      state: "manual_stopped", blocked: true, why: "已接入本人调度，但已手动停用 worker（2026-11-27 12:00:00），不自动拉起",
    };
    S4.fleet.servers.find(x => x.id === "srv-g").manage = {
      on: true, auto: true, opt_out: false, hosted: false, account: "person6", can_toggle: true, worker_up: false,
      state: "relaunch_failed", blocked: false, why: "已接入本人调度，但上次自动拉起失败（退出码 3）：PermissionError，10 分钟后重试",
    };
    const maOther = {...JSON.parse(JSON.stringify(OV.hosts[0])), id: "srv-other-ma", label: "node9（ALICE）", member_auto: true, member_account: "alice",
      caps: {...OV.hosts[0].caps, source: "member", tenancy: "member_auto"}, status: {...JSON.parse(JSON.stringify(OV.hosts[0].status)), queues: []}};
    S4.hosts.push(maOther);
    S4.regs.push({host: "srv-other-ma", label: "node9（ALICE）", state: "active", home: S4.regs[0].home, standalone: false, stale: false, queues: []});
    const AC4 = accCtx(S4, ADMIN_ME);
    const fl4 = page(AC4, "#/hosts/scm"); clean(fl4, "#236 组内页受阻与拉起失败徽标");
    has(fl4, "接入受阻"); has(fl4, "拉起失败");
    const drw4 = page(AC4, "#/hosts/scm/srv/srv-d"); clean(drw4, "#236 手动停用抽屉含恢复拉起");
    has(drw4, "已手动停用 worker"); has(drw4, "恢复拉起");
    run(AC4, `POSTED = []; fetch = (u, o) => { POSTED.push([u, o?.body]); return Promise.resolve({ok: true, json: async () => ({id: "srv-d", on: true, msg: "已重新接入", manage: {on: true, auto: true, opt_out: false, hosted: false, account: "person3", can_toggle: true, worker_up: false, state: "pending", blocked: false, why: "已接入本人调度（等待自动拉起 worker）"}})}); }; collectNow = () => {};`);
    await run(AC4, 'manageAct("pick", {id: "srv-d", where: "drw", k: "fman-drw-res"})');
    has(page(AC4, "#/hosts/scm/srv/srv-d"), "确认恢复拉起");
    await run(AC4, 'manageAct("go", {id: "srv-d", on: "1", where: "drw"})');
    ok(run(AC4, 'POSTED.length === 1 && POSTED[0][0] === "api/fleet/manage" && JSON.parse(POSTED[0][1]).on === true'), "#236 恢复拉起未提交 on:true");
    // 前端双保险：他人 member_auto 不出现在可用算力静态机列表、adoptCard、也不进 regTo
    ok(!run(AC4, 'csStaticOpts().some(h => h.id === "srv-other-ma")'), "#236 他人 member_auto 不应出现在可用算力静态机列表");
    ok(run(AC4, 'adoptSrc(D.hosts.find(h => h.id === "srv-other-ma")) === null'), "#236 他人 member_auto 不应出现 adoptCard");
    ok(!run(AC4, 'regTo(D.regs[0], "proj-a").some(t => t.id === "srv-other-ma")'), "#236 他人 member_auto 不应出现在 regTo");
    // alertsOf 对 stopped_blocks=false（历史纯时间戳）提示将自动拉起，对 stopped_blocks=true（manual:）提示已手动停用
    const alLegacy = run(AC4, 'alertsOf({id:"m1",label:"M1",auto:true,member_auto:true,error:null,status_error:null,lan_off:false,status:{t:1},worker_up:false,stopped:"2026-11-27 06:31:36",stopped_blocks:false}).map(x=>x.msg).join("\\n")');
    has(alLegacy, "看板会自动拉起");
    const alMan = run(AC4, 'alertsOf({id:"m1",label:"M1",auto:true,member_auto:true,error:null,status_error:null,lan_off:false,status:{t:1},worker_up:false,stopped:"manual:2026-11-27 12:00:00",stopped_blocks:true}).map(x=>x.msg).join("\\n")');
    has(alMan, "已手动停用"); ok(!alMan.includes("看板会自动拉起"), "手动停用不应提示自动拉起");
  });
  ta("overview", "#241/#395 补齐前端实用入口：我的 Colab 近期用量、本地工作盘清理、单机指令撤销与普通用户空态导航", async () => {
    // 1. 「Colab」独立子页（#/hosts/colab）：复用唯一 myColabBody，无头 CLI 命令块已移除；「我的账号（#/me）」不再重复展示 Colab
    const colabCtx = mkCtx(ovSrc, OV, {hash: "#/hosts/colab", filename: "overview.js", path: "/pfx/"});
    const colabHtml = page(colabCtx, "#/hosts/colab");
    clean(colabHtml, "Colab 独立子页");
    has(colabHtml, "我的 Colab"); has(colabHtml, "尚未同步余额");
    ok(!colabHtml.includes("默认关闭") && !colabHtml.includes("开启总览摘要"), "Colab 独立子页不应再显示手动开关与默认关闭字样");
    has(colabHtml, "近期使用情况"); has(colabHtml, "近 7 天"); has(colabHtml, "近 30 天");
    ok(!colabHtml.includes("google-colab-cli 无头接入"), "我的 Colab 不应再保留 google-colab-cli 无头接入命令块");
    ok(!colabHtml.includes('href="api/client/ephemeral.py"'), "我的 Colab 不应再保留 labmon_ephemeral.py 下载链接");
    const meHtml = page(colabCtx, "#/me");
    ok(!meHtml.includes("我的 Colab"), "#/me 收口后不应再重复渲染我的 Colab");

    // 2. 独立主机本地工作盘缓存预览与清理（POST /api/worker/clean）
    const S = JSON.parse(JSON.stringify(OV));
    const ext = JSON.parse(JSON.stringify(OV.hosts[0]));
    Object.assign(ext, {
      id: "ext-1", label: "外租机-1", standalone: true, worker_up: true, error: null, owner: "alice",
      platform: null, platform_kind: "other", lw: null, lease_end: null, borrow: null,
      caps: {...OV.hosts[0].caps, home: ["local", "ext-1"], disk_scan: "work", claim: false, lifetime: "leased", platform_ops: "remind", tenancy: "personal", keepalive: "none", pool: null},
      work_disk: {root: "/data/work", total: 200 * 1024 ** 3, free: 80 * 1024 ** 3, work_b: 12 * 1024 ** 3, warn_gb: 20, stop_gb: 10, projects: {"proj-a": {b: 8 * 1024 ** 3}}, dirs: [], reclaimable: []},
    });
    S.hosts.push(ext);
    const calls = [];
    let cleanOut = "可清理 2 项，共 1.5 GiB（目录：/data/work/.tmp；预览模式未删除）：\n  [缓存] proj-a  1.2 GiB  (/data/work/.tmp/cache/proj-a)\n  [单格临时] " + BAD;
    const fakeFetch = async (u, o) => {
      const body = o?.body ? JSON.parse(o.body) : null;
      if (u.startsWith("api/")) calls.push([u, body]);
      if (u === "api/worker/clean") return {ok: true, status: 200, json: async () => ({rc: 0, out: body.yes ? "已清理 2 项，释放 1.5 GiB" : cleanOut, err: ""})};
      if (u === "api/override/undrain") return {ok: true, status: 200, json: async () => ({rc: 0, out: "[srv-a] 已撤销 drain", err: ""})};
      if (u === "api/override/resume") return {ok: true, status: 200, json: async () => ({rc: 0, out: "[srv-a] 已恢复 proj-b", err: ""})};
      return {ok: true, status: 200, json: async () => structuredClone(S)};
    };
    const A = mkCtx(ovSrc, S, {hash: "#/host/ext-1", filename: "overview.js", fetch: fakeFetch});
    A.RR = RR; A.RTAB = "lw";
    run(A, `recs = () => ({rows: RR, gen: D.generated, more: false}); ST.get = (k, d) => k === "cardOpen" ? {"rec:host": 1} : k === "recTab" ? {host: "lw"} : d;`);
    const hp = page(A, "#/host/ext-1");
    clean(hp, "独立主机工作盘页");
    has(hp, 'data-wclean="open" data-host="ext-1" data-where="block"');
    await run(A, `wcleanAct("open", {host: "ext-1", where: "block"})`);
    const popHtml = page(A, "#/host/ext-1");
    clean(popHtml, "工作盘清理预览弹窗");
    has(popHtml, "可清理 2 项，共 1.5 GiB");
    has(popHtml, "清空范围：此主机全部项目的 <code>.tmp/{cache,jobs}</code>");
    has(popHtml, "删除后不可恢复");
    has(popHtml, "绝不触碰 <code>projects/</code>");
    has(popHtml, 'type="checkbox" data-pack');
    ok(/data-wclean="go"[^>]*disabled/.test(popHtml), "未勾选风险确认时确认按钮应禁用");
    ok(JSON.stringify(calls[0]) === JSON.stringify(["api/worker/clean", {host: "ext-1", dry_run: true}]), "预览请求参数不对：" + JSON.stringify(calls[0]));
    // 未勾选风险确认直接调 go 必须拦截
    await run(A, `wcleanAct("go", {host: "ext-1", where: "block"})`);
    ok(calls.length === 1, "未勾选风险确认不应发起清理请求");
    // 勾选风险确认后启用并可提交
    fire(A, "change", {type: "checkbox", checked: true, dataset: {pack: ""}, classList: {contains: () => false}});
    ok(!/data-wclean="go"[^>]*disabled/.test(page(A, "#/host/ext-1")), "勾选风险确认后确认按钮应启用");
    await run(A, `wcleanAct("go", {host: "ext-1", where: "block"})`);
    ok(JSON.stringify(calls[1]) === JSON.stringify(["api/worker/clean", {host: "ext-1", yes: true}]), "确认清理请求参数不对：" + JSON.stringify(calls[1]));
    has(page(A, "#/host/ext-1"), "已清理 2 项，释放 1.5 GiB");
    // 无可清理项时确认按钮禁用
    cleanOut = "没有可清理的自管缓存或已结束单格临时目录（目录：/data/work/.tmp）";
    await run(A, `wcleanAct("open", {host: "ext-1", where: "block"})`);
    const emptyPop = page(A, "#/host/ext-1");
    ok(/data-wclean="go"[^>]*disabled/.test(emptyPop), "无可清理项时确认按钮应禁用");
    // 离线主机按钮灰显
    run(A, `D.hosts.find(h => h.id === "ext-1").worker_up = false; POP = null;`);
    has(page(A, "#/host/ext-1"), 'disabled data-tip="worker 未运行或主机离线，无法清理缓存"');
    // 普通用户：多项目用紧凑药丸选项目（无下拉框），自动带 project；无权主机或只读用户不显示
    const userMe = {name: "alice", role: "user", role_name: "普通用户", scopes: ["project", "read"], admin: false, ops: false, write: true, account: true, hosts: ["ext-1", "srv-a"], own: ["proj-a", "proj-b"], pools: []};
    const uCalls = [];
    const U = mkCtx(ovSrc, S, {hash: "#/host/ext-1", filename: "overview.js", me: userMe, fetch: async (u, o) => {
      const body = o?.body ? JSON.parse(o.body) : null;
      if (u.startsWith("api/")) uCalls.push([u, body]);
      return {ok: true, status: 200, json: async () => ({rc: 0, out: "可清理 1 项，共 200 MiB", err: ""})};
    }});
    await run(U, `wcleanAct("open", {host: "ext-1", where: "block"})`);
    const uPop = run(U, `workDiskBlock(D.hosts.find(h => h.id === "ext-1").work_disk, D.hosts.find(h => h.id === "ext-1"))`);
    ok(!uPop.includes("<select"), "普通用户选项目不应使用下拉框");
    has(uPop, 'class="seg form-seg"'); has(uPop, 'data-wclean="proj"'); has(uPop, 'data-p="proj-a"'); has(uPop, 'data-p="proj-b"');
    has(uPop, "清空范围：项目 <code>proj-a</code> 的 <code>.tmp/{cache,jobs}</code>");
    ok(JSON.stringify(uCalls[0]) === JSON.stringify(["api/worker/clean", {host: "ext-1", project: "proj-a", dry_run: true}]), "普通用户应带 project：" + JSON.stringify(uCalls[0]));
    const roUser = {...userMe, write: false, scopes: ["read"]};
    const RO = mkCtx(ovSrc, S, {hash: "#/host/ext-1", filename: "overview.js", me: roUser});
    ok(!run(RO, `workCleanPop(D.hosts.find(h => h.id === "ext-1"), "block")`), "只读用户不应显示清理按钮");

    // 3. 临时指令表单机撤销按钮（POST /api/override/undrain & /api/override/resume）
    calls.length = 0;
    run(A, `D.hosts[0].status.overrides = [{kind: "drain", target: null}, {kind: "pause", target: "proj-b", by: "boss"}]; POP = null;`);
    run(A, `ovrUndoAct("open", {kind: "drain", host: "srv-a", target: ""})`);
    await run(A, `ovrUndoAct("go", {kind: "drain", host: "srv-a", target: ""})`);
    ok(JSON.stringify(calls[0]) === JSON.stringify(["api/override/undrain", {target: "srv-a"}]), "undrain 请求不对：" + JSON.stringify(calls[0]));
    run(A, `ovrUndoAct("open", {kind: "pause", host: "srv-a", target: "proj-b"})`);
    await run(A, `ovrUndoAct("go", {kind: "pause", host: "srv-a", target: "proj-b"})`);
    ok(JSON.stringify(calls[1]) === JSON.stringify(["api/override/resume", {target: "proj-b", hosts: ["srv-a"]}]), "resume 请求不对：" + JSON.stringify(calls[1]));
    // 普通用户权限边界：自己下的单机 pause 可撤；别人下的单机 pause 与单机 drain 保留只读 CLI
    const uOvr = run(U, `ovrTable([
      {kind: "pause", target: "proj-a", by: "alice", h: D.hosts[0]},
      {kind: "pause", target: "proj-a", by: "boss", h: D.hosts[0]},
      {kind: "drain", target: null, h: D.hosts[0]},
    ], true)`);
    clean(uOvr, "普通用户临时指令表");
    ok((uOvr.match(/data-ovr="open"/g) || []).length === 1, "普通用户只能撤销自己下的单机 pause：" + uOvr);
    ok(!uOvr.includes("labmon resume") && !uOvr.includes("labmon undrain"), "无权临时指令行不应暴露裸 CLI：" + uOvr);
    ok((uOvr.match(/联系管理员/g) || []).length === 2, "无权临时指令行应提示联系管理员：" + uOvr);

    // 4. 普通用户空态导航闭环
    const emptySnap = JSON.parse(JSON.stringify(OVS));
    emptySnap.hosts = []; emptySnap.projects = []; emptySnap.pool = {pools: []};
    emptySnap.fleet = {scope: "self", mine: [], servers: [{id: "srv-me", holder: "alice", off: true, manage: {on: false, opt_out: false}}]};
    const meEmpty = {...userMe, hosts: [], own: []};
    const E1 = mkCtx(ovSrc, emptySnap, {hash: "#/", filename: "overview.js", me: meEmpty});
    const h1 = page(E1, "#/");
    clean(h1, "普通用户有组员机空态");
    has(h1, 'href="#/hosts/scm">前往平台服务器</a>');
    has(h1, 'data-drw="#/ext/new">接入主机</button>');
    // 有项目但无主机（进入主机表空态行）
    emptySnap.projects = [OV.projects[0]];
    const E2 = mkCtx(ovSrc, emptySnap, {hash: "#/", filename: "overview.js", me: meEmpty});
    const h2 = page(E2, "#/");
    clean(h2, "普通用户主机表空态");
    has(h2, "当前没有可用主机");
    has(h2, 'href="#/hosts/scm">前往平台服务器</a>接入名下组员机');
    has(h2, 'data-drw="#/ext/new">接入主机</button>');
    // 只读普通用户不显示接入主机
    const E3 = mkCtx(ovSrc, emptySnap, {hash: "#/", filename: "overview.js", me: {...meEmpty, write: false, scopes: ["read"]}});
    ok(!page(E3, "#/").includes("接入主机"), "只读用户空态不应显示接入主机");
  });
  ta("auth", "#352 推送弹窗指引、类别开关免重填密钥、令牌/Colab 提示与无项目空首页引导", async () => {
    const userCats = [
      {id: "project_alert", label: "项目异常与告警", desc: "项目任务、磁盘、等待会话等给用户的告警"},
      {id: "host_lease", label: "主机掉线与租期", desc: "可用主机与本人服务器的掉线、恢复、租期到期及保卡提醒"},
    ];
    const adminCats = [
      ...userCats,
      {id: "fleet_ops", label: "组内运维与平台操作", desc: "续租、开关机、换节点、开机、借用与共享盘告警"},
      {id: "service", label: "看板服务与主备", desc: "看板宿主机体检与主备服务租约切换"},
    ];
    const uMe = {
      ...OWNER_ME,
      push: {set: true, kind: "bark", target: "Bark https://api.day.app，设备 key abc…yz，推送加密", mute: ["host_lease"], cats: userCats},
    };
    const aMe = {
      ...ADMIN_ME,
      push: {set: false, mute: [], cats: adminCats},
    };
    // 1. 普通用户推送页：仅见普通类别平铺在卡片内、Bark/ntfy 动态指引、测试推送提示、点击类别直接保存免重填密钥
    const U = accCtx(OVU, uMe, "#/me/push");
    run(U, "ACC.at.me = 1; ACC.me = " + JSON.stringify(uMe));
    run(U, 'accAct("push")');
    const barkH = page(U, "#/me/push");
    clean(barkH, "#352 bark push popup");
    has(barkH, "App Store 下载 Bark App", "Bark 弹窗应有填写指引");
    has(barkH, "测试推送", "推送页应有测试推送引导与按钮");
    has(barkH, 'data-pushcat="project_alert"'); has(barkH, 'data-pushcat="host_lease"');
    ok(!barkH.includes('data-pushcat="fleet_ops"'), "普通用户不应看到管理员专属推送类别");
    has(barkH, "已关闭类别：主机掉线与租期", "卡片摘要应展示已关闭类别");
    // 切换到 ntfy 动态展示 ntfy 指引
    run(U, 'POP.kind = "ntfy"; render(false)');
    const ntfyH = el(U, "view").innerHTML;
    has(ntfyH, "ntfy App", "ntfy 弹窗应展示 ntfy 填写指引");
    has(ntfyH, "ntfy.sh", "ntfy 弹窗应说明公开服免令牌");
    // 卡片内直接切换类别开关，立即调用 api/push 仅传 mute 保留原密钥；连续切换两个类别即使 /api/me 尚未返回也不互相覆盖
    run(U, 'popClose(); SF = []; fetch = (u, o) => { if (u === "api/me") return new Promise(() => {}); SF.push([u, JSON.parse(o.body)]); const b = JSON.parse(o.body); return Promise.resolve({ok: true, status: 200, json: async () => ({msg: "已更新推送类别偏好", push: {...ACC.me.push, mute: b.mute}})}); };');
    await run(U, 'pushCatToggle("project_alert", false)');
    await run(U, 'pushCatToggle("host_lease", true)');
    const sent = run(U, "SF");
    ok(sent.length === 2 && sent[0][0] === "api/push" && sent[1][0] === "api/push", "连续改开关应分别调用 api/push");
    ok(JSON.stringify(sent[0][1]) === JSON.stringify({mute: ["host_lease", "project_alert"]}), "第一次改开关应保留原静音并追加 project_alert");
    ok(JSON.stringify(sent[1][1]) === JSON.stringify({mute: ["project_alert"]}), "第二次改开关在 /api/me 未返回前应基于首次结果同步更新，不覆盖已保存静音");

    // 2. 管理员推送卡片应看到管理员类别，且恶意类别文字被转义
    const A = accCtx(OV, aMe, "#/me/push");
    const badCats = [...adminCats, {id: "fleet_ops", label: "组内" + BAD, desc: "说明" + BAD}];
    run(A, "ACC.at.me = 1; ACC.me = " + JSON.stringify({...aMe, push: {...aMe.push, set: true, kind: "bark", target: "Bark https://api.day.app", cats: badCats}}));
    const admH = page(A, "#/me/push");
    clean(admH, "#352 admin push cats xss");
    has(admH, 'data-pushcat="fleet_ops"'); has(admH, 'data-pushcat="service"');

    // 2b. #811 同渠道换 key 传 keep_credentials、接通 clear_secret、切换保留草稿、24h 已用量与人员抽屉推送状态
    const uMe811 = {
      ...OWNER_ME,
      push: {
        set: true, kind: "bark", server: "https://bark.lab.example", encrypted: true, token: false,
        target: "Bark https://bark.lab.example，设备 key abc…yz，推送加密",
        mute: [], cats: userCats,
        session: {projects: ["*"], tz: "Asia/Shanghai", cn_holidays: true, windows: [{days: [1, 2, 3, 4, 5], start: "18:30", end: "09:00"}]},
        session_status: {allowed: true, code: "ok", reason: "命中当前允许推送时段", day_kind: "weekday", holiday_status: {years: [2026, 2027]}},
        session_quota: {used: 3, limit: 30},
      },
    };
    const U8 = accCtx(OVU, uMe811, "#/me/push");
    run(U8, "ACC.at.me = 1; ACC.me = " + JSON.stringify(uMe811));
    run(U8, 'accAct("push")');
    const h8 = page(U8, "#/me/push");
    clean(h8, "#811 push popup & card");
    has(h8, "24 小时已用 3 / 30 条", "#/me/push 应展示 24 小时会话推送已用量");
    has(h8, "push-pop-form", "推送弹窗应使用 push-pop-form 样式类");
    has(h8, "data-pushclear", "已设加密密钥的同渠道弹窗应显示单独清除勾选框");
    has(h8, "https://bark.lab.example", "同渠道自建服弹窗应提示自动保留自建地址");
    // 切换 Bark / ntfy 保留各自输入草稿
    run(U8, 'POP.drafts.bark.key = "NEW_BARK_KEY"; POP.kind = "ntfy"; render(false); POP.drafts.ntfy.key = "MY_NTFY_TOPIC"; POP.kind = "bark"; render(false);');
    ok(run(U8, 'POP.drafts.bark.key') === "NEW_BARK_KEY" && run(U8, 'POP.drafts.ntfy.key') === "MY_NTFY_TOPIC", "切换 Bark/ntfy 应保留各自草稿");
    // 同渠道换 key 留空加密密钥提交时必须传 keep_credentials: true
    run(U8, 'SF = []; fetch = (u, o) => { SF.push([u, JSON.parse(o.body)]); return Promise.resolve({ok: true, status: 200, json: async () => ({msg: "存好了"})}); };');
    await run(U8, 'accAct("pushgo")');
    const sSwap = run(U8, "SF");
    ok(sSwap.length === 1 && sSwap[0][1].keep_credentials === true && sSwap[0][1].bark?.key === "NEW_BARK_KEY" && !("encrypt_key" in sSwap[0][1].bark),
      "同渠道换 key 留空密钥时应传 keep_credentials: true 且不清空加密密钥");
    // 勾选 clear_secret 提交时必须传 keep_credentials: true 与 clear_secret: true
    run(U8, 'accAct("push"); POP.drafts.bark.clear = true; render(false);');
    has(el(U8, "view").innerHTML, 'id="acpushsecret"', "勾选清除时密钥框仍在 DOM 中");
    run(U8, 'SF = [];');
    await run(U8, 'accAct("pushgo")');
    const sClr = run(U8, "SF");
    ok(sClr.length === 1 && sClr[0][1].keep_credentials === true && sClr[0][1].clear_secret === true,
      "勾选清除加密密钥应传 keep_credentials: true 与 clear_secret: true");
    // 管理员人员抽屉展示手机推送已配置 / 未配置
    const A8 = accCtx(OV, ADMIN_ME, "#/people");
    const mockL = {roles: {admin: "管理员", user: "普通用户"}, scope_info: {}, admins: 1, hosts: [], users: []};
    const uPushOn = {name: "alice", role: "user", push: true, sessions: [], tokens: [], projects: [], hosts: []};
    const uPushOff = {name: "bob", role: "user", push: false, sessions: [], tokens: [], projects: [], hosts: []};
    const secOn = run(A8, `accountSections(${JSON.stringify(uPushOn)}, ${JSON.stringify(mockL)})`);
    const secOff = run(A8, `accountSections(${JSON.stringify(uPushOff)}, ${JSON.stringify(mockL)})`);
    has(secOn, "手机推送"); has(secOn, "已配置", "已配推送成员应展示手机推送：已配置");
    has(secOff, "手机推送"); has(secOff, "未配置", "未配推送成员应展示手机推送：未配置");

    // 3. 令牌页灰字提示 & Colab 独立子页说明（#/me 不再重复 Colab 与外部主机）
    const tokH = page(U, "#/me/tokens");
    has(tokH, "labmon login", "令牌页应提示日常用 labmon login 自动生成");
    has(tokH, "一般无需手动新建", "令牌页应提示一般无需手动新建");
    const ovMeH = page(U, "#/me");
    ok(!ovMeH.includes("我的 Colab") && !ovMeH.includes("我的外部主机"), "#/me 收口后不应再包含 Colab 或外部主机区块");
    const colabPageH = page(U, "#/hosts/colab");
    has(colabPageH, "我的 Colab", "Colab 独立子页应正常渲染");
    ok(!colabPageH.includes("开启总览摘要") && !colabPageH.includes("Google OAuth"), "Colab 独立子页已移除手动开关与冗余 OAuth 说明");

    // 4. 普通用户无项目空首页引导卡片
    const emptySnap = JSON.parse(JSON.stringify(OVU));
    emptySnap.projects = [];
    const EU = accCtx(emptySnap, {...uMe, own: []}, "#/");
    const homeH = page(EU, "#/");
    clean(homeH, "#352 empty home guide");
    has(homeH, "开始使用", "无项目普通用户首页应显示开始使用引导");
    has(homeH, "不用 AI，手动安装", "空首页引导应直达我的账号手动安装");
    has(homeH, "复制给 AI 的上手指令", "空首页引导应可一键复制给 AI 的上手指令");
    has(homeH, "设置手机推送", "空首页引导应提供设置手机推送入口");
    // #825：4 步实时进度清单（含共有池与目录围栏摘要）
    const pMe = {
      ...uMe, own: [], tokens: [],
      pools: ["pool:a100"],
      pool_info: [{host_id: "pool:a100", label: "A100 公共池", user_root: "/data/alice"}],
      push: {set: true, target: "Bark · ****1234", session: {projects: []}},
    };
    const PU = accCtx(emptySnap, pMe, "#/");
    const ph = page(PU, "#/");
    clean(ph, "#825 4-step checklist");
    has(ph, "进度 2 / 4", "算力+推送已完成应显示 2 / 4");
    has(ph, "A100 公共池", "应展示已分配共有池名称");
    has(ph, "/data/alice", "应展示目录围栏路径摘要");
    has(ph, "实验会话主动推送」仍为关闭", "推送已通但会话推送关闭时应提示开启");
    // #825 Codex P2 回归：pool_info.label 必须经 esc() 转义，防止 XSS 注入
    const xssMe = {...pMe, pool_info: [{host_id: "pool:xss", label: '<img src=x onerror=alert(1)>', user_root: "/data/alice"}]};
    const xssH = page(accCtx(emptySnap, xssMe, "#/"), "#/");
    clean(xssH, "#825 pool label xss");
    ok(!xssH.includes("<img src=x"), "首页算力池名称不应原样注入未转义 HTML 标签");
    has(xssH, "&lt;img src=x onerror=alert(1)&gt;", "首页算力池名称应以纯文本转义显示");
    // #825 Codex P2 回归：停留在首页引导页时，mePushRefreshIfDue 定期刷新 /api/me，实时更新命令行登录状态
    const nowMs = 1796000000000;
    const pMeLoggedIn = {...pMe, tokens: [{id: "tok1", name: "命令行", scopes: ["project"], t: 1796000000}]};
    run(PU, `ACC.load.me = false; ACC.at.me = ${nowMs - 10000}; OB_CALLS = 0; fetch = u => { OB_CALLS++; return Promise.resolve({ok: true, status: 200, json: async () => (${JSON.stringify(pMeLoggedIn)})}); };`);
    ok(run(PU, `mePushRefreshIfDue(${nowMs})`) === false && run(PU, "OB_CALLS") === 0, "未满 30 秒不应重复拉 /api/me");
    ok(run(PU, `mePushRefreshIfDue(${nowMs + 31000})`) === true && run(PU, "OB_CALLS") === 1, "停在首页引导页满 30 秒应自动刷新 /api/me");
  });

  ta("auth", "#825 推送配通后若实验会话主动推送为 off，提供一键开启全部本人项目引导", async () => {
    const pushState = {
      set: true, kind: "bark", target: "Bark · ****1234", server: "https://api.day.app", encrypted: false,
      mute: [], cats: [{id: "project_alert", label: "项目异常与告警", desc: "项目告警"}],
      session: {projects: [], windows: [], cn_holidays: true, tz: "Asia/Shanghai"},
      session_status: {allowed: false, code: "disabled", reason: "默认关闭"},
      session_quota: {used: 0, limit: 30},
    };
    const M = {...OWNER_ME, push: pushState};
    const C = accCtx(OVU, M, "#/me/push");
    run(C, "ACC.at.me = 1; ACC.me = " + JSON.stringify(M));
    const h0 = page(C, "#/me/push");
    clean(h0, "#825 push nudge off");
    has(h0, "顺手开启「实验会话主动推送」", "推送已通且会话推送关闭时应展示引导条");
    has(h0, "一键开启全部本人项目（非工作时间）", "应有一键开启非工作时间按钮");
    run(C, `SF = []; fetch = (u, o) => {
      if (u === "api/push") {
        const b = JSON.parse(o.body || "{}");
        SF.push(b);
        const np = {...ACC.me.push, session: b.session, session_status: {allowed: true, code: "ok", reason: "允许"}};
        return Promise.resolve({ok: true, status: 200, json: async () => ({ok: true, msg: "已保存", push: np})});
      }
      return Promise.resolve({ok: true, status: 200, json: async () => ACC.me});
    };`);
    await run(C, `sessAct("quick-all", {preset: "offwork"})`);
    const sent = run(C, "SF");
    ok(sent.length === 1 && JSON.stringify(sent[0].session?.projects) === JSON.stringify(["*"]), "一键开启应直接保存 projects=['*']");
    ok((sent[0].session?.windows || []).length > 0 && sent[0].session?.cn_holidays === true, "非工作时间预设应带时段与节假日");
    const h1 = el(C, "view").innerHTML;
    ok(!h1.includes("顺手开启「实验会话主动推送」"), "开启后引导条应收起");
  });

  /* ---------- 实验会话主动推送 GUI（#370） ---------- */
  ta("auth", "#370 实验会话主动推送卡片、实时状态、节假日过期提示、跨午夜与局部保密钥保存", async () => {
    const cats = [
      {id: "project_alert", label: "项目异常与告警", desc: "项目告警"},
      {id: "host_lease", label: "主机掉线与租期", desc: "掉线与租期"},
      {id: "session_action", label: "实验会话请求操作", desc: "会话主动推送"},
    ];
    const uMe = {
      ...OWNER_ME,
      push: {
        set: true, kind: "bark", target: "Bark https://api.day.app，设备 key abc…yz，推送加密",
        mute: [], cats,
        session: {projects: [], tz: "Asia/Shanghai", cn_holidays: true, windows: []},
        session_status: {
          allowed: false, code: "outside_window", reason: "当前不在允许推送时段内（下次窗口：今日 18:30）",
          next_window_text: "今日 18:30", day_kind: "weekday",
          holiday_status: {year: 2028, covered: false, years: [2026, 2027], expired: true,
                           warning: "2028 年中国法定节假日表尚未配置，已平滑退化为普通星期" + BAD},
        },
      },
    };
    const U = accCtx(OVU, uMe, "#/me/push");
    run(U, "ACC.at.me = 1; ACC.me = " + JSON.stringify(uMe));
    const h0 = page(U, "#/me/push");
    clean(h0, "#370 session push default closed");
    has(h0, "实验会话主动推送", "应渲染实验会话主动推送卡片");
    // #756 回归：未配置推送通道（!P.set）时收起实验会话主动推送大表单，只显示简明提示
    const uNoPush = {...uMe, push: {set: false, cats}};
    const UN = accCtx(OVU, uNoPush, "#/me/push");
    run(UN, "ACC.at.me = 1; ACC.me = " + JSON.stringify(uNoPush));
    const hNoPush = page(UN, "#/me/push");
    clean(hNoPush, "#756 未配置推送通道收起实验会话表单");
    has(hNoPush, "配置上方推送通道后，可在此设置实验会话主动推送时段");
    ok(!hNoPush.includes('data-sess="mode"') && !hNoPush.includes('data-sess="save"'), "未配置推送通道时不应展开实验会话主动推送大表单");
    has(h0, "当前拦截", "应展示顶部实时状态条");
    has(h0, "下次窗口：今日 18:30", "应展示后端算好的下次窗口");
    has(h0, "2028 年中国法定节假日表尚未配置", "节假日表过期时应展示温和提示且转义恶意文本");
    has(h0, 'data-sess="mode" data-val="off"');
    has(h0, 'data-sess="mode" data-val="all"');
    has(h0, 'data-sess="mode" data-val="pick"');

    // 切换到「指定项目」：自动填充推荐预设「非工作时间」，显示项目勾选框与预设按钮
    run(U, 'sessAct("mode", {val: "pick"})');
    const h1 = el(U, "view").innerHTML;
    clean(h1, "#370 pick mode");
    has(h1, 'data-sessproj="proj-a"', "指定项目模式应列出本人项目");
    has(h1, "非工作时间（推荐）");
    has(h1, "仅周末与节假日");
    has(h1, "全天候");
    has(h1, "跟随中国法定节假日与调休");

    // 勾选项目并添加一条跨午夜时段（18:30 -> 09:00），验证跨午夜实时提示
    run(U, 'ACC.sess.projects.add("proj-a"); sessAct("preset", {val: "custom"}); ACC.sess.windows = [{days: [1, 2, 3, 4, 5], start: "18:30", end: "09:00"}]; render(false)');
    const h2 = el(U, "view").innerHTML;
    clean(h2, "#370 overnight window");
    has(h2, "跨午夜至次日 09:00（按前一天日类型）", "结束早于开始应实时提示跨午夜语义");

    // 点击保存：仅提交 {session: ...}，不提交 push/key/mute
    run(U, 'SF = []; fetch = (u, o) => { SF.push([u, JSON.parse(o.body)]); return Promise.resolve({ok: true, status: 200, json: async () => ({msg: "已保存实验会话主动推送规则"})}); };');
    await run(U, 'sessAct("save")');
    const sent = run(U, "SF");
    ok(sent.length === 1 && sent[0][0] === "api/push", "保存规则应调用 api/push");
    ok(Object.keys(sent[0][1]).join(",") === "session", "保存规则应只传 session 字段以保留原密钥");
    ok(JSON.stringify(sent[0][1].session.projects) === JSON.stringify(["proj-a"]), "应提交勾选的项目白名单");
    ok(sent[0][1].session.windows[0].start === "18:30" && sent[0][1].session.windows[0].end === "09:00", "应提交自定义跨午夜时段");

    // 停留在 #/me/push 跨过 next_window 边界或满 60 秒时自动刷新 /api/me 更新状态条，同时保留未保存草稿
    const boundarySec = 1796000000;
    const uRefresh = {...uMe, push: {...uMe.push, session_status: {...uMe.push.session_status, next_window: boundarySec}}};
    const UR = accCtx(OVU, uRefresh, "#/me/push");
    run(UR, `ACC.load.me = false; ACC.at.me = ${(boundarySec - 10) * 1000}; ACC.me = ${JSON.stringify(uRefresh)}; render(false); sessAct("mode", {val: "all"});`);
    run(UR, `ME_CALLS = []; api = u => { ME_CALLS.push(u); return Promise.resolve({ok: true, status: 200, json: async () => (${JSON.stringify({...uRefresh, push: {...uRefresh.push, session_status: {allowed: true, code: "ok", reason: "命中当前允许推送时段", day_kind: "weekday", holiday_status: {year: 2026, covered: true, years: [2026, 2027], expired: false, warning: null}}}})})}); };`);
    // 边界前 5 秒不触发
    ok(run(UR, `mePushRefreshIfDue(${(boundarySec - 5) * 1000})`) === false && run(UR, "ME_CALLS.length") === 0, "未跨边界且未满 60 秒不应重复拉 /api/me");
    // 跨过 next_window 立即刷新并更新状态条，且未保存草稿 mode="all" 保留
    ok(run(UR, `mePushRefreshIfDue(${(boundarySec + 1) * 1000})`) === true, "跨过 next_window 应触发刷新 /api/me");
    await new Promise(r => setTimeout(r, 0));
    ok(run(UR, "ME_CALLS.length") === 1 && run(UR, "ME_CALLS[0]") === "api/me", "应请求 api/me 刷新状态条");
    const refreshedH = el(UR, "view").innerHTML;
    has(refreshedH, "当前允许推送", "跨边界刷新后顶部状态条应更新为当前允许推送");
    ok(run(UR, "ACC.sess.mode") === "all", "后台刷新 session_status 不应覆盖未保存草稿");
    // 无 next_window 时满 60 秒也触发刷新（覆盖允许 -> 拦截及跨午夜日类型变化）
    run(UR, `ME_CALLS = []; ACC.at.me = ${(boundarySec + 1) * 1000};`);
    ok(run(UR, `mePushRefreshIfDue(${(boundarySec + 62) * 1000})`) === true && run(UR, "ME_CALLS.length") === 1, "满 60 秒应定期刷新 /api/me");
    await new Promise(r => setTimeout(r, 0));
    // 非 #/me/push 路由即使超过 60 秒也不刷新
    run(UR, `location.hash = "#/"; ME_CALLS = [];`);
    ok(run(UR, `mePushRefreshIfDue(${(boundarySec + 180) * 1000})`) === false && run(UR, "ME_CALLS.length") === 0, "离开推送页后不应触发状态条刷新");
  });

  ta("auth", "自定义头像渲染收口、#/me 裁剪预览上传与恢复默认（#458）", async () => {
    const snapAv = {...OV, avatars: {users: {boss: "abc123def456", bob: "ff0011223344", alice: "aa11bb22"}, people: {boss: ["boss", "abc123def456"], OWNER: ["bob", "ff0011223344"], Alice: ["bob", "ff0011223344"]}}};
    const meWithAv = {...ADMIN_ME, avatar_v: "abc123def456"};
    const A = accCtx(snapAv, meWithAv, "#/me");
    // 1. 全站头像收口：侧栏、个人页、人员页、SCM 卡片均复用 avatarInner 渲染 .av-img 且带版本参数与 lazy；跨命名空间（账号 alice vs 人员 Alice->bob）无歧义
    has(side(A), 'class="uav nv has-av"', "侧栏本人头像有 avatar_v 时应带 has-av");
    has(side(A), 'src="api/avatar/boss?v=abc123def456"', "侧栏头像应带版本号查询参数");
    has(side(A), 'loading="lazy"', "头像图片应懒加载");
    const pf = run(A, `pfav("OWNER", '<span class="cdot"></span>')`);
    has(pf, 'class="fav has-av"', "pfav 有头像时应带 has-av");
    has(pf, 'src="api/avatar/bob?v=ff0011223344"', "pfav 应按 avatars.people 指向归属账号 bob");
    has(pf, '<span class="cdot"></span>', "pfav 应保留角标状态点");
    const pfCol = run(A, `pfav("Alice")`);
    has(pfCol, 'src="api/avatar/bob?v=ff0011223344"', "人员名 Alice 与账号名 alice 重合时，pfav 仍应精确指向归属账号 bob");
    const avUser = run(A, `accAv("alice")`);
    has(avUser, 'src="api/avatar/alice?v=aa11bb22"', "accAv 按账号命名空间应指向账号 alice");
    const pfNone = run(A, `pfav("NOBODY")`);
    ok(!pfNone.includes("<img") && pfNone.includes("NO"), "未设头像应回退文字缩写");

    // 1b. 大小写不敏感匹配与全站共享（#487）：小写成员名（xzc/djt）命中大写账号（XZC/DJT），普通用户可见他人共享头像，算力池成员份额条正常渲染
    const snapCI = {...OV, avatars: {users: {boss: "abc123def456", XZC: "xzc111", DJT: "djt222"}, people: {XZC: ["XZC", "xzc111"], DJT: ["DJT", "djt222"]}}};
    const U_CI = accCtx(snapCI, {...USER_ME, name: "XZC", fleet_person: "XZC", avatar_v: "xzc111"}, "#/");
    has(run(U_CI, `accAv("xzc")`), 'src="api/avatar/XZC?v=xzc111"', "小写账号名 xzc 应大小写不敏感命中大写 ME.name XZC");
    has(run(U_CI, `pfav("xzc")`), 'src="api/avatar/XZC?v=xzc111"', "小写人员名 xzc 应大小写不敏感命中大写 ME.fleet_person XZC");
    has(run(U_CI, `accAv("djt")`), 'src="api/avatar/DJT?v=djt222"', "普通用户应可通过小写成员名 djt 命中他人大写账号 DJT 的共享头像");
    has(run(U_CI, `pfav("djt")`), 'src="api/avatar/DJT?v=djt222"', "普通用户 pfav 应通过小写人员名 djt 命中他人大写人员 DJT 的共享头像");
    has(run(U_CI, `accAv("BOSS")`), 'src="api/avatar/boss?v=abc123def456"', "大写账号名 BOSS 应大小写不敏感命中共享的小写账号 boss");
    const pwBar = run(U_CI, `poolWeightBar([{user: "xzc", name: "XZC", weight: 2}, {user: "djt", name: "DJT", weight: 1}], 8, {compact: true, meName: "XZC"})`);
    has(pwBar, 'src="api/avatar/XZC?v=xzc111"', "算力池成员调度份额图例应以小写 user 命中大写账号 XZC 头像");
    has(pwBar, 'src="api/avatar/DJT?v=djt222"', "算力池成员调度份额图例应显示他人共享头像 DJT");

    // 2. #/me 卡片操作按钮：有头像时显示「更换头像」与「恢复默认」
    const hMe = page(A, "#/me");
    clean(hMe, "#/me with avatar");
    has(hMe, 'data-acc="av-pick"', "应有更换头像按钮");
    has(hMe, 'data-acc="av-rm"', "已有头像时应有恢复默认按钮");
    has(hMe, 'id="acavfile"', "应有隐藏文件选择器");

    // 3. 前端拦截 SVG、非图片与超大文件
    run(A, `avatarPickFile({name: "evil.svg", type: "image/svg+xml", size: 128})`);
    has(el(A, "view").innerHTML, "不支持 SVG 或非图片文件", "前端应拦截 SVG 上传");
    run(A, `avatarPickFile({name: "big.png", type: "image/png", size: 12 * 1024 * 1024})`);
    has(el(A, "view").innerHTML, "超过 10 MiB", "前端应拦截超大文件");

    // 4. 预览条渲染与保存上传（POST api/account/avatar）
    const fakeData = "data:image/png;base64,iVBORw0KGgo=";
    run(A, `ACC.err = null; ACC.av = {data: ${JSON.stringify(fakeData)}, bytes: 4096}; render(false)`);
    const hPrev = el(A, "view").innerHTML;
    clean(hPrev, "#/me avatar preview");
    has(hPrev, "已居中裁剪为 160×160", "预览条应提示裁剪尺寸");
    has(hPrev, 'data-acc="av-save"', "预览条应有保存按钮");
    run(A, `SF = []; fetch = (u, o) => { SF.push([o?.method || "GET", u, o?.body ? JSON.parse(o.body) : null]);
      return Promise.resolve({ok: true, status: 200, json: async () => u === "api/me" ? {...ME, avatar_v: "newver999"} : {avatar_v: "newver999", msg: "头像已更新"}}); };`);
    await run(A, `accAct("av-save")`);
    const sentSave = run(A, "SF");
    ok(sentSave.some(x => x[0] === "POST" && x[1] === "api/account/avatar" && x[2]?.data === fakeData), "保存头像应 POST api/account/avatar");
    ok(run(A, "ME.avatar_v") === "newver999" && run(A, "D.avatars.users.boss") === "newver999", "保存后应即时同步 ME 与 D.avatars.users");
    ok(run(A, "ACC.av") === null, "保存后应清空预览草稿");

    // 5. 跨标签页轮询同步本人头像更新与清除（syncAvatarFromSnap）
    run(A, `D = {...D, avatars: {users: {boss: "otherTabV2"}, people: {}}}; syncAvatarFromSnap(); render(false)`);
    ok(run(A, "ME.avatar_v") === "otherTabV2", "轮询拿到新头像版本应同步到 ME.avatar_v");
    has(side(A), 'src="api/avatar/boss?v=otherTabV2"', "侧栏本人头像应切换为轮询最新版本号");
    run(A, `D = {...D, avatars: null}; syncAvatarFromSnap(); render(false)`);
    ok(run(A, "ME.avatar_v") === null && !side(A).includes("<img"), "他端清除头像后轮询应回退文字缩写");

    // 6. 恢复默认（popConfirm + DELETE api/account/avatar）
    run(A, `syncMyAvatar("v3"); render(false); accAct("av-rm")`);
    has(el(A, "view").innerHTML, "恢复默认头像？", "点击恢复默认应弹出确认浮窗");
    run(A, `SF = []; fetch = (u, o) => { SF.push([o?.method || "GET", u]);
      return Promise.resolve({ok: true, status: 200, json: async () => u === "api/me" ? {...ME, avatar_v: null} : {avatar_v: null, msg: "已恢复默认头像"}}); };`);
    await run(A, `accAct("av-rmgo")`);
    const sentDel = run(A, "SF");
    ok(sentDel.some(x => x[0] === "DELETE" && x[1] === "api/account/avatar"), "确认恢复默认应发 DELETE api/account/avatar");
    ok(run(A, "ME.avatar_v") === null && !run(A, `!!D.avatars?.users?.boss`), "恢复默认后应清除 ME.avatar_v 与 D.avatars.users");
    ok(!el(A, "view").innerHTML.includes('data-acc="av-rm"'), "恢复默认后不应再显示恢复默认按钮");
  });

  t("auth", "纯算力池用户前端交互、#/me 与人员页展示、全归还空态及接入指引（#501 PR 2）", () => {
    // 1. canUseHost 识别所属共有池物理机，恢复「不用这台」与单机暂停「撤销」，且独占池仍禁止单机直投/搬入
    const snap = JSON.parse(JSON.stringify(OVUP));
    snap.hosts = [
      {...JSON.parse(JSON.stringify(OV.hosts[0])), id: "srv-p1", label: "池机 1", pool_id: "gpu", pool_label: "GPU 池", pool_exclusive: true},
      {...JSON.parse(JSON.stringify(OV.hosts[0])), id: "srv-other", label: "他池机", pool_id: "other", pool_label: "其他池", pool_exclusive: true},
    ];
    snap.hosts[0].status = {...(snap.hosts[0].status || {}), overrides: [{kind: "pause", target: "proj-a", by: "owner", global: false}]};
    const basePool = {...JSON.parse(JSON.stringify(OVUP.pool.pools[0])), id: "gpu", host_id: "pool:gpu", label: "GPU 池", exclusive: true, online: 1, total: 1, gpus_free: 2, gpus_total: 4, hosts: [{id: "srv-p1", returned: false}]};
    snap.pool = {pools: [basePool]};
    snap.regs = [{host: "srv-p1", state: "active", home: "/data/w", queues: [{project: "proj-a", root: "/data/u/p", jobs: "jobs/a.txt", running: 0, left: 1}]}];
    const P_ONLY = {...OWNER_ME, name: "owner", hosts: [], pools: ["pool:gpu"], pool_member: true, own: ["proj-a"], write: true, admin: false};
    const U = accCtx(snap, P_ONLY);
    run(U, "ACC.at.me = 1");
    ok(run(U, 'canUseHost("srv-p1")'), "纯池成员对所属共有池的池内物理机 canUseHost 应为 true");
    ok(!run(U, 'canUseHost("srv-other")'), "纯池成员对非所属池物理机 canUseHost 应为 false");
    ok(!run(U, 'csStaticOpts().some(h => h.id === "srv-p1")'), "独占池物理机仍不应出现在项目可用算力静态主机选项");
    ok(!run(U, 'regTo(D.regs[0], "proj-a").some(t => t.id === "srv-p1")'), "独占池物理机仍不应出现在换到目标列表");
    const btns = run(U, 'regHostBtns(D.regs[0], D.regs[0].queues, D.projects[0])');
    has(btns, "不用这台", "纯池用户登记在池内主机上的清单应恢复「不用这台」按钮");
    ok(run(U, 'canOvrUndo({kind: "pause", target: "proj-a", by: "owner", global: false, h: D.hosts[0]})'), "纯池用户池内物理机单机暂停应恢复可撤销");

    // 2. #/me 瘦身（#756）：页头紧凑摘要展示算力池数，不再渲染重复的「我的算力」表
    const meHtml = page(U, "#/me"); clean(meHtml, "纯池用户 #/me");
    ok(!meHtml.includes("<b>我的算力</b>"), "纯池用户 #/me 不应再渲染重复的「我的算力」表");
    has(meHtml, "1 个算力池");

    // 3. 管理员人员页展示 u.pools，不再误报「未分配主机」
    const A = accCtx(snap, ADMIN_ME, "#/admin/users");
    const ULIST = {...USERS, users: USERS.users.map(u => u.name === "amy" ? {...u, hosts: [], member_hosts: [], pools: ["gpu"]} : u)};
    run(A, `ACC.at.users = 1; ACC.users = ${JSON.stringify(ULIST)};`);
    const amyDrw = page(A, "#/admin/users/amy"); clean(amyDrw, "人员页展示 u.pools");
    has(amyDrw, "所属算力池"); has(amyDrw, "GPU 池"); has(amyDrw, "pool:gpu");
    ok(!amyDrw.includes("未分配主机"), "有所属算力池的账号不应再显示误导性的「未分配主机」");

    // 4. 设置码面板提供「复制接入指引」（动态 URL、不含设置码原文、提醒勿发给 AI、保持 3 按钮精简并强调不是登录口令）
    run(A, 'ACC.show = {page:"users", k:"code", where:"list", name:"amy", v:"SECRET-CODE-9999"}');
    const codeDrw = page(A, "#/admin/users/amy"); clean(codeDrw, "设置码面板接入指引");
    has(codeDrw, "复制设置码"); has(codeDrw, "复制接入指引"); has(codeDrw, "知道了"); has(codeDrw, "不是登录口令");
    const secretBlock = codeDrw.match(/<div class="secret"[\s\S]*?<\/div><\/div>/)?.[0] || "";
    ok((secretBlock.match(/<button\b/g) || []).length === 3, "设置码面板应保持 3 按钮精简");
    const guide = run(A, 'setupGuideText("amy", "https://board.example/pfx/")');
    has(guide, "https://board.example/pfx"); has(guide, "用设置码激活"); has(guide, "不是登录口令"); has(guide, "不贴给 AI"); has(guide, "复制给 AI 开始上手"); has(guide, "文件路径");
    ok(!guide.includes("入口机") && !guide.includes("共享盘"), "接入指引不应写内部细节");
    ok(!guide.includes("SECRET-CODE-9999"), "接入指引不应包含设置码原文");

    // 5. 所属算力池主机均已归还（total === 0）时，首页给出准确提示，不误报「你的账号还没有能用的主机」
    const retSnap = JSON.parse(JSON.stringify(snap));
    retSnap.hosts = [];
    retSnap.projects = [];
    retSnap.pool = {pools: [{...basePool, online: 0, total: 0, gpus_free: 0, gpus_total: 0, hosts: [{id: "srv-p1", returned: true}]}]};
    const hpRet = page(accCtx(retSnap, {...P_ONLY, own: []}), "#/"); clean(hpRet, "纯池全归还首页");
    has(hpRet, "所属算力池当前暂无在用主机");
    ok(!hpRet.includes("你的账号还没有能用的主机"), "池主机全归还时不应误报未分配主机");
  });
  ta("auth", "纯算力池普通用户侧边栏共享盘一级入口、移动端去重与 3 处 UX 打磨（#549）", async () => {
    const P_ONLY = {...OWNER_ME, name: "pooluser", fleet_person: null, hosts: [], pools: ["gpu"], pool_member: true};
    const snap = JSON.parse(JSON.stringify(OVUP));
    snap.fleet = {servers: [], mine: [], interval: 600};
    snap.disk = {
      root: "/root/data1",
      df: {total: 1000 * 1024 ** 3, used: 400 * 1024 ** 3, free: 600 * 1024 ** 3, t: snap.generated},
      warn_gb: 30, soon_days: 3, burst_gb: 30, at: snap.generated, units: 2, pending: 0,
      person: "pooluser",
      owners: [{name: "pooluser", person: false, public: false, dirs: ["pooluser"], b: 40 * 1024 ** 3, n: 100, m: snap.generated - 600, cold: 0, d24: 0, d7: 0, t0: snap.generated, pending: 0, units: [{u: "pooluser/exp1", b: 40 * 1024 ** 3, n: 100, m: snap.generated - 600, cold: 0, d24: 0, d7: 0, t: snap.generated, top: []}]}],
      alerts: [],
    };
    const U = accCtx(snap, P_ONLY);
    // 1. 宽屏侧边栏：顶层核心区直接出现「主机」与「共享盘」一级入口（管理员与普通用户入口完全一致，#775）
    const sd = side(U);
    has(sd, 'href="#/hosts"');
    has(sd, 'href="#/disk"');
    has(sd, ">共享盘<");
    // 2. 移动端「更多」抽屉与「编辑底栏」候选：共享盘恰好各出现 1 次（第一排直达、不重复、不缺失）
    const moreHtml = run(U, 'morePanel(route())');
    const diskHrefCount = (moreHtml.match(/href="#\/disk"/g) || []).length;
    ok(diskHrefCount === 1, `移动端更多抽屉共享盘应出现 1 次，实际 ${diskHrefCount} 次`);
    const catDiskCount = run(U, 'tabbarCatalog(route()).filter(x => x.id === "disk").length');
    ok(catDiskCount === 1, `移动端底栏候选 disk 应出现 1 次，实际 ${catDiskCount} 次`);
    // 3. 共享盘页：账号名命中本人目录时正常显示；无目录时不再误报「尚未关联组内人员」
    const dkHit = page(U, "#/disk"); clean(dkHit, "#549 账号名命中共享盘");
    has(dkHit, "本人目录"); has(dkHit, "pooluser/exp1");
    const emptyDiskSnap = JSON.parse(JSON.stringify(snap));
    emptyDiskSnap.disk.owners = [];
    delete emptyDiskSnap.disk.person;
    const dkEmpty = page(accCtx(emptyDiskSnap, P_ONLY), "#/disk"); clean(dkEmpty, "#549 无目录空态");
    has(dkEmpty, "共享盘上暂无本人目录。");
    ok(!dkEmpty.includes("尚未关联组内人员"), "纯池用户共享盘空态不应误报尚未关联组内人员");
    // 4. 记录页：普通用户（fops().people 为空且 !f.who）隐藏空的「全部的人」下拉筛选框；带 ?who=xxx 时显示；管理员正常显示
    const logU = page(U, "#/log"); clean(logU, "#549 普通用户记录页");
    ok(!logU.includes('data-lg="who"') && !logU.includes("全部的人"), "普通用户无人员列表时应隐藏空的「全部的人」筛选框");
    const logUWho = page(U, "#/log?who=pooluser"); clean(logUWho, "#549 带 who 参数记录页");
    has(logUWho, 'data-lg="who"');
    const logA = page(accCtx(OV, ADMIN_ME), "#/log"); clean(logA, "#549 管理员记录页");
    has(logA, 'data-lg="who"'); has(logA, "全部的人");
    // 5. 主机页：非管理员隐藏恒空的「worker 日志」Tab；管理员正常显示
    const hid = snap.hosts[0].id;
    const hpU = page(U, `#/host/${encodeURIComponent(hid)}`); clean(hpU, "#549 普通用户主机页");
    ok(!hpU.includes("worker 日志"), "普通用户主机页应隐藏恒空的 worker 日志 Tab");
    const hpA = page(accCtx(OV, ADMIN_ME), `#/host/${encodeURIComponent(OV.hosts[0].id)}`); clean(hpA, "#549 管理员主机页");
    has(hpA, "worker 日志");
  });

  t("auth", "#812 #/me/push 最近 5 条推送卡片与管理员人员抽屉直达推送记录链接", () => {
    const tNow = OV.generated;
    const nRows = [
      {t: tNow - 10, kind: "notify", category: "test", channel: "ntfy", result: "sent", sent: true, suppressed: false, code: "ok",
       to: "amy", title: "labmon 试推", msg: "试推已发送", detail: "手机推送已连通"},
      {t: tNow - 30, kind: "session_notify", category: "session_action", channel: "ntfy", result: "suppressed", sent: false, suppressed: true, code: "cooldown",
       reason: "每项目 10 分钟最多 1 条", project: "proj-a", by: "amy", to: "amy", title: "需人工确认", msg: "限流拦截", detail: "等待拍板"},
    ];
    // 1. 普通用户 #/me/push 底部挂接「最近推送」卡片 + 「查看全部 →」直达 #/log?cat=notify
    const U = accCtx(JSON.parse(JSON.stringify(OVU)), USER_ME);
    run(U, `RECS[recQ({cat: "notify", to: "amy"}, 5)] = {rows: ${JSON.stringify(nRows)}, more: false, gen: D.generated}`);
    const mp = page(U, "#/me/push");
    clean(mp, "#812 普通用户 #/me/push");
    has(mp, "最近推送", "显示最近推送卡片");
    has(mp, 'href="#/log?cat=notify"', "查看全部直达 #/log?cat=notify");
    has(mp, "测试推送", "最近 5 条展示中文类别 tag 徽标");
    has(mp, "实验会话请求操作", "最近 5 条展示会话推送类别 tag");
    has(mp, "限流拦截", "最近 5 条展示限流拦截状态");
    ok(!mp.includes("data-rto="), "#/me/push 最近 5 条不重复显示目标成员小签");
    // 2. 管理员人员抽屉（服务器与用量 + 账号与权限两 tab）均提供直达该成员推送记录的链接
    const A = accCtx(JSON.parse(JSON.stringify(OV)), ADMIN_ME);
    run(A, `ACC.users = ${JSON.stringify({
      roles: {admin: "管理员", user: "普通用户"},
      scope_info: {},
      admins: 1,
      people: ["OWNER"],
      users: [{name: "amy", role: "user", fleet_person: "OWNER", pw: true, push: true, sessions: [], tokens: [], projects: ["proj-a"], hosts: ["srv-a"]}],
    })}; ACC.at.users = Date.now();`);
    page(A, "#/people/OWNER");
    const drwUsage = el(A, "drwp").innerHTML;
    clean(drwUsage, "#812 人员抽屉服务器与用量 tab");
    has(drwUsage, 'href="#/log?cat=notify&amp;to=amy"', "服务器与用量 tab 含直达成员推送记录链接");
    page(A, "#/people/OWNER/account");
    const drwAcc = el(A, "drwp").innerHTML;
    clean(drwAcc, "#812 人员抽屉账号与权限 tab");
    has(drwAcc, 'href="#/log?cat=notify&amp;to=amy"', "账号与权限 tab 手机推送行含直达成员推送记录链接");
  });

  t("auth", "#736/#754：AI 优先接入主机抽屉两层精简选项与交互式提问、首页引导两步与自动收起、常驻新项目入口去双加号与只读隔离", () => {
    const A = accCtx(OV, ADMIN_ME);
    // 1. aiOnboardPrompt 统一覆盖 setup / project / host（auto + personal / server_temp / server_fixed），含交互式提问要求且绝不泄露凭据
    const groups = run(A, "AI_HOST_GROUPS.map(s => s.id)");
    const subTypes = run(A, "AI_SERVER_TYPES.map(s => s.id)");
    const scenes = run(A, "Object.keys(AI_HOST_SCENES)");
    ok(JSON.stringify(groups) === JSON.stringify(["personal", "server"]), "主选项应仅为 personal / server：" + JSON.stringify(groups));
    ok(JSON.stringify(subTypes) === JSON.stringify(["server_temp", "server_fixed"]), "外部服务器子选项应仅为 server_temp / server_fixed：" + JSON.stringify(subTypes));
    ok(JSON.stringify(scenes) === JSON.stringify(["personal", "server_temp", "server_fixed"]), "AI_HOST_SCENES 应仅含 3 种具体场景：" + JSON.stringify(scenes));
    const qaHint = run(A, "AI_QA_TOOL_HINT");
    for (const kw of ["ask_question", "AskUserQuestion", "request_user_input", "推荐项放第一位", "纯终端 CLI"]) {
      ok(qaHint.includes(kw), "AI_QA_TOOL_HINT 缺少跨客户端选择题工具引导：" + kw);
    }
    for (const sc of ["auto", ...scenes]) {
      const p = run(A, `aiOnboardPrompt("https://board.example/", "public", {kind: "host", scene: ${JSON.stringify(sc)}})`);
      ok(p.includes("https://board.example") && p.includes("labmon login") && p.includes("绝不要向我索要"), `场景 ${sc} 缺少关键安全与地址约束`);
      ok(p.includes("逐项") && p.includes("交互式"), `场景 ${sc} 缺少交互式提问要求`);
      ok(p.includes(qaHint), `场景 ${sc} 未复用唯一 AI_QA_TOOL_HINT`);
      ok(!p.includes("本地 CA 公钥证书"), `公网场景 ${sc} 不应提本地 CA`);
      for (const bad of ["Bearer ", "BEGIN PRIVATE KEY", "password=", "token="]) ok(!p.includes(bad), `场景 ${sc} 不得含敏感词 ${bad}`);
    }
    has(run(A, 'aiOnboardPrompt("https://192.0.2.10:8443/", "lan", {kind: "host", scene: "personal"})'), "本地 CA 公钥证书");
    const persP = run(A, 'aiOnboardPrompt("https://board.example/", "public", {kind: "host", scene: "personal"})');
    has(persP, "不要让我一次性手填所有参数"); has(persP, "ext4"); has(persP, "--transport agent");
    const tempP = run(A, 'aiOnboardPrompt("https://board.example/", "public", {kind: "host", scene: "server_temp"})');
    has(tempP, "不要让我一次性手填所有参数"); has(tempP, "--until"); ok(!tempP.includes("--lease-until"), "外租到期参数应为 --until，不得写 --lease-until");
    const fixedP = run(A, 'aiOnboardPrompt("https://board.example/", "public", {kind: "host", scene: "server_fixed"})');
    has(fixedP, "不要让我一次性手填所有参数"); has(fixedP, "共享盘"); has(fixedP, "算力池");
    const projP = run(A, 'aiOnboardPrompt("https://board.example/", "public", {kind: "project"})');
    has(projP, "labmon host list"); has(projP, "lab-experiments"); has(projP, "不在网页手动建项目"); has(projP, qaHint);
    const setupP = run(A, 'aiOnboardPrompt("https://board.example/", "public", {kind: "setup"})');
    has(setupP, qaHint);

    // 2. 接入主机抽屉（#/ext/new）：2 个主选项（默认个人电脑，不显示子选项）、Colab 改为轻提示、无旧 6 场景残留、原有手动表单默认收起
    const extNew = drw(A, "#/ext/new");
    clean(extNew, "#754 #/ext/new AI 优先抽屉");
    has(extNew, "让 AI 帮你接入主机（推荐）");
    has(extNew, "复制给 AI 的接入提示词");
    has(extNew, 'data-extseg="ai_group" data-val="personal"');
    has(extNew, 'data-extseg="ai_group" data-val="server"');
    has(extNew, ">个人电脑<");
    has(extNew, ">外部服务器<");
    ok(!extNew.includes('data-extseg="ai_server_type"'), "默认选个人电脑时不应展示外部服务器子选项");
    ok(!extNew.includes('data-extseg="ai_scene"'), "不应残留旧 ai_scene 分段属性");
    for (const oldLbl of ["自动识别", "免开 SSH（Agent）", "固定 / 外租独立机", "共享盘 / 算力池"]) {
      ok(!extNew.includes(oldLbl), "不应残留旧 6 选项文案：" + oldLbl);
    }
    has(extNew, "Google Colab 临时算力会在实验会话里按需自动调用，无需在此接入");
    has(extNew, 'data-drw="#/colab">查看 Colab 额度</button>');
    has(extNew, "ext4");
    ok(run(A, 'EXT.form.transport === "agent" && EXT.form.platform_kind === "none"'), "首次打开默认个人电脑场景时手动表单应同步初始化为 agent + none");
    has(extNew, '<details class="dfold ext-manual-fold" data-extmanual>');
    ok(!extNew.includes('<details class="dfold ext-manual-fold" data-extmanual open>'), "新增接入主机时手动配置表单应默认收起");
    // 切换主选项到「外部服务器」：出现 2 个子选项且默认选中「临时租借（默认）」，提示词同步切为 server_temp 并联动手动表单
    run(A, 'extSegAct("ai_group", "server")');
    const extSrvTemp = el(A, "drwp").innerHTML;
    has(extSrvTemp, 'data-extseg="ai_server_type" data-val="server_temp"');
    has(extSrvTemp, 'data-extseg="ai_server_type" data-val="server_fixed"');
    has(extSrvTemp, 'aria-checked="true" class="on" data-extseg="ai_server_type" data-val="server_temp"');
    has(extSrvTemp, ">临时租借（默认）<");
    has(extSrvTemp, ">固定服务器<");
    has(extSrvTemp, "--until");
    ok(run(A, 'EXT.form.transport === "ssh" && EXT.form.platform_kind === "other"'), "未手改时切到临时租借应联动 ssh + other");
    // 切换子选项到「固定服务器」：提示词实时变为 server_fixed 并联动手动表单
    run(A, 'extSegAct("ai_server_type", "server_fixed")');
    const extSrvFixed = el(A, "drwp").innerHTML;
    has(extSrvFixed, 'aria-checked="true" class="on" data-extseg="ai_server_type" data-val="server_fixed"');
    has(extSrvFixed, "实验室共享盘主机");
    ok(!extSrvFixed.includes("--until"), "切到固定服务器后提示词不应再含 --until");
    ok(run(A, 'EXT.form.transport === "ssh" && EXT.form.platform_kind === "none"'), "未手改时切到固定服务器应联动 ssh + none");
    // 手动修改表单后，再切回「个人电脑」不得覆盖用户草稿
    run(A, 'extSegAct("platform_kind", "other"); extSegAct("ai_group", "personal")');
    ok(run(A, 'EXT.form.platform_kind === "other" && EXT.form.transport === "ssh"'), "用户手改表单后切换 AI 选项不得覆盖草稿");
    // 手动展开后保持 open；编辑已有主机直接展示表单不折叠
    run(A, 'EXT.manualOpen = true; render(false);');
    has(el(A, "drwp").innerHTML, '<details class="dfold ext-manual-fold" data-extmanual open>', "手动展开后应保持展开");
    const extEdit = drw(A, "#/ext/srv-a");
    clean(extEdit, "#736 编辑已有主机");
    ok(!extEdit.includes("data-extmanual"), "编辑已有主机应直接展示表单，不折进新增态手动折叠");

    // 3. 首页引导（#756）：0 项目时瘦身为单一步骤卡片（移除第 2 步接入更多主机 AI 框）；有项目且有主机后大卡收起，也不再渲染页底重复的 guide-mini
    const zeroSnap = JSON.parse(JSON.stringify(OVU));
    zeroSnap.projects = [];
    const U0 = accCtx(zeroSnap, {...OWNER_ME, own: []});
    const h0 = page(U0, "#/");
    clean(h0, "#756 0 项目首页单卡引导");
    has(h0, "开始使用");
    has(h0, "复制给 AI 开始上手");
    has(h0, 'href="#/me">不用 AI，手动安装</a>');
    has(h0, 'href="#/me/push">设置手机推送</a>');
    ok(!h0.includes("第 2 步：接入更多主机"), "新普通用户首屏不应再出现第 2 步接入更多主机");
    ok(!h0.includes('class="card guide-mini"'), "总览页底不应再出现重复的快速指引折叠条");
    // 有项目且有可用主机：大卡自动收起，且不再保留页底 guide-mini
    const U1 = accCtx(OVU, OWNER_ME);
    const h1 = page(U1, "#/");
    clean(h1, "#756 有项目首页自动收起引导");
    ok(!h1.includes("开始使用"), "已有项目且有可用主机后大卡必须自动收起");
    ok(!h1.includes('class="card guide-mini"') && !h1.includes("快速指引"), "总览页底不应再渲染重复的快速指引折叠条");

    // 4. Q16/#754 两处常驻新项目入口：总览项目表头（纯文字保留「+ 新项目」）+ 左侧栏项目分组末尾（已有 plus 图标，文案「新项目」避免双加号）
    for (const [label, C] of [["管理员", A], ["普通可写用户", U1]]) {
      const hm = page(C, "#/");
      const sd = el(C, "side").innerHTML;
      has(hm, 'data-drw="#/project/new">+ 新项目</button>', label + "总览项目表头缺少常驻「+ 新项目」");
      has(sd, 'href="#/project/new"', label + "左侧栏项目分组末尾缺少新项目入口");
      has(sd, ">新项目<", label + "左侧栏缺少「新项目」文案");
      ok(!sd.includes(">+ 新项目<"), label + "左侧栏已有 plus 图标，不应出现重复「+ 新项目」");
      const projSec = run(C, 'navModel(route()).secs.find(g => g.id === "proj")');
      ok(projSec.ct === run(C, "D.projects.length"), label + "侧栏项目计数不应把新项目入口算进去");
      ok(projSec.items.at(-1).href === "#/project/new", label + "新项目入口应位于侧栏项目分组末尾");
    }
    const npDrw = drw(U1, "#/project/new");
    clean(npDrw, "#736 #/project/new 轻量引导抽屉");
    has(npDrw, '<span class="fc-n"><b>新项目</b>');
    ok(!npDrw.includes("<b>+ 新项目</b>"), "新项目抽屉左侧已有 plus 图标，标题不应出现重复双加号");
    has(npDrw, "让 AI 帮你登记新项目（推荐）");
    has(npDrw, "复制给 AI 的登记项目提示词");
    has(npDrw, "不在网页手动建项目");
    has(npDrw, "labmon project init &lt;主机|pool|pool:&lt;id&gt;&gt; &lt;项目名&gt;");
    has(npDrw, "labmon project push -c monitor.toml");
    ok(!npDrw.includes("--id ") && !npDrw.includes("--title "), "手动登记命令不应包含不受支持的 --id / --title 参数");
    ok(!npDrw.includes("<form"), "新建项目引导抽屉绝不应包含直接建项目的提交表单");

    // 5. 只读普通用户（write: false）：不显示「+ 新项目」与「接入主机」写引导
    const RO = accCtx(OVU, {...OWNER_ME, write: false, scopes: ["read"]});
    const hRo = page(RO, "#/");
    const sdRo = el(RO, "side").innerHTML;
    clean(hRo, "#736 只读用户首页");
    ok(!hRo.includes("+ 新项目") && !sdRo.includes("#/project/new"), "只读普通用户不应显示「+ 新项目」按钮");
    ok(!hRo.includes("接入主机") && !sdRo.includes("#/ext/new"), "只读普通用户不应显示「接入主机」按钮");
  });

  ta("auth", "管理员二选一配本机 SSH 开关、固定私钥指引与用户侧移除下拉（#822、#861、#865）", async () => {
    // 1. login.html：?setup&name=amy 自动切设口令并预填登录名、表单标签与空校验改「登录名」
    const L = mkCtx(lgSrc, {empty: false, entry: "lan", entry_name: "内网入口", next: "", pw_min: 8, lock_min: 15, fails: 5},
      {filename: "login.js", path: "/login", search: "?setup&name=amy", hash: ""});
    const lh = el(L, "app").innerHTML; clean(lh, "#822 login.html ?setup&name=");
    has(lh, ">登录名</label>", "login.html 表单标签应改为「登录名」");
    ok(!lh.includes(">名字</label>"), "login.html 不应残留旧标签「名字」");
    has(lh, 'aria-selected="true" data-mode="setup"', "?setup 应默认切到「用设置码激活」");
    ok(el(L, "name").value === "amy", "?name=amy 应自动预填到 #name，实际：" + el(L, "name").value);
    el(L, "name").value = "";
    fire(L, "submit", {closest: () => null});
    ok(el(L, "msg").textContent === "要填登录名", "空提交应提示「要填登录名」，实际：" + el(L, "msg").textContent);

    // 2. 管理员侧：开通弹窗二选一、人员详情「配本机 SSH」行 + 无实验室主机轻提示 + 一键切换、设置码面板与接入指引按 ssh_setup 分支
    const snap = JSON.parse(JSON.stringify(OVUP));
    snap.hosts = [
      {...JSON.parse(JSON.stringify(OV.hosts[0])), id: "srv-p1", label: "池机 1", pool_id: "gpu", worker_up: true, error: null},
      {...JSON.parse(JSON.stringify(OV.hosts[0])), id: "srv-p2", label: "池机 2", pool_id: "gpu", worker_up: false, error: "offline"},
      {...JSON.parse(JSON.stringify(OV.hosts[0])), id: "srv-pub", label: "公用机", worker_up: true, error: null},
      {...JSON.parse(JSON.stringify(OV.hosts[0])), id: "srv-other", label: "他人机", worker_up: true, error: null},
    ];
    snap.fleet = {...(snap.fleet || {}), mine: [], servers: []};
    const L865 = {
      ...USERS,
      people: [...new Set([...(USERS.people || []), "OWNER", "BOB"])],
      board: {lan: "https://192.0.2.10:8443", public: "https://board.example", has_ca: true},
      pools: {gpu: {id: "gpu", host_id: "pool:gpu", label: "GPU 池", hosts: ["srv-p1", "srv-p2"]}},
      users: USERS.users.map(u => u.name === "amy" ? {
        ...u,
        ssh_setup: true,
        has_lab_ssh: true,
        hosts: ["srv-pub"],
        member_hosts: [],
        pools: ["gpu"],
        root_prefixes: [{target: "pool:gpu", label: "GPU 池", prefix: "/data/share/amy", require_child: false}],
      } : u.name === "bob" ? {
        ...u,
        fleet_person: "BOB",
        ssh_setup: true,
        has_lab_ssh: false,
      } : {...u, ssh_setup: false, has_lab_ssh: true}),
    };
    const A = accCtx(snap, ADMIN_ME, "#/people/OWNER/account");
    run(A, `ACC.at.users = 1; ACC.users = ${JSON.stringify(L865)};`);

    // 2a. amy（ssh_setup: true, has_lab_ssh: true）：显示「要（需配固定私钥）」且不显示无主机轻提示
    const drwOn = page(A, "#/people/OWNER/account"); clean(drwOn, "#865 管理员抽屉 ssh_setup=true");
    has(drwOn, "配本机 SSH");
    has(drwOn, "要（需配固定私钥）");
    has(drwOn, 'data-acc="sshsetup" data-n="amy"');
    ok(!drwOn.includes("暂无已分配的实验室 SSH 主机"), "已有实验室 SSH 主机时不应出现轻提示");
    has(drwOn, "<b>接入指引</b>");
    has(drwOn, "预览接入指引全文（不含设置码与私钥）");
    ok(!drwOn.includes("data-guide-ssh"), "管理员端不应出现旧 SSH 入口下拉");
    ok(run(A, 'typeof clientSelectedSsh === "undefined" && !("cliSsh" in ACC)'),
      "#865 旧用户侧 SSH 下拉函数与状态应已彻底删除");

    // 2b. bob（ssh_setup: true, has_lab_ssh: false）：同行展示无实验室 SSH 主机轻提示
    const drwNoHost = page(A, "#/admin/users/bob"); clean(drwNoHost, "#865 无实验室 SSH 主机轻提示");
    has(drwNoHost, "要（需配固定私钥）");
    has(drwNoHost, "暂无已分配的实验室 SSH 主机，分配主机或加入共有池后生效");

    // 2c. 管理员一键切换配本机 SSH 确认弹窗 → POST api/users/ssh-setup
    run(A, `SF = []; fetch = (u, o) => { if (o?.body) SF.push([u, JSON.parse(o.body)]);
      if (u === "api/users/ssh-setup") { const uo = ACC.users.users.find(x => x.name === "amy"); if (uo) uo.ssh_setup = false; }
      return Promise.resolve({ok: true, json: async () => u === "api/users" ? ACC.users : {msg: "好了"}}); };`);
    page(A, "#/people/OWNER/account");
    run(A, 'accAct("sshsetup", {n: "amy"})');
    const popOff = page(A, "#/people/OWNER/account"); clean(popOff, "#865 切换配本机 SSH 确认弹窗");
    has(popOff, "设为不要（已配好）");
    has(popOff, 'data-acc="sshsetupgo" data-n="amy"');
    await run(A, 'accAct("sshsetupgo", {n: "amy"})');
    ok(JSON.stringify(run(A, "SF[0]")) === JSON.stringify(["api/users/ssh-setup", {name: "amy", enabled: false}]),
      "切换配本机 SSH 应发 POST api/users/ssh-setup：" + JSON.stringify(run(A, "SF")));
    const drwOff = page(A, "#/people/OWNER/account"); clean(drwOff, "#865 管理员抽屉 ssh_setup=false");
    has(drwOff, "不要（已配好）");
    ok(!drwOff.includes("暂无已分配的实验室 SSH 主机"), "关闭开关后不应显示轻提示");

    // 2d. 接入指引与设置码面板：ssh_setup=true 与 ssh_setup=false 精准分流，绝不提用户交公钥
    const amyOn = {...L865.users.find(x => x.name === "amy"), ssh_setup: true};
    const amyOff = {...amyOn, ssh_setup: false};
    const guideOn = run(A, `setupGuideText("amy", undefined, {user: ${JSON.stringify(amyOn)}, listing: ACC.users, board: ACC.users.board})`);
    const guideOff = run(A, `setupGuideText("amy", undefined, {user: ${JSON.stringify(amyOff)}, listing: ACC.users, board: ACC.users.board})`);
    ok(guideOn.split("\n").length <= 12 && guideOff.split("\n").length <= 12, "精简接入指引应控制在 ~10 行以内");
    for (const kw of [
      "登录名：amy",
      "https://192.0.2.10:8443/login?setup&name=amy",
      "https://board.example/login?setup&name=amy",
      "自签 HTTPS 安全警告",
      "不是登录口令",
      "GPU 池（pool:gpu）",
      "srv-pub",
      "/data/share/amy/",
      "复制给 AI 开始上手",
      "配置本机 SSH",
      "固定 SSH 私钥文件",
      "仅告知文件路径，绝不粘贴私钥内容",
    ]) {
      ok(guideOn.includes(kw), "#865 ssh_setup=true 接入指引缺少关键内容：" + kw);
    }
    ok(!guideOff.includes("配置本机 SSH"), "#865 ssh_setup=false 接入指引应省略配 SSH 步骤");
    ok(!guideOff.includes("固定 SSH 私钥文件"), "#865 ssh_setup=false 接入指引不应提醒另存固定私钥");
    ok(guideOff.includes("它会帮你装好 labmon 并接入项目"), "#865 ssh_setup=false 接入指引第 2 条文案不对");
    for (const removed of ["chmod 600", "icacls", "ControlMaster", "ssh-keygen -R", "请帮我在这台电脑上安装 labmon", "BEGIN PRIVATE KEY", "Bearer ", "入口机", "共享盘", "公钥加到目标机"]) {
      ok(!guideOn.includes(removed) && !guideOff.includes(removed), "#865 接入指引不应含过时或敏感词：" + removed);
    }

    // 设置码面板（accShow）：ssh_setup=true 提醒私下发固定私钥，ssh_setup=false 不提醒
    run(A, 'ACC.users.users.find(x => x.name === "amy").ssh_setup = true; ACC.show = {page:"users", k:"code", where:"list", name:"amy", v:"SECRET-CODE-865"}');
    const codeOn = page(A, "#/people/OWNER/account"); clean(codeOn, "#865 设置码面板 ssh_setup=true");
    has(codeOn, "SECRET-CODE-865");
    has(codeOn, "记得私下把固定 SSH 私钥文件发给这人");
    ok(!codeOn.includes("公钥加到目标机"), "设置码面板绝不再提用户交公钥");
    const previewHtml = codeOn.split('class="dfold guide-preview"')[1].split("</details>")[0];
    ok(!previewHtml.includes("SECRET-CODE-865"), "常驻接入指引绝不可包含设置码原文");

    run(A, 'ACC.users.users.find(x => x.name === "amy").ssh_setup = false; ACC.show = {page:"users", k:"code", where:"list", name:"amy", v:"SECRET-CODE-865"}');
    const codeOff = page(A, "#/people/OWNER/account"); clean(codeOff, "#865 设置码面板 ssh_setup=false");
    ok(!codeOff.includes("记得私下把固定 SSH 私钥文件发给这人"), "ssh_setup=false 时设置码面板不应提醒另发私钥");

    // 2e. 开通弹窗选择「要（需配固定私钥）」提交 ssh_setup: true，并在设置码面板即时提醒发固定私钥
    const AAdd = accCtx(snap, ADMIN_ME, "#/people/NEWP");
    run(AAdd, `ACC.at.users = 1; ACC.users = ${JSON.stringify({...L865, person_choices: ["NEWP"], people: [...L865.people, "NEWP"]})}; SF = [];
      fetch = (u, o) => { if (o?.body) SF.push([u, JSON.parse(o.body)]);
        return Promise.resolve({ok: true, json: async () => u === "api/users/add" ? {code: "NEW-CODE-865"} : ACC.users}); };`);
    page(AAdd, "#/people/NEWP");
    run(AAdd, 'accAct("open-onboard", {n: "NEWP"})');
    run(AAdd, 'POP.draft.ss = "1"');
    has(page(AAdd, "#/people/NEWP"), 'aria-checked="true" class="on" data-pop-seg="ss" data-val="1"');
    el(AAdd, "acun").value = "newp";
    await run(AAdd, 'accAct("onboard")');
    ok(run(AAdd, "SF[0][1].ssh_setup") === true, "选「要（需配固定私钥）」应提交 ssh_setup: true");
    has(page(AAdd, "#/people/NEWP"), "记得私下把固定 SSH 私钥文件发给这人", "刚开通 ssh_setup=true 时设置码面板应即时提醒发固定私钥");

    // 3. 登录用户端：移除用户侧下拉；ssh_setup=true 自动带首选实验室 SSH 配置步骤与默认折叠手动命令
    const meWithSsh = {
      ...OWNER_ME,
      own: [],
      hosts: ["srv-pub"],
      pools: ["pool:gpu"],
      tokens: [],
      board_urls: {lan: "https://192.0.2.10:8443", public: "https://board.example", public_exact: true},
      has_ca: true,
      ssh_setup: true,
      ssh_hosts: [
        {id: "srv-pub", label: "公用机", ssh: "ubuntu@192.0.2.20", port: 22, pool: null, tier: 1, tag: "可用主机"},
        {id: "srv-p2", label: "池机 2", ssh: "root@192.0.2.12", port: 15156, pool: "gpu", tier: 0, tag: "所属算力池"},
        {id: "srv-p1", label: "池机 1", ssh: "root@192.0.2.11", port: 15155, pool: "gpu", tier: 0, tag: "所属算力池"},
      ],
    };
    const U865 = accCtx({...snap, projects: []}, meWithSsh, "#/");
    run(U865, "ACC.me = ME; ACC.cliOs = 'unix';");

    const sortedIds = run(U865, "mySshHosts(ME).list.map(x => x.id)");
    ok(sortedIds.join(",") === "srv-p1,srv-p2,srv-pub", "mySshHosts 应按所属池 > 可用主机 > 在线优先排序，实际：" + sortedIds.join(","));

    const homeOn = page(U865, "#/"); clean(homeOn, "#865 首页 4 步上手卡（ssh_setup=true）");
    const obOn = homeOn.split("<b>开始使用</b>")[1].split("ob-never")[0];
    has(obOn, "配置本机 SSH");
    has(obOn, "root@192.0.2.11");
    has(obOn, "15155");
    has(obOn, "管理员私下发来的固定 SSH 私钥文件");
    has(obOn, "绝不要生成新密钥");
    has(obOn, "绝不要要求我粘贴私钥内容");
    has(obOn, "绝不要用工具读取或打印私钥文件内容");
    has(obOn, "保留已有私钥原路径");
    has(obOn, "ControlMaster auto");
    has(obOn, "原生 Windows 严禁写");
    has(obOn, "icacls");
    has(obOn, "ssh-keygen -R");
    ok(!obOn.includes("srv-other"), "首页上手提示词绝不可混入不在 ME.ssh_hosts 中的主机");

    const meOn = page(U865, "#/me"); clean(meOn, "#865 我的→账号与安装（ssh_setup=true）");
    ok(!meOn.includes("cli-ssh-sel") && !meOn.includes("data-cli-ssh") && !meOn.includes("附带配本机 SSH"),
      "#865 「我的 → 账号与安装」必须彻底移除用户侧 SSH 下拉框");
    has(meOn, "配置本机 SSH（目标：池机 1");
    has(meOn, "手动配置 SSH 命令（不用 AI 时展开）");
    ok(!meOn.includes('<details class="dfold account-ai-preview" open>\n        <summary class="sm mut">手动配置 SSH 命令'), "手动配置 SSH 命令应默认折叠");
    has(meOn, "chmod 600 ~/.ssh/lab_srv-p1");
    has(meOn, 'ssh-keygen -R &quot;[192.0.2.11]:15155&quot;');

    // Windows 切换：手动 SSH 命令切为 PowerShell icacls 且严禁 ControlMaster
    run(U865, 'accAct("cli-os", {os: "win"})');
    const meOnWin = page(U865, "#/me"); clean(meOnWin, "#865 Windows 手动 SSH");
    has(meOnWin, "icacls");
    const winManual = run(U865, 'manualSshSetupText(mySshHosts(ME).preferred, "win")');
    const winCfgOnly = winManual.split("Host srv-p1")[1].split("首次连通测试")[0];
    ok(!winCfgOnly.includes("ControlMaster"), "Windows 手动 SSH config 块内严禁出现 ControlMaster 配置行");

    // 4. ssh_setup=false（即便 ME 意外残留 ssh_hosts 也由 mySshHosts 门禁屏蔽）：首页与账号页均省略配 SSH 步骤，语义准确写「沿用本机已配好的 SSH 连接」
    const UOff = accCtx({...snap, projects: []}, {...meWithSsh, ssh_setup: false}, "#/");
    run(UOff, "ACC.me = ME;");
    ok(run(UOff, "mySshHosts(ME).list.length") === 0, "ssh_setup=false 时 mySshHosts 应返回空列表");
    const homeOff = page(UOff, "#/"); clean(homeOff, "#865 首页 4 步上手卡（ssh_setup=false）");
    const obOff = homeOff.split("<b>开始使用</b>")[1].split("ob-never")[0];
    ok(!obOff.includes("配置本机 SSH"), "ssh_setup=false 时首页不应出现配置本机 SSH 步骤");
    ok(!obOff.includes("配好本机 SSH"), "ssh_setup=false 时首页步骤 4 不应再提配好本机 SSH");
    has(obOff, "上传代码沿用本机已配好的 SSH 连接即可（绝不向我索要或读取私钥内容）");
    ok(!obOff.includes("需要上传代码用的 SSH 地址时问我"), "ssh_setup=false 时不应再出现旧误导文案");

    const meOff = page(UOff, "#/me"); clean(meOff, "#865 我的→账号与安装（ssh_setup=false）");
    ok(!meOff.includes("cli-ssh-sel") && !meOff.includes("data-cli-ssh"), "ssh_setup=false 时不应有 SSH 下拉");
    ok(!meOff.includes("配置本机 SSH（目标："), "ssh_setup=false 时账号页提示词不应附配 SSH 步骤");
    ok(!meOff.includes("手动配置 SSH 命令"), "ssh_setup=false 时不应渲染手动 SSH 折叠区");
    has(meOff, "上传代码沿用本机已配好的 SSH 连接即可（绝不向我索要或读取私钥内容）");

    // 5. ssh_setup=true 但 ssh_hosts 为空：同样安全省略配 SSH 步骤与手动 SSH 折叠区
    const UNoSsh = accCtx({...snap, projects: []}, {...meWithSsh, ssh_setup: true, ssh_hosts: []}, "#/");
    run(UNoSsh, "ACC.me = ME;");
    const hNoSsh = page(UNoSsh, "#/"); clean(hNoSsh, "#865 ssh_setup=true 无实验室 SSH 主机首页");
    ok(!hNoSsh.includes("配置本机 SSH（目标："), "无实验室 SSH 主机时首页提示词不应附配 SSH 步骤");
    const mNoSsh = page(UNoSsh, "#/me"); clean(mNoSsh, "#865 ssh_setup=true 无实验室 SSH 主机账号页");
    ok(!mNoSsh.includes("手动配置 SSH 命令"), "无实验室 SSH 主机时不应渲染手动 SSH 命令折叠区");
  });

  ta("auth", "#841 登录页体验优化：等宽分段条、实时防错提示（不禁用按钮）、内存带入不进 URL、need_setup 自动跳转与 setup_expired 处理", async () => {
    // 1. 普通登录态：50%/50% 分段条、口令防错 placeholder、醒目新手横条、无过时文案
    const L = mkCtx(lgSrc, {empty: false, entry: "lan", entry_name: "内网入口", next: "", pw_min: 8, lock_min: 15, fails: 5},
      {filename: "login.js", path: "/login", search: "", hash: ""});
    const h0 = el(L, "app").innerHTML; clean(h0, "#841 登录页普通态");
    has(h0, ">账号登录</button>");
    has(h0, ">用设置码激活</button>");
    has(h0, 'placeholder="你自设的口令（不是设置码）"');
    has(h0, "首次使用或刚重置口令？");
    has(h0, "用设置码设口令 →");
    has(h0, "人员与账号");
    ok(!h0.includes("组内服务器 → 人员"), "登录页不应残留过时路径「组内服务器 → 人员」");
    ok(el(L, "code-tip").hidden === true, "空口令时设置码提示应隐藏");

    // 2. 实时防错：输入合法 Base32 XXXX-XXXX-XXXX 形态显示温和引导条且不禁用登录按钮；非合法字符不误触发
    el(L, "name").value = "amy";
    el(L, "pw").value = "0000-1111-OOOO";   // 含 0/1/O 非合法 Base32 字符
    fire(L, "input", el(L, "pw"));
    ok(el(L, "code-tip").hidden === true, "非法 Base32 字符不应触发设置码提示");
    el(L, "pw").value = "ABCD-EFGH-JKLM";
    fire(L, "input", el(L, "pw"));
    ok(el(L, "code-tip").hidden === false, "输入合法 XXXX-XXXX-XXXX 设置码形态应即时显示提示条");
    ok(!el(L, "go").disabled, "实时提示条不得禁用登录按钮");

    // 3. 点击「带去设口令 →」：仅在内存带入登录名与设置码、焦点直落 #pw、绝不写进 URL
    run(L, `FOC = null; for (const id of ["name", "code", "pw", "pw2", "go"]) { const e = document.getElementById(id); e.focus = () => { FOC = id; }; }`);
    const carryBtn = {dataset: {carrySetup: ""}, closest: q => q === "[data-carry-setup]" ? carryBtn : null};
    fire(L, "click", carryBtn);
    ok(run(L, "MODE") === "setup", "点「带去设口令 →」应切到激活态");
    ok(el(L, "name").value === "amy" && el(L, "code").value === "ABCD-EFGH-JKLM" && el(L, "pw").value === "",
      "应预填登录名与设置码并清空新口令框");
    ok(run(L, "FOC") === "pw", "焦点应直落 #pw（新口令框），实际：" + run(L, "FOC"));
    ok(!L.location.href.includes("ABCD-EFGH-JKLM") && !L.location.search.includes("ABCD-EFGH-JKLM"),
      "设置码绝不能写进 URL");
    const hSetup = el(L, "app").innerHTML; clean(hSetup, "#841 激活态");
    has(hSetup, "填设置码"); has(hSetup, "设个人口令"); has(hSetup, "自动登录");
    has(hSetup, "已为你把设置码带到这里");

    // 4. 切回登录态时清除引导条且不把激活态字段串带回登录态密码框
    const loginTab = {dataset: {mode: "login"}, closest: q => q === "[data-mode]" ? loginTab : null};
    fire(L, "click", loginTab);
    ok(run(L, "MODE") === "login" && el(L, "pw").value === "", "切回登录态应清空口令框");
    ok(!el(L, "app").innerHTML.includes("已为你把设置码带到这里"), "切回登录态应清除激活引导条");

    // 5. 后端返回 409 need_setup：内存自动切激活态、预填登录名与设置码、焦点直落 #pw、URL 不含设置码
    el(L, "name").value = "amy";
    el(L, "pw").value = "WXYZ-2345-6789";
    run(L, `FOC = null; for (const id of ["name", "code", "pw", "pw2", "go"]) { const e = document.getElementById(id); e.focus = () => { FOC = id; }; }
      RESP = {ok: false, status: 409, json: () => Promise.resolve({error: "你输入的是设置码，不是登录口令", need_setup: true})};
      fetch = () => Promise.resolve(RESP);`);
    fire(L, "submit", {closest: () => null});
    await new Promise(r => setImmediate(r));
    ok(run(L, "MODE") === "setup", "收到 need_setup 应自动切至激活态");
    ok(el(L, "name").value === "amy" && el(L, "code").value === "WXYZ-2345-6789" && el(L, "pw").value === "",
      "need_setup 应预填登录名与设置码并清空新口令框");
    ok(run(L, "FOC") === "pw", "need_setup 后焦点应直落 #pw，实际：" + run(L, "FOC"));
    has(el(L, "app").innerHTML, "本次未计入错误次数");
    ok(!L.location.href.includes("WXYZ-2345-6789"), "need_setup 跳转不得把设置码写入 URL");

    // 6. 后端返回 400 setup_expired：留在登录态显示过期提示并清空口令框
    fire(L, "click", loginTab);
    el(L, "name").value = "amy";
    el(L, "pw").value = "WXYZ-2345-6789";
    run(L, `RESP = {ok: false, status: 400, json: () => Promise.resolve({error: "你输入的是已过期的设置码（24 小时有效），请管理员在「人员与账号」里重新生成", setup_expired: true})};`);
    fire(L, "submit", {closest: () => null});
    await new Promise(r => setImmediate(r));
    ok(run(L, "MODE") === "login", "setup_expired 应留在登录态");
    ok(el(L, "pw").value === "" && el(L, "msg").textContent.includes("已过期"), "setup_expired 应清口令并显示过期提示");
  });
};
