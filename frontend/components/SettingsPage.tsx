"use client";
import { useEffect, useState } from "react";
import {
  checkRelease,
  getRenderingSettings,
  updateRenderingSettings,
  type NodeInfo,
  type Registry,
  type RenderMode,
  type RenderingSettings,
  type SessionSummary,
  type ViewportQuality,
} from "@/lib/api";
import { getRobotActions } from "@/lib/projects";
import { useI18n } from "@/lib/i18n";
import ControlSchemes from "./ControlSchemes";
import ThemeToggle from "./ThemeToggle";
import LangToggle from "./LangToggle";
import NervDashboard from "./NervDashboard";
import SessionLogsView from "./SessionLogsView";
import SystemInstallation from "./SystemInstallation";

const SECTIONS = [
  ["general", "General"],
  ["guardrails", "Action guardrails"],
  ["diagnostics", "Diagnostics"],
  ["system", "System & Updates"],
] as const;

function GuardrailSettings({
  registry,
  session,
  bodyNode,
  navigate,
  onChanged,
}: {
  registry: Registry | null;
  session: SessionSummary | null;
  bodyNode?: NodeInfo | null;
  navigate: (route: string) => void;
  onChanged: () => void;
}) {
  const { t } = useI18n();
  const bodies = registry?.bodies || [];
  const [robot, setRobot] = useState("");
  const [mode, setMode] = useState<"sim" | "real">("sim");
  const [actions, setActions] = useState<{ name: string; kind: string; description: string }[]>([]);
  const [source, setSource] = useState("");
  const [error, setError] = useState("");

  useEffect(() => {
    if (!robot && bodies.length > 0) {
      setRobot(bodies[0].name);
    }
  }, [bodies, robot]);

  const activeBody = bodies.find((b) => b.name === robot);
  const realAllowed = Boolean(activeBody?.buses?.real?.enabled);

  useEffect(() => {
    if (!realAllowed && mode === "real") setMode("sim");
  }, [realAllowed, mode]);

  useEffect(() => {
    if (session?.body || !robot) return;
    let alive = true;
    setError("");
    getRobotActions(robot, mode)
      .then((res) => {
        if (!alive) return;
        setActions(res.actions || []);
        setSource(res.source || "");
      })
      .catch((e) => {
        if (alive) {
          setActions([]);
          setError((e as Error).message);
        }
      });
    return () => {
      alive = false;
    };
  }, [session?.body, robot, mode]);

  return (
    <div className="settings-content space-y-5">
      {!session?.body && (
        <div className="rounded-xl border border-neutral-800 bg-neutral-900/60 p-4 grid gap-3 sm:grid-cols-2">
          <label className="form-label">
            {t("Robot")}
            <select
              className="nerv-input"
              value={robot}
              onChange={(e) => setRobot(e.target.value)}
            >
              {bodies.map((b) => (
                <option key={b.name} value={b.name}>
                  {b.label || b.name}
                </option>
              ))}
            </select>
          </label>
          <label className="form-label">
            {t("Environment")}
            <select
              className="nerv-input"
              value={mode}
              onChange={(e) => setMode(e.target.value as "sim" | "real")}
            >
              <option value="sim">{t("Simulation")}</option>
              {realAllowed && <option value="real">{t("Real World")}</option>}
            </select>
          </label>
          {source && (
            <p className="text-xs text-neutral-400 sm:col-span-2">
              {t("Action metadata source")}: <code className="font-mono">{source}</code>
            </p>
          )}
        </div>
      )}

      <ControlSchemes
        session={session?.body ? session : null}
        bodyNode={bodyNode}
        offline={robot ? { robot, mode, actions } : undefined}
        onSetup={() => navigate("robots")}
        onChanged={onChanged}
      />

      {error && (
        <p role="alert" className="error-text text-sm">
          {error}
        </p>
      )}
    </div>
  );
}

function GraphicsSettingsSection() {
  const { t } = useI18n();
  const [settings, setSettings] = useState<RenderingSettings | null>(null);
  const [busy, setBusy] = useState(false);
  const [restartNotice, setRestartNotice] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    let alive = true;
    getRenderingSettings(false)
      .then((data) => {
        if (alive) setSettings(data);
      })
      .catch(() => {});
    const onSync = (ev: Event) => {
      const detail = (ev as CustomEvent<RenderingSettings>).detail;
      if (detail && typeof detail === "object") {
        setSettings(detail);
        if (detail.restart_required) setRestartNotice(true);
      }
    };
    window.addEventListener("nerv-rendering-change", onSync);
    return () => {
      alive = false;
      window.removeEventListener("nerv-rendering-change", onSync);
    };
  }, []);

  async function apply(patch: { mode?: RenderMode; quality?: ViewportQuality }) {
    if (busy) return;
    setBusy(true);
    setError("");
    try {
      const updated = await updateRenderingSettings(patch);
      setSettings(updated);
      if (patch.mode !== undefined) {
        setRestartNotice(Boolean(updated.restart_required));
      }
    } catch (e) {
      setError((e as Error).message || t("Failed to update rendering settings"));
    } finally {
      setBusy(false);
    }
  }

  async function recheckGpu() {
    if (busy) return;
    setBusy(true);
    setError("");
    try {
      const data = await getRenderingSettings(true);
      setSettings(data);
    } catch (e) {
      setError((e as Error).message || t("Failed to detect GPU"));
    } finally {
      setBusy(false);
    }
  }

  const gpu = settings?.gpu;
  const vramLabel = gpu && gpu.vram_mb >= 1024 ? ` · ${(gpu.vram_mb / 1024).toFixed(1)} GB VRAM` : "";
  const driverLabel = gpu?.driver ? ` · Driver ${gpu.driver}` : "";

  return (
    <div className="settings-row settings-row-stack">
      <div className="flex flex-wrap items-start justify-between gap-3 w-full">
        <div>
          <h2>{t("GPU rendering & viewport quality")}</h2>
          <p className="muted">
            {t("Manually choose GPU hardware acceleration or CPU fallback, and pick HD / 1080p / 2K viewport clarity based on your GPU.")}
          </p>
        </div>
        <button
          type="button"
          className="nerv-control action action-sm"
          disabled={busy}
          onClick={() => void recheckGpu()}
        >
          {t("Re-detect GPU")}
        </button>
      </div>

      <div className="w-full rounded-xl border border-neutral-800/80 bg-neutral-900/40 p-4 space-y-4">
        <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
          <div className="flex items-center gap-2">
            <span
              className={`quality-hw-dot ${
                settings?.effective_mode === "cpu" || !gpu?.has_gpu
                  ? "quality-hw-dot-cpu"
                  : "quality-hw-dot-gpu"
              }`}
              aria-hidden="true"
            />
            <strong>
              {gpu?.has_gpu
                ? `${gpu.name || t("Hardware GPU")}${vramLabel}${driverLabel}`
                : t("No hardware GPU detected (CPU software rendering)")}
            </strong>
          </div>
          <span
            className={`state-pill text-[10px] ${
              settings?.effective_mode === "cpu" ? "state-pill-warn" : "state-pill-live"
            }`}
          >
            {settings?.effective_mode === "cpu" ? t("CPU Software") : t("GPU Hardware")}
          </span>
        </div>

        <div className="grid gap-4 sm:grid-cols-2">
          <div className="space-y-1.5">
            <span className="inspector-label block text-[11px]">{t("Render engine")}</span>
            <div className="quality-mode-bar" role="radiogroup" aria-label={t("Render engine")}>
              {(
                [
                  ["auto", t("Auto")],
                  ["gpu", t("GPU Hardware")],
                  ["cpu", t("CPU Software")],
                ] as const
              ).map(([id, label]) => {
                const active = (settings?.mode ?? "auto") === id;
                const disabled = busy || (id === "gpu" && settings !== null && !settings.gpu.has_gpu);
                return (
                  <button
                    key={id}
                    type="button"
                    role="radio"
                    aria-checked={active}
                    disabled={disabled}
                    className={`quality-mode-btn ${active ? "quality-mode-btn-active" : ""}`}
                    onClick={() => void apply({ mode: id })}
                  >
                    {label}
                  </button>
                );
              })}
            </div>
          </div>

          <div className="space-y-1.5">
            <span className="inspector-label block text-[11px]">{t("Viewport clarity")}</span>
            <div className="flex flex-wrap gap-1.5" role="radiogroup" aria-label={t("Viewport clarity")}>
              {(settings?.presets ?? []).map((preset) => {
                const active = settings?.quality === preset.id;
                const disabled = busy || !preset.available;
                return (
                  <button
                    key={preset.id}
                    type="button"
                    role="radio"
                    aria-checked={active}
                    disabled={disabled}
                    title={
                      preset.reason
                        ? t(preset.reason)
                        : `${preset.width}×${preset.height} · ${preset.fps} FPS`
                    }
                    className={`nerv-control filter-pill text-xs ${active ? "nerv-selected" : ""}`}
                    onClick={() => void apply({ quality: preset.id })}
                  >
                    {preset.id === "auto" ? t("Auto") : preset.label}
                  </button>
                );
              })}
            </div>
          </div>
        </div>

        {restartNotice && (
          <p className="text-xs text-amber-400">
            {t("Render engine saved — restart the active simulation to apply.")}
          </p>
        )}
        {error && (
          <p role="alert" className="error-text text-xs">
            {error}
          </p>
        )}
      </div>
    </div>
  );
}

export default function SettingsPage({
  section,
  registry,
  session,
  bodyNode,
  version,
  hostMode,
  versionError,
  navigate,
  onChanged,
}: {
  section: string;
  registry: Registry | null;
  session: SessionSummary | null;
  bodyNode: NodeInfo | null;
  version: string;
  hostMode: "dev" | "release";
  versionError: boolean;
  navigate: (r: string) => void;
  onChanged: () => void;
}) {
  const { t } = useI18n();
  const [release, setRelease] = useState("");
  const [showLogs, setShowLogs] = useState(false);
  const active = SECTIONS.some(([id]) => id === section) ? section : "general";

  return (
    <section className="settings-layout">
      <details className="settings-mobile">
        <summary>
          {t("Settings")} ·{" "}
          {t(SECTIONS.find(([id]) => id === active)?.[1] || "General")}
        </summary>
        {SECTIONS.map(([id, label]) => (
          <button
            key={id}
            className="nerv-nav"
            onClick={(e) => {
              navigate(`settings/${id}`);
              e.currentTarget.closest("details")?.removeAttribute("open");
            }}
          >
            {t(label)}
          </button>
        ))}
      </details>

      <nav className="settings-nav" aria-label={t("Settings")}>
        <h1>{t("Settings")}</h1>
        {SECTIONS.map(([id, label]) => (
          <button
            key={id}
            className={`nerv-nav ${active === id ? "nerv-selected" : ""}`}
            aria-current={active === id ? "page" : undefined}
            onClick={() => navigate(`settings/${id}`)}
          >
            {t(label)}
          </button>
        ))}
      </nav>

      <div className="settings-detail">
        {active === "general" && (
          <div className="settings-content">
            <h1>{t("General")}</h1>
            <div className="settings-row">
              <div>
                <h2>{t("Appearance")}</h2>
                <p className="muted">
                  {t("Choose a comfortable theme for your workspace.")}
                </p>
              </div>
              <ThemeToggle />
            </div>
            <div className="settings-row">
              <div>
                <h2>{t("Language")}</h2>
                <p className="muted">
                  {t("Switch interface labels and robot/world descriptions.")}
                </p>
              </div>
              <LangToggle />
            </div>
            <GraphicsSettingsSection />
            <div className="settings-row">
              <div>
                <h2>{t("Physical hardware setup")}</h2>
                <p className="muted">
                  {t("Configure SO-101 serial/camera calibration or ROS 2 hardware topics inside the Robot Showroom.")}
                </p>
              </div>
              <button
                className="nerv-control action"
                onClick={() => navigate("robots")}
              >
                {t("Open 3D Showroom")}
              </button>
            </div>
          </div>
        )}

        {active === "guardrails" && (
          <GuardrailSettings
            registry={registry}
            session={session}
            bodyNode={bodyNode}
            navigate={navigate}
            onChanged={onChanged}
          />
        )}

        {active === "diagnostics" && (
          <div className="h-full flex flex-col">
            <div className="flex items-center gap-2 border-b border-neutral-800 px-6 py-3">
              <button
                className={`nerv-control filter-pill ${!showLogs ? "nerv-selected" : ""}`}
                onClick={() => setShowLogs(false)}
              >
                {t("Nodes & Signals")}
              </button>
              <button
                className={`nerv-control filter-pill ${showLogs ? "nerv-selected" : ""}`}
                onClick={() => setShowLogs(true)}
              >
                {t("Session Logs")}
              </button>
            </div>
            <div className="flex-1 min-h-0 overflow-auto">
              {showLogs ? (
                <SessionLogsView embedded sessionId={session?.id || ""} />
              ) : (
                <NervDashboard
                  embedded
                  onOpenLogs={() => setShowLogs(true)}
                  onNodesChanged={onChanged}
                />
              )}
            </div>
          </div>
        )}

        {active === "system" && (
          <div className="settings-content space-y-8">
            <div className="space-y-3">
              <h1>{t("System & Updates")}</h1>
              <div className="rounded-xl border border-neutral-800 bg-neutral-900/60 p-4 flex flex-wrap items-center justify-between gap-4">
                <div>
                  <div className="flex items-center gap-2">
                    <strong className="text-xl">
                      {version ? `NERV ${version}` : t(versionError ? "Unable to read version." : "Loading version…")}
                    </strong>
                    {hostMode === "dev" && (
                      <span className="state-pill state-pill-warn">dev</span>
                    )}
                  </div>
                  <p className="muted text-xs mt-1">
                    {t("Hardware acceptance and motion safety remain independent of software updates.")}
                  </p>
                </div>
                <button
                  className="nerv-control action"
                  onClick={() =>
                    checkRelease()
                      .then((v) =>
                        setRelease(
                          `${v.installed_version || version} → ${v.available_version}`,
                        ),
                      )
                      .catch((e) => setRelease((e as Error).message))
                  }
                >
                  {t("Check for updates")}
                </button>
              </div>
              {release && (
                <p role="status" className="text-sm">
                  {release}
                </p>
              )}
              <pre className="project-code font-mono text-xs">
                {"nerv update --check\nnerv update\nnerv rollback"}
              </pre>
            </div>

            <SystemInstallation />

            <div className="space-y-2 border-t border-neutral-800 pt-6">
              <h2 className="text-base font-semibold">{t("3D Robot Model Credits & Licenses")}</h2>
              <div className="flex flex-wrap gap-4 text-xs">
                <a className="underline" href="/robots/so101/NOTICE.md" target="_blank" rel="noreferrer">
                  SO-101 (Apache-2.0)
                </a>
                <a className="underline" href="/robots/lekiwi-base/NOTICE.md" target="_blank" rel="noreferrer">
                  LeKiwi Base (Apache-2.0)
                </a>
                <a className="underline" href="/robots/lekiwi-full/NOTICE.md" target="_blank" rel="noreferrer">
                  LeKiwi Full (Apache-2.0)
                </a>
                <a className="underline" href="/robots/kite1/NOTICE.md" target="_blank" rel="noreferrer">
                  Kite-1 (MIT)
                </a>
                <a className="underline" href="/robots/g1/NOTICE.md" target="_blank" rel="noreferrer">
                  Unitree G1 (BSD-3-Clause)
                </a>
                <a className="underline" href="/robots/go2/NOTICE.md" target="_blank" rel="noreferrer">
                  Unitree Go2 (BSD-3-Clause)
                </a>
                <a
                  className="underline"
                  href="https://github.com/Yanshi-Robotics/nerv/releases"
                  target="_blank"
                  rel="noreferrer"
                >
                  {t("Release notes")}
                </a>
              </div>
            </div>
          </div>
        )}
      </div>
    </section>
  );
}
