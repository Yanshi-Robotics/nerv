"use client";
import { useCallback, useEffect, useState } from "react";
import {
  getRobotTask,
  listControlSchemes,
  POLL_NODES_MS,
  robotTaskOperation,
  saveControlScheme,
  selectControlScheme,
  type ControlScheme,
  type NodeInfo,
  type RobotTask,
  type SchemeOptions,
  type SessionSummary,
} from "@/lib/api";
import { NodeTrust } from "./NodeTrust";
import { useI18n } from "@/lib/i18n";

const TEMPLATE_LABELS: Record<string, string> = {
  external_vlm: "External Agent direct control",
  external_skills: "External Agent skill control",
  fixed_policy: "Fixed policy",
};

const ACTIVE_TEMPLATES = ["external_vlm", "external_skills", "fixed_policy"] as const;

const inputClass =
  "w-full rounded-lg border border-neutral-600 bg-neutral-900 p-2 text-sm";

export default function ControlSchemes({
  session,
  bodyNode,
  compact = false,
  onChanged,
  onSetup,
  offline,
}: {
  offline?: {
    robot: string;
    mode: "real" | "sim";
    actions: SchemeOptions["actions"];
  };
  session: SessionSummary | null;
  bodyNode?: NodeInfo | null;
  compact?: boolean;
  onChanged: () => void;
  onSetup?: () => void;
}) {
  const { t } = useI18n();
  const [options, setOptions] = useState<SchemeOptions>({
    schemes: [],
    actions: [],
  });
  const [task, setTask] = useState<RobotTask | null>(null);
  const [open, setOpen] = useState(!compact);
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState<Partial<ControlScheme>>({
    template: "external_vlm",
    actions: [],
    name: "",
    max_runtime_s: 120,
    action_budget: 20,
  });
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  const refresh = useCallback(async () => {
    setOptions(await listControlSchemes(session?.id));
    if (session?.id) setTask((await getRobotTask(session.id)).task);
  }, [session?.id]);

  useEffect(() => {
    refresh().catch((e) => setError((e as Error).message));
    const timer = setInterval(
      () => refresh().catch((e) => setError((e as Error).message)),
      POLL_NODES_MS,
    );
    return () => clearInterval(timer);
  }, [refresh]);

  const [previewId, setPreviewId] = useState("");
  const targetRobot = session?.robot_profile || session?.body || offline?.robot || "";
  const targetMode = session?.mode || offline?.mode || "sim";

  const filteredSchemes = options.schemes.filter(
    (s) => !targetRobot || (s.robot === targetRobot && s.mode === targetMode),
  );

  const selected = session
    ? options.selected
    : filteredSchemes.find((s) => s.id === previewId) || filteredSchemes[0] || null;
  const latest = options.schemes.find((s) => s.id === session?.control_scheme);
  const running =
    !!task && ["starting", "running", "updating", "stopping"].includes(task.status);

  const availableActions = offline?.actions?.length ? offline.actions : options.actions;

  async function perform(action: () => Promise<unknown>) {
    setBusy(true);
    setError("");
    try {
      await action();
      await refresh();
      onChanged();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }

  async function save() {
    if (!targetRobot) return;
    const result = await saveControlScheme({
      ...draft,
      robot: targetRobot,
      mode: targetMode,
      decision_model: null,
      effort: null,
    });
    if (session && !running) await selectControlScheme(session.id, result);
    setPreviewId(result.id);
    setEditing(false);
  }

  const graph = editing ? draft : selected;

  return (
    <section
      className={
        compact
          ? "shrink-0 border-b border-neutral-700 p-3 space-y-2"
          : "space-y-5"
      }
      aria-label={t("Action guardrails")}
    >
      <div className="flex items-center gap-2">
        <h2 className={compact ? "text-xs font-medium" : "text-xl font-semibold"}>
          {t("Action guardrails")}
        </h2>
        {compact && (
          <button
            className="nerv-control ml-auto text-xs underline"
            onClick={() => setOpen(!open)}
            aria-expanded={open}
          >
            {t(open ? "Close details" : "View structure")}
          </button>
        )}
      </div>

      {session?.body ? (
        <>
          {bodyNode && bodyNode.trust?.state !== "trusted" && (
            <NodeTrust
              node={bodyNode}
              onChanged={() => {
                refresh();
                onChanged();
              }}
            />
          )}
          <select
            aria-label={t("Control scheme")}
            className={inputClass}
            disabled={busy || running || session.status !== "active"}
            value={selected?.id || ""}
            onChange={(e) => {
              const scheme = filteredSchemes.find((s) => s.id === e.target.value);
              if (scheme) perform(() => selectControlScheme(session.id, scheme));
            }}
          >
            <option value="">{t("Choose a control scheme")}</option>
            {filteredSchemes.map((s) => (
              <option key={s.id} value={s.id}>
                {s.name} · {t(TEMPLATE_LABELS[s.template] || s.template)}
                {s.ready ? "" : ` · ${t("Needs setup")}`}
              </option>
            ))}
          </select>
          {selected && (
            <p className="text-xs text-neutral-400">
              {t(selected.template === "fixed_policy" ? "Fixed policy" : "External Agent")} ·{" "}
              {selected.actions.join(", ")}
            </p>
          )}
          {selected && !selected.ready && (
            <div role="status" className="text-xs state-text-warn">
              <p>{selected.reason || t("Connect and check the device first")}</p>
              {onSetup && (
                <button className="nerv-control underline mt-2" onClick={onSetup}>
                  {t("Device and policy setup")}
                </button>
              )}
            </div>
          )}
          {latest && latest.revision !== session.control_scheme_revision && (
            <button
              disabled={running || busy}
              className="nerv-control text-xs underline"
              onClick={() => perform(() => selectControlScheme(session.id, latest))}
            >
              {t("Use latest saved revision")}
            </button>
          )}
          {selected?.template === "fixed_policy" && (
            <button
              className="nerv-control nerv-primary rounded-lg px-3 py-2 text-sm"
              disabled={busy || running || !selected.ready || !session.armed}
              onClick={() =>
                perform(() =>
                  robotTaskOperation(session.id, "start", {
                    goal: selected.name,
                  }),
                )
              }
            >
              {t("Run selected policy")}
            </button>
          )}
          {selected && !session.armed && (
            <p className="text-xs text-neutral-400">
              {t("Authorize motion in Toolbox before running")}
            </p>
          )}
        </>
      ) : (
        <div className="space-y-3">
          <p className="text-sm text-neutral-400">
            {t(
              "Define bounded allowed actions, time limits, and action budgets for external agents. Saving does not connect hardware.",
            )}
          </p>
          <div className="flex flex-wrap gap-2">
            {filteredSchemes.map((s) => (
              <button
                key={s.id}
                type="button"
                className={`nerv-control action action-sm ${
                  selected?.id === s.id ? "nerv-selected" : ""
                }`}
                onClick={() => setPreviewId(s.id)}
              >
                {s.name} · v{s.revision}
              </button>
            ))}
            {filteredSchemes.length === 0 && (
              <p className="text-xs text-neutral-500">
                {t("No custom schemes saved for this robot and mode yet.")}
              </p>
            )}
          </div>
        </div>
      )}

      {task && (
        <div role="status" className="rounded-lg border border-neutral-700 p-2 text-xs space-y-1">
          <p>{task.goal}</p>
          <p>
            {t(task.status)} · {task.message}
          </p>
          {running && session && (
            <button
              className="nerv-control nerv-warning rounded border px-2 py-1"
              onClick={() => perform(() => robotTaskOperation(session.id, "cancel"))}
            >
              {t("Stop task")}
            </button>
          )}
        </div>
      )}

      {open && (
        <div className={compact ? "max-h-64 overflow-auto space-y-3" : "space-y-4"}>
          {!editing && (
            <div className="flex flex-wrap gap-2">
              <button
                type="button"
                className="nerv-control nerv-primary action action-sm"
                disabled={!targetRobot || busy}
                onClick={() => {
                  const hasPrimitives = availableActions.some((a) => a.kind === "primitive");
                  setDraft({
                    template: hasPrimitives ? "external_vlm" : "external_skills",
                    actions: [],
                    name: "",
                    max_runtime_s: 120,
                    action_budget: 20,
                  });
                  setEditing(true);
                }}
              >
                {t("Create control scheme")}
              </button>
              {selected && (
                <button
                  type="button"
                  className="nerv-control action action-sm"
                  onClick={() => {
                    const { ready, reason, structure, ...value } = latest || selected;
                    void ready;
                    void reason;
                    void structure;
                    setDraft(value);
                    setEditing(true);
                  }}
                >
                  {t("Edit next revision")}
                </button>
              )}
            </div>
          )}

          {editing && (
            <form
              className="rounded-xl border border-neutral-800 bg-neutral-900/60 p-4 space-y-3"
              onSubmit={(e) => {
                e.preventDefault();
                perform(save);
              }}
            >
              <label className="block text-xs space-y-1">
                <span>{t("Name")}</span>
                <input
                  required
                  className={inputClass}
                  value={draft.name || ""}
                  onChange={(e) => setDraft({ ...draft, name: e.target.value })}
                  placeholder={t("e.g. Safe tabletop manipulation")}
                />
              </label>

              <label className="block text-xs space-y-1">
                <span>{t("Control route")}</span>
                <select
                  className={inputClass}
                  value={draft.template}
                  onChange={(e) =>
                    setDraft({
                      ...draft,
                      template: e.target.value as ControlScheme["template"],
                      actions: [],
                    })
                  }
                >
                  {ACTIVE_TEMPLATES.map((key) => (
                    <option key={key} value={key}>
                      {t(TEMPLATE_LABELS[key])}
                    </option>
                  ))}
                </select>
              </label>

              <fieldset className="space-y-2">
                <legend className="text-xs mb-2">{t("Allowed actions")}</legend>
                {availableActions
                  .filter(
                    (a) =>
                      a.kind === (draft.template === "external_vlm" ? "primitive" : "skill"),
                  )
                  .map((a) => (
                    <label
                      key={a.name}
                      className="flex items-start gap-2 text-xs cursor-pointer"
                      title={a.description}
                    >
                      <input
                        type={draft.template === "fixed_policy" ? "radio" : "checkbox"}
                        name="actions"
                        checked={draft.actions?.includes(a.name) || false}
                        onChange={(e) =>
                          setDraft({
                            ...draft,
                            actions:
                              draft.template === "fixed_policy"
                                ? [a.name]
                                : e.target.checked
                                  ? [...(draft.actions || []), a.name]
                                  : draft.actions?.filter((x) => x !== a.name),
                          })
                        }
                      />
                      <span>
                        <code className="font-mono">{a.name}</code>{" "}
                        {a.description && (
                          <span className="text-neutral-400">— {a.description}</span>
                        )}
                      </span>
                    </label>
                  ))}
                {!availableActions.some(
                  (a) =>
                    a.kind === (draft.template === "external_vlm" ? "primitive" : "skill"),
                ) && (
                  <p className="text-xs state-text-warn">
                    {t("No matching actions for this control route on the selected robot and mode.")}
                  </p>
                )}
              </fieldset>

              <div className="grid grid-cols-2 gap-3">
                <label className="text-xs space-y-1">
                  <span>{t("Time limit (seconds)")}</span>
                  <input
                    className={inputClass}
                    type="number"
                    min="1"
                    max="3600"
                    required
                    value={draft.max_runtime_s}
                    onChange={(e) =>
                      setDraft({
                        ...draft,
                        max_runtime_s: Number(e.target.value),
                      })
                    }
                  />
                </label>
                {draft.template !== "fixed_policy" && (
                  <label className="text-xs space-y-1">
                    <span>{t("Action budget")}</span>
                    <input
                      className={inputClass}
                      type="number"
                      min="1"
                      max="1000"
                      required
                      value={draft.action_budget}
                      onChange={(e) =>
                        setDraft({
                          ...draft,
                          action_budget: Number(e.target.value),
                        })
                      }
                    />
                  </label>
                )}
              </div>

              <div className="flex gap-3 pt-1">
                <button
                  disabled={busy || !draft.actions?.length}
                  className="nerv-control nerv-primary action action-sm"
                  type="submit"
                >
                  {t("Save scheme")}
                </button>
                <button
                  type="button"
                  className="nerv-control action action-sm"
                  onClick={() => setEditing(false)}
                >
                  {t("Cancel")}
                </button>
              </div>
            </form>
          )}

          {graph && (
            <figure
              className="space-y-1.5 rounded-xl border border-neutral-800 bg-neutral-950/70 p-4 text-center text-xs"
              aria-label={t("Control scheme structure")}
            >
              <div className="rounded border border-neutral-700 p-2">
                {t("External Agent")} · MCP
              </div>
              <div aria-hidden="true">↓</div>
              <div className="rounded border border-[var(--control-focus)] p-2">
                {t("Execution layer")} · {t(TEMPLATE_LABELS[graph.template || ""] || graph.template || "")}
                <br />
                <span className="font-mono">
                  {graph.actions?.join(" / ") || t("Choose execution skills")}
                </span>
              </div>
              <div aria-hidden="true">↓</div>
              <div className="rounded border border-neutral-700 p-2">
                {t("Runtime and device")} ·{" "}
                {targetMode === "real" ? t("Real World") : t("Simulation")} ·{" "}
                {graph.max_runtime_s || 120}s / {graph.action_budget || 20} {t("actions")}
              </div>
              <figcaption className="pt-1 text-neutral-400">
                {t("Observations and execution feedback return to the workspace")}
              </figcaption>
            </figure>
          )}
        </div>
      )}

      {error && (
        <p role="alert" className="text-xs error-text">
          {error}
        </p>
      )}
    </section>
  );
}
