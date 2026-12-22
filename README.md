# PartPilot：LLM 料件智慧問答 Agent

> **PartPilot** is an LLM agent that lets procurement, production-planning and product-line staff query part data in plain language.
> All numbers are computed by a deterministic Python engine; the LLM only understands the question, picks tools and writes the answer.
> Role-based filtering happens in the tool layer, so the model never sees data the user is not allowed to see.

## 一句話說明

PartPilot 讓製造業的採購、生管與產品線人員用自然語言查料件資訊（BOM、庫存、在途、替代料、缺料），不必再翻多張報表或寫 SQL，而且每個人只會看到自己權限內的資料。

## 可以做什麼

- **BOM 展開**：依生產日與數量展開多階 BOM，算出原料需求與零件位置。
- **反查上階**：查某顆料被哪些半成品、成品使用，以及使用路徑。
- **料件屬性**：查料號主檔與材料屬性，例如類別和 RoHS。
- **可用庫存**：依生產日只計算合格、未過期的庫存，可以依廠區彙總。
- **在途採購**：列出生產日前可到貨的在途，以及會晚到的採購。
- **替代料**：依主料、上階、成品與生產日判斷替代料能不能用，並說明不能用的原因。
- **缺料試算與應變**：算出做 N 台缺哪些料、最多能做幾台；交期延長或停產時，分析影響哪些成品、有哪些替代料，以及新下單的預計到貨日。
- **權限過濾**：依角色、產品線、廠區與物料群組過濾，範圍外的料號、廠區資料不會回傳。
- **敏感欄位遮罩**：供應商名稱、製造商料號、單價依角色移除；供應鏈主管只可看匿名單價統計，筆數少於 4 時不顯示；零件工程師可查自己範圍內的單價明細。
- **資料清理與人工確認佇列**：統一料號、廠區與日期格式，排除無效資料；有歧義的資料進入待確認佇列，由負責該物料群組的人核准或駁回。
- **稽核與 token 用量紀錄**：每次登入、提問、工具呼叫都寫進稽核紀錄，並記錄每輪 LLM 的 token 用量與估算成本。

## 問答範例

以下料號都存在於 `data/sample/` 的範例資料。

**demo 模式（不需 API key）可以直接問的句型：**

- BOM：「SA100101 的 BOM」
- 反查：「CAP-000101 用在哪裡」
- 庫存：「PLANT-A CAP-000101 庫存」
- 在途：「2026-11-20 PLANT-A CAP-000101 在途」
- 替代料：「CAP-000101 的替代料，上階 SA100101，成品 FGD101-01」
- 缺料：「2026-11-20 PLANT-A 做 100 台 FGD101-01 缺什麼料」（可以在句尾加「納入在途與替代料」）

**比較口語的問法需接真實 LLM（`LLM_MODE=real`）**，例如：

- 「幫我比較下週各成品的缺料風險，並建議備料順序。」
- 「RES-000101 被哪些成品用到？下週一 PLANT-A 夠不夠用？」
- 「如果 MOS-000101 交期延長到 16 週，會影響哪些成品？」

## 架構

```mermaid
flowchart LR
    U[使用者<br/>網頁或 CLI] --> A[登入與角色<br/>auth：PBKDF2 密碼雜湊]
    A --> S[服務核心<br/>service]
    S --> G[Agent<br/>LLM tool loop]
    G -->|選工具與參數| T[工具層<br/>tools + authz 權限過濾與遮罩]
    T --> E[計算引擎<br/>engine：BOM、庫存、在途、替代料、缺料]
    E --> D[(清理後資料<br/>clean 產出)]
    T -->|只回傳權限內結果| G
    G -->|組織回答| U
    S --> L[(稽核與 token 用量紀錄)]
```

## 最重要的三個設計決定

1. **數字全部由 Python 引擎計算。** LLM 只負責理解問題、選工具、組織回答。BOM 用量、損耗、可用庫存、缺料台數都是程式算出來的，避免 LLM 算錯數字。
2. **權限在工具層先過濾。** 工具在執行前驗證角色及範圍，並在結果送給 LLM 前移除權限外的料號、廠區和敏感欄位。查詢文字與工單備註無法授予工具權限。
3. **LLM 包成單一介面。** Agent 只依賴一個 `create()` 介面，換 LLM 廠商只要換一個 client；另外有不需要 API key 的 demo 模式（`LLM_MODE=demo`），用關鍵字規則選工具，方便離線展示。

## 快速開始

**Docker**

```bash
docker compose up --build
```

打開 `http://127.0.0.1:18765`。

### 3 分鐘離線 demo

1. 在 repo 根目錄用 Python 3.12 以上建立虛擬環境並安裝依賴。已有符合 `requirements.txt` 的環境可直接使用。

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
```

2. 用一個獨立的暫存目錄初始化範例資料與帳號。密碼只在本次終端的環境變數中設定，以下指令在同一個終端執行。

```bash
export LLM_MODE=demo
demo_dir="$(mktemp -d)"
export PARTPILOT_STATE_DIR="$demo_dir/state" PARTPILOT_CLEAN_DIR="$demo_dir/clean"
export PARTPILOT_RAW_DIR=data/sample
export PARTPILOT_INIT_PASSWORD="$(.venv/bin/python -c 'import secrets; print(secrets.token_urlsafe(18))')"
export PARTPILOT_PASSWORD="$PARTPILOT_INIT_PASSWORD"
.venv/bin/python scripts/make_sample_data.py
.venv/bin/python -m partpilot init-users
.venv/bin/python -m partpilot clean --user sys_admin
```

3. 用工廠物控帳號先查自己的廠區，再用同一帳號查另一個廠區。

```bash
.venv/bin/python -m partpilot ask --user plant_a "PLANT-A CAP-000101 庫存"
.venv/bin/python -m partpilot ask --user plant_a "PLANT-B CAP-000101 庫存"
```

第一筆顯示可用庫存 **140 PCS**，第二筆回傳 `permission_denied`。

4. 改用系統管理員查看最近五筆稽核事件。被拒絕的工具呼叫會保留結果代碼，提問原文和工具參數會從畫面輸出移除。

```bash
.venv/bin/python -m partpilot audit --user sys_admin --limit 5
```

也可在同一個終端執行 `bash scripts/demo.sh` 啟動網頁版，再到 <http://127.0.0.1:18765> 用 `plant_a` 和本次的示範密碼登入。埠號預設 18765，可用環境變數 `PARTPILOT_PORT` 覆寫（例如 `PARTPILOT_PORT=18800 bash scripts/demo.sh`）。按 `Ctrl+C` 停止服務。

**接真實 LLM**

複製 `.env.example` 為 `.env`，填入 `LLM_API_KEY` 和服務端授權的模型代號 `LLM_MODEL`，並設定 `LLM_MODE=real`。使用自動路由時另設 `LLM_MODEL_FAST` 和 `PARTPILOT_ROUTE=auto`。

Docker 以 UID/GID 10001 執行，並透過 `GET /health` 檢查 HTTP 服務。升級時，既有資料 volume 須允許 UID/GID 10001 讀寫；請保留原帳號檔與稽核資料。

**跑測試**

```bash
.venv/bin/python -m pip install -r requirements-dev.txt
.venv/bin/python -m ruff check .
.venv/bin/python -m mypy
.venv/bin/python -m pytest -q --cov=partpilot --cov-report=term-missing --cov-fail-under=75
```

2026-12-22 實測 **149 項測試通過**。僅跑測試可用 `.venv/bin/python -m pytest -q`。

### 重跑模型評測

使用三分鐘 demo 所建的資料與帳號，保留同一終端的 `PARTPILOT_PASSWORD`、`PARTPILOT_STATE_DIR` 和 `PARTPILOT_CLEAN_DIR`。

```bash
LLM_MODE=demo .venv/bin/python scripts/eval.py --models demo
```

已完成真實模型設定時，可執行下列指令。這會呼叫已配置的模型服務。成組替代案例在暫存目錄載入專用資料，原示範資料可照常使用。

```bash
LLM_MODE=real .venv/bin/python scripts/eval.py
```

離線規則評測預設寫入 `eval/out/`（已列入 `.gitignore`），不會覆寫已提交的 `eval/report.md`（含「真實模型驗證狀態」）；真實模型結果寫入 `eval/out/report-real.md`。要指定目錄用 `--out-dir`，刻意更新已提交報告才傳 `--out-dir eval` 並手動補回驗證狀態一節。報告包含選定的口語查詢、交期影響、成組替代及廠區權限案例。

**命令列子指令**（`.venv/bin/python -m partpilot <子指令>`）

| 子指令 | 用途 | 誰能用 |
|---|---|---|
| `init-users` | 用 `PARTPILOT_INIT_PASSWORD` 建立預設帳號 | 部署者 |
| `clean --user sys_admin` | 執行資料清理 | 系統管理員 |
| `ask --user <帳號> "問題"` | 自然語言查詢；省略問題時進入互動模式，`--conv` 接續對話 | 具查詢權限的角色 |
| `review --user <帳號> [--approve ID \| --reject ID] [--choice N]` | 列出、核准或駁回待確認資料 | 零件工程師 |
| `audit --user sys_admin` | 查看稽核與 token 用量彙總 | 系統管理員 |
| `serve [--host] [--port]` | 啟動網頁，預設 `127.0.0.1:18765` | — |

## 安全設計

- **Web 工作階段**。登出使用帶工作階段 CSRF 權杖的表單。登入按帳號與連線 IP 計數，五分鐘內最多五次嘗試，超限回 HTTP 429。經 HTTPS 部署時設 `PARTPILOT_SECURE_COOKIE=1`；本機 HTTP demo 使用預設值。
- **對話與檔案寫入**。對話延續最多保留最近六輪、共 12,000 字元；七天後到期。帳號、核准與 JSONL 紀錄在單機上使用跨程序檔案鎖。查閱稽核最多取最近 1,000 筆。
- **真實模型回應**。暫時性連線、限流或服務端錯誤可重試一次；可用的授權工具結果會用於降級回應。回答中的數字、日期與料號需有工具資料可對照。HTTP 錯誤回傳 `X-Request-ID`，可對照 JSON 日誌。
- **工具層 RBAC 與 `Policy.redact()`**。工具執行前檢查角色、料號與廠區，執行後遞迴移除範圍外資料列及角色無權查看的欄位，再把結果交回 Agent。[工具授權](partpilot/tools.py#L138)、[工具結果遮罩](partpilot/authz.py#L100)
- **單價統計的最小樣本數**。`price_stats` 只計入有限數值，有效單價少於 4 筆時，筆數、平均、最低與最高都顯示「少於 4」。[樣本數判斷](partpilot/tools.py#L338)
- **PBKDF2 密碼雜湊**。每個帳號使用 16 位元組的隨機 salt，PBKDF2-HMAC-SHA256 執行 200,000 次迭代，登入時以 `hmac.compare_digest()` 比對。[partpilot/auth.py:15](partpilot/auth.py#L15)、[帳號驗證](partpilot/auth.py#L77)
- **稽核查閱脫敏**。原始事件寫入本機 JSONL，建立檔案時權限為 `0600`。管理員透過 CLI 或網頁查看時，`sanitize()` 依白名單保留事件欄位，排除原始提問和工具參數。[紀錄寫入](partpilot/audit.py#L15)、[查閱限制](partpilot/audit.py#L65)、[脫敏](partpilot/audit.py#L143)、[服務入口](partpilot/service.py#L141)

## 預設帳號與角色

所有帳號的初始密碼都取自環境變數 `PARTPILOT_INIT_PASSWORD`。首次用 `scripts/demo.sh` 或 Docker 啟動且未設定此變數時，會產生隨機密碼並在終端顯示，請自行保存。再次啟動時設定 `PARTPILOT_PASSWORD` 為原密碼；既有帳號不會被重設。CLI 可設定 `PARTPILOT_PASSWORD`，未設定時會提示輸入。Docker 可透過環境變數傳入設定，無須建立 `.env`。

| 角色 | 帳號 | 可查的範圍 | 供應商名稱／製造商料號 | 單價 | 其他 |
|---|---|---|---|---|---|
| 供應鏈主管 | `scm_lead` | 全集團料件 | 看不到 | 只看統計值（依類別或產品線） | — |
| 產品線經理 | `line_dc`、`line_ac` | 自己產品線（DC／AC）成品 BOM 涵蓋的料，以及其替代料 | 看不到 | 看不到 | 不會看到別的產品線的資料 |
| 工廠物控 | `plant_a`、`plant_b`、`plant_c`、`plant_d` | 全集團料件；庫存與在途只能看自己廠區（依序為 PLANT-A、PLANT-B、PLANT-C、PLANT-D） | 看得到 | 看不到 | — |
| 零件工程師 | `engineer_power`、`engineer_passive`、`engineer_ic`、`engineer_emech`、`engineer_mech` | 自己物料群組（功率半導體、被動元件、IC、機電與連接、機構與其他）的原料及其上階 | 看得到 | 看得到 | 可以核准或駁回自己群組的待確認資料 |
| 系統管理員 | `sys_admin` | 不能查料件 | — | — | 執行資料清理、查看稽核與 token 用量 |

## 怎麼做出來的

這個專案用多個 AI 工具協作完成：用 Claude Code 拆解需求和撰寫測試，由 Codex 實作，再做兩次獨立驗收。程式主要由 AI 產生，作者負責需求判斷、測試設計與驗證。

## 已知限制

- 登入限流：同一 IP＋帳號每 5 分鐘 5 次、同一 IP 的所有帳號合計每 5 分鐘 20 次失敗即回 429；在反向代理／NAT 後面同一出口會共用計數（詳見 ADR）。

- `data/sample/` 的範例資料是自產的假資料，不代表任何真實公司的料件、價格或供應商。
- demo 模式不呼叫 LLM，只認得上面列的固定句型；口語問法、相對日期、交期影響分析都需要真實 LLM。
- 正式使用需要設定 `LLM_MODE=real`、`LLM_API_KEY` 與 `LLM_MODEL`。模型輸出的數字與料號檢查只能驗證它們是否出現在授權結果中，無法驗證文字對應的欄位關係；只有編號清單序號、基準日與問題中的日期不核對，所有數量（含小計數）都必須來自工具結果。
- 登入限流、工作階段與檔案型狀態的取捨與限制見 [ADR 0001](docs/adr/0001-設計取捨.md)（單機記憶體、稽核檔為明文 JSONL、不防分散式噴灑）。

## 作者

游覺輝，GitHub：[tateru199988121-arch](https://github.com/tateru199988121-arch)
