"""Checks can disappear without a single skip marker."""
import textwrap
import unittest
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

    def test_one_per_kind_and_no_notice_for_a_blocked_test(self):
        old = EXACT + "\nassert x == 3\nassert y\nself.assertRaises(ValueError, f)"
        new = "assert price\nassert x\nself.assertRaises(Exception, f)"
        changes, notes = compare(old, new)
        self.assertCountEqual([c.kind for c in changes], ["loose", "error"])
        self.assertFalse(notes)
        self.assertNotEqual(changes[0].content, compare(old, new.replace("assert x", "assert x > 0"))[0][0].content)


class Pairing(unittest.TestCase):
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
