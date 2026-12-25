from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from routes.api import router
from routes.auth import router as auth_router
from services.auth_store import initialize
from contextlib import asynccontextmanager
import config
import logging
import uvicorn

@asynccontextmanager
async def lifespan(app):
    config.validate_startup_config()
    initialize()
    yield


app = FastAPI(title="GiTMCP", description="AI-powered GitHub Repository Intelligence", version="1.1.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=config.ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", "X-CSRF-Token", "Authorization"],
)

app.include_router(router)
app.include_router(auth_router)


@app.exception_handler(Exception)
async def global_exception_handler(request, exc):
    logging.getLogger("uvicorn.error").error(f"Unhandled server exception on {request.url.path}: {exc}", exc_info=True)
    from fastapi.responses import JSONResponse
    return JSONResponse(
        status_code=500,
        content={"detail": "An internal server error occurred. Please try again."},
    )


from starlette.datastructures import MutableHeaders


class PrivateHeadersMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["Cache-Control"] = "no-store"
                headers["Referrer-Policy"] = "no-referrer"
                headers["X-Content-Type-Options"] = "nosniff"
                headers["X-Frame-Options"] = "DENY"
                headers["Permissions-Policy"] = "geolocation=(), microphone=(), camera=()"
                if config.COOKIE_SECURE:
                    headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
            await send(message)

        await self.app(scope, receive, send_with_headers)


class PayloadSizeLimitMiddleware:
    def __init__(self, app, max_bytes: int):
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = dict(scope.get("headers", []))
        content_length = headers.get(b"content-length")
        if content_length is not None:
            try:
                if int(content_length) > self.max_bytes:
                    from fastapi.responses import JSONResponse
                    resp = JSONResponse({"detail": "Request payload too large"}, status_code=413)
                    await resp(scope, receive, send)
                    return
            except ValueError:
                pass

        await self.app(scope, receive, send)


class RateLimitMiddleware:
    def __init__(self, app, max_requests: int, window_seconds: int):
        self.app = app
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self._hits: dict[str, list[float]] = {}

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        if not path.startswith(("/query/", "/chat", "/rag/", "/auth/")):
            await self.app(scope, receive, send)
            return

        import time as _time
        client = scope.get("client")
        ip = client[0] if client else "unknown"
        now = _time.monotonic()
        cutoff = now - self.window_seconds
        timestamps = [t for t in self._hits.get(ip, []) if t > cutoff]
        if len(timestamps) >= self.max_requests:
            from fastapi.responses import JSONResponse
            resp = JSONResponse({"detail": "Rate limit exceeded. Please try again later."}, status_code=429)
            await resp(scope, receive, send)
            return
        timestamps.append(now)
        self._hits[ip] = timestamps
        await self.app(scope, receive, send)


app.add_middleware(PrivateHeadersMiddleware)
app.add_middleware(PayloadSizeLimitMiddleware, max_bytes=config.MAX_REQUEST_BODY_BYTES)
app.add_middleware(RateLimitMiddleware, max_requests=config.RATE_LIMIT_REQUESTS, window_seconds=config.RATE_LIMIT_WINDOW_SECONDS)


class OAuthAccessLogFilter(logging.Filter):
    def filter(self, record):
        if isinstance(record.args, tuple) and len(record.args) == 5:
            args = list(record.args)
            if str(args[2]).startswith("/auth/"):
                args[2] = str(args[2]).split("?", 1)[0]
                record.args = tuple(args)
        return True


logging.getLogger("uvicorn.access").addFilter(OAuthAccessLogFilter())
# SDK wire logs may contain private tool output; do not enable them in production.
for name in ("mcp", "httpx", "httpcore"):
    logging.getLogger(name).setLevel(logging.CRITICAL)


@app.get("/")
def root():
    return {"message": "GiTMCP API is running", "docs": "/docs"}


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/ready")
def ready():
    from services.auth_store import database
    with database() as db:
        db.execute("SELECT 1").fetchone()
    return {"status": "ready"}


if __name__ == "__main__":
    uvicorn.run("main:app", host="localhost", port=8000, reload=True)
