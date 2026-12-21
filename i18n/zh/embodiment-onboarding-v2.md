# EmbodimentSpec v2 新机型接入指南

[English](../../guides/embodiment-onboarding-v2.md) · [NERV 2.0.0 架构概览](nerv-2.0-rua-os.md) · [项目介绍](README.md)

任意新机器人本体（移动双臂、轮式人形、双足人形或固定工业工作站）均只需提交一份声明式 `embodiment.yaml` 即可无缝接入 NERV 2.0.0，无需修改 `src/nerv/platform/`、`src/nerv/brain_core/` 或内核主干代码。

## 1. 目录组织

商用洁净新机型统一放于：

```text
packages/nerv-embodiment-compiler/embodiments/<embodiment_id>/
  embodiment.yaml       # 单源形态规范（EmbodimentSpecV2）
  LICENSE               # 商用洁净 SPDX 许可文本
  meshes/*.obj          # 可选：经逐文件审计的可视/碰撞网格
```

含非商用限制（`CC-BY-NC*`）的评测模型必须放在 `embodiments/` 之外的独立研究隔离目录，确保 `discover_embodiments(pool="commercial_clean")` 永不将其暴露给商业洁净管线。

## 2. 编写 `embodiment.yaml`

关键声明段包括：

- **身份与版权溯源**：`embodiment_id`、`tier`、`spdx_license`（商用白名单：`CC0-1.0`、`CC-BY-4.0`、`CC-BY-3.0`、`Apache-2.0`、`MIT`、`BSD-2-Clause`、`BSD-3-Clause`），以及每个网格的 `per_mesh_licenses` 与 SHA-256 摘要。
- **坐标系与单位**：`base_link` FLU（`+X` 前、`+Y` 左、`+Z` 上）、国际单位制（`m`, `rad`, `rad/s`, `N`, `N·m`, `kg`）、四元数 `wxyz`、夹爪归一化 `[0.0=全闭, 1.0=全开]`。
- **解耦硬件槽位**：`base`（`diff_drive` / `holonomic` / `bipedal` / `fixed_base`）、`torso`、`arms`、`end_effectors`，以及带显式 `optical_frame`（`opencv_rdf` 或 `opengl_rub`）和诚实 `has_hardware_depth` 标记的 `head_sensor_slot` / `cameras`。
- **自由度分区**：将所有驱动关节两两互斥地映射到 9 级防死锁序（`legs_wbc`、`base`、`torso`、`left_arm`、`left_gripper`、`right_arm`、`right_gripper`、`head`、`aux`）。

## 3. 编译 9 件套交付包

```bash
nerv-embodiment-compile \
  --embodiment packages/nerv-embodiment-compiler/embodiments/<embodiment_id>/embodiment.yaml \
  --out packages/nerv-embodiment-compiler/embodiments/<embodiment_id>/compiled \
  --emit-body-yaml
```

编译器确定性产出 `model.xml`（MuJoCo MJCF）、`model.urdf`、`model.usd`（OpenUSD ASCII）、`model.srdf`、`joint_map.json`、`camera_rig.json`、`dof_partitions.json`、`reachability_profile.json` 与 `provenance.json`，并同步生成兼容 `body.yaml`。

## 4. 通过 7 道入库门禁与 L1 校验

```bash
nerv-embodiment-qualify \
  --embodiment <embodiment_id> \
  --target-pool commercial_clean
```

全部 7 道门禁均须通过方可合入：

1. **`G1_spdx_provenance`**：`LicenseFirewall` 白名单、逐文件 SHA-256 与符号链接/路径穿越防护（违规返回退出码 `42`）。
2. **`G2_mujoco_compile_and_static_hygiene`**：`mujoco.MjModel.from_xml_path` 洁净编译与执行器/传感器一致性。
3. **`G3_physics_drop_and_joint_sweep`**：多步物理跌落与关节扫描稳定，零 NaN/Inf 或 `QACC` 发散。
4. **`G4_inertia_and_friction_bounds`**：正质量与满足三角不等式的惯量张量校验。
5. **`G5_doorway_and_reachability_honesty`**：`0.72 m` 窄门与 `0.80 m` 标准门通过余量及任务可达性诚实复核。
6. **`G6_self_collision_free_stow`**：收纳姿态零自碰撞验证。
7. **`G7_existing_bodies_zero_regression`**：确认既有 Host `bodies/` 零回归。

通过门禁后，可在下游仿真验证中复核 MJCF 与 URDF 的正向运动学误差（`<= 0.5 mm`）及相机重投影一致性（`<= 0.5 px`）。
