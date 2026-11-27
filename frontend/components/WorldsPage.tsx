"use client";
import { useEffect, useMemo, useState } from "react";
import {
  installModule,
  installOfficialMotionPolicy,
  localizedField,
  localizedList,
  moduleCatalog,
  moduleJobStatus,
  type Registry,
  type WorldSpec,
} from "@/lib/api";
import {
  addRobotToWorld,
  deleteWorldInstance,
  getWorldSpawns,
  isUserProject,
  projectRequest,
  type Project,
  type SpawnPreset,
  type WorldInstance,
} from "@/lib/projects";
import { useI18n } from "@/lib/i18n";
import { extractPrimaryVariants } from "@/lib/world-config";
import NavigationIcon from "./NavigationIcon";
import type { NewProjectPreset } from "./NewProjectModal";
import AgentPairModal from "./AgentPairModal";
import WorldDetailView from "./WorldDetailView";
import WorldExplore from "./world-explore/WorldExplore";

export default function WorldsPage({
  registry,
  projects,
  worldInstances,
  selectedWorldName,
  onNewProject,
  onOpenProject,
  onSelectRobot,
  onNavigate,
  onRefresh,
}: {
  registry: Registry | null;
  projects: Project[];
  worldInstances: WorldInstance[];
  selectedWorldName?: string;
  onNewProject: (preset?: NewProjectPreset) => void;
  onOpenProject: (id: string) => void;
  onSelectRobot: (bodyName: string) => void;
  onNavigate: (route: string) => void;
  onRefresh: () => void;
}) {
  const { t, lang } = useI18n();
  const [busyKey, setBusyKey] = useState("");
  const [error, setError] = useState("");
  const [statusNote, setStatusNote] = useState("");
  const [simInstalled, setSimInstalled] = useState<boolean | null>(null);
  const [policyJobs, setPolicyJobs] = useState<Record<string, { id: string; state: string; detail?: string }>>({});

  // Create Empty World Modal state
  const [emptyModalOpen, setEmptyModalOpen] = useState(false);
  const [emptyScene, setEmptyScene] = useState("");
  const [emptyRobot, setEmptyRobot] = useState("");
  const [emptyMaxRobots, setEmptyMaxRobots] = useState(4);
  const [emptyAllowAgent, setEmptyAllowAgent] = useState(true);
  const [emptyStartNow, setEmptyStartNow] = useState(true);

  // Add Project to World Modal state
  const [addTargetWorld, setAddTargetWorld] = useState<WorldInstance | null>(null);
  const [addProjectId, setAddProjectId] = useState("");
  const [addSpawns, setAddSpawns] = useState<SpawnPreset[]>([]);
  const [addSpawnId, setAddSpawnId] = useState("");

  // Pair Agent to World modal state
  const [pairWorldId, setPairWorldId] = useState("");

  // 3D World Explore modal state (strictly gated on explore_ready === true)
  const [exploreWorld, setExploreWorld] = useState<WorldSpec | null>(null);

  useEffect(() => {
    moduleCatalog()
      .then((cat) => {
        const sim = (cat.modules || []).find((m: { id: string; installed: boolean }) => m.id === "sim-mujoco");
        setSimInstalled(sim ? Boolean(sim.installed) : null);
        // Hydrate any in-flight official motion policy installs if returning to WorldsPage.
        const activePolicyJobs: Record<string, { id: string; state: string; detail?: string }> = {};
        for (const job of cat.jobs || []) {
          if (
            job.kind === "official_motion_policy" &&
            job.policy_id &&
            !["complete", "failed", "cancelled"].includes(job.state)
          ) {
            activePolicyJobs[job.policy_id] = {
              id: job.id,
              state: job.state,
              detail: job.message || job.phase,
            };
          }
        }
        if (Object.keys(activePolicyJobs).length > 0) {
          setPolicyJobs((prev) => ({ ...activePolicyJobs, ...prev }));
        }
      })
      .catch(() => {});
  }, []);

  // Poll active inline official policy installation jobs
  useEffect(() => {
    const activeEntries = Object.entries(policyJobs).filter(
      ([, j]) => !["complete", "failed", "cancelled"].includes(j.state),
    );
    if (!activeEntries.length) return;
    const timer = setInterval(async () => {
      for (const [policyId, job] of activeEntries) {
        try {
          const next = await moduleJobStatus(job.id);
          setPolicyJobs((prev) => ({
            ...prev,
            [policyId]: { id: job.id, state: next.state, detail: next.message || next.phase },
          }));
          if (next.state === "complete") {
            setStatusNote(t("Official policy installed and verified."));
            onRefresh();
          }
        } catch {
          /* ignore transient poll error */
        }
      }
    }, 1500);
    return () => clearInterval(timer);
  }, [policyJobs, onRefresh, t]);

  const orderedWorlds = useMemo(() => {
    const all = registry?.worlds || [];
    return [...all].sort((a, b) => {
      if (a.kind === "real" && b.kind !== "real") return -1;
      if (b.kind === "real" && a.kind !== "real") return 1;
      return 0;
    });
  }, [registry]);

  const sharedSimWorlds = useMemo(
    () => orderedWorlds.filter((w) => w.kind === "sim" && !w.single_node),
    [orderedWorlds],
  );

  const selectedEmptySpec = useMemo(
    () => sharedSimWorlds.find((w) => w.name === emptyScene) || null,
    [sharedSimWorlds, emptyScene],
  );
  const emptySceneMaxCap =
    selectedEmptySpec?.effective_max_robots || selectedEmptySpec?.max_robots || 8;

  // Sync empty-world modal defaults ONLY when opening or changing scene — never reset on 3s polling!
  useEffect(() => {
    if (!emptyModalOpen) return;
    const defaultScene = sharedSimWorlds[0]?.name || "";
    setEmptyScene((prev) => (prev && sharedSimWorlds.some((w) => w.name === prev) ? prev : defaultScene));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [emptyModalOpen]);

  useEffect(() => {
    if (!emptyModalOpen || !emptyScene || !registry) return;
    const compatBodies = registry.bodies.filter((b) =>
      registry.matrix.some((m) => m.world === emptyScene && m.body === b.name && m.ok),
    );
    setEmptyRobot((prev) =>
      prev && compatBodies.some((b) => b.name === prev) ? prev : compatBodies[0]?.name || "",
    );
    const spec = registry.worlds.find((w) => w.name === emptyScene);
    setEmptyMaxRobots(spec?.effective_max_robots || spec?.max_robots || 1);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [emptyModalOpen, emptyScene]);

  // Fetch collision-free spawn presets when opening Add Project modal
  useEffect(() => {
    if (!addTargetWorld) {
      setAddSpawns([]);
      setAddSpawnId("");
      setAddProjectId("");
      return;
    }
    const candidates = projects.filter(
      (p) =>
        isUserProject(p) &&
        p.mode === "sim" &&
        p.world === addTargetWorld.world &&
        p.robot === addTargetWorld.robot_profile &&
        !addTargetWorld.roster.some((r) => r.project_id === p.id),
    );
    setAddProjectId(candidates[0]?.id || "");
    let alive = true;
    getWorldSpawns(
      addTargetWorld.world,
      addTargetWorld.robot_profile,
      addTargetWorld.world_instance_id,
    )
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
  }, [addTargetWorld?.world_instance_id]);

  async function runAction(key: string, fn: () => Promise<unknown>) {
    setBusyKey(key);
    setError("");
    setStatusNote("");
    try {
      await fn();
      onRefresh();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusyKey("");
    }
  }

  async function createEmptyWorld() {
    if (!emptyScene || !emptyRobot) return;
    await runAction("create-empty", async () => {
      const created = await projectRequest<WorldInstance>("world-instances", "POST", {
        scene: emptyScene,
        robot_profile: emptyRobot,
        topology_policy: {
          max_robots: emptyMaxRobots,
          allow_agent_changes: emptyAllowAgent,
        },
      });
      if (emptyStartNow) {
        await projectRequest(
          `world-instances/${encodeURIComponent(created.world_instance_id)}/start`,
          "POST",
          {},
        );
      }
      setEmptyModalOpen(false);
      setStatusNote(t("Shared world instance created."));
    });
  }

  async function handleAddProjectToWorld() {
    if (!addTargetWorld || !addProjectId) return;
    const preset = addSpawns.find((s) => s.id === addSpawnId);
    await runAction("add-project", async () => {
      await addRobotToWorld(addTargetWorld.world_instance_id, {
        project_id: addProjectId,
        spawn: preset?.spawn,
        start_run: true,
      });
      setAddTargetWorld(null);
      setStatusNote(t("Project added to world instance."));
    });
  }

  async function handleInstallPolicy(policyId: string) {
    setError("");
    setStatusNote("");
    try {
      const job = await installOfficialMotionPolicy(policyId);
      setPolicyJobs((prev) => ({
        ...prev,
        [policyId]: { id: job.id, state: job.state || "queued" },
      }));
    } catch (e) {
      setError((e as Error).message);
    }
  }

  const compatibleAddProjects = addTargetWorld
    ? projects.filter(
        (p) =>
          isUserProject(p) &&
          p.mode === "sim" &&
          p.world === addTargetWorld.world &&
          p.robot === addTargetWorld.robot_profile &&
          !addTargetWorld.roster.some((r) => r.project_id === p.id),
      )
    : [];

  const selectedWorld = useMemo(
    () =>
      selectedWorldName
        ? orderedWorlds.find((w) => w.name === selectedWorldName) || null
        : null,
    [orderedWorlds, selectedWorldName],
  );

  const exploreModal = exploreWorld ? (
    <div
      className="nerv-modal-backdrop"
      role="dialog"
      aria-modal="true"
      aria-label={t("3D Map")}
      onClick={(e) => {
        if (e.target === e.currentTarget) setExploreWorld(null);
      }}
    >
      <div className="nerv-modal nerv-modal-fullscreen">
        <header className="nerv-modal-header">
          <h2>
            {localizedField(lang, exploreWorld.label, exploreWorld.label_zh)} · {t("3D Map")}
          </h2>
          <button
            className="nerv-control icon-button"
            onClick={() => setExploreWorld(null)}
            aria-label={t("Close")}
          >
            <NavigationIcon name="close" />
          </button>
        </header>
        <div className="flex-1 min-h-0 overflow-hidden">
          <WorldExplore worlds={[exploreWorld]} defaultWorld={exploreWorld.name} />
        </div>
      </div>
    </div>
  ) : null;

  if (selectedWorld) {
    return (
      <>
        <WorldDetailView
          world={selectedWorld}
          registry={registry}
          projects={projects}
          worldInstances={worldInstances}
          policyJobs={policyJobs}
          error={error}
          statusNote={statusNote}
          onBack={() => onNavigate("worlds")}
          onNewProject={onNewProject}
          onOpenProject={onOpenProject}
          onSelectRobot={onSelectRobot}
          onOpenExplore={setExploreWorld}
          onInstallPolicy={handleInstallPolicy}
        />
        {exploreModal}
      </>
    );
  }

  return (
    <div className="console-page space-y-10">
      <header className="console-page-header">
        <div>
          <h1>{t("Worlds")}</h1>
          <p className="muted">
            {t(
              "Live physical stages, multi-robot simulation instances, and the complete world map gallery.",
            )}
          </p>
        </div>
        <div className="flex flex-wrap gap-2">
          <button
            className="nerv-control action"
            disabled={sharedSimWorlds.length === 0}
            onClick={() => setEmptyModalOpen(true)}
          >
            <NavigationIcon name="plus" className="h-4 w-4" />
            {t("Create Empty World")}
          </button>
          <button
            className="nerv-control nerv-primary action"
            onClick={() => onNewProject()}
          >
            <NavigationIcon name="plus" className="h-4 w-4" />
            {t("New project")}
          </button>
        </div>
      </header>

      {error && (
        <p role="alert" className="error-text">
          {error}
        </p>
      )}
      {statusNote && (
        <p role="status" className="text-sm state-text-live">
          {statusNote}
        </p>
      )}

      {/* TOP SECTION: Running & Saved World Instances */}
      <section className="space-y-4">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <h2 className="section-title">
              {t("Running & Saved World Instances")} ({worldInstances.length})
            </h2>
            <p className="muted text-xs">
              {t(
                "Create an empty shared world for multi-robot orchestrator dynamic allocation or add multiple projects into one shared physics clock.",
              )}
            </p>
          </div>
        </div>

        {worldInstances.length === 0 ? (
          <div className="rounded-2xl border border-dashed border-neutral-800 p-6 flex flex-wrap items-center justify-between gap-4">
            <div className="space-y-1">
              <strong className="text-sm">{t("No active or saved world instances yet")}</strong>
              <p className="muted text-xs">
                {t(
                  "Launching any simulation project automatically creates a managed world instance, or create an empty shared world for dynamic multi-robot orchestration.",
                )}
              </p>
            </div>
            <button
              className="nerv-control action"
              disabled={sharedSimWorlds.length === 0}
              onClick={() => setEmptyModalOpen(true)}
            >
              + {t("Create Empty World")}
            </button>
          </div>
        ) : (
          <div className="grid gap-4 lg:grid-cols-2">
            {worldInstances.map((wi) => {
              const meta = registry?.worlds.find((w) => w.name === wi.world);
              const bodyMeta = registry?.bodies.find((b) => b.name === wi.robot_profile);
              const isLive = ["ready", "preparing", "changing"].includes(wi.status);
              const isMulti = !meta?.single_node;
              const maxCap = wi.topology_policy?.max_robots || meta?.effective_max_robots || 1;
              return (
                <article
                  key={wi.world_instance_id}
                  className="rounded-2xl border border-neutral-800 bg-neutral-900/70 p-4 space-y-3"
                >
                  <div className="flex flex-wrap items-start justify-between gap-2">
                    <div className="min-w-0">
                      <div className="flex flex-wrap items-center gap-2">
                        <span
                          className={`state-pill ${
                            isLive ? "state-pill-live" : "state-pill-neutral"
                          }`}
                        >
                          {isLive ? `● ${t(wi.status)}` : t(wi.status)}
                        </span>
                        <strong className="text-sm">
                          {localizedField(lang, meta?.label || wi.world, meta?.label_zh)}
                        </strong>
                        <span className="text-xs text-neutral-400">
                          rev {wi.topology_revision}
                        </span>
                      </div>
                      <p className="mt-1 text-xs text-neutral-400 font-mono">
                        {bodyMeta?.label?.split("(")[0].trim() || wi.robot_profile} ·{" "}
                        {wi.roster.length}/{maxCap} {t("robots")} ·{" "}
                        {wi.world_instance_id.slice(0, 14)}
                      </p>
                    </div>
                    {wi.topology_policy?.allow_agent_changes && (
                      <span className="state-pill state-pill-agent">
                        {t("Agent allocation on")}
                      </span>
                    )}
                  </div>

                  {/* Roster Members */}
                  <div className="flex flex-wrap gap-1.5">
                    {wi.roster.length === 0 ? (
                      <span className="text-xs text-neutral-500">
                        {t("Empty stage — waiting for projects or agent robot_allocate")}
                      </span>
                    ) : (
                      wi.roster.map((member) => {
                        const proj = projects.find((p) => p.id === member.project_id);
                        const isAgentMember =
                          member.origin === "agent_allocated" ||
                          proj?.origin === "agent_allocated";
                        return (
                          <button
                            key={member.robot_instance_id}
                            type="button"
                            className={`state-pill cursor-pointer ${
                              isAgentMember ? "state-pill-agent" : "state-pill-sim"
                            }`}
                            onClick={() => onOpenProject(member.project_id)}
                          >
                            {isAgentMember ? `${t("Agent")} · ` : ""}
                            {member.project_name || proj?.name || member.project_id}
                          </button>
                        );
                      })
                    )}
                  </div>

                  {/* Controls */}
                  <div className="flex flex-wrap items-center gap-2 pt-2 border-t border-neutral-800">
                    {isMulti && wi.roster.length < maxCap && (
                      <button
                        className="nerv-control action action-xs"
                        disabled={Boolean(busyKey)}
                        onClick={() => setAddTargetWorld(wi)}
                      >
                        + {t("Add Project")}
                      </button>
                    )}
                    {isMulti && (
                      <button
                        className="nerv-control action action-xs"
                        disabled={Boolean(busyKey)}
                        onClick={() => setPairWorldId(wi.world_instance_id)}
                      >
                        {t("Pair Agent")}
                      </button>
                    )}
                    {!isLive ? (
                      <button
                        className="nerv-control nerv-primary action action-xs"
                        disabled={Boolean(busyKey)}
                        onClick={() =>
                          runAction(`start:${wi.world_instance_id}`, () =>
                            projectRequest(
                              `world-instances/${encodeURIComponent(wi.world_instance_id)}/start`,
                              "POST",
                              {},
                            ),
                          )
                        }
                      >
                        {busyKey === `start:${wi.world_instance_id}` ? t("Starting…") : t("Start")}
                      </button>
                    ) : (
                      <button
                        className="nerv-control nerv-warning action action-xs"
                        disabled={Boolean(busyKey)}
                        onClick={() => {
                          if (
                            !window.confirm(
                              t("Stop this world instance and disconnect its robots?"),
                            )
                          )
                            return;
                          void runAction(`stop:${wi.world_instance_id}`, () =>
                            projectRequest(
                              `world-instances/${encodeURIComponent(wi.world_instance_id)}/stop`,
                              "POST",
                              {},
                            ),
                          );
                        }}
                      >
                        {t("Stop")}
                      </button>
                    )}
                    <button
                      className="nerv-control nerv-danger-quiet action action-xs ml-auto"
                      disabled={Boolean(busyKey) || isLive}
                      title={isLive ? t("Stop the world before deleting") : t("Delete")}
                      onClick={() => {
                        if (!window.confirm(t("Delete this saved world instance?"))) return;
                        void runAction(`del:${wi.world_instance_id}`, () =>
                          deleteWorldInstance(wi.world_instance_id),
                        );
                      }}
                    >
                      {t("Delete")}
                    </button>
                  </div>
                </article>
              );
            })}
          </div>
        )}
      </section>

      {/* BOTTOM SECTION: World Map Gallery (Real World ALWAYS FIRST) */}
      <section className="space-y-4">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <h2 className="section-title">{t("World Map Gallery")}</h2>
            <p className="muted text-xs">
              {t("Real World is always listed first, followed by installed simulation scenes.")}
            </p>
          </div>
          {simInstalled === false && (
            <button
              className="nerv-control nerv-primary action action-sm"
              disabled={busyKey === "install-sim"}
              onClick={() =>
                runAction("install-sim", async () => {
                  await installModule("sim-mujoco");
                  setStatusNote(t("Simulation Engine installation started."));
                  onNavigate("library/components");
                })
              }
            >
              {t("Install Simulation Engine")}
            </button>
          )}
        </div>

        <div className="world-gallery-grid">
          {orderedWorlds.map((w) => {
            const isReal = w.kind === "real";
            const readyBodies = (registry?.bodies || []).filter((b) =>
              registry?.matrix.some((m) => m.world === w.name && m.body === b.name && m.ok),
            );
            const compatBodies = (registry?.bodies || []).filter(
              (b) =>
                registry?.matrix.some((m) => m.world === w.name && m.body === b.name && m.ok) ||
                Boolean(w.supports && Object.prototype.hasOwnProperty.call(w.supports, b.name)),
            );
            const highlights = localizedList(lang, w.highlights, w.highlights_zh);
            // Detect missing managed ONNX policy on any supported body (even while matrix.ok is false).
            const bodyMissingPolicy = compatBodies.find((b) => b.policy_error);
            const missingPolicyId = bodyMissingPolicy
              ? Object.values(bodyMissingPolicy.skills || {})
                  .map((s) => s.policy || "")
                  .find((p) => p.startsWith("managed:"))
                  ?.replace("managed:", "") ||
                bodyMissingPolicy.policy_error?.match(/policy\s+([a-z0-9_-]+)/i)?.[1] ||
                ""
              : "";
            const inlineJob = missingPolicyId ? policyJobs[missingPolicyId] : undefined;
            const variants = extractPrimaryVariants(w.configuration?.schema);
            const openDetail = () => onNavigate(`worlds/${encodeURIComponent(w.name)}`);

            return (
              <article
                key={w.name}
                className={`world-gallery-card ${isReal ? "world-gallery-card-real" : ""}`}
              >
                <button
                  type="button"
                  className="world-gallery-cover world-gallery-cover-btn"
                  onClick={openDetail}
                  aria-label={t("View details")}
                >
                  {w.cover ? (
                    <img
                      src={w.cover}
                      alt={localizedField(lang, w.label, w.label_zh) || w.name}
                    />
                  ) : (
                    <div className="visual-project-banner-fallback">
                      <NavigationIcon name="world" />
                    </div>
                  )}
                  <div className="visual-project-scrim" />
                  <div className="world-gallery-badges">
                    <span className={`state-pill ${isReal ? "state-pill-real" : "state-pill-sim"}`}>
                      {isReal ? t("Real World") : t("Simulation")}
                    </span>
                    {!isReal && (
                      <span className="state-pill state-pill-neutral">
                        {w.supports_multi_robot
                          ? t("Multi-robot · up to {count}", {
                              count: w.effective_max_robots || w.max_robots || 4,
                            })
                          : t("Single robot")}
                      </span>
                    )}
                    {variants && variants.choices.length > 0 && (
                      <span className="state-pill state-pill-agent">
                        {t("{count} setups", { count: variants.choices.length })}
                      </span>
                    )}
                  </div>
                </button>

                <div className="world-gallery-body">
                  <div>
                    <h3 className="text-lg font-semibold">
                      <button
                        type="button"
                        className="text-left hover:underline cursor-pointer"
                        onClick={openDetail}
                      >
                        {localizedField(lang, w.label, w.label_zh) || w.name}
                      </button>
                    </h3>
                    <p className="muted mt-1.5 text-sm">
                      {localizedField(lang, w.description, w.description_zh)}
                    </p>
                  </div>

                  {highlights.length > 0 && (
                    <ul className="world-highlights">
                      {highlights.map((item, idx) => (
                        <li key={idx}>{item}</li>
                      ))}
                    </ul>
                  )}

                  {isReal && (
                    <p className="state-banner state-banner-real text-xs">
                      {t(
                        "Single-entity physical supervision mode: every connection runs pre-power safety checks before authorizing motors.",
                      )}
                    </p>
                  )}

                  {/* Compatible Robot Chips */}
                  <div className="space-y-1.5">
                    <span className="text-xs font-medium text-neutral-400">
                      {t("Compatible robots")}
                    </span>
                    <div className="flex flex-wrap gap-1.5">
                      {compatBodies.map((b) => (
                        <button
                          key={b.name}
                          type="button"
                          className="nerv-control robot-chip"
                          onClick={() => onSelectRobot(b.name)}
                        >
                          {b.preview?.poster && (
                            <img src={b.preview.poster} alt="" className="robot-chip-img" />
                          )}
                          <span>{b.label?.split("(")[0].trim() || b.name}</span>
                        </button>
                      ))}
                      {compatBodies.length === 0 && (
                        <span className="text-xs text-neutral-500">
                          {t("No compatible robot profile available.")}
                        </span>
                      )}
                    </div>
                  </div>

                  {/* Inline prerequisite helper (e.g. missing ONNX locomotion policy) */}
                  {missingPolicyId && (
                    <div className="state-banner state-banner-warn flex flex-wrap items-center justify-between gap-2 text-xs">
                      <span>
                        {t("Requires verified motion policy:")}{" "}
                        <code className="font-mono">{missingPolicyId}</code>
                        {inlineJob && ` · ${t(inlineJob.state)}`}
                      </span>
                      <button
                        type="button"
                        className="nerv-control nerv-warning action action-xs"
                        disabled={Boolean(inlineJob && !["failed", "cancelled", "complete"].includes(inlineJob.state))}
                        onClick={() => handleInstallPolicy(missingPolicyId)}
                      >
                        {inlineJob && !["failed", "cancelled", "complete"].includes(inlineJob.state)
                          ? t("Installing…")
                          : t("Install & Verify Policy")}
                      </button>
                    </div>
                  )}

                  <div className="mt-auto flex flex-wrap items-center gap-2 pt-3 border-t border-neutral-800">
                    <button
                      type="button"
                      className="nerv-control nerv-primary action action-sm"
                      disabled={readyBodies.length === 0}
                      onClick={() =>
                        onNewProject({
                          robot: readyBodies[0]?.name,
                          world: w.name,
                        })
                      }
                    >
                      {isReal ? t("New Real World Project") : t("New Project in This World")}
                    </button>
                    <button
                      type="button"
                      className="nerv-control action action-sm"
                      onClick={openDetail}
                    >
                      {t("View details")}
                    </button>
                    {w.explore_ready === true && (
                      <button
                        type="button"
                        className="nerv-control action action-sm"
                        onClick={() => setExploreWorld(w)}
                      >
                        {t("3D Map")}
                      </button>
                    )}
                  </div>
                </div>
              </article>
            );
          })}
        </div>
      </section>

      {/* Create Empty Shared World Modal */}
      {emptyModalOpen && (
        <div
          className="nerv-modal-backdrop"
          role="dialog"
          aria-modal="true"
          aria-label={t("Create Empty World")}
          onClick={(e) => {
            if (e.target === e.currentTarget && !busyKey) setEmptyModalOpen(false);
          }}
        >
          <div className="nerv-modal">
            <header className="nerv-modal-header">
              <div>
                <h2>{t("Create Empty World")}</h2>
                <p className="muted">
                  {t(
                    "Launch a shared simulation physics stage for multiple projects or dynamic multi-robot orchestrator allocation.",
                  )}
                </p>
              </div>
              <button
                className="nerv-control icon-button"
                onClick={() => setEmptyModalOpen(false)}
                aria-label={t("Close")}
              >
                <NavigationIcon name="close" />
              </button>
            </header>
            <div className="nerv-modal-body space-y-4">
              <label className="form-label">
                {t("Simulation scene")}
                <select
                  className="nerv-input"
                  value={emptyScene}
                  onChange={(e) => setEmptyScene(e.target.value)}
                >
                  {sharedSimWorlds.map((w) => (
                    <option key={w.name} value={w.name}>
                      {localizedField(lang, w.label, w.label_zh) || w.name}
                    </option>
                  ))}
                </select>
              </label>

              <label className="form-label">
                {t("Robot profile")}
                <select
                  className="nerv-input"
                  value={emptyRobot}
                  onChange={(e) => setEmptyRobot(e.target.value)}
                >
                  {(registry?.bodies || [])
                    .filter((b) =>
                      registry?.matrix.some(
                        (m) => m.world === emptyScene && m.body === b.name && m.ok,
                      ),
                    )
                    .map((b) => (
                      <option key={b.name} value={b.name}>
                        {b.label || b.name}
                      </option>
                    ))}
                </select>
              </label>

              <label className="form-label">
                {t("Maximum robots in world")}
                <input
                  type="number"
                  min={1}
                  max={emptySceneMaxCap}
                  className="nerv-input"
                  value={emptyMaxRobots}
                  onChange={(e) =>
                    setEmptyMaxRobots(
                      Math.max(1, Math.min(emptySceneMaxCap, Number(e.target.value) || 1)),
                    )
                  }
                />
              </label>

              <label className="flex items-center gap-2.5 text-sm cursor-pointer">
                <input
                  type="checkbox"
                  checked={emptyAllowAgent}
                  onChange={(e) => setEmptyAllowAgent(e.target.checked)}
                />
                {t("Allow paired agents to allocate robots dynamically")}
              </label>

              <label className="flex items-center gap-2.5 text-sm cursor-pointer">
                <input
                  type="checkbox"
                  checked={emptyStartNow}
                  onChange={(e) => setEmptyStartNow(e.target.checked)}
                />
                {t("Start physics world immediately")}
              </label>
            </div>
            <footer className="nerv-modal-footer">
              <button
                className="nerv-control action"
                disabled={Boolean(busyKey)}
                onClick={() => setEmptyModalOpen(false)}
              >
                {t("Cancel")}
              </button>
              <button
                className="nerv-control nerv-primary action"
                disabled={Boolean(busyKey) || !emptyScene || !emptyRobot}
                onClick={createEmptyWorld}
              >
                {busyKey === "create-empty" ? t("Creating…") : t("Create World")}
              </button>
            </footer>
          </div>
        </div>
      )}

      {/* Add Project to World Modal */}
      {addTargetWorld && (
        <div
          className="nerv-modal-backdrop"
          role="dialog"
          aria-modal="true"
          aria-label={t("Add project to world")}
          onClick={(e) => {
            if (e.target === e.currentTarget && !busyKey) setAddTargetWorld(null);
          }}
        >
          <div className="nerv-modal">
            <header className="nerv-modal-header">
              <div>
                <h2>{t("Add project to world")}</h2>
                <p className="muted">
                  {addTargetWorld.world} · {addTargetWorld.robot_profile}
                </p>
              </div>
              <button
                className="nerv-control icon-button"
                onClick={() => setAddTargetWorld(null)}
                aria-label={t("Close")}
              >
                <NavigationIcon name="close" />
              </button>
            </header>
            <div className="nerv-modal-body space-y-4">
              {compatibleAddProjects.length === 0 ? (
                <div className="space-y-3 text-sm text-neutral-400">
                  <p>
                    {t(
                      "No unbound compatible projects found for this scene and robot. Create a new project first.",
                    )}
                  </p>
                  <button
                    className="nerv-control nerv-primary action action-sm"
                    onClick={() => {
                      const scene = addTargetWorld.world;
                      const robot = addTargetWorld.robot_profile;
                      setAddTargetWorld(null);
                      onNewProject({ robot, world: scene });
                    }}
                  >
                    {t("New project")}
                  </button>
                </div>
              ) : (
                <>
                  <label className="form-label">
                    {t("Compatible project")}
                    <select
                      className="nerv-input"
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
                    <label className="form-label">
                      {t("Spawn location preset")}
                      <select
                        className="nerv-input"
                        value={addSpawnId}
                        onChange={(e) => setAddSpawnId(e.target.value)}
                      >
                        {addSpawns.map((preset) => (
                          <option
                            key={preset.id}
                            value={preset.id}
                            disabled={preset.occupied}
                          >
                            {localizedField(lang, preset.label, preset.label_zh)}
                            {preset.occupied ? ` (${t("Occupied")})` : ""}
                          </option>
                        ))}
                      </select>
                    </label>
                  )}
                </>
              )}
            </div>
            <footer className="nerv-modal-footer">
              <button
                className="nerv-control action"
                disabled={Boolean(busyKey)}
                onClick={() => setAddTargetWorld(null)}
              >
                {t("Cancel")}
              </button>
              <button
                className="nerv-control nerv-primary action"
                disabled={Boolean(busyKey) || !addProjectId}
                onClick={handleAddProjectToWorld}
              >
                {busyKey === "add-project" ? t("Adding…") : t("Add & Launch")}
              </button>
            </footer>
          </div>
        </div>
      )}

      {/* Pair Agent to World Modal */}
      <AgentPairModal
        open={Boolean(pairWorldId)}
        projects={projects}
        worlds={worldInstances}
        registry={registry}
        initialMode="world"
        presetWorldId={pairWorldId}
        onClose={() => setPairWorldId("")}
        onPaired={onRefresh}
      />

      {/* 3D Map Explore Modal (strictly when explore_ready === true) */}
      {exploreModal}
    </div>
  );
}
