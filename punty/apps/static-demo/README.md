# Zero-build workbench

This is a functional browser workbench with no Node build step. FastAPI serves it at `/` in demo mode. It calls `/api/v1`, subscribes to the canonical event stream, sends messages, changes runs, decides approvals, verifies event chains, and refreshes run projections.

It is retained permanently as:

- an offline development UI;
- a smoke-test target;
- a visual/behavioral fallback while the React app is being built;
- a simple diagnostic client when frontend dependencies fail.
