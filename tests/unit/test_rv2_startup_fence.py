"""RV2-03（复审 20261106 第二轮，U03）：O 启动围栏——上一进程遗留的未封版作业不重跑。

真实见证（复审原法）：正式 ASGI 路由接纳合成 WAV 并排队分析（wait_ms=0 → queued），
接纳进程 SIGSTOP 后 SIGKILL；新进程经**生产执行器入口**（workers.executor.run_forever）
恢复同一数据根——启动围栏先把旧 queued 终结（cancelled + fence 递增），执行器不再
把它重跑到 partial/revision1。旧实现 lease 过期重领直接续跑（复审反例）。
"""
import json
import os
import select
import shutil
import signal
import subprocess
import sys
import tempfile
from pathlib import Path


def test_startup_fence_terminates_pre_crash_queued_job():
    root = Path(tempfile.mkdtemp(prefix='oido-rv2-fence-'))
    repo = Path(__file__).resolve().parents[2]
    env = {k: v for k, v in os.environ.items() if k in {'PATH', 'LANG', 'TMPDIR'}}
    env.update(PYTHONPATH=str(repo / 'src'), OIDO_DATA_ROOT=str(root),
               OIDO_AUTH_TOKEN='synthetic-audit-token', OIDO_FLAG_INGEST='1',
               OIDO_FLAG_OFFLINE_ANALYSIS='1', NUMBA_CACHE_DIR=str(root / 'numba'),
               PYTHONDONTWRITEBYTECODE='1')
    create = r"""
import io, wave, math, struct, os, signal, json
from pathlib import Path
from fastapi.testclient import TestClient
from oido.config import OidoConfig
from oido.storage.db import open_db,migrate
from oido.api.http import create_app
root=Path(os.environ['OIDO_DATA_ROOT']);db=open_db(root/'metadata/oido.sqlite3');migrate(db)
cfg=OidoConfig.from_env();app=create_app(config=cfg,conn=db);client=TestClient(app)
buf=io.BytesIO()
with wave.open(buf,'wb') as w:
 w.setnchannels(1);w.setsampwidth(2);w.setframerate(16000);w.writeframes(b''.join(struct.pack('<h',int(1000*math.sin(i*2*math.pi*220/16000))) for i in range(6400)))
h={'Authorization':'Bearer synthetic-audit-token'}
r=client.post('/v1/audio:ingest',content=buf.getvalue(),headers={**h,'X-Oido-Audio-Ref':'est:synthetic-crash-voice'})
assert r.status_code==200,r.text
r=client.post('/v1/analyses',json={'audio_ref':'est:synthetic-crash-voice','profile':'prosody','idempotency_key':'synthetic-crash-operation','wait_ms':0},headers=h)
assert r.status_code==200,r.text
out=r.json();assert out['state']=='queued',out
(root/'analysis.json').write_text(json.dumps(out));print(json.dumps(out),flush=True)
os.kill(os.getpid(),signal.SIGSTOP)
"""
    # 恢复走生产执行器入口（run_forever 内含启动围栏）——不是直调 process_one 绕过围栏
    consume = r"""
import json, os, threading, time
from pathlib import Path
from oido.storage.db import open_db
from oido.workers.executor import run_forever
root=Path(os.environ['OIDO_DATA_ROOT']);db_path=root/'metadata/oido.sqlite3'
t=threading.Thread(target=run_forever,args=(db_path,),daemon=True,name='rv2-fence-executor')
t.start()
ident=json.loads((root/'analysis.json').read_text())['analysis_id']
deadline=time.time()+8
row=None
while time.time()<deadline:
    row=dict(open_db(db_path).execute('SELECT status,revision,fencing_token FROM analysis_runs WHERE analysis_id=?',(ident,)).fetchone())
    if row['status'] not in ('queued','running'): break
    time.sleep(0.2)
print(json.dumps({'after_fenced_restart':row},ensure_ascii=False));db_path
assert row is not None and row['status']=='cancelled', row
assert row['revision']==0 and row['fencing_token']>=1, row  # 未封版作业不被重跑到 partial/新 revision
"""
    child = None
    try:
        child = subprocess.Popen([sys.executable, '-c', create], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        ready, _, _ = select.select([child.stdout], [], [], 60)
        assert ready, 'creation did not reach queued admission'
        line = child.stdout.readline()
        assert line.strip(), child.stderr.read()
        admitted = json.loads(line)
        child.kill(); child.wait(timeout=10)
        assert child.returncode == -signal.SIGKILL, child.returncode
        result = subprocess.run([sys.executable, '-c', consume], env=env, capture_output=True, text=True, timeout=60)
        assert result.returncode == 0, result.stdout + '\n' + result.stderr
        print(json.dumps({'evidence': 'real ASGI admission -> queued persisted -> admitting process SIGKILL; recovery via production run_forever executor (startup fence)', 'queuedAdmission': admitted, 'firstProcessExit': child.returncode, 'recovery': json.loads(result.stdout.strip().splitlines()[-1])}, ensure_ascii=False))
    finally:
        if child and child.poll() is None:
            child.kill(); child.wait(timeout=10)
        shutil.rmtree(root, ignore_errors=True)


def test_startup_fence_completes_before_http_acceptance():
    """R3-V03：HTTP 就绪前围栏已完成——服务开始接纳后新建任务不再被围栏取消。

    真实 `python -m oido` 启动（围栏现于 uvicorn 前同步执行）；health ready 后立即
    排队新分析（模拟启动窗口内最早到达的请求），断言其正常执行而非 cancelled。
    """
    import json as _json
    import shutil as _shutil
    import tempfile as _tempfile
    import wave as _wave
    import math as _math
    import struct as _struct
    import time as _time
    import urllib.request as _rq
    import urllib.error as _err
    import socket as _socket
    import subprocess as _sp
    import os as _os
    import sys as _sys
    from pathlib import Path as _Path

    root = _Path(_tempfile.mkdtemp(prefix='oido-rv3-order-'))
    repo = _Path(__file__).resolve().parents[2]
    with _socket.socket() as reserve:
        reserve.bind(('127.0.0.1', 0))
        port = reserve.getsockname()[1]
    env = {k: v for k, v in _os.environ.items() if k in {'PATH', 'LANG', 'TMPDIR'}}
    env.update(PYTHONPATH=str(repo / 'src'), OIDO_DATA_ROOT=str(root),
               OIDO_AUTH_TOKEN='synthetic-audit-token', OIDO_BIND_HOST='127.0.0.1',
               OIDO_BIND_PORT=str(port), OIDO_FLAG_INGEST='1',
               OIDO_FLAG_OFFLINE_ANALYSIS='1', NUMBA_CACHE_DIR=str(root / 'numba'),
               PYTHONDONTWRITEBYTECODE='1')
    child = None
    try:
        child = _sp.Popen([_sys.executable, '-m', 'oido'], env=env, cwd=str(repo),
                          stdout=_sp.PIPE, stderr=_sp.STDOUT, text=True)
        base = f'http://127.0.0.1:{port}'
        hdr = {'Authorization': 'Bearer synthetic-audit-token'}
        # 等 health ready
        for _ in range(200):
            if child.poll() is not None:
                raise AssertionError('service exited: ' + child.stdout.read()[:400])
            try:
                with _rq.urlopen(_rq.Request(base + '/health/ready', headers=hdr), timeout=.5) as r:
                    view = _json.load(r)
                    if r.status == 200 and view.get('status') == 'ready':
                        break
            except (_err.HTTPError, OSError, ValueError):
                _time.sleep(.05)
        # ready 后立即接纳新任务（启动窗口内最早请求）
        buf = __import__('io').BytesIO()
        with _wave.open(buf, 'wb') as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(16000)
            w.writeframes(b''.join(_struct.pack('<h', int(1000 * _math.sin(i * 2 * _math.pi * 220 / 16000))) for i in range(6400)))
        rq = _rq.Request(base + '/v1/audio:ingest', data=buf.getvalue(),
                         headers={**hdr, 'X-Oido-Audio-Ref': 'est:rv3-order-voice', 'Content-Type': 'audio/wav'})
        try:
            with _rq.urlopen(rq, timeout=20) as r:
                assert r.status == 200
        except _err.HTTPError as exc:
            body = exc.read().decode()[:300]
            raise AssertionError(f'ingest failed {exc.code}: {body}')
        rq2 = _rq.Request(base + '/v1/analyses',
                          data=_json.dumps({'audio_ref': 'est:rv3-order-voice', 'profile': 'prosody',
                                            'idempotency_key': 'rv3-order-op', 'wait_ms': 0}).encode(),
                          headers={**hdr, 'Content-Type': 'application/json'})
        try:
            with _rq.urlopen(rq2, timeout=20) as r:
                out = _json.load(r)
        except _err.HTTPError as exc:
            raise AssertionError(f'analyze failed {exc.code}: {exc.read().decode()[:300]}')
        assert out['state'] == 'queued', out
        # 等待执行器处理：不得被启动围栏取消
        deadline = _time.time() + 30
        status = None
        while _time.time() < deadline:
            try:
                with _rq.urlopen(_rq.Request(base + f"/v1/analyses/{out['analysis_id']}", headers=hdr), timeout=10) as r:
                    view = _json.load(r)
                status = view.get('state', view.get('status'))
                if status not in ('queued', 'running'):
                    break
            except _err.HTTPError as exc:
                # O 合同：overview 仅对终态返回 200——409=仍在处理，不是失败
                status = 'processing'
            _time.sleep(.3)
        assert status not in ('cancelled', None), f'R3-V03: ready 后接纳的任务被启动围栏取消: {status}'
        print(_json.dumps({'evidence': 'real python -m oido; fence runs before uvicorn; earliest accepted job executes', 'acceptedState': out['state'], 'finalStatus': status}))
    finally:
        if child and child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=10)
            except _sp.TimeoutExpired:
                child.kill(); child.wait()
        _shutil.rmtree(root, ignore_errors=True)
