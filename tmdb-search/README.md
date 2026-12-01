# TMDB Search API

Full text search API for TMDB movies and TV shows using Meilisearch + FastAPI.

## URLs

- **API**: https://search.dhairya.codes
- **Health**: https://search.dhairya.codes/health
- **Search**: https://search.dhairya.codes/search?q=breaking+bad

## Quick Status

```bash
# Check services
sudo systemctl status meilisearch
sudo systemctl status tmdb-search

# Local test
curl http://127.0.0.1:8000/health
```

## Indexer

**Run quick (top 50k movies + 25k TV):**
```bash
tmux kill-session -t quick 2>/dev/null
cd /opt/tmdb-search && tmux new -d -s quick "/opt/tmdb-search/venv/bin/python indexer.py --quick"
```

**Run full (all records):**
```bash
cd /opt/tmdb-search && tmux new -d -s full "/opt/tmdb-search/venv/bin/python indexer.py --full"
```

**Watch progress:**
```bash
tmux attach -t quick   # or 'full'
```
- Ctrl+B then D to detach

## Files

- `/opt/tmdb-search/api.py` - FastAPI server
- `/opt/tmdb-search/indexer.py` - Indexer (--quick or --full)
- `/opt/tmdb-search/config.py` - Config

## Services

```bash
sudo systemctl stop tmdb-search
sudo systemctl start tmdb-search
sudo systemctl stop meilisearch
sudo systemctl start meilisearch
sudo systemctl reload nginx
```

## Current Status

- Indexer running in tmux session `quick` (top 50k movies + 25k TV)
- ~25 items/sec, ETA ~1 hour for quick mode
- Meilisearch handles upserts by ID - safe to re-run
