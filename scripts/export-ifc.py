#!/usr/bin/env python3
"""
IFC Export Service using IfcOpenShell
Receives chamber data via JSON and exports to IFC file
"""

import os
import sys
import json
import math
import re

import numpy as np
import ifcopenshell
from ifcopenshell.api import run as ifc_run

DEFAULT_PROJECT_NAME = "InfraGrid3D Project"
DEFAULT_IFC_SCHEMA = "IFC4"
SUPPORTED_IFC_SCHEMAS = ("IFC4", "IFC4X3_ADD2")


def normalize_ifc_schema(schema):
    """Normalize requested IFC schema string. Defaults to IFC4 for full backwards compatibility."""
    if not schema:
        return DEFAULT_IFC_SCHEMA
    raw = str(schema).strip().upper().replace("-", "_").replace(" ", "_")
    if raw in ("IFC4X3", "IFC4X3_ADD2", "IFC4_3", "IFC4.3"):
        return "IFC4X3_ADD2"
    if raw == "IFC4":
        return "IFC4"
    log(f"[EXPORT] ⚠️ Unknown ifcSchema '{schema}', defaulting to '{DEFAULT_IFC_SCHEMA}'")
    return DEFAULT_IFC_SCHEMA


def _is_ifc4x3(ifc_file):
    """Return True when the active IFC file targets an IFC4X3 schema."""
    schema = getattr(ifc_file, "schema", "") or ""
    return str(schema).upper().startswith("IFC4X3")


class _SpatialContainers:
    """Resolve discipline-appropriate spatial containers for IFC4 and IFC4X3_ADD2.

    Under IFC4 every discipline routes to the single IfcBuildingStorey ("Ground")
    for 100% backwards compatibility. Under IFC4X3_ADD2 civil infrastructure
    containers (IfcRoad, IfcBridge, IfcFacility) are created on demand under
    IfcSite only when elements of that discipline are exported, while terrain and
    ground-model items attach directly to IfcSite.
    """

    def __init__(self, ifc_file, site, building_storey):
        self.ifc_file = ifc_file
        self.site = site
        self.building_storey = building_storey
        self.is_4x3 = _is_ifc4x3(ifc_file)
        self._road = None
        self._bridge = None
        self._facility = None

    def _attach_under_site(self, container):
        ifc_run(
            "aggregate.assign_object",
            file=self.ifc_file,
            products=[container],
            relating_object=self.site,
        )
        ifc_run(
            "geometry.edit_object_placement",
            file=self.ifc_file,
            product=container,
            matrix=np.eye(4),
            is_si=True,
        )
        return container

    def road(self):
        if not self.is_4x3:
            return self.building_storey
        if self._road is None:
            ent = ifc_run(
                "root.create_entity",
                file=self.ifc_file,
                ifc_class="IfcRoad",
                name="Road",
                predefined_type="USERDEFINED",
            )
            ent.ObjectType = "Road"
            self._road = self._attach_under_site(ent)
        return self._road

    def bridge(self):
        if not self.is_4x3:
            return self.building_storey
        if self._bridge is None:
            ent = ifc_run(
                "root.create_entity",
                file=self.ifc_file,
                ifc_class="IfcBridge",
                name="Bridge",
                predefined_type="USERDEFINED",
            )
            ent.ObjectType = "Bridge"
            self._bridge = self._attach_under_site(ent)
        return self._bridge

    def facility(self):
        if not self.is_4x3:
            return self.building_storey
        if self._facility is None:
            ent = ifc_run(
                "root.create_entity",
                file=self.ifc_file,
                ifc_class="IfcFacility",
                name="DrainageAndUtilities",
            )
            ent.ObjectType = "DrainageAndUtilities"
            self._facility = self._attach_under_site(ent)
        return self._facility

    def building(self):
        return self.building_storey

    def site_container(self):
        if not self.is_4x3:
            return self.building_storey
        return self.site

    def for_site_mesh_element(self, element_type, components=None):
        if not self.is_4x3:
            return self.building_storey
        et = str(element_type or "").lower()
        comp_types = {str(c.get("type") or "").lower() for c in (components or []) if isinstance(c, dict)}
        if (
            et in ("terrain", "final-surface", "ground-model", "ground-model-stratum", "ground-model-borehole")
            or comp_types.intersection({"terrain", "final-surface", "ground-model-stratum", "ground-model-borehole"})
        ):
            return self.site_container()
        if et in (
            "headwall",
            "culvert",
            "attenuation-tank",
            "gulley-pot",
            "drainage-unit",
            "wavin-uic-chamber",
            "electrical-utility",
            "duct",
            "cable-tray",
            "traffic-signal",
            "pipe-flow-arrow",
            "pipe-gradient-stamp",
            "pipe-flow-sticker",
            "chamber-level-sticker",
        ):
            return self.facility()
        return self.building()

# Per-element tracing is ~12 lines per component. A large site is tens of
# thousands of components, and every line goes through the host's log pipe,
# so tracing is opt-in. Warnings, errors and [EXPORT] summaries always print.
IFC_EXPORT_VERBOSE = os.environ.get("IFC_EXPORT_VERBOSE", "").strip().lower() not in ("", "0", "false", "no")
_ALWAYS_LOG_MARKERS = ("⚠️", "❌", "Error", "ERROR", "error", "Warning", "WARN", "Traceback", "[EXPORT]", "[API]")


def log(*args, **kwargs):
    """print() that drops per-element tracing unless IFC_EXPORT_VERBOSE is set."""
    if IFC_EXPORT_VERBOSE:
        print(*args, **kwargs)
        return
    if args:
        first = str(args[0])
        if any(marker in first for marker in _ALWAYS_LOG_MARKERS):
            print(*args, **kwargs)


# Deferred spatial containment.
#
# ifcopenshell.api.spatial.assign_container rebuilds the container's single
# IfcRelContainedInSpatialStructure.RelatedElements set on every call, so
# calling it once per element is O(n^2): 5,000 road components spent 93% of the
# export inside it. Elements are queued here and assigned in one call per
# container by flush_container_assignments() right before the file is written.
# Output is identical (same relationship, same relative placements).
_pending_containment = {}
# (id(ifc_file), "#rrggbb") -> IfcPresentationStyleAssignment, see apply_color_to_element.
_style_cache = {}


def _drop_style_cache(ifc_file):
    file_key = id(ifc_file)
    for key in [k for k in _style_cache if k[0] == file_key]:
        del _style_cache[key]
    _origin_placements.pop(file_key, None)


# id(ifc_file) -> shared identity IfcLocalPlacement for mesh elements authored in
# absolute coordinates. IFC4 lets one placement place many products
# (IfcObjectPlacement.PlacesObject is a SET), and this saves five entities per
# element on large sites. Dropped with the style cache.
_origin_placements = {}


def _origin_placement(ifc_file):
    placement = _origin_placements.get(id(ifc_file))
    if placement is None:
        placement_point = ifc_file.createIfcCartesianPoint((0.0, 0.0, 0.0))
        z_dir = ifc_file.createIfcDirection((0.0, 0.0, 1.0))
        x_dir = ifc_file.createIfcDirection((1.0, 0.0, 0.0))
        placement = ifc_file.createIfcLocalPlacement(
            None,
            ifc_file.createIfcAxis2Placement3D(placement_point, z_dir, x_dir),
        )
        _origin_placements[id(ifc_file)] = placement
    return placement


def _unshare_placement(ifc_file, product):
    """Give a product its own copy of a shared placement before an API call that may rewrite it."""
    placement = getattr(product, "ObjectPlacement", None)
    if placement is None or len(placement.PlacesObject) <= 1:
        return
    axis = placement.RelativePlacement
    product.ObjectPlacement = ifc_file.createIfcLocalPlacement(
        placement.PlacementRelTo,
        ifc_file.createIfcAxis2Placement3D(
            ifc_file.createIfcCartesianPoint(tuple(axis.Location.Coordinates)),
            ifc_file.createIfcDirection(tuple(axis.Axis.DirectionRatios)) if axis.Axis else None,
            ifc_file.createIfcDirection(tuple(axis.RefDirection.DirectionRatios)) if axis.RefDirection else None,
        ),
    )


def assign_to_container(ifc_file, products, relating_structure):
    """Queue products for containment in relating_structure (flushed before write)."""
    if not products:
        return
    per_file = _pending_containment.setdefault(id(ifc_file), {})
    entry = per_file.get(relating_structure.id())
    if entry is None:
        entry = (relating_structure, [])
        per_file[relating_structure.id()] = entry
    entry[1].extend(products)


def discard_container_assignments(ifc_file):
    """Drop queued containment after a failed export so nothing leaks in a long-lived process."""
    if ifc_file is not None:
        _pending_containment.pop(id(ifc_file), None)
        _drop_style_cache(ifc_file)


def _placement_is_identity(structure):
    """True when the container's absolute placement is the identity (or it has none)."""
    placement = getattr(structure, "ObjectPlacement", None)
    if placement is None:
        return True
    try:
        import ifcopenshell.util.placement as ifc_placement

        matrix = ifc_placement.get_local_placement(placement)
        return bool(np.allclose(matrix, np.eye(4), atol=1e-9))
    except Exception:
        return False


def _contain_directly(ifc_file, structure, products):
    """Containment without the API's per-product placement rewrite.

    spatial.assign_container re-bases every product placement onto the
    container by removing and recreating ~5 entities per product; file.remove
    is O(file size), so that is quadratic too (37 s of a 48 s export at 10k
    elements). When the container placement is the identity the re-base is a
    no-op, so write the relationship and point existing absolute placements at
    the container placement — the same result the API produces.
    """
    products_set = set(products)
    rel = next(iter(structure.ContainsElements), None)
    if rel is not None:
        existing = list(rel.RelatedElements)
        seen = set(existing)
        rel.RelatedElements = existing + [p for p in products if p not in seen]
        ifc_run("owner.update_owner_history", file=ifc_file, element=rel)
    else:
        ordered = []
        seen = set()
        for p in products:
            if p not in seen:
                seen.add(p)
                ordered.append(p)
        ifc_file.create_entity(
            "IfcRelContainedInSpatialStructure",
            GlobalId=ifcopenshell.guid.new(),
            OwnerHistory=ifc_run("owner.create_owner_history", file=ifc_file),
            RelatedElements=ordered,
            RelatingStructure=structure,
        )
    container_placement = getattr(structure, "ObjectPlacement", None)
    if container_placement is not None:
        for product in products_set:
            placement = getattr(product, "ObjectPlacement", None)
            if (
                placement is not None
                and placement.is_a("IfcLocalPlacement")
                and placement.PlacementRelTo is None
                and placement != container_placement
            ):
                placement.PlacementRelTo = container_placement


def flush_container_assignments(ifc_file):
    """Write one IfcRelContainedInSpatialStructure per container for queued products."""
    _drop_style_cache(ifc_file)
    per_file = _pending_containment.pop(id(ifc_file), None)
    if not per_file:
        return 0
    assigned = 0
    for structure, products in per_file.values():
        # IFC4 CorrectPredefinedType: a USERDEFINED PredefinedType needs an ObjectType.
        for product in products:
            if getattr(product, "PredefinedType", None) == "USERDEFINED" and not getattr(product, "ObjectType", None):
                product.ObjectType = product.Name or product.is_a()[3:]
        # Anything already contained elsewhere needs the API's un-assign logic.
        fresh = [p for p in products if not p.ContainedInStructure]
        moved = [p for p in products if p.ContainedInStructure]
        if fresh and _placement_is_identity(structure):
            _contain_directly(ifc_file, structure, fresh)
        elif fresh:
            moved = fresh + moved
        if moved:
            # The API rewrites each product's placement in place; never let it touch a shared one.
            for product in moved:
                _unshare_placement(ifc_file, product)
            ifc_run(
                "spatial.assign_container",
                file=ifc_file,
                products=moved,
                relating_structure=structure,
            )
        assigned += len(products)
    return assigned

# Bridge catalogue mesh types. Mirrors BRIDGE_MESH_TYPES in
# src/app/tools/bridgeSpanGeometry.ts — every entry is exported as a
# triangulated solid, so adding one there means adding it here too.
BRIDGE_COMP_TYPES = (
    "bridge-deck",
    "bridge-abutment",
    "bridge-backwall",
    "bridge-pier",
    "bridge-upstand",
    "bridge-railing",
    "bridge-girder",
    "bridge-girder-haunch",
    "bridge-shear-key",
    "bridge-cap",
    "bridge-column",
    "bridge-bearing",
    "bridge-wingwall",
    "bridge-foundation",
    "bridge-blinding",
    "bridge-pile",
    "bridge-rebar",
    # Non-girder structural systems.
    "bridge-arch-rib",
    "bridge-arch-tie",
    "bridge-arch-fill",
    "bridge-spandrel-column",
    "bridge-spandrel-wall",
    "bridge-springing",
    "bridge-hanger",
    "bridge-bracing",
    "bridge-truss-chord",
    "bridge-truss-web",
    "bridge-portal-brace",
    "bridge-cross-girder",
    "bridge-pylon",
    "bridge-tower",
    "bridge-stay",
    "bridge-main-cable",
    "bridge-anchorage",
    "bridge-box-girder",
    "bridge-box-segment-joint",
    "bridge-diaphragm",
    "bridge-tendon",
    "bridge-culvert",
    "bridge-headwall",
    # Furniture.
    "bridge-parapet",
    "bridge-parapet-plinth",
    "bridge-parapet-post",
    "bridge-parapet-rail",
    "bridge-parapet-handrail",
    "bridge-parapet-infill",
    "bridge-parapet-barrier",
    "bridge-expansion-joint",
    "bridge-waterproofing",
    "bridge-surfacing",
    "bridge-gully",
    "bridge-downpipe",
    "bridge-carrier-drain",
    "bridge-service-duct",
    "bridge-cable-trough",
    "bridge-stiffener",
    "bridge-approach-slab",
)


UNIT_MAPPING = {
    "meters": {"is_metric": True, "raw": "METERS"},
    "meter": {"is_metric": True, "raw": "METERS"},
    "m": {"is_metric": True, "raw": "METERS"},
    "millimeters": {"is_metric": True, "raw": "MILLIMETERS"},
    "millimetres": {"is_metric": True, "raw": "MILLIMETERS"},
    "mm": {"is_metric": True, "raw": "MILLIMETERS"},
    "feet": {"is_metric": False, "raw": "FEET"},
    "foot": {"is_metric": False, "raw": "FEET"},
    "ft": {"is_metric": False, "raw": "FEET"},
    "inches": {"is_metric": False, "raw": "INCHES"},
    "inch": {"is_metric": False, "raw": "INCHES"},
    "in": {"is_metric": False, "raw": "INCHES"},
}


def hex_to_rgb(hex_color):
    """
    Convert hex color to RGB values (0-1 range for IFC).
    Input: "#FF0000" or "FF0000"
    Output: (1.0, 0.0, 0.0)
    """
    if not hex_color:
        return None
    
    # Remove '#' if present
    hex_color = hex_color.lstrip('#')
    
    # Parse hex values
    try:
        r = int(hex_color[0:2], 16) / 255.0
        g = int(hex_color[2:4], 16) / 255.0
        b = int(hex_color[4:6], 16) / 255.0
        return (r, g, b)
    except (ValueError, IndexError):
        log(f"[COLOR] Warning: Invalid hex color '{hex_color}', using default")
        return None


def _rgb_to_hex(rgb):
    return "#" + "".join(f"{max(0, min(255, round(c * 255))):02x}" for c in rgb)


def apply_color_to_element(ifc_file, element, color_hex):
    """
    Apply a color to an IFC element using surface style.
    """
    if not color_hex:
        return
    
    rgb = hex_to_rgb(color_hex)
    if not rgb:
        return
    
    log(f"[COLOR] Applying color {color_hex} (RGB: {rgb}) to {element.Name}")

    style_assignment = _style_assignment_for(ifc_file, color_hex, rgb)

    # Create styled item for the element's representation
    if hasattr(element, 'Representation') and element.Representation:
        for representation in element.Representation.Representations:
            for item in representation.Items:
                ifc_file.createIfcStyledItem(
                    item,  # Item
                    [style_assignment],  # Styles
                    None  # Name
                )


def _style_assignment_for(ifc_file, color_hex, rgb=None):
    """Shared IfcPresentationStyleAssignment for a colour (cached per file)."""
    rgb = rgb or hex_to_rgb(color_hex)
    if not rgb:
        return None

    # One IfcSurfaceStyle (+ colour, rendering, assignment) per distinct colour
    # per file. Large sites reuse a handful of colours across tens of thousands
    # of elements; recreating the four style entities per element was ~20% of
    # the model's entity count. Cache is dropped in flush/discard.
    cache_key = (id(ifc_file), color_hex.strip().lower())
    style_assignment = _style_cache.get(cache_key)
    if style_assignment is None:
        surface_color = ifc_file.createIfcColourRgb(None, rgb[0], rgb[1], rgb[2])
        rendering_style = ifc_file.createIfcSurfaceStyleRendering(
            surface_color,  # SurfaceColour
            None,  # Transparency
            None,  # DiffuseColour
            None,  # TransmissionColour
            None,  # DiffuseTransmissionColour
            None,  # ReflectionColour
            None,  # SpecularColour
            None,  # SpecularHighlight
            "FLAT"  # ReflectanceMethod
        )
        surface_style = ifc_file.createIfcSurfaceStyle(
            None,  # Name
            "BOTH",  # Side (POSITIVE, NEGATIVE, BOTH)
            [rendering_style]  # Styles
        )
        # IFC4X3 removed IfcPresentationStyleAssignment; IfcStyledItem.Styles takes IfcSurfaceStyle directly.
        if _is_ifc4x3(ifc_file):
            style_assignment = surface_style
        else:
            style_assignment = ifc_file.createIfcPresentationStyleAssignment([surface_style])
        _style_cache[cache_key] = style_assignment
    return style_assignment


def create_ifc_simple_value(ifc_file, value):
    """Create a simple IFC value wrapper for custom property sets."""
    if value is None:
        return None
    if isinstance(value, bool):
        return ifc_file.createIfcBoolean(value)
    if isinstance(value, int) and not isinstance(value, bool):
        return ifc_file.createIfcInteger(value)
    if isinstance(value, float):
        return ifc_file.createIfcReal(value)
    if isinstance(value, (list, tuple)):
        return ifc_file.createIfcLabel(", ".join(str(v) for v in value))
    return ifc_file.createIfcLabel(str(value))


def add_custom_property_set(ifc_file, element, pset_name, properties):
    """Attach a compact custom property set to an IFC element."""
    pset_properties = []
    for name, value in (properties or {}).items():
        if value is None:
            continue
        if isinstance(value, (list, tuple)) and len(value) == 0:
            continue
        wrapped = create_ifc_simple_value(ifc_file, value)
        if wrapped is None:
            continue
        pset_properties.append(
            ifc_file.createIfcPropertySingleValue(str(name), None, wrapped, None)
        )

    if not pset_properties:
        return None

    pset = ifc_file.createIfcPropertySet(
        ifcopenshell.guid.new(),
        None,
        pset_name,
        None,
        pset_properties,
    )
    ifc_file.createIfcRelDefinesByProperties(
        ifcopenshell.guid.new(),
        None,
        None,
        None,
        [element],
        pset,
    )
    return pset


def ifc_design_status(item):
    """IFC Status enum value for a payload item. Missing or unknown means proposed (NEW)."""
    if isinstance(item, dict) and str(item.get("designStatus") or "").lower() == "existing":
        return "EXISTING"
    return "NEW"


def max_entity_id(ifc_file):
    try:
        return int(ifc_file.wrapped_data.getMaxId())
    except Exception:
        return max((entity.id() for entity in ifc_file), default=0)


def _common_pset_of(element):
    for rel in getattr(element, "IsDefinedBy", None) or []:
        if not rel.is_a("IfcRelDefinesByProperties"):
            continue
        definition = rel.RelatingPropertyDefinition
        if definition and definition.is_a("IfcPropertySet"):
            name = definition.Name or ""
            if name.startswith("Pset_") and name.endswith("Common"):
                return definition
    return None


def apply_design_status(ifc_file, since_id, status):
    """
    Write Status (NEW / EXISTING) on every element created after since_id.
    Status goes on the element's standard Pset_*Common when it has one,
    otherwise on a new Pset_<Class>Common, as IFC checkers expect.
    """
    tagged = 0
    created = []
    # Walk only the new ids so a large export stays linear.
    for entity_id in range(since_id + 1, max_entity_id(ifc_file) + 1):
        try:
            entity = ifc_file.by_id(entity_id)
        except Exception:
            continue
        if entity is not None and entity.is_a("IfcElement"):
            created.append(entity)
    for element in created:
        pset = _common_pset_of(element)
        value = ifc_file.createIfcLabel(status)
        if pset is not None:
            existing = [p for p in (pset.HasProperties or []) if getattr(p, "Name", None) != "Status"]
            pset.HasProperties = existing + [ifc_file.createIfcPropertySingleValue("Status", None, value, None)]
        else:
            add_custom_property_set(ifc_file, element, f"Pset_{element.is_a()[3:]}Common", {"Status": status})
        tagged += 1
    return tagged


def determine_length_unit_settings(project_coords):
    unit_label = (project_coords or {}).get("unit", "meters")
    return UNIT_MAPPING.get(str(unit_label).lower(), UNIT_MAPPING["meters"])


def assign_project_units(ifc_file, project_coords):
    length_settings = determine_length_unit_settings(project_coords)
    ifc_run(
        "unit.assign_unit",
        file=ifc_file,
        length=length_settings,
        area={"is_metric": True, "raw": "METERS"},
        volume={"is_metric": True, "raw": "METERS"},
    )


def apply_georeferencing(ifc_file, project_coords):
    """Apply georeferencing to IFC file using standard IfcMapConversion.
    
    IFC Standard (ISO 16739):
    - Eastings: X coordinate (horizontal east)
    - Northings: Y coordinate (horizontal north)
    - OrthogonalHeight: Z coordinate (vertical elevation)
    
    This is the standard civil engineering / surveying convention.
    """
    if not project_coords:
        log("[GEOREFERENCE] No project coordinates provided, skipping georeferencing")
        return

    origin = project_coords.get("origin") or {}
    if not origin:
        log("[GEOREFERENCE] No origin in project coordinates, skipping georeferencing")
        return

    log(f"[GEOREFERENCE] Applying IfcMapConversion:")
    log(f"[GEOREFERENCE]   Input from app: x={origin.get('x', 0.0)}, y={origin.get('y', 0.0)}, z={origin.get('z', 0.0)}")
    
    ifc_run("georeference.add_georeferencing", file=ifc_file)

    # Convert Y-up (Three.js) to Z-up (IFC/Revit)
    # App: {x: easting, y: elevation, z: northing}
    # IFC: {Eastings, Northings, OrthogonalHeight}
    coordinate_operation = {
        "Eastings": origin.get("x", 0.0),
        "Northings": origin.get("z", 0.0),  # z → northing
        "OrthogonalHeight": origin.get("y", 0.0),  # y → height
    }
    
    log(f"[GEOREFERENCE]   Converting Y-up to Z-up:")
    log(f"[GEOREFERENCE]     Eastings = {coordinate_operation['Eastings']} (from x)")
    log(f"[GEOREFERENCE]     Northings = {coordinate_operation['Northings']} (from z)")
    log(f"[GEOREFERENCE]     OrthogonalHeight = {coordinate_operation['OrthogonalHeight']} (from y)")

    north_angle = project_coords.get("northAngle")
    if north_angle is not None:
        angle_rad = math.radians(north_angle)
        coordinate_operation["XAxisAbscissa"] = math.cos(angle_rad)
        coordinate_operation["XAxisOrdinate"] = math.sin(angle_rad)
        log(f"[GEOREFERENCE]     Rotation: {north_angle}° (XAxisAbscissa={coordinate_operation['XAxisAbscissa']:.6f}, XAxisOrdinate={coordinate_operation['XAxisOrdinate']:.6f})")

    projected_crs = {}
    epsg_code = project_coords.get("epsgCode")
    if epsg_code:
        projected_crs["Name"] = epsg_code
        log(f"[GEOREFERENCE]     EPSG: {epsg_code}")
    elif project_coords.get("name"):
        projected_crs["Name"] = project_coords["name"]
        log(f"[GEOREFERENCE]     CRS Name: {project_coords['name']}")

    ifc_run(
        "georeference.edit_georeferencing",
        file=ifc_file,
        coordinate_operation=coordinate_operation,
        projected_crs=projected_crs if projected_crs else None,
    )
    
    log("[GEOREFERENCE] ✅ Georeferencing applied successfully")


def get_project_origin_tuple(project_coords):
    origin = (project_coords or {}).get("origin") or {}
    return (
        float(origin.get("x", 0.0)),
        float(origin.get("y", 0.0)),
        float(origin.get("z", 0.0)),
    )


def convert_world_to_mode(x, y, z, origin_tuple, coordinate_mode):
    if coordinate_mode == "project":
        return (
            x - origin_tuple[0],
            y - origin_tuple[1],
            z - origin_tuple[2],
        )
    return (x, y, z)


def convert_point_yup_to_ifc(point, origin_tuple, coordinate_mode):
    world_x = float(point[0]) if len(point) > 0 else 0.0
    world_y = float(point[1]) if len(point) > 1 else 0.0
    world_z = float(point[2]) if len(point) > 2 else 0.0

    local_x, local_y, local_z = convert_world_to_mode(
        world_x,
        world_y,
        world_z,
        origin_tuple,
        coordinate_mode,
    )

    # Return IFC Z-up ordering [X (easting), Y (northing), Z (elevation)]
    return [local_x, local_z, local_y]


def convert_points_yup_to_ifc(points, origin_tuple, coordinate_mode):
    return [convert_point_yup_to_ifc(pt, origin_tuple, coordinate_mode) for pt in points]


def convert_direction_yup_to_ifc(direction):
    dx = float(direction[0]) if len(direction) > 0 else 0.0
    dy = float(direction[1]) if len(direction) > 1 else 0.0
    dz = float(direction[2]) if len(direction) > 2 else 0.0
    return [dx, dz, dy]


def create_ifc_file(
    project_name=DEFAULT_PROJECT_NAME,
    project_coords=None,
    coordinate_mode="absolute",
    ifc_schema=DEFAULT_IFC_SCHEMA,
):
    """Create a new IFC4 or IFC4X3_ADD2 file with proper project hierarchy, units, and contexts."""

    normalized_schema = normalize_ifc_schema(ifc_schema)
    ifc_file = ifc_run("project.create_file", version=normalized_schema)

    project = ifc_run(
        "root.create_entity",
        file=ifc_file,
        ifc_class="IfcProject",
        name=project_name or DEFAULT_PROJECT_NAME,
    )

    assign_project_units(ifc_file, project_coords)

    model_context = ifc_run("context.add_context", file=ifc_file, context_type="Model")
    body_context = ifc_run(
        "context.add_context",
        file=ifc_file,
        context_type="Model",
        context_identifier="Body",
        target_view="MODEL_VIEW",
        parent=model_context,
    )

    site = ifc_run("root.create_entity", file=ifc_file, ifc_class="IfcSite", name="Site")
    building = ifc_run("root.create_entity", file=ifc_file, ifc_class="IfcBuilding", name="Building")
    storey = ifc_run("root.create_entity", file=ifc_file, ifc_class="IfcBuildingStorey", name="Ground")

    storey_elevation = (project_coords or {}).get("elevation")
    if storey_elevation is not None:
        storey.Elevation = storey_elevation

    ifc_run("aggregate.assign_object", file=ifc_file, products=[site], relating_object=project)
    ifc_run("aggregate.assign_object", file=ifc_file, products=[building], relating_object=site)
    ifc_run("aggregate.assign_object", file=ifc_file, products=[storey], relating_object=building)

    # Site and storey placements at world origin for both coordinate modes
    # Elements will be placed with coordinates derived per mode
    storey_matrix = np.eye(4)  # Identity matrix = world origin
    if _is_ifc4x3(ifc_file):
        ifc_run(
            "geometry.edit_object_placement",
            file=ifc_file,
            product=site,
            matrix=storey_matrix,
            is_si=True,
        )
    storey_placement = ifc_run(
        "geometry.edit_object_placement",
        file=ifc_file,
        product=storey,
        matrix=storey_matrix,
        is_si=True,
    )
    log(f"[STOREY] Created storey placement at world origin (schema={normalized_schema})")
    log(f"[STOREY] storey.ObjectPlacement = {storey.ObjectPlacement}")

    if coordinate_mode == "project":
        apply_georeferencing(ifc_file, project_coords)
    else:
        log("[GEOREFERENCE] ⚠️  IfcMapConversion skipped (absolute coordinate mode)")
        log("[GEOREFERENCE]    Geometry already uses real-world coordinates")

    return ifc_file, storey, body_context


def create_chamber_geometry_solids(
    ifc_file,
    width,
    length,
    height,
    base_thickness=0.0,
    top_thickness=0.0,
    shape="rectangle",
    diameter=None,
    wall_thickness=0.0,
    lid_config=None,
):
    """Create chamber geometry as separate solids: walls, base slab, and top slab.
    
    Returns a list of IFC solid geometry items.
    Uses 48-segment polygon profiles for circular chambers.
    
    Structure:
    - Base slab: solid at bottom (Z=0 to Z=base_thickness)
    - Walls: hollow extrusion (Z=base_thickness to Z=base_thickness+height-top_thickness)
    - Top slab: solid at top with opening for access (Z=base_thickness+height-top_thickness to Z=base_thickness+height)
    """
    NUM_SEGMENTS = 48
    solids = []
    
    axis_placement = ifc_file.createIfcAxis2Placement2D(
        ifc_file.createIfcCartesianPoint((0.0, 0.0)),
        ifc_file.createIfcDirection((1.0, 0.0)),
    )
    
    wall_thickness = max(float(wall_thickness or 0.0), 0.0)
    base_thickness = max(float(base_thickness or 0.0), 0.0)
    top_thickness = max(float(top_thickness or 0.0), 0.0)
    
    # Calculate dimensions
    if shape == "circle" and diameter and diameter > 0:
        radius = max(diameter / 2.0, 0.01)
        inner_radius = radius - wall_thickness if wall_thickness > 0 else 0
    else:
        radius = None
        inner_radius = None
    
    # Wall height (between slabs)
    wall_height = max(height - top_thickness, 0.1)
    
    log(f"[CHAMBER]   Creating geometry with base={base_thickness}m, walls={wall_height}m, top={top_thickness}m")
    
    # ===== 1. BASE SLAB (solid) =====
    if base_thickness > 0:
        if shape == "circle" and radius:
            # Circular base slab (high detail)
            base_points = []
            for i in range(NUM_SEGMENTS):
                angle = 2 * math.pi * i / NUM_SEGMENTS
                x = radius * math.cos(angle)
                y = radius * math.sin(angle)
                base_points.append(ifc_file.createIfcCartesianPoint((x, y)))
            base_points.append(base_points[0])
            base_polyline = ifc_file.createIfcPolyline(base_points)
            base_profile = ifc_file.createIfcArbitraryClosedProfileDef("AREA", None, base_polyline)
        else:
            # Rectangular base slab
            base_profile = ifc_file.createIfcRectangleProfileDef(
                "AREA", None, axis_placement, width, length
            )
        
        base_extrusion = ifc_file.createIfcAxis2Placement3D(
            ifc_file.createIfcCartesianPoint((0.0, 0.0, 0.0)),
            ifc_file.createIfcDirection((0.0, 0.0, 1.0)),
            ifc_file.createIfcDirection((1.0, 0.0, 0.0))
        )
        base_solid = ifc_file.createIfcExtrudedAreaSolid(
            base_profile,
            base_extrusion,
            ifc_file.createIfcDirection((0.0, 0.0, 1.0)),
            base_thickness
        )
        solids.append(base_solid)
        log(f"[CHAMBER]   ✓ Base slab: {base_thickness}m thick")
    
    # ===== 2. WALLS (hollow) =====
    if wall_height > 0:
        if shape == "circle" and radius:
            if wall_thickness > 0 and inner_radius > 0:
                # Hollow circular walls
                outer_points = []
                for i in range(NUM_SEGMENTS):
                    angle = 2 * math.pi * i / NUM_SEGMENTS
                    x = radius * math.cos(angle)
                    y = radius * math.sin(angle)
                    outer_points.append(ifc_file.createIfcCartesianPoint((x, y)))
                outer_points.append(outer_points[0])
                outer_polyline = ifc_file.createIfcPolyline(outer_points)
                
                inner_points = []
                for i in range(NUM_SEGMENTS):
                    angle = 2 * math.pi * (NUM_SEGMENTS - i) / NUM_SEGMENTS
                    x = inner_radius * math.cos(angle)
                    y = inner_radius * math.sin(angle)
                    inner_points.append(ifc_file.createIfcCartesianPoint((x, y)))
                inner_points.append(inner_points[0])
                inner_polyline = ifc_file.createIfcPolyline(inner_points)
                
                wall_profile = ifc_file.createIfcArbitraryProfileDefWithVoids(
                    "AREA", None, outer_polyline, [inner_polyline]
                )
            else:
                # Solid circular (no wall thickness specified)
                wall_points = []
                for i in range(NUM_SEGMENTS):
                    angle = 2 * math.pi * i / NUM_SEGMENTS
                    x = radius * math.cos(angle)
                    y = radius * math.sin(angle)
                    wall_points.append(ifc_file.createIfcCartesianPoint((x, y)))
                wall_points.append(wall_points[0])
                wall_polyline = ifc_file.createIfcPolyline(wall_points)
                wall_profile = ifc_file.createIfcArbitraryClosedProfileDef("AREA", None, wall_polyline)
        else:
            # Rectangular walls
            if wall_thickness > 0 and wall_thickness * 2 < width and wall_thickness * 2 < length:
                wall_profile = ifc_file.createIfcRectangleHollowProfileDef(
                    "AREA", None, axis_placement, width, length, wall_thickness
                )
            else:
                wall_profile = ifc_file.createIfcRectangleProfileDef(
                    "AREA", None, axis_placement, width, length
                )
        
        wall_extrusion = ifc_file.createIfcAxis2Placement3D(
            ifc_file.createIfcCartesianPoint((0.0, 0.0, base_thickness)),
            ifc_file.createIfcDirection((0.0, 0.0, 1.0)),
            ifc_file.createIfcDirection((1.0, 0.0, 0.0))
        )
        wall_solid = ifc_file.createIfcExtrudedAreaSolid(
            wall_profile,
            wall_extrusion,
            ifc_file.createIfcDirection((0.0, 0.0, 1.0)),
            wall_height
        )
        solids.append(wall_solid)
        log(f"[CHAMBER]   ✓ Walls: {wall_height}m tall, {wall_thickness}m thick ({NUM_SEGMENTS} segments)")
    
    # ===== 3. TOP SLAB (solid with opening for lid) =====
    if top_thickness > 0:
        top_z = base_thickness + wall_height
        
        # Determine opening size from lid config or use defaults
        # The opening should match the lid frame OUTER dimensions exactly
        # Lid frame outer radius = lid_radius + frame_thickness (for circular)
        # Lid frame outer size = lid_size + frame_thickness (for rectangular)
        # Every chamber/lid shape combination reads all three, so seed them all.
        slab_half_min = radius if radius else min(width, length) / 2.0
        opening_radius = slab_half_min * 0.5
        opening_width = (radius * 2.0 if radius else width) * 0.5
        opening_length = (radius * 2.0 if radius else length) * 0.5

        if lid_config:
            lid_shape = lid_config.get("shape") or shape
            lid_frame_thickness = (lid_config.get("frameThickness") or 75) / 1000  # mm to m
            use_circular_opening = lid_shape == "circle"

            if use_circular_opening:
                # Lid frame: outer_radius = lid_radius + frame_thickness
                lid_diameter = lid_config.get("diameter")
                if lid_diameter:
                    opening_radius = (lid_diameter / 1000) / 2 + lid_frame_thickness
                log(f"[CHAMBER]   Lid frame outer radius: {opening_radius}m (lid_d={lid_diameter or 'N/A'}mm, frame={lid_frame_thickness}m)")
            else:
                # Lid frame: outer_size = lid_size + frame_thickness
                lid_width_cfg = lid_config.get("width")
                lid_length_cfg = lid_config.get("length")
                if lid_width_cfg:
                    opening_width = lid_width_cfg / 1000 + lid_frame_thickness
                if lid_length_cfg:
                    opening_length = lid_length_cfg / 1000 + lid_frame_thickness
                log(f"[CHAMBER]   Lid frame outer size: {opening_width}m x {opening_length}m")
        else:
            # No lid config - use inner wall dimensions or 50% of outer
            use_circular_opening = bool(shape == "circle" and radius)
            if use_circular_opening:
                if inner_radius and inner_radius > 0:
                    opening_radius = inner_radius
            elif wall_thickness > 0:
                opening_width = max(width - wall_thickness * 2, width * 0.1)
                opening_length = max(length - wall_thickness * 2, length * 0.1)

        # The opening must stay inside the slab or the profile self-intersects.
        if radius:
            opening_radius = min(opening_radius, radius * 0.95)
            half_diag = math.hypot(opening_width / 2, opening_length / 2)
            if half_diag > radius * 0.95:
                scale = radius * 0.95 / half_diag
                opening_width *= scale
                opening_length *= scale
        else:
            opening_radius = min(opening_radius, min(width, length) / 2 * 0.95)
            opening_width = min(opening_width, width * 0.95)
            opening_length = min(opening_length, length * 0.95)
        
        if shape == "circle" and radius:
            # Circular top slab
            # Outer boundary
            outer_points = []
            for i in range(NUM_SEGMENTS):
                angle = 2 * math.pi * i / NUM_SEGMENTS
                x = radius * math.cos(angle)
                y = radius * math.sin(angle)
                outer_points.append(ifc_file.createIfcCartesianPoint((x, y)))
            outer_points.append(outer_points[0])
            outer_polyline = ifc_file.createIfcPolyline(outer_points)
            
            # Inner opening (clockwise) - use lid-based opening_radius
            if use_circular_opening:
                inner_points = []
                for i in range(NUM_SEGMENTS):
                    angle = 2 * math.pi * (NUM_SEGMENTS - i) / NUM_SEGMENTS
                    x = opening_radius * math.cos(angle)
                    y = opening_radius * math.sin(angle)
                    inner_points.append(ifc_file.createIfcCartesianPoint((x, y)))
                inner_points.append(inner_points[0])
                inner_polyline = ifc_file.createIfcPolyline(inner_points)
            else:
                # Rectangular opening in circular slab
                half_ow = opening_width / 2
                half_ol = opening_length / 2
                inner_points = [
                    ifc_file.createIfcCartesianPoint((-half_ow, -half_ol)),
                    ifc_file.createIfcCartesianPoint((-half_ow, half_ol)),
                    ifc_file.createIfcCartesianPoint((half_ow, half_ol)),
                    ifc_file.createIfcCartesianPoint((half_ow, -half_ol)),
                    ifc_file.createIfcCartesianPoint((-half_ow, -half_ol)),
                ]
                inner_polyline = ifc_file.createIfcPolyline(inner_points)
            
            top_profile = ifc_file.createIfcArbitraryProfileDefWithVoids(
                "AREA", None, outer_polyline, [inner_polyline]
            )
            if use_circular_opening:
                log(f"[CHAMBER]   Top slab opening: circular radius={opening_radius}m")
            else:
                log(f"[CHAMBER]   Top slab opening: rectangular {opening_width}m x {opening_length}m")
        else:
            # Rectangular top slab
            # Outer boundary
            half_w = width / 2
            half_l = length / 2
            outer_points = [
                ifc_file.createIfcCartesianPoint((-half_w, -half_l)),
                ifc_file.createIfcCartesianPoint((half_w, -half_l)),
                ifc_file.createIfcCartesianPoint((half_w, half_l)),
                ifc_file.createIfcCartesianPoint((-half_w, half_l)),
                ifc_file.createIfcCartesianPoint((-half_w, -half_l)),
            ]
            outer_polyline = ifc_file.createIfcPolyline(outer_points)
            
            # Inner opening (clockwise)
            if use_circular_opening:
                # Circular opening in rectangular slab
                inner_points = []
                for i in range(NUM_SEGMENTS):
                    angle = 2 * math.pi * (NUM_SEGMENTS - i) / NUM_SEGMENTS
                    x = opening_radius * math.cos(angle)
                    y = opening_radius * math.sin(angle)
                    inner_points.append(ifc_file.createIfcCartesianPoint((x, y)))
                inner_points.append(inner_points[0])
                inner_polyline = ifc_file.createIfcPolyline(inner_points)
                log(f"[CHAMBER]   Top slab opening: circular radius={opening_radius}m")
            else:
                # Rectangular opening
                half_iw = opening_width / 2
                half_il = opening_length / 2
                inner_points = [
                    ifc_file.createIfcCartesianPoint((-half_iw, -half_il)),
                    ifc_file.createIfcCartesianPoint((-half_iw, half_il)),
                    ifc_file.createIfcCartesianPoint((half_iw, half_il)),
                    ifc_file.createIfcCartesianPoint((half_iw, -half_il)),
                    ifc_file.createIfcCartesianPoint((-half_iw, -half_il)),
                ]
                inner_polyline = ifc_file.createIfcPolyline(inner_points)
                log(f"[CHAMBER]   Top slab opening: rectangular {opening_width}m x {opening_length}m")
            
            top_profile = ifc_file.createIfcArbitraryProfileDefWithVoids(
                "AREA", None, outer_polyline, [inner_polyline]
            )
        
        top_extrusion = ifc_file.createIfcAxis2Placement3D(
            ifc_file.createIfcCartesianPoint((0.0, 0.0, top_z)),
            ifc_file.createIfcDirection((0.0, 0.0, 1.0)),
            ifc_file.createIfcDirection((1.0, 0.0, 0.0))
        )
        top_solid = ifc_file.createIfcExtrudedAreaSolid(
            top_profile,
            top_extrusion,
            ifc_file.createIfcDirection((0.0, 0.0, 1.0)),
            top_thickness
        )
        solids.append(top_solid)
        log(f"[CHAMBER]   ✓ Top slab: {top_thickness}m thick at Z={top_z}m")
    
    log(f"[CHAMBER]   ✅ Created {len(solids)} geometry components")
    return solids


def create_chamber_representation(
    ifc_file,
    context,
    width,
    length,
    height,
    base_thickness=0.0,
    top_thickness=0.0,
    shape="rectangle",
    diameter=None,
    wall_thickness=0.0,
    lid_config=None,
):
    """Create chamber representation with walls, base slab, and top slab.
    
    Uses create_chamber_geometry_solids to generate the geometry.
    """
    solids = create_chamber_geometry_solids(
        ifc_file,
        width,
        length,
        height,
        base_thickness,
        top_thickness,
        shape,
        diameter,
        wall_thickness,
        lid_config,
    )
    
    if not solids:
        # Fallback to simple extrusion if no solids created
        NUM_SEGMENTS = 48
        axis_placement = ifc_file.createIfcAxis2Placement2D(
            ifc_file.createIfcCartesianPoint((0.0, 0.0)),
            ifc_file.createIfcDirection((1.0, 0.0)),
        )
        
        if shape == "circle" and diameter and diameter > 0:
            radius = max(diameter / 2.0, 0.01)
            points = []
            for i in range(NUM_SEGMENTS):
                angle = 2 * math.pi * i / NUM_SEGMENTS
                x = radius * math.cos(angle)
                y = radius * math.sin(angle)
                points.append(ifc_file.createIfcCartesianPoint((x, y)))
            points.append(points[0])
            polyline = ifc_file.createIfcPolyline(points)
            profile = ifc_file.createIfcArbitraryClosedProfileDef("AREA", None, polyline)
        else:
            profile = ifc_file.createIfcRectangleProfileDef(
                "AREA", None, axis_placement, width, length
            )
        
        depth = max(height + base_thickness, 0.1)
        return ifc_run(
            "geometry.add_profile_representation",
            file=ifc_file,
            context=context,
            profile=profile,
            depth=depth,
        )
    
    # Create shape representation with all solids
    shape_rep = ifc_file.createIfcShapeRepresentation(
        context,
        "Body",
        "SweptSolid",
        solids
    )
    
    return shape_rep


def create_circular_polygon_profile(ifc_file, radius, num_segments=32):
    """Create a high-detail circular profile using polygon approximation.
    
    This provides more visual detail than IfcCircleProfileDef which may render
    with low segment count in some viewers.
    
    Args:
        ifc_file: IFC file object
        radius: Radius of the circle in meters
        num_segments: Number of segments for the polygon (default 32 for smooth appearance)
    
    Returns:
        IfcArbitraryClosedProfileDef with polygon approximating a circle
    """
    points = []
    for i in range(num_segments):
        angle = 2 * math.pi * i / num_segments
        x = radius * math.cos(angle)
        y = radius * math.sin(angle)
        points.append(ifc_file.createIfcCartesianPoint((x, y)))
    
    # Close the polygon by adding the first point again
    points.append(points[0])
    
    polyline = ifc_file.createIfcPolyline(points)
    profile = ifc_file.createIfcArbitraryClosedProfileDef("AREA", None, polyline)
    return profile


def create_circular_hollow_polygon_profile(ifc_file, outer_radius, inner_radius, num_segments=32):
    """Create a high-detail hollow circular profile (ring) using polygon approximation.
    
    Args:
        ifc_file: IFC file object
        outer_radius: Outer radius in meters
        inner_radius: Inner radius in meters
        num_segments: Number of segments for each circle
    
    Returns:
        IfcArbitraryProfileDefWithVoids for a ring shape
    """
    # Outer boundary (counter-clockwise)
    outer_points = []
    for i in range(num_segments):
        angle = 2 * math.pi * i / num_segments
        x = outer_radius * math.cos(angle)
        y = outer_radius * math.sin(angle)
        outer_points.append(ifc_file.createIfcCartesianPoint((x, y)))
    outer_points.append(outer_points[0])  # Close
    outer_polyline = ifc_file.createIfcPolyline(outer_points)
    
    # Inner boundary (clockwise for void)
    inner_points = []
    for i in range(num_segments):
        angle = 2 * math.pi * (num_segments - i) / num_segments  # Clockwise
        x = inner_radius * math.cos(angle)
        y = inner_radius * math.sin(angle)
        inner_points.append(ifc_file.createIfcCartesianPoint((x, y)))
    inner_points.append(inner_points[0])  # Close
    inner_polyline = ifc_file.createIfcPolyline(inner_points)
    
    profile = ifc_file.createIfcArbitraryProfileDefWithVoids(
        "AREA", None, outer_polyline, [inner_polyline]
    )
    return profile


def lid_dimension_m(lid_config, key, default_mm):
    value = (lid_config or {}).get(key)
    if value is None:
        value = default_mm
    return max(float(value), 0.0) / 1000.0


def lid_assembly_height_m(lid_config, chamber_shape="circle"):
    """
    How far the lid assembly reaches below the cover level, matching the app's
    getLidAssemblyHeightMeters. Cover level is the top of the lid plate; walls
    and roof slab stop this far below it.
    """
    if not lid_config:
        return 0.0
    frame = lid_dimension_m(lid_config, "frameThickness", 75)
    lid = lid_dimension_m(lid_config, "thickness", 50)
    if (lid_config.get("shape") or chamber_shape) == "circle":
        return max(frame / 2.0, lid)
    return frame / 2.0 + lid


def create_lid_representation(
    ifc_file,
    context,
    lid_config,
    chamber_shape,
    chamber_width,
    chamber_length,
    chamber_diameter,
):
    """Create lid geometry for a chamber, matching the app's addLidGeometry.

    Local Z=0 is the cover level (top of the lid plate); everything sits below it.
    - Circular frame: ring lidRadius..lidRadius+frameThickness, Z=-frameThickness..0
    - Circular lid: disc lidRadius, Z=-lidThickness..0
    - Rectangular frame: (lidWidth+frameThickness) x (lidLength+frameThickness),
      Z=-(lidThickness+frameThickness)..-lidThickness, under the plate
    - Rectangular lid: lidWidth x lidLength, Z=-lidThickness..0
    
    Args:
        ifc_file: IFC file object
        context: IFC geometric representation context
        lid_config: Dictionary with lid configuration
        chamber_shape: Chamber shape ('circle' or 'rectangle')
        chamber_width: Chamber width in meters (fallback for lid)
        chamber_length: Chamber length in meters (fallback for lid)
        chamber_diameter: Chamber diameter in meters (fallback for circular lid)
    
    Returns:
        List of IFC solid geometry items for the lid (frame + cover + vent holes)
    """
    if not lid_config:
        return []
    
    # Get lid dimensions (convert mm to meters)
    lid_shape = lid_config.get("shape") or chamber_shape
    lid_thickness = lid_dimension_m(lid_config, "thickness", 50)
    frame_thickness = lid_dimension_m(lid_config, "frameThickness", 75)
    
    # Vent hole configuration
    has_vent_holes = lid_config.get("hasVentHoles", False)
    vent_hole_count = lid_config.get("ventHoleCount", 0) if has_vent_holes else 0
    
    # Number of segments for circular geometry (high detail)
    NUM_SEGMENTS = 48  # High detail for smooth circles
    
    # Lid dimensions - use lid-specific or fall back to chamber dimensions
    if lid_shape == "circle":
        lid_diameter = lid_config.get("diameter")
        if lid_diameter:
            lid_diameter = lid_diameter / 1000  # mm to m
        else:
            # Fall back to chamber diameter or min of width/length
            lid_diameter = chamber_diameter if chamber_diameter else min(chamber_width, chamber_length)
        lid_radius = lid_diameter / 2
        log(f"[LID]   Creating circular lid (matching Three.js model):")
        log(f"[LID]     Lid: diameter={lid_diameter}m, thickness={lid_thickness}m")
        log(f"[LID]     Frame: thickness={frame_thickness}m (torus tube radius={frame_thickness/2}m)")
        if has_vent_holes and vent_hole_count > 0:
            log(f"[LID]     Vent holes: {vent_hole_count}")
    else:
        lid_width = lid_config.get("width")
        lid_length = lid_config.get("length")
        if lid_width:
            lid_width = lid_width / 1000  # mm to m
        else:
            lid_width = chamber_width
        if lid_length:
            lid_length = lid_length / 1000  # mm to m
        else:
            lid_length = chamber_length
        log(f"[LID]   Creating rectangular lid (matching Three.js model):")
        log(f"[LID]     Lid: {lid_width}m x {lid_length}m, thickness={lid_thickness}m")
        log(f"[LID]     Frame: {lid_width + frame_thickness}m x {lid_length + frame_thickness}m, height={frame_thickness}m")
        if has_vent_holes and vent_hole_count > 0:
            log(f"[LID]     Vent holes: {vent_hole_count}")
    
    solids = []
    
    # Create axis placement for profiles (centered at origin)
    axis_placement = ifc_file.createIfcAxis2Placement2D(
        ifc_file.createIfcCartesianPoint((0.0, 0.0)),
        ifc_file.createIfcDirection((1.0, 0.0)),
    )
    
    if lid_shape == "circle":
        # ===== CIRCULAR LID - Match Three.js Torus Frame =====
        # Three.js: frameRadius = lidRadius + frameThickness/2, tube radius = frameThickness/2
        # This creates a torus (ring) that sits around the lid edge
        
        frame_tube_radius = frame_thickness / 2
        frame_center_radius = lid_radius + frame_tube_radius  # Center of torus tube
        
        # For IFC, approximate torus as a hollow ring extrusion
        # Outer radius = frame_center_radius + frame_tube_radius
        # Inner radius = frame_center_radius - frame_tube_radius = lid_radius
        frame_outer_radius = frame_center_radius + frame_tube_radius
        frame_inner_radius = lid_radius  # Inner edge touches the lid
        
        # Frame profile (hollow circle with high detail)
        frame_profile = create_circular_hollow_polygon_profile(
            ifc_file, frame_outer_radius, frame_inner_radius, NUM_SEGMENTS
        )
        
        # The ring finishes flush with the plate top, as the app's torus does.
        frame_extrusion = ifc_file.createIfcAxis2Placement3D(
            ifc_file.createIfcCartesianPoint((0.0, 0.0, -frame_thickness)),
            ifc_file.createIfcDirection((0.0, 0.0, 1.0)),
            ifc_file.createIfcDirection((1.0, 0.0, 0.0))
        )
        
        frame_solid = ifc_file.createIfcExtrudedAreaSolid(
            frame_profile,
            frame_extrusion,
            ifc_file.createIfcDirection((0.0, 0.0, 1.0)),
            frame_thickness  # Height = tube diameter
        )
        solids.append(frame_solid)
        
        # ===== CIRCULAR LID - Sits inside frame =====
        # Three.js: lid.position.y = height + lidThickness/2
        # The lid sits centered vertically within the frame height
        
        # Lid with optional vent holes
        if has_vent_holes and vent_hole_count > 0:
            # Create lid profile with vent holes as voids
            vent_hole_radius = 0.02  # 20mm radius vent holes (matching Three.js)
            vent_ring_radius = lid_radius * 0.6  # Vents at 60% of lid radius
            
            # Outer boundary (counter-clockwise)
            outer_points = []
            for i in range(NUM_SEGMENTS):
                angle = 2 * math.pi * i / NUM_SEGMENTS
                x = lid_radius * math.cos(angle)
                y = lid_radius * math.sin(angle)
                outer_points.append(ifc_file.createIfcCartesianPoint((x, y)))
            outer_points.append(outer_points[0])
            outer_polyline = ifc_file.createIfcPolyline(outer_points)
            
            # Create vent hole voids (clockwise for voids)
            vent_voids = []
            vent_segments = 16  # Segments per vent hole
            for v in range(vent_hole_count):
                vent_angle = 2 * math.pi * v / vent_hole_count
                vent_center_x = vent_ring_radius * math.cos(vent_angle)
                vent_center_y = vent_ring_radius * math.sin(vent_angle)
                
                vent_points = []
                for i in range(vent_segments):
                    a = 2 * math.pi * (vent_segments - i) / vent_segments  # Clockwise
                    x = vent_center_x + vent_hole_radius * math.cos(a)
                    y = vent_center_y + vent_hole_radius * math.sin(a)
                    vent_points.append(ifc_file.createIfcCartesianPoint((x, y)))
                vent_points.append(vent_points[0])
                vent_polyline = ifc_file.createIfcPolyline(vent_points)
                vent_voids.append(vent_polyline)
            
            lid_profile = ifc_file.createIfcArbitraryProfileDefWithVoids(
                "AREA", None, outer_polyline, vent_voids
            )
            log(f"[LID]     Created lid profile with {vent_hole_count} vent holes (radius={vent_hole_radius*1000}mm)")
        else:
            # Solid lid (high detail circle)
            lid_profile = create_circular_polygon_profile(ifc_file, lid_radius, NUM_SEGMENTS)
        
        lid_extrusion = ifc_file.createIfcAxis2Placement3D(
            ifc_file.createIfcCartesianPoint((0.0, 0.0, -lid_thickness)),
            ifc_file.createIfcDirection((0.0, 0.0, 1.0)),
            ifc_file.createIfcDirection((1.0, 0.0, 0.0))
        )
        
        lid_solid = ifc_file.createIfcExtrudedAreaSolid(
            lid_profile,
            lid_extrusion,
            ifc_file.createIfcDirection((0.0, 0.0, 1.0)),
            lid_thickness
        )
        solids.append(lid_solid)
        
    else:
        # ===== RECTANGULAR LID - Match Three.js Box Frame =====
        # Three.js: frame is BoxGeometry(frameWidth, frameThickness, frameLength)
        # where frameWidth = lidWidth + frameThickness, frameLength = lidLength + frameThickness
        
        frame_width = lid_width + frame_thickness
        frame_length = lid_length + frame_thickness
        
        # Frame profile (solid rectangle - the frame is a solid box in Three.js)
        frame_profile = ifc_file.createIfcRectangleProfileDef(
            "AREA", None, axis_placement, frame_width, frame_length
        )
        
        # The frame sits directly under the plate.
        frame_extrusion = ifc_file.createIfcAxis2Placement3D(
            ifc_file.createIfcCartesianPoint((0.0, 0.0, -(lid_thickness + frame_thickness))),
            ifc_file.createIfcDirection((0.0, 0.0, 1.0)),
            ifc_file.createIfcDirection((1.0, 0.0, 0.0))
        )
        
        frame_solid = ifc_file.createIfcExtrudedAreaSolid(
            frame_profile,
            frame_extrusion,
            ifc_file.createIfcDirection((0.0, 0.0, 1.0)),
            frame_thickness
        )
        solids.append(frame_solid)
        
        # ===== RECTANGULAR LID - plate top at cover level =====
        
        # Lid with optional vent holes
        if has_vent_holes and vent_hole_count > 0:
            # Create rectangular lid with circular vent holes
            vent_hole_radius = 0.02  # 20mm radius vent holes (matching Three.js)
            
            # Outer boundary (rectangle)
            half_w = lid_width / 2
            half_l = lid_length / 2
            outer_points = [
                ifc_file.createIfcCartesianPoint((-half_w, -half_l)),
                ifc_file.createIfcCartesianPoint((half_w, -half_l)),
                ifc_file.createIfcCartesianPoint((half_w, half_l)),
                ifc_file.createIfcCartesianPoint((-half_w, half_l)),
                ifc_file.createIfcCartesianPoint((-half_w, -half_l)),  # Close
            ]
            outer_polyline = ifc_file.createIfcPolyline(outer_points)
            
            # Create vent hole voids (arranged in a row along the center)
            vent_voids = []
            vent_segments = 16
            spacing = min(lid_width, lid_length) / (vent_hole_count + 1)
            
            for v in range(vent_hole_count):
                vent_center_x = (v - (vent_hole_count - 1) / 2) * spacing
                vent_center_y = 0.0  # Center row
                
                vent_points = []
                for i in range(vent_segments):
                    a = 2 * math.pi * (vent_segments - i) / vent_segments  # Clockwise
                    x = vent_center_x + vent_hole_radius * math.cos(a)
                    y = vent_center_y + vent_hole_radius * math.sin(a)
                    vent_points.append(ifc_file.createIfcCartesianPoint((x, y)))
                vent_points.append(vent_points[0])
                vent_polyline = ifc_file.createIfcPolyline(vent_points)
                vent_voids.append(vent_polyline)
            
            lid_profile = ifc_file.createIfcArbitraryProfileDefWithVoids(
                "AREA", None, outer_polyline, vent_voids
            )
            log(f"[LID]   Created rectangular lid profile with {vent_hole_count} vent holes")
        else:
            # Solid rectangular lid
            lid_profile = ifc_file.createIfcRectangleProfileDef(
                "AREA", None, axis_placement, lid_width, lid_length
            )
        
        lid_extrusion = ifc_file.createIfcAxis2Placement3D(
            ifc_file.createIfcCartesianPoint((0.0, 0.0, -lid_thickness)),
            ifc_file.createIfcDirection((0.0, 0.0, 1.0)),
            ifc_file.createIfcDirection((1.0, 0.0, 0.0))
        )
        
        lid_solid = ifc_file.createIfcExtrudedAreaSolid(
            lid_profile,
            lid_extrusion,
            ifc_file.createIfcDirection((0.0, 0.0, 1.0)),
            lid_thickness
        )
        solids.append(lid_solid)
    
    log(f"[LID]   ✅ Created {len(solids)} geometry items (frame + lid) with {NUM_SEGMENTS} segments")
    return solids


def chamber_ifc_plan_angle(chamber_data):
    """
    Counter-clockwise IFC angle (from +X east) that puts the chamber's local Y
    (length) axis on the plan direction the app sent.

    Payloads with ``mirrorPlan`` carry the survey bearing of the length axis,
    clockwise from north: atan2(dEasting, dNorthing). Older payloads carry the
    Three.js scene yaw, whose northing runs the other way. The plan footprint is
    symmetric about both local axes, so a mirrored width axis needs no reflection.
    """
    rotation = float(chamber_data.get("rotation", 0.0) or 0.0)
    if "mirrorPlan" in chamber_data:
        return -rotation
    return rotation + math.pi


def add_chamber_to_ifc(
    ifc_file,
    storey,
    context,
    chamber_data,
    project_coords=None,
    coordinate_mode="absolute",
    origin_tuple=None,
):
    """Add a chamber (manhole) to the IFC file with basic geometry and placement.
    
    ABSOLUTE WORLD COORDINATE MODE:
    Chambers are placed at their absolute real-world coordinates directly.
    This provides maximum compatibility with all IFC import software.
    IfcMapConversion is included as reference information only.
    """

    position = chamber_data.get("position", {})
    width = max(chamber_data.get("width", 1.0), 0.01)
    length = max(chamber_data.get("length", 1.0), 0.01)
    shape = chamber_data.get("shape", "rectangle")
    diameter = chamber_data.get("diameter")
    if diameter is None and shape == "circle":
        diameter = min(width, length)
    if shape == "circle" and diameter:
        width = length = diameter
    cover_level = chamber_data.get("coverLevel", 0.0)
    invert_level = chamber_data.get("invertLevel", 0.0)
    chamber_height = max(cover_level - invert_level, 0.1)
    wall_thickness = chamber_data.get("wallThickness")
    base_thickness = chamber_data.get("baseThickness")
    top_thickness = chamber_data.get("topThickness")
    if base_thickness is None:
        base_thickness = wall_thickness if wall_thickness is not None else 0.0
    if top_thickness is None:
        top_thickness = wall_thickness if wall_thickness is not None else 0.0
    base_thickness = max(float(base_thickness or 0.0), 0.0)
    top_thickness = max(float(top_thickness or 0.0), 0.0)
    wall_thickness = max(float(wall_thickness or 0.0), 0.0)
    
    # ===== CODE VERSION: 2025-11-17 ABSOLUTE COORDINATES =====
    log("[CHAMBER] 🔧 Using ABSOLUTE world coordinate placement")
    
    # Chamber position in world coordinates (from app)
    world_x = position.get("x", 0.0)
    world_z = position.get("z", 0.0)

    # Use the explicit invert elevation supplied by the frontend for placement
    world_invert_y = invert_level

    origin_tuple = origin_tuple or get_project_origin_tuple(project_coords)
    local_x, local_y, local_z = convert_world_to_mode(
        world_x,
        world_invert_y,
        world_z,
        origin_tuple,
        coordinate_mode,
    )
    
    log(f"[CHAMBER] Adding chamber: {chamber_data.get('name', chamber_data.get('id'))}")
    log(f"[CHAMBER]   Absolute world position: x={world_x}, invert_y={world_invert_y}, z={world_z}")
    if shape == "circle":
        log(f"[CHAMBER]   Dimensions: diameter={diameter if diameter else width}m, height={chamber_height}m")
    else:
        log(f"[CHAMBER]   Dimensions: width={width}m, length={length}m, height={chamber_height}m")
    log(f"[CHAMBER]   Wall thickness: {wall_thickness}m, Base thickness: {base_thickness}m, Top thickness: {top_thickness}m")
    log(f"[CHAMBER]   Levels: cover={cover_level}m, invert={invert_level}m")

    chamber = ifc_run(
        "root.create_entity",
        file=ifc_file,
        ifc_class="IfcBuildingElementProxy",
        name=chamber_data.get("name") or chamber_data.get("id"),
        predefined_type="USERDEFINED",
    )

    rotation_radians = chamber_ifc_plan_angle(chamber_data)
    log(f"[CHAMBER]   Rotation: {chamber_data.get('rotation', 0.0)} rad sent, IFC plan angle {math.degrees(rotation_radians):.2f}°")

    # Convert Y-up (Three.js) to Z-up (IFC/Revit)
    # Use ABSOLUTE world coordinates directly
    # App: {x: easting, y: elevation at INVERT level, z: northing}
    # IFC: {X: easting, Y: northing, Z: elevation at bottom of geometry}
    # CRITICAL: Chamber geometry origin is at bottom (including base slab)
    invert_elevation = local_y
    bottom_elevation = invert_elevation - base_thickness
    
    # Build matrix with rotation around Z-axis (vertical in IFC Z-up system)
    # Rotation is in the XY plane (horizontal) in IFC coordinates
    chamber_matrix = np.eye(4)
    cos_a = math.cos(rotation_radians)
    sin_a = math.sin(rotation_radians)
    
    # Rotation around Z-axis in IFC coordinates (X-Y plane)
    chamber_matrix[0, 0] = cos_a
    chamber_matrix[0, 1] = -sin_a
    chamber_matrix[1, 0] = sin_a
    chamber_matrix[1, 1] = cos_a
    
    # Translation in IFC Z-up coordinates
    chamber_matrix[0, 3] = local_x           # X coordinate based on selected mode
    chamber_matrix[1, 3] = local_z           # Y coordinate (northing)
    chamber_matrix[2, 3] = bottom_elevation  # Z = absolute elevation at bottom (invert - base)

    
    cover_elevation = invert_elevation + chamber_height

    log(f"[CHAMBER]   Input WORLD (Y-up): x={world_x}, invert_y={world_invert_y}, z={world_z}")
    log(f"[CHAMBER]   Converted ({coordinate_mode}) position: x={local_x}, y={local_y}, z={local_z}")
    log(f"[CHAMBER]   Cover elevation (mode): {cover_elevation}, Invert elevation: {invert_elevation}, Base thickness: {base_thickness}")
    log(f"[CHAMBER]   Output WORLD (Z-up): X={chamber_matrix[0, 3]}, Y={chamber_matrix[1, 3]}, Z={chamber_matrix[2, 3]} (at invert)")
    log(f"[CHAMBER]   ✅ Placement uses {coordinate_mode.upper()} coordinates")

    # CRITICAL: Place chamber with ABSOLUTE coordinates (PlacementRelTo=None)
    # This bypasses any relative coordinate systems and places geometry at exact world position
    # Maximum compatibility with all IFC software
    placement = ifc_run(
        "geometry.edit_object_placement",
        file=ifc_file,
        product=chamber,
        matrix=chamber_matrix,
        is_si=True,
    )
    
    # Set PlacementRelTo=None for absolute world coordinate placement
    # This tells IFC readers to use coordinates as-is without any transformations
    if placement and hasattr(placement, 'PlacementRelTo'):
        placement.PlacementRelTo = None
        log(f"[CHAMBER]   ✅ Placement set to ABSOLUTE (PlacementRelTo=None)")

    # Get lid config for sizing top slab opening
    lid_config = chamber_data.get("lidConfig")
    # Walls and roof slab stop under the lid assembly, as the app draws them.
    structure_height = max(chamber_height - lid_assembly_height_m(lid_config, shape), 0.01)
    
    representation = create_chamber_representation(
        ifc_file,
        context,
        width,
        length,
        structure_height,
        base_thickness,
        top_thickness,
        shape,
        diameter,
        wall_thickness,
        lid_config,
    )
    
    # Assign representation - handle both old-style (from ifc_run) and new-style (shape_rep)
    if hasattr(representation, 'is_a') and representation.is_a('IfcShapeRepresentation'):
        # New style - create product definition shape and assign directly
        product_shape = ifc_file.createIfcProductDefinitionShape(None, None, [representation])
        chamber.Representation = product_shape
    else:
        # Old style - use ifc_run
        ifc_run(
            "geometry.assign_representation",
            file=ifc_file,
            product=chamber,
            representation=representation,
        )

    # Assign to spatial container for IFC hierarchy compliance
    # This maintains the project→site→building→storey→chamber hierarchy
    # but placement remains absolute (not relative to storey)
    assign_to_container(ifc_file, [chamber], storey)
    
    # ===== ADD MATERIAL =====
    chamber_material = chamber_data.get("material", "concrete")
    wall_color_hex = chamber_data.get("wallColor")  # Custom color override
    
    # Default colors matching Three.js hex values:
    # concrete: #888888, brick: #B34D26, plastic: #FFD700 (yellow), composite: #666666, steel: #7A7A80
    material_colors = {
        "concrete": (0.533, 0.533, 0.533),  # #888888 Grey
        "brick": (0.702, 0.302, 0.149),      # #B34D26 Red-brown
        "plastic": (1.0, 0.843, 0.0),        # #FFD700 Yellow (HDPE)
        "composite": (0.4, 0.4, 0.4),        # #666666 Medium grey
        "steel": (0.478, 0.478, 0.502),      # #7A7A80 Steel grey
    }
    
    # Use custom wallColor if provided, otherwise use material default
    if wall_color_hex and wall_color_hex.startswith('#'):
        # Convert hex to RGB (0-1 range)
        hex_color = wall_color_hex.lstrip('#')
        material_color = tuple(int(hex_color[i:i+2], 16) / 255.0 for i in (0, 2, 4))
        log(f"[CHAMBER]   Using custom wall color: {wall_color_hex} -> RGB{material_color}")
    else:
        material_color = material_colors.get(chamber_material, (0.533, 0.533, 0.533))
    
    # Create material
    material = ifc_file.createIfcMaterial(chamber_material.title())
    
    # Create surface style with color
    color_rgb = ifc_file.createIfcColourRgb(None, material_color[0], material_color[1], material_color[2])
    surface_style_rendering = ifc_file.createIfcSurfaceStyleRendering(
        color_rgb, 0.0, None, None, None, None, None, None, "FLAT"
    )
    surface_style = ifc_file.createIfcSurfaceStyle(
        chamber_material.title(), "BOTH", [surface_style_rendering]
    )
    styled_item = ifc_file.createIfcStyledItem(None, [surface_style], None)
    style_rep = ifc_file.createIfcStyledRepresentation(
        context, None, None, [styled_item]
    )
    material_def_rep = ifc_file.createIfcMaterialDefinitionRepresentation(
        None, None, [style_rep], material
    )
    
    # Associate material with chamber
    ifc_file.createIfcRelAssociatesMaterial(
        ifcopenshell.guid.new(),
        None,
        f"{chamber_data.get('name', 'Chamber')}_Material",
        None,
        [chamber],
        material
    )
    # Viewers that read only geometry styles (Revit, Navisworks) need the colour on the body too.
    apply_color_to_element(ifc_file, chamber, _rgb_to_hex(material_color))
    log(f"[CHAMBER]   ✓ Material: {chamber_material}")
    
    # ===== ADD PROPERTY SETS =====
    # Pset_ManholeChamberCommon - Standard IFC property set
    pset_properties = []
    
    # Reference/Name
    if chamber_data.get("name"):
        pset_properties.append(
            ifc_file.createIfcPropertySingleValue(
                "Reference", None,
                ifc_file.createIfcLabel(chamber_data.get("name")), None
            )
        )
    
    # Invert Level
    pset_properties.append(
        ifc_file.createIfcPropertySingleValue(
            "InvertLevel", None,
            ifc_file.createIfcLengthMeasure(invert_level), None
        )
    )
    
    # Cover Level
    pset_properties.append(
        ifc_file.createIfcPropertySingleValue(
            "CoverLevel", None,
            ifc_file.createIfcLengthMeasure(cover_level), None
        )
    )
    
    # Depth
    pset_properties.append(
        ifc_file.createIfcPropertySingleValue(
            "Depth", None,
            ifc_file.createIfcLengthMeasure(chamber_height), None
        )
    )
    
    # Wall Thickness
    if wall_thickness > 0:
        pset_properties.append(
            ifc_file.createIfcPropertySingleValue(
                "WallThickness", None,
                ifc_file.createIfcLengthMeasure(wall_thickness), None
            )
        )
    
    # Base Thickness
    if base_thickness > 0:
        pset_properties.append(
            ifc_file.createIfcPropertySingleValue(
                "BaseThickness", None,
                ifc_file.createIfcLengthMeasure(base_thickness), None
            )
        )
    
    # Top Thickness
    if top_thickness > 0:
        pset_properties.append(
            ifc_file.createIfcPropertySingleValue(
                "TopThickness", None,
                ifc_file.createIfcLengthMeasure(top_thickness), None
            )
        )
    
    # Shape
    pset_properties.append(
        ifc_file.createIfcPropertySingleValue(
            "Shape", None,
            ifc_file.createIfcLabel(shape.title()), None
        )
    )
    
    # Diameter (for circular)
    if shape == "circle" and diameter:
        pset_properties.append(
            ifc_file.createIfcPropertySingleValue(
                "Diameter", None,
                ifc_file.createIfcLengthMeasure(diameter), None
            )
        )
    else:
        # Width and Length (for rectangular)
        pset_properties.append(
            ifc_file.createIfcPropertySingleValue(
                "Width", None,
                ifc_file.createIfcLengthMeasure(width), None
            )
        )
        pset_properties.append(
            ifc_file.createIfcPropertySingleValue(
                "Length", None,
                ifc_file.createIfcLengthMeasure(length), None
            )
        )
    
    # Create property set
    pset = ifc_file.createIfcPropertySet(
        ifcopenshell.guid.new(),
        None,
        "Pset_ManholeChamberCommon",
        None,
        pset_properties
    )
    
    # Relate property set to chamber
    ifc_file.createIfcRelDefinesByProperties(
        ifcopenshell.guid.new(),
        None,
        None,
        None,
        [chamber],
        pset
    )
    
    # ===== CUSTOM PROPERTY SET - InfraGrid Chamber Properties =====
    custom_properties = []
    
    # Chamber Type
    chamber_type = chamber_data.get("chamberType")
    if chamber_type:
        custom_properties.append(
            ifc_file.createIfcPropertySingleValue(
                "ChamberType", None,
                ifc_file.createIfcLabel(chamber_type), None
            )
        )
    
    # Construction Method
    construction_method = chamber_data.get("constructionMethod")
    if construction_method:
        custom_properties.append(
            ifc_file.createIfcPropertySingleValue(
                "ConstructionMethod", None,
                ifc_file.createIfcLabel(construction_method), None
            )
        )
    
    # Depth Category
    depth_category = chamber_data.get("depthCategory")
    if depth_category:
        custom_properties.append(
            ifc_file.createIfcPropertySingleValue(
                "DepthCategory", None,
                ifc_file.createIfcLabel(depth_category), None
            )
        )
    
    # Load Rating
    load_rating = chamber_data.get("loadRating")
    if load_rating:
        custom_properties.append(
            ifc_file.createIfcPropertySingleValue(
                "LoadRating", None,
                ifc_file.createIfcLabel(load_rating), None
            )
        )
    
    # Load Class (BS EN 124)
    load_class = chamber_data.get("loadClass")
    if load_class:
        custom_properties.append(
            ifc_file.createIfcPropertySingleValue(
                "LoadClass_BS_EN_124", None,
                ifc_file.createIfcLabel(load_class), None
            )
        )
    
    # Entry Type
    entry_type = chamber_data.get("entryType")
    if entry_type:
        custom_properties.append(
            ifc_file.createIfcPropertySingleValue(
                "EntryType", None,
                ifc_file.createIfcLabel(entry_type), None
            )
        )
    
    # Material
    custom_properties.append(
        ifc_file.createIfcPropertySingleValue(
            "Material", None,
            ifc_file.createIfcLabel(chamber_material), None
        )
    )
    
    if custom_properties:
        custom_pset = ifc_file.createIfcPropertySet(
            ifcopenshell.guid.new(),
            None,
            "Pset_InfraGridChamber",
            None,
            custom_properties
        )
        
        ifc_file.createIfcRelDefinesByProperties(
            ifcopenshell.guid.new(),
            None,
            None,
            None,
            [chamber],
            custom_pset
        )
    
    log(f"[CHAMBER]   ✓ Property sets added")

    # Create lid if lid configuration is provided
    lid_config = chamber_data.get("lidConfig")
    lid_element = None
    if lid_config:
        log(f"[CHAMBER] Creating lid for chamber {chamber_data.get('name', chamber_data.get('id'))}")
        
        # Create lid element
        lid_element = ifc_run(
            "root.create_entity",
            file=ifc_file,
            ifc_class="IfcCovering",  # Use IfcCovering for lids/covers
            name=f"{chamber_data.get('name') or chamber_data.get('id')}_Lid",
            predefined_type="USERDEFINED",
        )
        
        # Create lid geometry
        lid_solids = create_lid_representation(
            ifc_file,
            context,
            lid_config,
            shape,
            width,
            length,
            diameter,
        )
        
        if lid_solids:
            # Lid solids are built down from local Z=0, so Z=0 is the cover level.
            lid_placement_z = cover_elevation
            
            lid_matrix = np.eye(4)
            cos_a = math.cos(rotation_radians)
            sin_a = math.sin(rotation_radians)
            
            # Rotation around Z-axis (same as chamber)
            lid_matrix[0, 0] = cos_a
            lid_matrix[0, 1] = -sin_a
            lid_matrix[1, 0] = sin_a
            lid_matrix[1, 1] = cos_a
            
            lid_matrix[0, 3] = local_x
            lid_matrix[1, 3] = local_z
            lid_matrix[2, 3] = lid_placement_z
            
            log(f"[LID]   Position: X={local_x}, Y={local_z}, Z={lid_placement_z} (cover level, top of lid plate)")
            
            # Set lid placement
            lid_placement = ifc_run(
                "geometry.edit_object_placement",
                file=ifc_file,
                product=lid_element,
                matrix=lid_matrix,
                is_si=True,
            )
            
            if lid_placement and hasattr(lid_placement, 'PlacementRelTo'):
                lid_placement.PlacementRelTo = None
            
            # Create shape representation for lid
            lid_shape_rep = ifc_file.createIfcShapeRepresentation(
                context,
                "Body",
                "SweptSolid",
                lid_solids
            )
            
            lid_product_shape = ifc_file.createIfcProductDefinitionShape(
                None,
                None,
                [lid_shape_rep]
            )
            lid_element.Representation = lid_product_shape
            
            # Assign lid to spatial container
            assign_to_container(ifc_file, [lid_element], storey)
            
            # ===== ADD LID MATERIAL =====
            lid_material_name = lid_config.get("material", "cast-iron")
            lid_material_colors = {
                "cast-iron": (0.2, 0.2, 0.2),        # #333333
                "concrete": (0.533, 0.533, 0.533),   # #888888
                "composite": (0.267, 0.267, 0.267),  # #444444
            }
            lid_color = lid_material_colors.get(lid_material_name, (0.2, 0.2, 0.2))
            
            # Create lid material
            lid_material = ifc_file.createIfcMaterial(f"Lid_{lid_material_name.title()}")
            
            lid_color_rgb = ifc_file.createIfcColourRgb(None, lid_color[0], lid_color[1], lid_color[2])
            lid_surface_rendering = ifc_file.createIfcSurfaceStyleRendering(
                lid_color_rgb, 0.0, None, None, None, None, None, None, "FLAT"
            )
            lid_surface_style = ifc_file.createIfcSurfaceStyle(
                f"Lid_{lid_material_name.title()}", "BOTH", [lid_surface_rendering]
            )
            lid_styled_item = ifc_file.createIfcStyledItem(None, [lid_surface_style], None)
            lid_style_rep = ifc_file.createIfcStyledRepresentation(
                context, None, None, [lid_styled_item]
            )
            lid_material_def_rep = ifc_file.createIfcMaterialDefinitionRepresentation(
                None, None, [lid_style_rep], lid_material
            )
            
            # Associate material with lid
            ifc_file.createIfcRelAssociatesMaterial(
                ifcopenshell.guid.new(),
                None,
                f"{chamber_data.get('name', 'Chamber')}_Lid_Material",
                None,
                [lid_element],
                lid_material
            )
            apply_color_to_element(ifc_file, lid_element, _rgb_to_hex(lid_color))
            
            # ===== ADD LID PROPERTY SET =====
            lid_properties = []
            
            # Lid Shape
            lid_shape_val = lid_config.get("shape", "circle")
            lid_properties.append(
                ifc_file.createIfcPropertySingleValue(
                    "Shape", None,
                    ifc_file.createIfcLabel(lid_shape_val.title()), None
                )
            )
            
            # Lid Dimensions
            if lid_shape_val == "circle":
                lid_diameter = lid_config.get("diameter", 600) / 1000  # mm to m
                lid_properties.append(
                    ifc_file.createIfcPropertySingleValue(
                        "Diameter", None,
                        ifc_file.createIfcLengthMeasure(lid_diameter), None
                    )
                )
            else:
                lid_width_val = lid_config.get("width", 600) / 1000
                lid_length_val = lid_config.get("length", 600) / 1000
                lid_properties.append(
                    ifc_file.createIfcPropertySingleValue(
                        "Width", None,
                        ifc_file.createIfcLengthMeasure(lid_width_val), None
                    )
                )
                lid_properties.append(
                    ifc_file.createIfcPropertySingleValue(
                        "Length", None,
                        ifc_file.createIfcLengthMeasure(lid_length_val), None
                    )
                )
            
            # Lid Thickness
            lid_thickness_val = lid_config.get("thickness", 50) / 1000
            lid_properties.append(
                ifc_file.createIfcPropertySingleValue(
                    "Thickness", None,
                    ifc_file.createIfcLengthMeasure(lid_thickness_val), None
                )
            )
            
            # Frame Thickness
            frame_thickness_val = lid_config.get("frameThickness", 75) / 1000
            lid_properties.append(
                ifc_file.createIfcPropertySingleValue(
                    "FrameThickness", None,
                    ifc_file.createIfcLengthMeasure(frame_thickness_val), None
                )
            )
            
            # Material
            lid_properties.append(
                ifc_file.createIfcPropertySingleValue(
                    "Material", None,
                    ifc_file.createIfcLabel(lid_material_name), None
                )
            )
            
            # Vent Holes
            has_vents = lid_config.get("hasVentHoles", False)
            lid_properties.append(
                ifc_file.createIfcPropertySingleValue(
                    "HasVentHoles", None,
                    ifc_file.createIfcBoolean(has_vents), None
                )
            )
            if has_vents:
                vent_count = lid_config.get("ventHoleCount", 0)
                lid_properties.append(
                    ifc_file.createIfcPropertySingleValue(
                        "VentHoleCount", None,
                        ifc_file.createIfcInteger(vent_count), None
                    )
                )
            
            # Create lid property set
            lid_pset = ifc_file.createIfcPropertySet(
                ifcopenshell.guid.new(),
                None,
                "Pset_CoveringCommon",
                None,
                lid_properties
            )
            
            ifc_file.createIfcRelDefinesByProperties(
                ifcopenshell.guid.new(),
                None,
                None,
                None,
                [lid_element],
                lid_pset
            )
            
            log(f"[LID]   ✓ Material: {lid_material_name}")
            log(f"[LID]   ✓ Property set added")
            log(f"[LID]   ✅ Lid created successfully")

    return chamber


def add_pipe_to_ifc(
    ifc_file,
    storey,
    context,
    pipe_data,
    project_coords=None,
    coordinate_mode="absolute",
    origin_tuple=None,
):
    """Add a pipe segment to the IFC file with proper geometry and placement.
    
    Uses multiple IfcExtrudedAreaSolid segments for maximum viewer compatibility.
    Each segment is a cylinder extruded between consecutive path points.
    This approach works reliably in web-ifc and all major IFC viewers.
    """
    
    # Get pipe data
    start_point = pipe_data.get("startPoint", [0, 0, 0])
    end_point = pipe_data.get("endPoint", [0, 0, 0])
    diameter = pipe_data.get("diameter", 100) / 1000  # mm to meters
    radius = diameter / 2
    
    pipe_id = pipe_data.get("pipeId", "Pipe")
    utility_type = pipe_data.get("utilityType", "")
    is_bend = pipe_data.get("isBend", False)
    points = pipe_data.get("points", None)  # Path points for multi-segment pipes
    color_hex = pipe_data.get("color", None)  # Hex color (e.g., "#FF0000")
    drainage_connection = pipe_data.get("drainageConnection")
    watermain = pipe_data.get("watermain")  # Pressurised main barrel metadata
    
    log(f"\n[PIPE] Adding pipe: {pipe_id}")
    log(f"[PIPE]   Type: {'BEND' if is_bend else 'STRAIGHT'}")
    if drainage_connection:
        log(f"[PIPE]   Drainage connection: {drainage_connection}")
    log(f"[PIPE]   Start (Y-up): {start_point}")
    log(f"[PIPE]   End (Y-up): {end_point}")
    log(f"[PIPE]   Diameter: {diameter}m")
    
    origin_tuple = origin_tuple or get_project_origin_tuple(project_coords)

    # If no points array provided, create one from start/end
    if not points or len(points) < 2:
        points = [start_point, end_point]
    
    # Convert all points using selected coordinate mode
    points_ifc = convert_points_yup_to_ifc(points, origin_tuple, coordinate_mode)
    
    if len(points_ifc) < 2:
        log(f"[PIPE]   ⚠️ Skipping pipe - insufficient points")
        return None
    
    log(f"[PIPE]   Converting {len(points_ifc)} points to extruded segments")
    log(f"[PIPE]   Start (Z-up): {points_ifc[0]}")
    log(f"[PIPE]   End (Z-up): {points_ifc[-1]}")
    
    # Determine predefined type based on utility
    utility_lower = utility_type.lower()
    if watermain:
        # PE mains are flexible segments; DI / steel / PVC are rigid.
        predefined_type = "FLEXIBLESEGMENT" if watermain.get("flexible") else "RIGIDSEGMENT"
    elif "sewer" in utility_lower or "drainage" in utility_lower or "waste" in utility_lower:
        predefined_type = "CULVERT"
    else:
        predefined_type = "RIGIDSEGMENT"
    
    # Create circular profile for extrusion
    circle_profile = ifc_file.createIfcCircleProfileDef(
        "AREA",  # ProfileType
        None,    # ProfileName
        ifc_file.createIfcAxis2Placement2D(
            ifc_file.createIfcCartesianPoint((0.0, 0.0)),
            None
        ),
        radius   # Radius
    )
    
    # Create extruded segments between consecutive points
    extruded_solids = []
    segments_created = 0
    total_length = 0.0
    
    # Calculate overlap to eliminate gaps at bends
    # Overlap by half the radius at each end to ensure segments connect
    overlap = radius * 0.5
    
    for i in range(len(points_ifc) - 1):
        pt1 = points_ifc[i]
        pt2 = points_ifc[i + 1]
        
        # Calculate direction vector
        dx = pt2[0] - pt1[0]
        dy = pt2[1] - pt1[1]
        dz = pt2[2] - pt1[2]
        
        # Calculate segment length
        length = math.sqrt(dx*dx + dy*dy + dz*dz)
        
        if length < 0.001:
            continue  # Skip zero-length segments silently
        
        total_length += length
        
        # Normalize direction
        dir_x = dx / length
        dir_y = dy / length
        dir_z = dz / length
        
        # Extend segment to overlap at joints (except at very start and very end)
        start_extension = overlap if i > 0 else 0
        end_extension = overlap if i < len(points_ifc) - 2 else 0
        extended_length = length + start_extension + end_extension
        
        # Offset start point backwards along direction for overlap
        start_pt = [
            pt1[0] - dir_x * start_extension,
            pt1[1] - dir_y * start_extension,
            pt1[2] - dir_z * start_extension
        ]
        
        # Create axis placement at extended start point
        position = ifc_file.createIfcCartesianPoint(tuple(start_pt))
        
        # Calculate reference direction (perpendicular to extrusion)
        # Use cross product with world Z or Y to get a perpendicular vector
        if abs(dir_z) < 0.9:
            # Use Z-axis for cross product
            ref_x = -dir_y
            ref_y = dir_x
            ref_z = 0.0
        else:
            # Use Y-axis for cross product (when direction is mostly vertical)
            ref_x = dir_z
            ref_y = 0.0
            ref_z = -dir_x
        
        # Normalize reference direction
        ref_len = math.sqrt(ref_x*ref_x + ref_y*ref_y + ref_z*ref_z)
        if ref_len > 0.001:
            ref_x /= ref_len
            ref_y /= ref_len
            ref_z /= ref_len
        else:
            ref_x, ref_y, ref_z = 1.0, 0.0, 0.0
        
        # Create axis placement with extrusion direction as Z-axis
        axis_direction = ifc_file.createIfcDirection((dir_x, dir_y, dir_z))
        ref_direction = ifc_file.createIfcDirection((ref_x, ref_y, ref_z))
        
        axis_placement = ifc_file.createIfcAxis2Placement3D(
            position,
            axis_direction,  # Z-axis (extrusion direction)
            ref_direction    # X-axis (reference direction)
        )
        
        # Create extruded area solid with extended length to close gaps at bends
        extruded_solid = ifc_file.createIfcExtrudedAreaSolid(
            circle_profile,
            axis_placement,
            ifc_file.createIfcDirection((0.0, 0.0, 1.0)),  # Extrude along local Z
            extended_length
        )
        
        extruded_solids.append(extruded_solid)
        segments_created += 1
    
    if not extruded_solids:
        log(f"[PIPE]   ⚠️ No valid segments created")
        return None
    
    log(f"[PIPE]   ✅ Created {segments_created} extruded segments, total length: {total_length:.3f}m")
    
    # Create pipe segment entity
    pipe = ifc_run(
        "root.create_entity",
        file=ifc_file,
        ifc_class="IfcPipeSegment",
        name=pipe_id,
        predefined_type=predefined_type,
    )
    
    # Set placement at origin (geometry is in absolute coordinates)
    placement = _origin_placement(ifc_file)
    pipe.ObjectPlacement = placement
    
    # Create shape representation with all extruded solids
    shape_rep = ifc_file.createIfcShapeRepresentation(
        context,
        "Body",
        "SweptSolid",
        extruded_solids  # All segments as separate solids
    )
    
    # Create product definition shape
    product_shape = ifc_file.createIfcProductDefinitionShape(
        None,
        None,
        [shape_rep]
    )
    
    # Assign representation to pipe
    pipe.Representation = product_shape
    
    # Assign to spatial container
    assign_to_container(ifc_file, [pipe], storey)
    
    # Apply color if provided
    if color_hex:
        apply_color_to_element(ifc_file, pipe, color_hex)

    if watermain:
        try:
            add_watermain_barrel_psets(ifc_file, pipe, watermain, diameter, total_length)
        except Exception as e:
            log(f"[PIPE]   ⚠️ WARNING: Could not apply watermain properties: {e}")

    service = service_category_name(utility_type)
    pipe.ObjectType = service
    add_custom_property_set(ifc_file, pipe, "Pset_InfraGridService", {"ServiceCategory": service})
    
    log(f"[PIPE]   ✅ Pipe created successfully")
    
    return pipe


def service_category_name(utility_type):
    return str(utility_type or "").strip() or "Generic"


def service_layer_name(service):
    slug = re.sub(r"[^A-Za-z0-9]+", "-", service).strip("-").upper() or "SERVICE"
    return f"IG-SERVICE-{slug}"


_DISTRIBUTION_SYSTEM_TYPES = (
    (r"storm|surface water|rain", "STORMWATER"),
    (r"foul|sewer|sanitary|waste", "SEWAGE"),
    (r"drain", "DRAINAGE"),
    (r"gas", "GAS"),
    (r"fire", "FIREPROTECTION"),
    (r"hot water", "DOMESTICHOTWATER"),
    (r"water", "WATERSUPPLY"),
    (r"telecom|fibre|fiber|data|bt\b|openreach", "COMMUNICATION"),
    (r"light", "LIGHTING"),
    (r"electric|power|cable|hv\b|lv\b", "ELECTRICAL"),
    (r"heat", "HEATING"),
    (r"chilled", "CHILLEDWATER"),
    (r"oil|fuel", "FUEL"),
)


def distribution_system_type(service):
    lower = service.lower()
    for pattern, enum in _DISTRIBUTION_SYSTEM_TYPES:
        if re.search(pattern, lower):
            return enum
    return "USERDEFINED"


def group_pipes_by_service(ifc_file, pipes_by_service):
    """One IfcDistributionSystem and one presentation layer per service category.

    Named categories the IFC enum has no word for (irrigation, district cooling…)
    are USERDEFINED with the category as ObjectType, so viewers still list them
    apart and CAD importers put each on its own layer.
    """
    for service, pipes in pipes_by_service.items():
        if not pipes:
            continue
        predefined = distribution_system_type(service)
        system = ifc_file.createIfcDistributionSystem(
            ifcopenshell.guid.new(),
            ifc_run("owner.create_owner_history", file=ifc_file),
            service,
            None,
            service if predefined == "USERDEFINED" else None,
            service,
            predefined,
        )
        ifc_file.createIfcRelAssignsToGroup(
            ifcopenshell.guid.new(), None, None, None, pipes, None, system
        )
        reps = [
            rep
            for pipe in pipes
            if pipe.Representation
            for rep in pipe.Representation.Representations
        ]
        if reps:
            ifc_file.createIfcPresentationLayerAssignment(
                service_layer_name(service), service, reps, None
            )
        log(f"[EXPORT] Service '{service}': {len(pipes)} pipe(s) -> {predefined} system, layer {service_layer_name(service)}")


def add_watermain_barrel_psets(ifc_file, pipe, watermain, outer_diameter_m, total_length_m):
    """Pset_PipeSegmentTypeCommon + Pset_InfraGridWatermain on a pressurised-main barrel."""
    pressure_class = str(watermain.get("pressureClass") or "")
    working_pressure_pa = None
    if pressure_class.upper().startswith("PN"):
        try:
            working_pressure_pa = float(pressure_class[2:]) * 1.0e5  # bar -> Pa
        except ValueError:
            working_pressure_pa = None

    dn_mm = watermain.get("dn")
    reference = " ".join(
        str(x) for x in (watermain.get("systemLabel"), f"DN{dn_mm}" if dn_mm else None, pressure_class or None) if x
    )
    add_custom_property_set(ifc_file, pipe, "Pset_PipeSegmentTypeCommon", {
        "Reference": reference or None,
        "Status": "NEW",
        "NominalDiameter": float(dn_mm) / 1000.0 if dn_mm else None,
        "OuterDiameter": float(outer_diameter_m),
        "WorkingPressure": working_pressure_pa,
    })
    add_custom_property_set(ifc_file, pipe, "Pset_InfraGridWatermain", {
        "System": watermain.get("systemLabel"),
        "SystemCode": watermain.get("system"),
        "Standard": watermain.get("standardRef"),
        "NominalDiameter": dn_mm,
        "PressureClass": pressure_class or None,
        "WallClass": watermain.get("wallClass"),
        "JointType": watermain.get("jointType"),
        "PipeLength": watermain.get("pipeLengthM"),
        "BarrelLength": watermain.get("barrelLengthM"),
        "PipeCount": watermain.get("pipeCount"),
        "RouteLength": round(float(total_length_m), 3),
        "BendPolicy": watermain.get("bendPolicy"),
        "Cover": watermain.get("coverMm"),
        "RouteReference": watermain.get("routeReference"),
        "Service": watermain.get("service"),
    })
    log(f"[PIPE]   ✅ Watermain psets applied ({reference})")


WATERMAIN_FITTING_IFC_CLASSES = {
    "IfcPipeFitting",
    "IfcPipeSegment",
    "IfcValve",
    "IfcFireSuppressionTerminal",
    "IfcFlowMeter",
    "IfcFooting",
    "IfcDistributionChamberElement",
    "IfcDiscreteAccessory",
    "IfcBuildingElementProxy",
}


def add_watermain_fitting_to_ifc(
    ifc_file,
    storey,
    context,
    fitting,
    project_coords=None,
    coordinate_mode="absolute",
    origin_tuple=None,
):
    """Add one watermain fitting / appurtenance as a tessellated distribution element.

    Each catalogue part (bend, tee, taper, valve, hydrant, air valve, dismantling
    joint, thrust block, surface box, valve chamber…) arrives with its LOD 400
    mesh split by colour. The element gets one Body/Tessellation representation
    with a styled IfcTriangulatedFaceSet per colour, the resolver's IFC class and
    predefined type, Pset_InfraGridWatermainFitting, and an IfcDistributionPort
    at every joint face. Ports that share a face with another exported fitting are
    linked with IfcRelConnectsPorts.

    Returns (element, [(port, connected_fitting_id), …]) or (None, []).
    """
    fitting_id = fitting.get("fittingId", "WatermainFitting")
    kind = fitting.get("kind", "fitting")
    description = fitting.get("description") or kind
    ifc_class = fitting.get("ifcClass") or "IfcPipeFitting"
    if ifc_class not in WATERMAIN_FITTING_IFC_CLASSES:
        log(f"[WATERMAIN]   ⚠️ Unknown IFC class {ifc_class} for {kind}; using IfcPipeFitting")
        ifc_class = "IfcPipeFitting"
    predefined_type = fitting.get("predefinedType") or "NOTDEFINED"
    components = fitting.get("components", [])
    ports_data = fitting.get("ports", [])

    log(f"\n[WATERMAIN] Adding fitting: {fitting_id} ({kind}) -> {ifc_class}.{predefined_type}")
    log(f"[WATERMAIN]   {description}; {len(components)} mesh part(s), {len(ports_data)} port(s)")

    origin_tuple = origin_tuple or get_project_origin_tuple(project_coords)

    items = []
    styled = []
    for component in components:
        vertices = component.get("vertices", [])
        indices = component.get("indices", [])
        if len(vertices) < 3 or len(indices) < 3:
            continue
        ifc_vertices = []
        for v in vertices:
            local_x, local_y, local_z = convert_world_to_mode(
                float(v[0]), float(v[1]), float(v[2]), origin_tuple, coordinate_mode
            )
            ifc_vertices.append((local_x, local_z, local_y))  # Y-up -> Z-up
        coord_list = ifc_file.createIfcCartesianPointList3D(ifc_vertices)
        v_count = len(ifc_vertices)
        triangles = []
        for i in range(0, len(indices) - 2, 3):
            a, b, c = int(indices[i]), int(indices[i + 1]), int(indices[i + 2])
            if 0 <= a < v_count and 0 <= b < v_count and 0 <= c < v_count and a != b and b != c and a != c:
                # Flip (a, c, b) to restore outward normals after Y-up -> Z-up reflection (det = -1)
                triangles.append((a + 1, c + 1, b + 1))
        if not triangles:
            continue
        face_set = ifc_file.createIfcTriangulatedFaceSet(coord_list, None, True, triangles, None)
        items.append(face_set)
        styled.append((face_set, component.get("color"), component.get("partName")))

    if not items:
        log(f"[WATERMAIN]   ⚠️ Skipping {fitting_id}: no geometry")
        return None, []

    shape_rep = ifc_file.createIfcShapeRepresentation(context, "Body", "Tessellation", items)
    product_shape = ifc_file.createIfcProductDefinitionShape(None, None, [shape_rep])

    try:
        element = ifc_run(
            "root.create_entity",
            file=ifc_file,
            ifc_class=ifc_class,
            name=fitting_id,
            predefined_type=predefined_type,
        )
    except Exception as e:
        log(f"[WATERMAIN]   ⚠️ {ifc_class}.{predefined_type} rejected ({e}); retrying as IfcPipeFitting.USERDEFINED")
        ifc_class, predefined_type = "IfcPipeFitting", "USERDEFINED"
        element = ifc_run(
            "root.create_entity",
            file=ifc_file,
            ifc_class=ifc_class,
            name=fitting_id,
            predefined_type=predefined_type,
        )
    if predefined_type == "USERDEFINED" and not getattr(element, "ObjectType", None):
        element.ObjectType = kind
    if hasattr(element, "Description"):
        element.Description = description[:255]
    if hasattr(element, "Tag"):
        element.Tag = str(fitting.get("standardRef") or kind)[:255]

    element.ObjectPlacement = _origin_placement(ifc_file)
    element.Representation = product_shape
    assign_to_container(ifc_file, [element], storey)

    for face_set, color_hex, part_name in styled:
        item_name = part_name if isinstance(part_name, str) and part_name else None
        if not color_hex:
            continue
        try:
            style_assignment = _style_assignment_for(ifc_file, color_hex)
            if style_assignment is not None:
                ifc_file.createIfcStyledItem(face_set, [style_assignment], item_name)
        except Exception as e:
            log(f"[WATERMAIN]   ⚠️ WARNING: Could not style part: {e}")

    # Property set — flattened resolver properties, PascalCase keys.
    try:
        pset_values = {
            "FittingId": fitting_id,
            "PolylineId": fitting.get("polylineId"),
            "IfcClass": ifc_class,
            "PredefinedType": predefined_type,
        }
        for key, value in (fitting.get("properties") or {}).items():
            if value is None:
                continue
            pset_values[str(key)[:1].upper() + str(key)[1:]] = value
        add_custom_property_set(ifc_file, element, "Pset_InfraGridWatermainFitting", pset_values)
        fitting_status = ifc_design_status(fitting)
        if kind in (
            "gate-valve",
            "butterfly-valve",
            "non-return-valve",
            "prv",
            "air-valve-single",
            "air-valve-double",
            "washout",
        ):
            add_custom_property_set(ifc_file, element, "Pset_ValveTypeCommon", {
                "Reference": fitting.get("standardRef") or description,
                "Status": fitting_status,
                "Size": float(fitting.get("dn") or 0) / 1000.0 or None,
                "WorkingPressure": _pressure_class_pa(fitting),
            })
        elif ifc_class == "IfcPipeFitting":
            add_custom_property_set(ifc_file, element, "Pset_PipeFittingTypeCommon", {
                "Reference": fitting.get("standardRef") or description,
                "Status": fitting_status,
                "PressureClass": (fitting.get("properties") or {}).get("PressureClass"),
                "PressureRange": _pressure_class_pa(fitting),
            })
    except Exception as e:
        log(f"[WATERMAIN]   ⚠️ WARNING: Could not apply fitting properties: {e}")

    # Distribution ports at every joint face.
    ports = []
    for idx, port_data in enumerate(ports_data):
        try:
            position = port_data.get("position") or [0, 0, 0]
            direction = port_data.get("direction") or [1, 0, 0]
            px, py, pz = convert_world_to_mode(
                float(position[0]), float(position[1]), float(position[2]), origin_tuple, coordinate_mode
            )
            dx, dy, dz = float(direction[0]), float(direction[1]), float(direction[2])
            axis = ifc_file.createIfcDirection((dx, dz, dy))  # Y-up -> Z-up
            ref_dir = ifc_file.createIfcDirection((0.0, 0.0, 1.0)) if abs(dy) < 0.9 else ifc_file.createIfcDirection((1.0, 0.0, 0.0))
            placement = ifc_file.createIfcLocalPlacement(
                None,
                ifc_file.createIfcAxis2Placement3D(
                    ifc_file.createIfcCartesianPoint((px, pz, py)),
                    axis,
                    ref_dir,
                ),
            )
            port = ifc_file.createIfcDistributionPort(
                ifcopenshell.guid.new(),
                None,
                f"{fitting_id}_port{idx + 1}",
                str(port_data.get("kind") or "joint"),
                None,
                placement,
                None,
                "SOURCEANDSINK",  # FlowDirection
                "PIPE",           # PredefinedType (IfcDistributionPortTypeEnum)
                "WATERSUPPLY",    # SystemType (IfcDistributionSystemEnum)
            )
            ifc_file.createIfcRelNests(
                ifcopenshell.guid.new(), None, None, None, element, [port]
            )
            ports.append((port, port_data.get("connectedTo")))
        except Exception as e:
            log(f"[WATERMAIN]   ⚠️ WARNING: Could not create port {idx + 1}: {e}")

    log(f"[WATERMAIN]   ✅ Created {ifc_class} with {len(items)} part(s), {len(ports)} port(s)")
    return element, ports


def _pressure_class_pa(fitting):
    pc = str((fitting.get("properties") or {}).get("PressureClass") or "")
    if pc.upper().startswith("PN"):
        try:
            return float(pc[2:]) * 1.0e5
        except ValueError:
            return None
    return None


def connect_watermain_ports(ifc_file, port_registry):
    """IfcRelConnectsPorts between fittings that share a joint face.

    `port_registry` maps fitting id -> list of (port, connected_fitting_id). Two
    ports are linked once when each names the other's fitting.
    """
    linked = set()
    created = 0
    for fitting_id, ports in port_registry.items():
        for port, other_id in ports:
            if not other_id or other_id not in port_registry:
                continue
            key = tuple(sorted((fitting_id, other_id)))
            if key in linked:
                continue
            match = next(
                (p for p, back in port_registry[other_id] if back == fitting_id),
                None,
            )
            if match is None:
                continue
            ifc_file.createIfcRelConnectsPorts(
                ifcopenshell.guid.new(), None, None, None, port, match, None
            )
            linked.add(key)
            created += 1
    if created:
        log(f"[WATERMAIN] ✅ Connected {created} port pair(s)")
    return created


def add_road_to_ifc(
    ifc_file,
    storey,
    context,
    road_data,
    project_coords=None,
    coordinate_mode="absolute",
    origin_tuple=None,
    progress_callback=None,
    bridge_container=None,
):
    """Add a road to the IFC file with all its components (carriageway, kerbs, footpaths, etc.).
    
    Roads are exported as triangulated meshes (IfcTriangulatedFaceSet) for the carriageway surface,
    and swept solids for kerbs, bedding, haunch, and footpaths.
    
    Expected road_data structure:
    {
        "roadId": "road_1",
        "name": "Main Street",
        "components": [
            {
                "type": "carriageway",  # or "kerb", "footway", "bedding", "haunch"
                "side": "left" | "right" | null,
                "vertices": [[x, y, z], ...],  # Triangle mesh vertices (Y-up)
                "indices": [0, 1, 2, ...],     # Triangle indices
                "color": "#333333"
            },
            {
                "type": "kerb",
                "side": "left",
                "centerline": [[x, y, z], ...],  # Path along kerb
                "profile": {...},  # Cross-section profile
                "color": "#888888"
            },
            ...
        ],
        "centerline": [[x, y, z], ...],  # Road centerline points (Y-up)
        "crossSection": {...}  # Cross-section configuration
    }
    """
    road_id = road_data.get("roadId", "Road")
    road_name = road_data.get("name", road_id)
    components = road_data.get("components", [])
    widening_groups = road_data.get("wideningGroups", [])
    
    log(f"\n[ROAD] Adding road: {road_name}")
    log(f"[ROAD]   Components: {len(components)}")
    
    # Log all component types for debugging
    component_types = [comp.get("type", "unknown") for comp in components]
    type_counts = {}
    for ct in component_types:
        type_counts[ct] = type_counts.get(ct, 0) + 1
    log(f"[ROAD]   Component type breakdown: {type_counts}")
    
    origin_tuple = origin_tuple or get_project_origin_tuple(project_coords)
    
    created_elements = []
    total_components = len(components)
    
    for comp_idx, component in enumerate(components):
        comp_type = component.get("type", "unknown")
        source_type = component.get("sourceType") or ""
        # Legacy payloads tagged markings as carriageway slabs — normalize for export.
        if comp_type == "carriageway" and (
            "road-marking" in source_type or source_type == "raised-table-ramp-arrow"
        ):
            comp_type = "road-marking"
        # Live Render accepts `custom` for unknown mesh types; identify grading by source/feature.
        if (
            comp_type in ("grading", "grading-skirt")
            or component.get("featureType") == "grading"
            or source_type in ("road-grading-skirt", "hardstanding-grading", "grading-skirt")
        ):
            comp_type = "grading"
        comp_side = component.get("side")
        color_hex = component.get("color")
        vertices = component.get("vertices", [])
        indices = component.get("indices", [])
        
        element_name = f"{road_name}_{comp_type}"
        if comp_side:
            element_name += f"_{comp_side}"
        if component.get("wideningGroupId"):
            element_name += f"_{component.get('wideningGroupId')}"
        if component.get("islandId"):
            element_name += f"_{component.get('islandId')}"
        if component.get("sourceType") and comp_type in ("footpath", "verge", "swale", "ditch", "wall", "fence", "hedge", "custom", "widening", "island", "kerb", "bedding", "road-marking", "raised-table", "tactile-paving", "grading") + BRIDGE_COMP_TYPES:
            element_name += f"_{component.get('sourceType')}"
        if component.get("markingId"):
            element_name += f"_{component.get('markingId')}"
        if component.get("raisedTableId"):
            element_name += f"_{component.get('raisedTableId')}"
        if component.get("tactilePavingId"):
            element_name += f"_{component.get('tactilePavingId')}"
        if component.get("bridgeSpanId"):
            element_name += f"_{component.get('bridgeSpanId')}"
        if component.get("gullyId"):
            element_name += f"_{component.get('gullyId')}"
        if component.get("featureId"):
            element_name += f"_{component.get('featureId')}"
        
        log(f"[ROAD]   Component {comp_idx + 1}/{total_components}: {comp_type} ({comp_side or 'center'}) - {len(vertices)} vertices, {len(indices)} indices")
        
        # Update progress every 10 components or at key milestones
        if progress_callback and (comp_idx % 10 == 0 or comp_idx == total_components - 1):
            progress_callback(comp_idx + 1, total_components, f"Processing component {comp_idx + 1}/{total_components}: {comp_type}")

        target_container = (bridge_container or storey) if comp_type in BRIDGE_COMP_TYPES else storey
        
        if comp_type in ("carriageway", "road-marking") or comp_type.startswith("road-marking"):
            # Carriageway and road markings are triangulated meshes
            element = create_road_mesh_element(
                ifc_file, target_container, context,
                element_name, component,
                origin_tuple, coordinate_mode, color_hex,
                comp_type,
            )
            if element:
                created_elements.append(element)
                
        elif comp_type in ("kerb", "footway", "bedding", "haunch"):
            # Triangulated island kerbs (and similar) export as meshes; swept paths use centerline profiles.
            if len(vertices) >= 3 and len(indices) >= 3:
                element = create_road_mesh_element(
                    ifc_file, target_container, context,
                    element_name, component,
                    origin_tuple, coordinate_mode, color_hex,
                    comp_type,
                )
            else:
                element = create_road_swept_element(
                    ifc_file, target_container, context,
                    element_name, component, comp_type,
                    origin_tuple, coordinate_mode, color_hex
                )
            if element:
                created_elements.append(element)
                
        elif comp_type in ("footpath", "verge", "swale", "ditch", "wall", "fence", "hedge", "custom", "widening", "island", "raised-table", "tactile-paving", "grading", "gully", "gully-connection") + BRIDGE_COMP_TYPES:
            # Offset features and widening fold strips are exported as triangulated meshes.
            # They preserve exact geometry including crossfalls, profiles, and layers
            vertices = component.get("vertices", [])
            indices = component.get("indices", [])
            log(f"[ROAD]   Processing {comp_type}: {len(vertices)} vertices, {len(indices) // 3 if indices else 0} triangles")
            
            if len(vertices) < 3 or len(indices) < 3:
                log(f"[ROAD]   ⚠️ {comp_type} has insufficient geometry: {len(vertices)} vertices, {len(indices)} indices")
            else:
                element = create_road_mesh_element(
                    ifc_file, target_container, context,
                    element_name, component,
                    origin_tuple, coordinate_mode, color_hex,
                    comp_type  # Pass component type for appropriate IFC class
                )
                if element:
                    created_elements.append(element)
                    log(f"[ROAD]   ✅ Created {comp_type} element: {element_name}")
                else:
                    log(f"[ROAD]   ⚠️ Failed to create {comp_type} element: {element_name}")
        else:
            log(f"[ROAD]   ⚠️ Unknown component type: {comp_type}")

    if widening_groups:
        log(f"[ROAD]   Adding {len(widening_groups)} widening group metadata records")
        for widening_group in widening_groups:
            group_id = widening_group.get("groupId")
            if not group_id:
                continue
            group_name = f"{road_name}_widening_{group_id}"
            try:
                proxy = ifc_run(
                    "root.create_entity",
                    file=ifc_file,
                    ifc_class="IfcBuildingElementProxy",
                    name=group_name,
                    predefined_type="USERDEFINED",
                )
                placement_point = ifc_file.createIfcCartesianPoint((0.0, 0.0, 0.0))
                proxy.ObjectPlacement = ifc_file.createIfcLocalPlacement(
                    None,
                    ifc_file.createIfcAxis2Placement3D(
                        placement_point,
                        ifc_file.createIfcDirection((0.0, 0.0, 1.0)),
                        ifc_file.createIfcDirection((1.0, 0.0, 0.0)),
                    )
                )
                assign_to_container(ifc_file, [proxy], storey)
                add_custom_property_set(ifc_file, proxy, "Pset_InfraGridWideningGroup", {
                    "RoadId": road_id,
                    "GroupId": group_id,
                    "Side": widening_group.get("side"),
                    "Preset": widening_group.get("preset"),
                    "StartChainage": widening_group.get("startChainage"),
                    "EndChainage": widening_group.get("endChainage"),
                    "MaxOffset": widening_group.get("maxOffset"),
                    "WideningCrossfall": widening_group.get("wideningCrossfall"),
                    "FoldKerbHeight": widening_group.get("foldKerbHeight"),
                    "SurfaceFinish": widening_group.get("surfaceFinish"),
                    "HighQualityGeometry": widening_group.get("highQualityGeometry"),
                    "PointIds": widening_group.get("pointIds", []),
                })
                created_elements.append(proxy)
                log(f"[ROAD]   ✅ Created widening metadata element: {group_name}")
            except Exception as e:
                log(f"[ROAD]   ⚠️ Failed to create widening metadata element {group_name}: {e}")
    
    log(f"[ROAD]   ✅ Road created with {len(created_elements)} elements")
    
    return created_elements


def create_road_mesh_element(
    ifc_file, storey, context,
    element_name, component,
    origin_tuple, coordinate_mode, color_hex,
    comp_type="carriageway",
    is_site_mesh=False,
    skip_container=False,
):
    """Create a triangulated mesh element for road and site components.
    
    Uses IfcTriangulatedFaceSet for accurate mesh representation.
    
    Args:
        comp_type: Component type ('carriageway', 'footpath', 'verge', 'swale', 'ditch', 'wall', 'fence', 'hedge', 'custom', ...)
        is_site_mesh: True when called from add_site_mesh_element_to_ifc so site elements never get Pset_InfraGridRoadComponent
        skip_container: True when the caller aggregates the element into a parent assembly (e.g. IfcStair) instead of spatial containment
    """
    vertices = component.get("vertices", [])
    indices = component.get("indices", [])
    
    log(f"[ROAD]     create_road_mesh_element called for {comp_type}: {len(vertices)} vertices, {len(indices)} indices")
    
    if len(vertices) < 3 or len(indices) < 3:
        log(f"[ROAD]     ⚠️ Insufficient geometry for {element_name}: {len(vertices)} vertices, {len(indices)} indices")
        return None
    
    log(f"[ROAD]     Creating mesh: {len(vertices)} vertices, {len(indices) // 3} triangles, type={comp_type}")
    
    # Convert vertices from Y-up to Z-up (IFC coordinate system)
    ifc_vertices = []
    coord_bounds = {"x": [], "y": [], "z": []}
    for v in vertices:
        # Convert using coordinate mode
        local_x, local_y, local_z = convert_world_to_mode(
            float(v[0]), float(v[1]), float(v[2]),
            origin_tuple, coordinate_mode
        )
        coord_bounds["x"].append(local_x)
        coord_bounds["y"].append(local_y)
        coord_bounds["z"].append(local_z)
        # Y-up to Z-up: [x, z, y] in IFC
        ifc_vertices.append((local_x, local_z, local_y))
    
    # Log coordinate bounds for debugging
    if len(coord_bounds["x"]) > 0:
        log(f"[ROAD]     {comp_type} coordinate bounds (after conversion):")
        log(f"[ROAD]       X: [{min(coord_bounds['x']):.2f}, {max(coord_bounds['x']):.2f}]")
        log(f"[ROAD]       Y: [{min(coord_bounds['y']):.2f}, {max(coord_bounds['y']):.2f}]")
        log(f"[ROAD]       Z: [{min(coord_bounds['z']):.2f}, {max(coord_bounds['z']):.2f}]")
        log(f"[ROAD]       First vertex (IFC): [{ifc_vertices[0][0]:.2f}, {ifc_vertices[0][1]:.2f}, {ifc_vertices[0][2]:.2f}]")
    
    # Create IFC cartesian point list
    coord_list = ifc_file.createIfcCartesianPointList3D(ifc_vertices)
    
    # Create triangle indices (IFC uses 1-based indexing).
    # Converting Y-up (x, y, z) -> Z-up (x, z, y) is a reflection (det = -1), so
    # flip winding (a, c, b) to restore outward normals and positive signed volume.
    v_count = len(ifc_vertices)
    triangles = []
    for i in range(0, len(indices) - 2, 3):
        a, b, c = int(indices[i]), int(indices[i + 1]), int(indices[i + 2])
        if 0 <= a < v_count and 0 <= b < v_count and 0 <= c < v_count and a != b and b != c and a != c:
            triangles.append((a + 1, c + 1, b + 1))

    if not triangles:
        log(f"[ROAD]     ⚠️ No valid triangles for {element_name}")
        return None
    
    # Create triangulated face set
    face_set = ifc_file.createIfcTriangulatedFaceSet(
        coord_list,  # Coordinates
        None,        # Normals (optional)
        None,        # Closed (optional)
        triangles,   # CoordIndex
        None         # PnIndex (optional)
    )
    
    # Create shape representation
    shape_rep = ifc_file.createIfcShapeRepresentation(
        context,
        "Body",
        "Tessellation",
        [face_set]
    )
    
    # Create product definition shape
    product_shape = ifc_file.createIfcProductDefinitionShape(None, None, [shape_rep])
    
    # Determine appropriate IFC4 class based on component type.
    # Double-quoted literals are scanned by src/services/ifcBackendTypeCoverage.test.ts.
    object_type_override = None
    if comp_type == "carriageway":
        ifc_class = "IfcSlab"
        predefined_type = "PAVING"
    elif comp_type == "road-marking" or comp_type.startswith("road-marking"):
        ifc_class = "IfcSlab"
        predefined_type = "PAVING"
    elif comp_type in ("footway", "footpath", "verge", "swale", "ditch", "widening", "hardstanding", "island", "layer"):
        # All surface features use IfcSlab with PAVING in IFC4 for consistent visibility
        ifc_class = "IfcSlab"
        predefined_type = "PAVING"
    elif comp_type in ("aco-channel", "aco-body", "aco-grate", "aco-grate-frame", "aco-grate-bars", "aco-concrete", "bwh-cover", "bwh-saddle"):
        ifc_class = "IfcSlab"
        predefined_type = "PAVING"
    elif comp_type == "raised-table":
        # Raised tables (speed tables / raised junctions) are closed solid add-ons
        # sitting on the carriageway. Export as a paving slab for viewer visibility.
        ifc_class = "IfcSlab"
        predefined_type = "PAVING"
    elif comp_type in ("tactile-paving", "stair-tactile"):
        # Tactile paving surface covering on footways / crossings / islands / stairs.
        ifc_class = "IfcCovering"
        predefined_type = "FLOORING"
    elif comp_type == "bridge-deck":
        ifc_class = "IfcSlab"
        predefined_type = "FLOOR"
    elif comp_type == "bridge-backwall":
        ifc_class = "IfcWall"
        predefined_type = "RETAININGWALL"
    elif comp_type in ("bridge-abutment", "bridge-upstand", "bridge-wingwall"):
        ifc_class = "IfcWall"
        predefined_type = "USERDEFINED"
    elif comp_type in ("bridge-pier", "bridge-column"):
        ifc_class = "IfcColumn"
        predefined_type = "COLUMN"
    elif comp_type == "bridge-railing":
        ifc_class = "IfcRailing"
        predefined_type = "USERDEFINED"
    elif comp_type in ("bridge-girder", "bridge-cap"):
        # Girders and cap beams are load-carrying linear members.
        ifc_class = "IfcBeam"
        predefined_type = "BEAM"
    elif comp_type in ("bridge-girder-haunch", "bridge-shear-key"):
        # Packing and stitch concrete: modelled solids with no structural role
        # of their own, so they ride as generic members rather than beams.
        ifc_class = "IfcMember"
        predefined_type = "USERDEFINED"
    elif comp_type == "bridge-bearing":
        ifc_class = "IfcMechanicalFastener"
        predefined_type = "USERDEFINED"
    elif comp_type in ("bridge-foundation", "bridge-blinding"):
        ifc_class = "IfcFooting"
        predefined_type = "PAD_FOOTING"
    elif comp_type == "bridge-pile":
        ifc_class = "IfcPile"
        predefined_type = "BORED"
    elif comp_type == "bridge-rebar":
        ifc_class = "IfcReinforcingBar"
        predefined_type = "USERDEFINED"
    elif comp_type == "bridge-tendon":
        ifc_class = "IfcTendon"
        predefined_type = "STRAND"
    elif comp_type in ("bridge-arch-rib", "bridge-arch-tie", "bridge-cross-girder", "bridge-box-girder"):
        # Primary load-carrying linear members of the non-girder systems.
        ifc_class = "IfcBeam"
        predefined_type = "BEAM"
    elif comp_type in ("bridge-truss-chord", "bridge-truss-web", "bridge-bracing", "bridge-portal-brace", "bridge-stiffener"):
        ifc_class = "IfcMember"
        predefined_type = "USERDEFINED"
    elif comp_type in ("bridge-pylon", "bridge-tower", "bridge-spandrel-column"):
        ifc_class = "IfcColumn"
        predefined_type = "COLUMN"
    elif comp_type in ("bridge-hanger", "bridge-stay", "bridge-main-cable"):
        # Tension elements. IfcTendon is the closest IFC4 fit for a stay or
        # hanger; the property set carries the diameter and arrangement.
        ifc_class = "IfcTendon"
        predefined_type = "BAR"
    elif comp_type in ("bridge-spandrel-wall", "bridge-headwall", "bridge-culvert"):
        ifc_class = "IfcWall"
        predefined_type = "USERDEFINED"
    elif comp_type in ("bridge-springing", "bridge-anchorage"):
        ifc_class = "IfcFooting"
        predefined_type = "USERDEFINED"
    elif comp_type == "bridge-arch-fill":
        # IfcEarthworksFill is IFC4x3 only; in IFC4 spandrel fill rides as a proxy.
        ifc_class = "IfcBuildingElementProxy"
        predefined_type = "USERDEFINED"
    elif comp_type == "bridge-diaphragm":
        ifc_class = "IfcPlate"
        predefined_type = "USERDEFINED"
    elif comp_type == "bridge-parapet":
        ifc_class = "IfcRailing"
        predefined_type = "GUARDRAIL"
    elif comp_type == "bridge-parapet-plinth":
        ifc_class = "IfcWall"
        predefined_type = "USERDEFINED"
    elif comp_type in ("bridge-parapet-rail", "bridge-parapet-handrail", "bridge-parapet-barrier"):
        # Rails, handrails and vehicle containment run along the deck edge:
        # part of the parapet system, so they stay railings for schedules.
        ifc_class = "IfcRailing"
        predefined_type = "HANDRAIL" if comp_type == "bridge-parapet-handrail" else "GUARDRAIL"
    elif comp_type in ("bridge-parapet-post", "bridge-parapet-infill"):
        # Posts and mesh / panel infill are secondary members of the parapet.
        ifc_class = "IfcMember"
        predefined_type = "POST" if comp_type == "bridge-parapet-post" else "USERDEFINED"
    elif comp_type == "bridge-box-segment-joint":
        # Match-cast segment joint between precast box units.
        ifc_class = "IfcMember"
        predefined_type = "USERDEFINED"
    elif comp_type == "gully":
        # Road gully grate + pot: a drainage chamber unit at the kerb line.
        ifc_class = "IfcDistributionChamberElement"
        predefined_type = "USERDEFINED"
    elif comp_type == "gully-connection":
        # Lateral connection from the gully invert to the storm main.
        ifc_class = "IfcPipeSegment"
        predefined_type = "RIGIDSEGMENT"
    elif comp_type == "bridge-expansion-joint":
        # IfcBearing arrived in IFC4x2; a joint assembly maps to the same
        # fastener class the elastomeric bearings use.
        ifc_class = "IfcMechanicalFastener"
        predefined_type = "USERDEFINED"
    elif comp_type in ("bridge-waterproofing", "bridge-surfacing"):
        ifc_class = "IfcCovering"
        predefined_type = "MEMBRANE" if comp_type == "bridge-waterproofing" else "FLOORING"
    elif comp_type == "bridge-gully":
        ifc_class = "IfcDistributionChamberElement"
        predefined_type = "USERDEFINED"
    elif comp_type in ("bridge-downpipe", "bridge-carrier-drain", "bridge-service-duct"):
        ifc_class = "IfcPipeSegment"
        predefined_type = "RIGIDSEGMENT"
    elif comp_type == "bridge-cable-trough":
        ifc_class = "IfcCableCarrierSegment"
        predefined_type = "CABLETRAYSEGMENT"
    elif comp_type == "bridge-approach-slab":
        ifc_class = "IfcSlab"
        predefined_type = "FLOOR"
    elif comp_type in ("grading", "grading-skirt"):
        # Cut/fill skirts. IfcSlab + PAVING in IFC4; IfcEarthworksFill in IFC4X3.
        ifc_class = "IfcSlab"
        predefined_type = "PAVING"
    elif component.get("sourceType") == "boundary-treatment-coping":
        # Boundary wall coping / capping stone exported as a capping beam (matching wall-coping).
        ifc_class = "IfcBeam"
        predefined_type = "USERDEFINED"
    elif comp_type == "wall":
        ifc_class = "IfcWall"
        predefined_type = (
            "SOLIDWALL"
            if str(component.get("sourceType") or "").startswith("boundary-treatment-")
            else "USERDEFINED"
        )
    elif comp_type == "wall-stem":
        # The retaining structure itself.
        ifc_class = "IfcWall"
        predefined_type = "RETAININGWALL"
    elif comp_type == "wall-footing":
        # A spread footing is a foundation, not part of the wall: anyone querying
        # foundations or ordering the blinding pour needs to find it as one.
        ifc_class = "IfcFooting"
        predefined_type = "STRIP_FOOTING"
    elif comp_type == "wall-pile":
        ifc_class = "IfcPile"
        predefined_type = "BORED"
    elif comp_type == "wall-coping":
        # Capping beam / coping over the crest.
        ifc_class = "IfcBeam"
        predefined_type = "USERDEFINED"
    elif comp_type == "wall-drainage":
        ifc_class = "IfcPipeSegment"
        predefined_type = "RIGIDSEGMENT"
    elif comp_type in ("building-pad", "roadside-building-pad"):
        ifc_class = "IfcSlab"
        predefined_type = "BASESLAB"
    elif comp_type == "roadside-construction-layer":
        ifc_class = "IfcFooting"
        predefined_type = "STRIP_FOOTING"
    elif comp_type in ("building-walls", "building-roof", "building"):
        ifc_class = "IfcBuildingElementProxy"
        predefined_type = "NOTDEFINED"
    elif comp_type in ("roadside-access-path", "roadside-driveway", "roadside-garden"):
        ifc_class = "IfcSlab"
        predefined_type = "PAVING"
    elif comp_type == "roadside-garden-fence":
        ifc_class = "IfcBuildingElementProxy"
        predefined_type = "USERDEFINED"
    elif comp_type in ("parking-marking", "parking-island"):
        # Parking V2: painted bay markings and planted/paved islands ride as
        # paving slabs so every viewer shows them alongside the hardstanding.
        ifc_class = "IfcSlab"
        predefined_type = "PAVING"
    elif comp_type == "parking-island-kerb":
        ifc_class = "IfcSlab"
        predefined_type = "USERDEFINED"
    elif comp_type == "parking-lighting-column":
        ifc_class = "IfcLightFixture"
        predefined_type = "USERDEFINED"
    elif comp_type == "parking-ev-charger":
        ifc_class = "IfcElectricDistributionBoard"
        predefined_type = "USERDEFINED"
    elif comp_type in ("parking-wheel-stop", "parking-bollard", "parking-sign", "parking-furniture"):
        ifc_class = "IfcBuildingElementProxy"
        predefined_type = "NOTDEFINED"
    elif comp_type in ("parking-tree", "scene-prop-tree"):
        ifc_class = "IfcGeographicElement"
        predefined_type = "USERDEFINED"
    elif comp_type in (
        "scene-prop-furniture",
        "scene-prop-vehicle",
        "scene-prop-person",
        "scene-prop-plant",
        "scene-prop-structure",
        "scene-prop",
    ):
        # Props-ribbon furniture, vehicles, people and structures.
        ifc_class = "IfcBuildingElementProxy"
        predefined_type = "NOTDEFINED"
    elif comp_type in (
        "attenuation-tank",
        "attenuation-structure",
        "attenuation-grate",
        "attenuation-cover",
    ):
        ifc_class = "IfcBuildingElementProxy"
        predefined_type = "USERDEFINED"
    elif comp_type == "gulley-pot":
        ifc_class = "IfcFlowTerminal"
        predefined_type = "USERDEFINED"
    elif comp_type == "wavin-uic-chamber":
        ifc_class = "IfcDistributionChamberElement"
        predefined_type = "USERDEFINED"
    elif comp_type in ("stair-flight", "stair-nosing"):
        ifc_class = "IfcStairFlight"
        predefined_type = "STRAIGHT"
    elif comp_type == "stair-landing":
        ifc_class = "IfcSlab"
        predefined_type = "LANDING"
    elif comp_type == "stair-railing":
        ifc_class = "IfcRailing"
        predefined_type = "HANDRAIL"
    elif comp_type == "stair-cheek-wall":
        ifc_class = "IfcWall"
        predefined_type = "USERDEFINED"
    elif comp_type in ("stair-foundation", "stair-subbase"):
        ifc_class = "IfcFooting"
        predefined_type = "STRIP_FOOTING"
    elif comp_type == "stair-lighting":
        ifc_class = "IfcLightFixture"
        predefined_type = "USERDEFINED"
    elif comp_type == "stair-drainage":
        ifc_class = "IfcBuildingElementProxy"
        predefined_type = "USERDEFINED"
    elif comp_type in ("barrel", "culvert-barrel"):
        ifc_class = "IfcPipeSegment"
        predefined_type = "CULVERT"
    elif comp_type == "barrel-roof":
        ifc_class = "IfcSlab"
        predefined_type = "ROOF"
    elif comp_type == "barrel-wall":
        ifc_class = "IfcWall"
        predefined_type = "SOLIDWALL"
    elif comp_type == "barrel-haunch":
        ifc_class = "IfcBeam"
        predefined_type = "USERDEFINED"
    elif comp_type in ("concrete-surround", "footing", "culvert-bedding"):
        ifc_class = "IfcFooting"
        predefined_type = "STRIP_FOOTING"
    elif comp_type in ("inlet-apron", "outlet-apron"):
        ifc_class = "IfcSlab"
        predefined_type = "BASESLAB"
    elif comp_type in (
        "inlet-headwall",
        "outlet-headwall",
        "inlet-wing-left",
        "inlet-wing-right",
        "outlet-wing-left",
        "outlet-wing-right",
        "inlet-cutoff",
        "outlet-cutoff",
        "inlet-flare-cheek",
        "outlet-flare-cheek",
        "inlet-cutwater",
        "outlet-cutwater",
    ):
        ifc_class = "IfcWall"
        predefined_type = "RETAININGWALL"
    elif comp_type in ("inlet-coping", "outlet-coping"):
        ifc_class = "IfcBeam"
        predefined_type = "USERDEFINED"
    elif comp_type in ("inlet-handrail", "outlet-handrail"):
        ifc_class = "IfcRailing"
        predefined_type = "HANDRAIL"
    elif comp_type in ("inlet-grille", "outlet-grille"):
        ifc_class = "IfcBuildingElementProxy"
        predefined_type = "USERDEFINED"
    elif comp_type == "segment-joint":
        ifc_class = "IfcMechanicalFastener"
        predefined_type = "USERDEFINED"
    elif comp_type in (
        "headwall",
        "head-wall",
        "wing-left",
        "wing-right",
        "coping",
        "base-slab",
        "cutoff-wall",
        "grille",
        "handrail",
    ):
        ifc_class = "IfcBuildingElementProxy"
        predefined_type = "USERDEFINED"
    elif comp_type in ("drainage-unit", "drainage-unit-body"):
        ifc_class = "IfcBuildingElementProxy"
        predefined_type = "USERDEFINED"
    elif comp_type in ("signal-head", "signal-board", "signal-aspect"):
        ifc_class = "IfcLightFixture"
        predefined_type = "USERDEFINED"
    elif comp_type in ("traffic-signal", "traffic-signal-column"):
        ifc_class = "IfcColumn"
        predefined_type = "COLUMN"
    elif comp_type.startswith("traffic-signal"):
        ifc_class = "IfcBuildingElementProxy"
        predefined_type = "USERDEFINED"
    elif comp_type in ("electrical-utility-body", "electrical-utility"):
        # Manufacturer IFC/FBX/GLB electrical utilities (EV chargers, CCTV, etc.)
        ifc_class = "IfcBuildingElementProxy"
        predefined_type = "NOTDEFINED"
    elif comp_type == "electrical-conduit-spur":
        ifc_class = "IfcPipeSegment"
        predefined_type = "RIGIDSEGMENT"
    elif comp_type == "duct":
        ifc_class = "IfcDuctSegment"
        predefined_type = "RIGIDSEGMENT"
    elif comp_type == "cable-tray":
        ifc_class = "IfcCableCarrierSegment"
        predefined_type = "CABLETRAYSEGMENT"
    elif comp_type in ("duct-hanger", "cable-tray-hanger"):
        ifc_class = "IfcBuildingElementProxy"
        predefined_type = "NOTDEFINED"
    elif comp_type in ("terrain", "final-surface"):
        ifc_class = "IfcGeographicElement"
        predefined_type = "TERRAIN"
    elif comp_type == "ground-model-stratum":
        ifc_class = "IfcGeographicElement"
        predefined_type = "USERDEFINED"
        object_type_override = "GeotechnicalStratum"
    elif comp_type == "ground-model-borehole":
        ifc_class = "IfcGeographicElement"
        predefined_type = "USERDEFINED"
        object_type_override = "Borehole"
    elif comp_type in ("pipe-flow-arrow", "pipe-gradient-stamp", "pipe-flow-sticker", "chamber-level-sticker"):
        ifc_class = "IfcBuildingElementProxy"
        predefined_type = "USERDEFINED"
    elif comp_type == "bedding" and component.get("sourceType") == "boundary-treatment-footing":
        if component.get("featureType") == "rubber-foot":
            # Temporary Heras / hoarding feet sit on the surface — not a foundation.
            ifc_class = "IfcMember"
            predefined_type = "USERDEFINED"
        else:
            ifc_class = "IfcFooting"
            predefined_type = "PAD_FOOTING" if component.get("featureType") == "post-pads" else "STRIP_FOOTING"
    elif comp_type in ("kerb", "bedding", "haunch"):
        # Explicit IFC4 branch matching swept kerbs/bedding/haunch and dxf3d/ifcClassLayer.ts
        ifc_class = "IfcBuildingElementProxy"
        predefined_type = "USERDEFINED"
    elif comp_type == "fence" and component.get("featureType") == "bollard-string":
        ifc_class = "IfcColumn"
        predefined_type = "COLUMN"
    elif comp_type == "fence" and (
        component.get("featureType") in ("metal-railings", "knee-rail", "vrs-barrier", "pedestrian-guardrail")
        or str(component.get("sourceType") or "").startswith("boundary-treatment-")
    ):
        ifc_class = "IfcRailing"
        predefined_type = "GUARDRAIL" if component.get("featureType") == "vrs-barrier" else (
            "HANDRAIL" if component.get("featureType") == "pedestrian-guardrail" else "GUARDRAIL"
        )
    elif comp_type == "hedge" and str(component.get("sourceType") or "").startswith("boundary-treatment-"):
        ifc_class = "IfcGeographicElement"
        predefined_type = "USERDEFINED"
    elif comp_type in ("fence", "hedge", "custom"):
        # Use IfcSlab for fence/hedge too to ensure visibility (they're surface features)
        # IfcBuildingElementProxy might not render in some viewers
        ifc_class = "IfcSlab"
        predefined_type = "PAVING"
    else:
        # Default fallback
        ifc_class = "IfcSlab"
        predefined_type = "PAVING"

    # Upgrade to native ISO 16739-1:2024 civil infrastructure entities under IFC4X3_ADD2.
    if _is_ifc4x3(ifc_file):
        if comp_type in ("carriageway", "footway", "footpath", "widening", "layer"):
            ifc_class = "IfcPavement"
            predefined_type = "FLEXIBLE"
        elif comp_type in ("island", "raised-table", "hardstanding"):
            ifc_class = "IfcPavement"
            predefined_type = "USERDEFINED"
            object_type_override = comp_type
        elif comp_type in ("kerb", "parking-island-kerb"):
            ifc_class = "IfcKerb"
            predefined_type = "USERDEFINED"
            object_type_override = comp_type
        elif (
            (comp_type in ("bedding", "haunch") and component.get("sourceType") != "boundary-treatment-footing")
            or comp_type == "roadside-construction-layer"
        ):
            ifc_class = "IfcCourse"
            predefined_type = "USERDEFINED"
            object_type_override = comp_type
        elif comp_type in ("grading", "grading-skirt", "bridge-arch-fill"):
            ifc_class = "IfcEarthworksFill"
            predefined_type = "USERDEFINED"
            object_type_override = comp_type
        elif comp_type == "road-marking" or comp_type.startswith("road-marking"):
            # IfcSurfaceFeature requires IfcRelAdheresToElement in IFC4X3; IfcSign.MARKER
            # can be directly contained in IfcRoad with zero schema errors.
            ifc_class = "IfcSign"
            predefined_type = "MARKER"
            object_type_override = comp_type
        elif comp_type == "bridge-bearing":
            ifc_class = "IfcBearing"
            predefined_type = "USERDEFINED"
            object_type_override = comp_type
        elif comp_type == "bridge-approach-slab":
            ifc_class = "IfcSlab"
            predefined_type = "APPROACH_SLAB"
        elif (
            comp_type in ("traffic-signal", "traffic-signal-column", "signal-head", "signal-board", "signal-aspect")
            or comp_type.startswith("traffic-signal")
        ):
            ifc_class = "IfcSignal"
            predefined_type = "USERDEFINED"
            object_type_override = comp_type
        elif comp_type == "parking-sign":
            ifc_class = "IfcSign"
            predefined_type = "USERDEFINED"
            object_type_override = comp_type
        elif comp_type == "ground-model-stratum":
            ifc_class = "IfcGeotechnicalStratum"
            predefined_type = "SOLID"
            object_type_override = None
        elif comp_type == "ground-model-borehole":
            ifc_class = "IfcBorehole"
            predefined_type = None
            object_type_override = None
        elif comp_type == "wavin-uic-chamber":
            ifc_class = "IfcDistributionChamberElement"
            predefined_type = "INSPECTIONCHAMBER"
            object_type_override = None
    
    # Create the element
    try:
        log(f"[ROAD]     Creating IFC element: class={ifc_class}, predefined_type={predefined_type}, name={element_name}")
        create_kwargs = {
            "file": ifc_file,
            "ifc_class": ifc_class,
            "name": element_name,
        }
        if predefined_type is not None:
            create_kwargs["predefined_type"] = predefined_type
        road_element = ifc_run("root.create_entity", **create_kwargs)
        # IFC4/IFC4X3 CorrectPredefinedType: USERDEFINED requires ObjectType.
        if object_type_override and hasattr(road_element, "ObjectType"):
            road_element.ObjectType = object_type_override
        elif getattr(road_element, "PredefinedType", None) == "USERDEFINED" and not getattr(road_element, "ObjectType", None):
            road_element.ObjectType = comp_type
        log(f"[ROAD]     ✅ Created IFC element: {road_element}")
    except Exception as e:
        log(f"[ROAD]     ❌ ERROR creating IFC element: {e}")
        import traceback
        traceback.print_exc()
        return None
    
    # Set placement at origin (geometry is in absolute coordinates)
    try:
        placement = _origin_placement(ifc_file)
        road_element.ObjectPlacement = placement
        road_element.Representation = product_shape
        log(f"[ROAD]     ✅ Set placement and representation")
    except Exception as e:
        log(f"[ROAD]     ❌ ERROR setting placement: {e}")
        import traceback
        traceback.print_exc()
        return None
    
    # Assign to spatial container (unless aggregated into a parent assembly like IfcStair)
    if not skip_container:
        try:
            assign_to_container(ifc_file, [road_element], storey)
            log(f"[ROAD]     ✅ Assigned to storey")
        except Exception as e:
            log(f"[ROAD]     ❌ ERROR assigning to storey: {e}")
            import traceback
            traceback.print_exc()
            # Don't return None here - element is still valid even if container assignment fails
    
    # Apply color if provided
    if color_hex:
        try:
            apply_color_to_element(ifc_file, road_element, color_hex)
            log(f"[ROAD]     ✅ Applied color: {color_hex}")
        except Exception as e:
            log(f"[ROAD]     ⚠️ WARNING: Could not apply color: {e}")

    # Site mesh elements carry their own Pset_InfraGridSiteElement (plus discipline
    # psets such as Pset_InfraGridCulvert / Pset_InfraGridGroundModel / Pset_StairCommon)
    # and must never receive a spurious Pset_InfraGridRoadComponent.
    site_mesh_comp_types = (
        "building-walls", "building-roof", "building", "building-pad", "roadside-building-pad",
        "duct", "duct-hanger", "cable-tray", "cable-tray-hanger", "terrain", "final-surface",
        "ground-model-stratum", "ground-model-borehole", "wavin-uic-chamber",
        "pipe-flow-arrow", "pipe-gradient-stamp", "pipe-flow-sticker",
        "chamber-level-sticker",
        "electrical-utility-body", "electrical-utility", "electrical-conduit-spur",
    )
    if not is_site_mesh and comp_type not in site_mesh_comp_types:
        try:
            add_custom_property_set(ifc_file, road_element, "Pset_InfraGridRoadComponent", {
                "ComponentType": comp_type,
                "SourceType": component.get("sourceType"),
                "Side": component.get("side"),
                "FeatureId": component.get("featureId"),
                "FeatureType": component.get("featureType"),
                "MarkingId": component.get("markingId"),
                "RaisedTableId": component.get("raisedTableId"),
                "BridgeSpanId": component.get("bridgeSpanId"),
                "StartChainage": component.get("startChainage"),
                "EndChainage": component.get("endChainage"),
                "DeckDepth": component.get("deckDepth"),
                "SoffitName": component.get("soffitName"),
                "SoffitLevel": component.get("soffitLevel"),
                "FoundingLevel": component.get("foundingLevel"),
                "WideningGroupId": component.get("wideningGroupId"),
                "WideningPreset": component.get("wideningPreset"),
                "RelatedWideningGroupIds": component.get("relatedWideningGroupIds", []),
            })
            if (
                comp_type in ("grading", "grading-skirt")
                or component.get("featureType") == "grading"
                or component.get("gradingSteps")
                or component.get("gradingRatio") is not None
            ):
                grading_steps = component.get("gradingSteps")
                add_custom_property_set(ifc_file, road_element, "Pset_InfraGridGrading", {
                    "Ratio": component.get("gradingRatio"),
                    "Direction": component.get("gradingDirection"),
                    "MaxDistance": component.get("gradingMaxDistance"),
                    "SteppedInterface": component.get("steppedInterface"),
                    "Steps": json.dumps(grading_steps) if grading_steps else None,
                    "StepCount": len(grading_steps) if isinstance(grading_steps, list) else None,
                })
            if comp_type == "tactile-paving" or component.get("tactilePavingId"):
                add_custom_property_set(ifc_file, road_element, "Pset_InfraGridTactilePaving", {
                    "TactilePavingId": component.get("tactilePavingId"),
                    "Pattern": component.get("tactilePattern"),
                    "TileSizeMm": component.get("tactileTileSizeMm"),
                    "AreaM2": component.get("tactileAreaM2"),
                    "TileCount": component.get("tactileTileCount"),
                    "DepthM": component.get("tactileDepthM"),
                    "WidthM": component.get("tactileWidthM"),
                    "LeftExtentM": component.get("tactileLeftExtentM"),
                    "RightExtentM": component.get("tactileRightExtentM"),
                    "StemWidthM": component.get("tactileStemWidthM"),
                    "StemLengthM": component.get("tactileStemLengthM"),
                    "OrientationMode": component.get("tactileOrientationMode"),
                })
            if component.get("trafficCalming"):
                tc = component.get("trafficCalming") or {}
                add_custom_property_set(ifc_file, road_element, "Pset_InfraGridTrafficCalming", {
                    "FeatureKind": tc.get("featureKind"),
                    "Label": tc.get("label"),
                    "Side": tc.get("side"),
                    "StartChainage": tc.get("startChainage"),
                    "EndChainage": tc.get("endChainage"),
                    "HeightMm": tc.get("heightMm"),
                    "StartRampLengthM": tc.get("startRampLengthM"),
                    "EndRampLengthM": tc.get("endRampLengthM"),
                    "PlateauLengthM": tc.get("plateauLengthM"),
                    "RampProfile": tc.get("rampProfile"),
                    "EntryGradient": tc.get("entryGradient"),
                    "ExitGradient": tc.get("exitGradient"),
                    "SkewAngleDeg": tc.get("skewAngleDeg"),
                    "KerbGapLeftM": tc.get("kerbGapLeftM"),
                    "KerbGapRightM": tc.get("kerbGapRightM"),
                    "LinkedRamps": tc.get("linkedRamps"),
                    "Material": tc.get("material"),
                    "DesignStandard": tc.get("designStandard"),
                    "DesignPresetId": tc.get("designPresetId"),
                    "GroupId": tc.get("groupId"),
                    "RampMarkings": tc.get("rampMarkings"),
                    "PlanAreaM2": tc.get("planAreaM2"),
                    "VolumeM3": tc.get("volumeM3"),
                    "ComplianceStatus": tc.get("complianceStatus"),
                })
            if component.get("boundaryTreatment"):
                bt = component.get("boundaryTreatment") or {}
                add_custom_property_set(ifc_file, road_element, "Pset_InfraGridBoundaryTreatment", {
                    "Kind": bt.get("kind"),
                    "Part": bt.get("part"),
                    "HeightM": bt.get("heightM"),
                    "ThicknessM": bt.get("thicknessM"),
                    "FollowMode": bt.get("followMode"),
                    "BayWidthM": bt.get("bayWidthM"),
                    "StepDropM": bt.get("stepDropM"),
                    "PostSpacingM": bt.get("postSpacingM"),
                    "PostWidthM": bt.get("postWidthM"),
                    "FoundationMode": bt.get("foundationMode"),
                    "FootingWidthM": bt.get("footingWidthM"),
                    "FootingDepthM": bt.get("footingDepthM"),
                    "PostPadWidthM": bt.get("postPadWidthM"),
                    "PostPadDepthM": bt.get("postPadDepthM"),
                    "PostPadShape": bt.get("postPadShape"),
                    "BurialDepthM": bt.get("burialDepthM"),
                    "BaseOffsetM": bt.get("baseOffsetM"),
                    "BollardType": bt.get("bollardType"),
                    "PostSection": bt.get("postSection"),
                    "PostShape": bt.get("postShape"),
                    "InfillStyle": bt.get("infillStyle"),
                    "IsClosedLoop": bt.get("isClosedLoop"),
                })
            if comp_type in BRIDGE_COMP_TYPES:
                add_custom_property_set(ifc_file, road_element, "Pset_InfraGridBridgeElement", {
                    "DeckRecipe": component.get("bridgeDeckRecipe"),
                    "Material": component.get("bridgeMaterial"),
                    "SupportId": component.get("bridgeSupportId"),
                    "SupportKind": component.get("bridgeSupportKind"),
                    "GirderSection": component.get("bridgeGirderSection"),
                    "GirderIndex": component.get("bridgeGirderIndex"),
                    "FoundationType": component.get("bridgeFoundationType"),
                    "PileKind": component.get("bridgePileKind"),
                    "PileCount": component.get("bridgePileCount"),
                    "PileDiameterMm": component.get("bridgePileDiameterMm"),
                    "PileLengthM": component.get("bridgePileLengthM"),
                    "RebarSetId": component.get("bridgeRebarSetId"),
                    "RebarDiameterMm": component.get("bridgeRebarDiameterMm"),
                    "RebarSpacingMm": component.get("bridgeRebarSpacingMm"),
                    "BarCount": component.get("bridgeBarCount"),
                })
        except Exception as e:
            log(f"[ROAD]     ⚠️ WARNING: Could not apply road component properties: {e}")
    elif is_site_mesh and (
        comp_type in ("grading", "grading-skirt")
        or component.get("gradingSteps")
        or component.get("gradingRatio") is not None
    ):
        try:
            grading_steps = component.get("gradingSteps")
            add_custom_property_set(ifc_file, road_element, "Pset_InfraGridGrading", {
                "Ratio": component.get("gradingRatio"),
                "Direction": component.get("gradingDirection"),
                "MaxDistance": component.get("gradingMaxDistance"),
                "SteppedInterface": component.get("steppedInterface"),
                "Steps": json.dumps(grading_steps) if grading_steps else None,
                "StepCount": len(grading_steps) if isinstance(grading_steps, list) else None,
            })
        except Exception as e:
            log(f"[ROAD]     ⚠️ WARNING: Could not apply grading properties: {e}")
    
    log(f"[ROAD]     ✅ Successfully created {comp_type} element: {element_name}")
    return road_element


def create_road_swept_element(
    ifc_file, storey, context,
    element_name, component, comp_type,
    origin_tuple, coordinate_mode, color_hex
):
    """Create a swept solid element for kerbs, footways, bedding, haunch.
    
    Uses extruded segments similar to pipe export for maximum compatibility.
    """
    centerline = component.get("centerline", [])
    profile = component.get("profile", {})
    
    if len(centerline) < 2:
        log(f"[ROAD]     ⚠️ Insufficient centerline points for {element_name}")
        return None
    
    # Convert centerline points to IFC coordinates
    points_ifc = convert_points_yup_to_ifc(centerline, origin_tuple, coordinate_mode)
    
    log(f"[ROAD]     Creating swept solid: {len(points_ifc)} path points")
    
    # Determine profile based on component type
    if comp_type == "kerb":
        # Kerb profile - trapezoidal shape
        kerb_height = profile.get("height", 125) / 1000  # mm to m
        kerb_width = profile.get("width", 125) / 1000
        batter_width = profile.get("batterWidth", 20) / 1000
        
        # Create kerb profile (simplified trapezoid)
        # Profile points in local 2D (perpendicular to path)
        half_width = kerb_width / 2
        profile_points = [
            (-half_width, 0.0),
            (-half_width + batter_width, kerb_height),
            (half_width - batter_width, kerb_height),
            (half_width, 0.0),
            (-half_width, 0.0),  # Close
        ]
        
        ifc_profile_points = [ifc_file.createIfcCartesianPoint(pt) for pt in profile_points]
        polyline = ifc_file.createIfcPolyline(ifc_profile_points)
        profile_def = ifc_file.createIfcArbitraryClosedProfileDef("AREA", None, polyline)
        
    elif comp_type == "footway":
        # Footway - rectangular slab
        footway_width = profile.get("width", 2000) / 1000  # mm to m
        footway_thickness = profile.get("thickness", 50) / 1000
        
        axis_placement = ifc_file.createIfcAxis2Placement2D(
            ifc_file.createIfcCartesianPoint((0.0, 0.0)),
            ifc_file.createIfcDirection((1.0, 0.0)),
        )
        profile_def = ifc_file.createIfcRectangleProfileDef(
            "AREA", None, axis_placement, footway_width, footway_thickness
        )
        
    elif comp_type == "bedding":
        # Bedding - rectangular below kerb
        bedding_width = profile.get("width", 275) / 1000  # kerb + haunch width
        bedding_thickness = profile.get("thickness", 100) / 1000
        
        axis_placement = ifc_file.createIfcAxis2Placement2D(
            ifc_file.createIfcCartesianPoint((0.0, 0.0)),
            ifc_file.createIfcDirection((1.0, 0.0)),
        )
        profile_def = ifc_file.createIfcRectangleProfileDef(
            "AREA", None, axis_placement, bedding_width, bedding_thickness
        )
        
    elif comp_type == "haunch":
        # Haunch - trapezoid behind kerb
        haunch_bottom_width = profile.get("bottomWidth", 150) / 1000
        haunch_top_width = profile.get("topWidth", 100) / 1000
        haunch_height = profile.get("height", 125) / 1000
        
        # Trapezoid profile
        profile_points = [
            (-haunch_bottom_width / 2, 0.0),
            (-haunch_top_width / 2, haunch_height),
            (haunch_top_width / 2, haunch_height),
            (haunch_bottom_width / 2, 0.0),
            (-haunch_bottom_width / 2, 0.0),  # Close
        ]
        
        ifc_profile_points = [ifc_file.createIfcCartesianPoint(pt) for pt in profile_points]
        polyline = ifc_file.createIfcPolyline(ifc_profile_points)
        profile_def = ifc_file.createIfcArbitraryClosedProfileDef("AREA", None, polyline)
    else:
        log(f"[ROAD]     ⚠️ Unknown swept component type: {comp_type}")
        return None
    
    # Create extruded segments between consecutive points (same approach as pipes)
    extruded_solids = []
    
    for i in range(len(points_ifc) - 1):
        pt1 = points_ifc[i]
        pt2 = points_ifc[i + 1]
        
        # Calculate direction vector
        dx = pt2[0] - pt1[0]
        dy = pt2[1] - pt1[1]
        dz = pt2[2] - pt1[2]
        
        # Calculate segment length
        length = math.sqrt(dx*dx + dy*dy + dz*dz)
        
        if length < 0.001:
            continue
        
        # Normalize direction
        dir_x = dx / length
        dir_y = dy / length
        dir_z = dz / length
        
        # Create axis placement at start point
        position = ifc_file.createIfcCartesianPoint(tuple(pt1))
        
        # Calculate reference direction (perpendicular to extrusion)
        if abs(dir_z) < 0.9:
            ref_x = -dir_y
            ref_y = dir_x
            ref_z = 0.0
        else:
            ref_x = dir_z
            ref_y = 0.0
            ref_z = -dir_x
        
        ref_len = math.sqrt(ref_x*ref_x + ref_y*ref_y + ref_z*ref_z)
        if ref_len > 0.001:
            ref_x /= ref_len
            ref_y /= ref_len
            ref_z /= ref_len
        else:
            ref_x, ref_y, ref_z = 1.0, 0.0, 0.0
        
        axis_direction = ifc_file.createIfcDirection((dir_x, dir_y, dir_z))
        ref_direction = ifc_file.createIfcDirection((ref_x, ref_y, ref_z))
        
        axis_placement = ifc_file.createIfcAxis2Placement3D(
            position,
            axis_direction,
            ref_direction
        )
        
        extruded_solid = ifc_file.createIfcExtrudedAreaSolid(
            profile_def,
            axis_placement,
            ifc_file.createIfcDirection((0.0, 0.0, 1.0)),
            length
        )
        
        extruded_solids.append(extruded_solid)
    
    if not extruded_solids:
        log(f"[ROAD]     ⚠️ No valid segments created for {element_name}")
        return None
    
    # Create shape representation
    shape_rep = ifc_file.createIfcShapeRepresentation(
        context,
        "Body",
        "SweptSolid",
        extruded_solids
    )
    
    product_shape = ifc_file.createIfcProductDefinitionShape(None, None, [shape_rep])
    
    # Determine IFC class based on component type
    is_4x3 = _is_ifc4x3(ifc_file)
    if comp_type == "kerb":
        ifc_class = "IfcKerb" if is_4x3 else "IfcBuildingElementProxy"
        predefined_type = "USERDEFINED"
    elif comp_type == "footway":
        if is_4x3:
            ifc_class = "IfcPavement"
            predefined_type = "FLEXIBLE"
        else:
            ifc_class = "IfcSlab"
            predefined_type = "PAVING"
    elif comp_type in ("bedding", "haunch"):
        ifc_class = "IfcCourse" if is_4x3 else "IfcBuildingElementProxy"
        predefined_type = "USERDEFINED"
    else:
        ifc_class = "IfcBuildingElementProxy"
        predefined_type = "USERDEFINED"
    
    # Create element
    element = ifc_run(
        "root.create_entity",
        file=ifc_file,
        ifc_class=ifc_class,
        name=element_name,
        predefined_type=predefined_type,
    )
    if getattr(element, "PredefinedType", None) == "USERDEFINED" and not getattr(element, "ObjectType", None):
        element.ObjectType = comp_type
    
    # Set placement at origin
    placement = _origin_placement(ifc_file)
    element.ObjectPlacement = placement
    element.Representation = product_shape
    
    # Assign to spatial container
    assign_to_container(ifc_file, [element], storey)
    
    # Apply color
    if color_hex:
        apply_color_to_element(ifc_file, element, color_hex)
    
    log(f"[ROAD]     ✅ Created {comp_type} with {len(extruded_solids)} segments")
    
    return element


def add_cable_tray_to_ifc(
    ifc_file,
    storey,
    context,
    tray_data,
    project_coords=None,
    coordinate_mode="absolute",
    origin_tuple=None,
):
    """
    Add cable tray to IFC using swept solid (similar to pipes but with rectangular U-channel profile).
    """
    # Get tray data
    start_point = tray_data.get("startPoint", [0, 0, 0])
    end_point = tray_data.get("endPoint", [0, 0, 0])
    width = tray_data.get("width", 300) / 1000  # mm to meters
    height = tray_data.get("height", 50) / 1000  # mm to meters
    wall_thickness = tray_data.get("wallThickness", 1.5) / 1000  # mm to meters
    bottom_thickness = tray_data.get("bottomThickness", 1.5) / 1000  # mm to meters
    
    tray_id = tray_data.get("trayId", "CableTray")
    utility_type = tray_data.get("utilityType", "")
    is_bend = tray_data.get("isBend", False)
    points = tray_data.get("points", None)
    color_hex = tray_data.get("color", None)
    
    log(f"\n[CABLE TRAY] Adding: {tray_id}")
    log(f"[CABLE TRAY]   Type: {'BEND' if is_bend else 'STRAIGHT'}")
    log(f"[CABLE TRAY]   Width: {width}m, Height: {height}m")
    
    origin_tuple = origin_tuple or get_project_origin_tuple(project_coords)

    # Convert positions using selected mode
    start_ifc = convert_point_yup_to_ifc(start_point, origin_tuple, coordinate_mode)
    end_ifc = convert_point_yup_to_ifc(end_point, origin_tuple, coordinate_mode)
    
    # Create cable tray element
    tray = ifc_run(
        "root.create_entity",
        file=ifc_file,
        ifc_class="IfcCableCarrierSegment",  # Proper IFC class for cable trays
        name=tray_id,
        predefined_type="CABLETRAY",
    )
    
    # Use composite curve approach for U-shaped cable tray (similar to pipe but with 3 parallel "pipes")
    # Create three swept disk solids: bottom + two sides
    if points and len(points) >= 2:
        log(f"[CABLE TRAY]   Creating U-SHAPED SWEPT SOLID with {len(points)} points")
        
        # Convert points to IFC coordinates
        points_ifc = convert_points_yup_to_ifc(points, origin_tuple, coordinate_mode)
        
        # Create polyline curve (centerline of tray)
        # IMPORTANT: IfcCartesianPoint requires tuples, not lists
        ifc_points = [ifc_file.createIfcCartesianPoint(tuple(pt)) for pt in points_ifc]
        polyline = ifc_file.createIfcPolyline(ifc_points)
        
        # For U-channel, create 3 swept disk solids and combine them
        # Bottom: full width
        # Left wall: vertical
        # Right wall: vertical
        
        solids = []
        half_width = width / 2
        
        # 1. Bottom plate (horizontal)
        bottom_points = []
        for pt in points_ifc:
            # Bottom stays at same elevation
            bottom_points.append([pt[0], pt[1], pt[2]])
        
        bottom_ifc_points = [ifc_file.createIfcCartesianPoint(tuple(pt)) for pt in bottom_points]
        bottom_polyline = ifc_file.createIfcPolyline(bottom_ifc_points)
        bottom_solid = ifc_file.createIfcSweptDiskSolid(
            bottom_polyline,
            width,  # Radius (actually width for flat bottom)
            None,
            None,
            None
        )
        solids.append(bottom_solid)
        
        # 2. Left side wall (offset -half_width in X direction)
        left_points = []
        for pt in points_ifc:
            left_points.append([pt[0] - half_width, pt[1], pt[2]])
        
        left_ifc_points = [ifc_file.createIfcCartesianPoint(tuple(pt)) for pt in left_points]
        left_polyline = ifc_file.createIfcPolyline(left_ifc_points)
        left_solid = ifc_file.createIfcSweptDiskSolid(
            left_polyline,
            wall_thickness / 2,  # Radius
            None,
            None,
            None
        )
        solids.append(left_solid)
        
        # 3. Right side wall (offset +half_width in X direction)
        right_points = []
        for pt in points_ifc:
            right_points.append([pt[0] + half_width, pt[1], pt[2]])
        
        right_ifc_points = [ifc_file.createIfcCartesianPoint(tuple(pt)) for pt in right_points]
        right_polyline = ifc_file.createIfcPolyline(right_ifc_points)
        right_solid = ifc_file.createIfcSweptDiskSolid(
            right_polyline,
            wall_thickness / 2,  # Radius
            None,
            None,
            None
        )
        solids.append(right_solid)
        
        # Combine all three solids using Boolean union
        # Start with bottom
        solid = solids[0]
        
        # Note: For simplicity, just use the first solid (bottom plate) for now
        # Full U-channel would require Boolean operations which are complex
        # This will at least show SOMETHING in the viewer
        
        log(f"[CABLE TRAY]   ✅ Creating simplified swept disk solid")
        # Use a thick swept disk to represent the cable tray
        # Use larger of width or height for visibility
        tray_radius = max(width, height) / 3  # Make it substantial but not too large
        solid = ifc_file.createIfcSweptDiskSolid(
            polyline,
            tray_radius,  # Radius for visibility
            None,
            None,
            None
        )
        log(f"[CABLE TRAY]   Tray dimensions: width={width}m, height={height}m")
        log(f"[CABLE TRAY]   Using radius: {tray_radius}m for swept disk")
        log(f"[CABLE TRAY]   Path has {len(points_ifc)} points")
    
    # Set placement at origin (geometry already in target coordinate space)
    origin_point = ifc_file.createIfcCartesianPoint((0.0, 0.0, 0.0))
    z_dir = ifc_file.createIfcDirection((0.0, 0.0, 1.0))
    x_dir = ifc_file.createIfcDirection((1.0, 0.0, 0.0))
    placement = ifc_file.createIfcLocalPlacement(
        None,
        ifc_file.createIfcAxis2Placement3D(origin_point, z_dir, x_dir)
    )
    tray.ObjectPlacement = placement
    
    # Create shape representation
    shape_representation = ifc_file.createIfcShapeRepresentation(
        context,
        "Body",
        "SweptSolid",
        [solid]
    )
    
    product_shape = ifc_file.createIfcProductDefinitionShape(
        None,
        None,
        [shape_representation]
    )
    tray.Representation = product_shape
    
    log(f"[CABLE TRAY]   ✅ Geometry created")
    
    # Assign to spatial container
    assign_to_container(ifc_file, [tray], storey)
    
    # Apply color
    if color_hex:
        apply_color_to_element(ifc_file, tray, color_hex)
    
    log(f"[CABLE TRAY]   ✅ Created successfully")
    return tray


def add_hanger_to_ifc(
    ifc_file,
    storey,
    context,
    hanger_data,
    project_coords=None,
    coordinate_mode="absolute",
    origin_tuple=None,
):
    """
    Add cable tray hanger to IFC - using rotation matrix like chambers.
    Creates crossbar perpendicular to path direction with vertical support rods.
    """
    position = hanger_data.get("position", [0, 0, 0])
    height = hanger_data.get("height", 500) / 1000  # mm to meters
    rod_diameter = hanger_data.get("rodDiameter", 12) / 1000  # mm to meters
    tray_width = hanger_data.get("trayWidth", 300) / 1000  # mm to meters
    crossbar_width = hanger_data.get("crossbarWidth", 41) / 1000  # mm to meters
    crossbar_depth = hanger_data.get("crossbarDepth", 41) / 1000  # mm to meters
    hanger_id = hanger_data.get("hangerId", "Hanger")
    color_hex = hanger_data.get("color", "#888888")
    
    # Rotation in radians (around vertical axis)
    rotation_radians = hanger_data.get("rotation", 0.0) or 0.0
    direction = hanger_data.get("direction", [1, 0, 0])  # Tangent direction
    
    log(f"\n[HANGER] Adding: {hanger_id}")
    log(f"[HANGER]   Position (Y-up): {position}")
    log(f"[HANGER]   Height: {height}m ({height*1000}mm)")
    log(f"[HANGER]   Rod diameter: {rod_diameter}m ({rod_diameter*1000}mm)")
    log(f"[HANGER]   Tray width: {tray_width}m ({tray_width*1000}mm)")
    log(f"[HANGER]   Crossbar width: {crossbar_width}m ({crossbar_width*1000}mm)")
    log(f"[HANGER]   Crossbar depth: {crossbar_depth}m ({crossbar_depth*1000}mm)")
    log(f"[HANGER]   Rotation: {rotation_radians} radians ({math.degrees(rotation_radians):.2f}°)")
    log(f"[HANGER]   Direction: {direction}")
    
    origin_tuple = origin_tuple or get_project_origin_tuple(project_coords)
    pos_ifc = convert_point_yup_to_ifc(position, origin_tuple, coordinate_mode)
    dir_ifc = convert_direction_yup_to_ifc(direction)
    
    # Create hanger element
    hanger = ifc_run(
        "root.create_entity",
        file=ifc_file,
        ifc_class="IfcMechanicalFastener",
        name=hanger_id,
        predefined_type="USERDEFINED",
    )
    
    # Build transformation matrix with rotation (like chambers)
    # Crossbar is perpendicular to path direction, so rotate by 90 degrees + path rotation
    hanger_matrix = np.eye(4)
    
    # Apply rotation around Z-axis (vertical in IFC)
    # Crossbar should be perpendicular to path, so add 90 degrees
    crossbar_rotation = rotation_radians + math.pi / 2
    cos_a = math.cos(crossbar_rotation)
    sin_a = math.sin(crossbar_rotation)
    
    # Rotation around Z-axis in IFC coordinates (X-Y plane)
    hanger_matrix[0, 0] = cos_a
    hanger_matrix[0, 1] = -sin_a
    hanger_matrix[1, 0] = sin_a
    hanger_matrix[1, 1] = cos_a
    
    # Translation at tray position + height (crossbar at top)
    hanger_matrix[0, 3] = pos_ifc[0]  # X
    hanger_matrix[1, 3] = pos_ifc[1]  # Y
    hanger_matrix[2, 3] = pos_ifc[2] + height  # Z (at ceiling)
    
    log(f"[HANGER]   Crossbar rotation: {math.degrees(crossbar_rotation):.2f}° (perpendicular to path)")
    log(f"[HANGER]   Position (IFC Z-up, {coordinate_mode}): X={pos_ifc[0]:.2f}, Y={pos_ifc[1]:.2f}, Z={pos_ifc[2]:.2f}")
    
    # Set placement using matrix
    placement = ifc_run(
        "geometry.edit_object_placement",
        file=ifc_file,
        product=hanger,
        matrix=hanger_matrix,
        is_si=True,
    )
    
    # Set PlacementRelTo=None for absolute coordinates
    if placement and hasattr(placement, 'PlacementRelTo'):
        placement.PlacementRelTo = None
    
    # Create hanger geometry: crossbar + two vertical rods + bottom support
    # All in LOCAL coordinates (will be transformed by matrix)
    # Matrix origin is at CEILING level (pos_ifc[2] + height)
    solids = []
    half_width = tray_width / 2
    rod_radius = rod_diameter / 2
    half_crossbar = crossbar_width / 2  # For centering bars
    
    log(f"[HANGER]   Creating geometry with:")
    log(f"[HANGER]     Tray width: {tray_width*1000:.1f}mm, Half: {half_width*1000:.1f}mm")
    log(f"[HANGER]     Crossbar: {crossbar_width*1000:.1f}mm x {crossbar_depth*1000:.1f}mm")
    log(f"[HANGER]     Rod diameter: {rod_diameter*1000:.1f}mm, Radius: {rod_radius*1000:.1f}mm")
    
    # 1. Top crossbar (horizontal at ceiling, centered vertically)
    # Position so it's centered at Z=0 (ceiling level in local coords)
    crossbar_profile_placement = ifc_file.createIfcAxis2Placement2D(
        ifc_file.createIfcCartesianPoint((0.0, 0.0)),
        ifc_file.createIfcDirection((1.0, 0.0))
    )
    crossbar_profile = ifc_file.createIfcRectangleProfileDef(
        "AREA",
        None,
        crossbar_profile_placement,
        tray_width,  # XDim - exact tray width (not extended)
        crossbar_depth  # YDim
    )
    # Center the crossbar vertically at ceiling
    crossbar_extrusion = ifc_file.createIfcAxis2Placement3D(
        ifc_file.createIfcCartesianPoint((0.0, 0.0, -half_crossbar)),  # Start half below ceiling
        ifc_file.createIfcDirection((0.0, 0.0, 1.0)),
        ifc_file.createIfcDirection((1.0, 0.0, 0.0))
    )
    crossbar_solid = ifc_file.createIfcExtrudedAreaSolid(
        crossbar_profile,
        crossbar_extrusion,
        ifc_file.createIfcDirection((0.0, 0.0, 1.0)),
        crossbar_width  # Extrude upward by full width (centered at 0)
    )
    solids.append(crossbar_solid)
    
    # 2. Left vertical rod (from bottom of top crossbar to top of bottom bar)
    left_rod_points = [
        ifc_file.createIfcCartesianPoint((-half_width, 0.0, -half_crossbar)),  # Bottom of top crossbar
        ifc_file.createIfcCartesianPoint((-half_width, 0.0, -height + half_crossbar))  # Top of bottom bar
    ]
    left_rod_polyline = ifc_file.createIfcPolyline(left_rod_points)
    left_rod_solid = ifc_file.createIfcSweptDiskSolid(left_rod_polyline, rod_radius, None, None, None)
    solids.append(left_rod_solid)
    
    # 3. Right vertical rod
    right_rod_points = [
        ifc_file.createIfcCartesianPoint((half_width, 0.0, -half_crossbar)),  # Bottom of top crossbar
        ifc_file.createIfcCartesianPoint((half_width, 0.0, -height + half_crossbar))  # Top of bottom bar
    ]
    right_rod_polyline = ifc_file.createIfcPolyline(right_rod_points)
    right_rod_solid = ifc_file.createIfcSweptDiskSolid(right_rod_polyline, rod_radius, None, None, None)
    solids.append(right_rod_solid)
    
    # 4. Bottom support bar (at tray level, centered vertically)
    bottom_bar_profile_placement = ifc_file.createIfcAxis2Placement2D(
        ifc_file.createIfcCartesianPoint((0.0, 0.0)),
        ifc_file.createIfcDirection((1.0, 0.0))
    )
    bottom_bar_profile = ifc_file.createIfcRectangleProfileDef(
        "AREA",
        None,
        bottom_bar_profile_placement,
        tray_width,  # XDim - exact tray width (matches top crossbar)
        crossbar_depth  # YDim - same depth as top crossbar
    )
    # Center the bottom bar vertically at tray level
    bottom_bar_extrusion = ifc_file.createIfcAxis2Placement3D(
        ifc_file.createIfcCartesianPoint((0.0, 0.0, -height - half_crossbar)),  # Start half below tray level
        ifc_file.createIfcDirection((0.0, 0.0, 1.0)),
        ifc_file.createIfcDirection((1.0, 0.0, 0.0))
    )
    bottom_bar_solid = ifc_file.createIfcExtrudedAreaSolid(
        bottom_bar_profile,
        bottom_bar_extrusion,
        ifc_file.createIfcDirection((0.0, 0.0, 1.0)),
        crossbar_width  # SAME height as top crossbar
    )
    solids.append(bottom_bar_solid)
    
    # Verify heights in IFC absolute coordinates
    ceiling_z = pos_ifc[2] + height
    tray_z = pos_ifc[2]
    top_bar_top = ceiling_z + half_crossbar
    top_bar_bottom = ceiling_z - half_crossbar
    bottom_bar_top = tray_z + half_crossbar
    bottom_bar_bottom = tray_z - half_crossbar
    rod_length = (top_bar_bottom - bottom_bar_top)
    
    log(f"[HANGER]   Top crossbar: {top_bar_bottom:.3f}m to {top_bar_top:.3f}m (centered at {ceiling_z:.3f}m)")
    log(f"[HANGER]   Bottom bar: {bottom_bar_bottom:.3f}m to {bottom_bar_top:.3f}m (centered at {tray_z:.3f}m)")
    log(f"[HANGER]   Vertical rods: {rod_length:.3f}m ({rod_length*1000:.1f}mm) connecting the bars")
    log(f"[HANGER]   Total height (bar center to bar center): {height:.3f}m ({height*1000:.1f}mm)")
    
    # Create shape representation with all components
    shape_representation = ifc_file.createIfcShapeRepresentation(
        context,
        "Body",
        "SweptSolid",
        solids  # All 4 components
    )
    
    product_shape = ifc_file.createIfcProductDefinitionShape(
        None,
        None,
        [shape_representation]
    )
    hanger.Representation = product_shape
    
    log(f"[HANGER]   ✅ Geometry complete: top bar + 2 rods + bottom bar (all same thickness)")
    
    # Assign to spatial container
    assign_to_container(ifc_file, [hanger], storey)
    
    # Apply color
    if color_hex:
        apply_color_to_element(ifc_file, hanger, color_hex)
    
    log(f"[HANGER]   ✅ Created successfully")
    return hanger


def add_dwg_line_to_ifc(ifc_file, storey, context, line_data, project_coords=None):
    """Add a DWG line as a simple IFC element (IfcBuildingElementProxy with line geometry).
    
    Args:
        ifc_file: IFC file object
        storey: IFC storey element
        context: IFC geometric representation context
        line_data: Dictionary with 'start', 'end', 'layer', 'color' (optional)
        project_coords: Optional project coordinate system info
    
    Returns:
        IFC element representing the line
    """
    start_point = line_data.get("start", [0, 0, 0])
    end_point = line_data.get("end", [0, 0, 0])
    layer_name = line_data.get("layer", "Default")
    color_hex = line_data.get("color", None)
    line_id = line_data.get("id", f"Line_{layer_name}")
    
    log(f"[DWG LINE] Adding line: {line_id}")
    log(f"[DWG LINE]   Start (Y-up): {start_point}")
    log(f"[DWG LINE]   End (Y-up): {end_point}")
    log(f"[DWG LINE]   Layer: {layer_name}")
    
    # Convert Y-up (Three.js) to Z-up (IFC)
    # Input: [x=easting, y=elevation, z=northing]
    # Output: [X=easting, Y=northing, Z=elevation]
    # IMPORTANT: Convert to float explicitly for IfcCartesianPoint
    start_ifc = [float(start_point[0]), float(start_point[2]), float(start_point[1])]
    end_ifc = [float(end_point[0]), float(end_point[2]), float(end_point[1])]
    
    # Create element
    line_element = ifc_run(
        "root.create_entity",
        file=ifc_file,
        ifc_class="IfcBuildingElementProxy",
        name=line_id,
        predefined_type="USERDEFINED",
    )
    
    # Create polyline geometry (simple line)
    ifc_points = [
        ifc_file.createIfcCartesianPoint(tuple(start_ifc)),
        ifc_file.createIfcCartesianPoint(tuple(end_ifc))
    ]
    polyline = ifc_file.createIfcPolyline(ifc_points)
    
    # Create swept disk solid with minimal radius for visibility
    line_radius = 0.01  # 10mm radius for visibility
    swept_solid = ifc_file.createIfcSweptDiskSolid(
        polyline,
        line_radius,
        None,
        None,
        None
    )
    
    # Set placement at origin (geometry is in absolute coordinates)
    origin = ifc_file.createIfcCartesianPoint((0.0, 0.0, 0.0))
    z_dir = ifc_file.createIfcDirection((0.0, 0.0, 1.0))
    x_dir = ifc_file.createIfcDirection((1.0, 0.0, 0.0))
    placement = ifc_file.createIfcLocalPlacement(
        None,
        ifc_file.createIfcAxis2Placement3D(origin, z_dir, x_dir)
    )
    line_element.ObjectPlacement = placement
    
    # Create shape representation
    shape_rep = ifc_file.createIfcShapeRepresentation(
        context,
        "Body",
        "SweptSolid",
        [swept_solid]
    )
    
    product_shape = ifc_file.createIfcProductDefinitionShape(
        None,
        None,
        [shape_rep]
    )
    line_element.Representation = product_shape
    
    # Assign to spatial container
    assign_to_container(ifc_file, [line_element], storey)
    
    # Apply color if provided
    if color_hex:
        apply_color_to_element(ifc_file, line_element, color_hex)
    
    log(f"[DWG LINE]   ✅ Line created successfully")
    return line_element


def add_dwg_polyline_to_ifc(ifc_file, storey, context, polyline_data, project_coords=None):
    """Add a DWG polyline as a simple IFC element (IfcBuildingElementProxy with polyline geometry).
    
    Args:
        ifc_file: IFC file object
        storey: IFC storey element
        context: IFC geometric representation context
        polyline_data: Dictionary with 'vertices', 'layer', 'color' (optional)
        project_coords: Optional project coordinate system info
    
    Returns:
        IFC element representing the polyline
    """
    vertices = polyline_data.get("vertices", [])
    layer_name = polyline_data.get("layer", "Default")
    color_hex = polyline_data.get("color", None)
    polyline_id = polyline_data.get("id", f"Polyline_{layer_name}")
    
    if len(vertices) < 2:
        log(f"[DWG POLYLINE] ⚠️ Skipping polyline with < 2 vertices")
        return None
    
    log(f"[DWG POLYLINE] Adding polyline: {polyline_id}")
    log(f"[DWG POLYLINE]   Vertices: {len(vertices)}")
    log(f"[DWG POLYLINE]   Layer: {layer_name}")
    
    # Convert Y-up (Three.js) to Z-up (IFC)
    # IMPORTANT: Convert to float explicitly for IfcCartesianPoint
    vertices_ifc = []
    for vertex in vertices:
        vertex_ifc = [float(vertex[0]), float(vertex[2]), float(vertex[1])]
        vertices_ifc.append(vertex_ifc)
    
    # Create element
    polyline_element = ifc_run(
        "root.create_entity",
        file=ifc_file,
        ifc_class="IfcBuildingElementProxy",
        name=polyline_id,
        predefined_type="USERDEFINED",
    )
    
    # Create polyline geometry
    ifc_points = [ifc_file.createIfcCartesianPoint(tuple(v)) for v in vertices_ifc]
    polyline = ifc_file.createIfcPolyline(ifc_points)
    
    # Create swept disk solid with minimal radius for visibility
    line_radius = 0.01  # 10mm radius for visibility
    swept_solid = ifc_file.createIfcSweptDiskSolid(
        polyline,
        line_radius,
        None,
        None,
        None
    )
    
    # Set placement at origin (geometry is in absolute coordinates)
    origin = ifc_file.createIfcCartesianPoint((0.0, 0.0, 0.0))
    z_dir = ifc_file.createIfcDirection((0.0, 0.0, 1.0))
    x_dir = ifc_file.createIfcDirection((1.0, 0.0, 0.0))
    placement = ifc_file.createIfcLocalPlacement(
        None,
        ifc_file.createIfcAxis2Placement3D(origin, z_dir, x_dir)
    )
    polyline_element.ObjectPlacement = placement
    
    # Create shape representation
    shape_rep = ifc_file.createIfcShapeRepresentation(
        context,
        "Body",
        "SweptSolid",
        [swept_solid]
    )
    
    product_shape = ifc_file.createIfcProductDefinitionShape(
        None,
        None,
        [shape_rep]
    )
    polyline_element.Representation = product_shape
    
    # Assign to spatial container
    assign_to_container(ifc_file, [polyline_element], storey)
    
    # Apply color if provided
    if color_hex:
        apply_color_to_element(ifc_file, polyline_element, color_hex)
    
    log(f"[DWG POLYLINE]   ✅ Polyline created successfully")
    return polyline_element


def add_connected_path_to_ifc(ifc_file, storey, context, path_data, project_coords=None):
    """Add a connected path (polyline) as an IFC pipe segment with swept solid geometry.
    
    Uses the same approach as pipes - IfcSweptDiskSolid for proper extrusion.
    
    Args:
        ifc_file: IFC file object
        storey: IFC storey element
        context: IFC geometric representation context
        path_data: Dictionary with 'vertices', 'layer', 'color', 'id'
        project_coords: Optional project coordinate system info
    
    Returns:
        IFC element representing the connected path
    """
    vertices = path_data.get("vertices", [])
    layer_name = path_data.get("layer", "Default")
    color_hex = path_data.get("color", None)
    path_id = path_data.get("id", f"Path_{layer_name}")
    
    if len(vertices) < 2:
        log(f"[CONNECTED PATH] ⚠️ Skipping path with < 2 vertices")
        return None
    
    log(f"[CONNECTED PATH] Adding path: {path_id}")
    log(f"[CONNECTED PATH]   Vertices: {len(vertices)}")
    log(f"[CONNECTED PATH]   Layer: {layer_name}")
    
    # Convert Y-up (Three.js) to Z-up (IFC)
    # Input: [x=easting, y=elevation, z=northing]
    # Output: [X=easting, Y=northing, Z=elevation]
    vertices_ifc = []
    for vertex in vertices:
        vertex_ifc = [float(vertex[0]), float(vertex[2]), float(vertex[1])]
        vertices_ifc.append(vertex_ifc)
    
    # Create pipe segment (using same class as regular pipes for consistency)
    path_element = ifc_run(
        "root.create_entity",
        file=ifc_file,
        ifc_class="IfcPipeSegment",
        name=path_id,
        predefined_type="RIGIDSEGMENT",
    )
    
    # Create polyline geometry from ABSOLUTE coordinates
    ifc_points = [ifc_file.createIfcCartesianPoint(tuple(v)) for v in vertices_ifc]
    polyline = ifc_file.createIfcPolyline(ifc_points)
    
    # Create swept disk solid with small radius for visibility (10mm = 0.01m)
    # This creates a pipe-like extrusion along the path
    path_radius = 0.01  # 10mm radius for visibility
    swept_solid = ifc_file.createIfcSweptDiskSolid(
        polyline,      # Directrix (the path in ABSOLUTE world coordinates)
        path_radius,   # Radius
        None,          # InnerRadius (None for solid)
        None,          # StartParam (None = start of curve)
        None           # EndParam (None = end of curve)
    )
    
    # Set placement at origin (geometry is in absolute coordinates)
    origin = ifc_file.createIfcCartesianPoint((0.0, 0.0, 0.0))
    z_dir = ifc_file.createIfcDirection((0.0, 0.0, 1.0))
    x_dir = ifc_file.createIfcDirection((1.0, 0.0, 0.0))
    placement = ifc_file.createIfcLocalPlacement(
        None,  # PlacementRelTo = None for absolute
        ifc_file.createIfcAxis2Placement3D(origin, z_dir, x_dir)
    )
    path_element.ObjectPlacement = placement
    
    # Create shape representation with swept solid
    shape_rep = ifc_file.createIfcShapeRepresentation(
        context,
        "Body",
        "SweptSolid",
        [swept_solid]
    )
    
    product_shape = ifc_file.createIfcProductDefinitionShape(
        None,
        None,
        [shape_rep]
    )
    path_element.Representation = product_shape
    
    # Assign to spatial container
    assign_to_container(ifc_file, [path_element], storey)
    
    # Apply color if provided
    if color_hex:
        apply_color_to_element(ifc_file, path_element, color_hex)
    
    log(f"[CONNECTED PATH]   ✅ Path created successfully with swept solid extrusion")
    return path_element


def export_dwg_lines_to_ifc(connected_paths_data, output_path, project_coords=None):
    """Export connected DWG paths to IFC file using swept solid extrusion.
    
    Args:
        connected_paths_data: List of connected path dictionaries with 'vertices', 'layer', 'color', 'id'
        output_path: Output IFC file path
        project_coords: Optional project coordinate system info
    
    Returns:
        Dictionary with success status and counts
    """
    ifc_file = None
    try:
        path_count = len(connected_paths_data) if connected_paths_data else 0
        log(f"[DWG EXPORT] Starting export with {path_count} connected paths")
        
        project_name = (project_coords or {}).get("name", "DWG Scheme Lines")
        ifc_file, storey, context = create_ifc_file(project_name, project_coords)
        
        # Export connected paths as swept solids
        if connected_paths_data:
            for index, path in enumerate(connected_paths_data, start=1):
                log(f"[DWG EXPORT] Adding connected path {index}/{path_count}")
                add_connected_path_to_ifc(ifc_file, storey, context, path, project_coords)
        
        log(f"[DWG EXPORT] Writing IFC to {output_path}")
        flush_container_assignments(ifc_file)
        ifc_file.write(output_path)
        log("[DWG EXPORT] ✅ Export complete!")
        
        return {
            "success": True,
            "file": output_path,
            "paths_count": path_count,
        }
    
    except Exception as error:
        discard_container_assignments(ifc_file)
        log(f"[DWG EXPORT] ❌ ERROR: {error}")
        import traceback
        traceback.print_exc()
        return {
            "success": False,
            "error": str(error),
        }


def add_light_connection_to_ifc(
    ifc_file,
    storey,
    context,
    connection_data,
    project_coords=None,
    coordinate_mode="absolute",
    origin_tuple=None,
):
    """Add a public lighting connection conduit to the IFC file.
    
    Uses multiple IfcExtrudedAreaSolid segments for maximum viewer compatibility.
    Each segment is a cylinder extruded between consecutive path points.
    """
    
    connection_id = connection_data.get("connectionId", "LightConnection")
    light_id = connection_data.get("lightId", "")
    points = connection_data.get("points", [])
    diameter = connection_data.get("diameter", 50) / 1000  # mm to meters
    radius = diameter / 2
    conduit_type = connection_data.get("conduitType", "single")
    color_hex = connection_data.get("color", "#FFA500")  # Default orange
    
    if not points or len(points) < 2:
        log(f"[LIGHT CONNECTION] ⚠️ Skipping {connection_id} - insufficient points")
        return None
    
    log(f"\n[LIGHT CONNECTION] Adding: {connection_id}")
    log(f"[LIGHT CONNECTION]   Light ID: {light_id}")
    log(f"[LIGHT CONNECTION]   Points: {len(points)}")
    log(f"[LIGHT CONNECTION]   Diameter: {diameter}m")
    log(f"[LIGHT CONNECTION]   Type: {conduit_type}")
    
    origin_tuple = origin_tuple or get_project_origin_tuple(project_coords)
    
    # Convert all points from Y-up (THREE.js) to Z-up (IFC)
    points_ifc = convert_points_yup_to_ifc(points, origin_tuple, coordinate_mode)
    
    if len(points_ifc) < 2:
        log(f"[LIGHT CONNECTION] ⚠️ Skipping {connection_id} - insufficient converted points")
        return None
    
    log(f"[LIGHT CONNECTION]   Start (absolute): {points_ifc[0]}")
    log(f"[LIGHT CONNECTION]   End (absolute): {points_ifc[-1]}")
    
    # Create circular profile for extrusion
    circle_profile = ifc_file.createIfcCircleProfileDef(
        "AREA",  # ProfileType
        None,    # ProfileName
        ifc_file.createIfcAxis2Placement2D(
            ifc_file.createIfcCartesianPoint((0.0, 0.0)),
            None
        ),
        radius   # Radius
    )
    
    def create_circular_arc_points(start_pt, end_pt, center_pt, num_segments=64):
        """Create points along a circular arc for a 90-degree filleted bend.
        
        Args:
            start_pt: Point where arc starts (tuple)
            end_pt: Point where arc ends (tuple)
            center_pt: Center of the arc (corner point)
            num_segments: Number of segments to approximate the arc
        
        Returns:
            List of points along the arc
        """
        # Calculate vectors from center to start and end
        v1 = (start_pt[0] - center_pt[0], start_pt[1] - center_pt[1], start_pt[2] - center_pt[2])
        v2 = (end_pt[0] - center_pt[0], end_pt[1] - center_pt[1], end_pt[2] - center_pt[2])
        
        # Calculate radius (should be same for both)
        r1 = math.sqrt(v1[0]*v1[0] + v1[1]*v1[1] + v1[2]*v1[2])
        r2 = math.sqrt(v2[0]*v2[0] + v2[1]*v2[1] + v2[2]*v2[2])
        radius = (r1 + r2) / 2
        
        if radius < 0.001:
            return [start_pt, end_pt]
        
        # Normalize vectors
        v1_norm = (v1[0]/r1, v1[1]/r1, v1[2]/r1) if r1 > 0.001 else (0, 0, 0)
        v2_norm = (v2[0]/r2, v2[1]/r2, v2[2]/r2) if r2 > 0.001 else (0, 0, 0)
        
        # Calculate angle between vectors (should be ~90 degrees for filleted bends)
        dot = v1_norm[0]*v2_norm[0] + v1_norm[1]*v2_norm[1] + v1_norm[2]*v2_norm[2]
        angle = math.acos(max(-1.0, min(1.0, dot)))
        
        # Create perpendicular vector for arc plane
        cross = (
            v1_norm[1]*v2_norm[2] - v1_norm[2]*v2_norm[1],
            v1_norm[2]*v2_norm[0] - v1_norm[0]*v2_norm[2],
            v1_norm[0]*v2_norm[1] - v1_norm[1]*v2_norm[0]
        )
        cross_len = math.sqrt(cross[0]*cross[0] + cross[1]*cross[1] + cross[2]*cross[2])
        if cross_len < 0.001:
            # Vectors are parallel, use fallback
            return [start_pt, end_pt]
        cross_norm = (cross[0]/cross_len, cross[1]/cross_len, cross[2]/cross_len)
        
        # Sample points along the arc
        arc_points = [start_pt]
        for i in range(1, num_segments):
            t = i / num_segments
            # Interpolate angle
            current_angle = angle * t
            
            # Rotate v1_norm around cross_norm by current_angle
            # Using Rodrigues' rotation formula
            cos_a = math.cos(current_angle)
            sin_a = math.sin(current_angle)
            
            rotated = (
                v1_norm[0]*cos_a + 
                (cross_norm[1]*v1_norm[2] - cross_norm[2]*v1_norm[1])*sin_a +
                cross_norm[0]*(cross_norm[0]*v1_norm[0] + cross_norm[1]*v1_norm[1] + cross_norm[2]*v1_norm[2])*(1-cos_a),
                v1_norm[1]*cos_a + 
                (cross_norm[2]*v1_norm[0] - cross_norm[0]*v1_norm[2])*sin_a +
                cross_norm[1]*(cross_norm[0]*v1_norm[0] + cross_norm[1]*v1_norm[1] + cross_norm[2]*v1_norm[2])*(1-cos_a),
                v1_norm[2]*cos_a + 
                (cross_norm[0]*v1_norm[1] - cross_norm[1]*v1_norm[0])*sin_a +
                cross_norm[2]*(cross_norm[0]*v1_norm[0] + cross_norm[1]*v1_norm[1] + cross_norm[2]*v1_norm[2])*(1-cos_a)
            )
            
            # Scale by radius and add center
            arc_pt = (
                center_pt[0] + rotated[0] * radius,
                center_pt[1] + rotated[1] * radius,
                center_pt[2] + rotated[2] * radius
            )
            arc_points.append(arc_pt)
        
        arc_points.append(end_pt)
        return arc_points
    
    def sample_path_with_catmull_rom(points, num_segments=512):
        """Sample path using Catmull-Rom spline interpolation (same as Three.js uses).
        
        This creates smooth curves through the control points, matching what the 3D viewer shows.
        The control points define the curve shape, and we interpolate smoothly between them.
        """
        if len(points) < 2:
            return points
        if len(points) == 2:
            # Just two points - linear interpolation with many samples
            sampled = [points[0]]
            for i in range(1, num_segments + 1):
                t = i / (num_segments + 1)
                pt = (
                    points[0][0] + (points[1][0] - points[0][0]) * t,
                    points[0][1] + (points[1][1] - points[0][1]) * t,
                    points[0][2] + (points[1][2] - points[0][2]) * t
                )
                sampled.append(pt)
            sampled.append(points[1])
            return sampled
        
        sampled = [points[0]]  # Start with first point
        
        # For each segment between control points, use Catmull-Rom interpolation
        for i in range(len(points) - 1):
            # Get 4 control points for Catmull-Rom (p0, p1, p2, p3)
            # p1 and p2 are the segment endpoints
            p0 = points[max(0, i - 1)]
            p1 = points[i]
            p2 = points[i + 1]
            p3 = points[min(len(points) - 1, i + 2)]
            
            # Detect if this is a bend segment
            v1 = (p1[0] - p0[0], p1[1] - p0[1], p1[2] - p0[2])
            v2 = (p2[0] - p1[0], p2[1] - p1[1], p2[2] - p1[2])
            len1 = math.sqrt(v1[0]*v1[0] + v1[1]*v1[1] + v1[2]*v1[2])
            len2 = math.sqrt(v2[0]*v2[0] + v2[1]*v2[1] + v2[2]*v2[2])
            
            is_bend = False
            if len1 > 0.001 and len2 > 0.001:
                v1_norm = (v1[0]/len1, v1[1]/len1, v1[2]/len1)
                v2_norm = (v2[0]/len2, v2[1]/len2, v2[2]/len2)
                dot = v1_norm[0]*v2_norm[0] + v1_norm[1]*v2_norm[1] + v1_norm[2]*v2_norm[2]
                angle = math.acos(max(-1.0, min(1.0, dot)))
                if angle > math.radians(30) and angle < math.radians(150):
                    is_bend = True
            
            # Use more samples for bends
            samples = num_segments if is_bend else max(64, int(num_segments / 4))
            
            # Sample Catmull-Rom curve between p1 and p2
            for j in range(1, samples + 1):
                t = j / (samples + 1)
                # Catmull-Rom spline formula (centripetal parameterization)
                t2 = t * t
                t3 = t2 * t
                
                x = 0.5 * ((2 * p1[0]) +
                          (-p0[0] + p2[0]) * t +
                          (2 * p0[0] - 5 * p1[0] + 4 * p2[0] - p3[0]) * t2 +
                          (-p0[0] + 3 * p1[0] - 3 * p2[0] + p3[0]) * t3)
                
                y = 0.5 * ((2 * p1[1]) +
                          (-p0[1] + p2[1]) * t +
                          (2 * p0[1] - 5 * p1[1] + 4 * p2[1] - p3[1]) * t2 +
                          (-p0[1] + 3 * p1[1] - 3 * p2[1] + p3[1]) * t3)
                
                z = 0.5 * ((2 * p1[2]) +
                          (-p0[2] + p2[2]) * t +
                          (2 * p0[2] - 5 * p1[2] + 4 * p2[2] - p3[2]) * t2 +
                          (-p0[2] + 3 * p1[2] - 3 * p2[2] + p3[2]) * t3)
                
                sampled.append((x, y, z))
        
        sampled.append(points[-1])  # End with last point
        return sampled
    
    # Sample the curve VERY densely for smooth filleted bends
    # Use adaptive sampling: MANY samples at bends (512), more on straight segments (128)
    # IFC viewers render polylines as faceted, so we need many small segments to approximate smooth curves
    def sample_catmull_rom_adaptive(points, base_samples=32, bend_samples=128):
        """Sample a Catmull-Rom spline through control points with adaptive density at bends."""
        if len(points) < 2:
            return points
        if len(points) == 2:
            return points
        
        sampled = [points[0]]  # Start with first point
        
        # For each segment between control points, sample the curve
        for i in range(len(points) - 1):
            p0 = points[max(0, i - 1)]
            p1 = points[i]
            p2 = points[i + 1]
            p3 = points[min(len(points) - 1, i + 2)]
            
            # Calculate angle change to detect bends
            # Vector from p0 to p1
            v1 = (p1[0] - p0[0], p1[1] - p0[1], p1[2] - p0[2])
            # Vector from p1 to p2
            v2 = (p2[0] - p1[0], p2[1] - p1[1], p2[2] - p1[2])
            # Vector from p2 to p3
            v3 = (p3[0] - p2[0], p3[1] - p2[1], p3[2] - p2[2])
            
            # Calculate lengths
            len1 = math.sqrt(v1[0]*v1[0] + v1[1]*v1[1] + v1[2]*v1[2])
            len2 = math.sqrt(v2[0]*v2[0] + v2[1]*v2[1] + v2[2]*v2[2])
            len3 = math.sqrt(v3[0]*v3[0] + v3[1]*v3[1] + v3[2]*v3[2])
            
            # Normalize vectors
            if len1 > 0.001:
                v1 = (v1[0]/len1, v1[1]/len1, v1[2]/len1)
            if len2 > 0.001:
                v2 = (v2[0]/len2, v2[1]/len2, v2[2]/len2)
            if len3 > 0.001:
                v3 = (v3[0]/len3, v3[1]/len3, v3[2]/len3)
            
            # Calculate angle changes (dot product gives cosine of angle)
            angle1 = math.acos(max(-1.0, min(1.0, v1[0]*v2[0] + v1[1]*v2[1] + v1[2]*v2[2])))
            angle2 = math.acos(max(-1.0, min(1.0, v2[0]*v3[0] + v2[1]*v3[1] + v2[2]*v3[2])))
            
            # Use more samples if there's a significant bend (angle > 15 degrees)
            max_angle = max(angle1, angle2)
            is_bend = max_angle > math.radians(15)
            num_samples = bend_samples if is_bend else base_samples
            
            # Sample the Catmull-Rom curve between p1 and p2
            for j in range(1, num_samples + 1):
                t = j / (num_samples + 1)
                # Catmull-Rom spline formula
                t2 = t * t
                t3 = t2 * t
                
                x = 0.5 * ((2 * p1[0]) +
                          (-p0[0] + p2[0]) * t +
                          (2 * p0[0] - 5 * p1[0] + 4 * p2[0] - p3[0]) * t2 +
                          (-p0[0] + 3 * p1[0] - 3 * p2[0] + p3[0]) * t3)
                
                y = 0.5 * ((2 * p1[1]) +
                          (-p0[1] + p2[1]) * t +
                          (2 * p0[1] - 5 * p1[1] + 4 * p2[1] - p3[1]) * t2 +
                          (-p0[1] + 3 * p1[1] - 3 * p2[1] + p3[1]) * t3)
                
                z = 0.5 * ((2 * p1[2]) +
                          (-p0[2] + p2[2]) * t +
                          (2 * p0[2] - 5 * p1[2] + 4 * p2[2] - p3[2]) * t2 +
                          (-p0[2] + 3 * p1[2] - 3 * p2[2] + p3[2]) * t3)
                
                sampled.append((x, y, z))
        
        sampled.append(points[-1])  # End with last point
        return sampled
    
    def offset_path_xy(pts, half_spacing):
        """Offset a 3D Z-up polyline in plan XY by +half_spacing and -half_spacing with mitred corners."""
        n = len(pts)
        seg_normals = []
        last_normal = (1.0, 0.0)
        for i in range(n - 1):
            dx = pts[i + 1][0] - pts[i][0]
            dy = pts[i + 1][1] - pts[i][1]
            horiz = math.hypot(dx, dy)
            if horiz > 1e-6:
                last_normal = (-dy / horiz, dx / horiz)
            seg_normals.append(last_normal)
        # Back-fill leading vertical segments if any
        for i in range(n - 2, -1, -1):
            dx = pts[i + 1][0] - pts[i][0]
            dy = pts[i + 1][1] - pts[i][1]
            if math.hypot(dx, dy) <= 1e-6 and i + 1 < len(seg_normals):
                seg_normals[i] = seg_normals[i + 1]

        left_pts = []
        right_pts = []
        for i in range(n):
            if i == 0:
                nx, ny = seg_normals[0]
                scale = 1.0
            elif i == n - 1:
                nx, ny = seg_normals[-1]
                scale = 1.0
            else:
                n0 = seg_normals[i - 1]
                n1 = seg_normals[i]
                bx = n0[0] + n1[0]
                by = n0[1] + n1[1]
                blen = math.hypot(bx, by)
                if blen > 1e-6:
                    nx, ny = bx / blen, by / blen
                    dot = nx * n0[0] + ny * n0[1]
                    scale = min(1.0 / max(dot, 0.4), 2.5)
                else:
                    nx, ny = n0
                    scale = 1.0
            off = half_spacing * scale
            p = pts[i]
            left_pts.append((p[0] + nx * off, p[1] + ny * off, p[2]))
            right_pts.append((p[0] - nx * off, p[1] - ny * off, p[2]))
        return [left_pts, right_pts]

    is_double_conduit = str(conduit_type or "single").strip().lower() == "2-conduit"
    if is_double_conduit:
        spacing_mm = connection_data.get("conduitSpacing")
        if spacing_mm is not None and float(spacing_mm) > 0:
            half_spacing = float(spacing_mm) / 2000.0
        else:
            half_spacing = radius * 1.15
        conduit_paths = offset_path_xy(points_ifc, half_spacing)
        log(f"[LIGHT CONNECTION]   2-conduit mode: generating 2 parallel paths (half_spacing={half_spacing:.4f}m)")
    else:
        conduit_paths = [points_ifc]

    # Create circular profile for extrusion (same as pipes)
    circle_profile = ifc_file.createIfcCircleProfileDef(
        "AREA",  # ProfileType
        None,    # ProfileName
        ifc_file.createIfcAxis2Placement2D(
            ifc_file.createIfcCartesianPoint((0.0, 0.0)),
            None
        ),
        radius   # Radius
    )
    
    # Create many small extruded segments between consecutive sampled points
    # This approximates a smooth curve with many short straight segments
    # Similar to pipes but with much higher density for smooth curves
    extruded_solids = []
    segments_created = 0
    total_length = 0.0
    
    # Calculate overlap to eliminate gaps at bends
    overlap = radius * 0.3  # Smaller overlap since we have many segments

    for path_pts in conduit_paths:
        # Use Catmull-Rom spline interpolation (same as Three.js in the 3D viewer)
        # 512 samples for bends ensures smooth curves even in faceted IFC viewers
        sampled_points = sample_path_with_catmull_rom(path_pts, num_segments=512)
        log(f"[LIGHT CONNECTION]   Sampled {len(sampled_points)} points from {len(path_pts)} control points")

        for i in range(len(sampled_points) - 1):
            pt1 = sampled_points[i]
            pt2 = sampled_points[i + 1]
            
            # Calculate direction vector
            dx = pt2[0] - pt1[0]
            dy = pt2[1] - pt1[1]
            dz = pt2[2] - pt1[2]
            
            # Calculate segment length
            length = math.sqrt(dx*dx + dy*dy + dz*dz)
            
            if length < 0.001:
                continue  # Skip zero-length segments
            
            total_length += length
            
            # Normalize direction
            dir_x = dx / length
            dir_y = dy / length
            dir_z = dz / length
            
            # Extend segment to overlap at joints (except at very start and very end)
            start_extension = overlap if i > 0 else 0
            end_extension = overlap if i < len(sampled_points) - 2 else 0
            extended_length = length + start_extension + end_extension
            
            # Offset start point backwards along direction for overlap
            start_pt = [
                pt1[0] - dir_x * start_extension,
                pt1[1] - dir_y * start_extension,
                pt1[2] - dir_z * start_extension
            ]
            
            # Create axis placement at extended start point
            position = ifc_file.createIfcCartesianPoint(tuple(start_pt))
            
            # Calculate reference direction (perpendicular to extrusion)
            # Use cross product with world Z or Y to get a perpendicular vector
            if abs(dir_z) < 0.9:
                # Use Z-axis for cross product
                ref_x = -dir_y
                ref_y = dir_x
                ref_z = 0.0
            else:
                # Use Y-axis for cross product (when direction is mostly vertical)
                ref_x = dir_z
                ref_y = 0.0
                ref_z = -dir_x
            
            # Normalize reference direction
            ref_len = math.sqrt(ref_x*ref_x + ref_y*ref_y + ref_z*ref_z)
            if ref_len > 0.001:
                ref_x /= ref_len
                ref_y /= ref_len
                ref_z /= ref_len
            else:
                ref_x, ref_y, ref_z = 1.0, 0.0, 0.0
            
            # Create axis placement with extrusion direction as Z-axis
            axis_direction = ifc_file.createIfcDirection((dir_x, dir_y, dir_z))
            ref_direction = ifc_file.createIfcDirection((ref_x, ref_y, ref_z))
            
            axis_placement = ifc_file.createIfcAxis2Placement3D(
                position,
                axis_direction,  # Z-axis (extrusion direction)
                ref_direction    # X-axis (reference direction)
            )
            
            # Create extruded area solid with extended length to close gaps
            extruded_solid = ifc_file.createIfcExtrudedAreaSolid(
                circle_profile,
                axis_placement,
                ifc_file.createIfcDirection((0.0, 0.0, 1.0)),  # Extrude along local Z
                extended_length
            )
            
            extruded_solids.append(extruded_solid)
            segments_created += 1
    
    if not extruded_solids:
        log(f"[LIGHT CONNECTION] ⚠️ No valid segments created for {connection_id}")
        return None
    
    log(f"[LIGHT CONNECTION]   Created {segments_created} extruded segments (total length: {total_length:.3f}m)")
    
    # Create the IFC element - use IfcPipeSegment for compatibility
    conduit = ifc_run(
        "root.create_entity",
        file=ifc_file,
        ifc_class="IfcPipeSegment",
        name=f"Light Connection {connection_id}",
        predefined_type="RIGIDSEGMENT",
    )
    
    # Set placement at origin (geometry is in absolute coordinates)
    placement = _origin_placement(ifc_file)
    conduit.ObjectPlacement = placement
    
    # Create shape representation with all extruded solids
    # Many small segments approximate a smooth curve
    shape_rep = ifc_file.createIfcShapeRepresentation(
        context,
        "Body",
        "SweptSolid",
        extruded_solids  # Many small segments for smooth curve approximation
    )
    
    # Create product definition shape
    product_shape = ifc_file.createIfcProductDefinitionShape(
        None,
        None,
        [shape_rep]
    )
    
    # Assign representation to conduit
    conduit.Representation = product_shape
    
    # Assign to spatial container
    assign_to_container(ifc_file, [conduit], storey)
    
    # Apply color if provided
    if color_hex:
        apply_color_to_element(ifc_file, conduit, color_hex)
    
    log(f"[LIGHT CONNECTION]   ✅ Created successfully with {segments_created} segments approximating smooth curve")
    
    return conduit


def create_sign_geometry(
    ifc_file,
    sign_config,
    pos_x, pos_y, pos_z,
    pole_height,
    pole_diameter,
    rotation
):
    """
    Create sign geometry (plate, border, straps, mounting hardware).
    
    Args:
        ifc_file: The IFC file object
        sign_config: Sign configuration dictionary
        pos_x, pos_y, pos_z: Pole base position in IFC coordinates
        pole_height: Height of the pole in meters
        pole_diameter: Diameter of the pole in meters
        rotation: Rotation around vertical axis in radians
    
    Returns:
        List of IFC solid geometry objects
    """
    solids = []
    
    # Extract sign configuration
    shape = sign_config.get('shape', 'rectangular')
    width_mm = sign_config.get('width', 600)
    height_mm = sign_config.get('height', 400)
    diameter_mm = sign_config.get('diameter', 600)
    thickness_mm = sign_config.get('thickness', 3)
    mount_height_mm = sign_config.get('mountHeight', 0)
    
    # Border configuration
    border_width_mm = sign_config.get('borderWidth', 20)
    
    # Convert to meters
    thickness = thickness_mm / 1000
    mount_height = mount_height_mm / 1000
    border_width = border_width_mm / 1000
    pole_radius = pole_diameter / 2
    
    # Calculate sign dimensions based on shape
    if shape == 'circular':
        sign_width = diameter_mm / 1000
        sign_height = diameter_mm / 1000
    elif shape == 'square':
        sign_width = width_mm / 1000
        sign_height = width_mm / 1000
    else:  # rectangular or custom
        sign_width = width_mm / 1000
        sign_height = height_mm / 1000
    
    log(f"[SIGN] Creating sign: shape={shape}, size={sign_width*1000:.0f}x{sign_height*1000:.0f}mm, thickness={thickness*1000:.0f}mm")
    
    # Calculate sign center position
    # Sign is mounted at top of pole, offset by mount_height
    # Sign top edge is at pole_height - mount_height, center is half sign height below that
    sign_center_z = pos_z + pole_height - mount_height - sign_height / 2
    
    # Sign is positioned in front of pole
    # The sign plate back surface touches the pole front surface
    # sign_offset_from_pole is the distance from pole center to plate center
    sign_offset_from_pole = pole_radius + thickness / 2
    
    # NOTE: We don't pre-calculate sign_center_x/y here because the offset
    # is applied in the plate_placement below using extrude_dir
    
    log(f"[SIGN] Pole position: ({pos_x:.3f}, {pos_y:.3f}, {pos_z:.3f})")
    
    # === SIGN PLATE (skip for custom shapes - they only have SVG geometry) ===
    if shape == 'custom':
        plate_profile = None
        log(f"[SIGN] Custom shape - skipping sign plate (SVG geometry only)")
    elif shape == 'circular':
        # Circular sign plate
        plate_profile = ifc_file.createIfcCircleProfileDef(
            "AREA", None,
            ifc_file.createIfcAxis2Placement2D(
                ifc_file.createIfcCartesianPoint((0.0, 0.0)), None
            ),
            sign_width / 2
        )
    else:
        # Rectangular/square sign plate
        plate_profile = ifc_file.createIfcRectangleProfileDef(
            "AREA", None,
            ifc_file.createIfcAxis2Placement2D(
                ifc_file.createIfcCartesianPoint((0.0, 0.0)), None
            ),
            sign_width, sign_height
        )
    
    # Sign plate is oriented facing outward from pole
    # In Three.js (Y-up): sign faces +Z direction, then rotated around Y axis
    # rotation = 0 means facing +Z (Three.js) = -Y (IFC after Y-up to Z-up conversion)
    # rotation = π/2 means facing +X (Three.js) = +X (IFC)
    # 
    # Three.js to IFC coordinate conversion:
    #   Three.js +X = IFC +X
    #   Three.js +Y = IFC +Z  
    #   Three.js +Z = IFC -Y
    #
    # In Three.js, rotating around Y by 'rotation' radians:
    #   forward direction = (sin(rotation), 0, cos(rotation))
    # Converting to IFC:
    #   forward direction = (sin(rotation), -cos(rotation), 0)
    #
    # But wait - the sign faces +Z in Three.js local coords, then the whole group rotates.
    # So the world-space forward direction in Three.js is (sin(rotation), 0, cos(rotation))
    # In IFC this becomes (sin(rotation), -cos(rotation), 0)
    
    # Direction the sign faces (outward from sign face).
    # The sign's face normal is the group's local +Z, whereas the light arm is
    # the group's local +X. The arm export uses (cos, sin) and is known-correct,
    # so the sign face (90 deg from the arm) must be (sin, -cos). Using (cos, sin)
    # here — as the rotationally-symmetric baseplate does — left every sign 90 deg
    # off from how it is modelled.
    extrude_dir_x = math.sin(rotation)
    extrude_dir_y = -math.cos(rotation)
    
    # Perpendicular direction (left/right on sign face) = the sign's local +X,
    # which matches the arm heading (cos, sin).
    perp_dir_x = math.cos(rotation)
    perp_dir_y = math.sin(rotation)
    
    log(f"[SIGN] Rotation: {rotation:.4f} rad ({math.degrees(rotation):.1f} deg)")
    log(f"[SIGN] Extrude direction (sign faces): ({extrude_dir_x:.3f}, {extrude_dir_y:.3f})")
    log(f"[SIGN] Perpendicular direction (left/right): ({perp_dir_x:.3f}, {perp_dir_y:.3f})")
    
    # Plate placement - back of plate touches pole surface
    # Position is at the back of the plate (pole surface), then extrude outward by thickness
    # 
    # For IfcAxis2Placement3D:
    #   - Axis (Z) = extrude direction (outward from sign face)
    #   - RefDirection (X) = perpendicular direction in horizontal plane
    #   - Y = derived from Z cross X = should point upward
    #
    # For a vertical sign profile (width x height):
    #   - Profile X = left/right on sign = perpendicular direction (horizontal)
    #   - Profile Y = up/down on sign = should be vertical (0, 0, 1)
    #
    # To get profile Y pointing up, we need RefDirection to be horizontal
    plate_placement = ifc_file.createIfcAxis2Placement3D(
        ifc_file.createIfcCartesianPoint((
            pos_x + extrude_dir_x * pole_radius,
            pos_y + extrude_dir_y * pole_radius,
            sign_center_z
        )),
        ifc_file.createIfcDirection((extrude_dir_x, extrude_dir_y, 0.0)),  # Z-axis = extrude direction (outward)
        ifc_file.createIfcDirection((perp_dir_x, perp_dir_y, 0.0))  # X-axis = perpendicular (left/right, horizontal)
    )
    
    log(f"[SIGN] Plate placement: ({pos_x + extrude_dir_x * pole_radius:.3f}, {pos_y + extrude_dir_y * pole_radius:.3f}, {sign_center_z:.3f})")
    
    # Only create plate solid for non-custom shapes
    if plate_profile is not None:
        plate_solid = ifc_file.createIfcExtrudedAreaSolid(
            plate_profile, plate_placement,
            ifc_file.createIfcDirection((0.0, 0.0, 1.0)),  # Extrude along local Z
            thickness
        )
        solids.append(plate_solid)
        log(f"[SIGN] Added sign plate")
    
    # === SVG GEOMETRY (extracted shapes from SVG) ===
    # These are returned separately with colors for individual element creation
    svg_shapes_with_colors = []  # List of (solid, color) tuples
    
    export_geometry = sign_config.get('exportGeometry', [])
    if export_geometry:
        log(f"[SIGN] Processing {len(export_geometry)} SVG shapes for export")
        
        svg_solids_created = 0
        for geom_idx, geom in enumerate(export_geometry):
            vertices = geom.get('vertices', [])
            holes = geom.get('holes', [])
            color = geom.get('color', '#000000')
            z_offset = geom.get('zOffset', 0)
            depth = geom.get('depth', 0.001)
            
            if len(vertices) < 3:
                continue
            
            try:
                # Create IFC polygon profile from vertices
                # Vertices are in meters, relative to sign center (X = horizontal, Y = vertical on sign face)
                
                # Calculate the sign face position (front of sign plate)
                sign_face_offset = pole_radius + thickness + z_offset + 0.0001  # Slightly in front of plate
                
                # Transform 2D sign-local coordinates to 3D IFC coordinates
                # Sign local: X = left/right on sign, Y = up/down on sign
                # IFC: X = east, Y = north, Z = up
                # The sign faces outward from pole in the direction of rotation
                
                # Use the perpendicular direction calculated earlier (left/right on sign face)
                perp_x = perp_dir_x
                perp_y = perp_dir_y
                
                # Create 2D points for the profile
                # We need to transform sign-local (vx, vy) to a 2D profile plane
                # The profile plane has:
                #   - X axis = perpendicular direction (left/right on sign)
                #   - Y axis = Z direction (up/down on sign)
                # 
                # Note: SVG coordinates have Y pointing down, but the profile Y should point up
                # The exportGeometry from Three.js should already have correct orientation
                ifc_points = []
                for vx, vy in vertices:
                    # vx = horizontal position on sign (left/right)
                    # vy = vertical position on sign (up/down)
                    # In the profile's 2D coordinate system:
                    ifc_points.append(ifc_file.createIfcCartesianPoint((float(vx), float(vy))))
                
                # Close the polyline
                if ifc_points:
                    ifc_points.append(ifc_points[0])
                
                # Create polyline for outer boundary
                outer_polyline = ifc_file.createIfcPolyline(ifc_points)
                
                # Create profile (with or without holes)
                if holes and len(holes) > 0:
                    # Create hole curves
                    hole_curves = []
                    for hole in holes:
                        if len(hole) >= 3:
                            hole_points = [ifc_file.createIfcCartesianPoint((float(hx), float(hy))) for hx, hy in hole]
                            hole_points.append(hole_points[0])  # Close
                            hole_polyline = ifc_file.createIfcPolyline(hole_points)
                            hole_curves.append(hole_polyline)
                    
                    if hole_curves:
                        # Use IfcArbitraryProfileDefWithVoids for shapes with holes
                        svg_profile = ifc_file.createIfcArbitraryProfileDefWithVoids(
                            "AREA", None, outer_polyline, hole_curves
                        )
                    else:
                        svg_profile = ifc_file.createIfcArbitraryClosedProfileDef(
                            "AREA", None, outer_polyline
                        )
                else:
                    # Simple closed profile without holes
                    svg_profile = ifc_file.createIfcArbitraryClosedProfileDef(
                        "AREA", None, outer_polyline
                    )
                
                # Placement for the SVG shape - on the sign face
                # The profile is defined in a plane where:
                #   - Local X = perpendicular to extrude (left/right on sign)
                #   - Local Y = up (Z in IFC)
                # Position is at sign center, on the front face
                svg_placement = ifc_file.createIfcAxis2Placement3D(
                    ifc_file.createIfcCartesianPoint((
                        pos_x + extrude_dir_x * sign_face_offset,
                        pos_y + extrude_dir_y * sign_face_offset,
                        sign_center_z
                    )),
                    # Z-axis of placement = extrude direction (outward from sign)
                    ifc_file.createIfcDirection((extrude_dir_x, extrude_dir_y, 0.0)),
                    # X-axis of placement = perpendicular (left/right on sign)
                    ifc_file.createIfcDirection((perp_x, perp_y, 0.0))
                )
                
                # Create extruded solid - extrude along the placement's Z axis (which is outward)
                svg_solid = ifc_file.createIfcExtrudedAreaSolid(
                    svg_profile, svg_placement,
                    ifc_file.createIfcDirection((0.0, 0.0, 1.0)),  # Extrude along local Z
                    depth
                )
                # Store with color for separate element creation
                svg_shapes_with_colors.append((svg_solid, color))
                svg_solids_created += 1
                
            except Exception as e:
                log(f"[SIGN] Warning: Failed to create SVG shape {geom_idx}: {e}")
                continue
        
        log(f"[SIGN] Created {svg_solids_created} SVG geometry solids with colors")
    else:
        log(f"[SIGN] No exportGeometry found - sign will have plate only")
    
    # === SIGN BORDER (if configured) ===
    if border_width > 0.001 and shape != 'custom':
        if shape == 'circular':
            # Ring border for circular sign
            outer_radius = sign_width / 2
            inner_radius = outer_radius - border_width
            
            # Create ring using two circles (outer - inner)
            # For simplicity, create as a thin cylinder at the edge
            border_profile = ifc_file.createIfcCircleProfileDef(
                "AREA", None,
                ifc_file.createIfcAxis2Placement2D(
                    ifc_file.createIfcCartesianPoint((0.0, 0.0)), None
                ),
                outer_radius
            )
            
            border_placement = ifc_file.createIfcAxis2Placement3D(
                ifc_file.createIfcCartesianPoint((
                    pos_x + extrude_dir_x * (pole_radius + thickness),
                    pos_y + extrude_dir_y * (pole_radius + thickness),
                    sign_center_z
                )),
                ifc_file.createIfcDirection((extrude_dir_x, extrude_dir_y, 0.0)),
                ifc_file.createIfcDirection((perp_dir_x, perp_dir_y, 0.0))
            )
            
            border_solid = ifc_file.createIfcExtrudedAreaSolid(
                border_profile, border_placement,
                ifc_file.createIfcDirection((0.0, 0.0, 1.0)),
                thickness * 0.2  # Thin border layer
            )
            solids.append(border_solid)
        else:
            # Frame border for rectangular/square sign
            # Create as 4 thin boxes around the edge
            frame_thickness = thickness * 1.2
            
            # Top border
            top_profile = ifc_file.createIfcRectangleProfileDef(
                "AREA", None,
                ifc_file.createIfcAxis2Placement2D(
                    ifc_file.createIfcCartesianPoint((0.0, 0.0)), None
                ),
                sign_width, border_width
            )
            top_placement = ifc_file.createIfcAxis2Placement3D(
                ifc_file.createIfcCartesianPoint((
                    pos_x + extrude_dir_x * (pole_radius + thickness * 0.6),
                    pos_y + extrude_dir_y * (pole_radius + thickness * 0.6),
                    sign_center_z + (sign_height - border_width) / 2
                )),
                ifc_file.createIfcDirection((extrude_dir_x, extrude_dir_y, 0.0)),
                ifc_file.createIfcDirection((perp_dir_x, perp_dir_y, 0.0))
            )
            top_solid = ifc_file.createIfcExtrudedAreaSolid(
                top_profile, top_placement,
                ifc_file.createIfcDirection((0.0, 0.0, 1.0)),
                frame_thickness
            )
            solids.append(top_solid)
            
            # Bottom border
            bottom_placement = ifc_file.createIfcAxis2Placement3D(
                ifc_file.createIfcCartesianPoint((
                    pos_x + extrude_dir_x * (pole_radius + thickness * 0.6),
                    pos_y + extrude_dir_y * (pole_radius + thickness * 0.6),
                    sign_center_z - (sign_height - border_width) / 2
                )),
                ifc_file.createIfcDirection((extrude_dir_x, extrude_dir_y, 0.0)),
                ifc_file.createIfcDirection((perp_dir_x, perp_dir_y, 0.0))
            )
            bottom_solid = ifc_file.createIfcExtrudedAreaSolid(
                top_profile, bottom_placement,
                ifc_file.createIfcDirection((0.0, 0.0, 1.0)),
                frame_thickness
            )
            solids.append(bottom_solid)
            
            # Left border
            side_profile = ifc_file.createIfcRectangleProfileDef(
                "AREA", None,
                ifc_file.createIfcAxis2Placement2D(
                    ifc_file.createIfcCartesianPoint((0.0, 0.0)), None
                ),
                border_width, sign_height - 2 * border_width
            )
            
            # Calculate left position (negative perpendicular direction)
            side_offset = (sign_width - border_width) / 2
            left_offset_x = -perp_dir_x * side_offset
            left_offset_y = -perp_dir_y * side_offset
            
            left_placement = ifc_file.createIfcAxis2Placement3D(
                ifc_file.createIfcCartesianPoint((
                    pos_x + extrude_dir_x * (pole_radius + thickness * 0.6) + left_offset_x,
                    pos_y + extrude_dir_y * (pole_radius + thickness * 0.6) + left_offset_y,
                    sign_center_z
                )),
                ifc_file.createIfcDirection((extrude_dir_x, extrude_dir_y, 0.0)),
                ifc_file.createIfcDirection((perp_dir_x, perp_dir_y, 0.0))
            )
            left_solid = ifc_file.createIfcExtrudedAreaSolid(
                side_profile, left_placement,
                ifc_file.createIfcDirection((0.0, 0.0, 1.0)),
                frame_thickness
            )
            solids.append(left_solid)
            
            # Right border (positive perpendicular direction)
            right_offset_x = perp_dir_x * side_offset
            right_offset_y = perp_dir_y * side_offset
            
            right_placement = ifc_file.createIfcAxis2Placement3D(
                ifc_file.createIfcCartesianPoint((
                    pos_x + extrude_dir_x * (pole_radius + thickness * 0.6) + right_offset_x,
                    pos_y + extrude_dir_y * (pole_radius + thickness * 0.6) + right_offset_y,
                    sign_center_z
                )),
                ifc_file.createIfcDirection((extrude_dir_x, extrude_dir_y, 0.0)),
                ifc_file.createIfcDirection((perp_dir_x, perp_dir_y, 0.0))
            )
            right_solid = ifc_file.createIfcExtrudedAreaSolid(
                side_profile, right_placement,
                ifc_file.createIfcDirection((0.0, 0.0, 1.0)),
                frame_thickness
            )
            solids.append(right_solid)
        
        log(f"[SIGN] Added sign border")
    
    # Return both the main solids (plate, border, straps) and the colored SVG shapes
    return solids, svg_shapes_with_colors


def _create_tapered_frustum_face_set(
    ifc_file,
    pos_x,
    pos_y,
    pos_z,
    height,
    bottom_radius,
    top_radius,
    num_segments=24,
):
    """Build a closed tapered cylindrical frustum as an IfcTriangulatedFaceSet with outward normals."""
    z0 = float(pos_z)
    z1 = float(pos_z) + float(height)
    r0 = max(float(bottom_radius), 1e-4)
    r1 = max(float(top_radius), 1e-4)
    cx = float(pos_x)
    cy = float(pos_y)
    n = max(8, int(num_segments))

    vertices = []
    # 1..n: bottom ring
    for i in range(n):
        theta = (2.0 * math.pi * i) / n
        vertices.append((cx + r0 * math.cos(theta), cy + r0 * math.sin(theta), z0))
    # n+1..2n: top ring
    for i in range(n):
        theta = (2.0 * math.pi * i) / n
        vertices.append((cx + r1 * math.cos(theta), cy + r1 * math.sin(theta), z1))
    # 2n+1: bottom center, 2n+2: top center
    vertices.append((cx, cy, z0))
    vertices.append((cx, cy, z1))

    bc = 2 * n + 1
    tc = 2 * n + 2
    triangles = []
    for i in range(n):
        j = (i + 1) % n
        b0 = i + 1
        b1 = j + 1
        t0 = n + i + 1
        t1 = n + j + 1
        # Side quad (outward radial normal)
        triangles.append((b0, b1, t1))
        triangles.append((b0, t1, t0))
        # Top cap (+Z outward normal)
        triangles.append((tc, t0, t1))
        # Bottom cap (-Z outward normal)
        triangles.append((bc, b1, b0))

    coord_list = ifc_file.createIfcCartesianPointList3D(vertices)
    return ifc_file.createIfcTriangulatedFaceSet(coord_list, None, True, triangles, None)


def add_public_light_to_ifc(
    ifc_file,
    storey,
    context,
    light_data,
    project_coords=None,
    coordinate_mode="absolute",
    origin_tuple=None,
):
    """
    Add a public light (pole, baseplate/foundation, fixture) to IFC file.

    When fixtureConfig.mirroredTopFixture is true (shoebox/cobra), adds a second arm and
    shoebox on the opposite side of the pole (horizontal mirror about the pole axis).
    
    Args:
        ifc_file: The IFC file object
        storey: The building storey to add the light to
        context: The geometric representation context
        light_data: Dictionary with light configuration
        project_coords: Project coordinate system info
        coordinate_mode: 'absolute' or 'project'
        origin_tuple: Project origin as tuple
    
    Returns:
        The created IFC element or None if failed
    """
    try:
        light_id = light_data.get('id', 'unknown')
        reference_id = light_data.get('referenceId') or light_id
        position = light_data.get('position', {})
        rotation = light_data.get('rotation', 0)  # Y-axis rotation in radians
        
        pole_config = light_data.get('poleConfig', {})
        fixture_config = light_data.get('fixtureConfig', {})
        
        origin_tuple = origin_tuple or get_project_origin_tuple(project_coords)
        
        # Convert position from Three.js Y-up to IFC Z-up using the same method as light connections
        threejs_pos = [position.get('x', 0), position.get('y', 0), position.get('z', 0)]
        ifc_pos = convert_point_yup_to_ifc(threejs_pos, origin_tuple, coordinate_mode)
        pos_x, pos_y, pos_z = ifc_pos[0], ifc_pos[1], ifc_pos[2]
        
        log(f"[PUBLIC LIGHT] Creating light {reference_id}")
        log(f"[PUBLIC LIGHT]   Three.js position: ({threejs_pos[0]:.3f}, {threejs_pos[1]:.3f}, {threejs_pos[2]:.3f})")
        log(f"[PUBLIC LIGHT]   IFC position: ({pos_x:.3f}, {pos_y:.3f}, {pos_z:.3f})")
        log(f"[PUBLIC LIGHT]   Rotation: {rotation:.3f} rad ({math.degrees(rotation):.1f} deg)")
        
        # Pole configuration
        pole_height = pole_config.get('height', 10)  # meters
        pole_diameter = pole_config.get('diameter', 200) / 1000  # mm to m
        taper_ratio = pole_config.get('taperRatio', 0.3)
        pole_color = pole_config.get('color', '#707070')
        base_type = pole_config.get('baseType', 'embedded')
        
        # Get housing color for the fixture (use this as the main color for the light element)
        housing_color = fixture_config.get('housingColor', '#404040')
        
        log(f"[PUBLIC LIGHT]   Pole: height={pole_height}m, diameter={pole_diameter*1000:.0f}mm, taper={taper_ratio}, base={base_type}")
        log(f"[PUBLIC LIGHT]   Pole color: {pole_color}, Housing color: {housing_color}")
        
        # Calculate top and bottom radii for tapered pole
        bottom_radius = pole_diameter / 2
        top_radius = bottom_radius * (1 - taper_ratio)
        
        # Create all geometry solids - track by component for coloring
        solids = []
        pole_solids = []  # For pole color
        baseplate_solids = []  # For baseplate/metal color
        foundation_solids = []  # For concrete color
        fixture_solids = []  # For housing color
        
        # === POLE ===
        # Build a true closed tapered frustum mesh when bottom and top radii differ;
        # fall back to a cylinder extrusion for untapered poles.
        if abs(bottom_radius - top_radius) > 1e-4 and bottom_radius > 0 and top_radius > 0 and pole_height > 0:
            pole_solid = _create_tapered_frustum_face_set(
                ifc_file,
                pos_x,
                pos_y,
                pos_z,
                pole_height,
                bottom_radius,
                top_radius,
                num_segments=24,
            )
        else:
            avg_radius = (bottom_radius + top_radius) / 2
            pole_profile = ifc_file.createIfcCircleProfileDef(
                "AREA",
                None,
                ifc_file.createIfcAxis2Placement2D(
                    ifc_file.createIfcCartesianPoint((0.0, 0.0)),
                    None
                ),
                avg_radius
            )
            
            # Pole placement (at base position, extruding upward)
            pole_placement = ifc_file.createIfcAxis2Placement3D(
                ifc_file.createIfcCartesianPoint((pos_x, pos_y, pos_z)),
                ifc_file.createIfcDirection((0.0, 0.0, 1.0)),  # Extrude up (Z)
                ifc_file.createIfcDirection((1.0, 0.0, 0.0))
            )
            
            pole_solid = ifc_file.createIfcExtrudedAreaSolid(
                pole_profile,
                pole_placement,
                ifc_file.createIfcDirection((0.0, 0.0, 1.0)),
                pole_height
            )
        solids.append(pole_solid)
        pole_solids.append(pole_solid)  # Track for pole color
        
        # === BASEPLATE ===
        if base_type == 'baseplate':
            baseplate_shape = pole_config.get('baseplateShape', 'rectangular')
            baseplate_thickness = pole_config.get('baseplateThickness', 20) / 1000  # mm to m
            
            log(f"[PUBLIC LIGHT]   Baseplate: shape={baseplate_shape}, thickness={baseplate_thickness*1000:.0f}mm")
            
            if baseplate_shape == 'circular':
                plate_diameter = pole_config.get('baseplateDiameter', 500) / 1000  # mm to m
                plate_profile = ifc_file.createIfcCircleProfileDef(
                    "AREA", None,
                    ifc_file.createIfcAxis2Placement2D(
                        ifc_file.createIfcCartesianPoint((0.0, 0.0)), None
                    ),
                    plate_diameter / 2
                )
                plate_size = plate_diameter
            else:
                # Rectangular
                plate_width = pole_config.get('baseplateWidth', 500) / 1000  # mm to m
                plate_depth = pole_config.get('baseplateDepth', 500) / 1000  # mm to m
                plate_profile = ifc_file.createIfcRectangleProfileDef(
                    "AREA", None,
                    ifc_file.createIfcAxis2Placement2D(
                        ifc_file.createIfcCartesianPoint((0.0, 0.0)), None
                    ),
                    plate_width, plate_depth
                )
                plate_size = min(plate_width, plate_depth)
            
            # Baseplate placement (at ground level, rotated with light)
            baseplate_placement = ifc_file.createIfcAxis2Placement3D(
                ifc_file.createIfcCartesianPoint((pos_x, pos_y, pos_z)),
                ifc_file.createIfcDirection((0.0, 0.0, 1.0)),
                ifc_file.createIfcDirection((math.cos(rotation), math.sin(rotation), 0.0))
            )
            
            baseplate_solid = ifc_file.createIfcExtrudedAreaSolid(
                plate_profile, baseplate_placement,
                ifc_file.createIfcDirection((0.0, 0.0, 1.0)),
                baseplate_thickness
            )
            solids.append(baseplate_solid)
            baseplate_solids.append(baseplate_solid)  # Track for baseplate color
            
            # Add stiffener gussets if enabled
            if pole_config.get('enableGussets', False):
                gusset_count = pole_config.get('gussetCount', 4)
                gusset_height = pole_config.get('gussetHeight', 100) / 1000  # mm to m
                gusset_thickness = pole_config.get('gussetThickness', 10) / 1000  # mm to m
                gusset_length = pole_config.get('gussetLength', 150) / 1000  # mm to m
                
                log(f"[PUBLIC LIGHT]   Adding {gusset_count} stiffener gussets (h={gusset_height*1000:.0f}mm, t={gusset_thickness*1000:.0f}mm, l={gusset_length*1000:.0f}mm)")
                
                for g in range(gusset_count):
                    gusset_angle = (g / gusset_count) * 2 * math.pi + rotation
                    
                    # Gusset is a thin rectangular plate oriented radially
                    gusset_profile = ifc_file.createIfcRectangleProfileDef(
                        "AREA", None,
                        ifc_file.createIfcAxis2Placement2D(
                            ifc_file.createIfcCartesianPoint((0.0, 0.0)), None
                        ),
                        gusset_length, gusset_thickness
                    )
                    
                    # Position gusset at edge of pole, oriented radially
                    gusset_x = pos_x + math.cos(gusset_angle) * (pole_diameter / 2 + gusset_length / 2)
                    gusset_y = pos_y + math.sin(gusset_angle) * (pole_diameter / 2 + gusset_length / 2)
                    
                    gusset_placement = ifc_file.createIfcAxis2Placement3D(
                        ifc_file.createIfcCartesianPoint((gusset_x, gusset_y, pos_z + baseplate_thickness)),
                        ifc_file.createIfcDirection((0.0, 0.0, 1.0)),
                        ifc_file.createIfcDirection((math.cos(gusset_angle), math.sin(gusset_angle), 0.0))
                    )
                    
                    gusset_solid = ifc_file.createIfcExtrudedAreaSolid(
                        gusset_profile, gusset_placement,
                        ifc_file.createIfcDirection((0.0, 0.0, 1.0)),
                        gusset_height
                    )
                    solids.append(gusset_solid)
                    baseplate_solids.append(gusset_solid)  # Track for baseplate color
            
            # Add anchor bolts with proper LOD
            bolt_count = pole_config.get('boltCount', 4)
            bolt_diameter = pole_config.get('boltDiameter', 20) / 1000  # mm to m
            bolt_head_diameter = pole_config.get('boltHeadDiameter', 32) / 1000  # mm to m
            bolt_head_height = pole_config.get('boltHeadHeight', 12) / 1000  # mm to m
            
            # Washer dimensions
            washer_outer_diameter = bolt_head_diameter * 1.3
            washer_inner_diameter = bolt_diameter * 1.1
            washer_thickness = bolt_diameter * 0.15
            
            # Thread protrusion above nut
            thread_protrusion = bolt_diameter * 0.5
            
            # Calculate bolt positions - must match Three.js positioning
            log(f"[PUBLIC LIGHT]   Adding {bolt_count} anchor bolts with washers and hex nuts")
            
            for i in range(bolt_count):
                # Calculate local bolt position (relative to pole center)
                local_bolt_x = 0.0
                local_bolt_y = 0.0  # This is IFC Y (Three.js Z)
                
                if baseplate_shape == 'circular':
                    # Circular pattern
                    bolt_radius = (pole_config.get('baseplateDiameter', 500) / 1000) * 0.375  # 75% of radius
                    angle = (i / bolt_count) * 2 * math.pi
                    local_bolt_x = math.cos(angle) * bolt_radius
                    local_bolt_y = math.sin(angle) * bolt_radius
                else:
                    # Rectangular pattern - place bolts near corners (matching Three.js)
                    plate_w = pole_config.get('baseplateWidth', 500) / 1000
                    plate_d = pole_config.get('baseplateDepth', 500) / 1000
                    corner_offset_x = plate_w * 0.4
                    corner_offset_y = plate_d * 0.4  # IFC Y = Three.js Z
                    
                    if bolt_count == 4:
                        # 4 bolts at corners
                        corners = [
                            (-corner_offset_x, -corner_offset_y),
                            (corner_offset_x, -corner_offset_y),
                            (corner_offset_x, corner_offset_y),
                            (-corner_offset_x, corner_offset_y),
                        ]
                        local_bolt_x, local_bolt_y = corners[i]
                    elif bolt_count == 6:
                        # 6 bolts - 2 rows of 3
                        positions = [
                            (-corner_offset_x, -corner_offset_y),
                            (0, -corner_offset_y),
                            (corner_offset_x, -corner_offset_y),
                            (-corner_offset_x, corner_offset_y),
                            (0, corner_offset_y),
                            (corner_offset_x, corner_offset_y),
                        ]
                        local_bolt_x, local_bolt_y = positions[i]
                    elif bolt_count == 8:
                        # 8 bolts - corners plus midpoints
                        positions = [
                            (-corner_offset_x, -corner_offset_y),
                            (0, -corner_offset_y),
                            (corner_offset_x, -corner_offset_y),
                            (corner_offset_x, 0),
                            (corner_offset_x, corner_offset_y),
                            (0, corner_offset_y),
                            (-corner_offset_x, corner_offset_y),
                            (-corner_offset_x, 0),
                        ]
                        local_bolt_x, local_bolt_y = positions[i]
                    else:
                        # Fallback to circular pattern
                        bolt_radius = min(plate_w, plate_d) * 0.4
                        angle = (i / bolt_count) * 2 * math.pi
                        local_bolt_x = math.cos(angle) * bolt_radius
                        local_bolt_y = math.sin(angle) * bolt_radius
                
                # Apply rotation and translate to world position
                # rotation is around vertical axis (IFC Z, Three.js Y)
                cos_rot = math.cos(rotation)
                sin_rot = math.sin(rotation)
                rotated_x = local_bolt_x * cos_rot - local_bolt_y * sin_rot
                rotated_y = local_bolt_x * sin_rot + local_bolt_y * cos_rot
                
                bolt_x = pos_x + rotated_x
                bolt_y = pos_y + rotated_y
                
                # 1. Anchor bolt shaft (extends from below baseplate through to above)
                bolt_shaft_length = baseplate_thickness + washer_thickness + bolt_head_height + thread_protrusion
                bolt_profile = ifc_file.createIfcCircleProfileDef(
                    "AREA", None,
                    ifc_file.createIfcAxis2Placement2D(
                        ifc_file.createIfcCartesianPoint((0.0, 0.0)), None
                    ),
                    bolt_diameter / 2
                )
                
                bolt_placement = ifc_file.createIfcAxis2Placement3D(
                    ifc_file.createIfcCartesianPoint((bolt_x, bolt_y, pos_z - 0.01)),  # Slightly below baseplate
                    ifc_file.createIfcDirection((0.0, 0.0, 1.0)),
                    ifc_file.createIfcDirection((1.0, 0.0, 0.0))
                )
                
                bolt_solid = ifc_file.createIfcExtrudedAreaSolid(
                    bolt_profile, bolt_placement,
                    ifc_file.createIfcDirection((0.0, 0.0, 1.0)),
                    bolt_shaft_length + 0.01
                )
                solids.append(bolt_solid)
                
                # 2. Washer (flat ring on top of baseplate)
                # Create washer as a circle (simplified - proper would be hollow)
                washer_profile = ifc_file.createIfcCircleProfileDef(
                    "AREA", None,
                    ifc_file.createIfcAxis2Placement2D(
                        ifc_file.createIfcCartesianPoint((0.0, 0.0)), None
                    ),
                    washer_outer_diameter / 2
                )
                
                washer_placement = ifc_file.createIfcAxis2Placement3D(
                    ifc_file.createIfcCartesianPoint((bolt_x, bolt_y, pos_z + baseplate_thickness)),
                    ifc_file.createIfcDirection((0.0, 0.0, 1.0)),
                    ifc_file.createIfcDirection((1.0, 0.0, 0.0))
                )
                
                washer_solid = ifc_file.createIfcExtrudedAreaSolid(
                    washer_profile, washer_placement,
                    ifc_file.createIfcDirection((0.0, 0.0, 1.0)),
                    washer_thickness
                )
                solids.append(washer_solid)
                
                # 3. Hexagonal nut (6-sided polygon)
                # Create hexagon profile using IfcArbitraryClosedProfileDef
                hex_radius = bolt_head_diameter / 2
                hex_points = []
                for h in range(6):
                    hex_angle = (h / 6) * 2 * math.pi
                    hx = hex_radius * math.cos(hex_angle)
                    hy = hex_radius * math.sin(hex_angle)
                    hex_points.append(ifc_file.createIfcCartesianPoint((hx, hy)))
                hex_points.append(hex_points[0])  # Close the polygon
                
                hex_polyline = ifc_file.createIfcPolyline(hex_points)
                hex_profile = ifc_file.createIfcArbitraryClosedProfileDef(
                    "AREA", None, hex_polyline
                )
                
                nut_placement = ifc_file.createIfcAxis2Placement3D(
                    ifc_file.createIfcCartesianPoint((bolt_x, bolt_y, pos_z + baseplate_thickness + washer_thickness)),
                    ifc_file.createIfcDirection((0.0, 0.0, 1.0)),
                    ifc_file.createIfcDirection((1.0, 0.0, 0.0))
                )
                
                nut_solid = ifc_file.createIfcExtrudedAreaSolid(
                    hex_profile, nut_placement,
                    ifc_file.createIfcDirection((0.0, 0.0, 1.0)),
                    bolt_head_height
                )
                solids.append(nut_solid)
            
            log(f"[PUBLIC LIGHT]   Added {bolt_count} complete bolt assemblies (shaft + washer + hex nut)")
        
        # === CONCRETE FOUNDATION ===
        elif base_type == 'concrete-foundation':
            foundation_shape = pole_config.get('foundationShape', 'rectangular')
            foundation_height = pole_config.get('foundationHeight', 200) / 1000  # mm to m
            
            if foundation_shape == 'circular':
                foundation_diameter = pole_config.get('foundationDiameter', 600) / 1000  # mm to m
                foundation_profile = ifc_file.createIfcCircleProfileDef(
                    "AREA",
                    None,
                    ifc_file.createIfcAxis2Placement2D(
                        ifc_file.createIfcCartesianPoint((0.0, 0.0)),
                        None
                    ),
                    foundation_diameter / 2
                )
            else:
                foundation_width = pole_config.get('foundationWidth', 600) / 1000  # mm to m
                foundation_depth = pole_config.get('foundationDepth', 600) / 1000  # mm to m
                foundation_profile = ifc_file.createIfcRectangleProfileDef(
                    "AREA",
                    None,
                    ifc_file.createIfcAxis2Placement2D(
                        ifc_file.createIfcCartesianPoint((0.0, 0.0)),
                        None
                    ),
                    foundation_width,
                    foundation_depth
                )
            
            foundation_placement = ifc_file.createIfcAxis2Placement3D(
                ifc_file.createIfcCartesianPoint((pos_x, pos_y, pos_z)),
                ifc_file.createIfcDirection((0.0, 0.0, 1.0)),
                ifc_file.createIfcDirection((math.cos(rotation), math.sin(rotation), 0.0))
            )
            
            foundation_solid = ifc_file.createIfcExtrudedAreaSolid(
                foundation_profile,
                foundation_placement,
                ifc_file.createIfcDirection((0.0, 0.0, 1.0)),
                foundation_height
            )
            solids.append(foundation_solid)
            foundation_solids.append(foundation_solid)  # Track for concrete color
            
            # Add baseplate on top of foundation if enabled
            if pole_config.get('foundationHasBaseplate', False):
                baseplate_z = pos_z + foundation_height  # On top of foundation
                baseplate_shape = pole_config.get('baseplateShape', 'rectangular')
                baseplate_thickness = pole_config.get('baseplateThickness', 20) / 1000  # mm to m
                
                log(f"[PUBLIC LIGHT]   Foundation baseplate: shape={baseplate_shape}, thickness={baseplate_thickness*1000:.0f}mm")
                
                if baseplate_shape == 'circular':
                    plate_diameter = pole_config.get('baseplateDiameter', 500) / 1000
                    plate_profile = ifc_file.createIfcCircleProfileDef(
                        "AREA", None,
                        ifc_file.createIfcAxis2Placement2D(
                            ifc_file.createIfcCartesianPoint((0.0, 0.0)), None
                        ),
                        plate_diameter / 2
                    )
                else:
                    plate_width = pole_config.get('baseplateWidth', 500) / 1000
                    plate_depth = pole_config.get('baseplateDepth', 500) / 1000
                    plate_profile = ifc_file.createIfcRectangleProfileDef(
                        "AREA", None,
                        ifc_file.createIfcAxis2Placement2D(
                            ifc_file.createIfcCartesianPoint((0.0, 0.0)), None
                        ),
                        plate_width, plate_depth
                    )
                
                baseplate_placement = ifc_file.createIfcAxis2Placement3D(
                    ifc_file.createIfcCartesianPoint((pos_x, pos_y, baseplate_z)),
                    ifc_file.createIfcDirection((0.0, 0.0, 1.0)),
                    ifc_file.createIfcDirection((math.cos(rotation), math.sin(rotation), 0.0))
                )
                
                baseplate_solid = ifc_file.createIfcExtrudedAreaSolid(
                    plate_profile, baseplate_placement,
                    ifc_file.createIfcDirection((0.0, 0.0, 1.0)),
                    baseplate_thickness
                )
                solids.append(baseplate_solid)
                baseplate_solids.append(baseplate_solid)  # Track for baseplate color
                
                # Add gussets if enabled
                if pole_config.get('enableGussets', False):
                    gusset_count = pole_config.get('gussetCount', 4)
                    gusset_height = pole_config.get('gussetHeight', 100) / 1000
                    gusset_thickness = pole_config.get('gussetThickness', 10) / 1000
                    gusset_length = pole_config.get('gussetLength', 150) / 1000
                    
                    log(f"[PUBLIC LIGHT]   Adding {gusset_count} foundation baseplate gussets")
                    
                    for g in range(gusset_count):
                        gusset_angle = (g / gusset_count) * 2 * math.pi + rotation
                        
                        gusset_profile = ifc_file.createIfcRectangleProfileDef(
                            "AREA", None,
                            ifc_file.createIfcAxis2Placement2D(
                                ifc_file.createIfcCartesianPoint((0.0, 0.0)), None
                            ),
                            gusset_length, gusset_thickness
                        )
                        
                        gusset_x = pos_x + math.cos(gusset_angle) * (pole_diameter / 2 + gusset_length / 2)
                        gusset_y = pos_y + math.sin(gusset_angle) * (pole_diameter / 2 + gusset_length / 2)
                        
                        gusset_placement = ifc_file.createIfcAxis2Placement3D(
                            ifc_file.createIfcCartesianPoint((gusset_x, gusset_y, baseplate_z + baseplate_thickness)),
                            ifc_file.createIfcDirection((0.0, 0.0, 1.0)),
                            ifc_file.createIfcDirection((math.cos(gusset_angle), math.sin(gusset_angle), 0.0))
                        )
                        
                        gusset_solid = ifc_file.createIfcExtrudedAreaSolid(
                            gusset_profile, gusset_placement,
                            ifc_file.createIfcDirection((0.0, 0.0, 1.0)),
                            gusset_height
                        )
                        solids.append(gusset_solid)
                        baseplate_solids.append(gusset_solid)  # Track for baseplate color
                
                # Add bolts for foundation baseplate
                bolt_count = pole_config.get('boltCount', 4)
                bolt_diameter = pole_config.get('boltDiameter', 20) / 1000
                bolt_head_diameter = pole_config.get('boltHeadDiameter', 32) / 1000
                bolt_head_height = pole_config.get('boltHeadHeight', 12) / 1000
                washer_outer_diameter = bolt_head_diameter * 1.3
                washer_thickness = bolt_diameter * 0.15
                
                log(f"[PUBLIC LIGHT]   Adding {bolt_count} foundation baseplate bolts")
                
                for i in range(bolt_count):
                    local_bolt_x = 0.0
                    local_bolt_y = 0.0
                    
                    if baseplate_shape == 'circular':
                        bolt_radius = (pole_config.get('baseplateDiameter', 500) / 1000) * 0.375
                        angle = (i / bolt_count) * 2 * math.pi
                        local_bolt_x = math.cos(angle) * bolt_radius
                        local_bolt_y = math.sin(angle) * bolt_radius
                    else:
                        plate_w = pole_config.get('baseplateWidth', 500) / 1000
                        plate_d = pole_config.get('baseplateDepth', 500) / 1000
                        corner_offset_x = plate_w * 0.4
                        corner_offset_y = plate_d * 0.4
                        
                        if bolt_count == 4:
                            corners = [
                                (-corner_offset_x, -corner_offset_y),
                                (corner_offset_x, -corner_offset_y),
                                (corner_offset_x, corner_offset_y),
                                (-corner_offset_x, corner_offset_y),
                            ]
                            local_bolt_x, local_bolt_y = corners[i]
                        else:
                            bolt_radius = min(plate_w, plate_d) * 0.4
                            angle = (i / bolt_count) * 2 * math.pi
                            local_bolt_x = math.cos(angle) * bolt_radius
                            local_bolt_y = math.sin(angle) * bolt_radius
                    
                    cos_rot = math.cos(rotation)
                    sin_rot = math.sin(rotation)
                    rotated_x = local_bolt_x * cos_rot - local_bolt_y * sin_rot
                    rotated_y = local_bolt_x * sin_rot + local_bolt_y * cos_rot
                    
                    bolt_x = pos_x + rotated_x
                    bolt_y = pos_y + rotated_y
                    
                    # Bolt shaft
                    bolt_profile = ifc_file.createIfcCircleProfileDef(
                        "AREA", None,
                        ifc_file.createIfcAxis2Placement2D(
                            ifc_file.createIfcCartesianPoint((0.0, 0.0)), None
                        ),
                        bolt_diameter / 2
                    )
                    bolt_placement = ifc_file.createIfcAxis2Placement3D(
                        ifc_file.createIfcCartesianPoint((bolt_x, bolt_y, baseplate_z - 0.01)),
                        ifc_file.createIfcDirection((0.0, 0.0, 1.0)),
                        ifc_file.createIfcDirection((1.0, 0.0, 0.0))
                    )
                    bolt_solid = ifc_file.createIfcExtrudedAreaSolid(
                        bolt_profile, bolt_placement,
                        ifc_file.createIfcDirection((0.0, 0.0, 1.0)),
                        baseplate_thickness + washer_thickness + bolt_head_height + 0.02
                    )
                    solids.append(bolt_solid)
                    
                    # Washer
                    washer_profile = ifc_file.createIfcCircleProfileDef(
                        "AREA", None,
                        ifc_file.createIfcAxis2Placement2D(
                            ifc_file.createIfcCartesianPoint((0.0, 0.0)), None
                        ),
                        washer_outer_diameter / 2
                    )
                    washer_placement = ifc_file.createIfcAxis2Placement3D(
                        ifc_file.createIfcCartesianPoint((bolt_x, bolt_y, baseplate_z + baseplate_thickness)),
                        ifc_file.createIfcDirection((0.0, 0.0, 1.0)),
                        ifc_file.createIfcDirection((1.0, 0.0, 0.0))
                    )
                    washer_solid = ifc_file.createIfcExtrudedAreaSolid(
                        washer_profile, washer_placement,
                        ifc_file.createIfcDirection((0.0, 0.0, 1.0)),
                        washer_thickness
                    )
                    solids.append(washer_solid)
                    
                    # Hex nut
                    hex_radius = bolt_head_diameter / 2
                    hex_points = []
                    for h in range(6):
                        hex_angle = (h / 6) * 2 * math.pi
                        hx = hex_radius * math.cos(hex_angle)
                        hy = hex_radius * math.sin(hex_angle)
                        hex_points.append(ifc_file.createIfcCartesianPoint((hx, hy)))
                    hex_points.append(hex_points[0])
                    
                    hex_polyline = ifc_file.createIfcPolyline(hex_points)
                    hex_profile = ifc_file.createIfcArbitraryClosedProfileDef("AREA", None, hex_polyline)
                    
                    nut_placement = ifc_file.createIfcAxis2Placement3D(
                        ifc_file.createIfcCartesianPoint((bolt_x, bolt_y, baseplate_z + baseplate_thickness + washer_thickness)),
                        ifc_file.createIfcDirection((0.0, 0.0, 1.0)),
                        ifc_file.createIfcDirection((1.0, 0.0, 0.0))
                    )
                    nut_solid = ifc_file.createIfcExtrudedAreaSolid(
                        hex_profile, nut_placement,
                        ifc_file.createIfcDirection((0.0, 0.0, 1.0)),
                        bolt_head_height
                    )
                    solids.append(nut_solid)
        
        # === CHECK IF THIS IS A SIGN ===
        element_type = light_data.get('type', 'light')
        sign_config = light_data.get('signConfig')
        
        log(f"[PUBLIC LIGHT]   Element type: '{element_type}', has signConfig: {sign_config is not None}")
        if sign_config:
            log(f"[PUBLIC LIGHT]   Sign config shape: {sign_config.get('shape')}, width: {sign_config.get('width')}, height: {sign_config.get('height')}")
        
        if element_type == 'sign' and sign_config:
            # This is a sign - create sign geometry instead of fixture
            log(f"[SIGN] Creating sign with rotation: {rotation:.4f} rad ({math.degrees(rotation):.1f} deg)")
            # Returns (main_solids, svg_shapes_with_colors)
            sign_solids, svg_shapes_with_colors = create_sign_geometry(
                ifc_file,
                sign_config,
                pos_x, pos_y, pos_z,
                pole_height,
                pole_diameter,
                rotation
            )
            solids.extend(sign_solids)
            
            # Create the main sign element (plate, border, straps) with background color
            sign_ifc_class = "IfcSign" if _is_ifc4x3(ifc_file) else "IfcBuildingElementProxy"
            sign_element = ifc_run(
                "root.create_entity",
                file=ifc_file,
                ifc_class=sign_ifc_class,
                name=f"Sign {reference_id}",
                predefined_type="USERDEFINED",
            )
            sign_element.ObjectType = "Sign"
            
            # Set placement at origin (geometry is in absolute coordinates)
            placement = _origin_placement(ifc_file)
            sign_element.ObjectPlacement = placement
            
            # Create shape representation with main solids (plate, border, straps)
            shape_rep = ifc_file.createIfcShapeRepresentation(
                context,
                "Body",
                "SweptSolid",
                solids
            )
            
            # Create product definition shape
            product_shape = ifc_file.createIfcProductDefinitionShape(
                None,
                None,
                [shape_rep]
            )
            
            # Assign representation
            sign_element.Representation = product_shape
            
            # Assign to spatial container
            assign_to_container(ifc_file, [sign_element], storey)
            
            # Apply colors to individual components using shared cached surface styles
            def apply_color_to_solids(solids_list, color_hex, component_name):
                """Apply color to a list of solids using cached styled items"""
                if not solids_list or not color_hex:
                    return
                style_assignment = _style_assignment_for(ifc_file, color_hex)
                if style_assignment is None:
                    return
                for solid in solids_list:
                    ifc_file.createIfcStyledItem(
                        solid,
                        [style_assignment],
                        None
                    )
                log(f"[COLOR] Applied {color_hex} to {len(solids_list)} {component_name} parts")
            
            # Apply pole color
            if pole_solids and pole_color:
                apply_color_to_solids(pole_solids, pole_color, "pole")
            
            # Apply baseplate color (same as pole color for metal parts)
            if baseplate_solids and pole_color:
                apply_color_to_solids(baseplate_solids, pole_color, "baseplate")
            
            # Apply concrete color to foundation
            concrete_color = '#888888'  # Standard concrete grey
            if foundation_solids:
                apply_color_to_solids(foundation_solids, concrete_color, "foundation")
            
            # Apply sign background color to sign plate solids
            sign_bg_color = sign_config.get('backgroundColor', '#FFFFFF')
            if sign_bg_color and sign_solids:
                apply_color_to_solids(sign_solids, sign_bg_color, "sign_plate")
            
            # Add SVG shapes to the same element but with individual styled items for colors
            if svg_shapes_with_colors:
                # Group SVG shapes by color for efficiency
                color_groups = {}
                for svg_solid, svg_color in svg_shapes_with_colors:
                    if svg_color not in color_groups:
                        color_groups[svg_color] = []
                    color_groups[svg_color].append(svg_solid)
                
                log(f"[SIGN] Processing {len(svg_shapes_with_colors)} SVG shapes in {len(color_groups)} color groups")
                
                # Create styled representations for each color group via shared style cache
                for svg_color, svg_solids in color_groups.items():
                    try:
                        style_assignment = _style_assignment_for(ifc_file, svg_color)
                        if style_assignment is None:
                            continue
                        for svg_solid in svg_solids:
                            ifc_file.createIfcStyledItem(
                                svg_solid,
                                [style_assignment],
                                None
                            )
                        log(f"[COLOR] Applied color {svg_color} to {len(svg_solids)} SVG shapes")
                    except Exception as e:
                        log(f"[SIGN] Warning: Failed to apply color {svg_color}: {e}")
                        continue
                
                # Add all SVG solids to the main element's representation
                all_svg_solids = [solid for solid, _ in svg_shapes_with_colors]
                
                # Create a new shape representation that includes both main solids and SVG solids
                combined_solids = solids + all_svg_solids
                combined_shape_rep = ifc_file.createIfcShapeRepresentation(
                    context,
                    "Body",
                    "SweptSolid",
                    combined_solids
                )
                
                combined_product_shape = ifc_file.createIfcProductDefinitionShape(
                    None,
                    None,
                    [combined_shape_rep]
                )
                
                sign_element.Representation = combined_product_shape
            
            log(f"[PUBLIC LIGHT]   ✅ Sign created successfully with {len(solids)} base parts + {len(svg_shapes_with_colors)} colored graphics")
            
            return sign_element
        
        # === FIXTURE ARM (only for lights, not signs) ===
        arm_length = fixture_config.get('armLength', 0) / 1000  # mm to m
        arm_angle = fixture_config.get('armAngle', 0)  # degrees (downward angle from horizontal)
        arm_diameter = fixture_config.get('armDiameter', 60) / 1000  # mm to m
        
        log(f"[PUBLIC LIGHT]   Fixture arm: length={arm_length*1000:.0f}mm, angle={arm_angle}deg, diameter={arm_diameter*1000:.0f}mm")
        
        # Variables to track arm end position for fixture placement
        arm_end_x = pos_x
        arm_end_y = pos_y
        arm_end_z = pos_z + pole_height
        mir_arm_end_x = arm_end_x
        mir_arm_end_y = arm_end_y
        mir_arm_end_z = arm_end_z
        
        if arm_length > 0.001:
            arm_angle_rad = math.radians(arm_angle)
            
            # Arm starts at top of pole (in IFC Z-up coordinates)
            arm_start_z = pos_z + pole_height
            
            # Calculate horizontal and vertical components
            # arm_angle is the downward angle from horizontal
            horizontal_component = arm_length * math.cos(arm_angle_rad)
            vertical_component = arm_length * math.sin(arm_angle_rad)  # Positive = downward
            
            # Arm direction in IFC coordinates (X=east, Y=north, Z=up)
            # rotation is around the vertical axis (Three.js Y, IFC Z)
            arm_dir_x = math.cos(rotation) * math.cos(arm_angle_rad)
            arm_dir_y = math.sin(rotation) * math.cos(arm_angle_rad)
            arm_dir_z = -math.sin(arm_angle_rad)  # Negative because angle is downward
            
            # Normalize direction
            arm_dir_len = math.sqrt(arm_dir_x**2 + arm_dir_y**2 + arm_dir_z**2)
            if arm_dir_len > 0.001:
                arm_dir_x /= arm_dir_len
                arm_dir_y /= arm_dir_len
                arm_dir_z /= arm_dir_len
            
            # Calculate arm end position
            arm_end_x = pos_x + arm_dir_x * arm_length
            arm_end_y = pos_y + arm_dir_y * arm_length
            arm_end_z = arm_start_z + arm_dir_z * arm_length

            # Opposite-side arm end (mirror about pole vertical axis — negate horizontal direction)
            mir_arm_end_x = pos_x - arm_dir_x * arm_length
            mir_arm_end_y = pos_y - arm_dir_y * arm_length
            mir_arm_end_z = arm_end_z
            
            log(f"[PUBLIC LIGHT]   Arm direction: ({arm_dir_x:.3f}, {arm_dir_y:.3f}, {arm_dir_z:.3f})")
            log(f"[PUBLIC LIGHT]   Arm end position: ({arm_end_x:.3f}, {arm_end_y:.3f}, {arm_end_z:.3f})")
            
            arm_profile = ifc_file.createIfcCircleProfileDef(
                "AREA",
                None,
                ifc_file.createIfcAxis2Placement2D(
                    ifc_file.createIfcCartesianPoint((0.0, 0.0)),
                    None
                ),
                arm_diameter / 2
            )
            
            # Calculate reference direction perpendicular to arm (for profile orientation)
            if abs(arm_dir_z) < 0.9:
                ref_x = -arm_dir_y
                ref_y = arm_dir_x
                ref_z = 0.0
            else:
                ref_x = 1.0
                ref_y = 0.0
                ref_z = 0.0
            
            ref_len = math.sqrt(ref_x**2 + ref_y**2 + ref_z**2)
            if ref_len > 0.001:
                ref_x /= ref_len
                ref_y /= ref_len
                ref_z /= ref_len
            
            arm_placement = ifc_file.createIfcAxis2Placement3D(
                ifc_file.createIfcCartesianPoint((pos_x, pos_y, arm_start_z)),
                ifc_file.createIfcDirection((arm_dir_x, arm_dir_y, arm_dir_z)),
                ifc_file.createIfcDirection((ref_x, ref_y, ref_z))
            )
            
            arm_solid = ifc_file.createIfcExtrudedAreaSolid(
                arm_profile,
                arm_placement,
                ifc_file.createIfcDirection((0.0, 0.0, 1.0)),
                arm_length
            )
            solids.append(arm_solid)
            log(f"[PUBLIC LIGHT]   Added arm geometry")

            _style_key = fixture_config.get('style', 'shoebox').lower().replace('_', '').replace('-', '')
            if fixture_config.get('mirroredTopFixture', False) and _style_key in ('shoebox', 'cobrahead'):
                mir_dir_x = -arm_dir_x
                mir_dir_y = -arm_dir_y
                mir_dir_z = arm_dir_z
                if abs(mir_dir_z) < 0.9:
                    mref_x = -mir_dir_y
                    mref_y = mir_dir_x
                    mref_z = 0.0
                else:
                    mref_x = 1.0
                    mref_y = 0.0
                    mref_z = 0.0
                mref_len = math.sqrt(mref_x**2 + mref_y**2 + mref_z**2)
                if mref_len > 0.001:
                    mref_x /= mref_len
                    mref_y /= mref_len
                    mref_z /= mref_len
                arm_mir_placement = ifc_file.createIfcAxis2Placement3D(
                    ifc_file.createIfcCartesianPoint((pos_x, pos_y, arm_start_z)),
                    ifc_file.createIfcDirection((mir_dir_x, mir_dir_y, mir_dir_z)),
                    ifc_file.createIfcDirection((mref_x, mref_y, mref_z))
                )
                arm_mir_solid = ifc_file.createIfcExtrudedAreaSolid(
                    arm_profile,
                    arm_mir_placement,
                    ifc_file.createIfcDirection((0.0, 0.0, 1.0)),
                    arm_length
                )
                solids.append(arm_mir_solid)
                log(f"[PUBLIC LIGHT]   Added opposite-side arm geometry (pole mirror)")
        
        # === FIXTURE HOUSING ===
        fixture_style = fixture_config.get('style', 'shoebox')
        fixture_count = fixture_config.get('fixtureCount', 1)
        fixture_spacing = fixture_config.get('fixtureSpacing', 0) / 1000  # mm to m
        mirrored_top_fixture = fixture_config.get('mirroredTopFixture', False)
        dimensions = fixture_config.get('dimensions', {'width': 600, 'height': 300, 'depth': 400})
        housing_color = fixture_config.get('housingColor', '#404040')
        
        fixture_width = dimensions.get('width', 600) / 1000  # mm to m
        fixture_height = dimensions.get('height', 300) / 1000  # mm to m
        fixture_depth = dimensions.get('depth', 400) / 1000  # mm to m
        
        log(f"[PUBLIC LIGHT]   Fixture: style={fixture_style}, count={fixture_count}, dims=({fixture_width*1000:.0f}x{fixture_height*1000:.0f}x{fixture_depth*1000:.0f})mm")
        
        for i in range(fixture_count):
            # Calculate fixture position - at end of arm, or on top of pole
            fixture_x = arm_end_x + math.cos(rotation) * fixture_spacing * i
            fixture_y = arm_end_y + math.sin(rotation) * fixture_spacing * i
            
            log(f"[PUBLIC LIGHT]   Fixture {i+1} at ({fixture_x:.3f}, {fixture_y:.3f}), style={fixture_style}")
            
            if fixture_style == 'post-top':
                # Post-top: Globe/sphere on top of pole with base cap
                # Matches Three.js: SphereGeometry for globe, CylinderGeometry for cap
                
                globe_radius = fixture_width / 2
                cap_height = globe_radius * 0.3
                
                log(f"[PUBLIC LIGHT]   Post-top globe: radius={globe_radius*1000:.0f}mm")
                
                # 1. Base cap (tapered cylinder below globe)
                cap_bottom_radius = globe_radius * 1.1
                cap_top_radius = globe_radius * 0.8
                cap_avg_radius = (cap_bottom_radius + cap_top_radius) / 2
                
                cap_profile = ifc_file.createIfcCircleProfileDef(
                    "AREA", None,
                    ifc_file.createIfcAxis2Placement2D(
                        ifc_file.createIfcCartesianPoint((0.0, 0.0)), None
                    ),
                    cap_avg_radius
                )
                cap_placement = ifc_file.createIfcAxis2Placement3D(
                    ifc_file.createIfcCartesianPoint((fixture_x, fixture_y, arm_end_z)),
                    ifc_file.createIfcDirection((0.0, 0.0, 1.0)),
                    ifc_file.createIfcDirection((1.0, 0.0, 0.0))
                )
                cap_solid = ifc_file.createIfcExtrudedAreaSolid(
                    cap_profile, cap_placement,
                    ifc_file.createIfcDirection((0.0, 0.0, 1.0)),
                    cap_height
                )
                solids.append(cap_solid)
                
                # 2. Globe (sphere approximated as stacked discs)
                globe_base_z = arm_end_z + cap_height
                sphere_segments = 8
                segment_height = (globe_radius * 2) / sphere_segments
                
                for seg in range(sphere_segments):
                    # Sphere profile - radius varies as circle cross-section
                    t = (seg + 0.5) / sphere_segments  # 0 to 1
                    # Sphere radius at height h: r = sqrt(R^2 - (h-R)^2)
                    h = t * globe_radius * 2  # Height from bottom of sphere
                    dist_from_center = abs(h - globe_radius)
                    if dist_from_center < globe_radius:
                        seg_radius = math.sqrt(globe_radius**2 - dist_from_center**2)
                    else:
                        seg_radius = globe_radius * 0.1
                    
                    seg_profile = ifc_file.createIfcCircleProfileDef(
                        "AREA", None,
                        ifc_file.createIfcAxis2Placement2D(
                            ifc_file.createIfcCartesianPoint((0.0, 0.0)), None
                        ),
                        max(seg_radius, 0.01)
                    )
                    seg_placement = ifc_file.createIfcAxis2Placement3D(
                        ifc_file.createIfcCartesianPoint((fixture_x, fixture_y, globe_base_z + seg * segment_height)),
                        ifc_file.createIfcDirection((0.0, 0.0, 1.0)),
                        ifc_file.createIfcDirection((1.0, 0.0, 0.0))
                    )
                    seg_solid = ifc_file.createIfcExtrudedAreaSolid(
                        seg_profile, seg_placement,
                        ifc_file.createIfcDirection((0.0, 0.0, 1.0)),
                        segment_height * 1.05
                    )
                    solids.append(seg_solid)
                
                log(f"[PUBLIC LIGHT]   Added post-top geometry (cap + globe sphere)")
                
            elif fixture_style == 'decorative-lantern':
                # Decorative lantern: hexagonal body, cone roof, finial, bottom cap
                # Matches Three.js geometry
                
                lantern_base_z = arm_end_z
                body_height = fixture_height * 0.7
                roof_height = fixture_height * 0.25
                finial_radius = fixture_width * 0.08
                bottom_cap_height = fixture_height * 0.1
                
                body_radius = fixture_width / 2
                body_top_radius = body_radius * 0.9
                roof_radius = body_radius * 1.2
                
                log(f"[PUBLIC LIGHT]   Lantern body: height={body_height*1000:.0f}mm, radius={body_radius*1000:.0f}mm")
                
                # 1. Bottom cap (tapered cylinder)
                bottom_cap_profile = ifc_file.createIfcCircleProfileDef(
                    "AREA", None,
                    ifc_file.createIfcAxis2Placement2D(
                        ifc_file.createIfcCartesianPoint((0.0, 0.0)), None
                    ),
                    body_radius * 0.6
                )
                bottom_cap_placement = ifc_file.createIfcAxis2Placement3D(
                    ifc_file.createIfcCartesianPoint((fixture_x, fixture_y, lantern_base_z)),
                    ifc_file.createIfcDirection((0.0, 0.0, 1.0)),
                    ifc_file.createIfcDirection((1.0, 0.0, 0.0))
                )
                bottom_cap_solid = ifc_file.createIfcExtrudedAreaSolid(
                    bottom_cap_profile, bottom_cap_placement,
                    ifc_file.createIfcDirection((0.0, 0.0, 1.0)),
                    bottom_cap_height
                )
                solids.append(bottom_cap_solid)
                
                # 2. Lantern body (hexagonal - use 6-sided polygon)
                hex_radius = body_radius
                hex_points = []
                for h in range(6):
                    hex_angle = (h / 6) * 2 * math.pi
                    hx = hex_radius * math.cos(hex_angle)
                    hy = hex_radius * math.sin(hex_angle)
                    hex_points.append(ifc_file.createIfcCartesianPoint((hx, hy)))
                hex_points.append(hex_points[0])  # Close polygon
                
                hex_polyline = ifc_file.createIfcPolyline(hex_points)
                body_profile = ifc_file.createIfcArbitraryClosedProfileDef(
                    "AREA", None, hex_polyline
                )
                body_placement = ifc_file.createIfcAxis2Placement3D(
                    ifc_file.createIfcCartesianPoint((fixture_x, fixture_y, lantern_base_z + bottom_cap_height)),
                    ifc_file.createIfcDirection((0.0, 0.0, 1.0)),
                    ifc_file.createIfcDirection((1.0, 0.0, 0.0))
                )
                body_solid = ifc_file.createIfcExtrudedAreaSolid(
                    body_profile, body_placement,
                    ifc_file.createIfcDirection((0.0, 0.0, 1.0)),
                    body_height
                )
                solids.append(body_solid)
                
                # 3. Conical roof (tapers from wide base to narrow top)
                cone_base_z = lantern_base_z + bottom_cap_height + body_height
                cone_segments = 5
                segment_height = roof_height / cone_segments
                
                for seg in range(cone_segments):
                    t = seg / cone_segments
                    seg_radius = roof_radius * (1 - t * 0.85)  # Taper to 15% at top
                    
                    seg_profile = ifc_file.createIfcCircleProfileDef(
                        "AREA", None,
                        ifc_file.createIfcAxis2Placement2D(
                            ifc_file.createIfcCartesianPoint((0.0, 0.0)), None
                        ),
                        seg_radius
                    )
                    seg_placement = ifc_file.createIfcAxis2Placement3D(
                        ifc_file.createIfcCartesianPoint((fixture_x, fixture_y, cone_base_z + seg * segment_height)),
                        ifc_file.createIfcDirection((0.0, 0.0, 1.0)),
                        ifc_file.createIfcDirection((1.0, 0.0, 0.0))
                    )
                    seg_solid = ifc_file.createIfcExtrudedAreaSolid(
                        seg_profile, seg_placement,
                        ifc_file.createIfcDirection((0.0, 0.0, 1.0)),
                        segment_height * 1.1
                    )
                    solids.append(seg_solid)
                
                # 4. Finial ball on top
                finial_base_z = cone_base_z + roof_height
                ball_segments = 4
                ball_segment_height = (finial_radius * 2) / ball_segments
                
                for seg in range(ball_segments):
                    t = (seg + 0.5) / ball_segments
                    sphere_factor = math.sin(t * math.pi)
                    seg_radius = finial_radius * max(0.3, sphere_factor)
                    
                    seg_profile = ifc_file.createIfcCircleProfileDef(
                        "AREA", None,
                        ifc_file.createIfcAxis2Placement2D(
                            ifc_file.createIfcCartesianPoint((0.0, 0.0)), None
                        ),
                        seg_radius
                    )
                    seg_placement = ifc_file.createIfcAxis2Placement3D(
                        ifc_file.createIfcCartesianPoint((fixture_x, fixture_y, finial_base_z + seg * ball_segment_height)),
                        ifc_file.createIfcDirection((0.0, 0.0, 1.0)),
                        ifc_file.createIfcDirection((1.0, 0.0, 0.0))
                    )
                    seg_solid = ifc_file.createIfcExtrudedAreaSolid(
                        seg_profile, seg_placement,
                        ifc_file.createIfcDirection((0.0, 0.0, 1.0)),
                        ball_segment_height * 1.1
                    )
                    solids.append(seg_solid)
                
                log(f"[PUBLIC LIGHT]   Added decorative lantern geometry (bottom cap + hex body + cone roof + finial)")
                
            elif fixture_style == 'flood':
                # Flood light - rectangular box angled downward (simplified as box for now)
                fixture_z = arm_end_z - fixture_height
                
                fixture_profile = ifc_file.createIfcRectangleProfileDef(
                    "AREA", None,
                    ifc_file.createIfcAxis2Placement2D(
                        ifc_file.createIfcCartesianPoint((0.0, 0.0)), None
                    ),
                    fixture_width,
                    fixture_depth
                )
                fixture_placement = ifc_file.createIfcAxis2Placement3D(
                    ifc_file.createIfcCartesianPoint((fixture_x, fixture_y, fixture_z)),
                    ifc_file.createIfcDirection((0.0, 0.0, 1.0)),
                    ifc_file.createIfcDirection((math.cos(rotation), math.sin(rotation), 0.0))
                )
                fixture_solid = ifc_file.createIfcExtrudedAreaSolid(
                    fixture_profile, fixture_placement,
                    ifc_file.createIfcDirection((0.0, 0.0, 1.0)),
                    fixture_height
                )
                solids.append(fixture_solid)
                log(f"[PUBLIC LIGHT]   Added flood light geometry")
                
            else:
                # Default shoebox style - rectangular box hanging below arm
                fixture_z = arm_end_z - fixture_height
                
                fixture_profile = ifc_file.createIfcRectangleProfileDef(
                    "AREA", None,
                    ifc_file.createIfcAxis2Placement2D(
                        ifc_file.createIfcCartesianPoint((0.0, 0.0)), None
                    ),
                    fixture_width,
                    fixture_depth
                )
                fixture_placement = ifc_file.createIfcAxis2Placement3D(
                    ifc_file.createIfcCartesianPoint((fixture_x, fixture_y, fixture_z)),
                    ifc_file.createIfcDirection((0.0, 0.0, 1.0)),
                    ifc_file.createIfcDirection((math.cos(rotation), math.sin(rotation), 0.0))
                )
                fixture_solid = ifc_file.createIfcExtrudedAreaSolid(
                    fixture_profile, fixture_placement,
                    ifc_file.createIfcDirection((0.0, 0.0, 1.0)),
                    fixture_height
                )
                solids.append(fixture_solid)
                log(f"[PUBLIC LIGHT]   Added shoebox geometry")

                if mirrored_top_fixture and arm_length > 0.001:
                    # Second shoebox on opposite side of pole (same as Three.js pole-axis mirror)
                    mir_fix_x = mir_arm_end_x + math.cos(rotation) * fixture_spacing * i
                    mir_fix_y = mir_arm_end_y + math.sin(rotation) * fixture_spacing * i
                    mir_fix_z = mir_arm_end_z - fixture_height
                    opp_rot = rotation + math.pi
                    mir_placement = ifc_file.createIfcAxis2Placement3D(
                        ifc_file.createIfcCartesianPoint((mir_fix_x, mir_fix_y, mir_fix_z)),
                        ifc_file.createIfcDirection((0.0, 0.0, 1.0)),
                        ifc_file.createIfcDirection((math.cos(opp_rot), math.sin(opp_rot), 0.0))
                    )
                    mir_solid = ifc_file.createIfcExtrudedAreaSolid(
                        fixture_profile, mir_placement,
                        ifc_file.createIfcDirection((0.0, 0.0, 1.0)),
                        fixture_height
                    )
                    solids.append(mir_solid)
                    log(f"[PUBLIC LIGHT]   Added opposite-side shoebox geometry (pole mirror)")
        
        # Create the IFC element - use IfcLightFixture
        light_element = ifc_run(
            "root.create_entity",
            file=ifc_file,
            ifc_class="IfcLightFixture",
            name=f"Public Light {reference_id}",
            predefined_type="POINTSOURCE",
        )
        
        # Set placement at origin (geometry is in absolute coordinates)
        placement = _origin_placement(ifc_file)
        light_element.ObjectPlacement = placement
        
        # Create shape representation with all solids
        shape_rep = ifc_file.createIfcShapeRepresentation(
            context,
            "Body",
            "SweptSolid",
            solids
        )
        
        # Create product definition shape
        product_shape = ifc_file.createIfcProductDefinitionShape(
            None,
            None,
            [shape_rep]
        )
        
        # Assign representation
        light_element.Representation = product_shape
        
        # Assign to spatial container
        assign_to_container(ifc_file, [light_element], storey)

        # Lighting String provenance: which string, which column, where along it.
        lighting_string = light_data.get('lightingString')
        if isinstance(lighting_string, dict) and lighting_string.get('roadId'):
            add_custom_property_set(ifc_file, light_element, "Pset_InfraGrid_LightingString", {
                "StringId": str(lighting_string.get('roadId')),
                "StringName": lighting_string.get('stringName'),
                "ColumnKey": lighting_string.get('columnKey'),
                "Side": lighting_string.get('side'),
                "Chainage": lighting_string.get('chainage'),
                "SideOffset": lighting_string.get('sideOffsetM'),
                "FoundationDepth": lighting_string.get('foundationDepthM'),
                "ColumnHeight": pole_config.get('height'),
                "Wattage": (light_data.get('lightConfig') or {}).get('wattage'),
                "ColourTemperature": (light_data.get('lightConfig') or {}).get('colorTemperature'),
            })
        
        # Apply colors to individual components using shared cached surface styles
        def apply_color_to_solids(solids_list, color_hex, component_name):
            """Apply color to a list of solids using cached styled items"""
            if not solids_list or not color_hex:
                return
            style_assignment = _style_assignment_for(ifc_file, color_hex)
            if style_assignment is None:
                return
            for solid in solids_list:
                ifc_file.createIfcStyledItem(
                    solid,
                    [style_assignment],
                    None
                )
            log(f"[COLOR] Applied {color_hex} to {len(solids_list)} {component_name} parts")
        
        # Apply pole color
        if pole_solids and pole_color:
            apply_color_to_solids(pole_solids, pole_color, "pole")
        
        # Apply baseplate color (same as pole color for metal parts)
        if baseplate_solids and pole_color:
            apply_color_to_solids(baseplate_solids, pole_color, "baseplate")
        
        # Apply concrete color to foundation (default grey concrete)
        concrete_color = '#888888'  # Standard concrete grey
        if foundation_solids:
            apply_color_to_solids(foundation_solids, concrete_color, "foundation")
        
        # Apply housing color to fixture parts (remaining solids not in other lists)
        fixture_solids = [s for s in solids if s not in pole_solids and s not in baseplate_solids and s not in foundation_solids]
        if fixture_solids and housing_color:
            apply_color_to_solids(fixture_solids, housing_color, "fixture")
        
        log(f"[PUBLIC LIGHT]   ✅ Created successfully with {len(solids)} geometry parts")
        
        return light_element
        
    except Exception as error:
        log(f"[PUBLIC LIGHT] ❌ Error creating light {light_data.get('id', 'unknown')}: {error}")
        import traceback
        traceback.print_exc()
        return None


def add_hardstanding_to_ifc(
    ifc_file,
    storey,
    context,
    hardstanding_data,
    project_coords=None,
    coordinate_mode="absolute",
    origin_tuple=None,
    progress_callback=None,
):
    """Add a hardstanding area and its solid meshes (layers, kerbs, bedding, haunch) to IFC."""
    area_id = hardstanding_data.get("areaId", "Hardstanding")
    area_name = hardstanding_data.get("name", area_id)
    components = hardstanding_data.get("components", [])

    log(f"\n[HARDSTANDING] Adding area: {area_name}")
    log(f"[HARDSTANDING]   Components: {len(components)}")

    origin_tuple = origin_tuple or get_project_origin_tuple(project_coords)
    created_elements = []
    total_components = len(components)

    comp_type_to_ifc = {
        "layer": "hardstanding",
        "kerb": "kerb",
        "bedding": "bedding",
        "haunch": "haunch",
        "grading": "grading",
        "grading-skirt": "grading-skirt",
    }

    for comp_idx, component in enumerate(components):
        comp_type = component.get("type", "layer")
        color_hex = component.get("color")
        vertices = component.get("vertices", [])
        indices = component.get("indices", [])
        source_type = component.get("sourceType")
        layer_name = component.get("layerName")

        element_name = f"{area_name}_{comp_type}"
        if layer_name:
            element_name += f"_{layer_name}"
        if source_type:
            element_name += f"_{source_type}"

        log(
            f"[HARDSTANDING]   Component {comp_idx + 1}/{total_components}: "
            f"{comp_type} - {len(vertices)} vertices, {len(indices)} indices"
        )

        if progress_callback and (comp_idx % 5 == 0 or comp_idx == total_components - 1):
            progress_callback(
                comp_idx + 1,
                total_components,
                f"Processing component {comp_idx + 1}/{total_components}: {comp_type}",
            )

        if len(vertices) < 3 or len(indices) < 3:
            log(f"[HARDSTANDING]   ⚠️ Skipping {comp_type}: insufficient geometry")
            continue

        ifc_comp_type = comp_type_to_ifc.get(comp_type, "hardstanding")
        element = create_road_mesh_element(
            ifc_file,
            storey,
            context,
            element_name,
            component,
            origin_tuple,
            coordinate_mode,
            color_hex,
            ifc_comp_type,
        )
        if element:
            created_elements.append(element)
            log(f"[HARDSTANDING]   ✅ Created {comp_type} element: {element_name}")
        else:
            log(f"[HARDSTANDING]   ⚠️ Failed to create {comp_type} element: {element_name}")

    log(f"[HARDSTANDING]   ✅ Area created with {len(created_elements)} elements")
    return created_elements


def add_drainage_elements_to_ifc(
    ifc_file,
    storey,
    context,
    element_data,
    project_coords=None,
    coordinate_mode="absolute",
    origin_tuple=None,
    progress_callback=None,
):
    """Add drainage mesh elements (ACO channels, BWH covers, saddle connections) to IFC."""
    element_id = element_data.get("elementId", "Drainage")
    element_name = element_data.get("name", element_id)
    element_type = element_data.get("elementType", "drainage")
    components = element_data.get("components", [])

    log(f"\n[DRAINAGE] Adding element: {element_name} ({element_type})")
    log(f"[DRAINAGE]   Components: {len(components)}")

    origin_tuple = origin_tuple or get_project_origin_tuple(project_coords)
    created_elements = []
    total_components = len(components)

    comp_type_to_ifc = {
        "aco-body": "aco-channel",
        "aco-grate-frame": "aco-grate",
        "aco-grate-bars": "aco-grate",
        "aco-concrete": "aco-concrete",
        "bwh-cover": "bwh-cover",
        "bwh-saddle": "bwh-saddle",
    }

    for comp_idx, component in enumerate(components):
        comp_type = component.get("type", "aco-body")
        color_hex = component.get("color")
        vertices = component.get("vertices", [])
        indices = component.get("indices", [])
        part_name = component.get("partName")

        mesh_label = f"{element_name}_{comp_type}"
        if part_name:
            mesh_label += f"_{part_name}"

        log(
            f"[DRAINAGE]   Component {comp_idx + 1}/{total_components}: "
            f"{comp_type} - {len(vertices)} vertices, {len(indices)} indices"
        )

        if progress_callback and (comp_idx % 5 == 0 or comp_idx == total_components - 1):
            progress_callback(
                comp_idx + 1,
                total_components,
                f"Processing component {comp_idx + 1}/{total_components}: {comp_type}",
            )

        if len(vertices) < 3 or len(indices) < 3:
            log(f"[DRAINAGE]   ⚠️ Skipping {comp_type}: insufficient geometry")
            continue

        ifc_comp_type = comp_type_to_ifc.get(comp_type, element_type)
        mesh_element = create_road_mesh_element(
            ifc_file,
            storey,
            context,
            mesh_label,
            component,
            origin_tuple,
            coordinate_mode,
            color_hex,
            ifc_comp_type,
        )
        if mesh_element:
            created_elements.append(mesh_element)
            log(f"[DRAINAGE]   ✅ Created {comp_type} element: {mesh_label}")
        else:
            log(f"[DRAINAGE]   ⚠️ Failed to create {comp_type} element: {mesh_label}")

    log(f"[DRAINAGE]   ✅ Element created with {len(created_elements)} mesh parts")
    return created_elements


def add_retaining_wall_to_ifc(
    ifc_file,
    storey,
    context,
    wall_data,
    project_coords=None,
    coordinate_mode="absolute",
    origin_tuple=None,
    progress_callback=None,
):
    """Add a retaining wall run to IFC.

    A wall arrives as one triangulated component per structural part — stem,
    footing, coping, piles, weep holes — each exported as its own IFC class
    (IfcWall, IfcFooting, IfcBeam, IfcPile, IfcPipeSegment) so a receiving model
    can tell a foundation from the wall standing on it.

    Every part carries the run's Pset_InfraGridRetainingWall. Heights and
    thicknesses in it are ranges and integrals over the run, not single figures:
    a wall following ground has a different section at every station.
    """
    wall_id = wall_data.get("wallId", "RetainingWall")
    wall_name = wall_data.get("name", wall_id)
    wall_type = wall_data.get("retainingWallType", "normal")
    metadata = wall_data.get("metadata") or {}
    components = wall_data.get("components", [])

    log(f"\n[RETAINING WALL] Adding wall: {wall_name} ({wall_type})")
    log(f"[RETAINING WALL]   Components: {len(components)}")

    origin_tuple = origin_tuple or get_project_origin_tuple(project_coords)
    created_elements = []
    total_components = len(components)

    for comp_idx, component in enumerate(components):
        color_hex = component.get("color")
        vertices = component.get("vertices", [])
        indices = component.get("indices", [])
        part_name = component.get("partName")
        comp_type = component.get("type", "wall-stem")

        mesh_label = wall_name
        if part_name and total_components > 1:
            mesh_label += f"_{part_name}"

        log(
            f"[RETAINING WALL]   Component {comp_idx + 1}/{total_components} ({comp_type}): "
            f"{len(vertices)} vertices, {len(indices)} indices"
        )

        if progress_callback and (comp_idx % 5 == 0 or comp_idx == total_components - 1):
            progress_callback(
                comp_idx + 1,
                total_components,
                f"Processing component {comp_idx + 1}/{total_components}",
            )

        if len(vertices) < 3 or len(indices) < 3:
            log(f"[RETAINING WALL]   ⚠️ Skipping component: insufficient geometry")
            continue

        # Each part maps to its own IFC class in create_road_mesh_element:
        # wall-stem → IfcWall, wall-footing → IfcFooting, wall-pile → IfcPile,
        # wall-coping → IfcBeam, wall-drainage → IfcPipeSegment.
        element = create_road_mesh_element(
            ifc_file,
            storey,
            context,
            mesh_label,
            component,
            origin_tuple,
            coordinate_mode,
            color_hex,
            comp_type,
        )
        if not element:
            log(f"[RETAINING WALL]   ⚠️ Failed to create element: {mesh_label}")
            continue

        try:
            add_custom_property_set(ifc_file, element, "Pset_InfraGridRetainingWall", {
                "WallId": wall_id,
                "RetainingWallType": wall_type,
                "Part": comp_type,
                "Facing": metadata.get("facing"),
                "OwnerId": metadata.get("ownerId"),
                "LengthM": metadata.get("lengthM"),
                "FaceAreaM2": metadata.get("faceAreaM2"),
                "MaxHeightM": metadata.get("maxHeightM"),
                "MeanHeightM": metadata.get("meanHeightM"),
                "ConcreteVolumeM3": metadata.get("concreteVolumeM3"),
                "StemVolumeM3": metadata.get("stemVolumeM3"),
                "FootingVolumeM3": metadata.get("footingVolumeM3"),
                "CopingVolumeM3": metadata.get("copingVolumeM3"),
                "CrestLevelStartM": metadata.get("crestLevelStartM"),
                "CrestLevelEndM": metadata.get("crestLevelEndM"),
                "MaxCrestLevelM": metadata.get("maxCrestLevelM"),
                "MinToeLevelM": metadata.get("minToeLevelM"),
                "MaxEmbedmentM": metadata.get("maxEmbedmentM"),
                "MinStemThicknessM": metadata.get("minStemThicknessM"),
                "MaxStemThicknessM": metadata.get("maxStemThicknessM"),
                "MaxFootingWidthM": metadata.get("maxFootingWidthM"),
                "MaxFootingThicknessM": metadata.get("maxFootingThicknessM"),
                "MaxToeWidthM": metadata.get("maxToeWidthM"),
                "MaxHeelWidthM": metadata.get("maxHeelWidthM"),
                "BatterRatio": metadata.get("batterRatio"),
                "PileDiameterM": metadata.get("pileDiameterM"),
                "PileSpacingM": metadata.get("pileSpacingM"),
                "PileCount": metadata.get("pileCount"),
                "DrainageEnabled": metadata.get("drainageEnabled"),
                "WeepHoleSpacingM": metadata.get("weepHoleSpacingM"),
                "WeepHoleCount": metadata.get("weepHoleCount"),
                "FollowMode": metadata.get("followMode"),
                "StepBayWidthM": metadata.get("stepBayWidthM"),
                "StepBayCount": metadata.get("stepBayCount"),
            })
        except Exception as e:
            log(f"[RETAINING WALL]   ⚠️ WARNING: Could not apply wall properties: {e}")

        created_elements.append(element)
        log(f"[RETAINING WALL]   ✅ Created wall element: {mesh_label} ({comp_type})")

    log(f"[RETAINING WALL]   ✅ Wall created with {len(created_elements)} mesh parts")
    return created_elements


def add_site_mesh_element_to_ifc(
    ifc_file,
    storey,
    context,
    element_data,
    project_coords=None,
    coordinate_mode="absolute",
    origin_tuple=None,
    progress_callback=None,
):
    """Add a generic site mesh element to IFC.

    Element types map to IFC classes:
      building           -> IfcBuildingElementProxy (walls + roof components)
      duct               -> IfcDuctSegment (+ proxy hangers)
      cable-tray         -> IfcCableCarrierSegment (+ proxy hangers)
      terrain            -> IfcGeographicElement (TERRAIN)
      pipe-flow-arrow    -> IfcBuildingElementProxy (embossed flow direction triangles)
      pipe-gradient-stamp -> IfcBuildingElementProxy (embossed gradient / diameter labels)
      pipe-flow-sticker  -> IfcBuildingElementProxy (combined sticker mesh fallback)
      chamber-level-sticker -> IfcBuildingElementProxy (embossed IL/CL level labels)
      electrical-utility -> IfcBuildingElementProxy (manufacturer IFC/FBX body)
                           + IfcPipeSegment (conduit spur)
      attenuation-tank   -> IfcBuildingElementProxy (tank structure / grate / cover)
      gulley-pot         -> IfcBuildingElementProxy (standalone pot body)
      headwall           -> IfcBuildingElementProxy (head wall, wings, apron)
      drainage-unit      -> IfcBuildingElementProxy (manufacturer body on a chamber)
      traffic-signal     -> IfcColumn / IfcLightFixture / proxy (pole, heads, aspects)
      parking-lot        -> IfcSlab PAVING (markings, islands, kerbs)
                           + IfcLightFixture / IfcElectricDistributionBoard /
                             IfcBuildingElementProxy furniture, IfcGeographicElement trees
    """
    element_id = element_data.get("elementId", "SiteElement")
    element_name = element_data.get("name", element_id)
    element_type = element_data.get("elementType", "building")
    metadata = element_data.get("metadata") or {}
    components = element_data.get("components", [])

    log(f"\n[SITE MESH] Adding element: {element_name} ({element_type})")
    log(f"[SITE MESH]   Components: {len(components)}")

    origin_tuple = origin_tuple or get_project_origin_tuple(project_coords)
    created_elements = []
    total_components = len(components)
    is_steps = element_type == "steps"
    culvert_part_types = {
        "barrel", "culvert-barrel", "barrel-roof", "barrel-wall", "barrel-haunch",
        "concrete-surround", "footing", "culvert-bedding",
        "inlet-apron", "outlet-apron",
        "inlet-headwall", "outlet-headwall",
        "inlet-wing-left", "inlet-wing-right", "outlet-wing-left", "outlet-wing-right",
        "inlet-cutoff", "outlet-cutoff",
        "inlet-flare-cheek", "outlet-flare-cheek",
        "inlet-cutwater", "outlet-cutwater",
        "inlet-coping", "outlet-coping",
        "inlet-handrail", "outlet-handrail",
        "inlet-grille", "outlet-grille",
        "segment-joint",
    }

    for comp_idx, component in enumerate(components):
        comp_type = component.get("type", element_type)
        color_hex = component.get("color")
        vertices = component.get("vertices", [])
        indices = component.get("indices", [])
        part_name = component.get("partName")

        mesh_label = element_name
        if total_components > 1:
            mesh_label += f"_{part_name or comp_type}_{comp_idx + 1}"

        log(
            f"[SITE MESH]   Component {comp_idx + 1}/{total_components}: "
            f"{comp_type} - {len(vertices)} vertices, {len(indices)} indices"
        )

        if progress_callback and (comp_idx % 5 == 0 or comp_idx == total_components - 1):
            progress_callback(
                comp_idx + 1,
                total_components,
                f"Processing component {comp_idx + 1}/{total_components}: {comp_type}",
            )

        if len(vertices) < 3 or len(indices) < 3:
            log(f"[SITE MESH]   ⚠️ Skipping {comp_type}: insufficient geometry")
            continue

        element = create_road_mesh_element(
            ifc_file,
            storey,
            context,
            mesh_label,
            component,
            origin_tuple,
            coordinate_mode,
            color_hex,
            comp_type,
            is_site_mesh=True,
            skip_container=is_steps,
        )
        if not element:
            log(f"[SITE MESH]   ⚠️ Failed to create element: {mesh_label}")
            continue

        try:
            pset_values = {
                "ElementId": element_id,
                "ElementType": element_type,
                "ComponentType": comp_type,
            }
            for key, value in metadata.items():
                # Pset property names are conventionally PascalCase.
                pset_values[str(key)[:1].upper() + str(key)[1:]] = value
            add_custom_property_set(ifc_file, element, "Pset_InfraGridSiteElement", pset_values)

            if element_type == "culvert" or comp_type in culvert_part_types:
                culvert_pset = {
                    "ElementId": element_id,
                    "Part": comp_type,
                    "Shape": metadata.get("shape"),
                    "Material": metadata.get("material"),
                    "Columns": metadata.get("columns"),
                    "Rows": metadata.get("rows"),
                }
                add_custom_property_set(ifc_file, element, "Pset_InfraGridCulvert", culvert_pset)

            if (
                element_type in ("ground-model", "ground-model-stratum", "ground-model-borehole")
                or comp_type in ("ground-model-stratum", "ground-model-borehole")
            ):
                gm_pset = {
                    "ElementId": element_id,
                    "ComponentType": comp_type,
                }
                for key, value in metadata.items():
                    gm_pset[str(key)[:1].upper() + str(key)[1:]] = value
                add_custom_property_set(ifc_file, element, "Pset_InfraGridGroundModel", gm_pset)
        except Exception as e:
            log(f"[SITE MESH]   ⚠️ WARNING: Could not apply site element properties: {e}")

        created_elements.append(element)
        log(f"[SITE MESH]   ✅ Created {comp_type} element: {mesh_label}")

    if is_steps and created_elements:
        try:
            stair_parent = ifc_run(
                "root.create_entity",
                file=ifc_file,
                ifc_class="IfcStair",
                name=element_name,
                predefined_type="USERDEFINED",
            )
            stair_parent.ObjectType = str(metadata.get("stepType") or "Stair")
            stair_parent.ObjectPlacement = ifc_file.createIfcLocalPlacement(
                None,
                ifc_file.createIfcAxis2Placement3D(
                    ifc_file.createIfcCartesianPoint((0.0, 0.0, 0.0)),
                    ifc_file.createIfcDirection((0.0, 0.0, 1.0)),
                    ifc_file.createIfcDirection((1.0, 0.0, 0.0)),
                ),
            )
            # Only the stair assembly is contained in the spatial structure; its parts are
            # aggregated via IfcRelAggregates (IFC forbids both containment and aggregation).
            assign_to_container(ifc_file, [stair_parent], storey)
            ifc_file.create_entity(
                "IfcRelAggregates",
                GlobalId=ifcopenshell.guid.new(),
                OwnerHistory=stair_parent.OwnerHistory,
                RelatingObject=stair_parent,
                RelatedObjects=created_elements,
            )
            add_custom_property_set(ifc_file, stair_parent, "Pset_StairCommon", {
                "Reference": element_name,
                "IsExternal": True,
                "NumberOfRiser": int(metadata.get("numberOfRisers") or 0),
                "RiserHeight": float(metadata.get("riserHeightMm") or 0) / 1000.0,
                "TreadLength": float(metadata.get("treadLengthMm") or 0) / 1000.0,
            })
            add_custom_property_set(ifc_file, stair_parent, "Pset_InfraGridStair", {
                "ElementId": element_id,
                "StepType": str(metadata.get("stepType") or ""),
                "StandardId": str(metadata.get("standardId") or ""),
                "TotalRiseM": float(metadata.get("totalRiseM") or 0),
                "TotalRunM": float(metadata.get("totalRunM") or 0),
                "StructureVolumeM3": float(metadata.get("structureVolumeM3") or 0),
                "RailingLengthM": float(metadata.get("railingLengthM") or 0),
            })
        except Exception as e:
            log(f"[SITE MESH]   ⚠️ WARNING: Could not wrap IfcStair parent: {e}")
            assign_to_container(ifc_file, created_elements, storey)

    log(f"[SITE MESH]   ✅ Element created with {len(created_elements)} mesh parts")
    return created_elements


def export_chambers_to_ifc(
    chambers_data,
    output_path,
    project_coords=None,
    pipes_data=None,
    cable_trays_data=None,
    hangers_data=None,
    public_lights_data=None,
    light_connections_data=None,
    roads_data=None,
    hardstandings_data=None,
    drainage_elements_data=None,
    retaining_walls_data=None,
    site_mesh_elements_data=None,
    coordinate_mode="absolute",
    progress_callback=None,
    watermain_fittings_data=None,
    ifc_schema=DEFAULT_IFC_SCHEMA,
    ducts_data=None,
    duct_hangers_data=None,
):
    """
    Export chambers, pipes, roads, hardstandings, public lights, and light connections to IFC file
    
    Args:
        chambers_data: List of chamber dictionaries
        output_path: Output IFC file path
        project_coords: Optional project coordinate system info
        pipes_data: Optional list of pipe dictionaries
        public_lights_data: Optional list of public light dictionaries
        light_connections_data: Optional list of light connection dictionaries
        roads_data: Optional list of road dictionaries with components
        hardstandings_data: Optional list of hardstanding area dictionaries with components
    """
    ifc_file = None
    skipped = []

    def guarded_add(kind, item, name_keys, build):
        """One bad element is logged and left out; the rest of the model still exports."""
        try:
            since_id = max_entity_id(ifc_file)
            result = build()
            try:
                apply_design_status(ifc_file, since_id, ifc_design_status(item))
            except Exception as status_error:
                log(f"[EXPORT] ⚠️ Status not written for {kind}: {status_error}")
            return result
        except Exception as e:
            name = None
            if isinstance(item, dict):
                name = next((item.get(key) for key in name_keys if item.get(key)), None)
            name = str(name or kind)
            log(f"[EXPORT] ⚠️ Skipped {kind} '{name}': {e}")
            import traceback
            traceback.print_exc()
            skipped.append({"kind": kind, "name": name, "error": str(e)})
            return None

    try:
        chamber_count = len(chambers_data)
        pipe_count = len(pipes_data) if pipes_data else 0
        tray_count = len(cable_trays_data) if cable_trays_data else 0
        hanger_count = len(hangers_data) if hangers_data else 0
        public_light_count = len(public_lights_data) if public_lights_data else 0
        light_connection_count = len(light_connections_data) if light_connections_data else 0
        road_count = len(roads_data) if roads_data else 0
        hardstanding_count = len(hardstandings_data) if hardstandings_data else 0
        drainage_count = len(drainage_elements_data) if drainage_elements_data else 0
        retaining_wall_count = len(retaining_walls_data) if retaining_walls_data else 0
        site_mesh_count = len(site_mesh_elements_data) if site_mesh_elements_data else 0
        watermain_fitting_count = len(watermain_fittings_data) if watermain_fittings_data else 0
        total_items = chamber_count + pipe_count + tray_count + hanger_count + public_light_count + light_connection_count + road_count + hardstanding_count + drainage_count + retaining_wall_count + site_mesh_count + watermain_fitting_count
        log(
            f"[EXPORT] Starting export with {chamber_count} chambers, {pipe_count} pipes, {tray_count} cable trays, {hanger_count} hangers, {public_light_count} public lights, {light_connection_count} light connections, {road_count} roads, {hardstanding_count} hardstandings, {drainage_count} drainage elements, {retaining_wall_count} retaining walls, {site_mesh_count} site mesh elements, and {watermain_fitting_count} watermain fittings"
        )

        coordinate_mode = (coordinate_mode or "absolute").lower()
        if coordinate_mode not in ("absolute", "project"):
            log(f"[EXPORT] ⚠️ Unknown coordinate_mode '{coordinate_mode}', defaulting to 'absolute'")
            coordinate_mode = "absolute"
        ifc_schema = normalize_ifc_schema(ifc_schema)
        log(f"[EXPORT] Coordinate mode: {coordinate_mode.upper()}, IFC schema: {ifc_schema}")
        if ducts_data or duct_hangers_data:
            log(f"[EXPORT] Note: received {len(ducts_data or [])} legacy ducts and {len(duct_hangers_data or [])} legacy ductHangers (live ducts export via siteMeshElements)")

        origin_tuple = get_project_origin_tuple(project_coords)

        project_name = (project_coords or {}).get("name", DEFAULT_PROJECT_NAME)
        ifc_file, storey, context = create_ifc_file(
            project_name,
            project_coords,
            coordinate_mode=coordinate_mode,
            ifc_schema=ifc_schema,
        )
        site_entities = ifc_file.by_type("IfcSite")
        site = site_entities[0] if site_entities else storey
        containers = _SpatialContainers(ifc_file, site, storey)
        
        if progress_callback:
            progress_callback("create_file", 0, total_items, "IFC file created")

        # Export chambers
        current_item = 0
        for index, chamber in enumerate(chambers_data, start=1):
            log(
                f"[EXPORT] Adding chamber {index}/{chamber_count}: {chamber.get('name', chamber.get('id'))}"
            )
            guarded_add('chamber', chamber, ('name', 'id'), lambda: add_chamber_to_ifc(
                ifc_file,
                containers.facility(),
                context,
                chamber,
                project_coords,
                coordinate_mode=coordinate_mode,
                origin_tuple=origin_tuple,
            ))
            current_item += 1
            if progress_callback:
                progress_callback("chambers", current_item, total_items, f"Added chamber {index}/{chamber_count}")

        # Export pipes
        pipes_created = 0
        pipes_skipped = 0
        straight_count = 0
        bend_count = 0
        pipes_by_service = {}
        
        if pipes_data:
            for index, pipe in enumerate(pipes_data, start=1):
                log(f"[EXPORT] Adding pipe {index}/{pipe_count}: {pipe.get('pipeId', 'Pipe')}")
                result = guarded_add('pipe', pipe, ('pipeId',), lambda: add_pipe_to_ifc(
                    ifc_file,
                    containers.facility(),
                    context,
                    pipe,
                    project_coords,
                    coordinate_mode=coordinate_mode,
                    origin_tuple=origin_tuple,
                ))
                if result:
                    pipes_created += 1
                    pipes_by_service.setdefault(
                        service_category_name(pipe.get('utilityType')), []
                    ).append(result)
                    if pipe.get('isBend', False):
                        bend_count += 1
                    else:
                        straight_count += 1
                else:
                    pipes_skipped += 1
                current_item += 1
                if progress_callback:
                    progress_callback("pipes", current_item, total_items, f"Added pipe {index}/{pipe_count}")
            
            log(f"\n[EXPORT] ═══ PIPE SUMMARY ═══")
            log(f"[EXPORT] Total pipes requested: {pipe_count}")
            log(f"[EXPORT] Pipes created: {pipes_created}")
            log(f"[EXPORT] Pipes skipped: {pipes_skipped}")
            log(f"[EXPORT] Breakdown: {straight_count} straights, {bend_count} bends")
            log(f"[EXPORT] ═══════════════════\n")
            try:
                group_pipes_by_service(ifc_file, pipes_by_service)
            except Exception as e:
                log(f"[EXPORT] ⚠️ WARNING: Could not group pipes by service: {e}")

        # Export cable trays
        if cable_trays_data:
            for index, tray in enumerate(cable_trays_data, start=1):
                log(
                    f"[EXPORT] Adding cable tray {index}/{tray_count}: {tray.get('trayId', 'CableTray')}"
                )
                guarded_add('cable tray', tray, ('trayId',), lambda: add_cable_tray_to_ifc(
                    ifc_file,
                    containers.facility(),
                    context,
                    tray,
                    project_coords,
                    coordinate_mode=coordinate_mode,
                    origin_tuple=origin_tuple,
                ))
                current_item += 1
                if progress_callback:
                    progress_callback("cable_trays", current_item, total_items, f"Added cable tray {index}/{tray_count}")

        # Export hangers
        if hangers_data:
            for index, hanger in enumerate(hangers_data, start=1):
                log(
                    f"[EXPORT] Adding hanger {index}/{hanger_count}: {hanger.get('hangerId', 'Hanger')}"
                )
                guarded_add('hanger', hanger, ('hangerId',), lambda: add_hanger_to_ifc(
                    ifc_file,
                    containers.facility(),
                    context,
                    hanger,
                    project_coords,
                    coordinate_mode=coordinate_mode,
                    origin_tuple=origin_tuple,
                ))
                current_item += 1
                if progress_callback:
                    progress_callback("hangers", current_item, total_items, f"Added hanger {index}/{hanger_count}")

        # Export public lights and signs (poles, fixtures, baseplates, foundations, sign plates)
        public_lights_created = 0
        signs_created = 0
        if public_lights_data:
            for index, light in enumerate(public_lights_data, start=1):
                light_ref = light.get('referenceId') or light.get('id', 'Light')
                element_type = light.get('type', 'light')
                type_label = 'sign' if element_type == 'sign' else 'light'
                light_container = containers.road() if element_type == 'sign' else containers.facility()
                log(
                    f"[EXPORT] Adding public {type_label} {index}/{public_light_count}: {light_ref}"
                )
                result = guarded_add('light', light, ('referenceId', 'id'), lambda: add_public_light_to_ifc(
                    ifc_file,
                    light_container,
                    context,
                    light,
                    project_coords,
                    coordinate_mode=coordinate_mode,
                    origin_tuple=origin_tuple,
                ))
                if result:
                    if element_type == 'sign':
                        signs_created += 1
                    else:
                        public_lights_created += 1
                current_item += 1
                if progress_callback:
                    progress_callback("public_lights", current_item, total_items, f"Added public {type_label} {index}/{public_light_count}")
            
            log(f"\n[EXPORT] ═══ PUBLIC LIGHT/SIGN SUMMARY ═══")
            log(f"[EXPORT] Total elements requested: {public_light_count}")
            log(f"[EXPORT] Lights created: {public_lights_created}")
            log(f"[EXPORT] Signs created: {signs_created}")
            log(f"[EXPORT] ═════════════════════════════════\n")

        # Export light connections (public lighting conduits)
        light_connections_created = 0
        if light_connections_data:
            for index, connection in enumerate(light_connections_data, start=1):
                log(
                    f"[EXPORT] Adding light connection {index}/{light_connection_count}: {connection.get('connectionId', 'LightConnection')}"
                )
                result = guarded_add('light connection', connection, ('connectionId',), lambda: add_light_connection_to_ifc(
                    ifc_file,
                    containers.facility(),
                    context,
                    connection,
                    project_coords,
                    coordinate_mode=coordinate_mode,
                    origin_tuple=origin_tuple,
                ))
                if result:
                    light_connections_created += 1
                current_item += 1
                if progress_callback:
                    progress_callback("light_connections", current_item, total_items, f"Added light connection {index}/{light_connection_count}")
            
            log(f"\n[EXPORT] ═══ LIGHT CONNECTION SUMMARY ═══")
            log(f"[EXPORT] Total light connections requested: {light_connection_count}")
            log(f"[EXPORT] Light connections created: {light_connections_created}")
            log(f"[EXPORT] ═══════════════════════════════\n")

        # Export roads (carriageway, kerbs, footways, bedding, haunch)
        roads_created = 0
        road_components_created = 0
        if roads_data:
            for index, road in enumerate(roads_data, start=1):
                log(
                    f"[EXPORT] Adding road {index}/{road_count}: {road.get('name', road.get('roadId', 'Road'))}"
                )
                # Create a component-level progress callback for this road
                road_components = road.get("components", [])
                road_component_count = len(road_components)
                road_start_item = current_item
                has_bridge_parts = any(
                    isinstance(c, dict) and c.get("type") in BRIDGE_COMP_TYPES
                    for c in road_components
                )
                road_container = containers.road()
                bridge_container = containers.bridge() if has_bridge_parts else None
                
                def road_progress_callback(comp_idx, comp_total, comp_message):
                    """Progress callback for individual road components"""
                    nonlocal current_item
                    # Update current_item based on component progress within this road
                    # Distribute the road's "weight" (1 item) across its components
                    component_progress = (comp_idx / comp_total) if comp_total > 0 else 0
                    # current_item stays at road_start_item until road is complete
                    # But we can show component-level progress in the message
                    if progress_callback:
                        progress_callback(
                            "roads", 
                            road_start_item,  # Still at start of this road
                            total_items, 
                            f"Road {index}/{road_count}: {comp_message} ({comp_idx}/{comp_total} components)"
                        )
                
                result = guarded_add('road', road, ('name', 'roadId'), lambda: add_road_to_ifc(
                    ifc_file,
                    road_container,
                    context,
                    road,
                    project_coords,
                    coordinate_mode=coordinate_mode,
                    origin_tuple=origin_tuple,
                    progress_callback=road_progress_callback if progress_callback else None,
                    bridge_container=bridge_container,
                ))
                if result:
                    roads_created += 1
                    road_components_created += len(result)
                current_item += 1
                if progress_callback:
                    progress_callback("roads", current_item, total_items, f"Completed road {index}/{road_count} ({road_component_count} components)")
            
            log(f"\n[EXPORT] ═══ ROAD SUMMARY ═══")
            log(f"[EXPORT] Total roads requested: {road_count}")
            log(f"[EXPORT] Roads created: {roads_created}")
            log(f"[EXPORT] Road components created: {road_components_created}")
            log(f"[EXPORT] ═════════════════════\n")

        # Export hardstanding areas (paved surfaces, kerbs, build-up layers)
        hardstandings_created = 0
        hardstanding_components_created = 0
        if hardstandings_data:
            for index, hardstanding in enumerate(hardstandings_data, start=1):
                log(
                    f"[EXPORT] Adding hardstanding {index}/{hardstanding_count}: "
                    f"{hardstanding.get('name', hardstanding.get('areaId', 'Hardstanding'))}"
                )
                components = hardstanding.get("components", [])
                hardstanding_start_item = current_item

                def hardstanding_progress_callback(comp_idx, comp_total, comp_message):
                    if progress_callback:
                        progress_callback(
                            "hardstandings",
                            hardstanding_start_item,
                            total_items,
                            f"Hardstanding {index}/{hardstanding_count}: {comp_message} ({comp_idx}/{comp_total} components)",
                        )

                result = guarded_add('hardstanding', hardstanding, ('name', 'areaId'), lambda: add_hardstanding_to_ifc(
                    ifc_file,
                    containers.road(),
                    context,
                    hardstanding,
                    project_coords,
                    coordinate_mode=coordinate_mode,
                    origin_tuple=origin_tuple,
                    progress_callback=hardstanding_progress_callback if progress_callback else None,
                ))
                if result:
                    hardstandings_created += 1
                    hardstanding_components_created += len(result)
                current_item += 1
                if progress_callback:
                    progress_callback(
                        "hardstandings",
                        current_item,
                        total_items,
                        f"Completed hardstanding {index}/{hardstanding_count} ({len(components)} components)",
                    )

            log(f"\n[EXPORT] ═══ HARDSTANDING SUMMARY ═══")
            log(f"[EXPORT] Total hardstandings requested: {hardstanding_count}")
            log(f"[EXPORT] Hardstandings created: {hardstandings_created}")
            log(f"[EXPORT] Hardstanding components created: {hardstanding_components_created}")
            log(f"[EXPORT] ═══════════════════════════\n")

        # Export drainage mesh elements (ACO channels, BWH covers, saddle connections)
        drainage_elements_created = 0
        drainage_components_created = 0
        if drainage_elements_data:
            drainage_count = len(drainage_elements_data)
            log(f"\n[EXPORT] ═══ DRAINAGE ELEMENTS ═══")
            log(f"[EXPORT] Total drainage elements requested: {drainage_count}")

            for index, element in enumerate(drainage_elements_data, start=1):
                element_name = element.get("name", element.get("elementId", "Drainage"))
                components = element.get("components", [])
                drainage_start_item = current_item

                def drainage_progress_callback(comp_idx, comp_total, comp_message):
                    if progress_callback:
                        progress_callback(
                            "drainage",
                            drainage_start_item,
                            total_items,
                            f"Drainage {index}/{drainage_count}: {comp_message} ({comp_idx}/{comp_total} components)",
                        )

                result = guarded_add('drainage element', element, ('name', 'elementId'), lambda: add_drainage_elements_to_ifc(
                    ifc_file,
                    containers.facility(),
                    context,
                    element,
                    project_coords,
                    coordinate_mode=coordinate_mode,
                    origin_tuple=origin_tuple,
                    progress_callback=drainage_progress_callback if progress_callback else None,
                ))
                if result:
                    drainage_elements_created += 1
                    drainage_components_created += len(result)
                current_item += 1
                if progress_callback:
                    progress_callback(
                        "drainage",
                        current_item,
                        total_items,
                        f"Completed drainage element {index}/{drainage_count} ({len(components)} components)",
                    )

            log(f"\n[EXPORT] ═══ DRAINAGE SUMMARY ═══")
            log(f"[EXPORT] Total drainage elements requested: {drainage_count}")
            log(f"[EXPORT] Drainage elements created: {drainage_elements_created}")
            log(f"[EXPORT] Drainage components created: {drainage_components_created}")
            log(f"[EXPORT] ═══════════════════════════\n")

        # Export retaining walls (concrete/RC, sheet pile, secant pile)
        retaining_walls_created = 0
        retaining_wall_components_created = 0
        if retaining_walls_data:
            log(f"\n[EXPORT] ═══ RETAINING WALLS ═══")
            log(f"[EXPORT] Total retaining walls requested: {retaining_wall_count}")

            for index, wall in enumerate(retaining_walls_data, start=1):
                wall_name = wall.get("name", wall.get("wallId", "RetainingWall"))
                wall_start_item = current_item

                def wall_progress_callback(comp_idx, comp_total, comp_message):
                    if progress_callback:
                        progress_callback(
                            "retaining_walls",
                            wall_start_item,
                            total_items,
                            f"Retaining wall {index}/{retaining_wall_count}: {comp_message} ({comp_idx}/{comp_total} components)",
                        )

                result = guarded_add('retaining wall', wall, ('name', 'wallId'), lambda: add_retaining_wall_to_ifc(
                    ifc_file,
                    containers.road(),
                    context,
                    wall,
                    project_coords,
                    coordinate_mode=coordinate_mode,
                    origin_tuple=origin_tuple,
                    progress_callback=wall_progress_callback if progress_callback else None,
                ))
                if result:
                    retaining_walls_created += 1
                    retaining_wall_components_created += len(result)
                current_item += 1
                if progress_callback:
                    progress_callback(
                        "retaining_walls",
                        current_item,
                        total_items,
                        f"Completed retaining wall {index}/{retaining_wall_count}",
                    )

            log(f"\n[EXPORT] ═══ RETAINING WALL SUMMARY ═══")
            log(f"[EXPORT] Total retaining walls requested: {retaining_wall_count}")
            log(f"[EXPORT] Retaining walls created: {retaining_walls_created}")
            log(f"[EXPORT] Retaining wall components created: {retaining_wall_components_created}")
            log(f"[EXPORT] ═══════════════════════════════\n")

        # Export generic site mesh elements (buildings, ducts, cable trays, terrain, ground model, culverts, steps)
        site_mesh_created = 0
        site_mesh_components_created = 0
        if site_mesh_elements_data:
            log(f"\n[EXPORT] ═══ SITE MESH ELEMENTS ═══")
            log(f"[EXPORT] Total site mesh elements requested: {site_mesh_count}")

            for index, element in enumerate(site_mesh_elements_data, start=1):
                site_mesh_start_item = current_item
                site_mesh_container = containers.for_site_mesh_element(
                    element.get("elementType"),
                    element.get("components"),
                )

                def site_mesh_progress_callback(comp_idx, comp_total, comp_message):
                    if progress_callback:
                        progress_callback(
                            "site_mesh",
                            site_mesh_start_item,
                            total_items,
                            f"Site element {index}/{site_mesh_count}: {comp_message} ({comp_idx}/{comp_total} components)",
                        )

                result = guarded_add('site element', element, ('name', 'elementId'), lambda: add_site_mesh_element_to_ifc(
                    ifc_file,
                    site_mesh_container,
                    context,
                    element,
                    project_coords,
                    coordinate_mode=coordinate_mode,
                    origin_tuple=origin_tuple,
                    progress_callback=site_mesh_progress_callback if progress_callback else None,
                ))
                if result:
                    site_mesh_created += 1
                    site_mesh_components_created += len(result)
                current_item += 1
                if progress_callback:
                    progress_callback(
                        "site_mesh",
                        current_item,
                        total_items,
                        f"Completed site element {index}/{site_mesh_count}",
                    )

            log(f"\n[EXPORT] ═══ SITE MESH SUMMARY ═══")
            log(f"[EXPORT] Total site mesh elements requested: {site_mesh_count}")
            log(f"[EXPORT] Site mesh elements created: {site_mesh_created}")
            log(f"[EXPORT] Site mesh components created: {site_mesh_components_created}")
            log(f"[EXPORT] ═══════════════════════════\n")

        # Export watermain fittings (LOD 400 pressurised-main assemblies) + ports
        watermain_fittings_created = 0
        watermain_ports_connected = 0
        if watermain_fittings_data:
            log(f"\n[EXPORT] ═══ WATERMAIN FITTINGS ═══")
            log(f"[EXPORT] Total watermain fittings requested: {watermain_fitting_count}")
            port_registry = {}
            for index, fitting in enumerate(watermain_fittings_data, start=1):
                try:
                    since_id = max_entity_id(ifc_file)
                    element, ports = add_watermain_fitting_to_ifc(
                        ifc_file,
                        containers.facility(),
                        context,
                        fitting,
                        project_coords,
                        coordinate_mode=coordinate_mode,
                        origin_tuple=origin_tuple,
                    )
                    apply_design_status(ifc_file, since_id, ifc_design_status(fitting))
                except Exception as e:
                    log(f"[EXPORT] ❌ Watermain fitting {index} failed: {e}")
                    import traceback
                    traceback.print_exc()
                    skipped.append({
                        "kind": "watermain fitting",
                        "name": str(fitting.get("fittingId") or f"fitting {index}"),
                        "error": str(e),
                    })
                    element, ports = None, []
                if element is not None:
                    watermain_fittings_created += 1
                    port_registry[fitting.get("fittingId", f"fitting_{index}")] = ports
                current_item += 1
                if progress_callback and (index % 10 == 0 or index == watermain_fitting_count):
                    progress_callback(
                        "watermain",
                        current_item,
                        total_items,
                        f"Watermain fitting {index}/{watermain_fitting_count}",
                    )
            try:
                watermain_ports_connected = connect_watermain_ports(ifc_file, port_registry)
            except Exception as e:
                log(f"[EXPORT] ⚠️ Could not connect watermain ports: {e}")

            log(f"\n[EXPORT] ═══ WATERMAIN SUMMARY ═══")
            log(f"[EXPORT] Watermain fittings created: {watermain_fittings_created}")
            log(f"[EXPORT] Port pairs connected: {watermain_ports_connected}")
            log(f"[EXPORT] ═══════════════════════════\n")

        if progress_callback:
            progress_callback("writing", current_item, total_items, "Writing IFC file...")
        log(f"[EXPORT] Writing IFC to {output_path}")
        flush_container_assignments(ifc_file)
        ifc_file.write(output_path)
        if progress_callback:
            progress_callback("complete", total_items, total_items, "Export complete!")
        if skipped:
            log(f"[EXPORT] ⚠️ {len(skipped)} element(s) skipped: " + ", ".join(f"{s['kind']} {s['name']}" for s in skipped[:20]))
        log("[EXPORT] ✅ Export complete!")

        return {
            "success": True,
            "ifc_schema": ifc_schema,
            "skipped": skipped,
            "file": output_path,
            "chambers_count": chamber_count,
            "pipes_count": pipe_count,
            "cable_trays_count": tray_count,
            "hangers_count": hanger_count,
            "public_lights_count": public_light_count,
            "light_connections_count": light_connection_count,
            "roads_count": road_count,
            "road_components_count": road_components_created,
            "hardstandings_count": hardstanding_count,
            "hardstanding_components_count": hardstanding_components_created,
            "drainage_elements_count": drainage_count if drainage_elements_data else 0,
            "drainage_components_count": drainage_components_created if drainage_elements_data else 0,
            "retaining_walls_count": retaining_wall_count,
            "retaining_wall_components_count": retaining_wall_components_created,
            "site_mesh_elements_count": site_mesh_count,
            "site_mesh_components_count": site_mesh_components_created,
            "watermain_fittings_count": watermain_fitting_count,
            "watermain_fittings_created": watermain_fittings_created,
            "watermain_ports_connected": watermain_ports_connected,
        }

    except Exception as error:
        discard_container_assignments(ifc_file)
        log(f"[EXPORT] ❌ ERROR: {error}")
        import traceback

        traceback.print_exc()
        return {
            "success": False,
            "error": str(error),
        }

def create_blank_ifc_at_origin(output_path, project_name="InfraGrid3D Project", ifc_schema=DEFAULT_IFC_SCHEMA):
    """
    Create a blank IFC file at origin (0, 0, 0) with proper georeferencing.
    This is used to establish the coordinate system for the project.
    
    Args:
        output_path: Path where the IFC file should be saved
        project_name: Name of the project
    
    Returns:
        dict: Result with success status and message
    """
    try:
        log(f"[BLANK IFC] Creating blank IFC file at origin (0, 0, 0)")
        log(f"[BLANK IFC] Project name: {project_name}")
        log(f"[BLANK IFC] Output path: {output_path}")
        
        # Create project coordinates at origin
        project_coords = {
            "name": project_name,
            "origin": {"x": 0.0, "y": 0.0, "z": 0.0},
            "unit": "meters"
        }
        
        # Create IFC file with proper hierarchy
        # Note: create_ifc_file returns (ifc_file, storey, body_context) and already:
        # - Creates Project, Site, Building, Storey hierarchy
        # - Applies units
        # - Applies georeferencing
        # - Sets up contexts
        ifc_file, storey, body_context = create_ifc_file(project_name, project_coords, ifc_schema=ifc_schema)
        
        # Write the IFC file
        flush_container_assignments(ifc_file)
        ifc_file.write(output_path)
        
        log(f"[BLANK IFC] ✅ Successfully created blank IFC file at origin")
        log(f"[BLANK IFC]    Georeferencing: (0.0, 0.0, 0.0)")
        log(f"[BLANK IFC]    File saved to: {output_path}")
        
        return {
            "success": True,
            "message": "Blank IFC file created successfully at origin (0, 0, 0)",
            "origin": {"x": 0.0, "y": 0.0, "z": 0.0}
        }
        
    except Exception as error:
        log(f"[BLANK IFC] ❌ Error creating blank IFC: {error}")
        import traceback
        traceback.print_exc()
        return {
            "success": False,
            "error": str(error)
        }

def main():
    """Main entry point for CLI usage"""
    if len(sys.argv) < 2:
        log("Usage: python export-ifc.py <input_json> [output_ifc]", file=sys.stderr)
        sys.exit(1)
    
    input_file = sys.argv[1]
    output_file = sys.argv[2] if len(sys.argv) > 2 else "export.ifc"
    
    # Read input JSON
    with open(input_file, 'r') as f:
        data = json.load(f)
    
    chambers = data.get("chambers", [])
    project_coords = data.get("project", {})
    
    # Export
    result = export_chambers_to_ifc(chambers, output_file, project_coords)
    
    # Output result as JSON
    log(json.dumps(result))
    
    sys.exit(0 if result["success"] else 1)

if __name__ == "__main__":
    main()
