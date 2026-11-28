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
import HarnessPage from "./HarnessPage";

type CodeTab = "cli" | "json" | "harness" | "python";

export default function OrchestratorPage({
  registry,
  projects,
  worldInstances,
  sessions,
  hostMode,
  section = "mcp",
  onNavigate,
  onRefresh,
}: {
  registry: Registry | null;
  projects: Project[];
  worldInstances: WorldInstance[];
  sessions: SessionSummary[];
  hostMode: "dev" | "release";
  section?: "mcp" | "harness";
  onNavigate: (route: string) => void;
  onRefresh: () => void;
}) {
  const { t } = useI18n();
  const [connections, setConnections] = useState<AgentConnection[]>([]);
  const [loadError, setLoadError] = useState("");
  const [pattern, setPattern] = useState<OrchestratorMode>("attach");
  const [codeTab, setCodeTab] = useState<CodeTab>("cli");
  const [toolPhase, setToolPhase] = useState<"discovery" | "bound">("discovery");
  const [copied, setCopied] = useState(false);
  const [copiedConnId, setCopiedConnId] = useState("");
  const [connBusy, setConnBusy] = useState(false);
  const [bindings, setBindings] = useState<Record<string, string>>({});
  const [pairOpen, setPairOpen] = useState(false);
  const [pairMode, setPairMode] = useState<"attach" | "world">("attach");

  const homeFlag = hostMode === "dev" ? " --home ~/.nerv/dev/home" : "";

  function brainIdFor(item: AgentConnection, pid: string): string {
    if (bindings[`${item.id}:${pid}`]) return bindings[`${item.id}:${pid}`];
    if (bindings[pid]) return bindings[pid];
    const proj = projects.find((p) => p.id === pid);
    if (
      proj?.resource?.brain_instance_id &&
      (!proj.resource.client_id || proj.resource.client_id === item.id)
    ) {
      return proj.resource.brain_instance_id;
    }
    if (
      proj?.active_run?.brain_instance_id &&
      (!proj.active_run.client_id || proj.active_run.client_id === item.id)
    ) {
      return proj.active_run.brain_instance_id;
    }
    return "";
  }

  function mcpCommandFor(item: AgentConnection): string {
    if (item.world_grants?.length) {
      return `nerv mcp --client ${item.id}${homeFlag}`;
    }
    const firstPid = item.projects[0];
    const knownBrain = firstPid ? brainIdFor(item, firstPid) : "";
    if (knownBrain) {
      return `nerv mcp --brain ${knownBrain} --client ${item.id}${homeFlag}`;
    }
    return `nerv mcp --client ${item.id}${homeFlag}`;
  }

  async function copyConnCommand(id: string, cmd: string) {
    try {
      await navigator.clipboard.writeText(cmd);
      setCopiedConnId(id);
      setTimeout(() => setCopiedConnId(""), 1800);
    } catch (e) {
      setLoadError((e as Error).message);
    }
  }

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

  function selectPattern(next: OrchestratorMode) {
    setPattern(next);
    setCopied(false);
    if (next === "sdk") setCodeTab("python");
    else setCodeTab("cli");
  }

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

  const activeSnippet = useMemo(() => {
    if (pattern === "sdk") return snippets.pythonSdk;
    if (pattern === "attach") {
      return codeTab === "json" ? snippets.attachMcpJson : snippets.attachCli;
    }
    if (codeTab === "json") return snippets.swarmMcpJson;
    if (codeTab === "harness") return snippets.swarmHarnessCli;
    return snippets.swarmCli;
  }, [pattern, codeTab, snippets]);

  const isLivePopulated = pattern === "swarm" ? ctx.liveSwarm : ctx.liveAttach;

  async function copyActive() {
    try {
      await navigator.clipboard.writeText(activeSnippet);
      setCopied(true);
      setTimeout(() => setCopied(false), 1800);
    } catch (e) {
      setLoadError((e as Error).message);
    }
  }

  const activeTools = toolPhase === "discovery" ? DISCOVERY_TOOLS : BOUND_BRAIN_TOOLS;

  return (
    <div className="console-page space-y-10">
      {/* Header with unified MCP Orchestration | nerv-harness Swarm switcher */}
      <header className="console-page-header">
        <div className="space-y-1 max-w-2xl">
          <h1>{t("Orchestrator")}</h1>
          <p className="muted">
            {t(
              "Connect external AI models or multi-robot swarm orchestrators to NERV over standard local stdio MCP.",
            )}
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2.5">
          <div className="orch-segment-group" role="tablist" aria-label={t("Orchestrator sections")}>
            <button
              type="button"
              role="tab"
              aria-selected={section === "mcp"}
              className={`orch-segment ${section === "mcp" ? "orch-segment-active" : ""}`}
              onClick={() => onNavigate("orchestrator")}
            >
              {t("MCP Orchestration")}
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={section === "harness"}
              className={`orch-segment ${section === "harness" ? "orch-segment-active" : ""}`}
              onClick={() => onNavigate("orchestrator/harness")}
            >
              {t("nerv-harness Swarm")}
            </button>
          </div>
          {section === "mcp" && (
            <>
              <button
                type="button"
                className="nerv-control action action-sm"
                onClick={() => {
                  setPairMode("world");
                  setPairOpen(true);
                }}
              >
                {t("Grant Dynamic World")}
              </button>
              <button
                type="button"
                className="nerv-control nerv-primary action action-sm"
                onClick={() => {
                  setPairMode("attach");
                  setPairOpen(true);
                }}
              >
                {t("Quick Pair Agent")}
              </button>
            </>
          )}
        </div>
      </header>

      {section === "harness" ? (
        <HarnessPage
          embedded
          registry={registry}
          projects={projects}
          worldInstances={worldInstances}
          hostMode={hostMode}
          onNavigate={onNavigate}
          onRefresh={onRefresh}
        />
      ) : (
        <>

      {loadError && (
        <p role="alert" className="error-text text-sm">
          {loadError}
        </p>
      )}

      {/* Slim 44px Live Status Bar */}
      <section aria-label={t("Live orchestration readiness")} className="orch-status-bar">
        <button
          type="button"
          className="orch-status-item"
          onClick={() => onNavigate("settings/guardrails")}
        >
          <span className="status-dot status-dot-live" aria-hidden="true" />
          <span className="orch-status-label">{t("Host MCP Bridge")}</span>
          <strong className="font-mono text-xs">
            {hostMode === "dev" ? "nerv mcp · dev" : "nerv mcp"}
          </strong>
        </button>

        <button
          type="button"
          className="orch-status-item"
          onClick={() =>
            document.getElementById("paired-connections")?.scrollIntoView({ behavior: "smooth" })
          }
        >
          <span className="orch-status-label">{t("Paired agents")}</span>
          <strong className="tabular-nums">{activeConnections.length}</strong>
          <span className="text-xs text-neutral-400">
            ({modeACount} A · {modeBCount} B)
          </span>
        </button>

        <button
          type="button"
          className="orch-status-item"
          onClick={() => onNavigate("worlds")}
        >
          <span className="orch-status-label">{t("Shared worlds")}</span>
          <strong className="tabular-nums">{worldInstances.length}</strong>
          <span className="text-xs text-neutral-400">
            ({liveWorlds.length} {t("Live")})
          </span>
        </button>

        <button
          type="button"
          className="orch-status-item"
          onClick={() => onNavigate("projects")}
        >
          <span className="orch-status-label">{t("Projects & runs")}</span>
          <strong className="tabular-nums">{userProjects.length}</strong>
          <span className="text-xs text-neutral-400">
            ({liveSessions.length} {t("Active")})
          </span>
        </button>
      </section>

      {/* Primary Split Workbench: Guide (Left 44%) × Unified Dark Code Terminal (Right 56%) */}
      <section className="orch-split">
        <div className="orch-guide-col space-y-5">
          <div className="orch-segment-group" role="tablist" aria-label={t("Orchestration pattern")}>
            <button
              type="button"
              role="tab"
              aria-selected={pattern === "attach"}
              className={`orch-segment ${pattern === "attach" ? "orch-segment-active" : ""}`}
              onClick={() => selectPattern("attach")}
            >
              {t("Mode A · Single Robot")}
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={pattern === "swarm"}
              className={`orch-segment ${pattern === "swarm" ? "orch-segment-active" : ""}`}
              onClick={() => selectPattern("swarm")}
            >
              {t("Mode B · Shared Swarm")}
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={pattern === "sdk"}
              className={`orch-segment ${pattern === "sdk" ? "orch-segment-active" : ""}`}
              onClick={() => selectPattern("sdk")}
            >
              {t("Python SDK")}
            </button>
          </div>

          {pattern === "attach" && (
            <div className="space-y-4">
              <div className="space-y-1.5">
                <h2 className="text-base font-semibold">
                  {t("Attach an external agent to one robot project")}
                </h2>
                <p className="muted text-[13px]">
                  {t(
                    "Ideal for Claude Code, Codex, Cursor, or any desktop MCP host driving a single simulated or physical robot under operator supervision.",
                  )}
                </p>
              </div>
              <ol className="orch-steps">
                <li>
                  <span className="orch-step-num">1</span>
                  <span>
                    {t("Pair a Mode A agent and open the project workbench so the robot is live.")}
                  </span>
                </li>
                <li>
                  <span className="orch-step-num">2</span>
                  <span>
                    {t("Call capabilities, then observe to fetch camera frames and a receipt_id.")}
                  </span>
                </li>
                <li>
                  <span className="orch-step-num">3</span>
                  <span>
                    {t("Call acknowledge, control_acquire, task_start, and bounded action steps.")}
                  </span>
                </li>
              </ol>
              {!ctx.liveAttach && (
                <button
                  type="button"
                  className="orch-inline-link"
                  onClick={() => {
                    setPairMode("attach");
                    setPairOpen(true);
                  }}
                >
                  {t("Pair a Mode A agent to auto-fill your real IDs")} →
                </button>
              )}
            </div>
          )}

          {pattern === "swarm" && (
            <div className="space-y-4">
              <div className="space-y-1.5">
                <h2 className="text-base font-semibold">
                  {t("Dynamic multi-robot allocation inside one shared physics world")}
                </h2>
                <p className="muted text-[13px]">
                  {t(
                    "Launch without --brain to enter Phase 1 discovery. Allocate multiple robots into collision-free slots, attach one MCP session per Brain, and coordinate on one physics clock.",
                  )}
                </p>
              </div>
              <ol className="orch-steps">
                <li>
                  <span className="orch-step-num">1</span>
                  <span>
                    {t("Start an empty shared simulation world in Worlds and grant a robot quota.")}
                  </span>
                </li>
                <li>
                  <span className="orch-step-num">2</span>
                  <span>
                    {t(
                      "Call platform_describe, robot_allocate, and operation_get to spawn robots.",
                    )}
                  </span>
                </li>
                <li>
                  <span className="orch-step-num">3</span>
                  <span>
                    {t("Call brain_attach per robot to receive bound Phase 2 control tools.")}
                  </span>
                </li>
              </ol>
              <div className="orch-companion-note">
                <div className="flex items-center justify-between gap-2">
                  <strong className="text-xs">{t("Reference multi-agent host: nerv-harness")}</strong>
                  <button
                    type="button"
                    className="orch-inline-link text-xs"
                    onClick={() => onNavigate("orchestrator/harness")}
                  >
                    {t("Open Harness")} →
                  </button>
                </div>
                <p className="text-xs text-neutral-400 leading-relaxed mt-1">
                  {t(
                    "nerv-harness lives in its own repository (nerv-harness CLI) and connects strictly through standard nerv mcp—adding a shared swarm board, 35s receipt watchdog, dual isolation modes, and a read-only monitor.",
                  )}
                </p>
              </div>
              {!ctx.liveSwarm && (
                <button
                  type="button"
                  className="orch-inline-link"
                  onClick={() => {
                    setPairMode("world");
                    setPairOpen(true);
                  }}
                >
                  {t("Grant a shared world to auto-fill your real IDs")} →
                </button>
              )}
            </div>
          )}

          {pattern === "sdk" && (
            <div className="space-y-4">
              <div className="space-y-1.5">
                <h2 className="text-base font-semibold">
                  {t("Build your own orchestrator with the official Python MCP SDK")}
                </h2>
                <p className="muted text-[13px]">
                  {t(
                    "Spawn nerv mcp over stdio from any Python or TypeScript process to drive custom VLM planners, RL supervisors, or reproducible evaluation harnesses.",
                  )}
                </p>
              </div>
              <ol className="orch-steps">
                <li>
                  <span className="orch-step-num">1</span>
                  <span>
                    {t("Launch nerv mcp via stdio_client; bearer credentials stay inside ~/.nerv.")}
                  </span>
                </li>
                <li>
                  <span className="orch-step-num">2</span>
                  <span>
                    {t("Attach a unique request_id to every mutating call for safe retries.")}
                  </span>
                </li>
                <li>
                  <span className="orch-step-num">3</span>
                  <span>
                    {t("Refresh observe & acknowledge within ~35s and cancel cleanly on Ctrl-C.")}
                  </span>
                </li>
              </ol>
            </div>
          )}
        </div>

        {/* Unified Dark Code Panel */}
        <div className="orch-terminal">
          <div className="orch-terminal-bar">
            <div className="orch-terminal-tabs" role="tablist">
              {pattern === "attach" && (
                <>
                  <button
                    type="button"
                    role="tab"
                    aria-selected={codeTab === "cli"}
                    className={`orch-code-tab ${codeTab === "cli" ? "orch-code-tab-active" : ""}`}
                    onClick={() => {
                      setCodeTab("cli");
                      setCopied(false);
                    }}
                  >
                    CLI
                  </button>
                  <button
                    type="button"
                    role="tab"
                    aria-selected={codeTab === "json"}
                    className={`orch-code-tab ${codeTab === "json" ? "orch-code-tab-active" : ""}`}
                    onClick={() => {
                      setCodeTab("json");
                      setCopied(false);
                    }}
                  >
                    .mcp.json
                  </button>
                </>
              )}
              {pattern === "swarm" && (
                <>
                  <button
                    type="button"
                    role="tab"
                    aria-selected={codeTab === "cli"}
                    className={`orch-code-tab ${codeTab === "cli" ? "orch-code-tab-active" : ""}`}
                    onClick={() => {
                      setCodeTab("cli");
                      setCopied(false);
                    }}
                  >
                    MCP CLI
                  </button>
                  <button
                    type="button"
                    role="tab"
                    aria-selected={codeTab === "json"}
                    className={`orch-code-tab ${codeTab === "json" ? "orch-code-tab-active" : ""}`}
                    onClick={() => {
                      setCodeTab("json");
                      setCopied(false);
                    }}
                  >
                    .mcp.json
                  </button>
                  <button
                    type="button"
                    role="tab"
                    aria-selected={codeTab === "harness"}
                    className={`orch-code-tab ${codeTab === "harness" ? "orch-code-tab-active" : ""}`}
                    onClick={() => {
                      setCodeTab("harness");
                      setCopied(false);
                    }}
                  >
                    nerv-harness
                  </button>
                </>
              )}
              {pattern === "sdk" && (
                <span className="orch-code-tab orch-code-tab-active">orchestrator.py</span>
              )}
            </div>
            <div className="flex items-center gap-3">
              <span className="orch-terminal-source">
                <span
                  className={`status-dot ${isLivePopulated ? "status-dot-live" : "status-dot-neutral"}`}
                  aria-hidden="true"
                />
                {isLivePopulated ? t("Live IDs") : t("Example IDs")}
              </span>
              <button type="button" className="orch-copy-btn" onClick={copyActive}>
                {copied ? t("Copied!") : t("Copy")}
              </button>
            </div>
          </div>
          <pre className="orch-terminal-body">
            <code>{activeSnippet}</code>
          </pre>
        </div>
      </section>

      {/* Compact Horizontal 3-Layer Architecture Flow */}
      <section className="space-y-3">
        <h2 className="inspector-label">{t("Architecture boundaries")}</h2>
        <div className="orch-arch-row">
          <div className="orch-arch-node">
            <span className="orch-arch-kicker">{t("External Orchestrator")}</span>
            <p className="text-xs text-neutral-400">
              {t(
                "Claude Code, Codex, Python SDK, or nerv-harness — owns planning, VLM reasoning, and swarm coordination.",
              )}
            </p>
          </div>
          <div className="orch-arch-arrow" aria-hidden="true">
            <span>stdio MCP</span>
            <span>→</span>
          </div>
          <div className="orch-arch-node">
            <span className="orch-arch-kicker">{t("NERV Brain Core")}</span>
            <p className="text-xs text-neutral-400">
              {t(
                "Persistent Brain identity, 35s observation receipts, capability guardrails, and instant E-STOP.",
              )}
            </p>
          </div>
          <div className="orch-arch-arrow" aria-hidden="true">
            <span>{t("Runtimes")}</span>
            <span>→</span>
          </div>
          <div className="orch-arch-node">
            <span className="orch-arch-kicker">
              {t("{robots} Robots · {worlds} Maps", {
                robots: registry?.bodies.length ?? 6,
                worlds: registry?.worlds.length ?? 5,
              })}
            </span>
            <p className="text-xs text-neutral-400">
              {t(
                "Modular sim-mujoco, driver-ros2, and driver-lerobot runtimes over World Packs v2 and physical hardware.",
              )}
            </p>
          </div>
        </div>
      </section>

      {/* Clean 2-Phase MCP Tool Reference */}
      <section className="space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-3 border-b border-neutral-800 pb-2.5">
          <h2 className="section-title">{t("2-Phase MCP Tool Contract")}</h2>
          <div className="flex items-center gap-4" role="tablist" aria-label={t("MCP tool phase")}>
            <button
              type="button"
              role="tab"
              aria-selected={toolPhase === "discovery"}
              className={`orch-text-tab ${toolPhase === "discovery" ? "orch-text-tab-active" : ""}`}
              onClick={() => setToolPhase("discovery")}
            >
              {t("Phase 1 · Discovery")} ({DISCOVERY_TOOLS.length})
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={toolPhase === "bound"}
              className={`orch-text-tab ${toolPhase === "bound" ? "orch-text-tab-active" : ""}`}
              onClick={() => setToolPhase("bound")}
            >
              {t("Phase 2 · Bound Brain")} ({BOUND_BRAIN_TOOLS.length})
            </button>
          </div>
        </div>

        <div className="orch-table-wrap">
          <table className="orch-table">
            <thead>
              <tr>
                <th>{t("Tool")}</th>
                <th>{t("Required arguments")}</th>
                <th>{t("Contract role")}</th>
              </tr>
            </thead>
            <tbody>
              {activeTools.map((tool) => (
                <tr key={tool.name}>
                  <td className="font-mono text-xs font-medium">{tool.name}</td>
                  <td className="font-mono text-xs text-neutral-400">
                    {tool.requiredArgs.length > 0 ? tool.requiredArgs.join(", ") : "—"}
                  </td>
                  <td className="text-[12.5px] text-neutral-300">{t(tool.summaryKey)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>

        {toolPhase === "bound" && (
          <p className="muted text-xs">
            {t(
              "Note: task_update is retired for safety—always call task_cancel followed by a fresh task_start to change mission goals.",
            )}
          </p>
        )}
      </section>

      {/* Six Engineering Principles — Clean Typographic 2x3 Hairline Grid */}
      <section className="space-y-3">
        <h2 className="section-title">{t("Production orchestration guidelines")}</h2>
        <div className="orch-rules-grid">
          <div className="orch-rule-cell">
            <h3>{t("35s Receipt Watchdog")}</h3>
            <p>
              {t(
                "Every observe call issues a single-use receipt_id. Refresh observations before the ~35s supervision TTL lapses during slow reasoning turns.",
              )}
            </p>
          </div>
          <div className="orch-rule-cell">
            <h3>{t("Sliding Vision Window")}</h3>
            <p>
              {t(
                "Retain raw camera frames only for the newest 1–2 turns and compress earlier steps into text summaries to keep VLM latency predictable.",
              )}
            </p>
          </div>
          <div className="orch-rule-cell">
            <h3>{t("Dual Isolation Policy")}</h3>
            <p>
              {t(
                "Use strict sensor-only isolation for independent robot evaluation, or cooperative peer handoffs via an external swarm board—still without ground truth.",
              )}
            </p>
          </div>
          <div className="orch-rule-cell">
            <h3>{t("Operator Pre-Flight Gate")}</h3>
            <p>
              {t(
                "MCP never auto-connects real hardware or bypasses operator approval. Verify physical clearance and grant control explicitly from the workbench.",
              )}
            </p>
          </div>
          <div className="orch-rule-cell">
            <h3>{t("Concurrent Stop Interlock")}</h3>
            <p>
              {t(
                "On any fall, fault, Ctrl-C, or UI E-STOP, issue concurrent task_cancel across every managed Brain. Control leases never auto-resume after restart.",
              )}
            </p>
          </div>
          <div className="orch-rule-cell">
            <h3>{t("Zero Ground-Truth Leakage")}</h3>
            <p>
              {t(
                "NERV only delivers onboard cameras, LiDAR/IMU/joint telemetry, and bounded action outcomes—never hidden simulator object poses or cheat states.",
              )}
            </p>
          </div>
        </div>
      </section>

      {/* Paired Local MCP Credentials & Revocation (consolidated from Agents tab) */}
      <section id="paired-connections" className="space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div>
            <h2 className="section-title">
              {t("Paired MCP connections")} ({activeConnections.length})
            </h2>
            <p className="muted text-xs mt-0.5">
              {t(
                "Inspect issued local client credentials, copy ready-to-run nerv mcp commands, allocate Brain IDs, or revoke external agent access immediately.",
              )}
            </p>
          </div>
        </div>

        {connections.length === 0 ? (
          <div className="world-specs-card flex flex-wrap items-center justify-between gap-4">
            <div className="space-y-1">
              <strong className="text-sm">{t("No external agents paired yet")}</strong>
              <p className="muted text-xs">
                {t(
                  "Use Quick Pair Agent or Grant Dynamic World above to issue a local credential and auto-fill the snippets.",
                )}
              </p>
            </div>
            <button
              type="button"
              className="nerv-control nerv-primary action action-sm"
              onClick={() => {
                setPairMode("attach");
                setPairOpen(true);
              }}
            >
              {t("Quick Pair Agent")}
            </button>
          </div>
        ) : (
          <div className="space-y-3">
            {connections.map((item) => {
              const cmd = mcpCommandFor(item);
              return (
                <article key={item.id} className="world-instance-card space-y-3">
                  <div className="flex flex-wrap items-start justify-between gap-3">
                    <div className="space-y-1">
                      <div className="flex flex-wrap items-center gap-2">
                        <span
                          className={`status-dot ${item.revoked ? "status-dot-neutral" : "status-dot-live"}`}
                          aria-hidden="true"
                        />
                        <h3 className="text-sm font-semibold">{item.name}</h3>
                        <span
                          className={`state-pill ${item.revoked ? "state-pill-danger" : "state-pill-live"}`}
                        >
                          {t(item.revoked ? "Revoked" : "Paired")}
                        </span>
                        {item.permissions.map((perm) => (
                          <span key={perm} className="spec-chip">
                            {t(perm)}
                          </span>
                        ))}
                        {item.world_grants && item.world_grants.length > 0 && (
                          <span className="spec-chip">
                            {t("Dynamic world grant")} ({item.world_grants.length})
                          </span>
                        )}
                      </div>
                      <p className="font-mono text-xs text-neutral-400">
                        {t("Client ID")}: {item.id}
                      </p>
                    </div>
                    <div className="flex flex-wrap gap-2">
                      <button
                        type="button"
                        className="nerv-control action action-xs"
                        onClick={() => copyConnCommand(item.id, cmd)}
                      >
                        {copiedConnId === item.id ? t("Copied!") : t("Copy MCP command")}
                      </button>
                      <button
                        type="button"
                        disabled={item.revoked || connBusy}
                        className="nerv-control nerv-danger-quiet action action-xs"
                        onClick={async () => {
                          setConnBusy(true);
                          setLoadError("");
                          try {
                            await projectRequest(
                              `agent-connections/${encodeURIComponent(item.id)}/revoke`,
                              "POST",
                              {},
                            );
                            await refreshConnections();
                          } catch (e) {
                            setLoadError((e as Error).message);
                          } finally {
                            setConnBusy(false);
                          }
                        }}
                      >
                        {t("Revoke")}
                      </button>
                    </div>
                  </div>

                  <pre className="project-code font-mono text-xs">{cmd}</pre>

                  {item.projects.length > 0 && (
                    <div className="flex flex-wrap items-center gap-2 pt-1">
                      {item.projects.map((pid) => (
                        <div key={pid} className="flex flex-wrap items-center gap-2">
                          <button
                            type="button"
                            className="nerv-control action action-xs"
                            disabled={connBusy || item.revoked}
                            onClick={async () => {
                              setConnBusy(true);
                              setLoadError("");
                              try {
                                const res = await projectRequest(
                                  `projects/${encodeURIComponent(pid)}/brain`,
                                  "POST",
                                  { client_id: item.id },
                                );
                                setBindings((old) => ({
                                  ...old,
                                  [`${item.id}:${pid}`]: res.brain_instance_id,
                                  [pid]: res.brain_instance_id,
                                }));
                              } catch (e) {
                                setLoadError((e as Error).message);
                              } finally {
                                setConnBusy(false);
                              }
                            }}
                          >
                            {t("Allocate Brain")} ·{" "}
                            {projects.find((p) => p.id === pid)?.name || pid}
                          </button>
                          {brainIdFor(item, pid) && (
                            <code className="spec-chip spec-chip-mono">
                              {brainIdFor(item, pid)}
                            </code>
                          )}
                        </div>
                      ))}
                    </div>
                  )}

                  {item.world_grants && item.world_grants.length > 0 && (
                    <div className="flex flex-wrap gap-2 text-xs text-neutral-400">
                      {item.world_grants.map((g, idx) => (
                        <span key={`${g.world_instance_id}-${idx}`} className="spec-chip spec-chip-mono">
                          {t("World")}: {g.world_instance_id} · max {g.max_instances ?? 1}
                        </span>
                      ))}
                    </div>
                  )}
                </article>
              );
            })}
          </div>
        )}
      </section>

      <AgentPairModal
        open={pairOpen}
        projects={projects}
        worlds={worldInstances}
        registry={registry}
        initialMode={pairMode}
        onClose={() => setPairOpen(false)}
        onPaired={(paired) => {
          if (paired?.brain_instance_id && paired.project_id) {
            setBindings((old) => ({
              ...old,
              [`${paired.connection.id}:${paired.project_id}`]: paired.brain_instance_id!,
              [paired.project_id!]: paired.brain_instance_id!,
            }));
          }
          void refreshConnections();
          onRefresh();
        }}
      />
        </>
      )}
    </div>
  );
}
