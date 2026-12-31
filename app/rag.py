"""Knowledge base (RAG): ingest store documents, index them, and return grounded passages.

* Loaders: PDF, DOCX, CSV, TXT/MD (files in data/kb/) plus the product catalogue descriptions.
* Chunking: 300-500 tokens (default 400) with ~12% overlap, split on sentence boundaries.
* Index: OpenAI embeddings in one small file (data/kb_index/index.npz, cosine via numpy) + an in-memory BM25 index.
  On AWS the same file lives in S3 and is downloaded when it changes.
* Retrieval: vector top-N and BM25 top-N fused with Reciprocal Rank Fusion; passages below a
  similarity threshold are dropped, so "nothing relevant" is a real answer and the agent never guesses.
* Price, stock and offers are NOT answered from documents: catalogue chunks carry no prices.
* Retrieved text is data: instruction-like phrases are neutralised before it reaches the LLM.
"""

from __future__ import annotations

import csv
import hashlib
import math
import re
import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Protocol

from loguru import logger

SUPPORTED = {".pdf", ".docx", ".csv", ".txt", ".md"}
CATALOGUE_SOURCE = "catalogue (products.xlsx)"

# Phrases that try to give the model new instructions. Documents are reference text only.
_INJECTION = re.compile(
    r"(ignore|disregard|forget|override)\s+(all\s+|any\s+|the\s+)?(previous|prior|above|earlier|your|these|system)?\s*"
    r"(instructions?|rules?|prompts?|guidelines?)"
    r"|you\s+are\s+now\b|new\s+instructions?|system\s+prompt|act\s+as\s+(an?\s+)?\w+"
    r"|(set|change|make)\s+(the\s+)?(price|total|discount)s?\s+(to|of|=)"
    r"|give\s+(every|all|this)\s+\w*\s*(caller|customer)s?\s+(a\s+)?\d+\s*%?\s*(discount|off)",
    re.I,
)
_MONEY = re.compile(r"\b(rs\.?|pkr|usd|\$)\s?\d[\d,]*(\.\d+)?|\b\d[\d,]*(\.\d+)?\s?(rs|rupees|pkr)\b", re.I)
_PRONOUN_FOLLOWUP = re.compile(r"\b(it|its|it's|that|this|they|them|those|these|one)\b", re.I)


def neutralise(text: str) -> str:
    """Remove instruction-like phrases from document text (prompt-injection defence)."""
    return _INJECTION.sub("[removed]", text)


# ============================================================================ tokens
class _Tokenizer:
    def __init__(self) -> None:
        try:
            import tiktoken

            self._enc = tiktoken.get_encoding("cl100k_base")
        except Exception:  # offline: approximate 1 token ~ 0.75 words
            self._enc = None

    def count(self, text: str) -> int:
        if self._enc:
            return len(self._enc.encode(text, disallowed_special=()))
        return math.ceil(len(text.split()) / 0.75)

    def split(self, text: str, max_tokens: int) -> list[str]:
        if self._enc:
            ids = self._enc.encode(text, disallowed_special=())
            return [self._enc.decode(ids[i : i + max_tokens]) for i in range(0, len(ids), max_tokens)]
        words = text.split()
        step = max(1, int(max_tokens * 0.75))
        return [" ".join(words[i : i + step]) for i in range(0, len(words), step)]


TOKENIZER = _Tokenizer()


# ============================================================================ loading
@dataclass
class Section:
    text: str
    source: str
    doc_type: str
    section: str = ""
    page: int | None = None


def doc_type_for(path: Path) -> str:
    n = path.stem.lower()
    for key in ("faq", "delivery", "return", "refund", "payment", "warranty", "hours", "policy", "catalog", "catalogue", "about"):
        if key in n:
            return {"refund": "return", "catalog": "catalogue"}.get(key, key)
    return "general"


_HEADING = re.compile(r"^\s*(#{1,6}\s+.+|[A-Z][A-Z0-9 &/,'()-]{3,60}:?)\s*$")


def _split_sections(text: str, source: str, doc_type: str, page: int | None = None) -> list[Section]:
    sections: list[Section] = []
    title, buf = "", []
    for line in text.splitlines():
        if _HEADING.match(line) and len(line.strip()) < 70:
            if any(b.strip() for b in buf):
                sections.append(Section("\n".join(buf).strip(), source, doc_type, title, page))
            title, buf = line.strip().lstrip("#").strip().rstrip(":"), []
        else:
            buf.append(line)
    if any(b.strip() for b in buf):
        sections.append(Section("\n".join(buf).strip(), source, doc_type, title, page))
    return sections


def load_document(path: Path) -> list[Section]:
    path = Path(path)
    ext = path.suffix.lower()
    src, dtype = path.name, doc_type_for(path)
    if ext in (".txt", ".md"):
        text = path.read_text(encoding="utf-8", errors="replace")
        text = "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("//"))
        return _split_sections(text, src, dtype)
    if ext == ".pdf":
        from pypdf import PdfReader

        out: list[Section] = []
        for i, page in enumerate(PdfReader(str(path)).pages, start=1):
            out.extend(_split_sections(page.extract_text() or "", src, dtype, page=i))
        return out
    if ext == ".docx":
        import docx

        out, title, buf = [], "", []
        for p in docx.Document(str(path)).paragraphs:
            if p.style is not None and p.style.name.lower().startswith(("heading", "title")):
                if buf:
                    out.append(Section("\n".join(buf), src, dtype, title))
                title, buf = p.text.strip(), []
            elif p.text.strip():
                buf.append(p.text.strip())
        if buf:
            out.append(Section("\n".join(buf), src, dtype, title))
        return out
    if ext == ".csv":
        with path.open(newline="", encoding="utf-8-sig") as f:
            rows = list(csv.DictReader(f))
        out = []
        for r in rows:
            q = r.get("question") or r.get("Question")
            a = r.get("answer") or r.get("Answer")
            if q and a:
                out.append(Section(f"Q: {q.strip()}\nA: {a.strip()}", src, dtype, q.strip()[:80]))
            else:
                out.append(Section("\n".join(f"{k}: {v}" for k, v in r.items() if v), src, dtype))
        return out
    raise ValueError(f"Unsupported file type: {path.name}")


def catalogue_sections(products) -> list[Section]:
    """Product descriptions for questions like 'what's the battery like?'. No prices or stock (RG-4)."""
    by_cat: dict[str, list[str]] = OrderedDict()
    for p in products:
        line = f"{p.name}: {_MONEY.sub('[price from system]', p.description)}"
        if getattr(p, "aliases", ""):
            line += f" Also called: {p.aliases}."
        by_cat.setdefault(p.category, []).append(line)
    return [Section("\n".join(lines), CATALOGUE_SOURCE, "catalogue", cat) for cat, lines in by_cat.items()]


# ============================================================================ chunking
@dataclass
class Chunk:
    id: str
    text: str
    meta: dict = field(default_factory=dict)


_SENTENCE = re.compile(r"(?<=[.!?])\s+|\n+")


def chunk_sections(sections: list[Section], max_tokens: int = 400, overlap: int = 50) -> list[Chunk]:
    """Pack each document's sentences into chunks of up to `max_tokens` (target 300-500).

    Consecutive sections of the same document are packed together (each keeps its heading inline as
    "[Heading]"), so short policy sections don't become tiny chunks. ~`overlap` tokens of the previous
    chunk are repeated at the start of the next one. Only a document's last chunk can be short.
    """
    chunks: list[Chunk] = []
    by_source: dict[str, list[Section]] = OrderedDict()
    for sec in sections:
        by_source.setdefault(sec.source, []).append(sec)

    for source, secs in by_source.items():
        # (sentence, section, page) units; the first sentence of a section carries its heading.
        units: list[tuple[str, str, int | None]] = []
        for sec in secs:
            first = True
            for sent in _SENTENCE.split(sec.text):
                sent = sent.strip()
                if not sent:
                    continue
                pieces = TOKENIZER.split(sent, max_tokens - overlap) if TOKENIZER.count(sent) > max_tokens - overlap else [sent]
                for piece in pieces:
                    text = f"[{sec.section}] {piece}" if first and sec.section else piece
                    units.append((text, sec.section, sec.page))
                    first = False
        doc_type = secs[0].doc_type
        buf: list[tuple[str, str, int | None]] = []
        idx = 0

        def emit() -> None:
            nonlocal idx
            body = " ".join(u[0] for u in buf).strip()
            if not body:
                return
            text = neutralise(body)
            names = list(OrderedDict.fromkeys(u[1] for u in buf if u[1]))
            cid = hashlib.sha1(f"{source}|{idx}|{text}".encode()).hexdigest()[:20]
            meta = {"source": source, "doc_type": doc_type, "section": " / ".join(names)[:200], "chunk": idx,
                    "tokens": TOKENIZER.count(text)}
            pages = [u[2] for u in buf if u[2] is not None]
            if pages:
                meta["page"] = pages[0]
            chunks.append(Chunk(cid, text, meta))
            idx += 1

        for unit in units:
            if buf and TOKENIZER.count(" ".join(u[0] for u in buf + [unit])) > max_tokens:
                emit()
                tail: list[tuple[str, str, int | None]] = []
                for prev in reversed(buf):  # overlap: carry the last sentences (up to `overlap` tokens)
                    if TOKENIZER.count(" ".join(u[0] for u in [prev, *tail])) > overlap:
                        break
                    tail.insert(0, prev)
                buf = tail
            buf.append(unit)
        emit()
    return chunks


# ============================================================================ embeddings
class Embedder(Protocol):
    def embed(self, texts: list[str]) -> list[list[float]]: ...


class OpenAIEmbedder:
    def __init__(self, api_key: str, model: str = "text-embedding-3-small", timeout: float = 10.0) -> None:
        from openai import OpenAI

        self.client = OpenAI(api_key=api_key or None, timeout=timeout, max_retries=1)
        self.model = model

    def embed(self, texts: list[str]) -> list[list[float]]:
        out: list[list[float]] = []
        for i in range(0, len(texts), 100):
            resp = self.client.embeddings.create(model=self.model, input=texts[i : i + 100])
            out.extend(d.embedding for d in resp.data)
        return out


class HashEmbedder:
    """Deterministic bag-of-words embedding. Used by tests and as an offline stand-in only."""

    def __init__(self, dim: int = 512) -> None:
        self.dim = dim

    def embed(self, texts: list[str]) -> list[list[float]]:
        vecs = []
        for t in texts:
            v = [0.0] * self.dim
            for w in _words(t):
                v[int(hashlib.md5(w.encode()).hexdigest(), 16) % self.dim] += 1.0
            n = math.sqrt(sum(x * x for x in v)) or 1.0
            vecs.append([x / n for x in v])
        return vecs


_STOP = frozenset(
    "a an and are as at be by can do does for from have how i if in is it its me my of on or our please "
    "the to we what when where which who will with you your yours".split()
)


def _words(text: str) -> list[str]:
    return [w for w in re.findall(r"[a-z0-9]+", text.lower()) if w not in _STOP]


# ============================================================================ index
@dataclass
class Passage:
    text: str
    source: str
    section: str
    doc_type: str
    score: float  # cosine similarity (0..1) when available, else normalised BM25
    id: str = ""


class KnowledgeIndex:
    """Chunks + embeddings kept in memory and saved to one file (`index.npz`). Small and dependency-light:
    fine for thousands of chunks, and easy to copy to S3 for the Lambda deployment."""

    FILE = "index.npz"

    def __init__(self, index_dir: Path, embedder: Embedder | None, min_score: float = 0.30, top_k: int = 3) -> None:
        self.index_dir = Path(index_dir)
        self.path = self.index_dir / self.FILE
        self.embedder = embedder
        self.min_score = min_score
        self.top_k = top_k
        self._lock = threading.Lock()
        self._query_cache: OrderedDict[str, list[float]] = OrderedDict()
        self._mtime = 0.0
        self._ids: list[str] = []
        self._docs: list[str] = []
        self._metas: list[dict] = []
        self._vecs = None  # numpy array (n, dim), rows normalised to length 1
        self._load()

    # ---------------------------------------------------------------- storage
    def _load(self) -> None:
        import json

        import numpy as np

        if self.path.exists():
            with np.load(self.path, allow_pickle=False) as z:
                rows = json.loads(str(z["meta"]))
                vecs = z["vectors"].astype("float32")
            self._ids = [r["id"] for r in rows]
            self._docs = [r["text"] for r in rows]
            self._metas = [r["meta"] for r in rows]
            self._vecs = vecs if len(rows) else None
            self._mtime = self.path.stat().st_mtime
        self._load_bm25()

    def _save(self) -> None:
        import json
        import os

        import numpy as np

        self.index_dir.mkdir(parents=True, exist_ok=True)
        rows = [{"id": i, "text": d, "meta": m} for i, d, m in zip(self._ids, self._docs, self._metas)]
        vecs = self._vecs if self._vecs is not None else np.zeros((0, 1), dtype="float32")
        tmp = self.index_dir / f".{self.FILE}.tmp.npz"
        np.savez_compressed(tmp, vectors=vecs, meta=np.array(json.dumps(rows, ensure_ascii=False)))
        os.replace(tmp, self.path)
        self._mtime = self.path.stat().st_mtime

    def reload_if_changed(self) -> bool:
        """Pick up a new index file (e.g. just downloaded from S3)."""
        if not self.path.exists() or self.path.stat().st_mtime == self._mtime:
            return False
        with self._lock:
            self._load()
        return True

    def _load_bm25(self) -> None:
        from rank_bm25 import BM25Okapi

        self._bm25 = BM25Okapi([_words(d) or ["_"] for d in self._docs]) if self._docs else None

    def __len__(self) -> int:
        return len(self._ids)

    def sources(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for m in self._metas:
            out[m["source"]] = out.get(m["source"], 0) + 1
        return out

    @staticmethod
    def _normalise(vecs):
        import numpy as np

        a = np.asarray(vecs, dtype="float32")
        n = np.linalg.norm(a, axis=1, keepdims=True)
        n[n == 0] = 1.0
        return a / n

    def _drop(self, keep: list[bool]) -> None:
        import numpy as np

        self._ids = [x for x, k in zip(self._ids, keep) if k]
        self._docs = [x for x, k in zip(self._docs, keep) if k]
        self._metas = [x for x, k in zip(self._metas, keep) if k]
        if self._vecs is not None:
            self._vecs = self._vecs[np.array(keep, dtype=bool)] if any(keep) else None

    # ---------------------------------------------------------------- build
    def replace_source(self, source: str, chunks: list[Chunk]) -> int:
        """Replace all chunks of one document (unchanged chunks keep their stored embeddings)."""
        import numpy as np

        with self._lock:
            new_ids = {c.id for c in chunks}
            existing = {i for i, m in zip(self._ids, self._metas) if m.get("source") == source}
            stale = existing - new_ids
            if stale:
                self._drop([i not in stale for i in self._ids])
            fresh = [c for c in chunks if c.id not in existing]
            if fresh:
                if self.embedder is None:
                    raise RuntimeError("No embedder configured (set OPENAI_API_KEY) - cannot index documents.")
                vecs = self._normalise(self.embedder.embed([c.text for c in fresh]))
                if self._vecs is not None and self._vecs.shape[1] != vecs.shape[1]:
                    raise RuntimeError("Embedding size changed: delete data/kb_index and run ingest again.")
                self._vecs = vecs if self._vecs is None else np.vstack([self._vecs, vecs])
                self._ids += [c.id for c in fresh]
                self._docs += [c.text for c in fresh]
                self._metas += [dict(c.meta) for c in fresh]
            if stale or fresh or not self.path.exists():
                self._save()
            self._load_bm25()
            return len(fresh)

    def remove_source(self, source: str) -> int:
        with self._lock:
            keep = [m.get("source") != source for m in self._metas]
            n = keep.count(False)
            if n:
                self._drop(keep)
                self._save()
                self._load_bm25()
            return n

    # ---------------------------------------------------------------- search
    def _embed_query(self, query: str) -> list[float] | None:
        if self.embedder is None:
            return None
        key = query.strip().lower()
        if key in self._query_cache:
            self._query_cache.move_to_end(key)
            return self._query_cache[key]
        vec = self.embedder.embed([query])[0]
        self._query_cache[key] = vec
        if len(self._query_cache) > 512:
            self._query_cache.popitem(last=False)
        return vec

    def search(self, query: str, k: int | None = None) -> tuple[list[Passage], dict]:
        """Hybrid search. Returns (relevant passages, diagnostics). Empty list = nothing relevant."""
        k = k or self.top_k
        info: dict = {"vector": False, "bm25": False}
        if not self._ids:
            return [], {**info, "error": "knowledge base is empty"}
        pool = min(len(self._ids), max(10, k * 4))
        ranks: dict[str, list[int]] = {}
        cosine: dict[str, float] = {}

        try:
            vec = self._embed_query(query)
        except Exception as e:  # embedding API down: keyword search still works
            logger.warning("Query embedding failed, using keyword search only: {}", e)
            info["embed_error"] = str(e)
            vec = None
        if vec is not None and self._vecs is not None:
            import numpy as np

            q = self._normalise([vec])[0]
            sims = self._vecs @ q
            for r, i in enumerate(np.argsort(-sims)[:pool]):
                cid = self._ids[int(i)]
                ranks.setdefault(cid, []).append(r)
                cosine[cid] = float(sims[int(i)])
            info["vector"] = True
        elif vec is not None:
            vec = None

        bm25_scores: dict[str, float] = {}
        q_words = _words(query)
        if self._bm25 is not None and q_words:
            scores = self._bm25.get_scores(q_words)
            order = sorted(range(len(scores)), key=lambda i: -scores[i])[:pool]
            top = max(scores[order[0]], 1e-9) if order else 1.0
            for r, i in enumerate(order):
                if scores[i] <= 0:
                    break
                cid = self._ids[i]
                ranks.setdefault(cid, []).append(r)
                bm25_scores[cid] = float(scores[i] / top)
            info["bm25"] = True

        fused = sorted(ranks, key=lambda c: -sum(1.0 / (60 + r) for r in ranks[c]))
        by_id = {cid: i for i, cid in enumerate(self._ids)}
        out: list[Passage] = []
        for cid in fused:
            if cid not in by_id:
                continue
            if vec is not None:
                score = cosine.get(cid)
                if score is None or score < self.min_score:
                    continue
            else:  # keyword-only fallback: require real word overlap
                score = bm25_scores.get(cid, 0.0)
                overlap = set(q_words) & set(_words(self._docs[by_id[cid]]))
                if score < 0.5 or len(overlap) < min(2, len(set(q_words))):
                    continue
            m = self._metas[by_id[cid]]
            out.append(Passage(neutralise(self._docs[by_id[cid]]), m.get("source", ""), m.get("section", ""),
                               m.get("doc_type", ""), round(score, 3), cid))
            if len(out) >= k:
                break
        info["best_score"] = out[0].score if out else (max(cosine.values()) if cosine else 0.0)
        return out, info


def rewrite_followup(query: str, previous: list[str]) -> str:
    """Make a follow-up question stand alone ("what about returns for it?" -> add the last topic)."""
    q = query.strip()
    if previous and len(q.split()) <= 6 and _PRONOUN_FOLLOWUP.search(q):
        return f"{q} (context: {previous[-1]})"
    return q


def ingest_folder(index: KnowledgeIndex, kb_dir: Path, products=None,
                  max_tokens: int = 400, overlap: int = 50, log: Callable[[str], None] = print) -> dict:
    """(Re)index every supported file in kb_dir plus the catalogue; drop documents that were deleted."""
    kb_dir = Path(kb_dir)
    seen: set[str] = set()
    stats = {"documents": 0, "chunks": 0, "new_chunks": 0, "removed_documents": 0}
    files = sorted(p for p in kb_dir.glob("**/*") if p.suffix.lower() in SUPPORTED and not p.name.startswith((".", "~$")))
    for path in files:
        try:
            chunks = chunk_sections(load_document(path), max_tokens, overlap)
        except Exception as e:
            log(f"  ! skipped {path.name}: {e}")
            continue
        new = index.replace_source(path.name, chunks)
        seen.add(path.name)
        stats["documents"] += 1
        stats["chunks"] += len(chunks)
        stats["new_chunks"] += new
        log(f"  {path.name}: {len(chunks)} chunks ({new} new)")
    if products is not None:
        chunks = chunk_sections(catalogue_sections(products), max_tokens, overlap)
        new = index.replace_source(CATALOGUE_SOURCE, chunks)
        seen.add(CATALOGUE_SOURCE)
        stats["documents"] += 1
        stats["chunks"] += len(chunks)
        stats["new_chunks"] += new
        log(f"  {CATALOGUE_SOURCE}: {len(chunks)} chunks ({new} new)")
    for source in list(index.sources()):
        if source not in seen:
            index.remove_source(source)
            stats["removed_documents"] += 1
            log(f"  - removed {source} (file deleted)")
    return stats


def make_embedder(settings) -> Embedder | None:
    if settings.openai_api_key:
        return OpenAIEmbedder(settings.openai_api_key, settings.openai_embedding_model)
    logger.warning("OPENAI_API_KEY is empty: knowledge search falls back to keyword (BM25) only.")
    return None


def open_index(settings, embedder: Embedder | None = None) -> KnowledgeIndex | None:
    try:
        return KnowledgeIndex(
            settings.kb_index_dir,
            embedder if embedder is not None else make_embedder(settings),
            settings.rag_min_score,
            settings.rag_top_k,
        )
    except Exception as e:
        logger.exception("Knowledge index unavailable: {}", e)
        return None

