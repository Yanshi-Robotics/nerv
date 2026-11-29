"use client";
import { useEffect, useState } from "react";
import {
  POLL_NODES_MS,
  releaseSession,
  runtimeOperation,
  runtimeStatus,
  type SessionSummary,
} from "@/lib/api";
import { localizeError } from "@/lib/workbench";
import { useI18n } from "@/lib/i18n";

export default function RuntimeControls({
  session,
  online,
  onChanged,
}: {
  session: SessionSummary;
  online: boolean;
  onChanged?: () => void;
}) {
  const { t } = useI18n();
  const [status, setStatus] = useState<Record<string, unknown> | null | undefined>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [receipt, setReceipt] = useState<Record<string, unknown> | null>(null);

  const load = () =>
    !online
      ? Promise.resolve(setStatus(null))
      : runtimeStatus(session.id)
          .then((value) =>
            setStatus(value && Object.keys(value).length ? value : null),
          )
          .catch(() => setStatus(null));

  useEffect(() => {
    void load();
    const timer = setInterval(() => void load(), POLL_NODES_MS);
    return () => clearInterval(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [session.id, online]);

  async function perform(action: () => Promise<Record<string, unknown>>) {
    setBusy(true);
    setError("");
    try {
      const result = await action();
      setReceipt(result);
      if (result.ok === false) throw new Error(String(result.message));
      await load();
      onChanged?.();
    } catch (e) {
      setError(localizeError(e, t));
    } finally {
      setBusy(false);
    }
  }

  const policies = (status?.policies || []) as { id: string; loaded: boolean }[];
  const execution = status?.execution as { running?: boolean; state?: string } | undefined;

  return (
    <section className="teleop-card space-y-3 text-xs" aria-label={t("Device runtime controls")}>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <strong className="text-xs">{t("Physical Runtime")}</strong>
        <span
          className={`state-pill text-[10px] ${
            status?.prepared ? "state-pill-live" : status === null ? "state-pill-danger" : "state-pill-warn"
          }`}
        >
          {status === undefined
            ? t("Loading…")
            : status === null
              ? t("body node offline")
              : status.prepared
                ? t("Device prepared")
                : t("Device not prepared")}
          {execution?.state ? ` · ${execution.state}` : ""}
        </span>
      </div>

      <div className="flex flex-col gap-2">
        {!status?.prepared && (
          <button
            type="button"
            className="nerv-control nerv-primary action action-sm w-full"
            disabled={busy || !status}
            onClick={() => {
              if (
                session.mode === "real" &&
                !confirm(
                  t(
                    "Preparing connects the device and may enable motor torque. Confirm the work area and hardware are ready.",
                  ),
                )
              ) {
                return;
              }
              void perform(() => runtimeOperation(session.id, "prepare"));
            }}
          >
            {t("Prepare device")}
          </button>
        )}

        {policies.length > 0 && (
          <div className="space-y-1.5">
            <span className="inspector-label block">{t("Policies")}</span>
            {policies.map((policy) => (
              <button
                key={policy.id}
                type="button"
                className="nerv-control action action-sm w-full justify-between"
                disabled={busy || !!execution?.running || policy.loaded}
                onClick={() =>
                  void perform(() =>
                    runtimeOperation(session.id, "policies/load", { id: policy.id }),
                  )
                }
              >
                <span className="truncate font-mono">{policy.id}</span>
                <span className="state-pill state-pill-neutral text-[10px]">
                  {policy.loaded ? t("Loaded") : t("Load policy")}
                </span>
              </button>
            ))}
          </div>
        )}

        {!!status?.prepared && (
          <>
            <button
              type="button"
              className="nerv-control action action-sm w-full"
              disabled={busy || session.armed || !!execution?.running}
              title={session.armed ? t("Disarm robot before running a no-motion policy check") : undefined}
              onClick={() =>
                void perform(() => runtimeOperation(session.id, "policies/check"))
              }
            >
              {t("Check policy without motion")}
            </button>

            <div className="border-t border-neutral-800 pt-2.5 space-y-2">
              <span className="inspector-label block">{t("Disconnect Hardware")}</span>
              <button
                type="button"
                className="nerv-control action action-sm w-full"
                disabled={busy}
                onClick={() =>
                  void perform(() => runtimeOperation(session.id, "device/close"))
                }
              >
                {t("Disconnect, keep torque")}
              </button>
              <button
                type="button"
                className="nerv-control nerv-warning action action-sm w-full"
                disabled={busy}
                onClick={() => {
                  if (
                    confirm(
                      t("Support the arm before releasing torque. Disconnect with torque disabled?"),
                    )
                  ) {
                    void perform(() => runtimeOperation(session.id, "device/torque-off"));
                  }
                }}
              >
                {t("Release torque and disconnect")}
              </button>
            </div>
          </>
        )}

        {!!status?.held && (
          <button
            type="button"
            className="nerv-control nerv-warning action action-sm w-full"
            disabled={busy || !status}
            onClick={() => void perform(() => releaseSession(session.id))}
          >
            {t("Release to standby")}
          </button>
        )}
      </div>

      {receipt && (
        <details className="rounded-lg border border-neutral-800 bg-neutral-950/60 p-2 text-[11px]">
          <summary className="cursor-pointer font-medium">{t("Operation result")}</summary>
          <pre className="mt-1.5 max-h-40 overflow-auto font-mono text-[10px]">
            {JSON.stringify(receipt, null, 2)}
          </pre>
        </details>
      )}

      {!!status?.last_action && (
        <details className="rounded-lg border border-neutral-800 bg-neutral-950/60 p-2 text-[11px]">
          <summary className="cursor-pointer font-medium">
            {t("Requested, sent and measured positions")}
          </summary>
          <pre className="mt-1.5 max-h-40 overflow-auto font-mono text-[10px]">
            {JSON.stringify(status.last_action, null, 2)}
          </pre>
        </details>
      )}

      {error && (
        <p className="error-text text-xs" role="alert">
          {error}
        </p>
      )}
    </section>
  );
}
