"""RV03（复审 20261106，RVO-04）：写前意图识别并回收自己产生的原子写临时文件。

真实生产者见证（复审原法）：IngestService.ingest → AssetService.register_upload →
ObjectStore.put_stream，在真实临时文件 fsync 之后、os.replace 之前 SIGKILL 自己
的子进程。最终键不存在、受键约束的临时字节残留、写前意图 1 行。推进时间边界
301 秒后走真实"下一次上传"消费者（register_upload 的自动 cleanup_orphans，
生产 300 秒宽限）——意图的最终对象**与**其键约束临时对象（<key>.tmp-*）都被
回收才 resolved；新合法资产保持 active。
旧实现：临时名随机（.tmp-*）不受登记键约束，任何消费者都认不出，真实入库
中断后永久残留（复审 probe：temporaryFilesStillPresent=1）。
"""
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
from pathlib import Path


def test_real_crash_temp_file_is_reclaimed_by_intent_consumer():
    root = Path(tempfile.mkdtemp(prefix='oido-rv03-crash-'))
    source = Path(__file__).resolve().parents[2] / 'src'
    env = {k: v for k, v in os.environ.items() if k in {'PATH', 'HOME', 'TMPDIR', 'LANG', 'SHELL'}}
    env.update(PYTHONPATH=str(source), OIDO_DATA_ROOT=str(root), PYTHONDONTWRITEBYTECODE='1')
    producer = r"""
import os,signal
from pathlib import Path
from oido.storage.db import open_db,migrate
from oido.storage.objects import ObjectStore
from oido.service.assets import AssetService
from oido.service.ingest import IngestService
root=Path(os.environ['OIDO_DATA_ROOT']);db=open_db(root/'metadata/oido.sqlite3');migrate(db)
original_fsync=os.fsync
def crash_after_fsync(fd):
 original_fsync(fd)
 os.kill(os.getpid(),signal.SIGKILL)
os.fsync=crash_after_fsync
IngestService(db,AssetService(db,ObjectStore(root))).ingest(principal='est',audio_ref='est:actual-crash-producer',data=b'synthetic-media'*4096)
"""
    consumer = r"""
import os,json
from pathlib import Path
from datetime import datetime as RealDateTime,timedelta
import oido.service.assets as assets_module
from oido.storage.db import open_db
from oido.storage.objects import ObjectStore
from oido.service.assets import AssetService
from oido.service.ingest import IngestService
root=Path(os.environ['OIDO_DATA_ROOT']);db=open_db(root/'metadata/oido.sqlite3')
rows=db.execute('SELECT object_key,created_at,resolved_at FROM orphan_objects').fetchall();assert len(rows)==1
key=rows[0]['object_key']
temps=list((root/'originals').glob(Path(key).name+'.tmp-*'))
assert len(temps)==1,'crash left the key-constrained temp file'
assert not (root/key).exists(),'final key never materialized (killed before rename)'
class AfterGrace(RealDateTime):
 @classmethod
 def now(cls,tz=None):return RealDateTime.now(tz)+timedelta(seconds=301)
assets_module.datetime=AfterGrace
# 真实生产消费者：下一次成功上传触发的自动 cleanup_orphans（生产 300 秒宽限）
new=IngestService(db,AssetService(db,ObjectStore(root))).ingest(principal='est',audio_ref='est:next-genuine-upload',data=b'new-valid-synthetic-upload')
resolved=db.execute('SELECT resolved_at FROM orphan_objects WHERE object_key=?',(key,)).fetchone()['resolved_at']
left=list((root/'originals').glob(Path(key).name+'.tmp-*'))
active=db.execute("SELECT COUNT(*) n FROM audio_assets WHERE lifecycle='active'").fetchone()['n']
print(json.dumps({'orphanMarkedResolved':resolved is not None,'tempFilesAfterConsumer':len(left),'activeLegitimateAssets':active},ensure_ascii=False))
assert resolved is not None,'intent consumed'
assert left==[],'RV03: key-constrained temp bytes reclaimed together with the final key'
assert active==1,'new legitimate upload active (old intent asset never committed)'
db.close()
"""
    try:
        killed = subprocess.run([sys.executable, '-c', producer], env=env,
                                capture_output=True, text=True, timeout=30)
        assert killed.returncode == -signal.SIGKILL, (killed.returncode, killed.stderr)
        r = subprocess.run([sys.executable, '-c', consumer], env=env,
                           capture_output=True, text=True, timeout=30)
        assert r.returncode == 0, r.stderr
        report = json.loads(r.stdout.strip().splitlines()[-1])
        print(json.dumps({'firstProcessExit': killed.returncode, 'afterConsumer': report}))
    finally:
        shutil.rmtree(root, ignore_errors=True)
