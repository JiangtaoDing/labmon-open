#!/bin/sh
# SessionStart hook（.claude/settings.json，#658）：会话启动、续接、压缩、清空之后，查本机总控的等待（tools/issue_watch.py wait）在不在跑。
# 只读本机进程表，不连网、不读令牌。进程模式只认 python 开头的命令行（不算包着它的 shell），点写成 [.]，hook 自己的命令行不会被匹配上。
say="提醒（labmon 总控的等待）："
if ! command -v pgrep >/dev/null 2>&1; then
  echo "${say}本机没有 pgrep，查不了 tools/issue_watch.py wait 在不在跑：主 checkout 里的总控会话自己确认，没在跑就后台重新挂上（AGENTS.md「总控的等待」）。"
elif pids=$(pgrep -f '^[^ ]*python[^ ]* .*issue_watch[.]py wait'); then
  echo "${say}tools/issue_watch.py wait 在跑（进程 $(echo $pids)），不用重挂。"
else
  echo "${say}本机没有 tools/issue_watch.py wait 在跑。主 checkout 里的总控会话先在后台重新挂上：python3 -I tools/issue_watch.py wait --reports-token ~/.config/labmon/reports.token（输出不重定向；上次是非 0 退出的，先看最后几行查原因、处理完再挂，见 AGENTS.md「总控的等待」）。worktree 会话与子 agent 不挂。"
fi
