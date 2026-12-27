"""Extract known job details and preserve static reference images during execution."""
import copy
import base64
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import shutil
import sys
import uuid

import folder_paths
from PIL import Image, ImageOps


def describe_prompt(prompt):
    result = {'prompts': [], 'models': [], 'loras': [], 'seeds': [], 'references': [], 'warnings': []}
    for node_id, node in (prompt or {}).items():
        if not isinstance(node, dict) or not isinstance(node.get('inputs'), dict):
            continue
        kind = node.get('class_type', '')
        inputs = node['inputs']
        for key, value in inputs.items():
            if isinstance(value, list):
                continue
            if key in ('manual_prompt', 'text', 'prompt_text', 'positive_prompt') and isinstance(value, str) and value.strip():
                result['prompts'].append({'node': str(node_id), 'field': key, 'value': value})
            if key in ('diffusion_model', 'ckpt_name', 'unet_name', 'model_name') and isinstance(value, str) and value not in ('', 'Auto', '[None]'):
                result['models'].append(value)
            if key in ('seed', 'seed_value', 'noise_seed') and isinstance(value, (int, float)):
                result['seeds'].append({'node': str(node_id), 'value': value, 'random': value == -1})
        if kind == 'SOLoaderCoreEngineStudio':
            if inputs.get('main_enabled') and inputs.get('main_lora'):
                result['loras'].append({'name': inputs['main_lora'], 'strength': inputs.get('main_strength')})
            try:
                stack = json.loads(inputs.get('secondary_lora_stack') or '[]')
                for entry in stack:
                    if isinstance(entry, dict) and entry.get('on') and entry.get('lora'):
                        result['loras'].append({'name': entry['lora'], 'strength': entry.get('strength')})
            except (TypeError, ValueError):
                result['warnings'].append('Could not read the SickOllie LoRA stack.')
        elif 'LoraLoader' in kind and isinstance(inputs.get('lora_name'), str):
            result['loras'].append({'name': inputs['lora_name'], 'strength': inputs.get('strength_model')})
        if kind == 'LoadImage' and isinstance(inputs.get('image'), str):
            result['references'].append({'node': str(node_id), 'field': 'image', 'path': inputs['image']})
        elif kind == 'SOSIdentityEditStudio':
            for field in ('reference', 'scene_reference'):
                linked = 'reference_image' if field == 'reference' else 'scene_image'
                if isinstance(inputs.get(linked), list):
                    result['warnings'].append(f'{linked} is linked; the file reference is overridden at execution.')
                elif isinstance(inputs.get(field), str) and inputs[field]:
                    result['references'].append({'node': str(node_id), 'field': field, 'path': inputs[field]})
    return result


def snapshot_references(prompt, prompt_id):
    """Copy known inputs into Comfy's input root and return a new executable graph.

    Unknown linked/generated inputs cannot be snapshotted and must not be silently
    represented as preserved. Copies are named with UUIDs and never overwrite inputs.
    """
    graph = copy.deepcopy(prompt)
    details = describe_prompt(prompt)
    root = Path(folder_paths.get_input_directory()).resolve()
    files = []
    for ref in details['references']:
        node = graph[ref['node']]
        dest = None
        try:
            if node.get('class_type') == 'LoadImage':
                source = Path(folder_paths.get_annotated_filepath(ref['path'])).resolve(strict=True)
                allowed = [Path(fn()).resolve() for fn in (folder_paths.get_input_directory, folder_paths.get_output_directory, folder_paths.get_temp_directory)]
                if not any(source.is_relative_to(boundary) for boundary in allowed):
                    raise ValueError('reference is outside ComfyUI input, output, and temp folders')
            else:
                import nodes
                cls = nodes.NODE_CLASS_MAPPINGS['SOSIdentityEditStudio']
                source = Path(sys.modules[cls.__module__].reference_path(ref['path'])).resolve(strict=True)
            if not source.is_file():
                raise ValueError('reference is not a file')
            suffix = source.suffix.lower()
            name = f'pqueue-snapshot-{uuid.uuid4().hex}{suffix}'
            dest = root / name
            shutil.copyfile(source, dest)
            with dest.open('rb') as stream:
                digest = hashlib.file_digest(stream, 'sha256').hexdigest()
            ref.update({'snapshot': name, 'sha256': digest, 'preserved': True})
            files.append(name)
            try:
                with Image.open(dest) as image:
                    image = ImageOps.exif_transpose(image).convert('RGB')
                    image.thumbnail((160, 160))
                    out = BytesIO()
                    image.save(out, 'WEBP', quality=70)
                    ref['thumbnail'] = 'data:image/webp;base64,' + base64.b64encode(out.getvalue()).decode('ascii')
            except Exception:
                details['warnings'].append(f"Thumbnail unavailable for {ref['path']}.")
            node['inputs'][ref['field']] = name if node.get('class_type') == 'LoadImage' else 'input/' + name
        except Exception as error:
            if dest is not None and dest.name not in files:
                try:
                    dest.unlink(missing_ok=True)
                except OSError:
                    pass
            ref['preserved'] = False
            details['warnings'].append(f"Reference {ref['path']} could not be preserved: {error}")
    return graph, details, files


def remove_snapshots(names):
    root = Path(folder_paths.get_input_directory()).resolve()
    for name in names or []:
        if not isinstance(name, str) or not name.startswith('pqueue-snapshot-') or Path(name).name != name:
            continue
        try:
            (root / name).unlink(missing_ok=True)
        except OSError:
            pass


def resolved_details(outputs):
    resolved = []
    for node_id, value in (outputs or {}).items():
        if not isinstance(value, dict):
            continue
        infos = value.get('generation_info') or []
        if not isinstance(infos, list):
            infos = [infos]
        for info in infos:
            try:
                parsed = json.loads(info) if isinstance(info, str) else info
                if isinstance(parsed, dict):
                    resolved.append({'node': str(node_id), 'generation_info': parsed})
            except (TypeError, ValueError):
                continue
    return resolved


def reference_warnings(details, graph):
    warnings = []
    for ref in details.get('references') or []:
        path = ref.get('path', '')
        try:
            node = graph.get(str(ref.get('node')), {})
            if node.get('class_type') == 'LoadImage':
                source = Path(folder_paths.get_annotated_filepath(path)).resolve(strict=True)
                roots = [Path(fn()).resolve() for fn in (folder_paths.get_input_directory, folder_paths.get_output_directory, folder_paths.get_temp_directory)]
                if not any(source.is_relative_to(root) for root in roots):
                    raise ValueError('outside ComfyUI input, output, and temp folders')
            elif node.get('class_type') == 'SOSIdentityEditStudio':
                import nodes
                cls = nodes.NODE_CLASS_MAPPINGS['SOSIdentityEditStudio']
                source = Path(sys.modules[cls.__module__].reference_path(path)).resolve(strict=True)
            else:
                raise ValueError('unsupported reference loader')
            if not ref.get('sha256'):
                warnings.append(f'Reference could not be compared with the original: {path}')
                continue
            with source.open('rb') as stream:
                digest = hashlib.file_digest(stream, 'sha256').hexdigest()
            if digest != ref['sha256']:
                warnings.append(f'Reference has changed since the original job: {path}')
        except Exception:
            warnings.append(f'Reference is missing or unavailable: {path}')
    return warnings
