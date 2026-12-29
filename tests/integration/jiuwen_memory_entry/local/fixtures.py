"""Local service fixtures and real local-token request contexts."""

import os
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager

import pytest
import yaml

from jiuwen_memory.api import LocalTokenStore, Role, Scope, issue_token, token_digest
from jiuwen_memory.common.security import new_request_context
from jiuwen_memory.common.security.types import Surface
from jiuwen_memory_entry.local.discovery import live_discovery
from jiuwen_memory_entry.local.home import MemoryHome, ModelSettings

MODEL = ModelSettings(
    llm_base_url="http://127.0.0.1:1/v1",
    llm_model="offline",
    llm_api_key_ref="env:OFFLINE_KEY",
    embedder_base_url="http://127.0.0.1:1/v1",
    embedder_model="offline",
    embedder_api_key_ref="env:OFFLINE_KEY",
)


@contextmanager
def start_pair(first, second):
    """Overlap two independent subprocess startups within a single routing test."""
    # Each startup owns its cleanup, even when the other fails before yielding.
    with ExitStack() as left, ExitStack() as right:
        with ThreadPoolExecutor(max_workers=1) as executor:
            pending = executor.submit(left.enter_context, first)
            other = right.enter_context(second)
            selected = pending.result()
        yield selected, other


def offline_local_config(home: MemoryHome, actor: Scope) -> dict:
    settings = yaml.safe_load(home.service_config.read_text(encoding="utf-8"))
    api = settings["memory_api"]
    api["globals"]["watch_document"] = False
    api["globals"]["continuity_connectors"] = {
        "jiuwenswarm-1": {
            "actor": {
                "org": actor.org,
                "space": actor.space,
                "user": actor.user,
                "agent": actor.agent,
                "session": actor.session,
            },
            "projects": ["proj-a", "proj-b"],
            "enabled": True,
            "source_app": "jiuwenswarm",
        }
    }
    api["tokenizer"] = {"default": {"target": "whitespace"}}
    api["shadow_index"]["default"]["params"]["tokenizer"] = "default"
    api["llm"] = {"default": "echo"}
    api["embedder"] = {
        "default": {"target": "hashing", "params": {"tokenizer": "default", "embedder_dim": 64}}
    }
    api["extractor"] = {"default": {"target": "keyword", "params": {"tokenizer": "default"}}}
    api["reranker"] = {"default": {"target": "overlap", "params": {"tokenizer": "default"}}}
    return settings


def make_security(home: MemoryHome, actor: Scope, *, role: Role = Role.USER):
    token = issue_token()
    store = LocalTokenStore(str(home.data_dir / "tokens.db"))
    try:
        store.register(f"test-{role.value}-{actor.user}", token_digest(token), actor, role)
        auth = store.resolve(token)
    finally:
        store.close()
    return new_request_context(auth, surface=Surface.HTTP)


@contextmanager
def running_local_service(service):
    """Serve real Local HTTP in a thread when the server process lifecycle is not under test."""
    # LocalService normally runs in its own process and tightens the POSIX umask.
    previous_mask = os.umask(0o077) if os.name != "nt" else None
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            serving = pool.submit(service.serve)
            try:
                deadline = time.monotonic() + 60
                discovery = live_discovery(service.home)
                while discovery is None:
                    if serving.done():
                        pytest.fail(f"LocalService stopped with code {serving.result()}")
                    if time.monotonic() >= deadline:
                        pytest.fail("LocalService did not become ready")
                    time.sleep(0.05)
                    discovery = live_discovery(service.home)
                yield discovery
            finally:
                service.request_stop()
            exit_code = serving.result(timeout=15)
            if exit_code != 0:
                pytest.fail(f"LocalService stopped with code {exit_code}")
    finally:
        if previous_mask is not None:
            os.umask(previous_mask)
