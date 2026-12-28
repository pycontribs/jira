from __future__ import annotations

import json
from unittest import mock

import pytest

from jira import JIRA
from jira.resources import Issue

pytestmark = pytest.mark.unit


def test_import():
    """Test import of jira module."""
    import jira  # noqa: F401


def _make_issue():
    """Create an Issue bound to a mocked session for offline unit testing."""
    client = JIRA("http://jira.invalid", get_server_info=False)
    raw = {
        "id": "1",
        "key": "KEY-1",
        "self": "http://jira.invalid/rest/api/2/issue/1",
    }
    issue = Issue(client._options, mock.Mock(), raw=raw)
    issue._load = lambda url: None
    return issue


def test_issue_update_does_not_mutate_caller_dicts():
    """Issue.update must work on copies of ``fields`` and ``update`` (issue #2507).

    Reusing the same ``update`` dict across several calls must not accumulate
    repeated comment operations, and caller-owned dicts must remain unchanged.
    """
    issue = _make_issue()

    update: dict = {}
    for _ in range(3):
        issue.update(update=update, comment="done")
    assert update == {}

    fields = {"summary": "original"}
    issue.update(fields=fields, summary="changed", comment="a comment")
    assert fields == {"summary": "original"}


def test_issue_update_sends_expected_payload_without_mutating_nested_lists():
    """PUT payload has merged operations, while nested caller data stays intact."""
    issue = _make_issue()
    sent: list[dict] = []
    issue._session.put.side_effect = lambda url, data: sent.append(json.loads(data))

    caller_update = {"comment": [{"add": {"body": "existing"}}]}
    caller_fields = {"description": "initial"}

    issue.update(fields=caller_fields, update=caller_update, comment="new", summary="s")

    assert caller_update == {"comment": [{"add": {"body": "existing"}}]}
    assert caller_fields == {"description": "initial"}
    assert len(sent) == 1
    assert sent[0]["fields"]["summary"] == "s"
    assert sent[0]["fields"]["description"] == "initial"
    assert sent[0]["update"]["comment"] == [
        {"add": {"body": "existing"}},
        {"add": {"body": "new"}},
    ]
