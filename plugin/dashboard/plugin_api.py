"""Foreman's backend route for the Desktop panel: ``GET /api/plugins/foreman/pipeline``.

Hermes mounts this router (declared in ``dashboard/manifest.json``) only when Foreman is in ``plugins.enabled``. The
route is read-only: it returns Foreman's own pipeline snapshot, from its data directory, and nothing else (it only notes
that a window asked, so a command knows whether the panel is on). It cannot tell which chat asks, so it never returns a
command, its output or its card: the panel asks for those chat by chat (``plugin.foreman.read``, ``commands``). Hermes
loads this file on its own, by path, so the reader (``foreman/panel_api.py``, standard library only) is loaded by path too.
"""
from __future__ import annotations

import importlib.util
import logging
import threading
from pathlib import Path

from fastapi import APIRouter

logger = logging.getLogger(__name__)

_READER = Path(__file__).resolve().parent.parent / "foreman" / "panel_api.py"
_lock = threading.Lock()
_loaded: tuple = (None, None)  # (what the file was when it was read, the module)


def reader():
    """``panel_api``, read again when its file changed. Hermes remounts this route after an update only when something
    in ``dashboard/`` changed, and the reader lives outside it: without this, an updated Foreman kept answering the
    panel with the reader of the version before, which drops what it does not know."""
    global _loaded
    with _lock:
        was, module = _loaded
        try:
            st = _READER.stat()
            now = (st.st_mtime_ns, st.st_size, st.st_ino)
            if module is None or now != was:
                spec = importlib.util.spec_from_file_location("foreman_panel_api", _READER)
                fresh = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(fresh)
                _loaded = (now, fresh)
        except Exception:  # an update half written: the version before answers until the next request
            if module is None:
                raise
            logger.warning("foreman: cannot read the panel's reader again", exc_info=True)
        return _loaded[1]


reader()  # a reader that cannot be read is Hermes's to report, at the mount
router = APIRouter()


@router.get("/pipeline")
def pipeline() -> dict:
    panel_api = reader()
    panel_api.mark_seen()
    return panel_api.read_snapshot()
