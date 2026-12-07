// 主机页、资源与读写/配额/本地盘、告警、whenPick、保活看门狗与独立主机（#114）检查。
"use strict";

module.exports = function register(ctx) {
  const {path, W, ok, t, ta, BAD, tips, clean, has, pgSrc, ovHtml, OV, OVE, OVS, OVU, ADMIN_ME, USER_ME, PJ, RR, RRE, NOW, H, mkCtx, run, leak, ovCtx, el, drw, clickOn, page, O} = ctx;

  t("overview", "主机页：worker 停着（没有 GPU、曲线）、没有状态、连不上各有说明", () => {
    const S = ovCtx(OVS, RR);
    const old = page(S, "#/host/srv-old"); clean(old, "srv-old"); has(old, "数据还不够"); has(page(S, "#/host/srv-c"), "ssh: connect"); has(page(S, "#/host/srv-bad"), "status.json 解析不了");
    const bare = page(O, "#/host/没有的主机"); has(bare, "没有这台主机");
    has(run(O, 'hostPage("bare")'), "没有这台主机");
  });
  t("overview", "worker 进程在、这一轮慢（#599）：黄色「worker 慢」与黄点，不说容器重启、不说看板会拉起；进程不在的照旧红色「worker 不在」", () => {
    const S = ovCtx(OVS, RR), hs = run(S, "D.hosts"), slow = hs.find(h => h.id === "srv-slow");
    const al = run(S, `alertsOf(${JSON.stringify(slow)}).map(a => a.msg).join("\\n")`);
    has(al, "srv-slow：worker 在，但这一轮已 5 分钟没写完状态（看板不替换它"); ok(!al.includes("容器可能已重启") && !al.includes("看板会自动拉起"), al);
    const b = run(S, `hostStateBadge(${JSON.stringify(slow)})`); has(b, "b-warn"); has(b, ">准备中</span>"); has(b, "worker 慢（5 分钟未更新）"); has(b, "PID 4321");
    ok(run(S, `hostDot(${JSON.stringify(slow)})`) === "var(--warn)", "慢的该是黄点");
    const dead = {...slow, worker_alive: false, worker_slow: false};
    const bd = run(S, `hostStateBadge(${JSON.stringify(dead)})`); has(bd, "b-bad"); has(bd, ">掉线</span>"); has(bd, "worker 不在（5 分钟未更新）");
    has(run(S, `alertsOf(${JSON.stringify(dead)}).map(a => a.msg).join("\\n")`), "worker 不在，看板会自动拉起");
    ok(run(S, `hostDot(${JSON.stringify(dead)})`) === "var(--bad)", "进程不在的该是红点");
    const hp = page(S, "#/host/srv-slow"); clean(hp, "srv-slow"); has(hp, "worker 慢"); ok(!hp.includes("容器可能已重启"), "主机页不该说容器重启");
    has(run(S, `wkDownWord(${JSON.stringify(slow)})`), "worker 慢"); has(run(S, `wkDownWord(${JSON.stringify(dead)})`), "worker 不在");
  });
  t("overview", "在跑的占位任务写了 after=：预计结束与依据取项目看板（来自推演），详情不再写清单估时", () => {
    const j = {...OV.hosts[0].status.running[1], h: OV.hosts[0]};
    const e = run(O, `etaOf(${JSON.stringify(j)})`); ok(e.ts === NOW + H && e.src === "等 proj-a 的 alpha_train_s1、beta_eval_s7 跑完", JSON.stringify(e));
    const d = run(O, `jobDetail(${JSON.stringify(j)})`); has(d, "没有进度行，预计结束依据：等 proj-a 的 alpha_train_s1、beta_eval_s7 跑完"); ok(!d.includes("清单估时"), d);
  });
  t("overview", "任务详情的速度行：有进度行、还算不出速度写“暂无速度（进度 i/N）”，没有进度行才写“没有进度行”（#17）", () => {
    const det = i => run(O, `jobDetail(${JSON.stringify({...OV.hosts[0].status.running[i], h: OV.hosts[0]})})`);
    const d = det(2); has(d, "暂无速度（进度 400/21050），预计结束依据：估时（进度刚开始）"); ok(!d.includes("没有进度行"), d);
    has(det(0), "2.5 步/分（预计结束依据：近期速度）");
  });
  t("overview", "etaOf：进度 → 推演的 run 条 → worker 的预计时长 → 清单估时 → 没有", () => {
    const r = run(O, `(() => { const [a, b] = D.hosts; const ja = {...a.status.running[0], h: a}, jb = {...b.status.running[0], h: b};
      const q = a.status.queues.find(q => q.root === ja.root && q.jobs === ja.queue), d = q.dur.alpha_train_s3;
      return [etaOf(ja), etaOf(jb), etaOf({...ja, prog: null, name: "x", est_min: 60}), etaOf({...ja, prog: null, name: "x", est_min: null}),
              etaOf({...ja, prog: null, name: "alpha_train_s3", est_min: 60}), d,
              etaOf({...ja, prog: null, name: "alpha_train_s3", est_min: 60, queue: "jobs/别的.txt"})]; })()`);
    ok(r[0].ts === NOW + 9 * H && r[0].src === "近期速度", JSON.stringify(r[0]));
    ok(r[1].ts === NOW + 2 * H && r[1].src === "worker 推演", JSON.stringify(r[1]));
    ok(r[2].ts === NOW - 2 * H + 3600 && r[2].src === "清单估时", JSON.stringify(r[2]));
    ok(r[3] === null);
    // #140：推演里没有这条 run 条时用 worker 给这条清单行的时长（同类历史等），不是原始 est_min；别的清单里的同名行不算
    ok(r[4].ts === NOW - 2 * H + r[5].min * 60 && r[4].src === r[5].src && r[5].min !== 60, JSON.stringify([r[4], r[5]]));
    ok(r[6].ts === NOW - 2 * H + 3600 && r[6].src === "清单估时", JSON.stringify(r[6]));
  });
  t("overview", "jobsTable / jobDetail / jobLine 的时刻与时长", () => {
    const r = run(O, `(() => { const a = D.hosts[0], j = {...a.status.running[0], h: a};
      return [jobsTable([j], true), jobsTable([{...j, t0: null}], true), jobDetail(j), jobLine(j), jobLine({...j, t0: null})]; })()`);
    has(r[0], `<td class="r">${run(O, `dur(${2 * H})`)}</td>`); has(r[0], `剩 ${run(O, `dur(${9 * H})`)} · ${run(O, `tsHM(${NOW + 9 * H})`)}`, "预计结束");
    has(r[1], `<td class="r">—</td>`, "没有 t0");
    has(r[2], `开始于 ${run(O, `ts(${NOW - 2 * H})`)}`);
    has(r[3], `已跑 ${run(O, `dur(${2 * H})`)}，预计 ${run(O, `tsHM(${NOW + 9 * H})`)}`); ok(!r[4].includes("已跑"), "没有 t0 还写已跑");
  });
  t("overview", "主机页：借来的主机写借用、归还约定与留量；自用主机写租期、本地依赖", () => {
    const b = page(O, "#/host/srv-b"); has(b, "OWNER"); has(b, "前不用：不给对方留余量"); has(b, "借用详情");   // 快照里 OWNER 说好不用（#30）
    const aw = run(O, "D.hosts[1].borrow.keep.away"); run(O, "delete D.hosts[1].borrow.keep.away");
    has(page(O, "#/host/srv-b"), "借来时对方空着，不预先留"); run(O, `D.hosts[1].borrow.keep.away = ${aw}`);
    const a = page(O, "#/host/srv-a"); has(a, "本地依赖"); has(a, run(O, "healText([{heal: true, how: 'copy', bytes: 3e9}])"));
    has(a, "1 格缺文件"); has(a, "alpha_need_w0");                     // 等待项的 miss 字段：概况条与本地依赖表都认它
    ok(run(O, "missW({status: {waiting: [{miss: true, why: \"x\"}, {why: \"缺本地文件：y\"}, {why: \"等资源\"}]}}).length") === 1, "missW：只认 miss 字段，不看文字");
    ok(run(O, "healText([{heal: true, how: 'copy', bytes: 3e9}])") === "从共享盘拷，约 30 秒");
    ok(run(O, "healText([{heal: true, how: 'copy', bytes: 60e9}])") === "从共享盘拷，约 10 分钟");
    ok(run(O, "healText([{heal: false}])") === "会失败");
  });
  t("overview", "主机压力与任务读写：主机页的限流、共享盘读写与基线、本地盘读写；任务详情与跑完的悬停", () => {
    const a = page(O, "#/host/srv-a"), ta = tips(a);
    has(a, "限流 38.5%"); has(a, "共享盘读写"); has(a, "31.4 ms/次"); has(a, "基线 20.0"); has(a, "本地盘读写"); has(a, "忙 38%");
    has(a, "background-color:var(--bad)", "比基线慢标红"); has(ta, "样本 120 / 288 个，还不够，先取 20 ms"); has(ta, "nvme0n1"); has(ta, "192.0.2.7");
    const b = page(O, "#/host/srv-b"), tb = tips(b);
    has(b, "此刻没有读写"); has(b, "基线 26.8"); has(tb, "3900 个样本"); has(tb, "PSI：近 60 秒有任务在等读写的时间占 2.1%");
    ok(!b.includes("本地盘读写"), "没找到本地盘的设备也画了一行"); ok(!b.includes("限流"), "没有限流计数也写了");
    const S = ovCtx(OVS, RR), old = page(S, "#/host/srv-old"); ok(!old.includes("共享盘读写") && !old.includes("本地盘读写"), "旧 worker 没有 press 也画了");
    const d = run(O, `jobDetail(${JSON.stringify({...OV.hosts[0].status.running[0], h: OV.hosts[0]})})`);
    has(d, "此刻 1.0 核、读 35.2 / 写 0.4 MiB/s"); has(d, "CPU 峰值 2.6 核"); has(d, "峰值 180.3 MiB/s"); has(d, "cpus=4 io=heavy");
    const h = run(O, `jobDetail(${JSON.stringify({...OV.hosts[0].status.running[1], h: OV.hosts[0]})})`); ok(!h.includes("CPU 与读写") && !h.includes("资源提示"), "旧 worker 的任务没有这些字段也写了");
    has(tips(run(O, "doneTable(D.hosts[0].done.map(r => ({...r, h: D.hosts[0]})), false)")), "读 48.0 GiB（峰值 210.5 MiB/s）、写 3.0 GiB（峰值 12.0 MiB/s）");
    ok(run(O, `ioText({cores_mean: 1})`) === "", "旧用量行没有这些字段也写了");
  });
  t("overview", "CPU 被配额限流（#39）：工作台告警指出超核的任务，主机表写 GPU 利用率与限流比例，资源卡标红并在条的悬停写超核", () => {
    const A = "srv-a（A6000）：容器 CPU 被配额限流 38.5%（已持续 25 分钟），超核的任务：Alpha 实验 的 alpha_train_s1 实测 9.2 核（给 4 核），线程数、进程数按 $LABMON_CPUS 设就不再抢核";
    ok(run(O, "allAlerts()").includes(A), "工作台告警没有限流那句：" + JSON.stringify(run(O, "allAlerts()")));
    ok(run(O, "alertsOf(D.hosts[0]).find(a => a.msg.includes('限流')).to") === "both");
    const home = page(O, "#/");
    has(home, 'class="hrow-gpu"'); has(home, 'class="bar xs hrow-bar"');
    has(tips(home), "（46%）"); has(tips(home), "近 10 分钟平均 88%"); has(tips(home), "近 10 分钟平均 0%");     // 近 10 分钟吃满程度（#51 + #404 + #665 + #789）
    has(home, 'style="color:var(--bad)"'); has(home, "限流 38.5%"); has(tips(home), "超核：Alpha 实验 的 alpha_train_s1 实测 9.2 核（给 4 核）");
    ok(!/限流 —|限流 null/.test(home), "没有限流计数的主机也写了");
    const a = page(O, "#/host/srv-a"); has(a, "限流 38.5%"); has(tips(a), "超核：给 4 核，1 分钟窗口实测 9.2 核"); has(tips(a), "持续限流 25 分钟");
    // 还没持续满：不告警、琥珀色；持续满但无超核且外部进程不足 1 核时不报告警，限流百分比与标红仍保留；外部进程 ≥ 1 核照常告警；缓过来（throttle 为 null）只剩灰色小字
    run(O, "D.hosts[0].status.throttle.alert = false");
    ok(!run(O, "allAlerts()").some(x => x.includes("限流")), "还没持续满也告警了"); has(page(O, "#/"), 'style="color:var(--warn)"');
    run(O, "D.hosts[0].status.throttle.alert = true; D.hosts[0].status.throttle.over = []; D.hosts[0].status.throttle.other = 0.3");
    ok(!run(O, "allAlerts()").some(x => x.includes("限流")), "无超核且无外部抢核仍报告警");
    ok(!run(O, "alertsOf(D.hosts[0])").some(a => a.msg.includes("限流")), "主机告警里仍有无动作价值的限流提示");
    const noOverHome = page(O, "#/"), noOverHost = page(O, "#/host/srv-a");
    has(noOverHome, 'style="color:var(--bad)"'); has(noOverHome, "限流 38.5%"); has(tips(noOverHome), "持续限流 25 分钟");
    has(noOverHost, 'style="color:var(--bad)"'); has(noOverHost, "限流 38.5%"); has(tips(noOverHost), "持续限流 25 分钟");
    run(O, "D.hosts[0].status.throttle.other = 3.24");
    ok(run(O, "allAlerts()").some(x => x.endsWith("labmon 之外的进程占 3.2 核")), "外部抢核 ≥1 核时未告警");
    ok(run(O, "thrText(D.hosts[0])").endsWith("labmon 之外的进程占 3.2 核"));
    run(O, "D.hosts[0].status.throttle = null");
    has(page(O, "#/"), '<span class="sm mut" style="" ');
    run(O, `D.hosts[0].status.throttle = ${JSON.stringify(OV.hosts[0].status.throttle)}`);
  });
  t("overview", "本地盘开机以来的新写入（#149）：主机页的资源行、概况条与「本地盘」选项卡，组内卡片的小标与抽屉，续租、关机、换人、批量续租的确认，借用归还的确认", () => {
    const LA = "本地盘开机以来 labmon 之外写了 11.7 GiB（/root/.cache/huggingface/hub、/root/work/ckpt、/opt/conda/pkgs），续租会清空，要留的先挪到共享盘";
    ok(run(O, "lwText(D.hosts[0].lw)") === LA, "lwText 与 fleet.lw_text 口径不同：" + run(O, "lwText(D.hosts[0].lw)"));   // 同一句在 test_fleet 里对 Python 也断言
    ok(run(O, 'lwPath("/root/.")') === "/root（本层）" && run(O, 'lwPath("/.")') === "/（本层）" && run(O, 'lwPath("/a/b")') === "/a/b");
    // 主机页：资源行的总量条（项目色的缓存、斜纹的 labmon 之外按目录）、过门槛的 --heat 数字与小标、概况条一句、原来的 /tmp 一行与「未纳管」没了
    O.RTAB = "lw"; const a = page(O, "#/host/srv-a"), ta = tips(a); O.RTAB = "done";
    has(a, "labmon 之外 <span class=\"heat-n hi\">11.4</span>"); has(a, "27.4 / 750 GiB"); has(a, '<span class="heat hi"'); has(a, "本地盘 11.7 GiB");
    has(ta, "/root/.cache/huggingface/hub\n4.8 GiB，最近写入 3.0 小时前"); has(ta, "proj-a 缓存 $LABMON_CACHE：14.0 GiB"); has(ta, LA + "\n各目录在下方「记录 · 本地盘」");
    ok(!a.includes("未纳管") && !a.includes("容器本地 /tmp"), "旧的 /tmp 一行还在");
    has(a, "开机以来新写的目录"); has(a, "/<wbr>root/<wbr>.cache/<wbr>huggingface/<wbr>hub"); has(a, "/root（本层）"); has(a, "其余 3 处"); has(a, "扫于 10 分钟前");
    // 选项卡里的总量条按写的总量画（缓存项目色、单格临时淡色、labmon 之外斜纹、/dev/shm）：各段加起来是整条；资源行的按配额画，只占一小截
    has(a, "proj-a 的缓存"); has(a, "斜纹：labmon 之外，按目录（过 1 GiB 变紫）");
    const wsum = js => [...run(O, js).matchAll(/width:([\d.]+)%/g)].reduce((s, m) => s + +m[1], 0);
    const whole = wsum("lwBar(D.hosts[0].lw, D.hosts[0].status.storage.local, true)"), cap = wsum("lwBar(D.hosts[0].lw, D.hosts[0].status.storage.local)");
    ok(Math.abs(whole - 100) < 1 && cap > 3 && cap < 4.5, `总量条各段之和：按写的 ${whole}%（该是 100%），按配额 ${cap}%（该是 27.4 / 750）`);
    // 借来的主机：目录从借来时算起；归还确认列借用期间 labmon 目录之外新写的（对方原有的不列）
    O.RTAB = "lw"; const b = page(O, "#/host/srv-b"); O.RTAB = "done";
    has(b, run(O, "ts(D.hosts[1].lw.scan.since)") + " 以后新写的目录"); has(b, "还有 1 个目录没扫"); has(b, "对方续租时清空");
    ok(!b.includes("续租会清空，要留的"), "借来的主机概况条不该提续租");
    for (const k of ["bret", "bnow"]) {
      const p = run(O, `POP = {k: "${k}", id: "srv-b"}; borrowBtns(srvById("srv-b"))`);
      has(p, "借用期间本地盘 labmon 目录之外新写了 1.6 GiB（多半是我们的任务写的：/root/beta_out、/tmp（本层））。归还只删 /tmp/labmon，这些留在 OWNER 那边、我们拿不到；要留的先挪到共享盘。", k);
    }
    ok(run(O, `lwLeft({lw: {scan: {b: 0.0001, top: []}}}, "x")`) === "" && run(O, "lwLeft(undefined, 'x')") === "", "不到 1 MiB 的不该说");
    // 组内：过门槛的卡片有小标，没过的没有；抽屉里一行总量条、一节明细（没扫的说为什么）
    const f = page(O, "#/hosts/scm"), card = id => { const i = f.indexOf(`id="fc-${id}"`), j = f.indexOf('id="fc-', i + 5); return f.slice(i, j < 0 ? undefined : j); };
    has(card("srv-d"), "本地盘 6.2 GiB"); ok(!card("srv-g").includes("本地盘"), "没过门槛的也标了");
    const d = page(O, "#/hosts/scm/srv/srv-d"); has(d, "<b>本地盘</b>"); has(d, "/<wbr>root/<wbr>data/<wbr>out/<wbr>run1"); has(d, "其余 5 处"); has(d, "扫于 30 分钟前");
    has(d, "labmon 之外 <span class=\"heat-n hi\">6.2</span>");
    has(page(O, "#/hosts/scm/srv/srv-b"), "借用中不扫：扫出来的混着我们的"); has(page(O, "#/hosts/scm/srv/srv-g"), "下一次探测时扫");
    has(page(O, "#/hosts/scm/srv/srv-a"), "/<wbr>root/<wbr>work/<wbr>ckpt", "自用主机的抽屉");
    // 确认：过门槛的要勾（同 fleetops._risk），勾选框说清是清空还是中断；续租一台、关机、换人、批量续租都一样
    ok(run(O, 'FRISKY(srvById("srv-d")) && !FBUSY(srvById("srv-d")) && !FRISKY(srvById("srv-g"))'), "FRISKY 没算上本地盘");
    const LD = v => `本地盘开机以来 labmon 之外写了 6.2 GiB（/root/data/out/run1、/root/.vscode-server、/home/u/.cache/pip），${v}会清空，要留的先挪到共享盘`;
    let r = run(O, 'POP = {k: "renew", id: "srv-d", ack: false}; renewAsk(srvById("srv-d"))'); has(r, LD("续租")); has(r, "已和 PERSON3 说好，本地盘可以清空");
    r = run(O, 'goRenew(srvById("srv-d"))'); has(r, 'class="btn danger"'); has(r, "disabled>续租</button>", "没勾时确认钮该灰着、写「续租」不写「中断」");
    ok(run(O, 'renewAsk(srvById("srv-a"))').includes("确认可以中断、本地盘可以清空"), "自用主机在跑任务又写得多：两件都要说");
    // 分层（#14）：一句结论 → 琥珀框里要勾的 → 折起来的细节；细节的开合跟着 POP.more，重画不收回去
    r = run(O, 'POP = {k: "renew", id: "srv-d", ack: false}; renewAsk(srvById("srv-d"))');
    has(r, '<div class="rk-say"><b>续租 PERSON3</b>：会清空本地盘上 labmon 之外写的 6.2 GiB。</div>'); has(r, '<div class="rk-need">');
    ok(r.indexOf("rk-need") < r.indexOf("<summary>细节</summary>"), "细节该在要勾的风险后面"); ok(!/<details class="rk-more" open>/.test(r), "细节缺省该收着");
    has(r.slice(r.indexOf("<summary>细节</summary>")), "停旧作业 → 提交新作业", "步骤该折进细节");
    ok(/<details class="rk-more" open>/.test(run(O, 'POP.more = true; renewAsk(srvById("srv-d"))')), "展开过的细节重画后又收起了");
    r = run(O, 'POP = {k: "renew", id: "srv-a", ack: false}; renewAsk(srvById("srv-a"))');
    has(r, "：会中断在跑的任务，清空本地盘上 labmon 之外写的"); has(r, "丢掉 1 格待跑任务要的本地文件。", "补不了的本地文件该进结论");
    ok(!run(O, 'renewAsk(srvById("srv-g"))').includes("rk-need"), "空闲又没写多少的不该有要勾的框");
    has(run(O, 'renewAsk(srvById("srv-g"))'), "现在没有实验在跑，本地盘也没写多少。"); run(O, "POP = null");
    r = run(O, 'POP = {k: "off", id: "srv-d", ack: false}; offAsk(srvById("srv-d"))'); has(r, LD("关机")); has(r, "本地盘可以清空"); ok(!r.includes("会中断它"), "只是本地盘写得多不该说中断");
    ok(run(O, 'offGo(srvById("srv-d"))').includes("disabled"), "没勾就能关机");
    r = run(O, 'FWIZ = {kind: "swap", sid: "srv-d", pv: {}, ack: false}; wizForm()'); has(r, LD("换人")); has(r, "已和 PERSON3 说好，本地盘可以清空"); run(O, "FWIZ = null");
    r = run(O, 'RPICK = {key: DH.renew(""), sel: new Set(["srv-d"]), ack: new Set()}; renewDrawer("")'); has(r, LD("续租")); has(r, 'data-rack="srv-d"'); has(r, "在跑实验或本地盘写得多：先勾选确认");
    ok(/data-fop="renewgo" disabled/.test(r), "没勾就能批量续租");
    ok(!/data-fop="renewgo" disabled/.test(run(O, 'RPICK.ack.add("srv-d"); renewDrawer("")')), "勾了确认还是不能批量续租");
    // 输验证码时勾选锁住：要提交的 ids、ack 已记进 FCAP.next，再改勾选只改了页面、提交的还是旧的（Codex 审查 #20）
    r = run(O, 'FCAP = {code: "ab12", tok: "t", input: "", t: Date.now(), next: {act: "renew", body: rpBody(RPICK)}, pop: "renew"}; renewDrawer("")');
    ok(/data-rsel="srv-d" checked\s+disabled/.test(r) && /data-rack="srv-d" checked\s+disabled/.test(r), "输验证码时还能改勾选");
    run(O, "FCAP = null; RPICK = null");
    // #316：借用中的在线服务器在抽屉、主机页与批量续租抽屉均允许直接续租（换人/换节点/关机/开保活仍隐藏）；批量续租默认不自动勾选借用机，单台入口默认勾选并走确认框
    const sbBtns = run(O, 'srvBtns(D.fleet.servers.find(s => s.id === "srv-b"))');
    has(sbBtns, 'data-fop="renewone"');
    ok(!sbBtns.includes('data-kind="swap"') && !sbBtns.includes('data-kind="move"') && !sbBtns.includes('data-fop="offpick"') && !sbBtns.includes('data-fop="ka"'),
      "借用中服务器抽屉仍应隐藏换人、换节点、关机、开保活");
    ok(!run(O, 'srvBtns({...D.fleet.servers.find(s => s.id === "srv-b"), state: "down"})').includes('data-fop="renewone"'),
      "掉线的借用机不该显示续租按钮");
    has(run(O, 'hostCard(D.hosts.find(h => h.id === "srv-b"), {mode: "page"})'), 'data-fop="renewone"', "主机页借用机统一主机卡应同步开放续租按钮");
    r = run(O, 'RPICK = null; renewDrawer("")');
    ok(!/data-rsel="srv-b"[^>]*checked/.test(r), "批量续租抽屉打开时默认不应自动勾选借用中服务器");
    ok(!/data-rsel="srv-b"[^>]*disabled/.test(r), "借用中的服务器在批量续租里应允许手动勾选");
    has(r, "正借来在用：续租会重启容器并重新拉起借用 worker");
    r = run(O, 'RPICK = null; renewDrawer("srv-b")');
    ok(/data-rsel="srv-b" checked/.test(r), "从单台入口打开批量续租抽屉时应默认勾选借用中服务器");
    ok(JSON.stringify(run(O, "rpBody(RPICK).ids")) === '["srv-b"]', "rpBody 应包含已勾选的借用中服务器");
    has(r, 'data-rack="srv-b"', "在跑任务的借用中服务器应照常要求勾选确认");
    ok(/data-fop="renewgo" disabled/.test(r), "未勾选确认时不应允许提交续租");
    ok(!/data-fop="renewgo" disabled/.test(run(O, 'RPICK.ack.add("srv-b"); renewDrawer("srv-b")')), "勾选确认后应允许提交续租");
    // #316 审查回归：借用机纯 CPU 任务（sample.work 只有保活、顶层 work 有 cpu_job）仍触发 FRISKY 并写出任务名；不可自愈本地依赖不写“续租完先不恢复放行”
    r = run(O, `POP = {k: "renew", id: "srv-b", ack: false}; renewAsk({...srvById("srv-b"), state: "job", work: [{kind: "job", label: "cpu_job"}], sample: {work: [{kind: "keepalive", label: "保活"}]}})`);
    has(r, "在跑任务（cpu_job），续租会中断它");
    has(r, 'class="rk-need"');
    r = run(O, `(() => { const h = D.hosts.find(e => e.id === "srv-b"), orig = h.status.local; h.status.local = {jobs: [{job: "dep_job", heal: false, files: ["/tmp/x/a.bin"], bytes: 1024}]}; try { POP = {k: "renew", id: "srv-b", ack: false}; return renewAsk(srvById("srv-b")); } finally { h.status.local = orig; POP = null; } })()`);
    has(r, "续租完会直接拉起借用 worker 放行");
    ok(!r.includes("续租完先不恢复放行"), "借用机不走 held 态，不应提示续租完先不恢复放行");
    run(O, "RPICK = null");
    const bsDown = run(O, 'borrowSec({...D.fleet.servers.find(s => s.id === "srv-b"), state: "down"})');
    has(bsDown, "这台已掉线，ssh 连不上时无法直接归还或续租：若怀疑作业已被平台停掉，先在平台服务器页点「与平台核对」");
    ok(!run(O, 'borrowSec(D.fleet.servers.find(s => s.id === "srv-b"))').includes("这台已掉线"), "在线的借用机不该出掉线解开提示");
    // 预备续租的确认也提一句
    has(run(O, 'POP = {k: "reserve", id: "srv-a"}; renewBtns(D.hosts[0])'), LA); run(O, "POP = null");
  });
  t("overview", "CPU 记账、页缓存、让路与读写拥塞嫌疑：主机页的 CPU 与内存两行、任务详情与等待表的估计、CPU 被挡的告警、记录页的分类", () => {
    const a = page(O, "#/host/srv-a"), ta = tips(a);
    has(a, "记账 4.0 / 17"); has(a, "可放 12.5"); has(ta, "放行按 CPU 记账"); has(ta, "alpha_train_s1：记账还没占上的 3.0 核"); has(ta, "$LABMON_CPUS 是开跑时给它记的核数");
    has(a, "收不回 4.5"); has(ta, "页缓存 15.4 GiB"); has(ta, "放行与内存闸门不算它"); has(ta, "红线 90% 是内存闸门");
    has(ta, "共享盘扫描与拷本地依赖先让路"); has(ta, "此刻：慢"); has(ta, "先不开始新的扫描，同一件最多推迟 30 分钟");
    const b = page(O, "#/host/srv-b"); has(b, "记账 1.2 / 7"); has(b, "可放 4.8"); ok(!tips(b).includes("此刻：慢"), "共享盘不慢也写了慢");
    const S = ovCtx(OVS, RR), old = page(S, "#/host/srv-old"); ok(!old.includes("记账 ") && !old.includes("可放 "), "旧 worker 没有 room 也画了记账、可放");
    const d = run(O, `jobDetail(${JSON.stringify({...OV.hosts[0].status.running[0], h: OV.hosts[0]})})`);
    has(d, "CPU 4.0 核（内存、显存 = max(估计值, 实测)"); has(d, "CPU 4 核（提示值）"); has(d, "cpus= 进 CPU 记账，io= 只记录");
    // #582：用卡的进程退出、同类不回卡的显存让出：记账一行写“显存已让出（GPU 段几点结束）”，没让出的不写
    const r0 = OV.hosts[0].status.running[0], dv = run(O, `jobDetail(${JSON.stringify({...r0, vrel: r0.t0 + 600, acct: {...r0.acct, vram: 0}, h: OV.hosts[0]})})`);
    has(dv, "显存 0.0 GiB"); has(dv, "，显存已让出（GPU 段 "); has(dv, "显存按实测让出"); ok(!d.includes("显存已让出"), "没让出的也写了显存已让出");
    const w = run(O, "waitingTable(D.hosts[0].status.waiting.map(x => ({...x, h: D.hosts[0]})), false)");
    has(tips(w), "CPU 8 核（同名 近 3 次峰值 ×1.1）"); has(w, "CPU 不够：要 8 核");
    // #61：内存与显存的估计来源不同时分开写，相同时只写一次；没有 ram_src 的（#61 之前放行、被接管的）按同一来源
    has(tips(w), "内存 5.8 GiB（同队列 近 2 次峰值 ×1.1）、每卡显存 20.9 GiB（提示值）"); has(d, "估计 内存 5.8 GiB、每卡显存 20.9 GiB（同 tag 近 5 次峰值 ×1.1）");
    const rb = OV.hosts.flatMap(h => (h.status?.running || []).map(j => ({...j, h}))).find(j => j.name === "beta_eval_s7");
    has(run(O, `jobDetail(${JSON.stringify(rb)})`), "估计 内存 3.0 GiB、每卡显存 7.0 GiB（提示值）");
    const al = run(O, "alertsOf(D.hosts[0]).map(a => a.msg)").join("\n"); has(al, `beta_eval_s1 因 CPU 被挡 ${run(O, "dur(900)")}：CPU 不够`);
    ok(!al.includes("alpha_train_s2 因 CPU"), "没被 CPU 挡的也报了");
    ok(JSON.stringify(run(O, 'evk("io_suspect")')) === JSON.stringify(["读写拥塞嫌疑", "warn", "disk"]), "io_suspect 的名字与分类");
    has(page(O, "#/log"), "读写拥塞嫌疑：alpha_train_s1");
  });
  t("overview", "告警给谁看（#142）：依赖等不来、因 CPU 被挡只给实验会话，不算总览、侧栏与主机圆点，主机页折在「给实验会话的提示」里", () => {
    const to = run(O, "alertsOf(D.hosts[0]).map(a => [a.to, a.msg])"), ag = to.filter(([w]) => w === "agent").map(([, m]) => m);
    ok(ag.some(m => m.includes("beta_eval_s3 等的 beta_prep 跑失败了")) && ag.some(m => m.includes("因 CPU 被挡")), "依赖、CPU 该只给会话：" + JSON.stringify(to));
    ok(to.every(([w]) => ["user", "agent", "both"].includes(w)), "受众写错：" + JSON.stringify(to));
    const all = run(O, "allAlerts()").join("\n"); ok(!all.includes("因 CPU 被挡") && !all.includes("等的 beta_prep 跑失败了"), "总览算进了只给会话的：" + all);
    const nb = run(O, `navModel(route()).secs.find(s => s.id === "host").items[0].bad`); ok(nb === run(O, "forUser(alertsOf(D.hosts[0])).length"), "侧栏红点算进了只给会话的：" + nb);
    const hp = page(O, "#/host/srv-a"), box = hp.slice(hp.indexOf('<div class="alerts">'), hp.indexOf("</div></div>", hp.indexOf('<div class="alerts">')));
    ok(!box.includes("因 CPU 被挡"), "主机页红框里有只给会话的");
    const fold = hp.slice(hp.indexOf('<details class="agal'), hp.indexOf("</details>", hp.indexOf('<details class="agal')));
    has(fold, `给实验会话的提示 ${ag.length} 条`); has(fold, "因 CPU 被挡"); ok(!/<details class="agal[^>]*\bopen\b/.test(fold), "主机页的提示该默认折叠");
    // 借来的约定挡住两边都要：工作台上写给用户的那句（borrow.late_say），不写给会话的命令
    const bc = run(O, "alertsOf(D.hosts[1])").find(a => a.msg.includes("不会在这台放行")); ok(bc.to === "both" && !bc.msg.includes("labmon worker add"), JSON.stringify(bc));
  });
  t("overview", "alertsOf：可续租时有 [fleet] 段说到主机页点，没有就说去平台；掉线、旧状态、租期将到", () => {
    const a = run(O, `alertsOf({...D.hosts[0], renew: {state: "ready", why: "都跑完了"}}).map(a => a.msg)`).join("\n"); has(a, "到主机页点「续租」");
    const S = ovCtx(OVS, RR), s = run(S, "D.hosts.map(h => alertsOf(h).map(a => a.msg))");
    has(s[0].join("\n"), `掉线 ${run(S, "dur(20 * 60)")}。租期已到`); has(s[1].join("\n"), "请到平台手动续租"); has(s[1].join("\n"), `worker 已 ${run(S, "dur(1000)")}没更新状态`);
    ok(!s.flat().join("\n").includes("labmon worker start"), "告警不应再暴露 labmon worker start 命令");
    has(s[3].join("\n"), "读不出"); ok(!leak(s.flat().join("\n")), "告警里漏 NaN/undefined");
    has(run(O, `alertsOf({...D.hosts[0], lease_end: D.generated + 3600}).map(a => a.msg)`).join("\n"), "到期");
    const dw = run(O, "alertsOf(D.hosts[0]).map(a => a.msg)").join("\n"); ok(dw.includes("的 beta_eval_s3 等的 beta_prep 跑失败了"), "依赖等不来：" + dw);
    ok(!run(O, "alertsOf(D.hosts[0]).map(a => a.msg)").join("\n").includes("beta_eval_s2"), "被临时指令挡住的不报警");
    const bc = run(O, "alertsOf(D.hosts[1]).map(a => a.msg)").join("\n");                 // 借来的主机上约定归还挡住、不会再放的清单（borrow.late_jobs）
    has(bc, "srv-b：Beta 实验 的 车道 3 · b3 还有 2 个任务不会在这台放行：约定归还 11-14 09:00 前跑不完（估 330 分钟）；截止取的是 OWNER 的租期到期，提前 1 小时，延长约定推不迟它，由实验会话换到别的在用主机");
    ok(!bc.includes("改约定"), "截止取对方租期时不写改约定");                 // 车道名取 laneOf + laneName，文字取 borrow.late_say
    has(run(O, `alertsOf({...D.hosts[1], borrow: {...D.hosts[1].borrow, late: [{...D.hosts[1].borrow.late[0], queue: "jobs/zz.txt"}]}}).map(a => a.msg)`).join("\n"), "的 jobs/zz.txt 还有", "对不上快照车道的用队列名");
    ok(!run(O, "alertsOf({...D.hosts[1], borrow: {...D.hosts[1].borrow, late: []}}).map(a => a.msg)").join("\n").includes("不会在这台放行"), "没有 late 也报了约定挡住");
    has(page(O, "#/host/srv-b"), "不会在这台放行");
  });
  t("overview", "主机页卡片操作：主机在 [fleet] 里才给「续租」按钮，不在就只有预备 / 取消预备", () => {
    const h = run(O, 'hostCard(D.hosts[0], {mode: "page"})'); has(h, "renewone"); has(h, "预备续租"); has(h, "本地依赖 2 格");
    const S = ovCtx(OVS, RR), h2 = run(S, 'hostCard(D.hosts[1], {mode: "page"})'); ok(!h2.includes("renewone"), "主机清单没有 [fleet] 段还给了续租一台的按钮"); has(h2, "取消预备");
    clean(run(O, 'hostCard(D.hosts[1], {mode: "page"})'), "借来的主机页卡片");
    const bs = run(O, "borrowSec(D.fleet.servers[0])"); has(bs, `借来</span><span>${run(O, `ts(${NOW - 16 * H})`)}`, "借用抽屉：借来的时刻是 epoch 秒，经 ts");
    ok(run(O, "dtLocal(0)") === "" && /^\d{4}-\d\d-\d\dT\d\d:\d\d$/.test(run(O, `dtLocal(${NOW})`)), "dtLocal：epoch 秒 → 时刻控件的值");
  });
  t("overview", "窄屏的弹窗贴在屏幕底部，宽表照常横向滚，页面不被撑宽（Issue #11）", () => {
    const m = /@media \(max-width: 860px\) \{([\s\S]*?)\n\}\n<\/style>/.exec(ovHtml); ok(m, "找不到窄屏一段");
    const nar = m[1].replace(/\s+/g, " ");                 // 空白压成一个空格再比，换行、对齐改了不误报
    ok(/\.scroll:has\(\.pop\) ?\{ ?overflow-x: auto;? ?\}/.test(nar), "窄屏下开着弹窗的滚动区又不滚了（宽表会把整页撑宽）");
    ok(/\.pop, ?\.pop-l \.pop ?\{ ?position: fixed; top: auto;[^}]*bottom: calc\(var\(--tabh\) \+ var\(--kb, 0px\)\);[^}]*max-width: none;[^}]*overflow-y: auto;/.test(nar),
       "窄屏的弹窗要 fixed 贴底、让出底栏与软键盘、太高时自己滚");
    ok(/:focus\) \.pop, ?#drw \.pop ?\{ ?bottom: calc\(8px \+ env\(safe-area-inset-bottom\) \+ var\(--kb, 0px\)\);/.test(nar), "打字时（底栏收起）与抽屉里的弹窗贴到底、让出软键盘");
    ok(/body:has\(#drw [^{]*:focus\) #drw \.pane ?\{ ?bottom: var\(--kb, 0px\);/.test(nar), "抽屉里打字时抽屉要让出软键盘（批量续租底部的验证码，Codex 审查 #20）");
    ok(/\.scroll:has\(\.pop\) ?\{ ?overflow: visible;? ?\}/.test(ovHtml.slice(0, m.index).replace(/\s+/g, " ")), "宽屏的弹窗不被滚动区裁掉（这条不能丢）");
    // fitPops：量软键盘占掉的高度与看得见的高度；贴底（fixed）的不挪；宽屏的超出所在区域（与视口取交）左边往右挪、右边往左挪（#143：抽屉里靠右、向右开的弹窗）
    const O = ovCtx(OV, RR);
    run(O, `SP = {}; document.documentElement.style.setProperty = (k, v) => { SP[k] = v; };
      DB = {getBoundingClientRect: () => ({left: 600, right: 1200})};      // 抽屉贴右，比视口（1000 宽）还宽出一截
      mkPop = (pos, left, right, db) => ({pos, style: {}, offsetLeft: 10, closest: q => q === ".db" && db ? DB : null, getBoundingClientRect: () => ({left, right})});
      PS = [mkPop("fixed", -40, 200), mkPop("absolute", -40, 200), mkPop("absolute", 900, 1180, true), mkPop("absolute", 650, 900, true)];
      PS[0].style.right = "-57px"; PS[0].style.left = "3px"; document.querySelectorAll = q => q === ".pop" ? PS : [];
      getComputedStyle = el => ({position: el.pos}); visualViewport = {height: 500, offsetTop: 20}; innerHeight = 800; document.documentElement.clientWidth = 1000; fitPops()`);
    ok(run(O, 'SP["--kb"]') === "280px" && run(O, 'SP["--vvh"]') === "500px", "软键盘：" + JSON.stringify(run(O, "SP")));
    const ps = i => run(O, `PS[${i}].style.left + "|" + PS[${i}].style.right`);
    ok(ps(2) === "-178px|auto", "抽屉里超出视口右边的弹窗没往左挪回视口（#143）：" + ps(2));
    ok(run(O, `(() => { const f0 = fitPops; let n = 0; fitPops = () => n++; location.hash = "#/p/proj-a/manage"; render(true); render(false); fitPops = f0; location.hash = "#/"; return n; })()`) === 2,
       "项目页（「管理」抽屉）重画后没量弹窗（#143）");
    ok(ps(0) === "|", "宽屏挪过又转到窄屏的弹窗，内联的 left、right 没清掉（会盖过贴底的样式、伸出屏幕）：" + ps(0));
    ok(ps(1) === "58px|auto", "宽屏超出左边的没往右挪到区域左边 8px 处：" + ps(1));
    ok(ps(3) === "|", "放得下的弹窗不该挪：" + ps(3));
    run(O, "SP = {}; visualViewport = undefined; fitPops()"); ok(!("--kb" in run(O, "SP")), "没有 visualViewport 时不该写 --kb");
  });
  t("overview", "选一个将来的时刻（Issue #9、#26）：whenPick 的日期框 + 时分下拉、缺省现在、小签累加、一句到几点；过去的、没填完的、停在现在的拦下；显示经 tsNear", () => {
    const O = ovCtx(OV, RR), T = NOW + 26 * H + 37 * 60, until = OV.fleet.servers.find(s => s.id === "srv-b").borrow.until;
    ok(new Date(until * 1000).getMinutes() === 37, "快照里的约定该是 18:37");
    // 借用抽屉、概况条、小标签：约定与截止经 tsNear（今天的只写时分），精确到分
    const bs = run(O, 'borrowSec(D.fleet.servers.find(s => s.id === "srv-b"))');
    has(bs, `约定</span><span>${run(O, `tsNear(${until})`)}</span>`, "借用抽屉的约定"); has(bs, `截止</span><span>${run(O, `tsNear(${NOW + 6 * 86400})`)} `, "借用抽屉的截止");
    ok(run(O, `tsNear(${until})`).endsWith(":37"), "约定要写到分");
    const soon = NOW + 120, near = run(O, `tsNear(${soon})`), bb = run(O, `hostTags({...D.hosts[1], borrow: {...D.hosts[1].borrow, cutoff: ${soon}, why: "约定"}, tags: undefined}, {now: D.generated})`);
    has(bb, "借自 OWNER"); has(bb, `${near} 前跑得完的任务才放行（约定）`); clean(bb, "约定在今天的借用标签");
    if (new Date(soon * 1000).toDateString() === new Date().toDateString()) ok(near === run(O, `tsHM(${soon})`), "今天的只写时分：" + near);
    has(run(O, `borrowText({...D.hosts[1].borrow, cutoff: ${soon}, why: "约定"}, D.generated)`), `${near} 前跑得完的任务才放行（约定）`);
    // 借来用的表单（Issue #26）：日期框 + 时、分两个下拉（分按 5 分钟一档，已有的值不在档上时另加它那一分），小签、一句到几点
    const form = v => run(O, `POP = {k: "bor", id: "srv-d", sel: new Set(), until: ${v}, ok: true, light: true, ack: false}; borrowForm(srvById("srv-d"))`);
    const TD = run(O, `dtLocal(${T})`), [, TDd, TDh, TDm] = /^(.*)T(\d\d):(\d\d)$/.exec(TD);
    let f = form(`dtLocal(${T})`);
    has(f, `<input type="date" id="fbuntil" class="when-in when-d" min="${run(O, "dtLocal(Date.now() / 1000).slice(0, 10)")}" value="${TDd}">`);
    ok(!/type="datetime-local"/.test(f), "还在用 datetime-local（有的浏览器只弹日期，时分要手打）");
    ok(new RegExp(`id="fbuntil-h"[^>]*>(<option>\\d\\d</option>)*<option selected>${TDh}</option>`).test(f), "时的下拉没选中 " + TDh);
    ok(new RegExp(`id="fbuntil-m"[^>]*>.*<option selected>${TDm}</option>`).test(f), "分的下拉没选中 " + TDm + "（不在 5 分钟档上的要另加）");
    ok((f.match(/<select id="fbuntil-m"[^]*?<\/select>/)[0].match(/<option/g) || []).length === 12 + (+TDm % 5 ? 1 : 0), "分的下拉按 5 分钟一档");
    ok(!/<option value="" selected>--/.test(f), "有值时不该留「--」");
    for (const c of [">现在<", ">+1 小时<", ">+3 小时<", ">+1 天<", ">+3 天<", ">不约定<"]) has(f, c, "小签");
    for (const c of ["+2 小时", "明早 9 点", "今晚 23 点"]) ok(!f.includes(c), "旧的快捷小签没删：" + c);
    has(f, `到 <b>${run(O, `tsNear(${T})`)}</b>，还有 `); has(f, "约定还的时间"); clean(f, "借来用的表单");
    // 不约定：空着时两个下拉写「--」、「不约定」选中；点「借来用」照样发（until 为空）
    f = form('""'); has(f, "不约定：只按对方租期截止"); has(f, `class="wq clr on"`, "空着时「不约定」选中"); ok((f.match(/<option value="" selected>--<\/option>/g) || []).length === 2, "空着时时、分写「--」");
    run(O, `FP = []; fleetPost = async (k, b) => { FP.push(b); return {}; }; pollOps = () => {}; borrowAct("bgo", "srv-d")`);
    ok(run(O, "FP.length") === 1 && run(O, "FP[0].until") === null, "不约定没发出去：" + JSON.stringify(run(O, "FP")));
    // 缺省：打开借来用的弹窗，值是现在的下一个 5 分钟档；说明行写“请选一个将来的时刻”（不标红），点确认时拦下
    run(O, `POP = null; borrowAct("bpick", "srv-d")`);
    const wn = run(O, "whenNow()"), now = Date.now() / 1000;
    ok(wn % 300 === 0 && wn >= now - 1 && wn - now <= 300, "whenNow 该是下一个 5 分钟档：" + (wn - now));
    ok(run(O, "POP.until") === run(O, `dtLocal(${wn})`) && run(O, "POP.wnow") === true, "缺省该是现在：" + run(O, "POP.until"));
    f = run(O, 'borrowForm(srvById("srv-d"))');
    has(f, `<span class="mut">请选一个将来的时刻`); ok(!f.includes(`class="when bad"`), "缺省（现在）不该一打开就标红"); ok(/class="wq on"[^>]*>现在</.test(f), "缺省时「现在」选中");
    run(O, `FP = []; POP.ok = true; borrowAct("bgo", "srv-d")`); ok(run(O, "FP.length") === 0, "停在「现在」还发了请求"); ok(!run(O, "POP.err"), "拦下时又写了一行红字");
    has(run(O, 'whenSay(POP.until, "不约定", {fresh: true, stop: true})'), `<span class="bad">请选一个将来的时刻`, "拦下后说明行标红");
    // 小签在当前的值上累加（可连点）；「现在」回到下一个 5 分钟档；清空是不约定
    run(O, `whenTap({add: "24"}); whenTap({add: "24"})`);
    ok(run(O, "POP.until") === run(O, `dtLocal(${wn + 48 * H})`) && run(O, "POP.wnow") === false, "点两次 +1 天该是 +2 天：" + run(O, "POP.until"));
    run(O, `whenTap({add: "3"})`); ok(run(O, "POP.until") === run(O, `dtLocal(${wn + 51 * H})`), "+3 小时接着加");
    has(run(O, 'borrowForm(srvById("srv-d"))'), `到 <b>${run(O, `tsNear(${wn + 51 * H})`)}</b>`);
    run(O, `FP = []; borrowAct("bgo", "srv-d")`); ok(run(O, "FP.length") === 1 && run(O, "FP[0].until") === wn + 51 * H, "累加后的约定没发对：" + JSON.stringify(run(O, "FP")));
    run(O, `POP = {k: "bor", id: "srv-d", sel: new Set(), until: dtLocal(${T}), ok: true, light: true}; whenTap({add: "1"})`); ok(run(O, "POP.until") === run(O, `dtLocal(${T + H})`), "+1 小时要加在选择器当前的值上");
    run(O, `whenTap({wq: "now"})`); ok(run(O, "POP.until") === run(O, `dtLocal(whenNow())`) && run(O, "POP.wnow") === true, "「现在」没回到现在");
    run(O, `whenTap({wq: "clr"})`); ok(run(O, "POP.until") === "" && run(O, "POP.wnow") === false, "清空没变成不约定");
    run(O, `whenTap({add: "1"})`); ok(run(O, "POP.until") === run(O, `dtLocal(whenNow() + ${H})`), "空着时 + 从现在加");
    // 已经过去的值（改约定时原约定已过）：+ 从现在加，不在过去的值上加
    run(O, `POP.until = dtLocal(${NOW - 5 * H}); whenTap({add: "1"})`); ok(run(O, "POP.until") === run(O, `dtLocal(whenNow() + ${H})`), "过去的值点 + 该从现在加：" + run(O, "POP.until"));
    run(O, `POP.until = "T15:25"; whenTap({add: "24"})`); ok(run(O, "POP.until") === run(O, `dtLocal(whenNow() + ${24 * H})`), "没填完的点 + 该从现在加");
    // 焦点停在时刻控件上点小签：先失焦再重画（common.js 的点击处理），显示的与 POP 里的（也就是要发的）一致；不失焦时 render(false) 被 editing 挡住（审查 #27 第 1 条，#131）
    {
      const Q = ovCtx(OV, RR, "#/"), F = NOW + 26 * H, D9 = run(Q, `dtLocal(${F})`).slice(0, 10) + "T09:55";
      run(Q, `render(true); POP = {k: "sf", id: "proj-b", until: "${D9}", wnow: false}; render(true); BL = 0`);
      has(el(Q, "view").innerHTML, `<option selected>09</option>`, "改时 09 后的弹窗");
      for (const k of [{when: "schu", add: "3"}, {when: "schu", wq: "now"}, {when: "schu", wq: "clr"}]) {
        run(Q, `document.activeElement = {type: "select-one", closest(q) { return /select/.test(q) ? this : null; }, blur() { BL++; document.activeElement = document.body; }}`);
        clickOn(Q, "[data-when]", k, "button");
        ok(run(Q, "document.activeElement === document.body"), JSON.stringify(k) + "：点小签前没让时刻控件失焦");
        if (k.add) has(el(Q, "view").innerHTML, `<option selected>12</option>`, "点 +3 小时后重画没跟上（发的是 12:55、显示还是 09:55）");
        if (k.wq === "now") has(el(Q, "view").innerHTML, `<option selected>${run(Q, "dtLocal(whenNow()).slice(11, 13)")}</option>`, "点「现在」后重画没跟上");
        if (k.wq === "clr") has(el(Q, "view").innerHTML, `class="wq clr on"`, "点「无期限」后重画没跟上");
      }
      ok(run(Q, "BL") === 3, "失焦次数：" + run(Q, "BL"));
    }
    // 改约定：已有的约定照旧；没约定的借用缺省仍是不约定
    run(O, `POP = null; borrowAct("bedit", "srv-b")`); ok(run(O, "POP.until") === run(O, `dtLocal(${until})`) && !run(O, "POP.wnow"), "改约定的缺省该是现在的约定");
    // 改了日期、时或分：空着的另外几段从现在补上；日期只填一半（badInput）算没填完
    run(O, `WB = (() => { const ps = [{value: "2026-12-20", validity: {}}, {value: ""}, {value: ""}], say = {dataset: {none: "不约定", empty: "不约定"}, innerHTML: ""};
      const box = {querySelectorAll: q => q === ".when-in" ? ps : [], querySelector: () => say, classList: {toggle(c, on) { box.bad = on; }}};
      ps.forEach(p => { p.closest = () => box; }); return {ps, say, box}; })(); POP = {k: "bor", id: "srv-d", until: "", wnow: true}; whenInput(WB.ps[0])`);
    ok(run(O, "POP.until") === "2026-12-20T" + run(O, "dtLocal(whenNow()).slice(11)") && run(O, "POP.wnow") === false, "选了日期没补时分：" + run(O, "POP.until"));
    has(run(O, "WB.say.innerHTML"), "到 <b>"); ok(!run(O, "WB.box.bad"), "补齐的不该标红");
    run(O, `WB.ps[0].value = ""; WB.ps[0].validity = {badInput: true}; whenInput(WB.ps[0])`);
    ok(run(O, "whenHalf(POP.until)"), "日期只填一半该算没填完：" + run(O, "POP.until")); has(run(O, "WB.say.innerHTML"), "没填完"); ok(run(O, "WB.box.bad"), "没填完的要标红");
    // 过去的：标红并拦下
    f = form(`dtLocal(${NOW - 600})`); has(f, `<span class="bad">${run(O, `tsNear(${NOW - 600})`)} 已经过去了`); clean(f, "过去的约定");
    has(f, `class="when bad"`, "过去的时刻：控件标红");
    // 点「借来用」时约定已过去：不发请求，也不另写一行红字（说明行就是提示）
    run(O, `FP = []; POP.ok = true; borrowAct("bgo", "srv-d")`);
    ok(run(O, "FP.length") === 0, "过去的约定还发了请求"); ok(!run(O, "POP.err"), "拦下时又写了一行红字：" + run(O, "POP.err"));
    ok(!run(O, 'borrowForm(srvById("srv-d"))').includes("rn-err"), "拦下后表单里多出 rn-err");
    // 没填完（缺日期，或日期框 badInput）：拦下，不当成「不约定」
    run(O, `FP = []; POP.until = "T15:25"; borrowAct("bgo", "srv-d")`); ok(run(O, "FP.length") === 0, "缺日期的约定发了出去");
    run(O, `FP = []; POP.until = ""; document.getElementById("fbuntil").validity = {badInput: true}; borrowAct("bgo", "srv-d")`);
    ok(run(O, "FP.length") === 0, "没填完的约定被当成不约定发了出去"); run(O, `document.getElementById("fbuntil").validity = {badInput: false}`);
    ok(run(O, 'whenSay("T15:25", "不约定：只按对方租期截止", {empty: "不约定"})').includes("没填完"), "没填完的说明");
    // 约定晚于对方租期截止：说明行写按租期截止
    const cut = OV.fleet.servers.find(s => s.id === "srv-b").lease_cut;
    f = run(O, `POP = {k: "bor", id: "srv-b", sel: new Set(), until: dtLocal(${until}), ok: true, light: true, ack: false}; borrowForm(srvById("srv-b"))`);
    has(f, `晚于 ${run(O, `tsNear(${cut})`)}（租期截止），按它截止`, "约定晚于租期截止");
    f = run(O, `POP.until = dtLocal(${cut - 3600}); borrowForm(srvById("srv-b"))`); ok(!f.includes("按它截止"), "早于租期截止的不该提");
    // 对方说好不用（#30）：勾选框要有约定时间，勾上的随请求发 away；说明句、抽屉的标签都换成说好不用
    f = run(O, `POP = {k: "bor", id: "srv-d", sel: new Set(), until: "", ok: true, light: true, away: true}; borrowForm(srvById("srv-d"))`);
    ok(/data-baway\s+disabled/.test(f), "不约定时说好不用该灰掉"); has(f, "说好不用要有个时限：先选约定时间");
    f = run(O, `POP.until = dtLocal(${until}); borrowForm(srvById("srv-d"))`); ok(/data-baway checked\s*>/.test(f), "有约定时说好不用该能勾"); has(f, "说好约定时间前不用：不给这人留余量");
    run(O, `FP = []; borrowAct("bgo", "srv-d")`); ok(run(O, "FP.length") === 1 && run(O, "FP[0].away") === true, "说好不用没发出去：" + JSON.stringify(run(O, "FP")));
    run(O, `FP = []; POP = {k: "bor", id: "srv-d", sel: new Set(), until: "", ok: true, light: true, away: true}; borrowAct("bgo", "srv-d")`);
    ok(run(O, "FP.length") === 1 && run(O, "FP[0].away") === false, "不约定时不该发 away");
    // 说明句：勾了说好不用就不再接“按近 7 天推荐、超出的部分不放”；勾选框与约定时间改了，说明句就地跟上（焦点在控件上时 render(false) 被跳过）
    f = run(O, `POP = {k: "bor", id: "srv-d", sel: new Set(), until: dtLocal(${until}), ok: true, light: true, away: true}; borrowSay(srvById("srv-d"), POP)`);
    has(f, "前不用：不给对方留余量"); ok(!f.includes("对方超出的部分不放新任务") && !f.includes("近 7 天"), "说好不用时说明句前后矛盾：" + f);
    run(O, `POP.away = false; borrowSync()`); has(run(O, `document.getElementById("bfsay").innerHTML`), "近 7 天", "取消勾后说明句没跟上");
    run(O, `POP = null; borrowAct("bedit", "srv-b")`); ok(run(O, "POP.away") === true, "改约定时说好不用该按现在的借用勾着");
    run(O, `POP = {k: "bor", id: "srv-d", sel: new Set(), until: dtLocal(${until}), ok: true, light: true, away: true}`);
    run(O, `POP.away = true; POP.until = ""; borrowSync()`);
    ok(run(O, `document.getElementById("bfaway").disabled && !document.getElementById("bfawayno").hidden`), "约定时间清空后说好不用该灰掉");
    const kw = run(O, `keepText({vram: 2, ram: 7.7, cpu: 1.7, hold: true, away: ${until}})`);
    has(kw, `对方说好 ${run(O, `tsNear(${until})`)} 前不用：不给对方留余量`); ok(!kw.includes("给对方留显存"), "说好不用时不该再写留多少");
    const bsa = run(O, `const k0 = D.hosts[1].borrow.keep; D.hosts[1].borrow.keep = {...k0, away: ${until}}; const r = borrowSec(D.fleet.servers.find(s => s.id === "srv-b")); D.hosts[1].borrow.keep = k0; r`);
    has(bsa, `说好不用</span><span>${run(O, `tsNear(${until})`)} 前不用，不给对方留余量`, "抽屉里说好不用的一行"); clean(bsa, "说好不用的借用抽屉");
    ok(run(O, 'whenT("") === null && !whenPast("") && whenPast("T15:25") && whenHalf("T15:25") && !whenHalf("") && !whenHalf(dtLocal(D.generated))'), "whenT / whenPast / whenHalf");
    // 改优先的到期也是同一个控件：缺省现在，停在现在拦下，无期限照常
    run(O, `POP = null; schedAct("f", "proj-b")`); ok(run(O, "POP.wnow") === true && run(O, "POP.until") === run(O, "dtLocal(whenNow())"), "优先的到期缺省该是现在");
    const sc = run(O, "schedCard()");
    has(sc, `id="schu" class="when-in when-d"`); has(sc, `id="schu-h"`); has(sc, ">无期限<"); has(sc, "请选一个将来的时刻"); clean(sc, "优先的到期");
    run(O, `SF = 0; fetch = () => { SF++; return new Promise(() => {}); }; schedAct("fgo", "proj-b")`); ok(run(O, "SF") === 0, "优先停在「现在」还发了请求");
    run(O, `whenTap({wq: "clr"}); schedAct("fgo", "proj-b")`); ok(run(O, "SF") === 1, "无期限的优先没发出去");
    has(run(O, 'POP = {k: "sf", id: "proj-b", until: ""}; schedCard()'), "无期限：用完点「撤销优先」");
    // 优先的到期：规则一句、小标签的悬停、临时指令表都经 tsNear（今天的只写时分）
    const sn = NOW + 120, sd = new Date(sn * 1000).toDateString() === new Date().toDateString();
    const sc2 = run(O, `POP = null; D.sched.projects[0].focus = {until: ${sn}}; schedCard()`);
    has(sc2, `（到 ${run(O, `tsNear(${sn})`)}）`, "规则一句"); has(tips(sc2), `到 ${run(O, `tsNear(${sn})`)}`, "优先小标签的悬停");
    const ot = run(O, `ovrTable([{kind: "focus", target: "proj-a", until: ${sn}, h: D.hosts[0]}], true)`); has(ot, `<td class="sm">${run(O, `tsNear(${sn})`)}</td>`, "临时指令表的到期");
    if (sd) for (const [s, w] of [[sc2, "规则一句"], [ot, "临时指令表"]]) ok(!s.includes(run(O, `ts(${sn})`)), w + "：今天的还写月-日");
    // 恶意字符串：对方名字进了表单
    const E = ovCtx(OVE, RRE);
    for (const s of run(E, "D.fleet.servers.map(s => s.id)")) clean(run(E, `POP = {k: "bor", id: ${JSON.stringify(s)}, sel: new Set(), until: dtLocal(${T}), ok: false, light: true}; borrowForm(srvById(${JSON.stringify(s)}))`), "恶意快照的借用表单 " + s);
  });
  t("overview", "保活看门狗：保活被拉起进主机告警，借用抽屉列出暂停着的与可能的看门狗", () => {
    has(run(O, "alertsOf(D.hosts[1]).map(a => a.msg)").join("\n"), "GPU 保活在任务运行中被拉起 1 次（1 小时内，最近");
    ok(!run(O, "alertsOf(D.hosts[0]).map(a => a.msg)").some(a => a.includes("保活")), "没被拉起的主机不该有保活告警");
    const bs = run(O, 'borrowSec(D.fleet.servers.find(s => s.id === "srv-b"))');
    has(bs, "暂停着（还卡时恢复）：PID 4242（bash keepalive_final_check.sh：提到保活程序，在循环里）"); has(bs, "找到、没动：PID 4300");
    clean(bs, "借用抽屉的看门狗");
  });

  t("overview", "保活停不下来（#102）：worker 要卡时停保活一直没停成，借来的主机给用户一条告警，写明原因与该找谁", () => {
    const al = run(O, "alertsOf(D.hosts[1])").filter(a => a.msg.includes("GPU 保活停不下来"));
    ok(al.length === 1 && al[0].to === "user", "停不了的保活该给用户一条告警");
    has(al[0].msg, "（ka.sh stop 退出码 1：另一个调用者正持着锁，");
    has(al[0].msg, "起 160 次），任务和它同卡分算力、少了它占的显存；请 OWNER 停掉它或查 ka.sh");
  });
  t("overview", "独立主机分类与域隔离（#114）：主机表与主机页显「独立」标签、不显集群共享盘条、外平台保留到期提醒并隐藏续租按钮、管理抽屉禁跨独立机搬登记", () => {
    const S = JSON.parse(JSON.stringify(OV));
    const ext = JSON.parse(JSON.stringify(OV.hosts[0]));
    Object.assign(ext, {
      id: "ext-1", label: "ext-1（外租机）", platform: null, platform_kind: "other", share: "private", standalone: true,
      lease_end: NOW + 5 * H, renew: null, auto_res: null, lend: null, borrow: null,
      caps: {...OV.hosts[0].caps, home: ["local", "ext-1"], disk_scan: "work", claim: false, lifetime: "leased", deadline: true, platform_ops: "remind", tenancy: "public", keepalive: "none", pool: null},
      tags: [{k: "lifetime", text: "外租限时", tip: "外平台租用，看板仅做租期提醒"}, {k: "disk", text: "本机盘", tip: "独立工作盘，不挂集群共享盘"}],
    });
    const ext2 = JSON.parse(JSON.stringify(ext));
    Object.assign(ext2, {id: "ext-2", label: "ext-2（自有机）", platform_kind: "none", lease_end: null,
      caps: {...ext.caps, home: ["local", "ext-2"], lifetime: "owned", deadline: false, platform_ops: "none"},
      tags: [{k: "disk", text: "本机盘", tip: "独立工作盘，不挂集群共享盘"}]});
    S.hosts.push(ext, ext2);
    S.regs.push(
      {host: "ext-1", label: "ext-1（外租机）", state: "active", returned: null, home: "~/.local/share/labmon/work/labmon", standalone: true, stale: false, t: NOW - 4,
        queues: [{root: "/home/u/work/projects/proj-a", jobs: "queues/q.txt", project: "proj-a", stop: "boundary", gpus: null, empty: false}]},
      {host: "ext-2", label: "ext-2（自有机）", state: "active", returned: null, home: "~/.local/share/labmon/work/labmon", standalone: true, stale: false, t: NOW - 4, queues: []},
    );
    const C = ovCtx(S, RR);
    const home = page(C, "#/");
    clean(home, "含独立主机的总览");
    has(home, "ext-1（外租机）");
    has(home, ">外租限时</span>");
    has(home, ">本机盘</span>");
    has(home, "请在外平台手动续租或提前迁移任务");
    const hp = page(C, "#/host/ext-1");
    clean(hp, "外平台独立主机页");
    has(hp, ">外租限时</span>");
    has(hp, ">本机盘</span>");
    ok(!hp.includes("预备续租"), "外平台独立主机不应显示预备续租按钮");
    // 两台独立主机即使 home 字符串相同，regTo 也不允许互搬登记，且 adoptSrc 返回 null
    ok(run(C, 'regTo(D.regs.find(x => x.host === "ext-1"), "proj-a").length') === 0, "独立主机不应列出可搬目标");
    ok(run(C, 'regTo(D.regs.find(x => x.host === "srv-a"), "proj-a").every(x => x.id !== "ext-1" && x.id !== "ext-2")'), "共享主机不应把独立主机列为可搬目标");
    ok(run(C, 'adoptSrc(D.hosts.find(x => x.id === "ext-2"))') === null, "独立主机不应触发跨机接上项目");
    const mg = page(C, "#/p/proj-a/manage");
    clean(mg, "含独立主机的项目管理抽屉");
    has(tips(mg), "独立主机不共享 worker 目录，不能把登记搬到别的主机");
  });
  t("overview", "独立主机本地工作盘、磁盘闸门、可回收目录与外部主机右侧抽屉（#114 P2）", () => {
    const S = JSON.parse(JSON.stringify(OV));
    const ext = JSON.parse(JSON.stringify(OV.hosts[0]));
    const wd = {
      host: "ext-4090", label: "ext-4090（外租）",
      root: "/home/u/.local/share/labmon/work", free: 8 * 2 ** 30, total: 500 * 2 ** 30, used: 492 * 2 ** 30, work_b: 120 * 2 ** 30,
      warn_gb: 20, stop_gb: 10, quota_gb: 200, low: true, quota_warn: false,
      disk_gate: {on: true, why: "本地盘可用空间不足：剩 8.0 GiB（低于停止线 10 GiB）", free_gb: 8.0, stop_gb: 10, recover_gb: 12},
      dirs: [
        {u: "projects/proj-a", name: "proj-a", p: "proj-a", b: 80 * 2 ** 30, d24: 4 * 2 ** 30, m: NOW - 3600},
        {u: "projects/old-exp", name: "old-exp", p: "old-exp", b: 30 * 2 ** 30, d24: 0, m: NOW - 20 * 86400},
        {u: "datasets", name: "datasets", p: null, b: 10 * 2 ** 30, d24: null, m: null},
      ],
      projects: {"proj-a": {b: 80 * 2 ** 30, d24: 4 * 2 ** 30, m: NOW - 3600}, "old-exp": {b: 30 * 2 ** 30, d24: 0, m: NOW - 20 * 86400}},
      common: {datasets: 10 * 2 ** 30},
      reclaimable: [{u: "projects/old-exp", path: "/home/u/.local/share/labmon/work/projects/old-exp", project: "old-exp", kind: "project", b: 30 * 2 ** 30, idle_days: 20, m: NOW - 20 * 86400}],
      pending: 0, t: NOW - 60,
    };
    Object.assign(ext, {
      id: "ext-4090", label: "ext-4090（外租）", platform: null, platform_kind: "other", share: "private", standalone: true,
      owner: ADMIN_ME.name, host_kind: "personal", shared_count: 0, lw: null, work_disk: wd, lease_end: NOW + 5 * 86400, renew: null, auto_res: null, lend: null, borrow: null,
      caps: {...OV.hosts[0].caps, home: ["local", "ext-4090"], disk_scan: "work", claim: false, lifetime: "leased", deadline: true, platform_ops: "remind", tenancy: "personal", keepalive: "none", pool: null},
      tags: [{k: "tenancy", text: "个人", tip: "个人私有主机"}, {k: "lifetime", text: "外租限时", tip: "外平台租用"}, {k: "disk", text: "本机盘", tip: "独立工作盘"}],
    });
    ext.status.disk_gate = wd.disk_gate;
    S.hosts.push(ext);
    const C = ovCtx(S, RR);
    const home = page(C, "#/");
    clean(home, "含本地工作盘与闸门的总览");
    has(home, "接入主机");
    has(home, "暂停接新");
    has(home, "本地盘可用空间不足");
    C.RTAB = "lw";
    const hp = page(C, "#/host/ext-4090");
    clean(hp, "独立主机本地工作盘与选项卡");
    has(hp, "本地工作盘");
    has(hp, "已暂停放新任务");
    has(hp, "绝不自动删除");
    has(hp, "可回收");
    ok(!hp.includes("labmon worker clean ext-4090"), "本地工作盘不应再展示 labmon worker clean 复制命令");
    has(hp, "预览清理缓存");
    has(hp, "编辑配置");
    ok(!hp.includes("续租会清空"), "独立主机资源卡与工作盘不应出现续租清空提示");
    // 打开接入主机抽屉（默认个人电脑 → Agent；切外部服务器 → SSH 零私钥上传）
    const drw = page(C, "#/ext/new");
    clean(drw, "接入主机右侧抽屉");
    has(drw, "接入主机");
    has(drw, "保存并生成 Agent 令牌");
    run(C, 'extSegAct("ai_group", "server")');
    const drwSrv = el(C, "drwp").innerHTML;
    has(drwSrv, "保存并生成公钥");
    has(drwSrv, "零私钥上传");
    // 旧路由 #/fleet/standalone 回退总览（独立主机已并入统一主机列表）；「我的账号（#/me）」使用统一我的算力表
    const stPage = page(C, "#/fleet/standalone");
    clean(stPage, "旧独立主机路由回退总览");
    has(stPage, "ext-4090（外租）");
    const me = page(C, "#/me");
    clean(me, "我的账号收口");
    ok(!me.includes("我的外部主机"), "#/me 收口后不应再包含我的外部主机区块");
    // 恶意字符串转义检查
    const SE = JSON.parse(JSON.stringify(S));
    SE.hosts.find(x => x.id === "ext-4090").work_disk.root = "/work/" + BAD;
    SE.hosts.find(x => x.id === "ext-4090").work_disk.disk_gate.why = "原因" + BAD;
    SE.hosts.find(x => x.id === "ext-4090").status.disk_gate.why = "原因" + BAD;
    const CE = ovCtx(SE, RR);
    CE.RTAB = "lw";
    clean(page(CE, "#/host/ext-4090"), "恶意 work_disk 转义");
    // 项目页 storageChip 独立主机分支
    const PS = JSON.parse(JSON.stringify(PJ));
    PS.storage = {...(PS.storage || {}), standalone: {"srv-a": {root: "/home/u/work", b: 12 * 2 ** 30, d24: 2 ** 30, free: 8 * 2 ** 30, total: 500 * 2 ** 30, warn_gb: 20, stop_gb: 10, low: true, disk_gate: wd.disk_gate, reclaimable: wd.reclaimable}}};
    const PC = mkCtx(pgSrc, PS, {filename: "page.js"});
    const ph = run(PC, "resourcesCard()");
    clean(ph, "项目页独立主机 storageChip");
    has(ph, "本地工作盘");
    has(ph, "闸门");
  });

  t("overview", "WSL2 外部占卡暂停放行、共享模式、不报异常与抽屉 9p 路径提醒（#114 P3）", () => {
    const S = JSON.parse(JSON.stringify(OV));
    const wsl = JSON.parse(JSON.stringify(OV.hosts[0]));
    Object.assign(wsl, {
      id: "wsl-4090", label: "WSL2-4090", platform: null, platform_kind: "none", share: "private", standalone: true,
      owner: "amy", lw: null, work_disk: null, lease_end: null, renew: null, auto_res: null, lend: null, borrow: null,
    });
    wsl.status = {
      ...wsl.status,
      running: [], external: [], gpu_procs: [],
      kafight: null, throttle: null, keepalive: {}, disk_gate: null, gate: null,
      info: {
        ...wsl.status.info,
        wsl: true,
        gpus: [{i: 0, uuid: "GPU-wsl-0", name: "RTX 4090", used: 6400, total: 24576, util: 35,
                unacct_mb: 6400, unacct_busy: true, unacct_why: "外部未归因显存 6.2 GiB（≥ 1.5 GiB）"}],
      },
      room: {gpus: {"GPU-wsl-0": 18176}, unacct: ["GPU-wsl-0"], ram: 48.0, cpu: 12.0, cpu_cap: 16},
      waiting: [{project: "proj-a", name: "wsl_s1", root: "/home/u/work/projects/proj-a", queue: "jobs.txt",
                 since: NOW - 120, why: "外部（如宿主机）占卡暂停放行（GPU 0 约 6.2 GiB，本环境不可见其进程，释放后自动恢复）",
                 pos: {n: 1, puse: 1.0, focus: false, ratio: 1.0}}],
    };
    S.hosts.push(wsl);
    const C = ovCtx(S, RR);
    // 外部占卡暂停属于正常让路，绝不进 alertsOf 告警
    ok(run(C, 'alertsOf(D.hosts.find(h => h.id === "wsl-4090"))').length === 0, "外部占卡暂停不应触发 alertsOf 告警");
    const home = page(C, "#/");
    clean(home, "WSL2 外部占卡总览");
    has(home, "外部占卡");
    has(home, "外部（如宿主机）占卡暂停放行");
    const hp = page(C, "#/host/wsl-4090");
    clean(hp, "WSL2 外部占卡主机页");
    has(hp, "外部占卡暂停放行");
    has(tips(hp), "默认整卡暂停放新任务且不杀已跑任务，释放后自动恢复");
    // allow_shared_gpu 开启时：不在 room.unacct，显示可放与“外部占 X.X GiB”，不写暂停放行
    const S2 = JSON.parse(JSON.stringify(S));
    S2.hosts.find(x => x.id === "wsl-4090").status.room.unacct = [];
    const hpShared = page(ovCtx(S2, RR), "#/host/wsl-4090");
    clean(hpShared, "WSL2 共享模式主机页");
    has(hpShared, "外部占 6.3 GiB");
    ok(!hpShared.includes("外部占卡暂停放行"), "共享模式不应显示暂停放行徽章");
    // 外部主机抽屉：allow_shared_gpu、allow_outside_root 开关与 /mnt/[a-z]/ 9p 性能风险提示
    const drw = page(C, "#/ext/new");
    clean(drw, "外部主机抽屉含 allow_shared_gpu 与 allow_outside_root");
    has(drw, 'data-extf="allow_shared_gpu"');
    has(drw, 'data-extf="allow_outside_root"');
    has(drw, "runs/");
    ok(!drw.includes("9p 挂载"), "默认 ext4 路径不应显示 9p 警告");
    run(C, 'ME = {admin: true, name: "boss", write: true, ops: true}; EXT.form.allow_outside_root = true; EXT.form.host_mode = "public"; EXT.form.owner = ""; render(false)');
    const drwAor = el(C, "drwp").innerHTML;
    clean(drwAor, "外部主机抽屉开启 allow_outside_root 且公共主机提示");
    has(drwAor, 'data-extadv open');
    has(drwAor, "当前为多人共享/公共主机，非机主成员始终受目录围栏约束");
    // 私有主机开启 allow_outside_root 后被管理员通过可视化芯片勾选共享成员或切到公共固定机：自动复位 allow_outside_root 为 false
    run(C, 'EXT.form.host_mode = "personal"; EXT.form.owner = "amy"; EXT.form.users = []; EXT.form.allow_outside_root = true; render(false)');
    ok(!el(C, "drwp").innerHTML.includes("当前为多人共享/公共主机"), "私有个人主机不应显示多人共享提醒");
    run(C, 'userPickerToggle("users", "bob", "multi")');
    ok(run(C, "EXT.form.allow_outside_root") === false, "管理员把私有主机改为多人共享时应自动复位 allow_outside_root");
    run(C, 'EXT.form.host_mode = "personal"; EXT.form.owner = "amy"; EXT.form.users = []; EXT.form.allow_outside_root = true; extSegAct("host_mode", "public")');
    ok(run(C, "EXT.form.allow_outside_root") === false, "管理员切到公共固定机时应自动复位 allow_outside_root");
    run(C, 'ME = null; render(false)');
    run(C, 'EXT.form.data_root = "/mnt/c/labmon/work"; render(false)');
    const drwMnt = el(C, "drwp").innerHTML;
    clean(drwMnt, "抽屉 /mnt/c 提醒");
    has(drwMnt, "9p 挂载");
    run(C, 'EXT.form.data_root = "/mnt/data/labmon"; render(false)');
    ok(!el(C, "drwp").innerHTML.includes("9p 挂载"), "/mnt/data 不是 Windows 盘符挂载，不应误报");
    // 恶意字符串在 unacct_why 里必须转义
    const SE = JSON.parse(JSON.stringify(S));
    SE.hosts.find(x => x.id === "wsl-4090").status.info.gpus[0].unacct_why = "占卡" + BAD;
    const CE = ovCtx(SE, RR);
    clean(page(CE, "#/"), "WSL2 恶意 unacct_why 总览");
    clean(page(CE, "#/host/wsl-4090"), "WSL2 恶意 unacct_why 主机页");
    // 项目页 resourcesCard：展示外部占卡徽标与悬停说明
    const PS = JSON.parse(JSON.stringify(PJ));
    PS.hosts[0].gpus[0].unacct_mb = 6400;
    PS.hosts[0].gpus[0].unacct_paused = true;
    const ph = run(mkCtx(pgSrc, PS, {filename: "page.js"}), "resourcesCard()");
    clean(ph, "项目页外部占卡 resourcesCard");
    has(ph, "外部占卡");
    has(tips(ph), "外部（如宿主机）占卡暂停放行");
  });
  t("overview", "macOS Apple Silicon MPS 逻辑卡、统一内存与桌面留核渲染（#114 P4）", () => {
    const S = JSON.parse(JSON.stringify(OV));
    const mac = JSON.parse(JSON.stringify(OV.hosts[0]));
    Object.assign(mac, {
      id: "mac-m4", label: "MacBook-M4", platform: null, platform_kind: "none", share: "private", standalone: true,
      owner: "amy", lw: null, work_disk: null, lease_end: null, renew: null, auto_res: null, lend: null, borrow: null,
    });
    mac.status = {
      ...mac.status,
      running: [], external: [], gpu_procs: [],
      kafight: null, throttle: null, keepalive: {}, disk_gate: null, gate: null,
      info: {
        os: "darwin", nproc: 10, cpu_quota: 8.0, cpu_quota_src: "macos_default", cpu_used: 1.8, started: NOW - 86400,
        mem: {limit: 16.0, used: 10.2, anon: 9.4, src: "vm_stat"},
        gpus: [{i: 0, uuid: "mps-0", name: "Apple M4 (MPS)", backend: "mps", total: 10649.6, used: 3891.2, free: 6758.4, util: null}],
        disk: [{path: "/Users/u/work", free: 180.0, total: 460.0, kind: "local"}],
      },
      room: {gpus: {"mps-0": 6758.4}, unacct: [], ram: 6.6, cpu: 8.0, cpu_cap: 8},
      waiting: [],
    };
    S.hosts.push(mac);
    const C = ovCtx(S, RR);
    ok(run(C, 'alertsOf(D.hosts.find(h => h.id === "mac-m4"))').length === 0, "Apple Silicon MPS 主机不应触发 alertsOf 误报");
    const home = page(C, "#/");
    clean(home, "macOS MPS 总览");
    has(home, "MacBook-M4");
    has(home, "MPS");
    const hp = page(C, "#/host/mac-m4");
    clean(hp, "macOS MPS 主机页");
    has(hp, "显存（MPS）");
    has(hp, "MPS 不采集实时利用率");
    has(hp, "内存（macOS）");
    has(tips(hp), "默认留 2 核给桌面");
    // 恶意芯片名必须转义
    const SE = JSON.parse(JSON.stringify(S));
    SE.hosts.find(x => x.id === "mac-m4").status.info.gpus[0].name = "Apple M4 " + BAD;
    clean(page(ovCtx(SE, RR), "#/"), "macOS MPS 恶意芯片名总览");
    clean(page(ovCtx(SE, RR), "#/host/mac-m4"), "macOS MPS 恶意芯片名主机页");
    // 项目页 resourcesCard：MPS 卡显示芯片名 chip，不出现 "—°C · — W"
    const PS = JSON.parse(JSON.stringify(PJ));
    PS.hosts = [PS.hosts[0]];
    PS.hosts[0].gpus = [{index: 0, name: "Apple M4 (MPS)", backend: "mps", util: null, mem_used: 3891.2, mem_total: 10649.6, temp: null, power: null, power_limit: null}];
    PS.hosts[0].gpu_procs = [];
    const ph = run(mkCtx(pgSrc, PS, {filename: "page.js"}), "resourcesCard()");
    clean(ph, "项目页 macOS MPS resourcesCard");
    has(ph, "MPS 显存");
    has(ph, "Apple M4 (MPS)");
    ok(!ph.includes("°C · "), "MPS 卡不应渲染温功耗 chip");
    // 恶意芯片名在项目页 chip 里也必须转义
    PS.hosts[0].gpus[0].name = "Apple M4 " + BAD;
    clean(run(mkCtx(pgSrc, PS, {filename: "page.js"}), "resourcesCard()"), "项目页 MPS 恶意芯片名转义");
  });

  t("overview", "出站 HTTPS Agent 主机徽章、免 SSH 接入抽屉与资源上限（#402）", () => {
    const S = JSON.parse(JSON.stringify(OV));
    const ag = JSON.parse(JSON.stringify(OV.hosts[0]));
    Object.assign(ag, {
      id: "lab-win-01", label: "实验室固定机-1", transport: "agent",
      platform: null, platform_kind: "none", share: "private", standalone: true,
      owner: null, lw: null, work_disk: null, lease_end: null, renew: null, auto_res: null, lend: null, borrow: null,
      caps: {...OV.hosts[0].caps, link: "agent", home: ["local", "lab-win-01"], disk_scan: "work", claim: false, lifetime: "owned", deadline: false, platform_ops: "none", tenancy: "public", keepalive: "none", pool: null},
      tags: [{k: "disk", text: "本机盘", tip: "独立工作盘"}, {k: "link", text: "仅出站", tip: "出站 Agent（免开入站 SSH）"}],
    });
    S.hosts.push(ag);
    const C = ovCtx(S, RR);
    const home = page(C, "#/");
    clean(home, "Agent 主机总览页");
    has(home, "实验室固定机-1");
    // 总览紧凑模式只保留最多 1 个主类标识，完整能力胶囊（含「仅出站」）在卡片模式与主机页展示（#833）
    has(home, ">本机盘</span>", "总览紧凑行应保留最多 1 个主类标识");
    const agCard = run(C, 'hostCard(D.hosts.find(x => x.id === "lab-win-01"), {mode: "hosts"})');
    clean(agCard, "Agent 主机卡片");
    has(agCard, ">仅出站</span>", "Agent 主机在卡片模式下应经 hostTags 显示统一「仅出站」标签");
    has(tips(agCard), "出站 Agent（免开入站 SSH）");
    // 外部主机抽屉切到出站 Agent 模式：隐藏 SSH 输入、展示公共机授权用户、资源上限（防卡顿）与令牌引导
    const drw = page(C, "#/ext/new");
    clean(drw, "外部主机新增抽屉");
    has(drw, 'data-extseg="transport" data-val="agent"');
    has(drw, "资源上限（防卡顿）");
    has(drw, 'data-extf="mem_quota_gb"');
    has(drw, 'data-extf="vram_quota_gb"');
    run(C, 'EXT.form.transport = "agent"; EXT.agentTok = "lma_demo_token_once"; EXT.agentGuide = {install_cmd: "export LABMON_AGENT_TOKEN=... && python3 labmon_agent.py install", win_install_cmd: "$env:LABMON_AGENT_TOKEN=\'...\'\\npython \\"$HOME\\\\.local\\\\share\\\\labmon\\\\labmon_agent.py\\" install --url \'https://b\' --host \'win-pc\'"}; render(false)');
    const agDrw = el(C, "drwp").innerHTML;
    clean(agDrw, "出站 Agent 模式抽屉");
    has(agDrw, "保存并生成 Agent 令牌");
    has(agDrw, "出站 HTTPS Agent 令牌（免入站 SSH）");
    has(agDrw, "lma_demo_token_once");
    has(agDrw, "复制常驻安装命令");
    has(agDrw, "复制 Windows 安装命令");
    has(agDrw, "$env:LABMON_AGENT_TOKEN=");
    has(agDrw, "授权使用成员（可选）", "管理员配置公共固定 Agent 机应显示可视化成员芯片选择器");
    has(agDrw, 'data-upick-box="users"');
    ok(!agDrw.includes('data-extf="users"') && !agDrw.includes('data-extf="owner"'), "彻底移除手输 owner/users 文本框");
    ok(!agDrw.includes('data-extf="ssh"'), "Agent 模式不应再显示 SSH 地址输入框");
    // 普通用户切到 Agent 模式：同样复用可视化选人芯片（共享给其他成员），无手输文本框
    const U = ovCtx(S, RR);
    run(U, 'ME = {name: "alice", role: "user", role_name: "普通用户", admin: false, ops: false, write: true, account: true, entry: "public", entry_name: "公网入口", scopes: ["read", "project"], own: ["proj-a"], hosts: []};');
    page(U, "#/ext/new");
    run(U, 'EXT.form.transport = "agent"; render(false)');
    const uDrw = el(U, "drwp").innerHTML;
    clean(uDrw, "普通用户出站 Agent 抽屉");
    has(uDrw, "共享给其他成员（可选）");
    has(uDrw, 'data-upick-box="users"');
    ok(!uDrw.includes('data-extf="users"') && !uDrw.includes('data-extf="owner"'), "普通用户抽屉不应出现手输 owner/users 文本框");
    has(uDrw, "个人主机，最多 3 台；可在下方选择共享给指定成员");
    // 恶意命令字符串转义
    run(C, 'EXT.agentTok = "lma_" + ' + JSON.stringify(BAD) + '; EXT.agentGuide = {install_cmd: "cmd " + ' + JSON.stringify(BAD) + ', win_install_cmd: "ps " + ' + JSON.stringify(BAD) + '}; render(false)');
    clean(el(C, "drwp").innerHTML, "Agent 抽屉恶意令牌与命令转义");
  });
  t("overview", "主机页 worker 未运行时内网管理员显示「启动 worker」按钮与权限边界（#445）", () => {
    const S = JSON.parse(JSON.stringify(OV));
    const h0 = S.hosts[0];
    // 1. worker_up=true 时不显示「启动 worker」按钮
    const C0 = ovCtx(S, RR);
    run(C0, 'ME = {name: "boss", role: "admin", role_name: "管理员", admin: true, ops: true, write: true, account: true, entry: "lan", entry_name: "内网入口", scopes: ["read", "project", "deploy", "admin"], own: [], hosts: []};');
    const upHtml = page(C0, `#/host/${h0.id}`);
    clean(upHtml, "worker 运行中主机页");
    ok(!upHtml.includes('data-wstart='), "worker 运行中不应显示启动 worker 按钮");

    // 2. worker_up=false 且无 status（重启后尚未拉起）：内网管理员可见可点
    const S1 = JSON.parse(JSON.stringify(OV));
    S1.hosts[0].worker_up = false;
    S1.hosts[0].status = null;
    S1.hosts[0].error = null;
    S1.hosts[0].lan_off = false;
    const C1 = ovCtx(S1, RR);
    run(C1, 'ME = {name: "boss", role: "admin", role_name: "管理员", admin: true, ops: true, write: true, account: true, entry: "lan", entry_name: "内网入口", scopes: ["read", "project", "deploy", "admin"], own: [], hosts: []};');
    const downHtml = page(C1, `#/host/${h0.id}`);
    clean(downHtml, "worker 未运行主机页（内网管理员）");
    has(downHtml, `data-wstart="${h0.id}"`, "内网管理员在 worker 未运行时应看到启动 worker 按钮");
    has(downHtml, ">启动 worker</button>");
    ok(!downHtml.includes(`data-wstart="${h0.id}" disabled`), "主机在线时启动 worker 按钮应可点击");

    // 3. 主机离线时按钮存在但置灰禁用，防止误点
    run(C1, 'D.hosts[0].error = "Agent 心跳超时";');
    const offHtml = page(C1, `#/host/${h0.id}`);
    clean(offHtml, "主机离线时启动 worker 按钮");
    has(offHtml, `data-wstart="${h0.id}" disabled`, "主机离线时启动 worker 按钮应禁用");

    // 4. 公网入口管理员与普通用户对非本人外部主机均不显示（对齐后端 POST /api/worker/start 双路径鉴权）
    run(C1, 'D.hosts[0].error = null; ME.entry = "public"; ME.entry_name = "公网入口";');
    ok(!page(C1, `#/host/${h0.id}`).includes('data-wstart='), "公网入口管理员不应显示启动 worker 按钮");
    run(C1, 'ME = {name: "alice", role: "user", role_name: "普通用户", admin: false, ops: false, write: true, account: true, entry: "lan", entry_name: "内网入口", scopes: ["read", "project"], own: ["proj-a"], hosts: []};');
    ok(!page(C1, `#/host/${h0.id}`).includes('data-wstart='), "普通用户对集群主机不应显示启动 worker 按钮");

    // 5. #483：普通用户对本人名下未启动的独立外部主机（内网与公网入口）应显示「启动 worker」按钮；他人私有机与公共固定机严格隐藏
    const S2 = JSON.parse(JSON.stringify(S1));
    S2.hosts[0].standalone = true;
    S2.hosts[0].owner = "alice";
    S2.hosts[0].error = null;
    S2.hosts[0].lan_off = false;
    const C2 = ovCtx(S2, RR);
    run(C2, 'ME = {name: "alice", role: "user", role_name: "普通用户", admin: false, ops: false, write: true, account: true, entry: "public", entry_name: "公网入口", scopes: ["read", "project"], own: ["proj-a"], hosts: [D.hosts[0].id]};');
    const ownExtHtml = page(C2, `#/host/${h0.id}`);
    clean(ownExtHtml, "#483 普通用户本人外部主机页（公网）");
    has(ownExtHtml, `data-wstart="${h0.id}"`, "普通用户公网入口对本人未启动外部主机应显示启动 worker 按钮");
    run(C2, 'D.hosts[0].owner = "bob";');
    ok(!page(C2, `#/host/${h0.id}`).includes('data-wstart='), "普通用户对他人私有外部主机绝不能显示启动 worker 按钮");
    run(C2, 'D.hosts[0].owner = null;');
    ok(!page(C2, `#/host/${h0.id}`).includes('data-wstart='), "普通用户对公共固定机绝不能显示启动 worker 按钮");
  });

  t("overview", "普通用户共享主机脱敏渲染与他人占用展示（#442）", () => {
    const U = mkCtx(ctx.ovSrc, OVU, {hash: "#/", filename: "overview.js", me: USER_ME});
    U.RR = RR; U.RTAB = "done";
    run(U, `recs = q => ({rows: RR, gen: D.generated, more: true});
      ST.get = (k, d) => k === "cardOpen" ? {"rec:home": 1, "rec:host": 1} : k === "recTab" ? {home: RTAB, host: RTAB} : d;`);
    const homeH = page(U, "#/");
    clean(homeH, "普通用户脱敏总览页");
    has(homeH, "他人占用", "普通用户总览页应展示他人匿名占用占位");
    const tlHome = el(U, "tlbox").innerHTML;
    clean(tlHome, "普通用户脱敏总览时间线");
    has(el(U, "tllegend").innerHTML, "他人占用", "时间线图例应展示他人占用");
    // 主机页：GPU/内存/CPU 分段条、任务表、记录卡均脱敏且不出现他人任务名或 PID undefined
    const hostH = page(U, "#/host/srv-a");
    clean(hostH, "普通用户脱敏主机页");
    has(hostH, "他人占用", "主机页资源条与任务表应展示他人占用");
    ok(!hostH.includes("PID undefined"), "脱敏外部进程不应出现 PID undefined");
    ok(!hostH.includes("beta_eval"), "主机页不应泄露他人任务名 beta_eval");
    ok(!hostH.includes("beta_train"), "主机页不应泄露他人任务名 beta_train");
    ok(!hostH.includes("beta_wait"), "主机页不应泄露他人等待任务名 beta_wait");
    // 匿名他人任务行不可展开（无 data-job 属性）
    const anonRows = (hostH.match(/<tr[^>]*><td><span class="nw"><span class="dot" style="background:var\(--faint\)"><\/span> <span class="mut">他人占用<\/span><\/span><\/td>/g) || []);
    ok(anonRows.length >= 1, "主机页运行表应含他人占用行");
    for (const row of anonRows) ok(!row.includes("data-job="), "匿名他人任务行不应有展开详情 data-job：" + row);
    // 展开记录卡各选项卡：done / ovr / queues / log 均不含他人项目/日志泄露
    for (const tab of ["done", "ovr", "queues", "log"]) {
      U.RTAB = tab;
      run(U, "render(false)");
      const h = el(U, "view").innerHTML;
      clean(h, "普通用户主机页记录卡 " + tab);
      ok(!h.includes("beta_eval") && !h.includes("beta_train"), `记录卡 ${tab} 不应泄露他人任务名`);
    }
  });

  ta("overview", "#481 PR2 独立主机四态徽章、可视化带头像选人 UI、被共享管理员零管理权与撤回共享确认框", async () => {
    const S = JSON.parse(JSON.stringify(OV));
    const baseH = JSON.parse(JSON.stringify(OV.hosts[0]));
    const pubH = {...baseH, id: "pub-fix", label: "公共机", standalone: true, transport: "agent", platform_kind: "none",
      owner: null, host_kind: "public", shared_count: 0, worker_up: true,
      caps: {...baseH.caps, link: "agent", home: ["local", "pub-fix"], disk_scan: "work", claim: false, lifetime: "owned", deadline: false, platform_ops: "none", tenancy: "public", keepalive: "none", pool: null},
      tags: [{k: "disk", text: "本机盘", tip: "独立工作盘"}, {k: "link", text: "仅出站", tip: "出站 Agent"}]};
    const privH = {...baseH, id: "bob-priv", label: "Bob私有", standalone: true, transport: "agent", platform_kind: "none",
      owner: "bob", host_kind: "personal", shared_count: 0, worker_up: true,
      caps: {...baseH.caps, link: "agent", home: ["local", "bob-priv"], disk_scan: "work", claim: false, lifetime: "owned", deadline: false, platform_ops: "none", tenancy: "personal", keepalive: "none", pool: null},
      tags: [{k: "tenancy", text: "个人", tip: "个人私有主机"}, {k: "disk", text: "本机盘", tip: "独立工作盘"}, {k: "link", text: "仅出站", tip: "出站 Agent"}]};
    const shH = {...baseH, id: "bob-sh", label: "Bob共享", standalone: true, transport: "agent", platform_kind: "none",
      owner: "bob", host_kind: "owner_shared", shared_count: 2, worker_up: true,
      caps: {...baseH.caps, link: "agent", home: ["local", "bob-sh"], disk_scan: "work", claim: false, lifetime: "owned", deadline: false, platform_ops: "none", tenancy: "owner_shared", keepalive: "none", pool: null},
      tags: [{k: "tenancy", text: "个人·共享", tip: "个人共享主机"}, {k: "disk", text: "本机盘", tip: "独立工作盘"}, {k: "link", text: "仅出站", tip: "出站 Agent"}]};
    // 机主优先排位解释（rankTip owner_prio）
    shH.status = {
      ...shH.status,
      waiting: [
        {project: "proj-a", name: "own_w1", since: NOW - 60, why: "显存不够", pos: {n: 1, puse: 8.0, owner_prio: true, focus: false, ratio: 8.0}},
        {project: "proj-b", name: "guest_w1", since: NOW - 300, why: "显存不够", pos: {n: 2, puse: 0.2, focus: false, ratio: 0.2}},
      ],
    };
    S.hosts = [pubH, privH, shH];
    S.avatars = {users: {alice: "v1"}, people: {}};
    const cands = [
      {name: "alice", person: "爱丽丝", avatar_v: "v1"},
      {name: "bob", person: "鲍勃", avatar_v: null},
      {name: "boss", person: "管理员", avatar_v: null},
      {name: "carol", person: "卡罗尔", avatar_v: null},
    ];
    const reqLog = [];
    const mkFetch = (apiHosts) => async (u, o = {}) => {
      const m = o.method || "GET";
      const body = o.body ? JSON.parse(o.body) : null;
      reqLog.push([m, u, body]);
      if (u === "api/hosts/external/candidates") return {ok: true, status: 200, json: async () => ({candidates: cands})};
      if (u === "api/hosts") return {ok: true, status: 200, json: async () => ({hosts: apiHosts})};
      if (u.startsWith("api/hosts/external/") && m === "PATCH") {
        const usersOut = ["bob", ...(body?.users || [])];
        return {ok: true, status: 200, json: async () => ({
          host: {id: "bob-sh", label: "Bob共享", transport: "agent", owner: "bob", users: usersOut, host_kind: usersOut.length > 1 ? "owner_shared" : "personal", shared_count: usersOut.length - 1},
          msg: body?.force_stop_revoked ? "已撤回 alice 的共享并向 1 个在跑任务发送受控终止请求" : "已撤回 alice 的共享（温和收尾）",
        })};
      }
      if (u.startsWith("api/hosts/external/bob-sh/token")) return {ok: true, status: 200, json: async () => ({token_info: {prefix: "lma_test"}, agent_guide: {}})};
      if (u.startsWith("collect") || u.startsWith("overview.json")) return {ok: true, status: 200, json: async () => structuredClone(S)};
      return {ok: true, status: 200, json: async () => ({ok: true})};
    };

    // 1. 机主（bob）视角：看到「实验室公共机」「个人私有」「已共享 2 人」，并看到快捷「共享给…」入口
    const bobMe = {...USER_ME, name: "bob", write: true, hosts: ["pub-fix", "bob-priv", "bob-sh"]};
    const bobApiHosts = [
      {id: "pub-fix", standalone: true, transport: "agent", owner: null, host_kind: "public", shared_count: 0},
      {id: "bob-priv", standalone: true, transport: "agent", owner: "bob", host_kind: "personal", shared_count: 0, users: ["bob"]},
      {id: "bob-sh", standalone: true, transport: "agent", owner: "bob", host_kind: "owner_shared", shared_count: 2, users: ["bob", "alice", "boss"],
       user_activity: {alice: {running: 1, queued: 1, queues: 1}, boss: {running: 0, queued: 2, queues: 1}}},
    ];
    const B = mkCtx(ctx.ovSrc, S, {hash: "#/", filename: "overview.js", me: bobMe, fetch: mkFetch(bobApiHosts)});
    B.RR = RR;
    const bobHome = page(B, "#/");
    clean(bobHome, "#481 机主总览统一标签");
    has(bobHome, ">本机盘</span>");
    has(bobHome, ">个人</span>");
    has(bobHome, ">个人·共享</span>");
    // rankTip 解释机主非抢占优先
    const rTip1 = run(B, '(() => { const h = D.hosts[2], ws = h.status.waiting.map(w => ({...w, h})); return rankTip(ws[0], ws); })()');
    const rTip2 = run(B, '(() => { const h = D.hosts[2], ws = h.status.waiting.map(w => ({...w, h})); return rankTip(ws[1], ws); })()');
    has(rTip1, "机主优先：个人共享机上有空资源时机主本人项目非抢占优先放行");
    has(rTip2, "属于本机机主，个人共享机有空资源时机主优先放行");

    // 2. 被共享管理员（boss）视角：总览主机墙看到统一标签，且对他人共享机 bob-sh 绝无编辑/共享/启停按钮
    const bossMe = {...ADMIN_ME, name: "boss", scopes: ["read", "project", "admin", "deploy"]};
    const SAdm = JSON.parse(JSON.stringify(S));
    SAdm.hosts = [pubH, shH];
    const A = mkCtx(ctx.ovSrc, SAdm, {hash: "#/", filename: "overview.js", me: bossMe, fetch: mkFetch([
      {id: "pub-fix", standalone: true, transport: "agent", owner: null, host_kind: "public", shared_count: 0, users: ["alice"]},
      {id: "bob-sh", standalone: true, transport: "agent", owner: "bob", host_kind: "owner_shared", shared_count: 2},
    ])});
    A.RR = RR;
    page(A, "#/hosts");
    await new Promise(r => setTimeout(r, 10));
    const admStand = el(A, "view").innerHTML;
    clean(admStand, "#481 被共享管理员主机页");
    has(admStand, ">本机盘</span>");
    has(admStand, ">个人·共享</span>");
    has(admStand, 'data-drw="#/ext/pub-fix"', "管理员可编辑实验室公共机");
    ok(!admStand.includes('data-drw="#/ext/bob-sh"') && !admStand.includes('data-drw="#/ext/share/bob-sh"'), "被共享管理员对他人共享机绝不能显示编辑或共享按钮");
    ok(!admStand.includes('data-swk="open-stop" data-id="bob-sh"'), "被共享管理员对他人共享机绝不能显示停止 worker 按钮");
    // 管理员新增外部机抽屉：展示公共/私有二选一分段开关 + 带头像选人芯片，彻底无手输文本框
    page(A, "#/ext/new");
    await new Promise(r => setTimeout(r, 10));
    const admNew = el(A, "drwp").innerHTML;
    clean(admNew, "#481 管理员新增外部机抽屉");
    has(admNew, 'data-extseg="host_mode" data-val="public"');
    has(admNew, 'data-extseg="host_mode" data-val="personal"');
    has(admNew, "实验室公共固定机");
    has(admNew, "个人私有主机");
    has(admNew, 'data-upick="users"');
    has(admNew, "api/avatar/alice?v=v1", "已设自定义头像的候选人芯片应渲染头像图片");
    ok(!admNew.includes('data-extf="owner"') && !admNew.includes('data-extf="users"'), "彻底删除手输 owner/users 文本框");
    // 切到个人私有主机模式：出现单选机主芯片选择器，多选共享芯片自动排除所选机主
    run(A, 'extSegAct("host_mode", "personal")');
    const admPers = el(A, "drwp").innerHTML;
    has(admPers, 'data-upick="owner"');
    ok(!admPers.includes('data-upick="users" data-upick-mode="multi" data-u="boss"'), "个人私有模式下共享芯片应排除当前机主 boss");

    // 3. 机主（bob）打开快捷共享抽屉 #/ext/share/bob-sh：自动排除 bob 自己，取消勾选有在跑任务的 alice 弹出撤回确认框并支持可选强停
    reqLog.length = 0;
    page(B, "#/ext/share/bob-sh");
    await new Promise(r => setTimeout(r, 10));
    const shDrw = el(B, "drwp").innerHTML;
    clean(shDrw, "#481 快捷共享抽屉");
    has(shDrw, "共享主机 · bob-sh");
    has(shDrw, 'data-upick="users" data-upick-mode="multi" data-u="alice"');
    has(shDrw, 'data-upick="users" data-upick-mode="multi" data-u="boss"');
    ok(!shDrw.includes('data-upick="users" data-upick-mode="multi" data-u="bob"'), "机主自身不应出现在共享多选芯片中");
    // 取消勾选 alice（在跑 1 个，待跑 1 个）并点保存 → 弹出撤回确认框（含强停勾选框），暂不发 PATCH
    run(B, 'userPickerToggle("users", "alice", "multi"); extAct("save")');
    const revHtml = el(B, "drwp").innerHTML;
    clean(revHtml, "#481 撤回共享确认框（有在跑）");
    has(revHtml, "确认撤回 alice 的共享授权？");
    has(revHtml, 'data-extf="forceStopRevoked"', "被撤回者有在跑任务时应展示强停勾选框");
    ok(!reqLog.some(([m]) => m === "PATCH"), "未确认前不应发出 PATCH 请求");
    // 勾选强停并确认保存 → 发出 PATCH 并携带 force_stop_revoked: true
    run(B, 'extInput({dataset: {extf: "forceStopRevoked"}, type: "checkbox", checked: true}, "change")');
    await run(B, 'extAct("save-confirm")');
    const patchCall = reqLog.find(([m, u]) => m === "PATCH" && u === "api/hosts/external/bob-sh");
    ok(!!patchCall, "确认撤回后应发送 PATCH api/hosts/external/bob-sh");
    ok(patchCall[2]?.force_stop_revoked === true, "勾选强停后应传 force_stop_revoked: true");
    ok(JSON.stringify(patchCall[2]?.users) === '["boss"]', "保留未撤回的 boss：" + JSON.stringify(patchCall[2]?.users));
    // 仅撤回只有待跑队列没有在跑任务的 boss → 弹出确认框但不展示强停勾选框
    reqLog.length = 0;
    run(B, 'userPickerToggle("users", "boss", "multi"); extAct("save")');
    const revQueueOnly = el(B, "drwp").innerHTML;
    has(revQueueOnly, "确认撤回 boss 的共享授权？");
    ok(!revQueueOnly.includes('data-extf="forceStopRevoked"'), "被撤回者无在跑任务时不应显示强停勾选框");
    await run(B, 'extAct("save-confirm")');
    const patchCall2 = reqLog.find(([m, u]) => m === "PATCH" && u === "api/hosts/external/bob-sh");
    ok(!!patchCall2 && !patchCall2[2]?.force_stop_revoked, "温和收尾确认不应传 force_stop_revoked");

    // 4. Codex 审查回归（P2）：候选账号接口返回 503 时必须停止自动重发（不因 render(false) 死循环），仅点击「重试」时再发
    let failCandHits = 0;
    const failFetch = async url => {
      if (url === "api/hosts/external/candidates") {
        failCandHits++;
        return {ok: false, status: 503, json: async () => ({error: "服务暂时不可用"})};
      }
      return {ok: true, status: 200, json: async () => ({hosts: []})};
    };
    const F = mkCtx(ctx.ovSrc, SAdm, {hash: "#/ext/new", filename: "overview.js", me: bossMe, fetch: failFetch});
    F.RR = RR;
    page(F, "#/ext/new");
    await new Promise(r => setTimeout(r, 30));
    ok(failCandHits === 1, "候选账号接口 503 失败后不应在渲染中循环重试，实际请求次数：" + failCandHits);
    has(el(F, "drwp").innerHTML, "加载成员列表失败");
    has(el(F, "drwp").innerHTML, 'data-upick-act="reload"');
    // 手动点击重试按钮才再次请求
    await run(F, 'userPickerAct("reload", "users")');
    await new Promise(r => setTimeout(r, 15));
    ok(failCandHits === 2, "用户点击重试按钮应触发第 2 次请求，实际：" + failCandHits);
  });

  ta("overview", "#780 统一主机抽屉交互、可点击面包屑、抽屉功能补强与 Colab 选项卡主次重构", async () => {
    const S = JSON.parse(JSON.stringify(OV));
    const extHost = JSON.parse(JSON.stringify(OV.hosts[0]));
    Object.assign(extHost, {
      id: "ext-m3", label: "MacBook M3", standalone: true, transport: "agent", host_kind: "personal", owner: "admin",
      worker_up: true, error: null, platform: null, platform_kind: "none", lw: null, lease_end: null, borrow: null,
      series: null, series_omitted: true,
      caps: {...OV.hosts[0].caps, source: "standalone", link: "agent", home: ["local", "ext-m3"], disk_scan: "work", claim: false, lifetime: "owned", deadline: false, platform_ops: "none", tenancy: "personal", keepalive: "none", pool: null},
      work_disk: {root: "/Users/admin/work", total: 500 * 1024 ** 3, free: 180 * 1024 ** 3, work_b: 40 * 1024 ** 3, warn_gb: 20, stop_gb: 10, dirs: [{u: "proj-a/runs", b: 20 * 1024 ** 3, p: "proj-a"}], reclaimable: [{u: "old-run", b: 5 * 1024 ** 3}]},
    });
    const colabHost = {
      id: "colab-a100-780", label: "Colab A100", ephemeral: true, kind: "colab", spec: "A100", accel: "A100", cu_rate: 11.77,
      instance_id: "inst-780", project: "proj-a", started_at: S.generated - 1800, worker_up: true, error: null,
      caps: {source: "ephemeral", link: "push", ops: ["stop"], runner: "external", home: ["ephemeral", "colab-a100-780"], disk_scan: "none", claim: false, lifetime: "ttl", deadline: true, billing: "hourly", platform_ops: "none", tenancy: "ephemeral", keepalive: "none", pool: null},
      status: {t: S.generated - 5, info: {gpus: [{i: 0, uuid: "GPU-A100", name: "NVIDIA A100", used: 12288, total: 40960, util: 88}], nproc: 12, cpu_quota: 12, cpu_used: 4.2, mem: {used: 18, limit: 83}}, running: [{name: "finetune-780", project: "proj-a", t0: S.generated - 600, gpus: ["GPU-A100"], use: {vram: 12288, cores: 4.0}}], external: [], waiting: []},
    };
    S.hosts.push(extHost, colabHost);
    let serHits = 0;
    const mkFx = (drive) => async u => {
      if (u === "api/host/ext-m3/series.json") {
        serHits++;
        return {ok: true, status: 200, headers: {get: () => null}, json: async () => ({series: [
          {t: S.generated - 3600, mem: 12, anon: 8, lim: 32, cpu: 2.5, gpu: [[4096, 16384, 0, 50]]},
          {t: S.generated - 60, mem: 14, anon: 9, lim: 32, cpu: 3.1, gpu: [[6144, 16384, 0, 72]]},
        ]})};
      }
      if (u === "api/hosts") return {ok: true, status: 200, headers: {get: () => null}, json: async () => ({hosts: [{id: "ext-m3", standalone: true, users: ["alice"]}]})};
      if (u === "api/me") return {ok: true, status: 200, headers: {get: () => null}, json: async () => ({...ADMIN_ME, colab: {balance: 92, rate: 11.77, active: 1, expire_at: "2026-12-31", drive}})};
      if (u.startsWith("api/ephemeral/usage")) return {ok: true, status: 200, headers: {get: () => null}, json: async () => ({days: 7, total_gpu_hours: 3.2, total_cu: 37.6, unrated_hours: 0, jobs_done: 2, jobs_failed: 0, jobs_running: 1, total_hours: 3.2, daily: [{date: "2026-12-06", label: "12-06", gpu_hours: 3.2, cu: 37.6, unrated_hours: 0, jobs: 2}], specs: [{spec: "A100", hours: 3.2, gpu_hours: 3.2, cu: 37.6, unrated_hours: 0, jobs_done: 2, jobs_failed: 0, jobs_running: 1, online: 1, projects: []}]})};
      if (u.startsWith("fleet/")) return {ok: true, status: 200, headers: {get: () => null}, json: async () => ({series: []})};
      return {ok: true, status: 200, headers: {get: () => null}, json: async () => structuredClone(S)};
    };
    const lowDrive = {total_gb: 100, used_gb: 25, free_gb: 75, trash_gb: 0, at: S.generated - 60};
    const highDrive = {total_gb: 100, used_gb: 91, free_gb: 9, trash_gb: 1.5, at: S.generated - 60};
    const timers = [];
    const C = mkCtx(ctx.ovSrc, S, {hash: "#/hosts", filename: "overview.js", me: {...ADMIN_ME, colab: {balance: 92, rate: 11.77, active: 1, expire_at: "2026-12-31", drive: lowDrive}}, fetch: mkFx(lowDrive)});
    C.RR = RR;
    C.setTimeout = fn => { timers.push(fn); return timers.length; };
    const flushTimers = async () => { while (timers.length) timers.shift()(); await new Promise(r => setTimeout(r, 0)); await new Promise(r => setTimeout(r, 0)); };

    // 1. 全部 / 独立 / Colab / 侧边栏统一点击开主机抽屉，无冗余「详情」或「主机页」按钮
    const hAll = page(C, "#/hosts");
    has(hAll, 'data-go="#/host-drw/srv-a"');
    has(hAll, 'data-go="#/host-drw/ext-m3"');
    has(hAll, 'data-go="#/host-drw/colab-a100-780"');
    ok(!hAll.includes(">详情</button>"), "全部主机卡不应保留冗余「详情」按钮");
    ok(!hAll.includes(">主机页</a>"), "全部主机卡不应保留冗余「主机页」按钮");
    const hCus = page(C, "#/hosts/custom");
    has(hCus, 'data-go="#/host-drw/ext-m3"');
    ok(!hCus.includes(">详情</button>"), "独立主机卡不应保留冗余「详情」按钮");
    has(el(C, "side").innerHTML, 'href="#/host-drw/ext-m3" data-drw="#/host-drw/ext-m3"', "侧栏主机应统一打开抽屉");

    // 2. 顶栏可点击面包屑（宽屏 + 375px 窄屏均可用，删除静态 .crumb 与首页「调度 /」）
    page(C, "#/");
    const topHome = el(C, "top").innerHTML;
    ok(!topHome.includes('class="crumb"') && !topHome.includes("调度 /"), "总览顶栏不应残留静态「调度 /」面包屑");
    page(C, "#/hosts/custom");
    page(C, "#/host/ext-m3");
    const topExt = el(C, "top").innerHTML;
    has(topExt, 'class="bcrumbs"', "独立主机完整页应渲染可点击面包屑导航");
    has(topExt, 'href="#/hosts"', "面包屑应包含返回全部主机的链接");
    has(topExt, 'href="#/hosts/custom"', "从独立主机选项卡进入时面包屑应包含返回独立主机的链接");
    ok(!topExt.includes('class="crumb"'), "不得残留不可点击的静态 .crumb");
    page(C, "#/p/proj-a");
    has(el(C, "top").innerHTML, 'href="#/"', "项目页顶栏面包屑应可点击返回总览");
    ok(!ctx.ovHtml.includes(".dsk, .crumb { display: none; }"), "窄屏 CSS 不得再隐藏可点击返回面包屑");
    has(ctx.ovHtml, ".crumb-lnk.crumb-last", "窄屏 CSS 应保留最近一级可点击返回按钮");

    // 3. hostDrawer 功能增强：告警、续租/借用/平台互跳 DSTACK、dNav + stepDrw、非 SCM 曲线懒加载重绘、折叠 recCard
    page(C, "#/hosts");
    run(C, 'nav("#/host-drw/srv-a")');
    const drwA = el(C, "drwp").innerHTML;
    clean(drwA, "#780 srv-a 抽屉");
    has(drwA, 'data-dnav="-1"', "主机抽屉应带上一台/下一台切换按钮");
    has(drwA, 'data-drw="#/hosts/scm/srv/srv-a"', "SCM 主机抽屉应提供压栈跳转平台与运维抽屉的按钮");
    has(drwA, 'data-fold="rec:host-drw"', "主机抽屉底部应复用默认折叠的 recCard 记录区");
    has(drwA, "平台与运维");
    ok(!/运行\s+\d+\s*·\s*运行\s+\d+/.test(drwA), "主机抽屉状态行不得重复拼接「运行 N · 运行 N」");
    // 从 hostDrawer 跳 srvDrawer 并借 DSTACK 返回
    run(C, 'nav("#/hosts/scm/srv/srv-a")');
    const srvA = el(C, "drwp").innerHTML;
    has(srvA, 'data-dback', "从主机抽屉进入平台抽屉应显示返回按钮");
    has(srvA, 'data-drw="#/host-drw/srv-a"', "平台抽屉 worker 节应支持压栈回主机抽屉");
    run(C, '(() => { const h = DSTACK.pop(); nav(h, false, {back: true}); })()');
    ok(run(C, 'DKEY === "host:srv-a"'), "点返回按钮应回到 host:srv-a 抽屉");
    // stepDrw(1) 应按 hostOrder 切到下一台主机而不是误落 peopleOrder
    run(C, "stepDrw(1)");
    ok(run(C, 'DKEY === "host:srv-b"'), "主机抽屉 stepDrw(1) 应切换到下一台主机 srv-b，实际：" + run(C, "DKEY"));
    has(el(C, "drwp").innerHTML, "借用与平台", "借用机抽屉应提供「借用与平台」跳转");
    // 非 SCM 独立机抽屉按需拉取 series.json 并触发重绘 + 展开折叠记录区
    timers.length = 0; serHits = 0; run(C, 'delete HSER["ext-m3"];');
    run(C, 'nav("#/host-drw/ext-m3")');
    await flushTimers();
    ok(serHits === 1, "打开无 SCM 的独立机抽屉应按需请求 1 次 series.json，实际：" + serHits);
    const drwExt = el(C, "drwp").innerHTML;
    has(drwExt, 'data-range="6"', "独立机抽屉应支持 6 小时 / 24 小时曲线切换");
    has(drwExt, 'class="spark"', "拉取 series.json 完成后应自动重绘迷你曲线");
    has(drwExt, "1 处可回收", "独立机抽屉盘行应展示可回收目录提示");
    // 借普通用户验证脱敏：无 worker 日志、无平台跳转、无公共机 users
    const SU = JSON.parse(JSON.stringify(S));
    SU.fleet = null;
    SU.hosts = [extHost];
    const U = mkCtx(ctx.ovSrc, SU, {hash: "#/hosts", filename: "overview.js", me: {name: "alice", role: "user", account: true, admin: false, write: true, hosts: ["ext-m3"], scopes: ["read", "project"]}});
    U.RR = RR;
    run(U, 'nav("#/host-drw/ext-m3")');
    const drwU = el(U, "drwp").innerHTML;
    ok(!drwU.includes("worker 日志"), "普通用户在主机抽屉折叠记录里不得看到 worker 日志");
    ok(!drwU.includes("平台与运维"), "无 SCM 权限的普通用户不应看到平台与运维按钮");
    run(C, "closeDrw()");

    // 4. Colab 选项卡主次重构：在线实例 -> 双列（额度与订阅 + 近期使用情况）-> Google Drive 底部默认折叠（高水位/回收站告警自动展开）
    page(C, "#/hosts/colab");
    await new Promise(r => setTimeout(r, 20));
    const colabLow = el(C, "view").innerHTML;
    clean(colabLow, "#780 Colab 选项卡（低水位 Drive）");
    has(colabLow, 'class="colab-main-grid"', "Colab 页应使用 PC 宽屏双列网格容器");
    ok(!colabLow.includes(">主机页</a>"), "Colab 卡片不应再渲染冗余「主机页」按钮");
    const iInst = colabLow.indexOf("colab-inst-card");
    const iGrid = colabLow.indexOf("colab-main-grid");
    const iDrive = colabLow.indexOf("colab-drive-fold");
    ok(iInst > 0 && iGrid > iInst && iDrive > iGrid, `Colab 区块主次顺序应为 在线实例(${iInst}) < 额度与趋势网格(${iGrid}) < Google Drive(${iDrive})`);
    const driveTagLow = (colabLow.match(/<details[^>]*colab-drive-fold[^>]*>/) || [""])[0];
    ok(driveTagLow && !driveTagLow.includes(" open"), "低水位且无回收站告警时 Google Drive 应默认折叠");
    // 高水位/回收站告警时 Google Drive 自动展开
    const CH = mkCtx(ctx.ovSrc, S, {hash: "#/hosts/colab", filename: "overview.js", me: {...ADMIN_ME, colab: {balance: 92, rate: 11.77, active: 1, expire_at: "2026-12-31", drive: highDrive}}, fetch: mkFx(highDrive)});
    CH.RR = RR;
    page(CH, "#/hosts/colab");
    await new Promise(r => setTimeout(r, 20));
    const driveTagHigh = (el(CH, "view").innerHTML.match(/<details[^>]*colab-drive-fold[^>]*>/) || [""])[0];
    ok(driveTagHigh && driveTagHigh.includes(" open"), "高水位或回收站告警时 Google Drive 应自动展开");
    // 0 台在线 Colab 时渲染统一空态 hosts-empty
    const S0 = JSON.parse(JSON.stringify(S));
    S0.hosts = S0.hosts.filter(h => !h.ephemeral);
    const C0 = mkCtx(ctx.ovSrc, S0, {hash: "#/hosts/colab", filename: "overview.js", me: {...ADMIN_ME, colab: {balance: 92, drive: lowDrive}}, fetch: mkFx(lowDrive)});
    C0.RR = RR;
    page(C0, "#/hosts/colab");
    has(el(C0, "view").innerHTML, 'class="hosts-empty"', "0 台在线 Colab 实例应使用统一空态组件");
  });
};
