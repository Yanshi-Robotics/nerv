"""Package reviewed MJCF scenes and official World Packs v2 with declared licenses.

Includes are expanded without serializing floating-point values through the engine.
Referenced bytes are copied, then the compiled models are compared.
"""
from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
from pathlib import Path
import shutil
import sys
import tempfile
import xml.etree.ElementTree as ET
import zipfile

import yaml


def pack(root, recipe, destination):
    import mujoco
    import numpy as np
    from nerv.asset_store import FILE_ATTRIBUTES, MANIFEST, relative, validate
    from nerv.install_downloads import digest

    root, destination = Path(root).resolve(strict=True), Path(destination).absolute()
    entry = root / str(relative(recipe['source']))
    if not entry.resolve().is_relative_to(root):
        raise ValueError('Scene source must belong to its declared source root')
    if destination.exists():
        raise ValueError('Choose a new package destination')
    declarations = recipe['licenses']
    sources = {}

    def evidence(path):
        path = path.resolve(strict=True)
        if not path.is_relative_to(root):
            raise ValueError('Scene dependency escapes the source root')
        name = path.relative_to(root).as_posix()
        matches = [v for v in declarations if any(fnmatch.fnmatchcase(name, pattern) for pattern in v['files'])]
        if len(matches) != 1:
            raise ValueError('Each source file needs one license declaration: ' + name)
        declaration = matches[0]
        if not isinstance(declaration.get('license'), str) or not declaration['license']:
            raise ValueError('Missing source license: ' + name)
        sources[name] = {'sha256': digest(path), 'license': declaration['license']}
        if declaration.get('source'):
            sources[name]['source'] = declaration['source']
        return path

    seen = set()

    def inspect_xml(path):
        path = evidence(path)
        if path in seen:
            raise ValueError('Duplicate or recursive XML include')
        seen.add(path)
        raw = path.read_bytes()
        if b'<!DOCTYPE' in raw.upper() or b'<!ENTITY' in raw.upper():
            raise ValueError('External XML declarations are not supported')
        document = ET.fromstring(raw)
        for node in document.iter():
            if node.tag in ('plugin', 'extension'):
                raise ValueError('Native plugins are not supported by data packages')
        for parent in list(document.iter()):
            for node in list(parent):
                if node.tag == 'include':
                    included = inspect_xml(path.parent / node.attrib['file'])
                    offset = list(parent).index(node)
                    parent.remove(node)
                    for index, child in enumerate(list(included)):
                        parent.insert(offset + index, child)
        return document

    tree = inspect_xml(entry)
    spec = mujoco.MjSpec.from_file(str(entry))
    original = spec.compile()
    if any(node.tag in ('plugin', 'extension', 'include') for node in tree.iter()):
        raise ValueError('Export must be flattened and cannot load native plugins')
    dirs = {'meshdir': spec.meshdir, 'texturedir': spec.texturedir}
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix='.scene-') as temporary:
        stage = Path(temporary)
        for node in tree.iter():
            for attribute in FILE_ATTRIBUTES:
                value = node.get(attribute)
                if not value:
                    continue
                directory = dirs['meshdir'] if node.tag == 'mesh' else dirs['texturedir'] if node.tag == 'texture' else ''
                source = evidence(entry.parent / directory / value)
                target = stage / 'resources' / digest(source) / source.name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, target)
                node.set(attribute, target.relative_to(stage).as_posix())
        for compiler in tree.iter('compiler'):
            for key in ('meshdir', 'texturedir', 'assetdir'):
                compiler.attrib.pop(key, None)
            compiler.set('strippath', 'false')
        tree_path = stage / 'scene.xml'
        ET.ElementTree(tree).write(tree_path, encoding='utf-8', xml_declaration=True)
        for declaration in declarations:
            notice = root / str(relative(declaration['notice']))
            if not notice.resolve(strict=True).is_relative_to(root):
                raise ValueError('License notice escapes the source root')
            content = notice.read_bytes()
            # Different authors can use the same license. Preserve each notice.
            identity = hashlib.sha256(declaration['license'].encode() + b'\0' + content).hexdigest()
            target = stage / 'licenses' / (identity + '.txt')
            target.parent.mkdir(exist_ok=True)
            if target.exists() and target.read_bytes() != content:
                raise ValueError('Conflicting license notices')
            target.write_bytes(content)
        manifest = {**recipe['manifest'], 'schema': 1, 'engine': 'mujoco', 'entry': 'scene.xml'}
        (stage / MANIFEST).write_text(json.dumps(manifest, indent=2) + '\n')
        (stage / 'sources.json').write_text(json.dumps(sources, indent=2) + '\n')
        checked = validate(stage)
        restored = mujoco.MjModel.from_xml_path(str(tree_path))
        # Compare the compiled physics, not only dimensions or file existence.
        fields = ('nq', 'nv', 'nu', 'nbody', 'ngeom', 'nmesh', 'ntex')
        if any(getattr(original, key) != getattr(restored, key) for key in fields):
            raise ValueError('Packaged model dimensions differ from the source')
        for key in ('body_mass', 'body_inertia', 'body_pos', 'body_quat', 'geom_pos', 'geom_quat',
                    'geom_size', 'jnt_range', 'actuator_ctrlrange', 'qpos0'):
            if not np.allclose(getattr(original, key), getattr(restored, key), rtol=1e-6, atol=1e-8):
                raise ValueError('Packaged model changed: ' + key)
        with destination.open('xb') as output, zipfile.ZipFile(output, 'w', zipfile.ZIP_DEFLATED) as bundle:
            for name in sorted(checked['files']):
                info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
                info.compress_type = zipfile.ZIP_DEFLATED
                info.external_attr = 0o100644 << 16
                bundle.writestr(info, (stage / name).read_bytes())
    return {'path': str(destination), 'sha256': digest(destination), 'bytes': destination.stat().st_size,
            'revision': checked['revision'], 'model_dimensions': {key: getattr(restored, key) for key in fields},
            'validation': {'files': 'passed', 'model_load': 'passed', 'compiled_physics': 'passed',
                           'rendering': 'not_checked', 'task': 'not_checked'}}


def _flatten_arena_to_stage(root: Path, entry: Path, stage: Path, out_rel: str, digest_fn):
    """Flatten one MJCF arena into ``stage / out_rel``, copying referenced resources into ``resources/<sha>/``."""
    import mujoco
    import numpy as np
    from nerv.asset_store import FILE_ATTRIBUTES

    seen = set()

    def inspect_xml(path: Path):
        path = path.resolve(strict=True)
        if not path.is_relative_to(root):
            raise ValueError(f'Scene dependency escapes source root: {path}')
        if path in seen:
            raise ValueError('Duplicate or recursive XML include')
        seen.add(path)
        raw = path.read_bytes()
        if b'<!DOCTYPE' in raw.upper() or b'<!ENTITY' in raw.upper():
            raise ValueError('External XML declarations are not supported')
        document = ET.fromstring(raw)
        for node in document.iter():
            if node.tag in ('plugin', 'extension'):
                raise ValueError('Native plugins are not supported by World Packs')
        for parent in list(document.iter()):
            for node in list(parent):
                if node.tag == 'include':
                    included = inspect_xml(path.parent / node.attrib['file'])
                    offset = list(parent).index(node)
                    parent.remove(node)
                    for index, child in enumerate(list(included)):
                        parent.insert(offset + index, child)
        return document

    tree = inspect_xml(entry)
    spec = mujoco.MjSpec.from_file(str(entry))
    original = spec.compile()
    dirs = {'meshdir': spec.meshdir, 'texturedir': spec.texturedir}

    out_path = stage / out_rel
    out_path.parent.mkdir(parents=True, exist_ok=True)
    for node in tree.iter():
        for attribute in FILE_ATTRIBUTES:
            value = node.get(attribute)
            if not value:
                continue
            directory = dirs['meshdir'] if node.tag == 'mesh' else dirs['texturedir'] if node.tag == 'texture' else ''
            source = (entry.parent / directory / value).resolve(strict=True)
            if not source.is_relative_to(root):
                raise ValueError(f'Referenced asset escapes source root: {source}')
            target = stage / 'resources' / digest_fn(source) / source.name
            target.parent.mkdir(parents=True, exist_ok=True)
            if not target.exists():
                shutil.copyfile(source, target)
            # Store path relative to the arena XML's parent directory.
            rel_ref = Path(*(['..'] * (len(Path(out_rel).parts) - 1))) / target.relative_to(stage)
            node.set(attribute, rel_ref.as_posix())
    for compiler in tree.iter('compiler'):
        for key in ('meshdir', 'texturedir', 'assetdir'):
            compiler.attrib.pop(key, None)
        compiler.set('strippath', 'false')
    ET.ElementTree(tree).write(out_path, encoding='utf-8', xml_declaration=True)

    restored = mujoco.MjModel.from_xml_path(str(out_path))
    fields = ('nq', 'nv', 'nu', 'nbody', 'ngeom', 'nmesh', 'ntex')
    if any(getattr(original, key) != getattr(restored, key) for key in fields):
        raise ValueError(f'Packaged arena {out_rel} dimensions differ from source')
    for key in ('body_mass', 'body_inertia', 'body_pos', 'body_quat', 'geom_pos', 'geom_quat',
                'geom_size', 'jnt_range', 'actuator_ctrlrange', 'qpos0'):
        if not np.allclose(getattr(original, key), getattr(restored, key), rtol=1e-6, atol=1e-8):
            raise ValueError(f'Packaged arena {out_rel} physics changed: {key}')
    return {key: int(getattr(restored, key)) for key in fields}


def pack_world_pack(root: Path, recipe: dict, destination: Path, *, repo_root: Path | None = None) -> dict:
    """Package a pure-data World Pack v2 archive (zero .py files, aux_models, media, full metadata)."""
    from nerv.install_downloads import digest
    from nerv.world_packs import PACK_MANIFEST, PACK_SCHEMA, validate_pack_dir, validate_pack_id

    root = Path(root).resolve(strict=True)
    repo = Path(repo_root).resolve() if repo_root else root.parent
    destination = Path(destination).absolute()
    if destination.exists():
        raise ValueError(f'Choose a new destination (already exists): {destination}')

    world_id = validate_pack_id(recipe['id'])
    version = str(recipe.get('version') or '1.0.0')
    world_dir = root / world_id
    world_yaml_path = world_dir / 'world.yaml'
    if not world_yaml_path.is_file():
        raise ValueError(f'World descriptor missing: {world_yaml_path}')
    raw_world = yaml.safe_load(world_yaml_path.read_text(encoding='utf-8')) or {}

    destination.parent.mkdir(parents=True, exist_ok=True)
    arena_dims = {}
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix=f'.worldpack-{world_id}-') as temporary:
        stage = Path(temporary)

        # 1. Flatten and verify every supported arena XML.
        packaged_supports = {}
        for body_name, arena_rel in (recipe.get('supports') or raw_world.get('supports') or {}).items():
            src_arena = (root / arena_rel).resolve(strict=True)
            out_rel = f'arenas/{body_name}.xml'
            arena_dims[body_name] = _flatten_arena_to_stage(root, src_arena, stage, out_rel, digest)
            packaged_supports[body_name] = out_rel

        # 2. Copy auxiliary verbatim models (e.g. robots/g1/g1.xml + meshes/** for G1 balance.py SHA-256).
        for aux in recipe.get('aux_models', []):
            pattern = aux['glob'] if isinstance(aux, dict) else str(aux)
            glob_pattern = f'{pattern}/*' if pattern.endswith('/**') else pattern
            expected_hashes = (aux.get('expected_sha256') or {}) if isinstance(aux, dict) else {}
            matched = sorted(p for p in root.glob(glob_pattern) if p.is_file() and not p.is_symlink())
            if not matched:
                raise ValueError(f'aux_models pattern matched no files: {pattern}')
            for src_file in matched:
                rel = src_file.relative_to(root).as_posix()
                if rel in expected_hashes and digest(src_file) != expected_hashes[rel]:
                    raise ValueError(f'aux_model checksum mismatch for {rel}')
                dst = stage / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(src_file, dst)

        # 3. Copy pure-data configuration/model files (e.g. tabletop-workbench config.json/objects.json + robots/so101/**).
        for entry in recipe.get('data_files', []):
            src_pattern = entry['src']
            glob_pattern = f'{src_pattern}/*' if src_pattern.endswith('/**') else src_pattern
            dst_prefix = entry.get('dst', '')
            matched = sorted(p for p in root.glob(glob_pattern) if p.is_file() and not p.is_symlink())
            if not matched:
                raise ValueError(f'data_files pattern matched no files: {src_pattern}')
            for src_file in matched:
                if src_file.suffix.lower() == '.py':
                    continue
                if dst_prefix:
                    rel = (Path(dst_prefix) / src_file.name).as_posix() if len(matched) == 1 and not dst_prefix.endswith('/') else (Path(dst_prefix) / src_file.name).as_posix()
                else:
                    rel = src_file.relative_to(root).as_posix()
                dst = stage / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(src_file, dst)

        # 4. Copy media files (cover.webp, preset-*.webp) into media/.
        for media_src in recipe.get('media', []):
            src_path = Path(media_src)
            if not src_path.is_absolute():
                candidate = repo / src_path
                if not candidate.is_file():
                    candidate = root / src_path
                src_path = candidate
            if not src_path.is_file():
                raise ValueError(f'Media asset missing: {media_src}')
            dst = stage / 'media' / src_path.name
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src_path, dst)

        # 5. Copy license notices.
        for lic in recipe.get('licenses', []):
            notice = root / lic['notice']
            if not notice.is_file():
                notice = repo / lic['notice']
            if not notice.is_file():
                raise ValueError(f'License notice missing: {lic["notice"]}')
            content = notice.read_bytes()
            identity = hashlib.sha256(lic['license'].encode() + b'\0' + content).hexdigest()[:16]
            dst = stage / 'licenses' / f'{lic["license"].replace("/", "_")}-{identity}.txt'
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(content)

        # 6. Emit normalized pure-data world.yaml (JSON subset) and guidance.md.
        world_doc = dict(raw_world)
        world_doc['name'] = world_id
        world_doc['assets_root'] = '.'
        world_doc['supports'] = packaged_supports
        if recipe.get('scene_profile'):
            world_doc['scene_profile'] = recipe['scene_profile']
        if recipe.get('required_capabilities'):
            world_doc['required_capabilities'] = list(recipe['required_capabilities'])
        if recipe.get('builder_override') and isinstance(world_doc.get('configuration'), dict):
            cfg = dict(world_doc['configuration'])
            builder = dict(cfg.get('builder') or {})
            builder.update(recipe['builder_override'])
            builder['source_files'] = [
                sf for sf in builder.get('source_files', [])
                if not str(sf).endswith('.py')
            ]
            cfg['builder'] = builder
            world_doc['configuration'] = cfg
        # Remove checkout-local unbundled explore path unless explore files were packaged.
        if world_doc.get('explore') and not (stage / world_doc['explore']).is_file():
            world_doc.pop('explore', None)
        (stage / 'world.yaml').write_text(json.dumps(world_doc, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')

        guidance_path = world_dir / 'guidance.md'
        if guidance_path.is_file():
            shutil.copyfile(guidance_path, stage / 'guidance.md')

        # 7. Compute deterministic manifest and verify zero-code / hash integrity.
        files_map = {}
        rev_hasher = hashlib.sha256()
        for item in sorted(p for p in stage.rglob('*') if p.is_file()):
            rel = item.relative_to(stage).as_posix()
            sha = digest(item)
            files_map[rel] = {'sha256': sha, 'bytes': item.stat().st_size}
            rev_hasher.update(rel.encode('utf-8') + b'\0' + sha.encode('ascii') + b'\n')
        revision = rev_hasher.hexdigest()

        pack_manifest = {
            'schema': PACK_SCHEMA,
            'id': world_id,
            'version': version,
            'revision': revision,
            'engine': world_doc.get('engine', 'mujoco'),
            'scene_profile': world_doc.get('scene_profile', world_id),
            'required_capabilities': world_doc.get('required_capabilities', ['sim:mujoco']),
            'supports': sorted(packaged_supports),
            'files': files_map,
        }
        (stage / PACK_MANIFEST).write_text(json.dumps(pack_manifest, indent=2) + '\n', encoding='utf-8')
        validate_pack_dir(stage)

        # 8. Emit deterministic zip archive.
        with destination.open('xb') as output, zipfile.ZipFile(output, 'w', zipfile.ZIP_DEFLATED) as bundle:
            for rel in sorted([*files_map, PACK_MANIFEST]):
                info = zipfile.ZipInfo(rel, date_time=(1980, 1, 1, 0, 0, 0))
                info.compress_type = zipfile.ZIP_DEFLATED
                info.external_attr = 0o100644 << 16
                bundle.writestr(info, (stage / rel).read_bytes())

    return {
        'id': world_id,
        'version': version,
        'path': str(destination),
        'sha256': digest(destination),
        'bytes': destination.stat().st_size,
        'revision': revision,
        'files_count': len(files_map),
        'arenas': arena_dims,
    }


if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--recipe', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--format', choices=['asset', 'world-pack'], default='asset')
    args = parser.parse_args()
    recipe_doc = json.loads(args.recipe.read_text(encoding='utf-8'))
    if args.format == 'world-pack':
        print(json.dumps(pack_world_pack(args.root, recipe_doc, args.output), indent=2))
    else:
        print(json.dumps(pack(args.root, recipe_doc, args.output), indent=2))
