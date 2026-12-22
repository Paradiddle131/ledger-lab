---
type: Attested Computation
title: What share of vehicle recalls came after five or more complaints about the cars and parts they cover?
runtime: duckdb
attester:
  resource: /references/attester.md
x-ledger-lab-group-by: []
extra:
  resource:
    labels:
      metric: recalls_after_complaints_rate
      version: "1"
      owner: safety-analyst
---

Answers [`recalls_after_complaints_rate`](/metrics/recalls-after-complaints-rate.md) as MetricFlow does, over the local build.

# Computation

```sql
select
  cast(sum(case when complaints_before >= 5 then 1 else 0 end) as double)
    / cast(nullif(sum(case when complaints_before is not null then 1 else 0 end), 0) as double)
    as recalls_after_complaints_rate
from vehicle_recalls
```
