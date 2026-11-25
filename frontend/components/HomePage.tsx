"use client";
import { useMemo, useState } from "react";
import {
  apiErrorCode,
  localizedField,
  type Registry,
  type SessionSummary,
} from "@/lib/api";
import {
  isUserProject,
  launchProject,
  projectDate,
  type Project,
  type ProjectApiError,
  type WorldInstance,
} from "@/lib/projects";
import { localizeError } from "@/lib/workbench";
import { useI18n } from "@/lib/i18n";
import NavigationIcon from "./NavigationIcon";
import type { NewProjectPreset } from "./NewProjectModal";

function projectSortTime(p: Project): number {
  const d =
    projectDate(p.last_opened_at) ||
    projectDate(p.updated_at) ||
    projectDate(p.created_at);
  return d ? d.getTime() : 0;
}

export default function HomePage({
  registry,
  projects,
  worldInstances,
  sessions,
  onNavigate,
  onOpenProject,
  onNewProject,
  onRefresh,
}: {
  registry: Registry | null;
  projects: Project[];
  worldInstances: WorldInstance[];
  sessions: SessionSummary[];
  onNavigate: (route: string) => void;
  onOpenProject: (id: string) => void;
  onNewProject: (preset?: NewProjectPreset) => void;
  onRefresh: () => void;
}) {
  const { t, lang } = useI18n();
  const [launchingId, setLaunchingId] = useState<string | null>(null);
  const [error, setError] = useState("");
  const [conflictWorldId, setConflictWorldId] = useState<string | null>(null);

  const userProjects = useMemo(
    () => projects.filter(isUserProject).sort((a, b) => projectSortTime(b) - projectSortTime(a)),
    [projects],
  );
  const latestThree = userProjects.slice(0, 3);
  const activeWorlds = worldInstances.filter((w) =>
    ["preparing", "ready", "changing"].includes(w.status),
  );

  // Build up to 3 starter presets strictly from currently registered & compatible robot × world pairs.
  const starterPresets = useMemo(() => {
    if (!registry) return [];
    const picks: { title: string; robot: string; world: string; cover?: string; poster?: string; isReal: boolean }[] = [];
    const preferredPairs: [string, string][] = [
      ["arm-lerobot-so101", "so101-hanoi-five"],
      ["mobile-lekiwi", "city-sandbox"],
      ["humanoid-unitree-g1", "apt"],
      ["arm-lerobot-so101", "real-world"],
    ];
    for (const [bName, wName] of preferredPairs) {
      if (picks.length >= 3) break;
      const ok = registry.matrix.some((m) => m.body === bName && m.world === wName && m.ok);
      if (!ok) continue;
      const body = registry.bodies.find((b) => b.name === bName);
      const world = registry.worlds.find((w) => w.name === wName);
      if (!body || !world) continue;
      picks.push({
        title: `${body.label.split("(")[0].trim()} · ${localizedField(lang, world.label, world.label_zh)}`,
        robot: body.name,
        world: world.name,
        cover: world.cover,
        poster: body.preview?.poster,
        isReal: world.kind === "real",
      });
    }
    if (picks.length < 3) {
      for (const cell of registry.matrix) {
        if (picks.length >= 3) break;
        if (!cell.ok) continue;
        if (picks.some((p) => p.robot === cell.body && p.world === cell.world)) continue;
        const body = registry.bodies.find((b) => b.name === cell.body);
        const world = registry.worlds.find((w) => w.name === cell.world);
        if (!body || !world) continue;
        picks.push({
          title: `${body.label.split("(")[0].trim()} · ${localizedField(lang, world.label, world.label_zh)}`,
          robot: body.name,
          world: world.name,
          cover: world.cover,
          poster: body.preview?.poster,
          isReal: world.kind === "real",
        });
      }
    }
    return picks;
  }, [registry, lang]);

  async function handleCardPrimary(project: Project) {
    const isRunning =
      project.active_run?.status === "running" ||
      sessions.some((s) => s.id === project.active_run?.session_id && s.status === "active");
    if (isRunning || project.mode === "real") {
      onOpenProject(project.id);
      return;
    }
    setLaunchingId(project.id);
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
          const wid = (e as ProjectApiError)?.payload?.world_instance_id;
          setConflictWorldId(typeof wid === "string" ? wid : "");
        }
        setError(localizeError(e, t));
      }
    } finally {
      setLaunchingId(null);
    }
  }

  return (
    <div className="console-page space-y-10">
      {/* Hero */}
      <section className="home-hero">
        <div className="home-hero-copy">
          <div className="flex flex-wrap items-center gap-2">
            <span className="state-pill state-pill-sim">NERV Brain Core</span>
            <span className="state-pill state-pill-real">{t("Real World + Simulation")}</span>
          </div>
          <h1>{t("One console for real robots, simulated worlds, and external agents.")}</h1>
          <p className="muted max-w-2xl">
            {t(
              "Pair any registered robot with Real World or a live physics scene, supervise sensors and guardrails, and connect external MCP agents with zero vendor lock-in.",
            )}
          </p>
          <div className="flex flex-wrap gap-3 pt-2">
            <button
              className="nerv-control nerv-primary action"
              onClick={() => onNewProject()}
            >
              <NavigationIcon name="plus" />
              {t("New project")}
            </button>
            <button
              className="nerv-control action"
              onClick={() => onNavigate("robots")}
            >
              <NavigationIcon name="robot" />
              {t("Open 3D Showroom")}
            </button>
            <button
              className="nerv-control action"
              onClick={() => onNavigate("worlds")}
            >
              <NavigationIcon name="world" />
              {t("Explore Worlds")}
            </button>
            <button
              className="nerv-control action"
              onClick={() => onNavigate("agents")}
            >
              <NavigationIcon name="agents" />
              {t("Pair Agent")}
            </button>
          </div>
        </div>
      </section>

      {/* Running Worlds Quick Bar */}
      {activeWorlds.length > 0 && (
        <section className="running-worlds-strip" aria-label={t("Active worlds")}>
          <div className="flex items-center gap-2 text-xs font-semibold uppercase tracking-wider text-neutral-400">
            <span className="live-dot-emerald" />
            {t("Running worlds")} ({activeWorlds.length})
          </div>
          <div className="flex flex-wrap gap-2">
            {activeWorlds.map((w) => {
              const worldMeta = registry?.worlds.find((item) => item.name === w.world);
              const firstMember = w.roster[0];
              return (
                <button
                  key={w.world_instance_id}
                  className="nerv-control running-world-pill"
                  onClick={() =>
                    firstMember
                      ? onOpenProject(firstMember.project_id)
                      : onNavigate("worlds")
                  }
                >
                  <span className="live-dot-emerald" />
                  <span>
                    {localizedField(lang, worldMeta?.label || w.world, worldMeta?.label_zh)}
                  </span>
                  <span className="text-xs text-neutral-400">
                    · {w.roster.length} {t("robots")}
                  </span>
                </button>
              );
            })}
            <button
              className="nerv-control text-xs underline px-2"
              onClick={() => onNavigate("worlds")}
            >
              {t("Manage worlds")} →
            </button>
          </div>
        </section>
      )}

      {/* Latest 3 Projects */}
      <section className="space-y-4">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div>
            <h2 className="section-title">{t("Recent projects")}</h2>
            <p className="muted text-xs">
              {t("Jump straight back into your latest robot × world setups.")}
            </p>
          </div>
          <button
            className="nerv-control action"
            onClick={() => onNavigate("projects")}
          >
            {t("View all projects")} ({userProjects.length}) →
          </button>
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
                  const active = worldInstances.find(
                    (w) => w.world_instance_id === conflictWorldId,
                  );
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

        {latestThree.length > 0 ? (
          <div className="project-cards-grid">
            {latestThree.map((project) => {
              const body = registry?.bodies.find((b) => b.name === project.robot);
              const worldSpec =
                project.mode === "real"
                  ? registry?.worlds.find((w) => w.kind === "real")
                  : registry?.worlds.find((w) => w.name === project.world);
              const isRunning =
                project.active_run?.status === "running" ||
                sessions.some(
                  (s) => s.id === project.active_run?.session_id && s.status === "active",
                );
              const isReal = project.mode === "real";
              const coverUrl =
                worldSpec?.cover || (isReal ? "/worlds/real-world/cover.webp" : "");
              const updatedAt = projectDate(
                project.last_opened_at || project.updated_at || project.created_at,
              );

              return (
                <article key={project.id} className="visual-project-card">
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
                        isRunning ? "state-pill-live" : "state-pill-neutral"
                      }`}
                    >
                      {isRunning ? `● ${t("Running")}` : t("Standby")}
                    </span>
                    {body?.preview?.poster && (
                      <div className="visual-project-robot-badge" title={body.label}>
                        <img src={body.preview.poster} alt={body.label} />
                      </div>
                    )}
                  </div>

                  <div className="visual-project-body">
                    <div className="min-w-0">
                      <h3 className="truncate text-base font-semibold">{project.name}</h3>
                      <div className="mt-2 flex flex-wrap items-center gap-1.5">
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
                      </div>
                    </div>

                    <div className="mt-4 flex items-center justify-between gap-2 pt-3 border-t border-neutral-800">
                      <span className="text-xs text-neutral-400">
                        {updatedAt ? updatedAt.toLocaleDateString() : "—"}
                      </span>
                      <div className="flex gap-2">
                        <button
                          className="nerv-control action action-sm"
                          onClick={() => onOpenProject(project.id)}
                        >
                          {t("Open")}
                        </button>
                        <button
                          className="nerv-control nerv-primary action action-sm"
                          disabled={launchingId === project.id}
                          onClick={() => handleCardPrimary(project)}
                        >
                          {launchingId === project.id
                            ? t("Launching…")
                            : isRunning
                              ? t("Enter Workbench")
                              : isReal
                                ? t("Connect")
                                : t("Launch")}
                        </button>
                      </div>
                    </div>
                  </div>
                </article>
              );
            })}
          </div>
        ) : (
          <div className="starter-empty-panel">
            <div className="space-y-1">
              <h3>{t("Start your first robot × world project")}</h3>
              <p className="muted">
                {t("Choose a ready-to-run starter combination below or configure your own.")}
              </p>
            </div>
            <div className="project-cards-grid mt-4">
              {starterPresets.map((preset) => (
                <button
                  key={`${preset.robot}:${preset.world}`}
                  type="button"
                  className="visual-project-card text-left"
                  onClick={() => onNewProject({ robot: preset.robot, world: preset.world })}
                >
                  <div className="visual-project-banner">
                    {preset.cover ? (
                      <img src={preset.cover} alt={preset.title} />
                    ) : (
                      <div className="visual-project-banner-fallback">
                        <NavigationIcon name="world" />
                      </div>
                    )}
                    <div className="visual-project-scrim" />
                    <span
                      className={`state-pill visual-project-status ${
                        preset.isReal ? "state-pill-real" : "state-pill-sim"
                      }`}
                    >
                      {preset.isReal ? t("Real World") : t("Simulation")}
                    </span>
                    {preset.poster && (
                      <div className="visual-project-robot-badge">
                        <img src={preset.poster} alt={preset.robot} />
                      </div>
                    )}
                  </div>
                  <div className="visual-project-body">
                    <strong className="text-sm">{preset.title}</strong>
                    <span className="mt-2 inline-flex items-center gap-1 text-xs text-neutral-400">
                      <NavigationIcon name="plus" className="h-3.5 w-3.5" />
                      {t("Create from starter")}
                    </span>
                  </div>
                </button>
              ))}
            </div>
          </div>
        )}
      </section>

      {/* 4 Interactive NERV Feature Cards */}
      <section className="space-y-4">
        <h2 className="section-title">{t("Platform capabilities")}</h2>
        <div className="feature-cards-grid">
          <button
            type="button"
            className="feature-card"
            onClick={() => onNavigate("worlds")}
          >
            <span className="feature-icon feature-icon-real">
              <NavigationIcon name="world" />
            </span>
            <h3>{t("Unified Real & Sim Worlds")}</h3>
            <p className="muted">
              {t(
                "Treat Real World as a first-class map alongside MuJoCo & ROS 2 scenes with identical workflows.",
              )}
            </p>
            <span className="feature-cta">{t("Explore Worlds")} →</span>
          </button>

          <button
            type="button"
            className="feature-card"
            onClick={() => onNavigate("robots")}
          >
            <span className="feature-icon feature-icon-sim">
              <NavigationIcon name="robot" />
            </span>
            <h3>{t("3D Robot Hangar")}</h3>
            <p className="muted">
              {t(
                "Inspect interactive 3D CAD models, sensor specs, hardware setup, and compatible maps for every robot.",
              )}
            </p>
            <span className="feature-cta">{t("Open 3D Showroom")} →</span>
          </button>

          <button
            type="button"
            className="feature-card"
            onClick={() => onNavigate("agents")}
          >
            <span className="feature-icon feature-icon-agent">
              <NavigationIcon name="agents" />
            </span>
            <h3>{t("MCP External Agents")}</h3>
            <p className="muted">
              {t(
                "Connect nerv-harness, Claude Code, Codex, or Alice-Snack-Bar with zero-placeholder pairing snippets.",
              )}
            </p>
            <span className="feature-cta">{t("Pair Agent")} →</span>
          </button>

          <button
            type="button"
            className="feature-card"
            onClick={() => onNavigate("settings/guardrails")}
          >
            <span className="feature-icon feature-icon-live">
              <NavigationIcon name="check" />
            </span>
            <h3>{t("Safe Supervised Workbench")}</h3>
            <p className="muted">
              {t(
                "SHA-256 capability trust, bounded action guardrails, live LiDAR/camera streams, and instant E-STOP takeover.",
              )}
            </p>
            <span className="feature-cta">{t("Review Guardrails")} →</span>
          </button>
        </div>
      </section>
    </div>
  );
}
