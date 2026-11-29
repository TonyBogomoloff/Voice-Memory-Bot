import asyncio
import json
from email import policy
from email.parser import BytesParser

import httpx
import pytest

from voice_memory_bot.config import Config
from voice_memory_bot.providers import OpenAITranscription, ProviderError


@pytest.mark.parametrize('prompt', [None, 'Folder names / Названия папок.'])
def test_openai_transcribes_original_ogg_without_forcing_language(tmp_path, prompt):
    path = tmp_path / 'voice.ogg'
    original = b'OggS-original-audio'
    path.write_bytes(original)
    requests = []

    def handle(request):
        requests.append(request)
        assert str(request.url) == 'https://api.openai.com/v1/audio/transcriptions'
        assert request.headers['Authorization'] == 'Bearer PRIVATE_KEY'
        message = BytesParser(policy=policy.default).parsebytes(
            b'Content-Type: ' + request.headers['Content-Type'].encode() + b'\r\n\r\n' + request.content)
        parts = {part.get_param('name', header='content-disposition'): part for part in message.iter_parts()}
        assert set(parts) == {'file', 'model'} | ({'prompt'} if prompt else set())
        assert parts['model'].get_payload(decode=True) == b'gpt-transcribe'
        assert parts['file'].get_filename() == 'voice.ogg'
        assert parts['file'].get_content_type() == 'audio/ogg'
        assert parts['file'].get_payload(decode=True) == original
        if prompt:
            assert parts['prompt'].get_payload(decode=True).decode() == prompt
        return httpx.Response(200, json={'text': '  Привет, hello!  ', 'languages': [{'code': 'ru'}]})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            assert await OpenAITranscription('PRIVATE_KEY', client=client).transcribe(
                path, prompt=prompt) == 'Привет, hello!'

    asyncio.run(run())
    assert len(requests) == 1 and path.read_bytes() == original


@pytest.mark.parametrize('body', [[], {}, {'text': None}, {'text': 'x' * 200_001}, 'invalid json'])
def test_invalid_transcription_response_is_private_and_preserves_audio(tmp_path, body):
    path = tmp_path / 'voice.ogg'
    path.write_bytes(b'original')

    def handle(request):
        return httpx.Response(200, content=body) if isinstance(body, str) else httpx.Response(200, json=body)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            with pytest.raises(ProviderError, match='^openai_invalid_response$'):
                await OpenAITranscription('PRIVATE_KEY', client=client).transcribe(path)

    asyncio.run(run())
    assert path.read_bytes() == b'original'


def test_uncertain_transcription_is_not_retried_or_leaked(tmp_path):
    path = tmp_path / 'voice.ogg'
    path.write_bytes(b'original')
    requests = []

    def handle(request):
        requests.append(request)
        raise httpx.ReadTimeout('PRIVATE_KEY and private provider details', request=request)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            with pytest.raises(ProviderError, match='^openai_transport_unknown$'):
                await OpenAITranscription('PRIVATE_KEY', client=client).transcribe(path)

    asyncio.run(run())
    assert len(requests) == 1 and path.read_bytes() == b'original'


def test_old_groq_config_uses_shared_openai_key_and_default_model(tmp_path):
    app = tmp_path / 'app.json'
    app.write_text(json.dumps({'allowed_user_ids': [1], 'groq_model': 'whisper-large-v3-turbo'}))
    secrets = tmp_path / 'shared.json'
    shared = {'bot_token_your_audio_notes': '1:token', 'groq_voice': 'OLD_KEY',
              'openai_secret_key': 'OPENAI_KEY'}
    secrets.write_text(json.dumps(shared))
    config = Config.load(app, secrets)
    assert config.openai_api_key == 'OPENAI_KEY' and config.asr_model == 'gpt-transcribe'
    assert 'OPENAI_KEY' not in repr(config)
    del shared['openai_secret_key']
    secrets.write_text(json.dumps(shared))
    with pytest.raises(ValueError, match='openai_api_key'):
        Config.load(app, secrets)
