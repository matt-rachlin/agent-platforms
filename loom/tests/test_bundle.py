"""Replay bundles: export layout + manifest, determinism, tar round-trip,
import validation/collision rules, request-hash-verbatim re-landing, and the
portability property — a bundle imported into a store the run never executed
on is a valid content-addressed cache (zero token re-spend on replay).

Offline tests run against a per-run in-memory store; the cache-serve and CLI
tests use the real Postgres-backed EventStore (skip cleanly with no `loom` db,
per conftest).
"""

from __future__ import annotations

import json
import tarfile
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import typer
from typer.testing import CliRunner
from ulid import ULID

from loom.artifacts import ArtifactStore
from loom.bundle import (
    BUNDLE_FORMAT,
    BundleError,
    BundleManifest,
    export_bundle,
    import_bundle,
    register,
)
from loom.events import Event, EventType
from loom.fork import fork_run
from loom.store import EventStore, RunStatus, project
from loom.worker import AgentSpec, LLMResult, StubLLM, ToolCall, run_worker

SHELL_SPEC = AgentSpec(name="b-shell", system_prompt="test", tools=("shell_exec",), model_id="stub")

STAMP = datetime(2026, 7, 11, 12, 0, 0, tzinfo=UTC)


def _uid() -> str:
    return str(ULID())


def _tool_script() -> list[LLMResult]:
    return [
        LLMResult(
            content="",
            tool_calls=(ToolCall(id="c1", name="shell_exec", arguments={"command": "echo hi"}),),
        ),
        LLMResult(content="all done"),
    ]


@dataclass
class _MemStore:
    """Per-run gap-free in-memory store — EventStore's seq semantics, offline."""

    logs: dict[str, list[Event]] = field(default_factory=dict)

    def append_event(self, event: Event) -> Event:
        log = self.logs.setdefault(event.run_id, [])
        stored = event.with_seq(len(log))
        log.append(stored)
        return stored

    def replay(self, run_id: str) -> list[Event]:
        return list(self.logs.get(run_id, []))


def _run_parent(store: _MemStore | EventStore, run_id: str, goal: str) -> list[Event]:
    run_worker(
        SHELL_SPEC,
        goal,
        store,
        llm=StubLLM(_tool_script()),
        run_id=run_id,
        unattended_confirm="allow",
    )
    return store.replay(run_id)


def _manifest(bundle_dir: Path) -> BundleManifest:
    return BundleManifest.model_validate_json((bundle_dir / "manifest.json").read_text())


def _events(bundle_dir: Path) -> list[Event]:
    lines = (bundle_dir / "events.jsonl").read_text().splitlines()
    return [Event.model_validate_json(line) for line in lines if line.strip()]


def _essence(ev: Event) -> tuple[Any, ...]:
    """An event minus its (re-minted-on-import) identity: what fidelity means."""
    return (ev.seq, ev.type, ev.source, ev.request_hash, ev.timestamp, ev.payload)


# --------------------------------------------------------------------------- #
# export — offline
# --------------------------------------------------------------------------- #


def test_export_layout_and_manifest(tmp_path: Path) -> None:
    store = _MemStore()
    parent = _run_parent(store, "bundle-1", "go")

    out = export_bundle(store, "bundle-1", tmp_path, exported_at=STAMP, artifact_root=tmp_path)

    assert out == tmp_path / "bundle-1"
    assert (out / "events.jsonl").exists()
    assert (out / "manifest.json").exists()

    m = _manifest(out)
    assert m.format == BUNDLE_FORMAT
    assert m.run_id == "bundle-1"
    assert m.event_count == len(parent)
    assert (m.seq_first, m.seq_last) == (0, parent[-1].seq)
    assert m.agent is not None
    assert m.agent.name == "b-shell"
    assert m.agent.version is None  # test spec is not in the registry
    assert m.pipeline is None  # not a Mode-B run
    assert m.fork is None  # not a fork
    assert m.artifacts == []
    assert m.exported_at == STAMP

    # events.jsonl round-trips to the exact event stream, ids and all
    assert _events(out) == parent


def test_export_records_fork_provenance(tmp_path: Path) -> None:
    store = _MemStore()
    parent = _run_parent(store, "bundle-2", "go")
    at = parent[-1].seq
    fork_id = fork_run(store, "bundle-2", at)

    out = export_bundle(store, fork_id, tmp_path, exported_at=STAMP, artifact_root=tmp_path)
    m = _manifest(out)
    assert m.fork is not None
    assert m.fork.parent_run_id == "bundle-2"
    assert m.fork.forked_at_seq == at


def test_export_includes_artifact_blobs(tmp_path: Path) -> None:
    store = _MemStore()
    _run_parent(store, "bundle-3", "go")
    art_root = tmp_path / "arts"
    arts = ArtifactStore("bundle-3", root=art_root)
    ref_a = arts.put("notes.md", "# notes")
    ref_b = arts.put("copy.md", "# notes")  # identical content → one blob
    ref_c = arts.put("data.txt", "payload")

    out = export_bundle(
        store, "bundle-3", tmp_path / "dest", exported_at=STAMP, artifact_root=art_root
    )

    m = _manifest(out)
    assert [(a.name, a.sha256, a.size) for a in m.artifacts] == [
        (r.name, r.sha256, r.size) for r in (ref_a, ref_b, ref_c)
    ]
    blobs = sorted(p.name for p in (out / "artifacts" / "blobs").iterdir())
    assert blobs == sorted({ref_a.sha256, ref_c.sha256})  # deduped
    assert (out / "artifacts" / "blobs" / ref_c.sha256).read_bytes() == b"payload"


def test_export_unknown_run_raises(tmp_path: Path) -> None:
    with pytest.raises(BundleError, match="unknown run"):
        export_bundle(_MemStore(), "no-such-run", tmp_path, artifact_root=tmp_path)


def test_export_is_deterministic(tmp_path: Path) -> None:
    store = _MemStore()
    _run_parent(store, "bundle-4", "go")

    a = export_bundle(store, "bundle-4", tmp_path / "a", exported_at=STAMP, artifact_root=tmp_path)
    b = export_bundle(store, "bundle-4", tmp_path / "b", exported_at=STAMP, artifact_root=tmp_path)

    assert (a / "events.jsonl").read_bytes() == (b / "events.jsonl").read_bytes()
    assert (a / "manifest.json").read_bytes() == (b / "manifest.json").read_bytes()


def test_export_tar_packs_the_same_bundle(tmp_path: Path) -> None:
    store = _MemStore()
    _run_parent(store, "bundle-5", "go")

    out = export_bundle(
        store, "bundle-5", tmp_path, tar=True, exported_at=STAMP, artifact_root=tmp_path
    )
    assert out == tmp_path / "bundle-5.tar.gz"
    assert tarfile.is_tarfile(out)

    extracted = tmp_path / "x"
    with tarfile.open(out) as tf:
        tf.extractall(extracted, filter="data")
    inner = extracted / "bundle-5"
    assert (inner / "events.jsonl").read_bytes() == (
        tmp_path / "bundle-5" / "events.jsonl"
    ).read_bytes()
    assert (inner / "manifest.json").read_bytes() == (
        tmp_path / "bundle-5" / "manifest.json"
    ).read_bytes()


# --------------------------------------------------------------------------- #
# import — offline
# --------------------------------------------------------------------------- #


def test_import_relands_events_with_request_hashes_verbatim(tmp_path: Path) -> None:
    store = _MemStore()
    parent = _run_parent(store, "bundle-6", "go")
    out = export_bundle(store, "bundle-6", tmp_path, exported_at=STAMP, artifact_root=tmp_path)

    landed = import_bundle(store, out, new_run_id="bundle-6-copy", artifact_root=tmp_path)
    assert landed == "bundle-6-copy"
    imported = store.replay(landed)

    # the stream is the original modulo identity: seq/type/source/payload/
    # timestamp equal, and request_hash VERBATIM (the zero-respend enabler)
    assert [_essence(e) for e in imported] == [_essence(e) for e in parent]
    assert [e.request_hash for e in imported] == [e.request_hash for e in parent]
    # ids are re-minted (globally unique in the real schema)…
    assert {e.id for e in imported}.isdisjoint({e.id for e in parent})
    # …with caused_by remapped onto the new ids, preserving the causal shape
    old_to_new = {p.id: c.id for p, c in zip(parent, imported, strict=True)}
    for old, new in zip(parent, imported, strict=True):
        expected = old_to_new.get(old.caused_by, old.caused_by) if old.caused_by else None
        assert new.caused_by == expected
    # and the imported run projects identically
    assert project(imported).status is project(parent).status is RunStatus.FINISHED
    assert project(imported).result == "all done"


def test_import_refuses_collision_unless_new_run_id(tmp_path: Path) -> None:
    store = _MemStore()
    _run_parent(store, "bundle-7", "go")
    out = export_bundle(store, "bundle-7", tmp_path, exported_at=STAMP, artifact_root=tmp_path)

    with pytest.raises(BundleError, match="already has events"):
        import_bundle(store, out, artifact_root=tmp_path)  # original id still live
    with pytest.raises(BundleError, match="already has events"):
        import_bundle(store, out, new_run_id="bundle-7", artifact_root=tmp_path)

    landed = import_bundle(store, out, new_run_id="bundle-7-b", artifact_root=tmp_path)
    assert landed == "bundle-7-b"

    # into a FRESH store, the original id imports cleanly (the portability path)
    fresh = _MemStore()
    assert import_bundle(fresh, out, artifact_root=tmp_path) == "bundle-7"


def test_import_restores_artifacts(tmp_path: Path) -> None:
    store = _MemStore()
    _run_parent(store, "bundle-8", "go")
    src_root = tmp_path / "src-arts"
    ref = ArtifactStore("bundle-8", root=src_root).put("notes.md", "# notes")
    out = export_bundle(store, "bundle-8", tmp_path, exported_at=STAMP, artifact_root=src_root)

    dst_root = tmp_path / "dst-arts"
    landed = import_bundle(store, out, new_run_id="bundle-8-b", artifact_root=dst_root)

    restored = ArtifactStore(landed, root=dst_root)
    refs = restored.load_manifest()
    assert [(r.name, r.sha256, r.size) for r in refs] == [(ref.name, ref.sha256, ref.size)]
    assert restored.get(refs[0]) == b"# notes"


def test_import_validates_the_bundle(tmp_path: Path) -> None:
    store = _MemStore()
    _run_parent(store, "bundle-9", "go")
    out = export_bundle(store, "bundle-9", tmp_path, exported_at=STAMP, artifact_root=tmp_path)

    # not a bundle at all
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(BundleError, match=r"no manifest\.json"):
        import_bundle(_MemStore(), empty)
    with pytest.raises(BundleError, match="neither a bundle directory nor a tar"):
        import_bundle(_MemStore(), tmp_path / "nowhere")

    # tampered events.jsonl → sha256 gate refuses before anything lands
    events_path = out / "events.jsonl"
    original = events_path.read_bytes()
    events_path.write_bytes(original + b'{"tampered": true}\n')
    fresh = _MemStore()
    with pytest.raises(BundleError, match="events_sha256"):
        import_bundle(fresh, out)
    assert fresh.logs == {}  # nothing was written
    events_path.write_bytes(original)

    # tampered manifest count → refused
    manifest_path = out / "manifest.json"
    data = json.loads(manifest_path.read_text())
    data["event_count"] += 1
    # keep events_sha256 valid so the count gate itself is exercised
    manifest_path.write_text(json.dumps(data))
    with pytest.raises(BundleError, match="count mismatch"):
        import_bundle(_MemStore(), out)
    data["event_count"] -= 1

    # unsupported format → refused
    data["format"] = "loom-bundle/999"
    manifest_path.write_text(json.dumps(data))
    with pytest.raises(BundleError, match="unsupported bundle format"):
        import_bundle(_MemStore(), out)


def test_import_from_tar(tmp_path: Path) -> None:
    store = _MemStore()
    parent = _run_parent(store, "bundle-10", "go")
    out = export_bundle(
        store, "bundle-10", tmp_path, tar=True, exported_at=STAMP, artifact_root=tmp_path
    )

    fresh = _MemStore()
    landed = import_bundle(fresh, out, artifact_root=tmp_path)
    assert landed == "bundle-10"
    assert [_essence(e) for e in fresh.replay(landed)] == [_essence(e) for e in parent]


def test_round_trip_is_stable(tmp_path: Path) -> None:
    # export → import → export: the second bundle equals the first modulo the
    # re-minted identity (run_id/ids) and the injected timestamp we hold fixed.
    store = _MemStore()
    _run_parent(store, "bundle-11", "go")

    first = export_bundle(
        store, "bundle-11", tmp_path / "1", exported_at=STAMP, artifact_root=tmp_path
    )
    landed = import_bundle(store, first, new_run_id="bundle-11-b", artifact_root=tmp_path)
    second = export_bundle(store, landed, tmp_path / "2", exported_at=STAMP, artifact_root=tmp_path)

    assert [_essence(e) for e in _events(second)] == [_essence(e) for e in _events(first)]
    m1, m2 = _manifest(first), _manifest(second)
    assert (m2.event_count, m2.seq_first, m2.seq_last) == (
        m1.event_count,
        m1.seq_first,
        m1.seq_last,
    )
    assert m2.agent == m1.agent
    assert m2.pipeline == m1.pipeline
    assert m2.artifacts == m1.artifacts
    assert m2.exported_at == m1.exported_at

    # a third hop is byte-stable on events content modulo ids too
    third_id = import_bundle(store, second, new_run_id="bundle-11-c", artifact_root=tmp_path)
    assert [_essence(e) for e in store.replay(third_id)] == [_essence(e) for e in _events(first)]


# --------------------------------------------------------------------------- #
# Postgres-backed: real store, zero-respend portability, CLI (skip w/o loom db)
# --------------------------------------------------------------------------- #


def test_export_import_real_store(store: EventStore, run_id: str, tmp_path: Path) -> None:
    parent = _run_parent(store, run_id, f"go {_uid()}")
    out = export_bundle(store, run_id, tmp_path, exported_at=STAMP, artifact_root=tmp_path)

    m = _manifest(out)
    assert m.event_count == len(parent)
    assert (m.seq_first, m.seq_last) == (0, parent[-1].seq)
    assert _events(out) == parent  # timestamptz survives the JSON round-trip

    # collision on the original id is refused; a fresh id lands
    with pytest.raises(BundleError, match="already has events"):
        import_bundle(store, out, artifact_root=tmp_path)
    landed = import_bundle(store, out, new_run_id=f"test-{_uid()}", artifact_root=tmp_path)
    imported = store.replay(landed)
    assert [_essence(e) for e in imported] == [_essence(e) for e in parent]
    assert [e.request_hash for e in imported] == [e.request_hash for e in parent]


def test_imported_bundle_is_a_cache_source_zero_respend(
    store: EventStore, run_id: str, tmp_path: Path
) -> None:
    # Portability + R4: the run executes ONLY in an offline store; its bundle is
    # imported into Postgres (where the run never executed); a cache-served
    # replay of the same timeline finds every LLM turn on the IMPORTED events —
    # a trap stub proves the model is never consulted (zero token re-spend).
    goal = f"go {_uid()}"  # unique goal → the imported run is the only source
    offline = _MemStore()
    _run_parent(offline, run_id, goal)
    out = export_bundle(offline, run_id, tmp_path, exported_at=STAMP, artifact_root=tmp_path)

    imported_id = f"test-{_uid()}"
    assert import_bundle(store, out, new_run_id=imported_id, artifact_root=tmp_path) == imported_id
    for ev in store.replay(imported_id):
        if ev.type is EventType.LLM_REQUESTED:
            assert ev.request_hash is not None
            hit = store.find_cached_response(ev.request_hash)
            assert hit is not None  # the imported prefix IS the cache

    trap = StubLLM([LLMResult("cache miss — the model was consulted!")])
    replay_id = f"test-{_uid()}"
    state = run_worker(
        SHELL_SPEC,
        goal,
        store,
        llm=trap,
        run_id=replay_id,
        unattended_confirm="allow",
        use_cache=True,
    )

    assert trap.calls == 0  # ZERO token re-spend across the whole timeline
    assert state.status is RunStatus.FINISHED
    assert state.result == "all done"
    responses = [e for e in store.replay(replay_id) if e.type is EventType.LLM_RESPONDED]
    assert responses
    assert all(e.payload.get("cached") is True for e in responses)
    # the imported run is the ONLY possible source (the original never ran here)
    assert all(e.payload.get("cache_source_run") == imported_id for e in responses)


def test_cli_export_and_import(store: EventStore, run_id: str, tmp_path: Path) -> None:
    _run_parent(store, run_id, f"cli {_uid()}")
    app = typer.Typer()
    register(app)
    runner = CliRunner()

    exported = runner.invoke(app, ["export", run_id, "--dest", str(tmp_path)])
    assert exported.exit_code == 0, exported.output
    bundle_dir = tmp_path / run_id
    assert (bundle_dir / "events.jsonl").exists()
    assert (bundle_dir / "manifest.json").exists()
    assert str(bundle_dir) in exported.output

    new_id = f"test-{_uid()}"
    imported = runner.invoke(app, ["import", str(bundle_dir), "--as", new_id])
    assert imported.exit_code == 0, imported.output
    assert new_id in imported.output
    assert [_essence(e) for e in store.replay(new_id)] == [
        _essence(e) for e in store.replay(run_id)
    ]

    # collision without --as → exit 2; unknown run on export → exit 1
    assert runner.invoke(app, ["import", str(bundle_dir)]).exit_code == 2
    assert (
        runner.invoke(app, ["export", f"no-such-{_uid()}", "--dest", str(tmp_path)]).exit_code == 1
    )

    # tar surface
    tarred = runner.invoke(app, ["export", run_id, "--dest", str(tmp_path / "t"), "--tar"])
    assert tarred.exit_code == 0, tarred.output
    tar_path = tmp_path / "t" / f"{run_id}.tar.gz"
    assert tar_path.exists()
    tar_new = f"test-{_uid()}"
    assert runner.invoke(app, ["import", str(tar_path), "--as", tar_new]).exit_code == 0
    assert [_essence(e) for e in store.replay(tar_new)] == [
        _essence(e) for e in store.replay(run_id)
    ]
