"""Parse check per language: tree-sitter for code, the standard library and PyYAML for data files."""

from __future__ import annotations

import json
import tomllib
from dataclasses import dataclass
from functools import lru_cache

import tree_sitter_go
import tree_sitter_java
import tree_sitter_javascript
import tree_sitter_python
import tree_sitter_typescript
import yaml
from tree_sitter import Language, Node, Parser

_SNIPPET_CHARS = 40


@dataclass(frozen=True)
class SyntaxProblem:
    """The first place a file stops parsing."""

    line: int
    message: str


@lru_cache(maxsize=8)
def _parser(name: str) -> Parser:
    languages = {
        "python": tree_sitter_python.language,
        "java": tree_sitter_java.language,
        "javascript": tree_sitter_javascript.language,
        "typescript": tree_sitter_typescript.language_typescript,
        "tsx": tree_sitter_typescript.language_tsx,
        "go": tree_sitter_go.language,
    }
    return Parser(Language(languages[name]()))


_TREE_SITTER_BY_EXT = {
    ".py": "python",
    ".java": "java",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".ts": "typescript",
    ".mts": "typescript",
    ".cts": "typescript",
    ".tsx": "tsx",
    ".go": "go",
}


def _first_error(root: Node) -> Node:
    """The first error or missing node in document order (an explicit stack: files can nest deeply)."""
    stack = [root]
    while stack:
        node = stack.pop()
        if node.is_error or node.is_missing:
            return node
        if node.has_error:
            stack.extend(reversed(node.children))
    return root


def _check_code(language: str, text: str) -> SyntaxProblem | None:
    root = _parser(language).parse(text.encode()).root_node
    if not root.has_error:
        return None
    node = _first_error(root)
    line = node.start_point.row + 1
    if node.is_missing:
        return SyntaxProblem(line, f"missing {node.type}")
    snippet = text.encode()[node.start_byte : node.start_byte + _SNIPPET_CHARS].decode("utf-8", "ignore")
    return SyntaxProblem(
        line, f"unexpected {snippet.splitlines()[0] if snippet.strip() else 'end of file'!r}"
    )


def check_syntax(path: str, text: str) -> SyntaxProblem | None:
    """Check that a file parses; unknown file types are not checked.

    Args:
        path: The file name, which picks the language by extension.
        text: The file content.

    Returns:
        The first problem, or None when the file parses or is not a known type.
    """
    name = path.casefold()
    extension = name[name.rfind(".") :] if "." in name else ""
    if extension in _TREE_SITTER_BY_EXT:
        return _check_code(_TREE_SITTER_BY_EXT[extension], text)
    try:
        if extension == ".json":
            json.loads(text)
        elif extension in (".yaml", ".yml"):
            # compose builds the node graph without expanding aliases, so a billion-laughs file stays small
            list(yaml.compose_all(text, Loader=yaml.SafeLoader))
        elif extension == ".toml":
            tomllib.loads(text)
    except json.JSONDecodeError as exc:
        return SyntaxProblem(exc.lineno, exc.msg)
    except yaml.MarkedYAMLError as exc:
        mark = exc.problem_mark
        return SyntaxProblem(mark.line + 1 if mark else 1, str(exc.problem or "invalid YAML"))
    except tomllib.TOMLDecodeError as exc:
        return SyntaxProblem(1, str(exc))
    except RecursionError:
        return SyntaxProblem(1, "nested too deeply")
    return None
