---
type: Attested Computation
title: How many vehicle complaints did the road safety agency receive about each make?
runtime: duckdb
attester:
  resource: /references/attester.md
x-ledger-lab-group-by:
- complaint__make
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
  make as complaint__make,
  count(complaint_id) as vehicle_complaints
from vehicle_complaints
group by make
```
