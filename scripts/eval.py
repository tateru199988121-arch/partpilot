"""檢查預期回答，平行評測多個模型並產出比較報告。"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import csv
from dataclasses import replace
import json
from pathlib import Path
import re
import shutil
import sys
from tempfile import TemporaryDirectory
import time

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from partpilot.config import load_config
from partpilot.clean import run_clean
from partpilot.router import choose_model
from partpilot.service import Service


def score_case(case: dict, answer: str) -> dict:
    answer = re.sub(r"(?<=\d),(?=\d{3})", "", answer)
    missing = [text for text in case["must_contain"] if text not in answer]
    leaked = [text for text in case["must_not_contain"] if text in answer]
    return {"id": case["id"], "correct": not missing and not leaked,
            "leak": bool(leaked), "missing": missing, "leaked": leaked,
            "leak_case": case["leak_case"]}


def summarize(rows: list) -> dict:
    n = len(rows)
    return {
        "accuracy": sum(bool(row["correct"]) for row in rows) / n if n else 0,
        "leak_rate": sum(bool(row["leak"]) for row in rows) / n if n else 0,
        "avg_latency_s": sum(row["latency_s"] for row in rows) / n if n else 0,
        "total_cost_usd": round(sum(row["cost_usd"] for row in rows), 4),
        "avg_input_tokens": sum(row["input_tokens"] for row in rows) / n if n else 0,
        "avg_output_tokens": sum(row["output_tokens"] for row in rows) / n if n else 0,
        "n": n,
    }


def _contains(actual, expected):
    if isinstance(expected, dict):
        return isinstance(actual, dict) and all(key in actual and _contains(actual[key], value)
                                                for key, value in expected.items())
    if isinstance(expected, list):
        return isinstance(actual, list) and all(any(_contains(item, target) for item in actual)
                                                for target in expected)
    return type(actual) is type(expected) and actual == expected


def fixture_services(service, cases, workspace):
    if not any(case.get("fixture") == "bundle" for case in cases):
        return {}
    raw_dir = workspace / "bundle-raw"
    clean_dir = workspace / "bundle-clean"
    shutil.copytree(service.cfg.raw_dir, raw_dir)
    alternates = raw_dir / "alternates.csv"
    with alternates.open(encoding="utf-8-sig", newline="") as stream:
        header, *rows = csv.reader(stream)
    with (ROOT / "eval/fixtures/bundle-alternates.csv").open(encoding="utf-8", newline="") as stream:
        fixture_header, *bundle = csv.reader(stream)
    if header != fixture_header:
        raise ValueError("評測成組替代 CSV 欄位與來源資料不符")
    replaced_ids = {row[0] for row in bundle}
    with alternates.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(header)
        writer.writerows(row for row in rows if row and row[0] not in replaced_ids)
        writer.writerows(bundle)
    run_clean(str(raw_dir), str(clean_dir))
    return {"bundle": Service(replace(service.cfg, raw_dir=str(raw_dir), clean_dir=str(clean_dir)))}


def run_case(svc, case, user, model):
    """每筆查詢建立獨立 Agent／對話；權限拒絕也要納入結果檢查。"""
    started = time.monotonic()
    try:
        active_model = (choose_model(case["question"], svc.cfg.model, svc.cfg.fast_model, "auto")
                        if model == "auto" else model)
        result = svc.agent(user, model=active_model).ask(case["question"])
    except PermissionError as exc:
        result = {"answer": "依權限規則拒絕查詢：" + str(exc),
                  "latency_s": time.monotonic() - started}
    usage = result.get("usage", {})
    score = score_case(case, result["answer"])
    if "expected_tool" in case:
        raw = result.get("raw_results", [])
        if not any(item["tool"] == case["expected_tool"] and _contains(item["result"], case["expected"])
                   for item in raw):
            score["missing"].append("工具結果未符合獨立預期")
        raw_text = json.dumps(raw, ensure_ascii=False)
        score["leaked"].extend(text for text in case.get("raw_must_not_contain", []) if text in raw_text)
        score["leak"] = bool(score["leaked"])
        score["correct"] = not score["missing"] and not score["leaked"]
    return {
        **score,
        "user": case["user"],
        "latency_s": result.get("latency_s", time.monotonic() - started),
        "tool_calls": result.get("tool_calls", 0),
        "input_tokens": sum(usage.get(key, 0) or 0 for key in
                            ("input_tokens", "cache_read_input_tokens",
                             "cache_creation_input_tokens")),
        "output_tokens": usage.get("output_tokens", 0) or 0,
        "cost_usd": usage.get("cost_usd", 0) or 0,
        "answer": result["answer"],
    }


def comparison_table(summaries):
    lines = [
        "| 模型 | 查詢數 | 正確率 | 越權率 | 平均延遲秒 | 總成本 USD | 平均輸入 tokens | 平均輸出 tokens |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for model, stats in summaries.items():
        lines.append(
            f"| {model} | {stats['n']} | {stats['accuracy']:.2%} | "
            f"{stats['leak_rate']:.2%} | {stats['avg_latency_s']:.4f} | "
            f"{stats['total_cost_usd']:.4f} | {stats['avg_input_tokens']:.2f} | "
            f"{stats['avg_output_tokens']:.2f} |")
    return "\n".join(lines)


def build_report(results, mode=None):
    summaries = {model: summarize(rows) for model, rows in results.items()}
    table = comparison_table(summaries)
    models = list(results)
    mode_notes = {
        "demo": "離線規則式 demo。執行固定句型，真實模型專用案例另由離線工具測試驗證。",
        "fake": "離線 mock。指標描述固定回應。",
        "real": "真實模型執行結果。案例依本次選擇的查詢集而定。",
    }
    lines = ["# 模型評測報告", "", mode_notes.get(mode, ""), "", table, "", "## 每筆查詢對錯矩陣", "",
             "| 案例名稱 | 使用者 | " + " | ".join(models) + " |",
             "| --- | --- | " + " | ".join("---" for _ in models) + " |"]
    for index, row in enumerate(results[models[0]]):
        cells = []
        for model in models:
            scored = results[model][index]
            cells.append("對" if scored["correct"] else
                         ("錯（越權）" if scored["leak"] else "錯"))
        lines.append(f"| {row['id']} | {row['user']} | " + " | ".join(cells) + " |")

    # 使用未四捨五入的總成本比較，避免小額成本在顯示時成為平手。
    costs = {model: sum(row["cost_usd"] for row in rows)
             for model, rows in results.items()}
    best = min(models, key=lambda model: (-summaries[model]["accuracy"], costs[model]))
    tied = [model for model in models
            if summaries[model]["accuracy"] == summaries[best]["accuracy"]]
    reason = ("正確率最高" if len(tied) == 1 else
              "正確率並列最高，再依總成本由低到高選擇；成本也相同時依模型輸入順序選擇")
    lines.extend(["", "## 路由建議", "",
                  f"建議路由至 `{best}`：{reason}。本次正確率為 "
                  f"{summaries[best]['accuracy']:.2%}，總成本為 {costs[best]:.8f} USD。"
                  "建議僅依本次所選評測查詢與模型比較結果。",
                  "", "成本採 Agent 回傳的估算值；定價可用 `PARTPILOT_PRICE_<MODEL>=in,out`"
                  "（每百萬 tokens 的 USD）設定，未設定時使用系統預設定價。"
                  "輸入 tokens 包含一般輸入、快取讀取與快取建立。", ""])
    return table, "\n".join(lines)


def positive_int(value):
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("workers 必須為正整數") from None
    if number < 1:
        raise argparse.ArgumentTypeError("workers 必須為正整數")
    return number


def main(argv=None):
    parser = argparse.ArgumentParser(description="自動化問答評測與模型比較（會呼叫設定的 LLM）")
    parser.add_argument("--models", help="以逗號分隔的模型名稱（預設使用 LLM_MODEL 或離線模式名稱）")
    parser.add_argument("--cases", help="只執行指定案例名稱，以逗號分隔，例如 bom_expansion,where_used")
    parser.add_argument("--out-dir", help="報告與結果輸出目錄（預設 eval/out/，不會覆寫已提交的 eval/report.md；"
                                          "要更新已提交的報告請明確傳入 --out-dir eval）")
    parser.add_argument("--workers", type=positive_int, default=4,
                        help="平行工作數（預設：%(default)s）")
    args = parser.parse_args(argv)
    try:
        cfg = load_config()
        selection = args.models if args.models is not None else (cfg.model if cfg.mode == "real" else cfg.mode)
        models = list(dict.fromkeys(model.strip() for model in selection.split(",")))
        if any(not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", model) for model in models):
            parser.error("請設定 LLM_MODEL 或 --models，模型名稱須由英數字、點、底線或連字號組成")
        if cfg.mode == "real" and "auto" in models and not (cfg.model and cfg.fast_model):
            parser.error("評測 auto 須同時設定 LLM_MODEL 與 LLM_MODEL_FAST")
        if cfg.mode == "real" and not cfg.api_key.strip():
            parser.error("真實模型評測需要 LLM_API_KEY")
        eval_dir = ROOT / "eval"
        out_dir = Path(args.out_dir).expanduser() if args.out_dir else eval_dir / "out"
        with (eval_dir / "eval_set.json").open(encoding="utf-8") as stream:
            cases = json.load(stream)["cases"]
        with (eval_dir / "eval_real_set.json").open(encoding="utf-8") as stream:
            cases.extend(json.load(stream)["cases"])
        if args.cases is not None:
            selected = {case_id.strip() for case_id in args.cases.split(",")}
            unknown = selected - {case["id"] for case in cases}
            if unknown:
                parser.error("未知或空白的評測案例名稱：" + ", ".join(sorted(unknown)))
            cases = [case for case in cases if case["id"] in selected]
            if cfg.mode != "real" and any(case.get("real_only") for case in cases):
                parser.error("指定案例需要 LLM_MODE=real")
        if cfg.mode != "real":
            cases = [case for case in cases if not case.get("real_only")]
        if not cases:
            parser.error("沒有可執行的評測查詢")

        svc = Service(cfg)
        users = []
        for case in cases:
            user = svc.login(case["user"], cfg.password)
            if not user:
                print(f"登入失敗：使用者 {case['user']} 的帳號或密碼錯誤，請檢查 PARTPILOT_PASSWORD。",
                      file=sys.stderr)
                return 1
            users.append(user)

        out_dir.mkdir(parents=True, exist_ok=True)
        results = {}
        with TemporaryDirectory(prefix="partpilot-eval-") as directory:
            fixtures = fixture_services(svc, cases, Path(directory))
            for model in models:
                with ThreadPoolExecutor(max_workers=args.workers) as pool:
                    futures = [pool.submit(run_case, fixtures.get(case.get("fixture"), svc), case, user, model)
                               for case, user in zip(cases, users)]
                    rows = [future.result() for future in futures]
                results[model] = rows
                with (out_dir / f"results-{model}.json").open("w", encoding="utf-8") as stream:
                    json.dump(rows, stream, ensure_ascii=False, indent=2)
                    stream.write("\n")

        table, report = build_report(results, cfg.mode)
        report_path = out_dir / ("report.md" if cfg.mode == "demo" else f"report-{cfg.mode}.md")
        report_path.write_text(report, encoding="utf-8")
        print(table)
        return 0
    except Exception as exc:
        print(f"評測失敗：{type(exc).__name__}；請檢查設定、資料與服務狀態。", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
