// 局部更新（common.js 的 morphHtml / morphKids / morphNode，#601）与渲染只在内容变了时动页面。
// DOM 桩（dom.js）不解析 HTML：这里用一份最小的节点树直接喂 morphKids，核对结果与新树一致、没变的节点原样留着、改动次数有上限。
"use strict";

module.exports = function register(ctx) {
  const {t, ok, run, OV, RR, ovCtx, el, clone, NOW} = ctx;

  // 最小节点：只实现 morph 用到的接口；OPS 记插入（含挪动）、删除、改属性、改文字的次数
  const OPS = {ins: 0, rm: 0, attr: 0, text: 0};
  class FN {
    constructor(tag, attrs = {}, kids = []) {
      if (tag === "#text") { this.nodeType = 3; this.nodeName = "#text"; this._v = String(attrs); }
      else {
        this.nodeType = 1; this.nodeName = tag.toUpperCase(); this._a = new Map(Object.entries(attrs).map(([k, v]) => [k, String(v)]));
        if (this.nodeName === "INPUT") { this.value = this._a.get("value") ?? ""; this.checked = this._a.has("checked"); }
      }
      this.parentNode = null; this.kids = [];
      for (const k of kids) { k.parentNode = this; this.kids.push(k); }
    }
    get nodeValue() { return this.nodeType === 1 ? null : this._v; }
    set nodeValue(v) { OPS.text++; this._v = v; }
    get id() { return this._a.get("id") || ""; }
    get type() { return this._a.get("type") || "text"; }
    get attributes() { return [...this._a].map(([name, value]) => ({name, value})); }
    hasAttribute(n) { return this._a.has(n); }
    getAttribute(n) { return this._a.has(n) ? this._a.get(n) : null; }
    setAttribute(n, v) { OPS.attr++; this._a.set(n, String(v)); }
    removeAttribute(n) { OPS.attr++; this._a.delete(n); }
    get firstChild() { return this.kids[0] || null; }
    get nextSibling() { const p = this.parentNode; return p ? p.kids[p.kids.indexOf(this) + 1] || null : null; }
    insertBefore(n, ref) {
      OPS.ins++;
      if (n.parentNode) n.parentNode.kids.splice(n.parentNode.kids.indexOf(n), 1);
      n.parentNode = this;
      this.kids.splice(ref ? this.kids.indexOf(ref) : this.kids.length, 0, n);
      return n;
    }
    removeChild(n) { OPS.rm++; this.kids.splice(this.kids.indexOf(n), 1); n.parentNode = null; return n; }
    get options() { return this.kids.filter(k => k.nodeName === "OPTION"); }
    get multiple() { return false; }
  }
  const h = (tag, attrs, ...kids) => new FN(tag, attrs || {}, kids.map(k => typeof k === "string" ? new FN("#text", k) : k));
  const ser = n => n.nodeType === 3 ? n._v : `<${n.nodeName}${[...n._a].map(([k, v]) => ` ${k}="${v}"`).join("")}>${n.kids.map(ser).join("")}</${n.nodeName}>`;
  const reset = () => { OPS.ins = OPS.rm = OPS.attr = OPS.text = 0; };
  const C = ovCtx(OV, RR);
  const morph = (from, to) => { reset(); C.__A = from; C.__B = to; run(C, "morphKids(__A, __B)"); };

  // 一张表：key 的是带 data-mk 的行，text 是各行的文字
  const table = (rows, extra = {}) => h("div", {}, h("table", {}, h("tr", {class: "m-hd"}, h("th", {}, "名字")),
    ...rows.map(([k, txt]) => h("tr", {"data-mk": k, ...(extra[k] || {})}, h("td", {}, txt)))));
  const rows = n => Array.from({length: n}, (_, i) => [`r${i}`, `任务 ${i}`]);

  t("common", "局部更新：结果与新的 HTML 一致，没变的行原样留着（#601）", () => {
    const from = table(rows(5)), keep = from.kids[0].kids.slice(1);
    const want = rows(5).map(([k, s], i) => [k, i === 2 ? "任务 2 已变" : s]);
    morph(from, table(want));
    ok(ser(from) === ser(table(want)), "合完与新树不一致：" + ser(from));
    ok(from.kids[0].kids.slice(1).every((r, i) => r === keep[i]), "没变的行被换成了新节点");
    ok(OPS.ins === 0 && OPS.rm === 0 && OPS.text === 1 && OPS.attr === 0, `只该改一处文字：${JSON.stringify(OPS)}`);
  });

  t("common", "局部更新：带 key 的行插在最前、中间删掉一行，后面的行不挪、不重建（#601）", () => {
    const base = rows(300), from = table(base), old = new Map(from.kids[0].kids.slice(1).map(r => [r.getAttribute("data-mk"), r]));
    const want = [["n0", "新 0"], ["n1", "新 1"], ["n2", "新 2"], ...base.filter(([k]) => k !== "r100" && k !== "r200")];
    morph(from, table(want));
    ok(ser(from) === ser(table(want)), "合完与新树不一致");
    ok(OPS.ins <= 3 && OPS.rm <= 2 && OPS.text === 0 && OPS.attr === 0, `300 行里插 3 删 2，改动次数应不超过 3 + 2：${JSON.stringify(OPS)}`);
    ok(from.kids[0].kids.slice(4).every(r => old.get(r.getAttribute("data-mk")) === r), "留下的行应是原来的节点");
  });

  t("common", "局部更新：没 key 的按位置对齐，标签不同的整块换；新的少了一个时删掉多的再对齐（#601）", () => {
    const mk = parts => h("div", {}, ...parts.map(([tag, txt]) => h(tag, {class: tag}, txt)));
    const from = mk([["p", "甲"], ["section", "乙"], ["div", "丙"], ["span", "丁"]]), keepDiv = from.kids[2], keepSpan = from.kids[3];
    const want = [["p", "甲"], ["div", "丙"], ["span", "丁 改"]];
    morph(from, mk(want));
    ok(ser(from) === ser(mk(want)), "合完与新树不一致：" + ser(from));
    ok(from.kids[1] === keepDiv && from.kids[2] === keepSpan && OPS.rm === 1 && OPS.ins === 0, `删掉多的 section 后其余对齐复用：${JSON.stringify(OPS)}`);
    const f2 = mk([["p", "x"], ["div", "y"]]);
    morph(f2, mk([["ul", "x"], ["div", "y"], ["div", "z"]]));
    ok(ser(f2) === ser(mk([["ul", "x"], ["div", "y"], ["div", "z"]])), "标签不同应换新、多出的接在后面：" + ser(f2));
  });

  t("common", "局部更新：data-own 的内容归脚本管不动；输入框、勾选框的值照新 HTML 同步（#601）", () => {
    const svg = h("svg", {}, "图");
    const from = h("div", {}, h("div", {id: "tlbox", "data-own": "", class: "drag"}, svg), h("input", {id: "q", value: "abc"}), h("input", {type: "checkbox", id: "c", checked: ""}));
    from.kids[1].value = "abcd";              // 用户打了字（属性没变、值变了）
    const inp = from.kids[1];
    morph(from, h("div", {}, h("div", {id: "tlbox", "data-own": ""}), h("input", {id: "q", value: ""}), h("input", {type: "checkbox", id: "c"})));
    ok(from.kids[0].kids[0] === svg && from.kids[0].getAttribute("class") === "drag", "时间线的图与脚本加的 class 被清掉了");
    ok(from.kids[1] === inp && inp.value === "" && inp.getAttribute("value") === "", "输入框应留着同一个节点、值照新 HTML 清空");
    ok(from.kids[2].checked === false, "勾选框应照新 HTML 取消");
    inp.value = "同样"; inp.setAttribute("value", "同样");
    const before = inp.value;
    morph(from, h("div", {}, h("div", {id: "tlbox", "data-own": ""}), h("input", {id: "q", value: "同样"}), h("input", {type: "checkbox", id: "c"})));
    ok(inp.value === before && OPS.attr === 0, "值相同不该碰");
  });

  t("common", "局部更新：下拉框后来追加了带 selected 的选项，选中的是新选项不是第一项（#601 审查）", () => {
    // 项目抽屉「更改项目归属」：账号异步取回后才追加当前主人的选项
    const sel = h("select", {}, h("option", {value: ""}, "归管理员"));
    sel.selectedIndex = 0;
    const from = h("div", {}, sel);
    morph(from, h("div", {}, h("select", {}, h("option", {value: ""}, "归管理员"), h("option", {value: "amy", selected: ""}, "amy"))));
    ok(sel.options.length === 2 && sel.selectedIndex === 1, `应选中新追加的 amy：selectedIndex=${sel.selectedIndex}`);
  });

  t("common", "工作台：数据没变时 render(false) 不写正文与抽屉；换一轮数据后正文经 morphHtml 局部更新（#601）", () => {
    const O = ovCtx(clone(OV), RR, "#/");
    run(O, "render(true)");
    const view = el(O, "view"), pane = el(O, "drwp");
    let vw = 0, pw = 0, vh = view.innerHTML, ph = pane.innerHTML;
    // 整块写才计数（桩里的 morphHtml 退回写 innerHTML，那次不算）
    Object.defineProperty(view, "innerHTML", {get: () => vh, set: v => { if (!O.IN_M) vw++; vh = v; }});
    Object.defineProperty(pane, "innerHTML", {get: () => ph, set: v => { if (!O.IN_M) pw++; ph = v; }});
    run(O, "MC = 0; IN_M = false; const M0 = morphHtml; morphHtml = (e, s) => { MC++; IN_M = true; try { M0(e, s); } finally { IN_M = false; } }");
    run(O, "render(false); render(false); render('keep')");
    ok(vw === 0 && run(O, "MC") === 0, `数据没变却写了正文：innerHTML ${vw} 次、morph ${run(O, "MC")} 次`);
    run(O, `D.generated = ${NOW} + 600; render(false)`);
    ok(run(O, "MC") === 1, `换一轮数据后应经 morphHtml 更新一次正文：${run(O, "MC")}`);
    O.location.hash = "#/host-drw/srv-a"; run(O, "render('keep')");
    const n = pw; run(O, `MC = 0; D.generated = ${NOW} + 1200; render(false)`);
    ok(pw === n && run(O, "MC") === 2, `同一个抽屉换一轮数据：正文与抽屉都应经 morphHtml，不整块写（抽屉写 ${pw - n} 次，morph ${run(O, "MC")} 次）`);
    O.location.hash = "#/hosts/scm"; run(O, "MC = 0; render(true)");
    ok(vw >= 1 && run(O, "MC") === 0, "换页仍整块替换");
  });
};
