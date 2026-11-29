"use client";
import { useEffect, useState } from "react";
import { motionPolicy } from "@/lib/api";
import { useI18n } from "@/lib/i18n";

type Policy = {
  id: string;
  robot?: string;
  revision?: string;
  conditions?: string;
  error?: string;
  selected?: boolean;
  check: { state: string };
};

export default function MotionPolicies({ source }: { source: string }) {
  const { t } = useI18n();
  const [items, setItems] = useState<Policy[]>([]);
  const [draft, setDraft] = useState({ id: "", path: source, conditions: "" });
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  const refresh = () => motionPolicy("policies").then((v) => setItems(v.policies));

  useEffect(() => {
    refresh().catch((e) => setError((e as Error).message));
  }, []);

  useEffect(() => {
    if (source) setDraft((v) => ({ ...v, path: source }));
  }, [source]);

  async function perform(operation: string, payload: Record<string, unknown>) {
    setBusy(true);
    setError("");
    try {
      await motionPolicy(operation, payload);
      await refresh();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }

  return (
    <section className="world-specs-card space-y-4">
      <div className="space-y-1">
        <h2 className="section-title">{t("Imported policies")}</h2>
        <p className="muted text-xs">
          {t(
            "ONNX motion policies require policy.onnx, contract.json and release.yaml. Importing files does not enable motion.",
          )}
        </p>
      </div>

      {!items.length && <p className="muted text-xs">{t("No policies imported yet.")}</p>}

      {items.map((item) => (
        <article
          key={item.id}
          className="world-instance-card flex flex-wrap items-start justify-between gap-4"
        >
          <div className="space-y-1 min-w-0">
            <div className="flex flex-wrap items-center gap-2">
              <strong className="text-sm">{item.id}</strong>
              {item.selected && (
                <span className="state-pill state-pill-live">{t("Selected policy revision")}</span>
              )}
            </div>
            <p className="muted text-xs">
              {item.robot}
              {item.conditions ? ` · ${item.conditions}` : ""}
            </p>
            <p className="text-xs">
              {t(
                item.check.state === "loaded"
                  ? "Native inference check passed"
                  : "Needs setup",
              )}
            </p>
            <details className="text-xs">
              <summary className="cursor-pointer text-neutral-400">
                {t("Files and revision")}
              </summary>
              <code className="break-all text-[11px] text-neutral-400">{item.revision}</code>
            </details>
            {item.error && <p className="error-text text-xs">{item.error}</p>}
          </div>
          <div className="flex flex-wrap gap-2 shrink-0">
            <button
              type="button"
              className="nerv-control action action-sm"
              disabled={busy || !!item.error}
              onClick={() => perform("check", { id: item.id })}
            >
              {t("Check")}
            </button>
            <button
              type="button"
              className="nerv-control nerv-primary action action-sm"
              disabled={busy || !!item.error || item.check.state !== "loaded" || item.selected}
              onClick={() => perform("select", { id: item.id, revision: item.revision })}
            >
              {t(item.selected ? "Selected policy revision" : "Use this policy revision")}
            </button>
          </div>
        </article>
      ))}

      <details open={!items.length || !!draft.path} className="pt-2 border-t border-neutral-800">
        <summary className="cursor-pointer py-2 text-sm font-medium">
          {t("Import Custom Policy")}
        </summary>
        <div className="space-y-3 pt-2 max-w-2xl">
          <label className="form-label">
            {t("Policy ID")}
            <input
              className="nerv-input"
              value={draft.id}
              onChange={(e) => setDraft({ ...draft, id: e.target.value })}
            />
          </label>
          <label className="form-label">
            {t("Task and starting conditions")}
            <input
              className="nerv-input"
              value={draft.conditions}
              onChange={(e) => setDraft({ ...draft, conditions: e.target.value })}
            />
          </label>
          <label className="form-label">
            {t("Policy directory")}
            <input
              className="nerv-input"
              value={draft.path}
              onChange={(e) => setDraft({ ...draft, path: e.target.value })}
            />
          </label>
          <button
            type="button"
            className="nerv-control action action-sm"
            disabled={busy || !draft.id.trim() || !draft.path.trim()}
            onClick={() => perform("import", draft)}
          >
            {t("Import local policy")}
          </button>
        </div>
      </details>

      {error && (
        <p className="error-text text-xs" role="alert">
          {error}
        </p>
      )}
    </section>
  );
}
