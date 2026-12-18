---
type: Attested Computation
title: How much of the City of Chicago's fixed contract awards is not yet paid?
runtime: duckdb
attester:
  resource: /references/attester.md
x-ledger-lab-metric: remaining_commitment
x-ledger-lab-version: 1
x-ledger-lab-owner: payables-clerk
x-ledger-lab-group-by: []
---

Answers [`remaining_commitment`](/ledger_lab.ossie.yaml#metric:remaining_commitment) as MetricFlow does, over the local build.

# Computation

```sql
select
  sum(
    case when award_held_to > 0 then
      case when paid < award_held_to then award_held_to - paid else 0 end
    end
  ) as remaining_commitment
from chicago_contract_reconciliation
```
