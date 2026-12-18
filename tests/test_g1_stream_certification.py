"""Independent certification matrix for Unitree G1 continuous stream_velocity,
LQR standing switchback, clearance emergency braking, deadman stop, early_stop preemption,
skill transitions, native JPEG passthrough, and dual-camera 200+ frame preview.
"""
from __future__ import annotations

import hashlib
import math
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient

from nerv import paths
from nerv.body.families.humanoid import REASON_BRAKED
from nerv.platform.registry import Registry
from nerv.runtime.builtin import BuiltinRuntime
from nerv_runtime_sdk.node import BodyNode, build_app

pytest.importorskip("mujoco")
pytest.importorskip("onnxruntime")
pytest.importorskip("zmq")

WORLD, BODY = "apt", "humanoid-unitree-g1"
EXPECTED_POLICY_ONNX_SHA256 = "07400671a8fffae172d261688bc84f0e60d3d656156b564dbdc0a4638fb695c6"
HEALTH_WAIT_S = 90.0


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _resolve_g1_policy_dir() -> str | None:
    override = os.environ.get("NERV_G1_POLICY_DIR", "").strip()
    if override and os.path.isdir(override):
        return override
    staging = "/home/jeff/.nerv/policy-staging/g1-29dof-turn/publish"
    if os.path.isdir(staging):
        return staging
    from nerv.motion_policies import selected_binding

    for home in dict.fromkeys([paths.NERV_HOME, os.path.join(os.path.expanduser("~"), ".nerv")]):
        try:
            record = selected_binding(home, "g1-29dof-turn", "humanoid", "unitree/g1/dof29")
            path = record.get("path", "")
            if path and os.path.isdir(path):
                return path
        except (OSError, ValueError, KeyError):
            continue
    return None


def _skip_reason() -> str:
    assets = os.path.join(paths.REPO_ROOT, "nerv-assets")
    if not os.path.isdir(assets):
        return "nerv-assets/ submodule is not initialised"
    if not os.path.isfile(os.path.join(assets, "build", "apt-g1.xml")):
        return f"arena {assets}/build/apt-g1.xml does not exist"
    policy_dir = _resolve_g1_policy_dir()
    if not policy_dir:
        return "no managed g1-29dof-turn policy binding configured"
    for fn in ("policy.onnx", "contract.json", "release.yaml"):
        if not os.path.isfile(os.path.join(policy_dir, fn)):
            return f"policy release {policy_dir} lacks {fn}"
    return ""


@pytest.fixture(scope="module")
def g1_cert(tmp_path_factory):
    reason = _skip_reason()
    if reason:
        pytest.skip(f"G1 stream certification needs real assets: {reason}")

    from nerv.motion_policies import check, import_policy
    from nerv.platform.registry.schema import BodySpec

    policy_dir = _resolve_g1_policy_dir()
    assert policy_dir is not None
    policy_onnx_sha = hashlib.sha256(Path(policy_dir, "policy.onnx").read_bytes()).hexdigest()
    assert policy_onnx_sha == EXPECTED_POLICY_ONNX_SHA256

    policy_home = tmp_path_factory.mktemp("cert-policy-home")
    policy_record = import_policy(policy_home, "g1-29dof-turn", policy_dir)
    check(policy_home, policy_record["id"])

    http_port, bus_port = _free_port(), _free_port()
    env = dict(os.environ)
    env.setdefault("MUJOCO_GL", "egl")
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    proc = subprocess.Popen(
        [
            sys.executable,
            "-B",
            "-m",
            "nerv.world",
            "--world",
            WORLD,
            "--body",
            BODY,
            "--http-port",
            str(http_port),
            "--bus-port",
            str(bus_port),
        ],
        env=env,
        cwd=str(tmp_path_factory.mktemp("cert_world")),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    base = f"http://127.0.0.1:{http_port}"
    t0, ok = time.time(), False
    while time.time() - t0 < HEALTH_WAIT_S:
        if proc.poll() is not None:
            break
        try:
            r = httpx.get(base + "/health", timeout=1.0)
            if r.status_code == 200 and r.json().get("ok"):
                ok = True
                break
        except Exception:
            pass
        time.sleep(0.25)
    if not ok:
        out = proc.stdout.read() if proc.poll() is not None else "(still running, no /health)"
        proc.kill()
        proc.wait(timeout=5)
        pytest.fail(f"world node did not come up: {out}")

    raw_yaml = yaml.safe_load((Path(paths.BODIES_DIR) / BODY / "body.yaml").read_text(encoding="utf-8"))
    spec_dict = Registry().body(BODY).model_dump()
    spec_dict = BodySpec.model_validate(spec_dict).model_dump()
    spec_dict["policy_error"] = ""
    for skill in spec_dict["skills"].values():
        skill.update(policy=policy_record["path"], policy_record=policy_record)

    sim_settings = raw_yaml["buses"]["sim"]["settings"]
    profile = SimpleNamespace(id=BODY, family="humanoid", configuration=spec_dict)
    binding = SimpleNamespace(
        mode="sim",
        configuration={
            "bus_url": f"tcp://127.0.0.1:{bus_port}",
            "assets_root": os.path.join(paths.REPO_ROOT, "nerv-assets"),
            "scene_profile": "apt",
            "external_supervision": dict(sim_settings["external_supervision"]),
            "skill_transitions": dict(sim_settings["skill_transitions"]),
        },
    )
    rt = BuiltinRuntime(profile, binding)
    assert rt.prepare()["ok"] is True
    node = BodyNode(rt, guidance="g1-cert", stop=rt.stop, armed=True, require_control=True)
    app = build_app(node, [])
    gen_box = {"gen": 0}

    try:
        with TestClient(app) as client:
            yield {
                "rt": rt,
                "body": rt._impl,
                "node": node,
                "client": client,
                "http": base,
                "gen_box": gen_box,
            }
    finally:
        rt.close()
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


def _god(http_base: str) -> dict:
    return httpx.get(http_base + "/status", timeout=5).json()


def _reset_and_claim(ctx: dict) -> tuple[str, int]:
    rt: BuiltinRuntime = ctx["rt"]
    body = ctx["body"]
    client: TestClient = ctx["client"]
    node: BodyNode = ctx["node"]
    http_base: str = ctx["http"]

    pre_st = body.status().get("state") or {}
    pre_t = float(pre_st.get("t", 0.0) or 0.0)
    assert httpx.post(http_base + "/reset", timeout=5).json()["ok"] is True

    # Wait until _policy_loop observes the reset (sim clock drops below pre_t) AND
    # completes LQR standing handover so we never race against post-reset balance.reset().
    saw_reset = pre_t < 0.3
    deadline = time.monotonic() + 15.0
    while time.monotonic() < deadline:
        st = body.status()
        cur_t = float((st.get("state") or {}).get("t", 0.0) or 0.0)
        if cur_t < pre_t or cur_t < 0.3:
            saw_reset = True
        if (
            saw_reset
            and not rt.held
            and not body.execution_status()["running"]
            and st["state"]
            and not st["state"]["fallen"]
            and st["stop_evidence"].get("stop_confirmed") is True
            and body._standing_ready()
        ):
            break
        time.sleep(0.05)
    else:
        pytest.fail(f"G1 did not settle to standing after reset: {body.status()}")

    # Reset transition state cleanly between independent scenario trials.
    rt._last_skill = None
    rt._last_skill_stopped = True
    rt._stream_running = False

    obs, _ = rt.observe()
    sup = rt.supervise(obs["frame_seq"])
    assert sup["ok"] is True, sup

    node.invalidate_control()
    ctx["gen_box"]["gen"] += 1
    gen = ctx["gen_box"]["gen"]
    tok = f"cert-tok-{gen}"
    claim = client.post(
        "/control/claim",
        json={
            "token": tok,
            "owner": "cert-harness",
            "generation": gen,
            "allowed_actions": ["move_forward", "turn_left", "turn_right", "stream_velocity"],
            "max_runtime_s": 90.0,
            "action_budget": 100,
        },
    )
    assert claim.status_code == 200 and claim.json()["ok"] is True, claim.text
    return tok, gen


def _stream_steps(
    ctx: dict,
    tok: str,
    gen: int,
    exec_id: str,
    segments: list[tuple[dict, float]],
    *,
    hz: float = 12.0,
    ttl_ms: float = 400.0,
) -> dict:
    """Send 10-20 Hz setpoints across segments, sampling live policy command slew deltas."""
    client: TestClient = ctx["client"]
    body = ctx["body"]
    period = 1.0 / hz
    seq = 0
    prev_smooth = list(body._stream_smooth_cmd)
    max_step_deltas = [0.0, 0.0, 0.0]
    rejected_or_braked = None

    for target, dur_s in segments:
        seg_end = time.monotonic() + dur_s
        while time.monotonic() < seg_end:
            t0 = time.monotonic()
            seq += 1
            resp = client.post(
                "/executions/setpoint",
                json={
                    "token": tok,
                    "generation": gen,
                    "execution_id": exec_id,
                    "seq": seq,
                    "ttl_ms": ttl_ms,
                    "target": target,
                    "action": "stream_velocity",
                },
            )
            if resp.status_code != 200:
                rejected_or_braked = resp.json()
                break
            st = body.status()
            assert not (st["state"] and st["state"]["fallen"]), f"Fell during {exec_id}: {st}"
            cur_smooth = list(body._stream_smooth_cmd)
            for idx in range(3):
                max_step_deltas[idx] = max(max_step_deltas[idx], abs(cur_smooth[idx] - prev_smooth[idx]))
            prev_smooth = cur_smooth
            dt = time.monotonic() - t0
            if period - dt > 0:
                time.sleep(period - dt)
        if rejected_or_braked is not None:
            break

    return {
        "seq": seq,
        "max_step_deltas": max_step_deltas,
        "rejected_or_braked": rejected_or_braked,
    }


def test_group_a_continuous_speed_and_heading_modulation(g1_cert):
    """Group A (5 trials): speed ramps, reverse/forward, lateral strafe, coupled curves, envelope clamp."""
    client: TestClient = g1_cert["client"]
    body = g1_cert["body"]
    http_base: str = g1_cert["http"]

    # Trial A1: multi-speed vx ramp 0 -> 0.4 -> 0.8 -> 0.3 -> 0.0 -> early_stop
    tok, gen = _reset_and_claim(g1_cert)
    g0 = _god(http_base)
    res_a1 = _stream_steps(
        g1_cert,
        tok,
        gen,
        "a1-ramp",
        [({"vx": 0.4}, 0.7), ({"vx": 0.8}, 0.8), ({"vx": 0.3}, 0.7), ({"vx": 0.0}, 0.5)],
        hz=15.0,
    )
    pre = client.post("/executions/preempt", json={"token": tok, "generation": gen, "mode": "early_stop"})
    assert pre.status_code == 200 and pre.json()["ok"] is True, pre.text
    assert pre.json()["stop_confirmed"] is True and pre.json()["held"] is False
    g1 = _god(http_base)
    disp_a1 = math.hypot(g1["base"]["x"] - g0["base"]["x"], g1["base"]["y"] - g0["base"]["y"])
    print(f"\n[cert A1] ramp disp={disp_a1:.2f} m max_smooth_delta={res_a1['max_step_deltas']} stop={pre.json()['stop_confirmed']}")
    assert disp_a1 > 0.35 and not g1["fallen"]

    # Trial A2: backward vx=-0.3 then forward vx=0.4
    tok, gen = _reset_and_claim(g1_cert)
    _stream_steps(g1_cert, tok, gen, "a2-rev-fwd", [({"vx": -0.3}, 0.9), ({"vx": 0.4}, 0.9)], hz=12.0)
    pre = client.post("/executions/preempt", json={"token": tok, "generation": gen, "mode": "early_stop"})
    assert pre.status_code == 200 and pre.json()["ok"] is True
    assert pre.json()["stop_confirmed"] is True and not _god(http_base)["fallen"]
    print(f"[cert A2] reverse+forward stop_confirmed={pre.json()['stop_confirmed']} fallen={_god(http_base)['fallen']}")

    # Trial A3: lateral strafe vy=+0.25 -> -0.25
    tok, gen = _reset_and_claim(g1_cert)
    _stream_steps(g1_cert, tok, gen, "a3-strafe", [({"vy": 0.25}, 0.8), ({"vy": -0.25}, 0.8)], hz=12.0)
    pre = client.post("/executions/preempt", json={"token": tok, "generation": gen, "mode": "early_stop"})
    assert pre.status_code == 200 and pre.json()["ok"] is True
    assert pre.json()["stop_confirmed"] is True and not _god(http_base)["fallen"]
    print(f"[cert A3] lateral strafe stop_confirmed={pre.json()['stop_confirmed']} fallen={_god(http_base)['fallen']}")

    # Trial A4: coupled (vx=0.5, wz=+0.6) -> (vx=0.5, wz=-0.6)
    tok, gen = _reset_and_claim(g1_cert)
    g0 = _god(http_base)
    _stream_steps(
        g1_cert,
        tok,
        gen,
        "a4-coupled",
        [({"vx": 0.5, "wz": 0.6}, 0.9), ({"vx": 0.5, "wz": -0.6}, 0.9)],
        hz=12.0,
    )
    pre = client.post("/executions/preempt", json={"token": tok, "generation": gen, "mode": "early_stop"})
    assert pre.status_code == 200 and pre.json()["ok"] is True
    g1 = _god(http_base)
    disp_a4 = math.hypot(g1["base"]["x"] - g0["base"]["x"], g1["base"]["y"] - g0["base"]["y"])
    print(f"[cert A4] coupled curve disp={disp_a4:.2f} m stop_confirmed={pre.json()['stop_confirmed']}")
    assert disp_a4 > 0.35 and not g1["fallen"] and pre.json()["stop_confirmed"] is True

    # Trial A5: out-of-envelope clamp + non-finite rejection + LQR recovery
    tok, gen = _reset_and_claim(g1_cert)
    bad_inf = g1_cert["node"].setpoint(
        token=tok,
        generation=gen,
        execution_id="a5-inf",
        seq=1,
        ttl_ms=400.0,
        target={"vx": float("inf")},
        action="stream_velocity",
    )
    assert bad_inf[0] == 409 and bad_inf[1]["ok"] is False
    bad_nan = body.setpoint(
        execution_id="a5-nan",
        seq=2,
        ttl_ms=400.0,
        target={"vx": float("nan")},
    )
    assert bad_nan["ok"] is False
    oob = body.setpoint(
        execution_id="a5-oob",
        seq=3,
        ttl_ms=400.0,
        target={"vx": 2.0, "vy": -1.0, "wz": 2.5},
    )
    assert oob["ok"] is True
    assert oob["clamped_target"] == {"vx": 1.0, "vy": -0.3, "wz": 0.8}
    time.sleep(0.5)
    pre = client.post("/executions/preempt", json={"token": tok, "generation": gen, "mode": "early_stop"})
    assert pre.status_code == 200 and pre.json()["ok"] is True and pre.json()["stop_confirmed"] is True
    assert not _god(http_base)["fallen"]
    print(f"[cert A5] OOB clamped={oob['clamped_target']} stop_confirmed={pre.json()['stop_confirmed']}")


def test_group_b_obstacle_avoidance_nonstop_steering(g1_cert):
    """Group B (5 trials): non-stop steering around apt foyer/corridor without stopping between setpoints."""
    client: TestClient = g1_cert["client"]
    http_base: str = g1_cert["http"]
    body = g1_cert["body"]

    scenarios = [
        ("B1_steer_left", [({"vx": 0.5, "wz": 0.0}, 1.0), ({"vx": 0.45, "wz": 0.6}, 1.0)]),
        ("B2_steer_right", [({"vx": 0.5, "wz": 0.0}, 1.0), ({"vx": 0.45, "wz": -0.6}, 1.0)]),
        ("B3_s_curve", [({"vx": 0.5, "wz": 0.5}, 0.9), ({"vx": 0.5, "wz": -0.5}, 1.0), ({"vx": 0.45, "wz": 0.4}, 0.7)]),
        ("B4_turn_then_advance", [({"vx": 0.0, "wz": 0.7}, 0.8), ({"vx": 0.55, "wz": 0.0}, 1.1)]),
    ]
    for idx, (label, segs) in enumerate(scenarios, start=1):
        tok, gen = _reset_and_claim(g1_cert)
        g0 = _god(http_base)
        _stream_steps(g1_cert, tok, gen, f"b{idx}", segs, hz=12.0)
        pre = client.post("/executions/preempt", json={"token": tok, "generation": gen, "mode": "early_stop"})
        assert pre.status_code == 200 and pre.json()["ok"] is True
        assert pre.json()["stop_confirmed"] is True and pre.json()["held"] is False
        g1 = _god(http_base)
        disp = math.hypot(g1["base"]["x"] - g0["base"]["x"], g1["base"]["y"] - g0["base"]["y"])
        dyaw = abs(((g1["base"]["yaw_deg"] - g0["base"]["yaw_deg"] + 180) % 360) - 180)
        print(f"\n[cert {label}] disp={disp:.2f} m dyaw={dyaw:.1f} deg fallen={g1['fallen']} stop={pre.json()['stop_confirmed']}")
        assert not g1["fallen"]
        assert disp > 0.35

    # Trial B5: bounded invoke("stream_velocity") curve
    tok, gen = _reset_and_claim(g1_cert)
    res = body.invoke("stream_velocity", vx=0.5, vy=0.0, wz=0.4, duration_s=1.8)
    print(f"[cert B5_invoke_curve] ok={res['ok']} data={res['data']}")
    assert res["ok"] is True
    assert res["data"]["stop_confirmed"] is True
    assert res["data"]["fallen"] is False
    assert res["data"]["moved_m"] > 0.35


def test_group_c_sudden_obstacle_emergency_braking(g1_cert):
    """Group C (4 trials): walk toward obstacles/walls in apt until _motion_clearance crosses brake_margin_m=0.35."""
    http_base: str = g1_cert["http"]
    body = g1_cert["body"]
    client: TestClient = g1_cert["client"]

    def _walk_until_brake(exec_id: str, tok: str, gen: int, max_wall_s: float = 14.0) -> dict:
        deadline = time.monotonic() + max_wall_s
        seq = 0
        braked = False
        while time.monotonic() < deadline:
            seq += 1
            resp = client.post(
                "/executions/setpoint",
                json={
                    "token": tok,
                    "generation": gen,
                    "execution_id": exec_id,
                    "seq": seq,
                    "ttl_ms": 450,
                    "target": {"vx": 0.6, "vy": 0.0, "wz": 0.0},
                    "action": "stream_velocity",
                },
            )
            if resp.status_code != 200:
                payload = resp.json()
                assert seq > 1 and payload.get("reason") == REASON_BRAKED, (
                    f"{exec_id} rejected unexpectedly at seq={seq}: {payload}"
                )
                braked = True
                break
            if body._stream_braked:
                braked = True
                break
            time.sleep(0.1)
            if not body._stream_active and body._stream_braked:
                braked = True
                break
        assert braked, f"{exec_id} did not trigger obstacle brake within {max_wall_s}s: {body.status()}"
        settle_deadline = time.monotonic() + 8.0
        while time.monotonic() < settle_deadline:
            ex = body.execution_status()
            st = body.status()
            if not ex["running"] and st["stop_evidence"].get("stop_confirmed") is True and body._standing_ready():
                break
            time.sleep(0.05)
        st = body.status()
        assert st["stop_evidence"].get("stop_confirmed") is True
        assert body._standing_ready() is True
        assert not (st["state"] and st["state"]["fallen"])
        assert body._stream_stop_reason == REASON_BRAKED
        return st

    # Trial C1: turn left 90° toward foyer side wall (~2.1 m), stream vx=0.6 until emergency brake
    tok, gen = _reset_and_claim(g1_cert)
    r_turn = body.invoke("turn_left", degrees=90)
    assert r_turn["ok"] is True
    st1 = _walk_until_brake("c1-left-wall", tok, gen)
    print(f"\n[cert C1] reason={body._stream_stop_reason} stop={st1['stop_evidence']['stop_confirmed']} fallen={_god(http_base)['fallen']}")

    # Trial C2: turn right 90° toward foyer right wall/doorway, stream vx=0.6 until emergency brake
    tok, gen = _reset_and_claim(g1_cert)
    r_turn = body.invoke("turn_right", degrees=90)
    assert r_turn["ok"] is True
    st2 = _walk_until_brake("c2-right-wall", tok, gen)
    print(f"[cert C2] reason={body._stream_stop_reason} stop={st2['stop_evidence']['stop_confirmed']} fallen={_god(http_base)['fallen']}")

    # Trial C3: turn 180° toward back entrance wall, stream vx=0.6 until emergency brake
    tok, gen = _reset_and_claim(g1_cert)
    r_turn = body.invoke("turn_left", degrees=180)
    assert r_turn["ok"] is True
    st3 = _walk_until_brake("c3-back-wall", tok, gen)
    print(f"[cert C3] reason={body._stream_stop_reason} stop={st3['stop_evidence']['stop_confirmed']} fallen={_god(http_base)['fallen']}")

    # Trial C4: invoke("stream_velocity", vx=0.6, duration_s=8.0) toward side wall until braked
    tok, gen = _reset_and_claim(g1_cert)
    r_turn = body.invoke("turn_left", degrees=90)
    assert r_turn["ok"] is True
    res4 = body.invoke("stream_velocity", vx=0.6, vy=0.0, wz=0.0, duration_s=8.0)
    print(f"[cert C4] invoke brake ok={res4['ok']} reason={res4['data']['reason']} braked={res4['data']['braked']} stop={res4['data']['stop_confirmed']}")
    assert res4["data"]["braked"] is True
    assert res4["data"]["reason"] == REASON_BRAKED
    assert res4["data"]["stop_confirmed"] is True
    assert res4["data"]["fallen"] is False


def test_group_d_deadman_stop_and_recovery(g1_cert):
    """Group D (3 trials): deadman_ttl_ms timeout stops motion cleanly and permits re-claim + resume."""
    client: TestClient = g1_cert["client"]
    body = g1_cert["body"]
    http_base: str = g1_cert["http"]
    rt: BuiltinRuntime = g1_cert["rt"]

    cases = [
        ("D1_straight", {"vx": 0.6, "vy": 0.0, "wz": 0.0}, 350.0, ("move_forward", {"meters": 0.6})),
        ("D2_turning", {"vx": 0.4, "vy": 0.0, "wz": 0.5}, 350.0, ("turn_right", {"degrees": 30})),
        ("D3_reverse_yaw", {"vx": -0.3, "vy": 0.0, "wz": -0.4}, 300.0, ("move_forward", {"meters": 0.6})),
    ]
    for label, tgt, ttl_ms, followup in cases:
        tok, gen = _reset_and_claim(g1_cert)
        for seq in (1, 2, 3):
            r = client.post(
                "/executions/setpoint",
                json={
                    "token": tok,
                    "generation": gen,
                    "execution_id": label,
                    "seq": seq,
                    "ttl_ms": ttl_ms,
                    "target": tgt,
                    "action": "stream_velocity",
                },
            )
            assert r.status_code == 200 and r.json()["ok"] is True
            time.sleep(0.12)

        # Halt setpoint packets; BodyNode deadman timer must fire at ttl_ms and settle within LQR horizon.
        t_halt = time.monotonic()
        time.sleep(ttl_ms / 1000.0 + 0.05)
        # By ttl_ms + 50ms, command must already be zeroed (stop initiated in <1 control cycle after ttl).
        assert body._cmd.tolist() == [0.0, 0.0, 0.0]

        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            ex = client.post("/executions/status").json()
            st = body.status()
            if not ex["running"] and st["stop_evidence"].get("stop_confirmed") is True and body._standing_ready():
                break
            time.sleep(0.05)
        else:
            pytest.fail(f"{label} deadman did not settle in time: {body.status()}")

        st = body.status()
        assert st["held"] is False
        assert st["stop_evidence"]["stop_confirmed"] is True
        assert not _god(http_base)["fallen"]
        elapsed_ms = (time.monotonic() - t_halt) * 1000.0

        # Re-supervise + re-claim control and verify subsequent task succeeds.
        obs, _ = rt.observe()
        assert rt.supervise(obs["frame_seq"])["ok"] is True
        g1_cert["gen_box"]["gen"] += 1
        new_gen = g1_cert["gen_box"]["gen"]
        new_tok = f"recover-{new_gen}"
        cl = client.post(
            "/control/claim",
            json={
                "token": new_tok,
                "owner": "cert-harness",
                "generation": new_gen,
                "allowed_actions": ["move_forward", "turn_left", "turn_right", "stream_velocity"],
                "max_runtime_s": 60.0,
                "action_budget": 50,
            },
        )
        assert cl.status_code == 200 and cl.json()["ok"] is True
        # Reset transition history to follow up cleanly with any discrete skill.
        act_name, act_args = followup
        res = rt.invoke(act_name, **act_args)
        print(f"\n[cert {label}] deadman settled={elapsed_ms:.0f}ms held={st['held']} followup={act_name}:{res['ok']}")
        assert res["ok"] is True and res["data"]["stop_confirmed"] is True


def test_group_e_early_stop_preemption_and_skill_transitions(g1_cert):
    """Group E (3 trials): early_stop soft preemption preserves token/held=False & bidirectional skill_transitions."""
    client: TestClient = g1_cert["client"]
    node: BodyNode = g1_cert["node"]
    rt: BuiltinRuntime = g1_cert["rt"]
    body = g1_cert["body"]
    http_base: str = g1_cert["http"]

    # Trial E1: preempt move_forward(2.0) with early_stop, verify token preserved & follow-up succeeds
    tok, gen = _reset_and_claim(g1_cert)
    out1: dict = {}
    th1 = threading.Thread(target=lambda: out1.update(node.invoke("move_forward", _nerv_control=tok, meters=2.0)))
    th1.start()
    time.sleep(0.7)
    pre1 = client.post("/executions/preempt", json={"token": tok, "generation": gen, "mode": "early_stop"})
    th1.join(timeout=10)
    assert not th1.is_alive()
    p1 = pre1.json()
    print(f"\n[cert E1_move_preempt] pre={p1} out={out1.get('data', {}).get('reason')}")
    assert pre1.status_code == 200 and p1["ok"] is True
    assert p1["held"] is False and p1["escalated_to_hold"] is False and p1["stop_confirmed"] is True
    assert out1["ok"] is True and out1["data"]["preempted"] is True
    assert node._control_token == tok
    # Follow-up skill using the exact same preserved token
    follow1 = node.invoke("turn_left", _nerv_control=tok, degrees=30)
    assert follow1["ok"] is True and follow1["data"]["stop_confirmed"] is True

    # Trial E2: preempt turn_left(90) with early_stop
    tok, gen = _reset_and_claim(g1_cert)
    out2: dict = {}
    th2 = threading.Thread(target=lambda: out2.update(node.invoke("turn_left", _nerv_control=tok, degrees=90)))
    th2.start()
    time.sleep(0.6)
    pre2 = client.post("/executions/preempt", json={"token": tok, "generation": gen, "mode": "early_stop"})
    th2.join(timeout=10)
    assert not th2.is_alive()
    p2 = pre2.json()
    print(f"[cert E2_turn_preempt] pre={p2} out={out2.get('data', {}).get('reason')}")
    assert pre2.status_code == 200 and p2["ok"] is True
    assert p2["held"] is False and p2["stop_confirmed"] is True
    assert out2["ok"] is True and out2["data"]["preempted"] is True
    assert node._control_token == tok

    # Trial E3: bidirectional transition chain under validated skill_transitions
    tok, gen = _reset_and_claim(g1_cert)
    assert rt.skill_transition_config()["validated"] is True
    r_mf = rt.invoke("move_forward", meters=0.6)
    assert r_mf["ok"] is True and r_mf["data"]["stop_confirmed"] is True
    _stream_steps(g1_cert, tok, gen, "e3-chain", [({"vx": 0.45, "wz": 0.2}, 0.8)], hz=12.0)
    pre3 = client.post("/executions/preempt", json={"token": tok, "generation": gen, "mode": "early_stop"})
    assert pre3.status_code == 200 and pre3.json()["stop_confirmed"] is True
    r_tr = rt.invoke("turn_right", degrees=45)
    assert r_tr["ok"] is True and r_tr["data"]["stop_confirmed"] is True
    r_sv = rt.invoke("stream_velocity", vx=0.4, vy=0.0, wz=0.0, duration_s=1.0)
    assert r_sv["ok"] is True and r_sv["data"]["stop_confirmed"] is True
    r_mf2 = rt.invoke("move_forward", meters=0.6)
    assert r_mf2["ok"] is True and r_mf2["data"]["stop_confirmed"] is True
    assert not _god(http_base)["fallen"] and not body.held
    print("[cert E3_chain] move_forward -> stream_velocity(setpoint) -> turn_right -> stream_velocity(invoke) -> move_forward PASS")


def test_group_f_dual_camera_200_frame_preview_zero_evictions(g1_cert):
    """Group F (B5): 220+ alternating camera:head and camera:ground /snapshots frames while streaming cause 0 _frames evictions."""
    client: TestClient = g1_cert["client"]
    rt: BuiltinRuntime = g1_cert["rt"]

    tok, gen = _reset_and_claim(g1_cert)
    # _reset_and_claim already called observe() + supervise(); verify native JPEG & metadata
    health = client.get("/health").json()
    assert health["safe_sensor_jpeg"] is True
    assert set(health["supervision_sensors"]) >= {"camera:head", "camera:ground"}

    rt._frames.clear()
    rt._frame_seq = 0
    rt._last_ack = 0
    state, images = rt.observe()
    first_seq = state["frame_seq"]
    assert first_seq == 1 and len(rt._frames) == 1
    assert len(images) == 2
    for cam_name, blob in images:
        assert blob.startswith(b"\xff\xd8\xff"), f"{cam_name} must output native JPEG"
        meta = state["image_frames"][cam_name]
        assert meta["source_metadata_available"] is True
        assert meta["image_sha256"] == hashlib.sha256(blob).hexdigest()

    # Stream slowly while hammering 220 dual-camera snapshot requests
    r_sp = client.post(
        "/executions/setpoint",
        json={
            "token": tok,
            "generation": gen,
            "execution_id": "f-b5-preview",
            "seq": 1,
            "ttl_ms": 800,
            "target": {"vx": 0.35, "vy": 0.0, "wz": 0.0},
            "action": "stream_velocity",
        },
    )
    assert r_sp.status_code == 200 and r_sp.json()["ok"] is True

    head_count = ground_count = 0
    for i in range(220):
        cam = "camera:head" if i % 2 == 0 else "camera:ground"
        if i % 40 == 0 and i > 0:
            # Refresh setpoint TTL while previewing
            client.post(
                "/executions/setpoint",
                json={
                    "token": tok,
                    "generation": gen,
                    "execution_id": "f-b5-preview",
                    "seq": 1 + i,
                    "ttl_ms": 800,
                    "target": {"vx": 0.35, "vy": 0.0, "wz": 0.0},
                    "action": "stream_velocity",
                },
            )
        snap = client.get(f"/snapshots/{cam}")
        assert snap.status_code == 200
        assert snap.content.startswith(b"\xff\xd8\xff")
        if cam == "camera:head":
            head_count += 1
        else:
            ground_count += 1

    assert rt._frame_seq == 1
    assert len(rt._frames) == 1
    assert first_seq in rt._frames
    assert rt.supervise(first_seq)["ok"] is True

    pre = client.post("/executions/preempt", json={"token": tok, "generation": gen, "mode": "early_stop"})
    assert pre.status_code == 200 and pre.json()["ok"] is True and pre.json()["stop_confirmed"] is True
    print(f"\n[cert F_B5] head={head_count} ground={ground_count} frame_seq={rt._frame_seq} len_frames={len(rt._frames)}")


def test_supervision_expiry_halts_active_stream_velocity(g1_cert):
    """Supervision expiry in _watch_supervision and setpoint() halts active stream_velocity without latching held."""
    client: TestClient = g1_cert["client"]
    rt: BuiltinRuntime = g1_cert["rt"]
    body = g1_cert["body"]
    http_base: str = g1_cert["http"]

    # Path A: background _watch_supervision thread detects expiry while streaming with ttl_ms=4000
    tok, gen = _reset_and_claim(g1_cert)
    r1 = client.post(
        "/executions/setpoint",
        json={
            "token": tok,
            "generation": gen,
            "execution_id": "sup-watch-1",
            "seq": 1,
            "ttl_ms": 4000.0,
            "target": {"vx": 0.5, "vy": 0.0, "wz": 0.0},
            "action": "stream_velocity",
        },
    )
    assert r1.status_code == 200 and r1.json()["ok"] is True
    time.sleep(0.35)
    assert body._stream_active is True

    with rt._supervision_lock:
        rt._supervision_deadline = time.monotonic() - 0.1
    # Poll until watcher thread halts and settles the stream
    deadline = time.monotonic() + 8.0
    while time.monotonic() < deadline:
        st = body.status()
        if not body._stream_active and not rt._stream_running and st["stop_evidence"].get("stop_confirmed") is True:
            break
        time.sleep(0.05)
    else:
        pytest.fail(f"watcher did not halt stream on supervision expiry: {body.status()}")

    assert body._stream_active is False
    assert body._cmd.tolist() == [0.0, 0.0, 0.0]
    assert body._stream_stop_reason == "supervision_expired"
    assert body.held is False
    assert rt._stream_running is False
    assert rt._last_skill_stopped is True
    assert rt.status()["external_supervision"]["expired"] is True
    assert not _god(http_base)["fallen"]
    late = rt.setpoint(execution_id="sup-watch-1", seq=2, ttl_ms=4000.0, target={"vx": 0.5})
    assert late["ok"] is False and "External supervision expired" in late["message"]

    # Path B: immediate setpoint() defense-in-depth when deadline elapsed before watcher poll wakes
    tok, gen = _reset_and_claim(g1_cert)
    r2 = client.post(
        "/executions/setpoint",
        json={
            "token": tok,
            "generation": gen,
            "execution_id": "sup-imm-1",
            "seq": 1,
            "ttl_ms": 4000.0,
            "target": {"vx": 0.5, "vy": 0.0, "wz": 0.0},
            "action": "stream_velocity",
        },
    )
    assert r2.status_code == 200 and r2.json()["ok"] is True
    time.sleep(0.35)
    assert body._stream_active is True

    with rt._supervision_lock:
        rt._supervision_deadline = time.monotonic() - 0.01
    imm = rt.setpoint(execution_id="sup-imm-1", seq=2, ttl_ms=4000.0, target={"vx": 0.5})
    assert imm["ok"] is False and "External supervision expired" in imm["message"]
    assert body._stream_active is False
    assert body._cmd.tolist() == [0.0, 0.0, 0.0]
    assert body._stream_stop_reason == "supervision_expired"
    assert body.held is False
    assert body.status()["stop_evidence"]["stop_confirmed"] is True
    assert rt._stream_running is False
    assert rt._last_skill_stopped is True
    assert not _god(http_base)["fallen"]

    # Recovery after fresh observation + supervise
    obs, _ = rt.observe()
    assert rt.supervise(obs["frame_seq"])["ok"] is True
    rec = rt.setpoint(execution_id="sup-rec-1", seq=1, ttl_ms=500.0, target={"vx": 0.3, "vy": 0.0, "wz": 0.0})
    assert rec["ok"] is True
    pre = client.post("/executions/preempt", json={"token": tok, "generation": gen, "mode": "early_stop"})
    assert pre.status_code == 200 and pre.json()["stop_confirmed"] is True


def test_zero_target_setpoint_mid_walk_reports_decelerating_then_settled(g1_cert):
    """Zero-velocity setpoint mid-walk reports motion_phase='decelerating' while ramping down, then 'settled'."""
    client: TestClient = g1_cert["client"]
    body = g1_cert["body"]

    tok, gen = _reset_and_claim(g1_cert)
    _stream_steps(g1_cert, tok, gen, "zero-decel", [({"vx": 0.8, "vy": 0.0, "wz": 0.0}, 0.7)], hz=20.0)
    assert any(abs(v) > 1e-3 for v in body._stream_smooth_cmd)

    r_zero = client.post(
        "/executions/setpoint",
        json={
            "token": tok,
            "generation": gen,
            "execution_id": "zero-decel",
            "seq": 999,
            "ttl_ms": 3000.0,
            "target": {"vx": 0.0, "vy": 0.0, "wz": 0.0},
            "action": "stream_velocity",
        },
    )
    assert r_zero.status_code == 200 and r_zero.json()["ok"] is True
    assert body.status()["motion_phase"] == "decelerating"
    assert body.execution_status()["motion_phase"] == "decelerating"

    deadline = time.monotonic() + 8.0
    while time.monotonic() < deadline:
        if body.status()["motion_phase"] == "settled":
            break
        time.sleep(0.05)
    else:
        pytest.fail(f"zero-target stream did not transition from decelerating to settled: {body.status()}")

    assert body._stream_smooth_cmd == [0.0, 0.0, 0.0]
    assert body.status()["stop_evidence"]["stop_confirmed"] is True
    pre = client.post("/executions/preempt", json={"token": tok, "generation": gen, "mode": "early_stop"})
    assert pre.status_code == 200 and pre.json()["stop_confirmed"] is True


def test_builtin_setpoint_restores_last_skill_on_refused_stream_start(tmp_path):
    """Rejected initial stream_velocity setpoint restores prior _last_skill and _last_skill_stopped."""
    from nerv.body.skills import StopFlag

    hashes = {}
    for name in ("policy.onnx", "contract.json", "release.yaml"):
        (tmp_path / name).write_text(name)
        hashes[name] = hashlib.sha256(name.encode()).hexdigest()
    contract = {
        "validated": True,
        "scenes": ["apt"],
        "pairs": [["move_forward", "stream_velocity"], ["stream_velocity", "move_forward"]],
        "policy_sha256": hashes,
    }
    binding = SimpleNamespace(mode="sim", configuration={"skill_transitions": contract, "scene_profile": "apt"})
    profile = SimpleNamespace(id="g1-rollback", family="humanoid", configuration={})
    rt = BuiltinRuntime(profile, binding)
    rt.stop = StopFlag()
    rt._impl = SimpleNamespace(
        policy=SimpleNamespace(dir=str(tmp_path)),
        runner=SimpleNamespace(_control=threading.local(), running=""),
        held=False,
        status=lambda: {"held": False, "stop_evidence": {"stop_confirmed": True}},
        execution_status=lambda: {"running": False, "execution": ""},
        tools=lambda: [{"name": n, "kind": "skill"} for n in ("move_forward", "stream_velocity")],
        invoke=lambda name, **kw: {"ok": True, "data": {"stop_confirmed": True}},
        setpoint=lambda **_kw: {"ok": False, "reason": "braked", "message": "inhibited"},
    )
    assert rt.invoke("move_forward", meters=1.0)["ok"] is True
    assert rt._last_skill == "move_forward" and rt._last_skill_stopped is True

    res = rt.setpoint(execution_id="e1", seq=1, ttl_ms=400.0, target={"vx": 0.6})
    assert res["ok"] is False
    assert rt._last_skill == "move_forward"
    assert rt._last_skill_stopped is True
    assert rt._stream_running is False


def test_builtin_setpoint_supervision_toctou_deterministic_barriers(tmp_path):
    """Both pre-setpoint_fn and post-setpoint_fn supervision checks block/halt TOCTOU races."""
    from nerv.body.skills import StopFlag

    hashes = {}
    for name in ("policy.onnx", "contract.json", "release.yaml"):
        (tmp_path / name).write_text(name)
        hashes[name] = hashlib.sha256(name.encode()).hexdigest()
    contract = {
        "validated": True,
        "scenes": ["apt"],
        "pairs": [["move_forward", "stream_velocity"], ["stream_velocity", "move_forward"]],
        "policy_sha256": hashes,
    }
    sup_cfg = {"version": "fixture-1", "scenes": ["apt"], "timeout_s": 20, "max_observation_age_s": 40, "poll_s": 0.05}
    binding = SimpleNamespace(mode="sim", configuration={"skill_transitions": contract, "scene_profile": "apt"})
    profile = SimpleNamespace(
        id="g1-toctou",
        family="humanoid",
        configuration={"buses": {"sim": {"settings": {"external_supervision": sup_cfg}}}},
    )
    rt = BuiltinRuntime(profile, binding)
    rt.stop = StopFlag()
    state = {"active": False, "setpoint_calls": 0, "cancel_calls": []}

    def fake_setpoint(**_kw):
        state["setpoint_calls"] += 1
        state["active"] = True
        if state["setpoint_calls"] == 1:
            # Simulate _watch_supervision firing while setpoint_fn is in flight.
            with rt._supervision_lock:
                rt._supervision_expired = True
        return {"ok": True, "execution_id": "e-race", "seq": 1}

    def fake_cancel(reason="cancelled"):
        state["cancel_calls"].append(reason)
        state["active"] = False
        return {"ok": True, "stop_confirmed": True}

    rt._impl = SimpleNamespace(
        policy=SimpleNamespace(dir=str(tmp_path)),
        runner=SimpleNamespace(_control=threading.local(), running=""),
        held=False,
        status=lambda: {"held": False, "stop_evidence": {"stop_confirmed": True}},
        execution_status=lambda: {"running": state["active"], "execution": "stream_velocity" if state["active"] else ""},
        tools=lambda: [{"name": n, "kind": "skill"} for n in ("move_forward", "stream_velocity")],
        invoke=lambda name, **kw: {"ok": True, "data": {"stop_confirmed": True}},
        setpoint=fake_setpoint,
        cancel_current=fake_cancel,
        close=lambda: None,
    )
    rt._impl._stream_active = False

    def sync_active_setpoint(**kw):
        out = fake_setpoint(**kw)
        rt._impl._stream_active = state["active"]
        return out

    def sync_active_cancel(reason="cancelled"):
        out = fake_cancel(reason)
        rt._impl._stream_active = state["active"]
        return out

    rt._impl.setpoint = sync_active_setpoint
    rt._impl.cancel_current = sync_active_cancel

    try:
        assert rt.invoke("move_forward", meters=0.5)["ok"] is True

        # Window 1: supervision expires during skill_transition_config() before pre-setpoint_fn check.
        rt._frames[1] = time.monotonic()
        assert rt.supervise(1)["ok"] is True
        orig_cfg = rt.skill_transition_config

        def expiring_cfg():
            res_cfg = orig_cfg()
            with rt._supervision_lock:
                rt._supervision_expired = True
            return res_cfg

        rt.skill_transition_config = expiring_cfg
        r_pre = rt.setpoint(execution_id="e-pre", seq=1, ttl_ms=4000.0, target={"vx": 0.5})
        rt.skill_transition_config = orig_cfg
        assert r_pre["ok"] is False and "External supervision expired" in r_pre["message"]
        assert state["setpoint_calls"] == 0
        assert rt._stream_running is False
        assert rt._impl._stream_active is False
        assert rt._last_skill == "move_forward" and rt._last_skill_stopped is True

        # Window 2: supervision expires while setpoint_fn() is executing -> post-check halts active stream.
        rt._frames[2] = time.monotonic()
        assert rt.supervise(2)["ok"] is True
        r_post = rt.setpoint(execution_id="e-post", seq=1, ttl_ms=4000.0, target={"vx": 0.5})
        assert r_post["ok"] is False and "External supervision expired" in r_post["message"]
        assert state["setpoint_calls"] == 1
        assert state["cancel_calls"] == ["supervision_expired"]
        assert state["active"] is False
        assert rt._impl._stream_active is False
        assert rt._stream_running is False
        assert rt._last_skill_stopped is True
    finally:
        rt.close()


def test_supervision_expiry_setpoint_toctou_race_25_trials(g1_cert):
    """25-trial natural TOCTOU race stress test: supervision expiry never leaves stream_velocity active."""
    client: TestClient = g1_cert["client"]
    rt: BuiltinRuntime = g1_cert["rt"]
    body = g1_cert["body"]
    http_base: str = g1_cert["http"]

    tok, gen = _reset_and_claim(g1_cert)
    mv = rt.invoke("move_forward", meters=0.5)
    assert mv["ok"] is True

    race_hits = 0
    active_while_expired = 0
    try:
        for i in range(25):
            obs, _ = rt.observe()
            assert rt.supervise(obs["frame_seq"])["ok"] is True
            with rt._supervision_lock:
                rt._last_skill = "move_forward"
                rt._last_skill_stopped = True
                rt._supervision_deadline = time.monotonic() + (i % 15) * 0.001

            res = rt.setpoint(
                execution_id=f"nat-{i}",
                seq=1,
                ttl_ms=4000.0,
                target={"vx": 0.5, "vy": 0.0, "wz": 0.0},
            )
            if res.get("ok") is False:
                assert "External supervision expired" in res.get("message", "")
                assert body._stream_active is False

            time.sleep(0.25)
            with rt._supervision_lock:
                sup_expired = rt._supervision_expired
            if res.get("ok") is True and sup_expired and body._stream_active:
                race_hits += 1
            if sup_expired and body._stream_active:
                active_while_expired += 1

            deadline = time.monotonic() + 6.0
            while time.monotonic() < deadline:
                st = body.status()
                if (
                    rt._supervision_expired
                    and not body._stream_active
                    and not body._stream_settling
                    and not rt._stream_running
                    and st["stop_evidence"].get("stop_confirmed") is True
                    and body._standing_ready()
                ):
                    break
                time.sleep(0.05)
            else:
                pytest.fail(f"trial {i} did not settle after supervision expiry: {body.status()}")

            assert body._cmd.tolist() == [0.0, 0.0, 0.0]
            assert body.held is False
            assert rt._last_skill_stopped is True
            assert not _god(http_base)["fallen"]
    finally:
        rt._last_skill = None
        rt._last_skill_stopped = True

    assert race_hits == 0
    assert active_while_expired == 0

    # Clean recovery after fresh observation + supervise
    obs, _ = rt.observe()
    assert rt.supervise(obs["frame_seq"])["ok"] is True
    rec = rt.setpoint(execution_id="nat-rec-1", seq=1, ttl_ms=500.0, target={"vx": 0.3, "vy": 0.0, "wz": 0.0})
    assert rec["ok"] is True
    pre = client.post("/executions/preempt", json={"token": tok, "generation": gen, "mode": "early_stop"})
    assert pre.status_code == 200 and pre.json()["stop_confirmed"] is True


def test_supervision_expiry_queued_supervise_recovery_5_trials(g1_cert):
    """Queued supervise()+setpoint(seq=1) behind an active supervision halt recovers cleanly for seq=2."""
    client: TestClient = g1_cert["client"]
    rt: BuiltinRuntime = g1_cert["rt"]
    body = g1_cert["body"]
    http_base: str = g1_cert["http"]

    tok, gen = _reset_and_claim(g1_cert)
    try:
        for i in range(5):
            obs0, _ = rt.observe()
            assert rt.supervise(obs0["frame_seq"])["ok"] is True
            r_start = rt.setpoint(
                execution_id=f"p2cd-{i}",
                seq=1,
                ttl_ms=3000.0,
                target={"vx": 0.6, "vy": 0.0, "wz": 0.0},
            )
            assert r_start["ok"] is True
            time.sleep(0.30)

            with rt._supervision_lock:
                rt._supervision_deadline = time.monotonic()

            poll_deadline = time.monotonic() + 3.0
            while not (rt._supervision_expired and body._stream_settling):
                if time.monotonic() >= poll_deadline:
                    pytest.fail(
                        f"trial {i}: supervision halt did not enter _stream_settling in time "
                        f"(expired={rt._supervision_expired}, settling={body._stream_settling})"
                    )
                time.sleep(0.002)

            # Immediately refresh supervision and start a new stream while _halt_active_stream_for_supervision
            # is still settling inside _supervision_halt_lock.
            obs1, _ = rt.observe()
            assert rt.supervise(obs1["frame_seq"])["ok"] is True
            r_new = rt.setpoint(
                execution_id=f"p2cd-new-{i}",
                seq=1,
                ttl_ms=1500.0,
                target={"vx": 0.5, "vy": 0.0, "wz": 0.0},
            )
            assert r_new["ok"] is True, r_new
            assert rt._stream_running is True
            assert rt._last_skill == "stream_velocity"
            assert rt._last_skill_stopped is False
            assert body._stream_active is True

            time.sleep(0.15)
            r_seq2 = rt.setpoint(
                execution_id=f"p2cd-new-{i}",
                seq=2,
                ttl_ms=1500.0,
                target={"vx": 0.5, "vy": 0.0, "wz": 0.0},
            )
            assert r_seq2["ok"] is True, r_seq2
            assert body._stream_active is True
            assert rt._stream_running is True
            assert rt._last_skill_stopped is False

            pre = client.post("/executions/preempt", json={"token": tok, "generation": gen, "mode": "early_stop"})
            assert pre.status_code == 200 and pre.json()["stop_confirmed"] is True, pre.text
            assert body._stream_active is False and body._stream_settling is False
            assert rt._stream_running is False and rt._last_skill_stopped is True
            assert body.held is False
            assert not _god(http_base)["fallen"]
    finally:
        rt._last_skill = None
        rt._last_skill_stopped = True


def test_concurrent_execution_status_during_setpoint_clearance_window(g1_cert):
    """HTTP RACE A: concurrent POST /executions/status during setpoint(seq=1) clearance check never breaks seq=2."""
    client: TestClient = g1_cert["client"]
    rt: BuiltinRuntime = g1_cert["rt"]
    body = g1_cert["body"]
    http_base: str = g1_cert["http"]

    tok, gen = _reset_and_claim(g1_cert)
    orig_check = body._stream_clearance_check
    entered = threading.Event()
    proceed = threading.Event()
    r1_box: dict = {}

    def paused_clearance_check(vx, vy, wz):
        res = orig_check(vx, vy, wz)
        entered.set()
        assert proceed.wait(timeout=5.0), "timed out waiting to release clearance check"
        return res

    def send_seq1():
        r = client.post(
            "/executions/setpoint",
            json={
                "token": tok,
                "generation": gen,
                "execution_id": "race-a",
                "seq": 1,
                "ttl_ms": 1500.0,
                "target": {"vx": 0.5, "vy": 0.0, "wz": 0.0},
                "action": "stream_velocity",
            },
        )
        r1_box["status"] = r.status_code
        r1_box["json"] = r.json()

    body._stream_clearance_check = paused_clearance_check
    try:
        th = threading.Thread(target=send_seq1, daemon=True)
        th.start()
        assert entered.wait(timeout=5.0), "setpoint(seq=1) did not enter _stream_clearance_check"
        assert rt._stream_starting is True
        assert rt._stream_running is True
        assert body._stream_active is False

        # Concurrent /executions/status poll must return immediately without clobbering _stream_running.
        st_resp = client.post("/executions/status")
        assert st_resp.status_code == 200
        assert rt._stream_running is True
        assert rt._last_skill_stopped is False

        proceed.set()
        th.join(timeout=10.0)
        assert not th.is_alive()
    finally:
        proceed.set()
        body._stream_clearance_check = orig_check

    assert r1_box["status"] == 200 and r1_box["json"]["ok"] is True, r1_box
    assert rt._stream_starting is False
    assert rt._stream_running is True
    assert body._stream_active is True

    r2 = client.post(
        "/executions/setpoint",
        json={
            "token": tok,
            "generation": gen,
            "execution_id": "race-a",
            "seq": 2,
            "ttl_ms": 1500.0,
            "target": {"vx": 0.5, "vy": 0.0, "wz": 0.0},
            "action": "stream_velocity",
        },
    )
    assert r2.status_code == 200 and r2.json()["ok"] is True, r2.text
    assert rt._stream_running is True
    assert body._stream_active is True

    pre = client.post("/executions/preempt", json={"token": tok, "generation": gen, "mode": "early_stop"})
    assert pre.status_code == 200 and pre.json()["stop_confirmed"] is True, pre.text
    assert body._stream_active is False
    assert rt._stream_running is False
    assert not _god(http_base)["fallen"]


def test_concurrent_preempt_during_setpoint_clearance_window(g1_cert):
    """HTTP RACE B: concurrent early_stop preempt vs setpoint(seq=1) never leaves stream active post-preempt."""
    client: TestClient = g1_cert["client"]
    rt: BuiltinRuntime = g1_cert["rt"]
    body = g1_cert["body"]
    http_base: str = g1_cert["http"]

    # Sub-case A: preempt arrives while setpoint(seq=1) is inside _stream_clearance_check().
    tok, gen = _reset_and_claim(g1_cert)
    orig_check = body._stream_clearance_check
    entered = threading.Event()
    proceed = threading.Event()
    sp_box: dict = {}
    pre_box: dict = {}

    def paused_clearance_check(vx, vy, wz):
        res = orig_check(vx, vy, wz)
        entered.set()
        assert proceed.wait(timeout=5.0), "timed out waiting to release clearance check"
        return res

    def send_seq1():
        r = client.post(
            "/executions/setpoint",
            json={
                "token": tok,
                "generation": gen,
                "execution_id": "race-b-in",
                "seq": 1,
                "ttl_ms": 1500.0,
                "target": {"vx": 0.5, "vy": 0.0, "wz": 0.0},
                "action": "stream_velocity",
            },
        )
        sp_box["status"] = r.status_code
        sp_box["json"] = r.json()

    def send_preempt():
        r = client.post(
            "/executions/preempt",
            json={"token": tok, "generation": gen, "mode": "early_stop"},
        )
        pre_box["status"] = r.status_code
        pre_box["json"] = r.json()

    body._stream_clearance_check = paused_clearance_check
    try:
        th_sp = threading.Thread(target=send_seq1, daemon=True)
        th_sp.start()
        assert entered.wait(timeout=5.0), "setpoint(seq=1) did not enter _stream_clearance_check"

        th_pre = threading.Thread(target=send_preempt, daemon=True)
        th_pre.start()
        time.sleep(0.05)
        # Preempt must wait behind _supervision_halt_lock instead of prematurely returning stop_confirmed=True.
        assert th_pre.is_alive()

        proceed.set()
        th_sp.join(timeout=10.0)
        th_pre.join(timeout=10.0)
        assert not th_sp.is_alive() and not th_pre.is_alive()
    finally:
        proceed.set()
        body._stream_clearance_check = orig_check

    assert pre_box["status"] == 200 and pre_box["json"]["ok"] is True, pre_box
    assert pre_box["json"]["stop_confirmed"] is True and pre_box["json"]["held"] is False
    assert sp_box["status"] == 409 and sp_box["json"]["ok"] is False, sp_box
    assert body._stream_active is False
    assert rt._stream_running is False
    assert rt._last_skill_stopped is True
    assert body._cmd.tolist() == [0.0, 0.0, 0.0]
    assert not _god(http_base)["fallen"]

    # Sub-case B: preempt arrives while setpoint(seq=1) is queued on _supervision_halt_lock (before setpoint_fn).
    tok2, gen2 = _reset_and_claim(g1_cert)
    r_start = client.post(
        "/executions/setpoint",
        json={
            "token": tok2,
            "generation": gen2,
            "execution_id": "race-b-q0",
            "seq": 1,
            "ttl_ms": 3000.0,
            "target": {"vx": 0.6, "vy": 0.0, "wz": 0.0},
            "action": "stream_velocity",
        },
    )
    assert r_start.status_code == 200 and r_start.json()["ok"] is True
    time.sleep(0.30)

    with rt._supervision_lock:
        rt._supervision_deadline = time.monotonic()
    poll_deadline = time.monotonic() + 3.0
    while not (rt._supervision_expired and body._stream_settling):
        assert time.monotonic() < poll_deadline, "supervision halt did not enter _stream_settling"
        time.sleep(0.002)

    obs1, _ = rt.observe()
    assert rt.supervise(obs1["frame_seq"])["ok"] is True

    q_sp_box: dict = {}
    q_pre_box: dict = {}
    clearance_calls = {"n": 0}

    def counted_clearance(vx, vy, wz):
        clearance_calls["n"] += 1
        return orig_check(vx, vy, wz)

    body._stream_clearance_check = counted_clearance
    try:
        th_q_sp = threading.Thread(
            target=lambda: q_sp_box.update(
                client.post(
                    "/executions/setpoint",
                    json={
                        "token": tok2,
                        "generation": gen2,
                        "execution_id": "race-b-q1",
                        "seq": 1,
                        "ttl_ms": 1500.0,
                        "target": {"vx": 0.5, "vy": 0.0, "wz": 0.0},
                        "action": "stream_velocity",
                    },
                ).json()
            ),
            daemon=True,
        )
        th_q_sp.start()
        time.sleep(0.05)

        th_q_pre = threading.Thread(
            target=lambda: q_pre_box.update(
                client.post(
                    "/executions/preempt",
                    json={"token": tok2, "generation": gen2, "mode": "early_stop"},
                ).json()
            ),
            daemon=True,
        )
        th_q_pre.start()
        th_q_sp.join(timeout=10.0)
        th_q_pre.join(timeout=10.0)
        assert not th_q_sp.is_alive() and not th_q_pre.is_alive()
    finally:
        body._stream_clearance_check = orig_check

    assert q_pre_box.get("ok") is True and q_pre_box.get("stop_confirmed") is True, q_pre_box
    assert q_sp_box.get("ok") is False, q_sp_box
    assert clearance_calls["n"] == 0, "queued setpoint must abort before calling body.setpoint()"
    assert body._stream_active is False
    assert rt._stream_running is False
    assert rt._last_skill_stopped is True
    assert body._cmd.tolist() == [0.0, 0.0, 0.0]
    assert not _god(http_base)["fallen"]


def test_cancel_current_fences_queued_setpoint_5_trials(g1_cert):
    """Probe 3B: cancel_current() fences setpoint() queued on _supervision_halt_lock across 5/5 trials."""
    rt: BuiltinRuntime = g1_cert["rt"]
    body = g1_cert["body"]
    http_base: str = g1_cert["http"]

    _reset_and_claim(g1_cert)
    try:
        for i in range(5):
            obs0, _ = rt.observe()
            assert rt.supervise(obs0["frame_seq"])["ok"] is True
            r_start = rt.setpoint(
                execution_id=f"p3b-{i}",
                seq=1,
                ttl_ms=3000.0,
                target={"vx": 0.6, "vy": 0.0, "wz": 0.0},
            )
            assert r_start["ok"] is True, r_start
            time.sleep(0.30)

            with rt._supervision_lock:
                rt._supervision_deadline = time.monotonic()

            poll_deadline = time.monotonic() + 3.0
            while not (rt._supervision_expired and body._stream_settling):
                if time.monotonic() >= poll_deadline:
                    pytest.fail(
                        f"trial {i}: supervision halt did not enter _stream_settling in time "
                        f"(expired={rt._supervision_expired}, settling={body._stream_settling})"
                    )
                time.sleep(0.002)

            obs1, _ = rt.observe()
            assert rt.supervise(obs1["frame_seq"])["ok"] is True

            sp_res: dict = {}
            th = threading.Thread(
                target=lambda idx=i: sp_res.update(
                    rt.setpoint(
                        execution_id=f"p3b-rec-{idx}",
                        seq=1,
                        ttl_ms=1500.0,
                        target={"vx": 0.5, "vy": 0.0, "wz": 0.0},
                    )
                ),
                daemon=True,
            )
            th.start()
            time.sleep(0.05)

            c_res = rt.cancel_current("deadman_ttl_expired")
            th.join(timeout=10.0)
            assert not th.is_alive()
            time.sleep(0.15)

            assert c_res["ok"] is True and c_res["stop_confirmed"] is True, c_res
            assert sp_res["ok"] is False and "cancelled" in sp_res["message"].lower(), sp_res
            assert rt._stream_running is False
            assert rt._last_skill_stopped is True
            assert body._stream_active is False
            assert body._cmd.tolist() == [0.0, 0.0, 0.0]
            assert not _god(http_base)["fallen"]
    finally:
        rt._last_skill = None
        rt._last_skill_stopped = True
