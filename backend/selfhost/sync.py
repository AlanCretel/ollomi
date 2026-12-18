"""Durable import of Omi's length-prefixed device/phone WAL files."""

import hashlib
import os
import re
import struct
import subprocess
import tempfile
import wave
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

import jwt
from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from sqlalchemy.exc import IntegrityError
from starlette.concurrency import run_in_threadpool

from selfhost.audio import conversation_chain, enqueue_audio, job_wire, storage_path
from selfhost.config import settings
from selfhost.db import Job, Record, ident, now, owned, transaction
from selfhost.security import current_user

router = APIRouter()
# A device whose clock was never set reports dates near the epoch.
EARLIEST_CAPTURE = datetime(2020, 1, 1, tzinfo=timezone.utc)


def capture_time(name):
    """Read the capture start a client puts last in a WAL name (`…_<epoch>.bin`).

    Seconds, or milliseconds for some devices. Returns None when the name has no
    believable time, so the caller falls back to the arrival time.
    """
    match = re.search(r"_(\d{13}|\d{10})\.bin$", name)
    if not match:
        return None
    value = int(match.group(1))
    captured = datetime.fromtimestamp(value / 1000 if len(match.group(1)) == 13 else value, timezone.utc)
    return captured if EARLIEST_CAPTURE <= captured <= now() + timedelta(minutes=5) else None


def decode_bin(source, destination, filename):
    match = re.search(r"_(lc3_fs1030|pcm16|pcm8|opus_fs320|opus)_(\d+)_(\d+)_fs(\d+)_", filename)
    if not match:
        raise HTTPException(422, "Unsupported WAL codec or filename")
    codec, rate, channels, frame_size = match.groups()
    rate, channels, frame_size = int(rate), int(channels), int(frame_size)
    if rate not in {8000, 16000, 24000, 48000} or channels not in {1, 2} or frame_size > rate * 120 // 1000:
        raise HTTPException(422, "Invalid WAL audio parameters")
    if codec == "lc3_fs1030" and (rate, channels, frame_size) != (16000, 1, 160):
        raise HTTPException(422, "Invalid Friend Pendant WAL audio parameters")
    width = 1 if codec == "pcm8" else 2
    decoder = None
    if codec in {"opus", "opus_fs320"}:
        import opuslib

        decoder = opuslib.Decoder(rate, channels)
    elif codec == "lc3_fs1030":
        from selfhost.lc3_audio import Lc3Decoder

        decoder = Lc3Decoder()
    samples = 0
    with source.open("rb") as input_file, wave.open(str(destination), "wb") as output:
        output.setnchannels(channels)
        output.setsampwidth(width)
        output.setframerate(rate)
        while prefix := input_file.read(4):
            if len(prefix) != 4:
                raise HTTPException(422, "Truncated WAL length prefix; original must be kept")
            length = struct.unpack("<I", prefix)[0]
            if not 0 < length <= 65536:
                raise HTTPException(422, "Invalid WAL frame length")
            frame = input_file.read(length)
            if len(frame) != length:
                raise HTTPException(422, "Truncated WAL frame; original must be kept")
            if decoder:
                try:
                    frame = decoder.decode(frame) if codec == "lc3_fs1030" else decoder.decode(frame, frame_size)
                except ValueError as error:
                    raise HTTPException(422, str(error)) from error
            if len(frame) % (width * channels):
                raise HTTPException(422, "Misaligned PCM frame")
            samples += len(frame) // (width * channels)
            if samples > rate * settings().max_audio_seconds:
                raise HTTPException(413, "Recording exceeds maximum duration")
            output.writeframes(frame)
    if not samples:
        raise HTTPException(422, "Empty WAL")


@router.post("/v2/sync-capture-manifest")
def manifest(body: dict, user=Depends(current_user)):
    from datetime import timedelta

    with transaction() as db:
        owned(db, user.id, body.get("conversation_id"), "conversation")
    claims = {
        "sub": user.id,
        "conversation_id": body["conversation_id"],
        "files": body.get("files", []),
        "aud": "ollomi-sync",
        "exp": now() + timedelta(hours=1),
    }
    return {"manifest": jwt.encode(claims, settings().secret_key.get_secret_value(), algorithm="HS256")}


def to_wav(source, name, directory, index):
    """Decode one WAL to 16 kHz mono and return its path."""
    decoded, normalized = directory / f"{index}.wav", directory / f"{index}-16k.wav"
    decode_bin(source, decoded, name)
    command = ["ffmpeg", "-nostdin", "-v", "error", "-i", str(decoded)]
    command += ["-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", str(normalized)]
    subprocess.run(command, check=True, capture_output=True, timeout=600)
    return normalized


def separate(parts, gap):
    """Group recordings so that a pause longer than `gap` starts another group.

    `parts` are `(start, end, path)` in play order. Without a believable time for
    every part nothing can be told apart, and they stay together.
    """
    groups = []
    for part in parts:
        previous = groups[-1][-1] if groups else None
        if previous and not (gap and part[0] and previous[1] and part[0] - previous[1] > gap):
            groups[-1].append(part)
        else:
            groups.append([part])
    return groups


def conversation_for(db, uid, conversation_id, start, end, gap):
    """The conversation of a capture that these recordings were made during, if any."""
    if not conversation_id or db.get(Record, conversation_id) is None:
        # The live conversation was deleted before its offline part arrived.
        # Refusing it made the app retry forever; keep the audio instead.
        return None
    for row in conversation_chain(db, uid, conversation_id):
        first, last = row.data.get("started_at"), row.data.get("last_audio_at")
        if not (gap and start and first and last):
            return row
        if start - gap <= datetime.fromisoformat(last) and end + gap >= datetime.fromisoformat(first):
            return row
    return None


def accept_files(uid, paths, names, receipt, conversation_id, language="auto"):
    """Store one upload and return the job that stands for all of it.

    The app batches whatever is pending, so one upload can hold recordings made
    hours apart. Each stretch becomes its own conversation and job; the returned
    job lists the others.
    """

    def receipt_id(index):
        suffix = f":{index}" if index else ""
        return str(uuid5(NAMESPACE_URL, f"ollomi:sync:{uid}:{receipt}{suffix}"))

    def accepted(index):
        with transaction() as db:
            previous = db.get(Record, receipt_id(index))
            return previous.data["job_id"] if previous else None

    if job_id := accepted(0):
        return job_id
    with transaction() as db:
        if conversation_id and db.get(Record, conversation_id) is not None:
            owned(db, uid, conversation_id, "conversation")
    gap = timedelta(minutes=settings().conversation_gap_minutes)
    # Clients send the newest recording first; a conversation must play forward.
    captures = [capture_time(name) for name in names]
    recordings = list(zip(captures, names, paths))
    if all(captures):
        recordings.sort(key=lambda item: item[:2])
    with tempfile.TemporaryDirectory(dir=settings().data_dir) as temporary:
        parts, samples = [], 0
        for index, (start, name, path) in enumerate(recordings):
            normalized = to_wav(path, name, Path(temporary), index)
            with wave.open(str(normalized), "rb") as audio:
                frames = audio.getnframes()
            samples += frames
            if samples > 16000 * settings().max_audio_seconds:
                raise HTTPException(413, "Batch exceeds maximum duration")
            known = all(captures)
            end = start + timedelta(seconds=frames / 16000) if known else None
            parts.append((start if known else None, end, normalized))
        groups = separate(parts, gap)
        siblings = []
        # The first group carries the receipt of the whole upload, so it goes
        # last: a retry after a crash finds the others by their own receipts.
        for index in reversed(range(len(groups))):
            job_id = accepted(index) or store_group(
                uid, groups[index], receipt_id(index), conversation_id, language, gap, siblings if index == 0 else None
            )
            siblings.insert(0, job_id)
        return siblings[0]


def store_group(uid, group, receipt_id, conversation_id, language, gap, siblings):
    start, end = group[0][0], group[-1][1]
    with transaction() as db:
        existing = conversation_for(db, uid, conversation_id, start, end, gap)
        target = existing.id if existing else None
        if existing:
            # A stamped conversation already carries the language its live
            # segment was captured with; keep every part on the same language.
            language = (existing.data or {}).get("language") or language
    captured_at = start or min((time for time, _, _ in group if time), default=None)
    file_id = ident()
    destination = storage_path(uid, file_id)
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        with wave.open(str(destination), "wb") as combined:
            combined.setnchannels(1)
            combined.setsampwidth(2)
            combined.setframerate(16000)
            for _, _, path in group:
                with wave.open(str(path), "rb") as source:
                    while chunk := source.readframes(16000 * 30):
                        combined.writeframes(chunk)
        with destination.open("rb") as durable:
            os.fsync(durable.fileno())
        return enqueue_audio(
            uid,
            file_id,
            "omi-recording.wav",
            language,
            conversation_id=target,
            receipt_id=receipt_id,
            file_count=len(group),
            captured_at=captured_at,
            captured_until=end,
            sibling_jobs=siblings,
        )["job_id"]
    except IntegrityError:
        destination.unlink(missing_ok=True)
        with transaction() as db:
            return owned(db, uid, receipt_id, "sync_receipt").data["job_id"]
    except BaseException:
        destination.unlink(missing_ok=True)
        raise


@router.post("/v2/sync-local-files", status_code=202)
async def sync_files(
    files: list[UploadFile] = File(...),
    conversation_id: str | None = None,
    user=Depends(current_user),
):
    if not 1 <= len(files) <= 100:
        raise HTTPException(422, "Upload 1–100 WAL files")
    digest = hashlib.sha256()
    total = 0
    try:
        with tempfile.TemporaryDirectory(dir=settings().data_dir) as temporary:
            paths, names = [], []
            for index, file in enumerate(files):
                name = file.filename or ""
                if Path(name).name != name or "\\" in name or not name.endswith(".bin"):
                    raise HTTPException(422, "Invalid WAL filename")
                path = Path(temporary) / f"{index}.bin"
                digest.update(name.encode() + b"\x00")
                with path.open("wb") as output:
                    while chunk := await file.read(1024 * 1024):
                        total += len(chunk)
                        if total > settings().max_upload_mb * 1024 * 1024:
                            raise HTTPException(413, "Batch exceeds upload limit")
                        digest.update(chunk)
                        await run_in_threadpool(output.write, chunk)
                paths.append(path)
                names.append(name)
            job_id = await run_in_threadpool(
                accept_files,
                user.id,
                paths,
                names,
                digest.hexdigest(),
                conversation_id,
                (user.preferences or {}).get("language") or "auto",
            )
            return {
                "job_id": job_id,
                "status": "queued",
                "total_files": len(files),
                "total_segments": len(files),
                "poll_after_ms": 3000,
            }
    finally:
        for file in files:
            await file.close()


@router.get("/v2/sync-local-files/{job_id}")
def sync_status(job_id: str, user=Depends(current_user)):
    with transaction() as db:
        job = db.get(Job, job_id)
        if not job or job.user_id != user.id:
            raise HTTPException(404, "Job not found")
        # One upload can have become several conversations; it is done when all are.
        jobs = [job, *(db.get(Job, sibling) for sibling in job.payload.get("sibling_jobs", []))]
        jobs = [item for item in jobs if item is not None]
        failed = [item for item in jobs if item.status in {"failed", "cancelled"}]
        active = [item for item in jobs if item.status in {"queued", "running"}]
        status = (active or failed or jobs)[0].status
        status = "failed" if status == "cancelled" else status
        count = sum(item.payload.get("file_count", 1) for item in jobs)
        success = status == "completed"
        conversations = [
            conversation
            for item in jobs
            for conversation in [item.payload["conversation_id"], *item.payload.get("split_conversations", [])]
        ]
        return {
            **job_wire(job),
            "status": status,
            "error": None if active else (failed or jobs)[0].error,
            "total_segments": count,
            "processed_segments": count if success else 0,
            "successful_segments": count if success else 0,
            "failed_segments": count if status == "failed" else 0,
            "result": (
                {
                    "new_memories": conversations,
                    "updated_memories": [],
                    "total_segments": count,
                    "failed_segments": 0,
                }
                if success
                else None
            ),
        }
