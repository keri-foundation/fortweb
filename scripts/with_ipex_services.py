"""Run a command against disposable, loopback-only KF credential services.

Requires uv and libsodium. Uses CPython 3.14.0 and each service’s public uv.lock.
"""
import contextlib
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.request import urlopen

PINS = {
    "witness-hk": "126aafa16a5482873ca8dfb96cfa378c0c30e513",
    "watcher-hk": "c2becc352a8a3dfd2cf1a24f372a490a88e498c5",
    "kf-mailbox": "20517978d8b9bcc93d25579b6b803c82c732b4b6",
    "kf-boot": "fd0d1ee78a650c3e0f48d0fede72494682be9bc0",
}


# Several upstream CLIs expose the config path but use the library default for
# other stores. Set the two public file roots before loading the normal entry point.
SERVICE_MAIN = """
import os, runpy, sys
from hio.base.filing import Filer
from keri.db.dbing import LMDBer
Filer.HeadDirPath = LMDBer.HeadDirPath = os.environ["HOME"]
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name="__main__")
"""


def install(root):
    for project, revision in PINS.items():
        dest = root / project
        dest.mkdir()
        archive = root / f"{project}.tar.gz"
        url = f"https://codeload.github.com/keri-foundation/{project}/tar.gz/{revision}"
        subprocess.run(["curl", "--fail", "--location", "--silent", "--show-error",
                        "--retry", "2", "--output", archive, url], check=True)
        subprocess.run(["tar", "-xzf", archive, "--strip-components=1", "-C", dest], check=True)
        subprocess.run(["uv", "sync", "--directory", dest, "--frozen", "--no-dev",
                        "--python", "3.14.0"], check=True)


def stop(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=8)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def ready(process, endpoint, expected=200):
    for _ in range(150):
        try:
            with urlopen(endpoint, timeout=1):
                if expected == 200:
                    return
        except HTTPError as error:
            if error.code == expected:
                return
        except (URLError, TimeoutError, ConnectionResetError):
            pass
        if process.poll() is not None:
            break
        time.sleep(.2)
    raise RuntimeError(f"Service did not become ready at {endpoint}")


def url(port):
    return f"http://127.0.0.1:{port}"


def run(root, command):
    # Reserve different ports even when multiple ports are needed by one service.
    with contextlib.ExitStack() as sockets:
        listeners = [sockets.enter_context(socket.socket()) for _ in range(7)]
        for sock in listeners:
            sock.bind(("127.0.0.1", 0))
        wit_boot, wit, wat_boot, wat, mbx_boot, mbx, boot = [s.getsockname()[1] for s in listeners]
    config = root / "config" / "keri" / "cf" / "main"
    config.mkdir(parents=True)
    for name, port in (("witopnet", wit), ("watopnet", wat)):
        stamp = "2022-01-20T12:57:59.823350+00:00"
        (config / f"{name}.json").write_text(json.dumps({
            "dt": stamp, name: {"dt": stamp, "curls": [url(port) + "/"]},
        }))
    home = root / "home"
    home.mkdir()
    env = {name: os.environ[name] for name in ("PATH", "LANG", "LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH", "DYLD_FALLBACK_LIBRARY_PATH")
           if name in os.environ}
    if sys.platform == "darwin" and shutil.which("brew") and "DYLD_FALLBACK_LIBRARY_PATH" not in env:
        sodium_prefix = subprocess.check_output(["brew", "--prefix", "libsodium"], text=True).strip()
        env["DYLD_FALLBACK_LIBRARY_PATH"] = str(Path(sodium_prefix) / "lib")
    env["HOME"] = str(home)
    shared = ["--base", root.name, "--host", "127.0.0.1"]

    def start(project, exe, args, **options):
        out = services.enter_context((root / f"{project}.log").open("w"))
        bin_dir = root / project / ".venv/bin"
        p = subprocess.Popen(
            [bin_dir / "python", "-c", SERVICE_MAIN, bin_dir / exe, *map(str, args)],
            stdout=out, stderr=subprocess.STDOUT, env={**env, **options},
        )
        services.callback(stop, p)
        return p

    with contextlib.ExitStack() as services:
        for project, exe, cmd, boot_port, port, probe, status in (
            ("witness-hk", "witopnet", ["marshal", "start"], wit_boot, wit, url(wit_boot) + "/health", 200),
            ("watcher-hk", "watopnet", ["start"], wat_boot, wat, url(wat) + "/oobi", 404),
        ):
            p = start(project, exe, [*cmd, *shared, "--config-dir", root / "config",
                      "--boothost", "127.0.0.1", "--bootport", boot_port, "--http", port])
            ready(p, probe, status)
        p = start("kf-mailbox", "kf-mailbox", ["serve", *shared, "--port", mbx,
                  "--boot-host", "127.0.0.1", "--boot-port", mbx_boot, "--public-url", url(mbx)])
        ready(p, url(mbx_boot) + "/health")
        p = start("kf-boot", "kf-boot", ["serve"], KF_BOOT_HOST="127.0.0.1", KF_BOOT_PORT=str(boot),
                  KF_BOOT_WIT_BOOT_URL=url(wit_boot), KF_BOOT_WIT_PUBLIC_URL=url(wit),
                  KF_BOOT_WAT_BOOT_URL=url(wat_boot), KF_BOOT_WAT_PUBLIC_URL=url(wat),
                  KF_BOOT_MBX_BOOT_URL=url(mbx_boot), KF_BOOT_DB_PATH=str(root / "boot-state"),
                  KF_BOOT_KERI_DIR=str(root / "boot-keri"), KF_BOOT_BOOTSTRAP_ACCOUNT_OPTIONS="1-of-1",
                  KF_BOOT_BOOTSTRAP_ACCOUNTS_PER_IP="5", KF_BOOT_BOOTSTRAP_API_REQUESTS_PER_MINUTE="100")
        ready(p, url(boot) + "/health")
        with urlopen(url(boot) + "/bootstrap/config", timeout=5) as r:
            if json.load(r)["bootstrap"].get("mailbox_enabled") is not True:
                raise RuntimeError("KF Boot did not advertise its mailbox provider")
        print(f"Disposable KF stack ready at {url(boot)}", flush=True)
        test_env = {**os.environ, "FORTWEB_LIVE_BOOT_URL": url(boot),
                    "FORTWEB_LIVE_MAILBOX_URL": url(mbx), "FORTWEB_REQUIRE_IPEX": "1"}
        return subprocess.run(command, env=test_env).returncode


def main():
    if len(sys.argv) < 2:
        sys.exit(f"Usage: {sys.argv[0]} COMMAND [ARG ...]")

    def terminate(signum, _frame):
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, terminate)
    with tempfile.TemporaryDirectory(prefix="fortweb-kf-") as path:
        root = Path(path)
        try:
            install(root)
            result = run(root, sys.argv[1:])
            if result:
                raise SystemExit(result if result > 0 else 128 - result)
        except BaseException:
            for log in sorted(root.glob("*.log")):
                print(f"{log.name}\n" + "\n".join(log.read_text(errors="replace").splitlines()[-30:]), file=sys.stderr)
            raise


if __name__ == "__main__":
    main()
