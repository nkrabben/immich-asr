"""One shared password, as in immich-tag-suggest.

Without APP_PASSWORD, the password is chosen in the browser with the setup code
from the log, so finding the port open isn't enough to claim the app.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import secrets
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request, Response
from itsdangerous import BadSignature, TimestampSigner
from pydantic import BaseModel, Field

from .service import Service

log = logging.getLogger(__name__)

COOKIE = "asr_session"
MAX_AGE = 30 * 24 * 3600
OPEN_PATHS = {"/api/login", "/api/session", "/api/setup"}


def load_secret(data_dir: Path) -> bytes:
    path = data_dir / "session_secret"
    if not path.exists():
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(secrets.token_hex(32))
    return path.read_text().strip().encode()


def hash_password(password: str, salt: bytes | None = None) -> str:
    salt = salt or secrets.token_bytes(16)
    return f"{salt.hex()}${hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1).hex()}"


class Auth:
    def __init__(self, service: Service):
        self.cfg = service.env
        self.store = service.store
        self.signer = TimestampSigner(load_secret(self.cfg.data_dir))
        self.setup_code = secrets.token_hex(4)
        if self.mode == "unconfigured":
            log.warning("No login yet. Open the app and choose a password; setup code: %s", self.setup_code)

    @property
    def _hash(self) -> str:
        return self.store.settings().get("password_hash", "")

    @property
    def mode(self) -> str:
        if self.cfg.app_password or self._hash:
            return "password"
        return "disabled" if self.cfg.auth_disabled else "unconfigured"

    def _token(self) -> bytes:
        """Tied to the password, so changing it logs other browsers out."""
        return hashlib.sha256((self.cfg.app_password or self._hash).encode()).hexdigest()[:16].encode()

    def check(self, password: str) -> bool:
        if self.cfg.app_password:
            return hmac.compare_digest(password.encode(), self.cfg.app_password.encode())
        stored = self._hash
        return bool(stored) and hmac.compare_digest(hash_password(password, bytes.fromhex(stored.split("$")[0])), stored)

    def allowed(self, request: Request) -> bool:
        if self.mode == "disabled":
            return True
        try:
            token = self.signer.unsign(request.cookies.get(COOKIE, ""), max_age=MAX_AGE)
        except BadSignature:  # includes expired
            return False
        return self.mode == "password" and hmac.compare_digest(token, self._token())

    def log_in(self, request: Request, response: Response) -> None:
        response.set_cookie(COOKIE, self.signer.sign(self._token()).decode(), max_age=MAX_AGE, httponly=True,
                            samesite="strict", secure=request.url.scheme == "https")


def require_login(request: Request) -> None:
    path = request.url.path
    if not path.startswith("/api/") or path in OPEN_PATHS:
        return  # the page itself is public; it shows the login form
    if not request.app.state.auth.allowed(request):
        raise HTTPException(401, "Not logged in")


router = APIRouter()


class Login(BaseModel):
    password: str


class Setup(BaseModel):
    code: str
    password: str = Field(min_length=8, max_length=200)


@router.get("/api/session")
def session(request: Request) -> dict:
    auth: Auth = request.app.state.auth
    return {"mode": auth.mode, "authenticated": auth.allowed(request)}


@router.post("/api/login")
def login(body: Login, request: Request, response: Response) -> dict:
    auth: Auth = request.app.state.auth
    if not auth.check(body.password):
        raise HTTPException(401, "Wrong password")
    auth.log_in(request, response)
    return {"ok": True}


@router.post("/api/setup")
def setup(body: Setup, request: Request, response: Response) -> dict:
    auth: Auth = request.app.state.auth
    if auth.mode != "unconfigured":
        raise HTTPException(409, "A login is already set up")
    if not hmac.compare_digest(body.code.strip().lower().encode(), auth.setup_code.encode()):
        raise HTTPException(401, "Wrong setup code")
    auth.store.set(password_hash=hash_password(body.password))
    auth.log_in(request, response)
    return {"ok": True}


@router.post("/api/logout")
def logout(response: Response) -> dict:
    response.delete_cookie(COOKIE)
    return {"ok": True}
