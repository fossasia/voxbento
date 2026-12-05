"""Built-in translation models: which ones this server offers, and downloading them ahead (#1191, #1445).

The operator chooses the offered models with ``LOCAL_TRANSLATION_MODELS``. Only Admins can start a
download, and only of a registry model (pinned to a revision) or an offered one, so an event owner's
request never puts a model on the server. Rooms still choose only from the offered models.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

from fastapi import APIRouter, Depends, Form, HTTPException, Request, status

from portal.auth import require_admin, require_admin_csrf
from portal.config import settings
from portal.routers.admin import templates
from portal.tasks import track_task
from portal.translations.providers.local import get_download_progress, trigger_download
from portal.translations.registry import LOCAL_TRANSLATION_MODELS
from portal.utils import safe_redirect

router = APIRouter()

PAGE_PATH = "/admin/translation-models/"


@dataclass(frozen=True)
class ModelRow:
    """One model on the page. Size, languages, licence and version are unknown for an operator's own build."""

    id: str
    offered: bool
    status: str
    percent: int = 0
    rate_mb: float = 0.0
    error: str = ""
    languages: int | None = None
    approx_ram_mb: int | None = None
    licence: str | None = None
    revision: str | None = None


def can_download(model: str) -> bool:
    return model in LOCAL_TRANSLATION_MODELS or settings.local_translation_allows(model)


def _row(model_id: str, offered: bool) -> ModelRow:
    entry = LOCAL_TRANSLATION_MODELS.get(model_id)
    progress = get_download_progress(model_id)
    total = progress.get("total") or 0
    return ModelRow(
        id=model_id,
        offered=offered,
        status=progress.get("status", ""),
        percent=min(100, round(progress.get("n", 0) * 100 / total)) if total else 0,
        rate_mb=round((progress.get("rate") or 0) / (1024 * 1024), 1),
        error=progress.get("error", ""),
        languages=len(entry.languages) if entry else None,
        approx_ram_mb=entry.approx_ram_mb if entry else None,
        licence=entry.licence if entry else None,
        revision=entry.hf_revision if entry else None,
    )


def model_rows() -> list[ModelRow]:
    """The offered models in the operator's order, then the registry models that are not offered."""
    offered = settings.local_translation_model_list
    return [
        _row(model_id, model_id in offered)
        for model_id in (*offered, *(m for m in LOCAL_TRANSLATION_MODELS if m not in offered))
    ]


@router.get(PAGE_PATH, dependencies=[Depends(require_admin)])
async def translation_models_page(request: Request):
    return templates.TemplateResponse(
        request,
        "admin/translation_models.html",
        {"models": model_rows()},
        headers={"Cache-Control": "no-store"},
    )


@router.get(f"{PAGE_PATH}progress", dependencies=[Depends(require_admin)])
async def translation_models_progress():
    rows = await asyncio.to_thread(model_rows)
    return {
        "models": {
            row.id: {"status": row.status, "percent": row.percent, "rate_mb": row.rate_mb, "error": row.error}
            for row in rows
        }
    }


@router.post(f"{PAGE_PATH}download", dependencies=[Depends(require_admin), Depends(require_admin_csrf)])
async def download_translation_model(model: str = Form(..., max_length=100)):
    if not can_download(model):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="That model is not offered on this server.")
    track_task(asyncio.create_task(asyncio.to_thread(trigger_download, model)))
    return safe_redirect(PAGE_PATH)
