---
type: Attested Computation
title: How many of Chicago's extended contracts still running are past their own extension options, and how many could not be read?
runtime: duckdb
attester:
  resource: /references/attester.md
x-ledger-lab-group-by:
- contract__extension_outcome
extra:
  resource:
    labels:
      metric: extended_contracts
      version: "1"
      owner: payables-clerk
---

Answers [`extended_contracts`](/metrics/extended-contracts.md) as MetricFlow does, over the local build.

# Computation

```sql
select
  extension_outcome as contract__extension_outcome,
  sum(case when extension_outcome is not null then 1 end) as extended_contracts
from chicago_contract_reconciliation
group by extension_outcome
```
