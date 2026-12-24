import asyncio

from support.base import make_bot

from voice_memory_bot.archive import media_label


def test_video_note_is_transcribed_archived_once_and_keeps_selected_folder(tmp_path, store):
    async def run():
        folder = store.create_folder(1, "Кружки")
        store.select(1, folder["id"])
        bot = make_bot(tmp_path, store)
        event = {"message": {"message_id": 99, "from": {"id": 1},
                 "chat": {"id": 1, "type": "private"},
                 "video_note": {"file_id": "circle-id", "file_size": 32044, "duration": 1, "length": 240}}}
        await bot.handle(event)
        note = store.claim_note()
        assert note["kind"] == "video_note" and note["extension"] == "mp4"
        assert note["file_id"] == "circle-id"
        await bot.process(note)
        await bot.handle(event)
        saved = store.note(1, note["id"])
        assert saved["state"] == "ready"
        assert saved["transcript"] == "Сохрани в проект Игра. Добавить новые кнопки."
        assert saved["folder_id"] == folder["id"]
        assert bot.archive.audio(saved).exists() and saved["audio_bytes"] > 0
        assert media_label(saved) == "Видеокружок"
        assert bot.asr.calls == 1 and len(store.notes(1)) == 1
        assert any(saved["transcript"] in payload.get("text", "") for _, payload in bot.telegram.sent)
    asyncio.run(run())


def test_long_premium_video_and_document_enter_archive_queue(tmp_path, store):
    from dataclasses import replace

    bot = make_bot(tmp_path, store)
    store.limits = replace(store.limits, max_file_bytes=4 * 1024**3, max_user_storage_bytes=10**10)
    bot.config = replace(bot.config, limits=store.limits)
    for index, kind in enumerate(("video", "document"), 1):
        asyncio.run(bot.handle({"message": {"message_id": index, "from": {"id": 1},
                    "chat": {"id": 1, "type": "private"},
                    kind: {"file_id": str(index), "file_name": "film.mp4", "mime_type": "video/mp4",
                           "file_size": 4 * 1024**3, "duration": 7200}}}))
        note = store.claim_note()
        assert note["kind"] in {"video", "file"} and note["declared_bytes"] == 4 * 1024**3
