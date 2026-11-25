// Pure, zero-hardcoding helpers for Workbench camera filtering, telemetry extraction,
// schema-driven teleop controller detection, control mode resolution, and error localization.
// Kept strictly free of React/DOM dependencies so Node unit tests can import it directly.
import type { ChaseView, JsonSchema, SensorDecl, ToolSheetEntry } from "./api";
import type { ControlState } from "./projects";

// ---- Camera filtering & alias ownership (C4, BUG-6, C10) ------------------------------------

export const CAMERA_SENSOR_PREFIX = "camera:";

/** Strictly true only for camera MJPEG sensors (`camera:*`); excludes `lidar:*`, `imu:*`, `range:*`, etc. */
export function isCameraSensor(name: string): boolean {
  return typeof name === "string" && name.startsWith(CAMERA_SENSOR_PREFIX) && name.length > CAMERA_SENSOR_PREFIX.length;
}

/** Filter any sensor list (sim world or real body) strictly to unique `camera:*` stream identifiers. */
export function filterCameraSensors(sensors: readonly string[] | null | undefined): string[] {
  if (!Array.isArray(sensors)) return [];
  const seen = new Set<string>();
  const out: string[] = [];
  for (const raw of sensors) {
    if (typeof raw !== "string") continue;
    const name = raw.trim();
    if (!isCameraSensor(name) || seen.has(name)) continue;
    seen.add(name);
    out.push(name);
  }
  return out;
}

/**
 * Build the complete set of robot-owned camera identifiers containing BOTH:
 * - `sensor.name` (e.g. `camera:front`, `camera:head`)
 * - `camera:${sensor.camera.replace(/^camera:/, "")}` (e.g. `camera:front_camera`)
 */
export function buildRobotCameraSet(robotSensors: readonly SensorDecl[] | null | undefined): Set<string> {
  const out = new Set<string>();
  if (!Array.isArray(robotSensors)) return out;
  for (const sensor of robotSensors) {
    if (!sensor) continue;
    const name = typeof sensor.name === "string" ? sensor.name.trim() : "";
    const camera = typeof sensor.camera === "string" ? sensor.camera.trim() : "";
    if (name && (isCameraSensor(name) || camera)) {
      out.add(name);
    }
    if (camera) {
      out.add(`${CAMERA_SENSOR_PREFIX}${camera.replace(/^camera:/, "")}`);
    }
  }
  return out;
}

/** True when a camera stream belongs to the robot's own onboard observation sensors. */
export function isRobotOwnedCamera(sensorName: string, robotCameraSet: ReadonlySet<string>): boolean {
  if (!sensorName) return false;
  if (robotCameraSet.has(sensorName)) return true;
  const normalized = `${CAMERA_SENSOR_PREFIX}${sensorName.replace(/^camera:/, "")}`;
  return robotCameraSet.has(normalized);
}

/** Order cameras with robot-owned cameras first (following profile declaration order), then ambient cameras. */
export function orderCameraSensors(
  sensors: readonly string[],
  robotSensors: readonly SensorDecl[] | null | undefined,
): string[] {
  const filtered = filterCameraSensors(sensors);
  const ownedSet = buildRobotCameraSet(robotSensors);
  const rankMap = new Map<string, number>();
  (robotSensors ?? []).forEach((s, idx) => {
    if (s.name && (isCameraSensor(s.name) || s.camera)) rankMap.set(s.name, idx);
    if (s.camera) rankMap.set(`${CAMERA_SENSOR_PREFIX}${s.camera.replace(/^camera:/, "")}`, idx);
  });
  return [...filtered].sort((a, b) => {
    const aOwned = isRobotOwnedCamera(a, ownedSet);
    const bOwned = isRobotOwnedCamera(b, ownedSet);
    if (aOwned && !bOwned) return -1;
    if (!aOwned && bOwned) return 1;
    const ra = rankMap.get(a) ?? Number.MAX_SAFE_INTEGER;
    const rb = rankMap.get(b) ?? Number.MAX_SAFE_INTEGER;
    return ra - rb;
  });
}

// ---- Chase view helpers (C3) ----------------------------------------------------------------

export const CHASE_PRESETS: Record<"behind" | "top" | "side", ChaseView> = {
  behind: { zoom: 1, yaw: 0, pitch: 0 },
  top: { zoom: 1.35, yaw: 0, pitch: -68 },
  side: { zoom: 1.15, yaw: 90, pitch: -12 },
};

export function clampChaseView(view: ChaseView): ChaseView {
  const zoom = Math.min(4, Math.max(0.4, Number.isFinite(view.zoom) ? view.zoom : 1));
  const rawYaw = Number.isFinite(view.yaw) ? view.yaw : 0;
  const yaw = ((rawYaw % 360) + 360) % 360;
  const pitch = Math.min(20, Math.max(-85, Number.isFinite(view.pitch) ? view.pitch : 0));
  return {
    zoom: Math.round(zoom * 1000) / 1000,
    yaw: Math.round(yaw * 10) / 10,
    pitch: Math.round(pitch * 10) / 10,
  };
}

// ---- Telemetry state extraction (100% key-driven from perc.state) ---------------------------

export type LidarSeverity = "safe" | "caution" | "brake" | "unknown";

export type LidarSectorPoint = {
  centerDeg: number;
  minM: number | null;
  validRays: number;
  severity: LidarSeverity;
};

export type TelemetryLidar = {
  sectors: LidarSectorPoint[];
  frontM: number | null;
  minM: number | null;
  brakeAlert: boolean;
};

export type TelemetryOdometry = {
  vx: number | null;
  vy: number | null;
  vz: number | null;
  wz: number | null;
};

export type TelemetryClearance = {
  frontConeM: number | null;
  minClearanceM: number | null;
  headingDeg: number | null;
};

export type TelemetryJoint = {
  name: string;
  deg: number;
  limits?: [number, number];
};

export type TelemetryImu = {
  active: boolean;
  tiltDeg: number | null;
  angVelNorm: number | null;
};

export type TelemetrySnapshot = {
  lidar: TelemetryLidar | null;
  odometry: TelemetryOdometry | null;
  clearance: TelemetryClearance | null;
  joints: TelemetryJoint[];
  gripperPercent: number | null;
  imu: TelemetryImu | null;
  rangeDownM: number | null;
  held: boolean;
  fallen: boolean;
  holdReason: string;
  hasData: boolean;
};

function finiteNum(v: unknown): number | null {
  return typeof v === "number" && Number.isFinite(v) ? v : null;
}

export function classifyLidarDistance(distM: number | null): LidarSeverity {
  if (distM === null || !Number.isFinite(distM)) return "unknown";
  if (distM < 0.35) return "brake";
  if (distM <= 1.0) return "caution";
  return "safe";
}

export function extractTelemetry(state: Record<string, unknown> | null | undefined): TelemetrySnapshot {
  const empty: TelemetrySnapshot = {
    lidar: null,
    odometry: null,
    clearance: null,
    joints: [],
    gripperPercent: null,
    imu: null,
    rangeDownM: null,
    held: false,
    fallen: false,
    holdReason: "",
    hasData: false,
  };
  if (!state || typeof state !== "object") return empty;

  // 1. LiDAR 12-sector summary
  let lidar: TelemetryLidar | null = null;
  const rawLidar = state.lidar as Record<string, unknown> | null | undefined;
  if (rawLidar && typeof rawLidar === "object" && !Array.isArray(rawLidar)) {
    const rawSectors = Array.isArray(rawLidar.sectors_12) ? rawLidar.sectors_12 : [];
    const sectors: LidarSectorPoint[] = rawSectors.map((item, idx) => {
      const rec = (item && typeof item === "object" ? item : {}) as Record<string, unknown>;
      const centerDeg = finiteNum(rec.center_deg) ?? idx * 30;
      const minM = finiteNum(rec.min_m);
      const validRays = finiteNum(rec.valid_rays) ?? 0;
      return { centerDeg, minM, validRays, severity: classifyLidarDistance(minM) };
    });
    const sectorMins = sectors.map((s) => s.minM).filter((v): v is number => v !== null);
    const frontM = finiteNum(rawLidar.front_m) ?? sectors.find((s) => s.centerDeg === 0)?.minM ?? null;
    const minM =
      finiteNum(rawLidar.overall_min_m) ??
      (sectorMins.length > 0 ? Math.min(...sectorMins) : null);
    if (sectors.length > 0 || frontM !== null || minM !== null) {
      lidar = {
        sectors,
        frontM,
        minM,
        brakeAlert: minM !== null && minM < 0.35,
      };
    }
  }

  // 2. Odometry
  let odometry: TelemetryOdometry | null = null;
  const rawOdom = state.odometry as Record<string, unknown> | null | undefined;
  if (rawOdom && typeof rawOdom === "object" && !Array.isArray(rawOdom)) {
    const vx = finiteNum(rawOdom.linear_vx_m_s) ?? finiteNum(rawOdom.vx);
    const vy = finiteNum(rawOdom.linear_vy_m_s) ?? finiteNum(rawOdom.vy);
    const vz = finiteNum(rawOdom.linear_vz_m_s) ?? finiteNum(rawOdom.vz);
    const wz = finiteNum(rawOdom.angular_wz_rad_s) ?? finiteNum(rawOdom.wz);
    if (vx !== null || vy !== null || vz !== null || wz !== null) {
      odometry = { vx, vy, vz, wz };
    }
  }

  // 3. Humanoid / legged clearance & heading
  let clearance: TelemetryClearance | null = null;
  const frontConeM = finiteNum(state.front_cone_m);
  const headingDeg = finiteNum(state.heading_deg);
  let minClearanceM: number | null = null;
  if (typeof state.clearance_m === "number" && Number.isFinite(state.clearance_m)) {
    minClearanceM = state.clearance_m;
  } else if (state.clearance_m && typeof state.clearance_m === "object" && !Array.isArray(state.clearance_m)) {
    const vals = Object.values(state.clearance_m as Record<string, unknown>).filter(
      (v): v is number => typeof v === "number" && Number.isFinite(v),
    );
    if (vals.length > 0) minClearanceM = Math.min(...vals);
  }
  if (frontConeM !== null || minClearanceM !== null || headingDeg !== null) {
    clearance = { frontConeM, minClearanceM, headingDeg };
  }

  // 4. Joints: `joints_deg` (+ `limits_deg`) OR ROS 2 `joint_states.positions_rad` (rad -> deg)
  const joints: TelemetryJoint[] = [];
  const rawLimits = (
    state.limits_deg && typeof state.limits_deg === "object" && !Array.isArray(state.limits_deg)
      ? state.limits_deg
      : {}
  ) as Record<string, unknown>;

  if (state.joints_deg && typeof state.joints_deg === "object" && !Array.isArray(state.joints_deg)) {
    for (const [name, rawVal] of Object.entries(state.joints_deg as Record<string, unknown>)) {
      const deg = finiteNum(rawVal);
      if (deg === null) continue;
      const lim = rawLimits[name];
      const limits: [number, number] | undefined =
        Array.isArray(lim) && lim.length === 2 && finiteNum(lim[0]) !== null && finiteNum(lim[1]) !== null
          ? [Number(lim[0]), Number(lim[1])]
          : undefined;
      joints.push({ name, deg: Math.round(deg * 10) / 10, limits });
    }
  } else if (state.joint_states && typeof state.joint_states === "object" && !Array.isArray(state.joint_states)) {
    const js = state.joint_states as Record<string, unknown>;
    const names = Array.isArray(js.names) ? js.names : [];
    const posRad = Array.isArray(js.positions_rad) ? js.positions_rad : [];
    const count = Math.min(names.length, posRad.length);
    for (let i = 0; i < count; i++) {
      const name = typeof names[i] === "string" ? names[i] : `j${i}`;
      const rad = finiteNum(posRad[i]);
      if (rad === null) continue;
      const deg = Math.round(((rad * 180) / Math.PI) * 10) / 10;
      joints.push({ name, deg });
    }
  }

  const gripperPercent = finiteNum(state.gripper_percent);

  // 5. IMU
  let imu: TelemetryImu | null = null;
  const rawImu = state.imu as Record<string, unknown> | null | undefined;
  if (rawImu && typeof rawImu === "object" && !Array.isArray(rawImu)) {
    let tiltDeg: number | null = null;
    const acc = rawImu.linear_acceleration_m_s2;
    if (Array.isArray(acc) && acc.length >= 3) {
      const ax = finiteNum(acc[0]);
      const ay = finiteNum(acc[1]);
      const az = finiteNum(acc[2]);
      if (ax !== null && ay !== null && az !== null) {
        const norm = Math.hypot(ax, ay, az);
        if (norm > 0.1) {
          const cos = Math.min(1, Math.max(-1, Math.abs(az) / norm));
          tiltDeg = Math.round(((Math.acos(cos) * 180) / Math.PI) * 10) / 10;
        }
      }
    }
    let angVelNorm: number | null = null;
    const gyro = rawImu.angular_velocity_rad_s;
    if (Array.isArray(gyro) && gyro.length >= 3) {
      const wx = finiteNum(gyro[0]);
      const wy = finiteNum(gyro[1]);
      const wz = finiteNum(gyro[2]);
      if (wx !== null && wy !== null && wz !== null) {
        angVelNorm = Math.round(Math.hypot(wx, wy, wz) * 100) / 100;
      }
    }
    imu = { active: true, tiltDeg, angVelNorm };
  }

  // 6. Downward rangefinder (if present in state)
  let rangeDownM: number | null = null;
  const rawRange = state.range_down as Record<string, unknown> | null | undefined;
  if (rawRange && typeof rawRange === "object" && !Array.isArray(rawRange)) {
    rangeDownM = finiteNum(rawRange.range_m);
  }

  const held = state.held === true;
  const fallen = state.fallen === true;
  const holdReason = typeof state.hold_reason === "string" ? state.hold_reason : "";

  const hasData = Boolean(
    lidar ||
      odometry ||
      clearance ||
      joints.length > 0 ||
      gripperPercent !== null ||
      imu ||
      rangeDownM !== null ||
      held ||
      fallen ||
      Object.keys(state).length > 0,
  );

  return {
    lidar,
    odometry,
    clearance,
    joints,
    gripperPercent,
    imu,
    rangeDownM,
    held,
    fallen,
    holdReason,
    hasData,
  };
}

// ---- Schema-driven primary controller detection (zero robot hardcoding!) --------------------

export type DriveDirection =
  | "forward"
  | "backward"
  | "left"
  | "right"
  | "turn_left"
  | "turn_right"
  | "stop";

export type DriveVelocitySpec = {
  tool: ToolSheetEntry;
  minVx: number;
  maxVx: number;
  minVy: number;
  maxVy: number;
  minWz: number;
  maxWz: number;
  minDuration: number;
  maxDuration: number;
  defaultDuration: number;
  canStrafe: boolean;
  hasVyField: boolean;
  hasDurationField: boolean;
};

export type StrideAxisSpec = {
  key: string;
  min: number;
  max: number;
  defaultVal: number;
  presets: number[];
};

export type StrideSpec = {
  forward: StrideAxisSpec;
  left: StrideAxisSpec;
  right: StrideAxisSpec;
};

export type JointRackSpec = {
  moveJointsTool: ToolSheetEntry | null;
  nudgeTool: ToolSheetEntry | null;
  setGripperTool: ToolSheetEntry | null;
  durationMin: number;
  durationMax: number;
  durationDefault: number;
  nudgeStepDeg: number;
  gripperMin: number;
  gripperMax: number;
};

export type DetectedControllers = {
  driveVelocity: DriveVelocitySpec | null;
  stride: StrideSpec | null;
  jointRack: JointRackSpec | null;
  speechSkills: ToolSheetEntry[];
};

function numericBound(schema: JsonSchema | undefined, fallbackMin: number, fallbackMax: number): [number, number] {
  const min = typeof schema?.minimum === "number" && Number.isFinite(schema.minimum) ? schema.minimum : fallbackMin;
  const max = typeof schema?.maximum === "number" && Number.isFinite(schema.maximum) ? schema.maximum : fallbackMax;
  return [min, max];
}

function pickPresets(candidates: number[], min: number, max: number, def: number): number[] {
  const valid = candidates.filter((v) => v >= min && v <= max && v > 0);
  if (valid.length > 0) return valid;
  if (def >= min && def <= max && def > 0) return [def];
  return [Math.max(min, Math.min(max, max > 0 ? max : 1))];
}

function extractStrideAxis(tool: ToolSheetEntry, candidates: number[]): StrideAxisSpec | null {
  const props = tool.parameters?.properties ?? {};
  const key = Object.keys(props).find((k) => props[k]?.type === "number");
  if (!key) return null;
  const field = props[key];
  const min = typeof field.minimum === "number" ? field.minimum : 0;
  const max = typeof field.maximum === "number" ? field.maximum : Math.max(candidates[candidates.length - 1], 1);
  const rawDef = typeof field.default === "number" ? field.default : candidates[0];
  const defaultVal = Math.min(max, Math.max(min, rawDef));
  return {
    key,
    min,
    max,
    defaultVal,
    presets: pickPresets(candidates, min, max, defaultVal),
  };
}

export function detectControllers(tools: readonly ToolSheetEntry[] | null | undefined): DetectedControllers {
  const list = Array.isArray(tools) ? tools : [];
  const byName = (name: string) => list.find((item) => item.name === name) ?? null;

  // 1. Omnidirectional / Differential Drive Velocity pad
  let driveVelocity: DriveVelocitySpec | null = null;
  const dvTool = byName("drive_velocity");
  if (dvTool) {
    const props = dvTool.parameters?.properties ?? {};
    if (props.vx_m_s && props.wz_rad_s) {
      const [minVx, maxVx] = numericBound(props.vx_m_s, -0.3, 0.3);
      const hasVyField = Boolean(props.vy_m_s);
      const [minVy, maxVy] = hasVyField ? numericBound(props.vy_m_s, 0, 0) : [0, 0];
      const [minWz, maxWz] = numericBound(props.wz_rad_s, -1.0, 1.0);
      const hasDurationField = Boolean(props.duration_s);
      const [minDuration, maxDuration] = hasDurationField
        ? numericBound(props.duration_s, 0.1, 10)
        : [0.1, 10];
      const defaultDuration = Math.min(maxDuration, Math.max(minDuration, 2.5));
      driveVelocity = {
        tool: dvTool,
        minVx,
        maxVx,
        minVy,
        maxVy,
        minWz,
        maxWz,
        minDuration,
        maxDuration,
        defaultDuration,
        canStrafe: hasVyField && maxVy > 0,
        hasVyField,
        hasDurationField,
      };
    }
  }

  // 2. Stride pad (`move_forward` + `turn_left` + `turn_right`)
  let stride: StrideSpec | null = null;
  const fTool = byName("move_forward");
  const lTool = byName("turn_left");
  const rTool = byName("turn_right");
  if (fTool && lTool && rTool) {
    const forward = extractStrideAxis(fTool, [0.5, 1.0, 2.0]);
    const left = extractStrideAxis(lTool, [30, 45, 90]);
    const right = extractStrideAxis(rTool, [30, 45, 90]);
    if (forward && left && right) {
      stride = { forward, left, right };
    }
  }

  // 3. Joint & Gripper Rack (`move_joints` / `set_gripper`)
  const moveJointsTool = byName("move_joints");
  const nudgeTool = byName("nudge");
  const setGripperTool = byName("set_gripper");
  let jointRack: JointRackSpec | null = null;
  if (moveJointsTool || setGripperTool) {
    const durProp = moveJointsTool?.parameters?.properties?.duration_s;
    const [durationMin, durationMax] = numericBound(durProp, 0.3, 10);
    const rawDurDef = typeof durProp?.default === "number" ? durProp.default : 2.0;
    const durationDefault = Math.min(durationMax, Math.max(durationMin, rawDurDef));

    const deltaProp = nudgeTool?.parameters?.properties?.delta_deg;
    const maxDelta = typeof deltaProp?.maximum === "number" ? deltaProp.maximum : 30;
    const nudgeStepDeg = Math.min(10, Math.max(1, maxDelta));

    const pctProp = setGripperTool?.parameters?.properties?.percent;
    const [gripperMin, gripperMax] = numericBound(pctProp, 0, 100);

    jointRack = {
      moveJointsTool,
      nudgeTool,
      setGripperTool,
      durationMin,
      durationMax,
      durationDefault,
      nudgeStepDeg,
      gripperMin,
      gripperMax,
    };
  }

  // 4. Skills declaring `x-speech-aliases`
  const speechSkills = list.filter(
    (item) =>
      Boolean(item.parameters?.properties?.task?.["x-nerv-task-goal"]) &&
      Boolean(item.parameters?.properties?.task?.["x-speech-aliases"]),
  );

  return { driveVelocity, stride, jointRack, speechSkills };
}

function clampRound(val: number, min: number, max: number): number {
  const clamped = Math.min(max, Math.max(min, val));
  return Math.round(clamped * 1000) / 1000;
}

/** Build bounded `drive_velocity` arguments clamped strictly within the Runtime JSON Schema. */
export function computeDriveArgs(
  spec: DriveVelocitySpec,
  direction: DriveDirection,
  speedScale: number,
): Record<string, number> {
  const scale = Math.min(1, Math.max(0.25, Number.isFinite(speedScale) ? speedScale : 0.6));
  let vx = 0;
  let vy = 0;
  let wz = 0;

  switch (direction) {
    case "forward":
      vx = spec.maxVx * scale;
      break;
    case "backward":
      vx = spec.minVx * scale;
      break;
    case "left":
      if (spec.canStrafe) vy = spec.maxVy * scale;
      else wz = spec.maxWz * scale;
      break;
    case "right":
      if (spec.canStrafe) vy = spec.minVy * scale;
      else wz = spec.minWz * scale;
      break;
    case "turn_left":
      wz = spec.maxWz * scale;
      break;
    case "turn_right":
      wz = spec.minWz * scale;
      break;
    case "stop":
      break;
  }

  const args: Record<string, number> = {
    vx_m_s: clampRound(vx, spec.minVx, spec.maxVx),
    wz_rad_s: clampRound(wz, spec.minWz, spec.maxWz),
  };
  if (spec.hasVyField) {
    args.vy_m_s = clampRound(vy, spec.minVy, spec.maxVy);
  }
  if (spec.hasDurationField) {
    args.duration_s = clampRound(spec.defaultDuration, spec.minDuration, spec.maxDuration);
  }
  return args;
}

// ---- Control mode & liveness helpers --------------------------------------------------------

export type ControlMode = "observe" | "manual" | "agent";

/** Derive canonical 3-state control mode directly from backend armed state & control lease. */
export function resolveControlMode(armed: boolean, control: ControlState | null | undefined): ControlMode {
  if (armed && control?.accepting && control?.owner_id) return "agent";
  if (armed) return "manual";
  return "observe";
}

export function formatSupervisionStatus(
  control: ControlState | null | undefined,
  nowMs: number,
  t: (key: string, vars?: Record<string, string | number>) => string,
): { tone: "live" | "warn" | "neutral"; label: string } {
  if (control?.supervision_state === "confirmed") {
    const ackAt = control.last_acknowledged_at ?? control.supervision?.acknowledged_at;
    const ageSec =
      typeof ackAt === "number" && Number.isFinite(ackAt)
        ? Math.max(0, Math.round(nowMs / 1000 - ackAt))
        : 0;
    return {
      tone: "live",
      label: t("Agent watching · {seconds}s ago", { seconds: ageSec }),
    };
  }
  if (control?.supervision_state === "expired") {
    return {
      tone: "warn",
      label: t("Supervision expired"),
    };
  }
  return {
    tone: "neutral",
    label: t("Waiting for Agent observation"),
  };
}

// ---- Error localization helper (no raw English dumps for known backend codes) ---------------

export function localizeError(
  err: unknown,
  t: (key: string, vars?: Record<string, string | number>) => string,
): string {
  const code =
    err && typeof err === "object" && typeof (err as { code?: unknown }).code === "string"
      ? (err as { code: string }).code
      : "";
  if (code === "single_active_world_conflict") {
    return t("Another instance of this simulation scene is already running. Stop it or switch to it first.");
  }
  if (code === "hardware_connect_required") {
    return t("Connect and verify the physical robot before launching a Real World run.");
  }
  const raw = err instanceof Error ? err.message : typeof err === "string" ? err : "";
  if (!raw) return t("Operation failed");
  const translated = t(raw);
  if (translated !== raw) return translated;
  if (raw.includes("Confirm device disconnect before another preparation")) {
    return t("Previous disconnect was not confirmed. Retry safe disconnect before reconnecting.");
  }
  if (raw.includes("Device disconnect is unconfirmed")) {
    return t("Device disconnect was not confirmed. Check power and connection, then retry.");
  }
  if (raw.includes("End the previous Run before reconnecting")) {
    return t("End the previous run before reconnecting the device.");
  }
  if (raw.includes("Registered device is already attached to another Robot")) {
    return t("This physical robot is already attached to another active project.");
  }
  return raw;
}
