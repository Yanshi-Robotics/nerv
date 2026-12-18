// NERV/Operator HTTP + SSE client aligned with src/nerv/platform/server.py.
// Empty string NEXT_PUBLIC_API="" is intentional for static export served by `nerv serve`.
const BASE = process.env.NEXT_PUBLIC_API ?? "http://localhost:8170";

export async function storageApi(path: string, body?: Record<string, unknown>) {
  const response = await fetch(
    `${BASE}/api/storage/${path}`,
    body === undefined
      ? undefined
      : {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        },
  );
  const data = await response.json();
  if (!response.ok) {
    throw new Error(typeof data.detail === "string" ? data.detail : "Storage operation failed");
  }
  return data;
}

export const SIGNAL_LOG_SHOWN = Number(process.env.NEXT_PUBLIC_SIGNAL_LOG_SHOWN) || 300;
export const POLL_NODES_MS = Number(process.env.NEXT_PUBLIC_POLL_NODES_MS) || 3000;
export const POLL_PERCEIVE_MS = Number(process.env.NEXT_PUBLIC_POLL_PERCEIVE_MS) || 3000;
export const POLL_SESSION_LOGS_MS = Number(process.env.NEXT_PUBLIC_POLL_SESSION_LOGS_MS) || 2000;

export function localizedField(lang: string, en?: string | null, zh?: string | null): string {
  const isZh = lang.toLowerCase().startsWith("zh");
  if (isZh && zh && zh.trim()) return zh;
  return en || zh || "";
}

export function localizedList(lang: string, en?: string[], zh?: string[]): string[] {
  const isZh = lang.toLowerCase().startsWith("zh");
  if (isZh && zh && zh.length) return zh;
  return en?.length ? en : zh || [];
}

// ---- registry (bodies / worlds / tools) -------------------------------------------------
export type SensorDecl = {
  name: string;
  description: string;
  camera: string;
  width: number;
  height: number;
};

export type BusEndpoint = {
  provider?: string;
  enabled: boolean;
  kind: string;
  python: string;
  settings: Record<string, unknown>;
  verified: boolean;
};

export type BodyActionDecl = {
  name: string;
  kind: "primitive" | "skill";
  modes?: string[];
  description: string;
};

export type BodyPreview = {
  model?: string;
  view?: string;
  poster?: string;
  idle?: string;
};

export type BodySpec = {
  name: string;
  family: string;
  label: string;
  version: string;
  policy_robot?: string;
  policy_error?: string;
  managed_policy_id?: string;
  tagline?: string;
  tagline_zh?: string;
  description?: string;
  description_zh?: string;
  preview?: BodyPreview;
  actions?: BodyActionDecl[];
  sensors: SensorDecl[];
  skills: Record<string, { policy: string; description: string }>;
  actuators: Record<string, unknown>;
  buses: Record<string, BusEndpoint>;
  url: string;
  dir: string;
};

export type WorldControlSummary = {
  id?: string;
  label: string;
  label_zh?: string;
  description?: string;
  description_zh?: string;
  scope?: "live" | "rebuild" | "safety";
};

export type WorldGalleryItem = {
  image: string;
  caption: string;
  caption_zh?: string;
};

export type WorldSpec = {
  configuration?: { schema: PropertySchema };
  name: string;
  kind: "sim" | "real";
  label: string;
  label_zh?: string;
  description?: string;
  description_zh?: string;
  highlights?: string[];
  highlights_zh?: string[];
  controls_summary?: WorldControlSummary[];
  cover?: string;
  hero_video?: string;
  gallery?: WorldGalleryItem[];
  engine: string;
  max_robots?: number;
  effective_max_robots?: number;
  single_node?: boolean;
  supports_multi_robot?: boolean;
  explore?: string;
  explore_ready?: boolean;
  scene_profile?: string;
  required_capabilities?: string[];
  command?: string[];
  assets_root: string;
  supports: Record<string, string>;
  spawn: Record<string, unknown>;
  ambient: SensorDecl[];
  physics: Record<string, unknown>;
  url: string;
  dir: string;
};

export type ToolSpec = {
  name: string;
  label: string;
  module: string;
  python: string;
  url: string;
  dir: string;
};

export type MatrixCell = { world: string; body: string; ok: boolean; reason: string };

export type Registry = {
  bodies: BodySpec[];
  worlds: WorldSpec[];
  agent_tools: ToolSpec[];
  matrix: MatrixCell[];
  asset_errors?: Record<string, string>;
  official_policies?: string[];
};

export async function getRegistry(): Promise<Registry> {
  const r = await fetch(`${BASE}/api/registry`);
  if (!r.ok) throw new ApiError(await detailOf(r), r.status);
  return (await r.json()) as Registry;
}

// ---- status -----------------------------------------------------------------------------
export type StatusInfo = {
  version: string;
  mode?: "dev" | "release";
  nodes: number;
  data_root: string;
};

export async function getStatus(): Promise<StatusInfo> {
  const r = await fetch(`${BASE}/api/status`);
  if (!r.ok) throw new ApiError(await detailOf(r), r.status);
  return (await r.json()) as StatusInfo;
}

// ---- nodes (control plane) --------------------------------------------------------------
export type TrustState = "unknown" | "changed" | "trusted" | "offline";
export type NodeTrust = { state: TrustState; reason: string; changes?: string[] };
export type NodeKind = "body" | "world" | "tool";
export type NodeInfo = {
  key: string;
  kind: NodeKind;
  url: string;
  bus_url: string;
  alive: boolean;
  attached: boolean;
  local_simulation?: boolean;
  log: string;
  python: string;
  meta: Record<string, unknown>;
  online?: boolean;
  trust?: NodeTrust;
  robot_actions?: string[];
  agent_tools?: string[];
  family?: string;
  sensors?: string[];
};

export type ManifestTool = { name: string; kind: string; description: string; parameters: unknown };
export type NodeManifest = {
  hash: string;
  key: string;
  url: string;
  manifest: { url: string; guidance: string; tools: ManifestTool[] };
  trust: NodeTrust;
  family: string;
  sensors: string[];
};

const nodePath = (key: string) => `${BASE}/api/nodes/${encodeURI(key)}`;

export async function stopSimulation(node: NodeInfo, sessionId?: string): Promise<void> {
  const r = await fetch(`${nodePath(node.key)}/stop-simulation`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      expected_world: node.meta.world,
      expected_epoch: node.meta.epoch,
      session_id: sessionId,
    }),
  });
  if (!r.ok) throw new ApiError(await detailOf(r), r.status);
}

export async function getNodes(): Promise<NodeInfo[]> {
  const r = await fetch(`${BASE}/api/nodes`);
  if (!r.ok) throw new ApiError(await detailOf(r), r.status);
  return (await r.json()) as NodeInfo[];
}

export async function getNodeManifest(key: string): Promise<NodeManifest> {
  const r = await fetch(`${nodePath(key)}/manifest`);
  if (!r.ok) throw new ApiError(await detailOf(r), r.status);
  return (await r.json()) as NodeManifest;
}

export async function approveNode(
  key: string,
  expectedHash: string,
): Promise<{ ok: boolean; hash: string }> {
  const r = await fetch(`${nodePath(key)}/approve`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ expected_hash: expectedHash }),
  });
  if (!r.ok) throw new ApiError(await detailOf(r), r.status);
  return await r.json();
}

export async function refreshNode(key: string): Promise<{ ok: boolean }> {
  const r = await fetch(`${nodePath(key)}/refresh`, { method: "POST" });
  if (!r.ok) throw new ApiError(await detailOf(r), r.status);
  return await r.json();
}

export async function getNodeStatus(key: string): Promise<Record<string, unknown>> {
  const r = await fetch(`${nodePath(key)}/status`);
  if (!r.ok) throw new ApiError(await detailOf(r), r.status);
  return await r.json();
}

// ---- sessions ---------------------------------------------------------------------------
export type SessionStatus = "active" | "frozen" | "reconnect_required";
export type SessionSummary = {
  robot_profile?: string;
  brain_instance_id?: string;
  robot_instance_id?: string;
  world_instance_id?: string;
  project_id?: string;
  control_scheme?: string;
  control_scheme_revision?: number;
  id: string;
  brain: string;
  body: string | null;
  world: string | null;
  status: SessionStatus;
  mode: "sim" | "real";
  binding: string;
  created_at: string;
  title: string;
  sensors: string[];
  agent_tools: string[];
  armed: boolean;
  epoch: string;
  core_task: string;
  notes: string[];
};

export class ApiError extends Error {
  status: number;
  code?: string;
  payload?: Record<string, unknown>;
  constructor(detail: string, status: number, payload?: Record<string, unknown>) {
    super(detail);
    this.status = status;
    this.payload = payload;
    const nested = payload?.detail as Record<string, unknown> | undefined;
    if (typeof payload?.code === "string") this.code = payload.code;
    else if (nested && typeof nested === "object" && typeof nested.code === "string") {
      this.code = nested.code;
    }
  }
}

export function apiErrorCode(err: unknown): string | undefined {
  if (!err || typeof err !== "object") return undefined;
  const code = (err as { code?: unknown }).code;
  return typeof code === "string" ? code : undefined;
}

async function parseErrorResponse(r: Response): Promise<ApiError> {
  try {
    const j = await r.json();
    const detail =
      typeof j?.detail === "string"
        ? j.detail.replace(/^"([\s\S]*)"$/, "$1")
        : typeof j?.detail?.message === "string"
          ? j.detail.message
          : JSON.stringify(j);
    return new ApiError(detail, r.status, typeof j === "object" && j ? j : undefined);
  } catch {
    return new ApiError(`${r.status} ${r.statusText}`, r.status);
  }
}

async function detailOf(r: Response): Promise<string> {
  return (await parseErrorResponse(r)).message;
}

export async function listSessions(): Promise<SessionSummary[]> {
  const r = await fetch(`${BASE}/api/sessions`);
  if (!r.ok) throw await parseErrorResponse(r);
  return (await r.json()) as SessionSummary[];
}

export type HoldResult = { ok: boolean; held: boolean; message: string };

export async function estopSession(id: string): Promise<HoldResult> {
  const r = await fetch(`${BASE}/api/sessions/${encodeURIComponent(id)}/estop`, { method: "POST" });
  if (!r.ok) throw await parseErrorResponse(r);
  return (await r.json()) as HoldResult;
}

export async function releaseSession(id: string): Promise<HoldResult> {
  const r = await fetch(`${BASE}/api/sessions/${encodeURIComponent(id)}/release`, { method: "POST" });
  if (!r.ok) throw await parseErrorResponse(r);
  return (await r.json()) as HoldResult;
}

export async function resetSessionWorld(id: string): Promise<{ ok: boolean; message: string }> {
  const r = await fetch(`${BASE}/api/sessions/${encodeURIComponent(id)}/reset`, { method: "POST" });
  if (!r.ok) throw await parseErrorResponse(r);
  return (await r.json()) as { ok: boolean; message: string };
}

export async function armSession(
  id: string,
  armed: boolean,
): Promise<{ ok: boolean; armed: boolean; body: unknown }> {
  const r = await fetch(`${BASE}/api/sessions/${encodeURIComponent(id)}/arm`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ armed }),
  });
  if (!r.ok) throw await parseErrorResponse(r);
  return await r.json();
}

// ---- teleop SSE -------------------------------------------------------------------------
export type ChatEvent =
  | { type: "model_error"; code: string; message: string }
  | { type: "instance_created"; session_id: string }
  | { type: "capability_call"; domain: string; name: string; args: Record<string, unknown> }
  | { type: "capability_result"; domain: string; name: string; ok: boolean; message: string }
  | { type: "start"; brain: string; model: string }
  | {
      type: "perception";
      image_b64: string | null;
      image_mime?: string | null;
      state: Record<string, unknown>;
      n_images: number;
      cameras: string[];
      images?: { name: string; b64: string; mime?: string; mimeType?: string }[];
    }
  | { type: "thinking"; text: string }
  | { type: "tool_call"; name: string; args: Record<string, unknown> }
  | { type: "gate"; name: string; allowed: boolean; reason: string }
  | { type: "progress"; name: string; message: string; progress: number }
  | { type: "tool_result"; name: string; ok: boolean; message: string }
  | { type: "reply"; text: string; stop_reason?: "steps" | "time" | "interrupt" }
  | { type: "done" };

async function readSse(r: Response, onEvent: (e: ChatEvent) => void): Promise<void> {
  const reader = r.body?.getReader();
  if (!reader) return;
  const dec = new TextDecoder();
  let buf = "";
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    buf += dec.decode(value, { stream: true });
    let idx;
    while ((idx = buf.indexOf("\n\n")) >= 0) {
      const chunk = buf.slice(0, idx);
      buf = buf.slice(idx + 2);
      const line = chunk.split("\n").find((l) => l.startsWith("data: "));
      if (line) {
        try {
          onEvent(JSON.parse(line.slice(6)) as ChatEvent);
        } catch {
          /* ignore malformed frames */
        }
      }
    }
  }
}

export type ToolKind = "read" | "primitive" | "skill" | "control";
export type ToolSheetEntry = {
  domain: "robot_actions" | "agent_tools";
  name: string;
  kind: ToolKind;
  origin: "body" | "tool" | "memory";
  node: string;
  description: string;
  parameters: JsonSchema;
};

export type JsonSchema = {
  "x-observation-field"?: string;
  "x-operator-transcript"?: boolean;
  "x-nerv-task-goal"?: boolean;
  "x-speech-aliases"?: Record<string, string>;
  type?: string;
  description?: string;
  properties?: Record<string, JsonSchema>;
  required?: string[];
  enum?: (string | number)[];
  minimum?: number;
  maximum?: number;
  default?: unknown;
  additionalProperties?: JsonSchema | boolean;
};

export async function getSessionTools(id: string): Promise<ToolSheetEntry[]> {
  const r = await fetch(`${BASE}/api/sessions/${encodeURIComponent(id)}/capabilities`);
  if (!r.ok) throw await parseErrorResponse(r);
  const domains = await r.json();
  return [...domains.robot_actions, ...domains.agent_tools] as ToolSheetEntry[];
}

export async function streamTeleop(
  id: string,
  name: string,
  args: Record<string, unknown>,
  onEvent: (e: ChatEvent) => void,
): Promise<void> {
  const r = await fetch(`${BASE}/api/sessions/${encodeURIComponent(id)}/teleop`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ name, arguments: args }),
  });
  if (!r.ok) throw await parseErrorResponse(r);
  await readSse(r, onEvent);
}

// ---- world node (direct streams) --------------------------------------------------------
export const WORLD_CAMERA_PREFIX = "camera:";

export async function getWorldSensors(worldUrl: string): Promise<string[]> {
  const r = await fetch(`${worldUrl}/sensors`);
  if (!r.ok) throw await parseErrorResponse(r);
  const j = (await r.json()) as { sensors?: string[] };
  return j.sensors ?? [];
}

export type ChaseView = { zoom: number; yaw: number; pitch: number };
export const DEFAULT_CHASE_VIEW: ChaseView = { zoom: 1, yaw: 0, pitch: 0 };

export async function setWorldChaseView(worldUrl: string, v: ChaseView): Promise<void> {
  await fetch(`${worldUrl}/view`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(v),
  });
}

export type OperatorViewState = {
  follow: boolean;
  heading_lock: boolean;
  yaw: number;
  pitch: number;
  zoom: number;
  lookat?: [number, number, number];
  dragging?: boolean;
  backend?: string;
  quality?: ViewportQuality;
  resolved_quality?: string;
  width?: number;
  height?: number;
  target_fps?: number;
  measured_fps?: number;
  render_ms?: number;
};

export type OperatorViewUpdate = {
  follow?: boolean;
  heading_lock?: boolean;
  yaw?: number;
  pitch?: number;
  zoom?: number;
  delta_yaw?: number;
  delta_pitch?: number;
  zoom_factor?: number;
  pan_right_m?: number;
  pan_forward_m?: number;
  preset?: "behind" | "top" | "side" | "front";
  reset?: boolean;
  instant?: boolean;
  quality?: ViewportQuality;
};

export type RenderMode = "auto" | "gpu" | "cpu";
export type ViewportQuality = "auto" | "450p" | "720p" | "1080p" | "2k";

export type GpuDeviceInfo = {
  name: string;
  vram_mb: number;
  driver: string;
  vendor: string;
};

export type GpuHardwareInfo = {
  tier: "discrete_gpu" | "integrated_gpu" | "cpu_only";
  has_gpu: boolean;
  name: string;
  vram_mb: number;
  driver: string;
  devices: GpuDeviceInfo[];
};

export type QualityPresetInfo = {
  id: ViewportQuality;
  label: string;
  resolved_id?: string;
  width: number;
  height: number;
  fps: number;
  available: boolean;
  recommended: boolean;
  reason: string;
};

export type RenderingSettings = {
  mode: RenderMode;
  quality: ViewportQuality;
  effective_mode: "gpu" | "cpu";
  resolved_quality: string;
  width: number;
  height: number;
  fps: number;
  gpu: GpuHardwareInfo;
  presets: QualityPresetInfo[];
  running_worlds: number;
  restart_required?: boolean;
  applied_live?: number;
};

export async function getRenderingSettings(refresh = false): Promise<RenderingSettings> {
  const qs = refresh ? "?refresh=1" : "";
  const r = await fetch(`${BASE}/api/rendering/settings${qs}`);
  if (!r.ok) throw await parseErrorResponse(r);
  return (await r.json()) as RenderingSettings;
}

export async function updateRenderingSettings(patch: {
  mode?: RenderMode;
  quality?: ViewportQuality;
}): Promise<RenderingSettings> {
  const r = await fetch(`${BASE}/api/rendering/settings`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(patch),
  });
  if (!r.ok) throw await parseErrorResponse(r);
  const updated = (await r.json()) as RenderingSettings;
  if (typeof window !== "undefined") {
    window.dispatchEvent(new CustomEvent("nerv-rendering-change", { detail: updated }));
  }
  return updated;
}

export async function getOperatorView(worldUrl: string): Promise<OperatorViewState> {
  const r = await fetch(`${worldUrl}/operator/view`);
  if (!r.ok) throw await parseErrorResponse(r);
  return (await r.json()) as OperatorViewState;
}

export async function setOperatorView(
  worldUrl: string,
  update: OperatorViewUpdate,
): Promise<OperatorViewState> {
  const r = await fetch(`${worldUrl}/operator/view`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(update),
  });
  if (!r.ok) throw await parseErrorResponse(r);
  const j = (await r.json()) as { view: OperatorViewState };
  return j.view;
}

export async function setOperatorInteraction(worldUrl: string, dragging: boolean): Promise<void> {
  await fetch(`${worldUrl}/operator/interaction`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ dragging }),
  });
}

export const operatorStreamUrl = (worldUrl: string) => `${worldUrl}/operator/stream`;

export const operatorCameraStreamUrl = (worldUrl: string, sensor: string, pip: boolean) =>
  `${worldUrl}/operator/camera/${encodeURIComponent(
    sensor.startsWith(WORLD_CAMERA_PREFIX) ? sensor.slice(WORLD_CAMERA_PREFIX.length) : sensor,
  )}?pip=${pip ? 1 : 0}`;

export const worldCameraStreamUrl = (worldUrl: string, sensor: string) =>
  `${worldUrl}/stream/${encodeURIComponent(
    sensor.startsWith(WORLD_CAMERA_PREFIX) ? sensor.slice(WORLD_CAMERA_PREFIX.length) : sensor,
  )}`;

export const worldCameraSnapshotUrl = (worldUrl: string, sensor: string) =>
  `${worldUrl}/sensors/${encodeURIComponent(sensor)}`;

export type WorldMapBox = {
  name: string;
  min: [number, number, number];
  max: [number, number, number];
};

export type WorldRobotPose = {
  robot_instance_id: string;
  project_id: string;
  project_name: string;
  origin?: string;
  x: number;
  y: number;
  z: number;
  yaw_deg: number;
  fallen?: boolean | null;
  realtime_ratio?: number | null;
  room_key?: string;
  room_label?: string;
};

export type WorldMapData = {
  world_instance_id: string;
  world: string;
  epoch: string;
  topology_revision: number;
  bounds: [number, number, number, number];
  boxes: WorldMapBox[];
  robots: WorldRobotPose[];
};

export type WorldPosesData = {
  world_instance_id: string;
  epoch: string;
  topology_revision: number;
  robots: WorldRobotPose[];
};

export async function getWorldMap(worldInstanceId: string): Promise<WorldMapData> {
  const r = await fetch(`${BASE}/api/world-instances/${encodeURIComponent(worldInstanceId)}/map`);
  if (!r.ok) throw await parseErrorResponse(r);
  return (await r.json()) as WorldMapData;
}

export async function getWorldPoses(worldInstanceId: string): Promise<WorldPosesData> {
  const r = await fetch(`${BASE}/api/world-instances/${encodeURIComponent(worldInstanceId)}/poses`);
  if (!r.ok) throw await parseErrorResponse(r);
  return (await r.json()) as WorldPosesData;
}

// ---- perception -------------------------------------------------------------------------
export type Perception = {
  state: Record<string, unknown>;
  images: { name: string; b64: string; mime?: string; mimeType?: string }[];
};

export async function getPerception(
  session: string,
  opts?: { images?: boolean; fresh?: boolean },
): Promise<Perception> {
  const params = new URLSearchParams({ session });
  if (opts?.images === false) params.set("images", "0");
  if (opts?.fresh) params.set("fresh", "1");
  const r = await fetch(`${BASE}/api/perceive?${params.toString()}`);
  if (!r.ok) throw await parseErrorResponse(r);
  return (await r.json()) as Perception;
}

// ---- signals / diagnostics --------------------------------------------------------------
type SignalBase = {
  id: number;
  t?: number;
  ts: string;
  session: string;
};
export type LlmCallEntry = SignalBase & {
  kind: "llm_call";
  model: string;
  system: string;
  last_user: string;
  n_history: number;
  n_tools: number;
  has_image: boolean;
  reply: string;
  tool_calls: string[];
  tokens: { input: number; output: number; total: number } | null;
  ms: number;
  error: string;
};
export type NodeCallEntry = SignalBase & {
  kind: "body_call" | "tool_call" | "world_call";
  node: string;
  method: string;
  summary: string;
  resp: Record<string, unknown>;
  ms: number;
};
export type GateEntry = SignalBase & {
  kind: "gate";
  tool: string;
  origin: string;
  armed: boolean;
  allowed: boolean;
  reason: string;
};
export type OperatorEntry = SignalBase & { kind: "operator"; event: string } & Record<string, unknown>;
export type SignalEntry = LlmCallEntry | NodeCallEntry | GateEntry | OperatorEntry;

export type NervOverview = {
  nodes: NodeInfo[];
  sessions: SessionSummary[];
  registry: Registry;
  recent: SignalEntry[];
};

export async function getNerv(): Promise<NervOverview> {
  const r = await fetch(`${BASE}/api/nerv`);
  if (!r.ok) throw await parseErrorResponse(r);
  return (await r.json()) as NervOverview;
}

export const nervEventsUrl = (since = 0) => `${BASE}/api/nerv/events?since=${since}`;

export async function getSessionLogs(
  limit = 500,
  session = "",
): Promise<{ entries: SignalEntry[]; sessions: string[] }> {
  const q = `limit=${limit}` + (session ? `&session=${encodeURIComponent(session)}` : "");
  const r = await fetch(`${BASE}/api/session-logs?${q}`);
  if (!r.ok) throw await parseErrorResponse(r);
  const j = (await r.json()) as { entries: SignalEntry[]; sessions?: string[] };
  return { entries: j.entries, sessions: j.sessions ?? [] };
}

// ---- runtime / world control / schemes / modules ----------------------------------------
async function modelRequest(path: string, method = "GET", body?: unknown) {
  const response = await fetch(`${BASE}/api/${path}`, {
    method,
    headers: { "Content-Type": "application/json" },
    ...(body === undefined ? {} : { body: JSON.stringify(body) }),
  });
  if (!response.ok) throw await parseErrorResponse(response);
  return response.json();
}

export const runtimeOperation = (session: string, operation: string, payload = {}) =>
  modelRequest(`sessions/${encodeURIComponent(session)}/runtime/${operation}`, "POST", payload);
export const runtimeStatus = (session: string) =>
  modelRequest(`sessions/${encodeURIComponent(session)}/runtime`);

export type PropertyChoice = {
  const: string;
  title: string;
  title_locales?: Record<string, string>;
  description_locales?: Record<string, string>;
  description?: string;
  preview_image?: string;
};
export type PropertyField = {
  type: string;
  title?: string;
  title_locales?: Record<string, string>;
  description?: string;
  description_locales?: Record<string, string>;
  category?: string;
  apply?: string;
  default?: unknown;
  minimum?: number;
  maximum?: number;
  enum?: string[];
  oneOf?: PropertyChoice[];
  "x-when"?: Record<string, string | string[]>;
};
export type PropertySchema = { properties?: Record<string, PropertyField> };
export type DroneAeroState = {
  enabled: boolean;
  ground_effect: boolean;
  motor_lag_ms: number;
  crosswind_n: number;
  battery_sag: number;
  last_ground_effect_gain?: number;
  last_drag_force_n?: number[];
};
export type WorldDescriptor = {
  instance_id: string;
  revision: number;
  configuration: PropertySchema;
  state: {
    configuration?: Record<string, unknown>;
    drone_aero?: DroneAeroState;
    props?: Record<string, { kind: string; pos_m?: number[] }>;
  };
  commands: { name: string; description: string; parameters: PropertySchema; effect: string }[];
};
export type RobotEvent = {
  seq: number;
  time: number;
  instance_id: string;
  task_id?: string;
  version?: number;
  source?: string;
  type?: string;
  text?: string;
  message?: string;
  status?: string;
  ok?: boolean;
};
export type RobotTask = {
  supervisor?: { kind: string; client_id?: string };
  task_id: string;
  instance_id: string;
  version: number;
  status: string;
  goal: string;
  model: string | null;
  effort?: string;
  message?: string;
  scheme?: ControlScheme;
};
export type RobotSnapshot = { task: RobotTask | null; events: RobotEvent[]; cursor: number };

export function isActiveTask(task: RobotTask | null | undefined): boolean {
  return !!task && ["starting", "running", "updating", "stopping"].includes(task.status);
}

export function robotEventUrl(sid: string, cursor = 0) {
  return `${BASE}/api/sessions/${encodeURIComponent(sid)}/robot-events?after=${cursor}`;
}

async function domainRequest(path: string, payload?: unknown) {
  const response = await fetch(
    `${BASE}${path}`,
    payload === undefined
      ? {}
      : {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        },
  );
  if (!response.ok) throw await parseErrorResponse(response);
  const data = await response.json();
  if (data.ok === false) throw new Error(data.message || "Operation failed");
  return data;
}

export const robotTaskOperation = (
  sid: string,
  operation: string,
  arguments_: Record<string, unknown> = {},
) => domainRequest(`/api/sessions/${encodeURIComponent(sid)}/robot-tasks`, { operation, arguments: arguments_ });

export const getWorldControl = (sid: string): Promise<WorldDescriptor> =>
  domainRequest(`/api/sessions/${encodeURIComponent(sid)}/world-control`);

export const changeWorld = (
  sid: string,
  descriptor: WorldDescriptor,
  command: string,
  arguments_: Record<string, unknown>,
) =>
  domainRequest(`/api/sessions/${encodeURIComponent(sid)}/world-control`, {
    instance_id: descriptor.instance_id,
    revision: descriptor.revision,
    command,
    arguments: arguments_,
  });

export type ControlScheme = {
  id: string;
  revision: number;
  name: string;
  robot: string;
  mode: "sim" | "real";
  template: "fixed_policy" | "policy_group" | "visual_direct" | "external_vlm" | "external_skills";
  decision_model: string | null;
  effort: string | null;
  actions: string[];
  max_runtime_s: number;
  action_budget: number;
  ready?: boolean;
  reason?: string;
  structure?: unknown;
};

export type SchemeOptions = {
  selected?: ControlScheme | null;
  schemes: ControlScheme[];
  actions: { name: string; description: string; kind: string }[];
};

export const listControlSchemes = (sid?: string): Promise<SchemeOptions> =>
  domainRequest(`/api/control-schemes${sid ? `?sid=${encodeURIComponent(sid)}` : ""}`);
export const saveControlScheme = (scheme: Partial<ControlScheme>): Promise<ControlScheme> =>
  domainRequest("/api/control-schemes", scheme);
export const selectControlScheme = (sid: string, scheme: ControlScheme) =>
  domainRequest(`/api/sessions/${encodeURIComponent(sid)}/control-scheme`, {
    id: scheme.id,
    revision: scheme.revision,
  });
export const getRobotTask = (sid: string): Promise<RobotSnapshot> =>
  domainRequest(`/api/sessions/${encodeURIComponent(sid)}/robot-tasks`);

export const SIM_MUJOCO_RUNTIME = "sim-mujoco";
export const ROS2_DRIVER_RUNTIME = "driver-ros2";
export const SO101_ACT_RUNTIME = "driver-lerobot";
export const SO101_SMOLVLA_RUNTIME = "driver-lerobot-smolvla";

export const setupDevice = (
  operation: string,
  payload: Record<string, unknown> = {},
  product = SO101_ACT_RUNTIME,
) => domainRequest(`/api/setup/${encodeURIComponent(product)}/${operation}`, payload);

/** Setup diagnostic call that returns structured HTTP 200 payloads even when `ok === false` (e.g. ROS 2 probe_topics). */
export async function probeSetupDevice<T = Record<string, unknown>>(
  operation: string,
  payload: Record<string, unknown> = {},
  product = "ros2",
): Promise<T> {
  const response = await fetch(`${BASE}/api/setup/${encodeURIComponent(product)}/${operation}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!response.ok) throw await parseErrorResponse(response);
  return (await response.json()) as T;
}

export const motionPolicy = (operation: string, payload: Record<string, unknown> = {}) =>
  domainRequest(`/api/motion-policies/${operation}`, payload);

export const installOfficialMotionPolicy = (id: string, conditions = "") =>
  domainRequest("/api/motion-policies/install-official", conditions ? { id, conditions } : { id });

export const browseDirectories = (path?: string, offset = 0) =>
  domainRequest("/api/operator/directories", { path, offset });

export const setupCamera = (
  operation: string,
  payload: Record<string, unknown> = {},
  product = SO101_ACT_RUNTIME,
) => domainRequest(`/api/setup-camera/${encodeURIComponent(product)}/${operation}`, payload);

export const moduleCatalog = () => domainRequest("/api/modules");
export const moduleJobStatus = (jobId: string) =>
  domainRequest(`/api/modules/jobs/${encodeURIComponent(jobId)}`);
export const installModule = (id: string) => domainRequest(`/api/modules/${id}/install`, {});
export const pauseModuleInstall = (id: string) => domainRequest(`/api/modules/${id}/pause`, {});
export const resumeModuleInstall = (id: string) => domainRequest(`/api/modules/${id}/resume`, {});
export const cancelModuleInstall = (id: string) => domainRequest(`/api/modules/${id}/cancel`, {});

const INSTALL_LOG_TIMEOUT_MS = 15000;
export type InstallationLog = {
  log: string;
  bytes?: number;
  modified_at?: number | null;
  truncated?: boolean;
};

export async function installationLog(id: string, signal?: AbortSignal): Promise<InstallationLog> {
  const request = new AbortController();
  const abort = () => request.abort();
  if (signal?.aborted) request.abort();
  signal?.addEventListener("abort", abort, { once: true });
  const timeout = setTimeout(abort, INSTALL_LOG_TIMEOUT_MS);
  try {
    const response = await fetch(`${BASE}/api/modules/jobs/${id}/log`, {
      signal: request.signal,
      cache: "no-store",
    });
    if (!response.ok) throw new Error(`Installation log unavailable (${response.status})`);
    return await response.json();
  } finally {
    clearTimeout(timeout);
    signal?.removeEventListener("abort", abort);
  }
}

export const checkRelease = (): Promise<{
  available_version: string;
  installed_version: string | null;
  update_available: boolean;
}> => domainRequest("/api/releases/check");

export async function userApi<T = any>(path: string, method = "GET", body?: unknown): Promise<T> {
  const response = await fetch(`${BASE}/api/${path}`, {
    method,
    headers: body instanceof Blob ? {} : { "Content-Type": "application/json" },
    body: body === undefined ? undefined : body instanceof Blob ? body : JSON.stringify(body),
  });
  if (!response.ok) throw await parseErrorResponse(response);
  return response.json();
}

export const assetUrl = (path: string) => `${BASE}${path}`;

export type RobotDisplay = {
  name: string;
  registered: boolean;
  image: string | null;
  last_check?: { at: number; repair_step?: number | null } | null;
  device: {
    id?: string;
    port?: string;
    calibration_dir?: string;
    cameras?: Record<string, unknown>;
  };
};

export const setupHealth = (refresh = false, product = SO101_ACT_RUNTIME) =>
  domainRequest(`/api/setup-health/${encodeURIComponent(product)}?refresh=${refresh}`);
export const startSetupCheck = (payload: unknown, product = SO101_ACT_RUNTIME) =>
  domainRequest(`/api/setup-checks/${encodeURIComponent(product)}/start`, payload);
export const setupCheckJob = (id: string, operation: "status" | "cancel") =>
  domainRequest(`/api/setup-checks/jobs/${encodeURIComponent(id)}/${operation}`, {});

export async function transcribeLocalClip(
  samples: ArrayBuffer,
  signal: AbortSignal,
): Promise<string> {
  const r = await fetch(`${BASE}/api/operator/transcription`, {
    method: "POST",
    headers: { "Content-Type": "application/octet-stream" },
    body: samples,
    signal,
  });
  if (!r.ok) throw new Error(await detailOf(r));
  const result = await r.json();
  return result.transcript;
}

export const API_BASE = BASE;

export type HostMode = "dev" | "release";

export type UiFocusState = {
  route: string;
  seq: number;
  updated_at: number;
  source: string;
};

export type AiManifest = {
  schema: number;
  service: string;
  version: string;
  mode: HostMode;
  base_url: string;
  llms_txt_url: string;
  manifest_url: string;
  nerv_home: string;
  storage_root: string;
  disk_layout: { id: string; folder: string; purpose: string }[];
  robots: {
    name: string;
    label: string;
    family: string;
    modes: string[];
    real_enabled: boolean;
    actions: string[];
    managed_policy_id?: string | null;
  }[];
  worlds: {
    name: string;
    label: string;
    kind: string;
    supports: string[];
    supports_multi_robot: boolean;
    max_robots?: number;
  }[];
  official_policies: {
    id: string;
    name: string;
    format: string;
    robot: string;
    environment: string;
    repository: string;
    commit: string;
    version: string;
    license: string;
  }[];
  installed_policies: {
    id: string;
    robot?: string;
    selected: boolean;
    check_state?: string;
  }[];
  mcp: {
    workspace: {
      transport: string;
      command: string;
      args: string[];
      purpose: string;
      tools: string[];
    };
    brain: {
      transport: string;
      command: string;
      args: string[];
      purpose: string;
      phase1_tools: string[];
      phase2_tools: string[];
    };
  };
  cli: Record<string, string>;
  http: Record<string, string>;
  ui_focus: UiFocusState;
  safety_boundaries: string[];
};

export async function getUiFocus(signal?: AbortSignal): Promise<UiFocusState> {
  const r = await fetch(`${BASE}/api/ui/focus`, { cache: "no-store", signal });
  if (!r.ok) throw new Error(`UI focus unavailable (${r.status})`);
  return r.json();
}

export async function setUiFocus(route: string, source = "ui"): Promise<UiFocusState> {
  const r = await fetch(`${BASE}/api/ui/focus`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ route, source }),
  });
  if (!r.ok) throw new Error(await detailOf(r));
  return r.json();
}

export async function getAiManifest(signal?: AbortSignal): Promise<AiManifest> {
  const r = await fetch(`${BASE}/api/ai/manifest`, { cache: "no-store", signal });
  if (!r.ok) throw new Error(`AI manifest unavailable (${r.status})`);
  return r.json();
}
