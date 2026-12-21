# AGENTS.md · NERV

Machine-facing entry point for `NERV` (`1.2.3`). Humans: read `README.md` and `CONTRIBUTING.md`.

## Layering rules

| Layer | Directory | May contain task/robot knowledge? |
|---|---|---|
| Interfaces | `src/nerv/nerve/` | No. Types and message shapes only. |
| Brain Core | `src/nerv/brain_core/` | No. Persistent World/Robot/Brain identity, observation receipts, control authority, and Run journals. Zero model providers or chat loops. |
| Platform | `src/nerv/platform/` | No. Registry, sessions, safety gate, launcher, trust store, capability resolver, HTTP, CLI, MCP host bridge. |
| World Packs v2 | `src/nerv/world_packs.py` | No. Pure-data World Pack verification, content-addressed storage (`resources/worlds/`), and activation (`$NERV_HOME/world-packs/`). |
| Runtime SDK | `packages/nerv-runtime-sdk/` | No. Hardware-independent protocol 3.2, discovery, worker server, and bounded control dispatch. |
| Real LeRobot adapter | `packages/nerv-runtime-lerobot/` | Yes. Native LeRobot 0.6.1 device, ACT/SmolVLA backends, and offline setup (`driver-lerobot`, `driver-lerobot-smolvla`). |
| Pure-Python ROS 2 driver | `packages/nerv-runtime-ros2/` | Yes. Pure-Python ROS 2 Jazzy Zenoh driver provider (`driver-ros2`; zero MuJoCo dependency). |
| MuJoCo-ROS 2 world bridge | `packages/nerv-bridge-mujoco-ros2/` | Yes. Simulation-side MuJoCo-to-ROS 2 bridge (`nerv-world-ros2`, traffic lights, LiDAR sim; ships inside `sim-mujoco`). |
| Simulation body & runtime | `src/nerv/body/`, `src/nerv/runtime/` | Families (`families/`) own verbs, closed loops, and sensor summaries. Buses are endpoints. |
| World node & plugins | `src/nerv/world/`, `src/nerv/world/plugins/` | Physics, motor firmware, cameras, clearance rays, shared multi-robot composition, built-in data-driven builders (`tabletop_workbench`). |
| Registry & assets | `bodies/`; `nerv-assets/` submodule | Data descriptors (`body.yaml`, `world.yaml`, `guidance.md`) and scene assets (6 robots, 5 clean maps). |
| Examples | `examples/` | Standalone reference plugins (e.g. `examples/calculator-tool/`, `examples/inspection-runtime/`). |

**Placement test:** *Would this code still make sense against a different body, world, or external Agent?* If not, it belongs in a family, runtime adapter, world node, or registry entry — never in `src/nerv/platform/` or `src/nerv/brain_core/`.

## Where each fact lives

| Fact | Lives in |
|---|---|
| What a body can do (verbs, kinds, buses) | Its family/adapter + `bodies/<name>/body.yaml` (all 6 packaged in Host wheel) |
| Official modular runtime components | `release/components.json` (`host`, `sim-mujoco`, `driver-ros2`, `driver-lerobot`, `driver-lerobot-smolvla`) |
| Official pure-data World Pack manifests | `release/world-packs/*.json` (`tabletop-workbench`, `city-sandbox`, `apt`, `house`) |
| Which motion policy drives a skill | `bodies/<name>/body.yaml` `skills.<verb>.policy` (`managed:<id>`) -> `$NERV_HOME/motion-policies/` & `motion-bindings/` |
| Which bodies a world can host | `nerv-assets/<name>/world.yaml` `supports` (`nerv-assets/` submodule; ships no policies) |
| Every host platform tunable | `src/nerv/config.py` (`NERV_*` env, `.env`) |
| Tunables of a node | Its YAML entry and CLI args; nodes never import `config.py` |
| Approved node manifests (SHA-256) | `$NERV_HOME/trust.json` (keyed by `body:<profile>:<mode>` for managed nodes, `body:<name>` for external attachments) |
| Execution history & logs | `$NERV_HOME/memory/sessions/<id>/events.jsonl` (authoritative), `<id>.json`, `$NERV_HOME/projects/` |

## Architecture & safety boundaries (1.2.3)

- **External Agents only:** NERV ships no built-in LLM provider, chat UI, or conversation loop. External Agents connect to a paired, running Host across a dual-plane external boundary: the **control plane** via stdio (`nerv mcp --workspace` with 17 workspace orchestration tools; `nerv mcp --client ID` with optional `--brain ID` for Mode A or `--home ~/.nerv/dev/home` for local dev) or authenticated loopback Streamable HTTP (`/api/agent/mcp`, with `resources/subscribe`), and the **high-frequency data plane** via authenticated loopback binary WebSockets (`/api/agent/stream` for sensor streams and `/api/agent/setpoint` for bounded continuous setpoints). Official simulation maps install via `nerv worlds install-pack --all`. Companion swarm orchestrators such as `nerv-harness` live in separate repositories and connect strictly through this authenticated external dual-plane boundary without bypassing Brain Core authority, safety gates, or sensor-only isolation.
- **Single-home release + out-of-tree dev:** `nerv preview` and `NERV_CHANNEL` are retired. Installed releases run under `NERV_HOME` (default `~/.nerv`) and upgrade via `nerv update`; local source development runs via `python3 -B scripts/dev.py` under `~/.nerv/dev/`.
- **Resource vs Run lifetime:** Operator-owned `WorldInstance`, `RobotInstance`, `BrainInstance`, and real device attachments outlive `Run` and Agent connections. Opening the console or starting a Run never creates/restarts physics or energizes hardware implicitly.
- **No ground truth to Agents:** External Agents see sensors only; `/status`, `/operator/geometry`, and chase cameras are for human operators.
- **Safety gate & authority:** Sessions start disarmed. Arming, pairing, real connection, disconnect, and torque release are operator actions. Every body action passes `platform/gate.py` and Runtime Protocol 3.2 bounded control grants (`_meta["nerv/control"]`). Host restart disarms all sessions and interrupts active Runs without replaying motion. Browser polling never renews external Agent supervision.
- **G1 qualification lock:** Never modify the 13 SHA-256 locked G1 files (listed in `tests/test_skill_transition_contract.py`) or the `{actuators, locomotion, sensors}` keys of `bodies/humanoid-unitree-g1/body.yaml` (`profile_sha256`) unless running a dedicated re-qualification wave.
- **Hardware & evidence separation:** Physical commands are run by a human operator; unverified bindings remain `verified: false`. Go2 motion remains unavailable until its complete deployment contract and stopping envelope are verified. Keep source checks, CPU software/simulation tests, fixed-candidate checks, independent Agent trials, and physical acceptance strictly separate.

## Engineering discipline & self-checks

1. **Every wave ends in a commit.** Commit subjects and bodies are **English only** (concise subject + detailed bulleted body covering changes, design decisions, compatibility/migration impact, and actual validation/unverified gaps). Never add Chinese translations/footers or `Co-Authored-By` trailers. Never push, tag, or replace Stable `~/.nerv` (`0.9.1`) without explicit per-session authorization.
2. **Placement test first:** Wrong layer does not merge.
3. **Platform cleanliness gate (0 non-comment hits):**
   ```bash
   grep -rnE 'g1|so101|mujoco|apt2|gripper|walk|lekiwi|ros2' src/nerv/platform/
   ```
4. **Dead-config gate (0 dead items; keep `.env.example` in sync):**
   ```bash
   for n in $(grep -oE '^[A-Z][A-Z0-9_]+' src/nerv/config.py | sort -u); do
     c=$(grep -rIn -w "$n" src/ | grep -v 'src/nerv/config.py' | wc -l)
     [ "$c" -eq 0 ] && echo "DEAD: $n"
   done
   ```
5. **Placeholders are declared, never buried:** `grep -rn 'PLACEHOLDER' src/ || echo "(no placeholders)"`
6. **Tests before touching control/safety hearts:** Always cover `platform/gate.py`, `platform/robot_tasks.py`, and `brain_core/` with failure tests before modifying them.
7. **Whole sets are appended to, never replaced** (registry entries, README tables, `.env.example`).
8. **Claimed tests and capabilities must exist.** Verify public READMEs with `python3 -B scripts/check_readme.py` and source hygiene with `python3 -B scripts/check_source_clean.py`.

Standard checks (using `PYTHONDONTWRITEBYTECODE=1` and the out-of-tree dev venv from `scripts/dev.py --print-python`):
```bash
DEV_PY=$(python3 -B scripts/dev.py --print-python)
PYTHONDONTWRITEBYTECODE=1 "$DEV_PY" -B -m pytest tests -q
PYTHONDONTWRITEBYTECODE=1 "$DEV_PY" -B -m ruff check --no-cache src tests packages scripts
python3 -B scripts/check_readme.py
python3 -B scripts/check_source_clean.py
```

## Managed storage & local machine facts

- **Author checkout:** Keep all local dev artifacts out-of-tree via `scripts/dev.py` (never hardcode workstation paths in public files).
- **Zero checkout pollution:** Run local dev via `python3 -B scripts/dev.py` (`~/.nerv/dev/{venv,home,frontend}`) and build release candidates via `python3 -B scripts/ci_managed.py` (Python 3.12 + uv 0.12.2). **Never** create `.venv`, `node_modules`, `__pycache__`, `.ruff_cache`, build output, or dependency symlinks inside the author checkout, and never borrow course or unrelated project venvs.
- **Secrets:** Never read `.env` values; Jeff manages local keys directly.
- **Ports:** Stable host `127.0.0.1:8170` (never stop/restart without explicit authorization), frontend dev `127.0.0.1:8100`, launched node pool `8112-8131`.
- **Submodules:** `nerv-assets/` (`github.com/Yanshi-Robotics/nerv-assets`). The legacy `policies/` submodule (`nerv-policies`) was retired in `0.9.5`; policies resolve from `$NERV_HOME` managed records.
- **CPU EGL rendering:** This workstation exposes hardware EGL devices before Mesa's software device; with `LIBGL_ALWAYS_SOFTWARE=1`, initializing hardware EGL segfaults in `libgallium`. Both `src/nerv/world/rendering.py` and `packages/nerv-bridge-mujoco-ros2/src/nerv_bridge_mujoco_ros2/world_bridge.py` dynamically select `EGL_MESA_device_software` — never hardcode the EGL device index.
- **GPU & hardware queue:** RTX 5070 Ti; CUDA real acceptance runs inside a `gpu-tsp`-owned service session (queue the whole operator-run service lifetime, not per frame). Only Jeff triggers hardware connection and real trials.
- **Local docs:** `docs/` is local-only and gitignored (never force-add). Public docs are `README.md`, `i18n/zh/README.md`, `guides/`, and `assets/readme/`.
