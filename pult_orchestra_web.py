"""Start the optional local Reeves panel without launching models or a browser."""
from pathlib import Path
import socket
import subprocess
import time
from urllib.error import URLError
from urllib.request import build_opener, ProxyHandler


def panel_ready(url):
    try:
        client = build_opener(ProxyHandler({}))
        with client.open(url + "/healthz", timeout=2) as response:
            if response.read(16) != b"ok":
                return False
        # /api/state runs provider discovery and history scans. It is too slow
        # for a startup probe, particularly while the browser is also polling it.
        with client.open(url + "/", timeout=2) as response:
            page = response.read(100000).decode("utf-8")
        return "<title>reevesagents" in page.lower()
    except (OSError, URLError, ValueError):
        return False


def ensure_panel(transport, work, port=8080):
    """Reuse this port's Reeves server or launch our own; return URL and started."""
    url = f"http://127.0.0.1:{port}"
    if panel_ready(url):
        return url + "/", False
    with socket.socket() as probe:
        probe.settimeout(1)
        if probe.connect_ex(("127.0.0.1", port)) == 0:
            raise RuntimeError(f"Порт {port} занят, но веб-панель Reeves не подтверждена.")
    folder = Path(work)
    folder.mkdir(parents=True, exist_ok=True)
    log_path = folder / "web.log"
    with log_path.open("a", encoding="utf-8") as log:
        process = subprocess.Popen(
            [*transport.cmd, "web", "--no-open", "--port", str(port)],
            stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
            env=transport.environment(),
            **({"creationflags": subprocess.CREATE_NO_WINDOW} if hasattr(subprocess, "CREATE_NO_WINDOW") else {}))
    until = time.monotonic() + 15
    try:
        while time.monotonic() < until:
            if process.poll() is not None:
                raise RuntimeError(f"Процесс веб-панели завершился; журнал: {log_path}")
            if panel_ready(url):
                return url + "/", True
            time.sleep(.2)
        raise RuntimeError(f"Панель на порту {port} не подтвердила готовность; журнал: {log_path}")
    except BaseException:
        # Reeves may select the next port after a race. Do not leave a panel
        # running at an address different from the configured public link.
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        raise
