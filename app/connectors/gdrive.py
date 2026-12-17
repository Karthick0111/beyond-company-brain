"""Google Drive connector.

Auth: a Google Cloud service account with domain-wide delegation, impersonating
one Workspace account (CB_GDRIVE_IMPERSONATE). It indexes what that account can
see: one shared drive if CB_GDRIVE_DRIVE_ID is set, otherwise everything visible
to it. Read-only scopes:
  https://www.googleapis.com/auth/drive.readonly
  https://www.googleapis.com/auth/admin.directory.group.member.readonly  (to expand Google Groups)

How Drive sharing maps to Company Brain access:
  user  alice@co.com          -> that email
  group eng@co.com            -> members of the group (looked up via the Directory API)
  domain co.com, searchable   -> everyone, if co.com is one of CB_COMPANY_DOMAINS
  domain / anyone "with link" -> nobody extra, unless CB_GDRIVE_LINK_SHARED_AS_EVERYONE=1
  anything else               -> dropped
"""
from __future__ import annotations

import json
import time
from typing import Iterator

import httpx
import jwt

from ..config import settings
from . import extract
from .base import ExternalDoc, SkipDocument, SyncStats

NAME = "gdrive"
SCOPES = [
    "https://www.googleapis.com/auth/drive.readonly",
    "https://www.googleapis.com/auth/admin.directory.group.member.readonly",
]
# Google-native formats are exported as text; plain-text files are downloaded as they are;
# PDF and Office files are downloaded and run through app/connectors/extract.py.
EXPORT_AS = {
    "application/vnd.google-apps.document": "text/plain",
    "application/vnd.google-apps.presentation": "text/plain",
    "application/vnd.google-apps.spreadsheet": "text/csv",
}
DOWNLOADABLE = {"text/plain", "text/markdown", "text/csv", "text/html", "application/json"}


class GoogleDriveAPI:
    """Thin wrapper over the Drive v3 and Admin Directory REST APIs."""

    def __init__(self, service_account_file: str, impersonate: str, drive_id: str = ""):
        with open(service_account_file) as f:
            self._sa = json.load(f)
        self._subject = impersonate
        self._drive_id = drive_id
        self._token = ""
        self._token_expiry = 0.0
        self._http = httpx.Client(timeout=60)

    def _auth(self) -> dict:
        if time.time() > self._token_expiry - 60:
            now = int(time.time())
            assertion = jwt.encode(
                {
                    "iss": self._sa["client_email"],
                    "sub": self._subject,
                    "scope": " ".join(SCOPES),
                    "aud": self._sa["token_uri"],
                    "iat": now,
                    "exp": now + 3600,
                },
                self._sa["private_key"],
                algorithm="RS256",
            )
            r = self._http.post(
                self._sa["token_uri"],
                data={"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": assertion},
            )
            r.raise_for_status()
            data = r.json()
            self._token = data["access_token"]
            self._token_expiry = time.time() + int(data.get("expires_in", 3600))
        return {"Authorization": f"Bearer {self._token}"}

    def _get(self, url: str, params: dict) -> httpx.Response:
        for attempt in range(5):
            r = self._http.get(url, params=params, headers=self._auth())
            if r.status_code in (429, 500, 502, 503) and attempt < 4:
                time.sleep(min(2**attempt, 30))
                continue
            r.raise_for_status()
            return r
        raise RuntimeError("unreachable")

    def _paged(self, url: str, params: dict, key: str) -> Iterator[dict]:
        token = None
        while True:
            data = self._get(url, {**params, **({"pageToken": token} if token else {})}).json()
            yield from data.get(key, [])
            token = data.get("nextPageToken")
            if not token:
                return

    def list_files(self) -> Iterator[dict]:
        params = {
            "q": "trashed = false and mimeType != 'application/vnd.google-apps.folder'",
            "fields": "nextPageToken, files(id, name, mimeType, modifiedTime, webViewLink, size)",
            "pageSize": 200,
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
            "corpora": "drive" if self._drive_id else "allDrives",
        }
        if self._drive_id:
            params["driveId"] = self._drive_id
        return self._paged("https://www.googleapis.com/drive/v3/files", params, "files")

    def list_permissions(self, file_id: str) -> list[dict]:
        return list(
            self._paged(
                f"https://www.googleapis.com/drive/v3/files/{file_id}/permissions",
                {
                    "fields": "nextPageToken, permissions(type, role, emailAddress, domain, allowFileDiscovery, deleted)",
                    "supportsAllDrives": "true",
                    "pageSize": 100,
                },
                "permissions",
            )
        )

    def read_text(self, file: dict) -> str:
        base = f"https://www.googleapis.com/drive/v3/files/{file['id']}"
        if file["mimeType"] in EXPORT_AS:
            return self._get(base + "/export", {"mimeType": EXPORT_AS[file["mimeType"]]}).text
        return self._get(base, {"alt": "media", "supportsAllDrives": "true"}).text

    def read_bytes(self, file: dict) -> bytes:
        """Download a binary file, refusing to buffer more than the configured limit."""
        limit = settings.gdrive_max_file_mb * 1024 * 1024
        url = f"https://www.googleapis.com/drive/v3/files/{file['id']}"
        params = {"alt": "media", "supportsAllDrives": "true"}
        with self._http.stream("GET", url, params=params, headers=self._auth()) as r:
            r.raise_for_status()
            data = bytearray()
            for piece in r.iter_bytes():
                data += piece
                if len(data) > limit:
                    raise SkipDocument(f"larger than the {settings.gdrive_max_file_mb} MB limit")
        return bytes(data)

    def group_members(self, group_email: str) -> set[str]:
        members = self._paged(
            f"https://admin.googleapis.com/admin/directory/v1/groups/{group_email}/members",
            {"includeDerivedMembership": "true", "maxResults": 200, "fields": "nextPageToken, members(email, type)"},
            "members",
        )
        return {m["email"].lower() for m in members if m.get("type") == "USER" and m.get("email")}


def map_permissions(permissions: list[dict], stats: SyncStats, title: str) -> tuple[list[tuple[str, str]], set[str]]:
    """Translate Drive permissions into ACL entries. Returns (acl, groups referenced)."""
    acl: list[tuple[str, str]] = []
    groups: set[str] = set()
    for perm in permissions:
        if perm.get("deleted"):
            continue
        kind = perm.get("type")
        if kind == "user" and perm.get("emailAddress"):
            acl.append(("email", perm["emailAddress"].lower()))
        elif kind == "group" and perm.get("emailAddress"):
            group = perm["emailAddress"].lower()
            acl.append(("group", group))
            groups.add(group)
        elif kind == "domain":
            in_company = str(perm.get("domain", "")).lower() in settings.company_domains
            searchable = perm.get("allowFileDiscovery", False)
            if in_company and (searchable or settings.gdrive_link_shared_as_everyone):
                acl.append(("everyone", ""))
            elif not in_company:
                stats.note(f"{title}: shared with outside domain {perm.get('domain')}; that grant was ignored")
        elif kind == "anyone":
            if settings.gdrive_link_shared_as_everyone:
                acl.append(("everyone", ""))
        else:
            stats.note(f"{title}: unrecognised permission type {kind!r} ignored")
    return acl, groups


def collect(api, stats: SyncStats, groups_seen: set[str]) -> Iterator[ExternalDoc]:
    for f in api.list_files():
        mime, title = f.get("mimeType", ""), f.get("name", "Untitled")
        if mime in extract.LEGACY:
            stats.skip(f"{title}: {extract.LEGACY[mime]} is not supported; save it as a current Office file or Google format")
            continue
        if mime not in EXPORT_AS and mime not in DOWNLOADABLE and mime not in extract.SUPPORTED:
            stats.skip(f"{title}: file type {mime} is not indexed")
            continue
        limit_mb = settings.gdrive_max_file_mb
        if mime in extract.SUPPORTED and int(f.get("size") or 0) > limit_mb * 1024 * 1024:
            stats.skip(f"{title}: larger than the {limit_mb} MB limit")
            continue
        try:
            permissions = api.list_permissions(f["id"])
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in (403, 404):
                # Can't read who has access, so we can't safely index it.
                stats.skip(f"{title}: could not read its sharing settings")
                continue
            raise
        acl, groups = map_permissions(permissions, stats, title)
        groups_seen |= groups
        yield ExternalDoc(
            external_id=f"gdrive:{f['id']}",
            title=title,
            url=f.get("webViewLink", ""),
            acl=acl,
            version=f.get("modifiedTime", ""),
            load_body=(
                (lambda f=f, mime=mime: extract.extract(api.read_bytes(f), mime))
                if mime in extract.SUPPORTED
                else (lambda f=f: api.read_text(f))
            ),
            classification=settings.gdrive_classification,
        )


def resolve_groups(api, groups: set[str], stats: SyncStats) -> dict[str, set[str]]:
    resolved: dict[str, set[str]] = {}
    for group in sorted(groups):
        try:
            resolved[group] = api.group_members(group)
        except httpx.HTTPError:
            resolved[group] = set()  # fail closed: the group grants access to nobody
            stats.note(f"Could not read members of group {group}; documents shared only with it stay hidden")
    return resolved


def configured() -> bool:
    return bool(settings.gdrive_service_account_file and settings.gdrive_impersonate)


def make_api() -> GoogleDriveAPI:
    return GoogleDriveAPI(settings.gdrive_service_account_file, settings.gdrive_impersonate, settings.gdrive_drive_id)
