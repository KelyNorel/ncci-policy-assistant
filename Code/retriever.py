"""
retriever.py
Queries ChromaDB and returns ranked chunks with citation metadata.
Combines dense (embedding) search with BM25 lexical search over the same
chunks, merged via reciprocal rank fusion, then re-ranks with MMR
(Maximal Marginal Relevance) to balance relevance and diversity, plus a
per-page limit to avoid redundant chunks from the same page.
"""

import re

import numpy as np
import chromadb
from rank_bm25 import BM25Okapi
from sentence_transformers import SentenceTransformer

CHROMA_DIR    = "chroma_db"
COLLECTION    = "ncci_2026"
EMBED_MODEL   = "all-MiniLM-L6-v2"
TOP_K         = 5     # final chunks returned
FETCH_K       = 15    # candidates fetched before MMR filtering
MMR_DIVERSITY = 0.4   # 0 = pure relevance, 1 = pure diversity
MAX_PER_PAGE  = 2     # max chunks from the same page
MIN_SCORE = 0.42  # minimum relevance score to include a chunk
RRF_K = 60  # reciprocal rank fusion constant (standard default)

# Singletons — loaded once per process
_model      = None
_collection = None
_bm25       = None
_bm25_ids   = None


def _get_model():
    global _model
    if _model is None:
        _model = SentenceTransformer(EMBED_MODEL)
    return _model


def _get_collection():
    global _collection
    if _collection is None:
        client      = chromadb.PersistentClient(path=CHROMA_DIR)
        _collection = client.get_collection(COLLECTION)
    return _collection


def _tokenize(text: str) -> list[str]:
    return re.findall(r"\w+", text.lower())


def _get_bm25():
    """Build (once) a BM25 index over every chunk in the collection."""
    global _bm25, _bm25_ids
    if _bm25 is None:
        collection = _get_collection()
        corpus     = collection.get(include=["documents"])
        _bm25_ids  = corpus["ids"]
        _bm25      = BM25Okapi([_tokenize(doc) for doc in corpus["documents"]])
    return _bm25, _bm25_ids


def _reciprocal_rank_fusion(ranked_id_lists: list[list[str]], k: int = RRF_K) -> dict[str, float]:
    """
    Merge multiple ranked id lists into one score per id:
      score(id) = sum over lists containing id of 1 / (k + rank)
    """
    scores: dict[str, float] = {}
    for ranked_ids in ranked_id_lists:
        for rank, doc_id in enumerate(ranked_ids):
            scores[doc_id] = scores.get(doc_id, 0.0) + 1.0 / (k + rank + 1)
    return scores


def _cosine_sim(a: np.ndarray, b: np.ndarray) -> float:
    return float(np.dot(a, b) / (np.linalg.norm(a) * np.linalg.norm(b) + 1e-9))


def _mmr(
    query_emb: np.ndarray,
    candidate_embs: np.ndarray,
    candidates: list[dict],
    top_k: int,
    diversity: float,
) -> list[dict]:
    """
    Maximal Marginal Relevance — selects top_k chunks that are
    both relevant to the query AND diverse from each other.

    diversity=0  -> pure relevance ranking (same as before)
    diversity=1  -> maximize diversity, ignore relevance
    diversity=0.4 -> balanced (our default)
    """
    selected      = []
    selected_embs = []
    remaining     = list(range(len(candidates)))

    for _ in range(min(top_k, len(candidates))):
        best_idx   = None
        best_score = -float("inf")

        for i in remaining:
            relevance = _cosine_sim(query_emb, candidate_embs[i])
            if selected_embs:
                redundancy = max(_cosine_sim(candidate_embs[i], s) for s in selected_embs)
            else:
                redundancy = 0.0
            mmr_score = (1 - diversity) * relevance - diversity * redundancy
            if mmr_score > best_score:
                best_score = mmr_score
                best_idx   = i

        selected.append(candidates[best_idx])
        selected_embs.append(candidate_embs[best_idx])
        remaining.remove(best_idx)

    return selected


def retrieve(query: str, top_k: int = TOP_K, fetch_k: int = FETCH_K) -> list[dict]:
    """
    Returns top_k diverse, relevant chunks by combining dense (embedding)
    search and BM25 lexical search via reciprocal rank fusion, then
    re-ranking with MMR, with a limit of MAX_PER_PAGE chunks per page to
    avoid redundancy.

    Each chunk is a dict:
      {text, chapter, section_letter, section_title, page_start, score}
    """
    model      = _get_model()
    collection = _get_collection()
    bm25, bm25_ids = _get_bm25()

    query_emb = model.encode([query])[0]

    # ── Dense (embedding) search ──
    dense_results = collection.query(
        query_embeddings=[query_emb.tolist()],
        n_results=min(fetch_k, collection.count()),
        include=["documents", "metadatas", "embeddings"],
    )
    dense_ids = dense_results["ids"][0]

    chunk_info = {
        doc_id: {"text": doc, "metadata": meta, "embedding": np.array(emb)}
        for doc_id, doc, meta, emb in zip(
            dense_ids,
            dense_results["documents"][0],
            dense_results["metadatas"][0],
            dense_results["embeddings"][0],
        )
    }

    # ── BM25 lexical search over the same chunks ──
    bm25_scores = bm25.get_scores(_tokenize(query))
    ranked_idx  = np.argsort(bm25_scores)[::-1]
    lexical_ids = [bm25_ids[i] for i in ranked_idx[:fetch_k] if bm25_scores[i] > 0]

    # ── Merge the two ranked lists with reciprocal rank fusion ──
    fused_scores = _reciprocal_rank_fusion([dense_ids, lexical_ids])
    fused_ids    = sorted(fused_scores, key=fused_scores.get, reverse=True)[:fetch_k]

    # Fetch chunk data for any fused ids the dense query didn't already return
    missing_ids = [doc_id for doc_id in fused_ids if doc_id not in chunk_info]
    if missing_ids:
        extra = collection.get(ids=missing_ids, include=["documents", "metadatas", "embeddings"])
        for doc_id, doc, meta, emb in zip(extra["ids"], extra["documents"], extra["metadatas"], extra["embeddings"]):
            chunk_info[doc_id] = {"text": doc, "metadata": meta, "embedding": np.array(emb)}

    candidates     = []
    candidate_embs = []

    for doc_id in fused_ids:
        info = chunk_info[doc_id]
        meta = info["metadata"]
        emb  = info["embedding"]
        candidates.append({
            "text":           info["text"],
            "chapter":        meta.get("chapter", ""),
            "section_letter": meta.get("section_letter", ""),
            "section_title":  meta.get("section_title", ""),
            "page_start":     meta.get("page_start", ""),
            "score":          round(_cosine_sim(query_emb, emb), 3),
        })
        candidate_embs.append(emb)

    candidate_embs = np.array(candidate_embs)

    # Get more MMR candidates than needed so page filter has room to work
    mmr_results = _mmr(query_emb, candidate_embs, candidates, top_k * 2, MMR_DIVERSITY)

    # Limit to MAX_PER_PAGE chunks per page
    page_counts = {}
    diverse     = []
    for chunk in mmr_results:
        page = chunk["page_start"]
        if page_counts.get(page, 0) < MAX_PER_PAGE:
            diverse.append(chunk)
            page_counts[page] = page_counts.get(page, 0) + 1
        if len(diverse) == top_k:
            break
    #for c in diverse:
    #    print(f"**********  score={c['score']:.3f} | {c['section_title']} | p.{c['page_start']}")
    return [c for c in diverse if c["score"] >= MIN_SCORE]        



def format_context(chunks: list[dict]) -> str:
    """
    Formats retrieved chunks into a numbered context block for the LLM prompt.
    Each chunk gets a [SOURCE N] label that the LLM can cite.
    """
    lines = []
    for i, c in enumerate(chunks, 1):
        citation = (
            f"{c['chapter']}, Section {c['section_letter']}. {c['section_title']}, "
            f"p.{c['page_start']}"
        ).strip(", ")
        lines.append(f"[SOURCE {i}] ({citation})\n{c['text']}")
    return "\n\n---\n\n".join(lines)


def format_citation(chunk: dict) -> str:
    """Short citation string for display in the UI."""
    letter = f"{chunk['section_letter']}. " if chunk["section_letter"] else ""
    return (
        f"{chunk['chapter']} | {letter}{chunk['section_title']} | p.{chunk['page_start']}"
    )

def warmup():
    """Pre-initialize singletons so parallel threads don't race on startup."""
    _get_model()
    _get_collection()

