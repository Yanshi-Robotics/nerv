# NERV

[![Python](https://img.shields.io/badge/Python-3.12-3776AB)](pyproject.toml) [![Status](https://img.shields.io/badge/1.0.0-local_candidate-2b7a78)](CHANGELOG.md) [![License](https://img.shields.io/badge/License-MIT-blue)](LICENSE)

[English](README.md) · [简体中文](i18n/zh/README.md)

**NERV is a model-agnostic, AI-native robot platform for external Agents, connecting local execution to real devices and simulated worlds.** Bring any Agent or multi-robot swarm orchestrator you already use; NERV provides observations, bounded skills, policy execution, operator controls, supervision receipts, instant E-STOP, Workspace MCP automation, and a record of what happened.

**Brain Core ships inside NERV and contains no AI Agent, model provider or conversation loop.** External Agents (such as Claude Code, Codex, custom Python MCP clients, or independent companion swarm hosts like `nerv-harness`) own interpretation, planning, model calls, and context. Brain Core manages persistent World, Robot, and Brain identities, single-use `~35s` observation receipts, authority, and tasks; modular Capability Runtimes (`sim-mujoco`, `driver-ros2`, `driver-lerobot`, `driver-lerobot-smolvla`) own drivers, ACT/gait inference, control loops, and local stopping.

**1.0.0 AI-native GA candidate (branch pushed, not yet published as a GitHub Release):** Hardens runtime and Host concurrency (eliminating the ROS 2 / LeRobot `supervise()` ABBA deadlock, decoupling `ManagedExecutions` finalizers, isolating world health watchdogs, and adding per-project launch mutexes and single-flight frontend polling), adds the AI-Native Control Plane (`nerv mcp --workspace`, `/llms.txt`, `/api/ai/manifest`, `/api/ui/focus` **AI Display Follow**, expanded CLI, and top-level **For AI** `#for-ai` guide), folds `nerv-harness` into **Orchestrator** (`#orchestrator/harness`), replaces fragile browser policy downloads with CLI (`HF_ENDPOINT` mirror support) + copyable AI-Agent prompts and exact `<NERV_HOME>` folder maps, upgrades all 5 world maps with seamless 10s looping hero videos, and fixes the 3D robot showroom initial flash with a real determinate loading progress bar. The 13 SHA-256 locked Unitree G1 qualification files (`mujoco==3.12.0`, `numpy==2.5.2`, `onnxruntime==1.31.0`) from the published **0.9.1** candidate 25 Linux CPU rendezvous baseline remain unchanged; see [0.9.1 qualification history](guides/brain-core-091.md#current-local-qualification) and [CHANGELOG.md](CHANGELOG.md).

<div align="center"><img src="assets/readme/images/dual-agent-091.jpg" alt="Selected original head-camera frames from the candidate 25 formal CPU simulation show each G1 seeing the other in the living room" width="960"></div>

Selected original camera frames from the formal 0.9.1 CPU simulation, arranged for presentation. The two views are separate acquisitions, not synchronized stereo. Full-body arrival and stable stopping were checked independently from physics evidence; a picture alone is not the score.

[Connect an Agent](guides/mcp.md) · [Architecture](guides/architecture.md) · [SO-101 setup](guides/so101-setup.md) · [Assets](guides/assets.md) · [Roadmap](ROADMAP.md) · [Development history](guides/brain-core-091.md#development-history)

The commands below install the latest published GitHub release (**1.0.0** once published; Linux CPU simulation, Workspace/Robot Brain MCP, modular capability runtimes, and pure-data World Packs v2 are qualified, while physical robot hardware trials, Windows/macOS live hardware trials, and Go2 motion deployment remain separate operator-gated acceptance tracks).

<div align="center"><img src="assets/readme/diagrams/en/platform-091.svg" alt="External Agents use NERV Brain Core for identity and authority while Runtime controls devices and shared simulation" width="960"></div>

## Install and start

The GitHub installer manages Python, uv and the prebuilt interface. End users do not need Node.js, a source checkout or a separate LeRobot terminal. Robot and simulation components are installed when needed.

Linux / macOS:

```bash
curl -fsSL https://github.com/Yanshi-Robotics/nerv/releases/latest/download/install.sh | sh
```

Windows PowerShell (experimental):

```powershell
irm https://github.com/Yanshi-Robotics/nerv/releases/latest/download/install.ps1 | iex
```

Open a new terminal and run `nerv`, which opens [http://127.0.0.1:8170](http://127.0.0.1:8170). Startup does not connect motors, authorize motion or resume interrupted tasks. Use `nerv serve --no-browser` for a terminal without a desktop; Ctrl+C requests orderly shutdown.

Upgrading from **0.9.1** to **1.0.0** uses a one-time run of `install.sh` (or `install.ps1`), which migrates legacy runtime names (`so101-sim → sim-mujoco`, `lerobot0.6.1 → driver-lerobot`) while preserving credentials and full `nerv rollback` recovery. All subsequent `1.0.0+` upgrades use `nerv update`. Source developers run `python3 -B scripts/dev.py` out-of-tree under `~/.nerv/dev/` without touching their installed `~/.nerv`; see [CONTRIBUTING.md](CONTRIBUTING.md).

## Create a project and connect your Agent

1. Open the console. Install modular capability runtimes (`sim-mujoco`, `driver-ros2`, `driver-lerobot`) via `nerv runtime install <component>` (or **Library → Components**) and install pure-data simulation maps via `nerv worlds install-pack --all`, or register physical hardware from **Robots**.
2. Create a Sim or Real Project by choosing a robot, map, and execution structure. A NERV chat key is not required.
3. Open **Orchestrator** (`#orchestrator`) or **Agents** (`#agents`) to choose Mode A (single-robot project attach), Mode B (multi-robot shared-world dynamic allocation), or a custom Python MCP SDK client, and copy zero-placeholder credentials.
4. Configure your MCP client to launch the local stdio bridge:

   ```bash
   # Mode A (attached to one project Brain)
   nerv mcp --brain BRAIN_ID --client CLIENT_ID
   # Mode B (unbound Phase 1 discovery for dynamic multi-robot worlds)
   nerv mcp --client CLIENT_ID
   ```

5. For dynamic multi-robot simulation, create and start an empty shared World, then grant a compatible template, quota, and collision-free spawn slots to the paired orchestrator. The unbound bridge calls `platform_describe → robot_allocate → operation_get → brain_attach` before starting runs. Inspect the selected control scheme and authorize motion explicitly.

The bridge connects to an already running Host (pass `--home ~/.nerv/dev/home` when targeting a local `scripts/dev.py` instance). It does not start another robot service or energize hardware. The [MCP guide](guides/mcp.md) and in-app **Orchestrator** tab explain the 2-phase tool contract (5 discovery + 16 active bound tools), `35s` observation receipts, request IDs, and revocation. Independent companion orchestrators such as `nerv-harness` live in separate repositories and connect strictly through standard stdio MCP.

Without an Agent or model key, operators can still install resources, configure devices, view observations and use the permitted fixed-policy/manual controls. There is no internal visual decision service.

## Work in a world

The console groups **Home, Projects, Robots, Worlds, Orchestrator, Agents, Library, and Settings**. The **Robots** 3D hangar showcases six robots (`arm-lerobot-so101`, `mobile-lekiwi`, `mobile-manipulator-lekiwi`, `humanoid-unitree-g1`, `quadruped-unitree-go2`, and `drone-kite1`) with Draco `.glb` models, sensor specs, and compatible maps. The **Worlds** gallery presents five clean maps: `real-world` plus four pure-data World Packs v2 (`tabletop-workbench`, `city-sandbox`, `apt`, `house`).

Inside a project, the main camera or simulated scene fills the workbench. The slim tool rail opens observation, execution, device and manual controls. Monitor frames can become the main view, change size, dock or hide; their layout is saved with the project. Camera display choices do not alter the images delivered to an Agent.

Activity bubbles show attributed Agent statements, task state and execution feedback. They do not import an external conversation or turn an Agent statement into a verified robot result. Full history remains available from Activity. The console opens over the world; opening settings does not end its Run. Stop task and emergency stop remain separate operator controls.

<div align="center"><img src="assets/readme/project-world-090-en.jpg" alt="SO-101 simulation workbench with overview camera, top and wrist monitors, stop controls and an attributed MCP observation statement" width="1100"></div>

Installed candidate: an unarmed SO-101 simulation Run with an observation-only MCP SDK client. The client received two camera images and published the displayed statement. This screenshot shows the workbench and event path; no model reasoning, robot motion or physical hardware test was involved.

## Projects, runs and task history

A Project is the saved configuration: robot, environment, execution structure, layout and revisions. A Run records one execution period against an existing Robot, Brain and World or device attachment. Those resources have independent lifetimes. A Task is a goal with frozen configuration and authority. An Execution is one policy or bounded action within that task.

<div align="center"><img src="assets/readme/diagrams/en/lifecycle-091.svg" alt="Project contains current and historical runs; a task in a run can contain multiple executions" width="960"></div>

Reopening a project restores configuration and history and can reattach to a valid active instance. Host restart interrupts old work and clears motion authority. It does not replay actions. New project revisions apply to future runs/tasks; current tasks keep their locked references. Official weights and assets are referenced rather than copied into every project.

A registered device is connected separately before starting its Run. Ending a Run preserves the attachment; disconnecting it is an explicit operator action. Resources can provide observations without an active Run, and viewing them grants no motion authority. The device lifecycle has been checked with inert adapters only; physical validation remains pending.

A simulation Run only attaches to an already started World and ready robot Runtime. It cannot create, restart or rebuild physics. Ending or replacing a Run preserves the entity and its canonical Brain; removing a robot or stopping the shared World is a separate resource operation. Legacy standalone simulation Runs require explicit resource allocation before execution can resume.

The 0.9 migration preserves robot sessions as projects and historical runs. Plain chat remains a read-only archive rather than becoming a fictitious robot project. Migration snapshots and idempotent records support recovery; use the candidate's recovery instructions before rolling an older binary back over its data.

## Supervise and execute

External Agents may request bounded visual actions or compatible motion skills. Existing ACT execution and external skill selection remain separate execution routes. Drivers and inference stay in Runtime environments; model output cannot directly write motor registers.

<div align="center"><img src="assets/readme/diagrams/en/supervision-091.svg" alt="Observation delivery, explicit acknowledgement, authorized execution and local stopping on supervision expiry" width="960"></div>

G1 observations distinguish point rays from full-body braking clearance and include robot-local joint/IMU validity and capture-time camera calibration. A declared downward camera and same-capture own conservative collision bounds help an Agent inspect its nearby body and floor view. They do not detect a room, certify contact or arrival, or provide World positions, maps or destination coordinates; see the [MCP sensor contract](guides/mcp.md).

Observation delivery, acknowledgement and task success are different facts. Images carry instance and frame information. The client must acknowledge a delivered observation before requesting motion, then observe again after a bounded action. Polling task state or keeping a transport open does not renew supervision. Local expiry handling requests a stop and reports whether it was confirmed.

Stop confirmation uses current robot measurements. A simulation sampling gap longer than the required quiet window resets confirmation; wall-clock freshness alone cannot establish continuous stopping. Robot-local standing feedback continues after bounded motion ends.

Manual takeover revokes external motion control and waits for stopping to be confirmed. Agent observation can continue; resuming Agent control requires another explicit operator action. Stopping incoming requests, stopping a task, emergency stop, disconnect and torque release have distinct meanings. See [architecture and control](guides/architecture.md).

## Robots and current limits

| Route | Candidate scope | Acceptance limit |
|---|---|---|
| SO-101 Real & Sim | Guided real setup (`driver-lerobot`), configurable `tabletop-workbench` (`sim-mujoco`, 4 setups, rigid/compliant props, live prop adjustment) | Physical connection and motion are operator-run; real ACT exports are not assumed compatible with simulation |
| LeKiwi & XLeRobot Sim | `city-sandbox` mobile base & mobile manipulator (`sim-mujoco` + `driver-ros2`), LiDAR/camera telemetry and bounded drive/arm control | CPU simulation verified; physical hardware trials remain operator-run and unverified |
| Kite 1 Quadcopter (`drone-kite1`) | 3D CAD showroom model with rotor animation, Downward ToF & Optical Flow sensor declarations, `city-sandbox` dual-helipad airspace (`sim-mujoco` + `driver-ros2`) | Simulation path only; real flight controller integration remains unverified |
| G1 Sim | Managed `apt` & `house` scenes and ONNX gait/turn policies (`sim-mujoco`, 13 SHA-256 locked files preserved) | 0.9.1 candidate 25 passed 3 paired `apt` living-room rendezvous rounds on frozen Linux CPU; physical G1 remains outside current scope |
| Go2 Sim | Adapter and 3D showroom profile | Motion blocked by missing complete deployment contract; no public motion claim |
| External MCP Orchestrators | Stdio MCP (`nerv mcp`) for Claude Code, Codex, Python MCP SDK, and independent swarm hosts (`nerv-harness`) | Client/version-specific end-to-end acceptance varies per client; physical hardware requires operator approval |

Standard SO-101 setup checks the computer, installs `driver-lerobot`, identifies a follower, checks existing motor/calibration prerequisites, confirms cameras and saves configuration. Motor setup and new calibration remain external. Missing a calibration file means it was not found, not that the device has never been calibrated. Connecting may energize motors; follow the [SO-101 guide](guides/standard-so101.md).

Linux (`linux-x86_64`), Windows (`windows-x86_64`), and Apple Silicon macOS (`macos-aarch64`) use separate dependency plans (Intel macOS `macos-x86_64` is unsupported). Windows/WSL hardware passthrough and macOS camera support remain experimental. The [installation guide](guides/github-install.md) and [acceptance guide](guides/release-acceptance.md) distinguish platform package checks, simulation, policy inference and hardware evidence.

The evaluated SmolVLA handover adapter (`driver-lerobot-smolvla`) accepts a confirmed text or microphone instruction in Robot controls. Setup, the deployment evidence contract and operator steps are in the [spoken handover guide](guides/voice-handover.md).

## Assets, policies and managed environments

NERV keeps its managed Python environments, decoupled web bundles (`resources/web/<sha>`), World Packs (`resources/worlds/` + `world-packs/`), tools, and cache under `NERV_HOME`, normally `~/.nerv` (local checkout development stays isolated under `~/.nerv/dev/`). Host, `sim-mujoco`, `driver-ros2`, `driver-lerobot`, and `driver-lerobot-smolvla` run in separate virtual environments where dependencies differ. Neither installation nor updates modify a course environment or system Python; shared USB devices and GPUs still require coordinated ownership. See [environment management](guides/environments.md).

Simulation engines and pure-data World Packs v2 update independently. The asset library supports official World Packs, data-only MJCF imports, personal copies, validation, saved revisions and export. Official updates do not overwrite a personal copy. Apartment, residence, tabletop workbench, city sandbox, and robot assets live in [nerv-assets](https://github.com/Yanshi-Robotics/nerv-assets). See [asset workflows](guides/assets.md).

Policies can come from local exports or pinned Hugging Face revisions. ACT retains its native processors and statistics; ONNX motion policies require an explicit deployment contract. A model's presence in an organization does not make it compatible or recommended. Unknown-origin historical weights remain excluded from new official distribution. See [motion policies](guides/motion-policies.md) and [publication rules](guides/policy-publishing.md).

Downloads use verified files, persistent records and bounded retry/resume. Installations stage and check environments via `nerv-installer.pyz` before atomic activation. [Recoverable installation](guides/recoverable-installation.md) explains the progress display and limits. To check a published update use `nerv update --check`; stop tasks and exit before `nerv update` or `nerv rollback`.

## Deployment direction

The local Agent-to-NERV workflow is the scope of 0.9.1. A future independent local Agent project can own model APIs, context and planning, then connect to NERV Brain Core and Runtime. Brain Core remains part of NERV. A future cloud Agent will need authenticated remote transport and device registration. Those products are not bundled with this candidate.

<div align="center"><img src="assets/readme/diagrams/en/deployments-091.svg" alt="Solid local Agent and NERV deployment; dashed future local Agent and remote transport deployments" width="960"></div>

The [roadmap](ROADMAP.md) retains Harness extensions, plugin management, Yanshifu integration and real/simulation transfer research. It states the next checks and completion criteria without promising dates.

## Worlds and earlier demonstrations

These recordings and screenshots are preserved from earlier versions. They show simulation assets and earlier interfaces, not completed 0.9.0 client acceptance. The G1 recording uses a head camera and gait skill to follow “Walk to the living room.” It plays at 2.5× speed; [original-speed MP4](assets/readme/media/walk-to-the-living-room.mp4).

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

The [world-library tools](nerv-assets/docs/explore/README.md) describe scene inspection. A flat-ground gait does not supply grasping, autonomous sitting or stair traversal. The candidate console below was captured from the local 0.9.0 build. It shows a saved project before a Run starts; it is not evidence of robot motion.

![NERV 0.9.0 Project console in dark appearance](assets/readme/project-console-090-en.jpg)

## Contribute

NERV is maintained by Yanshi Robotics. **DeepSeek Harness** and **Codex** contribute AI-assisted development; maintainers review changes and decide what to merge and release.

Read [CONTRIBUTING.md](CONTRIBUTING.md), the [Runtime SDK](packages/nerv-runtime-sdk/README.md) and [repository rules](AGENTS.md). Use [GitHub Issues](https://github.com/Yanshi-Robotics/nerv/issues) for reproducible problems and use cases. Remove credentials, personal data and private recordings from reports.

Application code uses the [MIT license](LICENSE). Robot assets, third-party packages and policy weights retain their own licenses. The [editable diagram sources](assets/readme/diagrams/README.md) accompany the figures above.
