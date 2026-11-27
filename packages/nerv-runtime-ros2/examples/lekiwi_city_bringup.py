#!/usr/bin/env python3
"""TurtleBot-style one-click sim/real ROS 2 Jazzy bringup for LeKiwi in Virtual City Sandbox.

Usage examples:
    # Simulation mode (nerv-world-ros2 + robot_state_publisher, use_sim_time=true)
    python3 packages/nerv-runtime-ros2/examples/lekiwi_city_bringup.py --mode sim --variant base --rviz

    # Simulation mode with closed-loop autonomous driver
    python3 packages/nerv-runtime-ros2/examples/lekiwi_city_bringup.py --mode sim --with-driver --no-http

    # Real robot mode (no simulator; attaches robot_state_publisher/RViz2/driver with use_sim_time=false)
    python3 packages/nerv-runtime-ros2/examples/lekiwi_city_bringup.py --mode real --variant base --rviz
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import math
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any

import yaml

EXAMPLES_DIR = Path(__file__).resolve().parent
PACKAGE_ROOT = EXAMPLES_DIR.parent
REPO_ROOT = PACKAGE_ROOT.parent.parent
DEFAULT_RVIZ_CONFIG = EXAMPLES_DIR / "rviz" / "lekiwi_city.rviz"
DEFAULT_DRIVER_SCRIPT = EXAMPLES_DIR / "city_autonomous_driver.py"
DEFAULT_ROS_ROOT = Path("/opt/ros/jazzy")
MAX_ROS_DOMAIN_ID = 232

VARIANT_SPECS: dict[str, dict[str, str]] = {
    "base": {
        "body_name": "mobile-lekiwi",
        "arena_rel": "nerv-assets/build/city-sandbox-lekiwi.xml",
        "urdf_rel": "nerv-assets/robots/lekiwi/urdf/lekiwi_base.urdf",
    },
    "full": {
        "body_name": "mobile-manipulator-lekiwi",
        "arena_rel": "nerv-assets/build/city-sandbox-lekiwi-full.xml",
        "urdf_rel": "nerv-assets/robots/lekiwi/urdf/lekiwi_full.urdf",
    },
}


@dataclass(frozen=True)
class BringupConfig:
    mode: str = "sim"
    variant: str = "base"
    domain_id: int | None = None
    rviz: bool = False
    traffic_light_mode: str = "auto"
    junction_sign: str = "straight"
    no_http: bool = False
    with_driver: bool = False
    port: int = 0
    realtime_factor: float | None = None
    camera_fps: float = 15.0
    lidar_hz: float = 10.0
    odom_hz: float = 50.0
    ros_root: Path = DEFAULT_ROS_ROOT
    rviz_config: Path = DEFAULT_RVIZ_CONFIG
    driver_script: Path = DEFAULT_DRIVER_SCRIPT
    repo_root: Path = REPO_ROOT


@dataclass(frozen=True)
class ChildSpec:
    name: str
    argv: list[str]
    critical: bool = True


def _merge_path_var(existing: str, additions: list[str]) -> str:
    seen: set[str] = set()
    ordered: list[str] = []
    for entry in [*additions, *(existing.split(os.pathsep) if existing else [])]:
        if entry and entry not in seen:
            seen.add(entry)
            ordered.append(entry)
    return os.pathsep.join(ordered)


def build_ros2_env(
    *,
    domain_id: int | None = None,
    ros_root: Path = DEFAULT_ROS_ROOT,
    repo_root: Path = REPO_ROOT,
    base_env: dict[str, str] | None = None,
) -> dict[str, str]:
    """Assemble child environment with ROS 2 Jazzy vendor libs and NERV source paths."""
    env = dict(os.environ if base_env is None else base_env)
    ros_root = Path(ros_root)
    repo_root = Path(repo_root)

    opt_lib_dirs = (
        [str(p) for p in sorted((ros_root / "opt").glob("*/lib")) if p.is_dir()]
        if (ros_root / "opt").is_dir()
        else []
    )
    lib_dirs = [
        *opt_lib_dirs,
        str(ros_root / "lib"),
        str(ros_root / "lib" / "x86_64-linux-gnu"),
    ]
    lib_dirs = [d for d in lib_dirs if os.path.isdir(d)]

    py_ver_dir = ros_root / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"
    ros_py_dir = py_ver_dir if py_ver_dir.is_dir() else (ros_root / "lib" / "python3.12" / "site-packages")
    py_dirs = [
        str(repo_root / "src"),
        str(repo_root / "packages" / "nerv-runtime-sdk" / "src"),
        str(repo_root / "packages" / "nerv-runtime-ros2" / "src"),
        str(ros_py_dir),
    ]
    py_dirs = [d for d in py_dirs if os.path.isdir(d)]

    env["AMENT_PREFIX_PATH"] = _merge_path_var(env.get("AMENT_PREFIX_PATH", ""), [str(ros_root)])
    env["ROS_DISTRO"] = env.get("ROS_DISTRO") or ros_root.name
    env["ROS_VERSION"] = "2"
    env["ROS_PYTHON_VERSION"] = "3"
    env["LD_LIBRARY_PATH"] = _merge_path_var(env.get("LD_LIBRARY_PATH", ""), lib_dirs)
    env["PYTHONPATH"] = _merge_path_var(env.get("PYTHONPATH", ""), py_dirs)
    if domain_id is not None:
        did = int(domain_id)
        if not (0 <= did <= MAX_ROS_DOMAIN_ID):
            raise ValueError(f"ROS_DOMAIN_ID must be between 0 and {MAX_ROS_DOMAIN_ID}, got {did}")
        env["ROS_DOMAIN_ID"] = str(did)
    return env


def validate_config(config: BringupConfig) -> None:
    """Validate BringupConfig bounds before spawning ROS 2 child processes."""
    if config.mode not in ("sim", "real"):
        raise ValueError(f"Unsupported mode {config.mode!r}; expected 'sim' or 'real'")
    if config.variant not in VARIANT_SPECS:
        raise ValueError(f"Unsupported variant {config.variant!r}; choose from {sorted(VARIANT_SPECS)}")
    if config.domain_id is not None and not (0 <= int(config.domain_id) <= MAX_ROS_DOMAIN_ID):
        raise ValueError(f"domain_id must be in [0, {MAX_ROS_DOMAIN_ID}], got {config.domain_id}")
    if not (0 <= int(config.port) <= 65535):
        raise ValueError(f"port must be in [0, 65535], got {config.port}")
    for field_name, val in (
        ("camera_fps", config.camera_fps),
        ("lidar_hz", config.lidar_hz),
        ("odom_hz", config.odom_hz),
    ):
        if not math.isfinite(float(val)) or float(val) <= 0.0:
            raise ValueError(f"{field_name} must be finite and positive, got {val}")
    if config.realtime_factor is not None and (
        not math.isfinite(float(config.realtime_factor)) or float(config.realtime_factor) <= 0.0
    ):
        raise ValueError(f"realtime_factor must be finite and positive, got {config.realtime_factor}")


def resolve_variant_paths(variant: str, repo_root: Path = REPO_ROOT) -> dict[str, Any]:
    if variant not in VARIANT_SPECS:
        raise ValueError(f"Unsupported variant {variant!r}; choose from {sorted(VARIANT_SPECS)}")
    spec = VARIANT_SPECS[variant]
    arena_path = Path(repo_root) / spec["arena_rel"]
    urdf_path = Path(repo_root) / spec["urdf_rel"]
    return {
        "body_name": spec["body_name"],
        "arena_path": arena_path,
        "urdf_path": urdf_path,
    }


def load_urdf_with_resolved_meshes(urdf_path: Path) -> str:
    """Read URDF and resolve relative meshes/ URIs to file:// URIs in memory."""
    urdf_path = Path(urdf_path).resolve()
    if not urdf_path.is_file():
        raise FileNotFoundError(f"URDF not found: {urdf_path}")
    xml = urdf_path.read_text(encoding="utf-8")
    mesh_uri_prefix = urdf_path.parent.as_uri().rstrip("/") + "/meshes/"
    xml = xml.replace('filename="meshes/', f'filename="{mesh_uri_prefix}')
    xml = xml.replace("filename='meshes/", f"filename='{mesh_uri_prefix}")
    return xml


def write_rsp_params_file(urdf_path: Path, *, use_sim_time: bool) -> Path:
    """Create a temporary ROS 2 YAML parameters file for robot_state_publisher."""
    urdf_xml = load_urdf_with_resolved_meshes(urdf_path)
    payload = {
        "robot_state_publisher": {
            "ros__parameters": {
                "robot_description": urdf_xml,
                "use_sim_time": bool(use_sim_time),
            }
        }
    }
    fd, raw_path = tempfile.mkstemp(prefix="nerv_lekiwi_rsp_", suffix=".yaml")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            yaml.safe_dump(payload, fh, sort_keys=False)
    except BaseException:
        Path(raw_path).unlink(missing_ok=True)
        raise
    return Path(raw_path)


def build_child_specs(
    config: BringupConfig,
    rsp_params_file: Path,
    *,
    python_executable: str = sys.executable,
) -> list[ChildSpec]:
    """Build ordered child process launch specs for sim or real mode."""
    validate_config(config)

    variant_info = resolve_variant_paths(config.variant, config.repo_root)
    use_sim_time = config.mode == "sim"
    ros_root = Path(config.ros_root)
    rsp_bin = ros_root / "lib" / "robot_state_publisher" / "robot_state_publisher"
    rviz_bin = ros_root / "bin" / "rviz2"

    children: list[ChildSpec] = []

    if config.mode == "sim":
        arena_path: Path = variant_info["arena_path"]
        if not arena_path.is_file():
            raise FileNotFoundError(f"Compiled city arena XML not found: {arena_path}")
        world_cmd = [
            python_executable,
            "-m",
            "nerv_bridge_mujoco_ros2.world_bridge",
            "--arena",
            str(arena_path),
            "--world",
            "city-sandbox",
            "--body",
            str(variant_info["body_name"]),
            "--traffic-light-mode",
            config.traffic_light_mode,
            "--junction-sign",
            config.junction_sign,
            "--camera-fps",
            str(config.camera_fps),
            "--lidar-hz",
            str(config.lidar_hz),
            "--odom-hz",
            str(config.odom_hz),
        ]
        if config.no_http:
            world_cmd.append("--no-http")
        elif config.port > 0:
            world_cmd.extend(["--port", str(int(config.port))])
        if config.realtime_factor is not None:
            world_cmd.extend(["--realtime-factor", str(float(config.realtime_factor))])
        children.append(ChildSpec(name="nerv-world-ros2", argv=world_cmd, critical=True))

    if not rsp_bin.is_file():
        raise FileNotFoundError(f"robot_state_publisher binary not found: {rsp_bin}")
    children.append(
        ChildSpec(
            name="robot_state_publisher",
            argv=[
                str(rsp_bin),
                "--ros-args",
                "--params-file",
                str(rsp_params_file),
            ],
            critical=True,
        )
    )

    if config.rviz:
        if not rviz_bin.is_file():
            raise FileNotFoundError(f"rviz2 binary not found: {rviz_bin}")
        if not Path(config.rviz_config).is_file():
            raise FileNotFoundError(f"RViz2 config not found: {config.rviz_config}")
        children.append(
            ChildSpec(
                name="rviz2",
                argv=[
                    str(rviz_bin),
                    "-d",
                    str(config.rviz_config),
                    "--ros-args",
                    "-p",
                    f"use_sim_time:={'true' if use_sim_time else 'false'}",
                ],
                critical=False,
            )
        )

    if config.with_driver:
        if not Path(config.driver_script).is_file():
            raise FileNotFoundError(f"Autonomous driver script not found: {config.driver_script}")
        driver_cmd = [
            python_executable,
            str(config.driver_script),
        ]
        if use_sim_time:
            driver_cmd.append("--use-sim-time")
        children.append(ChildSpec(name="city_autonomous_driver", argv=driver_cmd, critical=False))

    return children


class BringupSession:
    """Managed multi-process ROS 2 bringup session with deterministic process-group cleanup."""

    def __init__(
        self,
        config: BringupConfig,
        *,
        python_executable: str = sys.executable,
        stdout: Any = None,
        stderr: Any = None,
    ) -> None:
        self.config = config
        self.python_executable = python_executable
        self._stdout = stdout
        self._stderr = stderr
        self._rsp_params_file: Path | None = None
        self._procs: list[tuple[ChildSpec, subprocess.Popen]] = []
        self._reported_exits: set[int] = set()
        self._lock = threading.RLock()
        self._closed = False

    @property
    def processes(self) -> list[tuple[str, subprocess.Popen]]:
        with self._lock:
            return [(spec.name, proc) for spec, proc in self._procs]

    def start(self) -> list[tuple[str, int]]:
        with self._lock:
            if self._procs:
                return [(spec.name, proc.pid) for spec, proc in self._procs]
            validate_config(self.config)
            self._closed = False
            self._reported_exits.clear()
            variant_info = resolve_variant_paths(self.config.variant, self.config.repo_root)
            use_sim_time = self.config.mode == "sim"
            self._rsp_params_file = write_rsp_params_file(
                variant_info["urdf_path"], use_sim_time=use_sim_time
            )
            env = build_ros2_env(
                domain_id=self.config.domain_id,
                ros_root=self.config.ros_root,
                repo_root=self.config.repo_root,
            )
            specs = build_child_specs(
                self.config,
                self._rsp_params_file,
                python_executable=self.python_executable,
            )
            try:
                for spec in specs:
                    proc = subprocess.Popen(
                        spec.argv,
                        env=env,
                        stdout=self._stdout,
                        stderr=self._stderr,
                        start_new_session=True,
                    )
                    self._procs.append((spec, proc))
            except BaseException:
                self.stop()
                raise
            return [(spec.name, proc.pid) for spec, proc in self._procs]

    def poll_critical_failure(self) -> tuple[str, int] | None:
        with self._lock:
            for spec, proc in self._procs:
                rc = proc.poll()
                if rc is not None and spec.critical:
                    return (spec.name, int(rc))
            return None

    def poll_noncritical_exits(self) -> list[tuple[str, int]]:
        exited: list[tuple[str, int]] = []
        with self._lock:
            for spec, proc in self._procs:
                if spec.critical or proc.pid in self._reported_exits:
                    continue
                rc = proc.poll()
                if rc is not None:
                    self._reported_exits.add(proc.pid)
                    exited.append((spec.name, int(rc)))
        return exited

    def stop(self, *, grace_s: float = 3.0) -> None:
        with self._lock:
            if self._closed and not self._procs and self._rsp_params_file is None:
                return
            self._closed = True
            procs = list(reversed(self._procs))
            self._procs.clear()
            self._reported_exits.clear()
            params_file = self._rsp_params_file
            self._rsp_params_file = None

        # Phase 1: polite SIGTERM to each child process group.
        for _spec, proc in procs:
            if proc.poll() is not None:
                continue
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            except Exception:
                try:
                    proc.terminate()
                except Exception:
                    pass

        deadline = time.monotonic() + max(0.1, float(grace_s))
        for _spec, proc in procs:
            remaining = max(0.0, deadline - time.monotonic())
            if proc.poll() is None:
                try:
                    proc.wait(timeout=remaining)
                except subprocess.TimeoutExpired:
                    pass

        # Phase 2: SIGKILL any lingering process groups and reap all children.
        for _spec, proc in procs:
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
            try:
                proc.wait(timeout=2.0)
            except Exception:
                pass

        if params_file is not None:
            try:
                params_file.unlink(missing_ok=True)
            except OSError:
                pass

    def __enter__(self) -> BringupSession:
        self.start()
        return self

    def __exit__(self, _exc_type: Any, _exc: Any, _tb: Any) -> None:
        self.stop()


def parse_args(argv: list[str] | None = None) -> BringupConfig:
    parser = argparse.ArgumentParser(
        prog="lekiwi_city_bringup",
        description="TurtleBot-style one-click sim/real ROS 2 Jazzy bringup for LeKiwi.",
    )
    parser.add_argument("--mode", choices=("sim", "real"), default="sim")
    parser.add_argument("--variant", choices=("base", "full"), default="base")
    parser.add_argument("--domain-id", type=int, default=None, help="Isolated ROS_DOMAIN_ID.")
    parser.add_argument("--rviz", action="store_true", help="Launch RViz2 with lekiwi_city.rviz.")
    parser.add_argument(
        "--traffic-light-mode",
        choices=("auto", "red", "yellow", "green"),
        default="auto",
        help="Initial South traffic-light mode (sim only).",
    )
    parser.add_argument(
        "--junction-sign",
        choices=("straight", "right_turn"),
        default="straight",
        help="Initial West T-junction regulatory sign (sim only).",
    )
    parser.add_argument("--no-http", action="store_true", help="Disable world bridge HTTP server.")
    parser.add_argument("--port", type=int, default=0, help="Optional world bridge HTTP port.")
    parser.add_argument(
        "--with-driver",
        action="store_true",
        help="Also launch the pure-ROS-2 city_autonomous_driver node.",
    )
    parser.add_argument("--realtime-factor", type=float, default=None)
    parser.add_argument("--camera-fps", type=float, default=15.0)
    parser.add_argument("--lidar-hz", type=float, default=10.0)
    parser.add_argument("--odom-hz", type=float, default=50.0)
    args = parser.parse_args(argv)
    cfg = BringupConfig(
        mode=args.mode,
        variant=args.variant,
        domain_id=args.domain_id,
        rviz=bool(args.rviz),
        traffic_light_mode=args.traffic_light_mode,
        junction_sign=args.junction_sign,
        no_http=bool(args.no_http),
        with_driver=bool(args.with_driver),
        port=int(args.port),
        realtime_factor=args.realtime_factor,
        camera_fps=float(args.camera_fps),
        lidar_hz=float(args.lidar_hz),
        odom_hz=float(args.odom_hz),
    )
    try:
        validate_config(cfg)
    except ValueError as err:
        parser.error(str(err))
    return cfg


def main(argv: list[str] | None = None) -> int:
    config = parse_args(argv)
    stop_event = threading.Event()

    def _handle_signal(_signum: int, _frame: Any) -> None:
        stop_event.set()

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    session = BringupSession(config)
    try:
        started = session.start()
        domain_display = (
            str(config.domain_id)
            if config.domain_id is not None
            else os.environ.get("ROS_DOMAIN_ID", "0")
        )
        proc_summary = ", ".join(f"{name}(pid={pid})" for name, pid in started)
        print(
            f"[lekiwi_city_bringup] mode={config.mode} variant={config.variant} "
            f"use_sim_time={config.mode == 'sim'} domain_id={domain_display} | {proc_summary}",
            flush=True,
        )
        while not stop_event.wait(0.15):
            for name, rc in session.poll_noncritical_exits():
                stream = sys.stderr if rc != 0 else sys.stdout
                print(
                    f"[lekiwi_city_bringup] child {name} exited with code {rc}",
                    file=stream,
                    flush=True,
                )
            failure = session.poll_critical_failure()
            if failure is not None:
                name, rc = failure
                print(
                    f"[lekiwi_city_bringup] critical child {name} exited with code {rc}; shutting down",
                    file=sys.stderr,
                    flush=True,
                )
                return rc if rc != 0 else 1
    finally:
        session.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
