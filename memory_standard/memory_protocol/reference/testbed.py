from __future__ import annotations

import tempfile
import uuid
from pathlib import Path
from typing import Any

from ..conformance.wire import RawHttpsDriver
from .control import ReferenceControlAdapter
from .host import FakeClock, ReferenceHost
from .server import ReferenceHttpsServer
from .tls import TLSFiles, create_test_tls_files


class ReferenceTestbed:
    """Wires an isolated Reference Host, loopback HTTPS server and raw driver."""

    tokens = {"A": "test-token-app-a", "B": "test-token-app-b"}
    client_ids = {"A": "app-a", "B": "app-b"}

    def __init__(self) -> None:
        self._temporary = tempfile.TemporaryDirectory(prefix="memory-protocol-testbed-")
        self.directory = Path(self._temporary.name)
        self.clock = FakeClock()
        self.host = ReferenceHost(clock=self.clock)
        self.host.register_client("app-a", "com.example.takeout", display_name="App A")
        self.host.register_client("app-b", "com.example.restaurant", display_name="App B")
        self.host.register_token(self.tokens["A"], "app-a")
        self.host.register_token(self.tokens["B"], "app-b")
        self.host.set_grant("app-a", "read", "pref.food.*")
        self.host.set_grant("app-a", "write", "pref.food.*")
        self.tls: TLSFiles = create_test_tls_files(self.directory / "tls")
        self.server = ReferenceHttpsServer(
            self.host, certfile=self.tls.cert_file, keyfile=self.tls.key_file
        ).start()
        self.driver = RawHttpsDriver(
            self.server.base_url,
            self.tokens,
            ca_file=self.tls.ca_file,
        )
        self.adapter = ReferenceControlAdapter(self.host)

    @property
    def base_url(self) -> str:
        return self.server.base_url

    def reset(self) -> None:
        nonce = uuid.uuid4().hex
        self.adapter.execute(
            f"manual-reset-{nonce}",
            f"reset-{nonce}",
            "reset",
            {"fixture": "reference-default"},
            5000,
        )
        self.driver.reset_sessions()

    def close(self) -> None:
        self.server.stop()
        self._temporary.cleanup()

    def __enter__(self) -> ReferenceTestbed:
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()
