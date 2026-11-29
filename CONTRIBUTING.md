# Contributing to NERV

NERV connects external Agents to robot projects through MCP and local task services. Training
and automatic calibration are outside its scope. The first real product contract is
standard SO-101 with LeRobot 0.6.1; see the [student guide](guides/standard-so101.md).

## Prepare a change

Describe the problem, the affected runtime or interface, and a reproducible case. Keep
device details in adapters and policy details in policy backends. Core services should
use declared capabilities. A new robot or policy needs its own compatibility evidence;
an interface fixture does not establish that a real model or robot works.

## Source directories and installed data

| Location | Purpose |
|---|---|
| `src/`, `frontend/`, `packages/` | Application and Runtime source |
| `nerv-assets/` | Asset submodule: robot models, residential scenes, SO-101 workbenches, generators and scene descriptors |
| `assets/` | Application and documentation media |
| `NERV_HOME` (default `~/.nerv`) | Managed environments, build workspaces, downloaded assets, policies and channel data |

The asset repository and its checkout directory are both named `nerv-assets`.
Source, installed and external asset registries all use `nerv-assets/`. The former
`worlds/` directory layout is unsupported: reinstall old scene modules using the new
layout. There is no automatic conversion or fallback. Preserve personal asset edits
and user data before reinstalling. World remains the runtime concept, with `world.yaml`
descriptors and world API identifiers.

For a fresh development checkout:

```bash
git clone --recurse-submodules https://github.com/Yanshi-Robotics/nerv.git
cd nerv
git submodule sync --recursive
git submodule update --init --recursive
```

Before updating an existing checkout across this rename, preserve and commit any asset
submodule changes. If Git leaves an old `worlds/` directory behind, inspect its local
changes and untracked assets before removing anything. Do not copy it over the new
submodule or delete it to silence a warning. Use `git submodule status` and `.gitmodules`
to verify the target path and pinned revision. Asset changes are committed in the asset
repository first; the application then records that revision in its submodule pointer.

## Run and build outside the checkout

NERV keeps all local development virtual environments, frontend `node_modules`, build workspaces, caches, and release artifacts outside the Git checkout under `~/.nerv/`. Edit files in your Git checkout; never create `.venv`, `node_modules`, `__pycache__`, or build artifacts inside the repository.

### Live local development server

Start the live backend (`uvicorn --reload` on `:8170`) and shadow Next.js 16 Turbopack dev server (`:8100`) with zero checkout pollution:

```bash
git submodule update --init --recursive
python3 -B scripts/dev.py
```

`scripts/dev.py` creates an isolated Python 3.12 editable environment under `~/.nerv/dev/venv/<hash>`, a shadow frontend workspace under `~/.nerv/dev/frontend/<hash>`, and an isolated dev home under `~/.nerv/dev/home` (never touching your installed `~/.nerv` release). Useful flags:

- `python3 -B scripts/dev.py --smoke-check` — verify backend APIs, CORS, frontend SSR, and clean shutdown automatically.
- `python3 -B scripts/dev.py --print-python` — print the out-of-tree dev venv Python path for running `pytest` / `ruff`.
- `python3 -B scripts/dev.py --api-port 8171 --web-port 8101` — choose alternate ports when an installed `nerv` is already listening on `8170`.

Connect an external MCP agent to a running dev server with `--home`:

```bash
nerv mcp --home ~/.nerv/dev/home --client CLIENT_ID
```

### Build and validate a release candidate

Release candidate builds are completely separate from the `nerv` runtime CLI (the legacy `nerv preview` channel was retired in `1.0.0`). Use Python 3.12 and `uv` 0.12.2 to run the managed release builder:

```bash
python3 -B scripts/ci_managed.py
```

This snapshots indexed source files into `.nerv/ci`, fetches locked build tools (`release/build-tools.json`, `release/build.lock`), compiles the static frontend (`nerv-web-<ver>.zip`) and all five Python wheels (`nerv`, `nerv-runtime-sdk`, `nerv-runtime-lerobot`, `nerv-runtime-ros2`, `nerv-bridge-mujoco-ros2`), packages `nerv-installer.pyz`, emits `manifest-v2.json` + `0.9.1`-compatible `release.json`, and runs validation plus an isolated install/update/rollback smoke test without touching your installed `~/.nerv`.

Dependency baselines live in `release/components.json`, `release/constraints/`, `release/build.lock`, and `release/validation.lock`. Change them deliberately and test affected runtimes. Simulation checks, model inference, and physical task acceptance remain separate. The [asset guide](guides/assets.md) explains pure-data World Packs v2 and personal revisions.

Run `python3 -B scripts/check_source_clean.py` before committing to confirm zero generated directories or caches exist inside the source checkout.

## Review and evidence

Keep a pull request focused and describe the resulting behavior, tests and remaining
limitations. Update both language guides when changing student workflows. Preserve the
distinction between configuration checks, model inference, simulated motion and physical
task completion. Include a failure case for changes to motion authorization or cancellation.

Do not connect hardware in CI. Physical testing requires an operator, supported hardware
and an explicit record of outcomes and interventions. Reports should distinguish a target
request, the driver's sent target, measured position and actual task outcome.

## Report a problem

Use the issue template and include versions, OS, reproduction steps and sanitized error
text. Remove API keys, serial numbers, usernames, private paths, images of people and
unrelated logs. Share a minimal configuration with device paths replaced by placeholders.
Do not upload trained weights or camera recordings unless you have permission to distribute
them. A report can describe model feature shapes and processor filenames without uploading
the model.

## AI contributors

Gemini (Antigravity), Codex, and DeepSeek Harness have contributed AI-assisted development to NERV.
Maintainers review changes and remain responsible for merge and release decisions.
AI-assisted contributions follow the same scope, testing and evidence requirements
as other changes. Companion multi-agent Swarm orchestration (`nerv-harness`) and planned
plugin integrations are described in the [roadmap](ROADMAP.md).

### Managed environment cleanup

Run `nerv doctor` to inspect installed environments, active leases, and legacy directories (such as a retired pre-`1.0.0` preview profile). Never delete active release environments manually while NERV is running.

## Contributing to the 1.0.0 Project, Orchestrator, and MCP workflow

The ordinary chat interface is retired. Keep external Agent context and credentials in
that client; optional managed robot decision services remain separate. Projects and runs
reuse the task/execution services rather than creating another action path. Changes to
control ownership, observation freshness, idempotency or supervision need failure tests
that show stale, revoked and late requests being refused.

Use [the MCP guide](guides/mcp.md) and the in-app **Orchestrator** tab (`#orchestrator`) for the paired stdio bridge. A local SDK fixture does not
establish compatibility with a named Agent application. Record client versions and test
image delivery, task status, stop, reconnect and supervision loss separately. Never use
synthetic events or architecture illustrations as evidence of a real robot trial.

Public figures live in `assets/readme/diagrams/`; update the editable Python/SVG sources
and both languages together. Keep earlier world media with accurate version captions.
