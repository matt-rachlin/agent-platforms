# Known Operator Context — Verify on Target Host

These are operator-stated project assumptions captured before local discovery. They are useful starting context, **not detected facts**. `scripts/collect-system-info.sh` is authoritative for the current machine.

- Primary target: Fedora Linux under Wayland, with a Hyprland-oriented workstation environment.
- Product mode: local-first, single operator.
- Previously stated desktop hardware: NVIDIA RTX 3080 Ti with 12 GB VRAM and 64 GB system RAM.
- A second Linux machine with an RTX 3060 may be available over the LAN for future remote-worker experiments; do not depend on it in the first local milestone.
- The approved frontend was developed around a desktop viewport approximately 2048 × 1152. Detect the real monitor scale and usable compositor area.
- Rootless Podman is preferred on Fedora, but the installed runtime, SELinux policy, UID mapping, NVIDIA integration, and user-systemd state must be measured.
- The user wants a dense, keyboard-first technical workbench using the Rounded Technical typography and Red Pencil palette in `docs/reference/frontend_mockup_v04.html`.

Do not copy credentials, environment variables, private keys, browser profiles, or unredacted network configuration into reports or commits.
