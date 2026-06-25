"""Curated per-company glossary for transcription word-boost.

Replaces the auto-harvested speech-profile vocabulary as the source of
AssemblyAI word_boost / prompt terms. The harvested vocabulary contaminated
new transcripts with names from PAST calls (customer/contact names, garbled
ASR tokens, prices, dates) — see the speech-profile contamination incident.
A curated, stable per-company term list (manufacturers, product lines) boosts
accuracy on the terms that actually recur, without leaking call-specific names.

Stored in the `settings` table under key ``company_glossaries`` as JSON::

    {"Linear": ["Schneider", "ABB", ...], "Beanstalk": ["SIP", "Voiceflex"]}

Matched case-insensitively against the agent's ``company`` (which may be a
prefix of the stored key, e.g. company "Linear" ↔ "Linear Supply Solutions").
"""
import json
import logging
from typing import Optional

from sqlalchemy.orm import Session

from api.models.setting import Setting

logger = logging.getLogger(__name__)

GLOSSARY_SETTING_KEY = "company_glossaries"

# AssemblyAI caps word_boost / prompt vocabulary; keep the list bounded.
MAX_BOOST_TERMS = 100


def load_all_glossaries(session: Session) -> dict:
    """Return the full {company: [terms]} mapping from settings, or {} if unset."""
    row = session.get(Setting, GLOSSARY_SETTING_KEY)
    if not row or not row.value:
        return {}
    try:
        data = json.loads(row.value)
    except (ValueError, TypeError):
        logger.warning("company_glossaries setting is not valid JSON — ignoring")
        return {}
    return data if isinstance(data, dict) else {}


def get_company_glossary(session: Session, company: Optional[str]) -> list[str]:
    """Curated glossary terms for the agent's company (case-insensitive prefix match)."""
    if not company or not company.strip():
        return []
    data = load_all_glossaries(session)
    company_norm = company.strip().lower()
    for key, terms in data.items():
        k = (key or "").strip().lower()
        if not k:
            continue
        if k == company_norm or company_norm.startswith(k) or k.startswith(company_norm):
            return [t.strip() for t in terms if isinstance(t, str) and t.strip()]
    return []


def build_boost_terms(
    agent_full_name: str = "",
    agent_company: str = "",
    glossary: Optional[list[str]] = None,
) -> list[str]:
    """Build the word-boost list: curated glossary + the agent's OWN name/company.

    Deliberately excludes any harvested past-call vocabulary — the agent's own
    name and company are the only person/company tokens that are safe to boost
    because they are stable across that agent's calls. De-duplicated, order
    preserved, capped at MAX_BOOST_TERMS.
    """
    terms: list[str] = []
    for t in (glossary or []):
        if isinstance(t, str) and t.strip():
            terms.append(t.strip())
    if agent_full_name:
        for part in agent_full_name.split():
            if len(part.strip()) >= 2:
                terms.append(part.strip())
    if agent_company:
        for part in agent_company.split():
            if len(part.strip()) >= 4:
                terms.append(part.strip())
    # de-duplicate, preserve order, cap length
    deduped = list(dict.fromkeys(terms))
    return deduped[:MAX_BOOST_TERMS]
