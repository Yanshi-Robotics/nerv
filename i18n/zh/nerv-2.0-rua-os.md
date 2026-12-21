# NERV 2.0.0（RUA 版本）开源框架架构概览

[English](../../guides/nerv-2.0-rua-os.md) · [项目介绍](README.md) · [新机型接入指南](embodiment-onboarding-v2.md)

NERV 2.0.0 在既有无模型 Host 与 Brain Core 骨架之上，新增零 ROS、AI 原生机器人操作系统开源扩展包，围绕 Protocol 3.3 契约、Ring-0 实时安全与自由度租约仲裁、热插拔技能调度以及单源 `EmbodimentSpecV2` 本体编译框架构建。

全部 14 个 Unitree G1 资格锁定文件、`src/nerv/platform/` 洁净边界与 Protocol 3.1/3.2 向后兼容性均保持完整无改动。

## 核心开源扩展包

| 扩展包 | 核心职责 | 关键接口 |
|---|---|---|
| `packages/nerv-runtime-sdk` | 硬件无关 Protocol 3.3 契约、9 级无环 `DoFGroup` 锁序、16 频道传感器与真值物理分流（`/sensor/*` 与 `/gt/*`）、OpenGL→OpenCV 相机坐标变换、`SkillPackageManifest` v2 与密码学 SPDX `LicenseFirewall` | `DoFGroup`, `SensorBundle`, `SkillPackageManifest`, `LicenseFirewall` |
| `packages/nerv-runtime-kernel` | 零 ROS Ring-0 运行时提供者（`provider: kernel`）：无死锁 `DoFLeaseManager`、无锁 SPSC `KernelRingTap`、`WholeBodyArbiter`、`SafetyShield`（`<1` 周期死人开关、3D CBF、自碰撞胶囊体与窄门护栏）、3D 空间核（`KissIcp3DOdometry`、`PoseGraph3D`、`VoxelOccupancyMap3D`、`ClearanceNavPlanner`、`HardwareRgbdGeometry`）、POSIX SHM HAL、`SkillDispatcher`、`KernelTrustStore`（v2/v3 Ed25519）与 `OfflineSkillForge`（`F0–F4`） | `KernelProvider`, `DoFLeaseManager`, `SafetyShield`, `SkillDispatcher`, `OfflineSkillForge` |
| `packages/nerv-embodiment-compiler` | 单源 `EmbodimentSpecV2`（`embodiment.yaml`）一源多出编译器，确定性产出 9 件套（`model.{xml,urdf,usd,srdf}`、`joint_map.json`、`camera_rig.json`、`dof_partitions.json`、`reachability_profile.json`、`provenance.json`）与自动化入库门禁 | `compile_embodiment`, `run_all_gates`, `discover_embodiments` |

## 开源参考本体与配套 Harness

- **开源参考 Tier-0 机型**：内置 `pal-tiago-pro`（`Apache-2.0`）、`rainbow-rby1`（`Apache-2.0`）、`humanoid-unitree-g1-wbc`（`BSD-3-Clause`）与 `humanoid-unitree-g1-dex3`（`BSD-3-Clause`）作为框架接入与内核回归参考示例。
- **配套 `nerv-harness`（`feat/v2.0-rua-harness`）**：独立多智能体群控宿主，提供 SQLite + 向量 L2 HOV-SG 时空记忆（3 级 TTL，动态体 `8.0 s` 过期）、`<5 ms` CPU `SkillRagIndex` 与薄语音前端 `VoiceBridge`（仅允许 `<1 ms` 本地急停与 System-2 委派 RPC）。

## 当前验证边界

- **已在 Linux CPU 实测通过**：Protocol 3.3 SDK 契约、全部 14 项 G1 SHA-256 锁定校验、零 ROS Ring-0 内核与 3D 空间核、POSIX SHM HAL、`SkillDispatcher` / `KernelTrustStore` v2/v3 / `OfflineSkillForge`、`EmbodimentSpecV2` 本体编译与许可证防火墙，以及配套 `nerv-harness` 离线全量单测。
- **未纳入自动 CI**：真机硬件上电验收与外部云端/GPU 策略训练仍作为独立操作员门禁管理。
