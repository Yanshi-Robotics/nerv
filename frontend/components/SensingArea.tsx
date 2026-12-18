"use client";
import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type MouseEvent as ReactMouseEvent,
  type PointerEvent as ReactPointerEvent,
  type ReactNode,
} from "react";
import {
  DEFAULT_CHASE_VIEW,
  getOperatorView,
  getPerception,
  getWorldSensors,
  operatorCameraStreamUrl,
  operatorStreamUrl,
  setOperatorInteraction,
  setOperatorView,
  setWorldChaseView,
  worldCameraSnapshotUrl,
  worldCameraStreamUrl,
  type ChaseView,
  type NodeInfo,
  type OperatorViewState,
  type OperatorViewUpdate,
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
  type WorldInstance,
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
import RenderingQualityMenu from "./RenderingQualityMenu";
import WorldMinimap from "./WorldMinimap";

const VIEW_WORLD = "world";
const CAM_VIEW_PREFIX = "cam:";
const RUNTIME_VIEW_PREFIX = "runtime:";
const OBS_VIEW_PREFIX = "obs:";
const CHASE_THROTTLE_MS = 30;
const HUD_POLL_MS = 5000;
const SINGLE_NODE_PIP_POLL_MS = 450;

type CameraTile = {
  id: string;
  label: string;
  operatorOnly: boolean;
  isChase?: boolean;
  streamUrl: string | null;
  pipStreamUrl?: string | null;
  snapshotUrl?: string | null;
  dataUrl?: string;
  missingText: string;
};

export default function SensingArea({
  inactive = false,
  refreshToken = 0,
  session,
  bodyNode,
  worldNode,
  sharedWorld = null,
  robotSensors = [],
  project,
  onLayoutSaved,
  onPerception,
  onSelectProject,
}: {
  inactive?: boolean;
  refreshToken?: number;
  session: SessionSummary | null;
  project?: Project;
  onLayoutSaved?: (p: Project) => void;
  bodyNode: NodeInfo | null;
  worldNode: NodeInfo | null;
  sharedWorld?: WorldInstance | null;
  robotSensors?: SensorDecl[];
  onPerception?: (perc: Perception | null) => void;
  onSelectProject?: (projectId: string) => void;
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
  const isSharedWorld = Boolean(worldNode?.meta?.shared_owner || sharedWorld);

  const [dragging, setDragging] = useState(false);
  const draggingRef = useRef(false);
  draggingRef.current = dragging;
  const lastSharedPercRef = useRef<number>(0);

  // ---- Perception polling (deduplicated with useOperatorSupervision; light when Snapshot closed) ----
  const loadPerception = useCallback(
    async (opts?: { images?: boolean; fresh?: boolean }) => {
      if (!sid || !hasBody || !active) return;
      setPercBusy(true);
      try {
        const next = await getPerception(sid, opts);
        setPerc((prev) =>
          opts?.images === false && prev?.images?.length
            ? { state: next.state, images: prev.images }
            : next,
        );
        onPerceptionRef.current?.(next);
        setPercErr("");
      } catch (e) {
        setPercErr(localizeError(e, tRef.current));
      } finally {
        setPercBusy(false);
      }
    },
    [sid, hasBody, active],
  );

  useEffect(() => {
    setPerc(null);
    onPerceptionRef.current?.(null);
    setPercErr("");
  }, [sid, hasBody, active]);

  // Share fresh perception observations broadcast by useOperatorSupervision to avoid double renders.
  useEffect(() => {
    if (!sid) return;
    const onShared = (event: Event) => {
      const detail = (event as CustomEvent<{ sessionId: string; perception: Perception }>).detail;
      if (detail?.sessionId !== sid || !detail.perception) return;
      lastSharedPercRef.current = performance.now();
      setPerc((prev) =>
        prev?.images?.length && !detail.perception.images?.length
          ? { state: detail.perception.state, images: prev.images }
          : detail.perception,
      );
      onPerceptionRef.current?.(detail.perception);
    };
    window.addEventListener("nerv-perception", onShared);
    return () => window.removeEventListener("nerv-perception", onShared);
  }, [sid]);

  useEffect(() => {
    if (inactive || !sid || !hasBody || !active) return;
    // Initial light telemetry fetch; only request heavy PNG images when Snapshot modal is open or in real-no-stream mode.
    const needImages = snapshotOpen || session?.mode === "real";
    void loadPerception({ images: needImages });
    if (!livePerc) return;
    const interval = snapshotOpen ? 3000 : HUD_POLL_MS;
    const timer = setInterval(() => {
      if (draggingRef.current || document.visibilityState !== "visible") return;
      if (!snapshotOpen && performance.now() - lastSharedPercRef.current < HUD_POLL_MS - 400) return;
      void loadPerception({ images: snapshotOpen || session?.mode === "real" });
    }, interval);
    return () => clearInterval(timer);
  }, [inactive, sid, hasBody, active, livePerc, snapshotOpen, session?.mode, loadPerception]);

  useEffect(() => {
    if (refreshToken > 0 && !inactive && sid && hasBody && active) {
      void loadPerception({ images: snapshotOpen, fresh: true });
    }
  }, [refreshToken, inactive, sid, hasBody, active, snapshotOpen, loadPerception]);

  // ---- World sensors list (strictly filtered to `camera:*`) ----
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

  // ---- Camera ownership ----
  const robotCameraSet = useMemo(() => buildRobotCameraSet(robotSensors), [robotSensors]);

  // ---- Build tiles ----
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
      if (out.length === 0 && perc?.images?.length) {
        for (const img of perc.images) {
          out.push({
            id: `${OBS_VIEW_PREFIX}${img.name}`,
            label: img.name,
            operatorOnly: false,
            streamUrl: null,
            dataUrl: `data:${img.mime ?? img.mimeType ?? (img.b64.startsWith("/9j/") ? "image/jpeg" : "image/png")};base64,${img.b64}`,
            missingText: t("No fresh camera frame"),
          });
        }
      }
      return out;
    }

    if (session.world) {
      const simCams = orderCameraSensors(worldSensors, robotSensors);
      for (const name of simCams) {
        out.push({
          id: `${CAM_VIEW_PREFIX}${name}`,
          label: name,
          operatorOnly: !isRobotOwnedCamera(name, robotCameraSet),
          streamUrl:
            worldOnline && worldNode
              ? isSharedWorld
                ? operatorCameraStreamUrl(worldNode.url, name, false)
                : worldCameraStreamUrl(worldNode.url, name)
              : null,
          pipStreamUrl:
            worldOnline && worldNode && isSharedWorld
              ? operatorCameraStreamUrl(worldNode.url, name, true)
              : null,
          snapshotUrl:
            worldOnline && worldNode && !isSharedWorld
              ? worldCameraSnapshotUrl(worldNode.url, name)
              : null,
          missingText: worldNode ? t("World node offline") : t("World node not launched"),
        });
      }
      out.push({
        id: VIEW_WORLD,
        label: t("Chase camera"),
        operatorOnly: true,
        isChase: true,
        streamUrl:
          worldOnline && worldNode
            ? isSharedWorld
              ? operatorStreamUrl(worldNode.url)
              : `${worldNode.url}/stream`
            : null,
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
    isSharedWorld,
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

  // ---- Operator third-person camera state (Auto-Follow + instant drag orbit/pan/zoom) ----
  const [chase, setChase] = useState<ChaseView>(DEFAULT_CHASE_VIEW);
  const chaseRef = useRef<ChaseView>(DEFAULT_CHASE_VIEW);
  const [autoFollow, setAutoFollow] = useState(true);
  const [operatorModified, setOperatorModified] = useState(false);

  const lastSentRef = useRef<number>(0);
  const pendingTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const pendingDeltaRef = useRef<{
    delta_yaw: number;
    delta_pitch: number;
    pan_right_m: number;
    pan_forward_m: number;
    zoom_factor: number;
  }>({ delta_yaw: 0, delta_pitch: 0, pan_right_m: 0, pan_forward_m: 0, zoom_factor: 1 });

  const dragStateRef = useRef<{
    mode: "orbit" | "pan";
    lastX: number;
    lastY: number;
    startX: number;
    startY: number;
    view: ChaseView;
  } | null>(null);
  const stageCanvasRef = useRef<HTMLElement | null>(null);
  const operatorInFlightRef = useRef(false);

  const isChasePrimary = Boolean(primaryTile?.isChase && worldOnline && worldNode);

  const [operatorView, setOperatorViewState] = useState<OperatorViewState | null>(null);

  // Sync initial operator camera & rendering state on shared worlds.
  useEffect(() => {
    if (!isSharedWorld || !worldUrl || !worldOnline) {
      setOperatorViewState(null);
      return;
    }
    let alive = true;
    getOperatorView(worldUrl)
      .then((st) => {
        if (!alive) return;
        setAutoFollow(st.follow);
        setOperatorViewState(st);
      })
      .catch(() => {});
    return () => {
      alive = false;
    };
  }, [isSharedWorld, worldUrl, worldOnline, sid]);

  const flushOperatorDelta = useCallback(
    (immediate = false) => {
      if (!worldUrl || !worldOnline || !isSharedWorld) return;
      const dispatch = () => {
        if (operatorInFlightRef.current) return;
        lastSentRef.current = performance.now();
        if (pendingTimerRef.current) {
          clearTimeout(pendingTimerRef.current);
          pendingTimerRef.current = null;
        }
        const d = pendingDeltaRef.current;
        const payload: OperatorViewUpdate = { instant: true };
        let hasWork = false;
        if (Math.abs(d.delta_yaw) > 1e-4) {
          payload.delta_yaw = d.delta_yaw;
          d.delta_yaw = 0;
          hasWork = true;
        }
        if (Math.abs(d.delta_pitch) > 1e-4) {
          payload.delta_pitch = d.delta_pitch;
          d.delta_pitch = 0;
          hasWork = true;
        }
        if (Math.abs(d.pan_right_m) > 1e-5 || Math.abs(d.pan_forward_m) > 1e-5) {
          payload.pan_right_m = d.pan_right_m;
          payload.pan_forward_m = d.pan_forward_m;
          d.pan_right_m = 0;
          d.pan_forward_m = 0;
          hasWork = true;
        }
        if (Math.abs(d.zoom_factor - 1) > 1e-4) {
          payload.zoom_factor = d.zoom_factor;
          d.zoom_factor = 1;
          hasWork = true;
        }
        if (!hasWork) return;
        operatorInFlightRef.current = true;
        setOperatorView(worldUrl, payload)
          .then((st) => {
            setAutoFollow(st.follow);
          })
          .catch(() => {})
          .finally(() => {
            operatorInFlightRef.current = false;
            const rem = pendingDeltaRef.current;
            if (
              Math.abs(rem.delta_yaw) > 1e-4 ||
              Math.abs(rem.delta_pitch) > 1e-4 ||
              Math.abs(rem.pan_right_m) > 1e-5 ||
              Math.abs(rem.pan_forward_m) > 1e-5 ||
              Math.abs(rem.zoom_factor - 1) > 1e-4
            ) {
              dispatch();
            }
          });
      };

      const elapsed = performance.now() - lastSentRef.current;
      if (immediate || elapsed >= CHASE_THROTTLE_MS) {
        dispatch();
      } else if (!pendingTimerRef.current) {
        pendingTimerRef.current = setTimeout(dispatch, CHASE_THROTTLE_MS - elapsed);
      }
    },
    [worldUrl, worldOnline, isSharedWorld],
  );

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

  const sendOperatorAction = useCallback(
    (update: OperatorViewUpdate) => {
      if (!worldUrl || !worldOnline) return;
      if (isSharedWorld) {
        if (update.reset) setOperatorModified(false);
        else setOperatorModified(true);
        setOperatorView(worldUrl, update)
          .then((st) => setAutoFollow(st.follow))
          .catch(() => {});
        return;
      }
      if (update.reset) {
        sendChaseThrottled(DEFAULT_CHASE_VIEW, true);
      } else if (update.preset && update.preset in CHASE_PRESETS) {
        sendChaseThrottled(CHASE_PRESETS[update.preset as keyof typeof CHASE_PRESETS], true);
      }
    },
    [worldUrl, worldOnline, isSharedWorld, sendChaseThrottled],
  );

  useEffect(() => {
    chaseRef.current = DEFAULT_CHASE_VIEW;
    setChase(DEFAULT_CHASE_VIEW);
    setAutoFollow(true);
    setOperatorModified(false);
    return () => {
      if (pendingTimerRef.current) {
        clearTimeout(pendingTimerRef.current);
        pendingTimerRef.current = null;
      }
    };
  }, [sid]);

  // Non-passive wheel listener for smooth bounded zoom without page scroll
  useEffect(() => {
    const el = stageCanvasRef.current;
    if (!el || !isChasePrimary) return;
    const onWheel = (event: WheelEvent) => {
      const target = event.target as HTMLElement | null;
      if (target?.closest("[role='dialog'], .stage-cameras-popover, .quality-popover, .nerv-modal")) {
        return;
      }
      const rawDy =
        event.deltaMode === 1
          ? event.deltaY * 32
          : event.deltaMode === 2
            ? event.deltaY * 320
            : event.deltaY;
      if (!Number.isFinite(rawDy) || Math.abs(rawDy) < 0.01) return;
      event.preventDefault();
      const clampedDy = Math.max(-240, Math.min(240, rawDy));
      const factor = Math.pow(1.0015, clampedDy);
      if (isSharedWorld) {
        setOperatorModified(true);
        pendingDeltaRef.current.zoom_factor *= factor;
        flushOperatorDelta(true);
      } else {
        sendChaseThrottled({
          ...chaseRef.current,
          zoom: chaseRef.current.zoom * factor,
        });
      }
    };
    el.addEventListener("wheel", onWheel, { passive: false });
    return () => el.removeEventListener("wheel", onWheel);
  }, [isChasePrimary, isSharedWorld, sid, hasBody, flushOperatorDelta, sendChaseThrottled]);

  function onStagePointerDown(e: ReactPointerEvent<HTMLElement>) {
    if (!isChasePrimary) return;
    if (e.button !== 0 && e.button !== 1 && e.button !== 2) return;
    if (
      (e.target as HTMLElement).closest(
        "button, [role='dialog'], .stage-floating-bar, .stage-pip-dock, .stage-minimap-dock",
      )
    ) {
      return;
    }
    e.preventDefault();
    try {
      e.currentTarget.setPointerCapture(e.pointerId);
    } catch {
      // Ignore synthetic or non-capturable pointer events
    }
    setDragging(true);
    const mode: "orbit" | "pan" =
      isSharedWorld && (e.button === 2 || e.button === 1 || e.shiftKey) ? "pan" : "orbit";
    dragStateRef.current = {
      mode,
      lastX: e.clientX,
      lastY: e.clientY,
      startX: e.clientX,
      startY: e.clientY,
      view: { ...chaseRef.current },
    };
    if (isSharedWorld && worldUrl && worldOnline) {
      setOperatorInteraction(worldUrl, true).catch(() => {});
    }
  }

  function onStagePointerMove(e: ReactPointerEvent<HTMLElement>) {
    const st = dragStateRef.current;
    if (!st) return;
    if (e.buttons === 0) {
      onStagePointerUp(e);
      return;
    }
    const rawStepX = e.clientX - st.lastX;
    const rawStepY = e.clientY - st.lastY;
    st.lastX = e.clientX;
    st.lastY = e.clientY;
    // Guard against single-frame pointer-capture warp spikes
    const stepX = Math.max(-120, Math.min(120, rawStepX));
    const stepY = Math.max(-120, Math.min(120, rawStepY));

    if (isSharedWorld) {
      setOperatorModified(true);
      if (st.mode === "pan") {
        // Cursor-anchored ground-plane pan in camera basis (scaled by live distance on backend)
        pendingDeltaRef.current.pan_right_m -= stepX * 0.0045;
        pendingDeltaRef.current.pan_forward_m += stepY * 0.0045;
        setAutoFollow(false);
      } else {
        pendingDeltaRef.current.delta_yaw -= stepX * 0.45;
        pendingDeltaRef.current.delta_pitch -= stepY * 0.35;
      }
      flushOperatorDelta(false);
      return;
    }

    const dx = e.clientX - st.startX;
    const dy = e.clientY - st.startY;
    sendChaseThrottled({
      zoom: st.view.zoom,
      yaw: st.view.yaw + dx * 0.45,
      pitch: st.view.pitch - dy * 0.35,
    });
  }

  function onStagePointerUp(e: ReactPointerEvent<HTMLElement>) {
    if (!dragStateRef.current) return;
    dragStateRef.current = null;
    setDragging(false);
    if (e.currentTarget.hasPointerCapture(e.pointerId)) {
      e.currentTarget.releasePointerCapture(e.pointerId);
    }
    if (isSharedWorld) {
      flushOperatorDelta(true);
      if (worldUrl && worldOnline) {
        setOperatorInteraction(worldUrl, false).catch(() => {});
      }
    }
  }

  function onStageDoubleClick(e: ReactMouseEvent<HTMLElement>) {
    if (!isChasePrimary) return;
    if (
      (e.target as HTMLElement).closest(
        "button, [role='dialog'], .stage-floating-bar, .stage-pip-dock, .stage-minimap-dock",
      )
    ) {
      return;
    }
    sendOperatorAction({ reset: true });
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

  const isDefaultChase = isSharedWorld
    ? autoFollow && !operatorModified
    : Math.abs(chase.zoom - DEFAULT_CHASE_VIEW.zoom) < 0.01 &&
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
      onDoubleClick={onStageDoubleClick}
      onContextMenu={(e) => {
        if (isChasePrimary && isSharedWorld) e.preventDefault();
      }}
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

      {/* Top-Left Unambiguous Ownership Badge */}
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

      {/* Top-Right Auto-Follow + Chase Presets + Cameras Popover */}
      <div className="stage-floating-bar stage-controls-tr">
        {isChasePrimary && (
          <div className="stage-chase-presets" role="group" aria-label={t("Chase camera presets")}>
            {isSharedWorld && (
              <button
                type="button"
                className={`nerv-control stage-pill-btn stage-follow-btn ${
                  autoFollow ? "stage-follow-btn-on" : ""
                }`}
                aria-pressed={autoFollow}
                onClick={() => sendOperatorAction({ follow: !autoFollow })}
                title={
                  autoFollow
                    ? t("Auto-tracking robot position (click to inspect freely)")
                    : t("Free inspect mode (click to auto-track robot)")
                }
              >
                <NavigationIcon name="target" className="h-3.5 w-3.5" />
                <span>{autoFollow ? t("Auto-Follow") : t("Free View")}</span>
              </button>
            )}
            <button
              type="button"
              className="nerv-control stage-pill-btn"
              onClick={() => sendOperatorAction({ preset: "behind" })}
              title={t("Behind view")}
            >
              {t("Behind")}
            </button>
            <button
              type="button"
              className="nerv-control stage-pill-btn"
              onClick={() => sendOperatorAction({ preset: "top" })}
              title={t("Top-down view")}
            >
              {t("Top")}
            </button>
            <button
              type="button"
              className="nerv-control stage-pill-btn"
              onClick={() => sendOperatorAction({ preset: "side" })}
              title={t("Side view")}
            >
              {t("Side")}
            </button>
            <button
              type="button"
              className="nerv-control stage-pill-btn"
              disabled={isDefaultChase}
              onClick={() => sendOperatorAction({ reset: true })}
              title={t("Reset camera")}
            >
              ⟲ {t("Reset")}
            </button>
          </div>
        )}

        {session?.mode === "sim" && worldOnline && (
          <RenderingQualityMenu
            variant="stage"
            worldUrl={isSharedWorld ? worldUrl : undefined}
            liveView={operatorView}
            onViewUpdated={(view) => setOperatorViewState(view)}
          />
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
                    void loadPerception({ images: true, fresh: true });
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
        <div
          className={`stage-chase-hint ${sharedWorld && worldOnline ? "stage-chase-hint-with-map" : ""}`}
          aria-hidden="true"
        >
          {isSharedWorld
            ? t("Drag to orbit · Right-drag to pan · Scroll to zoom · Double-click to reset")
            : t("Drag to orbit · Scroll to zoom")}
        </div>
      )}

      {/* Multi-Robot 2D Tactical Minimap (auto-expanded when >= 2 robots; toggleable for 1 robot) */}
      {sharedWorld && worldOnline && project && (
        <WorldMinimap
          inactive={inactive}
          sharedWorld={sharedWorld}
          activeProjectId={project.id}
          onSelectProject={onSelectProject}
        />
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

      {/* Bottom-Left Collapsible 4:3 PiP Strip (lightweight low-FPS feeds paused during drag) */}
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
                    {tile.snapshotUrl ? (
                      <SnapshotPollerFrame
                        url={tile.snapshotUrl}
                        label={tile.label}
                        paused={inactive || dragging}
                        nonce={nonce}
                      />
                    ) : (
                      <StreamFrame
                        tile={tile.pipStreamUrl ? { ...tile, streamUrl: tile.pipStreamUrl } : tile}
                        nonce={nonce}
                      />
                    )}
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
                  onClick={() => void loadPerception({ images: true, fresh: true })}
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
                      <img src={`data:${im.mime ?? im.mimeType ?? (im.b64.startsWith("/9j/") ? "image/jpeg" : "image/png")};base64,${im.b64}`} alt={im.name} />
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

/** Low-rate snapshot poller for single-node PiP thumbnails so they never starve the main viewport stream. */
function SnapshotPollerFrame({
  url,
  label,
  paused,
  nonce,
}: {
  url: string;
  label: string;
  paused: boolean;
  nonce: number;
}): ReactNode {
  const { t } = useI18n();
  const [blobUrl, setBlobUrl] = useState<string | null>(null);
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    let alive = true;
    let currentObjUrl: string | null = null;
    let inFlight = false;

    const fetchFrame = async () => {
      if (!alive || inFlight || paused || document.visibilityState !== "visible") return;
      inFlight = true;
      try {
        const res = await fetch(`${url}${url.includes("?") ? "&" : "?"}_t=${Date.now()}`, {
          cache: "no-store",
        });
        if (!res.ok) throw new Error("snapshot unavailable");
        const blob = await res.blob();
        if (!alive) return;
        const nextUrl = URL.createObjectURL(blob);
        if (currentObjUrl) URL.revokeObjectURL(currentObjUrl);
        currentObjUrl = nextUrl;
        setBlobUrl(nextUrl);
        setFailed(false);
      } catch {
        if (alive && !currentObjUrl) setFailed(true);
      } finally {
        inFlight = false;
      }
    };

    void fetchFrame();
    const timer = setInterval(() => void fetchFrame(), SINGLE_NODE_PIP_POLL_MS);
    return () => {
      alive = false;
      clearInterval(timer);
      if (currentObjUrl) URL.revokeObjectURL(currentObjUrl);
    };
  }, [url, paused, nonce]);

  if (blobUrl) {
    // eslint-disable-next-line @next/next/no-img-element
    return <img src={blobUrl} alt={label} draggable={false} className="stage-media-img" />;
  }
  return (
    <div className="stage-stream-fallback">
      <span>{failed ? t("Camera feed unavailable") : t("Waiting for camera stream…")}</span>
    </div>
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
