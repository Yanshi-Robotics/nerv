"""Verify optional imports in the selected interpreter without model or hardware access."""
import json
from importlib.metadata import version


def main():
    from accelerate import Accelerator
    from lerobot.policies.smolvla.modeling_smolvla import SmolVLAPolicy
    from num2words import num2words
    from transformers import AutoProcessor
    from .install_check import main as check_device_runtime
    from nerv_runtime_sdk.policies import backend

    check_device_runtime()
    if not all((Accelerator, SmolVLAPolicy, AutoProcessor, num2words, backend("lerobot-smolvla"))):
        raise RuntimeError("Incomplete native SmolVLA runtime")
    print(json.dumps({"ok": True, "backend": "lerobot-smolvla", "transformers": version("transformers"),
                      "hardware_connected": False, "checkpoint_loaded": False}))


if __name__ == "__main__":
    main()
