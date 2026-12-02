"""GitCommitter: deletes are tree entries with sha null; fast-forward only."""
import pytest

from tools.git_commit import GitCommitter


class Fake(GitCommitter):
    def __init__(self, **kw):
        super().__init__(repo="o/r", branch="main", token="t", **kw)
        self.calls = []

    def _req(self, method, url, **kw):
        self.calls.append((method, url, kw.get("json")))
        if url.startswith("/git/ref/"):
            return {"object": {"sha": "head"}}
        if url.startswith("/git/commits/"):
            return {"tree": {"sha": "base"}}
        if url.startswith("/git/trees/head"):
            return {"tree": [{"path": "docs/a.md", "type": "blob"}, {"path": "docs", "type": "tree"},
                             {"path": "x.py", "type": "blob"}]}
        if url == "/git/blobs":
            return {"sha": "blob1"}
        if url == "/git/trees":
            return {"sha": "tree1"}
        if url == "/git/commits":
            return {"sha": "new"}
        return {}


def test_delete_only_commit():
    g = Fake(path_prefix="")
    assert g.commit_files({}, "remove", delete=["docs/a.md"]) == "new"
    tree = next(j for m, u, j in g.calls if u == "/git/trees")["tree"]
    assert tree == [{"path": "docs/a.md", "mode": "100644", "type": "blob", "sha": None}]
    assert ("PATCH", "/git/refs/heads/main", {"sha": "new", "force": False}) in g.calls


def test_add_and_delete_and_list():
    g = Fake()
    g.commit_files({"n/r/f.json": "{}"}, "m", delete=["n/old.json"])
    tree = next(j for m, u, j in g.calls if u == "/git/trees")["tree"]
    assert [e["path"] for e in tree] == ["artifacts/n/old.json", "artifacts/n/r/f.json"]
    assert Fake().list_paths("docs/") == ["docs/a.md"]
    with pytest.raises(ValueError):
        Fake().commit_files({}, "m")
