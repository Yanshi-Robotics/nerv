"use client";
import { useEffect, useState } from "react";
import { probeSetupDevice, setupDevice, type BodySpec } from "@/lib/api";
import { getRobotDevice, updateRobotDevice } from "@/lib/projects";
import { useI18n } from "@/lib/i18n";

type TopicCheck = { topic: string; present: boolean; types: string[] };
type ProbeResult = {
  ok: boolean;
  read_only: boolean;
  rclpy_available: boolean;
  ros_domain_id: number;
  topics: { name: string; types: string[] }[];
  checks: Record<string, TopicCheck>;
  missing: string[];
  diagnostics: string[];
};

export default function Ros2DeviceSetup({
  body,
  onSaved,
}: {
  body: BodySpec;
  onSaved?: () => void;
}) {
  const { t } = useI18n();
  const realBus = body.buses.real;
  const provider = realBus?.provider || "ros2";
  const defaults = (realBus?.settings || {}) as Record<string, unknown>;

  const [domainId, setDomainId] = useState("0");
  const [topicPrefix, setTopicPrefix] = useState(String(defaults.topic_prefix || ""));
  const [cmdVelTopic, setCmdVelTopic] = useState(
    String(defaults.cmd_vel_topic || "/base_controller/cmd_vel"),
  );
  const [odomTopic, setOdomTopic] = useState(
    String(defaults.odom_topic || "/base_controller/odom"),
  );
  const [scanTopic, setScanTopic] = useState(String(defaults.scan_topic || "/scan"));
  const [imuTopic, setImuTopic] = useState(String(defaults.imu_topic || "/imu/data"));
  const [jointStatesTopic, setJointStatesTopic] = useState(
    String(defaults.joint_states_topic || "/joint_states"),
  );

  const [configured, setConfigured] = useState(false);
  const [probing, setProbing] = useState(false);
  const [saving, setSaving] = useState(false);
  const [probe, setProbe] = useState<ProbeResult | null>(null);
  const [accepted, setAccepted] = useState(false);
  const [acceptanceRecorded, setAcceptanceRecorded] = useState(Boolean(realBus?.verified));
  const [statusMsg, setStatusMsg] = useState("");
  const [error, setError] = useState("");

  useEffect(() => {
    let alive = true;
    const busDefaults = (body.buses.real?.settings || {}) as Record<string, unknown>;
    setDomainId("0");
    setTopicPrefix(String(busDefaults.topic_prefix || ""));
    setCmdVelTopic(String(busDefaults.cmd_vel_topic || "/base_controller/cmd_vel"));
    setOdomTopic(String(busDefaults.odom_topic || "/base_controller/odom"));
    setScanTopic(String(busDefaults.scan_topic || "/scan"));
    setImuTopic(String(busDefaults.imu_topic || "/imu/data"));
    setJointStatesTopic(String(busDefaults.joint_states_topic || "/joint_states"));
    setConfigured(false);
    setProbe(null);
    setAccepted(false);
    setStatusMsg("");
    setError("");
    setAcceptanceRecorded(Boolean(body.buses.real?.verified));
    getRobotDevice(body.name)
      .then((rec) => {
        if (!alive) return;
        setConfigured(rec.configured);
        const d = rec.device || {};
        if (d.ros_domain_id !== undefined) setDomainId(String(d.ros_domain_id));
        if (typeof d.topic_prefix === "string") setTopicPrefix(d.topic_prefix);
        if (typeof d.cmd_vel_topic === "string") setCmdVelTopic(d.cmd_vel_topic);
        if (typeof d.odom_topic === "string") setOdomTopic(d.odom_topic);
        if (typeof d.scan_topic === "string") setScanTopic(d.scan_topic);
        if (typeof d.imu_topic === "string") setImuTopic(d.imu_topic);
        if (typeof d.joint_states_topic === "string") setJointStatesTopic(d.joint_states_topic);
      })
      .catch(() => {});
    return () => {
      alive = false;
    };
  }, [body.name]);

  async function runTopicProbe() {
    setProbing(true);
    setError("");
    setStatusMsg("");
    try {
      const result = await probeSetupDevice<ProbeResult>(
        "probe_topics",
        {
          robot: body.name,
          ros_domain_id: Number(domainId),
          topic_prefix: topicPrefix.trim(),
          cmd_vel_topic: cmdVelTopic.trim(),
          odom_topic: odomTopic.trim(),
          scan_topic: scanTopic.trim(),
          imu_topic: imuTopic.trim(),
          joint_states_topic: jointStatesTopic.trim(),
        },
        provider,
      );
      setProbe(result);
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setProbing(false);
    }
  }

  async function saveConfig() {
    setSaving(true);
    setError("");
    setStatusMsg("");
    try {
      const parsedDomain = Number(domainId);
      if (!Number.isInteger(parsedDomain) || parsedDomain < 0 || parsedDomain > 232) {
        throw new Error(t("ROS_DOMAIN_ID must be an integer between 0 and 232."));
      }
      await updateRobotDevice(body.name, {
        provider,
        ros_domain_id: parsedDomain,
        topic_prefix: topicPrefix.trim(),
        cmd_vel_topic: cmdVelTopic.trim(),
        odom_topic: odomTopic.trim(),
        scan_topic: scanTopic.trim(),
        imu_topic: imuTopic.trim(),
        joint_states_topic: jointStatesTopic.trim(),
      });
      setConfigured(true);
      setStatusMsg(t("ROS 2 hardware configuration saved."));
      onSaved?.();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setSaving(false);
    }
  }

  async function recordAcceptance() {
    setSaving(true);
    setError("");
    setStatusMsg("");
    try {
      await setupDevice("acceptance", { accepted: true, robot: body.name }, provider);
      setAcceptanceRecorded(true);
      setStatusMsg(t("Supervised acceptance recorded for this host session."));
      onSaved?.();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setSaving(false);
    }
  }

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h3 className="text-base font-semibold">{t("ROS 2 Physical Hardware Setup")}</h3>
          <p className="muted text-xs">
            {t("Configure ROS_DOMAIN_ID and topic mapping for Real World deployment. Testing topics is strictly read-only and never sends motion commands.")}
          </p>
        </div>
        <span className={`state-pill ${configured ? "state-pill-live" : "state-pill-neutral"}`}>
          {configured ? t("Saved") : t("Using defaults")}
        </span>
      </div>

      <div className="grid gap-3 sm:grid-cols-2">
        <label className="form-label">
          ROS_DOMAIN_ID (0–232)
          <input
            type="number"
            min={0}
            max={232}
            className="nerv-input"
            value={domainId}
            onChange={(e) => setDomainId(e.target.value)}
          />
        </label>
        <label className="form-label">
          {t("Topic prefix")}
          <input
            className="nerv-input"
            value={topicPrefix}
            placeholder="/robot1"
            onChange={(e) => setTopicPrefix(e.target.value)}
          />
        </label>
        <label className="form-label">
          {t("Velocity command topic")} (cmd_vel)
          <input
            className="nerv-input font-mono text-xs"
            value={cmdVelTopic}
            onChange={(e) => setCmdVelTopic(e.target.value)}
          />
        </label>
        <label className="form-label">
          {t("Odometry topic")} (odom)
          <input
            className="nerv-input font-mono text-xs"
            value={odomTopic}
            onChange={(e) => setOdomTopic(e.target.value)}
          />
        </label>
        <label className="form-label">
          {t("LiDAR scan topic")} (scan)
          <input
            className="nerv-input font-mono text-xs"
            value={scanTopic}
            onChange={(e) => setScanTopic(e.target.value)}
          />
        </label>
        <label className="form-label">
          {t("IMU topic")}
          <input
            className="nerv-input font-mono text-xs"
            value={imuTopic}
            onChange={(e) => setImuTopic(e.target.value)}
          />
        </label>
        <label className="form-label sm:col-span-2">
          {t("Joint states topic")}
          <input
            className="nerv-input font-mono text-xs"
            value={jointStatesTopic}
            onChange={(e) => setJointStatesTopic(e.target.value)}
          />
        </label>
      </div>

      <div className="flex flex-wrap gap-2">
        <button
          type="button"
          className="nerv-control action"
          disabled={probing || saving}
          onClick={runTopicProbe}
        >
          {probing ? t("Probing ROS 2 graph…") : t("Test ROS 2 Topics")}
        </button>
        <button
          type="button"
          className="nerv-control nerv-primary action"
          disabled={probing || saving}
          onClick={saveConfig}
        >
          {saving ? t("Saving…") : t("Save hardware config")}
        </button>
      </div>

      {probe && (
        <div className="rounded-xl border border-neutral-800 bg-neutral-950/60 p-4 space-y-3 text-xs">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <strong>
              {t("ROS 2 Topic Probe")} · DOMAIN {probe.ros_domain_id}
            </strong>
            <span
              className={`state-pill ${
                probe.ok && probe.missing.length === 0 ? "state-pill-live" : "state-pill-warn"
              }`}
            >
              {probe.rclpy_available
                ? `${probe.topics.length} ${t("topics discovered")}`
                : t("rclpy unavailable")}
            </span>
          </div>
          <div className="space-y-1.5">
            {Object.entries(probe.checks || {}).map(([key, check]) => (
              <div
                key={key}
                className="flex items-center justify-between gap-2 border-b border-neutral-800/60 pb-1 last:border-0"
              >
                <span className="font-mono">{check.topic}</span>
                <span className={`state-pill ${check.present ? "state-pill-live" : "state-pill-warn"}`}>
                  {check.present ? t("Present") : t("Missing")}
                </span>
              </div>
            ))}
          </div>
          {probe.diagnostics.map((line, i) => (
            <p key={i} className="text-neutral-400">
              {line}
            </p>
          ))}
        </div>
      )}

      {!realBus?.verified && (
        <div className="state-banner state-banner-warn space-y-3">
          <p className="text-xs leading-relaxed">
            {t(
              "This physical hardware driver is marked unverified. Before connecting motors in Real World, explicitly acknowledge local supervised operation.",
            )}
          </p>
          {acceptanceRecorded ? (
            <span className="state-pill state-pill-live">{t("Supervised acceptance active")}</span>
          ) : (
            <div className="space-y-2">
              <label className="flex items-start gap-2 text-xs cursor-pointer">
                <input
                  type="checkbox"
                  checked={accepted}
                  onChange={(e) => setAccepted(e.target.checked)}
                />
                <span>
                  {t(
                    "I am physically supervising this robot, have an accessible power cut-off, and accept unverified Real World execution.",
                  )}
                </span>
              </label>
              <button
                type="button"
                className="nerv-control nerv-warning action action-sm"
                disabled={!accepted || saving}
                onClick={recordAcceptance}
              >
                {t("Confirm supervised acceptance")}
              </button>
            </div>
          )}
        </div>
      )}

      {statusMsg && (
        <p role="status" className="text-xs state-text-live">
          {statusMsg}
        </p>
      )}
      {error && (
        <p role="alert" className="error-text text-xs">
          {error}
        </p>
      )}
    </div>
  );
}
