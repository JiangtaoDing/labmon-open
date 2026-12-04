// 页面脚本的行为检查统一入口：一个 node 进程里把渲染好的两页脚本装进 DOM 桩，按页面/主题加载 tests/pages/checks/*.js，所有断言的结果以 JSON 打到标准输出。
// 由 tests/test_pages.py 调：node check.js <工作目录> [分组名...]，目录里是渲染出的 overview.html / page.html / login.html、抽出的 *.js 与各份快照 JSON。
// 结果一行一条：{g: 分组, n: 名字, ok: 过没过, d: 没过时的说明}
"use strict";
const {createHarness} = require("./checks/helpers.js");

const W = process.argv[2];
if (!W) {
  process.stderr.write("用法：node tests/pages/check.js <工作目录> [分组名...]\n");
  process.exit(2);
}

const groups = process.argv.slice(3).filter(Boolean);
const groupFilter = groups.length ? new Set(groups) : null;
const ctx = createHarness(W, groupFilter);

const MODULES = [
  "./checks/home.js",
  "./checks/host.js",
  "./checks/fleet.js",
  "./checks/manage.js",
  "./checks/project.js",
  "./checks/timeline.js",
  "./checks/common.js",
  "./checks/account.js",
  "./checks/ephemeral.js",
  "./checks/mobile.js",
  "./checks/help.js",
  "./checks/morph.js",
];

for (const mod of MODULES) {
  require(mod)(ctx);
}

ctx.finish().then(results => process.stdout.write(JSON.stringify(results)));
