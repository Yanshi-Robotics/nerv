# Changelog

## [1.0.0] — 2026-11-30 (First Formal Release: AI-Native Control Plane, GPU HD/2K Workbench & World Packs v2)

### GPU-accelerated HD/2K viewport, camera controls, minimap & teleop polish

- **Manual GPU rendering & live 1080p / 2K quality switcher:** Add persistent rendering preferences (`src/nerv/rendering_prefs.py`, `GET/PUT /api/rendering/settings`) supporting manual `Auto / GPU / CPU` mode selection, discrete NVIDIA CUDA EGL auto-preference (`EGL_NV_device_cuda`), GPU/VRAM-aware quality presets (`450p`, `720p HD`, `1080p FHD`, `2K QHD`), live offscreen framebuffer lifting in an isolated `OperatorRenderService` (zero restart, keeping `640×480` robot sensors untouched), and synced top-right quality switchers in both the console header and simulation workbench plus **Settings → General**.
- **Smooth third-person camera & multi-robot 2D minimap:** Replace per-client blocking MJPEG rendering with a single-producer broadcaster (`/operator/stream`) and lightweight drag-yielding PiP streams (`/operator/camera/{cam}?pip=1`); add Auto-Follow / Free View orbit, zero-jump right-drag / middle-drag / Shift-drag panning, smooth bounded wheel zoom (`0.45 m–14.0 m` humanoid, `0.20 m–4.5 m` tabletop), short-TTL `/api/perceive` coalescing, top-right quick language & theme buttons, and live multi-robot 2D floorplan minimap (`/api/world-instances/{wid}/{map,poses}`).
- **Unitree G1 manual control & installer reliability:** Prevent idle teleop cancellation from latching `held=True` (`RobotTasks.cancel(..., only_if_active=True)`), avoid spurious agent `takeover` when switching to Manual mode, add 1-click **Release Hold & Resume Manual Control** in `TeleopPanel`, align `bodies/humanoid-unitree-g1/body.yaml` `skill_transitions.policy_sha256.release.yaml` with the published Hugging Face `release/policy-catalog.json` (preserving all 13 SHA-256 locked Python files), delegate `nerv policy import-onnx` validation to the capable runtime environment, and remove the unguarded `import yaml` in `installation._rebind()` so standalone `nerv-installer.pyz` in-place upgrades succeed cleanly.

### Concurrency, deadlock & control-loop hardening (Option A — 13 G1 SHA-256 locked files untouched)

- **Fix ROS 2 & LeRobot `supervise()` ABBA deadlock:** Release `self._frames` before invoking `self.execution.supervise()` in `packages/nerv-runtime-ros2` and `packages/nerv-runtime-lerobot`, enforcing an acyclic runtime lock DAG (`R0 -> R4`).
- **Decouple `ManagedExecutions` finalizer:** Split `_finalizer_lock` from `_lock` in `packages/nerv-runtime-sdk/control.py` so `dispatch.revoke()` runs atomically under `_lock` while `on_stop()` runs once outside `_lock`, preventing slow actuator braking from blocking telemetry or concurrent queries.
- **Non-blocking watchdog & isolated world health:** Dispatch expired-supervision HTTP stops asynchronously via a bounded `ThreadPoolExecutor` in `AgentGateway`, isolate `WorldInstances.check_health()` onto a dedicated `nerv-world-health` daemon thread in `BrainCore`, release `worlds.lock` during network stop RPCs in `WorldInstances.stop()`, serialize per-project launch/delete via level-`L0` mutexes in `project_api.py`, cancel timed-out `mcp_bridge` futures cleanly on shutdown, bound bridge thread join in `execution.py`, and shut down `RobotTasks` cleanly.
- **Single-flight frontend polling:** Replace overlapping `setInterval` ticks in `frontend/app/page.tsx` with single-flight recursive `setTimeout` + `AbortController` + monotonic `refreshSeq` + `document.visibilityState` pause/resume; add `AbortController` teardown in `useOperatorSupervision.ts`.

### AI-Native Control Plane & `For AI` page

- **Workspace MCP (`nerv mcp --workspace`):** New decoupled loopback-HTTP stdio MCP server (`src/nerv/platform/mcp_workspace.py`) exposing 17 workspace tools (`nerv_status`, `nerv_registry`, `nerv_library_status`, project/world CRUD + sim launch, agent pairing/revocation, and `nerv_ui_focus`), strictly refusing physical hardware (`mode == "real"`) auto-launch and redacting raw bearer tokens.
- **Self-discovery & Display Follow:** Add `GET /llms.txt`, `GET /api/ai/manifest`, and `GET/POST /api/ui/focus` (`src/nerv/platform/ai_guide.py`), paired with toggleable **AI Display Follow** in the console header so agents can steer the showcase view without hijacking open modals or focused inputs.
- **Expanded CLI:** Add `nerv status`, `nerv projects create|launch|stop|delete`, `nerv worlds create|start|stop|delete`, `nerv pair`, `nerv policy list|catalog|install-official|import-onnx`, and `nerv ui focus <route>`.
- **Top-level `For AI` page (`#for-ai`):** Dedicated AI-native hub featuring live `/llms.txt` & manifest URLs, 1-click Master AI Bootstrap Prompt, Workspace & Robot Brain MCP configs, CLI snippets, 17-tool reference, local disk map, and safety boundaries.

### Showcase polish, Orchestrator consolidation & Library redesign

- **Worlds media upgrade:** Swap Manhattan Duplex (`apt`) thumbnail to the sunlit Great Room sofa scene with G1, replace Real World cover with a curated robotics studio workbench visual, and ship seamless 10s looping H.264 hero videos (`hero.mp4`) for all five worlds (`apt`, `house`, `city-sandbox`, `tabletop-workbench`, `real-world`) with visibility/modal auto-pause and corner play/pause controls.
- **Showroom flash fix:** Eliminate the 2D poster flash on `#robots` load by replacing it with a real determinate `0% -> 100%` 3D loading progress bar, synchronous first WebGL frame render before reveal, visibility-paused RAF, and `#robots/<name>` deep-linking.
- **Orchestrator & Library:** Fold `Harness` into **Orchestrator** (`#orchestrator` | `#orchestrator/harness`, preserving `#harness` redirects), harden `src/nerv/policy_sources.py` to honor HTTPS `HF_ENDPOINT` mirrors and proxy environment settings, and convert **Library** into a clean read-only local inventory with exact 1-to-1 `<NERV_HOME>` folder mappings, official World Packs v2 status, and copyable EN/ZH AI-Agent install and customization prompts.
- **World Packs v2 distribution & runtime stabilization:** Wire official World Packs v2 catalog validation and SHA-256 verified install into `src/nerv/world_packs.py`, `nerv worlds catalog|packs|install-pack|import-pack|remove-pack`, `/api/storage/world-packs`, Workspace MCP `nerv_library_status`, and `AssetLibrary.tsx`; preserve sidecar arena `.json` metadata (`city-sandbox` / `tabletop-workbench`) and materialize `spawn.source: "layout"` coordinates & multi-robot room presets at packaging time so pure-data `apt` and `house` World Packs launch cleanly without modifying any of the 13 G1 SHA-256 locked files.
- **Regression & lint cleanup:** Update `tests/test_upgrade_regressions.py` to test behavioral `_finalizer_lock` serialization without leaking `_lock` on interpreter shutdown, and clear all 14 `ruff` lint errors across `tests/`.

## [0.9.9] — Release-ready modular architecture (branch pushed, not yet published)

### Architecture and modular runtimes

- Retire `nerv preview`, dual-channel (`NERV_CHANNEL` / `profiles/preview`) plumbing, and the legacy npm launcher shim. Local development now runs completely outside the source checkout via `python3 -B scripts/dev.py` (`~/.nerv/dev/{venv,home,frontend}` with FastAPI `--reload` and shadow Next.js 16 Turbopack HMR, keeping `scripts/check_source_clean.py` clean).
- Replace the monolithic `so101-sim` simulation bundle with declarative capability runtimes (`release/components.json`): `host`, `sim-mujoco`, `driver-ros2`, `driver-lerobot`, and `driver-lerobot-smolvla`.
- Split MuJoCo-ROS 2 simulation bridge code (`world_bridge.py`, `traffic_light.py`, `lidar_sim.py`, `kinematics.py`) into standalone `packages/nerv-bridge-mujoco-ros2/`, leaving `packages/nerv-runtime-ros2/` pure Python with `filelock>=3.16` and offline `install_check.py`.
- Package all six robot `bodies/*/body.yaml` descriptors in the Host wheel (stripping checkout-local file skills) and decouple the static frontend into content-addressed `nerv-web-0.9.9.zip` (`resources/web/<sha>`) so UI updates reuse Python environments.
- Prune 19 retired LLM SDK dependencies from `release/constraints/host.txt` and add `release/constraints/ros2.txt`, while preserving the 13 SHA-256 locked G1 qualification files (`mujoco==3.12.0`, `numpy==2.5.2`, `onnxruntime==1.31.0`).

### Worlds, robots, and Orchestrator console

- Introduce pure-data **World Packs v2** (`src/nerv/world_packs.py`, `release/world-packs/*.json`, `scripts/package_scene.py --format world-pack`) with zero-code archive enforcement, SHA-256 verification, content-addressed storage under `~/.nerv/resources/worlds/<id>/<sha>/`, activation under `$NERV_HOME/world-packs/`, and media serving via `GET /api/worlds/{world}/media/{filename:path}`.
- Move the `tabletop-workbench` procedural builder into built-in `nerv.world.plugins.tabletop_workbench` and retire redundant per-preset SO-101 asset recipes (`so101-hanoi-five`, `so101-pick-place`, `so101-sort-snacks`), leaving five clean maps (`real-world`, `tabletop-workbench`, `city-sandbox`, `apt`, `house`).
- Polish all six 3D showroom robots (SO-101, LeKiwi, XLeRobot, Unitree G1, Unitree Go2, and Kite 1 quadcopter): add MIT `LICENSE` for Kite 1 CAD assets and `Downward ToF` / `Optical Flow` sensor badges.
- Add top-level **`Orchestrator`** console tab (`#orchestrator`) with live readiness KPIs, 3-layer architecture overview, interactive 3-pattern playbook (Mode A single-robot attach, Mode B shared-world swarm, Mode C Python MCP SDK), exact 2-phase MCP tool contract reference (5 discovery + 16 active bound tools), and six production orchestration patterns; decouple generic Mode B UI copy from hardcoded `nerv-harness` and remove internal `Alice-Snack-Bar` copy.

### Modern installer, upgrade path, and verification boundaries

- Replace base64-concatenated `bootstrap.py` with stdlib zipapp **`nerv-installer.pyz`**, fix Windows `launch.py` synchronous execution and `CTRL_C` handling, add atomic `bootstrap/` swap/rollback to `install.sh` / `install.ps1`, drop unsupported `macos-x86_64`, and fix `install_plan.describe()` / `_update()` storage-root cache resolution.
- Advance `CONFIG_SCHEMA` to `2` with versioned `RESTORE_PATHS` (including Brain Core state, `world-packs`, and `bootstrap/`), automatic legacy component migration (`so101-sim -> sim-mujoco`, `lerobot0.6.1 -> driver-lerobot`, `lerobot0.6.1-smolvla -> driver-lerobot-smolvla`), dual `manifest-v2.json` + `0.9.1`-compatible `release.json` emission, and full rollback recovery.
- **Upgrade note from 0.9.1:** Existing `0.9.1` installations see `0.9.9` via `nerv update --check` and perform a one-time upgrade through `install.sh` / `install.ps1` (preserving credentials and rollback recovery); all subsequent `0.9.9+` upgrades use `nerv update`.
- **Verification scope:** Automated CPU software/simulation suites, isolated `0.9.1 -> 0.9.9 -> rollback -> 0.9.9 -> 0.9.10` recovery tests, frontend unit/type/locale/static-build checks, and `scripts/dev.py --smoke-check` pass locally. Physical robot hardware trials, Windows/macOS live runners, Go2 motion deployment, and public GitHub release publishing remain separate unverified gates.

## [0.9.2] — Unreleased local convergence candidate

- Converge the 0.9.0 optional `lerobot0.6.1-smolvla` spoken handover workflow, legacy runtime discovery protection, `handover-v3` three-snack partition validation, and private archive backup routing onto the 0.9.1 Brain Core / Runtime SDK 0.8.3 / LeRobot 0.8.4 baseline.
- Keep `n_action_steps` alignment with multi-step course rollouts, managed candidate packaging, and operator-run physical SO-101 voice handover acceptance as separate pending gates.

## [0.9.1] — 2026-11-22 (development release; compatibility change)

### Capabilities and execution

- Introduce NERV Brain Core and explicitly allocated Agent/Run/robot/world identities. Add scoped MCP `--brain` and `brain_get`.
- Add generated shared-world robot namespaces, per-robot buses and separate Run lifetimes. The completion revision adds durable World/Robot/Brain records, scoped bootstrap allocation and transactional topology changes in source.
- Require explicit World startup and ready Runtime resources before simulation Run attachment. Runs no longer create or rebuild physics; new Run references remain in World stop/fault scope, and unrelated Run stops do not wait behind resource startup.
- Share in-flight stop results within one Runtime control generation, with a bounded wait and no reuse of old physical confirmation. Admit task deadlines atomically so a late timer cannot cancel a replacement task.
- Separate unknown World health from confirmed instance failure. Revoke authority and stop registered task/manual execution using its exact Runtime identity without permanently discarding a potentially live World. Same-epoch recovery requires fresh control; renderer preparation precedes readiness and never acknowledges observations.
- Expose valid robot-local proprioception, reset-scoped heading references, same-source full-body braking preflight and capture-time fixed-camera calibration. Keep point-ray and body-clearance meanings separate; never expose World coordinates or mark unmeasured sensor zeros as valid.
- Add declared simulation-only robot-link camera overlays without changing vendor assets, plus capture-time own conservative collision bounds in camera coordinates. Keep contact, floor detection and occlusion explicitly unevaluated; bind sensor configuration and camera implementation to control qualification.
- Add directional motion feedback, continuous stopping evidence and physics-step paired-meeting scoring. Report partial braking/stalling and stop confirmation separately from reaching a requested action target.

### Compatibility and migration

- Retire internal model services and provider packaging; preserve historical source and journals. Fixed policies remain Runtime capabilities.
- Preserve JSON numeric types in installed registry descriptors so scientific notation cannot silently alter qualified control-profile hashes.
- Keep simulation installation constraints and resolved numerical artifacts identical to the measured control qualification. Reject conflicting validation and installation baselines before producing a candidate.
- Accept an explicitly processed observation receipt within a task/action request. Serialize per-robot acknowledgement and action admission, retain captured command deadlines, isolate late supervision cancellation and preserve unconfirmed execution barriers. New tasks no longer inherit prior task results.
- Carry Runtime control grants in MCP request metadata while preserving strict provider input schemas and progress notifications. Refuse legacy argument or dual-source credentials and keep Runtime credentials out of ordinary invocation/progress logs. Runtime SDK advances to 0.8.3, wire protocol to 3.1 and the LeRobot dependency revision to 0.8.4; MCP remains on the existing 1.30.0 baseline.
- Reject missing Runtime metadata support before preparation and recheck cached external endpoints. A rejected attachment is not retained or stopped as if Host owned it.
- Preserve prior World health as history after Host restart and report current health as unknown until independently observed again.

### Validation and remaining limits

- Qualify fixed local candidate 25 with 975 CPU checks, two retired-provider skips, isolated offline installation/update/rollback and three fresh independent paired apt rendezvous rounds. Six robot tasks passed fixed scoring and read-only review; formal navigation had no false claims, falls or robot collisions. Preserve the separate pre-GO setup interruption, rejected/stalled/braked outcomes, UI reload limits and fault-test scope. This documentation update does not rebuild the qualified package or publish a release.
- Retain 57 formal motion attempts: 56 dispatched and 52 reached their motion targets. Confirmed stalled/braked partial executions and an expired-observation refusal remain in their original budgets; task success does not relabel every motion as reached.
- Verify the actual single-robot Stop task and emergency-stop targets in a separate UI scenario. B retained its control identity; after A task cancellation, B completed 0.514 m with stopping confirmed. That earlier attempt left End run native-confirmation acceptance and shared-World stop unverified because the browser dialog interface was unavailable. Its operator API cleanup is not a button pass.
- Complete fresh native UI cancel/accept checks on 2026-11-16 for End run and both shared-World stop entry points, with independent read-only review. Ending A preserved its entity and World; B then completed 0.471 m and confirmed stopping. Final World stop revoked control, and late actions were refused because the Run had ended. Robots were already stopped when the checks began; this closes the UI evidence gaps without claiming a new motion-time braking qualification or changing the product/frontend.
- Preserve the 2026-11-15 teardown of the earlier UI resources and task-owned Host/relays by exact identity. That recorded snapshot found all Worlds stopped, 21 Projects without active Runs, no candidate processes and the registered test ports free; it does not describe later media-recording processes. A stale browser dialog is not a live Run.
- Preserve candidate 08: 713 CPU checks and two skips, followed by 0/6 navigation successes, three false arrival claims and no falls. Preserve candidate 21: its first paired round passed and its second failed on incomplete full-body entry and a false claim. At those stages, a complete new three-round series was still required.
- Preserve candidate 23: 945 CPU checks and three successful independently reviewed paired rounds. A later strict-schema transport defect required a new package and fresh series; candidate 25 completed that separate series without transferring historical successes.
- Reject held or unknown Runtime readiness before task admission and report measured hold provenance. All earlier candidate failures, unconfirmed/unknown receipts and the separate pre-GO interruption remain historical facts.
- This is an architecture upgrade despite the retained 0.9.1 version number. Installed-candidate, migration, scoped UI and three independent paired rendezvous results are recorded separately for candidate 25 (build `01e434d2402b4890bcce68ca5d89fcd3`, source `3a642360b261af418cdb5ff1d792e795ae78fbd6`). Published as `v0.9.1` development release on 2026-11-22 without rebuilding the qualified candidate package; physical hardware, Go2 motion, and cross-platform hardware acceptance remain separate pending gates.

Versions are managed from 0.2.0 on: every release gets an entry here and a `v<version>` tag.
The 0.1.x entries below are the pre-release trail.

## [Unreleased]

## [0.9.0] — Local acceptance candidate

- Replace the built-in ordinary chat shell with a Project console, full world view,
  camera monitors, a narrow operator tool rail and attributed activity bubbles.
- Introduce durable Project/Run records, revision snapshots and resumable legacy
  session migration. Reopening projects does not restore motion authority.
- Add local stdio MCP pairing with channel/project permissions, observation receipts,
  task/action request IDs, supervision expiry and operator-controlled handoff.
- Retain ACT, bounded visual actions and optional managed decision services. External
  Agents own their model context and budgets; NERV retains local execution and stop checks.
- Keep installation recovery, isolated environments, asset revisions, policy imports,
  SO-101 prerequisite checks and operator controls in the new console/workbench.
- Add Go2 adapter/capability work, but block motion until a complete verified deployment
  contract is available. Real hardware and branded Agent-client acceptance remain pending.
- Rework bilingual documentation and provide editable architecture, supervision,
  lifecycle and deployment figures. Independent Brain and remote transport remain future work.
- This candidate does not publish application assets, update the public manifest or
  activate a stable installation. Release requires separate acceptance and authorization.

- Rename the asset source submodule checkout from `worlds/` to `nerv-assets/` and update
  developer documentation, generators, build fixtures and acceptance scripts together.
- Use `nerv-assets/` for source, installed and external registries. Reject old `worlds/`
  layouts without fallback or automatic conversion; old scene modules require reinstallation.
  World API identifiers retain their domain meaning.

## [0.8.5] — 2026-10-28

- Manage stable and preview environments, tools, downloads and builds under NERV_HOME,
  with immutable environment identities, usage leases and reference-aware cleanup.
- Add external source snapshots and pinned build tools; preserve independent channel data
  and recovery references. Preview installation remains an explicit operation.
- Separate simulation engines from versioned scene packages. Add official asset catalogs,
  data-only MJCF imports, personal copies, saved revisions and export/re-import.
- Add pinned Hugging Face downloads and local ONNX motion records alongside native ACT
  imports. Explicit motion-policy selection fixes a checked revision for new instances.
- Preserve source files, third-party notices and existing deployment contracts. Unknown-origin
  legacy policies are excluded from new official publication pending provenance review.
- Include the previously unreleased 0.8.2–0.8.4 navigation, recoverable installation and
  SO-101 setup work described below. This is a development release; physical operations
  and hardware acceptance remain operator-run.
- Publish the verified G1 turn policy on Hugging Face and five independently versioned
  scene packages. Keep two unknown-origin legacy policies out of new public distribution.
- Canonicalize runtime wheel metadata so equivalent dependency builds reuse environments.

## [0.8.4] — Unreleased local candidate

- Add computer readiness checks and a six-step SO-101 setup flow with passive discovery.
- Introduce versioned, operator-only prerequisite checks in a bounded adapter process.
  Checks read existing motor settings and calibration; setup and calibration remain external.
- Bind prerequisite evidence to device identity, calibration contents and runtime receipts.
  Missing evidence requires a check, including for existing profiles.
- Use the installed CPU/NVIDIA environment for inference selection and share serial ownership
  across local NERV homes. The action protocol and Runtime SDK remain unchanged.
- LeRobot adapter advances to 0.8.2. Physical device checks and camera acceptance remain
  operator-run; local software fixtures do not establish hardware support.

## [0.8.3] — Unreleased local candidate

- Resolve exact platform and CPU/CUDA dependency artifacts during candidate builds, including Python and resource checksums.
- Add persistent curl download records, validated HTTP range recovery, bounded retries, pause/resume and per-content locks.
- Install verified local wheels offline into staged environments before activation; preserve backend selection on updates.
- Add System and installation settings, host facts, compatibility checks, aggregate download progress and live file states.
- Share installation plans with CLI and fresh npm installations; retain the legacy upgrade bridge.
- Preserve user data and the published installation. Runtime packages and wire protocol remain unchanged.
- Cross-platform hardware and CUDA inference acceptance remain separate from software and dependency-resolution checks.

## [0.8.2] — Unreleased local candidate

- Merge Home into New Session, preserve old bookmarks, and keep drafts across settings and robot pages.
- Use consistent SVG sidebar icons and one collapsed Sessions entry; keep Settings accessible below the scrolling history.
- Split About (backend version only) from Updates and add an English and Chinese public roadmap.
- Keep the home task input visible before focus and open robot details directly in a lit 3D pedestal view.
- Keep Runtime packages at 0.8.1; candidate packaging reads their independent versions.
- This candidate is not published; installed releases and the public update manifest are unchanged.

- Treat Ctrl+C as an orderly server shutdown without replaying signals into asyncio.
  Repeated interrupts retain application cleanup instead of skipping it.
- End idle event streams, cancel active decision tokens and reject new work before
  draining requests. Bound HTTP draining with `NERV_SERVE_SHUTDOWN_TIMEOUT_S`.
- Hand the npm launcher process to the Python host on supported POSIX systems;
  otherwise wait for the host to finish before returning control to the shell.
- Add real process regressions for SIGINT, repeated SIGINT, SIGTERM, open event streams
  and owned-child cleanup. Native Windows console behavior remains unverified.

## [0.8.1] — 2026-10-24

- Add home scene navigation with previous/next buttons and a shared card/form selection.
  Create sessions with the displayed robot and Real or Sim scene; clear incompatible
  control-scheme choices when switching scenes.
- Place Home above New session in expanded and collapsed sidebar navigation.
- Require a robot scene for new public HTTP and CLI sessions, preserving older chat
  history and keyless device workspaces. Scene selection does not connect or arm hardware.
- Show setup links for missing model credentials, real robot profiles and scenes.
  Installed simulations remain usable without a real device profile.
- Add selection and pre-side-effect validation regressions. Hardware support and
  Runtime protocol remain unchanged; this is a development testing release.

## [0.8.0] — 2026-10-24

- Add Home, My robot and unified Settings with static-package hash navigation.
- Require configured chat credentials before session side effects. Preserve keyless
  device and fixed-policy workspaces separately from conversation history.
- Save robot display names and validated, metadata-free portraits independently of
  calibration. Recognize existing standard profiles and separate policy import from setup.
- Bundle a local follower-only 3D viewer, preview and decoder with license notices.
- Persist four conversation limits with environment precedence and per-turn snapshots.
- Keep task supervision and stop controls at application scope during navigation.
- Put installed components first and report broken installation pointers as needing repair.
- Preserve new display assets and preferences in update and rollback recovery copies.
- Keep physical acceptance, paid-model trials and student onboarding pending. This is
  a development testing release; Runtime protocol and hardware support levels are unchanged.

## [0.7.2] — 2026-10-24

- Fix the journal dispatch barrier on Windows by opening a writable, non-truncating
  file handle before flushing. Preserve every event and the existing durability check.
- Add a regression that checks writable access and unchanged journal bytes.
- Keep 0.7.1 assets immutable; existing installations update through `nerv update`.

## [0.7.1] — 2026-10-24

Development release for local testing; physical and student acceptance remain pending.

- Publish GitHub installation assets and support `nerv update` migration from the npm launcher.
- Verify the migration installer hash and retain the previous host for rollback.
- Avoid reinstalling an already-current remote release; explain active-server update conflicts.

### Installation recovery and guided device setup

- Browse local calibration and checkpoint folders from the operator interface.
- Enumerate Windows/macOS camera metadata and restore unique camera/serial identities;
  return missing or ambiguous devices to the affected setup step.
- Stage host and installed official modules together; restore configuration and environment
  pointers on failure or rollback, preserving newer configuration copies and user journals.
- Check native ACT processing with explicit synthetic inputs; load complete checkpoints
  without downloading torchvision initialization weights.
- Bundle the pure Python Feetech wheel and verify native imports before activating the
  device module. Use managed Python for student installations.
- Physical trials, native cross-platform hardware acceptance and public release remain
  separate gates.

### 0.7.0 candidate — three-layer control and student distribution

- Introduce immutable control schemes for fixed ACT, visual policy groups and visual
  direct control. Freeze task configuration and keep chat models independent.
- Enforce bounded action grants in Runtime protocol 3, with action budgets, expiry,
  generation checks and confirmed-stop requirements. Fixed tasks need no model key.
- Add guided SO-101 discovery, calibration selection, camera preview/handoff, saved
  device profiles, policy import and explicit supervised acceptance.
- Add scheme structure views, optional component installation, durable install jobs,
  cancellation/retry, hashed dependency bundles and managed update/rollback commands.
- Ship Shell/PowerShell candidate installers and three SO-101 simulation presets.
  Pin MuJoCo 3.12.0 to the validated scene format. Preserve the npm compatibility entry.
- Document software, hardware and student acceptance separately. No release publication
  or physical-support claim is implied by this candidate.

- Add a GitHub-archive npm/npx launcher with uv-managed, fingerprinted host and device
  environments. Discover installed runtime interpreters in the setup interface.
- Use `~/.nerv` for user data in both source and installed launches. Preserve old
  checkout-local histories without automatic migration or overwriting user data.

## [0.6.3] — standard SO-101 development candidate, 2026-10-23

- Fix the first real-device product contract to standard SO-101 with LeRobot 0.6.1,
  degree joints, native 0–100 gripper positions and two named course cameras.
- Separate the device owner from policy backends. Add bounded joint and gripper tools,
  operator-only sessions, observation-bound decisions and native ACT import/check workflows.
- Preserve requested, sent and measured targets separately, including native clipping and
  failed writes. Add explicit no-motion inference, disconnect and operator torque release.
- Ship the static interface and product defaults in the host wheel. Document separate host
  and device environments, fixed policy declarations and software/physical support status.
- Use portable locks and path handling; store Windows credentials in Windows Credential
  Manager. Add a Linux/Windows/macOS software workflow. Hardware acceptance remains pending.

- Consolidate manual device, robot, world, camera and task controls in Operator Toolbox.
  Keep stop task and emergency stop in the top toolbar and cameras free of configuration forms.
- Test candidate provider keys with one generated image before saving; keep existing keys on
  failed, cancelled or superseded tests. Session creation checks registered keys before side effects.
- Separate optional API diagnostics from model eligibility and surface sanitized, localized
  model failures without cancelling independent robot tasks. Bind access permission to the
  capability manifest reviewed by the operator.

## [0.6.2] — development snapshot, 2026-10-21

- Split conversational Agent and System 2 into independent harness runs, context views,
  cancellation signals and usage scopes. Add versioned task updates and acknowledged stops.
- Separate five capability domains; runtime protocol 2 exposes robot actions independently
  from auxiliary Agent tools and sensors. Incompatible workers fail before preparation.
- Keep chat available during execution and teleoperation. Add independent task events and
  sourced robot-activity bubbles inside the camera frame, separate from raw image inputs.
- Add simulation-only World Control, per-instance MJCF generation, object schemas and source
  fingerprints. Reset keeps configuration; rebuild creates a new instance and freezes old sessions.
- Serialize journal readers with writers, preserve old histories, and mark interrupted tasks
  unknown without replay. Retain the G1 path and all prior README media.
- This local development snapshot does not certify paid VLM behavior, physical tasks or ultimate.

- Set the supported MuJoCo simulation baseline to 3.12, matching the qualified workbench environment.
- Enable SO-101 simulation with single-object basket placement, three-snack sorting and five-disk Hanoi worlds. Add replaceable rigid/native-flex objects, cameras, offline task measurements and asset qualification in the worlds submodule.
- Add validated `spawn.initial_joints` world configuration, retained during initialization and whole-scene reset. Keep task truth outside body observations and the real ACT binding independent.

## [0.6.1] — development snapshot, 2026-10-20

- Added provider-level, write-only API key settings for OpenAI, DeepSeek, Gemini, xAI
  and Anthropic, stored outside the checkout with private directory/file permissions.
  Existing environment keys are ignored by the visual registry; users re-enter keys.
- Added curated Gemini, Grok and Claude VLMs, native reasoning effort choices,
  stateless Interactions and Messages adapters, and signed continuation replay.
- Replaced JSON-only registration editing with model settings forms; invalidated stale
  readiness receipts when their request contract changes. Validation remains explicit
  and billable; offline software fixtures do not qualify models for physical acceptance.
- Runtime SDK and LeRobot adapter remain at 0.6.0; this host update does not change
  their protocol or the 1.0.0 physical acceptance requirements.

## [0.6.0] — development snapshot, 2026-10-19

- Added durable session journals, legacy migration, scoped history queries, whole-tool-group
  compaction, request budgeting, cancellable Responses providers and generation-guarded commits.
- Extracted independent runtime SDK and entry-point discovery; wrapped the existing simulator
  and added the LeRobot 0.6.1 native ACT adapter with shared cameras and local supervision.
- Registered the original snack_into_box artifact by file fingerprint. Added explicit device
  preparation, policy loading, managed execution and disarmed emergency-release behavior.
- Added visual-only model registration, write-only credentials, per-model effort and separate
  image/tool/continuation checks. Added startup robot/environment selection and named camera views.
- Context overflow now returns an explicit pause message; incomplete provider responses are
  retained in raw events without replaying their continuation as live tool calls.
- Physical acceptance, paid API verification and full rendered G1 regression remain separate.
  This development snapshot does not qualify for 1.0.0.

## [0.5.0] — 2026-10-19

Audited development baseline after moving the checkout. Recreated the local Python
entry points and editable installation at the current checkout. Existing v0.2.0
history and both submodule revisions are retained. Context, turn and gate baseline:
10 tests passed. This checkpoint does not certify hardware or current cloud APIs.

The 2026-09-08 interaction update adds operator testing for apt's 22 appliance joints
and nine movable objects, measured refrigerator-task evaluation, interruption and reset
handling, house lighting phases, and collision-based ground-support and turning checks.
Nerv World Explore provides a read-only floor guide built from the scene models. The
existing robot policy is unchanged; autonomous manipulation and stair traversal remain
outside this update. The development and validation records retain failures, actual routes,
browser measurements and the authorized local service activation.

The residence catalogue now exposes `apt` and `house`. The duplex keeps the original
apartment's Central Park environment and four lighting phases, and the hillside mansion
continues under the shorter name. Numbered maps are retired in the worlds submodule.

Starting a session refuses to reuse a live body connected to another world or world bus.
Externally attached bodies are checked against current health before reuse. Existing session
history is retained; updating the checkout does not restart or rebind resident nodes.

## [0.2.0] — 2026-09-06

First usable release. The framework is verified end to end on the Unitree G1 in the `apt2`
world: an OpenAI or Claude brain observes through the body's head camera, walks and turns with
the released gait policy, brakes at walls and reports measured distances; the operator arms the
session, drives the body from the remote control, holds the pose with E-STOP, resets the world,
and watches every signal on the dashboard and in the logs. The checkout is self-contained
(`worlds/` and `policies/` submodules, one virtualenv); trust is bound to node identity.
The SO-101 arm is registered with its LeRobot bus endpoint but has no world yet.

## [0.1.2] — 2026-09-06

Emergency stop that keeps the pose. `POST /hold` on a body node latches the targets the PD is
tracking and stops the family thinking; `POST /release` lifts it. A fall latches the hold by
itself, so a fallen humanoid no longer thrashes under its gait policy. A walking biped is first
told to stand and latched once still (`hold_settle_s`, `hold_still_rad_s`, measured on the
g1-29dof-turn gait) — freezing legs mid-stride topples it. `held` rides in `/health` and in the
brain's observation; mutating verbs are refused while held. Platform: `POST /api/sessions/{sid}/estop`,
`/release`, `/reset` (spawn pose, simulated worlds), each written into the session as an operator
line. Web: an E-STOP row in the remote control with Release and Reset world.

The chase camera can be nudged: `POST /view {zoom, yaw, pitch}` on the world node scales the
distance and swings / tilts the view around the body (clamped by `chase_zoom_*`, `chase_pitch_*`,
eased over a few frames by `chase_ease`) while the MJPEG stream stays connected; the web's
third-person tile carries zoom in/out, orbit left/right, tilt up/down and a default button, and
sends the default when the view opens and closes, so a reopened view is the default view. The
middle area no longer scrolls: the selected views share the height in a grid sized by their count.

Trust records are keyed by node identity (`body:<name>`, `tool:<name>`) and hashed over the
node's guidance and tools only, never its URL: the launcher hands out ports from a pool, and a
re-launched body used to come back as a stranger with its verbs hidden. Version-1 (URL-keyed)
trust files are dropped on load — approve each node once more. The remote control now says so
when the body node is unapproved or unreachable.

## [0.1.1] — 2026-09-03

Self-contained checkout. `worlds/` is now the `nerv-world` submodule (the scene library, carrying the
world descriptors) and `policies/` the `nerv-policies` submodule;
registry paths are relative to the repository root, so `ALICE_HOUSE_ROOT`, `NERV_POLICIES_ROOT` and
`NERV_SIM_PYTHON` are gone. One virtualenv (`pip install -e ".[all]"`) runs the platform, the world
node and the simulated bodies; `NERV_LEROBOT_PYTHON` stays optional for the real arm.

## [0.1.0] — 2026-09-02

First NERV. A platform (roscore without ROS) that couples a brain to a body in a world, with
tools within reach, over five interfaces — NERV/Operator, NERV/Brain, NERV/Body, NERV/World,
NERV/Tool — each split into a data plane (what the brain may see) and a control plane.

- Actions go to the body, not the world; the body and the world are two processes joined by a
  motor bus shaped after Unitree LowCmd/LowState and LeRobot send_action/get_observation.
- Two body families: `humanoid` (skills driven by a released gait policy) and `arm`
  (primitives). Two bodies: `humanoid-unitree-g1`, `arm-lerobot-so101`. One world: `apt2`
  (nerv-world, MuJoCo). One tool: `calculator`.
- A session is brain × body × world; the registry refuses pairs the world has no arena for.
  Sessions start disarmed; only the operator arms them, and the body node holds a second switch.
- Sensor streams: the body publishes what it carries, the world publishes what is mounted in
  it; NERV assembles the brain's observation and refuses anything that looks like ground truth.
- The brain is a plugin behind a message protocol: Claude, OpenAI-compatible, Ollama, mock.
