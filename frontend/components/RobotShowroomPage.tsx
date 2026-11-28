"use client";
import { useEffect, useMemo, useState } from "react";
import {
  installOfficialMotionPolicy,
  localizedField,
  moduleCatalog,
  moduleJobStatus,
  type BodySpec,
  type Registry,
} from "@/lib/api";
import {
  bodyPolicyState,
  busSummaryLabel,
  robotFamilyLabelKey,
  robotHardwareProfile,
  robotShortName,
  worldShortName,
} from "@/lib/catalog";
import { useI18n } from "@/lib/i18n";
import NavigationIcon from "./NavigationIcon";
import { compatibleWorldsForRobot, type NewProjectPreset } from "./NewProjectModal";
import RobotShowroomStage from "./RobotShowroomStage";
import Ros2DeviceSetup from "./Ros2DeviceSetup";
import RuntimeSetup from "./RuntimeSetup";

export default function RobotShowroomPage({
  registry,
  selectedRobot,
  onSelectRobot,
  onNewProject,
  onNavigate,
  onChanged,
}: {
  registry: Registry | null;
  selectedRobot?: string;
  onSelectRobot?: (name: string) => void;
  onNewProject: (preset?: NewProjectPreset) => void;
  onNavigate: (route: string) => void;
  onChanged: () => void;
}) {
  const { t, lang } = useI18n();
  const bodies = registry?.bodies || [];
  const [localSelected, setLocalSelected] = useState(selectedRobot || "");
  const [hardwareDrawerOpen, setHardwareDrawerOpen] = useState(false);
  const [policyJobs, setPolicyJobs] = useState<
    Record<string, { id: string; state: string; detail?: string }>
  >({});
  const [policyFeedback, setPolicyFeedback] = useState("");
  const [policyError, setPolicyError] = useState("");

  useEffect(() => {
    moduleCatalog()
      .then((cat) => {
        const active: Record<string, { id: string; state: string; detail?: string }> = {};
        for (const job of cat.jobs || []) {
          if (
            job.kind === "official_motion_policy" &&
            job.policy_id &&
            !["complete", "failed", "cancelled"].includes(job.state)
          ) {
            active[job.policy_id] = {
              id: job.id,
              state: job.state,
              detail: job.message || job.phase,
            };
          }
        }
        if (Object.keys(active).length > 0) {
          setPolicyJobs((prev) => ({ ...active, ...prev }));
        }
      })
      .catch(() => {});
  }, []);

  useEffect(() => {
    const running = Object.entries(policyJobs).filter(
      ([, j]) => !["complete", "failed", "cancelled"].includes(j.state),
    );
    if (!running.length) return;
    const timer = setInterval(async () => {
      for (const [policyId, job] of running) {
        try {
          const next = await moduleJobStatus(job.id);
          setPolicyJobs((prev) => ({
            ...prev,
            [policyId]: { id: job.id, state: next.state, detail: next.message || next.phase },
          }));
          if (next.state === "complete") {
            setPolicyFeedback(t("NERV pre-trained policy imported and verified."));
            onChanged();
          }
        } catch {
          /* ignore transient poll error */
        }
      }
    }, 1500);
    return () => clearInterval(timer);
  }, [policyJobs, onChanged, t]);

  const effectiveSelected =
    selectedRobot && bodies.some((b) => b.name === selectedRobot)
      ? selectedRobot
      : localSelected && bodies.some((b) => b.name === localSelected)
        ? localSelected
        : bodies[0]?.name || "";

  function chooseRobot(name: string) {
    setLocalSelected(name);
    onSelectRobot?.(name);
  }

  const selected: BodySpec | null =
    bodies.find((b) => b.name === effectiveSelected) || bodies[0] || null;

  const compatibleWorlds = useMemo(() => {
    if (!registry || !selected) return [];
    const readyList = compatibleWorldsForRobot(registry, selected.name);
    const readyNames = new Set(readyList.map((w) => w.name));
    const declaredOnly = registry.worlds.filter(
      (w) =>
        !readyNames.has(w.name) &&
        Boolean(w.supports && Object.prototype.hasOwnProperty.call(w.supports, selected.name)),
    );
    return [...readyList, ...declaredOnly]
      .sort((a, b) => {
        if (a.kind === "real" && b.kind !== "real") return -1;
        if (b.kind === "real" && a.kind !== "real") return 1;
        return 0;
      })
      .map((world) => ({
        world,
        ready: readyNames.has(world.name),
      }));
  }, [registry, selected?.name]);

  const firstReadyWorld = compatibleWorlds.find((entry) => entry.ready)?.world;

  useEffect(() => {
    setHardwareDrawerOpen(false);
    setPolicyError("");
    setPolicyFeedback("");
  }, [selected?.name]);

  async function handleInstallOfficialPolicy(policyId: string) {
    setPolicyError("");
    setPolicyFeedback("");
    try {
      const job = await installOfficialMotionPolicy(policyId);
      setPolicyJobs((prev) => ({
        ...prev,
        [policyId]: { id: job.id, state: job.state || "queued" },
      }));
    } catch (e) {
      setPolicyError((e as Error).message);
    }
  }

  if (!selected) {
    return (
      <div className="console-page">
        <div className="project-empty">
          <h2>{t("No robots registered")}</h2>
          <p>{t("Install a runtime component or check your NERV registry.")}</p>
        </div>
      </div>
    );
  }

  const realBus = selected.buses?.real;
  const realEnabled = Boolean(realBus?.enabled);
  const isLeRobotProvider = Boolean(realBus?.provider?.startsWith("lerobot"));
  const isRos2Provider = realBus?.provider === "ros2" || realBus?.kind === "ros2";
  const policyState = bodyPolicyState(selected, registry);
  const activePolicyJob =
    policyState.policyId ? policyJobs[policyState.policyId] : undefined;
  const isPolicyInstalling = Boolean(
    activePolicyJob && !["failed", "cancelled", "complete"].includes(activePolicyJob.state),
  );
  const hardwareProfile = robotHardwareProfile(selected, lang);
  const actions = selected.actions || [];

  return (
    <div className="showroom-layout">
      {/* Minimalist Left Roster: clean thumbnail + robot name only */}
      <aside className="showroom-roster" aria-label={t("Robot roster")}>
        <div className="showroom-roster-header">
          <h1>{t("Robots")}</h1>
          <span className="roster-count">{bodies.length}</span>
        </div>
        <div className="showroom-roster-list">
          {bodies.map((b) => {
            const active = b.name === selected.name;
            const displayName = robotShortName(b, lang);
            return (
              <button
                key={b.name}
                type="button"
                className={`showroom-roster-item ${active ? "showroom-roster-item-active" : ""}`}
                aria-current={active ? "true" : undefined}
                onClick={() => chooseRobot(b.name)}
              >
                <div className="showroom-roster-thumb">
                  {b.preview?.poster ? (
                    <img src={b.preview.poster} alt={displayName} />
                  ) : (
                    <NavigationIcon name="robot" className="h-4 w-4 opacity-60" />
                  )}
                </div>
                <span className="showroom-roster-name">{displayName}</span>
              </button>
            );
          })}
        </div>
      </aside>

      {/* Center Interactive 3D Stage */}
      <section className="showroom-center">
        <header className="showroom-center-header">
          <div className="min-w-0">
            <h2>{robotShortName(selected, lang)}</h2>
            <p className="showroom-subtitle">
              <span>{t(robotFamilyLabelKey(selected.family))}</span>
              <span aria-hidden="true">·</span>
              <span>{realEnabled ? t("Real World + Sim") : t("Simulation only")}</span>
              {selected.label && selected.label !== robotShortName(selected, lang) && (
                <>
                  <span aria-hidden="true">·</span>
                  <span className="truncate">{selected.label.split("(")[0].trim()}</span>
                </>
              )}
            </p>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            {realEnabled && (
              <button
                type="button"
                className="nerv-control action action-sm"
                onClick={() => setHardwareDrawerOpen((v) => !v)}
              >
                {hardwareDrawerOpen ? t("Hide hardware setup") : t("Configure Physical Hardware")}
              </button>
            )}
            <button
              type="button"
              className="nerv-control nerv-primary action action-sm"
              disabled={policyState.kind === "validation_gated"}
              onClick={() =>
                onNewProject({
                  robot: selected.name,
                  world: firstReadyWorld?.name,
                })
              }
            >
              {t("New project")}
            </button>
          </div>
        </header>

        <RobotShowroomStage
          key={selected.name}
          robotName={selected.name}
          label={selected.label || selected.name}
          preview={selected.preview}
        />

        {hardwareDrawerOpen && realEnabled && (
          <div className="showroom-hardware-drawer">
            {isLeRobotProvider ? (
              <RuntimeSetup registry={registry} onChanged={onChanged} />
            ) : isRos2Provider ? (
              <Ros2DeviceSetup key={selected.name} body={selected} onSaved={onChanged} />
            ) : (
              <div className="space-y-2 text-sm">
                <h3 className="font-semibold">{t("Physical hardware adapter")}</h3>
                <p className="muted">
                  {t("Provider")}: <code>{realBus?.provider || realBus?.kind}</code>
                </p>
              </div>
            )}
          </div>
        )}
      </section>

      {/* Right Structured Inspector */}
      <aside className="showroom-inspector">
        <div className="space-y-6">
          {/* Single clean status / policy card when relevant */}
          {policyState.kind === "validation_gated" && (
            <div role="status" className="inspector-notice">
              <div className="inspector-notice-title">
                <span className="status-dot status-dot-amber" aria-hidden="true" />
                <strong>{t("3D preview only · Safety contract in validation")}</strong>
              </div>
              <p className="inspector-notice-body">
                {t(
                  "This profile currently provides 3D model and control interface preview. Motion stays safely locked until velocity envelope and stopping checks pass verification.",
                )}
              </p>
            </div>
          )}

          {policyState.kind === "official_installable" && (
            <div role="status" className="inspector-notice inspector-notice-policy">
              <div className="inspector-notice-title">
                <span className="status-dot status-dot-blue" aria-hidden="true" />
                <strong>{t("NERV Motion Policy")}</strong>
              </div>
              <p className="inspector-notice-body">
                {t(
                  "NERV provides pre-trained motion policies (such as {policy}), with more actions coming soon. You can also import your own ONNX policy.",
                  { policy: policyState.policyId },
                )}
              </p>
              <div className="flex flex-wrap gap-2 pt-1">
                <button
                  type="button"
                  className="nerv-control nerv-primary action action-xs"
                  disabled={isPolicyInstalling}
                  onClick={() => handleInstallOfficialPolicy(policyState.policyId)}
                >
                  {isPolicyInstalling
                    ? `${t("Importing…")}${activePolicyJob?.state ? ` (${t(activePolicyJob.state)})` : ""}`
                    : t("Import NERV Pre-trained Policy")}
                </button>
                <button
                  type="button"
                  className="nerv-control action action-xs"
                  onClick={() => onNavigate("library/policies")}
                >
                  {t("Import Custom Policy")}
                </button>
              </div>
            </div>
          )}

          {policyState.kind === "custom_import_needed" && (
            <div role="status" className="inspector-notice">
              <div className="inspector-notice-title">
                <span className="status-dot status-dot-neutral" aria-hidden="true" />
                <strong>{t("No motion policy bound yet")}</strong>
              </div>
              <p className="inspector-notice-body">
                {t(
                  "Import and verify a compatible policy in the Policy Library before launching motion tasks.",
                )}
              </p>
              <div className="pt-1">
                <button
                  type="button"
                  className="nerv-control action action-xs"
                  onClick={() => onNavigate("library/policies")}
                >
                  {t("Open Policy Library")}
                </button>
              </div>
            </div>
          )}

          {policyFeedback && (
            <p role="status" className="text-xs state-text-live">
              {policyFeedback}
            </p>
          )}
          {policyError && (
            <p role="alert" className="text-xs error-text">
              {policyError}
            </p>
          )}

          {/* Overview */}
          <section className="space-y-2">
            <h3 className="inspector-label">{t("Overview")}</h3>
            <p className="text-[13px] leading-relaxed text-neutral-300">
              {localizedField(lang, selected.description, selected.description_zh) ||
                localizedField(lang, selected.tagline, selected.tagline_zh) ||
                selected.label}
            </p>
          </section>

          {/* Clean Specifications Table */}
          <section className="space-y-2">
            <h3 className="inspector-label">{t("Specifications")}</h3>
            <dl className="spec-dl">
              <div>
                <dt>{t("Support")}</dt>
                <dd>{realEnabled ? t("Real World + Sim") : t("Simulation only")}</dd>
              </div>
              <div>
                <dt>{t("Control bus")}</dt>
                <dd className="font-mono text-xs">{busSummaryLabel(selected)}</dd>
              </div>
              <div>
                <dt>{t("NERV Motion Policy")}</dt>
                <dd>
                  {policyState.kind === "validation_gated"
                    ? t("In validation")
                    : policyState.kind === "ready"
                      ? `${t("Ready")} · ${policyState.policyId}`
                      : policyState.kind === "official_installable"
                        ? `${t("NERV pre-trained")} · ${policyState.policyId}`
                        : policyState.kind === "custom_import_needed"
                          ? t("Not imported")
                          : t("Built-in primitives")}
                </dd>
              </div>
              <div>
                <dt>{t("Profile ID")}</dt>
                <dd className="font-mono text-xs text-neutral-400">{selected.name}</dd>
              </div>
            </dl>
          </section>

          {/* Sensors (real hardware configuration specs) */}
          {hardwareProfile.sensors.length > 0 && (
            <section className="space-y-2">
              <div className="flex items-center justify-between gap-2">
                <h3 className="inspector-label">{t("Sensors")}</h3>
                <span className="spec-chip">{t(hardwareProfile.configTagKey)}</span>
              </div>
              <div className="sensor-spec-list">
                {hardwareProfile.sensors.map((s) => (
                  <div key={s.key} className="sensor-spec-row">
                    <span className="sensor-spec-name">{s.name}</span>
                    {s.spec && <span className="sensor-spec-detail">{s.spec}</span>}
                  </div>
                ))}
              </div>
            </section>
          )}

          {/* Controllable Actions (explicitly distinguishing NERV pre-trained vs primitives) */}
          {actions.length > 0 && (
            <section className="space-y-2">
              <div className="flex items-center justify-between gap-2">
                <h3 className="inspector-label">{t(hardwareProfile.actionsTitleKey)}</h3>
                {hardwareProfile.usesNervPretrainedActions && (
                  <span className="spec-chip">{t("NERV pre-trained")}</span>
                )}
              </div>
              <div className="flex flex-wrap gap-1.5">
                {actions.map((a) => (
                  <span key={a.name} className="spec-chip spec-chip-mono" title={a.description}>
                    {a.name}
                  </span>
                ))}
              </div>
              {hardwareProfile.actionsNoteKey && (
                <p className="text-[11.5px] leading-relaxed text-neutral-400">
                  {t(hardwareProfile.actionsNoteKey)}
                </p>
              )}
            </section>
          )}

          {/* Compatible Worlds */}
          <section className="space-y-2.5">
            <div className="flex items-center justify-between">
              <h3 className="inspector-label">{t("Compatible maps")}</h3>
              <span className="text-xs text-neutral-400 tabular-nums">
                {compatibleWorlds.length}
              </span>
            </div>

            {compatibleWorlds.length === 0 ? (
              <div className="inspector-empty-box">
                <p>{t("No compatible worlds installed yet.")}</p>
                <button
                  type="button"
                  className="nerv-control action action-xs"
                  onClick={() => onNavigate("worlds")}
                >
                  {t("Browse worlds")}
                </button>
              </div>
            ) : (
              <div className="space-y-2">
                {compatibleWorlds.map(({ world: w, ready }) => (
                  <article key={w.name} className="showroom-world-card">
                    <button
                      type="button"
                      className="showroom-world-thumb"
                      onClick={() => onNavigate(`worlds/${encodeURIComponent(w.name)}`)}
                      aria-label={localizedField(lang, w.label, w.label_zh) || w.name}
                    >
                      {w.cover ? (
                        <img
                          src={w.cover}
                          alt={localizedField(lang, w.label, w.label_zh) || w.name}
                        />
                      ) : (
                        <NavigationIcon name="world" className="h-4 w-4 opacity-50" />
                      )}
                    </button>
                    <div className="min-w-0 flex-1 flex flex-col justify-between gap-1.5">
                      <button
                        type="button"
                        className="text-left text-[13px] font-medium truncate hover:underline"
                        onClick={() => onNavigate(`worlds/${encodeURIComponent(w.name)}`)}
                      >
                        {worldShortName(w, lang)}
                      </button>
                      <div className="flex flex-wrap items-center gap-1.5">
                        {ready && (
                          <button
                            type="button"
                            className="nerv-control nerv-primary action action-xs"
                            onClick={() => onNewProject({ robot: selected.name, world: w.name })}
                          >
                            {t("New project")}
                          </button>
                        )}
                        <button
                          type="button"
                          className="nerv-control action action-xs"
                          onClick={() => onNavigate(`worlds/${encodeURIComponent(w.name)}`)}
                        >
                          {t("View world")}
                        </button>
                      </div>
                    </div>
                  </article>
                ))}
              </div>
            )}
          </section>
        </div>
      </aside>
    </div>
  );
}
