"""Runs qa_check.py on the example list with live domain checks turned off."""
import json
import shutil
import subprocess
import sys

import pytest

from conftest import EXAMPLES, QA


def run_qa(tmp_path, env, *extra):
    for f in ("sample_leads.csv", "do_not_contact.txt", "parent_map.csv"):
        shutil.copy(EXAMPLES / f, tmp_path / f)
    cmd = [sys.executable, str(QA), "sample_leads.csv", "--blocklist", "do_not_contact.txt", "--no-domains", *extra]
    out = subprocess.run(cmd, cwd=tmp_path, env=env, capture_output=True, text=True, encoding="utf-8", check=True).stdout
    return json.loads(out[out.index("{"):])


@pytest.fixture
def first_pass(tmp_path, offline_env):
    return run_qa(tmp_path, offline_env)


@pytest.mark.parametrize("flag", ["DUPLICATE", "BLOCKLIST", "NAME_PREFIX", "EMAIL_ROLE", "EMAIL_FREE",
                                  "P_PLACEHOLDER", "P_AI_ARTIFACT", "OVER_CAP"])
def test_planted_issues_are_flagged(first_pass, flag):
    assert first_pass["flags"].get(flag), f"{flag} not flagged"


def test_first_pass_counts(first_pass):
    assert first_pass["rows"] == 15
    assert first_pass["list_type"] == "contacts"
    assert first_pass["open_questions"] == 7  # 4 over-cap + placeholder + role inbox + gmail/AI text


def test_decisions_and_parent_map_close_every_question(tmp_path, offline_env):
    run_qa(tmp_path, offline_env)
    shutil.copy(EXAMPLES / "decisions.example.csv", tmp_path / "sample_leads_decisions.csv")
    res = run_qa(tmp_path, offline_env, "--parent-map", "parent_map.csv")
    assert res["open_questions"] == 0
    assert res["decisions_applied"]["drop"] == 4
    assert res["flags"].get("SUBSIDIARY") == 1  # Instagram dropped, Meta kept
