"use client";
import { useEffect, useMemo, useState } from "react";
import {
  localizedField,
  type BodySpec,
  type Registry,
} from "@/lib/api";
import { useI18n } from "@/lib/i18n";
import NavigationIcon from "./NavigationIcon";
import { compatibleWorldsForRobot, type NewProjectPreset } from "./NewProjectModal";
import RobotShowroomStage from "./RobotShowroomStage";
import Ros2DeviceSetup from "./Ros2DeviceSetup";
import RuntimeSetup from "./RuntimeSetup";

function sensorBadgeLabel(sensorName: string, t: (k: string) => string): string {
  if (sensorName.startsWith("camera:")) return `${t("Camera")} · ${sensorName.slice(7)}`;
  if (sensorName.startsWith("lidar:")) return t("360° LiDAR");
  if (sensorName.startsWith("imu:")) return t("6-Axis IMU");
  if (sensorName.startsWith("range:")) return t("Downward ToF");
  if (sensorName.startsWith("flow:")) return t("Optical Flow");
  return sensorName;
}

export default function RobotShowroomPage({
  registry,
  selectedRobot,
  onSelectRobot,
  onNewProject,
  onNavigate,
  onChanged,
}: {
  registry: Registry | null;
  selectedRobot?: string;
  onSelectRobot?: (name: string) => void;
  onNewProject: (preset?: NewProjectPreset) => void;
  onNavigate: (route: string) => void;
  onChanged: () => void;
}) {
  const { t, lang } = useI18n();
  const bodies = registry?.bodies || [];
  const [localSelected, setLocalSelected] = useState(selectedRobot || "");
  const [hardwareDrawerOpen, setHardwareDrawerOpen] = useState(false);

  const effectiveSelected =
    selectedRobot && bodies.some((b) => b.name === selectedRobot)
      ? selectedRobot
      : localSelected && bodies.some((b) => b.name === localSelected)
        ? localSelected
        : bodies[0]?.name || "";

  function chooseRobot(name: string) {
    setLocalSelected(name);
    onSelectRobot?.(name);
  }

  const selected: BodySpec | null =
    bodies.find((b) => b.name === effectiveSelected) || bodies[0] || null;

  const compatibleWorlds = useMemo(() => {
    if (!registry || !selected) return [];
    const readyList = compatibleWorldsForRobot(registry, selected.name);
    const readyNames = new Set(readyList.map((w) => w.name));
    // Also surface worlds declaring support for this robot when blocked only by a missing policy.
    const declaredOnly = registry.worlds.filter(
      (w) =>
        !readyNames.has(w.name) &&
        Boolean(w.supports && Object.prototype.hasOwnProperty.call(w.supports, selected.name)),
    );
    return [...readyList, ...declaredOnly]
      .sort((a, b) => {
        if (a.kind === "real" && b.kind !== "real") return -1;
        if (b.kind === "real" && a.kind !== "real") return 1;
        return 0;
      })
      .map((world) => ({
        world,
        ready: readyNames.has(world.name),
      }));
  }, [registry, selected?.name]);

  const firstReadyWorld = compatibleWorlds.find((entry) => entry.ready)?.world;

  useEffect(() => {
    setHardwareDrawerOpen(false);
  }, [selected?.name]);

  if (!selected) {
    return (
      <div className="console-page">
        <div className="project-empty">
          <NavigationIcon name="robot" />
          <h2>{t("No robots registered")}</h2>
          <p>{t("Install a runtime component or check your NERV registry.")}</p>
        </div>
      </div>
    );
  }

  const realBus = selected.buses?.real;
  const realEnabled = Boolean(realBus?.enabled);
  const deploymentStatus = String(selected.actuators?.deployment_status || "");
  const deploymentReason = String(selected.actuators?.deployment_reason || "");
  const isLeRobotProvider = Boolean(realBus?.provider?.startsWith("lerobot"));
  const isRos2Provider = realBus?.provider === "ros2" || realBus?.kind === "ros2";

  return (
    <div className="showroom-layout">
      {/* Left Roster Selector */}
      <aside className="showroom-roster" aria-label={t("Robot roster")}>
        <div className="showroom-roster-header">
          <h1>{t("Robots")}</h1>
          <span className="text-xs text-neutral-400">
            {bodies.length} {t("registered")}
          </span>
        </div>
        <div className="showroom-roster-list">
          {bodies.map((b) => {
            const active = b.name === selected.name;
            const supportsReal = Boolean(b.buses?.real?.enabled);
            return (
              <button
                key={b.name}
                type="button"
                className={`showroom-roster-item ${active ? "showroom-roster-item-active" : ""}`}
                aria-current={active ? "true" : undefined}
                onClick={() => chooseRobot(b.name)}
              >
                <div className="showroom-roster-thumb">
                  {b.preview?.poster ? (
                    <img src={b.preview.poster} alt={b.label || b.name} />
                  ) : (
                    <NavigationIcon name="robot" />
                  )}
                </div>
                <div className="min-w-0 flex-1 text-left">
                  <strong className="block truncate text-sm">
                    {b.label?.split("(")[0].trim() || b.name}
                  </strong>
                  <p className="mt-0.5 line-clamp-1 text-xs text-neutral-400">
                    {localizedField(lang, b.tagline, b.tagline_zh) || b.family}
                  </p>
                  <div className="mt-1.5 flex flex-wrap gap-1">
                    {supportsReal ? (
                      <span className="state-pill state-pill-real">{t("Real World")}</span>
                    ) : (
                      <span className="state-pill state-pill-sim">{t("Sim only")}</span>
                    )}
                    {b.actuators?.deployment_status === "needs_validation" && (
                      <span className="state-pill state-pill-warn">{t("Validation")}</span>
                    )}
                  </div>
                </div>
              </button>
            );
          })}
        </div>
      </aside>

      {/* Center Interactive 3D Stage */}
      <section className="showroom-center">
        <header className="showroom-center-header">
          <div className="min-w-0">
            <div className="flex flex-wrap items-center gap-2">
              <h2>{selected.label || selected.name}</h2>
              <span className="state-pill state-pill-neutral">{selected.family}</span>
              {realEnabled ? (
                <span className="state-pill state-pill-real">{t("Real World + Sim")}</span>
              ) : (
                <span className="state-pill state-pill-sim">{t("Simulation only")}</span>
              )}
            </div>
            <p className="muted mt-1 text-sm">
              {localizedField(lang, selected.tagline, selected.tagline_zh)}
            </p>
          </div>
          <div className="flex flex-wrap gap-2">
            {realEnabled && (
              <button
                type="button"
                className="nerv-control action"
                onClick={() => setHardwareDrawerOpen((v) => !v)}
              >
                <NavigationIcon name="settings" className="h-4 w-4" />
                {hardwareDrawerOpen ? t("Hide hardware setup") : t("Configure Physical Hardware")}
              </button>
            )}
            <button
              type="button"
              className="nerv-control nerv-primary action"
              onClick={() =>
                onNewProject({
                  robot: selected.name,
                  world: firstReadyWorld?.name,
                })
              }
            >
              <NavigationIcon name="plus" className="h-4 w-4" />
              {t("New project")}
            </button>
          </div>
        </header>

        <RobotShowroomStage
          key={selected.name}
          robotName={selected.name}
          label={selected.label || selected.name}
          preview={selected.preview}
        />

        {/* Inline Physical Hardware Configuration Drawer */}
        {hardwareDrawerOpen && realEnabled && (
          <div className="showroom-hardware-drawer">
            {isLeRobotProvider ? (
              <RuntimeSetup
                registry={registry}
                onChanged={() => {
                  onChanged();
                }}
              />
            ) : isRos2Provider ? (
              <Ros2DeviceSetup key={selected.name} body={selected} onSaved={onChanged} />
            ) : (
              <div className="space-y-2 text-sm">
                <h3 className="font-semibold">{t("Physical hardware adapter")}</h3>
                <p className="muted">
                  {t("Provider")}: <code>{realBus?.provider || realBus?.kind}</code>
                </p>
              </div>
            )}
          </div>
        )}
      </section>

      {/* Right Showroom Inspector */}
      <aside className="showroom-inspector">
        <div className="space-y-5">
          {deploymentStatus === "needs_validation" && (
            <div role="status" className="state-banner state-banner-warn text-xs space-y-1">
              <strong className="block state-banner-title">
                {t("Deployment contract under validation")}
              </strong>
              <p className="opacity-90">
                {deploymentReason ||
                  t("Motion remains safely gated until full command envelope and stopping checks complete.")}
              </p>
            </div>
          )}

          {selected.policy_error && (
            <div role="status" className="state-banner state-banner-warn text-xs space-y-2">
              <strong className="block state-banner-title">
                {t("Motion policy required for locomotion")}
              </strong>
              <p className="opacity-90 break-words">{selected.policy_error}</p>
              <button
                type="button"
                className="nerv-control action action-sm"
                onClick={() => onNavigate("library/policies")}
              >
                {t("Open Policy Library")} →
              </button>
            </div>
          )}

          <section className="space-y-2">
            <h3 className="inspector-label">{t("Overview")}</h3>
            <p className="text-sm leading-relaxed text-neutral-300">
              {localizedField(lang, selected.description, selected.description_zh) ||
                selected.label}
            </p>
          </section>

          <section className="space-y-2">
            <h3 className="inspector-label">{t("Sensors & capabilities")}</h3>
            <div className="flex flex-wrap gap-1.5">
              {(selected.sensors || []).map((s) => (
                <span key={s.name} className="state-pill state-pill-neutral" title={s.description}>
                  {sensorBadgeLabel(s.name, t)}
                </span>
              ))}
              {(selected.actions || []).map((a) => (
                <span
                  key={a.name}
                  className="state-pill state-pill-sim font-mono"
                  title={a.description}
                >
                  {a.name}
                </span>
              ))}
            </div>
          </section>

          <section className="space-y-2.5">
            <div className="flex items-center justify-between">
              <h3 className="inspector-label">{t("Compatible maps")}</h3>
              <span className="text-xs text-neutral-400">{compatibleWorlds.length}</span>
            </div>

            {compatibleWorlds.length === 0 ? (
              <div className="rounded-xl border border-dashed border-neutral-800 p-4 text-xs text-neutral-400 space-y-2">
                <p>{t("No compatible worlds installed yet.")}</p>
                <button
                  type="button"
                  className="nerv-control action action-sm"
                  onClick={() => onNavigate("worlds")}
                >
                  {t("Browse worlds")}
                </button>
              </div>
            ) : (
              <div className="space-y-2.5">
                {compatibleWorlds.map(({ world: w, ready }) => {
                  const isReal = w.kind === "real";
                  return (
                    <article key={w.name} className="showroom-world-card">
                      <div className="showroom-world-thumb">
                        {w.cover ? (
                          <img
                            src={w.cover}
                            alt={localizedField(lang, w.label, w.label_zh)}
                          />
                        ) : (
                          <NavigationIcon name="world" />
                        )}
                      </div>
                      <div className="min-w-0 flex-1">
                        <div className="flex flex-wrap items-center gap-1.5">
                          <strong className="truncate text-sm">
                            {localizedField(lang, w.label, w.label_zh) || w.name}
                          </strong>
                          <span
                            className={`state-pill ${
                              isReal ? "state-pill-real" : "state-pill-sim"
                            }`}
                          >
                            {isReal ? t("Real World") : t("Sim")}
                          </span>
                          {!ready && (
                            <span className="state-pill state-pill-warn">
                              {t("Needs setup")}
                            </span>
                          )}
                        </div>
                        <p className="mt-0.5 line-clamp-2 text-xs text-neutral-400">
                          {localizedField(lang, w.description, w.description_zh)}
                        </p>
                        <div className="mt-2 flex flex-wrap gap-2">
                          {ready ? (
                            <button
                              type="button"
                              className="nerv-control nerv-primary action action-xs"
                              onClick={() =>
                                onNewProject({ robot: selected.name, world: w.name })
                              }
                            >
                              {t("New project")}
                            </button>
                          ) : (
                            <button
                              type="button"
                              className="nerv-control nerv-warning action action-xs"
                              onClick={() => onNavigate("library/policies")}
                            >
                              {t("Open Policy Library")}
                            </button>
                          )}
                          <button
                            type="button"
                            className="nerv-control action action-xs"
                            onClick={() => onNavigate(`worlds/${encodeURIComponent(w.name)}`)}
                          >
                            {t("View world")}
                          </button>
                        </div>
                      </div>
                    </article>
                  );
                })}
              </div>
            )}
          </section>
        </div>
      </aside>
    </div>
  );
}
