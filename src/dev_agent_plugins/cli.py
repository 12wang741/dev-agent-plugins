"""命令行入口 ``dev-agent-plugins``。

- ``mcp``              启动 MCP stdio 服务（DSH / Claude Code / Codex 都用它）
- ``install-skills``   把 SKILL.md 复制到 ``~/.agents/skills``（DSH 与 Codex 共用）或 ``--target`` 指定目录
- ``memory-summary``   打印项目记忆摘要（给支持会话开始 hook 的宿主用，例如 Claude Code 的 SessionStart）
- ``validate``         列出工具和技能，检查工具名
"""

from __future__ import annotations

import argparse
import shutil
import sys
from importlib import resources
from pathlib import Path

from dev_agent_plugins import __version__
from dev_agent_plugins.config import load_settings
from dev_agent_plugins.errors import PluginError


def _skills_root() -> Path:
    return Path(str(resources.files("dev_agent_plugins").joinpath("skills")))


def cmd_mcp(_args: argparse.Namespace) -> int:
    from dev_agent_plugins.mcp_server import serve
    from dev_agent_plugins.registry import build_app

    serve(build_app(load_settings()))
    return 0


def cmd_install_skills(args: argparse.Namespace) -> int:
    target = Path(args.target).expanduser()
    for folder in sorted(path for path in _skills_root().iterdir() if path.is_dir()):
        dest = target / folder.name
        if dest.exists() and not args.force:
            print(f"已存在，跳过（--force 覆盖）：{dest}")
            continue
        if dest.exists():
            shutil.rmtree(dest)
        shutil.copytree(folder, dest)
        print(f"已安装：{dest}")
    return 0


def cmd_memory_summary(args: argparse.Namespace) -> int:
    from dev_agent_plugins.registry import build_app

    app = build_app(load_settings())
    print(app.memory.summary(app.repo({"repo": args.repo} if args.repo else {}), args.max_chars)["markdown"])
    return 0


def cmd_validate(_args: argparse.Namespace) -> int:
    from dev_agent_plugins.mcp_server import TOOL_NAME, tool_table
    from dev_agent_plugins.registry import build_app

    names = [row[0] for row in tool_table(build_app(load_settings()))]
    bad = [name for name in names if not TOOL_NAME.fullmatch(name)]
    if bad or len(set(names)) != len(names):
        raise PluginError(f"工具名不合法或重复：{bad or names}")
    groups: dict[str, list[str]] = {}
    for name in names:
        groups.setdefault(name.split("_")[0], []).append(name)
    print(f"MCP 工具 {len(names)} 个：")
    for prefix, rows in groups.items():
        print(f"  {prefix}（{len(rows)}）：{', '.join(rows)}")
    skills = sorted(path.name for path in _skills_root().iterdir() if (path / "SKILL.md").is_file())
    print(f"技能 {len(skills)} 个：{', '.join(skills)}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="dev-agent-plugins",
                                     description="开发辅助插件：项目记忆 / 代码库地图 / 任务计划与检查点 / 测试与 CI 诊断 / PR 审查 / 依赖与安全")
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("mcp", help="启动 MCP stdio 服务").set_defaults(func=cmd_mcp)
    install = sub.add_parser("install-skills", help="安装 SKILL.md 到 ~/.agents/skills（DSH / Codex）")
    install.add_argument("--target", default="~/.agents/skills")
    install.add_argument("--force", action="store_true")
    install.set_defaults(func=cmd_install_skills)
    summary = sub.add_parser("memory-summary", help="打印项目记忆摘要（会话开始 hook 用）")
    summary.add_argument("--repo", help="仓库目录（默认 DAP_REPO 或当前目录）")
    summary.add_argument("--max-chars", type=int, default=4000)
    summary.set_defaults(func=cmd_memory_summary)
    sub.add_parser("validate", help="检查工具和技能").set_defaults(func=cmd_validate)
    args = parser.parse_args(argv)
    # 命令行的错误边界：PluginError / 配置错误打印中文原因，退出码 2。
    try:
        return int(args.func(args))
    except (PluginError, ValueError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
