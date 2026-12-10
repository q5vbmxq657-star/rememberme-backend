# Profile and family access

- One Apple-authenticated account can own several memory spaces. Free includes one,
  Plus includes three, and Family has no space cap. A plan limit is checked before
  presenting the creation form and again inside the ownership-creation transaction.
  Downgrading does not erase existing spaces or gate access to their originals.
- A family supports six independent accounts, including its organizer. Joining does
  not allocate a room, grant profile ownership, or give access to private originals,
  conversations, voice, or avatar training. Family collaboration and StoreKit
  subscription ownership are separate.
- A shared copy has its own identity, revision and explicit recipient set. Legacy
  shares retain their current audience when `050_family_photo_sharing` runs. Members who join
  later are not automatically added. A focused invite requires organizer approval
  and adds the new member to precisely one still-active publication.
- Room owners can grant the contributor role to individual members. That role only
  allows a separately attributed comment on a shared copy the person can already
  open. It never writes to the original, biographical memory, or provider index.
  Withdrawing and sharing again creates a new publication identity.

## Deployment

Rehearse migrations `050_family_photo_sharing` and `051_family_room_passes` on an
isolated copy. Apply them using the normal runner, deploy the family API, and ship
the client. Do not send live Family requests to an old API instance after targeted
shares can be written: the old reader did not check audience. If rollback is
necessary, keep the recipient-aware API paths or temporarily disable family reading
and writing until a compatible API is restored.

Production purchase/restore and a two-device TestFlight pass are separate from
database and simulator verification. No live entitlement, developer account or
payment setting is changed by the migration.

## Invitation links

- STAY shares a Universal Link of the form `https://<app-host>/family/join#<token>`.
  The browser fallback does not receive the fragment in HTTP, expose the family name,
  or accept the invitation. There is no automatic handoff across an App Store install:
  after installation, tap the original link again or paste it in STAY.
- The signed app must include the same host as the production API in Associated
  Domains. The host must serve `/.well-known/apple-app-site-association` as JSON
  with no redirect. Verify the signed app's application identifier against the
  association file, including its application identifier prefix.
- Deploy the website and authenticated preview endpoint before distributing the
  client that shares HTTPS links. Check the browser fallback, then open a link from
  Messages on a real TestFlight device, before and after signing in. Check that the
  request is not sent by opening or previewing the link and that organizer approval
  and revocation work with separate Apple accounts.

## Shared room QR codes

The room owner chooses existing publications and one active member of the same
STAY family. The 15-minute QR code uses `/family/room#<token>` and the same
Universal Link association. The browser does not receive the token fragment.
Opening the code in STAY verifies the named Apple-authenticated account and
grants access to exactly the selected, unchanged publications. It does not create
a family membership, add a new recipient to future publications, or grant access
to the underlying private profile. Owners can cancel unused codes and change
access on individual shared memories after redemption. Retrying a scan never
restores revoked access.

Verify with two signed TestFlight installations: scan from the camera, sign in
when necessary, open a selected memory, and check that another account cannot
redeem the same code. Check cancellation, expiry, member removal, and the
install-and-rescan fallback before publishing.
