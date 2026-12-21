# NERV

[![Python](https://img.shields.io/badge/Python-3.12-3776AB)](../../pyproject.toml) [![Release](https://img.shields.io/badge/Release-v1.0.0-16a34a)](../../CHANGELOG.md) [![License](https://img.shields.io/badge/License-MITNC--1.0-blue)](../../LICENSE)

[English](../../README.md) · [简体中文](README.md)

**NERV 是模型无关、AI 原生的机器人平台，为外部 Agent 与多机群控编排器连接真实设备与虚拟世界。** 你可以继续使用熟悉的 Agent 或独立群控编排器；NERV 提供传感器观测、有界技能、策略执行、操作员安全控制、一次性观测回执、即时急停、Workspace MCP 自动化与可追溯运行记录。

**Brain Core 随 NERV 安装，不包含 AI Agent、模型 Provider 或对话循环。** 外部 Agent（如 Gemini / Antigravity、Codex、自定义 Python MCP 客户端，或独立配套群控宿主 `nerv-harness`）负责理解、规划、模型调用与上下文；Brain Core 管理持久 World、Robot 和规范 Brain 身份、约 35 秒观测回执、授权与任务；模块化能力运行时（`sim-mujoco`、`driver-ros2`、`driver-lerobot`、`driver-lerobot-smolvla`）负责硬件驱动、ACT／步态推理、控制循环与本地停止。

### NERV 1.0.0 核心特性

- **AI 原生控制平面**：双层 MCP 桥接（`nerv mcp --workspace` 17 个工作区自动化工具 + `nerv mcp` 两阶段机器人大脑契约）、`/llms.txt`、`/api/ai/manifest`、可开关的 **AI 画面跟随**（`/api/ui/focus`）、扩展 CLI 与顶级 **面向 AI**（`#for-ai`）导航页。
- **模块化能力运行时与纯数据 World Packs v2**：独立隔离 `host`、`sim-mujoco`、`driver-ros2`、`driver-lerobot`、`driver-lerobot-smolvla` 环境，前端静态包与 Python 解耦，提供 4 个 SHA-256 校验的纯数据世界包（`tabletop-workbench`、`city-sandbox`、`apt`、`house`），以及支持原地原子升级与 `nerv rollback` 回滚的 `nerv-installer.pyz`。
- **GPU 高清 / 1080p / 2K 仿真工作台**：支持手动选择 `自动 / GPU / CPU` 渲染引擎与按显卡分档的免重启实时画质切换（`450p / 720p / 1080p / 2K`），右上角提供画质、语言与主题快捷切换；第三人称视口支持自动追踪 / 自由视角、左键旋转、无跳变右键平移、有界滚轮缩放与多机 2D 战术小地图，并提供一键解除安全锁定恢复控制。
- **并发与安全加固**：根除 ROS 2 / LeRobot `supervise()` ABBA 死锁、解耦 `ManagedExecutions` 清理锁、独立世界健康巡检线程、增加项目启动互斥锁与前端单飞轮询，并对齐宇树 G1 跨技能策略哈希至 Hugging Face 官方目录，同时保持 13 个 SHA-256 锁定宇树 G1 文件（`mujoco==3.12.0`、`numpy==2.5.2`、`onnxruntime==1.31.0`）原封不动。详见 [CHANGELOG.md](../../CHANGELOG.md) 与[0.9.1 验收历史](brain-core-091.md#当前本地验收)。

<div align="center"><img src="../../assets/readme/images/dual-agent-091-demo.gif" alt="NERV 共享 apt 世界中两台宇树 G1 人形机器人协作导航加速预览" width="960"></div>

共享世界双机宇树 G1 导航仿真加速预览（1.7× 速度）。正式候选 25 三轮验收的全身到达与稳定停止均由独立物理证据核验，视频片段不等于评分。

<details>
<summary>候选 25 正式 CPU 仿真评分的原始头部相机选帧</summary>
<div align="center"><img src="../../assets/readme/images/dual-agent-091.jpg" alt="候选25正式CPU仿真验收的原始头部相机选帧，两台G1在客厅中分别看到对方" width="960"></div>
<p>0.9.1 正式 CPU 仿真验收的原始相机选帧，经排版用于展示。两路视图分别采集，不是同步双目；全身到达和稳定停止由独立物理证据核验，单张画面不等于评分。</p>
</details>

[接入 Agent](mcp.md) · [架构](architecture.md) · [SO-101 设置](so101-setup.md) · [资产](../../guides/assets.md) · [路线图](ROADMAP.md) · [开发历史](brain-core-091.md#开发历史)

下方命令安装 **NERV 1.0.0 正式版**。Linux 仿真（CPU 与 GPU）、Workspace／Robot Brain MCP、模块化能力运行时、纯数据 World Packs v2 与原地升级均已通过端到端验收；真机硬件实测、Windows／macOS 实机验证及宇树 Go2 运动部署契约仍作为独立操作员门禁保持未验证声明。

<div align="center"><img src="../../assets/readme/diagrams/zh/platform-091.svg" alt="外部Agent通过NERV Brain Core管理身份和授权，由Runtime控制设备与共享仿真" width="960"></div>

## 安装与启动

GitHub 安装器管理 Python、uv 和预构建界面。普通用户无需安装 Node.js、克隆源码或另开 LeRobot 终端；仿真与硬件组件按需安装。

Linux／macOS：

```bash
curl -fsSL https://github.com/Yanshi-Robotics/nerv/releases/latest/download/install.sh | sh
```

Windows PowerShell（实验性支持）：

```powershell
irm https://github.com/Yanshi-Robotics/nerv/releases/latest/download/install.ps1 | iex
```

打开新终端，运行 `nerv`，默认打开 [http://127.0.0.1:8170](http://127.0.0.1:8170)。启动不会连接电机、授权运动或重放中断的任务。没有桌面的终端可使用 `nerv serve --no-browser`；Ctrl+C 请求正常退出。

从 **0.9.1** 升级至 **1.0.0** 只需执行一次 `install.sh`（或 `install.ps1`），安装器会自动迁移旧运行时名称（`so101-sim → sim-mujoco`、`lerobot0.6.1 → driver-lerobot`）并保留项目、凭据与完整 `nerv rollback` 回滚能力；自 `1.0.0` 起后续升级均直接使用 `nerv update`。源码开发通过 `python3 -B scripts/dev.py` 运行于隔离目录 `~/.nerv/dev/`，不触碰已安装的 `~/.nerv`；详见[贡献说明](../../CONTRIBUTING.md)。

## NERV 生态架构

<div align="center"><img src="../../assets/readme/diagrams/zh/ecosystem-091.svg" alt="NERV 四仓生态架构：nerv 核心、nerv-assets 资产子模块、nerv-policies 策略契约货架与配套 nerv-harness 群控宿主" width="960"></div>

| 仓库 | 可见性 | 定位 | 与 `nerv` 的耦合方式 |
|---|---|---|---|
| `nerv`（本仓库） | 公开（核心） | Host、Brain Core、Runtime SDK、共享 World、Workspace 与 Brain MCP、安全互锁、Web 控制台与 CLI | 平台核心；零内嵌 LLM 循环 |
| [nerv-assets](https://github.com/Yanshi-Robotics/nerv-assets) | 公开 | 纯数据 World Packs v2（`apt`、`house`、`tabletop-workbench`、`city-sandbox`）与机器人展厅／仿真资产 | 固定 `nerv-assets/` 子模块与可下载的 `worlds-v1.0.0` 世界包（纯几何与物理） |
| [nerv-policies](https://github.com/Yanshi-Robotics/nerv-policies) | 公开 | 版本化运动 ONNX 权重、`contract.json` 与 `release.yaml` 执行器清单 | 通过 `nerv policy`（支持 `HF_ENDPOINT` 镜像）安装并按 `body.yaml` 哈希校验 |
| `nerv-harness` | 配套生态 | 独立多智能体群控宿主（只追加留言板、35 秒回执看门狗、只读监控器） | 仅通过标准 NERV MCP（`stdio`）外部接入；绝不绕过操作员安全门禁 |

## 创建项目并连接 Agent

1. 打开控制台，通过 `nerv runtime install <组件>`（或在 **资源库 → 组件**）按需安装模块化能力运行时（`sim-mujoco`、`driver-ros2`、`driver-lerobot`），通过 `nerv worlds install-pack --all` 安装官方纯数据世界包，或在 **机器人** 中登记真机设备。
2. 新建 Sim 或 Real Project，选择机器人、地图和执行结构，无需 NERV 聊天密钥。
3. 打开 **编排（Orchestrator）**（`#orchestrator`）、**面向 AI**（`#for-ai`）或 **智能体（Agents）**（`#agents`），选择 Workspace MCP 自动化、模式 A（单机项目大脑接入）、模式 B（多机共享世界动态分配）或自定义 Python MCP SDK 客户端。
4. 在 MCP 客户端中配置本地 stdio 桥接命令：

   ```bash
   # 工作区自动化（17 个工具：项目、世界、配对与界面跟随）
   nerv mcp --workspace
   # 模式 A（绑定到单个项目大脑）
   nerv mcp --brain BRAIN_ID --client CLIENT_ID
   # 模式 B（未绑定第一阶段发现模式，用于多机共享世界动态分配）
   nerv mcp --client CLIENT_ID
   ```

5. 多机仿真时先创建并启动共享世界，再向已配对编排器授予兼容模板、配额与无碰撞出生点。未绑定桥接器依次调用 `platform_describe → robot_allocate → operation_get → brain_attach` 后启动 Run，并由操作者核对控制方案与授权运动。

桥接器连接已经运行的 Host（连接本地 `scripts/dev.py` 开发实例时附加 `--home ~/.nerv/dev/home`），不另起机器人服务，也不自动给硬件上电。详见 [MCP 指南](mcp.md)（5 个发现工具 + 16 个现役绑定工具、35 秒观测回执、请求 ID 与撤销方式）。

没有 Agent 或模型密钥，操作者仍可在工作台内安装资源、配置设备、查看观测，并直接使用允许的固定策略或手动控制。

## 在世界中工作

控制台集中展示**首页、项目、机器人、世界、编排、智能体、面向 AI、资源库和设置**，并在顶栏右上角提供**画质与 GPU 渲染、语言、主题**快捷切换。**机器人** 3D 展厅呈现全部 6 款机器人（`arm-lerobot-so101`、`mobile-lekiwi`、`mobile-manipulator-lekiwi`、`humanoid-unitree-g1`、`quadruped-unitree-go2`、`drone-kite1`）的 Draco `.glb` 模型、传感器规格与兼容地图；**世界** 画廊提供 `real-world` 以及 4 个纯数据 World Packs v2（`tabletop-workbench`、`city-sandbox`、`apt`、`house`）的无缝循环预览。

进入运行中的仿真工作台后：
- **实时 GPU 画质切换**：点击视口右上角画质胶囊即可在 `自动`、`450p`、`720p HD`、`1080p FHD` 与 `2K QHD`（`2560×1440`）间免重启实时切换，亦可在浮窗或**设置 → 通用**手动切换 `自动 / GPU / CPU` 渲染引擎。操作员视口高清通道与发给 Agent 的 `640×480` 机器人传感器完全隔离。
- **第三人称自由视角与多机小地图**：支持一键切换**自动追踪**与**自由视角**，左键旋转、右键／中键／Shift+左键无跳变平移、有界滚轮缩放、双击重置；多机器人同场时右下角自动展开 2D 战术小地图，实时显示全部机器人朝向并可一键切换查看视角。
- **明确授权与安全恢复**：在**观察 / 手动控制 / 智能体**模式间清晰切换；停止任务、急停与一键**解除锁定并恢复手动控制**保持独立操作边界。

<div align="center"><img src="../../assets/readme/project-world-090-zh.jpg" alt="SO-101 仿真工作台，包含总览画面、顶部与腕部监视框、停止控件及带来源的 MCP 观测说明" width="1100"></div>

工作台中的 SO-101 仿真 Run（未授权运动）。仅有观测权限的 MCP SDK 客户端收到两幅相机图像后发布了画面中的说明；界面中的相机显示方式不会改变交给 Agent 的原始传感器图像。

## 项目、运行与任务历史

Project 保存机器人、环境、执行结构、布局和修订。Run 记录针对已有 Robot、Brain、World 或设备连接的一段执行；这些资源拥有独立生命周期。Task 是锁定配置与授权的目标任务，Execution 是任务中的一次策略或有限动作执行。

<div align="center"><img src="../../assets/readme/diagrams/zh/lifecycle-091.svg" alt="Project 包含当前与历史 Run，Run 中的 Task 可以包含多个 Execution" width="960"></div>

再次打开项目会恢复配置和历史，并可重新附着到身份有效的活动实例。Host 重启后旧任务中断、运动授权清除，不重放动作。新项目修订用于后续运行与任务，当前任务继续使用锁定的引用。官方权重与世界包按内容寻址引用复用，不为每个项目重复拷贝。

已登记设备需先由操作者连接再启动 Run；结束 Run 保留设备连接，断开设备是独立操作。没有活动 Run 时仍可读取资源观测，查看图像不授予运动控制权。仿真 Run 只附着已启动的 World 与就绪的机器人 Runtime；移除机器人或停止共享 World 属于独立资源操作。

## 监督与执行

外部 Agent 可以请求有限视觉动作或兼容的运动技能。ACT 与运动策略继续作为无内部模型决策的执行路线。驱动和推理留在 Runtime 环境，模型输出不能直接写电机寄存器。

<div align="center"><img src="../../assets/readme/diagrams/zh/supervision-091.svg" alt="观测交付、明确确认、授权执行和监督过期后的本地停止" width="960"></div>

G1 观测区分点射线与全身制动通行空间，提供本机关节／IMU 有效性和采集时的相机标定。声明的向下相机与同帧自身保守碰撞包络帮助 Agent 检查近身及地面视图；它们不识别房间、不认证接触或到达，也不提供 World 位置、地图或目标坐标，见 [MCP 传感器契约](mcp.md)。

观测交付、观测确认和任务成功是不同事实。客户端在请求运动前必须确认收到的观测，有限动作结束后重新观察。轮询任务状态或保持连接不会续期监督；监督过期时，本地机制请求停止并依据实时测量报告停止是否确认。

人工接管先撤销外部运动控制再等待停止确认。Agent 仍可观察；恢复 Agent 控制需要操作者再次确认。详见[架构与控制](architecture.md)。

## 机器人与当前限制

| 路线 | 1.0.0 范围 | 验收边界 |
|---|---|---|
| SO-101 真机与仿真 | 分步真机引导（`driver-lerobot`）、统一可配置 `tabletop-workbench`（`sim-mujoco`，四种布置、刚柔物品与实时微调） | 真机连接与动作由操作者执行；不假定真机 ACT 导出可直接用于仿真 |
| LeKiwi 与 XLeRobot 仿真 | `city-sandbox` 移动底盘与移动机械臂（`sim-mujoco` + `driver-ros2`），雷达／相机遥测与有界控制 | 仿真路径已验证；真机验证仍由操作者独立完成 |
| 木鸢一号无人机（`drone-kite1`） | 3D CAD 展厅建模与旋翼动画、底置 ToF 与底置光流传感器声明、`city-sandbox` 双停机坪空域（`sim-mujoco` + `driver-ros2`） | 仅仿真路径；真机飞控接入尚未验收 |
| 宇树 G1 仿真 | 受管 `apt` 与 `house` 世界包、手动步态／转向遥操及 Hugging Face 官方 ONNX 步态策略（`sim-mujoco`，保留 13 个 SHA-256 锁定文件） | 0.9.1 候选 25 在 Linux CPU 通过 3 轮 `apt` 客厅会合；1.0.0 实测通过 GPU 1080p/2K 视口与手动跨技能控制；真机 G1 不在本版范围 |
| 宇树 Go2 仿真 | 适配器与 3D 展厅档案 | 完整部署契约缺失，运动被阻止；不宣称已具备公开运动能力 |
| 外部 MCP 编排器 | 标准 stdio MCP（`nerv mcp --workspace` 与 `nerv mcp`），适配 Gemini（Antigravity）、Codex、Python MCP SDK 与 `nerv-harness` | 各客户端版本端到端验收独立评估；真机运行须经操作员批准 |
| NERV 2.0.0 RUA 开源操作系统框架 | 零 ROS Ring-0 内核（`provider: kernel`）、Protocol 3.3 SDK 与 `LicenseFirewall`、单源 `EmbodimentSpecV2` 本体编译框架与 Tier-0 开源参考机型（`TIAGo Pro` / `RB-Y1` / `Unitree G1+Dex3`）及配套 `nerv-harness` | 已在 Linux CPU 框架测试套件实测通过；真机验收仍须人工单独授权；详见[NERV 2.0.0 架构](nerv-2.0-rua-os.md)与[新机型接入指南](embodiment-onboarding-v2.md) |

标准 SO-101 引导依次检查电脑、安装 `driver-lerobot`、识别 follower、核对电机与标定条件、确认相机并保存配置。电机配置和新标定继续在外部完成，连接可能给电机上力，请按 [SO-101 指南](standard-so101.md) 操作。

Linux（`linux-x86_64`）、Windows（`windows-x86_64`）与 Apple Silicon macOS（`macos-aarch64`）使用各自的依赖方案（不支持 Intel macOS `macos-x86_64`）。Windows／WSL 硬件透传和 macOS 相机支持仍属实验性。详见[安装指南](github-install.md)、[验收说明](../../guides/release-acceptance.md)与[语音递交指南](../../guides/voice-handover.md)（`driver-lerobot-smolvla`）。

## 资产、策略与托管环境

NERV 的 Python 环境、解耦前端静态包（`resources/web/<sha>`）、世界包（`resources/worlds/` + `world-packs/`）、渲染偏好（`rendering-settings.json`）、工具与缓存统一保存在 `NERV_HOME`（默认 `~/.nerv`；本地源码开发隔离在 `~/.nerv/dev/`）。`host`、`sim-mujoco`、`driver-ros2`、`driver-lerobot` 与 `driver-lerobot-smolvla` 各自隔离；安装和更新不会修改系统 Python 或外部训练环境，共享 USB 设备与 GPU 仍需协调占用。详见[环境管理](../../guides/environments.md)。

仿真引擎与纯数据 World Packs v2 独立更新。资产库支持官方世界包、纯数据 MJCF 导入、个人副本、校验、保存版本和导出，官方更新不会覆盖个人副本。资产源码由 [nerv-assets](https://github.com/Yanshi-Robotics/nerv-assets) 维护，详见[资产流程](../../guides/assets.md)。

策略可通过 CLI（`nerv policy`，支持 `HF_ENDPOINT` 镜像）或本地导出安装。ACT 保留原生处理器与统计量，ONNX 运动策略需要明确的部署契约。详见[运动策略](../../guides/motion-policies.md)和[发布规则](../../guides/policy-publishing.md)。

下载全程使用 SHA-256 校验、持久记录和有上限的重试／续传，环境经 `nerv-installer.pyz` 暂存校验后再原子启用；详见[可恢复安装](recoverable-installation.md)。使用 `nerv update --check` 检查更新；执行 `nerv update` 或 `nerv rollback` 前请先停止任务并退出 NERV。

## 部署方向

**1.0.0** 聚焦同机外部 Agent 与多机共享世界 MCP 接入。独立本地群控编排器（如 `nerv-harness`）管理模型 API、上下文与规划，并通过标准 MCP 连接 NERV Brain Core 与 Runtime。未来云端 Agent 需要带认证的远程传输和设备注册，本版本暂不包含。

<div align="center"><img src="../../assets/readme/diagrams/zh/deployments-091.svg" alt="实线为同机 Agent 与 NERV，虚线为未来本地 Agent 与远程传输部署" width="960"></div>

[路线图](ROADMAP.md) 记录 Harness 扩展、插件管理、真机验收轨道与虚实迁移研究，列出下一步与完成判据，不承诺日期。

## 世界与早期演示

下列录像和截图保留自早期里程碑，用于展示仿真资产与界面演进。G1 录像使用头部相机和步态技能执行“走到客厅”，以 2.5 倍速播放；可查看[原速 MP4](../../assets/readme/media/walk-to-the-living-room.mp4)。

<div align="center"><img src="../../assets/readme/images/walk-to-the-living-room.gif" alt="早期 G1 公寓仿真，使用头部相机观测与步态技能" width="960"></div>
<div align="center"><img src="../../assets/readme/images/world-explore/house-west_pool-night.png" alt="已有住宅仿真资产的夜间泳池露台" width="960"></div>

<details>
<summary>早期界面与资产视图</summary>
<div align="center"><img src="../../assets/readme/images/new-session-0.8.5.png" alt="归档的 0.8.5 新会话界面" width="960"></div>
<div align="center"><img src="../../assets/readme/images/components-0.8.5.png" alt="归档的 0.8.5 已安装组件列表" width="960"></div>
<div align="center"><img src="../../assets/readme/images/assets-0.8.5.png" alt="归档的 0.8.5 个人资产修订" width="960"></div>
<div align="center"><img src="../../assets/readme/images/control-scheme-0.7.png" alt="归档的 0.7 SO-101 工作区" width="960"></div>
<div align="center"><img src="../../assets/readme/images/web-session.png" alt="早期会话界面" width="960"></div>
<div align="center"><img src="../../assets/readme/images/web-teleop.png" alt="早期人工控制" width="960"></div>
<div align="center"><img src="../../assets/readme/images/web-dashboard.png" alt="早期注册表面板" width="960"></div>
<div align="center"><img src="../../assets/readme/images/world-explore/apt-scene-test.png" alt="公寓场景测试" width="960"></div>
<div align="center"><img src="../../assets/readme/images/world-explore/apt-cutaway.png" alt="公寓剖视图" width="960"></div>
</details>

[世界库工具](https://github.com/Yanshi-Robotics/nerv-assets/blob/master/docs/explore/README.md) 介绍场景查看方式。平地步态不包含抓取、自主坐下或上下楼能力。

![NERV 0.9.0 浅色 Project 控制台](../../assets/readme/project-console-090-zh.jpg)

## 参与开发

NERV 由 Yanshi Robotics 维护，**Gemini (Antigravity)**、**Codex** 与 **DeepSeek Harness** 参与 AI 辅助开发，维护者负责审核、合并和发布。

开发入口包括[贡献说明](../../CONTRIBUTING.md)、[Runtime SDK](../../packages/nerv-runtime-sdk/README.md) 和[仓库规则](../../AGENTS.md)。欢迎通过 [GitHub Issues](https://github.com/Yanshi-Robotics/nerv/issues) 提交可复现问题和使用场景；报告中不要包含凭据、个人信息和私有录像。

应用代码使用 [MITNC-1.0 许可证](../../LICENSE)（详见 [NO_CLAUDE.md](../../NO_CLAUDE.md)），机器人资产、第三方包和策略权重保留各自许可。上述架构图附有[可编辑源文件](../../assets/readme/diagrams/README.md)。
