"use client";
import { useEffect, useState } from "react";
import {
  cancelModuleInstall,
  installModule,
  moduleCatalog,
  pauseModuleInstall,
  resumeModuleInstall,
  setupDevice,
} from "@/lib/api";
import InstallJobCard, { InstallationLocation } from "./InstallJobCard";
import { watchInstallLog, type InstallJob } from "@/lib/install-progress";
import { useI18n } from "@/lib/i18n";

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
  onChanged,
  onOpen,
}: {
  only?: string;
  onChanged: () => void;
  onOpen?: (id: string) => void;
}) {
  const { t } = useI18n();
  const [data, setData] = useState<{ modules: Module[]; jobs: InstallJob[] }>({
    modules: [],
    jobs: [],
  });
  const [ros2Env, setRos2Env] = useState<Ros2Env | null>(null);
  const [ros2Checked, setRos2Checked] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    return watchInstallLog(
      () => moduleCatalog(),
      (value) => {
        setData(value);
        setError("");
      },
      (e) => setError((e as Error).message),
      1000,
    );
  }, []);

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
      return t("MuJoCo physics and rendering engine shared by simulation worlds. Install scenes from Scene Assets; policies remain separate.");
    }
    if (m.id === "driver-ros2") {
      return t("Pure-Python ROS 2 Jazzy robot driver for mobile and aerial robots (Linux x86_64; requires local ROS 2 Jazzy).");
    }
    return t("LeRobot 0.6.1 and Feetech driver. Connecting the arm is a separate step.");
  };

  const modules = data.modules.filter((m) => !only || m.id === only);
  const jobs = data.jobs.filter((j) => {
    const kind = (j as InstallJob & { kind?: string }).kind;
    if (kind && kind !== "component") return false;
    return !only || j.module === only;
  });
  const latest = jobs.filter(
    (j, i) => !jobs.slice(i + 1).some((v) => v.module === j.module),
  );
  const active = latest.filter((j) => ["queued", "running"].includes(j.state));
  const pending = latest.filter((j) =>
    ["queued", "running", "paused", "waiting"].includes(j.state),
  );

  const card = (m: Module) => (
    <article className="rounded-xl border border-neutral-800 bg-neutral-900/60 p-4 space-y-3" key={m.id}>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h3 className="font-semibold">{displayLabel(m)}</h3>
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
      <p className="muted">{describeModule(m)}</p>
      {m.provides && m.provides.length > 0 && (
        <div className="flex flex-wrap gap-1.5">
          {m.provides.map((cap) => (
            <span key={cap} className="state-pill state-pill-neutral text-[11px] font-mono">
              {cap}
            </span>
          ))}
        </div>
      )}
      {m.id === "sim-mujoco" && (
        <a className="text-xs underline" href="#library/assets">
          {t("Scene assets")}
        </a>
      )}
      {m.compatible === false && (
        <p role="status" className="error-text text-sm">
          {m.reason}{" "}
          <a className="underline" href="#settings/system">
            {t("System & Updates")}
          </a>
        </p>
      )}
      <InstallationLocation path={m.installation_path} root={m.installation_root} />
      {m.installed && !m.needs_repair ? (
        <div className="flex flex-wrap items-center gap-3">
          {onOpen && (
            <button
              className="nerv-control nerv-primary action action-sm"
              onClick={() => onOpen(m.id)}
            >
              {t("Open")}
            </button>
          )}
          <details>
            <summary className="cursor-pointer text-xs py-1">{t("Maintenance")}</summary>
            <button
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
    <section className={only ? "space-y-4" : "settings-content space-y-6"}>
      {!only && (
        <>
          <h1>{t("Components")}</h1>
          <p className="muted">
            {t("Install only the components you need. Training environments remain separate.")}
          </p>
        </>
      )}

      <div className="space-y-3">
        <h2>{t("Installed")}</h2>
        {modules.filter((m) => m.installed || m.needs_repair).map(card)}
        {!modules.some((m) => m.installed || m.needs_repair) && (
          <p className="muted">{t("No components installed yet.")}</p>
        )}
      </div>

      {/* System ROS 2 read-only status */}
      {!only && ros2Checked && (
        <div className="space-y-3">
          <h2>{t("System environments")}</h2>
          <article className="rounded-xl border border-neutral-800 bg-neutral-900/60 p-4 space-y-2">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <h3 className="font-semibold">ROS 2 ({ros2Env?.ros_distro || "system"})</h3>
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
              <dl className="detail-list">
                <div>
                  <dt>ROS_DISTRO</dt>
                  <dd className="font-mono">{ros2Env.ros_distro || "—"}</dd>
                </div>
                <div>
                  <dt>ROS_DOMAIN_ID</dt>
                  <dd className="font-mono">{ros2Env.ros_domain_id ?? "0"}</dd>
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

      {pending.length > 0 && (
        <div className="space-y-3">
          <h2>{t("Installation progress")}</h2>
          {pending.map(jobCard)}
        </div>
      )}

      <div className="space-y-3">
        <h2>{t("Available to install")}</h2>
        {modules
          .filter(
            (m) =>
              !m.installed &&
              !m.needs_repair &&
              !pending.some((j) => j.module === m.id),
          )
          .map(card)}
      </div>

      {latest.some((j) => !pending.includes(j)) && (
        <details>
          <summary className="cursor-pointer">{t("Installation history")}</summary>
          <div className="space-y-3 py-3">
            {latest.filter((j) => !pending.includes(j)).map(jobCard)}
          </div>
        </details>
      )}

      {error && (
        <p role="alert" className="error-text">
          {error}
        </p>
      )}
    </section>
  );
}
