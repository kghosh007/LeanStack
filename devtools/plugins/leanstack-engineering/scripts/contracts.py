"""Emit Python callable contracts as JSON Lines without importing application code."""

import argparse
import ast
import json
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


def contract(path: Path, name: str, node: Function, in_class: bool) -> Contract:
    """Describe inputs and result from source; omit default values and function bodies."""
    missing: list[str] = []
    args = node.args
    positional = args.posonlyargs + args.args
    is_static = any(ast.unparse(dec) in {"staticmethod", "builtins.staticmethod"}
                    for dec in node.decorator_list)

    def parameter(arg: ast.arg, *, prefix: str = "", default: bool = False) -> str:
        """Format one argument and record an absent annotation on the enclosing contract."""
        if arg.annotation is None:
            receiver = (in_class and not is_static and bool(positional)
                        and arg is positional[0] and arg.arg in {"self", "cls"})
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
    for arg, value in zip(args.kwonlyargs, args.kw_defaults):
        parts.append(parameter(arg, default=value is not None))
    if args.kwarg:
        parts.append(parameter(args.kwarg, prefix="**"))
    if node.returns is None:
        missing.append("return")
    result = ast.unparse(node.returns) if node.returns else "?"
    doc = ast.get_docstring(node) or ""
    if not doc.strip():
        missing.append("doc")
    prefix = "async " if isinstance(node, ast.AsyncFunctionDef) else ""
    first = min((item.lineno for item in node.decorator_list), default=node.lineno)
    return Contract(file=str(path), line=node.lineno, start=first, end=node.end_lineno or node.lineno, symbol=name,
                    signature=f"{prefix}{name}({', '.join(parts)}) -> {result}",
                    doc=doc, missing=missing)


def main(argv: Sequence[str]) -> int:
    """Write one record per definition. Return 1 for check failures and 2 for read or parse errors."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="fail on missing contracts or zero definitions")
    parser.add_argument("files", type=Path, nargs="+")
    options = parser.parse_args(argv, namespace=Options())
    count = 0
    incomplete = False
    for path in dict.fromkeys(options.files):
        try:
            with tokenize.open(str(path)) as stream:
                tree = ast.parse(stream.read(), filename=str(path))
        except (OSError, SyntaxError, UnicodeError) as error:
            print(f"{path}: {error}", file=sys.stderr)
            return 2
        for name, node, in_class in callables(tree):
            row = contract(path, name, node, in_class)
            print(json.dumps(row, separators=(",", ":")))
            count += 1
            incomplete = incomplete or bool(row["missing"])
    if options.check and not count:
        print("No named Python callables checked", file=sys.stderr)
    return int(options.check and (incomplete or not count))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
