# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Asama Inc.

"""HPE-specific ComputerSystem normalizer.

Promotes Oem.Hpe.Links.PCIDevices to top-level PCIeDevices (as a Links-style
array) so collectors can discover PCI devices via the standard Redfish path.
The OEM link is left in place.

Also registers a system response expander: expands PCIeDevices from the system's Chassis PCIeDevices
and enriches PCIeFunctions from each device's collection.
"""

from __future__ import annotations

import copy
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs

from ...optional import OMIT, optional
from ...request_rewrites import filter_page_query, sdk_page_query
from ...system_expanders import register_system_response_expander
from ...types import NormalizationContext, PrefetchRedfishClient
from ...url_rewrites import rewrite_odata_id
from ..pci_devices._hpe_membership import (
    Device,
    chassis_device_ids,
    chassis_link_ids,
    child_id,
    collection_ids,
    complete_array,
    member_ids,
    oem_collection_path,
    promoted_collection,
    read_document,
    read_with_status,
    system_chassis,
)
from ..pci_devices.hpe import get_hpe_pcidevice_grouping
from .base import BaseComputerSystemNormalizer


def _hpe_pcie_devices(system: dict[str, Any]) -> Dict[str, Any] | List[Any] | None:
    """Return PCIeDevices link, promoting HPE OEM PCIDevices when present."""
    standard = system.get("PCIeDevices")
    if "PCIeDevices" in system:
        return standard if isinstance(standard, (dict, list)) else None

    path = oem_collection_path(system)
    if path:
        return [{"@odata.id": rewrite_odata_id(path)}]
    return None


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
    hpe = oem.get("Hpe")
    if not isinstance(hpe, dict):
        hpe = {}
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


class _UnreportedLinks(list[Any]):
    """An empty JSON array for field-map callers, with no native membership evidence."""


def _links_or_placeholder(value: Any) -> Any:
    return _UnreportedLinks() if value is None else value


class HPEComputerSystemNormalizer(BaseComputerSystemNormalizer):
    """ComputerSystem normalizer for HPE; promotes PCIDevices from Oem to top-level."""

    def field_map(self) -> Dict[str, Any]:
        base = super().field_map()
        return {
            **base,
            # An omitted device array may need recovery after projection.
            # Keep [] intact until we can check for a same-system OEM link.
            "PCIeDevices": lambda ctx: _links_or_placeholder(
                _hpe_pcie_devices(ctx.data)
            ),
            "PCIeDevices@odata.count": optional("PCIeDevices@odata.count"),
            "PCIeDevices@odata.nextLink": optional("PCIeDevices@odata.nextLink"),
            # Preserve the distinction between native [] and unknown until expansion.
            "PCIeFunctions": lambda ctx: _links_or_placeholder(
                ctx.data.get("PCIeFunctions")
            ),
            "PCIeFunctions@odata.count": optional("PCIeFunctions@odata.count"),
            "PCIeFunctions@odata.nextLink": optional("PCIeFunctions@odata.nextLink"),
            "HostWatchdogTimer": lambda _ctx: OMIT,
            "MemorySummary": _hpe_memory_summary,
            "Oem": _hpe_system_oem,
        }


# -----------------------------------------------------------------------------
# System response expander: PCIeDevices from Chassis + PCIeFunctions enrichment
# -----------------------------------------------------------------------------


def _expand_hpe_system_pcie_devices(
    data: dict[str, Any], path: str, client: PrefetchRedfishClient
) -> tuple[dict[str, Any], tuple[Device, ...] | None]:
    """Keep each canonical link paired with the source that established it."""
    links = data.get("PCIeDevices")
    if not complete_array(data, "PCIeDevices"):
        return data, None
    canonical = path + "/PCIeDevices"
    ids = member_ids(links, canonical)
    if ids:
        return data, tuple(Device(f"{canonical}/{i}", f"{canonical}/{i}") for i in ids)

    promoted = promoted_collection(data, canonical)
    if not promoted and not links:
        return data, None
    chassis = system_chassis(client, data)
    if not chassis:
        return data, None
    source = chassis + "/PCIeDevices"
    members = (
        chassis_device_ids(client, source)
        if promoted
        else chassis_link_ids(data, chassis)
    )
    if members is None:
        return data, None
    devices: tuple[Device, ...] | None
    if members:
        devices = tuple(Device(f"{canonical}/{i}", f"{source}/{i}") for i in members)
    else:
        devices = get_hpe_pcidevice_grouping(client, path + "/PCIDevices")
        if devices is None:
            return data, None
    expanded = [{"@odata.id": d.canonical} for d in devices]
    out = {**data, "PCIeDevices": expanded}
    if any(d.records is None for d in devices):
        out.pop("PCIeDevices@odata.count", None)
        return out, None
    if "PCIeDevices@odata.count" in data:
        out["PCIeDevices@odata.count"] = len(expanded)
    return out, devices


_DEVICE_FIELDS = (
    "PCIeDevices",
    "PCIeDevices@odata.count",
    "PCIeDevices@odata.nextLink",
)
_FUNCTION_FIELDS = (
    "PCIeFunctions",
    "PCIeFunctions@odata.count",
    "PCIeFunctions@odata.nextLink",
)


def _native_cursor(uri: str) -> str:
    return sdk_page_query(filter_page_query(uri.partition("?")[2]))


def _recover_projection(
    out: dict[str, Any],
    system: dict[str, Any],
    fields: tuple[str, ...],
    selected: set[str],
) -> None:
    """Fill selected native fields only if both reads describe the same page."""
    for key in fields:
        if key in out and (key not in system or out[key] != system[key]):
            return
    for key in fields:
        if key in selected and key not in out and key in system:
            out[key] = system[key]


def _native_system_page(
    data: dict[str, Any],
    path: str,
    page: str,
    client: PrefetchRedfishClient,
    selected: set[str],
) -> dict[str, Any]:
    """Recover missing native arrays on this page only. Never restart discovery."""
    fields = (*_DEVICE_FIELDS, *_FUNCTION_FIELDS)
    missing = selected.intersection(fields) - data.keys()
    # A missing nextLink alone is normal on the final page.
    if all(key.endswith("@odata.nextLink") for key in missing):
        return data
    url = f"{path}?{page}" if page else path
    system, _ = read_with_status(client, url, member=path)
    if not system or system.get("Id") not in (None, path.rsplit("/", 1)[1]):
        return data
    if _native_cursor(system.get("@odata.id", "")) not in ("", page):
        return data
    for key in ("PCIeDevices@odata.nextLink", "PCIeFunctions@odata.nextLink"):
        link = system.get(key)
        if (
            page
            and key in selected
            and isinstance(link, str)
            and _native_cursor(link) == page
        ):
            # The controller ignored the cursor and returned the same page.
            return data
    out = data.copy()
    _recover_projection(out, system, fields, selected)
    return out


def _enrich_hpe_system_pcie_functions(
    data: dict[str, Any], devices: tuple[Device, ...], client: PrefetchRedfishClient
) -> dict[str, Any]:
    """Publish an aggregate only after every device has complete membership."""
    links: list[dict[str, str]] = []
    for device in devices:
        if device.records:
            links.extend({"@odata.id": path} for path in device.synthetic_members())
            continue
        ids = collection_ids(client, device.source + "/PCIeFunctions")
        if ids is None:
            return data
        links.extend(
            {"@odata.id": f"{device.canonical}/PCIeFunctions/{i}"} for i in ids
        )
    return {**data, "PCIeFunctions": links, "PCIeFunctions@odata.count": len(links)}


def expand_system_response_hpe(
    data: Dict[str, Any],
    path: str,
    client: Any,
    *,
    proxy_request: Optional[Any] = None,
    backend_client: Optional[Any] = None,
    server_metadata: Optional[Any] = None,
) -> Dict[str, Any]:
    """HPE system response expander: expand PCIeDevices from Chassis, then enrich PCIeFunctions."""
    # A slash in a $select property path does not identify a child resource.
    path, _, query = path.partition("?")
    path = path.rstrip("/")
    system_id = child_id(path, "/redfish/v1/Systems")
    if not system_id:
        return data
    page = sdk_page_query(filter_page_query(query))
    # Match the proxy's top-level projection for repeated, comma-separated
    # and nested property paths. Leave unrelated projections untouched.
    selected = {
        key.split("/", 1)[0].strip()
        for value in parse_qs(query).get("$select", [])
        for key in value.split(",")
        if key.strip()
    }
    if selected and selected.isdisjoint((*_DEVICE_FIELDS, *_FUNCTION_FIELDS)):
        if "*" not in selected or "PCIeDevices" not in data:
            return data
    # Keep the field-map order on full reads. A placeholder is not evidence
    # of a native empty array and must not satisfy a projection or a page.
    out = data.copy()
    data = {k: v for k, v in data.items() if not isinstance(v, _UnreportedLinks)}
    for key in ("PCIeDevices", "PCIeFunctions"):
        if isinstance(out.get(key), _UnreportedLinks):
            if selected or page:
                del out[key]
            else:
                out[key] = []
    uri = data.get("@odata.id", path)
    if (
        data.get("Id") not in (None, system_id)
        or not isinstance(uri, str)
        or uri.partition("?")[0] not in (path, path + "/")
        or _native_cursor(uri) not in ("", page)
    ):
        return out
    # As in the proxy's projection, a selected array includes the link to
    # its next page, even when the array comes from a second system read.
    for field in ("PCIeDevices", "PCIeFunctions"):
        if field in selected:
            selected.add(f"{field}@odata.nextLink")
    # A first page may have no cursor of its own. Its nextLink still
    # forbids reconstructing the array from a fresh device walk.
    if proxy_request is not None and (
        page or (selected and "PCIeDevices@odata.nextLink" in data)
    ):
        return _native_system_page(data, path, page, client, selected)
    all_fields = not selected or "*" in selected
    want_devices = all_fields or not selected.isdisjoint(_DEVICE_FIELDS)
    # Native fields in the initial response always win, even if a subsequent
    # read of the system omits them or describes a different membership.
    native_functions = not data.keys().isdisjoint(_FUNCTION_FIELDS)
    want_functions = (
        all_fields or not selected.isdisjoint(_FUNCTION_FIELDS)
    ) and not native_functions
    # An iLO projection may return just the count or just the array even
    # when both were requested. A missing nextLink alone is normal.
    recover_functions = native_functions and any(
        key in selected and key not in data for key in _FUNCTION_FIELDS[:2]
    )
    if not want_devices and not want_functions and not recover_functions:
        return data

    # The proxy projects before expansion. Recover omitted chassis, device
    # and native membership evidence from the same scoped client. Copy only
    # the requested PCIe fields back into the projected response.
    source = data
    if selected and proxy_request is not None:
        links = data.get("PCIeDevices")
        if links is not None and (
            not complete_array(data, "PCIeDevices")
            or (
                not want_functions
                and not recover_functions
                and "PCIeDevices@odata.count" not in selected
                and member_ids(links, path + "/PCIeDevices")
            )
        ):
            return data
        # A projection can hide pagination or native function membership.
        # Recover it only if the full read agrees with the original device list.
        system = read_document(client, path)
        if not system or system.get("Id") not in (None, system_id):
            return data
        recovered = _hpe_pcie_devices(system)
        if recovered is None and "PCIeDevices" in system:
            return data
        if links is not None and links != recovered:
            return data
        source = {**system, "PCIeDevices": recovered if recovered is not None else []}
        count_key = "PCIeDevices@odata.count"
        if count_key in data:
            if count_key in system:
                if system[count_key] != data[count_key]:
                    return data
            elif (
                not complete_array(system, "PCIeDevices")
                or len(system["PCIeDevices"]) != data[count_key]
            ):
                return data
            source[count_key] = data[count_key]
        if recover_functions:
            _recover_projection(out, system, _FUNCTION_FIELDS, selected)

    native = not source.keys().isdisjoint(_FUNCTION_FIELDS)
    if want_devices or not native:
        source, devices = _expand_hpe_system_pcie_devices(source, path, client)
        if devices is not None and "PCIeDevices@odata.count" in selected:
            source = {**source, "PCIeDevices@odata.count": len(devices)}
        if want_functions and not native and devices is not None:
            source = _enrich_hpe_system_pcie_functions(source, devices, client)
    if want_devices:
        out.pop("PCIeDevices@odata.count", None)
        for key in _DEVICE_FIELDS:
            if key in source and (all_fields or key in selected):
                out[key] = source[key]
        if all_fields or "PCIeDevices" in selected:
            out.setdefault("PCIeDevices", [])
    if want_functions:
        for key in _FUNCTION_FIELDS:
            if key in source and (all_fields or key in selected):
                out[key] = source[key]
        # The usual placeholder has no count, unlike verified empty membership.
        if all_fields or "PCIeFunctions" in selected:
            out.setdefault("PCIeFunctions", [])
    return out


# Register so the proxy can look up by vendor
register_system_response_expander("HPE", expand_system_response_hpe)
