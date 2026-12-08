{% docs payment_key %}
A key naming one payment, unique across entities. It is stable across landings made with the same hash key.
{% enddocs %}

{% docs payment_entity_id %}
The entity that paid, by its id in `access/personas.yaml` (`chicago`, `uk-transport`).
{% enddocs %}

{% docs payment_currency %}
The currency the entity paid in (`USD` for Chicago, `GBP` for the UK department). Amounts are never translated here.
{% enddocs %}

{% docs payment_date %}
The day the payment was made. Null when the source gives only a year.
{% enddocs %}

{% docs payment_fiscal_year %}
The entity's fiscal year from the fiscal calendar. Null where the calendars do not cover the year.
{% enddocs %}

{% docs payment_fiscal_period %}
The fiscal period (1 to 12) of the payment's day. Null when the payment has no day or the calendars do not cover it.
{% enddocs %}

{% docs payment_amount %}
The amount paid, a decimal in the entity's currency. A refund or reversal is negative.
{% enddocs %}

{% docs payment_vendor_name %}
The payee as landed: the name in clear, or the keyed hash (`person:` prefix) for a payee who may be a person. Kept for the published contract; use `vendor_organisation_name` and `vendor_person_key` instead.
{% enddocs %}

{% docs payment_vendor_is_hashed %}
True when the payee's name is a keyed hash.
{% enddocs %}

{% docs payment_document_number %}
The voucher or transaction number as published, which may be a placeholder (`Multiple`, `#`, `DIRECT DEBIT`) or a keyed hash. Null on a rolled-up row.
{% enddocs %}

{% docs payment_contract_number %}
The contract the payment was made against. Null for direct vouchers and for every UK row, whose files carry no contract.
{% enddocs %}

{% docs payment_award_after_revisions %}
The contract's award once every revision is applied, a decimal in the entity's currency. Null where the payment has no contract or the contract number is not in the contracts table. An award of 0 is a blanket contract, not a fixed award.
{% enddocs %}

{% docs payment_is_repeat %}
True on a row that repeats another served row of the same entity, so sums that exclude repeats count each payment once. False on the first row of each group.
{% enddocs %}

{% docs payment_source_table %}
The landed table the row comes from (`chicago-payments`, `uk-transport-spend-2025`).
{% enddocs %}

{% docs payment_vendor_organisation_name %}
The payee's name in clear when it is an organisation; null where the payee is or may be a person. Exactly one of this and `vendor_person_key` is set on every row.
{% enddocs %}

{% docs payment_vendor_person_key %}
The keyed hash standing for a payee who is or may be a person; null for an organisation. Exactly one of this and `vendor_organisation_name` is set on every row.
{% enddocs %}

{% docs payment_document_reference %}
Chicago's voucher number in clear, where the payee is in clear. Null on every UK row and on any row whose payee is hashed.
{% enddocs %}
