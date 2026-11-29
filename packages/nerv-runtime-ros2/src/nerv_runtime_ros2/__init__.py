"""Metadata-only pure-Python ROS 2 runtime provider package for NERV.

Native ROS 2 (`rclpy`) dependencies load lazily during runtime preparation, never
during provider discovery. MuJoCo simulation bridging lives in ``nerv-bridge-mujoco-ros2``.
"""
from __future__ import annotations

from .provider import Ros2Provider

__all__ = ["Ros2Provider"]
