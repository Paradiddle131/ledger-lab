from tests.agent.test_native_mode import *  # noqa
from tests.agent.test_native_mode import ANSWER, CAPPED, Fake, native_mode, records, unconnected, CHICAGO, QUESTION
from agent.ask import ask

def _run(audit, messages):
    ask(CHICAGO, QUESTION, as_persona=unconnected, audit=audit, native=native_mode(Fake(answer=messages)))
    (r,) = records(audit)
    return r["outcome"]

def test_retry_after_error(audit):
    print("\nVERIFY retry-after-error:", _run(audit, [{"systemMessage": {"data": {"generatedSql": "SELECT bad"}}}, CAPPED, *ANSWER]))

def test_second_query_no_result(audit):
    print("\nVERIFY second-query-no-result:", _run(audit, [*ANSWER[:3], {"systemMessage": {"data": {"generatedSql": "SELECT other"}}}, ANSWER[3]]))

def test_no_final_text(audit):
    print("\nVERIFY no-final-text:", _run(audit, ANSWER[:3]))
