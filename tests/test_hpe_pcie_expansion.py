# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Asama Inc.

"""PCIe links returned by a live HPE ComputerSystem read and their backing resources."""

import json
from unittest.mock import Mock
from urllib.parse import parse_qs

import pytest
import requests

from redpool.cache import InMemoryCache
from redpool.proxy import RedfishProxy, ServerMetadata
from redpool.redfish_client import _static_response_for_get

SYSTEM = "/redfish/v1/Systems/7"
CHASSIS = "/redfish/v1/Chassis/Blade-A"
CARDS = f"{CHASSIS}/PCIeDevices"
DEVICES = f"{SYSTEM}/PCIeDevices"
OEM = f"{SYSTEM}/PCIDevices"


def _link(path):
    return {"@odata.id": path}


def _collection(path, *ids):
    return {
        "@odata.id": path,
        "Members": [_link(f"{path}/{i}") for i in ids],
        "Members@odata.count": len(ids),
    }


def _system(system=SYSTEM, chassis=CHASSIS):
    return {
        "@odata.id": system,
        "@odata.type": "#ComputerSystem.v1_10_0.ComputerSystem",
        "Id": system.rsplit("/", 1)[1],
        "Name": "Computer System",
        "Links": {"Chassis": [_link(chassis)]},
        "Oem": {"Hpe": {"Links": {"PCIDevices": _link(f"{system}/PCIDevices")}}},
    }


@pytest.fixture(params=["endpoint", "generator"])
def endpoint(monkeypatch, request):
    documents = {SYSTEM: _system()}
    seen = []

    def get(path, *_, **__):
        seen.append(path)
        base, _, query = path.partition("?")
        if path not in documents and set(parse_qs(query)) == {"$select"}:
            path = base  # iLO may ignore projections and return the full resource.
        response = documents.get(path, 404)
        if isinstance(response, Exception):
            raise response
        if isinstance(response, int):
            return Mock(status=response, text="", dict={}, getheader=lambda _: None)
        return _static_response_for_get(path, (json.dumps(response), None))

    client = Mock(base_url="https://bmc.example.com")
    client.get_base_url.return_value = client.base_url
    client.get.side_effect = get
    meta = ServerMetadata(hostname="bmc.example.com", vendor="HPE", model="Test")
    proxy = RedfishProxy()
    proxy.objecttype_cache = InMemoryCache(ttl_seconds=60)
    if request.param == "generator":
        args = {"backend_client": client, "server_metadata": meta}
    else:
        monkeypatch.setattr(proxy, "_get_client_for_request", lambda *_: (client, meta))
        args = {"redfish_endpoint": client.base_url}

    def read(path=SYSTEM, *, expected_status=200):
        body, _, status, norm, _ = proxy.proxy_request(path, **args)
        assert status == expected_status
        if status == 200:
            assert norm == "normalized"
        return body

    return documents, seen, read


@pytest.mark.parametrize("field", ["PCIeDevices", "PCIeFunctions"])
@pytest.mark.parametrize("projected", [False, True])
def test_selected_native_page_keeps_its_continuation(endpoint, field, projected):
    docs, seen, read = endpoint
    member = f"{DEVICES}/2"
    if field == "PCIeFunctions":
        member += "/PCIeFunctions/1"
    page = {
        field: [_link(member)],
        f"{field}@odata.nextLink": SYSTEM + "?$skiptoken=page%2F2",
    }
    docs[SYSTEM].update({**page, f"{field}@odata.count": 2})
    url = SYSTEM + "?$select=" + field
    if projected:
        # Some controllers omit the selected property. The expander recovers
        # the first page from a second read of the complete system.
        docs[url] = _link(SYSTEM)
    selected = read(url)
    assert selected[field] == page[field]
    assert selected[f"{field}@odata.nextLink"] == page[f"{field}@odata.nextLink"]
    assert f"{field}@odata.count" not in selected
    assert not any("/PCI" in path for path in seen)


@pytest.mark.parametrize("field", ["PCIeDevices", "PCIeFunctions"])
@pytest.mark.parametrize("echo", [True, False])
@pytest.mark.parametrize(
    "cursor",
    ["$skiptoken=next", "%24skiptoken=a%2Bb%3D&cursor=x&cursor=y", "p=a//b/"],
)
def test_projected_native_recovery_reads_the_requested_page(
    endpoint, field, cursor, echo
):
    docs, seen, read = endpoint
    suffix = "/PCIeFunctions/1" if field == "PCIeFunctions" else ""
    key = f"{field}@odata.nextLink"
    first = [_link(f"{DEVICES}/1{suffix}")]
    last = [_link(f"{DEVICES}/2{suffix}")]
    query = f"?{cursor}&$select={field}&%24expand=."
    docs[SYSTEM].update({field: first, key: SYSTEM + query})
    page = read(SYSTEM + "?$select=" + field)
    assert page[field] == first
    assert page[key] == SYSTEM + query
    encoded = cursor.replace("//", "%2F%2F")
    second = SYSTEM + "?" + encoded
    requested = SYSTEM + query.replace("//", "%2F%2F")
    docs[requested] = _link(requested if echo else SYSTEM)
    docs[second] = {
        **_link(second if echo else SYSTEM),
        field: last,
        f"{field}@odata.count": 2,
    }
    seen.clear()
    recovered = read(page[key])
    assert recovered[field] == last
    assert key not in recovered and f"{field}@odata.count" not in recovered
    assert seen[-1] == second


@pytest.mark.parametrize("response", [403, 404, TimeoutError(), "wrong", "repeated"])
def test_unverified_continuation_does_not_restart_discovery(endpoint, response):
    docs, _, read = endpoint
    url = SYSTEM + "?$skiptoken=next&$select=PCIeDevices"
    docs[url] = _link(SYSTEM)
    docs[SYSTEM].update(
        {"PCIeDevices": [_link(DEVICES + "/1")], "PCIeDevices@odata.nextLink": url}
    )
    if response == "wrong":
        response = {**docs[SYSTEM], "@odata.id": SYSTEM + "?$skiptoken=other"}
    elif response == "repeated":
        response = docs[SYSTEM]
    docs[SYSTEM + "?$skiptoken=next"] = response
    body = read(url)
    assert "PCIeDevices" not in body
    assert "PCIeDevices@odata.nextLink" not in body


def test_chassis_order_and_scope_across_systems(endpoint):
    docs, seen, read = endpoint
    first = f"{CARDS}/80/PCIeFunctions"
    second = f"{CARDS}/2/PCIeFunctions"
    docs[CARDS] = _collection(CARDS, 80, 2)
    docs[first] = _collection(first, 9, 3)
    docs[second] = _collection(second, 7)

    system = read()
    assert system["PCIeDevices"] == [_link(f"{DEVICES}/80"), _link(f"{DEVICES}/2")]
    assert system["PCIeFunctions"] == [
        _link(f"{DEVICES}/80/PCIeFunctions/9"),
        _link(f"{DEVICES}/80/PCIeFunctions/3"),
        _link(f"{DEVICES}/2/PCIeFunctions/7"),
    ]
    assert system["PCIeFunctions@odata.count"] == 3
    assert [p for p in seen if "/PCI" in p] == [CARDS, first, second]
    assert read(f"{DEVICES}/80/PCIeFunctions")["Members"] == system["PCIeFunctions"][:2]

    other = "/redfish/v1/Systems/8"
    chassis = "/redfish/v1/Chassis/Blade-B"
    cards = f"{chassis}/PCIeDevices"
    functions = f"{cards}/80/PCIeFunctions"
    docs[other] = _system(other, chassis)
    docs[cards] = _collection(cards, 80)
    docs[functions] = _collection(functions)
    seen.clear()
    system = read(other)
    assert system["PCIeDevices"] == [_link(f"{other}/PCIeDevices/80")]
    assert system["PCIeFunctions"] == []
    assert system["PCIeFunctions@odata.count"] == 0
    assert [p for p in seen if "/PCI" in p] == [cards, functions]


def _oem_card(member, bus, function, name):
    return {
        "@odata.id": f"{OEM}/{member}",
        "@odata.type": "#HpeServerPciDevice.v1_0_0.HpeServerPciDevice",
        "Id": str(member),
        "Name": name,
        "SegmentNumber": 0,
        "BusNumber": bus,
        "DeviceNumber": 0,
        "FunctionNumber": function,
    }


@pytest.mark.parametrize(
    "chassis_cards",
    [_collection(CARDS), 404, {"Members": [_link(""), {}]}],
    ids=["empty", "missing", "blank-ids"],
)
def test_oem_ordinals_match_collection_and_function_reads(endpoint, chassis_cards):
    docs, seen, read = endpoint
    docs[CARDS] = chassis_cards
    docs[OEM] = _collection(OEM, 20, 3, 81)
    docs[f"{OEM}/20"] = _oem_card(20, 4, 0, "Storage")
    docs[f"{OEM}/3"] = _oem_card(3, 8, 7, "Port B")
    docs[f"{OEM}/81"] = _oem_card(81, 8, 1, "Port A")
    # Detail reads must use the same FunctionNumber that orders the group.
    docs[f"{OEM}/81"]["Oem"] = {"Hpe": {"FunctionNumber": 9}}

    system = read()
    assert [p for p in seen if "/PCI" in p] == [
        CARDS,
        OEM,
        f"{OEM}/20",
        f"{OEM}/3",
        f"{OEM}/81",
    ]
    assert system["PCIeDevices"] == [_link(f"{DEVICES}/3"), _link(f"{DEVICES}/20")]
    ports = f"{DEVICES}/3/PCIeFunctions"
    storage = f"{DEVICES}/20/PCIeFunctions"
    assert system["PCIeFunctions"] == [
        _link(f"{ports}/1"),
        _link(f"{ports}/2"),
        _link(f"{storage}/1"),
    ]
    assert system["PCIeFunctions@odata.count"] == 3
    seen.clear()
    devices = read(DEVICES)
    assert devices["Members"] == system["PCIeDevices"]
    assert devices["Members@odata.count"] == 2
    assert seen.count(CARDS) == seen.count(OEM) == 1
    assert read(f"{DEVICES}/3")["PCIeFunctions"] == _link(ports)
    assert read(ports)["Members"] + read(storage)["Members"] == system["PCIeFunctions"]
    for path, ordinal, number, name in [
        (ports, 1, 1, "Port A"),
        (ports, 2, 7, "Port B"),
        (storage, 1, 0, "Storage"),
    ]:
        member = read(f"{path}/{ordinal}")
        assert (member["Id"], member["FunctionId"], member["Name"]) == (
            str(ordinal),
            number,
            name,
        )
        assert member["Links"]["PCIeDevice"] == _link(path.rsplit("/", 1)[0])

    # An old direct URL for the secondary OEM record still resolves to
    # the same physical device's functions in canonical ordinal order.
    alias = read(f"{DEVICES}/81")
    assert alias["Id"] == "81"
    alias_functions = alias["PCIeFunctions"]["@odata.id"]
    assert read(alias_functions) == read(ports)
    for ordinal in (1, 2):
        assert read(f"{alias_functions}/{ordinal}") == read(f"{ports}/{ordinal}")


@pytest.mark.parametrize("failure", ["missing-number", "timeout"])
def test_one_incomplete_oem_record_preserves_other_devices(endpoint, failure):
    docs, _, read = endpoint
    docs[CARDS] = _collection(CARDS)
    docs[OEM] = _collection(OEM, 2, 4, 8)
    docs[f"{OEM}/2"] = _oem_card(2, 1, 0, "Storage")
    docs[f"{OEM}/8"] = _oem_card(8, 8, 3, "Network")
    slot = _oem_card(4, 4, 0, "Empty slot 3")
    del slot["FunctionNumber"]
    docs[f"{OEM}/4"] = slot if failure == "missing-number" else TimeoutError()

    system = read()
    assert system["PCIeDevices"] == [_link(f"{DEVICES}/{i}") for i in (2, 4, 8)]
    assert not system.get("PCIeFunctions")
    assert "PCIeFunctions@odata.count" not in system
    devices = read(DEVICES)
    assert devices["Members"] == system["PCIeDevices"]
    assert devices["Members@odata.count"] == len(devices["Members"]) == 3

    functions = f"{DEVICES}/8/PCIeFunctions"
    device = read(f"{DEVICES}/8")
    if failure == "missing-number":
        assert device["PCIeFunctions"] == _link(functions)
        assert "PCIeFunctions" not in read(f"{DEVICES}/4")
        assert read(functions)["Members"] == [_link(f"{functions}/1")]
        assert read(f"{functions}/1")["FunctionId"] == 3
    else:
        # An unreadable row could change the function order of either device.
        assert "PCIeFunctions" not in device
        read(functions, expected_status=503)
        read(f"{functions}/1", expected_status=503)
    expected = 503 if failure == "timeout" else 404
    read(f"{DEVICES}/4/PCIeFunctions", expected_status=expected)
    read(f"{DEVICES}/4/PCIeFunctions/1", expected_status=expected)


def test_missing_function_number_still_counts_the_device(endpoint):
    docs, _, read = endpoint
    docs[CARDS] = _collection(CARDS)
    docs[OEM] = _collection(OEM, 2)
    slot = _oem_card(2, 4, 0, "Empty slot")
    del slot["FunctionNumber"]
    docs[f"{OEM}/2"] = slot

    system = read()
    assert "PCIeFunctions@odata.count" not in system
    devices = read(DEVICES)
    assert devices["Members"] == system["PCIeDevices"] == [_link(f"{DEVICES}/2")]
    assert devices["Members@odata.count"] == 1
    read(f"{DEVICES}/2/PCIeFunctions", expected_status=404)


@pytest.mark.parametrize(
    "second",
    [
        {},
        {"Name": ["invalid"]},
        {"VendorID": 4, "PCIeFunctions": _link(f"{OEM}/4/PCIeFunctions")},
    ],
    ids=["synthetic", "malformed", "native"],
)
def test_duplicate_oem_address_blocks_synthetic_function(endpoint, second):
    docs, _, read = endpoint
    docs[CARDS] = _collection(CARDS)
    docs[OEM] = _collection(OEM, 2, 4)
    docs[f"{OEM}/2"] = _oem_card(2, 1, 0, "Storage")
    docs[f"{OEM}/4"] = {**_oem_card(4, 1, 0, "Port"), **second}
    native = f"{OEM}/4/PCIeFunctions"
    docs[native] = _collection(native, 5)

    system = read()
    assert not system.get("PCIeFunctions")
    assert "PCIeFunctions@odata.count" not in system
    read(f"{DEVICES}/2/PCIeFunctions", expected_status=404)
    read(f"{DEVICES}/2/PCIeFunctions/1", expected_status=404)
    if "PCIeFunctions" in second:
        path = f"{DEVICES}/4/PCIeFunctions"
        assert read(path)["Members"] == [_link(f"{path}/5")]


@pytest.mark.parametrize("source", [CARDS, OEM])
@pytest.mark.parametrize(
    ("failure", "status"),
    [
        (requests.Timeout(), 504),
        (requests.ConnectionError(), 502),
        (403, 403),
        (503, 503),
    ],
)
def test_unpaged_collection_reports_a_failed_read_once(
    endpoint, source, failure, status
):
    docs, seen, read = endpoint
    docs[CARDS] = 404
    docs[source] = failure
    read(DEVICES, expected_status=status)
    assert seen == ([SYSTEM, CARDS] if source == CARDS else [SYSTEM, CARDS, OEM])


@pytest.mark.parametrize("source", [CARDS, OEM])
def test_unpaged_collection_returns_the_discovery_response(endpoint, source):
    docs, seen, read = endpoint
    docs[CARDS] = 404
    docs[source] = _collection(source, 2)
    docs[OEM + "/2"] = _oem_card(2, 1, 0, "Storage")
    assert read(DEVICES)["Members"] == [_link(DEVICES + "/2")]
    assert seen.count(CARDS) == 1
    assert seen.count(OEM) == (1 if source == OEM else 0)


@pytest.mark.parametrize("unavailable", [SYSTEM, CARDS, "native-empty"])
def test_missing_device_route_does_not_retry_oem_alias(endpoint, unavailable):
    docs, seen, read = endpoint
    if unavailable == "native-empty":
        docs[SYSTEM]["PCIeDevices"] = []
        del docs[SYSTEM]["Oem"]
    else:
        docs[unavailable] = TimeoutError()
    docs[OEM] = _collection(OEM, 2)
    docs[f"{OEM}/2"] = _oem_card(2, 1, 0, "Storage")
    functions = f"{OEM}/2/PCIeFunctions"
    docs[functions] = _collection(functions, 6)

    status = 404 if unavailable == "native-empty" else 503
    if unavailable != CARDS:
        read(DEVICES, expected_status=status)
    read(f"{DEVICES}/2", expected_status=status)
    read(f"{DEVICES}/2/PCIeFunctions", expected_status=status)
    assert not any(path.startswith(OEM) for path in seen)


@pytest.mark.parametrize("ids", [[], [5, 2]])
def test_native_membership_is_authoritative(endpoint, ids):
    docs, seen, read = endpoint
    native = [_link(f"{DEVICES}/20/PCIeFunctions/{i}") for i in ids]
    docs[SYSTEM].update(
        {"PCIeFunctions": native, "PCIeFunctions@odata.count": len(ids)}
    )
    docs[CARDS] = _collection(CARDS, 20)
    system = read()
    assert system["PCIeFunctions"] == native
    assert system["PCIeFunctions@odata.count"] == len(ids)
    assert not any("PCIeFunctions" in p for p in seen)


@pytest.mark.parametrize("functions", [[], [_link(f"{CARDS}/3/PCIeFunctions/9")]])
def test_native_system_membership_does_not_hide_chassis_routes(endpoint, functions):
    docs, _, read = endpoint
    docs[SYSTEM]["PCIeFunctions"] = functions
    docs[CARDS] = _collection(CARDS, 3)
    path = f"{CARDS}/3/PCIeFunctions"
    docs[path] = _collection(path, 9)
    assert read()["PCIeFunctions"] == functions
    assert read(f"{DEVICES}/3/PCIeFunctions")["Members"] == [
        _link(f"{DEVICES}/3/PCIeFunctions/9")
    ]


def test_chassis_members_beyond_native_links_keep_their_own_routes(endpoint):
    docs, _, read = endpoint
    docs[SYSTEM]["PCIeDevices"] = [_link(f"{CARDS}/3")]
    docs[CARDS] = _collection(CARDS, 3, 4)
    functions = f"{CARDS}/4/PCIeFunctions"
    docs[functions] = _collection(functions, 9)
    docs[OEM] = _collection(OEM, 4, 5)
    docs[f"{OEM}/4"] = _oem_card(4, 1, 0, "Storage")
    docs[f"{OEM}/5"] = _oem_card(5, 2, 0, "Network")

    assert read(DEVICES)["Members"] == [_link(f"{DEVICES}/{i}") for i in (3, 4)]
    path = f"{DEVICES}/4/PCIeFunctions"
    assert read(path)["Members"] == [_link(f"{path}/9")]
    assert read(f"{DEVICES}/5/PCIeFunctions/1")["Name"] == "Network"


def test_native_function_parent_wins_only_for_that_device(endpoint):
    docs, _, read = endpoint
    path = f"{DEVICES}/3/PCIeFunctions"
    docs[SYSTEM]["PCIeFunctions"] = [_link(path + "/88")]
    docs[path] = _collection(path, 88)
    docs[CARDS] = _collection(CARDS, 3, 4)
    for card in (3, 4):
        functions = f"{CARDS}/{card}/PCIeFunctions"
        docs[functions] = _collection(functions, 1)
    assert read(path)["Members"] == [_link(path + "/88")]
    assert read(f"{DEVICES}/4/PCIeFunctions")["Members"] == [
        _link(f"{DEVICES}/4/PCIeFunctions/1")
    ]


def test_mixed_firmware_direct_oem_rows_have_individual_functions(endpoint):
    docs, seen, read = endpoint
    docs[CARDS] = _collection(CARDS, 80)
    docs[OEM] = _collection(OEM, 2, 4)
    docs[f"{OEM}/2"] = _oem_card(2, 1, 0, "Port A")
    docs[f"{OEM}/4"] = _oem_card(4, 1, 1, "Port B")
    for device, name in [(2, "Port A"), (4, "Port B")]:
        parent = f"{DEVICES}/{device}"
        row = read(parent)
        assert (row["Id"], row["@odata.id"]) == (str(device), parent)
        path = f"{parent}/PCIeFunctions"
        seen.clear()
        collection = read(path)
        assert [p for p in seen if p.startswith(OEM)] == [
            f"{OEM}/{device}/PCIeFunctions",
            OEM,
            f"{OEM}/{device}",
        ]
        assert collection["Members"] == [_link(f"{path}/1")]
        assert collection["Members@odata.count"] == 1
        assert read(f"{path}/1")["Name"] == name
    assert not any("/80/PCIeFunctions" in request for request in seen)


@pytest.mark.parametrize(
    "annotation", [{"Chassis@odata.count": 3}, {"Chassis@odata.nextLink": "?page=2"}]
)
def test_partial_chassis_metadata_blocks_singleton_fallback(endpoint, annotation):
    docs, seen, read = endpoint
    docs[SYSTEM]["Links"] = annotation
    docs["/redfish/v1/Chassis"] = _collection("/redfish/v1/Chassis", "Blade-A")
    docs[CARDS] = _collection(CARDS, 3)
    assert "PCIeFunctions@odata.count" not in read()
    assert "/redfish/v1/Chassis" not in seen
    assert CARDS not in seen


@pytest.mark.parametrize("source", [OEM, CARDS, DEVICES])
@pytest.mark.parametrize("suffix", ["/2", "/2/PCIeFunctions/2"])
@pytest.mark.parametrize("field", ["Id", "@odata.id"])
def test_wrong_member_is_never_served_at_another_id(endpoint, source, suffix, field):
    docs, seen, read = endpoint
    if source == DEVICES:
        docs[SYSTEM]["PCIeDevices"] = [_link(f"{DEVICES}/2")]
    docs[CARDS] = _collection(CARDS, 2) if source == CARDS else _collection(CARDS)
    requested = source + suffix
    body = {"@odata.id": requested, "Id": "2"}
    body[field] = "4" if field == "Id" else requested[:-1] + "4"
    docs[requested] = body
    assert read(DEVICES + suffix, expected_status=502) is None
    assert seen.count(requested) == 1


@pytest.mark.parametrize(
    "uri",
    [
        OEM + "/2?foo=2",
        OEM[1:] + "/2",
        "https://bmc.example.com" + OEM + "/2/",
    ],
)
def test_known_oem_member_uses_a_local_path_for_function_links(endpoint, uri):
    docs, _, read = endpoint
    docs[CARDS] = _collection(CARDS)
    docs[OEM] = _collection(OEM, 2)
    docs[OEM + "/2"] = {**_oem_card(2, 1, 0, "Storage"), "@odata.id": uri}
    member = read(DEVICES + "/2")
    assert member["@odata.id"] == DEVICES + "/2"
    assert member["PCIeFunctions"] == _link(DEVICES + "/2/PCIeFunctions")
    assert read(member["PCIeFunctions"]["@odata.id"])["Members"] == [
        _link(DEVICES + "/2/PCIeFunctions/1")
    ]


@pytest.mark.parametrize(
    "uri",
    [
        OEM[1:] + "/4",
        "https://bmc.example.com" + OEM + "/4",
        "https://other.example.com" + OEM + "/2",
    ],
)
def test_unrelated_member_uri_is_rejected_before_rewrite(endpoint, uri):
    docs, _, read = endpoint
    docs[CARDS] = _collection(CARDS)
    docs[OEM + "/2"] = {"@odata.id": uri, "Id": "2"}
    read(DEVICES + "/2", expected_status=502)


def test_native_system_device_still_uses_the_device_field_map(endpoint):
    docs, _, read = endpoint
    device = f"{DEVICES}/2"
    docs[SYSTEM]["PCIeDevices"] = [_link(device)]
    docs[DEVICES] = _collection(DEVICES, 2)
    docs[device] = {
        "@odata.id": device,
        "@odata.type": "#PCIeDevice.v1_9_0.PCIeDevice",
        "Id": "2",
        "Name": "Network",
        "LocationString": "Slot 1",
        "DeviceType": "Flexible LOM",
    }
    card = read(device)
    assert card["@odata.type"] == "#PCIeDevice.v1_14_0.PCIeDevice"
    assert card["Slot"]["Location"]["Info"] == "Slot 1"
    assert "LocationString" not in card
    assert "DeviceType" not in card


def test_native_device_link_uses_its_own_collection(endpoint):
    docs, seen, read = endpoint
    docs[SYSTEM]["PCIeDevices"] = [_link(f"{DEVICES}/4")]
    path = f"{DEVICES}/4/PCIeFunctions"
    docs[path] = _collection(path, 0, 5)
    system = read()
    assert system["PCIeFunctions"] == [_link(f"{path}/0"), _link(f"{path}/5")]
    assert system["PCIeFunctions@odata.count"] == 2
    assert [p for p in seen if "/PCI" in p] == [path]


@pytest.mark.parametrize("suffix", ["", "/"])
@pytest.mark.parametrize("root", [OEM, DEVICES])
def test_oem_card_with_native_functions_preserves_backend_ids(endpoint, suffix, root):
    docs, seen, read = endpoint
    path = f"{root}/2/PCIeFunctions"
    docs[CARDS] = _collection(CARDS)
    docs[OEM] = _collection(OEM, 2)
    docs[f"{OEM}/2"] = {
        **_oem_card(2, 1, 0, "Storage"),
        "PCIeFunctions": _link(path + suffix),
    }
    docs[path] = _collection(path, 9, 4)
    system = read()
    assert system["PCIeFunctions"] == [
        _link(f"{DEVICES}/2/PCIeFunctions/9"),
        _link(f"{DEVICES}/2/PCIeFunctions/4"),
    ]
    assert system["PCIeFunctions@odata.count"] == 2
    assert [p for p in seen if "PCIeFunctions" in p] == [path]
    assert read(f"{DEVICES}/2/PCIeFunctions")["Members"] == system["PCIeFunctions"]


@pytest.mark.parametrize("discovery", ["cold", "system", "device"])
@pytest.mark.parametrize("chassis_ids", [(), (80,)])
def test_oem_row_can_explicitly_name_its_public_function_source(
    endpoint, discovery, chassis_ids
):
    docs, seen, read = endpoint
    docs[CARDS] = _collection(CARDS, *chassis_ids)
    docs[OEM] = _collection(OEM, 2)
    card = f"{DEVICES}/2"
    functions = card + "/PCIeFunctions"
    docs[OEM + "/2"] = {
        **_oem_card(2, 1, 0, "Ethernet"),
        "PCIeFunctions": _link(functions),
    }
    docs[functions] = _collection(functions, 7)
    docs[functions + "/7"] = {**_link(functions + "/7"), "Id": "7", "Name": "Port 7"}
    if discovery == "system":
        read(SYSTEM)
    elif discovery == "device":
        assert read(card)["PCIeFunctions"] == _link(functions)
    seen.clear()
    assert read(functions)["Members"] == [_link(functions + "/7")]
    assert read(functions + "/7")["Name"] == "Port 7"
    page = functions + "?$skiptoken=x%2Fy"
    docs[page] = docs[functions]
    assert read(page + "&$select=Members")["Members"] == [_link(functions + "/7")]
    assert page in seen


@pytest.mark.parametrize("member", ["0", "Port-B"])
@pytest.mark.parametrize("page_only", [False, True])
def test_native_function_source_does_not_need_every_oem_row(
    endpoint, member, page_only
):
    docs, seen, read = endpoint
    docs[CARDS] = _collection(CARDS)
    docs[OEM] = (
        404
        if page_only
        else {**_collection(OEM, 1), "Members@odata.nextLink": OEM + "?p=2"}
    )
    docs[OEM + "?p=2"] = _collection(OEM, 2)
    functions = DEVICES + "/2/PCIeFunctions"
    docs[OEM + "/2"] = {
        **_oem_card(2, 1, 0, "Controller"),
        "PCIeFunctions": _link(functions),
    }
    docs[functions] = _collection(functions, member)
    path = f"{functions}/{member}"
    docs[path] = {**_link(path), "Id": member}
    page = DEVICES + "?p=2" if page_only else read(DEVICES)["Members@odata.nextLink"]
    assert read(page)["Members"] == [_link(DEVICES + "/2")]
    assert read(DEVICES + "/2")["PCIeFunctions"] == _link(functions)
    assert read(functions)["Members"] == [_link(path)]
    assert read(path)["Id"] == member
    assert OEM + "/1" not in seen


@pytest.mark.parametrize("status", [403, 429, 503])
def test_denied_oem_list_cannot_be_bypassed_through_parent(endpoint, status):
    docs, seen, read = endpoint
    docs[CARDS] = _collection(CARDS)
    docs[OEM] = status
    functions = DEVICES + "/2/PCIeFunctions"
    docs[OEM + "/2"] = {
        **_oem_card(2, 1, 0, "Controller"),
        "PCIeFunctions": _link(functions),
    }
    docs[functions] = _collection(functions, 7)
    read(functions, expected_status=status)
    assert OEM + "/2" not in seen and functions not in seen


@pytest.mark.parametrize(
    "query",
    [
        "?$format=json",
        "?%24format=application%2Fjson",
        "?$format=application/json;odata.metadata=minimal",
        "?%24format=Application%2FJSON%3B%20charset%3Dutf-8",
        "?_=1797567000000",
        "?cacheBust=123&$format=json",
    ],
)
def test_json_format_and_cache_busting_are_not_continuations(endpoint, query):
    docs, _, read = endpoint
    docs[SYSTEM + query] = docs[SYSTEM]
    docs[CARDS] = _collection(CARDS)
    docs[OEM] = _collection(OEM, 2)
    docs[OEM + "/2"] = _oem_card(2, 1, 0, "Controller")
    functions = DEVICES + "/2/PCIeFunctions"
    assert read(SYSTEM + query)["PCIeFunctions"] == [_link(functions + "/1")]
    assert read(functions + query)["Members"] == [_link(functions + "/1")]
    assert read(functions + "/1" + query)["@odata.id"] == functions + "/1"


@pytest.mark.parametrize("status", [403, 429, 503])
def test_unauthorized_or_failed_oem_function_read_never_falls_back(endpoint, status):
    docs, seen, read = endpoint
    docs[CARDS] = _collection(CARDS)
    docs[OEM] = _collection(OEM, 2)
    functions = DEVICES + "/2/PCIeFunctions"
    docs[OEM + "/2"] = {
        **_oem_card(2, 1, 0, "Controller"),
        "PCIeFunctions": _link(functions),
    }
    docs[OEM + "/2/PCIeFunctions"] = status
    docs[functions] = _collection(functions, 2)
    read(functions, expected_status=status)
    assert functions not in seen


@pytest.mark.parametrize("missing", [True, False], ids=["absent", "null"])
def test_system_path_identifies_native_chassis_when_id_is_missing(endpoint, missing):
    docs, _, read = endpoint
    if missing:
        del docs[SYSTEM]["Id"]
    else:
        docs[SYSTEM]["Id"] = None
    docs[CARDS] = _collection(CARDS, 2)
    path = f"{CARDS}/2/PCIeFunctions"
    docs[path] = _collection(path, 5)
    docs[path + "/5"] = {"Id": "5", "@odata.id": path + "/5"}
    link = f"{DEVICES}/2/PCIeFunctions/5"
    assert read()["PCIeFunctions"] == [_link(link)]
    assert read(link)["@odata.id"] == link


@pytest.mark.parametrize(
    "failure",
    [
        401,
        403,
        404,
        503,
        TimeoutError(),
        {"Members": "invalid"},
        {"Members": [], "Members@odata.nextLink": "?page=2"},
        {"Members": [], "Members@odata.count": 1},
        _collection(f"{CARDS}/4/PCIeFunctions", 1, 1),
        {"Members": [_link(f"{CARDS}/5/PCIeFunctions/1")]},
    ],
)
def test_incomplete_chassis_walk_does_not_publish_partial_count(endpoint, failure):
    docs, seen, read = endpoint
    docs[CARDS] = _collection(CARDS, 2, 4)
    first = f"{CARDS}/2/PCIeFunctions"
    second = f"{CARDS}/4/PCIeFunctions"
    docs[first] = _collection(first, 1)
    docs[second] = failure
    system = read()
    assert system["PCIeDevices"] == [_link(f"{DEVICES}/2"), _link(f"{DEVICES}/4")]
    assert not system.get("PCIeFunctions")
    assert "PCIeFunctions@odata.count" not in system
    assert [p for p in seen if "/PCI" in p] == [CARDS, first, second]


@pytest.mark.parametrize(
    "failure,status",
    [
        (403, 403),
        (TimeoutError(), 503),
        ({"Members": [_link(False)]}, 404),
        ({"Members": [_link("https://other.example.com/PCIeDevices/1")]}, 404),
        ({"Members": [_link(f"{CARDS}/2"), _link("")]}, 404),
        ({"Members": [], "Members@odata.nextLink": "?page=2"}, 404),
        ({"Members": [], "Members@odata.count": 1}, 404),
    ],
)
def test_failed_or_partial_chassis_discovery_cannot_use_oem(endpoint, failure, status):
    docs, seen, read = endpoint
    docs[CARDS] = failure
    docs[OEM] = _collection(OEM, 2)
    docs[f"{OEM}/2"] = _oem_card(2, 1, 0, "Storage")
    system = read()
    assert not system.get("PCIeFunctions")
    assert "PCIeFunctions@odata.count" not in system
    read(f"{DEVICES}/2/PCIeFunctions", expected_status=status)
    assert OEM not in seen


@pytest.mark.parametrize(
    ("path", "failure"),
    [
        (OEM, _collection(OEM, 2, 2)),
        (OEM, {**_collection(OEM, 2), "Members@odata.nextLink": "?page=2"}),
        (OEM, _collection(OEM, 2, "../other")),
        (f"{OEM}/4", 404),
        (f"{OEM}/4", {**_oem_card(4, 1, 0, "Port"), "VendorID": 5}),
        (
            f"{OEM}/4",
            {
                **_oem_card(4, 1, 1, "Port"),
                "@odata.type": "#HpeServerPciDevice.v_.HpeServerPciDevice",
            },
        ),
        (f"{OEM}/4", _oem_card(2, 3, 0, "Wrong ID")),
        (
            f"{OEM}/4",
            {
                **_oem_card(4, 1, 1, "Port"),
                "PCIeFunctions": _link(f"{OEM}/4/PCIeFunctions"),
            },
        ),
    ],
)
def test_ambiguous_discovery_does_not_synthesize_membership(endpoint, path, failure):
    docs, seen, read = endpoint
    docs[CARDS] = _collection(CARDS)
    docs[OEM] = _collection(OEM, 2, 4)
    docs[f"{OEM}/2"] = _oem_card(2, 1, 0, "Storage")
    docs[f"{OEM}/4"] = _oem_card(4, 1, 1, "Port")
    docs[path] = failure
    system = read()
    assert not system.get("PCIeFunctions")
    assert "PCIeFunctions@odata.count" not in system
    assert all(p in docs for p in seen if "/PCI" in p)


def test_chassis_blanks_preserve_devices_and_mixed_oem_routes(endpoint):
    docs, _, read = endpoint
    docs[CARDS] = {
        "Members": [
            {},
            _link(f"{CARDS}/8"),
            _link(" "),
            _link(f"{CARDS}/2"),
            _link(None),
        ],
        "Members@odata.count": 5,
    }
    for card in (8, 2):
        path = f"{CARDS}/{card}/PCIeFunctions"
        docs[path] = _collection(path, 7)
        docs[f"{path}/7"] = {"@odata.id": f"{path}/7", "Id": "7"}
    docs[OEM] = _collection(OEM, 3)
    docs[f"{OEM}/3"] = _oem_card(3, 2, 0, "Storage")

    system = read()
    assert system["PCIeDevices"] == [_link(f"{DEVICES}/{i}") for i in (8, 2)]
    assert system["PCIeFunctions@odata.count"] == 2
    assert read(DEVICES)["Members"] == system["PCIeDevices"]
    for link, card in zip(system["PCIeFunctions"], (8, 2), strict=True):
        path = f"{DEVICES}/{card}/PCIeFunctions"
        assert read(path)["Members"] == [link]
        assert read(link["@odata.id"])["@odata.id"] == f"{path}/7"
    assert read(f"{DEVICES}/3/PCIeFunctions/1")["Name"] == "Storage"


@pytest.mark.parametrize(
    "first",
    [
        {"href": CHASSIS + "/"},
        {**_link(CHASSIS), "href": CHASSIS + "/"},
        {**_link(CHASSIS + "/"), "href": CHASSIS},
    ],
)
def test_first_linked_chassis_owns_system_and_direct_routes(endpoint, first):
    docs, seen, read = endpoint
    other = "/redfish/v1/Chassis/A"
    docs[SYSTEM]["Links"] = {
        "Chassis": [{}, first, _link(other)],
        "Chassis@odata.count": 3,
    }
    docs[CARDS] = _collection(CARDS, 4)
    path = f"{CARDS}/4/PCIeFunctions"
    docs[path] = _collection(path, 6)
    functions = [_link(f"{DEVICES}/4/PCIeFunctions/6")]
    assert read()["PCIeFunctions"] == functions
    assert read(f"{DEVICES}/4/PCIeFunctions")["Members"] == functions
    assert not any(p.startswith(other + "/") for p in seen)


@pytest.mark.parametrize(
    "links",
    [
        {"Chassis": [_link(CHASSIS), _link("/redfish/v1/Chassis/../B")]},
        {"Chassis": [_link("https://other.example.com/chassis"), _link(CHASSIS)]},
        {"Chassis": [_link(CHASSIS), _link(CHASSIS)]},
        {"Chassis": [{**_link(CHASSIS), "href": "/redfish/v1/Chassis/B"}]},
        {"Chassis": [{**_link(CHASSIS), "href": CHASSIS + "//"}]},
        {"Chassis": [{**_link(CHASSIS), "href": "/redfish/v1/Systems/Blade-A/"}]},
        {"Chassis": [_link(CHASSIS)], "Chassis@odata.count": 2},
        {"Chassis": [_link(CHASSIS)], "Chassis@odata.nextLink": "?page=2"},
    ],
)
def test_invalid_chassis_list_cannot_establish_membership(endpoint, links):
    docs, seen, read = endpoint
    docs[SYSTEM]["Links"] = links
    docs[CARDS] = _collection(CARDS)
    assert "PCIeFunctions@odata.count" not in read()
    read(f"{DEVICES}/4/PCIeFunctions", expected_status=404)
    assert CARDS not in seen and OEM not in seen


@pytest.mark.parametrize("cards", [404, _collection(CARDS)])
def test_empty_device_placeholder_with_advertised_oem_collection(endpoint, cards):
    docs, _, read = endpoint
    docs[SYSTEM].update({"PCIeDevices": [], "PCIeDevices@odata.count": 0})
    docs[CARDS] = cards
    docs[OEM] = _collection(OEM, 2)
    docs[f"{OEM}/2"] = _oem_card(2, 1, 0, "Storage")
    devices = [_link(f"{DEVICES}/2")]
    functions = [_link(f"{DEVICES}/2/PCIeFunctions/1")]
    system = read()
    assert system["PCIeDevices"] == read(DEVICES)["Members"] == devices
    assert system["PCIeDevices@odata.count"] == 1
    assert system["PCIeFunctions"] == functions
    selected = read(SYSTEM + "?$select=PCIeDevices%40odata.count")
    assert selected["PCIeDevices@odata.count"] == 1
    assert "PCIeDevices" not in selected and "PCIeFunctions" not in selected
    assert read(SYSTEM + "?$select=PCIeDevices")["PCIeDevices"] == devices
    assert read(SYSTEM + "?$select=PCIeFunctions")["PCIeFunctions"] == functions
    assert read(functions[0]["@odata.id"])["Name"] == "Storage"


@pytest.mark.parametrize(
    "failure", ["cross-system", "partial", "paged-oem", "denied", "malformed"]
)
def test_empty_device_placeholder_requires_consistent_evidence(endpoint, failure):
    docs, seen, read = endpoint
    docs[SYSTEM]["PCIeDevices"] = []
    if failure == "cross-system":
        docs[SYSTEM]["Oem"]["Hpe"]["Links"]["PCIDevices"] = _link(
            "/redfish/v1/Systems/8/PCIDevices"
        )
    elif failure == "partial":
        docs[SYSTEM]["PCIeDevices@odata.count"] = 3
    elif failure == "paged-oem":
        docs[SYSTEM]["Oem"]["Hpe"]["Links"]["PCIDevices@odata.nextLink"] = "?page=2"
    elif failure == "malformed":
        docs[SYSTEM]["PCIeDevices"] = False
    else:
        docs[CARDS] = 403
    docs[OEM] = _collection(OEM, 2)
    docs[f"{OEM}/2"] = _oem_card(2, 1, 0, "Storage")
    assert "PCIeFunctions@odata.count" not in read()
    assert "PCIeFunctions@odata.count" not in read(
        SYSTEM + "?$select=PCIeFunctions@odata.count"
    )
    read(
        f"{DEVICES}/2/PCIeFunctions/1",
        expected_status=403 if failure == "denied" else 404,
    )
    assert not any("/PCIDevices" in p for p in seen)


def test_native_chassis_links_are_navigable_without_collection_discovery(endpoint):
    docs, seen, read = endpoint
    docs[SYSTEM]["PCIeDevices"] = [_link(f"{CARDS}/3")]
    path = f"{CARDS}/3/PCIeFunctions"
    docs[path] = _collection(path, 8)
    docs[f"{path}/8"] = {"@odata.id": f"{path}/8", "Id": "8"}
    devices = [_link(f"{DEVICES}/3")]
    functions = [_link(f"{DEVICES}/3/PCIeFunctions/8")]
    system = read()
    assert system["PCIeDevices"] == devices
    assert system["PCIeFunctions"] == functions
    assert read(SYSTEM + "?$select=PCIeDevices")["PCIeDevices"] == devices
    assert read(SYSTEM + "?$select=PCIeFunctions")["PCIeFunctions"] == functions
    assert read(f"{DEVICES}/3/PCIeFunctions")["Members"] == functions
    assert read(functions[0]["@odata.id"])["Id"] == "8"
    assert CARDS not in seen and OEM not in seen
    seen.clear()
    selected = read(SYSTEM + "?$select=PCIeDevices@odata.count")
    assert selected["PCIeDevices@odata.count"] == 1
    assert "PCIeDevices" not in selected
    assert not any("/PCI" in p for p in seen)


@pytest.mark.parametrize(
    "prefix,version", [("Hp", ""), ("Hp", ".v1_0_0"), ("Hpe", ".v2_0_1")]
)
def test_legacy_pci_namespaces_keep_synthetic_functions(endpoint, prefix, version):
    docs, _, read = endpoint
    name = prefix + "ServerPciDevice"
    docs[CARDS] = _collection(CARDS)
    docs[OEM] = {
        **_collection(OEM, 2),
        "@odata.type": f"#{name}Collection{version}.{name}Collection",
    }
    docs[f"{OEM}/2"] = {
        **_oem_card(2, 1, 0, "Storage"),
        "@odata.type": f"#{name}.v1_0_0.{name}",
    }
    functions = f"{DEVICES}/2/PCIeFunctions"
    assert read()["PCIeFunctions"] == [_link(f"{functions}/1")]
    assert read(f"{DEVICES}/2")["PCIeFunctions"] == _link(functions)
    assert read(f"{functions}/1")["Name"] == "Storage"


@pytest.mark.parametrize(
    "kind",
    [
        "#HpServerPciDeviceCollection.HpeServerPciDeviceCollection",
        "#HpServerPciDeviceCollection.v1_0.HpServerPciDeviceCollection",
        "#OtherCollection.OtherCollection",
    ],
)
def test_unrelated_or_malformed_oem_collections_are_rejected(endpoint, kind):
    docs, seen, read = endpoint
    docs[CARDS] = _collection(CARDS)
    docs[OEM] = {**_collection(OEM, 2), "@odata.type": kind}
    docs[f"{OEM}/2"] = _oem_card(2, 1, 0, "Storage")
    assert "PCIeFunctions@odata.count" not in read()
    read(f"{DEVICES}/2/PCIeFunctions/1", expected_status=404)
    assert f"{OEM}/2" not in seen


@pytest.mark.parametrize("links", [[], [{}], [_link(" "), {"href": ""}]])
def test_blank_chassis_links_resolve_verified_singleton(endpoint, links):
    docs, seen, read = endpoint
    root = "/redfish/v1/Chassis"
    docs[SYSTEM]["Links"] = {"Chassis": links, "Chassis@odata.count": len(links)}
    docs[root] = _collection(root, "Blade-A")
    docs[CARDS] = _collection(CARDS, 2)
    docs[f"{CARDS}/2"] = {
        "@odata.id": f"{CARDS}/2",
        "@odata.type": "#PCIeDevice.v1_9_0.PCIeDevice",
        "Id": "2",
        "Name": "Network adapter",
    }
    functions = f"{CARDS}/2/PCIeFunctions"
    docs[functions] = _collection(functions, 4)

    system = read()
    assert root in seen
    assert system["PCIeDevices"] == [_link(f"{DEVICES}/2")]
    assert system["PCIeFunctions"] == [_link(f"{DEVICES}/2/PCIeFunctions/4")]
    assert read(f"{DEVICES}/2")["@odata.id"] == f"{DEVICES}/2"
    assert read(f"{DEVICES}/2/PCIeFunctions")["Members"] == system["PCIeFunctions"]


@pytest.mark.parametrize(
    "links",
    [
        {"Chassis": [_link(False)]},
        {"Chassis": [{"href": "/redfish/v1/Chassis/../other"}]},
        {"Chassis": [{}], "Chassis@odata.nextLink": "?page=2"},
        {"Chassis": [], "Chassis@odata.count": 1},
    ],
)
def test_malformed_or_partial_chassis_links_block_singleton(endpoint, links):
    docs, seen, read = endpoint
    root = "/redfish/v1/Chassis"
    docs[SYSTEM]["Links"] = links
    docs[root] = _collection(root, "Blade-A")
    docs[CARDS] = _collection(CARDS, 2)
    assert "PCIeFunctions@odata.count" not in read()
    read(f"{DEVICES}/2", expected_status=404)
    assert root not in seen and CARDS not in seen


@pytest.mark.parametrize(
    "collection",
    [
        _collection("/redfish/v1/Chassis", "Blade-A", "Blade-B"),
        {**_collection("/redfish/v1/Chassis", "Blade-A"), "Members@odata.count": 2},
        {
            **_collection("/redfish/v1/Chassis", "Blade-A"),
            "Members@odata.nextLink": "?page=2",
        },
        403,
    ],
)
def test_blank_chassis_links_require_complete_singleton(endpoint, collection):
    docs, seen, read = endpoint
    docs[SYSTEM]["Links"] = {"Chassis": [{}]}
    docs["/redfish/v1/Chassis"] = collection
    assert "PCIeFunctions@odata.count" not in read()
    read(f"{DEVICES}/2", expected_status=403 if collection == 403 else 404)
    assert CARDS not in seen and OEM not in seen
