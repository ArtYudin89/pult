"""Keep the coordinator's patched Windows transport outside npm's global update tree."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import tempfile


VERSION = "2.2.0"
PATCHES = {
    "dist/chunk-DQKP7LSP.js": "1f2837cc6e30e5e6be2cf8d2427124cac8c0f43c2007db8477e8c90d4afb7c2a",
    "dist/winmux.js": "5bd299476d20d7b6bbabe87b20f5cdcc8a1b0cfc3c5e79c35056b511f3e2d2c8",
}


def verify(root):
    try:
        metadata = json.loads((root / "package.json").read_bytes())
        if metadata["name"] != "reevesagents" or metadata["version"] != VERSION:
            raise ValueError("package.json")
        for name, expected in PATCHES.items():
            if hashlib.sha256((root / name).read_bytes()).hexdigest() != expected:
                raise ValueError(name)
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise RuntimeError(f"Reeves {VERSION}: recheck the local patches before starting ({error})") from error


def installed():
    return Path(os.environ["APPDATA"]) / "npm/node_modules/reevesagents"


def pinned():
    return Path(os.environ["LOCALAPPDATA"]) / "Pult/reevesagents" / VERSION


def runtime(source=None):
    verify(source or installed())
    target = pinned()
    verify(target)
    return target / "dist/cli.js"


def install():
    source, target = installed(), pinned()
    verify(source)
    if not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=target.parent) as stage:
            copy = Path(stage) / VERSION
            shutil.copytree(source, copy)
            verify(copy)
            copy.rename(target)
    print(runtime())


if __name__ == "__main__":
    install()
