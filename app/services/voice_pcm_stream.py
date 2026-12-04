"""Version 1 of the incremental mono PCM transport."""

import base64
import binascii
import json


PCM_MEDIA_TYPE = "application/x-stay-pcm+ndjson"
PCM_RATES = {24000, 48000}
PCM_FRAME_BYTES = 4800
PCM_END = b'{"end":true}\n'


class VoiceStreamError(Exception):
    pass


class VoiceStreamUnsupported(VoiceStreamError):
    pass


def decode_pcm(encoded, rate):
    try:
        if type(rate) is not int or rate not in PCM_RATES or not isinstance(encoded, str):
            raise ValueError()
        data = base64.b64decode(encoded, validate=True)
        if not data or len(data) % 2:
            raise ValueError()
        return data
    except (ValueError, binascii.Error):
        raise VoiceStreamError("Invalid PCM format") from None


class PCMStreamFormat:
    def __init__(self):
        self.rate = None
        self.total = 0
        self.non_silent = False

    def accept(self, rate, data):
        if rate not in PCM_RATES or (self.rate is not None and rate != self.rate):
            raise VoiceStreamError("Voice stream format changed")
        self.rate = rate
        self.total += len(data)
        if not data or len(data) % 2 or self.total > rate * 2 * 90:
            raise VoiceStreamError("Invalid PCM length")
        self.non_silent = self.non_silent or any(data)


async def pcm_lines(chunks):
    fmt = PCMStreamFormat()
    async for rate, data in chunks:
        fmt.accept(rate, data)
        for offset in range(0, len(data), PCM_FRAME_BYTES):
            encoded = base64.b64encode(data[offset:offset + PCM_FRAME_BYTES])
            yield b'{"rate":%d,"pcm":"%s"}\n' % (rate, encoded)
    if not fmt.non_silent:
        raise VoiceStreamError("Empty or silent PCM stream")
    yield PCM_END


async def read_pcm_lines(response):
    fmt = PCMStreamFormat()
    async for line in response.aiter_lines():
        if len(line) > 6600:
            raise VoiceStreamError("Voice frame exceeded its limit")
        try:
            event = json.loads(line)
            if event == {"end": True} and fmt.non_silent:
                return
            rate = event["rate"]
            data = decode_pcm(event["pcm"], rate)
        except (ValueError, TypeError, KeyError):
            raise VoiceStreamError("Invalid voice frame") from None
        if len(data) > PCM_FRAME_BYTES:
            raise VoiceStreamError("Voice frame exceeded its limit")
        fmt.accept(rate, data)
        yield rate, data
    raise VoiceStreamError("Voice stream ended without confirmation")
