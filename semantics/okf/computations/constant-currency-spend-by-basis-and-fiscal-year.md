---
type: Attested Computation
title: What was spent on each basis in each fiscal year, in euros at constant rates?
runtime: duckdb
attester:
  resource: /references/attester.md
x-ledger-lab-group-by:
- group_total__basis
- group_total__fiscal_year
extra:
  resource:
    labels:
      metric: constant_currency_spend
      version: "2"
      owner: group-controller
---

Answers [`constant_currency_spend`](/metrics/constant-currency-spend.md) as MetricFlow does, over the local build.

# Computation

```sql
select
  basis as group_total__basis,
  fiscal_year as group_total__fiscal_year,
  case
    when count(distinct case when fiscal_period is not null then basis end)
      + count(distinct case when fiscal_period is null then basis end) = 1
    then coalesce(sum(amount_at_constant_rates), 0)
  end as constant_currency_spend
from group_totals
group by basis, fiscal_year
```
