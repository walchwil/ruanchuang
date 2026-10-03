"""Shared trust boundary for the gateway and Learning API."""
import json
import os
import secrets
from pathlib import Path

from fastapi import HTTPException
from fastapi.routing import APIRoute
from jose import JWTError, jwt
from starlette.datastructures import FormData, QueryParams
from starlette.routing import request_response


def signing_key():
    key = os.getenv("JWT_SECRET_KEY") or os.getenv("SECRET_KEY")
    if key:
        return key
    if os.getenv("ENVIRONMENT", "development").lower() in {"prod", "production", "docker"}:
        raise RuntimeError("JWT_SECRET_KEY is required")
    path = Path(__file__).resolve().parents[1] / "data" / "development-jwt.key"
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        pass
    else:
        with os.fdopen(descriptor, "w") as stream:
            stream.write(secrets.token_hex(32))
            stream.flush()
            os.fsync(stream.fileno())
    key = path.read_text().strip()
    if len(key) < 32:
        raise RuntimeError("Development JWT key is damaged; retain it and repair configuration")
    return key


def verified_claims(token):
    try:
        claims = jwt.decode(token, signing_key(), algorithms=["HS256"], options={"require_exp": True, "require_sub": True})
        owner = claims.get("user_id")
        if type(owner) is not int or owner <= 0 or not isinstance(claims["sub"], str) or not claims["sub"]:
            raise ValueError("Invalid principal")
        return claims
    except (JWTError, ValueError, TypeError) as exc:
        raise HTTPException(401, "Valid login required", headers={"WWW-Authenticate": "Bearer"}) from exc


def verified_user(token):
    return verified_claims(token)["user_id"]


def authenticate(request):
    internal = request.headers.get("x-internal-token")
    if internal is not None:
        configured = os.getenv("LEARNING_DB_INTERNAL_TOKEN", "")
        if not configured:
            raise HTTPException(503, "Service credential is not configured")
        if not secrets.compare_digest(internal, configured):
            raise HTTPException(401, "Invalid service credential")
        request.state.internal_service = True
        request.state.user_id = None
        return
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise HTTPException(401, "Login required", headers={"WWW-Authenticate": "Bearer"})
    request.state.internal_service = False
    claims = verified_claims(token)
    request.state.user_id = claims["user_id"]
    request.state.subject = claims["sub"]


def _check_owner(values, owner):
    for name in ("user_id", "userId"):
        for value in values.getlist(name) if hasattr(values, "getlist") else ([values[name]] if name in values else []):
            if value is None or str(value) != str(owner):
                raise HTTPException(403, "Account does not match login")


def secure_routes(app, *, public=(), gateway=False, service_only=(), principal_validator=None):
    """Wrap actual route handlers so parsed forms remain available to dependencies."""
    signing_key()  # fail at startup, not at the first production login
    for route in app.routes:
        if not isinstance(route, APIRoute) or route.path in public:
            continue
        handler = route.get_route_handler()
        async def guarded(request, handler=handler, path=route.path):
            authenticate(request)
            if request.state.internal_service:
                return await handler(request)
            if path in service_only or (path == "/api/v1/users" and request.method == "POST"):
                raise HTTPException(403, "Service credential required")
            owner = request.state.user_id
            _check_owner(request.path_params, owner)
            _check_owner(request.query_params, owner)
            content_type = request.headers.get("content-type", "").lower()
            if "application/json" in content_type:
                try:
                    body = await request.json()
                except (ValueError, UnicodeError):
                    raise HTTPException(422, "Invalid JSON")
                if isinstance(body, dict):
                    _check_owner(body, owner)
                    if gateway:
                        body.setdefault("user_id", owner)
                        body.setdefault("userId", owner)
                        request._body = json.dumps(body).encode()
            elif "multipart/form-data" in content_type or "application/x-www-form-urlencoded" in content_type:
                form = await request.form()
                _check_owner(form, owner)
                if gateway and "user_id" not in form:
                    request._form = FormData([*form.multi_items(), ("user_id", str(owner))])
            if gateway and "user_id" not in request.query_params:
                query = QueryParams([*request.query_params.multi_items(), ("user_id", str(owner))])
                request.scope["query_string"] = str(query).encode()
                request._query_params = query
            if principal_validator is not None:
                await principal_validator(request)
            return await handler(request)
        route.app = request_response(guarded)
