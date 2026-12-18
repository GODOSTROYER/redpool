# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Asama Inc.

"""HPE PCIe membership checks for system, device and function requests."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from threading import Lock
from time import monotonic
from typing import Any
from weakref import WeakKeyDictionary

import requests

from redpool.redfish_client import release_rest_response

from ...request_rewrites import RewriteFailure
from ...types import PrefetchRedfishClient

_log = logging.getLogger(__name__)

# One membership walk covers all devices on the same system and client.
# Only keep IDs eligible for generated links. Direct function GETs always
# check the controller, even when the last walk failed.
_verified: WeakKeyDictionary[Any, dict[str, tuple[float, frozenset[str]]]] = (
    WeakKeyDictionary()
)
_lock = Lock()


@dataclass(frozen=True)
class Device:
    """OEM rows in function order. An empty mapping means native, None means unknown."""

    canonical: str
    source: str
    records: dict[str, dict[str, Any]] | None = field(default_factory=dict)

    def synthetic_members(self) -> dict[str, dict[str, Any]]:
        """Map the public one-based function ordinals to their ordered OEM records."""
        return {
            f"{self.canonical}/PCIeFunctions/{ordinal}": body
            for ordinal, body in enumerate((self.records or {}).values(), 1)
        }


def record_membership(
    client: PrefetchRedfishClient, collection: str, devices: tuple[Device, ...]
) -> None:
    """An incomplete walk can establish zero safe synthetic links."""
    rows = frozenset(row for device in devices for row in device.records or ())
    try:
        with _lock:
            systems = _verified.setdefault(client, {})
            systems.pop(collection, None)
            if len(systems) >= 16:
                systems.pop(next(iter(systems)))
            systems[collection] = (monotonic() + 60, rows)
    except TypeError:
        # A custom client may not support weak references.
        return


def verified_rows(
    client: PrefetchRedfishClient, collection: str
) -> frozenset[str] | None:
    """None asks the first device read to verify membership before advertising links."""
    try:
        with _lock:
            state = _verified.get(client, {}).get(collection)
    except TypeError:
        return None
    return state[1] if state is not None and monotonic() < state[0] else None


def child_id(path: Any, parent: str) -> str | None:
    """Accept only a direct, local child. Never follow an arbitrary BMC link."""
    if not isinstance(path, str) or not path.startswith(parent + "/"):
        return None
    identifier = path.removesuffix("/")[len(parent) + 1 :]
    if identifier in (".", "..") or not re.fullmatch(r"[A-Za-z0-9._~-]+", identifier):
        return None
    return identifier


def member_path(client: PrefetchRedfishClient, uri: Any) -> str | None:
    """Compare member identities locally, without following a returned URL."""
    if not isinstance(uri, str):
        return None
    path = uri.partition("?")[0].removesuffix("/")
    if path.startswith(("https://", "http://")):
        get_base = getattr(client, "get_base_url", None)
        base = get_base() if callable(get_base) else None
        if not isinstance(base, str) or not path.startswith(base.rstrip("/") + "/"):
            return None
        path = path[len(base.rstrip("/")) :]
    return "/" + path if path.startswith("redfish/") else path


def read_document(
    client: PrefetchRedfishClient,
    path: str,
    *,
    missing: dict[str, Any] | None = None,
    failure: RewriteFailure | None = None,
) -> dict[str, Any] | None:
    """Only a complete successful response can establish membership."""
    body, status = read_with_status(client, path, failure=failure)
    return missing if status == 404 else body


def read_with_status(
    client: PrefetchRedfishClient,
    path: str,
    *,
    member: str | None = None,
    failure: RewriteFailure | None = None,
) -> tuple[dict[str, Any] | None, int]:
    """Distinguish missing membership from a failed read of a known row."""
    response = None
    try:
        response = client.get(path)
        if response.status != 200:
            if failure is not None:
                failure.record(response.status, response)
            _log.debug("HPE PCIe discovery failed (HTTP %s)", response.status)
            return None, response.status
        body = response.dict
        if isinstance(body, dict) and "error" not in body:
            uri = body.get("@odata.id", path)
            if member is not None:
                if member_path(client, uri) in (path, member):
                    return body, 200
            elif uri in (path, path + "/"):
                return body, 200
        _log.debug("HPE PCIe discovery failed (invalid document)")
        return None, 200
    except Exception as exc:
        _log.debug("HPE PCIe discovery failed (unavailable document)")
        # The SDK can wrap a requests transport error after exhausting retries.
        cause = exc.__cause__ or exc
        status = 503
        if isinstance(cause, requests.Timeout):
            status = 504
        elif isinstance(cause, requests.ConnectionError):
            status = 502
        if failure is not None:
            failure.record(status)
        return None, status
    finally:
        release_rest_response(response)


def complete_array(body: dict[str, Any], key: str) -> bool:
    """A single page can only establish a total if it contains every entry."""
    items = body.get(key)
    if not isinstance(items, list) or f"{key}@odata.nextLink" in body:
        return False
    count = body.get(f"{key}@odata.count", len(items))
    return type(count) is int and count == len(items)


def is_collection_link(links: Any, path: str) -> bool:
    """iLO's promoted collection link is distinct from native individual devices."""
    return (
        isinstance(links, list)
        and len(links) == 1
        and isinstance(links[0], dict)
        and links[0].get("@odata.id") in (path, path + "/")
    )


def oem_collection_path(system: dict[str, Any]) -> str | None:
    """Read the single OEM collection advertised by iLO."""
    oem = system.get("Oem")
    hpe = oem.get("Hpe") if isinstance(oem, dict) else None
    links = hpe.get("Links") if isinstance(hpe, dict) else None
    if not isinstance(links, dict):
        return None
    devices = links.get("PCIDevices")
    if isinstance(devices, list):
        if len(devices) != 1 or not complete_array(links, "PCIDevices"):
            return None
        devices = devices[0]
    elif "PCIDevices@odata.count" in links or "PCIDevices@odata.nextLink" in links:
        return None
    path = devices.get("@odata.id") if isinstance(devices, dict) else None
    if not isinstance(path, str):
        return None
    parent, _, collection = path.removesuffix("/").rpartition("/")
    if collection != "PCIDevices" or not child_id(parent, "/redfish/v1/Systems"):
        return None
    if system.get("@odata.id", parent) not in (parent, parent + "/"):
        return None
    return path.removesuffix("/")


def promoted_collection(system: dict[str, Any], canonical: str) -> bool:
    """A native [] can be a placeholder only with an explicit local OEM link."""
    links = system.get("PCIeDevices")
    if not complete_array(system, "PCIeDevices"):
        return False
    return is_collection_link(links, canonical) or (
        links == []
        and oem_collection_path(system)
        == canonical.removesuffix("/PCIeDevices") + "/PCIDevices"
    )


def member_ids(links: Any, parent: str) -> tuple[str, ...] | None:
    """Validate the whole list before using any of its links."""
    if not isinstance(links, list):
        return None
    ids: dict[str, None] = {}
    for link in links:
        if not isinstance(link, dict):
            return None
        identifier = child_id(link.get("@odata.id"), parent)
        if identifier is None or identifier in ids:
            return None
        ids[identifier] = None
    return tuple(ids)


def chassis_link_ids(system: dict[str, Any], chassis: str) -> tuple[str, ...] | None:
    """Native device links must belong to the system's own chassis."""
    if not complete_array(system, "PCIeDevices") or not system["PCIeDevices"]:
        return None
    return member_ids(system["PCIeDevices"], chassis + "/PCIeDevices")


def is_hpe_pci_type(value: Any, *, collection: bool = False) -> bool:
    """Match the same Hp or Hpe resource on both sides of a legacy or Redfish version."""
    if not isinstance(value, str):
        return False
    match = re.fullmatch(
        r"#(Hpe?ServerPciDevice(Collection)?)"
        r"(?:\.v[0-9]+_[0-9]+_[0-9]+|\.[0-9]+\.[0-9]+\.[0-9]+)?\.\1",
        value,
    )
    return match is not None and bool(match[2]) == collection


def _blank_link(link: Any) -> bool:
    if not isinstance(link, dict):
        return False
    path = link.get("@odata.id")
    return path is None or (isinstance(path, str) and not path.strip())


def _valid_collection_type(body: dict[str, Any], kind: str) -> bool:
    if "@odata.type" not in body:
        return True
    value = body["@odata.type"]
    if kind == "PCIDevices":
        return is_hpe_pci_type(value, collection=True)
    expected = {
        "Chassis": "#ChassisCollection.ChassisCollection",
        "PCIeDevices": "#PCIeDeviceCollection.PCIeDeviceCollection",
        "PCIeFunctions": "#PCIeFunctionCollection.PCIeFunctionCollection",
    }[kind]
    return value == expected


def collection_ids(
    client: PrefetchRedfishClient,
    path: str,
    *,
    body: dict[str, Any] | None = None,
    failure: RewriteFailure | None = None,
) -> tuple[str, ...] | None:
    """Return () for confirmed empty, None for incomplete or unavailable."""
    if body is None:
        body = read_document(client, path, failure=failure)
    if body is None:
        return None
    kind = path.rsplit("/", 1)[1]
    if (
        "error" in body
        or body.get("@odata.id", path) not in (path, path + "/")
        or not complete_array(body, "Members")
        or not _valid_collection_type(body, kind)
        or "@odata.nextLink" in body
    ):
        _log.debug("HPE PCIe discovery failed (invalid or partial collection)")
        return None
    members = body["Members"]
    # iLO includes blank slots alongside actual devices. Check the raw page
    # count before filtering and still validate every remaining member.
    if kind == "PCIeDevices":
        members = [m for m in members if not _blank_link(m)]
    return member_ids(members, path)


# A page can be the only evidence for which backend owns a device ID.
# Store only the local route choice, never a response or a controller URL.
_page_routes: WeakKeyDictionary[Any, dict[str, tuple[float, str, bool]]] = (
    WeakKeyDictionary()
)


def note_device_page(
    client: PrefetchRedfishClient,
    public: str,
    cards: str,
    source: str,
    body: Any,
) -> None:
    """Remember only validated direct members of this exact collection."""
    if (
        not isinstance(body, dict)
        or "error" in body
        or member_path(client, body.get("@odata.id", source)) != source
        or not _valid_collection_type(body, source.rsplit("/", 1)[1])
    ):
        return
    members = body.get("Members")
    if not isinstance(members, list):
        return
    count = body.get("Members@odata.count", len(members))
    if type(count) is not int or count < len(members):
        return
    for key in ("Members@odata.nextLink", "@odata.nextLink"):
        if key in body:
            link = body[key]
            if not isinstance(link, str) or not link.partition("?")[2]:
                return
            if not link.startswith("?") and member_path(client, link) != source:
                return
    if source == cards:
        members = [m for m in members if not _blank_link(m)]
    ids = member_ids(members, source)
    if not ids:
        return
    expires = monotonic() + 60
    try:
        with _lock:
            routes = _page_routes.setdefault(client, {})
            for device_id in ids:
                path = f"{public}/{device_id}"
                routes.pop(path, None)
                if len(routes) >= 1024:
                    routes.pop(next(iter(routes)))
                routes[path] = (expires, cards, source == cards)
    except TypeError:
        # A non-weak-referenceable client must resolve cold reads independently.
        return


def page_uses_chassis(
    client: PrefetchRedfishClient, device: str, cards: str
) -> bool | None:
    try:
        with _lock:
            saved = _page_routes.get(client, {}).get(device)
    except TypeError:
        return None
    if saved and saved[1] == cards and monotonic() < saved[0]:
        return saved[2]
    return None


def forget_device_pages(client: PrefetchRedfishClient, public: str) -> None:
    """A working unfiltered list supersedes any page-only routing hints."""
    try:
        with _lock:
            routes = _page_routes.get(client)
            if routes:
                for path in tuple(routes):
                    if path.startswith(public + "/"):
                        del routes[path]
    except TypeError:
        return


def chassis_device_ids(
    client: PrefetchRedfishClient,
    path: str,
) -> tuple[str, ...] | None:
    """Use OEM for a missing chassis collection, never on denials or errors."""
    body, status = read_with_status(client, path)
    if status == 404:
        return ()
    return collection_ids(client, path, body=body) if body is not None else None


def system_chassis(
    client: PrefetchRedfishClient,
    system: dict[str, Any],
    *,
    failure: RewriteFailure | None = None,
) -> str | None:
    """Follow the first chassis as chassis_for_system does, after validating the list."""
    links = system.get("Links", {})
    if not isinstance(links, dict):
        return None
    if "Chassis" in links:
        if not complete_array(links, "Chassis"):
            return None
    elif "Chassis@odata.count" in links or "Chassis@odata.nextLink" in links:
        return None
    root = "/redfish/v1/Chassis"
    chassis = []
    for link in links.get("Chassis", []):
        if not isinstance(link, dict):
            return None
        path = link.get("@odata.id")
        if _blank_link(link):
            path = link.get("href")
            if path is None or (isinstance(path, str) and not path.strip()):
                continue
        elif "href" in link:
            identifier = child_id(path, root)
            if not identifier or child_id(link["href"], root) != identifier:
                return None
        chassis.append({"@odata.id": path})
    # An absent, empty or all-blank list can use a verified singleton.
    # A malformed nonblank link must still fail validation below.
    if not chassis:
        ids = collection_ids(client, root, failure=failure)
        return f"{root}/{ids[0]}" if ids and len(ids) == 1 else None
    ids = member_ids(chassis, root)
    return f"{root}/{ids[0]}" if ids else None
