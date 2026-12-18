# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Asama Inc.

import logging

from redpool.proxy import RedfishProxy, _apply_select


def test_select_keeps_only_continuations_for_the_requested_properties():
    nested = {
        "Members": [{"@odata.id": "/one"}],
        "Members@odata.nextLink": "?cursor=a",
        "Members@odata.count": 2,
        "Other@odata.nextLink": "?cursor=b",
    }
    body = {"Devices": nested, "Other@odata.nextLink": "?cursor=c"}
    assert _apply_select(body, "/system?$select=Devices/Members") == {
        "Devices": {
            "Members": nested["Members"],
            "Members@odata.nextLink": "?cursor=a",
        }
    }


def test_select_keeps_named_and_odata_properties():
    body = {"@odata.id": "/x", "Name": "n", "Id": "1"}
    assert _apply_select(body, "/redfish/v1/Systems/1?$select=Name") == {
        "@odata.id": "/x",
        "Name": "n",
    }


def test_no_select_is_unchanged():
    body = {"@odata.id": "/x", "Name": "n"}
    assert _apply_select(body, "/redfish/v1/Systems?$top=2") == body


def test_query_string_does_not_affect_normalizer_lookup():
    class Client:
        def get_base_url(self):
            return "https://bmc"

    class DictCache:
        def __init__(self):
            self.d = {}

        def get(self, k):
            return self.d.get(k)

        def set(self, k, v):
            self.d[k] = v

    proxy = RedfishProxy.__new__(RedfishProxy)
    proxy.logger = logging.getLogger("t")
    proxy.objecttype_cache = DictCache()

    plain = proxy.get_normalizer_for_path("/redfish/v1/Systems", Client())
    assert plain is not None
    assert (
        proxy.get_normalizer_for_path("/redfish/v1/Systems?$expand=*", Client())
        is plain
    )
    assert not any("?" in k for k in proxy.objecttype_cache.d)


def test_select_filters_nested_properties_and_preserves_annotations():
    body = {
        "@odata.id": "/redfish/v1/Systems/1",
        "Name": "Server 1",
        "Status": {
            "@odata.type": "#Status.v1_0_0.Status",
            "Health": "OK",
            "State": "Enabled",
        },
        "Model": "Example",
    }

    assert _apply_select(body, "/redfish/v1/Systems/1?$select=Name,Status/Health") == {
        "@odata.id": "/redfish/v1/Systems/1",
        "Name": "Server 1",
        "Status": {
            "@odata.type": "#Status.v1_0_0.Status",
            "Health": "OK",
        },
    }


def test_select_parent_property_keeps_all_nested_properties():
    body = {
        "Status": {"Health": "OK", "State": "Enabled"},
    }

    assert (
        _apply_select(body, "/redfish/v1/Systems/1?$select=Status,Status/Health")
        == body
    )

    assert (
        _apply_select(body, "/redfish/v1/Systems/1?$select=Status/Health,Status")
        == body
    )


def test_select_missing_nested_property_does_not_fabricate_it():
    body = {
        "@odata.id": "/redfish/v1/Systems/1",
        "Status": {
            "@odata.type": "#Status.v1_0_0.Status",
            "State": "Enabled",
        },
    }

    assert _apply_select(body, "/redfish/v1/Systems/1?$select=Status/Health") == {
        "@odata.id": "/redfish/v1/Systems/1",
        "Status": {
            "@odata.type": "#Status.v1_0_0.Status",
        },
    }


def test_select_nested_path_keeps_non_dict_parent_value():
    body = {
        "Members": [{"Name": "One"}, {"Name": "Two"}],
    }

    assert _apply_select(body, "/redfish/v1/Systems/1?$select=Members/Name") == body
