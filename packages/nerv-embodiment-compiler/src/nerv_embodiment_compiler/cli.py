"""CLI entrypoints for compiling and qualifying EmbodimentSpec v2 bundles."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from nerv_runtime_sdk.license_firewall import LicenseViolationError

from .compiler import (
    compile_embodiment,
    default_embodiments_root,
    default_quarantined_embodiments_root,
)
from .gates import run_all_gates


def _resolve_embodiment_dir(specifier: str) -> Path:
    cand = Path(specifier)
    if cand.is_dir():
        return cand
    if cand.is_file():
        return cand.parent
    comm = default_embodiments_root() / specifier
    if comm.is_dir():
        return comm
    quar = default_quarantined_embodiments_root() / specifier
    if quar.is_dir():
        return quar
    return comm


def compile_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Compile EmbodimentSpec v2 YAML into the 9-file bundle.")
    parser.add_argument("--embodiment", required=True, help="Embodiment ID or path to embodiment.yaml")
    parser.add_argument("--out", default=None, help="Output bundle directory (defaults to <emb_dir>/compiled)")
    parser.add_argument(
        "--target-pool",
        default="commercial_clean",
        choices=("commercial_clean", "research_nc_eval_only"),
        help="Target compliance pool (default: commercial_clean)",
    )
    parser.add_argument("--emit-body-yaml", action="store_true", help="Also emit compatible body.yaml next to embodiment.yaml")
    args = parser.parse_args(argv)

    cand = Path(args.embodiment)
    yaml_path = cand if cand.is_file() else (_resolve_embodiment_dir(args.embodiment) / "embodiment.yaml")
    out_dir = Path(args.out) if args.out else (yaml_path.parent / "compiled")
    try:
        bundle = compile_embodiment(
            yaml_path,
            out_dir,
            target_pool=args.target_pool,
            emit_body_yaml=args.emit_body_yaml,
        )
    except LicenseViolationError as exc:
        print(
            json.dumps(
                {
                    "ok": False,
                    "exit_code": exc.exit_code,
                    "target_pool": exc.target_pool,
                    "violations": list(exc.violations),
                },
                indent=2,
            ),
            file=sys.stderr,
        )
        return exc.exit_code
    print(
        json.dumps(
            {
                "ok": True,
                "embodiment_id": bundle.embodiment_id,
                "output_dir": str(bundle.output_dir),
                "files": sorted(bundle.files.keys()),
                "normal_apt_summary": bundle.reachability_profile["normal_apt_summary"],
            },
            indent=2,
        )
    )
    return 0


def qualify_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run all 10 onboarding gates (G1..G7 incl. G2b/G2c/G5b) on a compiled embodiment."
    )
    parser.add_argument("--embodiment", required=True, help="Embodiment ID or directory path")
    parser.add_argument("--repo-root", default=None, help="NERV repository root for Gate 7 check")
    parser.add_argument(
        "--target-pool",
        default="commercial_clean",
        choices=("commercial_clean", "research_nc_eval_only"),
        help="Target compliance pool (default: commercial_clean)",
    )
    args = parser.parse_args(argv)

    emb_dir = _resolve_embodiment_dir(args.embodiment)
    report = run_all_gates(emb_dir, repo_root=args.repo_root, target_pool=args.target_pool)
    print(report.model_dump_json(indent=2))
    if not report.ok and report.gates["G1_spdx_provenance"].metrics.get("exit_code") == 42:
        return 42
    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(qualify_main(sys.argv[1:]))
