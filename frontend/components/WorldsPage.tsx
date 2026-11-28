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
  type WorldGalleryItem,
  type WorldSpec,
} from "@/lib/api";
import { bodyPolicyState, robotShortName, worldGalleryItems, worldShortName } from "@/lib/catalog";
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
import {
  extractEnvironmentFields,
  extractObjectCatalog,
  extractPrimaryVariants,
  resolveActiveConfiguration,
  slotsForVariant,
} from "@/lib/world-config";
import { useI18n } from "@/lib/i18n";
import NavigationIcon from "./NavigationIcon";
import type { NewProjectPreset } from "./NewProjectModal";
import AgentPairModal from "./AgentPairModal";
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
  const [localWorldName, setLocalWorldName] = useState(selectedWorldName || "");
  const [busyKey, setBusyKey] = useState("");
  const [error, setError] = useState("");
  const [statusNote, setStatusNote] = useState("");
  const [simInstalled, setSimInstalled] = useState<boolean | null>(null);
  const [policyJobs, setPolicyJobs] = useState<
    Record<string, { id: string; state: string; detail?: string }>
  >({});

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

  // 3D World Explore modal state
  const [exploreWorld, setExploreWorld] = useState<WorldSpec | null>(null);

  // Scene Photo Gallery Lightbox state
  const [lightboxItem, setLightboxItem] = useState<WorldGalleryItem | null>(null);

  useEffect(() => {
    moduleCatalog()
      .then((cat) => {
        const sim = (cat.modules || []).find(
          (m: { id: string; installed: boolean }) => m.id === "sim-mujoco",
        );
        setSimInstalled(sim ? Boolean(sim.installed) : null);
        const activePolicyJobs: Record<
          string,
          { id: string; state: string; detail?: string }
        > = {};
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
            setStatusNote(t("NERV pre-trained policy imported and verified."));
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

  const effectiveWorldName =
    selectedWorldName && orderedWorlds.some((w) => w.name === selectedWorldName)
      ? selectedWorldName
      : localWorldName && orderedWorlds.some((w) => w.name === localWorldName)
        ? localWorldName
        : orderedWorlds[0]?.name || "";

  const selected: WorldSpec | null =
    orderedWorlds.find((w) => w.name === effectiveWorldName) || orderedWorlds[0] || null;

  function chooseWorld(name: string) {
    setLocalWorldName(name);
    setError("");
    setStatusNote("");
    onNavigate(`worlds/${encodeURIComponent(name)}`);
  }

  function openEmptyModalFor(sceneName?: string) {
    const preferred =
      sceneName && sharedSimWorlds.some((w) => w.name === sceneName)
        ? sceneName
        : sharedSimWorlds[0]?.name || "";
    setEmptyScene(preferred);
    setEmptyModalOpen(true);
  }

  const selectedEmptySpec = useMemo(
    () => sharedSimWorlds.find((w) => w.name === emptyScene) || null,
    [sharedSimWorlds, emptyScene],
  );
  const emptySceneMaxCap =
    selectedEmptySpec?.effective_max_robots || selectedEmptySpec?.max_robots || 8;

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

  const isReal = selected?.kind === "real";
  const schema = selected?.configuration?.schema;

  const readyBodies = useMemo(
    () =>
      selected
        ? (registry?.bodies || []).filter((b) =>
            registry?.matrix.some(
              (m) => m.world === selected.name && m.body === b.name && m.ok,
            ),
          )
        : [],
    [registry, selected?.name],
  );

  const compatBodies = useMemo(
    () =>
      selected
        ? (registry?.bodies || []).filter(
            (b) =>
              registry?.matrix.some(
                (m) => m.world === selected.name && m.body === b.name && m.ok,
              ) ||
              Boolean(
                selected.supports &&
                  Object.prototype.hasOwnProperty.call(selected.supports, b.name),
              ),
          )
        : [],
    [registry, selected?.name, selected?.supports],
  );

  const highlights = useMemo(
    () => (selected ? localizedList(lang, selected.highlights, selected.highlights_zh) : []),
    [selected, lang],
  );
  const primaryVariants = useMemo(() => extractPrimaryVariants(schema), [schema]);
  const objectCatalog = useMemo(() => extractObjectCatalog(schema), [schema]);
  const envFields = useMemo(() => extractEnvironmentFields(schema), [schema]);
  const controlsSummary = selected?.controls_summary || [];

  const matchingInstances = useMemo(
    () => (selected ? worldInstances.filter((wi) => wi.world === selected.name) : []),
    [worldInstances, selected?.name],
  );
  const matchingProjects = useMemo(
    () =>
      selected
        ? projects.filter(
            (p) =>
              isUserProject(p) &&
              (selected.kind === "real"
                ? p.mode === "real"
                : p.mode === "sim" && p.world === selected.name),
          )
        : [],
    [projects, selected?.name, selected?.kind],
  );

  const officialPolicyPrompts = useMemo(() => {
    const seen = new Set<string>();
    const list: { policyId: string; kind: "official_installable" | "custom_import_needed" }[] = [];
    for (const body of compatBodies) {
      const ps = bodyPolicyState(body, registry);
      if (
        (ps.kind === "official_installable" || ps.kind === "custom_import_needed") &&
        !seen.has(ps.policyId || ps.kind)
      ) {
        seen.add(ps.policyId || ps.kind);
        list.push({ policyId: ps.policyId, kind: ps.kind });
      }
    }
    return list;
  }, [compatBodies, registry]);

  function launchWithVariant(fieldKey: string, variantConst: string) {
    if (!selected) return;
    const initialConfig = resolveActiveConfiguration(schema, { [fieldKey]: variantConst });
    onNewProject({
      robot: readyBodies[0]?.name,
      world: selected.name,
      world_configuration: initialConfig,
    });
  }

  if (!selected) {
    return (
      <div className="console-page">
        <div className="project-empty">
          <h2>{t("No worlds installed")}</h2>
          <p>{t("Install a simulation runtime or World Pack in Library.")}</p>
        </div>
      </div>
    );
  }

  const selectedLabel = localizedField(lang, selected.label, selected.label_zh) || selected.name;
  const maxRobots = selected.effective_max_robots || selected.max_robots || 1;
  const canCreateShared = selected.kind === "sim" && !selected.single_node;

  return (
    <>
      <div className="worlds-layout">
        {/* Minimalist Left Sidebar (mirroring Robots showroom) */}
        <aside className="worlds-roster" aria-label={t("World list")}>
          <div className="showroom-roster-header">
            <h1>{t("Worlds")}</h1>
            <span className="roster-count">{orderedWorlds.length}</span>
          </div>

          <div className="showroom-roster-list">
            {orderedWorlds.map((w) => {
              const active = w.name === selected.name;
              const name = worldShortName(w, lang);
              const liveCount = worldInstances.filter(
                (wi) =>
                  wi.world === w.name && ["ready", "preparing", "changing"].includes(wi.status),
              ).length;
              return (
                <button
                  key={w.name}
                  type="button"
                  className={`showroom-roster-item ${active ? "showroom-roster-item-active" : ""}`}
                  aria-current={active ? "true" : undefined}
                  onClick={() => chooseWorld(w.name)}
                >
                  <div className="world-roster-thumb">
                    {w.cover ? (
                      <img src={w.cover} alt={name} />
                    ) : (
                      <NavigationIcon name="world" className="h-4 w-4 opacity-55" />
                    )}
                  </div>
                  <span className="showroom-roster-name">{name}</span>
                  {liveCount > 0 && (
                    <span className="status-dot status-dot-live shrink-0" aria-hidden="true" />
                  )}
                </button>
              );
            })}
          </div>

          {sharedSimWorlds.length > 0 && (
            <div className="worlds-roster-footer">
              <button
                type="button"
                className="nerv-control action action-sm w-full"
                onClick={() => openEmptyModalFor(canCreateShared ? selected.name : undefined)}
              >
                {t("Create Empty World")}
              </button>
            </div>
          )}

          {worldInstances.length > 0 && (
            <div className="worlds-roster-instances">
              <div className="showroom-roster-header">
                <span className="inspector-label">{t("World instances")}</span>
                <span className="roster-count">{worldInstances.length}</span>
              </div>
              <div className="space-y-1">
                {worldInstances.map((wi) => {
                  const meta = orderedWorlds.find((w) => w.name === wi.world);
                  const isLive = ["ready", "preparing", "changing"].includes(wi.status);
                  return (
                    <button
                      key={wi.world_instance_id}
                      type="button"
                      className="world-instance-mini-row"
                      onClick={() => chooseWorld(wi.world)}
                    >
                      <span
                        className={`status-dot ${isLive ? "status-dot-live" : "status-dot-neutral"}`}
                        aria-hidden="true"
                      />
                      <span className="truncate flex-1 text-left">
                        {localizedField(lang, meta?.label || wi.world, meta?.label_zh)}
                      </span>
                      <span className="text-[11px] text-neutral-400 tabular-nums">
                        {wi.roster.length}
                      </span>
                    </button>
                  );
                })}
              </div>
            </div>
          )}
        </aside>

        {/* Right Full World Showcase & Details */}
        <section className="worlds-stage">
          <div className="worlds-stage-inner space-y-8">
            {/* Stage Header */}
            <header className="showroom-center-header">
              <div className="min-w-0">
                <h2>{selectedLabel}</h2>
                <p className="showroom-subtitle">
                  <span>{isReal ? t("Real World") : t("Simulation")}</span>
                  <span aria-hidden="true">·</span>
                  <span>
                    {isReal
                      ? t("Physical supervision")
                      : selected.supports_multi_robot
                        ? t("Multi-robot · up to {count}", { count: maxRobots })
                        : t("Single robot")}
                  </span>
                  <span aria-hidden="true">·</span>
                  <span className="font-mono text-xs">{selected.name}</span>
                </p>
              </div>
              <div className="flex flex-wrap items-center gap-2">
                {simInstalled === false && !isReal && (
                  <button
                    type="button"
                    className="nerv-control action action-sm"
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
                {selected.explore_ready === true && (
                  <button
                    type="button"
                    className="nerv-control action action-sm"
                    onClick={() => setExploreWorld(selected)}
                  >
                    {t("3D Map")}
                  </button>
                )}
                {canCreateShared && (
                  <button
                    type="button"
                    className="nerv-control action action-sm"
                    onClick={() => openEmptyModalFor(selected.name)}
                  >
                    {t("Create Empty World")}
                  </button>
                )}
                <button
                  type="button"
                  className="nerv-control nerv-primary action action-sm"
                  disabled={readyBodies.length === 0}
                  onClick={() =>
                    onNewProject({
                      robot: readyBodies[0]?.name,
                      world: selected.name,
                    })
                  }
                >
                  {isReal ? t("New Real World Project") : t("New Project in This World")}
                </button>
              </div>
            </header>

            {error && (
              <p role="alert" className="error-text text-sm">
                {error}
              </p>
            )}
            {statusNote && (
              <p role="status" className="text-sm state-text-live">
                {statusNote}
              </p>
            )}

            {/* Clean Full-Width Hero Preview Image */}
            <div className="world-stage-hero">
              {selected.cover ? (
                <img src={selected.cover} alt={selectedLabel} />
              ) : (
                <div className="visual-project-banner-fallback">
                  <NavigationIcon name="world" className="h-10 w-10 opacity-40" />
                </div>
              )}
            </div>

            {/* Overview + Specs Two-Column Split */}
            <div className="world-overview-grid">
              <div className="space-y-3">
                <h3 className="inspector-label">{t("Overview")}</h3>
                <p className="text-sm leading-relaxed text-neutral-300">
                  {localizedField(lang, selected.description, selected.description_zh)}
                </p>
                {highlights.length > 0 && (
                  <ul className="world-highlights pt-1">
                    {highlights.map((item, idx) => (
                      <li key={idx}>{item}</li>
                    ))}
                  </ul>
                )}
                {isReal && (
                  <div className="inspector-notice mt-2">
                    <div className="inspector-notice-title">
                      <span className="status-dot status-dot-amber" aria-hidden="true" />
                      <strong>{t("Physical safety gate")}</strong>
                    </div>
                    <p className="inspector-notice-body">
                      {t(
                        "Single-entity physical supervision mode: every connection runs pre-power safety checks before authorizing motors.",
                      )}
                    </p>
                  </div>
                )}
              </div>

              <div className="world-specs-card space-y-2.5">
                <h3 className="inspector-label">{t("Specifications")}</h3>
                <dl className="spec-dl">
                  <div>
                    <dt>{t("Environment")}</dt>
                    <dd>{isReal ? t("Real World") : t("Simulation")}</dd>
                  </div>
                  <div>
                    <dt>{t("Capacity")}</dt>
                    <dd>
                      {isReal
                        ? t("Single physical robot")
                        : selected.supports_multi_robot
                          ? t("Up to {count} robots", { count: maxRobots })
                          : t("Single robot")}
                    </dd>
                  </div>
                  <div>
                    <dt>{t("Compatible robots")}</dt>
                    <dd className="tabular-nums">{compatBodies.length}</dd>
                  </div>
                  {primaryVariants && primaryVariants.choices.length > 0 && (
                    <div>
                      <dt>{t("Built-in setups")}</dt>
                      <dd className="tabular-nums">{primaryVariants.choices.length}</dd>
                    </div>
                  )}
                  <div>
                    <dt>{t("Map ID")}</dt>
                    <dd className="font-mono text-xs text-neutral-400">{selected.name}</dd>
                  </div>
                </dl>
              </div>
            </div>

            {/* Clean Policy Support Strip (NERV pre-trained + Custom import) */}
            {officialPolicyPrompts.map((prompt) => {
              const job = prompt.policyId ? policyJobs[prompt.policyId] : undefined;
              const isBusy = Boolean(
                job && !["failed", "cancelled", "complete"].includes(job.state),
              );
              return (
                <div
                  key={prompt.policyId || prompt.kind}
                  className="world-policy-strip"
                  role="status"
                >
                  <div className="min-w-0 flex-1 space-y-0.5">
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="status-dot status-dot-blue" aria-hidden="true" />
                      <strong className="text-[13px]">{t("NERV Motion Policy")}</strong>
                      {prompt.policyId && (
                        <code className="text-xs font-mono text-neutral-400">
                          {prompt.policyId}
                        </code>
                      )}
                    </div>
                    <p className="text-xs text-neutral-400">
                      {prompt.kind === "official_installable"
                        ? t(
                            "NERV provides pre-trained motion policies (such as {policy}), with more actions coming soon. You can also import your own ONNX policy.",
                            { policy: prompt.policyId },
                          )
                        : t(
                            "Import and verify a compatible policy in the Policy Library before launching motion tasks.",
                          )}
                    </p>
                  </div>
                  <div className="flex flex-wrap items-center gap-2 shrink-0">
                    {prompt.kind === "official_installable" && prompt.policyId && (
                      <button
                        type="button"
                        className="nerv-control nerv-primary action action-xs"
                        disabled={isBusy}
                        onClick={() => handleInstallPolicy(prompt.policyId)}
                      >
                        {isBusy
                          ? `${t("Importing…")}${job?.state ? ` (${t(job.state)})` : ""}`
                          : t("Import NERV Pre-trained Policy")}
                      </button>
                    )}
                    <button
                      type="button"
                      className="nerv-control action action-xs"
                      onClick={() => onNavigate("library/policies")}
                    >
                      {t("Import Custom Policy")}
                    </button>
                  </div>
                </div>
              );
            })}

            {/* Built-in Setups Gallery (e.g. tabletop-workbench 4 setups) */}
            {primaryVariants && primaryVariants.choices.length > 0 && (
              <section className="space-y-3">
                <div>
                  <h3 className="section-title">
                    {t("Built-in setups & usages")} ({primaryVariants.choices.length})
                  </h3>
                  <p className="muted text-xs mt-0.5">
                    {t(
                      "Switch between these setups before launch or anytime inside Workbench → World Controls without changing maps.",
                    )}
                  </p>
                </div>
                <div className="world-variant-grid">
                  {primaryVariants.choices.map((choice) => {
                    const title = choice.title_locales?.[lang] || t(choice.title);
                    const desc = choice.description_locales?.[lang] || choice.description || "";
                    const slots = slotsForVariant(schema, primaryVariants.fieldKey, choice.const);
                    return (
                      <article key={choice.const} className="world-variant-card">
                        {choice.preview_image && (
                          <div className="world-variant-cover">
                            <img src={choice.preview_image} alt={title} />
                          </div>
                        )}
                        <div className="world-variant-body">
                          <div className="flex items-center justify-between gap-2">
                            <strong className="text-[13.5px]">{title}</strong>
                            <code className="text-[11px] font-mono text-neutral-400">
                              {choice.const}
                            </code>
                          </div>
                          {desc && <p className="muted text-xs leading-relaxed">{desc}</p>}
                          {slots.length > 0 && (
                            <div className="flex flex-wrap gap-1.5 pt-0.5">
                              {slots.map(({ key, field }) => (
                                <span key={key} className="spec-chip">
                                  {field.title_locales?.[lang] || t(field.title || key)}
                                </span>
                              ))}
                            </div>
                          )}
                          <div className="mt-auto pt-3 border-t border-neutral-800">
                            <button
                              type="button"
                              className="nerv-control action action-xs w-full"
                              disabled={readyBodies.length === 0}
                              onClick={() =>
                                launchWithVariant(primaryVariants.fieldKey, choice.const)
                              }
                            >
                              {t("Create Project with This Setup")} →
                            </button>
                          </div>
                        </div>
                      </article>
                    );
                  })}
                </div>
              </section>
            )}

            {/* Compatible Robots */}
            <section className="space-y-3">
              <div className="flex items-center justify-between gap-2">
                <h3 className="section-title">
                  {t("Compatible robots")} ({compatBodies.length})
                </h3>
              </div>
              {compatBodies.length === 0 ? (
                <p className="muted text-xs">{t("No compatible robot profile available.")}</p>
              ) : (
                <div className="world-robots-grid">
                  {compatBodies.map((b) => {
                    const isReady = readyBodies.some((r) => r.name === b.name);
                    const ps = bodyPolicyState(b, registry);
                    const name = robotShortName(b, lang);
                    return (
                      <article key={b.name} className="world-robot-row">
                        <div className="showroom-roster-thumb">
                          {b.preview?.poster ? (
                            <img src={b.preview.poster} alt={name} />
                          ) : (
                            <NavigationIcon name="robot" className="h-4 w-4 opacity-60" />
                          )}
                        </div>
                        <div className="min-w-0 flex-1">
                          <div className="flex items-center gap-2">
                            <strong className="text-[13.5px] truncate">{name}</strong>
                            {ps.kind === "validation_gated" && (
                              <span className="text-[11px] text-neutral-400">
                                · {t("Preview only")}
                              </span>
                            )}
                          </div>
                          <p className="text-xs text-neutral-400 line-clamp-1 mt-0.5">
                            {localizedField(lang, b.tagline, b.tagline_zh)}
                          </p>
                        </div>
                        <div className="flex items-center gap-1.5 shrink-0">
                          {isReady && (
                            <button
                              type="button"
                              className="nerv-control nerv-primary action action-xs"
                              onClick={() => onNewProject({ robot: b.name, world: selected.name })}
                            >
                              {t("New project")}
                            </button>
                          )}
                          <button
                            type="button"
                            className="nerv-control action action-xs"
                            onClick={() => onSelectRobot(b.name)}
                          >
                            {t("Inspect Robot")}
                          </button>
                        </div>
                      </article>
                    );
                  })}
                </div>
              )}
            </section>

            {/* Swappable Objects & Environment Options (Schema-Driven) */}
            {(objectCatalog.length > 0 || envFields.length > 0) && (
              <section className="space-y-4">
                <div>
                  <h3 className="section-title">
                    {t("Swappable items & configurable parameters")}
                  </h3>
                  <p className="muted text-xs mt-0.5">
                    {t(
                      "Keep the core scene fixed while swapping individual tabletop objects, resizing the bench, or adjusting item poses live.",
                    )}
                  </p>
                </div>

                {objectCatalog.length > 0 && (
                  <div className="grid gap-2.5 sm:grid-cols-2 lg:grid-cols-3">
                    {objectCatalog.map((item) => {
                      const title = item.title_locales?.[lang] || t(item.title);
                      const desc = item.description_locales?.[lang] || item.description || "";
                      const isCompliant = (item.description || "").startsWith("flex_");
                      return (
                        <div key={item.const} className="world-meta-card">
                          <div className="flex items-center justify-between gap-2">
                            <strong className="text-xs">{title}</strong>
                            <span className="spec-chip">
                              {isCompliant ? t("Compliant flex") : t("Rigid")}
                            </span>
                          </div>
                          <p className="text-xs text-neutral-400 leading-relaxed">{desc}</p>
                        </div>
                      );
                    })}
                  </div>
                )}

                {envFields.map(({ key, field }) => (
                  <div key={key} className="space-y-2">
                    <h4 className="inspector-label">
                      {field.title_locales?.[lang] || t(field.title || key)}
                    </h4>
                    <div className="grid gap-2.5 sm:grid-cols-3">
                      {(field.oneOf || []).map((opt) => (
                        <div key={opt.const} className="world-meta-card">
                          <div className="flex items-center justify-between gap-2">
                            <strong className="text-xs">
                              {opt.title_locales?.[lang] || t(opt.title)}
                            </strong>
                            {opt.const === field.default && (
                              <span className="spec-chip">{t("Default")}</span>
                            )}
                          </div>
                          <p className="text-xs text-neutral-400 leading-relaxed">
                            {opt.description_locales?.[lang] || opt.description || ""}
                          </p>
                        </div>
                      ))}
                    </div>
                  </div>
                ))}
              </section>
            )}

            {/* In-Map Controls & Capabilities */}
            {controlsSummary.length > 0 && (
              <section className="space-y-3">
                <div>
                  <h3 className="section-title">{t("In-map controls & capabilities")}</h3>
                  <p className="muted text-xs mt-0.5">
                    {t(
                      "Available to operators inside Workbench → World Controls (never exposed to external agents).",
                    )}
                  </p>
                </div>
                <div className="grid gap-2.5 md:grid-cols-2">
                  {controlsSummary.map((ctrl, idx) => {
                    const scope = ctrl.scope || "live";
                    const scopeLabel =
                      scope === "rebuild"
                        ? t("Scene rebuild")
                        : scope === "safety"
                          ? t("Safety gate")
                          : t("Live · instant");
                    return (
                      <div key={ctrl.id || idx} className="world-meta-card">
                        <div className="flex items-center justify-between gap-2">
                          <strong className="text-[13px]">
                            {localizedField(lang, ctrl.label, ctrl.label_zh)}
                          </strong>
                          <span className="spec-chip">{scopeLabel}</span>
                        </div>
                        <p className="text-xs text-neutral-400 leading-relaxed">
                          {localizedField(lang, ctrl.description, ctrl.description_zh)}
                        </p>
                      </div>
                    );
                  })}
                </div>
              </section>
            )}

            {/* Active Shared World Instances on This Map */}
            {matchingInstances.length > 0 && (
              <section className="space-y-3">
                <h3 className="section-title">
                  {t("Running & Saved World Instances")} ({matchingInstances.length})
                </h3>
                <div className="grid gap-3 lg:grid-cols-2">
                  {matchingInstances.map((wi) => {
                    const bodyMeta = registry?.bodies.find((b) => b.name === wi.robot_profile);
                    const isLive = ["ready", "preparing", "changing"].includes(wi.status);
                    const isMulti = !selected.single_node;
                    const maxCap = wi.topology_policy?.max_robots || maxRobots;
                    return (
                      <article key={wi.world_instance_id} className="world-instance-card space-y-3">
                        <div className="flex flex-wrap items-start justify-between gap-2">
                          <div className="min-w-0 space-y-0.5">
                            <div className="flex flex-wrap items-center gap-2">
                              <span
                                className={`status-dot ${isLive ? "status-dot-live" : "status-dot-neutral"}`}
                                aria-hidden="true"
                              />
                              <strong className="text-sm">{t(wi.status)}</strong>
                              <code className="text-xs font-mono text-neutral-400">
                                {wi.world_instance_id}
                              </code>
                            </div>
                            <p className="text-xs text-neutral-400">
                              {bodyMeta ? robotShortName(bodyMeta, lang) : wi.robot_profile} ·{" "}
                              {wi.roster.length}/{maxCap} {t("robots")}
                            </p>
                          </div>
                        </div>

                        {wi.roster.length > 0 && (
                          <div className="flex flex-wrap gap-1.5">
                            {wi.roster.map((entry) => (
                              <button
                                key={entry.robot_instance_id}
                                type="button"
                                className="nerv-control action action-xs"
                                onClick={() => onOpenProject(entry.project_id)}
                              >
                                <span className="status-dot status-dot-live" aria-hidden="true" />
                                {entry.project_name || entry.project_id.slice(0, 10)}
                              </button>
                            ))}
                          </div>
                        )}

                        <div className="flex flex-wrap items-center gap-2 pt-2 border-t border-neutral-800">
                          {isMulti && (
                            <>
                              <button
                                type="button"
                                className="nerv-control action action-xs"
                                disabled={Boolean(busyKey)}
                                onClick={() => setAddTargetWorld(wi)}
                              >
                                {t("Add project")}
                              </button>
                              <button
                                type="button"
                                className="nerv-control action action-xs"
                                disabled={Boolean(busyKey)}
                                onClick={() => setPairWorldId(wi.world_instance_id)}
                              >
                                {t("Pair Agent")}
                              </button>
                            </>
                          )}
                          {!isLive ? (
                            <button
                              type="button"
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
                              {busyKey === `start:${wi.world_instance_id}`
                                ? t("Starting…")
                                : t("Start")}
                            </button>
                          ) : (
                            <button
                              type="button"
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
                            type="button"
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
              </section>
            )}

            {/* Existing Projects on This Map */}
            {matchingProjects.length > 0 && (
              <section className="space-y-2.5">
                <h3 className="inspector-label">
                  {t("Saved projects on this map")} ({matchingProjects.length})
                </h3>
                <div className="flex flex-wrap gap-2">
                  {matchingProjects.map((p) => (
                    <button
                      key={p.id}
                      type="button"
                      className="nerv-control action action-sm"
                      onClick={() => onOpenProject(p.id)}
                    >
                      <span>{p.name}</span>
                      {p.world_configuration?.preset ? (
                        <code className="text-[11px] font-mono text-neutral-400">
                          {String(p.world_configuration.preset)}
                        </code>
                      ) : null}
                    </button>
                  ))}
                </div>
              </section>
            )}

            {/* Multi-Angle Scene Photo Gallery */}
            {(() => {
              const gallery = worldGalleryItems(selected);
              if (!gallery.length) return null;
              return (
                <section className="space-y-3">
                  <div className="flex items-center justify-between gap-2">
                    <div>
                      <h3 className="section-title">
                        {t("Scene gallery")} ({gallery.length})
                      </h3>
                      <p className="muted text-xs mt-0.5">
                        {t("Additional interior and exterior viewpoints from this environment. Click any photo to inspect.")}
                      </p>
                    </div>
                  </div>
                  <div className="world-photo-grid">
                    {gallery.map((photo) => {
                      const caption = localizedField(lang, photo.caption, photo.caption_zh);
                      return (
                        <button
                          key={photo.image}
                          type="button"
                          className="world-photo-card"
                          onClick={() => setLightboxItem(photo)}
                        >
                          <div className="world-photo-thumb">
                            <img src={photo.image} alt={caption} loading="lazy" />
                          </div>
                          <span className="world-photo-caption">{caption}</span>
                        </button>
                      );
                    })}
                  </div>
                </section>
              );
            })()}
          </div>
        </section>
      </div>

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
                        {robotShortName(b, lang)}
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
          aria-label={t("Add project to shared world")}
          onClick={(e) => {
            if (e.target === e.currentTarget && !busyKey) setAddTargetWorld(null);
          }}
        >
          <div className="nerv-modal">
            <header className="nerv-modal-header">
              <div>
                <h2>{t("Add project to shared world")}</h2>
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
                <div className="inspector-empty-box space-y-2">
                  <p>
                    {t(
                      "No unassigned projects match this world and robot profile yet. Create a matching project first.",
                    )}
                  </p>
                  <button
                    className="nerv-control nerv-primary action action-xs"
                    onClick={() => {
                      const target = addTargetWorld;
                      setAddTargetWorld(null);
                      onNewProject({ robot: target.robot_profile, world: target.world });
                    }}
                  >
                    {t("Create matching project")}
                  </button>
                </div>
              ) : (
                <>
                  <label className="form-label">
                    {t("Choose project")}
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
                  <label className="form-label">
                    {t("Spawn slot (collision-free)")}
                    <select
                      className="nerv-input"
                      value={addSpawnId}
                      onChange={(e) => setAddSpawnId(e.target.value)}
                    >
                      {addSpawns.map((s) => (
                        <option key={s.id} value={s.id} disabled={s.occupied}>
                          {localizedField(lang, s.label, s.label_zh)}
                          {s.occupied ? ` (${t("Occupied")})` : ""}
                        </option>
                      ))}
                    </select>
                  </label>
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
                {busyKey === "add-project" ? t("Adding…") : t("Add & Start")}
              </button>
            </footer>
          </div>
        </div>
      )}

      {/* Quick Pair Agent Modal */}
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

      {/* 3D World Explore Modal */}
      {exploreWorld && (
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
      )}

      {/* Scene Photo Lightbox */}
      {lightboxItem && (
        <div
          className="nerv-modal-backdrop"
          role="dialog"
          aria-modal="true"
          aria-label={localizedField(lang, lightboxItem.caption, lightboxItem.caption_zh)}
          onClick={(e) => {
            if (e.target === e.currentTarget) setLightboxItem(null);
          }}
        >
          <div className="nerv-modal nerv-modal-lg">
            <header className="nerv-modal-header">
              <h2 className="text-base">
                {localizedField(lang, lightboxItem.caption, lightboxItem.caption_zh)}
              </h2>
              <button
                type="button"
                className="nerv-control icon-button"
                onClick={() => setLightboxItem(null)}
                aria-label={t("Close")}
              >
                <NavigationIcon name="close" />
              </button>
            </header>
            <div className="p-4 bg-black/90 flex items-center justify-center">
              <img
                src={lightboxItem.image}
                alt={localizedField(lang, lightboxItem.caption, lightboxItem.caption_zh)}
                className="max-h-[72dvh] w-auto rounded-lg object-contain"
              />
            </div>
          </div>
        </div>
      )}
    </>
  );
}
