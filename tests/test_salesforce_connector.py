"""Tests for the Salesforce Knowledge connector (TDD step 11).

Salesforce HTTP calls are mocked with respx; no real credentials required.

Design note: SalesforceConnector stores auth credentials (instance_url,
access_token, api_version, etc.) at construction time.  The ``mapping``
parameter in ``upsert_article`` carries only the field-map configuration
(IR field name → Salesforce field API name).  Other ITargetConnector
methods (publish_article, archive_article, etc.) use the stored credentials.
"""
from __future__ import annotations

import asyncio
import json
import httpx
import pytest
import respx

from syndication.connector.interface import ITargetConnector, UpsertResult, ValidationError
from syndication.connector.salesforce.connector import SalesforceConnector
from syndication.ir.types import IRPage, IRTaxonomyValue

SF_INSTANCE = "https://myorg.my.salesforce.com"
API_VER = "65.0"
BASE = f"{SF_INSTANCE}/services/data/v{API_VER}"
ACCESS_TOKEN = "test-access-token-abc"
KAV_TYPE = "Knowledge__kav"
EXT_FIELD = "ExternalId__c"

FIELD_MAP = {
    "title": "Title",
    "short_description": "Summary__c",
    "html_body": "Answer__c",
}

GOOD_MAPPING = {
    "title": "Title",
    "html_body": "Answer__c",
    "short_description": "Summary__c",
}


def _conn() -> SalesforceConnector:
    return SalesforceConnector(
        instance_url=SF_INSTANCE,
        api_version=API_VER,
        access_token=ACCESS_TOKEN,
        knowledge_type=KAV_TYPE,
        external_id_field=EXT_FIELD,
    )


def _oauth_conn() -> SalesforceConnector:
    return SalesforceConnector(
        instance_url=SF_INSTANCE,
        api_version=API_VER,
        client_id="consumer_key_abc",
        client_secret="consumer_secret_xyz",
        knowledge_type=KAV_TYPE,
        external_id_field=EXT_FIELD,
    )


TOKEN_URL = f"{SF_INSTANCE}/services/oauth2/token"
OAUTH_TOKEN = "oauth_token_from_connected_app"


def _mock_token(mock):
    return mock.post(TOKEN_URL).mock(
        return_value=httpx.Response(200, json={"access_token": OAUTH_TOKEN, "instance_url": SF_INSTANCE})
    )


def _make_ir_page(**overrides) -> IRPage:
    base = dict(
        uuid="9e6bc560-0ab7-11ee-b063-0242b23a931f",
        href="help/claims-handling",
        title="Claims Handling",
        short_description="How to handle claims.",
        html_body="<p>Body text</p>",
        content_type="Concept",
        last_modified_ms=1_700_000_000_000,
        last_modified_iso="2023-11-14T22:13:20.000Z",
        source_adapter_id="deploy",
        source_organization_id="org",
        source_deployment_id="dep",
    )
    base.update(overrides)
    return IRPage(**base)


# ── ABC membership ─────────────────────────────────────────────────────────────

class TestABCMembership:
    def test_is_instance_of_interface(self):
        assert isinstance(_conn(), ITargetConnector)

    def test_connector_id(self):
        assert SalesforceConnector.connector_id == "salesforce"


# ── validate_mapping (class method / static helper) ───────────────────────────

class TestValidateMapping:
    async def test_valid_mapping_returns_empty(self):
        conn = _conn()
        errors = await conn.validate_mapping(GOOD_MAPPING)
        assert errors == []

    async def test_empty_mapping_returns_empty(self):
        conn = _conn()
        errors = await conn.validate_mapping({})
        assert errors == []

    async def test_unknown_source_field_returns_error(self):
        conn = _conn()
        mapping = {**GOOD_MAPPING, "sf_instance_url": "https://bogus.salesforce.com"}
        errors = await conn.validate_mapping(mapping)
        assert any(e.field == "sf_instance_url" for e in errors)

    async def test_multiple_unknown_fields_each_produce_error(self):
        conn = _conn()
        mapping = {"bad_field_a": "FieldA__c", "bad_field_b": "FieldB__c"}
        errors = await conn.validate_mapping(mapping)
        fields_with_errors = {e.field for e in errors}
        assert "bad_field_a" in fields_with_errors
        assert "bad_field_b" in fields_with_errors

    async def test_all_valid_source_fields_accepted(self):
        conn = _conn()
        mapping = {
            "title": "Title",
            "short_description": "Summary__c",
            "html_body": "Answer__c",
            "content_type": "Type__c",
            "last_modified_iso": "LastModified__c",
            "section_path": "SectionPath__c",
        }
        errors = await conn.validate_mapping(mapping)
        assert errors == []

    async def test_unimplemented_field_returns_descriptive_error(self):
        conn = _conn()
        for field in ("breadcrumbs", "versions", "chunked_sections"):
            errors = await conn.validate_mapping({field: "SomeField__c"})
            assert len(errors) == 1
            assert errors[0].field == field
            assert "not yet supported" in errors[0].message


# ── _request rate limiting ────────────────────────────────────────────────────

class TestRateLimitRetry:
    _query_url = f"{BASE}/query"

    async def test_retries_on_429_and_succeeds(self):
        conn = _conn()
        call_count = 0

        def _side_effect(request, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return httpx.Response(429, headers={"Retry-After": "0"}, json={})
            return httpx.Response(200, json={"records": []})

        with respx.mock() as mock:
            mock.get(self._query_url).mock(side_effect=_side_effect)
            resp = await conn._request("GET", self._query_url, params={"q": "SELECT Id FROM Foo"})

        assert resp.status_code == 200
        assert call_count == 2

    async def test_raises_after_max_retries_exhausted(self):
        conn = _conn()
        with respx.mock() as mock:
            mock.get(self._query_url).mock(
                return_value=httpx.Response(429, headers={"Retry-After": "0"}, json={})
            )
            with pytest.raises(httpx.HTTPStatusError, match="429"):
                await conn._request("GET", self._query_url, params={"q": "SELECT Id FROM Foo"})

    async def test_uses_retry_after_header(self):
        """Retry-After value is read from the response header."""
        import unittest.mock as mock_lib
        conn = _conn()
        received_waits: list[int] = []

        async def _capture_sleep(secs):
            received_waits.append(secs)

        call_count = 0

        def _side_effect(request, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return httpx.Response(429, headers={"Retry-After": "42"}, json={})
            return httpx.Response(200, json={"records": []})

        with respx.mock() as rmock:
            rmock.get(self._query_url).mock(side_effect=_side_effect)
            with mock_lib.patch("syndication.connector.salesforce.connector.asyncio.sleep", _capture_sleep):
                await conn._request("GET", self._query_url, params={"q": "SELECT Id FROM Foo"})

        assert received_waits == [42]


# ── _ensure_token auth error messaging ────────────────────────────────────────

class TestEnsureTokenAuthError:
    _token_url = f"{SF_INSTANCE}/services/oauth2/token"

    async def test_invalid_client_raises_descriptive_error(self):
        conn = _oauth_conn()
        with respx.mock() as mock:
            mock.post(self._token_url).mock(
                return_value=httpx.Response(
                    400,
                    json={"error": "invalid_client", "error_description": "invalid client credentials"},
                )
            )
            with pytest.raises(httpx.HTTPStatusError) as exc_info:
                await conn._ensure_token()

        msg = str(exc_info.value)
        assert "Salesforce authentication failed" in msg
        assert "invalid client credentials" in msg
        assert "Client ID or Client Secret" in msg
        assert "App Manager" in msg

    async def test_error_without_description_falls_back_to_error_field(self):
        conn = _oauth_conn()
        with respx.mock() as mock:
            mock.post(self._token_url).mock(
                return_value=httpx.Response(401, json={"error": "unauthorized_client"})
            )
            with pytest.raises(httpx.HTTPStatusError) as exc_info:
                await conn._ensure_token()

        assert "unauthorized_client" in str(exc_info.value)


# ── sanitize_html ─────────────────────────────────────────────────────────────

class TestSanitizeHtml:
    async def test_strips_non_whitelisted_tags(self):
        conn = _conn()
        result = await conn.sanitize_html("<div><p>Hello</p></div>")
        assert "<div" not in result
        assert "<p>" in result

    async def test_removes_class_attributes(self):
        conn = _conn()
        result = await conn.sanitize_html('<p class="topic/concept">Text</p>')
        assert "class=" not in result

    async def test_empty_html_returns_empty(self):
        conn = _conn()
        result = await conn.sanitize_html("")
        assert result == ""


# ── upsert_article ────────────────────────────────────────────────────────────

class TestUpsertArticle:
    """upsert_article uses SOQL query-first; no External ID field required."""

    def _query_url(self) -> str:
        return f"{BASE}/query"

    def _sobject_url(self, article_id: str = "") -> str:
        base = f"{BASE}/sobjects/{KAV_TYPE}"
        return f"{base}/{article_id}" if article_id else base

    def _mock_query(self, mock, records: list) -> None:
        mock.get(self._query_url()).mock(
            return_value=httpx.Response(200, json={"records": records})
        )

    # ── create (no existing record) ───────────────────────────────────────────

    KAV_MGMT_URL = f"{BASE}/ui-api/records"

    def _mock_create(self, mock, kav_id="ka01NEW"):
        """Mock the full create flow: SOQL miss, articles POST, KAV PATCH."""
        mock.get(self._query_url()).mock(
            return_value=httpx.Response(200, json={"records": []})
        )
        mock.post(self.KAV_MGMT_URL).mock(
            return_value=httpx.Response(201, json={"id": kav_id, "success": True})
        )
        return mock.patch(self._sobject_url(kav_id)).mock(
            return_value=httpx.Response(204)
        )

    async def test_create_returns_upsert_result(self):
        conn = _conn()
        page = _make_ir_page()
        with respx.mock() as mock:
            self._mock_create(mock)
            result = await conn.upsert_article(page, FIELD_MAP)

        assert isinstance(result, UpsertResult)
        assert result.created is True
        assert result.target_article_id == "ka01NEW"

    async def test_create_stamps_tracking_field_in_payload(self):
        conn = _conn()
        page = _make_ir_page()
        with respx.mock() as mock:
            patch_route = self._mock_create(mock)
            await conn.upsert_article(page, FIELD_MAP)

        payload = json.loads(patch_route.calls.last.request.content)
        assert payload.get(EXT_FIELD) == page.uuid

    async def test_create_sends_mapped_title(self):
        conn = _conn()
        page = _make_ir_page(title="My Article Title")
        with respx.mock() as mock:
            patch_route = self._mock_create(mock)
            await conn.upsert_article(page, FIELD_MAP)

        payload = json.loads(patch_route.calls.last.request.content)
        assert payload.get("Title") == "My Article Title"

    async def test_create_sends_mapped_html_body(self):
        conn = _conn()
        page = _make_ir_page(html_body="<p>Body text</p>")
        with respx.mock() as mock:
            patch_route = self._mock_create(mock)
            await conn.upsert_article(page, FIELD_MAP)

        payload = json.loads(patch_route.calls.last.request.content)
        assert payload.get("Answer__c") == "<p>Body text</p>"

    async def test_create_auto_generates_url_name(self):
        conn = _conn()
        page = _make_ir_page(title="My Article Title")
        with respx.mock() as mock:
            patch_route = self._mock_create(mock)
            await conn.upsert_article(page, FIELD_MAP)

        payload = json.loads(patch_route.calls.last.request.content)
        # Slug includes first 8 chars of UUID to avoid UrlName collisions
        assert payload.get("UrlName") == "my-article-title-9e6bc560"

    # ── update — existing Draft ───────────────────────────────────────────────

    async def test_update_draft_patches_in_place(self):
        conn = _conn()
        page = _make_ir_page()
        with respx.mock() as mock:
            self._mock_query(mock, [{"Id": "ka01DRF", "PublishStatus": "Draft"}])
            patch_route = mock.patch(self._sobject_url("ka01DRF")).mock(
                return_value=httpx.Response(204)
            )
            result = await conn.upsert_article(page, FIELD_MAP)

        assert result.created is False
        assert result.target_article_id == "ka01DRF"
        assert patch_route.called

    async def test_update_draft_sends_mapped_fields(self):
        conn = _conn()
        page = _make_ir_page(title="Updated Title")
        with respx.mock() as mock:
            self._mock_query(mock, [{"Id": "ka01DRF", "PublishStatus": "Draft"}])
            patch_route = mock.patch(self._sobject_url("ka01DRF")).mock(
                return_value=httpx.Response(204)
            )
            await conn.upsert_article(page, FIELD_MAP)

        payload = json.loads(patch_route.calls.last.request.content)
        assert payload.get("Title") == "Updated Title"

    # ── update — existing Online (published) article ───────────────────────────

    async def test_update_online_creates_edit_draft_and_patches_it(self):
        """Online article: create edit draft, then PATCH the draft."""
        conn = _conn()
        page = _make_ir_page(title="New Version Title")
        edit_url = f"{BASE}/knowledgeManagement/articleVersions"
        with respx.mock() as mock:
            self._mock_query(mock, [{"Id": "ka01PUB", "PublishStatus": "Online"}])
            edit_route = mock.post(edit_url).mock(
                return_value=httpx.Response(201, json={"id": "ka01EDT", "success": True})
            )
            patch_route = mock.patch(self._sobject_url("ka01EDT")).mock(
                return_value=httpx.Response(204)
            )
            result = await conn.upsert_article(page, FIELD_MAP)

        assert edit_route.called
        assert json.loads(edit_route.calls.last.request.content)["masterVersionId"] == "ka01PUB"
        assert patch_route.called
        assert json.loads(patch_route.calls.last.request.content).get("Title") == "New Version Title"
        assert result.target_article_id == "ka01EDT"
        assert result.was_online is True
        assert result.update_skipped is False

    async def test_update_online_skips_gracefully_on_405(self):
        """If edit-draft creation returns 405, return update_skipped=True."""
        conn = _conn()
        page = _make_ir_page()
        edit_url = f"{BASE}/knowledgeManagement/articleVersions"
        with respx.mock() as mock:
            self._mock_query(mock, [{"Id": "ka01PUB", "PublishStatus": "Online"}])
            mock.post(edit_url).mock(
                return_value=httpx.Response(405, json=[{"errorCode": "METHOD_NOT_ALLOWED"}])
            )
            result = await conn.upsert_article(page, FIELD_MAP)

        assert result.target_article_id == "ka01PUB"
        assert result.was_online is True
        assert result.update_skipped is True

    # ── auth ─────────────────────────────────────────────────────────────────

    async def test_upsert_sends_bearer_auth(self):
        conn = _conn()
        page = _make_ir_page()
        with respx.mock() as mock:
            query_route = self._mock_create(mock)
            # Grab the SOQL query call (first GET /query call)
            await conn.upsert_article(page, FIELD_MAP)

        # Bearer token should appear on every request — check the PATCH (query_route)
        request = query_route.calls.last.request
        assert f"Bearer {ACCESS_TOKEN}" in request.headers.get("Authorization", "")

    # ── error handling ────────────────────────────────────────────────────────

    async def test_upsert_query_error_raises(self):
        conn = _conn()
        page = _make_ir_page()
        with respx.mock() as mock:
            mock.get(self._query_url()).mock(return_value=httpx.Response(401))
            with pytest.raises(httpx.HTTPStatusError):
                await conn.upsert_article(page, FIELD_MAP)

    async def test_upsert_create_error_raises(self):
        conn = _conn()
        page = _make_ir_page()
        with respx.mock() as mock:
            mock.get(self._query_url()).mock(
                return_value=httpx.Response(200, json={"records": []})
            )
            mock.post(self.KAV_MGMT_URL).mock(
                return_value=httpx.Response(400, json=[{"message": "bad field"}])
            )
            with pytest.raises(httpx.HTTPStatusError):
                await conn.upsert_article(page, FIELD_MAP)

    # ── list field serialization ──────────────────────────────────────────────

    async def test_list_field_joined_with_arrow_delimiter(self):
        """section_path list is serialized as ' > '-delimited string."""
        conn = _conn()
        page = _make_ir_page(section_path=["Getting Started", "Installation"])
        field_map = {**FIELD_MAP, "section_path": "Section_Path__c"}
        with respx.mock() as mock:
            patch_route = self._mock_create(mock)
            await conn.upsert_article(page, field_map)

        payload = json.loads(patch_route.calls.last.request.content)
        assert payload.get("Section_Path__c") == "Getting Started > Installation"

    async def test_empty_list_field_omitted_from_payload(self):
        """An empty section_path must not appear in the PATCH payload."""
        conn = _conn()
        page = _make_ir_page(section_path=[])
        field_map = {**FIELD_MAP, "section_path": "Section_Path__c"}
        with respx.mock() as mock:
            patch_route = self._mock_create(mock)
            await conn.upsert_article(page, field_map)

        payload = json.loads(patch_route.calls.last.request.content)
        assert "Section_Path__c" not in payload

    async def test_non_string_element_list_omitted_from_payload(self):
        """A list whose first element is not a str is skipped silently."""
        conn = _conn()
        # Bypass type enforcement by passing ints in a list[str] field
        page = _make_ir_page(section_path=[1, 2, 3])  # type: ignore[arg-type]
        field_map = {**FIELD_MAP, "section_path": "Section_Path__c"}
        with respx.mock() as mock:
            patch_route = self._mock_create(mock)
            await conn.upsert_article(page, field_map)

        payload = json.loads(patch_route.calls.last.request.content)
        assert "Section_Path__c" not in payload

    async def test_single_element_section_path_not_delimited(self):
        """A one-element path has no ' > ' separator."""
        conn = _conn()
        page = _make_ir_page(section_path=["Getting Started"])
        field_map = {**FIELD_MAP, "section_path": "Section_Path__c"}
        with respx.mock() as mock:
            patch_route = self._mock_create(mock)
            await conn.upsert_article(page, field_map)

        payload = json.loads(patch_route.calls.last.request.content)
        assert payload.get("Section_Path__c") == "Getting Started"


# ── publish_article ───────────────────────────────────────────────────────────

class TestPublishArticle:
    PUB_ACTION_URL = f"{BASE}/actions/standard/publishKnowledgeArticles"

    KAV_ID = "ka01000000001AAA"

    def _pub_mock(self, mock, success=True):
        return mock.post(self.PUB_ACTION_URL).mock(
            return_value=httpx.Response(200, json=[{"isSuccess": success, "outputValues": {self.KAV_ID: "Success" if success else "Invalid ID."}}])
        )

    async def test_publish_makes_post_request(self):
        conn = _conn()
        with respx.mock() as mock:
            route = self._pub_mock(mock)
            await conn.publish_article(self.KAV_ID)
        assert route.called

    async def test_publish_uses_kav_version_id(self):
        conn = _conn()
        with respx.mock() as mock:
            route = self._pub_mock(mock)
            await conn.publish_article(self.KAV_ID)
        body = json.loads(route.calls.last.request.content)
        assert body["inputs"][0]["pubAction"] == "PUBLISH_ARTICLE"
        assert self.KAV_ID in body["inputs"][0]["articleVersionIdList"]

    async def test_publish_sends_bearer_auth(self):
        conn = _conn()
        with respx.mock() as mock:
            route = self._pub_mock(mock)
            await conn.publish_article(self.KAV_ID)
        request = route.calls.last.request
        assert f"Bearer {ACCESS_TOKEN}" in request.headers.get("Authorization", "")

    async def test_publish_raises_on_issuccess_false(self):
        conn = _conn()
        with respx.mock() as mock:
            self._pub_mock(mock, success=False)
            with pytest.raises(httpx.HTTPStatusError):
                await conn.publish_article(self.KAV_ID)


# ── archive_article ───────────────────────────────────────────────────────────

class TestArchiveArticle:
    async def test_archive_draft_makes_delete_request(self):
        conn = _conn()
        art_id = "ka01AAA"
        with respx.mock() as mock:
            mock.get(f"{BASE}/query").mock(return_value=httpx.Response(200, json={
                "records": [{"Id": art_id, "PublishStatus": "Draft", "KnowledgeArticleId": "ka001KA"}]
            }))
            delete_route = mock.delete(f"{BASE}/sobjects/{KAV_TYPE}/{art_id}").mock(
                return_value=httpx.Response(204)
            )
            await conn.archive_article(art_id)

        assert delete_route.called

    async def test_archive_already_absent_is_noop(self):
        conn = _conn()
        with respx.mock() as mock:
            mock.get(f"{BASE}/query").mock(return_value=httpx.Response(200, json={"records": []}))
            await conn.archive_article("ka01GONE")
        # No DELETE should have been attempted — no error means success

    async def test_archive_online_article_calls_action_and_does_not_delete(self):
        """Online articles are moved to Archived via the standard action — NOT deleted."""
        conn = _conn()
        art_id = "ka01PUB"
        # assert_all_called=False because DELETE must NOT be called (we assert it below)
        with respx.mock(assert_all_called=False) as mock:
            mock.get(f"{BASE}/query").mock(return_value=httpx.Response(200, json={
                "records": [{"Id": art_id, "PublishStatus": "Online", "KnowledgeArticleId": "ka001KA"}]
            }))
            archive_route = mock.post(
                "https://myorg.my.salesforce.com/services/data/v65.0/actions/standard/archiveKnowledgeArticles"
            ).mock(return_value=httpx.Response(200, json=[{"isSuccess": True}]))
            delete_route = mock.delete(f"{BASE}/sobjects/{KAV_TYPE}/{art_id}").mock(
                return_value=httpx.Response(204)
            )

            await conn.archive_article(art_id)

        assert archive_route.called
        import json as _json
        # Must use the inputs envelope with articleVersionIdList (KAV ID, not KA ID)
        assert _json.loads(archive_route.calls[0].request.content) == {
            "inputs": [{"articleVersionIdList": [art_id]}]
        }
        assert not delete_route.called  # must NOT delete — leave for SF admin

    async def test_archive_online_article_raises_on_action_failure(self):
        """A failed archiveKnowledgeArticles action raises HTTPStatusError."""
        conn = _conn()
        art_id = "ka01PUB"
        with respx.mock() as mock:
            mock.get(f"{BASE}/query").mock(return_value=httpx.Response(200, json={
                "records": [{"Id": art_id, "PublishStatus": "Online", "KnowledgeArticleId": "ka001KA"}]
            }))
            mock.post(
                "https://myorg.my.salesforce.com/services/data/v65.0/actions/standard/archiveKnowledgeArticles"
            ).mock(return_value=httpx.Response(200, json=[{"isSuccess": False, "outputValues": {"errors": ["INSUFFICIENT_ACCESS"]}}]))

            import pytest as _pytest
            with _pytest.raises(httpx.HTTPStatusError, match="archiveKnowledgeArticles failed"):
                await conn.archive_article(art_id)


# ── upload_binary ─────────────────────────────────────────────────────────────

class TestUploadBinary:
    async def test_upload_returns_string_url(self):
        conn = _conn()
        with respx.mock() as mock:
            # First GET: dedup check returns empty (no existing document)
            # Second GET: fetch ContentDocumentId after upload
            mock.get(f"{BASE}/query").mock(side_effect=[
                httpx.Response(200, json={"records": []}),
                httpx.Response(200, json={"records": [{"ContentDocumentId": "069bbb"}]}),
            ])
            mock.post(f"{BASE}/sobjects/ContentVersion").mock(
                return_value=httpx.Response(
                    201, json={"id": "068aaa", "success": True}
                )
            )
            url = await conn.upload_binary(
                uuid="img-uuid-001",
                content=b"\x89PNG",
                mime_type="image/png",
                filename="diagram.png",
            )

        assert isinstance(url, str)
        assert len(url) > 0

    async def test_upload_sends_bearer_auth(self):
        conn = _conn()
        with respx.mock() as mock:
            # First GET: dedup check returns empty; Second GET: fetch doc id
            mock.get(f"{BASE}/query").mock(side_effect=[
                httpx.Response(200, json={"records": []}),
                httpx.Response(200, json={"records": [{"ContentDocumentId": "069bbb"}]}),
            ])
            route = mock.post(f"{BASE}/sobjects/ContentVersion").mock(
                return_value=httpx.Response(
                    201, json={"id": "068aaa", "success": True}
                )
            )
            await conn.upload_binary("uuid", b"data", "image/png", "f.png")

        request = route.calls.last.request
        assert f"Bearer {ACCESS_TOKEN}" in request.headers.get("Authorization", "")


# ── rewrite_links ─────────────────────────────────────────────────────────────

class TestRewriteLinks:
    async def test_rewrites_href_in_anchor(self):
        conn = _conn()
        html = '<p>See <a href="/old-path">this</a></p>'
        link_map = {"/old-path": "https://sf.example.com/articles/new-article"}
        result = await conn.rewrite_links(html, link_map)
        assert "https://sf.example.com/articles/new-article" in result
        assert "/old-path" not in result

    async def test_unknown_href_left_unchanged(self):
        conn = _conn()
        html = '<a href="/unknown">link</a>'
        result = await conn.rewrite_links(html, link_map={})
        assert "/unknown" in result

    async def test_empty_html_returns_empty(self):
        conn = _conn()
        result = await conn.rewrite_links("", link_map={"a": "b"})
        assert result == ""


# ── deferred_link_fixup ───────────────────────────────────────────────────────

class TestDeferredLinkFixup:
    def _article_url(self, article_id: str) -> str:
        return f"{BASE}/sobjects/{KAV_TYPE}/{article_id}"

    async def test_returns_zero_with_empty_link_map(self):
        conn = _conn()
        n = await conn.deferred_link_fixup("run-1", {})
        assert n == 0

    async def test_returns_non_negative_int(self):
        conn = _conn()
        link_map = {"/path/a": "art-001"}
        with respx.mock() as mock:
            mock.get(self._article_url("art-001")).mock(
                return_value=httpx.Response(200, json={"Answer__c": ""})
            )
            n = await conn.deferred_link_fixup("run-1", link_map, html_body_field="Answer__c")
        assert isinstance(n, int)
        assert n >= 0

    async def test_no_op_when_html_body_field_empty(self):
        conn = _conn()
        link_map = {"/path/a": "art-001"}
        n = await conn.deferred_link_fixup("run-1", link_map, html_body_field="")
        assert n == 0

    async def test_modified_article_increments_count(self):
        conn = _conn()
        link_map = {"/path/a": "art-002"}
        with respx.mock() as mock:
            mock.get(self._article_url("art-002")).mock(
                return_value=httpx.Response(200, json={"Answer__c": '<a href="/path/a">link</a>'})
            )
            mock.patch(self._article_url("art-002")).mock(
                return_value=httpx.Response(204)
            )
            n = await conn.deferred_link_fixup("run-1", link_map, html_body_field="Answer__c")
        assert n == 1

    async def test_unchanged_article_not_patched(self):
        conn = _conn()
        link_map = {"/path/b": "art-003"}
        with respx.mock(assert_all_called=False) as mock:
            mock.get(self._article_url("art-003")).mock(
                return_value=httpx.Response(200, json={"Answer__c": "<p>No links</p>"})
            )
            patch_route = mock.patch(self._article_url("art-003")).mock(
                return_value=httpx.Response(204)
            )
            n = await conn.deferred_link_fixup("run-1", link_map, html_body_field="Answer__c")
        assert n == 0
        assert not patch_route.called
        assert n >= 0


# ── OAuth token acquisition ───────────────────────────────────────────────────

class TestOAuthTokenAcquisition:
    """Connector obtains and caches a token via the username-password OAuth flow."""

    def _mock_full_create(self, mock):
        """Mock SOQL miss + articleVersions create flow for OAuth tests."""
        mock.get(f"{BASE}/query").mock(
            return_value=httpx.Response(200, json={"records": []})
        )
        mock.post(f"{BASE}/ui-api/records").mock(
            return_value=httpx.Response(201, json={"id": "ka01NEW", "success": True})
        )
        mock.patch(f"{BASE}/sobjects/{KAV_TYPE}/ka01NEW").mock(
            return_value=httpx.Response(204)
        )

    async def test_token_acquired_before_api_call(self):
        conn = _oauth_conn()
        with respx.mock() as mock:
            token_route = _mock_token(mock)
            self._mock_full_create(mock)
            await conn.upsert_article(_make_ir_page(), FIELD_MAP)

        assert token_route.called

    async def test_acquired_token_sent_as_bearer(self):
        conn = _oauth_conn()
        with respx.mock() as mock:
            _mock_token(mock)
            mock.get(f"{BASE}/query").mock(
                return_value=httpx.Response(200, json={"records": []})
            )
            mock.post(f"{BASE}/ui-api/records").mock(
                return_value=httpx.Response(201, json={"id": "ka01NEW", "success": True})
            )
            patch_route = mock.patch(f"{BASE}/sobjects/{KAV_TYPE}/ka01NEW").mock(
                return_value=httpx.Response(204)
            )
            await conn.upsert_article(_make_ir_page(), FIELD_MAP)

        auth = patch_route.calls.last.request.headers.get("Authorization", "")
        assert f"Bearer {OAUTH_TOKEN}" in auth

    async def test_token_cached_across_calls(self):
        conn = _oauth_conn()
        with respx.mock() as mock:
            token_route = _mock_token(mock)
            mock.get(f"{BASE}/query").mock(
                return_value=httpx.Response(200, json={"records": []})
            )
            mock.post(f"{BASE}/ui-api/records").mock(
                side_effect=[
                    httpx.Response(201, json={"id": "ka01NEW", "success": True}),
                    httpx.Response(201, json={"id": "ka02NEW", "success": True}),
                ]
            )
            mock.patch(f"{BASE}/sobjects/{KAV_TYPE}/ka01NEW").mock(return_value=httpx.Response(204))
            mock.patch(f"{BASE}/sobjects/{KAV_TYPE}/ka02NEW").mock(return_value=httpx.Response(204))
            await conn.upsert_article(_make_ir_page(), FIELD_MAP)
            await conn.upsert_article(_make_ir_page(), FIELD_MAP)

        assert token_route.call_count == 1

    async def test_token_refreshed_on_401(self):
        conn = _oauth_conn()
        conn._cached_token = "stale-token"
        with respx.mock() as mock:
            token_route = _mock_token(mock)
            # First SOQL returns 401 (stale), retry returns empty → articleVersions create
            mock.get(f"{BASE}/query").mock(side_effect=[
                httpx.Response(401),
                httpx.Response(200, json={"records": []}),
            ])
            mock.post(f"{BASE}/ui-api/records").mock(
                return_value=httpx.Response(201, json={"id": "ka01NEW", "success": True})
            )
            mock.patch(f"{BASE}/sobjects/{KAV_TYPE}/ka01NEW").mock(
                return_value=httpx.Response(204)
            )
            result = await conn.upsert_article(_make_ir_page(), FIELD_MAP)

        assert token_route.called
        assert result.target_article_id == "ka01NEW"


class TestTokenConcurrency:
    async def test_concurrent_cold_start_fetches_one_token(self):
        conn = _oauth_conn()
        with respx.mock() as mock:
            token_route = _mock_token(mock)
            tokens = await asyncio.gather(*[conn._ensure_token() for _ in range(10)])

        assert token_route.call_count == 1
        assert set(tokens) == {OAUTH_TOKEN}


# ── sync_data_categories ──────────────────────────────────────────────────────

class TestSyncDataCategories:
    SEL_OBJ = "Knowledge__DataCategorySelection"

    def _query_url(self) -> str:
        return f"{BASE}/query"

    def _sel_url(self, sel_id: str = "") -> str:
        base = f"{BASE}/sobjects/{self.SEL_OBJ}"
        return f"{base}/{sel_id}" if sel_id else base

    async def test_no_op_when_category_map_empty(self):
        conn = _conn()
        with respx.mock(assert_all_called=False):
            await conn.sync_data_categories("ka01", {"Audiences": []}, {})

    async def test_no_op_when_taxonomy_empty(self):
        conn = _conn()
        with respx.mock(assert_all_called=False):
            await conn.sync_data_categories("ka01", {}, {"Audiences": "Audiences"})

    async def test_queries_existing_selections_by_parent_id(self):
        conn = _conn()
        with respx.mock() as mock:
            route = mock.get(self._query_url()).mock(
                return_value=httpx.Response(200, json={"records": []})
            )
            mock.post(self._sel_url()).mock(return_value=httpx.Response(201, json={"id": "new"}))
            taxonomy = {"Audiences": [IRTaxonomyValue("Agent", "Agent")]}
            await conn.sync_data_categories("ka01XYZ", taxonomy, {"Audiences": "Audiences"})

        assert route.called
        assert "ka01XYZ" in str(route.calls.last.request.url)

    async def test_deletes_each_existing_selection(self):
        # Existing selections have categories not in the desired set → both deleted.
        conn = _conn()
        existing_records = [
            {"Id": "sel-1", "DataCategoryGroupName": "Audiences", "DataCategoryName": "OldCat"},
            {"Id": "sel-2", "DataCategoryGroupName": "Audiences", "DataCategoryName": "AnotherOld"},
        ]
        with respx.mock() as mock:
            mock.get(self._query_url()).mock(
                return_value=httpx.Response(200, json={"records": existing_records})
            )
            del1 = mock.delete(self._sel_url("sel-1")).mock(return_value=httpx.Response(204))
            del2 = mock.delete(self._sel_url("sel-2")).mock(return_value=httpx.Response(204))
            mock.post(self._sel_url()).mock(return_value=httpx.Response(201, json={"id": "new"}))

            taxonomy = {"Audiences": [IRTaxonomyValue("Agent", "Agent")]}
            await conn.sync_data_categories("ka01", taxonomy, {"Audiences": "Audiences"})

        assert del1.called
        assert del2.called

    async def test_skips_already_present_selection(self):
        # Existing selection matches desired → no delete and no re-insert.
        conn = _conn()
        existing_records = [
            {"Id": "sel-existing", "DataCategoryGroupName": "Audiences", "DataCategoryName": "Agent"},
        ]
        with respx.mock(assert_all_called=False) as mock:
            mock.get(self._query_url()).mock(
                return_value=httpx.Response(200, json={"records": existing_records})
            )
            delete_route = mock.delete(self._sel_url("sel-existing")).mock(return_value=httpx.Response(204))
            post_route = mock.post(self._sel_url()).mock(return_value=httpx.Response(201, json={"id": "new"}))

            taxonomy = {"Audiences": [IRTaxonomyValue("Agent", "Agent")]}
            await conn.sync_data_categories("ka01", taxonomy, {"Audiences": "Audiences"})

        assert not delete_route.called
        assert not post_route.called

    async def test_inserts_one_record_per_taxonomy_value(self):
        conn = _conn()
        with respx.mock() as mock:
            mock.get(self._query_url()).mock(return_value=httpx.Response(200, json={"records": []}))
            post_route = mock.post(self._sel_url()).mock(
                return_value=httpx.Response(201, json={"id": "new"})
            )
            taxonomy = {"Audiences": [IRTaxonomyValue("Agent", "Agent")]}
            await conn.sync_data_categories("ka01", taxonomy, {"Audiences": "Audiences"})

        assert post_route.call_count == 1
        body = json.loads(post_route.calls.last.request.content)
        assert body["ParentId"] == "ka01"
        assert body["DataCategoryGroupName"] == "Audiences"
        assert body["DataCategoryName"] == "Agent"

    async def test_maps_deploy_group_name_to_sf_group_name(self):
        conn = _conn()
        with respx.mock() as mock:
            mock.get(self._query_url()).mock(return_value=httpx.Response(200, json={"records": []}))
            post_route = mock.post(self._sel_url()).mock(
                return_value=httpx.Response(201, json={"id": "new"})
            )
            taxonomy = {"Audiences": [IRTaxonomyValue("Agent", "Agent")]}
            await conn.sync_data_categories("ka01", taxonomy, {"Audiences": "SF_Audiences__c"})

        body = json.loads(post_route.calls.last.request.content)
        assert body["DataCategoryGroupName"] == "SF_Audiences__c"

    async def test_inserts_multiple_values_in_one_group(self):
        conn = _conn()
        with respx.mock() as mock:
            mock.get(self._query_url()).mock(return_value=httpx.Response(200, json={"records": []}))
            post_route = mock.post(self._sel_url()).mock(
                return_value=httpx.Response(201, json={"id": "new"})
            )
            taxonomy = {"Products": [
                IRTaxonomyValue("cloud",   "Cloud"),
                IRTaxonomyValue("on-prem", "On-Premise"),
            ]}
            await conn.sync_data_categories("ka01", taxonomy, {"Products": "Products"})

        assert post_route.call_count == 2
        names = {json.loads(c.request.content)["DataCategoryName"] for c in post_route.calls}
        assert names == {"cloud", "on-prem"}

    async def test_groups_absent_from_category_map_are_ignored(self):
        conn = _conn()
        with respx.mock() as mock:
            mock.get(self._query_url()).mock(return_value=httpx.Response(200, json={"records": []}))
            post_route = mock.post(self._sel_url()).mock(
                return_value=httpx.Response(201, json={"id": "new"})
            )
            taxonomy = {
                "Audiences": [IRTaxonomyValue("Agent", "Agent")],
                "Unmapped":  [IRTaxonomyValue("foo",   "Foo")],
            }
            await conn.sync_data_categories("ka01", taxonomy, {"Audiences": "Audiences"})

        assert post_route.call_count == 1
        body = json.loads(post_route.calls.last.request.content)
        assert body["DataCategoryGroupName"] == "Audiences"

    async def test_sends_bearer_auth(self):
        conn = _conn()
        with respx.mock() as mock:
            mock.get(self._query_url()).mock(return_value=httpx.Response(200, json={"records": []}))
            post_route = mock.post(self._sel_url()).mock(
                return_value=httpx.Response(201, json={"id": "new"})
            )
            taxonomy = {"Audiences": [IRTaxonomyValue("Agent", "Agent")]}
            await conn.sync_data_categories("ka01", taxonomy, {"Audiences": "Audiences"})

        assert f"Bearer {ACCESS_TOKEN}" in post_route.calls.last.request.headers.get("Authorization", "")
