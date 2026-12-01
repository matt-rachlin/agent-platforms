# Local Completion Scope

Claude Code should treat the following as target-machine work, not speculative edits:

- Detect Fedora release, SELinux mode, cgroup version, rootless Podman setup, NVIDIA driver/toolkit, available GPU memory, filesystem locations, and open ports.
- Select and test Podman Compose vs Quadlet installation.
- Configure SELinux labels and rootless subuid/subgid mappings.
- Validate GPU access for Ollama/vLLM and for any GPU sandbox worker.
- Decide whether PostgreSQL, NATS, and LanceDB run as sibling containers or host services.
- Install and lock current compatible Python/npm dependencies.
- Run the React visual test suite on the actual display.
- Replace the development executor with the Podman backend.
- Configure real model providers without exposing secrets to the browser or logs.
- Prove restart recovery, approval resume, worker loss, cancellation, backup/restore, and sandbox cleanup.
