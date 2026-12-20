"""Run a world node:  python -m nerv.world --world W --body B --http-port P --bus-port Q
                   python -m nerv.world --arena scene.xml --http-port P --bus-port Q"""
from __future__ import annotations

import sys

from . import mujoco_node
from .depth_service import attach_depth_routes

_ORIG_BUILD_APP = mujoco_node.build_app


def build_app_with_depth(sim, cors_origins):
    app = _ORIG_BUILD_APP(sim, cors_origins)
    attach_depth_routes(app, sim)
    return app


def main(argv: list[str] | None = None) -> int:
    prev = mujoco_node.build_app
    mujoco_node.build_app = build_app_with_depth
    try:
        return mujoco_node.main(argv)
    finally:
        mujoco_node.build_app = prev


if __name__ == "__main__":
    sys.exit(main())
