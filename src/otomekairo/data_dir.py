from __future__ import annotations

import errno
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def lock_data_dir(root_dir: Path) -> Iterator[None]:
    """同じデータを使うサーバーと単体移行 CLI を排他する。強制終了時も OS が解放する。"""
    root_dir.mkdir(parents=True, exist_ok=True)
    # 他のプロセスが別 inode をロックしないよう、解放後もファイルは残す。
    with (root_dir / "server.lock").open("a+b") as lock:
        try:
            if os.name == "nt":
                import msvcrt

                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EAGAIN):
                raise
            raise SystemExit(f"OtomeKairo data directory already in use: {root_dir}") from exc
        yield
