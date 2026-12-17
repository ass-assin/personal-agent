#!/usr/bin/env bash
# 一键提交并推送到 GitHub。
# 用法:
#   ./tools/push.sh "提交信息"              # 跑全量测试 -> git add -A -> commit -> push
#   ./tools/push.sh --skip-test "提交信息"  # 跳过测试
#   ./tools/push.sh --amend "提交信息"      # 修改最近一次提交后再 push
# 凭据: 默认读取 ~/github.txt（可用 GITHUB_TOKEN_FILE 指定）。
set -euo pipefail

cd "$(dirname "$0")/.."

TOKEN_FILE="${GITHUB_TOKEN_FILE:-$HOME/github.txt}"
RUN_TESTS=1
AMEND=0
COMMIT_MSG=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --skip-test) RUN_TESTS=0; shift ;;
    --amend) AMEND=1; shift ;;
    -h|--help)
      sed -n '2,7p' "$0"; exit 0 ;;
    --) shift; break ;;
    -*) echo "未知选项: $1" >&2; exit 2 ;;
    *) COMMIT_MSG="${COMMIT_MSG}${COMMIT_MSG:+$'\n'}$1"; shift ;;
  esac
done

[[ -n "$COMMIT_MSG" ]] || { echo "错误: 请提供提交信息，例如: $0 \"修复 xxx\"" >&2; exit 2; }
[[ -f "$TOKEN_FILE" ]] || { echo "错误: 找不到 GitHub PAT 文件 $TOKEN_FILE" >&2; exit 1; }

BRANCH="$(git rev-parse --abbrev-ref HEAD)"
echo "== 分支: $BRANCH"

if [[ "$RUN_TESTS" -eq 1 ]]; then
  echo "== 运行测试 (python3 -m pytest)..."
  python3 -m pytest
fi

git add -A
if git diff --cached --quiet && [[ "$AMEND" -eq 0 ]]; then
  echo "== 没有需要提交的变更"
  exit 0
fi

# 防止把明显凭据/个人路径误提交
if git diff --cached --name-only -z | xargs -0 -r grep -InE 'ghp_[A-Za-z0-9]{20,}|/home/[0-9]{6,}@|coclaw_token"?\s*[:=]\s*"?[a-f0-9]{20,}' 2>/dev/null; then
  echo "!! 检测到疑似凭据/个人路径，已中止提交；确认无误后手动提交" >&2
  exit 1
fi

if [[ "$AMEND" -eq 1 ]]; then
  git commit -q --amend -m "$COMMIT_MSG"
else
  git commit -q -m "$COMMIT_MSG"
fi

ASKPASS="$(mktemp)"
trap 'rm -f "$ASKPASS"' EXIT
cat > "$ASKPASS" <<'EOS'
#!/bin/sh
case "$1" in
  *Username*) echo "ass-assin" ;;
  *) echo "$GITHUB_PAT" ;;
esac
EOS
chmod +x "$ASKPASS"

echo "== 推送到 origin/$BRANCH..."
GITHUB_PAT="$(tr -d '\r\n' < "$TOKEN_FILE")" \
  GIT_ASKPASS="$ASKPASS" GIT_TERMINAL_PROMPT=0 \
  git push -u origin "$BRANCH"

git log --oneline -1
echo "== 推送完成"
