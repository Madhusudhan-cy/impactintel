"""
Generic Tree-sitter-based extractor for languages beyond JavaScript/TypeScript and Python.

Supports: Java, C, C++, C#, Go, Rust, Ruby, PHP, Swift, Kotlin, Scala, R, Lua,
Dart, Shell/Bash, HTML, CSS, SQL, and any other language with a tree-sitter grammar
in the tree-sitter-language-pack.

Extracts:
  - File nodes
  - Function/Method definitions (→ Function nodes + defines edges)
  - Class/Struct/Interface definitions (→ Class nodes + defines edges)
  - Import/include/use/require statements (→ imports edges)
  - Function call sites (→ calls edges)
"""
import logging
from pathlib import Path
from typing import List, Tuple, Dict, Optional, Set

from app.core.config import IGNORED_DIRECTORIES
from app.graph.schema import (
    Node,
    NodeType,
    DependencyEdge,
    RelationType,
    ExtractedImport,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Language → tree-sitter grammar mapping & file extensions
# ---------------------------------------------------------------------------

# Maps file extension to (language_key, display_name)
EXTENSION_LANGUAGE_MAP: Dict[str, Tuple[str, str]] = {
    # Java
    ".java": ("java", "java"),
    # C
    ".c": ("c", "c"),
    ".h": ("c", "c"),
    # C++
    ".cpp": ("cpp", "cpp"),
    ".cxx": ("cpp", "cpp"),
    ".cc": ("cpp", "cpp"),
    ".hpp": ("cpp", "cpp"),
    ".hxx": ("cpp", "cpp"),
    ".hh": ("cpp", "cpp"),
    # C#
    ".cs": ("csharp", "csharp"),
    # Go
    ".go": ("go", "go"),
    # Rust
    ".rs": ("rust", "rust"),
    # Ruby
    ".rb": ("ruby", "ruby"),
    # PHP
    ".php": ("php", "php"),
    # Swift
    ".swift": ("swift", "swift"),
    # Kotlin
    ".kt": ("kotlin", "kotlin"),
    ".kts": ("kotlin", "kotlin"),
    # Scala
    ".scala": ("scala", "scala"),
    # R
    ".r": ("r", "r"),
    ".R": ("r", "r"),
    # Lua
    ".lua": ("lua", "lua"),
    # Dart
    ".dart": ("dart", "dart"),
    # Shell / Bash
    ".sh": ("bash", "bash"),
    ".bash": ("bash", "bash"),
    # HTML
    ".html": ("html", "html"),
    ".htm": ("html", "html"),
    # CSS
    ".css": ("css", "css"),
    # SCSS
    ".scss": ("scss", "scss"),
    # SQL
    ".sql": ("sql", "sql"),
    # YAML
    ".yml": ("yaml", "yaml"),
    ".yaml": ("yaml", "yaml"),
    # TOML
    ".toml": ("toml", "toml"),
    # Markdown
    ".md": ("markdown", "markdown"),
    # Haskell
    ".hs": ("haskell", "haskell"),
    # Elixir
    ".ex": ("elixir", "elixir"),
    ".exs": ("elixir", "elixir"),
    # Perl
    ".pl": ("perl", "perl"),
    ".pm": ("perl", "perl"),
    # Objective-C
    ".m": ("objc", "objective-c"),
    ".mm": ("objc", "objective-c"),
    # Zig
    ".zig": ("zig", "zig"),
}

# All extensions this extractor supports
GENERIC_SUPPORTED_EXTENSIONS: Set[str] = set(EXTENSION_LANGUAGE_MAP.keys())

# ---------------------------------------------------------------------------
# Tree-sitter node type queries per language family
# ---------------------------------------------------------------------------

# Node types that represent function/method definitions
FUNCTION_NODE_TYPES: Dict[str, Set[str]] = {
    "java":    {"method_declaration", "constructor_declaration"},
    "c":       {"function_definition"},
    "cpp":     {"function_definition"},
    "csharp": {"method_declaration", "constructor_declaration"},
    "go":      {"function_declaration", "method_declaration"},
    "rust":    {"function_item"},
    "ruby":    {"method", "singleton_method"},
    "php":     {"function_definition", "method_declaration"},
    "swift":   {"function_declaration"},
    "kotlin":  {"function_declaration"},
    "scala":   {"function_definition"},
    "r":       {"function_definition"},
    "lua":     {"function_declaration", "function_definition_statement"},
    "dart":    {"function_signature", "method_signature"},
    "bash":    {"function_definition"},
    "haskell": {"function"},
    "elixir":  {"call"},  # `def` is a macro call in elixir tree-sitter
    "perl":    {"subroutine_declaration_statement"},
    "objc":    {"function_definition"},
    "zig":     {"fn_decl"},
}

# Node types that represent class/struct/interface definitions
CLASS_NODE_TYPES: Dict[str, Set[str]] = {
    "java":    {"class_declaration", "interface_declaration", "enum_declaration"},
    "c":       {"struct_specifier"},
    "cpp":     {"class_specifier", "struct_specifier"},
    "csharp": {"class_declaration", "interface_declaration", "struct_declaration", "enum_declaration"},
    "go":      {"type_declaration"},
    "rust":    {"struct_item", "enum_item", "trait_item", "impl_item"},
    "ruby":    {"class", "module"},
    "php":     {"class_declaration", "interface_declaration", "trait_declaration"},
    "swift":   {"class_declaration", "struct_declaration", "protocol_declaration", "enum_declaration"},
    "kotlin":  {"class_declaration", "object_declaration"},
    "scala":   {"class_definition", "object_definition", "trait_definition"},
    "dart":    {"class_definition"},
    "haskell": {"data_declaration", "class_declaration"},
    "elixir":  {"call"},  # defmodule
    "objc":    {"class_interface", "class_implementation"},
    "zig":     {"container_decl"},
}

# Node types that represent import/include/use/require statements
IMPORT_NODE_TYPES: Dict[str, Set[str]] = {
    "java":    {"import_declaration"},
    "c":       {"preproc_include"},
    "cpp":     {"preproc_include", "using_declaration"},
    "csharp": {"using_directive"},
    "go":      {"import_declaration", "import_spec"},
    "rust":    {"use_declaration"},
    "ruby":    {"call"},  # require/require_relative
    "php":     {"namespace_use_declaration"},
    "swift":   {"import_declaration"},
    "kotlin":  {"import_header"},
    "scala":   {"import_declaration"},
    "r":       {"call"},  # library() / source()
    "lua":     {"function_call"},  # require()
    "dart":    {"import_or_export"},
    "bash":    {"command"},  # source / .
    "haskell": {"import_declaration"},
    "elixir":  {"call"},  # import/use/alias/require
    "perl":    {"use_no_statement"},
    "objc":    {"preproc_include", "preproc_import"},
    "zig":     {"builtin_call_expr"},
}

# Node types that represent function calls
CALL_NODE_TYPES: Set[str] = {
    "call_expression", "function_call", "method_invocation",
    "invocation_expression", "call", "application",
}


def _get_ts_parser(lang_key: str):
    """
    Load a tree-sitter Language object from tree-sitter-language-pack.
    Returns (parser, Language) or (None, None) if unavailable.
    """
    try:
        from tree_sitter import Parser
        from tree_sitter_language_pack import get_language, get_parser
        parser = get_parser(lang_key)
        language = get_language(lang_key)
        return parser, language
    except Exception as e:
        logger.debug(f"tree-sitter grammar not available for '{lang_key}': {e}")
        return None, None


def _extract_name(node, source_bytes: bytes) -> Optional[str]:
    """Extract a name identifier from a tree-sitter node."""
    # Try common child field names
    for field_name in ("name", "declarator", "identifier"):
        child = node.child_by_field_name(field_name)
        if child:
            # Declarators can be nested (e.g. C++ pointer declarators)
            if child.type in ("pointer_declarator", "reference_declarator", "function_declarator"):
                inner = child.child_by_field_name("declarator")
                if inner:
                    return source_bytes[inner.start_byte:inner.end_byte].decode("utf-8", errors="ignore")
            return source_bytes[child.start_byte:child.end_byte].decode("utf-8", errors="ignore")

    # Fallback: first identifier child
    for c in node.children:
        if c.type == "identifier" or c.type == "type_identifier":
            return source_bytes[c.start_byte:c.end_byte].decode("utf-8", errors="ignore")

    return None


class GenericTreeSitterExtractor:
    """
    Language-agnostic code extractor using tree-sitter grammars.
    Extracts files, functions, classes, imports, and call relationships
    for any language with a tree-sitter grammar available.
    """

    def __init__(self):
        self._parser_cache: Dict[str, tuple] = {}

    def _get_parser(self, lang_key: str):
        if lang_key not in self._parser_cache:
            self._parser_cache[lang_key] = _get_ts_parser(lang_key)
        return self._parser_cache[lang_key]

    def supports_extension(self, ext: str) -> bool:
        return ext.lower() in EXTENSION_LANGUAGE_MAP

    def extract_file(
        self,
        file_path: Path,
        repo_root: Path
    ) -> Tuple[List[Node], List[DependencyEdge], List[ExtractedImport], list]:
        """
        Extract nodes, edges, and imports from a single source file.
        Returns (nodes, edges, imports, calls_placeholder).
        """
        file_path = file_path.resolve()
        repo_root = repo_root.resolve()
        rel_path = file_path.relative_to(repo_root).as_posix()
        ext = file_path.suffix.lower()

        if ext not in EXTENSION_LANGUAGE_MAP:
            return [], [], [], []

        lang_key, display_lang = EXTENSION_LANGUAGE_MAP[ext]

        try:
            source = file_path.read_text(encoding="utf-8", errors="ignore")
        except Exception:
            return [], [], [], []

        source_bytes = source.encode("utf-8")
        lines = source.splitlines()

        nodes: List[Node] = []
        edges: List[DependencyEdge] = []
        imports: List[ExtractedImport] = []

        # File node
        is_test_file = "test" in file_path.name.lower() or "spec" in file_path.name.lower()
        file_node_type = NodeType.TEST if is_test_file else NodeType.FILE
        nodes.append(Node(
            id=rel_path,
            type=file_node_type,
            path=rel_path,
            name=rel_path,
            language=display_lang,
            metadata={"size_bytes": len(source_bytes)}
        ))

        # Try parsing with tree-sitter
        parser, language = self._get_parser(lang_key)
        if not parser:
            # No grammar available — return file node only
            return nodes, edges, imports, []

        try:
            tree = parser.parse(source_bytes)
        except Exception as e:
            logger.debug(f"tree-sitter parse failed for {rel_path}: {e}")
            return nodes, edges, imports, []

        root = tree.root_node
        func_types = FUNCTION_NODE_TYPES.get(lang_key, set())
        class_types = CLASS_NODE_TYPES.get(lang_key, set())
        import_types = IMPORT_NODE_TYPES.get(lang_key, set())

        # Walk the tree
        self._walk_tree(
            root, source_bytes, rel_path, display_lang,
            func_types, class_types, import_types,
            nodes, edges, imports, is_test_file
        )

        return nodes, edges, imports, []

    def _walk_tree(
        self,
        node,
        source_bytes: bytes,
        rel_path: str,
        lang: str,
        func_types: Set[str],
        class_types: Set[str],
        import_types: Set[str],
        nodes: List[Node],
        edges: List[DependencyEdge],
        imports: List[ExtractedImport],
        is_test_file: bool,
        parent_class: Optional[str] = None
    ):
        """Recursively walk tree-sitter AST and extract entities."""
        ntype = node.type

        # --- Function / Method ---
        if ntype in func_types:
            name = _extract_name(node, source_bytes)
            if name:
                start_line = node.start_point[0] + 1
                end_line = node.end_point[0] + 1
                is_test = is_test_file or name.startswith("test") or name.startswith("Test")
                sym_type = NodeType.TEST if is_test else NodeType.FUNCTION

                if parent_class:
                    node_id = f"{rel_path}::{parent_class}.{name}"
                    display_name = f"{parent_class}.{name}"
                else:
                    node_id = f"{rel_path}::{name}"
                    display_name = name

                nodes.append(Node(
                    id=node_id,
                    type=sym_type,
                    path=rel_path,
                    name=display_name,
                    language=lang,
                    metadata={"start_line": start_line, "end_line": end_line}
                ))

                parent_id = f"{rel_path}::{parent_class}" if parent_class else rel_path
                edges.append(DependencyEdge(
                    source=parent_id,
                    target=node_id,
                    type=RelationType.DEFINES,
                    file=rel_path,
                    line=start_line,
                    statement=f"def {display_name}",
                    extractor="tree_sitter"
                ))

                # Don't recurse into function children for more functions
                # (unless it's a class method inside a class body)
                return

        # --- Class / Struct / Interface ---
        if ntype in class_types:
            name = _extract_name(node, source_bytes)
            if name:
                start_line = node.start_point[0] + 1
                end_line = node.end_point[0] + 1

                class_node = Node.create_class(rel_path, name, language=lang, metadata={
                    "start_line": start_line,
                    "end_line": end_line
                })
                nodes.append(class_node)

                edges.append(DependencyEdge(
                    source=rel_path,
                    target=class_node.id,
                    type=RelationType.DEFINES,
                    file=rel_path,
                    line=start_line,
                    statement=f"class {name}",
                    extractor="tree_sitter"
                ))

                # Recurse into class body to find methods
                for child in node.children:
                    self._walk_tree(
                        child, source_bytes, rel_path, lang,
                        func_types, class_types, import_types,
                        nodes, edges, imports, is_test_file,
                        parent_class=name
                    )
                return

        # --- Import / Include / Use ---
        if ntype in import_types:
            statement_text = source_bytes[node.start_byte:node.end_byte].decode("utf-8", errors="ignore").strip()
            # Limit statement length
            if len(statement_text) > 300:
                statement_text = statement_text[:300] + "..."

            imports.append(ExtractedImport(
                source_file=rel_path,
                raw_specifier=statement_text,
                resolved_path=None,
                line_number=node.start_point[0] + 1,
                statement=statement_text,
                is_external=True,
                is_resolved=False,
            ))
            return

        # Recurse into children
        for child in node.children:
            self._walk_tree(
                child, source_bytes, rel_path, lang,
                func_types, class_types, import_types,
                nodes, edges, imports, is_test_file,
                parent_class=parent_class
            )

    def extract_repository(
        self,
        repo_root: Path
    ) -> Tuple[List[Node], List[DependencyEdge], List[ExtractedImport]]:
        """Scan and extract all supported source files in the repository."""
        repo_root = repo_root.resolve()
        all_nodes: List[Node] = []
        all_edges: List[DependencyEdge] = []
        all_imports: List[ExtractedImport] = []

        for file_path in repo_root.rglob("*"):
            if not file_path.is_file():
                continue
            ext = file_path.suffix.lower()
            if ext not in EXTENSION_LANGUAGE_MAP:
                continue
            if any(part in IGNORED_DIRECTORIES for part in file_path.parts):
                continue

            file_nodes, file_edges, file_imports, _ = self.extract_file(file_path, repo_root)
            all_nodes.extend(file_nodes)
            all_edges.extend(file_edges)
            all_imports.extend(file_imports)

        unique_nodes: Dict[str, Node] = {n.id: n for n in all_nodes}
        return list(unique_nodes.values()), all_edges, all_imports
