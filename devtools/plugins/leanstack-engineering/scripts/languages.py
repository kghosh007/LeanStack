"""Extract named PHP, JavaScript and Bash callable contracts using development parsers."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Iterator

from contracts import Contract

if TYPE_CHECKING:
    from tree_sitter import Node


# Why: Parsers use optional fields for names and types.
# Args: node is the declaration and field is its grammar field name.
# How: Fetch the named child and decode its source bytes when present.
# Returns: UTF-8 field text or an empty string.
def field_text(node: Node, field: str) -> str:
    """Return text of a named syntax field or an empty string for an absent field."""
    child = node.child_by_field_name(field)
    return (child.text or b"").decode() if child else ""


# Why: Declaration wrappers can separate documentation from the callable node.
# Args: anchor is the syntax node associated with the declaration.
# How: Walk supported wrappers and accept only an adjacent documentation comment.
# Returns: Cleaned comment text and its one-based starting line.
def preceding_doc(anchor: Node) -> tuple[str, int]:
    """Find the adjacent PHPDoc or JSDoc, allowing declaration and export wrappers."""
    while True:
        previous = anchor.prev_named_sibling
        if previous is not None and previous.type == "comment":
            raw = (previous.text or b"").decode()
            if raw.startswith("/**") and previous.end_point.row + 1 >= anchor.start_point.row:
                doc = "\n".join(re.sub(r"^\s*\* ?", "", line).strip()
                                for line in raw[3:-2].splitlines()).strip()
                return doc, previous.start_point.row + 1
        parent = anchor.parent
        if parent is None or parent.type not in {
            "lexical_declaration", "variable_declaration", "export_statement",
        }:
            return "", anchor.start_point.row + 1
        anchor = parent


# Why: Callbacks can declare types in their documentation.
# Args: doc holds the comment, name selects the parameter or return and language selects the grammar.
# How: Match the appropriate JSDoc or PHPDoc tag against the named binding.
# Returns: The declared type or an empty string when absent.
def annotation(doc: str, name: str, language: str) -> str:
    """Find a documented type for a simple parameter name or the result."""
    if name == "return":
        pattern = (r"@returns?\s+\{([^{}]+)\}" if language == "js"
                   else r"@returns?\s+(\S+)")
    elif language == "js":
        pattern = r"@param\s+\{([^{}]+)\}\s+\[?(?:\.\.\.)?" + re.escape(name) + r"(?=[\s=\]]|$)"
    else:
        pattern = r"@param\s+(\S+)\s+(?:&?\.\.\.)?\$" + re.escape(name.lstrip("$")) + r"\b"
    match = re.search(pattern, doc)
    return match.group(1) if match else ""


# Why: Assigned functions require their binding names for repeatable lookup.
# Args: root is the syntax tree and language selects supported binding forms.
# How: Walk with an explicit stack and carry the lexical prefix to descendants.
# Returns: An iterator of declaration nodes, doc anchors and qualified names.
def declarations(root: Node, language: str) -> Iterator[tuple[Node, Node, str]]:
    """Yield declaration, documentation anchor and lexical name, including assigned JS functions."""
    classes = {"class_declaration", "trait_declaration", "interface_declaration", "enum_declaration"}
    functions = {"function_definition", "method_declaration", "function_declaration",
                 "method_definition", "generator_function_declaration", "arrow_function",
                 "function_expression", "generator_function"}
    stack = [(root, "")]
    while stack:
        node, prefix = stack.pop()
        name = field_text(node, "name")
        anchor = node
        if language == "js" and node.type in {"arrow_function", "function_expression", "generator_function"}:
            parent = node.parent
            if parent and parent.type in {"variable_declarator", "pair", "field_definition",
                                           "public_field_definition", "assignment_expression"}:
                name = (field_text(parent, "name") or field_text(parent, "key")
                        or field_text(parent, "property") or field_text(parent, "left") or name)
                anchor = parent
        if node.type in classes and name:
            prefix += name + "."
        if node.type in functions and name:
            yield node, anchor, prefix + name
            prefix += name + "."
        stack.extend((child, prefix) for child in reversed(node.named_children))


# Why: Checking source must not execute a PHP or JavaScript entry point.
# Args: path identifies the source, raw contains its bytes and language selects the grammar.
# How: Parse, reject error nodes, then combine native declarations with comment tags.
# Returns: Named callable records, or ValueError for a rejected parse.
def language_contracts(path: Path, raw: bytes, language: str) -> list[Contract]:
    """Parse PHP or JS and extract declared types; raise ValueError on incomplete parses."""
    from tree_sitter import Language, Parser
    if language == "php":
        from tree_sitter_php import language_php as grammar
    else:
        from tree_sitter_javascript import language as grammar
    root = Parser(Language(grammar())).parse(raw).root_node
    if root.has_error:
        raise ValueError(f"{path}: {language} parser rejected source; render templates before checking")
    result: list[Contract] = []
    for node, anchor, name in declarations(root, language):
        doc, start = preceding_doc(anchor)
        missing: list[str] = []
        if not re.sub(r"@\w+[\s\S]*", "", doc).strip():
            missing.append("doc")
        params = node.child_by_field_name("parameters")
        args = [arg for arg in params.named_children if arg.type != "comment"] if params else []
        single = node.child_by_field_name("parameter")
        if single:
            args = [single]
        parts: list[str] = []
        for position, arg in enumerate(args, start=1):
            if language == "php":
                key = field_text(arg, "name")
                value = field_text(arg, "type")
            else:
                binding = arg.child_by_field_name("left") or arg
                if binding.type in {"object_pattern", "array_pattern"}:
                    key = f"<destructured-{position}>"
                else:
                    key = (binding.text or b"").decode().removeprefix("...")
                value = ""
            value = value or annotation(doc, key, language)
            if not value:
                missing.append("parameter:" + key)
            parts.append(f"{key}: {value or '?'}")
        returns = field_text(node, "return_type") or annotation(doc, "return", language)
        if not returns and ((language == "php" and name.split(".")[-1].lower() in {"__construct", "__destruct"})
                            or (language == "js" and node.type == "method_definition"
                                and name.split(".")[-1] == "constructor")):
            returns = "implicit constructor result"
        if not returns:
            missing.append("return")
        result.append(Contract(file=str(path), symbol=name, line=node.start_point.row + 1,
                               start=start, end=node.end_point.row + 1, doc=doc, missing=missing,
                               signature=f"{name}({', '.join(parts)}) -> {returns or '?'}"))
    return result


# Why: Shell function syntax must match the deployed Bash dialect.
# Args: path identifies diagnostics and raw supplies the complete script bytes.
# How: Parse with shfmt and read adjacent interface comments for each function declaration.
# Returns: Named Bash contracts, or ValueError when shfmt rejects the source.
def bash_contracts(path: Path, raw: bytes) -> list[Contract]:
    """Extract Bash function records from shfmt's AST and adjacent comment contracts."""
    run = subprocess.run(["shfmt", "-ln=bash", "--to-json"], input=raw, capture_output=True,
                         check=False, timeout=60)
    if run.returncode:
        raise ValueError(f"{path}: shfmt parse failed: {run.stderr.decode(errors='replace').strip()[:300]}")
    lines = raw.decode().splitlines()
    stack: list[object] = [json.loads(run.stdout)]
    results: list[Contract] = []
    while stack:
        item = stack.pop()
        if isinstance(item, list):
            stack.extend(reversed(item))
        elif isinstance(item, dict):
            if item.get("Type") == "FuncDecl":
                line = int(item["Pos"]["Line"])
                start = line
                while start > 1 and lines[start - 2].lstrip().startswith("#") and not lines[start - 2].startswith("#!"):
                    start -= 1
                doc = "\n".join(s.lstrip()[1:].strip() for s in lines[start - 1:line - 1])
                tags = dict(re.findall(r"^(Args|Returns|Stdout):[ \t]*(\S[^\n]*)$", doc, re.M))
                purpose = [s for s in doc.splitlines() if s.strip("=-# ") and not re.match(r"^\w+:", s)]
                missing = [] if purpose else ["doc"]
                missing.extend(k for k in ("Args", "Returns", "Stdout") if not tags.get(k))
                name = str(item["Name"]["Value"])
                results.append(Contract(file=str(path), symbol=name, line=line, start=start,
                                        end=int(item["End"]["Line"]), doc=doc, missing=missing,
                                        signature=f"{name}({tags.get('Args', '?')}) -> {tags.get('Returns', '?')}"))
            stack.extend(reversed(item.values()))
    return results
