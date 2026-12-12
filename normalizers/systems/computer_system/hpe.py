# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Asama Inc.

"""HPE-specific ComputerSystem normalizer.

Promotes Oem.Hpe.Links.PCIDevices to top-level PCIeDevices (as a Links-style
array) so collectors can discover PCI devices via the standard Redfish path.
The OEM link is left in place.

The system expander discovers functions from native chassis collections or
from the function records in a legacy HPE PCI device collection.
"""

from __future__ import annotations

import copy
import logging
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from redpool.redfish_client import redfish_get_json, release_rest_response

from ..._shared.system_chassis import (
    begin_system_chassis_memo,
    chassis_for_system,
    chassis_from_system_body,
)
from ...optional import OMIT
from ...system_expanders import register_system_response_expander
from ...types import NormalizationContext
from ...url_rewrites import rewrite_odata_id
from ..pci_devices.hpe import group_hpe_pcidevices, hpe_function_member_ids
from .base import BaseComputerSystemNormalizer

_log = logging.getLogger(__name__)


def _hpe_pcie_devices(ctx: NormalizationContext) -> Dict[str, Any] | List[Any]:
    """Return PCIeDevices link, promoting HPE OEM PCIDevices when present."""
    standard = ctx.data.get("PCIeDevices")
    if isinstance(standard, dict) and standard.get("@odata.id"):
        return standard
    if isinstance(standard, list) and standard:
        return standard

    hpe_links = (ctx.data.get("Oem") or {}).get("Hpe", {}).get("Links", {})
    pci_devices = hpe_links.get("PCIDevices")
    if isinstance(pci_devices, list) and pci_devices:
        first = pci_devices[0]
        if isinstance(first, dict) and first.get("@odata.id"):
            return [{"@odata.id": rewrite_odata_id(first["@odata.id"])}]
    if isinstance(pci_devices, dict) and pci_devices.get("@odata.id"):
        return [{"@odata.id": rewrite_odata_id(pci_devices["@odata.id"])}]

    return standard if standard is not None else []


def _hpe_system_oem(ctx: NormalizationContext) -> Dict[str, Any]:
    """Return Oem unchanged, plus Oem.Redpool copies of a few HPE labels.

    PCAPartNumber, PostState, and AggregateHealthStatus fields are copied into
    Oem.Redpool for generic collector labels. Oem.Hpe is not rewritten.
    """
    oem = ctx.data.get("Oem") or {}
    oem = copy.deepcopy(oem) if isinstance(oem, dict) else {}

    rp: Dict[str, Any] = (
        dict(oem.get("Redpool") or {}) if isinstance(oem.get("Redpool"), dict) else {}
    )
    hpe = oem.get("Hpe") if isinstance(oem.get("Hpe"), dict) else {}
    pca = hpe.get("PCAPartNumber")
    if isinstance(pca, str) and pca.strip():
        rp["PCAPartNumber"] = pca.strip()
    post = hpe.get("PostState")
    if isinstance(post, str) and post.strip():
        rp["PostState"] = post.strip()
    agg = hpe.get("AggregateHealthStatus")
    if isinstance(agg, dict):
        fr = agg.get("FanRedundancy")
        if isinstance(fr, str) and fr.strip():
            rp["FanRedundancy"] = fr.strip()
        ash = agg.get("AggregateServerHealth")
        if isinstance(ash, str) and ash.strip():
            rp["AggregateServerHealth"] = ash.strip()
    if rp:
        oem["Redpool"] = rp
    return oem


def _hpe_memory_summary(ctx: NormalizationContext) -> Dict[str, Any]:
    """MemorySummary with Status.Health from HealthRollup or the HPE aggregate memory health.

    HPE reports memory health as HealthRollup or as Oem.Hpe.AggregateHealthStatus.Memory.
    No capture gives a memory-specific State, so State is passed through only if the BMC sent it.
    """
    summary = ctx.data.get("MemorySummary")
    if not isinstance(summary, dict):
        return {}
    out = copy.deepcopy(summary)
    status = out.get("Status")
    status = dict(status) if isinstance(status, dict) else {}
    if not status.get("Health"):
        agg = ((ctx.data.get("Oem") or {}).get("Hpe") or {}).get(
            "AggregateHealthStatus"
        )
        memory = agg.get("Memory") if isinstance(agg, dict) else None
        mem_status = memory.get("Status") if isinstance(memory, dict) else None
        health = (
            (mem_status or {}).get("Health") if isinstance(mem_status, dict) else None
        )
        health = health or status.get("HealthRollup")
        if health:
            status["Health"] = health
    if status:
        out["Status"] = status
    return out


class HPEComputerSystemNormalizer(BaseComputerSystemNormalizer):
    """ComputerSystem normalizer for HPE; promotes PCIDevices from Oem to top-level."""

    def field_map(self) -> Dict[str, Any]:
        base = super().field_map()
        return {
            **base,
            "PCIeDevices": _hpe_pcie_devices,
            "HostWatchdogTimer": lambda _ctx: OMIT,
            "MemorySummary": _hpe_memory_summary,
            "Oem": _hpe_system_oem,
        }


# -----------------------------------------------------------------------------
# System response expander: PCIeDevices from Chassis + PCIeFunctions enrichment
# -----------------------------------------------------------------------------


@dataclass(frozen=True)
class _Device:
    """A client-facing device and the source of its functions for this request."""

    uri: str
    source: str | None
    legacy_functions: int = 0


def _linked_ids(members: Any) -> list[str]:
    if not isinstance(members, list):
        return []
    return [
        oid.strip().rstrip("/")
        for member in members
        if isinstance(member, dict)
        and isinstance(oid := member.get("@odata.id"), str)
        and oid.strip()
    ]


def _collection_ids(client: Any, path: str) -> tuple[int, list[str]]:
    """Distinguish a missing collection from an empty one or a failed read."""
    response = client.get(path)
    try:
        if response.status != 200:
            return response.status, []
        members = response.dict.get("Members")
        if not isinstance(members, list):
            return 0, []
        return 200, _linked_ids(members)
    finally:
        release_rest_response(response)


def _expand_devices(data: Dict[str, Any], system: str, client: Any) -> list[_Device]:
    canonical = system + "/PCIeDevices"
    chassis = chassis_from_system_body(data)
    if not chassis:
        begin_system_chassis_memo()
        chassis = chassis_for_system(client, system.rsplit("/", 1)[-1])
    if not chassis:
        return []
    source = chassis + "/PCIeDevices"
    status, devices = _collection_ids(client, source)
    if status not in (200, 404):
        return []
    if devices:
        return [
            _Device(canonical + uri[len(source) :], uri)
            for uri in dict.fromkeys(devices)
            if uri.startswith(source + "/")
        ]

    # Older iLOs expose one HpeServerPciDevice per function. Reuse the same
    # physical grouping as the explicit route, without probing synthetic URLs.
    source = system + "/PCIDevices"
    collection = redfish_get_json(client, source)
    members = collection.get("Members") or []
    links = _linked_ids(members)
    if any(not uri.startswith(source + "/") for uri in links):
        return []
    groups = group_hpe_pcidevices(client, members)
    if not groups:
        # Keep advertised devices even if their records could not be read.
        return [_Device(rewrite_odata_id(uri), None) for uri in dict.fromkeys(links)]
    # A sparse or paginated group cannot prove the synthetic function IDs.
    complete = (
        collection.get("@odata.type")
        == "#HpeServerPciDeviceCollection.HpeServerPciDeviceCollection"
        and not collection.get("Members@odata.nextLink")
        and collection.get("Members@odata.count", len(members)) == len(members)
        and sum(map(len, groups.values())) == len(members)
        and set(links)
        == {f"{source}/{d['Id']}" for group in groups.values() for d in group}
    )
    result = []
    for gid in sorted(groups, key=lambda i: (int(i) if i.isdigit() else 999, i)):
        group = groups[gid]
        # Only a complete group of legacy function records can back synthesis.
        legacy = complete and all(
            str(record.get("@odata.type", "")).endswith(".HpeServerPciDevice")
            and record.get("BusNumber") is not None
            and record.get("DeviceNumber") is not None
            and type(record.get("FunctionNumber")) is int
            and "PCIeFunctions" not in record
            for record in group
        )
        result.append(
            _Device(
                f"{canonical}/{gid}", f"{source}/{gid}", len(group) if legacy else 0
            )
        )
    return result


def _function_ids(client: Any, device: _Device) -> list[str]:
    if not device.source:
        return []
    # A legacy record may omit the link even when a native collection exists.
    # Its native IDs win, as on the explicit route. Never synthesize on denial.
    source = device.source + "/PCIeFunctions"
    status, members = _collection_ids(client, source)
    if status == 404 and device.legacy_functions:
        return hpe_function_member_ids(device.uri, device.legacy_functions)
    return [
        device.uri + uri[len(device.source) :]
        for uri in members
        if uri.startswith(source + "/")
    ]


def expand_system_response_hpe(
    data: Dict[str, Any],
    path: str,
    client: Any,
    *,
    proxy_request: Optional[Any] = None,
    backend_client: Optional[Any] = None,
    server_metadata: Optional[Any] = None,
) -> Dict[str, Any]:
    """Resolve native links with the current client in both live and fixture mode."""
    system = path.split("?", 1)[0].rstrip("/")
    if "/Systems/" not in system or "/" in system.split("/Systems/", 1)[1]:
        return data
    links = list(dict.fromkeys(_linked_ids(data.get("PCIeDevices"))))
    if not links:
        return data
    if links == [system + "/PCIeDevices"]:
        devices = _expand_devices(data, system, client)
        if not devices:
            return data
        data = {**data, "PCIeDevices": [{"@odata.id": d.uri} for d in devices]}
    else:
        # Already a list of device resources, rather than a promoted OEM link.
        devices = [_Device(uri, uri) for uri in links]

    # Preserve standard links, including any extra fields on them. One failed
    # optional collection must not undo discovery on the other devices.
    functions = {
        ref["@odata.id"]: ref
        for ref in data.get("PCIeFunctions") or []
        if isinstance(ref, dict) and ref.get("@odata.id")
    }
    for device in devices:
        try:
            for uri in _function_ids(client, device):
                functions.setdefault(uri, {"@odata.id": uri})
        except Exception:
            _log.debug(
                "Could not read PCIe functions for %s", device.uri, exc_info=True
            )
    if not functions:
        return data
    return {
        **data,
        "PCIeFunctions": list(functions.values()),
        "PCIeFunctions@odata.count": len(functions),
    }


# Register so the proxy can look up by vendor
register_system_response_expander("HPE", expand_system_response_hpe)
