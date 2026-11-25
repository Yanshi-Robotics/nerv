"""Metadata-only ROS 2 runtime provider package for NERV.

Native ROS 2 (`rclpy`) and simulation (`mujoco`) dependencies load lazily on
preparation or world-bridge startup, never during provider discovery.
"""
from __future__ import annotations

from .provider import Ros2Provider

__all__ = ["Ros2Provider"]
