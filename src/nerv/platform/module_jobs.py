"""Persistent operator installation jobs; imports no device or simulation framework."""
import json
import subprocess
import sys
import uuid
import time
import os
import threading
from pathlib import Path

from .. import installation, install_system, install_plan, install_downloads, managed

# Bound each live-log response even when package managers produce very long lines.
LOG_TAIL_BYTES = 64 * 1024
LOG_TAIL_LINES = 200
_FACTS = None
_FACTS_AT = 0.0
_FACTS_LOCK = threading.Lock()
WORKERS = {}


def system_facts(refresh=False):
    global _FACTS, _FACTS_AT
    with _FACTS_LOCK:
        if refresh or _FACTS is None or time.monotonic() - _FACTS_AT > 60:
            _FACTS = install_system.detect()
            _FACTS_AT = time.monotonic()
            install_system.atomic_json(installation.home() / 'system-profile.json', _FACTS)
        return _FACTS


def system_description(refresh=False):
    manifest, _ = installation.read_manifest()
    return {'facts': system_facts(refresh), 'settings': install_system.settings(installation.home(), public=True),
            'targets': list(install_system.TARGETS), 'installation_root': str(managed.storage_root(installation.home())), 'data_home': str(installation.home()),
            'plans': {key: install_plan.describe(installation.home(), manifest, key, system_facts())
                      for key in manifest['products']}}


def jobs():
    for key, process in list(WORKERS.items()):
        if process.poll() is not None:
            process.wait()
            WORKERS.pop(key, None)
    root = installation.home() / "install-jobs"
    jobs = []
    for path in sorted(root.glob("*.json")):
        job = json.loads(path.read_text(encoding="utf-8"))
        if job["state"] == "failed" and not job.get("error_code"):
            job["error_code"] = failure_code(job["id"])
        jobs.append(job)
        if (job["state"] in ("queued", "running") and job['id'] not in WORKERS
                and time.time() - job.get("created_at", 0) > 30):
            from filelock import FileLock, Timeout
            try:
                with FileLock(str(path.with_suffix(".running")), timeout=0):
                    job.update(state="paused", message="Installer interrupted; continue to resume saved downloads")
                    installation.write_json(path, job)
            except Timeout:
                pass
    jobs.sort(key=lambda job: job.get("created_at", 0))
    return [{k: v for k, v in job.items() if k not in ("plan_snapshot", "release_snapshot")} for job in jobs]


def catalog():
    from .runtime_management import installed_products
    installed = installed_products()
    current_jobs = jobs()
    manifest, _ = installation.read_manifest()
    plans = {key: install_plan.describe(installation.home(), manifest, key, system_facts())
             for key in manifest['products']} if manifest.get('download_plans') else {}
    return {"modules": [{**plans.get(key, {}), "id": key, "label": product["label"],
                         "label_zh": product.get("label_zh", ""),
                         "category": product.get("category", "driver"),
                         "provides": list(product.get("provides", [])),
                         "system_requires": list(product.get("system_requires", [])),
                         "installed": key in installed,
                         "needs_repair": _needs_repair(key, installed),
                         "installation_root": str((managed.storage_root(installation.home()) / "envs" / key).resolve()),
                         "installation_path": str(Path(installed[key]["python"]).parent.parent) if key in installed else None,
                         "download_bytes": plans.get(key, {}).get('download_bytes') if plans else sum(manifest.get("files", {}).get(n, {}).get("bytes", 0)
                                               for n in manifest["products"].get(key, {}).get("files", []))}
                        for key, product in manifest["products"].items() if key != "host"], "jobs": current_jobs}


def _needs_repair(key, installed):
    """Detect broken environment pointers/assets without launching hardware workers."""
    from pathlib import Path
    path = installation.home() / "runtimes" / f"{key}.json"
    if not path.exists():
        return False
    if key not in installed:
        return True
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
        executable = Path(record["python"])
        stage = executable.parent.parent
        receipt = stage / "nerv-install.json"
        if not receipt.is_file():
            return True
        verified = json.loads(receipt.read_text(encoding="utf-8"))
        # Before variants existed, the provider name was the product name.
        # A newer variant must name itself in both the pointer and its receipt.
        provider = record.get("provider", key)
        if (record.get("product", provider) != key or verified.get("product", provider) != key
                or verified.get("provider", key) != provider
                or verified.get("python") != record["python"]
                or verified.get("digest") != record.get("digest")):
            return True
        if record.get("environment_id"):
            if verified.get("environment_id") != record["environment_id"]:
                return True
        elif verified.get("version") != record.get("version"):
            return True
        if record.get("registry_root"):
            root = Path(record["registry_root"])
            descriptor = root / 'module.json'
            if descriptor.is_file():
                module = json.loads(descriptor.read_text(encoding='utf-8'))
                if (module.get('schema') != 2 or module.get('assets') != 'separate'
                        or not module.get('bodies')
                        or any(not (root / 'bodies' / name / 'body.yaml').is_file()
                               for name in module['bodies'])):
                    return True
            elif not (root / 'nerv-assets').is_dir():
                return True
        return False
    except (OSError, ValueError, KeyError):
        return True


def start(module):
    from filelock import FileLock
    manifest, _ = installation.read_manifest()
    if module == "host" or module not in manifest["products"]:
        raise ValueError("Unknown official module")
    root = installation.home() / "install-jobs"
    root.mkdir(parents=True, exist_ok=True)
    with FileLock(root / 'dispatch.lock', timeout=0):
        if any(job['state'] in ('queued', 'running') for job in catalog()['jobs']):
            raise ValueError('Wait for or pause the current component installation')
        snapshot = None
        if manifest.get('download_plans'):
            snapshot = install_plan.select(manifest, module, install_system.settings(installation.home()), system_facts(True))
        job_id = uuid.uuid4().hex
        installation.write_json(root / f'{job_id}.json', {'id': job_id, 'module': module, 'state': 'queued',
            'phase': 'queued', 'created_at': time.time(), 'plan_snapshot': snapshot, 'release_snapshot': manifest})
        return _spawn(job_id)


def start_policy(repository, revision='main'):
    """Use the same persistent queue and pause/resume worker as components."""
    from filelock import FileLock
    from ..policy_sources import repository as validate_repository
    repository = validate_repository(repository)
    manifest, _ = installation.read_manifest()
    if not isinstance(revision, str) or not revision or len(revision) > 200:
        raise ValueError('Invalid model revision')
    root = installation.home() / 'install-jobs'
    root.mkdir(parents=True, exist_ok=True)
    with FileLock(root / 'dispatch.lock', timeout=0):
        if any(job['state'] in ('queued', 'running') for job in catalog()['jobs']):
            raise ValueError('Wait for or pause the current download')
        job_id = uuid.uuid4().hex
        installation.write_json(root / f'{job_id}.json', {
            'id': job_id, 'kind': 'policy', 'module': 'huggingface:' + repository,
            'repository': repository, 'revision': revision, 'state': 'queued',
            'phase': 'queued', 'created_at': time.time(), 'release_snapshot': manifest})
        return _spawn(job_id)


def start_asset(asset_id, version):
    from filelock import FileLock
    from ..asset_catalog import entries
    manifest, _ = installation.read_manifest()
    matches = [entry for entry in entries(manifest) if entry['id'] == asset_id and entry['version'] == version]
    if len(matches) != 1:
        raise ValueError('Choose a published version from the official asset catalog')
    root = installation.home() / 'install-jobs'
    root.mkdir(parents=True, exist_ok=True)
    with FileLock(root / 'dispatch.lock', timeout=0):
        if any(job['state'] in ('queued', 'running') for job in catalog()['jobs']):
            raise ValueError('Wait for or pause the current download')
        job_id = uuid.uuid4().hex
        installation.write_json(root / f'{job_id}.json', {
            'id': job_id, 'kind': 'asset', 'module': matches[0]['name'],
            'plan_snapshot': matches[0], 'state': 'queued',
            'phase': 'queued', 'created_at': time.time()})
        return _spawn(job_id)


def start_official_motion_policy(entry, *, check_python, conditions='', manifest=None):
    """Queue a 1-click official motion policy job: download -> verify -> import -> check -> select."""
    from filelock import FileLock
    from ..policy_sources import repository as validate_repository
    if not isinstance(entry, dict) or entry.get('format') != 'onnx-motion':
        raise ValueError('Choose an official ONNX motion policy from the catalog')
    policy_id = str(entry.get('id') or '').strip()
    if not policy_id:
        raise ValueError('Official policy entry is missing an ID')
    repository = validate_repository(entry['repository'])
    commit = str(entry.get('commit') or '')
    if not commit:
        raise ValueError('Official policy entry requires a pinned commit')
    if not check_python or not Path(check_python).is_file():
        raise ValueError('Install a compatible simulation component before installing this policy')
    if manifest is None:
        manifest, _ = installation.read_manifest()
    root = installation.home() / 'install-jobs'
    root.mkdir(parents=True, exist_ok=True)
    with FileLock(root / 'dispatch.lock', timeout=0):
        if any(job['state'] in ('queued', 'running') for job in jobs()):
            raise ValueError('Wait for or pause the current installation job')
        job_id = uuid.uuid4().hex
        installation.write_json(root / f'{job_id}.json', {
            'id': job_id,
            'kind': 'official_motion_policy',
            'module': 'official-policy:' + policy_id,
            'policy_id': policy_id,
            'repository': repository,
            'revision': commit,
            'check_python': str(check_python),
            'conditions': str(conditions or ''),
            'state': 'queued',
            'phase': 'queued',
            'created_at': time.time(),
            'release_snapshot': manifest,
        })
        spawned = _spawn(job_id)
        return {**spawned, 'job_id': job_id, 'policy_id': policy_id}


def job_status(job_id):
    proc = WORKERS.get(job_id)
    if proc is not None and proc.poll() is not None:
        proc.wait()
        WORKERS.pop(job_id, None)
    path = _job_path(job_id)
    job = json.loads(path.read_text(encoding='utf-8'))
    if job.get('state') == 'failed' and not job.get('error_code'):
        job['error_code'] = failure_code(job['id'])
    return {k: v for k, v in job.items() if k not in ('plan_snapshot', 'release_snapshot')}


def _spawn(job_id):
    root = installation.home() / 'install-jobs'
    record_path = root / f'{job_id}.json'
    record = json.loads(record_path.read_text())
    record['owner_pid'] = os.getpid()
    installation.write_json(record_path, record)
    with (root / f'{job_id}.log').open('a', encoding='utf-8') as log:
        proc = subprocess.Popen([sys.executable, '-m', 'nerv.platform.module_jobs', job_id],
            stdout=log, stderr=log, env=installation.installer_environment())
    WORKERS[job_id] = proc
    return {'ok': True, 'id': job_id, 'pid': proc.pid}


def resume(job_id):
    from filelock import FileLock
    path = _job_path(job_id)
    with FileLock(path.parent / 'dispatch.lock', timeout=0):
        if any(job['state'] in ('queued', 'running') for job in catalog()['jobs']):
            raise ValueError('Another installation is active')
        with FileLock(str(path.with_suffix('.running')), timeout=0):
            state = json.loads(path.read_text())
            if state['state'] not in ('paused', 'waiting', 'failed', 'cancelled'):
                raise ValueError('This installation cannot be resumed')
            for suffix in ('.cancel', '.pause'):
                path.with_suffix(suffix).unlink(missing_ok=True)
            state.update(state='queued', error_code=None, message=None, created_at=time.time())
            installation.write_json(path, state)
            return _spawn(job_id)


def _job_path(job_id):
    if not job_id or any(c not in '0123456789abcdef' for c in job_id):
        raise ValueError('Invalid job ID')
    path = installation.home() / 'install-jobs' / f'{job_id}.json'
    if not path.is_file():
        raise ValueError('Unknown installation job')
    return path


def pause(job_id):
    _job_path(job_id).with_suffix('.pause').touch()
    return {'ok': True}


def shutdown():
    for job_id, proc in list(WORKERS.items()):
        if proc.poll() is None:
            pause(job_id)
    for job_id, proc in list(WORKERS.items()):
        if proc.poll() is None:
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                # Leave the pause marker; the worker checks it between bounded operations.
                pass
        else:
            proc.wait()



def log_tail(job_id):
    """Read only the bounded tail; mtime denotes output, not a poll heartbeat."""
    if not job_id or any(c not in "0123456789abcdef" for c in job_id):
        raise ValueError("Invalid installation job ID")
    path = installation.home() / "install-jobs" / f"{job_id}.log"
    with path.open("rb") as stream:
        size = os.fstat(stream.fileno()).st_size
        offset = max(0, size - LOG_TAIL_BYTES)
        stream.seek(offset)
        data = stream.read(LOG_TAIL_BYTES)
        modified = os.fstat(stream.fileno()).st_mtime
    # A tail may start inside a UTF-8 character or a partial line.
    lines = data.decode("utf-8", errors="replace").splitlines()
    if offset and len(lines) > 1:
        lines = lines[1:]
    return {"log": "\n".join(lines[-LOG_TAIL_LINES:]), "bytes": size,
            "modified_at": modified if size else None,
            "truncated": offset > 0 or len(lines) > LOG_TAIL_LINES}


def cancel(job_id):
    if not job_id or any(c not in "0123456789abcdef" for c in job_id):
        raise ValueError("Invalid job ID")
    root = installation.home() / "install-jobs"
    if not (root / f"{job_id}.json").exists():
        raise ValueError("Unknown installation job")
    (root / f"{job_id}.cancel").touch()
    return {"ok": True}


def failure_code(job_id):
    """Classify a recorded network failure without replacing the underlying log."""
    try:
        output = log_tail(job_id)["log"].lower()
    except OSError:
        return None
    if "dns error" in output or "temporary failure in name resolution" in output:
        return "download_dns"
    if "failed to download" in output or "failed to fetch" in output:
        return "download_failed"
    return None


def _work(job_id):
    root = installation.home() / "install-jobs"
    path = root / f"{job_id}.json"
    state = json.loads(path.read_text(encoding="utf-8"))
    def progress(**fields):
        now = time.time()
        if fields.get("phase", state["phase"]) != state["phase"]:
            state.update(phase_started_at=now, downloaded=None, download_total=None, asset=None)
        state.update(updated_at=now)
        state.update(fields)
        installation.write_json(path, state)
    def stopped():
        if state.get('owner_pid') and os.getppid() != state['owner_pid']:
            return 'paused'
        if path.with_suffix('.cancel').exists():
            return 'cancelled'
        if path.with_suffix('.pause').exists():
            return 'paused'
        return None
    try:
        progress(state="running", pid=os.getpid())
        if state.get('kind') == 'asset':
            from ..asset_catalog import install
            install(installation.home(), state['plan_snapshot'], env=installation.installer_environment(),
                    stopped=stopped, progress=progress)
            return
        if state.get('kind') == 'policy':
            from .. import policy_sources
            from ..asset_credentials import CredentialStore
            token = CredentialStore(installation.home()).resolve('HUGGINGFACE_TOKEN') or None
            if not state.get('plan_snapshot'):
                progress(phase='resolving')
                def metadata_progress(message):
                    print(message, flush=True)
                    progress()
                plan = policy_sources.resolve(state['repository'], state['revision'], token,
                                              progress=metadata_progress, stopped=stopped)
                from ..policy_catalog import verify_plan
                verify_plan(state.get('release_snapshot', {}), plan)
                progress(plan_snapshot=plan)
            progress(phase='download')
            result = policy_sources.download(installation.home(), state['plan_snapshot'],
                token=token, stopped=stopped, report=progress)
            progress(state='complete', phase='complete', result=result)
            return
        if state.get('kind') == 'official_motion_policy':
            from .. import motion_policies, policy_sources
            from ..asset_credentials import CredentialStore
            token = CredentialStore(installation.home()).resolve('HUGGINGFACE_TOKEN') or None
            if not state.get('plan_snapshot'):
                progress(phase='resolving')
                def metadata_progress(message):
                    print(message, flush=True)
                    progress()
                plan = policy_sources.resolve(state['repository'], state['revision'], token,
                                              progress=metadata_progress, stopped=stopped)
                from ..policy_catalog import verify_plan
                verify_plan(state.get('release_snapshot', {}), plan)
                progress(plan_snapshot=plan)
            progress(phase='download')
            downloaded = policy_sources.download(installation.home(), state['plan_snapshot'],
                token=token, stopped=stopped, report=progress)
            if stopped():
                raise InterruptedError('Official motion policy installation stopped')
            progress(phase='importing')
            imported = motion_policies.manage(
                installation.home(),
                'import',
                {'id': state['policy_id'], 'path': downloaded['path'], 'conditions': state.get('conditions', '')},
            )
            if stopped():
                raise InterruptedError('Official motion policy installation stopped')
            progress(phase='checking')
            checked = motion_policies.manage(
                installation.home(),
                'check',
                {'id': imported['id'], 'revision': imported['revision']},
                state.get('check_python', ''),
            )
            if stopped():
                raise InterruptedError('Official motion policy installation stopped')
            progress(phase='selecting')
            selected = motion_policies.manage(
                installation.home(),
                'select',
                {'id': imported['id'], 'revision': imported['revision']},
            )
            progress(
                state='complete',
                phase='complete',
                result={
                    'download': downloaded,
                    'imported': imported,
                    'checked': checked,
                    'selected': selected,
                },
            )
            return
        manifest_path = None
        if state.get('release_snapshot'):
            manifest_path = root / f'{job_id}.manifest'
            installation.write_json(manifest_path, state['release_snapshot'])
        installation.install(state['module'], cancelled=lambda: bool(stopped()), stopped=stopped,
                             manifest=manifest_path, plan_snapshot=state.get('plan_snapshot'), progress=progress)
    except Exception as error:
        final_state = stopped() or ('waiting' if isinstance(error, install_downloads.DownloadWaiting) else
            error.state if isinstance(error, install_downloads.DownloadStopped) else
            'cancelled' if isinstance(error, InterruptedError) else 'failed')
        fields = {'state': final_state, 'message': str(error)}
        if not isinstance(error, InterruptedError):
            fields["error_code"] = failure_code(job_id)
        progress(**fields)


def work(job_id):
    from filelock import FileLock
    with FileLock(installation.home() / "install-jobs" / f"{job_id}.running", timeout=0):
        _work(job_id)


if __name__ == "__main__":
    work(sys.argv[1])
