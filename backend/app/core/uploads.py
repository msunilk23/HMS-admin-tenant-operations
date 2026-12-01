"""Shared resolution for the writable uploads directory.

Mounted at /uploads by app.main through ``PublicUploads``, which serves only the
public subdirectories in ``PUBLIC_UPLOAD_SUBDIRS`` (tenant logos). Everything
else in the directory — in particular ``documents/`` (prescription and invoice
PDFs, A-05a) — is never served there; documents are reachable only through
staff endpoints or signed patient links.
"""
import os
from pathlib import Path

from fastapi.staticfiles import StaticFiles

import app as _app_package

_REPO_ROOT = Path(_app_package.__file__).resolve().parent.parent.parent


def get_uploads_dir() -> Path:
    uploads_dir = Path(os.getenv("UPLOADS_DIR", "/app/uploads"))
    if not uploads_dir.parent.exists() or not os.access(uploads_dir.parent, os.W_OK):
        uploads_dir = _REPO_ROOT / "uploads"
    uploads_dir.mkdir(parents=True, exist_ok=True)
    return uploads_dir


# Subdirectories of the uploads directory that may be served without login.
PUBLIC_UPLOAD_SUBDIRS: tuple[str, ...] = ("tenant-logos",)


class PublicUploads(StaticFiles):
    """StaticFiles restricted to an allow-list of subdirectories.

    The check runs on the fully resolved path (after ``..``, encoded segments
    and symlinks), so nothing outside the allowed subdirectories can be reached.
    """

    def __init__(self, *, directory: str, public_subdirs: tuple[str, ...] = PUBLIC_UPLOAD_SUBDIRS, **kwargs):
        super().__init__(directory=directory, **kwargs)
        self._allowed = [os.path.realpath(os.path.join(directory, sub)) for sub in public_subdirs]

    def lookup_path(self, path: str):
        full_path, stat_result = super().lookup_path(path)
        if not full_path:
            return full_path, stat_result
        real = os.path.realpath(full_path)
        if any(real != allowed and os.path.commonpath([real, allowed]) == allowed for allowed in self._allowed):
            return full_path, stat_result
        return "", None
