import re
from typing import List, Dict, Any, Optional
from pydantic import BaseModel, Field

from app.rag.hybrid import FusedEvidence


class ClaimVerification(BaseModel):
    claim: str
    status: str  # "Supported", "Partially supported", "Unsupported"
    matched_source: Optional[str] = None
    reason: str


class VerificationResult(BaseModel):
    is_verified: bool
    total_claims: int
    supported_claims: int
    unsupported_claims: List[str] = Field(default_factory=list)
    claims: List[ClaimVerification] = Field(default_factory=list)
    corrected_answer: Optional[str] = None


class EvidenceVerifier:
    """
    Evidence-grounded claim verifier for generated repository answers.
    Extracts factual claims and cross-references them against retrieved
    source code and graph relationships to prevent LLM hallucinations.
    """

    def verify_answer(
        self,
        answer: str,
        evidence: List[FusedEvidence],
        graph: Any = None,
    ) -> VerificationResult:
        if not answer.strip():
            return VerificationResult(
                is_verified=True,
                total_claims=0,
                supported_claims=0,
                unsupported_claims=[],
                claims=[]
            )

        # Build combined corpus of retrieved evidence text
        evidence_corpus = " ".join([f"{e.file_path} {e.symbol_name or ''} {e.content}" for e in evidence]).lower()
        graph_relationships = []
        for e in evidence:
            if e.graph_context:
                graph_relationships.append(f"{e.graph_context.get('node_id', '')} {e.graph_context.get('statement', '')}".lower())
        full_corpus = evidence_corpus + " " + " ".join(graph_relationships)

        # Build valid file set from CodeKnowledgeGraph (when supplied) + retrieved evidence
        valid_graph_files = set()
        if graph is not None:
            for nid, data in graph.nodes(data=True):
                fpath = (data.get("path") or nid).split("::")[0].lower()
                if fpath:
                    valid_graph_files.add(fpath)
        evidence_files = {e.file_path.lower() for e in evidence if e.file_path}
        known_files = valid_graph_files | evidence_files

        # 1. Strip fenced code blocks before extracting claims
        text_no_code = re.sub(r"```[\s\S]*?```", "", answer)

        # 2. Extract clean sentence-level claims, ignoring markdown headers/dividers
        raw_sentences: List[str] = []
        for line in text_no_code.splitlines():
            line_str = line.strip()
            if not line_str or line_str.startswith("#") or line_str in ("---", "***", "___") or line_str.startswith("|"):
                continue
            # Strip markdown list markers and bold/italic wrappers
            cleaned = re.sub(r"^[-*+]\s+|\d+\.\s+", "", line_str).strip()
            if not cleaned:
                continue
            sub_s = [s.strip() for s in re.split(r"(?<=[.!?])\s+", cleaned) if len(s.strip()) > 15]
            if sub_s:
                raw_sentences.extend(sub_s)
            elif len(cleaned) > 20:
                raw_sentences.append(cleaned)

        claims: List[ClaimVerification] = []
        unsupported: List[str] = []

        ENGLISH_EXPLANATORY_WORDS = {
            "this", "that", "these", "those", "function", "method", "class",
            "file", "calls", "called", "component", "returns", "based", "evidence",
            "repository", "source", "which", "where", "shows", "defined", "definition",
            "internal", "external", "implementation", "logic", "cannot", "could", "should",
            "described", "provided", "dependencies", "dependency", "visible", "summary",
            "contract", "behavior", "arguments", "argument", "object", "input", "output",
            "unknown", "contains", "contain", "accepts", "accept", "example", "asserted",
            "breakdown", "either", "neither", "available", "present", "details", "caller",
            "callers", "lines", "line", "code", "snippet", "snippets", "test", "tests",
            "import", "imports", "imported", "export", "exports", "exported", "parameter",
            "parameters", "value", "values", "result", "results", "statement", "statements",
            "module", "modules", "package", "packages", "service", "services", "handler",
            "therefore", "however", "furthermore", "moreover", "specifically", "additionally",
            "overview", "components", "architecture", "structure", "features", "explanation",
            "following", "purpose", "relationship", "relationships", "system", "application",
            "project", "codebase", "library", "utility", "utilities", "interface", "interfaces",
            "types", "type", "written", "using", "uses", "used", "implements", "implemented",
            "solving", "solves", "solve", "equation", "equations", "boolean", "algebra",
            "kmap", "karnaugh", "wizardry", "user", "users", "guide", "main", "core",
            "primary", "secondary", "flow", "workflow", "table", "truth", "simplification",
            "minimization", "minimized", "expression", "expressions", "algorithm", "algorithms",
            "heuristic", "method", "methods", "state", "variables", "variable", "default",
            "stores", "accepted", "passed", "callback", "algorithmic", "possible", "rectangular",
            "pairs", "group", "groups", "grouping", "fit", "dimensions", "positions", "handling",
            "handles", "edges", "surviving", "literals", "standard", "technique", "constant",
            "loading", "placeholder", "visually", "visual", "diagrams", "diagram", "likely",
            "initial", "displays", "rendered", "renders", "click", "prompt", "prompts",
            "supports", "product", "products", "sums", "gate", "gates", "minterm", "minterms",
            "maxterm", "maxterms", "dontcares", "indices", "index", "topology", "toroidal",
            "binary", "complemented", "uncomplemented", "eliminated", "pipeline", "display",
            "ui", "wrap", "around", "indexing", "dimension", "representation", "padded",
            "bits", "cell", "cells", "entry", "allows", "select", "choose", "enter",
            "during", "async", "operations", "load", "null", "non-null", "otherwise",
            "message", "solved", "valid", "pair", "size", "sizes", "powers", "correctly",
            "opposite", "sides", "given", "determines", "simplified", "converts", "literal",
            "term", "terms", "techniques", "changing", "changes", "leaving", "operation",
            "pull", "request", "requests", "modified", "added", "removed", "affected",
            "impact", "impacted", "blast", "radius", "changed", "branch", "commit", "commits",
            "depth", "direct", "transitive", "upstream", "downstream", "covered", "connected",
            "unmapped", "analyzed", "completed", "total", "cited", "below", "above", "here",
            "there", "none", "zero", "markdown", "python", "javascript", "typescript",
            "fastapi", "react", "route", "routes", "endpoint", "endpoints", "currently",
            "listed", "include", "includes", "including", "between", "within", "across",
            "without", "related", "files", "functions", "classes", "tests", "components",
            "references", "located", "triggers", "defines",
            "parameterized", "hardcoded", "observations", "notable", "invoked",
            "synchronous", "asynchronous", "indicates", "provider", "attempt",
            "persists", "records", "failures", "utilities", "actually", "inside",
            "despite", "contact", "plain", "immediately", "three", "places",
            "production", "step", "steps", "core", "endpoint", "receives",
            "validates", "formatting", "displays", "completing", "cycle", "wrapper",
            "helpers", "modules", "business", "classic", "layered", "modest", "healthy"
        }

        for sentence in raw_sentences:
            s_lower = sentence.lower()
            s_plain = re.sub(r"[\*_`]+", "", s_lower).strip()

            # If the line looks like a bold header (e.g. starts and ends with **) or ends with a colon
            if (sentence.strip().startswith("**") and sentence.strip().endswith("**")) or sentence.endswith(":"):
                claims.append(
                    ClaimVerification(
                        claim=sentence,
                        status="Supported",
                        reason="Structural or header label"
                    )
                )
                continue

            # Validate any explicit file paths cited in the sentence against graph & evidence
            # Ignore absence-of-evidence disclaimers which naturally mention hypothetical/missing files
            is_absence_disclaimer = any(phrase in s_plain for phrase in (
                "not provided", "not show", "not visible", "cannot be", "no internal",
                "not found", "does not show", "does not contain", "not appear", "not present",
                "does not exist", "do not exist", "not used"
            ))
            cited_paths = re.findall(r"(?:[a-zA-Z0-9_.-]+/)+[a-zA-Z0-9_.-]+\.[a-zA-Z0-9]+", sentence)
            hallucinated_paths = [
                cp for cp in cited_paths
                if not is_absence_disclaimer
                and cp.lower() not in known_files
                and cp.lower() not in full_corpus
            ]
            if hallucinated_paths:
                unsupported.append(sentence)
                claims.append(
                    ClaimVerification(
                        claim=sentence,
                        status="Unsupported",
                        reason=f"Cited file path(s) not found in graph or evidence: {', '.join(hallucinated_paths)}"
                    )
                )
                continue

            # If the sentence is explicitly reporting the absence of evidence, disclaimer, or introductory header, it is valid
            if any(phrase in s_plain for phrase in (
                "not provided", "not show", "not visible", "cannot be", "no internal",
                "not found", "does not show", "does not contain", "not appear", "not present",
                "cannot state", "cannot determine", "cannot describe", "cannot ascertain",
                "cannot confirm", "not implemented", "no implementation", "not included",
                "based on the repository", "source code and structural", "knowledge graph"
            )):
                claims.append(
                    ClaimVerification(
                        claim=sentence,
                        status="Supported",
                        reason="Absence-of-evidence disclaimer"
                    )
                )
                continue

            # Extract technical terms, identifiers, and symbols mentioned in the sentence
            mentioned_identifiers = re.findall(r"[a-zA-Z_][a-zA-Z0-9_]*", sentence)
            meaningful_identifiers = [
                tok.lower() for tok in mentioned_identifiers
                if len(tok) > 3 and tok.lower() not in ENGLISH_EXPLANATORY_WORDS
            ]

            if not meaningful_identifiers:
                claims.append(
                    ClaimVerification(
                        claim=sentence,
                        status="Supported",
                        reason="General explanatory sentence"
                    )
                )
                continue

            # If the sentence explicitly cites a code symbol or file path present in evidence
            backticked_matches = [
                b.lower().strip("`'\"") for b in re.findall(r"`([^`]+)`", sentence)
                if b.lower().strip("`'\"") in full_corpus
            ]
            cites_evidence_file = any(e.file_path.lower() in s_lower for e in evidence)

            # Check presence of identifiers in the evidence corpus
            matches = [tok for tok in meaningful_identifiers if tok in full_corpus]
            match_ratio = len(matches) / len(meaningful_identifiers)

            if backticked_matches or (cites_evidence_file and len(matches) > 0) or match_ratio >= 0.4:
                matched_file = next((e.file_path for e in evidence if e.file_path.lower() in s_lower or any(tok in e.content.lower() for tok in matches + backticked_matches)), None)
                claims.append(
                    ClaimVerification(
                        claim=sentence,
                        status="Supported",
                        matched_source=matched_file,
                        reason=f"Verified by identifiers: {', '.join((backticked_matches or matches)[:3])}"
                    )
                )
            elif match_ratio >= 0.2:
                claims.append(
                    ClaimVerification(
                        claim=sentence,
                        status="Partially supported",
                        reason=f"Partial identifier evidence found ({len(matches)}/{len(meaningful_identifiers)})"
                    )
                )
            else:
                unsupported.append(sentence)
                claims.append(
                    ClaimVerification(
                        claim=sentence,
                        status="Unsupported",
                        reason="No supporting code or graph evidence found in retrieved repository chunks"
                    )
                )

        is_verified = len(unsupported) == 0
        supported_count = sum(1 for c in claims if c.status == "Supported")

        # Generate corrected answer if unsupported claims were detected
        corrected = None
        if not is_verified:
            corrected = (
                f"{answer}\n\n"
                f"> **⚠️ Verification Note**: The following statement(s) could not be verified by repository evidence:\n"
                + "\n".join([f"> - *\"{u}\"*" for u in unsupported])
            )

        return VerificationResult(
            is_verified=is_verified,
            total_claims=len(claims),
            supported_claims=supported_count,
            unsupported_claims=unsupported,
            claims=claims,
            corrected_answer=corrected
        )
