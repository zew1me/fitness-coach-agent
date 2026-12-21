"""Every RPC the backend calls must be defined by a migration with the arguments it sends.

PostgREST resolves ``/rpc/<name>`` by the function name *and* the set of named arguments in
the request body. A mismatch fails only at runtime, with ``PGRST202`` ("Could not find the
function public.<name>(<args>) in the schema cache"), which the API reports as a 503 (#703).

This checks the repository only. A hosted Supabase project that has not applied these
migrations yet fails the same way; see docs/supabase-migration-history.md.
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
MIGRATIONS = ROOT / "supabase" / "migrations"
CALLER_ROOTS = (ROOT / "api", ROOT / "backend")

_CREATE = re.compile(r"\bcreate\s+(?:or\s+replace\s+)?function\s+public\.(\w+)\s*\(", re.I)
_DROP = re.compile(r"\bdrop\s+function\s+(?:if\s+exists\s+)?public\.(\w+)\s*(\()?", re.I)
_DEFAULT = re.compile(r"\s(?:default\b|=)", re.I)
_INPUT_MODES = {"in", "inout", "variadic"}


@dataclass(frozen=True)
class Signature:
    required: frozenset[str]
    optional: frozenset[str]

    def accepts(self, keys: frozenset[str]) -> bool:
        return self.required <= keys <= self.required | self.optional


def _parenthesized(text: str, start: int) -> tuple[str, int]:
    """Return what lies inside the parenthesis opened just before ``start``, and its end."""
    depth = 1
    for index in range(start, len(text)):
        depth += {"(": 1, ")": -1}.get(text[index], 0)
        if depth == 0:
            return text[start:index], index + 1
    raise ValueError(f"unbalanced parentheses after offset {start}")


def _split_arguments(text: str) -> list[str]:
    arguments, depth, current = [], 0, ""
    for char in text:
        if char == "," and depth == 0:
            arguments.append(current)
            current = ""
            continue
        depth += {"(": 1, ")": -1}.get(char, 0)
        current += char
    arguments.append(current)
    return [argument.strip() for argument in arguments if argument.strip()]


def _signature(argument_list: str) -> tuple[tuple[str, ...], Signature]:
    types: list[str] = []
    required: set[str] = set()
    optional: set[str] = set()
    for argument in _split_arguments(argument_list):
        tokens = argument.split()
        if tokens[0].lower() == "out":
            continue  # a result column, not something the caller sends
        if tokens[0].lower() in _INPUT_MODES:
            tokens = tokens[1:]
        name, declaration = tokens[0].strip('"'), " " + " ".join(tokens[1:])
        default = _DEFAULT.search(declaration)
        types.append(" ".join(declaration[: default.start() if default else None].lower().split()))
        (optional if default else required).add(name)
    return tuple(types), Signature(frozenset(required), frozenset(optional))


def migrated_functions(sql_files: list[str]) -> dict[str, dict[tuple[str, ...], Signature]]:
    """Replay ``create``/``drop function public.*`` in order: name → argument types → signature."""
    functions: dict[str, dict[tuple[str, ...], Signature]] = {}
    for raw in sql_files:
        sql = re.sub(r"/\*.*?\*/", "", re.sub(r"--[^\n]*", "", raw), flags=re.S)
        events = sorted(
            [(match.start(), "create", match) for match in _CREATE.finditer(sql)]
            + [(match.start(), "drop", match) for match in _DROP.finditer(sql)],
            key=lambda event: event[0],
        )
        for _, kind, match in events:
            name = match.group(1)
            if kind == "create":
                types, signature = _signature(_parenthesized(sql, match.end())[0])
                functions.setdefault(name, {})[types] = signature  # same types → replaced
                continue
            if match.group(2) is None:
                functions.pop(name, None)
                continue
            # A drop names argument types, optionally with argument names; arity is enough.
            arity = len(_split_arguments(_parenthesized(sql, match.end())[0]))
            overloads = functions.get(name, {})
            for types in [types for types in overloads if len(types) == arity]:
                del overloads[types]
    return functions


@dataclass(frozen=True)
class RpcCall:
    location: str
    names: frozenset[str]
    # Each key set is one shape the call can send. A params dict extended by
    # ``params["key"] = ...`` is sent with or without the extra keys.
    key_sets: frozenset[frozenset[str]]


def _literal_keys(node: ast.expr) -> frozenset[str] | None:
    if not isinstance(node, ast.Dict):
        return None
    keys = [
        key.value
        for key in node.keys
        if isinstance(key, ast.Constant) and isinstance(key.value, str)
    ]
    return frozenset(keys) if len(keys) == len(node.keys) else None


def _assignments(function: ast.AST, name: str) -> list[ast.expr]:
    return [
        node.value
        for node in ast.walk(function)
        if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == name for target in node.targets)
    ]


def _added_keys(function: ast.AST, name: str) -> frozenset[str]:
    return frozenset(
        target.slice.value
        for node in ast.walk(function)
        if isinstance(node, ast.Assign)
        for target in node.targets
        if isinstance(target, ast.Subscript)
        and isinstance(target.value, ast.Name)
        and target.value.id == name
        and isinstance(target.slice, ast.Constant)
        and isinstance(target.slice.value, str)
    )


def _rpc_names(node: ast.expr, function: ast.AST) -> frozenset[str]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return frozenset({node.value})
    if isinstance(node, ast.Name):
        values = _assignments(function, node.id)
        names = [
            value.value
            for value in values
            if isinstance(value, ast.Constant) and isinstance(value.value, str)
        ]
        if values and len(names) == len(values):
            return frozenset(names)
    return frozenset()


def _rpc_key_sets(node: ast.expr, function: ast.AST) -> frozenset[frozenset[str]]:
    if (keys := _literal_keys(node)) is not None:
        return frozenset({keys})
    if isinstance(node, ast.Name):
        bases = [_literal_keys(value) for value in _assignments(function, node.id)]
        if len(bases) == 1 and (base := bases[0]) is not None:
            return frozenset({base, base | _added_keys(function, node.id)})
    return frozenset()


def _rpc_call(path: Path, node: ast.Call, function: ast.AST) -> RpcCall:
    params = node.args[1] if len(node.args) > 1 else None
    params = params or next((k.value for k in node.keywords if k.arg == "params"), None)
    return RpcCall(
        location=f"{path.relative_to(ROOT)}:{node.lineno}",
        names=_rpc_names(node.args[0], function) if node.args else frozenset(),
        key_sets=_rpc_key_sets(params, function) if params is not None else frozenset(),
    )


def _backend_rpc_calls() -> list[RpcCall]:
    calls: list[RpcCall] = []
    for root in CALLER_ROOTS:
        for path in sorted(root.rglob("*.py")):
            module = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            # ast.walk is breadth-first, so an inner function is seen after its outer one
            # and claims its own calls: names are resolved in the innermost function.
            enclosing: dict[ast.Call, ast.AST] = {}
            for function in ast.walk(module):
                if isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef):
                    for node in ast.walk(function):
                        if (
                            isinstance(node, ast.Call)
                            and isinstance(node.func, ast.Attribute)
                            and node.func.attr == "rpc"
                        ):
                            enclosing[node] = function
            calls.extend(
                _rpc_call(path, node, function)
                for node, function in sorted(enclosing.items(), key=lambda item: item[0].lineno)
            )
    return calls


_FUNCTIONS = migrated_functions(
    [path.read_text(encoding="utf-8") for path in sorted(MIGRATIONS.glob("*.sql"))]
)
_CALLS = _backend_rpc_calls()


def test_rpc_discovery_covers_the_calls_behind_issue_703() -> None:
    discovered = set().union(*(call.names for call in _CALLS))
    assert {"record_cycling_ftp", "request_load_rebuild", "finish_load_rebuild"} <= discovered


@pytest.mark.parametrize("call", _CALLS, ids=[call.location for call in _CALLS])
def test_backend_rpc_call_matches_a_migrated_function(call: RpcCall) -> None:
    assert call.names, f"{call.location}: resolve the RPC name to string literals"
    assert call.key_sets, f"{call.location}: pass the RPC params as a dict with literal keys"
    for name in sorted(call.names):
        overloads = _FUNCTIONS.get(name)
        assert overloads, f"{call.location}: no migration creates public.{name}"
        assert any(
            signature.accepts(keys) for signature in overloads.values() for keys in call.key_sets
        ), (
            f"{call.location}: public.{name} takes "
            f"{[sorted(s.required | s.optional) for s in overloads.values()]}, "
            f"but the call sends {[sorted(keys) for keys in call.key_sets]}"
        )
    for keys in call.key_sets:
        assert any(
            signature.accepts(keys)
            for name in call.names
            for signature in _FUNCTIONS.get(name, {}).values()
        ), f"{call.location}: no called function accepts {sorted(keys)}"


def test_contract_parser_tracks_replacement_defaults_and_drops() -> None:
    functions = migrated_functions(
        [
            "create function public.f(p_user_id text, p_since date default null)\n"
            "returns void language sql as $$ select 1 $$;\n"
            "-- create function public.commented_out(p_x text)\n",
            # Postgres only lets `create or replace` keep the argument names and defaults...
            "create or replace function public.f(p_user_id text, p_since date default null)\n"
            "returns void language sql as $$ select 2 $$;\n",
            # ...so renaming an argument or dropping a default takes a drop and a create.
            "drop function public.f(text, date);\n"
            "create function public.f(p_user_id text, p_when date)\n"
            "returns void language sql as $$ select 3 $$;\n"
            "create function public.f(p_user_id text) returns void language sql as $$ $$;\n"
            "create function public.g(in p_rows jsonb, out total integer) returns integer\n"
            "language sql as $$ select 1 $$;\n",
            "create function public.h(p_a numeric(5, 2)) returns void as $$ $$;\n"
            "drop function public.h(numeric);\n",
        ]
    )

    assert sorted(functions["f"]) == [("text",), ("text", "date")]  # one overload per types
    assert functions["f"][("text", "date")] == Signature(
        frozenset({"p_user_id", "p_when"}), frozenset()
    )
    assert not any(
        overload.accepts(frozenset({"p_user_id", "p_since"}))
        for overload in functions["f"].values()
    )
    (g,) = functions["g"].values()
    assert g == Signature(frozenset({"p_rows"}), frozenset())
    assert "commented_out" not in functions
    assert functions["h"] == {}
