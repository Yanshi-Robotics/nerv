"use client";
import { useEffect, useState } from "react";
import {
  checkRelease,
  type NodeInfo,
  type Registry,
  type SessionSummary,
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

export default function SettingsPage({
  section,
  registry,
  session,
  bodyNode,
  version,
  channel,
  versionError,
  navigate,
  onChanged,
}: {
  section: string;
  registry: Registry | null;
  session: SessionSummary | null;
  bodyNode: NodeInfo | null;
  version: string;
  channel: string;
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
                    {channel && (
                      <span
                        className={`state-pill ${
                          channel === "preview" ? "state-pill-warn" : "state-pill-live"
                        }`}
                      >
                        {channel}
                      </span>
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
