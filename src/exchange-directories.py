"""Linux の renameat2 で2つのディレクトリを不可分に交換する."""

import ctypes
import os
import sys


def exchange_directories(first, second):
    """交換に失敗した場合は双方を元の場所に残し, OS のエラーを返す."""
    renameat2 = ctypes.CDLL(None, use_errno=True).renameat2
    renameat2.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p,
                          ctypes.c_uint]
    at_fdcwd = -100
    rename_exchange = 2
    if renameat2(at_fdcwd, os.fsencode(first), at_fdcwd, os.fsencode(second), rename_exchange):
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), first, None, second)


if __name__ == "__main__":
    exchange_directories(*sys.argv[1:])
