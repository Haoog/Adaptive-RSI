"""Require the standard Python CI jobs to select every discovered test exactly once."""
from collections import Counter
from pathlib import Path
import re
import shlex
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.test_parallel import ROOT, test_ids


def workflow_job(workflow, name):
    match = re.search(rf"(?ms)^  {name}:[ \t]*\n(.*?)(?=^  \w[\w-]*:[ \t]*$|\Z)", workflow)
    if not match:
        raise ValueError("Missing CI job: " + name)
    return match[1]


def standard_groups(path):
    """Read the actual selectors in the Python 3.12 matrix and quick command."""
    workflow = Path(path).read_text(encoding="utf-8")
    main = workflow_job(workflow, "python")
    if not re.search(r"(?m)^\s+- run: python3 -m unittest -v \$\{\{ matrix\.modules \}\}$", main):
        raise ValueError("Cannot locate the CI Python matrix unittest command")
    if "python-version: ${{ matrix.python || '3.12' }}" not in main:
        raise ValueError("Expected the standard CI matrix interpreter to be Python 3.12")
    groups = []
    for row in re.split(r"(?m)^          - name: ", main)[1:]:
        version = re.search(r"(?m)^            python: ['\"]?(\d+\.\d+)['\"]?[ \t]*$", row)
        if version and version[1] != "3.12":
            continue
        modules = re.search(r"(?m)^            modules: (.+)$", row)
        if not modules:
            raise ValueError("Missing CI modules in matrix row: " + row.splitlines()[0])
        groups.append(modules[1].split())
    if not groups:
        raise ValueError("No standard CI Python matrix rows found")

    quick = workflow_job(workflow, "quick_python")
    if not re.search(r"(?m)^\s+python-version: '3\.12'$", quick):
        raise ValueError("Expected quick CI to use Python 3.12")
    commands = re.findall(r"(?m)^\s+python3 -m unittest (.+)$", quick)
    if len(commands) != 1:
        raise ValueError("Expected one quick CI unittest command")
    args = shlex.split(re.split(r"\s+(?:\d*>|\d*<)", commands[0], maxsplit=1)[0])
    selectors = [arg for arg in args if arg != "-q"]
    if not selectors or any(not arg.startswith("tests.") for arg in selectors):
        raise ValueError("Expected explicit tests.* selectors in quick CI")
    return groups, selectors


def load_group(group, expected):
    loader = unittest.TestLoader()
    counts = Counter()
    for selector in group:
        loaded = list(test_ids(loader.loadTestsFromName(selector)))
        if loader.errors:
            raise ValueError("Invalid CI selector " + selector + ":\n" + "\n".join(loader.errors))
        if not loaded:
            raise ValueError("CI selector expands to no test: " + selector)
        counts.update(loaded)
    duplicates = sorted(name for name, count in counts.items() if count > 1)
    if duplicates:
        raise ValueError("CI selector group repeats tests:\n" + "\n".join(duplicates))
    selected = set(counts)
    unexpected = sorted(selected - expected)
    if unexpected:
        raise ValueError("CI selectors add tests outside discovery:\n" + "\n".join(unexpected))
    return selected


def check():
    loader = unittest.TestLoader()
    expected = set(test_ids(loader.discover(str(ROOT), top_level_dir=str(ROOT))))
    if loader.errors:
        raise ValueError("Test discovery failed:\n" + "\n".join(loader.errors))
    groups, quick_selectors = standard_groups(ROOT / ".github/workflows/checks.yml")
    covered = set()
    for group in groups:
        selected = load_group(group, expected)
        overlap = sorted(covered & selected)
        if overlap:
            raise ValueError("Python 3.12 matrix shards repeat tests:\n" + "\n".join(overlap))
        covered.update(selected)
    quick = load_group(quick_selectors, expected)
    overlap = sorted(covered & quick)
    if overlap:
        raise ValueError("Python 3.12 quick and matrix jobs repeat tests:\n" + "\n".join(overlap))
    missing = sorted(expected - covered - quick)
    if missing:
        raise ValueError("Tests missing from Python 3.12 CI:\n" + "\n".join(missing))
    return len(covered), len(quick)


if __name__ == "__main__":
    main_count, quick_count = check()
    print(f"CI test selector coverage passed: {main_count + quick_count} "
          f"(Python 3.12 matrix: {main_count}; quick: {quick_count}; overlap: 0)")
