"""Roda o PyInstaller contornando um bug do Python 3.10.0 no módulo dis (corrigido no 3.10.1)."""
import dis
import sys

_orig = dis._get_const_info


def _safe(const_index, const_list):
    try:
        return _orig(const_index, const_list)
    except IndexError:
        return const_index, repr(const_index)


dis._get_const_info = _safe
from PyInstaller.__main__ import run  # noqa: E402

run(sys.argv[1:])
