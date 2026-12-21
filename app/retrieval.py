"""Scoped full-text and vector candidates, rank fusion and local reranking."""

import math
import re
from collections import Counter, defaultdict
from itertools import pairwise

DEPTH = 20
LIMIT = 6
RRF_K = 60
FIELDS = "id,source,page,body,sha,rainfall,tsvector_to_array(search_vector) AS stems"
SCOPE = "owner=%s AND tenant_id=%s AND workspace_id=%s"
STOP_WORDS = (
    "a an and are as at be by can did do does for from give how i in is it of on or "
    "show the to was were what when where which who with"
)
STOP = frozenset(STOP_WORDS.split())


def terms(text):
    # Never pass user punctuation or query-language operators through to tsquery.
    return [
        t
        for t in re.findall(r"[^\W_]+", text.casefold())
        if t not in STOP and len(t) <= 64
    ]


def full_text(conn, access, words):
    if not words:
        return []
    query = " OR ".join(dict.fromkeys(words))
    return conn.execute(
        f"""SELECT {FIELDS}, tsvector_to_array(to_tsvector('english',%s)) AS wanted
            FROM chunks, websearch_to_tsquery('english',%s) AS q
            WHERE {SCOPE} AND search_vector @@ q
            ORDER BY ts_rank_cd(search_vector,q,32) DESC,id LIMIT %s""",
        (" ".join(words), query, *access.params, DEPTH),
    ).fetchall()


def fuse(*rankings):
    scores = defaultdict(float)
    candidates = {}
    for ranking in rankings:
        seen = set()
        for rank, item in enumerate(ranking, 1):
            key = item["id"]
            if key not in seen:
                seen.add(key)
                candidates[key] = item
                scores[key] += 1 / (RRF_K + rank)
    return [
        (candidates[k], scores[k])
        for k in sorted(scores, key=lambda k: (-scores[k], k))
    ]


def pairs(words):
    return set(pairwise(words))


def rerank(candidates, words, wanted):
    """Combine normalized rank consensus with term and adjacent phrase coverage."""
    phrases = pairs(words)
    # Weight rare query stems above terms repeated across the candidate pool.
    counts = Counter(stem for row, _ in candidates for stem in row["stems"])
    weights = {
        stem: math.log((1 + len(candidates)) / (1 + counts[stem])) + 1
        for stem in wanted
        if counts[stem]
    }
    total = sum(weights.values()) or 1

    def score(pair):
        row, rrf = pair
        tokens = terms(row["body"])
        coverage = sum(weights.get(t, 0) for t in row["stems"]) / total
        adjacency = len(phrases & pairs(tokens)) / max(len(phrases), 1)
        consensus = rrf * (RRF_K + 1) / 2
        return 0.35 * consensus + 0.50 * coverage + 0.15 * adjacency

    # Ties retain the deterministic order from fusion.
    return [item for item, _ in sorted(candidates, key=score, reverse=True)[:LIMIT]]


def hybrid(conn, access, vector, question):
    words = terms(question)[:64]
    dense = conn.execute(
        f"""SELECT {FIELDS} FROM chunks WHERE {SCOPE}
            ORDER BY embedding <=> %s::vector,id LIMIT %s""",
        (*access.params, str(vector), DEPTH),
    ).fetchall()
    lexical = full_text(conn, access, words)
    wanted = lexical[0]["wanted"] if lexical else []
    return rerank(fuse(dense, lexical), words, wanted)
