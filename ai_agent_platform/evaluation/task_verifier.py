"""Trusted, bounded oracle for the v1 pure-function fixtures.

Candidate Python is interpreted, never exec'ed. This deliberately small language
has no imports, attributes, filesystem, subprocesses, recursion or test discovery
hooks. Test vectors live in TaskSpec, outside the Agent's writable workspace.
"""
from __future__ import annotations

import ast
import operator
import math
from typing import Any

from ai_agent_platform.evaluation.artifacts import content_hash

VERIFIER_VERSION = "pure-python-v1"
_BINARY = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
           ast.Div: operator.truediv, ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod}
_COMPARE = {ast.Eq: operator.eq, ast.NotEq: operator.ne, ast.Lt: operator.lt,
            ast.LtE: operator.le, ast.Gt: operator.gt, ast.GtE: operator.ge,
            ast.In: lambda a, b: a in b, ast.NotIn: lambda a, b: a not in b,
            ast.Is: operator.is_, ast.IsNot: operator.is_not}
_CALLS = {"len": len, "abs": abs, "min": min, "max": max, "sum": sum,
          "sorted": sorted, "list": list, "str": str, "int": int, "round": round}


class UnsupportedProgram(ValueError):
    pass


def bounded_value(value):
    pending = [(value, 0)]
    count = 0
    while pending:
        current, depth = pending.pop()
        count += 1
        if count > 8192 or depth > 16:
            raise UnsupportedProgram("nested_value_limit")
        if not isinstance(current, (str, int, float, bool, list, tuple, dict, slice, type(None))):
            raise UnsupportedProgram("unsupported_value_type")
        if isinstance(current, float) and not math.isfinite(current):
            raise UnsupportedProgram("nonfinite_value")
        if isinstance(current, dict) and any(not isinstance(key, str) for key in current):
            raise UnsupportedProgram("only_string_dictionary_keys")
        if isinstance(current, int) and current.bit_length() > 128:
            raise UnsupportedProgram("integer_size_limit")
        if isinstance(current, (str, list, tuple, dict)) and len(current) > 4096:
            raise UnsupportedProgram("value_size_limit")
        if isinstance(current, (list, tuple)):
            pending.extend((item, depth + 1) for item in current)
        elif isinstance(current, slice):
            pending.extend((item, depth + 1) for item in (current.start, current.stop, current.step))
        elif isinstance(current, dict):
            pending.extend((item, depth + 1) for pair in current.items() for item in pair)
    return value


class PureFunction:
    def __init__(self, source: str, symbol: str):
        if len(source) > 16000:
            raise UnsupportedProgram("source_limit")
        tree = ast.parse(source)
        if len(list(ast.walk(tree))) > 500:
            raise UnsupportedProgram("syntax_limit")
        functions = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == symbol]
        if len(functions) != 1 or any(not isinstance(node, ast.FunctionDef) for node in tree.body):
            raise UnsupportedProgram("only_function_definitions_supported")
        allowed_nodes = {
            ast.Module, ast.FunctionDef, ast.arguments, ast.arg, ast.Return, ast.Assign,
            ast.If, ast.Expr, ast.Constant, ast.Name, ast.List, ast.Tuple, ast.Dict,
            ast.BinOp, ast.UnaryOp, ast.Compare, ast.BoolOp, ast.IfExp, ast.Subscript,
            ast.Slice, ast.Call, ast.Load, ast.Store, ast.And, ast.Or, ast.Not,
            ast.USub, ast.UAdd, *_BINARY, *_COMPARE,
        }
        for node in ast.walk(tree):
            if type(node) not in allowed_nodes:
                raise UnsupportedProgram(f"unsupported_syntax:{type(node).__name__}")
            if isinstance(node, ast.FunctionDef):
                parameters = [*node.args.posonlyargs, *node.args.args]
                if (node not in tree.body or node.decorator_list or node.args.vararg
                        or node.args.kwarg or node.args.kwonlyargs or node.args.defaults
                        or node.returns or any(arg.annotation for arg in parameters)
                        or len({arg.arg for arg in parameters}) != len(parameters)):
                    raise UnsupportedProgram("unsupported_signature")
            if isinstance(node, ast.Call) and (not isinstance(node.func, ast.Name)
                    or node.func.id not in _CALLS or node.keywords):
                raise UnsupportedProgram("only_pure_builtin_calls")
        self.function = functions[0]
        if self.function.decorator_list or self.function.args.vararg or self.function.args.kwarg:
            raise UnsupportedProgram("unsupported_signature")
        self.budget = 2000

    def call(self, args):
        bounded_value(args)
        names = [item.arg for item in (*self.function.args.posonlyargs, *self.function.args.args)]
        if len(names) != len(args):
            raise UnsupportedProgram("argument_count")
        env = dict(zip(names, args))
        returned, value = self.block(self.function.body, env)
        return value if returned else None

    def block(self, nodes, env):
        for node in nodes:
            if isinstance(node, ast.Return):
                return True, self.expression(node.value, env)
            if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                env[node.targets[0].id] = self.expression(node.value, env)
            elif isinstance(node, ast.If):
                returned, value = self.block(node.body if self.expression(node.test, env) else node.orelse, env)
                if returned:
                    return returned, value
            elif isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                continue  # docstring
            else:
                raise UnsupportedProgram(f"unsupported_statement:{type(node).__name__}")
        return False, None

    def expression(self, node, env):
        self.budget -= 1
        if self.budget < 0:
            raise UnsupportedProgram("operation_limit")
        evaluate = lambda value: self.expression(value, env)
        if node is None:
            value = None
        elif isinstance(node, ast.Constant):
            value = node.value
        elif isinstance(node, ast.Name):
            value = env[node.id]
        elif isinstance(node, (ast.List, ast.Tuple)):
            value = [evaluate(item) for item in node.elts]
            if isinstance(node, ast.Tuple):
                value = tuple(value)
        elif isinstance(node, ast.Dict):
            value = {evaluate(key): evaluate(item) for key, item in zip(node.keys, node.values)}
        elif isinstance(node, ast.BinOp) and type(node.op) in _BINARY:
            left, right = evaluate(node.left), evaluate(node.right)
            if isinstance(node.op, ast.Mult) and ((isinstance(left, (str, list, tuple)) and isinstance(right, int) and len(left) * max(0, right) > 4096) or (isinstance(right, (str, list, tuple)) and isinstance(left, int) and len(right) * max(0, left) > 4096)):
                raise UnsupportedProgram("size_limit")
            value = _BINARY[type(node.op)](left, right)
        elif isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.Not, ast.USub, ast.UAdd)):
            operand = evaluate(node.operand)
            value = not operand if isinstance(node.op, ast.Not) else (-operand if isinstance(node.op, ast.USub) else +operand)
        elif isinstance(node, ast.Compare):
            left = evaluate(node.left)
            value = True
            for op, right_node in zip(node.ops, node.comparators):
                right = evaluate(right_node)
                if type(op) not in _COMPARE:
                    raise UnsupportedProgram("comparison")
                if not _COMPARE[type(op)](left, right):
                    value = False
                    break
                left = right
        elif isinstance(node, ast.BoolOp):
            value = evaluate(node.values[0])
            for part in node.values[1:]:
                if (isinstance(node.op, ast.And) and not value) or (isinstance(node.op, ast.Or) and value):
                    break
                value = evaluate(part)
        elif isinstance(node, ast.IfExp):
            value = evaluate(node.body if evaluate(node.test) else node.orelse)
        elif isinstance(node, ast.Subscript):
            value = evaluate(node.value)[evaluate(node.slice)]
        elif isinstance(node, ast.Slice):
            value = slice(evaluate(node.lower), evaluate(node.upper), evaluate(node.step))
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in _CALLS and not node.keywords:
            if node.func.id in env:
                raise UnsupportedProgram("shadowed_builtin")
            value = _CALLS[node.func.id](*[evaluate(item) for item in node.args])
        else:
            raise UnsupportedProgram(f"unsupported_expression:{type(node).__name__}")
        return bounded_value(value)


def verify_program(files: dict[str, str], oracle: dict[str, Any]) -> dict[str, Any]:
    """A count/ID/status-checked test report, not a candidate-reported exit code."""
    tests = oracle["tests"]
    if not isinstance(tests, list) or len(tests) > 100:
        raise ValueError("oracle test count limit")
    expected_ids = [test["id"] for test in tests]
    if not expected_ids or len(set(expected_ids)) != len(expected_ids):
        raise ValueError("oracle needs unique, nonempty required test IDs")
    results = []
    for test in tests:
        try:
            value = PureFunction(files[oracle["path"]], oracle["symbol"]).call(test["args"])
            passed = type(value) is type(test["expected"]) and value == test["expected"]
            results.append({"id": test["id"], "group": test["group"],
                            "status": "passed" if passed else "failed", "actual": value})
        except (ValueError, TypeError, KeyError, IndexError, ZeroDivisionError, SyntaxError, OverflowError, RecursionError) as exc:
            results.append({"id": test["id"], "group": test["group"], "status": "error", "reason": type(exc).__name__})
    return {"verifier_version": VERIFIER_VERSION, "oracle_hash": content_hash(oracle),
            "collected": len(results), "required_ids": expected_ids, "results": results,
            "passed": validate_test_report(results, expected_ids)}


def validate_test_report(results, required_ids):
    ids = [item.get("id") for item in results]
    return bool(required_ids) and len(ids) == len(required_ids) and len(set(ids)) == len(ids) and set(ids) == set(required_ids) and all(item.get("status") == "passed" for item in results)
