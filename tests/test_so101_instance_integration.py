"""Real CPU simulation through the host; no provider or physical-device calls."""
import pytest

from nerv.platform.hub import Nerv
from nerv.platform.session import SessionStore


def test_tabletop_instances_reset_rebuild_and_reject_stale_control(tmp_path):
    hub = Nerv(store=SessionStore(str(tmp_path / "sessions")))
    from types import SimpleNamespace
    hub._brains["mock"] = SimpleNamespace(model="offline-fixture")
    cases = [
        ("tabletop-workbench", {"preset": "pick-place", "snack": "snack_rigid"}),
        ("tabletop-workbench", {"preset": "pick-place", "snack": "soft_snack"}),
        ("tabletop-workbench", {"preset": "pick-place", "snack": "cloth"}),
        ("tabletop-workbench", {"preset": "sort-snacks", "chips": "cloth", "table_size": "standard"}),
        ("tabletop-workbench", {"preset": "hanoi-five"}),
        ("tabletop-workbench", {"preset": "empty"}),
    ]
    previous = None
    epochs = set()
    try:
        for world, values in cases:
            session = hub.new_session("operator", "arm-lerobot-so101", world, tools=[], world_configuration=values, operator_workspace=True)
            sid = session["id"]
            assert session["epoch"] not in epochs
            epochs.add(session["epoch"])
            if previous:
                assert not hub.arm(previous, True)["ok"]
                with pytest.raises(ValueError):
                    hub.world_controls.invoke(previous, "reset", {})
            descriptor = hub.world_controls.capabilities(sid)
            assert all(descriptor["state"]["configuration"][key] == value for key, value in values.items())
            cmd_names = {c["name"] for c in descriptor["commands"]}
            if values.get("preset") == "empty":
                assert "move_prop" not in cmd_names and "randomize_props" not in cmd_names
            elif values.get("preset") == "hanoi-five":
                assert "move_prop" in cmd_names and "randomize_props" not in cmd_names
            else:
                assert {"move_prop", "randomize_props"} <= cmd_names
            expected_rev = descriptor["revision"]
            if values.get("preset") == "sort-snacks":
                moved = hub.world_controls.invoke(
                    sid, "move_prop", {"prop": "drink", "dx_cm": 2.0, "dy_cm": -1.5, "yaw_deg": 30.0},
                    instance_id=session["epoch"], revision=expected_rev,
                )
                assert moved["ok"] is True
                expected_rev = moved["revision"]
                rand_res = hub.world_controls.invoke(
                    sid, "randomize_props", {"radius_cm": 3.0, "seed": 7},
                    instance_id=session["epoch"], revision=expected_rev,
                )
                assert rand_res["ok"] is True and len(rand_res["props"]) == 3
                expected_rev = rand_res["revision"]
            observation = hub.perceive(sid)
            assert len(observation.images) == 2 and all(image["png"] for image in observation.images)
            assert all(
                image["data"].startswith(b"\xff\xd8\xff") and image["mime"] == "image/jpeg"
                for image in observation.images
            )
            assert hub.arm(sid, True)["armed"]
            for name, args in [("read_joints", {}), ("nudge", {"joint": "shoulder_pan", "delta_deg": 2}),
                               ("set_gripper", {"percent": 60})]:
                results = [event for event in hub.teleop_stream(sid, name, args) if event["type"] == "tool_result"]
                assert results and results[-1]["ok"], results
            assert hub.reset_world(sid)["ok"]
            refreshed = hub.world_controls.capabilities(sid)
            assert refreshed["instance_id"] == descriptor["instance_id"]
            assert refreshed["revision"] == expected_rev + 1
            assert refreshed["state"] == descriptor["state"]
            with pytest.raises(ValueError, match="revision"):
                hub.world_controls.invoke(sid, "reset", {}, instance_id=session["epoch"], revision=0)
            handle = hub.launcher.nodes["body:arm-lerobot-so101"]
            assert hub.stop_simulation(handle.name, world, handle.meta["epoch"], sid)["ok"]
            assert hub._bound_runtime is None
            assert hub.store.get(sid).status == "frozen"
            previous = sid
    finally:
        hub.shutdown()
