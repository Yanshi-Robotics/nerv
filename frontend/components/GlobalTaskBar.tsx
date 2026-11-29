"use client";
import { useEffect, useState } from "react";
import {
  estopSession,
  getRobotTask,
  isActiveTask,
  POLL_NODES_MS,
  robotTaskOperation,
  userApi,
  type RobotTask,
  type SessionSummary,
} from "@/lib/api";
import { useI18n } from "@/lib/i18n";

/**
 * Visual emergency-stop / background-task bar.
 * Operator supervision heartbeat is owned unconditionally by root `useOperatorSupervision`.
 * Never duplicates E-STOP controls for the session currently focused in the active Workbench;
 * renders only for background/other active robots (or when the console is open) plus NERV_TRUST_ALL warning.
 */
export default function GlobalTaskBar({
  sessions,
  navigate,
  focusedSessionId,
}: {
  sessions: SessionSummary[];
  navigate: (r: string) => void;
  /** Session ID currently displayed inside the active Workbench (excluded to avoid duplicate E-STOP bars). */
  focusedSessionId?: string | null;
}) {
  const { t } = useI18n();
  const [trustAll, setTrustAll] = useState(false);

  useEffect(() => {
    userApi("config")
      .then((v) => setTrustAll(!!v.trust_all))
      .catch(() => {});
  }, []);

  const visibleSessions = sessions.filter(
    (s) => s.body && s.status === "active" && (!focusedSessionId || s.id !== focusedSessionId),
  );

  if (!trustAll && visibleSessions.length === 0) return null;

  return (
    <div className="global-task-bar-stack">
      {trustAll && (
        <div className="global-task-bar global-task-bar-warn">
          <span className="error-text">{t("NERV_TRUST_ALL is on — development only")}</span>
        </div>
      )}
      {visibleSessions.map((robot) => (
        <BackgroundRobotRow key={robot.id} robot={robot} navigate={navigate} />
      ))}
    </div>
  );
}

function BackgroundRobotRow({
  robot,
  navigate,
}: {
  robot: SessionSummary;
  navigate: (r: string) => void;
}) {
  const { t } = useI18n();
  const [task, setTask] = useState<RobotTask | null>(null);
  const [error, setError] = useState("");

  useEffect(() => {
    let gone = false;
    const poll = async () => {
      try {
        const result = await getRobotTask(robot.id);
        if (!gone) setTask(isActiveTask(result.task) ? result.task : null);
      } catch {
        if (!gone) setTask(null);
      }
    };
    poll();
    const timer = setInterval(poll, POLL_NODES_MS);
    return () => {
      gone = true;
      clearInterval(timer);
    };
  }, [robot.id]);

  async function stop(emergency = false) {
    try {
      const result = emergency
        ? await estopSession(robot.id)
        : await robotTaskOperation(robot.id, "cancel");
      setError(result.message || "");
    } catch (e) {
      setError((e as Error).message);
    }
  }

  return (
    <div className="global-task-bar" data-session-id={robot.id}>
      <span className="project-live-dot" aria-hidden="true" />
      <span className="min-w-0 flex-1 truncate">
        <strong>{robot.title || robot.robot_instance_id || robot.id}</strong>{" "}
        <span className={`state-pill ${robot.mode === "real" ? "state-pill-real" : "state-pill-sim"}`}>
          {robot.mode === "real" ? t("Real World") : t("Sim")}
        </span>{" "}
        <span className="muted">
          {task ? `${t(task.status)} ${task.goal || ""}` : t("Robot workspace")}
        </span>
      </span>
      <button
        className="nerv-control action"
        onClick={() => navigate(`session/${robot.id}`)}
      >
        {t("Return to task")}
      </button>
      <button
        className="nerv-control nerv-warning action"
        onClick={() => stop(false)}
      >
        {t("Stop task")}
      </button>
      <button
        className="nerv-control nerv-danger action"
        onClick={() => stop(true)}
      >
        {t("Emergency stop")}
      </button>
      {error && (
        <p className="w-full text-xs error-text" role="status">
          {error}
        </p>
      )}
    </div>
  );
}
