CREATE TABLE family_room_passes (
    pass_id UUID PRIMARY KEY,
    family_id UUID NOT NULL REFERENCES family_groups(family_id) ON DELETE CASCADE,
    profile_id UUID NOT NULL REFERENCES digital_human_profiles(profile_id) ON DELETE CASCADE,
    owner_id UUID NOT NULL REFERENCES family_members(user_id) ON DELETE CASCADE,
    recipient_id UUID NOT NULL REFERENCES family_members(user_id) ON DELETE CASCADE,
    token_digest TEXT NOT NULL UNIQUE,
    publications JSONB NOT NULL CHECK (jsonb_typeof(publications) = 'object'),
    expires_at TIMESTAMPTZ NOT NULL,
    redeemed_at TIMESTAMPTZ,
    CHECK (owner_id <> recipient_id),
    UNIQUE (family_id, profile_id, recipient_id)
);

CREATE INDEX family_room_passes_expiry ON family_room_passes(expires_at);

INSERT INTO schema_migrations(version) VALUES ('051_family_room_passes');
