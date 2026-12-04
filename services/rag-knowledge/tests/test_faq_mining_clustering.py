"""Actual BGE score witnesses reduced from the frozen 69-row #17 fixture."""
from itertools import permutations

from knowledge_platform.faq_mining.worker import complete_link_clusters


def test_complete_link_keeps_positive_pair_before_taste_refund_for_every_order():
    # positive-001, taste-only-01, positive-030: chronological insertion joins
    # the negative to the first positive and irreversibly loses the second one.
    questions = ['positive-001', 'negative-taste_only_refund-01', 'positive-030']
    scores = {(0, 1): 0.9311455675229817,
              (0, 2): 0.9526973943565864,
              (1, 2): 0.8891688013760861}
    expected = {frozenset(['positive-001', 'positive-030']),
                frozenset(['negative-taste_only_refund-01'])}
    for order in permutations(range(3)):
        texts = [questions[i] for i in order]
        reordered = {(a, b): scores[tuple(sorted((order[a], order[b])))]
                     for a in range(3) for b in range(a+1, 3)}
        actual = complete_link_clusters(texts, reordered, .89)
        assert {frozenset(texts[i] for i in group) for group in actual} == expected


def test_complete_link_does_not_chain_through_a_positive_bridge():
    # Every link to positive-001 exceeds .89, but the actual limiting positive
    # pair falls below .895. A neighbor/chaining merge would wrongly join all 3.
    questions = ['positive-001', 'positive-030', 'positive-034']
    scores = {(0, 1): 0.9526973943565864,
              (0, 2): 0.9232872060274536,
              (1, 2): 0.8941562406502662}
    assert complete_link_clusters(questions, scores, .895) == [[0, 1], [2]]
    assert complete_link_clusters(questions, scores, .89) == [[0, 1, 2]]
