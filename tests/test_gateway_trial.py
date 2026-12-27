"""The gateway trial (`gateway_trial.py`) still works with this Berth. No gateway and no Docker."""

import argparse
from pathlib import Path

import gateway_trial as gateway
from gateway_engine import ERRORS, LOADS, SCRIPTS
from serving import run_async
from test_launcher import free_ports


def test_every_case_has_a_name_of_its_own_that_the_engine_and_the_gateway_know() -> None:
    known = {*SCRIPTS, *ERRORS, *LOADS, *gateway.BERTHS_OWN, *gateway.REFUSED_AT_FIRST}
    for groups in (gateway.CASES, gateway.RAISED_CASES):
        cases = [case for group in groups.values() for case in group]
        names = [name for case in cases for name in (case.name, case.fallback) if name]
        assert len(names) == len(set(names))
        assert {gateway.script_of(name) for name in names} <= known
        assert max(map(len, names)) <= 100  # the gateway's limit


@run_async
async def test_a_short_trial_without_a_gateway(tmp_path: Path) -> None:
    options = argparse.Namespace(image=None, short=True, port=free_ports(100), out=tmp_path)
    cases = [
        gateway.Case("answers", behind=gateway.BERTH),
        gateway.Case("too-large", stream=False, behind=gateway.BERTH),
        gateway.Case("cut-middle"),
        gateway.Case("503-retry", stream=False),
        gateway.Case("status-150s", leave_s=0.5),
        gateway.Case("stop-before", stream=False, behind=gateway.BERTH, again_s=0),
        gateway.Case("stop-middle", behind=gateway.BERTH, again_s=0),
        gateway.Case("reserved", behind=gateway.BERTH, again_s=0),
        gateway.Case("new-key", stream=False, behind=gateway.BERTH, again_s=2),
    ]
    table = await gateway.trial(options, {"Some": cases}, tmp_path)
    rows = [line.strip("| ").split(" | ") for line in table.splitlines() if line.startswith("| `")]
    seen = {row[0].strip("`"): (row[2], row[3], row[7], row[8]) for row in rows}
    status, _, how, behind = seen["answers"]
    assert (status, how) == ("200", "the whole answer")
    assert "Berth: answered, 200" in behind
    assert seen["too-large"][0] == "503"
    assert "`model_unavailable`" in seen["too-large"][2]
    assert seen["cut-middle"][2] == "no end after event 1, then cut off"
    assert seen["503-retry"][:2] == ("503", "10")
    assert seen["status-150s"][2] == "client left"
    assert "caller left" in seen["status-150s"][3]
    answered_then = "200, the whole answer"
    assert seen["stop-before"][0] == "400"
    assert "`request_stopped`" in seen["stop-before"][2]
    assert answered_then in seen["stop-before"][2]
    assert "then cut off; stopped at" in seen["stop-middle"][2]
    assert "stopped by hand" in seen["stop-middle"][3]
    assert answered_then in seen["stop-middle"][2]
    assert seen["reserved"][0] == "503"
    assert "`host_reserved`" in seen["reserved"][2]
    assert answered_then in seen["reserved"][2]
    assert seen["new-key"][0] == "401"
    assert answered_then in seen["new-key"][2]
