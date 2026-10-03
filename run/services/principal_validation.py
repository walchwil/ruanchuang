"""Validate active account identity before private gateway operations."""
from fastapi import HTTPException
import httpx
from run.services.learning_db import api_base_url

_client = None


async def lookup_account(owner, authorization):
    global _client
    if _client is None or _client.is_closed:
        _client = httpx.AsyncClient(timeout=httpx.Timeout(2, connect=0.3), trust_env=False)
    response = await _client.get(f"{api_base_url()}/users/{owner}", headers={"Authorization": authorization})
    if response.status_code in (401, 403, 404):
        raise HTTPException(401, "Login account is no longer available")
    response.raise_for_status()
    return response.json()


async def validate_principal(request):
    try:
        account = await lookup_account(request.state.user_id, request.headers["authorization"])
    except (httpx.HTTPError, ValueError) as error:
        raise HTTPException(503, "Account verification temporarily unavailable") from error
    if account.get("id") != request.state.user_id or account.get("email") != request.state.subject:
        raise HTTPException(401, "Login account identity changed")


async def close_principal_client():
    if _client is not None:
        await _client.aclose()
