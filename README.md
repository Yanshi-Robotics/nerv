# NERV

[![Python](https://img.shields.io/badge/Python-3.12-3776AB)](pyproject.toml) [![Release](https://img.shields.io/badge/Release-v1.0.0-16a34a)](CHANGELOG.md) [![License](https://img.shields.io/badge/License-MITNC--1.0-blue)](LICENSE)

[English](README.md) · [简体中文](i18n/zh/README.md)

**NERV is a model-agnostic, AI-native robot platform for external Agents, connecting local execution to real devices and simulated worlds.** Bring any Agent or multi-robot swarm orchestrator you already use; NERV provides observations, bounded skills, policy execution, operator controls, supervision receipts, instant E-STOP, Workspace MCP automation, and an auditable record of every run.

**Brain Core ships inside NERV and contains no AI Agent, model provider, or conversation loop.** External Agents (such as Gemini / Antigravity, Codex, custom Python MCP clients, or independent companion swarm hosts like `nerv-harness`) own interpretation, planning, model calls, and context. Brain Core manages persistent World, Robot, and Brain identities, single-use `~35s` observation receipts, authority, and tasks; modular Capability Runtimes (`sim-mujoco`, `driver-ros2`, `driver-lerobot`, `driver-lerobot-smolvla`) own drivers, ACT/gait inference, control loops, and local stopping.

### What is in NERV 1.0.0

- **AI-Native Control Plane**: Dual MCP bridges (`nerv mcp --workspace` with 17 workspace tools + `nerv mcp` 2-phase Robot Brain contract), `/llms.txt`, `/api/ai/manifest`, toggleable **AI Display Follow** (`/api/ui/focus`), expanded CLI, and a dedicated **For AI** (`#for-ai`) guide.
- **Modular Capability Runtimes & World Packs v2**: Independent `host`, `sim-mujoco`, `driver-ros2`, `driver-lerobot`, and `driver-lerobot-smolvla` environments, decoupled static web bundles, four SHA-256 verified pure-data World Packs (`tabletop-workbench`, `city-sandbox`, `apt`, `house`), and atomic `nerv-installer.pyz` upgrades with `nerv rollback`.
- **GPU-Accelerated HD / 1080p / 2K Workbench**: Manual `Auto / GPU / CPU` rendering controls with GPU-aware live resolution hot-switching (`450p / 720p / 1080p / 2K`, zero world restart), top-right quick quality/language/theme controls, smooth Auto-Follow & Free View third-person camera (orbit, right-drag pan, bounded wheel zoom), multi-robot 2D tactical minimap, and 1-click safety hold recovery.
- **Concurrency & Safety Hardening**: Eliminated ROS 2 / LeRobot `supervise()` ABBA deadlocks, decoupled `ManagedExecutions` finalizers, isolated world health watchdogs, added per-project launch mutexes and single-flight frontend polling, and aligned Unitree G1 cross-skill transition hashes with the published Hugging Face catalog while keeping all 13 SHA-256 locked G1 qualification files (`mujoco==3.12.0`, `numpy==2.5.2`, `onnxruntime==1.31.0`) unchanged. See [CHANGELOG.md](CHANGELOG.md) and [0.9.1 qualification history](guides/brain-core-091.md#current-local-qualification).

<div align="center"><img src="assets/readme/images/dual-agent-091-demo.gif" alt="Accelerated preview of two Unitree G1 humanoids navigating the shared apt World in NERV" width="960"></div>

Accelerated simulation preview (1.7× speed) of shared-World dual-G1 navigation. Full-body arrival and stable stopping in the formal 3/3 Candidate 25 qualification were verified independently from physics evidence; a clip alone is not the score.

<details>
<summary>Original head-camera frames from Candidate 25 formal CPU scoring</summary>
<div align="center"><img src="assets/readme/images/dual-agent-091.jpg" alt="Selected original head-camera frames from the candidate 25 formal CPU simulation show each G1 seeing the other in the living room" width="960"></div>
<p>Selected original camera frames from the formal 0.9.1 CPU simulation, arranged for presentation. The two views are separate acquisitions, not synchronized stereo. Full-body arrival and stable stopping were checked independently from physics evidence; a picture alone is not the score.</p>
</details>

[Connect an Agent](guides/mcp.md) · [Architecture](guides/architecture.md) · [SO-101 setup](guides/so101-setup.md) · [Assets](guides/assets.md) · [Roadmap](ROADMAP.md) · [Development history](guides/brain-core-091.md#development-history)

The commands below install **NERV 1.0.0**. Linux simulation (CPU and GPU), Workspace/Robot Brain MCP, modular capability runtimes, pure-data World Packs v2, and in-place upgrades are verified; physical robot hardware trials, Windows/macOS live hardware trials, and Unitree Go2 motion deployment remain separate operator-gated acceptance tracks.

<div align="center"><img src="assets/readme/diagrams/en/platform-091.svg" alt="External Agents use NERV Brain Core for identity and authority while Runtime controls devices and shared simulation" width="960"></div>

## Install and start

The GitHub installer manages Python, uv, and the prebuilt web interface. End users do not need Node.js, a source checkout, or a separate LeRobot terminal. Simulation and hardware components are installed on demand.

Linux / macOS:

```bash
curl -fsSL https://github.com/Yanshi-Robotics/nerv/releases/latest/download/install.sh | sh
```

Windows PowerShell (experimental):

```powershell
irm https://github.com/Yanshi-Robotics/nerv/releases/latest/download/install.ps1 | iex
```

Open a new terminal and run `nerv`, which opens [http://127.0.0.1:8170](http://127.0.0.1:8170). Startup never energizes motors, authorizes motion, or replays interrupted tasks. Use `nerv serve --no-browser` on headless terminals; Ctrl+C requests orderly shutdown.

Upgrading from **0.9.1** to **1.0.0** uses a one-time run of `install.sh` (or `install.ps1`), which migrates legacy runtime names (`so101-sim → sim-mujoco`, `lerobot0.6.1 → driver-lerobot`) while preserving projects, credentials, and `nerv rollback` recovery. All subsequent `1.0.0+` upgrades use `nerv update`. Source developers run `python3 -B scripts/dev.py` out-of-tree under `~/.nerv/dev/` without touching `~/.nerv`; see [CONTRIBUTING.md](CONTRIBUTING.md).

## NERV Ecosystem

<div align="center"><img src="assets/readme/diagrams/en/ecosystem-091.svg" alt="NERV 4-repo ecosystem: nerv core, nerv-assets submodule, nerv-policies contract shelf, and companion nerv-harness Swarm host" width="960"></div>

| Repository | Visibility | Role | Coupling with `nerv` |
|---|---|---|---|
| `nerv` (this repo) | Public (Core) | Host, Brain Core, Runtime SDK, shared World, Workspace & Brain MCP, safety interlocks, web console, and CLI | Core platform; zero embedded LLM loop |
| [nerv-assets](https://github.com/Yanshi-Robotics/nerv-assets) | Public | Pure-data World Packs v2 (`apt`, `house`, `tabletop-workbench`, `city-sandbox`) and robot showroom/simulation assets | Pinned `nerv-assets/` submodule and downloadable `worlds-v1.0.0` release packs (geometry/physics only) |
| [nerv-policies](https://github.com/Yanshi-Robotics/nerv-policies) | Public | Versioned locomotion ONNX weights, `contract.json`, and `release.yaml` actuator manifests | Installed via `nerv policy` (with `HF_ENDPOINT` mirror support) and verified against `body.yaml` hashes |
| `nerv-harness` | Companion | Standalone multi-agent Swarm host (append-only board, 35s receipt watchdog, read-only monitor) | Connects externally over standard NERV MCP (`stdio`); never bypasses operator safety gates |

## Create a project and connect your Agent

1. Open the console. Install modular capability runtimes (`sim-mujoco`, `driver-ros2`, `driver-lerobot`) via `nerv runtime install <component>` (or **Library → Components**) and pure-data maps via `nerv worlds install-pack --all`, or register physical hardware from **Robots**.
2. Create a Sim or Real Project by choosing a robot, map, and execution structure. No NERV chat key is required.
3. Open **Orchestrator** (`#orchestrator`), **For AI** (`#for-ai`), or **Agents** (`#agents`) to choose Workspace MCP automation, Mode A (single-robot Brain attach), Mode B (multi-robot shared-world dynamic allocation), or a custom Python MCP SDK client.
4. Configure your MCP client to launch the local stdio bridge:

   ```bash
   # Workspace automation (17 tools: projects, worlds, pairing, UI focus)
   nerv mcp --workspace
   # Mode A (attached to one project Brain)
   nerv mcp --brain BRAIN_ID --client CLIENT_ID
   # Mode B (unbound Phase 1 discovery for dynamic multi-robot worlds)
   nerv mcp --client CLIENT_ID
   ```

5. For multi-robot simulation, create and start a shared World, then grant a compatible template, quota, and collision-free spawn slots to the paired orchestrator. The unbound bridge calls `platform_describe → robot_allocate → operation_get → brain_attach` before starting runs. Inspect the control scheme and authorize motion explicitly.

The bridge connects to a running Host (pass `--home ~/.nerv/dev/home` when targeting a local `scripts/dev.py` instance). It never starts another robot service or energizes hardware. See the [MCP guide](guides/mcp.md) for the 2-phase contract (5 discovery + 16 active bound tools), `35s` observation receipts, request IDs, and revocation.

Without an Agent or model key, operators can still install resources, configure devices, view observations, and drive permitted fixed-policy or manual controls directly in the workbench.

## Work in a world

The console organizes **Home, Projects, Robots, Worlds, Orchestrator, Agents, For AI, Library, and Settings**, with quick top-right controls for **Viewport Quality & GPU Rendering**, **Language**, and **Theme**. The **Robots** 3D hangar showcases six robots (`arm-lerobot-so101`, `mobile-lekiwi`, `mobile-manipulator-lekiwi`, `humanoid-unitree-g1`, `quadruped-unitree-go2`, and `drone-kite1`) with Draco `.glb` models, sensor specs, and compatible maps. The **Worlds** gallery ships looping hero previews for `real-world` plus four pure-data World Packs v2 (`tabletop-workbench`, `city-sandbox`, `apt`, `house`).

Inside a running simulation workbench:
- **Live GPU Quality Switcher**: Choose `Auto`, `450p`, `720p HD`, `1080p FHD`, or `2K QHD` (`2560×1440`) from the top-right pill without restarting the simulation, or manually toggle `Auto / GPU / CPU` rendering in the popover or **Settings → General**. Operator viewport resolution is isolated from the `640×480` robot camera sensors sent to Agents.
- **Third-Person Camera & Multi-Robot Minimap**: Toggle **Auto-Follow** or **Free View**, left-drag to orbit, right-drag / middle-drag / Shift-drag to pan smoothly without distance jumps, scroll to zoom within physical bounds, double-click to reset, and use the bottom-right 2D tactical minimap to track and switch between multiple robots in a shared world.
- **Explicit Control & Safety**: Switch cleanly between **Observe**, **Manual**, and **Agent** modes; Stop Task, E-STOP, and 1-click **Release Hold & Resume Manual Control** stay separate, explicit operator actions.

<div align="center"><img src="assets/readme/project-world-090-en.jpg" alt="SO-101 simulation workbench with overview camera, top and wrist monitors, stop controls and an attributed MCP observation statement" width="1100"></div>

Workbench view showing an unarmed SO-101 simulation Run with an observation-only MCP SDK client. The client received two camera images and published the displayed statement; camera layout choices never alter the images delivered to an Agent.

## Projects, runs and task history

A Project stores the saved configuration: robot, environment, execution structure, layout, and revisions. A Run records one execution period against an existing Robot, Brain, and World or device attachment. Those resources have independent lifetimes. A Task is a goal with frozen configuration and authority. An Execution is one policy or bounded action within that task.

<div align="center"><img src="assets/readme/diagrams/en/lifecycle-091.svg" alt="Project contains current and historical runs; a task in a run can contain multiple executions" width="960"></div>

Reopening a project restores configuration and history and can reattach to a valid active instance. Host restart interrupts old work and clears motion authority without replaying actions. New project revisions apply to future runs/tasks; current tasks keep their locked references. Official weights and World Packs are referenced from content-addressed storage rather than copied into every project.

A registered device is connected separately before starting its Run. Ending a Run preserves the attachment; disconnecting it is an explicit operator action. Resources can provide observations without an active Run, and viewing them grants no motion authority. A simulation Run only attaches to an already started World and ready robot Runtime; removing a robot or stopping a shared World is a separate resource operation.

## Supervise and execute

External Agents may request bounded visual actions or compatible motion skills. Existing ACT execution and external skill selection remain separate execution routes. Drivers and inference stay in Runtime environments; model output cannot directly write motor registers.

<div align="center"><img src="assets/readme/diagrams/en/supervision-091.svg" alt="Observation delivery, explicit acknowledgement, authorized execution and local stopping on supervision expiry" width="960"></div>

G1 observations distinguish point rays from full-body braking clearance and include robot-local joint/IMU validity and capture-time camera calibration. A declared downward camera and same-capture own conservative collision bounds help an Agent inspect its nearby body and floor view. They do not detect a room, certify contact or arrival, or provide World positions, maps, or destination coordinates; see the [MCP sensor contract](guides/mcp.md).

Observation delivery, acknowledgement, and task success are distinct facts. The client must acknowledge a delivered observation before requesting motion, then observe again after a bounded action. Polling task state or keeping a transport open does not renew supervision. Local expiry handling requests a stop and reports whether physical stopping was confirmed from live robot measurements.

Manual takeover revokes external motion control and waits for stopping to be confirmed. Agent observation can continue; resuming Agent control requires another explicit operator action. See [architecture and control](guides/architecture.md).

## Robots and current limits

| Route | 1.0.0 scope | Acceptance limit |
|---|---|---|
| SO-101 Real & Sim | Guided real setup (`driver-lerobot`), configurable `tabletop-workbench` (`sim-mujoco`, 4 setups, rigid/compliant props, live prop adjustment) | Physical connection and motion are operator-run; real ACT exports are not assumed compatible with simulation |
| LeKiwi & XLeRobot Sim | `city-sandbox` mobile base & mobile manipulator (`sim-mujoco` + `driver-ros2`), LiDAR/camera telemetry and bounded drive/arm control | Simulation verified; physical hardware trials remain operator-run and unverified |
| Kite 1 Quadcopter (`drone-kite1`) | 3D CAD showroom model with rotor animation, Downward ToF & Optical Flow sensor declarations, `city-sandbox` dual-helipad airspace (`sim-mujoco` + `driver-ros2`) | Simulation path only; real flight controller integration remains unverified |
| Unitree G1 Sim | Managed `apt` & `house` World Packs v2, manual stride/turn teleop, and published Hugging Face ONNX gait/turn policy (`sim-mujoco`, 13 SHA-256 locked files preserved) | 0.9.1 Candidate 25 passed 3 paired `apt` rendezvous rounds on Linux CPU; 1.0.0 verified GPU HD/1080p/2K viewport and manual cross-skill teleop; physical G1 remains outside scope |
| Unitree Go2 Sim | Adapter and 3D showroom profile | Motion blocked by missing complete deployment contract; no public motion claim |
| External MCP Orchestrators | Stdio MCP (`nerv mcp --workspace` and `nerv mcp`) for Gemini (Antigravity), Codex, Python MCP SDK, and `nerv-harness` | Client/version-specific end-to-end acceptance varies per client; physical hardware requires operator approval |
| NERV 2.0.0 RUA-OS Framework (`feat/v2.0-rua-os`) | Zero-ROS Ring-0 kernel (`provider: kernel`), Protocol 3.3 SDK & `LicenseFirewall`, single-source `EmbodimentSpecV2` compiler with open Tier-0 reference embodiments (`TIAGo Pro`, `RB-Y1`, `Unitree G1+Dex3`), and companion `nerv-harness` | Verified on Linux CPU framework test suites; physical hardware trials remain operator-gated; see [NERV 2.0.0 Architecture](guides/nerv-2.0-rua-os.md) and [Embodiment Onboarding](guides/embodiment-onboarding-v2.md) |

Standard SO-101 setup checks the computer, installs `driver-lerobot`, identifies a follower, checks existing motor/calibration prerequisites, confirms cameras, and saves configuration. Motor setup and new calibration remain external; connecting may energize motors—follow the [SO-101 guide](guides/standard-so101.md).

Linux (`linux-x86_64`), Windows (`windows-x86_64`), and Apple Silicon macOS (`macos-aarch64`) use separate dependency plans (Intel macOS `macos-x86_64` is unsupported). Windows/WSL hardware passthrough and macOS camera support remain experimental. See the [installation guide](guides/github-install.md), [acceptance guide](guides/release-acceptance.md), and [spoken handover guide](guides/voice-handover.md) (`driver-lerobot-smolvla`).

## Assets, policies and managed environments

NERV stores managed Python environments, decoupled web bundles (`resources/web/<sha>`), World Packs (`resources/worlds/` + `world-packs/`), rendering preferences (`rendering-settings.json`), tools, and cache under `NERV_HOME` (normally `~/.nerv`; local checkout development stays isolated under `~/.nerv/dev/`). `host`, `sim-mujoco`, `driver-ros2`, `driver-lerobot`, and `driver-lerobot-smolvla` run in separate virtual environments. Neither installation nor updates touch system Python or external training environments; shared USB devices and GPUs still require coordinated ownership. See [environment management](guides/environments.md).

Simulation engines and pure-data World Packs v2 update independently. The asset library supports official World Packs, data-only MJCF imports, personal copies, validation, saved revisions, and export without overwriting personal edits. Source assets live in [nerv-assets](https://github.com/Yanshi-Robotics/nerv-assets); see [asset workflows](guides/assets.md).

Policies install via CLI (`nerv policy`, with `HF_ENDPOINT` mirror support) or local exports. ACT retains its native processors and statistics; ONNX motion policies require an explicit deployment contract. See [motion policies](guides/motion-policies.md) and [publication rules](guides/policy-publishing.md).

Downloads use SHA-256 verification, persistent records, and bounded retry/resume. Installations stage and verify environments via `nerv-installer.pyz` before atomic activation; see [recoverable installation](guides/recoverable-installation.md). Check updates with `nerv update --check`; stop tasks and exit before `nerv update` or `nerv rollback`.

## Deployment direction

Local external Agent-to-NERV workflows (single-robot and multi-robot shared-world MCP) are the scope of **1.0.0**. Independent local swarm orchestrators (such as `nerv-harness`) own model APIs, context, and planning while connecting over standard MCP to NERV Brain Core and Runtime. Future cloud Agents will require authenticated remote transport and device registration, which are not bundled in 1.0.0.

<div align="center"><img src="assets/readme/diagrams/en/deployments-091.svg" alt="Solid local Agent and NERV deployment; dashed future local Agent and remote transport deployments" width="960"></div>

The [roadmap](ROADMAP.md) tracks Harness extensions, plugin management, hardware validation tracks, and sim-to-real transfer research without promising dates.

## Worlds and earlier demonstrations

These recordings and screenshots are preserved from earlier milestones to showcase simulation assets and historical evolution. The G1 recording uses a head camera and gait skill to follow “Walk to the living room.” It plays at 2.5× speed; [original-speed MP4](assets/readme/media/walk-to-the-living-room.mp4).

<div align="center"><img src="assets/readme/images/walk-to-the-living-room.gif" alt="Earlier G1 apartment simulation with head-camera observation and a gait skill" width="960"></div>
<div align="center"><img src="assets/readme/images/world-explore/house-west_pool-night.png" alt="Existing simulated residence pool terrace at night" width="960"></div>

<details>
<summary>Earlier interface and asset views</summary>
<div align="center"><img src="assets/readme/images/new-session-0.8.5.png" alt="Archived 0.8.5 New Session interface" width="960"></div>
<div align="center"><img src="assets/readme/images/components-0.8.5.png" alt="Archived 0.8.5 installed component list" width="960"></div>
<div align="center"><img src="assets/readme/images/assets-0.8.5.png" alt="Archived 0.8.5 personal asset revisions" width="960"></div>
<div align="center"><img src="assets/readme/images/control-scheme-0.7.png" alt="Archived 0.7 SO-101 workspace" width="960"></div>
<div align="center"><img src="assets/readme/images/web-session.png" alt="Earlier session interface" width="960"></div>
<div align="center"><img src="assets/readme/images/web-teleop.png" alt="Earlier operator controls" width="960"></div>
<div align="center"><img src="assets/readme/images/web-dashboard.png" alt="Earlier registry dashboard" width="960"></div>
<div align="center"><img src="assets/readme/images/world-explore/apt-scene-test.png" alt="Apartment scene test" width="960"></div>
<div align="center"><img src="assets/readme/images/world-explore/apt-cutaway.png" alt="Apartment cutaway" width="960"></div>
</details>

The [world-library tools](https://github.com/Yanshi-Robotics/nerv-assets/blob/master/docs/explore/README.md) describe scene inspection. A flat-ground gait does not supply grasping, autonomous sitting, or stair traversal.

![NERV 0.9.0 Project console in dark appearance](assets/readme/project-console-090-en.jpg)

## Contribute

NERV is maintained by Yanshi Robotics. **Gemini (Antigravity)**, **Codex**, and **DeepSeek Harness** contribute AI-assisted development; maintainers review changes and decide what to merge and release.

Read [CONTRIBUTING.md](CONTRIBUTING.md), the [Runtime SDK](packages/nerv-runtime-sdk/README.md), and [repository rules](AGENTS.md). Use [GitHub Issues](https://github.com/Yanshi-Robotics/nerv/issues) for reproducible problems and use cases. Remove credentials, personal data, and private recordings from reports.

Application code uses the [MITNC-1.0 license](LICENSE) (see [NO_CLAUDE.md](NO_CLAUDE.md)). Robot assets, third-party packages, and policy weights retain their own licenses. The [editable diagram sources](assets/readme/diagrams/README.md) accompany the figures above.
