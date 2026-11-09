import asyncio
import json

import httpx
import pytest
from support.base import make_bot
from support.commands import bot as bot
from support.commands import receive
from support.folders import saved

from voice_memory_bot.config import Limits
from voice_memory_bot.folder_view import RENEW_AFTER
from voice_memory_bot.providers import ProviderError, Telegram, TelegramError
from voice_memory_bot.store import Store


def receipts(bot, note):
    return {row['message_id'] for row in bot.store.all(
        "SELECT message_id FROM note_messages WHERE owner=? AND note_id=? AND deleted=0 AND kind='view'",
        (note['owner'], note['id']))}


def missing_messages(bot, missing, *, unknown=()):
    original = bot.telegram.call

    async def call(method, **payload):
        if method == 'editMessageReplyMarkup':
            mid = payload['message_id']
            if mid in missing or mid in unknown:
                bot.telegram.sent.append((method, payload))
                if mid in unknown:
                    raise ProviderError('telegram_transport_unknown')
                raise TelegramError(400, method, 'Bad Request: message to edit not found')
        return await original(method, **payload)

    bot.telegram.call = call


@pytest.mark.parametrize(('code', 'description', 'expected'), [
    (200, '', True), (400, 'message is not modified', True),
    (400, 'message to edit not found', False), (400, "message can't be edited", None),
    (400, 'chat not found', None), (403, 'bot was blocked by the user', None),
    (429, 'Too Many Requests', None), (500, 'message to edit not found', None),
    (0, '', None),
])
def test_probe_preserves_exact_keyboard_and_classifies_only_confirmed_absence(code, description, expected):
    async def run():
        requests = []
        markup = {'inline_keyboard': [[{'text': '📁 Original', 'callback_data': 'x',
                                       'icon_custom_emoji_id': '123'}]]}

        def handler(request):
            requests.append((request.url.path.rsplit('/', 1)[-1], json.loads(request.content)))
            if not code:
                raise httpx.ReadTimeout('uncertain', request=request)
            body = {'ok': True, 'result': {'message_id': 11}} if code == 200 else {
                'ok': False, 'error_code': code, 'description': description}
            return httpx.Response(code, json=body)

        telegram = Telegram('123:test', httpx.AsyncClient(transport=httpx.MockTransport(handler)))
        telegram.on_message = lambda *args: pytest.fail('probe must not recreate delivery receipts')
        telegram.on_message_state = lambda *args: pytest.fail('probe must not update stored keyboard')
        try:
            assert await telegram.message_exists(1, 11, markup) is expected
        finally:
            await telegram.close()
        assert requests == [('editMessageReplyMarkup', {'chat_id': 1, 'message_id': 11, 'reply_markup': markup})]
    asyncio.run(run())


def test_switch_deletes_only_missing_record_before_cleanup_and_preserves_other_owners(bot):
    async def run():
        folder = bot.store.current_folder(1)
        work = bot.store.create_folder(1, 'Работа')['id']
        removed = saved(bot, folder, 'Удалённая запись', 1001)
        kept = saved(bot, folder, 'Сохранить', 1002)
        child, _ = bot.store.add_note(1, folder, {'message_id': 1003,
            'reply_to_message': {'message_id': 1001}}, 'text', transcript='Самостоятельный ответ')
        bot.store.update_note(1, child['id'], state='ready', delivery='sent', transcript_delivery='sent')
        saved(bot, work, 'Другая папка', 1004)
        bot.archive.persist_text(bot.store.note(1, removed['id']), bot.store.folder(1, folder))
        directory = bot.archive.directory(removed)
        await bot.show_notes(1, None, folder)
        missing = receipts(bot, removed)
        assert missing and directory.exists()
        other, _ = bot.store.add_note(2, bot.store.ensure_user(2), {'message_id': min(missing)},
                                      'text', transcript='Другой пользователь')
        bot.messages.record(other, min(missing), None, 'view')
        bot.cleanup.remember(2, min(missing))
        bot.cleanup.remember_state(2, {'message_id': min(missing)})
        missing_messages(bot, missing)
        bot.telegram.sent.clear()
        await bot.show_notes(1, None, work)
        assert bot.store.one('SELECT deleted,transcript FROM notes WHERE id=?', (removed['id'],)) == {
            'deleted': 1, 'transcript': None}
        assert not directory.exists()
        assert bot.store.note(1, kept['id']) and bot.store.note(1, child['id'])
        assert bot.store.note(2, other['id'])['transcript'] == 'Другой пользователь'
        calls = bot.telegram.sent
        checks = [i for i, (method, _) in enumerate(calls) if method == 'editMessageReplyMarkup']
        clears = [i for i, (method, _) in enumerate(calls) if method in {'deleteMessage', 'deleteMessages'}]
        assert checks and max(checks) < min(clears)
        assert all(p['chat_id'] == 1 for m, p in calls if m == 'editMessageReplyMarkup')
        await bot.show_notes(1, None, folder)
        assert not bot.store.one('SELECT 1 FROM notes WHERE id=? AND deleted=0', (removed['id'],))
    asyncio.run(run())


def test_page_switch_reconciles_outgoing_page_before_recount_and_clamp(bot):
    async def run():
        folder = bot.store.current_folder(1)
        bot.store.set_folder_page_size(1, 10)
        notes = [saved(bot, folder, f'Запись {i}', 1000 + i) for i in range(11)]
        await bot.show_notes(1, None, folder)
        missing_messages(bot, receipts(bot, notes[-1]))
        bot.telegram.sent.clear()
        await bot.show_notes(1, None, folder, page=1)
        assert len(bot.store.notes(1, folder, limit=None)) == 10
        assert bot.store.one('SELECT page FROM folder_views WHERE owner=1')['page'] == 0
        assert any(p.get('text') == 'Запись 0' for _, p in bot.telegram.sent)
    asyncio.run(run())


def test_no_probe_for_initial_render_same_page_or_scheduled_renewal(bot):
    async def run():
        folder = bot.store.current_folder(1)
        note = saved(bot, folder, 'Оставить до переключения', 1001)
        await bot.show_notes(1, None, folder)
        missing_messages(bot, receipts(bot, note))
        await bot.show_notes(1, None, folder, page=0)
        await bot.select_folder_button(1, None, '📁 Заметки')
        await bot.refresh_due_views(now=RENEW_AFTER + 10**10)
        assert not any(m == 'editMessageReplyMarkup' for m, _ in bot.telegram.sent)
        assert bot.store.note(1, note['id'])
    asyncio.run(run())


@pytest.mark.parametrize('remaining', ['present', 'unknown', 'legacy', 'missing'])
def test_multipart_record_requires_all_visible_parts_confirmed_missing(bot, remaining):
    async def run():
        folder = bot.store.current_folder(1)
        work = bot.store.create_folder(1, 'Работа')['id']
        note = saved(bot, folder, 'Т' * 4000, 1001)
        await bot.show_notes(1, None, folder)
        first, second = sorted(receipts(bot, note))
        if remaining == 'legacy':
            with bot.store.transaction():
                bot.store.db.execute('UPDATE telegram_messages SET probe_markup=NULL WHERE message_id=?', (second,))
        missing_messages(bot, {first, second} if remaining == 'missing' else {first},
                         unknown={second} if remaining == 'unknown' else set())
        await bot.show_notes(1, None, work)
        row = bot.store.one('SELECT deleted FROM notes WHERE id=?', (note['id'],))
        assert bool(row['deleted']) == (remaining == 'missing')
    asyncio.run(run())


def test_busy_navigation_survives_restart_and_checks_old_folder_before_deferred_clear(bot, tmp_path):
    async def run():
        folder = bot.store.current_folder(1)
        work = bot.store.create_folder(1, 'Работа')['id']
        note = saved(bot, folder, 'Удалённая запись', 1001)
        await bot.show_notes(1, None, folder)
        missing = receipts(bot, note)
        bot.store.update_note(1, note['id'], state='processing')
        bot.telegram.sent.clear()
        await bot.show_notes(1, None, work)
        assert not any(m == 'editMessageReplyMarkup' for m, _ in bot.telegram.sent)
        assert bot.store.current_folder(1) == work
        store = Store(tmp_path / 'archive.sqlite3', Limits())
        resumed = make_bot(tmp_path, store)
        try:
            store.update_note(1, note['id'], state='ready')
            missing_messages(resumed, missing)
            await resumed.refresh_due_views()
            assert store.one('SELECT deleted FROM notes WHERE id=?', (note['id'],))['deleted'] == 1
            assert store.one('SELECT dirty,sync_folder_id FROM folder_views WHERE owner=1') == {
                'dirty': 0, 'sync_folder_id': None}
        finally:
            store.close()
    asyncio.run(run())


def test_uncertain_bot_cleanup_is_durable_and_never_treated_as_user_deletion(bot, tmp_path):
    async def run():
        folder = bot.store.current_folder(1)
        work = bot.store.create_folder(1, 'Работа')['id']
        note = saved(bot, folder, 'Не удалять из архива', 1001)
        await bot.show_notes(1, None, folder)
        mids = receipts(bot, note)

        def handler(request):
            assert bot.store.one('SELECT cleanup_started FROM telegram_messages WHERE message_id=?',
                                 (min(mids),))['cleanup_started'] == 1
            raise httpx.ReadTimeout('lost deletion response', request=request)

        telegram = Telegram('123:test', httpx.AsyncClient(transport=httpx.MockTransport(handler)))
        telegram.on_delete = bot.cleanup.begin_delete
        try:
            with pytest.raises(ProviderError):
                await telegram.call('deleteMessages', chat_id=1, message_ids=sorted(mids))
        finally:
            await telegram.close()
        store = Store(tmp_path / 'archive.sqlite3', Limits())
        resumed = make_bot(tmp_path, store)
        try:
            missing_messages(resumed, mids)
            await resumed.show_notes(1, None, work)
            assert store.note(1, note['id'])
            assert not any(m == 'editMessageReplyMarkup' for m, _ in resumed.telegram.sent)
        finally:
            store.close()
    asyncio.run(run())


def test_partial_bot_cleanup_cannot_turn_remaining_missing_parts_into_record_deletion(bot):
    async def run():
        folder = bot.store.current_folder(1)
        work = bot.store.create_folder(1, 'Работа')['id']
        note = saved(bot, folder, 'Т' * 4000, 1001)
        await bot.show_notes(1, None, folder)
        first, second = sorted(receipts(bot, note))
        missing_messages(bot, {second})
        clear = bot.clear_folder_view

        async def interrupted(*args, **kwargs):
            await bot.delete_view_batch(1, [first])
            raise ProviderError('telegram_transport_unknown')

        bot.clear_folder_view = interrupted
        with pytest.raises(ProviderError):
            await bot.show_notes(1, None, work)
        assert bot.store.note(1, note['id'])
        assert bot.store.one('SELECT displayed_folder_id FROM folder_views WHERE owner=1')['displayed_folder_id'] == ''
        bot.clear_folder_view = clear
        bot.telegram.sent.clear()
        await bot.show_notes(1, None, folder)
        assert bot.store.note(1, note['id'])
        assert not any(m == 'editMessageReplyMarkup' for m, _ in bot.telegram.sent)
    asyncio.run(run())


def test_partly_attempted_cleanup_excludes_whole_record(bot):
    async def run():
        folder = bot.store.current_folder(1)
        work = bot.store.create_folder(1, 'Работа')['id']
        note = saved(bot, folder, 'Т' * 4000, 1001)
        await bot.show_notes(1, None, folder)
        first, second = sorted(receipts(bot, note))
        bot.cleanup.begin_delete(1, [first])
        missing_messages(bot, {first, second})
        await bot.show_notes(1, None, work)
        assert bot.store.note(1, note['id'])
    asyncio.run(run())


def test_new_source_and_note_moved_during_probe(bot):
    async def run():
        folder = bot.store.current_folder(1)
        work = bot.store.create_folder(1, 'Работа')['id']
        await receive(bot, 'Удалил новое сообщение', 1001)
        removed = bot.store.notes(1)[0]
        bot.store.update_note(1, removed['id'], state='ready', delivery='sent', transcript_delivery='sent')
        missing_messages(bot, {1001})
        await bot.show_notes(1, None, work)
        assert bot.store.one('SELECT deleted FROM notes WHERE id=?', (removed['id'],))['deleted'] == 1
        note = saved(bot, work, 'Переместилась во время проверки', 1002)
        await bot.show_notes(1, None, work)

        async def moved(*args):
            bot.store.update_note(1, note['id'], folder_id=folder)
            return False

        bot.telegram.message_exists = moved
        await bot.show_notes(1, None, folder)
        assert bot.store.note(1, note['id'])['folder_id'] == folder
    asyncio.run(run())


def test_real_provider_tracks_returned_keyboards_and_reconciles_without_forwarding(bot):
    async def run():
        sequence = 9000
        missing = set()
        calls = []

        def handler(request):
            nonlocal sequence
            method = request.url.path.rsplit('/', 1)[-1]
            payload = json.loads(request.content)
            calls.append(method)
            if method == 'editMessageReplyMarkup':
                description = ('message to edit not found' if payload['message_id'] in missing
                               else 'message is not modified')
                return httpx.Response(400, json={'ok': False, 'error_code': 400, 'description': description})
            result = True
            if method == 'sendMessage':
                sequence += 1
                result = {'message_id': sequence, 'date': 123456, 'chat': {'id': payload['chat_id']}}
                if 'inline_keyboard' in payload.get('reply_markup', {}):
                    result['reply_markup'] = payload['reply_markup']
            return httpx.Response(200, json={'ok': True, 'result': result})

        bot.telegram = Telegram('123:test', httpx.AsyncClient(transport=httpx.MockTransport(handler)))
        bot.init_cleanup()
        try:
            folder = bot.store.current_folder(1)
            work = bot.store.create_folder(1, 'Работа')['id']
            note = saved(bot, folder, 'Удалить после смены папки', 1001)
            await bot.show_notes(1, None, folder)
            missing.update(receipts(bot, note))
            assert missing
            assert bot.store.one('SELECT probe_markup FROM telegram_messages WHERE message_id=?',
                                 (min(missing),))['probe_markup'] is not None
            await bot.show_notes(1, None, work)
            assert bot.store.one('SELECT deleted FROM notes WHERE id=?', (note['id'],))['deleted'] == 1
            assert 'forwardMessage' not in calls and 'copyMessage' not in calls
        finally:
            await bot.telegram.close()
    asyncio.run(run())
