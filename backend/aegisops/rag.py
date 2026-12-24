import re
from collections import defaultdict
from hashlib import blake2b
from math import hypot


def tokens(text):
    return re.findall(r"[一-鿿]|[a-z0-9]+", text.lower())


def embed(text):
    # Stable feature hashing keeps seed docs and new memories comparable offline.
    vec = [0.0] * 384
    for word in tokens(text):
        i = int.from_bytes(blake2b(word.encode(), digest_size=4).digest(), "big")
        vec[i % 384] += 1 if i % 768 < 384 else -1
    norm = hypot(*vec) or 1
    return [x / norm for x in vec]


def document_text(doc):
    return " ".join(doc[k] for k in ("title", "service_name", "content"))


def rrf(*rankings):
    scores = defaultdict(float)
    for ranking in rankings:
        for rank, key in enumerate(ranking, 1):
            scores[key] += 1 / (60 + rank)
    return sorted(scores, key=scores.get, reverse=True)


def hybrid(docs, query, limit):
    words = set(tokens(query))
    q = embed(query)
    lexical = {}
    vector = {}
    for k, d in docs.items():
        text = document_text(d)
        score = len(words.intersection(tokens(text)))
        if score:
            lexical[k] = score
        vector[k] = sum(x * y for x, y in zip(q, embed(text)))
    ranks = [sorted(r, key=r.get, reverse=True)[:20] for r in (lexical, vector)]
    return [docs[k] for k in rrf(*ranks)[:limit]]


def topology(edges, service):
    def walk(left, right):
        found = {service}
        stack = [service]
        while stack:
            current = stack.pop()
            for e in edges:
                if e[left] == current and e[right] not in found:
                    found.add(e[right])
                    stack.append(e[right])
        return sorted(found - {service})

    upstream = walk("target_service", "source_service")
    downstream = walk("source_service", "target_service")
    return {
        "upstream": upstream,
        "downstream": downstream,
        "blast_radius": [service, *upstream],
    }
