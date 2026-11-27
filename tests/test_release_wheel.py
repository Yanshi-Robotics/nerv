"""Cached wheels, Host body packaging, and modular component manifests."""
import hashlib
import importlib.util
import json
from pathlib import Path
import zipfile

ROOT = Path(__file__).resolve().parents[1]

spec = importlib.util.spec_from_file_location('bundle_release', ROOT / 'scripts/bundle_release.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def test_host_body_packaging_includes_all_six_bodies_and_strips_checkout_only_skills():
    import yaml
    body_dirs = sorted(p for p in (ROOT / 'bodies').iterdir() if (p / 'body.yaml').is_file())
    assert {p.name for p in body_dirs} == {
        'arm-lerobot-so101', 'drone-kite1', 'humanoid-unitree-g1',
        'mobile-lekiwi', 'mobile-manipulator-lekiwi', 'quadruped-unitree-go2',
    }
    g1 = yaml.safe_load((ROOT / 'bodies/humanoid-unitree-g1/body.yaml').read_text())
    packaged_g1 = module.package_host_body(g1)
    assert packaged_g1['skills'] == g1['skills']
    assert all(skill['policy'].startswith('managed:') for skill in packaged_g1['skills'].values())
    assert isinstance(json.loads(json.dumps(packaged_g1))['actuators'].get('derivative_epsilon', 1e-6), float)

    arm = yaml.safe_load((ROOT / 'bodies/arm-lerobot-so101/body.yaml').read_text())
    packaged_arm = module.package_host_body(arm)
    assert packaged_arm['skills'] == {}
    assert set(packaged_arm['buses']) == {'sim', 'real'}
    assert arm['skills']['snack_into_box']['manifest']


def test_components_manifest_replaces_so101_sim_with_orthogonal_components():
    doc = module.load_components(ROOT)
    assert doc['schema'] == 2
    comps = doc['components']
    assert 'so101-sim' not in comps
    assert set(comps) == {'host', 'sim-mujoco', 'driver-ros2', 'driver-lerobot', 'driver-lerobot-smolvla'}
    assert 'sim:mujoco' in comps['sim-mujoco']['provides']
    assert 'sim:mujoco-ros2-bridge' in comps['sim-mujoco']['provides']
    assert 'nerv-bridge-mujoco-ros2' in comps['sim-mujoco']['packages']
    assert 'nerv-runtime-ros2' not in comps['sim-mujoco']['packages']
    assert comps['driver-ros2']['targets'] == ['linux-x86_64']
    assert comps['driver-ros2']['provides'] == ['bus:ros2']
    assert doc['component_migrations']['so101-sim'] == 'sim-mujoco'


def test_so101_body_yaml_and_lerobot_product_json_stay_in_sync():
    import yaml
    body = yaml.safe_load((ROOT / 'bodies/arm-lerobot-so101/body.yaml').read_text())
    product = json.loads((ROOT / 'packages/nerv-runtime-lerobot/src/nerv_runtime_lerobot/product.json').read_text())
    for field in ('name', 'family', 'label', 'version', 'sensors', 'actuators'):
        assert body[field] == product[field], f'Drift in SO-101 {field}'
    assert body['buses']['real'] == product['buses']['real']
    assert body['buses']['real']['settings']['policy_device'] == 'cpu'
    assert body['buses']['real']['settings']['max_relative_target'] == 5


def test_package_web_assets_is_deterministic_and_decoupled(tmp_path):
    web = tmp_path / 'out'
    web.mkdir()
    (web / 'index.html').write_text('<html>NERV</html>', encoding='utf-8')
    (web / 'app.js').write_text('console.log(1);', encoding='utf-8')
    first = module.package_web_assets(web, tmp_path / 'a.zip')
    second = module.package_web_assets(web, tmp_path / 'b.zip')
    assert first['sha256'] == second['sha256']
    assert first['bytes'] > 0


def test_identical_payloads_reuse_identity_across_wheel_build_metadata(tmp_path):
    from nerv.managed import environment_identity
    digests = []
    payload = {'package/main.py': b'print("fixture")\n', 'package.dist-info/RECORD': b'record\n'}
    for index, names in enumerate((list(payload), list(reversed(payload)))):
        path = tmp_path / f'{index}.whl'
        with zipfile.ZipFile(path, 'w') as wheel:
            for name in names:
                info = zipfile.ZipInfo(name, date_time=(2020 + index, 1, 1, 0, 0, 0))
                info.create_system = index * 3
                info.external_attr = (0o100600 + index * 0o44) << 16
                wheel.writestr(info, payload[name])
        module.canonical_wheel(path, path)
        with zipfile.ZipFile(path) as wheel:
            assert {name: wheel.read(name) for name in wheel.namelist()} == payload
        digests.append(hashlib.sha256(path.read_bytes()).hexdigest())
    assert digests[0] == digests[1]
    plans = [{'target': 'linux-x86_64', 'backend': 'cpu', 'artifacts': [
        {'kind': 'wheel', 'name': 'fixture.whl', 'sha256': digest}]} for digest in digests]
    assert environment_identity('runtime', {}, {}, plans[0]) == environment_identity('runtime', {}, {}, plans[1])


def test_world_engine_and_bus_driver_resolution_stay_orthogonal(tmp_path, monkeypatch):
    from nerv import paths
    from nerv.platform import runtime_management
    from nerv.platform.registry.schema import BodySpec, WorldSpec
    monkeypatch.setattr(paths, 'NERV_HOME', str(tmp_path))
    sim_py = tmp_path / 'envs/sim-mujoco/x/bin/python'
    ros_py = tmp_path / 'envs/driver-ros2/y/bin/python'
    for py in (sim_py, ros_py):
        py.parent.mkdir(parents=True)
        py.touch()
    (tmp_path / 'runtimes').mkdir()
    (tmp_path / 'runtimes/sim-mujoco.json').write_text(json.dumps({
        'product': 'sim-mujoco', 'provider': 'sim-mujoco', 'label': 'MuJoCo',
        'python': str(sim_py), 'provides': ['sim:mujoco', 'sim:mujoco-ros2-bridge', 'policy:onnx-motion'],
    }))
    (tmp_path / 'runtimes/driver-ros2.json').write_text(json.dumps({
        'product': 'driver-ros2', 'provider': 'ros2', 'label': 'ROS 2',
        'python': str(ros_py), 'provides': ['bus:ros2'],
    }))
    world = WorldSpec(name='city-sandbox', kind='sim', engine='mujoco', supports={'drone-kite1': 'arena.xml'})
    drone = BodySpec(name='drone-kite1', family='aerial', buses={
        'sim': {'kind': 'ros2', 'provider': 'ros2', 'python': str(ros_py)},
    })
    assert runtime_management.resolve_world_python(world, drone) == str(sim_py)
    assert runtime_management.resolve_bus_python(drone, 'sim', world) == str(ros_py)
    # Even if sim-mujoco is absent, world launch must NEVER fall back to driver-ros2!
    (tmp_path / 'runtimes/sim-mujoco.json').unlink()
    assert runtime_management.resolve_world_python(world, drone) == ''
