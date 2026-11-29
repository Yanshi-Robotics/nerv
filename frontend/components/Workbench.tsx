"use client";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  POLL_NODES_MS,
  SO101_ACT_RUNTIME,
  apiErrorCode,
  armSession,
  estopSession,
  getPerception,
  localizedField,
  releaseSession,
  robotTaskOperation,
  setupDevice,
  userApi,
  type NodeInfo,
  type Perception,
  type Registry,
  type RobotDisplay,
  type SessionSummary,
} from "@/lib/api";
import {
  addRobotToWorld,
  getProject,
  getRobotDevice,
  getWorldSpawns,
  isUserProject,
  launchProject,
  projectDate,
  projectRequest,
  startProject,
  type AgentConnection,
  type ControlState,
  type Project,
  type ProjectDetail,
  type RobotDeviceRecord,
  type SpawnPreset,
  type WorldInstance,
} from "@/lib/projects";
import {
  canAgentControlProject,
  extractConflictWorldId,
  filterLaunchBlockingIssues,
  localizeError,
  type ControlMode,
} from "@/lib/workbench";
import { useI18n } from "@/lib/i18n";
import SensingArea from "./SensingArea";
import TelemetryHudStrip from "./TelemetryHudStrip";
import WorkbenchInspector, { type InspectorTab } from "./WorkbenchInspector";
import ResourceObservation from "./ResourceObservation";
import NavigationIcon from "./NavigationIcon";

export default function Workbench({
  inactive = false,
  project,
  session,
  nodes,
  registry,
  projects,
  worldInstances,
  refresh,
  onConsole,
  onNavigate,
  onConfigureHardware,
  onSwitchModeProject,
  onProjectChanged,
}: {
  inactive?: boolean;
  project: Project;
  session: SessionSummary | null;
  nodes: NodeInfo[];
  registry: Registry | null;
  projects: Project[];
  worldInstances: WorldInstance[];
  refresh: () => void;
  onConsole: () => void;
  onNavigate: (route: string) => void;
  onConfigureHardware: (robotName: string) => void;
  onSwitchModeProject: (targetMode: "sim" | "real", robotName: string) => void;
  onProjectChanged: (p: Project) => void;
}) {
  const { t, lang } = useI18n();
  const isReal = project.mode === "real";

  const bodySpec = useMemo(
    () => registry?.bodies.find((b) => b.name === project.robot) ?? null,
    [registry, project.robot],
  );
  const worldSpec = useMemo(
    () =>
      isReal
        ? registry?.worlds.find((w) => w.kind === "real") ?? null
        : registry?.worlds.find((w) => w.name === project.world) ?? null,
    [registry, isReal, project.world],
  );

  // Resolve active WorldInstance from live list or polled record
  const boundWorldId =
    project.active_run?.world_instance_id ||
    project.resource?.world_instance_id ||
    session?.world_instance_id ||
    null;

  const [fetchedWorld, setFetchedWorld] = useState<WorldInstance | null>(null);
  const sharedWorld = useMemo(() => {
    if (!boundWorldId) return null;
    return (
      worldInstances.find((w) => w.world_instance_id === boundWorldId) ??
      (fetchedWorld?.world_instance_id === boundWorldId ? fetchedWorld : null)
    );
  }, [boundWorldId, worldInstances, fetchedWorld]);

  useEffect(() => {
    if (!boundWorldId) {
      setFetchedWorld(null);
      return;
    }
    let alive = true;
    projectRequest<WorldInstance>(`world-instances/${encodeURIComponent(boundWorldId)}`)
      .then((w) => {
        if (alive) setFetchedWorld(w);
      })
      .catch(() => {
        if (alive) setFetchedWorld(null);
      });
    return () => {
      alive = false;
    };
  }, [boundWorldId, project.active_run?.id]);

  // Project detail (readiness + run history)
  const [detail, setDetail] = useState<ProjectDetail | null>(null);
  useEffect(() => {
    let alive = true;
    getProject(project.id)
      .then((d) => {
        if (alive) setDetail(d);
      })
      .catch(() => {});
    return () => {
      alive = false;
    };
  }, [project.id, project.revision, project.active_run?.id]);

  // Control ownership & supervision poll
  const [control, setControl] = useState<ControlState | null>(null);
  const refreshControl = useCallback(async () => {
    try {
      const value = await projectRequest<ControlState>(
        `projects/${encodeURIComponent(project.id)}/control`,
      );
      setControl(value);
    } catch {
      setControl(null);
    }
  }, [project.id]);

  useEffect(() => {
    if (inactive) return;
    let gone = false;
    const poll = async () => {
      if (gone) return;
      await refreshControl();
    };
    void poll();
    const timer = setInterval(() => void poll(), POLL_NODES_MS);
    return () => {
      gone = true;
      clearInterval(timer);
    };
  }, [refreshControl, inactive]);

  // Paired external agents matching this project or its shared world
  const [allAgents, setAllAgents] = useState<AgentConnection[]>([]);
  const refreshAgents = useCallback(async () => {
    try {
      const res = await projectRequest<AgentConnection[] | { connections: AgentConnection[] }>(
        "agent-connections",
      );
      setAllAgents(Array.isArray(res) ? res : res.connections || []);
    } catch {
      setAllAgents([]);
    }
  }, []);

  useEffect(() => {
    void refreshAgents();
  }, [refreshAgents, project.id]);

  const pairedAgents = useMemo(
    () =>
      allAgents.filter(
        (c) =>
          !c.revoked &&
          (c.projects.includes(project.id) ||
            (boundWorldId &&
              c.world_grants?.some((g) => g.world_instance_id === boundWorldId))),
      ),
    [allAgents, project.id, boundWorldId],
  );

  // Topbar UI state
  const [inspectorOpen, setInspectorOpen] = useState(true);
  const [inspectorTab, setInspectorTab] = useState<InspectorTab>("control");
  const [detailsOpen, setDetailsOpen] = useState(false);
  const [addRobotOpen, setAddRobotOpen] = useState(false);
  const [addSpawns, setAddSpawns] = useState<SpawnPreset[]>([]);
  const [addSpawnId, setAddSpawnId] = useState("");
  const [addProjectId, setAddProjectId] = useState("");
  const [addBusy, setAddBusy] = useState(false);
  const detailsMenuRef = useRef<HTMLDivElement | null>(null);
  const addRobotMenuRef = useRef<HTMLDivElement | null>(null);

  // Perception shared between SensingArea, TelemetryHudStrip, and TeleopPanel
  const [perc, setPerc] = useState<Perception | null>(null);
  const [percRefreshToken, setPercRefreshToken] = useState(0);

  // Global workbench action state
  const [busy, setBusy] = useState(false);
  const [modeBusy, setModeBusy] = useState(false);
  const [error, setError] = useState("");
  const [statusNotice, setStatusNotice] = useState("");
  const [conflictWorldId, setConflictWorldId] = useState<string | null>(null);

  // Real World Pre-Flight Safety Card state
  const [deviceRecord, setDeviceRecord] = useState<RobotDeviceRecord | null>(null);
  const [legacyRobot, setLegacyRobot] = useState<RobotDisplay | null>(null);
  const [supervisedChecked, setSupervisedChecked] = useState(false);
  const [acceptanceSaved, setAcceptanceSaved] = useState(Boolean(bodySpec?.buses?.real?.verified));

  useEffect(() => {
    setError("");
    setStatusNotice("");
    setConflictWorldId(null);
    setDetailsOpen(false);
    setAddRobotOpen(false);
    setSupervisedChecked(false);
    setAcceptanceSaved(Boolean(bodySpec?.buses?.real?.verified));
  }, [project.id, bodySpec?.buses?.real?.verified]);

  const usesLegacyStandardDevice = bodySpec?.buses?.real?.kind === "lerobot";

  useEffect(() => {
    if (!isReal || !project.robot) return;
    let alive = true;
    getRobotDevice(project.robot)
      .then((rec) => {
        if (alive) setDeviceRecord(rec);
      })
      .catch(() => {
        if (alive) setDeviceRecord(null);
      });
    if (usesLegacyStandardDevice) {
      userApi<RobotDisplay>("robot")
        .then((rec) => {
          if (alive) setLegacyRobot(rec);
        })
        .catch(() => {
          if (alive) setLegacyRobot(null);
        });
    } else {
      setLegacyRobot(null);
    }
    return () => {
      alive = false;
    };
  }, [isReal, project.robot, project.revision, usesLegacyStandardDevice]);

  // Multi-robot Add Project popover spawns fetch
  const compatibleAddProjects = useMemo(() => {
    if (!sharedWorld) return [];
    return projects.filter(
      (p) =>
        isUserProject(p) &&
        p.mode === "sim" &&
        p.world === sharedWorld.world &&
        p.robot === sharedWorld.robot_profile &&
        p.active_run?.status !== "running" &&
        !sharedWorld.roster.some((r) => r.project_id === p.id),
    );
  }, [sharedWorld, projects]);

  useEffect(() => {
    if (!addRobotOpen || !sharedWorld) return;
    setAddProjectId(compatibleAddProjects[0]?.id || "");
    let alive = true;
    getWorldSpawns(sharedWorld.world, sharedWorld.robot_profile, sharedWorld.world_instance_id)
      .then((res) => {
        if (!alive) return;
        setAddSpawns(res.presets || []);
        const firstFree = (res.presets || []).find((p) => !p.occupied) || res.presets?.[0];
        setAddSpawnId(firstFree?.id || "");
      })
      .catch(() => {
        if (alive) setAddSpawns([]);
      });
    return () => {
      alive = false;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [addRobotOpen, sharedWorld?.world_instance_id]);

  // Close popovers on Escape or outside click
  useEffect(() => {
    if (!detailsOpen && !addRobotOpen) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        setDetailsOpen(false);
        setAddRobotOpen(false);
      }
    };
    const onPointerDown = (e: PointerEvent) => {
      const target = e.target as Node;
      if (detailsOpen && detailsMenuRef.current && !detailsMenuRef.current.contains(target)) {
        setDetailsOpen(false);
      }
      if (addRobotOpen && addRobotMenuRef.current && !addRobotMenuRef.current.contains(target)) {
        setAddRobotOpen(false);
      }
    };
    window.addEventListener("keydown", onKey);
    window.addEventListener("pointerdown", onPointerDown);
    return () => {
      window.removeEventListener("keydown", onKey);
      window.removeEventListener("pointerdown", onPointerDown);
    };
  }, [detailsOpen, addRobotOpen]);

  // Resolve live nodes for this session
  const bodyNode = useMemo(() => {
    if (!session?.body) return null;
    return (
      nodes.find(
        (n) =>
          n.key === `body:${session.body}` &&
          (n.meta.world || null) === (session.world || null),
      ) ??
      nodes.find((n) => n.key === `body:${session.body}`) ??
      null
    );
  }, [nodes, session?.body, session?.world]);

  const worldNode = useMemo(() => {
    if (!session?.world || !session?.body) return null;
    return (
      nodes.find((n) => n.key === `world:${session.world}/${session.body}`) ??
      nodes.find(
        (n) =>
          n.kind === "world" &&
          n.meta?.world === session.world &&
          n.meta?.body === session.body,
      ) ??
      null
    );
  }, [nodes, session?.world, session?.body]);

  // Compatible running multi-robot worlds for "Join running world"
  const joinableWorlds = useMemo(() => {
    if (isReal || !project.world || worldSpec?.single_node) return [];
    return worldInstances.filter((w) => {
      if (w.world !== project.world || w.robot_profile !== project.robot) return false;
      if (!["ready", "preparing"].includes(w.status)) return false;
      const cap =
        w.topology_policy?.max_robots || worldSpec?.effective_max_robots || worldSpec?.max_robots || 1;
      if (cap <= 1 || w.roster.length >= cap) return false;
      return !w.roster.some((r) => r.project_id === project.id);
    });
  }, [isReal, project.world, project.robot, project.id, worldSpec, worldInstances]);

  const showMultiRobotBar = Boolean(
    !isReal &&
      sharedWorld &&
      (worldSpec?.supports_multi_robot || sharedWorld.roster.length > 1),
  );
  const sharedWorldMaxCap =
    sharedWorld?.topology_policy?.max_robots ||
    worldSpec?.effective_max_robots ||
    worldSpec?.max_robots ||
    1;

  // ---- Topbar 1-click safety actions ----
  async function handleStopTask() {
    if (!session) return;
    setError("");
    setStatusNotice("");
    try {
      const res = await robotTaskOperation(session.id, "cancel");
      setStatusNotice(res.message ? t(res.message) : t("Task stop requested"));
      setPercRefreshToken((n) => n + 1);
      refresh();
    } catch (e) {
      setError(localizeError(e, t));
    }
  }

  async function handleEstop() {
    if (!session) return;
    setError("");
    setStatusNotice("");
    try {
      const res = await estopSession(session.id);
      setStatusNotice(res.message ? t(res.message) : t("Emergency stop engaged"));
      setPercRefreshToken((n) => n + 1);
      refresh();
    } catch (e) {
      setError(localizeError(e, t));
    }
  }

  // Only auto-clear holds that originated from benign mode transitions (Observe disarm or
  // prior task cancellation). Never silently clear an operator E-STOP ("operator") or a
  // fall safety hold ("fallen").
  async function releaseBenignTransitionHold(sessionId: string): Promise<void> {
    let state: Record<string, unknown> | undefined = perc?.state;
    try {
      const latest = await getPerception(sessionId, { images: false, fresh: true });
      state = latest.state;
      setPerc((prev) => (prev ? { ...prev, state: latest.state } : latest));
    } catch {
      // Fall back to the last known perception state if live read fails.
    }
    if (state?.held !== true || state?.fallen === true) return;
    const reason = String(state.hold_reason ?? "").trim().toLowerCase();
    if (reason === "disarmed" || reason === "cancelled" || reason === "") {
      await releaseSession(sessionId);
    }
  }

  // ---- Control Mode transitions (Observe / Manual / Agent) ----
  async function handleHandToAgent(agentId: string) {
    if (!session) return;
    if (
      isReal &&
      !window.confirm(
        t(
          "Handing control to an external agent enables physical robot motion in Real World. Confirm the workspace is clear and emergency power cutoff is accessible.",
        ),
      )
    ) {
      return;
    }
    setModeBusy(true);
    setError("");
    try {
      await projectRequest(`projects/${encodeURIComponent(project.id)}/control`, "POST", {
        action: "resume",
        owner_id: agentId,
      });
      await releaseBenignTransitionHold(session.id);
      await armSession(session.id, true);
      window.dispatchEvent(
        new CustomEvent("nerv-manual-control", {
          detail: { sessionId: session.id, manual: false },
        }),
      );
      setPercRefreshToken((n) => n + 1);
      await refreshControl();
      refresh();
    } catch (e) {
      const msg = localizeError(e, t);
      setError(msg);
      throw new Error(msg);
    } finally {
      setModeBusy(false);
    }
  }

  async function handleTakeOver() {
    if (!session) return;
    setModeBusy(true);
    setError("");
    try {
      if (control?.accepting || control?.owner_id) {
        await projectRequest(`projects/${encodeURIComponent(project.id)}/control`, "POST", {
          action: "takeover",
        });
      }
      await armSession(session.id, false);
      window.dispatchEvent(
        new CustomEvent("nerv-manual-control", {
          detail: { sessionId: session.id, manual: false },
        }),
      );
      setPercRefreshToken((n) => n + 1);
      await refreshControl();
      refresh();
    } catch (e) {
      const msg = localizeError(e, t);
      setError(msg);
      throw new Error(msg);
    } finally {
      setModeBusy(false);
    }
  }

  async function handleChangeControlMode(nextMode: ControlMode, preferredAgentId?: string) {
    if (!session) return;
    if (nextMode === "agent") {
      const candidate =
        (preferredAgentId &&
        pairedAgents.some((a) => a.id === preferredAgentId && canAgentControlProject(a, project.id))
          ? preferredAgentId
          : "") ||
        (control?.owner_id &&
        pairedAgents.some((a) => a.id === control.owner_id && canAgentControlProject(a, project.id))
          ? control.owner_id
          : "") ||
        pairedAgents.find((a) => canAgentControlProject(a, project.id))?.id;
      if (!candidate) {
        setInspectorTab("agent");
        return;
      }
      await handleHandToAgent(candidate);
      return;
    }
    if (nextMode === "observe") {
      await handleTakeOver();
      return;
    }
    // Manual mode
    if (
      isReal &&
      !session.armed &&
      !window.confirm(
        t("Arming permits real hardware motion. Confirm the work area is ready."),
      )
    ) {
      return;
    }
    setModeBusy(true);
    setError("");
    try {
      if (control?.accepting || control?.owner_id) {
        await projectRequest(`projects/${encodeURIComponent(project.id)}/control`, "POST", {
          action: "takeover",
        });
      }
      await releaseBenignTransitionHold(session.id);
      window.dispatchEvent(
        new CustomEvent("nerv-manual-control", {
          detail: { sessionId: session.id, manual: true },
        }),
      );
      await armSession(session.id, true);
      setPercRefreshToken((n) => n + 1);
      await refreshControl();
      refresh();
    } catch (e) {
      setError(localizeError(e, t));
    } finally {
      setModeBusy(false);
    }
  }

  // ---- Simulation launch / join ----
  async function handleLaunchSim(targetWorldInstanceId?: string) {
    setBusy(true);
    setError("");
    setConflictWorldId(null);
    try {
      await launchProject(
        project.id,
        targetWorldInstanceId ? { world_instance_id: targetWorldInstanceId } : undefined,
      );
      refresh();
    } catch (e) {
      if (apiErrorCode(e) === "single_active_world_conflict") {
        setConflictWorldId(extractConflictWorldId(e));
      }
      setError(localizeError(e, t));
    } finally {
      setBusy(false);
    }
  }

  function openConflictingWorld() {
    const match =
      (conflictWorldId &&
        worldInstances.find((w) => w.world_instance_id === conflictWorldId)) ||
      worldInstances.find(
        (w) =>
          w.world === project.world && ["ready", "preparing", "changing"].includes(w.status),
      );
    const firstMember = match?.roster[0];
    if (firstMember) {
      onNavigate(`project/${firstMember.project_id}`);
    } else {
      onNavigate("worlds");
    }
  }

  // ---- Multi-robot Add Project popover submit ----
  async function handleAddRobotSubmit() {
    if (!sharedWorld || !addProjectId) return;
    const preset = addSpawns.find((s) => s.id === addSpawnId);
    setAddBusy(true);
    setError("");
    try {
      await addRobotToWorld(sharedWorld.world_instance_id, {
        project_id: addProjectId,
        spawn: preset?.spawn,
        start_run: true,
      });
      setAddRobotOpen(false);
      refresh();
    } catch (e) {
      setError(localizeError(e, t));
    } finally {
      setAddBusy(false);
    }
  }

  // ---- Real World Pre-Flight actions ----
  const isCloseUnconfirmed = Boolean(
    project.resource?.runtime_attachment?.status === "close_unconfirmed" ||
      project.resource?.status === "failed",
  );
  const realConnected = project.resource?.status === "ready";
  const needsSupervisedAcceptance = Boolean(
    isReal && bodySpec?.buses?.real && !bodySpec.buses.real.verified,
  );
  const realProvider = bodySpec?.buses?.real?.provider || SO101_ACT_RUNTIME;

  async function handleConnectRealRobot() {
    if (needsSupervisedAcceptance && !acceptanceSaved && !supervisedChecked) return;
    if (
      !window.confirm(
        t("Connecting a device may energize its motors. Continue?"),
      )
    ) {
      return;
    }
    setBusy(true);
    setError("");
    try {
      if (needsSupervisedAcceptance && !acceptanceSaved) {
        await setupDevice(
          "acceptance",
          { accepted: true, robot: project.robot },
          realProvider,
        );
        setAcceptanceSaved(true);
      }
      await projectRequest(`projects/${encodeURIComponent(project.id)}/runtime/connect`, "POST", {});
      try {
        await startProject(project.id);
      } catch (startErr) {
        // Connected cleanly; surface why Run did not auto-attach so user can inspect ResourceObservation & Start Run
        setError(localizeError(startErr, t));
      }
      refresh();
    } catch (e) {
      setError(localizeError(e, t));
      refresh();
    } finally {
      setBusy(false);
    }
  }

  async function handleStartRealRun() {
    setBusy(true);
    setError("");
    try {
      await startProject(project.id);
      refresh();
    } catch (e) {
      setError(localizeError(e, t));
    } finally {
      setBusy(false);
    }
  }

  async function handleDisconnectReal(retry = false) {
    if (!project.resource?.robot_instance_id) return;
    setBusy(true);
    setError("");
    setStatusNotice("");
    try {
      await projectRequest(
        `robot-instances/${encodeURIComponent(project.resource.robot_instance_id)}/disconnect`,
        "POST",
        {},
      );
      setStatusNotice(retry ? t("Safe disconnect confirmed.") : t("Device disconnected."));
      refresh();
    } catch (e) {
      setError(localizeError(e, t));
      refresh();
    } finally {
      setBusy(false);
    }
  }

  // Format saved hardware summary entries for Pre-Flight Safety Card
  // Strictly gate legacy `GET /api/robot` (`standard.json`) on `lerobot` buses to avoid cross-robot leaks.
  const hardwareSummaryRows = useMemo(() => {
    const rows: [string, string][] = [];
    const d = (deviceRecord?.device || {}) as Record<string, unknown>;
    const legacy = usesLegacyStandardDevice ? legacyRobot?.device : undefined;
    if (d.port || legacy?.port) rows.push([t("Serial port"), String(d.port || legacy?.port)]);
    if (d.id || legacy?.id) rows.push([t("Device ID"), String(d.id || legacy?.id)]);
    if (d.calibration_dir || legacy?.calibration_dir) {
      rows.push([t("Calibration"), String(d.calibration_dir || legacy?.calibration_dir)]);
    }
    if (d.ros_domain_id !== undefined) rows.push(["ROS_DOMAIN_ID", String(d.ros_domain_id)]);
    if (d.cmd_vel_topic) rows.push(["cmd_vel", String(d.cmd_vel_topic)]);
    if (d.odom_topic) rows.push(["odom", String(d.odom_topic)]);
    if (d.scan_topic) rows.push(["scan", String(d.scan_topic)]);
    if (d.topic_prefix) rows.push([t("Topic prefix"), String(d.topic_prefix)]);
    const cams = (d.cameras || legacy?.cameras) as Record<string, unknown> | undefined;
    if (cams && typeof cams === "object" && Object.keys(cams).length > 0) {
      rows.push([t("Cameras"), Object.keys(cams).join(", ")]);
    }
    return rows;
  }, [deviceRecord, legacyRobot, usesLegacyStandardDevice, t]);

  const blockingIssues = useMemo(
    () => filterLaunchBlockingIssues(detail?.readiness?.issues),
    [detail?.readiness?.issues],
  );
  const hardwareConfigured = Boolean(
    deviceRecord?.configured || (usesLegacyStandardDevice && legacyRobot?.registered),
  );

  const mapBadgeLabel = isReal
    ? t("Real World")
    : localizedField(lang, worldSpec?.label || project.world || "", worldSpec?.label_zh) ||
      t("Simulation");

  return (
    <section
      className="workbench-root"
      aria-label={project.name}
      inert={inactive}
      aria-hidden={inactive || undefined}
    >
      {/* SINGLE COMPACT 48px TOP BAR (zero stacked headers, zero 5-UUID dl, zero duplicate E-STOP) */}
      <header className="workbench-topbar">
        <div className="workbench-topbar-left">
          <button
            type="button"
            className="nerv-control workbench-back-btn"
            onClick={onConsole}
          >
            ← {t("Projects")}
          </button>

          <span className={`state-pill ${isReal ? "state-pill-real" : "state-pill-sim"}`}>
            {mapBadgeLabel}
          </span>

          <h1 className="workbench-title" title={project.name}>
            {project.name}
          </h1>

          {/* Multi-Robot Switcher Pills (ONLY when supports_multi_robot or roster.length > 1) */}
          {showMultiRobotBar && sharedWorld && (
            <div className="workbench-roster-wrap">
              <div className="workbench-roster-pills" role="group" aria-label={t("Robots in world")}>
                {sharedWorld.roster.map((member) => {
                  const isSelf = member.project_id === project.id;
                  const memberProject = projects.find((p) => p.id === member.project_id);
                  const isAgentMember =
                    member.origin === "agent_allocated" ||
                    memberProject?.origin === "agent_allocated";
                  const label = member.project_name || memberProject?.name || member.project_id;
                  return (
                    <button
                      key={member.robot_instance_id}
                      type="button"
                      className={`nerv-control workbench-roster-pill ${
                        isSelf ? "nerv-selected" : ""
                      }`}
                      title={t("Switching view does not transfer control.")}
                      onClick={() => {
                        if (!isSelf) onNavigate(`project/${member.project_id}`);
                      }}
                    >
                      <span
                        className={isAgentMember ? "roster-dot-agent" : "live-dot-emerald"}
                        aria-hidden="true"
                      />
                      <span className="truncate max-w-[130px]">
                        {isAgentMember ? `${t("Agent")} · ${label}` : label}
                      </span>
                    </button>
                  );
                })}
              </div>

              {/* Anchored OUTSIDE the scrolling pill strip so the popover is never overflow-clipped */}
              {sharedWorld.roster.length < sharedWorldMaxCap && (
                <div className="workbench-roster-add" ref={addRobotMenuRef}>
                  <button
                    type="button"
                    className={`nerv-control workbench-roster-pill ${addRobotOpen ? "nerv-selected" : ""}`}
                    aria-expanded={addRobotOpen}
                    onClick={() => setAddRobotOpen((v) => !v)}
                  >
                    + {t("Add Project")}
                  </button>

                  {addRobotOpen && (
                    <div
                      className="workbench-topbar-popover workbench-add-popover"
                      role="dialog"
                      aria-label={t("Add project to shared world")}
                    >
                      <strong className="block text-xs">{t("Add Project to World")}</strong>
                      <p className="text-[11px] text-neutral-400">
                        {t("Switching view does not transfer control.")}
                      </p>

                      {compatibleAddProjects.length === 0 ? (
                        <p className="text-xs text-neutral-400">
                          {t(
                            "No other compatible projects found for this robot and world. Create one in Projects first.",
                          )}
                        </p>
                      ) : (
                        <>
                          <label className="form-label !gap-1 !text-[11px]">
                            {t("Project")}
                            <select
                              className="nerv-input !min-h-0 !py-1.5 text-xs"
                              value={addProjectId}
                              onChange={(e) => setAddProjectId(e.target.value)}
                            >
                              {compatibleAddProjects.map((p) => (
                                <option key={p.id} value={p.id}>
                                  {p.name}
                                </option>
                              ))}
                            </select>
                          </label>

                          {addSpawns.length > 0 && (
                            <label className="form-label !gap-1 !text-[11px]">
                              {t("Spawn position")}
                              <select
                                className="nerv-input !min-h-0 !py-1.5 text-xs"
                                value={addSpawnId}
                                onChange={(e) => setAddSpawnId(e.target.value)}
                              >
                                {addSpawns.map((s) => (
                                  <option key={s.id} value={s.id} disabled={s.occupied}>
                                    {localizedField(lang, s.label, s.label_zh)}
                                    {s.occupied ? ` (${t("occupied")})` : ""}
                                  </option>
                                ))}
                              </select>
                            </label>
                          )}

                          <div className="flex gap-2 pt-1">
                            <button
                              type="button"
                              className="nerv-control nerv-primary action action-xs flex-1"
                              disabled={addBusy || !addProjectId}
                              onClick={() => void handleAddRobotSubmit()}
                            >
                              {addBusy ? t("Adding…") : t("Add & Start")}
                            </button>
                            <button
                              type="button"
                              className="nerv-control action action-xs"
                              onClick={() => setAddRobotOpen(false)}
                            >
                              {t("Cancel")}
                            </button>
                          </div>
                        </>
                      )}
                    </div>
                  )}
                </div>
              )}
            </div>
          )}
        </div>

        <div className="workbench-topbar-right">
          {/* (i) Details Popover */}
          <div className="relative" ref={detailsMenuRef}>
            <button
              type="button"
              className={`nerv-control workbench-top-btn ${detailsOpen ? "nerv-selected" : ""}`}
              aria-expanded={detailsOpen}
              onClick={() => setDetailsOpen((v) => !v)}
              title={t("Instance details")}
            >
              <span aria-hidden="true">ⓘ</span>
              <span className="hidden sm:inline">{t("Details")}</span>
            </button>

            {detailsOpen && (
              <div
                className="workbench-topbar-popover workbench-details-popover"
                role="dialog"
                aria-label={t("Instance details")}
              >
                <div className="flex items-center justify-between gap-2 pb-1 border-b border-neutral-800">
                  <strong className="text-xs">{t("Runtime Identifiers")}</strong>
                  <button
                    type="button"
                    className="nerv-control action action-xs"
                    onClick={() => setDetailsOpen(false)}
                  >
                    {t("Close")}
                  </button>
                </div>
                <dl className="workbench-details-dl">
                  <div>
                    <dt>{t("Project ID")}</dt>
                    <dd>{project.id}</dd>
                  </div>
                  <div>
                    <dt>{t("Robot")}</dt>
                    <dd>{bodySpec?.label || project.robot}</dd>
                  </div>
                  <div>
                    <dt>{t("World instance")}</dt>
                    <dd>{boundWorldId || "—"}</dd>
                  </div>
                  <div>
                    <dt>{t("Robot instance")}</dt>
                    <dd>
                      {project.active_run?.robot_instance_id ||
                        project.resource?.robot_instance_id ||
                        "—"}
                    </dd>
                  </div>
                  <div>
                    <dt>{t("Brain instance")}</dt>
                    <dd>
                      {project.active_run?.brain_instance_id ||
                        project.resource?.brain_instance_id ||
                        "—"}
                    </dd>
                  </div>
                  <div>
                    <dt>{t("Run ID")}</dt>
                    <dd>{project.active_run?.id || "—"}</dd>
                  </div>
                  <div>
                    <dt>{t("Epoch")}</dt>
                    <dd>{session?.epoch || project.resource?.runtime_epoch || "—"}</dd>
                  </div>
                </dl>
              </div>
            )}
          </div>

          {/* [◧ Inspector] Collapse Toggle */}
          {session && (
            <button
              type="button"
              className={`nerv-control workbench-top-btn ${inspectorOpen ? "nerv-selected" : ""}`}
              aria-pressed={inspectorOpen}
              onClick={() => setInspectorOpen((v) => !v)}
              title={t("Toggle inspector panel")}
            >
              <NavigationIcon name="panel" expanded={inspectorOpen} className="h-4 w-4" />
              <span className="hidden md:inline">{t("Inspector")}</span>
            </button>
          )}

          {/* [■ Stop Task] Amber 1-Click Cancel */}
          <button
            type="button"
            className="nerv-control nerv-warning workbench-top-btn"
            disabled={!session}
            onClick={() => void handleStopTask()}
            title={t("Cancel active robot task or teleop motion")}
          >
            <span aria-hidden="true">■</span>
            <span>{t("Stop Task")}</span>
          </button>

          {/* [E-STOP] Permanent Crimson 1-Click Emergency Pose Hold */}
          <button
            type="button"
            className="nerv-control nerv-danger workbench-estop-btn"
            disabled={!session}
            onClick={() => void handleEstop()}
            title={t("Emergency stop — immediately hold current pose")}
          >
            {t("E-STOP")}
          </button>
        </div>
      </header>

      {/* Non-blocking status/error strip directly below topbar when needed */}
      {(error || statusNotice) && !(!session && !isReal && conflictWorldId !== null && !statusNotice) && (
        <div
          className={`workbench-alert-bar ${error ? "workbench-alert-error" : "workbench-alert-ok"}`}
          role={error ? "alert" : "status"}
        >
          <span className="min-w-0 flex-1">{error || statusNotice}</span>
          {conflictWorldId !== null && (
            <div className="flex shrink-0 items-center gap-2">
              <button
                type="button"
                className="nerv-control nerv-primary action action-xs"
                onClick={openConflictingWorld}
              >
                {t("Open Running World")}
              </button>
              <button
                type="button"
                className="nerv-control action action-xs"
                onClick={() => onNavigate("worlds")}
              >
                {t("Manage Worlds")}
              </button>
            </div>
          )}
          <button
            type="button"
            className="nerv-control action action-xs"
            onClick={() => {
              setError("");
              setStatusNotice("");
              setConflictWorldId(null);
            }}
            aria-label={t("Dismiss")}
          >
            ✕
          </button>
        </div>
      )}

      {/* MAIN BODY: Active Session Stage+Inspector OR Launch / Real World Pre-Flight */}
      {session ? (
        <div className="workbench-body">
          <div className="workbench-stage-column">
            <SensingArea
              inactive={inactive}
              refreshToken={percRefreshToken}
              session={session}
              bodyNode={bodyNode}
              worldNode={worldNode}
              sharedWorld={sharedWorld}
              robotSensors={bodySpec?.sensors}
              project={project}
              onLayoutSaved={onProjectChanged}
              onPerception={setPerc}
              onSelectProject={(pid) => onNavigate(`project/${pid}`)}
            />
            <TelemetryHudStrip
              state={perc?.state}
              sessionId={session.id}
              canReset={!isReal && !!session.world && !showMultiRobotBar}
              onStateChanged={() => {
                setPercRefreshToken((n) => n + 1);
                refresh();
              }}
            />
          </div>

          <WorkbenchInspector
            inactive={inactive}
            open={inspectorOpen}
            activeTab={inspectorTab}
            onSelectTab={setInspectorTab}
            onClose={() => setInspectorOpen(false)}
            project={project}
            session={session}
            bodyNode={bodyNode}
            bodySpec={bodySpec}
            registry={registry}
            projects={projects}
            worldInstances={worldInstances}
            sharedWorld={sharedWorld}
            control={control}
            pairedAgents={pairedAgents}
            percState={perc?.state}
            modeBusy={modeBusy}
            onChangeControlMode={handleChangeControlMode}
            onHandToAgent={handleHandToAgent}
            onTakeOver={handleTakeOver}
            onConfigureHardware={onConfigureHardware}
            onSwitchToReal={() => onSwitchModeProject("real", project.robot)}
            onSwitchToSim={() => onSwitchModeProject("sim", project.robot)}
            onProjectChanged={onProjectChanged}
            onChanged={() => {
              setPercRefreshToken((n) => n + 1);
              refresh();
            }}
            onAgentsChanged={refreshAgents}
          />
        </div>
      ) : !isReal ? (
        /* SIMULATION LAUNCH / BOOT PROGRESS STAGE (Eliminates Dead-End Standby Screen) */
        <div className="workbench-launch-stage">
          <div className="workbench-launch-card">
            <div className="workbench-launch-hero">
              {worldSpec?.cover ? (
                // eslint-disable-next-line @next/next/no-img-element
                <img src={worldSpec.cover} alt={mapBadgeLabel} className="workbench-launch-cover" />
              ) : (
                <div className="workbench-launch-cover-fallback">
                  <NavigationIcon name="world" className="h-10 w-10 opacity-40" />
                </div>
              )}
              <div className="visual-project-scrim" />
              <span className="state-pill state-pill-sim workbench-launch-pill">
                {mapBadgeLabel}
              </span>
              {bodySpec?.preview?.poster && (
                <div className="visual-project-robot-badge">
                  {/* eslint-disable-next-line @next/next/no-img-element */}
                  <img src={bodySpec.preview.poster} alt={bodySpec.label} />
                </div>
              )}
            </div>

            <div className="p-6 space-y-4">
              <div className="space-y-1">
                <h2 className="text-xl font-semibold">{project.name}</h2>
                <p className="muted text-xs">
                  {bodySpec?.label || project.robot} × {mapBadgeLabel}
                </p>
              </div>

              {blockingIssues.length > 0 && (
                <div className="state-banner state-banner-warn space-y-2 text-xs">
                  {blockingIssues.map((issue) => (
                    <div key={issue.code} className="flex flex-wrap items-center justify-between gap-2">
                      <span>
                        {issue.reason ||
                          t(
                            issue.code === "robot_missing"
                              ? "Robot unavailable"
                              : issue.code === "world_missing"
                                ? "World unavailable"
                                : "Robot and world are incompatible",
                          )}
                      </span>
                      <button
                        type="button"
                        className="nerv-control action action-xs"
                        onClick={() => onNavigate(issue.destination)}
                      >
                        {t("Review configuration")}
                      </button>
                    </div>
                  ))}
                </div>
              )}

              {conflictWorldId !== null && (
                <div className="state-banner state-banner-warn space-y-2.5 text-xs" role="alert">
                  <strong className="block state-banner-title">
                    {t("Active simulation scene conflict")}
                  </strong>
                  <p>
                    {t(
                      "Another instance of this simulation scene is already running. Open the running world or stop it in Worlds before launching a new one.",
                    )}
                  </p>
                  <div className="flex flex-wrap gap-2">
                    <button
                      type="button"
                      className="nerv-control nerv-primary action action-sm"
                      onClick={openConflictingWorld}
                    >
                      {t("Open Running World")}
                    </button>
                    <button
                      type="button"
                      className="nerv-control action action-sm"
                      onClick={() => onNavigate("worlds")}
                    >
                      {t("Manage Worlds")}
                    </button>
                  </div>
                </div>
              )}

              <div className="flex flex-wrap items-center gap-3 pt-1">
                <button
                  type="button"
                  className="nerv-control nerv-primary action flex-1"
                  disabled={busy || blockingIssues.length > 0}
                  onClick={() => void handleLaunchSim()}
                >
                  <NavigationIcon name="play" className="h-4 w-4" />
                  {busy ? t("Booting simulation stage…") : t("Launch Simulation")}
                </button>
                <button
                  type="button"
                  className="nerv-control action"
                  disabled={busy}
                  onClick={onConsole}
                >
                  {t("Back to Projects")}
                </button>
              </div>

              {/* Optional Join Running Multi-Robot World */}
              {joinableWorlds.length > 0 && (
                <div className="border-t border-neutral-800 pt-4 space-y-2">
                  <span className="inspector-label block">{t("Join running world")}</span>
                  <div className="space-y-2">
                    {joinableWorlds.map((w) => (
                      <div
                        key={w.world_instance_id}
                        className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-neutral-800 bg-neutral-950/60 px-3 py-2 text-xs"
                      >
                        <div className="min-w-0">
                          <span className="font-mono">{w.world_instance_id.slice(0, 14)}</span>
                          <span className="text-neutral-400">
                            {" · "}
                            {w.roster.length} {t("robots")}
                          </span>
                        </div>
                        <button
                          type="button"
                          className="nerv-control action action-xs"
                          disabled={busy}
                          onClick={() => void handleLaunchSim(w.world_instance_id)}
                        >
                          {t("Join World")}
                        </button>
                      </div>
                    ))}
                  </div>
                </div>
              )}

              {/* Collapsible Run History */}
              {!!detail?.runs.length && (
                <details className="border-t border-neutral-800 pt-3 text-xs">
                  <summary className="cursor-pointer text-neutral-400">
                    {t("Run history")} ({detail.runs.length})
                  </summary>
                  <div className="mt-2 space-y-1.5 max-h-40 overflow-auto">
                    {detail.runs.slice(0, 8).map((run) => (
                      <div
                        key={run.id}
                        className="flex flex-wrap items-center justify-between gap-2 border-b border-neutral-800/60 pb-1 last:border-0"
                      >
                        <span className="font-mono text-[11px] text-neutral-400">
                          {projectDate(run.created_at)?.toLocaleString() || run.id}
                        </span>
                        <strong className="text-[11px]">{t(run.status)}</strong>
                        {run.reason && (
                          <span className="text-[11px] text-neutral-400 truncate max-w-[200px]">
                            {run.reason}
                          </span>
                        )}
                      </div>
                    ))}
                  </div>
                </details>
              )}
            </div>
          </div>
        </div>
      ) : realConnected && project.resource ? (
        /* REAL WORLD CONNECTED WITHOUT ACTIVE RUN: Live ResourceObservation + Start Run */
        <div className="workbench-launch-stage">
          <div className="workbench-launch-card workbench-launch-card-wide">
            <div className="p-6 space-y-4">
              <div className="flex flex-wrap items-center justify-between gap-3">
                <div>
                  <div className="flex items-center gap-2">
                    <span className="state-pill state-pill-real">{t("Real World")}</span>
                    <span className="state-pill state-pill-live">● {t("Hardware Connected")}</span>
                  </div>
                  <h2 className="mt-2 text-xl font-semibold">{project.name}</h2>
                  <p className="muted text-xs">{bodySpec?.label || project.robot}</p>
                </div>
                <div className="flex flex-wrap gap-2">
                  <button
                    type="button"
                    className="nerv-control nerv-primary action"
                    disabled={busy}
                    onClick={() => void handleStartRealRun()}
                  >
                    <NavigationIcon name="play" className="h-4 w-4" />
                    {busy ? t("Starting run…") : t("Start Run")}
                  </button>
                  <button
                    type="button"
                    className="nerv-control nerv-warning action"
                    disabled={busy}
                    onClick={() => void handleDisconnectReal(false)}
                  >
                    {t("Disconnect device")}
                  </button>
                </div>
              </div>

              <ResourceObservation resource={project.resource} inactive={inactive} />

              <div className="flex justify-end">
                <button
                  type="button"
                  className="nerv-control text-xs underline"
                  onClick={() => onConfigureHardware(project.robot)}
                >
                  {t("Configure Hardware")} →
                </button>
              </div>
            </div>
          </div>
        </div>
      ) : (
        /* REAL WORLD AMBER PRE-FLIGHT SAFETY CARD */
        <div className="workbench-launch-stage">
          <div className="preflight-safety-card" role="region" aria-label={t("Pre-flight safety check")}>
            <div className="preflight-header">
              <div className="flex items-center gap-3 min-w-0">
                {bodySpec?.preview?.poster && (
                  <div className="preflight-robot-thumb">
                    {/* eslint-disable-next-line @next/next/no-img-element */}
                    <img src={bodySpec.preview.poster} alt={bodySpec.label} />
                  </div>
                )}
                <div className="min-w-0">
                  <span className="state-pill state-pill-real">{t("Real World · Pre-Flight Safety")}</span>
                  <h2 className="mt-1.5 text-xl font-semibold truncate">{project.name}</h2>
                  <p className="muted text-xs truncate">{bodySpec?.label || project.robot}</p>
                </div>
              </div>
              <button
                type="button"
                className="nerv-control action action-sm"
                onClick={() => onConfigureHardware(project.robot)}
              >
                {t("Configure Hardware")}
              </button>
            </div>

            <div className="preflight-body space-y-4">
              {/* Red close_unconfirmed recovery callout */}
              {isCloseUnconfirmed && (
                <div className="state-banner state-banner-danger space-y-2.5 text-xs" role="alert">
                  <strong className="block text-sm">
                    {t("Previous Disconnect Unconfirmed (close_unconfirmed)")}
                  </strong>
                  <p className="leading-relaxed">
                    {t(
                      "The previous physical hardware session did not confirm a clean disconnect. Verify the robot is physically safe, then run a safe disconnect before reconnecting.",
                    )}
                  </p>
                  <button
                    type="button"
                    className="nerv-control nerv-danger action action-sm"
                    disabled={busy || !project.resource?.robot_instance_id}
                    onClick={() => void handleDisconnectReal(true)}
                  >
                    {busy ? t("Retrying disconnect…") : t("Retry Safe Disconnect")}
                  </button>
                </div>
              )}

              {/* Explicit Motor-Torque Warning */}
              <div className="state-banner state-banner-real space-y-1.5 text-xs">
                <strong className="block state-banner-title">
                  {t("Motor Torque & Physical Motion Warning")}
                </strong>
                <p className="leading-relaxed">
                  {t(
                    "Connecting to this physical robot may energize motor torque and initialize actuators. Confirm the workspace is clear, bystanders are safe, and a physical power cutoff is within arm's reach.",
                  )}
                </p>
              </div>

              {/* Saved Hardware Summary */}
              <div className="rounded-xl border border-neutral-800 bg-neutral-950/60 p-4 space-y-2 text-xs">
                <div className="flex items-center justify-between gap-2">
                  <span className="inspector-label">{t("Saved Hardware Configuration")}</span>
                  <span
                    className={`state-pill text-[10px] ${
                      hardwareConfigured
                        ? "state-pill-live"
                        : "state-pill-warn"
                    }`}
                  >
                    {hardwareConfigured
                      ? t("Configured")
                      : t("Using defaults")}
                  </span>
                </div>
                {hardwareSummaryRows.length > 0 ? (
                  <dl className="preflight-summary-dl">
                    {hardwareSummaryRows.map(([k, v]) => (
                      <div key={k}>
                        <dt>{k}</dt>
                        <dd className="font-mono">{v}</dd>
                      </div>
                    ))}
                  </dl>
                ) : (
                  <p className="muted text-xs">
                    {t("No hardware profile details saved yet. Review settings in Configure Hardware before connecting.")}
                  </p>
                )}
              </div>

              {/* Unverified-Hardware Supervised-Acceptance Checkbox */}
              {needsSupervisedAcceptance && (
                <div className="state-banner state-banner-warn space-y-2 text-xs">
                  <strong className="block state-banner-title">
                    {t("Unverified Hardware Driver · Supervised Operation Required")}
                  </strong>
                  {acceptanceSaved ? (
                    <span className="state-pill state-pill-live">
                      {t("Supervised acceptance active")}
                    </span>
                  ) : (
                    <label className="flex items-start gap-2.5 cursor-pointer leading-relaxed">
                      <input
                        type="checkbox"
                        checked={supervisedChecked}
                        onChange={(e) => setSupervisedChecked(e.target.checked)}
                        className="mt-0.5"
                      />
                      <span>
                        {t(
                          "I am physically supervising this robot, have an accessible power cut-off, and accept unverified Real World execution.",
                        )}
                      </span>
                    </label>
                  )}
                </div>
              )}

              {/* Actions */}
              <div className="flex flex-wrap items-center gap-3 pt-1">
                <button
                  type="button"
                  className="nerv-control nerv-primary action flex-1"
                  disabled={
                    busy ||
                    isCloseUnconfirmed ||
                    (needsSupervisedAcceptance && !acceptanceSaved && !supervisedChecked)
                  }
                  onClick={() => void handleConnectRealRobot()}
                >
                  {busy ? t("Connecting hardware…") : t("Connect Real Robot")}
                </button>
                <button
                  type="button"
                  className="nerv-control action"
                  disabled={busy}
                  onClick={() => onConfigureHardware(project.robot)}
                >
                  {t("Configure Hardware")}
                </button>
              </div>
            </div>
          </div>
        </div>
      )}
    </section>
  );
}
