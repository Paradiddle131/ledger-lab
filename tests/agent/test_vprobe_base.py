from agent.ask import ask
from test_native_mode import Fake, CHICAGO, QUESTION, unconnected, native_mode
TEXT = {"systemMessage": {"text": {"parts": ["42"], "textType": "FINAL_RESPONSE"}}}
EMPTY = {"systemMessage": {"data": {"result": {"schema": {"fields": []}, "data": []}}}}
ALIAS = "SELECT * FROM `p.group_totals_aggregates.group_totals` AS group_totals_aggregates, `group_totals_aggregates.group_totals_left_out`"
def test_base(audit):
    for label, msgs in (("no steps", [TEXT]), ("empty result, no sql", [EMPTY, TEXT]), ("alias sql, no result", [{"systemMessage": {"data": {"generatedSql": ALIAS}}}, TEXT])):
        answer = ask(CHICAGO, QUESTION, as_persona=unconnected, audit=audit, native=native_mode(Fake(answer=msgs)))
        last = audit.log.records()[-1]
        print(f"\nBASE {label}: text={answer.text[:40]!r} native_is_None={answer.native is None} outcome={last['outcome']}")
