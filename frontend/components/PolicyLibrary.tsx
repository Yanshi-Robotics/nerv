"use client";
import { useEffect, useState } from "react";
import { buildPolicyInstallPrompt, resolveHomeFlag, resolveNervHome } from "@/lib/ai-prompts";
import {
  motionPolicy,
  setupDevice,
  SO101_ACT_RUNTIME,
  SO101_SMOLVLA_RUNTIME,
  storageApi,
  type HostMode,
} from "@/lib/api";
import { useI18n } from "@/lib/i18n";
import AiPromptCard from "./AiPromptCard";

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

type InstalledMotionPolicy = {
  id: string;
  robot?: string;
  revision?: string;
  conditions?: string;
  error?: string;
  selected?: boolean;
  check?: { state?: string };
};

type InstalledLeRobotPolicy = {
  id: string;
  format?: string;
  conditions?: string;
  check?: { state?: string };
};

export default function PolicyLibrary({
  hostMode,
  onOpenForAi,
}: {
  hostMode?: HostMode | null;
  onOpenForAi?: () => void;
}) {
  const { t, lang } = useI18n();
  const [catalog, setCatalog] = useState<PretrainedPolicy[]>([]);
  const [onnxItems, setOnnxItems] = useState<InstalledMotionPolicy[]>([]);
  const [lerobotItems, setLerobotItems] = useState<InstalledLeRobotPolicy[]>([]);
  const [copiedId, setCopiedId] = useState("");
  const [error, setError] = useState("");

  const nervHome = resolveNervHome(hostMode);
  const homeFlag = resolveHomeFlag(hostMode);

  useEffect(() => {
    let alive = true;
    Promise.allSettled([
      storageApi("policy-catalog"),
      motionPolicy("policies"),
      setupDevice("policies", {}, SO101_ACT_RUNTIME),
      setupDevice("policies", {}, SO101_SMOLVLA_RUNTIME),
    ]).then(([catRes, onnxRes, actRes, smolRes]) => {
      if (!alive) return;
      if (catRes.status === "fulfilled") {
        setCatalog(catRes.value.policies || []);
      } else {
        setError((catRes.reason as Error)?.message || "");
      }
      if (onnxRes.status === "fulfilled") {
        setOnnxItems(onnxRes.value.policies || []);
      }
      const merged: InstalledLeRobotPolicy[] = [];
      const seen = new Set<string>();
      for (const res of [actRes, smolRes]) {
        if (res.status === "fulfilled" && Array.isArray(res.value?.policies)) {
          for (const item of res.value.policies) {
            if (!seen.has(item.id)) {
              seen.add(item.id);
              merged.push(item);
            }
          }
        }
      }
      setLerobotItems(merged);
    });
    return () => {
      alive = false;
    };
  }, []);

  async function copyText(key: string, text: string) {
    try {
      await navigator.clipboard.writeText(text);
      setCopiedId(key);
      window.setTimeout(() => setCopiedId(""), 1800);
    } catch {
      /* ignore */
    }
  }

  return (
    <div className="space-y-6">
      {/* 1. Installed Local Policies (Read-Only Inventory) */}
      <section className="world-specs-card space-y-4">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="space-y-1">
            <h2 className="section-title">{t("Installed local policies")}</h2>
            <p className="muted text-xs">
              {t(
                "Scanned from {folder}. ONNX motion policies require policy.onnx, contract.json, and release.yaml.",
                { folder: `${nervHome}/motion-policies/` },
              )}
            </p>
          </div>
          <span className="spec-chip tabular-nums">
            {onnxItems.length + lerobotItems.length} {t("installed")}
          </span>
        </div>

        {onnxItems.length === 0 && lerobotItems.length === 0 ? (
          <p className="muted text-xs">
            {t(
              "No motion or manipulation policies are installed in this NERV home yet. Use the CLI commands or AI-Agent prompt below to install.",
            )}
          </p>
        ) : (
          <div className="space-y-2.5">
            {onnxItems.map((item) => (
              <article
                key={`onnx-${item.id}`}
                className="world-instance-card flex flex-wrap items-start justify-between gap-3"
              >
                <div className="space-y-1 min-w-0">
                  <div className="flex flex-wrap items-center gap-2">
                    <strong className="text-sm">{item.id}</strong>
                    <span className="spec-chip spec-chip-mono">ONNX</span>
                    {item.selected && (
                      <span className="state-pill state-pill-live">{t("Active")}</span>
                    )}
                    <span
                      className={`state-pill ${
                        item.check?.state === "loaded" ? "state-pill-live" : "state-pill-neutral"
                      }`}
                    >
                      {t(
                        item.check?.state === "loaded"
                          ? "Native inference check passed"
                          : "Needs setup",
                      )}
                    </span>
                  </div>
                  <p className="muted text-xs">
                    {item.robot || "—"}
                    {item.conditions ? ` · ${item.conditions}` : ""}
                  </p>
                  <p className="font-mono text-[11px] text-neutral-400 break-all">
                    {nervHome}/motion-policies/{item.id}/
                    {item.revision ? ` (${item.revision})` : ""}
                  </p>
                  {item.error && <p className="error-text text-xs">{item.error}</p>}
                </div>
              </article>
            ))}

            {lerobotItems.map((item) => (
              <article
                key={`lr-${item.id}`}
                className="world-instance-card flex flex-wrap items-start justify-between gap-3"
              >
                <div className="space-y-1 min-w-0">
                  <div className="flex flex-wrap items-center gap-2">
                    <strong className="text-sm">{item.id}</strong>
                    <span className="spec-chip spec-chip-mono">
                      {item.format || "lerobot"}
                    </span>
                    <span
                      className={`state-pill ${
                        item.check?.state === "loaded" ? "state-pill-live" : "state-pill-neutral"
                      }`}
                    >
                      {t(
                        item.check?.state === "loaded"
                          ? "Native inference check passed"
                          : "Needs setup",
                      )}
                    </span>
                  </div>
                  {item.conditions && <p className="muted text-xs">{item.conditions}</p>}
                  <p className="font-mono text-[11px] text-neutral-400 break-all">
                    {nervHome}/artifacts/{item.id}/
                  </p>
                </div>
              </article>
            ))}
          </div>
        )}
      </section>

      {/* 2. NERV Pre-trained Policy Catalog (Pinned Upstream Sources) */}
      <section className="world-specs-card space-y-4">
        <div className="space-y-1">
          <h2 className="section-title">{t("NERV Pre-trained Policies")}</h2>
          <p className="muted text-xs">
            {t(
              "Pinned upstream commits pulled into {folder}. Browser downloads are retired in 1.0.0 to avoid DNS/proxy lockups—install cleanly via CLI (supports HF_ENDPOINT mirrors) or copy the AI prompt.",
              { folder: `${nervHome}/models/huggingface/` },
            )}
          </p>
        </div>

        {error && (
          <p className="error-text text-xs" role="alert">
            {error}
          </p>
        )}

        {catalog.length === 0 ? (
          <p className="muted text-xs">{t("No pinned pre-trained policies found in catalog.")}</p>
        ) : (
          <div className="space-y-3">
            {catalog.map((p) => {
              const installed = onnxItems.some((item) => item.id === p.id);
              const cliCmd = `nerv policy install-official ${p.id}${homeFlag}`;
              return (
                <article key={p.id} className="world-instance-card space-y-3">
                  <div className="flex flex-wrap items-start justify-between gap-3">
                    <div className="space-y-1 min-w-0">
                      <div className="flex flex-wrap items-center gap-2">
                        <strong className="text-sm">{p.name}</strong>
                        <code className="spec-chip spec-chip-mono">{p.id}</code>
                        {installed && (
                          <span className="state-pill state-pill-live">{t("Installed")}</span>
                        )}
                      </div>
                      <p className="muted text-xs">
                        {p.robot} · {p.environment} · v{p.version} · {p.license}
                      </p>
                      <p className="font-mono text-[11px] text-neutral-400 break-all">
                        Hugging Face: {p.repository}@{p.commit.slice(0, 12)} →{" "}
                        {nervHome}/motion-policies/{p.id}/
                      </p>
                    </div>
                    <div className="flex flex-wrap items-center gap-2 shrink-0">
                      <button
                        type="button"
                        className="nerv-control nerv-primary action action-xs"
                        onClick={() =>
                          copyText(
                            `prompt:${p.id}`,
                            buildPolicyInstallPrompt(lang, hostMode, p.id),
                          )
                        }
                      >
                        {copiedId === `prompt:${p.id}`
                          ? t("Copied!")
                          : t("Copy AI Install Prompt")}
                      </button>
                      <button
                        type="button"
                        className="nerv-control action action-xs"
                        onClick={() => copyText(`cli:${p.id}`, cliCmd)}
                      >
                        {copiedId === `cli:${p.id}` ? t("Copied!") : t("Copy CLI")}
                      </button>
                      <a
                        className="nerv-control action action-xs"
                        href={`https://huggingface.co/${p.repository}/tree/${p.commit}`}
                        target="_blank"
                        rel="noreferrer"
                      >
                        {t("Model card")} ↗
                      </a>
                    </div>
                  </div>
                  <pre className="project-code font-mono text-xs">{cliCmd}</pre>
                </article>
              );
            })}
          </div>
        )}
      </section>

      {/* 3. AI-Agent Install & Mirror Guidance Prompt */}
      <AiPromptCard
        title={t("AI-Agent Prompt · Install or Customize Motion Policies")}
        subtitle={t(
          "Paste directly into Claude Code, Codex, or Cursor to install pinned NERV pre-trained policies (with HF_ENDPOINT mirror support) or import your own ONNX/LeRobot checkpoint.",
        )}
        prompt={buildPolicyInstallPrompt(lang, hostMode, catalog[0]?.id || "g1-29dof-turn")}
        fileLabel="install-policy-prompt.md"
        defaultExpanded
        onOpenForAi={onOpenForAi}
      />
    </div>
  );
}
