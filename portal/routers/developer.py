from __future__ import annotations

import base64
import hashlib
import json
import logging
import secrets
import time
from pathlib import Path
from urllib.parse import urlsplit

from cryptography.fernet import Fernet, InvalidToken
from fastapi import APIRouter, Cookie, Depends, Form, HTTPException, Request, Response, status
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from portal.auth import is_cookie_secure, require_user
from portal.config import settings
from portal.database import get_db_session
from portal.globals import asset_version_context
from portal.models import DeveloperAccount, OAuthAuditLog, OAuthClient, WebhookSubscription
from portal.notifications import queue_notification
from portal.user_menu import resolve_user_menu, user_menu_context
from portal.utils import verify_same_origin

logger = logging.getLogger(__name__)

# Loads the signed-in person once per request for the shared header and user menu.
router = APIRouter(dependencies=[Depends(resolve_user_menu)])

_BASE_DIR = Path(__file__).resolve().parent.parent
templates = Jinja2Templates(
    directory=str(_BASE_DIR / "templates"), context_processors=[user_menu_context, asset_version_context]
)

# Column sizes of DeveloperAccount.organization_name / OAuthClient.name and
# OAuthAuthorizationCode.redirect_uri. Longer values fail on insert in PostgreSQL.
MAX_NAME_LENGTH = 200
MAX_REDIRECT_URI_LENGTH = 500
MAX_REDIRECT_URIS = 10
LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def clean_name(value: str, label: str) -> str:
    """Strip a dashboard form name and reject blank or over-long values."""
    name = value.strip()
    if not name:
        raise ValueError(f"{label} cannot be empty.")
    if len(name) > MAX_NAME_LENGTH:
        raise ValueError(f"{label} must be {MAX_NAME_LENGTH} characters or fewer.")
    # PostgreSQL rejects NUL in text columns; other control characters have no place in a display name.
    if not name.isprintable():
        raise ValueError(f"{label} contains characters that are not allowed.")
    return name


def redirect_uri_problem(uri: str) -> str | None:
    """Return why ``uri`` cannot be registered as an OAuth redirect URI, or None if it can."""
    if len(uri) > MAX_REDIRECT_URI_LENGTH:
        return f"it is longer than {MAX_REDIRECT_URI_LENGTH} characters"
    if any(ch.isspace() or not ch.isprintable() for ch in uri):
        return "it contains spaces or control characters"
    try:
        parts = urlsplit(uri)
        # Reading .port is what raises ValueError for a malformed port.
        hostname, _port = parts.hostname, parts.port
    except ValueError:
        return "it is not a valid URL"
    if parts.scheme not in ("https", "http"):
        return "it must start with https://"
    if not hostname:
        return "it has no host"
    if parts.username is not None or parts.password is not None:
        return "it must not contain a username or password"
    if "#" in uri:
        return "it must not contain a fragment (#)"
    if parts.scheme == "http" and hostname not in LOOPBACK_HOSTS:
        return "it must use https (http is only allowed for localhost)"
    return None


def parse_redirect_uris(raw: str) -> tuple[str, ...]:
    """Split the comma-separated redirect URIs from the dashboard form and validate each one.

    The authorization endpoint redirects the browser to a registered URI with the
    authorization code attached, so only absolute http(s) URLs are accepted here.
    """
    uris = tuple(dict.fromkeys(uri.strip() for uri in raw.split(",") if uri.strip()))
    if not uris:
        raise ValueError("Enter at least one redirect URI.")
    if len(uris) > MAX_REDIRECT_URIS:
        raise ValueError(f"An app can have at most {MAX_REDIRECT_URIS} redirect URIs.")
    for uri in uris:
        problem = redirect_uri_problem(uri)
        if problem:
            shown = uri if len(uri) <= 80 else f"{uri[:77]}..."
            raise ValueError(f"Redirect URI '{shown}' was not accepted: {problem}.")
    return uris


_FLASH_COOKIE_TTL_SECONDS = 60


def _secret_fingerprint(secret_hash: str | None) -> str:
    """Return a short non-sensitive fingerprint of a stored secret hash for concurrency checks."""
    return hashlib.sha256(f"secret-fp:{secret_hash or ''}".encode()).hexdigest()[:16]


def _get_flash_fernet() -> Fernet:
    """Derive a Fernet key from settings.effective_jwt_secret for short-lived flash cookies."""
    key = base64.urlsafe_b64encode(hashlib.sha256(settings.effective_jwt_secret.encode("utf-8")).digest())
    return Fernet(key)


async def render_dashboard(
    request: Request,
    user: dict,
    db: AsyncSession,
    account: DeveloperAccount | None,
    csrf_token: str,
    status_code: int = status.HTTP_200_OK,
    form_error: str | None = None,
    new_client: OAuthClient | None = None,
    new_secret: str | None = None,
    is_rotation: bool = False,
    clients: list[OAuthClient] | None = None,
) -> Response:
    webhooks = []
    if account and account.status == "approved":
        if clients is None:
            client_result = await db.execute(select(OAuthClient).where(OAuthClient.developer_account_id == account.id))
            clients = client_result.scalars().all()

        webhook_result = await db.execute(
            select(WebhookSubscription).where(WebhookSubscription.developer_account_id == account.id)
        )
        webhooks = webhook_result.scalars().all()
    elif clients is None:
        clients = []

    secret_fingerprints = {c.client_id: _secret_fingerprint(c.client_secret_hash) for c in clients}

    return templates.TemplateResponse(
        request=request,
        name="developer/dashboard.html",
        context={
            "user": user,
            "account": account,
            "clients": clients,
            "webhooks": webhooks,
            "secret_fingerprints": secret_fingerprints,
            "new_client": new_client,
            "new_secret": new_secret,
            "is_rotation": is_rotation,
            "form_error": form_error,
            "csrf_token": csrf_token,
        },
        status_code=status_code,
    )


@router.get("/developer", include_in_schema=False)
async def developer_dashboard(
    request: Request,
    user: dict = Depends(require_user),
    db: AsyncSession = Depends(get_db_session),
):
    result = await db.execute(select(DeveloperAccount).where(DeveloperAccount.user_id == int(user["sub"])))
    account = result.scalars().first()

    csrf_token = request.cookies.get("dashboard_csrf")
    should_set_cookie = False
    if not csrf_token:
        csrf_token = secrets.token_hex(32)
        should_set_cookie = True

    flash_cookie = request.cookies.get("dev_flash_secret")
    flash_data = None
    if flash_cookie:
        try:
            payload_bytes = _get_flash_fernet().decrypt(flash_cookie.encode("utf-8"), ttl=_FLASH_COOKIE_TTL_SECONDS)
            parsed = json.loads(payload_bytes.decode("utf-8"))
            if parsed.get("user_id") == int(user["sub"]):
                flash_data = parsed
        except (InvalidToken, ValueError, json.JSONDecodeError):
            logger.debug("Failed to decrypt dev_flash_secret cookie")

    clients: list[OAuthClient] | None = None
    new_client = None
    new_secret = None
    is_rotation = False
    remaining_secrets: dict[str, dict[str, object]] = {}
    if flash_data and account and account.status == "approved":
        client_result = await db.execute(select(OAuthClient).where(OAuthClient.developer_account_id == account.id))
        clients = client_result.scalars().all()
        clients_by_id = {c.client_id: c for c in clients}

        now = time.time()
        raw_secrets = flash_data.get("secrets")
        if isinstance(raw_secrets, dict):
            for cid, entry in raw_secrets.items():
                if not isinstance(cid, str) or not isinstance(entry, dict):
                    continue
                secret_val = entry.get("secret")
                issued_at = entry.get("issued_at")
                if not isinstance(secret_val, str) or not isinstance(issued_at, (int, float)):
                    continue
                if now - issued_at > _FLASH_COOKIE_TTL_SECONDS:
                    continue
                client_obj = clients_by_id.get(cid)
                if client_obj is None:
                    continue
                cand_hash = hashlib.sha256(secret_val.encode()).hexdigest()
                if not secrets.compare_digest(cand_hash, client_obj.client_secret_hash or ""):
                    continue
                remaining_secrets[cid] = {"secret": secret_val, "issued_at": float(issued_at)}

        if remaining_secrets:
            target_client_id = flash_data.get("latest_client_id")
            if not target_client_id or target_client_id not in remaining_secrets:
                target_client_id = next(iter(remaining_secrets))
            selected = remaining_secrets.pop(target_client_id)
            new_client = clients_by_id[target_client_id]
            new_secret = str(selected["secret"])
            is_rotation = True

    response = await render_dashboard(
        request,
        user,
        db,
        account,
        csrf_token,
        new_client=new_client,
        new_secret=new_secret,
        is_rotation=is_rotation,
        clients=clients,
    )
    if should_set_cookie:
        response.set_cookie(
            "dashboard_csrf", csrf_token, httponly=True, secure=is_cookie_secure(request), samesite="lax"
        )
    if flash_cookie or new_secret:
        remaining_ttl = 0
        if remaining_secrets:
            max_issued_at = max(float(e["issued_at"]) for e in remaining_secrets.values())
            remaining_ttl = int(_FLASH_COOKIE_TTL_SECONDS - (time.time() - max_issued_at))
        if remaining_secrets and remaining_ttl > 0:
            next_target = next(iter(remaining_secrets))
            updated_payload = json.dumps(
                {
                    "user_id": int(user["sub"]),
                    "latest_client_id": next_target,
                    "secrets": remaining_secrets,
                }
            )
            encrypted_flash = _get_flash_fernet().encrypt(updated_payload.encode("utf-8")).decode("utf-8")
            response.set_cookie(
                "dev_flash_secret",
                encrypted_flash,
                max_age=remaining_ttl,
                httponly=True,
                secure=is_cookie_secure(request),
                samesite="lax",
                path="/",
            )
        else:
            response.delete_cookie("dev_flash_secret", path="/")
        response.headers["Cache-Control"] = "no-store"
    return response


@router.post("/api/developer/apply")
async def apply_for_developer(
    request: Request,
    organization_name: str = Form(""),
    csrf_token: str = Form(...),
    dashboard_csrf: str | None = Cookie(None),
    user: dict = Depends(require_user),
    db: AsyncSession = Depends(get_db_session),
):
    if not dashboard_csrf or not secrets.compare_digest(csrf_token, dashboard_csrf):
        raise HTTPException(status_code=403, detail="Invalid CSRF token")
    result = await db.execute(select(DeveloperAccount).where(DeveloperAccount.user_id == int(user["sub"])))
    existing = result.scalars().first()

    if existing:
        return RedirectResponse(url="/developer", status_code=status.HTTP_303_SEE_OTHER)

    try:
        organization_name = clean_name(organization_name, "Organization / project name")
    except ValueError as exc:
        return await render_dashboard(
            request, user, db, None, dashboard_csrf, status_code=status.HTTP_400_BAD_REQUEST, form_error=str(exc)
        )

    account = DeveloperAccount(
        user_id=int(user["sub"]),
        status="pending",
        organization_name=organization_name,
    )
    db.add(account)
    await db.flush()
    await queue_notification(
        db,
        "developer_account",
        str(user["email"]),
        {
            "message": "We received your developer account request.",
            "login_url": f"{settings.public_base_url.rstrip('/')}/developer",
        },
        idempotency_key=f"developer-account:{account.id}:received",
    )

    return RedirectResponse(url="/developer", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/api/developer/clients")
async def create_oauth_client(
    request: Request,
    # Empty defaults let missing or empty fields reach clean_name()/parse_redirect_uris() and get
    # the dashboard's 400 message; FastAPI would otherwise answer 422 before the handler runs.
    app_name: str = Form(""),
    redirect_uris: str = Form(""),
    csrf_token: str = Form(...),
    dashboard_csrf: str | None = Cookie(None),
    user: dict = Depends(require_user),
    db: AsyncSession = Depends(get_db_session),
):
    if not dashboard_csrf or not secrets.compare_digest(csrf_token, dashboard_csrf):
        raise HTTPException(status_code=403, detail="Invalid CSRF token")
    result = await db.execute(select(DeveloperAccount).where(DeveloperAccount.user_id == int(user["sub"])))
    account = result.scalars().first()

    if not account or account.status != "approved":
        return RedirectResponse(url="/developer", status_code=status.HTTP_303_SEE_OTHER)

    try:
        app_name = clean_name(app_name, "App name")
        uris = parse_redirect_uris(redirect_uris)
    except ValueError as exc:
        return await render_dashboard(
            request, user, db, account, dashboard_csrf, status_code=status.HTTP_400_BAD_REQUEST, form_error=str(exc)
        )

    raw_client_id = f"client_{secrets.token_urlsafe(24)}"
    raw_secret = f"secret_{secrets.token_urlsafe(32)}"
    secret_hash = hashlib.sha256(raw_secret.encode()).hexdigest()

    from portal.routers.oauth import VALID_SCOPES

    client = OAuthClient(
        developer_account_id=account.id,
        client_id=raw_client_id,
        client_secret_hash=secret_hash,
        name=app_name,
        redirect_uris=list(uris),
        scopes_requested=list(VALID_SCOPES.keys()),
    )
    db.add(client)
    await db.flush()

    return await render_dashboard(request, user, db, account, dashboard_csrf, new_client=client, new_secret=raw_secret)


@router.post("/api/developer/clients/{client_id}/rotate-secret")
async def rotate_oauth_client_secret(
    client_id: str,
    request: Request,
    csrf_token: str = Form(...),
    expected_secret_fingerprint: str | None = Form(None),
    dashboard_csrf: str | None = Cookie(None),
    user: dict = Depends(require_user),
    db: AsyncSession = Depends(get_db_session),
):
    if not verify_same_origin(request):
        raise HTTPException(status_code=403, detail="Cross-origin request rejected")
    if not dashboard_csrf or not secrets.compare_digest(csrf_token, dashboard_csrf):
        raise HTTPException(status_code=403, detail="Invalid CSRF token")

    result = await db.execute(select(DeveloperAccount).where(DeveloperAccount.user_id == int(user["sub"])))
    account = result.scalars().first()

    if not account or account.status != "approved":
        return RedirectResponse(url="/developer", status_code=status.HTTP_303_SEE_OTHER)

    client_result = await db.execute(
        select(OAuthClient).where(OAuthClient.client_id == client_id, OAuthClient.developer_account_id == account.id)
    )
    client = client_result.scalars().first()
    if not client:
        raise HTTPException(status_code=404, detail="OAuth client not found")

    if not client.is_confidential:
        raise HTTPException(status_code=400, detail="Public clients do not have a client secret")

    if expected_secret_fingerprint is not None and not secrets.compare_digest(
        expected_secret_fingerprint, _secret_fingerprint(client.client_secret_hash)
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Client secret rotation conflict. The secret was modified concurrently. Please refresh the page and try again.",
        )

    expected_old_hash = client.client_secret_hash
    raw_secret = f"secret_{secrets.token_urlsafe(32)}"
    new_secret_hash = hashlib.sha256(raw_secret.encode()).hexdigest()

    # Optimistic concurrency / CAS update to prevent overlapping rotations from overwriting newer secret
    update_result = await db.execute(
        update(OAuthClient)
        .where(
            OAuthClient.id == client.id,
            OAuthClient.client_secret_hash == expected_old_hash,
        )
        .values(client_secret_hash=new_secret_hash)
    )
    if update_result.rowcount != 1:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Client secret rotation conflict. The secret was modified concurrently. Please refresh the page and try again.",
        )

    audit = OAuthAuditLog(
        client_id=client.id,
        action="client.secret_rotated",
        request_path=f"/api/developer/clients/{client_id}/rotate-secret",
        status_code=status.HTTP_303_SEE_OTHER,
    )
    db.add(audit)
    await db.commit()

    now = time.time()
    existing_secrets: dict[str, dict[str, object]] = {}
    if existing_cookie := request.cookies.get("dev_flash_secret"):
        try:
            decrypted = _get_flash_fernet().decrypt(existing_cookie.encode("utf-8"), ttl=_FLASH_COOKIE_TTL_SECONDS)
            parsed = json.loads(decrypted.decode("utf-8"))
            if parsed.get("user_id") == int(user["sub"]) and isinstance(parsed.get("secrets"), dict):
                for cid, entry in parsed["secrets"].items():
                    if not isinstance(cid, str) or not isinstance(entry, dict):
                        continue
                    secret_val = entry.get("secret")
                    issued_at = entry.get("issued_at")
                    if (
                        isinstance(secret_val, str)
                        and isinstance(issued_at, (int, float))
                        and now - issued_at <= _FLASH_COOKIE_TTL_SECONDS
                    ):
                        existing_secrets[cid] = {"secret": secret_val, "issued_at": float(issued_at)}
        except (InvalidToken, ValueError, json.JSONDecodeError):
            logger.debug("Failed to decrypt existing dev_flash_secret cookie")
    existing_secrets[client.client_id] = {"secret": raw_secret, "issued_at": now}

    # Post-Redirect-Get: deliver one-time flash secret through an encrypted short-lived cookie
    flash_payload = json.dumps(
        {
            "user_id": int(user["sub"]),
            "latest_client_id": client.client_id,
            "secrets": existing_secrets,
        }
    )
    encrypted_flash = _get_flash_fernet().encrypt(flash_payload.encode("utf-8")).decode("utf-8")

    response = RedirectResponse(url="/developer", status_code=status.HTTP_303_SEE_OTHER)
    response.headers["Cache-Control"] = "no-store"
    response.set_cookie(
        "dev_flash_secret",
        encrypted_flash,
        max_age=_FLASH_COOKIE_TTL_SECONDS,
        httponly=True,
        secure=is_cookie_secure(request),
        samesite="lax",
        path="/",
    )
    return response


@router.post("/api/developer/clients/{client_id}/delete")
async def delete_oauth_client(
    client_id: str,
    csrf_token: str = Form(...),
    dashboard_csrf: str | None = Cookie(None),
    user: dict = Depends(require_user),
    db: AsyncSession = Depends(get_db_session),
):
    if not dashboard_csrf or not secrets.compare_digest(csrf_token, dashboard_csrf):
        raise HTTPException(status_code=403, detail="Invalid CSRF token")

    result = await db.execute(select(DeveloperAccount).where(DeveloperAccount.user_id == int(user["sub"])))
    account = result.scalars().first()

    if not account or account.status != "approved":
        return RedirectResponse(url="/developer", status_code=status.HTTP_303_SEE_OTHER)

    client_result = await db.execute(
        select(OAuthClient).where(OAuthClient.client_id == client_id, OAuthClient.developer_account_id == account.id)
    )
    client = client_result.scalars().first()
    if client:
        # Audit log
        audit = OAuthAuditLog(
            client_id=client.id,
            action="client.deleted",
            request_path=f"/api/developer/clients/{client_id}/delete",
            status_code=status.HTTP_303_SEE_OTHER,
        )
        db.add(audit)
        await db.delete(client)
        await db.flush()

    return RedirectResponse(url="/developer", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/api/developer/webhooks/{webhook_id}/delete")
async def delete_webhook_subscription(
    webhook_id: int,
    csrf_token: str = Form(...),
    dashboard_csrf: str | None = Cookie(None),
    user: dict = Depends(require_user),
    db: AsyncSession = Depends(get_db_session),
):
    if not dashboard_csrf or not secrets.compare_digest(csrf_token, dashboard_csrf):
        raise HTTPException(status_code=403, detail="Invalid CSRF token")

    result = await db.execute(select(DeveloperAccount).where(DeveloperAccount.user_id == int(user["sub"])))
    account = result.scalars().first()

    if not account or account.status != "approved":
        return RedirectResponse(url="/developer", status_code=status.HTTP_303_SEE_OTHER)

    webhook_result = await db.execute(
        select(WebhookSubscription).where(
            WebhookSubscription.id == webhook_id, WebhookSubscription.developer_account_id == account.id
        )
    )
    webhook = webhook_result.scalars().first()
    if webhook:
        # Audit log (no client_id since it's a developer-level dashboard deletion)
        audit = OAuthAuditLog(
            client_id=None,
            action="webhook.deleted",
            request_path=f"/api/developer/webhooks/{webhook_id}/delete",
            status_code=status.HTTP_303_SEE_OTHER,
        )
        db.add(audit)
        await db.delete(webhook)
        await db.flush()

    return RedirectResponse(url="/developer", status_code=status.HTTP_303_SEE_OTHER)
