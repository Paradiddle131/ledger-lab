---
type: Attested Computation
title: How many vehicle complaints did the road safety agency receive each month?
runtime: duckdb
attester:
  resource: /references/attester.md
x-ledger-lab-group-by:
- metric_time__month
extra:
  resource:
    labels:
      metric: vehicle_complaints
      version: "1"
      owner: safety-analyst
---

Answers [`vehicle_complaints`](/metrics/vehicle-complaints.md) as MetricFlow does, over the local build.

# Computation

```sql
select
  date_trunc('month', received_on) as metric_time__month,
  count(complaint_id) as vehicle_complaints
from vehicle_complaints
group by date_trunc('month', received_on)
```
