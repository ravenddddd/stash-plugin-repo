"""Sanitize uploaded SVG icons before they are served as plugin assets.

The sanitizer follows a strict allowlist: only known SVG drawing elements and
attributes survive, scripts and event handlers are removed, external links are
rejected, and the output is re-serialized as a namespaced SVG document.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET

SVG_NS = "http://www.w3.org/2000/svg"
XLINK_NS = "http://www.w3.org/1999/xlink"
MAX_SVG_SOURCE = 64 * 1024

ET.register_namespace("", SVG_NS)
ET.register_namespace("xlink", XLINK_NS)


class SvgTooLarge(ValueError):
    """Raised when an SVG source exceeds the size limit."""

ELEMENT_NAMES = {
    "svg": "svg",
    "g": "g",
    "path": "path",
    "circle": "circle",
    "ellipse": "ellipse",
    "rect": "rect",
    "line": "line",
    "polyline": "polyline",
    "polygon": "polygon",
    "defs": "defs",
    "lineargradient": "linearGradient",
    "radialgradient": "radialGradient",
    "stop": "stop",
    "clippath": "clipPath",
    "mask": "mask",
    "use": "use",
    "symbol": "symbol",
    "title": "title",
    "desc": "desc",
    "pattern": "pattern",
    "text": "text",
    "tspan": "tspan",
}
TEXT_ELEMENTS = {"title", "desc", "text", "tspan"}

ATTR_NAMES = {
    "id": "id",
    "class": "class",
    "viewbox": "viewBox",
    "width": "width",
    "height": "height",
    "x": "x",
    "y": "y",
    "x1": "x1",
    "y1": "y1",
    "x2": "x2",
    "y2": "y2",
    "cx": "cx",
    "cy": "cy",
    "r": "r",
    "rx": "rx",
    "ry": "ry",
    "d": "d",
    "points": "points",
    "transform": "transform",
    "fill": "fill",
    "fill-rule": "fill-rule",
    "fill-opacity": "fill-opacity",
    "stroke": "stroke",
    "stroke-width": "stroke-width",
    "stroke-linecap": "stroke-linecap",
    "stroke-linejoin": "stroke-linejoin",
    "stroke-miterlimit": "stroke-miterlimit",
    "stroke-dasharray": "stroke-dasharray",
    "stroke-dashoffset": "stroke-dashoffset",
    "stroke-opacity": "stroke-opacity",
    "opacity": "opacity",
    "clip-path": "clip-path",
    "clip-rule": "clip-rule",
    "clippathunits": "clipPathUnits",
    "mask": "mask",
    "maskunits": "maskUnits",
    "offset": "offset",
    "stop-color": "stop-color",
    "stop-opacity": "stop-opacity",
    "gradientunits": "gradientUnits",
    "gradienttransform": "gradientTransform",
    "patternunits": "patternUnits",
    "patterncontentunits": "patternContentUnits",
    "preserveaspectratio": "preserveAspectRatio",
    "href": "href",
    "version": "version",
    "aria-hidden": "aria-hidden",
    "focusable": "focusable",
    "role": "role",
}

ENTITY_DECLARATION = re.compile(r"<!\s*ENTITY\b", re.IGNORECASE)
DOCTYPE_DECLARATION = re.compile(r"<!\s*DOCTYPE\b[^>]*>", re.IGNORECASE)
DANGEROUS_VALUE = re.compile(r"javascript:|expression\s*\(|@import|data:|https?://|//")
INTERNAL_URL = re.compile(r"url\(#[\w:.-]+\)")
INTERNAL_HREF = re.compile(r"^#[A-Za-z_][\w:.-]*$")


def _local_name(name: str) -> str:
    if "}" in name:
        return name.rsplit("}", 1)[1]
    return name


def _namespace(name: str) -> str | None:
    if name.startswith("{") and "}" in name:
        return name[1:].split("}", 1)[0]
    return None


def _safe_attribute_value(value: str) -> bool:
    lowered = value.lower()
    if DANGEROUS_VALUE.search(lowered):
        return False
    if "url(" in lowered and "url(" in INTERNAL_URL.sub("", lowered):
        # Only same-document references such as fill="url(#grad)" are kept.
        return False
    return True


def _clean_element(element: ET.Element) -> ET.Element | None:
    local = _local_name(element.tag)
    canonical = ELEMENT_NAMES.get(local.lower())
    if canonical is None:
        return None

    attributes: dict[str, str] = {}
    for key, value in element.attrib.items():
        namespace = _namespace(key)
        attr_local = _local_name(key).lower()
        if namespace is not None and namespace != XLINK_NS:
            continue
        canonical_attr = ATTR_NAMES.get(attr_local)
        if canonical_attr is None:
            continue
        if attr_local == "href":
            stripped = value.strip()
            if not INTERNAL_HREF.match(stripped):
                continue
            attribute_name = (
                f"{{{XLINK_NS}}}href" if namespace == XLINK_NS else "href"
            )
            attributes[attribute_name] = stripped
            continue
        if not _safe_attribute_value(value):
            continue
        attributes[canonical_attr] = value

    cleaned = ET.Element(f"{{{SVG_NS}}}{canonical}", attributes)
    if canonical.lower() in TEXT_ELEMENTS and element.text:
        cleaned.text = element.text
    for child in element:
        cleaned_child = _clean_element(child)
        if cleaned_child is not None:
            cleaned.append(cleaned_child)
    return cleaned


def sanitize_svg(source: str) -> str:
    """Parse and sanitize one SVG document.

    Args:
        source: SVG source text.

    Returns:
        Re-serialized SVG with only allowlisted elements and attributes.

    Raises:
        ValueError: When the source is too large, declares entities or internal
            subsets, is malformed XML, or has a non-SVG root element.
    """
    if len(source.encode("utf-8")) > MAX_SVG_SOURCE:
        raise SvgTooLarge("SVG is too large")
    if ENTITY_DECLARATION.search(source):
        raise ValueError("SVG entities are not allowed")
    doctype = DOCTYPE_DECLARATION.search(source)
    if doctype is not None:
        if "[" in doctype.group(0):
            raise ValueError("SVG internal subsets are not allowed")
        source = source[: doctype.start()] + source[doctype.end() :]
    try:
        root = ET.fromstring(source)
    except ET.ParseError as error:
        raise ValueError("Malformed SVG") from error
    if _local_name(root.tag).lower() != "svg":
        raise ValueError("Root element is not svg")
    cleaned = _clean_element(root)
    if cleaned is None:
        raise ValueError("Root element is not svg")
    return ET.tostring(cleaned, encoding="unicode")
