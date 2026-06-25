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
import re
from typing import Optional

from sqlalchemy.orm import Session

from api.models.setting import Setting

logger = logging.getLogger(__name__)

GLOSSARY_SETTING_KEY = "company_glossaries"
# Per-company tally of candidate terms awaiting promotion into the live glossary.
CANDIDATE_SETTING_KEY = "glossary_candidates"

# AssemblyAI caps word_boost / prompt vocabulary; keep the list bounded.
MAX_BOOST_TERMS = 100
# A candidate term must recur in this many distinct calls before it is promoted
# into the active glossary — blocks one-off mis-hears and stray names.
PROMOTION_THRESHOLD = 2
MAX_GLOSSARY_TERMS_PER_COMPANY = 200

# Reject candidates that are purely numeric / currency / punctuation (prices,
# dates, codes), or matched names. The recurrence gate handles the rest.
_NUMERIC_OR_PUNCT = re.compile(r"^[\d.,;:£$€%/\\\-\s()]+$")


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


# ── Safe auto-learn ───────────────────────────────────────────────────────────

def _upsert_setting(session: Session, key: str, value: str) -> None:
    row = session.get(Setting, key)
    if row is None:
        session.add(Setting(key=key, value=value))
    else:
        row.value = value


def _is_safe_domain_term(term: str, exclude_lower: set) -> bool:
    """A candidate is safe only if it looks like a domain term, not a name/number."""
    if not term:
        return False
    t = term.strip()
    if len(t) < 2 or len(t) > 40 or len(t.split()) > 4:
        return False
    if _NUMERIC_OR_PUNCT.match(t):
        return False
    # Any digit ⇒ almost certainly a code/measurement/price/date, not a brand.
    # (Rare digit-bearing brands like "3M" can be added to the seed manually.)
    if any(ch.isdigit() for ch in t):
        return False
    if t.lower() in exclude_lower:
        return False
    return all(tok not in exclude_lower for tok in t.lower().split())


def learn_company_terms(
    session: Session,
    company: Optional[str],
    candidate_terms: list,
    exclude_names: Optional[list] = None,
    promotion_threshold: int = PROMOTION_THRESHOLD,
) -> list[str]:
    """Auto-grow a company's glossary from recurring, non-name candidate terms.

    Candidates are tallied per company; a term is promoted into the active
    glossary only once it has appeared in ``promotion_threshold`` distinct calls.
    Names (via ``exclude_names``), numbers, prices, dates and one-off mis-hears
    never make it in. Returns the list of terms newly promoted on this call.
    """
    if not company or not company.strip() or not candidate_terms:
        return []
    company = company.strip()

    exclude_lower: set = set()
    for n in (exclude_names or []):
        s = str(n).strip().lower()
        if s:
            exclude_lower.add(s)
            for tok in s.split():
                if len(tok) >= 2:
                    exclude_lower.add(tok)

    # de-dup candidates within THIS call (case-insensitive), keep only safe ones
    fresh: dict = {}
    for term in candidate_terms:
        if not isinstance(term, str):
            continue
        t = term.strip()
        if _is_safe_domain_term(t, exclude_lower):
            fresh.setdefault(t.lower(), t)
    if not fresh:
        return []

    # load candidate tally
    cand_row = session.get(Setting, CANDIDATE_SETTING_KEY)
    try:
        candidates = json.loads(cand_row.value) if cand_row and cand_row.value else {}
    except (ValueError, TypeError):
        candidates = {}
    if not isinstance(candidates, dict):
        candidates = {}
    comp_cand = candidates.get(company, {})
    if not isinstance(comp_cand, dict):
        comp_cand = {}

    # active glossary for this company (case-insensitive)
    glossaries = load_all_glossaries(session)
    active_key = next((k for k in glossaries if k.strip().lower() == company.lower()), company)
    active = [a for a in glossaries.get(active_key, []) if isinstance(a, str)]
    active_lower = {a.strip().lower() for a in active}

    promoted: list[str] = []
    for low, disp in fresh.items():
        if low in active_lower:
            continue  # already live
        comp_cand[disp] = int(comp_cand.get(disp, 0)) + 1
        if comp_cand[disp] >= promotion_threshold:
            active.append(disp)
            active_lower.add(low)
            promoted.append(disp)
            comp_cand.pop(disp, None)

    candidates[company] = comp_cand
    glossaries[active_key] = active[:MAX_GLOSSARY_TERMS_PER_COMPANY]
    _upsert_setting(session, CANDIDATE_SETTING_KEY, json.dumps(candidates, ensure_ascii=False))
    _upsert_setting(session, GLOSSARY_SETTING_KEY, json.dumps(glossaries, ensure_ascii=False))
    session.commit()

    if promoted:
        logger.info("Glossary auto-learn: promoted %d term(s) for %s: %s", len(promoted), company, promoted)
    return promoted
