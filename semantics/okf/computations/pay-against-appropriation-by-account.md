---
type: Attested Computation
title: For each payroll account and fiscal year, what did the ordinance appropriate and what did the payroll pay?
runtime: duckdb
attester:
  resource: /references/attester.md
x-ledger-lab-group-by:
- pay_line__appropriation_code
- pay_line__fiscal_year
- pay_line__measure
extra:
  resource:
    labels:
      metric: pay_against_appropriation
      version: "1"
      owner: metric-owner
---

Answers [`pay_against_appropriation`](/metrics/pay-against-appropriation.md) as MetricFlow does, over the local build.

# Computation

```sql
select
  appropriation_code as pay_line__appropriation_code,
  fiscal_year as pay_line__fiscal_year,
  measure as pay_line__measure,
  sum(amount) as pay_against_appropriation
from pay_against_appropriations
group by appropriation_code, fiscal_year, measure
```
