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


def test_short_term_rolling_summary_and_persistent_memory(client, repo_root, monkeypatch):
    from app.rag.generator import AnswerGenerator
    monkeypatch.setattr(
        AnswerGenerator,
        "_call_groq_llm",
        lambda self, *args, **kwargs: ""
    )
    # 1. Index sample repo
    idx_res = client.post(
        "/api/repos/org/shop-repo/index",
        json={"directory_path": str(repo_root), "branch": "main"}
    )
    assert idx_res.status_code == 200

    # 2. Save persistent memory fact
    mem_res = client.post(
        "/api/repos/org/shop-repo/memory",
        json={"fact": "Always highlight paymentService.js line numbers"}
    )
    assert mem_res.status_code == 200
    assert "Always highlight paymentService.js line numbers" in mem_res.json()["memories"]

    # 3. Verify follow-up resolution referencing previous messages ("in above")
    r1 = client.post(
        "/api/repos/org/shop-repo/chat",
        json={"query": "What does processPayment do?"}
    )
    assert r1.status_code == 200
    cid = r1.json()["conversation_id"]

    r2 = client.post(
        "/api/repos/org/shop-repo/chat",
        json={"query": "What database call is used in above?", "conversation_id": cid}
    )
    assert r2.status_code == 200
    assert "previous discussion" in r2.json()["resolved_query"] or "processPayment" in r2.json()["resolved_query"]
    assert r2.json()["memory_stats"]["total_messages"] == 4
    assert r2.json()["memory_stats"]["short_term_count"] == 4

    # 4. Run enough turns (> SHORT_TERM_WINDOW=20) to trigger automatic rolling summary
    for idx in range(9):
        r = client.post(
            "/api/repos/org/shop-repo/chat",
            json={"query": f"Turn {idx}: Which routes or tests relate to payment?", "conversation_id": cid}
        )
        assert r.status_code == 200
        data = r.json()

    assert data["memory_stats"]["total_messages"] == 22
    assert data["memory_stats"]["short_term_count"] == 20
    assert data["memory_stats"]["has_summary"] is True
    assert data["rolling_summary"]

    # 4. Verify chat list endpoint returns the conversation without internal memory/summary rows
    list_res = client.get("/api/repos/org/shop-repo/chats")
    assert list_res.status_code == 200
    chats = list_res.json()["chats"]
    assert len(chats) == 1
    assert chats[0]["conversation_id"] == cid
    assert chats[0]["has_summary"] is True

    # 5. Verify persistent memory stays intact across new chats and can be deleted
    get_mem = client.get("/api/repos/org/shop-repo/memory")
    assert get_mem.status_code == 200
    assert len(get_mem.json()["memories"]) == 1

    del_chat = client.delete(f"/api/repos/org/shop-repo/chat/{cid}")
    assert del_chat.status_code == 200
    assert len(client.get("/api/repos/org/shop-repo/chats").json()["chats"]) == 0
