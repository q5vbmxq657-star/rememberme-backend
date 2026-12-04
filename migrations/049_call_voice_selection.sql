ALTER TABLE family_credit_reservations
    ADD COLUMN voice_preference TEXT,
    ADD COLUMN voice_version TEXT,
    ADD COLUMN voice_selection_reason TEXT;

ALTER TABLE family_credit_reservations
    ADD CONSTRAINT call_voice_selection_complete CHECK (
        num_nonnulls(voice_preference, voice_version, voice_selection_reason) IN (0, 3)
        AND (voice_version IS NULL OR (
            mode = 'voice' AND profile_id IS NOT NULL
            AND voice_preference IN ('automatic', 'generic')
            AND length(voice_version) BETWEEN 1 AND 100
            AND ((voice_preference = 'generic' AND voice_version = 'generic' AND voice_selection_reason = 'requested')
                OR (voice_preference = 'automatic' AND (
                    (voice_version <> 'generic' AND voice_selection_reason = 'trained')
                    OR (voice_version = 'generic' AND voice_selection_reason IN ('standard', 'plan', 'permissions'))
                )))
        ))
    );

INSERT INTO schema_migrations(version) VALUES ('049_call_voice_selection');
