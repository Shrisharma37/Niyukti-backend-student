"""API router for resume parsing, persistence, Niyukti callback sync, and retrieval."""
import logging
from typing import Optional
from fastapi import APIRouter, UploadFile, File, Form, HTTPException, status
from app.schemas.resume_schema import (
    NiyuktiSyncResult,
    ParseOnlyResponse,
    SaveResumeRequest,
    SaveResumeResponse,
)
from app.services.resume_service import ResumeService
from app.services.text_extractor import TextExtractionError
from app.services.ai_extractor import AIExtractionError
from app.services.niyukti_client import (
    NiyuktiIntegrationError,
    forward_parsed_resume,
    validate_upload_token,
)
from app.repositories.resume_repository import ResumeRepositoryError
from app.core.config import settings

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/resumes", tags=["Resumes"])
resume_service = ResumeService()


def _sync_with_niyukti(
    upload_token: str,
    parse_id: str,
    filename: Optional[str],
    target_data: dict,
) -> NiyuktiSyncResult:
    try:
        resp = forward_parsed_resume(
            upload_token=upload_token,
            parse_id=parse_id,
            filename=filename,
            resume_data=target_data,
        )
        return NiyuktiSyncResult(
            forwarded=True,
            duplicate=bool(resp.get("duplicate", False)),
            message=resp.get("message") or "Resume synced to Niyukti portal.",
            status_code=200,
        )
    except NiyuktiIntegrationError as nie:
        logger.error(f"[NIYUKTI_SYNC] Callback failed ({nie.status_code}): {nie.message}")
        return NiyuktiSyncResult(
            forwarded=False,
            duplicate=False,
            error=nie.message,
            status_code=nie.status_code,
        )


@router.post("/parse", response_model=ParseOnlyResponse, status_code=status.HTTP_200_OK)
async def parse_resume(
    file: UploadFile = File(...),
    upload_token: Optional[str] = Form(None),
):
    """Upload a PDF or DOCX resume and parse it into the fixed target JSON structure.

    When called standalone (without upload_token), does NOT persist to MongoDB.
    Persistence occurs only when the client calls POST /api/resumes/save.

    When called as part of the Niyukti redirect flow (with upload_token), validates
    the token with Niyukti before parsing and forwards the parsed JSON directly to
    Niyukti's callback endpoint after parsing.
    """
    if not file or not file.filename:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No file uploaded or filename is missing.",
        )

    clean_token = upload_token.strip() if upload_token and upload_token.strip() else None
    if clean_token:
        try:
            validate_upload_token(clean_token)
        except NiyuktiIntegrationError as nie:
            raise HTTPException(
                status_code=nie.status_code,
                detail=nie.message,
            )

    try:
        file_bytes = await file.read()
    except Exception as e:
        logger.error(f"Failed to read uploaded file: {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Could not read uploaded file.",
        )

    max_bytes = settings.MAX_UPLOAD_SIZE_MB * 1024 * 1024
    if len(file_bytes) > max_bytes:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"File exceeds maximum upload size of {settings.MAX_UPLOAD_SIZE_MB} MB.",
        )

    try:
        parsed_response = resume_service.parse_resume(
            filename=file.filename,
            file_bytes=file_bytes,
        )
    except TextExtractionError as te:
        logger.warning(f"File validation or extraction failure: {str(te)}")
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(te),
        )
    except AIExtractionError as ae:
        logger.error(f"AI extraction failure for projects/experience: {str(ae)}")
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"AI extraction failed: {str(ae)}",
        )
    except Exception as e:
        logger.error(f"Unexpected parsing failure: {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"An error occurred while processing the resume: {str(e)}",
        )

    if clean_token:
        parsed_response.niyukti_sync = _sync_with_niyukti(
            upload_token=clean_token,
            parse_id=parsed_response.parse_id,
            filename=parsed_response.filename,
            target_data=parsed_response.data.model_dump(mode="json"),
        )

    return parsed_response


@router.post("/save", response_model=SaveResumeResponse, status_code=status.HTTP_200_OK)
async def save_resume(payload: SaveResumeRequest):
    """Validate and persist an already-parsed resume JSON document.

    - In Niyukti integration mode (upload_token provided): forwards the validated
      JSON to Niyukti's callback endpoint so the resume is saved directly on the
      student's existing registration record without duplicating documents in the
      standalone resumes collection.
    - In standalone mode (no upload_token): persists idempotently on parse_id in
      the standalone resumes MongoDB collection.
    """
    clean_token = (
        payload.upload_token.strip()
        if payload.upload_token and payload.upload_token.strip()
        else None
    )
    if clean_token:
        sync_result = _sync_with_niyukti(
            upload_token=clean_token,
            parse_id=payload.parse_id,
            filename=payload.filename,
            target_data=payload.data.model_dump(mode="json"),
        )
        if not sync_result.forwarded:
            raise HTTPException(
                status_code=sync_result.status_code or status.HTTP_502_BAD_GATEWAY,
                detail=sync_result.error or "Failed to sync parsed resume to Niyukti.",
            )
        return SaveResumeResponse(
            success=True,
            saved=True,
            parse_id=payload.parse_id,
            document_id=payload.parse_id,
            already_saved=sync_result.duplicate,
            message=sync_result.message or "Parsed resume synced to Niyukti.",
            niyukti_sync=sync_result,
        )

    try:
        return resume_service.save_parsed_resume(
            parse_id=payload.parse_id,
            data=payload.data,
            filename=payload.filename,
        )
    except ResumeRepositoryError as re:
        logger.error(f"Database persistence error: {str(re)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to save parsed JSON to MongoDB.",
        )
    except Exception as e:
        logger.error(f"Unexpected save failure: {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="An unexpected error occurred while saving the resume.",
        )


@router.get("", status_code=status.HTTP_200_OK)
async def list_resumes():
    """List previously saved resume records, newest first."""
    items = resume_service.repository.list_resumes(limit=50)
    return {"resumes": items, "count": len(items)}


@router.get("/{document_id}")
async def get_resume_by_id(document_id: str):
    """Retrieve a saved resume document by MongoDB ID."""
    doc = resume_service.repository.get_resume_by_id(document_id)
    if not doc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Resume document not found.",
        )
    return doc


@router.delete("/{document_id}", status_code=status.HTTP_200_OK)
async def delete_resume_by_id(document_id: str):
    """Delete a saved resume document by MongoDB ID."""
    deleted = resume_service.repository.delete_resume(document_id)
    if not deleted:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Resume document not found or could not be deleted.",
        )
    return {"success": True, "message": "Resume record deleted successfully."}
