"""The translator service: runs the built-in translation models outside the portal process (#1205).

Started by ``docker-compose.translator.yml`` from the portal image, with only the model settings and
the portal's model cache. It has no authentication, so it must stay on the private Docker network.
Texts and glossary terms are never logged or sent back in an error.
"""

from __future__ import annotations

import logging

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from portal.translations.engine import TranslationContext
from portal.translations.providers.local import LocalProvider
from portal.translations.providers.remote import TranslateReply, TranslateRequest

logger = logging.getLogger(__name__)

app = FastAPI(title="VoxBento translator", docs_url=None, redoc_url=None, openapi_url=None)


@app.exception_handler(RequestValidationError)
async def reject_invalid_request(request: Request, exc: RequestValidationError) -> JSONResponse:
    # FastAPI's own answer quotes the rejected input, which can be transcript text.
    return JSONResponse({"detail": "Invalid translation request"}, status_code=422)


@app.get("/healthz")
async def healthz() -> dict[str, bool]:
    return {"ok": True}


@app.post("/translate")
async def translate(request: TranslateRequest) -> TranslateReply:
    try:
        rows = await LocalProvider().translate_batch(
            request.source,
            request.targets,
            request.texts,
            TranslationContext(persona=request.persona, style=request.style, vocabulary=request.vocabulary),
            model=request.model,
        )
    except Exception as exc:
        # Any error, by type only: a traceback's message could quote the text being translated.
        logger.error("Translation with %r failed (%s)", request.model, type(exc).__name__)
        raise HTTPException(status_code=500, detail="Translation failed") from None
    return TranslateReply(rows=rows)
