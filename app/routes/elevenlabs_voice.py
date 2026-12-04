from __future__ import annotations

import asyncio
from contextlib import aclosing
from typing import List
from uuid import UUID

VOICE_SYNTHESIS_TIMEOUT_SECONDS = 15

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Request,
    Response,
    UploadFile,
    status,
)
from fastapi.responses import StreamingResponse, JSONResponse
from starlette.concurrency import run_in_threadpool
import httpx
import psycopg
from app.services.digital_human_profile_repository import DigitalHumanProfileRepositoryError, StaleVoiceTrainingError
from app.services.avatar_media_analysis_service import AvatarMediaAnalysisUnavailableError
from pydantic import BaseModel, Field
from app.schemas.voice_delivery import VoiceDelivery
from app.services.conversation_usage import VoiceTurnUsage
from app.services.free_voice_trial import voice_version_for_account
from app.services.voice_pcm_stream import PCM_MEDIA_TYPE, VoiceStreamError, VoiceStreamUnsupported, pcm_lines

from app.services.elevenlabs_voice_service import (
    ElevenLabsVoiceConflictError,
    ElevenLabsVoiceError,
    ElevenLabsVoiceProviderError,
    ElevenLabsVoiceService,
    ElevenLabsVoiceValidationError,
    VoiceCloneSample,
)
from app.security.profile_authorization import require_profile_access
from app.security.purpose_authorization import require_profile_purposes
from app.security.user_auth import (
    AuthenticatedSessionPrincipal,
    require_authenticated_principal,
)


router = APIRouter(
    prefix="/v1/elevenlabs",
    tags=["elevenlabs"],
)


class ProfileVoiceTTSRequest(BaseModel):
    profile_id: UUID
    text: str = Field(
        min_length=1,
        max_length=8_000,
    )
    delivery: VoiceDelivery | None = None
    voice_version: str | None = Field(default=None, min_length=1, max_length=100)
    language: str | None = Field(default=None, min_length=2, max_length=12)


class CallVoiceStreamRequest(ProfileVoiceTTSRequest):
    request_id: UUID
    voice_call_id: UUID
    conversation_id: UUID
    voice_version: str = Field(min_length=1, max_length=100)


@router.post("/tts/stream")
async def stream_call_voice(
    body: CallVoiceStreamRequest,
    request: Request,
    principal: AuthenticatedSessionPrincipal = Depends(require_authenticated_principal),
):
    if not body.text.strip():
        raise HTTPException(422, "Speech text is empty.")
    usage = VoiceTurnUsage(principal, body)
    purposes = {"memory_context"} if body.voice_version == "generic" else {"memory_context", "voice_synthesis"}

    async def verify():
        await run_in_threadpool(require_profile_access, principal=principal, profile_id=body.profile_id)
        await run_in_threadpool(usage.reserve, voice_version=body.voice_version)
        await run_in_threadpool(require_profile_purposes, body.profile_id, purposes)

    try:
        await verify()
    except psycopg.Error:
        raise HTTPException(503, "The voice call could not be verified.") from None

    async def frames():
        sent = False
        try:
            async with asyncio.timeout(45):
                service = await run_in_threadpool(ElevenLabsVoiceService)
                next_check = 0.0
                async with aclosing(service.stream_for_profile(
                    client=request.app.state.voice_http, profile_id=body.profile_id, text=body.text,
                    voice_version=body.voice_version, language=body.language, delivery=body.delivery,
                )) as stream, aclosing(pcm_lines(stream)) as lines:
                    async for line in lines:
                        now = asyncio.get_running_loop().time()
                        if now >= next_check:
                            await verify()
                            next_check = now + 1
                        yield line
                        sent = True
        except VoiceStreamUnsupported:
            if not sent:
                yield b'{"error":"unsupported"}\n'
        except HTTPException as error:
            yield (b'{"error":"unavailable"}\n' if error.status_code >= 500
                   else b'{"error":"authorization"}\n')
        except (ElevenLabsVoiceConflictError, StaleVoiceTrainingError):
            yield b'{"error":"authorization"}\n'
        except (VoiceStreamError, httpx.HTTPError, psycopg.Error, ElevenLabsVoiceError,
                DigitalHumanProfileRepositoryError, ValueError, TimeoutError):
            yield b'{"error":"unavailable"}\n'

    return StreamingResponse(frames(), media_type=PCM_MEDIA_TYPE, headers={
        "Cache-Control": "no-store, no-transform",
        "X-Accel-Buffering": "no",
        "X-STAY-Request-ID": str(body.request_id),
        "X-STAY-Profile-ID": str(body.profile_id),
        "X-STAY-Voice-Version": body.voice_version,
    })


@router.get("/health")
async def health():
    return {
        "status": "ok",
        "service": "elevenlabs",
    }


@router.get("/voices")
async def list_voices():
    try:
        service = ElevenLabsVoiceService()
        return await service.list_voices()

    except ElevenLabsVoiceError as error:
        raise HTTPException(
            status_code=503,
            detail="Voices are temporarily unavailable.",
        ) from error


@router.post(
    "/profiles/{profile_id}/clone",
    status_code=status.HTTP_201_CREATED,
)
async def clone_profile_voice(
    profile_id: UUID,
    display_name: str = Form(...),
    consent_verified: bool = Form(...),
    idempotency_key: str = Form(...),
    remove_background_noise: bool = Form(False),
    files: List[UploadFile] = File(...),
    principal: AuthenticatedSessionPrincipal = Depends(
        require_authenticated_principal
    ),
):
    uploads: List[
        VoiceCloneSample
    ] = []

    try:
        await run_in_threadpool(require_profile_access, principal=principal, profile_id=profile_id)
        if len(files) > ElevenLabsVoiceService.max_samples:
            raise ElevenLabsVoiceValidationError("Too many voice samples.")
        total_bytes = 0
        for upload in files:
            read_limit = min(
                ElevenLabsVoiceService.max_sample_bytes,
                ElevenLabsVoiceService.max_total_bytes - total_bytes,
            )
            data = await upload.read(max(0, read_limit) + 1)
            if len(data) > read_limit:
                raise HTTPException(
                    status_code=413,
                    detail="These recordings are too large. Please use shorter recordings.",
                )
            total_bytes += len(data)

            uploads.append(
                VoiceCloneSample(
                    filename=(
                        upload.filename
                        or "voice-sample"
                    ),
                    content_type=(
                        upload.content_type
                        or "application/octet-stream"
                    ),
                    data=data,
                )
            )

        service = await run_in_threadpool(ElevenLabsVoiceService)
        await run_in_threadpool(require_profile_access, principal=principal, profile_id=profile_id)

        result = await service.clone_voice(
            profile_id=profile_id,
            display_name=display_name,
            samples=uploads,
            consent_verified=(
                consent_verified
            ),
            remove_background_noise=(
                remove_background_noise
            ),
            idempotency_key=(
                idempotency_key
            ),
        )

        await run_in_threadpool(require_profile_access, principal=principal, profile_id=profile_id)
        return {
            "job_id": str(result.job_id),
            "profile_id":
                str(result.profile_id),
            "status": result.status,
            "voice_ready": (
                result.status == "ready"
            ),
            "requires_verification":
                result.requires_verification,
        }

    except ElevenLabsVoiceValidationError as error:
        raise HTTPException(
            status_code=422,
            detail=error.safe_user_message,
        ) from error

    except StaleVoiceTrainingError as error:
        raise HTTPException(status_code=409,
            detail="The selected voice changed. Refresh before trying again.") from error

    except ElevenLabsVoiceConflictError as error:
        raise HTTPException(
            status_code=409,
            detail=(
                "Voice creation is already running or its previous result "
                "cannot be retried safely. Your recording remains saved."
            ),
        ) from error

    except ElevenLabsVoiceProviderError as error:
        if error.status_code == 422 and error.provider_code == "invalid_audio":
            raise HTTPException(status_code=422,
                detail="This recording could not be read as audio. Choose another voice recording.") from error
        detail = (
            "Voice creation capacity is temporarily unavailable. "
            "Your recording remains saved."
            if error.is_capacity_unavailable
            else (
                "Voice creation is temporarily unavailable. "
                "Your recording remains saved."
            )
        )
        raise HTTPException(
            status_code=503,
            detail=detail,
        ) from error

    except AvatarMediaAnalysisUnavailableError as error:
        raise HTTPException(status_code=503,
            detail="Recording checks are temporarily unavailable. Please try again shortly.") from error

    except (httpx.HTTPError, psycopg.Error, DigitalHumanProfileRepositoryError, ElevenLabsVoiceError, TimeoutError) as error:
        raise HTTPException(status_code=503,
            detail="Voice creation is temporarily unavailable. Please try again shortly.") from error

    finally:
        for upload in files:
            await upload.close()


@router.get(
    "/profiles/{profile_id}/status",
)
async def profile_voice_status(
    profile_id: UUID,
    principal: AuthenticatedSessionPrincipal = Depends(
        require_authenticated_principal
    ),
):
    try:
        await run_in_threadpool(require_profile_access, principal=principal, profile_id=profile_id)
        service = await run_in_threadpool(ElevenLabsVoiceService)
        result = await run_in_threadpool(service.status_for_profile, profile_id)
        if (result.get("pending_training") or {}).get("requires_verification") is True:
            try:
                await service.refresh_voice_verification(profile_id)
            except (ElevenLabsVoiceProviderError, httpx.HTTPError, TimeoutError):
                # Provider availability does not change the stored active voice.
                pass
            result = await run_in_threadpool(service.status_for_profile, profile_id)
        if result.get("voice_ready") is True and result.get("active_voice_version"):
            version = str(result["active_voice_version"])
            allowed_version = await run_in_threadpool(voice_version_for_account, principal, version)
            result = {**result, "trained_voice_in_plan": allowed_version == version}
        await run_in_threadpool(require_profile_access, principal=principal, profile_id=profile_id)
        return JSONResponse(result, headers={"Cache-Control": "no-store"})
    except (httpx.HTTPError, psycopg.Error, DigitalHumanProfileRepositoryError, ElevenLabsVoiceError, TimeoutError) as error:
        raise HTTPException(status_code=503,
            detail="Voice status is temporarily unavailable. Please try again shortly.") from error


@router.post("/tts")
async def synthesize_profile_voice(
    request: ProfileVoiceTTSRequest,
    principal: AuthenticatedSessionPrincipal = Depends(
        require_authenticated_principal
    ),
):
    await run_in_threadpool(require_profile_access, principal=principal, profile_id=request.profile_id)
    try:
        service = await run_in_threadpool(ElevenLabsVoiceService)

        selected_voice_version = await run_in_threadpool(
            voice_version_for_account, principal, request.voice_version)

        async with asyncio.timeout(VOICE_SYNTHESIS_TIMEOUT_SECONDS):
            synthesis = await service.synthesize_for_profile(
                profile_id=(
                    request.profile_id
                ),
                text=request.text,
                delivery=request.delivery,
                voice_version=selected_voice_version,
                **({"language": request.language} if request.language else {}),
            )

        await run_in_threadpool(require_profile_access, principal=principal, profile_id=request.profile_id)
        return StreamingResponse(
            synthesis.audio_stream,
            media_type=synthesis.media_type,
            headers={
                "Cache-Control": "no-store",
                "Content-Disposition": (
                    "inline; "
                    + ("filename=rememberme-voice.wav" if synthesis.media_type == "audio/wav"
                       else "filename=rememberme-voice.mp3")
                ),
                "X-STAY-Voice-Mode": (
                    synthesis.voice_mode
                ),
                **({"X-STAY-Voice-Version": selected_voice_version} if selected_voice_version else {}),
            },
        )

    except ElevenLabsVoiceConflictError as error:
        raise HTTPException(status_code=409, detail="This call voice is no longer available. Start a new call to use the current voice.") from error
    except ElevenLabsVoiceValidationError as error:
        raise HTTPException(
            status_code=422,
            detail="This voice request is not valid for the selected profile.",
        ) from error

    except ElevenLabsVoiceProviderError as error:
        raise HTTPException(
            status_code=503,
            detail="Voice playback is temporarily unavailable. Please try again.",
        ) from error
    except (httpx.HTTPError, psycopg.Error, DigitalHumanProfileRepositoryError, ElevenLabsVoiceError, TimeoutError) as error:
        raise HTTPException(status_code=503,
            detail="Voice playback is temporarily unavailable. Please try again.") from error


@router.delete(
    "/profiles/{profile_id}/voice",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_profile_voice(
    profile_id: UUID,
    principal: AuthenticatedSessionPrincipal = Depends(
        require_authenticated_principal
    ),
) -> Response:
    await run_in_threadpool(
        require_profile_access,
        principal=principal,
        profile_id=profile_id,
    )
    try:
        service = await run_in_threadpool(ElevenLabsVoiceService)

        await service.delete_profile_voice(
            profile_id=profile_id
        )

        return Response(
            status_code=status.HTTP_204_NO_CONTENT
        )

    except ElevenLabsVoiceConflictError as error:
        raise HTTPException(
            status_code=409,
            detail="The voice changed during deletion. Refresh before trying again.",
        ) from error
    except ElevenLabsVoiceError as error:
        raise HTTPException(
            status_code=503,
            detail="We could not remove this voice right now. Please try again.",
        ) from error
