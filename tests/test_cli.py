from __future__ import annotations

import pytest

from dev_agent_plugins.cli import main


def test_validate(capsys, tmp_path, monkeypatch):
    monkeypatch.setenv("DAP_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.chdir(tmp_path)
    assert main(["validate"]) == 0
    out = capsys.readouterr().out
    assert "MCP 工具 29 个" in out and "技能 6 个" in out


def test_install_skills(tmp_path, capsys):
    target = tmp_path / "skills"
    assert main(["install-skills", "--target", str(target)]) == 0
    assert sorted(p.name for p in target.iterdir()) == ["codebase-map", "deps-security", "pr-review", "project-memory",
                                                        "task-plan", "test-diagnosis"]
    (target / "pr-review" / "SKILL.md").write_text("local edit", encoding="utf-8")
    assert main(["install-skills", "--target", str(target)]) == 0
    assert "跳过" in capsys.readouterr().out
    assert (target / "pr-review" / "SKILL.md").read_text(encoding="utf-8") == "local edit"
    assert main(["install-skills", "--target", str(target), "--force"]) == 0
    assert (target / "pr-review" / "SKILL.md").read_text(encoding="utf-8").startswith("---")


def test_memory_summary_and_config_errors(make_repo, tmp_path, monkeypatch, capsys):
    root = make_repo({"a.py": "x = 1\n"})
    monkeypatch.setenv("DAP_DATA_DIR", str(tmp_path / "data"))
    assert main(["memory-summary", "--repo", str(root)]) == 0
    assert "项目记忆" in capsys.readouterr().out
    assert main(["memory-summary", "--repo", str(tmp_path / "missing")]) == 2
    assert "错误：" in capsys.readouterr().err
    monkeypatch.setenv("DAP_OFFLINE", "maybe")
    assert main(["validate"]) == 2
    with pytest.raises(SystemExit):
        main([])
