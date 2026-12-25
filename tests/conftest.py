"""Local, per-test write journal."""

import pytest

from custom_components.netcraze_dns.guard import WriteGuard


@pytest.fixture
def guard(tmp_path):
    return WriteGuard(tmp_path / "journal")
