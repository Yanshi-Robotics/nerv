"use client";
import { useEffect, useState } from "react";
import {
  robotEventUrl,
  type RobotEvent,
  type RobotSnapshot,
  type RobotTask,
  type SessionSummary,
} from "@/lib/api";
import { useI18n } from "@/lib/i18n";

const RECENT_EVENTS = 8;
const HISTORY_LIMIT = 100;

/** Docked chronological robot activity timeline (0% camera stage occlusion). */
export default function RobotActivity({
  session,
}: {
  session: SessionSummary;
}) {
  const { t } = useI18n();
  const [task, setTask] = useState<RobotTask | null>(null);
  const [events, setEvents] = useState<RobotEvent[]>([]);
  const [connected, setConnected] = useState(false);
  const [updated, setUpdated] = useState<number>();
  const [showAll, setShowAll] = useState(false);

  useEffect(() => {
    setEvents([]);
    setTask(null);
    setConnected(false);
    setUpdated(undefined);
    let cursor = 0;
    const stream = new EventSource(robotEventUrl(session.id));
    stream.onmessage = (event) => {
      try {
        const data: RobotSnapshot = JSON.parse(event.data);
        if (data.cursor < cursor) return;
        cursor = data.cursor;
        setConnected(session.status === "active");
        const latest = data.events.filter((item) => item.instance_id === session.epoch).at(-1);
        if (latest) setUpdated(latest.time * 1000);
        if (!data.task || data.task.instance_id === session.epoch) setTask(data.task);
        setEvents((previous) => {
          const merged = new Map(previous.map((item) => [item.seq, item]));
          for (const item of data.events) {
            if (item.instance_id === session.epoch && (item.text || item.message)) {
              merged.set(item.seq, item);
            }
          }
          return [...merged.values()].sort((a, b) => a.seq - b.seq).slice(-HISTORY_LIMIT);
        });
      } catch {
        /* ignore malformed event frames */
      }
    };
    stream.onerror = () => setConnected(false);
    return () => stream.close();
  }, [session.id, session.epoch, session.status]);

  const ordered = [...events].reverse();
  const visible = showAll ? ordered : ordered.slice(0, RECENT_EVENTS);

  const sourceLabel = (src?: string) => {
    if (src === "external_agent") return t("External Agent");
    if (src === "operator") return t("Operator");
    if (src === "system2") return t("Decision layer");
    if (src === "system1") return t("Execution layer");
    return t("Host");
  };

  return (
    <section className="teleop-card space-y-2.5 text-xs" aria-label={t("Activity timeline")}>
      <div className="flex items-center justify-between gap-2">
        <div className="flex items-center gap-2 min-w-0">
          <span
            className={connected ? "live-dot-emerald" : "activity-dot-offline"}
            aria-hidden="true"
          />
          <strong className="text-xs truncate">{t("Activity Timeline")}</strong>
        </div>
        <span className="text-[10px] text-neutral-400 tabular-nums shrink-0">
          {updated
            ? new Date(updated).toLocaleTimeString()
            : t(connected ? "Live" : "Waiting…")}
        </span>
      </div>

      {task && (
        <div className="rounded-lg border border-neutral-800 bg-neutral-950/60 px-2.5 py-2 space-y-0.5">
          <div className="flex items-center justify-between gap-2">
            <span className="inspector-label">{t("Active task")}</span>
            <span className="state-pill state-pill-sim text-[10px]">{t(task.status)}</span>
          </div>
          {task.goal && (
            <p className="text-[11px] text-neutral-200 line-clamp-2" title={task.goal}>
              {task.goal}
            </p>
          )}
        </div>
      )}

      {visible.length === 0 ? (
        <p className="muted text-[11px]">{t("No robot events recorded in this run yet.")}</p>
      ) : (
        <ol className="activity-timeline-list">
          {visible.map((event) => {
            const isFault = event.ok === false || event.status === "failed";
            const text = t(event.text || event.message || "");
            return (
              <li
                key={event.seq}
                className={`activity-timeline-item nerv-activity-bubble ${
                  isFault ? "activity-timeline-fault" : ""
                }`}
              >
                <div className="flex items-center justify-between gap-2 text-[10px] text-neutral-400">
                  <span className="font-medium text-neutral-300">
                    {sourceLabel(event.source)}
                  </span>
                  <span className="tabular-nums">
                    {new Date(event.time * 1000).toLocaleTimeString()}
                  </span>
                </div>
                <p
                  className={`mt-1 text-[11px] leading-relaxed whitespace-pre-wrap break-words ${
                    isFault ? "error-text" : "text-neutral-200"
                  }`}
                >
                  {text}
                </p>
              </li>
            );
          })}
        </ol>
      )}

      {events.length > RECENT_EVENTS && (
        <button
          type="button"
          className="nerv-control action action-xs w-full"
          onClick={() => setShowAll((v) => !v)}
        >
          {showAll
            ? t("Show recent activity")
            : t("Show all activity ({count})", { count: events.length })}
        </button>
      )}
    </section>
  );
}
