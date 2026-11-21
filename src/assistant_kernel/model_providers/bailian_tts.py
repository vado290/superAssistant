"""Non-streaming Qwen3-TTS Flash. Signed result URLs stay inside the adapter."""
import asyncio
import hashlib
import io
import re
import tempfile
import wave
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from assistant_kernel.storage import ProjectRuntimeManager


def endpoint(route):
    if route['capability'] != 'tts' or route['model'] != 'qwen3-tts-flash' or route['protocol'] != 'openai_chat':
        return None
    match = re.fullmatch(r'https://(dashscope(?:-intl)?\.aliyuncs\.com|[a-zA-Z0-9-]+\.(?:cn-beijing|ap-southeast-1)\.maas\.aliyuncs\.com)/compatible-mode/v1/?', route.get('base_url') or '')
    if match:
        return 'https://' + match[1] + '/api/v1/services/aigc/multimodal-generation/generation'


def save_wav(settings, project_id, data):
    try:
        with wave.open(io.BytesIO(data)) as wav:
            frames = wav.getnframes()
            size = frames * wav.getnchannels() * wav.getsampwidth()
            if not 0 < size <= len(data) or len(wav.readframes(frames)) != size:
                raise ValueError('incomplete WAV audio')
    except (wave.Error, EOFError) as exc:
        raise ValueError('invalid WAV audio') from exc
    digest = hashlib.sha256(data).hexdigest()
    relative = f'runtime/attachments/{digest}.wav'
    runtime = ProjectRuntimeManager(settings.data_root)
    path = runtime.resolve_vault_file(project_id, relative)
    if path != runtime.describe(project_id).vault_root.resolve() / relative:
        raise ValueError('invalid audio destination')
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        tmp = Path(out.name)
    try:
        tmp.write_bytes(data)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)
    return {'path': relative, 'media_type': 'audio/wav', 'sha256': digest, 'size': len(data)}


async def synthesize(settings, project_id, route, key, inputs):
    text = inputs.get('text')
    if not isinstance(text, str) or not text.strip():
        raise ValueError('TTS requires non-empty text')
    payload = {'text': text, 'voice': inputs.get('voice', 'Cherry')}
    if 'language_type' in inputs:
        payload['language_type'] = inputs['language_type']
    async with httpx.AsyncClient(timeout=90, follow_redirects=False) as client:
        reply = await client.post(endpoint(route), headers={'Authorization': 'Bearer ' + key},
                                  json={'model': route['model'], 'input': payload})
        reply.raise_for_status()
        raw = reply.json()
        url = urlsplit(((raw.get('output') or {}).get('audio') or {}).get('url') or '')
        if url.scheme not in ('https', 'http') or url.username or url.password or url.port or not re.fullmatch(
                r'dashscope-result[-a-z0-9]*\.oss[-a-z0-9]+\.aliyuncs\.com', url.hostname or ''):
            raise ValueError('missing or unsupported Bailian audio location')
        audio = bytearray()
        async with client.stream('GET', url._replace(scheme='https').geturl()) as response:
            if not response.is_success:
                raise RuntimeError(f'audio download failed (HTTP {response.status_code})')
            async for chunk in response.aiter_bytes(65536):
                audio.extend(chunk)
                if len(audio) > 32 * 1024 * 1024:
                    raise ValueError('audio exceeds 32 MiB')
    ref = await asyncio.to_thread(save_wav, settings, project_id, audio)
    return {'audio': ref, 'usage': {'characters': (raw.get('usage') or {}).get('characters')}}
