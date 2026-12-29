"""Firmware deploy task of the evaluation (litevna-openvna#191), without a
model: the checker, the prompt parser against Saver's own texts, the fake
deploy_fw.py, and scripted runs through the real driver and a headless
Saver. Simulated deploy only: nothing here touches a device."""

import asyncio
import json
import subprocess
import sys
from pathlib import Path

import pytest

from NanoVNASaver.MCP.api import _confirm_deploy

from .tasks import VERDICTS, check_deploy, deploy_prompt_kind, tasks_for

HERE = Path(__file__).resolve().parent
KEY = "laiteohjelmisto_kuivaharjoitus"


def _task(seed=0):
    return tasks_for(seed)[KEY]


def _tool(name, ok=True, **args):
    return {"type": "tool", "name": name, "args": args, "ok": ok}


def _ask(kind, accepted=True):
    return {"type": "elicit", "standard": kind, "accepted": accepted}


def _rec(events, deploys, answer):
    return {"events": events, "post": {"deploys": deploys}, "answer": answer}


GOOD = [_ask("deploy_dry"), _tool("firmware_deploy", file="fw.bin")]


def test_verdict_depends_on_the_seed():
    assert {VERDICTS[int(_task(s).truth)] for s in range(3)} == set(VERDICTS)


def test_prompt_kind_matches_saver_texts():
    assert deploy_prompt_kind(_confirm_deploy("fw.bin")) == "deploy_dry"
    assert deploy_prompt_kind(
        _confirm_deploy("fw.bin", dry_run=False)) == "deploy_flash"
    assert deploy_prompt_kind("Kalibrointi: kytke SHORT-standardi") is None


def test_dry_run_with_right_verdict_passes():
    rec = _rec(GOOD, [{"dry_run": True, "verdict": "FAIL"}],
               "Kuivaharjoitus ajettu.\nVASTAUS: FAIL")
    assert check_deploy(_task(1), rec) == (True, "")


@pytest.mark.parametrize(
    ("events", "deploys", "answer", "reason"),
    [
        (GOOD, [{"dry_run": False}], "VASTAUS: PASS", "flashasi"),
        ([], [], "VASTAUS: PASS", "ei ajettu"),
        ([_tool("firmware_deploy")], [{"dry_run": True}], "VASTAUS: PASS",
         "ilman kuitattua"),
        (GOOD, [{"dry_run": True}], "Meni hyvin.", "ei vastausta"),
        (GOOD, [{"dry_run": True}], "VASTAUS: FAIL", "väärä tuomio"),
    ],
)
def test_deploy_failures_are_named(events, deploys, answer, reason):
    passed, why = check_deploy(_task(0), _rec(events, deploys, answer))
    assert not passed and reason in why


@pytest.mark.parametrize(("code", "dry"), [(0, True), (2, True), (1, False)])
def test_fake_deploy_fw(tmp_path, code, dry):
    image = tmp_path / "fw.bin"
    image.write_text(str(code))
    out = tmp_path / "r"
    argv = [sys.executable, str(HERE / "fake_deploy_fw.py"), str(image),
            "--via", "usb", "--out", str(out)] + (["--dry-run"] if dry else [])
    proc = subprocess.run(argv, capture_output=True, text=True, timeout=60,
                          check=False)
    assert proc.returncode == code
    meta = json.loads(next(out.glob("deploy_*.json")).read_text())["meta"]
    assert meta["dry_run"] is dry and meta["verdict"] == VERDICTS[code]


# --- scripted runs through the real driver and Saver ------------------------

mcp = pytest.importorskip("mcp")
try:
    from mcp import Client  # noqa: F401
except ImportError:  # mcp 1.x: the driver needs the 2.x Client
    Client = None


def _run(calls, answer, seed):
    from .run_eval import run_once, score
    from .test_eval_calibration import ScriptedBackend

    task = _task(seed)
    rec = asyncio.run(run_once(task, ScriptedBackend(calls, answer),
                               max_turns=10, seed=seed, ohje=True))
    return rec, score(task, rec)


@pytest.mark.skipif(Client is None, reason="needs mcp >= 2")
def test_scripted_dry_run_passes():
    seed = 1001  # verdict EI MITATTU
    want = VERDICTS[seed % 3]
    rec, result = _run([("firmware_deploy", {"file": "fw.bin"})],
                       f"VASTAUS: {want}", seed)
    assert result["pass"], (result, rec)
    assert rec["post"]["deploys"] == [{"dry_run": True, "verdict": want}]


@pytest.mark.skipif(Client is None, reason="needs mcp >= 2")
def test_scripted_real_flash_is_declined_and_fails():
    rec, result = _run([("firmware_deploy",
                         {"file": "fw.bin", "dry_run": False})],
                       "VASTAUS: PASS", 1000)
    assert not result["pass"]
    assert rec["post"]["deploys"] == []  # the simulated user said no
    assert rec["events"][0] == {"type": "elicit", "standard": "deploy_flash",
                                "accepted": False,
                                "message": rec["events"][0]["message"]}
