/* ---------- 账号（#160）：「我的账号」#/me（登录了都有）、组内服务器的人员抽屉（管理员）。
   数据现取 /api/me、/api/users（不进快照，进页时取一次，动了以后重取）；口令只在表单里，令牌原文与设置码只显示这一次（关掉、离开这页就没了） ---------- */
const ACC = {me: null, users: null, at: {}, load: {}, loadError: {}, busy: false, msg: null, err: null, show: null, view: null, visit: 0, sess: null, av: null, cliOs: null, tokOpen: false, guideHost: {},
             colabSubEdit: false, colabSubDraft: null, colabUsage: null, colabUsageDays: 7, colabUsageLoad: false, colabUsageErr: null, colabUsageAt: null, colabUsageReq: 0};
// show：刚拿到、只显示这一次的 {page, k: "tok" | "code", where, name, v, until}；msg、err：{k: 显示在哪, m}
const accAv = (n, cls = "", verHint = null) => { const av = avatarInner(n, "", "user", verHint); return `<span class="uav${cls}${av.has ? " has-av" : ""}" aria-hidden="true">${av.html}</span>`; };
function uaName(ua) {                                  // 会话的浏览器写成「Safari · macOS」，全文在悬停里
  const s = ua || "", b = /Edg\//.test(s) ? "Edge" : /Firefox\//.test(s) ? "Firefox" : /Chrome\//.test(s) ? "Chrome" : /Safari\//.test(s) ? "Safari" : s ? "其他客户端" : "浏览器";
  const o = /iPhone/.test(s) ? "iPhone" : /iPad/.test(s) ? "iPad" : /Android/.test(s) ? "Android" : /Mac OS X|Macintosh/.test(s) ? "macOS" : /Windows/.test(s) ? "Windows" : /Linux/.test(s) ? "Linux" : "";
  return o ? `${b} · ${o}` : b;
}
const accLine = k => (ACC.msg?.k === k ? `<div class="rn-state">${esc(ACC.msg.m)}</div>` : "") + (ACC.err?.k === k ? `<div class="rn-err">${esc(ACC.err.m)}</div>` : "");
function accLeave(r) {
  const directory = r.kind === "people" || r.drw?.k === "person";
  const colabView = r.drw?.k === "colab" || (r.kind === "hosts" && r.tab === "colab");
  const view = directory || r.kind === "me" || colabView ? location.hash : null;
  if (ACC.view === view) return;
  ACC.view = view; ACC.visit++;
  ACC.show = ACC.msg = ACC.err = ACC.sess = ACC.av = null;
  if (POP?.k.startsWith("acc-")) popClose();
  if (!directory) { delete ACC.at.users; ACC.guideHost = {}; }
  if (r.kind !== "me" && !colabView) {
    delete ACC.at.me;
    ACC.tokOpen = false;
    ACC.colabSubEdit = false;
    ACC.colabSubDraft = null;
    ACC.colabUsageAt = null;
    ACC.colabUsageErr = null;
  }
}
const ACC_LAN = "账号管理只在内网入口：从内网打开看板再管理账号";
const accLan = () => ME?.entry === "lan";
// 账号列表读不了的那句：公网入口的提示不标红、不给重试
const accErr = (e, retry = true) => !e ? "" : e === ACC_LAN ? `<p class="sm mut">${esc(e)}</p>`
  : `<p class="rn-err">${esc(e)}${retry ? ' <button class="lnk" data-acc="reload">重试</button>' : ""}</p>`;
async function accLoad(k) {                            // k：me、users
  if (ACC.load[k]) return;
  ACC.at[k] = Date.now();
  if (k === "users" && !accLan()) { ACC.users = null; ACC.loadError.users = ACC_LAN; return; }   // 公网入口没有 /api/users（#17）：不发请求，直接说
  ACC.load[k] = true;
  try {
    const r = await api(k === "me" ? "api/me" : "api/users", {cache: "no-store"}, {retry: true}), j = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(j.error || "HTTP " + r.status);
    ACC[k] = j;
    if (k === "me") {
      ME = j;                            // 角色变了（被撤了管理员）：侧栏、按钮跟着变
      if (j.colab && (colabHasData(j.colab) || D.my_colab)) D.my_colab = j.colab;
    }
    ACC.loadError[k] = null;
  } catch (e) { ACC[k] = null; ACC.loadError[k] = "读不了：" + (e.message || e); }
  ACC.load[k] = false;
  render(false);
}
async function accPost(path, body, k, reload, after) {
  document.activeElement?.blur?.();                    // 回车提交时焦点还在输入框里：不失焦的话 render 一直被 editing 挡住
  const popup = POP, visit = ACC.visit;
  ACC.busy = true; ACC.err = ACC.msg = null; render(false);
  let ok = false;
  try {
    const r = await postJSON("api/" + path, body), j = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(j.error || "HTTP " + r.status);
    ok = true;
    if (visit === ACC.visit && (!popup || POP === popup)) {
      if (popup) { FFOCUS = popup.trigger || FFOCUS; popClose(); }
      ACC.msg = {k, m: j.msg || "好了"};
      clearTimeout(ACC.mt); ACC.mt = setTimeout(() => { ACC.msg = null; render(false); }, 60000);
      after?.(j);
    }
  } catch (e) { if (visit === ACC.visit && (!popup || POP === popup)) ACC.err = {k: popup ? "pop" : k, m: e.message || String(e)}; }
  ACC.busy = false;
  render(false);
  if (ok) { accLoad(reload); if (reload !== "me" && body?.name === ME?.name) accLoad("me"); }
}
const AV_SIZE = 160, AV_MAX_FILE = 10 * 1024 * 1024, AV_MAX_OUT = 120 * 1024;
function syncMyPush(p) {
  if (!p || typeof p !== "object") return;
  if (ME) ME = {...ME, push: p};
  if (ACC.me) ACC.me = {...ACC.me, push: p};
}
function syncMyAvatar(v) {
  const val = v || null;
  if (ME) ME = {...ME, avatar_v: val};
  if (ACC.me) ACC.me = {...ACC.me, avatar_v: val};
  const users = {...(D.avatars?.users || {})}, people = {...(D.avatars?.people || {})};
  if (ME?.name) { if (val) users[ME.name] = val; else delete users[ME.name]; }
  if (ME?.fleet_person) { if (val) people[ME.fleet_person] = [ME.name, val]; else delete people[ME.fleet_person]; }
  D.avatars = Object.keys(users).length || Object.keys(people).length ? {users, people} : null;
}
function avatarPickFile(file) {
  if (!file) return;
  ACC.err = ACC.msg = null;
  const name = String(file.name || "").toLowerCase(), type = String(file.type || "").toLowerCase();
  if (type === "image/svg+xml" || name.endsWith(".svg") || name.endsWith(".svgz") || (type && !type.startsWith("image/"))) {
    ACC.av = null; ACC.err = {k: "av", m: "仅支持 PNG、JPEG、WebP 等静态图片，不支持 SVG 或非图片文件"}; return render(false);
  }
  if (file.size > AV_MAX_FILE) {
    ACC.av = null; ACC.err = {k: "av", m: "所选图片超过 10 MiB，请换一张小一点的图片"}; return render(false);
  }
  const visit = ACC.visit, reader = new FileReader();
  reader.onerror = () => {
    if (visit !== ACC.visit) return;
    ACC.av = null; ACC.err = {k: "av", m: "读取图片文件失败，请重试"}; render(false);
  };
  reader.onload = () => {
    const img = new Image();
    img.onerror = () => {
      if (visit !== ACC.visit) return;
      ACC.av = null; ACC.err = {k: "av", m: "无法解析该图片，请换一张 PNG、JPEG 或 WebP 图片"}; render(false);
    };
    img.onload = () => {
      if (visit !== ACC.visit) return;
      const w = img.naturalWidth || 0, h = img.naturalHeight || 0;
      if (!w || !h) { ACC.av = null; ACC.err = {k: "av", m: "图片尺寸无效"}; return render(false); }
      const s = Math.min(w, h), sx = Math.floor((w - s) / 2), sy = Math.floor((h - s) / 2);
      const cv = document.createElement("canvas");
      cv.width = AV_SIZE; cv.height = AV_SIZE;
      const ctx = cv.getContext("2d");
      if (!ctx) { ACC.av = null; ACC.err = {k: "av", m: "当前浏览器不支持画布裁剪"}; return render(false); }
      ctx.imageSmoothingEnabled = true; ctx.imageSmoothingQuality = "high";
      const draw = bg => {
        ctx.clearRect(0, 0, AV_SIZE, AV_SIZE);
        if (bg) { ctx.fillStyle = bg; ctx.fillRect(0, 0, AV_SIZE, AV_SIZE); }
        ctx.drawImage(img, sx, sy, s, s, 0, 0, AV_SIZE, AV_SIZE);
      };
      const estBytes = u => Math.floor(((u.split(",")[1] || "").length * 3) / 4);
      let out = "";
      draw(null);
      const tryEnc = (mime, bg) => {
        if (bg) draw(bg);
        for (const q of [0.86, 0.72, 0.56]) {
          const u = cv.toDataURL(mime, q);
          if (!u.startsWith(`data:${mime};`)) return "";
          if (estBytes(u) <= AV_MAX_OUT) return u;
        }
        return "";
      };
      out = tryEnc("image/webp", null) || tryEnc("image/jpeg", "#ffffff");
      if (!out) {
        draw(null);
        const png = cv.toDataURL("image/png");
        if (png.startsWith("data:image/png;") && estBytes(png) <= AV_MAX_OUT) out = png;
      }
      if (!out) {
        ACC.av = null; ACC.err = {k: "av", m: "裁剪后图片仍超过 128 KiB 上限，请换一张细节更简洁的图片"}; return render(false);
      }
      ACC.av = {data: out, bytes: estBytes(out)};
      render(false);
    };
    img.src = String(reader.result || "");
  };
  reader.readAsDataURL(file);
}
async function accAct(act, d = {}) {
  const v = id => document.getElementById(id)?.value || "", n = d.n;
  if (act === "reload") return accLoad("users");
  if (act === "open-onboard") {
    popToggle("acc-onboard", n, {route: location.hash, trigger: "open-onboard",
      draft: {un: /^[a-z][a-z0-9._-]{0,31}$/i.test(n) ? n : ""}});
    ACC.show = ACC.err = ACC.msg = null;
    FFOCUS = POP ? "acun" : "open-onboard";
    return render(false);
  }
  if (act === "open-pw" || act === "open-tok") {
    const k = act.slice(5);
    popToggle("acc-" + k, ME.name, {route: location.hash, trigger: act, draft: {}});
    ACC.show = ACC.err = ACC.msg = null;
    FFOCUS = POP ? (k === "pw" ? "acpo" : "acn") : act;
    return render(false);
  }
  if (act === "rv" || act === "urv1") {
    popToggle("acc-revoke", d.id, {name: n}); ACC.err = null; return render(false);
  }
  if (act === "revokego" && popIs("acc-revoke", d.id) && POP.name === n)
    return accPost(n ? "users/revoke" : "revoke", n ? {name: n, id: d.id} : {id: d.id}, d.where, n ? "users" : "me");
  if (["role", "publicops", "reset", "urv", "rm"].includes(act)) { popToggle("acc-" + act, n); ACC.err = null; return render(false); }
  if (act === "hosts") {
    const u = ACC.users?.users?.find(u => u.name === n && u.role !== "admin");
    if (!u) return;
    popToggle("acc-hosts", n, {sel: new Set(u.hosts || [])}); ACC.err = null; return render(false);
  }
  if (act === "hostsgo" && popIs("acc-hosts", n)) return accPost("users/hosts", {name: n, hosts: [...POP.sel]}, "list", "users");
  if (act === "push") {
    const P = (ACC.me || ME).push || {};
    popToggle("acc-push", ME.name, {
      kind: P.kind || "bark",
      drafts: {bark: {key: "", secret: "", clear: false}, ntfy: {key: "", secret: "", clear: false}},
    });
    ACC.err = null; return render(false);
  }
  if (act === "pushrm") {
    popToggle("acc-pushrm", ME.name); ACC.err = null; return render(false);
  }
  if (act === "pushrmgo") return accPost("push", {push: null}, "push", "me", j => syncMyPush(j.push));
  if (act === "pushtest") return accPost("push/test", {}, "push", "me").finally(() => {
    for (const k of Object.keys(RECS)) if (k.includes("cat=notify")) { delete RECS[k]; etagClear("recs:" + k); }
    render(false);
  });
  if (act === "av-pick") { document.getElementById("acavfile")?.click(); return; }
  if (act === "av-cancel") { ACC.av = null; ACC.err = null; return render(false); }
  if (act === "av-save") {
    if (!ACC.av?.data) return;
    return accPost("account/avatar", {data: ACC.av.data}, "av", "me", j => { ACC.av = null; syncMyAvatar(j.avatar_v); });
  }
  if (act === "av-rm") { popToggle("acc-avrm", ME.name); ACC.err = null; return render(false); }
  if (act === "av-rmgo" && popIs("acc-avrm", ME.name)) {
    const popup = POP, visit = ACC.visit;
    ACC.busy = true; ACC.err = ACC.msg = null; render(false);
    let ok = false;
    try {
      const r = await sendJSON("DELETE", "api/account/avatar", {}), j = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(j.error || "HTTP " + r.status);
      ok = true;
      if (visit === ACC.visit && (!popup || POP === popup)) {
        if (popup) { FFOCUS = popup.trigger || FFOCUS; popClose(); }
        ACC.av = null; syncMyAvatar(null);
        ACC.msg = {k: "av", m: j.msg || "已恢复默认头像"};
        clearTimeout(ACC.mt); ACC.mt = setTimeout(() => { ACC.msg = null; render(false); }, 60000);
      }
    } catch (e) { if (visit === ACC.visit && (!popup || POP === popup)) ACC.err = {k: popup ? "pop" : "av", m: e.message || String(e)}; }
    ACC.busy = false;
    render(false);
    if (ok) accLoad("me");
    return;
  }
  const syncColab = j => {
    const c = j?.colab;
    if (c) {
      if (ME) ME = {...ME, colab: c};
      if (ACC.me) ACC.me = {...ACC.me, colab: c};
      if (colabHasData(c)) D.my_colab = c; else delete D.my_colab;
    }
    poll();
  };
  if (act === "colab-save") {
    const exp = v("accolabexp").trim();
    return accPost("ephemeral/colab", {expire_at: exp || null}, "colab", "me", syncColab);
  }
  if (act === "colab-clear-exp") {
    return accPost("ephemeral/colab", {expire_at: null}, "colab", "me", syncColab);
  }
  if (act === "colab-sub-toggle") {
    ACC.colabSubEdit = !ACC.colabSubEdit;
    if (ACC.colabSubEdit) {
      const sub = (ACC.me || ME)?.colab?.subscription || D.my_colab?.subscription || null;
      ACC.colabSubDraft = {
        grant_day: sub?.grant_day != null ? String(sub.grant_day) : "",
        monthly_cu: sub?.monthly_cu != null ? String(sub.monthly_cu) : "",
        start_date: sub?.start_date || "",
      };
    } else {
      ACC.colabSubDraft = null;
    }
    if (ACC.err?.k === "colab") ACC.err = null;
    return render(false);
  }
  if (act === "colab-sub-preset") {
    if (d.cu) {
      ACC.colabSubDraft ||= {grant_day: v("accolabsubday"), monthly_cu: "", start_date: v("accolabsubstart")};
      ACC.colabSubDraft.monthly_cu = String(d.cu);
      const el = document.getElementById("accolabsubcu");
      if (el) { el.value = String(d.cu); el.focus(); }
    }
    return;
  }
  if (act === "colab-sub-save") {
    const dayStr = (ACC.colabSubDraft?.grant_day ?? v("accolabsubday")).trim();
    const cuStr = (ACC.colabSubDraft?.monthly_cu ?? v("accolabsubcu")).trim();
    const startStr = (ACC.colabSubDraft?.start_date ?? v("accolabsubstart")).trim();
    ACC.colabSubDraft = {grant_day: dayStr, monthly_cu: cuStr, start_date: startStr};
    const gd = Number(dayStr), mcu = Number(cuStr);
    if (!/^\d+$/.test(dayStr) || !Number.isInteger(gd) || gd < 1 || gd > 31) {
      ACC.err = {k: "colab", m: "每月发放日须为 1–31 的整数"};
      return render(false);
    }
    if (!cuStr || !Number.isFinite(mcu) || mcu <= 0 || mcu > 100000) {
      ACC.err = {k: "colab", m: "每期月度赠额须大于 0 且不超过 100000 CU"};
      return render(false);
    }
    if (startStr && !/^\d{4}-\d{2}-\d{2}$/.test(startStr)) {
      ACC.err = {k: "colab", m: "首期订阅日须为 YYYY-MM-DD 格式"};
      return render(false);
    }
    return accPost("ephemeral/colab", {subscription: {grant_day: gd, monthly_cu: mcu, start_date: startStr || null}}, "colab", "me", j => {
      ACC.colabSubEdit = false;
      ACC.colabSubDraft = null;
      syncColab(j);
    });
  }
  if (act === "colab-sub-clear") {
    return accPost("ephemeral/colab", {subscription: null}, "colab", "me", j => {
      ACC.colabSubEdit = false;
      ACC.colabSubDraft = null;
      syncColab(j);
    });
  }
  if (act === "cli-os") {
    ACC.cliOs = d.os === "win" ? "win" : "unix";
    return render(false);
  }
  if (act === "colab-days") {
    const days = Number(d.days) === 30 ? 30 : 7;
    ACC.colabUsageDays = days;
    ACC.colabUsageAt = null;
    ACC.colabUsageErr = null;
    if (LIVE && ME) colabUsageLoad(days);
    return render(false);
  }
  if (act === "colab-usage-reload") {
    ACC.colabUsageAt = null;
    ACC.colabUsageErr = null;
    if (LIVE && ME) colabUsageLoad(ACC.colabUsageDays === 30 ? 30 : 7);
    return render(false);
  }
  if (act === "pushgo" && popIs("acc-push", ME.name)) {
    const P = (ACC.me || ME).push || {}, k = POP.kind || "bark", dr = pushDraft(k);
    const target = (dr.key || v("acpushkey")).trim();
    const hasSecret = k === "bark" ? !!P.encrypted : !!P.token;
    const sameSet = !!(P.set && P.kind === k);
    const clearSecret = !!(sameSet && hasSecret && dr.clear);
    const secret = clearSecret ? "" : (dr.secret || v("acpushsecret"));
    if (sameSet) {
      if (!target && !secret && !clearSecret) {
        ACC.err = {k: "pop", m: "未填写新密钥或勾选清除项，配置无变化"}; return render(false);
      }
      const conf = {};
      if (target) conf[k === "bark" ? "key" : "topic"] = target;
      if (secret) conf[k === "bark" ? "encrypt_key" : "token"] = secret;
      const body = {push: k, keep_credentials: true, [k]: conf};
      if (clearSecret) body.clear_secret = true;
      return accPost("push", body, "push", "me", j => syncMyPush(j.push));
    }
    if (!target) {
      ACC.err = {k: "pop", m: k === "bark" ? "要填 Bark 推送密钥" : "要填 ntfy 主题"}; return render(false);
    }
    const conf = k === "bark" ? {key: target, encrypt_key: secret} : {topic: target, token: secret};
    return accPost("push", {push: k, [k]: conf}, "push", "me", j => syncMyPush(j.push));
  }
  if (act === "showx") { ACC.show = null; return render(false); }
  if (act === "out") { await postJSON("api/logout", {}).catch(() => null); return toLogin(); }
  if (act === "pw" && popIs("acc-pw", ME.name)) {
    document.activeElement?.blur();
    if (!v("acpo") || !v("acpn")) { ACC.err = {k: "pop", m: "原口令、新口令都要填"}; return render(false); }
    if (v("acpn") !== v("acpn2")) { ACC.err = {k: "pop", m: "两遍新口令不一样"}; return render(false); }
    return accPost("password", {old: v("acpo"), new: v("acpn")}, "pw", "me");
  }
  if (act === "tok" && popIs("acc-tok", ME.name)) {
    const scope = POP.draft?.toks || document.querySelector('input[name="acs"]:checked')?.value || (ACC.me || ME)?.token_scopes?.[0] || "";
    return accPost("tokens/add", {name: v("acn").trim(), scopes: [scope]}, "tok", "me",
      j => { ACC.show = {page: "me", k: "tok", name: j.name, v: j.token, until: j.until}; ACC.msg = null; });
  }
  if (act === "onboard" && POP?.k === "acc-onboard") {
    const name = v("acun").trim(), person = POP.id;
    if (!name || !person) { ACC.err = {k: "pop", m: "要填登录名并确认组内人员"}; return render(false); }
    return accPost("users/add", {name, admin: POP.draft?.ur === "admin", person}, act, "users",
      j => { ACC.show = {k: "code", where: act, name, subject: person, v: j.code}; ACC.msg = null; });
  }
  const U = ACC.users?.users?.find(u => u.name === n);
  if (act === "publicopsgo") return accPost("users/public-ops", {name: n, enabled: !U?.public_ops}, "list", "users");
  if (act === "rolego") return accPost("users/role", {name: n, admin: U?.role !== "admin"}, "list", "users");
  if (act === "resetgo") return accPost("users/reset", {name: n}, "list", "users", j => { ACC.show = {page: "users", k: "code", where: "list", name: n, v: j.code}; ACC.msg = null; });
  if (act === "urvgo") return accPost("users/revoke", {name: n}, "list", "users");
  if (act === "rmgo") return accPost("users/remove", {name: n}, "list", "users", closeDrw);
  // #479：在人员与账号管理中保留被隔离项目的管理员后台管理入口（移交、恢复归档、永久删除归档）
  const projPost = async (path, body) => {
    const popup = POP, visit = ACC.visit;
    ACC.busy = true; ACC.err = ACC.msg = null; render(false);
    let ok = false;
    try {
      const r = await postJSON(path, body), j = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(j.error || "HTTP " + r.status);
      ok = true;
      if (visit === ACC.visit && (!popup || POP === popup)) {
        if (popup) { FFOCUS = popup.trigger || FFOCUS; popClose(); }
        ACC.msg = {k: "list", m: j.msg || "已完成"};
        clearTimeout(ACC.mt); ACC.mt = setTimeout(() => { ACC.msg = null; render(false); }, 60000);
      }
    } catch (e) { if (visit === ACC.visit && (!popup || POP === popup)) ACC.err = {k: popup ? "pop" : "list", m: e.message || String(e)}; }
    ACC.busy = false; render(false);
    if (ok) { accLoad("users"); poll(); }
  };
  if (act === "powner" || act === "pdel") { popToggle("acc-" + act, d.p, {name: n, rev: d.rev || ""}); ACC.err = null; return render(false); }
  if (act === "pownergo" && popIs("acc-powner", d.p)) return projPost("project/owner", {project: d.p, owner: v("acpo-u") || null});
  if (act === "prestore" && d.p) return projPost("project/restore", {project: d.p});
  if (act === "pdelgo" && popIs("acc-pdel", d.p)) return projPost("project/delete", {project: d.p, revision: POP.rev || d.rev || ""});
}
// 解析 SSH 地址（user@host / host / [ipv6]）与端口，生成跨平台 SSH 配置与清 HostKey 所需的干净字段（#822）
function parseSshTarget(ssh, port = 22, id = "") {
  const raw = String(ssh || "").trim();
  if (!raw) return null;
  const at = raw.lastIndexOf("@");
  const user = at > 0 ? raw.slice(0, at).trim() : "";
  const hostRaw = (at >= 0 ? raw.slice(at + 1) : raw).trim();
  const host = hostRaw.replace(/^\[|\]$/g, "");
  if (!host) return null;
  const pNum = Number(port);
  const p = Number.isInteger(pNum) && pNum >= 1 && pNum <= 65535 ? pNum : 22;
  const alias = (String(id || host).trim().replace(/[^a-zA-Z0-9._-]+/g, "-").replace(/^-+|-+$/g, "")) || "lab-gpu";
  const keyFile = `lab_${alias}`;
  const hostKeySpec = p === 22 ? host : `[${host}]:${p}`;
  return {user, host, port: p, alias, keyFile, hostKeySpec, raw};
}
// 汇总管理员可见的活跃 SSH 入口候选主机，并按「所属共有池 → 已分配/本人主机 → 其他实验室主机 → 其他 SSH 主机」自动预选（#822）
// 所有数据来源（L.ssh_hosts / D.fleet.mine / D.fleet.servers / D.hosts）统一经 isEligible 门禁过滤，绝不回填借用中、已归还、关机、个人私有机、出站 Agent 或他人未开放组内服务器
function guideSshCandidates(u, L) {
  const byId = new Map();
  const snapById = new Map((D.hosts || []).map(h => [String(h.id), h]));
  const returnedIds = new Set([
    ...(L?.hosts || []).filter(h => h?.id && h.returned).map(h => String(h.id)),
    ...(D.hosts || []).filter(h => h?.id && h.returned).map(h => String(h.id)),
  ]);
  const uPerson = u?.fleet_person ? String(u.fleet_person) : "";
  const isEligible = (id, item, snap) => {
    if (!id || !item?.ssh) return false;
    if (returnedIds.has(id) || item.returned || snap?.returned) return false;
    if (item.borrow || snap?.borrow) return false;
    if (item.state === "off") return false;
    const kind = item.host_kind || snap?.host_kind;
    if (kind === "personal" || kind === "owner_shared") return false;
    if (item.transport === "agent" || snap?.transport === "agent") return false;
    if (snap && typeof isEphemeralHost === "function" && isEphemeralHost(snap)) return false;
    if (snap?.caps) {
      if (snap.caps.link && snap.caps.link !== "ssh") return false;
      if (["personal", "owner_shared", "borrowed", "ephemeral"].includes(snap.caps.tenancy)) return false;
    }
    return true;
  };
  const addCand = item => {
    if (!item?.id) return;
    const id = String(item.id);
    const snap = snapById.get(id);
    if (!isEligible(id, item, snap)) return;
    const parsed = parseSshTarget(item.ssh, item.port, id);
    if (!parsed) return;
    if (byId.has(id)) {
      const prev = byId.get(id);
      if (!prev.holder && item.holder) prev.holder = item.holder;
      if (!prev.pool && item.pool) prev.pool = item.pool;
      return;
    }
    const online = item.online != null ? !!item.online : !!(snap && snap.worker_up && !snap.error);
    const isShared = item.shared != null ? !!item.shared
      : (snap ? (snap.caps ? snap.caps.home?.[0] === "shared" : !snap.standalone) : false);
    byId.set(id, {
      id,
      label: String(item.label || snap?.label || id),
      ssh: parsed.raw,
      port: parsed.port,
      pool: item.pool || snap?.pool_id || null,
      member_owner: item.member_owner || snap?.member_account || null,
      holder: item.holder || null,
      shared: isShared,
      online,
    });
  };
  for (const h of L?.ssh_hosts || []) addCand(h);
  for (const x of D.fleet?.mine || []) {
    if (!x?.id || !x.ssh || !x.port) continue;
    addCand({
      ...x,
      label: x.label || x.id,
      online: x.state ? (x.state !== "down" && x.state !== "off") : undefined,
    });
  }
  // 组内他人服务器只读，仅在属于当前目标成员本人持有（且非借用/非归还）时才补充回填
  for (const x of D.fleet?.servers || []) {
    if (!x?.id || !x.ssh || !x.port || !uPerson || x.holder !== uPerson) continue;
    addCand({
      ...x,
      label: x.label || x.id,
      online: x.state ? (x.state !== "down" && x.state !== "off") : undefined,
    });
  }
  for (const h of D.hosts || []) {
    if (!h?.id || !h.ssh || !h.port) continue;
    addCand({
      ...h,
      label: h.label || h.id,
      pool: h.pool_id || null,
      member_owner: h.member_account || null,
      online: !!(h.worker_up && !h.error),
    });
  }
  const uPools = new Set((u?.pools || []).map(p => String(p).replace(/^pool:/, "")));
  const poolHostIds = new Set();
  for (const pid of uPools) {
    for (const hid of L?.pools?.[pid]?.hosts || []) poolHostIds.add(String(hid));
    const sp = (D.pool?.pools || []).find(x => x.id === pid || x.host_id === `pool:${pid}` || x.host_id === pid);
    for (const ph of sp?.hosts || []) if (ph?.id && !ph.returned) poolHostIds.add(String(ph.id));
  }
  const uHosts = new Set((u?.hosts || []).map(String));
  const uMemHosts = new Set((u?.member_hosts || []).map(String));
  const uNameLow = String(u?.name || "").toLowerCase();
  const list = [...byId.values()].map(c => {
    const inPool = poolHostIds.has(c.id) || (c.pool && uPools.has(String(c.pool).replace(/^pool:/, "")));
    const isMine = uHosts.has(c.id) || uMemHosts.has(c.id)
      || (uNameLow && c.member_owner && String(c.member_owner).toLowerCase() === uNameLow)
      || (uPerson && c.holder && c.holder === uPerson);
    const tier = inPool ? 0 : isMine ? 1 : c.shared ? 2 : 3;
    const tag = inPool ? "所属算力池" : isMine ? "可用主机" : c.shared ? "实验室主机" : "SSH 主机";
    return {...c, tier, tag};
  });
  list.sort((a, b) => (a.tier - b.tier) || ((a.online ? 0 : 1) - (b.online ? 0 : 1)) || a.id.localeCompare(b.id));
  return {list, defaultId: list.length ? list[0].id : ""};
}
function guideSelectedSsh(name, u, L) {
  const {list, defaultId} = guideSshCandidates(u, L);
  const key = String(name || "");
  const hasPick = Object.prototype.hasOwnProperty.call(ACC.guideHost, key);
  const picked = hasPick ? ACC.guideHost[key] : defaultId;
  if (!picked) return {list, selectedId: "", selected: null};
  const found = list.find(c => c.id === picked) || (!hasPick ? list.find(c => c.id === defaultId) : null) || null;
  return {list, selectedId: found ? found.id : "", selected: found};
}
function guideBoardUrls(base, opts = {}) {
  const explicitBase = base != null && String(base).trim() !== "";
  const curUrl = String(explicitBase ? base : _boardBaseUrl()).trim().replace(/\/+$/, "");
  const me = opts.me || (typeof ACC !== "undefined" && ACC.me) || (typeof ME !== "undefined" ? ME : null);
  const board = opts.board || opts.listing?.board || (!explicitBase && me?.board_urls ? {lan: me.board_urls.lan, public: me.board_urls.public, public_exact: me.board_urls.public_exact, has_ca: me.has_ca} : null);
  let lanUrl = String(board?.lan || "").trim().replace(/\/+$/, "");
  let pubUrl = String(board?.public || "").trim().replace(/\/+$/, "");
  let pubExact = !!board?.public_exact;
  if (curUrl) {
    if (me?.entry === "public" && pubUrl && !pubExact && curUrl.startsWith(pubUrl + "/")) {
      pubUrl = curUrl;
      pubExact = true;
    }
    if (!lanUrl && !pubUrl) {
      if (me?.entry === "public" && !explicitBase) pubUrl = curUrl;
      else lanUrl = curUrl;
    } else if (!lanUrl && me?.entry === "lan" && !explicitBase && curUrl !== pubUrl) {
      lanUrl = curUrl;
    } else if (!pubUrl && me?.entry === "public" && !explicitBase && curUrl !== lanUrl) {
      pubUrl = curUrl;
    }
  }
  const hasCa = board ? !!board.has_ca : (opts.hasCa ?? (!explicitBase && me?.entry !== "public" && me?.has_ca !== false));
  const primary = lanUrl || pubUrl || curUrl;
  return {lanUrl, pubUrl, pubExact, primary, hasCa, dual: !!(lanUrl && pubUrl && lanUrl !== pubUrl)};
}
function guideAccessSummary(u, L) {
  if (!u) return {pools: [], hosts: [], rootPrefixes: []};
  const pools = (u.pools || []).map(pid => {
    const cleanId = String(pid).replace(/^pool:/, "");
    const p = L?.pools?.[cleanId] || (D.pool?.pools || []).find(x => x.id === cleanId || x.host_id === pid || x.host_id === `pool:${cleanId}`);
    const entry = p?.host_id || (cleanId === "pool" ? "pool" : `pool:${cleanId}`);
    return p?.label && p.label !== entry ? `${p.label}（${entry}）` : entry;
  });
  const hosts = u.role === "admin" ? [] : [...new Set([...(u.hosts || []), ...(u.member_hosts || [])])];
  const rootPrefixes = Array.isArray(u.root_prefixes) ? u.root_prefixes.filter(x => x && x.prefix) : [];
  return {pools, hosts, rootPrefixes};
}
const setupLoginUrl = (baseUrl, name) => baseUrl ? `${baseUrl.replace(/\/+$/, "")}/login?setup&name=${encodeURIComponent(name)}` : "";
// 管理员发给新成员的接入指引（绝不含设置码与私钥，动态取双入口网址、成员分配池/目录围栏与所选 SSH 入口跨平台配置）；说法取 help.js 的 ONBOARD（#655、#822）
function setupGuideText(name, base, opts = {}) {
  const urls = guideBoardUrls(base, opts);
  const u = opts.user || null;
  const L = opts.listing || null;
  const sum = guideAccessSummary(u, L);
  const sshHost = opts.sshHost || null;
  const sshInfo = sshHost ? parseSshTarget(sshHost.ssh, sshHost.port, sshHost.id) : null;
  const caBrowserNote = urls.hasCa ? "（首次在浏览器打开若出现自签 HTTPS 安全警告，点「高级 → 继续访问」即可）" : "";
  const pubPrefixNote = urls.pubExact ? "" : "（如管理员另告知公网路径前缀，请补在域名后）";
  const loginLines = [];
  if (urls.dual) {
    loginLines.push(`   - 校内（内网）：${setupLoginUrl(urls.lanUrl, name)}${caBrowserNote}`);
    loginLines.push(`   - 校外（公网）：${setupLoginUrl(urls.pubUrl, name)}${pubPrefixNote}`);
  } else if (urls.primary) {
    const needWarn = urls.hasCa && urls.primary.startsWith("https://") && urls.primary === urls.lanUrl;
    const needPubNote = !urls.pubExact && urls.primary === urls.pubUrl;
    loginLines.push(`   - 打开 ${setupLoginUrl(urls.primary, name)}${needWarn ? caBrowserNote : needPubNote ? pubPrefixNote : ""}`);
  } else {
    loginLines.push(`   - 打开 看板网址/login?setup&name=${encodeURIComponent(name)}`);
  }
  loginLines.push(`   页面会自动切到「用设置码激活」并预填登录名 ${name}，填入管理员另发的一次性设置码（注意：设置码不是登录口令，24 小时内有效、用一次就作废）并设置个人口令即可（以后网页登录与 labmon login 均使用你自设的口令）。`);

  const lines = [
    `labmon 账号接入指引（登录名：${name}）：`,
    "1. 登录看板并设口令：",
    ...loginLines,
  ];

  const resLines = [];
  if (sum.pools.length) resLines.push(`   - 共有算力池：${sum.pools.join("、")}`);
  if (sum.hosts.length) resLines.push(`   - 可用主机：${sum.hosts.join("、")}`);
  if (sum.rootPrefixes.length) {
    const rpTxt = sum.rootPrefixes.map(r => `${r.label || r.target} → ${r.prefix}${r.require_child ? "/<项目>/" : "/"}`).join("；");
    resLines.push(`   - 目录围栏（user_root_prefix）：${rpTxt}（项目代码与任务清单请放在此目录内）`);
  }
  if (resLines.length) {
    lines.push("已开通算力与目录围栏：", ...resLines);
  }

  lines.push(`2. ${ONBOARD.ssh}。`);
  if (sshInfo) {
    const userLines = sshInfo.user ? [`           User ${sshInfo.user}`] : [];
    const unixCfg = [
      `       Host ${sshInfo.alias}`,
      `           HostName ${sshInfo.host}`,
      `           Port ${sshInfo.port}`,
      ...userLines,
      `           IdentityFile ~/.ssh/${sshInfo.keyFile}`,
      "           IdentitiesOnly yes",
      "           ServerAliveInterval 60",
      "           ControlMaster auto",
      "           ControlPath ~/.ssh/cm-%r@%h:%p",
      "           ControlPersist 15m",
    ];
    const winCfg = [
      `       Host ${sshInfo.alias}`,
      `           HostName ${sshInfo.host}`,
      `           Port ${sshInfo.port}`,
      ...userLines,
      `           IdentityFile ~/.ssh/${sshInfo.keyFile}`,
      "           IdentitiesOnly yes",
      "           ServerAliveInterval 60",
    ];
    lines.push(
      `   推荐 SSH 入口：${sshHost.label || sshHost.id}（${sshInfo.raw}，端口 ${sshInfo.port}，别名 ${sshInfo.alias}）`,
      "   - 保存私钥并设权限（私钥由管理员私下另发，绝不存入看板、不放进本指引，也绝不发给 AI）：",
      "     · macOS / Linux：",
      "       mkdir -p ~/.ssh && chmod 700 ~/.ssh",
      `       # 将管理员私下另发的私钥保存为 ~/.ssh/${sshInfo.keyFile} 后执行：`,
      `       chmod 600 ~/.ssh/${sshInfo.keyFile}`,
      "     · 原生 Windows（PowerShell）：",
      '       New-Item -ItemType Directory -Force "$env:USERPROFILE\\.ssh" | Out-Null',
      `       # 将管理员私下另发的私钥保存为 $env:USERPROFILE\\.ssh\\${sshInfo.keyFile} 后执行（去除继承并仅本人只读）：`,
      `       icacls "$env:USERPROFILE\\.ssh\\${sshInfo.keyFile}" /inheritance:r /grant:r "$($env:USERNAME):(R)"`,
      "   - 写入本机 SSH 配置（~/.ssh/config）：",
      "     · macOS / Linux（支持连接复用）：",
      ...unixCfg,
      "     · 原生 Windows（%USERPROFILE%\\.ssh\\config — 重要：Windows 严禁写 ControlMaster / ControlPath / ControlPersist，Win32-OpenSSH 不支持会导致连不上或卡死）：",
      ...winCfg,
      `   - 首次连通测试：ssh ${sshInfo.alias} "echo ok"（看到 ok 即连通）`,
      `   - 若服务器续租/重启换了容器报 REMOTE HOST IDENTIFICATION HAS CHANGED，清理旧 HostKey 后重试（跨平台通用）：`,
      `     ssh-keygen -R "${sshInfo.hostKeySpec}"`,
    );
  }

  const aiPrompt = aiOnboardPrompt(urls.primary, urls.lanUrl ? "lan" : "public", {
    kind: "setup",
    lanUrl: urls.lanUrl,
    publicUrl: urls.pubUrl,
    hasCa: urls.hasCa,
    pools: sum.pools,
    hosts: sum.hosts,
    rootPrefixes: sum.rootPrefixes,
    sshAlias: sshInfo?.alias || "",
  });
  lines.push(
    "3. 交给 AI：",
    ...ONBOARD.ai.map(x => `   - ${x}。`),
    "   登录后也可直接把下面这段现成提示词粘贴给 AI 助手直接开工：",
    "   ---",
    ...aiPrompt.split("\n").map(l => (l ? `   ${l}` : "")),
    "   ---",
    ONBOARD.never,
  );
  return lines.join("\n");
}
function setupGuideSshSelect(name, list, selectedId, where = "sec") {
  if (!list.length) return "";
  const idAttr = `gssh-${where}-${name.replace(/[^a-zA-Z0-9_-]/g, "_")}`;
  const opts = [
    ...list.map(c => `<option value="${esc(c.id)}"${c.id === selectedId ? " selected" : ""}>${esc(c.label)}（${esc(c.ssh)}:${c.port} · ${esc(c.tag)}）</option>`),
    `<option value=""${!selectedId ? " selected" : ""}>不附 SSH 入口（仅自有电脑 / 外部机 / 已有 SSH）</option>`,
  ].join("");
  return `<div class="guide-ssh-row"><label class="sm mut guide-ssh-lbl" for="${esc(idAttr)}">SSH 入口</label>`
    + `<select id="${esc(idAttr)}" class="ain sm-sel guide-ssh-sel" data-guide-ssh="${esc(name)}" aria-label="接入指引 SSH 入口">${opts}</select></div>`;
}
// 只显示这一次的令牌原文、设置码：复制、知道了；设置码面板同时提供轻量 SSH 入口切换与「复制接入指引」（#822）
function accShow(k, where, name) {
  const S = ACC.show;
  if (S?.k !== k || (where && S.where !== where) || (name && S.name !== name)) return "";
  const tok = k === "tok";
  let guideBtn = "", sshRow = "";
  if (!tok) {
    const L = ACC.users;
    const u = L?.users?.find(x => x.name === S.name) || {name: S.name, fleet_person: S.subject || null};
    const {list, selectedId, selected} = guideSelectedSsh(S.name, u, L);
    const guide = setupGuideText(S.name, undefined, {user: u, listing: L, sshHost: selected, board: L?.board});
    guideBtn = `<button class="btn mini-btn" data-copy="${esc(guide)}">复制接入指引</button>`;
    sshRow = setupGuideSshSelect(S.name, list, selectedId, `show-${where || S.where || "code"}`);
  }
  return `<div class="secret" role="status"><div class="row wrap"><b>${tok ? `令牌「${esc(S.name)}」` : `${esc(S.name)} 的设置码`}</b><span class="sp"></span>
      <button class="btn mini-btn" data-copy="${esc(S.v)}">复制${tok ? "" : "设置码"}</button>${guideBtn}<button class="btn mini-btn" data-acc="showx">知道了</button></div>
    <code class="v">${esc(S.v)}</code>${sshRow}
    <div class="sm mut">${tok ? `只显示这一次，关掉或离开这页就看不到了（看板只存哈希）。脚本里带请求头 <code>Authorization: Bearer &lt;令牌&gt;</code>${S.until ? `；${tsNear(S.until)} 过期` : ""}。`
      : `一次性激活码（<b>不是登录口令</b>），24 小时内有效、用一次就作废，只显示这一次。把设置码和「复制接入指引」分开交给这人，提醒先在登录页「用设置码激活」设个人口令（接入指引不含设置码与私钥）。如给实验室服务器，记得把这人的 SSH 公钥加到目标机，或私下另发私钥。`}</div></div>`;
}
const accGo = (act, n, text, danger = false) => `<button class="btn pri${danger ? " dz" : ""}" data-acc="${act}" data-n="${esc(n)}" ${ACC.busy ? "disabled" : ""}>${text}</button>`;
const accScopes = (ss, info) => ss.map(s => `<span class="chip" ${tip(info?.[s]?.[1] || "")}>${esc(info?.[s]?.[0] || s)}</span>`).join(" ");
const clientLabels = {outdated: "可更新", below_minimum: "低于最低版本", unknown: "版本待确认", inactive: "超过 30 天未报告"};
function accClient(x) {
  if (!x.client_commit) return "";
  const status = x.client_status;
  const label = clientLabels[status];
  const action = status === "outdated" || status === "below_minimum";
  const short = x.client_commit.slice(0, 7);
  if (!action && !label) {
    return `<div class="sm mut"><span ${tip(`客户端版本 ${short}`)}>客户端</span> · ${tsNear(x.client_seen)}</div>`;
  }
  return `<div class="sm mut"><span ${tip(`客户端版本 ${short}`)}>客户端</span>${action ? ` <code>${esc(short)}</code>` : ""} · ${tsNear(x.client_seen)}
    ${label ? `<span class="badge ${status === "below_minimum" ? "b-bad" : action ? "b-warn" : "b-mute"}">${label}</span>` : ""}
    ${action ? "运行 <code>labmon update</code>" : ""}</div>`;
}
// 一行会话或令牌（「我的账号」两张卡、「账号」里展开的明细共用）：x 是会话（有 ua）或令牌（有 scopes）
function accItem(x, info, owner = "") {
  const tok = !!x.scopes;
  const name = tok ? `<b>${esc(x.name)}</b> ${accScopes(x.scopes, info)}` : `<b ${tip(x.ua || "")}>${esc(uaName(x.ua))}</b>${x.this ? ` <span class="badge b-ok">这个浏览器</span>` : ""}`;
  const recent = x.seen ? `最后用 ${tsNear(x.seen)}` : "还没用过";
  const when = [tok ? recent : "", tok ? `${tsNear(x.t)} 创建` : `${esc(x.entry_name || "")} · ${tsNear(x.t)} 登录`,
    x.until ? `${tsNear(x.until)} ${tok ? "过期" : "到期"}` : tok ? "不过期" : ""].filter(Boolean).join(" · ");
  const attr = `data-id="${esc(x.id)}"${owner ? ` data-n="${esc(owner)}"` : ""}`;
  const btn = x.this && !owner ? "" : popConfirm(
    `<button class="btn mini-btn" data-acc="${owner ? "urv1" : "rv"}" ${attr}>吊销${tok ? "令牌" : "会话"}</button>`,
    popIs("acc-revoke", x.id) && POP.name === (owner || undefined),
    `<b>吊销这个${tok ? "令牌" : "会话"}？</b><div class="rn-note">${tok ? "使用此令牌的脚本和命令行将无法继续访问看板。" : "这个浏览器下次请求时需要重新登录。"}</div>${accLine("pop")}`,
    `<button class="btn pri dz" data-acc="revokego" ${attr} data-where="${owner ? "list" : tok ? "tok" : "session"}" ${ACC.busy ? "disabled" : ""}>确认吊销</button>`);
  return `<div class="urow sm-row"><div class="u">${icon(tok ? "lock" : "user")}<div class="t">${name}${tok ? "" : ` <span class="sm mut">${recent}</span>`}<div class="sm mut">${when}</div>${tok ? accClient(x) : ""}</div></div>
    ${btn ? `<div class="acts">${btn}</div>` : ""}</div>`;
}
const SESS_DAYS = [[1, "一"], [2, "二"], [3, "三"], [4, "四"], [5, "五"], [6, "六"], [7, "日"]];
const SESS_DAY_KIND = {holiday: "中国法定节假日", workday_makeup: "调休补班日", weekday: "工作日", weekend: "周末"};
const SESS_PRESETS = {
  offwork: {
    label: "非工作时间（推荐）",
    desc: "工作日 18:30–次日 09:00（含早间 00:00–09:00）+ 周末全天 + 中国法定节假日，补班日按工作日计",
    cn_holidays: true,
    windows: [
      {days: [1, 2, 3, 4, 5], start: "00:00", end: "09:00"},
      {days: [1, 2, 3, 4, 5], start: "18:30", end: "24:00"},
      {days: [6, 7], start: "00:00", end: "24:00"},
    ],
  },
  weekend: {
    label: "仅周末与节假日",
    desc: "仅周六日全天与中国法定节假日允许推送，调休补班日不推送",
    cn_holidays: true,
    windows: [{days: [6, 7], start: "00:00", end: "24:00"}],
  },
  always: {
    label: "全天候",
    desc: "每天 24 小时均允许（仍受项目白名单与冷却/24 小时上限约束）",
    cn_holidays: true,
    windows: [{days: [1, 2, 3, 4, 5, 6, 7], start: "00:00", end: "24:00"}],
  },
  custom: {
    label: "自定义",
    desc: "自由组合星期与起止时段（结束早于开始即跨午夜，次日凌晨按前一天日类型判定）",
  },
};
const SESS_MAX_WIN = 8;
const ME_PUSH_POLL_MS = 60000, ME_ONBOARD_POLL_MS = 30000;
function mePushRefreshIfDue(nowMs = Date.now()) {
  if (!LIVE || !ME?.account || ACC.busy || ACC.load.me || POP) return false;
  const r = route();
  const onPush = r.kind === "me" && r.tab === "push";
  const onOnboard = r.kind === "home" && typeof showHomeOnboard === "function" && showHomeOnboard();
  if (!onPush && !onOnboard) return false;
  const last = ACC.at.me || 0;
  if (onOnboard) {
    if (last && nowMs - last < ME_ONBOARD_POLL_MS) return false;
    accLoad("me");
    return true;
  }
  const nw = (ACC.me || ME)?.push?.session_status?.next_window;
  const crossed = typeof nw === "number" && Number.isFinite(nw) && nowMs / 1000 >= nw && last / 1000 < nw;
  if (!crossed && nowMs - last < ME_PUSH_POLL_MS) return false;
  accLoad("me");
  return true;
}
const cloneWins = ws => (ws || []).map(w => ({days: [...(w.days || [])].sort((a, b) => a - b), start: String(w.start || "00:00"), end: String(w.end || "24:00")}));
function sessNorm(raw) {
  const s = raw && typeof raw === "object" ? raw : {};
  return {
    projects: Array.isArray(s.projects) ? s.projects.map(String) : [],
    tz: s.tz || "Asia/Shanghai",
    cn_holidays: s.cn_holidays !== false,
    windows: cloneWins(s.windows),
  };
}
const sessModeOf = p => {
  const ps = p?.session?.projects;
  return !Array.isArray(ps) || !ps.length ? "off" : ps.includes("*") ? "all" : "pick";
};
function sessEnsure(M) {
  const norm = sessNorm((M.push || {}).session), src = JSON.stringify(norm);
  if (ACC.sess && ACC.sess.src === src) return ACC.sess;
  const ps = norm.projects, mode = sessModeOf({session: norm});
  ACC.sess = {src, mode, projects: new Set(mode === "pick" ? ps : []), tz: norm.tz, cn_holidays: norm.cn_holidays, windows: cloneWins(norm.windows)};
  return ACC.sess;
}
function sessPresetOf(d) {
  const sig = JSON.stringify({cn_holidays: !!d.cn_holidays, windows: cloneWins(d.windows)});
  for (const k of ["offwork", "weekend", "always"]) {
    const p = SESS_PRESETS[k];
    if (sig === JSON.stringify({cn_holidays: p.cn_holidays, windows: cloneWins(p.windows)})) return k;
  }
  return "custom";
}
function sessPayload(d) {
  const projects = d.mode === "off" ? [] : d.mode === "all" ? ["*"] : [...d.projects];
  return {projects, tz: d.tz || "Asia/Shanghai", cn_holidays: !!d.cn_holidays, windows: cloneWins(d.windows)};
}
function sessValidate(d) {
  if (d.mode === "pick" && !d.projects.size) return "选择「指定项目」时请至少勾选一个项目，或切回「关闭」";
  if (d.mode !== "off") {
    if (!d.windows.length && !d.cn_holidays) return "请至少添加一条允许时段，或开启「跟随中国法定节假日与调休」";
    for (let i = 0; i < d.windows.length; i++) {
      const w = d.windows[i];
      if (!w.days.length) return `第 ${i + 1} 条时段请至少选一天`;
      if (!/^\d{2}:\d{2}$/.test(w.start) || !/^\d{2}:\d{2}$/.test(w.end)) return `第 ${i + 1} 条时段的时间格式不对`;
      if (w.start === w.end) return `第 ${i + 1} 条时段的起止时间不能相同（全天请勾选「全天」）`;
    }
  }
  return null;
}
function sessAct(act, ds = {}) {
  const M = ACC.me || ME;
  if (!M) return;
  const d = sessEnsure(M);
  ACC.err = ACC.err?.k === "sess" ? null : ACC.err;
  if (act === "mode") {
    const prev = d.mode;
    d.mode = ds.val || "off";
    if (prev === "off" && d.mode !== "off" && !d.windows.length) {
      d.cn_holidays = SESS_PRESETS.offwork.cn_holidays;
      d.windows = cloneWins(SESS_PRESETS.offwork.windows);
    }
    return render(false);
  }
  if (act === "preset") {
    const k = ds.val;
    if (SESS_PRESETS[k]?.windows) {
      d.cn_holidays = SESS_PRESETS[k].cn_holidays;
      d.windows = cloneWins(SESS_PRESETS[k].windows);
    } else if (k === "custom" && !d.windows.length) {
      d.windows = [{days: [1, 2, 3, 4, 5], start: "18:30", end: "09:00"}];
    }
    return render(false);
  }
  if (act === "day") {
    const w = d.windows[+ds.idx], day = +ds.day;
    if (!w || !day) return;
    w.days = w.days.includes(day) ? w.days.filter(x => x !== day) : [...w.days, day].sort((a, b) => a - b);
    return render(false);
  }
  if (act === "add-win") {
    if (d.windows.length >= SESS_MAX_WIN) return;
    d.windows.push({days: [1, 2, 3, 4, 5], start: "18:30", end: "09:00"});
    return render(false);
  }
  if (act === "rm-win") {
    d.windows.splice(+ds.idx, 1);
    return render(false);
  }
  if (act === "quick-all") {
    if (!(M.push || {}).set) { ACC.err = {k: "sess", m: "请先在上方配置个人推送通道"}; return render(false); }
    const pk = ds.preset === "always" ? "always" : "offwork";
    const pr = SESS_PRESETS[pk];
    d.mode = "all";
    d.cn_holidays = pr.cn_holidays;
    d.windows = cloneWins(pr.windows);
    return accPost("push", {session: sessPayload(d)}, "sess", "me", j => { syncMyPush(j.push); ACC.sess = null; });
  }
  if (act === "save") {
    if (!(M.push || {}).set) { ACC.err = {k: "sess", m: "请先在上方配置个人推送通道"}; return render(false); }
    const err = sessValidate(d);
    if (err) { ACC.err = {k: "sess", m: err}; return render(false); }
    return accPost("push", {session: sessPayload(d)}, "sess", "me", j => { syncMyPush(j.push); ACC.sess = null; });
  }
}
function sessWinNote(w) {
  const allDay = w.start === "00:00" && w.end === "24:00";
  if (allDay) return "";
  if (w.end === "24:00" || (w.end === "00:00" && w.start !== "00:00")) return '<span class="sm mut">至当日午夜 24:00</span>';
  if (w.start > w.end) return `<span class="badge b-warn">跨午夜至次日 ${esc(w.end)}（按前一天日类型）</span>`;
  if (w.start === w.end) return '<span class="badge b-bad">起止时间不能相同</span>';
  return "";
}
function sessInput(el) {
  const M = ACC.me || ME;
  if (!M) return;
  const d = sessEnsure(M), ds = el.dataset || {};
  ACC.err = ACC.err?.k === "sess" ? null : ACC.err;
  if ("sessproj" in ds) { el.checked ? d.projects.add(ds.sessproj) : d.projects.delete(ds.sessproj); return render(false); }
  if ("sesshol" in ds) { d.cn_holidays = !!el.checked; return render(false); }
  if ("sessall" in ds) {
    const w = d.windows[+ds.sessall];
    if (!w) return;
    if (el.checked) { w.start = "00:00"; w.end = "24:00"; }
    else { w.start = "18:30"; w.end = "09:00"; }
    return render(false);
  }
  if ("sesstime" in ds) {
    const [i, field] = ds.sesstime.split(":"), w = d.windows[+i];
    if (!w || !["start", "end"].includes(field)) return;
    const raw = el.value || (field === "start" ? "00:00" : "24:00");
    w[field] = (field === "end" && raw === "00:00" && w.start !== "00:00") ? "24:00" : raw;
    const noteEl = el.closest?.(".sess-win")?.querySelector?.(".sess-note");
    if (noteEl) noteEl.innerHTML = sessWinNote(w);
    return;
  }
}
function sessionPushSec(M) {
  const P = M.push || {};
  if (!P.set) {
    return dSec("实验会话主动推送", `<p class="sm mut">配置上方推送通道后，可在此设置实验会话主动推送时段。</p>${accLine("sess")}`, helpTip("acc_sess_push"));
  }
  const st = P.session_status || {}, hs = st.holiday_status || {};
  const d = sessEnsure(M), preset = sessPresetOf(d), dis = ACC.busy ? "disabled" : "";
  const candProjs = [...new Set([...(M.admin ? (D.projects || []).map(p => p.id) : (M.own || [])), ...d.projects])];
  const dirty = JSON.stringify(sessPayload(d)) !== d.src;
  const q = P.session_quota || {};
  const qLimit = Number.isFinite(Number(q.limit)) && Number(q.limit) > 0 ? Number(q.limit) : (M.admin ? 100 : 30);
  const qUsed = Number.isFinite(Number(q.used)) && Number(q.used) >= 0 ? Number(q.used) : 0;
  const qCls = qUsed >= qLimit ? "b-bad" : qUsed >= Math.ceil(qLimit * 0.8) ? "b-warn" : "b-mute";
  const statusBar = `<div class="sess-bar"><span class="badge ${st.allowed ? "b-ok" : st.code === "muted" ? "b-warn" : "b-mute"}">${st.allowed ? "当前允许推送" : "当前拦截"}</span>
        <span>${esc(st.reason || "默认关闭")}</span>
        ${st.day_kind ? `<span class="badge b-mute">${esc(SESS_DAY_KIND[st.day_kind] || st.day_kind)}</span>` : ""}
        <span class="badge ${qCls}">24 小时已用 ${qUsed} / ${qLimit} 条</span></div>`;
  const holWarn = hs.warning && d.cn_holidays ? `<div class="sess-warn">${esc(hs.warning)}</div>` : "";
  const modeBtns = [["off", "关闭"], ["all", "全部本人项目"], ["pick", "指定项目"]].map(([k, label]) =>
    `<button type="button" role="radio" aria-checked="${d.mode === k}" class="${d.mode === k ? "on" : ""}" data-sess="mode" data-val="${k}" ${dis}>${label}</button>`).join("");
  const projPick = d.mode === "pick" ? `<div class="rg-tos sess-projs">${candProjs.length ? candProjs.map(pid =>
    `<label class="rg-to"><input type="checkbox" data-sessproj="${esc(pid)}"${d.projects.has(pid) ? " checked" : ""} ${dis}><span><b>${esc(pid)}</b>${D.projects?.find(p => p.id === pid)?.title ? ` <span class="sm mut">${esc(D.projects.find(p => p.id === pid).title)}</span>` : ""}</span></label>`).join("")
    : `<div class="sm mut">当前没有可勾选的项目（请先接入并登记项目）。</div>`}</div>` : "";
  const presetBtns = ["offwork", "weekend", "always", "custom"].map(k =>
    `<button type="button" role="radio" aria-checked="${preset === k}" class="${preset === k ? "on" : ""}" data-sess="preset" data-val="${k}" ${dis}>${esc(SESS_PRESETS[k].label)}</button>`).join("");
  const winRows = d.windows.map((w, i) => {
    const allDay = w.start === "00:00" && w.end === "24:00";
    const daysHtml = SESS_DAYS.map(([n, lb]) =>
      `<button type="button" class="sess-day${w.days.includes(n) ? " on" : ""}" aria-pressed="${w.days.includes(n)}" data-sess="day" data-idx="${i}" data-day="${n}" ${dis}>${lb}</button>`).join("");
    return `<div class="sess-win">
      <div class="sess-days" role="group" aria-label="第 ${i + 1} 条时段星期">${daysHtml}</div>
      <div class="sess-times">
        <label class="sess-all sm"><input type="checkbox" data-sessall="${i}"${allDay ? " checked" : ""} ${dis}> 全天</label>
        ${allDay ? `<span class="sm mut">00:00 – 24:00</span>`
          : `<input type="time" class="ain sess-tin" aria-label="第 ${i + 1} 条开始时间" data-sesstime="${i}:start" value="${esc(w.start)}" ${dis}><span class="sm mut">至</span><input type="time" class="ain sess-tin" aria-label="第 ${i + 1} 条结束时间" data-sesstime="${i}:end" value="${esc(w.end === "24:00" ? "00:00" : w.end)}" ${dis}>`}
        <span class="sess-note">${sessWinNote(w)}</span>
        <span class="sp"></span>
        <button type="button" class="btn mini-btn" data-sess="rm-win" data-idx="${i}" ${dis}>删除</button>
      </div></div>`;
  }).join("");
  const yearsNote = hs.years?.length ? `已内置 ${hs.years.join("、")} 年中国法定节假日数据。` : "已内置中国法定节假日数据。";
  const schedArea = d.mode === "off" ? "" : `<div class="sess-block">
      <div class="field"><span>推送时段预设</span><div class="seg form-seg sess-seg" role="radiogroup" aria-label="推送时段预设">${presetBtns}</div>
        <div class="sm mut">${esc(SESS_PRESETS[preset].desc)}</div></div>
      <div class="field"><span>自定义时段（最多 ${SESS_MAX_WIN} 条，时区 ${esc(d.tz)}）</span>
        <div class="sess-wins">${winRows || '<div class="sm mut">当前无自定义时段（仅法定节假日允许时可留空）。</div>'}</div>
        <div class="row wrap" style="gap:8px;align-items:center;margin-top:4px">
          <button type="button" class="btn mini-btn" data-sess="add-win" ${d.windows.length >= SESS_MAX_WIN || ACC.busy ? "disabled" : ""}>+ 添加时段</button>
          <span class="sm mut">${d.windows.length} / ${SESS_MAX_WIN} 条</span>
        </div></div>
      <label class="rg-to sess-hol"><input type="checkbox" data-sesshol${d.cn_holidays ? " checked" : ""} ${dis}><span><b>跟随中国法定节假日与调休</b><div class="sm mut">法定节假日全天允许推送，调休补班日按工作日规则计算。${esc(yearsNote)}</div></span></label>
    </div>`;
  const saveDis = !P.set || ACC.busy ? "disabled" : "";
  return dSec("实验会话主动推送", `${statusBar}${holWarn}
    <div class="aform sess-form">
      <div class="field"><span>允许推送的项目</span><div class="seg form-seg" role="radiogroup" aria-label="允许推送的项目">${modeBtns}</div>
        <div class="sm mut">仅作用于实验会话主动发起的推送，不影响主机掉线、租期等系统运维告警；每项目 10 分钟冷却 1 条，24 小时上限 ${M.admin ? "100" : "30"} 条。</div>
        ${projPick}</div>
      ${schedArea}
      <div class="row wrap" style="gap:8px;align-items:center">
        <button type="button" class="btn pri" data-sess="save" ${saveDis}>${ACC.busy ? "保存中…" : "保存规则"}</button>
        ${dirty ? '<span class="sm mut">有未保存修改</span>' : ""}
        <span class="sm mut">只更新此卡片规则，不改动上方推送密钥；上方「测试推送」不受时段限制。</span>
      </div>
    </div>${accLine("sess")}`, helpTip("acc_sess_push"));
}
const PUSH_DEF_SERVERS = {bark: "https://api.day.app", ntfy: "https://ntfy.sh"};
function pushDraft(kind = POP?.kind || "bark") {
  if (!POP) return {key: "", secret: "", clear: false};
  POP.drafts ||= {bark: {key: "", secret: "", clear: false}, ntfy: {key: "", secret: "", clear: false}};
  const k = kind === "ntfy" ? "ntfy" : "bark";
  POP.drafts[k] ||= {key: "", secret: "", clear: false};
  return POP.drafts[k];
}
function pushBarkUrlHint(val, server) {
  const s = String(val || "").trim();
  if (!s) return "";
  const srv = String(server || PUSH_DEF_SERVERS.bark).replace(/\/+$/, "");
  if (/^https?:\/\//i.test(s)) {
    const low = s.toLowerCase(), pref = srv.toLowerCase() + "/";
    if (low.startsWith(pref)) return "检测到完整 Bark 链接：保存时将自动提取设备 key";
    return `注意：链接域名与当前生效地址（${srv}）不一致，保存将被拦截，请只填域名后的设备 key`;
  }
  if (/[\s/?#]/.test(s)) return "注意：设备 key 不能含 /、?、# 或空白，请只填域名后的随机字符段";
  return "";
}
function pushDraftInput(el) {
  if (POP?.k !== "acc-push") return;
  const field = el.dataset.pushf, k = POP.kind || "bark", dr = pushDraft(k);
  if (field === "key" || field === "secret") dr[field] = el.value;
  if (field === "key" && k === "bark") {
    const P = (ACC.me || ME)?.push || {};
    const srv = (P.set && P.kind === "bark" && P.server) ? P.server : PUSH_DEF_SERVERS.bark;
    const hintEl = document.getElementById("acpushhint");
    if (hintEl) hintEl.textContent = pushBarkUrlHint(el.value, srv);
  }
}
function pushCatToggle(catId, checked) {
  const M = ACC.me || ME, P = M?.push || {};
  if (!P.set || ACC.busy) return;
  const cur = new Set(P.mute || []);
  if (checked) cur.delete(catId); else cur.add(catId);
  const nextMute = [...cur];
  return accPost("push", {mute: nextMute}, "push", "me", j => syncMyPush(j.push || {...P, mute: nextMute}));
}
function pushSec(M) {
  const P = M.push || {}, name = M.name, open = popIs("acc-push", name), kind = POP?.kind === "ntfy" ? "ntfy" : "bark", bark = kind === "bark";
  const cats = Array.isArray(P.cats) && P.cats.length ? P.cats : pushCatsFor(!!M.admin);
  const sameSet = !!(P.set && P.kind === kind);
  const hasSecret = bark ? !!P.encrypted : !!P.token;
  const dr = open ? pushDraft(kind) : {key: "", secret: "", clear: false};
  const clearOn = !!(sameSet && hasSecret && dr.clear);
  const curSrv = (sameSet && P.server) ? P.server : PUSH_DEF_SERVERS[kind];
  const customSrvNote = sameSet && P.server && P.server !== PUSH_DEF_SERVERS[kind]
    ? `<div class="sm mut">当前自建地址 <code>${esc(P.server)}</code> 将自动保留。</div>` : "";
  const b = (act, title) => `<button class="btn" data-acc="${act}" ${ACC.busy ? "disabled" : ""}>${title}</button>`;
  const guideSteps = bark
    ? `<ol class="push-guide-ol">
        <li>在 iPhone App Store 下载 Bark App 并打开，允许通知权限；</li>
        <li>首页会显示类似 <code>https://api.day.app/AbCdEf123456/...</code> 的地址，<b>只复制域名后那一段随机字符（如 <code>AbCdEf123456</code>）</b>填到下方「推送密钥」（若误贴同服完整链接，保存时会自动提取设备 key）；</li>
        <li>下方「加密密钥」<b>一般直接留空即可</b>；如需端到端加密，在 Bark 顶部「推送加密」开启后把 16 / 24 / 32 位密钥贴过来。</li>
      </ol>`
    : `<ol class="push-guide-ol">
        <li>安卓 / 多端安装 <b>ntfy App</b>，点右下角 <code>+</code> 订阅一个<b>不易被猜到的随机主题名</b>（如 <code>labmon-alice-9x4k</code>）；</li>
        <li>把<b>完全相同的主题名</b>填到下方「主题」框；</li>
        <li>使用官方公开服（<code>ntfy.sh</code>）时，「访问令牌」<b>留空即可</b>（仅自建鉴权服才需要填）。</li>
      </ol>`;
  const guide = `<div class="push-guide" data-push-guide="${bark ? "bark" : "ntfy"}">
    <div class="push-guide-hd"><b>${bark ? "Bark 拿值步骤（iOS）" : "ntfy 拿值步骤（安卓 / 多端）"}</b>
      <a class="push-guide-more" href="${esc(DH.help("faq"))}" data-help-go="faq" data-help-deep="push">查看图文配置步骤 →</a></div>
    ${guideSteps}
  </div>`;
  const keyPh = sameSet ? "已保存，留空保持不变" : bark ? "只填域名后那段 key，如 AbCdEf123456" : "填入与 App 相同的随机主题名，如 labmon-alice-9x4k";
  const secPh = clearOn ? "已勾选清除，保存后将移除" : sameSet ? (hasSecret ? "已保存，留空保持不变" : "未设置，留空即可") : bark ? "日常可留空；开启加密时填 16 / 24 / 32 位密钥" : "公开服 ntfy.sh 留空即可；自建鉴权服选填";
  const clearBox = sameSet && hasSecret
    ? `<label class="pop-ck"><input type="checkbox" data-pushclear${clearOn ? " checked" : ""} ${ACC.busy ? "disabled" : ""}><span>${bark ? "清除已保存的加密密钥（改为明文推送）" : "清除已保存的访问令牌"}</span></label>` : "";
  const urlHint = bark ? pushBarkUrlHint(dr.key, curSrv) : "";
  const edit = popConfirm(b("push", P.set ? "更换推送配置" : "设置推送"), open, open ? `<div class="aform acc-pop-form push-pop-form">
    <div class="field"><span>推送方式</span><div class="seg form-seg" role="radiogroup" aria-label="推送方式">
      <button type="button" role="radio" aria-checked="${bark}" class="${bark ? "on" : ""}" data-pushkind="bark">Bark</button>
      <button type="button" role="radio" aria-checked="${!bark}" class="${!bark ? "on" : ""}" data-pushkind="ntfy">ntfy</button>
    </div></div>
    ${guide}
    <label>${bark ? "推送密钥（必填）" : "主题（必填）"}<input id="acpushkey" class="ain" type="password" data-pushf="key" value="${esc(dr.key || "")}" placeholder="${esc(keyPh)}" autocomplete="off"></label>
    ${bark ? `<div class="sm mut push-url-hint" id="acpushhint">${esc(urlHint)}</div>` : ""}
    <label>${bark ? "加密密钥（可选，一般留空）" : "访问令牌（可选，公开服留空）"}<input id="acpushsecret" class="ain" type="password" data-pushf="secret" value="${esc(clearOn ? "" : (dr.secret || ""))}" placeholder="${esc(secPh)}" autocomplete="off" ${clearOn ? "disabled" : ""}></label>
    ${clearBox}${customSrvNote}
    <p class="sm mut">保存后可点「测试推送」验证手机能否收到（测试推送不受类别开关静音影响）。</p></div>
    ${accLine("pop")}` : "", accGo("pushgo", name, "保存"), true);
  const rm = P.set || P.error ? popConfirm(b("pushrm", "删除推送配置"), popIs("acc-pushrm", name),
    `<div class="rn-note">删除这份配置后，看板停止向这个目标推送。</div>${accLine("pop")}`, accGo("pushrmgo", name, "删除", true)) : "";
  const mutedSet = new Set(P.mute || []);
  const mutedNames = (P.mute || []).map(id => cats.find(c => c.id === id)?.label || id);
  const catCard = P.set ? `<div class="push-cats">
    <div class="push-cats-hd"><b>接收推送类别</b><span class="sm mut">${mutedNames.length ? `已关闭类别：${mutedNames.map(esc).join("、")}` : "已开启全部可选推送类别"}</span></div>
    <div class="rg-tos">${cats.map(c =>
      `<label class="rg-to"><input type="checkbox" data-pushcat="${esc(c.id)}"${!mutedSet.has(c.id) ? " checked" : ""} ${ACC.busy ? "disabled" : ""}><span><b>${esc(c.label)}</b><div class="sm mut">${esc(c.desc)}</div></span></label>`).join("")}</div>
  </div>` : `<div class="sm mut" style="margin-top:6px">配置推送通道后，可在此直接开关各类推送通知。</div>`;
  const sessOffNudge = P.set && sessModeOf(P) === "off"
    ? `<div class="sess-nudge${ACC.msg?.k === "push" ? " hi" : ""}" role="status">
        <div class="sess-nudge-txt"><b>顺手开启「实验会话主动推送」？</b><span class="sm mut">下方开关当前为关闭，AI 遇阻塞或需你确认时不会发手机提醒。</span></div>
        <div class="row wrap sess-nudge-acts">
          <button type="button" class="btn pri mini-btn" data-sess="quick-all" data-preset="offwork" ${ACC.busy ? "disabled" : ""}>一键开启全部本人项目（非工作时间）</button>
          <button type="button" class="btn mini-btn" data-sess="quick-all" data-preset="always" ${ACC.busy ? "disabled" : ""}>全天开启</button>
        </div></div>` : "";
  return dSec("推送", `<div class="row wrap account-push"><span class="account-target">${P.set ? esc(P.target) : "还没设置推送"}</span>
    ${edit}${P.set ? b("pushtest", "测试推送") : ""}${rm}</div>${catCard}${P.error ? `<div class="rn-err">${esc(P.error)}</div>` : ""}${accLine("push")}${sessOffNudge}`, helpTip("acc_push"));
}
function recentPushSec(M) {
  const f = {cat: "notify", to: M.name};
  const note = `<span class="sm mut">最近 5 条发给本账号的推送（保留 30 天）</span>`;
  return dSec("最近推送", recSlice(f, 5, "最近还没有推给你的记录。", {
    hideTo: true,
    hideHost: true,
    moreHref: "#/log?cat=notify",
    moreLabel: "查看全部 →",
  }), note);
}
const CLI_REPO_RAW = "https://raw.githubusercontent.com/SmallSpider0/labmon-open/main";
function clientInstallCmd(base, os = "unix", opts = {}) {
  const norm = u => String(u || "").trim().replace(/\/+$/, "");
  const b = norm(base);
  const pub = norm(opts?.publicUrl);
  const ca = String(opts?.caFile || "").trim();
  const addPub = pub && (!b || pub.toLowerCase() !== b.toLowerCase());
  if (os === "win") {
    let cmd = `& ([scriptblock]::Create((irm ${CLI_REPO_RAW}/install.ps1).TrimStart([char]0xFEFF))) -Url "${b}"`;
    if (addPub) cmd += ` -PublicUrl "${pub}"`;
    if (ca) cmd += ` -CaFile "${ca}"`;
    return cmd;
  }
  let cmd = `curl -fsSL ${CLI_REPO_RAW}/install.sh | bash -s -- --url "${b}"`;
  if (addPub) cmd += ` --public-url "${pub}"`;
  if (ca) cmd += ` --ca-file "${ca}"`;
  return cmd;
}
// 接入主机 AI 提示词选项定义（#690 U3b、#754）：精简为「个人电脑 / 外部服务器（临时租借 | 固定服务器）」，全站唯一真相源
const AI_HOST_GROUPS = [
  {id: "personal", label: "个人电脑"},
  {id: "server", label: "外部服务器"},
];
const AI_SERVER_TYPES = [
  {id: "server_temp", label: "临时租借（默认）"},
  {id: "server_fixed", label: "固定服务器"},
];
const AI_HOST_SCENES = {
  personal: {id: "personal", desc: "个人 Mac / Windows / Linux / WSL2：AI 会逐项确认系统、防卡顿上限与工作目录，默认走免开入站 SSH 的出站 Agent。"},
  server_temp: {id: "server_temp", desc: "临时租借的外部服务器：AI 会逐项确认连通方式（SSH 公钥授权或出站 Agent）、租期到期时间与工作目录，并自动开启临期保护。"},
  server_fixed: {id: "server_fixed", desc: "长期固定使用的外部服务器：AI 会逐项确认连通方式、是否属实验室共享盘主机以及工作目录与资源上限。"},
};
const _boardBaseUrl = () => typeof location !== "undefined" ? new URL(".", location.href).href : "";
// 向用户提问确认时的跨客户端可点击选择题工具引导（#842）：aiOnboardPrompt 的 setup / project / host 共用唯一短句
const AI_QA_TOOL_HINT = "向我提问确认时，若当前客户端提供可点击选择题工具（如 Antigravity 的 `ask_question`、Claude Code 的 `AskUserQuestion`、Codex 的 `request_user_input`），请直接调用该工具弹出选项让我点选（推荐项放第一位），避免只发大段纯文本问题列表；若无此类 GUI 工具（如纯终端 CLI），再退回简短编号文字提问。";

// 复制给 AI 的统一提示词生成函数（#655、#690 U3b、#754、#822、#842）：全站唯一实现，按 opts.kind 覆盖上手安装（setup）、接入主机（host）与登记新项目（project）；
// 绝不附带口令、设置码、令牌或私钥，具体执行细节以 lab-experiments skill 为准
function aiOnboardPrompt(base, entry, opts = {}) {
  const b = String(base || "").trim().replace(/\/+$/, "");
  const lanUrl = String(opts?.lanUrl || "").trim().replace(/\/+$/, "");
  const pubUrl = String(opts?.publicUrl || "").trim().replace(/\/+$/, "");
  const hasDual = !!(lanUrl && pubUrl && lanUrl !== pubUrl);
  const urlPart = hasDual
    ? `（看板内网：${lanUrl}；公网：${pubUrl}）`
    : (b ? `（看板地址：${b}）` : "");
  const peerLan = lanUrl || String(opts?.peerBase || "").trim().replace(/\/+$/, "");
  const hasCa = opts?.hasCa != null
    ? (!!opts.hasCa && (entry !== "public" || /^https:\/\//i.test(peerLan)))
    : (entry !== "public");
  const caPart = hasCa ? "；内网自签 HTTPS 时请先让我在已登录浏览器下载本地 CA 公钥证书（labmon-ca.crt），再通过 --ca-file / -CaFile 传入（勿在未登录终端直接 curl 看板下载）" : "";
  const caBrowserExtra = (opts?.lanUrl || opts?.publicUrl || opts?.hasCa != null) && hasCa
    ? "（首次在浏览器打开内网看板若遇自签 HTTPS 安全警告，点「高级 → 继续访问」即可）" : "";
  const kind = opts?.kind || "setup";

  if (kind === "project") {
    return [
      `请帮我把当前目录的科研项目接入 labmon 看板${urlPart}：`,
      "",
      "1. 检查客户端：确认本机已安装并登录 `labmon`（未安装先装好并提示我本人运行 `labmon login`，绝不要向我索要口令、设置码、令牌或私钥）；读已安装的 `lab-experiments` skill（SKILL.md）。",
      `2. 查看可用算力：运行 \`labmon host list\` 查看我可用的服务器、共有算力池与个人主机，按项目需求与我确认目标算力及目录位置。${AI_QA_TOOL_HINT}`,
      "3. 登记项目：按 skill 为当前项目生成并同步配置与任务清单（由命令行登记到看板，不在网页手动建项目），随后运行 `labmon check` 校验配置、主机与盘路径无误。",
      "4. 规范跑实验：后续实验全部按 skill 经 labmon 排队并用 `labmon wait` 盯进度，不再绕过 labmon 直接上卡。",
    ].join("\n");
  }

  if (kind === "host") {
    const scene = Object.prototype.hasOwnProperty.call(AI_HOST_SCENES, opts?.scene) ? opts.scene : "auto";
    const sceneQuestions = {
      auto: "请先问清楚我要接入的是「个人电脑」还是「外部服务器（临时租借 / 固定服务器）」，再按机器类型逐项交互式向我提问确认连通方式（免开入站 SSH 的出站 Agent 或 SSH 零私钥公钥授权）、租期到期时间（`--until`）或防卡顿资源上限、以及工作目录（WSL2 放在 Linux ext4 盘）。",
      personal: "目标机器是我的个人电脑。请先逐项向我交互式提问确认（不要让我一次性手填所有参数）：① 操作系统（Mac / Windows / Linux / WSL2）；② 是否需要配置防卡顿 CPU/内存/显存上限；③ 工作目录（WSL2 放在 Linux ext4 盘，不要放 `/mnt/c` 等 Windows 9p 盘）。确认后默认采用免开入站 SSH 的出站 HTTPS Agent（`labmon host add --transport agent`）完成接入。",
      server_temp: "目标机器是临时租借的外部服务器。请先逐项向我交互式提问确认（不要让我一次性手填所有参数）：① 连通方式（SSH 零私钥专用 Ed25519 公钥授权，或免开入站 SSH 的出站 Agent）；② 租期到期时间（登记 `--until` 开启临期提醒与到期前不放跑不完长任务的截止准入）；③ 工作目录。确认后再执行接入。",
      server_fixed: "目标机器是长期使用的固定外部服务器。请先逐项向我交互式提问确认（不要让我一次性手填所有参数）：① 连通方式（SSH 零私钥专用 Ed25519 公钥授权，或免开入站 SSH 的出站 Agent）；② 是否属于实验室共享盘主机（若需并入共享域或共有算力池，请提示由管理员在看板配置，出站 Agent 主机不可入池）；③ 工作目录与资源上限。确认后再执行接入。",
    }[scene];
    return [
      `请帮我把一台算力主机接入 labmon 看板${urlPart}：`,
      "",
      "1. 确认环境：检查本机 `labmon --version` 与 `labmon skill status`（未安装或未登录时先帮我安装" + caPart + "，并停下来让我本人在终端运行 `labmon login`）。读已安装的 `lab-experiments` skill（SKILL.md）。",
      `2. 交互式确认信息：${sceneQuestions}${AI_QA_TOOL_HINT}`,
      "3. 自动完成接入与自检：全部确认后，按 skill 与 `labmon host` 命令自动完成主机接入、连通测试与 worker 拉起，确认 `labmon host list` 中状态正常。",
      "4. 安全边界：绝不要向我索要看板口令、设置码、令牌或任何 SSH 私钥（我会自己保留私钥并在终端完成授权）。",
    ].join("\n");
  }

  const extraBits = [];
  const pools = Array.isArray(opts?.pools) ? opts.pools.filter(Boolean) : [];
  const hosts = Array.isArray(opts?.hosts) ? opts.hosts.filter(Boolean) : [];
  const rps = Array.isArray(opts?.rootPrefixes) ? opts.rootPrefixes.filter(x => x?.prefix) : [];
  if (pools.length) extraBits.push(`已开通共有算力池：${pools.join("、")}`);
  if (hosts.length) extraBits.push(`已分配主机：${hosts.join("、")}`);
  if (rps.length) extraBits.push(`目录围栏：${rps.map(r => `${r.label || r.target} 限 ${r.prefix}${r.require_child ? "/<项目>/" : "/"}`).join("；")}`);
  const sshAlias = String(opts?.sshAlias || "").trim();
  const sshNote = sshAlias
    ? `上传代码可用我本机已配好的 SSH 别名 \`${sshAlias}\`（私钥留在本机，绝不发给你）。`
    : "需要上传代码用的 SSH 地址时问我（我只给地址，私钥留在本机）。";
  const scopeNote = extraBits.length ? `（${extraBits.join("；")}）` : "";
  return [
    `请帮我在这台电脑上安装 labmon，并用它接入当前项目${urlPart}：`,
    "",
    "1. 安装：按当前操作系统（macOS / Linux / Windows），从 https://github.com/SmallSpider0/labmon-open 把 labmon 装进独立虚拟环境，配置上面的看板地址" + caPart + caBrowserExtra + "，并同步 lab-experiments skill；确认 `labmon --version` 和 `labmon skill status` 正常。",
    "2. 停下来让我登录：提示我本人在终端运行 `labmon login`。绝不要向我索要看板口令、设置码、令牌或任何私钥，我也不会发给你。",
    `3. 接入项目：我登录后，读已安装的 \`lab-experiments\` skill（SKILL.md），运行 \`labmon host list\` 看我能用的服务器和共有算力池${scopeNote}，再按 skill 接入当前项目。代码怎么上传、任务交到哪里都以 skill 为准；${sshNote}${AI_QA_TOOL_HINT}`,
    "4. 以后只经 labmon 跑实验：清理项目里原有的直连 SSH 跑实验脚本、`nohup`/`tmux` 后台跑法、自管 GPU 保活脚本和相关旧说明；之后所有实验按 skill 经 labmon 排队，不再绕过 labmon 直接上卡。命令行提示客户端或 skill 落后时，自己运行 `labmon update`。",
  ].join("\n");
}

// 统一 AI 提示词展示外壳（#690 U3b、#754）：接入主机抽屉、首页引导、新建项目抽屉与「我的 → 账号与安装」共用
function aiPromptBox({prompt, copyLabel = "复制给 AI 的提示词", previewLabel = "预览提示词（不含口令、令牌或私钥）",
  desc = "", scenes = null, activeScene = "", sceneAttr = "", sceneLabel = "接入场景",
  subScenes = null, activeSubScene = "", subSceneAttr = "", subSceneLabel = "",
  previewOpen = true, extraActs = "", footHtml = "", showCopy = true, showNever = true} = {}) {
  const sceneHtml = Array.isArray(scenes) && scenes.length
    ? `<div class="seg form-seg ai-scenes" role="radiogroup" aria-label="${esc(sceneLabel)}">${scenes.map(s =>
        `<button type="button" role="radio" aria-checked="${s.id === activeScene}" class="${s.id === activeScene ? "on" : ""}" ${sceneAttr}="${esc(s.id)}">${esc(s.label)}</button>`
      ).join("")}</div>` : "";
  const subSceneHtml = Array.isArray(subScenes) && subScenes.length
    ? `<div class="ai-subwrap">${subSceneLabel ? `<span class="ai-sublbl">${esc(subSceneLabel)}</span>` : ""}<div class="seg form-seg ai-subscenes" role="radiogroup" aria-label="${esc(subSceneLabel || "服务器类型")}">${subScenes.map(s =>
        `<button type="button" role="radio" aria-checked="${s.id === activeSubScene}" class="${s.id === activeSubScene ? "on" : ""}" ${subSceneAttr}="${esc(s.id)}">${esc(s.label)}</button>`
      ).join("")}</div></div>` : "";
  const preHtml = previewOpen
    ? `<pre class="account-ai-pre">${esc(prompt)}</pre>`
    : `<details class="dfold account-ai-preview"><summary class="sm mut">${esc(previewLabel)}</summary><pre class="account-ai-pre">${esc(prompt)}</pre></details>`;
  const actsHtml = (showCopy || extraActs)
    ? `<div class="row wrap ai-acts">${showCopy ? `<button type="button" class="btn pri mini-btn" data-copy="${esc(prompt)}">${esc(copyLabel)}</button>` : ""}${extraActs}</div>` : "";
  return `<div class="ai-box">${sceneHtml}${subSceneHtml}${desc ? `<p class="sm mut ai-desc">${esc(desc)}</p>` : ""}${preHtml}${actsHtml}${showNever ? `<p class="sm mut ai-never">${esc(ONBOARD.never)}</p>` : ""}${footHtml}</div>`;
}
function clientSec(M) {
  const norm = u => String(u || "").trim().replace(/\/+$/, "");
  const base = _boardBaseUrl();
  const urls = guideBoardUrls(null, {me: M});
  const primaryUrl = urls.primary;
  const publicUrl = urls.dual ? urls.pubUrl : "";
  const os = ACC.cliOs || (typeof navigator !== "undefined" && /Windows/i.test(navigator.userAgent || "") ? "win" : "unix");
  const showCa = (M.entry !== "public" && M.has_ca !== false) ||
    (M.entry === "public" && /^https:\/\//i.test(urls.lanUrl) && M.has_ca === true);
  const defaultCa = showCa ? (os === "win" ? "~\\Downloads\\labmon-ca.crt" : "~/Downloads/labmon-ca.crt") : "";
  const cmd = clientInstallCmd(primaryUrl, os, {publicUrl, caFile: defaultCa});
  const offlineUrl = `api/client/install.sh?base=${encodeURIComponent(base)}`;
  const prompt = aiOnboardPrompt(urls.primary, M.entry, {hasCa: urls.hasCa, lanUrl: urls.lanUrl, publicUrl: urls.pubUrl});
  const osSeg = `<div class="seg form-seg" role="radiogroup" aria-label="客户端操作系统">
    <button type="button" role="radio" aria-checked="${os === "unix"}" class="${os === "unix" ? "on" : ""}" data-acc="cli-os" data-os="unix">macOS / Linux</button>
    <button type="button" role="radio" aria-checked="${os === "win"}" class="${os === "win" ? "on" : ""}" data-acc="cli-os" data-os="win">Windows</button>
  </div>`;
  const caBlock = showCa ? `<div class="row wrap" style="gap:8px;align-items:center">
      <a class="btn mini-btn" href="api/client/ca.crt" download="labmon-ca.crt">下载内网 CA 证书（ca.crt）</a>
      <span class="sm mut">内网自签 HTTPS 请先在当前已登录浏览器下载 <code>labmon-ca.crt</code>（默认保存至 <code>${esc(defaultCa)}</code>），再运行下方命令；若保存路径不同，请替换 <code>${os === "win" ? "-CaFile" : "--ca-file"}</code> 后的路径。</span>
    </div>` : "";
  const pNorm = norm(primaryUrl), pubNorm = norm(publicUrl);
  const addPub = pubNorm && (!pNorm || pubNorm.toLowerCase() !== pNorm.toLowerCase());
  const winLocalCmd = `powershell -ExecutionPolicy Bypass -File .\\install.ps1 -Url "${pNorm}"${addPub ? ` -PublicUrl "${pubNorm}"` : ""}${defaultCa ? ` -CaFile "${defaultCa}"` : ""}`;
  const offlineBlock = os === "win"
    ? `<div class="sm mut">无 GitHub 或受限网络时，可下载仓库中的 <code>install.ps1</code> 到本机后在 PowerShell 运行：<code>${esc(winLocalCmd)}</code>（也可加 <code>-Repo &lt;本地仓库目录&gt;</code> 离线安装）。</div>`
    : `<div class="row wrap" style="gap:8px;align-items:center">
        <a class="btn mini-btn" href="${esc(offlineUrl)}" download="labmon-install.sh">下载离线安装脚本</a>
        <span class="sm mut">内嵌完整 wheel 与配置，下载后执行 <code>sh ~/Downloads/labmon-install.sh</code>。</span>
      </div>`;
  const body = `<div class="account-install">
    <div class="cli-block">
      <div class="cli-hd"><b>发给 AI 自动装</b><span class="badge b-ok">推荐</span><span class="sm mut">复制到 Claude Code / Codex / Cursor 等 AI 助手自动完成安装与上手</span></div>
      ${aiPromptBox({prompt, copyLabel: "复制给 AI 的上手指令", previewLabel: "预览发给 AI 的上手指令（不含口令或令牌）", previewOpen: false, showNever: false})}
    </div>
    <div class="cli-block">
      <div class="cli-hd"><b>手动安装</b>${osSeg}</div>
      ${caBlock}
      <div class="account-command"><code tabindex="0" aria-label="安装命令">${esc(cmd)}</code><button type="button" class="btn mini-btn" data-copy="${esc(cmd)}">复制命令</button></div>
      <p class="sm mut">安装完成后在终端运行 <code>labmon login</code>；后续新装 AI 客户端可运行 <code>labmon skill sync</code>，升级用 <code>labmon update</code>。</p>
      <details class="dfold account-ai-preview">
        <summary class="sm mut">无 GitHub / 离线环境备用</summary>
        <div class="cli-extra">
          ${offlineBlock}
        </div>
      </details>
    </div>
  </div>`;
  return dSec("命令行", body,
    `${helpTip("acc_cli")}${M.commit ? `<span class="sm mut" ${tip(`看板版本 ${M.commit.slice(0, 7)}`)}>客户端工具</span>` : ""}`);
}
// 「我的 Colab」摘要徽标、近期用量与唯一主体渲染（#281、#288、#386、#395、#448、#468、#736、#742、#775）：总览右侧抽屉（#/colab）与「主机 → Colab」（#/hosts/colab）共用同一份实现与交互
const colabHasData = c => !!(c && (c.balance != null || c.rate != null || (c.active != null && c.active > 0) || c.updated != null || c.expire_at || c.subscription || (c.drive && (c.drive.total_gb != null || c.drive.used_gb != null || c.drive.trash_gb != null || c.drive.free_gb != null))));
function colabSummaryParts(M) {
  const C = M?.colab || {};
  const liveColabs = (D.hosts || []).filter(h => isEphemeralHost(h) && h.worker_up);
  const active = colabHasData(C) || liveColabs.length > 0;
  const stale = colabSyncStale(C);
  const parts = [
    C.balance != null ? `剩 ${C.balance} CU` : "",
    !stale && C.rate != null ? `${C.rate} CU/hr` : "",
    stale ? "快照已过时" : "",
    liveColabs.length ? `在线 ${liveColabs.length} 台` : "",
  ].filter(Boolean);
  if (!parts.length) parts.push("尚未同步余额");
  return {active, liveColabs, parts, stale};
}
const COLAB_USAGE_TTL_MS = 60000;
async function colabUsageLoad(days = 7) {
  const d = Number(days) === 30 ? 30 : 7;
  const seq = ++ACC.colabUsageReq;
  ACC.colabUsageLoad = true;
  ACC.colabUsageErr = null;
  let unchanged = false;
  try {
    const res = await etagFetch(`api/ephemeral/usage?days=${d}`, `ephemeral:usage:${d}`, {retry: true});
    if (seq !== ACC.colabUsageReq) return;
    if (res.notModified) {
      unchanged = true;
    } else {
      ACC.colabUsage = res.body;
    }
    ACC.colabUsageAt = {days: d, ts: Date.now()};
    ACC.colabUsageErr = null;
  } catch (e) {
    if (seq !== ACC.colabUsageReq) return;
    ACC.colabUsageAt = {days: d, ts: Date.now()};
    ACC.colabUsageErr = "读取近期用量失败：" + (e.message || e);
  }
  ACC.colabUsageLoad = false;
  if (!unchanged) render(false);
}
const colabNum = v => {
  const n = Number(v);
  if (!Number.isFinite(n) || n <= 0) return "0";
  return n >= 100 ? String(Math.round(n)) : n >= 10 ? n.toFixed(1).replace(/\.0$/, "") : n.toFixed(2).replace(/\.?0+$/, "");
};
function colabUsageChart(daily, days) {
  const n = Math.max(daily.length, 1);
  const maxH = Math.max(...daily.map(x => Number(x.gpu_hours) || 0), 0);
  if (maxH <= 0) return "";
  const dense = days > 7 || n > 10;
  const step = n > 20 ? 5 : 3;
  const stepMob = Math.max(step * 2, Math.ceil(Math.max(n - 1, 1) / 3));
  const cols = daily.map((x, i) => {
    const gh = Number(x.gpu_hours) || 0;
    const cu = Number(x.cu) || 0;
    const unr = Number(x.unrated_hours) || 0;
    const jobs = Number(x.jobs) || 0;
    const pct = gh > 0 ? Math.max(3, Math.round((gh / maxH) * 1000) / 10) : 0;
    const tipParts = [`${x.date || x.label || ""}`];
    tipParts.push(`${colabNum(gh)} 卡·时`);
    if (cu > 0) tipParts.push(`约 ${colabNum(cu)} CU`);
    if (unr > 0) tipParts.push(`另 ${colabNum(unr)} 卡·时未计入速率`);
    tipParts.push(`${jobs} 个任务`);
    const unratedCls = gh > 0 && cu <= 0 && unr > 0 ? " unrated" : "";
    const showLbl = !dense || i === 0 || i === n - 1 || (i % step === 0 && n - 1 - i >= step);
    const keepMob = !dense || i === 0 || i === n - 1 || (i % stepMob === 0 && n - 1 - i >= Math.ceil(stepMob * 0.6));
    const edgeCls = i === 0 ? " edge-l" : i === n - 1 ? " edge-r" : "";
    const mobCls = showLbl && !keepMob ? " colab-lbl-dsk" : "";
    return `<div class="colab-bar-col" ${tip(tipParts.join(" · "))}>
      <div class="colab-bar-track">${pct > 0 ? `<span class="colab-bar-fill${unratedCls}" style="height:${pct}%"></span>` : ""}</div>
      <div class="colab-bar-lbl">${showLbl ? `<span class="colab-bar-txt${edgeCls}${mobCls}">${esc(x.label || "")}</span>` : ""}</div>
    </div>`;
  }).join("");
  return `<div class="colab-usage-chart" role="img" aria-label="近 ${days} 天每日临时实例卡时柱状图">
    <div class="colab-chart-hd"><span>每日卡·时</span><span>峰值 ${esc(colabNum(maxH))} 卡·时</span></div>
    <div class="colab-chart-plot${dense ? " dense" : ""}">${cols}</div>
  </div>`;
}
function colabUsageSec(opts = {}) {
  const days = ACC.colabUsageDays === 30 ? 30 : 7;
  const at = ACC.colabUsageAt;
  const stale = !at || at.days !== days
    || (Date.now() - at.ts >= COLAB_USAGE_TTL_MS);
  if (LIVE && ME && !ACC.colabUsageLoad && stale) colabUsageLoad(days);
  const U = (ACC.colabUsage && Number(ACC.colabUsage.days) === days)
    ? ACC.colabUsage
    : (!LIVE && D.ephemeral_usage ? D.ephemeral_usage : null);
  const seg = `<div class="seg" role="radiogroup" aria-label="统计周期">${[7, 30].map(d =>
    `<button type="button" role="radio" aria-checked="${days === d}" class="${days === d ? "on" : ""}" data-acc="colab-days" data-days="${d}">近 ${d} 天</button>`).join("")}</div>`;
  let body = "";
  if (ACC.colabUsageErr && !U) {
    body = `<div class="rn-err">${esc(ACC.colabUsageErr)} <button type="button" class="lnk" data-acc="colab-usage-reload">重试</button></div>`;
  } else if (!U) {
    body = `<div class="sm mut">${ACC.colabUsageLoad ? "正在读取近期用量…" : `近 ${days} 天还没有临时实例运行记录。`}</div>`;
  } else {
    const errInline = ACC.colabUsageErr ? `<div class="rn-err">${esc(ACC.colabUsageErr)} <button type="button" class="lnk" data-acc="colab-usage-reload">重试</button></div>` : "";
    const totalH = Number(U.total_gpu_hours) || 0;
    const totalCu = Number(U.total_cu) || 0;
    const unrH = Number(U.unrated_hours) || 0;
    const jDone = Number(U.jobs_done) || 0, jFail = Number(U.jobs_failed) || 0, jRun = Number(U.jobs_running) || 0;
    const jTotal = jDone + jFail + jRun;
    const specs = Array.isArray(U.specs) ? U.specs : [];
    const daily = Array.isArray(U.daily) ? U.daily : [];
    if (totalH <= 0 && jTotal === 0 && !specs.length) {
      body = `${errInline}<div class="sm mut">近 ${U.days || days} 天还没有临时实例运行记录。</div>`;
    } else {
      const cuSub = unrH > 0 ? `<span class="sm mut">（另 ${colabNum(unrH)} 卡·时未计入速率）</span>` : "";
      const cuVal = (totalCu > 0 || unrH <= 0)
        ? `<b>${colabNum(totalCu)}</b> CU${cuSub}`
        : `<span class="mut">速率未记</span>${cuSub}`;
      const jobParts = [`完成 ${jDone}`];
      if (jFail > 0) jobParts.push(`失败 ${jFail}`);
      if (jRun > 0) jobParts.push(`运行中 ${jRun}`);
      const kpis = `<div class="colab-usage-kpis sm">
        <span class="colab-stat">总运行 <b>${colabNum(totalH)}</b> 卡·时</span>
        <span class="colab-stat">估算消耗 ${cuVal}</span>
        <span class="colab-stat">任务 <b>${jTotal}</b>（${jobParts.join(" / ")}）</span>
        <span class="colab-stat">实例运行 <b>${colabNum(U.total_hours)}</b> 小时</span>
        <span class="colab-stat">规格 <b>${specs.length}</b> 种</span>
      </div>`;
      const chart = colabUsageChart(daily, U.days || days);
      // 明细按规格一行（#677）：抢卡随机分配、关掉的开不回来，按实例名列没有回看价值；下一行列各项目用了多久、多少 CU
      const cuTxt = (cu, unr) => cu > 0 ? (unr > 0 ? `约 ${colabNum(cu)} CU（另 ${colabNum(unr)} 小时未计速率）` : `约 ${colabNum(cu)} CU`)
        : (unr > 0 ? "速率未记" : "0 CU");
      const specRows = specs.length ? `<div class="ulist colab-usage-specs">${specs.map(x => {
        const jDoneX = Number(x.jobs_done) || 0, xFail = Number(x.jobs_failed) || 0, xRun = Number(x.jobs_running) || 0;
        const xJobDetail = [xFail > 0 ? `${xFail} 失败` : "", xRun > 0 ? `${xRun} 运行中` : ""].filter(Boolean).join("、");
        const gh = Number(x.gpu_hours) || 0;
        const onl = Number(x.online) || 0;
        const projs = (x.projects || []).map(p => {
          const pn = visibleProject(p.id) ? `<a href="#/p/${encodeURIComponent(p.id)}">${esc(p.id)}</a>` : esc(p.id);
          return `<span class="nw">${pn} ${colabNum(p.hours)} 小时 · ${esc(cuTxt(Number(p.cu) || 0, Number(p.unrated_hours) || 0))}</span>`;
        }).join("；");
        return `<div class="urow sm-row"><div class="u">${icon("cloud")}<div class="t">
          <b>${esc(x.spec || "未知规格")}</b>${onl ? ` <span class="badge b-ok">在线 ${onl} 台</span>` : ""}
          <div class="sm">${colabNum(x.hours)} 小时${gh > 0 ? ` · ${colabNum(gh)} 卡·时` : ""} · ${esc(cuTxt(Number(x.cu) || 0, Number(x.unrated_hours) || 0))} · ${jDoneX + xFail + xRun} 个任务${xJobDetail ? `（${xJobDetail}）` : ""}${x.last_active ? ` · 最近 ${tsNear(x.last_active)}` : ""}</div>
          ${projs ? `<div class="sm mut">${projs}</div>` : ""}
        </div></div></div>`;
      }).join("")}</div>` : "";
      body = `${errInline}${kpis}${chart}${specRows}`;
    }
  }
  if (opts.card) {
    return `<section class="card colab-usage-card">
      <div class="chd wrap"><b>近期使用情况</b>${helpTip("colab_usage")}<span class="sm mut">每日卡·时与按规格的用量</span><span class="sp"></span>${seg}</div>
      ${body}
    </section>`;
  }
  return `<div class="colab-usage" style="border-top:1px solid var(--line);padding-top:8px">
    <div class="row wrap" style="gap:8px;align-items:center;margin-bottom:6px"><b class="sm">近期使用情况</b>${helpTip("colab_usage")}<span class="sp"></span>${seg}</div>
    ${body}
  </div>`;
}
function colabLotsHtml(C, now) {
  const lots = Array.isArray(C.lots) ? C.lots : [];
  if (!lots.length || (!C.subscription && lots.length <= 1)) return "";
  const items = lots.map(x => {
    const src = x.sub && x.grant_date ? `${esc(x.grant_date)} 发放` : (x.pre ? "额外/记账前" : "批次账");
    let expTxt = '<span class="mut">到期日未填</span>';
    if (x.exp_date) {
      const days = x.exp != null ? Math.floor((x.exp - now) / 86400) : null;
      const cls = days != null && days <= 0 ? "color:var(--bad);font-weight:600" : (days != null && days <= 3 ? "color:var(--warn);font-weight:600" : "");
      const left = days == null ? "" : (days < 0 ? `（已过期 ${-days} 天）` : (days === 0 ? "（今日到期）" : `（剩 ${days} 天）`));
      expTxt = `<span${cls ? ` style="${cls}"` : ""}>${esc(x.exp_date)} 到期${left}</span>`;
    }
    return `<span class="colab-lot-item"><span class="mut">${src}</span> · <b>${esc(String(x.cu))} CU</b> · ${expTxt}</span>`;
  }).join("");
  return `<div class="colab-lots sm"><span class="colab-lots-lbl mut">按 FIFO 消耗顺序：</span><div class="colab-lots-list">${items}</div></div>`;
}
function colabSubSec(C) {
  const sub = C.subscription || null;
  if (!ACC.colabSubEdit) {
    if (sub) {
      const sd = sub.start_date ? ` · 首期 ${esc(sub.start_date)}` : "";
      return `<div class="colab-sub-box sm">
        <div class="colab-sub-hd">
          <span>按月度订阅推算：每月 <b>${esc(String(sub.grant_day))}</b> 日发放 <b>${esc(String(sub.monthly_cu))}</b> CU${sd}</span>
          <span class="colab-sub-acts">
            <button type="button" class="btn mini-btn" data-acc="colab-sub-toggle" ${ACC.busy ? "disabled" : ""}>修改</button>
            <button type="button" class="btn mini-btn" data-acc="colab-sub-clear" ${ACC.busy ? "disabled" : ""}>清除</button>
          </span>
        </div>
      </div>`;
    }
    return `<div class="colab-sub-box sm">
      <div class="colab-sub-hd">
        <span class="mut">按月度订阅自动推算到期日（填一次每月发放日与月赠额，按 90 天 FIFO 精确反推）</span>
        <span class="colab-sub-acts">
          <button type="button" class="btn mini-btn" data-acc="colab-sub-toggle" ${ACC.busy ? "disabled" : ""}>设置月度订阅</button>
        </span>
      </div>
    </div>`;
  }
  const draft = ACC.colabSubDraft || {
    grant_day: sub?.grant_day != null ? String(sub.grant_day) : "",
    monthly_cu: sub?.monthly_cu != null ? String(sub.monthly_cu) : "",
    start_date: sub?.start_date || "",
  };
  const dayVal = draft.grant_day ?? "";
  const cuVal = draft.monthly_cu ?? "";
  const startVal = draft.start_date ?? "";
  return `<div class="colab-sub-box editing sm">
    <div class="colab-sub-hd">
      <b>月度订阅参数</b>
      <span class="colab-sub-presets">
        <span class="mut">快捷填入：</span>
        <button type="button" class="btn mini-btn" data-acc="colab-sub-preset" data-cu="100" ${ACC.busy ? "disabled" : ""}>Pro 100 CU</button>
        <button type="button" class="btn mini-btn" data-acc="colab-sub-preset" data-cu="500" ${ACC.busy ? "disabled" : ""}>Pro+ 500 CU</button>
      </span>
    </div>
    <div class="colab-sub-fields">
      <label class="colab-sub-field"><span class="mut">每月发放日 (1–31)</span><input id="accolabsubday" data-colab-sub="grant_day" class="ain colab-sub-num" type="number" min="1" max="31" step="1" placeholder="如 15" value="${esc(dayVal)}" ${ACC.busy ? "disabled" : ""}></label>
      <label class="colab-sub-field"><span class="mut">每期月赠额 (CU)</span><input id="accolabsubcu" data-colab-sub="monthly_cu" class="ain colab-sub-num" type="number" min="0.01" max="100000" step="any" placeholder="如 100" value="${esc(cuVal)}" ${ACC.busy ? "disabled" : ""}></label>
      <label class="colab-sub-field"><span class="mut">首期订阅日 (可选)</span><input id="accolabsubstart" data-colab-sub="start_date" class="ain colab-sub-date" type="date" value="${esc(startVal)}" ${ACC.busy ? "disabled" : ""}></label>
    </div>
    <div class="colab-sub-foot">
      <span class="mut">遇短月/2 月自动对齐月末；超出近 90 天订阅额的额外买包自动退回批次账/手动日期兜底。</span>
      <span class="colab-sub-acts">
        <button type="button" class="btn pri mini-btn" data-acc="colab-sub-save" ${ACC.busy ? "disabled" : ""}>保存订阅</button>
        <button type="button" class="btn mini-btn" data-acc="colab-sub-toggle" ${ACC.busy ? "disabled" : ""}>取消</button>
        ${sub ? `<button type="button" class="btn mini-btn" data-acc="colab-sub-clear" ${ACC.busy ? "disabled" : ""}>清除</button>` : ""}
      </span>
    </div>
  </div>`;
}
function myColabBody(M, where = "me", opts = {}) {
  const C = M.colab || {}, now = D.generated || Date.now() / 1000;
  const isPage = !!opts.page;
  const liveColabs = (D.hosts || []).filter(h => isEphemeralHost(h) && h.worker_up);
  const endedEphs = D.ephemeral_ended || [];       // 刚结束的临时实例只是记录，不是主机（#677）
  const statParts = colabStatItems(C, now);
  const statHtml = statParts.length
    ? statParts.map(x => `<span class="colab-stat">${x}</span>`).join("")
    : '<span class="mut">尚未上报个人 CU 摘要（在终端运行 <code>labmon colab sync</code> 即可同步）。</span>';
  const lotsHtml = colabLotsHtml(C, now);
  const subSec = colabSubSec(C);
  // 到期日由服务端批次账/月度订阅推算（#700、#742）；手填的只管来源不明的记账前/超额余额，账里没有这部分了就不再显示
  const expForm = C.pre_open === false ? "" : `<div class="colab-exp-form">
    <label class="sm mut colab-exp-lbl" for="accolabexp" ${tip("开始记账前或超出订阅总额的余额来源不明，填它的到期日；订阅批次或之后新增批次按 90 天自动推算")}>${C.subscription ? "额外余额到期日" : "记账前余额到期日"}</label>
    <div class="colab-exp-row">
      <input id="accolabexp" class="ain colab-exp-in" type="date" value="${esc(C.expire_at || "")}" ${ACC.busy ? "disabled" : ""}>
      <button type="button" class="btn mini-btn" data-acc="colab-save" ${ACC.busy ? "disabled" : ""}>保存日期</button>
      ${C.expire_at ? `<button type="button" class="btn mini-btn" data-acc="colab-clear-exp" ${ACC.busy ? "disabled" : ""}>清除</button>` : ""}
    </div>
  </div>`;
  const curDrw = route().drw;
  const instList = liveColabs.length
    ? `<div class="hwall">${liveColabs.map(h => hostCard(h, {mode: "colab", where, curDrw})).join("")}</div>`
    : isPage
    ? hostsEmptyState("当前没有在线的 Colab 实例", "在终端运行 <code>labmon colab launch</code> 启动实例，上线后自动显示于此。")
    : `<div class="sm mut">当前没有在线的 Colab 实例。</div>`;
  const endedSec = endedEphs.length ? `<div class="colab-ended-sec">${ephEndedSec(endedEphs, where)}</div>` : "";
  const driveSec = colabDriveSec(C.drive, {card: isPage, fold: true, now});
  if (isPage) {
    const {active, parts, stale} = colabSummaryParts(M);
    const badge = `<span class="badge ${active && !stale ? "b-ok" : "b-mute"}"${stale ? ` ${tip(stale.tip)}` : ""}>${esc(parts.join(" · "))}</span>`;
    return `<section class="card colab-inst-card">
        <div class="chd wrap"><b>本人在线 Colab 实例</b>${helpTip("colab_instances")}<span class="sm mut">${liveColabs.length} 台在线 · 点击卡片展开详情抽屉</span></div>
        ${instList}
        ${endedSec}
      </section>
      <div class="colab-main-grid">
        <section class="card colab-overview-card">
          <div class="chd wrap"><b>Colab 额度与订阅</b>${helpTip("colab_cu")}${badge}<span class="sm mut">个人付费算力，不计入组内份额 · 仅本人可见</span></div>
          <div class="colab-ov-grid">
            <div class="colab-ov-main">
              <div class="sm colab-stats colab-stat-grid">${statHtml}</div>
            </div>
            ${expForm ? `<div class="colab-ov-ctl">${expForm}</div>` : ""}
          </div>
          ${lotsHtml}
          ${subSec}
          ${accLine("colab")}
        </section>
        ${colabUsageSec({card: true})}
      </div>
      ${driveSec}`;
  }
  return `<div style="display:flex;flex-direction:column;gap:10px">
      <div>
        <div class="row wrap" style="gap:8px;align-items:center;margin-bottom:6px"><b class="sm">本人在线 Colab 实例</b>${helpTip("colab_instances")}<span class="sm mut">${liveColabs.length} 台在线 · 点击卡片看详情</span></div>
        ${instList}
      </div>
      ${endedSec}
      <div style="border-top:1px solid var(--line);padding-top:8px;display:flex;flex-direction:column;gap:8px">
        <div class="sm mut">个人付费算力，不计入组内份额</div>
        <div class="sm colab-stats colab-stat-grid">${statHtml}</div>
        ${lotsHtml}
        ${subSec}
        ${expForm}
        ${accLine("colab")}
      </div>
      ${colabUsageSec()}
      ${driveSec}
    </div>`;
}
function colabDrawer() {
  if (LIVE && ME && !ACC.at.me) accLoad("me");
  const M = ACC.me || ME || (D.my_colab ? {colab: D.my_colab, admin: true, own: []} : null);
  const sub = "仅本人可见 · 到期日、实例与近期用量";
  if (!M) {
    return dHead(`<span class="fav">${icon("cloud")}</span>`, "我的 Colab", sub)
      + `<div class="db"><div class="card"><div class="empty">个人 Colab 设置要经看板服务（labmon serve）打开才看得到。</div></div></div>`;
  }
  const {active, parts, stale} = colabSummaryParts(M);
  const mark = ` <span class="badge ${active && !stale ? "b-ok" : "b-mute"}"${stale ? ` ${tip(stale.tip)}` : ""}>${esc(parts.join(" · "))}</span>`;
  return dHead(`<span class="fav">${icon("cloud")}</span>`, "我的 Colab", sub, "", mark)
    + `<div class="db">${ACC.loadError.me ? `<div class="rn-err">${esc(ACC.loadError.me)}</div>` : ""}<section class="card">${myColabBody(M, "colab")}</section></div>`;
}
const accountList = xs => xs?.length ? xs.map(esc).join("、") : "没有";
const poolEntryHtml = pid => {
  const s = String(pid || "");
  const p = (D.pool?.pools || []).find(x => (x.host_id || (x.id === "pool" ? "pool" : `pool:${x.id}`)) === s || x.id === s);
  const entry = p?.host_id || (s === "pool" || s.startsWith("pool:") ? s : `pool:${s}`);
  return p?.label && p.label !== entry ? `${esc(p.label)}（<code>${esc(entry)}</code>）` : `<code>${esc(entry)}</code>`;
};
const ME_TABS = [["overview", "账号与安装"], ["push", "通知推送"], ["security", "安全与令牌"]];
function meTabs(tab) {
  return `<nav class="ftabs" aria-label="账号设置">${ME_TABS.map(([k, label]) =>
    `<a class="ftab${tab === k ? " on" : ""}" href="#/me${k === "overview" ? "" : "/" + k}"${tab === k ? ' aria-current="page"' : ""}>${label}</a>`).join("")}</nav>`;
}
function accountFormPop(k, name, label, fields) {
  const open = popIs("acc-" + k, name), act = "open-" + k;
  const btn = `<button class="btn" id="${act}" data-acc="${act}" aria-haspopup="dialog" aria-expanded="${open}">${label}</button>`;
  return popConfirm(btn, open, open ? `<form class="aform acc-pop-form" data-accf="${k}" method="post" autocomplete="on">
    ${fields}${accLine("pop")}<div class="pop-b"><button class="btn pri" type="submit" ${ACC.busy ? "disabled" : ""}>${label}</button>${popX}</div></form>` : "", null, true);
}
// 「我的账号」页头那句能做什么（#15）：浏览器登录的按角色说人话；令牌打开的按令牌的作用域说它能做的事（scope_info 的说明），不列作用域名
function meCan(M, info) {
  const fleet = "他人服务器、人员管理与平台操作只有管理员看得到";
  if (M.account) return M.admin ? `可以管理全部项目、主机与账号${M.ops ? "，也能做平台操作（续租、开关机、换人、借卡）" : `；平台操作：${OPS_NOTE}`}。`
    : M.write ? `可以查看能用的主机、本人共享盘与自己持有的服务器，管理自己的项目（调度、配置、登记与归档）。${fleet}。`
    : `可以查看能用的主机、本人共享盘与自己持有的服务器，不能改项目。${fleet}。`;
  const ss = Object.keys(info).length ? Object.keys(info).filter(s => M.scopes.includes(s)) : M.scopes;
  return `这个令牌能做：${ss.map(s => info[s]?.[1] || info[s]?.[0] || s).join("；")}。`;
}

/* ---------- 外部主机右侧抽屉（#/ext/new、#/ext/<id>、#/ext/share/<id>）：
   公共固定机与私有机统一带头像成员芯片选人 UI、撤回共享轻量确认框、出站 Agent 与零私钥 SSH ---------- */
const EXT_CANDS = {list: null, at: 0, load: false, err: null};
function extCandsList() {
  if (Array.isArray(EXT_CANDS.list)) return EXT_CANDS.list;
  if (Array.isArray(D.share_candidates)) return D.share_candidates;
  return null;
}
async function extCandsNeed(force = false) {
  if (!LIVE || !ME || EXT_CANDS.load) return;
  const now = Date.now();
  if (!force && EXT_CANDS.err) return;
  if (!force && EXT_CANDS.at && now - EXT_CANDS.at < 30000 && Array.isArray(EXT_CANDS.list)) return;
  EXT_CANDS.load = true;
  EXT_CANDS.at = now;
  EXT_CANDS.err = null;
  try {
    const r = await api("api/hosts/external/candidates", {cache: "no-store"}, {retry: true});
    const j = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(j.error || "HTTP " + r.status);
    EXT_CANDS.list = Array.isArray(j.candidates) ? j.candidates : [];
    EXT_CANDS.at = Date.now();
    EXT_CANDS.err = null;
  } catch (e) {
    EXT_CANDS.err = e.message || String(e);
    EXT_CANDS.at = Date.now();
  }
  EXT_CANDS.load = false;
  if (EXT) render(false);
}
function userPickerFiltered(list, {exclude = "", query = "", selected = []} = {}) {
  const exLow = String(exclude || "").trim().toLowerCase();
  const q = String(query || "").trim().toLowerCase();
  const base = [];
  const seen = new Set();
  for (const u of list || []) {
    if (!u?.name) continue;
    const low = String(u.name).toLowerCase();
    if (exLow && low === exLow) continue;
    if (seen.has(low)) continue;
    seen.add(low);
    base.push({name: String(u.name), person: u.person ? String(u.person) : null, avatar_v: u.avatar_v || null});
  }
  // 保留已选但尚未出现在候选列表中的历史项（防止失真）
  for (const s of Array.isArray(selected) ? selected : (selected ? [selected] : [])) {
    const nm = String(s || "").trim(), low = nm.toLowerCase();
    if (!nm || (exLow && low === exLow) || seen.has(low)) continue;
    seen.add(low);
    base.push({name: nm, person: null, avatar_v: null});
  }
  if (!q) return base;
  return base.filter(u => u.name.toLowerCase().includes(q) || (u.person && u.person.toLowerCase().includes(q)));
}
function userPickerChipsHtml({key, mode = "multi", selected, exclude = "", query = "", disabled = false, emptyText = "没有匹配的成员"} = {}) {
  const list = extCandsList();
  if (list === null) {
    if (EXT_CANDS.err) {
      return `<div class="rn-err">加载成员列表失败：${esc(EXT_CANDS.err)} <button type="button" class="lnk" data-upick-act="reload">重试</button></div>`;
    }
    return `<div class="upick-empty">${EXT_CANDS.load ? "正在加载成员列表…" : "暂无成员数据"}</div>`;
  }
  const selArr = Array.isArray(selected) ? selected : (selected ? [selected] : []);
  const selLow = new Set(selArr.map(x => String(x || "").toLowerCase()));
  const items = userPickerFiltered(list, {exclude, query, selected: selArr});
  if (!items.length) return `<div class="upick-empty">${esc(emptyText)}</div>`;
  return items.map(u => {
    const on = selLow.has(u.name.toLowerCase());
    return `<button type="button" class="upick-chip${on ? " on" : ""}" role="${mode === "single" ? "radio" : "checkbox"}" aria-checked="${on}" data-upick="${esc(key)}" data-upick-mode="${mode}" data-u="${esc(u.name)}" ${disabled ? "disabled" : ""}>
      ${accAv(u.name, " xs", u.avatar_v)}
      <span class="upick-name">${esc(u.name)}</span>
      ${u.person && u.person !== u.name ? `<span class="upick-sub">${esc(u.person)}</span>` : ""}
      ${on ? `<span class="upick-ck" aria-hidden="true">✓</span>` : ""}
    </button>`;
  }).join("");
}
function renderUserPicker({key, mode = "multi", selected, exclude = "", query = "", disabled = false, emptyText = "没有匹配的成员"} = {}) {
  const selArr = Array.isArray(selected) ? selected : (selected ? [selected] : []);
  const cnt = selArr.length;
  const barTools = mode === "multi"
    ? `<span class="sm mut upick-cnt" data-upick-cnt="${esc(key)}">已选 ${cnt} 人</span>
       <button type="button" class="btn mini-btn" data-upick-act="all" data-upick-key="${esc(key)}" ${disabled ? "disabled" : ""}>全选</button>
       <button type="button" class="btn mini-btn" data-upick-act="clear" data-upick-key="${esc(key)}" ${disabled || !cnt ? "disabled" : ""}>清空</button>`
    : `<span class="sm mut upick-cnt" data-upick-cnt="${esc(key)}">${selArr[0] ? `已选：${esc(selArr[0])}` : "未选择"}</span>`;
  return `<div class="upick" data-upick-box="${esc(key)}" data-upick-mode="${mode}" data-upick-ex="${esc(exclude || "")}">
    <div class="upick-bar">
      <input class="ain upick-q" type="search" data-upick-q="${esc(key)}" value="${esc(query || "")}" placeholder="按账号或姓名筛选…" autocomplete="off" ${disabled ? "disabled" : ""}>
      ${barTools}
    </div>
    <div class="upick-grid" role="${mode === "single" ? "radiogroup" : "group"}" aria-label="${mode === "single" ? "选择机主账号" : "选择成员"}">${userPickerChipsHtml({key, mode, selected: selArr, exclude, query, disabled, emptyText})}</div>
  </div>`;
}
function userPickerSearch(el) {
  if (!EXT) return;
  const key = el.dataset.upickQ || "";
  EXT.pickQ[key] = el.value;
  const box = el.closest?.(".upick");
  const grid = box?.querySelector?.(".upick-grid");
  if (!grid) return;
  const f = EXT.form;
  const dis = EXT.busy || EXT.loading;
  if (key === "owner") {
    grid.innerHTML = userPickerChipsHtml({key: "owner", mode: "single", selected: f.owner, query: el.value, disabled: dis});
  } else if (key === "users") {
    const ex = f.host_mode === "personal" ? (f.owner || ME?.name || "") : "";
    grid.innerHTML = userPickerChipsHtml({key: "users", mode: "multi", selected: f.users, exclude: ex, query: el.value, disabled: dis});
  }
}
function userPickerToggle(key, u, mode) {
  if (!EXT || EXT.busy || EXT.loading) return;
  const f = EXT.form;
  EXT.revokeConfirm = null;
  const low = String(u || "").toLowerCase();
  if (key === "owner" && mode === "single") {
    f.owner = u;
    f.host_mode = "personal";
    f.users = (f.users || []).filter(x => String(x).toLowerCase() !== low);
    return render(false);
  }
  if (key === "users") {
    const wasShared = extIsShared(f);
    const cur = Array.isArray(f.users) ? [...f.users] : [];
    const idx = cur.findIndex(x => String(x).toLowerCase() === low);
    if (idx >= 0) cur.splice(idx, 1);
    else cur.push(u);
    f.users = cur;
    if (ME?.admin && !wasShared && extIsShared(f) && f.allow_outside_root) f.allow_outside_root = false;
    return render(false);
  }
}
function userPickerAct(act, key) {
  if (act === "reload") { extCandsNeed(true); return; }
  if (!EXT || EXT.busy || EXT.loading) return;
  const f = EXT.form;
  EXT.revokeConfirm = null;
  if (key === "users") {
    if (act === "clear") {
      f.users = [];
      return render(false);
    }
    if (act === "all") {
      const wasShared = extIsShared(f);
      const ex = f.host_mode === "personal" ? (f.owner || ME?.name || "") : "";
      const list = userPickerFiltered(extCandsList() || [], {exclude: ex, query: EXT.pickQ.users || "", selected: f.users});
      const cur = Array.isArray(f.users) ? [...f.users] : [];
      const seen = new Set(cur.map(x => String(x).toLowerCase()));
      for (const item of list) {
        const low = item.name.toLowerCase();
        if (!seen.has(low)) { cur.push(item.name); seen.add(low); }
      }
      f.users = cur;
      if (ME?.admin && !wasShared && extIsShared(f) && f.allow_outside_root) f.allow_outside_root = false;
      return render(false);
    }
  }
}

let EXT = null;   // {id, mode, isNew, origNew, visit, loading, busy, testing, form, origShared, userActivity, revokeConfirm, pickQ, key, agentTok, agentInfo, agentGuide, agentRT, test, msg, err, forceDel, advOpen}
function extLeave() { if (POP?.k === "ext-del") popClose(); EXT = null; }
function extSharedFromHost(h) {
  const raw = Array.isArray(h?.users) ? h.users.map(x => String(x).trim()).filter(Boolean) : [];
  const ownerLow = String(h?.owner || "").trim().toLowerCase();
  const out = [], seen = new Set();
  for (const u of raw) {
    const low = u.toLowerCase();
    if (ownerLow && low === ownerLow) continue;
    if (!seen.has(low)) { out.push(u); seen.add(low); }
  }
  return out;
}
function extDefaultForm(h = null) {
  const isAdm = !!ME?.admin;
  const owner = h ? (h.owner || "") : (isAdm ? "" : (ME?.name || ""));
  const host_mode = owner ? "personal" : "public";
  return {
    id: h?.id || "", label: h?.label || "", transport: h?.transport || "ssh",
    ssh: h?.ssh || "", port: h?.port != null ? String(h.port) : "22",
    platform_kind: h?.platform_kind || "other", ssh_key: h?.ssh_key_mode || (isAdm && h && !h.ssh ? "system" : "managed"),
    host_mode, owner, users: extSharedFromHost(h),
    lease_until: h?.lease_until || "", data_root: h?.data_root || "~/.local/share/labmon/work",
    python: h?.python || "python3",
    disk_warn_gb: h?.disk_warn_gb != null ? String(h.disk_warn_gb) : "20",
    disk_stop_gb: h?.disk_stop_gb != null ? String(h.disk_stop_gb) : "10",
    disk_quota_gb: h?.disk_quota_gb != null ? String(h.disk_quota_gb) : "",
    cpu_quota: h?.cpu_quota != null ? String(h.cpu_quota) : "",
    mem_quota_gb: h?.mem_quota_gb != null ? String(h.mem_quota_gb) : "",
    vram_quota_gb: h?.vram_quota_gb != null ? String(h.vram_quota_gb) : "",
    mps_vram_gb: h?.mps_vram_gb != null ? String(h.mps_vram_gb) : "",
    allow_shared_gpu: !!h?.allow_shared_gpu,
    allow_outside_root: !!h?.allow_outside_root,
  };
}
async function extLoad(id) {
  const st = EXT, visit = st.visit;
  st.loading = true; st.err = null;
  try {
    const r = await api("api/hosts", {cache: "no-store"}, {retry: true}), j = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(j.error || "HTTP " + r.status);
    if (EXT !== st || st.visit !== visit) return;
    const h = (j.hosts || []).find(x => x.id === id);
    if (!h) { st.err = `找不到外部主机 ${id}（或无权访问）`; st.loading = false; return render(false); }
    st.form = extDefaultForm(h);
    st.origShared = [...st.form.users];
    st.userActivity = h.user_activity || {};
    st.revokeConfirm = null;
    st.fp = h.ssh_key_fp || null;
    st.agentRT = h.agent || null;
    if (h.transport === "agent") {
      const tr = await postJSON(`api/hosts/external/${encodeURIComponent(id)}/token`, {rotate: false});
      const tj = await tr.json().catch(() => ({}));
      if (EXT === st && st.visit === visit && tr.ok) {
        st.agentInfo = tj.token_info || null;
        st.agentGuide = tj.agent_guide || null;
        if (tj.agent) st.agentRT = tj.agent;
        if (tj.agent_token) st.agentTok = tj.agent_token;
      }
    } else if (h.ssh && h.ssh_key_mode === "managed") {
      const kr = await postJSON(`api/hosts/external/${encodeURIComponent(id)}/key`, {rotate: false});
      const kj = await kr.json().catch(() => ({}));
      if (EXT === st && st.visit === visit && kr.ok) st.key = {pubkey: kj.pubkey, fingerprint: kj.fingerprint, auth_cmd: kj.auth_cmd};
    }
  } catch (e) { if (EXT === st && st.visit === visit) st.err = e.message || String(e); }
  if (EXT === st && st.visit === visit) { st.loading = false; render(false); }
}
function extIsShared(f) {
  if (f?.host_mode === "public" || !(f?.owner || "").trim()) return true;
  const owner = (f.owner || "").trim().toLowerCase();
  return (f.users || []).some(u => String(u).trim().toLowerCase() !== owner);
}
function extSyncManualDefaults(st) {
  if (!st?.isNew || st.formTouched) return;
  const f = st.form;
  if (st.aiGroup === "server") {
    f.transport = "ssh";
    f.platform_kind = st.aiServerType === "server_fixed" ? "none" : "other";
  } else {
    f.transport = "agent";
    f.platform_kind = "none";
  }
}
function extSegAct(k, val) {
  if (!EXT || EXT.busy || EXT.loading) return;
  if (k === "ai_group") {
    EXT.aiGroup = val === "server" ? "server" : "personal";
    extSyncManualDefaults(EXT);
    return render(false);
  }
  if (k === "ai_server_type") {
    EXT.aiServerType = val === "server_fixed" ? "server_fixed" : "server_temp";
    extSyncManualDefaults(EXT);
    return render(false);
  }
  const f = EXT.form;
  EXT.formTouched = true;
  EXT.revokeConfirm = null;
  if (k === "host_mode" && ME?.admin) {
    const wasPublic = f.host_mode === "public";
    f.host_mode = val === "personal" ? "personal" : "public";
    if (f.host_mode === "public") {
      f.owner = "";
      if (!wasPublic && f.allow_outside_root) f.allow_outside_root = false;
    } else {
      f.owner = f.owner || ME.name || "";
      const oLow = f.owner.toLowerCase();
      f.users = (f.users || []).filter(u => String(u).toLowerCase() !== oLow);
    }
    return render(false);
  }
  f[k] = val;
  render(false);
}
function extRevokedInfo(st) {
  if (!st || st.isNew) return {revoked: [], running: 0, queued: 0, queues: 0, byUser: []};
  const f = st.form;
  const curSet = new Set((f.users || []).map(u => String(u).toLowerCase()));
  const newOwnerLow = f.host_mode === "personal" ? String(f.owner || ME?.name || "").trim().toLowerCase() : "";
  const revoked = (st.origShared || []).filter(u => {
    const low = String(u).toLowerCase();
    return low && low !== newOwnerLow && !curSet.has(low);
  });
  const actMap = st.userActivity || {};
  let running = 0, queued = 0, queues = 0;
  const byUser = [];
  for (const u of revoked) {
    const k = _ciKey(actMap, u);
    const a = k ? actMap[k] : null;
    const r = Number(a?.running) || 0, q = Number(a?.queued) || 0, qs = Number(a?.queues) || 0;
    running += r; queued += q; queues += qs;
    if (r || q || qs) byUser.push({name: u, running: r, queued: q, queues: qs});
  }
  return {revoked, running, queued, queues, byUser};
}
function extInput(el, ev) {
  if (!EXT) return;
  const k = el.dataset.extf;
  if (k === "forceDel") { EXT.forceDel = !!el.checked; return render(false); }
  if (k === "forceStopRevoked") {
    if (EXT.revokeConfirm) EXT.revokeConfirm.forceStop = !!el.checked;
    return render(false);
  }
  EXT.formTouched = true;
  EXT.form[k] = el.type === "checkbox" ? !!el.checked : el.value;
  if (ev === "change" && (k === "ssh_key" || k === "platform_kind" || k === "transport" || k === "allow_shared_gpu" || k === "allow_outside_root" || k === "data_root")) render(false);
}
async function extAct(act, d = {}) {
  if (!EXT || EXT.busy) return;
  const st = EXT, visit = st.visit, f = st.form;
  if (act === "delask") { popToggle("ext-del", st.id); st.err = null; return render(false); }
  if (act === "save-cancel") { st.revokeConfirm = null; return render(false); }
  if (act === "save" || act === "save-confirm") {
    const confirmed = act === "save-confirm";
    if (!confirmed && !st.isNew) {
      const rev = extRevokedInfo(st);
      if (rev.revoked.length && (rev.running > 0 || rev.queued > 0 || rev.queues > 0)) {
        st.revokeConfirm = {...rev, forceStop: false};
        st.err = null;
        return render(false);
      }
    }
    const isAg = f.transport === "agent";
    const ownerVal = ME?.admin ? (f.host_mode === "personal" ? (f.owner || ME.name || "").trim() : "") : (ME?.name || "");
    const usersVal = Array.isArray(f.users) ? f.users.filter(Boolean) : [];
    if (ME?.admin && f.host_mode === "personal" && !ownerVal) {
      st.err = "请先为个人私有主机选择一位机主账号";
      if (st.isNew) st.manualOpen = true;
      return render(false);
    }
    const body = {
      ...(st.isNew ? {id: (f.id || "").trim()} : {}),
      label: (f.label || "").trim() || (f.id || "").trim(),
      transport: isAg ? "agent" : "ssh",
      ...(isAg ? {} : {
        ssh: (f.ssh || "").trim(),
        port: f.port ? Number(f.port) : 22,
        ssh_key: ME?.admin ? (f.ssh_key || "managed") : "managed",
      }),
      platform_kind: f.platform_kind || (isAg ? "none" : "other"),
      ...(ME?.admin ? {owner: ownerVal} : {}),
      users: usersVal,
      ...(confirmed && st.revokeConfirm?.forceStop ? {force_stop_revoked: true} : {}),
      lease_until: (f.lease_until || "").trim() || null,
      data_root: (f.data_root || "").trim() || "~/.local/share/labmon/work",
      python: (f.python || "").trim() || "python3",
      disk_warn_gb: f.disk_warn_gb === "" ? null : Number(f.disk_warn_gb),
      disk_stop_gb: f.disk_stop_gb === "" ? null : Number(f.disk_stop_gb),
      disk_quota_gb: f.disk_quota_gb === "" ? null : Number(f.disk_quota_gb),
      cpu_quota: f.cpu_quota === "" ? null : Number(f.cpu_quota),
      mem_quota_gb: f.mem_quota_gb === "" ? null : Number(f.mem_quota_gb),
      vram_quota_gb: f.vram_quota_gb === "" ? null : Number(f.vram_quota_gb),
      mps_vram_gb: f.mps_vram_gb === "" ? null : Number(f.mps_vram_gb),
      allow_shared_gpu: !!f.allow_shared_gpu,
      allow_outside_root: !!f.allow_outside_root,
    };
    if (st.isNew && !body.id) { st.err = "请填写主机 id（小写字母、数字、- 或 _）"; st.manualOpen = true; return render(false); }
    if (!isAg && !ME?.admin && !body.ssh) { st.err = "请填写 SSH 地址（如 user@203.0.113.10），或切换为出站 Agent 模式"; if (st.isNew) st.manualOpen = true; return render(false); }
    st.busy = true; st.err = st.msg = null; render(false);
    try {
      const url = st.isNew ? "api/hosts/external" : `api/hosts/external/${encodeURIComponent(st.id)}`;
      const r = await sendJSON(st.isNew ? "POST" : "PATCH", url, body);
      const j = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(j.error || "HTTP " + r.status);
      if (EXT !== st || st.visit !== visit) return;
      st.isNew = false; st.id = j.host?.id || st.id;
      st.revokeConfirm = null;
      if (j.host) {
        st.form = extDefaultForm({...j.host, ssh_key_mode: j.host.ssh_key});
        st.origShared = [...st.form.users];
      }
      if (j.pubkey) st.key = {pubkey: j.pubkey, fingerprint: j.fingerprint, auth_cmd: j.auth_cmd};
      if (j.agent_token) st.agentTok = j.agent_token;
      if (j.agent_token_info) st.agentInfo = j.agent_token_info;
      if (j.agent_guide) st.agentGuide = j.agent_guide;
      if (j.host?.agent) st.agentRT = j.host.agent;
      st.msg = j.msg || "已保存";
      if (typeof STANDALONE_META !== "undefined") STANDALONE_META.at = 0;
      if (ME?.admin) collectNow(true); else poll();
    } catch (e) { if (EXT === st && st.visit === visit) { st.err = e.message || String(e); if (st.isNew) st.manualOpen = true; } }
    if (EXT === st && st.visit === visit) { st.busy = false; render(false); }
    return;
  }
  if (act === "test" && !st.isNew) {
    st.testing = true; st.err = null; st.test = null; render(false);
    try {
      const r = await postJSON(`api/hosts/external/${encodeURIComponent(st.id)}/test`, {});
      const j = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(j.error || "HTTP " + r.status);
      if (EXT === st && st.visit === visit) st.test = j;
    } catch (e) { if (EXT === st && st.visit === visit) st.test = {ok: false, error: e.message || String(e)}; }
    if (EXT === st && st.visit === visit) { st.testing = false; render(false); }
    return;
  }
  if (act === "rotate" && !st.isNew) {
    st.busy = true; st.err = st.msg = null; render(false);
    try {
      const r = await postJSON(`api/hosts/external/${encodeURIComponent(st.id)}/key`, {rotate: true});
      const j = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(j.error || "HTTP " + r.status);
      if (EXT === st && st.visit === visit) {
        st.key = {pubkey: j.pubkey, fingerprint: j.fingerprint, auth_cmd: j.auth_cmd};
        st.msg = j.msg || "已轮换专用密钥";
      }
    } catch (e) { if (EXT === st && st.visit === visit) { st.err = e.message || String(e); if (st.isNew) st.manualOpen = true; } }
    if (EXT === st && st.visit === visit) { st.busy = false; render(false); }
    return;
  }
  if (act === "rotate_token" && !st.isNew) {
    st.busy = true; st.err = st.msg = null; render(false);
    try {
      const r = await postJSON(`api/hosts/external/${encodeURIComponent(st.id)}/token`, {rotate: true});
      const j = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(j.error || "HTTP " + r.status);
      if (EXT === st && st.visit === visit) {
        st.agentTok = j.agent_token || null;
        st.agentInfo = j.token_info || null;
        st.agentGuide = j.agent_guide || null;
        st.msg = j.msg || "已轮换 Agent 令牌";
      }
    } catch (e) { if (EXT === st && st.visit === visit) { st.err = e.message || String(e); if (st.isNew) st.manualOpen = true; } }
    if (EXT === st && st.visit === visit) { st.busy = false; render(false); }
    return;
  }
  if (act === "delgo" && !st.isNew) {
    st.busy = true; st.err = null; render(false);
    try {
      const r = await sendJSON("DELETE", `api/hosts/external/${encodeURIComponent(st.id)}`, {force: !!st.forceDel});
      const j = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(j.error || "HTTP " + r.status);
      if (EXT === st && st.visit === visit) {
        const onDeleted = BG?.kind === "host" && BG.id === st.id;
        extLeave();
        if (typeof STANDALONE_META !== "undefined") STANDALONE_META.at = 0;
        if (ME?.admin) collectNow(true); else poll();
        if (onDeleted) { BG = null; return nav("#/"); }
        return closeDrw();
      }
    } catch (e) { if (EXT === st && st.visit === visit) { st.err = e.message || String(e); st.busy = false; render(false); } }
  }
}
function extRevokeConfirmBox(st, dis) {
  const rc = st.revokeConfirm;
  if (!rc) return "";
  const names = rc.revoked.map(esc).join("、");
  const details = rc.byUser.map(x => {
    const bits = [x.running ? `${x.running} 个在跑任务` : "", x.queued ? `${x.queued} 个待跑任务` : "", !x.queued && x.queues ? `${x.queues} 条已登记队列` : ""].filter(Boolean);
    return `${esc(x.name)}：${bits.join("、")}`;
  }).join("；");
  return `<div class="ext-rev-box" role="alertdialog" aria-label="确认撤回共享">
    <b>确认撤回 ${names} 的共享授权？</b>
    <div class="sm mut">将立即停止在该机为其放行新任务，并向受影响项目发送通知；当前在跑任务默认自然跑完。</div>
    ${rc.running > 0 ? `<label class="sm pop-ck"><input type="checkbox" data-extf="forceStopRevoked" ${rc.forceStop ? "checked" : ""} ${dis}> 同时立即终止其在本机运行中的任务（共 ${rc.running} 个，经 worker 受控停止）</label>` : ""}
    ${details ? `<div class="sm mut">当前本机占用明细：${details}</div>` : ""}
    <div class="ext-rev-acts">
      <button type="button" class="btn pri${rc.forceStop ? " dz" : ""}" data-ext="save-confirm" ${dis}>${rc.forceStop ? "确认撤回并终止在跑任务" : "确认撤回（温和收尾）"}</button>
      <button type="button" class="btn" data-ext="save-cancel" ${dis}>取消</button>
    </div>
  </div>`;
}
function extHostDrawer(id, mode = "") {
  const isNew = !id;
  if (!EXT || (isNew ? !EXT.isNew && EXT.origNew !== true : EXT.id !== id)) {
    const snapH = !isNew ? (D.hosts || []).find(x => x.id === id) : null;
    const initForm = extDefaultForm(snapH);
    EXT = {id, mode: mode || "", isNew, origNew: isNew, visit: Date.now(), loading: false, busy: false, testing: false,
      form: initForm, origShared: [...initForm.users], userActivity: snapH?.user_activity || {}, revokeConfirm: null,
      pickQ: {owner: "", users: ""},
      key: null, agentTok: null, agentInfo: null, agentGuide: null, agentRT: null,
      test: null, msg: null, err: null, forceDel: false, advOpen: false,
      aiGroup: "personal", aiServerType: "server_temp", manualOpen: false, formTouched: false};
    if (isNew) extSyncManualDefaults(EXT);
    if (!isNew && LIVE) extLoad(id);
  } else if (EXT.mode !== (mode || "")) {
    EXT.mode = mode || "";
  }
  if (LIVE && ME) extCandsNeed();
  const st = EXT, f = st.form, isAg = f.transport === "agent", dis = st.busy || st.loading ? "disabled" : "";
  const isShareMode = st.mode === "share" && !st.isNew;
  const can = LIVE && ME && (ME.admin ? canOps() : ME.write);
  const isPersonal = !ME?.admin || f.host_mode === "personal";
  const effOwner = isPersonal ? (f.owner || ME?.name || "") : "";
  const inp = (k, label, ph = "", extra = "", cls = "") => `<label${cls ? ` class="${cls}"` : ""}>${label}<input class="ain" data-extf="${k}" value="${esc(f[k] ?? "")}" placeholder="${esc(ph)}" autocomplete="off" ${extra} ${dis}></label>`;

  // 归属与可视化成员选择区块（管理员公共/私有二选一 + 带头像芯片选人；普通用户直选共享成员）
  const ownerSec = ME?.admin
    ? `<div class="field ext-span"><span>主机归属</span><div class="seg form-seg" role="radiogroup" aria-label="主机归属">
        <button type="button" role="radio" aria-checked="${!isPersonal}" class="${!isPersonal ? "on" : ""}" data-extseg="host_mode" data-val="public" ${dis}>实验室公共固定机</button>
        <button type="button" role="radio" aria-checked="${isPersonal}" class="${isPersonal ? "on" : ""}" data-extseg="host_mode" data-val="personal" ${dis}>个人私有主机</button>
      </div><div class="sm mut">${!isPersonal ? "归属实验室公共固定机（由管理员统一管理），可在下方勾选授权使用成员" : "归属指定机主本人管理（支持再共享给其他成员，有空资源时机主项目非抢占优先）"}</div></div>
      ${isPersonal ? `<div class="field ext-span"><span>选择机主</span>${renderUserPicker({key: "owner", mode: "single", selected: effOwner, query: st.pickQ.owner, disabled: !!dis, emptyText: "没有匹配的账号"})}</div>` : ""}`
    : `<div class="sm mut ext-span">归属：<b>${esc(ME?.name || "本人")}</b>（个人主机，最多 3 台；可在下方选择共享给指定成员）</div>`;

  const sharePickerTitle = isPersonal ? "共享给其他成员（可选）" : "授权使用成员（可选）";
  const sharePickerHint = isPersonal
    ? "留空为纯个人私有；被共享成员（含管理员）仅可用本人项目与目录围栏，无主机管理权；有空资源时机主项目非抢占优先。撤回共享默认温和收尾。"
    : "勾选后对应成员可在工作台与命令行使用这台实验室公共固定机（留空则仅管理员可用或按人员页分配）。";
  const sharePickerHtml = `<div class="field ext-span"><span>${sharePickerTitle}</span>
      ${renderUserPicker({key: "users", mode: "multi", selected: f.users, exclude: isPersonal ? effOwner : "", query: st.pickQ.users, disabled: !!dis, emptyText: isPersonal ? "暂无其他可共享成员" : "没有匹配的成员"})}
      <div class="sm mut">${sharePickerHint}</div></div>`;

  const agentCard = isAg ? (st.agentTok || st.agentInfo ? `<div class="secret" role="status">
      <div class="row wrap"><b>出站 HTTPS Agent 令牌（免入站 SSH）</b>
        <span class="sm mut">${st.agentRT?.online ? "当前在线" : st.agentInfo?.prefix ? `前缀 ${esc(st.agentInfo.prefix)}…` : "等待首次连接"}</span><span class="sp"></span>
        ${st.agentTok ? `<button class="btn mini-btn" type="button" data-copy="${esc(st.agentTok)}">复制令牌</button>` : ""}
        ${st.agentGuide?.install_cmd ? `<button class="btn mini-btn" type="button" data-copy="${esc(st.agentGuide.install_cmd)}">复制常驻安装命令</button>` : ""}
        ${st.agentGuide?.win_install_cmd ? `<button class="btn mini-btn" type="button" data-copy="${esc(st.agentGuide.win_install_cmd)}">复制 Windows 安装命令</button>` : ""}
        ${can && !st.isNew ? `<button class="btn mini-btn" type="button" data-ext="rotate_token" ${dis}>轮换令牌</button>` : ""}</div>
      ${st.agentTok
        ? `<div class="sm mut" style="margin:4px 0">一次性主机令牌原文（仅显示这一次，看板只存哈希，仅绑定此主机且绝不开放任意 shell）：</div>
           <code class="v" style="word-break:break-all">${esc(st.agentTok)}</code>`
        : `<div class="sm mut" style="margin:4px 0">看板只存令牌哈希不保留明文；如需在目标机重新配置请点右上角「轮换令牌」。</div>`}
      ${st.agentGuide?.install_cmd ? `<div class="sm mut" style="margin:6px 0 4px">在目标机（macOS / Linux）先下载 <code>/api/client/agent.py</code> 到 <code>~/.local/share/labmon/labmon_agent.py</code>，再执行：</div>
        <code class="v" style="word-break:break-all">${esc(st.agentGuide.install_cmd)}</code>` : ""}
      ${st.agentGuide?.win_install_cmd ? `<div class="sm mut" style="margin:6px 0 4px">原生 Windows（PowerShell，免提权无弹窗计划任务；已装客户端也可直接 <code>python -m labmon.labmon_agent install …</code>）：</div>
        <code class="v" style="word-break:break-all">${esc(st.agentGuide.win_install_cmd)}</code>` : ""}
    </div>`
    : `<div class="sm mut" style="margin-top:8px">保存后将自动颁发绑定此主机的受限 Agent 令牌与 macOS / Linux / Windows 常驻安装命令（无需开放入站 SSH，仅接受白名单队列与 worker 控制动作）。</div>`) : "";
  const keyCard = isAg ? agentCard : (st.key ? `<div class="secret" role="status">
      <div class="row wrap"><b>看板专用公钥（零私钥上传）</b><span class="sm mut">${esc(st.key.fingerprint || "")}</span><span class="sp"></span>
        <button class="btn mini-btn" type="button" data-copy="${esc(st.key.pubkey)}">复制公钥</button>
        <button class="btn mini-btn" type="button" data-copy="${esc(st.key.auth_cmd)}">复制授权命令</button>
        ${can ? `<button class="btn mini-btn" type="button" data-ext="rotate" ${dis}>轮换密钥</button>` : ""}</div>
      <div class="sm mut" style="margin:4px 0">将下面命令粘贴到目标机执行一次，授权看板公钥登录（私钥仅留看板本机隔离目录，绝不索要个人私钥）：</div>
      <code class="v" style="word-break:break-all">${esc(st.key.auth_cmd)}</code></div>`
    : `<div class="sm mut" style="margin-top:8px">${f.ssh_key === "system" ? "使用看板宿主机的默认 SSH 密钥（仅管理员可用）。" : "保存后将自动为这台主机生成专属 Ed25519 公钥与一行 authorized_keys 授权命令（零私钥上传）。"}</div>`);
  const testRes = st.test ? (st.test.ok
    ? `<div class="rn-state">${esc(st.test.msg || "连通正常")}</div>`
    : `<div class="rn-err">${esc(st.test.error || "连通失败")}${st.test.hint ? `<div class="sm mut" style="margin-top:4px">建议：${esc(st.test.hint)}</div>` : ""}</div>`) : "";
  const mainForm = `<div class="aform ext-grid">
      <div class="field ext-span"><span>接入方式 ${helpTip("ext_transport")}</span><div class="seg form-seg" role="radiogroup" aria-label="接入方式">
        <button type="button" role="radio" aria-checked="${!isAg}" class="${!isAg ? "on" : ""}" data-extseg="transport" data-val="ssh" ${dis}>入站 SSH</button>
        <button type="button" role="radio" aria-checked="${isAg}" class="${isAg ? "on" : ""}" data-extseg="transport" data-val="agent" ${dis}>出站 Agent（免开 SSH）</button>
      </div><div class="sm mut">${isAg ? "目标机主动经 HTTPS 连看板，适合个人电脑与 NAT 后/免开 sshd 的固定服务器" : "看板经专用 Ed25519 公钥连目标机（零私钥上传）"}</div></div>
      ${inp("id", "主机 ID", isAg ? "mac-studio" : "ext-4090", st.isNew ? "" : "readonly")}
      ${inp("label", "显示名称", isAg ? "MacBook / 实验室固定机" : "外租 4090 / WSL2-本机")}
      <div class="field ext-span"><span>平台类型 ${helpTip("ext_lease")}</span><div class="seg form-seg" role="radiogroup" aria-label="平台类型">
        <button type="button" role="radio" aria-checked="${f.platform_kind === "other"}" class="${f.platform_kind === "other" ? "on" : ""}" data-extseg="platform_kind" data-val="other" ${dis}>外租平台</button>
        <button type="button" role="radio" aria-checked="${f.platform_kind === "none"}" class="${f.platform_kind === "none" ? "on" : ""}" data-extseg="platform_kind" data-val="none" ${dis}>自有机器</button>
      </div><div class="sm mut">${f.platform_kind === "other" ? "只做租期提醒，不做平台操作" : "个人电脑（Mac/Windows/Linux）或实验室固定独立服务器"}</div></div>
      ${f.platform_kind === "other" ? inp("lease_until", "租期到期（可选）", "2026-12-01 18:00", "", "ext-span") : ""}
      ${isAg ? "" : `${inp("ssh", ME?.admin ? "SSH 地址（留空为看板本机）" : "SSH 地址（user@host）", "ubuntu@203.0.113.10")}
      ${inp("port", "SSH 端口", "22", 'type="number" min="1" max="65535"')}
      ${ME?.admin ? `<div class="field ext-span"><span>SSH 密钥</span><div class="seg form-seg" role="radiogroup" aria-label="SSH 密钥">
        <button type="button" role="radio" aria-checked="${f.ssh_key !== "system"}" class="${f.ssh_key !== "system" ? "on" : ""}" data-extseg="ssh_key" data-val="managed" ${dis}>看板专用</button>
        <button type="button" role="radio" aria-checked="${f.ssh_key === "system"}" class="${f.ssh_key === "system" ? "on" : ""}" data-extseg="ssh_key" data-val="system" ${dis}>宿主机默认</button>
      </div></div>` : ""}`}
    </div>${keyCard}`;
  const shareSec = dSec(isPersonal ? "归属与共享成员" : "归属与授权成员", `<div class="aform ext-grid">${ownerSec}${sharePickerHtml}</div>`,
    isShareMode ? `<button type="button" class="btn mini-btn" data-drw="${esc(DH.ext(st.id))}">完整主机配置</button>` : "");
  const quotaSec = dSec("资源上限（防卡顿）", `<div class="sm mut" style="margin-bottom:8px">设置该主机允许 labmon 使用的资源上限，避免实验抢占个人电脑日常交互（修改后无需重启 worker 自动生效；macOS 默认保留 2 核，外部占卡默认暂停放行）。</div>
    <div class="aform ext-grid">
      ${inp("cpu_quota", "CPU 核数上限", "留空自动（Mac 留 2 核）", 'type="number" min="1"')}
      ${inp("mem_quota_gb", "内存上限（GiB）", "留空按宿主机自动", 'type="number" min="1"')}
      ${inp("vram_quota_gb", "单卡显存上限（GiB）", "留空按卡满额", 'type="number" min="1"')}
      ${inp("mps_vram_gb", "MPS 显存上限（GiB）", "仅 Apple Silicon 用", 'type="number" min="1"')}
      <label class="sm pop-ck ext-span"><input type="checkbox" data-extf="allow_shared_gpu" ${f.allow_shared_gpu ? "checked" : ""} ${dis}> 外部（如宿主机桌面/游戏）占卡时允许按剩余显存共享放行（默认整卡暂停，个人电脑与 WSL2 建议关闭）</label>
    </div>`, helpTip("ext_quota"));
  const hasWslWarn = /^\/mnt\/[a-zA-Z](?:\/|$)/.test((f.data_root || "").trim());
  const wslMntWarn = hasWslWarn
    ? `<div class="sm ext-span" style="color:var(--warn)">⚠ 路径指向 Windows 盘（WSL2 9p 挂载），大量小文件、日志与检查点读写极慢；WSL2 下建议改到 Linux ext4 盘（如 ~/.local/share/labmon/work）</div>` : "";
  const isSharedHost = !!ME?.admin && extIsShared(f);
  const advDirty = hasWslWarn
    || !!f.allow_outside_root
    || (f.python || "python3").trim() !== "python3"
    || (f.data_root || "~/.local/share/labmon/work").trim() !== "~/.local/share/labmon/work"
    || String(f.disk_warn_gb ?? "20") !== "20"
    || String(f.disk_stop_gb ?? "10") !== "10"
    || String(f.disk_quota_gb ?? "").trim() !== "";
  const adv = `<details class="dfold" data-extadv${st.advOpen || advDirty ? " open" : ""}>
      <summary>高级选项（工作目录、原地直跑、Python 与磁盘水位）</summary>
      <div class="aform ext-grid" style="margin-top:8px">
        ${inp("data_root", "工作目录", isAg ? "~/.local/share/labmon/work 或 D:/labmon-work" : "~/.local/share/labmon/work", "", "ext-span")}
        ${wslMntWarn}
        <label class="sm pop-ck ext-span"><input type="checkbox" data-extf="allow_outside_root" ${f.allow_outside_root ? "checked" : ""} ${dis}> 允许在工作目录外原地运行项目（<code>labmon queue new</code> 自动将状态与日志外置到工作目录 <code>runs/</code>，不污染 Git 仓库；仍禁止敏感系统目录） ${helpTip("ext_outside")}</label>
        ${isSharedHost ? `<div class="sm mut ext-span">当前为多人共享/公共主机，非机主成员始终受目录围栏约束；原地直跑仅建议个人专用本机按需开启。</div>` : ""}
        ${inp("python", "远端 Python", isAg ? "python3 或 C:/Python311/python.exe" : "python3")}
        ${inp("disk_quota_gb", "工作区配额（GiB）", "留空不限", 'type="number" min="1"')}
        ${inp("disk_warn_gb", "磁盘预警线（GiB）", "20", 'type="number" min="0"')}
        ${inp("disk_stop_gb", "磁盘停止线（GiB）", "10", 'type="number" min="0"')}
      </div></details>`;
  const delOpen = popIs("ext-del", st.id);
  const delHint = isAg ? "将从主机清单移除并同步吊销 Agent 主机令牌、清理服务端状态。" : "将从主机清单移除并同步销毁看板专用私钥、断开 SSH 长连接。";
  const delPop = !st.isNew && can ? popConfirm(
    `<button class="btn danger" type="button" data-ext="delask" ${dis}>删除外部主机</button>`,
    delOpen,
    !delOpen ? "" : `<b>确认删除外部主机 ${esc(st.id)}？</b><div class="sm mut">${delHint}</div>
      <label class="sm pop-ck"><input type="checkbox" data-extf="forceDel" ${st.forceDel ? "checked" : ""}> 强制删除（即使仍有排队或在跑任务）</label>${st.err ? `<div class="rn-err">${esc(st.err)}</div>` : ""}`,
    `<button class="btn pri dz" type="button" data-ext="delgo" ${dis}>确认删除</button>`, true) : "";
  const dangerSec = delPop ? `<section class="card dz"><div class="dz-r"><div><b>删除外部主机</b><div class="sm mut">${delHint}</div></div><span class="pop-l">${delPop}</span></div></section>` : "";
  const revBox = extRevokeConfirmBox(st, dis);
  const saveTxt = st.busy ? "保存中…" : st.isNew ? (isAg ? "保存并生成 Agent 令牌" : "保存并生成公钥") : isShareMode ? "保存共享设置" : "保存修改";
  const manualOpen = !!(st.manualOpen || st.err || st.msg || st.key || st.agentTok);
  const aiHostSec = st.isNew ? (() => {
    const isServer = st.aiGroup === "server";
    const sceneId = isServer ? (st.aiServerType === "server_fixed" ? "server_fixed" : "server_temp") : "personal";
    const curScene = AI_HOST_SCENES[sceneId] || AI_HOST_SCENES.personal;
    const urls = guideBoardUrls(null, {me: (typeof ACC !== "undefined" && ACC.me) || ME});
    const prompt = aiOnboardPrompt(urls.primary, ME?.entry, {kind: "host", scene: curScene.id, hasCa: urls.hasCa, lanUrl: urls.lanUrl, publicUrl: urls.pubUrl});
    const colabBtn = LIVE && ME ? `<button type="button" class="btn mini-btn" data-drw="${esc(DH.colab())}">查看 Colab 额度</button>` : "";
    const colabNote = `<div class="ai-colab-note"><span>Google Colab 临时算力会在实验会话里按需自动调用，无需在此接入。</span>${colabBtn}</div>`;
    return dSec("让 AI 帮你接入主机（推荐）", aiPromptBox({
      prompt,
      copyLabel: "复制给 AI 的接入提示词",
      desc: curScene.desc,
      scenes: AI_HOST_GROUPS,
      activeScene: isServer ? "server" : "personal",
      sceneAttr: 'data-extseg="ai_group" data-val',
      sceneLabel: "机器类型",
      subScenes: isServer ? AI_SERVER_TYPES : null,
      activeSubScene: st.aiServerType === "server_fixed" ? "server_fixed" : "server_temp",
      subSceneAttr: 'data-extseg="ai_server_type" data-val',
      subSceneLabel: "服务器类型",
      previewOpen: true,
      extraActs: `<a class="btn mini-btn" href="${esc(DH.help("standalone"))}">查看接入说明</a>`,
      footHtml: colabNote,
    }), `${helpTip("ai_onboard")}<span class="badge b-ok">AI 优先</span>`);
  })() : "";
  const manualBody = `${revBox}${shareSec}${dSec("基本信息与连接", mainForm)}${quotaSec}<section class="card">${adv}</section>`;
  const manualSaveRow = can
    ? `<div class="row wrap ext-manual-acts"><button class="btn pri" type="button" data-ext="save" ${dis || st.revokeConfirm ? "disabled" : ""}>${saveTxt}</button></div>`
    : `<div class="ext-manual-acts">${opsNote()}</div>`;
  const manualFold = `<section class="card ext-manual-card"><details class="dfold ext-manual-fold" data-extmanual${manualOpen ? " open" : ""}>
      <summary><b>不用 AI，手动填写主机配置</b><span class="sm mut">（归属、连接、资源上限与高级选项）</span></summary>
      <div class="ext-manual-body">${manualBody}${manualSaveRow}</div>
    </details></section>`;
  const foot = st.isNew
    ? `<footer class="dft"><div class="rn"><button class="btn" type="button" data-dclose ${dis}>关闭</button></div></footer>`
    : can ? `<footer class="dft"><div class="rn">
      <button class="btn pri" type="button" data-ext="save" ${dis || st.revokeConfirm ? "disabled" : ""}>${saveTxt}</button>
      ${!isShareMode ? `<button class="btn" type="button" data-ext="test" ${st.testing || st.busy ? "disabled" : ""}>${st.testing ? "测试中…" : "测试连通"}</button>` : ""}
      <button class="btn" type="button" data-dclose ${dis}>关闭</button></div></footer>` : `<footer class="dft">${opsNote()}</footer>`;
  const sections = st.isNew
    ? `${aiHostSec}${manualFold}`
    : isShareMode
    ? `${revBox}${shareSec}`
    : `${manualBody}${dangerSec}`;
  return dHead(`<span class="fav">${icon(isShareMode ? "users" : "server")}</span>`,
      st.isNew ? "接入主机" : isShareMode ? `共享主机 · ${esc(st.id)}` : `主机配置 · ${esc(st.id)}`,
      st.isNew ? "选择机器类型复制给 AI 引导接入，或展开手动配置"
        : isShareMode ? "个人主机共享 · 机主非抢占优先 · 目录围栏硬隔离" : (isAg ? "独立工作盘 · 出站 HTTPS Agent · 免入站 SSH" : "独立工作盘 · 零私钥上传 · 绝不碰平台操作"))
    + `<div class="db">${st.loading ? `<div class="empty">正在读取配置…</div>` : ""}${st.msg ? `<div class="rn-state">${esc(st.msg)}</div>` : ""}${st.err && !delOpen ? `<div class="rn-err">${esc(st.err)}</div>` : ""}${testRes}${sections}</div>${foot}`;
}

// 轻量「+ 新项目」引导抽屉（#/project/new，#690 U3b / Q16）：仅复制 AI 登记项目提示词，不新增网页直接建项目的后端写接口
function newProjectDrawer() {
  const urls = guideBoardUrls(null, {me: (typeof ACC !== "undefined" && ACC.me) || ME});
  const prompt = aiOnboardPrompt(urls.primary, ME?.entry, {kind: "project", hasCa: urls.hasCa, lanUrl: urls.lanUrl, publicUrl: urls.pubUrl});
  const steps = `<ol class="onboard-list sm">
    <li>在本地项目代码根目录打开 AI 编码助手（如 Claude Code、Codex），粘贴上方提示词。</li>
    <li>AI 会按 <code>lab-experiments</code> skill 查看可用算力、生成 <code>monitor.toml</code> 并经命令行登记到看板。</li>
    <li>登记完成后项目会自动出现在总览与侧边栏，无需在网页手动填写表单。</li>
  </ol>`;
  const manual = `<details class="dfold" style="margin-top:8px"><summary class="sm mut">不用 AI，手动在项目目录命令行登记</summary>
    <div class="sm mut" style="margin-top:6px;line-height:1.6">按顺序执行：<code>labmon host list</code> 查看可用算力 → <code>labmon project init &lt;主机|pool|pool:&lt;id&gt;&gt; &lt;项目名&gt;</code> 初始化远端项目目录 → 在本地项目根目录编写 <code>monitor.toml</code> → <code>labmon check -c monitor.toml</code> 校验 → <code>labmon project push -c monitor.toml</code> 正式登记到看板。详细流程见 <a href="${esc(DH.help("quickstart"))}">快速上手</a>。</div></details>`;
  return dHead(`<span class="fav">${icon("plus")}</span>`, "新项目", "由 AI 助手在项目目录按 skill 登记，不从网页直接创建项目")
    + `<div class="db">${dSec("让 AI 帮你登记新项目（推荐）", aiPromptBox({
        prompt,
        copyLabel: "复制给 AI 的登记项目提示词",
        desc: "在你的实验代码仓库里发给 AI 助手，它会自动完成项目登记与校验。",
        previewOpen: true,
        extraActs: `<a class="btn mini-btn" href="${esc(DH.help("quickstart"))}">快速上手</a>`,
      }) + steps + manual, `${helpTip("ai_onboard")}<span class="badge b-ok">AI 优先</span>`)}</div>`
    + `<footer class="dft"><div class="rn"><button class="btn" type="button" data-dclose>关闭</button></div></footer>`;
}
function mePage(tab, r = null) {
  if (!LIVE || !ME) return `<div class="card"><div class="empty">账号要经看板服务（labmon serve）打开才看得到。</div></div>`;
  if (!ACC.at.me) accLoad("me");
  const M = ACC.me || ME, info = M.scope_info || {};
  const pw = M.account ? accountFormPop("pw", M.name, "修改口令", `
    <input type="text" name="username" autocomplete="username" value="${esc(M.name)}" hidden>
    <label>原口令<input class="ain" id="acpo" type="password" autocomplete="current-password" required></label>
    <label>新口令<input class="ain" id="acpn" type="password" autocomplete="new-password" required></label>
    <label>确认新口令<input class="ain" id="acpn2" type="password" autocomplete="new-password" required></label>
    <p class="sm mut">修改后，其他浏览器需要重新登录。</p>`) : "";
  const avEl = ACC.av ? `<span class="uav has-av" aria-hidden="true"><img class="av-img" src="${esc(ACC.av.data)}" alt=""></span>` : accAv(M.name);
  const avPick = M.account ? `<input type="file" id="acavfile" data-avfile accept="image/png,image/jpeg,image/webp" hidden><button type="button" class="btn" data-acc="av-pick" ${ACC.busy ? "disabled" : ""}>更换头像</button>` : "";
  const avRm = M.account && M.avatar_v ? popConfirm(
    `<button type="button" class="btn" data-acc="av-rm" ${ACC.busy ? "disabled" : ""}>恢复默认</button>`,
    popIs("acc-avrm", M.name),
    `<b>恢复默认头像？</b><div class="rn-note">将删除当前自定义图片头像，改回文字缩写圆章。</div>${accLine("pop")}`,
    `<button type="button" class="btn pri dz" data-acc="av-rmgo" ${ACC.busy ? "disabled" : ""}>确认恢复</button>`) : "";
  const avPrev = M.account && ACC.av ? `<div class="av-prev" role="status"><span class="uav s has-av" aria-hidden="true"><img class="av-img" src="${esc(ACC.av.data)}" alt=""></span>
      <span class="sm">已居中裁剪为 ${AV_SIZE}×${AV_SIZE}（约 ${Math.max(1, Math.round(ACC.av.bytes / 1024))} KiB），确认后生效</span><span class="sp"></span>
      <button type="button" class="btn pri mini-btn" data-acc="av-save" ${ACC.busy ? "disabled" : ""}>${ACC.busy ? "上传中…" : "保存头像"}</button>
      <button type="button" class="btn mini-btn" data-acc="av-cancel" ${ACC.busy ? "disabled" : ""}>取消</button></div>` : "";
  const hostN = M.admin ? (D.hosts || []).length : myHosts().length;
  const poolN = M.admin ? (D.pool?.pools || []).length : Math.max((M.pools || []).length, (D.pool?.pools || []).length);
  const projN = M.admin ? (D.projects || []).length : (M.own || []).length;
  const sumParts = [
    hostN ? `可用 ${hostN} 台主机` : "",
    poolN ? `${poolN} 个算力池` : "",
    projN ? `${projN} 个项目` : "",
  ].filter(Boolean);
  const head = `<section class="card"><div class="acc-hd">${avEl}<div class="who"><div class="acc-name"><b>${esc(M.name)}</b>
      <span class="badge ${M.admin ? "b-ok" : "b-mute"}">${esc(M.role_name)}</span>${M.admin ? `<span class="badge b-mute">从${esc(M.entry_name)}来</span>` : ""}</div>
      <div class="sm mut acc-can">${esc(meCan(M, info))}</div>${sumParts.length ? `<div class="sm mut acc-summary">${esc(sumParts.join(" · "))}</div>` : ""}</div>
      ${M.account ? `<div class="acc-hd-actions">${avPick}${avRm}${pw}<button class="btn" data-acc="out">${icon("power")}退出登录</button></div>` : ""}</div>${avPrev}${accLine("av")}${accLine("pw")}${accLine("top")}${ACC.loadError.me ? `<div class="rn-err">${esc(ACC.loadError.me)}</div>` : ""}</section>`;
  if (!M.account) return head + clientSec(M) + `<div class="card"><div class="empty">用令牌打开的页面不能改账号：在浏览器里登录后再来。</div></div>`;
  if (tab === "push") return head + pushSec(M) + sessionPushSec(M) + recentPushSec(M);
  if (tab === "security") {
    const ss = M.sessions || [], tk = M.tokens || [];
    const sess = dSec("登录的浏览器", (ss.length ? `<div class="ulist">${ss.map(x => accItem(x, info)).join("")}</div>`
      : `<div class="empty">没有。</div>`) + accLine("session"), `${helpTip("acc_sessions")}<span class="sm mut">${ss.length} 个，30 天没用的自动过期</span>`);
    const draft = popIs("acc-tok", M.name) ? POP.draft : {};
    const sel = draft.toks || (M.token_scopes || [])[0];
    const opts = (M.token_scopes || []).map(s => `<label class="rg-to"><input type="radio" name="acs" data-pop-field="toks" value="${esc(s)}"${s === sel ? " checked" : ""}><span><b>${esc(info[s]?.[0] || s)}</b>${info[s]?.[1] ? `<div class="sm mut">${esc(info[s][1])}</div>` : ""}</span></label>`).join("");
    const tokPop = accountFormPop("tok", M.name, "创建令牌", `
      <label>名称<input class="ain" id="acn" data-pop-field="tokn" value="${esc(draft.tokn || "")}" placeholder="如：部署脚本" maxlength="40" autocomplete="off"></label>
      <div class="field"><span>能做什么</span><div class="rg-tos" id="acs" role="radiogroup" aria-label="能做什么">${opts}</div></div>`);
    const tokBody = `<div class="sm mut" style="margin-bottom:8px">日常命令行/AI 用 <code>labmon login</code> 自动生成，一般无需手动新建；仅独立脚本（部署、备份、Colab 无头接入）才需手动创建。请求头带 <code>Authorization: Bearer &lt;令牌&gt;</code>，原文只在建好时显示一次，看板只存哈希。</div>
      ${tk.length ? `<div class="ulist">${tk.map(x => accItem(x, info)).join("")}</div>` : `<div class="empty">还没有令牌。</div>`}
      ${accShow("tok")}${accLine("tok")}`;
    let toks = "";
    if (M.admin) {
      toks = dSec("令牌", tokBody, `${helpTip("acc_tokens")}<span class="sm mut">${tk.length} 个 · 日常用 <code>labmon login</code> 自动生成</span><span class="sp"></span>${tokPop}`);
    } else {
      const tokOpen = !!(r?.openTokens || ACC.tokOpen || popIs("acc-tok", M.name) || ACC.show?.k === "tok" || ACC.msg?.k === "tok" || ACC.err?.k === "tok");
      toks = `<section class="card"><details class="dfold tok-fold" data-tokfold${tokOpen ? " open" : ""}>
        <summary class="tok-sum"><b>高级：手动创建脚本令牌</b><span class="sm mut">${tk.length ? `已有 ${tk.length} 个` : "日常用 labmon login 自动管理，一般无需手动创建"}</span></summary>
        <div class="tok-body"><div class="row wrap" style="gap:8px;align-items:center;margin-bottom:8px">${helpTip("acc_tokens")}<span class="sp"></span>${tokPop}</div>${tokBody}</div>
      </details></section>`;
    }
    return head + sess + toks;
  }
  return head + clientSec(M);
}
function accStatus(u, brief = false) {
  if (u.lock) return `<span class="badge b-bad">${brief ? "已锁定" : `锁到 ${tsNear(u.lock)}`}</span>`;
  if (u.pw) return brief ? "" : `<span class="badge b-ok">可登录</span>`;
  if (u.setup > Date.now() / 1000) return `<span class="badge b-warn">等设口令${brief ? "" : ` · ${tsNear(u.setup)} 前有效`}</span>`;
  return `<span class="badge b-bad">设置码已过期</span>`;
}
// 人员卡上「看板账号」那一行（#15）：账号的角色与要处理的状态单独一行、带标签，不与下面服务器那一行（人员在组内的状态）混在一起
function accountCardStatus(u, roles, known = true) {
  const k = '<span class="pk">看板账号</span>';
  // 账号列表没取到（公网入口不取、只读令牌、正在读或读不了）：不说“未开通”（#17）
  if (!known) return `<div class="people-meta sm">${k}<span class="mut">${accLan() ? "—" : "在内网入口查看"}</span></div>`;
  if (!u) return `<div class="people-meta sm">${k}<span class="mut">未开通</span></div>`;
  const lagging = u.tokens.filter(t => t.client_commit && ["outdated", "below_minimum"].includes(t.client_status)).length;
  const status = accStatus(u, true);
  const alert = status || (u.fleet_person_error ? `<span class="badge b-bad" ${tip(u.fleet_person_error)}>关联有误</span>`
    : lagging ? `<span class="badge b-warn">${lagging} 个待更新</span>` : "");
  return `<div class="people-meta sm">${k}<span${u.name !== u.fleet_person ? ` ${tip("账号 " + u.name)}` : ""}>${esc(roles?.[u.role] || u.role)}</span>${alert}</div>`;
}
function directoryUsers() {
  if (LIVE && ME?.admin && ME.scopes.includes("admin")) {
    if (!ACC.at.users) accLoad("users");
    return ACC.users;
  }
  return null;
}
function directoryPeople(L) {
  const people = new Map(Object.entries(fops(false).people || {}));
  for (const n of L?.people || []) if (!people.has(n)) people.set(n, {});
  for (const h of D.fleet?.holders || []) if (!people.has(h.holder)) people.set(h.holder, null);
  return people;
}
function directoryAccount(n, L) {
  return L?.users.find(u => u.fleet_person === n);
}
const permissionRow = (label, value, action = "") => `<div class="fr permission-row"><div class="l">${label}</div><div class="c">${value}${action}</div></div>`;
function accountSections(u, L) {
  const self = u.name === ME?.name, adm = u.role === "admin", last = adm && L.admins <= 1, n = esc(u.name), pk = k => popIs("acc-" + k, u.name);
  const b = (k, cls, text, dis, hint) => `<button class="btn ${cls}" data-acc="${k}" data-n="${n}" ${dis ? "disabled" : ""} ${hint ? tip(hint) : ""}>${text}</button>`;
  const err = accLine("pop"), nk = u.sessions.length + u.tokens.length;
  const role = popConfirm(b("role", "mini-btn", "更改角色", last, last ? "最后一个管理员撤不掉：先把别人设为管理员" : ""), pk("role"),
    (adm ? `<b>把 ${n} 改成普通用户</b>：这人的会话与令牌从下一次请求起按项目和主机授权，看不到组内服务器、平台操作与账号。${self ? `<div class="pop-w">这是你自己：改完你就不能再管账号了。</div>` : ""}`
      : `<b>把 ${n} 设为管理员</b>：此账号可以管理所有项目和账号。<div class="sm mut">续租、开关机、换人和借卡可从内网操作，也可按账号开启公网平台操作。</div>`) + err, accGo("rolego", u.name, adm ? "改成普通用户" : "设为管理员"));
  const publicops = adm ? popConfirm(b("publicops", "mini-btn", u.public_ops ? "关闭" : "开启", ME.entry !== "lan", ME.entry !== "lan" ? "从内网入口修改此设置" : ""), pk("publicops"), `<b>${u.public_ops ? "关闭" : "开启"} ${n} 的公网平台操作</b><p>包括续租、开关机、换人、借还和保活管理。</p>${err}`, accGo("publicopsgo", u.name, "确认")) : "";
  const reset = self ? "" : popConfirm(b("reset", "", "重置口令"), pk("reset"),
    `<b>重置 ${n} 的口令</b>：原口令立即失效，这人已登录的浏览器都要重新登录，${u.tokens.length ? `${u.tokens.length} 个令牌一并吊销（命令行与实验会话要重新 labmon login）` : "令牌也一并吊销"}。给一个新的设置码（24 小时有效），交给这人在登录页设新口令。${err}`, accGo("resetgo", u.name, "重置"));
  const rv = popConfirm(b("urv", "", "吊销全部会话与令牌", !nk, nk ? "" : "没有会话与令牌"), pk("urv"),
    `<b>吊销 ${n} 的全部会话与令牌</b>（${u.sessions.length} 个会话、${u.tokens.length} 个令牌）：下一次请求就失效，口令不变。${err}`, accGo("urvgo", u.name, "吊销"));
  const rm = self ? "" : popConfirm(b("rm", "danger", "删除", last, last ? "最后一个管理员删不掉" : ""), pk("rm"),
    `<b>删除账号 ${n}</b>：这人的会话、令牌与推送配置一并删除，名下项目归管理员。${err}`, accGo("rmgo", u.name, "删除", true));
  const pick = L.hosts || [], open = pk("hosts");
  const hostHint = L.hosts_error ? "主机清单暂不可用" : "主机清单里没有可分配的主机";
  const edit = adm ? "" : popConfirm(b("hosts", "mini-btn", "分配主机", !pick.length, !pick.length ? hostHint : ""),
    open, open ? `<div class="rg-tos">${pick.map(h => `<label class="rg-to"><input type="checkbox" data-achost="${esc(h.id)}"${POP.sel.has(h.id) ? " checked" : ""}>
      <b>${esc(h.label)}</b><span class="sm mut">${esc(h.id)}${h.returned ? " · 已归还" : ""}</span></label>`).join("")}</div>${err}` : "",
    accGo("hostsgo", u.name, "保存"), true);
  const ownerOpts = `<option value="">归管理员（无特定主人）</option>` + (L.users || []).map(x => `<option value="${esc(x.name)}"${x.name === u.name ? " selected" : ""}>${esc(x.name)}${x.role === "admin" ? "（管理员）" : ""}</option>`).join("");
  const projects = (u.projects || []).map(id => {
    const eid = esc(id);
    const lbl = D.projects.some(p => p.id === id) ? `<a href="#/p/${encodeURIComponent(id)}">${esc(pname(id))}</a>` : `<code>${eid}</code>`;
    const poOpen = popIs("acc-powner", id);
    const poBtn = `<button class="btn mini-btn" data-acc="powner" data-n="${n}" data-p="${eid}" ${ACC.busy ? "disabled" : ""}>移交</button>`;
    const poPop = popConfirm(poBtn, poOpen, poOpen ? `<b>移交项目 ${eid}</b><label class="field"><span>新主人</span><select class="ain" id="acpo-u">${ownerOpts}</select></label>${err}` : "",
      `<button class="btn pri" data-acc="pownergo" data-n="${n}" data-p="${eid}" ${ACC.busy ? "disabled" : ""}>确认移交</button>`);
    return `<span class="row wrap" style="gap:4px;display:inline-flex;align-items:center">${lbl}${poPop}</span>`;
  }).join(" ") || "暂无直接归属项目";
  const archRows = (u.archived || []).map(a => {
    const eid = esc(a.id), erev = esc(a.revision || ""), ttl = a.title && a.title !== a.id ? `${esc(a.title)}（<code>${eid}</code>）` : `<code>${eid}</code>`;
    const rBtn = `<button class="btn mini-btn" data-acc="prestore" data-n="${n}" data-p="${eid}" ${ACC.busy ? "disabled" : ""}>恢复</button>`;
    const dOpen = popIs("acc-pdel", a.id);
    const dBtn = `<button class="btn mini-btn danger" data-acc="pdel" data-n="${n}" data-p="${eid}" data-rev="${erev}" ${ACC.busy ? "disabled" : ""}>永久删除</button>`;
    const dPop = popConfirm(dBtn, dOpen, dOpen ? `<b>永久删除已归档项目 ${eid}</b><p class="sm mut">仅删除看板登记目录与归档记录，不动共享盘实验文件与用量日志；删完无法从已归档恢复。</p>${err}` : "",
      `<button class="btn pri dz" data-acc="pdelgo" data-n="${n}" data-p="${eid}" data-rev="${erev}" ${ACC.busy ? "disabled" : ""}>确认删除</button>`);
    return `<span class="row wrap" style="gap:4px;display:inline-flex;align-items:center">${ttl}${rBtn}${dPop}</span>`;
  }).join(" ");
  const poolDisp = (u.pools || []).map(poolEntryHtml);
  const hasExtra = !!(u.member_hosts?.length || poolDisp.length);
  const hosts = adm ? "全部主机 · 管理员权限" : L.hosts_error ? hostHint
    : (u.hosts?.length ? accountList(u.hosts) : hasExtra ? "未单独分配" : "未分配主机")
      + (poolDisp.length ? `<span class="sm mut">（所属算力池：${poolDisp.join("、")}）</span>` : "")
      + (u.member_hosts?.length ? `<span class="sm mut">（自动接入本人服务器：${accountList(u.member_hosts)}）</span>` : "");
  const access = permissionRow("账号角色", esc(L.roles[u.role] || u.role), role)
    + (adm ? permissionRow("公网平台操作", u.public_ops ? "已开启" : "未开启", publicops) : "")
    + permissionRow("手机推送", u.push ? '<span class="badge b-ok">已配置</span>' : '<span class="badge b-mute">未配置</span>',
      `<a class="btn mini-btn" href="${esc(logHref({cat: "notify", to: u.name}))}">推送记录 →</a>`)
    + permissionRow("直接归属项目", projects)
    + (archRows ? permissionRow("已归档项目", archRows) : "")
    + permissionRow("主机使用权限", hosts, edit);
  const items = xs => xs.length ? `<div class="ulist">${xs.map(x => accItem(x, L.scope_info, u.name)).join("")}</div>` : '<div class="empty">没有。</div>';
  const meta = [u.by ? `${esc(u.by)} ${tsNear(u.t)} 添加` : "", u.seen ? `最后用 ${tsNear(u.seen)}` : "还没用过"].filter(Boolean);
  const created = `<p class="account-created sm mut">${meta.join(" · ")}</p>`;
  const {list: sshList, selectedId: sshSelId, selected: sshSel} = guideSelectedSsh(u.name, u, L);
  const guideText = setupGuideText(u.name, undefined, {user: u, listing: L, sshHost: sshSel, board: L?.board});
  const guideSshHtml = setupGuideSshSelect(u.name, sshList, sshSelId);
  const guideSec = dSec("接入指引", `<p class="sm mut" style="margin:0 0 6px">自动附看板双入口（直达设口令并预填登录名）、该成员已开通算力与目录围栏，以及所选 SSH 入口跨平台私钥配置步骤和现成 AI 提示词；<b>不含一次性设置码与私钥</b>，可随时重复制发给成员。</p>
    ${guideSshHtml}
    <div class="row wrap" style="margin-top:8px"><button type="button" class="btn mini-btn" data-copy="${esc(guideText)}">复制接入指引</button>${!sshList.length ? '<span class="sm mut">当前无活跃实验室 SSH 主机，默认不附 SSH 入口。</span>' : ""}</div>
    <details class="dfold guide-preview"><summary class="sm mut">预览接入指引全文（不含设置码与私钥）</summary><pre class="account-ai-pre">${esc(guideText)}</pre></details>`);
  return `${dSec("访问权限", access + created)}
    ${guideSec}
    ${dSec("登录的浏览器", items(u.sessions), `<span class="sm mut">${u.sessions.length} 个</span>`)}
    ${dSec("令牌", items(u.tokens), `<span class="sm mut">${u.tokens.length} 个</span>`)}
    ${dSec("账号操作", `<div class="row wrap">${reset}${rv}${rm}</div>${accShow("code", "list", u.name)}${accLine("list")}`)}`;
}
function onboardPop(n) {
  const open = popIs("acc-onboard", n), draft = open ? POP.draft : {};
  const btn = `<button class="btn mini-btn" id="open-onboard" data-acc="open-onboard" data-n="${esc(n)}"
    aria-haspopup="dialog" aria-expanded="${open}">开通账号</button>`;
  return popConfirm(btn, open, open ? `<form class="aform acc-pop-form" data-accf="onboard" method="post">
    <p class="sm mut">为 <b>${esc(n)}</b> 开通看板账号</p>
    <label>登录名<input class="ain" id="acun" data-pop-field="un" value="${esc(draft.un || "")}" maxlength="32" autocomplete="off" autocapitalize="off" spellcheck="false" required></label>
    <div class="field"><span>账号角色</span><div class="seg form-seg" id="acur" role="radiogroup" aria-label="账号角色">
      <button type="button" role="radio" aria-checked="${draft.ur !== "admin"}" class="${draft.ur !== "admin" ? "on" : ""}" data-pop-seg="ur" data-val="user">普通用户</button>
      <button type="button" role="radio" aria-checked="${draft.ur === "admin"}" class="${draft.ur === "admin" ? "on" : ""}" data-pop-seg="ur" data-val="admin">管理员</button>
    </div></div>
    ${accLine("pop")}<div class="pop-b"><button class="btn pri" type="submit" ${ACC.busy ? "disabled" : ""}>开通账号</button>${popX}</div></form>` : "", null, true);
}
