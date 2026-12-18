# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Asama Inc.

"""HPE ComputerSystem field order, projected recovery and legacy PCI types."""

import pytest

from normalizers.systems.pci_devices._hpe_membership import is_hpe_pci_type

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


def test_standalone_hpe_field_map_keeps_empty_arrays():
    from unittest.mock import Mock

    from normalizers import NormalizationContext, evaluate
    from normalizers.systems.computer_system.hpe import HPEComputerSystemNormalizer

    ctx = NormalizationContext(
        data={"Id": "7", "@odata.id": SYSTEM},
        client=Mock(),
        logger=Mock(),
        vendor="HPE",
        resource_path=SYSTEM,
    )
    body = evaluate(HPEComputerSystemNormalizer().field_map(), ctx)
    assert body["PCIeDevices"] == [] and body["PCIeFunctions"] == []
    assert "PCIeDevices@odata.count" not in body
    assert "PCIeFunctions@odata.count" not in body
    _assert_system_order(body)


def _assert_system_order(body):
    start = list(body).index("VirtualMedia")
    assert list(body)[start : start + 6] == [
        "VirtualMedia",
        "PCIeDevices",
        "PCIeFunctions",
        "LogServices",
        "GraphicalConsole",
        "Oem",
    ]


@pytest.mark.parametrize("native", [None, [], [_link(f"{DEVICES}/2/PCIeFunctions/3")]])
def test_no_device_source_preserves_full_system_order(endpoint, native):
    docs, seen, read = endpoint
    del docs[SYSTEM]["Oem"]
    if native is not None:
        docs[SYSTEM]["PCIeFunctions"] = native
    system = read()
    _assert_system_order(system)
    assert system["PCIeDevices"] == []
    assert system["PCIeFunctions"] == (native or [])
    assert "PCIeFunctions@odata.count" not in system
    assert not any("/PCI" in p for p in seen)


@pytest.mark.parametrize(
    "identity", [{"Id": "8"}, {"@odata.id": "/redfish/v1/Systems/8"}]
)
def test_wrong_system_keeps_placeholders_without_discovery(endpoint, identity):
    docs, seen, read = endpoint
    docs[SYSTEM].update(identity)
    docs[SYSTEM]["PCIeDevices"] = [_link(f"{DEVICES}/2")]
    system = read()
    _assert_system_order(system)
    assert system["PCIeDevices"] == docs[SYSTEM]["PCIeDevices"]
    assert system["PCIeFunctions"] == []
    assert "PCIeFunctions@odata.count" not in system
    assert not any("/PCI" in p for p in seen)


def test_projected_wrong_system_never_restarts_discovery(endpoint):
    docs, seen, read = endpoint
    url = f"{SYSTEM}?$select=Id,PCIeFunctions"
    docs[url] = {**docs[SYSTEM], "Id": "8"}
    docs[CARDS] = _collection(CARDS, 2)
    body = read(url)
    assert body["Id"] == "8"
    assert "PCIeDevices" not in body
    assert "PCIeFunctions@odata.count" not in body
    assert not any("/PCI" in p for p in seen)


def test_projected_page_does_not_get_unverified_placeholders(endpoint):
    docs, seen, read = endpoint
    page = f"{SYSTEM}?$skiptoken=next"
    url = page + "&$select=PCIeFunctions"
    docs[url] = _link(SYSTEM)
    docs[page] = 403
    system = read(url)
    assert "PCIeFunctions" not in system and "PCIeDevices" not in system
    assert page in seen and not any("/PCI" in p for p in seen)


@pytest.mark.parametrize("source", ["native", "chassis"])
def test_full_system_order_and_projected_recovery(endpoint, source):
    docs, seen, read = endpoint
    devices = [_link(f"{DEVICES}/2")]
    functions = [_link(f"{DEVICES}/2/PCIeFunctions/3")]
    if source == "native":
        del docs[SYSTEM]["Oem"]
        docs[SYSTEM]["PCIeDevices"] = devices
        path = f"{DEVICES}/2/PCIeFunctions"
    else:
        docs[CARDS] = _collection(CARDS, 2)
        path = f"{CARDS}/2/PCIeFunctions"
    docs[path] = _collection(path, 3)
    system = read()
    _assert_system_order(system)
    assert system["PCIeDevices"] == devices
    assert system["PCIeFunctions"] == functions
    assert system["PCIeFunctions@odata.count"] == 1

    for field, links in (("PCIeDevices", devices), ("PCIeFunctions", functions)):
        seen.clear()
        url = f"{SYSTEM}?$select={field}"
        docs[url] = _link(SYSTEM)
        selected = read(url)
        assert {k: v for k, v in selected.items() if not k.startswith("@odata.")} == {
            field: links
        }
        assert seen.count(path) == (1 if field == "PCIeFunctions" else 0)


@pytest.mark.parametrize("namespace", ["HpServerPciDevice", "HpeServerPciDevice"])
def test_dotted_legacy_types_support_device_and_function_reads(endpoint, namespace):
    docs, _, read = endpoint
    docs[CARDS] = _collection(CARDS)
    collection = namespace + "Collection"
    docs[OEM] = {
        **_collection(OEM, 2),
        "@odata.type": f"#{collection}.1.0.0.{collection}",
    }
    docs[f"{OEM}/2"] = {
        **_oem_card(2, 1, 0, "Storage"),
        "@odata.type": f"#{namespace}.1.0.0.{namespace}",
    }
    system = read()
    _assert_system_order(system)
    assert system["PCIeDevices"] == read(DEVICES)["Members"] == [_link(f"{DEVICES}/2")]
    path = f"{DEVICES}/2/PCIeFunctions"
    assert system["PCIeFunctions"] == [_link(path + "/1")]
    assert read(f"{DEVICES}/2")["PCIeFunctions"] == _link(path)
    assert read(path + "/1")["Name"] == "Storage"


@pytest.mark.parametrize("kind", ["", "Collection"])
def test_legacy_types_require_matching_namespaces_and_complete_versions(kind):
    name = "HpServerPciDevice" + kind
    for version in ("1.0", "1.0.0.1", "1_0_0", "v1.0.0", "1.0.a"):
        assert not is_hpe_pci_type(f"#{name}.{version}.{name}", collection=bool(kind))
    assert not is_hpe_pci_type(
        f"#{name}.1.0.0.HpeServerPciDevice{kind}", collection=bool(kind)
    )
    assert not is_hpe_pci_type(f"#{name}.1.0.0.{name}", collection=not kind)
