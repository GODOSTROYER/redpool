# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Asama Inc.

"""System PCIe function links resolve from the same sources as explicit routes."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from normalizers.systems.computer_system.hpe import expand_system_response_hpe
from redpool.proxy import RedfishProxy, ServerMetadata


class _Response:
    def __init__(self, status: int, body: dict[str, Any]) -> None:
        self.status = status
        self.dict = copy.deepcopy(body)
        self._http_response = None
        self.text = json.dumps(body)

    def getheader(self, name):
        return "application/json" if name.lower() == "content-type" else None


class _Client:
    def __init__(self, documents: dict[str, Any]) -> None:
        self.documents = documents
        self.calls: list[str] = []

    def get_base_url(self):
        return "https://fixture.example"

    def get(self, path, args=None, headers=None):
        self.calls.append(path)
        body = self.documents.get(path.split("?", 1)[0])
        if isinstance(body, Exception):
            raise body
        if isinstance(body, _Response):
            return body
        return _Response(404, {}) if body is None else _Response(200, body)


def _links(*paths: str) -> list[dict[str, str]]:
    return [{"@odata.id": path} for path in paths]


@pytest.fixture
def chassis_case():
    system = "/redfish/v1/Systems/blade-A"
    chassis = "/redfish/v1/Chassis/enclosure-B"
    source_device = chassis + "/PCIeDevices/card-7"
    data = {
        "@odata.id": system,
        "@odata.type": "#ComputerSystem.v1_17_0.ComputerSystem",
        "Id": "blade-A",
        "Name": "Synthetic blade",
        "Links": {"Chassis": _links(chassis)},
        "PCIeDevices": _links(system + "/PCIeDevices"),
        "Oem": {"Hpe": {"Preserved": "sentinel"}},
    }
    client = _Client(
        {
            "/redfish/v1/Systems": {"Members": _links(system)},
            system: data,
            chassis + "/PCIeDevices": {"Members": _links(source_device)},
            source_device: {
                "@odata.id": source_device,
                "PCIeFunctions": {"@odata.id": source_device + "/PCIeFunctions"},
            },
            source_device + "/PCIeFunctions": {
                "Members": _links(
                    source_device + "/PCIeFunctions/0",
                    source_device + "/PCIeFunctions/2",
                )
            },
        }
    )
    return data, client, source_device


def _proxy(client, monkeypatch, model="synthetic"):
    metadata = ServerMetadata(hostname="fixture.example", vendor="HPE", model=model)
    proxy = RedfishProxy()
    monkeypatch.setattr(proxy, "_get_client_for_request", lambda *_: (client, metadata))
    return proxy


def test_system_functions_use_the_associated_chassis_source(chassis_case) -> None:
    data, client, source_device = chassis_case
    system = data["@odata.id"]
    device = system + "/PCIeDevices/card-7"
    before = copy.deepcopy(data)

    result = expand_system_response_hpe(data, system, client)

    assert result["PCIeDevices"] == _links(device)
    assert result["PCIeFunctions"] == _links(
        device + "/PCIeFunctions/0", device + "/PCIeFunctions/2"
    )
    assert result["PCIeFunctions@odata.count"] == 2
    assert result["Oem"] == before["Oem"]
    assert data == before
    assert source_device + "/PCIeFunctions" in client.calls
    assert not any(path.startswith(system + "/PCIeDevices/") for path in client.calls)
    assert not any(path.startswith("/redfish/v1/Chassis/1/") for path in client.calls)


def test_legacy_multifunction_device_uses_the_proven_group() -> None:
    system = "/redfish/v1/Systems/7"
    chassis = "/redfish/v1/Chassis/9"
    source = system + "/PCIDevices"
    data = {
        "@odata.id": system,
        "Links": {"Chassis": _links(chassis)},
        "PCIeDevices": _links(system + "/PCIeDevices"),
    }
    before = copy.deepcopy(data)
    physical = {
        "@odata.type": "#HpeServerPciDevice.v2_0_0.HpeServerPciDevice",
        "SegmentNumber": 0,
        "BusNumber": 4,
        "DeviceNumber": 2,
        "VendorID": 32902,
        "DeviceID": 4110,
        "SubsystemVendorID": 32902,
        "SubsystemDeviceID": 1,
    }
    client = _Client(
        {
            chassis + "/PCIeDevices": {"Members": []},
            source: {
                "@odata.type": "#HpeServerPciDeviceCollection.HpeServerPciDeviceCollection",
                "Members": _links(source + "/9", source + "/3"),
            },
            source + "/9": {**physical, "Id": "9", "FunctionNumber": 0},
            source + "/3": {**physical, "Id": "3", "FunctionNumber": 1},
        }
    )

    result = expand_system_response_hpe(data, system, client)

    device = system + "/PCIeDevices/3"
    assert result["PCIeDevices"] == _links(device)
    assert result["PCIeFunctions"] == _links(
        device + "/PCIeFunctions/1", device + "/PCIeFunctions/2"
    )
    assert result["PCIeFunctions@odata.count"] == 2
    assert data == before
    # Check the representative once, never the second function or display URL.
    assert [p for p in client.calls if "/PCIeFunctions" in p] == [
        source + "/3/PCIeFunctions"
    ]


@pytest.mark.parametrize(
    ("advertised", "status"), [(True, 200), (False, 200), (False, 403), (False, 503)]
)
def test_legacy_device_prefers_native_ids_and_respects_errors(
    advertised, status
) -> None:
    system = "/redfish/v1/Systems/7"
    chassis = "/redfish/v1/Chassis/9"
    source = system + "/PCIDevices"
    card = source + "/3"
    functions = card + "/PCIeFunctions"
    data = {
        "Links": {"Chassis": _links(chassis)},
        "PCIeDevices": _links(system + "/PCIeDevices"),
    }
    collection = {
        "@odata.type": "#HpeServerPciDeviceCollection.HpeServerPciDeviceCollection",
        "Members": _links(card),
        "Members@odata.count": 1,
    }
    device = {
        "@odata.type": "#HpeServerPciDevice.v2_0_0.HpeServerPciDevice",
        "Id": "3",
        "FunctionNumber": 0,
        "BusNumber": 1,
        "DeviceNumber": 2,
    }
    if advertised:
        device["PCIeFunctions"] = {"@odata.id": functions}
    client = _Client(
        {
            chassis + "/PCIeDevices": {"Members": []},
            source: collection,
            card: device,
            functions: _Response(status, {"Members": _links(functions + "/native-0")}),
        }
    )
    result = expand_system_response_hpe(data, system, client)
    assert functions in client.calls
    if status == 200:
        assert result["PCIeFunctions"] == _links(
            system + "/PCIeDevices/3/PCIeFunctions/native-0"
        )
    else:
        assert "PCIeFunctions" not in result
        assert "PCIeFunctions@odata.count" not in result


@pytest.mark.parametrize("status", [401, 403, 503])
def test_chassis_error_does_not_select_legacy_devices(chassis_case, status):
    data, client, source_device = chassis_case
    path = source_device.rsplit("/", 1)[0]
    client.documents[path] = _Response(status, {})
    assert expand_system_response_hpe(data, data["@odata.id"], client) == data
    assert client.calls == [path]


def test_native_function_links_remain_authoritative() -> None:
    system = "/redfish/v1/Systems/7"
    device = system + "/PCIeDevices/native-card"
    expected = _links(device + "/PCIeFunctions/native-function")
    data = {
        "@odata.id": system,
        "PCIeDevices": _links(device),
        "PCIeFunctions": copy.deepcopy(expected),
        "PCIeFunctions@odata.count": 1,
    }
    client = _Client({device + "/PCIeFunctions": {"Members": expected}})

    result = expand_system_response_hpe(data, system, client)

    assert result["PCIeFunctions"] == expected
    assert result["PCIeFunctions@odata.count"] == 1


@pytest.mark.parametrize("failure", [403, 503, TimeoutError("fixture timeout")])
def test_partial_enrichment_preserves_known_function_links(failure) -> None:
    system = "/redfish/v1/Systems/7"
    chassis = "/redfish/v1/Chassis/9"
    known = system + "/PCIeDevices/unavailable/PCIeFunctions/0"
    available = chassis + "/PCIeDevices/available"
    unavailable = chassis + "/PCIeDevices/unavailable"
    data = {
        "@odata.id": system,
        "Links": {"Chassis": _links(chassis)},
        "PCIeDevices": _links(system + "/PCIeDevices"),
        "PCIeFunctions": _links(known),
        "PCIeFunctions@odata.count": 1,
    }
    client = _Client(
        {
            chassis + "/PCIeDevices": {"Members": _links(available, unavailable)},
            available + "/PCIeFunctions": {
                "Members": _links(available + "/PCIeFunctions/0")
            },
            unavailable + "/PCIeFunctions": (
                _Response(failure, {}) if isinstance(failure, int) else failure
            ),
        }
    )

    result = expand_system_response_hpe(data, system, client)

    assert unavailable + "/PCIeFunctions" in client.calls
    assert result["PCIeFunctions"] == _links(
        known, system + "/PCIeDevices/available/PCIeFunctions/0"
    )
    assert result["PCIeFunctions@odata.count"] == len(result["PCIeFunctions"])
    assert not any(path.startswith(system + "/PCIDevices") for path in client.calls)


def test_select_devices_keeps_chassis_identity_and_omits_functions(
    chassis_case, monkeypatch
) -> None:
    data, client, source_device = chassis_case
    system = data["@odata.id"]
    proxy = _proxy(client, monkeypatch)

    body, _, status, norm, _ = proxy.proxy_request(
        system + "?$select=PCIeDevices", redfish_endpoint="https://fixture.example"
    )

    assert status == 200 and norm == "normalized"
    assert body["PCIeDevices"] == _links(system + "/PCIeDevices/card-7")
    assert "PCIeFunctions" not in body
    assert "PCIeFunctions@odata.count" not in body
    assert all(key.startswith("@odata.") or key == "PCIeDevices" for key in body)
    assert source_device.rsplit("/", 1)[0] in client.calls
    assert not any(path.startswith("/redfish/v1/Chassis/1/") for path in client.calls)


@pytest.mark.requires_fixtures
@pytest.mark.parametrize(
    ("model", "function_count"),
    [("ProLiant_DL380_Gen10", 5), ("ProLiant_DL385_Gen10_Plus", 20)],
)
def test_public_system_links_match_reachable_function_resources(
    model, function_count, monkeypatch
) -> None:
    fixture = Path(__file__).resolve().parents[1] / "fixtures" / "HPE" / model
    original = fixture / "original"
    system = "/redfish/v1/Systems/1"
    system_file = "redfish/v1/Systems/1/index.json"
    if not (original / system_file).is_file():
        pytest.skip(f"HPE {model} fixture is unavailable")
    documents = {
        "/" + file.parent.relative_to(original).as_posix(): json.loads(
            file.read_bytes()
        )
        for file in original.rglob("index.json")
    }
    expected = json.loads((fixture / "normalized" / system_file).read_bytes())[
        "PCIeFunctions"
    ]
    client = _Client(documents)
    proxy = _proxy(client, monkeypatch, model)

    body, _, status, norm, _ = proxy.proxy_request(
        system, redfish_endpoint="https://fixture.example"
    )

    assert status == 200 and norm == "normalized"
    assert body["PCIeFunctions"] == expected
    assert len(expected) == function_count
    assert body["PCIeFunctions@odata.count"] == function_count
    assert not any(path.startswith(system + "/PCIeDevices/") for path in client.calls)
    for member in body["PCIeFunctions"]:
        path = member["@odata.id"]
        function, _, status, _, _ = proxy.proxy_request(
            path, redfish_endpoint="https://fixture.example"
        )
        assert status == 200
        assert function["@odata.id"] == path
        assert function["Id"] == path.rsplit("/", 1)[-1]
