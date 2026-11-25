"""Run the example calculator tool node: python -m calculator_tool --port P"""
from __future__ import annotations

import argparse
import os
import sys

import uvicorn

from . import calculator
from .node import build_tool_app


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="calculator_tool")
    ap.add_argument("--host", default=os.environ.get("NERV_NODE_BIND_HOST", "127.0.0.1"))
    ap.add_argument("--port", type=int, required=True)
    a = ap.parse_args(argv)
    app = build_tool_app("calculator", calculator.TOOLS, calculator.call, version="0")
    print(f"[nerv example tool] calculator http://{a.host}:{a.port}", flush=True)
    uvicorn.run(app, host=a.host, port=a.port, log_level="warning")
    return 0


if __name__ == "__main__":
    sys.exit(main())
