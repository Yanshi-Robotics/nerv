import type { BodySpec, Registry, SessionSummary, WorldSpec } from "./api";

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
  host_mode?: "dev" | "release";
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

/** Canonical v1.0.0 console router with backwards-compatible bookmark redirects. */
export function projectRoute(hash: string): string {
  let value: string;
  try {
    value = decodeURIComponent(hash.replace(/^#/, ""));
  } catch {
    return "home";
  }
  if (!value || ["home", "home/new", "new"].includes(value)) return "home";
  if (value === "orchestration" || value === "agents" || value === "settings/agents") return "orchestrator";
  if (value === "harness" || value === "nerv-harness") return "orchestrator/harness";
  if (value === "ai" || value === "llms") return "for-ai";
  if (value === "policies" || value === "settings/policies") return "library/policies";
  if (value === "assets" || value === "settings/assets") return "library/assets";
  if (value === "library") return "library/policies";
  if (value === "settings/components" || value === "settings/explore") return "library/components";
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

export type StarterPreset = {
  title: string;
  robot: string;
  world: string;
  cover?: string;
  poster?: string;
  isReal: boolean;
};

/**
 * Select up to `limit` diverse starter (robot, world) presets from the live
 * registry matrix, preferring rich visual assets (3D explore & multi-robot
 * scenes), distinct robot bodies/families/worlds, and a sim + Real World mix.
 * Bodies whose only prerequisite is a one-click NERV pre-trained policy
 * listed in `official_policies` are eligible so flagship scenes surface first.
 */
export function selectStarterPresets(
  registry: Pick<Registry, "bodies" | "worlds" | "matrix" | "official_policies"> | null | undefined,
  lang: string,
  limit = 3,
): StarterPreset[] {
  if (!registry || limit <= 0) return [];
  const bodiesByName = new Map((registry.bodies || []).map((b) => [b.name, b]));
  const worldsByName = new Map((registry.worlds || []).map((w) => [w.name, w]));
  const officialPolicies = new Set(registry.official_policies || []);

  type Candidate = { body: BodySpec; world: WorldSpec; visualScore: number };
  const candidates: Candidate[] = [];
  const seenPairs = new Set<string>();
  for (const cell of registry.matrix || []) {
    const key = `${cell.body}:${cell.world}`;
    if (seenPairs.has(key)) continue;
    const body = bodiesByName.get(cell.body);
    const world = worldsByName.get(cell.world);
    if (!body || !world) continue;
    const installableOfficialPolicy =
      !cell.ok &&
      world.kind === "sim" &&
      Boolean(world.supports && Object.prototype.hasOwnProperty.call(world.supports, body.name)) &&
      String(body.actuators?.deployment_status || "") !== "needs_validation" &&
      Boolean(body.managed_policy_id && officialPolicies.has(body.managed_policy_id));
    if (!cell.ok && !installableOfficialPolicy) continue;
    seenPairs.add(key);
    const visualScore =
      (world.cover ? 2 : 0) +
      (body.preview?.poster ? 1 : 0) +
      (world.explore ? 1 : 0) +
      (world.supports_multi_robot ? 1 : 0);
    candidates.push({ body, world, visualScore });
  }
  candidates.sort((a, b) => b.visualScore - a.visualScore);

  const simCandidates = candidates.filter((c) => c.world.kind !== "real");
  const realCandidates = candidates.filter((c) => c.world.kind === "real");

  const simCountByBody = new Map<string, number>();
  for (const c of simCandidates) {
    simCountByBody.set(c.body.name, (simCountByBody.get(c.body.name) ?? 0) + 1);
  }
  // When selecting a Real World starter, prefer bodies that do not crowd out sim-only choices
  // (real-only bodies first, then highest visualScore).
  const realPriority = [...realCandidates].sort((a, b) => {
    const aRealOnly = (simCountByBody.get(a.body.name) ?? 0) === 0 ? 1 : 0;
    const bRealOnly = (simCountByBody.get(b.body.name) ?? 0) === 0 ? 1 : 0;
    if (aRealOnly !== bRealOnly) return bRealOnly - aRealOnly;
    return b.visualScore - a.visualScore;
  });

  const chosen: Candidate[] = [];
  const usedBodies = new Set<string>();
  const usedFamilies = new Set<string>();
  const usedWorlds = new Set<string>();
  const usedKeys = new Set<string>();

  const take = (c: Candidate) => {
    chosen.push(c);
    usedBodies.add(c.body.name);
    if (c.body.family) usedFamilies.add(c.body.family);
    usedWorlds.add(c.world.name);
    usedKeys.add(`${c.body.name}:${c.world.name}`);
  };

  const pickFrom = (
    pool: Candidate[],
    predicate: (c: Candidate) => boolean,
  ): boolean => {
    const match = pool.find(
      (c) => !usedKeys.has(`${c.body.name}:${c.world.name}`) && predicate(c),
    );
    if (!match) return false;
    take(match);
    return true;
  };

  // Reserve 1 Real World pair first (when available) so sim picks cannot consume
  // every real-capable body and force a duplicate robot in the 3rd slot.
  if (realPriority.length > 0) {
    pickFrom(realPriority, () => true);
  }

  // Pick diverse simulation pairs (distinct body, family, and world) up to limit.
  while (chosen.length < limit) {
    const picked =
      pickFrom(
        simCandidates,
        (c) =>
          !usedBodies.has(c.body.name) &&
          !usedFamilies.has(c.body.family) &&
          !usedWorlds.has(c.world.name),
      ) ||
      pickFrom(
        simCandidates,
        (c) => !usedBodies.has(c.body.name) && !usedWorlds.has(c.world.name),
      ) ||
      pickFrom(simCandidates, (c) => !usedBodies.has(c.body.name));
    if (!picked) break;
  }

  // Fill any remaining slots up to limit, favoring distinct bodies and worlds first.
  while (chosen.length < limit) {
    const picked =
      pickFrom(
        candidates,
        (c) => !usedBodies.has(c.body.name) && !usedWorlds.has(c.world.name),
      ) ||
      pickFrom(candidates, (c) => !usedBodies.has(c.body.name)) ||
      pickFrom(candidates, (c) => !usedWorlds.has(c.world.name)) ||
      pickFrom(candidates, () => true);
    if (!picked) break;
  }

  // Present simulation scenes first, then Real World (matching card balance).
  chosen.sort((a, b) => Number(a.world.kind === "real") - Number(b.world.kind === "real"));

  return chosen.map(({ body, world }) => {
    const rawWorld = lang === "zh" && world.label_zh ? world.label_zh : world.label || world.name;
    const worldLabel = rawWorld.split(/[（(]/)[0].trim();
    const bodyLabel = (body.label || body.name).split(/[（(]/)[0].trim();
    return {
      title: `${bodyLabel} · ${worldLabel}`,
      robot: body.name,
      world: world.name,
      cover: world.cover,
      poster: body.preview?.poster,
      isReal: world.kind === "real",
    };
  });
}
