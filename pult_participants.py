"""Versioned, data-only participant registry shared by PC and future runners.

No model calls or config writes on import. A manifest narrows permission; it never
grants project access. Public readiness is a producer observation, not authority.
"""
from __future__ import annotations

import argparse
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import socket
import subprocess
import sys
import time

VERSION = 'participants-1'
COMPONENTS = ('cli', 'auth', 'guard', 'memory', 'mcp', 'quota', 'delivery')
STATUSES = ('detected', 'configured', 'unverified', 'unavailable', 'stale', 'failed', 'verified')
PUBLIC_STATUSES = tuple(x for x in STATUSES if x != 'verified') + ('reported_verified',)
REQUIREMENTS = {'read': ('cli', 'auth', 'memory'), 'review': ('cli', 'auth', 'memory'),
                'write': ('cli', 'auth', 'guard', 'memory'),
                'delivery': ('cli', 'auth', 'guard', 'memory', 'delivery'),
                'mcp': ('cli', 'auth', 'guard', 'memory', 'mcp')}
ADAPTERS = {
    'codex': {'config': 'codex_existing', 'guard': 'codex_native_v1', 'memory': 'codex_sync_v1', 'mcp': 'codex_mcp_v1', 'quota': 'codex_usage_v1', 'delivery': 'codex_guarded_v1'},
    'cc': {'config': 'claude_existing', 'guard': 'claude_native_v1', 'memory': 'claude_shared_v1', 'mcp': 'json_mcp_v1', 'quota': 'claude_stream_cache_v1', 'delivery': None},
    'kimi': {'config': 'kimi_toml', 'guard': 'shared_guards_v1', 'memory': 'shared_memory_v1', 'mcp': 'json_mcp_v1', 'quota': 'kimi_usage_v1', 'delivery': 'kimi_guarded_v1'},
    'qwen': {'config': 'qwen_json', 'guard': 'shared_guards_v1', 'memory': 'shared_memory_v1', 'mcp': 'json_mcp_v1', 'quota': 'qwen_visible_v1', 'delivery': None},
    'droid': {'config': 'factory_json', 'guard': 'shared_guards_v1', 'memory': 'shared_memory_v1', 'mcp': 'json_mcp_v1', 'quota': 'factory_limits_v1', 'delivery': None},
    'gemini': {'config': 'gemini_json', 'guard': 'shared_guards_v1', 'memory': 'shared_memory_v1', 'mcp': 'json_mcp_v1', 'quota': None, 'delivery': None},
    'antigravity': {'config': 'antigravity_json', 'guard': 'shared_guards_v1', 'memory': 'agy_hooks_v1', 'mcp': 'json_mcp_v1', 'quota': None, 'delivery': 'antigravity_acp_v1'},
    'alice': dict.fromkeys(('config', 'guard', 'memory', 'mcp', 'quota', 'delivery')),
    'copilot': dict.fromkeys(('config', 'guard', 'memory', 'mcp', 'quota', 'delivery')),
}
NATIVE_FILES = {
    'codex': ('.codex/config.toml', '.codex/hooks.json', '.codex/AGENTS.md'),
    'cc': ('.claude/settings.json', '.claude/CLAUDE.md'),
    'kimi': ('.kimi-code/config.toml', '.kimi-code/mcp.json', '.kimi-code/AGENTS.md'),
    'qwen': ('.qwen/settings.json', '.qwen/QWEN.md'),
    'droid': ('.factory/hooks.json', '.factory/mcp.json', '.factory/AGENTS.md'),
    'gemini': ('.gemini/settings.json', '.gemini/GEMINI.md'),
    'antigravity': ('.gemini/config/hooks.json',), 'alice': (), 'copilot': (),
}


class RegistryError(ValueError):
    pass


def sha(data):
    return hashlib.sha256(data).hexdigest()


def decode_json(raw):
    # Reject duplicate keys rather than silently accepting the last value.
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise RegistryError('Duplicate JSON key: ' + key)
            result[key] = value
        return result
    if len(raw) > 1_000_000:
        raise RegistryError('JSON input exceeds one megabyte')
    def nonfinite(value):
        raise RegistryError('Non-finite JSON number: ' + value)
    return json.loads(raw.decode('utf-8-sig'), object_pairs_hook=pairs, parse_constant=nonfinite)


def load_json(path):
    return decode_json(Path(path).read_bytes())


def default_directory():
    bundled = Path(__file__).with_name('participants')
    local = Path(__file__).resolve().parent.parent / 'claude-setup/orchestra/participants'
    return bundled if bundled.is_dir() else local


def validate_schema(value, schema, path='$'):
    """Validate the deliberately small published JSON Schema vocabulary, fail closed."""
    types = {'object': dict, 'array': list, 'string': str, 'integer': int, 'boolean': bool, 'null': type(None)}
    expected = schema.get('type')
    if expected:
        names = expected if isinstance(expected, list) else [expected]
        if not any(isinstance(value, types[n]) and not (n == 'integer' and isinstance(value, bool)) for n in names):
            raise RegistryError(path + ': invalid type')
    if 'enum' in schema and (value not in schema['enum'] or isinstance(value, bool) and schema.get('type') == 'integer'):
        raise RegistryError(path + ': unsupported value')
    if isinstance(value, str):
        if not schema.get('minLength', 0) <= len(value) <= schema.get('maxLength', 100000):
            raise RegistryError(path + ': invalid string length')
        if 'pattern' in schema and not re.fullmatch(schema['pattern'], value):
            raise RegistryError(path + ': invalid string')
    if isinstance(value, dict):
        missing = set(schema.get('required', ())) - value.keys()
        if missing:
            raise RegistryError(path + ': missing ' + ', '.join(sorted(missing)))
        props = schema.get('properties', {})
        extra = schema.get('additionalProperties', True)
        for key, item in value.items():
            if key in props:
                validate_schema(item, props[key], path + '.' + key)
            elif extra is False:
                raise RegistryError(path + ': unknown field ' + key)
            elif isinstance(extra, dict):
                validate_schema(item, extra, path + '.' + key)
    if isinstance(value, list):
        if not schema.get('minItems', 0) <= len(value) <= schema.get('maxItems', 10000):
            raise RegistryError(path + ': invalid array size')
        if schema.get('uniqueItems') and len({json.dumps(v, sort_keys=True) for v in value}) != len(value):
            raise RegistryError(path + ': duplicate entries')
        for i, item in enumerate(value):
            validate_schema(item, schema.get('items', {}), path + '[' + str(i) + ']')


class Registry:
    def __init__(self, directory=None):
        self.directory = Path(directory or default_directory()).resolve()
        self.schema = load_json(self.directory / 'schema.json')
        self.items, self.aliases, self.hashes = {}, {}, {}
        for path in sorted(self.directory.glob('*.participant.json')):
            manifest = load_json(path)
            self.validate(manifest)
            ident = manifest['participant_id']
            if ident in self.items:
                raise RegistryError('Duplicate participant: ' + ident)
            for alias in [ident, *manifest['aliases']]:
                if alias in self.aliases and self.aliases[alias] != ident:
                    raise RegistryError('Conflicting alias: ' + alias)
                self.aliases[alias] = ident
            self.items[ident], self.hashes[ident] = manifest, sha(path.read_bytes())
        if not self.items:
            raise RegistryError('Registry contains no participants')

    def validate(self, manifest):
        validate_schema(manifest, self.schema)
        for model in manifest['models']:
            if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._/:-]{0,159}', model):
                raise RegistryError('Invalid model identifier')
        client = manifest['client']
        if client not in ADAPTERS or manifest['provider'] != client:
            raise RegistryError('Unsupported native client/provider')
        for kind, name in manifest['adapters'].items():
            if name is not None and name != ADAPTERS[client][kind]:
                raise RegistryError('Unsupported ' + kind + ' adapter: ' + name)
        model, effort = manifest['defaults']['model'], manifest['defaults']['effort']
        if manifest['availability'] == 'enabled' and model is None:
            raise RegistryError('An enabled participant needs a default model')
        if model is not None:
            validate_model(manifest, model, effort)
        elif effort is not None:
            raise RegistryError('Default effort needs a model')
        for cap, adapter in [('write', 'guard'), ('mcp', 'mcp'), ('delivery', 'delivery')]:
            if cap in manifest['capabilities'] and manifest['adapters'][adapter] is None:
                raise RegistryError(cap + ' capability has no supported adapter')
        return manifest

    def get(self, ident):
        try:
            return deepcopy(self.items[self.aliases[ident]])
        except KeyError:
            raise RegistryError('Unknown participant: ' + str(ident)) from None


def validate_model(manifest, model, effort):
    if model not in manifest['models']:
        raise RegistryError('Unsupported model for ' + manifest['participant_id'] + ': ' + str(model))
    if effort is not None and effort not in manifest['models'][model]['efforts']:
        raise RegistryError('Unsupported effort for ' + model + ': ' + str(effort))


def present(value):
    return value is not None and value != ''


def native_model_id(provider, model):
    if provider == 'qwen' and model == 'qwen4.0-max-preview':
        return 'qwen4-max'
    return model


def resolve_profile(registry, request=None, *, task=None, project=None, area=None, pult=None, configured=None, participant=None):
    request, configured = request or {}, configured or {}
    model = request.get('model')
    # The Pult run API carries the model and effort, but no participant field.
    if isinstance(model, str) and model.startswith('antigravity/'):
        for declared in (participant, request.get('participant_id'), request.get('provider')):
            if declared and registry.aliases.get(declared) != 'antigravity':
                raise RegistryError('Antigravity model conflicts with the requested participant')
        request = dict(request, participant_id='antigravity', model=model.split('/', 1)[1])
        if not request['model']:
            raise RegistryError('Antigravity model identifier is missing')
    levels = [('request', request), ('task', task or {}), ('project', project or {}), ('area', area or {}), ('pult', pult or {})]
    selected = participant or next((d.get('participant_id') or d.get('provider') for _, d in levels if d.get('participant_id') or d.get('provider')), None)
    selected = selected or configured.get('participant_id') or configured.get('provider')
    if not selected:
        raise RegistryError('A participant or legacy configured provider is required')
    legacy_hermes = selected == 'hermes' and configured.get('provider') == 'hermes'
    manifest = ({'participant_id':'legacy-hermes','provider':'hermes','defaults':{'model':None,'effort':None}}
                if legacy_hermes else registry.get(selected))
    same = False
    if configured.get('participant_id') or configured.get('provider'):
        configured_id = configured.get('participant_id') or configured['provider']
        same = legacy_hermes or registry.aliases.get(configured_id) == manifest['participant_id']
    profile = deepcopy(configured) if same else {}
    source, chosen = {}, {}
    for key in ('model', 'effort'):
        chain = levels + ([('configured', configured)] if same else []) + [('registry', manifest['defaults'])]
        chosen[key], source[key] = None, 'registry'
        for origin, data in chain:
            # A participant-specific lower level cannot supply another client's model.
            declared = data.get('participant_id') or data.get('provider')
            if declared:
                declared_id = 'legacy-hermes' if legacy_hermes and declared == 'hermes' else registry.aliases.get(declared)
                if declared_id != manifest['participant_id']: continue
            if present(data.get(key)):
                chosen[key], source[key] = data[key], origin
                if origin == 'request':
                    reported = data.get('profile_sources', {}).get(key)
                    if reported in ('request', 'task', 'project', 'area', 'pult', 'registry', 'configured', 'legacy_request'):
                        source[key] = reported
                break
    if legacy_hermes:
        if not isinstance(chosen['model'],str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._/:-]{0,159}',chosen['model']):
            raise RegistryError('Invalid configured legacy Hermes model')
        if chosen['effort'] is not None and chosen['effort'] not in ('low','medium','high','xhigh','max'):
            raise RegistryError('Unsupported legacy Hermes effort')
        profile['registry_status'] = 'legacy_unverified'
    else:
        chosen['model'] = native_model_id(manifest['provider'], chosen['model'])
        if manifest['provider'] == 'antigravity' and source['effort'] == 'registry':
            model_options = manifest['models'].get(chosen['model'])
            if model_options is not None and not model_options['efforts']:
                chosen['effort'] = None
        validate_model(manifest, chosen['model'], chosen['effort'])
    profile.update(provider=manifest['provider'], participant_id=manifest['participant_id'], model=chosen['model'], effort=chosen['effort'], profile_sources=source)
    return profile


def codex_executable(home=None, env=None):
    """Resolve Codex independently of the VS Code extension when possible."""
    home = Path(home or Path.home())
    env = os.environ if env is None else env
    if os.name == 'nt':
        npm = Path(env.get('APPDATA') or home / 'AppData/Roaming') / 'npm'
        scope = npm / 'node_modules/@openai'
        package = scope / 'codex'
        arch = 'arm64' if platform.machine().lower() in ('arm64', 'aarch64') else 'x64'
        target = 'aarch64-pc-windows-msvc' if arch == 'arm64' else 'x86_64-pc-windows-msvc'
        alias = 'codex-win32-' + arch
        for root in (package / 'node_modules/@openai' / alias, scope / alias, package):
            vendor = root / 'vendor' / target
            for executable in (vendor / 'bin/codex.exe', vendor / 'codex/codex.exe'):
                if executable.is_file():
                    return str(executable)
        for executable in (npm / 'codex.exe', home / '.local/bin/codex.exe'):
            if executable.is_file():
                return str(executable)
        # Python 3.9's shutil.which on Windows also searches the current directory.
        path_dirs = [Path(folder.strip('"')) for folder in env.get('PATH', '').split(os.pathsep)]
        path_dirs = [folder for folder in path_dirs if folder.is_absolute()]
        found = None
        for folder in path_dirs:
            executable = folder / 'codex.exe'
            if executable.is_file():
                if not any(part.lower().startswith('openai.chatgpt-') for part in folder.parts):
                    return str(executable)
                found = found or str(executable)
        for folder in (npm, *path_dirs):
            shim = folder / 'codex.cmd'
            if shim.is_file():
                return str(shim)
    else:
        known = home / '.local/bin/codex'
        found = str(known) if known.is_file() else shutil_which('codex', env)
        if found and Path(found).suffix.lower() not in ('.cmd', '.bat', '.ps1'):
            return found
        found = None
    candidates = []
    for folder in (home / '.vscode/extensions').glob('openai.chatgpt-*-win32-x64'):
        match = re.fullmatch(r'openai\.chatgpt-([0-9]+(?:\.[0-9]+){1,3})-win32-x64', folder.name)
        executable = folder / 'bin/windows-x86_64/codex.exe'
        if match and executable.is_file():
            candidates.append((tuple(map(int, match[1].split('.'))), str(executable)))
    return max(candidates)[1] if candidates else found


def cli_command(client, home=None, env=None):
    """Use installed CLI locations without taking shell commands from manifests."""
    home = Path(home or Path.home())
    env = os.environ if env is None else env
    if client == 'codex':
        executable = codex_executable(home, env)
        return [executable] if executable else None
    node = next((p for p in [Path(env.get('ProgramFiles', 'C:/Program Files')) / 'nodejs/node.exe', Path(shutil_which('node', env) or '')] if p.is_file()), None)
    npm = Path(env.get('APPDATA') or home / 'AppData/Roaming') / 'npm/node_modules'
    js = {'kimi': '@moonshot-ai/kimi-code/dist/main.mjs', 'qwen': '@qwen-code/qwen-code/cli-entry.js', 'gemini': '@google/gemini-cli/bundle/gemini.js'}
    if os.name == 'nt' and client in js and node and (npm / js[client]).is_file():
        return [str(node), str(npm / js[client])]
    # agy: owner's decision 01.12.2026 — every client calls the patched (third-party antigravity-cleaner)
    # AppData/Local/agy/bin copy; ~/.gemini/bin (kept current by Google's updater) is the fallback.
    native_windows = {'droid': [home / 'bin/droid.exe'],
                      'antigravity': [home / 'AppData/Local/agy/bin/agy.exe', home / '.gemini/bin/agy.exe']}
    for candidate in native_windows.get(client, []) if os.name == 'nt' else []:
        if candidate.is_file():
            return [str(candidate)]
    names = {'cc': 'claude', 'droid': 'droid', 'antigravity': 'antigravity', 'alice': '__unsupported_alice__'}
    name = names.get(client, client)
    known = home / '.local/bin' / (name + ('.exe' if os.name == 'nt' else ''))
    found = str(known) if known.is_file() else shutil_which(name, env)
    if found and Path(found).suffix.lower() not in ('.cmd', '.bat', '.ps1'):
        return [found]
    return None


def shutil_which(name, env):
    import shutil
    return shutil.which(name, path=env.get('PATH', ''))


def binding(registry, manifest, version, home=None, host=None):
    home = Path(home or Path.home())
    fingerprints = {}
    for i, entry in enumerate(cli_command(manifest['client']) or []):
        path = Path(entry)
        fingerprints['cli:' + str(i)] = sha(path.read_bytes()) if path.is_file() else None
    for relative in NATIVE_FILES[manifest['client']]:
        p = home / relative
        fingerprints[relative] = sha(p.read_bytes()) if p.is_file() else None
    tools = Path.home() / '.claude/tools'
    for name in ('guard_git.py', 'guard_write.py', 'write_rules.py', 'guard_agent.py', 'memory_check.py', 'codex_sync.py'):
        p = tools / name
        fingerprints['policy:' + name] = sha(p.read_bytes()) if p.is_file() else None
    orchestra = registry.directory.parent
    for name in ('guard.py', 'memory_hook.py', 'COMMON.md'):
        p = orchestra / name
        fingerprints['adapter:' + name] = sha(p.read_bytes()) if p.is_file() else None
    return {'host': host or socket.gethostname(), 'cli_version': version, 'pool_ref': manifest['subscription_pool_ref'],
            'manifest_sha256': registry.hashes[manifest['participant_id']], 'adapter_version': VERSION,
            'adapter_sha256': sha(Path(__file__).read_bytes()), 'fingerprints': fingerprints}


def readiness(manifest, current_binding, receipt=None, now=None):
    now = time.time() if now is None else now
    receipt = receipt or {}
    output = {}
    for component in COMPONENTS:
        proof = receipt.get('components', {}).get(component, {})
        status = proof.get('status', 'unverified')
        if status not in STATUSES:
            raise RegistryError('Unknown readiness status')
        if status == 'verified':
            checked, until = proof.get('checked_at'), proof.get('valid_until')
            if receipt.get('binding') != current_binding or not isinstance(checked, (int, float)) or not isinstance(until, (int, float)) or not checked <= now < until or until - checked > 86400:
                status = 'stale'
            elif not proof.get('evidence'):
                status = 'unverified'
        output[component] = {'status': status, 'checked_at': proof.get('checked_at'), 'valid_until': proof.get('valid_until')}
    return output


def doctor(registry, home=None, receipts=None, host=None):
    """Static probes only. Config existence never becomes positive native proof."""
    home, reports = Path(home or Path.home()), []
    for manifest in registry.items.values():
        command = cli_command(manifest['client'])
        version, cli_status = None, 'unavailable'
        if command:
            try:
                result = subprocess.run([*command, '--version'], capture_output=True, encoding='utf-8', errors='replace', timeout=15,
                                        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
                version = result.stdout.strip().splitlines()[0][:120] if result.returncode == 0 and result.stdout.strip() else None
                cli_status = 'detected' if version else 'failed'
            except (OSError, subprocess.TimeoutExpired):
                cli_status = 'failed'
        current = binding(registry, manifest, version, home, host)
        receipt = (receipts or {}).get(manifest['participant_id'])
        components = readiness(manifest, current, receipt)
        if components['cli']['status'] != 'verified':
            components['cli']['status'] = cli_status
        if manifest['availability'] in ('unavailable', 'excluded', 'candidate') and manifest['client'] != 'copilot':
            components['auth']['status'] = 'unavailable'
        reports.append({'participant_id': manifest['participant_id'], 'provider': manifest['provider'],
                        'availability': manifest['availability'], 'projects': manifest['projects'], 'cli_version': version,
                        'binding': current, 'components': components, 'overall': 'verified' if all(v['status'] == 'verified' for v in components.values()) else 'unverified'})
    return {'schema_version': 1, 'observed_at': time.time(), 'participants': reports, 'model_calls': 0}


def route(registry, policy, *, project, host, operation, access_projects, reports, quotas=None, requested=None, allow_substitution=False, preferences=(), now=None, home=None):
    if operation not in REQUIREMENTS:
        raise RegistryError('Unknown operation')
    routing_markdown(policy)  # The same validated policy drives code and docs.
    now, quotas = time.time() if now is None else now, quotas or {}
    explicit = registry.get(requested)['participant_id'] if requested else None
    candidates, excluded = [], {}
    for ident, manifest in registry.items.items():
        reasons = []
        if explicit and not allow_substitution and ident != explicit:
            reasons.append('explicit participant preserved')
        if project not in access_projects:
            reasons.append('project access denied')
        if '*' not in manifest['projects'] and project not in manifest['projects']:
            reasons.append('manifest project restriction')
        if host not in manifest['hosts']:
            reasons.append('unsupported host')
        if manifest['availability'] != 'enabled' or operation not in manifest['capabilities']:
            reasons.append('unsupported capability or unavailable client')
        report = reports.get(ident, {})
        expected_binding = binding(registry, manifest, report.get('cli_version'), home=home)
        if report.get('binding') != expected_binding:
            reasons.append('readiness binding changed or missing')
        for component in REQUIREMENTS[operation]:
            proof = report.get('components', {}).get(component, {})
            if proof.get('status') != 'verified' or not isinstance(proof.get('valid_until'), (int,float)) or proof['valid_until'] <= now:
                reasons.append(component + ' not verified/fresh')
        if reasons:
            excluded[ident] = reasons
            continue
        quota = quotas.get(manifest['subscription_pool_ref'], {})
        observed = quota.get('observed_at')
        fresh = isinstance(observed, (int,float)) and 0 <= now - observed <= policy['quota_max_age_seconds'] and quota.get('status') == 'ok'
        remaining = quota.get('remaining_ratio') if fresh else None
        if remaining is not None and (isinstance(remaining,bool) or not isinstance(remaining,(int,float)) or not 0 <= remaining <= 1):
            raise RegistryError('Invalid quota ratio')
        if remaining == 0:
            excluded[ident] = ['fresh quota exhausted']
            continue
        candidates.append({'participant_id':ident,'quota_state':'fresh' if fresh else 'unknown_or_stale',
                           'remaining_ratio':remaining,'preference':list(preferences).index(ident) if ident in preferences else len(preferences)})
    def rank(item):
        values = {'preference': item['preference'], 'quota_known': item['remaining_ratio'] is None,
                  'remaining': -(item['remaining_ratio'] or 0), 'participant_id': item['participant_id']}
        return tuple(values[key] for key in policy['ranking'])
    candidates.sort(key=rank)
    return {'selected':candidates[0]['participant_id'] if candidates else None,'candidates':candidates,'excluded':excluded,'requested':explicit}


def public_projection(report):
    rows = []
    for item in report['participants']:
        rows.append({'participant_id': item['participant_id'], 'provider': item['provider'], 'availability': item['availability'],
                     'projects': item['projects'], 'cli_version': item['cli_version'],
                     'components': {k: {**v, 'status': 'reported_verified' if v['status'] == 'verified' else v['status']} for k,v in item['components'].items()}})
    return {'schema_version':1,'observed_at':report['observed_at'],'participants':rows}


def validate_public(value):
    if not isinstance(value,dict) or set(value) != {'schema_version','observed_at','participants'} or type(value['schema_version']) is not int or value['schema_version'] != 1:
        raise RegistryError('Unknown public registry schema')
    if isinstance(value['observed_at'],bool) or not isinstance(value['observed_at'],(int,float)) or not 0 < value['observed_at'] < 1e12:
        raise RegistryError('Invalid observed_at')
    if not isinstance(value['participants'],list) or len(value['participants']) > 32 or len(json.dumps(value)) > 65536:
        raise RegistryError('Registry projection too large')
    ids=set()
    for item in value['participants']:
        if not isinstance(item,dict) or set(item) != {'participant_id','provider','availability','projects','cli_version','components'}:
            raise RegistryError('Unknown public participant fields')
        ident=item['participant_id']
        if not isinstance(ident,str) or not re.fullmatch(r'[a-z][a-z0-9_-]{0,63}',ident) or ident in ids:
            raise RegistryError('Invalid/duplicate participant ID')
        ids.add(ident)
        if item['provider'] not in ADAPTERS or item['availability'] not in ('enabled','unavailable','excluded','candidate','limited'):
            raise RegistryError('Unknown public client')
        if item['cli_version'] is not None and (not isinstance(item['cli_version'],str) or len(item['cli_version'])>120):
            raise RegistryError('Invalid CLI version')
        projects=item['projects']
        if not isinstance(projects,list) or not projects or len(projects)>100 or any(not isinstance(p,str) or not re.fullmatch(r'[A-Za-z0-9_*-]{1,64}',p) for p in projects):
            raise RegistryError('Invalid project restrictions')
        if not isinstance(item['components'],dict) or set(item['components']) != set(COMPONENTS):
            raise RegistryError('Unknown public components')
        for proof in item['components'].values():
            if not isinstance(proof,dict) or set(proof) != {'status','checked_at','valid_until'} or proof['status'] not in PUBLIC_STATUSES:
                raise RegistryError('Invalid public proof')
            for key in ('checked_at','valid_until'):
                val=proof[key]
                if val is not None and (isinstance(val,bool) or not isinstance(val,(int,float)) or not 0 < val < 1e12):
                    raise RegistryError('Invalid proof time')
    return deepcopy(value)


def routing_markdown(policy):
    if set(policy) != {'schema_version','quota_max_age_seconds','steps','ranking'} or policy['schema_version'] != 1:
        raise RegistryError('Unsupported routing policy')
    if type(policy['quota_max_age_seconds']) is not int or not 1 <= policy['quota_max_age_seconds'] <= 600 or not isinstance(policy['ranking'],list) or sorted(policy['ranking']) != ['participant_id','preference','quota_known','remaining']:
        raise RegistryError('Invalid routing ranking/freshness')
    return '# Participant routing\n\nGenerated from participants/routing.json; do not edit by hand.\n\n' + ''.join(str(i)+'. '+step+'\n' for i,step in enumerate(policy['steps'],1)) + '\nRanking: '+', '.join(policy['ranking'])+'.\n\nQuota freshness: '+str(policy['quota_max_age_seconds'])+' seconds. Unknown remains unknown.\n'


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--registry',type=Path)
    sub=parser.add_subparsers(dest='action',required=True)
    sub.add_parser('validate')
    d=sub.add_parser('doctor');d.add_argument('--home',type=Path);d.add_argument('--receipts',type=Path)
    sub.add_parser('routing')
    for action in ('profile','select'):
        command = sub.add_parser(action)
        command.add_argument('--input',type=Path,required=True)
    args=parser.parse_args(argv)
    registry=Registry(args.registry)
    if args.action=='validate':
        result={'schema_version':1,'participants':list(registry.items)}
    elif args.action=='doctor':
        result=doctor(registry,args.home,load_json(args.receipts) if args.receipts else None)
    elif args.action=='profile':
        value=load_json(args.input)
        if set(value)-{'request','task','project','area','pult','configured','participant'}:
            raise RegistryError('Unknown profile input field')
        result=resolve_profile(registry,**value)
    elif args.action=='select':
        value=load_json(args.input)
        if set(value)-{'project','host','operation','access_projects','reports','quotas','requested','allow_substitution','preferences','now'}:
            raise RegistryError('Unknown routing input field')
        result=route(registry,load_json(registry.directory/'routing.json'),**value)
    else:
        print(routing_markdown(load_json(registry.directory/'routing.json')),end='');return
    print(json.dumps(result,ensure_ascii=False,indent=2))


if __name__=='__main__':
    try: main()
    except (RegistryError,OSError,ValueError) as exc:
        print(str(exc),file=sys.stderr);raise SystemExit(1)
