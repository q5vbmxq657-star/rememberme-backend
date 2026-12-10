-- Existing family shares keep exactly the members who could already see them.
ALTER TABLE family_content ADD COLUMN audience_user_ids UUID[] NOT NULL DEFAULT ARRAY[]::UUID[];
ALTER TABLE family_content ADD COLUMN share_id UUID NOT NULL DEFAULT gen_random_uuid();
ALTER TABLE family_content ADD CONSTRAINT family_content_share_id_key UNIQUE (share_id);
UPDATE family_content AS content SET audience_user_ids = ARRAY(
    SELECT member.user_id FROM family_members AS member
    WHERE member.family_id = content.family_id AND member.user_id <> content.author_id
    ORDER BY member.user_id
) WHERE content.payload IS NOT NULL AND content.family_id IS NOT NULL;

ALTER TABLE family_invitations ADD COLUMN focus_share_id UUID;
ALTER TABLE family_members ADD COLUMN entry_share_id UUID;

CREATE TABLE family_space_contributors (
    family_id UUID NOT NULL REFERENCES family_groups(family_id) ON DELETE CASCADE,
    profile_id UUID NOT NULL REFERENCES digital_human_profiles(profile_id) ON DELETE CASCADE,
    member_id UUID NOT NULL REFERENCES family_members(user_id) ON DELETE CASCADE,
    owner_id UUID NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    PRIMARY KEY (family_id, profile_id, member_id)
);

-- A contribution belongs to one publication, not to the underlying private original.
CREATE TABLE family_memory_contributions (
    share_id UUID NOT NULL,
    profile_id UUID NOT NULL,
    memory_id UUID NOT NULL,
    author_id UUID NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    text TEXT,
    revision BIGINT NOT NULL CHECK (revision > 0),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (share_id, author_id),
    FOREIGN KEY (profile_id, memory_id) REFERENCES family_content(profile_id, memory_id) ON DELETE CASCADE,
    CHECK (text IS NULL OR length(BTRIM(text)) BETWEEN 1 AND 4000)
);

CREATE FUNCTION remove_departed_family_recipient() RETURNS TRIGGER LANGUAGE plpgsql AS $$
BEGIN
    UPDATE family_content
    SET audience_user_ids = array_remove(audience_user_ids, OLD.user_id),
        revision = revision + 1, updated_at = NOW()
    WHERE family_id = OLD.family_id AND payload IS NOT NULL AND OLD.user_id = ANY(audience_user_ids);
    RETURN OLD;
END;
$$;
CREATE TRIGGER family_recipient_departure BEFORE DELETE ON family_members
    FOR EACH ROW EXECUTE FUNCTION remove_departed_family_recipient();

INSERT INTO schema_migrations(version) VALUES ('050_family_photo_sharing');
