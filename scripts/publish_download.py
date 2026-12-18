"""在下载目录内原子发布已校验文件，保留任何已有目标。"""

import ctypes
import errno
import os
from pathlib import Path
import sys


_AT_FDCWD = -100
_RENAME_NOREPLACE = 1
_RENAME_UNSUPPORTED = {errno.EINVAL, errno.EOPNOTSUPP, errno.ENOTSUP, errno.ENOSYS}


def publish_download(temporary: Path, destination: Path) -> None:
    """硬链接成功后，调用方仍需核对并清理临时文件。"""
    if temporary.parent != destination.parent:
        raise OSError(errno.EXDEV, "临时文件与目标文件必须在同一目录")
    # CIFS 上 link 可能返回成功，但通过新文件名读取时得到 EINVAL。
    # 先尝试原子改名，绝不能用普通 rename 覆盖并发创建的文件。
    if sys.platform == "linux":
        try:
            _rename_noreplace(temporary, destination)
            return
        except OSError as exc:
            if exc.errno not in _RENAME_UNSUPPORTED:
                raise
    os.link(temporary, destination, follow_symlinks=False)
    with destination.open("rb") as published:
        if not os.path.samestat(temporary.lstat(), os.fstat(published.fileno())):
            raise OSError(errno.EIO, "共享目录硬链接未指向校验过的文件")
        published.read(1)


def _rename_noreplace(temporary, destination):
    try:
        renameat2 = ctypes.CDLL(None, use_errno=True).renameat2
    except AttributeError as exc:
        raise OSError(errno.ENOSYS, "系统不支持 renameat2") from exc
    renameat2.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    renameat2.restype = ctypes.c_int
    if renameat2(_AT_FDCWD, os.fsencode(temporary), _AT_FDCWD, os.fsencode(destination), _RENAME_NOREPLACE):
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))
