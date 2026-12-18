from __future__ import annotations

import logging
import asyncio
import json
import os
import time
from pathlib import Path
from datetime import date, datetime
from typing import Any, Optional, Union
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi import UploadFile, File, Form
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from . import db, services
from .document_diff import compare_versions_text
from .maintenance import background_storage
from .config import ACCESS_CONTROL_ENABLED, DATA_DIR
from .security import TokenData, require_company_access, require_role, user_has_required_role, require_content_module


router = APIRouter(dependencies=[Depends(require_content_module)])
router_v2 = APIRouter(dependencies=[Depends(require_content_module)])
_UPLOAD_JOBS: dict[str, dict[str, Any]] = {}
_ACTIVE_UPLOAD_JOBS: set[str] = set()
_UPLOAD_JOBS_DIR = Path(DATA_DIR) / "_upload_jobs"
_UPLOAD_JOB_STALE_SECONDS = 7200
_UPLOAD_JOB_LEASE_SECONDS = 60.0
_UPLOAD_JOB_HEARTBEAT_SECONDS = 15.0
_INTERNAL_UPLOAD_JOB_KEYS = {"lease_owner", "lease_until"}
logger = logging.getLogger(__name__)


class DocumentCreatePayload(BaseModel):
    document_uuid: Optional[str] = None
    area: Optional[str] = None
    categoria: Optional[str] = None
    slug: Optional[str] = None
    title: str = Field(..., min_length=1, max_length=256)
    content: str
    tags: list[str] = []
    ai_prompt: Optional[str] = None
    data_validade: Optional[str] = Field(
        default=None,
        description="Data de validade do documento no formato YYYY-MM-DD.",
        examples=["2026-12-31"],
    )
    base_version: Union[str, None] = None
    publicar: bool = False


class PublishPayload(BaseModel):
    version: str


class TaxonomyPayload(BaseModel):
    name: str


class CategoryPayload(BaseModel):
    name: str
    area: str


class PaginationPayload(BaseModel):
    page: int = Field(..., description="Numero da pagina atual calculado a partir de limit e offset.")
    page_size: int = Field(..., description="Quantidade maxima de itens por pagina.")
    total_pages: int = Field(..., description="Total de paginas disponiveis.")
    has_next: bool = Field(..., description="Indica se existe proxima pagina.")
    has_previous: bool = Field(..., description="Indica se existe pagina anterior.")
    next_offset: Optional[int] = Field(default=None, description="Offset da proxima pagina, quando existir.")
    previous_offset: Optional[int] = Field(default=None, description="Offset da pagina anterior, quando existir.")


class DocumentListResponse(BaseModel):
    empresa_id: int
    total: int = Field(..., description="Total de documentos encontrados com os filtros aplicados.")
    pending_total: int = Field(default=0, description="Total de documentos pendentes nos filtros aplicados.")
    limit: int = Field(..., description="Quantidade maxima solicitada para a pagina.")
    offset: int = Field(..., description="Offset usado para retornar a pagina atual.")
    pagination: PaginationPayload
    documentos: list[dict[str, Any]]


def _is_scoped_access_allowed(company_id: int, user: TokenData) -> None:
    if not ACCESS_CONTROL_ENABLED:
        return
    if user.company_id != company_id:
        raise HTTPException(status_code=403, detail="Token fora do contexto da empresa")


def _author_email(user: TokenData) -> str:
    return "anônimo" if not ACCESS_CONTROL_ENABLED else (user.email or "anônimo")


def _can_publish(user: TokenData) -> bool:
    if not ACCESS_CONTROL_ENABLED:
        return True
    return user_has_required_role(user, "admin", "aprovador")


def _parse_br_date_filter(value: Optional[str], field_name: str) -> Optional[str]:
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    try:
        return datetime.strptime(cleaned, "%d/%m/%Y").date().isoformat()
    except ValueError:
        raise HTTPException(status_code=400, detail=f"{field_name} deve estar no formato dd/mm/aaaa.")


def _pagination_meta(total: int, limit: int, offset: int) -> dict[str, Any]:
    safe_total = max(0, int(total or 0))
    safe_limit = max(1, int(limit or 1))
    safe_offset = max(0, int(offset or 0))
    current_count = max(0, min(safe_limit, max(0, safe_total - safe_offset)))
    page = (safe_offset // safe_limit) + 1
    total_pages = max(1, (safe_total + safe_limit - 1) // safe_limit)
    next_offset = safe_offset + safe_limit if safe_offset + current_count < safe_total else None
    previous_offset = max(0, safe_offset - safe_limit) if safe_offset > 0 else None
    return {
        "page": page,
        "page_size": safe_limit,
        "total_pages": total_pages,
        "has_next": next_offset is not None,
        "has_previous": previous_offset is not None,
        "next_offset": next_offset,
        "previous_offset": previous_offset,
    }


def _allowed_areas_for_user(company_id: int, user: TokenData) -> Optional[set[str]]:
    if not ACCESS_CONTROL_ENABLED or user_has_required_role(user, "admin"):
        return None
    scope = db.get_effective_user_area_scope(user.user_id, company_id).get("effective_scope", {})
    if scope.get("mode") != "selected":
        return None
    allowed_areas = {services._sanitize(area) for area in (scope.get("areas") or []) if str(area or "").strip()}
    allowed_areas.add(services.DEFAULT_AREA)
    return allowed_areas


def _assert_area_access(company_id: int, user: TokenData, area: Optional[str]) -> None:
    allowed_areas = _allowed_areas_for_user(company_id, user)
    if allowed_areas is None:
        return
    normalized_area = services._sanitize(area or services.DEFAULT_AREA)
    if normalized_area not in allowed_areas:
        raise HTTPException(status_code=403, detail="Usuário sem acesso à área informada.")


def _upload_job_path(job_id: str) -> Path:
    return _UPLOAD_JOBS_DIR / f"{job_id}.json"


def _persist_upload_job(job_id: str, payload: dict[str, Any]) -> None:
    tmp_path = _UPLOAD_JOBS_DIR / f".{job_id}.{uuid4().hex}.tmp"
    try:
        _UPLOAD_JOBS_DIR.mkdir(parents=True, exist_ok=True)
        with tmp_path.open("w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2, default=str)
            f.flush()
        os.replace(tmp_path, _upload_job_path(job_id))
    except Exception:
        tmp_path.unlink(missing_ok=True)
        logger.exception("Falha ao persistir estado do job %s", job_id)


def _read_upload_job_from_disk(job_id: str) -> Optional[dict[str, Any]]:
    path = _upload_job_path(job_id)
    if not path.exists():
        return None
    try:
        with path.open("r", encoding="utf-8") as f:
            payload = json.load(f)
        return payload if isinstance(payload, dict) else None
    except Exception:
        logger.exception("Falha ao ler estado do job %s", job_id)
        return None


def _has_valid_lease(payload: dict[str, Any], now_ts: Optional[float] = None) -> bool:
    lease_until = payload.get("lease_until")
    if isinstance(lease_until, bool) or not isinstance(lease_until, (int, float)):
        return False
    current = time.time() if now_ts is None else now_ts
    return float(lease_until) > current


def _public_upload_job(payload: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in payload.items() if key not in _INTERNAL_UPLOAD_JOB_KEYS}


def _owns_upload_job_lease(job_id: str, owner: str) -> bool:
    disk_payload = _read_upload_job_from_disk(job_id)
    if disk_payload is None:
        return False
    return (
        disk_payload.get("status") == "processing"
        and disk_payload.get("lease_owner") == owner
    )


def _renew_upload_job_lease(job_id: str, owner: str) -> bool:
    disk_payload = _read_upload_job_from_disk(job_id)
    if disk_payload is None:
        return False
    if disk_payload.get("status") != "processing":
        return False
    if disk_payload.get("lease_owner") not in (None, owner):
        return False
    disk_payload["lease_owner"] = owner
    disk_payload["lease_until"] = time.time() + _UPLOAD_JOB_LEASE_SECONDS
    disk_payload["updated_at"] = datetime.utcnow().isoformat() + "Z"
    _UPLOAD_JOBS[job_id] = disk_payload
    _persist_upload_job(job_id, disk_payload)
    return True


async def _upload_job_heartbeat_loop(job_id: str, owner: str, lost: asyncio.Event) -> None:
    try:
        while True:
            await asyncio.sleep(_UPLOAD_JOB_HEARTBEAT_SECONDS)
            if not _renew_upload_job_lease(job_id, owner):
                lost.set()
                return
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("Falha ao renovar lease do job de upload %s", job_id)
        lost.set()


def _mark_upload_job_failed(job_id: str, payload: dict[str, Any], error_message: str) -> dict[str, Any]:
    payload.update({
        "status": "failed",
        "stage": "failed",
        "lease_owner": None,
        "lease_until": None,
        "updated_at": datetime.utcnow().isoformat() + "Z",
        "error": error_message,
    })
    _UPLOAD_JOBS[job_id] = payload
    _persist_upload_job(job_id, payload)
    return payload


def _load_upload_job(job_id: str) -> Optional[dict[str, Any]]:
    cached = _UPLOAD_JOBS.get(job_id)
    path = _upload_job_path(job_id)
    if cached is not None and (
        job_id in _ACTIVE_UPLOAD_JOBS
        or cached.get("status") != "processing"
        or not path.exists()
    ):
        return cached
    payload = _read_upload_job_from_disk(job_id)
    if payload is None:
        return None
    created_at_raw = payload.get("created_at")
    if (
        created_at_raw
        and payload.get("status") == "processing"
        and job_id not in _ACTIVE_UPLOAD_JOBS
        and not _has_valid_lease(payload)
    ):
        try:
            created_at = datetime.fromisoformat(str(created_at_raw).replace("Z", "+00:00"))
        except ValueError:
            created_at = None
        if created_at is not None:
            elapsed = (datetime.utcnow() - created_at.replace(tzinfo=None)).total_seconds()
            if elapsed > _UPLOAD_JOB_STALE_SECONDS:
                payload = _mark_upload_job_failed(
                    job_id,
                    payload,
                    "Processamento excedeu o limite de tempo e foi encerrado. Reenvie o arquivo.",
                )
    _UPLOAD_JOBS[job_id] = payload
    return payload


def _load_company_upload_jobs(company_id: int, status_filter: Optional[str] = None) -> list[dict[str, Any]]:
    if not _UPLOAD_JOBS_DIR.exists():
        return []

    jobs: list[dict[str, Any]] = []
    for path in sorted(_UPLOAD_JOBS_DIR.glob("*.json"), reverse=True):
        payload = _load_upload_job(path.stem)
        if not isinstance(payload, dict):
            continue

        if payload.get("empresa_id") != company_id:
            continue
        if status_filter and payload.get("status") != status_filter:
            continue

        jobs.append({
            "job_id": payload.get("job_id") or path.stem,
            "status": payload.get("status", ""),
            "document_uuid": payload.get("document_uuid"),
            "empresa_id": payload.get("empresa_id"),
            "slug": payload.get("slug"),
            "area": payload.get("area") or "sem-area",
            "categoria": payload.get("categoria") or "sem-categoria",
            "title": payload.get("title") or payload.get("file_name"),
            "file_name": payload.get("file_name"),
            "created_at": payload.get("created_at", ""),
            "updated_at": payload.get("updated_at", ""),
            "error": payload.get("error"),
            "documento": payload.get("documento"),
        })
    return jobs


def _touch_upload_job(job_id: str, updates: dict[str, Any]) -> None:
    if not job_id:
        return
    if job_id not in _UPLOAD_JOBS:
        cached = _load_upload_job(job_id)
        if cached is None:
            return
    job = _UPLOAD_JOBS.get(job_id)
    if not isinstance(job, dict):
        return
    job.update(updates)
    _UPLOAD_JOBS[job_id] = job
    _persist_upload_job(job_id, job)


def cleanup_zombie_upload_jobs() -> int:
    if not _UPLOAD_JOBS_DIR.exists():
        return 0

    cleaned = 0
    now_ts = time.time()
    for path in _UPLOAD_JOBS_DIR.glob("*.json"):
        job_id = path.stem
        payload = _read_upload_job_from_disk(job_id)
        if not isinstance(payload, dict):
            continue
        if payload.get("status") != "processing":
            continue
        if job_id in _ACTIVE_UPLOAD_JOBS:
            continue
        if _has_valid_lease(payload, now_ts=now_ts):
            continue
        _mark_upload_job_failed(
            job_id,
            payload,
            "Processamento interrompido antes da conclusão. Envie o arquivo novamente.",
        )
        cleaned += 1
        logger.warning("Job de upload marcado como zumbi/falha: %s", job_id)
    return cleaned


def _delete_matching_upload_jobs(
    company_id: int,
    area: str,
    categoria: str,
    slug: str,
) -> int:
    normalized_area = services._sanitize(area or services.DEFAULT_AREA)
    normalized_categoria = services._sanitize(categoria or services.DEFAULT_CATEGORIA)
    normalized_slug = services._sanitize(slug or services.DEFAULT_SLUG)
    removed = 0
    for path in list(_UPLOAD_JOBS_DIR.glob("*.json")) if _UPLOAD_JOBS_DIR.exists() else []:
        payload = _load_upload_job(path.stem)
        if not isinstance(payload, dict):
            continue
        if payload.get("empresa_id") != company_id:
            continue
        if services._sanitize(str(payload.get("area") or services.DEFAULT_AREA)) != normalized_area:
            continue
        if services._sanitize(str(payload.get("categoria") or services.DEFAULT_CATEGORIA)) != normalized_categoria:
            continue
        if services._sanitize(str(payload.get("slug") or services.DEFAULT_SLUG)) != normalized_slug:
            continue
        try:
            path.unlink(missing_ok=True)
        except Exception:
            logger.exception("Falha ao excluir job persistido %s", path.stem)
            continue
        _UPLOAD_JOBS.pop(path.stem, None)
        _ACTIVE_UPLOAD_JOBS.discard(path.stem)
        removed += 1
    return removed


def _assert_company_taxonomies(
    company_id: int,
    area: Optional[str],
    categoria: Optional[str],
) -> None:
    area_normalized = services._sanitize(area or "")
    categoria_normalized = services._sanitize(categoria or "")
    fallback_area = services.DEFAULT_AREA
    fallback_categoria = services.DEFAULT_CATEGORIA
    if area_normalized and area_normalized not in {fallback_area, ""} and not db.taxonomy_exists(company_id, "area", area_normalized):
        raise HTTPException(status_code=400, detail="Área não cadastrada para esta empresa.")
    if categoria_normalized and categoria_normalized not in {fallback_categoria, ""}:
        if not db.taxonomy_exists(company_id, "categoria", categoria_normalized, area=area_normalized):
            raise HTTPException(status_code=400, detail="Categoria não cadastrada para esta área.")


@router.get("/empresas/{company_id}/documentos", tags=["documentos"])
def list_documents(
    company_id: int,
    area: Optional[str] = None,
    categoria: Optional[str] = None,
    tag: Optional[str] = None,
    busca: Optional[str] = None,
    limit: int = Query(default=10, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    sort: str = Query(default="created_desc"),
    include_content: bool = Query(
        default=True,
        description="Inclui o conteudo Markdown do documento na resposta (apenas da pagina atual).",
    ),
    include_unpublished: bool = Query(default=True),
    user: TokenData = Depends(require_company_access),
):
    _is_scoped_access_allowed(company_id, user)
    allowed_areas = _allowed_areas_for_user(company_id, user)
    if area is not None:
        _assert_area_access(company_id, user, area)
    payload = services.read_published_documents(
        company_id=company_id,
        area=area,
        categoria=categoria,
        tag=tag,
        busca=busca,
        limit=limit,
        offset=offset,
        include_content=include_content,
        include_unpublished=include_unpublished,
        sort_by=sort,
        return_total=True,
        allowed_areas=allowed_areas,
    )
    if isinstance(payload, dict):
        return {
            "empresa_id": company_id,
            "total": payload.get("total", 0),
            "pending_total": payload.get("pending_total", 0),
            "limit": limit,
            "offset": offset,
            "documentos": payload.get("items", []),
        }
    return {
        "empresa_id": company_id,
        "total": len(payload),
        "limit": limit,
        "offset": offset,
        "documentos": payload,
    }


@router.get("/empresas/{company_id}/kb-status", tags=["documentos"])
def get_company_kb_status(
    company_id: int,
    user: TokenData = Depends(require_company_access),
):
    _is_scoped_access_allowed(company_id, user)
    return services.get_kb_maintenance_status(company_id)


@router.get("/empresas/{company_id}/documentos/publicados", tags=["documentos"])
def list_published_documents(
    company_id: int,
    area: Optional[str] = None,
    categoria: Optional[str] = None,
    tag: Optional[str] = None,
    busca: Optional[str] = None,
    limit: int = Query(default=10, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    sort: str = Query(default="created_desc"),
    include_content: bool = Query(
        default=True,
        description="Inclui o conteudo Markdown do documento na resposta (apenas da pagina atual).",
    ),
    user: TokenData = Depends(require_company_access),
):
    _is_scoped_access_allowed(company_id, user)
    allowed_areas = _allowed_areas_for_user(company_id, user)
    if area is not None:
        _assert_area_access(company_id, user, area)
    payload = services.read_published_documents(
        company_id=company_id,
        area=area,
        categoria=categoria,
        tag=tag,
        busca=busca,
        limit=limit,
        offset=offset,
        include_content=include_content,
        sort_by=sort,
        return_total=True,
        allowed_areas=allowed_areas,
    )
    if isinstance(payload, dict):
        return {
            "empresa_id": company_id,
            "total": payload.get("total", 0),
            "pending_total": payload.get("pending_total", 0),
            "limit": limit,
            "offset": offset,
            "documentos": payload.get("items", []),
        }
    return {
        "empresa_id": company_id,
        "total": len(payload),
        "limit": limit,
        "offset": offset,
        "documentos": payload,
    }


@router_v2.get(
    "/empresas/{company_id}/documentos/publicados",
    tags=["documentos"],
    response_model=DocumentListResponse,
)
def list_published_documents_v2(
    company_id: int,
    area: Optional[str] = None,
    categoria: Optional[str] = None,
    tag: Optional[str] = None,
    busca: Optional[str] = None,
    data_validade_ate: Optional[str] = Query(
        default=None,
        description=(
            "Data limite de validade no formato dd/mm/aaaa. Quando informado, retorna documentos "
            "sem data_validade ou com data_validade menor ou igual a esta data. Quando omitido, "
            "retorna documentos sem data_validade ou com data_validade maior ou igual a hoje."
        ),
        examples=["31/12/2026"],
    ),
    limit: int = Query(
        default=10,
        ge=1,
        le=200,
        description="Quantidade maxima de documentos publicados retornados nesta pagina.",
    ),
    offset: int = Query(
        default=0,
        ge=0,
        description="Quantidade de documentos publicados a ignorar antes de retornar a pagina atual.",
    ),
    sort: str = Query(default="created_desc", description="Ordenacao da listagem."),
    include_content: bool = Query(
        default=True,
        description="Inclui o conteudo Markdown do documento na resposta (apenas da pagina atual).",
    ),
    user: TokenData = Depends(require_company_access),
):
    _is_scoped_access_allowed(company_id, user)
    allowed_areas = _allowed_areas_for_user(company_id, user)
    if area is not None:
        _assert_area_access(company_id, user, area)
    data_validade_ate_iso = _parse_br_date_filter(data_validade_ate, "data_validade_ate")
    data_validade_de_iso = None if data_validade_ate_iso else date.today().isoformat()
    payload = services.read_published_documents(
        company_id=company_id,
        area=area,
        categoria=categoria,
        tag=tag,
        busca=busca,
        data_validade_de=data_validade_de_iso,
        data_validade_ate=data_validade_ate_iso,
        limit=limit,
        offset=offset,
        include_content=include_content,
        sort_by=sort,
        return_total=True,
        allowed_areas=allowed_areas,
    )
    if isinstance(payload, dict):
        total = int(payload.get("total", 0) or 0)
        return {
            "empresa_id": company_id,
            "total": total,
            "pending_total": payload.get("pending_total", 0),
            "limit": limit,
            "offset": offset,
            "pagination": _pagination_meta(total, limit, offset),
            "documentos": payload.get("items", []),
        }
    return {
        "empresa_id": company_id,
        "total": len(payload),
        "limit": limit,
        "offset": offset,
        "pagination": _pagination_meta(len(payload), limit, offset),
        "documentos": payload,
    }


@router.post("/empresas/{company_id}/documentos", tags=["documentos"])
def create_document(
    company_id: int,
    payload: DocumentCreatePayload,
    user: TokenData = Depends(require_role("admin", "editor")),
):
    _is_scoped_access_allowed(company_id, user)
    try:
        _assert_area_access(company_id, user, payload.area)
        should_mark_pending = ACCESS_CONTROL_ENABLED and not _can_publish(user)
        if payload.publicar and not _can_publish(user):
            raise HTTPException(status_code=403, detail="Somente aprovadores ou administradores podem publicar documentos.")
        _assert_company_taxonomies(company_id, payload.area, payload.categoria)
        doc = services.create_or_update_text_document(
            company_id=company_id,
            area=payload.area,
            categoria=payload.categoria,
            slug=payload.slug,
            document_uuid=payload.document_uuid,
            title=payload.title,
            content=payload.content,
            author_email=_author_email(user),
            tags=payload.tags,
            ai_prompt=payload.ai_prompt,
            data_validade=payload.data_validade,
            is_published=payload.publicar,
            pending_approval=should_mark_pending and not payload.publicar,
            base_version=payload.base_version,
        )
        document_payload = {**doc}
        if document_payload.get("title") is not None and document_payload.get("titulo") is None:
            document_payload["titulo"] = document_payload.get("title")
        return {"documento": document_payload}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.delete("/empresas/{company_id}/documentos/{area}/{categoria}/{slug}", tags=["documentos"])
def delete_document(
    company_id: int,
    area: str,
    categoria: str,
    slug: str,
    user: TokenData = Depends(require_role("admin", "editor")),
):
    _is_scoped_access_allowed(company_id, user)
    _assert_area_access(company_id, user, area)
    deleted_jobs = _delete_matching_upload_jobs(company_id, area, categoria, slug)
    deleted_document = None
    try:
        deleted_document = services.delete_document(company_id, area, categoria, slug)
    except FileNotFoundError:
        deleted_document = None
    if not deleted_document and not deleted_jobs:
        raise HTTPException(status_code=404, detail="Documento não encontrado")
    logger.info(
        "Exclusão solicitada: empresa=%s area=%s categoria=%s slug=%s jobs_removidos=%s documento_removido=%s",
        company_id,
        area,
        categoria,
        slug,
        deleted_jobs,
        bool(deleted_document),
    )
    return {
        "message": "Documento excluído com sucesso.",
        "empresa_id": company_id,
        "area": services._sanitize(area),
        "categoria": services._sanitize(categoria),
        "slug": services._sanitize(slug),
        "removed_jobs": deleted_jobs,
        "removed_document": bool(deleted_document),
    }


@router.get("/empresas/{company_id}/areas", tags=["areas"])
def list_company_areas(
    company_id: int,
    user: TokenData = Depends(require_company_access),
):
    _is_scoped_access_allowed(company_id, user)
    try:
        items = db.list_taxonomies(company_id, "area")
        allowed_areas = _allowed_areas_for_user(company_id, user)
        if allowed_areas is not None:
            items = [item for item in items if services._sanitize(str(item or "")) in allowed_areas]
        return {"empresa_id": company_id, "items": items}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/empresas/{company_id}/areas", tags=["areas"])
def create_company_area(
    company_id: int,
    payload: TaxonomyPayload,
    user: TokenData = Depends(require_role("admin", "editor")),
):
    _is_scoped_access_allowed(company_id, user)
    name = payload.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Nome da área é obrigatório.")
    try:
        created = db.create_taxonomy(company_id, "area", name)
        return {"area": created}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.delete("/empresas/{company_id}/areas", tags=["areas"])
def delete_company_area(
    company_id: int,
    name: str = Query(..., min_length=1),
    user: TokenData = Depends(require_role("admin", "editor")),
):
    _is_scoped_access_allowed(company_id, user)
    try:
        _assert_area_access(company_id, user, name)
        db.delete_taxonomy(company_id, "area", name)
        return {"status": "removida"}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.get("/empresas/{company_id}/categorias", tags=["categorias"])
def list_company_categories(
    company_id: int,
    user: TokenData = Depends(require_company_access),
):
    _is_scoped_access_allowed(company_id, user)
    try:
        items = db.list_taxonomies(company_id, "categoria")
        allowed_areas = _allowed_areas_for_user(company_id, user)
        if allowed_areas is not None:
            items = [item for item in items if services._sanitize(str((item or {}).get("area") or "")) in allowed_areas]
        return {"empresa_id": company_id, "items": items}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/empresas/{company_id}/categorias", tags=["categorias"])
def create_company_category(
    company_id: int,
    payload: CategoryPayload,
    user: TokenData = Depends(require_role("admin", "editor")),
):
    _is_scoped_access_allowed(company_id, user)
    name = payload.name.strip()
    area = payload.area.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Nome da categoria é obrigatório.")
    if not area:
        raise HTTPException(status_code=400, detail="Área é obrigatória para cadastrar categoria.")
    try:
        _assert_area_access(company_id, user, area)
        created = db.create_taxonomy(company_id, "categoria", name, parent_area=area)
        return {"categoria": created}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.delete("/empresas/{company_id}/categorias", tags=["categorias"])
def delete_company_category(
    company_id: int,
    name: str = Query(..., min_length=1),
    area: Optional[str] = Query(default=None),
    user: TokenData = Depends(require_role("admin", "editor")),
):
    _is_scoped_access_allowed(company_id, user)
    try:
        if area is not None:
            _assert_area_access(company_id, user, area)
        if area is not None:
            db.delete_taxonomy(company_id, "categoria", name, area=area)
        else:
            db.delete_taxonomy(company_id, "categoria", name)
        return {"status": "removida"}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/empresas/{company_id}/documentos/upload", tags=["upload"])
async def upload_document(
    company_id: int,
    document_uuid: Optional[str] = Form(default=None),
    area: Optional[str] = Form(default=None),
    categoria: Optional[str] = Form(default=None),
    slug: Optional[str] = Form(default=None),
    base_version: Optional[str] = Form(default=None),
    publicar: bool = Form(default=False),
    title: str = Form(None),
    ai_prompt: Optional[str] = Form(default=None),
    data_validade: Optional[str] = Form(
        default=None,
        description="Data de validade do documento no formato YYYY-MM-DD.",
        example="2026-12-31",
    ),
    tags: str = Form(""),
    file: UploadFile = File(...),
    user: TokenData = Depends(require_role("admin", "editor")),
):
    _is_scoped_access_allowed(company_id, user)
    _assert_area_access(company_id, user, area)
    should_mark_pending = ACCESS_CONTROL_ENABLED and not _can_publish(user)
    if publicar and not _can_publish(user):
        raise HTTPException(status_code=403, detail="Somente aprovadores ou administradores podem publicar documentos.")
    _assert_company_taxonomies(company_id, area, categoria)

    if data_validade is not None and data_validade.strip():
        try:
            date.fromisoformat(data_validade.strip())
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="data_validade deve estar no formato YYYY-MM-DD.") from exc

    file_name = services.sanitize_upload_filename(file.filename)
    ext = Path(file_name).suffix.lower()
    if ext not in services.ALLOWED_KB_UPLOAD_EXTENSIONS:
        raise HTTPException(status_code=415, detail="Formato inválido. Envie PDF, DOCX, MD ou TXT.")
    if ext in {".pdf", ".docx"} and not services.DOCLING_ENABLED:
        raise HTTPException(status_code=409, detail="Conversão de PDF e DOCX está desabilitada nesta instância.")

    tag_list = [item.strip() for item in tags.split(",") if item.strip()] if tags else []
    max_bytes = max(1, int(services._DOCLING_MAX_FILE_SIZE_BYTES))
    upload_dir = Path(services.KB_ROOT) / "_tmp_uploads"
    upload_dir.mkdir(parents=True, exist_ok=True)
    upload_path = upload_dir / f"{uuid4().hex}-{file_name}"
    job_scheduled = False

    try:
        size = 0
        with upload_path.open("wb") as f:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > max_bytes:
                    raise HTTPException(
                        status_code=413,
                        detail=f"Arquivo excede o limite máximo de {max(1, max_bytes // (1024 * 1024))} MB.",
                    )
                f.write(chunk)

        if size == 0:
            raise HTTPException(status_code=422, detail="Arquivo vazio.")

        try:
            services.validate_kb_upload_file(upload_path, file_name, max_bytes=max_bytes)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        job_id = uuid4().hex
        owner = uuid4().hex
        now_iso = datetime.utcnow().isoformat() + "Z"

        _UPLOAD_JOBS[job_id] = {
            "job_id": job_id,
            "status": "processing",
            "stage": "queued",
            "empresa_id": company_id,
            "document_uuid": document_uuid,
            "slug": slug,
            "area": area,
            "categoria": categoria,
            "title": title,
            "file_name": file_name,
            "data_validade": data_validade,
            "publicar": publicar,
            "lease_owner": owner,
            "lease_until": time.time() + _UPLOAD_JOB_LEASE_SECONDS,
            "created_at": now_iso,
            "updated_at": now_iso,
        }
        _persist_upload_job(job_id, _UPLOAD_JOBS[job_id])

        @background_storage
        async def run_job() -> None:
            _ACTIVE_UPLOAD_JOBS.add(job_id)
            lost = asyncio.Event()
            heartbeat = asyncio.create_task(_upload_job_heartbeat_loop(job_id, owner, lost))

            def _on_conversion_start() -> None:
                if not lost.is_set() and _owns_upload_job_lease(job_id, owner):
                    _touch_upload_job(
                        job_id,
                        {
                            "stage": "converting",
                            "updated_at": datetime.utcnow().isoformat() + "Z",
                        },
                    )

            def _ensure_still_owned() -> None:
                if lost.is_set() or not _owns_upload_job_lease(job_id, owner):
                    raise RuntimeError("Lease de processamento expirada ou cancelada.")

            try:
                logger.info("Iniciando processamento assíncrono do upload %s (%s)", job_id, file_name)
                result = await services.import_file_to_markdown_path(
                    company_id=company_id,
                    area=area,
                    categoria=categoria,
                    slug=slug,
                    document_uuid=document_uuid,
                    base_version=base_version,
                    file_path=upload_path,
                    filename=file_name,
                    author_email=_author_email(user),
                    tags=tag_list,
                    title=title,
                    ai_prompt=ai_prompt,
                    data_validade=data_validade,
                    content_type=file.content_type,
                    pending_approval=should_mark_pending and not publicar,
                    on_conversion_start=_on_conversion_start,
                    abort_check=_ensure_still_owned,
                )
                _ensure_still_owned()
                documento_payload = {**result}
                if documento_payload.get("title") is not None and documento_payload.get("titulo") is None:
                    documento_payload["titulo"] = documento_payload.get("title")
                if publicar and documento_payload.get("version"):
                    published_result = services.set_published_version(
                        company_id=company_id,
                        area=documento_payload.get("area") or area or services.DEFAULT_AREA,
                        categoria=documento_payload.get("categoria") or categoria or services.DEFAULT_CATEGORIA,
                        slug=documento_payload.get("slug") or slug or services.DEFAULT_SLUG,
                        version=str(documento_payload["version"]),
                        approver_email=_author_email(user),
                    )
                    documento_payload["published_version"] = published_result.get("version", documento_payload.get("published_version", ""))
                _ensure_still_owned()
                _touch_upload_job(
                    job_id,
                    {
                        "status": "done",
                        "stage": "done",
                        "lease_owner": None,
                        "lease_until": None,
                        "document_uuid": documento_payload.get("document_uuid"),
                        "updated_at": datetime.utcnow().isoformat() + "Z",
                        "documento": documento_payload,
                    },
                )
                logger.info("Upload concluído com sucesso: %s", job_id)
            except Exception as exc:  # pragma: no cover - depende de runtime de conversão
                logger.exception("Falha no processamento assíncrono do upload %s", job_id)
                if _owns_upload_job_lease(job_id, owner):
                    _touch_upload_job(
                        job_id,
                        {
                            "status": "failed",
                            "stage": "failed",
                            "lease_owner": None,
                            "lease_until": None,
                            "updated_at": datetime.utcnow().isoformat() + "Z",
                            "error": str(exc),
                        },
                    )
                    logger.info("Upload marcado como failed: %s", job_id)
            finally:
                heartbeat.cancel()
                await asyncio.gather(heartbeat, return_exceptions=True)
                _ACTIVE_UPLOAD_JOBS.discard(job_id)
                upload_path.unlink(missing_ok=True)
                logger.info("Finalizando processamento assíncrono do upload %s", job_id)

        asyncio.create_task(run_job())
        job_scheduled = True
        return {"job_id": job_id, "status": "processing"}
    finally:
        await file.close()
        if not job_scheduled:
            upload_path.unlink(missing_ok=True)


@router.get("/empresas/{company_id}/documentos/upload/{job_id}", tags=["upload"])
def upload_document_status(
    company_id: int,
    job_id: str,
    user: TokenData = Depends(require_role("admin", "editor")),
):
    _is_scoped_access_allowed(company_id, user)
    job = _load_upload_job(job_id)
    if not job or job.get("empresa_id") != company_id:
        raise HTTPException(status_code=410, detail="Processamento não encontrado ou reiniciado. Envie o arquivo novamente.")
    _assert_area_access(company_id, user, job.get("area"))
    return _public_upload_job(job)


@router.get("/empresas/{company_id}/documentos/processando", tags=["upload"])
def list_processing_uploads(
    company_id: int,
    status: Optional[str] = Query(default=None),
    user: TokenData = Depends(require_role("admin", "editor")),
):
    _is_scoped_access_allowed(company_id, user)
    allowed_areas = _allowed_areas_for_user(company_id, user)
    return {
        "documentos": [
            job
            for job in _load_company_upload_jobs(company_id, status_filter=status)
            if allowed_areas is None or services._sanitize(job.get("area") or services.DEFAULT_AREA) in allowed_areas
            if job.get("status") in {"processing", "failed", "done"}
        ],
    }


@router.put("/empresas/{company_id}/documentos/{area}/{categoria}/{slug}/publicar", tags=["documentos"])
def publish_document_version(
    company_id: int,
    area: str,
    categoria: str,
    slug: str,
    payload: PublishPayload,
    user: TokenData = Depends(require_role("admin", "aprovador")),
):
    _is_scoped_access_allowed(company_id, user)
    _assert_area_access(company_id, user, area)
    try:
        result = services.set_published_version(
            company_id,
            area,
            categoria,
            slug,
            payload.version,
            approver_email=_author_email(user),
        )
        return {"documento": result, "status": "publicada"}
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.get("/empresas/{company_id}/documentos/{area}/{categoria}/{slug}", tags=["documentos"])
def list_document_versions(
    company_id: int,
    area: str,
    categoria: str,
    slug: str,
    include_content: bool = Query(default=False),
    version: Optional[str] = Query(default=None),
    user: TokenData = Depends(require_company_access),
):
    _is_scoped_access_allowed(company_id, user)
    _assert_area_access(company_id, user, area)
    try:
        meta = services.list_versions(company_id, area, categoria, slug)
        if meta.get("title") is not None and meta.get("titulo") is None:
            meta = {**meta, "titulo": meta.get("title")}
        if meta.get("attachments") is not None:
            meta = {**meta, "attachments": services._public_attachments(meta)}
        response = {"documento": meta}
        if include_content:
            content_payload = services.read_published_document_content(
                company_id=company_id,
                area=area,
                categoria=categoria,
                slug=slug,
                version=version,
            )
            response["documento"] = {
                **meta,
                "content": content_payload.get("content", ""),
                "conteudo_versao": content_payload.get("versao"),
                "conteudo_publicado": bool(content_payload.get("publicado")),
                # manter compatibilidade temporária durante migração
                "content_version": content_payload.get("versao"),
                "content_published": bool(content_payload.get("publicado")),
            }
        return response
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="Documento não encontrado")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.get("/empresas/{company_id}/documentos/{area}/{categoria}/{slug}/comparacao", tags=["documentos"])
def compare_document_versions(
    company_id: int, area: str, categoria: str, slug: str,
    origem: str = Query(...), destino: str = Query(...),
    user: TokenData = Depends(require_company_access),
):
    _is_scoped_access_allowed(company_id, user)
    _assert_area_access(company_id, user, area)
    try:
        # Both versions are resolved exclusively within this authorized document.
        meta = services.list_versions(company_id, area, categoria, slug)
        versions = meta.get("versions", [])
        def read_version(version):
            payload = services.read_published_document_content(company_id, area, categoria, slug, version)
            entry = next(v for v in versions if services._version_matches(v.get("version"), version))
            return payload["content"], {k: entry.get(k) for k in ("version", "version_uuid", "created_at", "author")}
        before, source = read_version(origem)
        after, target = read_version(destino)
        from .document_diff import paragraphs
        if not paragraphs(before) or not paragraphs(after):
            raise HTTPException(status_code=422, detail="Uma das versões não contém texto extraível. Verifique a conversão do documento.")
        return {"origem": source, "destino": target, **compare_versions_text(before, after)}
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except OSError:
        raise HTTPException(status_code=503, detail="Não foi possível ler as versões no momento.")


@router.get("/empresas/{company_id}/documentos/{area}/{categoria}/{slug}/conteudo", tags=["documentos"])
def get_published_document_content(
    company_id: int,
    area: str,
    categoria: str,
    slug: str,
    version: Optional[str] = Query(None),
    user: TokenData = Depends(require_company_access),
):
    _is_scoped_access_allowed(company_id, user)
    _assert_area_access(company_id, user, area)
    try:
        return services.read_published_document_content(
            company_id=company_id,
            area=area,
            categoria=categoria,
            slug=slug,
            version=version,
        )
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except OSError as exc:
        raise HTTPException(status_code=503, detail=f"Recurso temporariamente indisponível: {str(exc)}")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.get("/empresas/{company_id}/documentos/{area}/{categoria}/{slug}/anexo", tags=["documentos"])
def download_document_attachment(
    company_id: int,
    area: str,
    categoria: str,
    slug: str,
    attachment_id: Optional[str] = Query(default=None),
    user: TokenData = Depends(require_company_access),
):
    _is_scoped_access_allowed(company_id, user)
    _assert_area_access(company_id, user, area)
    try:
        attachment = services.get_document_attachment(company_id, area, categoria, slug, attachment_id)
        return FileResponse(
            path=attachment["path"],
            filename=attachment.get("file_name") or "anexo",
            media_type=attachment.get("content_type") or "application/octet-stream",
        )
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
