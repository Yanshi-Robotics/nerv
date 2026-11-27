"""Validate pure-Python ROS 2 runtime provider imports offline without opening DDS."""
from __future__ import annotations

import json
import os
from pathlib import Path


def _ros2_system_available() -> bool:
    if os.environ.get("ROS_DISTRO"):
        return True
    if Path("/opt/ros/jazzy/setup.bash").is_file():
        return True
    try:
        import importlib.util
        return importlib.util.find_spec("rclpy") is not None
    except Exception:
        return False


def main() -> None:
    import filelock
    import jsonschema
    import numpy as np
    from PIL import Image
    import yaml
    from nerv_runtime_ros2 import Ros2Provider

    assert all((filelock, jsonschema, np, Image, yaml))
    manifest = Ros2Provider().describe()
    manifest.check_protocol()
    print(json.dumps({
        "ok": True,
        "provider": manifest.id,
        "version": manifest.version,
        "ros2_system_available": _ros2_system_available(),
        "hardware_connected": False,
    }))


if __name__ == "__main__":
    main()
