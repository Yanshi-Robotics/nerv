"""Real OpenUSD (`pxr` + `mujoco-usd-converter`) export and stage integrity inspection.

Portably locates an interpreter with ``mujoco_usd_converter`` / ``pxr`` installed
(in-process, via ``NERV_MJCF2USD_PYTHON`` / ``NERV_PXR_PYTHON``, or via sibling
``runtime-envs/{asset-mjcf2usd,asset-build}`` environments) without embedding
machine-specific absolute paths.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
from typing import Any


def _candidate_python_paths(*, prefer_mjcf2usd: bool) -> list[Path]:
    candidates: list[Path] = []
    env_keys = (
        ("NERV_MJCF2USD_PYTHON", "NERV_PXR_PYTHON")
        if prefer_mjcf2usd
        else ("NERV_PXR_PYTHON", "NERV_MJCF2USD_PYTHON")
    )
    for key in env_keys:
        val = os.environ.get(key, "").strip()
        if val:
            candidates.append(Path(val))

    venv_names = ("asset-mjcf2usd", "asset-build") if prefer_mjcf2usd else ("asset-build", "asset-mjcf2usd")
    search_roots: list[Path] = []
    for base in (Path(__file__).resolve(), Path.cwd().resolve()):
        for parent in (base, *base.parents):
            if parent not in search_roots:
                search_roots.append(parent)
    for root in search_roots:
        for vname in venv_names:
            for rel in (Path(vname) / "bin" / "python", Path("runtime-envs") / vname / "bin" / "python"):
                cand = root / rel
                if cand.is_file() and cand not in candidates:
                    candidates.append(cand)
    return candidates


def _clean_subprocess_env() -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONHASHSEED"] = "0"
    env.pop("PYTHONPATH", None)
    return env


def _python_has_module(py_bin: Path, module_name: str) -> bool:
    if not py_bin.is_file():
        return False
    proc = subprocess.run(
        [str(py_bin), "-B", "-c", f"import {module_name}"],
        capture_output=True,
        text=True,
        env=_clean_subprocess_env(),
        timeout=15,
    )
    return proc.returncode == 0


def find_pxr_python(*, prefer_mjcf2usd: bool = True) -> Path | None:
    """Locate a Python interpreter capable of running ``mujoco_usd_converter`` or ``pxr``."""
    required = "mujoco_usd_converter" if prefer_mjcf2usd else "pxr"
    try:
        __import__(required)
        return Path(sys.executable)
    except Exception:
        pass

    for cand in _candidate_python_paths(prefer_mjcf2usd=prefer_mjcf2usd):
        if _python_has_module(cand, required):
            return cand
    return None


_MJCF2USD_RUNNER = textwrap.dedent(
    r"""
    import json
    import pathlib
    import sys
    import tempfile

    import numpy as np
    import stl
    import usdex.core
    import mujoco_usd_converter
    import mujoco_usd_converter._impl.mesh as _mesh_mod
    from pxr import Sdf, Tf, Usd, UsdGeom, UsdPhysics, Vt

    def _safe_convert_stl(prim, input_path):
        stl_mesh = stl.Mesh.from_file(input_path, calculate_normals=False)
        raw_pts = stl_mesh.points.reshape(-1, 3)
        n_tris = stl_mesh.points.shape[0]
        points = usdex.core.Vec3fPrimvarData(
            UsdGeom.Tokens.vertex,
            _mesh_mod.convert_vec3f_array(stl_mesh.points),
        )
        points.index()
        if points.hasIndices():
            face_vertex_indices = points.indices()
        else:
            face_vertex_indices = Vt.IntArray(list(range(len(raw_pts))))
        face_vertex_counts = [3] * n_tris
        normals = None
        if stl_mesh.normals.any():
            normals = usdex.core.Vec3fPrimvarData(
                UsdGeom.Tokens.uniform,
                _mesh_mod.convert_vec3f_array(stl_mesh.normals),
            )
            normals.index()
        usd_mesh = usdex.core.definePolyMesh(
            prim.GetParent(),
            prim.GetName(),
            faceVertexCounts=Vt.IntArray(face_vertex_counts),
            faceVertexIndices=Vt.IntArray(face_vertex_indices),
            points=points.values(),
            normals=normals,
        )
        if not usd_mesh:
            Tf.RaiseRuntimeError(f'Failed to convert STL "{prim.GetPath()}" from {input_path}')
        return usd_mesh

    def _safe_convert_obj(prim, input_path):
        verts = []
        vnorms = []
        vuvs = []
        face_counts = []
        v_indices = []
        n_indices = []
        t_indices = []
        has_n = True
        has_t = True
        with pathlib.Path(input_path).open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                s = line.strip()
                if not s or s.startswith("#"):
                    continue
                if s.startswith("v "):
                    parts = s.split()
                    if len(parts) >= 4:
                        verts.append((float(parts[1]), float(parts[2]), float(parts[3])))
                elif s.startswith("vn "):
                    parts = s.split()
                    if len(parts) >= 4:
                        vnorms.append((float(parts[1]), float(parts[2]), float(parts[3])))
                elif s.startswith("vt "):
                    parts = s.split()
                    if len(parts) >= 3:
                        vuvs.append((float(parts[1]), float(parts[2])))
                elif s.startswith("f "):
                    toks = s.split()[1:]
                    if len(toks) < 3:
                        continue
                    nv = len(verts)
                    nn = len(vnorms)
                    nt = len(vuvs)
                    f_v = []
                    f_n = []
                    f_t = []
                    for tok in toks:
                        seg = tok.split("/")
                        vi = int(seg[0])
                        vi = (nv + vi) if vi < 0 else (vi - 1)
                        f_v.append(vi)
                        if len(seg) >= 2 and seg[1]:
                            ti = int(seg[1])
                            ti = (nt + ti) if ti < 0 else (ti - 1)
                            f_t.append(ti)
                        else:
                            has_t = False
                        if len(seg) >= 3 and seg[2]:
                            ni = int(seg[2])
                            ni = (nn + ni) if ni < 0 else (ni - 1)
                            f_n.append(ni)
                        else:
                            has_n = False
                    face_counts.append(len(f_v))
                    v_indices.extend(f_v)
                    if has_n:
                        n_indices.extend(f_n)
                    if has_t:
                        t_indices.extend(f_t)

        if not verts or not face_counts:
            Tf.RaiseRuntimeError(f'OBJ file "{input_path}" contains no valid faces')

        v_arr = np.asarray(verts, dtype=np.float32)
        vi_arr = np.asarray(v_indices, dtype=np.int32)
        uniq_v = np.unique(vi_arr)
        remapped_v = np.searchsorted(uniq_v, vi_arr).astype(np.int32)
        pts_vt = Vt.Vec3fArray.FromNumpy(v_arr[uniq_v])

        normals_pv = None
        if has_n and vnorms and len(n_indices) == len(v_indices):
            n_arr = np.asarray(vnorms, dtype=np.float32)
            ni_arr = np.asarray(n_indices, dtype=np.int32)
            uniq_n = np.unique(ni_arr)
            remapped_n = np.searchsorted(uniq_n, ni_arr).astype(np.int32)
            normals_pv = usdex.core.Vec3fPrimvarData(
                UsdGeom.Tokens.faceVarying,
                Vt.Vec3fArray.FromNumpy(n_arr[uniq_n]),
                Vt.IntArray.FromNumpy(remapped_n),
            )
            normals_pv.index()

        uvs_pv = None
        if has_t and vuvs and len(t_indices) == len(v_indices):
            t_arr = np.asarray(vuvs, dtype=np.float32)
            ti_arr = np.asarray(t_indices, dtype=np.int32)
            uniq_t = np.unique(ti_arr)
            remapped_t = np.searchsorted(uniq_t, ti_arr).astype(np.int32)
            uvs_pv = usdex.core.Vec2fPrimvarData(
                UsdGeom.Tokens.faceVarying,
                Vt.Vec2fArray.FromNumpy(t_arr[uniq_t]),
                Vt.IntArray.FromNumpy(remapped_t),
            )
            uvs_pv.index()

        usd_mesh = usdex.core.definePolyMesh(
            prim.GetParent(),
            prim.GetName(),
            faceVertexCounts=Vt.IntArray(face_counts),
            faceVertexIndices=Vt.IntArray.FromNumpy(remapped_v),
            points=pts_vt,
            normals=normals_pv,
            uvs=uvs_pv,
        )
        if not usd_mesh:
            Tf.RaiseRuntimeError(f'Failed to convert OBJ "{prim.GetPath()}" from {input_path}')
        return usd_mesh

    _mesh_mod.convert_stl = _safe_convert_stl
    _mesh_mod.convert_obj = _safe_convert_obj

    mjcf_path = pathlib.Path(sys.argv[1]).resolve()
    usd_out_path = pathlib.Path(sys.argv[2]).resolve()
    model_name = sys.argv[3]

    with tempfile.TemporaryDirectory(prefix="nerv_mjcf2usd_") as td:
        conv = mujoco_usd_converter.Converter(
            layer_structure=False,
            scene=False,
            comment=f"NERV 2.0.0 compiled OpenUSD stage for {model_name}",
        )
        asset = conv.convert(str(mjcf_path), td)
        raw_usd = pathlib.Path(asset.path)
        stage = Usd.Stage.Open(str(raw_usd))
        if stage is None:
            raise RuntimeError(f"Failed to open converted USD stage: {raw_usd}")

        arts = [pr for pr in stage.Traverse() if pr.HasAPI(UsdPhysics.ArticulationRootAPI)]
        if not arts:
            rbs = [pr for pr in stage.Traverse() if pr.HasAPI(UsdPhysics.RigidBodyAPI)]
            target = rbs[0] if rbs else stage.GetDefaultPrim()
            if target and target.IsValid():
                UsdPhysics.ArticulationRootAPI.Apply(target)
                arts = [target]

        root_layer = stage.GetRootLayer()
        root_layer.documentation = f"NERV 2.0.0 compiled OpenUSD stage for {model_name}"
        canonical_txt = root_layer.ExportToString()

        # Deterministically canonicalize Usd.Stage.Flatten's hash-ordered /Flattened_Prototype_N prims
        # by assigning indices in first-reference order and emitting top-level prototype blocks (parsed
        # via exact brace depth) in canonical 1..N order so PXR-USDC output is 100% byte-deterministic!
        import re as _re

        lines = canonical_txt.splitlines(keepends=True)
        kept_lines = []
        proto_blocks = {}
        i = 0
        n_lines = len(lines)
        while i < n_lines:
            m_hdr = _re.match(r'^(?:over|def|class)\s+"(Flattened_Prototype_\d+)"', lines[i])
            if m_hdr:
                pname = m_hdr.group(1)
                block = [lines[i]]
                depth = lines[i].count("{") - lines[i].count("}")
                saw_open = "{" in lines[i]
                i += 1
                while i < n_lines and (not saw_open or depth > 0):
                    block.append(lines[i])
                    if "{" in lines[i]:
                        saw_open = True
                    depth += lines[i].count("{") - lines[i].count("}")
                    i += 1
                proto_blocks[pname] = "".join(block)
            else:
                kept_lines.append(lines[i])
                i += 1

        if proto_blocks:
            body_txt = "".join(kept_lines)
            # Determine canonical order by first reference inside the scene hierarchy
            ordered_old = []
            for m_ref in _re.finditer(r"</(Flattened_Prototype_\d+)>", body_txt):
                rn = m_ref.group(1)
                if rn in proto_blocks and rn not in ordered_old:
                    ordered_old.append(rn)
            for rn in sorted(proto_blocks.keys()):
                if rn not in ordered_old:
                    ordered_old.append(rn)

            rebuilt = body_txt.rstrip() + "\n\n" + "\n".join(proto_blocks[rn].rstrip() + "\n" for rn in ordered_old)
            old_to_tmp = {old_n: f"__NERV_PROTO_TMP_{idx + 1}__" for idx, old_n in enumerate(ordered_old)}
            for old_n, tmp_n in old_to_tmp.items():
                rebuilt = _re.sub(rf"(?<![A-Za-z0-9_]){_re.escape(old_n)}(?![A-Za-z0-9_])", tmp_n, rebuilt)
            for idx in range(len(ordered_old)):
                rebuilt = rebuilt.replace(f"__NERV_PROTO_TMP_{idx + 1}__", f"Flattened_Prototype_{idx + 1}")
            canonical_txt = rebuilt

        anon = Sdf.Layer.CreateAnonymous(".usda")
        anon.ImportFromString(canonical_txt)
        usd_out_path.parent.mkdir(parents=True, exist_ok=True)
        anon.Export(str(usd_out_path), args={"format": "usdc"})

        check_stage = Usd.Stage.Open(str(usd_out_path))
        meshes = [pr for pr in check_stage.Traverse() if pr.IsA(UsdGeom.Mesh)]
        total_pts = sum(len(UsdGeom.Mesh(m).GetPointsAttr().Get() or []) for m in meshes)
        art_paths = [str(pr.GetPath()) for pr in check_stage.Traverse() if pr.HasAPI(UsdPhysics.ArticulationRootAPI)]

    print(
        json.dumps(
            {
                "ok": True,
                "usd_path": str(usd_out_path),
                "size_bytes": usd_out_path.stat().st_size,
                "mesh_prim_count": len(meshes),
                "total_mesh_points": total_pts,
                "articulation_root_prims": art_paths,
            }
        )
    )
    """
).strip()


_PXR_INSPECT_RUNNER = textwrap.dedent(
    r"""
    import json
    import pathlib
    import sys

    from pxr import Usd, UsdGeom, UsdPhysics

    usd_path = pathlib.Path(sys.argv[1]).resolve()
    raw = usd_path.read_bytes()
    file_format = "usdc" if raw[:8] == b"PXR-USDC" else ("usda" if raw.startswith(b"#usda 1.0") else "unknown")

    stage = Usd.Stage.Open(str(usd_path))
    if stage is None:
        print(json.dumps({"ok": False, "file_format": file_format, "errors": [f"Usd.Stage.Open returned None for {usd_path}"]}))
        sys.exit(0)

    up_axis = UsdGeom.GetStageUpAxis(stage)
    mpu = float(UsdGeom.GetStageMetersPerUnit(stage))
    prim_count = 0
    mesh_prim_count = 0
    empty_mesh_prims = 0
    total_mesh_points = 0
    articulation_roots = []
    rigid_body_count = 0
    joint_count = 0

    for pr in stage.Traverse():
        prim_count += 1
        if pr.IsA(UsdGeom.Mesh):
            mesh_prim_count += 1
            pts = UsdGeom.Mesh(pr).GetPointsAttr().Get()
            n_pts = len(pts) if pts is not None else 0
            if n_pts <= 0:
                empty_mesh_prims += 1
            total_mesh_points += n_pts
        if pr.HasAPI(UsdPhysics.ArticulationRootAPI):
            articulation_roots.append(str(pr.GetPath()))
        if pr.HasAPI(UsdPhysics.RigidBodyAPI):
            rigid_body_count += 1
        if pr.IsA(UsdPhysics.Joint):
            joint_count += 1

    print(
        json.dumps(
            {
                "ok": True,
                "file_format": file_format,
                "up_axis": str(up_axis),
                "meters_per_unit": mpu,
                "prim_count": prim_count,
                "mesh_prim_count": mesh_prim_count,
                "empty_mesh_prims": empty_mesh_prims,
                "total_mesh_points": total_mesh_points,
                "articulation_root_prims": articulation_roots,
                "rigid_body_count": rigid_body_count,
                "joint_count": joint_count,
                "errors": [],
            }
        )
    )
    """
).strip()


def export_mjcf_to_openusd(
    mjcf_path: Path | str,
    usd_out_path: Path | str,
    *,
    model_name: str,
    python_bin: Path | str | None = None,
) -> dict[str, Any]:
    """Compile an MJCF file into a deterministic binary OpenUSD (`model.usd`) stage."""
    py = Path(python_bin) if python_bin is not None else find_pxr_python(prefer_mjcf2usd=True)
    if py is None:
        raise RuntimeError(
            "Unable to locate a Python interpreter with `mujoco_usd_converter` installed "
            "(set NERV_MJCF2USD_PYTHON or provision runtime-envs/asset-mjcf2usd)."
        )

    mjcf = Path(mjcf_path).resolve()
    out_usd = Path(usd_out_path).resolve()
    env = _clean_subprocess_env()
    with tempfile.NamedTemporaryFile(mode="w", suffix=".py", encoding="utf-8", delete=True) as script_f:
        script_f.write(_MJCF2USD_RUNNER)
        script_f.flush()
        proc = subprocess.run(
            [str(py), "-B", script_f.name, str(mjcf), str(out_usd), model_name],
            capture_output=True,
            text=True,
            env=env,
            timeout=180,
        )
    if proc.returncode != 0:
        raise RuntimeError(
            f"mujoco-usd-converter failed (rc={proc.returncode}) on {mjcf}:\n"
            f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip().startswith("{")]
    if not lines:
        raise RuntimeError(f"mujoco-usd-converter emitted no JSON receipt:\n{proc.stdout}\n{proc.stderr}")
    return json.loads(lines[-1])


def inspect_openusd_stage(
    usd_path: Path | str,
    *,
    python_bin: Path | str | None = None,
) -> dict[str, Any]:
    """Inspect an OpenUSD file via genuine ``pxr.Usd.Stage.Open``."""
    target = Path(usd_path).resolve()
    if not target.is_file():
        return {"ok": False, "file_format": "missing", "errors": [f"USD file not found: {target}"]}

    # Fast in-process path if pxr is available in the current interpreter
    if python_bin is None:
        try:
            from pxr import Usd, UsdGeom, UsdPhysics

            raw = target.read_bytes()
            file_format = (
                "usdc"
                if raw[:8] == b"PXR-USDC"
                else ("usda" if raw.startswith(b"#usda 1.0") else "unknown")
            )
            stage = Usd.Stage.Open(str(target))
            if stage is None:
                return {"ok": False, "file_format": file_format, "errors": [f"Usd.Stage.Open returned None for {target}"]}
            up_axis = str(UsdGeom.GetStageUpAxis(stage))
            mpu = float(UsdGeom.GetStageMetersPerUnit(stage))
            prim_count = 0
            mesh_prim_count = 0
            empty_mesh_prims = 0
            total_mesh_points = 0
            articulation_roots: list[str] = []
            rigid_body_count = 0
            joint_count = 0
            for pr in stage.Traverse():
                prim_count += 1
                if pr.IsA(UsdGeom.Mesh):
                    mesh_prim_count += 1
                    pts = UsdGeom.Mesh(pr).GetPointsAttr().Get()
                    n_pts = len(pts) if pts is not None else 0
                    if n_pts <= 0:
                        empty_mesh_prims += 1
                    total_mesh_points += n_pts
                if pr.HasAPI(UsdPhysics.ArticulationRootAPI):
                    articulation_roots.append(str(pr.GetPath()))
                if pr.HasAPI(UsdPhysics.RigidBodyAPI):
                    rigid_body_count += 1
                if pr.IsA(UsdPhysics.Joint):
                    joint_count += 1
            return {
                "ok": True,
                "file_format": file_format,
                "up_axis": up_axis,
                "meters_per_unit": mpu,
                "prim_count": prim_count,
                "mesh_prim_count": mesh_prim_count,
                "empty_mesh_prims": empty_mesh_prims,
                "total_mesh_points": total_mesh_points,
                "articulation_root_prims": articulation_roots,
                "rigid_body_count": rigid_body_count,
                "joint_count": joint_count,
                "errors": [],
            }
        except ImportError:
            pass

    py = Path(python_bin) if python_bin is not None else find_pxr_python(prefer_mjcf2usd=False)
    if py is None:
        return {
            "ok": False,
            "file_format": "unknown",
            "errors": ["Unable to locate a Python interpreter with `pxr` (OpenUSD) installed"],
        }

    env = _clean_subprocess_env()
    with tempfile.NamedTemporaryFile(mode="w", suffix=".py", encoding="utf-8", delete=True) as script_f:
        script_f.write(_PXR_INSPECT_RUNNER)
        script_f.flush()
        proc = subprocess.run(
            [str(py), "-B", script_f.name, str(target)],
            capture_output=True,
            text=True,
            env=env,
            timeout=60,
        )
    if proc.returncode != 0:
        return {
            "ok": False,
            "file_format": "unknown",
            "errors": [f"pxr inspection subprocess failed (rc={proc.returncode}): {proc.stderr.strip()[:300]}"],
        }
    lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip().startswith("{")]
    if not lines:
        return {"ok": False, "file_format": "unknown", "errors": ["pxr inspection emitted no JSON output"]}
    return json.loads(lines[-1])
