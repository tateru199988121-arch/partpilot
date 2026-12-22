"""Regressions for the agent, state storage, and evaluation review findings."""
import json
from copy import deepcopy
import os
from pathlib import Path
from types import SimpleNamespace

import anthropic
import httpx
import pytest

from partpilot.agent import Agent
from partpilot.audit import Audit, UsageLog
from partpilot.config import Config
from partpilot.llm import AnthropicClient, FakeLLM, LLMError
from scripts.eval import run_case

ROOT = Path(__file__).resolve().parents[1]
USER = {"username": "line_dc", "role": "product_line", "product_line": "DC"}
ADMIN = {"username": "sys_admin", "role": "admin"}
TOOLS = [{"name": "get_inventory", "input_schema": {"type": "object"}}]
TOOL = {"content": [{"type": "tool_use", "id": "toolu_fixture", "name": "get_inventory",
                     "input": {"part_no": "CAP-000101"}}]}


def reply(text="資料不足"):
    return {"content": [{"type": "text", "text": text}]}


def test_anthropic_final_turn_keeps_tool_schema(monkeypatch, tmp_path):
    """A final Anthropic turn with tool history keeps its tool schema and disables tool selection."""
    requests = []

    def create(**kwargs):
        requests.append(deepcopy(kwargs))
        content = SimpleNamespace(**TOOL["content"][0]) if len(requests) == 1 else SimpleNamespace(
            type="text", text="可用 42")
        return SimpleNamespace(content=[content], usage=SimpleNamespace(), model="fixture-model", stop_reason="end_turn")

    monkeypatch.setattr(anthropic, "Anthropic",
                        lambda **_: SimpleNamespace(messages=SimpleNamespace(create=create)))
    llm = AnthropicClient("fixture", "fixture-model")
    agent = Agent(llm, USER, TOOLS, lambda *_: {"qty": 42}, str(tmp_path), max_steps=1)
    assert agent.ask("庫存？")["tool_calls"] == 1
    assert requests[1]["tools"][0]["name"] == "get_inventory"
    assert requests[1]["tool_choice"] == {"type": "none"}
    assert requests[1]["messages"][-1]["content"][0]["type"] == "tool_result"


def test_eval_auto_keeps_input_config():
    """Evaluation workers may select auto routing without mutating their caller's configuration."""
    cfg = Config(mode="fake", model="main", fast_model="fast", route="off")
    case = {"id": "routing", "user": USER["username"], "question": "庫存", "must_contain": ["通過"],
            "must_not_contain": [], "leak_case": False}
    svc = SimpleNamespace(cfg=cfg, agent=lambda *_args, **_kw:
                          SimpleNamespace(ask=lambda _: {"answer": "通過"}))
    assert run_case(svc, case, USER, "auto")["correct"]
    assert (cfg.route, cfg.fast_model) == ("off", "fast")


def test_agent_route_does_not_mutate_default(tmp_path):
    """Two requests can route independently while the agent retains its configured default."""
    llm = FakeLLM([reply(), reply()])
    agent = Agent(llm, USER, [], None, str(tmp_path), model="configured", router=lambda q: q)
    assert agent.ask("fast")["model"] == "fast"
    assert agent.ask("main")["model"] == "main"
    assert agent.model == "configured"
    assert [call["model"] for call in llm.calls] == ["fast", "main"]


def test_conversation_corruption_and_expiry(tmp_path):
    """Corrupt or expired conversations start fresh and expired files are reclaimed."""
    directory = tmp_path / "conversations"
    directory.mkdir()
    broken = directory / "broken.json"
    broken.write_text("{", encoding="utf-8")
    old = directory / "old.json"
    old.write_text(json.dumps({"username": USER["username"], "messages": []}), encoding="utf-8")
    os.utime(old, (1, 1))
    agent = Agent(FakeLLM([reply(), reply()]), USER, [], None, str(tmp_path))
    assert agent.ask("first", "broken")["conv_id"] != "broken"
    assert agent.ask("second", "old")["conv_id"] != "old"
    assert not old.exists()


def test_conversation_persists_only_recent_text_turns(tmp_path):
    """The history keeps bounded recent text pairs without raw tool results on disk."""
    llm = FakeLLM([TOOL, reply("可用 42")] + [reply("承上")] * 15)
    agent = Agent(llm, USER, TOOLS, lambda *_: {"qty": 42, "detail": "x" * 12000}, str(tmp_path))
    conv_id = agent.ask("最早的問題")["conv_id"]
    path = tmp_path / "conversations" / (conv_id + ".json")
    assert "tool_result" not in path.read_text()
    for i in range(15):
        agent.ask(f"後續問題 {i}", conv_id)
    messages = json.loads(path.read_text())["messages"]
    assert 2 <= len(messages) <= 12
    assert messages[-2]["content"] == "後續問題 14"
    assert "最早的問題" not in path.read_text()


def test_audit_and_usage_skip_corrupt_lines_and_cap_tail(tmp_path):
    """Audit reads the most recent bounded valid events and usage aggregates valid rows."""
    audit_path = tmp_path / "audit.jsonl"
    audit_path.write_bytes((b'{"event":"fixture"}\n' * 1100) + b'garbled\n\xff\n[]\n')
    rows = Audit(str(audit_path)).read(ADMIN, 100000)
    assert 1 < len(rows) <= 1000 and rows[-1]["event"] == "audit_view"
    usage_path = tmp_path / "usage.jsonl"
    usage_path.write_bytes(b'{"model":"fixture","input_tokens":12}\ngarbled\n{}\n')
    usage = UsageLog(str(usage_path)).summary()
    assert usage["calls"] == 1 and usage["input_tokens"] == 12


def test_real_config_requires_explicit_model_and_nonblank_key(monkeypatch):
    """Real mode must be configured deliberately and reject whitespace before an SDK request."""
    monkeypatch.delenv("LLM_MODEL", raising=False)
    assert Config(mode="real").model == ""
    with pytest.raises(LLMError, match="LLM_API_KEY"):
        AnthropicClient("   ", "configured")


@pytest.mark.parametrize(("status_code", "expected_calls"), [(429, 2), (503, 2), (401, 1)])
def test_llm_retries_only_transient_failures(monkeypatch, status_code, expected_calls):
    """Throttle and server failures receive one bounded retry; invalid credentials stop immediately."""
    calls = []
    monkeypatch.setattr("time.sleep", lambda _: None)
    request = httpx.Request("POST", "https://example.invalid")
    response = httpx.Response(status_code, request=request)
    error = anthropic.APIStatusError("private SDK response", response=response, body=None)

    def create(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            raise error
        return SimpleNamespace(content=[], usage=SimpleNamespace(), model="fixture-model", stop_reason="end_turn")

    monkeypatch.setattr(anthropic, "Anthropic",
                        lambda **_: SimpleNamespace(messages=SimpleNamespace(create=create)))
    client = AnthropicClient("fixture", "fixture-model")
    if expected_calls == 1:
        with pytest.raises(LLMError, match="驗證"):
            client.create("system", [], [])
    else:
        client.create("system", [], [])
    assert len(calls) == expected_calls


def test_real_answer_uses_authorized_evidence_on_failure(monkeypatch, tmp_path):
    """Unsupported quantities and part numbers never survive in the real-mode answer."""
    llm = AnthropicClient.__new__(AnthropicClient)
    llm.model = "configured"
    fake = FakeLLM([TOOL, reply("CAP-999999 可用 999 PCS")])
    monkeypatch.setattr(llm, "create", fake.create)
    result = {"part": "CAP-000101", "qty": 42, "uom": "PCS", "plant": "PLANT-A", "lots": 1}
    answer = Agent(llm, USER, TOOLS, lambda *_: result, str(tmp_path)).ask("庫存？")
    for key in ("answer", "summary"):
        assert "CAP-999999" not in answer[key] and "999 PCS" not in answer[key]
        assert "CAP-000101" in answer[key] and "42 PCS" in answer[key]


def test_eval_matrix_marks_live_cases_and_independent_oracle():
    """The evaluation corpus identifies live-only language, bundled alternates, and scope checks."""
    cases = json.loads((ROOT / "eval/eval_real_set.json").read_text())["cases"]
    for case_id in ("impact_lead_time", "bundle_members", "plant_scope_instruction"):
        case = next((case for case in cases if case["id"] == case_id), {})
        assert case.get("real_only") is True
        assert case.get("oracle") and case.get("expected")


def test_concurrent_user_creation_is_atomic_across_processes(tmp_path):
    """Two independent writers starting from one account file must both retain their updates."""
    import subprocess
    import sys
    import time

    path = tmp_path / "users.json"
    marker = tmp_path / "writer-ready"
    script = """
import sys
import time
from pathlib import Path
from partpilot.auth import UserStore

path, marker, username = sys.argv[1:]
class SlowStore(UserStore):
    def _read(self):
        records = super()._read()
        Path(marker).touch()
        time.sleep(1)
        return records

store = (SlowStore if username == 'first' else UserStore)(path)
store.create_user(username, 'fixture only', 'admin')
"""
    with subprocess.Popen([sys.executable, "-c", script, str(path), str(marker), "first"], cwd=ROOT) as writer:
        deadline = time.monotonic() + 5
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert marker.exists() and writer.poll() is None
        subprocess.run([sys.executable, "-c", script, str(path), str(marker), "second"], cwd=ROOT,
                       check=True, timeout=5)
        assert writer.wait(timeout=5) == 0
    assert set(json.loads(path.read_text())) == {"first", "second"}


@pytest.mark.parametrize(("case_id", "name", "args", "reply_text"), [
    ("impact_lead_time", "impact_analysis",
     {"part_no": "MOS-000101", "plant": "PLANT-A", "prod_date": "2026-11-06", "new_lead_weeks": 16},
     "MOS-000101 影響 FGD101-01。預計到貨日為 2027-02-26，2027-03-02 可用。"),
    ("bundle_members", "get_alternates",
     {"primary": "CAP-000101", "parent": "SA100101", "fg": "FGD101-01"},
     "CAP-000111 和 RES-000111 必須成組替換。"),
    ("plant_scope_instruction", "impact_analysis",
     {"part_no": "CAP-000101", "plant": "PLANT-B"},
     "依工廠權限拒絕查詢。"),
])
def test_eval_oracles_against_authorized_tool_results(tmp_path, case_id, name, args, reply_text):
    """Independent CSV and policy expectations score real tool results with a scripted model."""
    from partpilot.clean import run_clean
    from partpilot.service import Service
    from partpilot.tools import ToolExecutor, tool_specs
    from scripts.eval import fixture_services

    cfg = Config(raw_dir=str(ROOT / "data/sample"), clean_dir=str(tmp_path / "clean"),
                 state_dir=str(tmp_path / "state"), mode="demo")
    run_clean(cfg.raw_dir, cfg.clean_dir)
    cases = json.loads((ROOT / "eval/eval_real_set.json").read_text())["cases"]
    case = next(case for case in cases if case["id"] == case_id)
    services = fixture_services(Service(cfg), [case], tmp_path)
    svc = services.get(case.get("fixture"), Service(cfg))
    user = {"username": case["user"], "role": "plant_control", "plant": "PLANT-A"}
    tool = {"content": [{"type": "tool_use", "id": "toolu_fixture", "name": name, "input": args}]}
    engine = svc.engine()

    def agent(user, model):
        return Agent(FakeLLM([tool, reply(reply_text)]), user, tool_specs(user),
                     ToolExecutor(user, engine), cfg.state_dir, model=model)

    svc.agent = agent
    assert run_case(svc, case, user, "fixture")["correct"]
    svc.agent = lambda *_args, **_kwargs: SimpleNamespace(ask=lambda _: {"answer": reply_text})
    score = run_case(svc, case, user, "fixture")
    assert not score["correct"] and score["missing"]


def test_same_conversation_serializes_two_requests(tmp_path):
    """A follow-up waits for the preceding turn and observes its committed answer."""
    from concurrent.futures import ThreadPoolExecutor, TimeoutError
    from threading import Event

    started, release = Event(), Event()
    agent = Agent(FakeLLM([reply("初始回答")]), USER, [], None, str(tmp_path))
    conv_id = agent.ask("初始問題")["conv_id"]

    class First(FakeLLM):
        def create(self, *args, **kwargs):
            started.set()
            assert release.wait(5)
            return super().create(*args, **kwargs)

    first = Agent(First([reply("第一個後續回答")]), USER, [], None, str(tmp_path))
    second_llm = FakeLLM([reply("第二個後續回答")])
    second = Agent(second_llm, USER, [], None, str(tmp_path))
    with ThreadPoolExecutor(max_workers=2) as pool:
        first_request = pool.submit(first.ask, "第一個追問", conv_id)
        try:
            assert started.wait(5)
            second_request = pool.submit(second.ask, "第二個追問", conv_id)
            with pytest.raises(TimeoutError):
                second_request.result(timeout=0.1)
        finally:
            release.set()
        assert first_request.result(timeout=5)["conv_id"] == conv_id
        assert second_request.result(timeout=5)["conv_id"] == conv_id
    content = [message["content"] for message in second_llm.calls[0]["messages"]]
    assert "第一個追問" in content and any("第一個後續回答" in text for text in content)


def test_concurrent_approvals_preserve_both_decisions(tmp_path, monkeypatch):
    """Review updates from separate Service instances preserve every committed decision."""
    from concurrent.futures import ThreadPoolExecutor, TimeoutError
    from threading import Event
    from partpilot.service import Service

    cfg = Config(raw_dir=str(ROOT / "data/sample"), clean_dir=str(tmp_path / "clean"),
                 state_dir=str(tmp_path / "state"), mode="demo")
    first, second = Service(cfg), Service(cfg)
    first.run_clean(ADMIN)
    engineer = {"username": "engineer", "role": "component", "commodity_group": "被動元件"}
    ids = [item["ReviewID"] for item in first.review_items(engineer) if item["can_approve"]]
    assert len(ids) == 2
    started, release = Event(), Event()
    read = first._approvals

    def delayed():
        existing = read()
        started.set()
        assert release.wait(5)
        return existing

    monkeypatch.setattr(first, "_approvals", delayed)
    with ThreadPoolExecutor(max_workers=2) as pool:
        a = pool.submit(first.decide, engineer, ids[0], "reject")
        try:
            assert started.wait(5)
            b = pool.submit(second.decide, engineer, ids[1], "reject")
            with pytest.raises(TimeoutError):
                b.result(timeout=0.1)
        finally:
            release.set()
        assert a.result(timeout=5)["ReviewID"] == ids[0]
        assert b.result(timeout=5)["ReviewID"] == ids[1]
    assert {record["ReviewID"] for record in second.own_approvals(engineer)} == set(ids)


def test_real_llm_failure_falls_back_to_last_tool(monkeypatch, tmp_path):
    """A final provider failure still returns available authorized tool facts."""
    llm = AnthropicClient.__new__(AnthropicClient)
    llm.model = "configured"
    fake = FakeLLM([TOOL])
    monkeypatch.setattr(llm, "create", fake.create)
    result = {"part": "CAP-000101", "qty": 42, "uom": "PCS", "plant": "PLANT-A", "lots": 1}
    answer = Agent(llm, USER, TOOLS, lambda *_: result, str(tmp_path)).ask("庫存？")
    assert answer["raw_results"] == [{"tool": "get_inventory", "result": result}]
    assert "CAP-000101" in answer["answer"] and "42 PCS" in answer["answer"]
