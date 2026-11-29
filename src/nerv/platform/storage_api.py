"""Operator-only managed files API. Never exposed as Agent tools."""
from pathlib import Path

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict

from .. import paths, managed
from ..asset_store import AssetStore

router = APIRouter(prefix='/api/storage')


class AssetOperation(BaseModel):
    model_config = ConfigDict(extra='forbid')
    source: str = ''
    name: str = ''
    destination: str = ''
    revision: str | None = None


class HubDownload(BaseModel):
    model_config = ConfigDict(extra='forbid')
    repository: str
    revision: str = 'main'


class HubCredential(BaseModel):
    model_config = ConfigDict(extra='forbid')
    token: str | None = None


class AssetInstall(BaseModel):
    model_config = ConfigDict(extra='forbid')
    id: str
    version: str


class WorldPackInstall(BaseModel):
    model_config = ConfigDict(extra='forbid')
    id: str = ''
    all: bool = False
    manifest: str | None = None
    bundle: str | None = None


class WorldPackImport(BaseModel):
    model_config = ConfigDict(extra='forbid')
    source: str


@router.get('/hub/credential')
def hub_credential_status():
    from ..asset_credentials import CredentialStore
    return CredentialStore(Path(paths.NERV_HOME)).describe('HUGGINGFACE_TOKEN')


@router.get('/policy-catalog')
def policy_catalog():
    import json
    from ..installation import read_manifest
    from ..policy_catalog import entries
    try:
        manifest, _ = read_manifest()
        if isinstance(manifest.get('policy_catalog'), dict) and manifest['policy_catalog'].get('schema') == 1:
            return {'policies': entries(manifest)}
        # In source-checkout dev mode, fall back cleanly to release/policy-catalog.json when the
        # synthetic dev manifest omits an inline policy catalog.
        if manifest.get('dev_mode'):
            catalog_file = Path(paths.REGISTRY_ROOT) / 'release' / 'policy-catalog.json'
            if catalog_file.is_file():
                doc = {'policy_catalog': json.loads(catalog_file.read_text(encoding='utf-8'))}
                return {'policies': entries(doc)}
            return {'policies': []}
        return {'policies': entries(manifest)}
    except (ValueError, OSError) as error:
        raise HTTPException(400, str(error)) from error


@router.post('/hub/credential')
def hub_credential(body: HubCredential):
    from ..asset_credentials import CredentialStore
    try:
        CredentialStore(Path(paths.NERV_HOME)).set('HUGGINGFACE_TOKEN', body.token)
        return {'configured': bool(body.token)}
    except (ValueError, OSError) as error:
        raise HTTPException(400, str(error)) from error


@router.post('/hub/download')
def hub_download(body: HubDownload):
    from .module_jobs import start_policy
    try:
        return start_policy(body.repository, body.revision)
    except (ValueError, OSError) as error:
        raise HTTPException(400, str(error)) from error


def store():
    return AssetStore(paths.NERV_HOME)


@router.get('/environments')
def environments():
    return {'storage_root': str(managed.storage_root(paths.NERV_HOME)),
            'data_home': str(Path(paths.NERV_HOME)), 'environments': managed.environments()}


@router.get('/assets')
def assets():
    records = store().list(include_removed=True)
    return {'assets': [row for row in records if not row.get('removed')],
            'archived': [row for row in records if row.get('removed')]}


@router.get('/world-packs')
def world_packs_status():
    from .. import world_packs
    try:
        catalog, _ = world_packs.load_world_catalog(paths.NERV_HOME)
        installed = world_packs.list_installed_packs(paths.NERV_HOME)
        installed_ids = {row['id'] for row in installed}
        enriched = [{**entry, 'installed': entry['id'] in installed_ids} for entry in catalog]
        return {'catalog': enriched, 'installed': installed}
    except (ValueError, OSError) as error:
        raise HTTPException(400, str(error)) from error


@router.post('/world-packs/install')
def install_world_pack(body: WorldPackInstall):
    from .. import world_packs
    try:
        entries, manifest_dir = world_packs.load_world_catalog(paths.NERV_HOME, manifest_path=body.manifest)
        bundle_dir = body.bundle or manifest_dir
        if body.all:
            targets = entries
        else:
            if not body.id:
                raise ValueError('Provide a World Pack id or set all=true')
            targets = [entry for entry in entries if entry['id'] == body.id]
            if not targets:
                raise ValueError(f'Unknown official World Pack: {body.id}')
        installed = [
            world_packs.install_official_pack(paths.NERV_HOME, entry, bundle_dir=bundle_dir)
            for entry in targets
        ]
        return {'ok': True, 'installed': installed}
    except (ValueError, OSError) as error:
        raise HTTPException(400, str(error)) from error


@router.post('/world-packs/import')
def import_world_pack(body: WorldPackImport):
    from .. import world_packs
    try:
        pointer = world_packs.install_pack(paths.NERV_HOME, body.source)
        return {'ok': True, 'installed': pointer}
    except (ValueError, OSError) as error:
        raise HTTPException(400, str(error)) from error


@router.delete('/world-packs/{pack_id}')
def remove_world_pack(pack_id: str):
    from .. import world_packs
    try:
        return world_packs.remove_pack(paths.NERV_HOME, pack_id)
    except (ValueError, OSError) as error:
        raise HTTPException(400, str(error)) from error


@router.get('/asset-catalog')
def asset_catalog():
    from ..asset_catalog import entries
    from ..installation import read_manifest
    try:
        manifest, _ = read_manifest()
        return {'assets': entries(manifest)}
    except (ValueError, OSError) as error:
        raise HTTPException(400, str(error)) from error


@router.post('/asset-catalog/install')
def install_asset(body: AssetInstall):
    from .module_jobs import start_asset
    try:
        return start_asset(body.id, body.version)
    except (ValueError, OSError) as error:
        raise HTTPException(400, str(error)) from error


@router.post('/assets/import')
def import_asset(body: AssetOperation):
    try:
        return store().import_asset(body.source)
    except (ValueError, OSError) as error:
        raise HTTPException(400, str(error)) from error


@router.post('/assets/{key}/{operation}')
def operate(key: str, operation: str, body: AssetOperation):
    try:
        library = store()
        if operation in ('remove', 'restore'):
            return library.remove(key, restore=operation == 'restore')
        if operation == 'clone':
            return library.clone(key, body.name or None)
        if operation == 'save':
            return library.save(key)
        if operation == 'verify':
            _, result = library.resolve(key, body.revision)
            return result
        if operation == 'check':
            from ..asset_runtime import check
            from .registry import Registry
            return check(paths.NERV_HOME, key, body.revision, Registry().bodies)
        if operation == 'export':
            return library.export(key, body.destination, body.revision)
        if operation == 'inspect':
            return library.read(key)
        raise ValueError('Unknown asset operation')
    except (ValueError, OSError) as error:
        raise HTTPException(400, str(error)) from error
