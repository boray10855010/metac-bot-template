# Run-bound raw prompt/response artifact — design only (GPT-008 open item)

狀態：**runner 未接線**（GPT-011 後已有離線 recorder `praxis/raw_artifact_writer.py`，見文末；`run_experiment.py` 與 workflow 仍未改）。實作需修改 `praxis/run_experiment.py`（及其上傳步驟所在的 workflow），兩者都須
使用者明確核准；本 PR 不改 runner、不改 workflow、不觸發實驗。GPT-009 後新增離線驗證器
`praxis/raw_artifact.py`（`validate_raw_artifact`），只檢查未來 artifact 的格式與綁定，**輸出永遠是
`evidence_level: exploratory`、`strict: false`、`llm_output_provenance_verified: false`**，尚未接到 `audit_proof`。

## 問題
freeze 內的 `raw_prompt`／`raw_output` 只做到自洽（hash 對得上、model 與 forecast 一致、cost 0），但無法證明
那段文字是該次 GitHub Actions run 呼叫該模型所得。因此 `llm_output_provenance_verified` 恆為 false。

## 設計
1. **計畫先行**：run 開始前，在 PR／issue 留未編輯的 `PRAXIS-PLAN` 留言（已存在的 plan-comment 機制），
   其 `created_at` 必須早於 run 的 `run_started_at`。
2. **run 內記錄**：`run_experiment.py` 在每次模型請求時，於記憶體中保存
   `{arm, question_id, request_body(完整 JSON), response_body(原始位元組), http_status, started_at, completed_at}`；
   不含任何 header／token。寫成 `raw/<question_id>.<arm>.request.json` 與 `.response.json`。
3. **manifest**：`raw_manifest.json` = `{run_id: $GITHUB_RUN_ID, run_attempt, head_sha: $GITHUB_SHA,
   repo: $GITHUB_REPOSITORY, model, files: {path: sha256}}`，並計算 `raw_manifest_sha256`；同時寫入 job log
   一行 `PRAXIS-RAW-MANIFEST <sha256>`。
4. **上傳**：以 `actions/upload-artifact` 上傳 `raw/` + `raw_manifest.json`（artifact 名含 run id）。
5. **freeze 綁定**：freeze 的每個 LLM arm 帶 `raw_artifact_id`、`raw_path`、`raw_manifest_sha256`。
6. **驗證（collect_proof 擴充）**：經 API 抓 artifact：artifact 的 `workflow_run.id/head_sha` 等於 arm 的
   `run_id` 與 run 的 `head_sha`；run 為 completed+success；zip 內 manifest 的 `run_id/head_sha` 相符；
   檔案 sha256 與 manifest 相符；arm 的 `prompt_sha256`／`output_sha256` 等於 artifact 內原始位元組的 hash；
   job log 的 manifest 行（可選）相符。全部通過才把 `llm_output_provenance_verified` 設為 true。

## GPT-009 補強：attempt 綁定、逐請求欄位、失敗紀錄、秘密掃描
**attempt 綁定（重跑同 run_id 反例）**：GitHub 重跑會沿用同一 `run_id`，而 artifact API 的 `workflow_run` 不含
attempt 編號，所以只比 run_id/head_sha 不夠。規則：
- 計畫留言／freeze 事先固定 `{repo, run_id, run_attempt, head_sha}`（不從 artifact 讀）。
- `raw_manifest.json.run_attempt`（`$GITHUB_RUN_ATTEMPT`，int）必須等於固定值。
- artifact 名稱必須是 `praxis-raw-<run_id>-<run_attempt>`。
- 以 `repos/O/R/actions/runs/{id}/attempts/{n}` 取該 attempt：`run_attempt`、`head_sha` 相符、completed+success，
  且 artifact `created_at` 落在該 attempt 的 `[run_started_at, updated_at]` 內。三者任一不符即拒絕。

**manifest（schema `praxis-raw/1`）必填**：`schema, repo, run_id, run_attempt, head_sha, model, request_count,
success_count, failure_count, requests[], files{path: sha256}`。

**每筆請求必填**：`request_id`（唯一）、`question_id`、`arm`、`model`（= manifest model）、`http_status`（int）、
`started_at`、`completed_at`、`request_path`、`response_path`（`raw/` 下、各自唯一、列在 files）。
- HTTP 200：另需 `provider_response_id`（= 回應 body 的 `id`）、`usage`（int prompt/completion tokens，= body 的
  usage）；回應 body 的 `model` 必須等於請求 model。同一 `(question_id, arm)` 最多一筆成功回應。
- 失敗（非 200）：需 `error` 字串；**失敗請求必須保留**（重試時同一題同一 arm 可有多筆失敗 + 一筆成功）。
  這是對 GPT「question/arm 唯一」的修正：唯一的是 `request_id` 與「成功回應的 (question, arm)」；若要求
  question/arm 本身唯一，等於逼 runner 丟掉重試前的失敗紀錄，反而隱藏失敗。
- `request_count == len(requests) ==` 不重複 request_id 數；`success_count`／`failure_count` 與實際狀態相符；
  檔案數 = 2 × 請求數；artifact 不得有 manifest 未列的檔案，也不得缺檔；每檔 sha256 相符。

**不保存 header/token、秘密掃描**：manifest 與每個 JSON 檔不得出現 `headers`、`authorization`、`api_key`、
`token`、`cookie` 等鍵；所有位元組掃描 `sk-or-…`、`sk-…`、`Bearer …`、`Authorization:`、GitHub/Slack token、
AWS key、private key 樣式。命中即拒絕並註明「不要公開此 artifact」；錯誤訊息只寫樣式名稱與檔名，**不重印命中
內容**。限制：樣式掃描有漏網與誤報（例如回應文字恰含 `Authorization:` 會誤擋——fail closed）；上傳前就應在 runner
內掃描，驗證器只是第二道。由於 artifact 一旦上傳在 repo 權限範圍內即可下載，runner 端應在**上傳前**跑同一檢查。

**交付定位**：驗證全過也只代表「格式與綁定一致」，仍是探索性工程結果；要把 `llm_output_provenance_verified`
設為 true，還需 runner 實作（待核准）、把驗證器接入 `collect_proof`／`audit_proof` 並經 GPT 複審。

## GPT-010 補強：預算驗收與格式驗收分離
`validate_raw_artifact(..., budget=...)` 現在輸出兩個獨立判定：`format_ok`／`errors`（格式與 run/attempt 綁定）與
`budget_ok`／`budget_errors`（`audit_budget`）；`ok = format_ok and budget_ok`。未固定 budget 時 `budget_ok=false`
（fail closed），因此 `ok` 不再能被誤讀為「遵守實驗額度」。仍恆為 exploratory、strict false。

**budget 須在 run 前固定（計畫留言／freeze），不得從 artifact 讀**：必填 `model, max_requests, max_questions`；
選填 `question_ids, arms, max_tokens, plan_id, arm_instructions{arm: 必須逐字出現在該 arm 請求 messages 的文字}`。
- 請求數：所有請求紀錄（含失敗／重試）都計入；取 `max(紀錄數, manifest request_count)` 與上限比較。
- 題數：不重複 `question_id` 數 ≤ `max_questions`；若給 `question_ids` 則逐題須在清單內。
- 模型：manifest model、每筆紀錄 model、**請求 body（實際送出的 JSON）的 model** 都須等於固定 model；body 無法解析即拒絕。
- 時窗：每筆 `run_started_at ≤ started_at ≤ completed_at ≤ artifact created_at`（created_at 已在格式驗收中限制
  ≤ attempt `updated_at`）；缺 attempt/artifact 證據則無法驗收、budget 失敗。

**上限數字的出處（已查證）**：`praxis/plan.json` **沒有**寫請求或題數上限；「每 run 最多四次請求」寫在
`praxis/README.md`，`run_experiment.py` 則以 `max_requests=4`、兩個 `PRACTICE_IDS` × 兩個 arm 實作（無重試）。
因此預算由呼叫端以參數固定，驗證器不寫死。

**與失敗重試保留的張力**：GPT-009 的重試 fixture（4 成功 + 1 筆保留的 429）格式通過，但在四次上限下
`budget_ok=false`。這是刻意的：失敗請求同樣打到供應商、同樣計入額度。若要允許重試，須由使用者決定提高上限或
接受重試後某 slot 無成功回應；驗證器不替使用者放寬。
**仍不能證明**：budget 全過只代表 artifact 自述與固定預算一致；無法證明 runner 沒有在 artifact 外另發請求
（需 runner 端計數器＋workflow 固定，待核准實作）。

## GPT-011：runner 端 recorder（離線部分）與「不重試」
**重試政策已定案（GPT-011）**：四次上限**包含失敗**，runner **不重試**。`run_experiment.run_arm` 每個 arm 只呼叫一次
`urlopen`（測試 `test_gpt011_runner_itself_has_no_retry` 鎖定：429 時只呼叫 1 次、原始碼僅一處 `urlopen(`、無 retry/backoff）。
上文 GPT-009 的「重試 fixture」保留，只用來證明驗證器**不會藏起失敗紀錄**；在四次上限下它必然 `budget_ok=false`。

`praxis/raw_artifact_writer.RawArtifactRecorder`（stdlib、不自行連網，transport 由呼叫端傳入）：
- `reserve()` 在任何網路 I/O **之前**取用名額；成功、HTTP 錯誤、逾時、例外都已用掉名額。第 5 次（或第 3 題、
  不在固定清單的題目／arm、body model 不等於固定 model）直接 `RequestBudgetExceeded`，transport 不會被呼叫。
- 只存 request **body**（JSON 物件）與 response **body** 原始位元組；帶 headers/authorization/api_key 等鍵或
  秘密樣式的 body 在送出前即拒絕。`urlopen(qid, arm, real_urlopen)` 轉接器只讀 `Request.data`，不讀 header。
- 失敗照實記錄（HTTPError 保留 status 與 body；其他例外 http_status=0），然後**原樣拋出**，不重試。
- `write(dir)` 先跑 `validate_raw_artifact` + `audit_budget`（用本機 pre-upload 時窗與合成 attempt 物件，**只是閘門、
  不是證據**），任一失敗就整包不寫、錯誤只列樣式名。
- `from_github_env()` 綁定 `$GITHUB_RUN_ID/$GITHUB_RUN_ATTEMPT/$GITHUB_SHA`。

**刻意未做**：沒有改 `run_experiment.py`、沒有加 `actions/upload-artifact`。理由：沒有上傳步驟（需改 workflow，
token 無 workflow scope，且需使用者核准），runner 內接線產生的檔案在 run 結束即消失，不構成可驗證證據，只會增加
正式 runner 的變更面。整合以離線測試示範：`test_gpt011_runner_run_arm_through_recorder_without_runner_change`
把未修改的 `run_arm` 的 `urlopen` 換成 recorder 轉接器，四次後第五次被拒、artifact 不含 key／Authorization。
接線時需要的最小改動（待核准）：`main()` 建 recorder；每個 arm 以 `rec.urlopen(qid, arm, urlopen)` 呼叫；
迴圈後 `rec.write("praxis_raw")`；workflow 加上傳步驟，artifact 名 `praxis-raw-<run_id>-<run_attempt>`。

## 仍然證明不了的
- workflow 本身若被改寫可偽造 artifact；所以 runner/workflow 檔的 commit 也要在 plan 留言前固定，且 `head_sha`
  必須等於該 commit。
- 無法證明上游供應商回應的真實性（只能證明「該 run 收到的位元組」）。
- artifact 有保存期限；過期即無法重驗（現行 freeze artifact 規則相同，過期視為不可驗證）。
