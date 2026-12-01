# Database ERD

The entity-relationship diagram, the layered model and the star schema now live
together in **[7. Schema design](07_SCHEMA_DESIGN.md)**, so the cardinalities,
the key derivations and the constraint table stay beside the diagram they
describe.

- [Entity-relationship diagram](07_SCHEMA_DESIGN.md#entity-relationship-diagram)
- [Layered bronze/silver/gold model](07_SCHEMA_DESIGN.md#layered-model)
- [Star schema](07_SCHEMA_DESIGN.md#star-schema)
- [Field-by-field definitions](data_dictionary.md)

Executable DDL: `sql/sqlite/010_warehouse.sql` (zero-install) and
`sql/001_bronze_silver_gold.sql` (PostgreSQL).
