"""Project-scoped v2 capabilities and browser-only review sessions."""

from hashlib import sha256
import hmac
import json
import secrets
from time import time
from urllib.parse import urlsplit

from fastapi import Depends, Request, Response
from pydantic import SecretStr

from .errors import APIError
from .models import StrictModel
from .settings import Caller, V2Permission

_COOKIE = "__Host-decision-review"
_SESSION_SECONDS = 8 * 3600


def require_project(caller: Caller, project_id: str, permission: V2Permission, settings=None) -> None:
    if project_id in caller.project_ids and permission in caller.v2_grants.get(project_id, ()):
        return
    if settings is not None:
        if permission == "audit" and settings.workspace_audit_granted(caller, project_id):
            return
        if permission == "register" and settings.workspace_registration_granted(caller, project_id):
            return
    raise APIError("forbidden_scope")


def require_audit_read(caller, project_id, settings):
    permission = "read" if "read" in caller.v2_grants.get(project_id, ()) else "audit"
    require_project(caller, project_id, permission, settings)


class Login(StrictModel):
    token: SecretStr


def _same_origin(request):
    origin = urlsplit(request.headers.get("origin", ""))
    if origin.scheme != "https" or origin.netloc.casefold() != request.headers.get("host", "").casefold():
        raise APIError("forbidden_scope")


def _hash(token):
    return sha256(token.encode()).hexdigest()


class ReviewSessions:
    def __init__(self, store, settings, caller_for_bearer):
        self.store = store
        self.caller_for_bearer = caller_for_bearer
        self.directory = settings.audit_directory
        self.registration_projects = settings.workspace_registration_projects
        self.workspace_web_reviewer = settings.workspace_web_reviewer
        self.logins = {_hash(token): caller for token, caller in settings.v2_web_logins.items()}
        self.project_names_path = settings.db_path.with_name("v2-project-names.json")
        with store.transaction(write=True) as conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS v2_review_sessions (
                session_digest TEXT PRIMARY KEY, login_digest TEXT NOT NULL, expires INTEGER NOT NULL)""")

    def project_names(self):
        try:
            names = json.loads(self.project_names_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(names, dict):
            return {}
        return {project_id: name.strip() for project_id, name in names.items()
                if isinstance(name, str) and name.strip()}

    def authenticate(self, request: Request) -> Caller:
        if auth := request.headers.get("authorization"):
            caller = self.caller_for_bearer(auth)
            if caller is None:
                raise APIError("unauthenticated")
            return caller
        cookie = request.cookies.get(_COOKIE)
        if not cookie:
            raise APIError("unauthenticated")
        if request.method not in ("GET", "HEAD"):
            _same_origin(request)
        with self.store.transaction() as conn:
            row = conn.execute("""SELECT login_digest FROM v2_review_sessions
                WHERE session_digest=? AND expires>?""", (_hash(cookie), int(time()))).fetchone()
        caller = self.logins.get(row["login_digest"]) if row else None
        if caller is None:
            raise APIError("unauthenticated")
        return self.workspace_web_reviewer(caller)

    def mount(self, app):
        @app.post("/v2/session")
        def login(body: Login, request: Request, response: Response):
            _same_origin(request)
            token_digest = _hash(body.token.get_secret_value())
            if not any(hmac.compare_digest(token_digest, known) for known in self.logins):
                raise APIError("unauthenticated")
            session = secrets.token_urlsafe(32)
            now = int(time())
            with self.store.transaction(write=True) as conn:
                conn.execute("DELETE FROM v2_review_sessions WHERE expires<=? OR session_digest=?",
                             (now, _hash(request.cookies.get(_COOKIE, ""))))
                conn.execute("INSERT INTO v2_review_sessions VALUES (?,?,?)",
                             (_hash(session), token_digest, now + _SESSION_SECONDS))
            response.set_cookie(_COOKIE, session, secure=True, httponly=True, samesite="strict",
                                max_age=_SESSION_SECONDS, path="/")
            response.headers["Cache-Control"] = "no-store"
            return {"authenticated": True}

        @app.delete("/v2/session")
        def logout(request: Request, response: Response):
            _same_origin(request)
            with self.store.transaction(write=True) as conn:
                conn.execute("DELETE FROM v2_review_sessions WHERE session_digest=?",
                             (_hash(request.cookies.get(_COOKIE, "")),))
            response.delete_cookie(_COOKIE, path="/", secure=True, httponly=True, samesite="strict")
            return {"authenticated": False}

        @app.get("/v2/projects")
        def projects(caller: Caller = Depends(self.authenticate)):
            registration_projects = self.registration_projects(caller)
            names = {**self.project_names(), **(self.directory() or {}), **registration_projects}
            grants = {project: set(permissions) for project, permissions in caller.v2_grants.items()}
            for project in registration_projects:
                grants.setdefault(project, set()).add("register")
            return {"caller_scope": caller.caller_scope,
                    "projects": [{"project_id": p, "permissions": sorted(permissions),
                                  **({"name": names[p]} if p in names else {})}
                                 for p, permissions in sorted(grants.items()) if permissions]}
