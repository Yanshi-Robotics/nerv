"""The launcher really spawns a node as a subprocess and waits for /health."""
import os
from pathlib import Path

from nerv.platform.launcher import Launcher
from nerv.platform.registry import Registry


def test_launch_example_calculator_tool_node(monkeypatch, tmp_path):
    from nerv import config
    example_root = Path(__file__).resolve().parents[1] / "examples" / "calculator-tool"
    monkeypatch.setattr(config, "NODE_PORTS", os.environ.get("NERV_NODE_PORTS", config.NODE_PORTS))
    monkeypatch.setenv("NERV_REGISTRY_PATHS", str(example_root))
    existing_pp = os.environ.get("PYTHONPATH", "")
    monkeypatch.setenv("PYTHONPATH", str(example_root) + (os.pathsep + existing_pp if existing_pp else ""))
    reg = Registry()
    tool = reg.tool("calculator").model_copy(update={"env": {"PYTHONPATH": str(example_root)}})
    lau = Launcher(reg)
    lau.log_dir = str(tmp_path)
    try:
        h = lau.ensure_tool(tool)
        assert h.alive() and h.meta.get("node") == "tool" and "calc" in h.meta.get("tools", [])
        assert lau.ensure_tool(tool) is h          # idempotent
        assert os.path.isfile(h.log_path)
    finally:
        lau.stop_all()
    assert not lau.nodes
