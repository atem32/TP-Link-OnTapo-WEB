import asyncio
import fcntl
import hashlib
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
from pydantic import Field, SecretStr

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
)
from .db import CAMERA_VIEW, DB, JOB_VIEW, PAGE_SIZE
from .errors import BridgeError
from .listener import accept_host
from .media import Media
from .ontapo_manager import InstallLibrary, OntapoManager, UpdatePolicy
from .security import Admin, SecretFiles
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
]
LEVELS = Literal["INFO", "WARNING", "ERROR"]


class Password(Input):
    password: Annotated[SecretStr, Field(min_length=1, max_length=256)]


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
            app.state.service = service
            on_tapo = OntapoManager(db)
            app.state.ontapo = on_tapo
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

    def verify_mutation(request: Request):
        if request.headers.get("x-tapo-request") != "1":
            raise HTTPException(403, "csrf")
        expected = public_origin or f"{request.url.scheme}://{request.headers.get('host', '')}"
        if (
            request.headers.get("origin", expected) != expected
            or request.headers.get("sec-fetch-site") == "cross-site"
        ):
            raise HTTPException(403, "csrf")
        if (
            request.headers.get("content-length", "").isdigit()
            and int(request.headers["content-length"]) > 16384
        ):
            raise HTTPException(413, "invalid_input")

    def get_service(request: Request):
        return request.app.state.service

    async def authorize(request: Request):
        if not request.app.state.admin.valid(request.cookies.get(COOKIE)):
            raise HTTPException(401, "admin_required")
        if request.method not in {"GET", "HEAD"}:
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

    @app.post("/api/login", dependencies=[Depends(verify_mutation)])
    async def login(body: Password, request: Request, response: Response, service=Depends(get_service)):
        admin = request.app.state.admin
        async with request.app.state.admin_lock:
            if time.monotonic() < admin.next_login:
                raise HTTPException(429, "admin_cooldown")
            if not await asyncio.to_thread(admin.check_password, body.password.get_secret_value()):
                admin.failures += 1
                admin.next_login = time.monotonic() + min(60, 2 ** min(admin.failures - 1, 6))
                if admin.failures in {1, 4, 8} or admin.failures % 32 == 0:
                    service.db.event("WARNING", "admin_login_rejected")
                raise HTTPException(401, "admin_invalid")
            admin.failures = 0
            admin.revoke(request.cookies.get(COOKIE))
            response.set_cookie(
                COOKIE,
                admin.issue(),
                httponly=True,
                secure=secure_cookie,
                samesite="strict",
                max_age=43200,
                path="/",
            )
            return {"ok": True}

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
        if not service.db.configure_camera(camera_id, config, int(service.clock())):
            raise HTTPException(404, "not_found")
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

    @app.get("/api/settings", dependencies=access)
    async def get_settings(service=Depends(get_service)):
        return service.db.settings()

    @app.put("/api/settings", dependencies=access)
    async def settings(body: Settings, service=Depends(get_service)):
        service.db.put("settings", body.model_dump())
        service.wake()
        return body

    @app.get("/api/telegram", dependencies=access)
    async def get_telegram(service=Depends(get_service)):
        return {
            "caption_language": "ru",
            **service.db.get("telegram_route", {}),
            "has_token": bool(service.vault.read("telegram")),
        }

    @app.put("/api/telegram", dependencies=access)
    async def configure_telegram(body: TelegramConfig, service=Depends(get_service)):
        if body.clear_token:
            service.vault.remove("telegram")
        elif body.token:
            service.vault.write("telegram", body.token.get_secret_value())
        previous = service.db.get("telegram_route", {})
        service.db.put(
            "telegram_route",
            {
                "chat_id": body.chat_id,
                "topic_id": body.topic_id,
                "caption_language": body.caption_language or previous.get("caption_language", "ru"),
            },
        )
        service.telegram_after = 0
        service.db.put("telegram_after", 0)
        service.wake()
        return await get_telegram(service)

    @app.post("/api/telegram/test", dependencies=access)
    async def test_telegram(
        request: Request, language: Literal["en", "ru"] = "en", service=Depends(get_service)
    ):
        if time.monotonic() < request.app.state.test_after:
            raise HTTPException(429, "test_cooldown")
        token, route = service.vault.read("telegram"), service.db.get("telegram_route", {})
        if not token or not route.get("chat_id"):
            raise HTTPException(400, "telegram_not_configured")
        request.app.state.test_after = time.monotonic() + 10
        text = (
            "Tapo Cloud Bridge · Проверка подключения"
            if language == "ru"
            else "Tapo Cloud Bridge · Connection test"
        )
        config = service.api_config()
        if config["paused"] or service.telegram_lock.locked():
            raise BridgeError("telegram_switch_busy")
        async with service.telegram_lock:
            await service.telegram.test(
                token, route["chat_id"], route.get("topic_id"), text, base=service.telegram_base(config)
            )
        service.db.event("INFO", "telegram_test_sent")
        return {"ok": True}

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
        token = service.vault.read("telegram")
        if not token:
            raise BridgeError("telegram_not_configured")
        config = service.api_config()
        if config["paused"] or service.telegram_lock.locked():
            raise BridgeError("telegram_switch_busy")
        async with service.telegram_lock:
            return await service.telegram.identify(token, service.telegram_base(config))

    @app.post("/api/telegram/logout-api", dependencies=access)
    async def telegram_logout_api(body: TelegramAPI, service=Depends(get_service)):
        token = service.vault.read("telegram")
        if not token:
            raise BridgeError("telegram_not_configured")
        if not body.confirmed:
            raise BridgeError("telegram_switch_confirmation")
        if service.telegram_lock.locked():
            raise BridgeError("telegram_switch_busy")
        async with service.telegram_lock:
            config = service.api_config()
            service.db.put("telegram_api", {**config, "paused": True})
            await service.telegram.logout(token, service.telegram_base(config))
            service.db.event("INFO", "telegram_api_logged_out")
        return {"ok": True}

    @app.post("/api/telegram/test-video", dependencies=access)
    async def telegram_test_video(service=Depends(get_service)):
        route = service.db.get("telegram_route", {})
        token = service.vault.read("telegram")
        if not token or not route.get("chat_id"):
            raise BridgeError("telegram_not_configured")
        config = service.api_config()
        if config["paused"] or service.telegram_lock.locked():
            raise BridgeError("telegram_switch_busy")
        if service.media.disk_lock.locked():
            raise BridgeError("viewing_busy")
        async with service.telegram_lock, service.media.disk_lock:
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
                await service.telegram.upload(
                    token,
                    route["chat_id"],
                    route.get("topic_id"),
                    video,
                    "Tapo Cloud Bridge · Test video",
                    base=service.telegram_base(config),
                )
        service.db.event("INFO", "telegram_test_sent")
        return {"ok": True}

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
        return service.db.all(
            JOB_VIEW
            + " WHERE (? IS NULL OR j.state=?) AND (? IS NULL OR j.id<?) ORDER BY j.id DESC LIMIT ?",
            (state, state, before, before, PAGE_SIZE),
        )

    @app.post("/api/history/{job_id}/retry", dependencies=access)
    async def retry(job_id: int, service=Depends(get_service)):
        if not service.retry_job(job_id):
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
        if not service.db.recover_uncertain(job_id, received=body.action == "received"):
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
