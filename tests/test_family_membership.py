from concurrent.futures import ThreadPoolExecutor
import os
from types import SimpleNamespace
from uuid import uuid4
from datetime import datetime, timezone

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
import psycopg
from psycopg.conninfo import conninfo_to_dict
import pytest
from pydantic import ValidationError

from app.services.family_repository import FamilyRepository
from app.services.family_credit_ledger import FamilyCreditLedger
from app.services.subscription_credit_period import monthly_credit_periods, grant_family_periods
from app.routes.family import (
    FamilyAudienceUpdate, FamilyCollaborationUpdate, FamilyContent, FamilyContentEdit,
    FamilyCreate, FamilyJoin, MemoryContribution,
)
from app.routes import family as family_routes
from app.security import user_auth
from app.security.session_tokens import SessionTokenAuthority
from app.services.user_identity_repository import UserIdentityRepository
from app.services.user_session_repository import UserSessionRepository


@pytest.fixture
def family_data():
    url = os.getenv("STAY_TEST_DATABASE_URL")
    if not url:
        pytest.skip("Requires isolated PostgreSQL")
    config = conninfo_to_dict(url)
    assert config.get("host", "").startswith("/private/tmp/STAY-AP1-PG-")
    assert config.get("dbname") == "stay_ap1"
    people = [SimpleNamespace(user=SimpleNamespace(user_id=uuid4()), session_id=uuid4()) for _ in range(8)]
    with psycopg.connect(url) as db:
        for person in people:
            db.execute("INSERT INTO users(user_id) VALUES (%s)", (person.user.user_id,))
            db.execute("""INSERT INTO user_sessions(session_id,user_id,refresh_token_hash,access_expires_at,refresh_expires_at)
                VALUES (%s,%s,%s,NOW()+INTERVAL '1 hour',NOW()+INTERVAL '1 day')""",
                       (person.session_id,person.user.user_id,str(uuid4())))
    try:
        yield FamilyRepository(url), people, url
    finally:
        with psycopg.connect(url) as db:
            db.execute("DELETE FROM users WHERE user_id=ANY(%s)", ([p.user.user_id for p in people],))


def test_family_request_requires_approval_and_never_grants_profile_access(family_data):
    repo, people, url = family_data
    owner, guest, stranger = people[:3]
    repo.create(owner, "Our family", "Organizer")
    invitation = repo.invite(owner)
    repo.claim(guest, invitation["code"], "Guest")
    assert repo.snapshot(guest) == {"family": None, "pending_family_name": "Our family"}
    with pytest.raises(HTTPException) as error:
        repo.resolve_invitation(stranger, invitation["invitation_id"], True)
    assert error.value.status_code == 404
    repo.resolve_invitation(owner, invitation["invitation_id"], True)
    assert len(repo.snapshot(guest)["family"]["members"]) == 2
    assert repo.snapshot(guest)["family"]["invitations"] == []
    with psycopg.connect(url) as db:
        assert db.execute("SELECT count(*) FROM profile_memberships WHERE user_id=%s", (guest.user.user_id,)).fetchone()[0] == 0
    with pytest.raises(HTTPException):
        repo.claim(stranger, invitation["code"], "Forwarded")
    with pytest.raises(HTTPException):
        repo.invite(guest)
    repo.remove(guest, guest.user.user_id)
    assert repo.snapshot(guest)["family"] is None
    assert len(repo.snapshot(owner)["family"]["members"]) == 1


def test_family_credit_rollover_receipts_and_private_access(family_data):
    repo, people, _ = family_data
    owner, stranger = people[:2]
    repo.create(owner, "Family", "Owner")
    fid = repo.snapshot(owner)["family"]["family_id"]
    for period in ("month-one", "month-one", "month-two"):
        with repo.transaction(owner) as db:
            FamilyCreditLedger.grant(db, fid, evidence_key=str(fid)+period, units=18000)
    assert repo.credits(owner)["balance_units"] == 36000
    assert repo.credits(owner)["monthly_credits_roll_over"] is True
    with pytest.raises(HTTPException):
        repo.credits(stranger)
    with pytest.raises(HTTPException) as error:
        with repo.transaction(owner) as db:
            FamilyCreditLedger.grant(db, fid, evidence_key=str(fid)+"month-one", units=18001)
    assert error.value.status_code == 409
    assert repo.credits(owner)["balance_units"] == 36000


def test_annual_family_allowance_replay_and_catchup_use_existing_ledger(family_data):
    repo, people, _ = family_data
    owner = people[0]
    repo.create(owner, "Family", "Owner")
    fid = repo.snapshot(owner)["family"]["family_id"]
    arguments = dict(original_transaction_id=str(uuid4().int), environment="Sandbox",
                     paid_from=datetime(2028, 1, 31, tzinfo=timezone.utc),
                     paid_until=datetime(2029, 1, 31, tzinfo=timezone.utc), cadence="annual")
    first = monthly_credit_periods(**arguments, now=datetime(2028, 1, 31, tzinfo=timezone.utc))
    for _ in range(2):
        with repo.transaction(owner) as db:
            result = grant_family_periods(db, fid, first, environment="Sandbox")
    assert result["balance_units"] == FamilyCreditLedger.MONTHLY_UNITS
    assert repo.credits(owner)["balance_units"] == 0
    catchup = monthly_credit_periods(**arguments, now=datetime(2028, 3, 31, tzinfo=timezone.utc))
    for _ in range(2):
        with repo.transaction(owner) as db:
            result = grant_family_periods(db, fid, catchup, environment="Sandbox")
    assert result["balance_units"] == 3 * FamilyCreditLedger.MONTHLY_UNITS
    assert repo.credits(owner)["balance_units"] == 0


def test_family_credit_concurrent_reservations_cannot_overspend(family_data):
    repo, people, _ = family_data
    owner, guest = people[:2]
    repo.create(owner, "Family", "Owner")
    invitation = repo.invite(owner)
    repo.claim(guest, invitation["code"], "Guest")
    repo.resolve_invitation(owner, invitation["invitation_id"], True)
    fid = repo.snapshot(owner)["family"]["family_id"]
    with repo.transaction(owner) as db:
        FamilyCreditLedger.grant(db, fid, evidence_key=str(fid), units=600)
    def reserve(person):
        try:
            with repo.transaction(person) as db:
                FamilyCreditLedger.reserve(db, fid, person.user.user_id, uuid4(), mode="video", seconds=60)
            return True
        except HTTPException as error:
            assert error.status_code == 409
            return False
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sum(pool.map(reserve, (owner, guest))) == 1
    assert repo.credits(owner)["available_units"] == 0
    assert repo.credits(owner)["balance_units"] == 600


@pytest.mark.parametrize("mode,seconds,cost", [("voice", 7, 7), ("video", 7, 70), ("voice", 0, 0)])
def test_family_credit_settlement_is_exact_and_idempotent(family_data, mode, seconds, cost):
    repo, people, _ = family_data
    owner = people[0]
    repo.create(owner, "Family", "Owner")
    fid = repo.snapshot(owner)["family"]["family_id"]
    call = uuid4()
    with repo.transaction(owner) as db:
        FamilyCreditLedger.grant(db, fid, evidence_key=str(fid), units=18000)
        FamilyCreditLedger.reserve(db, fid, owner.user.user_id, call, mode=mode, seconds=60)
        FamilyCreditLedger.reserve(db, fid, owner.user.user_id, call, mode=mode, seconds=60)
    for _ in range(2):
        with repo.transaction(owner) as db:
            FamilyCreditLedger.settle(db, fid, call, verified_seconds=seconds)
    balance = repo.credits(owner)
    assert balance["balance_units"] == 18000-cost
    assert balance["reserved_units"] == 0
    with pytest.raises(HTTPException):
        with repo.transaction(owner) as db:
            FamilyCreditLedger.settle(db, fid, call, verified_seconds=seconds+1)


def test_family_credit_rejects_foreign_members_and_unreserved_usage(family_data):
    repo, people, _ = family_data
    owner, stranger = people[:2]
    repo.create(owner, "Family", "Owner")
    fid = repo.snapshot(owner)["family"]["family_id"]
    call = uuid4()
    with repo.transaction(owner) as db:
        FamilyCreditLedger.grant(db, fid, evidence_key=str(fid), units=600)
    with pytest.raises(HTTPException):
        with repo.transaction(owner) as db:
            FamilyCreditLedger.reserve(db, fid, stranger.user.user_id, call, mode="voice", seconds=60)
    with repo.transaction(owner) as db:
        FamilyCreditLedger.reserve(db, fid, owner.user.user_id, call, mode="voice", seconds=60)
    with pytest.raises(HTTPException):
        with repo.transaction(owner) as db:
            FamilyCreditLedger.settle(db, fid, call, verified_seconds=61)
    assert repo.credits(owner)["reserved_units"] == 60


def test_revoke_expiry_and_account_deletion_remove_invitations(family_data):
    repo, people, url = family_data
    owner, guest = people[:2]
    repo.create(owner, "Family", "Owner")
    revoked = repo.invite(owner)
    repo.resolve_invitation(owner, revoked["invitation_id"], False)
    with pytest.raises(HTTPException):
        repo.claim(guest, revoked["code"], "Guest")
    expired = repo.invite(owner)
    with psycopg.connect(url) as db:
        db.execute("UPDATE family_invitations SET expires_at=NOW()-INTERVAL '1 second' WHERE invitation_id=%s", (expired["invitation_id"],))
    with pytest.raises(HTTPException):
        repo.claim(guest, expired["code"], "Guest")
    assert repo.snapshot(owner)["family"]["invitations"] == []
    invitation = repo.invite(owner)
    repo.claim(guest, invitation["code"], "Guest")
    with psycopg.connect(url) as db:
        db.execute("DELETE FROM users WHERE user_id=%s", (owner.user.user_id,))
    assert repo.snapshot(guest) == {"family": None, "pending_family_name": None}


def test_concurrent_invitations_never_exceed_six_places(family_data):
    repo, people, _ = family_data
    owner = people[0]
    repo.create(owner, "Family", "Owner")
    def create(_):
        try:
            return repo.invite(owner)
        except HTTPException as error:
            assert error.status_code == 409
            return None
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(create, range(8)))
    assert sum(result is not None for result in results) == 5
    assert len(repo.snapshot(owner)["family"]["invitations"]) == 5


def test_only_one_claimant_and_single_family_per_user(family_data):
    repo, people, _ = family_data
    owner, second_owner, guest, other = people[:4]
    repo.create(owner, "One", "Owner")
    repo.create(second_owner, "Two", "Owner")
    invitation = repo.invite(owner)
    repo.claim(guest, invitation["code"], "Guest")
    repo.claim(guest, invitation["code"], "Guest")
    with pytest.raises(HTTPException):
        repo.claim(other, invitation["code"], "Other")
    second = repo.invite(second_owner)
    with pytest.raises(HTTPException):
        repo.claim(guest, second["code"], "Guest")
    repo.cancel_request(guest)
    repo.claim(guest, second["code"], "Guest")
    repo.resolve_invitation(second_owner, second["invitation_id"], True)
    with pytest.raises(HTTPException):
        repo.create(guest, "Three", "Guest")


def test_revoked_session_cannot_read_or_modify_family(family_data):
    repo, people, url = family_data
    owner = people[0]
    repo.create(owner, "Family", "Owner")
    with psycopg.connect(url) as db:
        db.execute("UPDATE user_sessions SET revoked_at=NOW() WHERE session_id=%s", (owner.session_id,))
    for action in [repo.snapshot, repo.invite, repo.close]:
        with pytest.raises(HTTPException) as error:
            action(owner)
        assert error.value.status_code == 401


def test_validation_rejects_empty_names_and_invalid_codes():
    with pytest.raises(ValidationError):
        FamilyCreate(name="   ", display_name="Person")
    with pytest.raises(ValidationError):
        FamilyJoin(code="short", display_name="Person")
    assert FamilyCreate(name=" Family ", display_name=" Person ").name == "Family"


def add_member(repo, owner, person):
    invitation = repo.invite(owner)
    repo.claim(person, invitation["code"], "Member")
    repo.resolve_invitation(owner, invitation["invitation_id"], True)


@pytest.fixture
def content_data(family_data):
    repo, people, url = family_data
    profile = uuid4()
    with psycopg.connect(url) as db:
        db.execute("INSERT INTO digital_human_profiles(profile_id) VALUES (%s)", (profile,))
        db.execute("INSERT INTO profile_memberships(membership_id,user_id,profile_id,role) VALUES (%s,%s,%s,'owner')",
                   (uuid4(),people[0].user.user_id,profile))
    repo.create(people[0], "Family", "Owner")
    add_member(repo, people[0], people[1])
    try:
        yield repo, people, url, profile
    finally:
        with psycopg.connect(url) as db:
            db.execute("DELETE FROM digital_human_profiles WHERE profile_id=%s", (profile,))


def story(family_id, revision=0, text="A shared afternoon"):
    return FamilyContent(family_id=family_id, profile_name="Person", title="An afternoon", text=text, kind="story", expected_revision=revision)


def test_family_http_entry_invite_approval_and_revocation_use_live_sessions(family_data, monkeypatch):
    _, people, url = family_data
    owner, guest, stranger = people[:3]
    monkeypatch.setenv("DATABASE_URL", url)
    authority = SessionTokenAuthority(signing_secret=uuid4().hex)
    sessions = UserSessionRepository(database_url=url, token_authority=authority)
    users = UserIdentityRepository(database_url=url)
    monkeypatch.setattr(user_auth, "get_session_token_authority", lambda: authority)
    monkeypatch.setattr(user_auth, "get_user_session_repository", lambda: sessions)
    monkeypatch.setattr(user_auth, "get_user_identity_repository", lambda: users)
    def bearer(person):
        _, pair = sessions.create_session(user_id=person.user.user_id)
        return {"Authorization": f"Bearer {pair.access_token}"}

    organizer, invited, other = (bearer(person) for person in (owner, guest, stranger))
    app = FastAPI()
    app.include_router(family_routes.router, prefix="/v1/family")
    with TestClient(app) as client:
        root = "/v1/family"
        assert client.get(root).status_code == 401
        fresh = client.get(root, headers=organizer)
        assert fresh.json() == {"family": None, "pending_family_name": None}
        assert fresh.headers["cache-control"] == "no-store"
        invalid = client.post(root + "/requests", headers=invited, json={"code": "A"*43, "display_name": "Guest"})
        assert invalid.status_code == 404
        assert invalid.json()["detail"] == "This invitation is unavailable. Ask for a new invitation."
        assert client.get(root, headers=invited).json() == {"family": None, "pending_family_name": None}
        assert client.post(root, headers=organizer, json={"name": "QA Family", "display_name": "Organizer"}).status_code == 204
        created = client.post(root + "/invitations", headers=organizer, json={}).json()
        preview = root + "/invitations/preview"
        token = {"code": created["code"]}
        assert client.post(preview, json=token).status_code == 401
        assert client.post(preview, headers=invited, json={"code": "B"*43}).status_code == 404
        assert client.post(preview, headers=organizer, json=token).status_code == 409
        viewed = client.post(preview, headers=invited, json=token)
        assert viewed.json() == {"family_name": "QA Family"}
        assert viewed.headers["cache-control"] == "no-store"
        assert client.get(root, headers=invited).json() == {"family": None, "pending_family_name": None}
        assert client.post(root + "/requests", headers=invited, json={"code": created["code"], "display_name": "Guest"}).status_code == 204
        assert client.post(preview, headers=other, json=token).status_code == 404
        assert client.get(root, headers=invited).json() == {"family": None, "pending_family_name": "QA Family"}
        request = root + "/invitations/" + created["invitation_id"] + "/approve"
        assert client.post(request, headers=other).status_code == 404
        assert client.post(request, headers=organizer).status_code == 204
        active = client.get(root, headers=invited).json()["family"]
        assert len(active["members"]) == 2 and active["current_user_id"] == str(guest.user.user_id)
        assert client.delete(root + "/members/" + str(guest.user.user_id), headers=organizer).status_code == 204
        assert client.get(root + "/content", headers=invited).status_code == 404
        assert client.post(preview, headers=invited, json=token).status_code == 404
        revoked = client.post(root + "/invitations", headers=organizer, json={}).json()
        assert client.delete(root + "/invitations/" + revoked["invitation_id"], headers=organizer).status_code == 204
        assert client.post(preview, headers=invited, json={"code": revoked["code"]}).status_code == 404


def test_targeted_family_share_does_not_inherit_new_members_or_restore_on_rejoin(content_data):
    repo, people, _, profile = content_data
    owner, recipient, other_member, outsider = people[:4]
    add_member(repo, owner, other_member)
    fid = repo.snapshot(owner)["family"]["family_id"]
    memory = uuid4()
    payload = story(fid).model_copy(update={"audience_user_ids": [recipient.user.user_id]})
    repo.publish_content(owner, profile, memory, payload)
    assert repo.library(owner)["items"][0]["audience_user_ids"] == [recipient.user.user_id]
    assert repo.library(recipient, profile_id=profile)["items"][0]["audience_user_ids"] is None
    assert repo.library(recipient, profile_id=uuid4())["items"] == []
    assert repo.library(other_member)["items"] == []
    for who in (other_member, outsider):
        for endpoint in (repo.content_item, repo.content_media, repo.contributions):
            with pytest.raises(HTTPException) as error:
                endpoint(who, profile, memory, 1) if endpoint != repo.contributions else endpoint(who, profile, memory)
            assert error.value.status_code == 404
    audience = FamilyAudienceUpdate(family_id=fid, expected_revision=1, audience_user_ids=[other_member.user.user_id])
    assert repo.update_audience(owner, profile, memory, audience)["revision"] == 2
    assert repo.update_audience(owner, profile, memory, audience)["revision"] == 2
    assert repo.library(recipient)["items"] == []
    assert len(repo.library(other_member)["items"]) == 1
    repo.remove(owner, other_member.user.user_id)
    add_member(repo, owner, other_member)
    assert repo.library(other_member)["items"] == []


def test_room_pass_grants_only_the_selected_publication_to_the_named_member(content_data):
    repo, people, url, profile = content_data
    owner, recipient, other_member, outsider = people[:4]
    add_member(repo, owner, other_member)
    fid = repo.snapshot(owner)["family"]["family_id"]
    chosen, kept_private = uuid4(), uuid4()
    for memory in (chosen, kept_private):
        repo.publish_content(owner, profile, memory, story(fid).model_copy(update={"audience_user_ids": []}))
    share = repo.content_item(owner, profile, chosen, 1)["share_id"]
    room_pass = repo.create_room_pass(owner, profile, fid, recipient.user.user_id, {share: 1})
    assert repo.library(recipient)["items"] == []
    for person in (other_member, outsider, owner):
        with pytest.raises(HTTPException) as error:
            repo.open_room_pass(person, room_pass["code"])
        assert error.value.status_code == 404
    assert repo.library(other_member)["items"] == []
    assert repo.open_room_pass(recipient, room_pass["code"]) == {
        "family_id": fid, "profile_id": profile, "profile_name": "Person",
    }
    assert [row["memory_id"] for row in repo.library(recipient, profile_id=profile)["items"]] == [chosen]
    assert repo.open_room_pass(recipient, room_pass["code"])["profile_id"] == profile
    assert repo.content_item(owner, profile, chosen, 2)["revision"] == 2
    with psycopg.connect(url) as db:
        assert db.execute("SELECT COUNT(*) FROM profile_memberships WHERE user_id=%s",
                          (recipient.user.user_id,)).fetchone()[0] == 0
    with pytest.raises(HTTPException) as error:
        repo.cancel_room_pass(owner, profile, room_pass["pass_id"])
    assert error.value.status_code == 409
    repo.update_audience(owner, profile, chosen, FamilyAudienceUpdate(
        family_id=fid, expected_revision=2, audience_user_ids=[]))
    with pytest.raises(HTTPException) as error:
        repo.open_room_pass(recipient, room_pass["code"])
    assert error.value.status_code == 404
    assert repo.library(recipient)["items"] == []


def test_room_pass_checks_scope_expiry_and_publication_revision(content_data):
    repo, people, url, profile = content_data
    owner, recipient, other_member = people[:3]
    add_member(repo, owner, other_member)
    fid = repo.snapshot(owner)["family"]["family_id"]
    chosen, other = uuid4(), uuid4()
    for memory in (chosen, other):
        repo.publish_content(owner, profile, memory, story(fid).model_copy(update={"audience_user_ids": []}))
    selected = repo.content_item(owner, profile, chosen, 1)["share_id"]
    changed = repo.content_item(owner, profile, other, 1)["share_id"]
    for creator, room in ((other_member, profile), (owner, uuid4())):
        with pytest.raises(HTTPException) as error:
            repo.create_room_pass(creator, room, fid, recipient.user.user_id, {selected: 1})
        assert error.value.status_code == 404
    room_pass = repo.create_room_pass(owner, profile, fid, recipient.user.user_id, {selected: 1, changed: 1})
    repo.update_audience(owner, profile, other, FamilyAudienceUpdate(
        family_id=fid, expected_revision=1, audience_user_ids=[other_member.user.user_id]))
    with pytest.raises(HTTPException) as error:
        repo.open_room_pass(recipient, room_pass["code"])
    assert error.value.status_code == 409
    assert repo.library(recipient)["items"] == []
    fresh = repo.create_room_pass(owner, profile, fid, recipient.user.user_id, {selected: 1})
    with pytest.raises(HTTPException) as error:
        repo.open_room_pass(recipient, room_pass["code"])
    assert error.value.status_code == 404
    repo.cancel_room_pass(owner, profile, fresh["pass_id"])
    with pytest.raises(HTTPException) as error:
        repo.open_room_pass(recipient, fresh["code"])
    assert error.value.status_code == 404
    expired = repo.create_room_pass(owner, profile, fid, recipient.user.user_id, {selected: 1})
    with psycopg.connect(url) as db:
        db.execute("UPDATE family_room_passes SET expires_at=NOW()-INTERVAL '1 second' WHERE pass_id=%s", (expired["pass_id"],))
    with pytest.raises(HTTPException) as error:
        repo.open_room_pass(recipient, expired["code"])
    assert error.value.status_code == 404
    repo.purge_expired()
    with psycopg.connect(url) as db:
        assert db.execute("SELECT 1 FROM family_room_passes WHERE pass_id=%s", (expired["pass_id"],)).fetchone() is None


def test_focused_invite_grants_only_the_approved_memory(content_data):
    repo, people, _, profile = content_data
    owner, before, claimant, new_member = people[:4]
    fid = repo.snapshot(owner)["family"]["family_id"]
    memory, another = uuid4(), uuid4()
    repo.publish_content(owner, profile, memory, story(fid).model_copy(update={"audience_user_ids": []}))
    repo.publish_content(owner, profile, another, story(fid))
    share = repo.content_item(owner, profile, memory, 1)["share_id"]
    invite = repo.invite(owner, share)
    repo.claim(claimant, invite["code"], "Guest")
    with pytest.raises(HTTPException) as error:
        repo.content_item(claimant, profile, memory, None)
    assert error.value.status_code == 404
    repo.resolve_invitation(owner, invite["invitation_id"], True)
    assert repo.snapshot(claimant)["family"]["entry"] == {"profile_id": profile, "memory_id": memory, "share_id": share}
    assert [row["memory_id"] for row in repo.library(claimant)["items"]] == [memory]
    assert [row["memory_id"] for row in repo.library(before)["items"]] == [another]
    invite = repo.invite(owner, share)
    unused = repo.invite(owner, share)
    repo.claim(new_member, invite["code"], "Guest")
    repo.withdraw_content(owner, profile, memory, 2)
    with pytest.raises(HTTPException) as error:
        repo.resolve_invitation(owner, invite["invitation_id"], True)
    assert error.value.status_code == 409
    with pytest.raises(HTTPException) as error:
        repo.claim(new_member, unused["code"], "Guest")
    assert error.value.status_code == 404
    assert repo.snapshot(new_member)["pending_family_name"] is None
    assert repo.snapshot(owner)["family"]["invitations"] == []
    assert repo.snapshot(claimant)["family"]["entry"] is None


def test_contribution_does_not_grant_original_access_or_survive_republication(content_data):
    repo, people, url, profile = content_data
    owner, member = people[:2]
    uid = member.user.user_id
    fid = repo.snapshot(owner)["family"]["family_id"]
    memory = uuid4()
    repo.publish_content(owner, profile, memory, story(fid))
    share = repo.content_item(owner, profile, memory, 1)["share_id"]
    body = MemoryContribution(share_id=share, expected_revision=0, text="My perspective")
    with pytest.raises(HTTPException) as error:
        repo.update_contribution(member, profile, memory, body)
    assert error.value.status_code == 403
    repo.set_space_contributor(owner, profile, uid, fid, True)
    assert repo.space_contributors(owner, profile)["member_ids"] == [uid]
    assert repo.update_contribution(member, profile, memory, body)["items"][0]["revision"] == 1
    assert repo.update_contribution(member, profile, memory, body)["items"][0]["revision"] == 1
    assert repo.contributions(owner, profile, memory)["items"][0]["text"] == "My perspective"
    assert repo.content_item(owner, profile, memory, 1)["payload"]["text"] == "A shared afternoon"
    with psycopg.connect(url) as db:
        assert db.execute("SELECT COUNT(*) FROM profile_memberships WHERE user_id=%s", (uid,)).fetchone()[0] == 0
    repo.set_space_contributor(owner, profile, uid, fid, False)
    assert not repo.contributions(member, profile, memory)["can_contribute"]
    with pytest.raises(HTTPException):
        repo.update_contribution(member, profile, memory, body.model_copy(update={"expected_revision": 1, "text": "No"}))
    repo.update_contribution(member, profile, memory, body.model_copy(update={"expected_revision": 1, "text": None}))
    assert repo.contributions(owner, profile, memory)["items"] == []
    repo.withdraw_content(owner, profile, memory, 1)
    repo.publish_content(owner, profile, memory, story(fid, 2))
    assert repo.contributions(member, profile, memory)["items"] == []
    with pytest.raises(HTTPException) as error:
        repo.update_contribution(member, profile, memory, body)
    assert error.value.status_code == 409


def test_excluded_story_can_be_shared_without_provider_index_or_consent(content_data):
    repo, people, url, profile = content_data
    memory = uuid4()
    fid = repo.snapshot(people[0])["family"]["family_id"]
    with psycopg.connect(url) as db:
        db.execute("INSERT INTO memory_usage_decisions(profile_id,memory_id,included,revision) VALUES (%s,%s,FALSE,1)",
                   (profile,str(memory)))
    assert repo.publish_content(people[0], profile, memory, story(fid)) == {"revision": 1}
    visible = repo.library(people[1])["items"]
    assert len(visible) == 1 and visible[0]["payload"]["text"] == "A shared afternoon"
    with psycopg.connect(url) as db:
        assert db.execute("SELECT count(*) FROM memory_embeddings WHERE profile_id=%s", (str(profile),)).fetchone()[0] == 0
        assert not db.execute("SELECT included FROM memory_usage_decisions WHERE profile_id=%s AND memory_id=%s",
                              (profile,str(memory))).fetchone()[0]
        assert db.execute("SELECT count(*) FROM profile_memberships WHERE user_id=%s", (people[1].user.user_id,)).fetchone()[0] == 0


def test_family_publication_conflicts_retry_withdrawal_and_departure(content_data):
    repo, people, _, profile = content_data
    owner, member, stranger = people[:3]
    memory = uuid4()
    fid = repo.snapshot(owner)["family"]["family_id"]
    repo.publish_content(owner, profile, memory, story(fid))
    assert repo.publish_content(owner, profile, memory, story(fid)) == {"revision": 1}
    assert repo.content_item(member, profile, memory, 1)["payload"]["text"] == "A shared afternoon"
    for actor in [member, stranger]:
        with pytest.raises(HTTPException):
            repo.publish_content(actor, profile, memory, story(fid, 1))
        with pytest.raises(HTTPException):
            repo.withdraw_content(actor, profile, memory, 1)
    assert repo.publish_content(owner, profile, memory, story(fid, 1, "Updated")) == {"revision": 2}
    with pytest.raises(HTTPException) as error:
        repo.publish_content(owner, profile, memory, story(fid, 1, "Stale"))
    assert error.value.status_code == 409
    repo.withdraw_content(owner, profile, memory, 2)
    with pytest.raises(HTTPException):
        repo.content_item(member, profile, memory, 2)
    assert repo.withdraw_content(owner, profile, memory, 2) == {"revision": 3}
    assert repo.library(member)["items"] == []
    assert repo.library(owner)["items"][0]["payload"] is None
    with pytest.raises(HTTPException):
        repo.publish_content(owner, profile, memory, story(fid))
    repo.publish_content(owner, profile, memory, story(fid, 3))
    repo.propose_handover(owner, member.user.user_id)
    repo.resolve_handover(member, repo.snapshot(member)["family"]["handover"]["transfer_id"], True)
    repo.remove(owner, owner.user.user_id)
    assert repo.library(member)["items"] == []


def test_original_deletion_withdraws_family_publication_and_blocks_recreation(content_data):
    repo, people, url, profile = content_data
    memory = uuid4()
    fid = repo.snapshot(people[0])["family"]["family_id"]
    repo.publish_content(people[0], profile, memory, story(fid))
    with psycopg.connect(url) as db:
        db.execute("INSERT INTO memory_deletion_tombstones(profile_id,memory_id) VALUES (%s,%s)", (profile,str(memory)))
    assert repo.library(people[1])["items"] == []
    with pytest.raises(HTTPException) as error:
        repo.publish_content(people[0], profile, memory, story(fid, 2))
    assert error.value.status_code == 409


def test_family_content_rejects_implicit_training_fields_and_invalid_media():
    with pytest.raises(ValidationError):
        FamilyContent(**{**story(uuid4()).model_dump(), "confirmed_address": "Honey"})
    with pytest.raises(ValidationError):
        FamilyContent(profile_name="Person", title="Photo", kind="photo", expected_revision=0)


def test_family_content_is_pinned_to_the_reviewed_recipients(content_data):
    repo, people, _, profile = content_data
    with pytest.raises(HTTPException) as error:
        repo.publish_content(people[0], profile, uuid4(), story(uuid4()))
    assert error.value.status_code == 409
    assert repo.library(people[1])["items"] == []


def test_concurrent_family_edits_do_not_overwrite_each_other(content_data):
    repo, people, _, profile = content_data
    owner = people[0]
    fid = repo.snapshot(owner)["family"]["family_id"]
    memory = uuid4()
    repo.publish_content(owner, profile, memory, story(fid))
    def update(text):
        try:
            return repo.publish_content(owner, profile, memory, story(fid, 1, text))["revision"]
        except HTTPException as error:
            return error.status_code
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(update, ["One", "Two"])) == [2, 409]


def test_family_library_paginates_without_silently_dropping_items(content_data):
    repo, people, _, profile = content_data
    fid = repo.snapshot(people[0])["family"]["family_id"]
    for _ in range(51):
        repo.publish_content(people[0], profile, uuid4(), story(fid))
    first = repo.library(people[1])
    second = repo.library(people[1], first["next_profile_id"], first["next_memory_id"])
    assert len(first["items"]) == 50 and len(second["items"]) == 1
    assert second["next_memory_id"] is None
    assert len({item["memory_id"] for item in first["items"] + second["items"]}) == 51


@pytest.mark.parametrize("action", ["close", "revoke"])
def test_closure_or_profile_revocation_erases_shared_payload(content_data, action):
    repo, people, url, profile = content_data
    fid = repo.snapshot(people[0])["family"]["family_id"]
    memory = uuid4()
    repo.publish_content(people[0], profile, memory, story(fid))
    if action == "close":
        repo.close(people[0])
    else:
        with psycopg.connect(url) as db:
            db.execute("UPDATE profile_memberships SET status='revoked' WHERE profile_id=%s", (profile,))
        assert repo.library(people[1])["items"] == []
    with psycopg.connect(url) as db:
        assert db.execute("SELECT payload,family_id FROM family_content WHERE profile_id=%s AND memory_id=%s",
                          (profile,memory)).fetchone() == (None,None)


def test_family_media_reuses_gallery_storage_and_checks_each_download(content_data, monkeypatch, tmp_path):
    from app.services.avatar_media_storage_service import AvatarMediaStorageService
    repo, people, _, profile = content_data
    fid = repo.snapshot(people[0])["family"]["family_id"]
    memory, asset = uuid4(), uuid4()
    path = tmp_path / "photo.jpg"
    path.write_bytes(b"fixture")
    metadata = SimpleNamespace(profile_id=str(profile), asset_type="memory_image", storage_path=str(path))
    monkeypatch.setattr(AvatarMediaStorageService, "get_metadata", lambda self, _: metadata)
    body = FamilyContent(family_id=fid, profile_name="Person", title="Photo", kind="photo", asset_id=asset, expected_revision=0)
    metadata.asset_type = "image"
    with pytest.raises(HTTPException):
        repo.publish_content(people[0], profile, memory, body)
    metadata.asset_type = "memory_image"
    repo.publish_content(people[0], profile, memory, body)
    assert repo.content_media(people[1], profile, memory, 1) is metadata
    with pytest.raises(HTTPException):
        repo.content_media(people[1], profile, memory, 2)
    with pytest.raises(HTTPException):
        repo.content_media(people[2], profile, memory, 1)
    repo.withdraw_content(people[0], profile, memory, 1)
    with pytest.raises(HTTPException):
        repo.content_media(people[1], profile, memory, 1)


def test_family_editing_requires_author_opt_in_and_never_grants_profile_access(content_data):
    repo, people, url, profile = content_data
    owner, member, stranger = people[:3]
    fid = repo.snapshot(owner)["family"]["family_id"]
    memory = uuid4()
    repo.publish_content(owner, profile, memory, story(fid))
    draft = FamilyContentEdit(family_id=fid, expected_revision=1, title="Our story", text="Together")
    with pytest.raises(HTTPException) as error:
        repo.edit_content(member, profile, memory, draft)
    assert error.value.status_code == 403
    permission = FamilyCollaborationUpdate(family_id=fid, expected_revision=1, allows_family_edits=True)
    with pytest.raises(HTTPException):
        repo.update_collaboration(member, profile, memory, permission)
    updated = repo.update_collaboration(owner, profile, memory, permission)
    assert updated["revision"] == 2 and updated["allows_family_edits"]
    draft = draft.model_copy(update={"expected_revision": 2})
    with pytest.raises(HTTPException):
        repo.edit_content(stranger, profile, memory, draft)
    updated = repo.edit_content(member, profile, memory, draft)
    assert updated["revision"] == 3 and updated["payload"]["text"] == "Together"
    assert updated["last_editor_id"] == member.user.user_id
    assert updated["author_id"] == owner.user.user_id
    assert updated["payload"]["profile_name"] == "Person"
    with pytest.raises(HTTPException) as error:
        repo.edit_content(owner, profile, memory, draft.model_copy(update={"text": "Stale"}))
    assert error.value.status_code == 409
    with psycopg.connect(url) as db:
        assert db.execute("SELECT count(*) FROM profile_memberships WHERE user_id=%s", (member.user.user_id,)).fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM memory_embeddings WHERE profile_id=%s", (str(profile),)).fetchone()[0] == 0


def test_family_edit_permission_revocation_and_republication_reset(content_data):
    repo, people, _, profile = content_data
    owner, member = people[:2]
    fid = repo.snapshot(owner)["family"]["family_id"]
    memory = uuid4()
    repo.publish_content(owner, profile, memory, story(fid))
    repo.update_collaboration(owner, profile, memory,
        FamilyCollaborationUpdate(family_id=fid, expected_revision=1, allows_family_edits=True))
    repo.update_collaboration(owner, profile, memory,
        FamilyCollaborationUpdate(family_id=fid, expected_revision=2, allows_family_edits=False))
    with pytest.raises(HTTPException):
        repo.edit_content(member, profile, memory,
            FamilyContentEdit(family_id=fid, expected_revision=3, title="No", text="No"))
    repo.update_collaboration(owner, profile, memory,
        FamilyCollaborationUpdate(family_id=fid, expected_revision=3, allows_family_edits=True))
    repo.withdraw_content(owner, profile, memory, 4)
    repo.publish_content(owner, profile, memory, story(fid, 5))
    assert not repo.content_item(owner, profile, memory, None)["allows_family_edits"]


def test_family_collaboration_does_not_accept_identity_or_media_replacement():
    with pytest.raises(ValidationError):
        FamilyContentEdit(family_id=uuid4(), expected_revision=1, title="Story", text="Text", author_id=uuid4())
    with pytest.raises(ValidationError):
        FamilyContentEdit(family_id=uuid4(), expected_revision=1, title="Story", text="Text", asset_id=uuid4())


def test_handover_requires_current_nominee_acceptance_and_preserves_family(family_data):
    repo, people, url = family_data
    owner, nominee, other = people[:3]
    repo.create(owner, "Family", "Owner")
    add_member(repo, owner, nominee)
    add_member(repo, owner, other)
    repo.propose_handover(owner, nominee.user.user_id)
    snapshot = repo.snapshot(owner)["family"]
    transfer = snapshot["handover"]["transfer_id"]
    assert snapshot["organizer_id"] == owner.user.user_id
    for outsider in [owner, other]:
        with pytest.raises(HTTPException):
            repo.resolve_handover(outsider, transfer, True)
    repo.resolve_handover(nominee, transfer, True)
    assert repo.snapshot(nominee)["family"]["organizer_id"] == nominee.user.user_id
    assert repo.snapshot(nominee)["family"]["handover"] is None
    with pytest.raises(HTTPException):
        repo.invite(owner)
    repo.remove(owner, owner.user.user_id)
    with psycopg.connect(url) as db:
        db.execute("DELETE FROM users WHERE user_id=%s", (owner.user.user_id,))
    assert len(repo.snapshot(nominee)["family"]["members"]) == 2


def test_stale_removed_or_expired_nominee_cannot_accept(family_data):
    repo, people, url = family_data
    owner, first, second = people[:3]
    repo.create(owner, "Family", "Owner")
    add_member(repo, owner, first)
    add_member(repo, owner, second)
    repo.propose_handover(owner, first.user.user_id)
    stale = repo.snapshot(owner)["family"]["handover"]["transfer_id"]
    repo.propose_handover(owner, second.user.user_id)
    with pytest.raises(HTTPException):
        repo.resolve_handover(first, stale, True)
    repo.remove(second, second.user.user_id)
    assert repo.snapshot(owner)["family"]["handover"] is None
    repo.propose_handover(owner, first.user.user_id)
    expired = repo.snapshot(owner)["family"]["handover"]["transfer_id"]
    with psycopg.connect(url) as db:
        db.execute("UPDATE family_organizer_transfers SET expires_at=NOW()-INTERVAL '1 second' WHERE transfer_id=%s", (expired,))
    with pytest.raises(HTTPException):
        repo.resolve_handover(first, expired, True)
    repo.purge_expired()
    assert repo.snapshot(owner)["family"]["handover"] is None


def test_names_are_scoped_to_current_member_and_organizer(family_data):
    repo, people, _ = family_data
    owner, member = people[:2]
    repo.create(owner, "Old family", "Owner")
    add_member(repo, owner, member)
    with pytest.raises(HTTPException):
        repo.rename_family(member, "Not authorized")
    repo.rename_family(owner, "New family")
    repo.rename_member(member, "My name")
    snapshot = repo.snapshot(owner)["family"]
    assert snapshot["name"] == "New family"
    assert {m["user_id"]: m["display_name"] for m in snapshot["members"]} == {
        owner.user.user_id: "Owner", member.user.user_id: "My name"}


def test_member_cannot_remove_organizer_or_another_member(family_data):
    repo, people, _ = family_data
    owner, first, second = people[:3]
    repo.create(owner, "Family", "Owner")
    for person in [first, second]:
        invitation = repo.invite(owner)
        repo.claim(person, invitation["code"], "Member")
        repo.resolve_invitation(owner, invitation["invitation_id"], True)
    for target in [owner, second]:
        with pytest.raises(HTTPException):
            repo.remove(first, target.user.user_id)
    with pytest.raises(HTTPException):
        repo.close(first)
    assert len(repo.snapshot(owner)["family"]["members"]) == 3
    repo.close(owner)
    assert repo.snapshot(first)["family"] is None


def test_invitation_secret_is_not_persisted_or_returned_in_snapshot(family_data):
    repo, people, url = family_data
    owner = people[0]
    repo.create(owner, "Family", "Owner")
    invitation = repo.invite(owner)
    assert invitation["code"] not in str(repo.snapshot(owner))
    with psycopg.connect(url) as db:
        stored = db.execute("SELECT token_digest FROM family_invitations WHERE invitation_id=%s", (invitation["invitation_id"],)).fetchone()[0]
    assert stored != invitation["code"]
    assert len(stored) == 64


def test_expired_requests_are_purged_without_user_returning(family_data):
    repo, people, url = family_data
    owner, guest = people[:2]
    repo.create(owner, "Family", "Owner")
    expired = repo.invite(owner)
    valid = repo.invite(owner)
    repo.claim(guest, expired["code"], "Guest")
    with psycopg.connect(url) as db:
        db.execute("UPDATE family_invitations SET expires_at=NOW()-INTERVAL '1 second' WHERE invitation_id=%s", (expired["invitation_id"],))
    repo.purge_expired()
    with psycopg.connect(url) as db:
        assert db.execute("SELECT 1 FROM family_invitations WHERE invitation_id=%s", (expired["invitation_id"],)).fetchone() is None
        assert db.execute("SELECT 1 FROM family_invitations WHERE invitation_id=%s", (valid["invitation_id"],)).fetchone() is not None
