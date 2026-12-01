# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""The offline instructions must tell operators how to satisfy the shipped Compose profile."""

import re
from pathlib import Path

import pytest

from deploy.delivery.pack_images import installation_guide

pytestmark = pytest.mark.unit
ROOT = Path(__file__).resolve().parents[3]


@pytest.mark.parametrize("profile", ["online", "local", "postgres"])
def test_installation_guide_lists_required_compose_variables(profile):
    source = ROOT / "deploy/docker" / profile / "docker-compose.yml"
    required = set(re.findall(r"\$\{(\w+):\?", source.read_text()))
    guide = installation_guide(profile)
    assert required
    assert all(name in guide for name in required)
