# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Asama Inc.

import json
import logging
from urllib.parse import parse_qs

import pytest

from redpool.cache import InMemoryCache
from redpool.proxy import RedfishProxy, ServerMetadata
from redpool.redfish_client import CachedRedfishClient


class _Resp:
    def __init__(self, body):
        self.status = 200
        self.dict = body
        self.text = json.dumps(body)


class _Base:
    def __init__(self):
        self.value = "old"
        self.calls = []

    def get_base_url(self):
        return "https://bmc"

    def get(self, path, args=None, headers=None):
        return _Resp({"v": self.value})

    def patch(self, path, body=None, **kw):
        self.calls.append(("patch", path))
        self.value = "new"
        return _Resp({})


def _client():
    base = _Base()
    cache = InMemoryCache(ttl_seconds=60)
    c = CachedRedfishClient(base, cache, logging.getLogger("t"), auth_scope="a")
    return base, cache, c


def test_patch_invalidates_path_and_parent_across_scopes():
    base, cache, c = _client()
    other = CachedRedfishClient(base, cache, logging.getLogger("t"), auth_scope="b")
    for path in ("/redfish/v1/Systems/1", "/redfish/v1/Systems", "/redfish/v1/Chassis"):
        c.get(path)
        other.get(path)
    assert c.get("/redfish/v1/Systems/1").dict["v"] == "old"

    c.patch("/redfish/v1/Systems/1", body={"x": 1})

    assert base.calls == [("patch", "/redfish/v1/Systems/1")]
    assert c.get("/redfish/v1/Systems/1").dict["v"] == "new"
    assert other.get("/redfish/v1/Systems/1").dict["v"] == "new"
    assert c.get("/redfish/v1/Systems").dict["v"] == "new"
    # Unrelated path stays cached.
    base.value = "changed"
    assert c.get("/redfish/v1/Chassis").dict["v"] == "old"


def test_task_and_update_service_not_cached():
    _, _, c = _client()
    assert not c._is_cacheable("/redfish/v1/TaskService/Tasks/1")
    assert not c._is_cacheable("/redfish/v1/UpdateService")


def test_patch_invalidates_cached_queries_of_the_path_and_its_parent():
    base, cache, c = _client()
    for path in (
        "/redfish/v1/Systems/1?$select=Id",
        "/redfish/v1/Systems?$expand=*",
        "/redfish/v1/Systems/10?$select=Id",  # a different resource, must stay cached
    ):
        c.get(path)

    c.patch("/redfish/v1/Systems/1", body={"x": 1})

    assert c.get("/redfish/v1/Systems/1?$select=Id").dict["v"] == "new"
    assert c.get("/redfish/v1/Systems?$expand=*").dict["v"] == "new"
    base.value = "changed"
    assert c.get("/redfish/v1/Systems/10?$select=Id").dict["v"] == "old"


class _Xml:
    """A 200 whose body is XML: not a JSON object."""

    status = 200
    dict: object = None
    text = "<edmx:Edmx/>"


class _Fixed(_Base):
    """A BMC that answers every GET with one given response."""

    def __init__(self, response):
        super().__init__()
        self._response = response

    def get(self, path, args=None, headers=None):
        return self._response


def _client_for(response):
    return CachedRedfishClient(
        _Fixed(response),
        InMemoryCache(ttl_seconds=60),
        logging.getLogger("t"),
        auth_scope="a",
    )


def test_non_json_body_is_passed_through_and_not_cached():
    xml = _Xml()
    c = _client_for(xml)
    assert c.get("/redfish/v1/$metadata") is xml
    assert c.get("/redfish/v1/$metadata") is xml  # still the upstream response, not {}


def test_json_array_body_is_passed_through_and_not_cached():
    resp = _Resp([1, 2])
    assert _client_for(resp).get("/redfish/v1/Things") is resp


def test_a_request_with_query_args_or_headers_is_not_cached():
    base, _, c = _client()
    c.get("/redfish/v1/Systems/1", args={"$select": "Id"})
    base.value = "newer"
    assert c.get("/redfish/v1/Systems/1", args={"$select": "Id"}).dict["v"] == "newer"
    assert c.get("/redfish/v1/Systems/1", headers={"X-A": "b"}).dict["v"] == "newer"


class _ActionBmc(_Base):
    """A BMC whose actions change the resource that owns them, not the action URI."""

    def __init__(self):
        super().__init__()
        self.power = "On"
        self.entries = 3

    def get(self, path, args=None, headers=None):
        self.calls.append(("get", path))
        path, _, query = path.partition("?")
        if path.rstrip("/") == "/redfish/v1/Systems" and "$expand" in parse_qs(query):
            member = {"@odata.id": "/redfish/v1/Systems/1", "PowerState": self.power}
            return _Resp({"@odata.id": "/redfish/v1/Systems", "Members": [member]})
        if path.endswith("/Entries"):
            return _Resp({"Members@odata.count": self.entries})
        return _Resp({"PowerState": self.power, "v": self.value})

    def post(self, path, body=None, **kw):
        self.calls.append(("post", path))
        if path.endswith("/ComputerSystem.Reset"):
            self.power = "Off"
        if path.endswith("/LogService.ClearLog"):
            self.entries = 0
        return _Resp({})


def _action_client(scope="a", bmc=None, cache=None):
    bmc = bmc or _ActionBmc()
    cache = cache or InMemoryCache(ttl_seconds=60)
    return (
        bmc,
        cache,
        CachedRedfishClient(bmc, cache, logging.getLogger("t"), auth_scope=scope),
    )


def test_reset_action_invalidates_the_system_it_acts_on():
    bmc, cache, c = _action_client()
    _, _, other = _action_client(scope="b", bmc=bmc, cache=cache)
    for client in (c, other):
        assert client.get("/redfish/v1/Systems/1").dict["PowerState"] == "On"
        client.get("/redfish/v1/Systems/1?$select=PowerState")

    c.post(
        "/redfish/v1/Systems/1/Actions/ComputerSystem.Reset",
        body={"ResetType": "ForceOff"},
    )

    assert c.get("/redfish/v1/Systems/1").dict["PowerState"] == "Off"
    assert other.get("/redfish/v1/Systems/1").dict["PowerState"] == "Off"
    assert c.get("/redfish/v1/Systems/1?$select=PowerState").dict["PowerState"] == "Off"


@pytest.mark.parametrize(
    "query",
    [
        "?$expand=*",
        "?$select=Members&$expand=*",
        "/?%24expand=*($levels=1)&$select=Members",
    ],
)
def test_reset_refreshes_expanded_systems_across_scopes(query):
    bmc, cache, writer = _action_client(scope="c:admin")
    _, _, reader = _action_client(scope="anon", bmc=bmc, cache=cache)
    proxy = RedfishProxy()
    metadata = ServerMetadata(hostname="bmc", vendor="unknown")
    path = "/redfish/v1/Systems" + query

    def power(client):
        body, _, status, norm, _ = proxy.proxy_request(
            path, backend_client=client, server_metadata=metadata
        )
        assert status == 200 and norm == "normalized"
        return body["Members"][0]["PowerState"]

    assert power(writer) == power(reader) == "On"
    assert power(reader) == "On"
    assert bmc.calls.count(("get", path)) == 2

    _, _, status, _, _ = proxy.proxy_request(
        "/redfish/v1/Systems/1/Actions/ComputerSystem.Reset",
        method="POST",
        body={"ResetType": "ForceOff"},
        backend_client=writer,
        server_metadata=metadata,
    )
    assert status == 200
    assert power(writer) == power(reader) == "Off"
    assert bmc.calls.count(("get", path)) == 4


def test_clear_log_action_invalidates_the_log_entries_under_it():
    _, _, c = _action_client()
    entries = "/redfish/v1/Systems/1/LogServices/Sel/Entries"
    assert c.get(entries).dict["Members@odata.count"] == 3

    c.post("/redfish/v1/Systems/1/LogServices/Sel/Actions/LogService.ClearLog", body={})

    assert c.get(entries).dict["Members@odata.count"] == 0


def test_oem_action_invalidates_its_owner():
    bmc, _, c = _action_client()
    c.get("/redfish/v1/Managers/1")
    c.get("/redfish/v1/Managers?$expand=*")
    bmc.value = "reset"
    c.post("/redfish/v1/Managers/1/Actions/Oem/DellManager.ResetToDefaults", body={})
    assert c.get("/redfish/v1/Managers/1").dict["v"] == "reset"
    assert c.get("/redfish/v1/Managers?$expand=*").dict["v"] == "reset"


def test_action_leaves_other_resources_cached():
    bmc, _, c = _action_client()
    paths = (
        "/redfish/v1/Systems/10",  # shares a prefix with Systems/1, not its subtree
        "/redfish/v1/Systems",
        "/redfish/v1/Systems?$select=Members",
        "/redfish/v1/Systems?note=$expand=*",
        "/redfish/v1/Chassis?$expand=*",
        "/redfish/v1/Chassis/1",
    )
    for path in paths:
        c.get(path)

    c.post("/redfish/v1/Systems/1/Actions/ComputerSystem.Reset", body={})

    bmc.value = "changed"
    for path in paths:
        assert c.get(path).dict["v"] == "old", path
