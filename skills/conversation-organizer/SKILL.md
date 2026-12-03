---
name: conversation-organizer
description: >-
  Audit, classify, rename, tag, losslessly archive local Antigravity
  conversations, and generate daily conversation statistics and work-progress
  reviews via the local ConversationService API and `scripts/conv_curator.py`.
  Use when the user asks to organize, categorize, rename, or clean up
  conversations, review daily/recent work progress across chats, fix drifted
  titles across handoff chains, or when triggered by a scheduled periodic
  curation task.
---

# Conversation Organizer & Daily Progress Reviewer

Lossless, transcript-verified curation and work-progress review workflow for local Antigravity conversations. Combines semantic synthesis from actual conversation transcripts with fail-closed deterministic checks and window statistics in [scripts/conv_curator.py](./scripts/conv_curator.py).

## Hard Safety Invariants

1. **Zero Deletion**: Never call `DeleteConversation`. Cleanup is strictly lossless archiving (`archived: true`), always reversible from the backup snapshot.
2. **Backup Before Mutation**: Every write run must start from a fresh `audit` backup JSON (`backup_before_reorg_<YYYYMMDD_HHMMSS>.json`). `apply` refuses to run without a readable, non-empty backup file.
3. **Protect Live & Pinned Chats**: Never archive `RUN_STATE_RUNNING` conversations, the current conversation (`$ANTIGRAVITY_CONVERSATION_ID`), or `pinned: true` conversations (unless the user explicitly requests unpinning/archiving them).
4. **Handoff Compatibility**:
   - Always preserve `"handoff-completed"` inside `annotations.tags` whenever it is already present (because `UpdateConversation` replaces `tags` wholesale).
   - Keep trailing `[接力 #N]` on handoff hops (`hop >= 2`) so future `/handoff` runs strip `[接力 #N]` cleanly and inherit the corrected prefix + title.
5. **Transcript Over Title**: Never rename or summarize solely from the existing title or first-turn prompt; always inspect the extracted user/assistant turns from `audit` (`entries` and `recent_activity`) to catch mid-session topic drift and real outcomes.
6. **Zero Secret Leaks**: Never print or persist `ANTIGRAVITY_CSRF_TOKEN`.

## Workflow

Script path: `$HOME/.gemini/config/skills/conversation-organizer/scripts/conv_curator.py`

### Step 1: Audit, Snapshot & Extract Recent Window

For routine / scheduled daily curation + 24h work-progress review:

```bash
python3 -B "$HOME/.gemini/config/skills/conversation-organizer/scripts/conv_curator.py" audit \
  --only-needs-attention \
  --stale-hours 23.5 \
  --recent-hours 24 \
  --out-json "$HOME/.gemini/antigravity/brain/$ANTIGRAVITY_CONVERSATION_ID/scratch/conv_audit.json"
```

For a full audit of every active conversation (e.g., user requests a comprehensive reorg or taxonomy refresh), omit `--only-needs-attention`.

- Record the printed `backup_path` for Steps 3 and 4.
- `--stale-hours 23.5` ensures the previous evening's scheduled review (`one-off`, ~23.95h old due to execution time) cleanly rotates into Archive during tonight's 22:00 run.
- `--recent-hours 24` populates `recent_activity` across **all** conversations active in the past 24h (both active and archived, new and continued, automatically skipping `$ANTIGRAVITY_CONVERSATION_ID`, `daily-review`, and `auto-test` stubs) with `window_user_msgs`, `window_assistant_highlights`, `last_assistant`, turn counts, and `handoff_chains`.
- Active conversations already prefixed and tagged with `milestone`, `reference`, `presentation`, or `release` are exempted from daily `review_stale_candidate` alerts so scheduled runs stay lean, while still appearing in `recent_activity` whenever they had new turns in the last 24h.

### Step 2: Classify, Fix Drift & Write Plan JSON

Consult [references/taxonomy.md](./references/taxonomy.md) for the prefix table, tag vocabulary, and conservative archive rubric.

For each conversation needing attention in `entries` (plus any already-prefixed active conversation in `recent_activity.conversations` whose topic shifted mid-session today):
- Read its `user_msgs` / `window_user_msgs`, `window_assistant_highlights`, `last_assistant`, and `handoff` chain fields. If a long multi-turn chat's topic shift is still ambiguous, read bounded slices (`<= 200` lines) of its `transcript.jsonl` before choosing a title.
- Assign a concise title with a bracket prefix (e.g., `[Research] ...`, `[Engineering] ...`, `[Infra] ...`) and structured lowercase tags.
- For a scheduled daily run conversation itself (`$ANTIGRAVITY_CONVERSATION_ID`), set:
  - `title`: `"[工具] 每日会话整理与进展复盘 (YYYY-MM-DD)"`
  - `tags`: `["antigravity", "maintenance", "daily-review", "one-off"]`
  - `archived`: `false`
- Apply the **Conservative Lossless Policy** (default for scheduled / unattended runs):
  - **Rename + Tag**: all active conversations missing a valid prefix, missing tags, or showing title drift (including running/pinned chats — rename them cleanly while keeping `archived: false`).
  - **Lossless Archive (`archived: true`)**:
    1. Superseded handoff hops (`handoff-completed` where a newer hop exists or the handoff finished), unless `pinned: true` or `RUN_STATE_RUNNING`.
    2. Completed one-off ops, status checks, quick lookups, or prior days' `daily-review` chats with `age_hours >= 23.5`.
  - **Keep Active (`archived: false`)**:
    - Any `RUN_STATE_RUNNING`, current, or `pinned: true` conversation.
    - Active research mainline tips, key milestones, deliverables, and long-term reference guides (tag with `milestone`, `reference`, `presentation`, or `release` so future daily runs exempt them from stale alerts).

Write the update plan to `$HOME/.gemini/antigravity/brain/$ANTIGRAVITY_CONVERSATION_ID/scratch/plan.json`:

```json
{
  "updates": [
    {
      "id": "<conversation-uuid>",
      "title": "[分类] 简洁准确的中文主题",
      "tags": ["topic-tag", "lifecycle-tag"],
      "archived": false
    }
  ]
}
```

Omit `"pinned"` unless the user explicitly requested changing pin state. (If `updates` is empty during a manual run where everything is already clean, skip Step 3 and still summarize `recent_activity`.)

### Step 3: Dry-Run & Apply

Always run `--dry-run` first to trigger all fail-closed validations with zero writes, then apply:

```bash
python3 -B "$HOME/.gemini/config/skills/conversation-organizer/scripts/conv_curator.py" apply \
  --plan <plan.json> \
  --backup <backup_path> \
  --dry-run

python3 -B "$HOME/.gemini/config/skills/conversation-organizer/scripts/conv_curator.py" apply \
  --plan <plan.json> \
  --backup <backup_path>
```

`apply` automatically skips exact no-ops and aborts before any RPC if any safety invariant fails.

### Step 4: Verify, Tally Statistics & Review Work Progress

Run `verify` with `--recent-hours 24` so category statistics reflect the newly applied `[分类]` prefixes, tags, and archive states:

```bash
python3 -B "$HOME/.gemini/config/skills/conversation-organizer/scripts/conv_curator.py" verify \
  --backup <backup_path> \
  --recent-hours 24 \
  --out-json "$HOME/.gemini/antigravity/brain/$ANTIGRAVITY_CONVERSATION_ID/scratch/conv_verify.json"
```

Confirm all hard safety invariants:
- `total_after >= total_before` (0 deleted)
- `dropped_handoff_completed == 0`
- `archived_running == 0`
- `unprefixed_active == []`

Deliver a structured, concise Chinese report (never use the middle dot `·` as a separator) with four sections:

1. **今日会话统计（过去 24 小时）**
   - 引用 `conv_verify.json` 中 `recent_activity` 的精确统计：活跃交互会话数（新建 `new_count` 条 / 存量续接 `continued_count` 条；当前活跃 `active_count` 条 / 已归档 `archived_count` 条 / 运行中 `running_count` 条）、用户指令总轮次（`window_user_turns`）与助手回复轮次（`window_assistant_turns`）、涉及接力链数量（`handoff_chains`）。
   - 按 `[分类]` 展示会话数与用户交互轮次分布（`prefix_breakdown`），直观呈现今日精力投入结构。
2. **今日工作进展复盘**
   - 结合 `conv_audit.json` / `conv_verify.json` 中 `recent_activity.conversations` 的真实对话内容（`window_user_msgs`、`window_assistant_highlights`、`last_assistant`），按业务主线（如科研实验、框架与基建、效率工具、课程与杂项）归纳**今日实际达成的结论、关键指标、修复问题或交付产物**，每项附上可点击的 `[标题](conversation://<id>)` 链接。
   - 同一接力链（`chain`）在窗口内的多跳会话合并为一条连续进展叙述（如注明接力跳数推进与最终落点），不重复堆砌中间跳。
   - 若过去 24 小时 `conversation_count == 0`，仅简短说明过去 24 小时无新增工作会话活动，绝不臆造进展。
3. **进行中与明日待跟进**
   - 提炼仍在后台运行的任务（`is_running: true`）、实验待回收结果或对话末尾遗留的下一步动作（附 `conversation://<id>` 链接）；若全部闭环则一句话注明。
4. **会话整理与安全校验摘要**
   - 汇总本次标题/标签修正与无损归档明细、总会话与活跃会话前后变化（`活跃前 -> 活跃后` / `本次归档`）、安全护栏校验结果及备份快照 `file://` 链接。

## Scheduled / Unattended Runs

When invoked from the recurring daily schedule:
1. Run Step 1 with `--only-needs-attention --stale-hours 23.5 --recent-hours 24`.
2. Strictly follow the **Conservative Lossless Policy** (never archive running, current, pinned, or active milestone/reference chats).
3. Always include both the **24h conversation statistics + work-progress review** and the **curation verification summary** so the daily conversation serves as a scannable end-of-day work log.
4. If the local `ConversationService` RPC returns a sandbox/connection error, report the exact failure cleanly instead of bypassing or retrying destructively.

## Reference & Tests

- Classification taxonomy, tags, and drift checklist: [references/taxonomy.md](./references/taxonomy.md)
- Unit test suite (offline): `python3 -B -m unittest discover -s "$HOME/.gemini/config/skills/conversation-organizer/scripts" -v`
