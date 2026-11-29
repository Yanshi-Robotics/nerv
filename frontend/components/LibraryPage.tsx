"use client";
import { useState } from "react";
import { buildDiskFolderMap, resolveNervHome } from "@/lib/ai-prompts";
import type { HostMode } from "@/lib/api";
import { useI18n } from "@/lib/i18n";
import AssetLibrary from "./AssetLibrary";
import ModulesPanel from "./ModulesPanel";
import PolicyLibrary from "./PolicyLibrary";

const TABS = [
  ["policies", "Policies"],
  ["assets", "Scene assets"],
  ["components", "Components"],
] as const;

export default function LibraryPage({
  section,
  hostMode,
  navigate,
  onChanged,
}: {
  section: string;
  hostMode?: HostMode | null;
  navigate: (route: string) => void;
  onChanged: () => void;
}) {
  const { t, lang } = useI18n();
  const active = TABS.some(([id]) => id === section) ? section : "policies";
  const [foldersOpen, setFoldersOpen] = useState(true);

  const nervHome = resolveNervHome(hostMode);
  const folderMap = buildDiskFolderMap(hostMode);

  return (
    <div className="console-page space-y-6">
      <header className="console-page-header">
        <div className="space-y-1 max-w-2xl">
          <h1>{t("Library")}</h1>
          <p className="muted">
            {t(
              "Read-only inventory of installed policies, scene assets, and runtime components under your local NERV home. Install or customize resources via CLI or your AI agent.",
            )}
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2.5">
          <div className="orch-segment-group" role="tablist" aria-label={t("Library sections")}>
            {TABS.map(([id, label]) => (
              <button
                key={id}
                type="button"
                role="tab"
                aria-selected={active === id}
                className={`orch-segment ${active === id ? "orch-segment-active" : ""}`}
                onClick={() => navigate(`library/${id}`)}
              >
                {t(label)}
              </button>
            ))}
          </div>
          <button
            type="button"
            className="nerv-control action action-sm"
            onClick={() => navigate("for-ai")}
          >
            {t("For AI")} →
          </button>
        </div>
      </header>

      {/* Active Local Storage Directory & 1-to-1 Folder Mapping */}
      <section className="world-specs-card space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="space-y-1">
            <div className="flex flex-wrap items-center gap-2">
              <span className="status-dot status-dot-live" aria-hidden="true" />
              <h2 className="section-title">{t("Active local storage layout")}</h2>
              <code className="spec-chip spec-chip-mono">{nervHome}</code>
            </div>
            <p className="muted text-xs">
              {t(
                "Every Library section maps 1-to-1 to a local directory under NERV_HOME. Pre-trained policies download from pinned Hugging Face commits (honoring HF_ENDPOINT mirrors) into these exact folders.",
              )}
            </p>
          </div>
          <button
            type="button"
            className="nerv-control action action-xs"
            onClick={() => setFoldersOpen((v) => !v)}
          >
            {foldersOpen ? t("Hide folder map") : t("Show folder map")}
          </button>
        </div>

        {foldersOpen && (
          <div className="orch-table-wrap">
            <table className="orch-table">
              <thead>
                <tr>
                  <th>{t("Resource")}</th>
                  <th>{t("Local folder")}</th>
                  <th>{t("Upstream source")}</th>
                </tr>
              </thead>
              <tbody>
                {folderMap.map((entry) => (
                  <tr key={entry.id}>
                    <td className="text-xs font-medium whitespace-nowrap">
                      {lang === "zh" ? entry.categoryZh : entry.categoryEn}
                    </td>
                    <td className="font-mono text-xs text-neutral-300 break-all">
                      {entry.folder}
                    </td>
                    <td className="text-xs text-neutral-400">
                      {lang === "zh" ? entry.sourceZh : entry.sourceEn}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>

      {active === "policies" && (
        <PolicyLibrary
          hostMode={hostMode}
          onOpenForAi={() => navigate("for-ai")}
        />
      )}
      {active === "assets" && (
        <AssetLibrary
          hostMode={hostMode}
          onOpenForAi={() => navigate("for-ai")}
        />
      )}
      {active === "components" && (
        <ModulesPanel
          hostMode={hostMode}
          onChanged={onChanged}
          onOpen={(id) => navigate(id === "sim-mujoco" ? "worlds" : "robots")}
          onOpenForAi={() => navigate("for-ai")}
        />
      )}
    </div>
  );
}
