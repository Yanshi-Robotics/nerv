import { test } from "node:test";
import assert from "node:assert/strict";
import {
  isAgentAllocatedProject,
  isUserProject,
  projectDate,
  projectForSession,
  projectRoute,
  schemeMatchesExecution,
  selectStarterPresets,
} from "../lib/projects.ts";

test("home is the initial destination and old home links cannot create a session", () => {
  for (const value of ["", "#", "#new", "#home", "#home/new", "#%broken"]) {
    assert.equal(projectRoute(value), "home");
  }
});

test("project, library, agents, and settings routes survive refresh and redirects", () => {
  assert.equal(projectRoute("#project%2Fp_saved"), "project/p_saved");
  assert.equal(projectRoute("#settings"), "settings/general");
  assert.equal(projectRoute("#settings/agents"), "orchestrator");
  assert.equal(projectRoute("#agents"), "orchestrator");
  assert.equal(projectRoute("#harness"), "orchestrator/harness");
  assert.equal(projectRoute("#for-ai"), "for-ai");
  assert.equal(projectRoute("#policies"), "library/policies");
  assert.equal(projectRoute("#assets"), "library/assets");
});

test("project origin helpers cleanly separate user projects, agent clones, and internal templates", () => {
  assert.equal(isUserProject({ id: "u1", origin: "user" }), true);
  assert.equal(isUserProject({ id: "u2" }), true);
  assert.equal(isUserProject({ id: "a1", origin: "agent_allocated" }), false);
  assert.equal(isUserProject({ id: "t1", origin: "internal_template" }), false);
  assert.equal(isAgentAllocatedProject({ id: "a1", origin: "agent_allocated" }), true);
  assert.equal(isAgentAllocatedProject({ id: "u1", origin: "user" }), false);
});

test("return to task resolves only the active run, never an unrelated robot", () => {
  const projects = [
    { id: "p1", robot: "so101", active_run: { session_id: "run_a" } },
    { id: "p2", robot: "so101", active_run: { session_id: "run_b" } },
  ];
  assert.equal(projectForSession(projects, "run_b").id, "p2");
  assert.equal(projectForSession(projects, "old_run"), undefined);
  assert.equal(projectForSession([{ id: "p3", robot: "so101" }], "run_a"), undefined);
});

test("execution filters cannot mix external direct control with skills or managed models", () => {
  assert.equal(schemeMatchesExecution("external_vlm", "external_vlm"), true);
  assert.equal(schemeMatchesExecution("external_vlm", "fixed_policy"), false);
  assert.equal(schemeMatchesExecution("external_skills", "external_vlm"), false);
  assert.equal(schemeMatchesExecution("act", "fixed_policy"), true);
  assert.equal(schemeMatchesExecution("managed", "policy_group"), false);
  assert.equal(schemeMatchesExecution("future", "future"), false);
});

test("Host timestamps preserve seconds and invalid history dates stay unknown", () => {
  assert.equal(projectDate(1700000000).toISOString(), "2023-11-14T22:13:20.000Z");
  assert.equal(projectDate("2023-11-14T22:13:20Z").toISOString(), "2023-11-14T22:13:20.000Z");
  assert.equal(projectDate(undefined), null);
  assert.equal(projectDate("invalid"), null);
});

test("selectStarterPresets picks up to 3 diverse distinct-body sim + real pairs generically", () => {
  const registry = {
    bodies: [
      { name: "bot-arm", family: "arm", label: "Desktop Arm (6-DoF)", preview: { poster: "/arm.webp" } },
      { name: "bot-rover", family: "mobile_base", label: "Rover Base", preview: { poster: "/rover.webp" } },
      { name: "bot-walker", family: "humanoid", label: "Walker (29 DoF)", preview: { poster: "/walker.webp" } },
    ],
    worlds: [
      { name: "real-world", kind: "real", label: "Real World", label_zh: "真实世界", cover: "/real.webp" },
      { name: "arena-a", kind: "sim", label: "Arena A", label_zh: "场景A", cover: "/a.webp" },
      { name: "arena-b", kind: "sim", label: "Arena B", label_zh: "场景B", cover: "/b.webp" },
      { name: "arena-c", kind: "sim", label: "Arena C", label_zh: "场景C" },
    ],
    matrix: [
      { body: "bot-arm", world: "real-world", ok: true },
      { body: "bot-rover", world: "real-world", ok: true },
      { body: "bot-walker", world: "real-world", ok: false },
      { body: "bot-arm", world: "arena-a", ok: true },
      { body: "bot-arm", world: "arena-a", ok: true }, // duplicate cell ignored
      { body: "bot-rover", world: "arena-b", ok: true },
      { body: "bot-walker", world: "arena-c", ok: true },
    ],
  };

  const picksZh = selectStarterPresets(registry, "zh");
  assert.equal(picksZh.length, 3);
  // 2 sim + 1 real, all 3 distinct bodies (does not duplicate bot-arm and starve bot-walker!)
  assert.equal(picksZh.filter((p) => p.isReal).length, 1);
  assert.equal(picksZh.filter((p) => !p.isReal).length, 2);
  assert.equal(new Set(picksZh.map((p) => p.robot)).size, 3);
  assert.ok(picksZh.some((p) => p.robot === "bot-rover" && p.world === "arena-b" && p.title === "Rover Base · 场景B"));
  assert.ok(picksZh.some((p) => p.robot === "bot-walker" && p.world === "arena-c"));
  assert.ok(picksZh.some((p) => p.robot === "bot-arm" && p.world === "real-world" && p.title === "Desktop Arm · 真实世界"));

  // Edge cases: empty / null / all incompatible / single-body multi-world / real-only
  assert.deepEqual(selectStarterPresets(null, "en"), []);
  assert.deepEqual(selectStarterPresets({ bodies: registry.bodies, worlds: registry.worlds, matrix: [{ body: "bot-walker", world: "real-world", ok: false }] }, "en"), []);
  const singleBody = selectStarterPresets({
    bodies: [{ name: "solo", family: "", label: "Solo" }],
    worlds: [
      { name: "real-world", kind: "real", label: "Real World" },
      { name: "s1", kind: "sim", label: "S1", cover: "/s1.webp" },
      { name: "s2", kind: "sim", label: "S2", cover: "/s2.webp" },
    ],
    matrix: [
      { body: "solo", world: "real-world", ok: true },
      { body: "solo", world: "s1", ok: true },
      { body: "solo", world: "s2", ok: true },
    ],
  }, "en");
  assert.equal(singleBody.length, 3);
  assert.equal(new Set(singleBody.map((p) => p.world)).size, 3);
  assert.equal(singleBody.filter((p) => p.isReal).length, 1);
});
