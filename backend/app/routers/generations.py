from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query

from app.core.auth import User, get_current_user
from app.models.generation import (
    GenerateRequest,
    GenerationDetailResponse,
    GenerationHistoryPage,
    GenerationResponse,
    GenerationSourceEnum,
)
from app.services import generations as generation_service

router = APIRouter(prefix="/brands/{brand_id}", tags=["generations"])


@router.post("/generate", response_model=GenerationResponse)
async def generate_image(
    brand_id: UUID,
    body: GenerateRequest,
    current_user: User = Depends(get_current_user),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key"),
) -> GenerationResponse:
    return await generation_service.generate(
        current_user.id,
        brand_id,
        prompt=body.prompt,
        provider=body.provider,
        platform_preset=body.platform_preset,
        logo_mode=body.logo_mode,
        idempotency_key=idempotency_key,
        source=GenerationSourceEnum.web,
        based_on_generation_id=body.based_on_generation_id,
        kind=body.kind,
    )


@router.get("/generations", response_model=GenerationHistoryPage)
async def list_generation_history(
    brand_id: UUID,
    current_user: User = Depends(get_current_user),
    provider: str | None = Query(None),
    status: str | None = Query(None),
    cursor: str | None = Query(None),
) -> GenerationHistoryPage:
    return generation_service.list_history(
        current_user.id, brand_id, provider=provider, status=status, cursor=cursor
    )


@router.get("/generations/{generation_id}", response_model=GenerationDetailResponse)
async def get_generation_detail(
    brand_id: UUID,
    generation_id: UUID,
    current_user: User = Depends(get_current_user),
) -> GenerationDetailResponse:
    return generation_service.get_generation(current_user.id, brand_id, generation_id)


@router.delete("/generations/{generation_id}", status_code=204)
async def delete_generation(
    brand_id: UUID,
    generation_id: UUID,
    current_user: User = Depends(get_current_user),
) -> None:
    generation_service.delete_generation(current_user.id, brand_id, generation_id)
