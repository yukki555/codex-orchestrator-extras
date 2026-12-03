# Conversation Taxonomy & Archiving Rubric (Template)

Customize the prefix table and tag vocabulary below to match your own research tracks, engineering projects, and operational workflows.

## 1. Title Prefix Convention

Format: `[Category] Concise Topic Summary` (append ` [接力 #N]` on handoff hops `>= 2`).

| Prefix | Scope | Example Tags |
| :--- | :--- | :--- |
| `[Research]` | Active research experiments, model ablations, benchmark analysis, paper drafts | `research`, `experiment`, `ablation`, `paper` |
| `[Engineering]` | Codebase features, refactors, debugging, test suites | `engineering`, `debug`, `refactor`, `release` |
| `[框架]` | Agent orchestration, plugins, skills (`codex-orchestrator`, `local-toolkit`, etc.) | `codex-orchestrator`, `plugin`, `skill`, `release` |
| `[运维]` | Cloud GPU/PPU clusters, PAI DLC/DSW ops, SSH, storage audits, keepalive daemons | `infra`, `aliyun-pai`, `storage-audit`, `ops` |
| `[工具]` | Local productivity scripts, daily conversation reviews, automation setup | `antigravity`, `maintenance`, `daily-review` |
| `[学习]` | Coursework, reading notes, concept explanations, quick Q&A | `study`, `notes`, `one-off` |

## 2. Tag Vocabulary (Lowercase Kebab-Case)

Combine 2–4 tags per conversation:
- **Domain / project tag**: `research`, `engineering`, `codex-orchestrator`, `aliyun-pai`, `storage-audit`, `infra`, `antigravity`, `study`
- **Lifecycle / status tag**:
  - `handoff-completed` — **MUST NEVER BE DROPPED** once present
  - `milestone`, `reference`, `presentation`, `release` — exempts active threads from daily stale alerts
  - `one-off`, `daily-review`, `maintenance` — eligible for conservative lossless archival after `age_hours >= 23.5`

## 3. Conservative Lossless Archiving Rubric

1. **Always Keep Active (`archived: false`)**:
   - Any conversation with `RUN_STATE_RUNNING`, the current `$ANTIGRAVITY_CONVERSATION_ID`, or `pinned: true`.
   - Active project mainline tips, deliverables, milestones, or long-term reference guides.
2. **Archive Safely (`archived: true`)**:
   - Superseded handoff hops (`handoff-completed` with a newer hop in the chain).
   - Completed one-off lookups, status checks, or prior days' `daily-review` threads older than `23.5` hours.
3. **Never Delete**: Always archive rather than delete; every `apply` must reference a valid `audit` backup snapshot.

## 4. Title Drift Checklist

1. Compare the current title against `window_user_msgs`, `window_assistant_highlights`, and `last_assistant`.
2. Catch mid-session pivots (e.g., started as a quick status check, evolved into a multi-file bug fix).
3. On multi-hop handoff chains (`hop >= 2`), verify whether the latest hop pivoted to a new sub-task while preserving the trailing `[接力 #N]` marker.
4. Rewrite vague auto-generated titles into scannable `[Category] Concise Topic` format while keeping key identifiers and version numbers intact.
