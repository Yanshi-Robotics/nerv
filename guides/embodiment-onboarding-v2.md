# EmbodimentSpec v2 Onboarding Guide

[中文](../i18n/zh/embodiment-onboarding-v2.md) · [NERV 2.0.0 Architecture](nerv-2.0-rua-os.md) · [Project overview](../README.md)

Any new robot — mobile manipulator, wheeled humanoid, bipedal humanoid, or fixed industrial cell — plugs into NERV 2.0.0 through a single declarative `embodiment.yaml` without modifying `src/nerv/platform/`, `src/nerv/brain_core/`, or core kernel code.

## 1. Directory Layout

Place new commercial-clean embodiments under:

```text
packages/nerv-embodiment-compiler/embodiments/<embodiment_id>/
  embodiment.yaml       # Single source of truth (EmbodimentSpecV2)
  LICENSE               # Commercial-clean SPDX license text
  meshes/*.obj          # Optional audited visual/collision meshes
```

Non-commercial (`CC-BY-NC*`) evaluation-only models must stay outside `embodiments/` in an isolated research directory so `discover_embodiments(pool="commercial_clean")` never exposes them to commercial-clean pipelines.

## 2. Declare `embodiment.yaml`

Key required sections:

- **Identity & Provenance**: `embodiment_id`, `tier`, `spdx_license` (commercial allowlist: `CC0-1.0`, `CC-BY-4.0`, `CC-BY-3.0`, `Apache-2.0`, `MIT`, `BSD-2-Clause`, `BSD-3-Clause`), and `per_mesh_licenses` with exact SHA-256 digests for every staged mesh.
- **Coordinate & Unit Conventions**: `base_link` FLU (`+X` forward, `+Y` left, `+Z` up), SI units (`m`, `rad`, `rad/s`, `N`, `N·m`, `kg`), quaternions in `wxyz`, gripper normalized `[0.0 = closed, 1.0 = open]`.
- **Modular Slots**: `base` (`diff_drive`, `holonomic`, `bipedal`, or `fixed_base`), `torso`, `arms`, `end_effectors`, and `head_sensor_slot` / `cameras` with explicit `optical_frame` (`opencv_rdf` or `opengl_rub`) and honest `has_hardware_depth` flag.
- **DoF Partitions**: Map every actuated joint to pairwise-disjoint `DoFGroup` buckets aligned with the 9-rank lock order (`legs_wbc`, `base`, `torso`, `left_arm`, `left_gripper`, `right_arm`, `right_gripper`, `head`, `aux`).

## 3. Compile the 9-File Bundle

```bash
nerv-embodiment-compile \
  --embodiment packages/nerv-embodiment-compiler/embodiments/<embodiment_id>/embodiment.yaml \
  --out packages/nerv-embodiment-compiler/embodiments/<embodiment_id>/compiled \
  --emit-body-yaml
```

The compiler deterministically generates `model.xml` (MuJoCo MJCF), `model.urdf`, `model.usd` (OpenUSD ASCII), `model.srdf`, `joint_map.json`, `camera_rig.json`, `dof_partitions.json`, `reachability_profile.json`, and `provenance.json`, alongside a compatible `body.yaml` descriptor.

## 4. Pass All 7 Onboarding Gates & L1 Parity

```bash
nerv-embodiment-qualify \
  --embodiment <embodiment_id> \
  --target-pool commercial_clean
```

All 7 gates must pass before onboarding is accepted:

1. **`G1_spdx_provenance`**: `LicenseFirewall` SPDX allowlist + per-file SHA-256 + symlink/traversal rejection (exit code `42` on failure).
2. **`G2_mujoco_compile_and_static_hygiene`**: Clean `mujoco.MjModel.from_xml_path` compilation and actuator/sensor consistency.
3. **`G3_physics_drop_and_joint_sweep`**: Multi-tick physical stability without NaN/Inf or `QACC` explosions.
4. **`G4_inertia_and_friction_bounds`**: Positive mass and triangle-inequality-valid inertia tensors.
5. **`G5_doorway_and_reachability_honesty`**: Exact doorway margin cross-check (`0.72 m` bathroom door, `0.80 m` standard door) and workspace honesty.
6. **`G6_self_collision_free_stow`**: Verified collision-free stow posture.
7. **`G7_existing_bodies_zero_regression`**: Confirms existing host `bodies/` remain untouched.

After qualification, verify MJCF-vs-URDF forward kinematics parity (`<= 0.5 mm`) and camera projection consistency (`<= 0.5 px`) before deploying downstream policies.
