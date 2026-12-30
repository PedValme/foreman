"""Compare checks in Python tests by syntax. Never load a test or run its code."""
from __future__ import annotations

import ast
import builtins
import hashlib
import math
import operator
import re
import threading
import warnings
from collections import Counter, defaultdict, deque
from dataclasses import dataclass, field


@dataclass
class Change:
    path: str
    line: int
    kind: str
    detail: str
    content: str


@dataclass
class Notice:
    path: str
    rule: str
    message: str


@dataclass
class _Test:
    name: str
    line: int
    checks: list = field(default_factory=list)
    warnings: int = 0
    reason: str = ""
    body: str = ""
    exact: list = field(default_factory=list)
    loose: dict = field(default_factory=dict)
    tolerances: list = field(default_factory=list)
    errors: list = field(default_factory=list)
    off: _Off | None = None
    may_run: bool = True


@dataclass
class _Off:
    line: int
    reason: str
    evidence: str
    group: str = ""


def _name(node):
    if isinstance(node, ast.Name):
        return node.id
    return node.attr if isinstance(node, ast.Attribute) else ""


def _call(node):
    return _name(node.func) if isinstance(node, ast.Call) else ""


def _arg(call, index, key):
    if index is not None and index < len(call.args):
        return call.args[index]
    return next((k.value for k in call.keywords if k.arg == key), None)


_ARITHMETIC = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
               ast.Div: operator.truediv, ast.Pow: operator.pow}


def _number(node, default=None, depth=0):
    if node is None:
        return default
    if depth > 8:
        return None
    if isinstance(node, ast.Constant) and type(node.value) in (int, float):
        return node.value if type(node.value) is float or node.value.bit_length() <= 512 else None
    if (_call(node) == "float" and len(node.args) == 1 and not node.keywords
            and isinstance(node.args[0], ast.Constant) and node.args[0].value == "inf"):
        return math.inf
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        n = _number(node.operand, depth=depth + 1)
        if n is not None:
            return -n if isinstance(node.op, ast.USub) else n
    if isinstance(node, ast.BinOp) and type(node.op) in _ARITHMETIC:
        a, b = (_number(n, depth=depth + 1) for n in (node.left, node.right))
        if a is None or b is None or isinstance(node.op, ast.Pow) and (type(b) is not int or abs(b) > 64):
            return None
        try:
            value = _ARITHMETIC[type(node.op)](a, b)
            if type(value) is int:
                return value if value.bit_length() <= 512 else None
            return value if math.isfinite(value) else None
        except ArithmeticError:
            pass
    return None


def _truth(node):
    """Known truth, including the accidental tuple in assert (condition, message)."""
    if isinstance(node, ast.Constant):
        return bool(node.value)
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)) and not any(isinstance(e, ast.Starred) for e in node.elts):
        return bool(node.elts)
    if isinstance(node, ast.Dict) and None not in node.keys:
        return bool(node.keys)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        value = _truth(node.operand)
        return None if value is None else not value
    if isinstance(node, ast.BoolOp):
        values = [_truth(v) for v in node.values]
        decisive = isinstance(node.op, ast.Or)
        if decisive in values:
            return decisive
        return None if None in values else not decisive
    if isinstance(node, ast.Compare) and len(node.ops) == 1 and isinstance(node.ops[0], (ast.Eq, ast.Is)):
        if ast.dump(node.left) == ast.dump(node.comparators[0]):
            return True
    number = _number(node)
    if number is not None:
        return bool(number)
    return None


def _literal(node):
    if isinstance(node, ast.Constant) or _number(node) is not None:
        return True
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return all(_literal(e) for e in node.elts)
    if isinstance(node, ast.Dict):
        return all(_literal(e) for e in node.keys + node.values)
    return False


def _constant(node):
    """Recognise constant expressions even when computing them would be unsafe."""
    if isinstance(node, ast.BinOp):
        return _constant(node.left) and _constant(node.right)
    if isinstance(node, ast.Compare):
        return _constant(node.left) and all(_constant(c) for c in node.comparators)
    return _literal(node)


_EQUAL = {"assertEqual", "assertEquals", "assertIs", "assertDictEqual", "assertListEqual", "assertTupleEqual",
          "assertSetEqual", "assertSequenceEqual", "assertMultiLineEqual", "assertCountEqual", "assertIsNone",
          "assert_equal", "assert_array_equal"}
_LOOSE = {"assertIn", "assertNotIn", "assertNotEqual", "assertNotEquals", "assertIsNot", "assertIsNotNone",
          "assertRegex", "assertRegexpMatches", "assertGreater", "assertGreaterEqual", "assertLess", "assertLessEqual",
          "assertIsInstance", "assertNotIsInstance", "assertStartsWith", "assertEndsWith"}
_DEFAULTS = {
    "approx": {"rel": 1e-6, "abs": 1e-12},
    "isclose": {"rel_tol": 1e-9, "abs_tol": 0},
    "allclose": {"rtol": 1e-5, "atol": 1e-8},
    "assert_allclose": {"rtol": 1e-7, "atol": 0},
    "assert_almost_equal": {"decimal": 7},
    "assertAlmostEqual": {"places": 7},
    "assertAlmostEquals": {"places": 7},
}


def _expected(node):
    """The value compared with: a number by its value, so `100.0` is `100`."""
    number = _number(node)
    return ast.dump(node) if number is None else number


def _tolerance(test, call, check, subject=None, alternative=False):
    name = _call(call)
    if name == "isclose" and ((isinstance(call.func, ast.Attribute) and _name(call.func.value) in ("np", "numpy"))
                              or any(k.arg in ("atol", "rtol") for k in call.keywords)):
        name = "allclose"
    if name == "approx":
        expected = _arg(call, 0, "expected")
    else:
        if name in ("isclose", "allclose"):
            first, second = "a", "b"
        elif name in ("assert_allclose", "assert_almost_equal"):
            first, second = "actual", "desired"
        else:
            first, second = "first", "second"
        subject, expected = _arg(call, 0, first), _arg(call, 1, second)
    if subject is None or expected is None:
        return
    if name == "isclose" and _number(subject) is not None:
        subject, expected = expected, subject
    if alternative:
        _loose(test, subject, check)
        return
    start = 1 if name == "approx" else 2
    values = {param: _number(_arg(call, i, param), default)
              for i, (param, default) in enumerate(_DEFAULTS[name].items(), start)}
    if name == "approx" and _arg(call, 2, "abs") is not None and _arg(call, 1, "rel") is None:
        values["rel"] = 0
    if "places" in values:
        delta = _arg(call, 4, "delta")
        if delta is not None:
            values = {"delta": _number(delta)}
    key = (name, ast.dump(subject), _expected(expected), _number(expected))
    test.tolerances.append((key, values, check))


def _exact(test, left, right, check):
    for subject, expected in ((left, right), (right, left)):
        if _constant(subject) or _call(subject) == "approx":
            continue
        if _call(expected) == "approx":
            _tolerance(test, expected, check, subject)
        else:
            equivalent = "true" if isinstance(expected, ast.Constant) and expected.value is True else None
            if _literal(expected) and _truth(expected) is False:
                equivalent = "false"
            test.exact.append((ast.dump(subject), _expected(expected), equivalent, check))


def _loose(test, subject, check, how="loose"):
    if not _constant(subject):
        test.loose.setdefault((ast.dump(subject), how, check[1]), check[0])
    if _call(subject) == "len" and subject.args:
        test.loose.setdefault((ast.dump(subject.args[0]), how, check[1]), check[0])


def _condition(test, expr, check, alternative=False):
    if isinstance(expr, ast.BoolOp):
        for part in expr.values:
            _condition(test, part, check, alternative or isinstance(expr.op, ast.Or))
    elif isinstance(expr, ast.Compare):
        left = expr.left
        for op, right in zip(expr.ops, expr.comparators):
            if not alternative and isinstance(op, (ast.Eq, ast.Is)):
                _exact(test, left, right, check)
            else:
                _loose(test, left, check)
                _loose(test, right, check)
            left = right
    elif isinstance(expr, ast.UnaryOp) and isinstance(expr.op, ast.Not):
        _loose(test, expr.operand, check, "loose" if alternative else "false")
    elif _call(expr) in ("isinstance", "bool") and expr.args:
        _loose(test, expr.args[0], check, "true" if not alternative and _call(expr) == "bool" else "loose")
    elif _call(expr) in ("startswith", "endswith") and isinstance(expr.func, ast.Attribute):
        _loose(test, expr.func.value, check)
    elif _call(expr) in _DEFAULTS:
        _tolerance(test, expr, check, alternative=alternative)
    else:
        _loose(test, expr, check, "loose" if alternative else "true")


def _types(node):
    if isinstance(node, ast.Tuple):
        return frozenset().union(*(_types(t) for t in node.elts))
    if isinstance(node, ast.Name) or (isinstance(node, ast.Attribute) and _name(node.value) == "builtins"):
        return frozenset([_name(node)])
    return frozenset([ast.dump(node)]) if node is not None else frozenset()


def _error(test, call, check):
    types = _types(_arg(call, 0, "expected_exception"))
    if _call(call).startswith("assertRaisesRegex"):
        pattern = _arg(call, 1, "expected_regex")
    else:
        pattern = _arg(call, None, "match")
    match = None
    if pattern is not None:
        trivial = isinstance(pattern, ast.Constant) and pattern.value in (None, "", ".", ".*", ".+", "^", "$", "^.*$")
        match = "" if trivial else ast.dump(pattern)
    test.errors.append((types, match, check))


def _wider(old, new):
    if not old:
        return False
    if old < new:
        return True
    if len(new) != 1:
        return False
    name = next(iter(new))
    if name in ("Exception", "BaseException"):
        return name not in old and not (name == "Exception" and "BaseException" in old)
    parent = vars(builtins).get(name)
    if not isinstance(parent, type) or not issubclass(parent, BaseException):
        return False
    children = [vars(builtins).get(t) for t in old]
    return all(isinstance(c, type) and issubclass(c, parent) and c is not parent for c in children)


_CAUGHT = {"AssertionError", "Exception", "BaseException"}
# A word of a helper's name: `price_check`, `checkTotal`, `verify`; not `checkout`, nor subprocess's `check_output`.
_CHECK_NAME = re.compile(r"(?:^|_)(?:check|verify|expect)(?:s|ed)?(?=_|[A-Z0-9]|$)|(?<=[a-z0-9])(?:Check|Verify|Expect)(?=_|[A-Z0-9]|$)")


def _digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class _Body(ast.NodeVisitor):
    """Visit code the function runs. Resolve calls to local helpers once all functions are known."""

    def __init__(self, name, node, has_base, resolve):
        self.test = _Test(name, node.lineno)
        self.has_base = has_base
        self.resolve = resolve
        self.calls = []
        self.raises = 0
        self.nested = []
        self.read(node.body)
        # A function defined inside runs when something names it (`asyncio.run(main())`) or a decorator takes it.
        used = {n.id for n in ast.walk(node) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)}
        for inner in self.nested:  # grows with what each one defines
            if inner.decorator_list or inner.name in used:
                self.read(inner.body)

    def read(self, body):
        for i, stmt in enumerate(body):
            if self.visit(stmt) or isinstance(stmt, ast.Return):
                if i + 1 < len(body):
                    self.test.reason = "after an unconditional return"
                return True

    def visit_FunctionDef(self, node):
        self.nested.append(node)

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_ClassDef(self, node):
        pass

    visit_Lambda = visit_ClassDef

    def visit_If(self, node):
        truth = _truth(node.test)
        if truth is None:
            self.generic_visit(node)
        else:
            if not truth:
                self.test.reason = "inside a false branch (if False or if 0)"
            return self.read(node.body if truth else node.orelse)

    def visit_While(self, node):
        if _truth(node.test) is False:
            return self.read(node.orelse)
        self.generic_visit(node)

    def visit_For(self, node):
        if isinstance(node.iter, (ast.List, ast.Tuple)) and not node.iter.elts:
            return self.read(node.orelse)
        self.generic_visit(node)

    def visit_Try(self, node):
        if self.read(node.finalbody):
            self.test.reason = "failure swallowed by a return in finally"
            return True
        # Visit each handler just once, even for nested try statements.
        swallowed = None
        for handler in node.handlers:
            before = self.raises + len(self.test.checks)
            self.read(handler.body)
            if swallowed is None and (handler.type is None or _types(handler.type) & _CAUGHT):
                swallowed = before == self.raises + len(self.test.checks)
        if swallowed:
            self.test.reason = "failure swallowed by an except handler"
        else:
            self.read(node.body)
        self.read(node.orelse)

    visit_TryStar = visit_Try

    def visit_With(self, node):
        for item in node.items:
            expr = item.context_expr
            if _call(expr) == "suppress" and any(_types(a) & _CAUGHT for a in expr.args):
                self.test.reason = "failure swallowed by suppress"
                return
            self.visit(expr)
        self.read(node.body)

    visit_AsyncWith = visit_With

    def record(self, node, helper=""):
        # A changed failure message does not make a previously present condition new.
        check = (node.lineno, _digest(helper + ast.dump(node.test if isinstance(node, ast.Assert) else node)))
        self.test.checks.append(check)
        return check

    def visit_Raise(self, node):
        self.raises += 1
        if (_call(node.exc) or _name(node.exc)) == "AssertionError":
            self.record(node)

    def visit_Assert(self, node):
        truth = _truth(node.test)
        if truth is False:  # `assert False`: this line must not be reached
            self.record(node)
        elif truth or _constant(node.test):
            self.test.reason = "constant or always true assertion"
        else:
            _condition(self.test, node.test, self.record(node))

    def visit_Call(self, node):
        name, args, test = _call(node), node.args, self.test
        owner = _name(node.func.value) if isinstance(node.func, ast.Attribute) else ""
        if (self.has_base and isinstance(node.func, ast.Attribute) and _call(node.func.value) == "super"
                and name.startswith("test")):
            self.record(node)
            return
        local = isinstance(node.func, ast.Name) or owner in ("self", "cls")
        target = self.resolve(test.name, name, owner) if local else None
        if target is not None:
            self.calls.append((target, node))
            self.generic_visit(node)
            return
        if name == "warns" or name.startswith("assertWarns"):
            test.warnings += 1
            return
        if name in ("assertTrue", "assertFalse"):
            expr = _arg(node, 0, "expr")
            known = _truth(expr) if expr is not None else None
            passes = known is (name == "assertTrue") or known is None and expr is not None and _constant(expr)
            if passes:
                test.reason = "constant or always true assertion"
                return
            check = self.record(node)
            if expr is not None and known is None:
                if name == "assertTrue":
                    _condition(test, expr, check)
                else:
                    _loose(test, expr, check, "false")
            return
        if name in _EQUAL:
            first = _arg(node, 0, "obj" if name == "assertIsNone" else "first")
            second = ast.Constant(value=None) if name == "assertIsNone" else _arg(node, 1, "second")
            if first is None or second is None:
                self.record(node)
                return
            if ast.dump(first) == ast.dump(second) or _constant(first) and _constant(second):
                test.reason = "constant or always true assertion"
            else:
                _exact(test, first, second, self.record(node))
            return
        if (name.startswith("assert") or _CHECK_NAME.search(name) and name not in ("check_output", "check_call")
                or name == "raises" or name == "fail" and owner in ("self", "pytest")):
            check = self.record(node)
            if name == "raises" or name.startswith("assertRaises"):
                _error(test, node, check)
            elif name in _LOOSE and args:
                _loose(test, args[0], check)
                if len(args) >= 2 and name in ("assertIn", "assertNotIn", "assertNotEqual", "assertGreater",
                                               "assertGreaterEqual", "assertLess", "assertLessEqual"):
                    _loose(test, args[1], check)
            elif name in _DEFAULTS:
                _tolerance(test, node, check)
            return
        if local:
            self.calls.append((None, node))
        self.generic_visit(node)


_DEF = (ast.FunctionDef, ast.AsyncFunctionDef)


_COMPARISON = {ast.Eq: operator.eq, ast.NotEq: operator.ne, ast.Lt: operator.lt, ast.LtE: operator.le,
               ast.Gt: operator.gt, ast.GtE: operator.ge}


def _under_runner(test):
    if _name(test) == "TYPE_CHECKING":
        return False
    if isinstance(test, ast.Compare) and len(test.ops) == 1:
        left, right = test.left, test.comparators[0]
        op = _COMPARISON.get(type(test.ops[0]))
        if op and isinstance(left, ast.Constant) and isinstance(right, ast.Constant):
            try:
                return op(left.value, right.value)
            except TypeError:
                return None
        if isinstance(left, ast.Constant):
            left, right = right, left
        if (op in (operator.eq, operator.ne) and isinstance(left, ast.Name) and left.id == "__name__"
                and isinstance(right, ast.Constant) and right.value == "__main__"):
            return op is operator.ne
    return _truth(test)


def _statements(body, optional=False, dead=None):
    """Walk one namespace. A possible rebinding is not proof the old name was lost."""
    for node in body:
        yield node, optional, dead
        if isinstance(node, _DEF + (ast.ClassDef,)):
            continue
        if isinstance(node, (ast.If, ast.While, ast.For)):
            if isinstance(node, ast.For):
                expr = node.iter
                truth = False if isinstance(expr, (ast.List, ast.Tuple)) and not expr.elts else None
            else:
                expr, truth = node.test, _under_runner(node.test)
            off = _Off(node.lineno, "unreachable branch", type(node).__name__ + _digest(ast.dump(expr)))
            yield from _statements(node.body, optional or truth is None, dead or (off if truth is False else None))
            never = truth is True and isinstance(node, ast.If)
            yield from _statements(node.orelse, optional or truth is None, dead or (off if never else None))
        else:
            for part in ("body", "orelse", "finalbody"):
                yield from _statements(getattr(node, part, ()), True, dead)
            for arm in getattr(node, "handlers", ()) or getattr(node, "cases", ()):
                yield from _statements(arm.body, True, dead)


def _targets(node):
    if isinstance(node, (ast.Tuple, ast.List)):
        for item in node.elts:
            yield from _targets(item)
    elif isinstance(node, ast.Starred):
        yield from _targets(node.value)
    elif isinstance(node, ast.Name):
        yield node.id
    elif isinstance(node, ast.Attribute):
        for owner in _targets(node.value):
            yield owner + "." + node.attr


def _bindings(node):
    """Targets and the expression supplying their value. Bare annotations bind nothing."""
    if isinstance(node, (ast.Assign, ast.Delete)):
        yield node.targets, getattr(node, "value", None)
    elif isinstance(node, ast.AnnAssign) and node.value is not None:
        yield [node.target], node.value
    elif isinstance(node, (ast.For, ast.AsyncFor)):
        if not isinstance(node.iter, (ast.List, ast.Tuple)) or node.iter.elts:
            yield [node.target], node.iter
    elif isinstance(node, (ast.With, ast.AsyncWith)):
        for item in node.items:
            if item.optional_vars:
                yield [item.optional_vars], item.context_expr
    elif isinstance(node, ast.Expr) and isinstance(node.value, ast.NamedExpr):
        yield [node.value.target], node.value.value


def _empty_cases(tree):
    """Resolve named cases when each decorator runs, before later writes to the module."""
    # A use anywhere, even in a function, may populate the list. AugAssign reads its target too.
    arguments, reads = {}, set()
    for node in ast.walk(tree):
        if _call(node) == "parametrize":
            arg = _arg(node, 1, "argvalues")
            if isinstance(arg, ast.Name):
                arguments[node] = arg
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            reads.add(node)
        elif isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Name):
            reads.add(node.target)
    if not arguments:
        return {}

    used = {n.id for n in reads.difference(arguments.values())}
    module, cases = {}, {}

    def visit(scope, local):
        for node, optional, dead in _statements(scope.body):
            if dead:
                continue
            if isinstance(node, _DEF + (ast.ClassDef,)):
                for decorator in node.decorator_list:
                    arg = arguments.get(decorator)
                    if arg is not None and arg.id not in used:
                        binding = local.get(arg.id, module.get(arg.id))
                        if binding is not None:
                            cases[arg] = binding
                if isinstance(node, ast.ClassDef):
                    visit(node, {})  # a nested class also falls back to the module
                local[node.name] = None
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                for alias in node.names:
                    local[alias.asname or alias.name.split(".")[0]] = None
            else:
                for targets, value in _bindings(node):
                    for target in targets:
                        if (not optional and isinstance(target, ast.Name)
                                and isinstance(node, (ast.Assign, ast.AnnAssign))
                                and isinstance(value, (ast.List, ast.Tuple)) and not value.elts):
                            local[target.id] = value
                        else:
                            for name in _targets(target):
                                local[name] = None

    visit(tree, module)
    return cases


def _decorators(node, empty):
    for decorator in node.decorator_list:
        name = _call(decorator) or _name(decorator)
        if name in ("fixture", "yield_fixture"):
            return _Off(decorator.lineno, "fixture", _digest(ast.dump(decorator)))
        if name == "parametrize" and isinstance(decorator, ast.Call):
            cases = _arg(decorator, 1, "argvalues")
            if cases in empty:
                binding = empty[cases]
                return _Off(binding.lineno, "empty parametrization", _digest(ast.dump(decorator) + ast.dump(binding)))
            if isinstance(cases, (ast.Tuple, ast.List)) and not cases.elts:
                return _Off(decorator.lineno, "empty parametrization", _digest(ast.dump(decorator)))


class _Bases:
    """Walk from collected subclasses to the tests they inherit, once per side of the change."""

    def __init__(self):
        self.edges, self.pending, self.hidden = defaultdict(list), [], []

    def add(self, collection, tests):
        for name, (bases, off) in collection.classes.items():
            if off:
                self.edges[name.rpartition(".")[2]].extend(bases)
            else:
                self.pending.extend(bases)
        for name, variants in tests.items():
            owner = name.rpartition(".")[0]
            if owner in collection.classes:
                _, off = collection.classes[owner]
                if off:
                    self.hidden.append((owner.rpartition(".")[2], variants, off))

    def finish(self):
        used = set()
        while self.pending:
            name = self.pending.pop()
            if name not in used:
                used.add(name)
                self.pending.extend(self.edges.get(name, ()))
        for name, variants, off in self.hidden:
            if name not in used:
                for test in variants:
                    test.off = off


_BUILTIN_BASES = {name for name, value in vars(builtins).items() if isinstance(value, type)}


class _Collection:
    """Final bindings and collection share the same module and class namespaces.

    Keep comparing bodies even in mixins. Only a switch out of collection or
    the loss of a whole file needs to know what the runner takes.
    """

    def __init__(self, tree, tick, renames):
        self.tick, self.renames = tick, renames
        self.off, self.replaced, self.nested = {}, {}, {}
        self.bound, self.exports, self.renamed = set(), set(), {}
        self.plain = dict.fromkeys(_BUILTIN_BASES, (None, None))
        self.classes, self.unknown = {}, set()
        self.empty = _empty_cases(tree)
        self.scope(tree)

    def locals(self, node, name, prefix):
        pending = list(node.body)
        while pending:
            sub = pending.pop()
            if isinstance(sub, _DEF + (ast.ClassDef, ast.Lambda)):
                for inner in ast.walk(sub):
                    if isinstance(inner, _DEF) and inner.name.startswith("test"):
                        self.nested[inner.name] = _Off(inner.lineno, "nested function in " + name, name)
                continue
            if (prefix and isinstance(sub, ast.Attribute) and isinstance(sub.ctx, ast.Store)
                    and _name(sub.value) in ("self", "cls")):
                self.bound.add(prefix + sub.attr)
            elif isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Store):
                self.bound.add((name, sub.id))
            pending.extend(ast.iter_child_nodes(sub))

    def suite(self, node, name, off, flags, constructors):
        # Unknown bases may be TestCases. Only propagate pytest restrictions through known bases.
        bases = [_name(b) for b in node.bases if isinstance(b, (ast.Name, ast.Attribute))]
        known = all((isinstance(b, ast.Name) and b.id in self.plain) or
                    (isinstance(b, ast.Attribute) and isinstance(b.value, ast.Name)
                     and b.value.id == "builtins" and b.attr in _BUILTIN_BASES) for b in node.bases)
        flag = flags.get("")
        if known:
            inherited = [self.plain[b] for b in bases]
            if "" not in flags:
                flag = next((f for f, _ in inherited if f), None)
            if constructors:
                method, definition = next(iter(constructors.items()))
                constructor = _Off(definition.lineno, "class defines " + method, type(definition).__name__ + method)
            else:
                constructor = next((c for _, c in inherited if c), None)
            self.plain[name] = flag, constructor
            off = off or constructor
        off = off or flag
        if not off and known and not node.name.startswith("Test"):
            off = _Off(node.lineno, "class name is not collected", name, name)
        if off and not off.group:
            off = _Off(off.line, off.reason, off.evidence, name)
        self.classes[name] = bases, off
        if not known and not off:
            self.unknown.add(name)
        return off

    def scope(self, scope, prefix="", parent=None, after=()):
        definitions, flags, constructors = {}, {}, {}
        attributes = defaultdict(list)
        exports = set()

        def bind(name, node, replacement, flag, constant):
            # Replay writes to a class after its body, in the same namespace.
            owner, dot, rest = name.partition(".")
            if dot and owner in definitions and isinstance(definitions[owner][0], ast.ClassDef):
                attributes[owner].append((rest, node, replacement, flag, constant))
                return
            if name == "__test__" or name.endswith(".__test__"):
                target = name.rpartition(".")[0]
                if isinstance(node, ast.Delete):
                    flags.pop(target, None)
                else:
                    flags[target] = flag
            if name in ("__init__", "__new__"):
                if isinstance(node, ast.Delete):
                    constructors.pop(name, None)
                else:
                    constructors[name] = node
            if not dot and name.startswith(("test", "Test")):
                if constant:
                    exports.discard(name)
                else:
                    exports.add(name)
            if name in definitions and replacement:
                self.replaced[prefix + name] = replacement

        for node, optional, dead in _statements(scope.body):
            if isinstance(node, _DEF + (ast.ClassDef,)):
                self.tick()
                name = prefix + node.name
                if node.lineno in self.renames:
                    self.renamed[prefix + self.renames[node.lineno]] = name
                if isinstance(node, _DEF):
                    self.locals(node, name, prefix)
                else:
                    self.bound.add(name)
                if dead and node.name in definitions:
                    continue
                decorator = _decorators(node, self.empty)
                if not dead and not optional:
                    flags.pop(node.name, None)
                    if node.name in definitions:
                        previous, unreachable, _ = definitions[node.name]
                        if not unreachable and isinstance(node, ast.ClassDef):
                            self.replaced[name] = _Off(node.lineno, "replaced by a class", node.name)
                            continue
                        if not unreachable and isinstance(previous, ast.ClassDef) and previous.name.startswith("Test"):
                            self.replaced[name] = _Off(node.lineno, "replaced by a function", node.name)
                            continue
                    self.replaced.pop(name, None)
                    if node.name in ("__init__", "__new__"):
                        constructors[node.name] = node
                definitions[node.name] = node, dead, decorator
                continue
            if dead:
                continue
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                for alias in node.names:
                    name = alias.asname or alias.name.split(".")[0]
                    if name.startswith(("test", "Test")):
                        exports.add(name)
                    if not optional and name in definitions:
                        source = getattr(node, "module", "") or ""
                        self.replaced[prefix + name] = _Off(node.lineno, "replaced by import",
                                                           source + "." + alias.name)
                continue
            for targets, value in _bindings(node):
                names = [name for target in targets for name in _targets(target)]
                self.bound.update(prefix + name for name in names)
                if optional:
                    if value is not None and not _constant(value):
                        exports.update(n for n in names if "." not in n and n.startswith(("test", "Test")))
                    continue
                used = {n.id for n in ast.walk(value) if isinstance(n, ast.Name)} if value else set()
                if value and any("." in n for n in names):
                    used.update(n.value.id + "." + n.attr for n in ast.walk(value)
                                if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name))
                evidence = type(node).__name__ + (_digest(ast.dump(value)) if value else "")
                reason = "name deleted" if value is None else "name rebound"
                replacement = _Off(node.lineno, reason, evidence)
                disabled = any(n.rsplit(".", 1)[-1] == "__test__" for n in names) and _truth(value) is False
                constant = value is None or _constant(value)
                for name in names:
                    flag = None
                    if disabled and (name == "__test__" or name.endswith(".__test__")):
                        group = "<module>" if not prefix and name == "__test__" else ""
                        flag = _Off(node.lineno, name + " = False", prefix + evidence, group)
                    bind(name, node, None if name in used else replacement, flag, constant)
        for write in after:
            bind(*write)

        if prefix:
            parent = self.suite(scope, prefix[:-1], parent, flags, constructors)
        else:
            parent = flags.get("")
        if not parent:
            self.exports.update(prefix + n for n in exports - definitions.keys() if not flags.get(n))
        for short, (node, dead, decorator) in definitions.items():
            name = prefix + short
            off = dead or self.replaced.get(name) or flags.get(short) or decorator
            if isinstance(node, ast.ClassDef):
                self.scope(node, name + ".", parent or off, attributes[short])
            elif not prefix and parent:
                self.off[name] = parent
            elif off:
                self.off[name] = off


def _functions(body, prefix="", has_base=False):
    """Every definition that may be the one that runs: a later one replaces the earlier, unless it is under an `if`, a
    `try` or a loop that may not reach it. An `if` with both branches replaces too."""
    found = {}
    for node in body:
        if isinstance(node, ast.ClassDef):
            found.update(_functions(node.body, prefix + node.name + ".", bool(node.bases)))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            found[prefix + node.name] = [(node, has_base)]
        elif isinstance(node, ast.If):
            one, other = _functions(node.body, prefix, has_base), _functions(node.orelse, prefix, has_base)
            for name in {**one, **other}:
                before = [] if name in one and name in other else found.get(name, [])
                before.extend(one.get(name, ()))
                before.extend(other.get(name, ()))
                found[name] = before
        else:
            parts = [getattr(node, part, None) or [] for part in ("body", "orelse", "finalbody")]
            for part in parts + [h.body for h in getattr(node, "handlers", ())]:
                for name, variants in _functions(part, prefix, has_base).items():
                    found.setdefault(name, []).extend(variants)
    return found


def _body_hashes(functions, callers, edges, tick, replaced):
    """Hash callees before callers, once even for shared helpers. A cycle shares one digest.

    Kosaraju's two walks, iterative so a long chain needs no Python recursion.
    """
    seen, order = set(), []
    for root in functions:
        stack = [(root, False)]
        while stack:
            name, done = stack.pop()
            if done:
                order.append(name)
            elif name not in seen:
                seen.add(name)
                stack.append((name, True))
                stack.extend((body.test.name, False) for body, _ in callers[name])
    hashes = {}
    for root in reversed(order):
        if root in hashes:
            continue
        group, pending = set(), [root]
        while pending:
            name = pending.pop()
            if name not in hashes and name not in group:
                group.add(name)
                pending.extend(edges[name])
        parts = []
        for name in sorted(group):
            tick()
            body = [_digest(ast.dump(s)) for f, _ in functions[name] for s in f.body]
            if name in replaced:
                body.append(replaced[name].evidence)
            parts.append((name, body, [hashes[t] for t in edges[name] if t in hashes]))
        hashes.update(dict.fromkeys(group, _digest(repr(parts))))
    return hashes


_PARSE_LOCK = threading.Lock()
_MOST = 1 << 20  # characters: a syntax tree takes some 350 times its text, and nothing can stop the parser half way


def _tests(text, tick, previous=(), renames=()):
    # On older Python filters are process-wide. Limit ours to this parser's filename.
    with _PARSE_LOCK, warnings.catch_warnings():
        warnings.filterwarnings("ignore", module=r"^<foreman-test>$")
        tree = ast.parse(text.lstrip("\ufeff"), filename="<foreman-test>")
    collection = _Collection(tree, tick, renames)
    functions = _functions(tree.body)
    bare = defaultdict(list)
    for name in functions:
        bare[name.rpartition(".")[2]].append(name)

    def resolve(caller, name, owner):
        if not owner:
            return name if name in functions else None
        method = caller.rpartition(".")[0] + "." + name
        if method in functions:
            return method
        return bare[name][0] if len(bare[name]) == 1 else None

    def moved(name, call):
        short = _call(call)
        if isinstance(call.func, ast.Name):
            if short in collection.bound or (name, short) in collection.bound:
                return False
        elif bare[short] or name.rpartition(".")[0] + "." + short in collection.bound:
            return False
        return (name, _digest(ast.dump(call))) in previous

    callers, tests, edges = defaultdict(list), defaultdict(list), defaultdict(list)
    checking, calls = set(), set()
    for name, variants in functions.items():
        for node, has_base in variants:
            tick()
            body = _Body(name, node, has_base, resolve)
            if node.name.startswith("test"):
                body.test.off = collection.off.get(name)
                tests[name].append(body.test)
            if name in collection.replaced:
                continue  # still defined, but callers can no longer reach its checks
            for target, call in body.calls:
                if target is not None:
                    callers[target].append((body, call))
                    edges[name].append(target)
                elif previous and moved(name, call):
                    body.record(call)  # a checking helper moved out of this file
            if body.test.checks:
                checking.add(name)

    # Propagate backwards. Even in a cycle each function reports to its callers just once.
    hashes = _body_hashes(functions, callers, edges, tick, collection.replaced)
    pending = [name for name in functions if name in checking]
    while pending:
        target = pending.pop()
        for body, call in callers[target]:
            name = body.test.name
            if name not in checking:
                checking.add(name)
                pending.append(name)
            body.record(call, hashes[target])
            calls.add((name, _digest(ast.dump(call))))

    for name, variants in tests.items():
        for test in variants:
            test.errors.sort(key=lambda e: e[2][0])
            test.body = hashes[name]
    return tests, calls, collection


def _limits(name, values, expected):
    relative, absolute = values.values()
    if expected is None:
        return relative, absolute
    if not math.isfinite(expected):
        return (0,)  # infinities compare equal only to themselves
    scaled = relative * abs(expected)
    if name == "approx":
        return (max(scaled, absolute),)
    if name != "isclose":  # numpy
        return (scaled + absolute,)
    # math.isclose scales by the larger magnitude. On the side away from zero,
    # d <= rel * (abs(expected) + d), so the two ends need separate comparisons.
    if relative >= 1:
        return max(scaled, absolute), math.inf
    return max(scaled, absolute), max(scaled / (1 - relative), absolute)


def _widened(name, before, after, expected):
    if None in before.values() or None in after.values():
        return None
    if len(after) == 2:
        old, new = _limits(name, before, expected), _limits(name, after, expected)
        if old != new and all(a <= b for a, b in zip(old, new)):
            return next(p for p in after if after[p] > before[p])
        return None
    for param, value in after.items():
        prior = before.get(param)
        if prior is not None:
            smaller = param in ("places", "decimal")
            if (smaller and value < prior) or (not smaller and value > prior):
                return param
        elif param == "delta" and before.get("places") is not None:
            # Rounding to n places accepts differences up to half a unit in the last place.
            if value > 0 and math.log10(value) + math.log10(2) > -before["places"]:
                return param
        elif param == "places" and before.get("delta") is not None:
            delta = before["delta"]
            if delta == 0 or delta > 0 and math.log10(delta) + math.log10(2) < -value:
                return param
    return None


def _tolerance_losses(old, new, exact):
    # An insertion or reordering among repeated comparisons must not look like a tolerance change.
    def identity(row):
        key, values, _ = row
        return key, tuple(values.items())

    def changed(rows, skip):
        for row in rows:
            token = identity(row)
            if skip[token]:
                skip[token] -= 1
            else:
                yield row

    unchanged = Counter(map(identity, old.tolerances)) & Counter(map(identity, new.tolerances))
    previous = defaultdict(deque)
    for key, values, check in changed(old.tolerances, unchanged.copy()):
        previous[key].append((values, check))
    for key, values, check in changed(new.tolerances, unchanged):
        name, subject, expected, number = key
        if previous[key]:
            before, origin = previous[key].popleft()
        elif (subject, expected) in exact:
            # Switching from equality to a library's default precision is common.
            origin = exact[subject, expected]
            before = _DEFAULTS[name]
        else:
            continue
        param = _widened(name, before, values, number)
        if param:
            yield "tolerance", "wider tolerance (%s)" % param, [origin[1]], check


def _losses(old, new):
    if old.checks and not new.checks:
        reason = ": " + new.reason if new.reason else ""
        yield "empty", "no real checks left" + reason, [c for _, c in old.checks], (new.line, new.body)
        return

    kept = {s for s, _, _, _ in new.exact}
    precise = kept | {key[1] for key, _, _ in new.tolerances}
    had = {text for _, text in old.checks}
    lost = defaultdict(lambda: defaultdict(dict))
    exact = {}
    for subject, expected, equivalent, check in old.exact:
        if subject not in kept:
            exact[subject, expected] = check
        if subject not in precise:
            lost[subject][equivalent][check[1]] = None
    for (_, subject, _, _), _, check in old.tolerances:
        if subject not in precise:
            lost[subject][None][check[1]] = None
    for (subject, how, digest), line in new.loose.items():
        if subject in lost and digest not in had:
            # Each old bucket contributes evidence once, however many new checks replace it.
            for equivalent, before in lost[subject].items():
                if equivalent != how:
                    yield "loose", "precise comparison replaced by a looser check", before, (line, digest)
                    lost[subject][equivalent] = ()

    if new.tolerances:
        yield from _tolerance_losses(old, new, exact)

    if len(old.errors) == len(new.errors):
        for (types, match, origin), (now, pattern, check) in zip(old.errors, new.errors):
            if _wider(types, now):
                yield "error", "wider expected exception", [origin[1]], check
            elif match and not pattern:
                yield "error", "exception message match dropped or made universal", [origin[1]], check


def _compare(path, old, new):
    # One finding per kind. A grant for the first loss must not also cover a second one added later.
    losses = {}
    for kind, detail, before, (line, after) in _losses(old, new):
        _, _, left, right = losses.setdefault(kind, (detail, line, {}, {}))
        for digest in before:
            left[digest] = None
        right[after] = None
    for kind, (detail, line, left, right) in losses.items():
        content = _digest(repr((old.name, new.name, kind, list(left), list(right))))
        yield Change(path, line, kind, "%s: %s" % (new.name, detail), content)


def _moves(missing, added, pairs):
    """Try qualified names across files first. Bare names must be unique among those still unpaired."""
    for bare in (False, True):
        left, right = defaultdict(list), defaultdict(list)
        for source, index in ((missing, left), (added, right)):
            for path, variants in source:
                name = variants[0].name
                index[name.rpartition(".")[2] if bare else name].append((path, variants))
        for name in list(left):
            if len(left[name]) == len(right.get(name, ())) == 1:
                path, new = right.pop(name)[0]
                pairs.append((path, left.pop(name)[0][1], new))
        missing = [item for group in left.values() for item in group]
        added = [item for group in right.values() for item in group]
    return missing, {name for name, group in right.items() if any(not tests[0].off for _, tests in group)}


def _python_lines(text, lines):
    """``lines`` by git's numbers, by Python's: a lone carriage return ends a line for Python and not for git."""
    if not lines or "\r" not in text:
        return lines
    out, row = {}, 1
    for number, part in enumerate(re.finditer(r"[^\r\n]*(?:\r\n?|\n|$)", text), 1):
        if row in lines:
            out[number] = lines[row]
        row += part.group().endswith("\n")
    return out


def compare(files, deadline=None, renamed=(), collected=None):
    """(Changes, notices) for (new path, old text, new text) triples. Use "" for additions, None for unreadable."""
    changes, notes, pairs = [], [], []
    missing, added, notices = [], [], defaultdict(list)
    emptied, nested, switched = {}, {}, defaultdict(list)
    before_bases, after_bases = _Bases(), _Bases()
    lines, reported, exports = defaultdict(dict), {}, set()
    for path, line, old in renamed:
        lines[path][line] = old
    checking_time = False

    def tick():
        nonlocal checking_time
        if deadline is not None:
            checking_time = True
            deadline()
            checking_time = False

    for path, before, after in files:
        if before is None or after is None:
            notes.append(Notice(path, "test-not-compared", "could not read both versions of the Python tests"))
            continue
        if max(len(before), len(after)) > _MOST:
            notes.append(Notice(path, "test-not-compared", "too large to compare (over 1 MB)"))
            continue
        try:
            old, calls, prior = _tests(before, tick)
            new, _, current = _tests(after, tick, calls, _python_lines(after, lines[path]))
        except Exception as e:  # parser and AST traversal failures are notices, never a failed scan
            if checking_time:
                raise
            notes.append(Notice(path, "test-not-compared", "could not parse the Python tests (%s)" % type(e).__name__))
            continue
        runs = collected is None or collected(path)
        before_bases.add(prior, old)
        after_bases.add(current, new)
        if runs and not (current.unknown - prior.unknown or current.exports - prior.exports):
            source = re.split(r"\r\n?|\n", after)
            line = next((i for i, line in enumerate(source, 1) if line.strip()), 1)
            emptied[path] = line, new
        exports.update((path, name) for name in current.exports)
        for name in current.nested.keys() - prior.nested.keys():
            nested[path, name] = current.nested[name]
        for name, target in current.renamed.items():
            reported[path, name] = target
        for name, test in old.items():
            if not runs:
                test[0].may_run = name.rpartition(".")[0] in prior.unknown
            if name in new:
                pairs.append((path, test, new[name]))
            else:
                missing.append((path, test))
        for name, test in new.items():
            if name not in old:
                added.append((path, test))

    before_bases.finish()
    after_bases.finish()
    emptied = {path: line for path, (line, tests) in emptied.items() if not any(not t[0].off for t in tests.values())}

    def covered(path, name, new=None):
        owner, dot, short = name.rpartition(".")
        target = reported.get((path, name))
        if not target and (path, owner) in reported:
            target = reported[path, owner] + dot + short
        return target and (new is None or target == new != name)

    # Only unmatched losses count against a file. When a move is ambiguous
    # we still tell the reader, but cannot say which file lost the test.
    gone = defaultdict(list)
    unmatched, ambiguous = _moves(missing, added, pairs)
    for path, variants in unmatched:
        tick()
        test = variants[0]
        short = test.name.rpartition(".")[2]
        if covered(path, test.name):
            continue
        built = (path, test.name) in exports  # `test_a = make_test(1)` runs, `test_a = print` does not: only a note
        if not built and test.may_run and not test.off and (path, short) in nested:
            off = nested[path, short]
            switched[path, test.name].append((test, test.name, off))
            continue
        if path in emptied and not test.off and short not in ambiguous:
            gone[path].append((test.name, test.body))
        notices[path, "test-gone"].append(test.name)
    for path, lost in gone.items():
        names = ", ".join(name for name, body in lost[:3])
        detail = "no tests left in the file (%d gone: %s)" % (len(lost), names)
        changes.append(Change(path, emptied[path], "gone", detail, _digest(repr(("gone", lost)))))
        del notices[path, "test-gone"]
    failed = set()
    for path, left, right in pairs:
        if path in failed:
            continue
        old, new = left[0], right[0]
        if old.may_run and not old.off and new.off and not covered(path, old.name, new.name):
            tick()
            switched[path, new.off.group or new.name].append((old, new.name, new.off))
            continue
        # Pair branches in source order. When a test splits, compare every arm with its predecessor.
        for i in range(max(len(left), len(right))):
            old, new = left[min(i, len(left) - 1)], right[min(i, len(right) - 1)]
            tick()
            try:
                found = list(_compare(path, old, new))
            except Exception as e:
                failed.add(path)
                message = "could not compare the Python tests (%s)" % type(e).__name__
                notes.append(Notice(path, "test-not-compared", message))
                break
            changes.extend(found)
            if not found and (len(old.checks) > len(new.checks) or
                              len(old.checks) + old.warnings > len(new.checks) + new.warnings):
                notices[path, "test-fewer-checks"].append(new.name)

    for (path, name), losses in switched.items():
        off = losses[0][2]
        evidence = [(old.name, old.body, new, why.reason, why.evidence) for old, new, why in losses]
        label = losses[0][1] if len(losses) == 1 else name
        if label == "<module>":
            owners = {new.rpartition(".")[0] for _, new, _ in losses}
            label = (owners.pop() if len(owners) == 1 else "") or "module"
        detail = "%s: no longer collected (%s)" % (label, off.reason)
        changes.append(Change(path, off.line, "skipped", detail, _digest(repr(evidence))))
    for (path, rule), names in notices.items():
        if path in failed:
            continue
        label = "tests gone" if rule == "test-gone" else "fewer checks"
        more = " and %d more" % (len(names) - 3) if len(names) > 3 else ""
        notes.append(Notice(path, rule, "%s: %s%s" % (label, ", ".join(names[:3]), more)))
    return [c for c in changes if c.path not in failed], notes
