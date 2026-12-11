"""A-37: CI runs on main, and its migration checks do not depend on specific revision numbers."""
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml
from alembic.config import Config
from alembic.script import ScriptDirectory

BACKEND = Path(__file__).resolve().parents[1]
REPO = BACKEND.parent
WORKFLOW = REPO / ".github" / "workflows" / "ci.yml"
HEAD_CHECK = REPO / "scripts" / "ci" / "check-single-alembic-head.sh"


def _workflow() -> dict:
    return yaml.safe_load(WORKFLOW.read_text())


def _triggers(workflow: dict) -> dict:
    # PyYAML (YAML 1.1) reads the bare key `on` as the boolean True.
    return workflow.get("on", workflow.get(True)) or {}


def _run_commands(workflow: dict) -> str:
    return "\n".join(step.get("run", "") for job in workflow["jobs"].values() for step in job["steps"])


def test_ci_runs_on_pull_requests_and_pushes_to_main():
    triggers = _triggers(_workflow())
    assert "main" in triggers["pull_request"]["branches"]
    assert "main" in triggers["push"]["branches"]
    assert "workflow_dispatch" in triggers


def test_only_one_workflow_file_runs_the_suite():
    assert not (REPO / ".github" / "workflows" / "task7-e2e.yml").exists()


def test_workflow_names_no_migration_revision():
    text = WORKFLOW.read_text()
    revisions = [rev.revision for rev in ScriptDirectory.from_config(Config(str(BACKEND / "alembic.ini"))).walk_revisions()]
    assert revisions
    named = [rev for rev in revisions if re.search(rf"(?<![\w.]){re.escape(rev)}(?![\w.])", text)]
    assert named == [], f"workflow hard-codes Alembic revisions: {named}"


def test_workflow_runs_version_agnostic_migration_checks():
    commands = _run_commands(_workflow())
    assert "alembic upgrade head" in commands
    assert "scripts/ci/check-single-alembic-head.sh" in commands
    round_trip = commands.index("alembic downgrade -1")
    assert "alembic upgrade head" in commands[round_trip:], "downgrade -1 must be followed by upgrade head"


def _head_check(alembic_dir: Path) -> subprocess.CompletedProcess:
    env = {**os.environ, "PYTHONPATH": str(BACKEND)}
    return subprocess.run(["bash", str(HEAD_CHECK)], cwd=alembic_dir, env=env, capture_output=True, text=True,
                          timeout=120)


def test_single_head_check_passes_on_current_migrations():
    result = _head_check(BACKEND)
    assert result.returncode == 0, result.stdout + result.stderr


def test_single_head_check_fails_when_a_second_head_is_added(tmp_path: Path):
    copy = tmp_path / "backend"
    copy.mkdir()
    shutil.copy(BACKEND / "alembic.ini", copy / "alembic.ini")
    shutil.copytree(BACKEND / "alembic", copy / "alembic", ignore=shutil.ignore_patterns("__pycache__"))
    script = ScriptDirectory.from_config(Config(str(copy / "alembic.ini")))
    head = script.get_revision(script.get_current_head())
    # A second migration branching from the same parent as the current head: two heads.
    (copy / "alembic" / "versions" / "zz_a37_second_head.py").write_text(
        f'revision = "a37_second_head"\ndown_revision = "{head.down_revision}"\nbranch_labels = None\n'
        "depends_on = None\n\n\ndef upgrade():\n    pass\n\n\ndef downgrade():\n    pass\n"
    )
    result = _head_check(copy)
    assert result.returncode != 0
    assert "2" in result.stdout + result.stderr


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash is required to run the CI head check")
def test_head_check_script_is_executable():
    assert os.access(HEAD_CHECK, os.X_OK)
