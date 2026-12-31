"""Compile C++20; verify BOTH implementations against fixed expected states.

Then run a deterministic generated comparison. No external packages or downloads.
"""
from __future__ import annotations

import argparse
import hashlib
from itertools import zip_longest
import json
import os
from pathlib import Path
import random
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parent
DEFAULT_SEED = 20261029
SOURCES = ["book.hpp", "book_replay.cpp", "book_replay.py", "fixtures.json", "verify.py", "benchmark.cpp", "benchmark.py", "run_benchmark.py", "BENCHMARKS.md", "README.md", "LICENSE"]


def run(command: list[str], records: list[str], environment: dict[str, str]) -> list[str]:
    process = subprocess.run(command, input="\n".join(records) + "\n", text=True,
                             encoding="utf-8", capture_output=True, env=environment,
                             timeout=20, check=True)
    return process.stdout.splitlines()


def generated_records(seed: int) -> list[str]:
    randomizer = random.Random(seed)
    records = ["S 1 100 5 200 5"]
    for sequence in range(2, 1002):
        side = randomizer.choice(("B", "A"))
        price = randomizer.randint(90, 110) if side == "B" else randomizer.randint(190, 210)
        records.append(f"U {sequence} {side} {price} {randomizer.randint(1, 1000)}")
    return records


def compare_generated(cpp, python, env, records, seed, inject_at):
    def replay(prefix):
        cpp_rows = run(cpp, prefix, env)
        python_rows = run(python, prefix, env)
        if inject_at is not None and inject_at <= len(python_rows):
            fields = python_rows[inject_at - 1].split("|")
            fields[4] = str(int(fields[4]) + 1)
            python_rows[inject_at - 1] = "|".join(fields)
        return cpp_rows, python_rows

    input_bytes = ("\n".join(records) + "\n").encode("ascii")
    summary = {"seed": seed, "input_sha256": hashlib.sha256(input_bytes).hexdigest(),
               "events": len(records), "synthetic_injection_at": inject_at}
    cpp_rows, python_rows = replay(records)
    if cpp_rows != python_rows:
        def first_difference(left, right):
            return next((index, cpp_state, python_state)
                        for index, (cpp_state, python_state) in enumerate(zip_longest(left, right), 1)
                        if cpp_state != python_state)

        row, cpp_state, python_state = first_difference(cpp_rows, python_rows)
        # Both adapters emit one row per generated record, using only records
        # consumed so far. Equal earlier rows cover every proper prefix.
        event = min(row, len(records))
        failing = replay(records[:event])
        previous = replay(records[:event - 1]) if event > 1 else ([], [])
        if (len(cpp_rows) != len(records) or len(python_rows) != len(records)
                or previous != (cpp_rows[:event - 1], python_rows[:event - 1])
                or failing != (cpp_rows[:event], python_rows[:event])):
            # Missing or extra rows can move the output index away from its
            # input event. Compare whole prefixes in input order in that case.
            for event in range(1, len(records) + 1):
                failing = replay(records[:event])
                if failing[0] != failing[1]:
                    break
            else:
                raise RuntimeError("The output divergence did not reproduce")
            row, cpp_state, python_state = first_difference(*failing)
        prefix = records[:event]
        mismatch = {
            "schema": "book-replay-mismatch-v1", **summary,
            "first_different_event": event, "first_different_output_row": row, "message": prefix[-1],
            "cpp_state": cpp_state, "python_state": python_state,
            "input_prefix": prefix, "matching_nonempty_shorter_prefixes": event - 1,
            "minimal_prefix_replayed": True,
        }
        return {**summary, "matched_events": event - 1}, mismatch

    if len(cpp_rows) != len(records):
        raise AssertionError("Generated comparison must emit one state per record")
    if any(row.split("|")[1] != "1" for row in cpp_rows):
        raise AssertionError("Generated valid stream lost readiness")
    return {**summary, "matched_events": len(records)}, None


def verify_run(compiler: str, seed: int, inject_at: int | None):
    compiler_path = shutil.which(compiler)
    if compiler_path is None:
        raise RuntimeError("C++ compiler unavailable; verification is NOT complete")
    env = dict(os.environ)
    env["PATH"] = str(Path(compiler_path).parent) + os.pathsep + env.get("PATH", "")
    fixtures = json.loads((ROOT / "fixtures.json").read_text(encoding="utf-8"))
    version = subprocess.run([compiler_path, "--version"], text=True, capture_output=True,
                             encoding="utf-8", check=True, timeout=20, env=env).stdout.splitlines()[0]
    with tempfile.TemporaryDirectory(prefix="synthetic-book-") as temporary:
        executable = str(Path(temporary) / ("book.exe" if os.name == "nt" else "book"))
        flags = ["-std=c++20", "-O2", "-Wall", "-Wextra", "-Wpedantic", "-Werror"]
        subprocess.run([compiler_path, *flags, str(ROOT / "book_replay.cpp"), "-o", executable],
                       capture_output=True, text=True, encoding="utf-8", check=True,
                       timeout=60, env=env)
        cpp = [executable]
        python = [sys.executable, str(ROOT / "book_replay.py")]
        for fixture in fixtures:
            for language, command in (("C++20", cpp), ("Python", python)):
                actual = run(command, fixture["input"], env)
                if actual != fixture["expected"]:
                    raise AssertionError(f"{language}: {fixture['name']}\n{actual}\n!=\n{fixture['expected']}")
        # This comparison is supplementary: independent expected states above
        # prevent language agreement alone from being labelled correctness.
        generated = generated_records(seed)
        comparison, mismatch = compare_generated(cpp, python, env, generated, seed, None)
        if mismatch is None and inject_at is not None:
            comparison, mismatch = compare_generated(cpp, python, env, generated, seed, inject_at)
            if mismatch is None:
                raise AssertionError("The injected discrepancy was missed")
    return {
        "sample_version": "1.1.0", "passed": mismatch is None,
        "platform": sys.platform, "compiler": version,
        "python": sys.version.split()[0], "compiler_flags": flags,
        "fixture_scenarios": len(fixtures),
        "expected_state_checks_per_language": sum(len(f["expected"]) for f in fixtures),
        "generated_comparison_events": len(generated),
        "generated_comparison": comparison,
        "source_sha256": {name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest() for name in SOURCES},
        "trace": next(f for f in fixtures if f["name"] == "gap then snapshot recovery"),
        "boundary": "Synthetic local tests; not production, latency, exchange conformance or profitability evidence."
    }, mismatch


def verify(compiler: str) -> dict:
    """Verify the original fixture and default generated stream for callers."""
    result, mismatch = verify_run(compiler, DEFAULT_SEED, None)
    if mismatch is not None:
        raise AssertionError(f"Generated comparison failed at event {mismatch['first_different_event']}")
    return result


def write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, encoding="utf-8",
                                     newline="\n", delete=False) as temporary:
        name = Path(temporary.name)
        try:
            temporary.write(json.dumps(data, indent=2) + "\n")
        except Exception:
            temporary.close()
            name.unlink(missing_ok=True)
            raise
    try:
        name.replace(path)
    finally:
        name.unlink(missing_ok=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--compiler", default="g++", help="GNU/Clang-compatible C++20 compiler path")
    parser.add_argument("--report", type=Path, help="Optional local JSON result path")
    parser.add_argument("--seed", default=DEFAULT_SEED, type=int, help="Seed for the shared synthetic input")
    parser.add_argument("--mismatch", type=Path, default=ROOT / ".build" / "replay-mismatch.json",
                        help="JSON replay evidence written only when generated states differ")
    parser.add_argument("--self-test-mismatch", type=int, metavar="EVENT",
                        help="Increase the observed Python bid quantity after the real runner at this 1-based event")
    args = parser.parse_args()
    if args.self_test_mismatch is not None and not 1 <= args.self_test_mismatch <= 1001:
        parser.error("--self-test-mismatch must be between 1 and 1001")
    if args.report and args.report.resolve() == args.mismatch.resolve():
        parser.error("--report and --mismatch must be different paths")
    result, mismatch = verify_run(args.compiler, args.seed, args.self_test_mismatch)
    if mismatch is not None:
        write_json(args.mismatch, mismatch)
        result["mismatch_file"] = str(args.mismatch)
    if args.report:
        write_json(args.report, result)
    print(json.dumps(result, indent=2))
    sys.exit(0 if result["passed"] else 1)
