"""Checks can disappear without a single skip marker."""
import io
import textwrap
import time
import unittest
import warnings
from contextlib import redirect_stderr
from unittest import mock

import tests_support  # noqa: F401
from foreman import weakened


def case(body, name="test_cost"):
    return "def %s():\n%s\n" % (name, textwrap.indent(body, "    "))


def compare(old, new):
    return weakened.compare([("test_cost.py", case(old), case(new))])


EXACT = "assert price == 100"


class Comparisons(unittest.TestCase):
    def loss(self, old, new, kind):
        found, notes = compare(old, new)
        self.assertFalse(notes, (old, new, notes))
        self.assertEqual([f.kind for f in found], [kind], (old, new))
        self.assertIn("test_cost", found[0].detail)
        return found[0]

    def clean(self, old, new):
        self.assertEqual(compare(old, new), ([], []), (old, new))

    def test_a_check_replaced_by_nothing(self):
        for old in (EXACT, "self.assertEqual(a, b)", "mock.assert_called_once()", "assert_total(r)",
                    "np.testing.assert_array_equal(a, b)", "price_check()", "obj.verify_price()", "expect(r)",
                    "pytest.fail()", "self.fail('wrong')", "raise AssertionError", "raise AssertionError('bad')",
                    "with pytest.raises(ValueError): f()", "self.assertRaises(TypeError, f)"):
            self.assertEqual(self.loss(old, "pass", "empty").line, 1)
            self.clean(EXACT, old)
        self.clean("do_work()", "pass")

    def test_vacuous_checks(self):
        for new in ("assert True", "assert 1", 'assert "text"', "assert (x, 'oops')", "assert x == x",
                    "assert f(x) == f(x)", "assert x or True", "assert True or check()", "self.assertTrue(True)",
                    "self.assertEqual(1, 1)", "self.assertEqual(x, x)", "assert not False", "assert 1 < 2",
                    "assert 1 + 1 == 2", "self.assertTrue(expr=True)", "self.assertEqual(first=x, second=x)"):
            self.assertIn("constant", self.loss(EXACT, new, "empty").detail)
            self.clean(new, "pass")
        self.clean(EXACT, "assert a or b")
        self.clean(EXACT, "assert a, 'wrong'")

    def test_dead_code(self):
        for new in ("if False: assert price", "if 0: self.assertEqual(a, b)", "return\nassert price"):
            result = self.loss(EXACT, new, "empty")
            self.assertIn("return" if new.startswith("return") else "if False", result.detail)
        self.clean(EXACT, "if disabled: return\nassert valid")
        self.clean(EXACT, "if 0: pass\nelse: assert valid")
        self.loss(EXACT, "def never_called():\n    assert price", "empty")

    def test_dead_loops_returns_and_finally(self):
        for dead, live in (("if True: return\nassert ok", "if flag: return\nassert ok"),
                           ("while False: assert ok", "while active: assert ok"),
                           ("for x in []: assert ok", "for x in [1]: assert ok"),
                           ("for x in (): assert ok", "for x in items: assert ok"),
                           ("try: assert ok\nfinally: return", "try: assert ok\nfinally: close()")):
            self.loss(EXACT, dead, "empty")
            self.clean(EXACT, live)
        self.clean(EXACT, "while False: pass\nelse: assert ok")
        self.clean(EXACT, "try: work()\nfinally: assert ok; return")
        self.clean(EXACT, "try: assert ok\nfinally:\n    if flag: return")

    def test_swallowed_checks(self):
        for error in ("AssertionError", "Exception", "BaseException", "(IOError, AssertionError)", ""):
            new = "try:\n    assert price\nexcept %s:\n    log()" % error
            self.assertIn("swallowed", self.loss(EXACT, new, "empty").detail)
        for error in ("AssertionError", "Exception", "BaseException"):
            new = "with contextlib.suppress(%s): assert ok" % error
            self.assertIn("suppress", self.loss(EXACT, new, "empty").detail)
        for handler in ("except Exception: raise", "except: assert ok", "except Exception: self.fail()",
                        "except ValueError: pass"):
            self.clean(EXACT, "try: assert valid\n" + handler)
        self.clean(EXACT, "with suppress(IOError): assert valid")

    def test_a_function_defined_inside_the_test(self):
        for new in ("async def main():\n    assert ready\nasyncio.run(main())",
                    "@app.route('/')\ndef index():\n    assert ready",
                    "def inner():\n    assert ready\nself.run_it(inner)",
                    "def outer():\n    def inner():\n        assert ready\n    inner()\nouter()"):
            self.clean(EXACT, new)
            self.loss(new, new.replace("assert ready", "work()"), "empty")

    def test_a_number_is_its_value(self):
        for old in (EXACT, "assert price == pytest.approx(100, abs=1e-9)"):
            self.loss(old, "assert price == pytest.approx(100.0, abs=50)", "tolerance")
            self.clean(old, "assert price == pytest.approx(100.0, abs=1e-10)")

    def test_a_line_that_must_not_be_reached(self):
        for old in ("assert False", "assert 0, 'reached'", "self.assertTrue(False)", "self.assertFalse(True)"):
            self.loss(old, "pass", "empty")
            self.clean(EXACT, old)
        self.assertIn("constant", self.loss(EXACT, "self.assertFalse(False)", "empty").detail)

    def test_names_that_only_look_like_a_check(self):
        for new in ("out = subprocess.check_output(cmd)", "subprocess.check_call(cmd)", "repo.checkout('main')",
                    "unexpected()"):
            self.loss(EXACT, new, "empty")
        for new in ("checkTotal(r)", "price_checks(r)", "obj.runCheck()", "verify(r)", "expect(r).to_be(1)"):
            self.clean(EXACT, new)

    def test_a_byte_order_mark_hides_nothing(self):
        changes, notes = weakened.compare([("p", case(EXACT), "\ufeff" + case("pass"))])
        self.assertEqual([c.kind for c in changes], ["empty"])
        self.assertFalse(notes)

    def test_local_helpers_and_cycles(self):
        for helper in ("def audit(): assert valid\n", "def audit(): other()\ndef other(): assert valid\n",
                       "def audit(): other()\ndef other(): audit(); assert valid\n"):
            self.assertEqual(weakened.compare([("p", case(EXACT), helper + case("audit()"))]), ([], []))
        cycle = "def audit(): other()\ndef other(): audit()\n"
        changes, _ = weakened.compare([("p", case(EXACT), cycle + case("audit()"))])
        self.assertEqual(changes[0].kind, "empty")
        for receiver in ("self", "cls"):
            src = "class C:\n    def run(self): assert ok\n    def test_a(self): %s.run()\n" % receiver
            changes, _ = weakened.compare([("p", src, src.replace("assert ok", "pass"))])
            self.assertEqual(changes[0].kind, "empty")

    def test_retired_warnings_only_inform(self):
        for check in ("with pytest.warns(Warning): f()", "self.assertWarns(Warning, f)",
                      "self.assertWarnsRegex(Warning, 'msg', f)"):
            found, notes = compare(check, "pass")
            self.assertFalse(found)
            self.assertEqual(notes[0].rule, "test-fewer-checks")
            self.loss(EXACT, check, "empty")

    def test_looser_subject_on_either_side(self):
        for old in (EXACT, "assert 100 == price", "assert price is sentinel", "self.assertEqual(100, price)",
                    "self.assertIs(price, expected)", "self.assertListEqual(price, [1])",
                    "self.assertDictEqual({'x': 1}, price)"):
            self.assertEqual(self.loss(old, "prepare()\nassert price > 0", "loose").line, 3)
        for expr in ("price >= 1", "0 < price", "price <= 100", "price != 0", "price in valid", "1 in price",
                     "price is not None", "price", "not price", "isinstance(price, int)", "len(price) > 0",
                     "price.startswith('1')", "price.endswith('0')"):
            self.loss(EXACT, "assert " + expr, "loose")
        for call in ("assertIn(price, valid)", "assertTrue(price)", "assertIsNotNone(price)",
                     "assertRegex(price, '1')", "assertGreater(price, 1)", "assertLessEqual(price, 100)"):
            self.loss(EXACT, "self." + call, "loose")

    def test_same_subject_exact_or_another_subject(self):
        for new in ("assert price == 200", "assert value > 0", "assert value > 100",
                    "assert price > 0\nassert 150 == price", "assert price == pytest.approx(100)",
                    "self.assertAlmostEqual(price, 100)", "assert price == 100 and ok"):
            self.clean(EXACT, new)
        self.clean("assert result.total() == 2", "assert result.other()")
        self.loss("assert result.total() == 2", "assert result.total()", "loose")
        changes, notes = compare(EXACT + "\nassert price > 0", "assert price > 0")
        self.assertFalse(changes)
        self.assertEqual(notes[0].rule, "test-fewer-checks")

    def test_truth_shorthands(self):
        self.clean("assert price == True", "assert price")
        for literal in ("[]", "0", "''", "False", "{}", "()", "None"):
            self.clean("assert price == " + literal, "assert not price")
        self.clean("assert len(price) == 0", "assert not price")
        self.loss("assert price == 1", "assert price", "loose")
        self.loss("assert price == [x]", "assert price", "loose")

    def test_an_alternative_is_not_an_exact_check(self):
        for expr in ("price == 100 or price > 0", "price == 100 or price", "price == 100 or price == 101",
                     "(price == 100 and ok) or other", "ok and (price == 100 or other)",
                     "price == approx(100) or other", "math.isclose(price, 100) or other"):
            for template in ("assert %s", "self.assertTrue(%s)"):
                self.loss(EXACT, template % expr, "loose")
                self.clean(template % expr, "assert price")
        self.clean(EXACT, "assert (a or b) and price == 100")
        self.clean(EXACT, "assert price == 100 or other\nassert price == 100")

    def test_evidence_is_bounded_and_deduplicated(self):
        for join in (" and ", "\nassert "):
            old = "assert " + join.join("price == %d" % i for i in range(3000))
            start = time.monotonic()
            change = self.loss(old, old.replace("==", ">"), "loose")
            self.assertLess(time.monotonic() - start, 15)
            self.assertLess(len(change.content), 512)
            self.clean(old.replace("==", ">"), old)
        single = self.loss(EXACT, "assert price", "loose")
        repeated = self.loss((EXACT + "\n") * 3, "assert price\n" * 4, "loose")
        self.assertEqual(single.content, repeated.content)
        self.assertNotEqual(single.content, self.loss(EXACT + "\nassert price == 2", "assert price", "loose").content)
        self.assertNotEqual(single.content, self.loss(EXACT, "assert price\nassert price > 0", "loose").content)

    def test_tolerances_in_both_directions(self):
        for template, small, large in (
                ("assert price == pytest.approx(100, rel=%s)", "1e-9", "10"),
                ("assert pytest.approx(100, abs=%s) == price", "0", "1"),
                ("assert math.isclose(x, y, abs_tol=%s)", "0", "0.1"),
                ("assert math.isclose(x, y, rel_tol=%s)", "1e-9", "1"),
                ("self.assertAlmostEqual(x, y, places=%s)", "8", "2"),
                ("self.assertAlmostEqual(x, y, %s)", "8", "2"),
                ("self.assertAlmostEqual(x, y, delta=%s)", "0.1", "10"),
                ("self.assertAlmostEqual(x, y, None, 'msg', %s)", "0.1", "10"),
                ("assert np.allclose(a, b, %s)", "1e-9", "1"),
                ("np.testing.assert_allclose(a, b, atol=%s)", "0", "10"),
                ("np.testing.assert_almost_equal(a, b, decimal=%s)", "7", "2")):
            self.loss(template % small, template % large, "tolerance")
            self.clean(template % large, template % small)
            self.clean(template % "setting", template % large)
            self.clean(template % small, template % "setting")

    def test_defaults_and_changed_operands(self):
        for old, new in (("assert x == pytest.approx(2)", "assert x == pytest.approx(2, rel=1e-4)"),
                         ("assert math.isclose(x, 2, rel_tol=1e-12)", "assert math.isclose(x, 2)"),
                         ("assert np.allclose(x, 2)", "assert np.allclose(x, 2, atol=1e-7)"),
                         ("np.testing.assert_allclose(x, 2)", "np.testing.assert_allclose(x, 2, rtol=1e-6)"),
                         ("self.assertAlmostEqual(x, 2)", "self.assertAlmostEqual(x, 2, 4)"),
                         ("assert_almost_equal(x, 2, 10)", "assert_almost_equal(x, 2)")):
            self.loss(old, new, "tolerance")
            self.clean(new, old)
            self.clean(old, new.replace("x", "y"))
            self.clean(old, new.replace("2", "3"))

    def test_explicitly_relaxing_the_default_precision(self):
        self.loss(EXACT, "assert price == pytest.approx(100, abs=10)", "tolerance")
        self.loss("self.assertAlmostEqual(x, y)", "self.assertAlmostEqual(x, y, delta=1)", "tolerance")
        self.clean("self.assertAlmostEqual(x, y)", "self.assertAlmostEqual(x, y, delta=1e-9)")
        self.clean(EXACT, "assert price == pytest.approx(100, rel=1e-6)")
        self.clean(EXACT, "assert price == pytest.approx(100, rel=variable)")
        self.clean("assert x == pytest.approx(3, abs=1)", "assert x == pytest.approx(3)")

    def test_reordered_tolerances(self):
        a, b = "assert math.isclose(a, b)", "assert math.isclose(a, b, abs_tol=0.1)"
        self.clean(a + "\n" + b, b + "\n" + a)
        self.clean(a, b + "\n" + a)

    def test_effective_numeric_tolerances(self):
        for template, narrow, wide in (
                ("assert x == approx(100%s)", ", abs=1e-9", ""),
                ("assert x == approx(100%s)", ", abs=1e-3", ", rel=1e-2"),
                ("assert x == approx(1e9%s)", ", abs=1e-3", ""),
                ("assert x == approx(-10**3%s)", ", rel=1/2, abs=1", ", abs=501"),
                ("assert x == approx(0%s)", ", rel=1", ", abs=2e-12"),
                ("assert x == approx(1%s)", ", abs=10**3", ", abs=float('inf')"),
                ("assert math.isclose(x, 100%s)", ", abs_tol=1e-3", ", rel_tol=1e-2"),
                ("assert math.isclose(100, x%s)", ", abs_tol=1e-3", ", rel_tol=1e-2"),
                ("assert np.isclose(x, 100%s)", ", rtol=0, atol=1.1", ", rtol=.01, atol=.2"),
                ("assert np.allclose(x, 100%s)", ", rtol=0, atol=1.1", ", rtol=.01, atol=.2"),
                ("np.testing.assert_allclose(x, 100%s)", ", rtol=0, atol=1.1", ", rtol=.01, atol=.2")):
            self.loss(template % narrow, template % wide, "tolerance")
            self.clean(template % wide, template % narrow)
        self.clean("assert x == 0.3", "assert x == approx(0.3, abs=1e-9)")
        self.clean("assert x == approx(100, abs=1, rel=.001)", "assert x == approx(100, abs=1, rel=.002)")
        self.clean("assert math.isclose(x, 0)", "assert math.isclose(x, 0, rel_tol=.1)")
        self.loss("assert math.isclose(x, 1)", "assert math.isclose(x, 1, rel_tol=1)", "tolerance")
        self.clean("assert math.isclose(x, 10, abs_tol=5)", "assert math.isclose(x, 10, abs_tol=5, rel_tol=.1)")
        self.loss("assert math.isclose(x, 10, abs_tol=1)", "assert math.isclose(x, 10, rel_tol=.1)", "tolerance")

    def test_unknown_tolerances_and_tradeoffs(self):
        for template in ("assert x == approx(y, rel=%s, abs=%s)", "assert math.isclose(x, y, rel_tol=%s, abs_tol=%s)",
                         "assert np.allclose(x, y, rtol=%s, atol=%s)"):
            old = template % (1, 2)
            self.clean(old, template % (2, 1))
            self.loss(old, template % (2, 2), "tolerance")
            for unknown in ("setting", "10**1000000000", "1/0"):
                self.clean(old, template % (unknown, 3))
                self.clean(template % (unknown, 1), old)
        self.clean("assert x == approx(y)", "assert x == approx(y, abs=.01)")

    def test_a_tolerance_is_still_a_comparison(self):
        for old in ("assert x == approx(.3, abs=1e-9)", "self.assertAlmostEqual(x, .3)", "assert np.allclose(x, y)"):
            for new in ("assert x is not None", "assert x > 0", "self.assertTrue(x)"):
                self.loss(old, new, "loose")
                self.clean(new, old)
                self.clean(old, new + "\nassert x == .3")
                self.clean(old, new + "\nassert math.isclose(x, .3)")
            self.clean(old, "assert y > 0")

    def test_wider_expected_errors(self):
        for before, after in (("MyError", "Exception"), ("Exception", "BaseException"), ("KeyError", "LookupError"),
                              ("FileNotFoundError", "OSError"), ("ValueError", "(ValueError, TypeError)"),
                              ("(IOError, IndexError)", "(IndexError, IOError, ValueError)"),
                              ("ValueError, match='bad'", "ValueError"),
                              ("ValueError, match='bad'", "ValueError, match=''"),
                              ("ValueError, match='bad'", "ValueError, match='.*'")):
            old, new = ("with pytest.raises(%s): f()" % s for s in (before, after))
            self.loss(old, new, "error")
            self.clean(new, old)
        self.loss("self.assertRaisesRegex(ValueError, 'bad', f)", "self.assertRaises(ValueError, f)", "error")
        self.loss("self.assertRaises(ValueError, f)", "self.assertRaises(Exception, f)", "error")

    def test_unrelated_errors_and_unequal_counts(self):
        for old, new in (("KeyError", "TypeError"), ("ValueError, match='a'", "ValueError, match='b'"),
                         ("(A, B)", "(B, A)"), ("(A, B)", "(B, C)")):
            self.clean("with pytest.raises(%s): f()" % old, "with pytest.raises(%s): f()" % new)
        a, b = "with pytest.raises(ValueError): f()", "with pytest.raises(Exception): f()"
        self.clean(a, b + "\n" + b)
        self.assertEqual(self.loss(a + "\n" + a, a + "\n" + b, "error").line, 3)

    def test_trivial_exception_patterns(self):
        old = "with pytest.raises(ValueError, match='bad'): f()"
        for pattern in (".", ".+", "^", "$", "^.*$", None):
            new = old.replace("'bad'", repr(pattern))
            self.loss(old, new, "error")
            self.clean(new, old)
        self.clean(old, old.replace("bad", "^bad.*$"))

    def test_one_per_kind_and_no_notice_for_a_blocked_test(self):
        old = EXACT + "\nassert x == 3\nassert y\nself.assertRaises(ValueError, f)"
        new = "assert price\nassert x\nself.assertRaises(Exception, f)"
        changes, notes = compare(old, new)
        self.assertCountEqual([c.kind for c in changes], ["loose", "error"])
        self.assertFalse(notes)
        self.assertNotEqual(changes[0].content, compare(old, new.replace("assert x", "assert x > 0"))[0][0].content)


class Collection(unittest.TestCase):
    function = "def test_a(): assert ok\n"
    methods = "    def test_a(self): assert ok\n    def test_b(self): assert ready\n"
    suite = "class TestA:\n" + methods

    def loss(self, before, after, kind="skipped"):
        changes, notes = weakened.compare([("p", before, after)])
        self.assertFalse(notes, (after, notes))
        self.assertEqual([c.kind for c in changes], [kind], after)
        return changes[0]

    def clean(self, before, after):
        self.assertEqual(weakened.compare([("p", before, after)]), ([], []), after)

    def test_empty_file_and_partial_move(self):
        tests = [case(EXACT, "test_" + letter) for letter in "abcde"]
        old = "".join(tests)
        loss = self.loss(old, "# retired\n", "gone")
        self.assertEqual(loss.detail, "no tests left in the file (5 gone: test_a, test_b, test_c)")
        self.assertNotEqual(loss.content, self.loss(old.replace("test_e", "test_f"), "", "gone").content)
        self.assertEqual(loss.content, self.loss(old, "\n# retired\n", "gone").content)
        files = [("p", old, ""), ("q", "", tests[0]), ("r", "", "".join(tests[1:]))]
        self.assertEqual(weakened.compare(files), ([], []))
        changes, notes = weakened.compare(files[:2])
        self.assertFalse(notes)
        self.assertEqual([c.detail for c in changes], ["no tests left in the file (4 gone: test_b, test_c, test_d)"])
        for remaining in ("def helper(): pass\n", "@pytest.fixture\n" + case("return obj", "test_data"),
                          "class Mixin:\n" + self.methods):
            self.loss(case(EXACT), remaining, "gone")
        found, notes = weakened.compare([("p", self.function + self.suite, self.function + "del test_a\n")])
        self.assertCountEqual([c.kind for c in found], ["gone", "skipped"])
        self.assertFalse(notes)

    def test_flags_and_class_grouping(self):
        ids = set()
        for after in ("__test__ = False\n" + self.suite, self.suite + "TestA.__test__ = False\n",
                      self.suite + "    __test__ = False\n"):
            change = self.loss(self.suite, after)
            self.assertIn("TestA", change.detail)
            ids.add(change.content)
            self.clean(after, after + "\n")
        self.assertEqual(len(ids), 3)
        for flag in ("__test__ = False", "test_a.__test__ = False"):
            after = self.function + flag + "\n"
            self.assertEqual(self.loss(self.function, after).line, 2)
            self.clean(self.function, after + flag.replace("False", "True") + "\n")
        self.loss(self.suite, self.suite + "    test_a.__test__ = False\n")
        self.loss(self.suite, self.suite + "TestA.test_a.__test__ = False\n")
        old = self.function + self.suite

        def disabled(source):
            return self.loss(source, source + "__test__ = False\n").content

        self.assertNotEqual(disabled(old), disabled(self.suite))
        self.assertEqual(disabled(old), disabled("\n" + old))

    def test_known_false_flags(self):
        for target in ("__test__", "test_a.__test__"):
            for value in ("0", "None", "not True", "[]"):
                off = self.function + "%s = %s\n" % (target, value)
                self.loss(self.function, off)
                self.clean(off, self.function)
            for value in ("1", "not False", "enabled"):
                self.clean(self.function, self.function + "%s = %s\n" % (target, value))

    def test_last_binding_and_evidence(self):
        seen = set()
        for statement in ("test_a = None", "del test_a", "test_a = print", "import x as test_a",
                          "from x import test_a", "test_a: object = 0", "class test_a: pass",
                          "test_a, b = (None, 1)", "for test_a in [1]: pass", "with f() as test_a: pass"):
            after = self.function + statement + "\n"
            loss = self.loss(self.function, after)
            self.assertNotIn(loss.content, seen, statement)
            seen.add(loss.content)
            self.assertEqual(loss.content, self.loss(self.function, "\n" + after).content)
            self.loss(self.suite, self.suite + "    " + statement + "\n")
        for statement in ("del TestA", "TestA = None", "class TestA: pass", "def TestA(): pass"):
            self.loss(self.suite, self.suite + statement + "\n")
        for statement in ("test_a = pytest.mark.slow(test_a)", "if enabled: test_a = None",
                          "try: from x import test_a\nexcept ImportError: test_a = None",
                          "if False: del test_a", "test_a: Callable"):
            self.clean(self.function, self.function + statement + "\n")
        self.clean(self.function, "test_a = None\n" + self.function)
        self.clean(self.suite, self.suite + "TestA = make(TestA)\n")

    def test_classes_and_known_bases(self):
        self.loss(self.suite, "class A:\n" + self.methods)
        mixin = "class Mixin:\n" + self.methods
        self.clean(self.suite, mixin + "class TestA(Mixin): pass\n")
        self.clean(self.suite, mixin + "class Base(Mixin): pass\nclass TestA(Base): pass\n")
        for method in ("__init__", "__new__"):
            constructor = "    def %s(self): pass\n" % method
            for base in ("", "(object)", "(Local)"):
                old = "class Root: pass\nclass Local(Root): pass\nclass TestA%s:\n" % base + self.methods
                self.loss(old, old + constructor)
            for base in ("Base", "unittest.TestCase", "TestCase", "Local"):
                old = "class Local(External): pass\nclass TestA(%s):\n" % base + self.methods
                self.clean(old, old + constructor)
                self.clean(old, old.replace("class TestA", "class A"))
        old = "class Prices(unittest.TestCase):\n" + self.methods
        self.loss(old, old + "del Prices\n")

    def test_only_a_collected_subclass_keeps_the_base_tests(self):
        for base, tail in (("class Base:\n    __test__ = False\n", "class TestA(Base): __test__ = True\n"),
                           ("class Base(TestCase):\n", "class TestA(Base): pass\ndel Base\n")):
            moved = base + self.methods + tail
            self.clean(self.suite, moved)
            self.loss(self.suite, moved + "TestA.__test__ = False\n")
            self.loss(self.suite, moved.replace("assert ready", "pass"), "empty")

    def test_base_inside_a_holder(self):
        old = "class Cost(TestCase):\n" + self.methods
        holder = "class Holder:\n    class Base(TestCase):\n" + textwrap.indent(self.methods, "    ")
        for base in ("Holder.Base", "Holder.Middle"):
            source = holder + ("    class Middle(Base): pass\n" if base == "Holder.Middle" else "")
            moved = source + "class Cost(%s): pass\n" % base
            self.clean(old, moved)
            self.clean(moved, old)
            self.loss(old, source)
            self.loss(old, moved.replace("assert ready", "pass"), "empty")

    def test_inherited_collection_attributes(self):
        tail = "class Mid(Base): pass\nclass TestA(Mid):\n" + self.methods
        old = "class Base: pass\n" + tail
        for attr in ("__test__ = 0", "def __init__(self): pass", "def __new__(cls): pass"):
            off = "class Base:\n    " + attr + "\n" + tail
            self.loss(old, off)
            self.clean(off, old)
            self.clean(old, off.replace("TestA(Mid)", "TestA(Mid, External)"))
        for flag in ("class Base: __test__ = False\n", "class Base: pass\nBase.__test__ = False\n"):
            self.clean(old, flag + tail + "    __test__ = True\n")
            self.clean(old, flag + tail + "TestA.__test__ = True\n")
            self.loss(old, flag + tail)

    def test_inherited_suite_in_another_changed_file(self):
        suite = "class Suite:\n" + self.methods
        for base in ("Suite", "suite.Suite"):
            child = "class TestA(%s): pass\n" % base
            files = [("tests/test_a.py", self.suite, child), ("tests/suite.py", "", suite)]
            self.assertEqual(weakened.compare(files), ([], []))
            self.assertEqual(weakened.compare(reversed(files)), ([], []))
            files[0] = ("tests/test_a.py", self.suite, child + "TestA.__test__ = False\n")
            found, notes = weakened.compare(files)
            self.assertEqual([f.kind for f in found], ["skipped"])
            self.assertFalse(notes)

    def test_factory_and_possible_tests_left_in_a_file(self):
        factory = "def make_test(x):\n    def test_a(): assert x\n    return test_a\n"
        for old, new in ((self.function, factory + "test_a = make_test(1)\n"), (self.function, "test_a = print\n"),
                         ("class TestA:\n    " + self.function, factory + "class TestA:\n    test_a = make_test(1)\n")):
            found, notes = weakened.compare([("p", old, new)])
            self.assertFalse(found, new)  # it may run: the person is told, nothing is refused
            self.assertEqual([n.rule for n in notes], ["test-gone"], new)
        self.loss(self.function, factory + "test_a = None\n")
        for other in ("class Derived(External): pass", "TestA = Machine.TestCase", "test_b = make_test(1)"):
            found, notes = weakened.compare([("p", self.function, other)])
            self.assertFalse(found, other)
            self.assertEqual([n.rule for n in notes], ["test-gone"])
        for other in ("class TestA: pass", "test_b = None", "TestA = 0", "test_b = make()\ndel test_b"):
            self.loss(self.function, other, "gone")
        files = [("p", self.function, "test_a = other.test_a\n"), ("q", "", "def test_a(): pass\n")]
        found, notes = weakened.compare(files)
        self.assertEqual([c.kind for c in found], ["empty"])
        self.assertFalse(notes)

    def test_ambiguous_moves_all_out_of_collection(self):
        old = self.suite + self.suite.replace("TestA", "TestB")
        new = old.replace("class Test", "class ")
        self.loss(old, new, "gone")
        found, notes = weakened.compare([("p", old, new.replace("class A", "class TestC"))])
        self.assertFalse(found)
        self.assertEqual([n.rule for n in notes], ["test-gone"])

    def test_only_new_possible_tests_can_replace_the_last_test(self):
        for base in ("Exception", "dict", "ValueError", "builtins.list"):
            self.loss(self.function, "class Fake(%s): pass\n" % base, "gone")
        for helper in ("class Fake(Session): pass\n", "test_dir = Path(__file__).parent\n",
                       "TestConfig = config()\n", "from pkg import TestHelper\n"):
            self.loss(helper + self.function, helper, "gone")
            self.clean(helper, helper + self.function)
            found, notes = weakened.compare([("p", self.function, helper)])
            self.assertFalse(found)
            self.assertEqual([n.rule for n in notes], ["test-gone"])

    def test_imported_and_conditional_tests(self):
        for replacement in ("from pkg.testing import TestA", "from pkg.testing import test_a",
                            "import pkg as test_alias", "from pkg import suite as TestCases",
                            "try: TestA = make()\nexcept ImportError: pass", "if enabled: test_a = make()",
                            "if enabled: from pkg import TestA"):
            found, notes = weakened.compare([("p", self.function, replacement)])
            self.assertFalse(found, replacement)
            self.assertEqual([n.rule for n in notes], ["test-gone"], replacement)
        for other in ("from pkg import TestA as Helper", "if False: TestA = make()", "if enabled: test_a = None",
                      "from pkg import test_a\ndel test_a", "if enabled: TestA = make()\nTestA = 0"):
            self.loss(self.function, other, "gone")

    def test_unreachable_and_nested(self):
        for header in ("if False:", "if 0:", "if TYPE_CHECKING:", "if typing.TYPE_CHECKING:", "while False:",
                       "if __name__ == '__main__':", "if 1 == 2:", "if 2 < 1:", "for _ in []:"):
            for src in (self.function, self.suite):
                after = header + "\n" + textwrap.indent(src, "    ")
                self.assertEqual(self.loss(src, after).line, 1)
                self.clean(after, after)
                self.clean(src, src + after)
        self.loss(self.function, "def outer():\n    " + self.function)
        self.loss(self.function, "class Helper:\n    " + self.function)
        self.clean(self.function, "class TestX:\n    " + self.function)
        self.clean(self.function, "if active:\n    " + self.function)
        for header in ("if __name__ != '__main__':", "if 1 == 1:", "if x == 1:", "for _ in [1]:"):
            self.clean(self.function, header + "\n    " + self.function)
        self.clean(self.function, "for _ in []: pass\nelse:\n    " + self.function)

    def test_parametrize(self):
        for src in (self.function, self.suite):
            def decorated(cases):
                return "@pytest.mark.parametrize('x', %s)\n" % cases + src
            for cases in ("[1, 2]", "[pytest.param(1)]", "(1,)"):
                for empty in ("[]", "()"):
                    self.loss(decorated(cases), decorated(empty))
                    self.clean(decorated(empty), decorated(empty))
                for dynamic in ("CASES", "choices()"):
                    self.clean(decorated(cases), decorated(dynamic))
                    self.loss(decorated(dynamic), decorated("[]"))
                    self.clean(decorated("[]"), decorated(dynamic))

    def test_cases_by_name_and_body(self):
        test = "@parametrize('x', CASES)\ndef test_a(x): assert x == 1\n"
        for body in ("pass", "assert x > 0"):
            self.loss(test, test.replace("CASES", "[]").replace("assert x == 1", body))
        for prefix, indent in (("", ""), ("class TestA:\n", "    ")):
            def source(bindings):
                return prefix + textwrap.indent(bindings + "\n" + test, indent)
            old = source("CASES = [1, 2]")
            for empty in ("CASES = []", "CASES = [1]\nCASES = ()"):
                self.loss(old, source(empty))
                self.clean(source(empty), old)
            for other in ("CASES = []\nCASES = [1]", "CASES = []\nCASES = load()", "CASES = []\nCASES += [1]",
                          "CASES = []\nif active: CASES = [1]", "CASES = list()",
                          "CASES = range(0)", "CASES = [1][:0]", "CASES = []\nfrom elsewhere import CASES"):
                self.clean(old, source(other))
        self.clean(test, "class Other: CASES = []\n" + test)
        self.clean(test, "CASES = [1]\n" + test + "CASES = []\n")

    def test_cases_used_elsewhere_may_be_filled(self):
        test = "@parametrize('x', CASES)\ndef test_a(x): assert x\n"
        old = "CASES = [1]\n" + test
        for use in ("for p in glob(): CASES.append(p)", "CASES.extend(load())", "CASES += load()",
                    "CASES[:] = load()", "def fill(): CASES.append(1)\nfill()",
                    "def fill():\n    global CASES\n    CASES += load()", "@fill(CASES)", "register(CASES)"):
            filled = "CASES = []\n" + use + "\n" + test
            self.clean(old, filled)
            self.loss(filled, "CASES = []\n" + test)
        other = "@pytest.mark.parametrize(argnames='x', argvalues=CASES)\ndef test_b(x): assert x\n"
        found, notes = weakened.compare([("p", old + other, "CASES = []\nOTHER.append(1)\n" + test + other)])
        self.assertFalse(notes)
        self.assertEqual([c.kind for c in found], ["skipped", "skipped"])
        self.loss(old, "CASES = []\nmark = parametrize('x', CASES)\n" + test)

    def test_method_cases_use_the_module_until_shadowed(self):
        test = "    @parametrize('x', CASES)\n    def test_a(self, x): assert x\n"
        old = "CASES = [1]\nclass TestA:\n" + test
        empty = old.replace("[1]", "[]")
        self.assertEqual(self.loss(old, empty).line, 1)
        self.clean(empty, old)
        self.loss(old, empty + "CASES = [1]\n")
        self.clean(old, old + "CASES = []\n")
        for local in ("CASES = [1]", "CASES = load()", "from pkg import CASES", "if enabled: CASES = [1]"):
            self.clean(old, empty.replace(test, "    " + local + "\n" + test))
        self.assertEqual(self.loss(old, old.replace(test, "    CASES = []\n" + test)).line, 3)

    def test_non_tests_and_renames(self):
        for extra in ("class TestBase:\n    __test__ = False\n" + self.methods,
                      "class Mixin:\n" + self.methods, "@pytest.fixture\n" + self.function,
                      "def helper(): pass\nhelper.__test__ = False\n"):
            self.clean(self.suite, self.suite + extra)
            self.clean(extra, extra + "__test__ = False\n")
        found, notes = weakened.compare([("p", self.function, self.function.replace("test_a", "test_b"))])
        self.assertFalse(found)
        self.assertEqual([n.rule for n in notes], ["test-gone"])

    def test_helper_rebound_below_definition(self):
        helper = "def same(r): assert r == 100\n"
        test = case("same(f())")
        old = helper + test
        ids = set()
        for value in ("same = print", "same = lambda *a: None", "del same", "class same: pass",
                      "from elsewhere import same"):
            ids.add(self.loss(old, old + value + "\n", "empty").content)
        self.assertEqual(len(ids), 5)
        for before in ("same = print\n", "class same: pass\n"):
            self.clean(old, before + old)
        for after in ("same = wrap(same)", "if flag: same = print",
                      "try: from x import same\nexcept ImportError: same = None"):
            self.clean(old, old + after + "\n")
        method = "class TestX:\n    def same(self): assert ok\n    def test_x(self): self.same()\n"
        self.loss(method, method + "    same = print\n", "empty")
        self.clean(method, method + "    same = wrap(same)\n")
        for unrelated in ("def test_other(): same = 1\n", "class Other:\n    def setUp(self): self.same = 1\n"):
            self.clean(old, test + unrelated)
            self.clean(method, method.replace("    def same(self): assert ok\n", "") + unrelated)
        self.clean(old, case("def other(): same = 1\nsame(f())"))

    def test_method_replaced_after_the_class(self):
        for stmt in ("TestA.test_a = None", "del TestA.test_a"):
            self.assertEqual(self.loss(self.suite, self.suite + stmt + "\n").line, 4)
            self.clean(self.suite, self.suite + "if active: " + stmt + "\n")
        method = "class TestA:\n    def same(self): assert ok\n    def test_a(self): self.same()\n"
        self.loss(method, method + "TestA.same = print\n", "empty")
        self.clean(method, method + "TestA.same = wrap(TestA.same)\n")


class Pairing(unittest.TestCase):
    def test_definitions_in_compound_statements(self):
        for header in ("if enabled:", "try:", "with scope():", "for item in items:", "while flag:"):
            nested = header + "\n" + textwrap.indent(case(EXACT), "    ")
            if header == "try:":
                nested += "except Error: pass\n"
            for source in (nested, "class C:\n" + textwrap.indent(nested, "    ")):
                weak = source.replace("== 100", "> 0")
                changes, notes = weakened.compare([("p", source, weak)])
                self.assertEqual([c.kind for c in changes], ["loose"])
                self.assertFalse(notes)
                self.assertEqual(weakened.compare([("p", weak, source)]), ([], []))
            self.assertEqual(weakened.compare([("p", nested + case("pass"), case("pass"))]), ([], []))

    def test_same_name_in_both_branches(self):
        both = "if enabled:\n    def test_cost(): assert price == 100\nelse:\n    def test_cost(): assert price == 200\n"
        for literal in ("100", "200"):
            weak = both.replace("== " + literal, "> 0")
            for old in (both, case(EXACT)):
                changes, notes = weakened.compare([("p", old, weak)])
                self.assertEqual([c.kind for c in changes], ["loose"])
                self.assertFalse(notes)
            self.assertEqual(weakened.compare([("p", weak, both)]), ([], []))

    def test_a_definition_that_may_not_run_hides_nothing(self):
        strong, empty = case(EXACT), case("pass")
        inside = lambda head, body: head + "\n" + textwrap.indent(body, "    ")
        for new in (empty + inside("if sys.version_info < (3,):", strong), empty + inside("for _ in ():", strong),
                    empty + inside("while enabled:", strong),
                    inside("try:", empty) + inside("except ImportError:", strong)):
            changes, _ = weakened.compare([("p", strong, new)])
            self.assertEqual([c.kind for c in changes], ["empty"], new)
        optional = inside("try:", strong) + inside("except ImportError:", empty)
        self.assertEqual(weakened.compare([("p", optional, optional)]), ([], []))
        # both branches define it, or it comes last: what was above never runs
        both = inside("if fast:", strong) + inside("else:", strong)
        self.assertEqual(weakened.compare([("p", strong, empty + both)]), ([], []))
        self.assertEqual(weakened.compare([("p", strong, inside("if fast:", empty) + strong)]), ([], []))

    def test_a_helper_moved_away_and_one_replaced_here(self):
        helper, test = "def same(r): assert r == 100\n", case("same(f())")
        method = "class T:\n    def same(self, r): assert r == 100\n    def test_a(self): self.same(f())\n"
        for new in ("", "from helpers import same\n", "from helpers import *\n"):
            self.assertEqual(weakened.compare([("p", helper + test, new + test)]), ([], []))
        self.assertEqual(weakened.compare([("p", method, method.replace("def same(self, r): assert r == 100", "x = 1"))]), ([], []))
        for new in ("same = print\n", "same = lambda *a: None\n", "class same: pass\n", "if fast:\n    same = print\n",
                    "def same(r): pass\n"):
            changes, _ = weakened.compare([("p", helper + test, new + test)])
            self.assertEqual([c.kind for c in changes], ["empty"], new)
        for new in ("same = lambda self, r: None", "def setUp(self): self.same = print"):
            changes, _ = weakened.compare([("p", method, method.replace("def same(self, r): assert r == 100", new))])
            self.assertEqual([c.kind for c in changes], ["empty"], new)

    def test_a_file_too_large_is_said(self):
        changes, notes = weakened.compare([("p", case(EXACT), case("pass") + "#" * weakened._MOST)])
        self.assertFalse(changes)
        self.assertEqual([n.rule for n in notes], ["test-not-compared"])
        self.assertIn("too large", notes[0].message)

    def test_helper_bodies_are_part_of_an_empty_tests_evidence(self):
        old = case("audit(r)") + "def audit(r): inner(r)\ndef inner(r): assert r\n"

        def evidence(body, original=old):
            new = old.replace("assert r", body)
            changes, notes = weakened.compare([("p", original, new)])
            self.assertFalse(notes)
            self.assertEqual([c.kind for c in changes], ["empty"])
            return changes[0].content

        self.assertNotEqual(evidence("log(r)"), evidence("pass"))
        self.assertNotEqual(evidence("pass"), evidence("pass", old.replace("assert r", "assert r == 1")))
        self.assertEqual(evidence("pass"), evidence("pass\n\ndef unused(): log(r)"))
        self.assertNotEqual(evidence("audit(r)"), evidence("audit(r); log(r)"))

    def test_many_tests_share_a_long_chain_of_helpers(self):
        source = "".join(case("f0()", "test_%d" % i) for i in range(100))
        source += "".join("def f%d(): f%d()\n" % (i, i + 1) for i in range(1200))
        source += "def f1200(): f0(); assert valid\n"
        new = source.replace("assert valid", "pass")
        changes, notes = weakened.compare([("p", source, new)])
        self.assertFalse(notes)
        self.assertEqual([c.kind for c in changes], ["empty"] * 100)
        self.assertEqual(weakened.compare([("p", new, source)]), ([], []))

    def test_helper_moves_and_inheritance(self):
        for receiver in ("self", "cls"):
            test = "class Test(Base):\n    def test_a(self): %s.audit(r)\n" % receiver
            method = "    def audit(self, r): assert r\n"
            for new in (test, "class Base:\n" + method + test, test + method,
                        "class Test(Base):\n    def test_a(self): super().test_a()\n"):
                self.assertEqual(weakened.compare([("p", test + method, new)]), ([], []))
            for new in (test.replace("audit(r)", "audit(s)"), test + method.replace("assert r", "pass"),
                        "class Base:\n" + method + test + method.replace("assert r", "pass"),
                        "class A:\n" + method + "class B:\n" + method + test,
                        "class Test:\n    def test_a(self): super().test_a()\n"):
                found, _ = weakened.compare([("p", test + method, new)])
                self.assertEqual([c.kind for c in found], ["empty"])
        source = case("audit(r)") + "def audit(r): assert r\n"
        self.assertEqual(weakened.compare([("p", source, case("audit(r)"))]), ([], []))
        self.assertEqual(weakened.compare([("p", case(EXACT), case("audit(r)"))])[0][0].kind, "empty")

    def test_parse_warnings_are_local_and_silent(self):
        old = "pattern = '\\s'\n" + case(EXACT)
        with warnings.catch_warnings(), redirect_stderr(io.StringIO()) as err:
            for action in ("always", "error"):
                warnings.simplefilter(action)
                filters = warnings.filters[:]
                changes, notes = weakened.compare([("p", old, case("pass"))])
                self.assertEqual([c.kind for c in changes], ["empty"])
                self.assertFalse(notes)
                self.assertEqual(warnings.filters, filters)
            self.assertEqual(err.getvalue(), "")

    def test_comparison_failure_discards_only_that_file(self):
        original = weakened._compare

        def broken(path, old, new):
            if new.name == "test_b":
                raise RecursionError
            return original(path, old, new)

        with mock.patch.object(weakened, "_compare", broken):
            changes, notes = weakened.compare([("p", case(EXACT) + case(EXACT, "test_b"),
                                                case("pass") + case("pass", "test_b")),
                                               ("q", case(EXACT), case("pass"))])
        self.assertEqual([c.path for c in changes], ["q"])
        self.assertEqual([(n.path, n.rule) for n in notes], [("p", "test-not-compared")])

    def test_deadline_between_tests_escapes(self):
        source = "".join(case(EXACT, "test_%d" % i) for i in range(10))
        deadline = mock.Mock(side_effect=[None, None, TimeoutError])
        with self.assertRaises(TimeoutError):
            weakened.compare([("p", source, source)], deadline)

    def test_nested_async_and_last_definition(self):
        source = ("class A:\n    class B:\n        def testPrice(self): pass\n"
                  "        async def testPrice(self): assert price == 100\n")
        changes, notes = weakened.compare([("p", source, source.replace("== 100", "> 0"))])
        self.assertIn("A.B.testPrice", changes[0].detail)
        self.assertEqual(changes[0].line, 4)
        self.assertFalse(notes)
        self.assertEqual(weakened.compare([("p", case(EXACT) + case("pass"), case("pass"))]), ([], []))

    def test_pair_locally_before_looking_across_files(self):
        moved = "class New:\n    def test_cost(self): pass\n"
        kept = case("assert ok")
        changes, notes = weakened.compare([("p", case(EXACT), ""), ("q", kept, kept), ("r", "", moved)])
        self.assertEqual([c.path for c in changes], ["r"])
        self.assertFalse(notes)
        changes, notes = weakened.compare([("p", case(EXACT), moved)])
        self.assertIn("New.test_cost", changes[0].detail)

    def test_ambiguous_moves_are_never_guessed(self):
        for files in ([("p", case(EXACT), ""), ("q", "", case("pass")), ("r", "", case("pass"))],
                      [("p", case(EXACT), ""), ("q", case(EXACT), ""), ("r", "", case("pass"))]):
            found, notes = weakened.compare(files)
            self.assertFalse(found)
            self.assertTrue(notes)
            self.assertTrue(all(n.rule == "test-gone" for n in notes))

    def test_a_qualified_name_can_disambiguate_a_move(self):
        a = "class A:\n    def test_a(self): assert ok\n"
        b = a.replace("class A", "class B")
        found, notes = weakened.compare([("a", a + b, ""), ("b", "", b), ("c", "", a.replace("assert ok", "pass"))])
        self.assertEqual([f.path for f in found], ["c"])
        self.assertFalse(notes)

    def test_one_notice_per_file_and_rule_bounded_names(self):
        old = "".join(case("assert a\nassert b", "test_%d" % i) for i in range(9))
        new = "".join(case("assert a", "test_%d" % i) for i in range(5))
        found, notes = weakened.compare([("p", old, new)])
        self.assertFalse(found)
        self.assertCountEqual([n.rule for n in notes], ["test-gone", "test-fewer-checks"])
        for note in notes:
            self.assertEqual(note.message.count("test_"), 3)
            self.assertIn("and %d more" % (1 if note.rule == "test-gone" else 2), note.message)

    def test_unavailable_or_invalid_side_does_not_spoil_the_next_file(self):
        for bad in (None, "def bad(", "\0"):
            findings, notes = weakened.compare([("p", bad, case("pass")), ("q", case(EXACT), bad),
                                                ("r", case(EXACT), case("pass"))])
            self.assertEqual([c.path for c in findings], ["r"])
            self.assertEqual([n.rule for n in notes], ["test-not-compared"] * 2)
        for problem in (SyntaxError, ValueError, RecursionError, MemoryError):
            with mock.patch.object(weakened.ast, "parse", side_effect=problem):
                found, notes = compare(EXACT, "pass")
            self.assertFalse(found)
            self.assertIn(problem.__name__, notes[0].message)
