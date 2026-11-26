"use client";
import { useEffect, useRef, useState } from "react";
import {
  changeWorld,
  getWorldControl,
  type PropertySchema,
  type SessionSummary,
  type WorldDescriptor,
} from "@/lib/api";
import { reconfigureWorld, type Project } from "@/lib/projects";
import { localizeError } from "@/lib/workbench";
import { useI18n } from "@/lib/i18n";
import WorldProperties from "./WorldProperties";

function defaultValuesForSchema(schema: PropertySchema | undefined): Record<string, unknown> {
  const out: Record<string, unknown> = {};
  for (const [key, field] of Object.entries(schema?.properties ?? {})) {
    if (field.default !== undefined) out[key] = field.default;
    else if (field.oneOf?.length) out[key] = field.oneOf[0].const;
    else if (field.enum?.length) out[key] = field.enum[0];
    else if (field.type === "boolean") out[key] = false;
  }
  return out;
}

function buildCommandDefaults(data: WorldDescriptor): Record<string, Record<string, unknown>> {
  const initialCmds: Record<string, Record<string, unknown>> = {};
  for (const cmd of data.commands ?? []) {
    if (cmd.name !== "rebuild") {
      initialCmds[cmd.name] = defaultValuesForSchema(cmd.parameters);
    }
  }
  return initialCmds;
}

const COMMAND_LABELS: Record<string, string> = {
  reset: "Reset world",
  time: "Apply lighting phase",
  set_traffic_light: "Set traffic light",
  set_junction_sign: "Set junction sign",
  set_drone_aero: "Apply Drone Aero",
};

export default function WorldControlPanel({
  session,
  worldInstanceId,
  isMultiRobot = false,
  isSingleNode = false,
  onProjectChanged,
  onChanged,
}: {
  session: SessionSummary;
  worldInstanceId?: string | null;
  isMultiRobot?: boolean;
  isSingleNode?: boolean;
  onProjectChanged?: (p: Project) => void;
  onChanged?: () => void;
}) {
  const { t } = useI18n();
  const [descriptor, setDescriptor] = useState<WorldDescriptor | null>(null);
  const [values, setValues] = useState<Record<string, unknown>>({});
  const [commandValues, setCommandValues] = useState<Record<string, Record<string, unknown>>>({});
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [busy, setBusy] = useState(false);
  const pendingNoticeRef = useRef("");

  useEffect(() => {
    let gone = false;
    setDescriptor(null);
    setValues({});
    setCommandValues({});
    setError("");
    if (pendingNoticeRef.current) {
      setNotice(pendingNoticeRef.current);
      pendingNoticeRef.current = "";
    } else {
      setNotice("");
    }
    getWorldControl(session.id)
      .then((data) => {
        if (gone) return;
        setDescriptor(data);
        setValues({
          ...defaultValuesForSchema(data.configuration),
          ...(data.state?.configuration ?? {}),
        });
        setCommandValues(buildCommandDefaults(data));
      })
      .catch((e) => {
        if (!gone) setError(localizeError(e, t));
      });
    return () => {
      gone = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [session.id]);

  async function applyReconfigure() {
    if (!descriptor) return;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      if (worldInstanceId && isSingleNode) {
        // Fix C12: Use managed single-world reconfigure endpoint directly when single_node worldInstanceId is bound
        const rebuilt = await reconfigureWorld(worldInstanceId, values);
        const msg = t("Scene reconfigured and rebuilt in standby.");
        pendingNoticeRef.current = msg;
        setNotice(msg);
        if (rebuilt?.project) onProjectChanged?.(rebuilt.project);
      } else {
        const result = await changeWorld(session.id, descriptor, "rebuild", values);
        if (result.session) {
          window.dispatchEvent(
            new CustomEvent("nerv-instance-created", { detail: result.session.id }),
          );
        }
        const msg = t("Scene rebuilt with updated objects.");
        pendingNoticeRef.current = msg;
        setNotice(msg);
      }
      onChanged?.();
    } catch (e) {
      setError(localizeError(e, t));
      try {
        setDescriptor(await getWorldControl(session.id));
      } catch {
        setDescriptor(null);
      }
    } finally {
      setBusy(false);
    }
  }

  async function applyCommand(command: string, arguments_: Record<string, unknown>) {
    if (!descriptor) return;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const result = await changeWorld(session.id, descriptor, command, arguments_);
      setNotice(result.message ? t(result.message) : t("World change applied."));
      const refreshed = await getWorldControl(session.id);
      setDescriptor(refreshed);
      setCommandValues(buildCommandDefaults(refreshed));
      onChanged?.();
    } catch (e) {
      setError(localizeError(e, t));
      try {
        setDescriptor(await getWorldControl(session.id));
      } catch {
        setDescriptor(null);
      }
    } finally {
      setBusy(false);
    }
  }

  const hasConfiguration = Boolean(
    descriptor && Object.keys(descriptor.configuration?.properties ?? {}).length > 0,
  );
  const dynamicCommands = (descriptor?.commands ?? []).filter(
    (c) => c.name !== "rebuild" && (!isMultiRobot || c.name !== "reset"),
  );

  return (
    <section className="teleop-card space-y-3 text-xs" aria-label={t("World control")}>
      <div className="flex items-center justify-between gap-2">
        <strong className="text-xs">{t("World Controls")}</strong>
        <span className="state-pill state-pill-sim text-[10px]">{t("Simulation only")}</span>
      </div>

      {!descriptor && !error && <p className="muted text-xs">{t("Loading world controls…")}</p>}

      {descriptor && (
        <fieldset disabled={busy} className="space-y-4">
          {hasConfiguration && (
            <div className="space-y-2.5">
              <span className="inspector-label block">{t("Scene Objects & Configuration")}</span>
              <p className="text-[11px] text-neutral-400">
                {t("Changing scene objects stops active tasks and rebuilds the scene in standby.")}
              </p>
              <WorldProperties
                schema={descriptor.configuration}
                values={values}
                onChange={setValues}
              />
              <button
                type="button"
                onClick={() => void applyReconfigure()}
                className="nerv-control nerv-primary action action-sm w-full"
              >
                {busy ? t("Rebuilding scene…") : t("Apply & Rebuild Scene")}
              </button>
            </div>
          )}

          {dynamicCommands.length > 0 && (
            <div
              className={`space-y-3 ${hasConfiguration ? "border-t border-neutral-800 pt-3" : ""}`}
            >
              <span className="inspector-label block">{t("Live Scene Commands")}</span>
              {dynamicCommands.map((cmd) => {
                const hasParams = Object.keys(cmd.parameters?.properties ?? {}).length > 0;
                const labelKey = COMMAND_LABELS[cmd.name] || cmd.name;
                const isDroneAero = cmd.name === "set_drone_aero";
                const aeroEnabled = Boolean(descriptor.state?.drone_aero?.enabled);
                return (
                  <div
                    key={cmd.name}
                    className="rounded-xl border border-neutral-800 bg-neutral-950/50 p-2.5 space-y-2"
                  >
                    {isDroneAero && (
                      <div className="flex items-center justify-between gap-2">
                        <span className="font-medium text-neutral-200">{t("Drone Aero Physics")}</span>
                        <span
                          className={`state-pill text-[10px] ${
                            aeroEnabled ? "state-pill-live" : "state-pill-neutral"
                          }`}
                        >
                          {aeroEnabled ? t("Aero ON") : t("Ideal Rigid-Body")}
                        </span>
                      </div>
                    )}
                    {cmd.description && (
                      <p className="text-[11px] text-neutral-400">{t(cmd.description)}</p>
                    )}
                    {hasParams && (
                      <WorldProperties
                        schema={cmd.parameters}
                        values={commandValues[cmd.name] ?? {}}
                        onChange={(v) =>
                          setCommandValues((prev) => ({ ...prev, [cmd.name]: v }))
                        }
                      />
                    )}
                    <button
                      type="button"
                      onClick={() => void applyCommand(cmd.name, commandValues[cmd.name] ?? {})}
                      className={`nerv-control action action-sm w-full ${
                        cmd.name === "reset" ? "nerv-warning" : ""
                      }`}
                    >
                      {t(labelKey)}
                    </button>
                  </div>
                );
              })}
            </div>
          )}

          {!hasConfiguration && dynamicCommands.length === 0 && (
            <p className="muted text-xs">{t("This simulation world exposes no live scene commands.")}</p>
          )}
        </fieldset>
      )}

      {busy && (
        <p role="status" className="text-[11px] text-neutral-400">
          {t("Applying world change…")}
        </p>
      )}
      {notice && (
        <p role="status" className="text-[11px] state-text-live">
          {notice}
        </p>
      )}
      {error && (
        <p role="alert" className="error-text text-xs">
          {error}
        </p>
      )}
    </section>
  );
}
