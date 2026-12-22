import importlib.util
import os
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
TLB = REPO / "skills" / "target-list-builder" / "scripts" / "tlb.py"
QA = REPO / "skills" / "lead-list-qa" / "scripts" / "qa_check.py"
EXAMPLES = REPO / "examples"


@pytest.fixture
def offline_env(monkeypatch):
    """No API keys, and no fallback to keys saved in the Windows registry."""
    monkeypatch.delenv("PROSPEO_API_KEY", raising=False)
    monkeypatch.delenv("EXA_API_KEY", raising=False)
    monkeypatch.setenv("TLB_NO_REGISTRY", "1")
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    return env


@pytest.fixture
def tlb(offline_env):
    spec = importlib.util.spec_from_file_location("tlb", TLB)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def run_tlb(tlb, monkeypatch, capsys):
    """Call a tlb.py command in-process and return what it printed."""
    def _run(*args):
        monkeypatch.setattr(sys, "argv", ["tlb.py", *map(str, args)])
        tlb.main()
        return capsys.readouterr().out
    return _run
