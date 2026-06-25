"""AssemblyAI transcription service."""
import logging
from typing import Optional

import httpx

from api.config import settings

logger = logging.getLogger(__name__)

_BASE_URL = "https://api.assemblyai.com/v2"

GREETING_PHRASES = [
    "thanks for calling",
    "thank you for calling",
    "how can i help",
    "how may i help",
    "good morning",
    "good afternoon",
    "good evening",
    "welcome to",
    "you've reached",
    "you have reached",
    "this is",
    "speaking",
]


def _headers() -> dict:
    return {
        "authorization": settings.effective_assemblyai_key,
        "content-type": "application/json",
    }


def _word_boost_to_prompt(
    terms: list[str],
    agent_name: str = "",
    agent_company: str = "",
) -> str:
    """Convert a vocabulary list to a plain-text prompt for universal-3-pro.

    universal-3-pro does not support the word_boost field. Instead it accepts
    a free-text prompt that guides the model on domain vocabulary and names.
    Capped at 500 chars to stay within API limits.

    Uses a richer format when agent name/company are provided:
      "Agent: {name} ({company}). Domain terms: term1, term2, ..."
    Falls back to the generic format when not provided.
    """
    if agent_name:
        if agent_company:
            prefix = f"Agent: {agent_name} ({agent_company}). Domain terms: "
        else:
            prefix = f"Agent: {agent_name}. Domain terms: "
    else:
        prefix = "The following terms may appear in this call: "

    # Fit as many terms as possible within the 500-char budget
    budget = 500 - len(prefix)
    parts: list[str] = []
    used = 0
    for term in terms:
        chunk = (", " + term) if parts else term
        if used + len(chunk) > budget:
            break
        parts.append(term)
        used += len(chunk)

    return prefix + ", ".join(parts)


def submit_transcription(
    audio_url: str,
    job_id: str,
    word_boost: list[str] | None = None,
    language_code: str | None = None,
    agent_name: str = "",
    agent_company: str = "",
) -> str:
    """Submit audio to AssemblyAI. Returns transcript_id.

    Args:
        audio_url: GCS signed URL or AssemblyAI upload URL
        job_id: recording job UUID (for logging)
        word_boost: custom vocabulary terms — converted to a prompt for
            universal-3-pro, or sent as word_boost for legacy models.
        language_code: ISO language code (e.g. "en", "es") — when provided and
            consistent with the agent's recent call history, locks the acoustic
            model to that language for better accuracy. When None, AssemblyAI
            auto-detects the language.
        agent_name: agent's full name — used to build a richer vocabulary prompt.
        agent_company: agent's company name — used to build a richer vocabulary prompt.
    """
    webhook_url = f"{settings.APP_URL}/webhook/assemblyai"
    models = settings.assemblyai_models_list
    uses_u3_pro = any(m.startswith("universal-3") for m in models)

    payload: dict = {
        "audio_url": audio_url,
        # New API requires an array; first entry is primary, rest are fallbacks.
        "speech_models": models,
        "speaker_labels": settings.ASSEMBLYAI_SPEAKER_DIARIZATION,
        "punctuate": True,
        "format_text": True,
        "webhook_url": webhook_url,
        "webhook_auth_header_name": "X-AssemblyAI-Secret",
        "webhook_auth_header_value": settings.ASSEMBLYAI_WEBHOOK_SECRET,
    }

    # Speaker count — use speaker_options nested object (not top-level speakers_expected)
    if settings.ASSEMBLYAI_SPEAKERS_EXPECTED > 0:
        payload["speaker_options"] = {
            "min_speakers_expected": 2,
            "max_speakers_expected": settings.ASSEMBLYAI_SPEAKERS_EXPECTED,
        }
    # When ASSEMBLYAI_SPEAKERS_EXPECTED == 0, omit speaker_options entirely — API auto-detects

    # Speaker identification — help AAI label speakers when agent name is known
    if agent_name:
        try:
            payload["speech_understanding"] = {
                "request": {
                    "speaker_identification": {
                        "speaker_type": "role",
                        "known_values": ["Agent", "Customer"]
                    }
                }
            }
            logger.info("AAI speaker_identification enabled for job_id=%s", job_id)
        except Exception as sid_exc:
            logger.warning("speech_understanding setup failed (non-fatal): %s", sid_exc)

    if language_code:
        # Lock to known language — skips multilingual detection overhead
        payload["language_code"] = language_code
        logger.info("Submitting with locked language_code=%s for job_id=%s", language_code, job_id)
    else:
        payload["language_detection"] = True

    if word_boost:
        clean = list(dict.fromkeys(w.strip() for w in word_boost if w.strip()))[:100]
        if clean:
            if uses_u3_pro:
                # universal-3-pro does not support word_boost — use prompt instead
                payload["prompt"] = _word_boost_to_prompt(clean, agent_name=agent_name, agent_company=agent_company)
                logger.info("Vocabulary prompt: %d terms for job_id=%s", len(clean), job_id)
            else:
                # Legacy models (universal-2 only) support word_boost directly
                payload["word_boost"] = clean
                logger.info("Word boost: %d terms for job_id=%s", len(clean), job_id)

    with httpx.Client(timeout=30) as client:
        resp = client.post(f"{_BASE_URL}/transcript", headers=_headers(), json=payload)
        resp.raise_for_status()
        data = resp.json()

    transcript_id = data["id"]
    logger.info("Submitted to AssemblyAI: transcript_id=%s for job_id=%s", transcript_id, job_id)
    return transcript_id


def fetch_transcript(transcript_id: str) -> dict:
    """Fetch the completed transcript from AssemblyAI."""
    with httpx.Client(timeout=30) as client:
        resp = client.get(f"{_BASE_URL}/transcript/{transcript_id}", headers=_headers())
        resp.raise_for_status()
        return resp.json()


def upload_audio(file_path: str) -> str:
    """Upload a local audio file to AssemblyAI and return the upload URL."""
    with open(file_path, "rb") as f:
        with httpx.Client(timeout=120) as client:
            resp = client.post(
                f"{_BASE_URL}/upload",
                headers={
                    "authorization": settings.effective_assemblyai_key,
                    "content-type": "application/octet-stream",
                },
                content=f,  # stream from file handle, not f.read() into memory
            )
            resp.raise_for_status()
            return resp.json()["upload_url"]


def classify_speakers(utterances: list[dict]) -> dict[str, str]:
    """
    Heuristically classify speakers as 'Likely Agent' or 'Likely Customer'.
    Returns mapping: {"A": "Likely Agent", "B": "Likely Customer"} or similar.
    Falls back to "Speaker A" / "Speaker B" if no greeting detected.
    """
    if not utterances:
        return {}

    speakers = list({u.get("speaker") for u in utterances if u.get("speaker")})
    if len(speakers) < 2:
        return {s: f"Speaker {s}" for s in speakers}

    agent_speaker = None
    for utterance in utterances[:5]:  # check first 5 utterances
        text_lower = utterance.get("text", "").lower()
        speaker = utterance.get("speaker")
        if any(phrase in text_lower for phrase in GREETING_PHRASES):
            agent_speaker = speaker
            break

    if agent_speaker:
        mapping = {}
        for s in speakers:
            mapping[s] = "Likely Agent" if s == agent_speaker else "Likely Customer"
        return mapping

    # No greeting detected — use generic labels
    return {s: f"Speaker {s}" for s in sorted(speakers)}


def format_transcript(utterances: list[dict], speaker_map: dict[str, str]) -> str:
    """Format utterances into a readable transcript string."""
    if not utterances:
        return "No transcript available."

    lines = []
    for u in utterances:
        speaker = u.get("speaker", "?")
        label = speaker_map.get(speaker, f"Speaker {speaker}")
        text = u.get("text", "").strip()
        lines.append(f"{label}:\n{text}\n")

    return "\n".join(lines)
