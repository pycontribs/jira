from __future__ import annotations

import pytest

pytestmark = pytest.mark.unit


def test_import():
    """Test import of jira module."""
    import jira  # noqa: F401


def _reindex_client(page_text):
    from unittest import mock

    from jira import JIRA

    client = JIRA.__new__(JIRA)
    client._options = {"server": "https://jira.example.com", "headers": {}}
    client._session = mock.Mock()
    client.log = mock.Mock()
    client._session.get.return_value = mock.Mock(status_code=200, text=page_text)
    client._session.post.return_value = mock.Mock(
        text="<p>All issues are being re-indexed</p>"
    )
    return client


def test_reindex_posts_when_jira_asks_for_it():
    client = _reindex_client(
        "<html><p>To perform the re-index now, please go to the ...</p></html>"
    )
    assert client.reindex() is True
    client._session.post.assert_called_once()


def test_reindex_skips_when_not_needed():
    client = _reindex_client("<html><p>Nothing to do</p></html>")
    assert client.reindex() is True
    client._session.post.assert_not_called()


def test_reindex_does_not_post_when_already_running():
    client = _reindex_client("<html><p>All issues are being re-indexed</p></html>")
    assert client.reindex(force=True) is True
    client._session.post.assert_not_called()
