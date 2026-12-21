# NERV 2.0.0 (RUA Edition) Open-Source Framework Architecture

[中文](../i18n/zh/nerv-2.0-rua-os.md) · [Project overview](../README.md) · [Embodiment onboarding](embodiment-onboarding-v2.md)

NERV 2.0.0 extends NERV's model-agnostic Host and Brain Core spine with modular, zero-ROS Agent-Native robot OS packages built around Protocol 3.3, Ring-0 safety and DoF lease arbitration, hot-pluggable skill dispatch, and single-source `EmbodimentSpecV2` compilation.

All 14 Unitree G1 qualification-locked files, `src/nerv/platform/` cleanliness boundaries, and Protocol 3.1/3.2 compatibility remain preserved.

## Open-Source Core Packages

| Package | Responsibility | Key Interfaces |
|---|---|---|
| `packages/nerv-runtime-sdk` | Hardware-independent Protocol 3.3 contracts, 9-rank acyclic `DoFGroup` lock ordering, 16-channel sensor/ground-truth split (`/sensor/*` vs `/gt/*`), OpenGL-to-OpenCV frame transforms, `SkillPackageManifest` v2, and cryptographic SPDX `LicenseFirewall` | `DoFGroup`, `SensorBundle`, `SkillPackageManifest`, `LicenseFirewall` |
| `packages/nerv-runtime-kernel` | Zero-ROS Ring-0 runtime provider (`provider: kernel`): deadlock-free `DoFLeaseManager`, lock-free SPSC `KernelRingTap`, `WholeBodyArbiter`, `SafetyShield` (`<1` cycle deadman, 3D CBF, capsule & doorway guards), 3D spatial core (`KissIcp3DOdometry`, `PoseGraph3D`, `VoxelOccupancyMap3D`, `ClearanceNavPlanner`, `HardwareRgbdGeometry`), POSIX SHM HAL, `SkillDispatcher`, `KernelTrustStore` (v2/v3 Ed25519), and `OfflineSkillForge` (`F0–F4`) | `KernelProvider`, `DoFLeaseManager`, `SafetyShield`, `SkillDispatcher`, `OfflineSkillForge` |
| `packages/nerv-embodiment-compiler` | Single-source `EmbodimentSpecV2` (`embodiment.yaml`) compiler emitting deterministic 9-file bundles (`model.{xml,urdf,usd,srdf}`, `joint_map.json`, `camera_rig.json`, `dof_partitions.json`, `reachability_profile.json`, `provenance.json`) and automated onboarding gates | `compile_embodiment`, `run_all_gates`, `discover_embodiments` |

## Open Reference Embodiments & Companion Harness

- **Open Reference Tier-0 Embodiments**: `pal-tiago-pro` (`Apache-2.0`), `rainbow-rby1` (`Apache-2.0`), `humanoid-unitree-g1-wbc` (`BSD-3-Clause`), and `humanoid-unitree-g1-dex3` (`BSD-3-Clause`) serve as open-source framework examples for onboarding and kernel verification.
- **Companion `nerv-harness` (`feat/v2.0-rua-harness`)**: Standalone multi-agent Swarm host featuring persistent SQLite + vector L2 HOV-SG memory with 3-class temporal TTL (`8.0 s` dynamic agent expiry), CPU `SkillRagIndex` (`<5 ms`), and a thin `VoiceBridge` restricted strictly to local `<1 ms` E-Stop plus System-2 delegation RPCs.

## Verification Boundaries

- **Verified on Linux CPU**: Protocol 3.3 SDK contracts, all 14 G1 SHA-256 locks, zero-ROS Ring-0 kernel & 3D spatial core, POSIX SHM HAL, `SkillDispatcher` / `KernelTrustStore` v2/v3 / `OfflineSkillForge`, `EmbodimentSpecV2` onboarding compiler & license firewall, and companion `nerv-harness` offline test suite.
- **Not Included in Automated CI**: Physical robot hardware trials and external cloud/GPU policy training remain separate operator-gated acceptance tracks.
