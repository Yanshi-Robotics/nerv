"use client";
import { useCallback, useEffect, useMemo, useState } from "react";
import type { Registry, SessionSummary } from "@/lib/api";
import { useI18n } from "@/lib/i18n";
import {
  BOUND_BRAIN_TOOLS,
  buildOrchestratorSnippets,
  deriveOrchestratorContext,
  DISCOVERY_TOOLS,
  type OrchestratorMode,
} from "@/lib/orchestrator";
import {
  isUserProject,
  projectRequest,
  type AgentConnection,
  type Project,
  type WorldInstance,
} from "@/lib/projects";
import AgentPairModal from "./AgentPairModal";
import NavigationIcon from "./NavigationIcon";

export default function OrchestratorPage({
  registry,
  projects,
  worldInstances,
  sessions,
  hostMode,
  onNavigate,
  onRefresh,
}: {
  registry: Registry | null;
  projects: Project[];
  worldInstances: WorldInstance[];
  sessions: SessionSummary[];
  hostMode: "dev" | "release";
  onNavigate: (route: string) => void;
  onRefresh: () => void;
}) {
  const { t } = useI18n();
  const [connections, setConnections] = useState<AgentConnection[]>([]);
  const [loadError, setLoadError] = useState("");
  const [pattern, setPattern] = useState<OrchestratorMode>("attach");
  const [toolPhase, setToolPhase] = useState<"discovery" | "bound">("discovery");
  const [copiedKey, setCopiedKey] = useState("");
  const [pairOpen, setPairOpen] = useState(false);
  const [pairMode, setPairMode] = useState<"attach" | "world">("attach");

  const refreshConnections = useCallback(async () => {
    try {
      const res = await projectRequest("agent-connections");
      setConnections(Array.isArray(res) ? res : res.connections || []);
      setLoadError("");
    } catch (e) {
      setLoadError((e as Error).message);
    }
  }, []);

  useEffect(() => {
    void refreshConnections();
  }, [refreshConnections]);

  const activeConnections = useMemo(
    () => connections.filter((c) => !c.revoked),
    [connections],
  );
  const modeBCount = useMemo(
    () => activeConnections.filter((c) => (c.world_grants?.length ?? 0) > 0).length,
    [activeConnections],
  );
  const modeACount = activeConnections.length - modeBCount;
  const userProjects = useMemo(() => projects.filter(isUserProject), [projects]);
  const liveSessions = useMemo(
    () => sessions.filter((s) => s.status === "active"),
    [sessions],
  );
  const liveWorlds = useMemo(
    () => worldInstances.filter((w) => ["ready", "preparing", "changing"].includes(w.status)),
    [worldInstances],
  );

  const ctx = useMemo(
    () =>
      deriveOrchestratorContext({
        connections,
        projects,
        worldInstances,
        hostMode,
      }),
    [connections, projects, worldInstances, hostMode],
  );
  const snippets = useMemo(() => buildOrchestratorSnippets(ctx), [ctx]);

  async function copySnippet(key: string, text: string) {
    try {
      await navigator.clipboard.writeText(text);
      setCopiedKey(key);
      setTimeout(() => setCopiedKey(""), 1800);
    } catch (e) {
      setLoadError((e as Error).message);
    }
  }

  const activeTools = toolPhase === "discovery" ? DISCOVERY_TOOLS : BOUND_BRAIN_TOOLS;

  return (
    <div className="console-page space-y-8">
      {/* Header */}
      <header className="console-page-header">
        <div className="space-y-1.5 max-w-3xl">
          <div className="flex flex-wrap items-center gap-2">
            <h1>{t("Orchestrator")}</h1>
            <span className="state-pill state-pill-agent">{t("Model-Agnostic MCP Plane")}</span>
            {hostMode === "dev" && (
              <span className="state-pill state-pill-warn">{t("Local dev mode")}</span>
            )}
          </div>
          <p className="muted">
            {t(
              "NERV owns the physical and simulated robot body, bounded skills, supervision receipts, and instant E-STOP. External AI models and multi-robot swarm orchestrators connect cleanly over standard stdio MCP.",
            )}
          </p>
        </div>
        <div className="flex flex-wrap gap-2">
          <button
            type="button"
            className="nerv-control action"
            onClick={() => {
              setPairMode("world");
              setPairOpen(true);
            }}
          >
            <NavigationIcon name="world" className="h-4 w-4" />
            {t("Grant Dynamic World")}
          </button>
          <button
            type="button"
            className="nerv-control nerv-primary action"
            onClick={() => {
              setPairMode("attach");
              setPairOpen(true);
            }}
          >
            <NavigationIcon name="plus" className="h-4 w-4" />
            {t("Quick Pair Agent")}
          </button>
        </div>
      </header>

      {loadError && (
        <p role="alert" className="error-text">
          {loadError}
        </p>
      )}

      {/* 1. Live Orchestration Readiness Strip */}
      <section aria-label={t("Live orchestration readiness")} className="orchestrator-kpi-grid">
        <button
          type="button"
          className="orchestrator-kpi-card"
          onClick={() => onNavigate("agents")}
        >
          <div className="flex items-center justify-between gap-2">
            <span className="text-xs font-medium text-neutral-400">{t("Paired agents")}</span>
            <span className="state-pill state-pill-agent">
              {modeACount} A · {modeBCount} B
            </span>
          </div>
          <strong className="text-2xl font-semibold tabular-nums">
            {activeConnections.length}
          </strong>
          <span className="text-xs text-neutral-400">
            {t("Manage credentials & brain bindings")} →
          </span>
        </button>

        <button
          type="button"
          className="orchestrator-kpi-card"
          onClick={() => onNavigate("worlds")}
        >
          <div className="flex items-center justify-between gap-2">
            <span className="text-xs font-medium text-neutral-400">{t("Shared worlds")}</span>
            <span
              className={`state-pill ${liveWorlds.length > 0 ? "state-pill-live" : "state-pill-neutral"}`}
            >
              {liveWorlds.length} {t("Live")}
            </span>
          </div>
          <strong className="text-2xl font-semibold tabular-nums">
            {worldInstances.length}
          </strong>
          <span className="text-xs text-neutral-400">
            {t("Inspect worlds & dynamic rosters")} →
          </span>
        </button>

        <button
          type="button"
          className="orchestrator-kpi-card"
          onClick={() => onNavigate("projects")}
        >
          <div className="flex items-center justify-between gap-2">
            <span className="text-xs font-medium text-neutral-400">{t("Projects & runs")}</span>
            <span
              className={`state-pill ${liveSessions.length > 0 ? "state-pill-live" : "state-pill-sim"}`}
            >
              {liveSessions.length} {t("Active")}
            </span>
          </div>
          <strong className="text-2xl font-semibold tabular-nums">{userProjects.length}</strong>
          <span className="text-xs text-neutral-400">
            {t("Open operator workbench")} →
          </span>
        </button>

        <button
          type="button"
          className="orchestrator-kpi-card"
          onClick={() => onNavigate("settings/guardrails")}
        >
          <div className="flex items-center justify-between gap-2">
            <span className="text-xs font-medium text-neutral-400">{t("Host MCP Bridge")}</span>
            <span className="state-pill state-pill-live">
              <span className="live-dot-emerald" aria-hidden="true" />
              {t("Ready")}
            </span>
          </div>
          <strong className="text-base font-semibold font-mono truncate">
            {hostMode === "dev" ? "nerv mcp --home ~/.nerv/dev/home" : "nerv mcp"}
          </strong>
          <span className="text-xs text-neutral-400">
            {t("Review guardrails & receipt TTL")} →
          </span>
        </button>
      </section>

      {/* 2. 3-Layer NERV Orchestration Architecture */}
      <section className="space-y-3">
        <div>
          <h2 className="section-title">{t("3-Layer NERV Architecture")}</h2>
          <p className="muted text-xs">
            {t(
              "Clean responsibility boundaries keep model reasoning, operator safety, and physics/hardware drivers independently upgradeable.",
            )}
          </p>
        </div>

        <div className="orchestrator-arch-stack">
          <div className="orchestrator-layer orchestrator-layer-top">
            <div className="orchestrator-layer-head">
              <span className="state-pill state-pill-agent">{t("Layer 3 · External Orchestrators")}</span>
              <span className="text-xs font-mono text-neutral-400">
                Claude Code · Codex · Python MCP SDK · nerv-harness
              </span>
            </div>
            <p className="text-xs text-neutral-300">
              {t(
                "Runs your chosen LLM/VLM planning loops, multi-agent task boards, or heterogeneous model routing completely outside NERV. Zero model lock-in.",
              )}
            </p>
          </div>

          <div className="orchestrator-wire" aria-hidden="true">
            <span className="orchestrator-wire-badge">
              {t("Standard stdio MCP · Bearer token · Single-flight heartbeat · Zero ground truth")}
            </span>
          </div>

          <div className="orchestrator-layer orchestrator-layer-mid">
            <div className="orchestrator-layer-head">
              <span className="state-pill state-pill-live">{t("Layer 2 · NERV Brain Core & Safety Plane")}</span>
              <span className="text-xs font-mono text-neutral-400">
                BrainInstance · 35s Receipt Watchdog · Guardrails · E-STOP
              </span>
            </div>
            <p className="text-xs text-neutral-300">
              {t(
                "Enforces operator-approved capabilities, single-use observation receipts, idempotent request_ids, bounded velocity/joint clamps, and non-replaying control leases.",
              )}
            </p>
          </div>

          <div className="orchestrator-wire" aria-hidden="true">
            <span className="orchestrator-wire-badge">
              {t("Modular capability runtimes · Pure-data World Packs v2 · Hardware pre-flight")}
            </span>
          </div>

          <div className="orchestrator-layer orchestrator-layer-base">
            <div className="orchestrator-layer-head">
              <span className="state-pill state-pill-sim">{t("Layer 1 · Modular Runtimes, Worlds & Robots")}</span>
              <span className="text-xs font-mono text-neutral-400">
                sim-mujoco · driver-ros2 · driver-lerobot · {registry?.worlds.length ?? 5}{" "}
                {t("Maps")} · {registry?.bodies.length ?? 6} {t("Robots")}
              </span>
            </div>
            <p className="text-xs text-neutral-300">
              {t(
                "Executes real hardware drivers and MuJoCo physics worlds uniformly across SO-101, LeKiwi, XLeRobot, Unitree G1, Unitree Go2, and Kite 1.",
              )}
            </p>
          </div>
        </div>
      </section>

      {/* 3. Interactive 3-Pattern Orchestration Playbook */}
      <section className="space-y-4">
        <div className="flex flex-wrap items-end justify-between gap-3">
          <div>
            <h2 className="section-title">{t("3 Orchestration Patterns")}</h2>
            <p className="muted text-xs">
              {t(
                "Choose single-robot project attach, dynamic multi-robot swarm allocation, or a direct Python MCP client.",
              )}
            </p>
          </div>
          <div className="filter-pill-group" role="tablist" aria-label={t("Orchestration pattern")}>
            <button
              type="button"
              role="tab"
              aria-selected={pattern === "attach"}
              className={`nerv-control filter-pill ${pattern === "attach" ? "nerv-selected" : ""}`}
              onClick={() => setPattern("attach")}
            >
              {t("Mode A · Single-Robot Attach")}
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={pattern === "swarm"}
              className={`nerv-control filter-pill ${pattern === "swarm" ? "nerv-selected" : ""}`}
              onClick={() => setPattern("swarm")}
            >
              {t("Mode B · Shared World Swarm")}
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={pattern === "sdk"}
              className={`nerv-control filter-pill ${pattern === "sdk" ? "nerv-selected" : ""}`}
              onClick={() => setPattern("sdk")}
            >
              {t("Mode C · Python MCP SDK")}
            </button>
          </div>
        </div>

        <div className="orchestrator-playbook-card">
          {pattern === "attach" && (
            <div className="space-y-4">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="space-y-1">
                  <div className="flex flex-wrap items-center gap-2">
                    <h3 className="text-base font-semibold">
                      {t("Attach an external agent to one robot project")}
                    </h3>
                    <span
                      className={`state-pill ${ctx.liveAttach ? "state-pill-live" : "state-pill-neutral"}`}
                    >
                      {ctx.liveAttach
                        ? t("Auto-filled from your paired agent")
                        : t("Example IDs — pair an agent to auto-fill")}
                    </span>
                  </div>
                  <p className="muted text-xs">
                    {t(
                      "Ideal for Claude Code, Codex, Cursor, or any desktop MCP host driving a single simulated or physical robot with full operator supervision.",
                    )}
                  </p>
                </div>
                {!ctx.liveAttach && (
                  <button
                    type="button"
                    className="nerv-control nerv-primary action action-sm"
                    onClick={() => {
                      setPairMode("attach");
                      setPairOpen(true);
                    }}
                  >
                    + {t("Quick Pair Agent")}
                  </button>
                )}
              </div>

              <div className="grid gap-4 lg:grid-cols-2">
                <div className="space-y-2">
                  <div className="flex items-center justify-between">
                    <span className="text-xs font-medium text-neutral-300">
                      {t("Stdio MCP CLI command")}
                    </span>
                    <button
                      type="button"
                      className="nerv-control action action-xs"
                      onClick={() => copySnippet("attach-cli", snippets.attachCli)}
                    >
                      {copiedKey === "attach-cli" ? t("Copied!") : t("Copy")}
                    </button>
                  </div>
                  <pre className="project-code font-mono text-xs">{snippets.attachCli}</pre>
                  <ol className="orchestrator-step-list text-xs text-neutral-300">
                    <li>
                      {t("Pair a Mode A agent and open the project workbench so the robot is live.")}
                    </li>
                    <li>
                      {t("Call capabilities, then observe to fetch camera frames and a receipt_id.")}
                    </li>
                    <li>
                      {t("Call acknowledge, control_acquire, task_start, and bounded action steps.")}
                    </li>
                  </ol>
                </div>

                <div className="space-y-2">
                  <div className="flex items-center justify-between">
                    <span className="text-xs font-medium text-neutral-300">
                      {t(".mcp.json configuration")}
                    </span>
                    <button
                      type="button"
                      className="nerv-control action action-xs"
                      onClick={() => copySnippet("attach-json", snippets.attachMcpJson)}
                    >
                      {copiedKey === "attach-json" ? t("Copied!") : t("Copy")}
                    </button>
                  </div>
                  <pre className="project-code font-mono text-xs">{snippets.attachMcpJson}</pre>
                </div>
              </div>
            </div>
          )}

          {pattern === "swarm" && (
            <div className="space-y-4">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="space-y-1">
                  <div className="flex flex-wrap items-center gap-2">
                    <h3 className="text-base font-semibold">
                      {t("Dynamic multi-robot allocation inside one shared physics world")}
                    </h3>
                    <span
                      className={`state-pill ${ctx.liveSwarm ? "state-pill-live" : "state-pill-neutral"}`}
                    >
                      {ctx.liveSwarm
                        ? t("Auto-filled from your world grant")
                        : t("Example IDs — grant a world to auto-fill")}
                    </span>
                  </div>
                  <p className="muted text-xs">
                    {t(
                      "Connect without --brain to enter Phase 1 discovery. Allocate multiple robots into collision-free slots, attach one MCP session per Brain, and coordinate over one shared MuJoCo clock.",
                    )}
                  </p>
                </div>
                {!ctx.liveSwarm && (
                  <button
                    type="button"
                    className="nerv-control nerv-primary action action-sm"
                    onClick={() => {
                      setPairMode("world");
                      setPairOpen(true);
                    }}
                  >
                    + {t("Grant Dynamic World")}
                  </button>
                )}
              </div>

              <div className="grid gap-4 lg:grid-cols-2">
                <div className="space-y-2">
                  <div className="flex items-center justify-between">
                    <span className="text-xs font-medium text-neutral-300">
                      {t("Phase 1 discovery MCP bridge")}
                    </span>
                    <button
                      type="button"
                      className="nerv-control action action-xs"
                      onClick={() => copySnippet("swarm-cli", snippets.swarmCli)}
                    >
                      {copiedKey === "swarm-cli" ? t("Copied!") : t("Copy")}
                    </button>
                  </div>
                  <pre className="project-code font-mono text-xs">{snippets.swarmCli}</pre>
                  <div className="flex items-center justify-between pt-2">
                    <span className="text-xs font-medium text-neutral-300">
                      {t(".mcp.json configuration")}
                    </span>
                    <button
                      type="button"
                      className="nerv-control action action-xs"
                      onClick={() => copySnippet("swarm-json", snippets.swarmMcpJson)}
                    >
                      {copiedKey === "swarm-json" ? t("Copied!") : t("Copy")}
                    </button>
                  </div>
                  <pre className="project-code font-mono text-xs">{snippets.swarmMcpJson}</pre>
                </div>

                <div className="orchestrator-companion-box space-y-2.5">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <span className="state-pill state-pill-sim">
                      {t("Independent Companion CLI")}
                    </span>
                    <button
                      type="button"
                      className="nerv-control action action-xs"
                      onClick={() => copySnippet("harness-cli", snippets.swarmHarnessCli)}
                    >
                      {copiedKey === "harness-cli" ? t("Copied!") : t("Copy")}
                    </button>
                  </div>
                  <h4 className="text-sm font-semibold">
                    {t("Reference multi-agent host: nerv-harness")}
                  </h4>
                  <p className="muted text-xs">
                    {t(
                      "nerv-harness is maintained in a separate repository with its own CLI binary (`nerv-harness`). It connects strictly through standard `nerv mcp` without special host backdoors—adding a shared swarm board, 35s receipt watchdog, dual isolation modes, and a read-only 8175 monitor.",
                    )}
                  </p>
                  <pre className="project-code font-mono text-xs">{snippets.swarmHarnessCli}</pre>
                </div>
              </div>
            </div>
          )}

          {pattern === "sdk" && (
            <div className="space-y-3">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="space-y-1">
                  <h3 className="text-base font-semibold">
                    {t("Build your own orchestrator with the official Python MCP SDK")}
                  </h3>
                  <p className="muted text-xs">
                    {t(
                      "Spawn `nerv mcp` over stdio from any Python/TypeScript runtime to integrate custom VLM planners, RL supervisors, or evaluation benchmarks.",
                    )}
                  </p>
                </div>
                <button
                  type="button"
                  className="nerv-control action action-sm"
                  onClick={() => copySnippet("python-sdk", snippets.pythonSdk)}
                >
                  {copiedKey === "python-sdk" ? t("Copied!") : t("Copy Python snippet")}
                </button>
              </div>
              <pre className="project-code font-mono text-xs">{snippets.pythonSdk}</pre>
            </div>
          )}
        </div>
      </section>

      {/* 4. Two-Phase MCP Tool Contract Reference */}
      <section className="space-y-3">
        <div className="flex flex-wrap items-end justify-between gap-3">
          <div>
            <h2 className="section-title">{t("2-Phase MCP Tool Contract")}</h2>
            <p className="muted text-xs">
              {t(
                "Connections start in Phase 1 Discovery (5 tools) when launched without --brain, then transition via brain_attach (emitting tools/list_changed) to Phase 2 Bound Brain (16 active tools).",
              )}
            </p>
          </div>
          <div className="filter-pill-group" role="tablist" aria-label={t("MCP tool phase")}>
            <button
              type="button"
              role="tab"
              aria-selected={toolPhase === "discovery"}
              className={`nerv-control filter-pill ${toolPhase === "discovery" ? "nerv-selected" : ""}`}
              onClick={() => setToolPhase("discovery")}
            >
              {t("Phase 1 · Discovery")} ({DISCOVERY_TOOLS.length})
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={toolPhase === "bound"}
              className={`nerv-control filter-pill ${toolPhase === "bound" ? "nerv-selected" : ""}`}
              onClick={() => setToolPhase("bound")}
            >
              {t("Phase 2 · Bound Brain")} ({BOUND_BRAIN_TOOLS.length})
            </button>
          </div>
        </div>

        <div className="orchestrator-table-wrap">
          <table className="orchestrator-table">
            <thead>
              <tr>
                <th>{t("Tool")}</th>
                <th>{t("Group")}</th>
                <th>{t("Required arguments")}</th>
                <th>{t("Contract role")}</th>
              </tr>
            </thead>
            <tbody>
              {activeTools.map((tool) => (
                <tr key={tool.name}>
                  <td className="font-mono text-xs font-semibold">{tool.name}</td>
                  <td>
                    <span
                      className={`state-pill ${
                        tool.category === "supervision"
                          ? "state-pill-live"
                          : tool.category === "execution"
                            ? "state-pill-real"
                            : tool.category === "discovery"
                              ? "state-pill-agent"
                              : "state-pill-sim"
                      }`}
                    >
                      {tool.category === "discovery"
                        ? t("Discovery")
                        : tool.category === "inspection"
                          ? t("Inspection")
                          : tool.category === "supervision"
                            ? t("Supervision")
                            : t("Execution")}
                    </span>
                  </td>
                  <td className="font-mono text-xs text-neutral-400">
                    {tool.requiredArgs.length > 0 ? tool.requiredArgs.join(", ") : "—"}
                  </td>
                  <td className="text-xs text-neutral-300">{t(tool.summaryKey)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>

        {toolPhase === "bound" && (
          <p className="muted text-xs">
            {t(
              "Note: `task_update` is retired for safety—always call `task_cancel` followed by a fresh `task_start` to change mission goals.",
            )}
          </p>
        )}
      </section>

      {/* 5. Six Production Orchestration Patterns */}
      <section className="space-y-3">
        <div>
          <h2 className="section-title">{t("Six Production Orchestration Patterns")}</h2>
          <p className="muted text-xs">
            {t(
              "Battle-tested practices for reliable vision-driven single-robot and multi-robot control over NERV MCP.",
            )}
          </p>
        </div>

        <div className="orchestrator-patterns-grid">
          <article className="orchestrator-pattern-card">
            <span className="state-pill state-pill-live">01</span>
            <h3>{t("35s Receipt Watchdog")}</h3>
            <p className="muted text-xs">
              {t(
                "Every `observe` call issues a single-use `receipt_id`. Refresh observations before the ~35s supervision TTL lapses during slow reasoning turns.",
              )}
            </p>
          </article>

          <article className="orchestrator-pattern-card">
            <span className="state-pill state-pill-sim">02</span>
            <h3>{t("Sliding Vision Window")}</h3>
            <p className="muted text-xs">
              {t(
                "Retain raw camera frames only for the newest 1–2 turns and compress earlier steps into text summaries to keep VLM latency predictable.",
              )}
            </p>
          </article>

          <article className="orchestrator-pattern-card">
            <span className="state-pill state-pill-agent">03</span>
            <h3>{t("Dual Isolation Policy")}</h3>
            <p className="muted text-xs">
              {t(
                "Use strict sensor-only isolation for independent robot evaluation, or cooperative peer handoffs via an external swarm board—still without ground truth.",
              )}
            </p>
          </article>

          <article className="orchestrator-pattern-card">
            <span className="state-pill state-pill-real">04</span>
            <h3>{t("Operator Pre-Flight Gate")}</h3>
            <p className="muted text-xs">
              {t(
                "MCP never auto-connects real hardware or bypasses operator approval. Verify physical clearance and grant control explicitly from the workbench.",
              )}
            </p>
          </article>

          <article className="orchestrator-pattern-card">
            <span className="state-pill state-pill-danger">05</span>
            <h3>{t("Concurrent Stop Interlock")}</h3>
            <p className="muted text-xs">
              {t(
                "On any fall, fault, Ctrl-C, or UI E-STOP, issue concurrent `task_cancel` across every managed Brain. Control leases never auto-resume after restart.",
              )}
            </p>
          </article>

          <article className="orchestrator-pattern-card">
            <span className="state-pill state-pill-neutral">06</span>
            <h3>{t("Zero Ground-Truth Leakage")}</h3>
            <p className="muted text-xs">
              {t(
                "NERV only delivers onboard cameras, LiDAR/IMU/joint telemetry, and bounded action outcomes—never hidden simulator object poses or cheat states.",
              )}
            </p>
          </article>
        </div>
      </section>

      <AgentPairModal
        open={pairOpen}
        projects={projects}
        worlds={worldInstances}
        registry={registry}
        initialMode={pairMode}
        onClose={() => setPairOpen(false)}
        onPaired={() => {
          void refreshConnections();
          onRefresh();
        }}
      />
    </div>
  );
}
