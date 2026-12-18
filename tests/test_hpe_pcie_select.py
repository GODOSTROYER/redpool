# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Asama Inc.

import json
from unittest.mock import Mock

import pytest

from normalizers.systems.computer_system.hpe import expand_system_response_hpe
from redpool.cache import InMemoryCache
from redpool.proxy import RedfishProxy, ServerMetadata
from redpool.redfish_client import _static_response_for_get

SYSTEM = "/redfish/v1/Systems/1"
CARDS = "/redfish/v1/Chassis/1/PCIeDevices"

DEVICES = [{"@odata.id": f"{SYSTEM}/PCIeDevices/{i}"} for i in (1, 2)]
FUNCTIONS = [{"@odata.id": f"{SYSTEM}/PCIeDevices/{i}/PCIeFunctions/1"} for i in (1, 2)]
COLLECTIONS = [f"{CARDS}/{i}/PCIeFunctions" for i in (1, 2)]
LINKS_ONLY = {"PCIeFunctions": FUNCTIONS}
COUNT_ONLY = {"PCIeFunctions@odata.count": 2}
BOTH = {**LINKS_ONLY, **COUNT_ONLY}


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("?$select=PCIeDevices", {}),
        ("?$select=PCIeDevices,PCIeFunctionsFoo", {}),
        ("?%24select=Name%2CPCIeDevices", {}),
        ("?$select=PCIeDevices&$select=Name", {}),
        ("", BOTH),
        ("?$select=", BOTH),
        ("?$select=*", BOTH),
        ("?$select=PCIeDevices,PCIeFunctions", LINKS_ONLY),
        ("?$select=PCIeDevices,PCIeFunctions/Name", LINKS_ONLY),
        ("?$select=PCIeDevices&$select=PCIeFunctions%40odata.count", COUNT_ONLY),
    ],
)
def test_device_selection_controls_function_requests(query, expected):
    documents = {
        CARDS: {"Members": [{"@odata.id": f"{CARDS}/{i}"} for i in (1, 2)]},
        **{path: {"Members": [{"@odata.id": f"{path}/1"}]} for path in COLLECTIONS},
    }
    client = Mock()
    client.get.side_effect = lambda path, *_: _static_response_for_get(
        path, (json.dumps(documents[path]), None)
    )
    system = {
        "PCIeDevices": [{"@odata.id": f"{SYSTEM}/PCIeDevices"}],
        "Links": {"Chassis": [{"@odata.id": "/redfish/v1/Chassis/1"}]},
    }

    result = expand_system_response_hpe(system, SYSTEM + query, client)

    assert result["PCIeDevices"] == DEVICES
    assert [call.args[0] for call in client.get.call_args_list] == (
        [CARDS, *COLLECTIONS] if expected else [CARDS]
    )
    assert {
        k: v for k, v in result.items() if k.startswith("PCIeFunctions")
    } == expected


@pytest.fixture(params=[False, True], ids=["endpoint", "fixed"])
def hpe_proxy(request, monkeypatch):
    cards = [f"{CARDS}/{i}" for i in (1, 2)]
    documents = {
        SYSTEM: {
            "@odata.id": SYSTEM,
            "@odata.type": "#ComputerSystem.v1_10_0.ComputerSystem",
            "Id": "1",
            "Name": "Computer System",
            "Links": {"Chassis": [{"@odata.id": "/redfish/v1/Chassis/1"}]},
            "Oem": {
                "Hpe": {"Links": {"PCIDevices": {"@odata.id": f"{SYSTEM}/PCIDevices"}}}
            },
        },
        CARDS: {
            "@odata.id": CARDS,
            "@odata.type": "#PCIeDeviceCollection.PCIeDeviceCollection",
            "Members": [{"@odata.id": path} for path in cards],
        },
        **{
            path: {
                "@odata.id": path,
                "@odata.type": "#PCIeFunctionCollection.PCIeFunctionCollection",
                "Members": [{"@odata.id": f"{path}/1"}],
            }
            for path in COLLECTIONS
        },
    }
    seen = []

    def get(path, *_, **__):
        key = path if path in documents else path.partition("?")[0].rstrip("/")
        seen.append(key)
        if key not in documents:
            return Mock(status=404, text="", dict={}, getheader=lambda _: None)
        return _static_response_for_get(path, (json.dumps(documents[key]), None))

    client = Mock(base_url="https://bmc.example.com")
    client.get_base_url.return_value = client.base_url
    client.get.side_effect = get
    meta = ServerMetadata(
        hostname="bmc.example.com", vendor="HPE", model="ProLiant DL360 Gen10"
    )
    proxy = RedfishProxy()
    proxy.objecttype_cache = InMemoryCache(ttl_seconds=60)
    if request.param:
        args = {"backend_client": client, "server_metadata": meta}
    else:
        monkeypatch.setattr(proxy, "_get_client_for_request", lambda *_: (client, meta))
        args = {"redfish_endpoint": client.base_url}

    def read(query):
        body, _, status, norm, _ = proxy.proxy_request(SYSTEM + query, **args)
        assert (status, norm) == (200, "normalized")
        return body

    return documents, seen, read


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("?$select=PCIeDevices", {}),
        ("?$select=PCIeDevices/Name", {}),
        ("?$select=PCIeDevices,PCIeFunctions/Name", LINKS_ONLY),
        ("?$select=PCIeDevices,PCIeFunctions%2FName", LINKS_ONLY),
        ("/?$select=PCIeDevices,PCIeFunctions", LINKS_ONLY),
        ("?$select=PCIeDevices,PCIeFunctions@odata.count", COUNT_ONLY),
        ("?$expand=Links/Chassis", BOTH),
        ("?$select=PCIeDevices,*", BOTH),
    ],
)
def test_proxy_hpe_pcie_requests(hpe_proxy, query, expected):
    _, seen, read = hpe_proxy
    body = read(query)
    assert body["PCIeDevices"] == DEVICES
    assert [p for p in seen if "/PCI" in p] == (
        [CARDS, *COLLECTIONS] if expected else [CARDS]
    )
    assert {k: v for k, v in body.items() if k.startswith("PCIeFunctions")} == expected


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("?$select=PCIeFunctions", LINKS_ONLY),
        ("?$select=PCIeFunctions%2FName", LINKS_ONLY),
        ("?$select=PCIeFunctions%40odata.count", COUNT_ONLY),
        ("?$select=PCIeFunctions&$select=PCIeFunctions@odata.count", BOTH),
    ],
)
def test_selected_functions_without_devices(hpe_proxy, query, expected):
    _, seen, read = hpe_proxy
    body = read(query)
    assert {k: v for k, v in body.items() if not k.startswith("@odata.")} == expected
    assert [p for p in seen if "/PCI" in p] == [CARDS, *COLLECTIONS]


def test_wildcard_preserves_native_function_membership(hpe_proxy):
    documents, seen, read = hpe_proxy
    native = [{"@odata.id": f"{SYSTEM}/PCIeDevices/2/PCIeFunctions/9"}]
    documents[SYSTEM].update({"PCIeFunctions": native, "PCIeFunctions@odata.count": 1})

    body = read("?$select=PCIeDevices,*")

    assert body["PCIeFunctions"] == native
    assert body["PCIeFunctions@odata.count"] == 1
    assert not any("/PCIeFunctions" in path for path in seen)


@pytest.mark.parametrize("query", ["?$select=*", "?$select=Name,*"])
def test_wildcard_without_pcie_fields_respects_proxy_projection(hpe_proxy, query):
    _, seen, read = hpe_proxy
    body = read(query)
    assert not any(key.startswith("PCIe") for key in body)
    assert not any("/PCI" in path for path in seen)


@pytest.mark.parametrize("devices", [[], [{"@odata.id": f"{SYSTEM}/PCIeDevices/88"}]])
@pytest.mark.parametrize("extra", ["", ",PCIeFunctions,PCIeFunctions@odata.count"])
def test_projected_devices_survive_conflicting_full_read(hpe_proxy, devices, extra):
    documents, seen, read = hpe_proxy
    query = "?$select=PCIeDevices,PCIeDevices@odata.count" + extra
    documents[SYSTEM + query] = {
        **documents[SYSTEM],
        "PCIeDevices": devices,
        "PCIeDevices@odata.count": len(devices),
    }
    documents[SYSTEM].update(BOTH)

    body = read(query)

    assert body["PCIeDevices"] == devices
    assert body["PCIeDevices@odata.count"] == len(devices)
    assert not body.get("PCIeFunctions")
    assert "PCIeFunctions@odata.count" not in body
    assert not any("/PCI" in path for path in seen)


def test_projected_devices_honor_hidden_native_function_array(hpe_proxy):
    documents, seen, read = hpe_proxy
    documents[SYSTEM].update({"PCIeDevices": DEVICES, "PCIeFunctions": []})

    body = read("?$select=PCIeDevices,PCIeFunctions@odata.count")

    assert body["PCIeDevices"] == DEVICES
    assert "PCIeFunctions@odata.count" not in body
    assert not any("/PCI" in path for path in seen)


def test_omitted_devices_can_be_recovered_from_oem_link(hpe_proxy):
    documents, seen, read = hpe_proxy
    query = "?$select=PCIeDevices"
    documents[SYSTEM + query] = {
        key: value
        for key, value in documents[SYSTEM].items()
        if key.startswith("@odata.")
    }

    assert read(query)["PCIeDevices"] == DEVICES
    assert [p for p in seen if "/PCI" in p] == [CARDS]


@pytest.mark.parametrize("page", ["", "$skiptoken=next&"])
@pytest.mark.parametrize(
    ("partial", "expected"),
    [
        (COUNT_ONLY, BOTH),
        (LINKS_ONLY, BOTH),
        ({"PCIeFunctions@odata.count": 3}, {"PCIeFunctions@odata.count": 3}),
        ({"PCIeFunctions": []}, {"PCIeFunctions": []}),
    ],
)
def test_partial_native_projection_requires_agreeing_fields(
    hpe_proxy, page, partial, expected
):
    documents, seen, read = hpe_proxy
    query = "?" + page + "$select=PCIeFunctions,PCIeFunctions@odata.count"
    full = SYSTEM + ("?" + page[:-1] if page else "")
    documents[SYSTEM + query] = {"@odata.id": SYSTEM, **partial}
    documents[full] = {**documents[SYSTEM], **BOTH}

    body = read(query)

    assert {k: v for k, v in body.items() if k.startswith("PCIeFunctions")} == expected
    assert seen[-1] == full
    assert not any("/PCI" in path for path in seen)


@pytest.mark.parametrize("first", [True, False])
@pytest.mark.parametrize("agrees", [True, False])
def test_native_device_page_recovers_requested_count_and_functions(
    hpe_proxy, first, agrees
):
    documents, seen, read = hpe_proxy
    page = "" if first else "$skiptoken=one&"
    full = SYSTEM + ("?" + page[:-1] if page else "")
    query = (
        "?"
        + page
        + "$select=PCIeDevices,PCIeDevices@odata.count,PCIeFunctions,PCIeFunctions@odata.count"
    )
    partial = {
        "PCIeDevices": DEVICES[:1],
        "PCIeDevices@odata.nextLink": SYSTEM + "?p=2",
        "PCIeFunctions@odata.count": 1,
    }
    documents[SYSTEM + query] = {"@odata.id": SYSTEM, **partial}
    complete = {**partial, "PCIeDevices@odata.count": 2, "PCIeFunctions": FUNCTIONS[:1]}
    documents[full] = {**documents[SYSTEM], **complete}
    if not agrees:
        documents[full]["PCIeDevices@odata.nextLink"] = SYSTEM + "?p=3"

    body = read(query)

    expected = complete if agrees else partial
    assert {k: v for k, v in body.items() if k.startswith("PCIe")} == expected
    assert seen[-1] == full
    assert not any("/PCI" in path for path in seen)


@pytest.mark.parametrize("count", [1, 3])
def test_native_device_count_alone_requires_matching_membership(hpe_proxy, count):
    documents, seen, read = hpe_proxy
    query = "?$select=PCIeDevices,PCIeDevices@odata.count"
    documents[SYSTEM + query] = {"@odata.id": SYSTEM, "PCIeDevices@odata.count": count}
    documents[SYSTEM]["PCIeDevices"] = DEVICES[:1]
    body = read(query)
    assert body["PCIeDevices@odata.count"] == count
    if count == 1:
        assert body["PCIeDevices"] == DEVICES[:1]
    else:
        assert "PCIeDevices" not in body
    assert not any("/PCI" in path for path in seen)


def test_native_projection_does_not_mix_different_continuations(hpe_proxy):
    documents, _, read = hpe_proxy
    query = "?$select=PCIeFunctions,PCIeFunctions@odata.count"
    key = "PCIeFunctions@odata.nextLink"
    partial = {**COUNT_ONLY, key: SYSTEM + "?cursor=one"}
    documents[SYSTEM + query] = {"@odata.id": SYSTEM, **partial}
    documents[SYSTEM].update({**BOTH, key: SYSTEM + "?cursor=other"})

    body = read(query)

    assert {k: v for k, v in body.items() if k.startswith("PCIeFunctions")} == partial


def test_projected_native_functions_survive_conflicting_full_read(hpe_proxy):
    documents, seen, read = hpe_proxy
    query = "?$select=PCIeDevices,PCIeFunctions,PCIeFunctions@odata.count"
    documents[SYSTEM + query] = {
        **documents[SYSTEM],
        "PCIeFunctions": [],
        "PCIeFunctions@odata.count": 0,
    }
    documents[SYSTEM].update(BOTH)

    body = read(query)

    assert body["PCIeFunctions"] == []
    assert body["PCIeFunctions@odata.count"] == 0
    assert not any("/PCIeFunctions" in path for path in seen)
