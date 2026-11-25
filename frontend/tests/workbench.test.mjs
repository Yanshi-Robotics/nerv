import { test } from "node:test";
import assert from "node:assert/strict";
import {
  buildRobotCameraSet,
  canAgentControlProject,
  clampChaseView,
  classifyLidarDistance,
  computeDriveArgs,
  detectControllers,
  extractConflictWorldId,
  extractMeasuredArmState,
  extractTelemetry,
  filterCameraSensors,
  filterLaunchBlockingIssues,
  formatSupervisionStatus,
  isCameraSensor,
  isRobotOwnedCamera,
  isTextEditableTarget,
  localizeError,
  orderCameraSensors,
  resolveControlMode,
} from "../lib/workbench.ts";

// ---- Camera filtering & alias ownership (C4, BUG-6, C10) -----------------------------------

test("camera sensor filter strictly keeps unique camera:* streams and excludes non-camera sensors", () => {
  const mixed = [
    "camera:front",
    "lidar:scan",
    "imu:base",
    "camera:wrist",
    "range:down",
    "flow:down",
    "camera:front",
    "camera:",
    "",
  ];
  assert.deepEqual(filterCameraSensors(mixed), ["camera:front", "camera:wrist"]);
  assert.deepEqual(filterCameraSensors(null), []);
  assert.equal(isCameraSensor("camera:top"), true);
  assert.equal(isCameraSensor("lidar:scan"), false);
  assert.equal(isCameraSensor("camera:"), false);
});

test("robot camera ownership set matches both sensor.name and camera:<sensor.camera> aliases", () => {
  const sensors = [
    { name: "camera:front", camera: "front_camera", description: "", width: 640, height: 480 },
    { name: "camera:wrist", camera: "wrist", description: "", width: 640, height: 480 },
    { name: "lidar:scan", camera: "", description: "", width: 0, height: 0 },
    { name: "imu:base", camera: "", description: "", width: 0, height: 0 },
  ];
  const owned = buildRobotCameraSet(sensors);
  assert.equal(owned.has("camera:front"), true);
  assert.equal(owned.has("camera:front_camera"), true);
  assert.equal(owned.has("camera:wrist"), true);
  assert.equal(owned.has("lidar:scan"), false);
  assert.equal(owned.has("imu:base"), false);

  assert.equal(isRobotOwnedCamera("camera:front", owned), true);
  assert.equal(isRobotOwnedCamera("camera:front_camera", owned), true);
  assert.equal(isRobotOwnedCamera("front_camera", owned), true);
  assert.equal(isRobotOwnedCamera("camera:overview", owned), false);

  const ordered = orderCameraSensors(
    ["camera:overview", "lidar:scan", "camera:wrist", "camera:front_camera", "imu:base"],
    sensors,
  );
  assert.deepEqual(ordered, ["camera:front_camera", "camera:wrist", "camera:overview"]);
});

// ---- Telemetry extraction (key-driven, zero robot hardcoding) ------------------------------

test("LiDAR distance thresholds classify safe (>1.0m), caution (0.35-1.0m), and brake (<0.35m)", () => {
  assert.equal(classifyLidarDistance(1.01), "safe");
  assert.equal(classifyLidarDistance(1.0), "caution");
  assert.equal(classifyLidarDistance(0.35), "caution");
  assert.equal(classifyLidarDistance(0.349), "brake");
  assert.equal(classifyLidarDistance(null), "unknown");
});

test("extractTelemetry parses ROS 2 LiDAR, odometry, IMU, and converts joint_states rad to deg", () => {
  const snap = extractTelemetry({
    lidar: {
      front_m: 1.42,
      overall_min_m: 0.29,
      sectors_12: [
        { center_deg: 0, min_m: 1.42, valid_rays: 30 },
        { center_deg: 30, min_m: 0.6, valid_rays: 28 },
        { center_deg: 60, min_m: 0.29, valid_rays: 25 },
      ],
    },
    odometry: {
      linear_vx_m_s: 0.18,
      linear_vy_m_s: -0.05,
      angular_wz_rad_s: 0.42,
    },
    joint_states: {
      names: ["arm_pan", "arm_lift"],
      positions_rad: [Math.PI / 2, -Math.PI],
    },
    imu: {
      angular_velocity_rad_s: [0.0, 0.0, 0.5],
      linear_acceleration_m_s2: [0.0, 0.0, 9.81],
    },
  });

  assert.equal(snap.hasData, true);
  assert.equal(snap.lidar?.frontM, 1.42);
  assert.equal(snap.lidar?.minM, 0.29);
  assert.equal(snap.lidar?.brakeAlert, true);
  assert.deepEqual(
    snap.lidar?.sectors.map((s) => s.severity),
    ["safe", "caution", "brake"],
  );
  assert.deepEqual(snap.odometry, { vx: 0.18, vy: -0.05, vz: null, wz: 0.42 });
  assert.deepEqual(snap.joints, [
    { name: "arm_pan", deg: 90 },
    { name: "arm_lift", deg: -180 },
  ]);
  assert.equal(snap.imu?.active, true);
  assert.equal(snap.imu?.tiltDeg, 0);
  assert.equal(snap.imu?.angVelNorm, 0.5);
});

test("extractTelemetry parses arm joints_deg, gripper_percent, humanoid clearance, and held/fallen", () => {
  const armSnap = extractTelemetry({
    joints_deg: { shoulder_pan: 12.34, elbow_flex: -45.6 },
    limits_deg: { shoulder_pan: [-110, 110], elbow_flex: [-100, 100] },
    gripper_percent: 64.5,
    held: true,
    hold_reason: "operator",
  });
  assert.deepEqual(armSnap.joints, [
    { name: "shoulder_pan", deg: 12.3, limits: [-110, 110] },
    { name: "elbow_flex", deg: -45.6, limits: [-100, 100] },
  ]);
  assert.equal(armSnap.gripperPercent, 64.5);
  assert.equal(armSnap.held, true);
  assert.equal(armSnap.fallen, false);

  const humanoidSnap = extractTelemetry({
    clearance_m: { front: 2.1, left: 0.72, right: 1.4 },
    front_cone_m: 1.85,
    heading_deg: -42.5,
    fallen: true,
  });
  assert.deepEqual(humanoidSnap.clearance, {
    frontConeM: 1.85,
    minClearanceM: 0.72,
    headingDeg: -42.5,
  });
  assert.equal(humanoidSnap.fallen, true);

  const emptySnap = extractTelemetry(null);
  assert.equal(emptySnap.hasData, false);
  assert.equal(emptySnap.held, false);
});

// ---- Schema-driven controller detection (zero robot hardcoding) ----------------------------

test("detectControllers and computeDriveArgs adapt to holonomic vs differential drive_velocity schemas", () => {
  const holonomicTools = [
    {
      domain: "robot_actions",
      name: "drive_velocity",
      kind: "primitive",
      origin: "body",
      node: "body:rover",
      description: "",
      parameters: {
        type: "object",
        properties: {
          vx_m_s: { type: "number", minimum: -0.3, maximum: 0.3 },
          vy_m_s: { type: "number", minimum: -0.3, maximum: 0.3 },
          wz_rad_s: { type: "number", minimum: -1.5, maximum: 1.5 },
          duration_s: { type: "number", minimum: 0.1, maximum: 10.0 },
        },
      },
    },
  ];
  const detected = detectControllers(holonomicTools);
  assert.ok(detected.driveVelocity);
  assert.equal(detected.driveVelocity.canStrafe, true);
  assert.equal(detected.driveVelocity.defaultDuration, 2.5);
  assert.deepEqual(computeDriveArgs(detected.driveVelocity, "left", 0.5), {
    vx_m_s: 0,
    vy_m_s: 0.15,
    wz_rad_s: 0,
    duration_s: 2.5,
  });
  assert.deepEqual(computeDriveArgs(detected.driveVelocity, "turn_right", 1.0), {
    vx_m_s: 0,
    vy_m_s: 0,
    wz_rad_s: -1.5,
    duration_s: 2.5,
  });

  // Differential drive (vy_m_s max === 0): A/D should rotate instead of strafe
  const diffTools = [
    {
      ...holonomicTools[0],
      parameters: {
        type: "object",
        properties: {
          vx_m_s: { type: "number", minimum: -0.4, maximum: 0.4 },
          vy_m_s: { type: "number", minimum: 0, maximum: 0 },
          wz_rad_s: { type: "number", minimum: -1.0, maximum: 1.0 },
          duration_s: { type: "number", minimum: 0.1, maximum: 2.0 },
        },
      },
    },
  ];
  const diff = detectControllers(diffTools);
  assert.ok(diff.driveVelocity);
  assert.equal(diff.driveVelocity.canStrafe, false);
  assert.equal(diff.driveVelocity.defaultDuration, 2.0);
  assert.deepEqual(computeDriveArgs(diff.driveVelocity, "left", 0.5), {
    vx_m_s: 0,
    vy_m_s: 0,
    wz_rad_s: 0.5,
    duration_s: 2.0,
  });
});

test("detectControllers detects stride pad, joint+gripper rack, and x-speech-aliases skills", () => {
  const strideTools = [
    {
      domain: "robot_actions",
      name: "move_forward",
      kind: "skill",
      origin: "body",
      node: "body:biped",
      description: "",
      parameters: { properties: { meters: { type: "number", minimum: 0, maximum: 1.5, default: 1.0 } } },
    },
    {
      domain: "robot_actions",
      name: "turn_left",
      kind: "skill",
      origin: "body",
      node: "body:biped",
      description: "",
      parameters: { properties: { degrees: { type: "number", minimum: 0, maximum: 180, default: 45 } } },
    },
    {
      domain: "robot_actions",
      name: "turn_right",
      kind: "skill",
      origin: "body",
      node: "body:biped",
      description: "",
      parameters: { properties: { degrees: { type: "number", minimum: 0, maximum: 180, default: 45 } } },
    },
  ];
  const strideRes = detectControllers(strideTools);
  assert.ok(strideRes.stride);
  assert.deepEqual(strideRes.stride.forward.presets, [0.5, 1.0]);
  assert.deepEqual(strideRes.stride.left.presets, [30, 45, 90]);
  assert.equal(strideRes.driveVelocity, null);
  assert.equal(strideRes.jointRack, null);

  const armTools = [
    {
      domain: "robot_actions",
      name: "move_joints",
      kind: "primitive",
      origin: "body",
      node: "body:arm",
      description: "",
      parameters: { properties: { duration_s: { type: "number", minimum: 0.3, maximum: 10, default: 2.0 } } },
    },
    {
      domain: "robot_actions",
      name: "set_gripper",
      kind: "primitive",
      origin: "body",
      node: "body:arm",
      description: "",
      parameters: { properties: { percent: { type: "number", minimum: 0, maximum: 100 } } },
    },
    {
      domain: "robot_actions",
      name: "pick_item",
      kind: "skill",
      origin: "body",
      node: "body:arm",
      description: "",
      parameters: {
        properties: {
          task: {
            type: "string",
            "x-nerv-task-goal": true,
            "x-speech-aliases": { snack: "put snack in box" },
          },
        },
      },
    },
  ];
  const armRes = detectControllers(armTools);
  assert.ok(armRes.jointRack);
  assert.equal(armRes.jointRack.durationDefault, 2.0);
  assert.equal(armRes.jointRack.nudgeStepDeg, 10);
  assert.equal(armRes.speechSkills.length, 1);
  assert.equal(armRes.speechSkills[0].name, "pick_item");
});

// ---- Control Mode, Supervision, Chase Clamping, and Error Localization ---------------------

test("control mode, supervision liveness, chase view bounds, and error localization behave reliably", () => {
  assert.equal(resolveControlMode(false, { accepting: false, owner_id: null }), "observe");
  assert.equal(resolveControlMode(true, { accepting: false, owner_id: null }), "manual");
  assert.equal(resolveControlMode(true, { accepting: true, owner_id: "agent_1" }), "agent");
  assert.equal(resolveControlMode(false, { accepting: true, owner_id: "agent_1" }), "observe");

  const t = (k, vars) => {
    let out = k;
    if (vars) for (const [vk, vv] of Object.entries(vars)) out = out.replaceAll(`{${vk}}`, String(vv));
    return out;
  };
  const confirmed = formatSupervisionStatus(
    { supervision_state: "confirmed", last_acknowledged_at: 1000 },
    1007_000,
    t,
  );
  assert.equal(confirmed.tone, "live");
  assert.equal(confirmed.label, "Agent watching · 7s ago");
  assert.equal(formatSupervisionStatus({ supervision_state: "expired" }, 1000, t).tone, "warn");
  assert.equal(formatSupervisionStatus(null, 1000, t).tone, "neutral");

  assert.deepEqual(clampChaseView({ zoom: 0.1, yaw: -30, pitch: -120 }), {
    zoom: 0.4,
    yaw: 330,
    pitch: -85,
  });
  assert.deepEqual(clampChaseView({ zoom: 9, yaw: 725, pitch: 50 }), {
    zoom: 4,
    yaw: 5,
    pitch: 20,
  });

  const conflictMsg = localizeError({ code: "single_active_world_conflict" }, t);
  assert.match(conflictMsg, /already running/i);
  const closeMsg = localizeError(new Error("Confirm device disconnect before another preparation"), t);
  assert.match(closeMsg, /Retry safe disconnect/i);
});

// ---- Real-Backend Readiness, Real LeRobot Arm State, Agent Scope, & Keyboard Focus ---------

test("filterLaunchBlockingIssues ignores launch-resolvable lifecycle states and keeps structural errors", () => {
  const unlaunchedIssues = [
    { code: "simulation_resource_required", destination: "worlds" },
    { code: "world_unavailable", destination: "worlds" },
    { code: "runtime_unavailable", destination: "robots" },
  ];
  assert.deepEqual(filterLaunchBlockingIssues(unlaunchedIssues), []);

  const mixed = [
    ...unlaunchedIssues,
    { code: "robot_missing", destination: "robots" },
    { code: "incompatible_world", destination: "worlds" },
  ];
  assert.deepEqual(
    filterLaunchBlockingIssues(mixed).map((i) => i.code),
    ["robot_missing", "incompatible_world"],
  );
  assert.deepEqual(filterLaunchBlockingIssues(undefined), []);
});

test("extractTelemetry, extractMeasuredArmState, and detectControllers support real LeRobot joint_positions and duration_s", () => {
  const realState = {
    prepared: true,
    joint_positions: {
      "shoulder_pan.pos": 15.24,
      "shoulder_lift.pos": -20.0,
      "elbow_flex.pos": 35.5,
      "gripper.pos": 62.4,
    },
    frame_seq: 10,
    instance_id: "ep_real",
  };
  const snap = extractTelemetry(realState);
  assert.deepEqual(snap.joints, [
    { name: "shoulder_pan", deg: 15.2, limits: undefined },
    { name: "shoulder_lift", deg: -20, limits: undefined },
    { name: "elbow_flex", deg: 35.5, limits: undefined },
  ]);
  assert.equal(snap.gripperPercent, 62.4);

  const arm = extractMeasuredArmState(realState, ["shoulder_pan", "shoulder_lift", "elbow_flex"]);
  assert.deepEqual(arm.joints, { shoulder_pan: 15.2, shoulder_lift: -20, elbow_flex: 35.5 });
  assert.equal(arm.gripperPercent, 62);
  assert.deepEqual(arm.jointNames, ["shoulder_pan", "shoulder_lift", "elbow_flex"]);

  const realTools = [
    {
      domain: "robot_actions",
      name: "move_joints",
      kind: "primitive",
      origin: "body",
      node: "body:real",
      description: "",
      parameters: {
        properties: {
          targets: {
            type: "object",
            properties: { shoulder_pan: { type: "number" }, elbow_flex: { type: "number" } },
          },
          duration_s: { type: "number", minimum: 0.3, maximum: 10 },
        },
      },
    },
    {
      domain: "robot_actions",
      name: "nudge_joints",
      kind: "primitive",
      origin: "body",
      node: "body:real",
      description: "",
      parameters: {
        properties: {
          targets: { type: "object" },
          duration_s: { type: "number", minimum: 0.3, maximum: 10 },
        },
      },
    },
    {
      domain: "robot_actions",
      name: "set_gripper",
      kind: "primitive",
      origin: "body",
      node: "body:real",
      description: "",
      parameters: {
        properties: {
          percent: { type: "number", minimum: 0, maximum: 100 },
          duration_s: { type: "number", minimum: 0.3, maximum: 10 },
        },
      },
    },
  ];
  const detected = detectControllers(realTools);
  assert.ok(detected.jointRack);
  assert.ok(detected.jointRack.nudgeJointsTool);
  assert.equal(detected.jointRack.setGripperHasDuration, true);
  assert.equal(detected.jointRack.setGripperDurationDefault, 1.0);
  assert.deepEqual(detected.jointRack.schemaJointNames, ["shoulder_pan", "elbow_flex"]);
});

test("canAgentControlProject, extractConflictWorldId, and isTextEditableTarget enforce exact safety bounds", () => {
  assert.equal(
    canAgentControlProject({ revoked: false, permissions: ["observe", "control"], projects: ["p1"] }, "p1"),
    true,
  );
  // World-grant-only agent cannot be handed direct project control
  assert.equal(
    canAgentControlProject({ revoked: false, permissions: ["observe", "control"], projects: [] }, "p1"),
    false,
  );
  assert.equal(
    canAgentControlProject({ revoked: false, permissions: ["observe"], projects: ["p1"] }, "p1"),
    false,
  );
  assert.equal(
    canAgentControlProject({ revoked: true, permissions: ["observe", "control"], projects: ["p1"] }, "p1"),
    false,
  );

  assert.equal(extractConflictWorldId({ payload: { world_instance_id: "wi_1" } }), "wi_1");
  assert.equal(extractConflictWorldId({ payload: { detail: { world_instance_id: "wi_2" } } }), "wi_2");
  assert.equal(extractConflictWorldId({}), "");

  // Checkbox must NOT swallow WASD; text/number/textarea/select MUST block WASD
  assert.equal(isTextEditableTarget({ tagName: "INPUT", type: "checkbox" }, "w"), false);
  assert.equal(isTextEditableTarget({ tagName: "INPUT", type: "text" }, "w"), true);
  assert.equal(isTextEditableTarget({ tagName: "INPUT", type: "number" }, "w"), true);
  assert.equal(isTextEditableTarget({ tagName: "TEXTAREA" }, "w"), true);
  assert.equal(isTextEditableTarget({ tagName: "SELECT" }, "w"), true);
  assert.equal(isTextEditableTarget({ tagName: "INPUT", type: "range" }, "w"), false);
  assert.equal(isTextEditableTarget({ tagName: "INPUT", type: "range" }, "ArrowLeft"), true);
});
