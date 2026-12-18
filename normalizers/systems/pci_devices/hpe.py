# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Asama Inc.

"""HPE-specific PCIeDevice normalizer.

- Derives Slot from LocationString or StructuredName when HPE does not expose
  a standard Slot property.
- Uses pci.ids to derive human-readable vendor/device names when Manufacturer
  or Model are missing.
- Registers a request rewrite so Systems/{id}/PCIeDevices is served from
  Chassis/{id}/PCIeDevices (HPE exposes PCIeDevices and PCIeFunctions under Chassis).
- Merges Chassis PCIeDevice (Manufacturer, Model, Status, etc.) with
  Systems/PCIDevices (LocationString, StructuredName, bus/location) for a full
  Redfish PCIeDevice response.
"""

from __future__ import annotations

import logging
import re
from collections import defaultdict
from typing import Any, Dict, Optional
from urllib.parse import parse_qsl

from redpool import pci_ids
from redpool.redfish_client import redfish_get_json, release_rest_response

from ...evaluator import evaluate
from ...optional import omit_if_null
from ...pci_class_code import normalize_pci_class_code, pci_id_to_int
from ...pcie_display import coalesce_pcie_device_model, prefer_pcie_device_product_model
from ...apply import normalize_resource
from ...request_rewrites import (
    FETCH_ORIGINAL,
    FetchOriginal,
    InvalidRewriteResponse,
    RequestRewriteRule,
    RewriteCall,
    RewriteFailure,
    filter_page_query,
    register_request_rewrite,
    sdk_page_query,
)
from ...types import NormalizationContext, PrefetchRedfishClient, RedfishGetResponse
from ...url_rewrites import rewrite_odata_id
from ...vendor_id import normalize_vendor_id
from ._hpe_membership import (
    Device,
    chassis_link_ids,
    child_id,
    collection_ids,
    complete_array,
    forget_device_pages,
    is_hpe_pci_type,
    member_ids,
    member_path,
    note_device_page,
    page_uses_chassis,
    promoted_collection,
    read_document,
    read_with_status,
    record_membership,
    system_chassis,
    verified_rows,
)
from .base import (
    COLLECTION_MAPPING,
    BaseSystemsPCIeDeviceNormalizer,
    pci_device_oem,
    pci_device_links,
    pcie_functions_link,
    pcie_interface,
    pci_device_status,
)
from .pcie_functions.base import (
    COLLECTION_MAPPING as PCIE_FUNCTION_COLLECTION_MAPPING,
    BaseSystemsPCIeFunctionNormalizer,
)

_log = logging.getLogger(__name__)

_PCIE_DEVICE_TYPES = frozenset({"SingleFunction", "MultiFunction", "Simulated"})

# Fields to merge from Systems/PCIDevices (HpeServerPciDevice) into Chassis PCIeDevice
# so the response satisfies Redfish PCIeDevice and our Slot derivation.
_SYSTEMS_PCI_FIELDS_TO_MERGE = (
    "LocationString",
    "StructuredName",
    "BusNumber",
    "SegmentNumber",
    "DeviceNumber",
    "FunctionNumber",
    "ClassCode",
    "SubclassCode",
    "DeviceLocation",
    "DeviceType",
    "UEFIDevicePath",
    "Bifurcated",
    "DeviceInstance",
    "DeviceSubInstance",
    "VendorID",
    "DeviceID",
    "SubsystemVendorID",
    "SubsystemDeviceID",
)


def _pci_id_lookup_hex(val: Any) -> Optional[str]:
    """Format a PCI id for pci.ids lookup (lowercase 4 hex chars)."""
    n = pci_id_to_int(val)
    return None if n is None else f"{n:04x}"


# -----------------------------------------------------------------------------
# Slot derivation (normalizer)
# -----------------------------------------------------------------------------


def _slot_from_hpe(ctx: NormalizationContext) -> Dict[str, Any]:
    """Derive Slot from HPE LocationString and/or StructuredName.

    When both are present: Info = LocationString (human-readable),
    ServiceLabel = StructuredName (structured identifier). Otherwise use
    whichever is available for both fields.
    """
    location_string = ctx.data.get("LocationString")
    structured = ctx.data.get("StructuredName")
    has_loc = isinstance(location_string, str) and location_string.strip()
    has_struct = isinstance(structured, str) and structured.strip()

    if has_loc:
        info = location_string
        service_label = structured if has_struct else location_string
        return {
            "Location": {
                "Info": info,
                "PartLocation": {
                    "ServiceLabel": service_label,
                    "LocationType": "Slot",
                },
            },
        }
    if has_struct:
        return {
            "Location": {
                "Info": structured,
                "PartLocation": {
                    "ServiceLabel": structured.replace(".", " "),
                    "LocationType": "Slot",
                },
            },
        }
    return {}


def _effective_hpe_slot(ctx: NormalizationContext) -> Dict[str, Any]:
    """Use a Systems-derived slot when one exists. Otherwise keep the Chassis slot."""
    derived = _slot_from_hpe(ctx)
    if derived:
        return derived
    slot = ctx.data.get("Slot")
    if isinstance(slot, dict) and slot:
        return slot
    return {}


def _is_hpe_pci_device(ctx: NormalizationContext) -> bool:
    """True for an iLO ``HpeServerPciDevice`` payload. HPE also serves standard PCIeDevices."""
    return is_hpe_pci_type(ctx.odata_type)


def _hpe_pcie_interface(ctx: NormalizationContext) -> Dict[str, Any]:
    return {} if _is_hpe_pci_device(ctx) else pcie_interface(ctx)


def _hpe_pcie_functions_link(ctx: NormalizationContext) -> Dict[str, Any] | None:
    if not _is_hpe_pci_device(ctx):
        return pcie_functions_link(ctx)
    path = rewrite_odata_id(ctx.odata_id).rstrip("/") + "/PCIeFunctions"
    if "PCIeFunctions" in ctx.data:
        link = ctx.data["PCIeFunctions"]
        uri = link.get("@odata.id") if isinstance(link, dict) else None
        if not isinstance(uri, str) or rewrite_odata_id(uri) not in (path, path + "/"):
            return None
    else:
        fn = ctx.data.get("FunctionNumber")
        if (
            type(fn) is not int
            or fn < 0
            or not ctx.prefetched.get("verified_functions")
        ):
            return None
    return {"@odata.id": path}


def _hpe_status(ctx: NormalizationContext) -> Dict[str, Any]:
    if _is_hpe_pci_device(ctx):
        # HpeServerPciDevice does not expose Status; per Redfish DSP0266,
        # use null when value is unknown (schema allows null for State and Health).
        return {"State": None, "Health": None}
    return pci_device_status(ctx)


def _hpe_links(ctx: NormalizationContext) -> Dict[str, Any]:
    return {} if _is_hpe_pci_device(ctx) else pci_device_links(ctx)


def _hpe_oem_dict(ctx: NormalizationContext) -> Dict[str, Any]:
    """Return Oem.Hpe dict when present (HPE PCI fields may live here)."""
    oem = ctx.data.get("Oem")
    if not isinstance(oem, dict):
        return {}
    hpe = oem.get("Hpe")
    return hpe if isinstance(hpe, dict) else {}


def _hpe_device_type(ctx: NormalizationContext) -> str | None:
    """Redfish DeviceType is SingleFunction, MultiFunction, or Simulated.

    iLO ``HpeServerPciDevice.DeviceType`` is a location label such as
    ``Flexible LOM``. Keep a real enum value. The label is not a PCIeDevice property.
    """
    raw = ctx.data.get("DeviceType")
    if raw in _PCIE_DEVICE_TYPES:
        return raw
    # A single HPE device does not say how many functions it has, so DeviceType is
    # omitted rather than guessed as SingleFunction.
    return None


def _pci_field(ctx: NormalizationContext, key: str) -> Any:
    """Resolve a PCI id field from top-level or Oem.Hpe."""
    v = ctx.data.get(key)
    if v is not None and v != "":
        return v
    return _hpe_oem_dict(ctx).get(key)


class HpeSystemsPCIeDeviceNormalizer(BaseSystemsPCIeDeviceNormalizer):
    """PCIeDevice normalizer for HPE.

    - Derives Slot from LocationString or StructuredName.
    - Fills in Manufacturer and Model from pci.ids when missing.
    """

    def prefetch(self, ctx: NormalizationContext) -> None:
        """Verify generated links for both raw and rewritten OEM device reads."""
        super().prefetch(ctx)
        fn = ctx.data.get("FunctionNumber")
        if (
            ctx.client is None
            or not _is_hpe_pci_device(ctx)
            or "PCIeFunctions" in ctx.data
            or type(fn) is not int
            or fn < 0
            or not isinstance(ctx.odata_id, str)
        ):
            return
        path = rewrite_odata_id(ctx.odata_id).rstrip("/")
        collection, _, member = path.rpartition("/")
        system, _, kind = collection.rpartition("/")
        if kind != "PCIeDevices" or not child_id(system, "/redfish/v1/Systems"):
            return
        single = ctx.prefetched.get("single_row", False)
        if not single:
            known = verified_rows(ctx.client, collection)
            if known is not None:
                ctx.prefetched["verified_functions"] = member in known
                return
        groups = get_hpe_pcidevice_grouping(
            ctx.client,
            system + "/PCIDevices",
            single_row=member if single else None,
            known_row=(member, ctx.data),
            required_row=member,
        )
        ctx.prefetched["verified_functions"] = any(
            member in (device.records or ()) for device in groups or ()
        )

    def field_map(self) -> Dict[str, Any]:
        fm = super().field_map()

        def _manufacturer_raw(ctx: NormalizationContext) -> Any:
            if ctx.data.get("Manufacturer"):
                return ctx.data.get("Manufacturer")
            vid = _pci_id_lookup_hex(_pci_field(ctx, "VendorID"))
            name, _, _ = pci_ids.lookup_pci_names(vid)
            return name

        def _model(ctx: NormalizationContext) -> Any:
            chosen = prefer_pcie_device_product_model(
                ctx.data.get("Model"),
                ctx.data.get("Name"),
                ctx.data.get("PartNumber"),
            )
            if chosen is not None:
                return chosen
            if ctx.data.get("Model"):
                return ctx.data.get("Model")
            vid = _pci_id_lookup_hex(_pci_field(ctx, "VendorID"))
            did = _pci_id_lookup_hex(_pci_field(ctx, "DeviceID"))
            svid = _pci_id_lookup_hex(_pci_field(ctx, "SubsystemVendorID"))
            sdid = _pci_id_lookup_hex(_pci_field(ctx, "SubsystemDeviceID"))
            _, dev_name, subsys_name = pci_ids.lookup_pci_names(vid, did, svid, sdid)
            inferred = subsys_name or dev_name
            if inferred:
                return inferred
            return coalesce_pcie_device_model(
                ctx.data.get("Model"),
                ctx.data.get("Name"),
                ctx.data.get("Description"),
            )

        return {
            **fm,
            "DeviceType": omit_if_null(_hpe_device_type),
            "Slot": _effective_hpe_slot,
            "Manufacturer": lambda ctx: normalize_vendor_id(_manufacturer_raw(ctx)),
            "Model": _model,
            "PCIeInterface": _hpe_pcie_interface,
            "PCIeFunctions": omit_if_null(_hpe_pcie_functions_link),
            "Status": _hpe_status,
            "Links": _hpe_links,
            "Oem": pci_device_oem,
        }


# -----------------------------------------------------------------------------
# Merge Chassis PCIeDevice + Systems/PCIDevices for full Redfish response
# -----------------------------------------------------------------------------


def _get_chassis_pci_ids(
    client: Any, chassis_device_path: str, chassis_body: Dict[str, Any]
) -> Optional[tuple[int, int, int, int]]:
    """Get (VendorID, DeviceID, SubsystemVendorID, SubsystemDeviceID) from Chassis device or its first PCIeFunction."""
    # Some Chassis PCIeDevice resources expose PCI ids directly (varying casing)
    for vid_key in ("VendorID", "VendorId"):
        vid = pci_id_to_int(chassis_body.get(vid_key))
        if vid is not None:
            did = pci_id_to_int(
                chassis_body.get("DeviceID") or chassis_body.get("DeviceId")
            )
            svid = pci_id_to_int(
                chassis_body.get("SubsystemVendorID")
                or chassis_body.get("SubsystemVendorId")
            )
            sdid = pci_id_to_int(
                chassis_body.get("SubsystemDeviceID")
                or chassis_body.get("SubsystemDeviceId")
            )
            if did is not None:
                return (vid, did, svid or 0, sdid or 0)
    # Otherwise read from first PCIeFunction
    try:
        func_coll_path = chassis_device_path.rstrip("/") + "/PCIeFunctions"
        func_coll = redfish_get_json(client, func_coll_path)
        members = func_coll.get("Members") or []
        if not members or not isinstance(members[0], dict):
            return None
        func_url = (members[0].get("@odata.id") or "").strip()
        if not func_url or not func_url.startswith("/"):
            return None
        func_path = func_url.split("?", 1)[0]
        func_body = redfish_get_json(client, func_path)
        vid = pci_id_to_int(func_body.get("VendorId") or func_body.get("VendorID"))
        did = pci_id_to_int(func_body.get("DeviceId") or func_body.get("DeviceID"))
        svid = pci_id_to_int(
            func_body.get("SubsystemVendorId") or func_body.get("SubsystemVendorID")
        )
        sdid = pci_id_to_int(
            func_body.get("SubsystemId") or func_body.get("SubsystemDeviceID")
        )
        if vid is not None and did is not None:
            return (vid, did, svid or 0, sdid or 0)
    except Exception:
        pass
    return None


def _norm_path(url: Any) -> str:
    return str(url or "").split("?", 1)[0].strip().rstrip("/")


def _usable_serial(serial: Any) -> str | None:
    if not isinstance(serial, str):
        return None
    text = serial.strip()
    if not text or text.upper().startswith("DUMMY-"):
        return None
    return text


def _candidate_from_devices(
    client: Any,
    chassis_device_path: str,
    chassis_body: Dict[str, Any],
    candidates: list[tuple[str, Dict[str, Any]]],
) -> Optional[Dict[str, Any]]:
    """Pick the candidate whose Chassis HpeServerDevice shares the chassis serial.

    Returns None unless the serial is real and exactly one candidate's Device
    carries it.
    """
    serial = _usable_serial(chassis_body.get("SerialNumber"))
    m = re.match(r"(.*?/Chassis/[^/]+)/", chassis_device_path)
    if serial is None or m is None:
        return None
    by_path = {_norm_path(path): body for path, body in candidates}
    matches: list[Dict[str, Any]] = []
    try:
        coll = redfish_get_json(client, m.group(1) + "/Devices")
        for member in coll.get("Members") or []:
            url = (
                _norm_path(member.get("@odata.id")) if isinstance(member, dict) else ""
            )
            if not url:
                continue
            device = redfish_get_json(client, url)
            if _usable_serial(device.get("SerialNumber")) != serial:
                continue
            instances = device.get("DeviceInstances") or []
            if not instances or not isinstance(instances[0], dict):
                continue
            target = by_path.get(_norm_path(instances[0].get("@odata.id")))
            if target is not None:
                matches.append(target)
    except Exception:
        return None
    return matches[0] if len(matches) == 1 else None


def _same_location(candidates: list[tuple[str, Dict[str, Any]]]) -> bool:
    """True when every candidate reports the same LocationString.

    The ports of one multi-function adapter share ids and location, so the slot
    is not in doubt even though the candidates are distinct PCIDevices.
    """
    first = candidates[0][1].get("LocationString")
    return bool(first) and all(b.get("LocationString") == first for _, b in candidates)


def merge_chassis_pcie_device_with_systems(
    client: Any,
    chassis_device_path: str,
    chassis_body: Dict[str, Any],
    system_base: str,
) -> Dict[str, Any]:
    """Merge Chassis PCIeDevice response with matching Systems/PCIDevices (HpeServerPciDevice) data.

    Chassis has Manufacturer, Model, Status, FirmwareVersion, etc.; Systems has
    LocationString, StructuredName, bus/location. Returns a single dict suitable
    for Redfish PCIeDevice and for the HPE normalizer (Slot from LocationString/StructuredName).

    Correlation: there is no common field between Chassis PCIeDevice/PCIeFunction and
    Systems HpeServerPciDevice (Chassis does not expose Segment/Bus/Device/Function).
    We match by PCI ids: (VendorID, DeviceID, SubsystemVendorID, SubsystemDeviceID)
    from the Chassis first PCIeFunction vs Systems PCIDevice. When several Systems
    devices share those ids, the Chassis HpeServerDevice with the same real
    SerialNumber links to the right one through DeviceInstances. When that does
    not settle it and the candidates sit in different locations, only fields
    identical across the candidates are merged, so no slot is assigned.
    """
    merged = dict(chassis_body)
    chassis_ids = _get_chassis_pci_ids(client, chassis_device_path, chassis_body)
    if chassis_ids is None:
        return merged
    vid, did, svid, sdid = chassis_ids
    try:
        pcidev_path = system_base.rstrip("/") + "/PCIDevices"
        coll = redfish_get_json(client, pcidev_path)
        candidates: list[tuple[str, Dict[str, Any]]] = []
        for m in coll.get("Members") or []:
            if not isinstance(m, dict):
                continue
            member_url = (m.get("@odata.id") or "").strip()
            if not member_url:
                continue
            member_path = member_url.split("?", 1)[0]
            if not member_path.startswith("/"):
                member_path = "/redfish/v1/" + member_path.lstrip("/")
            member_body = redfish_get_json(client, member_path)
            m_vid = pci_id_to_int(member_body.get("VendorID"))
            m_did = pci_id_to_int(member_body.get("DeviceID"))
            m_svid = pci_id_to_int(member_body.get("SubsystemVendorID"))
            m_sdid = pci_id_to_int(member_body.get("SubsystemDeviceID"))
            if (m_vid, m_did, m_svid or 0, m_sdid or 0) == (vid, did, svid, sdid):
                candidates.append((member_path, member_body))
        chosen: Optional[Dict[str, Any]] = None
        if len(candidates) == 1:
            chosen = candidates[0][1]
        elif len(candidates) > 1:
            chosen = _candidate_from_devices(
                client, chassis_device_path, chassis_body, candidates
            )
            if chosen is None and _same_location(candidates):
                chosen = candidates[0][1]
            if chosen is None:
                _log.debug(
                    "Ambiguous PCI match for %s: %d Systems PCIDevices share ids; "
                    "merging only fields common to all",
                    chassis_device_path,
                    len(candidates),
                )
                for key in _SYSTEMS_PCI_FIELDS_TO_MERGE:
                    values = [body.get(key) for _, body in candidates]
                    if values[0] is not None and all(v == values[0] for v in values):
                        merged[key] = values[0]
        if chosen is not None:
            for key in _SYSTEMS_PCI_FIELDS_TO_MERGE:
                if key in chosen and chosen[key] is not None:
                    merged[key] = chosen[key]
    except Exception:
        pass
    # Chassis PCIeDevice often omits PCI ids at device level; pci.ids Model/Manufacturer
    # need integers on the merged payload (ids come from first PCIeFunction or match).
    if chassis_ids is not None:
        vid, did, svid, sdid = chassis_ids
        if merged.get("VendorID") in (None, ""):
            merged["VendorID"] = vid
        if merged.get("DeviceID") in (None, ""):
            merged["DeviceID"] = did
        if merged.get("SubsystemVendorID") in (None, ""):
            merged["SubsystemVendorID"] = svid
        if merged.get("SubsystemDeviceID") in (None, ""):
            merged["SubsystemDeviceID"] = sdid
    return merged


# -----------------------------------------------------------------------------
# Request rewrite: point Systems/{id}/PCIeDevices at the system's Chassis PCIeDevices
# -----------------------------------------------------------------------------


def _hpe_systems_pcie_matches(path: str) -> bool:
    return re.match(r"/redfish/v1/Systems/[^/]+/PCIeDevices(?:/|$)", path) is not None


_DEFAULT_CHASSIS = "/redfish/v1/Chassis/1"
_CHASSIS_PCIE_RE = re.compile(r"/redfish/v1/Chassis/[^/]+/PCIeDevices")


def _hpe_systems_pcie_backend_path(path: str, chassis: Optional[str] = None) -> str:
    """Map /redfish/v1/Systems/{id}/PCIeDevices/... to {chassis}/PCIeDevices/...

    ``chassis`` is the system's Chassis; Chassis/1 is used only when no client is
    available to resolve it.
    """
    target = (chassis or _DEFAULT_CHASSIS).lstrip("/")
    return re.sub(
        r"/redfish/v1/Systems/[^/]+",
        lambda _m: "/" + target,
        path,
        count=1,
    )


def _hpe_systems_pcie_response_rewrite(
    path: str, chassis: Optional[str] = None
) -> tuple[str, str]:
    """Return (from_prefix, to_prefix) for rewriting Chassis URIs to Systems in response.

    Chassis/1 is used only when no client is available to resolve ``chassis``.
    """
    from_prefix = f"{chassis or _DEFAULT_CHASSIS}/PCIeDevices"
    parts = path.strip("/").split("/")
    try:
        i = parts.index("v1")
    except ValueError:
        return from_prefix, "/redfish/v1/Systems/1/PCIeDevices"
    after = parts[i + 1 :]
    if len(after) >= 3 and after[0] == "Systems" and after[2] == "PCIeDevices":
        system_id = after[1]
        to_prefix = f"/redfish/v1/Systems/{system_id}/PCIeDevices"
    else:
        to_prefix = "/redfish/v1/Systems/1/PCIeDevices"
    return from_prefix, to_prefix


# -----------------------------------------------------------------------------
# Conditional fallback when the Chassis PCIeDevices collection is empty (e.g. DL360, DL380)
# -----------------------------------------------------------------------------


def _first_int(*values: Any) -> int | None:
    """First value that is an int, or a decimal string, as an int. None otherwise."""
    for v in values:
        if isinstance(v, bool):
            continue
        if isinstance(v, int):
            return v
        if isinstance(v, str) and v.strip().isdigit():
            return int(v.strip(), 10)
    return None


def _pci_id_hex(val: Any) -> str | None:
    """Format PCI id as 0xXXXX for Redfish; None when the BMC did not send one."""
    n = pci_id_to_int(val)
    return None if n is None else f"0x{n:04X}"


def build_synthetic_pcie_function_from_pcidevice(
    device_body: Dict[str, Any],
    function_odata_id: str,
    device_odata_id: str,
    *,
    function_index: int = 1,
) -> Dict[str, Any]:
    """Build a minimal PCIeFunction resource from HpeServerPciDevice (or normalized PCIeDevice) for gofish.

    function_index is 1-based; used for Id, FunctionId, and Name (e.g. "Function 2").
    """
    oem = (device_body.get("Oem") or {}).get("Hpe") or {}
    vid = oem.get("VendorID") or device_body.get("VendorID")
    did = oem.get("DeviceID") or device_body.get("DeviceID")
    svid = oem.get("SubsystemVendorID") or device_body.get("SubsystemVendorID")
    sdid = oem.get("SubsystemDeviceID") or device_body.get("SubsystemDeviceID")
    class_code = oem.get("ClassCode") or device_body.get("ClassCode")
    subclass = oem.get("SubclassCode") or device_body.get("SubclassCode")

    raw_for_norm: Any = None
    if isinstance(class_code, int) and isinstance(subclass, int):
        raw_for_norm = (class_code << 16) | (subclass << 8)
    elif isinstance(class_code, str):
        raw_for_norm = class_code
    elif isinstance(class_code, int):
        raw_for_norm = class_code

    class_hex: str | None = None
    if raw_for_norm is not None:
        class_hex_o = normalize_pci_class_code(raw_for_norm)
        class_hex = class_hex_o if isinstance(class_hex_o, str) else None

    from .base import device_class_from_pci_class

    base_class: int | None = None
    if class_hex is not None:
        try:
            base_class = (int(class_hex, 16) >> 16) & 0xFF
        except (ValueError, TypeError):
            base_class = None
    # DeviceClass is an enum without null: left out when the class is unknown.
    device_class = device_class_from_pci_class(base_class)
    function_number = _first_int(
        device_body.get("FunctionNumber"), oem.get("FunctionNumber")
    )
    # Keep function Name aligned with the underlying PCIDevice Name so the
    # collector's device.Name (taken from the first function) matches the
    # adapter name, even for multi-function devices.
    name = (device_body.get("Name") or "Function 1").strip() or "Function 1"
    out: Dict[str, Any] = {
        "@odata.context": "/redfish/v1/$metadata#PCIeFunction.PCIeFunction",
        "@odata.id": function_odata_id,
        "@odata.type": BaseSystemsPCIeFunctionNormalizer().field_map()["@odata.type"],
        "Id": str(function_index),
        "Name": name,
        "Description": device_body.get("Description") or "",
        # FunctionId is the BMC's FunctionNumber; null when the BMC did not send it.
        "FunctionId": function_number,
        "ClassCode": class_hex,
        "DeviceId": _pci_id_hex(did),
        "VendorId": _pci_id_hex(vid),
        "SubsystemId": _pci_id_hex(sdid),
        "SubsystemVendorId": _pci_id_hex(svid),
        "Status": {},
        "Links": {"PCIeDevice": {"@odata.id": device_odata_id}},
        "Oem": {},
    }
    # FunctionType is not reported by HPE; omitted rather than assumed "Physical".
    if device_class is not None:
        out["DeviceClass"] = device_class
    return out


def build_synthetic_pcie_function_collection(
    collection_odata_id: str,
    member_odata_ids: list[str],
) -> Dict[str, Any]:
    """Build a PCIeFunctionCollection for synthetic HPE functions."""
    members = [{"@odata.id": mid} for mid in member_odata_ids]
    return {
        "@odata.context": "/redfish/v1/$metadata#PCIeFunctionCollection.PCIeFunctionCollection",
        "@odata.id": collection_odata_id,
        "@odata.type": PCIE_FUNCTION_COLLECTION_MAPPING["@odata.type"],
        "Members": members,
        "Members@odata.count": len(members),
        "Description": "Collection of PCIe Functions",
        "Name": "PCIeFunctionCollection",
        "Oem": {},
    }


# -----------------------------------------------------------------------------
# Grouping: same physical device = same (Segment,Bus,Device,VendorID,DeviceID,Subsystem*)
# -----------------------------------------------------------------------------


def _empty_slot_location(d: dict[str, Any]) -> str | None:
    """Recognize explicitly empty slots and drive bays in iLO inventory."""
    location = d.get("StructuredName")
    if (
        d.get("VendorID") == d.get("DeviceID") == 0xFFFF
        and isinstance(location, str)
        and location.strip()
        and re.fullmatch(r"Empty (slot|Drive Bay) [0-9]+", d.get("Name", ""), re.I)
        and "PCIeFunctions" not in d
    ):
        return location.strip()
    return None


def _physical_device_key(d: dict[str, Any]) -> tuple | None:
    """Separate explicitly empty locations even if firmware reuses the address."""
    address = (d.get("SegmentNumber"), d.get("BusNumber"), d.get("DeviceNumber"))
    ids = (
        d.get("VendorID"),
        d.get("DeviceID"),
        d.get("SubsystemVendorID"),
        d.get("SubsystemDeviceID"),
    )
    if any(type(n) is not int or n < 0 for n in address):
        return None
    parsed = tuple(pci_id_to_int(v) for v in ids)
    if any(v not in (None, "") and n is None for v, n in zip(ids, parsed)):
        return None
    return address, parsed, _empty_slot_location(d)


def _valid_oem_card(dev: dict[str, Any], member: str) -> bool:
    """Require an identifiable HpeServerPciDevice before using its data."""
    oem = dev.get("Oem", {})
    return (
        str(dev.get("Id", member)) == member
        and is_hpe_pci_type(dev.get("@odata.type"))
        and isinstance(dev.get("Name", ""), str)
        and isinstance(oem, dict)
        and isinstance(oem.get("Hpe", {}), dict)
    )


def _member_order(member: str) -> tuple[int, str]:
    return (int(member) if member.isdigit() else 999999, member)


def _native_function_parent(
    row: dict[str, Any], public: str, source: str
) -> str | None:
    """Only the two local spellings of this same device can own its functions."""
    link = row.get("PCIeFunctions")
    uri = link.get("@odata.id") if isinstance(link, dict) else None
    if isinstance(uri, str):
        for parent in (public, source):
            if uri.removesuffix("/") == parent + "/PCIeFunctions":
                return parent
    return None


def get_hpe_pcidevice_grouping(
    client: PrefetchRedfishClient,
    collection_path: str,
    *,
    body: dict[str, Any] | None = None,
    single_row: str | None = None,
    known_row: tuple[str, dict[str, Any]] | None = None,
    required_row: str | None = None,
    failure: RewriteFailure | None = None,
) -> tuple[Device, ...] | None:
    """A complete list establishes device links even if a row cannot establish functions."""
    canonical = collection_path.removesuffix("/PCIDevices") + "/PCIeDevices"
    members = collection_ids(client, collection_path, body=body, failure=failure)
    if members is None:
        if single_row is None:
            record_membership(client, canonical, ())
        return None
    if required_row is not None and required_row not in members:
        # A complete collection already excludes the requested device. Any
        # failures reading other rows would be unrelated to this 404.
        return None
    if single_row is not None:
        # A mixed-firmware alias refers to one row outside the chassis range.
        if single_row not in members:
            return None
        members = (single_row,)
    elif required_row is not None and known_row is None:
        # A controller-supplied function link does not depend on other rows.
        # Check its own parent before an unrelated failed read can stop the walk.
        members = (required_row, *(i for i in members if i != required_row))
    # Retain every known link, including rows we may never reach after a timeout.
    devices = {
        i: Device(f"{canonical}/{i}", f"{collection_path}/{i}", None)
        for i in sorted(members, key=_member_order)
    }

    def result() -> tuple[Device, ...]:
        rows = tuple(devices.values())
        if single_row is None:
            record_membership(client, canonical, rows)
        return rows

    groups: dict[tuple, list[tuple[int, str, dict[str, Any]]]] = defaultdict(list)
    addresses: dict[tuple, list[tuple]] = defaultdict(list)
    id_fields: dict[tuple, set[tuple[bool, ...]]] = defaultdict(set)
    ambiguous: set[tuple] = set()
    for member in members:
        path = devices[member].source
        public = devices[member].canonical
        dev: dict[str, Any] | None
        if known_row is not None and known_row[0] == member:
            dev = known_row[1]
        else:
            dev, _ = read_with_status(client, path, member=public, failure=failure)
        # An unidentified row could precede any other function in its group.
        # Stop immediately: even a successful later read cannot prove ordinals.
        if not dev or not _valid_oem_card(dev, member):
            return result()
        parent = _native_function_parent(dev, public, path)
        if parent:
            devices[member] = Device(public, parent)
            if member == required_row:
                return (devices[member],)
        key = _physical_device_key(dev)
        if key is None:
            return result()
        address, ids, _ = key
        id_fields[address].add(tuple(i is not None for i in ids))
        fn = dev.get("FunctionNumber")
        if type(fn) is int and fn >= 0:
            addresses[address, fn].append(key)
        if "PCIeFunctions" in dev:
            # An advertised collection and synthetic rows cannot be merged.
            ambiguous.add(key)
            continue
        if type(fn) is not int or fn < 0:
            ambiguous.add(key)
            continue
        groups[key].append((fn, member, dev))

    # A repeated address is safe only when *every* row identifies a different
    # empty location. A real device or a repeated location blocks the whole set.
    for keys in addresses.values():
        if len(keys) > 1:
            slots = {location for _, _, location in keys}
            if None in slots or len(slots) != len(keys):
                ambiguous.update(keys)

    for key, entries in groups.items():
        # Losing an ID on just one function could split a card and reassign
        # its ordinals. Other bus/device addresses are still independent.
        if key in ambiguous or len(id_fields[key[0]]) > 1:
            continue
        # The group is named for its minimum backend ID. Function ordinals
        # instead follow FunctionNumber, then backend ID.
        records = {member: dev for _, member, dev in sorted(entries)}
        group = min(records, key=_member_order)
        for member in records:
            if member != group:
                del devices[member]
        devices[group] = Device(
            f"{canonical}/{group}", f"{collection_path}/{group}", records
        )
    return result()


# -----------------------------------------------------------------------------
# Request rewrite hooks (proxy calls these; no vendor logic in proxy)
# -----------------------------------------------------------------------------


def _hpe_resolve_backend(client: Any, path: str) -> tuple[str, str, str]:
    prepared = _hpe_prepare_get(client, path)
    if prepared is None:
        raise InvalidRewriteResponse("Cannot identify the source of this HPE device")
    return prepared[0]


def _unverified_member_get(
    client: PrefetchRedfishClient,
    route: tuple[str, str, str],
    other: str,
    device_id: str,
    page_query: str | None,
    failure: RewriteFailure | None,
) -> tuple[tuple[str, str, str], Any] | None:
    """A failed list cannot make a successful but ambiguous card authoritative."""
    if page_query is None:
        return None  # A lookup-only call cannot transfer a response.
    backend, _, public = route
    url = f"{backend}?{sdk_page_query(page_query)}" if page_query else backend
    response: RedfishGetResponse | None
    response = client.get(url)
    try:
        # Leave every definitive error alone. In particular a denial must
        # never be retried through another spelling of the device URL.
        if response.status == 200:
            _, status = read_with_status(
                client,
                f"{other}/{device_id}",
                member=f"{public}/{device_id}",
                failure=failure,
            )
            if status != 404:
                return None
        result = route, response
        response = None
        return result
    finally:
        release_rest_response(response)


def _unresolved_get(
    client: PrefetchRedfishClient,
    chassis_route: tuple[str, str, str],
    oem_route: tuple[str, str, str],
    device_id: str | None,
    page_query: str | None,
    failure: RewriteFailure | None,
    failed_list: str | None = None,
) -> tuple[tuple[str, str, str], Any] | None:
    """Resolve a page or member when unfiltered lists cannot identify its source."""
    _, cards, public = chassis_route
    source = oem_route[1]
    response: RedfishGetResponse | None
    if not device_id:
        if not page_query:
            return chassis_route, None
        query = sdk_page_query(page_query)
        # Query both spellings only on a 404. Keep the response that actually
        # supplied the page, including its headers, for the proxy.
        route = oem_route if failed_list == source else chassis_route
        response = client.get(f"{route[1]}?{query}")
        if response.status == 404 and failed_list is None:
            release_rest_response(response)
            route = oem_route
            response = client.get(f"{source}?{query}")
        try:
            if response.status == 200:
                note_device_page(client, public, cards, route[1], response.dict)
            result = route, response
            response = None
            return result
        finally:
            release_rest_response(response)

    # The device and its functions must always use the same parent. Never
    # switch to a namesake because one function happens to be missing.
    device = f"{public}/{device_id}"
    native = page_uses_chassis(client, device, cards)
    if native is not None:
        return (chassis_route if native else oem_route), None
    if failed_list is not None:
        route, other = (
            (chassis_route, source) if failed_list == cards else (oem_route, cards)
        )
        return _unverified_member_get(
            client, route, other, device_id, page_query, failure
        )
    # Only a definite 404 rules out one of the two possible parents. A
    # denial or transport failure leaves the device's identity unresolved.
    for root, alternative in ((cards, oem_route), (source, chassis_route)):
        row, status = read_with_status(
            client, f"{root}/{device_id}", member=device, failure=failure
        )
        if status == 404:
            return alternative, None
        if status != 200:
            if failure is not None and failure.status is None and 400 <= status < 600:
                failure.status = status
            return None
        if row is None or str(row.get("Id", device_id)) != device_id:
            raise InvalidRewriteResponse("HPE returned a different PCIe member")
    raise InvalidRewriteResponse(
        "Two HPE cards share this ID without an identified source"
    )


def _hpe_prepare_get(
    client: Any,
    path: str,
    *,
    page_query: str | None = None,
    failure: RewriteFailure | None = None,
) -> tuple[tuple[str, str, str], Any] | None:
    """Choose the device's backend and preserve that choice for its functions."""
    prefix, _, tail = path.partition("/PCIeDevices")
    canonical = prefix + "/PCIeDevices"
    unchanged = (path, canonical, canonical), None
    system_id = child_id(prefix, "/redfish/v1/Systems")
    if not system_id:
        return unchanged
    system = read_document(client, prefix, failure=failure)
    if not system or system.get("Id") not in (None, system_id):
        return unchanged
    # Descendants such as Assembly share their device's route. Only a
    # query on the collection itself can request a page of devices.
    identifier, _, suffix = tail.removeprefix("/").partition("/")
    device_path = f"{canonical}/{identifier}"
    device_id = child_id(device_path, canonical)
    if not device_id and tail.rstrip("/"):
        return unchanged
    functions = system.get("PCIeFunctions")
    if (
        suffix.partition("/")[0] == "PCIeFunctions"
        and device_id
        and isinstance(functions, list)
        and any(
            isinstance(link, dict)
            and child_id(link.get("@odata.id"), device_path + "/PCIeFunctions")
            for link in functions
        )
    ):
        return unchanged
    native = "PCIeDevices" in system and not promoted_collection(system, canonical)
    if native:
        forget_device_pages(client, canonical)
    if native and (
        not system["PCIeDevices"] or member_ids(system["PCIeDevices"], canonical)
    ):
        return unchanged
    chassis = system_chassis(client, system, failure=failure)
    if not chassis:
        return unchanged
    source = prefix + "/PCIDevices"
    oem_route = (path.replace(canonical, source, 1), source, canonical)
    cards = chassis + "/PCIeDevices"
    chassis_route = (
        _hpe_systems_pcie_backend_path(path, chassis),
        cards,
        canonical,
    )
    if native:
        ids = chassis_link_ids(system, chassis)
        if not ids:
            return unchanged
        if not device_id or device_id in ids:
            return chassis_route, None
        # The system may link only a subset of the chassis devices. Check
        # the complete collection before treating another ID as an OEM row.
        ids = collection_ids(client, cards, failure=failure)
        if not ids:
            return unchanged
    elif page_query == "" and path == canonical:
        # The controller can paginate even an unfiltered GET. Remember only
        # the members of the page we return, never a discovery probe.
        for route in (chassis_route, oem_route):
            root = route[1]
            response = client.get(root)
            try:
                body = response.dict if response.status == 200 else None
                if root == cards and (
                    response.status == 404
                    or (
                        isinstance(body, dict)
                        and collection_ids(client, cards, body=body) == ()
                    )
                ):
                    continue
                if isinstance(body, dict) and (
                    not complete_array(body, "Members") or "@odata.nextLink" in body
                ):
                    note_device_page(client, canonical, cards, root, body)
                result = route, response
                response = None
                return result
            finally:
                release_rest_response(response)
    else:
        body, status = read_with_status(client, cards, failure=failure)
        failed_list = None
        if status == 404:
            ids = ()
            if device_id or page_query:
                oem, oem_status = read_with_status(client, source, failure=failure)
                if oem_status == 404:
                    return _unresolved_get(
                        client, chassis_route, oem_route, device_id, page_query, failure
                    )
                if oem is None or collection_ids(client, source, body=oem) is None:
                    failed_list = source
        else:
            ids = collection_ids(client, cards, body=body) if body is not None else None
            if ids is None:
                failed_list = cards
        if failed_list is None:
            forget_device_pages(client, canonical)
        elif device_id or page_query:
            return _unresolved_get(
                client,
                chassis_route,
                oem_route,
                device_id,
                page_query,
                failure,
                failed_list,
            )
    if ids == ():
        return oem_route, None
    if ids and device_id and device_id not in ids:
        # A mixed-firmware OEM row and its functions share one public parent.
        return (oem_route[0], f"{source}/{device_id}", device_path), None
    return chassis_route, None


def _local_page(query: str) -> slice | None:
    """Only $skip and $top describe a slice. Continuations belong to the BMC."""
    offsets: dict[str, int] = {}
    for key, value in parse_qsl(query, keep_blank_values=True):
        if key not in ("$skip", "$top") or key in offsets:
            return None
        if not re.fullmatch(r"[0-9]{1,20}", value):
            return None
        offsets[key] = int(value)
    skip = offsets.get("$skip", 0)
    return slice(skip, skip + offsets["$top"] if "$top" in offsets else None)


def _continued_page(
    call: RewriteCall, page: slice, members: list[Any], link: Any
) -> slice | None:
    """Accept only numeric continuations immediately following the current rows."""
    if not isinstance(link, str) or not members:
        return None
    path, _, query = link.partition("?")
    if path and member_path(call.client, path) != call.from_prefix:
        return None
    following = _local_page(filter_page_query(query))
    stop = page.start + len(members)
    if following is None or following.start != stop:
        return None
    if page.stop is not None and stop > page.stop:
        return None
    # A controller may cap each response below the requested $top.
    return slice(page.start, stop)


def _oem_device_page(
    call: RewriteCall, page: slice, body: dict[str, Any] | None = None
) -> dict[str, Any] | None:
    """Group a complete OEM collection before applying public device offsets."""
    continuations: dict[str, str] = {}
    if body is not None and call.is_page:
        source = call.from_prefix
        page_id = body.get("@odata.id", source)
        if member_path(call.client, page_id) != source:
            return None
        members = body.get("Members")
        if (
            "error" in body
            or not isinstance(members, list)
            or (
                "@odata.type" in body
                and not is_hpe_pci_type(body["@odata.type"], collection=True)
            )
        ):
            return None
        # A controller can cap or omit $top in its page ID. The offset
        # identifies the page. Verify its width from the continuation and
        # the ordered member IDs below, not the echoed query string.
        returned = filter_page_query(page_id.partition("?")[2])
        if returned:
            reported = _local_page(returned)
            if reported is None or reported.start != page.start:
                return None
        for key in ("Members@odata.nextLink", "@odata.nextLink"):
            if key in body:
                window = _continued_page(call, page, members, body[key])
                if window is None:
                    return None
                page = window
                continuations[key] = body[key]
    if body is None or call.is_page:
        # iLO can count just the returned rows. Even count == len(Members)
        # does not prove this page contains every row of each group.
        full = read_document(
            call.client,
            call.from_prefix,
            failure=call.failure if body is None else None,
        )
        if (
            full is None
            or not complete_array(full, "Members")
            or "@odata.nextLink" in full
        ):
            record_membership(call.client, call.to_prefix, ())
            return None
        if body is not None:
            rows = full.get("Members")
            members = body.get("Members")
            if not isinstance(rows, list) or not isinstance(members, list):
                return None
            count = body.get("Members@odata.count", len(rows))
            # Page links may add annotations or a trailing slash. Compare
            # the same ordered local child IDs used for grouping.
            identities = member_ids(rows, call.from_prefix)
            if (
                type(count) is not int
                or count not in (len(members), len(rows))
                or identities is None
                or member_ids(members, call.from_prefix)
                not in (identities, identities[page])
            ):
                return None
        body = full
    groups = get_hpe_pcidevice_grouping(call.client, call.from_prefix, body=body)
    if groups is None:
        return None
    # Keep the original order and annotations if no rows need collapsing.
    # A missing function number doesn't invalidate the device membership.
    if len(groups) < len(body["Members"]):
        body = {**body, "Members": [{"@odata.id": d.canonical} for d in groups]}
    normalized = _normalize_device_collection(call, body)
    normalized["Members"] = normalized["Members"][page]
    if continuations and page.stop < len(groups):
        normalized.update(continuations)
    return normalized


def _advertised_origin(
    call: RewriteCall, source: str, device_id: str, public: str
) -> FetchOriginal | None:
    """A native link is sufficient even when the OEM list cannot be grouped."""
    row_path = f"{source}/{device_id}"
    row, _ = read_with_status(
        call.client, row_path, member=public, failure=call.failure
    )
    if (
        row
        and _valid_oem_card(row, device_id)
        and _native_function_parent(row, public, row_path) == public
    ):
        return FETCH_ORIGINAL
    return None


def _hpe_on_backend_error(
    call: RewriteCall, status: int
) -> tuple[Dict[str, Any], int] | FetchOriginal | None:
    """Only a verified OEM collection can supply missing synthetic resources."""
    if status != 404:
        return None
    page = _local_page(call.page_query)
    path = call.path.rstrip("/")
    if (
        call.is_page
        and path == call.to_prefix
        and call.from_prefix.endswith("/PCIDevices")
    ):
        if page is None:
            return None
        devices = _oem_device_page(call, page)
        return (devices, 200) if devices is not None else None
    device_path, separator, suffix = path.partition("/PCIeFunctions")
    single_row = device_path == call.to_prefix
    source = call.from_prefix.rsplit("/", 1)[0] if single_row else call.from_prefix
    target = call.to_prefix.rsplit("/", 1)[0] if single_row else call.to_prefix
    device_id = child_id(device_path, target)
    if (
        not source.endswith("/PCIDevices")
        or not separator
        or not device_id
        or (suffix and not child_id(path, device_path + "/PCIeFunctions"))
    ):
        return None
    if page is None or (suffix and call.is_page):
        # Only the controller can interpret its cursor.
        return _advertised_origin(call, source, device_id, device_path)
    if call.is_page:
        # A missing query URL alone doesn't establish a missing collection.
        missing: dict[str, Any] = {}
        unpaged = read_document(
            call.client, call.backend_path, missing=missing, failure=call.failure
        )
        if unpaged is not missing:
            return None
    membership, list_status = read_with_status(
        call.client, source, failure=call.failure
    )
    if membership is None and list_status != 404:
        return None
    # A controller can serve only paged lists. The row may still identify
    # its native functions, but there is no basis for synthetic ordinals.
    if (
        membership is None
        or not complete_array(membership, "Members")
        or "@odata.nextLink" in membership
    ):
        if not single_row:
            record_membership(call.client, target, ())
        return _advertised_origin(call, source, device_id, device_path)
    grouping = get_hpe_pcidevice_grouping(
        call.client,
        source,
        body=membership,
        single_row=device_id if single_row else None,
        required_row=device_id,
        failure=call.failure,
    )
    if any(d.source == device_path for d in grouping or ()):
        return FETCH_ORIGINAL
    if suffix and not re.fullmatch(r"/[1-9][0-9]*", suffix):
        return None
    # A legacy secondary record still navigates to its canonical group.
    device = next(
        (d for d in grouping or () if d.records and device_id in d.records), None
    )
    if device is None:
        return None
    members = device.synthetic_members()
    collection = device.canonical + "/PCIeFunctions"
    if not suffix:
        result = build_synthetic_pcie_function_collection(collection, list(members))
        result["Members"] = result["Members"][page]
        return result, 200
    path = collection + suffix
    dev = members.get(path)
    if dev is None:
        return None
    return build_synthetic_pcie_function_from_pcidevice(
        dev, path, device.canonical, function_index=int(suffix[1:])
    ), 200


def _evaluate_hpe_systems_pcie_device(
    body: Dict[str, Any], client: Any, *, single_row: bool = False
) -> Dict[str, Any]:
    """Apply the HPE Systems PCIeDevice field map.

    Chassis and OEM devices can share a public Systems path that iLO does
    not serve. Normalize the resolved response without probing that path.
    """
    ctx = NormalizationContext(
        data=body,
        client=client,
        prefetched={"single_row": single_row},
        logger=logging.getLogger(__name__),
        vendor="HPE",
    )
    return normalize_resource(HpeSystemsPCIeDeviceNormalizer(), ctx)


def _normalize_device_collection(
    call: RewriteCall, body: dict[str, Any]
) -> dict[str, Any]:
    ctx = NormalizationContext(
        data=body,
        client=call.client,
        logger=_log,
        vendor="HPE",
        resource_path=call.path,
    )
    return evaluate(COLLECTION_MAPPING, ctx)


def _hpe_after_200_merge(call: RewriteCall, body: Dict[str, Any]) -> Dict[str, Any]:
    """Check a member's identity before merging or rewriting any device links."""
    client, path, backend_path = call.client, call.path, call.backend_path
    to_prefix = call.to_prefix
    path_parts = [part for part in path.split("/") if part]
    if len(path_parts) >= 2 and path_parts[-2] in ("PCIeDevices", "PCIeFunctions"):
        # A controller returning a sibling at this URL must not let the
        # proxy publish that device or function under the requested ID.
        uri = member_path(client, body.get("@odata.id", backend_path))
        if uri not in (backend_path.rstrip("/"), path.rstrip("/")) or (
            body.get("Id") is not None and str(body["Id"]) != path_parts[-1]
        ):
            raise InvalidRewriteResponse("HPE returned a different PCIe member")
        body = {**body, "@odata.id": path.rstrip("/")}
    if path_parts and path_parts[-1] in ("PCIeDevices", "PCIDevices"):
        if (
            not call.is_page
            and collection_ids(client, call.from_prefix, body=body) is not None
        ):
            forget_device_pages(client, to_prefix)
        complete = complete_array(body, "Members") and "@odata.nextLink" not in body
        if call.from_prefix.endswith("/PCIDevices"):
            page = _local_page(call.page_query)
            if page is not None:
                devices = _oem_device_page(call, page, body)
                if devices is not None:
                    return devices
                if not call.is_page:
                    complete = False
        normalized = _normalize_device_collection(call, body)
        if not complete or (call.is_page and "Members@odata.count" not in body):
            # The base mapping counts only this page. Preserve upstream
            # pagination rather than manufacturing a complete grouped total.
            count = body.get("Members@odata.count")
            members = body.get("Members")
            if (
                type(count) is int
                and isinstance(members, list)
                and count > len(members)
            ):
                normalized["Members@odata.count"] = count
            else:
                normalized.pop("Members@odata.count", None)
            for key in ("Members@odata.nextLink", "@odata.nextLink"):
                if key in body:
                    normalized[key] = body[key]
        return normalized
    parts = backend_path.rstrip("/").split("/")
    if len(parts) != 7:
        return body
    if parts[5] == "PCIDevices":
        return _evaluate_hpe_systems_pcie_device(
            body, client, single_row=path.rstrip("/") == call.to_prefix
        )
    if parts[5] != "PCIeDevices" or not _CHASSIS_PCIE_RE.search(backend_path):
        return body
    system_base = to_prefix[: -len("/PCIeDevices")]
    merged = merge_chassis_pcie_device_with_systems(
        client,
        backend_path,
        body,
        system_base,
    )
    return _evaluate_hpe_systems_pcie_device(merged, client)


def _hpe_should_normalize_single(path: str, backend_path: str) -> bool:
    """Only a native Systems device still needs the proxy's registered normalizer."""
    parts = backend_path.rstrip("/").split("/")
    return (
        len(parts) == 7
        and parts[3] == "Systems"
        and parts[5] == "PCIeDevices"
        and path == backend_path
    )


register_request_rewrite(
    RequestRewriteRule(
        vendor="HPE",
        matches=_hpe_systems_pcie_matches,
        get_backend_path=_hpe_systems_pcie_backend_path,
        get_response_rewrite=_hpe_systems_pcie_response_rewrite,
        resolve_backend=_hpe_resolve_backend,
        prepare_get=_hpe_prepare_get,
        on_backend_error=_hpe_on_backend_error,
        after_200_merge=_hpe_after_200_merge,
        should_normalize_single=_hpe_should_normalize_single,
        allow_fallback=False,
        forward_page_query=True,
    )
)
