"""Unit tests for the curated per-company glossary (speech-profile contamination fix).

Verifies that:
  * the boost list is built from the curated glossary + agent's OWN name/company only,
  * harvested past-call names are NEVER included,
  * company matching is case-insensitive and prefix-tolerant.
"""
import json

from api.services import glossary as g
from api.models.setting import Setting


class _FakeSession:
    """Minimal stand-in for a SQLAlchemy Session supporting .get(Setting, key)."""

    def __init__(self, glossaries: dict | None = None, raw_value: str | None = None):
        if raw_value is not None:
            self._value = raw_value
        elif glossaries is not None:
            self._value = json.dumps(glossaries)
        else:
            self._value = None

    def get(self, model, key):
        if model is Setting and key == g.GLOSSARY_SETTING_KEY and self._value is not None:
            s = Setting()
            s.key = key
            s.value = self._value
            return s
        return None


def test_get_company_glossary_exact_match():
    sess = _FakeSession({"Linear": ["Schneider", "ABB", "Döpke"]})
    assert g.get_company_glossary(sess, "Linear") == ["Schneider", "ABB", "Döpke"]


def test_get_company_glossary_prefix_match():
    # User.company is "Linear"; stored key is the full legal name.
    sess = _FakeSession({"Linear Supply Solutions": ["Mennekes", "Wago"]})
    assert g.get_company_glossary(sess, "Linear") == ["Mennekes", "Wago"]
    # ...and the reverse (stored short, company long).
    sess2 = _FakeSession({"Linear": ["Mennekes"]})
    assert g.get_company_glossary(sess2, "Linear Supply Solutions") == ["Mennekes"]


def test_get_company_glossary_case_insensitive():
    sess = _FakeSession({"beanstalk": ["SIP", "Voiceflex"]})
    assert g.get_company_glossary(sess, "Beanstalk") == ["SIP", "Voiceflex"]


def test_get_company_glossary_missing_or_empty():
    assert g.get_company_glossary(_FakeSession(None), "Linear") == []
    assert g.get_company_glossary(_FakeSession({"Other": ["x"]}), "Linear") == []
    assert g.get_company_glossary(_FakeSession({"Linear": ["x"]}), "") == []
    assert g.get_company_glossary(_FakeSession({"Linear": ["x"]}), None) == []


def test_get_company_glossary_bad_json():
    assert g.get_company_glossary(_FakeSession(raw_value="not json{"), "Linear") == []


def test_build_boost_terms_includes_glossary_and_own_identity():
    terms = g.build_boost_terms(
        agent_full_name="Carmen Ortola",
        agent_company="Linear Supply Solutions",
        glossary=["Schneider", "ABB"],
    )
    assert "Schneider" in terms and "ABB" in terms
    assert "Carmen" in terms and "Ortola" in terms  # own name is safe to boost
    assert "Linear" in terms                         # own company token (>= 4 chars)


def test_build_boost_terms_excludes_past_call_names():
    # The crux of the fix: a contaminated past-call name must NOT appear unless
    # it is in the curated glossary. We pass only a clean glossary; harvested
    # names like "Herr Brüster" / "Samir" are simply never an input here.
    terms = g.build_boost_terms(
        agent_full_name="Carmen Ortola",
        agent_company="Linear",
        glossary=["OBO Bettermann", "Mennekes"],
    )
    assert "Herr Brüster" not in terms
    assert "Samir" not in terms
    assert "Gießbettbrüster" not in terms


def test_build_boost_terms_dedup_and_cap():
    terms = g.build_boost_terms(glossary=["A", "A", "B"])
    assert terms == ["A", "B"]
    big = g.build_boost_terms(glossary=[f"t{i}" for i in range(200)])
    assert len(big) == g.MAX_BOOST_TERMS


def test_build_boost_terms_empty_inputs():
    assert g.build_boost_terms() == []


# ── Auto-learn ────────────────────────────────────────────────────────────────

class _StoreSession:
    """Stateful fake session backing the settings table (get/add/commit)."""

    def __init__(self, initial: dict | None = None):
        self._store: dict = {}
        for k, v in (initial or {}).items():
            s = Setting()
            s.key, s.value = k, v
            self._store[k] = s

    def get(self, model, key):
        return self._store.get(key) if model is Setting else None

    def add(self, obj):
        if isinstance(obj, Setting):
            self._store[obj.key] = obj

    def commit(self):
        pass

    def glossary(self, company):
        return g.get_company_glossary(self, company)


def test_autolearn_requires_recurrence_before_promotion():
    sess = _StoreSession()
    # First sighting — not promoted yet, just tallied.
    promoted = g.learn_company_terms(sess, "Acme", ["Hilti", "Festool"])
    assert promoted == []
    assert g.get_company_glossary(sess, "Acme") == []
    # Second sighting — now promoted.
    promoted = g.learn_company_terms(sess, "Acme", ["Hilti"])
    assert "Hilti" in promoted
    assert "Hilti" in g.get_company_glossary(sess, "Acme")
    assert "Festool" not in g.get_company_glossary(sess, "Acme")  # only seen once


def test_autolearn_excludes_names_even_when_recurring():
    sess = _StoreSession()
    for _ in range(3):
        g.learn_company_terms(sess, "Acme", ["Samir", "Herr Brüster"],
                              exclude_names=["Samir Kallenborn", "Brüster"])
    assert g.get_company_glossary(sess, "Acme") == []


def test_autolearn_excludes_numbers_prices_dates():
    sess = _StoreSession()
    for _ in range(3):
        g.learn_company_terms(sess, "Acme", ["£130.78", "45%", "12345", "19th"])
    assert g.get_company_glossary(sess, "Acme") == []


def test_autolearn_skips_terms_already_in_seed():
    sess = _StoreSession({g.GLOSSARY_SETTING_KEY: json.dumps({"Acme": ["Hilti"]})})
    # 'Hilti' is already live — stays once, not duplicated; new term needs recurrence.
    g.learn_company_terms(sess, "Acme", ["Hilti", "Festool"])
    g.learn_company_terms(sess, "Acme", ["Festool"])
    gloss = g.get_company_glossary(sess, "Acme")
    assert gloss.count("Hilti") == 1
    assert "Festool" in gloss
