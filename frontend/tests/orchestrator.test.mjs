import { test } from "node:test";
import assert from "node:assert/strict";
import { projectRoute } from "../lib/projects.ts";
import {
  BOUND_BRAIN_TOOLS,
  buildOrchestratorSnippets,
  deriveOrchestratorContext,
  DISCOVERY_TOOLS,
} from "../lib/orchestrator.ts";

test("orchestrator hash routes and alias resolve cleanly", () => {
  assert.equal(projectRoute("#orchestrator"), "orchestrator");
  assert.equal(projectRoute("#orchestration"), "orchestrator");
});

test("tool catalog matches NERV two-phase MCP contract (5 discovery + 16 active bound)", () => {
  assert.deepEqual(
    DISCOVERY_TOOLS.map((t) => t.name),
    ["platform_describe", "robot_allocate", "operation_get", "brain_attach", "robot_remove"],
  );
  assert.equal(BOUND_BRAIN_TOOLS.length, 16);
  const boundNames = new Set(BOUND_BRAIN_TOOLS.map((t) => t.name));
  for (const name of [
    "brain_get",
    "capabilities",
    "observe",
    "acknowledge",
    "control_acquire",
    "control_release",
    "task_start",
    "task_cancel",
    "action",
  ]) {
    assert.ok(boundNames.has(name), `missing bound tool ${name}`);
  }
});

test("snippet generator populates live IDs in release and dev modes without retired --channel flag", () => {
  const liveCtx = deriveOrchestratorContext({
    hostMode: "release",
    connections: [
      {
        id: "agent_liveA",
        name: "Claude Code",
        projects: ["p_so101"],
        permissions: ["observe", "control"],
      },
      {
        id: "agent_liveB",
        name: "swarm-orchestrator",
        projects: [],
        permissions: ["observe", "control"],
        world_grants: [
          { world_instance_id: "w_city", max_instances: 3, allow_control: true },
        ],
      },
    ],
    projects: [
      {
        id: "p_so101",
        name: "SO-101 Bench",
        mode: "sim",
        robot: "so101",
        world: "tabletop-workbench",
        execution: "external_skills",
        revision: 1,
        created_at: 1,
        resource: {
          robot_instance_id: "rob_1",
          brain_instance_id: "brain_live1",
          world_instance_id: "w_bench",
          project_id: "p_so101",
          status: "ready",
          shared_world: false,
        },
      },
    ],
    worldInstances: [],
  });

  assert.equal(liveCtx.liveAttach, true);
  assert.equal(liveCtx.liveSwarm, true);
  const rel = buildOrchestratorSnippets(liveCtx);
  assert.equal(rel.attachCli, "nerv mcp --brain brain_live1 --client agent_liveA");
  assert.equal(rel.swarmCli, "nerv mcp --client agent_liveB");
  assert.ok(!rel.attachCli.includes("--channel"));
  assert.ok(!rel.swarmCli.includes("--channel"));
  assert.ok(rel.swarmHarnessCli.includes("nerv-harness run"));
  assert.ok(rel.pythonSdk.includes('"p_so101"'));
  assert.ok(rel.pythonSdk.includes("control_acquire"));

  const devSnippets = buildOrchestratorSnippets({ ...liveCtx, hostMode: "dev" });
  assert.ok(devSnippets.attachCli.includes("--home ~/.nerv/dev/home"));
  assert.ok(devSnippets.swarmCli.includes("--home ~/.nerv/dev/home"));
  assert.ok(!devSnippets.attachCli.includes("--channel"));
});

test("snippet generator provides clean placeholders when no agents are paired", () => {
  const emptyCtx = deriveOrchestratorContext({
    connections: [],
    projects: [],
    worldInstances: [],
  });
  assert.equal(emptyCtx.liveAttach, false);
  assert.equal(emptyCtx.liveSwarm, false);
  const snippets = buildOrchestratorSnippets(emptyCtx);
  assert.ok(snippets.attachMcpJson.includes("agent_your_client_id"));
  assert.ok(snippets.swarmMcpJson.includes("agent_swarm_client_id"));
});
