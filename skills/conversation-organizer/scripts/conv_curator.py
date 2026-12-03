#!/usr/bin/env python3
"""Audit, update, and verify Antigravity conversation annotations."""

import argparse
from collections import Counter
import datetime
import json
import math
import os
from pathlib import Path
import re
import sys
import urllib.error
import urllib.request


SERVICE = "product.v1.ConversationService"
PREFIX = re.compile(r"^\[([^\]]+)\]\s*")
USER_REQUEST = re.compile(r"<USER_REQUEST>(.*?)</USER_REQUEST>", re.DOTALL)
RFC3339 = re.compile(
    r"(\d{4}-\d{2}-\d{2})[Tt](\d{2}:\d{2}:\d{2})(?:\.(\d+))?"
    r"([Zz]|[+-]\d{2}:\d{2})"
)


class CuratorError(Exception):
    """An error suitable for reporting to the CLI caller."""


class ArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        raise CuratorError(message)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def http_transport(url, headers, payload):
    """Send one Connect JSON request using only the standard library."""
    request = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST"
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    with opener.open(request, timeout=30) as response:
        return json.load(response)


class ConversationClient:
    def __init__(self, ls_address, csrf_token, transport=None):
        self.base_url = f"http://{ls_address}/{SERVICE}"
        self.headers = {
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": csrf_token,
        }
        self.transport = http_transport if transport is None else transport

    def call(self, method, payload):
        try:
            response = self.transport(f"{self.base_url}/{method}", self.headers, payload)
        except urllib.error.HTTPError as exc:
            raise CuratorError(f"{method} failed (HTTP {exc.code}).") from None
        except Exception:
            # Transport exceptions can contain request headers or response text.
            raise CuratorError(f"{method} failed while sending or reading the request.") from None
        if not isinstance(response, dict):
            raise CuratorError(f"{method} returned a non-object JSON response.")
        return response


def list_all_conversations(client, include_archived=True):
    conversations = []
    payload = {"includeArchived": include_archived, "pageSize": 100}
    seen_tokens = set()
    while True:
        response = client.call("ListConversations", payload)
        page = response.get("conversations", [])
        if not isinstance(page, list):
            raise CuratorError("ListConversations returned an invalid conversations list.")
        conversations.extend(page)
        token = response.get("nextPageToken")
        if not page or not token:
            return conversations
        if not isinstance(token, str) or token in seen_tokens:
            raise CuratorError("ListConversations returned an invalid or repeated page token.")
        seen_tokens.add(token)
        payload = {**payload, "pageToken": token}


def read_json(path, label):
    try:
        with path.open(encoding="utf-8") as source:
            return json.load(source)
    except (OSError, ValueError) as exc:
        raise CuratorError(f"Cannot read {label} {path}: {exc}") from None


def read_backup(path, require_nonempty=False):
    data = read_json(path, "backup")
    if not isinstance(data, list) or (require_nonempty and not data):
        expectation = "a non-empty JSON list" if require_nonempty else "a JSON list"
        raise CuratorError(f"Backup {path} must contain {expectation}.")
    return data


def json_text(data):
    return json.dumps(data, ensure_ascii=False, indent=2) + "\n"


def secret_forms(secrets):
    return sorted(
        {form for secret in secrets if secret
         for form in (secret, json.dumps(secret, ensure_ascii=False)[1:-1])},
        key=len, reverse=True,
    )


def redact(text, secrets):
    forms = secret_forms(secrets)
    for form in forms:
        text = text.replace(form, "[redacted]")
    return "" if any(form in text for form in forms) else text


def contains_secret(value, secrets):
    if isinstance(value, str):
        return any(secret and secret in value for secret in secrets)
    if isinstance(value, dict):
        return any(
            contains_secret(key, secrets) or contains_secret(item, secrets)
            for key, item in value.items()
        )
    if isinstance(value, list):
        return any(contains_secret(item, secrets) for item in value)
    return False


def write_json(path, data, secrets=()):
    content = json_text(data)
    if contains_secret(data, secrets) or any(
        form in content or form in str(path) for form in secret_forms(secrets)
    ):
        raise CuratorError("Cannot write JSON because the output or path contains a CSRF token.")

    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".conv-curator-{os.urandom(8).hex()}.tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            output.write(content)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def parse_time(value):
    if not isinstance(value, str):
        return None
    match = RFC3339.fullmatch(value)
    if not match:
        return None
    date, time, fraction, offset = match.groups()
    fraction = (fraction or "")[:6].ljust(6, "0")
    offset = "+00:00" if offset in ("Z", "z") else offset
    try:
        return datetime.datetime.fromisoformat(f"{date}T{time}.{fraction}{offset}")
    except ValueError:
        return None


def report_now(now_utc):
    if now_utc is None:
        return datetime.datetime.now(datetime.timezone.utc)
    now = parse_time(now_utc)
    if now is None:
        raise CuratorError("--now-utc must be an RFC 3339 timestamp with an offset.")
    return now.astimezone(datetime.timezone.utc)


def activity_window_start(now, recent_hours):
    try:
        return now - datetime.timedelta(hours=recent_hours)
    except OverflowError:
        raise CuratorError("--recent-hours places the window start outside the supported date range.") from None


def format_utc(value):
    return value.astimezone(datetime.timezone.utc).isoformat().replace("+00:00", "Z")


def annotations(conversation):
    return conversation.get("annotations") or {}


def state(conversation):
    return conversation.get("state") or {}


def metadata(conversation):
    return conversation.get("metadata") or {}


def index_conversations(conversations, label):
    indexed = {}
    for number, conversation in enumerate(conversations, 1):
        cid = conversation.get("id") if isinstance(conversation, dict) else None
        if not isinstance(cid, str) or not cid.strip():
            raise CuratorError(f"{label} entry {number} has no valid id.")
        if cid in indexed:
            raise CuratorError(f"{label} contains duplicate id {cid!r}.")
        for field in ("annotations", "state", "metadata"):
            value = conversation.get(field)
            if value is not None and not isinstance(value, dict):
                raise CuratorError(f"{label} entry {number} has invalid {field}.")
            if field in ("annotations", "metadata") and isinstance(value, dict):
                tags = value.get("tags")
                if tags is not None and not isinstance(tags, list):
                    raise CuratorError(f"{label} entry {number} has invalid {field}.tags.")
                if field == "annotations":
                    title = value.get("title")
                    if title is not None and not isinstance(title, str):
                        raise CuratorError(f"{label} entry {number} has an invalid title.")
        indexed[cid] = conversation
    return indexed


def is_running(conversation):
    return state(conversation).get("runState") == "RUN_STATE_RUNNING"


def title_prefix(title):
    match = PREFIX.match(title)
    return match.group(1) if match else None


def prefix_counts(entries):
    counts = {}
    for entry in entries:
        prefix = title_prefix(entry["title"])
        if prefix is not None:
            counts[prefix] = counts.get(prefix, 0) + 1
    return dict(sorted(counts.items()))


def handoff_metadata(conversation):
    keys = {
        "chain": "chain",
        "hop": "hop",
        "from": "from_id",
        "from_id": "from_id",
        "from-id": "from_id",
        "handoff": "handoff_mode",
        "handoff_mode": "handoff_mode",
        "handoff-mode": "handoff_mode",
    }
    handoff = {}
    for tag in metadata(conversation).get("tags") or []:
        if not isinstance(tag, str):
            continue
        key, separator, value = tag.partition(":")
        if not separator or not value or key not in keys:
            continue
        if key == "hop":
            try:
                value = int(value)
            except ValueError:
                continue
            # Keep the highest declared hop if metadata contains several hop tags.
            value = max(value, handoff.get("hop", value))
        handoff[keys[key]] = value
    return handoff


def transcript_messages(app_data_dir, cid):
    if cid in (".", "..") or "/" in cid or "\\" in cid or "\0" in cid:
        return
    path = app_data_dir / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
    try:
        source = path.open(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return
    with source:
        for line in source:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            kind = event.get("type")
            content = event.get("text")
            if not isinstance(content, str):
                content = event.get("content")
            if not isinstance(content, str):
                continue
            if kind in ("USER_INPUT", "USER_REQUEST"):
                request = USER_REQUEST.search(content)
                if request:
                    content = request.group(1)
            elif kind != "PLANNER_RESPONSE":
                continue
            cleaned = " ".join(content.split())
            if cleaned:
                yield kind, cleaned, event.get("created_at")


def sample_user_messages(messages):
    return messages[:4] + messages[max(4, len(messages) - 2):]


def transcript_summary(app_data_dir, cid):
    user_messages = []
    last_assistant = ""
    for kind, cleaned, _ in transcript_messages(app_data_dir, cid):
        if kind == "PLANNER_RESPONSE":
            last_assistant = cleaned[:360]
        else:
            user_messages.append(cleaned[:260])
    return {
        "user_msgs": sample_user_messages(user_messages),
        "user_msg_count": len(user_messages),
        "last_assistant": last_assistant,
    }


def transcript_window_summary(app_data_dir, cid, window_start):
    user_msg_count = 0
    window_user_all = []
    window_assistant_all = []
    last_assistant = ""
    for kind, cleaned, raw_ts in transcript_messages(app_data_dir, cid):
        event_time = parse_time(raw_ts)
        in_window = event_time is None or event_time >= window_start
        if kind == "PLANNER_RESPONSE":
            last_assistant = cleaned[:360]
            if in_window:
                window_assistant_all.append(cleaned)
        else:
            user_msg_count += 1
            if in_window:
                window_user_all.append(cleaned[:260])

    prose = [reply for reply in window_assistant_all if len(reply) >= 40]
    highlights = list(dict.fromkeys(prose or window_assistant_all))
    if len(highlights) > 3:
        highlights = [highlights[0], highlights[len(highlights) // 2], highlights[-1]]
    return {
        "user_msg_count": user_msg_count,
        "window_user_msg_count": len(window_user_all),
        "window_assistant_msg_count": len(window_assistant_all),
        "window_user_msgs": sample_user_messages(window_user_all),
        "window_assistant_highlights": [reply[:320] for reply in highlights],
        "last_assistant": last_assistant,
    }


def recent_activity(conversations, args, now, window_start):
    recent = []
    skipped_system_ids = []
    for conversation in conversations:
        create_time = parse_time(metadata(conversation).get("createTime"))
        last_time = parse_time(state(conversation).get("updateTime")) or create_time
        if last_time is None or last_time < window_start:
            continue

        cid = conversation["id"]
        ann = annotations(conversation)
        title = ann.get("title") or ""
        tags = list(ann.get("tags") or [])
        prefix = title_prefix(title)
        if (cid == args.current_conv_id or "auto-test" in tags or "daily-review" in tags
                or prefix == "测试" or title.startswith("[工具] 每日会话")):
            skipped_system_ids.append(cid)
            continue

        age = now - last_time
        recent.append((age, {
            "id": cid,
            "title": title,
            "prefix": prefix,
            "tags": tags,
            "archived": bool(ann.get("archived")),
            "pinned": bool(ann.get("pinned")),
            "is_running": is_running(conversation),
            "created_in_window": create_time is not None and create_time >= window_start,
            "age_hours": round(age.total_seconds() / 3600, 2),
            "handoff": handoff_metadata(conversation),
            **transcript_window_summary(args.app_data_dir, cid, window_start),
        }))

    recent.sort(key=lambda item: (item[0], item[1]["id"]))
    recent_convs = [row for _, row in recent]
    prefixes = {}
    tags = Counter()
    chains = {}
    for row in recent_convs:
        label = row["prefix"] or "未分类"
        category = prefixes.setdefault(label, {
            "prefix": label, "conversations": 0, "active": 0, "archived": 0,
            "user_turns": 0, "assistant_turns": 0,
        })
        category["conversations"] += 1
        category["archived" if row["archived"] else "active"] += 1
        category["user_turns"] += row["window_user_msg_count"]
        category["assistant_turns"] += row["window_assistant_msg_count"]
        tags.update({tag for tag in row["tags"] if isinstance(tag, str)})
        chain = row["handoff"].get("chain")
        if chain:
            chains.setdefault(chain, []).append(row)

    handoff_chains = []
    for chain, group in chains.items():
        hops = {row["handoff"].get("hop") for row in group}
        handoff_chains.append({
            "chain": chain,
            "conversation_ids": [row["id"] for row in group],
            "hops": sorted(hop for hop in hops if isinstance(hop, int)),
            "latest_id": group[0]["id"],
            "latest_title": group[0]["title"],
            "is_running": any(row["is_running"] for row in group),
        })

    new_count = sum(row["created_in_window"] for row in recent_convs)
    archived_count = sum(row["archived"] for row in recent_convs)
    return {
        "window_hours": float(args.recent_hours),
        "window_start_utc": format_utc(window_start),
        "window_end_utc": format_utc(now),
        "conversation_count": len(recent_convs),
        "new_count": new_count,
        "continued_count": len(recent_convs) - new_count,
        "active_count": len(recent_convs) - archived_count,
        "archived_count": archived_count,
        "running_count": sum(row["is_running"] for row in recent_convs),
        "window_user_turns": sum(row["window_user_msg_count"] for row in recent_convs),
        "window_assistant_turns": sum(row["window_assistant_msg_count"] for row in recent_convs),
        "prefix_breakdown": sorted(
            prefixes.values(), key=lambda row: (-row["conversations"], -row["user_turns"], row["prefix"])
        ),
        "tag_counts": dict(sorted(tags.items(), key=lambda item: (-item[1], item[0]))),
        "handoff_chains": handoff_chains,
        "skipped_system_ids": sorted(skipped_system_ids),
        "conversations": recent_convs,
    }


def active_entries(conversations):
    return [
        {
            "id": conversation["id"],
            "title": annotations(conversation).get("title") or "",
            "tags": annotations(conversation).get("tags") or [],
            "pinned": bool(annotations(conversation).get("pinned")),
        }
        for conversation in conversations
        if not annotations(conversation).get("archived")
    ]


def audit_entry(entry, conversation, handoffs, now, stale_hours, current_id, app_data_dir,
                only_needs_attention=False):
    cid = entry["id"]
    prefix = title_prefix(entry["title"])
    timestamp = (
        parse_time(state(conversation).get("updateTime"))
        or parse_time(metadata(conversation).get("createTime"))
    )
    age = round((now - timestamp).total_seconds() / 3600, 2) if timestamp else None
    running = is_running(conversation)
    current = cid == current_id
    pinned = entry["pinned"]
    completed = "handoff-completed" in entry["tags"]
    handoff = handoffs[cid]
    hop = handoff.get("hop")
    chain = handoff.get("chain")
    newer = any(
        other_id != cid and (
            other.get("from_id") == cid[:8]
            or (
                chain is not None and other.get("chain") == chain
                and hop is not None and other.get("hop") is not None and other["hop"] > hop
            )
        )
        for other_id, other in handoffs.items()
    )
    needs_metadata = prefix is None or not entry["tags"]
    if running or current:
        action = "protect_running"
    elif pinned:
        action = "protect_pinned"
    elif completed:
        action = "archive_handoff_hop"
    elif needs_metadata:
        action = "review_rename"
    elif age is not None and age >= stale_hours and not (
        set(entry["tags"]) & {"milestone", "reference", "presentation", "release"}
    ):
        action = "review_stale_candidate"
    else:
        action = "keep_clean"
    needs_attention = needs_metadata or action in ("archive_handoff_hop", "review_stale_candidate")
    if needs_attention or not only_needs_attention:
        summary = transcript_summary(app_data_dir, cid)
    else:
        summary = {"user_msgs": [], "user_msg_count": 0, "last_assistant": ""}
    return {
        **entry,
        **summary,
        "handoff": handoff,
        "has_prefix": prefix is not None,
        "prefix": prefix,
        "age_hours": age,
        "is_running": running,
        "is_current": current,
        "is_pinned": pinned,
        "has_handoff_completed": completed,
        "chain_has_newer_active_hop": newer,
        "suggested_action": action,
        "needs_attention": needs_attention,
    }


def audit(client, args, secrets=()):
    now = report_now(args.now_utc)
    recent_hours = getattr(args, "recent_hours", None)
    window_start = activity_window_start(now, recent_hours) if recent_hours is not None else None
    conversations = list_all_conversations(client)
    indexed = index_conversations(conversations, "Live list")
    backup_path = None
    if not args.no_backup:
        directory = args.backup_dir
        if directory is None:
            if args.current_conv_id:
                directory = args.app_data_dir / "brain" / args.current_conv_id / "scratch"
            else:
                directory = args.app_data_dir / "backups" / "conversation-organizer"
        backup_path = directory.expanduser() / f"backup_before_reorg_{now:%Y%m%d_%H%M%S}.json"
        if args.out_json is not None and args.out_json.expanduser().resolve() == backup_path.resolve():
            raise CuratorError("--out-json and the raw backup must use different paths.")
        write_json(backup_path, conversations, secrets)

    entries = active_entries(conversations)
    handoffs = {entry["id"]: handoff_metadata(indexed[entry["id"]]) for entry in entries}
    audited = [
        audit_entry(entry, indexed[entry["id"]], handoffs, now, args.stale_hours,
                    args.current_conv_id, args.app_data_dir, only_needs_attention=args.only_needs_attention)
        for entry in entries
    ]
    report = {
        "backup_path": str(backup_path) if backup_path is not None else None,
        "total": len(conversations),
        "active": len(entries),
        "archived": len(conversations) - len(entries),
        "prefix_counts": prefix_counts(entries),
        "entries": [entry for entry in audited if entry["needs_attention"] or not args.only_needs_attention],
    }
    if window_start is not None:
        report["recent_activity"] = recent_activity(conversations, args, now, window_start)
    return report


def validate_plan(plan, live, args):
    updates = plan.get("updates") if isinstance(plan, dict) else plan
    if not isinstance(updates, list):
        return [], ["Plan must contain a JSON list of updates."]
    errors = []
    validated = []
    seen = set()
    for number, item in enumerate(updates, 1):
        label = f"Update {number}"
        if not isinstance(item, dict):
            errors.append(f"{label} must be an object.")
            continue
        start = len(errors)
        cid = item.get("id")
        title = item.get("title")
        tags = item.get("tags")
        archived = item.get("archived")
        valid_title = isinstance(title, str) and bool(title.strip())
        valid_tags = (
            isinstance(tags, list) and bool(tags)
            and all(isinstance(tag, str) and tag.strip() for tag in tags)
        )
        conversation = None
        if not isinstance(cid, str) or not cid.strip():
            errors.append(f"{label} requires a non-empty id.")
        else:
            label += f" ({cid!r})"
            if cid in seen:
                errors.append(f"{label} has a duplicate id.")
            seen.add(cid)
            conversation = live.get(cid)
            if conversation is None:
                errors.append(f"{label} references an unknown conversation id.")
        if not valid_title:
            errors.append(f"{label} requires a non-empty title.")
        if not valid_tags:
            errors.append(f"{label} requires a non-empty list of non-empty tag strings.")
        if not isinstance(archived, bool):
            errors.append(f"{label} requires archived to be a boolean.")
        for field in ("pinned", "allow_drop_hop_suffix"):
            if field in item and not isinstance(item[field], bool):
                errors.append(f"{label} requires {field} to be a boolean.")

        if conversation is not None:
            current_annotations = annotations(conversation)
            if valid_tags and "handoff-completed" in (current_annotations.get("tags") or []):
                if "handoff-completed" not in tags:
                    errors.append(f"{label} would drop handoff-completed.")
            if archived is True:
                if is_running(conversation) or cid == args.current_conv_id:
                    errors.append(f"{label} cannot archive a running or current conversation.")
                if current_annotations.get("pinned") and not args.allow_archive_pinned:
                    errors.append(f"{label} cannot archive a pinned conversation without --allow-archive-pinned.")
            hop = handoff_metadata(conversation).get("hop")
            if valid_title and hop is not None and hop >= 2 and item.get("allow_drop_hop_suffix") is not True:
                suffix = f"[接力 #{hop}]"
                if not title.endswith(suffix):
                    errors.append(f"{label} title must end with {suffix} or set allow_drop_hop_suffix.")

        if len(errors) == start:
            fields = {"title": title, "tags": list(dict.fromkeys(tags)), "archived": archived}
            if "pinned" in item:
                fields["pinned"] = item["pinned"]
            validated.append({"conversationId": cid, "annotations": fields})
    return validated, errors


def apply_plan(client, args, secrets=()):
    read_backup(args.backup, require_nonempty=True)
    plan = read_json(args.plan, "plan")
    live = index_conversations(list_all_conversations(client), "Live list")
    updates, errors = validate_plan(plan, live, args)
    if errors:
        raise CuratorError("Plan validation failed.\n" + "\n".join(f"- {error}" for error in errors))
    if contains_secret(updates, secrets):
        raise CuratorError("The update plan contains a CSRF token in an annotation or id.")

    changes = []
    archived_now = 0
    kept_active = 0
    for update in updates:
        current = annotations(live[update["conversationId"]])
        previous = {
            "title": current.get("title") or "",
            "tags": current.get("tags") or [],
            "archived": bool(current.get("archived")),
            "pinned": bool(current.get("pinned")),
        }
        fields = update["annotations"]
        if all(previous[key] == value for key, value in fields.items()):
            continue
        changes.append(update)
        archived_now += fields["archived"] and not previous["archived"]
        kept_active += not fields["archived"]

    if not args.dry_run:
        for count, update in enumerate(changes):
            try:
                client.call("UpdateConversation", update)
            except CuratorError as exc:
                raise CuratorError(
                    f"{exc} Stopped at {update['conversationId']!r} after {count} confirmed updates."
                ) from None
    report = {
        "dry_run": args.dry_run,
        "updated": 0 if args.dry_run else len(changes),
        "skipped_noop": len(updates) - len(changes),
        "archived_now": archived_now,
        "kept_active": kept_active,
    }
    if args.dry_run:
        report.update(planned=len(changes), planned_changes=changes)
    return report


def verify(client, backup_path, args=None):
    recent_hours = getattr(args, "recent_hours", None)
    window_start = None
    if recent_hours is not None:
        now = report_now(args.now_utc)
        window_start = activity_window_start(now, recent_hours)
    before = index_conversations(read_backup(backup_path), "Backup")
    after = index_conversations(list_all_conversations(client), "Live list")
    entries = active_entries(after.values())
    missing = sorted(before.keys() - after.keys())
    dropped = sorted(
        cid for cid in before if cid in after
        and "handoff-completed" in (annotations(before[cid]).get("tags") or [])
        and "handoff-completed" not in (annotations(after[cid]).get("tags") or [])
    )
    archived_running = sorted(
        cid for cid, conversation in after.items()
        if annotations(conversation).get("archived") and is_running(conversation)
    )
    report = {
        "ok": len(after) >= len(before) and not (missing or dropped or archived_running),
        "total_before": len(before),
        "total_after": len(after),
        "active_after": len(entries),
        "archived_after": len(after) - len(entries),
        "missing_conversations": missing,
        "dropped_handoff_completed": dropped,
        "archived_running": archived_running,
        "unprefixed_active": [entry["id"] for entry in entries if title_prefix(entry["title"]) is None],
        "active_prefix_counts": prefix_counts(entries),
        "active_conversations": entries,
    }
    if window_start is not None:
        report["recent_activity"] = recent_activity(after.values(), args, now, window_start)
    return report


def markdown_cell(text):
    return " ".join(text.split()).replace("\\", "\\\\").replace("|", "\\|").replace("<", "&lt;")


def recent_activity_markdown(activity):
    start = markdown_cell(activity["window_start_utc"])
    end = markdown_cell(activity["window_end_utc"])
    breakdown = ", ".join(
        f"{markdown_cell(row['prefix'])}: {row['conversations']} convs / {row['user_turns']} user turns"
        for row in activity["prefix_breakdown"]
    )
    lines = [
        "", f"## Recent activity ({activity['window_hours']:g}h)", "",
        f"- Window: {start} -> {end}",
        f"- Conversations: {activity['conversation_count']} (new: {activity['new_count']}, "
        f"continued: {activity['continued_count']}, active: {activity['active_count']}, "
        f"archived: {activity['archived_count']}, running: {activity['running_count']})",
        f"- Turns in window: user {activity['window_user_turns']} | assistant {activity['window_assistant_turns']}",
        f"- Category breakdown: {breakdown or 'None'}",
    ]
    if activity["handoff_chains"]:
        chains = ", ".join(
            f"{markdown_cell(group['chain'])} (latest: {markdown_cell(group['latest_id'])})"
            for group in activity["handoff_chains"]
        )
        lines.append(f"- Handoff chains: {chains}")

    columns = ("ID", "Title", "Status", "Origin", "User turns", "Age (hours)")
    lines.extend(["", "| " + " | ".join(columns) + " |", "|" + "|".join("---" for _ in columns) + "|"])
    for row in activity["conversations"]:
        status = "Archived" if row["archived"] else "Active"
        if row["is_running"]:
            status = "Running"
        cells = (
            row["id"], row["title"], status, "New" if row["created_in_window"] else "Continued",
            str(row["window_user_msg_count"]), f"{row['age_hours']:.2f}",
        )
        lines.append("| " + " | ".join(map(markdown_cell, cells)) + " |")
    return lines


def markdown_report(report, command):
    if command == "audit":
        lines = [
            "# Conversation audit", "",
            f"- Backup: {markdown_cell(report['backup_path'] or 'Disabled')}",
            f"- Total: {report['total']} | Active: {report['active']} | Archived: {report['archived']}",
        ]
        counts = report["prefix_counts"]
        entries = report["entries"]
        columns = ("ID", "Title", "Tags", "Suggested action", "Age (hours)", "Needs attention")
    else:
        status = "Passed" if report["ok"] else "Failed"
        lines = [
            "# Conversation verification", "",
            f"- Result: {status}",
            f"- Total before: {report['total_before']} | Total after: {report['total_after']}",
            f"- Active: {report['active_after']} | Archived: {report['archived_after']}",
        ]
        for label, key in (
            ("Missing conversations", "missing_conversations"),
            ("Dropped handoff-completed", "dropped_handoff_completed"),
            ("Archived running", "archived_running"),
            ("Unprefixed active", "unprefixed_active"),
        ):
            ids = ", ".join(markdown_cell(cid) for cid in report[key])
            lines.append(f"- {label}: {ids or 'None'}")
        counts = report["active_prefix_counts"]
        entries = report["active_conversations"]
        columns = ("ID", "Title", "Tags", "Pinned")

    histogram = ", ".join(f"{markdown_cell(prefix)} ({count})" for prefix, count in counts.items())
    lines.extend([f"- Active prefixes: {histogram or 'None'}", ""])
    lines.append("| " + " | ".join(columns) + " |")
    lines.append("|" + "|".join("---" for _ in columns) + "|")
    for entry in entries:
        cells = [entry["id"], entry["title"], ", ".join(map(str, entry["tags"]))]
        if command == "audit":
            cells.extend([
                entry["suggested_action"],
                f"{entry['age_hours']:.2f}" if entry["age_hours"] is not None else "",
                "Yes" if entry["needs_attention"] else "No",
            ])
        else:
            cells.append("Yes" if entry["pinned"] else "No")
        lines.append("| " + " | ".join(map(markdown_cell, cells)) + " |")
    if command == "audit":
        for entry in entries:
            if not (entry["user_msgs"] or entry["last_assistant"] or entry["handoff"]):
                continue
            lines.extend(["", f"### {markdown_cell(entry['id'])}", ""])
            if entry["handoff"]:
                handoff = ", ".join(
                    f"{key}={markdown_cell(str(value))}" for key, value in entry["handoff"].items()
                )
                lines.append(f"- Handoff: {handoff}")
            if entry["user_msgs"]:
                lines.append(f"- User messages ({entry['user_msg_count']} total)")
                lines.extend(f"  - {markdown_cell(message)}" for message in entry["user_msgs"])
            if entry["last_assistant"]:
                lines.append(f"- Last assistant response: {markdown_cell(entry['last_assistant'])}")
    activity = report.get("recent_activity")
    if activity is not None:
        lines.extend(recent_activity_markdown(activity))
    return "\n".join(lines) + "\n"


def make_parser():
    common = ArgumentParser(add_help=False, argument_default=argparse.SUPPRESS, allow_abbrev=False)
    common.add_argument("--ls-address")
    common.add_argument("--csrf-token")
    common.add_argument("--current-conv-id")
    common.add_argument("--app-data-dir", type=Path)
    parser = ArgumentParser(description=__doc__, parents=[common], allow_abbrev=False)
    subcommands = parser.add_subparsers(dest="command", required=True)

    audit_parser = subcommands.add_parser("audit", parents=[common], allow_abbrev=False)
    audit_parser.add_argument("--backup-dir", type=Path)
    audit_parser.add_argument("--no-backup", action="store_true")
    audit_parser.add_argument("--stale-hours", type=float, default=24.0)
    audit_parser.add_argument("--only-needs-attention", action="store_true")

    apply_parser = subcommands.add_parser("apply", parents=[common], allow_abbrev=False)
    apply_parser.add_argument("--plan", type=Path, required=True)
    apply_parser.add_argument("--backup", type=Path, required=True)
    apply_parser.add_argument("--dry-run", action="store_true")
    apply_parser.add_argument("--allow-archive-pinned", action="store_true")

    verify_parser = subcommands.add_parser("verify", parents=[common], allow_abbrev=False)
    verify_parser.add_argument("--backup", type=Path, required=True)
    for reporting_parser in (audit_parser, verify_parser):
        reporting_parser.add_argument("--now-utc")
        reporting_parser.add_argument("--recent-hours", type=float)
        reporting_parser.add_argument("--out-json", type=Path)
        reporting_parser.add_argument("--format", choices=("markdown", "json"), default="markdown")
    return parser


def main(argv=None, transport=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    secrets = [os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "")]
    # Guard diagnostics even if argparse rejects the command line.
    for index, argument in enumerate(argv):
        if argument == "--csrf-token" and index + 1 < len(argv):
            secrets.append(argv[index + 1])
        elif argument.startswith("--csrf-token="):
            secrets.append(argument.partition("=")[2])

    try:
        args = make_parser().parse_args(argv)
        if args.command in ("audit", "verify"):
            if args.now_utc is not None and parse_time(args.now_utc) is None:
                raise CuratorError("--now-utc must be an RFC 3339 timestamp with an offset.")
            if args.recent_hours is not None and (not math.isfinite(args.recent_hours) or args.recent_hours <= 0):
                raise CuratorError("--recent-hours must be a positive number.")
        ls_address = getattr(args, "ls_address", os.environ.get("ANTIGRAVITY_LS_ADDRESS"))
        csrf_token = getattr(args, "csrf_token", secrets[0])
        args.current_conv_id = getattr(
            args, "current_conv_id", os.environ.get("ANTIGRAVITY_CONVERSATION_ID")
        )
        args.app_data_dir = getattr(args, "app_data_dir", None)
        if args.app_data_dir is None:
            args.app_data_dir = Path(os.environ.get("ANTIGRAVITY_APP_DATA_DIR") or "~/.gemini/antigravity")
        args.app_data_dir = args.app_data_dir.expanduser()
        if not ls_address or not csrf_token:
            raise CuratorError("Set the language server address and CSRF token via environment or CLI flags.")
        client = ConversationClient(ls_address, csrf_token, transport)

        if args.command == "audit":
            report = audit(client, args, secrets)
        elif args.command == "apply":
            report = apply_plan(client, args, secrets)
        else:
            report = verify(client, args.backup, args)
        if args.command in ("audit", "verify") and args.out_json is not None:
            write_json(args.out_json.expanduser(), report, secrets)

        use_json = args.command == "apply" or args.format == "json"
        output = json_text(report) if use_json else markdown_report(report, args.command)
        sys.stdout.write(redact(output, secrets))
        return int(args.command == "verify" and not report["ok"])
    except (CuratorError, OSError, ValueError, RuntimeError) as exc:
        sys.stderr.write(redact(f"{exc}\n", secrets))
        return 1


if __name__ == "__main__":
    sys.exit(main())
