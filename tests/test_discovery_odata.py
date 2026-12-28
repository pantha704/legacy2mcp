from __future__ import annotations

from pathlib import Path

import pytest

from legacy2mcp.config import Legacy2McpConfig
from legacy2mcp.discovery.classify import build_config_from_contract
from legacy2mcp.discovery.contract import ContractError
from legacy2mcp.discovery.odata import (
    contract_from_file,
    contract_from_metadata,
    contract_from_url,
    fetch_metadata,
)

FIXTURE = Path(__file__).parent / "fixtures" / "odata" / "business-partner.edmx"


class _Response:
    def __init__(self, body: bytes, status_code: int = 200):
        self.body = body
        self.status_code = status_code

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def iter_content(self, chunk_size):
        yield self.body


def test_fixture_emits_read_only_entity_and_function_operations():
    contract = contract_from_file(str(FIXTURE))
    by_name = {operation.name: operation for operation in contract.operations}

    assert set(by_name) == {
        "odata_list_A_BusinessPartner",
        "odata_get_A_BusinessPartner",
        "odata_list_A_BusinessPartnerAddress",
        "odata_get_A_BusinessPartnerAddress",
        "odata_list_A_SalesOrder",
        "odata_get_A_SalesOrder",
        "odata_call_FindBusinessPartner",
    }
    assert all(operation.method == "GET" and operation.side_effect == "read" for operation in by_name.values())
    assert by_name["odata_get_A_BusinessPartner"].path == "/A_BusinessPartner('{BusinessPartner}')"
    assert (
        by_name["odata_get_A_BusinessPartnerAddress"].path
        == "/A_BusinessPartnerAddress(BusinessPartner='{BusinessPartner}',AddressID='{AddressID}')"
    )
    assert by_name["odata_get_A_SalesOrder"].path == "/A_SalesOrder({SalesOrderID})"
    assert by_name["odata_call_FindBusinessPartner"].path == "/FindBusinessPartner"
    assert by_name["odata_call_FindBusinessPartner"].needs_review is True
    assert "CreateBusinessPartner" not in by_name
    assert contract.accept == "application/json"
    assert contract.base_url is None
    notes = " ".join(contract.notes)
    assert "Read-only discovery slice" in notes
    assert "CreateBusinessPartner" in notes


def test_entity_fields_include_keys_and_odata_query_options():
    by_name = {operation.name: operation for operation in contract_from_file(str(FIXTURE)).operations}
    list_fields = {field.name: field for field in by_name["odata_list_A_BusinessPartner"].fields}
    get_fields = {field.name: field for field in by_name["odata_get_A_BusinessPartner"].fields}
    composite_fields = {
        field.name: field for field in by_name["odata_get_A_BusinessPartnerAddress"].fields
    }
    function_fields = {field.name: field for field in by_name["odata_call_FindBusinessPartner"].fields}

    assert set(list_fields) == {
        "$top",
        "$skip",
        "$filter",
        "$orderby",
        "$select",
        "$expand",
        "$inlinecount",
    }
    assert list_fields["$top"].type == "integer" and list_fields["$top"].required is False
    assert list_fields["$inlinecount"].enum == ["allpages", "none"]
    assert get_fields["BusinessPartner"].location == "path"
    assert get_fields["BusinessPartner"].type == "string" and get_fields["BusinessPartner"].required is True
    assert set(get_fields) == {"BusinessPartner", "$select", "$expand"}
    assert set(composite_fields) == {"BusinessPartner", "AddressID", "$select", "$expand"}
    assert composite_fields["AddressID"].required is True
    assert function_fields["BusinessPartner"].required is True
    assert function_fields["MaximumRecords"].type == "integer"
    assert function_fields["MaximumRecords"].required is False


def test_contract_converts_to_rest_config():
    config, todos = build_config_from_contract(contract_from_file(str(FIXTURE)))
    Legacy2McpConfig.model_validate(config)
    adapter = config["adapters"][0]["config"]
    endpoints = {endpoint["name"]: endpoint for endpoint in adapter["endpoints"]}

    assert adapter["base_url"] == "REPLACE_ME_BASE_URL"
    assert adapter["accept"] == "application/json"
    assert adapter["allow_write_operations"] is False
    assert all(endpoint["method"] == "GET" and endpoint["write"] is False for endpoint in endpoints.values())
    assert endpoints["odata_get_A_BusinessPartner"]["path"] == "/A_BusinessPartner('{BusinessPartner}')"
    assert endpoints["odata_list_A_BusinessPartner"]["params"][0] == {
        "name": "$top",
        "location": "query",
        "type": "integer",
        "required": False,
    }
    assert any("Read-only discovery slice" in todo for todo in todos)


def test_unknown_entity_type_keeps_list_but_skips_key_read():
    xml = """<edmx:Edmx Version="1.0" xmlns:edmx="http://schemas.microsoft.com/ado/2007/06/edmx">
      <edmx:DataServices><Schema Namespace="N" xmlns="http://schemas.microsoft.com/ado/2009/11/edm">
        <EntityContainer Name="C"><EntitySet Name="Things" EntityType="N.Missing"/></EntityContainer>
      </Schema></edmx:DataServices>
    </edmx:Edmx>"""

    contract = contract_from_metadata(xml, "metadata.xml")

    assert [operation.name for operation in contract.operations] == ["odata_list_Things"]
    assert contract.operations[0].needs_review is True
    assert "not found" in " ".join(contract.notes)


def test_entity_type_inherits_key_from_base_type():
    xml = """<edmx:Edmx Version="1.0" xmlns:edmx="http://schemas.microsoft.com/ado/2007/06/edmx">
      <edmx:DataServices><Schema Namespace="N" xmlns="http://schemas.microsoft.com/ado/2009/11/edm">
        <EntityType Name="Base">
          <Key><PropertyRef Name="Id"/></Key>
          <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
        </EntityType>
        <EntityType Name="Derived" BaseType="N.Base">
          <Property Name="Name" Type="Edm.String"/>
        </EntityType>
        <EntityContainer Name="C"><EntitySet Name="Things" EntityType="N.Derived"/></EntityContainer>
      </Schema></edmx:DataServices>
    </edmx:Edmx>"""

    contract = contract_from_metadata(xml, "metadata.xml")

    assert [operation.name for operation in contract.operations] == ["odata_list_Things", "odata_get_Things"]
    assert contract.operations[1].path == "/Things({Id})"


def test_entity_without_key_gets_list_only():
    xml = """<edmx:Edmx Version="1.0" xmlns:edmx="http://schemas.microsoft.com/ado/2007/06/edmx">
      <edmx:DataServices><Schema Namespace="N" xmlns="http://schemas.microsoft.com/ado/2009/11/edm">
        <EntityType Name="Thing"><Property Name="Name" Type="Edm.String"/></EntityType>
        <EntityContainer Name="C"><EntitySet Name="Things" EntityType="N.Thing"/></EntityContainer>
      </Schema></edmx:DataServices>
    </edmx:Edmx>"""

    contract = contract_from_metadata(xml, "metadata.xml")

    assert [operation.name for operation in contract.operations] == ["odata_list_Things"]
    assert "no key" in " ".join(contract.notes)


@pytest.mark.parametrize(
    "xml, message",
    [
        ("not xml", "not valid OData CSDL/EDMX XML"),
        ("<root/>", "not an OData CSDL/EDMX document"),
        ('<edmx:Edmx xmlns:edmx="http://schemas.microsoft.com/ado/2007/06/edmx"/>', "does not contain an OData Schema"),
        (
            """<edmx:Edmx Version="1.0" xmlns:edmx="http://schemas.microsoft.com/ado/2007/06/edmx">
              <edmx:DataServices><Schema Namespace="N" xmlns="http://schemas.microsoft.com/ado/2009/11/edm">
                <EntityContainer Name="C"/>
              </Schema></edmx:DataServices></edmx:Edmx>""",
            "advertises no supported read operations",
        ),
    ],
)
def test_invalid_metadata_is_rejected(xml, message):
    with pytest.raises(ContractError, match=message):
        contract_from_metadata(xml, "metadata.xml")


def test_entity_declarations_are_refused():
    xml = """<?xml version="1.0"?>
    <!DOCTYPE foo [<!ENTITY xxe "secret">]>
    <edmx:Edmx Version="1.0" xmlns:edmx="http://schemas.microsoft.com/ado/2007/06/edmx"/>"""

    with pytest.raises(ContractError, match="DOCTYPE/entity"):
        contract_from_metadata(xml, "metadata.xml")


def _metadata_with(body: str, *, version: str = "1.0", data_service_version: str | None = None) -> str:
    service_attrs = (
        f' m:DataServiceVersion="{data_service_version}" '
        'xmlns:m="http://schemas.microsoft.com/ado/2007/08/dataservices/metadata"'
        if data_service_version is not None
        else ""
    )
    return f"""<edmx:Edmx Version="{version}" xmlns:edmx="http://schemas.microsoft.com/ado/2007/06/edmx">
      <edmx:DataServices{service_attrs}><Schema Namespace="N" xmlns="http://schemas.microsoft.com/ado/2009/11/edm">
        {body}
      </Schema></edmx:DataServices>
    </edmx:Edmx>"""


def test_v3_side_effecting_function_import_is_skipped():
    xml = _metadata_with(
        """
        <EntityType Name="Thing"><Key><PropertyRef Name="Id"/></Key><Property Name="Id" Type="Edm.Int32"/></EntityType>
        <EntityContainer Name="C">
          <EntitySet Name="Things" EntityType="N.Thing"/>
          <FunctionImport Name="CreateOrder" IsSideEffecting="true"/>
        </EntityContainer>
        """
    )

    contract = contract_from_metadata(xml, "metadata.xml")

    assert [operation.name for operation in contract.operations] == ["odata_list_Things", "odata_get_Things"]
    assert "CreateOrder" in " ".join(contract.notes)


def test_v3_non_side_effecting_function_import_is_kept():
    xml = _metadata_with(
        """
        <EntityType Name="Thing"><Key><PropertyRef Name="Id"/></Key><Property Name="Id" Type="Edm.Int32"/></EntityType>
        <EntityContainer Name="C">
          <EntitySet Name="Things" EntityType="N.Thing"/>
          <FunctionImport Name="Lookup" IsSideEffecting="false"/>
        </EntityContainer>
        """
    )

    contract = contract_from_metadata(xml, "metadata.xml")

    assert "odata_call_Lookup" in {operation.name for operation in contract.operations}


def test_v3_omitted_side_effecting_defaults_to_true_and_is_skipped():
    xml = _metadata_with(
        """
        <EntityType Name="Thing"><Key><PropertyRef Name="Id"/></Key><Property Name="Id" Type="Edm.Int32"/></EntityType>
        <EntityContainer Name="C">
          <EntitySet Name="Things" EntityType="N.Thing"/>
          <FunctionImport Name="ActOmitted"/>
        </EntityContainer>
        """,
        data_service_version="3.0",
    )

    contract = contract_from_metadata(xml, "metadata.xml")

    assert "odata_call_ActOmitted" not in {operation.name for operation in contract.operations}
    assert "ActOmitted" in " ".join(contract.notes)


def test_v2_function_import_without_http_method_still_defaults_to_get():
    xml = _metadata_with(
        """
        <EntityType Name="Thing"><Key><PropertyRef Name="Id"/></Key><Property Name="Id" Type="Edm.Int32"/></EntityType>
        <EntityContainer Name="C">
          <EntitySet Name="Things" EntityType="N.Thing"/>
          <FunctionImport Name="FnV2"/>
        </EntityContainer>
        """,
        data_service_version="2.0",
    )

    contract = contract_from_metadata(xml, "metadata.xml")

    assert "odata_call_FnV2" in {operation.name for operation in contract.operations}


def test_edmx_v4_version_treats_omitted_is_side_effecting_as_true():
    xml = _metadata_with(
        """
        <EntityType Name="Thing"><Key><PropertyRef Name="Id"/></Key><Property Name="Id" Type="Edm.Int32"/></EntityType>
        <EntityContainer Name="C">
          <EntitySet Name="Things" EntityType="N.Thing"/>
          <FunctionImport Name="ActV4"/>
        </EntityContainer>
        """,
        version="4.0",
    )

    contract = contract_from_metadata(xml, "metadata.xml")

    assert "odata_call_ActV4" not in {operation.name for operation in contract.operations}
    assert "ActV4" in " ".join(contract.notes)


@pytest.mark.parametrize(
    "xml",
    [
        _metadata_with(
            """
            <EntityType Name="Thing"><Key><PropertyRef Name="Id"/></Key><Property Name="Id" Type="Edm.Int32"/></EntityType>
            <EntityContainer Name="C">
              <EntitySet Name="Things" EntityType="N.Thing"/>
              <FunctionImport Name="UnicodeVersion"/>
            </EntityContainer>
            """,
            data_service_version="²",
        ),
        _metadata_with(
            """
            <EntityType Name="Thing"><Key><PropertyRef Name="Id"/></Key><Property Name="Id" Type="Edm.Int32"/></EntityType>
            <EntityContainer Name="C">
              <EntitySet Name="Things" EntityType="N.Thing"/>
              <FunctionImport Name="UnicodeVersion"/>
            </EntityContainer>
            """,
            version="⁴",
        ),
    ],
)
def test_non_ascii_versions_do_not_raise(xml):
    contract = contract_from_metadata(xml, "metadata.xml")

    assert "odata_list_Things" in {operation.name for operation in contract.operations}


def test_v4_function_and_action_imports_are_skipped_in_notes():
    xml = _metadata_with(
        """
        <EntityType Name="Thing"><Key><PropertyRef Name="Id"/></Key><Property Name="Id" Type="Edm.Int32"/></EntityType>
        <EntityContainer Name="C">
          <EntitySet Name="Things" EntityType="N.Thing"/>
          <FunctionImport Name="F" Function="N.Func"/>
          <ActionImport Name="Act"/>
        </EntityContainer>
        """
    )

    contract = contract_from_metadata(xml, "metadata.xml")

    assert [operation.name for operation in contract.operations] == ["odata_list_Things", "odata_get_Things"]
    notes = " ".join(contract.notes)
    assert "Skipped FunctionImports: F" in notes
    assert "Skipped ActionImports: Act" in notes


def test_function_import_parameters_with_bad_or_out_mode_are_noted():
    xml = _metadata_with(
        """
        <EntityType Name="Thing"><Key><PropertyRef Name="Id"/></Key><Property Name="Id" Type="Edm.Int32"/></EntityType>
        <EntityContainer Name="C">
          <EntitySet Name="Things" EntityType="N.Thing"/>
          <FunctionImport Name="F" m:HttpMethod="GET" xmlns:m="http://schemas.microsoft.com/ado/2007/08/dataservices/metadata">
            <Parameter Name="$top" Type="Edm.String" Mode="In"/>
            <Parameter Type="Edm.String" Mode="In"/>
            <Parameter Name="OutOnly" Type="Edm.String" Mode="Out"/>
          </FunctionImport>
        </EntityContainer>
        """
    )

    contract = contract_from_metadata(xml, "metadata.xml")
    operation = next(item for item in contract.operations if item.name == "odata_call_F")

    assert operation.fields == []
    operation_notes = " ".join(operation.notes)
    assert "Skipped FunctionImport parameter $top" in operation_notes
    assert "Skipped FunctionImport parameter (missing name)" in operation_notes
    assert "Mode 'out'" in operation_notes


def test_guid_and_datetime_keys_use_standard_key_literals():
    xml = _metadata_with(
        """
        <EntityType Name="GuidThing"><Key><PropertyRef Name="Id"/></Key><Property Name="Id" Type="Edm.Guid"/></EntityType>
        <EntityType Name="TimeThing"><Key><PropertyRef Name="When"/></Key><Property Name="When" Type="Edm.DateTime"/></EntityType>
        <EntityContainer Name="C">
          <EntitySet Name="Guids" EntityType="N.GuidThing"/>
          <EntitySet Name="Times" EntityType="N.TimeThing"/>
        </EntityContainer>
        """
    )

    contract = contract_from_metadata(xml, "metadata.xml")
    by_name = {operation.name: operation for operation in contract.operations}

    assert by_name["odata_get_Guids"].path == "/Guids(guid'{Id}')"
    assert by_name["odata_get_Times"].path == "/Times(datetime'{When}')"


def test_unsupported_key_type_gets_list_only_with_note():
    xml = _metadata_with(
        """
        <EntityType Name="BinaryThing"><Key><PropertyRef Name="Id"/></Key><Property Name="Id" Type="Edm.Binary"/></EntityType>
        <EntityContainer Name="C"><EntitySet Name="Binaries" EntityType="N.BinaryThing"/></EntityContainer>
        """
    )

    contract = contract_from_metadata(xml, "metadata.xml")

    assert [operation.name for operation in contract.operations] == ["odata_list_Binaries"]
    assert "unsupported type 'Edm.Binary'" in " ".join(contract.notes)


def test_notes_do_not_depend_on_version_attributes():
    xml = _metadata_with(
        """
        <EntityType Name="Thing"><Key><PropertyRef Name="Id"/></Key><Property Name="Id" Type="Edm.Int32"/></EntityType>
        <EntityContainer Name="C"><EntitySet Name="Things" EntityType="N.Thing"/></EntityContainer>
        """,
        version="",
    )

    contract = contract_from_metadata(xml, "metadata.xml")

    assert contract.notes[0] == (
        "Read-only discovery slice: EntitySet writes, ActionImports, and non-GET function imports are not emitted."
    )


@pytest.mark.parametrize(
    "url",
    [
        "https://sap.example.test/odata?x=1",
        "https://sap.example.test/odata#fragment",
    ],
)
def test_live_discovery_rejects_query_and_fragment(url, monkeypatch):
    monkeypatch.setattr(
        "requests.get", lambda *args, **kwargs: pytest.fail("invalid OData URL was fetched")
    )

    with pytest.raises(ContractError, match="without credentials, a query, or a fragment"):
        contract_from_url(url)


def test_live_discovery_fetches_only_metadata_with_xml_accept(monkeypatch):
    body = FIXTURE.read_bytes()
    calls = []

    def fake_get(url, **kwargs):
        calls.append((url, kwargs))
        return _Response(body)

    monkeypatch.setattr("requests.get", fake_get)
    contract = contract_from_url("https://sap.example.test/sap/opu/odata/sap/API_BUSINESS_PARTNER/")

    assert len(calls) == 1
    assert calls[0][0] == "https://sap.example.test/sap/opu/odata/sap/API_BUSINESS_PARTNER/$metadata"
    assert calls[0][1]["headers"] == {"Accept": "application/xml"}
    assert calls[0][1]["allow_redirects"] is False
    assert contract.base_url == "https://sap.example.test/sap/opu/odata/sap/API_BUSINESS_PARTNER"
    config, _ = build_config_from_contract(contract)
    assert config["adapters"][0]["config"]["base_url"] == contract.base_url


def test_metadata_url_is_normalized_without_fetching_twice(monkeypatch):
    monkeypatch.setattr("requests.get", lambda url, **kwargs: _Response(FIXTURE.read_bytes()))
    _root, base = fetch_metadata(
        "https://sap.example.test/sap/opu/odata/sap/API_BUSINESS_PARTNER/$metadata"
    )
    assert base == "https://sap.example.test/sap/opu/odata/sap/API_BUSINESS_PARTNER"


def test_live_discovery_rejects_redirects(monkeypatch):
    monkeypatch.setattr("requests.get", lambda url, **kwargs: _Response(b"", status_code=302))

    with pytest.raises(ContractError, match="HTTP 302"):
        contract_from_url("https://sap.example.test/odata")


def test_live_discovery_explains_saved_metadata_for_401(monkeypatch):
    monkeypatch.setattr("requests.get", lambda url, **kwargs: _Response(b"", status_code=401))

    with pytest.raises(ContractError, match="--odata-metadata"):
        contract_from_url("https://sap.example.test/odata")


def test_live_discovery_rejects_credentials_in_url(monkeypatch):
    monkeypatch.setattr(
        "requests.get", lambda *args, **kwargs: pytest.fail("credential-bearing URL was fetched")
    )

    with pytest.raises(ContractError, match="without credentials"):
        contract_from_url("https://user:secret@sap.example.test/odata")


def test_live_discovery_bounds_response_size(monkeypatch):
    monkeypatch.setattr("legacy2mcp.discovery.odata._MAX_METADATA_BYTES", 10)
    monkeypatch.setattr("requests.get", lambda url, **kwargs: _Response(b"x" * 11))

    with pytest.raises(ContractError, match="exceeds 10 bytes"):
        contract_from_url("https://sap.example.test/odata")
