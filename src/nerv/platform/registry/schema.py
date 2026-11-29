"""What a body.yaml / world.yaml / tool.yaml may say. Validated on load; env-expanded."""
from __future__ import annotations

import math
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, model_validator

KIND_SIM, KIND_REAL = "sim", "real"


class LaunchSpec(BaseModel):
    module: str                       # python -m <module>
    args: list[str] = Field(default_factory=list)
    python: str = ""                  # interpreter; "" = the platform's own
    env: dict[str, str] = Field(default_factory=dict)


class BusEndpoint(BaseModel):
    enabled: bool = True
    kind: str                         # arbitrary vendor transport
    python: str = ""                  # interpreter the body node must run in for this bus
    settings: dict = Field(default_factory=dict)
    verified: bool = True             # False = interface written, never run on hardware
    provider: str = "builtin"
    url: str = ""
    command: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)


class SkillDecl(BaseModel):
    modes: list[str] = Field(default_factory=lambda: ["sim", "real"])
    policy: str = ""                  # policy release directory (env-expanded)
    description: str = ""
    artifact: str = ""
    manifest: str = ""
    policy_record: dict = Field(default_factory=dict)


class SimulationCameraMount(BaseModel):
    """A declared robot-link camera; no tracking or operator-camera fields."""
    model_config = ConfigDict(extra='forbid')
    link: str
    position_m: list[float] = Field(min_length=3, max_length=3)
    xyaxes: list[float] = Field(min_length=6, max_length=6)
    vertical_fov_deg: float = Field(gt=0, lt=180)

    @model_validator(mode='after')
    def finite_mount(self):
        if not self.link.strip() or not all(math.isfinite(x) for x in (*self.position_m, *self.xyaxes)):
            raise ValueError('Camera mount needs a link and finite coordinates')
        x, y = self.xyaxes[:3], self.xyaxes[3:]
        cross = [x[1]*y[2]-x[2]*y[1], x[2]*y[0]-x[0]*y[2], x[0]*y[1]-x[1]*y[0]]
        if not any(cross):
            raise ValueError('Camera axes must be nonzero and nonparallel')
        return self


class SensorDecl(BaseModel):
    name: str                         # camera:top
    description: str = ""
    camera: str = ""                  # for sim: the MJCF camera name
    width: int = 640
    height: int = 480
    simulation_mount: SimulationCameraMount | None = None


class BodySpec(BaseModel):
    name: str
    family: str                       # humanoid | arm
    policy_robot: str = ""           # deployment identity declared by the robot adapter
    policy_error: str = ""           # managed policy readiness, populated by the registry
    managed_policy_id: str = ""      # canonical managed policy key declared by skills, if any
    label: str = ""
    version: str = "0"
    tagline: str = ""
    tagline_zh: str = ""
    description: str = ""
    description_zh: str = ""
    preview: dict = Field(default_factory=dict)
    actions: list[dict] = Field(default_factory=list)
    sensors: list[SensorDecl] = Field(default_factory=list)
    skills: dict[str, SkillDecl] = Field(default_factory=dict)
    actuators: dict = Field(default_factory=dict)     # family-specific (pd_mode, source, limits)
    locomotion: dict = Field(default_factory=dict)    # humanoid family knobs (speeds, caps, brake …)
    buses: dict[str, BusEndpoint] = Field(default_factory=dict)   # "sim" | "real"
    guidance: str = ""
    url: str = ""                     # attach to a running node instead of launching
    dir: str = ""                     # where the yaml lives (set by loader)

    @model_validator(mode="after")
    def _families(self):
        if not self.family.strip():
            raise ValueError("family must be a nonempty descriptive identifier")
        for k in self.buses:
            if k not in (KIND_SIM, KIND_REAL):
                raise ValueError(f"bus key must be 'sim' or 'real', got {k!r}")
        return self


class WorldSpec(BaseModel):
    name: str
    kind: str                         # sim | real
    label: str = ""
    label_zh: str = ""
    engine: str = ""                  # mujoco (sim only)
    assets_root: str = ""             # env-expanded
    supports: dict[str, str] = Field(default_factory=dict)    # body name → arena path (sim) or ""
    spawn: dict = Field(default_factory=dict)                  # {"module": ..., "attr": ...} or xyz/yaw
    ambient: list[SensorDecl] = Field(default_factory=list)
    physics: dict = Field(default_factory=dict)
    configuration: dict = Field(default_factory=dict)
    explore: str = ""                  # generated display manifest, relative to assets_root
    scene_profile: str = ""            # logical scene profile forwarded to body runtimes (defaults to world name)
    required_capabilities: list[str] = Field(default_factory=list)
    max_robots: int | None = None
    single_node: bool = False
    description: str = ""
    description_zh: str = ""
    highlights: list[str] = Field(default_factory=list)
    highlights_zh: list[str] = Field(default_factory=list)
    controls_summary: list[dict] = Field(default_factory=list)
    cover: str = ""
    hero_video: str = ""
    gallery: list[dict] = Field(default_factory=list)
    python: str = ""
    command: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    guidance: str = ""
    url: str = ""
    dir: str = ""
    asset: dict = Field(default_factory=dict)  # immutable managed asset identity, set by loader

    @model_validator(mode="after")
    def _kind(self):
        if self.kind not in (KIND_SIM, KIND_REAL):
            raise ValueError(f"world kind must be sim or real, got {self.kind!r}")
        if self.kind == KIND_SIM and not self.engine:
            raise ValueError("a sim world must name its engine")
        return self


class ToolNodeSpec(BaseModel):
    name: str
    label: str = ""
    module: str = ""                  # python -m <module> (launch)
    python: str = ""
    url: str = ""
    env: dict[str, str] = Field(default_factory=dict)
    guidance: str = ""
    dir: str = ""


def world_is_single_node(world: WorldSpec) -> bool:
    if getattr(world, "kind", KIND_SIM) == KIND_REAL:
        return True
    return bool(
        getattr(world, "single_node", False)
        or (bool(getattr(world, "configuration", None)) and not getattr(world, "command", None))
    )


def world_effective_max_robots(world: WorldSpec) -> int:
    if world_is_single_node(world):
        return 1
    max_robots = getattr(world, "max_robots", None)
    if max_robots is not None:
        return max(1, int(max_robots))
    return 4


def world_supports_multi_robot(world: WorldSpec) -> bool:
    if getattr(world, "kind", KIND_SIM) != KIND_SIM or world_is_single_node(world):
        return False
    max_robots = getattr(world, "max_robots", None)
    return max_robots is None or max_robots > 1


def world_explore_ready(world: WorldSpec) -> bool:
    explore = getattr(world, "explore", "")
    assets_root = getattr(world, "assets_root", "")
    return bool(explore and assets_root and (Path(assets_root) / explore).is_file())
