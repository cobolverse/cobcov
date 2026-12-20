#!/usr/bin/env python3
"""cobcov: code coverage for COBOL.

cobol2rust --trace builds a COBOL program that logs every statement it
runs. cobcov builds programs that way, runs them, counts what ran and
reports paragraph, statement, line and branch coverage: as text, source
annotated with counts, lcov (for CI badges, Codecov, Coveralls and the
editor), Cobertura XML (GitLab), JSON, Markdown and a one-page HTML report.

  cobcov run prog.cbl [--stdin FILE] [-- ARGS]   # build, run once, record coverage
  cobcov cutlass tests/                          # a cutlass unit-test run, with coverage
  cobcov report                                  # summary of everything recorded so far
  cobcov report --format lcov -o lcov.info       # and lcov, cobertura, json, html, markdown, badge
  cobcov annotate prog.cbl                       # the source with a count on every line
  cobcov reset                                   # forget what was recorded

Runs add up: every `run` and every test program writes one file into the
data directory (.cobcov, or $COBCOV_DIR), and reports merge them by source
file and line.

Python 3.9+, standard library only.
"""
import argparse
import difflib
import hashlib
import html
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from xml.sax.saxutils import quoteattr

__version__ = "0.1.0"

DATA_FORMAT = "cobcov"
MODEL_FORMAT = "cobcov-model"
END = -1                      # a branch target that ends the program


class CovError(Exception):
    pass


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------

def _script_argv(path):
    if path.endswith(".py"):
        return [sys.executable, path]
    if " " in path and not os.path.exists(path):
        return shlex.split(path)
    return [path]


def find_cobol2rust(explicit=None):
    """The cobol2rust command, as an argv list."""
    for c in (explicit, os.environ.get("COBCOV_COBOL2RUST"),
              os.environ.get("COBOL2RUST"),
              os.environ.get("COBREWIND_COBOL2RUST")):
        if c:
            return _script_argv(c)
    for name in ("cobol2rust.py", "cobol2rust"):
        p = shutil.which(name)
        if p:
            return _script_argv(p)
    here = os.path.dirname(os.path.abspath(__file__))
    for p in (os.path.join(here, "..", "cobol2rust", "cobol2rust.py"),
              os.path.join(here, "cobol2rust", "cobol2rust.py")):
        if os.path.isfile(p):
            return _script_argv(os.path.normpath(p))
    raise CovError(
        "cobol2rust not found: pass --cobol2rust PATH, set COBCOV_COBOL2RUST, "
        "or put cobol2rust.py on PATH (https://github.com/cobolverse/cobol2rust)")


def find_cutlass(explicit=None):
    for c in (explicit, os.environ.get("COBCOV_CUTLASS"),
              os.environ.get("CUTLASS")):
        if c:
            return _script_argv(c)
    for name in ("cutlass.py", "cutlass"):
        p = shutil.which(name)
        if p:
            return _script_argv(p)
    here = os.path.dirname(os.path.abspath(__file__))
    p = os.path.join(here, "..", "cutlass", "cutlass.py")
    if os.path.isfile(p):
        return _script_argv(os.path.normpath(p))
    raise CovError(
        "cutlass not found: pass --cutlass PATH, set COBCOV_CUTLASS, or put "
        "cutlass.py on PATH (https://github.com/cobolverse/cutlass)")


def _sha(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def _read_lines(path):
    with open(path, encoding="utf-8", errors="replace") as f:
        return f.read().splitlines()


# ---------------------------------------------------------------------------
# The coverage model of one build: which blocks are statements, which are
# branches and where each lives in the source
# ---------------------------------------------------------------------------

BLOCK_RE = re.compile(
    r"\n            (\d+) => \{\n                // ([^\n]*)\n(.*?)\n            \}(?=\n)",
    re.S)
TARGET_RE = re.compile(r"\bpc = (\d+|usize::MAX)\s*;")
CONST_TRUE_RE = re.compile(r"^\s*if \(*\s*(?:\(1i64\) != 0|true)\s*\)* \{", re.S)
CUTLASS_RE = re.compile(r"^\.cutlass-(.+)-\d+\.(cbl|cob|CBL|COB|cobol)$")


def parse_blocks(rs):
    """{block id: (comment, body)} from the match arms cobol2rust generates."""
    try:
        start = rs.index("        match pc {")
        stop = rs.index("_ => break 'prog", start)
    except ValueError:
        raise CovError("the generated Rust has no statement dispatch loop; "
                       "is this cobol2rust's classic backend?")
    return {int(m.group(1)): (m.group(2), m.group(3))
            for m in BLOCK_RE.finditer(rs[start:stop])}


def _targets(body):
    out = []
    for t in TARGET_RE.findall(body):
        v = END if t == "usize::MAX" else int(t)
        if v not in out:
            out.append(v)
    return out


def _loop_labels(body, targets):
    """Which of a loop test's two targets runs the body."""
    body_first = bool(re.search(r"if !\(|times\.push|if t > 1", body))
    a, b = targets
    return {a: "loop body", b: "loop exit"} if body_first else \
        {a: "loop exit", b: "loop body"}


def _block_kind(comment, body, targets):
    """(kind, {target: label}) for a block with several targets."""
    c = comment.upper()
    if c == "IF":
        return "if", {targets[0]: "then", targets[1]: "else"}
    if c.startswith("PERFORM") and len(targets) == 2:
        return "loop", _loop_labels(body, targets)
    if c == "READ" and len(targets) == 2:
        return "read", {targets[0]: "record read", targets[1]: "AT END"}
    if c in ("STRING", "UNSTRING") and len(targets) == 2:
        return "overflow", {targets[0]: "ON OVERFLOW",
                            targets[1]: "NOT ON OVERFLOW"}
    if c.startswith("SEARCH") and len(targets) == 2:
        return "search", {targets[0]: "found", targets[1]: "AT END"}
    return "branch", {t: f"branch {i + 1}" for i, t in enumerate(targets)}


def _paragraph_line(lines, name, section):
    """1-based line of a paragraph or section header, or None."""
    want = re.escape(name) + (r"\s+SECTION" if section else "")
    pat = re.compile(r"^(?:\d{6})?\s*" + want + r"(?:\s+\d+)?\s*\.",
                     re.I)
    in_proc = False
    for i, ln in enumerate(lines):
        if len(ln) > 6 and ln[6:7] in ("*", "/"):
            continue
        if not in_proc:
            if re.search(r"\bPROCEDURE\s+DIVISION\b", ln, re.I):
                in_proc = True
            continue
        if pat.match(ln):
            return i + 1
    return None


def _line_map(merged, original):
    """{merged line: original line} for lines that are unchanged."""
    sm = difflib.SequenceMatcher(None, [l.rstrip() for l in merged],
                                 [l.rstrip() for l in original],
                                 autojunk=False)
    out = {}
    for a, b, n in sm.get_matching_blocks():
        for k in range(n):
            out[a + k + 1] = b + k + 1
    return out


def build_model(sym, rs, map_to=None):
    """The coverage model of one build, from cobol2rust's symbol map
    (<out>.rewind.json) and the generated Rust. map_to: {source path:
    original path} for generated sources (cutlass's merged program),
    whose statements are moved back to the original's lines; statements
    with no counterpart there are not counted."""
    blocks = parse_blocks(rs)
    raw_files = [os.path.abspath(p) for p in sym.get("files") or []]
    texts = {}

    def text(fi):
        if fi not in texts:
            try:
                texts[fi] = _read_lines(raw_files[fi])
            except (OSError, IndexError):
                texts[fi] = []
        return texts[fi]

    # where each block lives, after moving generated sources back
    files, file_ix, linemaps = [], {}, {}

    def place(fi, line):
        if fi is None or line is None or fi >= len(raw_files):
            return None
        path = raw_files[fi]
        orig = (map_to or {}).get(path)
        if orig:
            if fi not in linemaps:
                linemaps[fi] = _line_map(text(fi), _read_lines(orig))
            line = linemaps[fi].get(line)
            if line is None:
                return None
            path = orig
        if path not in file_ix:
            file_ix[path] = len(files)
            files.append(path)
        return file_ix[path], line

    where = {}
    for k, b in (sym.get("blocks") or {}).items():
        pc = int(k)
        if pc in blocks and "ret_stack.pop" in blocks[pc][1]:
            continue                    # end of a paragraph: not a statement
        p = place(b.get("file"), b.get("line"))
        if p:
            where[pc] = p

    # branch decisions; an EVALUATE is a chain of IF blocks on one line
    # whose else goes to the next WHEN's test
    multi = {}
    for pc, loc in where.items():
        comment, body = blocks.get(pc, ("", ""))
        tg = _targets(body)
        if len(tg) < 2:
            continue
        if CONST_TRUE_RE.match(body.strip()):
            continue                    # WHEN OTHER: no decision
        multi[pc] = (comment, body, tg)
    const_when = {pc for pc, loc in where.items()
                  if blocks.get(pc, ("", ""))[0] == "IF"
                  and CONST_TRUE_RE.match(blocks[pc][1].strip())}

    not_stmt = set(const_when)
    groups = []
    chained = set()
    for pc in sorted(multi):
        if pc in chained:
            continue
        comment, body, tg = multi[pc]
        loc = where[pc]
        if comment == "IF":
            chain = [pc]
            nxt = tg[1]
            while (nxt in multi and multi[nxt][0] == "IF"
                   and where.get(nxt) == loc and nxt not in chained):
                chain.append(nxt)
                nxt = multi[nxt][2][1]
            other = nxt in const_when and where.get(nxt) == loc
            if len(chain) > 1 or other:
                chained.update(chain)
                not_stmt.update(chain[1:])
                outs = [{"label": f"WHEN {i + 1}", "edges": [[c, multi[c][2][0]]]}
                        for i, c in enumerate(chain)]
                outs.append({"label": "WHEN OTHER" if other else "no WHEN matched",
                             "edges": [[chain[-1], nxt]]})
                groups.append({"file": loc[0], "line": loc[1], "kind": "evaluate",
                               "outcomes": outs, "pcs": chain})
                continue
        kind, labels = _block_kind(comment, body, tg)
        # a loop's first test and its re-test (step / check) are one decision
        same = [g for g in groups if g["file"] == loc[0] and g["line"] == loc[1]
                and g["kind"] == kind and g.get("targets") == sorted(tg)]
        if same:
            g = same[0]
            for o in g["outcomes"]:
                o["edges"].append([pc, o["target"]])
            g["pcs"].append(pc)
            continue
        groups.append({"file": loc[0], "line": loc[1], "kind": kind,
                       "targets": sorted(tg), "pcs": [pc],
                       "outcomes": [{"label": labels[t], "target": t,
                                     "edges": [[pc, t]]} for t in tg]})
        if kind == "loop":
            body_t = [t for t in tg if labels[t] == "loop body"][0]
            if (body_t in blocks and where.get(body_t) == loc
                    and blocks[body_t][0].upper().startswith("PERFORM ")):
                not_stmt.add(body_t)    # the PERFORM of the body, same line
    for g in groups:
        g.pop("targets", None)
        for o in g["outcomes"]:
            o.pop("target", None)

    stmts = []
    for pc in sorted(where):
        comment = blocks.get(pc, ("", ""))[0]
        if pc in not_stmt or comment.endswith((" step", " check")):
            continue
        fi, line = where[pc]
        stmts.append([pc, fi, line, comment])

    plist = [p for p in sym.get("paragraphs") or []
             if p.get("name") and p.get("start") is not None]
    nblocks = max([int(k) for k in sym.get("blocks") or {}] + [0])
    paras = []
    for i, p in enumerate(plist):
        start = p["start"]
        end = p.get("end") if p.get("end") is not None else start
        starts = [start]
        if p.get("section"):
            # a section runs to the next section; PERFORM can enter it at
            # any of its paragraphs
            nxt = next((q["start"] for q in plist[i + 1:] if q.get("section")),
                       nblocks + 1)
            end = nxt - 1
            starts += [q["start"] for q in plist[i + 1:]
                       if not q.get("section") and q["start"] <= end]
        first = next((where[pc] for pc in range(start, end + 1)
                      if pc in where), None)
        src_fi = None
        for pc in range(start, end + 1):
            b = (sym.get("blocks") or {}).get(str(pc))
            if b and b.get("file") is not None:
                src_fi = b["file"]
                break
        if src_fi is None:
            src_fi = 0 if raw_files else None
        line = None
        if src_fi is not None:
            line = _paragraph_line(text(src_fi), p["name"], p.get("section"))
        loc = place(src_fi, line) if line else None
        if loc is None:
            if map_to and src_fi is not None and raw_files[src_fi] in map_to:
                continue                # a paragraph cutlass added
            loc = first
        if loc is None:
            continue
        name = p["name"] + (" SECTION" if p.get("section") else "")
        paras.append({"name": name, "file": loc[0], "line": loc[1],
                      "starts": starts, "range": [start, end]})
    return {"format": MODEL_FORMAT, "version": 1,
            "program": sym.get("program"), "files": files,
            "stmts": stmts, "branches": groups, "paragraphs": paras,
            "copy_expanded": bool(sym.get("copy_expanded"))}


# ---------------------------------------------------------------------------
# Building
# ---------------------------------------------------------------------------

def model_path(exe):
    return exe + ".cobcov.json"


def build(source, exe, cobol2rust=None, rustc=None, parser=None,
          include=(), map_to=None, log=None):
    """Compile `source` with cobol2rust --trace into `exe` and write its
    coverage model beside it. Returns the model."""
    log = log or (lambda s: None)
    source = os.path.abspath(source)
    if not os.path.isfile(source):
        raise CovError(f"no such file: {source}")
    exe = os.path.abspath(exe)
    os.makedirs(os.path.dirname(exe), exist_ok=True)
    if map_to is None:
        m = CUTLASS_RE.match(os.path.basename(source))
        if m:
            for ext in (".cbl", ".cob", ".CBL", ".COB", ".cobol"):
                cand = os.path.join(os.path.dirname(source), m.group(1) + ext)
                if os.path.isfile(cand):
                    map_to = cand
                    break
    rs = exe + ".rs"
    cmd = find_cobol2rust(cobol2rust) + ["--trace", "--backend", "classic",
                                         source, "-o", rs]
    if parser:
        cmd += ["--parser", parser]
    for d in include or ():
        cmd += ["-I", d]
    log(f"cobol2rust --trace {os.path.basename(source)}")
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode:
        raise CovError("cobol2rust failed:\n" + (r.stderr or r.stdout).strip())
    sym_path = os.path.splitext(rs)[0] + ".rewind.json"
    if not os.path.exists(sym_path):
        sym_path = rs[:-3] + ".rewind.json"
    try:
        with open(sym_path, encoding="utf-8") as f:
            sym = json.load(f)
    except OSError:
        raise CovError(f"cobol2rust wrote no symbol map ({sym_path}); "
                       "it needs --trace (cobol2rust PR 19, Dec 2026)")
    with open(rs, encoding="utf-8") as f:
        rs_text = f.read()
    model = build_model(sym, rs_text,
                        {source: os.path.abspath(map_to)} if map_to else None)
    model["source"] = os.path.abspath(map_to) if map_to else source
    model["hashes"] = {p: _sha(p) for p in sym.get("files") or []
                       if os.path.isfile(p)}
    rc_cmd = shlex.split(rustc or os.environ.get("COBOL2RUST_RUSTC", "rustc"))
    log("rustc")
    r = subprocess.run(rc_cmd + ["-O", "--edition", "2021", rs, "-o", exe],
                       capture_output=True, text=True)
    if r.returncode:
        raise CovError("rustc failed:\n" + r.stderr.strip())
    with open(model_path(exe), "w", encoding="utf-8") as f:
        json.dump(model, f)
    return model


def load_model(exe):
    try:
        with open(model_path(exe), encoding="utf-8") as f:
            m = json.load(f)
    except OSError:
        raise CovError(f"{exe} was not built by cobcov (no {model_path(exe)})")
    if m.get("format") != MODEL_FORMAT:
        raise CovError(f"{model_path(exe)} is not a cobcov model")
    return m


# ---------------------------------------------------------------------------
# Running: count blocks and branch edges from the trace as it is written
# ---------------------------------------------------------------------------

def count_trace(fp, branch_pcs, paras=()):
    """Read a cobrewind trace (bytes lines). Returns (hits, edges, status,
    rc, entries): hits {pc: n}; edges {pc: {target: n}} for pcs in
    branch_pcs; entries [n], how often control came into each of `paras`
    (dicts with "starts" and "range") at a start, from outside its range."""
    hits, edges = {}, {}
    entries = [0] * len(paras)
    at = {}
    for i, p in enumerate(paras):
        for s in p["starts"]:
            at.setdefault(s, []).append((i, p["range"][0], p["range"][1]))
    prev, status, rc = None, "no-end", None
    for raw in fp:
        if raw.startswith(b'{"t":"s","pc":'):
            j = raw.index(b",", 14)
            pc = int(raw[14:j])
            hits[pc] = hits.get(pc, 0) + 1
            if prev in branch_pcs:
                e = edges.setdefault(prev, {})
                e[pc] = e.get(pc, 0) + 1
            if pc in at:
                for i, lo, hi in at[pc]:
                    if prev is None or not lo <= prev <= hi:
                        entries[i] += 1
            prev = pc
        elif raw.startswith(b'{"t":"end"'):
            status = "ok"
            m = re.search(rb'"rc":(-?\d+)', raw)
            rc = int(m.group(1)) if m else None
            if prev in branch_pcs:
                e = edges.setdefault(prev, {})
                e[END] = e.get(END, 0) + 1
        elif raw.startswith(b'{"t":"panic"'):
            status = "panic"
            m = re.search(rb'"pc":(\d+)', raw)
            if m:
                pc = int(m.group(1))
                hits[pc] = hits.get(pc, 0) + 1
                for i, lo, hi in at.get(pc, ()):
                    if prev is None or not lo <= prev <= hi:
                        entries[i] += 1
        elif raw.startswith(b'{"t":"trunc"'):
            status = "truncated"
    return hits, edges, status, rc, entries


def record_from_counts(model, hits, edges, entries):
    """Source-level coverage of one run: per file, per line."""
    files = {}

    def F(fi):
        path = model["files"][fi]
        return files.setdefault(path, {"lines": {}, "branches": {},
                                       "paragraphs": {}})
    for pc, fi, line, _c in model["stmts"]:
        F(fi)["lines"].setdefault(str(line), []).append(hits.get(pc, 0))
    for g in model["branches"]:
        counts = [sum(edges.get(a, {}).get(b, 0) for a, b in o["edges"])
                  for o in g["outcomes"]]
        F(g["file"])["branches"].setdefault(str(g["line"]), []).append(
            {"kind": g["kind"], "labels": [o["label"] for o in g["outcomes"]],
             "hits": counts})
    for i, p in enumerate(model["paragraphs"]):
        F(p["file"])["paragraphs"][p["name"]] = {
            "line": p["line"], "hits": entries[i] if i < len(entries) else 0}
    return files


def _drain_fifo(path):
    """Unblock a reader still waiting for a writer to open `path`."""
    try:
        fd = os.open(path, os.O_WRONLY | os.O_NONBLOCK)
        os.close(fd)
    except OSError:
        pass


def execute(exe, args=(), stdin=None, cwd=None, env=None, max_steps=None,
            capture=False):
    """Run a cobcov build, counting as it goes. Returns (record, result)."""
    exe = os.path.abspath(exe)
    model = load_model(exe)
    branch_pcs = {pc for g in model["branches"] for pc in g["pcs"]}
    tmp = tempfile.mkdtemp(prefix="cobcov-")
    trace = os.path.join(tmp, "trace")
    use_fifo = hasattr(os, "mkfifo")
    out = {}
    run_env = dict(os.environ)
    run_env.update(env or {})
    run_env["COBREWIND_TRACE"] = trace
    run_env["COBREWIND_MAX_STEPS"] = str(max_steps or 10 ** 15)

    def reader():
        with open(trace, "rb") as f:
            out["c"] = count_trace(f, branch_pcs, model["paragraphs"])
    try:
        t = None
        if use_fifo:
            os.mkfifo(trace)
            t = threading.Thread(target=reader, daemon=True)
            t.start()
        kw = {}
        if capture:
            kw = {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE}
        r = subprocess.run([exe] + list(args), cwd=cwd, env=run_env,
                           stdin=stdin, **kw)
        if t is not None:
            t.join(0.5)
            while t.is_alive():
                _drain_fifo(trace)       # the program never opened it
                t.join(0.5)
        elif os.path.exists(trace):
            reader()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    hits, edges, status, rc, entries = out.get(
        "c", ({}, {}, "no-trace", None, []))
    if status == "no-end" and r.returncode not in (0, None):
        status = "killed"
    rec = {"format": DATA_FORMAT, "version": 1,
           "runs": [{"program": model.get("program"),
                     "source": model.get("source"), "status": status,
                     "exit": r.returncode, "time": int(time.time())}],
           "files": record_from_counts(model, hits, edges, entries)}
    return rec, r


# ---------------------------------------------------------------------------
# Data: one file per run in the data directory; reports merge them
# ---------------------------------------------------------------------------

def data_dir(explicit=None):
    return os.path.abspath(explicit or os.environ.get("COBCOV_DIR") or ".cobcov")


def save_record(rec, ddir):
    os.makedirs(ddir, exist_ok=True)
    fd, path = tempfile.mkstemp(prefix="run-", suffix=".cov.json", dir=ddir)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(rec, f)
    return path


def _merge_list(a, b):
    n = max(len(a), len(b))
    return [(a[i] if i < len(a) else 0) + (b[i] if i < len(b) else 0)
            for i in range(n)]


def merge(into, rec):
    into.setdefault("runs", []).extend(rec.get("runs", []))
    files = into.setdefault("files", {})
    for path, fd in rec.get("files", {}).items():
        dst = files.setdefault(path, {"lines": {}, "branches": {},
                                      "paragraphs": {}})
        for ln, counts in fd.get("lines", {}).items():
            dst["lines"][ln] = _merge_list(dst["lines"].get(ln, []), counts)
        for ln, groups in fd.get("branches", {}).items():
            have = dst["branches"].setdefault(ln, [])
            for i, g in enumerate(groups):
                if i < len(have) and have[i]["labels"] == g["labels"]:
                    have[i]["hits"] = _merge_list(have[i]["hits"], g["hits"])
                elif i < len(have):
                    have[i] = {**g, "hits": list(g["hits"])}
                else:
                    have.append({**g, "hits": list(g["hits"])})
        for name, p in fd.get("paragraphs", {}).items():
            q = dst["paragraphs"].setdefault(name, {"line": p["line"], "hits": 0})
            q["hits"] += p["hits"]
    return into


def load_data(paths):
    """Merge every run file under `paths` (directories or files)."""
    total = {"format": DATA_FORMAT, "version": 1, "runs": [], "files": {}}
    found = 0
    for p in paths:
        if os.path.isdir(p):
            names = sorted(os.path.join(p, n) for n in os.listdir(p)
                           if n.endswith(".cov.json"))
        else:
            names = [p]
        for n in names:
            try:
                with open(n, encoding="utf-8") as f:
                    rec = json.load(f)
            except (OSError, ValueError) as e:
                raise CovError(f"{n}: not cobcov data ({e})")
            if rec.get("format") != DATA_FORMAT:
                raise CovError(f"{n}: not cobcov data")
            merge(total, rec)
            found += 1
    if not found:
        raise CovError("no coverage recorded yet: run `cobcov run PROG.cbl` "
                       "or `cobcov cutlass TESTS` first")
    return total


# ---------------------------------------------------------------------------
# Numbers
# ---------------------------------------------------------------------------

def file_stats(fd):
    lines = fd["lines"]
    s = {
        "lines": len(lines),
        "lines_hit": sum(1 for c in lines.values() if any(c)),
        "statements": sum(len(c) for c in lines.values()),
        "statements_hit": sum(1 for c in lines.values() for x in c if x),
        "branches": sum(len(g["hits"]) for gs in fd["branches"].values()
                        for g in gs),
        "branches_hit": sum(1 for gs in fd["branches"].values() for g in gs
                            for x in g["hits"] if x),
        "paragraphs": len(fd["paragraphs"]),
        "paragraphs_hit": sum(1 for p in fd["paragraphs"].values() if p["hits"]),
    }
    return s


def total_stats(data):
    t = {}
    for fd in data["files"].values():
        for k, v in file_stats(fd).items():
            t[k] = t.get(k, 0) + v
    for k in ("lines", "statements", "branches", "paragraphs"):
        t.setdefault(k, 0)
        t.setdefault(k + "_hit", 0)
    return t


def pct(hit, n):
    return 100.0 * hit / n if n else 100.0


def _rel(path, base=None):
    base = base or os.getcwd()
    try:
        r = os.path.relpath(path, base)
    except ValueError:
        return path
    return path if r.startswith("..") else r


def _sorted_files(data):
    return sorted(data["files"].items(), key=lambda kv: kv[0])


def line_hits(fd):
    """{line: count} as lcov counts lines: the most any statement ran."""
    return {int(k): max(v) if v else 0 for k, v in fd["lines"].items()}


# ---------------------------------------------------------------------------
# Reports
# ---------------------------------------------------------------------------

KINDS = ("lines", "statements", "branches", "paragraphs")


def report_text(data, base=None, show_missing=True):
    out = []
    rows = []
    for path, fd in _sorted_files(data):
        s = file_stats(fd)
        rows.append((_rel(path, base), s))
    w = max([len(r[0]) for r in rows] + [5])
    head = f"{'File':<{w}}  {'Lines':>15}  {'Statements':>15}  {'Branches':>15}  {'Paragraphs':>15}"
    out.append(head)
    out.append("-" * len(head))

    def cell(h, n):
        return f"{h:>4}/{n:<4}{pct(h, n):6.1f}%" if n else f"{'-':>15}"
    for name, s in rows:
        out.append(f"{name:<{w}}  " + "  ".join(
            cell(s[k + '_hit'], s[k]) for k in KINDS))
    t = total_stats(data)
    out.append("-" * len(head))
    out.append(f"{'TOTAL':<{w}}  " + "  ".join(cell(t[k + '_hit'], t[k])
                                             for k in KINDS))
    if show_missing:
        for path, fd in _sorted_files(data):
            miss = missing(fd)
            if miss:
                out.append("")
                out.append(f"{_rel(path, base)}: not covered")
                out.extend("  " + m for m in miss)
    bad = [r for r in data.get("runs", []) if r.get("status") not in ("ok",)]
    if bad:
        out.append("")
        for r in bad:
            out.append(f"note: a run of {r.get('program')} ended "
                       f"{STATUS_TEXT.get(r.get('status'), r.get('status'))}; "
                       "its coverage is counted up to there")
    return "\n".join(out) + "\n"


STATUS_TEXT = {"panic": "with a runtime error", "truncated":
               "at the step limit (--max-steps)", "killed": "abnormally",
               "no-end": "without finishing", "no-trace":
               "before it started recording"}


def _ranges(nums):
    nums = sorted(nums)
    out, i = [], 0
    while i < len(nums):
        j = i
        while j + 1 < len(nums) and nums[j + 1] == nums[j] + 1:
            j += 1
        out.append(str(nums[i]) if i == j else f"{nums[i]}-{nums[j]}")
        i = j + 1
    return out


def missing(fd):
    out = []
    paras = sorted((p["line"], n) for n, p in fd["paragraphs"].items()
                   if not p["hits"])
    if paras:
        out.append("paragraphs: " + ", ".join(f"{n} (line {l})" for l, n in paras))
    lines = [int(k) for k, v in fd["lines"].items() if not any(v)]
    if lines:
        out.append("lines: " + ", ".join(_ranges(lines)))
    br = []
    for ln, gs in sorted(fd["branches"].items(), key=lambda kv: int(kv[0])):
        for g in gs:
            for lab, h in zip(g["labels"], g["hits"]):
                if not h:
                    br.append(f"{ln} {lab}")
    if br:
        out.append("branches never taken: " + ", ".join(br))
    return out


def _lcov_fn_line(start, next_start, lh):
    """The line an lcov FN record names: the paragraph's first statement.

    A paragraph header (MAIN.) is not an executable line, so it has no DA
    record, and genhtml in lcov 2.0 (Ubuntu 26.04) stops with "unexpected
    category UNK" on an FN line without one. A paragraph with no statements
    keeps its header line.
    """
    for ln in sorted(lh):
        if ln >= start and (next_start is None or ln < next_start):
            return ln
    return start


def report_lcov(data, test_name=""):
    out = []
    for path, fd in _sorted_files(data):
        out.append(f"TN:{test_name}")
        out.append(f"SF:{path}")
        paras = sorted(fd["paragraphs"].items(), key=lambda kv: kv[1]["line"])
        lh = line_hits(fd)
        for i, (name, p) in enumerate(paras):
            out.append(f"FN:{_lcov_fn_line(p['line'], paras[i + 1][1]['line'] if i + 1 < len(paras) else None, lh)},{name}")
        for name, p in paras:
            out.append(f"FNDA:{p['hits']},{name}")
        out.append(f"FNF:{len(paras)}")
        out.append(f"FNH:{sum(1 for _, p in paras if p['hits'])}")
        nbr = hbr = 0
        for ln, gs in sorted(fd["branches"].items(), key=lambda kv: int(kv[0])):
            for bi, g in enumerate(gs):
                line_ran = any(fd["lines"].get(ln, [])) or any(g["hits"])
                for oi, h in enumerate(g["hits"]):
                    out.append(f"BRDA:{ln},{bi},{oi},{h if line_ran else '-'}")
                    nbr += 1
                    hbr += 1 if h else 0
        out.append(f"BRF:{nbr}")
        out.append(f"BRH:{hbr}")
        for ln in sorted(lh):
            out.append(f"DA:{ln},{lh[ln]}")
        out.append(f"LF:{len(lh)}")
        out.append(f"LH:{sum(1 for v in lh.values() if v)}")
        out.append("end_of_record")
    return "\n".join(out) + "\n"


def report_json(data, base=None):
    files = []
    for path, fd in _sorted_files(data):
        files.append({"path": path, "summary": file_stats(fd),
                      "lines": {k: v for k, v in sorted(
                          fd["lines"].items(), key=lambda kv: int(kv[0]))},
                      "branches": fd["branches"],
                      "paragraphs": fd["paragraphs"]})
    return json.dumps({"format": "cobcov-report", "version": 1,
                       "summary": total_stats(data), "runs": data["runs"],
                       "files": files}, indent=1) + "\n"


def report_cobertura(data, base=None):
    base = os.path.abspath(base or os.getcwd())
    t = total_stats(data)
    lr = t["lines_hit"] / t["lines"] if t["lines"] else 1.0
    br = t["branches_hit"] / t["branches"] if t["branches"] else 1.0
    o = ['<?xml version="1.0" ?>',
         '<!DOCTYPE coverage SYSTEM "http://cobertura.sourceforge.net/xml/coverage-04.dtd">',
         f'<coverage version="cobcov {__version__}" timestamp="{int(time.time() * 1000)}" '
         f'lines-valid="{t["lines"]}" lines-covered="{t["lines_hit"]}" line-rate="{lr:.4f}" '
         f'branches-valid="{t["branches"]}" branches-covered="{t["branches_hit"]}" '
         f'branch-rate="{br:.4f}" complexity="0">',
         f'  <sources><source>{html.escape(base)}</source></sources>',
         '  <packages>']
    by_dir = {}
    for path, fd in _sorted_files(data):
        by_dir.setdefault(os.path.dirname(_rel(path, base)) or ".", []).append((path, fd))
    for d, entries in sorted(by_dir.items()):
        hit = sum(file_stats(fd)["lines_hit"] for _, fd in entries)
        n = sum(file_stats(fd)["lines"] for _, fd in entries)
        bh = sum(file_stats(fd)["branches_hit"] for _, fd in entries)
        bn = sum(file_stats(fd)["branches"] for _, fd in entries)
        o.append(f'    <package name={quoteattr(d)} line-rate="{(hit / n if n else 1):.4f}" '
                 f'branch-rate="{(bh / bn if bn else 1):.4f}" complexity="0">')
        o.append('      <classes>')
        for path, fd in entries:
            s = file_stats(fd)
            rel = _rel(path, base)
            name = os.path.splitext(os.path.basename(path))[0]
            o.append(f'        <class name={quoteattr(name)} filename={quoteattr(rel)} '
                     f'line-rate="{pct(s["lines_hit"], s["lines"]) / 100:.4f}" '
                     f'branch-rate="{pct(s["branches_hit"], s["branches"]) / 100:.4f}" complexity="0">')
            o.append('          <methods>')
            for pname, p in sorted(fd["paragraphs"].items(), key=lambda kv: kv[1]["line"]):
                o.append(f'            <method name={quoteattr(pname)} signature="" '
                         f'line-rate="{1 if p["hits"] else 0}" branch-rate="1" complexity="0">'
                         f'<lines><line number="{p["line"]}" hits="{p["hits"]}"/></lines></method>')
            o.append('          </methods>')
            o.append('          <lines>')
            lh = line_hits(fd)
            for ln in sorted(lh):
                gs = fd["branches"].get(str(ln), [])
                extra = ""
                if gs:
                    n = sum(len(g["hits"]) for g in gs)
                    h = sum(1 for g in gs for x in g["hits"] if x)
                    extra = (f' branch="true" condition-coverage="{round(pct(h, n))}% ({h}/{n})"')
                o.append(f'            <line number="{ln}" hits="{lh[ln]}"{extra}/>')
            o.append('          </lines>')
            o.append('        </class>')
        o.append('      </classes>')
        o.append('    </package>')
    o.append('  </packages>')
    o.append('</coverage>')
    return "\n".join(o) + "\n"


def report_markdown(data, base=None):
    t = total_stats(data)
    o = ["### COBOL coverage (cobcov)", "",
         "| File | Lines | Statements | Branches | Paragraphs |",
         "|---|---:|---:|---:|---:|"]

    def cell(h, n):
        return f"{pct(h, n):.1f}% ({h}/{n})" if n else "-"
    for path, fd in _sorted_files(data):
        s = file_stats(fd)
        o.append(f"| `{_rel(path, base)}` | " + " | ".join(
            cell(s[k + '_hit'], s[k]) for k in KINDS) + " |")
    o.append("| **Total** | " + " | ".join(
        f"**{cell(t[k + '_hit'], t[k])}**" for k in KINDS) + " |")
    miss = [(path, missing(fd)) for path, fd in _sorted_files(data)]
    miss = [(p, m) for p, m in miss if m]
    if miss:
        o += ["", "<details><summary>Not covered</summary>", ""]
        for p, m in miss:
            o.append(f"**`{_rel(p, base)}`**")
            o.append("")
            o += [f"- {x}" for x in m]
            o.append("")
        o.append("</details>")
    return "\n".join(o) + "\n"


def badge_color(p):
    for limit, color in ((90, "brightgreen"), (80, "green"), (70, "yellowgreen"),
                         (60, "yellow"), (40, "orange")):
        if p >= limit:
            return color
    return "red"


def report_badge(data, kind="lines"):
    t = total_stats(data)
    p = pct(t[kind + "_hit"], t[kind])
    return json.dumps({"schemaVersion": 1, "label": "COBOL coverage",
                       "message": f"{p:.0f}%", "color": badge_color(p)}) + "\n"


def annotate(fd, lines, width=72):
    """gcov-style: count : line : source, with branch outcomes below."""
    out = []
    lh = line_hits(fd)
    paras = {p["line"]: (n, p["hits"]) for n, p in fd["paragraphs"].items()}
    for i, text in enumerate(lines, 1):
        if i in lh:
            c = f"{lh[i]}" if lh[i] else "#####"
        else:
            c = "-"
        if i in paras and i not in lh:
            c = f"{paras[i][1]}" if paras[i][1] else "#####"
        out.append(f"{c:>9}:{i:>5}:{text}")
        for g in fd["branches"].get(str(i), []):
            for lab, h in zip(g["labels"], g["hits"]):
                state = f"taken {h}" if h else "never taken"
                out.append(f"{'':>9} {'':>5}  branch {lab}: {state}")
    return "\n".join(out) + "\n"


HTML_CSS = """
body{font:14px/1.4 system-ui,sans-serif;margin:0;color:#1d1d1f;background:#fafafa}
header{padding:16px 24px;background:#fff;border-bottom:1px solid #ddd}
h1{font-size:18px;margin:0 0 8px} h2{font-size:15px;margin:24px 24px 8px}
table.sum{border-collapse:collapse;margin:0 24px;background:#fff}
table.sum td,table.sum th{padding:4px 10px;border-bottom:1px solid #eee;text-align:right}
table.sum td:first-child,table.sum th:first-child{text-align:left}
.bar{display:inline-block;width:60px;height:8px;background:#e5484d33;vertical-align:middle;margin-right:6px}
.bar i{display:block;height:8px;background:#30a46c}
pre.src{margin:0 24px 24px;background:#fff;border:1px solid #ddd;overflow:auto;font:12px/1.5 ui-monospace,monospace}
.l{display:block;white-space:pre} .n{color:#999;display:inline-block;width:48px;text-align:right;padding-right:8px}
.c{display:inline-block;width:56px;text-align:right;padding-right:8px;color:#555}
.hit{background:#30a46c1f} .miss{background:#e5484d2b} .part{background:#ffb2242e}
.br{color:#a35200;padding-left:120px;display:block;white-space:pre}
@media (prefers-color-scheme:dark){body{background:#111;color:#ddd}header,table.sum,pre.src{background:#1a1a1a;border-color:#333}
table.sum td,table.sum th{border-color:#2a2a2a}.n{color:#666}.c{color:#aaa}.br{color:#ffb224}}
"""


def report_html(data, base=None, title="COBOL coverage"):
    t = total_stats(data)

    def bar(h, n):
        p = pct(h, n)
        return (f'<span class="bar"><i style="width:{p:.0f}%"></i></span>'
                f'{p:.1f}% <small>({h}/{n})</small>') if n else "-"
    o = ["<!DOCTYPE html>", '<html lang="en"><head><meta charset="utf-8">',
         f"<title>{html.escape(title)}</title>",
         '<meta name="viewport" content="width=device-width,initial-scale=1">',
         f"<style>{HTML_CSS}</style></head><body>",
         f"<header><h1>{html.escape(title)}</h1>",
         f"<div>{len(data['runs'])} run(s) &middot; cobcov {__version__} &middot; "
         f"{time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime())}</div></header>",
         '<h2>Summary</h2><table class="sum"><tr><th>File</th>'
         "<th>Lines</th><th>Statements</th><th>Branches</th><th>Paragraphs</th></tr>"]
    files = _sorted_files(data)
    for k, (path, fd) in enumerate(files):
        s = file_stats(fd)
        o.append(f'<tr><td><a href="#f{k}">{html.escape(_rel(path, base))}</a></td>' +
                 "".join(f"<td>{bar(s[x + '_hit'], s[x])}</td>" for x in KINDS) + "</tr>")
    o.append("<tr><th>Total</th>" + "".join(
        f"<th>{bar(t[x + '_hit'], t[x])}</th>" for x in KINDS) + "</tr></table>")
    for k, (path, fd) in enumerate(files):
        o.append(f'<h2 id="f{k}">{html.escape(_rel(path, base))}</h2><pre class="src">')
        try:
            lines = _read_lines(path)
        except OSError:
            o.append("(source not available)</pre>")
            continue
        lh = line_hits(fd)
        paras = {p["line"]: p["hits"] for p in fd["paragraphs"].values()}
        for i, text in enumerate(lines, 1):
            gs = fd["branches"].get(str(i), [])
            cls, cnt = "", ""
            if i in lh or i in paras:
                h = lh.get(i, paras.get(i, 0))
                cnt = str(h) if h else "0"
                part = any(not x for g in gs for x in g["hits"]) or \
                    (str(i) in fd["lines"] and 0 in fd["lines"][str(i)] and h)
                cls = "miss" if not h else ("part" if part else "hit")
            o.append(f'<span class="l {cls}"><span class="n">{i}</span>'
                     f'<span class="c">{cnt}</span>{html.escape(text)}</span>')
            for g in gs:
                bits = ", ".join(f"{lab}: {h if h else 'never'}"
                                 for lab, h in zip(g["labels"], g["hits"]))
                o.append(f'<span class="br">{html.escape(g["kind"])} {html.escape(bits)}</span>')
        o.append("</pre>")
    o.append("</body></html>")
    return "\n".join(o) + "\n"


FORMATS = {
    "text": lambda d, a: report_text(d, a.base, not a.no_missing),
    "lcov": lambda d, a: report_lcov(d, a.test_name or ""),
    "cobertura": lambda d, a: report_cobertura(d, a.base),
    "json": lambda d, a: report_json(d, a.base),
    "markdown": lambda d, a: report_markdown(d, a.base),
    "html": lambda d, a: report_html(d, a.base, a.title),
    "badge": lambda d, a: report_badge(d, a.badge_kind),
}


# ---------------------------------------------------------------------------
# cobcov run: build (cached) and run one program
# ---------------------------------------------------------------------------

def cached_build(source, ddir, cobol2rust=None, rustc=None, parser=None,
                 include=(), log=None):
    source = os.path.abspath(source)
    key = hashlib.sha256(source.encode()).hexdigest()[:12]
    stem = os.path.splitext(os.path.basename(source))[0]
    exe = os.path.join(ddir, "build", f"{stem}-{key}" +
                       (".exe" if os.name == "nt" else ""))
    try:
        m = load_model(exe)
        fresh = os.path.exists(exe) and m.get("hashes") and all(
            os.path.isfile(p) and _sha(p) == h for p, h in m["hashes"].items())
        if fresh and m.get("built_with") == _tool_id(cobol2rust, parser, include):
            return exe, m
    except CovError:
        pass
    m = build(source, exe, cobol2rust, rustc, parser, include, log=log)
    m["built_with"] = _tool_id(cobol2rust, parser, include)
    with open(model_path(exe), "w", encoding="utf-8") as f:
        json.dump(m, f)
    return exe, m


def _tool_id(cobol2rust, parser, include):
    argv = find_cobol2rust(cobol2rust)
    tool = argv[-1]
    stamp = os.path.getmtime(tool) if os.path.exists(tool) else 0
    return [argv, stamp, parser, list(include or ())]


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------

def _write(text, path):
    if path in (None, "-"):
        sys.stdout.write(text)
    else:
        d = os.path.dirname(os.path.abspath(path))
        os.makedirs(d, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)


def _check_threshold(data, args):
    t = total_stats(data)
    fails = []
    for kind, limit in (("lines", args.fail_under),
                        ("branches", args.fail_under_branches),
                        ("paragraphs", args.fail_under_paragraphs)):
        if limit is None:
            continue
        p = pct(t[kind + "_hit"], t[kind])
        if p + 1e-9 < limit:
            fails.append(f"{kind} coverage {p:.1f}% is below {limit:g}%")
    for f in fails:
        print(f"cobcov: {f}", file=sys.stderr)
    return 2 if fails else 0


def cmd_build(a):
    m = build(a.source, a.output, a.cobol2rust, a.rustc, a.parser, a.include,
              a.map_to)
    if not a.quiet:
        print(f"cobcov: built {a.output} ({len(m['stmts'])} statements, "
              f"{sum(len(g['outcomes']) for g in m['branches'])} branch outcomes, "
              f"{len(m['paragraphs'])} paragraphs)", file=sys.stderr)
    return 0


def cmd_exec(a):
    stdin = open(a.stdin, "rb") if a.stdin else None
    try:
        rec, r = execute(a.exe, a.args, stdin=stdin, max_steps=a.max_steps)
    finally:
        if stdin:
            stdin.close()
    save_record(rec, data_dir(a.data))
    rc = r.returncode
    return rc if rc >= 0 else 128 - rc


def cmd_run(a):
    ddir = data_dir(a.data)
    log = (lambda s: None) if a.quiet else \
        (lambda s: print(f"cobcov: {s}", file=sys.stderr))
    exe, m = cached_build(a.source, ddir, a.cobol2rust, a.rustc, a.parser,
                          a.include, log)
    if m.get("copy_expanded"):
        print("cobcov: warning: this cobol2rust parser expands COPY before "
              "numbering lines, so lines after a COPY are off; install "
              "cobfront (cobol2rust/tools/get-cobfront.sh)", file=sys.stderr)
    stdin = open(a.stdin, "rb") if a.stdin else None
    try:
        rec, r = execute(exe, a.args, stdin=stdin, max_steps=a.max_steps,
                         cwd=a.cwd or os.path.dirname(os.path.abspath(a.source)))
    finally:
        if stdin:
            stdin.close()
    save_record(rec, ddir)
    if not a.quiet:
        run = rec["runs"][0]
        files = {p: fd for p, fd in rec["files"].items()}
        t = total_stats({"files": files})
        print(f"cobcov: {run['program']}: lines {pct(t['lines_hit'], t['lines']):.1f}%, "
              f"branches {pct(t['branches_hit'], t['branches']):.1f}%, "
              f"paragraphs {pct(t['paragraphs_hit'], t['paragraphs']):.1f}% this run"
              + ("" if run["status"] == "ok" else
                 f" (ended {STATUS_TEXT.get(run['status'], run['status'])})"),
              file=sys.stderr)
    rc = r.returncode
    return rc if rc >= 0 else 128 - rc


def cmd_cutlass(a, extra):
    ddir = data_dir(a.data)
    me = [sys.executable, os.path.abspath(__file__)]
    q = " ".join(shlex.quote(x) for x in me)
    opts = ""
    if a.cobol2rust:
        opts += " --cobol2rust " + shlex.quote(os.path.abspath(a.cobol2rust))
    if a.parser:
        opts += " --parser " + shlex.quote(a.parser)
    compile_cmd = f"{q} build --quiet{opts} {{includes}} {{src}} -o {{exe}}"
    run_cmd = f"{q} exec {{exe}}"
    env = dict(os.environ)
    env["COBCOV_DIR"] = ddir
    cmd = find_cutlass(a.cutlass) + ["-c", "custom", "--compile-cmd",
                                     compile_cmd, "--run-cmd", run_cmd] + extra
    r = subprocess.run(cmd, env=env)
    return r.returncode


class _Format(argparse.Action):
    def __call__(self, parser, ns, value, option_string=None):
        outs = list(getattr(ns, "outputs", None) or [])
        outs.append([value, None])
        ns.outputs = outs


class _Output(argparse.Action):
    """-o names the file for the -f just before it."""
    def __call__(self, parser, ns, value, option_string=None):
        outs = list(getattr(ns, "outputs", None) or [])
        if not outs:
            outs.append(["text", None])
        if outs[-1][1] is not None:
            parser.error(f"-o {value}: give a -f before each -o")
        outs[-1][1] = value
        ns.outputs = outs


def cmd_report(a):
    data = load_data(a.data or [data_dir(None)])
    for fmt, path in getattr(a, "outputs", None) or [["text", None]]:
        _write(FORMATS[fmt](data, a), path)
    if os.environ.get("GITHUB_STEP_SUMMARY") and a.github_summary:
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write(report_markdown(data, a.base))
    return _check_threshold(data, a)


def cmd_annotate(a):
    data = load_data(a.data or [data_dir(None)])
    want = [os.path.abspath(s) for s in a.sources] or sorted(data["files"])
    for path in want:
        fd = data["files"].get(path)
        if fd is None:
            raise CovError(f"{_rel(path)}: no coverage recorded for this file")
        if len(want) > 1:
            print(f"==> {_rel(path)} <==")
        sys.stdout.write(annotate(fd, _read_lines(path)))
    return 0


def cmd_reset(a):
    d = data_dir(a.data)
    removed = 0
    if os.path.isdir(d):
        for n in os.listdir(d):
            if n.endswith(".cov.json"):
                os.remove(os.path.join(d, n))
                removed += 1
        if a.all:
            shutil.rmtree(os.path.join(d, "build"), ignore_errors=True)
    print(f"cobcov: removed {removed} run(s) from {_rel(d)}", file=sys.stderr)
    return 0


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    ap = argparse.ArgumentParser(
        prog="cobcov", description="Code coverage for COBOL, on cobol2rust --trace.")
    ap.add_argument("--version", action="version", version=f"cobcov {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def tool_opts(p):
        p.add_argument("--cobol2rust", metavar="PATH",
                       help="cobol2rust.py (or $COBCOV_COBOL2RUST)")
        p.add_argument("--rustc", help="rustc command (or $COBOL2RUST_RUSTC)")
        p.add_argument("--parser", choices=("auto", "cobfront", "legacy"),
                       help="cobol2rust's front end")
        p.add_argument("-I", "--include", action="append", default=[],
                       metavar="DIR", help="copybook directory")

    def data_opt(p, many=False):
        if many:
            p.add_argument("--data", action="append", metavar="PATH",
                           help="data directory or run file (default .cobcov or $COBCOV_DIR); repeatable")
        else:
            p.add_argument("--data", metavar="DIR",
                           help="data directory (default .cobcov or $COBCOV_DIR)")

    p = sub.add_parser("run", help="build a program, run it, record its coverage")
    p.add_argument("source")
    p.add_argument("args", nargs="*", help="arguments for the program (after --)")
    p.add_argument("--stdin", metavar="FILE", help="file the program reads on stdin")
    p.add_argument("--cwd", help="directory to run in (default: the source's)")
    p.add_argument("--max-steps", type=int, help="stop recording after this many statements")
    p.add_argument("-q", "--quiet", action="store_true")
    tool_opts(p)
    data_opt(p)

    p = sub.add_parser("build", help="build a program that records coverage (for test runners)")
    p.add_argument("source")
    p.add_argument("-o", "--output", required=True, metavar="EXE")
    p.add_argument("--map-to", metavar="FILE",
                   help="count lines against this original source (for generated programs)")
    p.add_argument("-q", "--quiet", action="store_true")
    tool_opts(p)

    p = sub.add_parser("exec", help="run a program `cobcov build` made, recording coverage")
    p.add_argument("exe")
    p.add_argument("args", nargs="*")
    p.add_argument("--stdin", metavar="FILE")
    p.add_argument("--max-steps", type=int)
    data_opt(p)

    p = sub.add_parser("cutlass", help="run cutlass unit tests with coverage; "
                       "other options go to cutlass")
    p.add_argument("--cutlass", metavar="PATH", help="cutlass.py (or $COBCOV_CUTLASS)")
    p.add_argument("--cobol2rust", metavar="PATH")
    p.add_argument("--parser", choices=("auto", "cobfront", "legacy"))
    data_opt(p)

    p = sub.add_parser("report", help="report everything recorded so far")
    data_opt(p, many=True)
    p.add_argument("-f", "--format", action=_Format, choices=sorted(FORMATS),
                   help="text (default), lcov, cobertura, json, markdown, html, badge; repeatable")
    p.add_argument("-o", "--output", action=_Output, metavar="FILE",
                   help="file for the -f before it (default stdout); repeatable")
    p.add_argument("--base", help="paths in reports are relative to this (default: cwd)")
    p.add_argument("--no-missing", action="store_true", help="text: leave out the not-covered list")
    p.add_argument("--test-name", help="lcov TN: name")
    p.add_argument("--title", default="COBOL coverage", help="html: page title")
    p.add_argument("--badge-kind", default="lines", choices=KINDS, help="badge: which number")
    p.add_argument("--github-summary", action="store_true",
                   help="also append a Markdown table to $GITHUB_STEP_SUMMARY")
    p.add_argument("--fail-under", type=float, metavar="PCT", help="exit 2 if line coverage is lower")
    p.add_argument("--fail-under-branches", type=float, metavar="PCT")
    p.add_argument("--fail-under-paragraphs", type=float, metavar="PCT")

    p = sub.add_parser("annotate", help="the source with how often each line ran")
    p.add_argument("sources", nargs="*")
    data_opt(p, many=True)

    p = sub.add_parser("reset", help="forget recorded runs")
    p.add_argument("--all", action="store_true", help="also delete cached builds")
    data_opt(p)

    extra = []
    if argv and argv[0] == "cutlass":
        # everything cobcov does not know goes to cutlass
        a, extra = ap.parse_known_args(argv)
    else:
        a = ap.parse_args(argv)
    try:
        if a.cmd == "run":
            return cmd_run(a)
        if a.cmd == "build":
            return cmd_build(a)
        if a.cmd == "exec":
            return cmd_exec(a)
        if a.cmd == "cutlass":
            return cmd_cutlass(a, extra)
        if a.cmd == "report":
            return cmd_report(a)
        if a.cmd == "annotate":
            return cmd_annotate(a)
        if a.cmd == "reset":
            return cmd_reset(a)
    except CovError as e:
        print(f"cobcov: {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
