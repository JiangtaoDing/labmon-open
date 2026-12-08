#!/usr/bin/env python3
"""GitHub Actions 自动请审工具（Issue #885）。

由 `.github/workflows/codex-auto-review.yml` 在 `checks` workflow_run 完成后从默认分支调用，
仅在满足全部安全、权限与去重条件时，才以维护者最小权限 PAT 发送严格单行 `@codex review` 评论。

设计要点（读写分离 + 发评前复核）：
- `decide` 子命令只使用默认 `GITHUB_TOKEN` 执行全部只读查询（PR 查找、状态复核、reviews、
  comments、timeline、同一来源分支的 checks workflow_runs），不接触 `CODEX_REVIEW_PAT` 原文；
  若未配置 PAT（例如外部 fork 仓库）则直接静默跳过（退出码 0）。
- `comment` 子命令仅在 `decide` 输出 `should_comment=true` 后运行：先用默认 `GITHUB_TOKEN`
  重新读取 PR 复核其仍开放、非 Draft、`head.sha == EXPECTED_HEAD_SHA` 且作者仍为协作者，
  全部通过后才使用 `CODEX_REVIEW_PAT` 调用 `POST /repos/{owner}/{repo}/issues/{pr}/comments`，
  正文固定为单行 `@codex review`。
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import os
import re
import sys
from typing import Any
from urllib import error as urlerror
from urllib import parse as urlparse
from urllib import request as urlrequest

ALLOWED_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
CODEX_BOT_LOGIN = "chatgpt-codex-connector[bot]"
REVIEW_COMMENT_BODY = "@codex review"
SERVER_STATE_EVENTS = frozenset({"head_ref_force_pushed", "ready_for_review"})
CODEX_STATE_RE = re.compile(
    r"<!--\s*codex-review-state(?::v\d+)?\s+(\{.*?\})\s*-->",
    re.DOTALL,
)
LINK_NEXT_RE = re.compile(r'<([^>]+)>\s*;\s*rel="next"')

DEFAULT_API_BASE = "https://api.github.com"
API_VERSION = "2022-11-28"
USER_AGENT = "labmon-codex-auto-review"
HTTP_TIMEOUT = 30
MAX_PAGES = 20
MAX_WORKFLOW_RUN_PAGES = 5
PR_RUN_CLOCK_SKEW = timedelta(seconds=60)


@dataclass(frozen=True)
class Decision:
    """自动请审判定结果。"""

    should_comment: bool
    reason: str
    pr_number: int | None = None
    head_sha: str = ""


def parse_iso8601(value: Any) -> datetime | None:
    """将 ISO-8601 时间字符串解析为 UTC datetime；无效输入返回 None。"""
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    if raw.endswith("Z") or raw.endswith("z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def codex_state_matches_sha(body: Any, head_sha: str) -> bool:
    """检查 Codex 摘要评论中的 codex-review-state 是否已记录对应 head_sha。"""
    if not isinstance(body, str) or not body or not head_sha:
        return False
    for match in CODEX_STATE_RE.finditer(body):
        try:
            payload = json.loads(match.group(1))
        except (ValueError, TypeError):
            continue
        if not isinstance(payload, dict):
            continue
        code_review = payload.get("code_review")
        if isinstance(code_review, dict) and code_review.get("commit_sha") == head_sha:
            return True
    return False


def _same_repo_full_name(left: Any, right: Any) -> bool:
    if not isinstance(left, str) or not isinstance(right, str):
        return False
    a = left.strip().lower()
    b = right.strip().lower()
    return bool(a and b and a == b)


def _extract_head_repo(obj: dict[str, Any] | None) -> str:
    if not isinstance(obj, dict):
        return ""
    head_repo = obj.get("head_repository")
    if isinstance(head_repo, dict):
        return (head_repo.get("full_name") or "").strip()
    head = obj.get("head")
    if isinstance(head, dict):
        repo = head.get("repo")
        if isinstance(repo, dict):
            return (repo.get("full_name") or "").strip()
    return ""


def check_pr_eligibility(pr: dict[str, Any] | None, expected_head_sha: str) -> tuple[bool, str]:
    """唯一 PR 资格核验函数（decide 与发评前复核共用）：开放、非 Draft、head 未变、协作者权限。"""
    if not isinstance(pr, dict):
        return False, "pr_not_found"
    if pr.get("state") != "open":
        return False, "pr_not_open"
    if bool(pr.get("draft")):
        return False, "pr_is_draft"
    pr_head_sha = ((pr.get("head") or {}).get("sha") or "").strip()
    if not expected_head_sha or pr_head_sha != expected_head_sha:
        return False, "head_sha_mismatch"
    association = (pr.get("author_association") or "").strip()
    if association not in ALLOWED_ASSOCIATIONS:
        return False, "author_not_collaborator"
    return True, "eligible"


def head_active_since(
    head_sha: str,
    *,
    current_run: dict[str, Any] | None = None,
    workflow_runs: list[dict[str, Any]] | None = None,
    timeline: list[dict[str, Any]] | None = None,
    pr: dict[str, Any] | None = None,
) -> datetime | None:
    """计算当前 head_sha 在 GitHub 服务端成为本 PR 有效 head 的起点时刻（UTC）。

    完全基于 GitHub 服务端时间戳，绝不依赖本地 git commit 的 author/committer 时间，
    也不用其他 SHA 的异步 review 完成时间干扰当前 head 的有效请审记录：
    1. 将同一 PR 来源（event=pull_request、同 head_branch 与 head_repository、且不早于 PR 创建）
       的 checks workflow_runs 按 created_at 升序排列，从最新一条等于 head_sha 的 run 往前追溯
       连续同 head_sha 段的最早 created_at，作为该 head_sha 本轮到达 GitHub 的服务端时刻。
       - 快进推送早已在本地创建的提交 B 时，B 对应的 checks run 创建于推送瞬间，新于旧评论；
       - 重跑同一 head_sha 的 checks（原地 re-run 或同 head_sha 新 run）时，连续段起点保持不变；
       - 先推 B → 回退到 A → 再推回 B 时，中间夹杂 A 断开连续段，起点更新为最新推回 B 的时刻。
    2. 综合 PR 创建时间（pr.created_at）与 timeline 中服务端状态事件（head_ref_force_pushed、
       ready_for_review）的 created_at，取最晚时刻。
    """
    pr_created_at = parse_iso8601(pr.get("created_at")) if isinstance(pr, dict) else None
    pr_floor = (pr_created_at - PR_RUN_CLOCK_SKEW) if pr_created_at is not None else None

    current_run_at = parse_iso8601(current_run.get("created_at")) if isinstance(current_run, dict) else None
    head_branch = ""
    if isinstance(current_run, dict):
        head_branch = (current_run.get("head_branch") or "").strip()
    if not head_branch and isinstance(pr, dict):
        head_branch = ((pr.get("head") or {}).get("ref") or "").strip()
    head_repo = _extract_head_repo(current_run) or _extract_head_repo(pr)

    # 合并历史 runs 与当前触发 run（按 id 去重，避免最终一致性遗漏当前 run）
    merged_runs: list[dict[str, Any]] = []
    seen_ids: set[int] = set()
    for item in list(workflow_runs or []) + ([current_run] if isinstance(current_run, dict) else []):
        if not isinstance(item, dict):
            continue
        run_id = item.get("id")
        if isinstance(run_id, int):
            if run_id in seen_ids:
                continue
            seen_ids.add(run_id)
        merged_runs.append(item)

    matched_runs: list[tuple[datetime, int, str]] = []
    for run in merged_runs:
        if run.get("event") != "pull_request":
            continue
        run_sha = (run.get("head_sha") or "").strip()
        run_at = parse_iso8601(run.get("created_at"))
        if not run_sha or run_at is None:
            continue
        run_branch = (run.get("head_branch") or "").strip()
        if head_branch and run_branch != head_branch:
            continue
        run_repo = _extract_head_repo(run)
        if head_repo and not _same_repo_full_name(run_repo, head_repo):
            continue
        if pr_floor is not None and run_at < pr_floor:
            continue
        if current_run_at is not None and run_at > current_run_at:
            continue
        run_id = run.get("id") if isinstance(run.get("id"), int) else 0
        matched_runs.append((run_at, run_id, run_sha))

    matched_runs.sort(key=lambda item: (item[0], item[1]))

    continuous_head_since: datetime | None = None
    # 从最新匹配的 head_sha 往前找连续同 head_sha 段的最早 created_at
    idx = len(matched_runs) - 1
    while idx >= 0 and matched_runs[idx][2] != head_sha:
        idx -= 1
    while idx >= 0 and matched_runs[idx][2] == head_sha:
        continuous_head_since = matched_runs[idx][0]
        idx -= 1

    candidates: list[datetime] = []
    if continuous_head_since is not None:
        candidates.append(continuous_head_since)
    elif current_run_at is not None:
        candidates.append(current_run_at)

    if pr_created_at is not None:
        candidates.append(pr_created_at)

    for ev in timeline or []:
        if not isinstance(ev, dict):
            continue
        if ev.get("event") not in SERVER_STATE_EVENTS:
            continue
        ev_at = parse_iso8601(ev.get("created_at"))
        if ev_at is not None:
            candidates.append(ev_at)

    return max(candidates) if candidates else None


def check_dedup(
    head_sha: str,
    reviews: list[dict[str, Any]],
    comments: list[dict[str, Any]],
    timeline: list[dict[str, Any]],
    *,
    current_run: dict[str, Any] | None = None,
    workflow_runs: list[dict[str, Any]] | None = None,
    pr: dict[str, Any] | None = None,
) -> tuple[bool, str]:
    """判定当前 head_sha 是否已触发或完成审查。

    返回 (should_skip, reason)。命中任一去重条件即返回 (True, 原因)。
    """
    # ① Codex 机器人已对该 head_sha 提交过 review
    for rev in reviews:
        if not isinstance(rev, dict):
            continue
        user = rev.get("user") or {}
        login = (user.get("login") or "").lower()
        if login == CODEX_BOT_LOGIN and rev.get("commit_id") == head_sha:
            return True, "already_reviewed_by_codex"

    # ② Codex 机器人评论中含 codex-review-state 且 code_review.commit_sha == head_sha
    for comment in comments:
        if not isinstance(comment, dict):
            continue
        user = comment.get("user") or {}
        login = (user.get("login") or "").lower()
        if login == CODEX_BOT_LOGIN and codex_state_matches_sha(comment.get("body"), head_sha):
            return True, "codex_state_matches_head_sha"

    # ③ PR 评论中已存在由协作者（OWNER/MEMBER/COLLABORATOR）发出的严格单行 `@codex review`，
    #    且晚于当前 head_sha 在 GitHub 服务端生效起点（防止非协作者路人评论阻断自动请审，
    #    且仅以服务端 head_active_since 为下界，不受迟到的旧提交 review 完成时间干扰）
    active_since = head_active_since(
        head_sha,
        current_run=current_run,
        workflow_runs=workflow_runs,
        timeline=timeline,
        pr=pr,
    )

    for comment in comments:
        if not isinstance(comment, dict):
            continue
        association = (comment.get("author_association") or "").strip()
        if association not in ALLOWED_ASSOCIATIONS:
            continue
        body = comment.get("body")
        if not isinstance(body, str) or body.strip() != REVIEW_COMMENT_BODY:
            continue
        if active_since is None:
            return True, "already_requested_for_head_sha"
        comment_at = parse_iso8601(comment.get("created_at"))
        if comment_at is not None and comment_at > active_since:
            return True, "already_requested_for_head_sha"

    return False, "eligible"


def _pr_matches_workflow_run(
    pr: dict[str, Any],
    head_sha: str,
    head_branch: str,
    head_repo_full_name: str,
    *,
    strict_repo: bool,
) -> bool:
    head = pr.get("head")
    if not isinstance(head, dict):
        return False
    if head.get("sha") != head_sha:
        return False
    if head_branch and head.get("ref") != head_branch:
        return False
    pr_repo = head.get("repo")
    pr_repo_name = pr_repo.get("full_name") if isinstance(pr_repo, dict) else ""
    if strict_repo:
        if not head_branch or not head_repo_full_name:
            return False
        return _same_repo_full_name(pr_repo_name, head_repo_full_name)
    if head_repo_full_name and pr_repo_name:
        return _same_repo_full_name(pr_repo_name, head_repo_full_name)
    return True


def resolve_pr(client: Any, workflow_run: dict[str, Any]) -> tuple[dict[str, Any] | None, str, int | None]:
    """根据 workflow_run 查找并复核对应的开放 PR（兼容同仓 PR 与外部 fork PR）。"""
    head_sha = (workflow_run.get("head_sha") or "").strip()
    head_branch = (workflow_run.get("head_branch") or "").strip()
    head_repo_full_name = _extract_head_repo(workflow_run)

    raw_prs = workflow_run.get("pull_requests")
    candidates: list[int] = []
    if isinstance(raw_prs, list):
        # 优先尝试 head.sha 匹配的候选项
        ordered = sorted(
            (p for p in raw_prs if isinstance(p, dict) and isinstance(p.get("number"), int) and p["number"] > 0),
            key=lambda p: 0 if ((p.get("head") or {}).get("sha") == head_sha) else 1,
        )
        for item in ordered:
            num = item["number"]
            if num not in candidates:
                candidates.append(num)

    saw_head_mismatch: int | None = None
    saw_closed: int | None = None

    for num in candidates:
        pr = client.get_pr(num)
        if not isinstance(pr, dict):
            continue
        if pr.get("state") != "open":
            if saw_closed is None:
                saw_closed = num
            continue
        if _pr_matches_workflow_run(pr, head_sha, head_branch, head_repo_full_name, strict_repo=False):
            return pr, "matched_from_event", num
        if saw_head_mismatch is None:
            saw_head_mismatch = num

    # workflow_run.pull_requests 为空（外部 fork PR 常见情况）或未直接命中时，分页扫描 open PR 精确匹配
    if head_branch and head_repo_full_name:
        for item in client.list_open_prs():
            if not isinstance(item, dict):
                continue
            if not _pr_matches_workflow_run(item, head_sha, head_branch, head_repo_full_name, strict_repo=True):
                continue
            num = item.get("number")
            if not isinstance(num, int) or num <= 0:
                continue
            pr = client.get_pr(num)
            if isinstance(pr, dict):
                return pr, "matched_from_open_prs", num

    if saw_head_mismatch is not None:
        return None, "head_sha_mismatch", saw_head_mismatch
    if saw_closed is not None:
        return None, "pr_not_open", saw_closed
    return None, "pr_not_found", None


def evaluate_auto_review(
    event: dict[str, Any],
    client: Any,
    *,
    has_pat: bool,
) -> Decision:
    """执行完整的只读判定，返回是否应发送 `@codex review` 评论。"""
    if not has_pat:
        return Decision(False, "no_pat")

    workflow_run = event.get("workflow_run")
    if not isinstance(workflow_run, dict):
        return Decision(False, "missing_workflow_run")

    if workflow_run.get("event") != "pull_request":
        return Decision(False, "not_pull_request_event")

    if workflow_run.get("conclusion") != "success":
        return Decision(False, "run_not_success")

    head_sha = (workflow_run.get("head_sha") or "").strip()
    if not head_sha:
        return Decision(False, "missing_head_sha")

    pr, resolve_reason, resolved_num = resolve_pr(client, workflow_run)
    if pr is None:
        return Decision(False, resolve_reason, resolved_num, head_sha)

    pr_number = pr.get("number")
    if not isinstance(pr_number, int) or pr_number <= 0:
        return Decision(False, "pr_not_found", None, head_sha)

    ok, reason = check_pr_eligibility(pr, head_sha)
    if not ok:
        return Decision(False, reason, pr_number, head_sha)

    reviews = client.list_pr_reviews(pr_number)
    comments = client.list_issue_comments(pr_number)
    timeline = client.list_issue_timeline(pr_number)

    workflow_id = workflow_run.get("workflow_id")
    head_branch = (workflow_run.get("head_branch") or (pr.get("head") or {}).get("ref") or "").strip()
    pr_created_at = parse_iso8601(pr.get("created_at"))
    workflow_runs = client.list_workflow_runs(
        workflow_id=workflow_id if isinstance(workflow_id, int) else None,
        head_branch=head_branch,
        since=pr_created_at - PR_RUN_CLOCK_SKEW if pr_created_at is not None else None,
    )

    should_skip, dedup_reason = check_dedup(
        head_sha=head_sha,
        reviews=reviews,
        comments=comments,
        timeline=timeline,
        current_run=workflow_run,
        workflow_runs=workflow_runs,
        pr=pr,
    )
    if should_skip:
        return Decision(False, dedup_reason, pr_number, head_sha)

    # 结束前复核一次 PR 实时状态，压缩查询期间新推提交/转 Draft/关闭带来的竞态窗口
    latest_pr = client.get_pr(pr_number)
    still_ok, latest_reason = check_pr_eligibility(latest_pr, head_sha)
    if not still_ok:
        return Decision(False, latest_reason, pr_number, head_sha)

    return Decision(True, "eligible", pr_number, head_sha)


def post_review_if_still_eligible(
    pr_number: int,
    expected_head_sha: str,
    *,
    read_client: Any,
    write_client: Any,
) -> tuple[bool, str, int | None]:
    """发评前重新核验 PR 状态与 head_sha，仍满足全部条件才发送严格单行评论。"""
    pr = read_client.get_pr(pr_number)
    ok, reason = check_pr_eligibility(pr, expected_head_sha)
    if not ok:
        return False, reason, None
    resp = write_client.post_review_comment(pr_number)
    comment_id = resp.get("id") if isinstance(resp, dict) else None
    return True, "commented", comment_id if isinstance(comment_id, int) else None


def parse_next_link(link_header: str | None, expected_origin: str) -> str | None:
    """解析 GitHub Link 响应头中的 rel="next" URL，并校验同源避免令牌泄露。"""
    if not link_header:
        return None
    match = LINK_NEXT_RE.search(link_header)
    if not match:
        return None
    next_url = match.group(1).strip()
    parsed = urlparse.urlsplit(next_url)
    origin = f"{parsed.scheme}://{parsed.netloc}".lower()
    if origin != expected_origin.lower():
        return None
    return next_url


class GitHubClient:
    """最小化只用标准库的 GitHub REST API 客户端（支持分页，绝不打印令牌）。"""

    def __init__(
        self,
        repo: str,
        token: str,
        *,
        api_base: str = DEFAULT_API_BASE,
        timeout: int = HTTP_TIMEOUT,
    ) -> None:
        self.repo = repo.strip("/")
        self._token = token
        self.api_base = api_base.rstrip("/")
        parsed = urlparse.urlsplit(self.api_base)
        self._origin = f"{parsed.scheme}://{parsed.netloc}".lower()
        self.timeout = timeout

    def _headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": API_VERSION,
            "User-Agent": USER_AGENT,
        }
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        return headers

    def _request_json(
        self,
        method: str,
        path_or_url: str,
        payload: dict[str, Any] | None = None,
    ) -> tuple[Any, str | None]:
        url = (
            path_or_url
            if path_or_url.startswith("http://") or path_or_url.startswith("https://")
            else f"{self.api_base}{path_or_url}"
        )
        data = None
        headers = self._headers()
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        req = urlrequest.Request(url, data=data, headers=headers, method=method)
        with urlrequest.urlopen(req, timeout=self.timeout) as resp:
            raw = resp.read().decode("utf-8")
            link = resp.headers.get("Link")
            return (json.loads(raw) if raw else None), link

    def _get_paginated(self, path: str, *, max_pages: int = MAX_PAGES) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        next_url: str | None = path
        for _ in range(max_pages):
            if not next_url:
                break
            data, link = self._request_json("GET", next_url)
            if isinstance(data, list):
                results.extend(item for item in data if isinstance(item, dict))
            next_url = parse_next_link(link, self._origin)
        return results

    def get_pr(self, pr_number: int) -> dict[str, Any] | None:
        try:
            data, _ = self._request_json("GET", f"/repos/{self.repo}/pulls/{pr_number}")
            return data if isinstance(data, dict) else None
        except urlerror.HTTPError as exc:
            if exc.code == 404:
                return None
            raise

    def list_open_prs(self) -> list[dict[str, Any]]:
        return self._get_paginated(
            f"/repos/{self.repo}/pulls?state=open&sort=updated&direction=desc&per_page=100"
        )

    def list_pr_reviews(self, pr_number: int) -> list[dict[str, Any]]:
        return self._get_paginated(f"/repos/{self.repo}/pulls/{pr_number}/reviews?per_page=100")

    def list_issue_comments(self, pr_number: int) -> list[dict[str, Any]]:
        return self._get_paginated(f"/repos/{self.repo}/issues/{pr_number}/comments?per_page=100")

    def list_issue_timeline(self, pr_number: int) -> list[dict[str, Any]]:
        return self._get_paginated(f"/repos/{self.repo}/issues/{pr_number}/timeline?per_page=100")

    def list_workflow_runs(
        self,
        *,
        workflow_id: int | None,
        head_branch: str,
        since: datetime | None = None,
        max_pages: int = MAX_WORKFLOW_RUN_PAGES,
    ) -> list[dict[str, Any]]:
        """查询同一工作流在指定分支上的 pull_request runs（用于服务端 head_sha 活跃起点）。"""
        query = "event=pull_request&per_page=100"
        if head_branch:
            query += f"&branch={urlparse.quote(head_branch, safe='')}"
        if workflow_id is not None:
            path = f"/repos/{self.repo}/actions/workflows/{workflow_id}/runs?{query}"
        else:
            path = f"/repos/{self.repo}/actions/runs?{query}"

        results: list[dict[str, Any]] = []
        next_url: str | None = path
        for _ in range(max_pages):
            if not next_url:
                break
            try:
                data, link = self._request_json("GET", next_url)
            except urlerror.HTTPError as exc:
                if exc.code in (403, 404):
                    break
                raise
            runs = data.get("workflow_runs") if isinstance(data, dict) else None
            if not isinstance(runs, list) or not runs:
                break
            reached_floor = False
            for item in runs:
                if not isinstance(item, dict):
                    continue
                results.append(item)
                if since is not None:
                    created_at = parse_iso8601(item.get("created_at"))
                    if created_at is not None and created_at < since:
                        reached_floor = True
            if reached_floor:
                break
            next_url = parse_next_link(link, self._origin)
        return results

    def post_review_comment(self, pr_number: int) -> dict[str, Any]:
        """发送严格单行 `@codex review` 评论（不附带任何多余字符或注释）。"""
        data, _ = self._request_json(
            "POST",
            f"/repos/{self.repo}/issues/{pr_number}/comments",
            payload={"body": REVIEW_COMMENT_BODY},
        )
        return data if isinstance(data, dict) else {}


def _sanitize_output(value: str) -> str:
    return value.replace("\r", " ").replace("\n", " ").strip()


def write_github_outputs(outputs: dict[str, str], output_path: str | None = None) -> None:
    """将判定结果写入 GitHub Actions GITHUB_OUTPUT 文件。"""
    target = output_path if output_path is not None else os.environ.get("GITHUB_OUTPUT", "")
    if not target:
        return
    with open(target, "a", encoding="utf-8") as fh:
        for key, val in outputs.items():
            fh.write(f"{key}={_sanitize_output(val)}\n")


def cmd_decide() -> int:
    has_pat = (os.environ.get("HAS_REVIEW_PAT") or "").strip().lower() == "true"
    if not has_pat:
        print("未配置 CODEX_REVIEW_PAT，静默跳过自动请审。")
        write_github_outputs({"should_comment": "false", "pr_number": "", "head_sha": "", "reason": "no_pat"})
        return 0

    event_path = (os.environ.get("GITHUB_EVENT_PATH") or "").strip()
    repo = (os.environ.get("GITHUB_REPOSITORY") or "").strip()
    token = (os.environ.get("GITHUB_TOKEN") or "").strip()
    api_base = (os.environ.get("GITHUB_API_URL") or DEFAULT_API_BASE).strip()

    if not event_path or not repo:
        print("缺少 GITHUB_EVENT_PATH 或 GITHUB_REPOSITORY，跳过。", file=sys.stderr)
        write_github_outputs({"should_comment": "false", "pr_number": "", "head_sha": "", "reason": "missing_env"})
        return 0

    with open(event_path, "r", encoding="utf-8") as fh:
        event = json.load(fh)

    client = GitHubClient(repo=repo, token=token, api_base=api_base)
    decision = evaluate_auto_review(event, client, has_pat=True)

    pr_str = str(decision.pr_number) if decision.pr_number is not None else ""
    write_github_outputs(
        {
            "should_comment": "true" if decision.should_comment else "false",
            "pr_number": pr_str,
            "head_sha": decision.head_sha,
            "reason": decision.reason,
        }
    )
    if decision.should_comment:
        print(f"PR #{decision.pr_number} 满足自动请审条件（{decision.reason}），准备发送评论。")
    else:
        pr_hint = f"PR #{decision.pr_number} " if decision.pr_number is not None else ""
        print(f"{pr_hint}跳过自动请审：{decision.reason}")
    return 0


def cmd_comment() -> int:
    pat = (os.environ.get("CODEX_REVIEW_PAT") or "").strip()
    if not pat:
        print("未配置 CODEX_REVIEW_PAT，静默跳过评论。")
        return 0

    repo = (os.environ.get("GITHUB_REPOSITORY") or "").strip()
    pr_raw = (os.environ.get("PR_NUMBER") or "").strip()
    expected_head_sha = (os.environ.get("EXPECTED_HEAD_SHA") or "").strip()
    read_token = (os.environ.get("GITHUB_TOKEN") or "").strip()
    api_base = (os.environ.get("GITHUB_API_URL") or DEFAULT_API_BASE).strip()
    if not repo or not pr_raw.isdigit() or int(pr_raw) <= 0 or not expected_head_sha:
        print("缺少有效 GITHUB_REPOSITORY、PR_NUMBER 或 EXPECTED_HEAD_SHA，中止评论。", file=sys.stderr)
        return 1

    pr_number = int(pr_raw)
    # 读写分离：发评前仍用只读 GITHUB_TOKEN 复核 PR 实时状态，仅确认无变化后用 PAT 发评论
    read_client = GitHubClient(repo=repo, token=read_token, api_base=api_base)
    write_client = GitHubClient(repo=repo, token=pat, api_base=api_base)
    try:
        sent, reason, comment_id = post_review_if_still_eligible(
            pr_number,
            expected_head_sha,
            read_client=read_client,
            write_client=write_client,
        )
    except urlerror.HTTPError as exc:
        print(
            f"向 PR #{pr_number} 发送请审评论失败（HTTP {exc.code}）；"
            "请检查 CODEX_REVIEW_PAT 是否过期或缺少 Pull requests: Read and write 权限。",
            file=sys.stderr,
        )
        return 1

    if not sent:
        print(f"PR #{pr_number} 发评前复核未通过（{reason}），跳过发送，等待新提交 checks。")
        return 0

    print(f"已向 PR #{pr_number} 发送单行请审评论（comment_id={comment_id}）。")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="协作者 PR checks 全绿后自动请审工具")
    parser.add_argument("action", choices=("decide", "comment"))
    args = parser.parse_args(argv)
    if args.action == "decide":
        return cmd_decide()
    return cmd_comment()


if __name__ == "__main__":
    raise SystemExit(main())
