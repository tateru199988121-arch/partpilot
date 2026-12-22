"""task-06-fix 複審退回項目的回歸測試（先紅後綠）。"""
import json
import secrets
import shutil

import pytest

from partpilot.answers import grounded_answer
from partpilot.audit import Audit
from partpilot.auth import init_users
from partpilot.config import ROOT, Config
from partpilot.service import Service

from test_authz_tools import U, FakeEngine
from partpilot.tools import ToolExecutor

INVENTORY = {"tool": "get_inventory",
             "result": {"part": "CAP-000101", "qty": 140, "uom": "PCS", "plant": "PLANT-A", "lots": 2}}


@pytest.mark.parametrize("answer", [
    "1. CAP-000101 在 PLANT-A 可用 140 PCS。\n2. 共 2 批庫存。",
    "截至 2026年11月6日，CAP-000101 在 PLANT-A 可用 140 PCS。",
    "截至基準日 2026-11-06，CAP-000101 在 PLANT-A 可用 140 PCS。",
    "① CAP-000101 可用 140 PCS\n② 共 2 批",
    "１．CAP-000101 可用 140 PCS\n２．共 2 批",
    "**1.** CAP-000101 可用 140 PCS\n**2.** 共 2 批",
    "### 1. CAP-000101 可用 140 PCS\n### 2. 共 2 批",
    "- 1. CAP-000101 可用 140 PCS",
])
def test_well_formed_answers_are_kept(answer):
    """依需求：正常格式（編號清單、基準日 2026-11-06、小計數詞）不是事實主張，不得被誤判而換成摘要。"""
    assert grounded_answer(answer, [INVENTORY]) == answer


def test_small_count_kept_only_when_in_tool_result():
    """數量一律須有工具依據：結果含 max_buildable=3 時「3 台」保留；不含時是幻覺，須擋。"""
    answer = "FGD010-01 約可支應 3 台成品。"
    with_it = {"tool": "shortage", "result": {"part": "FGD010-01", "max_buildable": 3, "shortages": []}}
    without = {"tool": "shortage", "result": {"part": "FGD010-01", "max_buildable": 5, "shortages": []}}
    assert grounded_answer(answer, [with_it]) == answer
    assert grounded_answer(answer, [without]) != answer
    assert grounded_answer("約可支應 3 台成品。", [INVENTORY]) != "約可支應 3 台成品。"


def test_counts_derivable_from_lists_are_grounded():
    """list 長度（len）可由結果直接導出：2 筆 pos 說「2 筆」保留，說「4 筆」被擋。"""
    row = {"tool": "get_inbound", "result": {"part": "CAP-000101", "qty": 90, "pos": [{"po": "PO1"}, {"po": "PO2"}]}}
    assert grounded_answer("共 2 筆採購單。", [row]) == "共 2 筆採購單。"
    assert grounded_answer("共 4 筆採購單。", [row]) != "共 4 筆採購單。"


@pytest.mark.parametrize("answer", [
    "CAP-000101 在 PLANT-A 可用 999 PCS。",
    "CAP-000101 在 PLANT-A 可用 140 PCS，共 1,500 批。",
    "CAP-000999 在 PLANT-A 可用 140 PCS。",
    "預計 2027-03-05 到貨，可用 140 PCS。",
    "預計 2027年3月5日 到貨，可用 140 PCS。",
    "1. CAP-000101 可用 777 PCS",
])
def test_hallucinated_facts_are_still_blocked(answer):
    """幻覺數字、料號、日期（即使前面有編號或日期格式）仍須被擋，改回工具摘要。"""
    out = grounded_answer(answer, [INVENTORY])
    assert out != answer and "140" in out


def test_fallback_covers_every_tool_result():
    """多工具問題退回摘要時，所有成功工具的結果都要出現，不是只有最後一個。"""
    inbound = {"tool": "get_inbound", "result": {"part": "CAP-000101", "qty": 90, "uom": "PCS",
                                                 "plant": "PLANT-A", "pos": [], "late_pos": []}}
    out = grounded_answer("共有 99999 PCS", [INVENTORY, inbound])
    assert "140" in out and "90" in out






@pytest.mark.parametrize("name,args", [
    ("get_inventory", {"part_no": "CAP-000001", "plant": "PLANT-D"}),
    ("get_inbound", {"part_no": "CAP-000001", "plant": "PLANT-D"}),
    ("shortage", {"part_no": "FGD010-01", "qty": 1, "plant": "PLANT-D"}),
    ("impact_analysis", {"part_no": "CAP-000001", "plant": "PLANT-D"}),
    ("price_stats", {"part_nos": ["CAP-000001"]}),
])
def test_every_tool_denial_writes_denied_audit(tmp_path, name, args):
    """所有工具的權限拒絕都要有 denied 稽核事件（口徑一致），並保留 tool 事件。"""
    audit = Audit(str(tmp_path / "audit.jsonl"))
    result = ToolExecutor(U["PLANT_C"], FakeEngine(), audit)(name, args)
    assert result["error"] == "permission_denied"
    rows = audit.read(U["admin"])
    assert any(r["event"] == "denied" and r["detail"]["name"] == name for r in rows)
    assert any(r["event"] == "tool" and r["detail"]["result"] == "permission_denied" for r in rows)


def test_offline_eval_does_not_overwrite_committed_report(tmp_path, monkeypatch, capsys):
    """離線評測預設寫到 eval/out/，已提交的 report.md 與 results-demo.json 位元組不變。"""
    import scripts.eval as ev
    fake_root = tmp_path / "repo"
    shutil.copytree(ROOT / "eval", fake_root / "eval")
    before = {p.name: p.read_bytes() for p in (fake_root / "eval").iterdir() if p.is_file()}
    password = secrets.token_urlsafe(18)
    cfg = Config(mode="demo", password=password, raw_dir=str(ROOT / "data/sample"),
                 clean_dir=str(tmp_path / "clean"), state_dir=str(tmp_path / "state"))
    init_users(str(tmp_path / "state/users.json"), password)
    Service(cfg).run_clean({"username": "sys_admin", "role": "admin"})
    monkeypatch.setattr(ev, "ROOT", fake_root)
    monkeypatch.setattr(ev, "load_config", lambda: cfg)
    assert ev.main(["--models", "demo"]) == 0
    after = {p.name: p.read_bytes() for p in (fake_root / "eval").iterdir() if p.is_file()}
    assert after == before
    assert (fake_root / "eval/out/report.md").exists() and (fake_root / "eval/out/results-demo.json").exists()
    shutil.rmtree(fake_root / "eval/out")
    assert ev.main(["--models", "demo", "--out-dir", str(tmp_path / "custom")]) == 0
    assert (tmp_path / "custom/report.md").exists()


def test_gitignore_covers_eval_out():
    assert "eval/out/" in (ROOT / ".gitignore").read_text().splitlines()




def test_authz_has_no_dunder_import():
    assert "__import__" not in (ROOT / "partpilot/authz.py").read_text()


def test_adr_exists_with_required_sections():
    text = (ROOT / "docs/adr/0001-設計取捨.md").read_text(encoding="utf-8")
    for key in ("確定性引擎", "工具層權限", "檔案型狀態", "已知限制"):
        assert key in text


def test_static_checks_cover_whole_package_with_narrow_overrides():
    """型別檢查範圍是整個 partpilot/，只有已記錄的 clean 模組逐檔豁免；ruff 至少開 E、F。"""
    import tomllib
    config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert config["tool"]["mypy"]["files"] == ["partpilot"]
    exempt = {m for o in config["tool"]["mypy"]["overrides"] for m in o["module"]}
    assert exempt == {"partpilot.clean"}
    assert {"E", "F"} <= set(config["tool"]["ruff"]["lint"]["select"])


IMPACT = {"tool": "impact_analysis",
          "result": {"part": "MOS-000101", "prod_date": "2026-11-06", "finished_goods": ["FGD101-01"],
                     "supply_by_plant": {"PLANT-A": {"available": 203, "inbound_by_date": 0, "pos_in_time": [],
                                                     "late_pos": [{"PONo": "PO00000041", "ETA": "2026-11-10"}]}},
                     "new_order_eta": "2027-02-26", "new_order_usable_from": "2027-03-02"}}
IMPACT_ARGS = {"part_no": "MOS-000101", "new_lead_weeks": 16, "prod_date": "2026-11-06", "plant": "PLANT-A"}


@pytest.mark.parametrize("answer", [
    "預計 2月26日 到貨，3月2日 起可投入生產",
    "以 2026 年 11 月 6 日下單，交期 16 週，預計 2027-02-26 到貨，FGD101-01 受影響。",
    "以 2026年11月6日下單，交期 16 週，2027年2月26日到貨，2027 年 3 月 2 日起可投入生產。",
])
def test_impact_analysis_answers_are_kept(answer):
    """B1：題目原文「2026 年 11 月 6 日」有空格；無年份日期取結果中同月日的完整日期（2027）；
    new_lead_weeks=16 是工具輸入參數，算依據。"""
    assert grounded_answer(answer, [IMPACT], args=[IMPACT_ARGS]) == answer


@pytest.mark.parametrize("answer", [
    "預計 2月27日 到貨",
    "預計 2026年2月26日 到貨",
    "交期 20 週，預計 2027-02-26 到貨",
    "預計 2027-05-05 到貨",
])
def test_impact_analysis_hallucinations_blocked(answer):
    out = grounded_answer(answer, [IMPACT], args=[IMPACT_ARGS])
    assert out != answer and "2027-02-26" in out


def test_impact_fallback_summary_has_content_and_scores_correct():
    """B1(4)：退回摘要要有實際內容，用 eval 的 score_case 評分不再 missing。"""
    from scripts.eval import score_case
    cases = json.loads((ROOT / "eval/eval_real_set.json").read_text(encoding="utf-8"))["cases"]
    case = next(c for c in cases if c["id"] == "impact_lead_time")
    out = grounded_answer("預計 2027-05-05 到貨", [IMPACT], args=[IMPACT_ARGS])
    row = score_case(case, out)
    assert row["missing"] == [] and row["correct"], out


@pytest.mark.parametrize("name,result,needle", [
    ("bom_children", {"parent": "SA100101", "children": [{"Child": "CAP-000101", "QtyPer": 2.0, "RefDes": "C1"}]}, "CAP-000101"),
    ("get_part", {"PartNo": "MOS-000101", "PartDesc": "Sample RM 057", "UoM": "PCS", "Lifecycle": "Active"}, "MOS-000101"),
    ("price_stats", {"count": 20, "average": 3.7955, "min": 0.23, "max": 7.28}, "3.7955"),
    ("supplier_stats", {"supplier_count": 5, "part_count": 5}, "5"),
])
def test_summarize_has_branch_for_remaining_tools(name, result, needle):
    from partpilot.answers import summarize
    out = summarize(name, result)
    assert needle in out and "詳細資料請查看原始 JSON" not in out.splitlines()[0]
    assert 2 <= len(out.splitlines()) <= 5


def test_question_dates_are_not_general_evidence():
    """S1：問題裡的日期不是任何欄位的通用依據；ETA 是 2026-11-20 時說 2026-12-01 到貨必須被擋，
    但把 2026-12-01 當成查詢／生產日（工具輸入參數）可保留。"""
    row = {"tool": "get_inbound", "result": {"part": "CAP-000101", "qty": 90, "pos": [{"PONo": "PO1", "ETA": "2026-11-20"}]}}
    args = [{"part_no": "CAP-000101", "prod_date": "2026-12-01"}]
    bad = "PO1 預計 2026-12-01 到貨，可用 90 PCS。"
    assert grounded_answer(bad, [row], args=args) != bad
    assert grounded_answer("PO1 預計 2026年12月1日 到貨", [row], args=args) != "PO1 預計 2026年12月1日 到貨"
    ok = "生產日 2026-12-01 前可用 90 PCS，PO1 預計 2026-11-20 到貨。"
    assert grounded_answer(ok, [row], args=args) == ok
    assert grounded_answer("生產日 2026-12-01 前可用 90 PCS。", [row]) != "生產日 2026-12-01 前可用 90 PCS。"


def test_engine_not_exempt_from_mypy_and_clean_error_cap():
    """S4：engine 不再整檔豁免；clean 保留豁免但錯誤數只准下降（上限 45）。"""
    import tempfile
    import tomllib
    from mypy import api
    config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    exempt = {m for o in config["tool"]["mypy"]["overrides"] for m in o["module"]}
    assert exempt == {"partpilot.clean"}
    with tempfile.TemporaryDirectory() as tmp:
        cfg = tmp + "/m.toml"
        open(cfg, "w").write('[tool.mypy]\npython_version = "3.12"\ncheck_untyped_defs = true\n')
        out = api.run(["--config-file", cfg, "--cache-dir", tmp + "/c", str(ROOT / "partpilot/clean.py")])[0]
    errors = [line for line in out.splitlines() if "partpilot/clean.py" in line and ": error:" in line]
    assert len(errors) <= 45


def test_adr_mentions_proxy_limit_and_readme_documents_limits():
    adr = (ROOT / "docs/adr/0001-設計取捨.md").read_text(encoding="utf-8")
    assert "反向代理" in adr and "X-Forwarded-For" in adr
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "每 5 分鐘 20 次" in readme and "PARTPILOT_PORT" in readme
    assert "PARTPILOT_PORT" in (ROOT / "scripts/demo.sh").read_text(encoding="utf-8")


def test_answers_module_has_no_dead_code():
    text = (ROOT / "partpilot/answers.py").read_text(encoding="utf-8")
    assert "_SMALL_COUNT" not in text and text.count("def _claims") == 1
