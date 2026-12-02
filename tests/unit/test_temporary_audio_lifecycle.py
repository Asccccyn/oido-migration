"""Temporary media lifecycle through the actual handlers, isolated DB and bytes."""
import pytest
from fastapi.testclient import TestClient

from oido.api.http import create_app
from oido.config import OidoConfig
from oido.service.analyses import AnalysisService, AnalysisError
from oido.service.assets import AssetService
from oido.service.ingest import IngestService, RefError
from oido.storage.db import migrate, open_db
from oido.storage.objects import ObjectStore


def test_temporary_cancel_does_not_cancel_another_job_and_retries_cleanup(tmp_path, monkeypatch):
    monkeypatch.setenv('OIDO_AUTH_TOKEN', 'synthetic-est-audio')
    monkeypatch.setenv('OIDO_SIREN_AUTH_TOKEN', 'synthetic-siren-audio')
    cfg = OidoConfig(data_root=tmp_path)
    for flag in ('ingest','offline_analysis','environment_analysis'):
        cfg.flags[flag] = True
    cfg.ensure_dirs()
    conn = open_db(cfg.data_root/'metadata/oido.sqlite3')
    migrate(conn,cfg.migrations_dir)
    auth = {'Authorization':'Bearer synthetic-siren-audio'}
    ref = 'siren:env_shared'
    upload = lambda r: {**auth,'X-Oido-Audio-Ref':r,'X-Oido-Mime':'audio/wav'}
    try:
        with TestClient(create_app(cfg,conn=conn)) as client:
            early = {'audio_ref':'siren:env_inflight','idempotency_key':'inflight','purge_temporary':True}
            assert client.post('/v1/analyses:cancel-by-key',headers=auth,json=early).json()['temporary_audio_state']=='cancelled_before_ingest'
            assert client.post('/v1/analyses:cancel-by-key',headers=auth,json=early).json()['temporary_audio_state']=='cancelled_before_ingest'
            assert client.post('/v1/audio:ingest',headers=upload(early['audio_ref']),content=b'bytes').status_code==410
            aid = client.post('/v1/audio:ingest',headers=upload(ref),content=b'bytes').json()['audio_id']
            other = client.post('/v1/audio:ingest',headers=upload('siren:env_other'),content=b'bytes').json()['audio_id']
            assert aid!=other
            def analyze(key):
                return client.post('/v1/analyses',headers=auth,json={'audio_ref':ref,'profile':'environment',
                    'idempotency_key':key,'scope_key':key,'wait_ms':0})
            a,b = [analyze(key).json()['analysis_id'] for key in ('A','B')]
            one = {'audio_ref':ref,'idempotency_key':'A','purge_temporary':True}
            result = client.post('/v1/analyses:cancel-by-key',headers=auth,json=one).json()
            assert result['purged_temporary_assets']==0 and result['temporary_audio_state']=='retained'
            assert analyze('A').json()=={'analysis_id':a,'state':'cancelled'}
            assert conn.execute('SELECT status FROM analysis_runs WHERE analysis_id=?',(b,)).fetchone()[0]=='queued'
            assert client.post('/v1/analyses:cancel-by-key',headers=auth,json=one).json()['temporary_audio_state']=='retained'
            # A late create using this exact key must not resurrect a job
            # when the shared audio is intentionally left available to B.
            late={'audio_ref':ref,'idempotency_key':'late','scope_key':'late','purge_temporary':True}
            cancelled=client.post('/v1/analyses:cancel-by-key',headers=auth,json=late).json()
            assert cancelled['matched']==0 and cancelled['cancelled_before_create'] and cancelled['temporary_audio_state']=='retained'
            for _ in range(2):
                blocked=analyze('late')
                assert blocked.status_code==410 and blocked.json()['code']=='ANALYSIS_CANCELLED'
                assert client.post('/v1/analyses:cancel-by-key',headers=auth,json=late).json()['cancelled_before_create']
            wrong=client.post('/v1/analyses',headers=auth,json={'audio_ref':ref,'profile':'environment',
                'idempotency_key':'late','scope_key':'different','wait_ms':0})
            assert wrong.status_code==409 and wrong.json()['code']=='IDEMPOTENCY_CONFLICT'
            assert conn.execute("SELECT COUNT(*) FROM analysis_runs WHERE idempotency_key='late'").fetchone()[0]==0
            reopened=open_db(cfg.data_root/'metadata/oido.sqlite3')
            try:
                with pytest.raises(AnalysisError) as stopped:
                    AnalysisService(reopened).create(audio_id=aid,profile='environment',requested_by='siren',idempotency_key='late',scope_key='late')
                assert stopped.value.code=='analysis_cancelled'
            finally:
                reopened.close()
            assert conn.execute('SELECT status FROM analysis_runs WHERE analysis_id=?',(b,)).fetchone()[0]=='queued'
            # A new key in that scope remains legitimate (not a scope-wide ban).
            future=client.post('/v1/analyses',headers=auth,json={'audio_ref':ref,'profile':'environment',
                'idempotency_key':'late-next','scope_key':'late','wait_ms':0})
            assert future.status_code==200 and future.json()['state']=='queued'
            # Explicit whole-asset deletion retains its stronger contract.
            assert client.delete('/v1/audio/'+aid,headers=auth).json()['lifecycle']=='tombstoned'
            assert conn.execute('SELECT status FROM analysis_runs WHERE analysis_id=?',(b,)).fetchone()[0]=='cancelled'
            assert client.post('/v1/audio:ingest',headers=upload(ref),content=b'bytes').status_code==410
            assert client.post('/v1/audio:ingest',headers=upload('siren:env_other'),content=b'bytes').json()['audio_id']==other

            cleanup_ref='siren:env_cleanup'
            cleanup_id=client.post('/v1/audio:ingest',headers=upload(cleanup_ref),content=b'bytes').json()['audio_id']
            delete = ObjectStore.delete
            def fail_original(self,key):
                if key==f'originals/{cleanup_id}': raise OSError('synthetic cleanup unavailable')
                return delete(self,key)
            monkeypatch.setattr(ObjectStore,'delete',fail_original)
            command={'audio_ref':cleanup_ref,'purge_temporary':True}
            first=client.post('/v1/analyses:cancel-by-key',headers=auth,json=command).json()
            assert first['temporary_audio_state']=='pending_cleanup' and first['purged_temporary_assets']==0
            assert client.post('/v1/audio:ingest',headers=upload(cleanup_ref),content=b'bytes').status_code==409
            monkeypatch.setattr(ObjectStore,'delete',delete)
            recovered=client.post('/v1/analyses:cancel-by-key',headers=auth,json=command).json()
            assert recovered['temporary_audio_state']=='purged' and recovered['purged_temporary_assets']==1
            assert client.post('/v1/analyses:cancel-by-key',headers=auth,json=command).json()['temporary_audio_state']=='purged'
    finally:
        conn.close()


def test_cancel_after_object_write_is_decided_at_the_metadata_commit(tmp_path):
    db=tmp_path/'metadata.sqlite3'
    writer=open_db(db); migrate(writer)
    canceller=open_db(db)
    objects=ObjectStore(tmp_path)
    cancel=IngestService(canceller,AssetService(canceller,objects))
    ref='siren:env_at_commit'
    class PausedStore(ObjectStore):
        def put_bytes(self,key,data):
            digest=super().put_bytes(key,data)
            assert cancel.cancel_temporary_ref(ref,principal='siren') is None
            return digest
    try:
        ingest=IngestService(writer,AssetService(writer,PausedStore(tmp_path)))
        with pytest.raises(RefError) as error:
            ingest.ingest(principal='siren',audio_ref=ref,data=b'captured audio')
        assert error.value.http_status==410
        assert writer.execute('SELECT COUNT(*) FROM audio_assets').fetchone()[0]==0
        assert writer.execute('SELECT COUNT(*) FROM orphan_objects').fetchone()[0]==0
        assert not list((tmp_path/'originals').glob('*'))
        # An unrelated standard reference retains the original import contract.
        standard=IngestService(writer,AssetService(writer,objects))
        standard.cancel_temporary_ref('est:formal',principal='est')
        assert standard.ingest(principal='est',audio_ref='est:formal',data=b'formal recording')['audio_id']
    finally:
        writer.close(); canceller.close()
