# System Information Template

Generated reports belong under `local/system-info/` and should cover:

- Fedora release and kernel
- Wayland/compositor/session
- CPU, memory, filesystem, cgroups
- NVIDIA GPU, driver, VRAM, container toolkit
- Podman version, rootless mode, storage driver, network backend
- SELinux mode and relevant booleans/labels
- Python, uv, Node, npm, Git, Claude Code
- available ports
- user systemd/Quadlet support
- chosen persistent data paths
- installed local model servers

Never include API keys, tokens, environment variable values, private SSH material, or unrelated personal files.
