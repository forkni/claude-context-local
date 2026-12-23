"""Postings lists for BM25Okapi scoring.

``rank_bm25.BM25Okapi.get_scores`` visits every document in Python once per
query token. ``BM25Postings`` keeps, per token, only the documents that hold it,
and returns the same float64 array bit for bit. The one difference: where
``rank_bm25`` computes 0/0 (an empty document at ``b=1``, or ``k1=0``) and
returns NaN, the score here is 0.
"""

import numpy as np
from rank_bm25 import BM25Okapi


class BM25Postings:
    """Token -> (document positions, term counts) view of one ``BM25Okapi``.

    Only the corpus is snapshotted. ``idf``, ``k1``, ``b`` and ``avgdl`` are read
    from the source object on each call, because ``BM25Index.load`` overwrites
    ``k1``/``b`` after unpickling.
    """

    def __init__(self, bm25: BM25Okapi) -> None:
        """Build the postings lists.

        Args:
            bm25: A built ``BM25Okapi``. Its corpus must not change afterwards.
        """
        self.source = bm25
        positions: dict[str, list[int]] = {}
        counts: dict[str, list[int]] = {}
        for index, frequencies in enumerate(bm25.doc_freqs):
            for token, count in frequencies.items():
                if token not in positions:
                    positions[token] = []
                    counts[token] = []
                positions[token].append(index)
                counts[token].append(count)
        self._postings: dict[str, tuple[np.ndarray, np.ndarray]] = {
            token: (
                np.array(docs, dtype=np.int32),
                np.array(counts[token], dtype=np.int64),
            )
            for token, docs in positions.items()
        }
        self._doc_len = np.array(bm25.doc_len)

    def get_scores(self, query_tokens: list[str]) -> np.ndarray:
        """Score every document, as ``BM25Okapi.get_scores`` does.

        Args:
            query_tokens: Tokenized query. A repeated token adds again.

        Returns:
            One score per document, in corpus order.
        """
        bm25 = self.source
        k1, b, avgdl = bm25.k1, bm25.b, bm25.avgdl
        scores = np.zeros(bm25.corpus_size)
        for token in query_tokens:
            entry = self._postings.get(token)
            if entry is None:
                continue
            docs, freq = entry
            # Same operation order as rank_bm25: a different order rounds
            # differently and could swap tied documents.
            scores[docs] += (bm25.idf.get(token) or 0) * (
                freq
                * (k1 + 1)
                / (freq + k1 * (1 - b + b * self._doc_len[docs] / avgdl))
            )
        return scores
