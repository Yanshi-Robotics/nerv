# Candidate distribution (1.0.0)

`components.json` declares NERV's modular release components (`host`, `sim-mujoco`, `driver-ros2`, `driver-lerobot`, and `driver-lerobot-smolvla`) along with legacy `component_migrations`. `constraints/` pins third-party versions separately for `host`, `sim`, `ros2`, `real`, and `real-smolvla`. `world-packs/` declares the four official pure-data World Packs v2 (`tabletop-workbench`, `city-sandbox`, `apt`, and `house`).

The build resolves platform markers (`linux-x86_64`, `windows-x86_64`, `macos-aarch64`) and creates hashed install locks. NERV wheel hashes come from the current build, so rebuilding a candidate cannot reuse stale wheel hashes. Qualified simulation control profiles (`bodies/humanoid-unitree-g1/body.yaml`) bind exact numerical dependencies (`mujoco==3.12.0`, `numpy==2.5.2`, `onnxruntime==1.31.0`). Before resolution, the builder requires those versions to match `release/constraints/sim.txt`, `release/validation.in`, and `release/validation.lock`; every resolved `sim-mujoco` wheel plan is verified again.

Local development runs directly from a checkout via `python3 -B scripts/dev.py` (`~/.nerv/dev/`). Release candidates are built outside the source checkout via `python3 -B scripts/ci_managed.py`, which snapshots indexed source files and worktree edits into an external build workspace, records submodule commits and file hashes, and runs validation without touching your installed `~/.nerv` release.

`build-tools.json` pins Node distribution hashes for each supported target (`linux-x86_64`, `windows-x86_64`, `macos-aarch64`). `build.lock` pins Python build tools and package hashes; `python-artifacts.json` and `uv-artifacts.json` pin bootstrap CPython 3.12.13 and `uv` 0.12.2.

Packaging emits:
- `manifest-v2.json` (`schema: 2`, `config_schema: 2`, modular components, `world_catalog`, decoupled `nerv-web-<ver>.zip`, platform download plans, and SHA-256 receipts)
- `release.json` (`schema: 1`, `config_schema: 2` upgrade pointer so `0.9.1` clients running `nerv update --check` detect `0.9.9` cleanly and guide a one-time `install.sh` / `install.ps1` upgrade)
- `nerv-installer.pyz` (deterministic stdlib zipapp installer), `launch.py`, `install.sh`, `install.ps1`, and `seed-<target>.{sh,ps1}`

A successful build does not install, activate, publish, or restart NERV. Keep hardware and user acceptance separate from CI and package checks.
