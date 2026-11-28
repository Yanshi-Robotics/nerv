import type { BodySpec, Registry, SensorDecl, WorldGalleryItem, WorldSpec } from "./api";

const tt = (key: string) => key;

const SHORT_NAMES: Record<string, { en: string; zh: string }> = {
  "arm-lerobot-so101": { en: "SO-101", zh: "SO-101 机械臂" },
  "drone-kite1": { en: "Kite-1", zh: "Kite-1 无人机" },
  "humanoid-unitree-g1": { en: "Unitree G1", zh: "Unitree G1 人形" },
  "mobile-lekiwi": { en: "LeKiwi Base", zh: "LeKiwi 底盘" },
  "mobile-manipulator-lekiwi": { en: "LeKiwi Arm", zh: "LeKiwi 移动臂" },
  "quadruped-unitree-go2": { en: "Unitree Go2", zh: "Unitree Go2 四足" },
};

const FAMILY_LABELS: Record<string, string> = {
  arm: tt("Desktop manipulator"),
  aerial_quadrotor: tt("Indoor quadrotor"),
  humanoid: tt("Bipedal humanoid"),
  mobile_base: tt("Mobile base"),
  mobile_manipulator: tt("Mobile manipulator"),
  quadruped: tt("Quadruped"),
};

export type RobotSensorDisplay = {
  key: string;
  name: string;
  spec: string;
};

export type RobotHardwareProfile = {
  configTagKey: string;
  sensors: RobotSensorDisplay[];
  actionsTitleKey: string;
  actionsNoteKey: string;
  usesNervPretrainedActions: boolean;
};

const ROBOT_SENSOR_OVERRIDES: Record<
  string,
  {
    configTagKey: string;
    sensors: Record<string, { en: [string, string]; zh: [string, string] }>;
    extraSensors?: { key: string; en: [string, string]; zh: [string, string] }[];
    actionsTitleKey: string;
    actionsNoteKey: string;
    usesNervPretrainedActions: boolean;
  }
> = {
  "arm-lerobot-so101": {
    configTagKey: tt("Yanshi Config"),
    sensors: {
      "camera:top": {
        en: ["Overhead Camera", "HF867-720P USB · 2.8 mm distortion-free 110°"],
        zh: ["顶视俯拍相机", "杰锐微通 HF867-720P USB · 2.8 mm 无畸变 110°"],
      },
      "camera:wrist": {
        en: ["Wrist Camera", "HF867-720P USB · 2.8 mm distortion-free 110°"],
        zh: ["腕部相机", "杰锐微通 HF867-720P USB · 2.8 mm 无畸变 110°"],
      },
    },
    extraSensors: [
      {
        key: "joints:sts3215",
        en: ["Joint Feedback", "Feetech STS3215 · 6-DoF serial bus servos"],
        zh: ["关节状态反馈", "飞特 STS3215 · 6 轴总线舵机位置回传"],
      },
    ],
    actionsTitleKey: tt("Built-in Primitives & Local Skills"),
    actionsNoteKey: tt(
      "Joint primitives run directly in sim and hardware; learned manipulation skills (ACT / SmolVLA) can be imported in Library.",
    ),
    usesNervPretrainedActions: false,
  },
  "drone-kite1": {
    configTagKey: tt("Yanshi Config"),
    sensors: {
      "camera:front": {
        en: ["Front RGB Camera", "Sony IMX219 · 640×480 · 50° FOV · 10° downward"],
        zh: ["前视 RGB 相机", "Sony IMX219 · 640×480 · 50° 视场 · 10° 下倾"],
      },
      "range:down": {
        en: ["Downward ToF Rangefinder", "MicoAir MTF-02 · 0.02–2.5 m indoor AGL"],
        zh: ["底置 ToF 测距", "MicoAir MTF-02 · 0.02–2.5 m 室内定高"],
      },
      "flow:down": {
        en: ["Downward Optical Flow", "MicoAir MTF-02 · GPS-denied indoor velocity"],
        zh: ["底置光流", "MicoAir MTF-02 · 无 GPS 室内相对速度估计"],
      },
      "imu:base": {
        en: ["6-Axis Flight IMU", "MicoAir743-AIO (PX4) · angular rate & accel"],
        zh: ["6 轴飞控 IMU", "MicoAir743-AIO（PX4）· 角速度与线加速度"],
      },
    },
    actionsTitleKey: tt("ROS 2 Flight Primitives"),
    actionsNoteKey: tt(
      "Bounded indoor flight primitives running over ROS 2 (2.2 m altitude ceiling & XY geofence).",
    ),
    usesNervPretrainedActions: false,
  },
  "mobile-lekiwi": {
    configTagKey: tt("Yanshi Config"),
    sensors: {
      "camera:front": {
        en: ["Chassis Front Camera", "HF867-720P USB · 2.8 mm distortion-free 110°"],
        zh: ["底盘前视相机", "杰锐微通 HF867-720P USB · 2.8 mm 无畸变 110°"],
      },
      "lidar:scan": {
        en: ["360° Planar LiDAR", "LDROBOT LD19 · 0.02–12.0 m directional brake"],
        zh: ["360° 平面激光雷达", "乐动 LDROBOT LD19 · 0.02–12.0 m 安全刹车"],
      },
      "imu:base": {
        en: ["9-Axis Chassis IMU", "ICM-20948 / BNO085 · Raspberry Pi 5 I2C"],
        zh: ["9 轴底盘 IMU", "ICM-20948 / BNO085 · 树莓派 5 I2C"],
      },
    },
    actionsTitleKey: tt("ROS 2 Mobility Primitives"),
    actionsNoteKey: tt(
      "Holonomic 3-omni velocity and relative move primitives with live directional LiDAR braking.",
    ),
    usesNervPretrainedActions: false,
  },
  "mobile-manipulator-lekiwi": {
    configTagKey: tt("Yanshi Config"),
    sensors: {
      "camera:front": {
        en: ["Chassis Front Camera", "HF867-720P USB · 2.8 mm distortion-free 110°"],
        zh: ["底盘前视相机", "杰锐微通 HF867-720P USB · 2.8 mm 无畸变 110°"],
      },
      "camera:wrist": {
        en: ["Arm Wrist Camera", "HF867-720P USB · 2.8 mm distortion-free 110°"],
        zh: ["车载臂腕部相机", "杰锐微通 HF867-720P USB · 2.8 mm 无畸变 110°"],
      },
      "lidar:scan": {
        en: ["360° Planar LiDAR", "LDROBOT LD19 · 0.02–12.0 m directional brake"],
        zh: ["360° 平面激光雷达", "乐动 LDROBOT LD19 · 0.02–12.0 m 安全刹车"],
      },
      "imu:base": {
        en: ["9-Axis Chassis IMU", "ICM-20948 / BNO085 · Raspberry Pi 5 I2C"],
        zh: ["9 轴底盘 IMU", "ICM-20948 / BNO085 · 树莓派 5 I2C"],
      },
    },
    actionsTitleKey: tt("ROS 2 Mobility & Arm Primitives"),
    actionsNoteKey: tt(
      "Holonomic base movement with LiDAR braking paired with onboard 6-DoF SO-101 arm telemetry.",
    ),
    usesNervPretrainedActions: false,
  },
  "humanoid-unitree-g1": {
    configTagKey: tt("NERV Sim Sensor Profile"),
    sensors: {
      "camera:head": {
        en: ["Head Forward Camera", "MuJoCo RGB · matches stock RealSense D435i viewpoint"],
        zh: ["头部前视相机", "MuJoCo 仿真 RGB · 对应真机 RealSense D435i 视角"],
      },
      "camera:ground": {
        en: ["Pelvis Downward Camera", "NERV sim mount · 640×480 · 95° vertical FOV"],
        zh: ["盆骨下视辅助相机", "NERV 仿真增配 · 640×480 · 95° 广角"],
      },
    },
    extraSensors: [
      {
        key: "safety:clearance",
        en: ["Multi-Level Clearance Scanner", "NERV sim safety layer · 8.0 m obstacle & drop guard"],
        zh: ["多层净空防撞扫描", "NERV 仿真安全层 · 8.0 m 障碍与台阶跌落防护"],
      },
    ],
    actionsTitleKey: tt("NERV Pre-trained Actions"),
    actionsNoteKey: tt(
      "Driven by NERV pre-trained locomotion policies (not Unitree factory firmware). More actions are being added, or import your own ONNX policy.",
    ),
    usesNervPretrainedActions: true,
  },
  "quadruped-unitree-go2": {
    configTagKey: tt("NERV Sim Preview"),
    sensors: {
      "camera:head": {
        en: ["Head Forward Camera", "MuJoCo preview RGB · matches front wide-angle camera"],
        zh: ["头部前视相机", "MuJoCo 预览 RGB · 对应真机前置广角视觉"],
      },
    },
    actionsTitleKey: tt("NERV Pre-trained Actions (In Validation)"),
    actionsNoteKey: tt(
      "NERV pre-trained quadruped locomotion actions remain safely locked until command bounds and stopping checks pass verification.",
    ),
    usesNervPretrainedActions: true,
  },
};

const WORLD_HERO_VIDEOS: Record<string, string> = {
  apt: "/worlds/apt/hero.mp4",
  house: "/worlds/house/hero.mp4",
  "city-sandbox": "/worlds/city-sandbox/hero.mp4",
  "tabletop-workbench": "/worlds/tabletop-workbench/hero.mp4",
  "real-world": "/worlds/real-world/hero.mp4",
};

const WORLD_GALLERIES: Record<string, WorldGalleryItem[]> = {
  apt: [
    {
      image: "/worlds/apt/gallery-01.webp",
      caption: "Triple-Bay Central Park Windows · Armchair Lounge",
      caption_zh: "三开间中央公园落地窗与休闲单椅区",
    },
    {
      image: "/worlds/apt/gallery-02.webp",
      caption: "Central Park View Dining Room · Six Articulated Chairs",
      caption_zh: "中央公园景观餐厅与实木长桌",
    },
    {
      image: "/worlds/apt/gallery-03.webp",
      caption: "63F Corner Master Suite · Panoramic Manhattan Skyline",
      caption_zh: "63 层西北转角落地窗主卧套房",
    },
    {
      image: "/worlds/apt/gallery-04.webp",
      caption: "Skyline Kitchen Island · Interactive Appliances & Props",
      caption_zh: "高空景致厨房中岛与可交互厨电",
    },
    {
      image: "/worlds/apt/gallery-05.webp",
      caption: "Double-Height 3.75 m Mezzanine Overlook",
      caption_zh: "3.75 米双层挑空大客厅俯瞰",
    },
    {
      image: "/worlds/apt/gallery-06.webp",
      caption: "232 m High-Altitude View Over Central Park",
      caption_zh: "232 米高空越过落地窗俯瞰中央公园",
    },
  ],
  house: [
    {
      image: "/worlds/house/gallery-01.webp",
      caption: "Hillside Estate Aerial · Three-Storey Residence & Courtyard",
      caption_zh: "鸟瞰三层山坡独栋别墅、庭院草坪与下沉泳池",
    },
    {
      image: "/worlds/house/gallery-02.webp",
      caption: "South Lawn Elevation · Modern Glass Facade",
      caption_zh: "宅地大草坪望向三层玻璃幕墙主楼",
    },
    {
      image: "/worlds/house/gallery-03.webp",
      caption: "Ground-Floor Open Living Room & Garden Windows",
      caption_zh: "底层开放式客厅与庭院窗景",
    },
    {
      image: "/worlds/house/gallery-04.webp",
      caption: "Modern Island Kitchen Opening to Pool Pergola",
      caption_zh: "现代中岛厨房直通泳池庭院凉亭",
    },
    {
      image: "/worlds/house/gallery-05.webp",
      caption: "Second-Floor Dual-Aspect Master Suite",
      caption_zh: "二层双面景观主卧套房",
    },
    {
      image: "/worlds/house/gallery-06.webp",
      caption: "Upper Terrace View Across Hillside Grounds",
      caption_zh: "二层露台眺望草坪、泳池与周边山坡",
    },
  ],
  "city-sandbox": [
    {
      image: "/worlds/city-sandbox/gallery-01.webp",
      caption: "6m × 6m Urban Sandbox Overview & Rooftop Helipads",
      caption_zh: "6m × 6m 虚拟城市沙盘全景与屋顶停机坪",
    },
    {
      image: "/worlds/city-sandbox/gallery-02.webp",
      caption: "Street-Level Circuit Chase View (LeKiwi)",
      caption_zh: "地面环路追随视角（LeKiwi 底盘巡航）",
    },
    {
      image: "/worlds/city-sandbox/gallery-03.webp",
      caption: "Rooftop Helipad Closeup (Kite-1 Micro-Drone)",
      caption_zh: "屋顶停机坪特写（Kite-1 室内无人机）",
    },
    {
      image: "/worlds/city-sandbox/gallery-04.webp",
      caption: "Onboard IMX219 First-Person Camera View",
      caption_zh: "机载 IMX219 前视第一视角画面",
    },
  ],
};

export function robotShortName(body: Pick<BodySpec, "name" | "label">, lang = "en"): string {
  const known = SHORT_NAMES[body.name];
  if (known) return lang === "zh" ? known.zh : known.en;
  return (body.label || body.name).split(/[（(]/)[0].trim();
}

export function worldShortName(
  world: { name: string; label?: string; label_zh?: string },
  lang = "en",
): string {
  const raw = (lang === "zh" && world.label_zh ? world.label_zh : world.label) || world.name;
  return raw.split(/[（(]/)[0].trim();
}

export function worldHeroVideo(
  world: Pick<WorldSpec, "name" | "hero_video"> | null | undefined,
): string {
  if (!world) return "";
  if (world.hero_video) return world.hero_video;
  return WORLD_HERO_VIDEOS[world.name] || "";
}

export function worldGalleryItems(
  world: Pick<WorldSpec, "name" | "gallery"> | null | undefined,
): WorldGalleryItem[] {
  if (!world) return [];
  if (Array.isArray(world.gallery) && world.gallery.length > 0) {
    return world.gallery;
  }
  return WORLD_GALLERIES[world.name] || [];
}

export function robotFamilyLabelKey(family: string): string {
  return FAMILY_LABELS[family] || family;
}

export function robotHardwareProfile(
  body: Pick<BodySpec, "name" | "sensors" | "managed_policy_id" | "skills">,
  lang = "en",
): RobotHardwareProfile {
  const override = ROBOT_SENSOR_OVERRIDES[body.name];
  const isZh = lang === "zh";
  const sensors: RobotSensorDisplay[] = (body.sensors || []).map((s: SensorDecl) => {
    const custom = override?.sensors[s.name];
    if (custom) {
      const [name, spec] = isZh ? custom.zh : custom.en;
      return { key: s.name, name, spec };
    }
    return {
      key: s.name,
      name: s.name,
      spec: s.description || "",
    };
  });
  if (override?.extraSensors) {
    for (const extra of override.extraSensors) {
      const [name, spec] = isZh ? extra.zh : extra.en;
      sensors.push({ key: extra.key, name, spec });
    }
  }
  if (override) {
    return {
      configTagKey: override.configTagKey,
      sensors,
      actionsTitleKey: override.actionsTitleKey,
      actionsNoteKey: override.actionsNoteKey,
      usesNervPretrainedActions: override.usesNervPretrainedActions,
    };
  }
  const hasManaged = Boolean(managedPolicyIdForBody(body));
  return {
    configTagKey: tt("Declared Sensor Profile"),
    sensors,
    actionsTitleKey: hasManaged ? tt("NERV Pre-trained Actions") : tt("Actions"),
    actionsNoteKey: hasManaged
      ? tt(
          "Driven by NERV pre-trained motion policies. More actions are being added, or import your own ONNX policy.",
        )
      : "",
    usesNervPretrainedActions: hasManaged,
  };
}

export function managedPolicyIdForBody(
  body: Pick<BodySpec, "managed_policy_id" | "skills" | "policy_error">,
): string {
  if (body.managed_policy_id) return body.managed_policy_id;
  for (const skill of Object.values(body.skills || {})) {
    if (skill?.policy?.startsWith("managed:")) {
      return skill.policy.slice("managed:".length);
    }
  }
  const match = body.policy_error?.match(/policy\s+([a-z0-9_-]+)/i);
  return match ? match[1] : "";
}

export type BodyPolicyState =
  | { kind: "validation_gated"; policyId: string }
  | { kind: "official_installable"; policyId: string }
  | { kind: "custom_import_needed"; policyId: string }
  | { kind: "ready"; policyId: string }
  | { kind: "none"; policyId: "" };

export function bodyPolicyState(
  body: Pick<BodySpec, "actuators" | "managed_policy_id" | "skills" | "policy_error">,
  registry: Pick<Registry, "official_policies"> | null | undefined,
): BodyPolicyState {
  const policyId = managedPolicyIdForBody(body);
  if (String(body.actuators?.deployment_status || "") === "needs_validation") {
    return { kind: "validation_gated", policyId };
  }
  if (!body.policy_error) {
    return policyId ? { kind: "ready", policyId } : { kind: "none", policyId: "" };
  }
  const official = new Set(registry?.official_policies || []);
  if (policyId && official.has(policyId)) {
    return { kind: "official_installable", policyId };
  }
  return { kind: "custom_import_needed", policyId };
}

export function busSummaryLabel(body: Pick<BodySpec, "buses">): string {
  const parts: string[] = [];
  const real = body.buses?.real;
  const sim = body.buses?.sim;
  if (real?.enabled) {
    if (real.provider?.startsWith("lerobot") || real.kind === "lerobot") parts.push("LeRobot");
    else if (real.provider === "ros2" || real.kind === "ros2") parts.push("ROS 2");
    else if (real.kind) parts.push(real.kind.toUpperCase());
  }
  if (sim?.enabled) {
    if (sim.provider === "ros2" || sim.kind === "ros2") {
      if (!parts.includes("ROS 2")) parts.push("ROS 2");
      parts.push("MuJoCo");
    } else {
      parts.push("MuJoCo");
    }
  }
  return parts.join(" · ") || "—";
}
