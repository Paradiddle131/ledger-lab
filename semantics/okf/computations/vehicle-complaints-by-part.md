---
type: Attested Computation
title: How many vehicle complaints name each part of the car?
runtime: duckdb
attester:
  resource: /references/attester.md
x-ledger-lab-group-by:
- complaint_part__part_group
extra:
  resource:
    labels:
      metric: vehicle_complaints_by_part
      version: "1"
      owner: safety-analyst
---

Answers [`vehicle_complaints_by_part`](/metrics/vehicle-complaints-by-part.md) as MetricFlow does, over the local build.

# Computation

```sql
select
  part_group as complaint_part__part_group,
  count(complaint_part_key) as vehicle_complaints_by_part
from complaint_parts
group by part_group
```
