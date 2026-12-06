// 页面脚本行为检查的公共上下文与断言工具，供 tests/pages/checks/*.js 共用。
"use strict";
const fs = require("fs"), path = require("path"), vm = require("vm");
const {mkCtx, run, fire, freezeClock, leak, ADMIN_ME} = require("../dom.js");

const BAD = "<i id=x>&\"'<!--<script>alert(1)</script>";
const BADESC = "&lt;i id=x&gt;&amp;&quot;&#39;&lt;!--&lt;script&gt;alert(1)&lt;/script&gt;";
const ROUTES = [
  "#/", "#/hosts", "#/hosts/scm", "#/hosts/custom", "#/hosts/colab", "#/pool", "#/disk", "#/people", "#/host/srv-a", "#/host/srv-b", "#/host/没有的主机", "#/log", "#/log?host=srv-a&cat=op&q=x",
  "#/hosts/scm/srv/srv-a", "#/hosts/scm/srv/srv-b", "#/hosts/scm/srv/srv-d", "#/hosts/scm/srv/srv-e", "#/hosts/scm/srv/srv-g", "#/hosts/scm/srv/gone",
  "#/people/OWNER", "#/people/ME", "#/people/NEWBIE", "#/people/GONE", "#/people/+", "#/hosts/scm/new/pool-public", "#/hosts/scm/auto", "#/hosts/scm/auto",
  "#/hosts/scm/srv/srv-h", "#/hosts/scm/renew", "#/hosts/scm/renew/srv-d", "#/p/proj-a", "#/p/proj-a/manage", "#/p/proj-b/manage", "#/p/没有的项目/manage", "#/archived", "#/project/new", "#/ext/new",
];
const TABS = ["done", "events", "ovr", "queues", "deps", "lw", "log"];

function createHarness(W, groupFilter = null) {
  const rd = f => fs.readFileSync(path.join(W, f), "utf8");
  const J = f => JSON.parse(rd(f));
  const wantGroup = g => !groupFilter || groupFilter.has(g);

  const R = [];
  const ok = (c, m) => { if (!c) throw new Error(m || "断言不成立"); };
  function t(g, n, fn) {
    if (!wantGroup(g)) return;
    try { fn(); R.push({g, n, ok: true}); }
    catch (e) { R.push({g, n, ok: false, d: String(e && e.stack || e).split("\n").slice(0, 4).join(" | ").slice(0, 700)}); }
  }
  const PEND = [];          // 异步的用例（要等页面里的 await 走完）：结果在全部跑完后一起打出
  function ta(g, n, fn) {
    if (!wantGroup(g)) return;
    PEND.push(Promise.resolve().then(fn).then(() => R.push({g, n, ok: true}),
      e => R.push({g, n, ok: false, d: String(e && e.stack || e).split("\n").slice(0, 4).join(" | ").slice(0, 700)})));
  }

  const raw = html => /<i id=x>|<script>|<!--/.test(html);                 // 没转义的恶意字符串
  const text = html => html.replace(/<[^>]*>/g, " ");
  const tips = html => [...html.matchAll(/data-tip="([^"]*)"/g)].map(m => m[1]).join("\n");
  const clean = (html, what) => { ok(!raw(html), what + "：恶意字符串没转义"); const l = leak(html); ok(!l, what + "：文字里有 " + JSON.stringify(l)); };
  const has = (html, s, what) => ok(html.includes(s), `${what || ""}缺 ${JSON.stringify(s)}`);
  const clone = x => JSON.parse(JSON.stringify(x));

  const ovSrc = rd("overview.js"), pgSrc = rd("page.js"), ovHtml = rd("overview.html"), pgHtml = rd("page.html");
  const lgSrc = rd("login.js"), lgHtml = rd("login.html");
  const OV = J("overview.json"), OVE = J("overview_evil.json"), OVS = J("overview_sparse.json");
  const PJ = J("project.json"), PJE = J("project_evil.json"), PJS = J("project_sparse.json");
  const RR = J("records.json"), RRE = J("records_evil.json"), EVN = J("events.json"), EVE = J("events_evil.json");
  const OVU = J("overview_user.json"), OVUM = J("overview_user_member.json"), OVUP = J("overview_user_pool.json");
  const NOW = OV.generated, H = 3600;
  freezeClock(NOW * 1000);          // “现在”就是快照的 generated（dom.js 的 freezeClock），之后建的上下文都用它

  // 记录卡与记录页不经 fetch：recs 直接给出构造的记录；记录卡展开、选项卡由 RTAB 指定
  function ovCtx(snap, rows, hash = "#/") {
    const O = mkCtx(ovSrc, snap, {hash, filename: "overview.js"});
    O.RR = rows; O.RTAB = "done";
    run(O, `recs = q => ({rows: RR, gen: D.generated, more: true});
      ST.get = (k, d) => k === "cardOpen" ? {"rec:home": 1, "rec:host": 1} : k === "recTab" ? {home: RTAB, host: RTAB} : d;`);
    return O;
  }
  function pjCtx(snap, ev) {
    const C = mkCtx(pgSrc, snap, {filename: "page.js"});
    C.EV0 = ev;
    run(C, "EV = EV0; render();");
    return C;
  }
  const el = (C, id) => C.document.getElementById(id);
  const app = C => el(C, "app").innerHTML;
  const side = C => el(C, "side").innerHTML;
  // 焦点停在能打字的控件里（Safari 点按钮、勾选框不挪焦点，#129、#131）：BL 记失焦次数，extra 给它别的字段
  const focusText = (C, extra = "") => run(C, `BL = 0; document.activeElement = {type: "text", ${extra} closest(s) { return /input/.test(s) ? this : null; }, blur() { BL++; document.activeElement = document.body; }}`);
  // 点一下：假元素的 closest 只认 sel 这一个选择器（返回自己），经页面在 document 上登记的点击处理分发（捕获的在先，dom.js 的 fire）
  function clickOn(C, sel, dataset = {}, type = "submit") {
    const b = {dataset, type, disabled: false, tagName: "BUTTON", closest: q => q === sel ? b : null};
    fire(C, "click", b);
    return b;
  }
  function page(O, hash) {                 // 按路由整页渲染（顶栏 + 正文 + 抽屉）
    O.location.hash = hash;
    const key = hash.startsWith("#/log") ? (hash.split("?")[1] || "") : null;
    if (key != null) { O.LKEY = key; run(O, "LOG = {key: new URLSearchParams(LKEY).toString(), rows: RR, cats: {op: 3, link: 4}, gen: D.generated, more: true}"); }
    run(O, "render(true)");
    return [el(O, "top").innerHTML, el(O, "view").innerHTML, run(O, 'DKEY ? document.getElementById("drwp").innerHTML : ""')].join("\n");
  }
  const drw = (C, hash) => { page(C, hash); return run(C, 'DKEY ? document.getElementById("drwp").innerHTML : ""'); };

  const defs = (src, name) => src.split("\n").filter(l => new RegExp(`^(?:(?:async )?function ${name}\\b|const ${name} =)`).test(l));
  const once = name => {
    const a = defs(ovSrc, name), b = defs(pgSrc, name);
    ok(a.length === 1 && b.length === 1 && a[0] === b[0], `${name} 应只在 common.js 定义一次：ov=${a.length} pg=${b.length}`);
  };

  const USER_ME = {
    ...ADMIN_ME, name: "amy", role: "user", role_name: "普通用户", scopes: ["read"], admin: false, ops: false, write: false, token_scopes: ["read"],
    sessions: [
      {id: "s1", t: NOW - 86400, seen: NOW - 60, until: NOW + 29 * 86400, entry: "lan", entry_name: "内网入口", ua: "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit Safari/605", this: true},
      {id: "s2", t: NOW - 3 * 86400, seen: NOW - 7200, until: NOW + 27 * 86400, entry: "public", entry_name: "公网入口", ua: BAD},
    ],
    tokens: [{id: "t1", name: BAD, scopes: ["read"], t: NOW - 86400, seen: null, until: null, client_commit: "a".repeat(40), client_seen: NOW - 60, client_status: "below_minimum"}],
  };
  const PUB_ME = {...ADMIN_ME, ops: false, entry: "public", entry_name: "公网入口"};
  const OWNER_ME = {
    ...USER_ME, scopes: ["read", "project"], write: true, token_scopes: ["read", "project"],
    own: ["proj-a", "proj-old"], hosts: ["srv-a"], commit: "a1b2c3d0000", push: {set: true, kind: "bark", target: "Bark · abc…xyz"},
  };
  const USERS = {
    people: ["ME", "OWNER", "PERSON3"], admins: 1, roles: {admin: "管理员", user: "普通用户"}, scope_info: ADMIN_ME.scope_info,
    users: [
      {name: "boss", fleet_person: "ME", role: "admin", t: NOW - 9 * 86400, by: "本机命令行", pw: true, setup: null, lock: null, seen: NOW - 30, sessions: [USER_ME.sessions[0]], tokens: []},
      {name: "amy", fleet_person: "OWNER", role: "user", t: NOW - 86400, by: "boss", pw: false, setup: NOW + 3600, lock: null, seen: null, sessions: [], tokens: []},
      {name: "bob", fleet_person: "PERSON3", role: "user", t: NOW - 86400, by: BAD, pw: true, setup: null, lock: NOW + 600, seen: NOW - 86400, sessions: [], tokens: [{...USER_ME.tokens[0]}]},
    ],
  };
  function accCtx(snap, me, hash = "#/", extra = {}) {
    const O = mkCtx(ovSrc, snap, {hash, filename: "overview.js", me, ...extra});
    O.RR = RR;
    run(O, "recs = q => ({rows: RR, gen: D.generated, more: true})");
    return O;
  }

  let sharedO = null;
  let sharedP = null;
  const ctx = {
    fs, path, vm, W, rd, J, R, PEND, ok, t, ta,
    BAD, BADESC, raw, text, tips, clean, has, clone,
    ovSrc, pgSrc, ovHtml, pgHtml, lgSrc, lgHtml,
    OV, OVE, OVS, PJ, PJE, PJS, RR, RRE, EVN, EVE, OVU, OVUM, OVUP,
    NOW, H, ROUTES, TABS,
    mkCtx, run, fire, freezeClock, leak, ADMIN_ME,
    ovCtx, pjCtx, el, app, side, drw, focusText, clickOn, page, defs, once,
    USER_ME, PUB_ME, OWNER_ME, USERS, accCtx,
    get O() {
      if (!sharedO) sharedO = ovCtx(OV, RR);
      return sharedO;
    },
    set O(v) { sharedO = v; },
    get P() {
      if (!sharedP) sharedP = pjCtx(PJ, EVN);
      return sharedP;
    },
    set P(v) { sharedP = v; },
    finish() {
      return Promise.all(PEND).then(() => R);
    },
  };
  return ctx;
}

module.exports = {createHarness};
