"""RQ worker tasks — full recording processing pipeline.

process_recording_job()        — Phase 1: download + submit to AssemblyAI
continue_after_transcription() — Phase 2: 10-step pipeline after AssemblyAI callback
retry_email_only()             — Re-send emails for email_failed jobs without re-running pipeline
"""
import logging
import os
import sys
import uuid
from datetime import datetime, timedelta

import redis
import redis.exceptions
from rq import Queue

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from google.api_core import exceptions as gcs_exceptions
import httpx
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker, Session

from api.config import settings
from api.models.recording_job import RecordingJob
from api.models.processing_log import ProcessingLog
from api.models.user import User
from api.models.user_speech_profile import UserSpeechProfile
from api.services.gcs import download_recording, delete_temp_file
from api.services.assemblyai import fetch_transcript, upload_audio, submit_transcription
from api.services.glossary import get_company_glossary, build_boost_terms
from api.services.openai_summary import (
    extract_customer_identity,
    _build_customer_label,
    _CUSTOMER_IDENTITY_CONFIDENCE_THRESHOLD,
    classify_speakers,
    generate_subject_line,
    generate_html_summary,
    generate_transcript_html,
    update_speech_profile,
)
from api.services.email import (
    send_summary_email,
    send_transcript_email,
    send_admin_alert_bad_recipient,
    _send_plain,
    _SendGridRecipientError,
    _SendGridAuthError,
)
from api.services.parser import parse_recording_path
from sqlalchemy import select, func

logger = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s — %(message)s")

_engine = None
_SessionLocal = None


def _get_session():
    global _engine, _SessionLocal
    if _SessionLocal is None:
        _engine = create_engine(settings.DATABASE_URL, pool_pre_ping=True)
        _SessionLocal = sessionmaker(bind=_engine)
    return _SessionLocal()

RETRY_DELAYS = [0, 120, 600, 1800]  # immediate, 2m, 10m, 30m

NON_RETRYABLE = [
    "unsupported file", "empty file", "invalid object",
    "no matching user", "invalid api key", "401", "403", "404", "file not found",
]


def _is_retryable(error_msg: str) -> bool:
    return not any(p in error_msg.lower() for p in NON_RETRYABLE)


def _log(session: Session, job_id, level: str, message: str, metadata: dict = None):
    entry = ProcessingLog(
        recording_job_id=job_id,
        level=level,
        message=message,
        metadata_json=metadata,
        created_at=datetime.utcnow(),
    )
    session.add(entry)
    session.commit()


def _set_status(session: Session, job: RecordingJob, status: str, error: str = None):
    job.status = status
    if error:
        job.error_message = error
    if status == "processing":
        job.started_at = datetime.utcnow()
    elif status in ("completed", "failed", "email_failed"):
        job.completed_at = datetime.utcnow()
    session.commit()


def _alert_admin_failure(job: RecordingJob, reason: str) -> None:
    """Send a plain-text admin alert synchronously. Never raises."""
    if not settings.ADMIN_EMAIL:
        return
    subject = f"3CX Recording Job Failed — {job.gcs_object_name}"
    body = (
        f"A recording job has failed.\n\n"
        f"Job ID:       {job.id}\n"
        f"File:         {job.gcs_object_name}\n"
        f"Status:       {job.status}\n"
        f"Retry Count:  {job.retry_count}\n"
        f"Reason:       {reason}\n\n"
        f"Dashboard: {settings.APP_URL}/admin/jobs/{job.id}\n"
    )
    try:
        _send_plain(settings.ADMIN_EMAIL, subject, body)
    except Exception as exc:
        logger.error("Failed to send admin failure alert: %s", exc)


def _handle_failure(session: Session, job: RecordingJob, error_msg: str):
    job.retry_count = (job.retry_count or 0) + 1
    max_retries = settings.MAX_RETRIES

    # If Phase 1 already completed (transcript_id exists), retry Phase 2 only —
    # avoids paying for a second AssemblyAI transcription on OpenAI/email failures.
    if job.assemblyai_transcript_id and _is_retryable(error_msg):
        delay = RETRY_DELAYS[min(job.retry_count - 1, len(RETRY_DELAYS) - 1)]
        if job.retry_count <= max_retries:
            job.status = "queued"
            job.error_message = f"Retry {job.retry_count}/{max_retries} (phase2): {error_msg}"
            session.commit()
            _log(session, job.id, "warning", f"Retrying Phase 2 in {delay}s (attempt {job.retry_count})")
            r = redis.from_url(settings.REDIS_URL)
            q = Queue("default", connection=r)
            if delay > 0:
                q.enqueue_in(
                    timedelta(seconds=delay),
                    "worker.tasks.continue_after_transcription",
                    str(job.id),
                    job.assemblyai_transcript_id,
                )
            else:
                q.enqueue(
                    "worker.tasks.continue_after_transcription",
                    str(job.id),
                    job.assemblyai_transcript_id,
                )
            return

    if _is_retryable(error_msg) and job.retry_count <= max_retries:
        delay = RETRY_DELAYS[min(job.retry_count - 1, len(RETRY_DELAYS) - 1)]
        job.status = "queued"
        job.error_message = f"Retry {job.retry_count}/{max_retries}: {error_msg}"
        session.commit()
        _log(session, job.id, "warning", f"Retrying in {delay}s (attempt {job.retry_count})")
        r = redis.from_url(settings.REDIS_URL)
        q = Queue("default", connection=r)
        if delay > 0:
            q.enqueue_in(timedelta(seconds=delay), "worker.tasks.process_recording_job", str(job.id))
        else:
            q.enqueue("worker.tasks.process_recording_job", str(job.id))
    else:
        _set_status(session, job, "failed", error_msg)
        _log(session, job.id, "error", f"Permanently failed after {job.retry_count} attempts: {error_msg}")
        _alert_admin_failure(job, error_msg)


# ── Phase 1: Download + Submit to AssemblyAI ──────────────────────────────────

def process_recording_job(job_id: str):
    """Download audio from GCS and submit to AssemblyAI for transcription."""
    session = _get_session()
    temp_path = None

    try:
        job = session.get(RecordingJob, uuid.UUID(job_id))
        if not job:
            logger.error("Job not found: %s", job_id)
            return

        _set_status(session, job, "processing")
        _log(session, job.id, "info", "Worker picked up job")

        if job.file_extension and job.file_extension.lower() not in ("wav", "mp3"):
            _handle_failure(session, job, f"Unsupported file type: {job.file_extension}")
            return

        temp_path = os.path.join(settings.temp_dir, f"{job_id}.{job.file_extension or 'wav'}")
        try:
            file_size = download_recording(job.gcs_bucket, job.gcs_object_name, temp_path)
        except gcs_exceptions.NotFound as exc:
            # File was deleted from GCS — permanent, no point retrying
            msg = f"GCS object not found: {job.gcs_object_name}"
            _set_status(session, job, "failed", msg)
            _log(session, job.id, "error", msg)
            _alert_admin_failure(job, msg)
            return
        except gcs_exceptions.Forbidden as exc:
            # Permission denied — permanent until service account is fixed
            msg = f"GCS permission denied — check service account credentials: {exc}"
            _set_status(session, job, "failed", msg)
            _log(session, job.id, "error", msg)
            _alert_admin_failure(job, msg)
            return
        except Exception as exc:
            # Transient (network, auth token expiry, etc.) — allow retry
            _handle_failure(session, job, f"GCS download failed: {exc}")
            return

        if file_size == 0:
            _handle_failure(session, job, "Empty file (0 bytes)")
            if settings.DELETE_TEMP_FILES:
                delete_temp_file(temp_path)
            return

        _log(session, job.id, "info", f"Downloaded {file_size} bytes from GCS")
        _set_status(session, job, "transcribing")

        # ── Build word boost from the curated per-company glossary ─────────────
        # NOTE: the harvested speech-profile vocabulary is deliberately NOT used
        # here. It accumulated names/garbled tokens from PAST calls and leaked
        # them into new transcripts (speech-profile contamination incident).
        # The curated glossary holds only stable manufacturer/product terms, plus
        # the agent's OWN name/company — the only person tokens safe to boost.
        word_boost: list[str] = []
        language_code_hint: str | None = None
        _agent_name_for_prompt = ""
        _agent_company_for_prompt = ""

        if job.matched_user_id:
            agent = session.get(User, job.matched_user_id)
            if agent:
                _agent_name_for_prompt = agent.full_name or ""
                _agent_company_for_prompt = agent.company or ""
                glossary = get_company_glossary(session, agent.company)
                word_boost = build_boost_terms(
                    agent_full_name=agent.full_name or "",
                    agent_company=agent.company or "",
                    glossary=glossary,
                )

        # ── Language code: from speech profile typical_languages as primary hint ──
        if not language_code_hint and job.matched_user_id:
            _lang_profile = session.get(UserSpeechProfile, job.matched_user_id)
            if _lang_profile and _lang_profile.typical_languages:
                _profile_langs = _lang_profile.typical_languages
                if len(_profile_langs) == 1:
                    language_code_hint = _profile_langs[0]
                    logger.info("Language from speech profile: %s for ext=%s", language_code_hint, job.folder_extension)

        # ── Language code: lock if last 3 completed jobs for this extension
        #    all used the same language ────────────────────────────────────────
        # Normalise xx_YY → xx for comparison only (e.g. en_us/en_gb → en).
        # The original code is sent to AssemblyAI so it retains regional specificity.
        def _normalise_lang(code: str) -> str:
            return code.split("_")[0].split("-")[0].lower() if code else code

        if job.folder_extension:
            from sqlalchemy import select as sa_select
            recent = session.execute(
                sa_select(RecordingJob.language_code)
                .where(
                    RecordingJob.folder_extension == job.folder_extension,
                    RecordingJob.status == "completed",
                    RecordingJob.language_code.isnot(None),
                    RecordingJob.id != job.id,
                )
                .order_by(RecordingJob.created_at.desc())
                .limit(3)
            ).scalars().all()
            if len(recent) == 3 and len({_normalise_lang(c) for c in recent}) == 1:
                # Send the most recent original code (e.g. "en_us") for regional accuracy
                language_code_hint = recent[0]
                logger.info(
                    "Language locked to %s (normalised: %s) for extension %s",
                    language_code_hint, _normalise_lang(language_code_hint), job.folder_extension,
                )

        try:
            audio_url = upload_audio(temp_path)
            transcript_id = submit_transcription(
                audio_url, job_id,
                word_boost=word_boost or None,
                language_code=language_code_hint,
                agent_name=_agent_name_for_prompt,
                agent_company=_agent_company_for_prompt,
            )
        except httpx.HTTPStatusError as exc:
            status_code = exc.response.status_code
            if status_code in (401, 403):
                # Bad API key — permanent until config is fixed
                msg = f"AssemblyAI auth failed (HTTP {status_code}) — check ASSEMBLYAI_API_KEY"
                _set_status(session, job, "failed", msg)
                _log(session, job.id, "error", msg)
                _alert_admin_failure(job, msg)
            elif status_code == 429:
                # Rate limited — retry with longer backoff
                _handle_failure(session, job, f"AssemblyAI rate limited (429): {exc}")
            else:
                _handle_failure(session, job, f"AssemblyAI submission failed (HTTP {status_code}): {exc}")
            if settings.DELETE_TEMP_FILES:
                delete_temp_file(temp_path)
            return
        except Exception as exc:
            _handle_failure(session, job, f"AssemblyAI submission failed: {exc}")
            if settings.DELETE_TEMP_FILES:
                delete_temp_file(temp_path)
            return

        job.assemblyai_transcript_id = transcript_id
        session.commit()
        _log(session, job.id, "info", f"Submitted to AssemblyAI: transcript_id={transcript_id}")

        if settings.DELETE_TEMP_FILES:
            delete_temp_file(temp_path)

    except Exception as exc:
        logger.exception("Unexpected error in process_recording_job(%s): %s", job_id, exc)
        try:
            job = session.get(RecordingJob, uuid.UUID(job_id))
            if job:
                _handle_failure(session, job, f"Unexpected error: {exc}")
        except Exception:
            pass
        if temp_path and settings.DELETE_TEMP_FILES:
            delete_temp_file(temp_path)
    finally:
        session.close()


# ── Phase 2: 10-step pipeline after AssemblyAI callback ───────────────────────

def _transcribe_with_openai_audio(job: RecordingJob, session: Session) -> list | None:
    """Fallback transcription via OpenAI gpt-4o-audio-preview.

    Downloads the audio from GCS, submits to OpenAI Audio API, and returns a
    list of utterance dicts compatible with the AssemblyAI format, or None on
    failure. Caller is responsible for logging and status updates.
    """
    import tempfile
    import base64

    audio_model = (settings.OPENAI_AUDIO_MODEL or "").strip()
    if not audio_model:
        return None

    temp_path = tempfile.mktemp(suffix=f".{job.file_extension or 'wav'}")
    try:
        download_recording(job.gcs_bucket, job.gcs_object_name, temp_path)
        with open(temp_path, "rb") as f:
            audio_bytes = f.read()
    except Exception as exc:
        logger.error("GPT-4o audio fallback: GCS download failed for job %s: %s", job.id, exc)
        return None
    finally:
        try:
            import os as _os
            _os.unlink(temp_path)
        except OSError:
            pass

    try:
        from api.services.openai_summary import _get_client
        client = _get_client()

        ext = (job.file_extension or "wav").lower()
        mime = "audio/mpeg" if ext == "mp3" else "audio/wav"
        audio_b64 = base64.b64encode(audio_bytes).decode("utf-8")

        response = client.chat.completions.create(
            model=audio_model,
            messages=[
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "input_audio",
                            "input_audio": {"data": audio_b64, "format": ext if ext in ("wav", "mp3") else "wav"},
                        },
                        {
                            "type": "text",
                            "text": (
                                "Transcribe this audio call recording verbatim. "
                                "Format: output each speaker turn on a new line as "
                                "'SPEAKER_A: <text>' or 'SPEAKER_B: <text>'. "
                                "If the audio is silent or contains no speech, reply with exactly: NO_SPEECH"
                            ),
                        },
                    ],
                }
            ],
            max_tokens=4096,
        )

        raw = response.choices[0].message.content or ""
        if not raw.strip() or raw.strip() == "NO_SPEECH":
            return []

        # Parse speaker turns into utterance dicts
        utterances = []
        for line in raw.strip().splitlines():
            line = line.strip()
            if not line:
                continue
            if ":" in line:
                speaker_part, _, text_part = line.partition(":")
                speaker_key = "A" if "A" in speaker_part.upper() else "B"
                utterances.append({"speaker": speaker_key, "text": text_part.strip()})
            else:
                # No speaker label — treat as continuation of last speaker or A
                spk = utterances[-1]["speaker"] if utterances else "A"
                utterances.append({"speaker": spk, "text": line})

        return utterances

    except Exception as exc:
        logger.error("GPT-4o audio fallback failed for job %s: %s", job.id, exc)
        return None


def continue_after_transcription(job_id: str, transcript_id: str):
    """
    10-step pipeline triggered by AssemblyAI webhook callback:

    1.  Fetch full transcript from AssemblyAI
    2.  Run speaker re-classification (LLM)
    3.  Apply confidence threshold → resolve final speaker labels
    4.  Log confidence_score and reason on job record
    5.  Generate subject line (gpt-4o-mini)
    6.  Generate HTML summary (configurable model)
    7.  Handle "0" (too short) or failure
    8.  Generate conversation HTML (gpt-4o-mini)
    9.  Send Email 1: summary
    10. Send Email 2: transcript
    """
    session = _get_session()

    try:
        job = session.get(RecordingJob, uuid.UUID(job_id))
        if not job:
            logger.error("Job not found for continuation: %s", job_id)
            return

        # ── Guard: verify matched user is still active ────────────────────────
        if job.matched_user_id:
            user = session.get(User, job.matched_user_id)
            if not user or not user.active:
                msg = "User deactivated before processing completed — no email sent"
                _set_status(session, job, "unmatched", msg)
                _log(session, job.id, "warning", msg)
                _alert_admin_failure(job, msg)
                return

        # ── Step 1: Fetch transcript ──────────────────────────────────────────
        _log(session, job.id, "info", f"Fetching transcript: {transcript_id}")
        try:
            transcript_data = fetch_transcript(transcript_id)
        except Exception as exc:
            _handle_failure(session, job, f"Failed to fetch transcript: {exc}")
            return

        if transcript_data.get("status") != "completed":
            _handle_failure(session, job, f"Transcript not completed: status={transcript_data.get('status')}")
            return

        utterances = transcript_data.get("utterances") or []
        full_text = transcript_data.get("text", "") or ""

        if not utterances and not full_text.strip():
            duration_ms = transcript_data.get("audio_duration")
            duration_str = f"{duration_ms / 1000:.1f}s" if duration_ms else "unknown"
            _log(
                session, job.id, "warning",
                f"AssemblyAI returned empty transcript — "
                f"file_size={job.file_size or 0}B duration={duration_str}",
            )

            # First empty result → retry AssemblyAI once (transient glitch).
            # Second empty result → attempt GPT-4o audio fallback.
            if (job.retry_count or 0) < 1:
                _handle_failure(session, job, "AssemblyAI returned empty transcript")
                return

            # Second attempt: try GPT-4o audio fallback
            audio_model = (settings.OPENAI_AUDIO_MODEL or "").strip()
            if not audio_model:
                diagnosis = (
                    f"Empty transcript after AssemblyAI retry — "
                    f"file_size={job.file_size or 0}B duration={duration_str} — "
                    f"OPENAI_AUDIO_MODEL not configured, cannot attempt fallback"
                )
                _log(session, job.id, "error", diagnosis)
                job.retry_count = (job.retry_count or 0) + 1
                _set_status(session, job, "failed", diagnosis)
                _alert_admin_failure(job, diagnosis)
                return

            _log(session, job.id, "info", f"Attempting GPT-4o audio fallback (model={audio_model})")
            _set_status(session, job, "transcription_fallback")

            fallback_utterances = _transcribe_with_openai_audio(job, session)

            if fallback_utterances is None or len(fallback_utterances) == 0:
                diagnosis = (
                    f"Empty transcript after AssemblyAI + GPT-4o audio fallback — "
                    f"file_size={job.file_size or 0}B duration={duration_str} — "
                    f"likely silent or sub-second call"
                )
                _log(session, job.id, "error", diagnosis)
                job.retry_count = (job.retry_count or 0) + 1
                _set_status(session, job, "failed", diagnosis)
                _alert_admin_failure(job, diagnosis)
                return

            _log(
                session, job.id, "info",
                f"GPT-4o audio fallback succeeded: {len(fallback_utterances)} utterances",
            )
            # Replace utterances and full_text with fallback results and continue pipeline
            utterances = fallback_utterances
            full_text = " ".join(u.get("text", "") for u in utterances)

        # Store language_code returned by AssemblyAI for future language-locking
        raw_lang_code = transcript_data.get("language_code")
        if raw_lang_code:
            job.language_code = raw_lang_code

        speech_model_used = transcript_data.get("speech_model_used")
        if speech_model_used:
            logger.info("AssemblyAI model used: %s for job_id=%s", speech_model_used, job_id)
            session.commit()

        word_count = len(full_text.split()) if full_text else 0
        _log(
            session, job.id, "info",
            f"Transcript fetched: {len(utterances)} utterances, ~{word_count} words, "
            f"lang={raw_lang_code or 'unknown'}, model={speech_model_used or 'unknown'}",
        )

        # ── Diarization failure detection ─────────────────────────────────────
        # AssemblyAI occasionally returns status=completed but collapses the
        # entire conversation into 1 utterance (silent diarization failure).
        # Heuristic: 1 utterance + > 50 words is almost certainly a 2-party call
        # that failed diarization, not a legitimate monologue or voicemail.
        # We re-submit once. If the retry also returns 1 utterance, we attempt
        # the GPT-4o audio fallback before continuing best-effort.
        _DIARIZATION_WORD_THRESHOLD = 50
        _already_retried = (job.error_message or "").startswith("diarization_retry:")

        if len(utterances) == 1 and word_count > _DIARIZATION_WORD_THRESHOLD and not _already_retried:
            _log(
                session, job.id, "warning",
                f"Diarization failure: 1 utterance for {word_count} words — re-submitting to AssemblyAI",
            )
            _alert_admin_failure(job, f"Diarization failure detected: 1 utterance for {word_count} words — re-submitting")
            # Re-download audio (Phase 1 signed URL has expired) and re-submit
            temp_path_diag = os.path.join(settings.temp_dir, f"{job_id}_diag.{job.file_extension or 'wav'}")
            try:
                download_recording(job.gcs_bucket, job.gcs_object_name, temp_path_diag)
                audio_url = upload_audio(temp_path_diag)
                new_transcript_id = submit_transcription(audio_url, job_id)
                job.assemblyai_transcript_id = new_transcript_id
                job.error_message = f"diarization_retry: re-submitted as {new_transcript_id}"
                session.commit()
                _log(session, job.id, "info", f"Diarization re-submission: new transcript_id={new_transcript_id}")
            except Exception as exc:
                _log(session, job.id, "error", f"Diarization re-submission failed: {exc} — continuing with original 1-utterance result")
            finally:
                if settings.DELETE_TEMP_FILES:
                    delete_temp_file(temp_path_diag)
            # Return and wait for the new AssemblyAI webhook callback
            if not (job.error_message or "").startswith("diarization_retry: re-submitted"):
                pass  # re-submission failed — fall through and process original
            else:
                return

        elif len(utterances) == 1 and word_count > _DIARIZATION_WORD_THRESHOLD and _already_retried:
            # Second diarization failure — attempt GPT-4o audio fallback
            _log(
                session, job.id, "warning",
                f"Diarization failure on retry ({word_count} words) — attempting GPT-4o audio fallback",
            )
            audio_model = (settings.OPENAI_AUDIO_MODEL or "").strip()
            if audio_model:
                fallback_utterances = _transcribe_with_openai_audio(job, session)
                if fallback_utterances:
                    _log(
                        session, job.id, "info",
                        f"GPT-4o audio fallback succeeded: {len(fallback_utterances)} utterances — replacing diarization result",
                    )
                    utterances = fallback_utterances
                    full_text = " ".join(u.get("text", "") for u in utterances)
                else:
                    _log(session, job.id, "warning", "GPT-4o audio fallback returned no utterances — continuing best-effort with 1-utterance result")
            else:
                _log(session, job.id, "warning", "OPENAI_AUDIO_MODEL not configured — continuing best-effort with 1-utterance result")

        # ── Step 2: Speaker re-classification ─────────────────────────────────
        _set_status(session, job, "classifying_speakers")
        parsed = parse_recording_path(job.gcs_object_name)

        # Load agent profile for richer classification context
        agent_company = ""
        agent_phrases: list = []
        agent_vocabulary: list = []
        agent_style = ""
        if job.matched_user_id:
            agent = session.get(User, job.matched_user_id)
            if agent:
                agent_company = agent.company or ""
            profile = session.get(UserSpeechProfile, job.matched_user_id)
            if profile:
                agent_phrases = list(profile.common_phrases or [])          # all 30
                agent_style = profile.speaking_style or ""
            # Use the curated company glossary (NOT harvested vocabulary) so the
            # speaker classifier is never primed with names from past calls.
            agent_vocabulary = get_company_glossary(session, agent_company)

        metadata = {
            "extracted_user_name": job.extracted_name or "",
            "extension": job.folder_extension or "",
            "phone_number": job.phone_number or "",
            "call_timestamp": job.call_timestamp or "",
            "matched_user_full_name": job.extracted_name or (agent.full_name if agent else ""),
            # Enriched fields for improved speaker identification
            "agent_name": job.extracted_name or (agent.full_name if agent else ""),
            "agent_company": agent_company,
            "agent_phrases": agent_phrases,
            "agent_vocabulary": agent_vocabulary,
            "agent_style": agent_style,
            # Use AssemblyAI's language code (set in Step 1) — job.detected_language
            # is set later in Step 5 and is empty at this point.
            "detected_language": job.language_code or job.detected_language or "",
        }

        # ── Pre-pass: extract customer name for richer classification ─────
        # A quick cheap-model pass to identify the customer's name BEFORE
        # speaker classification, so the classifier has BOTH names.
        _pre_customer_name = None
        _pre_customer_company = None
        try:
            # Use a simple heuristic first pass — check all non-agent utterances
            # for name introductions. We don't know who the agent is yet, so we
            # check ALL speakers' utterances for customer-style introductions.
            _all_texts = [u.get("text", "").strip() for u in utterances if u.get("text")]
            if _all_texts:
                from api.services.openai_summary import extract_customer_identity as _eci
                # Pass empty agent key so ALL utterances are checked
                _pre_id = _eci(utterances, {}, "")
                if _pre_id and _pre_id.get("confidence", 0) >= 0.7:
                    _pre_customer_name = _pre_id.get("name")
                    _pre_customer_company = _pre_id.get("company")
                    if _pre_customer_name or _pre_customer_company:
                        metadata["customer_name_hint"] = _pre_customer_name or ""
                        metadata["customer_company_hint"] = _pre_customer_company or ""
                        _log(session, job.id, "info",
                             f"Pre-pass customer identity: name={_pre_customer_name}, "
                             f"company={_pre_customer_company}")
        except Exception as pre_exc:
            logger.warning("Customer pre-pass failed (non-fatal): %s", pre_exc)

        classification = classify_speakers(utterances, metadata)

        # ── Steps 3 & 4: Apply threshold + log ───────────────────────────────
        applied_labels = classification["applied_labels"]
        confidence = classification["confidence_score"]
        reason = classification["reason"]

        job.speaker_confidence_score = confidence
        job.speaker_classification_reason = reason
        session.commit()

        label_decision = "agent/customer labels" if confidence >= settings.SPEAKER_CONFIDENCE_THRESHOLD else "neutral labels"
        _log(
            session, job.id, "info",
            f"Speaker classification: confidence={confidence:.2f} → {label_decision} — {reason}",
            {"mapping": classification["speaker_mapping"], "applied": applied_labels},
        )

        # Build flat transcript text for subject line (uses applied labels)
        if utterances:
            flat_lines = [
                f"{applied_labels.get(u.get('speaker', '?'), 'Speaker ?')}: {u.get('text', '').strip()}"
                for u in utterances
            ]
            flat_transcript = "\n".join(flat_lines)
        else:
            flat_transcript = full_text

        # ── Step 5: Generate subject line ─────────────────────────────────────
        _set_status(session, job, "generating_subject")
        subject, detected_language = generate_subject_line(flat_transcript)

        job.detected_language = detected_language
        session.commit()
        _log(session, job.id, "info", f"Subject: {subject!r}  language: {detected_language!r}")

        # ── Step 6: Generate HTML summary ─────────────────────────────────────
        _set_status(session, job, "summarising")

        # Use the actual call timestamp parsed from the filename (YYYYMMDDHHMMSS).
        # Fall back to current time only if the field is missing.
        call_time = datetime.utcnow().strftime("%-d %B %Y %H:%M")
        if job.call_timestamp and len(job.call_timestamp) >= 12:
            try:
                ts = datetime.strptime(job.call_timestamp[:14], "%Y%m%d%H%M%S")
                call_time = ts.strftime("%-d %B %Y %H:%M")
            except ValueError:
                pass  # malformed timestamp — keep utcnow fallback

        summary_html = generate_html_summary(
            utterances=utterances,
            applied_labels=applied_labels,
            call_time=call_time,
            detected_language=detected_language,
            metadata=metadata,
        )

        # ── Step 7: Handle "0" or failure ─────────────────────────────────────
        input_chars = sum(len(u.get("text", "")) for u in utterances)
        if summary_html is None:
            job.summary_status = "failed"
            session.commit()
            _log(session, job.id, "warning", f"HTML summary failed (input={input_chars} chars) — using fallback")
            summary_html = _fallback_summary_html(call_time, detected_language, metadata)
        elif summary_html == "0":
            job.summary_status = "too_short"
            session.commit()
            _log(session, job.id, "info", f"Transcript too short to summarise (input={input_chars} chars) — using too_short template")
            summary_html = _too_short_html(call_time, detected_language)
        else:
            job.summary_status = "completed"
            session.commit()
            _log(session, job.id, "info", f"HTML summary generated (input={input_chars} chars)")

        # ── Step 8: Generate conversation HTML ────────────────────────────────
        _set_status(session, job, "generating_transcript_html")

        # Build display_labels for the transcript — uses real names where known.
        # applied_labels is kept unchanged for the summary email.
        display_labels = dict(applied_labels)

        # Agent: replace "Likely Agent" with the agent's real name
        agent_speaker_key = None
        for spk_key, label in applied_labels.items():
            if "agent" in label.lower() and job.extracted_name:
                display_labels[spk_key] = job.extracted_name
                agent_speaker_key = spk_key
                break

        # Customer: attempt to extract name/company from their utterances
        try:
            identity = extract_customer_identity(
                utterances,
                applied_labels,
                agent_speaker_key or "",
            )
            if identity["confidence"] >= _CUSTOMER_IDENTITY_CONFIDENCE_THRESHOLD:
                customer_label = _build_customer_label(identity["name"], identity["company"])
                if customer_label:
                    for spk_key, label in applied_labels.items():
                        if "customer" in label.lower():
                            display_labels[spk_key] = customer_label
                            break
                    _log(
                        session, job.id, "info",
                        f"Customer identified as '{customer_label}' "
                        f"(confidence={identity['confidence']:.2f})",
                    )
        except Exception as exc:
            logger.warning("Customer identity extraction error for job %s: %s", job.id, exc)

        transcript_html = generate_transcript_html(utterances, display_labels)
        if transcript_html is None:
            _log(session, job.id, "warning", "Transcript HTML generation failed — using plain fallback")
            transcript_html = _plain_transcript_html(utterances, display_labels, role_labels=applied_labels)

        _log(session, job.id, "info", "Conversation HTML generated")

        # ── Steps 9 & 10: Send both emails ────────────────────────────────────
        _set_status(session, job, "emailing")
        recipient = job.recipient_email
        if not recipient:
            _handle_failure(session, job, "No recipient email — user may have been deactivated")
            return

        # Store generated HTML so email_failed jobs can be retried without
        # re-running the pipeline.
        job.summary_html = summary_html
        job.transcript_html = transcript_html
        session.commit()

        # Email 1 — Summary
        # Transient failure here triggers a full retry (both emails re-sent from
        # stored HTML). Permanent failures (bad address, auth) park the job.
        try:
            msg_id = send_summary_email(recipient, subject, summary_html)
            job.email_message_id = msg_id
            job.emailed_at = datetime.utcnow()
            session.commit()
            _log(session, job.id, "info", f"Email 1 (summary) sent to {recipient} — MessageID={msg_id}")
        except _SendGridRecipientError:
            # Permanent bad address — park job, alert admin, do not attempt Email 2
            msg = f"Recipient email rejected by SendGrid: {recipient}"
            _set_status(session, job, "email_failed", msg)
            _log(session, job.id, "error", msg)
            send_admin_alert_bad_recipient(job, recipient)
            return
        except _SendGridAuthError as exc:
            # SendGrid API key broken — system-wide, do not attempt Email 2
            msg = f"SendGrid authentication failed — check SENDGRID_API_KEY: {exc}"
            _set_status(session, job, "failed", msg)
            _log(session, job.id, "error", msg)
            _alert_admin_failure(job, msg)
            return
        except Exception as exc:
            # Transient failure — do not attempt Email 2; trigger retry so both
            # emails are re-sent together from stored HTML on the next attempt.
            _handle_failure(session, job, f"Email 1 (summary) failed: {exc}")
            return

        # Email 2 — Transcript
        try:
            msg_id2 = send_transcript_email(recipient, subject, transcript_html)
            job.email_transcript_message_id = msg_id2
            session.commit()
            _log(session, job.id, "info", f"Email 2 (transcript) sent to {recipient} — MessageID={msg_id2}")
        except _SendGridRecipientError:
            # Permanent bad address discovered on Email 2 — Email 1 already sent,
            # park as email_failed so admin can fix the address and retry Email 2.
            msg = f"Recipient email rejected by SendGrid on Email 2: {recipient}"
            _set_status(session, job, "email_failed", msg)
            _log(session, job.id, "error", msg)
            send_admin_alert_bad_recipient(job, recipient)
            return
        except _SendGridAuthError as exc:
            msg = f"SendGrid authentication failed — check SENDGRID_API_KEY: {exc}"
            _set_status(session, job, "failed", msg)
            _log(session, job.id, "error", msg)
            _alert_admin_failure(job, msg)
            return
        except Exception as exc:
            # Transient failure on Email 2 — Email 1 succeeded; mark email_failed
            # so retry_email_only() re-sends Email 2 from stored HTML.
            msg = f"Email 2 (transcript) failed: {exc}"
            _set_status(session, job, "email_failed", msg)
            _log(session, job.id, "error", msg)
            return

        _set_status(session, job, "completed")
        _log(
            session, job.id, "info",
            f"Job completed — summary={job.email_message_id} transcript={job.email_transcript_message_id}",
        )

        # ── Post-completion: update agent speech profile ───────────────────────
        if job.matched_user_id and utterances:
            try:
                update_speech_profile(
                    user_id=job.matched_user_id,
                    utterances=utterances,
                    applied_labels=applied_labels,
                    language_code=job.language_code,
                    session=session,
                )
            except Exception as exc:
                # Profile update failure must never affect job status
                logger.error("Speech profile update failed for job %s: %s", job_id, exc)

    except Exception as exc:
        logger.exception("Unexpected error in continue_after_transcription(%s): %s", job_id, exc)
        try:
            job = session.get(RecordingJob, uuid.UUID(job_id))
            if job:
                _handle_failure(session, job, f"Unexpected error in continuation: {exc}")
        except Exception:
            pass
    finally:
        session.close()


# ── HTML fallback helpers ─────────────────────────────────────────────────────

def _fallback_summary_html(call_time: str, detected_language: str, metadata: dict) -> str:
    """Minimal HTML when summary generation fails."""
    return f"""<!DOCTYPE html>
<html>
<body style="background-color:#f0f4f8;margin:0;padding:0;">
  <div style="background-color:#ffffff;max-width:680px;margin:36px auto;border-radius:12px;
              padding:28px 20px;font-family:Arial,Helvetica,sans-serif;color:#1d1d1f;">
    <div style="color:#2698ff;font-weight:bold;font-size:16px;">Call Time: {call_time}</div>
    <div style="margin-top:6px;color:#555;">Detected Language: {detected_language}</div>
    <br>
    <div style="background:#fff3cd;border:1px solid #ffc107;border-radius:8px;padding:12px 16px;">
      <b>AI summary could not be generated for this call.</b><br>
      Please refer to the conversation transcript email for the full call content.
    </div>
  </div>
</body>
</html>"""


def _too_short_html(call_time: str, detected_language: str) -> str:
    """HTML notice when transcript is too short to summarise."""
    return f"""<!DOCTYPE html>
<html>
<body style="background-color:#f0f4f8;margin:0;padding:0;">
  <div style="background-color:#ffffff;max-width:680px;margin:36px auto;border-radius:12px;
              padding:28px 20px;font-family:Arial,Helvetica,sans-serif;color:#1d1d1f;">
    <div style="color:#2698ff;font-weight:bold;font-size:16px;">Call Time: {call_time}</div>
    <div style="margin-top:6px;color:#555;">Detected Language: {detected_language}</div>
    <br>
    <div style="background:#e8f4fd;border:1px solid #2698ff;border-radius:8px;padding:12px 16px;">
      <b>This call was too short to generate a summary.</b><br>
      Please refer to the conversation transcript email for the full call content.
    </div>
  </div>
</body>
</html>"""


def retry_email_only(job_id: str):
    """Re-send already-generated emails for a job parked as email_failed.

    Does not re-download from GCS or re-transcribe — uses stored HTML.
    """
    session = _get_session()
    try:
        job = session.get(RecordingJob, uuid.UUID(job_id))
        if not job:
            logger.error("retry_email_only: job not found: %s", job_id)
            return

        if not job.summary_html or not job.transcript_html:
            # HTML was not stored (old job) — fall back to full pipeline retry
            logger.warning("retry_email_only: no stored HTML for job %s — falling back to full retry", job_id)
            _handle_failure(session, job, "Email retry: no stored HTML, re-queuing full pipeline")
            return

        recipient = job.recipient_email
        if not recipient:
            _set_status(session, job, "failed", "No recipient email on retry")
            _alert_admin_failure(job, "No recipient email on email retry")
            return

        _set_status(session, job, "emailing")
        subject = f"Voicemail — {job.phone_number or job.folder_extension or 'Unknown'}"

        try:
            msg_id = send_summary_email(recipient, job.detected_language or subject, job.summary_html)
            job.email_message_id = msg_id
            job.emailed_at = datetime.utcnow()
            session.commit()
            _log(session, job.id, "info", f"Email retry: summary sent to {recipient}")
        except _SendGridRecipientError:
            msg = f"Recipient still rejected on retry: {recipient}"
            _set_status(session, job, "email_failed", msg)
            _log(session, job.id, "error", msg)
            send_admin_alert_bad_recipient(job, recipient)
            return
        except Exception as exc:
            _handle_failure(session, job, f"Email retry failed: {exc}")
            return

        try:
            msg_id2 = send_transcript_email(recipient, job.detected_language or subject, job.transcript_html)
            job.email_transcript_message_id = msg_id2
            session.commit()
            _log(session, job.id, "info", f"Email retry: transcript sent to {recipient}")
        except Exception as exc:
            _log(session, job.id, "error", f"Email retry: transcript send failed: {exc}")

        _set_status(session, job, "completed")
        _log(session, job.id, "info", "Job completed via email retry")

    except Exception as exc:
        logger.exception("Unexpected error in retry_email_only(%s): %s", job_id, exc)
        try:
            job = session.get(RecordingJob, uuid.UUID(job_id))
            if job:
                _handle_failure(session, job, f"Unexpected error in email retry: {exc}")
        except Exception:
            pass
    finally:
        session.close()


def _plain_transcript_html(utterances: list, applied_labels: dict, role_labels: dict | None = None) -> str:
    """Deterministic chat-bubble HTML for the transcript email.

    Agent utterances appear as left-aligned light bubbles.
    Customer utterances appear as right-aligned blue bubbles.
    Speaker name is shown only when the speaker changes.
    No LLM involved — purely deterministic.

    applied_labels: display names shown in the email (may be real names like "Simon from Bridge Electrical")
    role_labels:    original classification labels ("Likely Agent" / "Likely Customer" / "Unknown")
                    used for side/colour detection. Falls back to applied_labels if not provided.
    """
    if not utterances:
        return """<!DOCTYPE html>
<html>
<body style="background-color:#f0f4f8;margin:0;padding:0;font-family:Arial,Helvetica,sans-serif;">
  <div style="background:#ffffff;max-width:680px;margin:36px auto;border-radius:12px;
              box-shadow:0 2px 12px rgba(0,0,0,0.08);padding:28px 20px;color:#1d1d1f;">
    <p style="color:#888;text-align:center;">No transcript available.</p>
  </div>
</body>
</html>"""

    # Determine unique speakers to decide bubble sides.
    # If only one speaker, all bubbles go left.
    unique_speakers = list(dict.fromkeys(
        u.get("speaker", "?") for u in utterances if u.get("speaker")
    ))
    single_speaker = len(unique_speakers) <= 1

    # Use role_labels for side detection so real display names (e.g. "Simon from Bridge
    # Electrical") don't break the "customer" keyword check.
    _roles = role_labels if role_labels is not None else applied_labels

    def _is_customer(raw_speaker: str) -> bool:
        role = _roles.get(raw_speaker, "")
        return "customer" in role.lower() and not single_speaker

    rows = ""
    prev_speaker = None

    for u in utterances:
        raw_speaker = u.get("speaker", "?")
        label = applied_labels.get(raw_speaker, f"Speaker {raw_speaker}")
        text = u.get("text", "").strip()
        if not text:
            continue

        customer = _is_customer(raw_speaker)

        # Bubble colours
        if customer:
            bubble_bg = "#2698ff"
            bubble_color = "#ffffff"
            align = "right"
            name_color = "#2698ff"
        else:
            bubble_bg = "#eef2f7"
            bubble_color = "#1d1d1f"
            align = "left"
            name_color = "#555555"

        # Show speaker name only on speaker change
        name_row = ""
        if raw_speaker != prev_speaker:
            name_align = "right" if customer else "left"
            name_row = (
                f'<tr><td style="padding:12px 4px 2px 4px;text-align:{name_align};">'
                f'<span style="font-size:11px;font-weight:bold;color:{name_color};">'
                f'{label}</span></td></tr>\n'
            )
        prev_speaker = raw_speaker

        rows += name_row
        rows += (
            f'<tr><td style="padding:2px 4px 2px 4px;text-align:{align};">'
            f'<span style="display:inline-block;background:{bubble_bg};color:{bubble_color};'
            f'border-radius:18px;padding:10px 14px;max-width:72%;'
            f'font-size:14px;line-height:1.45;word-wrap:break-word;">'
            f'{text}'
            f'</span></td></tr>\n'
        )

    return f"""<!DOCTYPE html>
<html>
<body style="background-color:#f0f4f8;margin:0;padding:0;font-family:Arial,Helvetica,sans-serif;">
  <div style="background:#ffffff;max-width:680px;margin:36px auto;border-radius:12px;
              box-shadow:0 2px 12px rgba(0,0,0,0.08);padding:28px 20px;">

    <!-- Header -->
    <div style="margin-bottom:20px;">
      <div style="font-size:18px;font-weight:bold;color:#2698ff;">Call Transcript</div>
      <div style="border-top:1px solid #e5e7eb;margin-top:10px;"></div>
    </div>

    <!-- Bubbles -->
    <table width="100%" cellpadding="0" cellspacing="0" border="0"
           style="border-collapse:collapse;">
      {rows}
    </table>

    <!-- Footer -->
    <div style="border-top:1px solid #e5e7eb;margin-top:24px;padding-top:12px;
                text-align:center;color:#aaaaaa;font-size:11px;">
      Generated by 3CX Transcription System
    </div>

  </div>
</body>
</html>"""


# ── GCS polling ───────────────────────────────────────────────────────────────

_POLL_SUPPORTED_EXTENSIONS = {"wav", "mp3"}
_POLL_LOOKBACK_SECONDS = 300  # 5-minute window; poll runs every 60s
_POLL_GENERATION_PREFIX = "poll-"  # synthetic generation tag for poll-created jobs
_SCAN_GENERATION_PREFIX = "scan-"  # synthetic generation tag for scan-created jobs


def _normalise_name(text: str) -> str:
    import unicodedata
    nfkd = unicodedata.normalize("NFKD", text)
    return nfkd.encode("ascii", "ignore").decode("ascii").lower().strip()


def _match_user_sync(session: Session, parsed) -> User | None:
    """Synchronous user matcher — extension first, then name with DB pre-filter."""
    # 1. Folder extension
    user = session.execute(
        select(User).where(User.extension == parsed.folder_extension, User.active == True)
    ).scalar_one_or_none()
    if user:
        return user

    # 2. Filename extension (may differ)
    if parsed.filename_extension and parsed.filename_extension != parsed.folder_extension:
        user = session.execute(
            select(User).where(User.extension == parsed.filename_extension, User.active == True)
        ).scalar_one_or_none()
        if user:
            return user

    # 3. Name match — DB pre-filter then Python accent-strip
    normalised = _normalise_name(parsed.user_name)
    users = session.execute(
        select(User).where(
            User.active == True,
            func.lower(User.full_name).like(f"%{parsed.user_name.lower()}%"),
        )
    ).scalars().all()
    for u in users:
        if _normalise_name(u.full_name) == normalised:
            return u

    return None


def _scan_and_enqueue(since: datetime, session: Session, dry_run: bool = False) -> dict:
    """Scan GCS for recordings uploaded since `since` and queue any not yet in the DB.

    Returns a summary dict: {checked, queued, skipped_dedup, skipped_unmatched,
    skipped_unparseable}.

    This is the single source of truth for GCS-scan dedup logic — used by both
    poll_new_recordings() and scripts/scan_and_reprocess.py.
    """
    import tempfile
    from google.cloud import storage as gcs_storage

    key_json = settings.GCP_SERVICE_ACCOUNT_JSON
    with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
        f.write(key_json)
        key_file = f.name

    try:
        import os as _os
        _os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = key_file
        client = gcs_storage.Client()
        bucket = client.bucket(settings.GCP_BUCKET_NAME)
        prefix = getattr(settings, "GCP_RECORDINGS_PREFIX", None) or "recordings/"

        since_utc = since.replace(tzinfo=__import__("datetime").timezone.utc) \
            if since.tzinfo is None else since

        blobs = [
            b for b in bucket.list_blobs(prefix=prefix)
            if b.time_created and b.time_created >= since_utc
        ]
    finally:
        import os as _os
        _os.unlink(key_file)

    checked = queued = skipped_dedup = skipped_unmatched = skipped_unparseable = 0

    for blob in blobs:
        name = blob.name
        ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
        if ext not in _POLL_SUPPORTED_EXTENSIONS:
            continue

        checked += 1

        # Dedup — any existing job for this object (any status, any generation).
        # Creating a row with status="queued" is the atomic "mark as seen".
        existing = session.execute(
            select(RecordingJob).where(RecordingJob.gcs_object_name == name)
        ).scalar_one_or_none()
        if existing:
            skipped_dedup += 1
            continue

        parsed = parse_recording_path(name)
        if not parsed:
            skipped_unparseable += 1
            logger.debug("Poll: unparseable filename skipped: %s", name)
            continue

        matched = _match_user_sync(session, parsed)
        if not matched:
            skipped_unmatched += 1
            logger.debug("Poll: unmatched extension=%s skipped: %s", parsed.folder_extension, name)
            continue

        if not dry_run:
            job = RecordingJob(
                gcs_bucket=settings.GCP_BUCKET_NAME,
                gcs_object_name=name,
                gcs_generation=f"{_POLL_GENERATION_PREFIX}{uuid.uuid4().hex[:8]}",
                file_size=int(blob.size) if blob.size else None,
                status="queued",
                created_at=datetime.utcnow(),
                extracted_name=parsed.user_name,
                folder_extension=parsed.folder_extension,
                filename_extension=parsed.filename_extension,
                phone_number=parsed.phone_number,
                call_timestamp=parsed.timestamp,
                call_id=parsed.call_id,
                file_extension=parsed.file_extension,
                matched_user_id=matched.id,
                recipient_email=matched.email,
            )
            session.add(job)
            session.commit()
            session.refresh(job)

            from api.rq_queue import enqueue_job
            enqueue_job(str(job.id))
            logger.info("Poll: queued new recording %s → %s", name, matched.email)

        queued += 1

    return {
        "checked": checked,
        "queued": queued,
        "skipped_dedup": skipped_dedup,
        "skipped_unmatched": skipped_unmatched,
        "skipped_unparseable": skipped_unparseable,
    }


def poll_new_recordings() -> None:
    """Periodic task: scan GCS for recordings uploaded in the last 5 minutes.

    Runs every 60 seconds (self-scheduling via RQ). Any file not yet in the DB
    that matches a registered user is queued immediately. Files already in the
    DB (regardless of status or generation) are skipped — no double processing.

    At the end of each run, schedules the next run in 60 seconds using the
    stable job ID so only one poll is ever pending at a time.
    """
    since = datetime.utcnow() - timedelta(seconds=_POLL_LOOKBACK_SECONDS)
    session = _get_session()
    try:
        result = _scan_and_enqueue(since=since, session=session)
        if result["queued"] > 0 or result["checked"] > 0:
            logger.info(
                "Poll complete — checked=%d queued=%d dedup=%d unmatched=%d unparseable=%d",
                result["checked"], result["queued"], result["skipped_dedup"],
                result["skipped_unmatched"], result["skipped_unparseable"],
            )
    except Exception as exc:
        logger.error("Poll failed: %s", exc, exc_info=True)
    finally:
        session.close()

    # Always reschedule the next run unconditionally. A unique job ID is used
    # each time to avoid Redis key collisions with the previous run's result.
    # (The sentinel key is only used at worker startup to prevent double-scheduling
    # on restart — it must not gate the reschedule here or the loop dies.)
    try:
        import redis as _redis
        from rq import Queue as _Queue
        from datetime import timezone as _tz

        _conn = _redis.from_url(settings.REDIS_URL)
        _interval = _POLL_LOOKBACK_SECONDS // 5  # 60 seconds
        _run_at = datetime.now(tz=_tz.utc) + timedelta(seconds=_interval)
        _next_job_id = f"gcs-poll-{uuid.uuid4().hex[:8]}"
        _Queue("default", connection=_conn).enqueue_at(
            _run_at,
            poll_new_recordings,
            job_id=_next_job_id,
            job_timeout=55,
            result_ttl=120,
        )
        logger.info("GCS poll rescheduled in %ds (job_id=%s)", _interval, _next_job_id)
    except Exception as exc:
        logger.error("Failed to reschedule poll: %s", exc, exc_info=True)
