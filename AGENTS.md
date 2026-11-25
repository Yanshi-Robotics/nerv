# AGENTS.md · NERV

Machine-facing entry point for `NERV` (`0.9.5`). Humans: read `README.md` and `CONTRIBUTING.md`.

## Layering rules

| Layer | Directory | May contain task/robot knowledge? |
|---|---|---|
| Interfaces | `src/nerv/nerve/` | No. Types and message shapes only. |
| Brain Core | `src/nerv/brain_core/` | No. Persistent World/Robot/Brain identity, observation receipts, control authority, and Run journals. Zero model providers or chat loops. |
| Platform | `src/nerv/platform/` | No. Registry, sessions, safety gate, launcher, trust store, HTTP, CLI, MCP host bridge. |
| Runtime SDK | `packages/nerv-runtime-sdk/` | No. Hardware-independent protocol 3.1, discovery, worker server, and bounded control dispatch. |
| Real LeRobot adapter | `packages/nerv-runtime-lerobot/` | Yes. Native LeRobot 0.6.1 device, ACT/SmolVLA backends, and offline setup. |
| ROS 2 adapter & bridge | `packages/nerv-runtime-ros2/` | Yes. ROS 2 Jazzy runtime provider and MuJoCo-ROS 2 world bridge. |
| Simulation body & runtime | `src/nerv/body/`, `src/nerv/runtime/` | Families (`families/`) own verbs, closed loops, and sensor summaries. Buses are endpoints. |
| World node | `src/nerv/world/` | Physics, motor firmware, cameras, clearance rays, shared multi-robot composition. |
| Registry & assets | `bodies/`; `nerv-assets/` submodule | Data descriptors (`body.yaml`, `world.yaml`, `guidance.md`) and scene assets. |
| Examples | `examples/` | Standalone reference plugins (e.g. `examples/calculator-tool/`, `examples/inspection-runtime/`). |

**Placement test:** *Would this code still make sense against a different body, world, or external Agent?* If not, it belongs in a family, runtime adapter, world node, or registry entry — never in `src/nerv/platform/` or `src/nerv/brain_core/`.

## Where each fact lives

| Fact | Lives in |
|---|---|
| What a body can do (verbs, kinds, buses) | Its family/adapter + `bodies/<name>/body.yaml` |
| Which motion policy drives a skill | `bodies/<name>/body.yaml` `skills.<verb>.policy` (`managed:<id>`) -> `$NERV_HOME/motion-policies/` & `motion-bindings/` |
| Which bodies a world can host | `nerv-assets/<name>/world.yaml` `supports` (`nerv-assets/` submodule; ships no policies) |
| Every host platform tunable | `src/nerv/config.py` (`NERV_*` env, `.env`) |
| Tunables of a node | Its YAML entry and CLI args; nodes never import `config.py` |
| Approved node manifests (SHA-256) | `$NERV_HOME/trust.json` (keyed by `body:<profile>:<mode>` for managed nodes, `body:<name>` for external attachments) |
| Execution history & logs | `$NERV_HOME/memory/sessions/<id>/events.jsonl` (authoritative), `<id>.json`, `$NERV_HOME/projects/` |

## Architecture & safety boundaries (0.9.5)

- **External Agents only:** NERV ships no built-in LLM provider, chat UI, or conversation loop. External Agents connect via `nerv mcp --channel stable|preview --client ID` to a paired, running Host.
- **Resource vs Run lifetime:** Operator-owned `WorldInstance`, `RobotInstance`, `BrainInstance`, and real device attachments outlive `Run` and Agent connections. Opening the console or starting a Run never creates/restarts physics or energizes hardware implicitly.
- **No ground truth to Agents:** External Agents see sensors only; `/status`, `/operator/geometry`, and chase cameras are for human operators.
- **Safety gate & authority:** Sessions start disarmed. Arming, pairing, real connection, disconnect, and torque release are operator actions. Every body action passes `platform/gate.py` and Runtime Protocol 3.1 bounded control grants (`_meta["nerv/control"]`). Host restart disarms all sessions and interrupts active Runs without replaying motion. Browser polling never renews external Agent supervision.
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
8. **Claimed tests and capabilities must exist.** Verify public READMEs with `python3 scripts/check_readme.py` and source hygiene with `python3 scripts/check_source_clean.py`.

Standard checks (using `PYTHONDONTWRITEBYTECODE=1` and `$NERV_PYTHON` from the managed validation build):
```bash
PYTHONDONTWRITEBYTECODE=1 "$NERV_PYTHON" -m pytest tests -q
PYTHONDONTWRITEBYTECODE=1 "$NERV_PYTHON" -m ruff check src tests
python3 scripts/check_readme.py
```

## Managed storage & local machine facts

- **Current checkout:** `/home/jeff/0001-偃师造物/03-NERV/NERV`
- **Zero checkout pollution:** Build and test in managed storage under `NERV_HOME` via `nerv preview build --source <checkout>` (review retention with `nerv preview builds`) or `python scripts/ci_managed.py` (Python 3.12 + uv 0.12.2). **Never** create `.venv`, `node_modules`, `__pycache__`, build output, or dependency symlinks inside the author checkout, and never borrow course or unrelated project venvs.
- **Secrets:** Never read `.env` values; Jeff manages local keys directly.
- **Ports:** Stable host `127.0.0.1:8170` (never stop/restart without explicit authorization), Preview / frontend dev `127.0.0.1:8100`, launched node pool `8112-8131`.
- **Submodules:** `nerv-assets/` (`github.com/Yanshi-Robotics/nerv-assets`). The legacy `policies/` submodule (`nerv-policies`) was retired in `0.9.5`; policies resolve from `$NERV_HOME` managed records.
- **CPU EGL rendering:** This workstation exposes hardware EGL devices before Mesa's software device; with `LIBGL_ALWAYS_SOFTWARE=1`, initializing hardware EGL segfaults in `libgallium`. Both `src/nerv/world/rendering.py` and `packages/nerv-runtime-ros2/src/nerv_runtime_ros2/world_bridge.py` dynamically select `EGL_MESA_device_software` — never hardcode the EGL device index.
- **GPU & hardware queue:** RTX 5070 Ti; CUDA real acceptance runs inside a `gpu-tsp`-owned service session (queue the whole operator-run service lifetime, not per frame). Only Jeff triggers hardware connection and real trials.
- **Local docs:** `docs/` is local-only and gitignored (never force-add). Public docs are `README.md`, `i18n/zh/README.md`, `guides/`, and `assets/readme/`.
