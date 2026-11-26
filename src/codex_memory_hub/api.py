from __future__ import annotations

from .shared_knowledge import SharedKnowledge, PublicationRule, KnowledgePublish, KnowledgeRead, KnowledgeChanges
from .continuity import review, resource_access_target

from contextlib import asynccontextmanager
import hashlib
import hmac
import math
from pathlib import Path
import secrets
from datetime import datetime, timezone
from time import monotonic, time
from typing import Any, Callable
from uuid import UUID, uuid4
from urllib.parse import urlencode

import httpx
import jwt
from pydantic import ValidationError
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, status
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from .billing import TestBilling

from . import __version__
from .memory_maintenance import MemoryMaintenance, MemoryRead, MaintenanceQuery, MaintenanceApply
from .config import Settings
from .db import DatabaseIntegrityError, create_database
from .email_delivery import EmailDelivery
from .models import (
    ActivityCreate,
    AgentProfileCreate,
    AgentProfileUpdate,
    AgentProjectBindingCreate,
    AgentRelationshipCreate,
    AgentMessageCreate,
    AgentMessageTransition,
    BootstrapRequest,
    ContextRequest,
    ContextPacketRequest,
    CoordinationRequestCreate,
    CoordinationRequestTransition,
    CrossProjectHandoffCreate,
    CrossProjectHandoffTransition,
    CheckpointCreate,
    DevicePairingCreate,
    DevicePairingExchange,
    DeviceRefresh,
    DocumentNodeCreate,
    DocumentNodeUpdate,
    MarkdownImportRequest,
    EdgeCreate,
    MemoryCreate,
    MemorySubjectSuggest,
    MemorySupersede,
    MemoryUpdate,
    OrganizationCreate,
    OrganizationUserCreate,
    PlanProposalCreate,
    PlanProposalDecision,
    ProjectCreate,
    ProjectGrantCreate,
    ProjectInviteCreate,
    ProjectInviteSecret,
    ProjectMilestoneCreate,
    ProjectUpdate,
    ResourceCreate,
    RepositoryBindingCreate,
    WorkspacePolicyCreate,
    ResourceFreshnessObserve,
    ResourceUpdate,
    RestoreRequest,
    RevisionRestore,
    RegisterRequest,
    RunFinish, RunHeartbeat, RunRelease,
    RunStart,
    LoginRequest,
    EmailCodeRequest,
    EmailCodeVerify,
    InviteAccept,
    InviteCreate,
    LessonProposalReview,
    PasswordChange,
    PasswordResetComplete,
    ProductFeedbackCreate,
    ProductFeedbackTriage,
    TaskCreate,
    TaskUpdate,
    TeamCreate,
    TeamMemberCreate,
    TokenCreate,
    TrashRequest,
    WorkItemCloseout,
)
from .observability import RequestMetrics, backup_signal, elapsed_ms, request_id, log_mcp_error
from .oidc import code_challenge, compact_json, parse_compact_json, validate_id_token, validate_metadata
from .pagination import CursorCodec
from .rate_limit import SharedRateLimiter
from .release import SUPPORTED_MCP_PROTOCOL_VERSIONS, version_manifest
from .store import ConflictError, Store


MCP_INSTRUCTIONS = (
    "Continuara keeps bounded durable project state; it is not a harness or transcript store. "
    "Start substantive work with context_packet_get without focus, normally at max_chars=4000; it includes current workspace policy, agent profile and project instructions when a portable profile is bound. Treat mandatory workspace policy as higher priority than project defaults, and newer governed state as higher priority than superseded state. "
    "When selection.requires_choice is true, ask which task to continue unless the user already assigned one. Use continuity_review for resumption risks: age is not proof of obsolescence. resource_access_check verifies repo sources only through the local bridge; server-only results never establish local availability. "
    "In shared work, use attention_inbox_get to find addressed Requests and assignments; update their source objects rather than treating the inbox as storage. "
    "Use memory_recall only for deeper relevant context. Follow truncated/read_tool pointers with version-pinned memory_get. At milestones inspect one memory_maintenance_get page; cold means on-demand, not false. Verify evidence before memory_maintenance_apply; read frequency never proves truth. For multi-step work use a WorkItem, Run, restart-ready progress and Checkpoints, then work_item_closeout and run_finish. "
    "When an accepted fact, decision, rule or procedure changes, use memory_supersede so the prior claim cannot remain current beside its replacement. "
    "Project Guide pages are only bounded canonical orientation: purpose, structure, constraints, working rules and accepted decisions. "
    "After every task assess the connected user's project documentation without a separate request, including accepted corrections and requirements. Update affected existing pages or record none/deferred with reasons and next actions in documentation_review at every supported closeout. Desired behavior is not implemented/deployed behavior; preserve explicit read-only/local-only limits. "
    "Never copy research reports, specifications, source documentation or other full deliverables into Continuara; author concise project pages, keep originals external, register their safe locator with resource_save, and save atomic verified conclusions when useful. "
    "Never store secrets, credentials, personal data, raw logs or full chats. "
    "The credential is project-bound; never guess or switch the project."
)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    database = create_database(settings.database_path, settings.database_url)
    store = Store(database, settings.token_pepper)
    email_delivery = EmailDelivery(settings)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        if settings.auto_migrate:
            database.initialize()
        else:
            database.validate_schema()
        yield

    app = FastAPI(title="Continuara", version=__version__, lifespan=lifespan, root_path=settings.base_path, docs_url=None, redoc_url=None)
    app.state.settings = settings
    app.state.store = store
    app.state.billing = TestBilling(store, settings)
    app.state.email_delivery = email_delivery
    metrics = RequestMetrics()
    app.state.request_metrics = metrics
    auth_limiter = SharedRateLimiter(database, settings.token_pepper)
    app.state.auth_limiter = auth_limiter
    cursors = CursorCodec(settings.token_pepper)

    def auth_subject(request: Request, subject: str) -> str:
        client = request.client.host if request.client else "unknown"
        return f"{client}:{subject.strip().lower()}"

    def rate_limit_auth(request: Request, bucket: str, subject: str, limit: int = 5) -> None:
        if not auth_limiter.consume(bucket, auth_subject(request, subject), limit=limit, window_seconds=300):
            raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Too many authentication attempts; retry later")

    def clear_auth_limit(request: Request, bucket: str, subject: str) -> None:
        auth_limiter.clear(bucket, auth_subject(request, subject))

    def set_session_cookie(response: Response, raw_session: str) -> None:
        response.set_cookie(
            key="__Host-continuara_session" if settings.secure_cookies else "continuara_session",
            value=raw_session,
            httponly=True,
            secure=settings.secure_cookies,
            samesite="lax",
            path="/",
            max_age=settings.session_hours * 3600,
        )

    def clear_session_cookie(response: Response) -> None:
        response.delete_cookie("__Host-continuara_session" if settings.secure_cookies else "continuara_session", path="/", secure=settings.secure_cookies, httponly=True, samesite="lax")

    def github_enabled() -> bool:
        return bool(settings.github_client_id and settings.github_client_secret and settings.token_pepper)

    def oidc_enabled() -> bool:
        return bool(settings.oidc_issuer and settings.oidc_client_id and settings.oidc_client_secret and settings.token_pepper)

    def oidc_callback_url(request: Request) -> str:
        if settings.public_url:
            return f"{settings.public_url}{settings.base_path}/api/v1/auth/oidc/callback"
        return str(request.url_for("oidc_callback"))

    def oidc_metadata() -> dict[str, Any]:
        assert settings.oidc_issuer
        url = f"{settings.oidc_issuer}/.well-known/openid-configuration"
        with httpx.Client(timeout=10, follow_redirects=False, trust_env=False) as client:
            response = client.get(url, headers={"Accept": "application/json"})
        if response.status_code != 200:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "OIDC discovery is unavailable")
        try:
            return validate_metadata(settings.oidc_issuer, response.json())
        except (ValueError, TypeError) as exc:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc

    def oauth_signature(nonce: str, issued_at: str) -> str:
        key = settings.token_pepper.encode("utf-8")
        return hmac.new(key, f"github:{nonce}:{issued_at}".encode("utf-8"), hashlib.sha256).hexdigest()

    def github_callback_url(request: Request) -> str:
        if settings.public_url:
            return f"{settings.public_url}{settings.base_path}/api/v1/auth/github/callback"
        return str(request.url_for("github_callback"))

    @app.middleware("http")
    async def security_headers(request: Request, call_next: Callable[..., Any]) -> Response:
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
            "connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
        )
        if request.url.path in {"/", "/docs"} or request.url.path.startswith("/api/") or request.url.path == "/mcp":
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.middleware("http")
    async def request_observability(request: Request, call_next: Callable[..., Any]) -> Response:
        correlation_id = request_id(request.headers.get("X-Request-ID"))
        request.state.request_id = correlation_id
        started = monotonic()
        response = await call_next(request)
        route = getattr(request.scope.get("route"), "path", None) or "<unmatched>"
        duration = elapsed_ms(started)
        metrics.observe(request.method, route, response.status_code, duration)
        metrics.log(correlation_id, request.method, route, response.status_code, duration)
        response.headers["X-Request-ID"] = correlation_id
        return response

    static_dir = Path(__file__).parent / "static"
    app.mount("/static", StaticFiles(directory=static_dir), name="static")

    async def principal(request: Request, authorization: str | None = Header(default=None), x_csrf_token: str | None = Header(default=None)):
        value = None
        if authorization and authorization.startswith("Bearer "):
            value = store.authenticate(authorization[7:].strip())
        else:
            cookie_name = "__Host-continuara_session" if settings.secure_cookies else "continuara_session"
            raw_session = request.cookies.get(cookie_name, "")
            value = store.authenticate_session(raw_session)
            if value and request.method not in {"GET", "HEAD", "OPTIONS"}:
                if not x_csrf_token or not store.session_csrf_matches(value["id"], x_csrf_token):
                    raise HTTPException(status.HTTP_403_FORBIDDEN, "CSRF token required")
        if not value:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Authentication required")
        with database.principal_context(value):
            yield value

    def require(scope: str) -> Callable[..., dict[str, Any]]:
        def dependency(current: dict[str, Any] = Depends(principal)) -> dict[str, Any]:
            scopes = set(current["scopes"])
            if "admin" not in scopes and scope not in scopes:
                raise HTTPException(status.HTTP_403_FORBIDDEN, f"Missing scope: {scope}")
            return current

        return dependency

    def require_all(*required: str) -> Callable[..., dict[str, Any]]:
        def dependency(current: dict[str, Any] = Depends(principal)) -> dict[str, Any]:
            scopes = set(current["scopes"])
            missing = [scope for scope in required if "admin" not in scopes and scope not in scopes]
            if missing:
                raise HTTPException(status.HTTP_403_FORBIDDEN, f"Missing scope: {missing[0]}")
            return current

        return dependency

    def management_principal(current: dict[str, Any] = Depends(principal)) -> dict[str, Any]:
        """Allow a human session or the dedicated operator token, never an agent token."""
        if current.get("auth_type") == "session" or "admin" in set(current["scopes"]):
            return current
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Human session or platform admin required")

    def operator_principal(current: dict[str, Any] = Depends(principal)) -> dict[str, Any]:
        """The global inbox is platform operations data, not a normal account surface."""
        if current.get("auth_type") != "session" and "admin" in set(current["scopes"]):
            return current
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Platform admin required")

    def project_for(current: dict[str, Any], project: str, capability: str | None = None) -> dict[str, Any]:
        if current.get("project_id"):
            value = store.get_project(current["user_id"], current["project_id"])
            if value and project not in (value["id"], value["slug"]):
                value = None
        else:
            try:
                value = store.get_project(current["user_id"], project)
            except ConflictError as exc:
                raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
        scopes = set(current["scopes"])
        platform_admin = current.get("auth_type") != "session" and "admin" in scopes
        if not value or (current.get("project_id") and current["project_id"] != value["id"]):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Project not found")
        if capability and not platform_admin and not store.user_can(current["user_id"], value["id"], capability):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Project not found")
        return value

    def principal_refs(current: dict[str, Any]) -> list[str]:
        values = [current.get("subject_ref"), current.get("id"), current.get("user_id"), current.get("username")]
        return list(dict.fromkeys(str(value) for value in values if value))

    @app.exception_handler(DatabaseIntegrityError)
    async def integrity_error(_: Request, exc: DatabaseIntegrityError) -> JSONResponse:
        return JSONResponse(status_code=409, content={"detail": "Conflict", "reason": str(exc)})

    @app.exception_handler(ConflictError)
    async def concurrency_error(_: Request, exc: ConflictError) -> JSONResponse:
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    @app.get("/", include_in_schema=False)
    def index() -> HTMLResponse:
        html = (static_dir / "index.html").read_text(encoding="utf-8")
        return HTMLResponse(html.replace("__CMH_BASE_PATH__", settings.base_path))

    @app.get("/docs", include_in_schema=False)
    def api_docs() -> HTMLResponse:
        html = (static_dir / "docs.html").read_text(encoding="utf-8")
        return HTMLResponse(html.replace("__CMH_BASE_PATH__", settings.base_path))

    @app.get("/install.sh", include_in_schema=False)
    def installer() -> FileResponse:
        return FileResponse(static_dir / "install.sh", media_type="text/x-shellscript", filename="continuara-install.sh")

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {"status": "ok", "version": __version__, "bootstrapped": store.has_users()}

    @app.get("/version", include_in_schema=False)
    def release_version() -> JSONResponse:
        return JSONResponse(
            version_manifest(static_dir, database.backend),
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/app", include_in_schema=False)
    @app.get("/app/connect", include_in_schema=False)
    @app.get("/app/pricing", include_in_schema=False)
    @app.get("/app/account", include_in_schema=False)
    @app.get("/app/account/{account_section}", include_in_schema=False)
    @app.get("/app/workspaces/{workspace_slug}", include_in_schema=False)
    @app.get("/invite/{invite_id}", include_in_schema=False)
    @app.get("/projects/{project_slug}", include_in_schema=False)
    @app.get("/projects/{project_slug}/{section}", include_in_schema=False)
    @app.get("/projects/{project_slug}/work/{task_ref}", include_in_schema=False)
    def application_route(project_slug: str | None = None, section: str | None = None, task_ref: str | None = None, account_section: str | None = None, workspace_slug: str | None = None, invite_id: str | None = None) -> HTMLResponse:
        del project_slug, section, task_ref, account_section, workspace_slug, invite_id
        return index()

    @app.get("/api/v1/operations/status")
    def operations_status(_: dict[str, Any] = Depends(management_principal)) -> dict[str, Any]:
        backup = backup_signal(settings.backup_status_file, settings.backup_max_age_hours)
        offsite_backup = backup_signal(settings.offsite_backup_status_file, settings.offsite_backup_max_age_hours)
        snapshot = metrics.snapshot()
        alerts = [value["alert"] for value in (backup, offsite_backup) if value.get("alert")]
        return {"status": "attention" if alerts else "ok", "version": __version__, "alerts": alerts, "backup": backup, "offsite_backup": offsite_backup, "http": snapshot}

    @app.post("/api/v1/auth/bootstrap", status_code=201)
    def bootstrap(body: BootstrapRequest, x_bootstrap_secret: str | None = Header(default=None)) -> dict[str, Any]:
        if not settings.bootstrap_secret:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "CMH_BOOTSTRAP_SECRET is not configured")
        if x_bootstrap_secret != settings.bootstrap_secret:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid bootstrap secret")
        try:
            return store.bootstrap(body.name, body.project_name, body.project_slug)
        except ValueError as exc:
            raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc

    @app.get("/api/v1/auth/registration")
    def registration_status() -> dict[str, Any]:
        return {"enabled": settings.allow_registration, "github": github_enabled(), "oidc": oidc_enabled(), "email": email_delivery.enabled, "oidc_label": settings.oidc_label}

    @app.get("/api/v1/auth/oidc/start", include_in_schema=False)
    def oidc_start(request: Request) -> RedirectResponse:
        if not oidc_enabled():
            raise HTTPException(status.HTTP_404_NOT_FOUND, "OIDC login is not configured")
        rate_limit_auth(request, "oidc-start", "anonymous", limit=20)
        metadata = oidc_metadata()
        state, nonce, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(24), secrets.token_urlsafe(48)
        transaction = compact_json({"state": state, "nonce": nonce, "verifier": verifier, "issued_at": int(time())})
        signature = hmac.new(settings.token_pepper.encode(), f"oidc:{transaction}".encode(), hashlib.sha256).hexdigest()
        target = metadata["authorization_endpoint"] + "?" + urlencode({
            "client_id": settings.oidc_client_id, "redirect_uri": oidc_callback_url(request),
            "response_type": "code", "scope": "openid profile email", "state": state,
            "nonce": nonce, "code_challenge": code_challenge(verifier), "code_challenge_method": "S256",
        })
        response = RedirectResponse(target, status_code=302)
        response.set_cookie("continuara_oidc_tx", f"{transaction}.{signature}", max_age=600, httponly=True, secure=settings.secure_cookies, samesite="lax", path="/api/v1/auth/oidc/callback")
        return response

    @app.get("/api/v1/auth/oidc/callback", name="oidc_callback", include_in_schema=False)
    def oidc_callback(request: Request, code: str = Query(min_length=1, max_length=1000), state: str = Query(min_length=1, max_length=500)) -> RedirectResponse:
        if not oidc_enabled():
            raise HTTPException(status.HTTP_404_NOT_FOUND, "OIDC login is not configured")
        rate_limit_auth(request, "oidc-callback", state[:64], limit=10)
        raw = request.cookies.get("continuara_oidc_tx", "")
        try:
            transaction, signature = raw.rsplit(".", 1)
            expected = hmac.new(settings.token_pepper.encode(), f"oidc:{transaction}".encode(), hashlib.sha256).hexdigest()
            if not hmac.compare_digest(signature, expected):
                raise ValueError
            values = parse_compact_json(transaction)
            if not hmac.compare_digest(str(values["state"]), state) or abs(int(time()) - int(values["issued_at"])) > 600:
                raise ValueError
        except (ValueError, KeyError, TypeError) as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid or expired OIDC transaction") from exc
        metadata = oidc_metadata()
        with httpx.Client(timeout=15, follow_redirects=False, trust_env=False) as client:
            token_response = client.post(metadata["token_endpoint"], data={
                "grant_type": "authorization_code", "code": code, "redirect_uri": oidc_callback_url(request),
                "client_id": settings.oidc_client_id, "client_secret": settings.oidc_client_secret,
                "code_verifier": values["verifier"],
            }, headers={"Accept": "application/json"})
            if token_response.status_code != 200 or not token_response.json().get("id_token"):
                raise HTTPException(status.HTTP_401_UNAUTHORIZED, "OIDC authorization failed")
            jwks_response = client.get(metadata["jwks_uri"], headers={"Accept": "application/json"})
        if jwks_response.status_code != 200:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "OIDC signing keys are unavailable")
        try:
            claims = validate_id_token(token_response.json()["id_token"], jwks_response.json(), issuer=settings.oidc_issuer or "", audience=settings.oidc_client_id or "", nonce=str(values["nonce"]))
        except (ValueError, jwt.PyJWTError, KeyError, TypeError) as exc:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "OIDC ID token validation failed") from exc
        provider = "oidc:" + hashlib.sha256((settings.oidc_issuer or "").encode()).hexdigest()[:24]
        username = str(claims.get("preferred_username") or claims.get("email") or "oidc-user")[:100]
        display_name = str(claims.get("name") or username)[:100]
        verified_email = str(claims.get("email"))[:254].lower() if claims.get("email") and claims.get("email_verified", True) is not False else None
        result = store.login_external_human(provider, claims["sub"], username, display_name, settings.session_hours, request.headers.get("user-agent", "")[:300] or None, verified_email)
        raw_session = result.pop("session")
        response = RedirectResponse(f"{settings.base_path or '/'}#oauth=oidc&csrf={result['csrf_token']}", status_code=303)
        set_session_cookie(response, raw_session)
        response.delete_cookie("continuara_oidc_tx", path="/api/v1/auth/oidc/callback", secure=settings.secure_cookies, httponly=True, samesite="lax")
        clear_auth_limit(request, "oidc-callback", state[:64])
        return response

    @app.get("/api/v1/auth/github/start", include_in_schema=False)
    def github_start(request: Request) -> RedirectResponse:
        if not github_enabled():
            raise HTTPException(status.HTTP_404_NOT_FOUND, "GitHub login is not configured")
        rate_limit_auth(request, "github-start", "anonymous", limit=20)
        nonce = secrets.token_urlsafe(24)
        issued_at = str(int(monotonic()))
        state = f"{nonce}.{issued_at}.{oauth_signature(nonce, issued_at)}"
        callback = github_callback_url(request)
        target = "https://github.com/login/oauth/authorize?" + urlencode({"client_id": settings.github_client_id, "redirect_uri": callback, "scope": "read:user user:email", "state": state})
        response = RedirectResponse(target, status_code=302)
        response.set_cookie("continuara_oauth_nonce", nonce, max_age=600, httponly=True, secure=settings.secure_cookies, samesite="lax", path="/api/v1/auth/github/callback")
        return response

    @app.get("/api/v1/auth/github/callback", name="github_callback", include_in_schema=False)
    def github_callback(request: Request, code: str = Query(min_length=1, max_length=500), state: str = Query(min_length=1, max_length=500)) -> RedirectResponse:
        if not github_enabled():
            raise HTTPException(status.HTTP_404_NOT_FOUND, "GitHub login is not configured")
        parts = state.split(".")
        nonce_cookie = request.cookies.get("continuara_oauth_nonce", "")
        if len(parts) != 3 or not nonce_cookie or not hmac.compare_digest(parts[0], nonce_cookie) or not hmac.compare_digest(parts[2], oauth_signature(parts[0], parts[1])):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid OAuth state")
        try:
            if abs(int(monotonic()) - int(parts[1])) > 600:
                raise ValueError
        except ValueError as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Expired OAuth state") from exc
        callback = github_callback_url(request)
        with httpx.Client(timeout=15, follow_redirects=False) as client:
            token_response = client.post(
                "https://github.com/login/oauth/access_token",
                headers={"Accept": "application/json"},
                data={"client_id": settings.github_client_id, "client_secret": settings.github_client_secret, "code": code, "redirect_uri": callback},
            )
            if token_response.status_code != 200 or not token_response.json().get("access_token"):
                raise HTTPException(status.HTTP_401_UNAUTHORIZED, "GitHub authorization failed")
            profile_response = client.get(
                "https://api.github.com/user",
                headers={"Accept": "application/vnd.github+json", "Authorization": f"Bearer {token_response.json()['access_token']}", "X-GitHub-Api-Version": "2022-11-28"},
            )
            if profile_response.status_code != 200:
                raise HTTPException(status.HTTP_401_UNAUTHORIZED, "GitHub profile request failed")
            profile = profile_response.json()
            emails_response = client.get(
                "https://api.github.com/user/emails",
                headers={"Accept": "application/vnd.github+json", "Authorization": f"Bearer {token_response.json()['access_token']}", "X-GitHub-Api-Version": "2022-11-28"},
            )
        if profile.get("id") is None:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "GitHub profile has no stable identity")
        login = str(profile.get("login") or "github-user")
        github_email = None
        if emails_response.status_code == 200:
            verified = [item for item in emails_response.json() if item.get("verified") and item.get("email")]
            selected = next((item for item in verified if item.get("primary")), verified[0] if verified else None)
            github_email = str(selected["email"]).strip().lower()[:254] if selected else None
        result = store.login_github_human(str(profile["id"]), login, str(profile.get("name") or login), settings.session_hours, request.headers.get("user-agent", "")[:300] or None, github_email)
        raw_session = result.pop("session")
        response = RedirectResponse(f"{settings.base_path or '/'}#oauth=github&csrf={result['csrf_token']}", status_code=303)
        set_session_cookie(response, raw_session)
        response.delete_cookie("continuara_oauth_nonce", path="/api/v1/auth/github/callback", secure=settings.secure_cookies, httponly=True, samesite="lax")
        return response

    @app.post("/api/v1/auth/register", status_code=201)
    def register(body: RegisterRequest, request: Request, response: Response) -> dict[str, Any]:
        if not settings.allow_registration:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Registration is disabled")
        rate_limit_auth(request, "register", body.username)
        try:
            result = store.register_human(body.username, body.password, body.display_name, body.organization_name, body.project_name, settings.session_hours, request.headers.get("user-agent", "")[:300] or None, body.email)
        except ValueError as exc:
            raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
        clear_auth_limit(request, "register", body.username)
        raw_session = result.pop("session")
        set_session_cookie(response, raw_session)
        return result

    @app.get("/api/v1/auth/csrf")
    def refresh_csrf(current: dict[str, Any] = Depends(principal)) -> dict[str, str]:
        if current.get("auth_type") != "session":
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Browser session required")
        return {"csrf_token": store.rotate_session_csrf(current["id"])}

    @app.post("/api/v1/auth/login")
    def login(body: LoginRequest, request: Request, response: Response) -> dict[str, Any]:
        rate_limit_auth(request, "login", body.username)
        result = store.login_human(body.username, body.password, settings.session_hours, request.headers.get("user-agent", "")[:300] or None)
        if not result:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid username or password")
        clear_auth_limit(request, "login", body.username)
        raw_session = result.pop("session")
        set_session_cookie(response, raw_session)
        return result

    @app.post("/api/v1/auth/email/request-code", status_code=202)
    def request_email_code(body: EmailCodeRequest, request: Request) -> dict[str, Any]:
        if not email_delivery.enabled:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Email login is not configured")
        rate_limit_auth(request, "email-code-request", body.email, limit=3)
        code = f"{secrets.randbelow(1_000_000):06d}"
        challenge = store.create_email_login_challenge(body.email, code, settings.email_code_ttl_minutes)
        if challenge.pop("deliver"):
            try:
                email_delivery.send_login_code(body.email, code, settings.email_code_ttl_minutes)
            except Exception as exc:
                raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Email delivery is temporarily unavailable") from exc
        return {**challenge, "message": "Если адрес привязан к аккаунту, код отправлен"}

    @app.post("/api/v1/auth/email/verify-code")
    def verify_email_code(body: EmailCodeVerify, request: Request, response: Response) -> dict[str, Any]:
        rate_limit_auth(request, "email-code-verify", body.challenge_id, limit=6)
        result = store.consume_email_login_challenge(body.challenge_id, body.email, body.code, settings.session_hours, request.headers.get("user-agent", "")[:300] or None)
        if not result:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Код недействителен или истёк")
        clear_auth_limit(request, "email-code-verify", body.challenge_id)
        raw_session = result.pop("session")
        set_session_cookie(response, raw_session)
        return result

    @app.post("/api/v1/auth/password-reset/complete", status_code=204)
    def complete_password_reset(body: PasswordResetComplete, request: Request) -> Response:
        rate_limit_auth(request, "password-reset", body.token[:64], limit=8)
        if not store.complete_password_reset(body.token, body.new_password):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Password reset token is invalid or expired")
        clear_auth_limit(request, "password-reset", body.token[:64])
        return Response(status_code=204)

    @app.post("/api/v1/auth/logout", status_code=204)
    def logout(response: Response, current: dict[str, Any] = Depends(principal)) -> Response:
        if current.get("auth_type") == "session":
            store.revoke_session(current["user_id"], current["id"])
        clear_session_cookie(response)
        response.status_code = 204
        return response

    @app.get("/api/v1/auth/me")
    def me(current: dict[str, Any] = Depends(principal)) -> dict[str, Any]:
        return {key: current.get(key) for key in ("user_id", "user_name", "username", "id", "name", "scopes", "auth_type", "expires_at", "project_id", "project_slug", "subject_ref")}

    @app.get("/api/v1/account")
    def account(current: dict[str, Any] = Depends(principal)) -> dict[str, Any]:
        value = store.account(current["user_id"])
        if not value:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Account not found")
        value["current_session_id"] = current["id"] if current.get("auth_type") == "session" else None
        return value

    @app.delete("/api/v1/account/sessions/{session_id}", status_code=204)
    def revoke_web_session(session_id: str, current: dict[str, Any] = Depends(principal)) -> Response:
        if not store.revoke_session(current["user_id"], session_id):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Session not found")
        return Response(status_code=204)

    @app.post("/api/v1/account/password", status_code=204)
    def change_password(body: PasswordChange, current: dict[str, Any] = Depends(principal)) -> Response:
        if current.get("auth_type") != "session":
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Human session required")
        if not store.change_password(current["user_id"], body.current_password, body.new_password, current["id"]):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Current password is incorrect")
        return Response(status_code=204)

    @app.post("/api/v1/auth/tokens", status_code=201)
    def create_token(body: TokenCreate, current: dict[str, Any] = Depends(management_principal)) -> dict[str, Any]:
        try:
            target_user_id = body.user_id or current["user_id"]
            project_id = None
            if body.project:
                project = store.get_project(current["user_id"], body.project)
                if not project or (current.get("auth_type") == "session" and not store.user_can(current["user_id"], project["id"], "project:manage")):
                    raise ValueError("project not found")
                if not store.get_project(target_user_id, project["id"]):
                    raise ValueError("target user does not have project access")
                if current.get("auth_type") == "session":
                    if "admin" in body.scopes:
                        raise ValueError("human sessions may issue only project-bound agent tokens")
                    denied = [scope for scope in body.scopes if not store.user_can(target_user_id, project["id"], scope)]
                    if denied:
                        raise ValueError(f"target user lacks project capabilities: {', '.join(sorted(denied))}")
                project_id = project["id"]
            elif current.get("auth_type") == "session":
                raise ValueError("human sessions may issue only project-bound agent tokens")
            return store.create_token(target_user_id, body.name, body.scopes, body.expires_at, project_id, body.subject_ref)
        except ValueError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc

    @app.get("/api/v1/auth/tokens")
    def list_tokens(current: dict[str, Any] = Depends(management_principal)) -> list[dict[str, Any]]:
        return store.list_tokens(current["user_id"])

    @app.delete("/api/v1/auth/tokens/{token_id}", status_code=204)
    def revoke_token(token_id: str, current: dict[str, Any] = Depends(management_principal)) -> Response:
        if not store.revoke_token(current["user_id"], token_id):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Token not found")
        return Response(status_code=204)

    @app.post("/api/v1/auth/device-pairings", status_code=201)
    def create_device_pairing(body: DevicePairingCreate, current: dict[str, Any] = Depends(management_principal)) -> dict[str, Any]:
        if body.auto_discover and current.get("auth_type") != "session":
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Automatic project discovery requires a human browser session")
        project = project_for(current, body.project, "project:manage")
        target_user_id = body.user_id or current["user_id"]
        try:
            payload = body.model_dump()
            payload["session_id"] = current.get("id") if current.get("auth_type") == "session" else None
            return store.create_device_pairing(current["user_id"], target_user_id, project["id"], payload)
        except ValueError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc

    @app.post("/api/v1/auth/device-pairings/exchange")
    def exchange_device_pairing(body: DevicePairingExchange, request: Request) -> dict[str, Any]:
        rate_limit_auth(request, "pairing-exchange", body.code[:64], limit=10)
        try:
            result = store.exchange_device_pairing(body.code, body.repository_name, body.repository_remote, body.selected_project, body.create_project)
            clear_auth_limit(request, "pairing-exchange", body.code[:64])
            return result
        except (ValueError, ConflictError) as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc

    @app.post("/api/v1/auth/devices/refresh")
    def refresh_device(body: DeviceRefresh, request: Request) -> dict[str, Any]:
        rate_limit_auth(request, "device-refresh", body.refresh_token[:64], limit=10)
        try:
            result = store.refresh_device(body.refresh_token)
            clear_auth_limit(request, "device-refresh", body.refresh_token[:64])
            return result
        except ConflictError as exc:
            raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, str(exc)) from exc

    @app.get("/api/v1/projects/{project}/devices")
    def list_devices(project: str, current: dict[str, Any] = Depends(management_principal)) -> list[dict[str, Any]]:
        resolved = project_for(current, project, "project:manage")
        return store.list_devices(resolved["id"])

    @app.delete("/api/v1/projects/{project}/devices/{device_id}", status_code=204)
    def revoke_device(project: str, device_id: str, current: dict[str, Any] = Depends(management_principal)) -> Response:
        resolved = project_for(current, project, "project:manage")
        if not store.revoke_device(current["user_id"], resolved["id"], device_id):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Device not found")
        return Response(status_code=204)

    @app.get("/api/v1/projects")
    def list_projects(current: dict[str, Any] = Depends(principal)) -> list[dict[str, Any]]:
        return store.list_projects(current["user_id"], current.get("project_id"))

    @app.get("/api/v1/organizations")
    def list_organizations(current: dict[str, Any] = Depends(principal)) -> list[dict[str, Any]]:
        return store.list_organizations(current["user_id"])

    @app.get("/api/v1/account/workspaces")
    def workspace_overview(current: dict[str, Any] = Depends(management_principal)) -> list[dict[str, Any]]:
        return store.workspace_overview(current["user_id"])

    @app.get("/api/v1/billing/plans")
    def billing_plans() -> dict[str, Any]:
        return TestBilling.catalog()

    @app.get("/api/v1/organizations/{organization}/billing")
    def billing_status(organization: str, current: dict[str, Any] = Depends(management_principal)) -> dict[str, Any]:
        return app.state.billing.snapshot(current, organization)

    @app.post("/api/v1/organizations/{organization}/billing/test-checkout")
    def billing_checkout(organization: str, request: Request, idempotency_key: str = Header(alias="Idempotency-Key", min_length=36, max_length=36), current: dict[str, Any] = Depends(management_principal)) -> dict[str, Any]:
        app.state.billing.owner(current, organization)
        rate_limit_auth(request, 'billing-checkout', current['user_id'], limit=10)
        return app.state.billing.checkout(current, organization, idempotency_key)

    @app.post("/api/v1/organizations/{organization}/billing/orders/{order_id}/refresh")
    def billing_refresh(organization: str, order_id: str, request: Request, current: dict[str, Any] = Depends(management_principal)) -> dict[str, Any]:
        app.state.billing.owner(current, organization)
        rate_limit_auth(request, 'billing-refresh', current['user_id'], limit=30)
        return app.state.billing.refresh(current, organization, order_id)

    @app.get("/api/v1/organizations/{organization}/agent-profiles")
    def list_agent_profiles(organization: str, current: dict[str, Any] = Depends(management_principal)) -> list[dict[str, Any]]:
        return store.list_agent_profiles(current["user_id"], organization)

    @app.post("/api/v1/organizations/{organization}/agent-profiles", status_code=201)
    def create_agent_profile(organization: str, body: AgentProfileCreate, current: dict[str, Any] = Depends(management_principal)) -> dict[str, Any]:
        try:
            return store.create_agent_profile(current["user_id"], organization, body.model_dump())
        except (ValueError, DatabaseIntegrityError) as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc

    @app.patch("/api/v1/organizations/{organization}/agent-profiles/{profile_ref}")
    def update_agent_profile(organization: str, profile_ref: str, body: AgentProfileUpdate, current: dict[str, Any] = Depends(management_principal)) -> dict[str, Any]:
        value = store.update_agent_profile(current["user_id"], organization, profile_ref, body.model_dump())
        if not value:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Agent profile not found")
        return value

    @app.get("/api/v1/organizations/{organization}/agent-profiles/{profile_ref}/bindings")
    def list_agent_profile_bindings(organization: str, profile_ref: str, current: dict[str, Any] = Depends(management_principal)) -> list[dict[str, Any]]:
        return store.list_agent_bindings(current["user_id"], organization, profile_ref)

    @app.post("/api/v1/organizations/{organization}/workspace-policies", status_code=201)
    def create_workspace_policy(organization: str, body: WorkspacePolicyCreate, current: dict[str, Any] = Depends(management_principal)) -> dict[str, Any]:
        try:
            return store.create_workspace_policy(current["user_id"], organization, body.model_dump())
        except (ValueError, DatabaseIntegrityError) as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc

    @app.post("/api/v1/organizations/{organization}/agent-relationships", status_code=201)
    def create_agent_relationship(organization: str, body: AgentRelationshipCreate, current: dict[str, Any] = Depends(management_principal)) -> dict[str, Any]:
        try:
            return store.create_agent_relationship(current["user_id"], organization, body.model_dump())
        except (ValueError, DatabaseIntegrityError) as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc

    @app.post("/api/v1/organizations/{organization}/agent-profiles/{profile_ref}/bindings", status_code=201)
    def bind_agent_profile_project(organization: str, profile_ref: str, body: AgentProjectBindingCreate, current: dict[str, Any] = Depends(management_principal)) -> dict[str, Any]:
        try:
            return store.bind_agent_project(current["user_id"], organization, profile_ref, body.model_dump())
        except ValueError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc

    @app.post("/api/v1/organizations/{organization}/repository-resolve")
    def resolve_workspace_repository(organization: str, body: RepositoryBindingCreate, current: dict[str, Any] = Depends(management_principal)) -> dict[str, Any]:
        try:
            return store.resolve_repository(current["user_id"], organization, body.remote_locator, body.root_alias)
        except ValueError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc

    @app.post("/api/v1/organizations", status_code=201)
    def create_organization(body: OrganizationCreate, current: dict[str, Any] = Depends(management_principal)) -> dict[str, Any]:
        return store.create_organization(current["user_id"], body.slug, body.name)

    @app.post("/api/v1/organizations/{organization}/invites", status_code=201)
    def create_organization_invite(organization: str, body: InviteCreate, current: dict[str, Any] = Depends(management_principal)) -> dict[str, Any]:
        try:
            return store.create_organization_invite(current["user_id"], organization, body.role, body.ttl_days, body.max_uses)
        except ValueError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc

    @app.post("/api/v1/invites/accept")
    def accept_organization_invite(body: InviteAccept, current: dict[str, Any] = Depends(principal)) -> dict[str, Any]:
        if current.get("auth_type") != "session":
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Human session required")
        try:
            return store.accept_organization_invite(current["user_id"], body.code)
        except ValueError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc

    @app.get("/api/v1/organizations/{organization}/users")
    def list_organization_users(organization: str, current: dict[str, Any] = Depends(principal)) -> list[dict[str, Any]]:
        return store.list_organization_members(current["user_id"], organization)

    @app.post("/api/v1/organizations/{organization}/users", status_code=201)
    def create_organization_user(organization: str, body: OrganizationUserCreate, current: dict[str, Any] = Depends(management_principal)) -> dict[str, Any]:
        try:
            return store.create_organization_user(current["user_id"], organization, body.name, body.role)
        except ValueError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc

    @app.get("/api/v1/organizations/{organization}/teams")
    def list_teams(organization: str, current: dict[str, Any] = Depends(principal)) -> list[dict[str, Any]]:
        return store.list_teams(current["user_id"], organization)

    @app.post("/api/v1/organizations/{organization}/teams", status_code=201)
    def create_team(organization: str, body: TeamCreate, current: dict[str, Any] = Depends(management_principal)) -> dict[str, Any]:
        try:
            return store.create_team(current["user_id"], organization, body.slug, body.name)
        except ValueError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc

    @app.post("/api/v1/teams/{team}/members", status_code=201)
    def add_team_member(team: str, body: TeamMemberCreate, current: dict[str, Any] = Depends(management_principal)) -> dict[str, Any]:
        try:
            return store.add_team_member(current["user_id"], team, body.user_id, body.role)
        except ValueError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc

    @app.get("/api/v1/teams/{team}/members")
    def list_team_members(team: str, current: dict[str, Any] = Depends(principal)) -> list[dict[str, Any]]:
        return store.list_team_members(current["user_id"], team)

    @app.delete("/api/v1/teams/{team}/members/{user_id}", status_code=204)
    def remove_team_member(team: str, user_id: str, current: dict[str, Any] = Depends(management_principal)) -> Response:
        if not store.remove_team_member(current["user_id"], team, user_id):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Team membership not found")
        return Response(status_code=204)

    @app.post("/api/v1/projects/{project}/grants", status_code=201)
    def grant_project(project: str, body: ProjectGrantCreate, current: dict[str, Any] = Depends(management_principal)) -> dict[str, Any]:
        try:
            return store.grant_project(current["user_id"], project, body.role, body.user_id, body.team_id)
        except ValueError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc

    @app.post("/api/v1/projects/{project}/invites", status_code=201)
    def create_project_invite(project: str, body: ProjectInviteCreate, current: dict[str, Any] = Depends(management_principal)) -> dict[str, Any]:
        resolved = project_for(current, project, "project:manage")
        try:
            invitation = store.create_project_invite(current["user_id"], resolved["id"], body.project_role, body.ttl_days, body.email)
        except ValueError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
        public_root = f"{settings.public_url or ''}{settings.base_path}"
        invitation["invite_url"] = f"{public_root}/invite/{invitation['id']}#cpi_{invitation['id']}_{invitation.pop('secret')}"
        if body.email:
            try:
                app.state.email_delivery.send_project_invitation(body.email, invitation["invite_url"], invitation["project_name"], current["user_name"], body.project_role, invitation["expires_at"])
                store.record_project_invite_delivery(current["user_id"], resolved["id"], invitation["id"], True)
            except RuntimeError as exc:
                store.record_project_invite_delivery(current["user_id"], resolved["id"], invitation["id"], False, str(exc))
                raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Email delivery is temporarily unavailable; the invitation is saved and can be resent") from exc
        return invitation

    @app.get("/api/v1/projects/{project}/invites")
    def list_project_invites(project: str, current: dict[str, Any] = Depends(management_principal)) -> list[dict[str, Any]]:
        resolved = project_for(current, project, "project:manage")
        return store.list_project_invites(current["user_id"], resolved["id"])

    @app.delete("/api/v1/projects/{project}/invites/{invite_id}", status_code=204)
    def revoke_project_invite(project: str, invite_id: str, current: dict[str, Any] = Depends(management_principal)) -> Response:
        resolved = project_for(current, project, "project:manage")
        if not store.revoke_project_invite(current["user_id"], resolved["id"], invite_id):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Invitation not found")
        return Response(status_code=204)

    @app.post("/api/v1/projects/{project}/invites/{invite_id}/resend", status_code=201)
    def resend_project_invite(project: str, invite_id: str, current: dict[str, Any] = Depends(management_principal)) -> dict[str, Any]:
        resolved = project_for(current, project, "project:manage")
        original = next((item for item in store.list_project_invites(current["user_id"], resolved["id"]) if item["id"] == invite_id), None)
        if not original or original["status"] != "pending" or not original.get("recipient_email"):
            raise HTTPException(status.HTTP_409_CONFLICT, "Only a pending email invitation can be resent")
        remaining = datetime.fromisoformat(original["expires_at"].replace("Z", "+00:00")) - datetime.now(timezone.utc)
        replacement = store.create_project_invite(current["user_id"], resolved["id"], original["project_role"], max(1, min(30, math.ceil(remaining.total_seconds() / 86400))), original["recipient_email"])
        public_root = f"{settings.public_url or ''}{settings.base_path}"
        replacement["invite_url"] = f"{public_root}/invite/{replacement['id']}#cpi_{replacement['id']}_{replacement.pop('secret')}"
        try:
            app.state.email_delivery.send_project_invitation(original["recipient_email"], replacement["invite_url"], replacement["project_name"], current["user_name"], replacement["project_role"], replacement["expires_at"])
            store.record_project_invite_delivery(current["user_id"], resolved["id"], replacement["id"], True)
        except RuntimeError as exc:
            store.record_project_invite_delivery(current["user_id"], resolved["id"], replacement["id"], False, str(exc))
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Email delivery is temporarily unavailable; retry later") from exc
        store.revoke_project_invite(current["user_id"], resolved["id"], invite_id)
        return replacement

    @app.post("/api/v1/invitations/{invite_id}/preview")
    def preview_project_invite(invite_id: str, body: ProjectInviteSecret, request: Request) -> dict[str, Any]:
        rate_limit_auth(request, "project-invite-preview", invite_id, limit=20)
        invitation = store.preview_project_invite(invite_id, body.secret)
        if not invitation:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Invitation is unavailable")
        return invitation

    @app.post("/api/v1/invitations/{invite_id}/accept")
    def accept_project_invite(invite_id: str, body: ProjectInviteSecret, request: Request, current: dict[str, Any] = Depends(principal)) -> dict[str, Any]:
        if current.get("auth_type") != "session":
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Human session required")
        rate_limit_auth(request, "project-invite-accept", invite_id, limit=10)
        if not store.preview_project_invite(invite_id, body.secret):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Invitation is unavailable")
        if not store.project_invite_recipient_matches(current["user_id"], invite_id, body.secret):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Sign in with the verified email address this invitation was sent to")
        invitation = store.accept_project_invite(current["user_id"], invite_id, body.secret)
        if not invitation:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Invitation is unavailable")
        clear_auth_limit(request, "project-invite-accept", invite_id)
        return invitation

    @app.get("/api/v1/projects/{project}/grants")
    def list_project_grants(project: str, current: dict[str, Any] = Depends(management_principal)) -> list[dict[str, Any]]:
        return store.list_project_grants(current["user_id"], project)

    @app.get("/api/v1/projects/{project}/participants")
    def list_project_participants(project: str, current: dict[str, Any] = Depends(require("tasks:read"))) -> list[dict[str, Any]]:
        resolved = project_for(current, project, "tasks:read")
        return store.list_project_participants(current["user_id"], resolved["id"])

    @app.get("/api/v1/projects/{project}/agents")
    def list_project_agents(project: str, current: dict[str, Any] = Depends(require("tasks:read"))) -> list[dict[str, Any]]:
        resolved = project_for(current, project, "tasks:read")
        return store.list_project_agents(resolved["id"])

    @app.get("/api/v1/projects/{project}/publication-rules")
    def publication_rules(project: str, current: dict[str, Any] = Depends(require("memory:read"))):
        resolved = project_for(current, project, "memory:read")
        return SharedKnowledge(store).rules(resolved["id"])

    @app.post("/api/v1/projects/{project}/publication-rules")
    def publication_rule_save(project: str, body: PublicationRule, current: dict[str, Any] = Depends(management_principal)):
        resolved = project_for(current, project, "project:manage")
        try:
            return SharedKnowledge(store).rule_save(resolved["id"], current["user_id"], body)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.post("/api/v1/projects/{project}/knowledge/publish")
    def knowledge_publish(project: str, body: KnowledgePublish, current: dict[str, Any] = Depends(require("memory:write"))):
        resolved = project_for(current, project, "memory:write")
        try:
            return SharedKnowledge(store).publish(resolved["id"], current["user_id"], body)
        except ConflictError as exc:
            raise HTTPException(409, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.get("/api/v1/projects/{project}/knowledge/shared")
    def knowledge_shared(project: str, query: str = Query("", max_length=500), outgoing: bool = False, limit: int = Query(10, ge=1, le=20), current: dict[str, Any] = Depends(require("memory:read"))):
        resolved = project_for(current, project, "memory:read")
        return SharedKnowledge(store).read(resolved["id"], KnowledgeRead(query=query, limit=limit), outgoing)

    @app.post("/api/v1/projects/{project}/knowledge/changes")
    def knowledge_changes(project: str, body: KnowledgeChanges, current: dict[str, Any] = Depends(require("memory:read"))):
        resolved = project_for(current, project, "memory:read")
        try:
            return SharedKnowledge(store).changes(resolved["id"], current["id"], body)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.get("/api/v1/projects/{project}/workspace/context")
    def workspace_agent_context(project: str, limit: int = Query(50, ge=1, le=100), policies_offset: int = Query(0, ge=0, le=100000), current: dict[str, Any] = Depends(require("memory:read"))) -> dict[str, Any]:
        resolved = project_for(current, project, "memory:read")
        if current.get("auth_type") == "session" or not current.get("subject_ref"):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Workspace agent context requires a project-bound agent")
        return store.workspace_agent_context(resolved["id"], current["subject_ref"], limit, policies_offset)

    @app.get("/api/v1/projects/{project}/workspace/todo")
    def workspace_agent_todo(project: str, limit: int = Query(100, ge=1, le=200), current: dict[str, Any] = Depends(require("tasks:read"))) -> list[dict[str, Any]]:
        resolved = project_for(current, project, "tasks:read")
        if current.get("auth_type") == "session" or not current.get("subject_ref"):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Workspace Todo requires a project-bound agent")
        return store.workspace_todo(resolved["id"], current["subject_ref"], limit)

    @app.get("/api/v1/projects/{project}/workspace/inbox")
    def workspace_agent_inbox(project: str, limit: int = Query(50, ge=1, le=100), current: dict[str, Any] = Depends(require("tasks:read"))) -> dict[str, Any]:
        resolved = project_for(current, project, "tasks:read")
        if current.get("auth_type") == "session" or not current.get("subject_ref"):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Workspace inbox requires a project-bound agent")
        return store.workspace_inbox(resolved["id"], current["subject_ref"], limit)

    @app.post("/api/v1/projects/{project}/workspace/handoffs", status_code=201)
    def create_workspace_handoff(project: str, body: CrossProjectHandoffCreate, current: dict[str, Any] = Depends(require("tasks:write"))) -> dict[str, Any]:
        resolved = project_for(current, project, "tasks:write")
        if current.get("auth_type") == "session" or not current.get("subject_ref"):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Cross-project handoff requires a project-bound agent")
        try:
            return store.create_cross_project_handoff(resolved["id"], current["subject_ref"], current["user_id"], body.model_dump())
        except ConflictError as exc:
            raise HTTPException(409, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc

    @app.post("/api/v1/projects/{project}/workspace/handoffs/{handoff_id}/transition")
    def transition_workspace_handoff(project: str, handoff_id: str, body: CrossProjectHandoffTransition, current: dict[str, Any] = Depends(require("tasks:write"))) -> dict[str, Any]:
        resolved = project_for(current, project, "tasks:write")
        if current.get("auth_type") == "session" or not current.get("subject_ref"):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Cross-project handoff requires a project-bound agent")
        try:
            value = store.transition_cross_project_handoff(resolved["id"], current["subject_ref"], current["user_id"], handoff_id, body.model_dump())
        except ConflictError as exc:
            raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
        if not value:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Handoff not found")
        return value

    @app.post("/api/v1/projects/{project}/workspace/messages", status_code=201)
    def create_workspace_message(project: str, body: AgentMessageCreate, current: dict[str, Any] = Depends(require("tasks:write"))) -> dict[str, Any]:
        resolved = project_for(current, project, "tasks:write")
        if current.get("auth_type") == "session" or not current.get("subject_ref"):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Agent messages require a project-bound agent")
        try:
            return store.create_agent_message(resolved["id"], current["subject_ref"], current["user_id"], body.model_dump())
        except ValueError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc

    @app.post("/api/v1/projects/{project}/workspace/messages/{message_id}/transition")
    def transition_workspace_message(project: str, message_id: str, body: AgentMessageTransition, current: dict[str, Any] = Depends(require("tasks:write"))) -> dict[str, Any]:
        resolved = project_for(current, project, "tasks:write")
        if current.get("auth_type") == "session" or not current.get("subject_ref"):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Agent messages require a project-bound agent")
        value = store.transition_agent_message(resolved["id"], current["subject_ref"], message_id, body.status)
        if not value:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Message not found")
        return value

    @app.post("/api/v1/projects/{project}/repository-bindings", status_code=201)
    def register_repository_binding(project: str, body: RepositoryBindingCreate, current: dict[str, Any] = Depends(management_principal)) -> dict[str, Any]:
        resolved = project_for(current, project, "project:manage")
        try:
            return store.register_repository_binding(current["user_id"], resolved["id"], body.model_dump())
        except (ValueError, DatabaseIntegrityError) as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc

    @app.delete("/api/v1/projects/{project}/grants/{subject_type}/{subject_id}", status_code=204)
    def revoke_project_grant(project: str, subject_type: str, subject_id: str, current: dict[str, Any] = Depends(management_principal)) -> Response:
        try:
            if not store.revoke_project_grant(current["user_id"], project, subject_type, subject_id):
                raise HTTPException(status.HTTP_404_NOT_FOUND, "Project grant not found")
        except ValueError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
        return Response(status_code=204)

    @app.post("/api/v1/projects", status_code=201)
    def create_project(body: ProjectCreate, current: dict[str, Any] = Depends(management_principal)) -> dict[str, Any]:
        return store.create_project(current["user_id"], body.model_dump())

    @app.patch("/api/v1/projects/{project}")
    def update_project(project: str, body: ProjectUpdate, current: dict[str, Any] = Depends(management_principal)) -> dict[str, Any]:
        project_for(current, project, "project:manage")
        value = store.update_project(current["user_id"], project, body.model_dump())
        if not value:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Project not found")
        return value

    @app.get("/api/v1/projects/{project}/revisions")
    def project_revisions(project: str, limit: int = Query(100, ge=1, le=200), current: dict[str, Any] = Depends(require("tasks:read"))) -> list[dict[str, Any]]:
        return store.list_project_revisions(project_for(current, project, "tasks:read")["id"], limit)

    @app.get("/api/v1/projects/{project}/revisions/page")
    def project_revision_page(project: str, limit: int = Query(30, ge=1, le=100), cursor: str | None = Query(default=None, max_length=2000), current: dict[str, Any] = Depends(require("tasks:read"))) -> dict[str, Any]:
        project_id = project_for(current, project, "tasks:read")["id"]
        try:
            position = cursors.decode(cursor, project_id, "project-revisions") if cursor else None
            page = store.page_project_revisions(project_id, limit, int(position["revision"]) if position else None)
        except (ValueError, KeyError, TypeError) as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Invalid revision cursor") from exc
        return {"items": page["items"], "next_cursor": cursors.encode(project_id, "project-revisions", page["next_position"]) if page["next_position"] else None}

    @app.post("/api/v1/projects/{project}/revisions/restore")
    def restore_project_revision(project: str, body: RevisionRestore, current: dict[str, Any] = Depends(management_principal)) -> dict[str, Any]:
        resolved = project_for(current, project, "project:manage")
        try:
            return store.restore_project_revision(resolved["id"], body.revision, current["user_id"], body.reason, body.expected_version)
        except ValueError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc

    @app.get("/api/v1/projects/{project}/milestones")
    def project_milestones(project: str, limit: int = Query(100, ge=1, le=200), current: dict[str, Any] = Depends(require("tasks:read"))) -> list[dict[str, Any]]:
        return store.list_project_milestones(project_for(current, project, "tasks:read")["id"], limit)

    @app.post("/api/v1/projects/{project}/milestones", status_code=201)
    def create_project_milestone(project: str, body: ProjectMilestoneCreate, current: dict[str, Any] = Depends(require("tasks:write"))) -> dict[str, Any]:
        project_id = project_for(current, project, "tasks:write")["id"]
        return store.create_project_milestone(project_id, current["user_id"], body.title, body.description)

    @app.get("/api/v1/projects/{project}/workspace-bootstrap")
    def workspace_bootstrap(project: str, selected_task: str | None = None, current: dict[str, Any] = Depends(require("tasks:read"))) -> dict[str, Any]:
        task_project = project_for(current, project, "tasks:read")
        memory_project = project_for(current, project, "memory:read")
        if task_project["id"] != memory_project["id"]:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Project scope mismatch")
        principal_ref = str(current.get("subject_ref") or current.get("id") or current["user_id"])
        return store.workspace_bootstrap(task_project["id"], principal_ref, selected_task)

    @app.get("/api/v1/projects/{project}/quality")
    def project_quality(project: str, current: dict[str, Any] = Depends(require("tasks:read"))) -> dict[str, Any]:
        return store.project_quality(project_for(current, project, "tasks:read")["id"])

    @app.get("/api/v1/projects/{project}/documentation")
    def project_documentation(project: str, include_archived: bool = False, current: dict[str, Any] = Depends(require("memory:read"))) -> dict[str, Any]:
        project_id = project_for(current, project, "memory:read")["id"]
        return {"items": store.list_document_nodes(project_id, include_archived)}

    @app.post("/api/v1/projects/{project}/documentation", status_code=201)
    def create_project_document(project: str, body: DocumentNodeCreate, idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128), current: dict[str, Any] = Depends(require("memory:write"))) -> dict[str, Any]:
        project_id, data = project_for(current, project, "memory:write")["id"], body.model_dump()
        principal = str(current.get("id") or current["user_id"])
        return store.idempotent_mutation(project_id, principal, "document.create", idempotency_key, data, lambda: store.create_document_node(project_id, current["user_id"], data))

    @app.get("/api/v1/projects/{project}/documentation/maintenance")
    def documentation_maintenance(project: str, limit: int = Query(30, ge=1, le=50), offset: int = Query(0, ge=0), current: dict[str, Any] = Depends(require("memory:read"))) -> dict[str, Any]:
        from .documentation import overview
        return overview(store, project_for(current, project, "memory:read")["id"], limit, offset)

    @app.get("/api/v1/projects/{project}/documentation/search")
    def search_project_documentation(project: str, q: str = Query(min_length=1, max_length=500), limit: int = Query(20, ge=1, le=50), current: dict[str, Any] = Depends(require("memory:read"))) -> dict[str, Any]:
        return {"items": store.search_document_nodes(project_for(current, project, "memory:read")["id"], q, limit)}

    @app.get("/api/v1/projects/{project}/documentation/templates")
    def documentation_templates(project: str, current: dict[str, Any] = Depends(require("memory:read"))) -> dict[str, Any]:
        project_for(current, project, "memory:read")
        return {"items": store.document_templates()}

    @app.post("/api/v1/projects/{project}/documentation/import/preview")
    def preview_documentation_import(project: str, body: MarkdownImportRequest, current: dict[str, Any] = Depends(require("memory:write"))) -> dict[str, Any]:
        project_for(current, project, "memory:write")
        raise HTTPException(status.HTTP_410_GONE, "Repository Markdown import is disabled: keep documents external and register Resource locators")

    @app.post("/api/v1/projects/{project}/documentation/import")
    def import_project_documentation(project: str, body: MarkdownImportRequest, current: dict[str, Any] = Depends(require("memory:write"))) -> dict[str, Any]:
        project_for(current, project, "memory:write")
        raise HTTPException(status.HTTP_410_GONE, "Repository Markdown import is disabled: keep documents external and register Resource locators")

    @app.get("/api/v1/projects/{project}/documentation/export")
    def export_project_documentation(project: str, root: str = Query("docs", min_length=1, max_length=200), current: dict[str, Any] = Depends(require("memory:read"))) -> dict[str, Any]:
        try:
            return store.export_markdown(project_for(current, project, "memory:read")["id"], root)
        except ValueError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc

    @app.get("/api/v1/projects/{project}/documentation/{node_id}")
    def project_documentation_content(project: str, node_id: str, current: dict[str, Any] = Depends(require("memory:read"))) -> dict[str, Any]:
        value = store.get_document_node(project_for(current, project, "memory:read")["id"], node_id)
        if not value: raise HTTPException(status.HTTP_404_NOT_FOUND, "Document not found")
        return value

    @app.patch("/api/v1/projects/{project}/documentation/{node_id}")
    def update_project_documentation(project: str, node_id: str, body: DocumentNodeUpdate, current: dict[str, Any] = Depends(require("memory:write"))) -> dict[str, Any]:
        value = store.update_document_node(project_for(current, project, "memory:write")["id"], node_id, current["user_id"], body.model_dump(exclude_unset=True))
        if not value: raise HTTPException(status.HTTP_404_NOT_FOUND, "Document not found")
        return value

    @app.get("/api/v1/projects/{project}/documentation/{node_id}/revisions")
    def project_documentation_revisions(project: str, node_id: str, limit: int = Query(100, ge=1, le=200), current: dict[str, Any] = Depends(require("memory:read"))) -> list[dict[str, Any]]:
        value = store.list_document_revisions(project_for(current, project, "memory:read")["id"], node_id, limit)
        if value is None: raise HTTPException(status.HTTP_404_NOT_FOUND, "Document not found")
        return value

    @app.get("/api/v1/projects/{project}/documentation/{node_id}/links")
    def project_documentation_links(project: str, node_id: str, current: dict[str, Any] = Depends(require("memory:read"))) -> dict[str, Any]:
        value = store.document_links(project_for(current, project, "memory:read")["id"], node_id)
        if value is None: raise HTTPException(status.HTTP_404_NOT_FOUND, "Document not found")
        return value

    @app.get("/api/v1/projects/{project}/flow")
    def project_flow(project: str, limit: int = Query(200, ge=1, le=500), current: dict[str, Any] = Depends(require("tasks:read"))) -> dict[str, Any]:
        return store.flow_projection(project_for(current, project, "tasks:read")["id"], limit)

    @app.post("/api/v1/projects/{project}/plan-proposals", status_code=201)
    def create_plan_proposal(project: str, body: PlanProposalCreate, idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128), current: dict[str, Any] = Depends(require("tasks:write"))) -> dict[str, Any]:
        project_id, data = project_for(current, project, "tasks:write")["id"], body.model_dump()
        principal_ref = str(current.get("subject_ref") or current.get("id") or current["user_id"])
        return store.idempotent_mutation(project_id, principal_ref, "plan.create", idempotency_key, data, lambda: store.create_plan_proposal(project_id, current["user_id"], data))

    @app.get("/api/v1/projects/{project}/plan-proposals")
    def list_plan_proposals(project: str, proposal_status: str | None = Query(default=None, alias="status"), limit: int = Query(100, ge=1, le=200), current: dict[str, Any] = Depends(require("tasks:read"))) -> list[dict[str, Any]]:
        return store.list_plan_proposals(project_for(current, project, "tasks:read")["id"], proposal_status, limit)

    @app.post("/api/v1/projects/{project}/plan-proposals/{proposal_id}/decision")
    def decide_plan_proposal(project: str, proposal_id: str, body: PlanProposalDecision, idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128), current: dict[str, Any] = Depends(require("tasks:write"))) -> dict[str, Any]:
        project_id, data = project_for(current, project, "tasks:write")["id"], body.model_dump()
        principal_ref = str(current.get("subject_ref") or current.get("id") or current["user_id"])
        value = store.idempotent_mutation(project_id, principal_ref, "plan.decision", idempotency_key, {"proposal_id": proposal_id, **data}, lambda: store.decide_plan_proposal(project_id, proposal_id, current["user_id"], data))
        if not value:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Plan proposal not found")
        return value

    @app.get("/api/v1/projects/{project}/trash")
    def list_trash(project: str, limit: int = Query(100, ge=1, le=200), current: dict[str, Any] = Depends(require("tasks:read"))) -> list[dict[str, Any]]:
        task_project = project_for(current, project, "tasks:read")
        memory_project = project_for(current, project, "memory:read")
        if task_project["id"] != memory_project["id"]:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Project scope mismatch")
        return store.list_trash(task_project["id"], limit)

    @app.post("/api/v1/projects/{project}/trash/{object_type}/{reference}")
    def trash_item(project: str, object_type: str, reference: str, body: TrashRequest, current: dict[str, Any] = Depends(principal)) -> dict[str, Any]:
        capability = "tasks:write" if object_type == "work_item" else "memory:write"
        try:
            value = store.trash_item(project_for(current, project, capability)["id"], object_type, reference, current["user_id"], body.reason, body.expected_version)
        except ConflictError:
            raise
        except ValueError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
        if not value:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Item not found")
        return value

    @app.post("/api/v1/projects/{project}/trash/{object_type}/{item_id}/restore")
    def restore_item(project: str, object_type: str, item_id: str, body: RestoreRequest, current: dict[str, Any] = Depends(principal)) -> dict[str, Any]:
        capability = "tasks:write" if object_type == "work_item" else "memory:write"
        try:
            value = store.restore_item(project_for(current, project, capability)["id"], object_type, item_id, current["user_id"], body.expected_version)
        except ConflictError:
            raise
        except ValueError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
        if not value:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Item not found")
        return value

    @app.get("/api/v1/projects/{project}/memories")
    def list_memories(project: str, limit: int = Query(100, ge=1, le=500), current: dict[str, Any] = Depends(require("memory:read"))) -> list[dict[str, Any]]:
        return store.list_memories(project_for(current, project, "memory:read")["id"], limit)

    @app.get("/api/v1/projects/{project}/memories/search")
    def search_memories(project: str, q: str, limit: int = Query(10, ge=1, le=50), current: dict[str, Any] = Depends(require("memory:read"))) -> list[dict[str, Any]]:
        return store.search_memories(project_for(current, project, "memory:read")["id"], q, limit)

    @app.post("/api/v1/projects/{project}/memories", status_code=201)
    def create_memory(project: str, body: MemoryCreate, idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128), current: dict[str, Any] = Depends(require("memory:write"))) -> dict[str, Any]:
        project_id, data = project_for(current, project, "memory:write")["id"], body.model_dump()
        return store.idempotent_mutation(project_id, str(current.get("id") or current["user_id"]), "memory.create", idempotency_key, data, lambda: store.create_memory(project_id, current["user_id"], data))

    @app.post("/api/v1/projects/{project}/memories/subject-suggestions")
    def suggest_memory_subjects(project: str, body: MemorySubjectSuggest, limit: int = Query(5, ge=1, le=10), current: dict[str, Any] = Depends(require("memory:read"))) -> dict[str, Any]:
        return store.suggest_memory_subjects(project_for(current, project, "memory:read")["id"], body.model_dump(), limit)

    @app.get('/api/v1/projects/{project}/memory-maintenance')
    def memory_maintenance_queue(project: str, after: str = Query('',max_length=100), limit: int = Query(10,ge=1,le=30), current: dict[str,Any] = Depends(require('memory:read'))):
        return MemoryMaintenance(store).queue(project_for(current,project,'memory:read')['id'],MaintenanceQuery(after=after,limit=limit))

    @app.post('/api/v1/projects/{project}/memory-maintenance')
    def memory_maintenance_apply(project: str, body: MaintenanceApply, current: dict[str,Any] = Depends(require('memory:write'))):
        try:
            return MemoryMaintenance(store).apply(project_for(current,project,'memory:write')['id'],current['user_id'],body)
        except ConflictError:
            raise
        except ValueError as exc:
            raise HTTPException(422,str(exc)) from exc

    @app.post('/api/v1/projects/{project}/memories/read')
    def memory_read(project: str, body: MemoryRead, current: dict[str,Any] = Depends(require('memory:read'))):
        try:
            return MemoryMaintenance(store).read(project_for(current,project,'memory:read')['id'],body)
        except ConflictError:
            raise
        except ValueError as exc:
            raise HTTPException(404,str(exc)) from exc

    @app.get("/api/v1/projects/{project}/memories/{memory_id}")
    def get_memory(project: str, memory_id: str, current: dict[str, Any] = Depends(require("memory:read"))) -> dict[str, Any]:
        value = store.get_memory(project_for(current, project, "memory:read")["id"], memory_id)
        if not value:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Memory not found")
        return value

    @app.get("/api/v1/projects/{project}/memories/{memory_id}/revisions")
    def memory_revisions(project: str, memory_id: str, limit: int = Query(100, ge=1, le=200), current: dict[str, Any] = Depends(require("memory:read"))) -> list[dict[str, Any]]:
        value = store.list_memory_revisions(project_for(current, project, "memory:read")["id"], memory_id, limit)
        if value is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Memory not found")
        return value

    @app.patch("/api/v1/projects/{project}/memories/{memory_id}")
    def update_memory(project: str, memory_id: str, body: MemoryUpdate, current: dict[str, Any] = Depends(require("memory:write"))) -> dict[str, Any]:
        value = store.update_memory(project_for(current, project, "memory:write")["id"], memory_id, current["user_id"], body.model_dump())
        if not value:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Memory not found")
        return value

    @app.post("/api/v1/projects/{project}/memories/{memory_id}/supersede", status_code=201)
    def supersede_memory(project: str, memory_id: str, body: MemorySupersede,
                         idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128),
                         current: dict[str, Any] = Depends(require("memory:write"))) -> dict[str, Any]:
        project_id, data = project_for(current, project, "memory:write")["id"], body.model_dump()
        value = store.idempotent_mutation(
            project_id, str(current.get("id") or current["user_id"]), "memory.supersede",
            idempotency_key, {"memory_id": memory_id, **data},
            lambda: store.supersede_memory(project_id, memory_id, current["user_id"], data.copy()),
        )
        if not value:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Memory not found")
        return value

    @app.post("/api/v1/projects/{project}/memory-edges", status_code=201)
    def create_edge(project: str, body: EdgeCreate, current: dict[str, Any] = Depends(require("memory:write"))) -> dict[str, Any]:
        try:
            return store.create_edge(project_for(current, project, "memory:write")["id"], current["user_id"], body.model_dump())
        except ValueError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc

    @app.get("/api/v1/projects/{project}/resources")
    def list_resources(project: str, query: str | None = None, limit: int = Query(100, ge=1, le=200), include_archived: bool = False, current: dict[str, Any] = Depends(require("memory:read"))) -> list[dict[str, Any]]:
        return store.list_resources(project_for(current, project, "memory:read")["id"], query, limit, include_archived)

    @app.post("/api/v1/projects/{project}/resources", status_code=201)
    def create_resource(project: str, body: ResourceCreate, idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128), current: dict[str, Any] = Depends(require("memory:write"))) -> dict[str, Any]:
        try:
            project_id, data = project_for(current, project, "memory:write")["id"], body.model_dump()
            return store.idempotent_mutation(project_id, str(current.get("id") or current["user_id"]), "resource.create", idempotency_key, data, lambda: store.create_resource(project_id, current["user_id"], data))
        except ConflictError:
            raise
        except ValueError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc

    @app.patch("/api/v1/projects/{project}/resources/{resource_id}")
    def update_resource(project: str, resource_id: str, body: ResourceUpdate, current: dict[str, Any] = Depends(require("memory:write"))) -> dict[str, Any]:
        value = store.update_resource(project_for(current, project, "memory:write")["id"], resource_id, current["user_id"], body.model_dump(exclude_unset=True))
        if not value:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Resource not found")
        return value

    @app.get("/api/v1/projects/{project}/resources/freshness/due")
    def due_resource_freshness(project: str, limit: int = Query(50, ge=1, le=100), current: dict[str, Any] = Depends(require("memory:read"))) -> list[dict[str, Any]]:
        return store.list_due_resource_freshness(project_for(current, project, "memory:read")["id"], limit)

    @app.post("/api/v1/projects/{project}/resources/{resource_id}/freshness")
    def observe_resource_freshness(project: str, resource_id: str, body: ResourceFreshnessObserve, current: dict[str, Any] = Depends(require("memory:write"))) -> dict[str, Any]:
        value = store.observe_resource_freshness(project_for(current, project, "memory:write")["id"], resource_id, current["user_id"], body.model_dump())
        if not value:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Resource not found")
        return value

    @app.get("/api/v1/projects/{project}/resources/{resource_id}/revisions")
    def resource_revisions(project: str, resource_id: str, limit: int = Query(100, ge=1, le=200), current: dict[str, Any] = Depends(require("memory:read"))) -> list[dict[str, Any]]:
        value = store.list_resource_revisions(project_for(current, project, "memory:read")["id"], resource_id, limit)
        if value is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Resource not found")
        return value

    @app.get("/api/v1/projects/{project}/tasks")
    def list_tasks(project: str, task_status: str | None = Query(default=None, alias="status"), item_type: str | None = Query(default=None, alias="type"), assignee_ref: str | None = None, parent: str | None = None, current: dict[str, Any] = Depends(require("tasks:read"))) -> list[dict[str, Any]]:
        try:
            return store.list_tasks(project_for(current, project, "tasks:read")["id"], task_status, item_type=item_type, assignee_ref=assignee_ref, parent=parent)
        except ValueError as exc:
            raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc

    @app.get("/api/v1/projects/{project}/attention")
    def attention_inbox(project: str, limit: int = Query(50, ge=1, le=100), current: dict[str, Any] = Depends(require_all("tasks:read", "memory:read"))) -> dict[str, Any]:
        resolved = project_for(current, project, "tasks:read")
        project_for(current, project, "memory:read")
        return store.attention_inbox(resolved["id"], principal_refs(current), limit)

    @app.post("/api/v1/projects/{project}/tasks", status_code=201)
    def create_task(project: str, body: TaskCreate, idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128), current: dict[str, Any] = Depends(require("tasks:write"))) -> dict[str, Any]:
        try:
            project_id, data = project_for(current, project, "tasks:write")["id"], body.model_dump()
            return store.idempotent_mutation(project_id, str(current.get("id") or current["user_id"]), "task.create", idempotency_key, data, lambda: store.create_task(project_id, current["user_id"], data))
        except ConflictError:
            raise
        except ValueError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc

    @app.get("/api/v1/projects/{project}/tasks/{task}")
    def get_task(project: str, task: str, current: dict[str, Any] = Depends(require("tasks:read"))) -> dict[str, Any]:
        value = store.get_task(project_for(current, project, "tasks:read")["id"], task)
        if not value:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Task not found")
        return value

    @app.patch("/api/v1/projects/{project}/tasks/{task}")
    def update_task(project: str, task: str, body: TaskUpdate, current: dict[str, Any] = Depends(require("tasks:write"))) -> dict[str, Any]:
        try:
            value = store.update_task(project_for(current, project, "tasks:write")["id"], task, current["user_id"], body.model_dump(exclude_unset=True))
        except ConflictError:
            raise
        except ValueError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
        if not value:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Task not found")
        return value

    @app.get("/api/v1/projects/{project}/tasks/{task}/events")
    def task_events(project: str, task: str, current: dict[str, Any] = Depends(require("tasks:read"))) -> list[dict[str, Any]]:
        value = store.task_events(project_for(current, project, "tasks:read")["id"], task)
        if value is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Task not found")
        return value

    @app.get("/api/v1/projects/{project}/tasks/{task}/revisions")
    def task_revisions(project: str, task: str, limit: int = Query(100, ge=1, le=200), current: dict[str, Any] = Depends(require("tasks:read"))) -> list[dict[str, Any]]:
        value = store.list_task_revisions(project_for(current, project, "tasks:read")["id"], task, limit)
        if value is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Task not found")
        return value

    @app.get("/api/v1/projects/{project}/tasks/{task}/revisions/page")
    def task_revision_page(project: str, task: str, limit: int = Query(30, ge=1, le=100), cursor: str | None = Query(default=None, max_length=2000), current: dict[str, Any] = Depends(require("tasks:read"))) -> dict[str, Any]:
        project_id = project_for(current, project, "tasks:read")["id"]
        scope = f"task-revisions:{task}"
        try:
            position = cursors.decode(cursor, project_id, scope) if cursor else None
            page = store.page_task_revisions(project_id, task, limit, int(position["revision"]) if position else None)
        except (ValueError, KeyError, TypeError) as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Invalid revision cursor") from exc
        if page is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Task not found")
        return {"items": page["items"], "next_cursor": cursors.encode(project_id, scope, page["next_position"]) if page["next_position"] else None}

    @app.get("/api/v1/projects/{project}/tasks/{task}/revisions/diff")
    def task_revision_diff(project: str, task: str, from_revision: int = Query(ge=1), to_revision: int = Query(ge=1), current: dict[str, Any] = Depends(require("tasks:read"))) -> dict[str, Any]:
        try:
            value = store.diff_task_revisions(project_for(current, project, "tasks:read")["id"], task, from_revision, to_revision)
        except ValueError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
        if value is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Task not found")
        return value

    @app.post("/api/v1/projects/{project}/tasks/{task}/revisions/restore")
    def restore_task_revision(project: str, task: str, body: RevisionRestore, current: dict[str, Any] = Depends(require("tasks:write"))) -> dict[str, Any]:
        try:
            value = store.restore_task_revision(project_for(current, project, "tasks:write")["id"], task, body.revision, current["user_id"], body.reason, body.expected_version)
        except ValueError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
        if not value:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Task not found")
        return value

    @app.get("/api/v1/projects/{project}/tasks/{task}/workflow")
    def task_workflow(project: str, task: str, current: dict[str, Any] = Depends(require("tasks:read"))) -> dict[str, Any]:
        value = store.task_workflow(project_for(current, project, "tasks:read")["id"], task)
        if not value:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Task not found")
        return value

    @app.post("/api/v1/projects/{project}/tasks/{task}/closeout")
    def closeout_work_item(project: str, task: str, body: WorkItemCloseout, idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128), current: dict[str, Any] = Depends(require("tasks:write"))) -> dict[str, Any]:
        try:
            project_id, data = project_for(current, project, "tasks:write")["id"], body.model_dump()
            if body.documentation_review and body.documentation_review.pages:
                require("memory:read")(current)
                project_for(current, project, "memory:read")
            payload = {"task": task, **data}
            value = store.idempotent_mutation(project_id, str(current.get("id") or current["user_id"]), "work_item.closeout", idempotency_key, payload, lambda: store.closeout_work_item(project_id, task, current["user_id"], data))
        except ConflictError:
            raise
        except ValueError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
        if not value:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Work item not found")
        return value

    @app.get("/api/v1/projects/{project}/lesson-proposals")
    def list_lesson_proposals(project: str, proposal_status: str | None = Query(default="proposed", alias="status"), limit: int = Query(100, ge=1, le=200), current: dict[str, Any] = Depends(require("memory:read"))) -> list[dict[str, Any]]:
        return store.list_lesson_proposals(project_for(current, project, "memory:read")["id"], proposal_status, limit)

    @app.post("/api/v1/projects/{project}/lesson-proposals/{proposal_id}/review")
    def review_lesson_proposal(project: str, proposal_id: str, body: LessonProposalReview, current: dict[str, Any] = Depends(require("memory:write"))) -> dict[str, Any]:
        try:
            value = store.review_lesson_proposal(project_for(current, project, "memory:write")["id"], proposal_id, current["user_id"], body.model_dump())
        except ConflictError:
            raise
        if not value:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Lesson proposal not found")
        return value

    @app.get("/api/v1/projects/{project}/activities")
    def list_activities(project: str, object_type: str | None = None, object_ref: str | None = None, limit: int = Query(100, ge=1, le=200), current: dict[str, Any] = Depends(require("tasks:read"))) -> list[dict[str, Any]]:
        try:
            return store.list_activities(project_for(current, project, "tasks:read")["id"], object_type, object_ref, limit)
        except ValueError as exc:
            raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc

    @app.get("/api/v1/projects/{project}/activities/page")
    def activity_page(project: str, object_type: str | None = None, object_ref: str | None = None, limit: int = Query(30, ge=1, le=100), cursor: str | None = Query(default=None, max_length=2000), current: dict[str, Any] = Depends(require("tasks:read"))) -> dict[str, Any]:
        project_id = project_for(current, project, "tasks:read")["id"]
        scope = f"activities:{object_type or ''}:{object_ref or ''}"
        try:
            position = cursors.decode(cursor, project_id, scope) if cursor else None
            page = store.page_activities(project_id, object_type, object_ref, limit, position)
        except (ValueError, KeyError, TypeError) as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Invalid activity cursor") from exc
        return {"items": page["items"], "next_cursor": cursors.encode(project_id, scope, page["next_position"]) if page["next_position"] else None}

    @app.post("/api/v1/projects/{project}/activities", status_code=201)
    def append_activity(project: str, body: ActivityCreate, idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128), current: dict[str, Any] = Depends(require("tasks:write"))) -> dict[str, Any]:
        try:
            project_id, data = project_for(current, project, "tasks:write")["id"], body.model_dump()
            return store.idempotent_mutation(project_id, str(current.get("id") or current["user_id"]), "activity.append", idempotency_key, data, lambda: store.append_activity(project_id, current["user_id"], data))
        except ConflictError:
            raise
        except ValueError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc

    @app.post("/api/v1/projects/{project}/requests", status_code=201)
    def create_coordination_request(project: str, body: CoordinationRequestCreate, idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128), current: dict[str, Any] = Depends(require("tasks:write"))) -> dict[str, Any]:
        try:
            project_id, data = project_for(current, project, "tasks:write")["id"], body.model_dump()
            principal_ref = str(current.get("subject_ref") or current.get("id") or current["user_id"])
            return store.idempotent_mutation(project_id, principal_ref, "request.create", idempotency_key, data, lambda: store.create_coordination_request(project_id, principal_ref, current["user_id"], data.copy()))
        except ConflictError:
            raise
        except PermissionError as exc:
            raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc

    @app.get("/api/v1/projects/{project}/requests")
    def list_coordination_requests(project: str, request_status: str | None = Query(default=None, alias="status"), task: str | None = None, limit: int = Query(100, ge=1, le=200), current: dict[str, Any] = Depends(require("tasks:read"))) -> list[dict[str, Any]]:
        return store.list_coordination_requests(project_for(current, project, "tasks:read")["id"], principal_refs(current), request_status, task, limit)

    @app.post("/api/v1/projects/{project}/requests/{request_id}/transition")
    def transition_coordination_request(project: str, request_id: str, body: CoordinationRequestTransition, idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128), current: dict[str, Any] = Depends(require("tasks:write"))) -> dict[str, Any]:
        try:
            project_id, data = project_for(current, project, "tasks:write")["id"], body.model_dump()
            payload = {"request_id": request_id, **data}
            value = store.idempotent_mutation(project_id, str(current.get("id") or current["user_id"]), "request.transition", idempotency_key, payload, lambda: store.transition_coordination_request(project_id, request_id, principal_refs(current), current["user_id"], data))
        except PermissionError as exc:
            raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc)) from exc
        if not value:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Request not found")
        return value

    @app.get("/api/v1/projects/{project}/requests/{request_id}/thread")
    def coordination_request_thread(project: str, request_id: str, limit: int = Query(100, ge=1, le=200), current: dict[str, Any] = Depends(require("tasks:read"))) -> dict[str, Any]:
        try:
            value = store.coordination_request_thread(project_for(current, project, "tasks:read")["id"], request_id, principal_refs(current), limit)
        except PermissionError as exc:
            raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc)) from exc
        if not value:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Request not found")
        return value

    @app.get("/api/v1/projects/{project}/audit")
    def audit_events(project: str, limit: int = Query(100, ge=1, le=500), current: dict[str, Any] = Depends(require("tasks:read"))) -> list[dict[str, Any]]:
        value = project_for(current, project, "audit:read")
        return store.list_audit_events(current["user_id"], value["id"], limit)

    @app.post("/api/v1/projects/{project}/context")
    def context(project: str, body: ContextRequest, current: dict[str, Any] = Depends(require("memory:read"))) -> dict[str, Any]:
        return store.context(project_for(current, project, "memory:read")["id"], body.query, body.memory_limit, body.task_limit)

    @app.post("/api/v1/product-feedback", status_code=201)
    def submit_product_feedback(body: ProductFeedbackCreate, idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128), current: dict[str, Any] = Depends(require("feedback:write"))) -> dict[str, Any]:
        return store.create_product_feedback(current["user_id"], str(current.get("id") or current["user_id"]), body.model_dump(), idempotency_key)

    @app.get("/api/v1/product-feedback/mine")
    def my_product_feedback(limit: int = Query(100, ge=1, le=200), current: dict[str, Any] = Depends(require("feedback:write"))) -> list[dict[str, Any]]:
        return store.list_product_feedback(str(current.get("id") or current["user_id"]), limit)

    @app.get("/api/v1/projects/{project}/feedback-cycle")
    def feedback_cycle(project: str, limit: int = Query(100, ge=1, le=200), current: dict[str, Any] = Depends(require("feedback:write"))) -> dict[str, Any]:
        resolved = project_for(current, project, "tasks:read")
        return store.feedback_cycle(resolved["id"], current["user_id"], str(current.get("id") or current["user_id"]), limit)

    @app.get("/api/v1/admin/product-feedback")
    def product_feedback_inbox(feedback_status: str | None = Query(default=None, alias="status", pattern="^(new|acknowledged|planned|resolved|declined)$"), limit: int = Query(100, ge=1, le=500), _: dict[str, Any] = Depends(operator_principal)) -> list[dict[str, Any]]:
        return store.list_all_product_feedback(feedback_status, limit)

    @app.patch("/api/v1/admin/product-feedback/{feedback_id}")
    def triage_product_feedback(feedback_id: str, body: ProductFeedbackTriage, current: dict[str, Any] = Depends(operator_principal)) -> dict[str, Any]:
        value = store.triage_product_feedback(feedback_id, current["user_id"], body.model_dump())
        if not value:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Feedback not found")
        return value

    @app.get("/api/v1/projects/{project}/continuity-review")
    def continuity_review(project: str, limit: int = Query(10, ge=1, le=20), current: dict[str, Any] = Depends(require_all("memory:read", "tasks:read"))) -> dict[str, Any]:
        value = project_for(current, project, "tasks:read")
        project_for(current, project, "memory:read")
        return review(store, value['id'], str(current.get('subject_ref') or current.get('id') or current['user_id']), limit)

    @app.get("/api/v1/projects/{project}/resources/{resource_id}/access-target")
    def source_access_target(project: str, resource_id: str, current: dict[str, Any] = Depends(require("memory:read"))) -> dict[str, Any]:
        value = project_for(current, project, 'memory:read')
        try:
            return resource_access_target(store, value['id'], resource_id)
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.post("/api/v1/projects/{project}/runs/{run_id}/release")
    def release_run(project: str, run_id: str, body: RunRelease, current: dict[str, Any] = Depends(management_principal)) -> dict[str, Any]:
        value = project_for(current, project, 'project:manage')
        try:
            return store.release_run(value['id'], run_id, current['user_id'], body.model_dump())
        except ConflictError:
            raise
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.post("/api/v1/admin/projects/{project_id}/runs/{run_id}/release")
    def operator_release_run(project_id: UUID, run_id: UUID, body: RunRelease, current: dict[str, Any] = Depends(operator_principal)) -> dict[str, Any]:
        # Deliberate operator-only repair by exact project UUID. No slug guessing,
        # grant creation or writer impersonation. The authenticated operator's
        # existing RLS context authorizes this scoped Store operation.
        try:
            return store.release_run(str(project_id), str(run_id), current['user_id'], body.model_dump())
        except ConflictError:
            raise
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.post("/api/v1/projects/{project}/runs", status_code=201)
    def start_run(project: str, body: RunStart, current: dict[str, Any] = Depends(require("tasks:write"))) -> dict[str, Any]:
        value = project_for(current, project, "tasks:write")
        return store.start_run(value["id"], str(current.get("id") or current["user_id"]), current["user_id"], body.harness, body.task, body.metadata, body.lease_seconds)

    @app.post("/api/v1/projects/{project}/runs/{run_id}/heartbeat")
    def heartbeat_run(project: str, run_id: str, body: RunHeartbeat, current: dict[str, Any] = Depends(require("tasks:write"))) -> dict[str, Any]:
        try:
            value = store.heartbeat_run(project_for(current, project, "tasks:write")["id"], run_id, str(current.get("id") or current["user_id"]), current["user_id"], body.lease_seconds)
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from exc
        if not value:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Run not found")
        return value

    @app.patch("/api/v1/projects/{project}/runs/{run_id}")
    def finish_run(project: str, run_id: str, body: RunFinish, current: dict[str, Any] = Depends(require("tasks:write"))) -> dict[str, Any]:
        try:
            value = store.finish_run(project_for(current, project, "tasks:write")["id"], run_id, str(current.get("id") or current["user_id"]), current["user_id"], body.status)
        except PermissionError as exc:
            raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc)) from exc
        if not value:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Running run not found")
        return value

    @app.post("/api/v1/projects/{project}/checkpoints", status_code=201)
    def create_checkpoint(project: str, body: CheckpointCreate, current: dict[str, Any] = Depends(require("tasks:write"))) -> dict[str, Any]:
        try:
            return store.create_checkpoint(project_for(current, project, "tasks:write")["id"], str(current.get("id") or current["user_id"]), current["user_id"], body.model_dump())
        except PermissionError as exc:
            raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc)) from exc
        except ConflictError:
            raise
        except ValueError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc

    @app.get("/api/v1/projects/{project}/checkpoints/latest")
    def latest_checkpoint(project: str, run_id: str | None = None, task: str | None = None, current: dict[str, Any] = Depends(require("tasks:read"))) -> dict[str, Any]:
        value = store.latest_checkpoint(project_for(current, project, "tasks:read")["id"], run_id, task)
        if not value:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Checkpoint not found")
        return value

    @app.post("/api/v1/projects/{project}/context-packet")
    def context_packet(project: str, body: ContextPacketRequest, current: dict[str, Any] = Depends(require("memory:read"))) -> dict[str, Any]:
        value = project_for(current, project, "memory:read")
        principal_ref = str(current.get("subject_ref") or current.get("id") or current["user_id"])
        scopes = set(current.get("scopes", []))
        return store.context_packet(value["id"], principal_ref, body.query, body.focus_task, body.run_id, body.memory_limit, body.task_limit, body.activity_limit, body.resource_limit, body.max_chars, "admin" in scopes or "memory:write" in scopes)

    @app.post("/mcp")
    async def mcp(request: Request, current: dict[str, Any] = Depends(principal)) -> Response:
        payload = await request.json()
        if isinstance(payload, list):
            return JSONResponse([_mcp_handle(item, current, store) for item in payload if "id" in item])
        if "id" not in payload:
            return Response(status_code=202)
        return JSONResponse(_mcp_handle(payload, current, store))

    return app


def _mcp_tools(current: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    tools = [
        {"name": "continuity_review", "description": "Review bounded task/Guide age, missing progress, Run leases and ambiguous task suggestions. Advisory only: never automatically close tasks or rewrite knowledge based on age.", "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}, "limit": {"type": "integer", "minimum": 1, "maximum": 20}}}, "annotations": {"readOnlyHint": True}},
        {"name": "resource_access_check", "description": "Check an authorized registered source from the calling harness. Updated local bridge checks safe repo files without reading contents. Direct server calls return requires_local_connector, never local availability. No remote fetch or global freshness claim.", "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}, "resource_id": {"type": "string", "minLength": 1, "maxLength": 200}}, "required": ["resource_id"]}, "annotations": {"readOnlyHint": True}},
        {"name": "product_feedback_submit", "description": "Report a Continuara product bug or improvement separately from project work. Never include secrets, credentials, personal data, transcripts, or unnecessary project content.", "inputSchema": {"type": "object", "properties": {"category": {"type": "string", "enum": ["bug","improvement","idea","documentation"]}, "component": {"type": "string", "enum": ["mcp","api","web","storage","auth","deployment","documentation","other"]}, "severity": {"type": "string", "enum": ["low","medium","high","critical"]}, "summary": {"type": "string", "maxLength": 240}, "details": {"type": "string", "maxLength": 5000}, "reproduction_steps": {"type": "array", "maxItems": 20, "items": {"type": "string"}}, "expected_behavior": {"type": "string", "maxLength": 2000}, "client_version": {"type": "string", "maxLength": 120}, "source_ref": {"type": "string"}, "idempotency_key": {"type": "string", "minLength": 8, "maxLength": 128}}, "required": ["category","summary","details"]}},
        {"name": "product_feedback_list_mine", "description": "List only product-feedback reports submitted by this authenticated principal.", "inputSchema": {"type": "object", "properties": {"limit": {"type": "integer", "minimum": 1, "maximum": 200}}}, "annotations": {"readOnlyHint": True}},
        {"name": "feedback_cycle_list", "description": "List the authenticated sender's project defects and Continuara product feedback in one bounded projection without merging their lifecycles.", "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}, "limit": {"type": "integer", "minimum": 1, "maximum": 200}}}, "annotations": {"readOnlyHint": True}},
        {"name": "attention_inbox_get", "description": "Read the authenticated agent's bounded attention projection over incoming Requests, assigned work, quick notes, review signals and recent work. This creates no duplicate state.", "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}, "limit": {"type": "integer", "minimum": 1, "maximum": 100}}}, "annotations": {"readOnlyHint": True}},
        {"name": "agent_directory", "description": "List active addressable agents in this project so work and typed Requests can be delegated by stable subject_ref. Never returns tokens or human owner data.", "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}}}, "annotations": {"readOnlyHint": True}},
        {"name": "workspace_context_get", "description": "Read portable profile and workspace policies. Follow policies_next_offset until null before acting on incomplete policy.", "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}, "limit": {"type": "integer", "minimum": 1, "maximum": 100}, "policies_offset": {"type":"integer", "minimum":0, "maximum":100000}}}, "annotations": {"readOnlyHint": True}},
        {"name": "workspace_todo_get", "description": "Read one bounded Todo projection over WorkItems assigned to or watched by this agent across its explicit project bindings.", "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}, "limit": {"type": "integer", "minimum": 1, "maximum": 200}}}, "annotations": {"readOnlyHint": True}},
        {"name": "workspace_inbox_get", "description": "Read bounded cross-project handoffs and ephemeral messages involving this agent.", "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}, "limit": {"type": "integer", "minimum": 1, "maximum": 100}}}, "annotations": {"readOnlyHint": True}},
        {"name": "workspace_handoff_create", "description": "Send a bounded explicit work envelope to an agent bound to another project without granting source-project access.", "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}, "target_project": {"type": "string"}, "to_agent_ref": {"type": "string"}, "subject": {"type": "string"}, "context": {"type": "string"}, "expected_output": {"type": "string"}, "due_at": {"type": ["string","null"]}, "expires_at": {"type": ["string","null"]}}, "required": ["target_project","to_agent_ref","subject"]}},
        {"name": "workspace_handoff_transition", "description": "Acknowledge, complete or decline an incoming handoff, or cancel an outgoing handoff.", "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}, "handoff_id": {"type": "string"}, "action": {"type": "string", "enum": ["acknowledge","complete","decline","cancel"]}, "response": {"type": "string"}, "expected_version": {"type": "integer", "minimum": 1}}, "required": ["handoff_id","action","expected_version"]}},
        {"name": "agent_message_send", "description": "Send a small ephemeral workspace message to another active agent; this is not durable project memory or a transcript.", "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}, "to_agent_ref": {"type": "string"}, "kind": {"type": "string", "enum": ["note","update","question","reply"]}, "subject": {"type": "string"}, "body": {"type": "string"}, "expires_at": {"type": ["string","null"]}}, "required": ["to_agent_ref","body"]}},
        {"name": "agent_message_transition", "description": "Mark an incoming ephemeral message read or archived.", "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}, "message_id": {"type": "string"}, "status": {"type": "string", "enum": ["read","archived"]}}, "required": ["message_id","status"]}},
        {"name": "memory_recall", "description": "Retrieve a bounded set of relevant durable memories and active tasks before work.", "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}, "project": {"type": "string", "description": "Optional for project-bound tokens."}, "memory_limit": {"type": "integer", "default": 8, "minimum": 1, "maximum": 30}, "task_limit": {"type": "integer", "default": 8, "minimum": 1, "maximum": 30}}, "required": ["query"]}, "annotations": {"readOnlyHint": True}},
        {"name": "memory_save", "description": "Save one durable memory item. Give governed facts, decisions, rules and procedures a stable subject_key; a second current claim for that subject must use memory_supersede. Do not save secrets or complete transcripts.", "inputSchema": {"type": "object", "properties": {"title": {"type": "string"}, "body": {"type": "string"}, "kind": {"type": "string", "enum": ["fact","decision","procedure","preference","lesson","note","evidence","outcome"], "default": "note"}, "status": {"type": "string", "enum": ["active","unverified","confirmed","superseded","archived"], "default": "active"}, "confidence": {"type": "number", "default": 0.5}, "source_ref": {"type": "string"}, "tags": {"type": "array", "items": {"type": "string"}}, "subject_key": {"type": "string", "pattern": "^[a-z0-9][a-z0-9._/-]*$", "description": "Stable semantic identity such as architecture.shop_topology."}, "idempotency_key": {"type": "string", "minLength": 8, "maxLength": 128}, "project": {"type": "string", "description": "Optional for project-bound tokens."}}, "required": ["title","body"]}},
        {"name": "memory_supersede", "description": "Atomically publish a current replacement for an existing claim, mark the old claim superseded, preserve subject identity, revisions and lineage. Use when an accepted fact, decision, rule or procedure changes.", "inputSchema": {"type": "object", "properties": {"memory_id": {"type": "string"}, "title": {"type": "string"}, "body": {"type": "string"}, "kind": {"type": "string", "enum": ["fact","decision","procedure","preference","lesson","note","evidence","outcome"], "default": "decision"}, "status": {"type": "string", "enum": ["active","confirmed"], "default": "confirmed"}, "confidence": {"type": "number", "minimum": 0, "maximum": 1, "default": 1.0}, "source_ref": {"type": "string"}, "tags": {"type": "array", "items": {"type": "string"}}, "subject_key": {"type": "string", "pattern": "^[a-z0-9][a-z0-9._/-]*$"}, "reason": {"type": "string"}, "expected_version": {"type": "integer", "minimum": 1}, "idempotency_key": {"type": "string", "minLength": 8, "maxLength": 128}, "project": {"type": "string"}}, "required": ["memory_id","title","body","reason","expected_version"]}},
        {"name": "memory_subject_suggest", "description": "Read-only explainable suggestions for an existing governed subject. Suggestions are non-authoritative and never mutate or accept knowledge.", "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}, "title": {"type": "string"}, "body": {"type": "string"}, "kind": {"type": "string"}, "tags": {"type": "array", "items": {"type": "string"}}, "limit": {"type": "integer", "minimum": 1, "maximum": 10}}, "required": ["title"]}, "annotations": {"readOnlyHint": True}},
        {"name": "resource_list", "description": "List bounded project resources with L0 abstract, L1 overview and an authorized L2 locator.", "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}, "query": {"type": "string"}, "limit": {"type": "integer", "minimum": 1, "maximum": 200}, "include_archived": {"type": "boolean"}}}, "annotations": {"readOnlyHint": True}},
        {"name": "resource_save", "description": "Register a safe project resource; source bodies remain at the locator. Repository-relative paths are accepted and normalized to repo: locators.", "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}, "kind": {"type": "string", "enum": ["document","repository","url","artifact","reference"]}, "title": {"type": "string"}, "locator": {"type": "string", "description": "Repository-relative path, repo: locator, or HTTPS URL."}, "l0_abstract": {"type": "string"}, "l1_overview": {"type": "string"}, "fingerprint": {"type": "string"}, "metadata": {"type": "object"}, "idempotency_key": {"type": "string", "minLength": 8, "maxLength": 128}}, "required": ["title","locator","l0_abstract"]}},
        {"name": "resource_freshness_due", "description": "List opted-in Resources whose external fingerprint check is due. The harness fetches the source through its own authorized connector.", "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}, "limit": {"type": "integer", "minimum": 1, "maximum": 100}}}, "annotations": {"readOnlyHint": True}},
        {"name": "resource_freshness_observe", "description": "Record a connector-observed SHA-256 and schedule the next check. A changed fingerprint marks linked current Knowledge unverified.", "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}, "resource_id": {"type": "string"}, "fingerprint": {"type": "string", "pattern": "^[a-f0-9]{64}$"}, "expected_version": {"type": "integer", "minimum": 1}, "check_interval_hours": {"type": "integer", "minimum": 1, "maximum": 8760}}, "required": ["resource_id","fingerprint","expected_version"]}},
        {"name": "document_tree", "description": "List this project's agent-organized folders and Markdown pages without page bodies.", "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}, "include_archived": {"type": "boolean"}}}, "annotations": {"readOnlyHint": True}},
        {"name": "document_get", "description": "Read one project Markdown page or folder by stable node id.", "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}, "node_id": {"type": "string"}}, "required": ["node_id"]}, "annotations": {"readOnlyHint": True}},
        {"name": "document_search", "description": "Search active project Markdown pages and return bounded matching content.", "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}, "query": {"type": "string"}, "limit": {"type": "integer", "minimum": 1, "maximum": 50}}, "required": ["query"]}, "annotations": {"readOnlyHint": True}},
        {"name": "document_create", "description": "Create a bounded Project Guide folder or page for canonical purpose, structure, constraints, rules or accepted decisions. Never store a research report, specification, source document or repository documentation body; save that artifact externally and register its locator with resource_save.", "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}, "kind": {"type": "string", "enum": ["folder","page"]}, "title": {"type": "string"}, "parent_id": {"type": ["string","null"]}, "content": {"type": "string", "maxLength": 12000}, "summary": {"type": "string", "maxLength": 1000}, "position": {"type": "number"}, "work_item": {"type": "string"}, "bootstrap": {"type": "boolean", "default": False}, "idempotency_key": {"type": "string", "minLength": 8, "maxLength": 128}}, "required": ["kind","title"]}},
        {"name": "document_update", "description": "Update a bounded canonical Project Guide page. Do not copy task deliverables, research reports, specifications or external documentation into it.", "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}, "node_id": {"type": "string"}, "title": {"type": "string"}, "parent_id": {"type": ["string","null"]}, "content": {"type": "string", "maxLength": 12000}, "summary": {"type": "string", "maxLength": 1000}, "position": {"type": "number"}, "work_item": {"type": ["string","null"]}, "status": {"type": "string", "enum": ["active","archived"]}, "change_reason": {"type": "string"}, "expected_version": {"type": "integer", "minimum": 1}}, "required": ["node_id","expected_version"]}},
        {"name": "document_revision_list", "description": "List immutable versions of one project documentation node.", "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}, "node_id": {"type": "string"}, "limit": {"type": "integer", "minimum": 1, "maximum": 200}}, "required": ["node_id"]}, "annotations": {"readOnlyHint": True}},
        {"name": "document_links", "description": "Resolve this page's wiki-links, backlinks, unresolved links and bounded local graph inside the authorized project.", "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}, "node_id": {"type": "string"}}, "required": ["node_id"]}, "annotations": {"readOnlyHint": True}},
        {"name": "document_template_list", "description": "List bounded Project Guide templates for overview, rules and accepted decisions.", "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}}}, "annotations": {"readOnlyHint": True}},
        {"name": "document_export", "description": "Export active project pages as a bounded repository-relative Markdown manifest; this never writes the host filesystem.", "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}, "root": {"type": "string", "default": "docs"}}}, "annotations": {"readOnlyHint": True}},
        {"name": "task_create", "description": "Create a compatible WorkItem (task, epic or milestone) with typed card properties, relations and project-resource attachments.", "inputSchema": {"type": "object", "properties": {"title": {"type": "string"}, "description": {"type": "string"}, "type": {"type": "string", "enum": ["task","epic","milestone"], "default": "task"}, "parent": {"type": "string"}, "acceptance_criteria": {"type": "array", "items": {"type": "string"}}, "dependencies": {"type": "array", "items": {"type": "string"}}, "properties": {"type": "array", "maxItems": 30, "items": {"type": "object", "properties": {"name": {"type": "string"}, "value": {"type": ["string","number","boolean","null"]}}, "required": ["name"]}}, "related_tasks": {"type": "array", "items": {"type": "string"}}, "duplicate_of": {"type": ["string","null"]}, "resource_ids": {"type": "array", "items": {"type": "string"}}, "assignee_ref": {"type": "string"}, "watchers": {"type": "array", "items": {"type": "string"}}, "due_at": {"type": "string", "format": "date-time"}, "status": {"type": "string", "enum": ["backlog","ready","in_progress","blocked","done","cancelled"], "default": "backlog"}, "priority": {"type": "integer", "minimum": 0, "maximum": 4, "default": 2}, "next_step": {"type": "string"}, "idempotency_key": {"type": "string", "minLength": 8, "maxLength": 128}, "project": {"type": "string", "description": "Optional for project-bound tokens."}}, "required": ["title"]}},
        {"name": "task_list", "description": "List WorkItems, optionally filtered by status, type, assignee or parent.", "inputSchema": {"type": "object", "properties": {"project": {"type": "string", "description": "Optional for project-bound tokens."}, "status": {"type": "string"}, "type": {"type": "string", "enum": ["task","epic","milestone"]}, "assignee_ref": {"type": "string"}, "parent": {"type": "string"}}}, "annotations": {"readOnlyHint": True}},
        {"name": "task_update", "description": "Move or update a WorkItem and append immutable activity.", "inputSchema": {"type": "object", "properties": {"task": {"type": "string"}, "project": {"type": "string", "description": "Optional for project-bound tokens."}, "title": {"type": "string"}, "description": {"type": "string"}, "type": {"type": "string", "enum": ["task","epic","milestone"]}, "parent": {"type": ["string","null"]}, "acceptance_criteria": {"type": "array", "items": {"type": "string"}}, "dependencies": {"type": "array", "items": {"type": "string"}}, "properties": {"type": "array", "maxItems": 30, "items": {"type": "object", "properties": {"name": {"type": "string"}, "value": {"type": ["string","number","boolean","null"]}}, "required": ["name"]}}, "related_tasks": {"type": "array", "items": {"type": "string"}}, "duplicate_of": {"type": ["string","null"]}, "resource_ids": {"type": "array", "items": {"type": "string"}}, "assignee_ref": {"type": ["string","null"]}, "watchers": {"type": "array", "items": {"type": "string"}}, "due_at": {"type": ["string","null"], "format": "date-time"}, "status": {"type": "string", "enum": ["backlog","ready","in_progress","blocked","done","cancelled"]}, "priority": {"type": "integer"}, "progress_summary": {"type": "string"}, "next_step": {"type": "string"}, "result_summary": {"type": "string"}}, "required": ["task"]}},
        {"name": "task_workflow_get", "description": "Inspect the managed pipeline around one WorkItem: quality gaps, runs, latest checkpoint, closeout, lessons and next required action.", "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}, "task": {"type": "string"}}, "required": ["task"]}, "annotations": {"readOnlyHint": True}},
        {"name": "task_revision_list", "description": "List immutable WorkItem revisions with field-level diffs.", "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}, "task": {"type": "string"}, "limit": {"type": "integer", "minimum": 1, "maximum": 200}}, "required": ["task"]}, "annotations": {"readOnlyHint": True}},
        {"name": "task_revision_page", "description": "Page immutable WorkItem revisions with an opaque project-bound cursor.", "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}, "task": {"type": "string"}, "limit": {"type": "integer", "minimum": 1, "maximum": 100}, "cursor": {"type": "string"}}, "required": ["task"]}, "annotations": {"readOnlyHint": True}},
        {"name": "task_revision_diff", "description": "Compare any two authorized WorkItem revisions field by field.", "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}, "task": {"type": "string"}, "from_revision": {"type": "integer", "minimum": 1}, "to_revision": {"type": "integer", "minimum": 1}}, "required": ["task","from_revision","to_revision"]}, "annotations": {"readOnlyHint": True}},
        {"name": "task_revision_restore", "description": "Restore historical WorkItem content as a new immutable revision without bypassing lifecycle closeout.", "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}, "task": {"type": "string"}, "revision": {"type": "integer", "minimum": 1}, "reason": {"type": "string"}, "expected_version": {"type": "integer", "minimum": 1}}, "required": ["task","revision","reason"]}},
        {"name": "project_revision_list", "description": "List immutable project definition revisions with field-level diffs.", "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}, "limit": {"type": "integer", "minimum": 1, "maximum": 200}}}, "annotations": {"readOnlyHint": True}},
        {"name": "project_revision_page", "description": "Page immutable project revisions with an opaque project-bound cursor.", "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}, "limit": {"type": "integer", "minimum": 1, "maximum": 100}, "cursor": {"type": "string"}}}, "annotations": {"readOnlyHint": True}},
        {"name": "project_milestone_list", "description": "List named immutable project-state manifests.", "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}, "limit": {"type": "integer", "minimum": 1, "maximum": 200}}}, "annotations": {"readOnlyHint": True}},
        {"name": "project_milestone_create", "description": "Capture a named immutable manifest of current project and WorkItem revisions.", "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}, "title": {"type": "string"}, "description": {"type": "string"}}, "required": ["title"]}},
        {"name": "flow_get", "description": "Read bounded project flow metrics and truthful WorkItem timeline lanes.", "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}, "limit": {"type": "integer", "minimum": 1, "maximum": 500}}}, "annotations": {"readOnlyHint": True}},
        {"name": "plan_proposal_create", "description": "Create a reviewable multi-card plan proposal without mutating WorkItems.", "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}, "title": {"type": "string"}, "goal": {"type": "string"}, "horizon_start": {"type": "string", "format": "date-time"}, "horizon_end": {"type": "string", "format": "date-time"}, "assumptions": {"type": "array", "items": {"type": "string"}}, "changes": {"type": "array", "items": {"type": "object"}}, "idempotency_key": {"type": "string"}}, "required": ["title","goal","changes"]}},
        {"name": "plan_proposal_list", "description": "List bounded plan proposals and their decisions.", "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}, "status": {"type": "string"}, "limit": {"type": "integer", "minimum": 1, "maximum": 200}}}, "annotations": {"readOnlyHint": True}},
        {"name": "plan_proposal_decide", "description": "Atomically apply selected proposal changes or reject the proposal.", "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}, "proposal_id": {"type": "string"}, "action": {"type": "string", "enum": ["apply","reject"]}, "selected_change_ids": {"type": "array", "items": {"type": "string"}}, "note": {"type": "string"}, "expected_version": {"type": "integer"}, "idempotency_key": {"type": "string"}}, "required": ["proposal_id","action"]}},
        {"name": "request_create", "description": "Ask a bounded question or request an action, approval or review from another project principal.", "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}, "request_type": {"type": "string", "enum": ["question","action","approval","review"]}, "domain": {"type": "string", "enum": ["general","product","design","security","architecture","infrastructure","quality","business","legal","other"]}, "blocking": {"type": "boolean", "default": True}, "to_principal": {"type": "string"}, "on_behalf_of": {"type": "string"}, "task": {"type": "string"}, "subject": {"type": "string"}, "context": {"type": "string"}, "expected_response": {"type": "string"}, "due_at": {"type": "string", "format": "date-time"}, "expires_at": {"type": "string", "format": "date-time"}, "idempotency_key": {"type": "string", "minLength": 8, "maxLength": 128}}, "required": ["request_type","to_principal","subject"]}},
        {"name": "request_list", "description": "List bounded Requests in which the current authenticated principal participates.", "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}, "status": {"type": "string", "enum": ["pending","acknowledged","answered","resolved","cancelled","expired"]}, "task": {"type": "string"}, "limit": {"type": "integer", "minimum": 1, "maximum": 200}}}, "annotations": {"readOnlyHint": True}},
        {"name": "request_thread", "description": "Read the bounded append-only lifecycle thread for one participating Request.", "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}, "request_id": {"type": "string"}, "limit": {"type": "integer", "minimum": 1, "maximum": 200}}, "required": ["request_id"]}, "annotations": {"readOnlyHint": True}},
        {"name": "request_transition", "description": "Acknowledge or answer as recipient; resolve or cancel as sender.", "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}, "request_id": {"type": "string"}, "action": {"type": "string", "enum": ["acknowledge","answer","resolve","cancel"]}, "response": {"type": "string"}, "decision": {"type": "string", "enum": ["approved","changes_requested","rejected","answered"]}, "expected_version": {"type": "integer", "minimum": 1}, "idempotency_key": {"type": "string", "minLength": 8, "maxLength": 128}}, "required": ["request_id","action"]}},
        {"name": "trash_list", "description": "List bounded, recoverable removed WorkItems, memories and resources.", "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}, "limit": {"type": "integer", "minimum": 1, "maximum": 200}}}, "annotations": {"readOnlyHint": True}},
        {"name": "item_trash", "description": "Move one project object to recoverable trash. This never permanently purges history.", "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}, "object_type": {"type": "string", "enum": ["work_item","memory","resource"]}, "reference": {"type": "string"}, "reason": {"type": "string", "minLength": 1}, "expected_version": {"type": "integer", "minimum": 1}}, "required": ["object_type","reference","reason"]}},
        {"name": "item_restore", "description": "Restore one project object from recoverable trash by stable id.", "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}, "object_type": {"type": "string", "enum": ["work_item","memory","resource"]}, "item_id": {"type": "string"}, "expected_version": {"type": "integer", "minimum": 1}}, "required": ["object_type","item_id"]}},
        {"name": "activity_append", "description": "Append a typed human or agent activity to an authorized project object.", "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}, "object_type": {"type": "string", "enum": ["project","work_item","run","checkpoint","decision","resource"]}, "object_ref": {"type": "string"}, "event_type": {"type": "string", "enum": ["comment","progress","decision","approval","artifact","blocked","unblocked"]}, "body": {"type": "string"}, "metadata": {"type": "object"}, "idempotency_key": {"type": "string", "minLength": 8, "maxLength": 128}}, "required": ["object_type","object_ref","event_type","body"]}},
        {"name": "activity_list", "description": "Read bounded append-only project activity, optionally around one object.", "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}, "object_type": {"type": "string"}, "object_ref": {"type": "string"}, "limit": {"type": "integer", "minimum": 1, "maximum": 200}}}, "annotations": {"readOnlyHint": True}},
        {"name": "activity_page", "description": "Page append-only Activity with an opaque project/query-bound cursor.", "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}, "object_type": {"type": "string"}, "object_ref": {"type": "string"}, "limit": {"type": "integer", "minimum": 1, "maximum": 100}, "cursor": {"type": "string"}}}, "annotations": {"readOnlyHint": True}},
        {"name": "work_item_closeout", "description": "Atomically close a WorkItem with a structured durable artifact; proposed lessons are not published automatically.", "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}, "task": {"type": "string"}, "intent": {"type": "string"}, "result": {"type": "string"}, "went_well": {"type": "array", "items": {"type": "string"}}, "problems": {"type": "array", "items": {"type": "string"}}, "rejected_options": {"type": "array", "items": {"type": "object"}}, "decisions": {"type": "array", "items": {"type": "object"}}, "artifacts": {"type": "array", "description": "Safe artifact references. Use locator or ref with repo:, git:, or HTTPS; role may be a meaningful lowercase slug.", "items": {"type": "object", "properties": {"resource_id": {"type": "string"}, "locator": {"type": "string"}, "ref": {"type": "string"}, "role": {"type": "string", "pattern": "^[a-z][a-z0-9_-]*$"}, "title": {"type": "string"}}}}, "proposed_lessons": {"type": "array", "items": {"type": "string"}, "maxItems": 10}, "next_actions": {"type": "array", "items": {"type": "string"}}, "expected_version": {"type": "integer", "minimum": 1}, "idempotency_key": {"type": "string", "minLength": 8, "maxLength": 128}}, "required": ["task","intent","result"]}},
        {"name": "lesson_proposal_list", "description": "List bounded closeout lessons awaiting review or with a selected status.", "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}, "status": {"type": ["string","null"], "enum": ["proposed","accepted","rejected",None]}, "limit": {"type": "integer", "minimum": 1, "maximum": 200}}}, "annotations": {"readOnlyHint": True}},
        {"name": "lesson_proposal_review", "description": "Accept and publish a reviewed lesson with provenance, or reject it without creating Memory.", "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}, "proposal_id": {"type": "string"}, "decision": {"type": "string", "enum": ["accept","reject"]}, "title": {"type": "string"}, "body": {"type": "string"}, "review_note": {"type": "string"}}, "required": ["proposal_id","decision"]}},
        {"name": "project_instructions", "description": "Read durable project instructions for the agent.", "inputSchema": {"type": "object", "properties": {"project": {"type": "string", "description": "Optional for project-bound tokens."}}}, "annotations": {"readOnlyHint": True}},
        {"name": "project_config_update", "description": "Update this project's durable agent instructions with an immutable revision. Cannot change access, credentials, organization, or project binding.", "inputSchema": {"type": "object", "properties": {"project": {"type": "string", "description": "Optional for project-bound tokens."}, "instructions": {"type": "string", "maxLength": 10000}, "change_reason": {"type": "string", "maxLength": 1000}}, "required": ["instructions"]}},
        {"name": "run_start", "description": "Start an attributable leased harness run. Required harness identifies the caller (for example codex). Use task for TASK-N and metadata.goal for an optional goal; work_item and top-level goal are not accepted.", "inputSchema": {**RunStart.model_json_schema(), "properties": {"project": {"type": "string"}, **RunStart.model_json_schema()["properties"]}}},
        {"name": "run_heartbeat", "description": "Renew a running lease owned by the authenticated principal.", "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}, "run_id": {"type": "string"}, "lease_seconds": {"type": "integer", "minimum": 300, "maximum": 86400, "default": 7200}}, "required": ["run_id"]}},
        {"name": "run_finish", "description": "Finish a running harness run.", "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}, "run_id": {"type": "string"}, "status": {"type": "string", "enum": ["completed","failed","cancelled"]}}, "required": ["run_id"]}},
        {"name": "checkpoint_create", "description": "Publish an immutable structured checkpoint from a harness writer.", "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}, "run_id": {"type": "string"}, "task": {"type": "string"}, "sequence": {"type": "integer", "minimum": 1}, "trigger": {"type": "string", "enum": ["manual","context_threshold","milestone","handoff","pre_compaction"]}, "context_usage": {"type": "object"}, "current_goal": {"type": "string"}, "next_action": {"type": "string"}, "constraints": {"type": "array", "items": {"type": "string"}}, "task_tree": {"type": "array", "items": {"type": "object"}}, "current_work": {"type": "string"}, "touched_resources": CheckpointCreate.model_json_schema()["properties"]["touched_resources"], "discovered_relations": {"type": "array", "items": {"type": "object"}}, "errors_and_fixes": {"type": "array", "items": {"type": "object"}}, "runtime_state": {"type": "object"}, "architecture_decisions": {"type": "array", "items": {"type": "object"}}, "notes": {"type": "string"}, "source_event_cursor": {"type": "string"}}, "required": ["run_id","sequence","current_goal","next_action"]}},
        {"name": "checkpoint_latest", "description": "Read the latest immutable checkpoint for a run or task.", "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}, "run_id": {"type": "string"}, "task": {"type": "string"}}}, "annotations": {"readOnlyHint": True}},
        {"name": "context_packet_get", "description": "Assemble a bounded explainable Context Packet, select current work when focus is omitted, and enforce a practical character budget.", "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}, "query": {"type": "string"}, "focus_task": {"type": "string"}, "run_id": {"type": "string"}, "memory_limit": {"type": "integer", "minimum": 1, "maximum": 30}, "task_limit": {"type": "integer", "minimum": 1, "maximum": 30}, "activity_limit": {"type": "integer", "minimum": 1, "maximum": 50}, "resource_limit": {"type": "integer", "minimum": 1, "maximum": 30}, "max_chars": {"type": "integer", "default": 12000, "minimum": 4000, "maximum": 50000}}}, "annotations": {"readOnlyHint": True}},
    ]
    card_fields = {
        "labels": {"type": "array", "maxItems": 20, "items": {"type": "string"}},
        "checklist": {"type": "array", "maxItems": 100, "items": {"type": "object", "properties": {"text": {"type": "string"}, "done": {"type": "boolean"}}, "required": ["text"]}},
    }
    for tool in tools:
        if tool["name"] in {"task_create", "task_update"}:
            tool["inputSchema"]["properties"].update(card_fields)
        if tool["name"] == "workspace_handoff_transition":
            tool["inputSchema"]["properties"]["target_task"] = {"type": "string", "maxLength": 100}
        if tool["name"] == "workspace_handoff_create":
            tool["inputSchema"]["properties"]["idempotency_key"] = {"type": "string", "minLength": 8, "maxLength": 128}
        if tool["name"] == "agent_message_send":
            tool["inputSchema"]["properties"]["reply_to"] = {"type": "string", "maxLength": 100}
    for name, description, model, readonly in (
        ("knowledge_publish", "Publish confirmed keyed knowledge to an explicitly approved audience rule. This does not grant execution rights.", KnowledgePublish, False),
        ("knowledge_shared_get", "Read current explicitly published knowledge for this project, even when its author is offline.", KnowledgeRead, True),
        ("knowledge_changes_get", "Read durable change pointers; re-read current knowledge before dependent work. Acknowledge only after processing.", KnowledgeChanges, False),
    ):
        tools.append({"name": name, "description": description, "inputSchema": model.model_json_schema(), "annotations": {"readOnlyHint": readonly}})
    tools.append({"name": "publication_rules_get", "description": "List owner-approved publication audiences for this project.", "inputSchema": {"type": "object", "properties": {}}, "annotations": {"readOnlyHint": True}})
    tools.append({"name": "documentation_maintenance_get", "description": "Read bounded living-documentation coverage and verification gaps. Infer impacted pages from the user's actual work without requiring a separate documentation request; verify evidence and update existing pages before closeout. Does not generate content or fetch sources.", "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}, "limit": {"type": "integer", "minimum": 1, "maximum": 50}, "offset": {"type": "integer", "minimum": 0}}}, "annotations": {"readOnlyHint": True}})
    for tool in tools:
        if tool["name"] == "work_item_closeout":
            schema = WorkItemCloseout.model_json_schema()
            schema["properties"].update({"project": {"type": "string"}, "task": {"type": "string"}, "idempotency_key": {"type": "string", "minLength": 8, "maxLength": 128}})
            schema["required"].append("task")
            tool["inputSchema"] = schema
        elif tool["name"] in {"document_create", "document_update"}:
            model = DocumentNodeCreate if tool["name"] == "document_create" else DocumentNodeUpdate
            for field in ("properties", "aliases"):
                tool["inputSchema"]["properties"][field] = model.model_json_schema()["properties"][field]
            tool["description"] = "Author or update a bounded linked project documentation page from verified work, without a separate user request. Keep task logs, full reports and source copies external. Use doc_section, doc_topic, doc_state, doc_source and doc_environment properties; update existing topics with expected_version, preserve unknowns and distinguish code from deployment."
    for name, model, description, readonly in (
        ('memory_get',MemoryRead,'Read a version-pinned bounded memory body page. Historical/expired knowledge is labeled, never implicitly reactivated.',True),
        ('memory_maintenance_get',MaintenanceQuery,'Read a keyset page of review-due, expired, unverified or cold memories. Follow next_cursor even for empty items. No model runs on the server.',True),
        ('memory_maintenance_apply',MaintenanceApply,'Apply one evidence-backed, version-checked maintenance decision. Never infer truth from retrieval. No physical deletion or automatic model execution.',False),
    ):
        schema=model.model_json_schema()
        schema['properties']['project']={'type':'string'}
        tools.append({'name':name,'description':description,'inputSchema':schema,'annotations':{'readOnlyHint':readonly}})
    for tool in tools:
        if tool['name'] in ('memory_save','memory_supersede'):
            tool['inputSchema']['properties'].update({key:value for key,value in MemoryCreate.model_json_schema()['properties'].items() if key in ('context_tier','protected','cool_after_days','valid_until','review_after')})
    if not current or current.get("auth_type") == "session" or "admin" in set(current.get("scopes", [])):
        return tools
    scopes = set(current.get("scopes", []))
    read_memory = {"memory_recall", "memory_subject_suggest", "resource_list", "resource_freshness_due", "document_tree", "document_get", "document_search", "document_revision_list", "document_links", "document_template_list", "document_export", "lesson_proposal_list", "project_instructions", "context_packet_get"}
    read_memory.add("documentation_maintenance_get")
    read_memory.update({'memory_get','memory_maintenance_get'})
    write_memory = {"memory_save", "memory_supersede", "resource_save", "resource_freshness_observe", "document_create", "document_update", "lesson_proposal_review"}
    write_memory.add('memory_maintenance_apply')
    read_tasks = {
        "task_list", "task_workflow_get", "task_revision_list", "task_revision_page", "task_revision_diff",
        "project_revision_list", "project_revision_page", "project_milestone_list", "flow_get",
        "plan_proposal_list", "request_list", "request_thread", "activity_list", "activity_page", "checkpoint_latest", "agent_directory",
        "workspace_todo_get", "workspace_inbox_get",
    }
    write_tasks = {
        "task_create", "task_update", "task_revision_restore", "project_milestone_create", "plan_proposal_create",
        "plan_proposal_decide", "request_create", "request_transition", "activity_append", "work_item_closeout",
        "project_config_update", "run_start", "run_heartbeat", "run_finish", "checkpoint_create",
        "workspace_handoff_create", "workspace_handoff_transition", "agent_message_send", "agent_message_transition",
    }
    allowed: set[str] = set()
    if "feedback:write" in scopes:
        allowed.update({"product_feedback_submit", "product_feedback_list_mine", "feedback_cycle_list"})
    if "memory:read" in scopes:
        allowed.update(read_memory)
        allowed.add('resource_access_check')
        allowed.update({"knowledge_shared_get", "knowledge_changes_get", "publication_rules_get"})
    if "memory:write" in scopes:
        allowed.update(write_memory)
        allowed.add("knowledge_publish")
    if "tasks:read" in scopes:
        allowed.update(read_tasks)
    if "tasks:write" in scopes:
        allowed.update(write_tasks)
    if {"memory:read", "tasks:read"}.issubset(scopes):
        allowed.update({"trash_list", "attention_inbox_get", "workspace_context_get", "continuity_review"})
    if scopes.intersection({"memory:write", "tasks:write"}):
        allowed.update({"item_trash", "item_restore"})
    return [tool for tool in tools if tool["name"] in allowed]


def _mcp_handle(message: dict[str, Any], current: dict[str, Any], store: Store) -> dict[str, Any]:
    request_id = message.get("id")
    method = message.get("method")
    try:
        if method == "initialize":
            version = message.get("params", {}).get("protocolVersion", "2025-06-18")
            if version not in SUPPORTED_MCP_PROTOCOL_VERSIONS:
                return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32602, "message": "Unsupported MCP protocol version", "data": {"supported": list(SUPPORTED_MCP_PROTOCOL_VERSIONS)}}}
            result = {"protocolVersion": version, "capabilities": {"tools": {"listChanged": False}}, "serverInfo": {"name": "continuara", "version": __version__}, "instructions": MCP_INSTRUCTIONS}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": _mcp_tools(current)}
        elif method == "tools/call":
            params = message.get("params", {})
            if not isinstance(params, dict):
                raise ValueError("tools/call params must be an object")
            if not isinstance(params.get("name"), str):
                raise ValueError("tools/call name must be a string")
            if not isinstance(params.get("arguments", {}), dict):
                raise ValueError("tools/call arguments must be an object")
            tool = next((tool for tool in _mcp_tools(current) if tool["name"] == params["name"]), None)
            if tool:
                missing = [field for field in tool["inputSchema"].get("required", []) if field not in params.get("arguments", {})]
                if missing:
                    hint = ' Use task for the WorkItem and metadata.goal for the goal; example: {"harness":"codex","task":"TASK-1"}.' if params["name"] == "run_start" else ""
                    raise ValueError(f"{params['name']}: missing required argument(s): {', '.join(missing)}.{hint}")
            result = _mcp_call(params.get("name", ""), params.get("arguments", {}), current, store)
        else:
            return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32601, "message": "Method not found"}}
        return {"jsonrpc": "2.0", "id": request_id, "result": result}
    except PermissionError:
        log_mcp_error(message, -32003, "permission_denied")
        params = message.get("params", {})
        run_operation = isinstance(params, dict) and params.get("name") in {"run_finish", "run_heartbeat", "checkpoint_create"}
        detail = "Run belongs to a different writer. Use the original credential, or start a new Run after its lease expires; a live stopped Run requires owner release." if run_operation else "Permission denied for this operation."
        return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32003, "message": detail}}
    except ValidationError as exc:
        log_mcp_error(message, -32602, "validation")
        # Pydantic's default rendering includes input values. Return only bounded
        # field paths and stable error types, never argument values or contexts.
        errors = [{"field": ".".join(str(part) for part in item["loc"])[:100], "type": item["type"]}
                  for item in exc.errors(include_input=False, include_context=False, include_url=False)[:10]]
        return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32602, "message": "Invalid tool arguments; check tools/list inputSchema.", "data": {"errors": errors}}}
    except (ValueError, KeyError) as exc:
        log_mcp_error(message, -32602, "invalid_params")
        return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32602, "message": str(exc)}}
    except Exception as exc:
        error_id = uuid4().hex
        log_mcp_error(message, -32000, "internal", error_id=error_id, exception_type=type(exc).__name__)
        return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32000, "message": "Internal MCP error; consult server mcp.error events.", "data": {"error_id": error_id}}}


def _mcp_call(name: str, args: dict[str, Any], current: dict[str, Any], store: Store) -> dict[str, Any]:
    args = dict(args)
    scopes = set(current["scopes"])
    platform_admin = current.get("auth_type") != "session" and "admin" in scopes

    def result(value: Any) -> dict[str, Any]:
        import json
        return {"content": [{"type": "text", "text": json.dumps(value, ensure_ascii=False)}], "structuredContent": value}

    if name in {"product_feedback_submit", "product_feedback_list_mine"}:
        if not platform_admin and current.get("auth_type") != "session" and "feedback:write" not in scopes:
            raise ValueError("missing scope: feedback:write")
        principal_id = str(current.get("id") or current["user_id"])
        if name == "product_feedback_submit":
            idempotency_key = args.pop("idempotency_key", None)
            value = store.create_product_feedback(current["user_id"], principal_id, ProductFeedbackCreate.model_validate(args).model_dump(), idempotency_key)
        else:
            value = store.list_product_feedback(principal_id, int(args.get("limit", 100)))
        return result(value)

    project_ref = args.pop("project", None)
    if current.get("project_id"):
        project = store.get_project(current["user_id"], current["project_id"])
        if project_ref and project and project_ref not in (project["id"], project["slug"]):
            raise ValueError("project not found")
    else:
        project = store.get_project(current["user_id"], project_ref or "default")
    if not project:
        raise ValueError("project not found")
    def check(scope: str) -> None:
        if not platform_admin and current.get("auth_type") != "session" and scope not in scopes:
            raise ValueError(f"missing scope: {scope}")
        if not platform_admin and not store.user_can(current["user_id"], project["id"], scope):
            raise ValueError("project not found")

    if name == "feedback_cycle_list":
        check("tasks:read")
        check("feedback:write")
        value = store.feedback_cycle(project["id"], current["user_id"], str(current.get("id") or current["user_id"]), int(args.get("limit", 100)))
    elif name == "attention_inbox_get":
        check("tasks:read")
        check("memory:read")
        refs = list(dict.fromkeys(str(item) for item in (current.get("subject_ref"), current.get("id"), current.get("user_id"), current.get("username")) if item))
        value = store.attention_inbox(project["id"], refs, int(args.get("limit", 50)))
    elif name == "agent_directory":
        check("tasks:read")
        value = store.list_project_agents(project["id"])
    elif name == "workspace_context_get":
        check("memory:read"); check("tasks:read")
        if not current.get("subject_ref"):
            raise ValueError("workspace context requires an agent subject_ref")
        value = store.workspace_agent_context(project["id"], current["subject_ref"], int(args.get("limit", 50)), int(args.get("policies_offset", 0)))
    elif name == "workspace_todo_get":
        check("tasks:read")
        if not current.get("subject_ref"):
            raise ValueError("workspace Todo requires an agent subject_ref")
        value = store.workspace_todo(project["id"], current["subject_ref"], int(args.get("limit", 100)))
    elif name == "workspace_inbox_get":
        check("tasks:read")
        if not current.get("subject_ref"):
            raise ValueError("workspace inbox requires an agent subject_ref")
        value = store.workspace_inbox(project["id"], current["subject_ref"], int(args.get("limit", 50)))
    elif name == "workspace_handoff_create":
        check("tasks:write")
        if not current.get("subject_ref"):
            raise ValueError("workspace handoff requires an agent subject_ref")
        value = store.create_cross_project_handoff(project["id"], current["subject_ref"], current["user_id"], CrossProjectHandoffCreate.model_validate(args).model_dump())
    elif name == "workspace_handoff_transition":
        check("tasks:write")
        if not current.get("subject_ref"):
            raise ValueError("workspace handoff requires an agent subject_ref")
        handoff_id = args.pop("handoff_id")
        value = store.transition_cross_project_handoff(project["id"], current["subject_ref"], current["user_id"], handoff_id, CrossProjectHandoffTransition.model_validate(args).model_dump())
        if not value:
            raise ValueError("handoff not found")
    elif name == "agent_message_send":
        check("tasks:write")
        if not current.get("subject_ref"):
            raise ValueError("agent message requires an agent subject_ref")
        value = store.create_agent_message(project["id"], current["subject_ref"], current["user_id"], AgentMessageCreate.model_validate(args).model_dump())
    elif name == "agent_message_transition":
        check("tasks:write")
        if not current.get("subject_ref"):
            raise ValueError("agent message requires an agent subject_ref")
        message_id = args.pop("message_id")
        data = AgentMessageTransition.model_validate(args)
        value = store.transition_agent_message(project["id"], current["subject_ref"], message_id, data.status)
        if not value:
            raise ValueError("message not found")
    elif name == "publication_rules_get":
        check("memory:read")
        value = SharedKnowledge(store).rules(project["id"])
    elif name == "knowledge_publish":
        check("memory:write")
        value = SharedKnowledge(store).publish(project["id"], current["user_id"], KnowledgePublish.model_validate(args))
    elif name == "knowledge_shared_get":
        check("memory:read")
        value = SharedKnowledge(store).read(project["id"], KnowledgeRead.model_validate(args))
    elif name == "knowledge_changes_get":
        check("memory:read")
        value = SharedKnowledge(store).changes(project["id"], current["id"], KnowledgeChanges.model_validate(args))
    elif name == 'memory_get':
        check('memory:read')
        value = MemoryMaintenance(store).read(project['id'],MemoryRead.model_validate(args))
    elif name == 'memory_maintenance_get':
        check('memory:read')
        value = MemoryMaintenance(store).queue(project['id'],MaintenanceQuery.model_validate(args))
    elif name == 'memory_maintenance_apply':
        check('memory:write')
        value = MemoryMaintenance(store).apply(project['id'],current['user_id'],MaintenanceApply.model_validate(args))
    elif name == "memory_recall":
        check("memory:read")
        value = store.context(project["id"], args["query"], int(args.get("memory_limit", 8)), int(args.get("task_limit", 8)))
    elif name == "memory_subject_suggest":
        check("memory:read")
        limit = int(args.pop("limit", 5))
        value = store.suggest_memory_subjects(project["id"], MemorySubjectSuggest.model_validate(args).model_dump(), limit)
    elif name == "memory_save":
        check("memory:write")
        idempotency_key = args.pop("idempotency_key", None)
        data = MemoryCreate.model_validate(args).model_dump()
        value = store.idempotent_mutation(project["id"], str(current.get("id") or current["user_id"]), "memory.create", idempotency_key, data, lambda: store.create_memory(project["id"], current["user_id"], data))
    elif name == "memory_supersede":
        check("memory:write")
        idempotency_key = args.pop("idempotency_key", None)
        memory_id = args.pop("memory_id")
        data = MemorySupersede.model_validate(args).model_dump()
        value = store.idempotent_mutation(
            project["id"], str(current.get("id") or current["user_id"]), "memory.supersede",
            idempotency_key, {"memory_id": memory_id, **data},
            lambda: store.supersede_memory(project["id"], memory_id, current["user_id"], data.copy()),
        )
        if not value:
            raise ValueError("memory not found")
    elif name == "continuity_review":
        check('memory:read')
        check('tasks:read')
        value = review(store, project['id'], str(current.get('subject_ref') or current.get('id') or current['user_id']), int(args.get('limit', 10)))
    elif name == "resource_access_check":
        check('memory:read')
        value = resource_access_target(store, project['id'], str(args['resource_id']))
    elif name == "resource_list":
        check("memory:read")
        value = store.list_resources(project["id"], args.get("query"), int(args.get("limit", 100)), bool(args.get("include_archived", False)))
    elif name == "resource_freshness_due":
        check("memory:read")
        value = store.list_due_resource_freshness(project["id"], int(args.get("limit", 50)))
    elif name == "resource_freshness_observe":
        check("memory:write")
        resource_id = args.pop("resource_id")
        value = store.observe_resource_freshness(project["id"], resource_id, current["user_id"], ResourceFreshnessObserve.model_validate(args).model_dump())
        if not value:
            raise ValueError("resource not found")
    elif name == "resource_save":
        check("memory:write")
        idempotency_key = args.pop("idempotency_key", None)
        data = ResourceCreate.model_validate(args).model_dump()
        value = store.idempotent_mutation(project["id"], str(current.get("id") or current["user_id"]), "resource.create", idempotency_key, data, lambda: store.create_resource(project["id"], current["user_id"], data))
    elif name == "documentation_maintenance_get":
        check("memory:read")
        from .documentation import overview
        value = overview(store, project["id"], args.get("limit", 30), args.get("offset", 0))
    elif name == "document_tree":
        check("memory:read")
        value = {"items": store.list_document_nodes(project["id"], bool(args.get("include_archived", False)))}
    elif name == "document_get":
        check("memory:read")
        value = store.get_document_node(project["id"], args["node_id"])
        if not value: raise ValueError("document not found")
    elif name == "document_search":
        check("memory:read")
        value = {"items": store.search_document_nodes(project["id"], args["query"], int(args.get("limit", 20)))}
    elif name == "document_create":
        check("memory:write")
        bootstrap = bool(args.pop("bootstrap", False))
        idempotency_key = args.pop("idempotency_key", None)
        data = DocumentNodeCreate.model_validate(args).model_dump()
        principal_id = str(current.get("id") or current["user_id"])
        operation = "document.create"
        if bootstrap:
            if data["kind"] != "page" or data.get("parent_id"):
                raise ValueError("documentation bootstrap must begin with one root page")
            if store.list_document_nodes(project["id"], include_archived=True):
                raise ConflictError("documentation is already initialized; inspect the tree and update existing pages")
            principal_id = f"documentation-bootstrap:{project['id']}"
            operation = "document.bootstrap"
            idempotency_key = "documentation-bootstrap-v1"
        value = store.idempotent_mutation(project["id"], principal_id, operation, idempotency_key, data, lambda: store.create_document_node(project["id"], current["user_id"], data))
    elif name == "document_update":
        check("memory:write")
        node_id = args.pop("node_id")
        value = store.update_document_node(project["id"], node_id, current["user_id"], DocumentNodeUpdate.model_validate(args).model_dump(exclude_unset=True))
        if not value: raise ValueError("document not found")
    elif name == "document_revision_list":
        check("memory:read")
        value = store.list_document_revisions(project["id"], args["node_id"], int(args.get("limit", 100)))
        if value is None: raise ValueError("document not found")
    elif name == "document_links":
        check("memory:read")
        value = store.document_links(project["id"], args["node_id"])
        if value is None: raise ValueError("document not found")
    elif name == "document_template_list":
        check("memory:read")
        value = {"items": store.document_templates()}
    elif name in {"document_import_preview", "document_import"}:
        raise ValueError("Repository Markdown import is disabled: keep documents external and register Resource locators")
    elif name == "document_export":
        check("memory:read")
        value = store.export_markdown(project["id"], str(args.get("root", "docs")))
    elif name == "task_create":
        check("tasks:write")
        idempotency_key = args.pop("idempotency_key", None)
        data = TaskCreate.model_validate(args).model_dump()
        value = store.idempotent_mutation(project["id"], str(current.get("id") or current["user_id"]), "task.create", idempotency_key, data, lambda: store.create_task(project["id"], current["user_id"], data))
    elif name == "task_list":
        check("tasks:read")
        value = store.list_tasks(project["id"], args.get("status"), item_type=args.get("type"), assignee_ref=args.get("assignee_ref"), parent=args.get("parent"))
    elif name == "task_update":
        check("tasks:write")
        task_ref = args.pop("task")
        value = store.update_task(project["id"], task_ref, current["user_id"], TaskUpdate.model_validate(args).model_dump(exclude_unset=True))
        if not value:
            raise ValueError("task not found")
    elif name == "task_workflow_get":
        check("tasks:read")
        value = store.task_workflow(project["id"], args["task"])
        if not value:
            raise ValueError("task not found")
    elif name == "task_revision_list":
        check("tasks:read")
        value = store.list_task_revisions(project["id"], args["task"], int(args.get("limit", 100)))
        if value is None:
            raise ValueError("task not found")
    elif name == "task_revision_page":
        check("tasks:read")
        codec, scope = CursorCodec(store.pepper), f"task-revisions:{args['task']}"
        position = codec.decode(args["cursor"], project["id"], scope) if args.get("cursor") else None
        page = store.page_task_revisions(project["id"], args["task"], int(args.get("limit", 30)), int(position["revision"]) if position else None)
        if page is None:
            raise ValueError("task not found")
        value = {"items": page["items"], "next_cursor": codec.encode(project["id"], scope, page["next_position"]) if page["next_position"] else None}
    elif name == "task_revision_diff":
        check("tasks:read")
        value = store.diff_task_revisions(project["id"], args["task"], int(args["from_revision"]), int(args["to_revision"]))
        if value is None:
            raise ValueError("task not found")
    elif name == "task_revision_restore":
        check("tasks:write")
        value = store.restore_task_revision(project["id"], args["task"], int(args["revision"]), current["user_id"], str(args["reason"]), args.get("expected_version"))
        if not value:
            raise ValueError("task not found")
    elif name == "project_revision_list":
        check("tasks:read")
        value = store.list_project_revisions(project["id"], int(args.get("limit", 100)))
    elif name == "project_revision_page":
        check("tasks:read")
        codec, scope = CursorCodec(store.pepper), "project-revisions"
        position = codec.decode(args["cursor"], project["id"], scope) if args.get("cursor") else None
        page = store.page_project_revisions(project["id"], int(args.get("limit", 30)), int(position["revision"]) if position else None)
        value = {"items": page["items"], "next_cursor": codec.encode(project["id"], scope, page["next_position"]) if page["next_position"] else None}
    elif name == "project_milestone_list":
        check("tasks:read")
        value = store.list_project_milestones(project["id"], int(args.get("limit", 100)))
    elif name == "project_milestone_create":
        check("tasks:write")
        value = store.create_project_milestone(project["id"], current["user_id"], str(args["title"]), str(args.get("description", "")))
    elif name == "flow_get":
        check("tasks:read")
        value = store.flow_projection(project["id"], int(args.get("limit", 200)))
    elif name == "plan_proposal_create":
        check("tasks:write")
        idempotency_key = args.pop("idempotency_key", None)
        data = PlanProposalCreate.model_validate(args).model_dump()
        value = store.idempotent_mutation(project["id"], str(current.get("id") or current["user_id"]), "plan.create", idempotency_key, data, lambda: store.create_plan_proposal(project["id"], current["user_id"], data))
    elif name == "plan_proposal_list":
        check("tasks:read")
        value = store.list_plan_proposals(project["id"], args.get("status"), int(args.get("limit", 100)))
    elif name == "plan_proposal_decide":
        check("tasks:write")
        proposal_id = args.pop("proposal_id")
        idempotency_key = args.pop("idempotency_key", None)
        data = PlanProposalDecision.model_validate(args).model_dump()
        value = store.idempotent_mutation(project["id"], str(current.get("id") or current["user_id"]), "plan.decision", idempotency_key, {"proposal_id": proposal_id, **data}, lambda: store.decide_plan_proposal(project["id"], proposal_id, current["user_id"], data))
        if not value:
            raise ValueError("plan proposal not found")
    elif name == "request_create":
        check("tasks:write")
        idempotency_key = args.pop("idempotency_key", None)
        data = CoordinationRequestCreate.model_validate(args).model_dump()
        principal_ref = str(current.get("subject_ref") or current.get("id") or current["user_id"])
        value = store.idempotent_mutation(project["id"], principal_ref, "request.create", idempotency_key, data, lambda: store.create_coordination_request(project["id"], principal_ref, current["user_id"], data.copy()))
    elif name == "request_list":
        check("tasks:read")
        refs = list(dict.fromkeys(str(item) for item in (current.get("subject_ref"), current.get("id"), current.get("user_id"), current.get("username")) if item))
        value = store.list_coordination_requests(project["id"], refs, args.get("status"), args.get("task"), int(args.get("limit", 100)))
    elif name == "request_thread":
        check("tasks:read")
        refs = list(dict.fromkeys(str(item) for item in (current.get("subject_ref"), current.get("id"), current.get("user_id"), current.get("username")) if item))
        value = store.coordination_request_thread(project["id"], args["request_id"], refs, int(args.get("limit", 100)))
        if not value:
            raise ValueError("request not found")
    elif name == "request_transition":
        check("tasks:write")
        request_ref = args.pop("request_id")
        idempotency_key = args.pop("idempotency_key", None)
        data = CoordinationRequestTransition.model_validate(args).model_dump()
        refs = list(dict.fromkeys(str(item) for item in (current.get("subject_ref"), current.get("id"), current.get("user_id"), current.get("username")) if item))
        payload = {"request_id": request_ref, **data}
        value = store.idempotent_mutation(project["id"], str(current.get("id") or current["user_id"]), "request.transition", idempotency_key, payload, lambda: store.transition_coordination_request(project["id"], request_ref, refs, current["user_id"], data))
        if not value:
            raise ValueError("request not found")
    elif name == "trash_list":
        check("tasks:read")
        check("memory:read")
        value = store.list_trash(project["id"], int(args.get("limit", 100)))
    elif name == "item_trash":
        check("tasks:write" if args["object_type"] == "work_item" else "memory:write")
        value = store.trash_item(project["id"], args["object_type"], args["reference"], current["user_id"], args["reason"], args.get("expected_version"))
        if not value:
            raise ValueError("item not found")
    elif name == "item_restore":
        check("tasks:write" if args["object_type"] == "work_item" else "memory:write")
        value = store.restore_item(project["id"], args["object_type"], args["item_id"], current["user_id"], args.get("expected_version"))
        if not value:
            raise ValueError("item not found")
    elif name == "activity_append":
        check("tasks:write")
        idempotency_key = args.pop("idempotency_key", None)
        data = ActivityCreate.model_validate(args).model_dump()
        value = store.idempotent_mutation(project["id"], str(current.get("id") or current["user_id"]), "activity.append", idempotency_key, data, lambda: store.append_activity(project["id"], current["user_id"], data))
    elif name == "activity_list":
        check("tasks:read")
        value = store.list_activities(project["id"], args.get("object_type"), args.get("object_ref"), int(args.get("limit", 100)))
    elif name == "activity_page":
        check("tasks:read")
        scope = f"activities:{args.get('object_type') or ''}:{args.get('object_ref') or ''}"
        codec = CursorCodec(store.pepper)
        position = codec.decode(args["cursor"], project["id"], scope) if args.get("cursor") else None
        page = store.page_activities(project["id"], args.get("object_type"), args.get("object_ref"), int(args.get("limit", 30)), position)
        value = {"items": page["items"], "next_cursor": codec.encode(project["id"], scope, page["next_position"]) if page["next_position"] else None}
    elif name == "work_item_closeout":
        check("tasks:write")
        task_ref = args.pop("task")
        idempotency_key = args.pop("idempotency_key", None)
        data = WorkItemCloseout.model_validate(args).model_dump()
        if data.get("documentation_review", {}) and data["documentation_review"].get("pages"):
            check("memory:read")
        payload = {"task": task_ref, **data}
        value = store.idempotent_mutation(project["id"], str(current.get("id") or current["user_id"]), "work_item.closeout", idempotency_key, payload, lambda: store.closeout_work_item(project["id"], task_ref, current["user_id"], data))
        if not value:
            raise ValueError("work item not found")
    elif name == "lesson_proposal_list":
        check("memory:read")
        value = store.list_lesson_proposals(project["id"], args.get("status", "proposed"), int(args.get("limit", 100)))
    elif name == "lesson_proposal_review":
        check("memory:write")
        proposal_id = args.pop("proposal_id")
        value = store.review_lesson_proposal(project["id"], proposal_id, current["user_id"], LessonProposalReview.model_validate(args).model_dump())
        if not value:
            raise ValueError("lesson proposal not found")
    elif name == "project_instructions":
        check("memory:read")
        value = {"project": project["slug"], "instructions": project["instructions"]}
    elif name == "project_config_update":
        check("tasks:write")
        value = store.update_project(current["user_id"], project["id"], {"instructions": args["instructions"], "change_reason": args.get("change_reason", "Agent-maintained project instructions")})
        if not value:
            raise ValueError("project not found")
    elif name == "run_start":
        check("tasks:write")
        body = RunStart.model_validate(args)
        value = store.start_run(project["id"], str(current.get("id") or current["user_id"]), current["user_id"], body.harness, body.task, body.metadata, body.lease_seconds)
    elif name == "run_heartbeat":
        check("tasks:write")
        value = store.heartbeat_run(project["id"], args["run_id"], str(current.get("id") or current["user_id"]), current["user_id"], int(args.get("lease_seconds", 7200)))
        if not value:
            raise ValueError("run not found")
    elif name == "run_finish":
        check("tasks:write")
        value = store.finish_run(project["id"], args["run_id"], str(current.get("id") or current["user_id"]), current["user_id"], args.get("status", "completed"))
        if not value:
            raise ValueError("running run not found")
    elif name == "checkpoint_create":
        check("tasks:write")
        value = store.create_checkpoint(project["id"], str(current.get("id") or current["user_id"]), current["user_id"], CheckpointCreate.model_validate(args).model_dump())
    elif name == "checkpoint_latest":
        check("tasks:read")
        value = store.latest_checkpoint(project["id"], args.get("run_id"), args.get("task"))
        if not value:
            raise ValueError("checkpoint not found")
    elif name == "context_packet_get":
        check("memory:read")
        principal_ref = str(current.get("subject_ref") or current.get("id") or current["user_id"])
        value = store.context_packet(project["id"], principal_ref, args.get("query", "current work"), args.get("focus_task"), args.get("run_id"), int(args.get("memory_limit", 8)), int(args.get("task_limit", 8)), int(args.get("activity_limit", 12)), int(args.get("resource_limit", 6)), int(args.get("max_chars", 12000)), "admin" in scopes or "memory:write" in scopes)
    else:
        raise ValueError("unknown tool")
    return result(value)


app = create_app()
