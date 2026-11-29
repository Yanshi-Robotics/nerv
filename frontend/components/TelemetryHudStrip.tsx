"use client";
import { useMemo, useState } from "react";
import { releaseSession, resetSessionWorld } from "@/lib/api";
import { useI18n } from "@/lib/i18n";
import {
  extractTelemetry,
  localizeError,
  type LidarSectorPoint,
  type LidarSeverity,
} from "@/lib/workbench";

function shortJointName(name: string): string {
  const parts = name.split(/[_\s-]+/).filter(Boolean);
  if (parts.length <= 1) return name.slice(0, 6);
  return parts
    .map((p) => p.slice(0, 3))
    .join("·")
    .slice(0, 9);
}

function severityColor(sev: LidarSeverity): string {
  if (sev === "brake") return "var(--state-danger)";
  if (sev === "caution") return "var(--state-warn)";
  if (sev === "safe") return "var(--state-live)";
  return "var(--color-neutral-600)";
}

function polarPoint(cx: number, cy: number, r: number, svgDeg: number): [number, number] {
  const rad = (svgDeg * Math.PI) / 180;
  return [cx + r * Math.cos(rad), cy + r * Math.sin(rad)];
}

/** 34x34px native SVG 12-sector polar LiDAR radar (0 deg = Front / 12 o'clock, CCW = Left). */
function LidarRadarSvg({ sectors }: { sectors: LidarSectorPoint[] }) {
  const cx = 17;
  const cy = 17;
  const innerR = 3.5;
  const maxR = 15.2;

  return (
    <svg
      width="34"
      height="34"
      viewBox="0 0 34 34"
      className="telemetry-lidar-svg"
      role="img"
      aria-label="LiDAR 12-sector radar"
    >
      <circle cx={cx} cy={cy} r={maxR} fill="none" stroke="var(--color-neutral-700)" strokeWidth="0.7" opacity="0.65" />
      <circle cx={cx} cy={cy} r={9.5} fill="none" stroke="var(--color-neutral-700)" strokeWidth="0.5" strokeDasharray="1.5 1.5" opacity="0.5" />
      {sectors.map((sec, idx) => {
        // ROS REP-103: 0 deg = forward (up = -90 deg SVG), +90 deg = left (180 deg SVG)
        const midSvg = -90 - sec.centerDeg;
        const halfSpan = 13.2;
        const a0 = midSvg - halfSpan;
        const a1 = midSvg + halfSpan;
        const frac = sec.minM === null ? 0.92 : Math.min(1, Math.max(0.14, sec.minM / 3.0));
        const r = innerR + frac * (maxR - innerR);
        const [x0, y0] = polarPoint(cx, cy, r, a0);
        const [x1, y1] = polarPoint(cx, cy, r, a1);
        const [ix0, iy0] = polarPoint(cx, cy, innerR, a0);
        const [ix1, iy1] = polarPoint(cx, cy, innerR, a1);
        const d = `M ${ix0.toFixed(2)} ${iy0.toFixed(2)} L ${x0.toFixed(2)} ${y0.toFixed(2)} A ${r.toFixed(2)} ${r.toFixed(2)} 0 0 1 ${x1.toFixed(2)} ${y1.toFixed(2)} L ${ix1.toFixed(2)} ${iy1.toFixed(2)} Z`;
        return (
          <path
            key={`${sec.centerDeg}-${idx}`}
            d={d}
            fill={severityColor(sec.severity)}
            fillOpacity={sec.severity === "unknown" ? 0.22 : sec.severity === "brake" ? 0.92 : 0.72}
          >
            <title>
              {sec.centerDeg}°: {sec.minM !== null ? `${sec.minM.toFixed(2)}m` : "—"}
            </title>
          </path>
        );
      })}
      {/* Robot center hub + forward nose tick */}
      <circle cx={cx} cy={cy} r={2.3} fill="var(--color-neutral-200)" />
      <line x1={cx} y1={cy - 2.3} x2={cx} y2={cy - 5.2} stroke="var(--color-neutral-100)" strokeWidth="1.2" strokeLinecap="round" />
    </svg>
  );
}

export default function TelemetryHudStrip({
  state,
  sessionId,
  canReset,
  onStateChanged,
}: {
  state: Record<string, unknown> | null | undefined;
  sessionId: string;
  canReset: boolean;
  onStateChanged?: () => void;
}) {
  const { t } = useI18n();
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [actionBusy, setActionBusy] = useState(false);
  const [actionMsg, setActionMsg] = useState("");

  const telemetry = useMemo(() => extractTelemetry(state), [state]);
  const stateKeys = state ? Object.keys(state) : [];

  async function handleReleaseHold() {
    if (actionBusy) return;
    setActionBusy(true);
    setActionMsg("");
    try {
      const res = await releaseSession(sessionId);
      setActionMsg(res.message ? t(res.message) : t("Hold released"));
      onStateChanged?.();
    } catch (e) {
      setActionMsg(localizeError(e, t));
    } finally {
      setActionBusy(false);
    }
  }

  async function handleResetScene() {
    if (actionBusy) return;
    setActionBusy(true);
    setActionMsg("");
    try {
      const res = await resetSessionWorld(sessionId);
      setActionMsg(res.message ? t(res.message) : t("Scene reset"));
      onStateChanged?.();
    } catch (e) {
      setActionMsg(localizeError(e, t));
    } finally {
      setActionBusy(false);
    }
  }

  const isAlert = telemetry.held || telemetry.fallen;

  return (
    <div className="telemetry-hud-container">
      {drawerOpen && (
        <div
          className="telemetry-json-drawer"
          role="region"
          aria-label={t("Raw perception state")}
        >
          <div className="telemetry-json-header">
            <span className="font-mono text-[11px] font-medium">
              {t("Perception state")} · {stateKeys.length} {t("keys")}
            </span>
            <button
              type="button"
              className="nerv-control action action-xs"
              onClick={() => setDrawerOpen(false)}
            >
              {t("Close")}
            </button>
          </div>
          <pre className="telemetry-json-pre">
            {JSON.stringify(state ?? {}, null, 2)}
          </pre>
        </div>
      )}

      <div
        className={`telemetry-hud-strip ${isAlert ? "telemetry-hud-alert" : ""}`}
        role="status"
        aria-label={t("Live telemetry")}
      >
        <div className="telemetry-hud-items">
          {/* Safety Hold / Fallen High-Contrast Danger Bar */}
          {isAlert && (
            <div className="telemetry-alert-group">
              <span className="telemetry-alert-label">
                {telemetry.fallen ? t("ROBOT FALLEN") : t("SAFETY HOLD ACTIVE")}
              </span>
              {telemetry.held && (
                <button
                  type="button"
                  className="nerv-control action action-xs telemetry-alert-btn"
                  disabled={actionBusy}
                  onClick={handleReleaseHold}
                >
                  {t("Release Hold")}
                </button>
              )}
              {canReset && (
                <button
                  type="button"
                  className="nerv-control action action-xs telemetry-alert-btn"
                  disabled={actionBusy}
                  onClick={handleResetScene}
                >
                  ↺ {t("Reset Scene")}
                </button>
              )}
            </div>
          )}

          {/* LiDAR 12-Sector Radar + Front / Min */}
          {telemetry.lidar && (
            <div
              className={`telemetry-chip ${telemetry.lidar.brakeAlert ? "telemetry-chip-danger" : ""}`}
              title={t("12-sector planar LiDAR clearance")}
            >
              {telemetry.lidar.sectors.length > 0 && (
                <LidarRadarSvg sectors={telemetry.lidar.sectors} />
              )}
              <span className="tabular-nums">
                {t("Front")}{" "}
                <strong>
                  {telemetry.lidar.frontM !== null ? `${telemetry.lidar.frontM.toFixed(2)}m` : "—"}
                </strong>
                {" · "}
                {t("Min")}{" "}
                <strong
                  className={
                    telemetry.lidar.brakeAlert
                      ? "error-text"
                      : telemetry.lidar.minM !== null && telemetry.lidar.minM <= 1.0
                        ? "state-text-warn"
                        : "state-text-live"
                  }
                >
                  {telemetry.lidar.minM !== null ? `${telemetry.lidar.minM.toFixed(2)}m` : "—"}
                </strong>
              </span>
            </div>
          )}

          {/* Odometry */}
          {telemetry.odometry && (
            <div className="telemetry-chip tabular-nums" title={t("Onboard odometry velocity")}>
              <span className="telemetry-chip-key">ODOM</span>
              <span>
                vx <strong>{(telemetry.odometry.vx ?? 0).toFixed(2)}</strong>
                {telemetry.odometry.vy !== null && (
                  <>
                    {" / vy "}
                    <strong>{telemetry.odometry.vy.toFixed(2)}</strong>
                  </>
                )}
                {telemetry.odometry.vz !== null && (
                  <>
                    {" / vz "}
                    <strong>{telemetry.odometry.vz.toFixed(2)}</strong>
                  </>
                )}{" "}
                m/s
                {telemetry.odometry.wz !== null && (
                  <>
                    {" · ω "}
                    <strong>{telemetry.odometry.wz.toFixed(2)}</strong> rad/s
                  </>
                )}
              </span>
            </div>
          )}

          {/* Humanoid / Legged Clearance & Heading */}
          {telemetry.clearance && (
            <div className="telemetry-chip tabular-nums" title={t("Clearance and heading")}>
              {telemetry.clearance.frontConeM !== null && (
                <span>
                  {t("Front")} <strong>{telemetry.clearance.frontConeM.toFixed(2)}m</strong>
                </span>
              )}
              {telemetry.clearance.minClearanceM !== null && (
                <span>
                  {" · "}
                  {t("Min")} <strong>{telemetry.clearance.minClearanceM.toFixed(2)}m</strong>
                </span>
              )}
              {telemetry.clearance.headingDeg !== null && (
                <span>
                  {" · "}
                  {t("Heading")} <strong>{telemetry.clearance.headingDeg.toFixed(0)}°</strong>
                </span>
              )}
            </div>
          )}

          {/* Downward Rangefinder */}
          {telemetry.rangeDownM !== null && (
            <div className="telemetry-chip tabular-nums">
              <span className="telemetry-chip-key">AGL</span>
              <strong>{telemetry.rangeDownM.toFixed(2)}m</strong>
            </div>
          )}

          {/* Joints (`joints_deg` or ROS 2 `joint_states.positions_rad` converted to deg) */}
          {telemetry.joints.length > 0 && (
            <div
              className="telemetry-chip tabular-nums"
              title={telemetry.joints.map((j) => `${j.name}: ${j.deg.toFixed(1)}°`).join(" · ")}
            >
              <span className="telemetry-chip-key">{t("Joints")}</span>
              <span className="telemetry-joints-inline">
                {telemetry.joints.slice(0, 6).map((j) => (
                  <span key={j.name} className="telemetry-joint-item">
                    <span className="muted-inline">{shortJointName(j.name)}</span>{" "}
                    <strong>{j.deg.toFixed(0)}°</strong>
                  </span>
                ))}
                {telemetry.joints.length > 6 && (
                  <span className="muted-inline">+{telemetry.joints.length - 6}</span>
                )}
              </span>
            </div>
          )}

          {/* Gripper Bar */}
          {telemetry.gripperPercent !== null && (
            <div className="telemetry-chip tabular-nums" title={t("Gripper opening")}>
              <span className="telemetry-chip-key">{t("Gripper")}</span>
              <div className="telemetry-gripper-track" aria-hidden="true">
                <div
                  className="telemetry-gripper-fill"
                  style={{ width: `${Math.min(100, Math.max(0, telemetry.gripperPercent))}%` }}
                />
              </div>
              <strong>{Math.round(telemetry.gripperPercent)}%</strong>
            </div>
          )}

          {/* IMU Active / Tilt */}
          {telemetry.imu && (
            <div className="telemetry-chip tabular-nums" title={t("Onboard IMU")}>
              <span className="live-dot-emerald" aria-hidden="true" />
              <span className="telemetry-chip-key">IMU</span>
              {telemetry.imu.tiltDeg !== null && (
                <span>
                  {t("Tilt")} <strong>{telemetry.imu.tiltDeg.toFixed(1)}°</strong>
                </span>
              )}
            </div>
          )}

          {!telemetry.hasData && !isAlert && (
            <span className="text-[11px] text-neutral-400">
              {t("Waiting for telemetry…")}
            </span>
          )}

          {actionMsg && (
            <span className="text-[11px] text-neutral-300 truncate max-w-[200px]" title={actionMsg}>
              {actionMsg}
            </span>
          )}
        </div>

        <button
          type="button"
          className={`nerv-control telemetry-json-toggle ${drawerOpen ? "nerv-selected" : ""}`}
          aria-expanded={drawerOpen}
          onClick={() => setDrawerOpen((v) => !v)}
          title={t("Inspect raw observation JSON")}
        >
          <code>{"{ }"}</code> {t("State")}
        </button>
      </div>
    </div>
  );
}
