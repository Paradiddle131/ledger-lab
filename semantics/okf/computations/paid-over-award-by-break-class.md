---
type: Attested Computation
title: How much did Chicago pay beyond the award on its fixed-award contracts, by the reconciliation's break class?
runtime: duckdb
attester:
  resource: /references/attester.md
x-ledger-lab-group-by:
- contract__break_class
extra:
  resource:
    labels:
      metric: paid_over_award
      version: "2"
      owner: payables-clerk
---

Answers [`paid_over_award`](/metrics/paid-over-award.md) as MetricFlow does, over the local build.

# Computation

```sql
select
  break_class as contract__break_class,
  sum(
    case when award_held_to > 0 then
      case when difference > 0 then difference else 0 end
    end
  ) as paid_over_award
from chicago_contract_reconciliation
group by break_class
```
