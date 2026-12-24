# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Public ownership handle for a Swarm Worker's dedicated Local service."""

from __future__ import annotations

import time
import subprocess
from contextlib import ExitStack

from jiuwen_memory_entry.local._swarm import _held, _owner, _read
from jiuwen_memory_entry.local.discovery import Discovery, ServiceUnavailable, ensure_service
from jiuwen_memory_entry.local.home import MemoryHome


class SwarmLocalService:
    """Release Worker ownership, then confirm this exact service finished cleanup.

    This handle never adopts an external service and never signals a PID. The
    ownership lock also allows the service to notice an unexpected Worker exit.
    """

    def __init__(self, home: MemoryHome) -> None:
        self.home = home
        self.instance: Discovery | None = None
        self.generation = ""
        self._worker = ExitStack()
        self._stopping = False
        self._forced = False
        self._processes: list[subprocess.Popen] = []

    def start(self, *, timeout: float = 120.0) -> Discovery:
        if self._stopping:
            raise ServiceUnavailable("the Swarm memory owner is stopping")
        if self.instance is None:
            try:
                instance = ensure_service(
                    self.home, timeout=timeout, swarm_worker=self._worker,
                    swarm_process=self._remember_process,
                )
                if not instance.started_by_worker:
                    self._worker.close()
                    raise ServiceUnavailable("managed Swarm memory cannot adopt an external service")
                self.instance = instance
                self.generation = _owner(self.home)
            finally:
                if self._stopping:
                    self._worker.close()
        return self.instance

    def _remember_process(self, process: subprocess.Popen) -> None:
        self._processes.append(process)
        if self._forced and process.poll() is None:
            process.kill()
            process.wait(timeout=2)
        if self._stopping:
            self._worker.close()

    def request_stop(self) -> None:
        """Signal shutdown synchronously, even if the following waiter is cancelled."""
        self._stopping = True
        self._worker.close()

    def force_stop(self) -> dict:
        """Kill only children created by this owner, including a late startup."""
        self._forced = True
        self.request_stop()
        live = [child for child in self._processes if child.poll() is None]
        for child in live:
            child.kill()
        deadline = time.monotonic() + 2.0
        for child in live:
            child.wait(timeout=max(0.0, deadline - time.monotonic()))
        return {"state": "killed" if live else "unconfirmed"}

    def close(self, *, timeout: float = 30.0) -> dict:
        self.request_stop()
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            status = self.closed_status()
            if status is not None:
                return status
            if time.monotonic() >= deadline:
                return self.force_stop()
            time.sleep(0.05)

    def closed_status(self) -> dict | None:
        """Read one acknowledgement without blocking a host's cancellation budget."""
        if self.instance is None:
            if not self._stopping or any(p.poll() is None for p in self._processes):
                return None
            return {"state": "closed", "pending": []}
        if any(p.poll() is None for p in self._processes):
            return None
        status = _read(self.home, "swarm-result.json")
        if (
            status.get("generation") == self.generation
            and status.get("instance_nonce") == self.instance.instance_nonce
            and status.get("state") in {"closed", "failed"}
            and not _held(self.home, "local-server.lock")
        ):
            if status["state"] != "closed" or status.get("pending"):
                raise ServiceUnavailable("Swarm memory cleanup incomplete: " + str(status.get("pending", [])))
            return status
        return None
