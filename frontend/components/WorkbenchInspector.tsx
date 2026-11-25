"use client";
import { useEffect, useMemo, useState } from "react";
import {
  stopSimulation,
  type BodySpec,
  type NodeInfo,
  type Registry,
  type SessionSummary,
} from "@/lib/api";
import {
  projectRequest,
  type AgentConnection,
  type ControlState,
  type Project,
  type WorldInstance,
} from "@/lib/projects";
import { getSceneState } from "@/lib/world-explore";
import {
  canAgentControlProject,
  formatSupervisionStatus,
  localizeError,
  resolveControlMode,
  type ControlMode,
} from "@/lib/workbench";
import { useI18n } from "@/lib/i18n";
import TeleopPanel from "./TeleopPanel";
import WorldControlPanel from "./WorldControlPanel";
import SceneTestPanel from "./SceneTestPanel";
import RuntimeControls from "./RuntimeControls";
import ControlSchemes from "./ControlSchemes";
import RobotActivity from "./RobotActivity";
import AgentPairModal from "./AgentPairModal";
import NavigationIcon from "./NavigationIcon";

export type InspectorTab = "control" | "env" | "agent";

export default function WorkbenchInspector({
  inactive = false,
  open,
  activeTab,
  onSelectTab,
  onClose,
  project,
  session,
  bodyNode,
  bodySpec,
  registry,
  projects,
  worldInstances,
  sharedWorld,
  control,
  pairedAgents,
  percState,
  channel,
  modeBusy,
  onChangeControlMode,
  onHandToAgent,
  onTakeOver,
  onConfigureHardware,
  onSwitchToReal,
  onSwitchToSim,
  onProjectChanged,
  onChanged,
  onAgentsChanged,
}: {
  inactive?: boolean;
  open: boolean;
  activeTab: InspectorTab;
  onSelectTab: (tab: InspectorTab) => void;
  onClose: () => void;
  project: Project;
  session: SessionSummary;
  bodyNode: NodeInfo | null;
  bodySpec: BodySpec | null;
  registry: Registry | null;
  projects: Project[];
  worldInstances: WorldInstance[];
  sharedWorld: WorldInstance | null;
  control: ControlState | null;
  pairedAgents: AgentConnection[];
  percState?: Record<string, unknown> | null;
  channel: string;
  modeBusy: boolean;
  onChangeControlMode: (mode: ControlMode, agentId?: string) => Promise<void>;
  onHandToAgent: (agentId: string) => Promise<void>;
  onTakeOver: () => Promise<void>;
  onConfigureHardware: (robotName: string) => void;
  onSwitchToReal: () => void;
  onSwitchToSim: () => void;
  onProjectChanged?: (p: Project) => void;
  onChanged: () => void;
  onAgentsChanged: () => void;
}) {
  const { t } = useI18n();
  const isReal = project.mode === "real";
  const worldInstanceId =
    sharedWorld?.world_instance_id ??
    project.active_run?.world_instance_id ??
    project.resource?.world_instance_id ??
    session.world_instance_id ??
    null;
  const worldSpec = !isReal
    ? registry?.worlds.find((w) => w.name === (sharedWorld?.world || project.world))
    : undefined;
  const isMultiRobot = Boolean(
    worldSpec?.supports_multi_robot || (sharedWorld && sharedWorld.roster.length > 1),
  );

  // Conditional SceneTestPanel availability check (only mount when scene/state.available === true)
  const [sceneAvailable, setSceneAvailable] = useState(false);
  const [sceneOpen, setSceneOpen] = useState(false);

  useEffect(() => {
    setSceneAvailable(false);
    setSceneOpen(false);
    if (isReal || !session.world) return;
    let alive = true;
    getSceneState(session.id)
      .then((st) => {
        if (alive) setSceneAvailable(Boolean(st?.available));
      })
      .catch(() => {
        if (alive) setSceneAvailable(false);
      });
    return () => {
      alive = false;
    };
  }, [session.id, isReal, session.world]);

  // Stop simulation state
  const [confirmStopSim, setConfirmStopSim] = useState(false);
  const [stopBusy, setStopBusy] = useState(false);
  const [stopError, setStopError] = useState("");

  useEffect(() => {
    setConfirmStopSim(false);
    setStopError("");
  }, [session.id]);

  // Agent tab state
  const [selectedAgentId, setSelectedAgentId] = useState("");
  const [pairModalOpen, setPairModalOpen] = useState(false);
  const [copiedCmd, setCopiedCmd] = useState(false);
  const [agentError, setAgentError] = useState("");
  const [nowMs, setNowMs] = useState(() => Date.now());

  useEffect(() => {
    const timer = setInterval(() => setNowMs(Date.now()), 1000);
    return () => clearInterval(timer);
  }, []);

  const controlAgents = useMemo(
    () => pairedAgents.filter((a) => canAgentControlProject(a, project.id)),
    [pairedAgents, project.id],
  );

  useEffect(() => {
    const preferred =
      (control?.owner_id && controlAgents.some((a) => a.id === control.owner_id)
        ? control.owner_id
        : "") ||
      controlAgents[0]?.id ||
      pairedAgents[0]?.id ||
      "";
    setSelectedAgentId((prev) =>
      prev && pairedAgents.some((a) => a.id === prev) ? prev : preferred,
    );
  }, [pairedAgents, controlAgents, control?.owner_id]);

  const activeAgent =
    pairedAgents.find((a) => a.id === selectedAgentId) ?? pairedAgents[0] ?? null;
  const controlMode = resolveControlMode(session.armed, control);
  const supervision = formatSupervisionStatus(control, nowMs, t);

  const canSwitchToReal = Boolean(!isReal && bodySpec?.buses?.real?.enabled);
  const hasCompatSimWorlds = useMemo(
    () =>
      Boolean(
        isReal &&
          registry?.matrix.some(
            (m) =>
              m.body === project.robot &&
              m.ok &&
              registry.worlds.some((w) => w.name === m.world && w.kind === "sim"),
          ),
      ),
    [isReal, registry, project.robot],
  );

  function mcpCommandFor(agent: AgentConnection): string {
    const channelFlag = channel === "preview" ? "--channel preview " : "";
    const brainId =
      project.active_run?.brain_instance_id || project.resource?.brain_instance_id || "";
    if (agent.world_grants?.length && !agent.projects.includes(project.id)) {
      return `nerv mcp ${channelFlag}--client ${agent.id}`;
    }
    if (brainId) {
      return `nerv mcp ${channelFlag}--brain ${brainId} --client ${agent.id}`;
    }
    return `nerv mcp ${channelFlag}--client ${agent.id}`;
  }

  async function copyMcpCommand(agent: AgentConnection) {
    try {
      await navigator.clipboard.writeText(mcpCommandFor(agent));
      setCopiedCmd(true);
      setTimeout(() => setCopiedCmd(false), 1800);
    } catch (e) {
      setAgentError(localizeError(e, t));
    }
  }

  async function handleStopSimulation() {
    setStopBusy(true);
    setStopError("");
    try {
      if (worldInstanceId) {
        await projectRequest(
          `world-instances/${encodeURIComponent(worldInstanceId)}/stop`,
          "POST",
          {},
        );
      } else if (bodyNode) {
        await stopSimulation(bodyNode, session.id);
      } else if (project.active_run) {
        await projectRequest(
          `projects/${encodeURIComponent(project.id)}/runs/${encodeURIComponent(project.active_run.id)}/stop`,
          "POST",
          {},
        );
      }
      setConfirmStopSim(false);
      onChanged();
    } catch (e) {
      setStopError(localizeError(e, t));
    } finally {
      setStopBusy(false);
    }
  }

  if (!open) return null;

  return (
    <aside
      className="workbench-inspector"
      aria-label={t("Workbench inspector")}
    >
      {/* 3 Focused Tabs */}
      <div className="workbench-inspector-tabs" role="tablist" aria-label={t("Inspector tabs")}>
        <button
          type="button"
          role="tab"
          aria-selected={activeTab === "control"}
          className={`workbench-tab-btn ${activeTab === "control" ? "workbench-tab-active" : ""}`}
          onClick={() => onSelectTab("control")}
        >
          {t("Control")}
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={activeTab === "env"}
          className={`workbench-tab-btn ${activeTab === "env" ? "workbench-tab-active" : ""}`}
          onClick={() => onSelectTab("env")}
        >
          {isReal ? t("Device") : t("World")}
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={activeTab === "agent"}
          className={`workbench-tab-btn ${activeTab === "agent" ? "workbench-tab-active" : ""}`}
          onClick={() => onSelectTab("agent")}
        >
          {t("Agent")}
          {controlMode === "agent" && <span className="workbench-tab-dot" aria-hidden="true" />}
        </button>
        <button
          type="button"
          className="nerv-control workbench-inspector-close"
          onClick={onClose}
          title={t("Collapse inspector")}
          aria-label={t("Collapse inspector")}
        >
          <NavigationIcon name="close" className="h-3.5 w-3.5" />
        </button>
      </div>

      {/* Tab Body */}
      <div className="workbench-inspector-body">
        {/* TAB 1: Control */}
        {activeTab === "control" && (
          <TeleopPanel
            inactive={inactive}
            session={session}
            projectMode={project.mode}
            bodyNode={bodyNode}
            control={control}
            pairedAgents={controlAgents}
            percState={percState}
            modeBusy={modeBusy}
            onChangeControlMode={(mode) => onChangeControlMode(mode, selectedAgentId || undefined)}
            onOpenAgentTab={() => onSelectTab("agent")}
            onChanged={onChanged}
          />
        )}

        {/* TAB 2: World (Sim) / Device (Real World) */}
        {activeTab === "env" && !isReal && (
          <div className="space-y-4">
            <WorldControlPanel
              session={session}
              worldInstanceId={worldInstanceId}
              isMultiRobot={isMultiRobot}
              isSingleNode={Boolean(worldSpec?.single_node)}
              onProjectChanged={onProjectChanged}
              onChanged={onChanged}
            />

            {/* Conditional Collapsible Scene Test Panel (ONLY when scene/state.available === true) */}
            {sceneAvailable && (
              <details
                className="teleop-accordion"
                open={sceneOpen}
                onToggle={(e) => setSceneOpen((e.currentTarget as HTMLDetailsElement).open)}
              >
                <summary className="teleop-accordion-summary">
                  <span>{t("Scene Test")}</span>
                  <span className="state-pill state-pill-neutral text-[10px]">
                    {t("Operator only")}
                  </span>
                </summary>
                {sceneOpen && (
                  <div className="pt-3">
                    <SceneTestPanel
                      sessionId={session.id}
                      onClose={() => setSceneOpen(false)}
                      onStateChanged={onChanged}
                    />
                  </div>
                )}
              </details>
            )}

            {/* Stop Simulation */}
            <section className="teleop-card space-y-2.5 text-xs">
              <strong className="block text-xs">{t("Simulation Lifecycle")}</strong>
              {!confirmStopSim ? (
                <button
                  type="button"
                  className="nerv-control nerv-warning action action-sm w-full"
                  disabled={stopBusy}
                  onClick={() => setConfirmStopSim(true)}
                >
                  {stopBusy ? t("Stopping simulation…") : t("Stop Simulation")}
                </button>
              ) : (
                <div
                  role="group"
                  aria-label={t("Confirm stop simulation")}
                  className="state-banner state-banner-warn space-y-2.5"
                >
                  <p className="text-[11px] leading-relaxed">
                    {isMultiRobot
                      ? t(
                          "Stop this shared simulation world and disconnect all robots in it? Project history is kept.",
                        )
                      : t(
                          "Stop this simulation instance? Project history and layout are kept.",
                        )}
                  </p>
                  <div className="flex gap-2">
                    <button
                      type="button"
                      className="nerv-control nerv-danger action action-xs flex-1"
                      disabled={stopBusy}
                      onClick={() => void handleStopSimulation()}
                    >
                      {stopBusy ? t("Stopping…") : t("Confirm Stop")}
                    </button>
                    <button
                      type="button"
                      className="nerv-control action action-xs"
                      disabled={stopBusy}
                      onClick={() => setConfirmStopSim(false)}
                    >
                      {t("Cancel")}
                    </button>
                  </div>
                </div>
              )}
              {stopError && (
                <p role="alert" className="error-text text-xs">
                  {stopError}
                </p>
              )}
            </section>

            {/* Switch to Real World ↗ */}
            {canSwitchToReal && (
              <button
                type="button"
                className="nerv-control action action-sm w-full justify-between"
                onClick={onSwitchToReal}
              >
                <span>{t("Switch to Real World")}</span>
                <span aria-hidden="true">↗</span>
              </button>
            )}
          </div>
        )}

        {activeTab === "env" && isReal && (
          <div className="space-y-4">
            <RuntimeControls
              session={session}
              online={!!bodyNode?.online}
              onChanged={onChanged}
            />

            <div className="flex flex-col gap-2">
              <button
                type="button"
                className="nerv-control action action-sm w-full justify-between"
                onClick={() => onConfigureHardware(project.robot)}
              >
                <span>{t("Hardware Settings")}</span>
                <span aria-hidden="true">→</span>
              </button>

              {hasCompatSimWorlds && (
                <button
                  type="button"
                  className="nerv-control action action-sm w-full justify-between"
                  onClick={onSwitchToSim}
                >
                  <span>{t("Open in Simulation")}</span>
                  <span aria-hidden="true">↗</span>
                </button>
              )}
            </div>
          </div>
        )}

        {/* TAB 3: Agent */}
        {activeTab === "agent" && (
          <div className="space-y-4">
            <section className="teleop-card space-y-3 text-xs" aria-label={t("External agent control")}>
              <div className="flex items-center justify-between gap-2">
                <strong className="text-xs">{t("External Agent")}</strong>
                <span
                  className={`state-pill text-[10px] ${
                    supervision.tone === "live"
                      ? "state-pill-live"
                      : supervision.tone === "warn"
                        ? "state-pill-warn"
                        : "state-pill-neutral"
                  }`}
                >
                  {supervision.tone === "live" && (
                    <span className="live-dot-emerald" aria-hidden="true" />
                  )}
                  {supervision.label}
                </span>
              </div>

              {pairedAgents.length === 0 ? (
                <div className="space-y-2.5">
                  <p className="muted text-[11px]">
                    {t(
                      "Pair Claude Code, Codex, nerv-harness, or another MCP client to observe and control this robot.",
                    )}
                  </p>
                  <button
                    type="button"
                    className="nerv-control nerv-primary action action-sm w-full"
                    onClick={() => setPairModalOpen(true)}
                  >
                    + {t("Connect Agent")}
                  </button>
                </div>
              ) : (
                <div className="space-y-3">
                  {pairedAgents.length > 1 ? (
                    <label className="form-label !gap-1 !text-[11px]">
                      {t("Paired agent")}
                      <select
                        className="nerv-input !min-h-0 !py-1.5 text-xs"
                        value={selectedAgentId}
                        onChange={(e) => setSelectedAgentId(e.target.value)}
                      >
                        {pairedAgents.map((a) => (
                          <option key={a.id} value={a.id}>
                            {a.name} ({a.permissions.join(", ")})
                          </option>
                        ))}
                      </select>
                    </label>
                  ) : (
                    activeAgent && (
                      <div className="flex items-center justify-between gap-2 rounded-lg border border-neutral-800 bg-neutral-950/50 px-2.5 py-2">
                        <div className="min-w-0">
                          <div className="font-semibold truncate">{activeAgent.name}</div>
                          <div className="font-mono text-[10px] text-neutral-400 truncate">
                            {activeAgent.id}
                          </div>
                        </div>
                        <span
                          className={`state-pill text-[10px] ${
                            controlMode === "agent" ? "state-pill-agent" : "state-pill-neutral"
                          }`}
                        >
                          {controlMode === "agent" ? t("In control") : t("Standby")}
                        </span>
                      </div>
                    )
                  )}

                  {activeAgent && (
                    <div className="flex flex-col gap-2">
                      {controlMode === "agent" ? (
                        <button
                          type="button"
                          className="nerv-control nerv-warning action action-sm w-full"
                          disabled={modeBusy}
                          onClick={async () => {
                            setAgentError("");
                            try {
                              await onTakeOver();
                            } catch (e) {
                              setAgentError(localizeError(e, t));
                            }
                          }}
                        >
                          {t("Take Over")}
                        </button>
                      ) : (
                        <button
                          type="button"
                          className="nerv-control nerv-primary action action-sm w-full"
                          disabled={
                            modeBusy || !canAgentControlProject(activeAgent, project.id)
                          }
                          title={
                            !activeAgent.permissions.includes("control")
                              ? t("This agent has observe-only permission")
                              : !activeAgent.projects.includes(project.id)
                                ? t("This agent is paired to the shared world only. Pair it directly to this project to transfer control.")
                                : undefined
                          }
                          onClick={async () => {
                            setAgentError("");
                            try {
                              await onHandToAgent(activeAgent.id);
                            } catch (e) {
                              setAgentError(localizeError(e, t));
                            }
                          }}
                        >
                          {t("Hand Control to {name}", { name: activeAgent.name })}
                        </button>
                      )}

                      <div className="flex gap-2">
                        <button
                          type="button"
                          className="nerv-control action action-xs flex-1"
                          onClick={() => void copyMcpCommand(activeAgent)}
                        >
                          {copiedCmd ? t("Copied!") : t("Copy MCP Command")}
                        </button>
                        <button
                          type="button"
                          className="nerv-control action action-xs"
                          onClick={() => setPairModalOpen(true)}
                        >
                          + {t("Pair")}
                        </button>
                      </div>
                    </div>
                  )}

                  {agentError && (
                    <p role="alert" className="error-text text-xs">
                      {agentError}
                    </p>
                  )}
                </div>
              )}
            </section>

            {/* Collapsible Action Guardrails */}
            <details className="teleop-accordion">
              <summary className="teleop-accordion-summary">
                <span>{t("Action Guardrails")}</span>
                <span className="truncate max-w-[140px] text-[10px] text-neutral-400">
                  {session.control_scheme || t("Default")}
                </span>
              </summary>
              <div className="pt-2">
                <ControlSchemes
                  session={session}
                  bodyNode={bodyNode}
                  compact
                  onChanged={onChanged}
                  onSetup={() => onConfigureHardware(project.robot)}
                />
              </div>
            </details>

            {/* Docked Activity Timeline (0% video occlusion!) */}
            <RobotActivity session={session} />
          </div>
        )}
      </div>

      {/* Pre-targeted Agent Pairing Modal */}
      <AgentPairModal
        open={pairModalOpen}
        projects={projects}
        worlds={worldInstances}
        registry={registry}
        initialMode="attach"
        presetProjectId={project.id}
        onClose={() => setPairModalOpen(false)}
        onPaired={() => {
          onAgentsChanged();
          onChanged();
        }}
      />
    </aside>
  );
}
