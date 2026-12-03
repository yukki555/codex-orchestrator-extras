# Conversation Organizer (`conv_curator.py`)

A lossless, transcript-verified curation and daily progress review skill for **Google Antigravity** conversations. It pairs naturally with [`codex-orchestrator`](https://github.com/yukki555/codex-orchestrator)'s `/handoff` chains—keeping multi-hop threads consistently titled, tagged, and archived without ever deleting history.

## Highlights

- **Zero Deletion & Backup-First**: Never calls `DeleteConversation`; `apply` refuses to mutate unless a valid backup snapshot from `audit` exists.
- **Handoff Chain Aware**: Preserves `"handoff-completed"` tags and trailing `[接力 #N]` hop suffixes so subsequent `/handoff` runs inherit clean titles.
- **Live & Pinned Protection**: Never archives running (`RUN_STATE_RUNNING`), current, or pinned conversations.
- **24-Hour Work Digest**: Extracts activity metrics, turn counts, and per-category breakdowns for an automated nightly review sidecar.

## Prerequisites

- **Python 3.9+** (standard library only)
- Local Antigravity `ConversationService` environment (for live curation; unit tests run fully offline)

## Install

From the repository root:

```bash
./install.sh --only conversation-organizer
```

To enable an automated nightly schedule, copy [`../../docs/examples/daily-conversation-organizer.sidecar.example.json`](../../docs/examples/daily-conversation-organizer.sidecar.example.json) to `~/.gemini/config/sidecars/daily-conversation-organizer/sidecar.json` and replace `/Users/YOUR_USER` with your actual home directory.

## Quick Start

```bash
CURATOR=~/.gemini/config/skills/conversation-organizer/scripts/conv_curator.py

# 1. Incremental audit + backup snapshot + 24h activity extraction
python3 -B "$CURATOR" audit --only-needs-attention --stale-hours 23.5 --recent-hours 24 \
  --out-json /tmp/conv_audit.json

# 2. Dry-run and apply an update plan
python3 -B "$CURATOR" apply --plan /tmp/plan.json --backup /path/to/backup.json --dry-run
python3 -B "$CURATOR" apply --plan /tmp/plan.json --backup /path/to/backup.json

# 3. Verify all safety invariants post-apply
python3 -B "$CURATOR" verify --backup /path/to/backup.json --recent-hours 24 \
  --out-json /tmp/conv_verify.json
```

## Customization

Edit [`references/taxonomy.md`](./references/taxonomy.md) to define your own `[Category]` prefixes and lowercase tag vocabulary.

## Verification

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -B -m unittest discover -s scripts -p 'test_*.py' -v
```
