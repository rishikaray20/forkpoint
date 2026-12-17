"""cause/defuse.py: per-line def/use facts (stage 5, SPEC 8.1 test_defuse)."""

from __future__ import annotations

import ast
import textwrap
import unittest

from forkpoint.cause.defuse import EMPTY_STMT, CallSite, DefUse, StmtInfo, header_nodes  # noqa: F401


def du_for(src: str) -> DefUse:
    text = textwrap.dedent(src).lstrip("\n")
    return DefUse(lambda f: text if f == "m.py" else None)


class TestUsesDefs(unittest.TestCase):
    def test_simple_assign(self):
        i = du_for("x = a + b * c\n").at("m.py", 1)
        self.assertIsInstance(i, StmtInfo)
        self.assertEqual(i.uses, {"a", "b", "c"})
        self.assertEqual(i.defs, {"x"})
        self.assertEqual(i.text, "x = a + b * c")
        self.assertFalse(i.branch)
        self.assertIsNone(i.branch_kind)

    def test_target_forms(self):
        du = du_for("""
            a, (b, *c) = t
            d: int = e
            f += g
            h.i.j = k
            m[n] = o
            [p, q] = r
            """)
        self.assertEqual(du.at("m.py", 1).defs, {"a", "b", "c"})
        self.assertEqual(du.at("m.py", 2).defs, {"d"})
        self.assertEqual(du.at("m.py", 2).uses, {"e", "int"})
        aug = du.at("m.py", 3)
        self.assertEqual(aug.defs, {"f"})
        self.assertEqual(aug.uses, {"f", "g"})  # f += g reads f
        attr = du.at("m.py", 4)
        self.assertEqual(attr.defs, frozenset())
        self.assertEqual(attr.def_paths, {"h.i.j"})
        self.assertEqual(attr.mutates, {"h"})
        sub = du.at("m.py", 5)
        self.assertEqual(sub.defs, frozenset())
        self.assertEqual(sub.mutates, {"m"})
        self.assertEqual(sub.uses, {"m", "n", "o"})
        self.assertEqual(du.at("m.py", 6).defs, {"p", "q"})

    def test_walrus_del_import(self):
        du = du_for("""
            if (n := len(xs)) > 3:
                pass
            del old, d[k]
            import os.path as osp, json
            from a.b import c as d2, e
            """)
        w = du.at("m.py", 1)
        self.assertIn("n", w.defs)
        self.assertEqual(w.test_uses, {"len", "xs"})
        dl = du.at("m.py", 3)
        self.assertIn("old", dl.defs)
        self.assertIn("d", dl.mutates)
        self.assertEqual(du.at("m.py", 4).defs, {"osp", "json"})
        self.assertEqual(du.at("m.py", 5).defs, {"d2", "e"})

    def test_attribute_paths_and_subscripts(self):
        i = du_for("y = entry.expires + row[2] + self.a.b.c\n").at("m.py", 1)
        self.assertEqual(i.uses, {"entry", "row", "self"})
        self.assertTrue({"entry.expires", "self.a.b.c", "self.a.b", "self.a"} <= i.paths)

    def test_mutating_methods(self):
        du = du_for("""
            items.append(x)
            cfg.update(other)
            q.popleft()
            out = s.union(t)
            """)
        self.assertEqual(du.at("m.py", 1).mutates, {"items"})
        self.assertEqual(du.at("m.py", 2).mutates, {"cfg"})
        self.assertEqual(du.at("m.py", 3).mutates, {"q"})
        self.assertEqual(du.at("m.py", 4).mutates, frozenset())

    def test_comprehension_and_lambda_names_are_not_uses(self):
        du = du_for("""
            out = [f(v) for v in xs if v > lim]
            g = lambda k: k + base
            """)
        c = du.at("m.py", 1)
        self.assertEqual(c.uses, {"f", "xs", "lim"})
        self.assertEqual(c.test_uses, {"lim"})
        self.assertEqual(c.branch_kind, "comp")
        lam = du.at("m.py", 2)
        self.assertEqual(lam.uses, {"base"})

    def test_several_statements_on_one_line(self):
        i = du_for("a = 1; b = a + c\n").at("m.py", 1)
        self.assertEqual(i.defs, {"a", "b"})
        self.assertEqual(i.uses, {"a", "c"})
        self.assertEqual(i.text, "a = 1; b = a + c")
        self.assertIsInstance(i.node, ast.Module)
        self.assertEqual(len(header_nodes(i.node)), 2)


class TestCompoundHeaders(unittest.TestCase):
    SRC = """
        def f(x, y=DEFAULT):
            if x > 10:  # comment
                label = big(x)
            elif x < 0:
                label = neg
            else:
                label = "small"
            while n < limit:
                n += step
            for i, v in enumerate(items):
                total += v
            with open(path) as fh, lock:
                data = fh.read()
            try:
                risky()
            except (ValueError, KeyError) as err:
                log(err)
            assert ok, msg
            match cmd:
                case [name, *rest] if name in known:
                    pass
            return label if flag else None
        """

    @classmethod
    def setUpClass(cls):
        cls.du = du_for(cls.SRC)

    def at(self, line):
        return self.du.at("m.py", line)

    def test_def_line(self):
        i = self.at(1)
        self.assertEqual(i.defs, {"f"})
        self.assertEqual(i.uses, {"DEFAULT"})  # defaults run at def time; the body does not
        self.assertEqual(i.text, "def f(x, y=DEFAULT):")

    def test_if_header_only(self):
        i = self.at(2)
        self.assertEqual(i.uses, {"x"})  # not `big` / `label` from the body
        self.assertEqual(i.test_uses, {"x"})
        self.assertEqual((i.branch, i.branch_kind), (True, "if"))
        self.assertEqual(i.text, "if x > 10:")
        self.assertEqual(i.defs, frozenset())

    def test_elif(self):
        i = self.at(4)
        self.assertEqual(i.branch_kind, "elif")
        self.assertEqual(i.test_uses, {"x"})
        self.assertEqual(i.text, "elif x < 0:")

    def test_body_lines(self):
        self.assertEqual(self.at(3).defs, {"label"})
        self.assertEqual(self.at(3).uses, {"big", "x"})
        self.assertEqual(self.at(5).uses, {"neg"})

    def test_while_and_for(self):
        w = self.at(8)
        self.assertEqual((w.branch_kind, w.test_uses), ("while", {"n", "limit"}))
        f = self.at(10)
        self.assertEqual(f.branch_kind, "for")
        self.assertEqual(f.defs, {"i", "v"})
        self.assertEqual(f.test_uses, {"enumerate", "items"})
        self.assertEqual(f.uses, {"enumerate", "items"})
        self.assertEqual(f.text, "for i, v in enumerate(items):")

    def test_with(self):
        i = self.at(12)
        self.assertEqual(i.defs, {"fh"})
        self.assertEqual(i.uses, {"open", "path", "lock"})
        self.assertFalse(i.branch)
        self.assertEqual(i.text, "with open(path) as fh, lock:")

    def test_try_and_handler(self):
        self.assertEqual(self.at(14).text, "try:")
        self.assertEqual(self.at(14).uses, frozenset())
        h = self.at(16)
        self.assertEqual(h.defs, {"err"})
        self.assertEqual(h.uses, {"ValueError", "KeyError"})
        self.assertEqual(h.text, "except (ValueError, KeyError) as err:")

    def test_assert(self):
        i = self.at(18)
        self.assertEqual((i.branch_kind, i.test_uses), ("assert", {"ok"}))
        self.assertEqual(i.uses, {"ok", "msg"})

    def test_match_and_case(self):
        m = self.at(19)
        self.assertEqual((m.branch_kind, m.test_uses), ("match", {"cmd"}))
        c = self.at(20)
        self.assertEqual(c.defs, {"name", "rest"})
        # a case tests the enclosing match's subject too (round 2: CONTROL at a case -> subject)
        self.assertEqual(c.test_uses, {"name", "known", "cmd"})

    def test_return_ternary(self):
        i = self.at(22)
        self.assertTrue(i.returns)
        self.assertEqual((i.branch, i.branch_kind), (True, "ternary"))
        self.assertEqual(i.test_uses, {"flag"})
        self.assertEqual(i.uses, {"label", "flag"})

    def test_blank_and_comment_lines_inside_blocks(self):
        du = du_for("""
            def g():
                a = 1

                # note
                return a
            """)
        self.assertEqual(du.at("m.py", 3), StmtInfo(file="m.py", line=3))
        self.assertEqual(du.at("m.py", 4).uses, frozenset())

    def test_multiline_statement_continuation(self):
        du = du_for("""
            total = compute(
                alpha,
                beta=gamma,
            )
            """)
        for ln in (1, 2, 3):
            i = du.at("m.py", ln)
            self.assertEqual(i.defs, {"total"}, ln)
            self.assertEqual(i.uses, {"compute", "alpha", "gamma"}, ln)
        self.assertEqual(du.at("m.py", 1).text, "total = compute( alpha, beta=gamma, )")

    def test_yield_returns(self):
        du = du_for("""
            def gen():
                yield x
                y = yield
            """)
        self.assertTrue(du.at("m.py", 2).returns)
        self.assertTrue(du.at("m.py", 3).returns)

    def test_decorators(self):
        du = du_for("""
            @cache(size)
            @trace
            def f(a):
                return a
            class C(Base, metaclass=Meta):
                pass
            """)
        self.assertEqual(du.at("m.py", 1).uses, {"cache", "size"})
        self.assertEqual(du.at("m.py", 2).uses, {"trace"})
        self.assertEqual(du.at("m.py", 2).text, "@trace")
        c = du.at("m.py", 5)
        self.assertEqual(c.defs, {"C"})
        self.assertEqual(c.uses, {"Base", "Meta"})


class TestCalls(unittest.TestCase):
    def test_callsites_in_source_order(self):
        i = du_for("r = outer(inner(a, b), k=c + d, *rest, **kw)\n").at("m.py", 1)
        self.assertEqual([c.callee for c in i.calls], ["outer", "inner"])
        outer, inner = i.calls
        self.assertTrue(outer.starred)
        self.assertEqual(outer.args[0], frozenset({"inner", "a", "b"}))
        self.assertEqual(outer.kwargs[0], ("k", frozenset({"c", "d"})))
        self.assertEqual(outer.kwargs[1], (None, frozenset({"kw"})))
        self.assertEqual(inner.args, (frozenset({"a"}), frozenset({"b"})))
        self.assertFalse(inner.starred)
        self.assertEqual((inner.line, inner.col), (1, 10))

    def test_dotted_callee(self):
        i = du_for("v = self.helper.run(x)\nw = f()(y)\n")
        self.assertEqual(i.at("m.py", 1).calls[0].callee, "self.helper.run")
        self.assertEqual([c.callee for c in i.at("m.py", 2).calls], ["", "f"])

    def test_arg_names_for_param(self):
        cs = du_for("r = f(a + 1, b, scale=s)\n").at("m.py", 1).calls[0]
        params = ["x", "y", "scale", "extra"]
        self.assertEqual(DefUse.arg_names_for_param(cs, params, "x"), {"a"})
        self.assertEqual(DefUse.arg_names_for_param(cs, params, "y"), {"b"})
        self.assertEqual(DefUse.arg_names_for_param(cs, params, "scale"), {"s"})
        self.assertEqual(DefUse.arg_names_for_param(cs, params, "extra"), frozenset())
        self.assertEqual(DefUse.arg_names_for_param(cs, params, "nope"), frozenset())
        self.assertEqual(DefUse.arg_names_for_param(None, params, "x"), frozenset())

    def test_arg_names_after_starred_are_unknown(self):
        cs = du_for("r = f(a, *more, b)\n").at("m.py", 1).calls[0]
        self.assertEqual(DefUse.arg_names_for_param(cs, ["x", "y", "z"], "x"), {"a"})
        self.assertEqual(DefUse.arg_names_for_param(cs, ["x", "y", "z"], "z"), frozenset())


class TestParams(unittest.TestCase):
    SRC = """
        def f(a, /, b, c=1, *args, d, e=2, **kw):
            pass

        @deco
        @deco2(3)
        def g(x):
            pass

        class K:
            def method(self, v):
                pass

        h = lambda p, q=0: p + q
        """

    def test_signature_order(self):
        du = du_for(self.SRC)
        self.assertEqual(du.params("m.py", 1, "f"), ["a", "b", "c", "args", "d", "e", "kw"])

    def test_decorated_first_line_is_the_decorator(self):
        du = du_for(self.SRC)
        self.assertEqual(du.params("m.py", 4, "g"), ["x"])  # co_firstlineno of a decorated def
        self.assertEqual(du.params("m.py", 6, "g"), ["x"])

    def test_method_and_lambda(self):
        du = du_for(self.SRC)
        self.assertEqual(du.params("m.py", 10, "K.method"), ["self", "v"])
        self.assertEqual(du.params("m.py", 13, "<lambda>"), ["p", "q"])

    def test_unknown(self):
        du = du_for(self.SRC)
        self.assertEqual(du.params("m.py", 1, "other"), [])
        self.assertEqual(du.params("missing.py", 1, "f"), [])


class TestRobustness(unittest.TestCase):
    def test_unknown_file_and_syntax_error(self):
        du = DefUse(lambda f: {"bad.py": "def (:\n"}.get(f))
        self.assertEqual(du.at("missing.py", 3), StmtInfo(file="missing.py", line=3))
        self.assertEqual(du.at("bad.py", 1), StmtInfo(file="bad.py", line=1))
        self.assertEqual(du.at("bad.py", 1).uses, frozenset())

    def test_provider_errors_mean_unknown(self):
        def boom(_f):
            raise OSError("nope")

        self.assertEqual(DefUse(boom).at("x.py", 1).defs, frozenset())

    def test_cached_and_parsed_once(self):
        calls = []

        def src(f):
            calls.append(f)
            return "a = b\nc = a\n"

        du = DefUse(src)
        first = du.at("m.py", 1)
        self.assertIs(du.at("m.py", 1), first)
        du.at("m.py", 2)
        du.params("m.py", 1, "x")
        self.assertEqual(calls, ["m.py"])

    def test_line_out_of_range(self):
        du = du_for("a = 1\n")
        self.assertEqual(du.at("m.py", 99).uses, frozenset())
        self.assertEqual(du.at("m.py", 0).text, "")

    def test_text_is_collapsed_and_capped(self):
        long = "x = [" + ", ".join(f"'item{i}'" for i in range(60)) + "]\n"
        t = du_for(long).at("m.py", 1).text
        self.assertLessEqual(len(t), 200)
        self.assertTrue(t.endswith("…"))

    def test_non_ascii_columns(self):
        i = du_for("if naïve == 'é':  # ça\n    pass\n").at("m.py", 1)
        self.assertEqual(i.text, "if naïve == 'é':")
        self.assertEqual(i.uses, {"naïve"})


if __name__ == "__main__":
    unittest.main()
