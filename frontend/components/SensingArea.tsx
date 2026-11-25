"use client";
import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type PointerEvent as ReactPointerEvent,
  type ReactNode,
} from "react";
import {
  DEFAULT_CHASE_VIEW,
  POLL_PERCEIVE_MS,
  getPerception,
  getWorldSensors,
  setWorldChaseView,
  worldCameraStreamUrl,
  type ChaseView,
  type NodeInfo,
  type Perception,
  type SensorDecl,
  type SessionSummary,
} from "@/lib/api";
import {
  getProject,
  ProjectApiError,
  saveProjectLayout,
  type Project,
  type ProjectLayout,
} from "@/lib/projects";
import {
  CHASE_PRESETS,
  buildRobotCameraSet,
  clampChaseView,
  filterCameraSensors,
  isRobotOwnedCamera,
  localizeError,
  orderCameraSensors,
} from "@/lib/workbench";
import { useI18n } from "@/lib/i18n";
import NavigationIcon from "./NavigationIcon";

const VIEW_WORLD = "world";
const CAM_VIEW_PREFIX = "cam:";
const RUNTIME_VIEW_PREFIX = "runtime:";
const OBS_VIEW_PREFIX = "obs:";
const CHASE_THROTTLE_MS = 66;

type CameraTile = {
  id: string;
  label: string;
  operatorOnly: boolean;
  isChase?: boolean;
  streamUrl: string | null;
  dataUrl?: string;
  missingText: string;
};

export default function SensingArea({
  inactive = false,
  refreshToken = 0,
  session,
  bodyNode,
  worldNode,
  robotSensors = [],
  project,
  onLayoutSaved,
  onPerception,
}: {
  inactive?: boolean;
  refreshToken?: number;
  session: SessionSummary | null;
  project?: Project;
  onLayoutSaved?: (p: Project) => void;
  bodyNode: NodeInfo | null;
  worldNode: NodeInfo | null;
  robotSensors?: SensorDecl[];
  onPerception?: (perc: Perception | null) => void;
}) {
  const { t, lang } = useI18n();
  const tRef = useRef(t);
  tRef.current = t;
  const onPerceptionRef = useRef(onPerception);
  onPerceptionRef.current = onPerception;
  const [perc, setPerc] = useState<Perception | null>(null);
  const [percErr, setPercErr] = useState("");
  const [percBusy, setPercBusy] = useState(false);
  const [livePerc, setLivePerc] = useState(true);
  const [nonce, setNonce] = useState(0);
  const [worldSensors, setWorldSensors] = useState<string[]>([]);
  const [camerasOpen, setCamerasOpen] = useState(false);
  const [snapshotOpen, setSnapshotOpen] = useState(false);
  const camerasMenuRef = useRef<HTMLDivElement | null>(null);

  const [layout, setLayout] = useState<ProjectLayout>(project?.view_layout || {});
  const [layoutError, setLayoutError] = useState("");
  const layoutProject = useRef(project);
  const layoutSaves = useRef<Promise<void>>(Promise.resolve());

  useEffect(() => {
    if (
      !project ||
      project.id !== layoutProject.current?.id ||
      project.revision > (layoutProject.current?.revision || 0)
    ) {
      layoutProject.current = project;
      setLayout(project?.view_layout || {});
    }
  }, [project?.id, project?.revision]);

  const changeLayout = useCallback(
    (patch: Partial<ProjectLayout>) => {
      setLayout((prev) => ({ ...prev, ...patch }));
      if (!project) return;
      const id = project.id;
      layoutSaves.current = layoutSaves.current.then(async () => {
        const current = layoutProject.current;
        if (!current || current.id !== id) return;
        const next: ProjectLayout = { ...current.view_layout, ...patch };
        try {
          const saved = await saveProjectLayout(id, current.revision, next);
          if (layoutProject.current?.id !== id) return;
          layoutProject.current = saved;
          setLayout(saved.view_layout || next);
          setLayoutError("");
          onLayoutSaved?.(saved);
        } catch (e) {
          // Concurrent external revision bump: transparently re-fetch fresh revision and retry once
          if (e instanceof ProjectApiError && e.status === 409) {
            try {
              const fresh = await getProject(id);
              if (layoutProject.current?.id !== id) return;
              const merged: ProjectLayout = { ...fresh.project.view_layout, ...patch };
              const retried = await saveProjectLayout(id, fresh.project.revision, merged);
              if (layoutProject.current?.id !== id) return;
              layoutProject.current = retried;
              setLayout(retried.view_layout || merged);
              setLayoutError("");
              onLayoutSaved?.(retried);
              return;
            } catch (retryErr) {
              setLayoutError(localizeError(retryErr, tRef.current));
              return;
            }
          }
          setLayoutError(localizeError(e, tRef.current));
        }
      });
    },
    [project, onLayoutSaved],
  );

  const sid = session?.id ?? "";
  const hasBody = !!session?.body;
  const active = session?.status === "active";
  const bodyOnline = active && !!bodyNode?.online;
  const worldOnline = active && !!worldNode?.online;
  const worldUrl = worldNode?.url ?? "";

  // ---- Perception polling (shared with TelemetryHudStrip & Agent Snapshot modal) ----
  const loadPerception = useCallback(async () => {
    if (!sid || !hasBody || !active) return;
    setPercBusy(true);
    try {
      const next = await getPerception(sid);
      setPerc(next);
      onPerceptionRef.current?.(next);
      setPercErr("");
    } catch (e) {
      setPercErr(localizeError(e, tRef.current));
    } finally {
      setPercBusy(false);
    }
  }, [sid, hasBody, active]);

  useEffect(() => {
    setPerc(null);
    onPerceptionRef.current?.(null);
    setPercErr("");
  }, [sid, hasBody, active]);

  useEffect(() => {
    if (inactive || !sid || !hasBody || !active) return;
    void loadPerception();
    if (!livePerc) return;
    const timer = setInterval(() => void loadPerception(), POLL_PERCEIVE_MS);
    return () => clearInterval(timer);
  }, [inactive, sid, hasBody, active, livePerc, loadPerception]);

  useEffect(() => {
    if (refreshToken > 0 && !inactive && sid && hasBody && active) {
      void loadPerception();
    }
  }, [refreshToken, inactive, sid, hasBody, active, loadPerception]);

  // ---- World sensors list (strictly filtered to `camera:*` below) ----
  const relayed = worldNode?.sensors;
  useEffect(() => {
    if (!worldUrl || !worldOnline) {
      setWorldSensors([]);
      return;
    }
    let gone = false;
    getWorldSensors(worldUrl)
      .then((s) => !gone && setWorldSensors(filterCameraSensors(s)))
      .catch(() => !gone && setWorldSensors(filterCameraSensors(relayed ?? [])));
    return () => {
      gone = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [worldUrl, worldOnline, (relayed ?? []).join("|")]);

  // ---- Camera ownership (both `sensor.name` and `camera:<sensor.camera>`) ----
  const robotCameraSet = useMemo(() => buildRobotCameraSet(robotSensors), [robotSensors]);

  // ---- Build tiles (strictly `camera:*` streams in BOTH sim and real modes — C4 / BUG-6) ----
  const tiles = useMemo<CameraTile[]>(() => {
    if (!session || !hasBody || !active) return [];
    const out: CameraTile[] = [];

    if (session.mode === "real" && bodyNode) {
      const realCams = orderCameraSensors(
        filterCameraSensors(bodyNode.sensors),
        robotSensors,
      );
      for (const name of realCams) {
        out.push({
          id: `${RUNTIME_VIEW_PREFIX}${name}`,
          label: name,
          operatorOnly: false,
          streamUrl: bodyOnline ? `${bodyNode.url}/streams/${encodeURIComponent(name)}` : null,
          missingText: t("No fresh camera frame"),
        });
      }
      // Graceful fallback when a real runtime publishes images via /api/perceive without /streams/*
      if (out.length === 0 && perc?.images?.length) {
        for (const img of perc.images) {
          out.push({
            id: `${OBS_VIEW_PREFIX}${img.name}`,
            label: img.name,
            operatorOnly: false,
            streamUrl: null,
            dataUrl: `data:image/png;base64,${img.b64}`,
            missingText: t("No fresh camera frame"),
          });
        }
      }
      return out;
    }

    // Simulation mode: robot cameras + ambient `camera:*` + Chase operator view
    if (session.world) {
      const simCams = orderCameraSensors(worldSensors, robotSensors);
      for (const name of simCams) {
        out.push({
          id: `${CAM_VIEW_PREFIX}${name}`,
          label: name,
          operatorOnly: !isRobotOwnedCamera(name, robotCameraSet),
          streamUrl: worldOnline && worldNode ? worldCameraStreamUrl(worldNode.url, name) : null,
          missingText: worldNode ? t("World node offline") : t("World node not launched"),
        });
      }
      out.push({
        id: VIEW_WORLD,
        label: t("Chase camera"),
        operatorOnly: true,
        isChase: true,
        streamUrl: worldOnline && worldNode ? `${worldNode.url}/stream` : null,
        missingText: worldNode ? t("World node offline") : t("World node not launched"),
      });
    } else if (bodyNode) {
      const bodyCams = orderCameraSensors(filterCameraSensors(bodyNode.sensors), robotSensors);
      for (const name of bodyCams) {
        out.push({
          id: `${RUNTIME_VIEW_PREFIX}${name}`,
          label: name,
          operatorOnly: false,
          streamUrl: bodyOnline ? `${bodyNode.url}/streams/${encodeURIComponent(name)}` : null,
          missingText: t("Body node offline"),
        });
      }
    }
    return out;
  }, [
    session,
    hasBody,
    active,
    bodyNode,
    bodyOnline,
    worldNode,
    worldOnline,
    worldSensors,
    robotSensors,
    robotCameraSet,
    perc?.images,
    lang,
  ]);

  const hiddenSet = useMemo(() => new Set(layout.hidden ?? []), [layout.hidden]);
  const primaryTile = useMemo(() => {
    if (tiles.length === 0) return null;
    const saved = layout.primary ? tiles.find((tile) => tile.id === layout.primary) : undefined;
    if (saved) return saved;
    if (session?.mode === "sim") {
      return tiles.find((tile) => tile.id === VIEW_WORLD) ?? tiles[0];
    }
    return tiles[0];
  }, [tiles, layout.primary, session?.mode]);

  const pipTiles = useMemo(
    () => tiles.filter((tile) => tile.id !== primaryTile?.id && !hiddenSet.has(tile.id)),
    [tiles, primaryTile?.id, hiddenSet],
  );
  const pipCollapsed = Boolean(layout.pipCollapsed);

  // ---- Chase camera orbit/zoom with ~66ms throttle (C3: POST /view on worldNode.url) ----
  const [chase, setChase] = useState<ChaseView>(DEFAULT_CHASE_VIEW);
  const chaseRef = useRef<ChaseView>(DEFAULT_CHASE_VIEW);
  const lastSentRef = useRef<number>(0);
  const pendingTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const [dragging, setDragging] = useState(false);
  const dragOriginRef = useRef<{ x: number; y: number; view: ChaseView } | null>(null);
  const stageCanvasRef = useRef<HTMLDivElement | null>(null);

  const sendChaseThrottled = useCallback(
    (nextView: ChaseView, immediate = false) => {
      const clamped = clampChaseView(nextView);
      chaseRef.current = clamped;
      setChase(clamped);
      if (!worldUrl || !worldOnline) return;

      const dispatch = () => {
        lastSentRef.current = performance.now();
        if (pendingTimerRef.current) {
          clearTimeout(pendingTimerRef.current);
          pendingTimerRef.current = null;
        }
        setWorldChaseView(worldUrl, chaseRef.current).catch(() => {});
      };

      const elapsed = performance.now() - lastSentRef.current;
      if (immediate || elapsed >= CHASE_THROTTLE_MS) {
        dispatch();
      } else if (!pendingTimerRef.current) {
        pendingTimerRef.current = setTimeout(dispatch, CHASE_THROTTLE_MS - elapsed);
      }
    },
    [worldUrl, worldOnline],
  );

  useEffect(() => {
    chaseRef.current = DEFAULT_CHASE_VIEW;
    setChase(DEFAULT_CHASE_VIEW);
    return () => {
      if (pendingTimerRef.current) {
        clearTimeout(pendingTimerRef.current);
        pendingTimerRef.current = null;
      }
    };
  }, [sid]);

  const isChasePrimary = Boolean(primaryTile?.isChase && worldOnline && worldNode);

  // Non-passive wheel listener for smooth zoom without page scroll or passive warnings
  useEffect(() => {
    const el = stageCanvasRef.current;
    if (!el || !isChasePrimary) return;
    const onWheel = (event: WheelEvent) => {
      event.preventDefault();
      const factor = event.deltaY > 0 ? 1.12 : 1 / 1.12;
      sendChaseThrottled({
        ...chaseRef.current,
        zoom: chaseRef.current.zoom * factor,
      });
    };
    el.addEventListener("wheel", onWheel, { passive: false });
    return () => el.removeEventListener("wheel", onWheel);
  }, [isChasePrimary, sendChaseThrottled]);

  function onStagePointerDown(e: ReactPointerEvent<HTMLDivElement>) {
    if (!isChasePrimary || e.button !== 0) return;
    if ((e.target as HTMLElement).closest("button, [role='dialog'], .stage-floating-bar, .stage-pip-dock")) {
      return;
    }
    e.preventDefault();
    e.currentTarget.setPointerCapture(e.pointerId);
    setDragging(true);
    dragOriginRef.current = { x: e.clientX, y: e.clientY, view: { ...chaseRef.current } };
  }

  function onStagePointerMove(e: ReactPointerEvent<HTMLDivElement>) {
    if (!dragOriginRef.current) return;
    const dx = e.clientX - dragOriginRef.current.x;
    const dy = e.clientY - dragOriginRef.current.y;
    const origin = dragOriginRef.current.view;
    sendChaseThrottled({
      zoom: origin.zoom,
      yaw: origin.yaw + dx * 0.45,
      pitch: origin.pitch - dy * 0.35,
    });
  }

  function onStagePointerUp(e: ReactPointerEvent<HTMLDivElement>) {
    if (!dragOriginRef.current) return;
    dragOriginRef.current = null;
    setDragging(false);
    if (e.currentTarget.hasPointerCapture(e.pointerId)) {
      e.currentTarget.releasePointerCapture(e.pointerId);
    }
  }

  // Close popovers/modals on Escape or outside click
  useEffect(() => {
    if (!camerasOpen && !snapshotOpen) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        setCamerasOpen(false);
        setSnapshotOpen(false);
      }
    };
    const onPointerDown = (e: PointerEvent) => {
      if (camerasOpen && camerasMenuRef.current && !camerasMenuRef.current.contains(e.target as Node)) {
        setCamerasOpen(false);
      }
    };
    window.addEventListener("keydown", onKey);
    window.addEventListener("pointerdown", onPointerDown);
    return () => {
      window.removeEventListener("keydown", onKey);
      window.removeEventListener("pointerdown", onPointerDown);
    };
  }, [camerasOpen, snapshotOpen]);

  function toggleTileVisible(tileId: string, visible: boolean) {
    const nextHidden = visible
      ? (layout.hidden ?? []).filter((id) => id !== tileId)
      : [...new Set([...(layout.hidden ?? []), tileId])];
    changeLayout({ hidden: nextHidden });
  }

  if (!session || !hasBody) {
    return (
      <section className="stage-viewport stage-viewport-empty" aria-label={t("Camera stage")}>
        <span className="muted text-sm">{t("No robot is bound to this run.")}</span>
      </section>
    );
  }

  const isDefaultChase =
    Math.abs(chase.zoom - DEFAULT_CHASE_VIEW.zoom) < 0.01 &&
    Math.abs(chase.yaw - DEFAULT_CHASE_VIEW.yaw) < 0.5 &&
    Math.abs(chase.pitch - DEFAULT_CHASE_VIEW.pitch) < 0.5;

  return (
    <section
      ref={stageCanvasRef}
      className={`stage-viewport ${isChasePrimary ? (dragging ? "stage-chase-dragging" : "stage-chase-draggable") : ""}`}
      aria-label={t("Camera stage")}
      onPointerDown={onStagePointerDown}
      onPointerMove={onStagePointerMove}
      onPointerUp={onStagePointerUp}
      onPointerCancel={onStagePointerUp}
    >
      {/* Primary Full-Viewport Camera (`object-fit: contain`, zero cropping) */}
      <div className="stage-primary-frame">
        {primaryTile ? (
          <StreamFrame tile={primaryTile} nonce={nonce} />
        ) : (
          <div className="stage-empty-placeholder">
            <NavigationIcon name="world" className="h-7 w-7 opacity-40" />
            <span>
              {active
                ? session.world && !worldOnline
                  ? t("World node unavailable. Stop this instance and relaunch.")
                  : t("Waiting for camera stream…")
                : t("This run has ended. Open project history to review recorded logs.")}
            </span>
          </div>
        )}
      </div>

      {/* Top-Left Unambiguous Ownership Badge (C10) */}
      {primaryTile && (
        <div className="stage-floating-bar stage-badge-tl">
          <span
            className={`stage-ownership-pill ${
              primaryTile.operatorOnly ? "stage-ownership-operator" : "stage-ownership-robot"
            }`}
          >
            {primaryTile.operatorOnly ? (
              <>
                <span aria-hidden="true">👁</span>
                <span>{t("Operator View · Agent cannot see")}</span>
              </>
            ) : (
              <>
                <span className="live-dot-emerald" aria-hidden="true" />
                <span>{t("Robot Eyes · Sent to Agent")}</span>
              </>
            )}
          </span>
          <span className="stage-camera-name" title={primaryTile.label}>
            {primaryTile.label}
          </span>
        </div>
      )}

      {/* Top-Right Chase Presets + Cameras Popover */}
      <div className="stage-floating-bar stage-controls-tr">
        {isChasePrimary && (
          <div className="stage-chase-presets" role="group" aria-label={t("Chase camera presets")}>
            <button
              type="button"
              className="nerv-control stage-pill-btn"
              onClick={() => sendChaseThrottled(CHASE_PRESETS.behind, true)}
              title={t("Behind view")}
            >
              {t("Behind")}
            </button>
            <button
              type="button"
              className="nerv-control stage-pill-btn"
              onClick={() => sendChaseThrottled(CHASE_PRESETS.top, true)}
              title={t("Top-down view")}
            >
              {t("Top")}
            </button>
            <button
              type="button"
              className="nerv-control stage-pill-btn"
              onClick={() => sendChaseThrottled(CHASE_PRESETS.side, true)}
              title={t("Side view")}
            >
              {t("Side")}
            </button>
            <button
              type="button"
              className="nerv-control stage-pill-btn"
              disabled={isDefaultChase}
              onClick={() => sendChaseThrottled(DEFAULT_CHASE_VIEW, true)}
              title={t("Reset camera")}
            >
              ⟲ {t("Reset")}
            </button>
          </div>
        )}

        <div className="relative" ref={camerasMenuRef}>
          <button
            type="button"
            className={`nerv-control stage-pill-btn ${camerasOpen ? "nerv-selected" : ""}`}
            aria-expanded={camerasOpen}
            onClick={() => setCamerasOpen((v) => !v)}
          >
            {t("Cameras")} ▾
          </button>

          {camerasOpen && (
            <div className="stage-cameras-popover" role="dialog" aria-label={t("Camera settings")}>
              <div className="space-y-2">
                <div className="flex items-center justify-between gap-2">
                  <strong className="text-xs">{t("Camera feeds")}</strong>
                  <span className="text-[10px] text-neutral-400">
                    {tiles.length} {t("streams")}
                  </span>
                </div>
                <div className="space-y-1.5">
                  {tiles.map((tile) => {
                    const isPrimary = tile.id === primaryTile?.id;
                    const visible = !hiddenSet.has(tile.id);
                    return (
                      <div key={tile.id} className="stage-camera-row">
                        <label className="flex min-w-0 flex-1 items-center gap-2 text-xs cursor-pointer">
                          <input
                            type="checkbox"
                            checked={visible}
                            disabled={isPrimary}
                            onChange={(e) => toggleTileVisible(tile.id, e.target.checked)}
                          />
                          <span className="truncate" title={tile.label}>
                            {tile.label}
                          </span>
                        </label>
                        {isPrimary ? (
                          <span className="state-pill state-pill-sim text-[10px]">{t("Primary")}</span>
                        ) : (
                          <button
                            type="button"
                            className="nerv-control action action-xs"
                            onClick={() => {
                              changeLayout({
                                primary: tile.id,
                                hidden: (layout.hidden ?? []).filter((id) => id !== tile.id),
                              });
                              setCamerasOpen(false);
                            }}
                          >
                            {t("Focus")}
                          </button>
                        )}
                      </div>
                    );
                  })}
                  {tiles.length === 0 && (
                    <p className="text-xs text-neutral-400">{t("No camera streams detected.")}</p>
                  )}
                </div>
              </div>

              <div className="stage-popover-actions">
                <button
                  type="button"
                  className="nerv-control action action-xs flex-1"
                  onClick={() => {
                    setNonce((n) => n + 1);
                    setCamerasOpen(false);
                  }}
                >
                  <NavigationIcon name="refresh" className="h-3.5 w-3.5" />
                  {t("Reconnect streams")}
                </button>
                <button
                  type="button"
                  className="nerv-control nerv-primary action action-xs flex-1"
                  onClick={() => {
                    setCamerasOpen(false);
                    setSnapshotOpen(true);
                    void loadPerception();
                  }}
                >
                  {t("Agent Snapshot")}
                </button>
              </div>
            </div>
          )}
        </div>
      </div>

      {/* Subtle Chase Drag Hint */}
      {isChasePrimary && (
        <div className="stage-chase-hint" aria-hidden="true">
          {t("Drag to orbit · Scroll to zoom")}
        </div>
      )}

      {/* Layout Error Banner (non-blocking, dismissible) */}
      {layoutError && (
        <div className="stage-floating-alert" role="alert">
          <span>{layoutError}</span>
          <button
            type="button"
            className="nerv-control action action-xs"
            onClick={() => setLayoutError("")}
            aria-label={t("Dismiss")}
          >
            ✕
          </button>
        </div>
      )}

      {/* Bottom-Left Collapsible 4:3 PiP Strip (160x120) */}
      {pipTiles.length > 0 && (
        <div className="stage-pip-dock">
          {!pipCollapsed && (
            <div className="stage-pip-strip" role="list" aria-label={t("Secondary cameras")}>
              {pipTiles.map((tile) => (
                <button
                  key={tile.id}
                  type="button"
                  role="listitem"
                  className="stage-pip-card"
                  title={t("Switch primary view to {name}", { name: tile.label })}
                  onClick={() => changeLayout({ primary: tile.id })}
                >
                  <div className="stage-pip-media">
                    <StreamFrame tile={tile} nonce={nonce} />
                  </div>
                  <div className="stage-pip-label">
                    <span
                      className={tile.operatorOnly ? "stage-pip-dot-op" : "live-dot-emerald"}
                      aria-hidden="true"
                    />
                    <span className="truncate">{tile.label}</span>
                  </div>
                </button>
              ))}
            </div>
          )}
          <button
            type="button"
            className="nerv-control stage-pill-btn stage-pip-toggle"
            aria-expanded={!pipCollapsed}
            onClick={() => changeLayout({ pipCollapsed: !pipCollapsed })}
          >
            {pipCollapsed
              ? t("Show PiP ({count})", { count: pipTiles.length })
              : t("Hide PiP")}
          </button>
        </div>
      )}

      {/* Agent Snapshot Modal: exact PNG images + JSON state from /api/perceive */}
      {snapshotOpen && (
        <div
          className="nerv-modal-backdrop"
          role="dialog"
          aria-modal="true"
          aria-label={t("Agent Snapshot")}
          onClick={(e) => {
            if (e.target === e.currentTarget) setSnapshotOpen(false);
          }}
        >
          <div className="nerv-modal nerv-modal-lg">
            <header className="nerv-modal-header">
              <div>
                <h2>{t("Agent Snapshot")}</h2>
                <p className="muted text-xs">
                  {t(
                    "Exact PNG observations and JSON state delivered to external agents via /api/perceive.",
                  )}
                </p>
              </div>
              <button
                type="button"
                className="nerv-control icon-button"
                onClick={() => setSnapshotOpen(false)}
                aria-label={t("Close")}
              >
                <NavigationIcon name="close" />
              </button>
            </header>

            <div className="nerv-modal-body space-y-4">
              <div className="flex flex-wrap items-center gap-3">
                <label className="flex items-center gap-2 text-xs cursor-pointer">
                  <input
                    type="checkbox"
                    checked={livePerc}
                    onChange={(e) => setLivePerc(e.target.checked)}
                  />
                  {t("Auto-refresh telemetry")}
                </label>
                <button
                  type="button"
                  className="nerv-control action action-xs"
                  disabled={percBusy || !active}
                  onClick={() => void loadPerception()}
                >
                  {percBusy ? t("Refreshing…") : t("Capture Snapshot Now")}
                </button>
              </div>

              {percErr && (
                <p role="alert" className="error-text text-xs">
                  {percErr}
                </p>
              )}

              {perc?.images?.length ? (
                <div className="snapshot-images-grid">
                  {perc.images.map((im) => (
                    <figure key={im.name} className="snapshot-image-card">
                      {/* eslint-disable-next-line @next/next/no-img-element */}
                      <img src={`data:image/png;base64,${im.b64}`} alt={im.name} />
                      <figcaption className="font-mono text-[11px]">{im.name}</figcaption>
                    </figure>
                  ))}
                </div>
              ) : (
                <p className="muted text-xs">
                  {perc
                    ? t("No images in this observation snapshot.")
                    : t("Loading observation snapshot…")}
                </p>
              )}

              <div className="space-y-1.5">
                <span className="inspector-label">{t("Observation JSON State")}</span>
                <pre className="project-code max-h-64 overflow-auto font-mono text-[11px]">
                  {JSON.stringify(perc?.state ?? {}, null, 2)}
                </pre>
              </div>
            </div>

            <footer className="nerv-modal-footer">
              <button
                type="button"
                className="nerv-control nerv-primary action action-sm"
                onClick={() => setSnapshotOpen(false)}
              >
                {t("Close")}
              </button>
            </footer>
          </div>
        </div>
      )}
    </section>
  );
}

function StreamFrame({
  tile,
  nonce,
}: {
  tile: CameraTile;
  nonce: number;
}): ReactNode {
  const { t } = useI18n();
  const [failed, setFailed] = useState(false);
  const src = tile.dataUrl || tile.streamUrl;

  useEffect(() => {
    setFailed(false);
  }, [src, nonce]);

  if (tile.dataUrl) {
    // eslint-disable-next-line @next/next/no-img-element
    return <img src={tile.dataUrl} alt={tile.label} draggable={false} className="stage-media-img" />;
  }

  if (tile.streamUrl && !failed) {
    const bustUrl = nonce > 0 ? `${tile.streamUrl}${tile.streamUrl.includes("?") ? "&" : "?"}_r=${nonce}` : tile.streamUrl;
    return (
      // eslint-disable-next-line @next/next/no-img-element
      <img
        key={`${tile.streamUrl}#${nonce}`}
        src={bustUrl}
        alt={tile.label}
        draggable={false}
        onError={() => setFailed(true)}
        className="stage-media-img"
      />
    );
  }

  return (
    <div className="stage-stream-fallback">
      <span>{tile.streamUrl ? t("Camera feed unavailable") : tile.missingText}</span>
    </div>
  );
}
