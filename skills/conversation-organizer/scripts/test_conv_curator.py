"""Offline tests for the conversation curator CLI and Connect transport."""

from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
import io
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

import conv_curator as curator


NOW = "2026-11-30T12:00:00Z"
ADDRESS = "offline.invalid:12345"
TOKEN = "test-csrf-secret-not-for-output"


def conversation(cid, title="[Work] Example", tags=("work",), archived=False, pinned=False,
                 run_state="RUN_STATE_IDLE", updated=None, created=None, metadata_tags=()):
    return {
        "id": cid,
        "annotations": {"title": title, "tags": list(tags), "archived": archived, "pinned": pinned},
        "state": {"runState": run_state, "updateTime": updated},
        "metadata": {"createTime": created, "tags": list(metadata_tags)},
    }


def update(cid, title="[Work] Revised", tags=("work",), archived=False, **extra):
    return {"id": cid, "title": title, "tags": list(tags), "archived": archived, **extra}


class MemoryTransport:
    """Record Connect requests and merge updates into a local conversation list."""

    def __init__(self, conversations=(), pages=None):
        self.conversations = deepcopy(list(conversations))
        self.pages = pages
        self.requests = []
        self.fail_update = None

    def __call__(self, url, headers, payload):
        method = url.rsplit("/", 1)[-1]
        self.requests.append((method, url, dict(headers), deepcopy(payload)))
        if method == "ListConversations":
            if self.pages is not None:
                return deepcopy(self.pages[payload.get("pageToken")])
            return {"conversations": deepcopy(self.conversations)}
        if method == "UpdateConversation":
            cid = payload["conversationId"]
            if cid == self.fail_update:
                raise OSError("Failed request headers contained " + headers["x-antigravity-csrf-token"])
            row = next(row for row in self.conversations if row["id"] == cid)
            row["annotations"].update(deepcopy(payload["annotations"]))
            return {}
        raise AssertionError("Unexpected RPC method")

    @property
    def writes(self):
        return [payload for method, _, _, payload in self.requests if method == "UpdateConversation"]


class CuratorTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.app_data = self.directory / "app-data"
        self.backup = self.directory / "backup.json"
        self.plan = self.directory / "plan.json"
        self.env = {
            "ANTIGRAVITY_LS_ADDRESS": ADDRESS,
            "ANTIGRAVITY_CSRF_TOKEN": TOKEN,
            "ANTIGRAVITY_APP_DATA_DIR": str(self.app_data),
        }
        environment = patch.dict(os.environ, self.env, clear=True)
        environment.start()
        self.addCleanup(environment.stop)
        network = patch.object(curator.urllib.request, "build_opener", side_effect=AssertionError("network attempt"))
        self.network = network.start()
        self.addCleanup(network.stop)
        self.addCleanup(self.network.assert_not_called)

    def run_cli(self, transport, *args):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = curator.main(args, transport=transport)
        output, errors = stdout.getvalue(), stderr.getvalue()
        self.assertNotIn(TOKEN, output)
        self.assertNotIn(TOKEN, errors)
        return code, output, errors

    def success_json(self, transport, *args):
        code, output, errors = self.run_cli(transport, *args)
        self.assertEqual((code, errors), (0, ""))
        return json.loads(output)

    def put_json(self, path, value):
        path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")

    def set_plan(self, updates, transport, envelope=False):
        self.put_json(self.plan, {"updates": updates} if envelope else updates)
        self.put_json(self.backup, transport.conversations)

    def apply_args(self, *args):
        return ("apply", "--plan", str(self.plan), "--backup", str(self.backup), *args)

    def audit_args(self, *args):
        return ("audit", "--format", "json", "--now-utc", NOW, *args)

    def verify_args(self, *args):
        return ("verify", "--backup", str(self.backup), "--format", "json", *args)

    def transcript(self, cid, *events):
        path = self.app_data / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
        path.parent.mkdir(parents=True)
        payload = [event if isinstance(event, str) else json.dumps(event) for event in events]
        path.write_text("\n".join(payload), encoding="utf-8")

    def test_audit_paginates_and_writes_raw_backup_and_json_report(self):
        first = conversation("first", title="[Work] One")
        second = conversation("second", title="[Work] Two", archived=True)
        transport = MemoryTransport(pages={
            None: {"conversations": [first], "nextPageToken": "second-page"},
            "second-page": {"conversations": [second], "nextPageToken": ""},
        })
        output_file = self.directory / "reports" / "audit.json"
        report = self.success_json(transport, *self.audit_args("--out-json", str(output_file)))

        self.assertEqual([payload for _, _, _, payload in transport.requests], [
            {"includeArchived": True, "pageSize": 100},
            {"includeArchived": True, "pageSize": 100, "pageToken": "second-page"},
        ])
        method, url, headers, _ = transport.requests[0]
        self.assertEqual(method, "ListConversations")
        self.assertEqual(url, f"http://{ADDRESS}/product.v1.ConversationService/ListConversations")
        self.assertEqual(headers, {
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": TOKEN,
        })
        path = self.app_data / "backups" / "conversation-organizer" / "backup_before_reorg_20261130_120000.json"
        self.assertEqual(Path(report["backup_path"]), path)
        raw = path.read_text(encoding="utf-8")
        self.assertEqual(json.loads(raw), [first, second])
        self.assertNotIn(TOKEN, raw)
        self.assertEqual(json.loads(output_file.read_text(encoding="utf-8")), report)
        self.assertEqual([entry["id"] for entry in report["entries"]], ["first"])
        self.assertEqual((report["total"], report["active"], report["archived"]), (2, 1, 1))
        self.assertEqual(report["prefix_counts"], {"Work": 1})
        self.assertNotIn("recent_activity", report)
        self.assertEqual(list(path.parent.iterdir()), [path])

    def test_pagination_stops_on_empty_page_and_can_exclude_archived(self):
        transport = MemoryTransport(pages={
            None: {"conversations": [conversation("first")], "nextPageToken": "empty"},
            "empty": {"conversations": [], "nextPageToken": "must-not-fetch"},
        })
        client = curator.ConversationClient(ADDRESS, TOKEN, transport)
        rows = curator.list_all_conversations(client, include_archived=False)
        self.assertEqual([row["id"] for row in rows], ["first"])
        self.assertEqual(len(transport.requests), 2)
        self.assertTrue(all(payload["includeArchived"] is False for _, _, _, payload in transport.requests))

    def test_transcript_sampling_cleaning_and_missing_log(self):
        transport = MemoryTransport([conversation("logged"), conversation("missing"), conversation("short")])
        self.transcript(
            "logged",
            {"type": "USER_INPUT", "content": "Prelude <USER_REQUEST> one\n\t two </USER_REQUEST> trailing"},
            "{malformed json",
            "null",
            {"type": "USER_REQUEST", "text": "  repeat  "},
            {"type": "USER_INPUT", "text": "repeat"},
            {"type": "USER_INPUT", "text": "four"},
            {"type": "USER_INPUT", "text": "omit this middle message"},
            {"type": "USER_INPUT", "text": "six"},
            {"type": "USER_INPUT", "text": "z" * 270},
            {"type": "USER_INPUT", "text": "  "},
            {"type": "PLANNER_RESPONSE", "text": "first response"},
            {"type": "PLANNER_RESPONSE", "content": "latest\n " + "x" * 400},
            {"type": "PLANNER_RESPONSE", "text": "\t"},
            {"type": "TOOL_OUTPUT", "text": "irrelevant"},
        )
        self.transcript("short", *({"type": "USER_INPUT", "text": str(i)} for i in range(5)))
        report = self.success_json(transport, *self.audit_args("--no-backup"))
        logged, missing, short = report["entries"]
        self.assertEqual(logged["user_msgs"], ["one two", "repeat", "repeat", "four", "six", "z" * 260])
        self.assertEqual(logged["user_msg_count"], 7)
        self.assertEqual(logged["last_assistant"], ("latest " + "x" * 400)[:360])
        self.assertEqual((missing["user_msgs"], missing["user_msg_count"], missing["last_assistant"]), ([], 0, ""))
        self.assertEqual(short["user_msgs"], ["0", "1", "2", "3", "4"])
        self.assertIsNone(report["backup_path"])
        self.assertFalse((self.app_data / "backups").exists())

    def test_audit_recent_activity_filters_conversations_and_samples_window_turns(self):
        window_start = "2026-11-29T12:00:00Z"
        old = "2026-11-29T11:59:59Z"
        latest = "2026-11-30T11:00:00Z"
        transport = MemoryTransport([
            conversation("clean", "[ProjectA] New", ("shared", "milestone"),
                         updated=latest, created="2026-11-30T10:45:00Z",
                         metadata_tags=("chain:track-z", "hop:3")),
            conversation("current", updated=latest),
            conversation("weekly-stub", tags=("daily-review",), archived=True, updated=latest),
            conversation("older-active", updated=old, created=latest),
            conversation("older-clean", "[RSI] Old Milestone", ("milestone",), updated=old),
            conversation("test-title", "[测试] Manual check", updated=latest),
            conversation("test-tag", tags=("auto-test",), updated=latest),
            conversation("older-archived", archived=True, updated=old),
            conversation("archive", "[ProjectA] Continued", ("shared", "research", "research"),
                         archived=True, pinned=True, updated=latest, created=old,
                         metadata_tags=("chain:track-z", "hop:1")),
            conversation("maintenance", "[工具] 每日会话整理", updated=latest),
            conversation("running", "Untitled", ("research",), run_state="RUN_STATE_RUNNING",
                         updated="2026-11-30T10:00:00Z", metadata_tags=("chain:track-z", "hop:3")),
            conversation("boundary", "[工具] Export", ("shared", "tooling"),
                         updated="bad", created=window_start, metadata_tags=("chain:alpha", "hop:bad")),
            conversation("undated", updated="bad"),
        ])
        replies = [f"Reply {number} " + ("details " * 50).strip() for number in range(5)]
        self.transcript(
            "archive",
            "{malformed", "null", "[]",
            {"type": "USER_INPUT", "text": "old request", "created_at": old},
            {"type": "PLANNER_RESPONSE", "text": "Old response " * 10, "created_at": old},
            {"type": "USER_INPUT", "text": 7, "content": "Start <USER_REQUEST> one\n two </USER_REQUEST>",
             "created_at": "2026-11-29T13:00:00+01:00"},
            *({"type": "USER_REQUEST", "text": f"Request {number}", "created_at": latest}
              for number in range(2, 7)),
            {"type": "USER_INPUT", "text": "z" * 270, "created_at": latest},
            {"type": "USER_INPUT", "text": " "},
            {"type": "USER_INPUT", "content": ["unsupported"]},
            {"type": "TOOL_OUTPUT", "text": "ignored"},
            *({"type": "PLANNER_RESPONSE", "content": reply, "created_at": "2026-11-30T12:01:00Z"}
              for reply in (replies[0], replies[1], replies[0], "OK", *replies[2:])),
        )
        self.transcript("clean", {"type": "USER_INPUT", "text": "fallback user"},
                        *({"type": "PLANNER_RESPONSE", "text": reply} for reply in ("OK", "OK", "Done")))
        self.transcript("boundary", {"type": "USER_INPUT", "text": "Export", "created_at": 0})
        self.transcript("older-active", {"type": "USER_INPUT", "text": "older active msg"},
                        {"type": "PLANNER_RESPONSE", "text": "older active reply"})

        open_path = Path.open

        def guarded_open(path, *args, **kwargs):
            if path.name == "transcript.jsonl":
                self.assertNotIn(path.parts[-4], {"older-clean", "older-archived", "undated"})
            return open_path(path, *args, **kwargs)

        with patch.object(Path, "open", guarded_open):
            report = self.success_json(
                transport, *self.audit_args("--no-backup", "--only-needs-attention", "--recent-hours", "24",
                                            "--now-utc", "2026-11-30T20:00:00+08:00",
                                            "--current-conv-id", "current"),
            )

        entries = {entry["id"]: entry for entry in report["entries"]}
        self.assertNotIn("clean", entries)
        self.assertNotIn("older-clean", entries)
        self.assertEqual(entries["older-active"]["suggested_action"], "review_stale_candidate")
        self.assertEqual(entries["older-active"]["user_msgs"], ["older active msg"])
        self.assertEqual(entries["older-active"]["last_assistant"], "older active reply")
        activity = report["recent_activity"]
        archive, clean, running, boundary = activity["conversations"]
        self.assertEqual([row["id"] for row in activity["conversations"]], ["archive", "clean", "running", "boundary"])
        self.assertEqual(archive, {
            "id": "archive", "title": "[ProjectA] Continued", "prefix": "ProjectA",
            "tags": ["shared", "research", "research"], "archived": True, "pinned": True, "is_running": False,
            "created_in_window": False, "age_hours": 1.0, "handoff": {"chain": "track-z", "hop": 1},
            "user_msg_count": 8, "window_user_msg_count": 7, "window_assistant_msg_count": 7,
            "window_user_msgs": ["one two", "Request 2", "Request 3", "Request 4", "Request 6", "z" * 260],
            "window_assistant_highlights": [replies[index][:320] for index in (0, 2, 4)],
            "last_assistant": replies[-1][:360],
        })
        self.assertTrue(clean["created_in_window"])
        self.assertEqual(clean["window_user_msgs"], ["fallback user"])
        self.assertEqual(clean["window_assistant_highlights"], ["OK", "Done"])
        self.assertEqual(clean["window_assistant_msg_count"], 3)
        self.assertTrue(running["is_running"])
        self.assertEqual(running["window_user_msgs"], [])
        self.assertEqual(running["last_assistant"], "")
        self.assertTrue(boundary["created_in_window"])
        self.assertEqual(boundary["age_hours"], 24.0)
        self.assertEqual(boundary["window_user_msgs"], ["Export"])
        self.assertEqual({key: value for key, value in activity.items() if key != "conversations"}, {
            "window_hours": 24.0, "window_start_utc": window_start, "window_end_utc": NOW,
            "conversation_count": 4, "new_count": 2, "continued_count": 2,
            "active_count": 3, "archived_count": 1, "running_count": 1,
            "window_user_turns": 9, "window_assistant_turns": 10,
            "prefix_breakdown": [
                {"prefix": "ProjectA", "conversations": 2, "active": 1, "archived": 1,
                 "user_turns": 8, "assistant_turns": 10},
                {"prefix": "工具", "conversations": 1, "active": 1, "archived": 0,
                 "user_turns": 1, "assistant_turns": 0},
                {"prefix": "未分类", "conversations": 1, "active": 1, "archived": 0,
                 "user_turns": 0, "assistant_turns": 0},
            ],
            "tag_counts": {"shared": 3, "research": 2, "milestone": 1, "tooling": 1},
            "handoff_chains": [
                {"chain": "track-z", "conversation_ids": ["archive", "clean", "running"], "hops": [1, 3],
                 "latest_id": "archive", "latest_title": "[ProjectA] Continued", "is_running": True},
                {"chain": "alpha", "conversation_ids": ["boundary"], "hops": [],
                 "latest_id": "boundary", "latest_title": "[工具] Export", "is_running": False},
            ],
            "skipped_system_ids": ["current", "maintenance", "test-tag", "test-title", "weekly-stub"],
        })
        self.assertEqual(list(activity["tag_counts"]), ["shared", "research", "milestone", "tooling"])
        markdown = curator.markdown_report(report, "audit")
        self.assertIn("| clean | [ProjectA] New | Active | New | 1 | 1.00 |", markdown)
        self.assertIn("| running | Untitled | Running | Continued | 0 | 2.00 |", markdown)

    def test_window_transcript_rejects_unsafe_ids_and_retains_last_assistant_outside_window(self):
        start = curator.parse_time(NOW)
        with patch.object(Path, "open") as open_path:
            for cid in (".", "..", "parent/child", "parent\\child", "null\0byte"):
                with self.subTest(cid=cid):
                    summary = curator.transcript_window_summary(self.app_data, cid, start)
                    self.assertEqual(summary["window_user_msgs"], [])
                    self.assertEqual(summary["window_assistant_highlights"], [])
            open_path.assert_not_called()

        self.transcript("old-reply", {"type": "PLANNER_RESPONSE", "text": "all-time reply",
                                      "created_at": "2026-11-30T11:59:59Z"})
        self.assertEqual(curator.transcript_window_summary(self.app_data, "old-reply", start), {
            "user_msg_count": 0, "window_user_msg_count": 0, "window_assistant_msg_count": 0,
            "window_user_msgs": [], "window_assistant_highlights": [], "last_assistant": "all-time reply",
        })

    def test_handoff_detects_newer_chain_hop_and_source_link_among_active_chats(self):
        transport = MemoryTransport([
            conversation("first-hop", tags=("handoff-completed",), metadata_tags=("chain:demo", "hop:1")),
            conversation("second-hop", metadata_tags=("chain:demo", "hop:2", "handoff_mode:manual")),
            conversation("third-hop", metadata_tags=("chain:demo", "hop:3"), archived=True),
            conversation("12345678-source", metadata_tags=("hop:1",)),
            conversation("linked", metadata_tags=("from:12345678", "hop:bad", "handoff:auto")),
            conversation("selflink-only", metadata_tags=("from:selflink",)),
        ])
        entries = {row["id"]: row for row in self.success_json(
            transport, *self.audit_args("--no-backup")
        )["entries"]}
        self.assertTrue(entries["first-hop"]["chain_has_newer_active_hop"])
        self.assertTrue(entries["first-hop"]["has_handoff_completed"])
        self.assertEqual(entries["first-hop"]["suggested_action"], "archive_handoff_hop")
        self.assertTrue(entries["first-hop"]["needs_attention"])
        self.assertFalse(entries["second-hop"]["chain_has_newer_active_hop"])
        self.assertEqual(entries["second-hop"]["handoff"], {"chain": "demo", "hop": 2, "handoff_mode": "manual"})
        self.assertTrue(entries["12345678-source"]["chain_has_newer_active_hop"])
        self.assertEqual(entries["linked"]["handoff"], {"from_id": "12345678", "handoff_mode": "auto"})
        self.assertFalse(entries["selflink-only"]["chain_has_newer_active_hop"])
        self.assertNotIn("third-hop", entries)

    def test_triage_protects_conversations_and_filters_attention_without_changing_counts(self):
        transport = MemoryTransport([
            conversation("running", title="Running", run_state="RUN_STATE_RUNNING", tags=("handoff-completed",)),
            conversation("pinned", title="Pinned", pinned=True, tags=()),
            conversation("current", title="[Work] Current", pinned=True, tags=()),
            conversation("clean", title="[Work] Clean"),
            conversation("rename", title="[Work] Untagged", tags=()),
            conversation("stale", updated="2026-11-29T07:00:00.123456789+02:00",
                         created="2026-11-01T00:00:00Z"),
            conversation("fallback", updated="bad timestamp", created="2026-11-30T11:15:00Z"),
            conversation("archived", title="Old", archived=True),
        ])
        args = self.audit_args("--no-backup", "--current-conv-id", "current")
        full = self.success_json(transport, *args)
        entries = {row["id"]: row for row in full["entries"]}
        self.assertEqual({key: row["suggested_action"] for key, row in entries.items()}, {
            "running": "protect_running", "pinned": "protect_pinned", "current": "protect_running",
            "clean": "keep_clean", "rename": "review_rename", "stale": "review_stale_candidate",
            "fallback": "keep_clean",
        })
        self.assertTrue(entries["running"]["is_running"])
        self.assertTrue(entries["pinned"]["is_pinned"])
        self.assertTrue(entries["current"]["is_current"])
        self.assertTrue(entries["current"]["is_pinned"])
        self.assertIsNone(entries["clean"]["age_hours"])
        self.assertEqual(entries["stale"]["age_hours"], 31.0)
        self.assertEqual(entries["fallback"]["age_hours"], 0.75)
        self.assertEqual(entries["clean"]["prefix"], "Work")
        self.assertFalse(entries["pinned"]["has_prefix"])
        self.assertIsNone(entries["pinned"]["prefix"])

        attention = self.success_json(transport, *args, "--only-needs-attention")
        self.assertEqual(
            [row["id"] for row in attention["entries"]], ["running", "pinned", "current", "rename", "stale"]
        )
        self.assertTrue(all(row["needs_attention"] for row in attention["entries"]))
        self.assertEqual(attention["prefix_counts"], full["prefix_counts"])
        self.assertEqual(attention["active"], 7)
        relaxed = self.success_json(transport, *args, "--stale-hours", "31.01", "--only-needs-attention")
        self.assertNotIn("stale", [row["id"] for row in relaxed["entries"]])
        boundary = self.success_json(transport, *args, "--stale-hours", "31", "--only-needs-attention")
        self.assertIn("stale", [row["id"] for row in boundary["entries"]])

    def test_cli_overrides_environment_and_uses_current_scratch_for_backup(self):
        self.transcript("cli-current", {"type": "USER_INPUT", "text": "Uses overridden app data"})
        os.environ.update(ANTIGRAVITY_CONVERSATION_ID="env-current",
                          ANTIGRAVITY_APP_DATA_DIR=str(self.directory / "unused"))
        transport = MemoryTransport([conversation("cli-current"), conversation("env-current")])
        override_token = "override-csrf-test-secret"
        report = self.success_json(
            transport, "--ls-address", "override.invalid:80", "--csrf-token=" + override_token,
            *self.audit_args("--app-data-dir", str(self.app_data), "--current-conv-id", "cli-current")
        )
        path = Path(report["backup_path"])
        self.assertEqual(path.parent, self.app_data / "brain" / "cli-current" / "scratch")
        self.assertEqual(report["entries"][0]["user_msgs"], ["Uses overridden app data"])
        self.assertTrue(report["entries"][0]["is_current"])
        self.assertFalse(report["entries"][1]["is_current"])
        self.assertTrue(transport.requests[0][1].startswith("http://override.invalid:80/"))
        self.assertEqual(transport.requests[0][2]["x-antigravity-csrf-token"], override_token)
        self.assertNotIn(override_token, path.read_text(encoding="utf-8"))
        self.assertNotIn(override_token, json.dumps(report))

    def test_audit_markdown_custom_backup_and_atomic_replace_failure(self):
        transport = MemoryTransport([conversation("one", title="[Work] A | B")])
        self.transcript("one", {"type": "USER_INPUT", "text": "Inspect this chat"})
        directory = self.directory / "custom"
        args = ("audit", "--now-utc", NOW, "--backup-dir", str(directory))
        code, output, errors = self.run_cli(transport, *args)
        self.assertEqual((code, errors), (0, ""))
        self.assertIn("# Conversation audit", output)
        self.assertIn(r"A \| B", output)
        self.assertIn("Inspect this chat", output)
        self.assertIn("Work (1)", output)
        path = directory / "backup_before_reorg_20261130_120000.json"
        original = path.read_bytes()
        transport.conversations[0]["annotations"]["title"] = "[Work] New"
        with patch.object(curator.os, "replace", side_effect=OSError("replace failed")):
            code, output, errors = self.run_cli(transport, *args)
        self.assertEqual((code, output), (1, ""))
        self.assertIn("replace failed", errors)
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(list(directory.iterdir()), [path])

    def test_bad_now_is_rejected_before_listing_or_writing(self):
        transport = MemoryTransport()
        code, output, errors = self.run_cli(transport, "audit", "--now-utc", "2026-11-30T12:00:00")
        self.assertEqual((code, output, transport.requests), (1, "", []))
        self.assertIn("RFC 3339", errors)

    def test_recent_activity_rejects_invalid_options_before_creating_client(self):
        transport = MemoryTransport()
        self.put_json(self.backup, [])
        for command_args in (self.audit_args("--no-backup"), self.verify_args()):
            cases = [
                (("--recent-hours", value), "--recent-hours must be a positive number.\n")
                for value in ("0", "-5", "nan", "inf")
            ]
            cases.append((("--now-utc", "bad"), "--now-utc must be an RFC 3339 timestamp with an offset.\n"))
            for flags, message in cases:
                with self.subTest(command=command_args[0], flags=flags):
                    with patch.object(curator, "ConversationClient") as client:
                        result = self.run_cli(transport, *command_args, *flags)
                    self.assertEqual(result, (1, "", message))
                    client.assert_not_called()
        self.assertEqual(transport.requests, [])

    def test_audit_refuses_to_persist_a_response_containing_the_secret(self):
        transport = MemoryTransport([conversation("id", title="[Work] " + TOKEN)])
        code, output, errors = self.run_cli(transport, *self.audit_args())
        self.assertEqual((code, output), (1, ""))
        self.assertIn("contains a CSRF token", errors)
        self.assertFalse(self.app_data.exists())
        report = self.success_json(transport, *self.audit_args("--no-backup"))
        self.assertEqual(report["entries"][0]["title"], "[Work] [redacted]")

    def test_apply_requires_readable_nonempty_backup_before_rpc(self):
        transport = MemoryTransport([conversation("one")])
        self.put_json(self.plan, [update("one")])
        for invalid in (None, "{truncated", "[]", "{}", "null"):
            with self.subTest(backup=invalid):
                if invalid is not None:
                    self.backup.write_text(invalid, encoding="utf-8")
                code, output, errors = self.run_cli(transport, *self.apply_args())
                self.assertEqual((code, output), (1, ""))
                self.assertIn("backup", errors.lower())
                self.assertEqual(transport.writes, [])
                self.assertEqual(transport.requests, [])

    def test_apply_fails_closed_for_every_invalid_item_after_a_valid_item(self):
        live = [
            conversation("valid"),
            conversation("tagged", tags=("work", "handoff-completed")),
            conversation("running", run_state="RUN_STATE_RUNNING"),
            conversation("current"),
            conversation("pinned", pinned=True),
            conversation("hop", title="[Work] Old [接力 #3]", metadata_tags=("hop:3",)),
            conversation("normal"),
        ]
        cases = (
            ("unknown", [update("missing")], "unknown conversation id"),
            ("handoff tag", [update("tagged")], "drop handoff-completed"),
            ("running", [update("running", archived=True)], "cannot archive a running or current"),
            ("current", [update("current", archived=True)], "cannot archive a running or current"),
            ("pinned", [update("pinned", archived=True, pinned=False)], "cannot archive a pinned"),
            ("hop", [update("hop")], "must end with [接力 #3]"),
            ("wrong hop suffix", [update("hop", title="[Work] Wrong [接力 #2]")], "must end with [接力 #3]"),
            ("duplicates", [update("normal"), update("normal")], "duplicate id"),
            ("empty title", [update("normal", title="")], "non-empty title"),
            ("blank title", [update("normal", title="   ")], "non-empty title"),
            ("empty tags", [update("normal", tags=())], "non-empty list"),
            ("blank tag", [update("normal", tags=("work", " "))], "non-empty list"),
            ("invalid tag", [update("normal", tags=(2,))], "non-empty list"),
            ("missing id", [{"title": "new", "tags": ["tag"], "archived": False}], "non-empty id"),
            ("invalid archived", [update("normal", archived=1)], "archived to be a boolean"),
            ("invalid pinned", [update("normal", pinned=None)], "pinned to be a boolean"),
            ("invalid suffix override", [update("hop", allow_drop_hop_suffix="true")], "allow_drop_hop_suffix to be a boolean"),
            ("non-object update", ["bad"], "must be an object"),
        )
        os.environ["ANTIGRAVITY_CONVERSATION_ID"] = "current"
        for label, bad_updates, expected in cases:
            with self.subTest(label=label):
                transport = MemoryTransport(live)
                self.set_plan([update("valid")] + bad_updates, transport)
                code, output, errors = self.run_cli(transport, *self.apply_args())
                self.assertEqual((code, output), (1, ""))
                self.assertIn(expected, errors)
                self.assertEqual(transport.writes, [])
                self.assertEqual(transport.conversations, live)
                self.assertTrue(transport.requests[0][3]["includeArchived"])

    def test_apply_reports_multiple_validation_errors_together(self):
        transport = MemoryTransport([conversation("valid")])
        self.set_plan([update("valid"), update("missing", title="", tags=())], transport, envelope=True)
        code, output, errors = self.run_cli(transport, *self.apply_args("--dry-run"))
        self.assertEqual((code, output, transport.writes), (1, "", []))
        for expected in ("unknown conversation id", "non-empty title", "non-empty list"):
            self.assertIn(expected, errors)

    def test_apply_dry_run_live_update_and_idempotent_retry(self):
        transport = MemoryTransport([
            conversation("rename-pinned", pinned=True),
            conversation("archive", tags=("work", "handoff-completed")),
            conversation("unarchive", archived=True),
            conversation("noop"),
        ])
        updates = [
            update("rename-pinned", tags=("work", "work", "new")),
            update("archive", tags=("work", "handoff-completed"), archived=True),
            update("unarchive", title="[Work] Revived", pinned=True),
            update("noop", title="[Work] Example"),
        ]
        self.set_plan(updates, transport, envelope=True)
        dry_run = self.success_json(transport, *self.apply_args("--dry-run"))
        self.assertEqual(transport.writes, [])
        self.assertEqual(dry_run, {
            "dry_run": True, "updated": 0, "skipped_noop": 1, "planned": 3,
            "archived_now": 1, "kept_active": 2,
            "planned_changes": [
                {"conversationId": "rename-pinned", "annotations": {
                    "title": "[Work] Revised", "tags": ["work", "new"], "archived": False}},
                {"conversationId": "archive", "annotations": {
                    "title": "[Work] Revised", "tags": ["work", "handoff-completed"], "archived": True}},
                {"conversationId": "unarchive", "annotations": {
                    "title": "[Work] Revived", "tags": ["work"], "archived": False, "pinned": True}},
            ],
        })

        applied = self.success_json(transport, *self.apply_args())
        self.assertEqual(applied, {
            "dry_run": False, "updated": 3, "skipped_noop": 1, "archived_now": 1, "kept_active": 2,
        })
        self.assertEqual(transport.writes, dry_run["planned_changes"])
        self.assertTrue(transport.conversations[0]["annotations"]["pinned"])
        self.assertTrue(transport.conversations[2]["annotations"]["pinned"])
        self.assertNotIn(TOKEN, self.backup.read_text(encoding="utf-8"))

        retry = self.success_json(transport, *self.apply_args())
        self.assertEqual(retry, {
            "dry_run": False, "updated": 0, "skipped_noop": 4, "archived_now": 0, "kept_active": 0,
        })
        self.assertEqual(len(transport.writes), 3)

    def test_apply_honors_pinned_and_hop_overrides_and_preserves_correct_suffix(self):
        transport = MemoryTransport([
            conversation("pinned", pinned=True),
            conversation("hop", metadata_tags=("hop:2",)),
            conversation("suffix", metadata_tags=("hop:7",)),
        ])
        self.set_plan([
            update("pinned", archived=True),
            update("hop", allow_drop_hop_suffix=True),
            update("suffix", title="[Work] More [接力 #7]"),
        ], transport)
        report = self.success_json(transport, *self.apply_args("--allow-archive-pinned"))
        self.assertEqual((report["updated"], report["archived_now"]), (3, 1))
        self.assertTrue(transport.conversations[0]["annotations"]["pinned"])
        self.assertNotIn("allow_drop_hop_suffix", transport.writes[1]["annotations"])

    def test_apply_partial_transport_failure_reports_progress_and_retry_skips_done_item(self):
        transport = MemoryTransport([conversation("one"), conversation("two"), conversation("three")])
        self.set_plan([update("one"), update("two"), update("three")], transport)
        transport.fail_update = "two"
        code, output, errors = self.run_cli(transport, *self.apply_args())
        self.assertEqual((code, output), (1, ""))
        self.assertIn("after 1 confirmed updates", errors)
        self.assertEqual([item["conversationId"] for item in transport.writes], ["one", "two"])
        transport.fail_update = None
        report = self.success_json(transport, *self.apply_args())
        self.assertEqual((report["updated"], report["skipped_noop"]), (2, 1))

    def test_cli_sanitizes_parse_diagnostics(self):
        transport = MemoryTransport()
        code, output, errors = self.run_cli(transport, "audit", "--stale-hours", TOKEN)
        self.assertEqual((code, output, transport.requests), (1, "", []))
        self.assertIn("[redacted]", errors)
        override = "explicit-token-value"
        code, output, errors = self.run_cli(transport, "audit", "--csrf-token", override, "--format", override)
        self.assertEqual((code, output, transport.requests), (1, "", []))
        self.assertNotIn(override, errors)

    def test_verify_passing_reports_active_list_histogram_and_counts(self):
        original = [
            conversation("done", tags=("work", "handoff-completed")),
            conversation("live", title="Unprefixed", run_state="RUN_STATE_RUNNING"),
        ]
        self.put_json(self.backup, original)
        transport = MemoryTransport([
            conversation("done", archived=True, tags=("work", "handoff-completed")),
            original[1],
            conversation("new"),
        ])
        report = self.success_json(transport, *self.verify_args())
        self.assertTrue(report["ok"])
        self.assertEqual((report["total_before"], report["total_after"]), (2, 3))
        self.assertEqual((report["active_after"], report["archived_after"]), (2, 1))
        self.assertEqual([row["id"] for row in report["active_conversations"]], ["live", "new"])
        self.assertEqual(report["unprefixed_active"], ["live"])
        self.assertEqual(report["active_prefix_counts"], {"Work": 1})
        for key in ("missing_conversations", "dropped_handoff_completed", "archived_running"):
            self.assertEqual(report[key], [])
        self.assertNotIn("recent_activity", report)
        client = curator.ConversationClient(ADDRESS, TOKEN, transport)
        self.assertEqual(curator.verify(client, self.backup), report)

        code, output, errors = self.run_cli(transport, "verify", "--backup", str(self.backup))
        self.assertEqual((code, errors), (0, ""))
        self.assertIn("Result: Passed", output)
        self.assertIn("Unprefixed active: live", output)
        self.assertNotIn("## Recent activity", output)

    def test_verify_recent_activity_uses_post_apply_annotations_and_protects_json(self):
        cid = "finished|<id>"
        title = "[Research|<Lab>] Finished"
        transport = MemoryTransport([
            conversation(cid, "Research backlog", updated="2026-11-30T11:30:00Z",
                         created="2026-11-01T00:00:00Z", metadata_tags=("chain:review|<one>",)),
        ])
        self.set_plan([update(cid, title, ("digest", "research"), archived=True)], transport)
        self.assertEqual(self.success_json(transport, *self.apply_args())["updated"], 1)
        self.transcript(cid, {"type": "USER_REQUEST", "text": "Summarize results"},
                        {"type": "PLANNER_RESPONSE", "text": "Summary delivered"})

        destination = self.directory / "reports" / "verify.json"
        args = self.verify_args("--recent-hours", "24", "--now-utc", NOW)
        file_args = ("--out-json", str(destination))
        code, output, errors = self.run_cli(transport, *args, *file_args, "--format", "markdown")
        self.assertEqual((code, errors), (0, ""))
        report = self.success_json(transport, *args)
        self.assertEqual(json.loads(destination.read_text(encoding="utf-8")), report)
        self.assertTrue(report["ok"])
        self.assertEqual(report["active_conversations"], [])
        activity = report["recent_activity"]
        self.assertEqual((activity["active_count"], activity["archived_count"]), (0, 1))
        self.assertEqual(activity["tag_counts"], {"digest": 1, "research": 1})
        row, = activity["conversations"]
        self.assertEqual((row["title"], row["prefix"], row["tags"]), (title, "Research|<Lab>", ["digest", "research"]))
        self.assertTrue(row["archived"])
        self.assertEqual(row["window_user_msgs"], ["Summarize results"])
        self.assertEqual(row["window_assistant_highlights"], ["Summary delivered"])
        self.assertIn("## Recent activity (24h)", output)
        self.assertIn("- Window: 2026-11-29T12:00:00Z -> 2026-11-30T12:00:00Z", output)
        self.assertIn("- Conversations: 1 (new: 0, continued: 1, active: 0, archived: 1, running: 0)", output)
        self.assertIn("- Turns in window: user 1 | assistant 1", output)
        self.assertIn(r"- Category breakdown: Research\|&lt;Lab>: 1 convs / 1 user turns", output)
        self.assertIn(r"- Handoff chains: review\|&lt;one> (latest: finished\|&lt;id>)", output)
        self.assertIn("| ID | Title | Status | Origin | User turns | Age (hours) |", output)
        self.assertIn(r"| finished\|&lt;id> | [Research\|&lt;Lab>] Finished | Archived | Continued | 1 | 0.50 |", output)

        path = self.app_data / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
        path.write_text(json.dumps({"type": "PLANNER_RESPONSE", "text": TOKEN}), encoding="utf-8")
        redacted = self.success_json(transport, *args)
        self.assertEqual(redacted["recent_activity"]["conversations"][0]["window_assistant_highlights"], ["[redacted]"])
        code, output, errors = self.run_cli(transport, *args, *file_args)
        self.assertEqual((code, output), (1, ""))
        self.assertIn("contains a CSRF token", errors)
        self.assertEqual(json.loads(destination.read_text(encoding="utf-8")), report)

    def test_verify_fails_for_tag_loss_missing_id_or_archived_running(self):
        original = conversation("original", tags=("work", "handoff-completed"))
        self.put_json(self.backup, [original])
        cases = (
            ("tag removed", [conversation("original")], "dropped_handoff_completed"),
            ("deleted", [], "missing_conversations"),
            ("deleted and replaced", [conversation("new")], "missing_conversations"),
            ("archived while running", [
                conversation("original", tags=("work", "handoff-completed"), archived=True,
                             run_state="RUN_STATE_RUNNING"),
            ], "archived_running"),
        )
        for label, live, key in cases:
            with self.subTest(label=label):
                transport = MemoryTransport(live)
                code, output, errors = self.run_cli(transport, *self.verify_args())
                self.assertEqual((code, errors, transport.writes), (1, "", []))
                report = json.loads(output)
                self.assertFalse(report["ok"])
                self.assertEqual(report[key], ["original"])
                self.assertEqual(report["total_after"], len(live))


class HttpTransportTests(unittest.TestCase):
    def test_connect_post_serializes_json_and_sends_required_headers(self):
        with patch.object(curator.urllib.request, "build_opener") as build_opener:
            opener = build_opener.return_value
            opener.open.return_value = io.BytesIO(b'{"conversations": []}')
            client = curator.ConversationClient(ADDRESS, TOKEN)
            self.assertEqual(curator.list_all_conversations(client), [])
        request = opener.open.call_args.args[0]
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.full_url, f"http://{ADDRESS}/product.v1.ConversationService/ListConversations")
        self.assertEqual(opener.open.call_args.kwargs, {"timeout": 30})
        normalized = {key.lower(): value for key, value in request.header_items()}
        self.assertEqual(normalized, {
            "content-type": "application/json",
            "connect-protocol-version": "1",
            "x-antigravity-csrf-token": TOKEN,
        })
        self.assertEqual(json.loads(request.data), {"includeArchived": True, "pageSize": 100})

    def test_transport_error_reports_status_without_headers_or_response_body(self):
        error = HTTPError("http://offline.invalid", 403, TOKEN, None, io.BytesIO(TOKEN.encode()))
        with patch.object(curator.urllib.request, "build_opener") as build_opener:
            build_opener.return_value.open.side_effect = error
            client = curator.ConversationClient(ADDRESS, TOKEN)
            with self.assertRaises(curator.CuratorError) as caught:
                curator.list_all_conversations(client)
        self.assertIn("HTTP 403", str(caught.exception))
        self.assertNotIn(TOKEN, str(caught.exception))


if __name__ == "__main__":
    unittest.main()
