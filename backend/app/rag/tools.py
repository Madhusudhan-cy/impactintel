"""
LangChain `@tool` definitions for Agentic Repository & PR Intelligence.

These tools wrap the Code Knowledge Graph, Impact Engine, Hybrid Retriever,
and PR Context chunks so the LangGraph workflow can deterministically invoke
specialized tools (e.g., what-if blast radius simulation, full-file chunk
inspection, multi-hop graph tracing, and PR report lookup) and ground LLM
answers in verified tool outputs.
"""
import re
from pathlib import PurePosixPath
from typing import List, Dict, Any, Optional

from langchain_core.tools import tool

from app.impact.engine import find_affected_components
from app.rag.chunker import CodeChunk


def build_repository_tools(
    graph: Any,
    chunks: List[CodeChunk],
    repository_id: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Create repository-scoped LangChain @tool instances bound to the current
    repository's CodeKnowledgeGraph and indexed CodeChunks.
    """
    scoped_chunks = [
        c for c in chunks
        if repository_id is None or c.repository_id == repository_id
    ]

    @tool
    def simulate_file_blast_radius(file_path: str) -> Dict[str, Any]:
        """Simulate modifying a repository file and compute its transitive blast radius and connected tests."""
        if graph is None:
            return {"matched_file": None, "affected": [], "summary": "No graph indexed."}

        target_clean = file_path.strip().strip("`'\"")
        matched_node = None
        for nid, data in graph.nodes(data=True):
            if nid == target_clean or (data.get("type") in ("File", "Test") and "::" not in nid and PurePosixPath(nid).name == PurePosixPath(target_clean).name):
                matched_node = nid
                break

        if not matched_node:
            return {"matched_file": None, "affected": [], "summary": f"File '{target_clean}' not found in graph."}

        report = find_affected_components(graph, [matched_node], max_depth=3)
        affected_list = [c.model_dump() for c in report.affected_components]
        lines = [
            f"# Simulated Blast Radius for `{matched_node}`",
            f"Total Affected Components: {report.total_affected}",
        ]
        for comp in affected_list[:12]:
            path_str = " -> ".join(comp.get("dependency_path") or [])
            tests_str = ", ".join(comp.get("related_tests") or [])
            lines.append(
                f"- `{comp.get('file_path')}` (Depth {comp.get('depth')}, {comp.get('impact_level')}): path `{path_str}`"
                + (f" | tests: `{tests_str}`" if tests_str else "")
            )
        if not affected_list:
            lines.append("- No downstream dependents detected within 3 hops.")

        return {
            "matched_file": matched_node,
            "total_affected": report.total_affected,
            "affected": affected_list,
            "summary": "\n".join(lines),
        }

    @tool
    def read_file_chunks(file_path: str) -> Dict[str, Any]:
        """Retrieve all indexed semantic code chunks for a specific repository file path or basename."""
        target = file_path.strip().strip("`'\"")
        target_name = PurePosixPath(target).name.lower()
        matched = [
            c for c in scoped_chunks
            if c.symbol_type not in ("PullRequest", "RepositoryOverview")
            and (c.file_path.lower() == target.lower() or PurePosixPath(c.file_path).name.lower() == target_name)
        ]
        matched.sort(key=lambda c: (c.start_line, 0 if c.symbol_type != "File" else 1))
        return {
            "file_path": matched[0].file_path if matched else target,
            "chunks": matched[:6],
        }

    @tool
    def inspect_symbol_graph(symbol_name: str) -> Dict[str, Any]:
        """Inspect incoming callers, outgoing callees, and connected tests for a symbol in the graph."""
        if graph is None:
            return {"node_id": None, "summary": "No graph available."}

        target = symbol_name.strip().strip("`'\"")
        target_lower = target.lower()
        matched_node = None
        for nid in graph.nodes():
            short = nid.split("::", 1)[-1].lower()
            if nid.lower() == target_lower or short == target_lower or short.split(".")[-1] == target_lower:
                matched_node = nid
                break

        if not matched_node:
            return {"node_id": None, "summary": f"Symbol '{target}' not found in graph."}

        preds = [(u, graph[u][matched_node].get("type", "calls")) for u in graph.predecessors(matched_node)]
        succs = [(v, graph[matched_node][v].get("type", "calls")) for v in graph.successors(matched_node)]

        lines = [f"# Graph Relationships for `{matched_node}`"]
        lines.append("Incoming Callers / Dependents:")
        for u, rel in preds[:10]:
            lines.append(f"- `{u}` --[{rel}]--> `{matched_node}`")
        if not preds:
            lines.append("- None")

        lines.append("Outgoing Dependencies / Callees:")
        for v, rel in succs[:10]:
            lines.append(f"- `{matched_node}` --[{rel}]--> `{v}`")
        if not succs:
            lines.append("- None")

        return {
            "node_id": matched_node,
            "callers": preds,
            "callees": succs,
            "summary": "\n".join(lines),
        }

    @tool
    def get_pull_request_details(pr_query: str) -> Dict[str, Any]:
        """Look up analyzed Pull Request impact reports by PR number or return all analyzed PRs."""
        pr_chunks = [c for c in scoped_chunks if c.symbol_type == "PullRequest"]
        nums = re.findall(r"#?(\d+)", pr_query or "")
        if nums:
            specific = [c for c in pr_chunks if any(c.file_path == f"PR #{n}" for n in nums)]
            if specific:
                return {"prs": specific}
        return {"prs": pr_chunks[:6]}

    return {
        "simulate_file_blast_radius": simulate_file_blast_radius,
        "read_file_chunks": read_file_chunks,
        "inspect_symbol_graph": inspect_symbol_graph,
        "get_pull_request_details": get_pull_request_details,
    }
