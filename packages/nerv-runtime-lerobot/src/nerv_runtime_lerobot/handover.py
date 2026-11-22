"""Read the course packager's portable SmolVLA handover evaluation contract."""
from collections import Counter, defaultdict
import hashlib
import json
import math
import re

from .standard import validate_cameras


def read_contract(root, manifest, model_hashes):
    def document(name):
        path = (root / name).resolve(strict=True)
        if not path.is_relative_to(root):
            raise ValueError("handover evidence escapes checkpoint directory")
        data = path.read_bytes()
        return json.loads(data), hashlib.sha256(data).hexdigest()

    contract, digest = document("handover-contract.json")
    fingerprints = {"handover-contract.json": digest}

    def require(value, message):
        if not value:
            raise ValueError(f"invalid evaluated handover contract: {message}")

    require(contract.get("schema_version") == 1 and contract.get("protocol") in ("handover-v2", "handover-v3")
            and contract.get("evaluation_protocol") == "handover66"
            and contract.get("policy_type") == "smolvla" and contract.get("n_action_steps") == 1,
            "task, policy or execution mode")
    require(contract.get("checkpoint_sha256") == model_hashes["model.safetensors"]
            and contract.get("task_catalog_sha256") == model_hashes["task-instructions.json"]
            and contract.get("checkpoint_files") == {k: v for k, v in model_hashes.items()
                                                    if k != "task-instructions.json"}, "artifact fingerprints")

    records = {}
    for kind in ("training", "evaluation", "observation", "execution"):
        name = f"evidence/{kind}.json"
        records[kind], fingerprints[name] = document(name)
    require(contract.get("evidence_files") == {k: v for k, v in fingerprints.items()
                                               if k.startswith("evidence/")}, "evidence fingerprints")

    def matches(kind, keys):
        for key in keys:
            value = contract.get(key)
            require(value is not None and records[kind].get(key) == value, f"{kind}.{key}")
            if key.endswith("_sha256"):
                require(re.fullmatch("[a-f0-9]{64}", str(value)), key)

    matches("training", ("checkpoint_sha256", "train_manifest_sha256", "train_info_sha256", "episode_map_sha256"))
    matches("evaluation", ("checkpoint_sha256", "trials_sha256", "evaluation_plan_sha256", "trial_counts"))
    matches("observation", ("state_names", "action_names", "position_units", "camera_convention"))
    matches("execution", ("checkpoint_sha256", "execution_config_sha256", "policy_type", "n_action_steps"))
    for key in ("state_names", "action_names", "position_units"):
        require(contract[key] == manifest[key], key)
    cameras = contract["camera_convention"]
    # The portable convention omits local device paths. Roles remain distinct.
    validate_cameras({name: {**camera, "index_or_path": name} for name, camera in cameras.items()})
    execution = records["execution"]
    require(execution.get("strategy") == "base" and execution.get("inference") == "sync"
            and execution.get("return_to_initial_position") is False, "execution semantics")
    require(execution.get("robot_type") == "so_follower" and type(execution.get("use_amp")) is bool
            and execution.get("policy_device") in ("cpu", "cuda", "mps"), "native inference environment")
    for key in ("duration_s", "control_rate_hz"):
        require(type(execution.get(key)) in (int, float) and math.isfinite(execution[key])
                and execution[key] > 0, key)
    training = records["training"]
    if contract["protocol"] == "handover-v3":
        require(all(type(training.get(k)) is int and training[k] >= 3
                    for k in ("training_episodes", "development_episodes")),
                "reviewed membership for three snacks in both partitions")
    require(training.get("protocol") == contract["protocol"]
            and all(type(training.get(k)) is int and training[k] > 0 for k in ("training_updates", "checkpoint_step"))
            and training["checkpoint_step"] <= training["training_updates"], "training receipt")
    require(records["evaluation"].get("protocol") == "handover66", "evaluation protocol")
    trials = records["evaluation"]["trials"]
    counts = contract["trial_counts"]
    require(counts["planned"] == counts["started"] == len(trials) == 66
            and len({row["trial_id"] for row in trials}) == len(trials), "trial membership")
    expected = {"static": 4, "delayed": 2, "move_lateral": 3, "move_depth": 3, "no_hand": 2,
                "withdraw_before_grasp": 2, "withdraw_after_lift": 2,
                "withdraw_during_transport": 2, "withdraw_near_palm": 2}
    snacks = {r["id"] for r in json.loads((root / "task-instructions.json").read_text())}
    require(len(snacks) == 3 and Counter((r["snack"], r["condition"]) for r in trials)
            == {(snack, condition): n for snack in snacks for condition, n in expected.items()}, "condition matrix")
    spans = defaultdict(list)
    successes = Counter()
    for row in trials:
        video, start, end = row["video_sha256"], row["start_s"], row["end_s"]
        require(row["execution_source"] == "real_so101" and all(re.fullmatch("[a-f0-9]{64}", row[key])
                for key in ("run_receipt_sha256", "execution_config_sha256")), "execution evidence")
        require(row["started"] == "yes" and row["full_success"] in ("yes", "no", "unknown")
                and re.fullmatch("[a-f0-9]{64}", video) and math.isfinite(end) and 0 <= start < end
                and all(start >= stop or end <= begin for begin, stop in spans[video]), "video interval")
        spans[video].append((start, end))
        successes[row["condition"]] += row["full_success"] == "yes"
    require(counts["full_success"] == sum(successes.values()) and counts["by_condition"] ==
            {k: {"started": n * len(snacks), "full_success": successes[k]} for k, n in expected.items()},
            "reported results")
    return {**manifest, "n_action_steps": 1, "camera_convention": cameras, "execution": execution,
            "evaluation_plan_sha256": contract["evaluation_plan_sha256"], "sha256": {**model_hashes, **fingerprints}}
