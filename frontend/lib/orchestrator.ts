import type { AgentConnection, Project, WorldInstance } from "./projects";

const tt = (key: string) => key;

export type OrchestratorMode = "attach" | "swarm" | "sdk";

export type McpToolSpec = {
  name: string;
  phase: "discovery" | "bound";
  category: "discovery" | "inspection" | "supervision" | "execution";
  requiredArgs: string[];
  summaryKey: string;
};

/** Exact Phase-1 tools exposed by `src/nerv/brain_core/discovery.py::DISCOVERY_OPERATIONS`. */
export const DISCOVERY_TOOLS: readonly McpToolSpec[] = [
  {
    name: "platform_describe",
    phase: "discovery",
    category: "discovery",
    requiredArgs: [],
    summaryKey: tt("Discover authorized shared worlds, quotas, and already-allocated robots."),
  },
  {
    name: "robot_allocate",
    phase: "discovery",
    category: "discovery",
    requiredArgs: ["world_instance_id", "request_id"],
    summaryKey: tt("Idempotently spawn one robot and persistent Brain inside an authorized world."),
  },
  {
    name: "operation_get",
    phase: "discovery",
    category: "discovery",
    requiredArgs: ["operation_id"],
    summaryKey: tt("Poll the outcome of a queued allocation or removal without replaying it."),
  },
  {
    name: "brain_attach",
    phase: "discovery",
    category: "discovery",
    requiredArgs: ["brain_instance_id"],
    summaryKey: tt("Bind this MCP session to one authorized Brain and emit tools/list_changed."),
  },
  {
    name: "robot_remove",
    phase: "discovery",
    category: "discovery",
    requiredArgs: ["robot_instance_id", "request_id"],
    summaryKey: tt("Remove an owned simulation robot from a shared world after ending its run."),
  },
];

/** Exact active Phase-2 tools exposed by `src/nerv/platform/agent_gateway.py` + `brain_core/core.py`. */
export const BOUND_BRAIN_TOOLS: readonly McpToolSpec[] = [
  {
    name: "brain_get",
    phase: "bound",
    category: "inspection",
    requiredArgs: [],
    summaryKey: tt("Read Brain identity, binding generation, world health, and recovery guidance."),
  },
  {
    name: "projects_list",
    phase: "bound",
    category: "inspection",
    requiredArgs: [],
    summaryKey: tt("List projects explicitly shared with this authenticated connection."),
  },
  {
    name: "project_get",
    phase: "bound",
    category: "inspection",
    requiredArgs: ["project_id"],
    summaryKey: tt("Read project configuration, mode, world, and active run metadata."),
  },
  {
    name: "capabilities",
    phase: "bound",
    category: "inspection",
    requiredArgs: ["project_id"],
    summaryKey: tt("Inspect permitted robot actions, argument schemas, and supervision limits."),
  },
  {
    name: "task_status",
    phase: "bound",
    category: "inspection",
    requiredArgs: ["project_id"],
    summaryKey: tt("Read current task version, status, and execution state without mutation."),
  },
  {
    name: "events",
    phase: "bound",
    category: "inspection",
    requiredArgs: ["project_id"],
    summaryKey: tt("Stream bounded task events (polling alone does not renew supervision)."),
  },
  {
    name: "observe",
    phase: "bound",
    category: "supervision",
    requiredArgs: ["project_id"],
    summaryKey: tt("Fetch fresh camera images, telemetry, and a receipt_id for supervision."),
  },
  {
    name: "acknowledge",
    phase: "bound",
    category: "supervision",
    requiredArgs: ["project_id", "receipt_id"],
    summaryKey: tt("Explicitly confirm processing of a delivered observation before motion."),
  },
  {
    name: "control_acquire",
    phase: "bound",
    category: "supervision",
    requiredArgs: ["project_id", "receipt_id"],
    summaryKey: tt("Request bounded motion authority under an existing operator grant."),
  },
  {
    name: "control_release",
    phase: "bound",
    category: "supervision",
    requiredArgs: ["project_id"],
    summaryKey: tt("Voluntarily release owned motion authority and halt active execution."),
  },
  {
    name: "run_start",
    phase: "bound",
    category: "execution",
    requiredArgs: ["project_id", "request_id"],
    summaryKey: tt("Start a simulation run in standby (real hardware is never auto-connected)."),
  },
  {
    name: "run_end",
    phase: "bound",
    category: "execution",
    requiredArgs: ["project_id", "request_id"],
    summaryKey: tt("End the owned simulation run cleanly without affecting physical devices."),
  },
  {
    name: "task_start",
    phase: "bound",
    category: "execution",
    requiredArgs: ["project_id", "request_id", "goal"],
    summaryKey: tt("Start a bounded task under the operator-selected guardrail scheme."),
  },
  {
    name: "task_cancel",
    phase: "bound",
    category: "execution",
    requiredArgs: ["project_id", "request_id"],
    summaryKey: tt("Stop the active task immediately; verify status if the call fails."),
  },
  {
    name: "action",
    phase: "bound",
    category: "execution",
    requiredArgs: ["project_id", "request_id", "task_id", "version", "action", "arguments"],
    summaryKey: tt("Execute one permitted action with an idempotent request_id, then re-observe."),
  },
  {
    name: "activity",
    phase: "bound",
    category: "execution",
    requiredArgs: ["project_id", "request_id", "text"],
    summaryKey: tt("Post a brief attributed agent note to the operator Activity timeline."),
  },
];

export type OrchestratorContext = {
  hostMode: "dev" | "release";
  liveAttach: boolean;
  liveSwarm: boolean;
  attachClientId: string;
  attachBrainId: string;
  attachProjectId: string;
  swarmClientId: string;
  swarmWorldId: string;
  swarmMaxInstances: number;
};

export type OrchestratorSnippets = {
  attachCli: string;
  attachMcpJson: string;
  swarmCli: string;
  swarmMcpJson: string;
  swarmHarnessCli: string;
  pythonSdk: string;
};

export function deriveOrchestratorContext({
  connections,
  projects,
  worldInstances,
  hostMode = "release",
}: {
  connections: AgentConnection[];
  projects: Project[];
  worldInstances: WorldInstance[];
  hostMode?: "dev" | "release";
}): OrchestratorContext {
  const active = connections.filter((c) => !c.revoked);

  const attachConn = active.find((c) => c.projects.length > 0 && !(c.world_grants?.length));
  const fallbackAttach = attachConn || active.find((c) => c.projects.length > 0);
  const attachProjectId = fallbackAttach?.projects[0] || projects[0]?.id || "p_example";
  const attachProj = projects.find((p) => p.id === attachProjectId);
  const resolvedBrainId =
    attachProj?.resource?.brain_instance_id ||
    attachProj?.active_run?.brain_instance_id ||
    "";

  const swarmConn = active.find((c) => (c.world_grants?.length ?? 0) > 0);
  const firstGrant = swarmConn?.world_grants?.[0];
  const swarmWorldId =
    firstGrant?.world_instance_id ||
    worldInstances[0]?.world_instance_id ||
    "w_example";

  return {
    hostMode,
    liveAttach: Boolean(fallbackAttach),
    liveSwarm: Boolean(swarmConn),
    attachClientId: fallbackAttach?.id || "agent_your_client_id",
    attachBrainId: resolvedBrainId || "brain_your_instance_id",
    attachProjectId,
    swarmClientId: swarmConn?.id || "agent_swarm_client_id",
    swarmWorldId,
    swarmMaxInstances: firstGrant?.max_instances || 2,
  };
}

function devHomeArgs(hostMode: "dev" | "release"): string[] {
  return hostMode === "dev" ? ["--home", "~/.nerv/dev/home"] : [];
}

export function buildOrchestratorSnippets(ctx: OrchestratorContext): OrchestratorSnippets {
  const extra = devHomeArgs(ctx.hostMode);
  const attachArgs = [
    "mcp",
    "--brain",
    ctx.attachBrainId,
    "--client",
    ctx.attachClientId,
    ...extra,
  ];
  const swarmArgs = ["mcp", "--client", ctx.swarmClientId, ...extra];

  const attachMcpJson = JSON.stringify(
    {
      mcpServers: {
        nerv: {
          command: "nerv",
          args: attachArgs,
        },
      },
    },
    null,
    2,
  );

  const swarmMcpJson = JSON.stringify(
    {
      mcpServers: {
        "nerv-swarm": {
          command: "nerv",
          args: swarmArgs,
        },
      },
    },
    null,
    2,
  );

  const swarmHarnessCli = [
    "# nerv-harness is an independent companion CLI (separate repository, separate binary).",
    `# Set client_id="${ctx.swarmClientId}" and world_instance_id="${ctx.swarmWorldId}" in your scenario YAML:`,
    "nerv-harness run --config configs/coop_swarm_apartment.yaml \\",
    "  --session-dir ./temp/my-session \\",
    "  --wait-for-go-file ./temp/my-session/operator-go.flag",
    "",
    "# Optional: inspect live swarm board & telemetry on the read-only dashboard:",
    "nerv-harness ui --session-dir ./temp/my-session --port 8175",
  ].join("\n");

  const pythonArgsList = JSON.stringify(attachArgs);
  const pythonSdk = `import asyncio, json, uuid
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

PROJECT_ID = ${JSON.stringify(ctx.attachProjectId)}

async def run_loop():
    params = StdioServerParameters(command="nerv", args=${pythonArgsList})
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            # 1. Inspect allowed actions & schemas
            caps = await session.call_tool("capabilities", {"project_id": PROJECT_ID})
            # 2. Observe fresh sensor frames and receive a receipt_id
            obs = await session.call_tool("observe", {"project_id": PROJECT_ID})
            meta = json.loads(obs.content[0].text)
            receipt_id = meta["receipt_id"]
            # 3. Explicitly acknowledge visual processing, then request bounded control
            await session.call_tool("acknowledge", {"project_id": PROJECT_ID, "receipt_id": receipt_id})
            await session.call_tool("control_acquire", {"project_id": PROJECT_ID, "receipt_id": receipt_id})
            # 4. Start a task and issue idempotent bounded actions (re-observe within 35s)
            task = await session.call_tool("task_start", {
                "project_id": PROJECT_ID,
                "request_id": f"req-{uuid.uuid4().hex[:8]}",
                "goal": "Inspect workspace and execute bounded action",
                "receipt_id": receipt_id,
            })
            print("Task started:", task.content[0].text, "Caps:", len(caps.content))

asyncio.run(run_loop())`;

  return {
    attachCli: `nerv ${attachArgs.join(" ")}`,
    attachMcpJson,
    swarmCli: `nerv ${swarmArgs.join(" ")}`,
    swarmMcpJson,
    swarmHarnessCli,
    pythonSdk,
  };
}
