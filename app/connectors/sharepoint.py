"""SharePoint and OneDrive connector (files in document libraries and personal drives).

Auth: a Microsoft Entra app registration that signs in with a CERTIFICATE
(SharePoint refuses app-only client secrets). Admin-consented application
permissions:
  Microsoft Graph: Sites.Read.All, Files.Read.All, GroupMember.Read.All, User.Read.All
  SharePoint:      Sites.Read.All  (Sites.FullControl.All if site groups come back unreadable)
Configure CB_SHAREPOINT_TENANT_ID, CB_SHAREPOINT_CLIENT_ID and CB_SHAREPOINT_CERT_FILE
(one PEM file holding the certificate and its private key).

Every file's own permission list is read on every sync and mapped like this:
  a person                          -> that person (email looked up from their Microsoft account)
  a Microsoft 365 / security group  -> its members, nested groups included
  a SharePoint site group           -> the people and groups inside it (Owners, Members, Visitors ...)
  "Everyone (except external users)"-> everyone
  sharing link for specific people  -> those people
  sharing link for the organization
  or for anyone                     -> nobody extra, unless CB_SHAREPOINT_LINK_SHARED_AS_EVERYONE=1
  expired grants, unknown principals, anything unreadable -> nobody
A file whose permissions cannot be read is skipped.

OneDrive (CB_SHAREPOINT_ONEDRIVE): "shared" (default) indexes only files their owner
has shared with someone else; "all" also indexes private files (visible to their owner
only); "off" leaves personal drives alone. Site pages, lists and the recycle bin are
not indexed.
"""
from __future__ import annotations

import base64
import hashlib
import re
import time
import uuid
from datetime import datetime, timezone
from typing import Iterator
from urllib.parse import urlsplit

import httpx
import jwt

from ..config import settings
from . import extract
from .base import ExternalDoc, SkipDocument, SyncStats
from .confluence import storage_to_text

NAME = "sharepoint"
GRAPH = "https://graph.microsoft.com/v1.0"
READ_ROLES = {"read", "write", "owner"}
BY_EXTENSION = {
    "pdf": extract.PDF, "docx": extract.DOCX, "xlsx": extract.XLSX, "pptx": extract.PPTX,
    "txt": "text/plain", "md": "text/markdown", "csv": "text/csv", "html": "text/html", "htm": "text/html", "json": "application/json",
    "doc": "application/msword", "xls": "application/vnd.ms-excel", "ppt": "application/vnd.ms-powerpoint",
}
TEXT = {"text/plain", "text/markdown", "text/csv", "text/html", "application/json"}
_KEY_BLOCK = re.compile(rb"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S)
_CERT_BLOCK = re.compile(rb"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----", re.S)
_GUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"


def client_assertion(pem: bytes, tenant: str, client_id: str, now: float | None = None) -> str:
    """The signed JWT Entra accepts in place of a client secret."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes

    key, cert = _KEY_BLOCK.search(pem), _CERT_BLOCK.search(pem)
    if not key or not cert:
        raise ValueError("CB_SHAREPOINT_CERT_FILE must be a PEM file containing both the certificate and its private key")
    thumbprint = x509.load_pem_x509_certificate(cert.group(0)).fingerprint(hashes.SHA1())
    now = int(now or time.time())
    return jwt.encode(
        {"aud": f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token", "iss": client_id, "sub": client_id,
         "jti": str(uuid.uuid4()), "nbf": now - 60, "exp": now + 600},
        key.group(0), algorithm="RS256",
        headers={"x5t": base64.urlsafe_b64encode(thumbprint).rstrip(b"=").decode()},
    )


class SharePointAPI:
    """Thin wrapper over Microsoft Graph plus the one SharePoint REST call Graph has no equivalent for."""

    def __init__(self, tenant: str, client_id: str, cert_file: str):
        self._tenant, self._client_id = tenant, client_id
        with open(cert_file, "rb") as f:
            self._pem = f.read()
        self._http = httpx.Client(timeout=60, follow_redirects=True)  # httpx drops Authorization on cross-origin redirects
        self._tokens: dict[str, tuple[str, float]] = {}

    def _auth(self, resource: str = "https://graph.microsoft.com") -> dict:
        token, expires = self._tokens.get(resource, ("", 0.0))
        if time.time() > expires - 120:
            r = self._http.post(
                f"https://login.microsoftonline.com/{self._tenant}/oauth2/v2.0/token",
                data={"grant_type": "client_credentials", "client_id": self._client_id, "scope": f"{resource}/.default",
                      "client_assertion_type": "urn:ietf:params:oauth:client-assertion-type:jwt-bearer",
                      "client_assertion": client_assertion(self._pem, self._tenant, self._client_id)},
            )
            r.raise_for_status()
            data = r.json()
            token, expires = data["access_token"], time.time() + int(data.get("expires_in", 3600))
            self._tokens[resource] = (token, expires)
        return {"Authorization": f"Bearer {token}"}

    def _get(self, url: str, params: dict | None = None, headers: dict | None = None) -> dict:
        for attempt in range(6):
            r = self._http.get(url, params=params, headers={**self._auth(), **(headers or {})})
            if r.status_code in (429, 502, 503, 504) and attempt < 5:
                time.sleep(min(float(r.headers.get("Retry-After", 2**attempt)), 60))
                continue
            r.raise_for_status()
            return r.json()
        raise RuntimeError("unreachable")

    def _paged(self, url: str, params: dict | None = None) -> Iterator[dict]:
        data = self._get(url if url.startswith("http") else GRAPH + url, params)
        while True:
            yield from data.get("value", [])
            nxt = data.get("@odata.nextLink")
            if not nxt:
                return
            data = self._get(nxt)

    def sites(self) -> Iterator[dict]:
        return self._paged("/sites/getAllSites")

    def subsites(self, site_id: str) -> Iterator[dict]:
        return self._paged(f"/sites/{site_id}/sites")

    def drives(self, site_id: str) -> Iterator[dict]:
        return self._paged(f"/sites/{site_id}/drives")

    def users(self) -> Iterator[dict]:
        return self._paged("/users", {"$select": "id,mail,userPrincipalName,accountEnabled,userType", "$top": 999})

    def user_drive(self, user_id: str) -> dict | None:
        try:
            return self._get(f"{GRAPH}/users/{user_id}/drive")
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                return None  # this person has no OneDrive yet
            raise

    def files(self, drive_id: str) -> Iterator[dict]:
        """Every item in the drive, as one flat list."""
        return self._paged(f"/drives/{drive_id}/root/delta")

    def permissions(self, drive_id: str, item_id: str) -> list[dict]:
        return list(self._paged(f"/drives/{drive_id}/items/{item_id}/permissions"))

    def user_email(self, user_id: str) -> str | None:
        try:
            u = self._get(f"{GRAPH}/users/{user_id}", {"$select": "mail,userPrincipalName"})
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                return None
            raise
        return u.get("mail") or u.get("userPrincipalName")

    def group_members(self, group_id: str) -> set[str]:
        rows = self._paged(f"/groups/{group_id}/transitiveMembers/microsoft.graph.user", {"$select": "mail,userPrincipalName", "$top": 999})
        return {(u.get("mail") or u.get("userPrincipalName") or "").lower() for u in rows} - {""}

    def group_owners(self, group_id: str) -> set[str]:
        rows = self._paged(f"/groups/{group_id}/owners/microsoft.graph.user", {"$select": "mail,userPrincipalName"})
        return {(u.get("mail") or u.get("userPrincipalName") or "").lower() for u in rows} - {""}

    def site_group_users(self, site_url: str, principal_id: str) -> list[dict]:
        """Members of a SharePoint site group. Graph cannot list these, so this goes to SharePoint itself."""
        parts = urlsplit(site_url)
        r = self._http.get(
            f"{site_url.rstrip('/')}/_api/web/sitegroups/getbyid({int(principal_id)})/users",
            headers={**self._auth(f"{parts.scheme}://{parts.netloc}"), "Accept": "application/json;odata=nometadata"},
        )
        r.raise_for_status()
        return r.json().get("value", [])

    def read_bytes(self, drive_id: str, item_id: str) -> bytes:
        limit = settings.sharepoint_max_file_mb * 1024 * 1024
        with self._http.stream("GET", f"{GRAPH}/drives/{drive_id}/items/{item_id}/content", headers=self._auth()) as r:
            r.raise_for_status()
            data = bytearray()
            for piece in r.iter_bytes():
                data += piece
                if len(data) > limit:
                    raise SkipDocument(f"larger than the {settings.sharepoint_max_file_mb} MB limit")
        return bytes(data)


class Access:
    """Turns Microsoft's permission entries into Company Brain ACL entries, caching every lookup for the run.

    Anything that cannot be resolved grants nobody."""

    def __init__(self, api, stats: SyncStats, group_table: dict[str, set[str]]):
        self.api, self.stats, self.groups = api, stats, group_table
        self._emails: dict[str, str | None] = {}
        self._site_groups: dict[tuple[str, str], list[tuple[str, str]]] = {}
        self._noted: set[str] = set()

    def _note(self, text: str) -> None:
        if text not in self._noted:
            self._noted.add(text)
            self.stats.note(text)

    def _user(self, user_id: str) -> list[tuple[str, str]]:
        if user_id not in self._emails:
            try:
                self._emails[user_id] = self.api.user_email(user_id)
            except httpx.HTTPError:
                self._emails[user_id] = None
                self._note("Some people could not be looked up in Microsoft Entra; their grants were ignored")
        email = self._emails[user_id]
        return [("email", email.lower())] if email else []

    def _group(self, group_id: str, owners: bool = False) -> list[tuple[str, str]]:
        key = f"sharepoint:{'owners' if owners else 'group'}:{group_id}".lower()
        if key not in self.groups:
            try:
                self.groups[key] = self.api.group_owners(group_id) if owners else self.api.group_members(group_id)
            except httpx.HTTPError:
                self.groups[key] = set()
                self._note(f"Could not read members of Microsoft group {group_id}; files shared only with it stay hidden")
        return [("group", key)]

    def _login(self, login: str, what: str) -> list[tuple[str, str]]:
        """A SharePoint sign-in name (claim) for a person, a directory group or a built-in audience."""
        login = (login or "").strip().lower()
        if "spo-grid-all-users" in login or login == "c:0(.s|true":
            return [("everyone", "")]  # "Everyone except external users" / "Everyone"
        m = re.fullmatch(rf"c:0t\.c\|tenant\|({_GUID})", login)
        if m:
            return self._group(m.group(1))
        m = re.fullmatch(rf"c:0o\.c\|federateddirectoryclaimprovider\|({_GUID})(_o)?", login)
        if m:
            return self._group(m.group(1), owners=bool(m.group(2)))
        m = re.fullmatch(r"i:0#\.f\|membership\|([^|\s]+@[^|\s]+)", login)
        if m:
            return [] if "#ext#" in login else [("email", m.group(1))]
        self._note(f"{what}: unrecognised SharePoint principal {login[:60]!r} ignored")
        return []

    def _site_group(self, site_url: str, principal_id: str, name: str) -> list[tuple[str, str]]:
        key = (site_url.lower(), str(principal_id))
        if key not in self._site_groups:
            acl: list[tuple[str, str]] = []
            try:
                for member in self.api.site_group_users(site_url, principal_id):
                    kind = member.get("PrincipalType")
                    if kind == 1:
                        email = member.get("Email") or member.get("UserPrincipalName")
                        acl += [("email", email.lower())] if email and "#ext#" not in email.lower() else []
                    elif kind == 4:
                        acl += self._login(member.get("LoginName", ""), f"Site group {name}")
            except (httpx.HTTPError, ValueError):
                acl = []
                self._note(f"{site_url}: could not read who is in site group {name!r}; files shared only through it stay hidden")
            self._site_groups[key] = list(dict.fromkeys(acl))
        return self._site_groups[key]

    def _identity(self, ident: dict, site_url: str, title: str) -> list[tuple[str, str]]:
        site_group = ident.get("siteGroup") or {}
        if site_group.get("id"):
            return self._site_group(site_url, site_group["id"], site_group.get("displayName") or site_group["id"])
        if (ident.get("group") or {}).get("id"):
            return self._group(ident["group"]["id"])
        if (ident.get("user") or {}).get("id"):
            return self._user(ident["user"]["id"])
        site_user = ident.get("siteUser") or {}
        if site_user.get("loginName"):
            return self._login(site_user["loginName"], title)
        if ident.get("sharePointGroup"):
            self._note(f"{title}: a SharePoint group grant in a form this connector does not read was ignored")
        return []  # applications, devices, empty entries

    def acl(self, permissions: list[dict], site_url: str, title: str, now: datetime) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        for perm in permissions:
            if not READ_ROLES & {str(r).lower() for r in perm.get("roles") or []}:
                continue
            expires = perm.get("expirationDateTime") or ""
            if expires and not expires.startswith("0001") and expires < now.strftime("%Y-%m-%dT%H:%M:%SZ"):
                continue
            link = perm.get("link")
            if link:
                scope = (link.get("scope") or "").lower()
                if scope in ("organization", "anonymous"):
                    if settings.sharepoint_link_shared_as_everyone:
                        out.append(("everyone", ""))
                    continue
                if scope != "users":
                    continue  # existingAccess adds nobody; unknown scopes add nobody
            identities = list(perm.get("grantedToIdentitiesV2") or perm.get("grantedToIdentities") or [])
            single = perm.get("grantedToV2") or perm.get("grantedTo")
            if single:
                identities.append(single)
            for ident in identities:
                out += self._identity(ident, site_url, title)
        return list(dict.fromkeys(out))


def _mime(item: dict) -> str:
    name = item.get("name") or ""
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    return BY_EXTENSION.get(ext) or ((item.get("file") or {}).get("mimeType") or "").lower()


def _body(api, drive_id: str, item: dict, mime: str) -> str:
    data = api.read_bytes(drive_id, item["id"])
    if mime in extract.SUPPORTED:
        return extract.extract(data, mime)
    text = data.decode("utf-8", errors="replace")
    return storage_to_text(text) if mime == "text/html" else text


def _drive_docs(api, access: Access, stats: SyncStats, drive: dict, site_url: str, label: str, now: datetime,
                owner: str | None = None) -> Iterator[ExternalDoc]:
    """owner is set for a personal OneDrive; in "shared" mode only files that reach someone else are indexed."""
    drive_id = drive["id"]
    limit_mb = settings.sharepoint_max_file_mb
    untyped = 0
    try:
        items = list(api.files(drive_id))
    except httpx.HTTPError:
        stats.note(f"{label}: could not list its files; skipped")
        return
    for item in items:
        if "file" not in item or "deleted" in item:
            continue
        title = item.get("name") or "Untitled"
        where = f"{label} / {title}"
        mime = _mime(item)
        if mime in extract.LEGACY:
            stats.skip(f"{where}: {extract.LEGACY[mime]} is not supported; save it as a current Office file")
            continue
        if mime not in TEXT and mime not in extract.SUPPORTED:
            untyped += 1
            continue
        if int(item.get("size") or 0) > limit_mb * 1024 * 1024:
            stats.skip(f"{where}: larger than the {limit_mb} MB limit")
            continue
        try:
            acl = access.acl(api.permissions(drive_id, item["id"]), site_url, where, now)
        except httpx.HTTPError:
            stats.skip(f"{where}: could not read its sharing settings")
            continue
        if owner and settings.sharepoint_onedrive != "all" and not [a for a in acl if a != ("email", owner)]:
            continue  # private to its owner
        yield ExternalDoc(
            external_id=f"sharepoint:{drive_id}:{item['id']}",
            title=title,
            url=item.get("webUrl", ""),
            acl=acl,
            version=item.get("cTag") or item.get("eTag") or item.get("lastModifiedDateTime", ""),
            load_body=lambda item=item, mime=mime: _body(api, drive_id, item, mime),
            classification=settings.sharepoint_classification,
            updated=str(item.get("lastModifiedDateTime") or ""),
        )
    if untyped:
        stats.note(f"{label}: {untyped} file(s) of types that are not indexed (images, video, archives ...) were left out")


def _all_sites(api, stats: SyncStats) -> Iterator[dict]:
    seen: set[str] = set()
    queue = list(api.sites())
    while queue:
        site = queue.pop(0)
        if site["id"] in seen or site.get("isPersonalSite"):
            continue  # personal sites are OneDrives, handled separately
        seen.add(site["id"])
        yield site
        try:
            queue += list(api.subsites(site["id"]))
        except httpx.HTTPError:
            stats.note(f"Site {site.get('displayName') or site['id']}: could not list its subsites")


def collect(api, stats: SyncStats, group_table: dict[str, set[str]], now: datetime | None = None) -> Iterator[ExternalDoc]:
    now = now or datetime.now(timezone.utc)
    access = Access(api, stats, group_table)
    wanted = settings.sharepoint_sites

    for site in _all_sites(api, stats):
        name, url = site.get("displayName") or site.get("name") or site["id"], (site.get("webUrl") or "").rstrip("/")
        if wanted and name.lower() not in wanted and url.lower() not in wanted and site["id"].lower() not in wanted:
            continue
        try:
            drives = list(api.drives(site["id"]))
        except httpx.HTTPError:
            stats.note(f"Site {name}: could not list its document libraries; site skipped")
            continue
        for drive in drives:
            yield from _drive_docs(api, access, stats, drive, url, f"{name} / {drive.get('name') or 'Documents'}", now)

    if settings.sharepoint_onedrive == "off":
        return
    only = settings.sharepoint_onedrive_users
    for user in api.users():
        email = (user.get("mail") or user.get("userPrincipalName") or "").lower()
        if not email or user.get("accountEnabled") is False or (user.get("userType") or "Member") != "Member":
            continue
        if only and email not in only:
            continue
        try:
            drive = api.user_drive(user["id"])
        except httpx.HTTPError:
            stats.note(f"OneDrive of {email}: could not be opened; skipped")
            continue
        if not drive:
            continue
        site_url = (drive.get("webUrl") or "").rstrip("/").rsplit("/", 1)[0]  # .../personal/<user>/Documents -> the personal site
        yield from _drive_docs(api, access, stats, drive, site_url, f"OneDrive of {email}", now, owner=email)


def configured() -> bool:
    return bool(settings.sharepoint_tenant_id and settings.sharepoint_client_id and settings.sharepoint_cert_file)


def make_api() -> SharePointAPI:
    return SharePointAPI(settings.sharepoint_tenant_id, settings.sharepoint_client_id, settings.sharepoint_cert_file)
