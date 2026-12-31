"""(Re)build the knowledge base index from data/kb/ and the product catalogue.

    python scripts/ingest.py               # add new/changed files, drop deleted ones
    python scripts/ingest.py --rebuild     # wipe the index and embed everything again
    python scripts/ingest.py --list        # show indexed documents
    python scripts/ingest.py --search "do you deliver on sunday"

To update the knowledge base: add, replace or delete files in data/kb/ (PDF, DOCX, CSV, TXT, MD),
then run this script. Unchanged chunks keep their embeddings, so re-runs are quick and cheap.
"""

from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.config import get_settings  # noqa: E402
from app.knowledge_base import KnowledgeBase  # noqa: E402
from app.rag import HashEmbedder, KnowledgeIndex, ingest_folder, make_embedder  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--rebuild", action="store_true", help="delete the index first")
    ap.add_argument("--list", action="store_true", help="list indexed documents and exit")
    ap.add_argument("--search", help="run one hybrid search and print the passages")
    ap.add_argument("--no-catalogue", action="store_true", help="don't index product descriptions")
    ap.add_argument("--offline", action="store_true", help="use a local hash embedder (testing only)")
    args = ap.parse_args()

    s = get_settings()
    if args.rebuild and s.kb_index_dir.exists():
        shutil.rmtree(s.kb_index_dir)
        print(f"Removed {s.kb_index_dir}")
    embedder = HashEmbedder() if args.offline else make_embedder(s)
    if embedder is None:
        print("OPENAI_API_KEY is empty. Set it in .env (or use --offline for a test index).", file=sys.stderr)
        return 1
    index = KnowledgeIndex(s.kb_index_dir, embedder, s.rag_min_score, s.rag_top_k)

    if args.list:
        for src, n in sorted(index.sources().items()):
            print(f"{n:4d} chunks  {src}")
        return 0
    if args.search:
        passages, info = index.search(args.search)
        print(info)
        for p in passages:
            print(f"\n[{p.score}] {p.source} / {p.section}\n{p.text}")
        if not passages:
            print("Nothing relevant.")
        return 0

    if not s.kb_dir.exists() or not any(s.kb_dir.iterdir()):
        from scripts.make_sample_kb import write_kb

        write_kb(s.kb_dir)
        print(f"{s.kb_dir} was empty: wrote the sample documents.")
    products = None if args.no_catalogue else KnowledgeBase(s.products_path).all()
    print(f"Indexing {s.kb_dir} (chunks {s.rag_chunk_tokens} tokens, overlap {s.rag_chunk_overlap}) ...")
    stats = ingest_folder(index, s.kb_dir, products, s.rag_chunk_tokens, s.rag_chunk_overlap)
    print(f"Done: {stats['documents']} documents, {stats['chunks']} chunks "
          f"({stats['new_chunks']} embedded now), {stats['removed_documents']} removed. Index: {s.kb_index_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
