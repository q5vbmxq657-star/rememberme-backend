# STAY Voice streaming

The iOS Voice call uses authenticated, incremental mono PCM at 24 or 48 kHz.
The gateway keeps profile, call reservation and pinned voice identity authoritative.
Personalized provider failures never switch the caller to a different voice.
The file endpoint remains for older deployments, previews and avatar media.
The voice stream has a separate terminal event; transport EOF is not success.

## Call and release contract

- Apply migration `049_call_voice_selection` and deploy the backend before the iOS build. New clients send `voice_preference` on call creation and require the returned selection. Existing leases without that field remain usable by older clients.
- `automatic` selects a trained version only when it is ready, included in the caller's plan and permitted for the profile. `generic` explicitly requests the STAY voice. A saved trained version and permission to use it are separate states.
- The version stays fixed through renewal, reply streaming and training replacements. Losing permissions or paid access does not silently change a call's voice. File-only self-hosted engines still emit PCM through the bound call endpoint.
- If no additional time is available, the call may use the seconds already reserved. A network failure is not proof of an exhausted allowance.

**Device gate:** On the same staged backend and TestFlight build, test Free with and without a trained profile, Plus with a trained profile, and a Family caller. In German and English, verify the first "hello", an opening after silence, alternating turns, interruptions, and the final reserved seconds. Verify the training flow separately: saved sample, pending/verification, active version, replacement and cancellation. Record audible latency from the phone for both voices and retain p50/p95. `voice_first_audio_queued_ms` and `voice_greeting_audio_queued_ms` are diagnostic timing only, not proof of audibility. Video calls stay off while this gate is open.

## GPU acceptance (staging only)

Run on an authorized Linux/NVIDIA CUDA host. Use a reviewed, pinned vLLM-Omni
release that implements the speech SSE endpoint for the requested models. Download
each approved model snapshot to a read-only directory. Record the snapshot hash
and serving version in the run log. Do not mount production profiles or keys.

1. Pick Qwen3-TTS 12Hz 0.6B Base, Qwen3-TTS 12Hz 1.7B Base or
   `openbmb/VoxCPM2`. Start **one** model per test run:
   `vllm serve "$MODEL_DIRECTORY" --omni --host 127.0.0.1 --port 8000 --served-model-name "$STAY_VOICE_MODEL_REVISION"`.
   The served name is the SHA-256 of the approved deployment manifest. Disable
   request logging and use only consented benchmark samples. Keep vLLM on loopback.
2. Set `STAY_VOICE_OMNI_URL=http://127.0.0.1:8000`. Use the same private
   German/English fixture set for all runs. The input format is a JSON array
   of `SelfHostedVoiceRequest` payloads; use the existing benchmark fixture contract.
3. Run `python -m voice_runtime.benchmark --engine qwen3-tts --cases "$CASES" --output "$RESULTS" --max-p95-seconds 1.0`.
   Repeat with a new result directory for each snapshot, using `--engine voxcpm2`
   for that model. This command checks for NVIDIA hardware, saves a private WAV
   set for blind listening, and reports warm first-PCM p50/p95 and real-time factor.
   The warm gate excludes the first run; cold results remain in the report.
4. On the chosen GPU host, run the existing `voice_runtime.server:create_app`
   entry point with `STAY_VOICE_ENGINE=qwen3-tts` or `voxcpm2`, the same pinned
   revision and the private runtime credential. Expose only the STAY runtime
   through authenticated TLS ingress. Existing encrypted reference versions stay
   bound to the model that prepared them. Create new versions for a migration.
5. In staging, compare iPhone calls against the existing ElevenLabs voice baseline.
   Use `ELEVENLABS_STREAM_MODEL_ID=eleven_flash_v2_5` for the HTTP streaming
   comparison without changing the existing preview/file model. Verify endpoint
   and account support before trying other model IDs. Record end-of-speech to
   audible playback, interruption behavior, failure rate, and identity by language.
   Do not infer device latency or quality from GPU timing alone.

No automatic traffic switch, GPU provisioning or video changes are part of this deployment.
