from __future__ import annotations

import asyncio
import concurrent.futures
import io
import json
import threading
import time
import zipfile

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import (
    backup_services,
    config,
    db,
    kb_routes,
    maintenance,
    monitoria_services,
    security,
    services,
)
from test_monitoria import isolated_monitoria  # noqa: F401


@pytest.fixture()
def kb_upload_context(isolated_monitoria, monkeypatch):
    ctx = isolated_monitoria
    kb_root = ctx["data_dir"] / "kb_store"
    upload_jobs_dir = ctx["data_dir"] / "_upload_jobs"

    monkeypatch.setattr(config, "ACCESS_CONTROL_ENABLED", True)
    monkeypatch.setattr(security, "ACCESS_CONTROL_ENABLED", True)
    monkeypatch.setattr(kb_routes, "ACCESS_CONTROL_ENABLED", True)
    monkeypatch.setattr(services, "KB_ROOT", kb_root)
    monkeypatch.setattr(services, "DOCLING_ENABLED", True)
    monkeypatch.setattr(kb_routes, "_UPLOAD_JOBS_DIR", upload_jobs_dir)

    kb_routes._UPLOAD_JOBS.clear()
    kb_routes._ACTIVE_UPLOAD_JOBS.clear()
    services.clear_storage_caches()

    cid = ctx["company_id"]
    db.create_taxonomy(cid, "area", "suporte")
    db.create_taxonomy(cid, "area", "financeiro")
    db.create_taxonomy(cid, "categoria", "guias", "suporte")
    db.create_taxonomy(cid, "categoria", "cobranca", "financeiro")

    editor_id = ctx["operator_id"]
    db.set_user_roles_in_company(editor_id, cid, ["editor"])
    db.set_user_modules(editor_id, cid, ["conteudo"])
    db.set_user_area_scope(editor_id, cid, "selected", ["suporte"])

    app = FastAPI()
    app.add_middleware(maintenance.StorageMaintenanceMiddleware)
    app.include_router(kb_routes.router, prefix="/api/v1")

    with TestClient(app) as client:
        ctx["client"] = client
        ctx["kb_root"] = kb_root
        ctx["upload_jobs_dir"] = upload_jobs_dir
        ctx["editor_id"] = editor_id
        yield ctx

    kb_routes._UPLOAD_JOBS.clear()
    kb_routes._ACTIVE_UPLOAD_JOBS.clear()
    services.clear_storage_caches()


def _auth_headers(ctx: dict, user_key: str = "admin_id") -> dict[str, str]:
    user = db.get_user_by_id(ctx[user_key])
    roles = db.get_user_roles_in_company(user["id"], ctx["company_id"])
    effective = db.resolve_effective_role(roles) or "editor"
    token = security.create_access_token(
        user["id"],
        ctx["company_id"],
        effective,
        user["email"],
        roles=roles,
    )
    return {"Authorization": f"Bearer {token}"}


def _wait_for_upload_job(
    client: TestClient,
    company_id: int,
    job_id: str,
    headers: dict[str, str],
    *,
    timeout: float = 5.0,
) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        res = client.get(f"/api/v1/empresas/{company_id}/documentos/upload/{job_id}", headers=headers)
        assert res.status_code == 200, res.text
        payload = res.json()
        if payload.get("status") in {"done", "failed"}:
            return payload
        time.sleep(0.02)
    pytest.fail(f"KB upload job {job_id} did not finish within {timeout}s")


def test_upload_preserves_403_on_area_restriction_and_publish_role(kb_upload_context):
    ctx = kb_upload_context
    client: TestClient = ctx["client"]
    cid = ctx["company_id"]
    editor_headers = _auth_headers(ctx, "editor_id")

    res_area = client.post(
        f"/api/v1/empresas/{cid}/documentos/upload",
        headers=editor_headers,
        data={"area": "financeiro", "categoria": "cobranca"},
        files={"file": ("nota.md", b"# Conteudo", "text/markdown")},
    )
    assert res_area.status_code == 403

    res_publish = client.post(
        f"/api/v1/empresas/{cid}/documentos/upload",
        headers=editor_headers,
        data={"area": "suporte", "categoria": "guias", "publicar": "true"},
        files={"file": ("nota.md", b"# Conteudo", "text/markdown")},
    )
    assert res_publish.status_code == 403

    tmp_dir = ctx["kb_root"] / "_tmp_uploads"
    assert not tmp_dir.exists() or list(tmp_dir.iterdir()) == []
    assert not ctx["upload_jobs_dir"].exists() or list(ctx["upload_jobs_dir"].iterdir()) == []


def test_upload_stream_enforces_max_bytes_with_413_and_cleans_up(kb_upload_context, monkeypatch):
    ctx = kb_upload_context
    client: TestClient = ctx["client"]
    cid = ctx["company_id"]
    admin_headers = _auth_headers(ctx, "admin_id")

    monkeypatch.setattr(services, "_DOCLING_MAX_FILE_SIZE_BYTES", 2048)

    for filename, payload, mime in [
        ("grande.pdf", b"%PDF-1.4\n" + b"x" * 8192, "application/pdf"),
        ("grande.md", b"# Titulo\n" + b"a" * 8192, "text/markdown"),
    ]:
        res = client.post(
            f"/api/v1/empresas/{cid}/documentos/upload",
            headers=admin_headers,
            data={"area": "suporte", "categoria": "guias"},
            files={"file": (filename, payload, mime)},
        )
        assert res.status_code == 413, res.text

    tmp_dir = ctx["kb_root"] / "_tmp_uploads"
    assert list(tmp_dir.iterdir()) == []
    assert not ctx["upload_jobs_dir"].exists() or list(ctx["upload_jobs_dir"].iterdir()) == []


def test_upload_validates_filename_traversal_extensions_magic_bytes_and_zip_bomb(kb_upload_context, monkeypatch):
    ctx = kb_upload_context
    client: TestClient = ctx["client"]
    cid = ctx["company_id"]
    admin_headers = _auth_headers(ctx, "admin_id")

    # Unsupported extension -> 415
    res_ext = client.post(
        f"/api/v1/empresas/{cid}/documentos/upload",
        headers=admin_headers,
        data={"area": "suporte", "categoria": "guias"},
        files={"file": ("script.exe", b"MZ...", "application/octet-stream")},
    )
    assert res_ext.status_code == 415

    # Empty file -> 422
    res_empty = client.post(
        f"/api/v1/empresas/{cid}/documentos/upload",
        headers=admin_headers,
        data={"area": "suporte", "categoria": "guias"},
        files={"file": ("vazio.pdf", b"", "application/pdf")},
    )
    assert res_empty.status_code == 422

    # Corrupt PDF (invalid magic bytes) -> 422
    res_bad_pdf = client.post(
        f"/api/v1/empresas/{cid}/documentos/upload",
        headers=admin_headers,
        data={"area": "suporte", "categoria": "guias"},
        files={"file": ("falso.pdf", b"NOT_A_PDF_HEADER", "application/pdf")},
    )
    assert res_bad_pdf.status_code == 422

    # Fake DOCX (valid ZIP missing word/document.xml) -> 422
    fake_docx = io.BytesIO()
    with zipfile.ZipFile(fake_docx, "w") as zf:
        zf.writestr("hello.txt", "not a docx")
    res_bad_docx = client.post(
        f"/api/v1/empresas/{cid}/documentos/upload",
        headers=admin_headers,
        data={"area": "suporte", "categoria": "guias"},
        files={"file": ("falso.docx", fake_docx.getvalue(), "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
    )
    assert res_bad_docx.status_code == 422

    # Zip-bomb DOCX (uncompressed size exceeds safe cap) -> 422
    monkeypatch.setattr(services, "_DOCLING_MAX_DOCX_UNCOMPRESSED_BYTES", 4096)
    bomb_docx = io.BytesIO()
    with zipfile.ZipFile(bomb_docx, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("word/document.xml", b"0" * 16384)
    res_bomb = client.post(
        f"/api/v1/empresas/{cid}/documentos/upload",
        headers=admin_headers,
        data={"area": "suporte", "categoria": "guias"},
        files={"file": ("bomba.docx", bomb_docx.getvalue(), "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
    )
    assert res_bomb.status_code == 422

    # Binary bytes inside .md -> 422
    res_bin_md = client.post(
        f"/api/v1/empresas/{cid}/documentos/upload",
        headers=admin_headers,
        data={"area": "suporte", "categoria": "guias"},
        files={"file": ("binario.md", b"# Title\x00binary", "text/markdown")},
    )
    assert res_bin_md.status_code == 422

    # Path traversal filename -> sanitized leaf, 200 and clean tmp dir
    res_ok = client.post(
        f"/api/v1/empresas/{cid}/documentos/upload",
        headers=admin_headers,
        data={"area": "suporte", "categoria": "guias", "publicar": "true"},
        files={"file": ("../../secret\\guia-seguro.md", b"# Guia Seguro\nTexto valido.", "text/markdown")},
    )
    assert res_ok.status_code == 200, res_ok.text
    job = _wait_for_upload_job(client, cid, res_ok.json()["job_id"], admin_headers)
    assert job["status"] == "done"
    assert job["file_name"] == "guia-seguro.md"
    assert job["documento"]["slug"] == "guia-seguro"
    assert list((ctx["kb_root"] / "_tmp_uploads").iterdir()) == []


def test_docling_semaphore_bounds_parallel_pdf_conversions(kb_upload_context, monkeypatch):
    ctx = kb_upload_context
    client: TestClient = ctx["client"]
    cid = ctx["company_id"]
    admin_headers = _auth_headers(ctx, "admin_id")

    monkeypatch.setattr(services, "_DOCLING_MAX_CONCURRENT_JOBS", 2)
    monkeypatch.setattr(services, "ensure_docling_models_ready", lambda *a, **kw: None)

    active = 0
    peak = 0
    counter_lock = threading.Lock()

    async def fake_docling_worker(file_path: str, filename: str, allow_retry: bool = True) -> str:
        nonlocal active, peak
        with counter_lock:
            active += 1
            peak = max(peak, active)
        try:
            await asyncio.sleep(0.06)
            return f"# Convertido: {filename}"
        finally:
            with counter_lock:
                active -= 1

    monkeypatch.setattr(services, "_run_docling_worker_once", fake_docling_worker)

    def submit_one(idx: int) -> str:
        res = client.post(
            f"/api/v1/empresas/{cid}/documentos/upload",
            headers=admin_headers,
            data={"area": "suporte", "categoria": "guias", "slug": f"pdf-{idx}", "title": f"PDF {idx}"},
            files={"file": (f"manual-{idx}.pdf", b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n", "application/pdf")},
        )
        assert res.status_code == 200, res.text
        return res.json()["job_id"]

    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
        job_ids = list(pool.map(submit_one, range(5)))

    for job_id in job_ids:
        job = _wait_for_upload_job(client, cid, job_id, admin_headers, timeout=8.0)
        assert job["status"] == "done", job

    assert peak == 2
    listed = client.get(f"/api/v1/empresas/{cid}/documentos", headers=admin_headers).json()
    assert listed["total"] == 5
    assert list((ctx["kb_root"] / "_tmp_uploads").iterdir()) == []


def test_persisted_lease_protects_live_job_across_workers_and_hides_internal_fields(kb_upload_context, monkeypatch):
    ctx = kb_upload_context
    client: TestClient = ctx["client"]
    cid = ctx["company_id"]
    admin_headers = _auth_headers(ctx, "admin_id")

    monkeypatch.setattr(kb_routes, "_UPLOAD_JOB_HEARTBEAT_SECONDS", 0.03)
    monkeypatch.setattr(kb_routes, "_UPLOAD_JOB_LEASE_SECONDS", 1.0)
    monkeypatch.setattr(services, "ensure_docling_models_ready", lambda *a, **kw: None)

    entered = threading.Event()
    release_gate: dict[str, tuple[asyncio.AbstractEventLoop, asyncio.Event]] = {}

    async def slow_docling(file_path: str, filename: str, allow_retry: bool = True) -> str:
        loop = asyncio.get_running_loop()
        event = asyncio.Event()
        release_gate["sync"] = (loop, event)
        entered.set()
        await event.wait()
        return "# Documento Lento"

    monkeypatch.setattr(services, "_run_docling_worker_once", slow_docling)

    res = client.post(
        f"/api/v1/empresas/{cid}/documentos/upload",
        headers=admin_headers,
        data={"area": "suporte", "categoria": "guias", "slug": "lento"},
        files={"file": ("lento.pdf", b"%PDF-1.4\nbody", "application/pdf")},
    )
    assert res.status_code == 200, res.text
    job_id = res.json()["job_id"]
    assert entered.wait(timeout=3.0)

    job_file = ctx["upload_jobs_dir"] / f"{job_id}.json"
    disk_data = json.loads(job_file.read_text(encoding="utf-8"))
    assert disk_data["status"] == "processing"
    assert disk_data["stage"] == "converting"
    assert disk_data["lease_until"] > time.time()

    # Simulate a second worker process inspecting the shared disk state without this process's memory.
    saved_active = set(kb_routes._ACTIVE_UPLOAD_JOBS)
    saved_cache = dict(kb_routes._UPLOAD_JOBS)
    try:
        kb_routes._ACTIVE_UPLOAD_JOBS.clear()
        kb_routes._UPLOAD_JOBS.clear()
        assert kb_routes.cleanup_zombie_upload_jobs() == 0
        assert json.loads(job_file.read_text(encoding="utf-8"))["status"] == "processing"
    finally:
        kb_routes._ACTIVE_UPLOAD_JOBS.update(saved_active)
        kb_routes._UPLOAD_JOBS.update(saved_cache)

    loop, event = release_gate["sync"]
    loop.call_soon_threadsafe(event.set)

    finished = _wait_for_upload_job(client, cid, job_id, admin_headers)
    assert finished["status"] == "done"
    assert "lease_owner" not in finished
    assert "lease_until" not in finished

    processing_list = client.get(f"/api/v1/empresas/{cid}/documentos/processando", headers=admin_headers).json()
    assert len(processing_list["documentos"]) == 1
    assert "lease_owner" not in processing_list["documentos"][0]
    assert "lease_until" not in processing_list["documentos"][0]


def test_expired_lease_marks_failed_and_aborts_stale_worker_before_writing_document(kb_upload_context, monkeypatch):
    ctx = kb_upload_context
    client: TestClient = ctx["client"]
    cid = ctx["company_id"]
    admin_headers = _auth_headers(ctx, "admin_id")

    monkeypatch.setattr(kb_routes, "_UPLOAD_JOB_HEARTBEAT_SECONDS", 60.0)
    monkeypatch.setattr(kb_routes, "_UPLOAD_JOB_LEASE_SECONDS", 1.0)
    monkeypatch.setattr(services, "ensure_docling_models_ready", lambda *a, **kw: None)

    entered = threading.Event()
    release_gate: dict[str, tuple[asyncio.AbstractEventLoop, asyncio.Event]] = {}

    async def slow_docling(file_path: str, filename: str, allow_retry: bool = True) -> str:
        loop = asyncio.get_running_loop()
        event = asyncio.Event()
        release_gate["sync"] = (loop, event)
        entered.set()
        await event.wait()
        return "# Nao Deve Ser Gravado"

    monkeypatch.setattr(services, "_run_docling_worker_once", slow_docling)

    res = client.post(
        f"/api/v1/empresas/{cid}/documentos/upload",
        headers=admin_headers,
        data={"area": "suporte", "categoria": "guias", "slug": "expirado"},
        files={"file": ("expirado.pdf", b"%PDF-1.4\nbody", "application/pdf")},
    )
    assert res.status_code == 200
    job_id = res.json()["job_id"]
    assert entered.wait(timeout=3.0)

    # Simulate expired lease discovered by another worker's cleanup sweep.
    job_file = ctx["upload_jobs_dir"] / f"{job_id}.json"
    disk_data = json.loads(job_file.read_text(encoding="utf-8"))
    disk_data["lease_until"] = time.time() - 10.0
    job_file.write_text(json.dumps(disk_data), encoding="utf-8")

    kb_routes._ACTIVE_UPLOAD_JOBS.clear()
    kb_routes._UPLOAD_JOBS.clear()
    assert kb_routes.cleanup_zombie_upload_jobs() == 1
    assert kb_routes.cleanup_zombie_upload_jobs() == 0

    loop, event = release_gate["sync"]
    loop.call_soon_threadsafe(event.set)

    # Wait briefly for the background task to notice lease loss and exit cleanly.
    for _ in range(50):
        if not list((ctx["kb_root"] / "_tmp_uploads").iterdir()):
            break
        time.sleep(0.02)

    final_job = _wait_for_upload_job(client, cid, job_id, admin_headers)
    assert final_job["status"] == "failed"
    assert client.get(f"/api/v1/empresas/{cid}/documentos", headers=admin_headers).json()["total"] == 0


def test_backup_integration_blocks_during_leased_upload_and_roundtrips_after_done(kb_upload_context, monkeypatch):
    ctx = kb_upload_context
    client: TestClient = ctx["client"]
    cid = ctx["company_id"]
    admin_headers = _auth_headers(ctx, "admin_id")

    monkeypatch.setattr(monitoria_services, "MONITORIA_ROOT", ctx["data_dir"] / "monitoria_store")
    monkeypatch.setattr(services, "ensure_docling_models_ready", lambda *a, **kw: None)

    entered = threading.Event()
    release_gate: dict[str, tuple[asyncio.AbstractEventLoop, asyncio.Event]] = {}

    async def gated_docling(file_path: str, filename: str, allow_retry: bool = True) -> str:
        loop = asyncio.get_running_loop()
        event = asyncio.Event()
        release_gate["sync"] = (loop, event)
        entered.set()
        await event.wait()
        return "# Backup Roundtrip"

    monkeypatch.setattr(services, "_run_docling_worker_once", gated_docling)

    res = client.post(
        f"/api/v1/empresas/{cid}/documentos/upload",
        headers=admin_headers,
        data={"area": "suporte", "categoria": "guias", "slug": "backup-doc", "publicar": "true"},
        files={"file": ("backup-doc.pdf", b"%PDF-1.4\nbody", "application/pdf")},
    )
    assert res.status_code == 200
    job_id = res.json()["job_id"]
    assert entered.wait(timeout=3.0)

    export_path = ctx["data_dir"] / "backup.json"
    with pytest.raises(backup_services.InvalidBackup, match="uploads"):
        backup_services.export_backup(export_path)

    loop, event = release_gate["sync"]
    loop.call_soon_threadsafe(event.set)
    finished = _wait_for_upload_job(client, cid, job_id, admin_headers)
    assert finished["status"] == "done"

    backup_services.export_backup(export_path)
    restore_result = backup_services.restore_backup(export_path)
    assert restore_result["status"] == "restored"
