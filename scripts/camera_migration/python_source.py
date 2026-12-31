"""Only recompile a positively identified, literal subset of the pipeline DSL."""

from __future__ import annotations

import ast
from typing import Any

from toposync.runtime.pipelines import OperatorRegistry, PipelineGraphV2Spec
from toposync.runtime.pipelines.python_dsl import compile_python_source_to_graph


class MigrationError(ValueError):
    """A safe diagnostic that can be printed without exposing configuration values."""


def operator(node: dict) -> str:
    return node.get("operator", node.get("operator_id", ""))


def _calls(tree: ast.Module, allowed: set[str]):
    assigned = set()
    reserved = {"op", *(name.split(".")[0] for name in allowed)}

    def visit(value):
        if isinstance(value, ast.Name) and value.id in assigned:
            return
        if isinstance(value, ast.BinOp) and isinstance(value.op, ast.BitOr):
            yield from visit(value.left)
            yield from visit(value.right)
            return
        error = MigrationError(f"linha {value.lineno}: chamada dinâmica ou desconhecida")
        if not isinstance(value, ast.Call):
            raise error
        target = ast.unparse(value.func)
        if target == "op" and len(value.args) == 1 and isinstance(value.args[0], ast.Constant):
            target = value.args[0].value
        elif value.args or not isinstance(value.func, ast.Attribute):
            raise error
        if target not in allowed:
            raise error
        config = {}
        for keyword in value.keywords:
            if not keyword.arg or keyword.arg in config:
                raise error
            if any(isinstance(element, ast.Call) for element in ast.walk(keyword.value)):
                raise error
            try:
                config[keyword.arg] = ast.literal_eval(keyword.value)
            except (TypeError, ValueError):
                raise error from None
        yield value, target, config

    for statement in tree.body:
        if not (
            isinstance(statement, ast.Assign)
            and len(statement.targets) == 1
            and isinstance(statement.targets[0], ast.Name)
            and statement.targets[0].id not in reserved
        ):
            raise MigrationError(
                f"linha {statement.lineno}: use apenas atribuições estáticas da DSL"
            )
        yield from visit(statement.value)
        assigned.add(statement.targets[0].id)


def _signature(graph: dict, registry: OperatorRegistry) -> tuple:
    nodes = {
        node["id"]: (
            operator(node),
            registry.normalize_config(operator(node), node.get("config", {})),
        )
        for node in graph["nodes"]
    }
    parsed = PipelineGraphV2Spec.model_validate({"uid": "graph", **graph})
    edges = {
        (edge.source.node, edge.source.port, edge.target.node, edge.target.port): edge.model_dump(
            exclude={"uid"}
        )
        for edge in parsed.edges
    }
    return nodes, edges


def rewrite_python(
    pipeline: dict[str, Any],
    originals: dict[str, dict],
    registry: OperatorRegistry,
) -> str:
    source = pipeline["python_source"]
    try:
        tree = ast.parse(source)
    except SyntaxError as error:
        raise MigrationError(f"linha {error.lineno}: Python inválido") from None
    graph = pipeline["graph"]
    updated = {node["id"]: node for node in graph["nodes"]}
    pending = {key for key in originals if originals[key] != updated[key]}
    allowed = {item.id for item in registry.list_operators()} | {
        operator(originals[key]) for key in pending
    }
    # AST column offsets count UTF-8 bytes, including in localized source files.
    data = source.encode()
    offsets = [0]
    for line in data.splitlines(keepends=True):
        offsets.append(offsets[-1] + len(line))
    edits = []
    for call, target, arguments in _calls(tree, allowed):
        options = {key: arguments.pop(key) for key in list(arguments) if key.startswith("_")}
        candidates = [
            key
            for key, node in originals.items()
            if operator(node) == target and options.get("_id", key) == key
        ]
        if not pending.intersection(candidates):
            continue
        mismatch = MigrationError(f"linha {call.lineno}: chamada ambígua ou divergente do grafo")
        if len(candidates) != 1:
            raise mismatch
        [key] = candidates
        original = originals[key].get("config", {})
        if registry.get(target):
            arguments = registry.normalize_config(target, arguments)
            original = registry.normalize_config(target, original)
        elif target == "frigate.filter_size":
            arguments = registry.normalize_config("vision.filter_size", arguments)
            original = registry.normalize_config("vision.filter_size", original)
        if arguments != original or options.keys() - {
            "_id",
            "_maxsize",
            "_drop_policy",
            "_input_port",
        }:
            raise mismatch
        node = updated[key]
        config = {**options, "_id": key, **node["config"]}
        if not all(name.isidentifier() for name in config):
            raise mismatch
        params = ", ".join(f"{name}={value!r}" for name, value in config.items())
        edits.append(
            (
                offsets[call.lineno - 1] + call.col_offset,
                offsets[call.end_lineno - 1] + call.end_col_offset,
                f"{operator(node)}({params})".encode(),
            )
        )
        pending.remove(key)
    if pending:
        raise MigrationError("chamada estática ausente para um nó alterado")
    for start, end, replacement in reversed(edits):
        data = data[:start] + replacement + data[end:]
    candidate = data.decode()
    try:
        # Validate the generated source too. Never execute arbitrary configuration as code.
        list(_calls(ast.parse(candidate), {item.id for item in registry.list_operators()}))
        rebuilt = compile_python_source_to_graph(
            python_source=candidate, pipeline_name=pipeline["name"], registry=registry
        )
        if _signature(rebuilt, registry) != _signature(graph, registry):
            raise MigrationError("Python recompilado difere dos nós ou conexões do grafo")
    except MigrationError:
        raise
    except (SyntaxError, TypeError, ValueError, KeyError):
        raise MigrationError("falha ao recompilar a DSL estática") from None
    return candidate
