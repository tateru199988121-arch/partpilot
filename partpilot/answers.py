"""CLI、網頁與離線回答共用的摘要；只使用已授權的工具結果。"""
import json
from decimal import Decimal
import re
import unicodedata

from .clean import BASE_DATE
from .engine import ALT_RULES

_CLAIM = re.compile(
    r"(?:FG[DA]\d{3}-\d{2}|SA\d{6}|[A-Z]{3}-\d{6}|PLANT-[A-Z]|PO\d+|\d{4}-\d{2}-\d{2})"
    r"|(?<![A-Z0-9])[+-]?\d+(?:,\d{3})*(?:\.\d+)?"
)
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_NUMBER = re.compile(r"[+-]?\d+(?:,\d{3})*(?:\.\d+)?")
# 中文日期；年月日之間允許空白（「2026 年 11 月 6 日」）。
_ZH_DATE = re.compile(r"(?:(\d{4})\s*年\s*)?(\d{1,2})\s*月\s*(\d{1,2})\s*日")
# 行首的編號清單序號不是事實主張：1. / ２． / 2、/ (3) / **1.** / ### 1. / - 1.；①～⑳ 先於 NFKC 處理。
_CIRCLED = re.compile(r"^[ \t]*[①-⑳][ \t]*", re.M)
_ORDINAL = re.compile(
    r"^[ \t]*(?:[-*•][ \t]+)?(?:#{1,6}[ \t]*)?(?:\*\*)?(?:\(\d{1,2}\)|\d{1,2}[.、)](?!\d))(?:\*\*)?[ \t]*", re.M)
_CLAUSE_MARK = re.compile(r"[。，；！？]")
_ARRIVAL = re.compile(r"到貨|到達|抵達|ETA|交貨|入庫|送達")
_FREE_TEXT = {"remark", "note", "notes", "partdesc", "description", "message"}


def _normalize(text, known=()):
    """NFKC 正規化、去序號、中文日期轉 ISO，並以 \\x1f 切出子句。

    沒寫年份的日期（「2月26日」）取「已知依據中出現過、月日相符」的完整日期的年份，找不到才用基準日年份。
    """
    text = _CLAUSE_MARK.sub("\x1f", text)
    text = unicodedata.normalize("NFKC", _CIRCLED.sub("", text))
    text = _ORDINAL.sub("", text)

    def zh_date(match):
        year, month, day = match.groups()
        month, day = f"{int(month):02}", f"{int(day):02}"
        if not year:
            years = sorted({date[:4] for date in known if date[5:] == f"{month}-{day}"})
            year = years[0] if years else BASE_DATE[:4]
        return f" {year}-{month}-{day} "

    return _ZH_DATE.sub(zh_date, text)


def _tokens(clause):
    tokens = _CLAIM.findall(clause.upper())
    return {Decimal(token.replace(",", "")) if _NUMBER.fullmatch(token) else token for token in tokens}


def _claims(text, known=()):
    return _tokens(_normalize(text, known))


def _evidence(value):
    if isinstance(value, dict):
        for key, item in value.items():
            if key.lower() not in _FREE_TEXT:
                yield from _claims(key)
                yield from _evidence(item)
    elif isinstance(value, list):
        yield Decimal(len(value))  # 可由結果直接導出的筆數（len）
        for item in value:
            yield from _evidence(item)
    elif type(value) in {int, float}:
        yield Decimal(str(value))
    elif isinstance(value, str):
        yield from _claims(value)


def grounded_answer(answer, raw_results, *, force_fallback=False, args=None):
    """Keep factual tokens traceable to authorized structured results.

    依據 = 工具結果（含其列表長度），加上工具輸入參數 args（與 raw_results 逐筆對應，例如
    new_lead_weeks=16、prod_date）與基準日。只由輸入參數或基準日支持的日期，不得被說成「到貨」類事實，
    到貨日必須來自工具結果。使用者問題中的日期不是通用依據。
    """
    pairs = [(row, (args[i] if args and i < len(args) else None) or {}) for i, row in enumerate(raw_results)]
    successful = [row for row, _ in pairs if not row["result"].get("error")]
    from_results = {token for row in successful for token in _evidence(row["result"])}
    from_inputs = {token for row, given in pairs if not row["result"].get("error") for token in _evidence(given)}
    from_inputs.add(BASE_DATE)
    known = {token for token in from_results | from_inputs if isinstance(token, str) and _DATE.fullmatch(token)}
    matching = True
    for clause in _normalize(answer, known).replace("\x1f", "\n").replace(";", "\n").splitlines():
        arrival = bool(_ARRIVAL.search(clause.upper()))
        for token in _tokens(clause):
            allowed = from_results if arrival and isinstance(token, str) and _DATE.fullmatch(token) \
                else from_results | from_inputs
            if token not in allowed:
                matching = False
    if matching and not force_fallback and (successful or not raw_results):
        return answer
    rows = successful or raw_results
    if len(rows) > 1:
        # 多個工具：每個工具各取一行重點，不能只回最後一個而丟掉其他結果。
        heads = [summarize(row["tool"], row["result"]).splitlines()[0] for row in rows]
        return "\n".join(heads + ["請查看已授權的原始工具結果。"])
    if rows:
        last = rows[-1]
        return summarize(last["tool"], last["result"], "請查看已授權的原始工具結果。")
    return answer if force_fallback and matching else "目前缺少可驗證的工具結果，請縮小範圍後再試。"


def _reason(text):
    key, _, detail = text.partition(" ")
    return ALT_RULES.get(key, key) + ("：" + detail if detail else "")


def summary_text(answer, fallback="已完成授權範圍內的查詢。"):
    """讓模型摘要與離線摘要共用相同呈現，JSON 由介面另行顯示。"""
    text = answer.split("原始 JSON：", 1)[0].split("```", 1)[0].split("\n{", 1)[0].strip()
    if text.startswith(("{", "[")):
        text = ""
    lines = [line.strip() for line in (text or fallback).splitlines() if line.strip()]
    if len(lines) > 5:
        lines = lines[:4] + [" ".join(lines[4:])]
    if len(lines) == 1:
        lines.append("詳細資料請查看原始 JSON。")
    return "\n".join(lines)


def summarize(name, result, fallback=""):
    """產生二至五行中文摘要，完整明細由原始 JSON 保留。"""
    if result.get("error"):
        return "查詢拒絕：" + str(result.get("message", result["error"])) + "\n請依權限或輸入限制調整查詢。"
    part = result.get("part", result.get("primary", ""))
    lines = []
    if name == "shortage" and "max_buildable" in result:
        lines.append(f"{result.get('plant')} 做 {result.get('qty')} 台 {part}（{result.get('prod_date')}）：最多可做 {result['max_buildable']} 台。")
        shortages = result.get("shortages", [])
        lines.append(f"缺 {len(shortages)} 種料。" if shortages else "本次需求無缺料。")
        if shortages:
            items = [f"{row['PartNo']} 缺 {row['short']} {row.get('uom', '')}".strip() for row in shortages]
            # 最多兩行缺料明細，完整料號與數量保留於 JSON。
            lines.extend("；".join(items[i:i + 3]) + "。" for i in range(0, min(len(items), 6), 3))
            if len(items) > 6:
                lines[-1] += f"另有 {len(items) - 6} 種料，詳見原始 JSON。"
        else:
            covered = result.get("covered_by_inbound_or_alt", [])
            lines.append(f"其中 {len(covered)} 種料由在途或替代料補足；採購單與替代用量詳見原始 JSON。")
    elif name == "explode_bom" and "rm" in result:
        lines = [f"{part} 的 BOM 展開（生產 {result.get('qty', 1)} 台），共 {len(result['rm'])} 種原料。",
                 "原料需求：" + "；".join(f"{no} {row['qty']} {row.get('uom', '')}" for no, row in list(result['rm'].items())[:5]) + "。"]
    elif name == "where_used" and "direct_parents" in result:
        parents = [row['Parent'] for row in result["direct_parents"]]
        lines = [f"{part} 使用上階：" + ("、".join(parents) or "無") + "。",
                 "受影響成品：" + ("、".join(result.get("finished_goods", [])) or "無") + "。"]
    elif name in {"get_inventory", "get_inbound"} and "qty" in result:
        label = "可用庫存" if name == "get_inventory" else "生產日前可用在途"
        lines = [f"{part}（{result.get('plant') or '全部授權工廠'}）{label}：{result['qty']} {result.get('uom', '')}".rstrip() + "。"]
        if name == "get_inbound":
            lines.append(f"如期可用採購單 {len(result.get('pos', []))} 筆；逾期採購單 {len(result.get('late_pos', []))} 筆，未計入可用量。")
        else:
            lines.append(f"共 {result.get('lots', 0)} 筆可用庫存，已依品檢狀態與保存期限篩選。")
    elif name == "get_alternates" and "usable" in result:
        usable, rejected = result["usable"], result.get("rejected", [])
        lines = [f"{part} 在上階 {result.get('parent')} 的替代料判斷：可用 {len(usable)} 筆，不可用 {len(rejected)} 筆。",
                 "可用替代料：" + ("、".join(row['Alt'] for row in usable) or "無") + "。"]
        if rejected:
            lines.append("不可用原因：" + "；".join(row['Alt'] + "：" + "、".join(_reason(reason) for reason in row.get('reasons', [])) for row in rejected[:2]) + "。")
        lines.append(f"適用成品：{result['fg']}；僅適用上述上階與成品範圍。" if result.get('fg') else "僅適用指定上階範圍；產品線規則須提供成品後確認。")
    elif name == "alternate_records" and "as_primary" in result:
        lines = [f"{part} 作為主料有 {len(result['as_primary'])} 筆替代紀錄，作為替代料有 {len(result.get('as_alt', []))} 筆。",
                 "尚未指定使用上階，不能視為可直接使用；須另查替代料適用性。"]
    elif name == "impact_analysis" and "finished_goods" in result:
        lines = [f"{part} 影響分析（生產日 {result.get('prod_date')}）：受影響成品 " + ("、".join(result["finished_goods"]) or "無") + "。"]
        supply = "；".join(f"{plant} 可用庫存 {row.get('available')}、生產日前在途 {row.get('inbound_by_date')}"
                           for plant, row in result.get("supply_by_plant", {}).items())
        if supply:
            lines.append(supply + "。")
        if result.get("new_order_eta"):
            lines.append(f"新採購單預計 {result['new_order_eta']} 到貨，{result.get('new_order_usable_from')} 起可投入生產。")
    elif name == "bom_children" and "children" in result:
        children = result["children"]
        lines = [f"{result.get('parent')} 在生產日有 {len(children)} 個直接下階。",
                 "下階：" + "；".join(f"{row['Child']} 用量 {row.get('QtyPer')}" + (f"（{row['RefDes']}）" if row.get("RefDes") else "")
                                     for row in children[:5]) + ("等。" if len(children) > 5 else "。")]
    elif name == "get_part" and "PartNo" in result:
        lines = [f"{result['PartNo']}：{result.get('PartDesc', '')}（{result.get('PartType', '')}"
                 + (f"／{result['Commodity']}" if result.get("Commodity") else "") + f"），單位 {result.get('UoM', '')}，狀態 {result.get('Lifecycle', '')}。"]
        extra = [f"{label} {result[key]}" for key, label in (("LeadTimeDays", "前置期（天）"), ("MOQ", "MOQ")) if key in result]
        lines.append(("；".join(extra) + "。") if extra else "完整主檔與材料屬性請查看原始 JSON。")
    elif name == "price_stats" and "count" in result:
        lines = [f"單價統計（有效單價 {result['count']} 筆）：平均 {result.get('average')}、最小 {result.get('min')}、最大 {result.get('max')}。",
                 "只列統計值，不列出料號；有效單價少於四筆時不顯示。"]
    elif name == "supplier_stats" and "supplier_count" in result:
        lines = [f"範圍內共 {result['supplier_count']} 家供應商、{result.get('part_count')} 個料號。",
                 "不提供供應商名稱；少於四筆時只顯示「少於 4」。"]
    else:
        # 其他 real 查詢保留模型摘要；提示詞要求只輸出中文摘要。
        lines = summary_text(fallback).splitlines()
    if len(lines) < 5 and result.get("rules"):
        rules = result["rules"]
        lines.append("依據：" + "、".join(rules[:3]) + ("等規則" if len(rules) > 3 else "") + "；排除原因與筆數詳見原始 JSON。")
    return "\n".join(lines[:5])


def render(summary, raw):
    return summary + "\n\n原始 JSON：\n" + json.dumps(raw, ensure_ascii=False, indent=2)
