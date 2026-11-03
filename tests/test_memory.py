from __future__ import annotations

import pytest
from conftest import commit_all, resolve_repo, sh, write

from dev_agent_plugins.errors import PluginError

SRC = {
    "app/db.py": "class Session:\n    def commit(self):\n        return 1\n\ndef connect(url):\n    return Session()\n",
    "README.md": "# demo\n",
}


@pytest.fixture
def ctx(make_repo, make_app):
    root = make_repo(SRC)
    app = make_app(root)
    return root, app, resolve_repo(root)


def add(app, repo, **fields):
    return app.memory.add(repo, fields)


def test_add_search_and_summary(ctx):
    _root, app, repo = ctx
    res = add(app, repo, kind="convention", title="Use connect() for database access",
              body="Always open sessions via app.db.connect; never instantiate Session directly.",
              refs=[{"path": "app/db.py", "symbol": "connect"}], tags=["db"])
    assert res["ok"] and res["entry"]["status"] == "active"
    add(app, repo, kind="pitfall", title="Tests must not hit real network",
        body="pytest runs offline in CI; mock requests with a fake session.")
    add(app, repo, kind="decision", title="Use uv instead of poetry",
        body="Dependencies are managed with uv.", rationale="faster resolver and lockfile support")
    found = app.memory.search(repo, "database session")
    assert found["results"][0]["title"].startswith("Use connect")
    summary = app.memory.summary(repo)
    md = summary["markdown"]
    assert "### " in md and "原因：faster resolver" in md and summary["active"] == 3
    assert md.index("Use connect") < md.index("Tests must not")  # 约定排在坑之前


def test_decision_requires_rationale_and_bad_input_is_ok_false(ctx):
    _root, app, repo = ctx
    res = add(app, repo, kind="decision", title="Pick X", body="We chose X.")
    assert res["ok"] is False and "rationale" in res["detail"]
    res = add(app, repo, kind="nonsense", title="Pick X", body="We chose X.")
    assert res["ok"] is False


def test_duplicate_detection(ctx):
    _root, app, repo = ctx
    first = add(app, repo, kind="convention", title="Run ruff before commit", body="Run ruff check and ruff format before committing.")
    same_title = add(app, repo, kind="convention", title="run ruff  before COMMIT", body="Something else entirely.")
    assert same_title["ok"] is False and same_title["duplicate_of"][0]["id"] == first["entry"]["id"]
    near = add(app, repo, kind="convention", title="Ruff before committing",
               body="Run ruff check and ruff format before committing code.")
    assert near["ok"] is False
    other_kind = add(app, repo, kind="pitfall", title="Run ruff before commit", body="Ruff format rewrote generated files once.")
    assert other_kind["ok"] is True  # 去重只在同类型内


def test_rejects_secrets(ctx):
    _root, app, repo = ctx
    token = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
    res = add(app, repo, kind="pitfall", title="CI token", body=f"use token {token} for the API")
    assert res["ok"] is False and "密钥" in res["detail"]
    assert token not in str(res)
    assert app.memory.list(repo)["count"] == 0


def test_refs_must_exist(ctx):
    _root, app, repo = ctx
    res = add(app, repo, kind="convention", title="Session usage", body="Use Session.commit",
              refs=[{"path": "app/db.py", "symbol": "Session.rollback"}])
    assert res["ok"] is False and "Session.rollback" in res["detail"]
    res = add(app, repo, kind="convention", title="Session usage", body="Use Session.commit",
              refs=[{"path": "../outside.py"}])
    assert res["ok"] is False


def test_stale_marking_never_rewrites_and_never_unstales(ctx):
    root, app, repo = ctx
    entry = add(app, repo, kind="convention", title="Use connect() for database access",
                body="Always go through connect.", refs=[{"path": "app/db.py", "symbol": "connect"}])["entry"]
    write(root, {"app/db.py": "class Session:\n    pass\n\ndef open_session(url):\n    return Session()\n"})
    commit_all(root, "rename connect")
    check = app.memory.check(repo)
    assert [row["id"] for row in check["newly_stale"]] == [entry["id"]]
    listed = app.memory.list(repo, status="stale")["entries"][0]
    assert listed["body"] == "Always go through connect." and "connect" in listed["stale_reason"]
    # 过期条目不出现在默认检索和摘要里，但摘要说明有过期条目
    assert app.memory.search(repo, "connect database")["results"] == []
    assert app.memory.search(repo, "connect database", include_stale=True)["results"]
    assert "过期" in app.memory.summary(repo)["markdown"]
    # 符号恢复后不会自动设回 active，只报告 now_resolves
    write(root, {"app/db.py": SRC["app/db.py"]})
    again = app.memory.check(repo)
    assert again["stale"][0]["now_resolves"] is True
    assert app.memory.list(repo, status="stale")["count"] == 1
    # 显式确认后恢复
    res = app.memory.update(repo, entry["id"], {"status": "active"})
    assert res["ok"] and res["entry"]["status"] == "active" and res["entry"]["stale_reason"] == ""


def test_update_stale_with_broken_refs_is_refused(ctx):
    root, app, repo = ctx
    entry = add(app, repo, kind="pitfall", title="db module quirk", body="connect is slow on first call",
                refs=[{"path": "app/db.py"}])["entry"]
    sh(root, "git", "rm", "-q", "app/db.py")
    app.memory.check(repo)
    res = app.memory.update(repo, entry["id"], {"status": "active"})
    assert res["ok"] is False
    res = app.memory.update(repo, entry["id"], {"refs": [{"path": "README.md"}]})
    assert res["ok"] and res["entry"]["status"] == "active"


def test_update_delete_and_unknown_id(ctx):
    _root, app, repo = ctx
    entry = add(app, repo, kind="convention", title="Docstrings in English", body="Write docstrings in English.")["entry"]
    res = app.memory.update(repo, entry["id"], {"body": "Write docstrings and comments in English."})
    assert res["entry"]["body"].startswith("Write docstrings and comments")
    assert app.memory.delete(repo, entry["id"])["ok"]
    with pytest.raises(PluginError):
        app.memory.delete(repo, entry["id"])


def test_memory_shared_by_clones_of_same_origin(make_repo, make_app, tmp_path):
    a = make_repo(SRC, "clone-a")
    b = make_repo(SRC, "clone-b")
    for root in (a, b):
        sh(root, "git", "remote", "add", "origin", "git@github.com:someone/demo.git")
    app = make_app(a)
    add(app, resolve_repo(a), kind="convention", title="Shared rule", body="Applies to every clone.")
    assert app.memory.list(resolve_repo(b))["count"] == 1
    c = make_repo(SRC, "unrelated")
    assert app.memory.list(resolve_repo(c))["count"] == 0
