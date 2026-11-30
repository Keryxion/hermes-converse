"""Authenticated dashboard routes forward to the active profile's voice gateway plugin."""
import asyncio

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field, StrictBool

router = APIRouter()


async def _gateway(action, **params):
    from hermes_cli.config import get_env_value
    from hermes_cli.gateway_client import connect_gateway
    from hermes_cli.gateway_runtime import discover_gateway_endpoint
    from hermes_constants import get_hermes_home

    owner = await asyncio.to_thread(discover_gateway_endpoint, get_hermes_home())
    key = await asyncio.to_thread(get_env_value, "API_SERVER_KEY")
    if owner.endpoint is None or not key:
        raise HTTPException(503, "Voice gateway unavailable")
    try:
        async with asyncio.timeout(12), connect_gateway(endpoint=owner.endpoint) as client:
            result = await client.rpc("plugin.hermes-converse.devices.manage", action=action, key=key, **params)
    except (OSError, ValueError):
        raise HTTPException(503, "Voice gateway unavailable") from None
    if "error" in result:
        raise HTTPException(result["status_code"], result["error"])
    return result


class UserCode(BaseModel):
    user_code: str = Field(max_length=16)


class Decision(UserCode):
    approved: StrictBool
    label: str = Field("Arya voice client", max_length=100)


@router.post("/check")
async def check(body: UserCode):
    return await _gateway("check", user_code=body.user_code)


@router.post("/decide")
async def decide(body: Decision):
    return await _gateway("decide", user_code=body.user_code, approved=body.approved, label=body.label)


@router.get("/credentials")
async def credentials():
    return await _gateway("credentials")


@router.delete("/credentials/{identity}")
async def revoke(identity: str):
    return await _gateway("revoke", id=identity)
