# cobcov

**[cobolverse.github.io/cobcov](https://cobolverse.github.io/cobcov/)**: tick tests and watch the lines they reach turn green.

Code coverage for COBOL: which paragraphs ran, which statements and lines,
and which way every IF, EVALUATE, loop, READ ... AT END and STRING ...
ON OVERFLOW went. Reports as text, annotated source, **lcov** (Codecov,
Coveralls, genhtml, editor gutters), **Cobertura XML** (GitLab merge
requests), JSON, Markdown for a CI job summary, a one-page HTML report and a
shields.io badge.

```console
$ cobcov cutlass examples/invoice.cut
Invoice pricing  (examples/invoice.cut -> invoice.cbl)
  PASS  gold customers get 15 percent off
  PASS  bronze customers get 5 percent off
  PASS  lines add up
3 tests: 3 passed, 0 failed, 0 errors (1.1s)

$ cobcov report
File                            Lines       Statements         Branches       Paragraphs
----------------------------------------------------------------------------------------
examples/invoice.cbl    14/29    48.3%    14/29    48.3%     6/8     75.0%     4/6     66.7%
----------------------------------------------------------------------------------------
TOTAL                   14/29    48.3%    14/29    48.3%     6/8     75.0%     4/6     66.7%

examples/invoice.cbl: not covered
  paragraphs: MAIN (line 24), REFUND-ORDER (line 66)
  lines: 25-36, 53, 57, 67
  branches never taken: 49 WHEN 2, 49 WHEN OTHER

$ cobcov annotate examples/invoice.cbl
...
        3:   42:       ADD-LINES.
        3:   43:           MOVE 0 TO WS-SUBTOTAL
        3:   44:           PERFORM VARYING WS-I FROM 1 BY 1 UNTIL WS-I > WS-LINES
                 branch loop exit: taken 3
                 branch loop body: taken 5
        5:   45:               COMPUTE WS-SUBTOTAL = WS-SUBTOTAL
        -:   46:                   + WS-QTY(WS-I) * WS-PRICE(WS-I)
        -:   47:           END-PERFORM.
        2:   48:       APPLY-DISCOUNT.
        2:   49:           EVALUATE TRUE
                 branch WHEN 1: taken 1
                 branch WHEN 2: never taken
                 branch WHEN 3: taken 1
                 branch WHEN OTHER: never taken
...
```

No silver-tier test, so `WHEN TIER-SILVER` never ran: that is the kind of
thing line coverage alone misses.

## How it works

[cobol2rust](https://github.com/cobolverse/cobol2rust) compiles each COBOL
statement to one block of a state machine, and its `--trace` build (made
for the [cobrewind](https://github.com/cobolverse/cobrewind) time-travel
debugger) writes one line per block it runs. cobcov builds the program that
way and reads the trace as the program writes it, through a pipe, so
nothing big lands on disk. It counts:

- **statements and lines**: how often each block ran, mapped to its source
  line with cobol2rust's symbol map (`<prog>.rewind.json`);
- **branches**: for every block that can go two (or more) ways, which way
  it went. cobcov finds those blocks in the generated Rust and labels the
  outcomes: `then` / `else`, `WHEN 1` ... `WHEN OTHER` (an EVALUATE is one
  decision), `loop body` / `loop exit` (the first test and every re-test of
  a PERFORM UNTIL, VARYING or TIMES), `record read` / `AT END`,
  `ON OVERFLOW` / `NOT ON OVERFLOW`;
- **paragraphs and sections**: how often control came *into* each one, so a
  loop at the top of a paragraph doesn't count as entering it again.

Each run writes one small file into the data directory (`.cobcov/`, or
`$COBCOV_DIR`); reports add them up by source file and line. That is why
coverage from many runs, many programs and many test suites combines, and
why a copybook's lines add up across every program that copies it.

A run that dies (a subscript or divide error) still counts what ran up to
the statement that failed.

## Install

Python 3.9+ (standard library only), `rustc`, and cobol2rust with `--trace`
(merged Dec 19, 2026). For unit-test coverage, also
[cutlass](https://github.com/cobolverse/cutlass).

```sh
git clone https://github.com/cobolverse/cobol2rust
git clone https://github.com/cobolverse/cutlass      # for cobcov cutlass
git clone https://github.com/cobolverse/cobcov
cobol2rust/tools/get-cobfront.sh                 # recommended: right line numbers after COPY
ln -s $PWD/cobcov/cobcov.py ~/.local/bin/cobcov
```

cobcov finds cobol2rust through `--cobol2rust`, `$COBCOV_COBOL2RUST`,
`cobol2rust.py` on PATH, or a `../cobol2rust` checkout beside cobcov;
cutlass the same way (`--cutlass`, `$COBCOV_CUTLASS`).

## Command line

| Command | What it does |
|---|---|
| `cobcov run PROG.cbl [--stdin FILE] [-- ARGS]` | build (cached until the source or a copybook changes), run once, record |
| `cobcov cutlass SUITE.cut... [cutlass options]` | run [cutlass](https://github.com/cobolverse/cutlass) unit tests with coverage; counts land on the program under test, not on cutlass's generated test driver |
| `cobcov report [-f FORMAT [-o FILE]]...` | merge everything recorded and report it; `-f` and `-o` pair up and repeat |
| `cobcov annotate [PROG.cbl...]` | the source, gcov style: count, line number, text, then each branch outcome |
| `cobcov reset [--all]` | forget the recorded runs (`--all`: the cached builds too) |
| `cobcov build PROG.cbl -o EXE` / `cobcov exec EXE` | build, and run, a coverage program yourself: for other test runners |

Report formats: `text` (default), `lcov`, `cobertura`, `json`, `markdown`,
`html`, `badge` (a [shields.io endpoint](https://shields.io/badges/endpoint-badge)
JSON). `--fail-under PCT` (lines), `--fail-under-branches` and
`--fail-under-paragraphs` make `report` exit 2 when coverage is lower,
and `--github-summary` appends the Markdown table to the job summary.

`run` also takes `--cwd`, `--max-steps`, `--parser`, `-I DIR`,
`--cobol2rust` and `--rustc`.

## CI

This repository is also a GitHub Action that sets cobcov up:

```yaml
    steps:
      - uses: actions/checkout@v4
      - uses: cobolverse/cobcov@main         # cobcov, cobol2rust, cobfront, cutlass
      - run: cobcov cutlass tests --junit build/junit.xml
      - run: |
          cobcov report --github-summary -f text \
            -f lcov -o build/lcov.info \
            -f cobertura -o build/cobertura.xml \
            -f html -o build/coverage/index.html \
            --fail-under 80
      - uses: actions/upload-artifact@v4
        with: { name: coverage, path: build/ }
```

The `coverage` job in [`.github/workflows/ci.yml`](.github/workflows/ci.yml)
does exactly this on the examples. Upload `lcov.info` to Codecov or
Coveralls for a hosted badge, or publish `-f badge` output with your Pages
site and point a shields.io endpoint badge at it.

GitLab reads the Cobertura file in merge requests:

```yaml
coverage:
  script:
    - cobcov cutlass tests
    - cobcov report -f text -f cobertura -o cobertura.xml
  coverage: '/^TOTAL\s+\d+\/\d+\s+(\d+\.\d+)%/'
  artifacts:
    reports:
      coverage_report: { coverage_format: cobertura, path: cobertura.xml }
```

## In the editor

[cobls](https://github.com/cobolverse/cobls), the COBOL language server's VS Code
extension, reads `lcov.info` and shows it in VS Code's own coverage view:
green and red gutters, branch counts, and per-file percentages in the
explorer. Any lcov gutter extension works too.

## Limits

- Coverage is of the program as cobol2rust runs it: the classic back end,
  one program per run, and cobol2rust's COBOL subset. A program cobol2rust
  can't compile can't be measured.
- With cobol2rust's built-in parser, line numbers after a `COPY` are off
  (it expands copybooks before numbering lines); `cobcov run` warns. Build
  cobfront and they are right, copybooks included.
- SEARCH and SEARCH ALL run inside one block, so their WHEN / AT END
  outcomes aren't separate branches yet.
- Tracing costs time: the recording build compares every field after every
  statement (it was made for the debugger). Fine for test suites; slow for
  a batch run over millions of records.

## Developing

```sh
python3 -m unittest discover -s tests -v
```

The unit tests need nothing; the end-to-end ones need cobol2rust and rustc
(and cutlass for `cobcov cutlass`), found as above. One of them builds every
example cobol2rust ships and checks that each decision's outcomes add up to
how often it ran.

## License

MIT
