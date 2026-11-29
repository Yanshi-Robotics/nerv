"use client";
import { useEffect, useState } from "react";
import { localizedField, type Registry } from "@/lib/api";
import {
  getWorldSpawns,
  isUserProject,
  quickPairAgent,
  type Project,
  type QuickPairResult,
  type SpawnPreset,
  type WorldInstance,
} from "@/lib/projects";
import { useI18n } from "@/lib/i18n";
import NavigationIcon from "./NavigationIcon";

export default function AgentPairModal({
  open,
  projects,
  worlds,
  registry,
  initialMode = "attach",
  presetProjectId = "",
  presetWorldId = "",
  onClose,
  onPaired,
}: {
  open: boolean;
  projects: Project[];
  worlds: WorldInstance[];
  registry: Registry | null;
  initialMode?: "attach" | "world";
  presetProjectId?: string;
  presetWorldId?: string;
  onClose: () => void;
  onPaired?: (result?: QuickPairResult) => void;
}) {
  const { t, lang } = useI18n();
  const userProjects = projects.filter(isUserProject);
  const sharedWorlds = worlds.filter((w) => {
    const spec = registry?.worlds.find((item) => item.name === w.world);
    return !spec?.single_node;
  });

  const [mode, setMode] = useState<"attach" | "world">(initialMode);
  const [name, setName] = useState("");
  const [projectId, setProjectId] = useState(presetProjectId);
  const [worldId, setWorldId] = useState(presetWorldId);
  const [maxInstances, setMaxInstances] = useState(2);
  const [allowControl, setAllowControl] = useState(true);
  const [spawns, setSpawns] = useState<SpawnPreset[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [result, setResult] = useState<QuickPairResult | null>(null);
  const [tab, setTab] = useState<"cli" | "json" | "ids">("cli");
  const [copied, setCopied] = useState("");
  const [showToken, setShowToken] = useState(false);

  useEffect(() => {
    if (!open) return;
    setError("");
    setResult(null);
    setCopied("");
    setShowToken(false);
    setTab("cli");
    setMode(presetWorldId ? "world" : initialMode);
    setProjectId(presetProjectId || userProjects[0]?.id || "");
    setWorldId(presetWorldId || sharedWorlds[0]?.world_instance_id || "");
    setName(presetWorldId ? "swarm-orchestrator" : "");
  }, [open, initialMode, presetProjectId, presetWorldId]);

  const selectedWorld = sharedWorlds.find((w) => w.world_instance_id === worldId);
  const selectedWorldSpec = selectedWorld
    ? registry?.worlds.find((item) => item.name === selectedWorld.world)
    : undefined;
  const maxAllowedInstances = Math.max(
    1,
    selectedWorld?.topology_policy?.max_robots ||
      selectedWorldSpec?.effective_max_robots ||
      selectedWorldSpec?.max_robots ||
      8,
  );

  useEffect(() => {
    setMaxInstances((prev) => Math.max(1, Math.min(maxAllowedInstances, prev)));
  }, [maxAllowedInstances]);

  useEffect(() => {
    if (!open || mode !== "world" || !selectedWorld) {
      setSpawns([]);
      return;
    }
    let alive = true;
    getWorldSpawns(
      selectedWorld.world,
      selectedWorld.robot_profile,
      selectedWorld.world_instance_id,
    )
      .then((res) => {
        if (alive) setSpawns(res.presets || []);
      })
      .catch(() => {
        if (alive) setSpawns([]);
      });
    return () => {
      alive = false;
    };
  }, [open, mode, selectedWorld?.world_instance_id]);

  if (!open) return null;

  async function copyText(key: string, text: string) {
    try {
      await navigator.clipboard.writeText(text);
      setCopied(key);
      setTimeout(() => setCopied(""), 2000);
    } catch (e) {
      setError((e as Error).message);
    }
  }

  async function submit() {
    setBusy(true);
    setError("");
    try {
      const permissions = allowControl ? ["observe", "control"] : ["observe"];
      const res =
        mode === "attach"
          ? await quickPairAgent({
              name: name.trim() || "MCP Agent",
              mode: "attach",
              project_id: projectId,
              permissions,
            })
          : await quickPairAgent({
              name: name.trim() || "swarm-orchestrator",
              mode: "world",
              world_instance_id: worldId,
              max_instances: maxInstances,
              allow_control: allowControl,
              permissions,
            });
      setResult(res);
      onPaired?.(res);
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }

  const mcpJsonString = result ? JSON.stringify(result.mcp_json, null, 2) : "";
  const idsText = result
    ? [
        `client_id=${result.connection.id}`,
        result.brain_instance_id ? `brain_instance_id=${result.brain_instance_id}` : "",
        result.project_id ? `project_id=${result.project_id}` : "",
        result.world_instance_id ? `world_instance_id=${result.world_instance_id}` : "",
        result.template_project_id ? `template_project_id=${result.template_project_id}` : "",
        result.host_mode === "dev" ? "mode=dev" : "",
      ]
        .filter(Boolean)
        .join("\n")
    : "";

  return (
    <div
      className="nerv-modal-backdrop"
      role="dialog"
      aria-modal="true"
      aria-label={t("Pair external agent")}
      onClick={(e) => {
        if (e.target === e.currentTarget && !busy) onClose();
      }}
    >
      <div className="nerv-modal">
        <header className="nerv-modal-header">
          <div>
            <h2>{t("Pair external agent")}</h2>
            <p className="muted">
              {t(
                "Generate ready-to-paste MCP credentials with zero manual placeholders.",
              )}
            </p>
          </div>
          <button
            className="nerv-control icon-button"
            onClick={onClose}
            aria-label={t("Close")}
          >
            <NavigationIcon name="close" />
          </button>
        </header>

        <div className="nerv-modal-body space-y-5">
          {!result ? (
            <>
              <div className="filter-pill-group" role="tablist">
                <button
                  type="button"
                  role="tab"
                  aria-selected={mode === "attach"}
                  className={`nerv-control filter-pill ${mode === "attach" ? "nerv-selected" : ""}`}
                  onClick={() => setMode("attach")}
                >
                  {t("Mode A · Attach to Project")}
                </button>
                <button
                  type="button"
                  role="tab"
                  aria-selected={mode === "world"}
                  className={`nerv-control filter-pill ${mode === "world" ? "nerv-selected" : ""}`}
                  onClick={() => setMode("world")}
                >
                  {t("Mode B · Dynamic Multi-Robot World")}
                </button>
              </div>

              <label className="form-label">
                {t("Client name")}
                <input
                  className="nerv-input"
                  maxLength={80}
                  value={name}
                  onChange={(e) => setName(e.target.value)}
                  placeholder={
                    mode === "attach"
                      ? "Claude Code / Codex / Custom MCP Agent"
                      : "swarm-orchestrator"
                  }
                />
              </label>

              {mode === "attach" ? (
                <label className="form-label">
                  {t("Target project")}
                  <select
                    className="nerv-input"
                    value={projectId}
                    onChange={(e) => setProjectId(e.target.value)}
                  >
                    <option value="">{t("Choose a project")}</option>
                    {userProjects.map((p) => (
                      <option key={p.id} value={p.id}>
                        {p.name} ({p.mode === "real" ? t("Real World") : p.world})
                      </option>
                    ))}
                  </select>
                </label>
              ) : (
                <div className="space-y-4">
                  <label className="form-label">
                    {t("Shared simulation world")}
                    <select
                      className="nerv-input"
                      value={worldId}
                      onChange={(e) => setWorldId(e.target.value)}
                    >
                      <option value="">{t("Choose a shared world")}</option>
                      {sharedWorlds.map((w) => {
                        const meta = registry?.worlds.find((item) => item.name === w.world);
                        return (
                          <option key={w.world_instance_id} value={w.world_instance_id}>
                            {localizedField(lang, meta?.label || w.world, meta?.label_zh)} ·{" "}
                            {w.robot_profile} ({w.status})
                          </option>
                        );
                      })}
                    </select>
                  </label>

                  {!sharedWorlds.length && (
                    <p className="text-xs state-text-warn">
                      {t("Create a shared world instance in Worlds first for dynamic robot_allocate.")}
                    </p>
                  )}

                  <label className="form-label">
                    {t("Maximum robots agent may allocate")}
                    <input
                      type="number"
                      min={1}
                      max={maxAllowedInstances}
                      className="nerv-input"
                      value={maxInstances}
                      onChange={(e) =>
                        setMaxInstances(
                          Math.max(1, Math.min(maxAllowedInstances, Number(e.target.value) || 1)),
                        )
                      }
                    />
                  </label>

                  {spawns.length > 0 && (
                    <div className="rounded-xl border border-neutral-800 bg-neutral-950/60 p-3 text-xs space-y-1">
                      <strong className="block text-neutral-300">
                        {t("Auto-selected collision-free spawn slots")}
                      </strong>
                      <p className="text-neutral-400">
                        {spawns
                          .filter((s) => !s.occupied)
                          .slice(0, maxInstances)
                          .map((s) => localizedField(lang, s.label, s.label_zh))
                          .join(" · ") || t("Spaced offsets will be generated automatically.")}
                      </p>
                    </div>
                  )}
                </div>
              )}

              <label className="flex items-center gap-2.5 text-sm cursor-pointer">
                <input
                  type="checkbox"
                  checked={allowControl}
                  onChange={(e) => setAllowControl(e.target.checked)}
                />
                {t("Allow task and action requests")}
              </label>

              {error && (
                <p role="alert" className="error-text">
                  {error}
                </p>
              )}
            </>
          ) : (
            <div className="space-y-4">
              <div className="state-banner state-banner-live text-sm">
                <strong>{t("Agent paired and ready")}</strong> ·{" "}
                <span className="muted">
                  {result.connection.name}
                  {result.host_mode === "dev" ? " (dev)" : ""}
                </span>
              </div>

              <div className="filter-pill-group" role="tablist">
                <button
                  type="button"
                  role="tab"
                  aria-selected={tab === "cli"}
                  className={`nerv-control filter-pill ${tab === "cli" ? "nerv-selected" : ""}`}
                  onClick={() => setTab("cli")}
                >
                  {t("CLI Command")}
                </button>
                <button
                  type="button"
                  role="tab"
                  aria-selected={tab === "json"}
                  className={`nerv-control filter-pill ${tab === "json" ? "nerv-selected" : ""}`}
                  onClick={() => setTab("json")}
                >
                  {t("MCP JSON")}
                </button>
                <button
                  type="button"
                  role="tab"
                  aria-selected={tab === "ids"}
                  className={`nerv-control filter-pill ${tab === "ids" ? "nerv-selected" : ""}`}
                  onClick={() => setTab("ids")}
                >
                  {t("Adapter IDs")}
                </button>
              </div>

              {tab === "cli" && (
                <div className="space-y-2">
                  <pre className="project-code font-mono text-xs">{result.cli_command}</pre>
                  <button
                    type="button"
                    className="nerv-control nerv-primary action action-sm"
                    onClick={() => copyText("cli", result.cli_command)}
                  >
                    {copied === "cli" ? t("Copied!") : t("Copy CLI command")}
                  </button>
                </div>
              )}

              {tab === "json" && (
                <div className="space-y-2">
                  <pre className="project-code font-mono text-xs">{mcpJsonString}</pre>
                  <button
                    type="button"
                    className="nerv-control nerv-primary action action-sm"
                    onClick={() => copyText("json", mcpJsonString)}
                  >
                    {copied === "json" ? t("Copied!") : t("Copy MCP JSON")}
                  </button>
                </div>
              )}

              {tab === "ids" && (
                <div className="space-y-3">
                  <pre className="project-code font-mono text-xs">{idsText}</pre>
                  <div className="flex flex-wrap gap-2">
                    <button
                      type="button"
                      className="nerv-control action action-sm"
                      onClick={() => copyText("ids", idsText)}
                    >
                      {copied === "ids" ? t("Copied!") : t("Copy IDs")}
                    </button>
                    {result.token && (
                      <>
                        <button
                          type="button"
                          className="nerv-control action action-sm"
                          onClick={() => setShowToken((v) => !v)}
                        >
                          {showToken ? t("Hide token") : t("Reveal token")}
                        </button>
                        <button
                          type="button"
                          className="nerv-control action action-sm"
                          onClick={() => copyText("token", result.token)}
                        >
                          {copied === "token" ? t("Copied!") : t("Copy token")}
                        </button>
                      </>
                    )}
                  </div>
                  {showToken && result.token && (
                    <input
                      className="nerv-input font-mono text-xs"
                      readOnly
                      value={result.token}
                      aria-label={t("Connection token")}
                    />
                  )}
                </div>
              )}

              <p className="muted text-xs">
                {t(
                  "NERV saved the local bearer credential for `nerv mcp`. Run the bridge while this NERV Host is running.",
                )}
              </p>
            </div>
          )}
        </div>

        <footer className="nerv-modal-footer">
          {!result ? (
            <>
              <button
                type="button"
                className="nerv-control action"
                disabled={busy}
                onClick={onClose}
              >
                {t("Cancel")}
              </button>
              <button
                type="button"
                className="nerv-control nerv-primary action"
                disabled={
                  busy ||
                  (mode === "attach" ? !projectId : !worldId)
                }
                onClick={submit}
              >
                {busy ? t("Pairing…") : t("Pair & Generate Command")}
              </button>
            </>
          ) : (
            <button
              type="button"
              className="nerv-control nerv-primary action"
              onClick={onClose}
            >
              {t("Done")}
            </button>
          )}
        </footer>
      </div>
    </div>
  );
}
