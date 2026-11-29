"use client";
import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type PointerEvent as ReactPointerEvent,
} from "react";
import {
  armSession,
  getPerception,
  getSessionTools,
  releaseSession,
  robotTaskOperation,
  streamTeleop,
  type ChatEvent,
  type JsonSchema,
  type NodeInfo,
  type SessionSummary,
  type ToolSheetEntry,
} from "@/lib/api";
import type { AgentConnection, ControlState } from "@/lib/projects";
import {
  computeDriveArgs,
  detectControllers,
  extractMeasuredArmState,
  isTextEditableTarget,
  localizeError,
  resolveControlMode,
  type ControlMode,
  type DriveDirection,
  type DriveVelocitySpec,
  type JointRackSpec,
  type StrideSpec,
} from "@/lib/workbench";
import { useI18n } from "@/lib/i18n";
import { NodeTrust } from "./NodeTrust";
import SpeechTask from "./SpeechTask";
import NavigationIcon from "./NavigationIcon";

type Line = { kind: "ok" | "bad" | "info" | "progress"; text: string };
type Group = { key: string; label: string; tools: ToolSheetEntry[] };

function isEditableElement(target: EventTarget | null, key = ""): boolean {
  if (!(target instanceof HTMLElement)) return false;
  return isTextEditableTarget(
    {
      tagName: target.tagName,
      type: target instanceof HTMLInputElement ? target.type : undefined,
      isContentEditable: target.isContentEditable,
    },
    key,
  );
}

const KEY_TO_DIR: Record<string, DriveDirection> = {
  w: "forward",
  arrowup: "forward",
  s: "backward",
  arrowdown: "backward",
  a: "left",
  arrowleft: "left",
  d: "right",
  arrowright: "right",
  q: "turn_left",
  e: "turn_right",
};

export default function TeleopPanel({
  inactive = false,
  session,
  projectMode,
  bodyNode,
  control,
  pairedAgents,
  percState,
  modeBusy,
  onChangeControlMode,
  onOpenAgentTab,
  onChanged,
}: {
  inactive?: boolean;
  session: SessionSummary;
  projectMode: "sim" | "real";
  bodyNode: NodeInfo | null;
  control: ControlState | null;
  pairedAgents: AgentConnection[];
  percState?: Record<string, unknown> | null;
  modeBusy?: boolean;
  onChangeControlMode: (mode: ControlMode) => Promise<void>;
  onOpenAgentTab: () => void;
  onChanged: () => void;
}) {
  const { t } = useI18n();
  const sessionId = session.id;
  const bodyTrust = bodyNode?.online ? bodyNode.trust?.state ?? "unknown" : "offline";
  const needsTrust = bodyNode?.online && (bodyTrust === "unknown" || bodyTrust === "changed");

  const controlMode = resolveControlMode(session.armed, control);
  const manualArmed = controlMode === "manual";
  const controllingAgent = pairedAgents.find((a) => a.id === control?.owner_id) ?? pairedAgents[0] ?? null;

  const [tools, setTools] = useState<ToolSheetEntry[] | null>(null);
  const [err, setErr] = useState("");
  const [running, setRunning] = useState<string | null>(null);
  const [lines, setLines] = useState<Record<string, Line[]>>({});
  const [trustModalOpen, setTrustModalOpen] = useState(false);
  const [recoveringHold, setRecoveringHold] = useState(false);
  const [holdNotice, setHoldNotice] = useState("");

  const isHeld = percState?.held === true;
  const isFallen = percState?.fallen === true;
  const holdReason = typeof percState?.hold_reason === "string" ? percState.hold_reason : "";

  async function handleReleaseAndResume() {
    if (recoveringHold || isFallen) return;
    if (
      projectMode === "real" &&
      !manualArmed &&
      !window.confirm(
        t("Arming permits real hardware motion. Confirm the work area is ready."),
      )
    ) {
      return;
    }
    setRecoveringHold(true);
    setHoldNotice("");
    setErr("");
    try {
      const res = await releaseSession(sessionId);
      if (!res.ok) {
        setHoldNotice(res.message ? t(res.message) : t("Could not release safety hold"));
        onChanged();
        return;
      }
      window.dispatchEvent(
        new CustomEvent("nerv-manual-control", {
          detail: { sessionId, manual: true },
        }),
      );
      await armSession(sessionId, true);
      setLines({});
      onChanged();
    } catch (e) {
      setHoldNotice(localizeError(e, t));
    } finally {
      setRecoveringHold(false);
    }
  }

  // Fix C5: Include `bodyTrust` in dependencies so tools populate the instant trust is approved!
  useEffect(() => {
    let gone = false;
    setTools(null);
    setErr("");
    setLines({});
    getSessionTools(sessionId)
      .then((ts) => {
        if (!gone) setTools(ts);
      })
      .catch((e) => {
        if (!gone) setErr(localizeError(e, t));
      });
    return () => {
      gone = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sessionId, bodyTrust]);

  // Close trust modal automatically once trusted
  useEffect(() => {
    if (bodyTrust === "trusted" && trustModalOpen) {
      setTrustModalOpen(false);
    }
  }, [bodyTrust, trustModalOpen]);

  const byName = useCallback(
    (name: string) => tools?.find((item) => item.name === name) ?? null,
    [tools],
  );

  const detected = useMemo(() => detectControllers(tools), [tools]);

  const groups = useMemo<Group[]>(() => {
    const ts = tools ?? [];
    const body = (kind: string) => ts.filter((x) => x.origin === "body" && x.kind === kind);
    return [
      { key: "skills", label: t("Body · skills"), tools: body("skill") },
      { key: "primitives", label: t("Body · primitives"), tools: body("primitive") },
      { key: "read", label: t("Body · read"), tools: body("read") },
      { key: "tools", label: t("Agent tools"), tools: ts.filter((x) => x.origin === "tool") },
    ].filter((g) => g.tools.length > 0);
  }, [tools, t]);

  const jointKeys = useMemo(
    () => extractMeasuredArmState(percState, detected.jointRack?.schemaJointNames ?? []).jointNames,
    [percState, detected.jointRack?.schemaJointNames],
  );

  const runTool = useCallback(
    async (name: string, rawArgs: Record<string, unknown>) => {
      if (running) return;
      setRunning(name);
      const push = (line: Line) => setLines((cur) => ({ ...cur, [name]: [line] }));
      push({ kind: "progress", text: `⏳ ${t("running…")}` });
      try {
        let args = rawArgs;
        const fields = byName(name)?.parameters?.properties ?? {};
        const observationFields = Object.entries(fields).filter(
          ([, field]) => field["x-observation-field"],
        );
        if (observationFields.length) {
          const observation = await getPerception(sessionId);
          args = { ...args };
          for (const [key, field] of observationFields) {
            args[key] = observation.state[field["x-observation-field"]!];
          }
        }
        await streamTeleop(sessionId, name, args, (e: ChatEvent) => {
          if (e.type === "gate") {
            if (!e.allowed) {
              push({
                kind: "bad",
                text: `⛔ ${t("gate refused {name}", { name: e.name })}: ${t(e.reason)}`,
              });
            }
          } else if (e.type === "progress") {
            push({ kind: "progress", text: `⏳ ${e.message || t("running…")}` });
          } else if (e.type === "tool_result") {
            push({
              kind: e.ok ? "ok" : "bad",
              text: `${e.ok ? "✓" : "✗"} ${t(e.message)}`,
            });
          }
        });
      } catch (e) {
        push({ kind: "bad", text: localizeError(e, t) });
      } finally {
        setRunning(null);
        onChanged();
      }
    },
    [running, sessionId, byName, t, onChanged],
  );

  const hasPrimaryController = Boolean(
    detected.driveVelocity ||
      detected.stride ||
      detected.jointRack ||
      detected.speechSkills.length > 0,
  );

  return (
    <div className="space-y-4 text-xs">
      {/* 3-State Control Mode Pill pinned at top (backed strictly by backend armed + control lease) */}
      <section className="control-mode-card" aria-label={t("Control mode")}>
        <div className="flex items-center justify-between gap-2">
          <span className="inspector-label">{t("Control mode")}</span>
          {projectMode === "real" && (
            <span className="state-pill state-pill-real text-[10px]">{t("Real World")}</span>
          )}
        </div>
        <div className="control-mode-segmented" role="radiogroup" aria-label={t("Control mode")}>
          {(
            [
              ["observe", t("Observe")],
              ["manual", t("Manual")],
              ["agent", t("Agent")],
            ] as const
          ).map(([id, label]) => {
            const active = controlMode === id;
            const disabled = Boolean(modeBusy) || (id === "agent" && pairedAgents.length === 0 && !active);
            return (
              <button
                key={id}
                type="button"
                role="radio"
                aria-checked={active}
                disabled={disabled}
                title={
                  id === "agent" && pairedAgents.length === 0 && !active
                    ? t("Pair an agent with project control permission in the Agent tab first")
                    : undefined
                }
                className={`control-mode-btn ${active ? `control-mode-btn-${id}` : ""}`}
                onClick={() => {
                  if (id === "agent" && pairedAgents.length === 0) {
                    onOpenAgentTab();
                    return;
                  }
                  if (!active) void onChangeControlMode(id);
                }}
              >
                {label}
              </button>
            );
          })}
        </div>
        <p className="text-[11px] leading-relaxed text-neutral-400">
          {controlMode === "observe" &&
            t("Safe read-only observation — motors are disarmed.")}
          {controlMode === "manual" &&
            t("Manual teleop armed — operator supervises live motion.")}
          {controlMode === "agent" &&
            t("External agent \"{name}\" has active control.", {
              name: controllingAgent?.name || control?.owner_id || t("Agent"),
            })}
        </p>
        {pairedAgents.length === 0 && (
          <button
            type="button"
            className="nerv-control text-[11px] underline"
            onClick={onOpenAgentTab}
          >
            + {t("Connect an external agent in the Agent tab")}
          </button>
        )}
      </section>

      {/* Inline Trust Gate (shown ONLY when bodyTrust is unknown or changed; opens unabridged NodeTrust modal) */}
      {needsTrust && bodyNode && (
        <div className="state-banner state-banner-warn space-y-2.5" role="alert">
          <div className="font-semibold state-banner-title">
            {bodyTrust === "changed"
              ? t("Robot capabilities changed — re-approval required")
              : t("Approve robot capabilities to enable controls")}
          </div>
          <p className="text-[11px] leading-relaxed">
            {t(
              "Review the full unabridged capability manifest and guidance before NERV exposes robot actions.",
            )}
          </p>
          <button
            type="button"
            className="nerv-control nerv-warning action action-sm w-full"
            onClick={() => setTrustModalOpen(true)}
          >
            {t("Review & Approve Capabilities")}
          </button>
        </div>
      )}

      {bodyTrust === "offline" && (
        <div className="state-banner state-banner-danger text-[11px]">
          {t("The robot node is offline. Reconnect or restart this run to restore controls.")}
        </div>
      )}

      {/* Inline Safety Hold Recovery Banner (1-click release + manual arm when held) */}
      {isHeld && bodyTrust !== "offline" && (
        <div className="state-banner state-banner-danger space-y-2 text-[11px]" role="alert">
          <div className="flex items-center justify-between gap-2">
            <strong className="state-banner-title">
              {isFallen ? t("ROBOT FALLEN") : t("SAFETY HOLD ACTIVE")}
            </strong>
            {holdReason && <span className="font-mono text-[10px] opacity-80">{holdReason}</span>}
          </div>
          <p className="leading-relaxed">
            {isFallen
              ? t("The robot fell. Reset the simulation scene before resuming motion.")
              : t("Motion is paused under safety hold. Release the hold to resume manual control.")}
          </p>
          {holdNotice && <p className="error-text">{holdNotice}</p>}
          {!isFallen && (
            <button
              type="button"
              className="nerv-control nerv-primary action action-sm w-full"
              disabled={recoveringHold || Boolean(modeBusy)}
              onClick={() => void handleReleaseAndResume()}
            >
              {recoveringHold
                ? t("Releasing hold…")
                : t("Release Hold & Resume Manual Control")}
            </button>
          )}
        </div>
      )}

      {err && (
        <p role="alert" className="error-text text-xs">
          {err}
        </p>
      )}

      {tools === null && !err && (
        <p className="muted text-xs">{t("Loading robot controls…")}</p>
      )}

      {/* 1. Omnidirectional / Differential Drive Pad (Schema-detected via `drive_velocity`) */}
      {detected.driveVelocity && (
        <OmnidirectionalDrivePad
          key={sessionId}
          inactive={inactive}
          spec={detected.driveVelocity}
          sessionId={sessionId}
          manualArmed={manualArmed}
        />
      )}

      {/* 2. Stride Pad (Schema-detected via `move_forward` + `turn_left` + `turn_right`) */}
      {detected.stride && (
        <StridePad
          key={sessionId}
          spec={detected.stride}
          manualArmed={manualArmed}
          running={running}
          lines={lines}
          onRun={runTool}
        />
      )}

      {/* 3. Joint & Gripper Rack (Schema-detected via `move_joints` / `set_gripper`) */}
      {detected.jointRack && (
        <JointGripperRack
          key={sessionId}
          spec={detected.jointRack}
          percState={percState}
          manualArmed={manualArmed}
          running={running}
          lines={lines}
          onRun={runTool}
        />
      )}

      {/* 4. Skills with `x-speech-aliases` (compact hold-to-speak bar directly visible) */}
      {detected.speechSkills.map((tool) => (
        <div key={tool.name} className="teleop-card space-y-2">
          <div className="flex items-center justify-between gap-2">
            <span className="font-mono text-xs font-semibold">{tool.name}</span>
            <span className="state-pill state-pill-sim text-[10px]">{t("Voice skill")}</span>
          </div>
          {tool.parameters?.properties?.task?.["x-speech-aliases"] && (
            <SpeechTask
              aliases={tool.parameters.properties.task["x-speech-aliases"]}
              disabled={!manualArmed || !!running}
              onConfirm={(text, task, id) =>
                void runTool(tool.name, { task, spoken_text: text, confirmation_id: id })
              }
            />
          )}
          {(lines[tool.name] ?? []).map((line, idx) => (
            <div
              key={idx}
              className={`font-mono text-[10px] ${
                line.kind === "bad"
                  ? "error-text"
                  : line.kind === "ok"
                    ? "state-text-live"
                    : "text-neutral-400"
              }`}
            >
              {line.text}
            </div>
          ))}
        </div>
      ))}

      {/* 5. Collapsible All Actions (Schema) accordion — every Runtime tool stays 100% reachable */}
      {tools !== null && (
        <details className="teleop-accordion" open={!hasPrimaryController}>
          <summary className="teleop-accordion-summary">
            <span>{t("All Actions (Schema)")}</span>
            <span className="state-pill state-pill-neutral text-[10px]">{tools.length}</span>
          </summary>
          <div className="space-y-3 pt-3">
            {tools.length === 0 ? (
              <p className="muted text-xs">
                {t("No tools exposed yet. Approve capabilities or check that the robot node is online.")}
              </p>
            ) : (
              groups.map((g) => (
                <section key={g.key} className="space-y-2">
                  <h4 className="inspector-label">{g.label}</h4>
                  {g.tools.map((tool) => (
                    <ToolCard
                      key={`${sessionId}:${tool.name}`}
                      tool={tool}
                      jointKeys={jointKeys}
                      lines={lines[tool.name] ?? []}
                      running={running === tool.name}
                      disabled={
                        !!running ||
                        (tool.kind !== "read" && !manualArmed)
                      }
                      onRun={(args) => void runTool(tool.name, args)}
                    />
                  ))}
                </section>
              ))
            )}
          </div>
        </details>
      )}

      {/* Full Unabridged NodeTrust Approval Modal (preserves NodeTrust.tsx:16-20 security rule!) */}
      {trustModalOpen && bodyNode && (
        <div
          className="nerv-modal-backdrop"
          role="dialog"
          aria-modal="true"
          aria-label={t("Capability trust review")}
          onClick={(e) => {
            if (e.target === e.currentTarget) setTrustModalOpen(false);
          }}
        >
          <div className="nerv-modal nerv-modal-lg">
            <header className="nerv-modal-header">
              <div>
                <h2>{t("Review & Approve Capabilities")}</h2>
                <p className="muted text-xs">
                  {t(
                    "Read the complete tool descriptions and guidance below before granting access.",
                  )}
                </p>
              </div>
              <button
                type="button"
                className="nerv-control icon-button"
                onClick={() => setTrustModalOpen(false)}
                aria-label={t("Close")}
              >
                <NavigationIcon name="close" />
              </button>
            </header>
            <div className="nerv-modal-body">
              <NodeTrust
                node={bodyNode}
                autoOpen
                onChanged={() => {
                  onChanged();
                }}
              />
            </div>
            <footer className="nerv-modal-footer">
              <button
                type="button"
                className="nerv-control action action-sm"
                onClick={() => setTrustModalOpen(false)}
              >
                {t("Close")}
              </button>
            </footer>
          </div>
        </div>
      )}
    </div>
  );
}

// ============================================================================================
// 1. Omnidirectional / Differential Drive Pad (Deadman Switch Protocol — BUG-11)
// ============================================================================================
function OmnidirectionalDrivePad({
  inactive = false,
  spec,
  sessionId,
  manualArmed,
}: {
  inactive?: boolean;
  spec: DriveVelocitySpec;
  sessionId: string;
  manualArmed: boolean;
}) {
  const { t } = useI18n();
  const tRef = useRef(t);
  tRef.current = t;
  const [speedScale, setSpeedScale] = useState(0.6);
  const [keyboardEnabled, setKeyboardEnabled] = useState(false);
  const [activeDir, setActiveDir] = useState<DriveDirection | null>(null);
  const [statusLine, setStatusLine] = useState<Line | null>(null);

  const heldDirRef = useRef<DriveDirection | null>(null);
  const tokenRef = useRef(0);
  const cancelInFlightRef = useRef<Promise<void>>(Promise.resolve());
  const speedRef = useRef(speedScale);
  speedRef.current = speedScale;

  const cancelMotion = useCallback(() => {
    heldDirRef.current = null;
    tokenRef.current += 1;
    setActiveDir(null);
    const p = robotTaskOperation(sessionId, "cancel")
      .then(() => undefined)
      .catch(() => undefined);
    cancelInFlightRef.current = p;
    return p;
  }, [sessionId]);

  const startDeadman = useCallback(
    (dir: DriveDirection) => {
      if (!manualArmed || inactive) return;
      if (dir === "stop") {
        void cancelMotion();
        setStatusLine({ kind: "info", text: tRef.current("Stop requested") });
        return;
      }
      if (heldDirRef.current === dir) return;

      const hadActive = heldDirRef.current !== null;
      heldDirRef.current = dir;
      const myToken = ++tokenRef.current;
      setActiveDir(dir);

      const driveLoop = async () => {
        // Wait for any prior release cancel to finish so a stale cancel can never kill this motion
        await cancelInFlightRef.current;
        if (heldDirRef.current !== dir || tokenRef.current !== myToken) return;
        if (hadActive) {
          try {
            await robotTaskOperation(sessionId, "cancel");
          } catch {
            /* proceed */
          }
          if (heldDirRef.current !== dir || tokenRef.current !== myToken) return;
        }
        while (heldDirRef.current === dir && tokenRef.current === myToken) {
          const startedAt = performance.now();
          const args = computeDriveArgs(spec, dir, speedRef.current);
          let stoppedByGateOrFault = false;
          setStatusLine({
            kind: "progress",
            text: `vx=${args.vx_m_s}${spec.hasVyField ? ` vy=${args.vy_m_s}` : ""} wz=${args.wz_rad_s}`,
          });
          try {
            await streamTeleop(sessionId, spec.tool.name, args, (e: ChatEvent) => {
              if (tokenRef.current !== myToken) return;
              if (e.type === "gate" && !e.allowed) {
                stoppedByGateOrFault = true;
                setStatusLine({
                  kind: "bad",
                  text: `⛔ ${tRef.current(e.reason)}`,
                });
              } else if (e.type === "tool_result") {
                if (!e.ok) stoppedByGateOrFault = true;
                setStatusLine({
                  kind: e.ok ? "ok" : "bad",
                  text: `${e.ok ? "✓" : "✗"} ${tRef.current(e.message)}`,
                });
              }
            });
          } catch (e) {
            stoppedByGateOrFault = true;
            if (tokenRef.current === myToken) {
              setStatusLine({ kind: "bad", text: localizeError(e, tRef.current) });
            }
          }
          if (stoppedByGateOrFault) break;
          // Anti-tight-loop safety floor: normal 2.5s segments chain seamlessly with 0ms pause,
          // while an unexpectedly instant return paces >=250ms before starting another segment.
          const elapsed = performance.now() - startedAt;
          if (elapsed < 250 && heldDirRef.current === dir && tokenRef.current === myToken) {
            await new Promise((resolve) => setTimeout(resolve, 250 - elapsed));
          }
        }
        if (tokenRef.current === myToken) {
          heldDirRef.current = null;
          setActiveDir(null);
        }
      };

      void driveLoop();
    },
    [manualArmed, inactive, cancelMotion, sessionId, spec],
  );

  // Auto-disable keyboard and cancel active drive whenever disarmed OR Workbench becomes hidden/inactive
  useEffect(() => {
    if (!manualArmed || inactive) {
      setKeyboardEnabled(false);
      if (heldDirRef.current !== null) {
        void cancelMotion();
      }
    }
  }, [manualArmed, inactive, cancelMotion]);

  // Safety stop on window blur, visibility hidden, or unmount
  useEffect(() => {
    const emergencyStop = () => {
      if (heldDirRef.current !== null) void cancelMotion();
    };
    const onVisibility = () => {
      if (document.visibilityState !== "visible") emergencyStop();
    };
    window.addEventListener("blur", emergencyStop);
    document.addEventListener("visibilitychange", onVisibility);
    return () => {
      window.removeEventListener("blur", emergencyStop);
      document.removeEventListener("visibilitychange", onVisibility);
      if (heldDirRef.current !== null) void cancelMotion();
    };
  }, [cancelMotion]);

  // Keyboard WASD / QE + Space deadman binding
  useEffect(() => {
    if (!keyboardEnabled || !manualArmed || inactive) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (isEditableElement(e.target, e.key) || e.metaKey || e.ctrlKey || e.altKey) return;
      if (e.code === "Space") {
        e.preventDefault();
        void cancelMotion();
        return;
      }
      const dir = KEY_TO_DIR[e.key.toLowerCase()];
      if (!dir) return;
      e.preventDefault();
      if (!e.repeat) startDeadman(dir);
    };
    const onKeyUp = (e: KeyboardEvent) => {
      const dir = KEY_TO_DIR[e.key.toLowerCase()];
      if (!dir) return;
      if (heldDirRef.current === dir) {
        e.preventDefault();
        void cancelMotion();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    window.addEventListener("keyup", onKeyUp);
    return () => {
      window.removeEventListener("keydown", onKeyDown);
      window.removeEventListener("keyup", onKeyUp);
    };
  }, [keyboardEnabled, manualArmed, inactive, startDeadman, cancelMotion]);

  const bindPointer = (dir: DriveDirection) => ({
    onPointerDown: (e: ReactPointerEvent<HTMLButtonElement>) => {
      if (e.button !== 0 || !manualArmed) return;
      e.preventDefault();
      e.currentTarget.setPointerCapture(e.pointerId);
      startDeadman(dir);
    },
    onPointerUp: (e: ReactPointerEvent<HTMLButtonElement>) => {
      if (e.currentTarget.hasPointerCapture(e.pointerId)) {
        e.currentTarget.releasePointerCapture(e.pointerId);
      }
      if (heldDirRef.current === dir) void cancelMotion();
    },
    onPointerCancel: () => {
      if (heldDirRef.current === dir) void cancelMotion();
    },
  });

  const effVx = (spec.maxVx * speedScale).toFixed(2);
  const effWz = (spec.maxWz * speedScale).toFixed(2);

  return (
    <section className="teleop-card space-y-3" aria-label={t("Drive pad")}>
      <div className="flex items-center justify-between gap-2">
        <strong className="text-xs">{t("Drive Pad")}</strong>
        <label className="flex items-center gap-1.5 text-[11px] cursor-pointer">
          <input
            type="checkbox"
            checked={keyboardEnabled}
            disabled={!manualArmed || inactive}
            onChange={(e) => {
              const next = e.target.checked;
              setKeyboardEnabled(next);
              if (next) e.currentTarget.blur();
            }}
          />
          <span>{t("Keyboard (WASD/QE)")}</span>
        </label>
      </div>

      <div className="drive-pad-grid">
        <button
          type="button"
          className={`nerv-control drive-pad-btn ${activeDir === "turn_left" ? "nerv-selected" : ""}`}
          disabled={!manualArmed}
          title={t("Rotate left (Q)")}
          {...bindPointer("turn_left")}
        >
          <span className="drive-pad-glyph">↺</span>
          <span className="drive-pad-key">Q</span>
        </button>
        <button
          type="button"
          className={`nerv-control drive-pad-btn ${activeDir === "forward" ? "nerv-selected" : ""}`}
          disabled={!manualArmed}
          title={t("Forward (W)")}
          {...bindPointer("forward")}
        >
          <span className="drive-pad-glyph">↑</span>
          <span className="drive-pad-key">W</span>
        </button>
        <button
          type="button"
          className={`nerv-control drive-pad-btn ${activeDir === "turn_right" ? "nerv-selected" : ""}`}
          disabled={!manualArmed}
          title={t("Rotate right (E)")}
          {...bindPointer("turn_right")}
        >
          <span className="drive-pad-glyph">↻</span>
          <span className="drive-pad-key">E</span>
        </button>

        <button
          type="button"
          className={`nerv-control drive-pad-btn ${activeDir === "left" ? "nerv-selected" : ""}`}
          disabled={!manualArmed}
          title={spec.canStrafe ? t("Strafe left (A)") : t("Turn left (A)")}
          {...bindPointer("left")}
        >
          <span className="drive-pad-glyph">←</span>
          <span className="drive-pad-key">A</span>
        </button>
        <button
          type="button"
          className="nerv-control nerv-warning drive-pad-btn"
          disabled={!manualArmed}
          title={t("Stop motion (Space)")}
          onClick={() => void cancelMotion()}
        >
          <span className="drive-pad-glyph">■</span>
          <span className="drive-pad-key">{t("Space")}</span>
        </button>
        <button
          type="button"
          className={`nerv-control drive-pad-btn ${activeDir === "right" ? "nerv-selected" : ""}`}
          disabled={!manualArmed}
          title={spec.canStrafe ? t("Strafe right (D)") : t("Turn right (D)")}
          {...bindPointer("right")}
        >
          <span className="drive-pad-glyph">→</span>
          <span className="drive-pad-key">D</span>
        </button>

        <div aria-hidden="true" />
        <button
          type="button"
          className={`nerv-control drive-pad-btn ${activeDir === "backward" ? "nerv-selected" : ""}`}
          disabled={!manualArmed}
          title={t("Reverse (S)")}
          {...bindPointer("backward")}
        >
          <span className="drive-pad-glyph">↓</span>
          <span className="drive-pad-key">S</span>
        </button>
        <div aria-hidden="true" />
      </div>

      {/* Speed Scale Slider (25% - 100% of schema limits) */}
      <div className="space-y-1">
        <div className="flex items-center justify-between text-[11px]">
          <span className="text-neutral-400">{t("Speed scale")}</span>
          <span className="tabular-nums font-mono">
            {Math.round(speedScale * 100)}% · {effVx} m/s · {effWz} rad/s
          </span>
        </div>
        <input
          type="range"
          min={25}
          max={100}
          step={5}
          value={Math.round(speedScale * 100)}
          onChange={(e) => setSpeedScale(Number(e.target.value) / 100)}
          className="w-full"
          aria-label={t("Speed scale")}
        />
      </div>

      <p className="text-[10px] text-neutral-400">
        {t("Hold to drive; releasing key, pointer, or window focus immediately stops motion.")}
      </p>

      {statusLine && (
        <div
          className={`font-mono text-[10px] ${
            statusLine.kind === "bad"
              ? "error-text"
              : statusLine.kind === "ok"
                ? "state-text-live"
                : "text-neutral-400"
          }`}
        >
          {statusLine.text}
        </div>
      )}
    </section>
  );
}

// ============================================================================================
// 2. Stride Pad (Schema-detected via `move_forward` + `turn_left` + `turn_right`)
// ============================================================================================
function StridePad({
  spec,
  manualArmed,
  running,
  lines,
  onRun,
}: {
  spec: StrideSpec;
  manualArmed: boolean;
  running: string | null;
  lines: Record<string, Line[]>;
  onRun: (name: string, args: Record<string, unknown>) => Promise<void>;
}) {
  const { t } = useI18n();
  const [distance, setDistance] = useState(spec.forward.defaultVal);
  const [angle, setAngle] = useState(spec.left.defaultVal);

  useEffect(() => {
    setDistance(spec.forward.defaultVal);
    setAngle(spec.left.defaultVal);
  }, [spec.forward.defaultVal, spec.left.defaultVal]);

  const recentLine =
    lines.move_forward?.[0] || lines.turn_left?.[0] || lines.turn_right?.[0] || null;

  return (
    <section className="teleop-card space-y-3" aria-label={t("Stride pad")}>
      <strong className="block text-xs">{t("Stride Pad")}</strong>

      <div className="grid grid-cols-3 gap-2">
        <button
          type="button"
          className="nerv-control drive-pad-btn"
          disabled={!manualArmed || !!running}
          onClick={() => void onRun("turn_left", { [spec.left.key]: angle })}
        >
          <span className="drive-pad-glyph">↶</span>
          <span className="drive-pad-key">
            {t("Left")} {angle}°
          </span>
        </button>
        <button
          type="button"
          className="nerv-control nerv-primary drive-pad-btn"
          disabled={!manualArmed || !!running}
          onClick={() => void onRun("move_forward", { [spec.forward.key]: distance })}
        >
          <span className="drive-pad-glyph">↑</span>
          <span className="drive-pad-key">
            {t("Forward")} {distance}m
          </span>
        </button>
        <button
          type="button"
          className="nerv-control drive-pad-btn"
          disabled={!manualArmed || !!running}
          onClick={() => void onRun("turn_right", { [spec.right.key]: angle })}
        >
          <span className="drive-pad-glyph">↷</span>
          <span className="drive-pad-key">
            {t("Right")} {angle}°
          </span>
        </button>
      </div>

      <div className="space-y-2">
        <div className="flex flex-wrap items-center gap-1.5">
          <span className="text-[10px] text-neutral-400 mr-1">{t("Step distance")}</span>
          {spec.forward.presets.map((val) => (
            <button
              key={val}
              type="button"
              className={`nerv-control action action-xs ${distance === val ? "nerv-selected" : ""}`}
              onClick={() => setDistance(val)}
            >
              {val}m
            </button>
          ))}
        </div>
        <div className="flex flex-wrap items-center gap-1.5">
          <span className="text-[10px] text-neutral-400 mr-1">{t("Turn angle")}</span>
          {spec.left.presets.map((val) => (
            <button
              key={val}
              type="button"
              className={`nerv-control action action-xs ${angle === val ? "nerv-selected" : ""}`}
              onClick={() => setAngle(val)}
            >
              {val}°
            </button>
          ))}
        </div>
      </div>

      {recentLine && (
        <div
          className={`font-mono text-[10px] ${
            recentLine.kind === "bad"
              ? "error-text"
              : recentLine.kind === "ok"
                ? "state-text-live"
                : "text-neutral-400"
          }`}
        >
          {recentLine.text}
        </div>
      )}
    </section>
  );
}

// ============================================================================================
// 3. Joint & Gripper Rack (Schema-detected via `move_joints` / `set_gripper`)
// ============================================================================================
function JointGripperRack({
  spec,
  percState,
  manualArmed,
  running,
  lines,
  onRun,
}: {
  spec: JointRackSpec;
  percState?: Record<string, unknown> | null;
  manualArmed: boolean;
  running: string | null;
  lines: Record<string, Line[]>;
  onRun: (name: string, args: Record<string, unknown>) => Promise<void>;
}) {
  const { t } = useI18n();

  const armState = useMemo(
    () => extractMeasuredArmState(percState, spec.schemaJointNames),
    [percState, spec.schemaJointNames],
  );
  const measuredJoints = armState.joints;
  const limitsDeg = armState.limits;
  const measuredGripper = armState.gripperPercent;
  const jointNames = armState.jointNames;

  const [targets, setTargets] = useState<Record<string, number>>({});
  const [duration, setDuration] = useState(spec.durationDefault);
  const [gripperVal, setGripperVal] = useState<number>(50);
  const initializedJointsRef = useRef(false);
  const initializedGripperRef = useRef(false);

  // Initialize sliders once live perception arrives (without stomping operator edits)
  useEffect(() => {
    if (!initializedJointsRef.current && Object.keys(measuredJoints).length > 0) {
      setTargets(measuredJoints);
      initializedJointsRef.current = true;
    }
  }, [jointNames.join("|"), measuredJoints]);

  useEffect(() => {
    if (!initializedGripperRef.current && measuredGripper !== null) {
      setGripperVal(measuredGripper);
      initializedGripperRef.current = true;
    }
  }, [measuredGripper]);

  function clampJoint(name: string, val: number): number {
    const [lo, hi] = limitsDeg[name] ?? [-180, 180];
    return Math.round(Math.min(hi, Math.max(lo, val)) * 10) / 10;
  }

  function nudgeJoint(name: string, delta: number) {
    const current = targets[name] ?? measuredJoints[name] ?? 0;
    const nextVal = clampJoint(name, current + delta);
    setTargets((prev) => ({ ...prev, [name]: nextVal }));
    if (manualArmed && !running) {
      if (spec.nudgeTool) {
        void onRun("nudge", { joint: name, delta_deg: delta });
      } else if (spec.nudgeJointsTool) {
        void onRun("nudge_joints", {
          targets: { [name]: delta },
          duration_s: Math.max(spec.durationMin, Math.min(duration, 1.0)),
        });
      } else if (spec.moveJointsTool) {
        void onRun("move_joints", {
          targets: { [name]: nextVal },
          duration_s: Math.max(spec.durationMin, Math.min(duration, 1.0)),
        });
      }
    }
  }

  function runGripper(percent: number) {
    const args: Record<string, unknown> = { percent };
    if (spec.setGripperHasDuration) {
      args.duration_s = spec.setGripperDurationDefault;
    }
    void onRun("set_gripper", args);
  }

  const recentLine =
    lines.move_joints?.[0] ||
    lines.nudge?.[0] ||
    lines.nudge_joints?.[0] ||
    lines.set_gripper?.[0] ||
    null;

  return (
    <section className="teleop-card space-y-3" aria-label={t("Joint and gripper controls")}>
      {spec.moveJointsTool && (
        <div className="space-y-2.5">
          <div className="flex items-center justify-between gap-2">
            <strong className="text-xs">{t("Joint Targets")}</strong>
            {jointNames.length > 0 && (
              <button
                type="button"
                className="nerv-control action action-xs"
                onClick={() => setTargets(measuredJoints)}
              >
                {t("Sync current")}
              </button>
            )}
          </div>

          {jointNames.length === 0 ? (
            <p className="muted text-[11px]">
              {t("Waiting for measured joint angles from perception…")}
            </p>
          ) : (
            <div className="space-y-2">
              {jointNames.map((name) => {
                const [lo, hi] = limitsDeg[name] ?? [-180, 180];
                const targetVal = targets[name] ?? measuredJoints[name] ?? 0;
                const liveVal = measuredJoints[name];
                return (
                  <div key={name} className="joint-slider-row">
                    <div className="flex items-center justify-between gap-2 text-[11px]">
                      <span className="font-mono truncate" title={name}>
                        {name}
                      </span>
                      <span className="tabular-nums text-neutral-400">
                        <strong className="text-neutral-100">{targetVal.toFixed(0)}°</strong>
                        {liveVal !== undefined && ` (${t("now")} ${liveVal.toFixed(0)}°)`}
                      </span>
                    </div>
                    <div className="flex items-center gap-1.5">
                      <button
                        type="button"
                        className="nerv-control action action-xs joint-nudge-btn"
                        disabled={!manualArmed || !!running}
                        onClick={() => nudgeJoint(name, -spec.nudgeStepDeg)}
                      >
                        −{spec.nudgeStepDeg}°
                      </button>
                      <input
                        type="range"
                        min={lo}
                        max={hi}
                        step={1}
                        value={targetVal}
                        onChange={(e) =>
                          setTargets((prev) => ({
                            ...prev,
                            [name]: clampJoint(name, Number(e.target.value)),
                          }))
                        }
                        className="flex-1 min-w-0"
                        aria-label={name}
                      />
                      <button
                        type="button"
                        className="nerv-control action action-xs joint-nudge-btn"
                        disabled={!manualArmed || !!running}
                        onClick={() => nudgeJoint(name, spec.nudgeStepDeg)}
                      >
                        +{spec.nudgeStepDeg}°
                      </button>
                    </div>
                  </div>
                );
              })}

              <div className="flex items-center gap-2 pt-1">
                <label className="flex items-center gap-1.5 text-[11px] text-neutral-400">
                  <span>{t("Duration")}</span>
                  <input
                    type="number"
                    min={spec.durationMin}
                    max={spec.durationMax}
                    step={0.1}
                    value={duration}
                    onChange={(e) =>
                      setDuration(
                        Math.min(
                          spec.durationMax,
                          Math.max(spec.durationMin, Number(e.target.value) || spec.durationDefault),
                        ),
                      )
                    }
                    className="nerv-input !min-h-0 !py-1 !px-2 w-16 text-xs"
                  />
                  <span>s</span>
                </label>
                <button
                  type="button"
                  className="nerv-control nerv-primary action action-sm ml-auto"
                  disabled={!manualArmed || !!running || Object.keys(targets).length === 0}
                  onClick={() =>
                    void onRun("move_joints", { targets, duration_s: duration })
                  }
                >
                  {running === "move_joints" ? t("Moving…") : t("Move Arm")}
                </button>
              </div>
            </div>
          )}
        </div>
      )}

      {spec.setGripperTool && (
        <div className="space-y-2 border-t border-neutral-800 pt-3">
          <div className="flex items-center justify-between text-[11px]">
            <strong className="text-xs">{t("Gripper")}</strong>
            <span className="tabular-nums font-mono">
              {Math.round(gripperVal)}%
              {measuredGripper !== null && ` (${t("now")} ${measuredGripper}%)`}
            </span>
          </div>
          <input
            type="range"
            min={spec.gripperMin}
            max={spec.gripperMax}
            step={1}
            value={gripperVal}
            onChange={(e) => setGripperVal(Number(e.target.value))}
            className="w-full"
            aria-label={t("Gripper")}
          />
          <div className="grid grid-cols-3 gap-1.5">
            <button
              type="button"
              className="nerv-control action action-xs"
              disabled={!manualArmed || !!running}
              onClick={() => {
                setGripperVal(0);
                runGripper(0);
              }}
            >
              {t("Close (0%)")}
            </button>
            <button
              type="button"
              className="nerv-control nerv-primary action action-xs"
              disabled={!manualArmed || !!running}
              onClick={() => runGripper(Math.round(gripperVal))}
            >
              {t("Set {pct}%", { pct: Math.round(gripperVal) })}
            </button>
            <button
              type="button"
              className="nerv-control action action-xs"
              disabled={!manualArmed || !!running}
              onClick={() => {
                setGripperVal(100);
                runGripper(100);
              }}
            >
              {t("Open (100%)")}
            </button>
          </div>
        </div>
      )}

      {recentLine && (
        <div
          className={`font-mono text-[10px] ${
            recentLine.kind === "bad"
              ? "error-text"
              : recentLine.kind === "ok"
                ? "state-text-live"
                : "text-neutral-400"
          }`}
        >
          {recentLine.text}
        </div>
      )}
    </section>
  );
}

// ============================================================================================
// Generic Schema-Generated ToolCard (for All Actions accordion)
// ============================================================================================
type KV = { key: string; value: string };
type FieldValue = string | number | boolean | KV[] | "";

function isKvObject(s: JsonSchema): boolean {
  const ap = s.additionalProperties;
  return (
    s.type === "object" &&
    ((!!ap && typeof ap === "object" && ap.type === "number") ||
      (!!s.properties && Object.values(s.properties).every((p) => p.type === "number")))
  );
}

function initialValues(schema: JsonSchema): Record<string, FieldValue> {
  const out: Record<string, FieldValue> = {};
  for (const [k, p] of Object.entries(schema.properties ?? {})) {
    if (isKvObject(p)) out[k] = [];
    else if (p.type === "boolean") out[k] = typeof p.default === "boolean" ? p.default : false;
    else if (p.default !== undefined && p.default !== null) out[k] = p.default as string | number;
    else if (p.enum && p.enum.length && !p["x-nerv-task-goal"]) out[k] = p.enum[0];
    else out[k] = "";
  }
  return out;
}

const SLIDER_DIVISIONS = 100;
function niceStep(range: number): number {
  if (!(range > 0)) return 1;
  return 10 ** Math.floor(Math.log10(range / SLIDER_DIVISIONS));
}

function ToolCard({
  tool,
  jointKeys,
  lines,
  running,
  disabled,
  onRun,
}: {
  tool: ToolSheetEntry;
  jointKeys: string[];
  lines: Line[];
  running: boolean;
  disabled: boolean;
  onRun: (args: Record<string, unknown>) => void;
}) {
  const { t } = useI18n();
  const schema = tool.parameters ?? {};
  const props = Object.fromEntries(
    Object.entries(schema.properties ?? {}).filter(
      ([, field]) => !field["x-observation-field"] && !field["x-operator-transcript"],
    ),
  );
  const required = new Set(schema.required ?? []);
  const [vals, setVals] = useState<Record<string, FieldValue>>(() => initialValues(schema));
  const [openDesc, setOpenDesc] = useState(false);
  const set = (k: string, v: FieldValue) => setVals((cur) => ({ ...cur, [k]: v }));

  function buildArgs(): { args: Record<string, unknown>; missing: string[] } {
    const args: Record<string, unknown> = {};
    const missing: string[] = [];
    for (const [k, p] of Object.entries(props)) {
      const v = vals[k];
      if (isKvObject(p)) {
        const obj: Record<string, number> = {};
        for (const { key, value } of (v as KV[]) ?? []) {
          if (key.trim() && value !== "" && !Number.isNaN(Number(value))) {
            obj[key.trim()] = Number(value);
          }
        }
        if (Object.keys(obj).length) args[k] = obj;
        else if (required.has(k)) missing.push(k);
      } else if (p.type === "boolean") {
        args[k] = !!v;
      } else if (p.type === "number" || p.type === "integer") {
        if (v === "" || v === undefined || Number.isNaN(Number(v))) {
          if (required.has(k)) missing.push(k);
        } else args[k] = Number(v);
      } else if (p.type === "string" || p.enum) {
        if (v === "" || v === undefined) {
          if (required.has(k)) missing.push(k);
        } else args[k] = v;
      } else if (v !== "" && v !== undefined) {
        try {
          args[k] = JSON.parse(String(v));
        } catch {
          args[k] = v;
        }
      } else if (required.has(k)) {
        missing.push(k);
      }
    }
    return { args, missing };
  }

  const { args, missing } = buildArgs();
  const mutating = tool.kind !== "read";
  const inputCls = "nerv-input !min-h-0 !py-1 !px-2 text-xs";

  return (
    <div className={`teleop-tool-card ${running ? "teleop-tool-card-running" : ""}`}>
      <div className="flex items-start gap-2">
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-1.5">
            <span className="font-mono text-xs font-medium">{tool.name}</span>
            <span
              className={`state-pill text-[9px] !py-0 !px-1.5 ${
                mutating ? "state-pill-warn" : "state-pill-neutral"
              }`}
            >
              {tool.kind}
            </span>
          </div>
          {tool.description && (
            <button
              type="button"
              onClick={() => setOpenDesc((v) => !v)}
              className="mt-0.5 text-left text-[10px] leading-snug text-neutral-400 hover:text-neutral-200"
              aria-expanded={openDesc}
            >
              {openDesc
                ? tool.description
                : `${tool.description.slice(0, 88)}${tool.description.length > 88 ? "…" : ""}`}
            </button>
          )}
        </div>
        <button
          type="button"
          onClick={() => onRun(args)}
          disabled={disabled || missing.length > 0}
          title={missing.length ? t("required: {names}", { names: missing.join(", ") }) : undefined}
          className="nerv-control nerv-primary action action-xs shrink-0"
        >
          {running ? t("Running…") : t("Run")}
        </button>
      </div>

      {props.task?.["x-nerv-task-goal"] && props.task["x-speech-aliases"] && (
        <SpeechTask
          aliases={props.task["x-speech-aliases"]}
          disabled={disabled}
          onConfirm={(text, task, id) =>
            onRun({ task, spoken_text: text, confirmation_id: id })
          }
        />
      )}

      {Object.keys(props).length > 0 && (
        <div className="mt-2 space-y-2">
          {Object.entries(props).map(([k, p]) => (
            <Field
              key={k}
              id={`${tool.name}-${k}`}
              name={k}
              schema={p}
              required={required.has(k)}
              value={vals[k]}
              onChange={(v) => set(k, v)}
              jointKeys={p.properties ? Object.keys(p.properties) : jointKeys}
              inputCls={inputCls}
            />
          ))}
        </div>
      )}

      {lines.length > 0 && (
        <div
          className="mt-2 space-y-0.5 border-t border-neutral-800 pt-1.5 font-mono text-[10px] leading-snug"
          aria-live="polite"
        >
          {lines.map((l, i) => (
            <div
              key={i}
              className={
                l.kind === "bad"
                  ? "error-text"
                  : l.kind === "ok"
                    ? "state-text-live"
                    : "text-neutral-400"
              }
            >
              {l.text}
            </div>
          ))}
        </div>
      )}
    </div>
  );
}

function Field({
  id,
  name,
  schema,
  required,
  value,
  onChange,
  jointKeys,
  inputCls,
}: {
  id: string;
  name: string;
  schema: JsonSchema;
  required: boolean;
  value: FieldValue;
  onChange: (v: FieldValue) => void;
  jointKeys: string[];
  inputCls: string;
}) {
  const { t } = useI18n();
  const label = (
    <label htmlFor={id} className="flex items-baseline gap-1 text-[10px] text-neutral-400">
      <span className="font-mono text-neutral-200">{name}</span>
      {required && (
        <span className="state-text-warn" title={t("required")}>
          *
        </span>
      )}
      {schema.description && <span className="truncate text-neutral-500">{schema.description}</span>}
    </label>
  );

  if (isKvObject(schema)) {
    const rows = (Array.isArray(value) ? value : []) as KV[];
    const setRows = (r: KV[]) => onChange(r);
    const unused = jointKeys.filter((j) => !rows.some((r) => r.key === j));
    return (
      <div>
        {label}
        <div className="mt-1 space-y-1">
          {rows.map((r, i) => (
            <div key={i} className="flex items-center gap-1">
              {jointKeys.length ? (
                <select
                  value={r.key}
                  onChange={(e) =>
                    setRows(rows.map((x, j) => (j === i ? { ...x, key: e.target.value } : x)))
                  }
                  className={`${inputCls} flex-1`}
                  aria-label={t("key")}
                >
                  {!jointKeys.includes(r.key) && (
                    <option value={r.key}>{r.key || t("— pick —")}</option>
                  )}
                  {jointKeys.map((j) => (
                    <option key={j} value={j}>
                      {j}
                    </option>
                  ))}
                </select>
              ) : (
                <input
                  value={r.key}
                  onChange={(e) =>
                    setRows(rows.map((x, j) => (j === i ? { ...x, key: e.target.value } : x)))
                  }
                  placeholder={t("key")}
                  className={`${inputCls} flex-1`}
                  aria-label={t("key")}
                />
              )}
              <input
                type="number"
                step="any"
                value={r.value}
                onChange={(e) =>
                  setRows(rows.map((x, j) => (j === i ? { ...x, value: e.target.value } : x)))
                }
                placeholder={t("value")}
                className={`${inputCls} w-20`}
                aria-label={t("value")}
              />
              <button
                type="button"
                onClick={() => setRows(rows.filter((_, j) => j !== i))}
                className="nerv-control nerv-danger-quiet action action-xs"
                title={t("remove")}
                aria-label={t("remove")}
              >
                ✕
              </button>
            </div>
          ))}
          <button
            id={id}
            type="button"
            onClick={() => setRows([...rows, { key: unused[0] ?? "", value: "" }])}
            className="nerv-control action action-xs"
          >
            + {t("add {what}", { what: jointKeys.length ? t("joint") : t("key") })}
          </button>
        </div>
      </div>
    );
  }

  if (schema.enum && schema.enum.length) {
    return (
      <div>
        {label}
        <select
          id={id}
          value={String(value ?? "")}
          onChange={(e) => onChange(e.target.value)}
          className={`${inputCls} mt-1`}
        >
          {schema["x-nerv-task-goal"] && (
            <option value="" disabled>
              {t("Choose a task instruction")}
            </option>
          )}
          {schema.enum.map((o) => (
            <option key={String(o)} value={String(o)}>
              {String(o)}
            </option>
          ))}
        </select>
      </div>
    );
  }

  if (schema.type === "boolean") {
    return (
      <label htmlFor={id} className="flex items-center gap-1.5 text-[11px] cursor-pointer">
        <input
          id={id}
          type="checkbox"
          checked={!!value}
          onChange={(e) => onChange(e.target.checked)}
        />
        <span className="font-mono">{name}</span>
      </label>
    );
  }

  if (schema.type === "number" || schema.type === "integer") {
    const hasRange = typeof schema.minimum === "number" && typeof schema.maximum === "number";
    const step =
      schema.type === "integer"
        ? 1
        : hasRange
          ? niceStep(schema.maximum! - schema.minimum!)
          : "any";
    const num = value === "" || value === undefined ? "" : String(value);
    return (
      <div>
        {label}
        <div className="mt-1 flex items-center gap-2">
          {hasRange && (
            <input
              type="range"
              min={schema.minimum}
              max={schema.maximum}
              step={step}
              value={num === "" ? schema.minimum : Number(num)}
              onChange={(e) => onChange(Number(e.target.value))}
              className="flex-1"
              aria-label={`${name} (${t("slider")})`}
            />
          )}
          <input
            id={id}
            type="number"
            min={schema.minimum}
            max={schema.maximum}
            step={step}
            value={num}
            placeholder={schema.default !== undefined ? String(schema.default) : ""}
            onChange={(e) => onChange(e.target.value === "" ? "" : Number(e.target.value))}
            className={`${inputCls} ${hasRange ? "w-20" : ""}`}
          />
        </div>
      </div>
    );
  }

  return (
    <div>
      {label}
      <input
        id={id}
        value={
          typeof value === "string"
            ? value
            : value === undefined
              ? ""
              : JSON.stringify(value)
        }
        onChange={(e) => onChange(e.target.value)}
        placeholder={schema.type && schema.type !== "string" ? "JSON" : ""}
        className={`${inputCls} mt-1`}
      />
    </div>
  );
}
