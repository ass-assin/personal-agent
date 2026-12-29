"""隔离 worktree 与 Gerrit（refs/for）提交，不自动合并、不改故障单状态。"""
from __future__ import annotations

import hashlib
import os
import re
import subprocess
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CHANGE_ID_RE = re.compile(r"^Change-Id:\s*(I[0-9a-f]{40})\s*$", re.M)
MAX_SUMMARY_CHARS = 50
DEFAULT_SUMMARY = ["按人工确认根因完成最小修复"]


def _sanitize(ticket: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", ticket or "unknown").strip("-") or "unknown"


def _git(repo: Path, *args: str, timeout: int = 300) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=timeout,
    )


def verify_repo(repo: str) -> Path:
    path = Path(repo).expanduser().resolve()
    if not path.is_dir():
        raise RuntimeError(f"仓库目录不存在: {path}")
    proc = _git(path, "rev-parse", "--is-inside-work-tree")
    if proc.returncode != 0 or proc.stdout.strip() != "true":
        raise RuntimeError(f"不是 git 仓库: {path}")
    return path


def _common_git_dir(repo: Path) -> Path:
    proc = _git(repo, "rev-parse", "--git-common-dir")
    if proc.returncode != 0:
        raise RuntimeError(f"读取 git 公共目录失败: {(proc.stderr or proc.stdout)[:200]}")
    raw = Path(proc.stdout.strip())
    if not raw.is_absolute():
        raw = (repo / raw).resolve()
    return raw.resolve()


def _verify_commit(repo: Path, ref: str) -> bool:
    return _git(repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}").returncode == 0


def _short_remote_branch(ref: str) -> str | None:
    """把 refs/remotes/origin/<branch> 或 origin/<branch> 转成目标分支名。"""
    if ref.startswith("refs/remotes/"):
        parts = ref.split("/", 3)
        if len(parts) >= 4 and parts[2] == "origin":
            return parts[3]
    if ref.startswith("origin/"):
        return ref[len("origin/"):]
    return None


def _target_branch_name(base_branch: str, remote: str) -> str:
    if base_branch.startswith("refs/remotes/"):
        parts = base_branch.split("/", 3)
        if len(parts) == 4:
            return parts[3]
    for prefix in (f"refs/remotes/{remote}/", f"{remote}/", "refs/heads/"):
        if base_branch.startswith(prefix):
            return base_branch[len(prefix):]
    return base_branch


def fetch_base(repo: Path, base_branch: str, *, remote: str = "origin") -> dict:
    """拉取远端目标分支，并返回远端最新提交；失败时不回退到本地分支。"""
    branch = _target_branch_name((base_branch or "").strip(), remote)
    if not branch:
        raise RuntimeError("base_branch 不能为空")
    ref = f"{remote}/{branch}"
    remote_ref = f"refs/remotes/{remote}/{branch}"
    refspec = f"refs/heads/{branch}:{remote_ref}"
    proc = _git(repo, "fetch", "--no-tags", remote, refspec)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()[:300]
        raise RuntimeError(f"拉取远端基线失败（{remote}/{branch}）: {detail}")
    commit = _git(repo, "rev-parse", f"{remote_ref}^{{commit}}")
    if commit.returncode != 0:
        raise RuntimeError(f"解析远端基线提交失败: {remote_ref}")
    return {
        "remote": remote,
        "branch": branch,
        "ref": ref,
        "commit": commit.stdout.strip(),
    }


def _resolve_base(repo: Path, base_branch: str, *, fetch: bool = True,
                  remote: str = "origin") -> tuple[str, str | None, str, str]:
    """优先从远端基线起新分支，避免把本地已有修复带进隔离 worktree。

    返回 (start_ref, upstream_ref, target_branch, base_commit)。
    """
    base_branch = (base_branch or "").strip()
    if not base_branch:
        raise RuntimeError("base_branch 不能为空")
    if fetch:
        info = fetch_base(repo, base_branch, remote=remote)
        return info["ref"], info["ref"], info["branch"], info["commit"]
    if base_branch.startswith("refs/remotes/") and _verify_commit(repo, base_branch):
        target = _short_remote_branch(base_branch) or base_branch.rsplit("/", 1)[-1]
        commit = _git(repo, "rev-parse", f"{base_branch}^{{commit}}").stdout.strip()
        return base_branch, base_branch, target, commit
    if base_branch.startswith("origin/") and _verify_commit(repo, base_branch):
        commit = _git(repo, "rev-parse", f"{base_branch}^{{commit}}").stdout.strip()
        return base_branch, base_branch, base_branch[len("origin/"):], commit

    # 优先使用 origin/<branch>，排除本地分支上尚未提交到远端的修复提交。
    remote_ref = f"origin/{base_branch}"
    if _verify_commit(repo, remote_ref):
        commit = _git(repo, "rev-parse", f"{remote_ref}^{{commit}}").stdout.strip()
        return remote_ref, remote_ref, base_branch, commit

    local_ref = f"refs/heads/{base_branch}"
    if _verify_commit(repo, local_ref):
        up = _git(repo, "for-each-ref", "--format=%(upstream:short)", local_ref).stdout.strip()
        if up and _verify_commit(repo, up):
            target = _short_remote_branch(up) or base_branch
            commit = _git(repo, "rev-parse", f"{up}^{{commit}}").stdout.strip()
            return up, up, target, commit
        commit = _git(repo, "rev-parse", f"{local_ref}^{{commit}}").stdout.strip()
        return base_branch, None, base_branch, commit

    if _verify_commit(repo, base_branch):
        commit = _git(repo, "rev-parse", f"{base_branch}^{{commit}}").stdout.strip()
        return base_branch, None, base_branch, commit
    raise RuntimeError(f"找不到基线分支: {base_branch}")


def reset_worktree(worktree: str, base_commit: str, *, clean: bool = True) -> dict:
    """把 worktree 重置到指定基线提交，默认清理未跟踪文件。"""
    wt = verify_repo(worktree)
    base = (base_commit or "").strip()
    if not base:
        raise RuntimeError("缺少基线提交 base_commit")
    if not _verify_commit(wt, base):
        raise RuntimeError(f"找不到基线提交: {base}")
    status_before = _git(wt, "status", "--porcelain")
    if status_before.returncode != 0:
        raise RuntimeError(f"git status 失败: {(status_before.stderr or status_before.stdout)[:200]}")
    head_before = _git(wt, "rev-parse", "HEAD").stdout.strip()
    branch = _git(wt, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    reset = _git(wt, "reset", "--hard", base)
    if reset.returncode != 0:
        raise RuntimeError(f"重置 worktree 失败: {(reset.stderr or reset.stdout)[:300]}")
    cleaned: list[str] = []
    if clean:
        clean_proc = _git(wt, "clean", "-fd")
        if clean_proc.returncode != 0:
            raise RuntimeError(f"清理 worktree 失败: {(clean_proc.stderr or clean_proc.stdout)[:300]}")
        cleaned = [line for line in clean_proc.stdout.splitlines() if line.strip()]
    head_after = _git(wt, "rev-parse", "HEAD").stdout.strip()
    return {
        "ok": True,
        "worktree": str(wt),
        "base_commit": base,
        "branch": branch,
        "head_before": head_before,
        "head_after": head_after,
        "was_dirty": bool(status_before.stdout.strip()),
        "cleaned": cleaned,
    }


def prepare_worktree(repo: str, ticket: str, base_branch: str,
                     path: str | None = None, *, reset_existing: bool = True,
                     fetch: bool = True, remote: str = "origin") -> dict:
    repo_path = verify_repo(repo)
    start_ref, upstream_ref, target_branch, base_commit = _resolve_base(
        repo_path, base_branch, fetch=fetch, remote=remote
    )
    branch = f"fault/{_sanitize(ticket)}"
    target = (
        Path(path).expanduser().resolve()
        if path
        else ROOT / "work" / "fault-fix" / _sanitize(ticket) / "repo"
    )
    reused = False
    branch_reused = False
    reset_info = None
    if target.exists():
        if not reset_existing:
            raise RuntimeError(f"worktree 目标目录已存在: {target}")
        existing = verify_repo(str(target))
        if _common_git_dir(existing) != _common_git_dir(repo_path):
            raise RuntimeError(f"目标 worktree 不属于同一仓库: {target}")
        current_branch = _git(existing, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
        if current_branch != branch:
            raise RuntimeError(
                f"目标 worktree 分支不匹配: 期望 {branch}，实际 {current_branch}"
            )
        reset_info = reset_worktree(str(existing), base_commit, clean=True)
        reused = True
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
        branch_ref = f"refs/heads/{branch}"
        if _verify_commit(repo_path, branch_ref):
            proc = _git(repo_path, "worktree", "add", str(target), branch)
            branch_reused = True
        else:
            proc = _git(repo_path, "worktree", "add", "-b", branch, str(target), start_ref)
        if proc.returncode != 0:
            raise RuntimeError(f"创建 worktree 失败: {(proc.stderr or proc.stdout).strip()[:300]}")
        if branch_reused:
            reset_info = reset_worktree(str(target), base_commit, clean=True)
    if upstream_ref:
        track = _git(target, "branch", f"--set-upstream-to={upstream_ref}", branch)
        if track.returncode != 0:
            raise RuntimeError(
                f"设置 worktree 上游分支失败: {(track.stderr or track.stdout).strip()[:200]}"
            )
    return {
        "base_repo": str(repo_path),
        "worktree": str(target),
        "branch": branch,
        "base_branch": base_branch,
        "base_ref": start_ref,
        "base_commit": base_commit,
        "target_branch": target_branch,
        "upstream": upstream_ref,
        "reused": reused,
        "branch_reused": branch_reused,
        "reset": reset_info,
    }


def ensure_change_id(message: str, ticket: str, branch: str) -> str:
    msg = (message or "").strip()
    if not msg:
        msg = f"BUG:{ticket}"
    if ticket and ticket not in msg:
        msg = f"BUG:{ticket} {msg}"
    if not CHANGE_ID_RE.search(msg):
        seed = f"{ticket}:{branch}:{time.time_ns()}".encode("utf-8")
        cid = hashlib.sha1(seed).hexdigest()
        msg = f"{msg}\n\nChange-Id: I{cid}"
    return msg


def normalize_summary(summary) -> list[str]:
    """规范化提交说明里的修改思路；每条不超过 50 字。"""
    if summary is None:
        return []
    if isinstance(summary, str):
        raw = re.split(r"[\r\n]+", summary)
    else:
        raw = [str(item) for item in summary]
    out: list[str] = []
    for line in raw:
        text = re.sub(r"^\s*[-*•·]\s*", "", str(line)).strip()
        if not text or text.startswith("Change-Id:"):
            continue
        if len(text) > MAX_SUMMARY_CHARS:
            raise RuntimeError(
                f"修改思路条目超过 {MAX_SUMMARY_CHARS} 字（{len(text)} 字）：{text}"
            )
        out.append(text)
    return out


def normalize_known_issues(issues) -> list[str]:
    """规范化需要附在提交信息末尾的已发现问题。"""
    if issues is None:
        return []
    if isinstance(issues, str):
        raw = [issues]
    else:
        raw = [str(item) for item in issues]
    out: list[str] = []
    for item in raw:
        for line in item.splitlines():
            text = re.sub(r"^\s*[-*•·]\s*", "", line).strip()
            if not text or text.startswith("Change-Id:"):
                continue
            if text not in out:
                out.append(text)
    return out


def _append_known_issues(message: str, issues) -> str:
    notes = normalize_known_issues(issues)
    if not notes:
        return message
    body = "\n".join(f"- {note}" for note in notes)
    return f"{message.rstrip()}\n\n发现的问题：\n{body}"


def build_commit_message(
    ticket: str,
    title: str = "",
    summary=None,
    known_issues=None,
) -> str:
    """生成 Gerrit commit message：主题 + 修改思路条目。"""
    clean_ticket = re.sub(r"\s+", "", str(ticket or ""))
    clean_title = re.sub(r"\s+", " ", str(title or "")).strip()
    clean_title = re.sub(r"\s+([，。；：、！？）】》])", r"\1", clean_title)
    subject = f"BUG:{clean_ticket} {clean_title}".strip() if clean_ticket else clean_title
    notes = normalize_summary(summary) or list(DEFAULT_SUMMARY)
    body = "\n".join(f"- {note}" for note in notes)
    message = f"{subject}\n\n{body}"
    return _append_known_issues(message, known_issues)


def _push(repo_path: Path, remote: str, branch: str, ref: str,
          review_script: str | None = None) -> tuple[subprocess.CompletedProcess, str | None]:
    """优先调用 ~/git-review.sh（不抄送评审人），没有可用脚本时直接 push。"""
    script = review_script
    explicit = script is not None
    if script is None:
        env_script = os.environ.get("FAULT_FIX_GIT_REVIEW_SCRIPT")
        if env_script is not None:
            script = env_script
            explicit = True
        else:
            candidate = Path.home() / "git-review.sh"
            script = str(candidate) if candidate.is_file() else ""
    if script:
        sp = Path(script).expanduser()
        if not sp.is_file():
            if explicit:
                raise RuntimeError(f"git-review 脚本不存在: {sp}")
            script = ""
    if script:
        up = _git(repo_path, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}")
        if up.returncode == 0:
            upstream = up.stdout.strip()
            up_branch = _short_remote_branch(upstream)
            if up_branch is None and "/" in upstream:
                up_branch = upstream.split("/", 1)[1]
            if up_branch == branch:
                proc = subprocess.run(
                    ["bash", str(Path(script).expanduser()), "--no-reviewers", "--remote", remote],
                    cwd=str(repo_path),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    timeout=300,
                )
                return proc, str(Path(script).expanduser())
    return _git(repo_path, "push", remote, f"HEAD:{ref}", timeout=300), None


def submit(repo: str, ticket: str, branch: str, *, title: str = "",
           remote: str = "origin", message: str | None = None,
           summary=None, known_issues=None, confirm: bool = False,
           review_script: str | None = None) -> dict:
    """提交当前工作区改动到 Gerrit refs/for/<branch>。"""
    repo_path = verify_repo(repo)
    branch = (branch or "").strip()
    if branch.startswith("refs/heads/"):
        branch = branch[len("refs/heads/"):]
    if not branch or branch == "HEAD" or re.search(r"\s", branch):
        raise RuntimeError(f"非法目标分支: {branch!r}")
    if not confirm:
        raise RuntimeError("提交 Gerrit 需要显式 --confirm")

    status = _git(repo_path, "status", "--porcelain")
    if status.returncode != 0:
        raise RuntimeError(f"git status 失败: {(status.stderr or status.stdout)[:200]}")
    if not (status.stdout or "").strip():
        raise RuntimeError("工作区没有可提交的改动")
    add = _git(repo_path, "add", "-A")
    if add.returncode != 0:
        raise RuntimeError(f"git add 失败: {(add.stderr or add.stdout)[:200]}")
    staged = _git(repo_path, "diff", "--cached", "--quiet")
    if staged.returncode == 0:
        raise RuntimeError("暂存区没有改动")

    if message is not None:
        msg = message.strip()
        first_line = msg.splitlines()[0].strip() if msg else ""
        if ticket and first_line.startswith("BUG:"):
            given = first_line[len("BUG:"):].strip().split(None, 1)[0] if first_line[len("BUG:"):].strip() else ""
            if given != ticket:
                raise RuntimeError(
                    f"提交说明的 BUG 单号 {given} 与关联变更活动号 {ticket} 不一致，"
                    "请使用变更活动号（chgActivity）"
                )
        notes = normalize_summary(summary)
        msg = _append_known_issues(msg, known_issues)
    else:
        notes = normalize_summary(summary)
        msg = build_commit_message(
            ticket, title, notes, known_issues=known_issues
        )
    issue_notes = normalize_known_issues(known_issues)
    msg = ensure_change_id(msg, ticket, branch)
    commit = _git(repo_path, "commit", "-m", msg)
    if commit.returncode != 0:
        raise RuntimeError(f"git commit 失败: {(commit.stderr or commit.stdout)[:300]}")
    sha = _git(repo_path, "rev-parse", "HEAD").stdout.strip()

    ref = f"refs/for/{branch}"
    push, used_script = _push(repo_path, remote, branch, ref, review_script)
    out = {
        "ok": push.returncode == 0,
        "stage": "pushed" if push.returncode == 0 else "push",
        "commit": sha,
        "branch": branch,
        "remote": remote,
        "ref": ref,
        "message": msg,
        "summary": notes,
        "known_issues": issue_notes,
        "review_script": used_script,
        "push_stdout": (push.stdout or "").strip()[-1000:],
        "push_stderr": (push.stderr or "").strip()[-1000:],
    }
    return out
