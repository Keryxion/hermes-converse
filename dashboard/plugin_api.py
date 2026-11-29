"""Dashboard routes for linking voice clients, mounted at ``/api/plugins/hermes-converse/``.

The dashboard's own sign-in is the authentication. The gateway is a separate process: both
open the same profile-local ``credentials.db``, so a decision made here is what the gateway's
token endpoint reads, and a credential revoked here fails its next check there.
"""
from contextlib import contextmanager
import importlib.util
from pathlib import Path

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field, StrictBool

# Loaded by path: the dashboard imports this file alone, not the plugin package.
_spec = importlib.util.spec_from_file_location(
    "hermes_converse_device_credentials", Path(__file__).parent.parent / "device_credentials.py")
_credentials = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_credentials)

router = APIRouter()


@contextmanager
def _store():
    # Opened per request: the data directory follows the request's profile.
    store = _credentials.CredentialStore()
    try:
        yield store
    finally:
        store.close()


class Decision(BaseModel):
    user_code: str = Field(max_length=16)
    approved: StrictBool
    label: str = Field("Arya voice client", max_length=100)


# Plain ``def`` handlers: the dashboard runs them in a worker thread, off its event loop.
@router.post("/decide")
def decide(body: Decision):
    label = body.label.strip()
    if not label or any(ord(c) < 32 for c in label):
        raise HTTPException(400, "Give the client a label")
    with _store() as store:
        decided = store.decide(body.user_code.strip().upper(), body.approved, label)
    if decided is None:
        raise HTTPException(400, "Unknown or expired code")
    if not decided:
        raise HTTPException(409, "Code already decided")
    return {"status": "approved" if body.approved else "denied"}


@router.get("/credentials")
def credentials():
    with _store() as store:
        return {"credentials": store.list()}


@router.delete("/credentials/{identity}")
def revoke(identity: str):
    with _store() as store:
        store.revoke(identity)
    return {"status": "revoked"}
