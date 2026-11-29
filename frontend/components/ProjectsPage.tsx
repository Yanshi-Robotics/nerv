"use client";
import { useMemo, useState } from "react";
import {
  apiErrorCode,
  localizedField,
  type Registry,
  type SessionSummary,
} from "@/lib/api";
import {
  deleteProject,
  getProject,
  isAgentAllocatedProject,
  isUserProject,
  launchProject,
  projectDate,
  projectRequest,
  type Project,
  type ProjectRun,
  type WorldInstance,
} from "@/lib/projects";
import { extractConflictWorldId, localizeError } from "@/lib/workbench";
import { useI18n } from "@/lib/i18n";
import NavigationIcon from "./NavigationIcon";

type ModeFilter = "all" | "running" | "real" | "sim";
type SortBy = "recent" | "name";

function projectTimestamp(p: Project): number {
  const d =
    projectDate(p.last_opened_at) ||
    projectDate(p.updated_at) ||
    projectDate(p.created_at);
  return d ? d.getTime() : 0;
}

export default function ProjectsPage({
  projects,
  registry,
  sessions,
  worldInstances = [],
  onOpenProject,
  onNewProject,
  onRefresh,
  onNavigate,
}: {
  projects: Project[];
  registry: Registry | null;
  sessions: SessionSummary[];
  worldInstances?: WorldInstance[];
  onOpenProject: (id: string) => void;
  onNewProject: () => void;
  onRefresh: () => void;
  onNavigate: (route: string) => void;
}) {
  const { t, lang } = useI18n();
  const [search, setSearch] = useState("");
  const [modeFilter, setModeFilter] = useState<ModeFilter>("all");
  const [robotFilter, setRobotFilter] = useState("");
  const [sortBy, setSortBy] = useState<SortBy>("recent");
  const [viewMode, setViewMode] = useState<"grid" | "list">("grid");
  const [showAgentInstances, setShowAgentInstances] = useState(false);

  const [renamingId, setRenamingId] = useState<string | null>(null);
  const [renameText, setRenameText] = useState("");
  const [busyId, setBusyId] = useState<string | null>(null);
  const [error, setError] = useState("");
  const [conflictWorldId, setConflictWorldId] = useState<string | null>(null);
  const [runsByProject, setRunsByProject] = useState<Record<string, ProjectRun[]>>({});
  const [expandedRuns, setExpandedRuns] = useState<Record<string, boolean>>({});

  const agentAllocatedCount = useMemo(
    () => projects.filter(isAgentAllocatedProject).length,
    [projects],
  );

  const isRunning = (project: Project) =>
    project.active_run?.status === "running" ||
    sessions.some((s) => s.id === project.active_run?.session_id && s.status === "active");

  const filtered = useMemo(() => {
    const q = search.trim().toLowerCase();
    return projects
      .filter((p) => {
        if (p.origin === "internal_template") return false;
        if (!showAgentInstances && !isUserProject(p)) return false;
        if (modeFilter === "running" && !isRunning(p)) return false;
        if (modeFilter === "real" && p.mode !== "real") return false;
        if (modeFilter === "sim" && p.mode !== "sim") return false;
        if (robotFilter && p.robot !== robotFilter) return false;
        if (!q) return true;
        const bodyLabel = registry?.bodies.find((b) => b.name === p.robot)?.label || "";
        const worldSpec =
          p.mode === "real"
            ? registry?.worlds.find((w) => w.kind === "real")
            : registry?.worlds.find((w) => w.name === p.world);
        const worldLabel = localizedField(lang, worldSpec?.label, worldSpec?.label_zh);
        const modeText = p.mode === "real" ? `${t("Real World")} real-world real` : t("Simulation");
        return (
          p.name.toLowerCase().includes(q) ||
          p.robot.toLowerCase().includes(q) ||
          bodyLabel.toLowerCase().includes(q) ||
          (p.world || "").toLowerCase().includes(q) ||
          worldLabel.toLowerCase().includes(q) ||
          modeText.toLowerCase().includes(q)
        );
      })
      .sort((a, b) =>
        sortBy === "name"
          ? a.name.localeCompare(b.name)
          : projectTimestamp(b) - projectTimestamp(a),
      );
  }, [projects, showAgentInstances, modeFilter, robotFilter, search, sortBy, registry, lang, sessions]);

  async function handleLaunch(project: Project) {
    if (isRunning(project) || project.mode === "real") {
      onOpenProject(project.id);
      return;
    }
    setBusyId(project.id);
    setError("");
    setConflictWorldId(null);
    try {
      await launchProject(project.id);
      onRefresh();
      onOpenProject(project.id);
    } catch (e) {
      const code = apiErrorCode(e);
      if (code === "hardware_connect_required") {
        onOpenProject(project.id);
      } else {
        if (code === "single_active_world_conflict") {
          setConflictWorldId(extractConflictWorldId(e));
        }
        setError(localizeError(e, t));
      }
    } finally {
      setBusyId(null);
    }
  }

  async function handleRename(project: Project) {
    const trimmed = renameText.trim();
    if (!trimmed || trimmed === project.name) {
      setRenamingId(null);
      return;
    }
    setBusyId(project.id);
    setError("");
    try {
      await projectRequest(`projects/${encodeURIComponent(project.id)}`, "PATCH", {
        name: trimmed,
        expected_revision: project.revision,
      });
      setRenamingId(null);
      onRefresh();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusyId(null);
    }
  }

  async function handleDelete(project: Project) {
    if (
      !window.confirm(
        t("Delete project \"{name}\"? Active runs must be stopped first.", { name: project.name }),
      )
    ) {
      return;
    }
    setBusyId(project.id);
    setError("");
    try {
      await deleteProject(project.id);
      onRefresh();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusyId(null);
    }
  }

  async function toggleRunHistory(project: Project) {
    const next = !expandedRuns[project.id];
    setExpandedRuns((prev) => ({ ...prev, [project.id]: next }));
    if (next && !runsByProject[project.id]) {
      try {
        const detail = await getProject(project.id);
        setRunsByProject((prev) => ({ ...prev, [project.id]: detail.runs || [] }));
      } catch (e) {
        setError((e as Error).message);
      }
    }
  }

  return (
    <div className="console-page space-y-6">
      <header className="console-page-header">
        <div>
          <h1>{t("Projects")}</h1>
          <p className="muted">
            {t("All saved robot × world configurations, active runs, and execution history.")}
          </p>
        </div>
        <button className="nerv-control nerv-primary action" onClick={onNewProject}>
          <NavigationIcon name="plus" />
          {t("New project")}
        </button>
      </header>

      {/* Filter & Search Toolbar */}
      <div className="filter-toolbar">
        <input
          type="search"
          className="nerv-input filter-search"
          value={search}
          onChange={(e) => setSearch(e.target.value)}
          placeholder={t("Search projects, robots, or maps…")}
          aria-label={t("Search projects")}
        />
        <div className="filter-pill-group" role="group" aria-label={t("Filter by mode")}>
          {(
            [
              ["all", "All"],
              ["running", "Running"],
              ["real", "Real World"],
              ["sim", "Simulation"],
            ] as const
          ).map(([id, label]) => (
            <button
              key={id}
              type="button"
              className={`nerv-control filter-pill ${modeFilter === id ? "nerv-selected" : ""}`}
              onClick={() => setModeFilter(id)}
            >
              {t(label)}
            </button>
          ))}
        </div>

        <select
          className="nerv-input filter-select"
          value={robotFilter}
          onChange={(e) => setRobotFilter(e.target.value)}
          aria-label={t("Filter by robot")}
        >
          <option value="">{t("All robots")}</option>
          {(registry?.bodies || []).map((b) => (
            <option key={b.name} value={b.name}>
              {b.label || b.name}
            </option>
          ))}
        </select>

        <select
          className="nerv-input filter-select"
          value={sortBy}
          onChange={(e) => setSortBy(e.target.value as SortBy)}
          aria-label={t("Sort projects")}
        >
          <option value="recent">{t("Recently active")}</option>
          <option value="name">{t("Name (A–Z)")}</option>
        </select>

        <div className="flex items-center gap-2 ml-auto">
          {agentAllocatedCount > 0 && (
            <label className="flex items-center gap-2 text-xs text-neutral-400 cursor-pointer whitespace-nowrap">
              <input
                type="checkbox"
                checked={showAgentInstances}
                onChange={(e) => setShowAgentInstances(e.target.checked)}
              />
              {t("Show Agent-allocated instances ({count})", { count: agentAllocatedCount })}
            </label>
          )}
          <div className="filter-pill-group">
            <button
              type="button"
              className={`nerv-control filter-pill ${viewMode === "grid" ? "nerv-selected" : ""}`}
              onClick={() => setViewMode("grid")}
            >
              {t("Cards")}
            </button>
            <button
              type="button"
              className={`nerv-control filter-pill ${viewMode === "list" ? "nerv-selected" : ""}`}
              onClick={() => setViewMode("list")}
            >
              {t("List")}
            </button>
          </div>
        </div>
      </div>

      {error && (
        <div
          role="alert"
          className={
            conflictWorldId !== null
              ? "state-banner state-banner-warn flex flex-wrap items-center justify-between gap-3 text-xs"
              : ""
          }
        >
          <p className={conflictWorldId !== null ? "min-w-0 flex-1" : "error-text"}>{error}</p>
          {conflictWorldId !== null && (
            <div className="flex shrink-0 flex-wrap gap-2">
              {(() => {
                const active = worldInstances.find((w) => w.world_instance_id === conflictWorldId);
                const member = active?.roster[0];
                return member ? (
                  <button
                    type="button"
                    className="nerv-control nerv-primary action action-xs"
                    onClick={() => onOpenProject(member.project_id)}
                  >
                    {t("Open Running World")}
                  </button>
                ) : null;
              })()}
              <button
                type="button"
                className="nerv-control action action-xs"
                onClick={() => onNavigate("worlds")}
              >
                {t("Manage Worlds")}
              </button>
            </div>
          )}
        </div>
      )}

      {filtered.length === 0 ? (
        <div className="project-empty">
          <NavigationIcon name="console" />
          <h2>{t("No matching projects")}</h2>
          <p>
            {projects.filter(isUserProject).length === 0
              ? t("Create a project to pair any robot with Real World or a simulated map.")
              : t("Try clearing your search or switching the active filter.")}
          </p>
          <button className="nerv-control nerv-primary action" onClick={onNewProject}>
            {t("New project")}
          </button>
        </div>
      ) : (
        <div className={viewMode === "grid" ? "project-cards-grid" : "space-y-3"}>
          {filtered.map((project) => {
            const body = registry?.bodies.find((b) => b.name === project.robot);
            const worldSpec =
              project.mode === "real"
                ? registry?.worlds.find((w) => w.kind === "real")
                : registry?.worlds.find((w) => w.name === project.world);
            const running = isRunning(project);
            const isReal = project.mode === "real";
            const isAgent = isAgentAllocatedProject(project);
            const coverUrl =
              worldSpec?.cover || (isReal ? "/worlds/real-world/cover.webp" : "");
            const updatedAt = projectDate(
              project.last_opened_at || project.updated_at || project.created_at,
            );
            const runs = runsByProject[project.id];

            return (
              <article
                key={project.id}
                className={viewMode === "grid" ? "visual-project-card" : "project-list-card"}
              >
                {viewMode === "grid" && (
                  <div
                    className="visual-project-banner"
                    onClick={() => onOpenProject(project.id)}
                    role="button"
                    tabIndex={0}
                    onKeyDown={(e) => {
                      if (e.key === "Enter" || e.key === " ") onOpenProject(project.id);
                    }}
                  >
                    {coverUrl ? (
                      <img
                        src={coverUrl}
                        alt={localizedField(lang, worldSpec?.label, worldSpec?.label_zh) || project.name}
                      />
                    ) : (
                      <div className="visual-project-banner-fallback">
                        <NavigationIcon name="world" />
                      </div>
                    )}
                    <div className="visual-project-scrim" />
                    <span
                      className={`state-pill visual-project-status ${
                        running ? "state-pill-live" : "state-pill-neutral"
                      }`}
                    >
                      {running ? `● ${t("Running")}` : t("Standby")}
                    </span>
                    {body?.preview?.poster && (
                      <div className="visual-project-robot-badge">
                        <img src={body.preview.poster} alt={body.label} />
                      </div>
                    )}
                  </div>
                )}

                <div className="visual-project-body flex-1">
                  <div className="flex items-start justify-between gap-2">
                    <div className="min-w-0 flex-1">
                      {renamingId === project.id ? (
                        <form
                          className="flex gap-2"
                          onSubmit={(e) => {
                            e.preventDefault();
                            void handleRename(project);
                          }}
                        >
                          <input
                            className="nerv-input min-h-0 py-1 text-sm"
                            value={renameText}
                            maxLength={120}
                            autoFocus
                            onChange={(e) => setRenameText(e.target.value)}
                          />
                          <button
                            type="submit"
                            className="nerv-control nerv-primary action action-sm"
                            disabled={busyId === project.id}
                          >
                            {t("Save")}
                          </button>
                          <button
                            type="button"
                            className="nerv-control action action-sm"
                            onClick={() => setRenamingId(null)}
                          >
                            {t("Cancel")}
                          </button>
                        </form>
                      ) : (
                        <h3 className="truncate text-base font-semibold">{project.name}</h3>
                      )}

                      <div className="mt-2 flex flex-wrap items-center gap-1.5">
                        {viewMode === "list" && (
                          <span
                            className={`state-pill ${
                              running ? "state-pill-live" : "state-pill-neutral"
                            }`}
                          >
                            {running ? `● ${t("Running")}` : t("Standby")}
                          </span>
                        )}
                        <span className="state-pill state-pill-neutral">
                          {body?.label?.split("(")[0].trim() || project.robot}
                        </span>
                        <span
                          className={`state-pill ${
                            isReal ? "state-pill-real" : "state-pill-sim"
                          }`}
                        >
                          {isReal
                            ? t("Real World")
                            : localizedField(lang, worldSpec?.label, worldSpec?.label_zh) ||
                              project.world ||
                              t("Simulation")}
                        </span>
                        {isAgent && (
                          <span className="state-pill state-pill-agent">{t("Agent")}</span>
                        )}
                      </div>
                    </div>

                    {viewMode === "list" && updatedAt && (
                      <span className="text-xs text-neutral-400 whitespace-nowrap">
                        {updatedAt.toLocaleString()}
                      </span>
                    )}
                  </div>

                  <div className="mt-4 flex flex-wrap items-center justify-between gap-2 pt-3 border-t border-neutral-800">
                    <div className="flex flex-wrap gap-1.5">
                      <button
                        className="nerv-control text-xs underline px-1.5 py-1"
                        onClick={() => toggleRunHistory(project)}
                      >
                        {expandedRuns[project.id] ? t("Hide history") : t("Run history")}
                      </button>
                      <button
                        className="nerv-control text-xs underline px-1.5 py-1"
                        onClick={() => {
                          setRenamingId(project.id);
                          setRenameText(project.name);
                        }}
                      >
                        {t("Rename")}
                      </button>
                      <button
                        className="nerv-control nerv-danger-quiet text-xs underline px-1.5 py-1"
                        disabled={busyId === project.id || running}
                        title={running ? t("Stop the active run before deleting") : t("Delete")}
                        onClick={() => handleDelete(project)}
                      >
                        {t("Delete")}
                      </button>
                    </div>
                    <div className="flex gap-2">
                      <button
                        className="nerv-control action action-sm"
                        onClick={() => onOpenProject(project.id)}
                      >
                        {t("Open")}
                      </button>
                      <button
                        className="nerv-control nerv-primary action action-sm"
                        disabled={busyId === project.id}
                        onClick={() => handleLaunch(project)}
                      >
                        {busyId === project.id
                          ? t("Launching…")
                          : running
                            ? t("Enter Workbench")
                            : isReal
                              ? t("Connect")
                              : t("Launch")}
                      </button>
                    </div>
                  </div>

                  {expandedRuns[project.id] && (
                    <div className="mt-3 rounded-lg border border-neutral-800 bg-neutral-950/60 p-3 text-xs space-y-1.5">
                      {!runs ? (
                        <p className="text-neutral-400">{t("Loading history…")}</p>
                      ) : runs.length === 0 ? (
                        <p className="text-neutral-400">{t("No runs recorded yet.")}</p>
                      ) : (
                        runs.slice(0, 6).map((run) => (
                          <div
                            key={run.id}
                            className="flex flex-wrap items-center justify-between gap-2 border-b border-neutral-800/70 pb-1 last:border-0"
                          >
                            <span className="font-mono text-[11px] text-neutral-400">
                              {projectDate(run.created_at)?.toLocaleString() || run.id}
                            </span>
                            <span className="font-medium">{t(run.status)}</span>
                            {run.reason && (
                              <span className="text-neutral-400 truncate max-w-[200px]">
                                {run.reason}
                              </span>
                            )}
                          </div>
                        ))
                      )}
                      <button
                        className="nerv-control text-xs underline pt-1"
                        onClick={() => onNavigate("settings/diagnostics")}
                      >
                        {t("Open full diagnostics & logs")} →
                      </button>
                    </div>
                  )}
                </div>
              </article>
            );
          })}
        </div>
      )}
    </div>
  );
}
