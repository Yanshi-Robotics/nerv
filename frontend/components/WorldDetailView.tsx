"use client";
import { useMemo } from "react";
import {
  localizedField,
  localizedList,
  type Registry,
  type WorldSpec,
} from "@/lib/api";
import {
  isUserProject,
  type Project,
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

export default function WorldDetailView({
  world,
  registry,
  projects,
  worldInstances,
  policyJobs,
  error,
  statusNote,
  onBack,
  onNewProject,
  onOpenProject,
  onSelectRobot,
  onOpenExplore,
  onInstallPolicy,
}: {
  world: WorldSpec;
  registry: Registry | null;
  projects: Project[];
  worldInstances: WorldInstance[];
  policyJobs: Record<string, { id: string; state: string; detail?: string }>;
  error?: string;
  statusNote?: string;
  onBack: () => void;
  onNewProject: (preset?: NewProjectPreset) => void;
  onOpenProject: (id: string) => void;
  onSelectRobot: (bodyName: string) => void;
  onOpenExplore: (w: WorldSpec) => void;
  onInstallPolicy: (policyId: string) => void;
}) {
  const { t, lang } = useI18n();
  const isReal = world.kind === "real";
  const schema = world.configuration?.schema;

  const readyBodies = useMemo(
    () =>
      (registry?.bodies || []).filter((b) =>
        registry?.matrix.some((m) => m.world === world.name && m.body === b.name && m.ok),
      ),
    [registry, world.name],
  );
  const compatBodies = useMemo(
    () =>
      (registry?.bodies || []).filter(
        (b) =>
          registry?.matrix.some((m) => m.world === world.name && m.body === b.name && m.ok) ||
          Boolean(world.supports && Object.prototype.hasOwnProperty.call(world.supports, b.name)),
      ),
    [registry, world.name, world.supports],
  );

  const highlights = localizedList(lang, world.highlights, world.highlights_zh);
  const primaryVariants = useMemo(() => extractPrimaryVariants(schema), [schema]);
  const objectCatalog = useMemo(() => extractObjectCatalog(schema), [schema]);
  const envFields = useMemo(() => extractEnvironmentFields(schema), [schema]);
  const controlsSummary = world.controls_summary || [];

  const matchingInstances = useMemo(
    () => worldInstances.filter((wi) => wi.world === world.name),
    [worldInstances, world.name],
  );
  const matchingProjects = useMemo(
    () =>
      projects.filter(
        (p) =>
          isUserProject(p) &&
          (isReal ? p.mode === "real" : p.mode === "sim" && p.world === world.name),
      ),
    [projects, isReal, world.name],
  );

  const defaultReadyBody = readyBodies[0]?.name;

  function launchWithVariant(fieldKey: string, variantConst: string) {
    const initialConfig = resolveActiveConfiguration(schema, { [fieldKey]: variantConst });
    onNewProject({
      robot: defaultReadyBody,
      world: world.name,
      world_configuration: initialConfig,
    });
  }

  return (
    <div className="console-page space-y-8">
      {/* Breadcrumb / Back Bar */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <button type="button" className="nerv-control action action-sm" onClick={onBack}>
          ← {t("Back to Worlds")}
        </button>
        <div className="flex flex-wrap gap-2">
          {world.explore_ready === true && (
            <button
              type="button"
              className="nerv-control action action-sm"
              onClick={() => onOpenExplore(world)}
            >
              {t("3D Map")}
            </button>
          )}
          <button
            type="button"
            className="nerv-control nerv-primary action action-sm"
            disabled={readyBodies.length === 0}
            onClick={() =>
              onNewProject({
                robot: defaultReadyBody,
                world: world.name,
              })
            }
          >
            <NavigationIcon name="plus" className="h-4 w-4" />
            {isReal ? t("New Real World Project") : t("New Project in This World")}
          </button>
        </div>
      </div>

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

      {/* Hero Section */}
      <section className={`world-detail-hero ${isReal ? "world-gallery-card-real" : ""}`}>
        <div className="world-detail-cover">
          {world.cover ? (
            <img
              src={world.cover}
              alt={localizedField(lang, world.label, world.label_zh) || world.name}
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
                {world.supports_multi_robot
                  ? t("Multi-robot · up to {count}", {
                      count: world.effective_max_robots || world.max_robots || 4,
                    })
                  : t("Single robot")}
              </span>
            )}
            <span className="state-pill state-pill-neutral font-mono">{world.name}</span>
          </div>
        </div>

        <div className="world-detail-hero-body">
          <div>
            <h1 className="text-2xl font-semibold">
              {localizedField(lang, world.label, world.label_zh) || world.name}
            </h1>
            <p className="muted mt-2 text-sm leading-relaxed">
              {localizedField(lang, world.description, world.description_zh)}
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
        </div>
      </section>

      {/* Built-in Setups / Modes (Schema-Driven) */}
      {primaryVariants && primaryVariants.choices.length > 0 && (
        <section className="space-y-4">
          <div>
            <h2 className="section-title">
              {t("Built-in setups & usages")} ({primaryVariants.choices.length})
            </h2>
            <p className="muted text-xs">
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
                      <span className="state-pill state-pill-neutral world-variant-badge font-mono">
                        {choice.const}
                      </span>
                    </div>
                  )}
                  <div className="world-variant-body">
                    <div className="flex items-center justify-between gap-2">
                      <strong className="text-sm">{title}</strong>
                      {!choice.preview_image && (
                        <span className="state-pill state-pill-neutral font-mono text-[10px]">
                          {choice.const}
                        </span>
                      )}
                    </div>
                    {desc && <p className="muted text-xs leading-relaxed">{desc}</p>}
                    {slots.length > 0 && (
                      <div className="flex flex-wrap gap-1.5 pt-1">
                        {slots.map(({ key, field }) => (
                          <span key={key} className="state-pill state-pill-sim text-[10px]">
                            {field.title_locales?.[lang] || t(field.title || key)}
                          </span>
                        ))}
                      </div>
                    )}
                    <div className="mt-auto pt-3 border-t border-neutral-800">
                      <button
                        type="button"
                        className="nerv-control nerv-primary action action-xs w-full"
                        disabled={readyBodies.length === 0}
                        onClick={() => launchWithVariant(primaryVariants.fieldKey, choice.const)}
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

      {/* Swappable Props & Environment Options (Schema-Driven) */}
      {(objectCatalog.length > 0 || envFields.length > 0) && (
        <section className="space-y-4">
          <div>
            <h2 className="section-title">{t("Swappable items & configurable parameters")}</h2>
            <p className="muted text-xs">
              {t(
                "Keep the core scene fixed while swapping individual tabletop objects, resizing the bench, or adjusting item poses live.",
              )}
            </p>
          </div>

          {objectCatalog.length > 0 && (
            <div className="space-y-2">
              <h3 className="inspector-label">{t("Swappable object catalogue")}</h3>
              <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
                {objectCatalog.map((item) => {
                  const title = item.title_locales?.[lang] || t(item.title);
                  const desc = item.description_locales?.[lang] || item.description || "";
                  const isCompliant = (item.description || "").startsWith("flex_");
                  return (
                    <div
                      key={item.const}
                      className="rounded-xl border border-neutral-800 bg-neutral-900/60 p-3.5 space-y-1.5"
                    >
                      <div className="flex items-center justify-between gap-2">
                        <strong className="text-xs">{title}</strong>
                        <span
                          className={`state-pill text-[10px] ${
                            isCompliant ? "state-pill-agent" : "state-pill-neutral"
                          }`}
                        >
                          {isCompliant ? t("Compliant flex") : t("Rigid")}
                        </span>
                      </div>
                      <p className="text-[11px] text-neutral-400 leading-relaxed">{desc}</p>
                    </div>
                  );
                })}
              </div>
            </div>
          )}

          {envFields.map(({ key, field }) => (
            <div key={key} className="space-y-2">
              <h3 className="inspector-label">
                {field.title_locales?.[lang] || t(field.title || key)}
              </h3>
              <div className="grid gap-3 sm:grid-cols-3">
                {(field.oneOf || []).map((opt) => (
                  <div
                    key={opt.const}
                    className="rounded-xl border border-neutral-800 bg-neutral-900/60 p-3.5 space-y-1"
                  >
                    <div className="flex items-center justify-between gap-2">
                      <strong className="text-xs">
                        {opt.title_locales?.[lang] || t(opt.title)}
                      </strong>
                      {opt.const === field.default && (
                        <span className="state-pill state-pill-sim text-[10px]">
                          {t("Default")}
                        </span>
                      )}
                    </div>
                    <p className="text-[11px] text-neutral-400 leading-relaxed">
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
        <section className="space-y-4">
          <div>
            <h2 className="section-title">{t("In-map controls & capabilities")}</h2>
            <p className="muted text-xs">
              {t("Available to operators inside Workbench → World Controls (never exposed to external agents).")}
            </p>
          </div>
          <div className="grid gap-3 md:grid-cols-2">
            {controlsSummary.map((ctrl, idx) => {
              const scope = ctrl.scope || "live";
              const scopeLabel =
                scope === "rebuild"
                  ? t("Scene rebuild")
                  : scope === "safety"
                    ? t("Safety gate")
                    : t("Live · instant");
              const scopeClass =
                scope === "rebuild"
                  ? "state-pill-sim"
                  : scope === "safety"
                    ? "state-pill-real"
                    : "state-pill-live";
              return (
                <div
                  key={ctrl.id || idx}
                  className="rounded-xl border border-neutral-800 bg-neutral-900/60 p-4 space-y-1.5"
                >
                  <div className="flex items-center justify-between gap-2">
                    <strong className="text-sm">
                      {localizedField(lang, ctrl.label, ctrl.label_zh)}
                    </strong>
                    <span className={`state-pill text-[10px] ${scopeClass}`}>{scopeLabel}</span>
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

      {/* Compatible Robots */}
      <section className="space-y-4">
        <div className="flex items-center justify-between gap-2">
          <div>
            <h2 className="section-title">
              {t("Compatible robots")} ({compatBodies.length})
            </h2>
            <p className="muted text-xs">
              {t("Select any compatible robot to inspect its hardware profile or start a new project here.")}
            </p>
          </div>
        </div>
        <div className="grid gap-3 md:grid-cols-2">
          {compatBodies.map((b) => {
            const isReady = readyBodies.some((r) => r.name === b.name);
            const missingPolicyId = b.policy_error
              ? Object.values(b.skills || {})
                  .map((s) => s.policy || "")
                  .find((p) => p.startsWith("managed:"))
                  ?.replace("managed:", "") ||
                b.policy_error?.match(/policy\s+([a-z0-9_-]+)/i)?.[1] ||
                ""
              : "";
            const inlineJob = missingPolicyId ? policyJobs[missingPolicyId] : undefined;
            return (
              <article
                key={b.name}
                className="rounded-2xl border border-neutral-800 bg-neutral-900/70 p-4 flex items-start gap-3.5"
              >
                <div className="showroom-world-thumb !w-16 !h-16 shrink-0">
                  {b.preview?.poster ? (
                    <img src={b.preview.poster} alt={b.label || b.name} />
                  ) : (
                    <NavigationIcon name="robot" />
                  )}
                </div>
                <div className="min-w-0 flex-1 space-y-2">
                  <div>
                    <div className="flex flex-wrap items-center gap-1.5">
                      <strong className="text-sm">{b.label?.split("(")[0].trim() || b.name}</strong>
                      <span className="state-pill state-pill-neutral text-[10px]">{b.family}</span>
                      {!isReady && (
                        <span className="state-pill state-pill-warn text-[10px]">
                          {t("Needs setup")}
                        </span>
                      )}
                    </div>
                    <p className="mt-1 text-xs text-neutral-400 line-clamp-2">
                      {localizedField(lang, b.tagline, b.tagline_zh)}
                    </p>
                  </div>
                  <div className="flex flex-wrap gap-2">
                    {isReady ? (
                      <button
                        type="button"
                        className="nerv-control nerv-primary action action-xs"
                        onClick={() => onNewProject({ robot: b.name, world: world.name })}
                      >
                        {t("New project")}
                      </button>
                    ) : (
                      missingPolicyId && (
                        <button
                          type="button"
                          className="nerv-control nerv-warning action action-xs"
                          disabled={Boolean(
                            inlineJob && !["failed", "cancelled", "complete"].includes(inlineJob.state),
                          )}
                          onClick={() => onInstallPolicy(missingPolicyId)}
                        >
                          {inlineJob && !["failed", "cancelled", "complete"].includes(inlineJob.state)
                            ? t("Installing…")
                            : t("Install & Verify Policy")}
                        </button>
                      )
                    )}
                    <button
                      type="button"
                      className="nerv-control action action-xs"
                      onClick={() => onSelectRobot(b.name)}
                    >
                      {t("Inspect Robot")}
                    </button>
                  </div>
                </div>
              </article>
            );
          })}
        </div>
      </section>

      {/* Active Instances & Existing Projects on this Map */}
      {(matchingInstances.length > 0 || matchingProjects.length > 0) && (
        <section className="space-y-3">
          <h2 className="section-title">{t("Active instances & saved projects on this map")}</h2>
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
                  <span className="state-pill state-pill-sim text-[10px] font-mono">
                    {String(p.world_configuration.preset)}
                  </span>
                ) : null}
              </button>
            ))}
            {matchingInstances.map((wi) => (
              <span key={wi.world_instance_id} className="state-pill state-pill-neutral font-mono">
                {wi.world_instance_id.slice(0, 12)} · {t(wi.status)} ({wi.roster.length})
              </span>
            ))}
          </div>
        </section>
      )}
    </div>
  );
}
