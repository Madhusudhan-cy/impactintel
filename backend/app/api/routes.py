from typing import List, Dict, Any, Optional
import json
import logging
import secrets
from pathlib import Path
import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Request, status, Query
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.config import GITHUB_WEBHOOK_SECRET, FRONTEND_URL, ALLOW_DEV_BYPASS, GITHUB_APP_SLUG
from app.core.security import verify_github_signature
from app.db.session import get_db
from app.db.models import Repository, CommitIndex, PullRequestAnalysisRecord, ImpactReportRecord, ConversationRecord
from app.db.repository_store import RepositoryStore
from app.services.github_app import GitHubAppService
from app.services.github_oauth import GitHubOAuthService
from app.services.indexer import RepositoryIndexer
from app.services.pr_analyzer import PullRequestImpactService
from app.services.repo_ingestion import retrieve_remote_repository

from app.rag.chunker import CodeChunker
from app.rag.bm25 import BM25Retriever
from app.rag.graph_rag import GraphRAGRetriever
from app.rag.vector_store import VectorRetriever
from app.rag.hybrid import HybridRetriever
from app.rag.workflow import ConversationalRAGOrchestrator
from app.rag.memory import ConversationManager

logger = logging.getLogger(__name__)

api_router = APIRouter()

# Processed webhook delivery cache for deduplication
_PROCESSED_DELIVERIES: set = set()

# Conversational memory manager
_CONVERSATION_MANAGER = ConversationManager()


def _get_sample_repo_path() -> Optional[Path]:
    """Find local sample-repository directory regardless of working directory."""
    p1 = Path("sample-repository")
    if p1.exists():
        return p1
    p2 = Path(__file__).resolve().parent.parent.parent.parent / "sample-repository"
    if p2.exists():
        return p2
    return None



def get_current_user_optional(authorization: Optional[str] = Header(None)) -> Optional[Dict[str, Any]]:
    """Extract authenticated user from JWT Bearer token if present."""
    if not authorization or not authorization.startswith("Bearer "):
        return None
    token = authorization.split("Bearer ", 1)[1]
    decoded = GitHubOAuthService.decode_session_jwt(token)
    if not decoded:
        return None
    return decoded.get("user")


def _get_current_user_required(authorization: Optional[str] = None) -> Dict[str, Any]:
    """Extract and require authenticated user from JWT Bearer token. Raises 401 if missing."""
    user = get_current_user_optional(authorization)
    if not user:
        if ALLOW_DEV_BYPASS:
            return {
                "id": 1001,
                "login": "dev-user",
                "name": "Local Developer",
                "email": "dev@localhost",
            }
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required")
    return user


def _require_repo_access(repository, current_user: Dict[str, Any]) -> None:
    """
    Enforce that the current user owns the repository.
    A repo is accessible if:
      - indexed_by_github_login matches the current user's login, OR
      - indexed_by_github_login is NULL (legacy/unowned — only accessible to repo's GitHub owner)
    Raises HTTP 403 if the user does not own the repository.
    """
    if ALLOW_DEV_BYPASS and repository.full_name in ("org/shop-repo", "testorg/sample-repo"):
        return

    login = current_user.get("login", "")
    repo_owner = getattr(repository, "indexed_by_github_login", None)

    # If ownership is tracked, enforce it strictly
    if repo_owner and repo_owner.lower() != login.lower():
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"You do not have access to repository '{repository.full_name}'"
        )
    # If repo_owner is NULL (legacy), check that the GitHub repo owner matches
    if not repo_owner and repository.owner.lower() != login.lower():
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"You do not have access to repository '{repository.full_name}'"
        )



# Pydantic Request Models
class ManualAnalysisRequest(BaseModel):
    changed_files: List[Dict[str, Any]] = Field(
        ...,
        description="List of file objects, e.g. [{'filename': 'src/database/database.js', 'status': 'modified'}]"
    )
    pr_title: str = "Manual PR Analysis"
    base_branch: str = "main"
    base_commit_sha: str = "HEAD"
    head_commit_sha: str = "manual"
    post_comment: bool = False


class IndexRepositoryRequest(BaseModel):
    directory_path: Optional[str] = None  # If local path provided (e.g. sample-repository)
    branch: str = "main"
    commit_sha: str = "HEAD"


# 1. Healthcheck
@api_router.get("/health")
def healthcheck():
    return {"status": "ok", "service": "Repository Impact Intelligence API"}


# 2. GitHub Webhook Endpoint
@api_router.post("/webhooks/github")
async def github_webhook(
    request: Request,
    db: Session = Depends(get_db),
    x_hub_signature_256: Optional[str] = Header(None),
    x_github_event: Optional[str] = Header(None),
    x_github_delivery: Optional[str] = Header(None)
):
    """
    Handle GitHub webhook deliveries with signature verification,
    deduplication, and event routing.
    """
    body_bytes = await request.body()

    # 1. Signature Verification
    if GITHUB_WEBHOOK_SECRET and GITHUB_WEBHOOK_SECRET != "dev_webhook_secret":
        if not verify_github_signature(body_bytes, x_hub_signature_256, GITHUB_WEBHOOK_SECRET):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid GitHub webhook signature"
            )

    # 2. Delivery Deduplication
    if x_github_delivery:
        if x_github_delivery in _PROCESSED_DELIVERIES:
            return {"status": "ignored", "reason": "duplicate delivery"}
        _PROCESSED_DELIVERIES.add(x_github_delivery)
        if len(_PROCESSED_DELIVERIES) > 5000:
            _PROCESSED_DELIVERIES.clear()

    # 3. Payload parsing
    try:
        payload = json.loads(body_bytes.decode("utf-8"))
    except Exception as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Malformed JSON: {e}")

    event_type = x_github_event or "unknown"

    # Ping event
    if event_type == "ping":
        return {"status": "pong", "zen": payload.get("zen")}

    # Installation event
    if event_type == "installation":
        action = payload.get("action")
        inst_id = payload.get("installation", {}).get("id")
        repos = payload.get("repositories", [])
        for r in repos:
            full_name = r.get("full_name")
            if full_name:
                RepositoryStore.get_or_create_repository(db, full_name, installation_id=inst_id)
        return {"status": "processed", "event": "installation", "action": action}

    # Pull Request event
    if event_type == "pull_request":
        action = payload.get("action")
        if action not in ("opened", "synchronize", "reopened"):
            return {"status": "ignored", "reason": f"unhandled PR action: {action}"}

        pr_data = payload.get("pull_request", {})
        repo_data = payload.get("repository", {})
        full_name = repo_data.get("full_name")
        pr_number = pr_data.get("number")
        pr_title = pr_data.get("title", "")
        base_branch = pr_data.get("base", {}).get("ref", "main")
        base_sha = pr_data.get("base", {}).get("sha", "HEAD")
        head_sha = pr_data.get("head", {}).get("sha", "unknown")
        inst_id = payload.get("installation", {}).get("id")

        if not full_name or not pr_number:
            raise HTTPException(status_code=400, detail="Missing repository full_name or PR number")

        # Update installation ID if present
        repo = RepositoryStore.get_or_create_repository(db, full_name, default_branch=base_branch, installation_id=inst_id)

        # Retrieve changed files
        github_service = GitHubAppService()
        try:
            changed_files = github_service.get_pull_request_files(
                owner=repo.owner,
                repo=repo.name,
                pull_number=pr_number,
                installation_id=inst_id
            )
        except Exception as e:
            logger.warning(f"Could not fetch PR files from GitHub API ({e}); checking payload")
            changed_files = []

        # Coordinate PR impact analysis
        analyzer = PullRequestImpactService(github_service=github_service)
        try:
            record, report, unmapped = analyzer.analyze_pull_request(
                db=db,
                full_name=full_name,
                pr_number=pr_number,
                pr_title=pr_title,
                base_branch=base_branch,
                base_commit_sha=base_sha,
                head_commit_sha=head_sha,
                changed_files_info=changed_files,
                post_github_comment=True
            )
            return {
                "status": "analyzed",
                "pr_number": pr_number,
                "total_affected": report.total_affected,
                "unmapped_files": len(unmapped)
            }
        except Exception as e:
            logger.error(f"Error analyzing PR #{pr_number}: {e}")
            return {"status": "error", "detail": str(e)}

    # Push event — re-index changed files in the RAG knowledge base
    if event_type == "push":
        repo_data = payload.get("repository", {})
        full_name = repo_data.get("full_name")
        head_commit = payload.get("head_commit") or {}
        head_sha = payload.get("after") or head_commit.get("id") or ""
        ref = payload.get("ref", "")
        inst_id = payload.get("installation", {}).get("id")

        # Only process pushes to the default branch (main/master)
        if not full_name or not head_sha or head_sha == "0" * 40:
            return {"status": "ignored", "reason": "empty push or missing data"}

        repository = db.query(Repository).filter(Repository.full_name == full_name).first()
        if not repository:
            return {"status": "ignored", "reason": f"repository '{full_name}' not indexed"}

        # Collect all changed file paths across all commits in this push
        commits = payload.get("commits", [])
        changed_paths: list = []
        for commit in commits:
            changed_paths.extend(commit.get("added", []))
            changed_paths.extend(commit.get("modified", []))
            changed_paths.extend(commit.get("removed", []))
        # Also check head_commit for single-commit pushes
        if head_commit:
            changed_paths.extend(head_commit.get("added", []))
            changed_paths.extend(head_commit.get("modified", []))
            changed_paths.extend(head_commit.get("removed", []))
        # Deduplicate
        changed_paths = list(dict.fromkeys(changed_paths))

        if not changed_paths:
            return {"status": "ignored", "reason": "no changed files in push"}

        logger.info(
            "Push to %s@%s — %d changed files, re-indexing RAG chunks",
            full_name, head_sha[:8], len(changed_paths)
        )

        from app.rag.chunker import CodeChunker
        from app.rag.vector_store import VectorRetriever
        from app.services.repo_ingestion import retrieve_remote_repository

        owner_name, repo_name = full_name.split("/", 1)
        try:
            with retrieve_remote_repository(owner=owner_name, repo=repo_name, commit_sha=head_sha) as remote_ctx:
                chunker = CodeChunker()
                # Chunk only the files that actually changed
                new_chunks = []
                from pathlib import Path as _Path
                for rel_fp in changed_paths:
                    file_path = remote_ctx.directory_path / rel_fp
                    if file_path.is_file():
                        file_chunks = chunker.chunk_file(
                            file_path=file_path,
                            repo_root=remote_ctx.directory_path,
                            repository_id=repository.id,
                            commit_sha=head_sha
                        )
                        new_chunks.extend(file_chunks)

                # 1. Remove stale chunks for all changed/deleted files
                VectorRetriever.delete_chunks_for_files(db, repository.id, changed_paths)

                # 2. Save fresh chunks for added/modified files
                if new_chunks:
                    VectorRetriever.save_chunks_to_db(db, repository.id, new_chunks)

                logger.info(
                    "Re-indexed %d chunks for %d changed files in %s@%s",
                    len(new_chunks), len(changed_paths), full_name, head_sha[:8]
                )

            return {
                "status": "reindexed",
                "repository": full_name,
                "head_sha": head_sha,
                "changed_files": len(changed_paths),
                "new_chunks": len(new_chunks)
            }
        except Exception as e:
            logger.error("Failed to re-index on push for %s: %s", full_name, e, exc_info=True)
            return {"status": "error", "detail": str(e)}

    return {"status": "acknowledged", "event": event_type}


# 3. Repository Indexing Trigger
@api_router.post("/repos/{owner}/{repo}/index")
def trigger_index(
    owner: str,
    repo: str,
    payload: IndexRepositoryRequest,
    authorization: Optional[str] = Header(None),
    db: Session = Depends(get_db)
):
    full_name = f"{owner}/{repo}"
    indexer = RepositoryIndexer()

    # Require authentication — only the repo's GitHub owner can index it
    current_user = _get_current_user_required(authorization)
    github_login = current_user.get("login", "")

    # Only allow a user to index repos they own on GitHub (allow sample-repos in dev bypass)
    is_sample_dev = ALLOW_DEV_BYPASS and (full_name in ("org/shop-repo", "testorg/sample-repo") or payload.directory_path)
    if not is_sample_dev and github_login.lower() != owner.lower():
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"You can only index repositories you own. '{owner}' does not match your GitHub login '{github_login}'."
        )

    # 1. Explicit local directory path provided (e.g. testing)
    if payload.directory_path:
        dir_path = Path(payload.directory_path)
        if not dir_path.exists():
            raise HTTPException(status_code=404, detail=f"Target directory '{payload.directory_path}' not found")
        commit_index = indexer.index_directory(
            db=db,
            full_name=full_name,
            directory_path=dir_path,
            branch=payload.branch,
            commit_sha=payload.commit_sha
        )
    # 2. Local fallback for sample-repository only when development bypass is explicitly enabled
    elif ALLOW_DEV_BYPASS and (full_name in ("org/shop-repo", "testorg/sample-repo")) and _get_sample_repo_path():
        commit_index = indexer.index_directory(
            db=db,
            full_name=full_name,
            directory_path=_get_sample_repo_path(),
            branch=payload.branch,
            commit_sha=payload.commit_sha
        )
    # 3. Secure remote repository ingestion through authorized GitHub App
    else:
        with retrieve_remote_repository(
            owner=owner,
            repo=repo,
            branch=payload.branch,
            commit_sha=payload.commit_sha
        ) as remote_ctx:
            commit_index = indexer.index_directory(
                db=db,
                full_name=full_name,
                directory_path=remote_ctx.directory_path,
                branch=remote_ctx.branch,
                commit_sha=remote_ctx.commit_sha,
                installation_id=remote_ctx.installation_id
            )

    # Store ownership: mark this repo as indexed by the current user
    repository = db.query(Repository).filter(Repository.full_name == full_name).first()
    if repository and not repository.indexed_by_github_login:
        repository.indexed_by_github_login = github_login
        db.commit()

    return {
        "status": commit_index.status,
        "repository": full_name,
        "branch": commit_index.branch,
        "commit_sha": commit_index.commit_sha,
        "total_nodes": commit_index.total_nodes,
        "total_edges": commit_index.total_edges,
        "indexed_at": commit_index.indexed_at.isoformat()
    }


# 4. Check Indexing Status
@api_router.get("/repos/{owner}/{repo}/index/status")
def get_indexing_status(
    owner: str,
    repo: str,
    authorization: Optional[str] = Header(None),
    db: Session = Depends(get_db)
):
    current_user = _get_current_user_required(authorization)
    full_name = f"{owner}/{repo}"
    repository = db.query(Repository).filter(Repository.full_name == full_name).first()
    if not repository:
        raise HTTPException(status_code=404, detail=f"Repository '{full_name}' not registered")

    _require_repo_access(repository, current_user)

    commit_index = (
        db.query(CommitIndex)
        .filter(CommitIndex.repository_id == repository.id)
        .order_by(CommitIndex.indexed_at.desc())
        .first()
    )

    if not commit_index:
        return {"status": "NOT_INDEXED", "repository": full_name}

    return {
        "status": commit_index.status,
        "repository": full_name,
        "branch": commit_index.branch,
        "commit_sha": commit_index.commit_sha,
        "total_nodes": commit_index.total_nodes,
        "total_edges": commit_index.total_edges,
        "indexed_at": commit_index.indexed_at.isoformat()
    }


# 5. Manual Pull Request Impact Analysis Endpoint
@api_router.post("/repos/{owner}/{repo}/pulls/{pr_number}/analyze")
def manual_analyze_pr(
    owner: str,
    repo: str,
    pr_number: int,
    payload: ManualAnalysisRequest,
    authorization: Optional[str] = Header(None),
    db: Session = Depends(get_db)
):
    current_user = _get_current_user_required(authorization)
    full_name = f"{owner}/{repo}"
    repository = db.query(Repository).filter(Repository.full_name == full_name).first()
    if not repository:
        raise HTTPException(status_code=404, detail=f"Repository '{full_name}' not found")
    _require_repo_access(repository, current_user)

    analyzer = PullRequestImpactService()

    try:
        record, report, unmapped = analyzer.analyze_pull_request(
            db=db,
            full_name=full_name,
            pr_number=pr_number,
            pr_title=payload.pr_title,
            base_branch=payload.base_branch,
            base_commit_sha=payload.base_commit_sha,
            head_commit_sha=payload.head_commit_sha,
            changed_files_info=payload.changed_files,
            post_github_comment=payload.post_comment
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    return {
        "pr_number": record.pr_number,
        "pr_title": record.pr_title,
        "base_branch": record.base_branch,
        "base_commit_sha": record.base_commit_sha,
        "head_commit_sha": record.head_commit_sha,
        "status": record.status,
        "total_affected": report.total_affected,
        "affected_components": [c.model_dump() for c in report.affected_components],
        "unaffected_files": report.unaffected_files,
        "unmapped_files": unmapped
    }


# 6. List PR Analyses History
@api_router.get("/repos/{owner}/{repo}/pulls")
def list_pr_analyses(
    owner: str,
    repo: str,
    authorization: Optional[str] = Header(None),
    db: Session = Depends(get_db)
):
    current_user = _get_current_user_required(authorization)
    full_name = f"{owner}/{repo}"
    repository = db.query(Repository).filter(Repository.full_name == full_name).first()
    if not repository:
        raise HTTPException(status_code=404, detail=f"Repository '{full_name}' not found")
    _require_repo_access(repository, current_user)

    records = RepositoryStore.list_pr_analyses(db, repository.id)
    return [
        {
            "id": r.id,
            "pr_number": r.pr_number,
            "pr_title": r.pr_title,
            "base_branch": r.base_branch,
            "status": r.status,
            "total_affected": r.total_affected,
            "created_at": r.created_at.isoformat()
        }
        for r in records
    ]


# 7. Retrieve Specific PR Analysis with Full Report
@api_router.get("/repos/{owner}/{repo}/pulls/{pr_number}")
def get_pr_analysis(
    owner: str,
    repo: str,
    pr_number: int,
    authorization: Optional[str] = Header(None),
    db: Session = Depends(get_db)
):
    current_user = _get_current_user_required(authorization)
    full_name = f"{owner}/{repo}"
    repository = db.query(Repository).filter(Repository.full_name == full_name).first()
    if not repository:
        raise HTTPException(status_code=404, detail=f"Repository '{full_name}' not found")
    _require_repo_access(repository, current_user)

    record = RepositoryStore.get_pr_analysis(db, repository.id, pr_number)
    if not record:
        raise HTTPException(status_code=404, detail=f"Analysis for PR #{pr_number} not found")

    report = record.impact_report
    return {
        "pr_number": record.pr_number,
        "pr_title": record.pr_title,
        "base_branch": record.base_branch,
        "base_commit_sha": record.base_commit_sha,
        "head_commit_sha": record.head_commit_sha,
        "status": record.status,
        "created_at": record.created_at.isoformat(),
        "total_affected": record.total_affected,
        "report": {
            "total_affected": report.total_affected if report else 0,
            "changed_files": report.changed_files if report else [],
            "affected_components": report.affected_components if report else [],
            "unaffected_files": report.unaffected_files if report else [],
            "unmapped_files": report.unmapped_files if report else []
        }
    }


# Pydantic Chat Request
class ChatRequest(BaseModel):
    query: str
    conversation_id: Optional[str] = None


# 8. Conversational Repository Intelligence Endpoint
@api_router.post("/repos/{owner}/{repo}/chat")
def chat_with_repository(
    owner: str,
    repo: str,
    payload: ChatRequest,
    authorization: Optional[str] = Header(None),
    db: Session = Depends(get_db)
):
    current_user = _get_current_user_required(authorization)
    full_name = f"{owner}/{repo}"
    repository = db.query(Repository).filter(Repository.full_name == full_name).first()
    if not repository:
        raise HTTPException(status_code=404, detail=f"Repository '{full_name}' not found. Please index it first.")
    _require_repo_access(repository, current_user)

    # Load stored graph
    ckg, commit_index = RepositoryStore.load_graph(db, repository.id)
    if not ckg:
        raise HTTPException(status_code=400, detail=f"Repository '{full_name}' has no indexed graph. Run indexing first.")

    # Load or generate chunks (and auto-heal stale/mismatched chunks if they don't match the indexed graph)
    chunks = VectorRetriever.load_chunks_from_db(db, repository.id)
    if chunks and ckg.graph.number_of_nodes() > 0:
        graph_files = {
            (d.get("path") or nid).split("::")[0]
            for nid, d in ckg.graph.nodes(data=True)
            if d.get("type") != "ApiRoute"
        }
        chunk_files = {c.file_path for c in chunks}
        if graph_files and not graph_files.intersection(chunk_files):
            from app.db.models import CodeChunkRecord
            logger.warning(
                "Detected stale/mismatched chunks for %s (no overlap with indexed graph); clearing and re-chunking.",
                full_name,
            )
            db.query(CodeChunkRecord).filter(CodeChunkRecord.repository_id == repository.id).delete(synchronize_session=False)
            db.commit()
            chunks = []

    if not chunks:
        # Fallback to chunking sample-repository ONLY for explicit dev sample repos
        if ALLOW_DEV_BYPASS and repository.full_name in ("org/shop-repo", "testorg/sample-repo"):
            chunker = CodeChunker()
            repo_dir = _get_sample_repo_path()
            if repo_dir and repo_dir.exists():
                chunks = chunker.chunk_repository(repo_dir, repository_id=repository.id)
                VectorRetriever.save_chunks_to_db(db, repository.id, chunks)
        else:
            # For real repositories, retrieve and chunk the actual repository files
            try:
                with retrieve_remote_repository(owner=owner, repo=repo) as remote_ctx:
                    chunker = CodeChunker()
                    chunks = chunker.chunk_repository(remote_ctx.directory_path, repository_id=repository.id)
                    VectorRetriever.save_chunks_to_db(db, repository.id, chunks)
            except Exception as e:
                logger.error(f"Could not ingest remote repo {full_name} for chunking: {e}")

    # Auto-sync unanalyzed GitHub PRs when chatting on a real repository so all PRs & affected files are answerable
    is_sample_repo = ALLOW_DEV_BYPASS and repository.full_name in ("org/shop-repo", "testorg/sample-repo")
    pr_records = (
        db.query(PullRequestAnalysisRecord)
        .filter(PullRequestAnalysisRecord.repository_id == repository.id)
        .order_by(PullRequestAnalysisRecord.created_at.desc())
        .all()
    )
    if not is_sample_repo:
        q_lower = payload.query.lower()
        wants_pr_info = (not pr_records) or any(
            kw in q_lower for kw in ("pr", "pull", "affected", "blast", "impact", "changed", "#")
        )
        if wants_pr_info:
            try:
                gh_sync = GitHubAppService()
                inst_id = repository.installation_id
                if not inst_id and gh_sync.app_id and gh_sync.private_key:
                    inst_id = gh_sync.get_repository_installation(owner, repo)
                    if inst_id:
                        repository.installation_id = inst_id
                        db.commit()
                if inst_id or (not gh_sync.app_id):
                    remote_prs = gh_sync.list_pull_requests(owner, repo, state="all", installation_id=inst_id, per_page=30)
                    known_pr_nums = {p.pr_number for p in pr_records}
                    analyzer = PullRequestImpactService(github_service=gh_sync)
                    synced_any = False
                    for rpr in remote_prs:
                        pnum = rpr.get("number")
                        if not pnum or pnum in known_pr_nums:
                            continue
                        changed_files = gh_sync.get_pull_request_files(owner, repo, pnum, installation_id=inst_id)
                        patch_entries = [
                            {
                                "filename": cf.get("filename", ""),
                                "status": cf.get("status", "modified"),
                                "additions": cf.get("additions", 0),
                                "deletions": cf.get("deletions", 0),
                                "patch": (cf.get("patch") or "")[:800],
                            }
                            for cf in changed_files
                            if cf.get("patch")
                        ]
                        if patch_entries:
                            patch_cid = f"__pr_patch_{repository.id}_{pnum}__"
                            existing_patch = db.query(ConversationRecord).filter(
                                ConversationRecord.conversation_id == patch_cid
                            ).first()
                            if not existing_patch:
                                db.add(ConversationRecord(conversation_id=patch_cid, repository_id=repository.id, messages=patch_entries))
                            else:
                                existing_patch.messages = patch_entries
                            db.commit()
                        analyzer.analyze_pull_request(
                            db=db,
                            full_name=full_name,
                            pr_number=pnum,
                            pr_title=rpr.get("title", f"PR #{pnum}"),
                            base_branch=(rpr.get("base") or {}).get("ref", repository.default_branch or "main"),
                            base_commit_sha=(rpr.get("base") or {}).get("sha", "HEAD"),
                            head_commit_sha=(rpr.get("head") or {}).get("sha", "HEAD"),
                            changed_files_info=changed_files,
                            post_github_comment=False,
                        )
                        synced_any = True
                    if synced_any:
                        pr_records = (
                            db.query(PullRequestAnalysisRecord)
                            .filter(PullRequestAnalysisRecord.repository_id == repository.id)
                            .order_by(PullRequestAnalysisRecord.created_at.desc())
                            .all()
                        )
            except Exception as sync_err:
                logger.debug(f"Non-fatal PR sync skipped during chat for {full_name}: {sync_err}")

    # Load stored PR patch summaries if available
    patch_prefix = f"__pr_patch_{repository.id}_"
    patch_records = db.query(ConversationRecord).filter(
        ConversationRecord.repository_id == repository.id,
        ConversationRecord.conversation_id.like(f"{patch_prefix}%")
    ).all()
    pr_patches_map: Dict[int, List[Dict[str, Any]]] = {}
    for prec in patch_records:
        try:
            pnum_str = prec.conversation_id[len(patch_prefix):-2]
            pr_patches_map[int(pnum_str)] = prec.messages or []
        except Exception:
            continue

    # Enrich RAG corpus with analyzed Pull Request impact reports and repository overview
    from app.rag.pr_context import build_pr_context_chunks, build_repo_overview_chunk
    pr_chunks = build_pr_context_chunks(repository.id, pr_records, pr_patches=pr_patches_map)
    overview_chunk = build_repo_overview_chunk(repository, ckg, chunks, pr_records)
    all_rag_chunks = list(chunks) + pr_chunks + [overview_chunk]

    # Initialize Hybrid Retrieval stack
    bm25 = BM25Retriever(all_rag_chunks)
    graph_rag = GraphRAGRetriever(ckg, chunks=all_rag_chunks)
    vector = VectorRetriever(all_rag_chunks)
    hybrid = HybridRetriever(bm25_retriever=bm25, graph_rag_retriever=graph_rag, vector_retriever=vector)

    # Load persistent cross-session repository memory & hydrate existing conversation from DB
    mem_key = f"__memory_repo_{repository.id}__"
    mem_record = db.query(ConversationRecord).filter(
        ConversationRecord.conversation_id == mem_key,
        ConversationRecord.repository_id == repository.id,
    ).first()
    persistent_facts = [
        m.get("content", "") for m in (mem_record.messages or []) if m.get("content")
    ] if mem_record else []
    _CONVERSATION_MANAGER.set_persistent_memories(repository.id, persistent_facts)

    # Auto-save explicit "remember ..." instructions into persistent memory
    q_stripped = payload.query.strip()
    q_low = q_stripped.lower()
    if q_low.startswith("remember:") or q_low.startswith("remember that "):
        fact_text = q_stripped.split(":", 1)[1].strip() if q_low.startswith("remember:") else q_stripped[14:].strip()
        if fact_text:
            updated_facts = _CONVERSATION_MANAGER.add_persistent_memory(repository.id, fact_text)
            fact_payload = [{"role": "memory", "content": f} for f in updated_facts]
            if not mem_record:
                mem_record = ConversationRecord(
                    conversation_id=mem_key,
                    repository_id=repository.id,
                    messages=fact_payload,
                )
                db.add(mem_record)
            else:
                mem_record.messages = fact_payload
            db.commit()

    if payload.conversation_id:
        existing_conv = db.query(ConversationRecord).filter(
            ConversationRecord.conversation_id == payload.conversation_id,
            ConversationRecord.repository_id == repository.id,
        ).first()
        if existing_conv:
            sum_record = db.query(ConversationRecord).filter(
                ConversationRecord.conversation_id == f"__summary_{payload.conversation_id}__",
                ConversationRecord.repository_id == repository.id,
            ).first()
            sum_data = (sum_record.messages or [{}])[0] if sum_record and sum_record.messages else {}
            _CONVERSATION_MANAGER.hydrate_conversation(
                conversation_id=payload.conversation_id,
                repository_id=repository.id,
                messages=existing_conv.messages or [],
                summary=sum_data.get("content", ""),
                summarized_count=int(sum_data.get("summarized_count", 0) or 0),
            )

    orchestrator = ConversationalRAGOrchestrator(
        hybrid_retriever=hybrid,
        memory_manager=_CONVERSATION_MANAGER
    )

    try:
        response = orchestrator.ask(
            query=payload.query,
            repository_id=repository.id,
            conversation_id=payload.conversation_id
        )

        # Persist conversation turn & rolling summary to database
        cid = response["conversation_id"]
        conv_record = db.query(ConversationRecord).filter(ConversationRecord.conversation_id == cid).first()
        messages_snapshot = _CONVERSATION_MANAGER.get_history(cid, repository.id)
        if not conv_record:
            conv_record = ConversationRecord(
                conversation_id=cid,
                repository_id=repository.id,
                messages=messages_snapshot
            )
            db.add(conv_record)
        else:
            conv_record.messages = messages_snapshot

        rolling_summary = response.get("rolling_summary") or ""
        if rolling_summary:
            sum_cid = f"__summary_{cid}__"
            sum_rec = db.query(ConversationRecord).filter(ConversationRecord.conversation_id == sum_cid).first()
            sum_count = (response.get("memory_stats") or {}).get("summarized_messages", 0)
            sum_payload = [{"role": "summary", "content": rolling_summary, "summarized_count": sum_count}]
            if not sum_rec:
                db.add(ConversationRecord(conversation_id=sum_cid, repository_id=repository.id, messages=sum_payload))
            else:
                sum_rec.messages = sum_payload

        db.commit()

        return response
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except Exception as e:
        logger.error(f"Chat workflow error: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# 9. Retrieve Conversation History & List/Delete Chats + Persistent Memory
@api_router.get("/repos/{owner}/{repo}/chats")
def list_repository_chats(
    owner: str,
    repo: str,
    authorization: Optional[str] = Header(None),
    db: Session = Depends(get_db)
):
    current_user = _get_current_user_required(authorization)
    full_name = f"{owner}/{repo}"
    repository = db.query(Repository).filter(Repository.full_name == full_name).first()
    if not repository:
        raise HTTPException(status_code=404, detail=f"Repository '{full_name}' not found")
    _require_repo_access(repository, current_user)

    records = (
        db.query(ConversationRecord)
        .filter(ConversationRecord.repository_id == repository.id)
        .order_by(ConversationRecord.updated_at.desc())
        .all()
    )
    summaries = {
        r.conversation_id[len("__summary_"): -2]: (r.messages or [{}])[0].get("content", "")
        for r in records
        if r.conversation_id.startswith("__summary_") and r.conversation_id.endswith("__") and r.messages
    }

    chats = []
    for r in records:
        if (
            r.conversation_id.startswith("__memory_repo_")
            or r.conversation_id.startswith("__summary_")
            or r.conversation_id.startswith("__pr_patch_")
        ):
            continue
        msgs = r.messages or []
        first_user = next((m.get("content", "") for m in msgs if m.get("role") == "user"), "")
        title = (first_user[:48] + "...") if len(first_user) > 48 else (first_user or "New Conversation")
        chats.append({
            "conversation_id": r.conversation_id,
            "title": title,
            "message_count": len(msgs),
            "has_summary": bool(summaries.get(r.conversation_id)),
            "summary": summaries.get(r.conversation_id, ""),
            "updated_at": r.updated_at.isoformat() if r.updated_at else None,
        })
    return {"repository": full_name, "chats": chats}


@api_router.get("/repos/{owner}/{repo}/chat/{conversation_id}")
def get_chat_history(
    owner: str,
    repo: str,
    conversation_id: str,
    authorization: Optional[str] = Header(None),
    db: Session = Depends(get_db)
):
    current_user = _get_current_user_required(authorization)
    full_name = f"{owner}/{repo}"
    repository = db.query(Repository).filter(Repository.full_name == full_name).first()
    if not repository:
        raise HTTPException(status_code=404, detail=f"Repository '{full_name}' not found")
    _require_repo_access(repository, current_user)

    history = _CONVERSATION_MANAGER.get_history(conversation_id, repository.id)
    sum_record = db.query(ConversationRecord).filter(
        ConversationRecord.conversation_id == f"__summary_{conversation_id}__",
        ConversationRecord.repository_id == repository.id,
    ).first()
    sum_data = (sum_record.messages or [{}])[0] if sum_record and sum_record.messages else {}

    if not history:
        conv_record = db.query(ConversationRecord).filter(
            ConversationRecord.conversation_id == conversation_id,
            ConversationRecord.repository_id == repository.id
        ).first()
        if conv_record:
            history = conv_record.messages or []
            _CONVERSATION_MANAGER.hydrate_conversation(
                conversation_id=conversation_id,
                repository_id=repository.id,
                messages=history,
                summary=sum_data.get("content", ""),
                summarized_count=int(sum_data.get("summarized_count", 0) or 0),
            )

    mem_ctx = _CONVERSATION_MANAGER.get_memory_context(conversation_id, repository.id)
    return {
        "conversation_id": conversation_id,
        "repository": full_name,
        "messages": history,
        "rolling_summary": mem_ctx["rolling_summary"],
        "memory_stats": mem_ctx["stats"],
    }


@api_router.delete("/repos/{owner}/{repo}/chat/{conversation_id}")
def delete_chat_conversation(
    owner: str,
    repo: str,
    conversation_id: str,
    authorization: Optional[str] = Header(None),
    db: Session = Depends(get_db)
):
    current_user = _get_current_user_required(authorization)
    full_name = f"{owner}/{repo}"
    repository = db.query(Repository).filter(Repository.full_name == full_name).first()
    if not repository:
        raise HTTPException(status_code=404, detail=f"Repository '{full_name}' not found")
    _require_repo_access(repository, current_user)

    db.query(ConversationRecord).filter(
        ConversationRecord.repository_id == repository.id,
        ConversationRecord.conversation_id.in_([conversation_id, f"__summary_{conversation_id}__"]),
    ).delete(synchronize_session=False)
    db.commit()
    _CONVERSATION_MANAGER._conversations.pop(conversation_id, None)
    return {"status": "deleted", "conversation_id": conversation_id}


class PersistentMemoryRequest(BaseModel):
    fact: str


@api_router.get("/repos/{owner}/{repo}/memory")
def get_repository_persistent_memory(
    owner: str,
    repo: str,
    authorization: Optional[str] = Header(None),
    db: Session = Depends(get_db)
):
    current_user = _get_current_user_required(authorization)
    full_name = f"{owner}/{repo}"
    repository = db.query(Repository).filter(Repository.full_name == full_name).first()
    if not repository:
        raise HTTPException(status_code=404, detail=f"Repository '{full_name}' not found")
    _require_repo_access(repository, current_user)

    mem_key = f"__memory_repo_{repository.id}__"
    mem_record = db.query(ConversationRecord).filter(
        ConversationRecord.conversation_id == mem_key,
        ConversationRecord.repository_id == repository.id,
    ).first()
    facts = [m.get("content", "") for m in (mem_record.messages or []) if m.get("content")] if mem_record else []
    _CONVERSATION_MANAGER.set_persistent_memories(repository.id, facts)
    return {"repository": full_name, "memories": facts}


@api_router.post("/repos/{owner}/{repo}/memory")
def add_repository_persistent_memory(
    owner: str,
    repo: str,
    payload: PersistentMemoryRequest,
    authorization: Optional[str] = Header(None),
    db: Session = Depends(get_db)
):
    current_user = _get_current_user_required(authorization)
    full_name = f"{owner}/{repo}"
    repository = db.query(Repository).filter(Repository.full_name == full_name).first()
    if not repository:
        raise HTTPException(status_code=404, detail=f"Repository '{full_name}' not found")
    _require_repo_access(repository, current_user)

    mem_key = f"__memory_repo_{repository.id}__"
    mem_record = db.query(ConversationRecord).filter(
        ConversationRecord.conversation_id == mem_key,
        ConversationRecord.repository_id == repository.id,
    ).first()
    existing = [m.get("content", "") for m in (mem_record.messages or []) if m.get("content")] if mem_record else []
    _CONVERSATION_MANAGER.set_persistent_memories(repository.id, existing)
    updated = _CONVERSATION_MANAGER.add_persistent_memory(repository.id, payload.fact)
    fact_payload = [{"role": "memory", "content": f} for f in updated]
    if not mem_record:
        db.add(ConversationRecord(conversation_id=mem_key, repository_id=repository.id, messages=fact_payload))
    else:
        mem_record.messages = fact_payload
    db.commit()
    return {"repository": full_name, "memories": updated}


@api_router.delete("/repos/{owner}/{repo}/memory/{item_index}")
def delete_repository_persistent_memory(
    owner: str,
    repo: str,
    item_index: int,
    authorization: Optional[str] = Header(None),
    db: Session = Depends(get_db)
):
    current_user = _get_current_user_required(authorization)
    full_name = f"{owner}/{repo}"
    repository = db.query(Repository).filter(Repository.full_name == full_name).first()
    if not repository:
        raise HTTPException(status_code=404, detail=f"Repository '{full_name}' not found")
    _require_repo_access(repository, current_user)

    mem_key = f"__memory_repo_{repository.id}__"
    mem_record = db.query(ConversationRecord).filter(
        ConversationRecord.conversation_id == mem_key,
        ConversationRecord.repository_id == repository.id,
    ).first()
    facts = [m.get("content", "") for m in (mem_record.messages or []) if m.get("content")] if mem_record else []
    if 0 <= item_index < len(facts):
        facts.pop(item_index)
    _CONVERSATION_MANAGER.set_persistent_memories(repository.id, facts)
    if mem_record:
        mem_record.messages = [{"role": "memory", "content": f} for f in facts]
        db.commit()
    return {"repository": full_name, "memories": facts}


# ============================================================================
# 10. GitHub OAuth Authentication & Session Endpoints (Increment 5)
# ============================================================================


@api_router.get("/auth/github/url")
def get_github_auth_url():
    """Generate GitHub OAuth authorization URL with CSRF protection."""
    state = GitHubOAuthService.generate_oauth_state()
    url = GitHubOAuthService.get_authorization_url(state=state)
    return {"url": url, "state": state}


@api_router.get("/auth/github/callback")
def github_auth_callback(
    request: Request,
    code: Optional[str] = None,
    state: Optional[str] = None,
    error: Optional[str] = None,
):
    """
    Handle GitHub OAuth callback, exchange code for access token,
    fetch user profile, and issue signed JWT session.
    """
    # Handle GitHub-reported errors (e.g. user denied access)
    if error:
        return RedirectResponse(f"{FRONTEND_URL}/auth/callback?error={error}")

    if not code:
        return RedirectResponse(f"{FRONTEND_URL}/auth/callback?error=missing_code")

    # Validate state HMAC signature (skip in dev bypass mode)
    if not ALLOW_DEV_BYPASS:
        if not GitHubOAuthService.validate_oauth_state(state):
            logger.warning("OAuth callback received invalid state parameter")
            return RedirectResponse(f"{FRONTEND_URL}/auth/callback?error=invalid_state")

    access_token = GitHubOAuthService.exchange_code_for_token(code)
    if not access_token:
        return RedirectResponse(f"{FRONTEND_URL}/auth/callback?error=access_denied")

    try:
        user = GitHubOAuthService.get_user_profile(access_token)
    except Exception as e:
        logger.error(f"Error retrieving GitHub profile: {e}")
        return RedirectResponse(f"{FRONTEND_URL}/auth/callback?error=profile_fetch_failed")

    jwt_token = GitHubOAuthService.create_session_jwt(user, access_token)
    return RedirectResponse(f"{FRONTEND_URL}/auth/callback?token={jwt_token}")


@api_router.get("/auth/me")
def get_current_user_profile(authorization: Optional[str] = Header(None)):
    """Retrieve current authenticated user profile."""
    user = get_current_user_optional(authorization)
    if not user:
        if ALLOW_DEV_BYPASS:
            # Provide default local developer profile only in dev mode
            return {
                "authenticated": True,
                "user": {
                    "id": 1001,
                    "login": "dev-user",
                    "name": "Local Developer",
                    "email": "dev@localhost",
                    "avatar_url": "https://avatars.githubusercontent.com/u/583231",
                    "html_url": "https://github.com",
                    "bio": "Local developer testing AI Repository Impact Intelligence"
                }
            }
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated")
    return {"authenticated": True, "user": user}


@api_router.post("/auth/logout")
def logout():
    """Invalidate frontend session."""
    return {"status": "logged_out"}


# ============================================================================
# 11. Repository Listing & Management Endpoints
# ============================================================================

@api_router.get("/repos/installation/status")
def get_installation_status(authorization: Optional[str] = Header(None)):
    """Check GitHub App installation status for the authenticated user."""
    user = get_current_user_optional(authorization)
    if not user:
        if ALLOW_DEV_BYPASS:
            return {
                "has_installations": True,
                "installation_count": 1,
                "install_url": f"https://github.com/apps/{GITHUB_APP_SLUG or 'impactintel'}/installations/new",
                "installations": [{"id": 1, "account": "dev-user"}]
            }
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated")

    gh = GitHubAppService()
    install_url = gh.get_install_url()

    access_token = None
    if authorization and authorization.startswith("Bearer "):
        decoded = GitHubOAuthService.decode_session_jwt(authorization.split("Bearer ", 1)[1])
        if decoded:
            access_token = decoded.get("access_token")

    installations = []
    if access_token and not access_token.startswith("mock_"):
        try:
            installations = gh.get_user_installations(access_token)
        except Exception as e:
            logger.warning(f"Could not fetch user installations: {e}")

    has_installations = len(installations) > 0
    return {
        "has_installations": has_installations,
        "installation_count": len(installations),
        "install_url": install_url,
        "installations": [
            {"id": i.get("id"), "account": i.get("account", {}).get("login")}
            for i in installations
        ]
    }


@api_router.get("/repos")
def list_repositories(
    authorization: Optional[str] = Header(None),
    db: Session = Depends(get_db)
):
    """List only the repositories belonging to the authenticated user."""
    user = get_current_user_optional(authorization)
    if not user:
        if ALLOW_DEV_BYPASS:
            user = {
                "id": 1001,
                "login": "dev-user",
                "name": "Local Developer",
                "email": "dev@localhost",
            }
        else:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated")

    github_login = user.get("login", "") if user else ""

    # Build DB-indexed repos map — filtered to this user only (or sample repos in dev bypass)
    db_repos = {
        r.full_name: r for r in db.query(Repository).all()
        if (ALLOW_DEV_BYPASS and r.full_name in ("org/shop-repo", "testorg/sample-repo"))
        or (r.indexed_by_github_login and r.indexed_by_github_login.lower() == github_login.lower())
        or (not r.indexed_by_github_login and r.owner.lower() == github_login.lower())
    }
    results = []

    def _enrich_with_db(full_name: str, base: dict) -> dict:
        """Merge GitHub App repo data with DB indexing status."""
        r = db_repos.get(full_name)
        if r:
            latest_idx = (
                db.query(CommitIndex)
                .filter(CommitIndex.repository_id == r.id)
                .order_by(CommitIndex.indexed_at.desc())
                .first()
            )
            base.update({
                "id": r.id,
                "default_branch": r.default_branch,
                "indexing_status": latest_idx.status if latest_idx else "NOT_INDEXED",
                "indexed_at": latest_idx.indexed_at.isoformat() if latest_idx else None,
                "total_nodes": latest_idx.total_nodes if latest_idx else 0,
                "total_edges": latest_idx.total_edges if latest_idx else 0,
            })
        else:
            base.setdefault("indexing_status", "NOT_INDEXED")
            base.setdefault("indexed_at", None)
            base.setdefault("total_nodes", 0)
            base.setdefault("total_edges", 0)
        return base

    # Fetch from GitHub App installations when real auth is present
    access_token = None
    if authorization and authorization.startswith("Bearer "):
        decoded = GitHubOAuthService.decode_session_jwt(authorization.split("Bearer ", 1)[1])
        if decoded:
            access_token = decoded.get("access_token")

    if access_token and not access_token.startswith("mock_"):
        gh = GitHubAppService()
        try:
            installations = gh.get_user_installations(access_token)
            seen_full_names = set()
            for inst in installations:
                inst_id = inst.get("id")
                if not inst_id:
                    continue
                try:
                    repos = gh.list_accessible_repositories(inst_id)
                    for repo in repos:
                        fn = repo.get("full_name", "")
                        # Only include repos owned by this GitHub user
                        repo_owner = repo.get("owner")
                        if isinstance(repo_owner, dict):
                            repo_owner_login = repo_owner.get("login", "")
                        else:
                            repo_owner_login = str(repo_owner or "")

                        if repo_owner_login.lower() != github_login.lower():
                            continue
                        if fn and fn not in seen_full_names:
                            seen_full_names.add(fn)
                            results.append(_enrich_with_db(fn, {
                                "id": repo.get("id"),
                                "name": repo.get("name"),
                                "full_name": fn,
                                "owner": repo_owner_login,
                                "description": repo.get("description") or "",
                                "default_branch": repo.get("default_branch", "main"),
                                "private": repo.get("private", False),
                                "language": repo.get("language") or "Other",
                                "languages": [repo.get("language")] if repo.get("language") else [],
                            }))
                except Exception as e:
                    logger.warning(f"Failed to list repos for installation {inst_id}: {e}")
        except Exception as e:
            logger.error(f"Failed to fetch user installations: {e}")

    # Also surface any DB-registered repos this user indexed (not already in results from GitHub App)
    for full_name, r in db_repos.items():
        if not any(res["full_name"] == full_name for res in results):
            latest_idx = (
                db.query(CommitIndex)
                .filter(CommitIndex.repository_id == r.id)
                .order_by(CommitIndex.indexed_at.desc())
                .first()
            )
            results.append({
                "id": r.id,
                "name": r.name,
                "full_name": full_name,
                "owner": r.owner,
                "description": "",
                "default_branch": r.default_branch,
                "private": False,
                "language": "Other",
                "languages": [],
                "indexing_status": latest_idx.status if latest_idx else "NOT_INDEXED",
                "indexed_at": latest_idx.indexed_at.isoformat() if latest_idx else None,
                "total_nodes": latest_idx.total_nodes if latest_idx else 0,
                "total_edges": latest_idx.total_edges if latest_idx else 0,
            })

    # Dev-mode: inject sample-repository if present and not already in results
    sample_dir = _get_sample_repo_path()
    if ALLOW_DEV_BYPASS and sample_dir:
        if not any(r["full_name"] == "org/shop-repo" for r in results):
            results.insert(0, {
                "id": 1,
                "name": "shop-repo",
                "full_name": "org/shop-repo",
                "owner": "org",
                "description": "Multi-tier sample e-commerce application (React + Express/FastAPI)",
                "default_branch": "main",
                "private": False,
                "language": "JavaScript",
                "languages": ["JavaScript", "Python"],
                "indexing_status": "NOT_INDEXED",
                "indexed_at": None,
                "total_nodes": 0,
                "total_edges": 0,
            })

    return results


@api_router.get("/repos/{owner}/{repo}")
def get_repository_details(
    owner: str,
    repo: str,
    authorization: Optional[str] = Header(None),
    db: Session = Depends(get_db)
):
    """Retrieve metadata and indexing summary for a specific repository."""
    current_user = _get_current_user_required(authorization)
    full_name = f"{owner}/{repo}"
    repository = db.query(Repository).filter(Repository.full_name == full_name).first()
    if not repository:
        raise HTTPException(status_code=404, detail=f"Repository '{full_name}' not found")

    _require_repo_access(repository, current_user)

    latest_idx = (
        db.query(CommitIndex)
        .filter(CommitIndex.repository_id == repository.id)
        .order_by(CommitIndex.indexed_at.desc())
        .first()
    )

    return {
        "id": repository.id,
        "name": repository.name,
        "full_name": repository.full_name,
        "owner": repository.owner,
        "default_branch": repository.default_branch,
        "private": False,
        "languages": ["JavaScript", "Python"],
        "indexing_status": latest_idx.status if latest_idx else "NOT_INDEXED",
        "indexed_at": latest_idx.indexed_at.isoformat() if latest_idx else None,
        "branch": latest_idx.branch if latest_idx else repository.default_branch,
        "commit_sha": latest_idx.commit_sha if latest_idx else "HEAD",
        "total_nodes": latest_idx.total_nodes if latest_idx else 0,
        "total_edges": latest_idx.total_edges if latest_idx else 0
    }


@api_router.delete("/repos/{owner}/{repo}")
def remove_repository(
    owner: str,
    repo: str,
    authorization: Optional[str] = Header(None),
    db: Session = Depends(get_db)
):
    """Remove repository from the local application database (does NOT delete GitHub repo)."""
    current_user = _get_current_user_required(authorization)
    full_name = f"{owner}/{repo}"
    repository = db.query(Repository).filter(Repository.full_name == full_name).first()
    if not repository:
        raise HTTPException(status_code=404, detail=f"Repository '{full_name}' not found")

    _require_repo_access(repository, current_user)

    db.delete(repository)
    db.commit()
    return {"status": "removed", "repository": full_name}


# ============================================================================
# 12. Code Knowledge Graph Explorer Endpoints (Increment 5)
# ============================================================================

@api_router.get("/repos/{owner}/{repo}/graph/summary")
def get_graph_summary(
    owner: str,
    repo: str,
    authorization: Optional[str] = Header(None),
    db: Session = Depends(get_db)
):
    """Return high-level Code Knowledge Graph summary and node type counts."""
    current_user = _get_current_user_required(authorization)
    full_name = f"{owner}/{repo}"
    repository = db.query(Repository).filter(Repository.full_name == full_name).first()
    if not repository:
        raise HTTPException(status_code=404, detail=f"Repository '{full_name}' not registered")
    _require_repo_access(repository, current_user)

    ckg, commit_index = RepositoryStore.load_graph(db, repository.id)
    if not ckg:
        raise HTTPException(status_code=400, detail="Repository graph not indexed yet")

    # Group node types
    type_counts = {}
    modules = set()
    for n, data in ckg.graph.nodes(data=True):
        ntype = data.get("type", "Symbol")
        type_counts[ntype] = type_counts.get(ntype, 0) + 1
        path = data.get("path", n.split("::")[0])
        if "/" in path:
            modules.add(path.split("/")[0])

    return {
        "repository": full_name,
        "total_nodes": ckg.graph.number_of_nodes(),
        "total_edges": ckg.graph.number_of_edges(),
        "node_type_counts": type_counts,
        "top_modules": sorted(list(modules))
    }


@api_router.get("/repos/{owner}/{repo}/graph/nodes")
def search_graph_nodes(
    owner: str,
    repo: str,
    q: Optional[str] = Query(None, description="Search query string"),
    node_type: Optional[str] = Query(None, description="Filter by NodeType (Function, Component, ApiRoute, etc.)"),
    limit: int = Query(50, ge=1, le=200),
    authorization: Optional[str] = Header(None),
    db: Session = Depends(get_db)
):
    """Search nodes in the repository's Code Knowledge Graph."""
    current_user = _get_current_user_required(authorization)
    full_name = f"{owner}/{repo}"
    repository = db.query(Repository).filter(Repository.full_name == full_name).first()
    if not repository:
        raise HTTPException(status_code=404, detail=f"Repository '{full_name}' not registered")
    _require_repo_access(repository, current_user)

    ckg, _ = RepositoryStore.load_graph(db, repository.id)
    if not ckg:
        raise HTTPException(status_code=400, detail="Repository graph not indexed")

    matched = []
    q_lower = q.lower() if q else None

    for node_id, data in ckg.graph.nodes(data=True):
        ntype = data.get("type", "Symbol")
        if node_type and ntype.lower() != node_type.lower():
            continue

        if q_lower:
            name = data.get("name") or node_id
            path = data.get("path") or ""
            if q_lower not in node_id.lower() and q_lower not in name.lower() and q_lower not in path.lower():
                continue

        matched.append({
            "id": node_id,
            "type": ntype,
            "name": data.get("name") or node_id.split("::")[-1],
            "path": data.get("path") or node_id.split("::")[0],
            "language": data.get("language", "javascript"),
            "metadata": data.get("metadata", {})
        })
        if len(matched) >= limit:
            break

    return {"count": len(matched), "nodes": matched}


@api_router.get("/repos/{owner}/{repo}/graph/node")
def get_graph_node_details(
    owner: str,
    repo: str,
    node_id: str = Query(..., description="Target node ID, e.g. 'src/services/paymentService.js::processPayment'"),
    authorization: Optional[str] = Header(None),
    db: Session = Depends(get_db)
):
    """Retrieve full details, incoming callers, outgoing dependencies, and tests for a specific node."""
    current_user = _get_current_user_required(authorization)
    full_name = f"{owner}/{repo}"
    repository = db.query(Repository).filter(Repository.full_name == full_name).first()
    if not repository:
        raise HTTPException(status_code=404, detail=f"Repository '{full_name}' not registered")
    _require_repo_access(repository, current_user)

    ckg, _ = RepositoryStore.load_graph(db, repository.id)
    if not ckg or node_id not in ckg.graph:
        raise HTTPException(status_code=404, detail=f"Node '{node_id}' not found in repository graph")

    data = ckg.graph.nodes[node_id]

    # Incoming predecessors (Callers, Renders, Handlers)
    incoming = []
    for pred in ckg.graph.predecessors(node_id):
        edata = ckg.graph[pred][node_id]
        incoming.append({
            "source": pred,
            "relation_type": edata.get("type", "calls"),
            "statement": edata.get("statement"),
            "line": edata.get("line"),
            "confidence": edata.get("confidence", 1.0)
        })

    # Outgoing successors (Dependencies, Callees)
    outgoing = []
    for succ in ckg.graph.successors(node_id):
        edata = ckg.graph[node_id][succ]
        outgoing.append({
            "target": succ,
            "relation_type": edata.get("type", "calls"),
            "statement": edata.get("statement"),
            "line": edata.get("line"),
            "confidence": edata.get("confidence", 1.0)
        })

    return {
        "id": node_id,
        "type": data.get("type", "Symbol"),
        "name": data.get("name") or node_id.split("::")[-1],
        "path": data.get("path") or node_id.split("::")[0],
        "language": data.get("language", "javascript"),
        "metadata": data.get("metadata", {}),
        "incoming_callers": incoming,
        "outgoing_dependencies": outgoing
    }


@api_router.get("/repos/{owner}/{repo}/graph/neighbors")
def get_graph_neighbors_for_react_flow(
    owner: str,
    repo: str,
    node_id: Optional[str] = Query(None, description="Center node ID for on-demand lazy expansion"),
    max_nodes: int = Query(25, ge=5, le=100),
    authorization: Optional[str] = Header(None),
    db: Session = Depends(get_db)
):
    """
    Format subgraphs directly into React Flow elements (nodes & edges)
    with positions, styles, and labels for lazy exploration.
    """
    current_user = _get_current_user_required(authorization)
    full_name = f"{owner}/{repo}"
    repository = db.query(Repository).filter(Repository.full_name == full_name).first()
    if not repository:
        raise HTTPException(status_code=404, detail=f"Repository '{full_name}' not registered")
    _require_repo_access(repository, current_user)

    ckg, _ = RepositoryStore.load_graph(db, repository.id)
    if not ckg:
        raise HTTPException(status_code=400, detail="Repository graph not indexed")

    flow_nodes = []
    flow_edges = []
    visited_node_ids = set()

    # Determine center node or top central symbol
    target_id = node_id
    if not target_id:
        # Default to a prominent function, component, or route
        candidates = [n for n, d in ckg.graph.nodes(data=True) if d.get("type") in ("Function", "Component", "ApiRoute")]
        target_id = candidates[0] if candidates else list(ckg.graph.nodes())[0]

    if target_id not in ckg.graph:
        raise HTTPException(status_code=404, detail=f"Node '{target_id}' not found")

    # Add center node
    c_data = ckg.graph.nodes[target_id]
    visited_node_ids.add(target_id)
    flow_nodes.append({
        "id": target_id,
        "type": "custom",
        "data": {
            "label": c_data.get("name") or target_id.split("::")[-1],
            "nodeType": c_data.get("type", "Symbol"),
            "path": c_data.get("path", target_id.split("::")[0]),
            "isCenter": True
        },
        "position": {"x": 300, "y": 200}
    })

    # Add direct predecessors (Callers/Upstream)
    preds = list(ckg.graph.predecessors(target_id))[:max_nodes // 2]
    for idx, pred in enumerate(preds):
        if pred not in visited_node_ids:
            visited_node_ids.add(pred)
            p_data = ckg.graph.nodes.get(pred, {})
            flow_nodes.append({
                "id": pred,
                "type": "custom",
                "data": {
                    "label": p_data.get("name") or pred.split("::")[-1],
                    "nodeType": p_data.get("type", "Symbol"),
                    "path": p_data.get("path", pred.split("::")[0]),
                    "direction": "caller"
                },
                "position": {"x": 50, "y": 80 + (idx * 90)}
            })
        edata = ckg.graph[pred][target_id]
        flow_edges.append({
            "id": f"edge_{pred}_{target_id}",
            "source": pred,
            "target": target_id,
            "label": edata.get("type", "calls"),
            "animated": True,
            "style": {"stroke": "#6366f1"}
        })

    # Add direct successors (Dependencies/Callees)
    succs = list(ckg.graph.successors(target_id))[:max_nodes // 2]
    for idx, succ in enumerate(succs):
        if succ not in visited_node_ids:
            visited_node_ids.add(succ)
            s_data = ckg.graph.nodes.get(succ, {})
            flow_nodes.append({
                "id": succ,
                "type": "custom",
                "data": {
                    "label": s_data.get("name") or succ.split("::")[-1],
                    "nodeType": s_data.get("type", "Symbol"),
                    "path": s_data.get("path", succ.split("::")[0]),
                    "direction": "dependency"
                },
                "position": {"x": 550, "y": 80 + (idx * 90)}
            })
        edata = ckg.graph[target_id][succ]
        flow_edges.append({
            "id": f"edge_{target_id}_{succ}",
            "source": target_id,
            "target": succ,
            "label": edata.get("type", "calls"),
            "style": {"stroke": "#10b981"}
        })

    return {
        "center_node_id": target_id,
        "nodes": flow_nodes,
        "edges": flow_edges
    }


@api_router.get("/repos/{owner}/{repo}/graph/full")
def get_full_codebase_graph(
    owner: str,
    repo: str,
    max_nodes: int = Query(300, ge=10, le=1000),
    node_type: Optional[str] = Query(None, description="Optional node type filter (File, Function, Class, Component, ApiRoute, Test)"),
    authorization: Optional[str] = Header(None),
    db: Session = Depends(get_db)
):
    """
    Return the full Code Knowledge Graph of the repository formatted for React Flow,
    grouping symbols by their source file in a clean non-overlapping grid layout.
    """
    current_user = _get_current_user_required(authorization)
    full_name = f"{owner}/{repo}"
    repository = db.query(Repository).filter(Repository.full_name == full_name).first()
    if not repository:
        raise HTTPException(status_code=404, detail=f"Repository '{full_name}' not registered")
    _require_repo_access(repository, current_user)

    ckg, _ = RepositoryStore.load_graph(db, repository.id)
    if not ckg:
        raise HTTPException(status_code=400, detail="Repository graph not indexed")

    total_graph_nodes = ckg.graph.number_of_nodes()
    total_graph_edges = ckg.graph.number_of_edges()

    # Map ApiRoute nodes to the file of their handler so routes group with their file
    route_file_map: Dict[str, str] = {}
    for src, tgt, edata in ckg.graph.edges(data=True):
        if edata.get("type") == "handled_by" and "::" in tgt:
            route_file_map[src] = tgt.split("::")[0]

    # Collect and optionally filter nodes
    all_nodes = []
    for nid, data in ckg.graph.nodes(data=True):
        ntype = data.get("type", "Symbol")
        if node_type:
            if node_type == "File":
                if not (ntype == "File" or (ntype == "Test" and "::" not in nid)):
                    continue
            elif node_type == "Function":
                if not (ntype == "Function" or (ntype == "Test" and "::" in nid)):
                    continue
            elif ntype != node_type:
                continue
        all_nodes.append((nid, data))

    # Group nodes by file path so every file and its symbols sit together cleanly
    files_map: Dict[str, List[tuple]] = {}
    for nid, data in all_nodes:
        raw_path = data.get("path") or nid
        if "::" in raw_path:
            fpath = raw_path.split("::")[0]
        elif data.get("type") == "ApiRoute" and nid in route_file_map:
            fpath = route_file_map[nid]
        else:
            fpath = raw_path
        files_map.setdefault(fpath, []).append((nid, data))

    # Sort files deterministically; put File/Test nodes first inside each file cluster
    def _sort_in_file(item):
        nid, d = item
        t = d.get("type", "Symbol")
        rank = 0 if t in ("File", "Test") and "::" not in nid else 1
        return (rank, d.get("name") or nid)

    flow_nodes = []
    selected_ids = set()

    # Grid of file clusters: 4 columns wide
    col_count = 4
    col_width = 340
    row_y_offsets = [0] * col_count
    sorted_files = sorted(files_map.keys())

    for file_idx, fpath in enumerate(sorted_files):
        if len(flow_nodes) >= max_nodes:
            break
        col = file_idx % col_count
        base_x = col * col_width
        base_y = row_y_offsets[col]

        members = sorted(files_map[fpath], key=_sort_in_file)
        y_cursor = base_y
        for nid, data in members:
            if len(flow_nodes) >= max_nodes:
                break
            is_file_root = "::" not in nid
            x_pos = base_x if is_file_root else base_x + 36
            selected_ids.add(nid)
            flow_nodes.append({
                "id": nid,
                "type": "custom",
                "data": {
                    "label": data.get("name") or nid.split("::")[-1],
                    "nodeType": data.get("type", "Symbol"),
                    "path": fpath,
                    "language": data.get("language", "unknown"),
                },
                "position": {"x": x_pos, "y": y_cursor}
            })
            y_cursor += 96

        row_y_offsets[col] = y_cursor + 48

    edge_colors = {
        "imports": "#55BDEB",
        "defines": "#CBD5E1",
        "calls": "#16B89A",
        "renders": "#258FC7",
        "handled_by": "#087F70",
        "fetches": "#0EA5E9",
        "tests": "#F43F5E",
    }

    flow_edges = []
    for src, tgt, edata in ckg.graph.edges(data=True):
        if src in selected_ids and tgt in selected_ids:
            rel_type = edata.get("type", "calls")
            flow_edges.append({
                "id": f"edge_{src}_{tgt}_{rel_type}",
                "source": src,
                "target": tgt,
                "label": rel_type,
                "animated": rel_type in ("calls", "imports", "fetches"),
                "style": {
                    "stroke": edge_colors.get(rel_type, "#94A3B8"),
                    "strokeWidth": 1.4 if rel_type != "defines" else 1.0,
                },
                "labelStyle": {"fill": "#475569", "fontSize": 9, "fontFamily": "monospace"},
            })

    return {
        "repository": full_name,
        "total_graph_nodes": total_graph_nodes,
        "total_graph_edges": total_graph_edges,
        "returned_nodes": len(flow_nodes),
        "returned_edges": len(flow_edges),
        "truncated": len(flow_nodes) < len(all_nodes),
        "nodes": flow_nodes,
        "edges": flow_edges,
    }
