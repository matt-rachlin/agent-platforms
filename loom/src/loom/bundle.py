"""Replay bundles — export a run for audit/portability, re-land it anywhere.

A run's event log IS the truth (:mod:`loom.store`), so a *bundle* — the log
serialized to one ``events.jsonl`` plus the run's referenced artifact blobs and
a ``manifest.json`` of provenance — is a complete, self-contained, auditable
snapshot of what happened. :func:`export_bundle` writes one; :func:`import_bundle`
re-lands it (into the same store under a new run id, or into a different store
entirely — the portability path).

The property the import preserves is the same one :mod:`loom.fork` relies on:
every event's ``request_hash`` is kept **verbatim**, so the imported prefix is a
valid content-addressed cache. Re-deriving the run through the worker with
``use_cache=True`` serves every LLM turn from the imported events with zero
token re-spend (R4), even on a box the run never executed on.

Bundle layout (``<dest_dir>/<run_id>/``)::

    events.jsonl            # one Event JSON per line, in seq order
    manifest.json           # provenance + integrity (see BundleManifest)
    artifacts/blobs/<sha>   # content-addressed blobs referenced by the run

``--tar`` packs the same directory into ``<run_id>.tar.gz``.

CLI wiring: :func:`register` mounts ``loom export`` / ``loom import`` onto the
typer app (the same no-edits-to-``cli.py`` seam :mod:`loom.fork` uses).
"""

from __future__ import annotations

import hashlib
import json
import tarfile
import tempfile
from datetime import UTC, datetime
from pathlib import Path

import typer
from pydantic import BaseModel, ConfigDict
from ulid import ULID

from loom.artifacts import ArtifactStore
from loom.commands import FactStore
from loom.events import Event, EventType, typed_payload
from loom.fork import replay_run

#: Bundle format identifier — bumped on any breaking layout/manifest change.
BUNDLE_FORMAT = "loom-bundle/1"

#: Where events land inside a bundle directory.
EVENTS_FILENAME = "events.jsonl"
MANIFEST_FILENAME = "manifest.json"
BLOBS_SUBDIR = "artifacts/blobs"


class BundleError(ValueError):
    """A bundle failed validation (missing files, tampering, collisions)."""


# --------------------------------------------------------------------------- #
# Manifest
# --------------------------------------------------------------------------- #


class AgentInfo(BaseModel):
    """The agent spec the run started under (name from ``RunStarted``; version
    resolved best-effort from the registry — ``None`` for an unregistered spec)."""

    model_config = ConfigDict(frozen=True)

    name: str
    version: str | None = None


class PipelineInfo(BaseModel):
    """Pipeline provenance for a Mode-B run (from the ``RunStarted`` payload)."""

    model_config = ConfigDict(frozen=True)

    name: str
    version: str | None = None


class ForkInfo(BaseModel):
    """The run's own fork point (from :func:`loom.fork.replay_run`)."""

    model_config = ConfigDict(frozen=True)

    parent_run_id: str
    forked_at_seq: int


class BundleArtifact(BaseModel):
    """One referenced artifact: its name and content address (no host paths —
    the absolute ``path`` of an :class:`~loom.artifacts.ArtifactRef` is not
    portable, so a bundle carries only name + sha256 + size)."""

    model_config = ConfigDict(frozen=True)

    name: str
    sha256: str
    size: int


class BundleManifest(BaseModel):
    """The bundle's provenance + integrity record (``manifest.json``)."""

    model_config = ConfigDict(frozen=True)

    format: str
    run_id: str
    event_count: int
    seq_first: int
    seq_last: int
    #: SHA-256 of the ``events.jsonl`` bytes — tamper-evidence for the log.
    events_sha256: str
    agent: AgentInfo | None = None
    pipeline: PipelineInfo | None = None
    fork: ForkInfo | None = None
    artifacts: list[BundleArtifact] = []
    exported_at: datetime


# --------------------------------------------------------------------------- #
# Export
# --------------------------------------------------------------------------- #


def _agent_info(events: list[Event]) -> AgentInfo | None:
    """Agent name from the run's ``RunStarted`` + best-effort registry version.

    The event log records the spec *name* (the durable fact); the version is
    resolved from the live registry when the name is registered — provenance
    metadata, not a load-bearing claim (an unregistered/test spec yields
    ``version=None`` rather than failing the export).
    """
    started = next((e for e in events if e.type is EventType.RUN_STARTED), None)
    if started is None:
        return None
    payload = typed_payload(started)
    version: str | None = None
    try:
        from loom import registry

        version = registry.resolve(payload.agent).version
    except KeyError:
        version = None
    return AgentInfo(name=payload.agent, version=version)


def _pipeline_info(events: list[Event]) -> PipelineInfo | None:
    """Pipeline name+version from the ``RunStarted`` payload (``None`` for an
    interactive/non-pipeline run)."""
    started = next((e for e in events if e.type is EventType.RUN_STARTED), None)
    if started is None:
        return None
    payload = typed_payload(started)
    if payload.pipeline is None:
        return None
    return PipelineInfo(name=payload.pipeline, version=payload.version)


def export_bundle(
    store: FactStore,
    run_id: str,
    dest_dir: Path | str,
    *,
    tar: bool = False,
    exported_at: datetime | None = None,
    artifact_root: Path | str | None = None,
) -> Path:
    """Write a self-contained replay bundle for ``run_id`` under ``dest_dir``.

    The bundle directory ``<dest_dir>/<run_id>/`` holds ``events.jsonl`` (one
    Event JSON per line, seq order), the content-addressed blobs of every
    artifact the run's :class:`~loom.artifacts.ArtifactStore` manifest
    references (integrity-checked against their sha256 at copy time), and a
    ``manifest.json`` (:class:`BundleManifest`). Returns the bundle directory —
    or, with ``tar=True``, the ``<dest_dir>/<run_id>.tar.gz`` it was packed into.

    Deterministic: the same log + the same injected ``exported_at`` produce
    byte-identical ``events.jsonl`` and ``manifest.json``. ``exported_at``
    defaults to now (UTC) only when not supplied — pass a fixed timestamp for a
    reproducible manifest.

    ``artifact_root`` overrides the artifact store root (default
    ``$LOOM_ARTIFACT_ROOT`` / ``~/outputs/loom``). A run with no artifact
    manifest simply bundles zero blobs.

    Raises :class:`BundleError` for an unknown run or a corrupt artifact blob.
    """
    summary = replay_run(store, run_id)
    if not summary.events:
        raise BundleError(f"unknown run {run_id!r} — no events to export")
    stamp = exported_at if exported_at is not None else datetime.now(UTC)

    dest = Path(dest_dir).expanduser()
    bundle_dir = dest / run_id
    bundle_dir.mkdir(parents=True, exist_ok=True)

    # --- events.jsonl: the log itself, one fact per line, in seq order ---
    lines = "".join(ev.model_dump_json() + "\n" for ev in summary.events)
    events_bytes = lines.encode("utf-8")
    (bundle_dir / EVENTS_FILENAME).write_bytes(events_bytes)

    # --- artifact blobs: copy every referenced blob, integrity-checked ---
    art_store = ArtifactStore(run_id, root=artifact_root)
    refs = art_store.load_manifest()
    bundle_artifacts: list[BundleArtifact] = []
    for ref in refs:
        data = art_store.get(ref)
        digest = hashlib.sha256(data).hexdigest()
        if digest != ref.sha256:
            raise BundleError(
                f"artifact {ref.name!r} content does not match its sha256 "
                f"(manifest {ref.sha256[:12]}…, actual {digest[:12]}…) — refusing to export"
            )
        blob_dir = bundle_dir / BLOBS_SUBDIR
        blob_dir.mkdir(parents=True, exist_ok=True)
        blob = blob_dir / ref.sha256
        if not blob.exists():  # identical content bundles once
            blob.write_bytes(data)
        bundle_artifacts.append(BundleArtifact(name=ref.name, sha256=ref.sha256, size=ref.size))

    # --- manifest.json: provenance + integrity ---
    manifest = BundleManifest(
        format=BUNDLE_FORMAT,
        run_id=run_id,
        event_count=len(summary.events),
        seq_first=summary.events[0].seq,
        seq_last=summary.events[-1].seq,
        events_sha256=hashlib.sha256(events_bytes).hexdigest(),
        agent=_agent_info(summary.events),
        pipeline=_pipeline_info(summary.events),
        fork=(
            ForkInfo(
                parent_run_id=summary.fork.parent_run_id,
                forked_at_seq=summary.fork.forked_at_seq,
            )
            if summary.fork is not None
            else None
        ),
        artifacts=bundle_artifacts,
        exported_at=stamp,
    )
    manifest_json = json.dumps(manifest.model_dump(mode="json"), indent=2, sort_keys=True)
    (bundle_dir / MANIFEST_FILENAME).write_text(manifest_json + "\n", encoding="utf-8")

    if not tar:
        return bundle_dir
    tar_path = dest / f"{run_id}.tar.gz"
    with tarfile.open(tar_path, "w:gz") as tf:
        tf.add(bundle_dir, arcname=run_id)
    return tar_path


# --------------------------------------------------------------------------- #
# Import
# --------------------------------------------------------------------------- #


def _load_manifest(bundle_dir: Path) -> BundleManifest:
    manifest_path = bundle_dir / MANIFEST_FILENAME
    if not manifest_path.exists():
        raise BundleError(f"not a bundle: {bundle_dir} has no {MANIFEST_FILENAME}")
    try:
        manifest = BundleManifest.model_validate_json(manifest_path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise BundleError(f"invalid {MANIFEST_FILENAME}: {exc}") from exc
    if manifest.format != BUNDLE_FORMAT:
        raise BundleError(
            f"unsupported bundle format {manifest.format!r} (this loom reads {BUNDLE_FORMAT!r})"
        )
    return manifest


def _load_events(bundle_dir: Path, manifest: BundleManifest) -> list[Event]:
    """Parse + validate ``events.jsonl`` against the manifest (integrity gate)."""
    events_path = bundle_dir / EVENTS_FILENAME
    if not events_path.exists():
        raise BundleError(f"bundle is missing {EVENTS_FILENAME}")
    raw = events_path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if digest != manifest.events_sha256:
        raise BundleError(
            f"{EVENTS_FILENAME} does not match the manifest's events_sha256 "
            f"(manifest {manifest.events_sha256[:12]}…, actual {digest[:12]}…) — "
            "the bundle was modified after export"
        )
    events: list[Event] = []
    for n, line in enumerate(raw.decode("utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            events.append(Event.model_validate_json(line))
        except ValueError as exc:
            raise BundleError(f"{EVENTS_FILENAME} line {n} is not a valid Event: {exc}") from exc
    if len(events) != manifest.event_count:
        raise BundleError(
            f"event count mismatch: manifest says {manifest.event_count}, "
            f"{EVENTS_FILENAME} holds {len(events)}"
        )
    seqs = [ev.seq for ev in events]
    if seqs != list(range(manifest.seq_first, manifest.seq_last + 1)):
        raise BundleError(
            f"seq range mismatch: manifest says {manifest.seq_first}..{manifest.seq_last}, "
            f"{EVENTS_FILENAME} holds {seqs[:3]}…{seqs[-3:] if len(seqs) > 3 else ''}"
        )
    foreign = {ev.run_id for ev in events} - {manifest.run_id}
    if foreign:
        raise BundleError(
            f"events belong to run(s) {sorted(foreign)} but the manifest says {manifest.run_id!r}"
        )
    return events


def _restore_artifacts(
    bundle_dir: Path,
    manifest: BundleManifest,
    target_run_id: str,
    artifact_root: Path | str | None,
) -> None:
    """Re-land the bundle's blobs into an artifact store under the target run.

    Every blob is integrity-checked against its manifest sha256 before landing,
    so a tampered bundle can never poison the content-addressed store.
    """
    if not manifest.artifacts:
        return
    art_store = ArtifactStore(target_run_id, root=artifact_root)
    for ref in manifest.artifacts:
        blob = bundle_dir / BLOBS_SUBDIR / ref.sha256
        if not blob.exists():
            raise BundleError(
                f"bundle is missing the blob for artifact {ref.name!r} ({ref.sha256[:12]}…)"
            )
        data = blob.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        if digest != ref.sha256:
            raise BundleError(
                f"artifact blob {ref.sha256[:12]}… does not match its content "
                f"(actual {digest[:12]}…) — the bundle was modified after export"
            )
        art_store.put(ref.name, data)


def _import_dir(
    store: FactStore,
    bundle_dir: Path,
    *,
    new_run_id: str | None,
    artifact_root: Path | str | None,
) -> str:
    manifest = _load_manifest(bundle_dir)
    events = _load_events(bundle_dir, manifest)
    target = new_run_id or manifest.run_id
    if store.replay(target):
        hint = (
            "pass new_run_id to import under a different id"
            if new_run_id is None
            else "pick a fresh id"
        )
        raise BundleError(f"run {target!r} already has events — refusing to import ({hint})")

    # Re-land the log. Same copy semantics as loom.fork.fork_run: fresh ids
    # (``events.id`` is globally unique, so re-importing into the same store
    # must re-identify), caused_by remapped onto the new ids, and everything
    # else — type, source, payload, timestamp, and crucially ``request_hash`` —
    # preserved VERBATIM, so the imported prefix is a valid content-addressed
    # cache (zero-respend replay, the R4 property).
    id_map: dict[str, str] = {}
    for ev in events:
        new_id = str(ULID())
        id_map[ev.id] = new_id
        copy = Event(
            id=new_id,
            run_id=target,
            seq=0,  # placeholder; the store is the sole seq authority
            type=ev.type,
            source=ev.source,
            caused_by=id_map.get(ev.caused_by, ev.caused_by) if ev.caused_by else None,
            request_hash=ev.request_hash,
            timestamp=ev.timestamp,
            payload=dict(ev.payload),
        )
        store.append_event(copy)

    _restore_artifacts(bundle_dir, manifest, target, artifact_root)
    return target


def import_bundle(
    store: FactStore,
    bundle_path: Path | str,
    *,
    new_run_id: str | None = None,
    artifact_root: Path | str | None = None,
) -> str:
    """Re-land a bundle's events (and artifacts) into ``store``; return the run id.

    ``bundle_path`` is a bundle directory or a ``.tar.gz`` produced by
    :func:`export_bundle`. The manifest is validated first (format, event
    count, seq range, per-event run_id, and the sha256 of ``events.jsonl``) —
    a tampered or truncated bundle is refused before anything is written.

    Events land under ``new_run_id`` when given, else the bundle's original
    ``run_id``; a collision with an existing run is refused (pass
    ``new_run_id``). Each event keeps its ``request_hash`` verbatim, so the
    imported run is a valid content-addressed cache: a ``use_cache=True``
    replay of the same timeline is served from it with zero token re-spend —
    the same property :mod:`loom.fork` relies on. Artifact blobs are restored
    into the artifact store under the target run id, integrity-checked.
    """
    path = Path(bundle_path).expanduser()
    if path.is_dir():
        return _import_dir(store, path, new_run_id=new_run_id, artifact_root=artifact_root)
    if path.is_file() and tarfile.is_tarfile(path):
        with tempfile.TemporaryDirectory(prefix="loom-bundle-") as tmp:
            with tarfile.open(path) as tf:
                tf.extractall(tmp, filter="data")
            root = Path(tmp)
            candidates = [p.parent for p in root.glob(f"*/{MANIFEST_FILENAME}")]
            if (root / MANIFEST_FILENAME).exists():
                candidates.append(root)
            if len(candidates) != 1:
                raise BundleError(
                    f"expected exactly one bundle inside {path.name}, found {len(candidates)}"
                )
            return _import_dir(
                store, candidates[0], new_run_id=new_run_id, artifact_root=artifact_root
            )
    raise BundleError(f"{path} is neither a bundle directory nor a tar archive")


# --------------------------------------------------------------------------- #
# CLI — mounted onto the loom app via register() (same seam as loom.fork)
# --------------------------------------------------------------------------- #


def register(app: typer.Typer) -> None:
    """Mount ``loom export`` / ``loom import`` on ``app``."""

    @app.command("export")
    def export(
        run_id: str = typer.Argument(..., help="Run to export as a replay bundle."),
        dest: str = typer.Option(
            ".", "--dest", help="Directory to write the bundle under (default: cwd)."
        ),
        tar: bool = typer.Option(
            False, "--tar", help="Also pack the bundle into <run_id>.tar.gz and return that."
        ),
    ) -> None:
        """Export a run as a self-contained replay bundle (audit/portability).

        Writes ``<dest>/<run_id>/`` holding events.jsonl (the full log, seq
        order), the run's referenced artifact blobs, and a provenance manifest.
        The bundle re-lands anywhere via ``loom import`` — request hashes are
        preserved, so a cache-served replay of the imported run spends zero
        tokens.
        """
        from loom.store import EventStore

        store = EventStore()
        try:
            out = export_bundle(store, run_id, dest, tar=tar)
        except BundleError as exc:
            typer.echo(str(exc), err=True)
            raise typer.Exit(code=1) from exc
        typer.echo(f"exported {run_id} → {out}")
        typer.echo(f"import with : loom import {out}")

    @app.command("import")
    def import_(
        bundle: str = typer.Argument(..., help="Bundle directory or .tar.gz to import."),
        as_run_id: str = typer.Option(
            "", "--as", help="Land the events under this run id (default: the bundle's own)."
        ),
    ) -> None:
        """Import a replay bundle: validate, then re-land its events + artifacts.

        The manifest and events.jsonl are integrity-checked first; a run-id
        collision is refused unless ``--as`` names a fresh id. The imported run
        keeps every request_hash verbatim, so it is a valid content-addressed
        cache source (zero-respend replay).
        """
        from loom.bus import Bus
        from loom.store import EventStore

        store = EventStore(bus=Bus())
        store.ensure_schema()
        try:
            landed = import_bundle(store, bundle, new_run_id=as_run_id or None)
        except BundleError as exc:
            typer.echo(str(exc), err=True)
            raise typer.Exit(code=2) from exc
        typer.echo(f"imported {bundle} → {landed}")
        typer.echo(f"replay with : loom replay {landed}")
