"""Local native policy loading; no robot creation, connection or actuator writes."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path


def artifact_files(manifest: dict):
    value = manifest.get("path") or os.environ.get(manifest.get("root_env", ""), "")
    if not value:
        raise ValueError("select a local checkpoint directory")
    root = Path(value).expanduser().resolve(strict=True)
    for name, digest in manifest["sha256"].items():
        file = (root / name).resolve()
        if not file.is_relative_to(root):
            raise ValueError("policy file escapes the checkpoint directory")
        if not file.is_file():
            raise ValueError(f"policy artifact file missing: {name}")
        with file.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                raise ValueError(f"policy artifact fingerprint mismatch: {name}")
    return root


class NativeRunner:
    model_type = "act"

    def __init__(self, manifest: dict, device: str):
        root = artifact_files(manifest)
        import torch
        from lerobot.configs.policies import PreTrainedConfig
        from lerobot.policies.factory import get_policy_class, make_pre_post_processors
        config = PreTrainedConfig.from_pretrained(root, local_files_only=True)
        registered = json.loads((root / "config.json").read_text(encoding="utf-8"))
        if registered["type"] != self.model_type or registered["input_features"] != manifest["input_features"]:
            raise ValueError("checkpoint does not match its registered input contract")
        config.device = device
        if self.model_type == "act":
            config.pretrained_backbone_weights = None
        overrides = {"device_processor": {"device": device}}
        if self.model_type == "smolvla":
            if config.adapt_to_pi_aloha or config.use_delta_joint_actions_aloha or (config.rtc_config and config.rtc_config.enabled):
                raise ValueError("expected synchronous absolute SO-101 position actions")
            # This exact execution setting is recorded in the evaluated deployment contract.
            config.n_action_steps = manifest["n_action_steps"]
            config.use_amp = manifest["execution"]["use_amp"]
            if config.n_action_steps != 1:
                raise ValueError("handover requires the evaluated one-step execution setting")
            # Both upstream constructors open the VLM independently of local_files_only.
            # Use the frozen copies that were fingerprinted with this evaluated bundle.
            config.vlm_model_name = str(root / "vlm-assets")
            overrides["tokenizer_processor"] = {"tokenizer_name": config.vlm_model_name}
        self.policy = get_policy_class(self.model_type).from_pretrained(
            str(root), config=config, local_files_only=True, strict=True)
        self.policy.eval()
        self.pre, self.post = make_pre_post_processors(
            self.policy.config, pretrained_path=str(root),
            preprocessor_overrides=overrides)
        self.device = torch.device(device)
        self.manifest = manifest

    def reset(self):
        self.policy.reset()
        self.pre.reset()
        self.post.reset()

    def _frame(self, raw):
        import numpy as np
        frame = {"observation.state": np.asarray([raw[key] for key in self.manifest["state_names"]], dtype=np.float32)}
        for key in self.manifest["image_names"]:
            frame[f"observation.images.{key}"] = raw[key]
        return frame

    def action(self, raw: dict):
        import torch
        from lerobot.policies.utils import prepare_observation_for_inference
        frame = self._frame(raw)
        with torch.inference_mode():
            inputs = prepare_observation_for_inference(frame, self.device)
            action = self.post(self.policy.select_action(self.pre(inputs))).squeeze(0).cpu()
        values = action.tolist()
        if len(values) != len(self.manifest["action_names"]):
            raise ValueError("policy returned a different action shape")
        return dict(zip(self.manifest["action_names"], values))

    def predict_chunk(self, raw: dict) -> list[dict]:
        n_steps = max(1, int(getattr(getattr(self.policy, "config", None), "n_action_steps", 1) or 1))
        if n_steps <= 1 or not hasattr(self.policy, "predict_action_chunk"):
            return [self.action(raw)]
        import torch
        from lerobot.policies.utils import prepare_observation_for_inference
        frame = self._frame(raw)
        with torch.inference_mode():
            inputs = prepare_observation_for_inference(frame, self.device)
            chunk_tensor = self.policy.predict_action_chunk(self.pre(inputs))
            if getattr(chunk_tensor, "ndim", 0) == 2:
                chunk_tensor = chunk_tensor.unsqueeze(0)
            chunk_tensor = chunk_tensor[:, :n_steps, :]
            chunk = []
            for idx in range(chunk_tensor.shape[1]):
                values = self.post(chunk_tensor[:, idx, :]).squeeze(0).cpu().tolist()
                if len(values) != len(self.manifest["action_names"]):
                    raise ValueError("policy returned a different action shape")
                chunk.append(dict(zip(self.manifest["action_names"], values)))
        return chunk or [self.action(raw)]

    def close(self):
        self.reset()
        self.policy = self.pre = self.post = None


class ACTRunner(NativeRunner):
    """Existing language-free ACT backend."""


class SmolVLARunner(NativeRunner):
    """One immutable language instruction per supervised execution."""
    model_type = "smolvla"

    def __init__(self, manifest, device):
        super().__init__(manifest, device)
        from lerobot.rollout.inference.sync import SyncInferenceEngine
        names = manifest["action_names"]
        self.engines = {task: SyncInferenceEngine(
            self.policy, self.pre, self.post, {"action": {"names": names}}, names,
            task, device, manifest["execution"]["robot_type"]) for task in manifest["task_instructions"]}

    def action(self, raw: dict, *, task):
        if task not in self.engines:
            raise ValueError("select a registered task instruction")
        values = self.engines[task].get_action(self._frame(raw)).tolist()
        return dict(zip(self.manifest["action_names"], values, strict=True))

    def predict_chunk(self, raw: dict, *, task) -> list[dict]:
        return [self.action(raw, task=task)]

    def close(self):
        self.engines.clear()
        super().close()
