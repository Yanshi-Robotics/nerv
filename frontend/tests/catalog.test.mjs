import assert from "node:assert/strict";
import test from "node:test";
import {
  bodyPolicyState,
  busSummaryLabel,
  managedPolicyIdForBody,
  robotFamilyLabelKey,
  robotShortName,
  worldShortName,
} from "../lib/catalog.ts";

test("robotShortName extracts concise human-readable roster names", () => {
  assert.equal(robotShortName({ name: "arm-lerobot-so101", label: "SO-101 arm" }, "en"), "SO-101");
  assert.equal(
    robotShortName({ name: "arm-lerobot-so101", label: "SO-101 arm" }, "zh"),
    "SO-101 机械臂",
  );
  assert.equal(
    robotShortName({ name: "drone-kite1", label: "Kite-1 indoor 3-inch pusher drone" }, "en"),
    "Kite-1",
  );
  assert.equal(
    robotShortName({ name: "drone-kite1", label: "Kite-1 indoor 3-inch pusher drone" }, "zh"),
    "Kite-1 无人机",
  );
  assert.equal(
    robotShortName({ name: "humanoid-unitree-g1", label: "Unitree G1 humanoid" }, "en"),
    "Unitree G1",
  );
  assert.equal(
    robotShortName({ name: "quadruped-unitree-go2", label: "Unitree Go2 quadruped" }, "zh"),
    "Unitree Go2 四足",
  );
  assert.equal(
    robotShortName({ name: "mobile-lekiwi", label: "LeKiwi mobile base" }, "en"),
    "LeKiwi Base",
  );
  assert.equal(
    robotShortName({ name: "mobile-manipulator-lekiwi", label: "LeKiwi mobile arm" }, "zh"),
    "LeKiwi 移动臂",
  );
  // Fallback for unknown future robots
  assert.equal(
    robotShortName({ name: "custom_bot", label: "Atlas Next (v2)" }, "en"),
    "Atlas Next",
  );
});

test("bodyPolicyState distinguishes validation_gated, official_installable, custom_import_needed, ready, and none", () => {
  const registry = {
    official_policies: ["g1-29dof-turn"],
  };

  // Validation-gated Go2 never asks user to import a broken path
  assert.deepEqual(
    bodyPolicyState(
      {
        actuators: { deployment_status: "needs_validation" },
        managed_policy_id: "go2-velocity-flat",
        policy_error: "Import and check policy go2-velocity-flat: not installed yet",
      },
      registry,
    ),
    { kind: "validation_gated", policyId: "go2-velocity-flat" },
  );

  // G1 with official policy catalog support offers 1-click install + custom import
  assert.deepEqual(
    bodyPolicyState(
      {
        actuators: { deployment_status: "ready" },
        managed_policy_id: "g1-29dof-turn",
        policy_error: "Import and check policy g1-29dof-turn: not installed yet",
      },
      registry,
    ),
    { kind: "official_installable", policyId: "g1-29dof-turn" },
  );

  // Custom-only policy body
  assert.deepEqual(
    bodyPolicyState(
      {
        actuators: { deployment_status: "ready" },
        managed_policy_id: "spot-v1",
        policy_error: "Import and check policy spot-v1: not installed yet",
      },
      registry,
    ),
    { kind: "custom_import_needed", policyId: "spot-v1" },
  );

  // Already installed and verified policy
  assert.deepEqual(
    bodyPolicyState(
      {
        actuators: { deployment_status: "ready" },
        managed_policy_id: "g1-29dof-turn",
        policy_error: "",
      },
      registry,
    ),
    { kind: "ready", policyId: "g1-29dof-turn" },
  );

  // Primitive robot without managed policy (e.g. SO-101 / Kite-1)
  assert.deepEqual(
    bodyPolicyState({ actuators: {}, policy_error: "" }, registry),
    { kind: "none", policyId: "" },
  );
});

test("managedPolicyIdForBody falls back cleanly and busSummaryLabel formats transports", () => {
  assert.equal(
    managedPolicyIdForBody({
      policy_error: "Import and check policy g1-29dof-turn: not installed yet",
    }),
    "g1-29dof-turn",
  );
  assert.equal(
    busSummaryLabel({
      buses: { sim: { enabled: true, kind: "mujoco" }, real: { enabled: true, kind: "ros2" } },
    }),
    "ROS 2 · MuJoCo",
  );
  assert.equal(
    busSummaryLabel({
      buses: { sim: { enabled: true, kind: "mujoco" }, real: { enabled: true, provider: "lerobot" } },
    }),
    "LeRobot · MuJoCo",
  );
  assert.equal(robotFamilyLabelKey("aerial_quadrotor"), "Indoor quadrotor");
  assert.equal(
    worldShortName(
      {
        name: "city-sandbox",
        label: "City Sandbox (6m x 6m · Street Loop & Rooftop Helipads)",
        label_zh: "虚拟城市沙盘（6m × 6m · 地面环路与屋顶停机坪）",
      },
      "zh",
    ),
    "虚拟城市沙盘",
  );
  assert.equal(
    worldShortName(
      {
        name: "city-sandbox",
        label: "City Sandbox (6m x 6m · Street Loop & Rooftop Helipads)",
      },
      "en",
    ),
    "City Sandbox",
  );
});
