import asyncio
import base64
import json
import wave
from contextlib import aclosing
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import HTTPException

from app.routes import elevenlabs_voice
from app.schemas.self_hosted_voice import SelfHostedVoiceRequest
from app.services.self_hosted_voice_client import SelfHostedVoiceClient
from app.services.self_hosted_voice_provider import SelfHostedVoiceProvider
from app.services.voice_pcm_stream import (
    PCM_END, PCM_MEDIA_TYPE, VoiceStreamError, VoiceStreamUnsupported, pcm_lines, read_pcm_lines,
)
from voice_runtime.streaming_engine import OmniVoiceEngine


REVISION = "a" * 64


@pytest.mark.parametrize("kind,rate", [("qwen3-tts", 24000), ("voxcpm2", 48000)])
def test_gpu_adapter_releases_first_pcm_before_upstream_completes(kind, rate):
    async def run():
        release = asyncio.Event()
        closed = asyncio.Event()
        received = {}
        audio = base64.b64encode(b"\x01\x02" * 100).decode()

        class Output(httpx.AsyncByteStream):
            async def __aiter__(self):
                event = dict(type="speech.audio.delta", audio=audio, sample_rate=rate,
                             channels=1, response_format="pcm")
                yield b"data: " + json.dumps(event).encode() + b"\n\n"
                await release.wait()
                yield b'data: {"type":"speech.audio.done"}\n\n'

            async def aclose(self):
                closed.set()

        def serve(request):
            received.update(json.loads(request.content))
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=Output())

        async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
            engine = OmniVoiceEngine("http://127.0.0.1:8000", kind, REVISION, client=client)
            body = SelfHostedVoiceRequest(request_id=uuid4(), profile_id=uuid4(), voice_version=uuid4(),
                consent_revision=1, model_revision=REVISION, text="Hallo!", language="de",
                reference_wav_base64="dGVzdA==")
            async with aclosing(engine.stream_pcm(body)) as stream, aclosing(pcm_lines(stream)) as lines:
                first = await asyncio.wait_for(anext(lines), 1)
                assert json.loads(first) == {"rate": rate, "pcm": audio}
                assert not release.is_set()
                if kind == "qwen3-tts":
                    assert received["language"] == "German"
                    assert received["task_type"] == "Base"
                else:
                    assert "task_type" not in received
                release.set()
                assert await anext(lines) == PCM_END
            assert closed.is_set()

    asyncio.run(run())


def test_pcm_requires_success_marker_and_rejects_bad_sample_alignment():
    async def run():
        good = b'{"rate":24000,"pcm":"AQI="}\n'
        for wire in (good, b'{"rate":24000,"pcm":"AQ=="}\n' + PCM_END,
                     good + b'{"rate":48000,"pcm":"AQI="}\n' + PCM_END):
            with pytest.raises(VoiceStreamError):
                _ = [frame async for frame in read_pcm_lines(httpx.Response(200, content=wire))]

    asyncio.run(run())


def test_runtime_response_identity_mismatch_never_emits_pcm():
    async def run():
        runtime = SelfHostedVoiceClient("https://voice.example", "t" * 32)
        body = SelfHostedVoiceRequest(request_id=uuid4(), profile_id=uuid4(), voice_version=uuid4(),
            consent_revision=1, model_revision=REVISION, text="Hallo!", language="de",
            reference_wav_base64="dGVzdA==")
        response = httpx.Response(200, headers={"content-type": PCM_MEDIA_TYPE,
            "X-STAY-Request-ID": str(body.request_id), "X-STAY-Profile-ID": str(uuid4()),
            "X-STAY-Voice-Version": str(body.voice_version), "X-STAY-Model-Revision": REVISION},
            content=b'{"rate":24000,"pcm":"AQI="}\n' + PCM_END)
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: response)) as client:
            async with aclosing(runtime.stream_pcm(body, client=client)) as frames:
                with pytest.raises(VoiceStreamError):
                    await anext(frames)

    asyncio.run(run())


def test_gateway_does_not_stream_without_an_authorized_call(monkeypatch):
    def refuse(*_args, **_kwargs):
        raise HTTPException(409)

    monkeypatch.setattr(elevenlabs_voice, "require_profile_access", lambda **_: None)
    monkeypatch.setattr(elevenlabs_voice.VoiceTurnUsage, "reserve", refuse)
    body = elevenlabs_voice.CallVoiceStreamRequest(profile_id=uuid4(), text="Hallo",
        voice_version="generic", request_id=uuid4(), voice_call_id=uuid4(), conversation_id=uuid4())
    with pytest.raises(HTTPException) as error:
        asyncio.run(elevenlabs_voice.stream_call_voice(body, None, None))
    assert error.value.status_code == 409


def test_gateway_relays_early_audio_and_does_not_complete_failed_turn(monkeypatch):
    async def run():
        class Engine:
            async def stream_for_profile(self, **_kwargs):
                yield 24000, b"\x01\x02"
                raise VoiceStreamError("Private provider details")

        monkeypatch.setattr(elevenlabs_voice, "require_profile_access", lambda **_: None)
        monkeypatch.setattr(elevenlabs_voice, "require_profile_purposes", lambda *_: None)
        reservations = []
        monkeypatch.setattr(elevenlabs_voice.VoiceTurnUsage, "reserve",
                            lambda _, **kw: reservations.append(kw["voice_version"]))
        monkeypatch.setattr(elevenlabs_voice, "ElevenLabsVoiceService", Engine)
        body = elevenlabs_voice.CallVoiceStreamRequest(profile_id=uuid4(), text="Hallo",
            voice_version="generic", request_id=uuid4(), voice_call_id=uuid4(), conversation_id=uuid4())
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(voice_http=None)))
        response = await elevenlabs_voice.stream_call_voice(body, request, None)
        assert response.headers["X-STAY-Profile-ID"] == str(body.profile_id)
        async with aclosing(response.body_iterator) as frames:
            assert json.loads(await anext(frames)) == {"rate": 24000, "pcm": "AQI="}
            assert json.loads(await anext(frames)) == {"error": "unavailable"}
            with pytest.raises(StopAsyncIteration):
                await anext(frames)
        assert reservations == ["generic", "generic"]

    asyncio.run(run())


@pytest.mark.parametrize("already_played", [False, True])
def test_file_only_trained_voice_remains_pinned_and_never_restarts_audible_audio(already_played):
    async def run():
        sample = b"\x01\x02" * 10
        out = BytesIO()
        with wave.open(out, "wb") as wav:
            wav.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
            wav.writeframes(sample)
        out.seek(0)

        async def unsupported(_request, *, client):
            if already_played:
                yield 24000, sample
            raise VoiceStreamUnsupported()

        provider = SelfHostedVoiceProvider(object(), client=SimpleNamespace(stream_pcm=unsupported),
            references=SimpleNamespace(get=lambda **_: (b"source", REVISION, 1), validate=lambda **_: None))
        provider.synthesize = AsyncMock(return_value=out)
        profile, job = uuid4(), uuid4()
        async with aclosing(provider.stream_speech(
                client=None, profile_id=profile, job_id=job, text="Hallo", language="de")) as frames:
            assert await anext(frames) == (24000, sample)
            if already_played:
                with pytest.raises(VoiceStreamError):
                    await anext(frames)
                provider.synthesize.assert_not_awaited()
            else:
                with pytest.raises(StopAsyncIteration):
                    await anext(frames)
                provider.synthesize.assert_awaited_once_with(
                    profile_id=profile, job_id=job, text="Hallo", language="de", delivery=None)

    asyncio.run(run())
