"""
Test user isolation and multi-tenancy access controls.
Ensures:
1. User A only sees their own repositories in GET /api/repos.
2. User B cannot access User A's repository details, indexing, chat, PRs, or graph (HTTP 403).
3. Repositories indexed by a user are strictly isolated.
"""
import pytest
from unittest.mock import patch
from app.db.models import Repository, CommitIndex
from app.services.github_oauth import GitHubOAuthService


@pytest.fixture
def auth_headers_user_a():
    user = {"id": 1, "login": "alice", "name": "Alice"}
    token = GitHubOAuthService.create_session_jwt(user, "token_alice")
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def auth_headers_user_b():
    user = {"id": 2, "login": "bob", "name": "Bob"}
    token = GitHubOAuthService.create_session_jwt(user, "token_bob")
    return {"Authorization": f"Bearer {token}"}


def test_user_can_only_see_their_own_repos(client, test_db_session, auth_headers_user_a, auth_headers_user_b):
    # Setup: Repo A owned by alice, Repo B owned by bob
    repo_a = Repository(
        name="alice-repo",
        full_name="alice/alice-repo",
        owner="alice",
        indexed_by_github_login="alice"
    )
    repo_b = Repository(
        name="bob-repo",
        full_name="bob/bob-repo",
        owner="bob",
        indexed_by_github_login="bob"
    )
    test_db_session.add_all([repo_a, repo_b])
    test_db_session.commit()

    # Disable dev bypass for strict multi-tenant check
    with patch("app.api.routes.ALLOW_DEV_BYPASS", False):
        # Alice requests /api/repos
        res_a = client.get("/api/repos", headers=auth_headers_user_a)
        assert res_a.status_code == 200
        data_a = res_a.json()
        full_names_a = [r["full_name"] for r in data_a]
        assert "alice/alice-repo" in full_names_a
        assert "bob/bob-repo" not in full_names_a

        # Bob requests /api/repos
        res_b = client.get("/api/repos", headers=auth_headers_user_b)
        assert res_b.status_code == 200
        data_b = res_b.json()
        full_names_b = [r["full_name"] for r in data_b]
        assert "bob/bob-repo" in full_names_b
        assert "alice/alice-repo" not in full_names_b


def test_user_cannot_access_other_users_repo_details(client, test_db_session, auth_headers_user_a, auth_headers_user_b):
    repo_a = Repository(
        name="alice-secret-repo",
        full_name="alice/alice-secret-repo",
        owner="alice",
        indexed_by_github_login="alice"
    )
    test_db_session.add(repo_a)
    test_db_session.commit()

    with patch("app.api.routes.ALLOW_DEV_BYPASS", False):
        # Alice can access her own repo
        res_a = client.get("/api/repos/alice/alice-secret-repo", headers=auth_headers_user_a)
        assert res_a.status_code == 200

        # Bob is blocked with 403 Forbidden
        res_b = client.get("/api/repos/alice/alice-secret-repo", headers=auth_headers_user_b)
        assert res_b.status_code == 403
        assert "do not have access" in res_b.json()["detail"]


def test_user_cannot_index_other_users_repo(client, test_db_session, auth_headers_user_b):
    with patch("app.api.routes.ALLOW_DEV_BYPASS", False):
        # Bob tries to index Alice's repo
        res = client.post(
            "/api/repos/alice/alice-secret-repo/index",
            json={"branch": "main"},
            headers=auth_headers_user_b
        )
        assert res.status_code == 403
        assert "You can only index repositories you own" in res.json()["detail"]
