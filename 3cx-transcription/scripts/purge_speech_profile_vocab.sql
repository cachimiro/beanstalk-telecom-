-- One-time cleanup: clear the contaminated harvested vocabulary from every
-- speech profile (speech-profile contamination fix).
--
-- The harvested `vocabulary` accumulated customer/contact names, garbled ASR
-- tokens, prices and dates from past calls, and was being injected into new
-- transcriptions as word-boost. After the code fix, boost terms come from the
-- curated company glossary instead, so this stored vocabulary is unused — clear
-- it so it can never leak again (also removes needless stored PII).
--
-- common_phrases, speaking_style and typical_languages are intentionally LEFT
-- intact (still used for speaker classification / language hinting).
--
-- BACK UP FIRST (reversible only from this dump):
--   docker exec 3cx-transcription-postgres-1 pg_dump -U transcriptions -d transcriptions \
--     -t user_speech_profiles --data-only > speech_profiles_backup_$(date +%Y%m%d).sql
--
-- Apply with:
--   docker exec -i 3cx-transcription-postgres-1 \
--     psql -U transcriptions -d transcriptions < purge_speech_profile_vocab.sql

UPDATE user_speech_profiles
SET vocabulary = '[]'::jsonb,
    updated_at = NOW()
WHERE jsonb_array_length(vocabulary) > 0;
