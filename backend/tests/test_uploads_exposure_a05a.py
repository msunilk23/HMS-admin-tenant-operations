"""A-05a — `/uploads` serves only public subdirectories; patient documents are never reachable."""
import os

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.uploads import PUBLIC_UPLOAD_SUBDIRS, PublicUploads

DOC = b"%PDF-1.4 patient document"
LOGO = b"\x89PNG logo"


@pytest.fixture()
def uploads(tmp_path):
    (tmp_path / "documents" / "prescription").mkdir(parents=True)
    (tmp_path / "documents" / "prescription" / "rx.pdf").write_bytes(DOC)
    (tmp_path / "tenant-logos").mkdir()
    (tmp_path / "tenant-logos" / "logo.png").write_bytes(LOGO)
    (tmp_path / "secret.txt").write_bytes(b"root file")
    (tmp_path / "test-docs-1").mkdir()
    (tmp_path / "test-docs-1" / "x.pdf").write_bytes(DOC)
    os.symlink(tmp_path / "documents" / "prescription" / "rx.pdf", tmp_path / "tenant-logos" / "link.pdf")
    os.symlink(tmp_path / "documents", tmp_path / "tenant-logos" / "docs")
    app = FastAPI()
    app.mount("/uploads", PublicUploads(directory=str(tmp_path)), name="uploads")
    return TestClient(app)


def test_tenant_logos_are_still_served(uploads):
    response = uploads.get("/uploads/tenant-logos/logo.png")
    assert response.status_code == 200 and response.content == LOGO


@pytest.mark.parametrize("path", [
    "/uploads/documents/prescription/rx.pdf",
    "/uploads//documents/prescription/rx.pdf",
    "/uploads/./documents/prescription/rx.pdf",
    "/uploads/tenant-logos/%2e%2e/documents/prescription/rx.pdf",
    "/uploads/tenant-logos/..%2fdocuments/prescription/rx.pdf",
    "/uploads/%64ocuments/prescription/rx.pdf",
    "/uploads/tenant-logos/link.pdf",              # symlink to a document
    "/uploads/tenant-logos/docs/prescription/rx.pdf",  # symlinked directory
    "/uploads/test-docs-1/x.pdf",
    "/uploads/secret.txt",
    "/uploads/documents/",
    "/uploads/tenant-logos",
])
def test_everything_outside_the_allow_list_is_404(uploads, path):
    response = uploads.get(path)
    assert response.status_code == 404
    assert DOC not in response.content


def test_app_mounts_uploads_with_the_allow_list():
    from app.main import app
    from app.services.logo_service import _LOGO_SUBDIR

    mount = next(route for route in app.routes if getattr(route, "path", None) == "/uploads")
    assert isinstance(mount.app, PublicUploads)
    assert PUBLIC_UPLOAD_SUBDIRS == ("tenant-logos",)
    assert _LOGO_SUBDIR in PUBLIC_UPLOAD_SUBDIRS
