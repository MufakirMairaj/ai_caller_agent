#!/bin/sh
# Start the phone server: sample data on first run, (re)index the knowledge base, then serve.
set -e
[ -f data/products.xlsx ] || python scripts/make_sample_products.py
[ -d data/kb ] || python scripts/make_sample_kb.py
python scripts/ingest.py || echo "WARNING: knowledge base not indexed (check OPENAI_API_KEY). Continuing."
exec uvicorn server:app --host 0.0.0.0 --port "${SERVER_PORT:-8000}" --proxy-headers
