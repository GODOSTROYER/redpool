# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Asama Inc.

"""Direct HPE PCIe reads distinguish failed discovery from absent resources."""

import pytest
import requests

from .test_hpe_pcie_expansion import (
    CARDS,
    DEVICES,
    OEM,
    SYSTEM,
    _collection,
    _link,
    _system,
    endpoint as endpoint,
)
from .test_request_rewrite_get import _get, _hpe_client, _response

CHASSIS_ROOT = "/redfish/v1/Chassis"


@pytest.mark.parametrize(
    "failure,status",
    [
        (401, 401),
        (403, 403),
        (429, 429),
        (503, 503),
        (requests.Timeout(), 504),
        (requests.ConnectionError(), 502),
    ],
)
@pytest.mark.parametrize("source", [SYSTEM, CHASSIS_ROOT, CARDS, OEM])
def test_discovery_failure_survives_missing_function(endpoint, source, failure, status):
    docs, seen, read = endpoint
    suffix = "/2/PCIeFunctions/1"
    if source == CHASSIS_ROOT:
        del docs[SYSTEM]["Links"]
    docs[CARDS] = _collection(CARDS)
    docs[source] = failure
    result = read(DEVICES + suffix + "?$select=Name", expected_status=status)
    assert "error" in result
    # Anonymous clients must not retry a denied discovery request.
    expected_reads = {
        SYSTEM: [SYSTEM, DEVICES + suffix],
        CHASSIS_ROOT: [SYSTEM, CHASSIS_ROOT, DEVICES + suffix],
        CARDS: [SYSTEM, CARDS, CARDS + suffix],
        OEM: [SYSTEM, CARDS, OEM + suffix, OEM],
    }
    assert seen == expected_reads[source]


@pytest.mark.parametrize("suffix", ["", "/PCIeFunctions", "/PCIeFunctions/7"])
@pytest.mark.parametrize(
    ("failure", "status"),
    [
        (401, 401),
        (403, 403),
        (429, 429),
        (503, 503),
        (requests.Timeout(), 504),
        (requests.ConnectionError(), 502),
    ],
)
def test_unknown_page_source_does_not_serve_chassis_namesake(
    endpoint, suffix, failure, status
):
    docs, seen, read = endpoint
    docs[CARDS] = docs[OEM] = 404
    card = CARDS + "/3"
    docs[card] = {**_link(card), "Id": "3", "Name": "Chassis card"}
    docs[card + "/PCIeFunctions"] = _collection(card + "/PCIeFunctions", 7)
    path = card + "/PCIeFunctions/7"
    docs[path] = {**_link(path), "Id": "7"}
    docs[OEM + "/3"] = failure
    body = read(DEVICES + "/3" + suffix, expected_status=status)
    assert "error" in body
    assert seen == [SYSTEM, CARDS, OEM, card, OEM + "/3"]


@pytest.mark.parametrize("root", [CARDS, OEM])
@pytest.mark.parametrize("status", [404, 503])
@pytest.mark.parametrize("suffix", ["/Assembly?$top=1", "/Slots/1?cursor=a%2Fb"])
def test_descendant_query_never_selects_a_device_collection_page(
    endpoint, root, status, suffix
):
    docs, seen, read = endpoint
    docs[CARDS] = docs[OEM] = 404
    docs[root] = status
    query = "?" + suffix.partition("?")[2]
    docs[CARDS + query] = _collection(CARDS, 3)
    docs[OEM + query] = _collection(OEM, 3)
    card = root + "/3"
    docs[card] = {**_link(card), "Id": "3"}
    path = card + suffix
    docs[path] = {**_link(path.partition("?")[0]), "Name": "Board"}

    body = read(DEVICES + "/3" + suffix)
    assert body == {**_link(DEVICES + "/3" + suffix.partition("?")[0]), "Name": "Board"}
    assert path in seen
    assert CARDS + query not in seen and OEM + query not in seen


def test_partial_list_keeps_competing_probe_denial():
    client = _hpe_client([])
    partial = _response(
        {
            **_collection(CARDS, 4),
            "Members@odata.count": 2,
            "Members@odata.nextLink": CARDS + "?p=2",
        }
    )
    card = _response({**_link(CARDS + "/3"), "Id": "3"})
    denied = _response({}, {"WWW-Authenticate": "Basic", "Retry-After": "5"}, 403)
    responses = [_response(_system()), partial, card, denied]
    client.get.side_effect = responses
    body, code, norm, headers = _get(DEVICES + "/3", client)
    assert (code, norm) == (403, "error") and "error" in body
    assert headers == {"WWW-Authenticate": "Basic", "Retry-After": "5"}
    for response in responses:
        response._http_response.raw.release_conn.assert_called_once_with()


@pytest.mark.parametrize("failed_root", [CARDS, OEM])
def test_collision_after_list_failure_keeps_headers_and_releases_probes(failed_root):
    client = _hpe_client([])
    failed = _response({}, {"Retry-After": "11", "ETag": "unrelated"}, 503)
    other = OEM if failed_root == CARDS else CARDS
    main = _response({**_link(failed_root + "/3"), "Id": "3"}, {"ETag": "private"})
    competing = _response({**_link(other + "/3"), "Id": "3"})
    reads = [_response(_system())]
    if failed_root == OEM:
        reads.append(_response({}, status=404))
    reads.extend([failed, main, competing])
    client.get.side_effect = reads
    body, code, norm, headers = _get(DEVICES + "/3", client)
    assert (code, norm, headers) == (503, "error", {"Retry-After": "11"})
    assert "error" in body
    for response in reads:
        response._http_response.raw.release_conn.assert_called_once_with()


@pytest.mark.parametrize("status", [401, 403, 429, 503])
def test_ambiguous_parent_preserves_only_discovery_retry_headers(status):
    client = _hpe_client([])
    failed = _response(
        {"error": "private"},
        {"Retry-After": "8", "WWW-Authenticate": "Basic", "ETag": "other"},
        status,
    )
    card = _response({**_link(CARDS + "/3"), "Id": "3"}, {"ETag": "card"})
    client.get.side_effect = [
        _response(_system()),
        _response({}, status=404),
        _response({}, status=404),
        card,
        failed,
    ]
    body, code, norm, headers = _get(DEVICES + "/3/PCIeFunctions/7", client)
    assert (code, norm) == (status, "error")
    assert "error" in body and body != failed.dict
    expected = {"Retry-After": "8"}
    if status in (401, 403):
        expected["WWW-Authenticate"] = "Basic"
    assert headers == expected
    for response in (card, failed):
        response._http_response.raw.release_conn.assert_called_once_with()


@pytest.mark.parametrize("source,backend", [(SYSTEM, DEVICES), (CARDS, CARDS)])
@pytest.mark.parametrize("status", [200, 429, 503])
def test_definitive_function_read_wins_over_discovery(
    endpoint, source, backend, status
):
    docs, seen, read = endpoint
    suffix = "/2/PCIeFunctions"
    docs[source] = 403
    docs[backend + suffix] = (
        _collection(backend + suffix, 7) if status == 200 else status
    )
    body = read(DEVICES + suffix, expected_status=status)
    if status == 200:
        assert body["Members"] == [_link(DEVICES + suffix + "/7")]
    assert seen.count(source) == seen.count(backend + suffix) == 1


def test_native_device_needs_no_chassis_probe_on_missing_function(endpoint):
    docs, seen, read = endpoint
    del docs[SYSTEM]["Links"]
    docs[SYSTEM]["PCIeDevices"] = [_link(DEVICES + "/2")]
    docs[CHASSIS_ROOT] = 401
    path = DEVICES + "/2/PCIeFunctions"
    read(path, expected_status=404)
    assert seen == [SYSTEM, path]


def test_known_missing_oem_device_needs_no_row_probe(endpoint):
    docs, seen, read = endpoint
    docs[CARDS] = _collection(CARDS)
    docs[OEM] = _collection(OEM, 4)
    docs[OEM + "/4"] = 403
    read(DEVICES + "/2/PCIeFunctions", expected_status=404)
    assert seen == [SYSTEM, CARDS, OEM + "/2/PCIeFunctions", OEM]


@pytest.mark.parametrize("page_status", [200, 404])
def test_oem_collection_read_is_required_only_for_missing_page(endpoint, page_status):
    docs, seen, read = endpoint
    docs[CARDS] = _collection(CARDS)
    docs[OEM] = 429
    query = "?$skip=1&$top=1"
    if page_status == 200:
        docs[OEM + query] = _collection(OEM, 4)
        assert read(DEVICES + query)["Members"] == [_link(DEVICES + "/4")]
    else:
        read(DEVICES + query, expected_status=429)
    assert seen == [SYSTEM, CARDS, OEM + query, OEM]


@pytest.mark.parametrize(
    "status,guidance",
    [(401, {"WWW-Authenticate": "Basic"}), (429, {"Retry-After": "8"})],
)
def test_failed_oem_row_returns_only_retry_guidance(status, guidance):
    client = _hpe_client([])
    failed = _response({}, {**guidance, "Location": "/private", "ETag": "row"}, status)
    client.get.side_effect = [
        _response(_system()),
        _response(_collection(CARDS)),
        _response({}, status=404),
        _response(_collection(OEM, 2)),
        failed,
    ]
    body, code, norm, headers = _get(DEVICES + "/2/PCIeFunctions", client)
    assert (code, norm, headers) == (status, "error", guidance)
    assert "error" in body
    failed._http_response.raw.release_conn.assert_called_once_with()
