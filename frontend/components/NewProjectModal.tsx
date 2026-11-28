"use client";
import { useEffect, useMemo, useState } from "react";
import {
  apiErrorCode,
  installOfficialMotionPolicy,
  listControlSchemes,
  localizedField,
  type BodySpec,
  type ControlScheme,
  type Registry,
  type WorldSpec,
} from "@/lib/api";
import { bodyPolicyState, robotShortName } from "@/lib/catalog";
import {
  launchProject,
  projectRequest,
  type Project,
} from "@/lib/projects";
import { useI18n } from "@/lib/i18n";
import { hasConfigurableProperties, resolveActiveConfiguration } from "@/lib/world-config";
import NavigationIcon from "./NavigationIcon";
import WorldProperties from "./WorldProperties";

export type NewProjectPreset = {
  robot?: string;
  world?: string;
  world_configuration?: Record<string, unknown>;
};

function defaultExecutionForBody(body: BodySpec | undefined, mode: "sim" | "real"): string {
  if (!body) return "external_vlm";
  const actions = (body.actions || []).filter(
    (a) => !a.modes || a.modes.includes(mode),
  );
  if (actions.some((a) => a.kind === "primitive")) return "external_vlm";
  if (actions.some((a) => a.kind === "skill") || Object.keys(body.skills || {}).length > 0) {
    return "external_skills";
  }
  return "external_vlm";
}

export function compatibleWorldsForRobot(
  registry: Registry | null,
  robotName: string,
): WorldSpec[] {
  if (!registry || !robotName) return [];
  const list = registry.worlds.filter((w) =>
    registry.matrix.some((m) => m.body === robotName && m.world === w.name && m.ok),
  );
  // Real World is always first when supported.
  return [...list].sort((a, b) => {
    if (a.kind === "real" && b.kind !== "real") return -1;
    if (b.kind === "real" && a.kind !== "real") return 1;
    return 0;
  });
}

export default function NewProjectModal({
  open,
  registry,
  preset,
  onClose,
  onCreated,
  onNavigate,
}: {
  open: boolean;
  registry: Registry | null;
  preset?: NewProjectPreset | null;
  onClose: () => void;
  onCreated: (project: Project, launched: boolean) => void;
  onNavigate: (route: string) => void;
}) {
  const { t, lang } = useI18n();
  const bodies = registry?.bodies || [];

  const [robot, setRobot] = useState("");
  const [world, setWorld] = useState("");
  const [worldConfig, setWorldConfig] = useState<Record<string, unknown>>({});
  const [name, setName] = useState("");
  const [nameDirty, setNameDirty] = useState(false);
  const [notes, setNotes] = useState("");
  const [schemeId, setSchemeId] = useState("");
  const [schemes, setSchemes] = useState<ControlScheme[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [conflictWorldId, setConflictWorldId] = useState<string | null>(null);
  const [savedProject, setSavedProject] = useState<Project | null>(null);

  // Initialize modal fields ONLY when opening or preset changes — never reset on 3s registry polling!
  useEffect(() => {
    if (!open) return;
    setError("");
    setConflictWorldId(null);
    setSavedProject(null);
    setNameDirty(false);
    setNotes("");
    setSchemeId("");
    const currentBodies = registry?.bodies || [];
    const initialRobot =
      preset?.robot && currentBodies.some((b) => b.name === preset.robot)
        ? preset.robot
        : currentBodies[0]?.name || "";
    setRobot(initialRobot);
    const worlds = compatibleWorldsForRobot(registry, initialRobot);
    const initialWorld =
      preset?.world && worlds.some((w) => w.name === preset.world)
        ? preset.world
        : worlds[0]?.name || "";
    setWorld(initialWorld);
    listControlSchemes()
      .then((res) => setSchemes(res.schemes || []))
      .catch(() => {});
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, preset?.robot, preset?.world]);

  // If registry arrives after modal opened before bodies loaded, pick initial robot once.
  useEffect(() => {
    if (!open || robot || bodies.length === 0) return;
    const initialRobot =
      preset?.robot && bodies.some((b) => b.name === preset.robot)
        ? preset.robot
        : bodies[0].name;
    setRobot(initialRobot);
    const worlds = compatibleWorldsForRobot(registry, initialRobot);
    const initialWorld =
      preset?.world && worlds.some((w) => w.name === preset.world)
        ? preset.world
        : worlds[0]?.name || "";
    setWorld(initialWorld);
  }, [open, robot, bodies, preset?.robot, preset?.world, registry]);

  const compatibleWorlds = useMemo(
    () => compatibleWorldsForRobot(registry, robot),
    [registry, robot],
  );

  useEffect(() => {
    if (!open) return;
    if (world && compatibleWorlds.some((w) => w.name === world)) return;
    setWorld(compatibleWorlds[0]?.name || "");
  }, [open, robot, compatibleWorlds]);

  const selectedBody = bodies.find((b) => b.name === robot);
  const selectedWorld = compatibleWorlds.find((w) => w.name === world);
  const mode: "sim" | "real" = selectedWorld?.kind === "real" ? "real" : "sim";
  const selectedWorldSchema = selectedWorld?.configuration?.schema;
  const worldIsConfigurable = mode === "sim" && hasConfigurableProperties(selectedWorldSchema);

  // Sync initial world_configuration whenever the modal opens or selected world changes.
  useEffect(() => {
    if (!open || !selectedWorld || mode !== "sim" || !hasConfigurableProperties(selectedWorldSchema)) {
      setWorldConfig({});
      return;
    }
    const seed =
      preset?.world === selectedWorld.name && preset?.world_configuration
        ? preset.world_configuration
        : {};
    setWorldConfig(resolveActiveConfiguration(selectedWorldSchema, seed));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, selectedWorld?.name, preset?.world, preset?.world_configuration]);

  useEffect(() => {
    if (!open || nameDirty) return;
    if (!selectedBody || !selectedWorld) {
      setName("");
      return;
    }
    const rLabel = selectedBody.label.split("(")[0].trim() || selectedBody.name;
    const wLabel = localizedField(lang, selectedWorld.label, selectedWorld.label_zh) || selectedWorld.name;
    setName(`${rLabel} · ${wLabel}`.slice(0, 100));
  }, [open, nameDirty, selectedBody, selectedWorld, lang]);

  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape" && !busy) onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [open, busy, onClose]);

  if (!open) return null;

  const matchingSchemes = schemes.filter((s) => s.robot === robot && s.mode === mode);
  const canSubmit = Boolean(!busy && robot && selectedWorld && name.trim());

  async function submit(shouldLaunch: boolean) {
    if (!canSubmit || !selectedWorld) return;
    setBusy(true);
    setError("");
    setConflictWorldId(null);
    try {
      const chosenScheme = matchingSchemes.find((s) => s.id === schemeId);
      const execution = chosenScheme
        ? chosenScheme.template === "fixed_policy"
          ? "act"
          : chosenScheme.template
        : defaultExecutionForBody(selectedBody, mode);

      const activeWorldConfig = worldIsConfigurable
        ? resolveActiveConfiguration(selectedWorldSchema, worldConfig)
        : {};

      const created =
        savedProject ??
        (await projectRequest<Project>("projects", "POST", {
          name: name.trim(),
          mode,
          robot,
          world: mode === "sim" ? selectedWorld.name : "",
          execution,
          ...(mode === "sim" && Object.keys(activeWorldConfig).length > 0
            ? { world_configuration: activeWorldConfig }
            : {}),
          ...(notes.trim() ? { notes: notes.trim() } : {}),
          ...(chosenScheme ? { scheme: chosenScheme.id, scheme_revision: chosenScheme.revision } : {}),
        }));

      if (shouldLaunch && mode === "sim") {
        try {
          const launched = await launchProject(created.id);
          onCreated(launched.project, true);
          onClose();
          return;
        } catch (launchErr) {
          setSavedProject(created);
          if (apiErrorCode(launchErr) === "single_active_world_conflict") {
            const payload = (launchErr as { payload?: Record<string, unknown> })?.payload;
            const message = (launchErr as Error)?.message || "";
            setConflictWorldId(String(payload?.world_instance_id || ""));
            setError(
              `${t("Project saved, but this scene already has an active instance.")} ${message}`,
            );
            return;
          }
          setError(`${t("Project saved, but launch failed:")} ${(launchErr as Error).message}`);
          return;
        }
      }

      // Real World opens the project workbench for pre-power safety checks; Save Only stays or opens smoothly.
      onCreated(created, shouldLaunch);
      onClose();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }

  return (
    <div
      className="nerv-modal-backdrop"
      role="dialog"
      aria-modal="true"
      aria-label={t("New project")}
      onClick={(e) => {
        if (e.target === e.currentTarget && !busy) onClose();
      }}
    >
      <div className="nerv-modal nerv-modal-lg">
        <header className="nerv-modal-header">
          <div>
            <h2>{t("New project")}</h2>
            <p className="muted">
              {t("Pick a robot and a world map. Real World appears first whenever hardware support is available.")}
            </p>
          </div>
          <button
            className="nerv-control icon-button"
            onClick={onClose}
            disabled={busy}
            aria-label={t("Close")}
          >
            <NavigationIcon name="close" />
          </button>
        </header>

        <div className="nerv-modal-body space-y-6">
          {/* Step 1: Robot */}
          <section className="space-y-3">
            <div className="modal-step-title">
              <span className="step-num">1</span>
              <h3>{t("Choose robot")}</h3>
            </div>
            <div className="picker-grid-robots">
              {bodies.map((b) => {
                const isSelected = b.name === robot;
                const realCapable = Boolean(b.buses.real?.enabled);
                return (
                  <button
                    key={b.name}
                    type="button"
                    className={`picker-card ${isSelected ? "picker-card-selected" : ""}`}
                    onClick={() => {
                      setRobot(b.name);
                      setSchemeId("");
                    }}
                  >
                    <div className="picker-thumb-robot">
                      {b.preview?.poster ? (
                        <img src={b.preview.poster} alt={b.label || b.name} />
                      ) : (
                        <NavigationIcon name="robot" />
                      )}
                    </div>
                    <div className="min-w-0 flex-1 text-left">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <strong className="truncate text-sm">{robotShortName(b, lang)}</strong>
                        {realCapable && (
                          <span className="state-pill state-pill-real">{t("Real World")}</span>
                        )}
                      </div>
                      <p className="mt-1 line-clamp-2 text-xs text-neutral-400">
                        {localizedField(lang, b.tagline, b.tagline_zh) || b.family}
                      </p>
                    </div>
                  </button>
                );
              })}
            </div>
          </section>

          {/* Step 2: Map / World */}
          <section className="space-y-3">
            <div className="modal-step-title">
              <span className="step-num">2</span>
              <h3>{t("Choose map / world")}</h3>
            </div>
            {compatibleWorlds.length === 0 ? (
              <div className="rounded-xl border border-dashed border-neutral-700 p-4 text-sm text-neutral-400 space-y-2">
                {selectedBody?.actuators?.deployment_status === "needs_validation" ? (
                  <p>
                    {t(
                      "3D preview only: motion control remains safely gated while the deployment safety contract is under validation.",
                    )}
                  </p>
                ) : selectedBody?.policy_error ? (
                  (() => {
                    const ps = bodyPolicyState(selectedBody, registry);
                    return (
                      <div className="space-y-2.5">
                        <p className="font-medium text-neutral-200">{t("NERV Motion Policy")}</p>
                        <p>
                          {ps.kind === "official_installable"
                            ? t(
                                "NERV provides pre-trained motion policies (such as {policy}), with more actions coming soon. You can also import your own ONNX policy.",
                                { policy: ps.policyId },
                              )
                            : t(
                                "Import and verify a compatible policy in the Policy Library before launching motion tasks.",
                              )}
                        </p>
                        <div className="flex flex-wrap gap-2 pt-0.5">
                          {ps.kind === "official_installable" && ps.policyId && (
                            <button
                              type="button"
                              className="nerv-control nerv-primary action action-sm"
                              disabled={busy}
                              onClick={async () => {
                                setBusy(true);
                                setError("");
                                try {
                                  await installOfficialMotionPolicy(ps.policyId);
                                  onClose();
                                  onNavigate("library/policies");
                                } catch (e) {
                                  setError((e as Error).message);
                                } finally {
                                  setBusy(false);
                                }
                              }}
                            >
                              {t("Import NERV Pre-trained Policy")}
                            </button>
                          )}
                          <button
                            type="button"
                            className="nerv-control action action-sm"
                            onClick={() => {
                              onClose();
                              onNavigate("library/policies");
                            }}
                          >
                            {t("Import Custom Policy")}
                          </button>
                        </div>
                      </div>
                    );
                  })()
                ) : (
                  <>
                    <p>{t("No compatible worlds are currently installed for this robot.")}</p>
                    <button
                      type="button"
                      className="nerv-control action mt-1"
                      onClick={() => {
                        onClose();
                        onNavigate("library/components");
                      }}
                    >
                      {t("Open component library")}
                    </button>
                  </>
                )}
              </div>
            ) : (
              <div className="picker-grid-worlds">
                {compatibleWorlds.map((w) => {
                  const isSelected = w.name === world;
                  const isReal = w.kind === "real";
                  return (
                    <button
                      key={w.name}
                      type="button"
                      className={`picker-world-card ${isSelected ? "picker-card-selected" : ""}`}
                      onClick={() => {
                        setWorld(w.name);
                        setSchemeId("");
                      }}
                    >
                      <div className="picker-world-cover">
                        {w.cover ? (
                          <img
                            src={w.cover}
                            alt={localizedField(lang, w.label, w.label_zh)}
                          />
                        ) : (
                          <div className="picker-world-cover-fallback">
                            <NavigationIcon name="world" />
                          </div>
                        )}
                        <span
                          className={`state-pill picker-world-badge ${
                            isReal ? "state-pill-real" : "state-pill-sim"
                          }`}
                        >
                          {isReal ? t("Real World") : t("Simulation")}
                        </span>
                      </div>
                      <div className="p-3 text-left">
                        <strong className="block truncate text-sm">
                          {localizedField(lang, w.label, w.label_zh) || w.name}
                        </strong>
                        <p className="mt-1 line-clamp-2 text-xs text-neutral-400">
                          {localizedField(lang, w.description, w.description_zh)}
                        </p>
                      </div>
                    </button>
                  );
                })}
              </div>
            )}

            {worldIsConfigurable && selectedWorldSchema && (
              <div className="rounded-xl border border-neutral-800 bg-neutral-950/40 p-4 space-y-2.5">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <strong className="text-xs font-semibold">{t("Initial scene setup")}</strong>
                  <span className="text-[11px] text-neutral-400">
                    {t("Can also be changed anytime inside Workbench → World Controls.")}
                  </span>
                </div>
                <WorldProperties
                  schema={selectedWorldSchema}
                  values={worldConfig}
                  onChange={setWorldConfig}
                />
              </div>
            )}
          </section>

          {/* Step 3: Name & Advanced */}
          <section className="space-y-3">
            <div className="modal-step-title">
              <span className="step-num">3</span>
              <h3>{t("Project name")}</h3>
            </div>
            <label className="form-label">
              {t("Name")}
              <input
                className="nerv-input"
                maxLength={120}
                value={name}
                onChange={(e) => {
                  setName(e.target.value);
                  setNameDirty(true);
                }}
                placeholder={t("Enter a project name")}
              />
            </label>

            <details className="rounded-xl border border-neutral-800 px-4 py-3">
              <summary className="cursor-pointer text-xs font-medium text-neutral-400">
                {t("Advanced · Action Guardrails")}
              </summary>
              <div className="mt-3 space-y-3">
                <label className="form-label">
                  {t("Control scheme (optional)")}
                  <select
                    className="nerv-input"
                    value={schemeId}
                    onChange={(e) => setSchemeId(e.target.value)}
                  >
                    <option value="">{t("Auto-assign default safe guardrail scheme")}</option>
                    {matchingSchemes.map((s) => (
                      <option key={s.id} value={s.id}>
                        {s.name} (v{s.revision})
                      </option>
                    ))}
                  </select>
                </label>
                <label className="form-label">
                  {t("Notes")}
                  <textarea
                    rows={2}
                    maxLength={2000}
                    className="nerv-input"
                    value={notes}
                    onChange={(e) => setNotes(e.target.value)}
                    placeholder={t("Optional experiment notes or workspace setup checklist")}
                  />
                </label>
                <p className="text-xs text-neutral-400">
                  {mode === "real"
                    ? t("Real World projects always open the pre-power safety checklist before connecting hardware.")
                    : t("NERV automatically binds a bounded external-control guardrail if you leave this on Auto.")}
                </p>
              </div>
            </details>
          </section>

          {error && (
            <div role="alert" className="state-banner state-banner-danger text-sm space-y-2">
              <p className="error-text">{error}</p>
              <div className="flex flex-wrap gap-2">
                {conflictWorldId && (
                  <button
                    type="button"
                    className="nerv-control action action-sm"
                    onClick={() => {
                      if (savedProject) onCreated(savedProject, false);
                      onClose();
                      onNavigate("worlds");
                    }}
                  >
                    {t("Manage running worlds")}
                  </button>
                )}
                {savedProject && (
                  <button
                    type="button"
                    className="nerv-control action action-sm"
                    onClick={() => {
                      onCreated(savedProject, true);
                      onClose();
                    }}
                  >
                    {t("Open")}
                  </button>
                )}
              </div>
            </div>
          )}
        </div>

        <footer className="nerv-modal-footer">
          <button
            type="button"
            className="nerv-control action"
            disabled={busy}
            onClick={onClose}
          >
            {t("Cancel")}
          </button>
          <button
            type="button"
            className="nerv-control action"
            disabled={!canSubmit}
            onClick={() => submit(false)}
          >
            {t("Save only")}
          </button>
          <button
            type="button"
            className="nerv-control nerv-primary action"
            disabled={!canSubmit}
            onClick={() => submit(true)}
          >
            {busy
              ? t("Launching…")
              : mode === "real"
                ? t("Create & Open Safety Check")
                : t("Create & Launch")}
          </button>
        </footer>
      </div>
    </div>
  );
}
