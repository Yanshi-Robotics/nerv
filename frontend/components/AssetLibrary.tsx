"use client";
import { useEffect, useState } from "react";
import { buildAssetCustomizePrompt, resolveNervHome } from "@/lib/ai-prompts";
import { storageApi, type HostMode } from "@/lib/api";
import { useI18n } from "@/lib/i18n";
import AiPromptCard from "./AiPromptCard";

type Asset = {
  id: string;
  name: string;
  workspace?: string;
  current: string;
  origin: string;
  revisions: string[];
  version?: string;
  source_asset?: string;
  validation?: { runtime?: string };
};

type CatalogAsset = {
  id: string;
  version: string;
  name: string;
  license: string;
  archive: { bytes: number };
};

type WorldPackEntry = {
  id: string;
  version: string;
  label?: string;
  label_zh?: string;
  installed?: boolean;
  supports?: Record<string, string>;
  archive?: { bytes?: number };
};

export default function AssetLibrary({
  hostMode,
  onOpenForAi,
}: {
  hostMode?: HostMode | null;
  onOpenForAi?: () => void;
}) {
  const { t, lang } = useI18n();
  const [assets, setAssets] = useState<Asset[]>([]);
  const [archived, setArchived] = useState<Asset[]>([]);
  const [catalog, setCatalog] = useState<CatalogAsset[]>([]);
  const [worldPacks, setWorldPacks] = useState<WorldPackEntry[]>([]);
  const [error, setError] = useState("");

  const nervHome = resolveNervHome(hostMode);

  useEffect(() => {
    let alive = true;
    Promise.allSettled([
      storageApi("world-packs"),
      storageApi("assets"),
      storageApi("asset-catalog"),
    ]).then(([packsRes, assetsRes, catalogRes]) => {
      if (!alive) return;
      if (packsRes.status === "fulfilled") {
        setWorldPacks(packsRes.value.catalog || []);
      }
      if (assetsRes.status === "fulfilled") {
        setAssets(assetsRes.value.assets || []);
        setArchived(assetsRes.value.archived || []);
      } else {
        setError((assetsRes.reason as Error)?.message || "");
      }
      if (catalogRes.status === "fulfilled") {
        setCatalog(catalogRes.value.assets || []);
      }
    });
    return () => {
      alive = false;
    };
  }, []);

  return (
    <section className="space-y-6">
      {worldPacks.length > 0 && (
        <div className="world-specs-card space-y-4">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="space-y-1">
              <h2 className="section-title">{t("Official World Packs v2")}</h2>
              <p className="muted text-xs">
                {t(
                  "Pure-data simulation worlds activated under {packs} (install via nerv worlds install-pack --all).",
                  { packs: `${nervHome}/world-packs/` },
                )}
              </p>
            </div>
            <span className="spec-chip tabular-nums">
              {worldPacks.filter((p) => p.installed).length}/{worldPacks.length} {t("installed")}
            </span>
          </div>
          <div className="grid gap-3 md:grid-cols-2">
            {worldPacks.map((pack) => (
              <article key={pack.id} className="world-instance-card space-y-1.5">
                <div className="flex items-center justify-between gap-2">
                  <h3 className="text-sm font-semibold">
                    {lang === "zh" && pack.label_zh ? pack.label_zh : pack.label || pack.id}
                  </h3>
                  <span
                    className={`state-pill ${pack.installed ? "state-pill-live" : "state-pill-neutral"}`}
                  >
                    {pack.installed ? t("Installed") : t("Install via CLI")}
                  </span>
                </div>
                <p className="muted text-xs font-mono">
                  {pack.id} · v{pack.version}
                  {pack.archive?.bytes
                    ? ` · ${(pack.archive.bytes / 1024 / 1024).toFixed(1)} MB`
                    : ""}
                </p>
              </article>
            ))}
          </div>
        </div>
      )}

      <div className="world-specs-card space-y-4">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="space-y-1">
            <h2 className="section-title">{t("Saved scene assets")}</h2>
            <p className="muted text-xs">
              {t(
                "Local scene packs stored under {folder} and editable copies under {workspaces}.",
                {
                  folder: `${nervHome}/assets/`,
                  workspaces: `${nervHome}/workspaces/assets/`,
                },
              )}
            </p>
          </div>
          <span className="spec-chip tabular-nums">
            {assets.length} {t("installed")}
          </span>
        </div>

        {error && (
          <p role="alert" className="error-text text-xs">
            {error}
          </p>
        )}

        {!assets.length ? (
          <p className="muted text-xs">
            {t(
              "Official simulation worlds install via World Packs v2 under {packs} (or load directly from nerv-assets/ in source dev mode). No extra custom asset packages are installed in NERV_HOME yet.",
              { packs: `${nervHome}/world-packs/` },
            )}
          </p>
        ) : (
          <div className="space-y-2.5">
            {assets.map((asset) => (
              <article key={asset.id} className="world-instance-card space-y-1.5">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex flex-wrap items-center gap-2">
                    <h3 className="text-sm font-semibold">{asset.name}</h3>
                    <span className="spec-chip spec-chip-mono">{asset.origin}</span>
                  </div>
                  <span className="text-xs text-neutral-400 tabular-nums">
                    {t("Saved revisions")}: {asset.revisions.length}
                  </span>
                </div>
                {asset.workspace && (
                  <p className="font-mono text-[11px] text-neutral-400 break-all">
                    {asset.workspace}
                  </p>
                )}
                <p className="font-mono text-[11px] text-neutral-400 break-all">
                  {t("Current revision")}: {asset.current}
                </p>
              </article>
            ))}
          </div>
        )}

        {archived.length > 0 && (
          <p className="muted text-xs">
            {t("Archived assets")}: {archived.length} ({archived.map((a) => a.name).join(", ")})
          </p>
        )}
      </div>

      {catalog.length > 0 && (
        <div className="world-specs-card space-y-4">
          <h2 className="section-title">{t("Published asset packages")}</h2>
          <div className="grid gap-3 md:grid-cols-2">
            {catalog.map((entry) => {
              const installed = assets.some(
                (asset) =>
                  asset.origin === "official" &&
                  asset.source_asset === entry.id &&
                  asset.version === entry.version,
              );
              return (
                <article
                  key={`${entry.id}:${entry.version}`}
                  className="world-instance-card space-y-1.5"
                >
                  <div className="flex items-center justify-between gap-2">
                    <h3 className="text-sm font-semibold">{entry.name}</h3>
                    <span
                      className={`state-pill ${installed ? "state-pill-live" : "state-pill-neutral"}`}
                    >
                      {installed ? t("Installed") : t("Install via CLI")}
                    </span>
                  </div>
                  <p className="muted text-xs">
                    v{entry.version} · {entry.license} ·{" "}
                    {(entry.archive.bytes / 1024 / 1024).toFixed(1)} MB
                  </p>
                </article>
              );
            })}
          </div>
        </div>
      )}

      <AiPromptCard
        title={t("AI-Agent Prompt · Import or Build Custom 3D Worlds")}
        subtitle={t(
          "Give this prompt to your AI coding agent to import a MuJoCo scene pack or author a new World Pack v2 directly inside the NERV workspace.",
        )}
        prompt={buildAssetCustomizePrompt(lang, hostMode)}
        fileLabel="customize-world-prompt.md"
        defaultExpanded
        onOpenForAi={onOpenForAi}
      />
    </section>
  );
}
