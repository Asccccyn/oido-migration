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
