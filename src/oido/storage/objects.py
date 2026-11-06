"""对象原子写（EXEC §3.1）：临时文件 → 流式 SHA-256 → fsync → 同盘原子 rename。

崩溃留下的孤立对象先核对引用再处理，绝不扫目录直删。
RV03（复审 20261106）：临时文件名受最终键约束（<basename>.tmp-<hex>）——
写前意图（orphan_objects 登记最终键）可按键前缀枚举自己实际产生的临时对象，
fsync 后 rename 前中断的残留不再无法归属（此前随机 .tmp-* 任何消费者都认不出）。
"""

from __future__ import annotations

import hashlib
import os
import secrets
from pathlib import Path


class ObjectStore:
    def __init__(self, root: Path):
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, key: str) -> Path:
        # key 由服务端生成（audio_id/artifact_id 派生）；仍拒绝穿越
        if ".." in key or key.startswith("/"):
            raise ValueError(f"illegal object key: {key!r}")
        return self.root / key

    def put_bytes(self, key: str, data: bytes) -> str:
        return self.put_stream(key, io_bytes=data)

    @staticmethod
    def temp_prefix_of(key: str) -> str:
        """RV03：该键原子写临时文件的名字前缀（与最终键同目录、受键约束）。"""
        return Path(key).name + ".tmp-"

    def put_stream(self, key: str, *, io_bytes: bytes | None = None, chunk_source=None) -> str:
        """写入并返回 sha256。io_bytes 或 chunk_source(iterable[bytes]) 二选一。"""
        target = self._path(key)
        target.parent.mkdir(parents=True, exist_ok=True)
        hasher = hashlib.sha256()
        # RV03：临时名=<最终键名>.tmp-<rand>（键约束）；随机后缀保并发写互不干扰
        tmp_name = str(target.parent / f"{self.temp_prefix_of(key)}{secrets.token_hex(6)}")
        fd = os.open(tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as tmp:
                if io_bytes is not None:
                    hasher.update(io_bytes)
                    tmp.write(io_bytes)
                else:
                    for chunk in chunk_source:
                        hasher.update(chunk)
                        tmp.write(chunk)
                tmp.flush()
                os.fsync(tmp.fileno())
            os.replace(tmp_name, target)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except FileNotFoundError:
                pass
            raise
        return hasher.hexdigest()

    def read_bytes(self, key: str) -> bytes:
        return self._path(key).read_bytes()

    def exists(self, key: str) -> bool:
        return self._path(key).exists()

    def delete(self, key: str) -> None:
        p = self._path(key)
        try:
            p.unlink()
        except FileNotFoundError:
            pass

    def delete_temp_children(self, key: str) -> int:
        """RV03：删除该键约束下的原子写临时残留（<key 名>.tmp-*，同目录）。

        只枚举受键约束的前缀，不扫无关文件、不递归；单文件 NotFound 跳过，
        其他 OSError 上抛由调用方按既有重试语义处理。
        """
        target = self._path(key)
        prefix = self.temp_prefix_of(key)
        removed = 0
        try:
            entries = list(target.parent.iterdir())
        except FileNotFoundError:
            return removed
        for entry in entries:
            if entry.is_file() and entry.name.startswith(prefix):
                try:
                    entry.unlink()
                    removed += 1
                except FileNotFoundError:
                    pass
        return removed
