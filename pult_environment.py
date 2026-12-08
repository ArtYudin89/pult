"""Build the coordinator's child environment without changing parent or registry."""
from __future__ import annotations

import os
from pathlib import Path
import shutil

SESSION_KEYS = ('CLAUDECODE', 'CLAUDE_CODE_SESSION_ID', 'CLAUDE_CODE_ENTRYPOINT',
                'PULT_SESSION', 'CODEX_THREAD_ID', 'CODEX_SESSION_ID')


def registry_entries():
    if os.name != 'nt':
        return []
    import winreg
    result = []
    for hive, subkey in ((winreg.HKEY_LOCAL_MACHINE, r'SYSTEM\CurrentControlSet\Control\Session Manager\Environment'),
                         (winreg.HKEY_CURRENT_USER, 'Environment')):
        try:
            with winreg.OpenKey(hive, subkey) as key:
                value, kind = winreg.QueryValueEx(key, 'Path')
            if kind in (winreg.REG_SZ, winreg.REG_EXPAND_SZ) and isinstance(value, str):
                result.extend(winreg.ExpandEnvironmentStrings(value).split(os.pathsep))
        except OSError:
            continue
    return result


def child_environment(base=None, executables=()):
    base = dict(os.environ if base is None else base)
    env = {k:v for k,v in base.items() if k not in SESSION_KEYS}
    entries = []
    for command in executables:
        executable = Path(command[0] if isinstance(command,(list,tuple)) else command)
        if executable.is_absolute() and executable.is_file():
            entries.append(str(executable.parent))
    entries.extend(registry_entries())
    entries.extend(base.get('PATH','').split(os.pathsep))
    if os.name == 'nt':
        for key in ('ProgramFiles','ProgramFiles(x86)'):
            if base.get(key):
                entries.append(str(Path(base[key])/'nodejs'))
        if base.get('APPDATA'):
            entries.append(str(Path(base['APPDATA'])/'npm'))
        system = Path(base.get('SystemRoot','C:/Windows'))
        entries.extend(str(system / name) for name in ('System32','','System32/Wbem','System32/WindowsPowerShell/v1.0'))
    seen, merged = set(), []
    for entry in entries:
        entry=entry.strip().strip('"')
        key=os.path.normcase(entry.rstrip('/\\'))
        if entry and key not in seen:
            seen.add(key);merged.append(entry)
    env['PATH']=os.pathsep.join(merged)
    return env


def executable(name, env):
    value=shutil.which(name,path=env.get('PATH',''))
    return str(Path(value).resolve()) if value else None
