# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Asama Inc.

"""Verify that OEM reads cannot silently reassign public PCIe function IDs."""

import pytest

from normalizers.systems.pci_devices import _hpe_membership as membership

from .test_hpe_pcie_expansion import (
    CARDS,
    DEVICES,
    OEM,
    _collection,
    _link,
    _oem_card,
    endpoint as endpoint,
)


@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        (403, 403),
        (404, 404),
        (503, 503),
        (TimeoutError(), 503),
        ({"BusNumber": None}, 404),
    ],
)
def test_unknown_row_cannot_renumber_functions(endpoint, failure, expected):
    docs, _, read = endpoint
    docs[CARDS] = _collection(CARDS)
    docs[OEM] = _collection(OEM, 2, 4)
    docs[f"{OEM}/2"] = _oem_card(2, 1, 1, "Port A")
    port_b = _oem_card(4, 1, 0, "Port B")
    docs[f"{OEM}/4"] = port_b
    functions = f"{DEVICES}/2/PCIeFunctions"
    assert read(functions + "/1")["Name"] == "Port B"
    assert read(functions + "/2")["Name"] == "Port A"

    docs[f"{OEM}/4"] = {**port_b, **failure} if isinstance(failure, dict) else failure
    system = read()
    assert system["PCIeDevices"] == [_link(f"{DEVICES}/{i}") for i in (2, 4)]
    assert "PCIeFunctions@odata.count" not in system
    read(functions, expected_status=expected)
    read(functions + "/1", expected_status=expected)
    if expected == 503:
        assert "error" in read(functions + "?$select=Members", expected_status=503)
    read(f"{DEVICES}/9/PCIeFunctions", expected_status=404)
    docs[f"{OEM}/4"] = port_b
    assert read(functions + "/1")["Name"] == "Port B"


def test_transport_failure_stops_row_walk_but_retains_all_links(endpoint):
    docs, seen, read = endpoint
    docs[CARDS] = _collection(CARDS)
    ids = range(1, 21)
    docs[OEM] = _collection(OEM, *ids)
    for i in ids:
        docs[f"{OEM}/{i}"] = TimeoutError()
    links = [_link(f"{DEVICES}/{i}") for i in ids]
    system = read()
    assert system["PCIeDevices"] == links
    assert "PCIeFunctions@odata.count" not in system
    assert [p for p in seen if p.startswith(OEM + "/")] == [OEM + "/1"]
    seen.clear()
    assert read(DEVICES)["Members"] == links
    assert [p for p in seen if p.startswith(OEM + "/")] == [OEM + "/1"]


@pytest.mark.parametrize("ambiguous", [True, False])
def test_first_device_read_checks_function_membership_once(endpoint, ambiguous):
    docs, seen, read = endpoint
    docs[CARDS] = _collection(CARDS)
    docs[OEM] = _collection(OEM, 2, 4)
    docs[OEM + "/2"] = _oem_card(2, 1, 0, "Port A")
    docs[OEM + "/4"] = _oem_card(4, 1, 0 if ambiguous else 1, "Port B")
    for i in (2, 4):
        path = f"{DEVICES}/{i}"
        card = read(path)
        if ambiguous:
            assert "PCIeFunctions" not in card
        else:
            assert card["PCIeFunctions"] == _link(path + "/PCIeFunctions")
        if i == 2:
            # Reuse the requested row instead of reading it a second time.
            assert seen.count(OEM + "/2") == seen.count(OEM + "/4") == 1
    assert seen.count(OEM) == 1
    if ambiguous:
        read(DEVICES + "/2/PCIeFunctions", expected_status=404)
    else:
        assert len(read(DEVICES + "/2/PCIeFunctions")["Members"]) == 2


def test_following_readable_devices_does_not_repeat_a_failed_walk(endpoint):
    docs, seen, read = endpoint
    docs[CARDS] = _collection(CARDS)
    docs[OEM] = _collection(OEM, *range(1, 21))
    for i in range(1, 21):
        docs[f"{OEM}/{i}"] = _oem_card(i, i, 0, "Storage")
    docs[f"{OEM}/4"] = TimeoutError()
    docs[f"{OEM}/8"]["PCIeFunctions"] = _link(f"{OEM}/8/PCIeFunctions")
    docs[f"{OEM}/8/PCIeFunctions"] = _collection(f"{OEM}/8/PCIeFunctions", 11)
    links = read()["PCIeDevices"]
    assert len(links) == 20
    seen.clear()
    for link in links:
        path = link["@odata.id"]
        if path == f"{DEVICES}/4":
            continue
        card = read(path)
        if path == f"{DEVICES}/8":
            assert read(card["PCIeFunctions"]["@odata.id"])["Members"] == [
                _link(path + "/PCIeFunctions/11")
            ]
        else:
            assert "PCIeFunctions" not in card
    assert f"{OEM}/4" not in seen and OEM not in seen

    # A new discovery after recovery makes the synthetic links visible again.
    docs[f"{OEM}/4"] = _oem_card(4, 4, 0, "Storage")
    assert read()["PCIeFunctions@odata.count"] == 20
    assert read(f"{DEVICES}/2")["PCIeFunctions"] == _link(f"{DEVICES}/2/PCIeFunctions")


@pytest.mark.parametrize("link", [None, {}, _link(f"{OEM}/3/PCIeFunctions")])
def test_unverified_native_link_cannot_advertise_a_function_collection(endpoint, link):
    docs, _, read = endpoint
    docs[CARDS] = _collection(CARDS)
    docs[OEM] = _collection(OEM, 2)
    docs[f"{OEM}/2"] = {**_oem_card(2, 1, 0, "Storage"), "PCIeFunctions": link}
    assert "PCIeFunctions@odata.count" not in read()
    assert "PCIeFunctions" not in read(f"{DEVICES}/2")


def test_recovered_chassis_allows_mixed_firmware_single_row_route(endpoint):
    docs, _, read = endpoint
    docs[CARDS] = 404
    docs[OEM] = _collection(OEM, 4, 8)
    docs[f"{OEM}/4"] = TimeoutError()
    docs[f"{OEM}/8"] = _oem_card(8, 8, 0, "Storage")
    assert "PCIeFunctions@odata.count" not in read()
    assert "PCIeFunctions" not in read(f"{DEVICES}/8")

    docs[CARDS] = _collection(CARDS, 80)
    link = f"{DEVICES}/8/PCIeFunctions"
    assert read(f"{DEVICES}/8")["PCIeFunctions"] == _link(link)
    assert read(link)["Members"] == [_link(link + "/1")]


def test_incomplete_walk_is_temporary_and_scoped_to_one_client_and_system(monkeypatch):
    class Client:
        pass

    now = 100.0
    monkeypatch.setattr(membership, "monotonic", lambda: now)
    a, b = Client(), Client()
    path = f"{DEVICES}/2"
    missing = membership.Device(path, f"{OEM}/2", None)
    membership.record_membership(a, DEVICES, (missing,))
    assert membership.verified_rows(a, DEVICES) == frozenset()
    assert membership.verified_rows(b, DEVICES) is None
    other = "/redfish/v1/Systems/8/PCIeDevices"
    known = membership.Device(other + "/2", OEM + "/2", {"2": {}, "3": {}})
    membership.record_membership(a, other, (known,))
    assert membership.verified_rows(a, other) == {"2", "3"}
    assert membership.verified_rows(a, DEVICES) == frozenset()
    now += 61
    assert membership.verified_rows(a, DEVICES) is None
    assert membership.verified_rows(a, other) is None


def test_inconsistent_ids_do_not_split_a_card_or_hide_another_card(endpoint):
    docs, _, read = endpoint
    docs[CARDS] = _collection(CARDS)
    docs[OEM] = _collection(OEM, 2, 4, 8)
    docs[f"{OEM}/2"] = {**_oem_card(2, 1, 1, "Port A"), "VendorID": 1234}
    docs[f"{OEM}/4"] = {**_oem_card(4, 1, 0, "Port B"), "VendorID": 1234}
    docs[f"{OEM}/8"] = _oem_card(8, 2, 0, "Storage")
    path = f"{DEVICES}/2/PCIeFunctions/1"
    assert read(path)["Name"] == "Port B"
    del docs[f"{OEM}/4"]["VendorID"]
    read(path, expected_status=404)
    assert read(f"{DEVICES}/8/PCIeFunctions/1")["Name"] == "Storage"


def _empty_slot(i):
    return {
        **_oem_card(i, 0, 0, f"Empty slot {i}"),
        "StructuredName": f"PCI.Slot.{i}.1",
        "VendorID": 65535,
        "DeviceID": 65535,
    }


def test_distinct_empty_slots_with_the_same_address_keep_their_own_rows(endpoint):
    docs, _, read = endpoint
    docs[CARDS] = _collection(CARDS)
    docs[OEM] = _collection(OEM, 2, 4)
    docs[f"{OEM}/2"] = _empty_slot(2)
    docs[f"{OEM}/4"] = _empty_slot(4)
    system = read()
    paths = [f"{DEVICES}/{i}/PCIeFunctions/1" for i in (2, 4)]
    assert system["PCIeFunctions"] == [_link(path) for path in paths]
    for i, path in zip((2, 4), paths):
        row = read(path)
        assert row["Name"] == f"Empty slot {i}"
        assert row["FunctionId"] == 0
        assert row["Links"]["PCIeDevice"] == _link(f"{DEVICES}/{i}")


@pytest.mark.parametrize(
    "conflict",
    [
        {"Name": "Storage", "VendorID": 1234, "DeviceID": 5678},
        {"StructuredName": "PCI.Slot.2.1"},
        {"VendorID": 1234},
        {"Name": "Adapter"},
    ],
)
def test_conflicting_address_requires_distinct_empty_locations(endpoint, conflict):
    docs, _, read = endpoint
    docs[CARDS] = _collection(CARDS)
    docs[OEM] = _collection(OEM, 2, 4)
    docs[f"{OEM}/2"] = _empty_slot(2)
    docs[f"{OEM}/4"] = {**_empty_slot(4), **conflict}
    assert "PCIeFunctions@odata.count" not in read()
    for i in (2, 4):
        read(f"{DEVICES}/{i}/PCIeFunctions/1", expected_status=404)


def test_legacy_hp_server_pci_device_has_navigable_functions(endpoint):
    docs, _, read = endpoint
    docs[CARDS] = _collection(CARDS)
    docs[OEM] = {
        **_collection(OEM, 2),
        "@odata.type": "#HpServerPciDeviceCollection.HpServerPciDeviceCollection",
    }
    docs[f"{OEM}/2"] = {
        **_oem_card(2, 1, 0, "Storage"),
        "@odata.type": "#HpServerPciDevice.v1_0_0.HpServerPciDevice",
    }
    path = f"{DEVICES}/2/PCIeFunctions"
    assert read()["PCIeFunctions"] == [_link(path + "/1")]
    assert read(f"{DEVICES}/2")["PCIeFunctions"] == _link(path)
    assert read(path + "/1")["Name"] == "Storage"


@pytest.mark.parametrize(
    "invalid_type",
    [
        "#HpServerPciDevice.v1_0_0.HpeServerPciDevice",
        "#HpServerPciDevice.v1_0.HpServerPciDevice",
        "#Other.v1_0_0.HpServerPciDevice",
    ],
)
def test_malformed_legacy_type_cannot_establish_functions(endpoint, invalid_type):
    docs, _, read = endpoint
    docs[CARDS] = _collection(CARDS)
    docs[OEM] = _collection(OEM, 2)
    docs[f"{OEM}/2"] = {**_oem_card(2, 1, 0, "Storage"), "@odata.type": invalid_type}
    assert "PCIeFunctions@odata.count" not in read()
    read(f"{DEVICES}/2/PCIeFunctions/1", expected_status=404)
