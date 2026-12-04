"""Local opt-in binding for the portable ST133 runtime; never device discovery."""
import copy
import hashlib
import json
import os
from pathlib import Path
import re

from app.devices.winusb_evidence import read_receipt
from app.devices.winusb_recipe import WIRE_MAX_EXPOSURE_US

PORTABLE_MANIFEST = Path(__file__).with_name('winusb_portable_runtime.json')
TEMPERATURE_MANIFEST = Path(__file__).with_name('winusb_temperature_runtime.json')
LONG_EXPOSURE_MANIFEST = Path(__file__).with_name('winusb_long_exposure_runtime.json')
MICROSECOND_MANIFEST = Path(__file__).with_name('winusb_microsecond_runtime.json')
SETPOINT_MANIFEST = Path(__file__).with_name('winusb_setpoint_runtime.json')
INSTANCE_ENV = 'SPECTRALSWEEP_ST133_INSTANCE'
INTERFACE_GUID = '{42D96BC8-048E-4A31-BD2E-16903596F637}'


def normalize_instance(value):
    if not isinstance(value, str) or not re.fullmatch(
            r'USB\\VID_0BD7&PID_A010\\[A-Z0-9&_.-]{1,200}', value, re.ASCII | re.IGNORECASE):
        raise ValueError('An exact ST133 A010 USB instance is required; PIXIS and wildcards are rejected')
    return value.upper()


def _portable_releases():
    return {'v6': (PORTABLE_MANIFEST, 'runtime-v6-portable'),
            'v7': (TEMPERATURE_MANIFEST, 'runtime-v7-temperature'),
            'v8': (LONG_EXPOSURE_MANIFEST, 'runtime-v8-long-exposure'),
            'v9': (MICROSECOND_MANIFEST, 'runtime-v9-microseconds'),
            'v10': (SETPOINT_MANIFEST, 'runtime-v10-setpoint')}


def portable_release(version='v6'):
    releases = _portable_releases()
    if version not in releases:
        raise ValueError('Unknown portable runtime version')
    manifest, directory = releases[version]
    data = json.loads(manifest.read_text(encoding='utf-8'))
    if (type(data.get('binding_protocol')) is not int or data['binding_protocol'] != 1
            or data.get('runtime_directory') != directory):
        raise RuntimeError('Unsupported portable runtime manifest')
    if version in ('v7', 'v8', 'v9', 'v10') and (type(data.get('temperature_protocol')) is not int or data['temperature_protocol'] != 1):
        raise RuntimeError('Unsupported temperature protocol in portable runtime manifest')
    if version == 'v8' and (type(data.get('long_exposure_protocol')) is not int or
            (data['long_exposure_protocol'], data.get('exposure_min_ms'), data.get('exposure_max_ms')) != (1, 10, 5000)):
        raise RuntimeError('Unsupported long-exposure runtime limits')
    if version in ('v9', 'v10'):
        minimum, maximum, step = (data.get(key) for key in
                                   ('exposure_min_us', 'exposure_max_us', 'exposure_step_us'))
        if (any(type(value) is not int for value in
                (data.get('long_exposure_protocol'), data.get('recipe_protocol'), data.get('gain_protocol'),
                 minimum, maximum, step))
                or data['long_exposure_protocol'] != 2 or data['recipe_protocol'] != 1 or data['gain_protocol'] != 1
                or not 1 <= minimum <= 100_000 <= maximum <= WIRE_MAX_EXPOSURE_US or step != 1):
            raise RuntimeError('Unsupported microsecond runtime limits')
    # v10 programs the factory cooling target once per session. Earlier
    # releases never write it, so the key must be absent there.
    setpoint = (data.get('setpoint_protocol'), data.get('setpoint_c'))
    if version == 'v10':
        if type(setpoint[0]) is not int or setpoint[0] != 1 or type(setpoint[1]) is not float or setpoint[1] != -100.0:
            raise RuntimeError('Unsupported cooling setpoint in portable runtime manifest')
    elif setpoint != (None, None):
        raise RuntimeError('Unexpected cooling setpoint in portable runtime manifest')
    return data


def portable_manifest_bytes(version='v6'):
    # Git may check out the same JSON with LF or CRLF on another computer.
    # Bind its content, retaining every key and runtime hash, not formatting.
    return _manifest_bytes(portable_release(version))


def _manifest_bytes(data):
    return json.dumps(data, sort_keys=True, separators=(',', ':'),
                      allow_nan=False, ensure_ascii=True).encode('ascii')


def manifest_fingerprint(version='v6'):
    return hashlib.sha256(portable_manifest_bytes(version)).hexdigest()


def _binding_path(state_dir):
    path = Path(state_dir).absolute() / 'device-binding.json'
    if path.resolve() != path or any(
            p.is_symlink() or (hasattr(p, 'is_junction') and p.is_junction())
            for p in (path, *path.parents)):
        raise RuntimeError('Device binding path is redirected')
    return path


def select_release(state_dir, fallback):
    path = _binding_path(state_dir)
    if not path.exists():
        return copy.deepcopy(fallback)
    try:
        binding = read_receipt(path)
        if (set(binding) != {'schema_version', 'device_instance', 'manifest_sha256'}
                or type(binding['schema_version']) is not int or binding['schema_version'] != 1):
            raise ValueError('unsupported binding schema')
        instance = normalize_instance(binding['device_instance'])
        for version, (manifest, _) in _portable_releases().items():
            try:
                candidate = _manifest_bytes(json.loads(manifest.read_text(encoding='utf-8')))
            except (OSError, ValueError):
                continue
            if binding['manifest_sha256'] == hashlib.sha256(candidate).hexdigest():
                release = portable_release(version)
                if hashlib.sha256(_manifest_bytes(release)).hexdigest() != binding['manifest_sha256']:
                    raise RuntimeError('Selected runtime manifest changed while it was being read')
                release['device_instance'] = instance
                return release
        raise RuntimeError('Device binding manifest changed; review and enroll this installation again')
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise RuntimeError('Invalid device binding; no fallback camera will be opened') from exc


def save_binding(state_dir, instance, version='v6'):
    """Publish a binding after the installer has verified runtime and PnP state.

    Existing different bindings and unresolved capture ownership are retained.
    This function does not enumerate/open hardware or change a driver.
    """
    instance = normalize_instance(instance)
    path = _binding_path(state_dir)
    if (path.parent / 'active.json').exists():
        raise RuntimeError('Capture owner is active or unresolved; binding unchanged')
    value = {'schema_version': 1, 'device_instance': instance,
             'manifest_sha256': manifest_fingerprint(version)}
    if path.exists():
        if read_receipt(path) != value:
            raise RuntimeError('A different binding already exists; keep it and review the device change')
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    # Exclusive creation never overwrites another installer. A partial record
    # after interruption fails closed instead of reverting to the old camera.
    with path.open('x', encoding='utf-8') as stream:
        json.dump(value, stream, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    return path
