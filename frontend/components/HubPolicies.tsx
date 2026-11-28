"use client";
import { useEffect, useState } from "react";
import {
  cancelModuleInstall,
  installOfficialMotionPolicy,
  moduleCatalog,
  pauseModuleInstall,
  resumeModuleInstall,
  storageApi,
} from "@/lib/api";
import { type InstallJob, watchInstallLog } from "@/lib/install-progress";
import { useI18n } from "@/lib/i18n";
import InstallJobCard from "./InstallJobCard";

type HubJob = InstallJob & {
  kind?: string;
  repository?: string;
  policy_id?: string;
  result?: { path?: string; commit?: string; download?: { path?: string; commit?: string } };
};
type PretrainedPolicy = {
  id: string;
  name: string;
  format: string;
  robot: string;
  environment: string;
  license: string;
  repository: string;
  commit: string;
  version: string;
};

export default function HubPolicies({
  onChoose,
  format,
}: {
  onChoose: (path: string) => void;
  format: string;
}) {
  const { t } = useI18n();
  const [repo, setRepo] = useState("");
  const [revision, setRevision] = useState("main");
  const [token, setToken] = useState("");
  const [configured, setConfigured] = useState(false);
  const [jobs, setJobs] = useState<HubJob[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [catalog, setCatalog] = useState<PretrainedPolicy[]>([]);

  useEffect(() => {
    storageApi("policy-catalog")
      .then((v) => setCatalog(v.policies || []))
      .catch((e) => setError((e as Error).message));
    storageApi("hub/credential")
      .then((v) => setConfigured(Boolean(v.configured)))
      .catch((e) => setError((e as Error).message));
    return watchInstallLog(
      () => moduleCatalog(),
      (v) =>
        setJobs(
          (v.jobs || []).filter(
            (j: HubJob) => j.kind === "policy" || j.kind === "official_motion_policy",
          ),
        ),
      (e) => setError((e as Error).message),
      1000,
    );
  }, []);

  async function perform(action: () => Promise<unknown>) {
    setBusy(true);
    setError("");
    try {
      await action();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }

  const targetFormat = format === "onnx" ? "onnx-motion" : format;
  const matchingPolicies = catalog.filter((p) => p.format === targetFormat);

  return (
    <div className="space-y-6">
      {/* NERV Pre-trained Policies */}
      <section className="world-specs-card space-y-4">
        <div className="space-y-1">
          <h2 className="section-title">{t("NERV Pre-trained Policies")}</h2>
          <p className="muted text-xs">
            {t(
              "NERV provides pinned pre-trained motion policies, with more actions coming soon. Simulation checks do not establish physical robot support.",
            )}
          </p>
        </div>

        {matchingPolicies.length > 0 ? (
          <div className="space-y-3">
            {matchingPolicies.map((p) => (
              <article
                key={p.id}
                className="world-instance-card flex flex-wrap items-center justify-between gap-4"
              >
                <div className="space-y-1 min-w-0">
                  <div className="flex flex-wrap items-center gap-2">
                    <strong className="text-sm">{p.name}</strong>
                    <code className="spec-chip spec-chip-mono">{p.id}</code>
                  </div>
                  <p className="muted text-xs">
                    {p.robot} · {p.environment} · v{p.version} · {p.license}
                  </p>
                  <a
                    className="orch-inline-link text-xs"
                    href={`https://huggingface.co/${p.repository}/tree/${p.commit}`}
                    target="_blank"
                    rel="noreferrer"
                  >
                    {t("Model card")} ↗
                  </a>
                </div>
                <div className="flex flex-wrap gap-2 shrink-0">
                  {p.format === "onnx-motion" && (
                    <button
                      type="button"
                      className="nerv-control nerv-primary action action-sm"
                      disabled={busy}
                      onClick={() => perform(() => installOfficialMotionPolicy(p.id))}
                    >
                      {t("Import NERV Pre-trained Policy")}
                    </button>
                  )}
                  <button
                    type="button"
                    className="nerv-control action action-sm"
                    disabled={busy}
                    onClick={() =>
                      perform(() =>
                        storageApi("hub/download", {
                          repository: p.repository,
                          revision: p.commit,
                        }),
                      )
                    }
                  >
                    {t("Download model files")}
                  </button>
                </div>
              </article>
            ))}
          </div>
        ) : (
          <p className="muted text-xs">
            {t(
              "No NERV pre-trained policy is listed for this format yet. More actions are coming soon, or import your own policy below.",
            )}
          </p>
        )}
      </section>

      {/* Hugging Face Custom Policy Download */}
      <section className="world-specs-card space-y-4">
        <div className="space-y-1">
          <h2 className="section-title">{t("Hugging Face policies")}</h2>
          <p className="muted text-xs">
            {t(
              "Download a fixed model revision, then use the same policy checks as a local import. Repository code is never executed.",
            )}
          </p>
        </div>

        <div className="grid gap-3 sm:grid-cols-2 max-w-2xl">
          <label className="form-label">
            {t("Model repository")}
            <input
              className="nerv-input"
              placeholder="organization/model"
              value={repo}
              onChange={(e) => setRepo(e.target.value)}
            />
          </label>
          <label className="form-label">
            {t("Revision or commit")}
            <input
              className="nerv-input"
              value={revision}
              onChange={(e) => setRevision(e.target.value)}
            />
          </label>
        </div>

        <details className="max-w-2xl">
          <summary className="cursor-pointer text-xs font-medium text-neutral-300 py-1">
            {t("Private model access")}
          </summary>
          <div className="space-y-2.5 pt-2">
            <p className="muted text-xs">
              {t(
                configured
                  ? "A token is saved for this NERV home."
                  : "Public models do not need a token.",
              )}
            </p>
            <label className="form-label">
              {t("Hugging Face read token")}
              <input
                className="nerv-input"
                type="password"
                autoComplete="new-password"
                value={token}
                onChange={(e) => setToken(e.target.value)}
              />
            </label>
            <div className="flex gap-2">
              <button
                type="button"
                className="nerv-control action action-sm"
                disabled={busy || !token.trim()}
                onClick={() =>
                  perform(async () => {
                    await storageApi("hub/credential", { token });
                    setToken("");
                    setConfigured(true);
                  })
                }
              >
                {t("Save token")}
              </button>
              {configured && (
                <button
                  type="button"
                  className="nerv-control action action-sm"
                  disabled={busy}
                  onClick={() =>
                    perform(async () => {
                      await storageApi("hub/credential", { token: null });
                      setToken("");
                      setConfigured(false);
                    })
                  }
                >
                  {t("Remove token")}
                </button>
              )}
            </div>
          </div>
        </details>

        <div className="flex flex-wrap items-center gap-3">
          <button
            type="button"
            className="nerv-control action action-sm"
            disabled={busy || !repo.trim() || !revision.trim()}
            onClick={() =>
              perform(() =>
                storageApi("hub/download", {
                  repository: repo.trim(),
                  revision: revision.trim(),
                }),
              )
            }
          >
            {t("Download model files")}
          </button>
        </div>

        {error && (
          <p className="error-text text-xs" role="alert">
            {error}
          </p>
        )}

        {jobs.map((job) => (
          <div key={job.id} className="space-y-2">
            <InstallJobCard
              job={job}
              label={job.repository || job.module}
              retryDisabled={busy}
              onPause={() => perform(() => pauseModuleInstall(job.id))}
              onCancel={() => perform(() => cancelModuleInstall(job.id))}
              onRetry={() => perform(() => resumeModuleInstall(job.id))}
            />
            {job.state === "complete" && job.kind === "official_motion_policy" && (
              <p className="text-xs state-text-live">
                {t("NERV pre-trained policy imported and verified.")}
              </p>
            )}
            {job.state === "complete" && job.result?.path && (
              <>
                <p className="text-xs break-all">
                  {t("Pinned commit")}: {job.result.commit}
                </p>
                <button
                  type="button"
                  className="nerv-control action action-sm"
                  onClick={() => onChoose(job.result!.path!)}
                >
                  {t("Use downloaded files for import")}
                </button>
              </>
            )}
          </div>
        ))}
      </section>
    </div>
  );
}
