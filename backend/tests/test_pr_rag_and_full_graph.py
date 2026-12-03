from pathlib import Path
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.app import app
from app.db.session import Base, get_db


@pytest.fixture
def test_db_session():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool
    )
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    session = Session()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def client(test_db_session):
    def override_get_db():
        try:
            yield test_db_session
        finally:
            pass

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


@pytest.fixture
def repo_root():
    return Path(__file__).resolve().parent.parent.parent / "sample-repository"


def test_full_codebase_graph_and_pr_rag_chat(client, repo_root):
    # 1. Index sample repository
    index_res = client.post(
        "/api/repos/org/shop-repo/index",
        json={"directory_path": str(repo_root), "branch": "main"}
    )
    assert index_res.status_code == 200

    # 2. Verify Full Codebase Graph endpoint returns all files and symbols
    full_res = client.get("/api/repos/org/shop-repo/graph/full")
    assert full_res.status_code == 200
    full_data = full_res.json()
    assert full_data["total_graph_nodes"] >= 10
    assert full_data["returned_nodes"] == full_data["total_graph_nodes"]
    assert len(full_data["edges"]) > 0
    node_types = {n["data"]["nodeType"] for n in full_data["nodes"]}
    assert "File" in node_types
    assert "Function" in node_types

    # Verify node_type filter works on /graph/full
    func_only = client.get("/api/repos/org/shop-repo/graph/full?node_type=Function")
    assert func_only.status_code == 200
    assert all(n["data"]["nodeType"] == "Function" for n in func_only.json()["nodes"])

    # 3. Analyze a Pull Request touching src/database/database.js
    pr_res = client.post(
        "/api/repos/org/shop-repo/pulls/42/analyze",
        json={
            "pr_title": "Refactor database query connection pooling",
            "base_branch": "main",
            "changed_files": [{"filename": "src/database/database.js", "status": "modified"}],
        },
    )
    assert pr_res.status_code == 200
    assert pr_res.json()["total_affected"] > 0

    # 4. Ask the RAG chatbot about PR #42 and verify it retrieves PR impact + cited code
    chat_res = client.post(
        "/api/repos/org/shop-repo/chat",
        json={"query": "What files are affected in PR #42 and show cited code?"}
    )
    assert chat_res.status_code == 200
    chat_data = chat_res.json()
    ev_paths = [e["file_path"] for e in chat_data["retrieval_evidence"]]
    assert "PR #42" in ev_paths
    assert any("database.js" in p or "paymentService.js" in p for p in ev_paths)
    assert chat_data["answer"]

    # 5. Analyze a second historical PR with an older base_commit_sha and ask about ALL PRs
    pr2_res = client.post(
        "/api/repos/org/shop-repo/pulls/99/analyze",
        json={
            "pr_title": "Update checkout form validation",
            "base_branch": "main",
            "base_commit_sha": "old_historical_sha_0001",
            "changed_files": [{"filename": "src/components/PaymentForm.jsx", "status": "modified"}],
        },
    )
    assert pr2_res.status_code == 200

    all_pr_chat = client.post(
        "/api/repos/org/shop-repo/chat",
        json={"query": "List all PRs and all affected files across every PR with cited code"}
    )
    assert all_pr_chat.status_code == 200
    all_pr_data = all_pr_chat.json()
    all_ev_paths = [e["file_path"] for e in all_pr_data["retrieval_evidence"]]
    assert "PR #42" in all_ev_paths
    assert "PR #99" in all_ev_paths
    assert all_pr_data["answer"]

    # 6. Ask a broad codebase overview question
    overview_res = client.post(
        "/api/repos/org/shop-repo/chat",
        json={"query": "Summarize all files and architecture of this repository codebase"}
    )
    assert overview_res.status_code == 200
    ov_paths = [e["file_path"] for e in overview_res.json()["retrieval_evidence"]]
    assert "REPOSITORY_OVERVIEW.md" in ov_paths
