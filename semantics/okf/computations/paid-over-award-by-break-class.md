---
type: Attested Computation
title: How much did Chicago pay beyond the award on its fixed-award contracts, by the reconciliation's break class?
runtime: duckdb
attester:
  resource: /references/attester.md
x-ledger-lab-metric: paid_over_award
x-ledger-lab-version: 1
x-ledger-lab-owner: payables-clerk
x-ledger-lab-group-by:
- contract__break_class
---

Answers [`paid_over_award`](/ledger_lab.ossie.yaml#metric:paid_over_award) as MetricFlow does, over the local build.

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
