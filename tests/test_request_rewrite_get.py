# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Asama Inc.

"""GET requests served through a request-rewrite rule (issue #37).

They must match the rule regardless of the query string, honor ``$select``,
pass through upstream headers, and report normalizer failures.
"""

import json
import logging
from unittest.mock import ANY, MagicMock, call
from urllib.parse import parse_qsl, urlsplit

import pytest
import requests
from redfish.rest.v1 import HttpClient

from normalizers import request_rewrites
from normalizers.request_rewrites import FETCH_ORIGINAL, RequestRewriteRule, RewriteCall
from redpool import metrics
from redpool.proxy import RedfishProxy, ServerMetadata
from redpool.redfish_client import release_rest_response

HPE = ServerMetadata(hostname="bmc", vendor="HPE", model="ProLiant DL380 Gen10")
FAKE = ServerMetadata(hostname="bmc", vendor="Fake", model="Test")


def _response(body, headers=None, status=200):
    r = MagicMock()
    r._http_response = MagicMock()
    r.status = status
    r.dict = body
    r.text = json.dumps(body)
    hdrs = {"content-type": "application/json", **(headers or {})}
    lowered = {k.lower(): v for k, v in hdrs.items()}
    r.getheader = lambda h: lowered.get(h.lower())
    return r


def _hpe_client(seen):
    """A fake HPE BMC: PCIe devices live under Chassis, storage under SmartStorage."""
    client = MagicMock()
    client.base_url = "https://bmc"
    client.get_base_url.return_value = "https://bmc"

    def get(path, args=None, headers=None):
        seen.append(path)
        clean = path.split("?", 1)[0]
        if clean == "/redfish/v1/Systems/1":
            body = {"Links": {"Chassis": [{"@odata.id": "/redfish/v1/Chassis/1"}]}}
        elif clean == "/redfish/v1/Chassis/1/PCIeDevices":
            body = {
                "@odata.id": clean,
                "Name": "PCIe Devices",
                "Members": [{"@odata.id": "/redfish/v1/Chassis/1/PCIeDevices/1"}],
            }
        elif clean == "/redfish/v1/Systems/1/SmartStorage":
            body = {"@odata.id": clean}
        elif clean.startswith("/redfish/v1/Systems/1/Storage"):
            body = {
                "@odata.id": "/redfish/v1/Systems/1/Storage",
                "Name": "NativeStorage",
                "Members": [],
            }
        else:
            body = {"@odata.id": clean, "Name": "Dev1", "Id": "1"}
        return _response(body, {"ETag": 'W/"abc"', "Retry-After": "5"})

    client.get.side_effect = get
    return client


def _get(path, client):
    proxy = RedfishProxy()
    body, _, status, norm, headers = proxy.proxy_request(
        path, method="GET", backend_client=client, server_metadata=HPE
    )
    return body, status, norm, headers


@pytest.mark.parametrize(
    "suffix", ["PCIeDevices", "1/PCIeDevicesSummary", "1/Processors/PCIeDevices"]
)
def test_hpe_pcie_rewrite_ignores_unrelated_system_paths(suffix):
    path = "/redfish/v1/Systems/" + suffix
    assert request_rewrites.get_request_rewrite("HPE", path) is None


@pytest.mark.parametrize("suffix", ["/", "/1/PCIeFunctions/1/"])
def test_hpe_pcie_rewrite_matches_collection_and_children_with_slash(suffix):
    path = "/redfish/v1/Systems/1/PCIeDevices" + suffix
    backend, *_ = request_rewrites.get_request_rewrite("HPE", path)
    assert backend == "/redfish/v1/Chassis/1/PCIeDevices" + suffix


def test_hpe_processor_named_pcie_devices_uses_processor_normalizer():
    path = "/redfish/v1/Systems/1/Processors/PCIeDevices"
    body, status, _, _ = _get(path, _hpe_client([]))
    assert status == 200
    assert body["@odata.type"].startswith("#Processor.")
    assert body["Name"] == "Dev1"


@pytest.mark.parametrize("status", [200, 403, 404, 503])
def test_hpe_unpaged_discovery_releases_each_response_once(status):
    client = _hpe_client([])
    system = _response({"Links": {"Chassis": [{"@odata.id": "/redfish/v1/Chassis/1"}]}})
    cards = _response(
        {"Members": []} if status == 200 else {"error": "unavailable"},
        {"Retry-After": "7"},
        status=status,
    )
    oem = _response({"Members": []}, {"ETag": 'W/"oem"'})
    client.get.side_effect = [system, cards, oem]
    body, code, _, headers = _get("/redfish/v1/Systems/1/PCIeDevices", client)
    system._http_response.raw.release_conn.assert_called_once_with()
    cards._http_response.raw.release_conn.assert_called_once_with()
    if status in (200, 404):
        assert code == 200 and body["Members"] == [] and headers["ETag"] == 'W/"oem"'
        oem._http_response.raw.release_conn.assert_called_once_with()
    else:
        assert code == status and body == cards.dict and headers["Retry-After"] == "7"
        assert client.get.call_count == 2


def test_pcie_auth_retry_repeats_discovery_and_preserves_page(monkeypatch):
    public = "/redfish/v1/Systems/1/PCIeDevices/1/PCIeFunctions"
    backend = "/redfish/v1/Chassis/1/PCIeDevices/1/PCIeFunctions"
    page = "?%24skiptoken=a%2Bb%3D"
    expired = _hpe_client([])
    expired.get.side_effect = None
    expired.get.return_value = _response({"error": {"code": "Expired"}})
    expired.get.return_value.status = 401
    seen = []
    fresh = _hpe_client(seen)
    proxy = RedfishProxy()
    monkeypatch.setattr(proxy, "_drop_client", lambda *_: None)
    monkeypatch.setattr(proxy, "_get_or_create_backend_client", lambda *_: fresh)
    body, _, status, _, headers = proxy.proxy_request(
        public + page + "&$select=Name",
        headers={"X-Auth-Token": "test"},
        backend_client=expired,
        server_metadata=HPE,
    )
    assert status == 200 and headers["ETag"] == 'W/"abc"'
    assert body == {"@odata.id": public, "Name": "Dev1"}
    assert [p for p in seen if "PCIeFunctions" in p] == [backend + page]


@pytest.mark.parametrize("oem", [False, True])
@pytest.mark.parametrize("status", [401, 403, 404, 503, 504])
def test_pcie_function_route_preserves_upstream_failure(oem, status):
    seen = []
    client = _hpe_client(seen)
    serve = client.get.side_effect
    public = "/redfish/v1/Systems/1/PCIeDevices/1/PCIeFunctions"
    chassis = "/redfish/v1/Chassis/1/PCIeDevices"
    backend = "/redfish/v1/Systems/1/PCIDevices" if oem else chassis
    # Only an unpaged 404 may trigger synthetic members or another route.
    page = "%24skiptoken=a%2Bb%3D" if status == 404 else ""
    resource = backend + "/1/PCIeFunctions" + ("?" + page if page else "")
    error = {"error": {"code": "UpstreamFailure"}}

    def get(path):
        if oem and path == chassis:
            return _response({"Members": []})
        if path != resource:
            return serve(path)
        seen.append(path)
        if status == 504:
            raise requests.Timeout()
        response = _response(error, {"Retry-After": "15"})
        response.status = status
        return response

    client.get.side_effect = get
    query = "?$select=Members" + ("&" + page if page else "")
    body, code, norm, headers = _get(public + query, client)
    assert code == status
    assert [p for p in seen if "/PCIeFunctions" in p] == [resource]
    if status == 504:
        assert norm == "error"
    else:
        assert norm == "passthrough"
        assert body == error
        assert headers["Retry-After"] == "15"


def test_select_on_rewritten_collection_matches_unfiltered_document():
    full, _, _, _ = _get("/redfish/v1/Systems/1/PCIeDevices", _hpe_client([]))
    seen: list = []
    body, status, norm, _ = _get(
        "/redfish/v1/Systems/1/PCIeDevices?$select=Name", _hpe_client(seen)
    )
    assert status == 200 and norm == "normalized"
    assert "Members" not in body
    assert body["Name"] == full["Name"]
    assert body["@odata.type"] == full["@odata.type"]
    # The query does not reach the BMC on the rewritten path.
    assert not any("?" in p for p in seen)


def test_query_string_does_not_skip_hpe_smartstorage_rewrite():
    full, _, _, _ = _get("/redfish/v1/Systems/1/Storage", _hpe_client([]))
    seen: list = []
    body, status, _, _ = _get(
        "/redfish/v1/Systems/1/Storage?$select=Members", _hpe_client(seen)
    )
    assert status == 200
    # Served by the HPE SmartStorage rewrite, not by the BMC's native Storage.
    assert any(p.startswith("/redfish/v1/Systems/1/SmartStorage") for p in seen)
    assert not any(p.startswith("/redfish/v1/Systems/1/Storage") for p in seen)
    assert set(body) - {k for k in body if k.startswith("@odata.")} == {"Members"}
    assert body["Members"] == full["Members"]
    assert body["@odata.type"] == full["@odata.type"]


def test_rewritten_get_passes_upstream_headers():
    _, _, _, headers = _get("/redfish/v1/Systems/1/PCIeDevices", _hpe_client([]))
    assert headers.get("ETag") == 'W/"abc"'
    assert headers.get("Retry-After") == "5"


def _fake_rule_proxy(monkeypatch, normalize=None, **options):
    """Proxy whose only rewrite rule maps /redfish/v1/Fake/1 to /redfish/v1/Real/1."""
    seen_paths = []

    def matches(path):
        seen_paths.append(path)
        return path.startswith("/redfish/v1/Fake")

    rule = RequestRewriteRule(
        vendor=FAKE.vendor,
        matches=matches,
        get_backend_path=lambda p: p.replace("Fake", "Real"),
        get_response_rewrite=lambda p: ("/redfish/v1/Real", "/redfish/v1/Fake"),
        should_normalize_single=lambda p, b: normalize is not None,
        **options,
    )
    monkeypatch.setattr(request_rewrites, "_rules", [rule])
    proxy = RedfishProxy()
    monkeypatch.setattr(proxy, "get_normalizer_for_path", lambda p, c=None: normalize)
    if normalize is not None:
        monkeypatch.setattr(proxy, "normalize_redfish_response", normalize)
    proxy.logger = logging.getLogger("test_request_rewrite_get")

    client = MagicMock()
    client.base_url = "https://bmc"
    client.get_base_url.return_value = "https://bmc"
    client.get.side_effect = lambda path, args=None, headers=None: _response(
        {"@odata.id": "/redfish/v1/Real/1", "Name": "r", "Id": "1"}
    )
    return proxy, client, seen_paths


def _error_count():
    total = 0.0
    for family in metrics.NORMALIZATION_ERRORS.collect():
        for sample in family.samples:
            if sample.name.endswith("_total"):
                total += sample.value
    return total


def test_rewrite_rule_sees_path_without_query(monkeypatch):
    proxy, client, seen_paths = _fake_rule_proxy(
        monkeypatch, lambda **kw: kw["response_data"]
    )
    body, _, status, _, _ = proxy.proxy_request(
        "/redfish/v1/Fake/1?$select=Name",
        method="GET",
        backend_client=client,
        server_metadata=FAKE,
    )
    assert status == 200
    assert seen_paths == ["/redfish/v1/Fake/1"]
    assert body == {"@odata.id": "/redfish/v1/Fake/1", "Name": "r"}


@pytest.mark.parametrize("endpoint", [False, True])
@pytest.mark.parametrize(
    ("suffix", "forwarded"),
    [
        ("/?$select=Name", ""),
        ("?$skiptoken=a/", "?$skiptoken=a/"),
        ("/?%24select=Name&cursor=a%2Fb+/", "?cursor=a%2Fb+/"),
        ("?$format=application/json;odata.metadata=minimal&cursor=1", "?cursor=1"),
        ("?$format=application/jsonp", "?$format=application/jsonp"),
        ("?_=opaque", "?_=opaque"),
        ("?cursor=a&_=123", "?cursor=a&_=123"),
        ("?cursor=a&cacheBust=123", "?cursor=a&cacheBust=123"),
    ],
)
def test_rewrite_trims_only_resource_slashes(monkeypatch, endpoint, suffix, forwarded):
    proxy, client, seen = _fake_rule_proxy(monkeypatch, forward_page_query=True)
    if endpoint:
        monkeypatch.setattr(proxy, "_get_client_for_request", lambda *_: (client, FAKE))
        args = {"redfish_endpoint": client.base_url}
    else:
        args = {"backend_client": client, "server_metadata": FAKE}
    _, _, status, _, _ = proxy.proxy_request("/redfish/v1/Fake/1" + suffix, **args)
    assert status == 200
    assert seen == ["/redfish/v1/Fake/1"]
    client.get.assert_called_once_with("/redfish/v1/Real/1" + forwarded)


@pytest.mark.parametrize("endpoint", [False, True])
@pytest.mark.parametrize(
    ("public", "backend"),
    [
        ("/redfish/v1/Fake", "/redfish/v1/Real"),
        ("/redfish/v1/Systems/1", "/redfish/v1/Systems/1"),
    ],
)
def test_sdk_preserves_repeated_slashes_in_continuation_values(
    monkeypatch, endpoint, public, backend
):
    proxy, _, _ = _fake_rule_proxy(monkeypatch, forward_page_query=True)
    client = HttpClient("https://bmc.example.com", check_connectivity=False)
    query = (
        "$skiptoken=a//b&cursor=a///&cursor=https://x&encoded=a%2F%2Fb+%2B/&a//b=1&c//d"
    )
    if endpoint:
        monkeypatch.setattr(proxy, "_get_client_for_request", lambda *_: (client, FAKE))
        args = {"redfish_endpoint": client.get_base_url()}
    else:
        args = {"backend_client": client, "server_metadata": FAKE}

    def response(body):
        result = requests.Response()
        result.status_code = 200
        result._content = json.dumps(body).encode()
        return result

    first = {"Members@odata.nextLink": backend + "?" + query}
    send = MagicMock(side_effect=[response(first), response({"Members": []})])
    monkeypatch.setattr(client._session, "send", send)
    body, _, status, _, _ = proxy.proxy_request(public, **args)
    assert status == 200
    link = body["Members@odata.nextLink"]
    assert link == public + "?" + query
    _, _, status, _, _ = proxy.proxy_request(link, **args)
    assert status == 200
    sent = urlsplit(send.call_args.args[0].url)
    assert sent.path == backend
    assert parse_qsl(sent.query, keep_blank_values=True) == parse_qsl(
        query, keep_blank_values=True
    )


@pytest.mark.parametrize(
    ("resource", "alternate"),
    [
        ("/Systems/1", None),
        ("/Systems/1/PCIeDevices", "/Systems/1/PCIDevices"),
        ("/Systems/1/PCIeDevices/4", "/Systems/1/PCIDevices/4"),
    ],
)
def test_404_alias_only_rewrites_resource_segments(monkeypatch, resource, alternate):
    proxy, client, _ = _fake_rule_proxy(monkeypatch)
    client.get.side_effect = [_response({}, status=404), _response({"Name": "ok"})]
    query = "?cursor=/PCIeDevices/4&cursor=a//b&encoded=%2f%2F+%2B/"
    sent = "?cursor=/PCIeDevices/4&cursor=a%2F%2Fb&encoded=%2f%2F+%2B/"
    _, _, status, _, _ = proxy.proxy_request(
        "/redfish/v1" + resource + query, backend_client=client, server_metadata=FAKE
    )
    expected = [call("/redfish/v1" + resource + sent)]
    if alternate:
        expected.append(call("/redfish/v1" + alternate + sent))
    assert client.get.call_args_list == expected
    assert status == (200 if alternate else 404)


@pytest.mark.parametrize("paging", [False, True])
def test_rewrite_next_links_leave_opaque_query_intact(monkeypatch, paging):
    proxy, client, _ = _fake_rule_proxy(monkeypatch, forward_page_query=paging)
    public, backend = "/redfish/v1/Fake", "/redfish/v1/Real"
    query = "?$skiptoken=" + backend + "/4?x%2By+%3D"
    first = {
        "Members@odata.nextLink": backend + query,
        "Members": [
            {"@odata.id": backend + "/1", "@odata.nextLink": backend + "/1" + query}
        ],
    }
    client.get.side_effect = [_response(first), _response({"Members": []})]
    body, _, status, _, _ = proxy.proxy_request(
        public, backend_client=client, server_metadata=FAKE
    )
    assert status == 200
    link = body["Members@odata.nextLink"]
    assert link == public + query
    assert body["Members"] == [
        {"@odata.id": public + "/1", "@odata.nextLink": public + "/1" + query}
    ]
    _, _, status, _, _ = proxy.proxy_request(
        link, backend_client=client, server_metadata=FAKE
    )
    assert status == 200
    assert client.get.call_args_list == [
        call(backend),
        call(backend + query if paging else backend),
    ]


@pytest.mark.parametrize("timeout", [False, True])
def test_rewrite_defaults_strip_query_and_retry_original_url(monkeypatch, timeout):
    error = MagicMock(return_value=None)
    proxy, client, _ = _fake_rule_proxy(monkeypatch, on_backend_error=error)
    path = "/redfish/v1/Fake/1?$select=Name&$top=2"
    failure = _response({}, status=503)
    original = _response({"Name": "original"})
    client.get.side_effect = [requests.Timeout() if timeout else failure, original]

    body, _, status, _, _ = proxy.proxy_request(
        path, backend_client=client, server_metadata=FAKE
    )
    assert client.get.call_args_list == [call("/redfish/v1/Real/1"), call(path)]
    assert status == 200 and body == original.dict
    ctx, code = error.call_args.args
    assert not ctx.is_page and code == (0 if timeout else 503)
    original._http_response.raw.release_conn.assert_called_once_with()
    if not timeout:
        failure._http_response.raw.release_conn.assert_called_once_with()


@pytest.mark.parametrize("timeout", [False, True])
def test_rewrite_can_preserve_backend_failures(monkeypatch, timeout):
    error = MagicMock(return_value=None)
    proxy, client, _ = _fake_rule_proxy(
        monkeypatch, allow_fallback=False, on_backend_error=error
    )
    failure = _response({"error": "busy"}, {"Retry-After": "5"}, status=503)
    client.get.side_effect = [requests.Timeout() if timeout else failure]
    body, _, status, norm, headers = proxy.proxy_request(
        "/redfish/v1/Fake/1?$select=Name&$top=2",
        backend_client=client,
        server_metadata=FAKE,
    )
    client.get.assert_called_once_with("/redfish/v1/Real/1")
    if timeout:
        assert (status, norm) == (504, "error")
        error.assert_not_called()
    else:
        assert (status, norm, body) == (503, "passthrough", failure.dict)
        assert headers["Retry-After"] == "5"
        failure._http_response.raw.release_conn.assert_called_once_with()


@pytest.mark.parametrize("recorded", [False, True])
def test_rewrite_preserves_error_status_body_and_metrics(monkeypatch, recorded):
    error = {"error": {"message": "Membership unavailable"}}
    failed = _response({}, {"Retry-After": "12"}, 503)

    def on_error(ctx, status):
        if recorded:
            try:
                ctx.failure.record(failed.status, failed)
            finally:
                release_rest_response(failed)
        return error, 503

    proxy, client, _ = _fake_rule_proxy(monkeypatch, on_backend_error=on_error)
    upstream = _response({}, status=404)
    client.get.side_effect = [upstream]
    record = MagicMock()
    monkeypatch.setattr(proxy, "_record_metrics", record)
    body, _, status, norm, headers = proxy.proxy_request(
        "/redfish/v1/Fake/1?$select=Name", backend_client=client, server_metadata=FAKE
    )
    assert (status, norm, body) == (503, "error", error)
    assert headers == ({"Retry-After": "12"} if recorded else {})
    if recorded:
        failed._http_response.raw.release_conn.assert_called_once_with()
    assert record.call_args.args[4:6] == ("503", "error")
    upstream._http_response.raw.release_conn.assert_called_once_with()


@pytest.mark.parametrize("backend_status", [200, 404, 503])
def test_required_read_failure_only_replaces_missing_route(monkeypatch, backend_status):
    public, backend = "/redfish/v1/Fake", "/redfish/v1/Real"
    probe = _response(
        {}, {"Retry-After": "15\r\n", "ETag": "row", "X-Auth-Token": "private"}, 429
    )
    native = _response({"Name": "native"}, {"Retry-After": "20"}, backend_status)
    native._http_response.headers = {}

    def prepare(client, path, *, page_query, failure):
        assert page_query == "page=2"
        row = client.get("/required")
        try:
            failure.record(row.status, row)
        finally:
            release_rest_response(row)
        return (backend, backend, public), None

    proxy, client, _ = _fake_rule_proxy(
        monkeypatch, prepare_get=prepare, allow_fallback=False, forward_page_query=True
    )
    client.get.side_effect = [probe, native]
    body, _, status, _, headers = proxy.proxy_request(
        public + "?page=2", backend_client=client, server_metadata=FAKE
    )
    assert client.get.call_args_list == [call("/required"), call(backend + "?page=2")]
    if backend_status == 404:
        assert status == 429 and "error" in body
        assert headers == {"Retry-After": "15"}
    else:
        assert status == backend_status and body == native.dict
        assert headers == {"Retry-After": "20"}
    for response in (probe, native):
        response._http_response.raw.release_conn.assert_called_once_with()


@pytest.mark.parametrize("endpoint", [False, True])
@pytest.mark.parametrize("retry_status", [None, 200, 403])
def test_required_read_auth_retry(monkeypatch, endpoint, retry_status):
    def on_error(ctx, status):
        assert status == 404 and ctx.failure.status is None
        row = ctx.client.get("/required")
        try:
            if row.status == 200:
                return row.dict, 200
            ctx.failure.record(row.status, row)
            return None
        finally:
            release_rest_response(row)

    proxy, expired, _ = _fake_rule_proxy(
        monkeypatch, on_backend_error=on_error, allow_fallback=False
    )
    denied = _response({}, {"WWW-Authenticate": "first"}, 401)
    responses = [_response({}, status=404), denied]
    expired.get.side_effect = list(responses)
    fresh = MagicMock()
    if retry_status:
        retry = _response({"Name": "ok"}, {"WWW-Authenticate": "second"}, retry_status)
        responses.extend([_response({}, status=404), retry])
        fresh.get.side_effect = responses[2:]
    refresh = MagicMock(return_value=fresh)
    monkeypatch.setattr(proxy, "_drop_client", lambda *_: None)
    monkeypatch.setattr(proxy, "_get_or_create_backend_client", refresh)
    if endpoint:
        monkeypatch.setattr(
            proxy, "_get_client_for_request", lambda *_: (expired, FAKE)
        )
        args = {"redfish_endpoint": expired.base_url}
    else:
        args = {"backend_client": expired, "server_metadata": FAKE}
    credentials = {"X-Auth-Token": "test"} if retry_status else {}
    body, _, status, norm, headers = proxy.proxy_request(
        "/redfish/v1/Fake/1?$select=Name", headers=credentials, **args
    )
    expected = [call("/redfish/v1/Real/1"), call("/required")]
    assert expired.get.call_args_list == expected
    if retry_status:
        refresh.assert_called_once_with(expired.base_url, credentials)
        assert fresh.get.call_args_list == expected
    else:
        refresh.assert_not_called()
    assert status == (retry_status or 401)
    if status == 200:
        assert (norm, body, headers) == ("normalized", {"Name": "ok"}, {})
    else:
        assert norm == "error" and "error" in body
        assert headers == {"WWW-Authenticate": "second" if retry_status else "first"}
    for response in responses:
        response._http_response.raw.release_conn.assert_called_once_with()


@pytest.mark.parametrize("endpoint", [False, True])
@pytest.mark.parametrize(
    "statuses", [(404, 200), (404, 404), (404, 503), (404, 401, 200), (401, 404, 401)]
)
def test_hook_can_request_original_once(monkeypatch, endpoint, statuses):
    public, backend = "/redfish/v1/Fake/1", "/redfish/v1/Real/1"
    query = "cursor=a//b&cursor=next/"
    suffix = "?cursor=a%2F%2Fb&cursor=next/"
    error = MagicMock(return_value=FETCH_ORIGINAL)
    merge = MagicMock(side_effect=lambda ctx, data: data)
    proxy, client, _ = _fake_rule_proxy(
        monkeypatch,
        on_backend_error=error,
        after_200_merge=merge,
        forward_page_query=True,
    )
    responses = [_response({}, status=status) for status in statuses[:-1]]
    data = {"Name": backend, "Id": "1"} if statuses[-1] == 200 else {"error": "native"}
    final = _response(data, {"Retry-After": "9"}, statuses[-1])
    final._http_response.headers = {}
    responses.append(final)
    fresh = MagicMock()
    split = statuses.index(401) + 1 if 401 in statuses else len(statuses)
    client.get.side_effect = responses[:split]
    fresh.get.side_effect = responses[split:]
    refresh = MagicMock(return_value=fresh)
    monkeypatch.setattr(proxy, "_drop_client", lambda *_: None)
    monkeypatch.setattr(proxy, "_get_or_create_backend_client", refresh)
    if endpoint:
        monkeypatch.setattr(proxy, "_get_client_for_request", lambda *_: (client, FAKE))
        args = {"redfish_endpoint": client.base_url}
    else:
        args = {"backend_client": client, "server_metadata": FAKE}
    body, _, status, _, headers = proxy.proxy_request(
        public + "/?$select=Name&" + query, headers={"X-Auth-Token": "test"}, **args
    )
    assert status == statuses[-1] and headers == {"Retry-After": "9"}
    assert refresh.call_count == int(401 in statuses)
    expected = [
        call((backend if i <= statuses.index(404) else public) + suffix)
        for i in range(len(statuses))
    ]
    assert client.get.call_args_list == expected[:split]
    assert fresh.get.call_args_list == expected[split:]
    error.assert_called_once()
    if status == 200:
        assert body == {"Name": backend}
        ctx = merge.call_args.args[0]
        assert ctx.path == ctx.backend_path == public and ctx.page_query == query
    else:
        assert body == data
        merge.assert_not_called()
    for response in responses:
        response._http_response.raw.release_conn.assert_called_once_with()


@pytest.mark.parametrize("target, status", [("Fake", 404), ("Real", 503)])
def test_fetch_original_requires_a_different_missing_path(monkeypatch, target, status):
    public, backend = "/redfish/v1/Fake/1", f"/redfish/v1/{target}/1"
    proxy, client, _ = _fake_rule_proxy(
        monkeypatch,
        resolve_backend=lambda *_: (backend, backend, public),
        on_backend_error=lambda *_: FETCH_ORIGINAL,
    )
    failure = _response({"error": "unavailable"}, status=status)
    client.get.side_effect = [failure]
    body, _, code, _, _ = proxy.proxy_request(
        public, backend_client=client, server_metadata=FAKE
    )
    assert code == status and body == failure.dict
    client.get.assert_called_once_with(backend)
    failure._http_response.raw.release_conn.assert_called_once_with()


@pytest.mark.parametrize("endpoint", [False, True])
@pytest.mark.parametrize("retry", [None, 200, 401, 403])
def test_failed_route_selection_retries_only_with_new_credentials(
    monkeypatch, endpoint, retry
):
    public, backend = "/redfish/v1/Fake/1", "/redfish/v1/Real/1"

    def prepare(client, path, *, page_query, failure):
        response = client.get("/required")
        try:
            if response.status != 200:
                failure.record(response.status, response)
                return None
        finally:
            release_rest_response(response)
        return (backend, backend, public), None

    proxy, expired, _ = _fake_rule_proxy(monkeypatch, prepare_get=prepare)
    first = _response({}, {"WWW-Authenticate": "first"}, 401)
    expired.get.side_effect = [first]
    fresh = MagicMock()
    refresh = MagicMock(return_value=fresh)
    monkeypatch.setattr(proxy, "_drop_client", lambda *_: None)
    monkeypatch.setattr(proxy, "_get_or_create_backend_client", refresh)
    if endpoint:
        monkeypatch.setattr(
            proxy, "_get_client_for_request", lambda *_: (expired, FAKE)
        )
        args = {"redfish_endpoint": expired.base_url}
    else:
        args = {"backend_client": expired, "server_metadata": FAKE}
    credentials = {"X-Auth-Token": "test"} if retry else {}
    if retry:
        second = _response({}, {"WWW-Authenticate": "second"}, retry)
        fresh.get.side_effect = [second, _response({"Name": "safe"})]
    body, _, code, norm, headers = proxy.proxy_request(
        public, headers=credentials, **args
    )
    assert code == (retry or 401)
    if retry == 200:
        assert (body, norm) == ({"Name": "safe"}, "normalized")
    else:
        assert "error" in body and norm == "error"
        assert headers == {"WWW-Authenticate": "second" if retry else "first"}
    expired.get.assert_called_once_with("/required")
    first._http_response.raw.release_conn.assert_called_once_with()
    if retry:
        refresh.assert_called_once_with(expired.base_url, credentials)
        expected = [call("/required")] + ([call(backend)] if retry == 200 else [])
        assert fresh.get.call_args_list == expected
        second._http_response.raw.release_conn.assert_called_once_with()
    else:
        refresh.assert_not_called()


def test_prepared_response_is_scoped_to_one_session(monkeypatch):
    public, old, new = "/redfish/v1/Fake/1", "/redfish/v1/Old/1", "/redfish/v1/New/1"
    denied = _response({}, status=401)
    success = _response({"@odata.id": new, "Name": "new", "Id": "1"})
    prepare = MagicMock(
        side_effect=[((old, old, public), denied), ((new, new, public), success)]
    )
    proxy, expired, _ = _fake_rule_proxy(monkeypatch, prepare_get=prepare)
    fresh = MagicMock()
    monkeypatch.setattr(proxy, "_drop_client", lambda *_: None)
    monkeypatch.setattr(proxy, "_get_or_create_backend_client", lambda *_: fresh)
    body, _, status, _, _ = proxy.proxy_request(
        public + "?$select=Name",
        headers={"X-Auth-Token": "test"},
        backend_client=expired,
        server_metadata=FAKE,
    )
    assert status == 200 and body == {"@odata.id": public, "Name": "new"}
    assert prepare.call_args_list == [
        call(expired, public, page_query="", failure=ANY),
        call(fresh, public, page_query="", failure=ANY),
    ]
    expired.get.assert_not_called()
    fresh.get.assert_not_called()
    denied._http_response.raw.release_conn.assert_called_once_with()
    success._http_response.raw.release_conn.assert_called_once_with()


@pytest.mark.parametrize("fetch_original", [False, True])
def test_invalid_rewrite_response_releases_connection_and_returns_502(
    monkeypatch, fetch_original
):
    reject = MagicMock(side_effect=request_rewrites.InvalidRewriteResponse("wrong ID"))
    proxy, client, _ = _fake_rule_proxy(
        monkeypatch,
        after_200_merge=reject,
        on_backend_error=lambda *_: FETCH_ORIGINAL,
    )
    response = _response({"Id": "2"})
    missing = _response({}, status=404)
    client.get.side_effect = [missing, response] if fetch_original else [response]
    body, _, status, norm, _ = proxy.proxy_request(
        "/redfish/v1/Fake/1", backend_client=client, server_metadata=FAKE
    )
    assert (body, status, norm) == (None, 502, "error")
    expected = [call("/redfish/v1/Real/1")]
    if fetch_original:
        expected.append(call("/redfish/v1/Fake/1"))
        missing._http_response.raw.release_conn.assert_called_once_with()
    assert client.get.call_args_list == expected
    response._http_response.raw.release_conn.assert_called_once_with()


@pytest.mark.parametrize("retry_status", [200, 403])
def test_rewrite_auth_retry_resolves_again_with_opaque_page(monkeypatch, retry_status):
    public = "/redfish/v1/Fake/1"
    old, new = "/redfish/v1/Old/1", "/redfish/v1/New/1"
    resolve = MagicMock(side_effect=[(old, old, public), (new, new, public)])
    merge = MagicMock(side_effect=lambda ctx, body: body)
    error = MagicMock(return_value=None)
    proxy, expired, _ = _fake_rule_proxy(
        monkeypatch,
        resolve_backend=resolve,
        allow_fallback=False,
        forward_page_query=True,
        after_200_merge=merge,
        on_backend_error=error,
    )
    fresh = MagicMock()
    denied = _response({}, status=401)
    retry = _response(
        {"@odata.id": new, "Name": "ok", "Id": "1"}
        if retry_status == 200
        else {"error": "denied"},
        status=retry_status,
    )
    expired.get.side_effect = [denied]
    fresh.get.side_effect = [retry]
    monkeypatch.setattr(proxy, "_drop_client", lambda *_: None)
    monkeypatch.setattr(proxy, "_get_or_create_backend_client", lambda *_: fresh)
    page = "%24skiptoken=a%2Bb+%26%3D&page=1&page=2&$top=2&cursor=abc"
    body, _, status, _, _ = proxy.proxy_request(
        public + "?%24expand=*&" + page + "&%24select=Name",
        headers={"X-Auth-Token": "test"},
        backend_client=expired,
        server_metadata=FAKE,
    )
    assert resolve.call_args_list == [call(expired, public), call(fresh, public)]
    expired.get.assert_called_once_with(old + "?" + page)
    fresh.get.assert_called_once_with(new + "?" + page)
    denied._http_response.raw.release_conn.assert_called_once_with()
    retry._http_response.raw.release_conn.assert_called_once_with()
    ctx = RewriteCall(fresh, public, new, new, public, page_query=page)
    assert status == retry_status
    if retry_status == 200:
        merge.assert_called_once_with(ctx, retry.dict)
        error.assert_not_called()
        assert body == {"@odata.id": public, "Name": "ok"}
    else:
        merge.assert_not_called()
        error.assert_called_once_with(ctx, 403)
        assert body == retry.dict


def test_normalizer_failure_on_rewrite_is_logged_and_counted(monkeypatch, caplog):
    def boom(**kw):
        raise ValueError("bad payload")

    proxy, client, _ = _fake_rule_proxy(monkeypatch, boom)
    before = _error_count()
    with caplog.at_level(logging.ERROR, logger="test_request_rewrite_get"):
        body, _, status, norm, _ = proxy.proxy_request(
            "/redfish/v1/Fake/1",
            method="GET",
            backend_client=client,
            server_metadata=FAKE,
        )
    assert status == 200
    assert norm == "passthrough"
    assert body["@odata.id"] == "/redfish/v1/Fake/1"
    assert _error_count() == pytest.approx(before + 1)
    assert "Normalization failed for /redfish/v1/Fake/1" in caplog.text
