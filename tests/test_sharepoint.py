"""SharePoint and OneDrive: each file is readable only by the people Microsoft says can open it."""
import dataclasses
from datetime import datetime, timedelta, timezone

import jwt
import pytest

from app import config, knowledge
from app.connectors import sharepoint
from app.connectors.base import SyncStats, apply_sync, replace_group_members
from tests.test_connectors import can_find, forbidden

EVERYONE = {"alice", "bob", "carol", "dave", "erin"}
NOW = datetime(2026, 12, 17, 12, tzinfo=timezone.utc)
G_ENG, G_SEC, G_M365 = "11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222", "33333333-3333-3333-3333-333333333333"
SITE = "https://acme.sharepoint.com/sites/eng"


def user(name):
    return {"grantedToV2": {"user": {"id": f"u-{name}", "displayName": name}, "siteUser": {"id": "9", "loginName": f"i:0#.f|membership|{name}@acme.test"}}}


def perm(grant, roles=("read",), **extra):
    return {"id": "p", "roles": list(roles), **grant, **extra}


def link(scope, *names, roles=("read",)):
    return {"id": "l", "roles": list(roles), "link": {"scope": scope, "type": "view"},
            "grantedToIdentitiesV2": [user(n)["grantedToV2"] for n in names]}


def site_group(gid, name):
    return {"grantedToV2": {"siteGroup": {"id": str(gid), "displayName": name, "loginName": name}}}


class FakeSharePoint:
    def __init__(self):
        self.site_list = [{"id": "s1", "displayName": "Engineering", "webUrl": SITE},
                          {"id": "s-hr", "displayName": "HR", "webUrl": "https://acme.sharepoint.com/sites/hr"},
                          {"id": "s-p", "displayName": "Alice", "webUrl": "https://acme-my.sharepoint.com/personal/alice", "isPersonalSite": True}]
        self.drive_defs = {"s1": [{"id": "d1", "name": "Documents"}], "s-hr": [{"id": "d-hr", "name": "Documents"}], "s-sub": [{"id": "d-sub", "name": "Docs"}]}
        self.items = {  # drive -> {item id: (name, text, permissions)}
            "d1": {
                "f-members": ("plan.txt", "quokka-members roadmap", [perm(site_group(5, "Eng Members"), ["write"]), perm(site_group(3, "Eng Owners"), ["owner"])]),
                "f-user": ("notes.md", "quokka-direct note", [perm(user("carol"))]),
                "f-group": ("spec.txt", "quokka-group spec", [perm({"grantedToV2": {"group": {"id": G_SEC, "displayName": "Sec"}}})]),
                "f-all": ("handbook.html", "<p>quokka-everyone <b>handbook</b></p>",
                          [perm({"grantedToV2": {"siteUser": {"id": "7", "loginName": "c:0-.f|rolemanager|spo-grid-all-users/tenant-guid"}}})]),
                "f-link-users": ("deal.txt", "quokka-linkusers deal", [link("users", "erin")]),
                "f-link-org": ("org.txt", "quokka-linkorg memo", [link("organization"), perm(user("alice"), ["owner"])]),
                "f-link-anon": ("anon.txt", "quokka-linkanon memo", [link("anonymous")]),
                "f-expired": ("old.txt", "quokka-expired memo", [perm(user("bob"), expirationDateTime="2026-01-01T00:00:00Z"),
                                                                perm(user("carol"), expirationDateTime="0001-01-01T00:00:00Z")]),
                "f-norole": ("limited.txt", "quokka-norole memo", [perm(user("bob"), roles=[])]),
                "f-denied": ("denied.txt", "quokka-denied memo", "DENIED"),
                "f-visitors": ("visitors.txt", "quokka-visitors memo", [perm(site_group(4, "Eng Visitors"))]),
                "f-odd": ("odd.txt", "quokka-odd memo", [perm({"grantedToV2": {"siteUser": {"loginName": "c:0!.s|windows"}}}),
                                                         perm({"grantedToV2": {"application": {"id": "app"}}})]),
                "f-img": ("photo.png", "x", [perm(user("alice"))]),
                "f-doc": ("legacy.doc", "x", [perm(user("alice"))]),
                "folder": ("Folder", None, []),
                "f-gone": ("gone.txt", "quokka-deleted memo", [perm(user("alice"))]),
            },
            "d-hr": {"f-hr": ("salaries.txt", "quokka-hr salaries", [perm(user("dave"))])},
            "d-sub": {"f-sub": ("sub.txt", "quokka-subsite memo", [perm(user("bob"))])},
            "od-alice": {"f-own": ("diary.txt", "quokka-private diary", [perm(user("alice"), ["owner"])]),
                         "f-shared": ("draft.txt", "quokka-onedrive draft", [perm(user("alice"), ["owner"]), perm(user("bob"))])},
            "od-bob": {"f-bob": ("bob.txt", "quokka-bobdrive memo", [perm(user("bob"), ["owner"]), link("users", "carol")])},
        }
        self.site_groups = {  # (site url, id) -> members as SharePoint REST returns them
            (SITE, 5): [{"PrincipalType": 1, "Email": "Alice@acme.test", "LoginName": "i:0#.f|membership|alice@acme.test"},
                        {"PrincipalType": 4, "LoginName": f"c:0o.c|federateddirectoryclaimprovider|{G_M365}"},
                        {"PrincipalType": 1, "Email": "guest_x.com#EXT#@acme.test"}],
            (SITE, 3): [{"PrincipalType": 4, "LoginName": f"c:0o.c|federateddirectoryclaimprovider|{G_M365}_o"},
                        {"PrincipalType": 4, "LoginName": f"c:0t.c|tenant|{G_ENG}"}],
            (SITE, 4): "DENIED",
        }
        self.members = {G_ENG: {"carol@acme.test"}, G_SEC: {"dave@acme.test", "erin@acme.test"}, G_M365: {"bob@acme.test"}}
        self.owners = {G_M365: {"dave@acme.test"}}
        self.calls = []

    def sites(self):
        return list(self.site_list)

    def subsites(self, sid):
        return [{"id": "s-sub", "displayName": "Eng Sub", "webUrl": SITE + "/sub"}] if sid == "s1" else []

    def drives(self, sid):
        return self.drive_defs.get(sid, [])

    def users(self):
        return [{"id": "u-alice", "mail": "Alice@acme.test", "accountEnabled": True, "userType": "Member"},
                {"id": "u-bob", "mail": None, "userPrincipalName": "bob@acme.test", "accountEnabled": True},
                {"id": "u-nodrive", "mail": "carol@acme.test", "accountEnabled": True},
                {"id": "u-guest", "mail": "guest@x.com", "userType": "Guest"},
                {"id": "u-off", "mail": "erin@acme.test", "accountEnabled": False}]

    def user_drive(self, uid):
        return {"u-alice": {"id": "od-alice", "webUrl": "https://acme-my.sharepoint.com/personal/alice/Documents"},
                "u-bob": {"id": "od-bob", "webUrl": "https://acme-my.sharepoint.com/personal/bob/Documents"}}.get(uid)

    def files(self, did):
        out = []
        for iid, (name, text, _) in self.items[did].items():
            item = {"id": iid, "name": name, "webUrl": f"https://acme.sharepoint.com/f/{iid}", "cTag": f"c:{hash(text)}", "size": 10}
            item.update({"folder": {}} if text is None else {"file": {"mimeType": "application/octet-stream"}})
            if iid == "f-gone":
                item["deleted"] = {}
            out.append(item)
        return out

    def permissions(self, did, iid):
        perms = self.items[did][iid][2]
        if perms == "DENIED":
            raise forbidden()
        return perms

    def user_email(self, uid):
        return {"u-alice": "Alice@acme.test", "u-bob": "bob@acme.test", "u-carol": "carol@acme.test", "u-dave": "dave@acme.test", "u-erin": "erin@acme.test"}.get(uid)

    def group_members(self, gid):
        return self.members[gid]

    def group_owners(self, gid):
        return self.owners[gid]

    def site_group_users(self, site_url, pid):
        self.calls.append((site_url, pid))
        users = self.site_groups[(site_url, int(pid))]
        if users == "DENIED":
            raise forbidden()
        return users

    def read_bytes(self, did, iid):
        return self.items[did][iid][1].encode()


@pytest.fixture()
def sp(conn, monkeypatch):
    api = FakeSharePoint()
    api.configure = lambda **c: monkeypatch.setattr(sharepoint, "settings", dataclasses.replace(config.settings, **c))
    yield api
    for row in conn.execute("SELECT id FROM documents WHERE connector = 'sharepoint'").fetchall():
        knowledge.delete_document(conn, row["id"])
    conn.execute("DELETE FROM external_group_members")
    conn.execute("DELETE FROM connector_skips")
    conn.commit()


def sync(conn, api):
    stats, groups = SyncStats(), {}
    apply_sync(conn, sharepoint.NAME, sharepoint.collect(api, stats, groups, now=NOW), stats)
    replace_group_members(conn, groups)
    return stats


def readers(conn, who, term):
    return {u for u in list(EVERYONE) + ["admin"] if can_find(conn, who, u, term)}


def test_file_permissions_are_mirrored(conn, who, sp):
    stats = sync(conn, sp)
    # Members = Alice + the M365 group (Bob); Owners = the M365 group's owners (Dave) + a security group (Carol)
    assert readers(conn, who, "quokka-members") == {"alice", "bob", "carol", "dave"}
    assert readers(conn, who, "quokka-direct") == {"carol"}
    assert readers(conn, who, "quokka-group") == {"dave", "erin"}
    assert readers(conn, who, "quokka-everyone") == EVERYONE | {"admin"}
    assert readers(conn, who, "quokka-linkusers") == {"erin"}
    assert readers(conn, who, "quokka-linkorg") == {"alice"}          # an organization link adds nobody
    assert readers(conn, who, "quokka-expired") == {"carol"}          # Bob's grant has expired
    assert readers(conn, who, "quokka-hr") == {"dave"}
    assert readers(conn, who, "quokka-subsite") == {"bob"}
    for hidden in ("quokka-linkanon", "quokka-norole", "quokka-denied", "quokka-visitors", "quokka-odd", "quokka-deleted"):
        assert readers(conn, who, hidden) == set(), hidden
    notes = " ".join(stats.notes)
    assert "Eng Visitors" in notes and "legacy.doc" in notes and "denied.txt" in notes and "1 file(s) of types" in notes
    assert sp.calls.count((SITE, "5")) == 1                            # site groups are looked up once per run
    hit = knowledge.search(conn, who("alice"), "quokka-everyone")[0]
    assert hit["title"] == "handbook.html" and hit["connector"] == "sharepoint"
    assert "<p>" not in knowledge.get_document(conn, who("alice"), hit["doc_id"])["body"]


def test_onedrive_modes(conn, who, sp):
    sync(conn, sp)                                                     # default: only files shared with someone else
    assert readers(conn, who, "quokka-onedrive") == {"alice", "bob"}
    assert readers(conn, who, "quokka-bobdrive") == {"bob", "carol"}
    assert readers(conn, who, "quokka-private") == set()
    sp.configure(sharepoint_onedrive="all")
    sync(conn, sp)
    assert readers(conn, who, "quokka-private") == {"alice"}
    sp.configure(sharepoint_onedrive="all", sharepoint_onedrive_users=("bob@acme.test",))
    sync(conn, sp)
    assert readers(conn, who, "quokka-private") == set() and readers(conn, who, "quokka-bobdrive") == {"bob", "carol"}
    sp.configure(sharepoint_onedrive="off")
    sync(conn, sp)
    assert readers(conn, who, "quokka-bobdrive") == set() and readers(conn, who, "quokka-members") == {"alice", "bob", "carol", "dave"}


def test_changes_in_sharepoint_apply_on_resync(conn, who, sp):
    sync(conn, sp)
    sp.members[G_M365] = {"erin@acme.test"}                            # Bob leaves the Microsoft 365 group, Erin joins
    sp.items["d1"]["f-user"] = ("notes.md", "quokka-direct note", [perm(user("dave"))])   # re-shared
    del sp.items["d-hr"]["f-hr"]                                       # deleted
    name, text, _ = sp.items["d1"]["f-link-users"]
    sp.items["d1"]["f-link-users"] = (name, text, "DENIED")           # sharing settings became unreadable
    sync(conn, sp)
    assert readers(conn, who, "quokka-members") == {"alice", "erin", "carol", "dave"}
    assert readers(conn, who, "quokka-direct") == {"dave"}
    assert readers(conn, who, "quokka-hr") == set() and readers(conn, who, "quokka-linkusers") == set()


def test_site_filter_and_link_setting(conn, who, sp):
    sp.configure(sharepoint_sites=("hr",), sharepoint_onedrive="off", sharepoint_link_shared_as_everyone=True)
    sync(conn, sp)
    assert readers(conn, who, "quokka-hr") == {"dave"} and readers(conn, who, "quokka-members") == set()
    sp.configure(sharepoint_sites=(SITE,), sharepoint_onedrive="off", sharepoint_link_shared_as_everyone=True)
    sync(conn, sp)
    assert readers(conn, who, "quokka-linkorg") == EVERYONE | {"admin"} and readers(conn, who, "quokka-hr") == set()


def test_certificate_sign_in_assertion():
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "company-brain-test")])
    start = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(start).not_valid_after(start + timedelta(days=1))
            .sign(key, hashes.SHA256()))
    pem = cert.public_bytes(serialization.Encoding.PEM) + key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    token = sharepoint.client_assertion(pem, "tenant-1", "client-1")
    aud = "https://login.microsoftonline.com/tenant-1/oauth2/v2.0/token"
    claims = jwt.decode(token, key.public_key(), algorithms=["RS256"], audience=aud)
    assert claims["iss"] == claims["sub"] == "client-1" and jwt.get_unverified_header(token)["x5t"]
    with pytest.raises(ValueError):
        sharepoint.client_assertion(cert.public_bytes(serialization.Encoding.PEM), "t", "c")
