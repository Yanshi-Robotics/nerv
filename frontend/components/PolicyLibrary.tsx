"use client";
import { useEffect, useState } from "react";
import { setupDevice, SO101_ACT_RUNTIME, SO101_SMOLVLA_RUNTIME } from "@/lib/api";
import { useI18n } from "@/lib/i18n";
import DirectoryPicker from "./DirectoryPicker";
import HubPolicies from "./HubPolicies";
import MotionPolicies from "./MotionPolicies";

const FORMAT_TABS = [
  ["onnx", "ONNX Motion"],
  ["act", "LeRobot ACT"],
  ["smolvla", "SmolVLA · SO-101"],
] as const;

export default function PolicyLibrary({
  onComponents,
}: {
  onComponents: () => void;
}) {
  const { t } = useI18n();
  const [format, setFormat] = useState<"onnx" | "act" | "smolvla">("onnx");
  const [policies, setPolicies] = useState<any[]>([]);
  const [draft, setDraft] = useState({
    id: "",
    path: "",
    conditions: "",
    standard_declared: false,
  });
  const [device, setDevice] = useState("cpu");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const runtime = format === "smolvla" ? SO101_SMOLVLA_RUNTIME : SO101_ACT_RUNTIME;

  const refresh = () => setupDevice("policies", {}, runtime).then((v) => setPolicies(v.policies));

  useEffect(() => {
    let current = true;
    setError("");
    setPolicies([]);
    if (format !== "onnx") {
      setupDevice("policies", {}, runtime)
        .then((v) => {
          if (current) setPolicies(v.policies);
        })
        .catch((e) => {
          if (current) setError((e as Error).message);
        });
    }
    return () => {
      current = false;
    };
  }, [format, runtime]);

  async function perform(fn: () => Promise<unknown>) {
    setBusy(true);
    setError("");
    try {
      await fn();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      await refresh().catch(() => {});
      setBusy(false);
    }
  }

  return (
    <div className="space-y-6">
      {/* Policy Format Segmented Control */}
      <div className="world-specs-card flex flex-wrap items-center justify-between gap-4">
        <div className="space-y-1">
          <h2 className="section-title">{t("NERV Motion Policy")}</h2>
          <p className="muted text-xs">
            {t(
              "Import NERV pre-trained policies or externally trained custom policies. NERV does not train models.",
            )}
          </p>
        </div>
        <div className="orch-segment-group" role="tablist" aria-label={t("Policy format")}>
          {FORMAT_TABS.map(([id, label]) => (
            <button
              key={id}
              type="button"
              role="tab"
              aria-selected={format === id}
              className={`orch-segment ${format === id ? "orch-segment-active" : ""}`}
              onClick={() => setFormat(id)}
            >
              {t(label)}
            </button>
          ))}
        </div>
      </div>

      {format !== "smolvla" && (
        <HubPolicies
          format={format}
          onChoose={(path) => setDraft((value) => ({ ...value, path }))}
        />
      )}

      {format === "onnx" ? (
        <MotionPolicies source={draft.path} />
      ) : (
        <section className="world-specs-card space-y-4">
          <div className="space-y-1">
            <h2 className="section-title">{t("Imported policies")}</h2>
            {!policies.length && !error && (
              <p className="muted text-xs">{t("No policies imported yet.")}</p>
            )}
          </div>

          {error && (
            <div role="status" className="inspector-notice">
              <div className="inspector-notice-title">
                <span className="status-dot status-dot-amber" aria-hidden="true" />
                <strong>{t("Runtime component required")}</strong>
              </div>
              <p className="inspector-notice-body">{error}</p>
              <div className="pt-1">
                <button
                  type="button"
                  className="nerv-control action action-xs"
                  onClick={onComponents}
                >
                  {t("Open components")}
                </button>
              </div>
            </div>
          )}

          {policies
            .filter((p) => (p.format === "lerobot-smolvla") === (format === "smolvla"))
            .map((p) => (
              <article className="world-instance-card flex flex-wrap items-center justify-between gap-3" key={p.id}>
                <div>
                  <b className="text-sm">{p.id}</b>
                  <p className="muted text-xs">{p.conditions}</p>
                  <p className="text-xs mt-1">
                    {t(
                      p.check?.state === "loaded"
                        ? "Native inference check passed"
                        : "Needs setup",
                    )}
                  </p>
                </div>
                <button
                  type="button"
                  className="nerv-control action action-sm"
                  disabled={busy}
                  onClick={() =>
                    perform(() => setupDevice("check", { id: p.id, device }, runtime))
                  }
                >
                  {t("Check")}
                </button>
              </article>
            ))}

          <details open={!policies.length || !!draft.path} className="pt-2 border-t border-neutral-800">
            <summary className="cursor-pointer py-2 text-sm font-medium">
              {t("Import Custom Policy")}
            </summary>
            <div className="space-y-3 pt-2 max-w-2xl">
              {(
                [
                  ["id", "Policy ID"],
                  ["conditions", "Task and starting conditions"],
                ] as const
              ).map(([key, label]) => (
                <label className="form-label" key={key}>
                  {t(label)}
                  <input
                    className="nerv-input"
                    value={draft[key]}
                    onChange={(e) => setDraft({ ...draft, [key]: e.target.value })}
                  />
                </label>
              ))}
              <DirectoryPicker
                value={draft.path}
                onChange={(path) => setDraft({ ...draft, path })}
              />
              {draft.path && <p className="break-all font-mono text-xs text-neutral-400">{draft.path}</p>}
              <label className="form-label">
                {t("Inference device")}
                <select
                  className="nerv-input"
                  value={device}
                  onChange={(e) => setDevice(e.target.value)}
                >
                  {["cpu", "cuda", "mps"].map((v) => (
                    <option key={v}>{v}</option>
                  ))}
                </select>
              </label>
              <label className="flex items-center gap-2 text-xs text-neutral-300">
                <input
                  type="checkbox"
                  checked={draft.standard_declared}
                  onChange={(e) =>
                    setDraft({ ...draft, standard_declared: e.target.checked })
                  }
                />
                {t("I trained with the standard SO-101 course convention")}
              </label>
              <button
                type="button"
                className="nerv-control nerv-primary action action-sm"
                disabled={busy || !draft.id || !draft.path || !draft.standard_declared}
                onClick={() =>
                  perform(async () => {
                    await setupDevice("import", draft, runtime);
                    await setupDevice("check", { id: draft.id, device }, runtime);
                  })
                }
              >
                {t(busy ? "Checking…" : "Import and check policy")}
              </button>
            </div>
          </details>

          <p className="muted text-xs">
            {t("Inference checks use synthetic inputs and do not prove a real grasp.")}
          </p>
        </section>
      )}
    </div>
  );
}
