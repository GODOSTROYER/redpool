# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Asama Inc.

import json
from unittest.mock import Mock

import pytest

from normalizers.systems.computer_system.hpe import expand_system_response_hpe
from redpool.redfish_client import _static_response_for_get

SYSTEM = "/redfish/v1/Systems/1"
CARDS = "/redfish/v1/Chassis/1/PCIeDevices"


@pytest.mark.parametrize(
    ("query", "enrich"),
    [
        ("?$select=PCIeDevices", False),
        ("?$select=PCIeDevices,PCIeFunctionsFoo", False),
        ("?%24select=Name%2CPCIeDevices", False),
        ("?$select=PCIeDevices&$select=Name", False),
        ("", True),
        ("?$select=", True),
        ("?$select=*", True),
        ("?$select=PCIeDevices,PCIeFunctions", True),
        ("?$select=PCIeDevices,PCIeFunctions/Name", True),
        ("?$select=PCIeDevices&$select=PCIeFunctions%40odata.count", True),
    ],
)
def test_device_selection_controls_function_requests(query, enrich):
    devices = [f"{SYSTEM}/PCIeDevices/{i}" for i in (1, 2)]
    collections = [f"{device}/PCIeFunctions" for device in devices]
    functions = [{"@odata.id": f"{path}/1"} for path in collections]
    documents = {
        CARDS: {"Members": [{"@odata.id": f"{CARDS}/{i}"} for i in (1, 2)]},
        **{path: {"Members": [link]} for path, link in zip(collections, functions)},
    }
    client = Mock()
    client.get.side_effect = lambda path, *_: _static_response_for_get(
        path, (json.dumps(documents[path]), None)
    )
    system = {"PCIeDevices": [{"@odata.id": f"{SYSTEM}/PCIeDevices"}]}

    result = expand_system_response_hpe(system, SYSTEM + query, client)

    assert result["PCIeDevices"] == [{"@odata.id": path} for path in devices]
    assert [call.args[0] for call in client.get.call_args_list] == (
        [CARDS, *collections] if enrich else [CARDS]
    )
    if enrich:
        assert result["PCIeFunctions"] == functions
        assert result["PCIeFunctions@odata.count"] == 2
    else:
        assert "PCIeFunctions" not in result
        assert "PCIeFunctions@odata.count" not in result
