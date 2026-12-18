---
type: Attested Computation
title: By account, what did the ERP post to the ledger in June 2026, debits less credits?
runtime: duckdb
attester:
  resource: /references/attester.md
x-ledger-lab-metric: posted_amount
x-ledger-lab-version: 1
x-ledger-lab-owner: group-controller
x-ledger-lab-group-by:
- ledger_line__account
x-ledger-lab-where: '{{ TimeDimension(''ledger_line__posting_date'', ''day'') }} >= ''2026-06-01'' and {{ TimeDimension(''ledger_line__posting_date'', ''day'') }} < ''2026-07-01'''
---

Answers [`posted_amount`](/ledger_lab.ossie.yaml#metric:posted_amount) as MetricFlow does, over the local build.

# Computation

```sql
select
  account as ledger_line__account,
  sum(debit - credit) as posted_amount
from ledger
where posting_date >= date '2026-06-01' and posting_date < date '2026-07-01'
group by account
```
