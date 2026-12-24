"""cobcov's tests.

The unit tests need nothing but Python. The end-to-end tests build COBOL
with cobol2rust and rustc (skipped when either is missing); the cutlass
ones also need cutlass. Set COBCOV_COBOL2RUST and COBCOV_CUTLASS, or put
the checkouts beside this one (../cobol2rust, ../cutlass).

  python -m unittest discover -s tests -v
"""
import glob
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
import cobcov  # noqa: E402

EXAMPLES = os.path.join(ROOT, "examples")
FIXTURES = os.path.join(HERE, "fixtures")


def _have_tools():
    try:
        argv = cobcov.find_cobol2rust()
    except cobcov.CovError:
        return None
    if not shutil.which(os.environ.get("COBOL2RUST_RUSTC", "rustc")):
        return None
    return argv


C2R = _have_tools()
try:
    CUTLASS = cobcov.find_cutlass()
except cobcov.CovError:
    CUTLASS = None
need_tools = unittest.skipUnless(C2R, "needs cobol2rust and rustc")
need_cutlass = unittest.skipUnless(C2R and CUTLASS, "needs cutlass too")


def read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def run_cli(*args, cwd=None, env=None):
    e = dict(os.environ)
    e.update(env or {})
    return subprocess.run([sys.executable, os.path.join(ROOT, "cobcov.py")] +
                          list(args), cwd=cwd, env=e, capture_output=True,
                          text=True, stdin=subprocess.DEVNULL)


# ---------------------------------------------------------------------------
# No tools needed
# ---------------------------------------------------------------------------

class CountTrace(unittest.TestCase):
    TRACE = b"\n".join([
        b'{"t":"hdr","v":1,"prog":"X"}',
        b'{"t":"init","w":[[0,"0"]]}',
        b'{"t":"s","pc":0,"d":0,"w":[]}',
        b'{"t":"s","pc":3,"d":1,"w":[[0,"1"]]}',    # branch at 3
        b'{"t":"s","pc":4,"d":1,"w":[]}',
        b'{"t":"s","pc":3,"d":1,"w":[]}',
        b'{"t":"s","pc":5,"d":1,"w":[]}',
        b'{"t":"s","pc":0,"d":0,"w":[]}',
        b'{"t":"s","pc":3,"d":1,"w":[]}',
        b'{"t":"end","rc":4}', b""])

    def test_hits_edges_entries(self):
        paras = [{"starts": [3], "range": [3, 5]}]
        hits, edges, status, rc, entries = cobcov.count_trace(
            io.BytesIO(self.TRACE), {3}, paras)
        self.assertEqual(hits, {0: 2, 3: 3, 4: 1, 5: 1})
        self.assertEqual(edges, {3: {4: 1, 5: 1, cobcov.END: 1}})
        self.assertEqual((status, rc), ("ok", 4))
        # 0 -> 3 twice; 4 -> 3 is inside the paragraph
        self.assertEqual(entries, [2])

    def test_panic_counts_the_statement(self):
        t = b'{"t":"s","pc":0,"d":0,"w":[]}\n{"t":"panic","pc":7}\n'
        hits, _e, status, _rc, _en = cobcov.count_trace(io.BytesIO(t), set())
        self.assertEqual(hits, {0: 1, 7: 1})
        self.assertEqual(status, "panic")


class ModelFromRust(unittest.TestCase):
    RS = """
fn main() {
    'prog: loop {
        match pc {
            0 => {
                // IF
                if (ctx.a > (1i64)) { pc = 1; } else { pc = 2; }
            }
            1 => {
                // DISPLAY
                println!("{}", "x");
                pc = 2;
            }
            2 => {
                // IF
                if (ctx.b == (0i64)) { pc = 3; } else { pc = 4; }
            }
            3 => {
                // DISPLAY
                println!("{}", "zero");
                pc = 6;
            }
            4 => {
                // IF
                if ((1i64) != 0) { pc = 5; } else { pc = 6; }
            }
            5 => {
                // DISPLAY
                println!("{}", "other");
                pc = 6;
            }
            6 => {
                // <end of MAIN>
                if ret_stack.last().map_or(false, |&(_, e)| e == 6) { pc = ret_stack.pop().unwrap().0; } else { pc = usize::MAX; }
            }
            _ => break 'prog,
        }
    }
}
"""

    def sym(self, path):
        b = lambda c, l: {"comment": c, "para": "MAIN", "file": 0, "line": l}
        return {"program": "T", "files": [path],
                "blocks": {"0": b("IF", 4), "1": b("DISPLAY", 5),
                           "2": b("IF", 6), "3": b("DISPLAY", 8),
                           "4": b("IF", 6), "5": b("DISPLAY", 10),
                           "6": {"comment": "<end of MAIN>", "para": "MAIN",
                                 "file": None, "line": None}},
                "paragraphs": [{"name": "MAIN", "start": 0, "end": 6,
                                "section": False}]}

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.src = os.path.join(self.tmp, "t.cbl")
        with open(self.src, "w") as f:
            f.write("\n".join([
                "       PROCEDURE DIVISION.",     # 1
                "       MAIN.",                   # 2
                "      * a comment",              # 3
                "           IF A > 1",            # 4
                "               DISPLAY 'x'",     # 5
                "           EVALUATE B",          # 6
                "             WHEN 0",            # 7
                "               DISPLAY 'zero'",  # 8
                "             WHEN OTHER",        # 9
                "               DISPLAY 'other'",  # 10
                "           END-EVALUATE."]) + "\n")

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def test_model(self):
        m = cobcov.build_model(self.sym(self.src), self.RS)
        self.assertEqual([s[:3] for s in m["stmts"]],
                         [[0, 0, 4], [1, 0, 5], [2, 0, 6], [3, 0, 8], [5, 0, 10]])
        kinds = [(g["kind"], g["line"], [o["label"] for o in g["outcomes"]])
                 for g in m["branches"]]
        self.assertEqual(kinds, [("if", 4, ["then", "else"]),
                                 ("evaluate", 6, ["WHEN 1", "WHEN OTHER"])])
        self.assertEqual(m["paragraphs"][0]["line"], 2)

    def test_record_and_lcov(self):
        m = cobcov.build_model(self.sym(self.src), self.RS)
        hits = {0: 2, 1: 1, 2: 2, 3: 0, 4: 2, 5: 2}
        edges = {0: {1: 1, 2: 1}, 2: {4: 2}}
        rec = cobcov.record_from_counts(m, hits, edges, [2])
        fd = rec[self.src]
        self.assertEqual(fd["lines"], {"4": [2], "5": [1], "6": [2], "8": [0], "10": [2]})
        self.assertEqual(fd["branches"]["6"][0]["hits"], [0, 2])
        data = {"runs": [], "files": rec}
        lcov = cobcov.report_lcov(data)
        self.assertIn("BRDA:6,0,0,0\nBRDA:6,0,1,2", lcov)
        # FN names the first statement (line 4): the header (line 2) has no DA
        self.assertIn("FN:4,MAIN\nFNDA:2,MAIN", lcov)
        self.assertIn("DA:8,0", lcov)
        self.assertIn("LF:5\nLH:4", lcov)

    def test_cutlass_mapping(self):
        merged = os.path.join(self.tmp, ".cutlass-t-123.cbl")
        lines = read(self.src).splitlines()
        # a driver in front of the program's first paragraph
        out = lines[:1] + ["       CUT-DRIVER.", "           PERFORM MAIN."] + lines[1:]
        with open(merged, "w") as f:
            f.write("\n".join(out) + "\n")
        sym = self.sym(merged)
        for b in sym["blocks"].values():
            if b["line"]:
                b["line"] += 2
        m = cobcov.build_model(sym, self.RS, {merged: self.src})
        self.assertEqual(m["files"], [self.src])
        self.assertEqual([s[2] for s in m["stmts"]], [4, 5, 6, 8, 10])
        self.assertEqual(m["paragraphs"][0]["line"], 2)


class Merge(unittest.TestCase):
    def test_runs_add_up(self):
        a = {"runs": [{"status": "ok"}], "files": {"/p.cbl": {
            "lines": {"3": [1, 0]}, "branches": {"3": [
                {"kind": "if", "labels": ["then", "else"], "hits": [1, 0]}]},
            "paragraphs": {"MAIN": {"line": 2, "hits": 1}}}}}
        b = json.loads(json.dumps(a))
        b["files"]["/p.cbl"]["lines"]["3"] = [0, 4]
        b["files"]["/p.cbl"]["branches"]["3"][0]["hits"] = [0, 3]
        t = cobcov.merge(cobcov.merge({}, a), b)
        fd = t["files"]["/p.cbl"]
        self.assertEqual(fd["lines"]["3"], [1, 4])
        self.assertEqual(fd["branches"]["3"][0]["hits"], [1, 3])
        self.assertEqual(fd["paragraphs"]["MAIN"]["hits"], 2)
        s = cobcov.total_stats(t)
        self.assertEqual((s["statements_hit"], s["branches_hit"]), (2, 2))


# ---------------------------------------------------------------------------
# End to end: cobol2rust --trace, rustc, the program, reports
# ---------------------------------------------------------------------------

@need_tools
class EndToEnd(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.env = {"COBCOV_DIR": os.path.join(self.tmp, "data")}

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def run_ok(self, *args, **kw):
        r = run_cli(*args, env=self.env, **kw)
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        return r

    def test_invoice(self):
        r = self.run_ok("run", os.path.join(EXAMPLES, "invoice.cbl"))
        self.assertIn("total    0000259.24", r.stdout)
        data = cobcov.load_data([self.env["COBCOV_DIR"]])
        fd = data["files"][os.path.join(EXAMPLES, "invoice.cbl")]
        # the VARYING loop ran its body three times and left once
        g = fd["branches"]["44"][0]
        self.assertEqual(dict(zip(g["labels"], g["hits"])),
                         {"loop body": 3, "loop exit": 1})
        g = fd["branches"]["49"][0]
        self.assertEqual(g["kind"], "evaluate")
        self.assertEqual(g["labels"], ["WHEN 1", "WHEN 2", "WHEN 3", "WHEN OTHER"])
        self.assertEqual(g["hits"], [1, 0, 0, 0])
        self.assertEqual(fd["paragraphs"]["REFUND-ORDER"]["hits"], 0)
        self.assertEqual(fd["paragraphs"]["ADD-LINES"]["hits"], 1)
        self.assertEqual(fd["lines"]["45"], [3])
        # a second run adds up
        self.run_ok("run", "-q", os.path.join(EXAMPLES, "invoice.cbl"))
        data = cobcov.load_data([self.env["COBCOV_DIR"]])
        fd = data["files"][os.path.join(EXAMPLES, "invoice.cbl")]
        self.assertEqual(fd["lines"]["45"], [6])
        self.assertEqual(len(data["runs"]), 2)

    def test_reports(self):
        self.run_ok("run", "-q", os.path.join(EXAMPLES, "invoice.cbl"))
        out = os.path.join(self.tmp, "out")
        r = self.run_ok("report", "-f", "text",
                        "-f", "lcov", "-o", os.path.join(out, "lcov.info"),
                    "-f", "cobertura", "-o", os.path.join(out, "cobertura.xml"),
                    "-f", "json", "-o", os.path.join(out, "cov.json"),
                    "-f", "html", "-o", os.path.join(out, "index.html"),
                    "-f", "markdown", "-o", os.path.join(out, "cov.md"),
                    "-f", "badge", "-o", os.path.join(out, "badge.json"))
        self.assertIn("TOTAL", r.stdout)            # -f text went to stdout
        lcov = read(os.path.join(out, "lcov.info"))
        self.assertTrue(lcov.startswith("TN:\nSF:"))
        self.assertTrue(lcov.rstrip().endswith("end_of_record"))
        root = ET.parse(os.path.join(out, "cobertura.xml")).getroot()
        self.assertEqual(root.tag, "coverage")
        self.assertEqual(len(root.findall(".//class")), 1)
        j = json.loads(read(os.path.join(out, "cov.json")))
        self.assertEqual(j["summary"]["paragraphs"], 6)
        self.assertIn("<pre class=\"src\">", read(os.path.join(out, "index.html")))
        self.assertIn("| **Total** |", read(os.path.join(out, "cov.md")))
        b = json.loads(read(os.path.join(out, "badge.json")))
        self.assertEqual(b["schemaVersion"], 1)
        if shutil.which("genhtml"):
            r = subprocess.run(["genhtml", "--branch-coverage", "-q", "-o",
                                os.path.join(out, "genhtml"),
                                os.path.join(out, "lcov.info")],
                               capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
        # thresholds
        r = run_cli("report", "--fail-under", "99", env=self.env)
        self.assertEqual(r.returncode, 2)
        self.assertIn("below 99%", r.stderr)
        self.run_ok("report", "--fail-under", "50", "--fail-under-branches", "25")
        r = self.run_ok("annotate", os.path.join(EXAMPLES, "invoice.cbl"))
        self.assertIn("#####:   67:", r.stdout)
        self.assertIn("branch WHEN 2: never taken", r.stdout)

    def test_runtime_error_still_counts(self):
        src = os.path.join(FIXTURES, "divzero.cbl")
        r = run_cli("run", src, env=self.env)
        self.assertNotEqual(r.returncode, 0)
        data = cobcov.load_data([self.env["COBCOV_DIR"]])
        self.assertEqual(data["runs"][0]["status"], "panic")
        fd = data["files"][src]
        self.assertTrue(any(fd["lines"]["13"]), fd["lines"])
        self.assertFalse(any(fd["lines"]["14"]))

    def test_every_cobol2rust_example(self):
        """Branch outcomes add up to how often each decision ran, on every
        example cobol2rust ships (skipped without a checkout)."""
        ex = os.path.join(os.path.dirname(C2R[-1]), "examples")
        progs = sorted(glob.glob(os.path.join(ex, "*.cbl")))
        if not progs:
            self.skipTest("no cobol2rust examples")
        ddir = self.env["COBCOV_DIR"]
        for src in progs:
            with self.subTest(src=os.path.basename(src)):
                exe, m = cobcov.cached_build(src, ddir)
                bp = {pc for g in m["branches"] for pc in g["pcs"]}
                trace = os.path.join(self.tmp, "t")
                env = dict(os.environ, COBREWIND_TRACE=trace,
                           COBREWIND_MAX_STEPS="100000000")
                subprocess.run([exe], env=env, cwd=self.tmp, capture_output=True,
                               stdin=subprocess.DEVNULL, timeout=120)
                with open(trace, "rb") as f:
                    hits, edges, status, _rc, _en = cobcov.count_trace(f, bp)
                for g in m["branches"]:
                    ran = hits.get(g["pcs"][0], 0) if g["kind"] == "evaluate" \
                        else sum(hits.get(pc, 0) for pc in g["pcs"])
                    taken = sum(edges.get(a, {}).get(b, 0)
                                for o in g["outcomes"] for a, b in o["edges"])
                    if status == "ok":
                        self.assertEqual(ran, taken, (g["line"], g["kind"]))


@need_cutlass
class Cutlass(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.env = {"COBCOV_DIR": os.path.join(self.tmp, "data")}

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def test_suite_coverage_lands_on_the_program(self):
        r = run_cli("cutlass", os.path.join(EXAMPLES, "invoice.cut"),
                    "--junit", os.path.join(self.tmp, "junit.xml"), env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("3 passed", r.stdout)
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "junit.xml")))
        data = cobcov.load_data([self.env["COBCOV_DIR"]])
        src = os.path.join(EXAMPLES, "invoice.cbl")
        self.assertEqual(list(data["files"]), [src])
        fd = data["files"][src]
        # MAIN never runs under the test driver; the tests PERFORM paragraphs
        self.assertEqual(fd["paragraphs"]["MAIN"]["hits"], 0)
        self.assertEqual(fd["paragraphs"]["PRICE-ORDER"]["hits"], 2)
        self.assertEqual(fd["paragraphs"]["ADD-LINES"]["hits"], 3)
        g = fd["branches"]["49"][0]
        self.assertEqual(g["hits"], [1, 0, 1, 0])
        g = fd["branches"]["61"][0]
        self.assertEqual(dict(zip(g["labels"], g["hits"])), {"then": 1, "else": 1})
        # nothing from the test driver is counted
        lines = [int(x) for x in fd["lines"]]
        self.assertLessEqual(max(lines), 67)

    def test_failing_suite_keeps_its_exit_status(self):
        cut = os.path.join(self.tmp, "fail.cut")
        shutil.copy(os.path.join(EXAMPLES, "invoice.cbl"), self.tmp)
        with open(cut, "w") as f:
            f.write('       PROGRAM "invoice.cbl"\n'
                    '       TESTCASE "wrong"\n'
                    '           PERFORM ADD-SHIPPING\n'
                    '           EXPECT WS-SHIPPING TO BE 1\n')
        r = run_cli("cutlass", cut, env=self.env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        data = cobcov.load_data([self.env["COBCOV_DIR"]])
        self.assertIn(os.path.join(self.tmp, "invoice.cbl"), data["files"])


if __name__ == "__main__":
    unittest.main()
