{% docs group_totals_basis %}
What the figure is; never add unlike ones. Chicago's `direct-vouchers`, `contract-payments` and `payments-year-rollup`, the UK department's `payments-over-25k`, or the Dutch State's gross `cash-outturn`: budget-fund transfers counted twice, debt repayments included.
{% enddocs %}

{% docs group_totals_actual_rates %}
The sum in the reporting currency at each payment day's ECB rates, or the year's average for yearly figures. It moves with the rates; `amount_at_constant_rates` does not.
{% enddocs %}

{% docs group_totals_left_out_by %}
Why the figure is left out, null when it counts: `repeat`, `in-group` (between the UK department's own bodies), `outside-calendars`, `no-outturn` (none served yet) or `no-rate` (no ECB rates).
{% enddocs %}
