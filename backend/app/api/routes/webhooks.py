"""Public signed webhook endpoint for the mock provider."""

import json
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.webhook_signature import WebhookSignatureError, verify_signature
from app.db.session import get_db
from app.schemas.webhook import MockWebhookEvent
from app.services.webhooks import handle_webhook


router = APIRouter(prefix="/webhooks", tags=["webhooks"])


async def get_raw_body(request: Request) -> bytes:
    """Read the exact bytes that the provider signed."""
    return await request.body()


@router.post(
    "/mock",
    responses={
        200: {"description": "Webhook processed or deduplicated"},
        400: {"description": "Invalid webhook payload"},
        401: {"description": "Invalid webhook signature"},
        409: {"description": "Webhook should be retried"},
    },
)
def post_mock_webhook(
    raw_body: Annotated[bytes, Depends(get_raw_body)],
    db: Annotated[Session, Depends(get_db)],
    signature: Annotated[str | None, Header(alias="X-PayFlow-Signature")] = None,
) -> JSONResponse:
    """Verify, validate, and synchronously process a mock provider event."""
    settings = get_settings()
    try:
        verify_signature(
            settings.WEBHOOK_SECRET,
            raw_body,
            signature,
            settings.WEBHOOK_TOLERANCE_SECONDS,
        )
    except WebhookSignatureError as exc:
        raise HTTPException(status_code=401, detail="Invalid webhook signature") from exc

    try:
        payload = json.loads(raw_body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise HTTPException(status_code=400, detail="Invalid webhook payload") from None
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Invalid webhook payload")
    try:
        event = MockWebhookEvent.model_validate(payload)
    except ValidationError:
        raise HTTPException(status_code=400, detail="Invalid webhook payload") from None

    result = handle_webhook(db, "mock", event, payload)
    return JSONResponse(
        status_code=result.http_status,
        content={"status": result.outcome},
    )
