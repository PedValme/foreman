"""Every test `python -m unittest discover -s tests` finds, one process per test class, several at a time.

    python tests/parallel.py [processes] [--part 2/3]

``--part 2/3`` runs the second of three parts, for a machine each: every class is in exactly one part.
CI runs this on macOS and Windows, where one process took much of the job's time. On Linux it runs discovery itself,
which also sees a test that depends on what another class left behind. This fails when a class fails, and when the
classes together ran another number of tests than discovery found, so a test cannot be lost on the way.
"""
import collections
import concurrent.futures
import os
import re
import subprocess
import sys
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
CLASS_SECONDS = 1200


def cases(suite):
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            yield from cases(test)
        else:
            yield test


def run(name):
    started = time.time()
    try:
        done = subprocess.run([sys.executable, "-m", "unittest", "-q", name], cwd=HERE, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=CLASS_SECONDS)
        code, out = done.returncode, done.stdout.decode("utf-8", "replace")
    except subprocess.TimeoutExpired as e:
        code, out = 1, "%s\n%s: no end after %d s" % ((e.stdout or b"").decode("utf-8", "replace"), name, CLASS_SECONDS)
    ran = re.findall(r"^Ran (\d+) tests? in", out, re.M)
    return name, code, int(ran[-1]) if ran else 0, time.time() - started, out


def part_of(names, part):
    """The names that are the ``part`` ("2/3"; None: all of them) of ``names``, dealt in turn so that each part gets some
    of the largest."""
    if part is None:
        return list(names)
    match = re.fullmatch(r"([1-9]\d*)/([1-9]\d*)", part)
    if not match or int(match.group(1)) > int(match.group(2)):
        raise SystemExit("--part takes a part and how many there are, like 2/3; not %r" % part)
    return list(names)[int(match.group(1)) - 1::int(match.group(2))]


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="backslashreplace")  # a Windows console cannot print every failure's text
    args, part = sys.argv[1:], None
    if "--part" in args:
        at = args.index("--part")
        part = (args[at + 1:] or [""])[0]
        del args[at:at + 2]
    processes = int(args[0]) if args else os.cpu_count() or 2
    sys.path.insert(0, HERE)
    # A module that cannot be imported is a test of unittest's own here, and fails in its process too.
    found = collections.Counter()
    for test in cases(unittest.defaultTestLoader.discover(HERE)):
        kind = type(test)
        if kind.__module__.startswith("unittest."):
            print("cannot load %s\n%s" % (test.id(), getattr(test, "_exception", "")))
            return 1
        found["%s.%s" % (kind.__module__, kind.__qualname__)] += 1
    # The classes with most tests first, so none of them is left alone at the end; by name when equal, so that every
    # machine deals them the same way.
    names = part_of(sorted(found, key=lambda n: (-found[n], n)), part)
    everything, found = sum(found.values()), {n: found[n] for n in names}
    started, failed, total, slow = time.time(), [], 0, []
    with concurrent.futures.ThreadPoolExecutor(processes) as pool:
        for name, code, ran, took, out in pool.map(run, names):
            total += ran
            slow.append((took, name))
            if code or ran != found[name]:
                failed.append(name)
                print("=== %s: exit %d, ran %d of %d\n%s" % (name, code, ran, found[name], out), flush=True)
    print("slowest: " + ", ".join("%s %.0f s" % (name, took) for took, name in sorted(slow, reverse=True)[:5]))
    print("Ran %d of %d tests in %d classes, %d at a time, in %.0f s" % (
        total, sum(found.values()), len(found), processes, time.time() - started))
    if part:
        print("Part %s of %d tests" % (part, everything))
    if failed or not total or total != sum(found.values()):
        print("FAILED: " + ", ".join(failed))
        return 1
    print("OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
