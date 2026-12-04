"""STAY runtime adapter for a private, loopback-only vLLM-Omni GPU process."""

import json
import re
from urllib.parse import urlsplit

import httpx

from app.services.voice_pcm_stream import PCMStreamFormat, VoiceStreamError, decode_pcm


QWEN_LANGUAGES = dict(zip(
    "zh en ja ko de fr ru pt es it".split(),
    "Chinese English Japanese Korean German French Russian Portuguese Spanish Italian".split(),
))


class OmniVoiceEngine:
    def __init__(self, base_url, model_kind, revision, *, client=None):
        url = urlsplit(base_url)
        if (url.scheme != "http" or url.hostname not in {"127.0.0.1", "::1"}
                or not url.port or url.username or url.password or url.path not in {"", "/"}
                or url.query or url.fragment):
            raise ValueError("The GPU model server must use a loopback address")
        if model_kind not in {"qwen3-tts", "voxcpm2"} or not re.fullmatch(r"[a-f0-9]{64}", revision):
            raise ValueError("A supported engine and pinned model revision are required")
        self.base_url = base_url.rstrip("/")
        self.kind = model_kind
        self.revision = revision
        self.client = client or httpx.AsyncClient(
            timeout=httpx.Timeout(12, connect=3), follow_redirects=False, trust_env=False,
        )

    async def close(self):
        await self.client.aclose()

    async def verify_readiness(self):
        response = await self.client.get(self.base_url + "/v1/models", timeout=3)
        response.raise_for_status()
        if [item["id"] for item in response.json()["data"]] != [self.revision]:
            raise VoiceStreamError("GPU server model does not match the pinned revision")

    async def stream_pcm(self, request):
        if request.model_revision != self.revision:
            raise VoiceStreamError("Voice revision changed")
        payload = {
            "model": self.revision, "input": request.text, "response_format": "pcm",
            "stream": True, "stream_format": "sse",
            "ref_audio": "data:audio/wav;base64," + request.reference_wav_base64,
        }
        if self.kind == "qwen3-tts":
            language = QWEN_LANGUAGES.get(request.language)
            if language is None:
                raise VoiceStreamError("The GPU model does not support this language")
            payload.update(task_type="Base", language=language, x_vector_only_mode=True)
        fmt = PCMStreamFormat()
        async with self.client.stream(
            "POST", self.base_url + "/v1/audio/speech", json=payload,
            headers={"Accept": "text/event-stream"},
        ) as response:
            if response.status_code != 200 or not response.headers.get("content-type", "").startswith("text/event-stream"):
                raise VoiceStreamError("The GPU did not return an audio stream")
            async for line in response.aiter_lines():
                if not line.startswith("data:"):
                    continue
                if len(line) > 2_000_000:
                    raise VoiceStreamError("GPU audio frame exceeded its limit")
                try:
                    event = json.loads(line[5:])
                    kind = event["type"]
                    if kind == "speech.audio.done" and fmt.non_silent and not event.get("truncated", False):
                        return
                    if kind != "speech.audio.delta" or event["response_format"] != "pcm" or event["channels"] != 1:
                        raise VoiceStreamError("GPU speech generation failed or was truncated")
                    rate = event["sample_rate"]
                    data = decode_pcm(event["audio"], rate)
                except (KeyError, TypeError, ValueError):
                    raise VoiceStreamError("Invalid GPU speech event") from None
                fmt.accept(rate, data)
                yield rate, data
        raise VoiceStreamError("GPU speech ended without confirmation")
