# Ollomi backend

This is the deployed, self-hosted backend for the Ollomi Android fork. The original `backend/main.py` and cloud integrations remain as upstream reference; they are not imported by this service or included in its Docker image.

Use the root `compose.yaml`. See [installation and operation](../../docs/OLLomi_SELF_HOSTING.es.md), [research and design](../../docs/OLLomi_RESEARCH.es.md), and [validation](../../docs/OLLomi_VALIDATION.md).

## Components

- `main.py`, `config.py`: startup, capability discovery, configuration.
- `db.py`, `migrations/`: PostgreSQL records, sessions, durable jobs/events, pgvector. Migrations are required before startup.
- `security.py`, `accounts.py`, `admin.py`, `profiles.py`: local Argon2 passwords, idempotent administrator bootstrap, short-lived access JWTs, rotating refresh tokens, administrator-managed inference profiles and encrypted credentials.
- `audio.py`, `sync.py`, `worker.py`: bounded uploads, framed Omi WAL/Opus decoding, live WebSocket capture, durable processing and lease fencing. The original `Friend` uses Omi's PCM8/Opus BLE path; `Friend_…` uses 30-byte, 10 ms, 16 kHz LC3 frames decoded by `lc3_audio.py` and Debian's `liblc3-0`, both live and from batch WAL. Audio retries retain originals. Recording parts are serialized per conversation. Live transcription uses bounded eight-second preview windows; a slow or failed preview never blocks or truncates the durable recording.
- `extraction.py`: conservative validation of model-produced summaries, commitments, dated events, decisions, goals, people and memories. Dates without a timezone remain text and never become automatic reminders.
- `records.py`, `mobile.py`, `playback.py`: owner-scoped Omi mobile contracts, signed playback URLs bound to a live session, export and deletion.

Transcript segments use cumulative audio-part offsets in `file_ids` order. Mobile conversation responses expose `audio_files` in that order even after a part is retried; the Android playlist can therefore seek to a segment and stop at its end without a conversation-level MP3. If any part is unavailable, segment taps fail closed instead of jumping to the wrong recording. The existing `conversation_audio` response remains `null` for this backend.
- `search.py`, `chat.py`: owner-scoped vector/text retrieval and streamed chat. Embedding generations isolate incompatible models; changes queue reindexing.
- `integrations.py`: explicit exports to local WebDAV, CalDAV VTODO, webhooks; explicit MCP Streamable HTTP tool discovery/calls. Administrator credentials are never returned.
- `tts.py`, `firmware.py`: local Piper synthesis and operator-provisioned firmware.
- `knowledge_graph.py`: owner-scoped mind map generated from conversation and memory records; no graph database or extra model.
- `static_map.py`: authenticated OpenStreetMap preview images, with a persistent seven-day tile cache and a configurable tile-server URL.

## Development

Python 3.11. Install `requirements.txt` and `requirements-test.txt` in an isolated environment. Run `PYTHONPATH=backend pytest backend/selfhost/tests -q` from the repository root. Unit tests use SQLite and mock the Redis login limiter; they do not replace the real PostgreSQL/inference smoke test.

`docker compose -f compose.yaml -f deploy/compose.dev.yaml up -d` mounts the source for development. Restart changed Python services. Production uses the image without this override.

Data modifications and durable work admission share a PostgreSQL transaction. Celery/Redis messages are delivery hints; the scheduler recovers queued jobs and expired leases. A failed provider call marks the job failed; explicit retry is available through `/v1/import/jobs/{id}/retry`. Completed transcripts survive a later summary failure. Provider credentials are encrypted with a key derived from `OLLOMI_SECRET_KEY`; preserve this secret together with the database backup.

`GET /v1/users/private-cloud-sync` returns the authenticated user's global audio-retention preference and `POST /v1/users/private-cloud-sync?value=<bool>` changes it. New audio jobs snapshot that choice as `retain_audio`, regardless of whether they came from live capture, phone audio, an SD/WAL sync or an import. The default is `false`: after successful processing, Ollomi keeps the conversation and transcript but queues deletion of the source audio. Failed jobs keep the original for retry, and legacy jobs without the field keep their audio. Preference changes never retroactively delete older recordings.

Login and refresh also return a `capture_token`. It lasts as long as the session, opens `/v4/listen` only and is refused by every other route. The Android service uses it to keep streaming a pendant while the app is closed, when nothing can refresh the 15-minute access token. Signing out or revoking the session disables it at once.

A refresh token is replaced at each use. The one it replaces stays valid for 24 hours, so a phone that never received the answer can retry instead of being signed out. Signing out or revoking the session ends both.

`POST /v2/voice-message/transcribe` turns audio dictated in the chat into text (`{"transcript": …}`) and stores nothing.

A pause of `OLLOMI_CONVERSATION_GAP_MINUTES` (10 by default, also editable in the admin panel, 0 disables it) separates discussions. It applies to pending recordings sent together, to a capture that reconnects later with the same id, and to long stretches without speech inside one recording. Cuts fall in the middle of the pause and no audio is dropped. Files imported by hand and starred conversations are never cut.

A conversation in which the summary model finds nothing worth reading again (songs, television, isolated words) and from which no fact was extracted is marked `discarded`. It is hidden from the main list, never deleted; the app shows it with *Show discarded conversations*. Files imported by hand and starred conversations are never hidden.

After `last_memory`, `/v4/listen` emits additive `service_status` events. Their public contract is `ready`, `audio_received`, `transcribing`, `no_speech`, `live_stt_unavailable` or `transcription_delayed`, always with `source`; `audio_received` also includes a normalized `audio_level` in the range 0–1. Provider errors are deliberately not exposed. Old clients can ignore these events and continue receiving transcript segment arrays and the final processing event.

After each transcript, the selected chat profile returns a structured extraction. Ollomi persists task, memory, goal, decision and calendar-event records with provenance from their source conversation. It stores a deadline only when the model returned an ISO-8601 instant with a timezone; ambiguous wording is retained as `due_text` or `date_text` for review. Events are therefore ready for a future CalDAV `VEVENT` exporter, while the current CalDAV export is deliberately limited to explicit task `VTODO` exports.

Inference can be owned entirely by the host environment. Ordered `OLLOMI_STT1_*`, `OLLOMI_CHAT1_*` and `OLLOMI_EMBEDDING1_*` entries are synchronized as read-only profiles; increasing suffixes are tried as fallbacks. When a purpose has environment profiles, per-user selection and app-side editing are disabled for that purpose. Runtime success/failure state is exposed without URLs or credentials through `/v1/ai-status`.

The local speech and Ollama containers use the Compose profiles `local-whisper` and `local-ollama`. `OLLOMI_SEED_LOCAL_WHISPER` and `OLLOMI_SEED_LOCAL_OLLAMA` control whether matching default database profiles are created. An external-only deployment leaves both false, activates neither Compose profile and must provide numbered STT, chat and embedding profiles before processing audio.

`OLLOMI_ADMIN_EMAIL` and `OLLOMI_ADMIN_PASSWORD` create the initial administrator once during startup. Existing accounts are never modified. The CLI also accepts `create-admin` and `reset-password` with `--password-env NAME` or `--password-stdin`, so automation never needs to expose a password in the process argument list. Remove the bootstrap password from the container environment after the first successful login.

Environment profile hostnames may be temporarily unresolved during startup; the seed logs a warning and continues. URL policy and DNS are checked again immediately before every provider call, so an unavailable or disallowed target still fails closed at use time.

The API currently supports the core mobile contracts, not every commercial/cloud endpoint in upstream Omi. Exact limitations are listed in the validation document.
