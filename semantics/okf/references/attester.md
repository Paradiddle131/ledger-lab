---
type: Reference
title: The attester of the verified queries
---

# Attester

`agent/integrity.py` in the ledger-lab repository. It takes a reply and the rows of the verified queries it cites, renders every figure from those rows, and withholds a reply whose figure no row holds. `tests/semantics/test_verified_queries.py` holds each computation's SQL equal to MetricFlow's answer for its metric, grouping and filter.
