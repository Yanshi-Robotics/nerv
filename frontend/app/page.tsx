"use client";
import { useCallback, useEffect, useRef, useState } from "react";
import {
  getNodes,
  getRegistry,
  getStatus,
  getUiFocus,
  listSessions,
  POLL_NODES_MS,
  type NodeInfo,
  type Registry,
  type SessionSummary,
} from "@/lib/api";
import {
  isUserProject,
  listProjects,
  listWorldInstances,
  projectForSession,
  projectRequest,
  projectRoute,
  type Project,
  type WorldInstance,
} from "@/lib/projects";
import { useOperatorSupervision } from "@/lib/useOperatorSupervision";
import { useI18n } from "@/lib/i18n";
import NavigationIcon from "@/components/NavigationIcon";
import HeaderQuickPreferences from "@/components/HeaderQuickPreferences";
import GlobalTaskBar from "@/components/GlobalTaskBar";
import HomePage from "@/components/HomePage";
import ProjectsPage from "@/components/ProjectsPage";
import RobotShowroomPage from "@/components/RobotShowroomPage";
import WorldsPage from "@/components/WorldsPage";
import OrchestratorPage from "@/components/OrchestratorPage";
import ForAiPage from "@/components/ForAiPage";
import LibraryPage from "@/components/LibraryPage";
import SettingsPage from "@/components/SettingsPage";
import Workbench from "@/components/Workbench";
import NewProjectModal, { type NewProjectPreset } from "@/components/NewProjectModal";

const PRIMARY_TABS: readonly { id: string; match: string; label: string }[] = [
  { id: "home", match: "home", label: "Home" },
  { id: "projects", match: "projects", label: "Projects" },
  { id: "robots", match: "robots", label: "Robots" },
  { id: "worlds", match: "worlds", label: "Worlds" },
  { id: "orchestrator", match: "orchestrator", label: "Orchestrator" },
  { id: "for-ai", match: "for-ai", label: "For AI" },
  { id: "library/policies", match: "library", label: "Library" },
];

function isInputFocused(): boolean {
  if (typeof document === "undefined") return false;
  const active = document.activeElement;
  if (!active) return false;
  const tag = active.tagName.toLowerCase();
  return tag === "input" || tag === "textarea" || tag === "select" || (active as HTMLElement).isContentEditable;
}

export default function ConsoleApp() {
  const { t } = useI18n();
  const consoleRef = useRef<HTMLElement>(null);

  const [route, setRoute] = useState("home");
  const [registry, setRegistry] = useState<Registry | null>(null);
  const [nodes, setNodes] = useState<NodeInfo[]>([]);
  const [sessions, setSessions] = useState<SessionSummary[]>([]);
  const [projects, setProjects] = useState<Project[]>([]);
  const [worldInstances, setWorldInstances] = useState<WorldInstance[]>([]);
  const [version, setVersion] = useState("");
  const [hostMode, setHostMode] = useState<"dev" | "release">("release");
  const [versionError, setVersionError] = useState(false);
  const [error, setError] = useState("");

  const [currentId, setCurrentId] = useState("");
  const [consoleOpen, setConsoleOpen] = useState(true);
  const [showroomRobot, setShowroomRobot] = useState("");
  const [newProjectOpen, setNewProjectOpen] = useState(false);
  const [newProjectPreset, setNewProjectPreset] = useState<NewProjectPreset | null>(null);
  const [aiFollow, setAiFollow] = useState<boolean>(() => {
    if (typeof window === "undefined") return true;
    return window.localStorage.getItem("nerv.aiFollow") !== "0";
  });

  const refreshSeqRef = useRef(0);
  const inFlightRef = useRef(false);
  const lastFocusSeqRef = useRef<number | null>(null);
  const aiFollowRef = useRef(aiFollow);
  const newProjectOpenRef = useRef(newProjectOpen);
  const navigateRef = useRef<(rawValue: string) => void>(() => {});

  useEffect(() => {
    aiFollowRef.current = aiFollow;
    if (typeof window !== "undefined") {
      window.localStorage.setItem("nerv.aiFollow", aiFollow ? "1" : "0");
    }
  }, [aiFollow]);

  useEffect(() => {
    newProjectOpenRef.current = newProjectOpen;
  }, [newProjectOpen]);

  // Root headless operator supervision heartbeat (persists across reload & navigation).
  useOperatorSupervision(sessions, nodes, projects);

  useEffect(() => {
    if (consoleOpen) consoleRef.current?.focus();
  }, [consoleOpen, route]);

  const navigate = useCallback(
    (rawValue: string) => {
      let value = projectRoute(rawValue);
      if (value.startsWith("session/")) {
        const match = projectForSession(projects, value.slice(8));
        value = match ? `project/${match.id}` : "settings/diagnostics";
      }
      if (window.location.hash !== `#${value}`) {
        window.location.hash = value;
      }
      setRoute(value);
      if (value.startsWith("project/")) {
        setCurrentId(value.slice(8));
        setConsoleOpen(false);
      } else {
        setConsoleOpen(true);
      }
    },
    [projects],
  );

  useEffect(() => {
    navigateRef.current = navigate;
  }, [navigate]);

  const refresh = useCallback(async (signal?: AbortSignal) => {
    if (inFlightRef.current) return;
    inFlightRef.current = true;
    const seq = ++refreshSeqRef.current;
    try {
      const [r, n, s, p, w, focus] = await Promise.all([
        getRegistry(),
        getNodes(),
        listSessions(),
        listProjects(),
        listWorldInstances().catch(() => [] as WorldInstance[]),
        getUiFocus(signal).catch(() => null),
      ]);
      if (signal?.aborted || seq !== refreshSeqRef.current) return;
      setRegistry(r);
      setNodes(n);
      setSessions(s);
      setProjects(p);
      setWorldInstances(w);
      setError("");
      if (focus && typeof focus.seq === "number") {
        if (lastFocusSeqRef.current === null) {
          lastFocusSeqRef.current = focus.seq;
        } else if (focus.seq > lastFocusSeqRef.current) {
          lastFocusSeqRef.current = focus.seq;
          if (aiFollowRef.current && !newProjectOpenRef.current && !isInputFocused() && focus.route) {
            navigateRef.current(focus.route);
          }
        }
      }
    } catch (e) {
      if (!signal?.aborted && seq === refreshSeqRef.current) {
        setError((e as Error).message);
      }
    } finally {
      inFlightRef.current = false;
    }
  }, []);

  useEffect(() => {
    const restore = () => {
      const value = projectRoute(window.location.hash);
      if (window.location.hash !== `#${value}`) {
        window.history.replaceState(null, "", `#${value}`);
      }
      setRoute(value);
      if (value.startsWith("robots/")) {
        setShowroomRobot(value.slice(7));
      }
      if (value.startsWith("project/")) {
        setCurrentId(value.slice(8));
        setConsoleOpen(false);
      } else {
        setConsoleOpen(true);
      }
    };
    restore();
    window.addEventListener("hashchange", restore);

    let disposed = false;
    let timerId: number | null = null;
    let controller = new AbortController();

    getStatus()
      .then((st) => {
        if (disposed) return;
        if (st.version) setVersion(st.version);
        else setVersionError(true);
        if (st.mode) setHostMode(st.mode);
      })
      .catch(() => {
        if (!disposed) setVersionError(true);
      });

    const scheduleNext = () => {
      if (disposed || document.hidden) return;
      timerId = window.setTimeout(() => {
        void runCycle();
      }, POLL_NODES_MS);
    };

    const runCycle = async () => {
      if (disposed || document.hidden) return;
      controller = new AbortController();
      await refresh(controller.signal);
      scheduleNext();
    };

    const onVisibility = () => {
      if (disposed) return;
      if (document.hidden) {
        if (timerId !== null) {
          window.clearTimeout(timerId);
          timerId = null;
        }
        controller.abort();
      } else {
        if (timerId !== null) {
          window.clearTimeout(timerId);
          timerId = null;
        }
        void runCycle();
      }
    };

    document.addEventListener("visibilitychange", onVisibility);
    void runCycle();

    return () => {
      disposed = true;
      window.removeEventListener("hashchange", restore);
      document.removeEventListener("visibilitychange", onVisibility);
      if (timerId !== null) window.clearTimeout(timerId);
      controller.abort();
    };
  }, [refresh]);

  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape" && !newProjectOpen && currentId && consoleOpen) {
        navigate(`project/${currentId}`);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [currentId, consoleOpen, newProjectOpen, navigate]);

  const currentProject = projects.find((p) => p.id === currentId) || null;
  const activeSession =
    sessions.find((s) => s.id === currentProject?.active_run?.session_id) || null;
  const activeBodyNode =
    nodes.find(
      (n) =>
        n.key === `body:${activeSession?.body}` &&
        (n.meta.world || null) === (activeSession?.world || null),
    ) || null;

  const runningProjects = projects.filter(
    (p) =>
      p.active_run?.status === "running" ||
      sessions.some((s) => s.id === p.active_run?.session_id && s.status === "active"),
  );

  async function openProject(id: string) {
    try {
      await projectRequest(`projects/${encodeURIComponent(id)}/open`, "POST", {});
      navigate(`project/${id}`);
      void refresh();
    } catch (e) {
      setError((e as Error).message);
    }
  }

  function openNewProjectModal(preset?: NewProjectPreset) {
    setNewProjectPreset(preset || null);
    setNewProjectOpen(true);
  }

  function handleProjectUpdated(updated: Project) {
    setProjects((old) =>
      old.map((item) => (item.id === updated.id ? { ...item, ...updated } : item)),
    );
  }

  function handleSwitchModeProject(targetMode: "sim" | "real", robotName: string) {
    const existing = projects.find(
      (p) => isUserProject(p) && p.robot === robotName && p.mode === targetMode,
    );
    if (existing) {
      void openProject(existing.id);
      return;
    }
    const compatSim =
      targetMode === "sim"
        ? registry?.worlds.find(
            (w) =>
              w.kind === "sim" &&
              registry.matrix.some((m) => m.body === robotName && m.world === w.name && m.ok),
          )?.name
        : "real-world";
    openNewProjectModal({ robot: robotName, world: compatSim });
  }

  const topSection = route.startsWith("project/") ? "projects" : route;
  const isSettingsActive = topSection.startsWith("settings/");
  const activeRobotFromRoute = topSection.startsWith("robots/")
    ? topSection.slice(7)
    : showroomRobot;

  return (
    <main className="project-shell">
      {/* Visual emergency-stop banner only for non-focused active robots (zero duplicate E-STOP bars). */}
      <GlobalTaskBar
        sessions={sessions}
        navigate={navigate}
        focusedSessionId={consoleOpen ? null : activeSession?.id ?? null}
      />

      {error && (
        <p role="alert" className="error-text project-error">
          {t("Unable to refresh local state. Check the NERV service.")} {error}
        </p>
      )}

      {currentProject && (
        <Workbench
          inactive={consoleOpen}
          key={currentProject.id}
          project={currentProject}
          session={activeSession}
          nodes={nodes}
          registry={registry}
          projects={projects}
          worldInstances={worldInstances}
          refresh={() => void refresh()}
          onConsole={() => navigate("projects")}
          onNavigate={navigate}
          onConfigureHardware={(robotName) => {
            setShowroomRobot(robotName);
            navigate(`robots/${encodeURIComponent(robotName)}`);
          }}
          onSwitchModeProject={handleSwitchModeProject}
          onProjectChanged={handleProjectUpdated}
        />
      )}

      {!currentProject && !consoleOpen && (
        <div className="project-standby">
          <h1>{t("Project unavailable")}</h1>
          <button className="nerv-control action" onClick={() => navigate("projects")}>
            {t("Open console")}
          </button>
        </div>
      )}

      {consoleOpen && (
        <section
          ref={consoleRef}
          tabIndex={-1}
          className={`project-console ${currentProject ? "project-console-overlay" : ""}`}
          aria-label={t("Console")}
        >
          <header className="console-header">
            <button
              className="console-brand"
              onClick={() => navigate("home")}
              aria-label="NERV"
            >
              <img src="/brand/nerv-mark-dark.png" alt="" />
              <span>NERV</span>
              {hostMode === "dev" && (
                <span className="console-dev-badge">dev</span>
              )}
            </button>

            <nav aria-label={t("Primary navigation")}>
              {PRIMARY_TABS.map((tab) => {
                const isCurrent =
                  topSection === tab.id || topSection.startsWith(`${tab.match}/`);
                return (
                  <button
                    key={tab.id}
                    className="console-nav-btn"
                    aria-current={isCurrent ? "page" : undefined}
                    onClick={() => navigate(tab.id)}
                  >
                    {t(tab.label)}
                  </button>
                );
              })}
            </nav>

            <div className="console-header-actions">
              {runningProjects.length > 0 && (
                <button
                  className="nerv-control running-jump-pill"
                  onClick={() => openProject(runningProjects[0].id)}
                  title={t("Return to running project")}
                >
                  <span className="live-dot-emerald" />
                  <span className="truncate max-w-[140px]">
                    {runningProjects[0].name}
                  </span>
                  {runningProjects.length > 1 && (
                    <span className="text-[11px] opacity-80">
                      +{runningProjects.length - 1}
                    </span>
                  )}
                </button>
              )}

              {currentProject && !runningProjects.some((p) => p.id === currentProject.id) && (
                <button
                  className="nerv-control action action-sm"
                  onClick={() => navigate(`project/${currentProject.id}`)}
                >
                  {t("Return to world")}
                </button>
              )}

              <button
                type="button"
                className={`nerv-control ai-follow-pill ${aiFollow ? "ai-follow-pill-on" : ""}`}
                aria-pressed={aiFollow}
                title={t("Allow Workspace MCP / CLI nerv_ui_focus to guide this display")}
                onClick={() => setAiFollow((v) => !v)}
              >
                <span
                  className={`status-dot ${aiFollow ? "status-dot-live" : "status-dot-neutral"}`}
                  aria-hidden="true"
                />
                <span>{t("AI Follow")}</span>
              </button>

              <HeaderQuickPreferences />

              <button
                className={`nerv-control icon-button ${isSettingsActive ? "nerv-selected" : ""}`}
                aria-label={t("Settings")}
                aria-current={isSettingsActive ? "page" : undefined}
                title={t("Settings")}
                onClick={() => navigate("settings/general")}
              >
                <NavigationIcon name="settings" />
              </button>
            </div>
          </header>

          <div className="console-scroll">
            {topSection === "home" && (
              <HomePage
                registry={registry}
                projects={projects}
                worldInstances={worldInstances}
                sessions={sessions}
                onNavigate={navigate}
                onOpenProject={openProject}
                onNewProject={openNewProjectModal}
                onRefresh={() => void refresh()}
              />
            )}

            {topSection === "projects" && (
              <ProjectsPage
                projects={projects}
                registry={registry}
                sessions={sessions}
                worldInstances={worldInstances}
                onOpenProject={openProject}
                onNewProject={() => openNewProjectModal()}
                onRefresh={() => void refresh()}
                onNavigate={navigate}
              />
            )}

            {(topSection === "robots" || topSection.startsWith("robots/")) && (
              <RobotShowroomPage
                registry={registry}
                hostMode={hostMode}
                selectedRobot={activeRobotFromRoute}
                onSelectRobot={(name) => {
                  setShowroomRobot(name);
                  navigate(`robots/${encodeURIComponent(name)}`);
                }}
                onNewProject={openNewProjectModal}
                onNavigate={navigate}
                onChanged={() => void refresh()}
              />
            )}

            {(topSection === "worlds" || topSection.startsWith("worlds/")) && (
              <WorldsPage
                registry={registry}
                projects={projects}
                worldInstances={worldInstances}
                hostMode={hostMode}
                selectedWorldName={
                  topSection.startsWith("worlds/") ? topSection.slice(7) : ""
                }
                onNewProject={openNewProjectModal}
                onOpenProject={openProject}
                onSelectRobot={(bodyName) => {
                  setShowroomRobot(bodyName);
                  navigate(`robots/${encodeURIComponent(bodyName)}`);
                }}
                onNavigate={navigate}
                onRefresh={() => void refresh()}
              />
            )}

            {(topSection === "orchestrator" || topSection === "orchestrator/harness") && (
              <OrchestratorPage
                registry={registry}
                projects={projects}
                worldInstances={worldInstances}
                sessions={sessions}
                hostMode={hostMode}
                section={topSection === "orchestrator/harness" ? "harness" : "mcp"}
                onNavigate={navigate}
                onRefresh={() => void refresh()}
              />
            )}

            {topSection === "for-ai" && (
              <ForAiPage
                registry={registry}
                hostMode={hostMode}
                aiFollow={aiFollow}
                onToggleAiFollow={() => setAiFollow((v) => !v)}
                onNavigate={navigate}
              />
            )}

            {topSection.startsWith("library/") && (
              <LibraryPage
                section={topSection.slice(8)}
                hostMode={hostMode}
                navigate={navigate}
                onChanged={() => void refresh()}
              />
            )}

            {isSettingsActive && (
              <SettingsPage
                section={topSection.slice(9)}
                registry={registry}
                session={activeSession}
                bodyNode={activeBodyNode}
                version={version}
                hostMode={hostMode}
                versionError={versionError}
                navigate={navigate}
                onChanged={() => void refresh()}
              />
            )}
          </div>
        </section>
      )}

      <NewProjectModal
        open={newProjectOpen}
        registry={registry}
        preset={newProjectPreset}
        onClose={() => setNewProjectOpen(false)}
        onNavigate={navigate}
        onCreated={(created, shouldOpen) => {
          setProjects((old) => [...old.filter((p) => p.id !== created.id), created]);
          void refresh();
          if (shouldOpen) {
            void openProject(created.id);
          } else {
            navigate("projects");
          }
        }}
      />
    </main>
  );
}
