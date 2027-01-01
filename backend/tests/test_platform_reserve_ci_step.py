"""TBD-586 R12/R16/R18: the MySQL-gated reserve fences must run in CI, last,
and a skip there must be red."""
import re
from pathlib import Path

import yaml


def _root() -> Path:
    for c in [Path(__file__).resolve(), *Path(__file__).resolve().parents]:
        if (c / ".github" / "workflows" / "ci.yml").exists():
            return c
    raise RuntimeError("repo root not found")


def _job_steps():
    wf = yaml.safe_load((_root() / ".github/workflows/ci.yml").read_text())
    return wf["jobs"]["migrations"]["steps"]


def test_the_reserve_fences_are_the_last_step_of_the_migrations_job():
    last = _job_steps()[-1]
    assert "test_platform_reserve_mysql.py" in last["run"]
    assert last["env"]["PLATFORM_RESERVE_MYSQL_URL"] == "${{ env.DATABASE_URL }}"


def test_a_missing_url_or_a_skip_is_red_in_ci():
    last = _job_steps()[-1]
    assert last["env"]["PLATFORM_RESERVE_MYSQL_REQUIRED"] == "1"
    assert "pipefail" in last["run"] and "^SKIPPED" in last["run"] and "exit 1" in last["run"]
    src = (Path(__file__).parent / "services/test_platform_reserve_mysql.py").read_text()
    assert "PLATFORM_RESERVE_MYSQL_REQUIRED" in src and "raise RuntimeError" in src


def test_every_mysql_gated_test_file_runs_in_ci():
    """TBD-917: eight files waited for a variable that nothing set, so they always skipped."""
    tests = Path(__file__).parent
    missing = []
    for path in sorted(tests.rglob("test_*.py")):
        gates = set(re.findall(r'environ(?:\.get\(|\[)"(\w*MYSQL\w*)"', path.read_text()))
        name = path.relative_to(tests.parent).as_posix()
        if gates and not any(
            name in step.get("run", "") and "^SKIPPED" in step["run"] and gates & step.get("env", {}).keys()
            for step in _job_steps()
        ):
            missing.append(name)
    assert not missing, f"add these to the migrations job in ci.yml: {missing}"
