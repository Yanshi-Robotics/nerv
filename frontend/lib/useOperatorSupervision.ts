"use client";
import { useEffect, useRef, useState } from "react";
import {
  getPerception,
  getRobotTask,
  isActiveTask,
  POLL_NODES_MS,
  runtimeOperation,
  type NodeInfo,
  type SessionSummary,
} from "@/lib/api";
import { projectForSession, projectRequest, type Project } from "@/lib/projects";

/**
 * Root headless operator supervision heartbeat (fixes C9 page-reload drop and BUG-10 completed-task latch).
 * Polls backend control ownership and renews /operator/supervise whenever an armed active robot session
 * is owned by the operator and no non-fixed-policy external model task is running.
 */
export function useOperatorSupervision(
  sessions: SessionSummary[],
  nodes: NodeInfo[],
  projects: Project[],
) {
  const [manualSessions, setManualSessions] = useState<string[]>([]);
  const pendingRef = useRef<Set<string>>(new Set());

  useEffect(() => {
    const onManual = (event: Event) => {
      const { sessionId, manual } = (event as CustomEvent<{ sessionId: string; manual: boolean }>).detail;
      setManualSessions((old) =>
        manual ? [...new Set([...old, sessionId])] : old.filter((id) => id !== sessionId),
      );
    };
    window.addEventListener("nerv-manual-control", onManual);
    return () => window.removeEventListener("nerv-manual-control", onManual);
  }, []);

  const armedKey = sessions
    .filter((s) => s.body && s.status === "active" && s.armed)
    .map((s) => `${s.id}:${s.body}:${nodes.some((n) => n.key === `body:${s.body}` && n.online)}`)
    .sort()
    .join("|");

  const projectsKey = projects
    .map((p) => `${p.id}:${p.active_run?.session_id || ""}`)
    .sort()
    .join("|");

  useEffect(() => {
    const armed = sessions.filter((s) => s.body && s.status === "active" && s.armed);
    if (!armed.length) return;
    let gone = false;
    const ac = new AbortController();

    const renewOne = async (session: SessionSummary) => {
      if (gone || ac.signal.aborted || document.visibilityState !== "visible") return;
      if (pendingRef.current.has(session.id)) return;
      const node = nodes.find((n) => n.key === `body:${session.body}` && n.online);
      if (!node) return;
      pendingRef.current.add(session.id);
      try {
        const snapshot = await getRobotTask(session.id);
        if (gone || ac.signal.aborted) return;
        const activeTask = isActiveTask(snapshot.task);
        const modelTask = activeTask && snapshot.task?.scheme?.template !== "fixed_policy";
        if (modelTask) return;

        let operatorOwned =
          (activeTask && snapshot.task?.supervisor?.kind === "operator") ||
          (!activeTask && manualSessions.includes(session.id));

        if (!operatorOwned && !activeTask) {
          const project = projectForSession(projects, session.id);
          if (project) {
            try {
              const ctrl = await projectRequest(`projects/${encodeURIComponent(project.id)}/control`);
              const ownerKind =
                ctrl?.owner?.kind ??
                (ctrl?.accepting === false && !ctrl?.owner_id ? "operator" : "");
              if (ownerKind === "operator") operatorOwned = true;
            } catch {
              /* project control check failed; do not assume ownership */
            }
          }
        }

        if (!gone && !ac.signal.aborted && operatorOwned && document.visibilityState === "visible") {
          const obs = await getPerception(session.id, { images: false });
          if (!gone && !ac.signal.aborted && document.visibilityState === "visible") {
            window.dispatchEvent(
              new CustomEvent("nerv-perception", {
                detail: { sessionId: session.id, perception: obs },
              }),
            );
            await runtimeOperation(session.id, "operator/supervise", {
              frame_seq: obs.state.frame_seq,
            });
          }
        }
      } catch {
        /* ignore transient poll error */
      } finally {
        pendingRef.current.delete(session.id);
      }
    };

    const tick = () => {
      for (const session of armed) void renewOne(session);
    };

    const onVisible = () => {
      if (document.visibilityState === "visible") tick();
    };
    document.addEventListener("visibilitychange", onVisible);
    tick();
    const timer = setInterval(tick, POLL_NODES_MS);
    return () => {
      gone = true;
      ac.abort();
      document.removeEventListener("visibilitychange", onVisible);
      clearInterval(timer);
    };
  }, [armedKey, projectsKey, manualSessions.join(",")]);
}
