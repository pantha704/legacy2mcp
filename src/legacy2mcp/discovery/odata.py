"""Conservative OData CSDL/EDMX metadata discovery.

SAP Gateway and other OData services publish a `$metadata` document instead
of OpenAPI. This module turns that XML metadata into the same
`LegacyInterfaceContract` shape as the other discovery importers, limited to
read-only EntitySet reads and GET FunctionImports in this first slice.

The XML is untrusted input. Entity declarations are refused, a bounded
response is read, live discovery follows no redirects or credentials, and
nothing from the metadata is copied beyond names, types and OData versions.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from legacy2mcp.discovery.contract import (
    ContractError,
    ContractField,
    ContractOperation,
    LegacyInterfaceContract,
)

_METADATA_ACCEPT = "application/xml"
_RESPONSE_ACCEPT = "application/json"
_MAX_METADATA_BYTES = 25 * 1024 * 1024
_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

_EDM_TYPE_MAP = {
    "Edm.String": "string",
    "Edm.Guid": "string",
    "Edm.DateTime": "string",
    "Edm.DateTimeOffset": "string",
    "Edm.Time": "string",
    "Edm.Binary": "string",
    "Edm.Stream": "string",
    "Edm.Boolean": "boolean",
    "Edm.Byte": "integer",
    "Edm.SByte": "integer",
    "Edm.Int16": "integer",
    "Edm.Int32": "integer",
    "Edm.Int64": "integer",
    "Edm.Decimal": "number",
    "Edm.Double": "number",
    "Edm.Single": "number",
}
_KEY_UNQUOTED_TYPES = {
    "Edm.Byte",
    "Edm.SByte",
    "Edm.Int16",
    "Edm.Int32",
    "Edm.Int64",
    "Edm.Decimal",
    "Edm.Double",
    "Edm.Single",
    "Edm.Boolean",
}
_KEY_LITERAL_PREFIX = {
    "Edm.String": "",
    "Edm.Guid": "guid",
    "Edm.DateTime": "datetime",
    "Edm.DateTimeOffset": "datetimeoffset",
    "Edm.Time": "time",
}
_LIST_QUERY_FIELDS = (
    ("$top", "integer", "Maximum number of entities to return."),
    ("$skip", "integer", "Number of entities to skip."),
    ("$filter", "string", "OData filter expression."),
    ("$orderby", "string", "OData sort expression."),
    ("$select", "string", "Comma-separated properties to return."),
    ("$expand", "string", "Comma-separated navigation properties to expand."),
    ("$inlinecount", "string", "Request a total count with the page."),
)
_GET_QUERY_FIELDS = (
    ("$select", "string", "Comma-separated properties to return."),
    ("$expand", "string", "Comma-separated navigation properties to expand."),
)


@dataclass(frozen=True)
class _EntityInfo:
    properties: dict[str, str]
    keys: tuple[str, ...]


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _attr(element: ET.Element, name: str, default: str | None = None) -> str | None:
    for key, value in element.attrib.items():
        if _local(key) == name:
            return value
    return default


def _children(element: ET.Element, name: str) -> list[ET.Element]:
    return [child for child in element if _local(child.tag) == name]


def _parse_metadata(raw: str | bytes | ET.Element, source_label: str) -> ET.Element:
    if isinstance(raw, ET.Element):
        if _local(raw.tag) not in {"Edmx", "Schema"}:
            raise ContractError(
                f"'{source_label}' is not an OData CSDL/EDMX document "
                f"(root element is '{_local(raw.tag)}')."
            )
        return raw
    data = raw.encode("utf-8") if isinstance(raw, str) else raw
    if len(data) > _MAX_METADATA_BYTES:
        raise ContractError(f"OData metadata '{source_label}' exceeds {_MAX_METADATA_BYTES} bytes.")
    lowered = data.lower()
    if b"\x00" in data or b"<!doctype" in lowered or b"<!entity" in lowered:
        raise ContractError(
            f"'{source_label}' contains a DOCTYPE/entity declaration or unsupported encoding; "
            "OData metadata is parsed as plain XML only."
        )
    try:
        from defusedxml import ElementTree as SafeET
    except ImportError:
        SafeET = None
    try:
        root = SafeET.fromstring(data) if SafeET is not None else ET.fromstring(data)
    except (ET.ParseError, ValueError) as exc:
        raise ContractError(f"'{source_label}' is not valid OData CSDL/EDMX XML: {exc}") from exc
    if _local(root.tag) not in {"Edmx", "Schema"}:
        raise ContractError(
            f"'{source_label}' is not an OData CSDL/EDMX document "
            f"(root element is '{_local(root.tag)}')."
        )
    return root


def _schema_elements(root: ET.Element) -> list[ET.Element]:
    if _local(root.tag) == "Schema":
        return [root]
    return [element for element in root.iter() if _local(element.tag) == "Schema"]


def _resolve_type_name(ref: str | None, current_namespace: str, aliases: dict[str, str]) -> str | None:
    if not ref or not isinstance(ref, str):
        return None
    ref = ref.strip()
    if not ref:
        return None
    if "." in ref:
        prefix, _, name = ref.partition(".")
        namespace = aliases.get(prefix, prefix)
        return f"{namespace}.{name}"
    return f"{current_namespace}.{ref}" if current_namespace else ref


def _edm_type_name(ref: str | None) -> str | None:
    if not ref:
        return None
    return ref.strip() or None


def _field_type(ref: str | None) -> tuple[str, bool]:
    edm_type = _edm_type_name(ref)
    mapped = _EDM_TYPE_MAP.get(edm_type or "")
    if mapped is not None:
        return mapped, False
    if edm_type and edm_type.startswith("Collection(") and edm_type.endswith(")"):
        inner = edm_type[len("Collection(") : -1].strip()
        return _EDM_TYPE_MAP.get(inner, "string"), True
    return "string", True


def _entity_types(root: ET.Element) -> tuple[dict[str, ET.Element], dict[str, str]]:
    elements: dict[str, ET.Element] = {}
    namespaces: dict[str, str] = {}
    for schema in _schema_elements(root):
        namespace = (_attr(schema, "Namespace") or "").strip()
        if not namespace:
            continue
        for entity_type in _children(schema, "EntityType"):
            name = (_attr(entity_type, "Name") or "").strip()
            if not name:
                continue
            qualified = f"{namespace}.{name}"
            elements[qualified] = entity_type
            namespaces[qualified] = namespace
    return elements, namespaces


def _entity_info(
    qualified: str,
    elements: dict[str, ET.Element],
    namespaces: dict[str, str],
    aliases: dict[str, str],
    cache: dict[str, _EntityInfo | None],
    stack: tuple[str, ...] = (),
) -> _EntityInfo | None:
    if qualified in cache:
        return cache[qualified]
    element = elements.get(qualified)
    if element is None or qualified in stack:
        cache[qualified] = None
        return None

    properties: dict[str, str] = {}
    keys: list[str] = []
    base_name = _resolve_type_name(_attr(element, "BaseType"), namespaces.get(qualified, ""), aliases)
    if base_name:
        base_info = _entity_info(base_name, elements, namespaces, aliases, cache, (*stack, qualified))
        if base_info is not None:
            properties.update(base_info.properties)
            keys.extend(base_info.keys)

    for prop in _children(element, "Property"):
        name = (_attr(prop, "Name") or "").strip()
        type_name = _edm_type_name(_attr(prop, "Type"))
        if name and type_name:
            properties[name] = type_name
    for key in _children(element, "Key"):
        for ref in _children(key, "PropertyRef"):
            name = (_attr(ref, "Name") or "").strip()
            if name and name not in keys:
                keys.append(name)

    info = _EntityInfo(properties=properties, keys=tuple(keys))
    cache[qualified] = info
    return info


def _query_field(
    name: str,
    field_type: str,
    description: str,
    *,
    required: bool = False,
    enum: list[str] | None = None,
) -> ContractField:
    return ContractField(
        name=name,
        location="query",
        type=field_type,
        required=required,
        enum=enum,
        confidence="high",
        description=description,
    )


def _list_fields() -> list[ContractField]:
    fields = [
        _query_field(
            name,
            field_type,
            description,
            enum=["allpages", "none"] if name == "$inlinecount" else None,
        )
        for name, field_type, description in _LIST_QUERY_FIELDS
    ]
    return fields


def _get_fields() -> list[ContractField]:
    return [_query_field(name, field_type, description) for name, field_type, description in _GET_QUERY_FIELDS]


def _key_fields_for(
    set_name: str,
    info: _EntityInfo | None,
) -> tuple[list[ContractField], list[str]]:
    notes: list[str] = []
    if info is None:
        return [], [
            f"EntitySet '{set_name}' references an entity type that was not found; "
            "the single-entity read was skipped."
        ]
    if not info.keys:
        return [], [f"EntitySet '{set_name}' has no key in the metadata; the single-entity read was skipped."]
    fields: list[ContractField] = []
    for key in info.keys:
        edm_type = info.properties.get(key)
        if edm_type is None:
            notes.append(
                f"EntitySet '{set_name}' key property '{key}' is missing from its EntityType; "
                "the single-entity read was skipped."
            )
            return [], notes
        if not _IDENTIFIER_RE.fullmatch(key):
            notes.append(
                f"EntitySet '{set_name}' key property '{key}' is not a simple identifier; "
                "the single-entity read was skipped."
            )
            return [], notes
        if edm_type not in _KEY_LITERAL_PREFIX and edm_type not in _KEY_UNQUOTED_TYPES:
            notes.append(
                f"EntitySet '{set_name}' key property '{key}' uses unsupported type '{edm_type}'; "
                "the single-entity read was skipped."
            )
            return [], notes
        mapped, needs_review = _field_type(edm_type)
        fields.append(
            ContractField(
                name=key,
                location="path",
                type=mapped,
                required=True,
                confidence="high",
                needs_review=needs_review,
                description=f"Key property '{key}'.",
            )
        )
    return fields, notes


def _operation_name(prefix: str, name: str) -> str:
    return f"{prefix}_{re.sub(r'[^A-Za-z0-9_]', '_', name)}"


def _entity_operations(
    element: ET.Element,
    namespace: str,
    aliases: dict[str, str],
    type_elements: dict[str, ET.Element],
    type_namespaces: dict[str, str],
) -> tuple[list[ContractOperation], list[str]]:
    set_name = (_attr(element, "Name") or "").strip()
    if not set_name or not _IDENTIFIER_RE.fullmatch(set_name):
        return [], ["Skipped an EntitySet with an invalid or missing Name in the metadata."]

    qualified = _resolve_type_name(_attr(element, "EntityType"), namespace, aliases)
    cache: dict[str, _EntityInfo | None] = {}
    info = (
        _entity_info(qualified, type_elements, type_namespaces, aliases, cache)
        if qualified
        else None
    )
    operations: list[ContractOperation] = []
    notes: list[str] = []

    list_needs_review = info is None
    if info is None:
        notes.append(
            f"EntitySet '{set_name}' references entity type '{_attr(element, 'EntityType') or '(missing)'}' "
            "which was not found; list and key metadata may need review."
        )
    operations.append(
        ContractOperation(
            name=_operation_name("odata_list", set_name),
            source_kind="rest",
            method="GET",
            path=f"/{set_name}",
            description=f"List {set_name} entities from OData metadata.",
            side_effect="read",
            fields=_list_fields(),
            confidence="high",
            needs_review=list_needs_review,
        )
    )

    key_fields, key_notes = _key_fields_for(set_name, info)
    notes.extend(key_notes)
    if key_fields:
        path = _build_key_path(set_name, key_fields, info)
        operations.append(
            ContractOperation(
                name=_operation_name("odata_get", set_name),
                source_kind="rest",
                method="GET",
                path=path,
                description=f"Read one {set_name} entity by key.",
                side_effect="read",
                fields=[*key_fields, *_get_fields()],
                confidence="high",
            )
        )
    return operations, notes


def _key_literal(key: ContractField, info: _EntityInfo) -> str:
    edm_type = info.properties[key.name]
    prefix = _KEY_LITERAL_PREFIX.get(edm_type)
    if prefix is not None:
        return f"{prefix}'{{{key.name}}}'"
    return f"{{{key.name}}}"


def _build_key_path(set_name: str, key_fields: list[ContractField], info: _EntityInfo | None) -> str:
    assert info is not None
    if len(key_fields) == 1:
        return f"/{set_name}({_key_literal(key_fields[0], info)})"
    parts = [f"{key.name}={_key_literal(key, info)}" for key in key_fields]
    return f"/{set_name}(" + ",".join(parts) + ")"


def _major_version(value: str | None) -> int | None:
    leading = (value or "").strip().split(".", 1)[0]
    if not (leading.isascii() and leading.isdigit()):
        return None
    return int(leading)


def _declares_v3_or_later(root: ET.Element) -> bool:
    for element in root.iter():
        if _local(element.tag) != "DataServices":
            continue
        major = _major_version(_attr(element, "DataServiceVersion"))
        if major is not None and major >= 3:
            return True
    major = _major_version(_attr(root, "Version"))
    return major is not None and major >= 4


def _function_operations(
    element: ET.Element, *, v3_or_later: bool
) -> tuple[list[ContractOperation], str | None]:
    name = (_attr(element, "Name") or "").strip()
    if not name or not _IDENTIFIER_RE.fullmatch(name):
        return [], None
    # OData V4 FunctionImports reference a separate Function definition for
    # their parameters; that schema is out of scope for this V2-oriented slice.
    if _attr(element, "Function") or _attr(element, "Action"):
        return [], name
    # CSDL V3 IsSideEffecting defaults to true. Without an explicit GET,
    # treating such a FunctionImport as a read would expose a write.
    side_effecting = _attr(element, "IsSideEffecting")
    if side_effecting is not None:
        if side_effecting.strip().lower() != "false":
            return [], name
    elif v3_or_later:
        return [], name
    method = (_attr(element, "HttpMethod") or "GET").strip().upper()
    if method != "GET":
        return [], name

    fields: list[ContractField] = []
    notes: list[str] = []
    has_unsupported_field = False
    for parameter in _children(element, "Parameter"):
        param_name = (_attr(parameter, "Name") or "").strip()
        if not param_name or not _IDENTIFIER_RE.fullmatch(param_name):
            notes.append(
                f"Skipped FunctionImport parameter {param_name or '(missing name)'} because its "
                "name is not a simple identifier."
            )
            continue
        mode = (_attr(parameter, "Mode") or "In").strip().lower()
        if mode != "in":
            notes.append(f"Parameter '{param_name}' has Mode '{mode}' and was omitted from the GET query.")
            continue
        field_type, needs_review = _field_type(_attr(parameter, "Type"))
        if needs_review:
            has_unsupported_field = True
        fields.append(
            ContractField(
                name=param_name,
                location="query",
                type=field_type,
                required=(_attr(parameter, "Nullable") or "true").strip().lower() == "false",
                confidence="high",
                needs_review=needs_review,
                description=f"FunctionImport parameter '{param_name}'.",
            )
        )
    if has_unsupported_field:
        notes.append("One or more FunctionImport parameter types are not native JSON scalars and were mapped to string.")
    return [
        ContractOperation(
            name=_operation_name("odata_call", name),
            source_kind="rest",
            method="GET",
            path=f"/{name}",
            description=f"Call OData function import {name}.",
            side_effect="read",
            fields=fields,
            confidence="high",
            needs_review=True,
            notes=[*notes, "Review FunctionImport parameters and semantics before exposing it."],
        )
    ], None


def _build_contract(root: ET.Element, source_label: str, base_url: str | None) -> LegacyInterfaceContract:
    schemas = _schema_elements(root)
    if not schemas:
        raise ContractError(f"'{source_label}' does not contain an OData Schema.")

    aliases: dict[str, str] = {}
    for schema in schemas:
        namespace = (_attr(schema, "Namespace") or "").strip()
        alias = (_attr(schema, "Alias") or "").strip()
        if namespace and alias:
            aliases[alias] = namespace

    type_elements, type_namespaces = _entity_types(root)
    v3_or_later = _declares_v3_or_later(root)
    operations: list[ContractOperation] = []
    notes: list[str] = []
    skipped_functions: list[str] = []
    skipped_actions: list[str] = []
    skipped_sets: list[str] = []

    for schema in schemas:
        namespace = (_attr(schema, "Namespace") or "").strip()
        for container in _children(schema, "EntityContainer"):
            for child in container:
                child_name = _local(child.tag)
                if child_name == "EntitySet":
                    set_name = (_attr(child, "Name") or "").strip()
                    if set_name:
                        entity_ops, entity_notes = _entity_operations(
                            child, namespace, aliases, type_elements, type_namespaces
                        )
                        operations.extend(entity_ops)
                        notes.extend(entity_notes)
                        if not entity_ops:
                            skipped_sets.append(set_name)
                        continue
                    skipped_sets.append("(unnamed EntitySet)")
                elif child_name == "FunctionImport":
                    function_ops, skipped = _function_operations(child, v3_or_later=v3_or_later)
                    operations.extend(function_ops)
                    if skipped:
                        skipped_functions.append(skipped)
                elif child_name == "ActionImport":
                    skipped_actions.append((_attr(child, "Name") or "(unnamed ActionImport)").strip())

    version = (_attr(root, "Version") or "").strip()
    data_service_version = ""
    for element in root.iter():
        if _local(element.tag) == "DataServices":
            data_service_version = (_attr(element, "DataServiceVersion") or "").strip()
            break
    if version or data_service_version:
        declared = ", ".join(
            part
            for part in (
                f"Edmx Version {version}" if version else "",
                f"DataServiceVersion {data_service_version}" if data_service_version else "",
            )
            if part
        )
        notes.insert(0, f"OData metadata declared {declared}.")
    notes.insert(1, "Read-only discovery slice: EntitySet writes, ActionImports, and non-GET function imports are not emitted.")
    if skipped_functions:
        notes.append("Skipped FunctionImports: " + ", ".join(skipped_functions) + ".")
    if skipped_actions:
        notes.append("Skipped ActionImports: " + ", ".join(skipped_actions) + ".")
    if skipped_sets:
        notes.append("Skipped EntitySets: " + ", ".join(skipped_sets) + ".")

    if not operations:
        raise ContractError(
            f"'{source_label}' advertises no supported read operations "
            "(GET EntitySets or GET FunctionImports)."
        )

    return LegacyInterfaceContract(
        source_label=source_label,
        generated_at=datetime.now(timezone.utc).isoformat(),
        base_url=base_url,
        accept=_RESPONSE_ACCEPT,
        notes=notes,
        operations=operations,
    )


def contract_from_metadata(
    raw: str | bytes | ET.Element, source_label: str, *, base_url: str | None = None
) -> LegacyInterfaceContract:
    root = _parse_metadata(raw, source_label)
    return _build_contract(root, source_label, base_url)


def load_metadata_file(path: str) -> ET.Element:
    source = Path(path)
    try:
        if source.stat().st_size > _MAX_METADATA_BYTES:
            raise ContractError(
                f"OData metadata '{path}' exceeds {_MAX_METADATA_BYTES} bytes."
            )
        raw = source.read_bytes()
    except ContractError:
        raise
    except OSError as exc:
        raise ContractError(f"Could not read OData metadata '{path}': {exc}") from exc
    return _parse_metadata(raw, path)


def contract_from_file(path: str) -> LegacyInterfaceContract:
    return _build_contract(load_metadata_file(path), path, None)


def _base_url(value: str) -> str:
    parts = urlsplit(value)
    if (
        parts.scheme not in {"http", "https"}
        or not parts.netloc
        or parts.username is not None
        or parts.password is not None
        or parts.query
        or parts.fragment
    ):
        raise ContractError(
            "OData service URL must be an http(s) URL without credentials, a query, or a fragment."
        )
    path = parts.path.rstrip("/")
    if path.endswith("/$metadata"):
        path = path[: -len("/$metadata")]
    return urlunsplit((parts.scheme, parts.netloc, path, "", ""))


def fetch_metadata(base_url: str, timeout: float = 10.0) -> tuple[ET.Element, str]:
    """Fetch exactly one bounded `$metadata` document, without redirects."""
    import requests

    base = _base_url(base_url)
    metadata_url = f"{base}/$metadata"
    try:
        with requests.get(
            metadata_url,
            headers={"Accept": _METADATA_ACCEPT},
            timeout=timeout,
            stream=True,
            allow_redirects=False,
        ) as response:
            if response.status_code != 200:
                hint = (
                    " Save the authenticated $metadata response and use --odata-metadata or "
                    "--odata-metadata-file."
                    if response.status_code in {401, 403}
                    else ""
                )
                raise ContractError(
                    f"OData metadata request returned HTTP {response.status_code}; "
                    f"expected 200 from '{metadata_url}'.{hint}"
                )
            body = bytearray()
            for chunk in response.iter_content(chunk_size=64 * 1024):
                if len(body) + len(chunk) > _MAX_METADATA_BYTES:
                    raise ContractError(
                        f"OData metadata at '{metadata_url}' exceeds {_MAX_METADATA_BYTES} bytes."
                    )
                body.extend(chunk)
    except ContractError:
        raise
    except requests.exceptions.RequestException as exc:
        raise ContractError(
            f"Could not fetch OData metadata from '{metadata_url}' ({type(exc).__name__})."
        ) from exc
    return _parse_metadata(bytes(body), metadata_url), base


def contract_from_url(url: str, timeout: float = 10.0) -> LegacyInterfaceContract:
    root, base = fetch_metadata(url, timeout=timeout)
    return _build_contract(root, base, base)
