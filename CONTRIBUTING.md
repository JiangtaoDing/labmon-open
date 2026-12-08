# 参与 labmon 开发（合作开发者指南）

本文面向**外部贡献者与组内合作开发者**（采用「仅提 PR + 过 Codex 审查」协作路径）。维护者内部的多 agent 总控、分诊与本机部署流程在 [`AGENTS.md`](AGENTS.md) 与 [`docs/dev-workflow.md`](docs/dev-workflow.md)，合作开发者无需执行总控、合并或部署步骤。

---

## 1. 合作边界与权限约定

- **提交路径**：默认以 **Fork 仓库 → 提 PR 到 `SmallSpider0/labmon-open` 的 `main`** 为主路径；已获得仓库写权限的受邀协作者也可直接在本仓库建特性分支提 PR。`main` 分支已启用基础分支保护（禁止直推/强推/删除 `main`，要求 PR + 1 个 Approve + CI 3 项 `tests (3.11)`、`tests (3.12)`、`worker-py38` 全绿，推送新提交会自动作废旧 Approve）。
- **职责分工**：合作开发者负责把 PR 做到 **CI 全绿 + Codex 审查意见全部清盘**；**Approve、squash 合并与部署到看板服务统一由维护者处理**。
- **明确不做的事**：不直推 `main`、不自行执行 `gh pr merge`、不运行 `tools/issue_watch.py` 或 `tools/deploy.py`、不连接或操作任何真实实验室服务器与生产看板。
- **触发 CI 与 Codex 审查**：
  - **维护者与受邀协作者（`OWNER` / `MEMBER` / `COLLABORATOR`，含同仓与 Fork PR）**：统一采用同一套自动请审，不再在 CI 绿后常规手动评论 `@codex review`。推分支开 PR 后，先用 `gh pr view <N> --json mergeable,mergeStateStatus` 确认无冲突（有冲突时 CI 不会触发，须先变基到最新 `origin/main`）。**半成品建议先开 Draft PR**；非 Draft PR 在 `checks` CI 全绿后，仓库工作流（[`.github/workflows/codex-auto-review.yml`](.github/workflows/codex-auto-review.yml)）会自动以维护者身份发单行 `@codex review` 触发首审（不消耗合作者个人 Codex 额度），后续推送新提交或 force-push 待 CI 再绿也会自动复审。
  - **无写权限（外部 Fork PR）**：首次 PR 的 GitHub Actions CI 可能需维护者点击批准运行；出于公开仓库额度保护，不会自动触发 Codex 审查，CI 全绿后由维护者在 PR 下手动评论 `@codex review` 触发（可在 PR 留言提醒维护者）。
- **PR 模板填写**：[`.github/pull_request_template.md`](.github/pull_request_template.md) 兼容维护者内部流程；标有“维护者填写 / 外部合作者可略”的项（急修提交、部署批、向总控复盘）可直接留空或写“略”，小改动或纯文档 PR 的影响清单只需展开涉及的维度，其余合并写“其余维度无关”。
- **设计前先参考成熟项目**：涉及新功能、核心机制/架构演进、调度/推演算法、异构算力/存储、权限协作或重要交互改动，动手前先按 [`docs/interactions.md`「先参考现有成熟项目设计」](docs/interactions.md#先参考现有成熟项目设计)调研成熟开源项目与业界实践，在 Issue 或 PR 说明“查了哪些、借鉴什么、不照搬什么及理由”，既不闭门造车也不引入重型依赖。

---

## 2. 5 分钟本地开发与离线校验

本地校验命令与 CI（[`.github/workflows/checks.yml`](.github/workflows/checks.yml)）完全对齐，全程离线、不弹窗、不发通知、不读宿主机配置与钥匙串。

### 环境要求

- **Python ≥ 3.11**（本机看板与测试用到内置 `tomllib`，无第三方运行时依赖；CI 在 Python 3.11 / 3.12 上运行）
- **Node.js**（`tests.test_pages` 在 node DOM 桩中渲染页面，CI 使用 Node 22；未安装 node 时页面测试组会跳过）
- **`flake8`**（用于检查 F 类静态错误）
- **Python 3.8 语法兼容**：若改动了服务器端脚本或共享底层模块（`labmon/labmon_worker.py`、`labmon/labmon_ephemeral.py`、`labmon/labmon_agent.py`、`labmon/worker/*.py`、`labmon/probe.py`、`labmon/state.py`），须保持 Python 3.8 标准库兼容（避开 `match`、导入时求值的 `list[str]` 注解、`str.removeprefix` 等 3.9+ 特性）

### 安装与校验命令

```bash
# 1. 可编辑安装与 flake8
python3 -m pip install -e .
python3 -m pip install flake8

# 2. 静态检查（只查 F 类）
python3 -m flake8 --select=F --max-line-length=200 labmon tools

# 3. 全量离线单测（隔离状态目录与空主机清单）
LABMON_STATE=$(mktemp -d)
LABMON_HOSTS="$LABMON_STATE/hosts.toml"
: > "$LABMON_HOSTS"
LABMON_STATE="$LABMON_STATE" LABMON_HOSTS="$LABMON_HOSTS" \
  LABMON_NO_NOTIFY=1 LABMON_NO_KEYCHAIN=1 LABMON_LAN=off \
  python3 -m unittest discover -s tests -v
```

改动对应区域时补充以下校验：

- **改动 worker / 探针 / `state.py`（对应 CI `worker-py38` 任务，在 Python 3.8 环境运行）**：

  ```bash
  (cd labmon && \
    python3.8 -m py_compile labmon_worker.py labmon_ephemeral.py labmon_agent.py worker/*.py probe.py && \
    python3.8 -c "import labmon_worker, labmon_ephemeral, labmon_agent, worker, worker.pure, probe")
  python3.8 -m py_compile tools/issue_watch.py labmon/state.py labmon/worker/pure.py
  ```

- **改动页面模板或前端脚本（`labmon/overview.html`、`labmon/page.html`、`labmon/common.js`、`labmon/overview_js/`）**：
  - 单跑页面测试：`LABMON_STATE=$(mktemp -d) LABMON_NO_NOTIFY=1 LABMON_NO_KEYCHAIN=1 LABMON_LAN=off python3 -m unittest tests.test_pages -v`
  - 离线预览核对：`python3 tests/pages/preview.py`（用合成快照起本地预览，在浏览器检查桌面宽屏与 375px 窄屏以及控制台零报错；路由列表与 `--as` 身份切换见 [`tests/pages/README.md`](tests/pages/README.md)）。

---

## 3. 提 PR 前必守 5 条红线

1. **职责边界（不平台化实验代码与环境）**：labmon 负责约定范围内的算力调度、监控、告警与权限；代码同步、环境管理、源码快照/哈希、服务器代码版本管理、强制版本目录、池内实验依赖编排等仍由实验会话按 [`skills/lab-experiments/SKILL.md`](skills/lab-experiments/SKILL.md) 沿 SSH 与共享盘完成，不将其做成平台服务。其余运行期安全红线（平台操作、SSH 长连接、不冗余扫盘、组内服务器只读与权限等）见 [`AGENTS.md`「只守真会出事的规则」](AGENTS.md#只守真会出事的规则)。
2. **公开仓库脱敏（仅用合成数据）**：本仓库公开可读。Issue、PR、评论、源码、测试夹具与截图严禁出现真实主机名/编号、资源池名、项目名、人名、账号、内网地址、令牌、证书私钥、生产日志或私有报告编号；页面截图仅允许使用 `tests/pages/preview.py` 的合成离线预览。
3. **一个概念一处实现与能力声明**：动手前先搜唯一实现表 [`docs/concepts.md`](docs/concepts.md)，已有概念直接复用或扩展，取代旧做法时同提交删旧；新增或改写概念判定函数后全仓 `/usr/bin/grep` 清掉残余手写判断；跨模块消费上游结构（如 `_host_entry()`、`collect()`）须补真实上游构造器集成断言；涉及主机能力或新主机功能须在 `labmon/caps.py` 的 `FEATURE_NEEDS` 声明所需能力与不支持时的自然中文原因，并通过 `tests/test_caps_ratchet.py`。
4. **行为变更同步文档四件套**：改动用户可见行为、页面交互或权限时，同 PR 更新受影响文档并删除旧说法，必核四件套：`docs/workbench.md`、`docs/api.md`、`docs/intro.html`、`labmon/overview_js/help.js`（改动工作流规则时同步 `docs/workflow.html`）。
5. **全中文文案与提交**：Issue/PR 说明、文档、代码注释、页面文字与 commit message 一律使用中文（代码标识符、命令与路径保留原文）；页面提到某人用“这人”或名字，不用“他/她”。

---

## 4. 配合 Codex 审查实战指南

- **触发方式（统一自动请审，仅例外手动补发）**：
  - 维护者与受邀协作者的非 Draft PR 在 `checks` CI 全绿后，统一由工作流自动以维护者身份发送单行 `@codex review` 触发首审与复审（不消耗合作者个人额度，同一 `head_sha` 自动去重）；合作者与 AI 编程助手**不再**在 CI 绿后常规手发 `@codex review`，直接等待自动触发与审查结果即可。尚未准备好审查时请先保持 **Draft PR**，避免提前触发。
  - 仅在例外情况（未自动触发、令牌待续期、Draft 转正后未重跑 `checks`、非协作者外部 PR 或限额恢复需重审）下，才在 CI 全绿后于 PR 下**单独发一条仅包含 `@codex review` 一行的评论**手动补发（无写权限时由维护者代发）。
- **严禁误触发**：PR 正文与普通评论里**不要写带 `@` 的 codex 字样**（会被当成建环境任务而非代码审查）。
- **收到 P1/P2 属实意见 → 同模式全仓扫查**：不要只修单点就 push。应提炼错误模式（Class of Bug），全仓 `/usr/bin/grep` 扫出所有同类调用点、分支与文档一次修齐，补上在旧代码上会失败的测试，并在回复中写清检索模式与已清盘范围。若意见不属实，写清代码或规则依据，不照意见降低需求或关掉测试。
- **连续 2 轮未收敛 → 停下来做根因清盘**：若同一 PR 连续 2 轮复审仍有新增逻辑/同类缺陷，或累计返工提交 ≥ 3 次仍未收敛，停止点状修补，先复盘漏查原因、按切面全仓 `/usr/bin/grep` 重审底层数据契约并跑通本地全量测试（切面过杂时拆分为小 PR），清盘说明贴在 PR 评论后再请审。
- **免重审情形**：若仅因 `main` 前进做了无冲突变基，且 `git range-diff` 显示改动完全不变，在 PR 评论写明即可，无需重新请审；手工解过冲突或改动有变化时须重新请审。

---

## 5. 带自己的 AI 编程助手协作

如果你使用 Claude Code、Codex、Cursor、Antigravity 等 AI 编程助手参与本仓库开发，可在会话开头粘贴以下提示，避免助手误执行维护者内部总控或部署命令：

```text
当前处于 labmon 合作开发者模式（仅提 PR + 过 Codex 审查）。
请先阅读 CONTRIBUTING.md，并遵守 AGENTS.md 中的代码规范、docs/concepts.md 唯一实现表与离线测试要求。
请在独立特性分支完成改动、补齐失败测试与受影响文档，跑通全量离线单测与 flake8，并按 .github/pull_request_template.md 整理 PR 说明。
不要直推 main，不要执行 gh pr merge，不要运行 tools/issue_watch.py 或 tools/deploy.py，也不要连接真实服务器或看板服务。
```

---

## 延伸阅读

- [`README.md`](README.md)：项目导览、命令速查与模块结构
- [`docs/concepts.md`](docs/concepts.md)：唯一实现表（动手前必搜）
- [`docs/interactions.md`](docs/interactions.md)：17 维影响清单与设计说明模板
- [`AGENTS.md`](AGENTS.md) / [`docs/dev-workflow.md`](docs/dev-workflow.md) / [`docs/workflow.html`](docs/workflow.html)：完整规则与维护者内部流程
