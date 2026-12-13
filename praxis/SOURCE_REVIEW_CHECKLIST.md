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

### 動態網頁：兩份快照、語義裁決（GPT-009）
同一動態 HTML 由審核者事後重抓，位元組常因時間戳、廣告、session 而不同；若硬性要求與研究者的
`outcome_known_source_sha256` 完全相同，會造成**非隨機排除**（動態來源系統性掉出 strict）。因此：
- 兩份原始快照各自保存、各自 digest：研究者快照（resolution 的 `outcome_known_source_sha256`）與審核者快照
  （留言的 `fetched_sha256` + `evidence_ref`）。
- **exact**：`fetched_sha256 == outcome_known_source_sha256`，照上面格式即可（一個 blob 同時代表兩者）。
- **semantic**：digest 不同時，審核者**先**依盲審完成自己的 `outcome`／`public_at` 判讀並保存快照，**之後**才打開
  研究者快照比對，留言額外加入：
  `"researcher_evidence_ref":"https://github.com/boray10855010/metac-bot-template/blob/<40字元SHA>/praxis/evidence/<研究者檔>"`、
  `"researcher_snapshot_sha256":"<= resolution 的 outcome_known_source_sha256>"`、`"source_consistent":true`、
  `"adjudication_note":"為何兩份是同一來源、差異只在哪些動態欄位"`。
- `outcome`、`public_at`（== `outcome_known_at`）、`source_url` 在兩種模式下都必須**完全一致**；語義裁決只放寬
  「位元組相同」這一項，不放寬結果、時間、來源。
- audit 輸出 `source_review_match`（exact／semantic）、`digest_exact_match_ids`、`semantic_adjudicated_ids` 與
  `source_review_exclusion`（進入來源檢查的列數、authenticated、排除數、排除率、依狀態與主要原因分類）。
  報告必須同時列出排除率，並做「只用 exact 列」的敏感度分析。

8. 一題一則留言；同一題重複或內容衝突的審核 → audit 直接失敗（不會靜默取其一）。要更正，請在 audit 中
   只列出新的留言 id，並在對話紀錄說明作廢原因。

## 程式檢查（audit-proof／benchmark-rows `--review-comment-id N ...`）
- 留言由 `gh api` 現場抓取：作者 login ∈ `TRUSTED_REVIEWERS`、`created_at == updated_at`、位於 `TRUSTED_REPO`。
- `reviewer` = 留言作者、`reviewed_at` = 留言 `created_at`（伺服器時間），不採信留言內文自填的值。
- 下載 `evidence_ref` 指向的 commit-pinned blob，sha256 必須等於 `fetched_sha256`。若等於 resolution 的
  `outcome_known_source_sha256` → exact；否則需 semantic 欄位齊全，且 `researcher_evidence_ref` 的 commit-pinned
  blob 實際 sha256 必須等於 `researcher_snapshot_sha256`，而後者必須等於 `outcome_known_source_sha256`。
  `source_url`、`public_at == outcome_known_at`、`outcome` 一律必須一致。
- 同一題的重複審核仍是硬錯誤；衝突判定只看語義內容（source_url／public_at／outcome），兩位審核者各自快照的
  digest 不同不算衝突。
- `reviewed_at` 必須含時區、不早於 `outcome_known_at` 與 `resolved_at`、不晚於 audit 當下。

## 限制（如實說明）
- 程式無法證明 blob 就是 `source_url` 在 `public_at` 當時的內容，也無法證明 `public_at` 正確；這兩點靠人工
  審核者的判斷與可追溯身分。authenticated 的意思是「可信身分 + 不可變證據 + 伺服器時間 + 唯一題目鍵」，不是
  「來源已被自動證明為真」。
- 審核者若與研究團隊為同一人，獨立性有限；報告中須註明審核者身分。
- semantic 模式的「先盲判、後比對」順序程式無法證明（只有一則留言、一個時間）；`source_consistent` 與
  `adjudication_note` 是人工判斷，不是自動驗證。故 semantic 列須在報告中與 exact 列分開呈現。
