"""Call only isolated ASGI routes with temporary SQLite and a generated WAV."""
import asyncio
import io
import wave

import httpx

from oido.api.http import create_app
from oido.config import OidoConfig
from oido.service.analyses import AnalysisService
from oido.storage.db import migrate, open_db
from oido.workers import executor


def test_wait_cancel_and_tombstone(tmp_path, monkeypatch):
    monkeypatch.setenv('OIDO_AUTH_TOKEN', 'synthetic-est-audit-token')
    monkeypatch.setenv('OIDO_SIREN_AUTH_TOKEN', 'synthetic-siren-audit-token')
    monkeypatch.setattr(executor, 'EXECUTOR_ACTIVE', True)
    config = OidoConfig(data_root=tmp_path)
    for flag in ('ingest', 'offline_analysis', 'environment_analysis'):
        config.flags[flag] = True
    config.ensure_dirs()
    conn = open_db(config.data_root / 'metadata/oido.sqlite3')
    migrate(conn, config.migrations_dir)
    app = create_app(config, conn=conn)
    result = io.BytesIO()
    with wave.open(result, 'wb') as wav:
        wav.setparams((1, 2, 16000, 0, 'NONE', 'not compressed'))
        wav.writeframes(bytes(16000))
    audio = result.getvalue()
    ref = 'siren:env_synthetic_call'
    auth = {'Authorization': 'Bearer synthetic-siren-audit-token'}
    request = {'audio_ref': ref, 'idempotency_key': 'synthetic-wait', 'profile': 'environment', 'wait_ms': 4000}
    ingest_headers = {**auth, 'X-Oido-Audio-Ref': ref, 'X-Oido-Mime': 'audio/wav'}

    async def scenario():
        waiting = asyncio.Event()
        get = AnalysisService.get

        def observe_poll(service, analysis_id, *, principal):
            record = get(service, analysis_id, principal=principal)
            waiting.set()
            return record

        monkeypatch.setattr(AnalysisService, 'get', observe_poll)
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url='http://isolation.invalid') as client:
            orig = await client.post('/v1/audio:ingest', headers=ingest_headers, content=audio)
            assert orig.status_code == 200
            pending = asyncio.create_task(client.post('/v1/analyses', headers=auth, json=request))
            await asyncio.wait_for(waiting.wait(), timeout=1)
            assert not pending.done()
            cancelled = await client.post('/v1/analyses:cancel-by-key', headers=auth,
                                          json={'idempotency_key': request['idempotency_key'], 'purge_temporary': True})
            waited = await asyncio.wait_for(pending, timeout=2)
            assert cancelled.status_code == 200
            assert cancelled.json()['purged_temporary_assets'] == 1
            tombstone = conn.execute('SELECT lifecycle FROM audio_assets WHERE audio_id=?', (orig.json()['audio_id'],)).fetchone()[0]
            replay = await client.post('/v1/audio:ingest', headers=ingest_headers, content=audio)
            read = await client.post('/v1/analyses', headers=auth,
                                     json={**request, 'wait_ms': 0, 'idempotency_key': 'synthetic-new'})
            sample = {'cancel_http': cancelled.status_code, 'purged': cancelled.json()['purged_temporary_assets'],
                      'wait_http': waited.status_code, 'wait_code': waited.json().get('code'), 'lifecycle': tombstone, 'reingest_http': replay.status_code, 'reingest_code': replay.json().get('code'),
                      'same_id': replay.json().get('audio_id') == orig.json()['audio_id'],
                      'deduplicated': replay.json().get('deduplicated'), 'fresh_analyze_http': read.status_code}
            assert sample == {'cancel_http': 200, 'purged': 1, 'wait_http': 404, 'wait_code': 'NOT_VISIBLE', 'lifecycle': 'tombstoned',
                              'reingest_http': 410, 'reingest_code': 'ASSET_TOMBSTONED', 'same_id': False, 'deduplicated': None, 'fresh_analyze_http': 404}

    try:
        asyncio.run(scenario())
    finally:
        conn.close()
