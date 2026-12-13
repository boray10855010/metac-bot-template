# Run-bound raw prompt/response artifact — design only (GPT-008 open item)

狀態：**runner 未實作**。實作需修改 `praxis/run_experiment.py`（及其上傳步驟所在的 workflow），兩者都須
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

## 仍然證明不了的
- workflow 本身若被改寫可偽造 artifact；所以 runner/workflow 檔的 commit 也要在 plan 留言前固定，且 `head_sha`
  必須等於該 commit。
- 無法證明上游供應商回應的真實性（只能證明「該 run 收到的位元組」）。
- artifact 有保存期限；過期即無法重驗（現行 freeze artifact 規則相同，過期視為不可驗證）。
