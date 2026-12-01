# Decisions in This Bootstrap

1. **Single operator first.** Local identity is represented but enterprise tenancy is deferred.
2. **SQLite demo adapter.** Production authority remains PostgreSQL.
3. **Closed event vocabulary.** Unknown event kinds are rejected.
4. **Hash-chained events.** The local journal records `previous_hash` and `event_hash`.
5. **SSE for run events.** PTY will use WebSocket when the real executor is installed.
6. **Dynamic agents are declarative.** The factory validates definitions and attenuates grants.
7. **Development executor is explicitly non-production.** It is disabled outside demo/local mode unless intentionally enabled.
8. **Static functional UI plus React source.** This permits immediate inspection while preserving the production frontend path.
9. **No direct container socket in the control plane.** The production execution manager must use a constrained broker/socket proxy or dedicated service boundary.
10. **Reference schemas remain normative.** Python models should converge on generated types in a later contract-generation phase.
11. **Artifact objects and artifact records are separate concepts.** The bootstrap content-addresses physical bytes by SHA-256, but permits multiple immutable logical artifact records to refer to the same object so each run can retain its own name, provenance, and metadata.
12. **The GPU pod is a measurement rig, not a served deployment.** The single-container RunPod topology co-locates the control plane, the inference server, and the sandbox runtime, which decision 9 separates on purpose. It is admissible only because it is reached solely over an SSH tunnel on a loopback bind, it reports `production_safe: false` with its withdrawn controls named, and it never fronts traffic. See ADR-020 and `deploy/runtime-profiles/runpod-nested-v1.yaml`.
