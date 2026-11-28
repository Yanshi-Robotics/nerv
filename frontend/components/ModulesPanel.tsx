"use client";
import { useEffect, useState } from "react";
import { buildComponentCustomizePrompt, resolveNervHome } from "@/lib/ai-prompts";
import {
  cancelModuleInstall,
  installModule,
  moduleCatalog,
  pauseModuleInstall,
  resumeModuleInstall,
  setupDevice,
  type HostMode,
} from "@/lib/api";
import { useI18n } from "@/lib/i18n";
import { watchInstallLog, type InstallJob } from "@/lib/install-progress";
import AiPromptCard from "./AiPromptCard";
import InstallJobCard, { InstallationLocation } from "./InstallJobCard";

type Module = {
  id: string;
  label: string;
  label_zh?: string;
  category?: string;
  provides?: string[];
  system_requires?: string[];
  installed: boolean;
  needs_repair?: boolean;
  download_bytes: number | null;
  compatible?: boolean;
  reason?: string;
  backend?: string;
  cached_bytes?: number;
  installation_root?: string;
  installation_path?: string | null;
};

type Ros2Env = {
  ok: boolean;
  version?: string;
  rclpy_available: boolean;
  rclpy_error?: string;
  ros_distro?: string;
  ros_domain_id?: string;
  ament_prefix_path?: string;
};

export default function ModulesPanel({
  only,
  hostMode,
  onChanged,
  onOpen,
  onOpenForAi,
}: {
  only?: string;
  hostMode?: HostMode | null;
  onChanged: () => void;
  onOpen?: (id: string) => void;
  onOpenForAi?: () => void;
}) {
  const { t, lang } = useI18n();
  const [data, setData] = useState<{ modules: Module[]; jobs: InstallJob[] }>({
    modules: [],
    jobs: [],
  });
  const [ros2Env, setRos2Env] = useState<Ros2Env | null>(null);
  const [ros2Checked, setRos2Checked] = useState(false);
  const [error, setError] = useState("");

  const readOnlyLibrary = !only;
  const nervHome = resolveNervHome(hostMode);

  useEffect(() => {
    if (readOnlyLibrary) {
      let alive = true;
      moduleCatalog()
        .then((value) => {
          if (alive) {
            setData(value);
            setError("");
          }
        })
        .catch((e) => {
          if (alive) setError((e as Error).message);
        });
      return () => {
        alive = false;
      };
    }
    return watchInstallLog(
      () => moduleCatalog(),
      (value) => {
        setData(value);
        setError("");
      },
      (e) => setError((e as Error).message),
      1000,
    );
  }, [readOnlyLibrary]);

  useEffect(() => {
    if (only) return;
    let alive = true;
    setupDevice("environment", {}, "ros2")
      .then((res) => {
        if (alive) {
          setRos2Env(res as Ros2Env);
          setRos2Checked(true);
        }
      })
      .catch(() => {
        if (alive) {
          setRos2Env(null);
          setRos2Checked(true);
        }
      });
    return () => {
      alive = false;
    };
  }, [only]);

  async function install(id: string) {
    try {
      setError("");
      await installModule(id);
      setData(await moduleCatalog());
      onChanged();
    } catch (e) {
      setError((e as Error).message);
    }
  }

  const displayLabel = (m: Module) =>
    m.id === "sim-mujoco" ? t("MuJoCo Simulation Engine") : m.label;

  const describeModule = (m: Module) => {
    if (m.id === "sim-mujoco") {
      return t(
        "MuJoCo physics and rendering engine shared by simulation worlds. Install scenes from Scene Assets; policies remain separate.",
      );
    }
    if (m.id === "driver-ros2") {
      return t(
        "Pure-Python ROS 2 Jazzy robot driver for mobile and aerial robots (Linux x86_64; requires local ROS 2 Jazzy).",
      );
    }
    return t("LeRobot 0.6.1 and Feetech driver. Connecting the arm is a separate step.");
  };

  const modules = data.modules.filter((m) => !only || m.id === only);
  const jobs = data.jobs.filter((j) => {
    const kind = (j as InstallJob & { kind?: string }).kind;
    if (kind && kind !== "component") return false;
    return !only || j.module === only;
  });
  const latest = jobs.filter((j, i) => !jobs.slice(i + 1).some((v) => v.module === j.module));
  const active = latest.filter((j) => ["queued", "running"].includes(j.state));
  const pending = latest.filter((j) =>
    ["queued", "running", "paused", "waiting"].includes(j.state),
  );

  const card = (m: Module) => (
    <article className="world-instance-card space-y-3" key={m.id}>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h3 className="text-sm font-semibold">{displayLabel(m)}</h3>
        <span
          className={`state-pill ${
            m.needs_repair
              ? "state-pill-danger"
              : m.installed
                ? "state-pill-live"
                : "state-pill-neutral"
          }`}
        >
          {t(m.needs_repair ? "Needs repair" : m.installed ? "Installed" : "Not installed")}
        </span>
      </div>
      <p className="muted text-xs">{describeModule(m)}</p>
      {m.provides && m.provides.length > 0 && (
        <div className="flex flex-wrap gap-1.5">
          {m.provides.map((cap) => (
            <span key={cap} className="spec-chip spec-chip-mono">
              {cap}
            </span>
          ))}
        </div>
      )}
      {m.compatible === false && (
        <p role="status" className="error-text text-xs">
          {m.reason}
        </p>
      )}
      <InstallationLocation path={m.installation_path} root={m.installation_root} />
      {readOnlyLibrary ? (
        <div className="flex flex-wrap items-center justify-between gap-2">
          <code className="font-mono text-[11px] text-neutral-400">
            nerv install-runtime {m.id}
          </code>
          {m.installed && !m.needs_repair && onOpen && (
            <button
              type="button"
              className="nerv-control action action-xs"
              onClick={() => onOpen(m.id)}
            >
              {t("Open")}
            </button>
          )}
        </div>
      ) : m.installed && !m.needs_repair ? (
        <div className="flex flex-wrap items-center gap-3">
          {onOpen && (
            <button
              type="button"
              className="nerv-control nerv-primary action action-sm"
              onClick={() => onOpen(m.id)}
            >
              {t("Open")}
            </button>
          )}
          <details>
            <summary className="cursor-pointer text-xs py-1">{t("Maintenance")}</summary>
            <button
              type="button"
              className="nerv-control action action-sm mt-2"
              disabled={!!active.length || m.compatible === false}
              onClick={() => install(m.id)}
            >
              {t("Reinstall component")}
            </button>
          </details>
        </div>
      ) : (
        <>
          <p className="text-xs text-neutral-400">
            {m.download_bytes != null
              ? `${(m.download_bytes / 1048576).toFixed(1)} MiB${m.backend ? ` · ${m.backend}` : ""}`
              : t("Download plan unavailable")}
            {m.cached_bytes != null &&
              ` · ${t("Cached")}: ${(m.cached_bytes / 1048576).toFixed(1)} MiB`}
          </p>
          <button
            type="button"
            className="nerv-control nerv-primary action"
            disabled={!!active.length || m.compatible === false}
            onClick={() => install(m.id)}
          >
            {t(m.needs_repair ? "Repair component" : "Install component")}
          </button>
        </>
      )}
    </article>
  );

  const jobCard = (job: InstallJob) => {
    const mod = data.modules.find((m) => m.id === job.module);
    return (
      <InstallJobCard
        key={job.id}
        job={job}
        label={mod ? displayLabel(mod) : job.module}
        root={mod?.installation_root}
        onCancel={() => {
          cancelModuleInstall(job.id).catch((e) => setError((e as Error).message));
        }}
        onPause={() => {
          pauseModuleInstall(job.id).catch((e) => setError((e as Error).message));
        }}
        onRetry={() => {
          resumeModuleInstall(job.id)
            .then(() => moduleCatalog())
            .then(setData)
            .catch((e) => setError((e as Error).message));
        }}
        retryDisabled={!!active.length}
      />
    );
  };

  return (
    <section className={only ? "space-y-4" : "space-y-6"}>
      {modules.length === 0 && !only ? (
        <div className="world-specs-card space-y-2">
          <div className="flex flex-wrap items-center gap-2">
            <span className="status-dot status-dot-live" aria-hidden="true" />
            <h2 className="section-title">{t("Local source runtime active")}</h2>
            <code className="spec-chip spec-chip-mono">{nervHome}</code>
          </div>
          <p className="muted text-xs leading-relaxed">
            {t(
              "Running in local source development mode: MuJoCo simulation and ROS 2 runtime packages are loaded directly from your isolated editable dev environment. Downloadable component packages appear in packaged NERV releases.",
            )}
          </p>
        </div>
      ) : (
        <div className="space-y-3">
          <h2 className="section-title">{t("Runtime components")}</h2>
          <div className="grid gap-3 md:grid-cols-2">{modules.map(card)}</div>
        </div>
      )}

      {/* System ROS 2 read-only status */}
      {!only && ros2Checked && (
        <div className="space-y-3">
          <h2 className="section-title">{t("System environments")}</h2>
          <article className="world-instance-card space-y-3">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <h3 className="text-sm font-semibold">ROS 2 ({ros2Env?.ros_distro || "system"})</h3>
              <span
                className={`state-pill ${
                  ros2Env?.rclpy_available ? "state-pill-live" : "state-pill-neutral"
                }`}
              >
                {ros2Env?.rclpy_available ? t("Available (read-only)") : t("Not detected")}
              </span>
            </div>
            <p className="muted text-xs">
              {t(
                "Managed by your host OS. Used by ROS 2 mobile robots and virtual city simulation bridges.",
              )}
            </p>
            {ros2Env && (
              <dl className="spec-dl">
                <div>
                  <dt>ROS_DISTRO</dt>
                  <dd className="font-mono text-xs">{ros2Env.ros_distro || "—"}</dd>
                </div>
                <div>
                  <dt>ROS_DOMAIN_ID</dt>
                  <dd className="font-mono text-xs">{ros2Env.ros_domain_id ?? "0"}</dd>
                </div>
                {ros2Env.ament_prefix_path && (
                  <div>
                    <dt>AMENT_PREFIX_PATH</dt>
                    <dd className="font-mono text-xs">{ros2Env.ament_prefix_path}</dd>
                  </div>
                )}
              </dl>
            )}
          </article>
        </div>
      )}

      {!readOnlyLibrary && pending.length > 0 && (
        <div className="space-y-3">
          <h2 className="section-title">{t("Installation progress")}</h2>
          {pending.map(jobCard)}
        </div>
      )}

      {readOnlyLibrary && (
        <AiPromptCard
          title={t("AI-Agent Prompt · Install Runtimes or Add Custom Robots")}
          subtitle={t(
            "Give this prompt to your AI coding agent to install optional runtimes, check ROS 2 / MuJoCo health, or author a custom robot body.yaml and driver package.",
          )}
          prompt={buildComponentCustomizePrompt(lang, hostMode)}
          fileLabel="customize-runtime-prompt.md"
          defaultExpanded
          onOpenForAi={onOpenForAi}
        />
      )}

      {error && (
        <p role="alert" className="error-text text-xs">
          {error}
        </p>
      )}
    </section>
  );
}
