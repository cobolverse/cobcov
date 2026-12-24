#!/usr/bin/env python3
"""Build the GitHub Pages site: python3 site/build.py [--out _site]

Runs cobcov on examples/invoice.cbl once per test (the example suite, plus site/more.cut,
plus the program itself), so the page can add up any set of them. Needs what cobcov needs:
cobol2rust, cutlass and rustc.
"""
import argparse
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parent
PAGE = ["index.html", "kit.css", "theme.css", "kit.js", "app.js", "fonts"]
FORMATS = ["text", "markdown", "lcov", "cobertura"]


def cobcov(data, cwd, *args):
    env = {**os.environ, "COBCOV_DIR": str(data)}
    run = subprocess.run([sys.executable, str(ROOT / "cobcov.py"), *args], cwd=cwd, env=env, capture_output=True, text=True)
    if run.returncode:
        sys.exit(f"cobcov {' '.join(args)} failed:\n{run.stdout}{run.stderr}")
    return run.stdout


def report(data, cwd):
    files = json.loads(cobcov(data, cwd, "report", "-f", "json"))["files"]
    assert len(files) == 1, files
    return files[0]


def totals(reports):
    """Line -> times run, added up the way the page does it."""
    return {line: sum(max(r["lines"][line]) for r in reports) for line in reports[0]["lines"]}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="_site")
    out = pathlib.Path(ap.parse_args().out).resolve()
    shutil.rmtree(out, ignore_errors=True)
    (out / "data").mkdir(parents=True)
    for name in PAGE:
        (shutil.copytree if (HERE / name).is_dir() else shutil.copy)(HERE / name, out / name)

    head, *example = re.split(r"(?m)^(?= +TESTCASE )", (ROOT / "examples/invoice.cut").read_text())
    more = re.split(r"(?m)^(?= +TESTCASE )", (HERE / "more.cut").read_text())[1:]
    tests, reports = [], {}
    with tempfile.TemporaryDirectory() as tmp:
        work = pathlib.Path(tmp)
        shutil.copy(ROOT / "examples/invoice.cbl", work)
        for i, case in enumerate(example + more):
            (work / f"t{i}.cut").write_text(head + case)
            cobcov(work / f"data{i}", work, "cutlass", f"t{i}.cut")
            r = report(work / f"data{i}", work)
            tests.append({"name": re.search(r'TESTCASE "([^"]+)"', case)[1], "example": i < len(example),
                          "lines": r["lines"], "branches": r["branches"]})
        cobcov(work / "main", work, "run", "invoice.cbl")
        r = report(work / "main", work)
        tests.append({"name": "run the whole program", "example": False, "lines": r["lines"], "branches": r["branches"]})

        # The example suite in one go, for the reports; its counts must be the sum of its tests'.
        shutil.copy(ROOT / "examples/invoice.cut", work)
        cobcov(work / "all", work, "cutlass", "invoice.cut")
        whole = report(work / "all", work)
        assert totals([whole]) == totals([t for t in tests if t["example"]]), "one run per test doesn't add up to the suite"
        for f in FORMATS:
            reports[f] = cobcov(work / "all", work, "report", "-f", f).replace(str(work) + "/", "")
        (out / "report").mkdir()
        cobcov(work / "all", work, "report", "-f", "html", "-o", str(out / "report/index.html"))

    commit = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True).stdout.strip()
    source = (ROOT / "examples/invoice.cbl").read_text()
    (out / "data/site.json").write_text(json.dumps({"commit": commit, "source": source, "tests": tests, "reports": reports}))
    print(f"built {out}: {len(tests)} tests")


if __name__ == "__main__":
    main()
