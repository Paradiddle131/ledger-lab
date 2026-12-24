---
type: Attested Computation
title: How much of the fixed awards of Chicago's contracts still running on 31 October 2026 is not yet paid?
runtime: duckdb
attester:
  resource: /references/attester.md
x-ledger-lab-group-by: []
x-ledger-lab-where: '{{ TimeDimension(''contract__last_ends_on'', ''day'') }} >= ''2026-10-31'''
extra:
  resource:
    labels:
      metric: remaining_commitment
      version: "3"
      owner: payables-clerk
---

Answers [`remaining_commitment`](/metrics/remaining-commitment.md) as MetricFlow does, over the local build.

# Computation

```sql
select
  sum(
    case when award_held_to > 0 then
      case when paid < award_held_to then award_held_to - paid else 0 end
    end
  ) as remaining_commitment
from chicago_contract_reconciliation
where last_ends_on >= date '2026-10-31'
```
