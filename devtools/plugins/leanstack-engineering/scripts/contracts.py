"""Emit Python callable contracts as JSON Lines without importing application code."""

import argparse
import ast
import io
import json
import re
import sys
import tokenize
from pathlib import Path
from typing import Iterator, Sequence, TypedDict, Union


Function = Union[ast.FunctionDef, ast.AsyncFunctionDef]


class Contract(TypedDict):
    """Describe a source callable. Unknown annotations remain explicit in missing."""

    file: str
    line: int
    start: int
    end: int
    symbol: str
    signature: str
    doc: str
    missing: list[str]


class Options(argparse.Namespace):
    """Contain the validated command line values produced by argparse."""

    files: list[Path]
    check: bool


# Why: Private and nested declarations need the same coverage as public interfaces.
# Args: node is the AST branch, parents holds enclosing names and in_class tracks binding.
# How: Walk child nodes while updating lexical scope at class and function boundaries.
# Returns: An iterator of qualified names, function nodes and class-binding flags.
def callables(
    node: ast.AST, parents: tuple[str, ...] = (), in_class: bool = False
) -> Iterator[tuple[str, Function, bool]]:
    """Yield named functions with lexical qualification and class-method context."""
    for child in ast.iter_child_nodes(node):
        if isinstance(child, ast.ClassDef):
            yield from callables(child, (*parents, child.name), True)
        elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
            name = (*parents, child.name)
            yield ".".join(name), child, in_class
            yield from callables(child, name, False)
        else:
            yield from callables(child, parents, in_class)


# Why: The checker must identify exact gaps without exposing default values.
# Args: path locates the source, name qualifies node, in_class marks binding and lines supply adjacent comments.
# How: Walk parameter kinds, check return and documentation fields, then build a redacted signature.
# Returns: A contract record containing source span, signature, documentation and gaps.
def contract(path: Path, name: str, node: Function, in_class: bool, lines: Sequence[str]) -> Contract:
    """Describe inputs and result from source; omit default values and function bodies."""
    missing: list[str] = []
    args = node.args
    positional = args.posonlyargs + args.args
    is_static = any(ast.unparse(dec) in {"staticmethod", "builtins.staticmethod"}
                    for dec in node.decorator_list)
    inputs: list[str] = []

    # Why: Default values can contain secrets while parameter kinds form part of the interface.
    # Args: arg identifies the parameter, prefix denotes variadic binding and default marks optionality.
    # How: Resolve implicit receivers and collect names and missing annotations on the enclosing record.
    # Returns: The redacted parameter fragment.
    def parameter(arg: ast.arg, *, prefix: str = "", default: bool = False) -> str:
        """Format one argument and record an absent annotation on the enclosing contract."""
        receiver = (in_class and not is_static and bool(positional)
                    and arg is positional[0] and arg.arg in {"self", "cls"})
        if not receiver:
            inputs.append(arg.arg)
        if arg.annotation is None:
            if not receiver:
                missing.append("parameter:" + arg.arg)
            suffix = "" if receiver else ": ?"
        else:
            suffix = ": " + ast.unparse(arg.annotation)
        return prefix + arg.arg + suffix + (" = ..." if default else "")

    parts: list[str] = []
    for index, arg in enumerate(positional):
        parts.append(parameter(arg, default=index >= len(positional) - len(args.defaults)))
        if index + 1 == len(args.posonlyargs):
            parts.append("/")
    if args.vararg:
        parts.append(parameter(args.vararg, prefix="*"))
    elif args.kwonlyargs:
        parts.append("*")
    for arg, value in zip(args.kwonlyargs, args.kw_defaults, strict=True):
        parts.append(parameter(arg, default=value is not None))
    if args.kwarg:
        parts.append(parameter(args.kwarg, prefix="**"))
    if node.returns is None:
        missing.append("return")
    result = ast.unparse(node.returns) if node.returns else "?"
    prefix = "async " if isinstance(node, ast.AsyncFunctionDef) else ""
    first = min((item.lineno for item in node.decorator_list), default=node.lineno)
    start = first
    indent = lines[first - 1][:len(lines[first - 1]) - len(lines[first - 1].lstrip())]
    while start > 1 and lines[start - 2].startswith(indent + "# "):
        start -= 1
    comments = [s[len(indent) + 2:] for s in lines[start - 1:first - 1]]
    doc = "\n".join(filter(None, [ast.get_docstring(node), *comments]))
    if not doc:
        missing.append("doc")
    else:
        fields = dict(re.findall(r"^(Why|Args|How|Returns):[ \t]+(\S[^\n]*)$", doc, re.M))
        if not any(s.strip() and not re.match(r"^\w+:", s) for s in doc.splitlines()):
            missing.append("purpose")
        missing.extend("doc:" + key for key in ("Why", "Args", "How", "Returns") if key not in fields)
        if "Args" in fields:
            described = set(re.findall(r"\w+", fields["Args"]))
            missing.extend("doc:arg:" + arg for arg in inputs if arg not in described)
    return Contract(file=str(path), line=node.lineno, start=start, end=node.end_lineno or node.lineno, symbol=name,
                    signature=f"{prefix}{name}({', '.join(parts)}) -> {result}",
                    doc=doc, missing=missing)


def python_contracts(path: Path, raw: bytes) -> Iterator[Contract]:
    """Read named callable contracts without importing the inspected module.

    Why: Inspection must preserve source encoding and avoid running host mutations.
    Args: path identifies diagnostics and raw contains the complete source bytes.
    How: Decode the declared Python encoding once, then share lines across the AST walk.
    Returns: An iterator of qualified contracts in declaration order.
    """
    encoding, _ = tokenize.detect_encoding(io.BytesIO(raw).readline)
    with io.TextIOWrapper(io.BytesIO(raw), encoding=encoding) as stream:
        source = stream.read()
    lines = source.split("\n")
    for name, node, in_class in callables(ast.parse(source, filename=str(path))):
        yield contract(path, name, node, in_class, lines)


# Why: CI must distinguish inadequate coverage from unreadable source.
# Args: argv supplies file paths and the optional coverage check.
# How: Stream JSON records while tracking gaps and read or parse errors.
# Returns: Zero on success, one for failed coverage, two for inspection errors.
def main(argv: Sequence[str]) -> int:
    """Write one record per definition. Return 1 for check failures and 2 for read or parse errors."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="fail on missing contracts or zero definitions")
    parser.add_argument("files", type=Path, nargs="+")
    options = parser.parse_args(argv, namespace=Options())
    count = 0
    incomplete = False
    try:
        for path in dict.fromkeys(options.files):
            for row in python_contracts(path, path.read_bytes()):
                print(json.dumps(row, separators=(",", ":")))
                count += 1
                incomplete = incomplete or bool(row["missing"])
    except (OSError, SyntaxError, UnicodeError) as error:
        print(f"{path}: {error}", file=sys.stderr)
        return 2
    if options.check and not count:
        print("No named Python callables checked", file=sys.stderr)
    return int(options.check and (incomplete or not count))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
