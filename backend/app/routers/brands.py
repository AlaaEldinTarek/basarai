from uuid import UUID

from fastapi import APIRouter, Depends, File, UploadFile, status

from app.core.auth import User, get_current_user
from app.models.brand import (
    AgentAccess,
    BrandListItem,
    BrandResponse,
    CreateBrandRequest,
    DeleteBrandRequest,
    LogoUploadResponse,
    UpdateBrandRequest,
)
from app.services import brands as brand_service

router = APIRouter(prefix="/brands", tags=["brands"])


@router.post("", response_model=BrandResponse, status_code=status.HTTP_201_CREATED)
async def create_brand(
    body: CreateBrandRequest, current_user: User = Depends(get_current_user)
):
    return brand_service.create_brand(current_user.id, body.name)


@router.get("", response_model=list[BrandListItem])
async def list_brands(current_user: User = Depends(get_current_user)):
    return brand_service.list_brands(current_user.id)


@router.get("/{brand_id}", response_model=BrandResponse)
async def get_brand(brand_id: UUID, current_user: User = Depends(get_current_user)):
    return brand_service.get_brand(current_user.id, brand_id)


@router.patch("/{brand_id}", response_model=BrandResponse)
async def update_brand(
    brand_id: UUID,
    body: UpdateBrandRequest,
    current_user: User = Depends(get_current_user),
):
    return brand_service.rename_brand(current_user.id, brand_id, body.name)


@router.get("/{brand_id}/agent-access", response_model=AgentAccess)
async def get_agent_access(brand_id: UUID, current_user: User = Depends(get_current_user)):
    return AgentAccess(
        agent_access_enabled=brand_service.get_agent_access(current_user.id, brand_id)
    )


@router.put("/{brand_id}/agent-access", response_model=AgentAccess)
async def set_agent_access(
    brand_id: UUID,
    body: AgentAccess,
    current_user: User = Depends(get_current_user),
):
    enabled = brand_service.set_agent_access(
        current_user.id, brand_id, enabled=body.agent_access_enabled
    )
    return AgentAccess(agent_access_enabled=enabled)


@router.delete("/{brand_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_brand(
    brand_id: UUID,
    body: DeleteBrandRequest,
    current_user: User = Depends(get_current_user),
):
    brand_service.delete_brand(current_user.id, brand_id, body.confirm_name)


@router.post("/{brand_id}/logo", response_model=LogoUploadResponse)
async def upload_logo(
    brand_id: UUID,
    file: UploadFile = File(...),
    current_user: User = Depends(get_current_user),
):
    file_bytes = await file.read()
    logo_url = brand_service.upload_logo(current_user.id, brand_id, file_bytes)
    return LogoUploadResponse(logo_url=logo_url)


@router.delete("/{brand_id}/logo", status_code=status.HTTP_204_NO_CONTENT)
async def delete_logo(brand_id: UUID, current_user: User = Depends(get_current_user)):
    brand_service.delete_logo(current_user.id, brand_id)
