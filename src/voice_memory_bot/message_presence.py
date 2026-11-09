"""Reconcile the outgoing archive view only after explicit folder/page navigation."""
from __future__ import annotations

import asyncio
import json
import logging
from collections import defaultdict

log = logging.getLogger(__name__)
CONTENT_KINDS = {"source", "view", "transcript", "result", "photo_repost", "ai_response", "ai_image"}


async def reconcile_messages(bot, owner, folder_id):
    rows = bot.store.all(
        "SELECT m.message_id,m.note_id,m.kind,t.probe_markup,t.cleanup_started,t.view_blocked FROM note_messages m "
        "JOIN telegram_messages t ON t.owner=m.owner AND t.message_id=m.message_id "
        "JOIN notes n ON n.owner=m.owner AND n.id=m.note_id "
        "WHERE m.owner=? AND n.folder_id=? AND n.deleted=0 AND m.deleted=0 ORDER BY m.message_id",
        (owner, folder_id))
    groups = defaultdict(list)
    for row in rows:
        if row["kind"] in CONTENT_KINDS:
            groups[row["note_id"]].append(row)
    results = {}
    slots = asyncio.Semaphore(4)

    async def check(row):
        if row["probe_markup"] is None or row['cleanup_started'] or row['view_blocked']:
            return  # An unknown/partially cleaned record must remain in the archive.
        async with slots:
            results[row["message_id"]] = await bot.telegram.message_exists(
                owner, row["message_id"], json.loads(row["probe_markup"]))

    try:
        # Rate limits and slow Telegram must not leave navigation hanging for minutes.
        async with asyncio.timeout(10):
            await asyncio.gather(*(check(row) for group in groups.values() for row in group))
    except TimeoutError:
        pass
    if bot.view_busy(owner):
        return False  # Keep the requested reconciliation pending until work is complete.
    deleted = []
    for identity, group in groups.items():
        if not all(results.get(row["message_id"]) is False for row in group):
            continue
        # Re-read after I/O: a background worker may have moved/deleted/cleaned a note.
        note = bot.store.one("SELECT * FROM notes WHERE owner=? AND id=? AND folder_id=? AND deleted=0",
                             (owner, identity, folder_id))
        if not note:
            continue
        current = bot.store.all(
            "SELECT m.message_id,m.kind FROM note_messages m JOIN telegram_messages t "
            "ON t.owner=m.owner AND t.message_id=m.message_id WHERE m.owner=? AND m.note_id=? "
            "AND m.deleted=0 AND t.cleanup_started=0 AND t.view_blocked=0", (owner, identity))
        if {r["message_id"] for r in group} != {r["message_id"] for r in current if r["kind"] in CONTENT_KINDS}:
            continue
        try:
            # Delete this record only; the explicit /delete branch action has a wider scope.
            bot.notes.delete_archive(owner, identity)
        except ValueError:
            continue
        bot.archive.delete(note)
        deleted.append(identity)
    with bot.store.transaction():
        bot.store.db.execute("UPDATE folder_views SET sync_folder_id=NULL WHERE owner=? AND sync_folder_id=?",
                             (owner, folder_id))
    unknown = sum(len(group) for group in groups.values()) - sum(v is not None for v in results.values())
    log.info("folder presence checked owner=%s checked=%s unknown=%s deleted_notes=%s",
             owner, len(results), unknown, len(deleted))
    return True
