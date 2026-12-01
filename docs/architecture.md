# MVP architecture

The architecture, data-flow and lineage diagrams, the stage-ordering rationale
and the security posture now live in
**[9. Architecture and data flow](09_ARCHITECTURE.md)**.

- [System architecture](09_ARCHITECTURE.md#system-architecture)
- [Data flow by grain](09_ARCHITECTURE.md#data-flow-by-grain)
- [Why the stage order is what it is](09_ARCHITECTURE.md#why-the-stage-order-is-what-it-is)
- [Column-level lineage](09_ARCHITECTURE.md#column-level-lineage)
- [Security posture](09_ARCHITECTURE.md#security-posture)
- [Deliberately deferred technology](09_ARCHITECTURE.md#deliberately-deferred)

The short version: the pipeline is
`ingest -> profile -> clean -> validate -> canonicalise -> deduplicate ->
transform -> screen -> store -> serve`, batch-oriented and replay-safe, running
in one process with no external services. Kafka, Flink, Iceberg and dbt are
deferred with stated trigger conditions rather than excluded permanently, and
the single-node choice is measured in
[10. Distributed processing](10_DISTRIBUTED_PROCESSING.md).
