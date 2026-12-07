#!/usr/bin/env python3
"""Mutation sweep for hive.py.

Each mutant in mutants.py is one small change to hive.py. The sweep applies it to a
temporary copy of the project, runs the unit suite, and records whether a test failed
(killed) or the suite stayed green (survived). A survivor is a guard no test protects,
unless its note says why it cannot be reached.

Usage: /usr/bin/python3 hive/mutation_sweep.py [--parallel N] [--only ID,ID] [--check-anchors] [--out FILE]
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime
import hashlib
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
from mutants import MUTANTS, Mutant  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
COPIED = ("bin", "hive")
PYTHON = "/usr/bin/python3"
SUITE_TIMEOUT_SECONDS = 900


@dataclass(frozen=True)
class Outcome:
    mutant: Mutant
    status: str
    killing_tests: List[str]
    seconds: float


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def default_sigint() -> None:
    # A sweep started as a background job inherits SIGINT ignored, and so would every hive process
    # the suite starts; the suite's interruption test needs the default disposition.
    signal.signal(signal.SIGINT, signal.SIG_DFL)


def run_suite(project: Path) -> subprocess.CompletedProcess:
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    return subprocess.run([PYTHON, "-m", "unittest", "discover", "-s", "hive", "-f"], cwd=project, env=env,
                          capture_output=True, text=True, timeout=SUITE_TIMEOUT_SECONDS,
                          preexec_fn=default_sigint)


def failing_tests(stderr: str) -> List[str]:
    return sorted(set(re.findall(r"^(?:FAIL|ERROR): (\S+) \(", stderr, re.MULTILINE)))


def anchor_count(mutant: Mutant) -> int:
    return (ROOT / mutant.file).read_text(encoding="utf-8").count(mutant.old)


def run_mutant(mutant: Mutant) -> Outcome:
    start = datetime.datetime.now()
    if anchor_count(mutant) != 1:
        return Outcome(mutant, "anchor-error", [], 0.0)
    work = Path(tempfile.mkdtemp(prefix=f"hive-mutant-{mutant.id}-"))
    try:
        for name in COPIED:
            shutil.copytree(ROOT / name, work / name, symlinks=True,
                            ignore=shutil.ignore_patterns("__pycache__", "runs"))
        target = work / mutant.file
        target.write_text(target.read_text(encoding="utf-8").replace(mutant.old, mutant.new), encoding="utf-8")
        try:
            result = run_suite(work)
            status = "survived" if result.returncode == 0 else "killed"
            tests = failing_tests(result.stderr)
        except subprocess.TimeoutExpired:
            status, tests = "killed", ["(suite timed out)"]
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return Outcome(mutant, status, tests, (datetime.datetime.now() - start).total_seconds())


def receipt_lines(outcomes: List[Outcome], baseline: str) -> List[str]:
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    lines = [f"# hive mutation sweep, {stamp}",
             f"sha256 {sha256(ROOT / 'hive/hive.py')}  hive/hive.py",
             f"sha256 {sha256(ROOT / 'hive/test_hive.py')}  hive/test_hive.py",
             f"sha256 {sha256(ROOT / 'hive/mutants.py')}  hive/mutants.py",
             f"unmutated suite: {baseline}",
             "## mutants"]
    for outcome in outcomes:
        mutant = outcome.mutant
        detail = ", ".join(outcome.killing_tests) if outcome.killing_tests else ""
        note = f"  [{mutant.note}]" if mutant.note and outcome.status == "survived" else ""
        lines.append(f"{outcome.status.upper():12s} {mutant.id:22s} {detail}{note}")
    counts = {s: sum(1 for o in outcomes if o.status == s) for s in ("killed", "survived", "anchor-error")}
    unexplained = [o.mutant.id for o in outcomes if o.status == "survived" and not o.mutant.note]
    lines += ["## totals",
              f"mutants {len(outcomes)}, killed {counts['killed']}, survived {counts['survived']}, "
              f"anchor errors {counts['anchor-error']}",
              f"survivors with no note (test gaps): {', '.join(unexplained) if unexplained else 'none'}"]
    return lines


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--parallel", type=int, default=3)
    parser.add_argument("--only", help="comma-separated mutant ids")
    parser.add_argument("--check-anchors", action="store_true", help="only check that each anchor matches once")
    parser.add_argument("--out", help="write the receipt to this file")
    args = parser.parse_args(argv)
    chosen = [m for m in MUTANTS if not args.only or m.id in args.only.split(",")]
    if args.check_anchors:
        bad = [(m.id, anchor_count(m)) for m in chosen if anchor_count(m) != 1]
        for mutant_id, count in bad:
            print(f"anchor of {mutant_id} matches {count} times")
        print(f"{len(chosen) - len(bad)} of {len(chosen)} anchors match exactly once")
        return 1 if bad else 0
    base = Path(tempfile.mkdtemp(prefix="hive-mutant-baseline-"))
    try:
        for name in COPIED:
            shutil.copytree(ROOT / name, base / name, symlinks=True,
                            ignore=shutil.ignore_patterns("__pycache__", "runs"))
        result = run_suite(base)
    finally:
        shutil.rmtree(base, ignore_errors=True)
    summary = [ln for ln in result.stderr.splitlines() if ln.startswith(("Ran ", "OK", "FAILED"))]
    baseline = " ".join(summary) or f"exit {result.returncode}"
    if result.returncode != 0:
        print(f"the unmutated suite fails: {baseline}", file=sys.stderr)
        print("failing tests:", ", ".join(failing_tests(result.stderr)) or "(none named)", file=sys.stderr)
        print("\n".join(result.stderr.splitlines()[-25:]), file=sys.stderr)
        return 1
    with concurrent.futures.ThreadPoolExecutor(args.parallel) as pool:
        outcomes = []
        for outcome in pool.map(run_mutant, chosen):
            print(f"{outcome.status:12s} {outcome.mutant.id} {outcome.seconds:.0f}s", flush=True)
            outcomes.append(outcome)
    lines = receipt_lines(outcomes, baseline)
    text = "\n".join(lines) + "\n"
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
    print(text)
    return 1 if any(o.status == "anchor-error" for o in outcomes) else 0


if __name__ == "__main__":
    sys.exit(main())
