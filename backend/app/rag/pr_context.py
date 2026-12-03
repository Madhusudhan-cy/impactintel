import hashlib
from collections import Counter
from typing import List, Dict, Any, Optional

from app.rag.chunker import CodeChunk


def build_pr_context_chunks(
    repository_id: int,
    pr_records: List[Any],
    pr_patches: Optional[Dict[int, List[Dict[str, Any]]]] = None,
) -> List[CodeChunk]:
    """
    Convert stored PullRequestAnalysisRecord + ImpactReportRecord rows into
    structured CodeChunks so BM25, Vector, and Hybrid RAG can answer PR questions
    with exact changed files, diff patches, affected components, causal paths, and tests.
    """
    pr_chunks: List[CodeChunk] = []
    patches_map = pr_patches or {}

    for pr in pr_records:
        report = getattr(pr, "impact_report", None)
        changed_files = (report.changed_files or []) if report else []
        affected = (report.affected_components or []) if report else []
        unmapped = (report.unmapped_files or []) if report else []

        lines: List[str] = [
            f"# Pull Request #{pr.pr_number}: {pr.pr_title or 'Untitled PR'}",
            f"Status: {pr.status} | Base Branch: {pr.base_branch} | Base SHA: {pr.base_commit_sha} | Head SHA: {pr.head_commit_sha}",
            f"Total Affected Components: {pr.total_affected}",
            "",
            "## Changed Files:",
        ]
        if changed_files:
            for cf in changed_files:
                fname = cf.get("filename", cf) if isinstance(cf, dict) else str(cf)
                fstatus = cf.get("status", "modified") if isinstance(cf, dict) else "modified"
                lines.append(f"- `{fname}` ({fstatus})")
        else:
            lines.append("- None recorded")

        lines.append("")
        lines.append("## Affected Components (Blast Radius):")
        related_tests: List[str] = []
        if affected:
            for comp in affected:
                comp_name = comp.get("component") or comp.get("node_id") or comp.get("file_path") or "unknown"
                fpath = comp.get("file_path") or comp.get("file") or ""
                depth = comp.get("depth", 1)
                dep_path = comp.get("path") or comp.get("dependency_path") or []
                evidence = comp.get("evidence") or []
                tests = comp.get("related_tests") or []
                for t in tests:
                    if t not in related_tests:
                        related_tests.append(t)

                path_str = " -> ".join(str(p) for p in dep_path) if dep_path else "Direct impact"
                ev_str = ""
                if evidence:
                    ev0 = evidence[0]
                    ev_str = f" | Evidence L{ev0.get('line', '?')}: `{ev0.get('statement', '')}`"
                lines.append(
                    f"- `{comp_name}` in `{fpath}` (Depth {depth}, Path: {path_str}){ev_str}"
                )
        else:
            lines.append("- No downstream affected components detected.")

        if related_tests:
            lines.append("")
            lines.append("## Connected / Suggested Tests:")
            for t in related_tests:
                lines.append(f"- `{t}`")

        if unmapped:
            lines.append("")
            lines.append("## Unmapped Files (new or outside base graph):")
            for u in unmapped:
                lines.append(f"- {u}")

        patch_entries = patches_map.get(pr.pr_number, [])
        if patch_entries:
            lines.append("")
            lines.append("## Code Diff / Patch Summary:")
            for p_entry in patch_entries[:5]:
                fname = p_entry.get("filename", "")
                adds = p_entry.get("additions", 0)
                dels = p_entry.get("deletions", 0)
                patch_txt = (p_entry.get("patch") or "").strip()
                lines.append(f"### `{fname}` (+{adds}/-{dels})")
                if patch_txt:
                    lines.append("```diff")
                    lines.append(patch_txt[:600])
                    lines.append("```")

        content = "\n".join(lines)
        digest = hashlib.sha256(f"pr:{repository_id}:{pr.pr_number}:{pr.head_commit_sha}".encode()).hexdigest()[:16]

        # Collect affected file paths in imports metadata so HybridRetriever can pull matching code chunks
        referenced_files: List[str] = []
        for cf in changed_files:
            fname = cf.get("filename", cf) if isinstance(cf, dict) else str(cf)
            if fname and fname not in referenced_files:
                referenced_files.append(fname)
        for comp in affected:
            fpath = comp.get("file_path") or comp.get("file")
            if fpath and fpath not in referenced_files:
                referenced_files.append(fpath)

        pr_chunks.append(
            CodeChunk(
                chunk_id=f"chunk_pr_{repository_id}_{pr.pr_number}_{digest[:8]}",
                repository_id=repository_id,
                file_path=f"PR #{pr.pr_number}",
                language="markdown",
                symbol_name=f"PR #{pr.pr_number}: {pr.pr_title or 'Pull Request'}",
                symbol_type="PullRequest",
                start_line=1,
                end_line=len(lines),
                content=content,
                commit_sha=pr.head_commit_sha or "HEAD",
                associated_node_id=None,
                parent_file=f"PR #{pr.pr_number}",
                imports=referenced_files,
                extractor="pr_analyzer",
            )
        )

    return pr_chunks


def build_repo_overview_chunk(
    repository: Any,
    ckg: Any,
    code_chunks: List[CodeChunk],
    pr_records: List[Any],
) -> CodeChunk:
    """
    Build a concise architectural inventory chunk summarizing all files, languages,
    graph entities, and analyzed PRs so broad codebase questions are always grounded.
    """
    files_by_lang: Dict[str, List[str]] = {}
    seen_files = set()
    for c in code_chunks:
        if c.symbol_type in ("PullRequest", "RepositoryOverview"):
            continue
        if c.file_path not in seen_files:
            seen_files.add(c.file_path)
            files_by_lang.setdefault(c.language or "unknown", []).append(c.file_path)

    node_types = Counter(d.get("type", "Symbol") for _, d in ckg.graph.nodes(data=True))
    edge_types = Counter(d.get("type", "calls") for _, _, d in ckg.graph.edges(data=True))

    lines: List[str] = [
        f"# Repository Overview: {repository.full_name}",
        f"Default Branch: {repository.default_branch}",
        f"Graph Totals: {ckg.graph.number_of_nodes()} nodes, {ckg.graph.number_of_edges()} edges",
        f"Node Breakdown: {dict(node_types)}",
        f"Edge Breakdown: {dict(edge_types)}",
        "",
        "## Indexed Source Files by Language:",
    ]
    for lang in sorted(files_by_lang.keys()):
        flist = sorted(files_by_lang[lang])
        preview = ", ".join(f"`{f}`" for f in flist[:40])
        suffix = f" ... (+{len(flist) - 40} more)" if len(flist) > 40 else ""
        lines.append(f"- **{lang}** ({len(flist)} files): {preview}{suffix}")

    lines.append("")
    lines.append(f"## Analyzed Pull Requests ({len(pr_records)} total):")
    if pr_records:
        for pr in pr_records[:25]:
            lines.append(
                f"- PR #{pr.pr_number}: {pr.pr_title or 'Untitled'} "
                f"(status: {pr.status}, affected: {pr.total_affected})"
            )
    else:
        lines.append("- No Pull Requests analyzed yet.")

    content = "\n".join(lines)
    digest = hashlib.sha256(f"overview:{repository.id}:{len(seen_files)}:{len(pr_records)}".encode()).hexdigest()[:16]

    return CodeChunk(
        chunk_id=f"chunk_overview_{repository.id}_{digest[:8]}",
        repository_id=repository.id,
        file_path="REPOSITORY_OVERVIEW.md",
        language="markdown",
        symbol_name=f"{repository.full_name} Overview",
        symbol_type="RepositoryOverview",
        start_line=1,
        end_line=len(lines),
        content=content,
        commit_sha="HEAD",
        associated_node_id=None,
        parent_file="REPOSITORY_OVERVIEW.md",
        imports=sorted(seen_files)[:50],
        extractor="indexer",
    )
