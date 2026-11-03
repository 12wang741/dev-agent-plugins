"""统一 diff（git diff / gh pr diff 输出）解析与获取。"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from dev_agent_plugins.errors import PluginError
from dev_agent_plugins.gitutil import Repo, git, git_ok, require_git, run

_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


@dataclass
class FileDiff:
    path: str
    old_path: str = ""
    status: str = "modified"  # added / deleted / renamed / modified
    binary: bool = False
    added: list[tuple[int, str]] = field(default_factory=list)
    removed: int = 0
    mode_change: str = ""


def parse_diff(text: str) -> list[FileDiff]:
    files: list[FileDiff] = []
    current: FileDiff | None = None
    line_no = 0
    for line in text.splitlines():
        if line.startswith("diff --git "):
            match = re.match(r"^diff --git a/(.+?) b/(.+)$", line)
            if not match:
                raise PluginError(f"无法解析的 diff 头：{line[:200]}")
            current = FileDiff(path=match.group(2), old_path=match.group(1))
            files.append(current)
            continue
        if current is None:
            continue
        if line.startswith("new file mode"):
            current.status = "added"
        elif line.startswith("deleted file mode"):
            current.status = "deleted"
        elif line.startswith("rename to "):
            current.status, current.path = "renamed", line[10:]
        elif line.startswith("new mode "):
            current.mode_change = line[9:]
        elif line.startswith("Binary files ") or line == "GIT binary patch":
            current.binary = True
        elif line.startswith(("+++ ", "--- ")):
            continue
        elif (match := _HUNK.match(line)):
            line_no = int(match.group(1))
        elif line.startswith("+"):
            current.added.append((line_no, line[1:]))
            line_no += 1
        elif line.startswith("-"):
            current.removed += 1
        elif line.startswith(" "):
            line_no += 1
    return files


def default_base(repo: Repo) -> str:
    head = run(["git", "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD"], repo.root)
    if head.returncode == 0 and head.stdout.strip():
        return head.stdout.strip()
    for name in ("origin/main", "origin/master", "main", "master"):
        if git_ok(repo.root, "rev-parse", "--verify", "--quiet", name):
            return name
    raise PluginError("找不到默认的基准分支（origin/HEAD、main、master 都不存在）；请传 base。")


def get_diff(repo: Repo, base: str = "", head: str = "HEAD", include_uncommitted: bool = False,
             pr: str = "") -> tuple[str, str]:
    """返回 (diff 文本, 来源说明)。"""
    if pr:
        if not re.fullmatch(r"\d+|https://\S+", pr):
            raise PluginError("pr 是 PR 号或 PR 链接。")
        proc = run(["gh", "pr", "diff", pr, "--color", "never"], repo.root, timeout=120)
        if proc.returncode != 0:
            raise PluginError(f"gh pr diff 失败：{proc.stderr.strip()[:500]}")
        return proc.stdout, f"PR {pr}（gh pr diff）"
    require_git(repo)
    base = base or default_base(repo)
    for ref in (base, head):
        if not git_ok(repo.root, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"):
            raise PluginError(f"找不到提交 {ref}。")
    merge_base = git(repo.root, "merge-base", base, head).strip()
    args = ["diff", "--no-color", "--no-ext-diff", "--find-renames", merge_base]
    if not include_uncommitted:
        args.append(head)
    elif head != "HEAD":
        raise PluginError("include_uncommitted 只能和 head=HEAD 一起用。")
    text = git(repo.root, *args)
    source = f"{base}...{head}" + ("（含未提交改动）" if include_uncommitted else "")
    if include_uncommitted:  # 未跟踪的新文件不在 git diff 里，单独补上
        untracked = [n for n in git(repo.root, "ls-files", "-z", "--others", "--exclude-standard").split("\0") if n]
        for name in untracked:
            proc = run(["git", "diff", "--no-color", "--no-index", "--", "/dev/null", name], repo.root)
            text += proc.stdout  # --no-index 有差异时退出码是 1，属正常
    return text, source
