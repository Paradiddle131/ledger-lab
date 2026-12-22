{% docs payment_key %}
Names one payment, unique across entities. Not permanent: it changes with a row the publisher edits, a revised UK month, or a new hash key on a hashed payee.
{% enddocs %}

{% docs payment_entity_id %}
The entity that paid: `chicago` or `uk-transport`. The Dutch government has no rows here, because its file holds budget lines, not payments.
{% enddocs %}

{% docs payment_currency %}
The currency the entity paid in: `USD` for Chicago, `GBP` for the UK department. Amounts are never translated, so never add rows of different currencies.
{% enddocs %}

{% docs payment_date %}
The day the payment was made. Null when the source gives only a year (Chicago's rolled-up payments), so a filter on days drops those.
{% enddocs %}

{% docs payment_fiscal_year %}
The entity's fiscal year, named by the year it opens in (Chicago's January to December, the UK's April to March). Null where the calendars do not cover the payment.
{% enddocs %}

{% docs payment_fiscal_period %}
The fiscal period (1 to 12) of the payment's day, from the fiscal calendar; null when the payment has no day or the calendars do not cover it.
{% enddocs %}

{% docs payment_amount %}
The amount paid, a decimal in the entity's currency (never a float), with its sign as served: a refund or reversal is negative.
{% enddocs %}

{% docs payment_vendor_name %}
The payee: an organisation's name in clear, `person:` and a keyed hash for one who is or may be a person, or the UK department's own `REDACTED`.
{% enddocs %}

{% docs payment_vendor_is_hashed %}
True when the payee's name is a keyed hash.
{% enddocs %}

{% docs payment_document_number %}
Chicago's voucher or the UK department's transaction number, as served or hashed (`id:`). Not a key: numbers repeat, `#`, `DIRECT DEBIT` and `Multiple` are placeholders, and rolled-up rows have none.
{% enddocs %}

{% docs payment_contract_number %}
The contract paid against, as served. Null for every UK row and for Chicago's direct vouchers. A number the contracts table lacks stays, with no award.
{% enddocs %}

{% docs payment_award_after_revisions %}
The contract's award with every revision added, in the entity's currency. It repeats on each payment, so never sum it. 0 means no fixed award, or one taken back.
{% enddocs %}

{% docs payment_is_repeat %}
True on a row that repeats a payment already counted; leave these out of any sum. Chicago pairs under two vendor names may stay unflagged; UK rows are never flagged.
{% enddocs %}

{% docs payment_source_table %}
The landed table the row comes from (`chicago-payments`, `uk-transport-spend`).
{% enddocs %}

{% docs payment_vendor_organisation_name %}
The payee's name in clear, or the UK department's `REDACTED`. Null where the payee is or may be a person; `vendor_person_key` is then set.
{% enddocs %}

{% docs payment_vendor_person_key %}
The keyed hash (`person:`) that stands for a payee who is or may be a person. Null for an organisation; `vendor_organisation_name` is then set.
{% enddocs %}

{% docs payment_document_reference %}
Chicago's voucher number in clear; null on UK rows, hashed payees and `Multiple`. Null on another numbered row means a hashed payee shares the voucher.
{% enddocs %}
