"""定位仓库、调用 git。git 失败时抛 PluginError（带 git 的原始 stderr），不重试、不猜。"""

from __future__ import annotations

import hashlib
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from dev_agent_plugins.errors import PluginError

_SLUG = re.compile(r"[^A-Za-z0-9_.-]+")
_USERINFO = re.compile(r"^(\w+://)[^@/]+@")


@dataclass(frozen=True)
class Repo:
    root: Path
    id: str
    is_git: bool


def run(cmd: list[str], cwd: Path, *, input_text: str | None = None, timeout: float = 120) -> subprocess.CompletedProcess[str]:
    """运行外部命令（不经过 shell）。找不到程序时抛 PluginError。"""
    try:
        return subprocess.run(cmd, cwd=cwd, input=input_text, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=timeout, check=False)
    except FileNotFoundError as exc:
        raise PluginError(f"找不到命令 {cmd[0]}，请先安装并确认它在 PATH 上。") from exc


def git(root: Path, *args: str, input_text: str | None = None, timeout: float = 120) -> str:
    result = run(["git", *args], root, input_text=input_text, timeout=timeout)
    if result.returncode != 0:
        raise PluginError(f"git {' '.join(args[:3])} 失败（退出码 {result.returncode}）：{result.stderr.strip()[:600]}")
    return result.stdout


def git_ok(root: Path, *args: str) -> bool:
    """只用于「是不是」类问题（某个引用是否存在、是否是祖先），失败就是否定回答。"""
    return run(["git", *args], root).returncode == 0


def normalize_remote(url: str) -> str:
    """去掉用户名 / 令牌、协议差异和 .git 后缀，只用于计算仓库 id（不保存原始地址）。"""
    url = _USERINFO.sub(r"\1", url.strip())
    url = re.sub(r"^git@([^:]+):", r"\1/", url)
    url = re.sub(r"^\w+://", "", url)
    return url.removesuffix(".git").rstrip("/").lower()


def resolve_repo(path: Path | str) -> Repo:
    """把任意目录解析到仓库根。是 git 仓库时 id 来自 origin 地址（同一仓库的不同克隆 / worktree 共用记忆），否则来自绝对路径。"""
    folder = Path(path).expanduser()
    if not folder.is_dir():
        raise PluginError(f"目录不存在：{folder}")
    folder = folder.resolve()
    top = run(["git", "rev-parse", "--show-toplevel"], folder)
    if top.returncode != 0:
        return Repo(folder, _repo_id(folder.name, str(folder)), False)
    root = Path(top.stdout.strip()).resolve()
    remote = run(["git", "remote", "get-url", "origin"], root)
    if remote.returncode == 0 and remote.stdout.strip():
        identity = normalize_remote(remote.stdout)
        name = identity.rstrip("/").rsplit("/", 1)[-1]
    else:
        identity, name = str(root), root.name
    return Repo(root, _repo_id(name, identity), True)


def _repo_id(name: str, identity: str) -> str:
    slug = _SLUG.sub("-", name).strip("-.")[:40] or "repo"
    return f"{slug}-{hashlib.sha1(identity.encode()).hexdigest()[:10]}"


def require_git(repo: Repo) -> Repo:
    if not repo.is_git:
        raise PluginError(f"{repo.root} 不是 git 仓库。")
    return repo


def current_branch(root: Path) -> str:
    """分离 HEAD 时返回空串。"""
    return git(root, "branch", "--show-current").strip()


def head_sha(root: Path) -> str:
    return git(root, "rev-parse", "HEAD").strip()


def dirty_files(root: Path) -> list[str]:
    lines = git(root, "status", "--porcelain=v1", "--untracked-files=all").splitlines()
    return [line[3:] for line in lines if line.strip()]


def list_files(repo: Repo) -> list[str]:
    """仓库里的文件（相对路径）。git 仓库用 ``git ls-files``（含未跟踪但未忽略的文件），否则遍历目录并跳过常见的生成目录。"""
    if repo.is_git:
        out = git(repo.root, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
        return sorted({name for name in out.split("\0") if name and (repo.root / name).is_file()})
    skip = {".git", "node_modules", ".venv", "venv", "__pycache__", "dist", "build", ".mypy_cache", ".pytest_cache"}
    found = []
    for path in repo.root.rglob("*"):
        rel = path.relative_to(repo.root)
        if any(part in skip for part in rel.parts) or not path.is_file():
            continue
        found.append(rel.as_posix())
    return sorted(found)
