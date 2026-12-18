"""在下载目录内原子发布已校验文件，保留任何已有目标。"""

import ctypes
import errno
import os
from pathlib import Path
import sys


_AT_FDCWD = -100
_RENAME_NOREPLACE = 1
_LINK_UNSUPPORTED = {errno.EINVAL, errno.EOPNOTSUPP, errno.ENOTSUP, errno.ENOSYS}


def publish_download(temporary: Path, destination: Path) -> None:
    """硬链接成功后，调用方仍需核对并清理临时文件。"""
    if temporary.parent != destination.parent:
        raise OSError(errno.EXDEV, "临时文件与目标文件必须在同一目录")
    try:
        os.link(temporary, destination, follow_symlinks=False)
        return
    except OSError as exc:
        if sys.platform != "linux" or exc.errno not in _LINK_UNSUPPORTED:
            raise

    # 部分 CIFS 共享拒绝硬链接并返回 EINVAL。普通 rename 会覆盖并发创建的文件。
    try:
        renameat2 = ctypes.CDLL(None, use_errno=True).renameat2
    except AttributeError as exc:
        raise OSError(errno.ENOSYS, "系统不支持 renameat2") from exc
    renameat2.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    renameat2.restype = ctypes.c_int
    if renameat2(_AT_FDCWD, os.fsencode(temporary), _AT_FDCWD, os.fsencode(destination), _RENAME_NOREPLACE):
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))
