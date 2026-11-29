import asyncio
import zipfile

import pytest
from support.photos import PHOTO, photo_bot, receive_photo

from voice_memory_bot.providers import ProviderError


@pytest.mark.parametrize("caption", ["", "Фото", "Подпись к снимку."])
@pytest.mark.parametrize("buttons", [False, True])
def test_folder_photo_has_no_placeholder_and_preserves_real_caption(tmp_path, store, caption, buttons):
    async def run():
        store.set_message_buttons(1, buttons)
        folder = store.create_folder(1, "Фотографии", thread=100)
        store.select(1, folder["id"])
        bot = photo_bot(tmp_path, store)
        await receive_photo(bot, caption)
        await bot.process(store.claim_note())
        note = store.notes(1)[0]

        for _ in range(2):
            bot.telegram.sent.clear()
            await bot.show_notes(1, 100, folder["id"])
            photos = [p for m, p in bot.telegram.sent if m == "sendPhoto"]
            assert len(photos) == 1 and photos[0]["photo"] == "photo-original"
            assert bool(photos[0]["reply_markup"]["inline_keyboard"]) is buttons
            photo_index = next(i for i, (m, _) in enumerate(bot.telegram.sent) if m == "sendPhoto")
            texts = [p["text"] for m, p in bot.telegram.sent[photo_index + 1:] if m == "sendMessage"]
            assert texts == ([caption] if caption else [])
            assert len(bot.messages.in_thread(1, note["id"], 100)) == (2 if caption else 1)
            assert store.note(1, note["id"]) == note
            assert bot.archive.audio(note).read_bytes() == PHOTO
    asyncio.run(run())


def test_folder_photo_without_caption_keeps_legacy_ai_reply(tmp_path, store):
    async def run():
        bot = photo_bot(tmp_path, store)
        await receive_photo(bot)
        await bot.process(store.claim_note())
        note = store.notes(1)[0]
        bot.ai_state.enqueue(1, note["id"], "button")
        bot.ai_state.update_request(1, note["id"], state="ready", response="Ответ по снимку", delivery="sent")
        bot.telegram.sent.clear()

        await bot.show_notes(1, 100, note["folder_id"])

        assert not any(p.get("text") == "Фото" for _, p in bot.telegram.sent)
        reply = next(p for m, p in bot.telegram.sent if m == "sendMessage" and p["text"] == "🤖 Ответ по снимку")
        assert reply["reply_to"] == bot.messages.in_thread(1, note["id"], 100)[0]
    asyncio.run(run())


@pytest.mark.parametrize("caption", ["", "Сохрани в проект Работа. Подпись к снимку."])
def test_photo_controls_archive_and_move_delete_source_messages(tmp_path, store, caption):
    async def run():
        store.set_message_buttons(1, True)
        game = store.create_folder(1, "Игра", thread=100)
        store.select(1, game["id"])
        work = store.create_folder(1, "Работа", thread=200)
        bot = photo_bot(tmp_path, store)
        await receive_photo(bot, caption)
        note = store.notes(1)[0]
        assert bot.telegram.sent == []
        await bot.process(store.claim_note())
        method, photo = bot.telegram.sent[0]
        assert method == "sendPhoto" and photo["message_thread_id"] == 100
        assert photo["photo"] == "photo-original" and photo["caption"] == (caption or None)
        assert photo["reply_markup"]["inline_keyboard"] == [[{
            "text": "Переместить", "callback_data": f"pick:{note['id']}:0"},
            {"text": "Удалить", "callback_data": f"delete:{note['id']}", "style": "danger"},
            {"text": "ИИ", "callback_data": f"aiask:{note['id']}"}]]
        assert bot.telegram.sent[1] == ("deleteMessage", {"chat_id": 1, "message_id": 10})
        note = store.note(1, note["id"])
        assert note["state"] == "ready" and note["delivery"] == "sent"
        assert note["folder_id"] == game["id"] and note["transcript"] == caption
        assert len(bot.telegram.sent) == 2
        assert note["transcript_message_id"] == note["result_message_id"]
        assert bot.archive.audio(note).name == "photo.jpg"
        assert bot.archive.audio(note).read_bytes() == PHOTO
        paths = bot.archive.export([note], store.folders(1), tmp_path / "export", True, 100000,
                                   text_format="markdown")
        with zipfile.ZipFile(paths[0]) as archive:
            assert archive.read(next(n for n in archive.namelist() if n.endswith(".jpg"))) == PHOTO
            markdown = archive.read(next(n for n in archive.namelist() if n.endswith("history.md"))).decode()
            assert "[Фото](photos/" in markdown and caption in markdown
        assert bot.archive.export([note], store.folders(1), tmp_path / "audio-only", True,
                                  100000, audio_only=True) == []
        control_id = note["transcript_message_id"]
        await bot.callback(1, 100, control_id, f"options:{note['id']}")
        assert any(b["callback_data"].startswith("pick:")
                       for row in bot.telegram.sent[-1][1]["reply_markup"]["inline_keyboard"] for b in row)
        await bot.callback(1, 100, control_id, f"pick:{note['id']}:0")
        bot.telegram.sent.clear()
        notification = await bot.callback(1, 100, control_id, f"place:{note['id']}:{work['id']}")
        assert [p["message_id"] for m, p in bot.telegram.sent if m == "deleteMessage"] == [control_id]
        assert notification == "Перенесено в «Работа»."
        assert store.note(1, note["id"])["folder_id"] == work["id"]
        assert bot.messages.in_thread(1, note["id"], 100) == []
        bot.telegram.sent.clear()
        await bot.move(1, note["id"], game["id"], 200)
        assert bot.telegram.sent == []
        assert store.note(1, note["id"])["folder_id"] == game["id"]
    asyncio.run(run())


def test_photo_failed_download_can_retry_without_losing_controls(tmp_path, store):
    async def run():
        store.set_message_buttons(1, True)
        store.create_folder(1, "Игра", thread=100)
        bot = photo_bot(tmp_path, store)
        download = bot.telegram.download
        async def fail_download(*args):
            raise ProviderError("telegram_download_503")
        bot.telegram.download = fail_download
        await receive_photo(bot)
        await bot.process(store.claim_note())
        note = store.notes(1)[0]
        assert note["state"] == "asr_failed"
        assert bot.telegram.sent[-1][0] == "sendMessage"
        assert "Не удалось сохранить фото" in bot.telegram.sent[-1][1]["text"]
        bot.telegram.download = download
        await bot.callback(1, 100, note["transcript_message_id"], f"retry:{note['id']}")
        await bot.process(store.claim_note())
        saved = store.note(1, note["id"])
        assert saved["state"] == "ready" and saved["delivery"] == "sent"
        assert saved["status_message_id"] is None
        assert bot.messages.in_thread(1, note["id"], 100) == [saved["result_message_id"]]
        assert bot.telegram.sent[-2][1]["reply_markup"]["inline_keyboard"][0][-1]["text"] == "ИИ"
    asyncio.run(run())


def test_photo_move_works_without_telegram_delivery(tmp_path, store):
    async def run():
        game = store.create_folder(1, "Игра", thread=100)
        store.select(1, game["id"])
        work = store.create_folder(1, "Работа", thread=200)
        bot = photo_bot(tmp_path, store)
        await receive_photo(bot)
        await bot.process(store.claim_note())
        note = store.notes(1)[0]
        call = bot.telegram.call
        async def fail_photo(method, **kwargs):
            if method == "sendPhoto":
                raise ProviderError("telegram_transport_unknown")
            return await call(method, **kwargs)
        bot.telegram.call = fail_photo
        bot.telegram.sent.clear()
        await bot.move(1, note["id"], work["id"], 100)
        assert all(m == "deleteMessage" for m, _ in bot.telegram.sent)
        assert store.note(1, note["id"])["folder_id"] == work["id"]
        assert bot.messages.in_thread(1, note["id"], 100) == []
    asyncio.run(run())


@pytest.mark.parametrize("failure", ["sendPhoto", "deleteMessage"])
def test_repost_failure_never_deletes_before_confirmed_delivery(tmp_path, store, failure):
    async def run():
        store.set_message_buttons(1, True)
        store.create_folder(1, "Игра", thread=100)
        bot = photo_bot(tmp_path, store)
        call = bot.telegram.call
        async def fail(method, **kwargs):
            if method == failure:
                raise ProviderError("telegram_transport_unknown")
            return await call(method, **kwargs)
        bot.telegram.call = fail
        await receive_photo(bot)
        await bot.process(store.claim_note())
        note = store.notes(1)[0]
        assert not any(m == "deleteMessage" for m, _ in bot.telegram.sent)
        assert 10 in bot.messages.in_thread(1, note["id"], 100)
        bot.telegram.call = call
        bot.telegram.sent.clear()
        await bot.deliver(note)
        await bot.cleanup_photo_source(store.note(1, note["id"]))
        assert not any(m.startswith("send") for m, _ in bot.telegram.sent)
        assert (10 in bot.messages.in_thread(1, note["id"], 100)) == (failure != "deleteMessage")
    asyncio.run(run())
