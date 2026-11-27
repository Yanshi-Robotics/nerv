"use client";
import { useI18n } from "@/lib/i18n";
import PolicyLibrary from "./PolicyLibrary";
import AssetLibrary from "./AssetLibrary";
import ModulesPanel from "./ModulesPanel";

const TABS = [
  ["policies", "Policies"],
  ["assets", "Scene assets"],
  ["components", "Components"],
] as const;

export default function LibraryPage({
  section,
  navigate,
  onChanged,
}: {
  section: string;
  navigate: (route: string) => void;
  onChanged: () => void;
}) {
  const { t } = useI18n();
  const active = TABS.some(([id]) => id === section) ? section : "policies";

  return (
    <div className="console-page space-y-6">
      <header className="console-page-header">
        <div>
          <h1>{t("Library")}</h1>
          <p className="muted">
            {t("Motion policies, downloadable simulation scenes, and local runtime components.")}
          </p>
        </div>
        <div className="filter-pill-group" role="tablist" aria-label={t("Library sections")}>
          {TABS.map(([id, label]) => (
            <button
              key={id}
              type="button"
              role="tab"
              aria-selected={active === id}
              className={`nerv-control filter-pill ${active === id ? "nerv-selected" : ""}`}
              onClick={() => navigate(`library/${id}`)}
            >
              {t(label)}
            </button>
          ))}
        </div>
      </header>

      {active === "policies" && (
        <PolicyLibrary onComponents={() => navigate("library/components")} />
      )}
      {active === "assets" && <AssetLibrary />}
      {active === "components" && (
        <ModulesPanel
          onChanged={onChanged}
          onOpen={(id) => navigate(id === "sim-mujoco" ? "worlds" : "robots")}
        />
      )}
    </div>
  );
}
