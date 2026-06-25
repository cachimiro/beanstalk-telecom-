-- Seed the curated per-company glossary used for AssemblyAI word-boost.
-- Replaces the contaminated auto-harvested speech-profile vocabulary as the
-- source of transcription boost terms (speech-profile contamination fix).
--
-- Terms below were mined from the existing speech profiles / transcripts and
-- then cleaned: only stable manufacturer / product-line / domain terms are kept.
-- Person names, prices, dates, one-off product codes and generic words removed.
--
-- Edit this list freely — it is the single source of truth for boost terms.
-- Apply with:
--   docker exec -i 3cx-transcription-postgres-1 \
--     psql -U transcriptions -d transcriptions < seed_company_glossaries.sql

INSERT INTO settings (key, value, updated_at)
VALUES (
  'company_glossaries',
  '{
    "Linear": [
      "Schneider", "Schneider Electric", "Schneider UK", "ABB", "Siemens",
      "Wago", "Eaton", "Legrand", "Gewiss", "Danfoss", "Finder",
      "Phoenix Contact", "Vimar", "Weidmüller", "Döpke", "OBO Bettermann",
      "Mennekes", "Wieland", "Wiser", "Telemecanique", "Hager",
      "RCBO", "RCBOs", "MCB", "MCBs", "WDK-Kanal"
    ],
    "Beanstalk": [
      "SIP", "Voiceflex", "BT", "VoIP", "broadband", "PBX"
    ]
  }'::text,
  NOW()
)
ON CONFLICT (key) DO UPDATE
  SET value = EXCLUDED.value, updated_at = NOW();
