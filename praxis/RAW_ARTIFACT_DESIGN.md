# Run-bound raw prompt/response artifact — design only (GPT-008 open item)

狀態：**僅設計，未實作**。實作需修改 `praxis/run_experiment.py`（及其上傳步驟所在的 workflow），兩者都須
使用者明確核准；本 PR 不改 runner、不改 workflow、不觸發實驗。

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

## 仍然證明不了的
- workflow 本身若被改寫可偽造 artifact；所以 runner/workflow 檔的 commit 也要在 plan 留言前固定，且 `head_sha`
  必須等於該 commit。
- 無法證明上游供應商回應的真實性（只能證明「該 run 收到的位元組」）。
- artifact 有保存期限；過期即無法重驗（現行 freeze artifact 規則相同，過期視為不可驗證）。
