import asyncio
import fcntl
import hashlib
import json
import logging
import os
import signal
import sqlite3
import time
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import Field, SecretStr, StrictBool

from .bridge_update import BridgeUpdateAction, BridgeUpdateManager
from .cameras import Cameras
from .client_api import create_client_router
from .cloud import Cloud
from .config import (
    MIB,
    TELEGRAM_MAX_BYTES,
    CameraConfig,
    Input,
    Settings,
    TelegramAPI,
    TelegramConfig,
    private_dir,
    routes,
    split_chat_ids,
)
from .db import CAMERA_VIEW, DB, JOB_VIEW, PAGE_SIZE
from .errors import BridgeError
from .listener import accept_host, parse_public_origin
from .media import Media
from .ontapo_manager import InstallLibrary, OntapoManager, UpdatePolicy
from .security import Admin, AdminPasswordInvalid, AdminSessionInvalid, SecretFiles
from .service import Service
from .telegram import LOCAL_MAX, Telegram, local_address
from .viewing import Viewing

STATIC = Path(__file__).with_name("static")
COOKIE = "tapo_admin"
STATES = Literal[
    "pending",
    "preparing",
    "ready",
    "sending",
    "retry",
    "sent",
    "failed",
    "oversize",
    "uncertain",
    "discarded",
    "held",
]
LEVELS = Literal["INFO", "WARNING", "ERROR"]


class Password(Input):
    password: Annotated[SecretStr, Field(min_length=1, max_length=256)]


CurrentPassword = Annotated[SecretStr, Field(min_length=1, max_length=256)]
NewPassword = Annotated[SecretStr, Field(min_length=14, max_length=256)]


class AdminLogin(Input):
    password: CurrentPassword | None = None


class AdminPasswordChange(Input):
    current_password: CurrentPassword
    new_password: NewPassword


class AdminAccessChange(Input):
    require_password: StrictBool
    confirmed: StrictBool
    current_password: CurrentPassword
    new_password: NewPassword | None = None


class Login(Password):
    email: str = Field(min_length=3, max_length=254, pattern=r"^[^\s@]+@[^\s@]+$")


class Code(Input):
    code: Annotated[SecretStr, Field(min_length=4, max_length=16)]


class MFAType(Input):
    method: Literal[2]


class Backfill(Input):
    first: date
    last: date
    confirmed: Literal[True]


class Resolution(Input):
    action: Literal["received", "resend"]
    recipient_id: int | None = Field(None, gt=0)


class BodyLimit:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] in {"GET", "HEAD", "OPTIONS"}:
            await self.app(scope, receive, send)
            return
        body = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            body.extend(message.get("body", b""))
            if len(body) > 16384:
                await JSONResponse({"detail": "invalid_input"}, 413)(scope, receive, send)
                return
            if not message.get("more_body"):
                break

        async def replay():
            if body is None:
                return await receive()
            return take_body()

        def take_body():
            nonlocal body
            content, body = bytes(body), None
            return {"type": "http.request", "body": content}

        await self.app(scope, replay, send)


def quiet_clients():
    for name in ("httpx", "httpcore", "ontapo", "uvicorn.access"):
        logging.getLogger(name).setLevel(logging.CRITICAL + 1)


def create_app(
    state: Path,
    *,
    cloud_factory=Cloud,
    telegram_factory=Telegram,
    start_workers=True,
    secure_cookie=False,
    public_origin="",
    exit_on_worker_failure=False,
    allowed_hosts=None,
    wildcard_listener=False,
):
    @asynccontextmanager
    async def lifespan(app):
        quiet_clients()
        private_dir(state)
        with (state / ".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            db = DB(state / "bridge.sqlite3")
            vault = SecretFiles(private_dir(state / "secrets"))
            admin = Admin(vault)
            cloud = cloud_factory(vault, db)
            telegram = telegram_factory()
            service = Service(db, vault, cloud, telegram, Media(private_dir(state / "spool")))
            # Import/pin existing recipients against the current verified
            # credential before the first API request can change it.
            service.refresh_routes()
            app.state.service = service
            on_tapo = OntapoManager(db)
            app.state.ontapo = on_tapo
            app.state.bridge_update = BridgeUpdateManager()
            db.record_ontapo_environment(on_tapo.installed)
            cameras = Cameras(service)
            viewing = Viewing(service, cameras)
            app.state.cameras = cameras
            app.state.viewing = viewing
            app.state.admin = admin
            app.state.admin_lock = asyncio.Lock()
            app.state.test_after = 0
            app.state.maintenance = state / ".maintenance"
            service.maintenance = app.state.maintenance

            def check_worker(task):
                if not task.cancelled() and exit_on_worker_failure:
                    logging.getLogger("tapo_bridge").error("worker_stopped")
                    os.kill(os.getpid(), signal.SIGTERM)

            try:
                if start_workers:
                    service.start()
                    if not app.state.maintenance.exists():
                        viewing.reset_files()
                    service.tasks.extend(
                        [
                            asyncio.create_task(cameras.run(), name="camera-monitor"),
                            asyncio.create_task(viewing.run(), name="viewing-cleanup"),
                            asyncio.create_task(
                                on_tapo.automatic(app.state.maintenance), name="ontapo-update-check"
                            ),
                        ]
                    )
                    for task in service.tasks:
                        task.add_done_callback(check_worker)
                else:
                    db.recover()
                yield
            finally:
                await service.stop()
                await viewing.close()
                await cloud.close()
                await telegram.close()
                db.close()

    app = FastAPI(
        title="Tapo Cloud Bridge", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan
    )
    app.add_middleware(BodyLimit)
    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.middleware("http")
    async def response_headers(request, call_next):
        try:
            if not accept_host(
                request.headers,
                allowed_hosts,
                request.scope.get("server"),
                wildcard_listener=wildcard_listener,
            ):
                return JSONResponse({"detail": "invalid_host"}, 400)
            # Several authenticated GETs refresh cameras, create viewing leases
            # or record observations. Keep the entire API quiet across a
            # maintenance snapshot, not only endpoints using mutation verbs.
            if request.url.path.startswith("/api/") and request.app.state.maintenance.exists():
                response = JSONResponse({"detail": "maintenance"}, 503)
            else:
                response = await call_next(request)
        except Exception:
            logging.getLogger("tapo_bridge").error("request_failed")
            response = JSONResponse({"detail": "internal_error"}, status_code=500)
        response.headers["Cache-Control"] = "no-store"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; object-src 'none'; script-src 'self'; style-src 'self'; "
            "frame-ancestors 'none'; base-uri 'none'; form-action 'self'; media-src 'self' blob:"
        )
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        return response

    @app.exception_handler(RequestValidationError)
    async def invalid_input(request, exc):
        fields = [".".join(str(item) for item in e["loc"][1:]) for e in exc.errors()]
        # Only known model fields may be returned. Unexpected input keys and
        # validation echo text could themselves contain pasted credentials.
        allowed = {
            "email",
            "password",
            "current_password",
            "new_password",
            "require_password",
            "confirmed",
            "action",
            "version",
            "recipient_id",
            "token",
            "chat_id",
            "topic_id",
            "timezone",
            "first",
            "last",
            "code",
            "label",
            *Settings.model_fields,
        }
        return JSONResponse(
            {"detail": "invalid_input", "fields": [f for f in fields if f in allowed]}, 422
        )

    @app.exception_handler(BridgeError)
    async def bridge_error(request, exc):
        status = 429 if exc.code in {"login_cooldown", "discovery_cooldown", "test_cooldown"} else 400
        return JSONResponse({"detail": exc.code}, status)

    def verify_site(request: Request):
        # Even a same-site sibling origin must not drive authenticated API
        # requests (or native media loads) with the browser's Strict cookie.
        # Missing Fetch Metadata is supported for non-browser clients, but
        # any supplied Origin must match this exact browser origin.
        origins = request.headers.getlist("origin")
        sites = request.headers.getlist("sec-fetch-site")
        try:
            expected = (
                public_origin
                or parse_public_origin(f"{request.url.scheme}://{request.headers.get('host', '')}")[0]
            )
        except ValueError:
            raise HTTPException(403, "csrf") from None
        if (
            len(origins) > 1
            or (origins and origins[0] != expected)
            or len(sites) > 1
            or (sites and sites[0] not in {"same-origin", "none"})
        ):
            raise HTTPException(403, "csrf")

    def verify_mutation(request: Request):
        verify_site(request)
        if request.headers.getlist("x-tapo-request") != ["1"]:
            raise HTTPException(403, "csrf")
        if (
            request.headers.get("content-length", "").isdigit()
            and int(request.headers["content-length"]) > 16384
        ):
            raise HTTPException(413, "invalid_input")

    def get_service(request: Request):
        return request.app.state.service

    # These GET endpoints may perform camera IO, cache mutations, database
    # updates or extend processing leases. A CSRF check is necessary even
    # with a password and a SameSite cookie.
    effectful_gets = {
        "/api/cameras/{camera_id}/profile",
        "/api/archive/{camera_id}/dates",
        "/api/archive/{camera_id}/clips",
        "/api/viewing/assets/{key}",
        "/api/ontapo/releases",
        "/api/ontapo/notes",
        "/api/bridge/update",
    }
    # Native video/audio players and browser downloads cannot always attach
    # the JSON request header. They still require the current same-site
    # session, exact Host/Origin checks and opaque server-generated keys.
    native_media = {"/api/live/view/{key}/{filename}", "/api/viewing/assets/{key}/file"}

    async def authorize(request: Request):
        verify_site(request)
        admin = request.app.state.admin
        token = request.cookies.get(COOKIE)
        record = admin.record()
        if not admin.valid_for(token, record):
            admin.revoke(token)
            raise HTTPException(401, "admin_required")
        route = getattr(request.scope.get("route"), "path", "")
        if (
            request.method not in {"GET", "HEAD"}
            or route in effectful_gets
            or (not record.require_password and route not in native_media)
        ):
            verify_mutation(request)

    access = [Depends(authorize)]
    app.include_router(create_client_router(access))

    @app.get("/", include_in_schema=False)
    async def index():
        return FileResponse(STATIC / "index.html")

    @app.get("/manifest.webmanifest", include_in_schema=False)
    async def manifest():
        return FileResponse(STATIC / "manifest.webmanifest", media_type="application/manifest+json")

    release_hash = hashlib.sha256()
    for path in sorted(STATIC.iterdir()):
        if path.is_file():
            release_hash.update(path.name.encode())
            release_hash.update(path.read_bytes())
    worker = (STATIC / "sw.js").read_text().replace("__BUILD__", release_hash.hexdigest()[:20])

    @app.get("/sw.js", include_in_schema=False)
    async def service_worker():
        return Response(worker, media_type="text/javascript")

    @app.get("/healthz")
    async def health(request: Request, service=Depends(get_service)):
        healthy = service.media.available() and not any(task.done() for task in service.tasks)
        try:
            service.db.one("SELECT count(*) FROM sqlite_schema")
        except sqlite3.Error:
            healthy = False
        return JSONResponse(
            {"status": "ok" if healthy else "unavailable"},
            200 if healthy else 503,
            headers={"X-Tapo-OnTapo": request.app.state.ontapo.installed},
        )

    def admin_throttle(admin):
        if time.monotonic() < admin.next_login:
            raise HTTPException(429, "admin_cooldown")

    def admin_rejected(admin, service, *, status_code):
        admin.failures += 1
        admin.next_login = time.monotonic() + min(60, 2 ** min(admin.failures - 1, 6))
        if admin.failures in {1, 4, 8} or admin.failures % 32 == 0:
            service.db.event("WARNING", "admin_login_rejected")
        raise HTTPException(status_code, "admin_invalid")

    def admin_verified(admin):
        admin.failures = 0
        admin.next_login = 0

    def issue_admin_cookie(response, admin, record, *, invalidate=False):
        try:
            token = admin.issue(record, invalidate=invalidate)
        except AdminSessionInvalid:
            raise HTTPException(401, "admin_required") from None
        response.set_cookie(
            COOKIE,
            token,
            httponly=True,
            secure=secure_cookie,
            samesite="strict",
            max_age=43200,
            path="/",
        )

    @app.get("/api/auth", dependencies=[Depends(verify_mutation)])
    async def auth_status(request: Request):
        # A non-sensitive status used to choose the login flow. Never grant a
        # session on GET (including in passwordless mode).
        return request.app.state.admin.status(request.cookies.get(COOKIE))

    @app.post("/api/login", dependencies=[Depends(verify_mutation)])
    async def login(
        body: AdminLogin, request: Request, response: Response, service=Depends(get_service)
    ):
        admin = request.app.state.admin
        async with request.app.state.admin_lock:
            password = body.password.get_secret_value() if body.password is not None else None
            if password is not None:
                admin_throttle(admin)
            try:
                record = await asyncio.to_thread(admin.authenticate, password)
            except AdminPasswordInvalid:
                if password is None:
                    # An ordinary bootstrap probes passwordless mode without
                    # consuming the retained-password verification budget.
                    raise HTTPException(401, "admin_required") from None
                admin_rejected(admin, service, status_code=401)
            if password is not None:
                admin_verified(admin)
            admin.revoke(request.cookies.get(COOKIE))
            issue_admin_cookie(response, admin, record)
        return {"ok": True}

    async def change_admin(request, response, service, body, *, require_password=None):
        admin = request.app.state.admin
        async with request.app.state.admin_lock:
            admin_throttle(admin)
            try:
                record = await asyncio.to_thread(
                    admin.change,
                    request.cookies.get(COOKIE),
                    body.current_password.get_secret_value(),
                    body.new_password.get_secret_value() if body.new_password is not None else None,
                    require_password,
                )
            except AdminSessionInvalid:
                raise HTTPException(401, "admin_required") from None
            except AdminPasswordInvalid:
                # The existing session remains valid after a mistaken current
                # password; do not throw the browser back to the login page.
                admin_rejected(admin, service, status_code=403)
            admin_verified(admin)
            issue_admin_cookie(response, admin, record, invalidate=True)
            service.db.event("INFO", "admin_security_changed")
        return {"require_password": record.require_password, "authenticated": True}

    @app.put("/api/admin/password", dependencies=access)
    async def admin_password(
        body: AdminPasswordChange, request: Request, response: Response, service=Depends(get_service)
    ):
        return await change_admin(request, response, service, body)

    @app.put("/api/admin/access", dependencies=access)
    async def admin_access(
        body: AdminAccessChange, request: Request, response: Response, service=Depends(get_service)
    ):
        if not body.confirmed or (not body.require_password and body.new_password is not None):
            raise HTTPException(422, "invalid_input")
        return await change_admin(
            request, response, service, body, require_password=body.require_password
        )

    @app.post("/api/logout", dependencies=access)
    async def logout(request: Request, response: Response):
        request.app.state.admin.revoke(request.cookies.get(COOKIE))
        response.delete_cookie(COOKIE, path="/", httponly=True, secure=secure_cookie, samesite="strict")
        return {"ok": True}

    @app.get("/api/overview", dependencies=access)
    async def overview(service=Depends(get_service)):
        db = service.db
        return {
            "cloud": service.cloud.status()["state"],
            "worker": "online"
            if service.media.available() and not any(t.done() for t in service.tasks)
            else "offline",
            "cameras": db.one(
                "SELECT count(*) AS total,coalesce(sum(enabled),0) AS enabled FROM cameras WHERE present=1"
            ),
            "queue": {
                row["state"]: row["count"]
                for row in db.all("SELECT state,count(*) AS count FROM jobs GROUP BY state")
            },
            "events": db.all("SELECT * FROM events ORDER BY id DESC LIMIT 8"),
            "spool_bytes": service.media.usage(),
            "spool_limit": db.settings().spool_mib * 1024**2,
        }

    @app.get("/api/cameras", dependencies=access)
    async def cameras(service=Depends(get_service)):
        return service.db.all(CAMERA_VIEW + " ORDER BY c.present DESC,c.name COLLATE NOCASE,c.id")

    @app.post("/api/cameras/discover", dependencies=access)
    async def discover(service=Depends(get_service)):
        return {"count": await service.discover(force=True)}

    @app.put("/api/cameras/{camera_id}", dependencies=access)
    async def camera(camera_id: int, config: CameraConfig, service=Depends(get_service)):
        if service.telegram_lock.locked():
            raise BridgeError("telegram_switch_busy")
        async with service.telegram_lock:
            service.refresh_routes()
            if not service.db.configure_camera(camera_id, config, int(service.clock())):
                raise HTTPException(404, "not_found")
            service.refresh_routes()
        service.wake(camera=camera_id)
        return service.db.one(CAMERA_VIEW + " WHERE c.id=?", (camera_id,))

    @app.post("/api/cameras/{camera_id}/backfill", dependencies=access)
    async def backfill(camera_id: int, body: Backfill, service=Depends(get_service)):
        if (
            body.last < body.first
            or (body.last - body.first).days >= 31
            or body.last > datetime.now(UTC).date() + timedelta(days=1)
        ):
            raise HTTPException(422, "invalid_range")
        if not service.db.set_backfill(camera_id, body.first.isoformat(), body.last.isoformat()):
            raise HTTPException(409, "backfill_conflict")
        service.db.event("INFO", "backfill_requested", camera_id)
        service.wake(camera=camera_id)
        return {"ok": True}

    @app.delete("/api/cameras/{camera_id}/backfill", dependencies=access)
    async def cancel_backfill(camera_id: int, service=Depends(get_service)):
        with service.db.transaction():
            service.db.conn.execute("DELETE FROM backfill WHERE camera_id=?", (camera_id,))
            service.db.conn.execute("UPDATE cameras SET revision=revision+1 WHERE id=?", (camera_id,))
        service.wake(camera=camera_id)
        return {"ok": True}

    @app.get("/api/ontapo", dependencies=access)
    async def ontapo_status(request: Request):
        return request.app.state.ontapo.summary()

    @app.get("/api/ontapo/releases", dependencies=access)
    async def ontapo_releases(request: Request, refresh: bool = False):
        return await request.app.state.ontapo.versions(force=refresh)

    @app.get("/api/ontapo/notes", dependencies=access)
    async def ontapo_notes(request: Request, version: Annotated[str, Field(max_length=64)]):
        return await request.app.state.ontapo.notes(version)

    @app.put("/api/ontapo/policy", dependencies=access)
    async def ontapo_policy(request: Request, policy: UpdatePolicy):
        request.app.state.ontapo.set_policy(policy)
        return request.app.state.ontapo.summary()

    @app.post("/api/ontapo/install", status_code=202, dependencies=access)
    async def ontapo_install(request: Request, body: InstallLibrary):
        result = await request.app.state.ontapo.enqueue(body.version)
        request.app.state.service.db.event("INFO", "ontapo_update_requested")
        return result

    @app.get("/api/bridge/update", dependencies=access)
    async def bridge_update_status(request: Request):
        return await request.app.state.bridge_update.request({"action": "status"})

    @app.post("/api/bridge/update/check", dependencies=access)
    async def bridge_update_check(request: Request):
        return await request.app.state.bridge_update.request({"action": "check"})

    @app.post("/api/bridge/update/action", status_code=202, dependencies=access)
    async def bridge_update_action(body: BridgeUpdateAction, request: Request):
        if not body.confirmed:
            raise HTTPException(422, "invalid_input")
        # No password is passed to the broker; the existing authenticated or
        # deliberately passwordless browser session and CSRF check authorize
        # this narrow operation. The root broker independently validates and
        # selects only an official/trusted release and consumes its nonce.
        return await request.app.state.bridge_update.request(body.model_dump())

    @app.get("/api/settings", dependencies=access)
    async def get_settings(service=Depends(get_service)):
        return service.db.settings()

    @app.put("/api/settings", dependencies=access)
    async def settings(body: Settings, service=Depends(get_service)):
        service.db.put("settings", body.model_dump())
        service.wake()
        return body

    def token_digest(token):
        return hashlib.sha256(token.encode()).hexdigest() if isinstance(token, str) and token else None

    def read_telegram_token(service):
        try:
            token = service.vault.read("telegram")
            return token if isinstance(token, str) and token else None
        except (OSError, ValueError, TypeError):
            return None

    def valid_telegram_token(service):
        token = read_telegram_token(service)
        if not token_digest(token):
            return None
        stored = service.db.one("SELECT value FROM config WHERE key='telegram_route_token'")
        try:
            if stored and json.loads(stored["value"]) != token_digest(token):
                # A crash while replacing the token/configuration must not send
                # any messages with the wrong credential.
                return None
        except (ValueError, TypeError):
            return None
        return token

    @app.get("/api/telegram", dependencies=access)
    async def get_telegram(service=Depends(get_service)):
        try:
            route = service.db.get("telegram_route", {})
            if not isinstance(route, dict):
                route = {}
        except (ValueError, TypeError):
            route = {}
        return {
            "caption_language": "ru",
            **{key: route[key] for key in ("chat_id", "topic_id", "caption_language") if key in route},
            "has_token": valid_telegram_token(service) is not None,
        }

    @app.put("/api/telegram", dependencies=access)
    async def configure_telegram(body: TelegramConfig, service=Depends(get_service)):
        if service.telegram_lock.locked():
            raise BridgeError("telegram_switch_busy")
        async with service.telegram_lock:
            service.refresh_routes()
            try:
                previous = service.db.get("telegram_route", {})
                if not isinstance(previous, dict):
                    previous = {}
            except (ValueError, TypeError):
                previous = {}
            old_token = read_telegram_token(service)
            intended = (
                None if body.clear_token else body.token.get_secret_value() if body.token else old_token
            )
            route = {
                "chat_id": body.chat_id,
                "topic_id": body.topic_id,
                "caption_language": body.caption_language or previous.get("caption_language", "ru"),
            }
            values = {
                "telegram_route": route,
                "telegram_route_token": token_digest(intended),
                "telegram_after": 0,
            }
            if len(split_chat_ids(body.chat_id)) > 1:
                # The older runtime cannot understand this route or its
                # recipient receipts. Never silently activate it on rollback.
                values["telegram_multi_route_used"] = True
            with service.db.transaction():
                service.db.conn.executemany(
                    "INSERT INTO config VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    [(key, json.dumps(value)) for key, value in values.items()],
                )
            # Publish the intended route+digest before replacing the separate
            # secret file. A crash or write failure leaves a detectable
            # mismatch, not a combination of a new bot and an old route.
            if body.clear_token:
                service.vault.remove("telegram")
            elif body.token:
                service.vault.write("telegram", intended)
            service.telegram_after = 0
            service.refresh_routes()
        service.wake()
        return await get_telegram(service)

    async def test_recipients(service, route, send):
        # Direct, explicitly requested connectivity tests are not queued
        # recordings. Report each result, never automatically retry an
        # ambiguous or partially delivered test.
        try:
            targets = routes(route.get("chat_id"), route.get("topic_id"))
        except ValueError:
            raise BridgeError("telegram_invalid_chat_ids") from None
        if not targets:
            raise BridgeError("telegram_not_configured")
        results = []
        throttle = False
        for chat, topic in targets:
            if throttle:
                results.append({"chat_id": chat, "ok": False, "error": "telegram_rate_limit"})
                continue
            try:
                await send(chat, topic)
            except BridgeError as exc:
                if exc.code == "telegram_rate_limit":
                    throttle = True
                    service.telegram_after = max(
                        service.telegram_after, int(service.clock() + max(1, exc.retry_after)) + 1
                    )
                    service.db.put("telegram_after", service.telegram_after)
                if len(targets) == 1:
                    raise
                results.append({"chat_id": chat, "ok": False, "error": exc.code})
            else:
                results.append({"chat_id": chat, "ok": True})
        if len(results) == 1:
            return {"ok": True}
        return {"ok": all(result["ok"] for result in results), "recipients": results}

    @app.post("/api/telegram/test", dependencies=access)
    async def test_telegram(
        request: Request, language: Literal["en", "ru"] = "en", service=Depends(get_service)
    ):
        if time.monotonic() < request.app.state.test_after:
            raise HTTPException(429, "test_cooldown")
        if service.telegram_lock.locked():
            raise BridgeError("telegram_switch_busy")
        async with service.telegram_lock:
            token, route = valid_telegram_token(service), service.db.get("telegram_route", {})
            if not token or not route.get("chat_id"):
                raise HTTPException(400, "telegram_not_configured")
            config = service.api_config()
            if config["paused"]:
                raise BridgeError("telegram_switch_busy")
            request.app.state.test_after = time.monotonic() + 10
            text = (
                "Tapo Cloud Bridge · Проверка подключения"
                if language == "ru"
                else "Tapo Cloud Bridge · Connection test"
            )

            async def send(chat, topic):
                await service.telegram.test(token, chat, topic, text, base=service.telegram_base(config))

            result = await test_recipients(service, route, send)
        service.db.event(
            "INFO" if result["ok"] else "WARNING",
            "telegram_test_sent" if result["ok"] else "telegram_test_partial",
        )
        return result

    @app.get("/api/telegram/api", dependencies=access)
    async def telegram_api(service=Depends(get_service)):
        return service.api_config()

    @app.put("/api/telegram/api", dependencies=access)
    async def save_telegram_api(body: TelegramAPI, service=Depends(get_service)):
        previous = service.api_config()
        address = local_address(body.address) if body.mode == "local" else ""
        maximum = LOCAL_MAX if body.mode == "local" else TELEGRAM_MAX_BYTES
        if body.max_bytes > maximum:
            raise BridgeError("telegram_api_limit")
        if service.telegram_lock.locked():
            raise BridgeError("telegram_switch_busy")
        changed = (body.mode, address) != (previous["mode"], previous["address"])
        if (changed or previous["paused"]) and not body.confirmed:
            raise BridgeError("telegram_switch_confirmation")
        async with service.telegram_lock:
            data = {"mode": body.mode, "address": address, "max_bytes": body.max_bytes, "paused": False}
            service.db.put("telegram_api", data)
            if body.mode == "public":
                legacy_settings = service.db.settings().model_copy(
                    update={"telegram_bytes": body.max_bytes}
                )
                service.db.put("settings", legacy_settings.model_dump())
            service.work_wake.set()
            return data

    @app.post("/api/telegram/server", dependencies=access)
    async def telegram_server(body: TelegramAPI, service=Depends(get_service)):
        address = (
            local_address(body.address)
            if body.mode == "local"
            else service.telegram_base({"mode": "public"})
        )
        return {"status": await service.telegram.probe(address)}

    @app.post("/api/telegram/me", dependencies=access)
    async def telegram_me(service=Depends(get_service)):
        if service.telegram_lock.locked():
            raise BridgeError("telegram_switch_busy")
        async with service.telegram_lock:
            token = valid_telegram_token(service)
            if not token:
                raise BridgeError("telegram_not_configured")
            config = service.api_config()
            if config["paused"]:
                raise BridgeError("telegram_switch_busy")
            return await service.telegram.identify(token, service.telegram_base(config))

    @app.post("/api/telegram/logout-api", dependencies=access)
    async def telegram_logout_api(body: TelegramAPI, service=Depends(get_service)):
        if not body.confirmed:
            raise BridgeError("telegram_switch_confirmation")
        if service.telegram_lock.locked():
            raise BridgeError("telegram_switch_busy")
        async with service.telegram_lock:
            token = valid_telegram_token(service)
            if not token:
                raise BridgeError("telegram_not_configured")
            config = service.api_config()
            service.db.put("telegram_api", {**config, "paused": True})
            await service.telegram.logout(token, service.telegram_base(config))
            service.db.event("INFO", "telegram_api_logged_out")
        return {"ok": True}

    @app.post("/api/telegram/test-video", dependencies=access)
    async def telegram_test_video(service=Depends(get_service)):
        if service.telegram_lock.locked():
            raise BridgeError("telegram_switch_busy")
        if service.media.disk_lock.locked():
            raise BridgeError("viewing_busy")
        async with service.telegram_lock, service.media.disk_lock:
            route = service.db.get("telegram_route", {})
            token = valid_telegram_token(service)
            if not token or not route.get("chat_id"):
                raise BridgeError("telegram_not_configured")
            config = service.api_config()
            if config["paused"]:
                raise BridgeError("telegram_switch_busy")
            if service.media.budget(service.db.settings()) < 2 * MIB:
                raise BridgeError("disk_limit")
            with TemporaryDirectory(prefix="asset-test-", dir=service.media.path) as directory:
                video = Path(directory) / "test.mp4"
                await service.media.ffmpeg(
                    MIB,
                    "-f",
                    "lavfi",
                    "-i",
                    "testsrc2=size=320x180:rate=15",
                    "-t",
                    "2",
                    "-an",
                    "-c:v",
                    "libx264",
                    "-threads",
                    "1",
                    "-movflags",
                    "+faststart",
                    video,
                    deadline=25,
                )

                async def send(chat, topic):
                    await service.telegram.upload(
                        token,
                        chat,
                        topic,
                        video,
                        "Tapo Cloud Bridge · Test video",
                        base=service.telegram_base(config),
                    )

                result = await test_recipients(service, route, send)
        service.db.event(
            "INFO" if result["ok"] else "WARNING",
            "telegram_test_sent" if result["ok"] else "telegram_test_partial",
        )
        return result

    @app.get("/api/cloud", dependencies=access)
    async def cloud_status(service=Depends(get_service)):
        return service.cloud.status()

    @app.post("/api/cloud/login", dependencies=access)
    async def cloud_login(body: Login, service=Depends(get_service)):
        result = await service.cloud.login(body.email, body.password.get_secret_value())
        service.wake(discover=True)
        return result

    @app.post("/api/cloud/mfa/send", dependencies=access)
    async def mfa_send(body: MFAType, service=Depends(get_service)):
        return await service.cloud.send_code(body.method)

    @app.post("/api/cloud/mfa/verify", dependencies=access)
    async def mfa_verify(body: Code, service=Depends(get_service)):
        result = await service.cloud.verify_code(body.code.get_secret_value())
        service.wake(discover=True)
        return result

    @app.post("/api/cloud/logout", dependencies=access)
    async def cloud_logout(service=Depends(get_service)):
        await service.cloud.sign_out()
        return service.cloud.status()

    @app.get("/api/history", dependencies=access)
    async def history(
        state: STATES | None = None, before: int | None = None, service=Depends(get_service)
    ):
        return service.db.enrich_history(
            service.db.all(
                JOB_VIEW
                + " WHERE (? IS NULL OR j.state=?) AND (? IS NULL OR j.id<?) ORDER BY j.id DESC LIMIT ?",
                (state, state, before, before, PAGE_SIZE),
            )
        )

    @app.post("/api/history/{job_id}/retry", dependencies=access)
    async def retry(job_id: int, recipient_id: int | None = None, service=Depends(get_service)):
        if recipient_id is not None and recipient_id < 1:
            raise HTTPException(422, "invalid_input")
        if not service.retry_job(job_id, recipient_id=recipient_id):
            raise HTTPException(409, "job_conflict")
        return {"ok": True}

    @app.post("/api/history/{job_id}/discard", dependencies=access)
    async def discard(job_id: int, service=Depends(get_service)):
        if not service.db.discard(job_id):
            raise HTTPException(409, "job_conflict")
        service.media.clean(job_id)
        service.db.event("INFO", "video_discarded", job_id=job_id)
        service.work_wake.set()
        return {"ok": True}

    @app.post("/api/history/{job_id}/resolve", dependencies=access)
    async def resolve(job_id: int, body: Resolution, service=Depends(get_service)):
        if not service.db.recover_uncertain(
            job_id, received=body.action == "received", recipient_id=body.recipient_id
        ):
            raise HTTPException(409, "job_conflict")
        if service.db.one("SELECT state FROM jobs WHERE id=?", (job_id,))["state"] == "sent":
            service.media.clean(job_id)
        service.db.event("INFO", "delivery_resolved", job_id=job_id)
        service.work_wake.set()
        return {"ok": True}

    @app.get("/api/logs", dependencies=access)
    async def journal(
        level: LEVELS | None = None, before: int | None = None, service=Depends(get_service)
    ):
        return service.db.all(
            """SELECT * FROM events WHERE (? IS NULL OR level=?) AND (? IS NULL OR id<?)
               ORDER BY id DESC LIMIT ?""",
            (level, level, before, before, PAGE_SIZE),
        )

    return app
