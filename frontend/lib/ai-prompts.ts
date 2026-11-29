import type { HostMode } from "./api";

export type { HostMode };

export function resolveNervHome(hostMode?: HostMode | null): string {
  return hostMode === "dev" ? "~/.nerv/dev/home" : "~/.nerv";
}

export function resolveHomeFlag(hostMode?: HostMode | null): string {
  return hostMode === "dev" ? " --home ~/.nerv/dev/home" : "";
}

export type DiskFolderRow = {
  id: string;
  categoryEn: string;
  categoryZh: string;
  folder: string;
  sourceEn: string;
  sourceZh: string;
  purposeEn: string;
  purposeZh: string;
};

export function buildDiskFolderMap(hostMode?: HostMode | null): DiskFolderRow[] {
  const home = resolveNervHome(hostMode);
  const isDev = hostMode === "dev";
  return [
    {
      id: "motion-policies",
      categoryEn: "NERV Pre-trained Policies (ONNX)",
      categoryZh: "NERV 预训练运动策略（ONNX）",
      folder: `${home}/motion-policies/<id>/ & ${home}/models/huggingface/<sha256>/`,
      sourceEn: "Hugging Face pinned commit (release/policy-catalog.json · HF_ENDPOINT supported)",
      sourceZh: "Hugging Face 锁定提交（支持 HF_ENDPOINT 镜像，校验 SHA-256）",
      purposeEn: "Immutable ONNX policy records, load-check receipts, and active robot bindings in motion-bindings/.",
      purposeZh: "不可变策略记录、ONNX 加载验证回执与 motion-bindings/ 绑定关系，绝不执行远端代码。",
    },
    {
      id: "lerobot-policies",
      categoryEn: "LeRobot Policies (ACT / SmolVLA)",
      categoryZh: "LeRobot 策略（ACT / SmolVLA）",
      folder: `${home}/artifacts/<policy-id>/`,
      sourceEn: "Local trained checkpoint directory or Hugging Face snapshot",
      sourceZh: "本地训练权重目录或 Hugging Face 快照",
      purposeEn: "Stores artifact.json and synthetic inference check.json for physical/sim arm skills.",
      purposeZh: "存放 artifact.json 与合成前向校验回执 check.json。",
    },
    {
      id: "scene-assets",
      categoryEn: "World Packs v2 & Scene Assets",
      categoryZh: "World Packs v2 地图包与场景资产",
      folder: `${home}/world-packs/ · ${home}/resources/worlds/<id>/<sha256>/ & ${home}/assets/`,
      sourceEn: "Official World Packs v2 (nerv worlds install-pack) or local MuJoCo scene packages",
      sourceZh: "官方纯数据 World Packs v2（nerv worlds install-pack）或本地 MuJoCo 场景资产包",
      purposeEn: "SHA-256 verified pure-data simulation worlds (world-packs/) plus immutable revisions and editable personal copies (workspaces/assets).",
      purposeZh: "经 SHA-256 校验的纯数据仿真地图包（world-packs/）与可编辑个人场景副本（workspaces/assets）。",
    },
    {
      id: "runtimes",
      categoryEn: "Runtime Components",
      categoryZh: "运行组件（独立虚拟环境）",
      folder: isDev
        ? "~/.nerv/dev/venv/<deps-hash>/ (editable dev checkout)"
        : `${home}/envs/<component-id>/<env-hash>/`,
      sourceEn: isDev
        ? "Local source checkout via scripts/dev.py"
        : "Official release manifest-v2.json wheels (sim-mujoco, driver-ros2, driver-lerobot)",
      sourceZh: isDev
        ? "本地源码开发模式（scripts/dev.py 隔离加载，不污染正式 ~/.nerv）"
        : "正式版 manifest-v2.json 组件包（sim-mujoco / driver-ros2 / driver-lerobot）",
      purposeEn: "Isolated Python 3.12 runtimes referenced by runtimes/<component>.json.",
      purposeZh: "按能力解耦的独立 Python 3.12 环境，由 runtimes/<component>.json 指针索引。",
    },
    {
      id: "workspace-state",
      categoryEn: "Projects, Worlds & MCP Pairings",
      categoryZh: "项目、世界实例与 MCP 配对",
      folder: `${home}/projects/ · ${home}/world-instances/ · ${home}/agent-connections/`,
      sourceEn: "Created locally via NERV CLI, Workspace MCP, or Console UI",
      sourceZh: "由本地 NERV CLI、Workspace MCP 或控制台生成",
      purposeEn: "Durable project revisions, world instance rosters, and 0700 local MCP credentials.",
      purposeZh: "持久化项目版本、多机世界实例状态与 0700 本地 MCP 凭据（绝不外泄）。",
    },
  ];
}

export function buildWorkspaceMcpJson(hostMode?: HostMode | null): string {
  const args = ["mcp", "--workspace"];
  if (hostMode === "dev") {
    args.push("--home", resolveNervHome(hostMode));
  }
  return JSON.stringify(
    {
      mcpServers: {
        "nerv-workspace": {
          command: "nerv",
          args,
        },
      },
    },
    null,
    2,
  );
}

export function buildPolicyInstallPrompt(
  lang: string,
  hostMode?: HostMode | null,
  policyId?: string,
): string {
  const home = resolveNervHome(hostMode);
  const flag = resolveHomeFlag(hostMode);
  const target = policyId || "g1-29dof-turn";
  if (lang === "zh") {
    return `请帮我为本地 NERV 1.0.0 安装并校验运动策略 \`${target}\`（或导入我自己的 ONNX / LeRobot 策略）：

1. 先检查当前 NERV 状态与策略目录：
   nerv status${flag}
   nerv policy catalog
   nerv policy list${flag}

2. 安装 NERV 预训练策略 \`${target}\`（从 release/policy-catalog.json 锁定提交下载，写入 ${home}/models/huggingface/ 与 ${home}/motion-policies/${target}/）：
   nerv policy install-official ${target}${flag}

   - 如果出现 DNS / 网络超时（例如 \`[Errno -3]\` 无法直连 huggingface.co），请自动改用镜像重试：
     HF_ENDPOINT=https://hf-mirror.com nerv policy install-official ${target}${flag}

3. 如果我要导入自定义 ONNX 策略，请先确认目录包含 \`policy.onnx\`、\`contract.json\`、\`release.yaml\` 且校验和匹配，然后运行：
   nerv policy import-onnx --id <policy_id> --path <abs_dir>${flag}

4. 安装完成后，请再次运行 \`nerv status${flag}\` 与 \`nerv doctor\` 确认策略状态为 \`loaded\` 且已绑定，不要修改 \`bodies/humanoid-unitree-g1/body.yaml\` 的锁定哈希，并向我汇报安装路径与验证结果。`;
  }
  return `Please install and verify the NERV 1.0.0 motion policy \`${target}\` (or import my custom ONNX / LeRobot policy):

1. Inspect the active NERV status and policy catalog:
   nerv status${flag}
   nerv policy catalog
   nerv policy list${flag}

2. Install the pinned NERV pre-trained policy \`${target}\` (downloads data-only SHA-256 verified files into ${home}/models/huggingface/ and registers under ${home}/motion-policies/${target}/):
   nerv policy install-official ${target}${flag}

   - If Hugging Face DNS/network resolution fails (e.g. \`[Errno -3]\`), retry with a mirror endpoint:
     HF_ENDPOINT=https://hf-mirror.com nerv policy install-official ${target}${flag}

3. To import my own custom ONNX policy instead, verify the directory contains \`policy.onnx\`, \`contract.json\`, and \`release.yaml\` with matching SHA-256 checksums, then run:
   nerv policy import-onnx --id <policy_id> --path <abs_dir>${flag}

4. Verify with \`nerv status${flag}\` and \`nerv doctor\`, confirm the policy is checked (\`loaded\`) and bound, do not modify locked qualification hashes, and summarize the resulting paths.`;
}

export function buildAssetCustomizePrompt(
  lang: string,
  hostMode?: HostMode | null,
): string {
  const home = resolveNervHome(hostMode);
  const flag = resolveHomeFlag(hostMode);
  if (lang === "zh") {
    return `请帮我为本地 NERV 1.0.0 安装官方 World Packs v2 仿真世界，或导入/自建新的自定义 MuJoCo 地图：

1. 查看官方 World Packs v2 目录与已安装地图（激活指针位于 ${home}/world-packs/，内容寻址缓存位于 ${home}/resources/worlds/）：
   nerv worlds catalog${flag}
   nerv worlds packs${flag}
   nerv registry

2. 一键安装全部官方纯数据 World Packs v2（或按地图 ID 安装单个地图，如 tabletop-workbench / city-sandbox / apt / house）：
   nerv worlds install-pack --all${flag}
   # 或导入本地打包好的 World Pack v2 ZIP：
   nerv worlds import-pack --path <pack.zip>${flag}

3. 如果我要导入旧版自定义场景目录或自建新 World Pack v2：
   - 遵循纯数据 \`world.yaml\` 声明（\`name\`、\`kind: sim\`、\`engine: mujoco\`、\`supports\`、\`cover\`、\`hero_video\`、\`max_robots\`，严禁包含可执行 \`.py\` 代码）。
   - 或使用 \`nerv assets import --path <abs_scene_dir_or_zip>\` + \`nerv assets check --id <imported_id>\`。
   - 完成后运行 \`nerv doctor\` 与 \`nerv status${flag}\` 确认兼容矩阵通过，再调用 \`nerv ui focus worlds/<world_name>${flag}\` 在界面中展示新地图。`;
  }
  return `Please help me install official NERV 1.0.0 World Packs v2 or import/author a custom MuJoCo world:

1. Inspect the official World Packs v2 catalog and installed packs (pointers in ${home}/world-packs/, content-addressed payloads in ${home}/resources/worlds/):
   nerv worlds catalog${flag}
   nerv worlds packs${flag}
   nerv registry

2. Install all official pure-data World Packs v2 (or install a single map such as tabletop-workbench / city-sandbox / apt / house):
   nerv worlds install-pack --all${flag}
   # Or import a local World Pack v2 archive:
   nerv worlds import-pack --path <pack.zip>${flag}

3. If importing a custom scene asset or authoring a new World Pack v2 map:
   - Declare pure-data \`world.yaml\` (\`name\`, \`kind: sim\`, \`engine: mujoco\`, \`supports\`, \`cover\`, \`hero_video\`, \`max_robots\`; zero executable \`.py\` files).
   - Or import via \`nerv assets import --path <abs_scene_dir_or_zip>\` and verify with \`nerv assets check --id <imported_id>\`.
   - Run \`nerv doctor\` and \`nerv status${flag}\` to confirm the compatibility matrix passes, then run \`nerv ui focus worlds/<world_name>${flag}\` to show it in the Console.`;
}

export function buildComponentCustomizePrompt(
  lang: string,
  hostMode?: HostMode | null,
): string {
  const home = resolveNervHome(hostMode);
  const flag = resolveHomeFlag(hostMode);
  if (lang === "zh") {
    return `请帮我检查、安装或扩展本地 NERV 1.0.0 运行组件与机器人配置：

1. 检查系统环境、受管 Python 虚拟环境与当前可用驱动（数据目录 ${home}）：
   nerv status${flag}
   nerv runtime list
   nerv env list
   nerv env doctor
   nerv doctor

2. 安装所需能力组件（正式版按需安装，互不耦合）：
   nerv runtime install sim-mujoco      # 物理仿真引擎
   nerv runtime install driver-ros2     # 纯 Python ROS 2 Jazzy 移动/无人机驱动
   nerv runtime install driver-lerobot  # LeRobot 机械臂实体驱动

3. 如果我要为 NERV 接入一台新机器人：
   - 在 \`bodies/<robot_id>/body.yaml\` 中声明 \`family\`、\`sensors\`、\`actions\`、\`buses\` 与 3D 预览资产（\`model.glb\` / \`view.json\` / \`poster.webp\`）。
   - 保持 \`src/nerv/platform/\` 平台层纯净（不得硬编码具体机型名），验证 \`nerv registry\` 与 \`pytest\` 通过。
   - **安全红线**：实体硬件连接（\`mode: real\`）、上电前安全确认与 E-STOP 必须由操作员亲手确认，绝不自动绕过。`;
  }
  return `Please help me inspect, install, or extend NERV 1.0.0 runtime components and robot profiles:

1. Audit system environment, managed Python runtimes, and registry (NERV_HOME: ${home}):
   nerv status${flag}
   nerv runtime list
   nerv env list
   nerv env doctor
   nerv doctor

2. Install decoupled capability runtimes as needed (release installs):
   nerv runtime install sim-mujoco      # MuJoCo simulation engine
   nerv runtime install driver-ros2     # Pure-Python ROS 2 Jazzy mobile/aerial driver
   nerv runtime install driver-lerobot  # LeRobot physical manipulator driver

3. To register a new robot profile in NERV:
   - Author \`bodies/<robot_id>/body.yaml\` declaring \`family\`, \`sensors\`, \`actions\`, \`buses\`, and 3D showroom preview assets (\`model.glb\`, \`view.json\`, \`poster.webp\`).
   - Keep \`src/nerv/platform/\` strictly robot-agnostic, and verify \`nerv registry\` and \`pytest\`.
   - **Safety boundary**: Physical hardware connections (\`mode: real\`), pre-flight checks, and E-STOP remain strictly human operator-gated.`;
}

export function buildMasterBootstrapPrompt(
  lang: string,
  hostMode?: HostMode | null,
  baseUrl = "http://127.0.0.1:8170",
): string {
  const home = resolveNervHome(hostMode);
  const flag = resolveHomeFlag(hostMode);
  const cleanBase = baseUrl.replace(/\/$/, "");
  if (lang === "zh") {
    return `你现在正在通过 AI-Native 接口直接操作本地 NERV 1.0.0 机器人控制平台。Web 界面主要用于实时展示、监控与安全急停，请你直接通过 MCP / CLI / 本地 API 完成项目编排与操作。

### 1. 第一步：读取机器可读总清单
请先获取当前正在运行的 NERV 实时状态与完整操作手册：
- 文档入口：\`curl -s ${cleanBase}/llms.txt\`
- 结构化 JSON：\`curl -s ${cleanBase}/api/ai/manifest\`
- 或直接运行 CLI：\`nerv status${flag}\`（当前数据目录：\`${home}\`）

### 2. 两层 MCP 接入方式
- **工作台编排 MCP（操作项目/世界/仿真启动/配对/界面跟随）**：
  \`nerv mcp --workspace${flag}\`
  暴露 17 个工具：\`nerv_status\`、\`nerv_registry\`、\`nerv_library_status\`、\`nerv_projects_list\`、\`nerv_project_create\`、\`nerv_project_launch_sim\`、\`nerv_project_stop\`、\`nerv_project_delete\`、\`nerv_worlds_list\`、\`nerv_world_create\`、\`nerv_world_start\`、\`nerv_world_stop\`、\`nerv_world_delete\`、\`nerv_agent_quick_pair\`、\`nerv_agent_connections_list\`、\`nerv_agent_connection_revoke\`、\`nerv_ui_focus\`。
- **具身控制 MCP（控制具体机器人感知与动作）**：
  先用 \`nerv_agent_quick_pair\`（或 \`nerv pair\`）签发本地凭据，再通过 \`nerv mcp --client <client_id> [--brain <brain_id>]${flag}\` 按 \`observe → acknowledge → control_acquire → task_start → action\` 闭环执行，并在 ~35s 内持续刷新 \`observe\`。

### 3. 标准自动化工作流示例
1. 调用 \`nerv_registry\` 检查兼容的 \`(robot, world)\` 组合与策略就绪度（若缺地图，先运行 \`nerv worlds install-pack --all${flag}\`；若缺策略，运行 \`nerv policy install-official g1-29dof-turn${flag}\`，网络受限时加 \`HF_ENDPOINT=https://hf-mirror.com\`）。
2. 调用 \`nerv_project_create\` 创建仿真项目，再调用 \`nerv_project_launch_sim\` 启动物理仿真。
3. 调用 \`nerv_ui_focus\`（例如 \`route: "project/<project_id>"\`）让浏览器展示页自动切换到正在运行的项目，方便我实时观看。
4. 配对具身控制 MCP 后开始观察与有界动作执行；任务结束后停止仿真并汇报结果。

### 4. 不可逾越的安全边界
- **严禁**自动连接或上电实体机器人（\`mode: "real"\` 始终由我本人亲手核验并确认）。
- **严禁**绕过 \`observe → acknowledge\` 视觉监护回执、强行清除 E-STOP 或打印/外泄 \`${home}/agent-connections/\` 中的任何凭据 token。`;
  }
  return `You are operating my local NERV 1.0.0 AI-Native Robotics Control Platform. The Web Console acts primarily as a visual showroom, live telemetry monitor, and human safety console — please operate NERV directly via MCP, CLI, or loopback HTTP.

### 1. Bootstrap & Live Self-Discovery
Start by fetching the live machine-readable manifest from the running Host:
- Plain-text handbook: \`curl -s ${cleanBase}/llms.txt\`
- Structured JSON manifest: \`curl -s ${cleanBase}/api/ai/manifest\`
- CLI status snapshot: \`nerv status${flag}\` (active NERV_HOME: \`${home}\`)

### 2. Two-Layer MCP Architecture
- **Workspace Control MCP (operate projects, worlds, sim launch, pairing, & UI display focus)**:
  \`nerv mcp --workspace${flag}\`
  Exposes 17 tools: \`nerv_status\`, \`nerv_registry\`, \`nerv_library_status\`, \`nerv_projects_list\`, \`nerv_project_create\`, \`nerv_project_launch_sim\`, \`nerv_project_stop\`, \`nerv_project_delete\`, \`nerv_worlds_list\`, \`nerv_world_create\`, \`nerv_world_start\`, \`nerv_world_stop\`, \`nerv_world_delete\`, \`nerv_agent_quick_pair\`, \`nerv_agent_connections_list\`, \`nerv_agent_connection_revoke\`, \`nerv_ui_focus\`.
- **Embodied Robot Brain MCP (perceive cameras/sensors & execute bounded actions)**:
  Issue a scoped local credential via \`nerv_agent_quick_pair\` (or \`nerv pair\`), then connect \`nerv mcp --client <client_id> [--brain <brain_id>]${flag}\` and follow \`observe → acknowledge → control_acquire → task_start → action\`, refreshing \`observe\` within the ~35s TTL watchdog.

### 3. Standard AI-Native Workflow
1. Call \`nerv_registry\` to verify compatible \`(robot, world)\` pairs and policy readiness (if maps are missing, run \`nerv worlds install-pack --all${flag}\`; if a policy is missing, run \`nerv policy install-official g1-29dof-turn${flag}\`, adding \`HF_ENDPOINT=https://hf-mirror.com\` if needed).
2. Call \`nerv_project_create\` and \`nerv_project_launch_sim\` to start the physics simulation.
3. Call \`nerv_ui_focus\` (e.g. \`route: "project/<project_id>"\`) so my open Web Console automatically displays the live project.
4. Attach Robot Brain MCP to observe and run bounded actions; stop cleanly when done.

### 4. Non-Negotiable Safety Boundaries
- **NEVER** auto-connect or power physical hardware (\`mode: "real"\` always requires explicit human pre-flight approval).
- **NEVER** bypass \`observe → acknowledge\` supervision receipts, override human E-STOP, or print/exfiltrate bearer tokens from \`${home}/agent-connections/\`.`;
}
