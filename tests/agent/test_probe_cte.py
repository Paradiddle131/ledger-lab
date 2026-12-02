from agent.ask import Audit
from tests.agent.test_aggregates import Native, natively, said

def test_a_cte_named_like_a_qualified_cached_result_table(audit: Audit) -> None:
    sql = "WITH anon5f6e AS (SELECT 1 AS x) SELECT * FROM `p._0a1b2c3d.anon5f6e`"
    answer = natively(Native(said(sql)), audit)
    assert answer.native is None, answer.text
