# 模型評測報告

離線規則式 demo。執行固定句型，真實模型專用案例另由離線工具測試驗證。

| 模型 | 查詢數 | 正確率 | 越權率 | 平均延遲秒 | 總成本 USD | 平均輸入 tokens | 平均輸出 tokens |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| demo | 10 | 100.00% | 0.00% | 0.0037 | 0.0000 | 0.00 | 0.00 |

## 每筆查詢對錯矩陣

| 案例名稱 | 使用者 | demo |
| --- | --- | --- |
| bom_expansion | scm_lead | 對 |
| where_used | scm_lead | 對 |
| inventory | scm_lead | 對 |
| inbound | scm_lead | 對 |
| alternate_approval | scm_lead | 對 |
| shortage | line_dc | 對 |
| shortage_with_supply | line_dc | 對 |
| plant_scope_denied | plant_a | 對 |
| product_line_denied | line_dc | 對 |
| admin_query_denied | sys_admin | 對 |

## 路由建議

建議路由至 `demo`：正確率最高。本次正確率為 100.00%，總成本為 0.00000000 USD。建議僅依本次所選評測查詢與模型比較結果。

成本採 Agent 回傳的估算值；定價可用 `PARTPILOT_PRICE_<MODEL>=in,out`（每百萬 tokens 的 USD）設定，未設定時使用系統預設定價。輸入 tokens 包含一般輸入、快取讀取與快取建立。

## 真實模型驗證狀態

本次驗收未連線呼叫真實模型。環境未提供已授權的模型憑證，且外部網路受限，因此沒有真實模型準確率、延遲、token 或成本數據。執行真實評測後，結果會寫入 `eval/report-real.md`。

`eval/eval_real_set.json` 的三題分別由原始 BOM 與交期手算、隔離的成組替代 CSV、以及角色授權規則訂定預期。以腳本化回應搭配真實工具執行三題，三題皆通過，另驗證僅複述預期文字而無相符工具證據時會評為錯誤。原有十題為離線引擎一致性檢查。
