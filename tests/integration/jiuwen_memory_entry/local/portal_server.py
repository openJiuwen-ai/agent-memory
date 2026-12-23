# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Test server for workflows that need real Portal operations but not cold worker startup."""

import json
import os
import runpy
import subprocess
import sys
import time
from concurrent.futures import Future
from contextlib import ExitStack, contextmanager, nullcontext
from functools import partial
from pathlib import Path
from threading import Lock, Thread, Timer
from unittest.mock import patch

_AGENTS = "jiuwen_memory_entry.local.portal_agents"


class _CompletedRefresh:
    """Skip background bridge probes outside the patched operator worker."""

    def __init__(self, options):
        options["stdout"].write(b'{"issues":[]}\n')

    @staticmethod
    def wait(timeout=None):
        return 0

    @staticmethod
    def poll():
        return 0

    @staticmethod
    def terminate():
        pass

    @staticmethod
    def kill():
        pass


@contextmanager
def isolated_launchers():
    """The fixture PATH contains one directory. Ignore real desktop apps and saved PATHs."""
    from jiuwen_memory_entry.local.hosts import registry, windows_desktop

    root = Path(os.environ["PATH"])
    find_command = registry.agent_executable
    find_desktop = windows_desktop.first_launch_executable

    def command(*names, **options):
        path = find_command(*names, **options)
        return path if path and path.is_relative_to(root) else None

    def desktop(host, directory):
        return find_desktop(host, directory) if command(host) else None

    with (
        patch.object(registry, "agent_executable", command),
        patch.object(windows_desktop, "first_launch_executable", desktop),
    ):
        yield


def check_launch(installation, directory):
    """Check the generated launch contract during setup. Explicit verify still uses stdio."""
    launch = installation.mcp_server()
    if not Path(launch.get("command", "")).is_file():
        raise FileNotFoundError("Missing MCP executable")
    if launch.get("args") != ["-m", "jiuwen_memory_adapter.continuity.mcp"]:
        raise ValueError("Unexpected MCP entry point")
    if not directory.is_dir():
        raise NotADirectoryError(directory)
    env = {"JIUWEN_MEMORY_INSTALL": installation.install_id}
    if installation.http_url:
        env["JIUWEN_MEMORY_HTTP_URL"] = installation.http_url
        env["JIUWEN_MEMORY_HTTP_STATE"] = installation.memory_home
    else:
        env["JIUWEN_MEMORY_HOME"] = installation.memory_home
    if launch.get("env") != env:
        raise ValueError("MCP environment does not match the selected installation")


def _worker() -> int:
    """Run the real CLI, restoring its startup directory and host homes between actions."""
    from jiuwen_memory_entry.local import install

    cwd = os.getcwd()
    env = os.environ.copy()
    for line in sys.stdin.buffer:
        os.chdir(cwd)
        os.environ.clear()
        os.environ.update(env)
        args = json.loads(line)
        sys.argv[1:] = args
        # Bridge routing tests also launch the written command and read back real writes.
        preflight = (
            patch.object(install, "check_bridge", check_launch)
            if args[1] in {"connect", "enable"} else nullcontext()
        )
        with preflight:
            runpy.run_module(_AGENTS, run_name="__main__")
        sys.stdout.buffer.write(b"\n")
        sys.stdout.buffer.flush()
    return 0


@contextmanager
def agent_runner(*, warm_http=False):
    """Separate the service and operator environments for the lifetime of one test server."""
    lock = Lock()
    workers = {}

    def close(process):
        process.stdin.close()
        try:
            returncode = process.wait(timeout=5)
            if returncode:
                raise subprocess.CalledProcessError(returncode, process.args)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
            raise
        finally:
            process.stdout.close()

    def worker(executable, env, flags):
        identity = (executable, frozenset(env.items()))
        process = workers.get(identity)
        if process is None or process.poll() is not None:
            process = subprocess.Popen(
                [executable, "-m", __spec__.name, "worker"], env=env,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, creationflags=flags,
            )
            cleanup.callback(close, process)
            workers[identity] = process
        return process

    def run(command, *, env, stdout, timeout, **options):
        if command[1:3] != ["-m", _AGENTS]:
            raise ValueError("Unexpected Portal operator command")
        # Never queue a concurrent import probe behind a connection or a disconnect.
        if not lock.acquire(blocking=False):
            return subprocess.run(command, env=env, stdout=stdout, timeout=timeout, **options)
        try:
            process = worker(command[0], env, options.get("creationflags", 0))
            deadline = Timer(timeout, process.kill)
            deadline.start()
            try:
                process.stdin.write(json.dumps(command[3:]).encode() + b"\n")
                process.stdin.flush()
                data = process.stdout.readline()
            finally:
                deadline.cancel()
            if not data:
                raise subprocess.CalledProcessError(process.wait(timeout=5), command)
            if stdout != subprocess.PIPE:
                stdout.write(data)
            return subprocess.CompletedProcess(command, 0, stdout=data)
        finally:
            lock.release()

    with ExitStack() as cleanup:
        # HTTP operators inherit the server environment. Import their CLI while the
        # server starts. No action runs until a request with that exact environment.
        if warm_http:
            flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
            worker(sys.executable, os.environ.copy(), flags)
        yield run


@contextmanager
def local_server(home, run):
    from jiuwen_memory_entry.local.service import LocalService

    with (
        patch.object(LocalService, "_run_agent_operation", staticmethod(run)),
        patch.object(
            LocalService,
            "_spawn_refresh_child",
            lambda _self, _command, **options: _CompletedRefresh(options),
        ),
    ):
        yield LocalService(home)


@contextmanager
def embedded_workflow(home):
    """Run one isolated Local listener, keeping CLI operations in their own process."""
    from jiuwen_memory_entry.local.discovery import live_discovery

    with agent_runner() as run, local_server(home, run) as service:
        result = Future()

        def serve():
            try:
                result.set_result(service.serve())
            except BaseException as exc:
                result.set_exception(exc)

        thread = Thread(target=serve, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 60
            while not result.done():
                discovery = live_discovery(home)
                if discovery is not None:
                    yield discovery
                    return
                if time.monotonic() >= deadline:
                    raise TimeoutError("Local Portal startup timed out")
                time.sleep(0.025)
            raise RuntimeError(f"Local Portal exited during startup: {result.result()}")
        finally:
            service.request_stop()
            thread.join(15)
            if thread.is_alive():
                raise TimeoutError("Local Portal did not shut down within 15 seconds")
            exit_code = result.result()
            if exit_code != 0:
                raise RuntimeError(f"Local Portal exited with code {exit_code}")


def main() -> int:
    """Launch the selected test server or its reusable operator process."""
    mode, *args = sys.argv[1:]
    if mode == "worker":
        with isolated_launchers():
            return _worker()
    with agent_runner(warm_http=mode == "http") as run:
        if mode == "local":
            from jiuwen_memory_entry.local.home import MemoryHome

            home = MemoryHome(Path(args[0])).enter_background_directory()
            with local_server(home, run) as service:
                return service.serve()

        if mode != "http":
            raise ValueError("Unknown Portal test server mode")
        from jiuwen_memory_entry.http_server.__main__ import main as serve_http
        from jiuwen_memory_entry.local import portal_agents

        connections = partial(portal_agents.PortalAgentConnections, child_runner=run)
        # Keep the actual scheduled scan and due-time check, without the initial 5s delay.
        with (
            patch.object(portal_agents, "PortalAgentConnections", connections),
            patch.object(portal_agents, "SCAN_FIRST_DELAY", 0),
        ):
            return serve_http(args)


if __name__ == "__main__":
    raise SystemExit(main())
