"use client";
import { useCallback, useEffect, useRef, useState } from "react";
import {
  getNodes,
  getRegistry,
  getStatus,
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
import NavigationIcon, { type NavigationIconName } from "@/components/NavigationIcon";
import GlobalTaskBar from "@/components/GlobalTaskBar";
import HomePage from "@/components/HomePage";
import ProjectsPage from "@/components/ProjectsPage";
import RobotShowroomPage from "@/components/RobotShowroomPage";
import WorldsPage from "@/components/WorldsPage";
import OrchestratorPage from "@/components/OrchestratorPage";
import AgentConnections from "@/components/AgentConnections";
import LibraryPage from "@/components/LibraryPage";
import SettingsPage from "@/components/SettingsPage";
import Workbench from "@/components/Workbench";
import NewProjectModal, { type NewProjectPreset } from "@/components/NewProjectModal";

const PRIMARY_TABS: readonly { id: string; match: string; label: string; icon: NavigationIconName }[] = [
  { id: "home", match: "home", label: "Home", icon: "home" },
  { id: "projects", match: "projects", label: "Projects", icon: "console" },
  { id: "robots", match: "robots", label: "Robots", icon: "robot" },
  { id: "worlds", match: "worlds", label: "Worlds", icon: "world" },
  { id: "orchestrator", match: "orchestrator", label: "Orchestrator", icon: "orchestrator" },
  { id: "agents", match: "agents", label: "Agents", icon: "agents" },
  { id: "library/policies", match: "library", label: "Library", icon: "library" },
];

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

  // Root headless operator supervision heartbeat (persists across reload & navigation).
  useOperatorSupervision(sessions, nodes, projects);

  useEffect(() => {
    if (consoleOpen) consoleRef.current?.focus();
  }, [consoleOpen, route]);

  const refresh = useCallback(async () => {
    try {
      const [r, n, s, p, w] = await Promise.all([
        getRegistry(),
        getNodes(),
        listSessions(),
        listProjects(),
        listWorldInstances().catch(() => [] as WorldInstance[]),
      ]);
      setRegistry(r);
      setNodes(n);
      setSessions(s);
      setProjects(p);
      setWorldInstances(w);
      setError("");
    } catch (e) {
      setError((e as Error).message);
    }
  }, []);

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
    const restore = () => {
      const value = projectRoute(window.location.hash);
      if (window.location.hash !== `#${value}`) {
        window.history.replaceState(null, "", `#${value}`);
      }
      setRoute(value);
      if (value.startsWith("project/")) {
        setCurrentId(value.slice(8));
        setConsoleOpen(false);
      } else {
        setConsoleOpen(true);
      }
    };
    restore();
    window.addEventListener("hashchange", restore);
    refresh();
    getStatus()
      .then((st) => {
        if (st.version) setVersion(st.version);
        else setVersionError(true);
        if (st.mode) setHostMode(st.mode);
      })
      .catch(() => setVersionError(true));
    const timer = setInterval(refresh, POLL_NODES_MS);
    return () => {
      window.removeEventListener("hashchange", restore);
      clearInterval(timer);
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
      refresh();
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
          refresh={refresh}
          onConsole={() => navigate("projects")}
          onNavigate={navigate}
          onConfigureHardware={(robotName) => {
            setShowroomRobot(robotName);
            navigate("robots");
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
              className="nerv-control console-brand"
              onClick={() => navigate("home")}
              aria-label="NERV"
            >
              <img src="/brand/nerv-mark-dark.png" alt="" />
              <span>NERV</span>
              {hostMode === "dev" && (
                <span className="state-pill state-pill-warn text-[10px] tracking-normal">
                  dev
                </span>
              )}
            </button>

            <nav aria-label={t("Primary navigation")}>
              {PRIMARY_TABS.map((tab) => {
                const isCurrent =
                  topSection === tab.id || topSection.startsWith(`${tab.match}/`);
                return (
                  <button
                    key={tab.id}
                    className="nerv-control console-nav-btn"
                    aria-current={isCurrent ? "page" : undefined}
                    onClick={() => navigate(tab.id)}
                  >
                    <NavigationIcon name={tab.icon} className="h-4 w-4" />
                    <span>{t(tab.label)}</span>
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
                onRefresh={refresh}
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
                onRefresh={refresh}
                onNavigate={navigate}
              />
            )}

            {topSection === "robots" && (
              <RobotShowroomPage
                registry={registry}
                selectedRobot={showroomRobot}
                onSelectRobot={setShowroomRobot}
                onNewProject={openNewProjectModal}
                onNavigate={navigate}
                onChanged={refresh}
              />
            )}

            {(topSection === "worlds" || topSection.startsWith("worlds/")) && (
              <WorldsPage
                registry={registry}
                projects={projects}
                worldInstances={worldInstances}
                selectedWorldName={
                  topSection.startsWith("worlds/") ? topSection.slice(7) : ""
                }
                onNewProject={openNewProjectModal}
                onOpenProject={openProject}
                onSelectRobot={(bodyName) => {
                  setShowroomRobot(bodyName);
                  navigate("robots");
                }}
                onNavigate={navigate}
                onRefresh={refresh}
              />
            )}

            {topSection === "orchestrator" && (
              <OrchestratorPage
                registry={registry}
                projects={projects}
                worldInstances={worldInstances}
                sessions={sessions}
                hostMode={hostMode}
                onNavigate={navigate}
                onRefresh={refresh}
              />
            )}

            {topSection === "agents" && (
              <AgentConnections
                projects={projects}
                registry={registry}
                onNavigate={navigate}
              />
            )}

            {topSection.startsWith("library/") && (
              <LibraryPage
                section={topSection.slice(8)}
                navigate={navigate}
                onChanged={refresh}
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
                onChanged={refresh}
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
          refresh();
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
