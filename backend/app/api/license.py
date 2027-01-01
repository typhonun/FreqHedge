# backend/app/api/license.py
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app.services.license_service import LicenseService

router = APIRouter()


class ActivateIn(BaseModel):
    license_key: str = Field(min_length=1, max_length=64)


@router.get("/status")
def license_status():
    return LicenseService.get_state()


@router.post("/activate")
def license_activate(body: ActivateIn):
    return LicenseService.activate(body.license_key)


@router.post("/deactivate")
def license_deactivate():
    return LicenseService.deactivate()


@router.post("/refresh")
def license_refresh():
    LicenseService.heartbeat()
    return LicenseService.get_state()
