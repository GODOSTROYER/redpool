# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Asama Inc.

"""HPE Systems PCIeDevice normalization and function discovery."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import Mock

import pytest
import requests

from normalizers.registry import get_resource_entry
from redpool.cache import InMemoryCache
from redpool.proxy import RedfishProxy, ServerMetadata
from redpool.redfish_client import _static_response_for_get
from redpool.schema_validator import validate_document
from scripts.mockup_server import mockup_redfish_client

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

_HPE = Path(__file__).resolve().parent.parent / "fixtures" / "HPE"
_DL360 = _HPE / "ProLiant_DL360_Gen10"
_SYSTEM = "/redfish/v1/Systems/1"


@pytest.mark.parametrize("ambiguous", [True, False])
def test_raw_oem_normalization_verifies_links_without_a_rewrite(ambiguous):
    """The fixture comparator calls normalization directly on the controller path."""
    docs = {
        OEM: _collection(OEM, 2, 4),
        OEM + "/2": _oem_card(2, 1, 0, "Port A"),
        OEM + "/4": _oem_card(4, 1, 0 if ambiguous else 1, "Port B"),
    }
    client = Mock()
    client.get.side_effect = lambda path, *_: _static_response_for_get(
        path, (json.dumps(docs[path]), None)
    )
    proxy = RedfishProxy()
    for row in (2, 4):
        path = f"{OEM}/{row}"
        body = proxy.normalize_redfish_response(
            response_data=docs[path],
            response_normalizer=get_resource_entry("Systems/PCIDevices"),
            vendor="HPE",
            redfish_client=client,
            resource_path=path,
        )
        if ambiguous:
            assert "PCIeFunctions" not in body
        else:
            assert body["PCIeFunctions"] == _link(f"{DEVICES}/{row}/PCIeFunctions")
    assert [call.args[0] for call in client.get.call_args_list] == [OEM, OEM + "/4"]


@pytest.mark.parametrize("chassis_ids", [(), (80,)], ids=["oem", "mixed"])
@pytest.mark.parametrize("query", ["", "?$select=PCIeFunctions,Slot"])
def test_oem_device_normalizes_without_probing_public_url(endpoint, chassis_ids, query):
    docs, seen, read = endpoint
    public = f"{DEVICES}/2"
    source = f"{OEM}/2"
    docs[CARDS] = _collection(CARDS, *chassis_ids)
    docs[OEM] = _collection(OEM, 2)
    docs[source] = {**_oem_card(2, 1, 4, "Port B"), "LocationString": "Slot 2"}
    docs[public] = TimeoutError()

    body = read(public + query)
    assert body["@odata.id"] == public
    assert body["@odata.type"] == "#PCIeDevice.v1_14_0.PCIeDevice"
    assert body["PCIeFunctions"] == _link(public + "/PCIeFunctions")
    assert body["Slot"]["Location"]["Info"] == "Slot 2"
    assert "FunctionNumber" not in body
    assert "LocationString" not in body
    if query:
        assert "Name" not in body
    else:
        assert body["Name"] == "Port B"
    # A first read checks membership once and reuses the source row.
    assert seen == [SYSTEM, CARDS, source, OEM]
    assert public not in seen


@pytest.mark.parametrize(
    "failure,status", [(403, 403), (404, 404), (503, 503), (requests.Timeout(), 504)]
)
def test_oem_device_failure_does_not_retry_public_url(endpoint, failure, status):
    docs, seen, read = endpoint
    docs[CARDS] = _collection(CARDS)
    docs[f"{OEM}/2"] = failure
    read(f"{DEVICES}/2?$select=PCIeFunctions", expected_status=status)
    assert seen == [SYSTEM, CARDS, f"{OEM}/2"]


@pytest.mark.requires_fixtures
def test_rewritten_systems_pcie_device_is_schema_valid() -> None:
    if not (_DL360 / "original").is_dir():
        pytest.skip("DL360 Gen10 fixture is unavailable")
    proxy = RedfishProxy()
    proxy.objecttype_cache = InMemoryCache(ttl_seconds=60)
    path = "/redfish/v1/Systems/1/PCIeDevices/192"
    meta = ServerMetadata(
        hostname="dl360.example.com",
        vendor="HPE",
        model="ProLiant DL360 Gen10",
    )
    with mockup_redfish_client(_DL360) as client:
        body, _meta, status, _norm, _headers = proxy.proxy_request(
            path,
            method="GET",
            redfish_endpoint=client.get_base_url(),
            backend_client=client,
            server_metadata=meta,
        )
    assert status == 200
    assert isinstance(body, dict)
    assert "Bifurcated" not in body
    assert "BusNumber" not in body
    assert "DeviceID" not in body
    assert "LocationString" not in body
    assert "VendorID" not in body
    assert body.get("DeviceType") != "Flexible LOM"
    assert body["Slot"]["Location"]["Info"] == "Embedded FlexibleLOM 1"
    assert "Redpool" not in body.get("Oem", {})
    assert "Hpe" not in body.get("Oem", {})
    result = validate_document(body)
    assert result.status == "valid", result.issues


@pytest.mark.requires_fixtures
@pytest.mark.parametrize("fixed_backend", [False, True], ids=["endpoint", "generator"])
@pytest.mark.parametrize(
    ("model", "count"),
    [("ProLiant_DL380_Gen10", 5), ("ProLiant_DL385_Gen10_Plus", 20)],
)
def test_system_pcie_functions_match_capture(monkeypatch, model, count, fixed_backend):
    fixture = _HPE / model
    original = fixture / "original"
    saved = fixture / "normalized" / _SYSTEM.lstrip("/") / "index.json"
    if (
        not (original / _SYSTEM.lstrip("/") / "index.json").is_file()
        or not saved.is_file()
    ):
        pytest.skip(f"{model} fixture is unavailable")

    def get(path, *_, **__):
        file = original / path.lstrip("/") / "index.json"
        if not file.is_file():
            return Mock(status=404, text="", dict={}, getheader=lambda _: None)
        return _static_response_for_get(path, (file.read_text(), None))

    client = Mock(base_url="https://bmc.example.com")
    client.get_base_url.return_value = client.base_url
    client.get.side_effect = get
    meta = ServerMetadata(
        hostname="bmc.example.com", vendor="HPE", model=model.replace("_", " ")
    )
    proxy = RedfishProxy()
    proxy.objecttype_cache = InMemoryCache(ttl_seconds=60)
    if fixed_backend:
        args = {"backend_client": client, "server_metadata": meta}
    else:
        monkeypatch.setattr(proxy, "_get_client_for_request", lambda *_: (client, meta))
        args = {"redfish_endpoint": client.base_url}

    def read(path):
        body, _, status, norm, _ = proxy.proxy_request(path, **args)
        assert (status, norm) == (200, "normalized")
        return body

    system = read(_SYSTEM)
    expected = json.loads(saved.read_text())
    assert system == expected
    assert list(system) == list(expected)  # Preserve generated JSON field order.
    paths = [link["@odata.id"] for link in system["PCIeFunctions"]]
    assert len(set(paths)) == len(paths) == system["PCIeFunctions@odata.count"] == count
    # Only the DL380 has function collections, under Chassis. The DL385 has
    # one OEM record per distinct device, each exposed as ordinal 1.
    cards = get("/redfish/v1/Chassis/1/PCIeDevices").dict["Members"]
    probes = [
        call.args[0]
        for call in client.get.call_args_list
        if call.args[0].endswith("/PCIeFunctions")
    ]
    assert probes == [card["@odata.id"] + "/PCIeFunctions" for card in cards]

    for path in paths:
        function = read(path)
        assert function["@odata.id"] == path
        if cards:
            raw = get(path.replace("/Systems/", "/Chassis/")).dict
            for key in ("Id", "FunctionId", "VendorId", "DeviceId"):
                assert function[key] == raw[key]
        else:
            device, ordinal = path.split("/PCIeFunctions/")
            raw = get(device.replace("/PCIeDevices/", "/PCIDevices/")).dict
            assert function["Id"] == ordinal == "1"
            assert function["FunctionId"] == raw["FunctionNumber"]
            assert int(function["VendorId"], 16) == raw["VendorID"]
            assert int(function["DeviceId"], 16) == raw["DeviceID"]
        assert function["Name"] == raw["Name"]
