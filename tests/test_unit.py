from __future__ import annotations

import pytest

pytestmark = pytest.mark.unit


def test_import():
    """Test import of jira module."""
    import jira  # noqa: F401


def _offline_client():
    from unittest import mock

    from jira import JIRA

    client = JIRA.__new__(JIRA)
    client._options = {"server": "https://jira.example.com", "agile_rest_path": "agile"}
    client._session = mock.Mock()
    client._fetch_pages = mock.Mock(return_value=[])
    client._get_url = mock.Mock(return_value="https://jira.example.com/x")
    client.deploymentType = "Server"
    return client


def test_sprints_extended_warns():
    client = _offline_client()
    with pytest.warns(DeprecationWarning, match="extended"):
        client.sprints(1, extended=True)


def test_create_board_project_ids_warns():
    from unittest import mock

    client = _offline_client()
    with (
        mock.patch("jira.client.json_loads", return_value={}),
        mock.patch("jira.client.Board"),
        pytest.warns(DeprecationWarning, match="project_ids"),
    ):
        client.create_board("board", 1, project_ids="PRJ")


def test_add_issues_to_epic_ignore_epics_warns():
    client = _offline_client()
    with pytest.warns(DeprecationWarning, match="ignore_epics"):
        client.add_issues_to_epic("EPIC-1", "ISSUE-1", ignore_epics=True)
