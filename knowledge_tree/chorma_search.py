"""Compatibility shim for the historical ``chorma_search`` misspelling.

The maintained implementation lives in :mod:`chroma_search`. Keeping this
alias lets older scripts continue to import the module without maintaining a
second, stale copy of the search implementation.
"""

try:
    from .chroma_search import *  # type: ignore  # noqa: F401,F403
except ImportError:  # 兼容：直接运行目录内脚本
    from chroma_search import *  # noqa: F401,F403
