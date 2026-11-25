import type { SessionSummary } from "./api";

const BASE = process.env.NEXT_PUBLIC_API ?? "http://localhost:8170";

export class ProjectApiError extends Error {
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

export type ProjectLayout = {
  primary?: string;
  hidden?: string[];
  pipCollapsed?: boolean;
  monitorSize?: string;
  dock?: string;
};

export type ControlState = {
  accepting?: boolean;
  owner_id?: string | null;
  owner?: { kind?: string; id?: string } | null;
  control_generation?: number;
  supervision_state?: "confirmed" | "expired" | "not_confirmed";
  last_observation_at?: number | null;
  last_acknowledged_at?: number | null;
  supervision?: { acknowledged_at?: number; expires_at?: number; task_id?: string } | null;
};

export type ProjectRun = {
  brain_instance_id?: string;
  robot_instance_id?: string;
  world_instance_id?: string;
  client_id?: string;
  shared_world?: boolean;
  id: string;
  session_id: string;
  status: string;
  created_at?: number | string;
  reason?: string;
};

export type RobotResource = {
  robot_instance_id: string;
  brain_instance_id: string;
  world_instance_id: string | null;
  project_id: string;
  status: string;
  client_id?: string;
  shared_world: boolean;
  runtime_epoch?: string;
  runtime_attachment?: {
    id?: string;
    generation?: number;
    profile_id?: string;
    status?: string;
    epoch?: string;
  };
};

export type WorldRosterEntry = {
  robot_instance_id: string;
  project_id: string;
  project_name?: string;
  origin?: string;
  client_id?: string;
  status?: string;
  spawn?: Record<string, unknown>;
};

export type WorldInstance = {
  world_instance_id: string;
  world: string;
  robot_profile: string;
  status: string;
  generation: number;
  topology_revision: number;
  topology_policy?: { allow_agent_changes?: boolean; max_robots?: number };
  roster: WorldRosterEntry[];
};

export type Project = {
  resource?: RobotResource | null;
  id: string;
  name: string;
  mode: "sim" | "real";
  robot: string;
  world?: string | null;
  execution: string;
  scheme?: string;
  origin?: string;
  world_configuration?: Record<string, unknown>;
  revision: number;
  created_at: number | string;
  updated_at?: number | string;
  last_opened_at?: number | string;
  view_layout?: ProjectLayout;
  active_run?: ProjectRun | null;
  readiness?: { ready: boolean; reasons?: string[] };
};

export type ProjectDetail = {
  project: Project;
  runs: ProjectRun[];
  active_run: ProjectRun | null;
  readiness?: {
    ready: boolean;
    issues: { code: string; reason?: string; destination: string }[];
  };
};

export type ProjectDraft = {
  name: string;
  mode: "sim" | "real";
  robot: string;
  world: string;
  execution: string;
  scheme: string;
};

export type AgentConnection = {
  id: string;
  name: string;
  projects: string[];
  permissions: string[];
  world_grants?: {
    world_instance_id: string;
    template_project_id?: string;
    max_instances?: number;
    allow_control?: boolean;
  }[];
  revoked?: boolean;
  last_seen?: string;
  supervision?: string;
};

export type SpawnPose =
  | { pos: [number, number, number]; yaw_rad: number }
  | { x: number; y: number; z: number; yaw: number };
export type SpawnPreset = {
  id: string;
  label: string;
  label_zh?: string;
  occupied: boolean;
  spawn: SpawnPose;
};

export type WorldSpawnsResponse = {
  world: string;
  robot: string;
  presets: SpawnPreset[];
};

export type RobotActionsResponse = {
  robot: string;
  mode: "sim" | "real";
  source: string;
  actions: { name: string; kind: "primitive" | "skill"; description: string }[];
};

export type RobotDeviceRecord = {
  robot: string;
  configured: boolean;
  device: Record<string, unknown>;
};

export type QuickPairPayload = {
  name: string;
  mode: "attach" | "world";
  project_id?: string;
  world_instance_id?: string;
  template_project_id?: string;
  permissions?: string[];
  max_instances?: number;
  allow_control?: boolean;
  spawn_slots?: SpawnPose[];
};

export type QuickPairResult = {
  mode: "attach" | "world";
  connection: AgentConnection;
  brain_instance_id?: string;
  project_id?: string;
  world_instance_id?: string;
  template_project_id?: string;
  spawn_slots?: SpawnPose[];
  channel: string;
  cli_command: string;
  mcp_json: Record<string, unknown>;
  token: string;
};

export type LaunchProjectResult = {
  project: Project;
  run: ProjectRun;
  session: SessionSummary;
  world_instance: WorldInstance | null;
};

export async function projectRequest<T = any>(
  path: string,
  method = "GET",
  body?: unknown,
): Promise<T> {
  const response = await fetch(`${BASE}/api/${path}`, {
    method,
    headers: body === undefined ? undefined : { "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  let data: any;
  try {
    data = await response.json();
  } catch {
    data = { detail: `${response.status} ${response.statusText}` };
  }
  if (!response.ok) {
    const detail =
      typeof data?.detail === "string"
        ? data.detail
        : JSON.stringify(data?.detail || data);
    throw new ProjectApiError(
      detail,
      response.status,
      typeof data === "object" && data ? data : undefined,
    );
  }
  return data;
}

export const listProjects = async (): Promise<Project[]> => {
  const data = await projectRequest("projects");
  return Array.isArray(data) ? data : data.projects;
};

export const getProject = (id: string) =>
  projectRequest<ProjectDetail>(`projects/${encodeURIComponent(id)}`);

export const startProject = (id: string) =>
  projectRequest<{ run: ProjectRun; session: SessionSummary }>(
    `projects/${encodeURIComponent(id)}/runs`,
    "POST",
    {},
  );

export const launchProject = (
  id: string,
  opts?: { world_instance_id?: string; spawn?: SpawnPose },
) =>
  projectRequest<LaunchProjectResult>(
    `projects/${encodeURIComponent(id)}/launch`,
    "POST",
    opts ?? {},
  );

export const deleteProject = (id: string) =>
  projectRequest<{ ok: boolean }>(`projects/${encodeURIComponent(id)}`, "DELETE");

export const saveProjectLayout = (
  id: string,
  expected_revision: number,
  view_layout: ProjectLayout,
) =>
  projectRequest(`projects/${encodeURIComponent(id)}`, "PATCH", {
    expected_revision,
    view_layout,
  });

export const listWorldInstances = () =>
  projectRequest<WorldInstance[]>("world-instances");

export const addRobotToWorld = (
  wid: string,
  body: { project_id: string; spawn?: SpawnPose; start_run?: boolean },
) =>
  projectRequest<{
    world: WorldInstance;
    resource: RobotResource;
    project: Project;
    run: ProjectRun | null;
    session: SessionSummary | null;
  }>(`world-instances/${encodeURIComponent(wid)}/robots`, "POST", body);

export type ReconfigureWorldResult = {
  ok: boolean;
  world: WorldInstance;
  project: Project;
  run: ProjectRun;
  session: SessionSummary;
};

export const reconfigureWorld = (
  wid: string,
  world_configuration: Record<string, unknown>,
) =>
  projectRequest<ReconfigureWorldResult>(
    `world-instances/${encodeURIComponent(wid)}/reconfigure`,
    "POST",
    { world_configuration },
  );

export const deleteWorldInstance = (wid: string) =>
  projectRequest<{ ok: boolean }>(`world-instances/${encodeURIComponent(wid)}`, "DELETE");

export const getWorldSpawns = (scene: string, robot = "", wid?: string) => {
  const qs = new URLSearchParams();
  if (robot) qs.set("robot", robot);
  if (wid) qs.set("world_instance_id", wid);
  const suffix = qs.toString() ? `?${qs.toString()}` : "";
  return projectRequest<WorldSpawnsResponse>(
    `worlds/${encodeURIComponent(scene)}/spawns${suffix}`,
  );
};

export const getRobotActions = (body: string, mode: "sim" | "real" = "sim") =>
  projectRequest<RobotActionsResponse>(
    `robots/${encodeURIComponent(body)}/actions?mode=${encodeURIComponent(mode)}`,
  );

export const getRobotDevice = (body: string) =>
  projectRequest<RobotDeviceRecord>(`robots/${encodeURIComponent(body)}/device`);

export const updateRobotDevice = (body: string, patch: Record<string, unknown>) =>
  projectRequest<RobotDeviceRecord>(`robots/${encodeURIComponent(body)}/device`, "PATCH", patch);

export const quickPairAgent = (payload: QuickPairPayload) =>
  projectRequest<QuickPairResult>("agent-connections/quick-pair", "POST", payload);

export function isUserProject(project: Project): boolean {
  return project.origin !== "agent_allocated" && project.origin !== "internal_template";
}

export function isAgentAllocatedProject(project: Project): boolean {
  return project.origin === "agent_allocated";
}

/** Canonical v0.9.5 console router with backwards-compatible bookmark redirects. */
export function projectRoute(hash: string): string {
  let value: string;
  try {
    value = decodeURIComponent(hash.replace(/^#/, ""));
  } catch {
    return "home";
  }
  if (!value || ["home", "home/new", "new"].includes(value)) return "home";
  if (value === "policies" || value === "settings/policies") return "library/policies";
  if (value === "assets" || value === "settings/assets") return "library/assets";
  if (value === "library") return "library/policies";
  if (value === "settings/components" || value === "settings/explore") return "library/components";
  if (value === "settings/agents") return "agents";
  if (value === "settings/schemes") return "settings/guardrails";
  if (value === "settings/updates" || value === "settings/about") return "settings/system";
  if (value === "settings") return "settings/general";
  return value;
}

export function projectForSession(projects: Project[], sid: string): Project | undefined {
  return projects.find((p) => p.active_run?.session_id === sid);
}

/** Filter by actual execution contract, not matching robot dimensions alone. */
export function schemeMatchesExecution(execution: string, template: string): boolean {
  if (execution === "act") return template === "fixed_policy";
  if (execution === "managed") return false;
  return (execution === "external_vlm" || execution === "external_skills") && template === execution;
}

/** Host timestamps use Unix seconds; archived imports may use ISO dates. */
export function projectDate(value: number | string | undefined): Date | null {
  if (value === undefined) return null;
  const date = new Date(typeof value === "number" ? value * 1000 : value);
  return Number.isNaN(date.getTime()) ? null : date;
}
