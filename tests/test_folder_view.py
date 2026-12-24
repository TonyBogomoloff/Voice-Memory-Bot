import asyncio

import pytest
from support.base import make_bot
from support.commands import bot as bot
from support.commands import receive
from support.folders import deleted_ids, saved

from voice_memory_bot.folder_view import RENEW_AFTER
from voice_memory_bot.providers import ProviderError, TelegramError
from voice_memory_bot.store import Store


def test_switch_renders_only_selected_folder_and_preserves_archive(bot, tmp_path):
    async def run():
        inbox = bot.store.ensure_user(1)
        work = bot.store.create_folder(1, 'Работа')['id']
        first = saved(bot, inbox, 'Текст первой папки', 1001)
        second = saved(bot, work, 'Текст второй папки', 1002)
        original = tmp_path / 'notes' / 'original.ogg'
        original.parent.mkdir(exist_ok=True)
        original.write_bytes(b'original audio')
        before = bot.store.all('SELECT * FROM notes ORDER BY id')
        bot.cleanup.remember(2, 2001)
        bot.cleanup.remember(1, 3001, 99)
        await bot.show_notes(1, None, work)
        deleted = deleted_ids(bot)
        assert {1001, 1002, 3001} <= deleted and 2001 not in deleted
        texts = [p['text'] for m, p in bot.telegram.sent if m == 'sendMessage']
        assert 'Текст второй папки' in texts and 'Текст первой папки' not in texts
        bot.telegram.sent.clear()
        await bot.show_notes(1, None, inbox)
        assert any(p.get('text') == 'Текст первой папки' for _, p in bot.telegram.sent)
        assert bot.store.all('SELECT * FROM notes ORDER BY id') == before
        assert original.read_bytes() == b'original audio'
        await receive(bot, 'Новая надиктовка', 4001)
        assert bot.store.notes(1)[0]['folder_id'] == inbox
        assert bot.store.note(1, first['id']) and bot.store.note(1, second['id'])
    asyncio.run(run())


def test_cleanup_uses_oldest_send_excludes_menu_and_survives_restart(bot):
    async def run():
        inbox = bot.store.ensure_user(1)
        saved(bot, inbox, 'Запись для обновления', 1001)
        await bot.show_notes(1, None, inbox)
        with bot.store.db:
            bot.store.db.execute('UPDATE telegram_messages SET sent_at=1000')
        bot.cleanup.remember(1, 9001, sent_at=1000 + RENEW_AFTER - 10)
        # Editing/receiving the same ID must not extend the original deletion deadline.
        old = bot.store.one("SELECT message_id FROM note_messages WHERE kind='view' AND deleted=0")['message_id']
        menu_id = bot.view_menu_message_id(1)
        bot.cleanup.remember(1, old)
        bot.init_folder_view()
        bot.telegram.sent.clear()
        await bot.refresh_due_views(now=1000 + 24 * 3600)
        assert bot.telegram.sent == []
        await bot.refresh_due_views(now=1000 + RENEW_AFTER - 1)
        assert bot.telegram.sent == []
        await bot.refresh_due_views(now=1000 + RENEW_AFTER)
        assert {old, 9001} <= deleted_ids(bot) and menu_id not in deleted_ids(bot)
        assert all(m in {'deleteMessage', 'deleteMessages'} for m, _ in bot.telegram.sent)
        assert bot.store.one('SELECT dirty FROM folder_views WHERE owner=1')['dirty'] == 0
        bot.telegram.sent.clear()
        # Keeping the old menu must not expire fresh content on the next worker tick.
        bot.cleanup.remember(1, 9002, sent_at=1000 + RENEW_AFTER)
        await bot.refresh_due_views(now=1000 + RENEW_AFTER + 1)
        assert bot.telegram.sent == []
        assert bot.store.one('SELECT 1 FROM telegram_messages WHERE message_id=9002')
    asyncio.run(run())


def test_processing_defers_deletion_but_selects_destination_immediately(bot):
    async def run():
        inbox = bot.store.ensure_user(1)
        work = bot.store.create_folder(1, 'Работа')['id']
        await receive(bot, 'Ещё сохраняется', 1001)
        note = bot.store.notes(1)[0]
        bot.telegram.sent.clear()
        await bot.show_notes(1, None, work)
        assert bot.store.current_folder(1) == work
        assert not any(m == 'deleteMessage' for m, _ in bot.telegram.sent)
        assert bot.store.note(1, note['id'])['folder_id'] == inbox
        bot.store.update_note(1, note['id'], state='ready', delivery='sent', transcript_delivery='sent')
        await bot.refresh_due_views()
        assert any(m == 'deleteMessage' for m, _ in bot.telegram.sent)
        assert bot.store.one('SELECT dirty FROM folder_views WHERE owner=1')['dirty'] == 0
    asyncio.run(run())


def test_failed_delete_remains_retryable_and_expired_receipt_is_preserved(bot):
    async def run():
        inbox = bot.store.ensure_user(1)
        bot.cleanup.remember(1, 1001, sent_at=1)
        call = bot.telegram.call
        error = ProviderError('telegram_transport_unknown')

        async def fail(method, **payload):
            if method in {'deleteMessage', 'deleteMessages'} and 1001 in payload.get('message_ids', [payload.get('message_id')]):
                raise error
            return await call(method, **payload)

        bot.telegram.call = fail
        with pytest.raises(ProviderError):
            await bot.show_notes(1, None, inbox)
        assert bot.store.one('SELECT dirty FROM folder_views WHERE owner=1')['dirty'] == 1
        assert bot.store.one('SELECT * FROM telegram_messages WHERE message_id=1001')
        error = TelegramError(400, 'deleteMessage', "message can't be deleted")
        await bot.refresh_due_views()
        assert bot.store.one('SELECT * FROM telegram_messages WHERE message_id=1001')['view_blocked'] == 1
        assert bot.store.one('SELECT dirty FROM folder_views WHERE owner=1')['dirty'] == 0
    asyncio.run(run())


def test_rate_limit_retries_only_refused_send_and_keeps_unsaved_source(bot, monkeypatch):
    async def run():
        inbox = bot.store.ensure_user(1)
        note, _ = bot.store.add_note(1, inbox, {'message_id': 1001}, 'voice', 'file', 'ogg', 12, 1)
        bot.store.update_note(1, note['id'], state='asr_failed', delivery='sent', transcript_delivery='unknown')
        bot.cleanup.remember(1, 1001)
        call = bot.telegram.call
        refused = False

        async def limited(method, **payload):
            nonlocal refused
            if method == 'sendMessage' and not refused:
                refused = True
                raise TelegramError(429, method, 'Too Many Requests')
            return await call(method, **payload)

        async def no_wait(seconds):
            pass

        monkeypatch.setattr(asyncio, 'sleep', no_wait)
        bot.telegram.call = limited
        await bot.show_notes(1, None, inbox)
        assert refused
        assert 1001 not in deleted_ids(bot)
        assert bot.store.one('SELECT dirty FROM folder_views WHERE owner=1')['dirty'] == 0
        assert bot.store.one('SELECT * FROM telegram_messages WHERE message_id=1001')
        bot.store.set_action(1, 'create')
        with bot.store.db:
            bot.store.db.execute('UPDATE telegram_messages SET sent_at=1')
        await bot.refresh_due_views()
        assert bot.store.action(1) == 'create'
    asyncio.run(run())


@pytest.mark.parametrize("blocked", [False, True])
def test_scheduled_cleanup_keeps_settings_menu_and_cleans_all_known_threads(bot, blocked):
    async def run():
        assert RENEW_AFTER == 47 * 3600
        inbox = bot.store.ensure_user(1)
        old_note = saved(bot, inbox, 'Архивная запись', 1001)
        await bot.show_notes(1, None, inbox)
        await receive(bot, '/settings', 2001)
        menu_id = bot.view_menu_message_id(1)
        bot.cleanup.remember(1, 3001, 99, sent_at=1000)
        bot.cleanup.remember(2, 3002, 99, sent_at=1000)
        bot.messages.record(old_note, 3003, 98, 'source')
        if blocked:
            bot.cleanup.remember(1, 3004, sent_at=1000)
            call = bot.telegram.call

            async def fail(method, **payload):
                if method in {'deleteMessage', 'deleteMessages'} and 3004 in payload.get('message_ids', [payload.get('message_id')]):
                    raise TelegramError(400, method, "message can't be deleted")
                return await call(method, **payload)

            bot.telegram.call = fail
        before = bot.store.all('SELECT * FROM notes')
        bot.init_folder_view()
        bot.telegram.sent.clear()
        await bot.refresh_due_views(now=1000 + RENEW_AFTER - 1)
        assert not bot.telegram.sent
        await bot.refresh_due_views(now=1000 + RENEW_AFTER)
        deleted = deleted_ids(bot)
        assert {3001, 3003} <= deleted and 3002 not in deleted
        assert bot.bottom_state(1)['screen'] == 'settings:all'
        assert menu_id not in deleted
        assert bot.view_menu_message_id(1) == menu_id
        assert bot.store.one('SELECT 1 FROM telegram_messages WHERE owner=1 AND message_id=?', (menu_id,))
        assert all(m in {'deleteMessage', 'deleteMessages'} for m, _ in bot.telegram.sent)
        if blocked:
            assert bot.store.one('SELECT view_blocked FROM telegram_messages WHERE message_id=3004')['view_blocked'] == 1
        assert bot.store.all('SELECT * FROM notes') == before
        assert bot.store.current_folder(1) == inbox
        assert not any(m == 'deleteForumTopic' for m, _ in bot.telegram.sent)
    asyncio.run(run())


def test_settings_without_prior_folder_visit_and_return_to_folder(bot):
    async def run():
        await receive(bot, '/settings', 1001)
        assert bot.store.one('SELECT screen FROM folder_views WHERE owner=1')['screen']
        menu_id = bot.view_menu_message_id(1)
        bot.telegram.sent.clear()
        with bot.store.db:
            bot.store.db.execute('UPDATE telegram_messages SET sent_at=1')
        await bot.refresh_due_views()
        assert bot.bottom_state(1)['screen'] == 'settings:all'
        assert bot.view_menu_message_id(1) == menu_id
        assert all(m in {'deleteMessage', 'deleteMessages'} for m, _ in bot.telegram.sent)
        assert menu_id not in deleted_ids(bot)
        inbox = bot.store.current_folder(1)
        await bot.show_notes(1, None, inbox)
        assert bot.store.one('SELECT screen FROM folder_views WHERE owner=1')['screen'] is None
        menu_id = bot.view_menu_message_id(1)
        bot.telegram.sent.clear()
        with bot.store.db:
            bot.store.db.execute('UPDATE telegram_messages SET sent_at=1')
        await bot.refresh_due_views()
        # Even an empty folder retains the one message carrying its reply keyboard.
        assert bot.bottom_state(1)['screen'] == 'root'
        assert bot.view_menu_message_id(1) == menu_id
        assert menu_id not in deleted_ids(bot)
        assert all(m in {'deleteMessage', 'deleteMessages'} for m, _ in bot.telegram.sent)
        await bot.settings_menu(1, None)
    asyncio.run(run())


def test_old_topic_cleanup_preserves_new_folder_header(bot):
    async def run():
        inbox = bot.store.ensure_user(1)
        work = bot.store.create_folder(1, 'Работа')['id']
        saved(bot, inbox, 'Первая', 1001)
        saved(bot, work, 'Вторая', 1002)
        bot.cleanup.remember(1, 3001, 99)
        with bot.store.db:
            bot.store.db.execute('INSERT INTO deletion_jobs VALUES (1,0)')
            bot.store.db.execute("INSERT INTO deletion_targets VALUES (1,'topic',99,NULL)")
        await bot.show_notes(1, None, work)
        assert bot.telegram.sent[0][1]['text'] == 'Загружаю папку…'
        assert bot.telegram.sent[1][1]['text'] == '📁 Работа (страница 1 из 1)'
        assert bot.telegram.sent[1][0] == 'sendMessage'
        header = next(p for m, p in bot.telegram.sent if m == 'sendMessage' and p.get('keyboard'))
        assert '✅ Работа' in str(header)
        deleted = deleted_ids(bot)
        assert {1001, 1002, 3001} <= deleted
        assert any(p.get('text') == 'Вторая' for _, p in bot.telegram.sent)
        assert bot.store.one('SELECT dirty FROM folder_views WHERE owner=1')['dirty'] == 0
        await bot.settings_menu(1, None)
        assert bot.store.one('SELECT screen FROM folder_views WHERE owner=1')['screen']
    asyncio.run(run())


def test_switch_has_latest_page_and_keeps_folder_keyboard(bot):
    async def run():
        bot.store.set_message_buttons(1, True)
        old = bot.store.ensure_user(1)
        work = bot.store.create_folder(1, 'Работа')['id']
        await bot.show_notes(1, None, old)
        previous = {r['message_id'] for r in bot.store.all('SELECT * FROM telegram_messages')}
        for i in range(21):
            saved(bot, work, f'Запись {i}', 1000 + i)
        bot.telegram.sent.clear()
        await receive(bot, '📌 Работа', 2000)
        sent = [p for m, p in bot.telegram.sent if m == 'sendMessage'
                and p['text'] != 'Загружаю папку…' and not (p.get('keyboard') or {}).get('remove_keyboard')]
        assert len(sent) == 22
        assert sent[0]['text'] == '📁 Работа (страница 2 из 2)'
        assert 'Работа' in sent[1]['keyboard']['input_field_placeholder']
        assert bot.telegram.sent[next(i for i, (m, _) in enumerate(bot.telegram.sent)
                                      if m == 'sendMessage') + 1][0] == 'sendMessage'
        assert all('Заметки' not in p['text'] for p in sent)
        assert [p['text'] for p in sent[2:]] == [f'Запись {i}' for i in range(1, 21)]
        assert sent[0]['keyboard']['inline_keyboard'][0][0]['callback_data'] == f'folder:{work}:1'
        for p in sent[2:]:
            rows = p['keyboard']['inline_keyboard']
            assert [[b['text'] for b in row] for row in rows] == [['Переместить', 'Удалить', 'ИИ']]
        deleted = deleted_ids(bot)
        assert previous <= deleted
        await bot.show_main_menu(1)
        await bot.callback(1, None, 5000, f'foldermenu:{work}')
        assert '🗑 Удалить папку' in bot.bottom_state(1)['actions']
    asyncio.run(run())


@pytest.mark.parametrize("deferred", [False, True])
def test_folder_tap_keeps_latest_message_until_next_selection(bot, deferred):
    async def run():
        inbox = bot.store.ensure_user(1)
        work = bot.store.create_folder(1, 'Работа')['id']
        note = saved(bot, work, 'Обработка', 6001)
        before = bot.store.all('SELECT * FROM notes ORDER BY id')
        bot.cleanup.remember(2, 6002)
        await receive(bot, '📌 Работа', 7001)
        def deleted():
            return deleted_ids(bot)
        assert 6001 in deleted() and 7001 not in deleted() and 6002 not in deleted()
        assert bot.store.one('SELECT 1 FROM telegram_messages WHERE owner=1 AND message_id=7001')
        if deferred:
            bot.store.update_note(1, note['id'], state='processing')
        bot.telegram.sent.clear()
        await receive(bot, '📌 Заметки', 7002)
        assert bot.store.current_folder(1) == inbox
        assert 7002 not in deleted()
        if deferred:
            assert 7001 not in deleted()
        bot.init_folder_view()
        bot.init_bottom_menu()
        if deferred:
            bot.store.update_note(1, note['id'], state='ready')
        await bot.refresh_due_views()
        assert 7001 in deleted() and 7002 not in deleted() and 6002 not in deleted()
        assert bot.store.one('SELECT 1 FROM telegram_messages WHERE owner=1 AND message_id=7002')
        bot.telegram.sent.clear()
        await receive(bot, '📌 Работа', 7003)
        assert 7002 in deleted() and 7003 not in deleted()
        assert bot.store.all('SELECT * FROM notes ORDER BY id') == before
    asyncio.run(run())


@pytest.mark.parametrize("prefix", ["📁 ", "✅ ", "📌 ", "✓ 📌 "])
def test_selected_folder_button_does_not_clear_or_replay_notes(bot, prefix):
    async def run():
        inbox = bot.store.ensure_user(1)
        work = bot.store.create_folder(1, 'Работа')['id']
        saved(bot, inbox, 'Первая запись', 1001)
        saved(bot, work, 'Рабочая запись', 1002)
        await receive(bot, '📌 Работа', 2001)
        before = bot.store.one('SELECT * FROM folder_views WHERE owner=1')
        notes = bot.store.all('SELECT * FROM notes ORDER BY id')
        bot.telegram.sent.clear()
        await receive(bot, prefix + 'Работа', 2002)
        assert all(method == 'deleteMessage' and payload['message_id'] == 2002
                   for method, payload in bot.telegram.sent)
        assert bot.store.one('SELECT * FROM folder_views WHERE owner=1') == before
        assert bot.store.all('SELECT * FROM notes ORDER BY id') == notes
        assert bot.store.current_folder(1) == work
        bot.telegram.sent.clear()
        await receive(bot, '📌 Заметки', 2003)
        assert bot.store.current_folder(1) == inbox
        assert any(payload.get('text') == 'Первая запись' for _, payload in bot.telegram.sent)
    asyncio.run(run())


@pytest.mark.parametrize("missing", [False, True])
def test_cleanup_does_not_resurrect_ai_receipts_or_retry_blocked_ids(bot, missing):
    async def run():
        folder = bot.store.current_folder(1)
        note = saved(bot, folder, "Сохранённый контекст", 1001)
        conversation = bot.ai_state.start_note_conversation(1, note['id'])
        for mid in (1001, 2001, 3001):
            bot.ai_state.link(1, mid, conversation)
        bot.messages.record(note, 2001, None, 'view')
        bot.messages.removed(1, note['id'], 2001)
        bot.cleanup.remember(1, 3001)
        with bot.store.db:
            bot.store.db.execute('UPDATE telegram_messages SET view_blocked=1 WHERE message_id=3001')
        original = bot.telegram.call
        async def call(method, **payload):
            if missing and method == 'deleteMessage':
                bot.telegram.sent.append((method, payload))
                raise TelegramError(400, method, 'message to delete not found')
            return await original(method, **payload)
        bot.telegram.call = call
        before = bot.ai_state.note_context(1, conversation)
        await bot.clear_folder_view(1, None, all_threads=True)
        assert [p['message_id'] for m, p in bot.telegram.sent if m == 'deleteMessage'] == [1001]
        bot.telegram.sent.clear()
        await bot.clear_folder_view(1, None, all_threads=True)
        assert not bot.telegram.sent
        assert bot.ai_state.note_context(1, conversation) == before
        assert bot.ai_state.conversation(1, conversation)
        assert bot.store.note(1, note['id'])['deleted'] == 0
    asyncio.run(run())


def test_selected_folder_restores_latest_page_after_cleanup_and_restart(bot, tmp_path):
    async def run():
        folder = bot.store.current_folder(1)
        bot.store.set_folder_page_size(1, 10)
        for i in range(12):
            saved(bot, folder, f'Запись {i}', 1000 + i)
        await bot.show_notes(1, None, folder)
        before = bot.store.all('SELECT * FROM notes ORDER BY id')
        menu_id = bot.view_menu_message_id(1)
        with bot.store.transaction():
            bot.store.db.execute('UPDATE telegram_messages SET sent_at=1000')
        bot.telegram.sent.clear()
        await bot.refresh_due_views(now=1000 + RENEW_AFTER)
        assert all(m in {'deleteMessage', 'deleteMessages'} for m, _ in bot.telegram.sent)
        assert bot.store.all('SELECT message_id FROM telegram_messages WHERE owner=1') == [{'message_id': menu_id}]
        store = Store(tmp_path / 'archive.sqlite3', bot.store.limits)
        resumed = make_bot(tmp_path, store)
        resumed.telegram.message_sequence = 10000
        try:
            await resumed.refresh_due_views(now=1000 + 2 * RENEW_AFTER)
            assert resumed.telegram.sent == []
            await receive(resumed, '✅ Заметки', 8001)
            texts = [p['text'] for m, p in resumed.telegram.sent if m == 'sendMessage']
            assert [t for t in texts if t.startswith('Запись ')] == [f'Запись {i}' for i in range(2, 12)]
            assert not any(m == 'editMessageReplyMarkup' for m, _ in resumed.telegram.sent)
            resumed.telegram.sent.clear()
            await receive(resumed, '✅ Заметки', 8002)
            assert not any(m.startswith('send') for m, _ in resumed.telegram.sent)
            await resumed.callback(1, None, None, f'folder:{folder}:1')
            texts = [p['text'] for m, p in resumed.telegram.sent if m == 'sendMessage']
            assert [t for t in texts if t.startswith('Запись ')] == ['Запись 0', 'Запись 1']
            assert store.all('SELECT * FROM notes ORDER BY id') == before
        finally:
            store.close()
    asyncio.run(run())


def test_interrupted_scheduled_cleanup_retries_only_deletion_after_restart(bot, tmp_path):
    async def run():
        folder = bot.store.current_folder(1)
        note = saved(bot, folder, 'Сохранить в архиве', 1001)
        await bot.show_notes(1, None, folder)
        with bot.store.transaction():
            bot.store.db.execute('UPDATE telegram_messages SET sent_at=1000')
        # The first batch removes the only expired content; the retry still has
        # to clear the remaining, younger messages without sending a new page.
        for mid in range(9000, 9100):
            bot.cleanup.remember(1, mid, sent_at=1000 + RENEW_AFTER - 10)
        menu_id = bot.view_menu_message_id(1)
        call = bot.telegram.call
        batches = 0

        async def interrupt(method, **payload):
            nonlocal batches
            if method in {'deleteMessage', 'deleteMessages'}:
                batches += 1
                if batches == 2:
                    raise ProviderError('telegram_transport_unknown')
            return await call(method, **payload)

        bot.telegram.call = interrupt
        bot.telegram.sent.clear()
        await bot.refresh_due_views(now=1000 + RENEW_AFTER)
        assert batches == 2
        assert len(deleted_ids(bot)) == 100
        store = Store(tmp_path / 'archive.sqlite3', bot.store.limits)
        resumed = make_bot(tmp_path, store)
        try:
            await resumed.refresh_due_views(now=1000 + RENEW_AFTER + 1)
            assert deleted_ids(resumed) == {9099}
            assert all(m in {'deleteMessage', 'deleteMessages'} for m, _ in resumed.telegram.sent)
            assert store.all('SELECT message_id FROM telegram_messages WHERE owner=1') == [{'message_id': menu_id}]
            assert store.note(1, note['id'])['deleted'] == 0
            resumed.telegram.sent.clear()
            await resumed.refresh_due_views(now=1000 + RENEW_AFTER + 2)
            assert resumed.telegram.sent == []
        finally:
            store.close()
    asyncio.run(run())


def test_scheduled_cleanup_keeps_reply_keyboard_behind_inline_record_actions(bot):
    async def run():
        folder = bot.store.current_folder(1)
        note = saved(bot, folder, 'Запись с действиями', 1001)
        await bot.show_notes(1, None, folder)
        menu_id = bot.view_menu_message_id(1)
        await bot.callback(1, None, None, f"delete:{note['id']}")
        prompt_id = bot.bottom_state(1)['inline_prompt_id']
        with bot.store.transaction():
            bot.store.db.execute('UPDATE telegram_messages SET sent_at=1000')
        bot.telegram.sent.clear()
        await bot.refresh_due_views(now=1000 + RENEW_AFTER)
        assert prompt_id in deleted_ids(bot) and menu_id not in deleted_ids(bot)
        assert all(m in {'deleteMessage', 'deleteMessages'} for m, _ in bot.telegram.sent)
        assert bot.store.note(1, note['id'])['deleted'] == 0
        bot.telegram.sent.clear()
        await receive(bot, '✅ Заметки', 2001)
        assert any(p.get('text') == 'Запись с действиями' for _, p in bot.telegram.sent)
    asyncio.run(run())


@pytest.mark.parametrize('kind,field', [('video', 'video'), ('file', 'document')])
def test_return_to_folder_restores_video_once(bot, kind, field):
    async def run():
        inbox = bot.store.ensure_user(1)
        other = bot.store.create_folder(1, 'Работа')['id']
        note, _ = bot.store.add_note(1, inbox, {'message_id': 1001}, kind, 'original-video', 'mp4',
                                     transcript='Подпись')
        bot.store.update_note(1, note['id'], state='ready', delivery='sent', transcript_delivery='sent')
        await bot.show_notes(1, None, other)
        assert not any(field in payload for _, payload in bot.telegram.sent)
        bot.telegram.sent.clear()
        await bot.show_notes(1, None, inbox)
        assert [p[field] for m, p in bot.telegram.sent if m == 'send' + field.title()] == ['original-video']
        assert sum(p.get('text') == 'Подпись' for _, p in bot.telegram.sent) == 1

    asyncio.run(run())
