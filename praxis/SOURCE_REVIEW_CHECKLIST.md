# Outcome-source blind review checklist (GPT-008)

目的：讓 `outcome_known_at`（結果首次公開時間）可以進入 strict 主分析。`prospective_freeze.py` 只把
**authenticated** 審核算數；本地 JSONL（`--source-reviews`）永遠只是 **claimed**（自述），只進敏感度分析。
程式不會自動判斷來源真偽；以下流程由人工盲審執行，程式只檢查「誰、何時、證據是否不可變且 hash 相符」。

## 角色與盲審
- 審核者必須是 `TRUSTED_REVIEWERS` 中的 GitHub 帳號。預設為空：agent（Grok／GPT）用的是擁有者帳號發文，
  因此由使用者決定是否新增一個**只給人工審核者使用**的帳號，並以一個經審查的 commit 寫入名單。
- 盲審：審核者只拿到 `question_id`、題目文字、`outcome_known_source_url`；**看不到** freeze 內的 market/LLM
  預測、`resolutions` 的 outcome 與 `outcome_known_source_sha256`。審核者自行判讀結果與首次公開時間。

## 固定證據清單（每題）
1. 自己開啟 `source_url`（必須 https），存下原始位元組（HTML/PDF 原檔，不是截圖）。
2. 把該檔 commit 到 `TRUSTED_REPO` 的 `praxis/evidence/` 下（任何分支皆可），記下 commit SHA（40 字元）。
3. `fetched_sha256` = 該檔位元組的 sha256（`sha256sum <file>`）。
4. `public_at` = 來源上可見、最早顯示事件結果的時間（含時區，ISO 8601）；若來源沒有可驗證的時間戳，
   停止，該題不做 authenticated 審核（只能敏感度分析）。
5. `outcome` = 來源顯示的事件結果（int 0/1）。
6. `evidence_ref` = `https://github.com/boray10855010/metac-bot-template/blob/<40字元SHA>/praxis/evidence/<file>`
   （分支名、短 SHA、archive 連結、其他 repo 都不被接受）。
7. 在 PR／issue 留**一則新留言**（之後不得編輯；編輯過即失效），內含恰好一行：

```
PRAXIS-SOURCE-REVIEW {"question_id":"...","source_url":"https://...","fetched_sha256":"<64 hex>","public_at":"2027-01-01T00:00:00Z","outcome":1,"evidence_ref":"https://github.com/boray10855010/metac-bot-template/blob/<sha>/praxis/evidence/<file>"}
```

8. 一題一則留言；同一題重複或內容衝突的審核 → audit 直接失敗（不會靜默取其一）。要更正，請在 audit 中
   只列出新的留言 id，並在對話紀錄說明作廢原因。

## 程式檢查（audit-proof／benchmark-rows `--review-comment-id N ...`）
- 留言由 `gh api` 現場抓取：作者 login ∈ `TRUSTED_REVIEWERS`、`created_at == updated_at`、位於 `TRUSTED_REPO`。
- `reviewer` = 留言作者、`reviewed_at` = 留言 `created_at`（伺服器時間），不採信留言內文自填的值。
- 下載 `evidence_ref` 指向的 commit-pinned blob，sha256 必須等於 `fetched_sha256`，且等於 resolution 的
  `outcome_known_source_sha256`；`source_url`、`public_at == outcome_known_at`、`outcome` 必須一致。
- `reviewed_at` 必須含時區、不早於 `outcome_known_at` 與 `resolved_at`、不晚於 audit 當下。

## 限制（如實說明）
- 程式無法證明 blob 就是 `source_url` 在 `public_at` 當時的內容，也無法證明 `public_at` 正確；這兩點靠人工
  審核者的判斷與可追溯身分。authenticated 的意思是「可信身分 + 不可變證據 + 伺服器時間 + 唯一題目鍵」，不是
  「來源已被自動證明為真」。
- 審核者若與研究團隊為同一人，獨立性有限；報告中須註明審核者身分。
