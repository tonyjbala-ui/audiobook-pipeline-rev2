# Explanation

Understanding-oriented documentation: architecture, principles, and intended design — why the system is shaped the way it is, and what constraints it answers to.

- [`overview.md`](overview.md) — system architecture overview.
- [`commissioning.md`](commissioning.md) — node lifecycle and commissioning.
- [`storage.md`](storage.md) — storage architecture and the S3 provisioning contract.
- [`sandbox-vms.md`](sandbox-vms.md) — dev/test VM pair architecture, shared S3 storage VM, trust boundary, network path, and lease lifecycle.
- [`PRINCIPLES.md`](PRINCIPLES.md) — project principles.
- [`use-cases.md`](use-cases.md) — use cases.
- [`dictionary-process.md`](dictionary-process.md) — the shared dictionary process (source, files, uses, failure behaviour).
- [`chapter-detection.md`](chapter-detection.md) — the 3-tier chapter detection cascade (PDF outline, printed TOC with folio-offset alignment, in-body headings/geometry) and the low-confidence LLM escape hatch.
- [`assets/`](assets/) — diagrams, including the OCR escalation drawing.

Explanation describes intent and context; where it disagrees with code or [`../reference/`](../reference/README.md), code and tests win and the drift is filed as an issue.
