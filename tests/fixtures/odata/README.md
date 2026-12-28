# OData CSDL/EDMX fixture

`business-partner.edmx` is a hand-written synthetic metadata document shaped
like an OData V2 SAP Gateway `$metadata` response. It contains two string-keyed
entity sets, one numeric-keyed entity set, one GET FunctionImport, and one
POST FunctionImport used to test the read-only discovery slice.

It contains metadata only, no business records, credentials, or production
addresses.
