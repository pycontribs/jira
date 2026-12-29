from __future__ import annotations

import pytest

from jira import JIRA

pytestmark = pytest.mark.unit


def test_import():
    """Test import of jira module."""
    import jira  # noqa: F401


@pytest.mark.parametrize(
    "kwargs, expected",
    [
        ({}, (0, 0, 0)),
        ({"server_version": (9, 12, 0)}, (9, 12, 0)),
    ],
)
def test_server_version_without_server_info(kwargs, expected):
    client = JIRA(get_server_info=False, **kwargs)

    assert client._version == expected


def test_server_info_overrides_server_version(monkeypatch):
    monkeypatch.setattr(
        JIRA, "server_info", lambda self: {"versionNumbers": [10, 3, 1]}
    )

    client = JIRA(server_version=(9, 12, 0))

    assert client._version == (10, 3, 1)
