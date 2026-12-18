# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Asama Inc.

"""HPE device and function paging through both proxy backends."""

import pytest

from .test_hpe_pcie_expansion import (
    CARDS,
    DEVICES,
    OEM,
    SYSTEM,
    _collection,
    _link,
    _oem_card,
    endpoint as endpoint,
)


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("?$top=10", [1, 2]),
        ("?$top=0", []),
        ("?$top=1", [1]),
        ("?%24skip=1", [2]),
        ("?$skip=2", []),
        ("?$skip=1&$top=1", [2]),
    ],
)
def test_synthetic_function_page_preserves_ordinals(endpoint, query, expected):
    docs, _, read = endpoint
    docs[CARDS] = _collection(CARDS)
    docs[OEM] = _collection(OEM, 2, 4)
    docs[f"{OEM}/2"] = _oem_card(2, 1, 4, "Port B")
    docs[f"{OEM}/4"] = _oem_card(4, 1, 1, "Port A")
    path = f"{DEVICES}/2/PCIeFunctions"
    page = read(path + query)
    assert page["Members"] == [_link(f"{path}/{i}") for i in expected]
    assert page["Members@odata.count"] == 2
    assert "Members@odata.nextLink" not in page
    assert read(path + query + "&$select=Members")["Members"] == page["Members"]


def _grouped_oem_devices(docs):
    docs[CARDS] = _collection(CARDS)
    docs[OEM] = _collection(OEM, 2, 4, 8)
    docs[f"{OEM}/2"] = _oem_card(2, 1, 4, "Port B")
    docs[f"{OEM}/4"] = _oem_card(4, 1, 1, "Port A")
    docs[f"{OEM}/8"] = _oem_card(8, 3, 0, "Storage")


@pytest.mark.parametrize(
    "response", ["missing", "full", "sliced", "page-count", "page-id"]
)
@pytest.mark.parametrize(
    ("query", "expected"),
    [("?$top=100", [2, 8]), ("?$skip=1&$top=1", [8]), ("?$top=0", [])],
)
def test_oem_device_page_groups_before_slicing(endpoint, response, query, expected):
    docs, _, read = endpoint
    _grouped_oem_devices(docs)
    if response == "full":
        # Some firmware accepts the parameters but sends every OEM row.
        docs[OEM + query] = docs[OEM]
    if response in ("sliced", "page-count", "page-id"):
        # Raw row 4 belongs to device 2. The next public device is 8.
        ids = {"?$top=100": [2, 4, 8], "?$skip=1&$top=1": [4], "?$top=0": []}
        docs[OEM + query] = {
            **_collection(OEM, *ids[query]),
            "@odata.id": OEM + query if response == "page-id" else OEM,
            "Members@odata.count": len(ids[query]) if response == "page-count" else 3,
        }
    page = read(DEVICES + query)
    assert page["@odata.id"] == DEVICES
    assert page["Members"] == [_link(f"{DEVICES}/{i}") for i in expected]
    assert page["Members@odata.count"] == 2
    assert "Members@odata.nextLink" not in page


@pytest.mark.parametrize("key", ["Members@odata.nextLink", "@odata.nextLink"])
@pytest.mark.parametrize("top", [1, 100])
def test_numeric_oem_pages_follow_grouped_membership(endpoint, key, top):
    docs, _, read = endpoint
    _grouped_oem_devices(docs)
    # Firmware may cap its pages at one raw row regardless of $top.
    queries = [f"?$skip={i}&$top={top}" for i in range(3)]
    for i, row in enumerate((2, 4, 8)):
        page = {**_collection(OEM, row), "Members@odata.count": 3}
        if i < 2:
            page[key] = OEM + queries[i + 1]
        docs[OEM + queries[i]] = page

    first = read(DEVICES + queries[0])
    assert first[key] == DEVICES + queries[1]
    second = read(first[key])
    assert first["Members"] + second["Members"] == read(DEVICES)["Members"]
    assert second["Members"] == [_link(DEVICES + "/8")]
    assert first["Members@odata.count"] == second["Members@odata.count"] == 2
    assert key not in second
    past_end = read(DEVICES + queries[2])
    assert past_end["Members"] == []
    assert past_end["Members@odata.count"] == 2
    assert key not in past_end


@pytest.mark.parametrize(
    "returned", ["?$skip=0&$top=2", "?$top=2&$skip=0", "?$top=2", "?$top=02"]
)
def test_equivalent_page_ids_use_the_same_grouped_offsets(endpoint, returned):
    docs, _, read = endpoint
    _grouped_oem_devices(docs)
    query = "?%24skip=0&%24top=2"
    docs[OEM + query] = {
        **_collection(OEM, 2, 4),
        "@odata.id": OEM + returned,
        "Members@odata.count": 3,
        "Members@odata.nextLink": OEM + "?$skip=2&$top=2",
    }
    page = read(DEVICES + query)
    assert page["Members"] == [_link(DEVICES + "/2"), _link(DEVICES + "/8")]
    assert page["Members@odata.count"] == 2
    assert "Members@odata.nextLink" not in page


@pytest.mark.parametrize(
    "capped,annotated", [(True, False), (False, True), (True, True)]
)
def test_grouped_pages_use_effective_size_and_member_identity(
    endpoint, capped, annotated
):
    docs, _, read = endpoint
    _grouped_oem_devices(docs)
    docs[OEM] = _collection(OEM, 2, 4, 6, 8)
    docs[OEM + "/6"] = _oem_card(6, 2, 0, "Network")
    top = 100 if capped else 2
    first, second = f"?$top={top}", "?$skip=2&$top=2"
    key = "Members@odata.nextLink"
    response = {
        **_collection(OEM, 2, 4),
        "@odata.id": OEM + "?$top=2",
        "Members@odata.count": 4,
        key: OEM + second,
    }
    if annotated:
        response["Members"][0] = {**_link(OEM + "/2/"), "Name": "Port B"}
    docs[OEM + first] = response
    docs[OEM + second] = {**_collection(OEM, 6, 8), "Members@odata.count": 4}
    page = read(DEVICES + first)
    assert page["Members@odata.count"] == 3
    last = read(page[key])
    assert page["Members"] + last["Members"] == [
        _link(f"{DEVICES}/{i}") for i in (2, 6, 8)
    ]
    assert key not in last


@pytest.mark.parametrize("first_select", ["", "&$select=Members"])
def test_projected_continuations_reach_the_last_grouped_device(endpoint, first_select):
    docs, _, read = endpoint
    _grouped_oem_devices(docs)
    docs[OEM] = _collection(OEM, 2, 4, 6, 8)
    docs[OEM + "/6"] = _oem_card(6, 2, 0, "Network")
    queries = [f"?$skip={i}&$top=1" for i in range(4)]
    key = "Members@odata.nextLink"
    for i, row in enumerate((2, 4, 6, 8)):
        page = {**_collection(OEM, row), "Members@odata.count": 4}
        if i < 3:
            page[key] = OEM + queries[i + 1] + "&$select=Members"
        docs[OEM + queries[i]] = page

    url = DEVICES + queries[0] + first_select
    for i, device in enumerate((2, 6, 8)):
        page = read(url)
        assert page["Members"] == [_link(f"{DEVICES}/{device}")]
        if "$select" in url:
            assert "Members@odata.count" not in page
        if i < 2:
            url = page[key]
            assert url == DEVICES + queries[i + 1] + "&$select=Members"
        else:
            assert key not in page


def test_capped_pages_can_drop_top_without_switching_to_raw_offsets(endpoint):
    docs, _, read = endpoint
    _grouped_oem_devices(docs)
    rows = (2, 4, 6, 8, 10, 12)
    docs[OEM] = _collection(OEM, *rows)
    for row in (6, 10, 12):
        docs[f"{OEM}/{row}"] = _oem_card(row, row, 0, f"Card {row}")
    first = "?$skip=0&$top=100"
    key = "Members@odata.nextLink"
    for start in (0, 2, 4):
        offset = f"?$skip={start}"
        body = _collection(OEM, *rows[start : start + 2])
        body["@odata.id"] = OEM + offset
        body["Members@odata.count"] = len(rows)
        if start < 4:
            body[key] = f"{OEM}?$skip={start + 2}"
        docs[OEM + (offset if start else first)] = body
    page = read(DEVICES + first + "&$select=Members")
    members = page["Members"]
    for start in (2, 4):
        assert page[key] == f"{DEVICES}?$skip={start}"
        page = read(page[key])
        members += page["Members"]
    assert key not in page
    assert members == [_link(f"{DEVICES}/{i}") for i in (2, 6, 8, 10, 12)]


@pytest.mark.parametrize(
    ("base", "options"),
    [
        ("https://bmc.example.com", ""),
        ("", "&$expand=."),
        ("", "&$select=Members"),
        ("https://bmc.example.com", "&%24expand=.&%24select=Members"),
    ],
)
def test_local_numeric_continuations_do_not_hide_grouped_devices(
    endpoint, base, options
):
    docs, _, read = endpoint
    _grouped_oem_devices(docs)
    first, second = "?$skip=0&$top=2", "?$skip=2&$top=2"
    docs[OEM + first] = {
        **_collection(OEM, 2, 4),
        "Members@odata.count": 3,
        "Members@odata.nextLink": base + OEM + second + options,
    }
    if base and options:
        docs[OEM + first]["@odata.id"] = base + OEM + first + options
    docs[OEM + second] = {**_collection(OEM, 8), "Members@odata.count": 3}

    page = read(DEVICES + first)
    assert page["Members"] == [_link(f"{DEVICES}/{i}") for i in (2, 8)]
    assert page["Members@odata.count"] == 2
    assert "Members@odata.nextLink" not in page
    assert read(DEVICES + second)["Members"] == []


def test_foreign_numeric_continuation_does_not_trigger_grouping(endpoint):
    docs, seen, read = endpoint
    _grouped_oem_devices(docs)
    first = "?$skip=0&$top=2"
    foreign = "https://bmc.example.com.other.test"
    docs[OEM + first] = {
        **_collection(OEM, 2, 4),
        "Members@odata.count": 3,
        "Members@odata.nextLink": f"{foreign}{OEM}?$skip=2&$top=2",
    }
    page = read(DEVICES + first)
    assert page["Members"] == [_link(f"{DEVICES}/{i}") for i in (2, 4)]
    assert page["Members@odata.count"] == 3
    assert not any(path == OEM or path.startswith("https:") for path in seen)


def test_opaque_cursor_with_numeric_offsets_keeps_server_membership(endpoint):
    docs, seen, read = endpoint
    _grouped_oem_devices(docs)
    first = "?$skip=0&$top=2"
    cursor = "?%24skiptoken=a%2Bb%3D&$skip=2&$top=2"
    docs[OEM + first] = {
        **_collection(OEM, 2, 4),
        "Members@odata.count": 3,
        "Members@odata.nextLink": OEM + cursor + "&$expand=.",
    }
    docs[OEM + cursor] = {**_collection(OEM, 8), "Members@odata.count": 3}
    page = read(DEVICES + first)
    assert page["Members@odata.nextLink"] == DEVICES + cursor + "&$expand=."
    last = read(page["Members@odata.nextLink"])
    assert last["Members"] == [_link(DEVICES + "/8")]
    assert last["Members@odata.count"] == page["Members@odata.count"] == 3
    assert OEM + cursor in seen and OEM not in seen


@pytest.mark.parametrize("opaque", [True, False])
def test_server_continuations_survive_when_offsets_cannot_be_grouped(endpoint, opaque):
    docs, seen, read = endpoint
    _grouped_oem_devices(docs)
    query = "?$skip=0&$top=1"
    continuation = "?$skiptoken=a%2Bb%3D" if opaque else "?$skip=1&$top=1"
    docs[OEM + query] = {
        **_collection(OEM, 2),
        "Members@odata.count": 3,
        "Members@odata.nextLink": OEM + continuation,
    }
    if not opaque:
        docs[OEM] = docs[OEM + query]
    page = read(DEVICES + query)
    assert page["Members"] == [_link(DEVICES + "/2")]
    assert page["Members@odata.count"] == 3
    assert page["Members@odata.nextLink"] == DEVICES + continuation
    assert f"{OEM}/2" not in seen


def test_complete_chassis_page_counts_only_device_links(endpoint):
    docs, _, read = endpoint
    docs[CARDS] = _collection(CARDS, 2, 4, 8)
    docs[CARDS]["Members"][1] = {}
    docs[CARDS + "?$top=100"] = docs[CARDS]
    page = read(DEVICES + "?$top=100")
    assert page["Members"] == [_link(f"{DEVICES}/{i}") for i in (2, 8)]
    assert page["Members@odata.count"] == read(DEVICES)["Members@odata.count"] == 2


@pytest.mark.parametrize(
    "annotation",
    [
        {"@odata.type": "#OtherCollection.OtherCollection"},
        {"@odata.id": "/redfish/v1/Systems/8/PCIDevices"},
        {"@odata.id": OEM + "?$skip=2&$top=1"},
        {"@odata.id": OEM + "?$skip=1&$top=1&cursor=opaque"},
    ],
)
def test_unrelated_oem_page_cannot_be_replaced_by_a_group(endpoint, annotation):
    docs, seen, read = endpoint
    _grouped_oem_devices(docs)
    query = "?$skip=1&$top=1"
    docs[OEM + query] = {
        **_collection(OEM, 4),
        "Members@odata.count": 3,
        **annotation,
    }
    page = read(DEVICES + query)
    assert page["Members"] == [_link(f"{DEVICES}/4")]
    assert page["Members@odata.count"] == 3
    assert OEM not in seen


@pytest.mark.parametrize("unpaged", [404, 403, TimeoutError()])
def test_oem_page_without_a_complete_source_is_not_sliced_twice(endpoint, unpaged):
    docs, _, read = endpoint
    docs[CARDS] = _collection(CARDS)
    docs[OEM] = unpaged
    query = "?$skip=1&$top=1"
    docs[OEM + query] = _collection(OEM, 4)
    page = read(DEVICES + query)
    assert page["Members"] == [_link(f"{DEVICES}/4")]
    assert page["Members@odata.count"] == 1


@pytest.mark.parametrize(
    "query", ["?$skiptoken=a%2Bb%3D&$top=2", "?page=2", "?$skip=-1", "?$top=1&$top=2"]
)
def test_unsupported_oem_page_never_restarts_collection(endpoint, query):
    docs, seen, read = endpoint
    docs[CARDS] = _collection(CARDS)
    docs[OEM] = _collection(OEM, 2)
    docs[f"{OEM}/2"] = _oem_card(2, 1, 0, "Port A")
    for suffix in ("", "/2/PCIeFunctions"):
        read(DEVICES + suffix + query, expected_status=404)
        assert OEM + suffix + query in seen
    assert OEM not in seen


@pytest.mark.parametrize("suffix", ["", "/2/PCIeFunctions"])
def test_denied_oem_page_is_never_synthesized(endpoint, suffix):
    docs, seen, read = endpoint
    docs[CARDS] = _collection(CARDS)
    docs[OEM] = _collection(OEM, 2)
    docs[f"{OEM}/2"] = _oem_card(2, 1, 0, "Port A")
    docs[OEM + suffix + "?$top=10"] = 403
    read(DEVICES + suffix + "?$top=10", expected_status=403)
    assert OEM not in seen


@pytest.mark.parametrize(
    "failure,status", [(403, 403), (503, 503), (TimeoutError(), 503)]
)
def test_failed_unpaged_functions_cannot_justify_a_synthetic_page(
    endpoint, failure, status
):
    docs, seen, read = endpoint
    docs[CARDS] = _collection(CARDS)
    docs[OEM] = _collection(OEM, 2)
    docs[f"{OEM}/2"] = _oem_card(2, 1, 0, "Port A")
    docs[f"{OEM}/2/PCIeFunctions"] = failure
    read(f"{DEVICES}/2/PCIeFunctions?$top=10", expected_status=status)
    assert OEM not in seen


@pytest.mark.parametrize("collection", [DEVICES, CARDS, OEM])
@pytest.mark.parametrize(
    "query",
    [
        "?page=2",
        "?$skip=1&$top=1",
        "?%24skiptoken=a%2Bb%3D",
        "?cursor=abc",
        "?$skipToken=a%2Fb",
        "?page=2&cursor=abc",
        "?$skip=1&cursor=abc",
        "?%24skipToken=a%2Fb&opaque=1+2&opaque=%2B",
    ],
)
def test_paged_device_collection_preserves_backend_total(endpoint, collection, query):
    docs, seen, read = endpoint
    if collection == DEVICES:
        docs[SYSTEM]["PCIeDevices"] = [_link(DEVICES + "/3")]
    elif collection == OEM:
        docs[CARDS] = _collection(CARDS)
    docs[collection] = {
        **_collection(collection, 3),
        "Members@odata.count": 2,
        "Members@odata.nextLink": collection + query,
    }
    docs[collection + query] = {
        **_collection(collection, 4),
        "Members@odata.count": 2,
    }
    page = read(DEVICES)
    assert page["Members@odata.count"] == 2
    assert page["Members@odata.nextLink"] == DEVICES + query
    following = read(page["Members@odata.nextLink"])
    assert following["Members"] == [_link(DEVICES + "/4")]
    assert following["Members@odata.count"] == 2
    assert "Members@odata.nextLink" not in following
    selected = read(DEVICES + query + "&$select=Members&$expand=Links")
    assert selected["Members"] == following["Members"]
    assert "Name" not in selected
    assert seen.count(collection + query) == 2


@pytest.mark.parametrize("collection", [DEVICES, CARDS, OEM])
@pytest.mark.parametrize("ids", [(), (3, 4)])
def test_page_preserves_explicit_total_when_every_member_fits(
    endpoint, collection, ids
):
    docs, _, read = endpoint
    if collection == DEVICES:
        docs[SYSTEM]["PCIeDevices"] = [_link(DEVICES + "/3")]
    elif collection == OEM:
        docs[CARDS] = _collection(CARDS)
    # The BMC serves this page even when the unpaged collection is missing.
    docs[collection + "?$top=100"] = _collection(collection, *ids)
    page = read(DEVICES + "?$top=100")
    assert page["Members@odata.count"] == len(ids)
    assert page["Members"] == [_link(f"{DEVICES}/{i}") for i in ids]


@pytest.mark.parametrize("root", [CARDS, OEM])
@pytest.mark.parametrize("query", ["?$top=100", "?%24skiptoken=a%2Bb"])
def test_page_only_collection_and_members_use_the_same_source(endpoint, root, query):
    docs, seen, read = endpoint
    docs[CARDS] = docs[OEM] = 404
    docs[root + query] = _collection(root, 3, 4)
    docs[OEM + "/3"] = _oem_card(3, 1, 0, "OEM device")
    docs[CARDS + "/3"] = {
        **_link(CARDS + "/3"),
        "Id": "3",
        "Name": "Chassis device",
    }
    for source, index in ((CARDS, 7), (OEM, 8)):
        path = source + "/3/PCIeFunctions"
        docs[path] = _collection(path, index)
        docs[f"{path}/{index}"] = {**_link(f"{path}/{index}"), "Id": str(index)}

    page = read(DEVICES + query)
    card = page["Members"][0]["@odata.id"]
    assert card == DEVICES + "/3"
    assert read(card)["Name"] == ("Chassis device" if root == CARDS else "OEM device")
    functions = card + "/PCIeFunctions"
    index = "7" if root == CARDS else "8"
    assert read(functions)["Members"] == [_link(functions + "/" + index)]
    assert read(functions + "/" + index)["Id"] == index
    if root == CARDS:
        assert OEM + "/3" not in seen


def test_page_source_does_not_cross_clients_systems_or_chassis():
    from normalizers.systems.pci_devices import _hpe_membership as membership

    class Client:
        pass

    a, b = Client(), Client()
    device = DEVICES + "/3"
    membership.note_device_page(a, DEVICES, CARDS, OEM, _collection(OEM, 3))
    assert membership.page_uses_chassis(a, device, CARDS) is False
    assert membership.page_uses_chassis(b, device, CARDS) is None
    assert membership.page_uses_chassis(a, device.replace("/7/", "/6/"), CARDS) is None
    assert (
        membership.page_uses_chassis(a, device, CARDS.replace("Blade-A", "Blade-B"))
        is None
    )
    # An invalid page cannot replace the previously verified source.
    for invalid in (_collection(OEM, 3), _collection(CARDS, 3, 3), {"error": {}}):
        membership.note_device_page(a, DEVICES, CARDS, CARDS, invalid)
    assert membership.page_uses_chassis(a, device, CARDS) is False


@pytest.mark.parametrize("root,other", [(CARDS, OEM), (OEM, CARDS)])
@pytest.mark.parametrize("origin", ["recent", "expired", "unknown"])
@pytest.mark.parametrize(
    "failure,status",
    [
        (401, 401),
        (403, 403),
        (429, 429),
        (503, 503),
        (TimeoutError(), 503),
        ({"error": {"code": "unavailable"}}, 502),
        ({"Members": [_link("/elsewhere/3")]}, 502),
        ("partial", 502),
    ],
)
def test_failed_device_list_cannot_switch_a_card_or_its_functions(
    endpoint, monkeypatch, root, other, origin, failure, status
):
    from normalizers.systems.pci_devices import _hpe_membership as membership

    now = 10.0
    monkeypatch.setattr(membership, "monotonic", lambda: now)
    docs, _, read = endpoint
    docs[CARDS] = docs[OEM] = 404
    docs[root + "?p=2"] = _collection(root, 3)
    docs[CARDS + "/3"] = {**_link(CARDS + "/3"), "Id": "3", "Name": "Chassis"}
    docs[OEM + "/3"] = _oem_card(3, 5, 0, "OEM")
    for source, name in ((CARDS, "Chassis"), (OEM, "OEM")):
        path = source + "/3/PCIeFunctions"
        docs[path] = {**_collection(path, 7), "Name": name}
        docs[path + "/7"] = {**_link(path + "/7"), "Id": "7", "Name": name}
    card = DEVICES + "/3"
    if origin != "unknown":
        assert read(DEVICES + "?p=2")["Members"] == [_link(card)]
    if origin == "expired":
        now += 61
    docs[other] = (
        {
            **_collection(other, 4),
            "Members@odata.count": 2,
            "Members@odata.nextLink": other + "?p=3",
        }
        if failure == "partial"
        else failure
    )
    for suffix in ("", "/PCIeFunctions", "/PCIeFunctions/7"):
        if origin == "recent":
            assert read(card + suffix)["Name"] == (
                "Chassis" if root == CARDS else "OEM"
            )
        else:
            assert "error" in read(card + suffix, expected_status=status)


@pytest.mark.parametrize("root,other", [(CARDS, OEM), (OEM, CARDS)])
def test_working_page_replaces_an_older_hint_even_if_its_full_list_fails(
    endpoint, root, other
):
    docs, seen, read = endpoint
    docs[CARDS] = docs[OEM] = 404
    docs[CARDS + "/3"] = {**_link(CARDS + "/3"), "Id": "3", "Name": "Chassis"}
    docs[OEM + "/3"] = _oem_card(3, 5, 0, "OEM")
    docs[other + "?p=2"] = _collection(other, 3)
    card = read(DEVICES + "?p=2")["Members"][0]["@odata.id"]
    assert read(card)["Name"] == ("Chassis" if other == CARDS else "OEM")
    docs[root] = 503
    docs[root + "?p=3"] = _collection(root, 3)
    assert read(DEVICES + "?p=3")["Members"] == [_link(card)]
    assert read(card)["Name"] == ("Chassis" if root == CARDS else "OEM")
    assert seen.count(root + "?p=3") == 1
    assert other + "?p=3" not in seen
    docs[other + "?p=4"] = _collection(other, 4)
    read(DEVICES + "?p=4", expected_status=503)
    assert other + "?p=4" not in seen


@pytest.mark.parametrize("root,other", [(CARDS, OEM), (OEM, CARDS)])
@pytest.mark.parametrize("prior_page", [False, True])
@pytest.mark.parametrize("continuation", ["Members@odata.nextLink", "@odata.nextLink"])
def test_first_device_page_owns_only_the_members_it_returns(
    endpoint, root, other, prior_page, continuation
):
    docs, seen, read = endpoint
    docs[CARDS] = docs[OEM] = 404
    for i in (3, 5):
        docs[f"{CARDS}/{i}"] = {
            **_link(f"{CARDS}/{i}"),
            "Id": str(i),
            "Name": "Chassis",
        }
        docs[f"{OEM}/{i}"] = _oem_card(i, i, 0, "OEM")
    for source, name in ((CARDS, "Chassis"), (OEM, "OEM")):
        path = source + "/3/PCIeFunctions"
        docs[path] = {**_collection(path, 7), "Name": name}
        docs[path + "/7"] = {**_link(path + "/7"), "Id": "7", "Name": name}
    if prior_page:
        docs[other + "?p=2"] = _collection(other, 3, 5)
        read(DEVICES + "?p=2")
    docs[root] = {
        **_collection(root, 3),
        "Members@odata.count": 2,
        continuation: root + "?p=2",
    }
    seen.clear()
    page = read(DEVICES)
    assert seen == [SYSTEM, CARDS] + ([OEM] if root == OEM else [])
    assert page[continuation] == DEVICES + "?p=2"
    card = page["Members"][0]["@odata.id"]
    for suffix in ("", "/PCIeFunctions", "/PCIeFunctions/7"):
        assert read(card + suffix)["Name"] == ("Chassis" if root == CARDS else "OEM")
    if prior_page:
        assert read(DEVICES + "/5")["Name"] == ("Chassis" if other == CARDS else "OEM")
    else:
        read(DEVICES + "/5", expected_status=502)


@pytest.mark.parametrize("query", ["", "?p=1"])
@pytest.mark.parametrize(
    "invalid",
    [
        {"Members@odata.count": 0},
        {"Members@odata.count": True},
        {"Members@odata.count": "3"},
        {"Members@odata.nextLink": "/redfish/v1/Chassis/Other/PCIeDevices?p=2"},
        {"@odata.type": "#DriveCollection.DriveCollection"},
        {"Members": [_link(CARDS + "/3"), _link(OEM + "/4")]},
    ],
)
def test_invalid_device_page_cannot_replace_a_known_source(endpoint, query, invalid):
    docs, _, read = endpoint
    docs[CARDS] = docs[OEM] = 404
    docs[OEM + "?p=2"] = _collection(OEM, 3)
    docs[OEM + "/3"] = _oem_card(3, 1, 0, "OEM")
    docs[CARDS + "/3"] = {**_link(CARDS + "/3"), "Id": "3", "Name": "Chassis"}
    read(DEVICES + "?p=2")
    docs[CARDS + query] = {
        **_collection(CARDS, 3),
        "Members@odata.count": 3,
        "Members@odata.nextLink": CARDS + "?p=2",
        **invalid,
    }
    read(DEVICES + query)
    assert read(DEVICES + "/3")["Name"] == "OEM"


def test_expired_oem_page_cannot_fall_through_to_a_namesake(endpoint, monkeypatch):
    from normalizers.systems.pci_devices import _hpe_membership as membership

    now = 10.0
    monkeypatch.setattr(membership, "monotonic", lambda: now)
    docs, seen, read = endpoint
    docs[CARDS] = docs[OEM] = 404
    docs[OEM + "?$top=5"] = _collection(OEM, 3)
    docs[OEM + "/3"] = _oem_card(3, 5, 0, "OEM")
    docs[CARDS + "/3"] = {**_link(CARDS + "/3"), "Id": "3", "Name": "Chassis"}
    card = read(DEVICES + "?$top=5")["Members"][0]["@odata.id"]
    assert read(card)["Name"] == "OEM"
    docs[OEM + "/3"] = 503
    now += 61
    seen.clear()
    for suffix in ("", "/PCIeFunctions", "/PCIeFunctions/1"):
        read(card + suffix, expected_status=503)
    assert seen.count(CARDS + "/3") == seen.count(OEM + "/3") == 3
    assert all("PCIeFunctions" not in path for path in seen)


def test_page_source_is_replaced_and_expires(endpoint, monkeypatch):
    from normalizers.systems.pci_devices import _hpe_membership as membership

    now = 10.0
    monkeypatch.setattr(membership, "monotonic", lambda: now)
    docs, _, read = endpoint
    docs[CARDS] = docs[OEM] = 404
    docs[OEM + "?p=2"] = _collection(OEM, 3)
    docs[OEM + "/3"] = _oem_card(3, 1, 0, "OEM")
    docs[CARDS + "/3"] = {**_link(CARDS + "/3"), "Id": "3", "Name": "Chassis"}
    card = DEVICES + "/3"
    read(card, expected_status=502)
    read(DEVICES + "?p=2")
    assert read(card)["Name"] == "OEM"
    docs[CARDS + "?p=3"] = _collection(CARDS, 4)
    read(DEVICES + "?p=3")
    assert read(card)["Name"] == "OEM"
    docs[CARDS + "?p=4"] = _collection(CARDS, 3)
    read(DEVICES + "?p=4")
    assert read(card)["Name"] == "Chassis"
    now += 61
    read(card, expected_status=502)
    read(DEVICES + "?p=2")
    docs[CARDS] = _collection(CARDS, 3)
    assert read(card)["Name"] == "Chassis"
    docs[CARDS] = 404
    read(card, expected_status=502)


@pytest.mark.parametrize("suffix", ["?$top=2", "/2"])
@pytest.mark.parametrize("status", [403, 429, 503])
def test_page_only_origin_never_retries_denied_chassis_get(endpoint, suffix, status):
    docs, seen, read = endpoint
    docs[CARDS] = docs[OEM] = 404
    docs[CARDS + suffix] = status
    docs[OEM + suffix] = _oem_card(2, 1, 0, "Unrelated")
    read(DEVICES + suffix, expected_status=status)
    assert OEM + suffix not in seen
    assert seen.count(CARDS + suffix) == 1


def test_incomplete_oem_device_page_does_not_claim_a_group_total(endpoint):
    docs, _, read = endpoint
    docs[CARDS] = _collection(CARDS)
    docs[OEM] = {**_collection(OEM, 2), "Members@odata.nextLink": "?page=2"}
    page = read(DEVICES)
    assert page["Members@odata.nextLink"] == "?page=2"
    assert "Members@odata.count" not in page


@pytest.mark.parametrize("start", [SYSTEM, DEVICES, DEVICES + "?$top=1"])
def test_incomplete_oem_list_withholds_unverifiable_links_until_recovery(
    endpoint, start
):
    docs, seen, read = endpoint
    docs[CARDS] = _collection(CARDS)
    docs[OEM] = {
        **_collection(OEM, 2),
        "Members@odata.count": 3,
        "Members@odata.nextLink": OEM + "?p=2",
    }
    docs[OEM + "?$top=1"] = {**docs[OEM], "Members@odata.nextLink": OEM + "?$skip=1"}
    docs[OEM + "?p=2"] = {**_collection(OEM, 4, 6), "Members@odata.count": 3}
    for i in (2, 4, 6):
        docs[f"{OEM}/{i}"] = _oem_card(i, i, 0, f"Card {i}")
    native = OEM + "/6/PCIeFunctions"
    docs[OEM + "/6"]["PCIeFunctions"] = _link(native)
    docs[native] = _collection(native, 8)

    read(start)
    seen.clear()
    assert "PCIeFunctions" not in read(DEVICES + "/2")
    assert OEM not in seen
    following = read(DEVICES + "?p=2")
    assert following["Members"] == [_link(DEVICES + "/4"), _link(DEVICES + "/6")]
    assert "PCIeFunctions" not in read(DEVICES + "/4?$select=PCIeFunctions")
    advertised = read(DEVICES + "/6")["PCIeFunctions"]["@odata.id"]
    assert read(advertised)["Members"] == [_link(advertised + "/8")]
    for i in (2, 4):
        read(f"{DEVICES}/{i}/PCIeFunctions", expected_status=404)

    docs[OEM] = _collection(OEM, 2, 4, 6)
    read(DEVICES)
    for i in (2, 4):
        link = read(f"{DEVICES}/{i}")["PCIeFunctions"]["@odata.id"]
        assert read(link)["Members"] == [_link(link + "/1")]
