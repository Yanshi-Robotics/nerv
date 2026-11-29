"use client";
import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type MouseEvent as ReactMouseEvent,
} from "react";
import {
  getWorldMap,
  getWorldPoses,
  type WorldMapBox,
  type WorldMapData,
  type WorldRobotPose,
} from "@/lib/api";
import type { WorldInstance } from "@/lib/projects";
import { useI18n } from "@/lib/i18n";
import NavigationIcon from "./NavigationIcon";

const MINIMAP_POLL_MS = 250;
const CANVAS_W = 224;
const CANVAS_H = 164;
const PAD_PX = 14;
const ROBOT_PALETTE = ["#10b981", "#38bdf8", "#f59e0b", "#a78bfa", "#fb7185", "#2dd4bf"];

type ProjectedRobot = {
  pose: WorldRobotPose;
  cx: number;
  cy: number;
  color: string;
  isActive: boolean;
};

function shortLabel(name: string, index: number): string {
  const trimmed = name.trim();
  if (!trimmed) return `R${index + 1}`;
  if (trimmed.length <= 12) return trimmed;
  return `${trimmed.slice(0, 11)}…`;
}

function filterFloorBoxes(
  boxes: readonly WorldMapBox[],
  bounds: [number, number, number, number],
  focusZ: number,
): WorldMapBox[] {
  const totalArea = Math.max(1, (bounds[2] - bounds[0]) * (bounds[3] - bounds[1]));
  const zLow = focusZ - 0.15;
  const zHigh = focusZ + 2.0;
  const out: WorldMapBox[] = [];
  for (const box of boxes) {
    const [x0, y0, z0] = box.min;
    const [x1, y1, z1] = box.max;
    const h = z1 - z0;
    const area = (x1 - x0) * (y1 - y0);
    // Exclude ceilings, floor slabs, and giant ground planes so room walls & obstacles stand out.
    if (z0 > zHigh || z1 < zLow) continue;
    if (h < 0.12 && area > totalArea * 0.15) continue;
    if (z0 > focusZ + 1.65) continue;
    if (area > totalArea * 0.45) continue;
    out.push(box);
  }
  return out;
}

export default function WorldMinimap({
  inactive = false,
  sharedWorld,
  activeProjectId,
  onSelectProject,
}: {
  inactive?: boolean;
  sharedWorld: WorldInstance;
  activeProjectId: string;
  onSelectProject?: (projectId: string) => void;
}) {
  const { t } = useI18n();
  const multiRobot = sharedWorld.roster.length >= 2;
  const [expanded, setExpanded] = useState(multiRobot);
  const [mapData, setMapData] = useState<WorldMapData | null>(null);
  const [poses, setPoses] = useState<WorldRobotPose[]>([]);
  const [hoveredRid, setHoveredRid] = useState<string | null>(null);
  const canvasRef = useRef<HTMLCanvasElement | null>(null);
  const projectedRef = useRef<ProjectedRobot[]>([]);
  const prevCountRef = useRef(sharedWorld.roster.length);

  // Automatically expand the minimap as soon as a second robot joins the shared world.
  useEffect(() => {
    const count = sharedWorld.roster.length;
    if (count >= 2 && prevCountRef.current < 2) {
      setExpanded(true);
    }
    prevCountRef.current = count;
  }, [sharedWorld.roster.length]);

  // Fetch static architectural floorplan geometry once per topology revision.
  useEffect(() => {
    if (inactive || !expanded) return;
    let alive = true;
    getWorldMap(sharedWorld.world_instance_id)
      .then((data) => {
        if (!alive) return;
        setMapData(data);
        if (data.robots.length > 0) setPoses(data.robots);
      })
      .catch(() => {});
    return () => {
      alive = false;
    };
  }, [inactive, expanded, sharedWorld.world_instance_id, sharedWorld.topology_revision]);

  // Poll lightweight live robot poses at 4 Hz (pure JSON, zero rendering).
  useEffect(() => {
    if (inactive || !expanded) return;
    let alive = true;
    let inFlight = false;
    const tick = async () => {
      if (!alive || inFlight || document.visibilityState !== "visible") return;
      inFlight = true;
      try {
        const res = await getWorldPoses(sharedWorld.world_instance_id);
        if (alive && Array.isArray(res.robots)) setPoses(res.robots);
      } catch {
        /* ignore transient poll error */
      } finally {
        inFlight = false;
      }
    };
    void tick();
    const timer = setInterval(() => void tick(), MINIMAP_POLL_MS);
    return () => {
      alive = false;
      clearInterval(timer);
    };
  }, [inactive, expanded, sharedWorld.world_instance_id]);

  const activePose = useMemo(
    () => poses.find((p) => p.project_id === activeProjectId) ?? poses[0] ?? null,
    [poses, activeProjectId],
  );

  const floorBoxes = useMemo(() => {
    if (!mapData) return [];
    const focusZ = activePose?.z ?? 0.5;
    return filterFloorBoxes(mapData.boxes, mapData.bounds, focusZ);
  }, [mapData, activePose?.z]);

  const colorFor = useCallback(
    (pose: WorldRobotPose, idx: number) => {
      if (pose.project_id === activeProjectId) return ROBOT_PALETTE[0];
      return ROBOT_PALETTE[(idx % (ROBOT_PALETTE.length - 1)) + 1];
    },
    [activeProjectId],
  );

  // Render crisp high-DPI 2D floorplan + all robot positions & headings.
  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas || !expanded) return;
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    if (canvas.width !== CANVAS_W * dpr || canvas.height !== CANVAS_H * dpr) {
      canvas.width = CANVAS_W * dpr;
      canvas.height = CANVAS_H * dpr;
    }
    const ctx = canvas.getContext("2d");
    if (!ctx) return;

    ctx.save();
    ctx.scale(dpr, dpr);
    ctx.clearRect(0, 0, CANVAS_W, CANVAS_H);

    // Dark tactical slate backdrop (readable over both bright and dark 3D stages)
    ctx.fillStyle = "rgba(11, 15, 22, 0.92)";
    ctx.fillRect(0, 0, CANVAS_W, CANVAS_H);

    const bounds: [number, number, number, number] = mapData?.bounds ?? [-6, -6, 6, 6];
    let minX = bounds[0];
    let minY = bounds[1];
    let maxX = bounds[2];
    let maxY = bounds[3];
    for (const p of poses) {
      minX = Math.min(minX, p.x - 1);
      minY = Math.min(minY, p.y - 1);
      maxX = Math.max(maxX, p.x + 1);
      maxY = Math.max(maxY, p.y + 1);
    }

    const spanX = Math.max(1.5, maxX - minX);
    const spanY = Math.max(1.5, maxY - minY);
    const availW = CANVAS_W - PAD_PX * 2;
    const availH = CANVAS_H - PAD_PX * 2;
    const scale = Math.min(availW / spanX, availH / spanY);
    const offsetX = PAD_PX + (availW - spanX * scale) / 2;
    const offsetY = PAD_PX + (availH - spanY * scale) / 2;

    const toPx = (wx: number, wy: number): [number, number] => [
      offsetX + (wx - minX) * scale,
      CANVAS_H - (offsetY + (wy - minY) * scale),
    ];

    // Subtle 2m world coordinate grid
    ctx.strokeStyle = "rgba(148, 163, 184, 0.1)";
    ctx.lineWidth = 0.75;
    const stepM = spanX > 20 || spanY > 20 ? 4 : 2;
    for (let gx = Math.ceil(minX / stepM) * stepM; gx <= maxX; gx += stepM) {
      const [px] = toPx(gx, minY);
      ctx.beginPath();
      ctx.moveTo(px, 0);
      ctx.lineTo(px, CANVAS_H);
      ctx.stroke();
    }
    for (let gy = Math.ceil(minY / stepM) * stepM; gy <= maxY; gy += stepM) {
      const [, py] = toPx(minX, gy);
      ctx.beginPath();
      ctx.moveTo(0, py);
      ctx.lineTo(CANVAS_W, py);
      ctx.stroke();
    }

    // Architectural walls and obstacles on the active floor slice
    for (const box of floorBoxes) {
      const [x0, y0] = toPx(box.min[0], box.max[1]);
      const [x1, y1] = toPx(box.max[0], box.min[1]);
      const w = Math.max(1.2, x1 - x0);
      const h = Math.max(1.2, y1 - y0);
      const isWall = box.max[2] - box.min[2] > 1.5 || box.name.includes("wall") || box.name.includes("_w");
      ctx.fillStyle = isWall ? "rgba(148, 163, 184, 0.36)" : "rgba(100, 116, 139, 0.22)";
      ctx.strokeStyle = isWall ? "rgba(203, 213, 225, 0.45)" : "rgba(148, 163, 184, 0.22)";
      ctx.lineWidth = isWall ? 0.9 : 0.6;
      ctx.fillRect(x0, y0, w, h);
      ctx.strokeRect(x0, y0, w, h);
    }

    // Draw all robots with heading cone, active halo, and label
    const projected: ProjectedRobot[] = [];
    poses.forEach((pose, idx) => {
      const [cx, cy] = toPx(pose.x, pose.y);
      const isActive = pose.project_id === activeProjectId;
      const color = pose.fallen ? "#ef4444" : colorFor(pose, idx);
      projected.push({ pose, cx, cy, color, isActive });

      // Heading cone (world yaw_deg: 0 = +X right, +90 = +Y up -> canvas angle = -yaw_rad)
      const rad = (-pose.yaw_deg * Math.PI) / 180;
      const coneLen = isActive ? 20 : 14;
      const coneHalf = 0.42;
      ctx.beginPath();
      ctx.moveTo(cx, cy);
      ctx.arc(cx, cy, coneLen, rad - coneHalf, rad + coneHalf);
      ctx.closePath();
      ctx.fillStyle = isActive ? "rgba(16, 185, 129, 0.28)" : `${color}30`;
      ctx.fill();

      // Active or hovered outer halo
      if (isActive || hoveredRid === pose.robot_instance_id) {
        ctx.beginPath();
        ctx.arc(cx, cy, isActive ? 8.5 : 7.5, 0, Math.PI * 2);
        ctx.strokeStyle = color;
        ctx.lineWidth = isActive ? 1.8 : 1.2;
        ctx.stroke();
      }

      // Robot core dot
      ctx.beginPath();
      ctx.arc(cx, cy, isActive ? 4.8 : 4.0, 0, Math.PI * 2);
      ctx.fillStyle = color;
      ctx.fill();
      ctx.strokeStyle = "#0b0f16";
      ctx.lineWidth = 1.4;
      ctx.stroke();

      // Heading nose needle
      ctx.beginPath();
      ctx.moveTo(cx, cy);
      ctx.lineTo(cx + Math.cos(rad) * (isActive ? 9.5 : 7.5), cy + Math.sin(rad) * (isActive ? 9.5 : 7.5));
      ctx.strokeStyle = "#f8fafc";
      ctx.lineWidth = 1.4;
      ctx.stroke();

      // Crisp short index/name pill above dot
      const tag = poses.length > 1 ? `#${idx + 1}` : shortLabel(pose.project_name, idx);
      ctx.font = "600 9.5px ui-sans-serif, system-ui, sans-serif";
      const tw = ctx.measureText(tag).width;
      const lx = Math.max(4, Math.min(CANVAS_W - tw - 8, cx - tw / 2));
      const ly = Math.max(12, cy - 10);
      ctx.fillStyle = "rgba(11, 15, 22, 0.82)";
      ctx.fillRect(lx - 3, ly - 9, tw + 6, 11);
      ctx.fillStyle = isActive ? "#ecfdf5" : "#e2e8f0";
      ctx.fillText(tag, lx, ly);
    });
    projectedRef.current = projected;
    ctx.restore();
  }, [expanded, mapData, floorBoxes, poses, activeProjectId, hoveredRid, colorFor]);

  function findHit(e: ReactMouseEvent<HTMLCanvasElement>): ProjectedRobot | null {
    const rect = e.currentTarget.getBoundingClientRect();
    const x = ((e.clientX - rect.left) / rect.width) * CANVAS_W;
    const y = ((e.clientY - rect.top) / rect.height) * CANVAS_H;
    let best: ProjectedRobot | null = null;
    let bestDist = 18;
    for (const item of projectedRef.current) {
      const d = Math.hypot(item.cx - x, item.cy - y);
      if (d < bestDist) {
        best = item;
        bestDist = d;
      }
    }
    return best;
  }

  function handleCanvasClick(e: ReactMouseEvent<HTMLCanvasElement>) {
    e.stopPropagation();
    const hit = findHit(e);
    if (hit && hit.pose.project_id && hit.pose.project_id !== activeProjectId) {
      onSelectProject?.(hit.pose.project_id);
    }
  }

  function handleCanvasMove(e: ReactMouseEvent<HTMLCanvasElement>) {
    const hit = findHit(e);
    setHoveredRid(hit?.pose.robot_instance_id ?? null);
  }

  return (
    <div
      className="stage-minimap-dock"
      onPointerDown={(e) => e.stopPropagation()}
      onWheel={(e) => e.stopPropagation()}
    >
      {expanded ? (
        <div className="stage-minimap-card" role="region" aria-label={t("World map")}>
          <div className="stage-minimap-header">
            <span className="flex items-center gap-1.5 font-medium">
              <NavigationIcon name="map" className="h-3.5 w-3.5" />
              <span>{t("World Map")}</span>
              <span className="stage-minimap-count">
                {poses.length || sharedWorld.roster.length}
              </span>
            </span>
            <button
              type="button"
              className="nerv-control stage-minimap-close"
              onClick={() => setExpanded(false)}
              title={t("Hide map")}
              aria-label={t("Hide map")}
            >
              ✕
            </button>
          </div>

          <canvas
            ref={canvasRef}
            className="stage-minimap-canvas"
            style={{ width: CANVAS_W, height: CANVAS_H, cursor: hoveredRid ? "pointer" : "default" }}
            onClick={handleCanvasClick}
            onMouseMove={handleCanvasMove}
            onMouseLeave={() => setHoveredRid(null)}
          />

          {poses.length > 0 && (
            <div className="stage-minimap-legend" role="list" aria-label={t("Robots in world")}>
              {poses.map((pose, idx) => {
                const isActive = pose.project_id === activeProjectId;
                const color = pose.fallen ? "#ef4444" : colorFor(pose, idx);
                return (
                  <button
                    key={pose.robot_instance_id}
                    type="button"
                    role="listitem"
                    className={`stage-minimap-chip ${isActive ? "stage-minimap-chip-active" : ""}`}
                    title={
                      isActive
                        ? t("Currently viewing")
                        : t("Click to view {name} (does not transfer control)", {
                            name: pose.project_name || pose.robot_instance_id,
                          })
                    }
                    onClick={() => {
                      if (!isActive && pose.project_id) {
                        onSelectProject?.(pose.project_id);
                      }
                    }}
                  >
                    <span
                      className="stage-minimap-dot"
                      style={{ backgroundColor: color }}
                      aria-hidden="true"
                    />
                    <span className="truncate">
                      {poses.length > 1 ? `#${idx + 1} ` : ""}
                      {shortLabel(pose.project_name, idx)}
                    </span>
                    <span className="stage-minimap-coords">
                      {pose.x.toFixed(1)},{pose.y.toFixed(1)}
                    </span>
                  </button>
                );
              })}
            </div>
          )}
        </div>
      ) : (
        <button
          type="button"
          className="nerv-control stage-pill-btn stage-minimap-toggle"
          onClick={() => setExpanded(true)}
          title={t("Show world map")}
        >
          <NavigationIcon name="map" className="h-3.5 w-3.5" />
          <span>
            {t("World Map")} ({sharedWorld.roster.length})
          </span>
        </button>
      )}
    </div>
  );
}
