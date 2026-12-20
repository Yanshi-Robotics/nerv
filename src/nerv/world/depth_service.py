"""Read-only metric depth HTTP service for MuJoCo WorldSim and SharedWorld endpoints."""
from __future__ import annotations

import base64
from typing import Any

import anyio.to_thread
from fastapi import FastAPI
from fastapi.responses import JSONResponse, Response
import mujoco
import numpy as np


def _render_depth_from_view(view: Any, name: str) -> dict[str, Any]:
    cam = view._camera_for(name)

    def job(renderer: mujoco.Renderer) -> tuple[np.ndarray, float, float]:
        with view._lock:
            renderer.update_scene(view.data, camera=cam)
            t = float(view.data.time)
            cid = mujoco.mj_name2id(view.model, mujoco.mjtObj.mjOBJ_CAMERA, cam)
            fovy_deg = float(view.model.cam_fovy[cid])
        renderer.enable_depth_rendering()
        try:
            depth = np.ascontiguousarray(renderer.render(), dtype="<f4").copy()
        finally:
            renderer.disable_depth_rendering()
        return depth, t, fovy_deg

    depth, t, fovy_deg = view.render.run(job)
    return {
        "depth": depth,
        "width": int(depth.shape[1]),
        "height": int(depth.shape[0]),
        "fovy_deg": fovy_deg,
        "timestamp_s": t,
        "encoding": "32FC1",
    }


def capture_depth(sim: Any, name: str) -> dict[str, Any]:
    """Capture planar metric z-depth (32FC1 meters along -Z_cam) for camera ``name``."""
    owner = getattr(sim, "owner", None)
    rid = getattr(sim, "robot_id", None) or getattr(sim, "robot_instance_id", None)
    if owner is not None and rid is not None:
        with owner._access:
            if owner._changing:
                raise RuntimeError("World topology is changing; retry after a fresh observation")
            owner._readers += 1
        try:
            view = owner.view(rid)
            return _render_depth_from_view(view, name)
        finally:
            with owner._access:
                owner._readers -= 1
                owner._access.notify_all()
    return _render_depth_from_view(sim, name)


def attach_depth_routes(app: FastAPI, sim: Any) -> FastAPI:
    """Attach ``GET /sensors/{name}/depth`` onto a FastAPI world or robot sub-app."""
    if getattr(app.state, "_nerv_depth_routes_attached", False):
        return app
    app.state._nerv_depth_routes_attached = True

    @app.get("/sensors/{name}/depth")
    async def sensor_depth(name: str, format: str = "raw"):
        fmt = str(format or "raw").strip().lower()
        if fmt not in ("raw", "binary", "json"):
            return JSONResponse(
                {"ok": False, "error": f"unsupported depth format {format!r}; expected raw or json"},
                status_code=400,
            )
        try:
            result = await anyio.to_thread.run_sync(capture_depth, sim, name)
        except KeyError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=404)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, status_code=503)

        depth = result["depth"]
        headers = {
            "X-Image-Width": str(result["width"]),
            "X-Image-Height": str(result["height"]),
            "X-Camera-Fovy-Deg": f"{result['fovy_deg']:.9g}",
            "X-Depth-Encoding": str(result["encoding"]),
            "X-Timestamp-S": f"{result['timestamp_s']:.6f}",
            "Cache-Control": "no-store",
        }
        if fmt == "json":
            finite = depth[np.isfinite(depth)]
            payload = {
                "ok": True,
                "camera": name,
                "width": result["width"],
                "height": result["height"],
                "fovy_deg": result["fovy_deg"],
                "encoding": result["encoding"],
                "timestamp_s": result["timestamp_s"],
                "min_depth_m": float(finite.min()) if finite.size else None,
                "max_depth_m": float(finite.max()) if finite.size else None,
                "depth_b64": base64.b64encode(depth.tobytes()).decode("ascii"),
            }
            return JSONResponse(content=payload, headers=headers)
        return Response(content=depth.tobytes(), media_type="application/octet-stream", headers=headers)

    return app
