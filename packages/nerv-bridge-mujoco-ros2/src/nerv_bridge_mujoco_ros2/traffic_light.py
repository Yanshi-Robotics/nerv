"""Dynamic traffic-light cycle and realistic road-sign material controllers."""
from __future__ import annotations

from typing import Any

TRAFFIC_LIGHT_PRESETS: dict[str, dict[str, tuple[list[float], float]]] = {
    "red": {
        "mat_tl_red": ([1.0, 0.10, 0.08, 1.0], 0.95),
        "mat_tl_yellow": ([0.16, 0.13, 0.04, 1.0], 0.04),
        "mat_tl_green": ([0.04, 0.14, 0.07, 1.0], 0.04),
    },
    "yellow": {
        "mat_tl_red": ([0.18, 0.04, 0.04, 1.0], 0.04),
        "mat_tl_yellow": ([1.0, 0.80, 0.08, 1.0], 0.95),
        "mat_tl_green": ([0.04, 0.14, 0.07, 1.0], 0.04),
    },
    "green": {
        "mat_tl_red": ([0.18, 0.04, 0.04, 1.0], 0.04),
        "mat_tl_yellow": ([0.16, 0.13, 0.04, 1.0], 0.04),
        "mat_tl_green": ([0.06, 0.95, 0.22, 1.0], 0.95),
    },
}

DEFAULT_CYCLE_S = {"red": 10.0, "green": 10.0, "yellow": 3.0}
DEFAULT_CYCLE_ORDER = ("red", "green", "yellow")
VALID_TL_MODES = frozenset({"auto", "red", "yellow", "green"})

DEFAULT_JUNCTION_GEOM = "junction_sign_face"
DEFAULT_JUNCTION_MATERIALS = {
    "straight": "mat_sign_straight",
    "right_turn": "mat_sign_right_turn",
}


class TrafficLightController:
    """Cycles traffic light materials (default 10 s red -> 10 s green -> 3 s yellow) or holds a forced color."""

    def __init__(
        self,
        *,
        cycle_s: dict[str, float] | None = None,
        initial_mode: str = "auto",
        initial_state: str = "red",
    ) -> None:
        raw_cycle = dict(DEFAULT_CYCLE_S)
        if cycle_s:
            for color in DEFAULT_CYCLE_ORDER:
                if color in cycle_s:
                    val = float(cycle_s[color])
                    if val <= 0:
                        raise ValueError(f"Traffic light duration for {color!r} must be positive")
                    raw_cycle[color] = val
        self.cycle_s = raw_cycle
        self.total_period_s = sum(self.cycle_s[c] for c in DEFAULT_CYCLE_ORDER)
        if initial_state not in DEFAULT_CYCLE_ORDER:
            raise ValueError(f"Unsupported initial traffic light state: {initial_state!r}")
        self._phase_offset_s = 0.0
        for color in DEFAULT_CYCLE_ORDER:
            if color == initial_state:
                break
            self._phase_offset_s += self.cycle_s[color]
        self._mode = "auto"
        self.set_mode(initial_mode)
        self._cycle_origin_s = 0.0
        self._applied_state: str | None = None

    @classmethod
    def from_scene_metadata(cls, metadata: dict[str, Any] | None, *, mode: str = "auto") -> TrafficLightController:
        tl = (metadata or {}).get("traffic_light") or {}
        return cls(
            cycle_s=tl.get("cycle_s"),
            initial_mode=mode,
            initial_state=str(tl.get("initial_state", "red")),
        )

    @property
    def mode(self) -> str:
        return self._mode

    @property
    def current_state(self) -> str:
        return self._applied_state or ("red" if self._mode == "auto" else self._mode)

    @staticmethod
    def validate_mode(mode: str) -> str:
        normalized = str(mode).strip().lower()
        if normalized not in VALID_TL_MODES:
            raise ValueError(f"Unsupported traffic light mode {mode!r}; expected one of {sorted(VALID_TL_MODES)}")
        return normalized

    def reset(self, sim_time_s: float = 0.0) -> None:
        """Reset auto-cycle phase origin to sim_time_s while preserving monotonic ROS clock."""
        self._cycle_origin_s = max(0.0, float(sim_time_s))
        self._applied_state = None

    def set_mode(self, mode: str) -> str:
        self._mode = self.validate_mode(mode)
        self._applied_state = None
        return self._mode

    def state_at(self, sim_time_s: float) -> str:
        if self._mode != "auto":
            return self._mode
        t = (max(0.0, float(sim_time_s) - self._cycle_origin_s) + self._phase_offset_s) % self.total_period_s
        acc = 0.0
        for color in DEFAULT_CYCLE_ORDER:
            acc += self.cycle_s[color]
            if t < acc:
                return color
        return DEFAULT_CYCLE_ORDER[-1]

    def apply(self, model: Any, sim_time_s: float, *, force: bool = False) -> str:
        """Apply the active color preset to MuJoCo materials if present in the model."""
        import mujoco

        state = self.state_at(sim_time_s)
        if not force and state == self._applied_state:
            return state
        preset = TRAFFIC_LIGHT_PRESETS[state]
        for mat_name, (rgba, emission) in preset.items():
            mid = mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_MATERIAL, mat_name)
            if mid >= 0:
                model.mat_rgba[mid] = rgba
                model.mat_emission[mid] = emission
        self._applied_state = state
        return state


class RoadSignController:
    """Switches realistic road-sign materials (e.g., West junction straight vs right_turn)."""

    def __init__(
        self,
        *,
        geom_name: str = DEFAULT_JUNCTION_GEOM,
        materials: dict[str, str] | None = None,
        initial_mode: str = "straight",
    ) -> None:
        self.geom_name = str(geom_name)
        self.materials = dict(materials or DEFAULT_JUNCTION_MATERIALS)
        if not self.materials:
            raise ValueError("RoadSignController requires at least one switchable material")
        self._mode = self._normalize(initial_mode)
        self._applied_mode: str | None = None

    @classmethod
    def from_scene_metadata(
        cls, metadata: dict[str, Any] | None, *, initial_mode: str = "straight"
    ) -> RoadSignController:
        for sign in (metadata or {}).get("road_signs") or []:
            switchable = sign.get("switchable_materials")
            if isinstance(switchable, dict) and switchable:
                materials = {
                    str(key): str(spec["material"])
                    for key, spec in switchable.items()
                    if isinstance(spec, dict) and spec.get("material")
                }
                if materials:
                    return cls(
                        geom_name=str(sign.get("geom_name", DEFAULT_JUNCTION_GEOM)),
                        materials=materials,
                        initial_mode=initial_mode,
                    )
        return cls(initial_mode=initial_mode)

    def validate_mode(self, mode: str) -> str:
        key = str(mode).strip().lower()
        if key == "right" and "right_turn" in self.materials:
            key = "right_turn"
        if key not in self.materials:
            raise ValueError(
                f"Unsupported junction sign mode {mode!r}; expected one of {sorted(self.materials)}"
            )
        return key

    def _normalize(self, mode: str) -> str:
        return self.validate_mode(mode)

    @property
    def mode(self) -> str:
        return self._mode

    def set_mode(self, mode: str, model: Any = None) -> str:
        self._mode = self._normalize(mode)
        self._applied_mode = None
        if model is not None:
            self.apply(model, force=True)
        return self._mode

    def apply(self, model: Any, *, force: bool = False) -> str:
        """Apply the selected road-sign material onto the target geom if present."""
        import mujoco

        if not force and self._applied_mode == self._mode:
            return self._mode
        mat_name = self.materials[self._mode]
        gid = mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_GEOM, self.geom_name)
        mid = mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_MATERIAL, mat_name)
        if gid >= 0 and mid >= 0:
            model.geom_matid[gid] = mid
        self._applied_mode = self._mode
        return self._mode
