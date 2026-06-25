"""OpenAI AI pipeline — five calls per recording.

Call 1: generate_subject_line()     — gpt-4o-mini, cheapest
Call 2: classify_speakers()         — configurable (OPENAI_SPEAKER_MODEL)
Call 3: generate_html_summary()     — configurable (OPENAI_SUMMARY_MODEL) with fallback chain
Call 4: generate_transcript_html()  — gpt-4o-mini, formatting only
Call 5: update_speech_profile()     — gpt-4o-mini, post-completion profile learning
"""
import html as _html_module
import json
import logging
import re
import uuid
from datetime import datetime
from typing import Optional, TYPE_CHECKING

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

from openai import OpenAI, APIError, AuthenticationError

# Anthropic (Claude) — fallback AI provider
try:
    import anthropic
    _ANTHROPIC_AVAILABLE = True
except ImportError:
    _ANTHROPIC_AVAILABLE = False


from api.config import settings

logger = logging.getLogger(__name__)

_PRIMARY = "#2698ff"
_PAGE_BG = "#f0f4f8"
_SECTION_BG = "#f7faff"
_CHEAP_MODEL = "gpt-5.4-mini"
_NON_RETRYABLE_ERRORS = (AuthenticationError,)

# Module-level singletons — avoids re-instantiating clients on every call
_client: OpenAI | None = None
_anthropic_client = None

# Rate-limited admin notification for AI provider failover
import time as _time
_last_ai_failover_alert = {}


def _openai_client() -> OpenAI:
    global _client
    if _client is None:
        _client = OpenAI(api_key=settings.OPENAI_API_KEY)
    return _client


def _anthropic_client_instance():
    global _anthropic_client
    if _anthropic_client is None:
        api_key = getattr(settings, 'ANTHROPIC_API_KEY', '') or ''
        if not api_key:
            return None
        _anthropic_client = anthropic.Anthropic(api_key=api_key)
    return _anthropic_client


def _notify_ai_failover(failed_provider: str, fallback_provider: str, error_details: str) -> None:
    """Send admin alert when AI provider fails over. Max 1 per hour."""
    key = f"{failed_provider}->{fallback_provider}"
    now = _time.time()
    last = _last_ai_failover_alert.get(key, 0)
    if now - last < 3600:
        return
    _last_ai_failover_alert[key] = now

    logger.warning("AI FAILOVER: %s -> %s (reason: %s)", failed_provider, fallback_provider, error_details)

    # Send admin email (best-effort, don't crash if email also fails)
    try:
        from api.services.email import _send_smtp_internal
        admin = getattr(settings, 'ADMIN_EMAIL', '')
        if admin:
            _send_smtp_internal(
                admin,
                f'[3CX Alert] AI failover: {failed_provider} -> {fallback_provider}',
                '',
                f'The primary AI provider ({failed_provider}) failed.\n'
                f'AI calls are now using {fallback_provider}.\n\n'
                f'Error: {error_details}\n\n'
                f'Action: Check {failed_provider} API key and service status.\n'
                f'The system continues to work - no transcriptions are lost.'
            )
    except Exception as exc:
        logger.error("Failed to send AI failover alert: %s", exc)


def _is_model_error(exc: APIError) -> bool:
    msg = str(exc).lower()
    code = getattr(exc, "code", "") or ""
    return any(p in msg for p in ["model_not_found", "does not exist", "invalid model", "permission"]) \
        or code in ("model_not_found", "invalid_request_error")




def _call_claude_fallback(messages: list, temperature: float = 0.2) -> str:
    """Call Claude as fallback when all OpenAI models fail.

    Converts OpenAI message format to Anthropic format:
    - system messages become the 'system' parameter
    - user/assistant messages stay in 'messages'
    """
    if not _ANTHROPIC_AVAILABLE:
        raise RuntimeError("anthropic package not installed")

    client = _anthropic_client_instance()
    if client is None:
        raise RuntimeError("ANTHROPIC_API_KEY not configured")

    # Convert OpenAI format -> Anthropic format
    system_parts = []
    claude_messages = []
    for msg in messages:
        role = msg.get("role", "")
        text = msg.get("content", "")
        if role == "system":
            system_parts.append(text)
        elif role in ("user", "assistant"):
            claude_messages.append({"role": role, "content": text})

    # Claude model mapping
    model = getattr(settings, 'ANTHROPIC_MODEL', '') or 'claude-sonnet-4-20250514'

    kwargs = {
        "model": model,
        "max_tokens": 4096,
        "messages": claude_messages,
        "temperature": temperature,
    }
    if system_parts:
        kwargs["system"] = "\n\n".join(system_parts)

    resp = client.messages.create(**kwargs)
    content = _strip_code_fences(resp.content[0].text if resp.content else '')
    logger.info("Claude call succeeded with model=%s", model)
    return content


def _strip_code_fences(text: str) -> str:
    """Strip markdown code fences from AI responses."""
    if not text:
        return text
    t = text.strip()
    if t.startswith("```"):
        idx = t.find(chr(10))
        if idx > 0:
            t = t[idx + 1:]
        else:
            t = t[3:]
    if t.rstrip().endswith("```"):
        t = t.rstrip()[:-3].rstrip()
    return t


def _call_with_fallback(
    client: OpenAI,
    models: list,
    messages: list,
    response_format: dict = None,
    temperature: float = 0.2,
) -> str:
    """Try each model in order. Returns the raw content string."""
    for model in models:
        try:
            kwargs = dict(model=model, messages=messages)
            if not model.startswith('gpt-5'):
                kwargs['temperature'] = temperature
            if response_format:
                kwargs["response_format"] = response_format
            resp = client.chat.completions.create(**kwargs)
            content = resp.choices[0].message.content or ""
            content = _strip_code_fences(content)
            logger.info("OpenAI call succeeded with model=%s", model)
            return content
        except _NON_RETRYABLE_ERRORS as exc:
            logger.error("Non-retryable OpenAI error model=%s: %s", model, exc)
            # Don't raise immediately - try Claude if available
            if _ANTHROPIC_AVAILABLE and (getattr(settings, 'ANTHROPIC_API_KEY', '') or ''):
                try:
                    logger.warning("OpenAI auth failed, trying Claude fallback")
                    result = _call_claude_fallback(messages, temperature)
                    _notify_ai_failover("OpenAI", "Claude", str(exc))
                    return result
                except Exception as claude_exc:
                    logger.error("Claude fallback also failed: %s", claude_exc)
            raise
        except APIError as exc:
            if _is_model_error(exc):
                logger.warning("Model %s unavailable, trying next: %s", model, exc)
                continue
            logger.warning("Transient OpenAI error model=%s, retrying once: %s", model, exc)
            try:
                kwargs2 = dict(model=model, messages=messages)
                if not model.startswith('gpt-5'):
                    kwargs2['temperature'] = temperature
                if response_format:
                    kwargs2["response_format"] = response_format
                resp = client.chat.completions.create(**kwargs2)
                return _strip_code_fences(resp.choices[0].message.content or "")
            except Exception:
                continue
        except Exception as exc:
            logger.error("Unexpected error model=%s: %s", model, exc)
            continue
    # ── All OpenAI models exhausted, try Claude fallback ──────────
    if _ANTHROPIC_AVAILABLE and (getattr(settings, 'ANTHROPIC_API_KEY', '') or ''):
        try:
            logger.warning("All OpenAI models exhausted, trying Claude fallback")
            result = _call_claude_fallback(messages, temperature)
            _notify_ai_failover("OpenAI", "Claude", f"All models failed: {models}")
            return result
        except Exception as claude_exc:
            logger.error("Claude fallback also failed: %s", claude_exc)
            raise RuntimeError(f"All AI providers failed - OpenAI models: {models}, Claude: {claude_exc}")
    else:
        raise RuntimeError(f"All models exhausted: {models}")


# ── Call 1: Subject Line ──────────────────────────────────────────────────────

_SUBJECT_SYSTEM = """You are an assistant that reads a conversation transcript and generates a short, relevant subject line.

The subject line must:
\u2022 Be no more than 5 words
\u2022 Include the people in the conversation if known; if not, say "Call Summary"
\u2022 Clearly relate to the conversation's key topic
\u2022 Remain in English
\u2022 At the end of the subject line, add the detected language of the transcript in parentheses. Example: (Spanish)

Identify the language of the transcript automatically.

Output only the final subject line. No explanations."""


def generate_subject_line(transcript_text: str) -> tuple:
    """
    Generate a short email subject line using gpt-4o-mini.
    Returns: (subject_line: str, detected_language: str)
    """
    client = _openai_client()
    try:
        subject = _call_with_fallback(
            client,
            [_CHEAP_MODEL],
            [
                {"role": "system", "content": _SUBJECT_SYSTEM},
                {"role": "user", "content": f"Transcript:\n\n{transcript_text}"},
            ],
            temperature=0.1,
        ).strip()
    except Exception as exc:
        logger.error("Subject line generation failed: %s", exc)
        return "Call Summary", "Unknown"

    detected_language = "Unknown"
    match = re.search(r"\(([^)]+)\)\s*$", subject)
    if match:
        detected_language = match.group(1).strip()

    logger.info("Subject: %r  language: %r", subject, detected_language)
    return subject, detected_language


# ── Call 2: Speaker Re-Classification ─────────────────────────────────────────

_SPEAKER_SYSTEM = """You are a speaker classification assistant for phone call transcripts.

You will receive:
1. A list of utterances with speaker labels (Speaker A, Speaker B, etc.)
2. Recording metadata including the internal agent's name, company, extension, phone number,
   detected language, and optionally a learned speech profile for the agent.

Your task is to classify each speaker as one of:
- "Likely Agent" — the internal employee who answered or made the call
- "Likely Customer" — the external caller
- "Unknown" — cannot be determined

Use ALL of these signals to classify (in order of reliability):
1. AGENT IDENTITY — The agent's full name is provided in metadata as "agent_name" and their
   company as "agent_company". If ANY speaker is addressed by this name, introduces themselves
   with this name, or mentions this company, they are almost certainly the agent.
   IMPORTANT: Even if both speakers share the same first name, use the full name + company
   to distinguish them.
2. LEARNED PHRASES — If "agent_phrases" is provided, these are phrases the agent is known to
   use. If a speaker uses several of these phrases, they are likely the agent. Phrases are in
   the agent's language — match them accordingly.
3. SPEAKING STYLE — If "agent_style" is provided, it describes the agent's characteristic
   tone and patterns. Use it to identify which speaker matches that style.
4. DOMAIN VOCABULARY — If "agent_vocabulary" is provided, these are domain terms the agent
   uses regularly. A speaker using several of these terms is likely the agent.
5. LANGUAGE CONTEXT — The call language is provided as "detected_language". Do NOT expect
   English greeting phrases on non-English calls. Adapt your analysis to the call language.
6. CONVERSATION STRUCTURE — Who is asking questions vs answering, who sounds professional,
   who is seeking help vs providing it.
7. OPENING UTTERANCES — Who speaks first and how they open the call.
8. NAME MENTIONS ANYWHERE — Scan the ENTIRE conversation for name mentions, not just the
   opening. Customers often state their name mid-call when asked "who am I speaking to?"
9. CLOSING — Pay attention to how each speaker closes. Agents typically say "thank you for
   calling [company]" or use professional sign-offs.

10. CUSTOMER HINTS — If "customer_name_hint" or "customer_company_hint" are provided in
    metadata, one of the speakers likely has this name/company. The speaker with this name
    is the CUSTOMER, not the agent.

CRITICAL RULES:
- If a speaker says "Hi, this is [name] from [company]" and the name matches agent_name,
  that speaker is DEFINITELY the agent, regardless of other signals.
- If BOTH speakers seem to be the agent (e.g., internal transfer), mark confidence below 0.5.
- When unsure, prefer LOWER confidence over guessing wrong. A wrong classification is worse
  than an uncertain one.
- Do NOT assume Speaker A is always the agent. Either speaker could be the agent.

Return ONLY valid JSON in this exact format:
{
  "speaker_mapping": {
    "A": "Likely Agent",
    "B": "Likely Customer"
  },
  "confidence_score": 0.92,
  "reason": "Speaker A used the agent's known name and company. Speaker B asked about a service issue."
}

Rules:
- confidence_score must be a float between 0.0 and 1.0
- Never assert certainty — always use "Likely Agent" / "Likely Customer", never "Agent" / "Customer"
- If only one speaker is detected, return that speaker as "Unknown"
- If you genuinely cannot determine roles, use low confidence (< 0.55) and neutral labels
"""



def _cross_verify_speakers(utterances, metadata, openai_mapping):
    """Use Claude to independently verify OpenAI's speaker classification.
    
    Returns dict with: agrees (bool), claude_mapping (dict), reason (str)
    Returns None if verification cannot be performed.
    """
    if not _ANTHROPIC_AVAILABLE:
        return None
    
    aclient = _anthropic_client_instance()
    if aclient is None:
        return None
    
    # Build transcript for Claude — ALL utterances for accurate cross-check
    lines = []
    for u in utterances:
        speaker = u.get("speaker", "?")
        text = u.get("text", "").strip()
        if text:
            lines.append("Speaker " + str(speaker) + ": " + text)
    transcript = chr(10).join(lines)
    
    agent_name = metadata.get("agent_name", "Unknown")
    agent_company = metadata.get("agent_company", "Unknown")
    
    # Enrich with speech profile for better verification
    _xv_phrases = metadata.get("agent_phrases", []) or []
    _xv_style = metadata.get("agent_style", "") or ""
    _profile_lines = ""
    if _xv_phrases:
        _profile_lines += "- Agent known phrases: " + ", ".join(_xv_phrases[:8]) + "\n"
    if _xv_style:
        _profile_lines += "- Agent speaking style: " + _xv_style[:150] + "\n"
    
    prompt = (
        "You are verifying speaker classification for a phone call.\n\n"
        "METADATA:\n"
        "- Agent name: " + str(agent_name) + "\n"
        "- Agent company: " + str(agent_company) + "\n"
        + _profile_lines +
        "\nTRANSCRIPT:\n" + transcript + "\n\n"
        "PROPOSED CLASSIFICATION:\n" + json.dumps(openai_mapping, ensure_ascii=False) + "\n\n"
        "Independently determine which speaker is the agent and which is the customer.\n"
        "Does the proposed classification look correct?\n\n"
        "Return ONLY valid JSON:\n"
        '{"agrees": true, "your_mapping": {"A": "Likely Agent", "B": "Likely Customer"}, "reason": "brief explanation"}'
    )
    
    try:
        model = getattr(settings, "ANTHROPIC_MODEL", "") or "claude-sonnet-4-6"
        resp = aclient.messages.create(
            model=model,
            max_tokens=300,
            temperature=0.0,
            messages=[{"role": "user", "content": prompt}]
        )
        raw = resp.content[0].text if resp.content else ""
        raw = _strip_code_fences(raw)
        result = json.loads(raw)
        return {
            "agrees": result.get("agrees", True),
            "claude_mapping": result.get("your_mapping", {}),
            "reason": result.get("reason", "")
        }
    except Exception as exc:
        logger.warning("Claude cross-verification error: %s", exc)
        return None




# -- IVR Detection --

_IVR_KEYWORDS = [
    "press 1", "press 2", "press 3", "press 4", "press 5",
    "following options", "call may be recorded", "call is recorded",
    "for training and monitoring", "to help us direct your call",
    "for sales,", "for support,", "for billing,",
    "please hold", "your call is important",
    "please choose from", "select from the following",
]


def _detect_ivr_utterances(utterances: list) -> list:
    """Flag IVR/automated menu utterances so classifier can ignore them."""
    flagged = []
    for u in utterances:
        text = (u.get("text", "") or "").lower()
        ivr_count = sum(1 for kw in _IVR_KEYWORDS if kw in text)
        is_ivr = ivr_count >= 2 and len(text) > 100
        entry = dict(u)
        if is_ivr:
            entry["is_ivr"] = True
        flagged.append(entry)
    return flagged

def classify_speakers(utterances: list, metadata: dict, confidence_threshold: float = None) -> dict:
    """
    Re-classify AssemblyAI speaker labels using LLM context.

    Returns dict with keys:
      speaker_mapping, confidence_score, reason, applied_labels
    applied_labels uses neutral "Speaker X" if confidence below threshold.
    """
    threshold = confidence_threshold if confidence_threshold is not None else settings.SPEAKER_CONFIDENCE_THRESHOLD
    client = _openai_client()
    model = settings.effective_speaker_model

    # Detect IVR utterances and flag them
    flagged_utterances = _detect_ivr_utterances(utterances)

    # Send ALL utterances for maximum context — names can be mentioned at any point.
    payload = {
        "utterances": [
            {"speaker": u.get("speaker"), "text": u.get("text", ""), "start": u.get("start"), "end": u.get("end"), **({"is_ivr": True} if u.get("is_ivr") else {})}
            for u in flagged_utterances
        ],
        "metadata": metadata,
    }

    models_chain = [model] + [m for m in settings.openai_fallback_list if m != model]
    messages = [
        {"role": "system", "content": _SPEAKER_SYSTEM},
        {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
    ]

    def _neutral_fallback(reason: str) -> dict:
        speakers = list({u.get("speaker") for u in utterances if u.get("speaker")})
        neutral = {s: f"Speaker {s}" for s in speakers}
        
        # Smart single-speaker: phone calls always have 2 people
        # If only 1 speaker detected, it's a diarization failure — use agent name
        if len(speakers) <= 1 and metadata:
            agent_name = metadata.get("agent_name", "") or ""
            if agent_name and len(agent_name) > 2:
                # Use agent name as label since we know who they are
                for s in speakers:
                    neutral[s] = agent_name
                logger.info(
                    "Single speaker diarization failure — labelling as agent: %s",
                    agent_name
                )
                return {
                    "speaker_mapping": neutral,
                    "confidence_score": 0.5,
                    "reason": "Single speaker detected (diarization failure) — labelled as known agent: " + agent_name,
                    "applied_labels": neutral,
                }
        
        return {"speaker_mapping": neutral, "confidence_score": 0.0, "reason": reason, "applied_labels": neutral}

    raw = None
    try:
        raw = _call_with_fallback(
            client, models_chain, messages,
            response_format={"type": "json_object"},
        )
        result = json.loads(raw)
    except json.JSONDecodeError as exc:
        # response_format enforcement failed or model returned malformed JSON — retry once at temp=0.0
        logger.error("Speaker classification JSON parse failed (attempt 1): %s — raw=%r", exc, raw)
        try:
            raw = _call_with_fallback(
                client, models_chain, messages,
                response_format={"type": "json_object"},
            )
            result = json.loads(raw)
        except Exception as exc2:
            logger.error("Speaker classification failed on retry: %s — raw=%r — using neutral labels", exc2, raw)
            return _neutral_fallback(str(exc2))
    except Exception as exc:
        logger.error("Speaker classification failed: %s — using neutral labels", exc)
        return _neutral_fallback(str(exc))

    mapping = result.get("speaker_mapping", {})
    confidence = float(result.get("confidence_score", 0.0))
    reason = result.get("reason", "")

    if confidence >= threshold:
        applied = mapping
        # Cross-verify with Claude if available
        try:
            if confidence >= 0.95:
                logger.info("OpenAI confidence %.2f >= 0.95 -- skipping Claude cross-verification", confidence)
            elif _ANTHROPIC_AVAILABLE and (getattr(settings, 'ANTHROPIC_API_KEY', '') or ''):
                claude_result = _cross_verify_speakers(utterances, metadata, mapping)
                if claude_result is not None:
                    if claude_result["agrees"]:
                        logger.info("Claude AGREES with OpenAI speaker classification")
                    else:
                        # Enhanced disagreement resolution with multiple signals
                        agent_name_lower = (metadata.get("agent_name", "") or "").lower()
                        agent_company_lower = (metadata.get("agent_company", "") or "").lower()
                        agent_phrases = metadata.get("agent_phrases", []) or []
                        
                        tiebreaker_signal = None
                        
                        # Signal 1: Agent name explicitly mentioned in transcript
                        if agent_name_lower and len(agent_name_lower) > 2:
                            for u in utterances:
                                text_lower = (u.get("text", "") or "").lower()
                                if agent_name_lower in text_lower:
                                    tiebreaker_signal = "agent_name_mentioned"
                                    break
                        
                        # Signal 2: Agent's learned phrases match a specific speaker
                        if not tiebreaker_signal and agent_phrases:
                            speaker_phrase_hits = {}
                            for u in utterances:
                                spk = u.get("speaker", "")
                                text_lower = (u.get("text", "") or "").lower()
                                hits = sum(1 for p in agent_phrases[:15] if p.lower() in text_lower)
                                speaker_phrase_hits[spk] = speaker_phrase_hits.get(spk, 0) + hits
                            if speaker_phrase_hits:
                                top = max(speaker_phrase_hits, key=speaker_phrase_hits.get)
                                if speaker_phrase_hits[top] >= 3:
                                    tiebreaker_signal = "speech_profile_match"
                        
                        # Signal 3: Both models agree on WHO is agent, just disagree on labels
                        if not tiebreaker_signal:
                            claude_map = claude_result.get("claude_mapping", {})
                            openai_agent = [k for k, v in mapping.items() if "agent" in str(v).lower()]
                            claude_agent = [k for k, v in claude_map.items() if "agent" in str(v).lower()]
                            if openai_agent and claude_agent and openai_agent[0] == claude_agent[0]:
                                tiebreaker_signal = "both_agree_on_agent"
                        
                        if tiebreaker_signal:
                            logger.info(
                                "Claude DISAGREES but tiebreaker found (%s) - keeping OpenAI. OpenAI=%s Claude=%s",
                                tiebreaker_signal, mapping, claude_result.get("claude_mapping", {})
                            )
                            reason = "Disagreement resolved by " + tiebreaker_signal + ": " + claude_result.get("reason", "")
                            confidence = max(min(confidence, 0.7), 0.6)
                        else:
                            logger.warning(
                                "Claude DISAGREES - no tiebreaker found, using neutral labels. OpenAI=%s Claude=%s Reason=%s",
                                mapping, claude_result.get("claude_mapping", {}), claude_result.get("reason", "")
                            )
                            applied = {s: "Speaker " + str(s) for s in mapping}
                            reason = "Cross-verification disagreement: " + claude_result.get("reason", "")
                            confidence = min(confidence, 0.3)
        except Exception as xv_exc:
            logger.warning("Claude cross-verification failed (using OpenAI result): %s", xv_exc)
    else:
        logger.info("Confidence %.2f below threshold %.2f \u2014 using neutral labels", confidence, threshold)
        applied = {s: f"Speaker {s}" for s in mapping}

    return {"speaker_mapping": mapping, "confidence_score": confidence, "reason": reason, "applied_labels": applied}


# ── Call 3: HTML Summary ──────────────────────────────────────────────────────

_SUMMARY_SYSTEM = """You are an expert call-analysis assistant for telecommunications companies. Your ONLY task is to convert a phone call transcript into a complete, accurate meeting summary in strict HTML format.

\U0001f6a8 NON-NEGOTIABLE RULES

You MUST follow every rule below EXACTLY:

1. Output ONE summary in English only.
   The full conversation transcript is sent separately in the original language — do NOT duplicate it here.

2. STRICT NO-HALLUCINATION POLICY
   You MUST NOT invent, guess, infer, or assume ANY of the following:
   - Names, Roles, Company names, Decisions, Tasks, Background context
   - Information not explicitly stated in the transcript
   If information is missing, use:
   - Simply omit any unknown details. Only show name, and role/company if explicitly stated.

3. LANGUAGE
   The summary MUST always be written in English, regardless of the transcript language.

4. STRUCTURE (MUST ALWAYS match EXACT format)
   The summary MUST contain these SIX sections in this order:
   Title, Context, Agenda (UL list), Key Figures (UL list),
   Detailed Topics (OL list with nested UL), Follow-up Tasks (UL list)
   If a section has no data, output: None stated.

5. STRICT KEY FIGURES RULE
   Only include people explicitly mentioned.
   If role not stated in the call, simply omit it. Just show the name.
   If company not stated in the call, simply omit it.
   NEVER create additional people or information.

6. STYLING (HTML only)
   Full HTML document, inline CSS only, no Markdown.
   Use <b> for headers, <br><br> for spacing.
   One centered container, max-width 680px.
   Must contain this HTML comment exactly:
   <!-- REQUIRED: ENGLISH SUMMARY START -->
   Use these exact colour values in all inline styles:
   PRIMARY = #2698ff
   PAGE_BG = #f0f4f8
   SECTION_BG = #f7faff

7. NOT ENOUGH INFORMATION
   Output ONLY the number 0 (nothing else) if and only if the transcript is
   genuinely empty, a single word, or pure noise/filler with no meaningful
   sentences exchanged. Any call where real sentences are spoken — regardless
   of how short the call was — MUST produce a full summary. Do NOT return 0
   for calls that contain intelligible speech."""


def generate_html_summary(
    utterances: list,
    applied_labels: dict,
    call_time: str,
    detected_language: str,
    metadata: dict,
) -> Optional[str]:
    """
    Generate the full HTML call summary (English + original language).
    Returns HTML string, "0" if too short, or None on failure.
    """
    # Pre-flight guard: skip the API call for genuinely empty transcripts.
    # Only short-circuit when BOTH conditions are true — a single long utterance
    # (e.g. a voicemail) still has enough content to summarise.
    _preflight_words = sum(len(u.get("text", "").split()) for u in utterances)
    if len(utterances) < 3 and _preflight_words < 15:
        logger.info(
            "Pre-flight too-short: %d utterances, %d words — skipping model call",
            len(utterances), _preflight_words,
        )
        return "0"

    client = _openai_client()
    models = [settings.OPENAI_SUMMARY_MODEL] + settings.openai_fallback_list

    lines = []
    for u in utterances:
        label = applied_labels.get(u.get("speaker", "?"), f"Speaker {u.get('speaker', '?')}")
        lines.append(f"{label}: {u.get('text', '').strip()}")
    transcript_block = "\n".join(lines)

    # Guard against context-window overflow: truncate at ~80k tokens (chars/4).
    # A truncated transcript still produces a useful summary of the call's content.
    _MAX_TRANSCRIPT_CHARS = 320_000  # ~80k tokens
    if len(transcript_block) > _MAX_TRANSCRIPT_CHARS:
        transcript_block = transcript_block[:_MAX_TRANSCRIPT_CHARS]
        transcript_block += "\n\n[Transcript truncated — call was very long]"
        logger.warning("Transcript truncated to %d chars before summary call", _MAX_TRANSCRIPT_CHARS)

    user_msg = (
        f"Call Time: {call_time}\n"
        f"Detected Language: {detected_language}\n"
        f"Extension: {metadata.get('extension', '[Not Provided]')}\n"
        f"Phone Number: {metadata.get('phone_number', '[Not Provided]')}\n"
        f"Matched User: {metadata.get('matched_user_full_name', '[Not Provided]')}\n\n"
        f"Transcript:\n{transcript_block}"
    )

    _messages = [{"role": "system", "content": _SUMMARY_SYSTEM}, {"role": "user", "content": user_msg}]

    try:
        html = _call_with_fallback(
            client, models, _messages,
            temperature=0.1,
        ).strip()
    except Exception as exc:
        logger.error("HTML summary generation failed: %s", exc)
        return None

    if html == "0":
        # If the transcript is substantial, the model may have misjudged — retry
        # once with an explicit instruction before accepting "0".
        _is_substantial = len(utterances) >= 3 or _preflight_words >= 15
        if _is_substantial:
            logger.warning(
                "Summary model returned 0 on substantial transcript "
                "(%d utterances, %d words) — retrying",
                len(utterances), _preflight_words,
            )
            _retry_msg = (
                user_msg
                + "\n\n[Note: this transcript contains real spoken content. "
                "You MUST produce a full summary — do NOT return 0.]"
            )
            _retry_messages = [
                {"role": "system", "content": _SUMMARY_SYSTEM},
                {"role": "user", "content": _retry_msg},
            ]
            try:
                html = _call_with_fallback(
                    client, models, _retry_messages,
                ).strip()
            except Exception as exc:
                logger.error("Summary zero-retry failed: %s", exc)
                return None
            if html == "0":
                logger.info("Summary model returned 0 again after retry — accepting")
                return "0"
        else:
            logger.info("Summary model returned 0 — transcript too short")
            return "0"

    # Determine whether a retry is needed before returning.
    needs_retry = False

    if "REQUIRED: ENGLISH SUMMARY START" not in html:
        logger.warning("Summary HTML missing required English marker — will retry")
        needs_retry = True

    if not needs_retry and not _summary_is_grounded(html, transcript_block):
        logger.warning("Summary grounding check failed — summary appears disconnected from transcript — will retry")
        needs_retry = True

    if needs_retry:
        try:
            html = _call_with_fallback(
                client, models, _messages,
            ).strip()
        except Exception as exc:
            logger.error("Summary retry failed: %s", exc)
            return None

        if html == "0":
            return "0"

    return html


# Words that appear in virtually every summary by design (template structure,
# section headers, placeholder labels). Matching these against the transcript
# is not evidence that the summary is grounded in the call content.
_GROUNDING_NOISE = {
    "english", "summary", "agent", "customer", "speaker", "call",
    "likely", "provided", "mentioned", "stated", "none", "not",
    "follow", "tasks", "context", "agenda", "figures", "topics",
    "title", "key", "detailed", "the", "this", "that", "role",
    "company", "name", "information", "transcript", "language",
}

# Minimum number of meaningful (non-noise) tokens from the summary that must
# appear verbatim in the transcript for the grounding check to pass.
_GROUNDING_MIN_MATCHES = 3


def _summary_is_grounded(summary_html: str, transcript_block: str) -> bool:
    """Heuristic check: verify the summary shares enough meaningful content
    with the transcript to not be a hallucination.

    Strips HTML tags, extracts capitalised tokens (likely proper nouns / names),
    filters out structural noise words, then requires at least
    _GROUNDING_MIN_MATCHES of the remaining tokens to appear verbatim in the
    transcript.

    Returns True (grounded) when the minimum match count is met, or when the
    transcript is too short / no meaningful tokens are found.
    """
    if len(transcript_block) < 100:
        # Too short to check — give the model the benefit of the doubt
        return True

    # Strip HTML tags and unescape entities
    plain = _html_module.unescape(re.sub(r"<[^>]+>", " ", summary_html))

    # Extract capitalised tokens of 3+ chars (likely names / proper nouns)
    raw_tokens = re.findall(r"\b[A-Z][a-zA-Z]{2,}\b", plain)

    # Remove noise words — these appear in every summary regardless of content
    meaningful = [t for t in raw_tokens if t.lower() not in _GROUNDING_NOISE]

    if not meaningful:
        # No meaningful tokens to check — cannot make a determination
        return True

    transcript_lower = transcript_block.lower()
    matches = sum(1 for t in meaningful if t.lower() in transcript_lower)

    if matches < _GROUNDING_MIN_MATCHES:
        logger.debug(
            "Grounding check: %d/%d meaningful tokens matched (need %d) — tokens=%r",
            matches, len(meaningful), _GROUNDING_MIN_MATCHES, meaningful[:10],
        )
        return False

    return True


# ── Call 4: Conversation Transcript HTML ──────────────────────────────────────

_TRANSCRIPT_SYSTEM = """Output the entire conversation as a single HTML email body (no markdown, no explanations, no extra text).

Use a table layout to alternate chat bubbles for each speaker:
- Left-aligned light gray bubbles (#ededed) for the first speaker (Likely Agent or Speaker A).
- Right-aligned blue bubbles (#2698ff) for the second speaker (Likely Customer or Speaker B).

Use inline styles only (no CSS classes or external stylesheets).
Each bubble must show the speaker's name in bold, followed by their message.
Use border-radius to give bubbles a modern, rounded look.
Each turn is its own row in the table.
Max width for each bubble: 70% of table width.
Always use the same name for each speaker throughout, even if only mentioned once.
If a name isn't provided, use the speaker label exactly as given (e.g. "Likely Agent", "Speaker A").

Do not add explanations, summaries, timestamps, greetings, or any text outside the conversation.
The output should be complete, valid HTML for use in emails.

CRITICAL:
- Preserve every word EXACTLY as in the transcript.
- Do NOT rephrase, correct grammar, or clean text.
- Do NOT merge or split sentences."""


def generate_transcript_html(utterances: list, applied_labels: dict) -> Optional[str]:
    """Format utterances as HTML chat-bubble email body.

    When TRANSCRIPT_HTML_USE_LLM is False (the default), returns None immediately
    so the caller uses the deterministic _plain_transcript_html() fallback.
    This avoids routing the transcript through an LLM, which can introduce subtle
    rewrites even at temperature=0.0.

    Set TRANSCRIPT_HTML_USE_LLM=true in the environment to re-enable the LLM path.
    """
    if not utterances:
        return "<p>No transcript available.</p>"

    if not settings.TRANSCRIPT_HTML_USE_LLM:
        # Deterministic plain fallback — no LLM, no rewrites
        return None

    # LLM path — only active when explicitly enabled
    _MAX_UTTERANCES_FOR_LLM = 150
    if len(utterances) > _MAX_UTTERANCES_FOR_LLM:
        logger.info(
            "Transcript has %d utterances (> %d) — skipping LLM formatting, using plain fallback",
            len(utterances), _MAX_UTTERANCES_FOR_LLM,
        )
        return None

    client = _openai_client()

    lines = []
    for u in utterances:
        label = applied_labels.get(u.get("speaker", "?"), f"Speaker {u.get('speaker', '?')}")
        lines.append(f"{label}: {u.get('text', '').strip()}")
    transcript_block = "\n".join(lines)

    try:
        html = _call_with_fallback(
            client,
            [_CHEAP_MODEL],
            [
                {"role": "system", "content": _TRANSCRIPT_SYSTEM},
                {"role": "user", "content": f"Conversation:\n\n{transcript_block}"},
            ],
        ).strip()
    except Exception as exc:
        logger.error("Transcript HTML generation failed: %s", exc)
        return None

    return html


# ── Call 5: Customer Identity Extraction ─────────────────────────────────────

_CUSTOMER_IDENTITY_SYSTEM = """You are extracting the identity of a caller from a phone call transcript.

You will receive only the customer's utterances (the external caller, not the internal agent).

Your task: identify if the customer states their name and/or company during the call.

Examples of what to look for:
- "Hi, this is Mark" → name: "Mark"
- "Hi, I'm calling from Gas Electrical" → company: "Gas Electrical"
- "Hi, this is Mark from Gas Electrical" → name: "Mark", company: "Gas Electrical"
- "Hi there, Linear speaking" → name: "Linear"
- "Hello, it's Celia here" → name: "Celia"
- "This is John Smith calling" → name: "John Smith"

Return ONLY valid JSON in this exact format:
{
  "name": "Mark",
  "company": "Gas Electrical",
  "confidence": 0.95
}

Rules:
- Use null for name or company if not stated
- confidence is 0.0–1.0: how certain you are the extracted identity belongs to the customer
- Set confidence < 0.85 if the name/company is ambiguous or could refer to someone else
- If nothing is stated, return {"name": null, "company": null, "confidence": 0.0}
"""

_CUSTOMER_IDENTITY_CONFIDENCE_THRESHOLD = 0.85


def extract_customer_identity(
    utterances: list,
    applied_labels: dict,
    agent_speaker_key: str,
) -> dict:
    """Extract customer name/company from their utterances using gpt-4o-mini.

    Returns {"name": str|None, "company": str|None, "confidence": float}.
    Falls back to {"name": None, "company": None, "confidence": 0.0} on any error.
    """
    _fallback = {"name": None, "company": None, "confidence": 0.0}

    # Collect only the customer's utterances
    customer_lines = []
    for u in utterances:
        spk = u.get("speaker", "")
        if spk == agent_speaker_key:
            continue
        text = u.get("text", "").strip()
        if text:
            customer_lines.append(text)

    if not customer_lines:
        return _fallback

    # Check first 30 utterances — customers may state name mid-call
    transcript_block = "\n".join(customer_lines[:30])

    try:
        client = _openai_client()
        raw = _call_with_fallback(
            client,
            [_CHEAP_MODEL],
            [
                {"role": "system", "content": _CUSTOMER_IDENTITY_SYSTEM},
                {"role": "user", "content": transcript_block},
            ],
            response_format={"type": "json_object"},
        )
        result = json.loads(raw.strip())
        name = result.get("name") or None
        company = result.get("company") or None
        confidence = float(result.get("confidence", 0.0))
        return {"name": name, "company": company, "confidence": confidence}
    except Exception as exc:
        logger.warning("Customer identity extraction failed: %s", exc)
        return _fallback


def _build_customer_label(name: str | None, company: str | None) -> str | None:
    """Combine name and company into a display label, or return None if both absent."""
    if name and company:
        return f"{name} from {company}"
    if name:
        return name
    if company:
        return company
    return None


# ── Call 6: Speech Profile Learning (was Call 5) ─────────────────────────────

_PROFILE_SYSTEM = """You are a speech analysis assistant. You will receive utterances from a single speaker (an internal call centre agent) extracted from a phone call transcript.

Your task is to extract a compact speech profile for this agent.

Return ONLY valid JSON in this exact format:
{
  "common_phrases": ["phrase 1", "phrase 2"],
  "vocabulary": ["word1", "word2"],
  "speaking_style": "One sentence describing how this agent speaks."
}

Rules:
- common_phrases: up to 15 short phrases (2-8 words) this agent uses. Include greetings, sign-offs, filler phrases, and characteristic expressions. Preserve the original language.
- vocabulary: up to 20 STABLE domain terms (1-3 words) — manufacturer names, brand names, product lines, and technical/industry terminology that would recur across many calls in this industry. Preserve original language.
  STRICTLY EXCLUDE: people's names (first or last), customer/company names, place names, numbers, prices, percentages, dates, order/part codes, email addresses, and generic everyday words. When in doubt, leave it out.
- speaking_style: one sentence (max 20 words) describing tone, formality, sentence length, and any notable patterns.
- If the agent's utterances are too short or generic to extract meaningful patterns, return empty lists and an empty string.
- Do NOT include the customer's words.
"""


def update_speech_profile(
    user_id: uuid.UUID,
    utterances: list,
    applied_labels: dict,
    language_code: str | None,
    session: "Session",
) -> None:
    """Extract speech patterns from the agent's utterances and update their profile.

    Uses a rolling window: merges new data with existing profile, capping at
    30 phrases and 50 vocabulary terms (oldest entries dropped first).
    Called after each completed job. Failures are logged but do not affect job status.
    """
    from api.models.user_speech_profile import UserSpeechProfile

    # Filter to agent utterances only
    agent_utterances = [
        u for u in utterances
        if "agent" in applied_labels.get(u.get("speaker", ""), "").lower()
    ]
    if not agent_utterances:
        logger.info("update_speech_profile: no agent utterances found for user %s", user_id)
        return

    agent_text = "\n".join(u.get("text", "").strip() for u in agent_utterances if u.get("text"))
    if len(agent_text) < 50:
        logger.info("update_speech_profile: agent text too short for user %s", user_id)
        return

    client = _openai_client()
    try:
        raw = _call_with_fallback(
            client,
            [_CHEAP_MODEL],
            [
                {"role": "system", "content": _PROFILE_SYSTEM},
                {"role": "user", "content": f"Agent utterances:\n\n{agent_text}"},
            ],
            response_format={"type": "json_object"},
        )
        extracted = json.loads(raw)
    except Exception as exc:
        logger.error("Speech profile extraction failed for user %s: %s", user_id, exc)
        return

    new_phrases = [p for p in extracted.get("common_phrases", []) if isinstance(p, str) and p.strip()]
    new_vocab = [v for v in extracted.get("vocabulary", []) if isinstance(v, str) and v.strip()]
    new_style = extracted.get("speaking_style", "").strip()

    # Load or create profile
    from sqlalchemy import select as sa_select
    profile = session.execute(
        sa_select(UserSpeechProfile).where(UserSpeechProfile.user_id == user_id)
    ).scalar_one_or_none()

    if not profile:
        profile = UserSpeechProfile(user_id=user_id)
        session.add(profile)

    # Rolling merge — union of existing + new, capped, oldest dropped first
    existing_phrases = list(profile.common_phrases or [])
    existing_langs = list(profile.typical_languages or [])

    merged_phrases = list(dict.fromkeys(new_phrases + existing_phrases))[:30]

    if language_code and language_code not in existing_langs:
        existing_langs = ([language_code] + existing_langs)[:5]

    profile.common_phrases = merged_phrases
    # Per-agent vocabulary is deliberately NOT stored anymore — it accumulated
    # names from past calls and contaminated transcriptions. Domain terms now
    # feed the curated/auto-learned per-COMPANY glossary instead (below).
    profile.vocabulary = []

    # ── Safe auto-learn: route domain terms to the company glossary ───────────
    # Only recurring, non-name terms are promoted (see glossary.learn_company_terms).
    try:
        from api.models.user import User
        from api.services.glossary import learn_company_terms
        _agent = session.get(User, user_id)
        if _agent and _agent.company:
            learn_company_terms(
                session,
                company=_agent.company,
                candidate_terms=new_vocab,
                exclude_names=[_agent.full_name or ""],
            )
    except Exception as exc:  # never let learning break profile/job flow
        logger.warning("Glossary auto-learn skipped for user %s: %s", user_id, exc)

    # Only update speaking_style when the new description is meaningfully different.
    # This prevents a single atypical call from corrupting a stable style description.
    # Uses Jaccard word similarity: if >= 55% word overlap, descriptions are close enough
    # to keep the existing one (avoids churn from minor phrasing variation).
    if new_style:
        existing_style = profile.speaking_style or ""
        if not existing_style:
            profile.speaking_style = new_style
        else:
            words_existing = set(existing_style.lower().split())
            words_new = set(new_style.lower().split())
            union = words_existing | words_new
            intersection = words_existing & words_new
            jaccard = len(intersection) / len(union) if union else 1.0
            if jaccard < 0.55:
                profile.speaking_style = new_style

    profile.typical_languages = existing_langs
    profile.call_count = (profile.call_count or 0) + 1
    profile.updated_at = datetime.utcnow()

    session.commit()
    logger.info(
        "Speech profile updated for user %s — %d phrases, %d vocab, call_count=%d",
        user_id, len(merged_phrases), len(merged_vocab), profile.call_count,
    )
