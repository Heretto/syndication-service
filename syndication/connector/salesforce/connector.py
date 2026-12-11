"""Salesforce Knowledge ITargetConnector implementation.

Supports the standard Knowledge upsert-then-publish workflow via the
Salesforce REST API.  HTML is sanitised to the Knowledge-approved whitelist
before upload.

Auth credentials are provided at construction time (typically fetched from
hop-core's ``Credential`` model by the connector factory in ``main.py``).
The ``mapping`` parameter in ``upsert_article`` carries only the field-map:
    ``{"title": "Title", "html_body": "Answer__c", ...}``
"""
from __future__ import annotations

import asyncio
import base64
import logging
import re
from typing import Any

log = logging.getLogger(__name__)

import httpx
from lxml import html as lhtml

from syndication.connector.interface import (
    ITargetConnector,
    UpsertResult,
    ValidationError,
)
from syndication.connector.salesforce.sanitizer import sanitize_html as _sanitize
from syndication.ir.types import IRPage

def _slugify(text: str) -> str:
    """Convert *text* to a URL-safe Salesforce UrlName (max 255 chars)."""
    text = re.sub(r"[^\w\s-]", "", text.lower().strip())
    text = re.sub(r"[\s_]+", "-", text)
    text = re.sub(r"-+", "-", text).strip("-")
    return text[:255] or "article"


def _soql_escape(value: str) -> str:
    """Escape a string value for safe interpolation into a SOQL WHERE clause."""
    return value.replace("\\", "\\\\").replace("'", "\\'")


# Salesforce API identifiers: letter-first, letters/digits/underscores, max 80 chars.
_SF_IDENTIFIER_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,79}$")


def _validate_sf_identifier(name: str, label: str) -> None:
    if not _SF_IDENTIFIER_RE.match(name):
        raise ValueError(
            f"Invalid Salesforce {label} {name!r}. "
            "Must be a valid API name (letter-first, letters/digits/underscores only)."
        )


_SF_INSTANCE_RE = re.compile(
    r"^https://[a-zA-Z0-9]([a-zA-Z0-9\-]{0,61}[a-zA-Z0-9])?(\.[a-zA-Z0-9\-]+)*\.salesforce\.com$"
)

_VALID_SOURCE_FIELDS = frozenset({
    "title", "short_description", "html_body",
    "content_type", "last_modified_iso", "section_path", "sort_order",
})

# IR fields that exist on IRPage but are not yet synced to Salesforce.
_UNIMPLEMENTED_SOURCE_FIELDS = frozenset({"breadcrumbs", "versions", "chunked_sections"})

# Salesforce enforces per-org API rate limits. When a 429 is returned, respect
# the Retry-After header; fall back to this delay if the header is absent.
_RATE_LIMIT_FALLBACK_WAIT_SECS = 60
_RATE_LIMIT_MAX_WAIT_SECS = 300   # cap so one retry can't exhaust the sync timeout
_RATE_LIMIT_MAX_RETRIES = 3

# Per-request timeouts: connect quickly, allow up to 90s for large PATCH bodies.
_REQUEST_TIMEOUT = httpx.Timeout(connect=10.0, read=90.0, write=60.0, pool=5.0)


class SalesforceConnector(ITargetConnector):
    """Target connector for Salesforce Knowledge.

    Supports two auth modes:
    - Static token: pass ``access_token`` directly (backward-compat, no refresh).
    - OAuth 2.0 client credentials flow: pass ``client_id`` and ``client_secret``
      from a Salesforce External Client App with Client Credentials Flow enabled.
      The connector acquires and caches the token on first use and retries
      once on 401.
    """

    connector_id = "salesforce"

    def __init__(
        self,
        instance_url: str = "",
        api_version: str = "65.0",
        access_token: str = "",
        client_id: str = "",
        client_secret: str = "",
        knowledge_type: str = "Knowledge__kav",
        external_id_field: str = "Heretto_UUID__c",
    ) -> None:
        _validate_sf_identifier(knowledge_type, "knowledge_type")
        _validate_sf_identifier(external_id_field, "external_id_field")
        if not re.match(r"^\d+\.\d+$", api_version):
            raise ValueError(
                f"Invalid api_version {api_version!r}. "
                "Must be in the form '<major>.<minor>' (e.g. '65.0')."
            )
        instance_url = instance_url.rstrip("/")
        if instance_url and not _SF_INSTANCE_RE.match(instance_url):
            raise ValueError(
                f"instance_url {instance_url!r} does not look like a Salesforce instance URL. "
                "Expected format: https://<org>.my.salesforce.com"
            )
        self._instance_url = instance_url
        self._api_version = api_version
        self._static_token = access_token
        self._client_id = client_id
        self._client_secret = client_secret
        self._kav_type = knowledge_type
        self._ext_field = external_id_field
        self._cached_token: str | None = None
        self._token_lock = asyncio.Lock()

    # ── Internal helpers ──────────────────────────────────────────────────────

    def _base_url(self) -> str:
        return f"{self._instance_url}/services/data/v{self._api_version}"

    async def _ensure_token(self) -> str:
        if self._static_token:
            return self._static_token
        if self._cached_token:
            return self._cached_token
        # Serialise the fetch so concurrent callers (pipeline concurrency > 1)
        # share one token request instead of each issuing their own.
        async with self._token_lock:
            if self._cached_token:
                return self._cached_token
            return await self._fetch_token()

    async def _fetch_token(self) -> str:
        async with httpx.AsyncClient() as client:
            resp = await client.post(
                f"{self._instance_url}/services/oauth2/token",
                data={
                    "grant_type": "client_credentials",
                    "client_id": self._client_id,
                    "client_secret": self._client_secret,
                },
            )
        if not resp.is_success:
            try:
                detail = resp.json().get("error_description") or resp.json().get("error") or resp.text
            except Exception:
                detail = resp.text
            raise httpx.HTTPStatusError(
                f"Salesforce authentication failed ({resp.status_code}): {detail}. "
                f"Your Client ID or Client Secret may have expired or been revoked. "
                f"To resolve: go to Setup → Apps → App Manager in Salesforce, "
                f"locate your Connected App, regenerate the credentials, "
                f"and update this sync's credential settings.",
                request=resp.request,
                response=resp,
            )
        self._cached_token = resp.json()["access_token"]
        return self._cached_token

    async def _request(
        self,
        method: str,
        url: str,
        **kwargs: Any,
    ) -> httpx.Response:
        token = await self._ensure_token()
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        log.info("SF %s %s", method, url)

        for attempt in range(_RATE_LIMIT_MAX_RETRIES + 1):
            async with httpx.AsyncClient(timeout=_REQUEST_TIMEOUT) as client:
                resp = await client.request(method, url, headers=headers, **kwargs)

            if resp.status_code == 401 and not self._static_token:
                # Cached OAuth token expired — clear and retry once
                # Only clear if no concurrent request has already refreshed it.
                if self._cached_token == token:
                    self._cached_token = None
                token = await self._ensure_token()
                headers["Authorization"] = f"Bearer {token}"
                async with httpx.AsyncClient(timeout=_REQUEST_TIMEOUT) as client:
                    resp = await client.request(method, url, headers=headers, **kwargs)

            if resp.status_code == 429 and attempt < _RATE_LIMIT_MAX_RETRIES:
                try:
                    wait = min(
                        int(resp.headers.get("Retry-After", _RATE_LIMIT_FALLBACK_WAIT_SECS)),
                        _RATE_LIMIT_MAX_WAIT_SECS,
                    )
                except (ValueError, TypeError):
                    wait = _RATE_LIMIT_FALLBACK_WAIT_SECS
                log.warning(
                    "SF rate limited (attempt %d/%d). Retrying after %ds.",
                    attempt + 1, _RATE_LIMIT_MAX_RETRIES, wait,
                )
                await asyncio.sleep(wait)
                continue

            break

        if not resp.is_success:
            try:
                body = resp.json()
            except Exception:
                body = resp.text
            raise httpx.HTTPStatusError(
                f"{resp.status_code} {resp.reason_phrase} — {body}",
                request=resp.request,
                response=resp,
            )
        return resp

    # ── ITargetConnector ──────────────────────────────────────────────────────

    async def validate_mapping(self, mapping: dict) -> list[ValidationError]:
        errors: list[ValidationError] = []
        field_keys = set(mapping) - {"category_map"}
        invalid = sorted(field_keys - _VALID_SOURCE_FIELDS)
        for key in invalid:
            if key in _UNIMPLEMENTED_SOURCE_FIELDS:
                errors.append(ValidationError(
                    field=key,
                    message=f"{key!r} is not yet supported as a source field for Salesforce Knowledge.",
                ))
            else:
                errors.append(ValidationError(
                    field=key,
                    message=f"{key!r} is not a valid source field.",
                ))
        return errors

    async def sanitize_html(self, html: str) -> str:
        return _sanitize(html)

    async def upload_binary(
        self,
        uuid: str,
        content: bytes,
        mime_type: str,
        filename: str,
    ) -> str:
        """Upload a binary file as a Salesforce ContentVersion.

        Returns the URL of the associated ContentDocument download endpoint.
        If a ContentDocument with this filename already exists, returns its URL
        without re-uploading.
        """
        base = self._base_url()

        # 1. Check for an existing ContentDocument by filename to avoid duplicates
        check_q = f"SELECT ContentDocumentId FROM ContentVersion WHERE Title = '{_soql_escape(filename)}' LIMIT 1"
        check_resp = await self._request("GET", f"{base}/query", params={"q": check_q})
        existing = check_resp.json().get("records", [])
        if existing:
            doc_id = existing[0]["ContentDocumentId"]
            log.info("Reusing existing ContentDocument %s for %s", doc_id, filename)
            return f"{self._instance_url}/sfc/servlet.shepherd/document/download/{doc_id}"

        # 2. Create ContentVersion
        payload = {
            "Title": filename,
            "PathOnClient": filename,
            "ContentLocation": "S",
            "VersionData": base64.b64encode(content).decode(),
        }
        resp = await self._request("POST", f"{base}/sobjects/ContentVersion", json=payload)
        version_id = resp.json()["id"]

        # 3. Retrieve ContentDocumentId for the version
        query = f"SELECT ContentDocumentId FROM ContentVersion WHERE Id = '{_soql_escape(version_id)}'"
        q_resp = await self._request("GET", f"{base}/query", params={"q": query})
        doc_id = q_resp.json()["records"][0]["ContentDocumentId"]

        return f"{self._instance_url}/sfc/servlet.shepherd/document/download/{doc_id}"

    async def rewrite_links(self, html: str, link_map: dict[str, str]) -> str:
        """Rewrite ``href`` attributes in *html* using *link_map*.

        Links whose href is not in *link_map* are left unchanged.
        """
        if not html or not link_map:
            return html

        doc = lhtml.fromstring(f"<div>{html}</div>")
        for elem in doc.iter("a"):
            href = elem.get("href", "")
            if href in link_map:
                elem.set("href", link_map[href])

        return (doc.text or "") + "".join(
            lhtml.tostring(child, encoding="unicode") for child in doc
        )

    async def upsert_article(self, ir: IRPage, mapping: dict) -> UpsertResult:
        """Upsert a Knowledge article using a SOQL query for idempotency.

        Lightning Knowledge does not support External ID on custom fields, so
        we query by ``self._ext_field`` value instead of using the native
        External ID upsert endpoint.

        Lifecycle handling:
          - No match    → POST a new draft; stamp ``self._ext_field = ir.uuid``.
          - Draft match → PATCH the draft in place.
          - Online match → POST to ``knowledgeManagement/articleVersions`` to
            create an edit draft, then PATCH it; ``publish_article`` will
            promote it back to Online.
        """
        base = self._base_url()
        upsert_warnings: list[str] = []

        # Build field payload from mapping
        payload: dict[str, Any] = {}
        for ir_field, sf_field in mapping.items():
            value = getattr(ir, ir_field, None)
            if value is None:
                continue
            if isinstance(value, list):
                # Serialize string lists (e.g. section_path) as " > " delimited text.
                # Skip empty lists and non-string-element lists.
                if not value or not isinstance(value[0], str):
                    continue
                value = " > ".join(value)
            elif isinstance(value, str) and len(value) > 32000:
                original_len = len(value)
                value = value[:32000]
                upsert_warnings.append(
                    f"Article {ir.uuid!r} ({ir.title!r}): Salesforce field {sf_field!r} "
                    f"was truncated from {original_len:,} to 32,000 characters "
                    f"(Salesforce Rich Text Area limit). "
                    f"Shorten the source article or split it into multiple articles."
                )
            payload[sf_field] = value

        # 1. Query for any existing version by our tracking field
        soql = (
            f"SELECT Id, PublishStatus FROM {self._kav_type} "
            f"WHERE {self._ext_field} = '{_soql_escape(ir.uuid)}' "
            f"AND PublishStatus IN ('Draft', 'Online', 'Archived') "
            f"ORDER BY LastModifiedDate DESC LIMIT 1"
        )
        q_resp = await self._request("GET", f"{base}/query", params={"q": soql})
        records = q_resp.json().get("records", [])

        if records:
            rec = records[0]
            article_id = rec["Id"]
            publish_status = rec.get("PublishStatus", "")
            log.info("SF existing article %s PublishStatus=%r", article_id, publish_status)

            if publish_status in ("Online", "Archived"):
                # Create an edit draft so we can update and re-publish.
                # POST /knowledgeManagement/articleVersions may return 405 in some
                # Lightning Knowledge orgs (dev org API limitation); if so, skip the
                # content update and leave the article untouched.
                try:
                    edit_resp = await self._request(
                        "POST",
                        f"{base}/knowledgeManagement/articleVersions",
                        json={"masterVersionId": article_id},
                    )
                    article_id = edit_resp.json()["id"]
                except httpx.HTTPStatusError as exc:
                    if exc.response.status_code == 405:
                        log.warning(
                            "Cannot create edit draft for %s article %s "
                            "(API limitation — article not updated this run)",
                            publish_status,
                            article_id,
                        )
                        return UpsertResult(
                            target_article_id=article_id,
                            created=False,
                            was_online=publish_status == "Online",
                            update_skipped=True,
                        )
                    raise

            # UrlName must not be sent on updates — it conflicts with existing
            # article slugs (Salesforce enforces uniqueness across all statuses).
            payload.pop("UrlName", None)
            await self._request(
                "PATCH",
                f"{base}/sobjects/{self._kav_type}/{article_id}",
                json=payload,
            )
            return UpsertResult(
                target_article_id=article_id,
                created=False,
                was_online=publish_status == "Online",
                warnings=upsert_warnings,
            )
        else:
            # New article: use the Lightning Experience UI API.
            # sObject POST and Knowledge Management POST endpoints all return 405
            # for Knowledge in Lightning Knowledge orgs. The UI API is the correct
            # programmatic surface for creating new articles.
            base_slug = _slugify(ir.title)
            slug = f"{base_slug}-{ir.uuid[:8]}" if base_slug else ir.uuid.replace("-", "")
            ui_api_url = f"{self._instance_url}/services/data/v{self._api_version}/ui-api/records"
            create_resp = await self._request(
                "POST",
                ui_api_url,
                json={
                    "apiName": self._kav_type,
                    "fields": {
                        "Title": ir.title,
                        "UrlName": slug,
                        "Language": "en_US",
                    },
                },
            )
            kav_id = create_resp.json()["id"]

            # Stamp content and tracking field onto the new draft KAV
            payload[self._ext_field] = ir.uuid
            payload.setdefault("UrlName", slug)
            await self._request(
                "PATCH",
                f"{base}/sobjects/{self._kav_type}/{kav_id}",
                json=payload,
            )
            return UpsertResult(
                target_article_id=kav_id,
                created=True,
                warnings=upsert_warnings,
            )

    async def publish_article(self, target_article_id: str, was_online: bool = False) -> None:
        """Publish a Knowledge article via the Lightning Knowledge standard action.

        articleVersionIdList takes the KAV version Id (ka0... prefix).
        was_online=True uses PUBLISH_ARTICLE_NEW_VERSION for re-publishing an
        article that was already Online when we patched it.
        """
        pub_action = "PUBLISH_ARTICLE_NEW_VERSION" if was_online else "PUBLISH_ARTICLE"
        url = f"{self._instance_url}/services/data/v{self._api_version}/actions/standard/publishKnowledgeArticles"
        resp = await self._request(
            "POST",
            url,
            json={"inputs": [{"articleVersionIdList": [target_article_id], "pubAction": pub_action}]},
        )
        result = resp.json()
        if result and not result[0].get("isSuccess"):
            raise httpx.HTTPStatusError(
                f"publishKnowledgeArticles failed: {result[0].get('outputValues')}",
                request=resp.request,
                response=resp,
            )

    async def sync_data_categories(
        self,
        article_id: str,
        taxonomy: dict,
        category_map: dict[str, str],
    ) -> None:
        """Replace all Knowledge__DataCategorySelection records for *article_id*.

        Queries existing selections, deletes them, then inserts one record per
        taxonomy value for each group listed in *category_map*.
        """
        if not category_map or not taxonomy:
            return

        base = self._base_url()
        sel_obj = "Knowledge__DataCategorySelection"

        # 1. Fetch existing selections (group + category name → record id).
        soql = (
            f"SELECT Id, DataCategoryGroupName, DataCategoryName "
            f"FROM {sel_obj} WHERE ParentId = '{_soql_escape(article_id)}'"
        )
        q_resp = await self._request("GET", f"{base}/query", params={"q": soql})
        existing: dict[tuple[str, str], str] = {
            (r["DataCategoryGroupName"], r["DataCategoryName"]): r["Id"]
            for r in q_resp.json().get("records", [])
        }

        # 2. Compute the desired set from the taxonomy + category_map.
        desired: set[tuple[str, str]] = set()
        for deploy_group, sf_group in category_map.items():
            for tv in taxonomy.get(deploy_group, []):
                desired.add((sf_group, tv.value))

        # 3. Delete only selections that are no longer desired.
        for pair, sel_id in existing.items():
            if pair not in desired:
                await self._request("DELETE", f"{base}/sobjects/{sel_obj}/{sel_id}")

        # 4. Insert only selections that are not already present.
        for sf_group, cat_name in desired:
            if (sf_group, cat_name) not in existing:
                await self._request(
                    "POST",
                    f"{base}/sobjects/{sel_obj}",
                    json={
                        "ParentId": article_id,
                        "DataCategoryGroupName": sf_group,
                        "DataCategoryName": cat_name,
                    },
                )

    async def archive_article(self, target_article_id: str) -> None:
        """Archive or remove a Knowledge article based on its current publish status.

        Online (published) articles are moved to Archived status via the
        standard invocable action — they are NOT deleted.  This is intentional:
        the Salesforce Knowledge admin retains the article and can dispose of it
        on their own schedule.

        Draft KAVs are deleted directly.

        Articles already absent from Salesforce are silently ignored.
        """
        base = self._base_url()

        soql = (
            f"SELECT Id, PublishStatus FROM {self._kav_type} "
            f"WHERE Id = '{_soql_escape(target_article_id)}' LIMIT 1"
        )
        q_resp = await self._request("GET", f"{base}/query", params={"q": soql})
        records = q_resp.json().get("records", [])
        if not records:
            return

        rec = records[0]
        publish_status = rec.get("PublishStatus", "Draft")
        kav_id = rec["Id"]

        if publish_status == "Online":
            # Use the standard invocable action — mirrors publishKnowledgeArticles.
            # Takes the KAV ID (rec["Id"]), not the KA ID, wrapped in the inputs envelope.
            archive_url = (
                f"{self._instance_url}/services/data/v{self._api_version}"
                f"/actions/standard/archiveKnowledgeArticles"
            )
            resp = await self._request(
                "POST",
                archive_url,
                json={"inputs": [{"articleVersionIdList": [kav_id]}]},
            )
            result = resp.json()
            if result and not result[0].get("isSuccess"):
                raise httpx.HTTPStatusError(
                    f"archiveKnowledgeArticles failed: {result[0].get('outputValues')}",
                    request=resp.request,
                    response=resp,
                )
            return  # Article is now Archived in Salesforce — do not delete.

        # Draft (or already Archived): delete the KAV directly.
        await self._request("DELETE", f"{base}/sobjects/{self._kav_type}/{kav_id}")

    async def deferred_link_fixup(
        self,
        run_id: str,
        link_map: dict[str, str],
        html_body_field: str = "",
    ) -> int:
        """Post-batch link rewrite pass.

        For each source_href → article_id pair in *link_map*:
        1. Fetch the current article HTML body from Salesforce.
        2. Rewrite any inter-article links whose href matches a key in link_map.
        3. PATCH the article only if the HTML changed.

        Args:
            link_map:        source_href → target_article_id (keyed by source
                             content path, not UUID).
            html_body_field: Salesforce field that holds the article body
                             (e.g. ``"Answer__c"``). No-op when empty.

        Returns the number of articles actually modified.
        """
        if not link_map or not html_body_field:
            return 0

        base = self._base_url()

        # Build href → target SF article URL for link substitution.
        url_map = {
            source_href: f"{self._instance_url}/articles/{article_id}"
            for source_href, article_id in link_map.items()
        }

        count = 0
        for source_href, article_id in link_map.items():
            resp = await self._request(
                "GET",
                f"{base}/sobjects/{self._kav_type}/{article_id}",
                params={"fields": f"PublishStatus,{html_body_field}"},
            )
            body = resp.json()
            current = body.get(html_body_field, "") or ""
            rewritten = await self.rewrite_links(current, url_map)
            if rewritten == current:
                continue

            publish_status = body.get("PublishStatus", "Draft")
            patch_id = article_id
            was_online = publish_status == "Online"

            if was_online:
                # Salesforce rejects PATCH on Online articles — create an edit
                # draft first, patch it, then re-publish.
                try:
                    edit_resp = await self._request(
                        "POST",
                        f"{base}/knowledgeManagement/articleVersions",
                        json={"masterVersionId": article_id},
                    )
                    patch_id = edit_resp.json()["id"]
                except httpx.HTTPStatusError as exc:
                    if exc.response.status_code == 405:
                        log.warning(
                            "Cannot create edit draft for link fixup on article %s "
                            "(API limitation — links not rewritten this run)",
                            article_id,
                        )
                        continue
                    raise

            await self._request(
                "PATCH",
                f"{base}/sobjects/{self._kav_type}/{patch_id}",
                json={html_body_field: rewritten},
            )
            if was_online:
                await self.publish_article(patch_id, was_online=True)
            count += 1

        return count
