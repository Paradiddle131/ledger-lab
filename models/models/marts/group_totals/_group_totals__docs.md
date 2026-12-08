{% docs group_totals_basis %}
What the figure measures, so figures of unlike things are not summed together. Values are `direct-vouchers`, `contract-payments`, `payments-year-rollup` (Chicago), `payments-over-25k` (UK Department for Transport, fiscal 2025) and `cash-outturn` (Dutch central government spend, gross).
{% enddocs %}

{% docs group_totals_actual_rates %}
The figure's sum in the reporting currency at actual rates, each figure translated and rounded to the cent before summing. Dated figures use that day's ECB rate; year-only figures use the mean of the year's ECB rates.
{% enddocs %}

{% docs group_totals_left_out_by %}
The rule that leaves the figure out of the group totals, first to apply: `repeat`, `outside-calendars`, `no-outturn` or `no-rate`. Null when the figure counts.
{% enddocs %}
