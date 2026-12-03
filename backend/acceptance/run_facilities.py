"""Run the fixed offline acceptance profile and print public-safe evidence as JSON.

Run from the repo root:
    python -B backend/acceptance/run_facilities.py --private-log PATH_OUTSIDE_REPO
Install requirements-facilities.txt into the acceptance interpreter before running.
The private log is for local diagnosis. Only stdout is designed for sharing.
"""

import argparse
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import platform
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import xml.etree.ElementTree as ET


BACKEND = Path(__file__).resolve().parents[1]
ROOT = BACKEND.parent
PYTHON = "3.12.10"
SQLITE = "3.49.1"
SOURCE_PATHS = (
    "backend/app", "backend/tests", "backend/acceptance", "backend/requirements.txt",
    "backend/.env.example", "demo/rooms.json", "agent/vendor/opencode-overlay",
)
GROUPS = ("a_c_and_payments", "d_f_prior_to_f3", "f3")
SYSTEM_ENV = ("SYSTEMROOT", "WINDIR", "PATH")


def contract_versions() -> dict[str, str]:
    # This file is also launched directly from the repository root.
    sys.path.insert(0, str(BACKEND))
    try:
        from app.business.facility_contracts import FACILITY_CONTRACT_VERSION
        from app.config import STAGE_ONE_CONTRACT_VERSION
    finally:
        sys.path.pop(0)
    return {"facilities": FACILITY_CONTRACT_VERSION, "stageOne": STAGE_ONE_CONTRACT_VERSION}


def check_profile() -> None:
    if (sys.platform, platform.python_implementation(), platform.python_version(), sqlite3.sqlite_version) != (
        "win32", "CPython", PYTHON, SQLITE,
    ):
        raise SystemExit(f"Acceptance profile requires Windows CPython {PYTHON} / SQLite {SQLITE}.")
    lock = Path(__file__).with_name("requirements-facilities.txt")
    for line in lock.read_text(encoding="utf-8").splitlines():
        if not line or line.startswith("#"):
            continue
        name, expected = line.split("==")
        try:
            actual = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            actual = None
        if actual != expected:
            raise SystemExit(f"Acceptance profile requires {name}=={expected}.")


def git(*args: str) -> bytes:
    return subprocess.check_output(("git", "-C", str(ROOT), *args))


def source_digest() -> str:
    digest = hashlib.sha256()
    names = git("ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", *SOURCE_PATHS)
    for name in sorted(set(filter(None, names.split(b"\0")))):
        path = ROOT / name.decode("utf-8")
        digest.update(name + b"\0")
        digest.update(hashlib.sha256(path.read_bytes()).digest() if path.is_file() else b"deleted\0")
    return digest.hexdigest()


def case_counts(report: Path) -> dict[str, dict[str, int]]:
    counts = {group: {"total": 0, "passed": 0} for group in GROUPS}
    if not report.is_file():
        return counts
    for case in ET.parse(report).iter("testcase"):
        module = case.get("classname", "").rsplit(".", 1)[-1]
        if module == "test_facilities_f3":
            group = "f3"
        elif module.startswith("test_facilities_"):
            group = "d_f_prior_to_f3"
        else:
            group = "a_c_and_payments"
        counts[group]["total"] += 1
        if all(case.find(tag) is None for tag in ("error", "failure", "skipped")):
            counts[group]["passed"] += 1
    return counts


def suites_passed(counts: dict[str, dict[str, int]], exit_code: int) -> bool:
    return (
        exit_code == 0
        and counts["a_c_and_payments"]["total"] >= 105
        and counts["d_f_prior_to_f3"]["total"] >= 297
        and counts["f3"]["total"] > 0
        and all(group["passed"] == group["total"] for group in counts.values())
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--private-log", type=Path, help="Retain the private test log outside the work tree.")
    args = parser.parse_args()
    private_log = args.private_log.resolve() if args.private_log else None
    if private_log is not None and private_log.is_relative_to(ROOT):
        parser.error("The raw log path must be outside the work tree.")
    check_profile()
    head = git("rev-parse", "HEAD").decode("ascii").strip()
    source = source_digest()
    with TemporaryDirectory(prefix="zrent-facilities-") as sandbox:
        work = Path(sandbox)
        # A separate cwd excludes deployment dotenv files. Pass only the environment the test process needs.
        env = {name: os.environ[name] for name in SYSTEM_ENV if name in os.environ}
        env.update(
            PYTHONPATH=str(BACKEND), PYTHONHASHSEED="0", PYTHONIOENCODING="utf-8", PYTHONTZPATH="",
            PYTEST_DISABLE_PLUGIN_AUTOLOAD="1", ZRENT_DB_PATH=str(work / "bootstrap.sqlite"),
            TEMP=sandbox, TMP=sandbox,
        )
        report = work / "results.xml"
        config = work / "pytest.ini"
        config.write_text("[pytest]\n", encoding="ascii")
        with (private_log or work / "private.log").open("xb") as log:
            result = subprocess.run(
                [sys.executable, "-B", "-s", "-m", "pytest", "-q", "-p", "no:cacheprovider", "--tb=short",
                 "-c", str(config), "--rootdir", str(BACKEND), "--basetemp", str(work / "cases"),
                 "--junitxml", str(report), str(BACKEND / "tests")],
                cwd=work, env=env, stdout=log, stderr=subprocess.STDOUT, check=False,
            )
        counts = case_counts(report)
    source_unchanged = head == git("rev-parse", "HEAD").decode("ascii").strip() and source == source_digest()
    passed = suites_passed(counts, result.returncode) and source_unchanged
    print(json.dumps({
        "evidenceVersion": 1,
        "head": head,
        "sourceSha256": source,
        "python": PYTHON,
        "sqlite": SQLITE,
        "contracts": contract_versions(),
        "offline": {
            "layers": ["U", "C", "I"],
            "status": "passed" if passed else "failed",
            "groups": counts,
        },
        "live": {
            "W": {"status": "not_run", "reason": "B1"},
            "L": {
                "r12TerminalAndDevice": "not_run",
                "calendarGoogleWrite": "not_run",
                "fixedA2aForkAndAcl": "not_run_by_this_runner",
                "registryAndGateway": "not_run_by_this_runner",
            },
        },
    }, indent=2))
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
