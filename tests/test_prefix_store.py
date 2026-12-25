"""Content-addressed ordered-prefix keys, durable merge states and namespaced refs."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

from rco import git_ops
from rco.models import PrefixState
from rco.store import Store
from tests import fixtures


def _key(snapshot_digest: str, heads: tuple[str, ...], **overrides) -> str:
    payload = {
        "snapshot_digest": snapshot_digest,
        "base_sha": "a" * 40,
        "ordered_heads": list(heads),
        "git_version": "git version 2.45.0",
        "integration_semantics": {"merge_strategy": "no-ff"},
    }
    payload.update(overrides)
    return git_ops.prefix_key(**payload)


def _tree(repo, commit: str) -> str:
    return git_ops.run_git(["rev-parse", f"{commit}^{{tree}}"], repo).stdout.strip()


def test_prefix_key_is_deterministic_and_order_sensitive():
    heads = ("1" * 40, "2" * 40, "3" * 40)
    first = _key("snap", heads)
    assert first == _key("snap", heads)
    assert first != _key("snap", (heads[1], heads[0], heads[2]))
    assert first != _key("other", heads)
    assert first != _key("snap", heads, base_sha="b" * 40)
    assert first != _key("snap", heads, git_version="git version 2.46.0")
    assert first != _key("snap", heads, integration_semantics={"merge_strategy": "ort"})


def test_recorded_prefix_survives_fresh_store_and_missing_object_is_a_miss(repo_factory):
    repo = repo_factory(fixtures.build_all_compatible)
    snapshot = git_ops.snapshot_local(repo)
    commit = repo.head("pr/1")
    key = _key(snapshot.snapshot_digest(), (commit,))
    state = PrefixState(
        key=key, snapshot_digest=snapshot.snapshot_digest(), base_sha=snapshot.base_sha,
        ordered_ids=("1",), ordered_heads=(commit,), commit=commit,
        tree=_tree(repo, commit), step=1,
    )
    db = repo.path.parent / "prefix.sqlite3"

    with Store(db) as store:
        saved = store.save_prefix(state, repo)
    assert saved.key == key and saved.commit == commit and saved.tree == state.tree

    with Store(db) as store:
        assert store.load_prefix(key) == saved
        assert store.load_prefix(key, repo).commit == commit

    git_ops.run_git(["update-ref", "-d", git_ops.prefix_ref_name(key)], repo)
    (repo.path / ".git" / "objects" / commit[:2] / commit[2:]).unlink()
    with Store(db) as store:
        assert store.load_prefix(key, repo) is None
        assert store.count_prefixes() == 0
        store.save_prefix(state, repo)
        assert store.load_prefix(key, repo) is None


def test_export_prefix_ref_is_namespaced_and_gc_is_bounded(repo_factory):
    repo = repo_factory(fixtures.build_all_compatible)
    commit = repo.head("pr/1")
    keys = ("k1", "k2", "k3")
    refs = [git_ops.export_prefix_ref(repo, key, commit) for key in keys]
    assert refs == [f"refs/rco/prefix/{key}" for key in keys]
    assert dict(git_ops.list_prefix_refs(repo)) == {ref: commit for ref in refs}

    removed = git_ops.gc_prefix_refs(repo, live_keys={"k1"}, max_delete=1, live_refs={"k2"})
    assert len(removed) == 1
    remaining = dict(git_ops.list_prefix_refs(repo))
    assert set(remaining) == {"refs/rco/prefix/k1", "refs/rco/prefix/k2"}
    assert git_ops.gc_prefix_refs(repo, live_keys={"k1", "k2"}, max_delete=10) == ()
    assert len(git_ops.list_prefix_refs(repo)) == 2


def test_concurrent_writers_and_dirty_artifacts_never_corrupt_or_leak(repo_factory, tmp_path):
    repo = repo_factory(fixtures.build_all_compatible)
    snapshot = git_ops.snapshot_local(repo)
    commit = repo.head("main")
    tree = _tree(repo, commit)
    db = tmp_path / "prefix.sqlite3"
    (repo.path / "dirty-artifact.tmp").write_text("mutable build output", encoding="utf-8")

    def write(index: int) -> None:
        key = _key(snapshot.snapshot_digest(), (f"{index:040d}",))
        state = PrefixState(
            key=key, snapshot_digest=snapshot.snapshot_digest(),
            ordered_heads=(commit,), commit=commit, tree=tree,
        )
        with Store(db) as store:
            store.save_prefix(state)

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(write, range(6)))

    with Store(db) as store:
        states = store.list_prefixes()
        assert len(states) == 6
        assert all(state.commit == commit and state.tree == tree for state in states)
        for state in states:
            assert "dirty-artifact" not in str(state.to_dict())
            assert "worktree" not in state.to_dict()
            assert store.load_prefix(state.key, repo) is not None
            git_ops.export_prefix_ref(repo, state.key, commit)
        refs = dict(git_ops.list_prefix_refs(repo))
        assert all(refs.get(git_ops.prefix_ref_name(state.key)) == commit for state in states)
        live = states[0].key
        removed = store.gc_prefixes(live_keys=[live], max_delete=2)
        assert len(removed) == 2 and live not in removed
        assert store.count_prefixes() == 4
