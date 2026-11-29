"""Fault injection for coordinated host/runtime activation; no package downloads."""
import json
from pathlib import Path

import pytest

from nerv import installation as i


def setup(tmp_path, monkeypatch):
    monkeypatch.setenv('NERV_HOME', str(tmp_path / '用户 home'))
    root = i.home()
    for product in ('host', 'device'):
        python = i.python_at(root / 'envs' / product / 'old')
        python.parent.mkdir(parents=True)
        python.touch()
        record = {'python': str(python), 'version': 'old', 'product': product}
        i.write_json(root / ('active.json' if product == 'host' else 'runtimes/device.json'), record)
    i.write_json(root / 'bodies/fixture/body.yaml', {'buses': {'real': {'python': str(i.python_at(root / 'envs/device/old'))}}})
    i.write_json(root / 'schemes/original/1.json', {'name': 'original'})
    i.write_json(root / 'vlm.json', {'models': {'fixture': {'name': 'original'}}})
    i.write_json(root / 'credentials.json', {'key': 'original fixture'})
    i.write_json(root / 'release.json', {'schema': 1, 'version': 'old', 'products': {'host': {}, 'device': {}}})
    manifest = tmp_path / 'candidate.json'
    i.write_json(manifest, {'schema': 1, 'version': 'new', 'config_schema': 1, 'products': {'host': {}, 'device': {}}})
    def install(product='host', **kwargs):
        assert kwargs['activate'] is False
        # No active pointer changes until EVERY component passes its checks.
        assert json.loads((root / 'active.json').read_text())['version'] == 'old'
        python = i.python_at(root / 'envs' / product / 'new')
        python.parent.mkdir(parents=True, exist_ok=True)
        python.touch()
        return {'python': str(python), 'version': 'new', 'product': product}
    monkeypatch.setattr(i, 'install', install)
    monkeypatch.setattr(i.managed, 'run', lambda *args, **kwargs: None)
    return root, manifest


def test_update_and_rollback_restore_all_components_and_archive_new_config(tmp_path, monkeypatch):
    root, manifest = setup(tmp_path, monkeypatch)
    i.write_json(root / 'devices/standard.json', {'id': 'existing-calibration'})
    result = i.update(manifest=manifest)
    i.write_json(root / 'devices/display.json', {'name': 'New name'})
    i.write_json(root / 'devices/preferences.json', {'max_steps': 17})
    (root / 'devices/portrait.webp').write_bytes(b'portrait-fixture')
    assert result['updated_components'] == ['device']
    binding = json.loads((root / 'bodies/fixture/body.yaml').read_text())['buses']['real']['python']
    assert binding == str(i.python_at(root / 'envs/device/new'))
    i.write_json(root / 'schemes/later/1.json', {'name': 'new work'})
    i.write_json(root / 'credentials.json', {'key': 'changed fixture'})
    i.write_json(root / 'vlm.json', {'models': {'fixture': {'name': 'changed'}}})
    i.write_json(root / 'memory/session.json', {'event': 'later'})
    result = i.rollback()
    assert json.loads((root / 'runtimes/device.json').read_text())['version'] == 'old'
    assert json.loads((root / 'active.json').read_text())['version'] == 'old'
    assert not (root / 'schemes/later').exists()
    assert (Path(result['preserved_newer_configuration']) / 'schemes/later/1.json').is_file()
    assert json.loads((root / 'credentials.json').read_text())['key'] == 'changed fixture'
    assert json.loads((root / 'vlm.json').read_text())['models']['fixture']['name'] == 'original'
    assert (root / 'memory/session.json').exists()
    saved = Path(result['preserved_newer_configuration']) / 'devices'
    assert json.loads((saved / 'display.json').read_text())['name'] == 'New name'
    assert json.loads((saved / 'preferences.json').read_text())['max_steps'] == 17
    assert (saved / 'portrait.webp').read_bytes() == b'portrait-fixture'
    assert json.loads((root / 'devices/standard.json').read_text())['id'] == 'existing-calibration'


def test_activation_failure_restores_all_pointers(tmp_path, monkeypatch):
    root, manifest = setup(tmp_path, monkeypatch)
    original = i.write_json
    def fail(path, value):
        if Path(path) == root / 'active.json' and value.get('version') == 'new':
            raise OSError('injected disk failure')
        original(path, value)
    monkeypatch.setattr(i, 'write_json', fail)
    with pytest.raises(OSError, match='injected'):
        i.update(manifest=manifest)
    assert json.loads((root / 'active.json').read_text())['version'] == 'old'
    assert json.loads((root / 'runtimes/device.json').read_text())['version'] == 'old'
    assert not (root / 'update-pending.json').exists()


def test_interrupted_update_recovery_and_unknown_schema(tmp_path, monkeypatch):
    root, manifest = setup(tmp_path, monkeypatch)
    snapshot = i._snapshot()
    i.write_json(root / 'update-pending.json', {'snapshot': str(snapshot), 'phase': 'activating'})
    i.write_json(root / 'active.json', {'version': 'broken'})
    with pytest.raises(ValueError, match='interrupted'):
        i.update(manifest=manifest)
    assert i.rollback()['recovered']
    assert json.loads((root / 'active.json').read_text())['version'] == 'old'
    i.write_json(root / 'config-schema.json', {'schema': 900})
    with pytest.raises(ValueError, match='migration'):
        i.update(manifest=manifest)
    assert not (root / 'update-pending.json').exists()


def test_unknown_installed_component_blocks_update(tmp_path, monkeypatch):
    root, manifest = setup(tmp_path, monkeypatch)
    i.write_json(root / 'runtimes/custom.json', {'python': 'external'})
    with pytest.raises(ValueError, match='installed components'):
        i.update(manifest=manifest)


def test_legacy_migration_retains_usable_rollback_target(tmp_path, monkeypatch):
    root, manifest = setup(tmp_path, monkeypatch)
    old = json.loads((root / 'active.json').read_text())
    (root / 'active.json').unlink()
    monkeypatch.setattr(i.subprocess, 'check_output', lambda *a, **k: 'nerv 0.6.3\n')
    def stage(product='host', **kwargs):
        assert not (root / 'active.json').exists()
        python = i.python_at(root / 'envs' / product / 'new')
        python.parent.mkdir(parents=True, exist_ok=True)
        python.touch()
        return {'python': str(python), 'version': 'new', 'product': product}
    monkeypatch.setattr(i, 'install', stage)
    i.update(manifest=manifest, legacy_python=old['python'])
    result = i.rollback()
    assert result['version'] == '0.6.3'
    assert json.loads((root / 'active.json').read_text())['legacy'] is True
    assert json.loads((root / 'runtimes/device.json').read_text())['version'] == 'old'


def test_latest_release_check_and_noop_do_not_replace_environment(tmp_path, monkeypatch):
    root, manifest = setup(tmp_path, monkeypatch)
    data = json.loads(manifest.read_text())
    data['version'] = 'old'
    monkeypatch.setattr(i, 'fetch', lambda url, path: i.write_json(path, data))
    before = (root / 'active.json').read_bytes()
    assert i.update(check=True)['update_available'] is False
    assert i.update()['updated'] is False
    assert (root / 'active.json').read_bytes() == before
    assert not (root / 'backups').exists()


def test_update_explains_running_server_without_downloading(tmp_path, monkeypatch):
    from filelock import FileLock
    monkeypatch.setenv('NERV_HOME', str(tmp_path))
    with FileLock(tmp_path / 'host-running.lock'):
        with pytest.raises(ValueError, match='Exit NERV'):
            i.update()


def test_new_rollback_keeps_one_combination_but_failed_update_keeps_old_recovery(tmp_path, monkeypatch):
    root, manifest = setup(tmp_path, monkeypatch)
    older = {'python': str(i.python_at(root / 'envs/host/older')), 'version': 'older', 'product': 'host'}
    i.write_json(root / 'previous.json', older)
    snapshot = i._snapshot()
    i._restore(snapshot)
    assert json.loads((root / 'previous.json').read_text()) == older
    i.update(manifest=manifest)
    result = i.rollback()
    assert json.loads((root / 'active.json').read_text())['version'] == 'old'
    assert not (root / 'previous.json').exists()
    assert (Path(result['preserved_newer_configuration']) / 'previous.json').exists()


def test_interrupted_rollback_keeps_snapshot_referenced_until_retry(tmp_path, monkeypatch):
    root, manifest = setup(tmp_path, monkeypatch)
    i.update(manifest=manifest)
    original = i.shutil.copytree
    def fail(source, destination, *args, **kwargs):
        if Path(destination) == root / 'runtimes':
            raise OSError('injected rollback copy failure')
        return original(source, destination, *args, **kwargs)
    monkeypatch.setattr(i.shutil, 'copytree', fail)
    with pytest.raises(OSError, match='rollback copy failure'):
        i.rollback()
    pending = json.loads((root / 'update-pending.json').read_text())
    assert pending['operation'] == 'rollback'
    snapshot = Path(pending['snapshot'])
    assert (snapshot / 'runtimes/device.json').exists()
    i.write_json(root / 'envs/device/old/nerv-install.json', {'product': 'device', 'version': 'old'})
    protected = next(row for row in i.managed.environments(root) if row['path'] == str(root / 'envs/device/old'))
    assert protected['references']
    with pytest.raises(ValueError, match='interrupted'):
        i.update(manifest=manifest)
    monkeypatch.setattr(i.shutil, 'copytree', original)
    assert i.rollback()['recovered']
    assert not (root / 'update-pending.json').exists()
    assert not (root / 'previous.json').exists()
    assert json.loads((root / 'runtimes/device.json').read_text())['version'] == 'old'


def test_upgrade_091_to_099_rollback_reupgrade_and_099_plus_one(tmp_path, monkeypatch):
    import hashlib
    import importlib
    import subprocess
    import sys

    root = tmp_path / 'isolated-home'
    storage = tmp_path / 'isolated-storage'
    monkeypatch.setenv('NERV_HOME', str(root))
    monkeypatch.setenv('NERV_STORAGE_HOME', str(storage))

    # 1. Seed a realistic 0.9.1 installation (schema 1, legacy so101-sim + lerobot0.6.1, Brain Core state).
    for product in ('host', 'so101-sim', 'lerobot0.6.1'):
        python = i.python_at(storage / 'envs' / product / 'v091')
        python.parent.mkdir(parents=True, exist_ok=True)
        python.touch()
        rec = {'python': str(python), 'version': '0.9.1', 'product': product}
        i.write_json(root / ('active.json' if product == 'host' else f'runtimes/{product}.json'), rec)
    i.write_json(root / 'config-schema.json', {'schema': 1})
    i.write_json(root / 'release.json', {
        'schema': 1, 'version': '0.9.1', 'config_schema': 1,
        'products': {'host': {}, 'so101-sim': {}, 'lerobot0.6.1': {}},
    })
    i.write_json(root / 'bodies/so101/body.yaml', {
        'buses': {'real': {'python': str(i.python_at(storage / 'envs/lerobot0.6.1/v091'))}}
    })
    i.write_json(root / 'world-instances/w_saved.json', {'world_instance_id': 'w_saved', 'world': 'apt'})
    i.write_json(root / 'agent-connections/agent_test.json', {'id': 'agent_test', 'name': 'Test Agent'})
    (root / 'bootstrap').mkdir(parents=True, exist_ok=True)
    (root / 'bootstrap/install.py').write_text('# legacy 0.9.1 bootstrap\n')
    (root / 'bootstrap/launch.py').write_text('# legacy 0.9.1 launch\n')

    # 2. Build a real nerv-installer.pyz zipapp + launch.py + manifest-v2.json (0.9.9) + compat release.json.
    repo_root = Path(__file__).resolve().parents[1]
    monkeypatch.syspath_prepend(str(repo_root / 'scripts'))
    bundler = importlib.import_module('bundle_release')
    rel_099 = tmp_path / 'rel-099'
    rel_099.mkdir()
    pyz_099 = bundler.build_installer_zipapp(repo_root, rel_099 / 'nerv-installer.pyz')
    launch_099 = rel_099 / 'launch.py'
    launch_099.write_bytes((repo_root / 'scripts/install/launch.py').read_bytes())

    # Smoke-execute the real zipapp CLI (--help) outside source checkout.
    help_proc = subprocess.run([sys.executable, str(pyz_099), '--help'], cwd=tmp_path, capture_output=True, text=True, check=True)
    assert '--manifest' in help_proc.stdout and '--rollback' in help_proc.stdout

    manifest_099_path = rel_099 / 'manifest-v2.json'
    manifest_099 = {
        'schema': 2,
        'version': '0.9.9',
        'config_schema': 2,
        'base_url': 'https://github.com/Yanshi-Robotics/nerv/releases/download/v0.9.9',
        'components': {'host': {}, 'sim-mujoco': {}, 'driver-lerobot': {}},
        'products': {'host': {}, 'sim-mujoco': {}, 'driver-lerobot': {}},
        'component_migrations': {
            'so101-sim': 'sim-mujoco',
            'lerobot0.6.1': 'driver-lerobot',
            'lerobot0.6.1-smolvla': 'driver-lerobot-smolvla',
        },
        'files': {
            'nerv-installer.pyz': {'sha256': hashlib.sha256(pyz_099.read_bytes()).hexdigest(), 'bytes': pyz_099.stat().st_size},
            'launch.py': {'sha256': hashlib.sha256(launch_099.read_bytes()).hexdigest(), 'bytes': launch_099.stat().st_size},
            'install.sh': {'sha256': 'a' * 64, 'bytes': 1},
            'install.ps1': {'sha256': 'b' * 64, 'bytes': 1},
        },
    }
    i.write_json(manifest_099_path, manifest_099)
    compat_ptr = bundler.write_compat_release_pointer(rel_099, manifest_099)
    assert compat_ptr['schema'] == 1 and compat_ptr['version'] == '0.9.9' and compat_ptr['config_schema'] == 2
    assert compat_ptr['manifest_v2'] == 'manifest-v2.json'

    def fake_install(product='host', *, manifest=None, activate=True, **kwargs):
        assert activate is False
        ver = json.loads(Path(manifest).read_text())['version']
        python = i.python_at(storage / 'envs' / product / ver)
        python.parent.mkdir(parents=True, exist_ok=True)
        python.touch()
        return {'python': str(python), 'version': ver, 'product': product}

    monkeypatch.setattr(i, 'install', fake_install)
    monkeypatch.setattr(i.managed, 'run', lambda *a, **k: None)

    # 3. Upgrade 0.9.1 -> 0.9.9 with component migration and bootstrap self-update.
    up1 = i.update(manifest=manifest_099_path)
    assert up1['version'] == '0.9.9'
    assert up1['migrated_components'] == {'lerobot0.6.1': 'driver-lerobot', 'so101-sim': 'sim-mujoco'}
    assert (root / 'runtimes/sim-mujoco.json').is_file()
    assert (root / 'runtimes/driver-lerobot.json').is_file()
    assert not (root / 'runtimes/so101-sim.json').exists()
    assert not (root / 'runtimes/lerobot0.6.1.json').exists()
    assert (root / 'manifest-v2.json').is_file()
    assert (root / 'bootstrap/nerv-installer.pyz').read_bytes() == pyz_099.read_bytes()
    assert json.loads((root / 'config-schema.json').read_text())['schema'] == 2
    rebound = json.loads((root / 'bodies/so101/body.yaml').read_text())['buses']['real']['python']
    assert rebound == str(i.python_at(storage / 'envs/driver-lerobot/0.9.9'))

    # 4. Rollback 0.9.9 -> 0.9.1 restores legacy runtimes, schema 1, Brain Core state, and bootstrap.
    rb = i.rollback()
    assert rb['version'] == '0.9.1'
    assert json.loads((root / 'active.json').read_text())['version'] == '0.9.1'
    assert (root / 'runtimes/so101-sim.json').is_file()
    assert (root / 'runtimes/lerobot0.6.1.json').is_file()
    assert not (root / 'runtimes/sim-mujoco.json').exists()
    assert not (root / 'manifest-v2.json').exists()
    assert not (root / 'bootstrap/nerv-installer.pyz').exists()
    assert (root / 'bootstrap/install.py').is_file()
    assert (root / 'world-instances/w_saved.json').is_file()
    assert (root / 'agent-connections/agent_test.json').is_file()

    # 5. Re-upgrade 0.9.1 -> 0.9.9 and then 0.9.9 -> 0.9.10 via nerv update.
    up2 = i.update(manifest=manifest_099_path)
    assert up2['version'] == '0.9.9'
    manifest_0910_path = tmp_path / 'rel-0910' / 'manifest-v2.json'
    manifest_0910 = {**manifest_099, 'version': '0.9.10', 'files': {}}
    i.write_json(manifest_0910_path, manifest_0910)
    up3 = i.update(manifest=manifest_0910_path)
    assert up3['version'] == '0.9.10'
    assert up3['updated_components'] == ['driver-lerobot', 'sim-mujoco']
    assert json.loads((root / 'active.json').read_text())['version'] == '0.9.10'


def test_install_plan_describe_uses_storage_root_cache(tmp_path, monkeypatch):
    from nerv import install_plan, install_downloads

    home_dir = tmp_path / 'home'
    storage_dir = tmp_path / 'storage'
    home_dir.mkdir()
    storage_dir.mkdir()
    monkeypatch.setenv('NERV_HOME', str(home_dir))
    monkeypatch.setenv('NERV_STORAGE_HOME', str(storage_dir))

    artifact = {'name': 'demo.whl', 'bytes': 12, 'sha256': 'c' * 64, 'kind': 'wheel'}
    cached_file, _, _ = install_downloads.cache_paths(storage_dir, artifact)
    cached_file.parent.mkdir(parents=True, exist_ok=True)
    cached_file.write_bytes(b'0123456789ab')

    manifest = {
        'download_plans': {
            'host': {
                'linux-x86_64/cpu': {
                    'target': 'linux-x86_64',
                    'backend': 'cpu',
                    'available': True,
                    'validated': True,
                    'libc_min': '2.28',
                    'artifacts': [artifact],
                }
            }
        }
    }
    facts = {'os': 'linux', 'arch': 'x86_64', 'process_bits': 64, 'libc': 'glibc', 'libc_version': '2.39', 'gpu': {'devices': []}}
    desc = install_plan.describe(home_dir, manifest, 'host', facts=facts)
    assert desc['compatible'] is True
    assert desc['cached_bytes'] == 12
    assert desc['remaining_bytes'] == 0
