import assert from "node:assert/strict";
import test from "node:test";
import {
  bodyPolicyState,
  busSummaryLabel,
  managedPolicyIdForBody,
  robotFamilyLabelKey,
  robotHardwareProfile,
  robotShortName,
  worldGalleryItems,
  worldHeroVideo,
  worldShortName,
} from "../lib/catalog.ts";
import {
  buildDiskFolderMap,
  buildMasterBootstrapPrompt,
  buildPolicyInstallPrompt,
  buildWorkspaceMcpJson,
} from "../lib/ai-prompts.ts";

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

test("robotHardwareProfile returns Yanshi Config real sensors and NERV Pre-trained Actions label", () => {
  const so101 = robotHardwareProfile(
    {
      name: "arm-lerobot-so101",
      sensors: [
        { name: "camera:top", description: "", camera: "top", width: 640, height: 480 },
        { name: "camera:wrist", description: "", camera: "wrist", width: 640, height: 480 },
      ],
      skills: {},
    },
    "zh",
  );
  assert.equal(so101.configTagKey, "Yanshi Config");
  assert.equal(so101.usesNervPretrainedActions, false);
  assert.ok(so101.sensors.some((s) => s.spec.includes("HF867-720P")));
  assert.ok(so101.sensors.some((s) => s.spec.includes("STS3215")));

  const g1 = robotHardwareProfile(
    {
      name: "humanoid-unitree-g1",
      sensors: [
        { name: "camera:head", description: "", camera: "head_front", width: 640, height: 480 },
      ],
      managed_policy_id: "g1-29dof-turn",
      skills: {},
    },
    "en",
  );
  assert.equal(g1.usesNervPretrainedActions, true);
  assert.equal(g1.actionsTitleKey, "NERV Pre-trained Actions");
  assert.ok(g1.sensors.some((s) => s.spec.includes("RealSense D435i")));
});

test("worldGalleryItems provides curated luxury shots and respects custom gallery overrides", () => {
  assert.equal(worldGalleryItems({ name: "apt" }).length, 6);
  assert.equal(worldGalleryItems({ name: "house" }).length, 6);
  assert.equal(worldGalleryItems({ name: "city-sandbox" }).length, 4);
  const custom = worldGalleryItems({
    name: "apt",
    gallery: [{ image: "/custom.webp", caption: "Custom angle" }],
  });
  assert.equal(custom.length, 1);
  assert.equal(custom[0].image, "/custom.webp");
});

test("worldHeroVideo resolves 10s looping videos and ai-prompts renders EN/ZH bootstrap prompts", () => {
  for (const name of ["apt", "house", "city-sandbox", "tabletop-workbench", "real-world"]) {
    assert.equal(worldHeroVideo({ name }), `/worlds/${name}/hero.mp4`);
  }
  assert.equal(
    worldHeroVideo({ name: "custom", hero_video: "/custom/loop.mp4" }),
    "/custom/loop.mp4",
  );
  const folders = buildDiskFolderMap("dev");
  assert.ok(folders.some((f) => f.folder.includes("~/.nerv/dev/home/motion-policies")));
  const policyPrompt = buildPolicyInstallPrompt("zh", "dev", "g1-29dof-turn");
  assert.ok(policyPrompt.includes("HF_ENDPOINT=https://hf-mirror.com"));
  assert.ok(policyPrompt.includes("g1-29dof-turn"));
  const master = buildMasterBootstrapPrompt("en", "release", "http://127.0.0.1:8170");
  assert.ok(master.includes("/llms.txt"));
  assert.ok(master.includes("nerv mcp --workspace"));
  const mcpJson = JSON.parse(buildWorkspaceMcpJson("dev"));
  assert.deepEqual(mcpJson.mcpServers["nerv-workspace"].args, [
    "mcp",
    "--workspace",
    "--home",
    "~/.nerv/dev/home",
  ]);
});
