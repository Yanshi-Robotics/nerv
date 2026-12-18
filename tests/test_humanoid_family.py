"""Humanoid smoke: the G1 walks and turns in alice-house apt through the motor bus.

Needs the real assets, so it is gated on the environment:
  nerv-assets/    the nerv-assets submodule (arena build/apt-g1.xml must exist)
  managed policy  selected g1-29dof-turn binding under NERV_HOME (or NERV_G1_POLICY_DIR)
Otherwise it skips and says why. Measured numbers are printed (run with -s).
"""
from __future__ import annotations

import math
import os
import socket
import subprocess
import sys
import time

import httpx
import pytest

pytest.importorskip("mujoco")
pytest.importorskip("onnxruntime")
pytest.importorskip("zmq")

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
WORLD, BODY = "apt", "humanoid-unitree-g1"
HEALTH_WAIT_S = 90.0          # the apt arena has ~3700 geoms; cold load + EGL takes a few seconds
STABILISE_S = 2.0             # let the policy loop stand the robot up before asking it to walk
MIN_MOVE_M = 0.5              # a 1 m walk must cover at least this
MIN_TURN_DEG = 20.0           # a 45° turn must measure at least this


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _resolve_g1_policy_dir() -> str | None:
    override = os.environ.get("NERV_G1_POLICY_DIR", "").strip()
    if override and os.path.isdir(override):
        return override
    from nerv import paths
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
    from nerv import paths
    assets = os.path.join(paths.REPO_ROOT, "nerv-assets")
    if not os.path.isdir(assets):
        return "nerv-assets/ submodule is not initialised"
    if not os.path.isfile(os.path.join(assets, "build", "apt-g1.xml")):
        return f"arena {assets}/build/apt-g1.xml does not exist"
    policy_dir = _resolve_g1_policy_dir()
    if not policy_dir:
        return "no managed g1-29dof-turn policy binding (or NERV_G1_POLICY_DIR) configured"
    for fn in ("policy.onnx", "contract.json", "release.yaml"):
        if not os.path.isfile(os.path.join(policy_dir, fn)):
            return f"policy release {policy_dir} lacks {fn}"
    return ""


@pytest.fixture(scope="module")
def humanoid(tmp_path_factory):
    reason = _skip_reason()
    if reason:
        pytest.skip(f"humanoid smoke needs the real assets: {reason}")
    from nerv.body import families
    from nerv.body.bus_zmq import ZmqBus
    from nerv.body.skills import SkillRunner, StopFlag
    from nerv.platform.registry import Registry
    from nerv.motion_policies import import_policy, check
    policy_dir = _resolve_g1_policy_dir()
    policy_home = tmp_path_factory.mktemp('motion-policy-home')
    policy_record = import_policy(policy_home, 'g1-29dof-turn', policy_dir)
    check(policy_home, policy_record['id'])

    http_port, bus_port = _free_port(), _free_port()
    env = dict(os.environ, PYTHONPATH=os.path.join(REPO, "src") + os.pathsep + os.environ.get("PYTHONPATH", ""))
    env.setdefault("MUJOCO_GL", "egl")
    proc = subprocess.Popen([sys.executable, "-m", "nerv.world", "--world", WORLD, "--body", BODY,
                             "--http-port", str(http_port), "--bus-port", str(bus_port)],
                            env=env, cwd=str(tmp_path_factory.mktemp("humanoid_world")), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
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

    spec = Registry().body(BODY).model_dump()
    spec['policy_error'] = ''
    for skill in spec['skills'].values():
        skill.update(policy=policy_record['path'], policy_record=policy_record)
    bus = ZmqBus(f"tcp://127.0.0.1:{bus_port}")
    body = None
    try:
        body = families.load("humanoid").build(spec, bus, SkillRunner(StopFlag()))
        yield {"body": body, "http": base}
    finally:
        if body is not None:
            body.close()
        else:
            bus.close()
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


def _god(base: str) -> dict:
    return httpx.get(base + "/status", timeout=5).json()


def test_walk_and_turn(humanoid):
    body, base = humanoid["body"], humanoid["http"]
    time.sleep(STABILISE_S)
    st = body.status()
    assert not st["policy_error"], f"policy loop is failing: {st['policy_error']}"
    assert st["state"] and not st["state"]["fallen"], f"fell while standing: {st}"
    g0 = _god(base)
    print(f"\n[humanoid] standing at {g0.get('base')} room={g0.get('room_label')} tilt={g0.get('tilt_deg')}°")

    r = body.invoke("move_forward", meters=1.0)
    d = r["data"]
    print(f"[humanoid] move_forward(1.0): ok={r['ok']} moved={d['moved_m']} m reason={d['reason']} "
          f"fallen={d['fallen']} braked={d['braked']} stalled={d['stalled']} elapsed={d['elapsed_s']} s")
    print(f"[humanoid]   {r['message']}")
    assert not d["fallen"], r["message"]
    assert d["moved_m"] > MIN_MOVE_M, r["message"]

    r = body.invoke("turn_left", degrees=45)
    d = r["data"]
    print(f"[humanoid] turn_left(45): ok={r['ok']} turned={d['turned_deg']}° drift={d['moved_m']} m "
          f"reason={d['reason']} fallen={d['fallen']} elapsed={d['elapsed_s']} s")
    print(f"[humanoid]   {r['message']}")
    assert not d["fallen"], r["message"]
    assert d["turned_deg"] > MIN_TURN_DEG, r["message"]

    g1 = _god(base)
    print(f"[humanoid] now at {g1.get('base')} room={g1.get('room_label')} tilt={g1.get('tilt_deg')}°")
    dyaw = (g1["base"]["yaw_deg"] - g0["base"]["yaw_deg"] + 180) % 360 - 180
    print(f"[humanoid] god's-eye yaw change {dyaw:.1f}°, displacement "
          f"{math.hypot(g1['base']['x'] - g0['base']['x'], g1['base']['y'] - g0['base']['y']):.2f} m")

    state, images = body.observe()
    print(f"[humanoid] observation: {state} images={[(n, len(b)) for n, b in images]}")
    for key in ("x", "y", "room", "room_label", "odom_xy", "pose"):
        assert key not in state, "ground truth leaked into the observation"
    assert images and images[0][0] == "camera:head" and images[0][1][:3] == b"\xff\xd8\xff"
    tools = {t["name"] for t in body.tools()}
    assert tools == {"move_forward", "turn_left", "turn_right", "stream_velocity"}


HOLD_SETTLE_S = 1.0           # sim seconds to watch the held pose
HOLD_DRIFT_RAD = 0.15         # a held joint may sag this much under gravity and no more


def test_hold_keeps_the_pose_and_reset_lifts_it(humanoid):
    """Emergency stop: the pose is latched, the skill ends, moves are refused, joints stay put;
    a world reset (spawn pose) lifts the hold by itself."""
    import threading
    body, base = humanoid["body"], humanoid["http"]
    time.sleep(STABILISE_S)
    assert not body.held

    out: dict = {}
    th = threading.Thread(target=lambda: out.update(body.invoke("move_forward", meters=2.0)))
    th.start()
    time.sleep(0.6)
    r = body.hold("operator")
    th.join(timeout=10)
    assert not th.is_alive(), "the skill did not end after hold"
    assert r["ok"] and r["held"] and body.held
    assert not out["ok"] and out["data"]["reason"] in ("stopped", "held"), out
    print(f"\n[humanoid] hold while walking: skill ended with {out['data']['reason']} after {out['data']['moved_m']} m")

    at_latch = list(body.bus.read().joint_pos)
    body._sleep_sim(HOLD_SETTLE_S, lambda: False)
    st = body.bus.read()
    drifts = sorted(((abs(a - b), jn) for a, b, jn in zip(st.joint_pos, at_latch, body.policy.joint_names)), reverse=True)
    print(f"[humanoid] held {HOLD_SETTLE_S} s: joint drift {[(jn, round(d, 3)) for d, jn in drifts[:3]]} rad, "
          f"fallen={body._fallen(st)}")
    assert drifts[0][0] < HOLD_DRIFT_RAD, "the held pose drifted"
    assert body.status()["held"] and body.observe()[0]["held"]

    r = body.invoke("turn_left", degrees=30)
    assert not r["ok"] and "holding" in r["message"], r

    assert httpx.post(base + "/reset", timeout=5).json()["ok"]
    t0 = time.time()
    while body.held and time.time() - t0 < 5:
        time.sleep(0.05)
    assert not body.held, "reset did not lift the hold"
    time.sleep(STABILISE_S)
    st = body.status()
    assert st["state"] and not st["state"]["fallen"], f"not standing after reset: {st}"
    print(f"[humanoid] reset lifted the hold; standing again at {_god(base).get('base')}")
