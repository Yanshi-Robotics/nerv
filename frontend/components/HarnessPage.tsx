"use client";
import { useMemo, useState } from "react";
import type { Registry } from "@/lib/api";
import { useI18n } from "@/lib/i18n";
import type { Project, WorldInstance } from "@/lib/projects";
import AgentPairModal from "./AgentPairModal";

type HarnessTab = "coop" | "strict" | "monitor" | "setup";
type SnippetView = "cli" | "yaml";

const HARNESS_REPO_URL = "https://github.com/Yanshi-Robotics/nerv-harness";

export default function HarnessPage({
  registry,
  projects,
  worldInstances,
  hostMode,
  onNavigate,
  onRefresh,
  embedded = false,
}: {
  registry: Registry | null;
  projects: Project[];
  worldInstances: WorldInstance[];
  hostMode: "dev" | "release";
  onNavigate: (route: string) => void;
  onRefresh: () => void;
  embedded?: boolean;
}) {
  const { t } = useI18n();
  const [modeTab, setModeTab] = useState<HarnessTab>("coop");
  const [snippetView, setSnippetView] = useState<SnippetView>("cli");
  const [copied, setCopied] = useState(false);
  const [pairOpen, setPairOpen] = useState(false);

  const liveWorld = useMemo(
    () =>
      worldInstances.find((w) => ["ready", "preparing", "changing"].includes(w.status)) ||
      worldInstances[0] ||
      null,
    [worldInstances],
  );
  const homeArg = hostMode === "dev" ? " --nerv-home ~/.nerv/dev/home" : "";

  const snippets = useMemo(() => {
    const worldId = liveWorld?.world_instance_id || "world_shared_instance_id";
    const worldName = liveWorld?.world || "apt";
    return {
      coop: {
        cli: `# 1. Grant a shared world quota in NERV, then launch a cooperative swarm\nnerv-harness run \\\n  --config configs/coop_swarm_apartment.yaml \\\n  --session-dir ./temp/swarm-coop \\\n  --wait-for-go-file ./temp/swarm-coop/operator-go.flag${homeArg}\n\n# 2. After operator approves in NERV UI, trigger synchronized Phase 2 GO\ntouch ./temp/swarm-coop/operator-go.flag`,
        yaml: `session:\n  isolation_policy: cooperative-swarm\n  world_instance_id: "${worldId}"\n  scene: "${worldName}"\n  receipt_watchdog_s: 35\n  vision_window_turns: 2\nroster:\n  - name: agent-gpt\n    provider: openai/gpt-6.2-sol\n    role: "Navigate from living room and yield at doorways"\n  - name: agent-deepseek\n    provider: deepseek/deepseek-flash\n    role: "Explore corridor and coordinate rendezvous via @mention"`,
      },
      strict: {
        cli: `# Strict sensor-only benchmark: workers are hard-blocked from board reads\nnerv-harness run \\\n  --config configs/strict_dual_rendezvous.yaml \\\n  --session-dir ./temp/swarm-strict \\\n  --on-ready-cmd "./scripts/operator-approve-hook.sh"${homeArg}`,
        yaml: `session:\n  isolation_policy: strict-sensor-only\n  world_instance_id: "${worldId}"\n  scene: "${worldName}"\n  receipt_watchdog_s: 35\n  vision_window_turns: 2\nroster:\n  - name: agent-gpt\n    provider: openai/gpt-6.2-sol\n    role: "Independent onboard-sensor navigation (zero board read access)"\n  - name: agent-deepseek\n    provider: deepseek/deepseek-flash\n    role: "Independent onboard-sensor navigation (zero board read access)"`,
      },
      monitor: {
        cli: `# Launch strictly read-only loopback Swarm Monitor (GET-only, POST -> 405)\nnerv-harness ui --session-dir ./temp/swarm-coop --port 8175\n\n# Deep-link directly into the live @mention Board view:\n# http://127.0.0.1:8175/?tab=board`,
        yaml: `# Read-only Swarm Monitor views (127.0.0.1:8175)\nviews:\n  - Overview     # Session state, isolation policy, safety interlock count\n  - Board        # Append-only board.jsonl @mention / @all handoff log\n  - Members      # Live worker models, token ledgers, watchdog refreshes\n  - Graph        # Coordinator <-> worker message topology\n  - Telemetry    # Action durations, latencies, and stop receipts`,
      },
      setup: {
        cli: `# Install standalone nerv-harness CLI in its own virtual environment\ngit clone https://github.com/Yanshi-Robotics/nerv-harness.git\ncd nerv-harness\nuv venv .venv --python 3.12\nuv pip install --python .venv/bin/python -e ".[dev]"\n\n# Verify offline L1 suite and local provider credentials (never prints keys)\n.venv/bin/pytest -v\n.venv/bin/nerv-harness doctor`,
        yaml: `# Key hygiene & separation contract\nsecurity:\n  credentials: "Loaded in-memory via SecretStr from env or local key file"\n  logs: "Zero API keys in board.jsonl, plan.json, or session-summary.json"\n  nerv_boundary: "Connects strictly through standard nerv mcp stdio"\n  safety_gate: "Never bypasses NERV operator approval or E-STOP"`,
      },
    };
  }, [liveWorld, homeArg]);

  const activeCode = snippets[modeTab][snippetView];

  async function copyCode() {
    try {
      await navigator.clipboard.writeText(activeCode);
      setCopied(true);
      setTimeout(() => setCopied(false), 1800);
    } catch {
      /* ignore clipboard refusal */
    }
  }

  return (
    <div className={embedded ? "space-y-10" : "console-page space-y-10"}>
      {/* Header / Embedded Sub-Banner */}
      {embedded ? (
        <section className="world-specs-card flex flex-wrap items-start justify-between gap-4">
          <div className="space-y-1.5 max-w-3xl">
            <div className="flex flex-wrap items-center gap-2">
              <h2 className="section-title">{t("nerv-harness Swarm Host")}</h2>
              <span className="spec-chip spec-chip-mono">nerv-harness CLI</span>
              <span className="spec-chip">{t("Independent Open-Source Repo")}</span>
            </div>
            <p className="muted text-xs leading-relaxed">
              {t(
                "A NERV-native multi-agent Swarm host built alongside NERV Core so heterogeneous AI models (OpenAI, DeepSeek, Anthropic, or local VLMs) can safely coordinate multiple robots in one shared physics or physical world over standard nerv mcp.",
              )}
            </p>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <button
              type="button"
              className="nerv-control nerv-primary action action-sm"
              onClick={() => setPairOpen(true)}
            >
              {t("Grant Dynamic World")}
            </button>
            <a
              className="nerv-control action action-sm"
              href={HARNESS_REPO_URL}
              target="_blank"
              rel="noreferrer"
            >
              GitHub ↗
            </a>
          </div>
        </section>
      ) : (
        <header className="console-page-header">
          <div className="space-y-1.5 max-w-3xl">
            <div className="flex flex-wrap items-center gap-2.5">
              <h1>{t("Harness")}</h1>
              <span className="spec-chip spec-chip-mono">nerv-harness CLI</span>
              <span className="spec-chip">{t("Independent Open-Source Repo")}</span>
            </div>
            <p className="muted">
              {t(
                "A NERV-native multi-agent Swarm host built alongside NERV Core so heterogeneous AI models (OpenAI, DeepSeek, Anthropic, or local VLMs) can safely coordinate multiple robots in one shared physics or physical world over standard nerv mcp.",
              )}
            </p>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <button
              type="button"
              className="nerv-control action action-sm"
              onClick={() => onNavigate("orchestrator")}
            >
              {t("MCP Orchestrator")}
            </button>
            <button
              type="button"
              className="nerv-control nerv-primary action action-sm"
              onClick={() => setPairOpen(true)}
            >
              {t("Grant Dynamic World")}
            </button>
            <a
              className="nerv-control action action-sm"
              href={HARNESS_REPO_URL}
              target="_blank"
              rel="noreferrer"
            >
              GitHub ↗
            </a>
          </div>
        </header>
      )}

      {/* Why a dedicated Swarm Harness? — Architecture Layers */}
      <section className="space-y-3">
        <div>
          <h2 className="section-title">{t("Swarm architecture & multi-agent control flow")}</h2>
          <p className="muted text-xs mt-0.5">
            {t(
              "Generic coding-agent loops expire 35s supervision receipts, bloat prompt context with raw camera frames, and lack multi-robot safety interlocks. nerv-harness solves this cleanly above the model-agnostic nerv mcp boundary.",
            )}
          </p>
        </div>

        <div className="harness-arch-stack">
          {/* Layer 1: Coordinator */}
          <div className="harness-tier harness-tier-top">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <span className="orch-arch-kicker">
                {t("Swarm Coordinator · Parallel Setup, Approval Gate & Interlock")}
              </span>
              <span className="spec-chip spec-chip-mono">Phase 1 → Operator GO → Phase 2</span>
            </div>
            <p className="text-xs text-neutral-400 leading-relaxed">
              {t(
                "Allocates robots in parallel, writes ready-manifest.json, pauses at the operator safety gate (never self-unlocking), and broadcasts concurrent task_cancel across every Brain on any fall, fault, or Ctrl-C.",
              )}
            </p>
          </div>

          <div className="harness-tier-connector" aria-hidden="true">
            <span>↓</span>
            <span>{t("Zero-polling @mention routing · Per-robot worker lifecycle")}</span>
          </div>

          {/* Layer 2: Three core Swarm pillars */}
          <div className="harness-pillars-grid">
            <div className="orch-arch-node">
              <span className="orch-arch-kicker">{t("Shared Board & Dual Isolation")}</span>
              <p className="text-xs text-neutral-400 leading-relaxed">
                {t(
                  "Append-only board.jsonl with @mention/@all wakeup, plan.json threads, and context-preserving model hot-swap. Toggle strict-sensor-only (hard-blocks worker reads) vs cooperative-swarm (semantic peer handoffs).",
                )}
              </p>
            </div>
            <div className="orch-arch-node">
              <span className="orch-arch-kicker">{t("Heterogeneous Robot Workers")}</span>
              <p className="text-xs text-neutral-400 leading-relaxed">
                {t(
                  "Mix GPT, DeepSeek, Claude, or local endpoints on different robots in one run. Built-in 35s receipt-TTL watchdog, k-turn sliding vision window, and local capabilities() argument clamping.",
                )}
              </p>
            </div>
            <div className="orch-arch-node">
              <span className="orch-arch-kicker">{t("Read-Only Swarm Monitor (:8175)")}</span>
              <p className="text-xs text-neutral-400 leading-relaxed">
                {t(
                  "Strictly GET-only loopback dashboard (POST/PUT/DELETE return 405) inspecting Overview, Board, Members, Graph, and token/latency Telemetry without exposing any control write path.",
                )}
              </p>
            </div>
          </div>

          <div className="harness-tier-connector" aria-hidden="true">
            <span>↓</span>
            <span>{t("Standard local stdio nerv mcp · Zero ground-truth leakage")}</span>
          </div>

          {/* Layer 3: NERV Brain Core */}
          <div className="harness-tier">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <span className="orch-arch-kicker">
                {t("NERV Brain Core & Shared Physics / Hardware World")}
              </span>
              <span className="spec-chip spec-chip-mono">
                platform_describe · robot_allocate · brain_attach · observe · action
              </span>
            </div>
            <p className="text-xs text-neutral-400 leading-relaxed">
              {t(
                "Owns MuJoCo or physical robot runtimes, onboard cameras/LiDAR/IMU, bounded actions, single-use observation receipts, and instant operator E-STOP.",
              )}
            </p>
          </div>
        </div>
      </section>

      {/* Interactive Multi-Agent Control Workbench */}
      <section className="space-y-4">
        <div>
          <h2 className="section-title">{t("How to run multi-agent control with nerv-harness")}</h2>
          <p className="muted text-xs mt-0.5">
            {t(
              "Start a shared simulation world in Worlds, grant a dynamic quota here or in Orchestrator, then launch nerv-harness from your terminal.",
            )}
          </p>
        </div>

        <div className="orch-split">
          <div className="space-y-5">
            <div className="orch-segment-group" role="tablist" aria-label={t("Harness workflow")}>
              {(
                [
                  ["coop", "Cooperative Swarm"],
                  ["strict", "Strict Isolation"],
                  ["monitor", "Monitor (:8175)"],
                  ["setup", "Install"],
                ] as const
              ).map(([id, label]) => (
                <button
                  key={id}
                  type="button"
                  role="tab"
                  aria-selected={modeTab === id}
                  className={`orch-segment ${modeTab === id ? "orch-segment-active" : ""}`}
                  onClick={() => {
                    setModeTab(id);
                    setSnippetView("cli");
                    setCopied(false);
                  }}
                >
                  {t(label)}
                </button>
              ))}
            </div>

            {modeTab === "coop" && (
              <div className="space-y-3">
                <h3 className="text-[15px] font-semibold">
                  {t("Peer doorway yielding & area partitioning across heterogeneous models")}
                </h3>
                <p className="muted text-[13px]">
                  {t(
                    "Workers share semantic text updates on board.jsonl (never raw ground-truth poses) to divide rooms, avoid narrow hallway collisions, and hand off tasks while each robot acts strictly from its own cameras.",
                  )}
                </p>
                <ol className="orch-steps">
                  <li>
                    <span className="orch-step-num">1</span>
                    <span>
                      {t(
                        "Create and start an empty shared world (such as Manhattan Duplex or Beverly Hills Villa) in Worlds.",
                      )}
                    </span>
                  </li>
                  <li>
                    <span className="orch-step-num">2</span>
                    <span>
                      {t(
                        "Click Grant Dynamic World to issue a Mode B client credential with collision-free spawn slots.",
                      )}
                    </span>
                  </li>
                  <li>
                    <span className="orch-step-num">3</span>
                    <span>
                      {t(
                        "Run nerv-harness; verify allocated Brains in NERV UI, then release the operator GO file.",
                      )}
                    </span>
                  </li>
                </ol>
              </div>
            )}

            {modeTab === "strict" && (
              <div className="space-y-3">
                <h3 className="text-[15px] font-semibold">
                  {t("Zero-communication sensor-only benchmark mode")}
                </h3>
                <p className="muted text-[13px]">
                  {t(
                    "For formal acceptance testing and ablation benchmarks, strict-sensor-only raises IsolationViolationError whenever any worker attempts to read peer board messages—guaranteeing independent sensor-only navigation.",
                  )}
                </p>
                <ol className="orch-steps">
                  <li>
                    <span className="orch-step-num">1</span>
                    <span>
                      {t("Set isolation_policy: strict-sensor-only in your swarm YAML config.")}
                    </span>
                  </li>
                  <li>
                    <span className="orch-step-num">2</span>
                    <span>
                      {t(
                        "Coordinator still broadcasts Phase 1 setup and Phase 2 GO; workers cannot read peer posts.",
                      )}
                    </span>
                  </li>
                  <li>
                    <span className="orch-step-num">3</span>
                    <span>
                      {t(
                        "Inspect exported harness-log.jsonl and agent-claims.json for reproducible evaluation.",
                      )}
                    </span>
                  </li>
                </ol>
              </div>
            )}

            {modeTab === "monitor" && (
              <div className="space-y-3">
                <h3 className="text-[15px] font-semibold">
                  {t("Inspect live or archived swarm runs on 127.0.0.1:8175")}
                </h3>
                <p className="muted text-[13px]">
                  {t(
                    "nerv-harness ui serves five read-only tabs (Overview, Board, Members, Graph, Telemetry) over loopback only. Every mutating HTTP method is rejected with 405 Method Not Allowed.",
                  )}
                </p>
                <ol className="orch-steps">
                  <li>
                    <span className="orch-step-num">1</span>
                    <span>{t("Point --session-dir at any live or completed swarm session.")}</span>
                  </li>
                  <li>
                    <span className="orch-step-num">2</span>
                    <span>
                      {t("Track @mention handoffs, 35s receipt refreshes, and per-model token spend.")}
                    </span>
                  </li>
                  <li>
                    <span className="orch-step-num">3</span>
                    <span>
                      {t("All robot motion control and E-STOP remain exclusively inside NERV.")}
                    </span>
                  </li>
                </ol>
              </div>
            )}

            {modeTab === "setup" && (
              <div className="space-y-3">
                <h3 className="text-[15px] font-semibold">
                  {t("Clean installation separate from NERV Host")}
                </h3>
                <p className="muted text-[13px]">
                  {t(
                    "nerv-harness ships in its own repository and virtual environment so LLM provider SDKs never pollute NERV's robot runtime. Verify setup with nerv-harness doctor before connecting.",
                  )}
                </p>
                <ol className="orch-steps">
                  <li>
                    <span className="orch-step-num">1</span>
                    <span>{t("Clone nerv-harness and install into its dedicated Python 3.12 venv.")}</span>
                  </li>
                  <li>
                    <span className="orch-step-num">2</span>
                    <span>{t("Run pytest for offline L1 verification (Mock NERV MCP + Safety Interlock).")}</span>
                  </li>
                  <li>
                    <span className="orch-step-num">3</span>
                    <span>{t("Run nerv-harness doctor to verify model provider keys without printing secrets.")}</span>
                  </li>
                </ol>
              </div>
            )}
          </div>

          {/* Unified Dark Code Panel */}
          <div className="orch-terminal">
            <div className="orch-terminal-bar">
              <div className="orch-terminal-tabs" role="tablist">
                <button
                  type="button"
                  role="tab"
                  aria-selected={snippetView === "cli"}
                  className={`orch-code-tab ${snippetView === "cli" ? "orch-code-tab-active" : ""}`}
                  onClick={() => {
                    setSnippetView("cli");
                    setCopied(false);
                  }}
                >
                  CLI
                </button>
                <button
                  type="button"
                  role="tab"
                  aria-selected={snippetView === "yaml"}
                  className={`orch-code-tab ${snippetView === "yaml" ? "orch-code-tab-active" : ""}`}
                  onClick={() => {
                    setSnippetView("yaml");
                    setCopied(false);
                  }}
                >
                  {modeTab === "monitor" || modeTab === "setup" ? "spec.yaml" : "swarm.yaml"}
                </button>
              </div>
              <div className="flex items-center gap-3">
                <span className="orch-terminal-source">
                  <span
                    className={`status-dot ${liveWorld ? "status-dot-live" : "status-dot-neutral"}`}
                    aria-hidden="true"
                  />
                  {liveWorld ? t("Live World ID") : t("Example Config")}
                </span>
                <button type="button" className="orch-copy-btn" onClick={copyCode}>
                  {copied ? t("Copied!") : t("Copy")}
                </button>
              </div>
            </div>
            <pre className="orch-terminal-body">
              <code>{activeCode}</code>
            </pre>
          </div>
        </div>
      </section>

      {/* Six NERV-Specific Optimizations (2x3 Hairline Grid) */}
      <section className="space-y-3">
        <h2 className="section-title">{t("Six NERV-specific multi-agent optimizations")}</h2>
        <div className="orch-rules-grid">
          <div className="orch-rule-cell">
            <h3>{t("1. Swarm Collaboration Primitives")}</h3>
            <p>
              {t(
                "Thread-safe append-only board.jsonl with monotonic sequence IDs, @mention/@all routing, zero-polling wait(), context-preserving switch_model(), and structured plan.json task tracking.",
              )}
            </p>
          </div>
          <div className="orch-rule-cell">
            <h3>{t("2. 35s Receipt-TTL Watchdog")}</h3>
            <p>
              {t(
                "Tracks monotonic observation receipt age and transparently refreshes stale receipts via safe re-observe before slow VLM reasoning turns expire supervision.",
              )}
            </p>
          </div>
          <div className="orch-rule-cell">
            <h3>{t("3. Dual Isolation Policy")}</h3>
            <p>
              {t(
                "Switch cleanly between strict-sensor-only (hard-blocks board reads for zero-cheat acceptance benchmarks) and cooperative-swarm (peer doorway & search coordination without ground truth).",
              )}
            </p>
          </div>
          <div className="orch-rule-cell">
            <h3>{t("4. MCP State Machine & Pre-flight Guard")}</h3>
            <p>
              {t(
                "Automates discovery, allocation, Brain binding, unique request_id idempotency, local capabilities() clamping, and explicit Phase 1 → Phase 2 operator approval hooks.",
              )}
            </p>
          </div>
          <div className="orch-rule-cell">
            <h3>{t("5. Heterogeneous Router & Sliding Vision")}</h3>
            <p>
              {t(
                "Mix OpenAI, DeepSeek, Anthropic, or OpenAI-compatible local models in one swarm while keeping raw PNG frames only for the newest k turns and compressing older steps into text.",
              )}
            </p>
          </div>
          <div className="orch-rule-cell">
            <h3>{t("6. Concurrent Safety Interlock & Telemetry")}</h3>
            <p>
              {t(
                "Any fall, collision, fatal worker exception, or Ctrl-C immediately broadcasts concurrent task_cancel across every managed robot and writes stop_receipts plus structured telemetry ledgers.",
              )}
            </p>
          </div>
        </div>
      </section>

      {/* Live Read-Only Monitor Preview & Verified L2 Benchmark */}
      <section className="space-y-4">
        <div className="space-y-1">
          <h2 className="section-title">{t("Read-only Swarm Monitor & verified L2 benchmark")}</h2>
          <p className="muted text-xs">
            {t(
              "Unedited capture from a bounded two-G1 simulation trial pairing GPT-6.2-Sol and DeepSeek-Flash in a shared MuJoCo apartment with operator approval enabled. Physical hardware trials remain separate.",
            )}
          </p>
        </div>

        <div className="harness-monitor-frame">
          <img
            src="/harness/swarm-board-l2.webp"
            alt={t("nerv-harness Read-Only Swarm Monitor board capture")}
            loading="lazy"
          />
        </div>

        <div className="orch-table-wrap">
          <table className="orch-table">
            <thead>
              <tr>
                <th>{t("Isolation mode")}</th>
                <th>{t("Heterogeneous roster")}</th>
                <th>{t("Wall time")}</th>
                <th>{t("Board msgs")}</th>
                <th>{t("35s refreshes")}</th>
                <th>{t("Verified result")}</th>
              </tr>
            </thead>
            <tbody>
              <tr>
                <td className="font-mono text-xs font-medium">cooperative-swarm</td>
                <td className="font-mono text-xs text-neutral-400">
                  GPT-6.2-Sol + DeepSeek-Flash
                </td>
                <td className="tabular-nums text-xs">60.5 s</td>
                <td className="tabular-nums text-xs">14 (6 handoffs)</td>
                <td className="tabular-nums text-xs">1 + 1</td>
                <td className="text-xs text-neutral-300">
                  {t("Clean exit (rc=0) · peer doorway coordination verified")}
                </td>
              </tr>
              <tr>
                <td className="font-mono text-xs font-medium">strict-sensor-only</td>
                <td className="font-mono text-xs text-neutral-400">
                  GPT-6.2-Sol + DeepSeek-Flash
                </td>
                <td className="tabular-nums text-xs">45.6 s</td>
                <td className="tabular-nums text-xs">8 (0 worker reads)</td>
                <td className="tabular-nums text-xs">1 + 1</td>
                <td className="text-xs text-neutral-300">
                  {t("Clean exit (rc=0) · worker board reads hard-blocked")}
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>

      <AgentPairModal
        open={pairOpen}
        projects={projects}
        worlds={worldInstances}
        registry={registry}
        initialMode="world"
        onClose={() => setPairOpen(false)}
        onPaired={onRefresh}
      />
    </div>
  );
}
