"""Resolve replacement targets against the authoritative complete VIEW."""
import ast


MAX_FILE_BYTES = 8192


def replacement_from_view(arguments, viewed_files):
    """Return the observed file and its replacement, without touching the workspace."""
    path = arguments["file"]
    replacement = arguments["replacement"]
    if not isinstance(path, str) or not isinstance(replacement, str):
        raise ValueError("EDIT requires literal file and replacement strings")
    observed = (viewed_files or {}).get(path)
    if not observed or len(observed.encode("utf-8")) > MAX_FILE_BYTES:
        raise ValueError("replacement requires a complete current VIEW of a small file")
    if "symbol" not in arguments:
        return observed, replacement
    symbol = arguments["symbol"]
    if not isinstance(symbol, str) or not symbol.isidentifier() or not path.endswith(".py"):
        raise ValueError("function replacement requires a Python identifier")
    definitions = (ast.FunctionDef, ast.AsyncFunctionDef)
    original = ast.parse(observed)
    matches = [node for node in ast.walk(original) if isinstance(node, definitions) and node.name == symbol]
    updated = ast.parse(replacement).body
    if (len(matches) != 1 or matches[0] not in original.body or len(updated) != 1
            or type(updated[0]) is not type(matches[0]) or updated[0].name != symbol):
        raise ValueError("function replacement must identify one top-level definition and preserve its identity")
    target = matches[0]
    start = min([target.lineno, *(decorator.lineno for decorator in target.decorator_list)])
    lines = observed.splitlines(keepends=True)
    new_source = "".join(lines[:start - 1]) + replacement.rstrip("\r\n") + "\n" + "".join(lines[target.end_lineno:])
    return observed, new_source


def normalize_adaptive_edit(payload, viewed_files):
    """Convert a declared compact replacement into the existing FILE EDIT."""
    if not isinstance(payload, dict) or payload.get("action") != "EDIT":
        return payload
    arguments = payload.get("arguments")
    if not isinstance(arguments, dict) or "edit_mode" not in arguments:
        return payload
    mode = arguments["edit_mode"]
    shared = {"file", "edit_mode", "replacement"}
    if not ((mode == "FILE" and set(arguments) == shared)
            or (mode == "FUNCTION" and set(arguments) == shared | {"symbol"})):
        raise ValueError("invalid adaptive EDIT shape")
    try:
        original, replacement = replacement_from_view(arguments, viewed_files)
    except SyntaxError as exc:
        raise ValueError("function replacement requires valid Python") from exc
    return {**payload, "arguments": {
        "match": {"kind": "FILE", "file": {"path": arguments["file"]},
                  "old_text": original, "expected_occurrences": 1},
        "new_text": replacement,
    }}
