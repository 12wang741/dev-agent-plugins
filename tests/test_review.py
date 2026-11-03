from __future__ import annotations

import json

import pytest
from conftest import commit_all, resolve_repo, sh, write

from dev_agent_plugins.errors import PluginError
from dev_agent_plugins.prreview.diff import parse_diff

KEY = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"


@pytest.fixture
def feature(make_repo, make_app):
    root = make_repo({"app/core.py": "def run():\n    return 1\n", "web/ui.ts": "export const x = 1;\n"})
    sh(root, "git", "switch", "-q", "-c", "feature")
    write(root, {
        "app/core.py": "def run():\n    breakpoint()\n    # TODO: remove\n    return 2\n",
        "web/ui.ts": "export const x = 2;\nconsole.log(x);\ndescribe.only('x', () => {});\n",
        "app/settings.py": f"TOKEN = '{KEY}'\n",
        ".env": "DB_PASSWORD=hunter2\n",
        "package.json": json.dumps({"dependencies": {"left-pad": "1.3.0"}}),
    })
    commit_all(root, "feature work")
    return root, make_app(root), resolve_repo(root)


def test_programmatic_checks(feature):
    _root, app, repo = feature
    res = app.review.review(repo)
    assert res["ok"] and res["source"] == "main...HEAD"
    by_cat = {i["category"]: i for i in res["items"] if i["id"].startswith("R")}
    assert by_cat["secrets"]["severity"] == "blocker"
    secret_msgs = " ".join(e["message"] for e in by_cat["secrets"]["evidence"])
    assert KEY not in secret_msgs and "app/settings.py" in {e["file"] for e in by_cat["secrets"]["evidence"]}
    assert ".env" in {e["file"] for e in by_cat["secrets"]["evidence"]}
    debug = {(e["file"], e["line"]) for e in by_cat["debug"]["evidence"]}
    assert {("app/core.py", 2), ("web/ui.ts", 2), ("web/ui.ts", 3)} <= debug
    assert by_cat["tests"]["severity"] == "warn"
    assert by_cat["todo"]["evidence"][0]["line"] == 3
    assert "dependencies" in by_cat
    assert [i["id"] for i in res["items"] if i["id"].startswith("M")] == [f"M{n}" for n in range(1, 8)]
    assert res["items"][0]["category"] == "secrets"  # blocker 排在最前


def test_report_validation_and_render(feature, tmp_path):
    _root, app, repo = feature
    res = app.review.review(repo)
    ids = [i["id"] for i in res["items"]]
    partial = app.review.report(res["review_id"], [{"id": ids[0], "verdict": "issue", "comment": "leaked token"}], "", "comment")
    assert partial["ok"] is False and ids[1] in partial["detail"]
    full = [{"id": i["id"], "verdict": "ok", "comment": "fine"} for i in res["items"]]
    full[0] = {"id": ids[0], "verdict": "issue", "comment": "leaked token"}
    blocked = app.review.report(res["review_id"], full, "summary", "approve")
    assert blocked["ok"] is False and "blocker" in blocked["detail"]
    unknown = app.review.report(res["review_id"], [*full, {"id": "Z9", "verdict": "ok"}], "", "comment")
    assert unknown["ok"] is False and "Z9" in unknown["detail"]
    bad = app.review.report(res["review_id"], [{**full[0], "verdict": "maybe"}, *full[1:]], "", "comment")
    assert bad["ok"] is False
    no_reason = [dict(c) for c in full]
    no_reason[0]["comment"] = ""
    assert app.review.report(res["review_id"], no_reason, "", "comment")["ok"] is False
    done = app.review.report(res["review_id"], full, "Needs work.", "request_changes")
    assert done["ok"] and "❌ 需要修改" in done["markdown"] and "### ❌ R1 密钥与凭据（blocker）" in done["markdown"]
    assert KEY not in done["markdown"]
    with pytest.raises(PluginError):
        app.review.report("r-deadbeef", full, "", "comment")
    with pytest.raises(PluginError):
        app.review.report("../../etc", full, "", "comment")
    with pytest.raises(PluginError):
        app.review.report(res["review_id"], full, "", "merge")


def test_diff_text_without_repo(make_app, tmp_path):
    app = make_app(tmp_path)
    diff = ("diff --git a/src/a.py b/src/a.py\nindex 1..2 100644\n--- a/src/a.py\n+++ b/src/a.py\n"
            "@@ -1,2 +1,3 @@\n def f():\n-    return 1\n+    import pdb; pdb.set_trace()\n+    return 2\n")
    res = app.review.review(None, diff_text=diff)
    assert res["ok"] and res["stats"] == {"files": 1, "added": 2, "removed": 1, "generated_files": 0, "top_level_dirs": ["src"]}
    debug = next(i for i in res["items"] if i["category"] == "debug")
    assert debug["evidence"][0]["line"] == 2
    with pytest.raises(PluginError):
        app.review.review(None)


def test_include_uncommitted_and_untracked(make_repo, make_app):
    root = make_repo({"a.py": "x = 1\n"})
    write(root, {"a.py": "x = 2\n", "new_test.py": "def test_new():\n    assert True\n"})
    app = make_app(root)
    res = app.review.review(resolve_repo(root), include_uncommitted=True)
    assert {f["path"] for f in res["files"]} == {"a.py", "new_test.py"}
    empty = app.review.review(resolve_repo(root))
    assert empty["ok"] is False


def test_parse_diff_renames_and_binary():
    diff = ("diff --git a/old.py b/new.py\nsimilarity index 90%\nrename from old.py\nrename to new.py\n"
            "diff --git a/img.png b/img.png\nnew file mode 100644\nBinary files /dev/null and b/img.png differ\n")
    files = parse_diff(diff)
    assert [(f.path, f.status, f.binary) for f in files] == [("new.py", "renamed", False), ("img.png", "added", True)]
