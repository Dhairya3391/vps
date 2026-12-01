import gzip
import json
import time
import sys
import argparse
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from datetime import datetime, timedelta
from tqdm import tqdm
from concurrent.futures import ThreadPoolExecutor, as_completed
import meilisearch

from config import TMDB_API_KEY, MEILI_URL, MEILI_KEY, INDEX_NAME

# Setup Meilisearch client
client = meilisearch.Client(MEILI_URL, MEILI_KEY)
client.create_index(INDEX_NAME, {"primaryKey": "id"})
index = client.index(INDEX_NAME)

index.update_settings({
    "searchableAttributes": ["title", "original_title"],
    "displayedAttributes": [
        "tmdb_id",
        "title",
        "original_title",
        "media_type",
        "year",
        "popularity",
        "episode_count",
        "original_language",
    ],
    "sortableAttributes": ["popularity", "year"],
    "filterableAttributes": ["media_type", "year"],
    "rankingRules": [
        "words",
        "typo",
        "proximity",
        "attribute",
        "sort",
        "exactness",
    ],
    "typoTolerance": {
        "enabled": True,
        "minWordSizeForTypos": {"oneTypo": 3, "twoTypos": 5},
    },
    "pagination": {"maxTotalHits": 10000},
})

# Reusable HTTP Session with connection pooling and retries
session = requests.Session()
adapter = HTTPAdapter(
    pool_connections=30,
    pool_maxsize=30,
    max_retries=Retry(
        total=3,
        backoff_factor=0.5,
        status_forcelist=[500, 502, 503, 504],
    ),
)
session.mount("https://", adapter)
session.mount("http://", adapter)
session.headers.update({
    "Accept": "application/json",
    "User-Agent": "TMDB-Indexer/1.0",
})


def download_export(media_type):
    now = datetime.now()
    dates_to_try = [
        now.strftime("%m_%d_%Y"),
        (now - timedelta(days=1)).strftime("%m_%d_%Y"),
    ]

    filename = "tv_series" if media_type == "tv" else "movie"
    r = None
    url = None

    for d in dates_to_try:
        url = f"https://files.tmdb.org/p/exports/{filename}_ids_{d}.json.gz"
        print(f"Checking export: {url}")
        res = session.get(url, stream=True, timeout=60)
        if res.status_code == 200:
            r = res
            print(f"Downloading export from {d}")
            break

    if r is None or r.status_code != 200:
        raise RuntimeError(f"Could not download TMDB export for {media_type}")

    records = []
    with gzip.open(r.raw, "rt", encoding="utf-8") as f:
        for line in f:
            try:
                obj = json.loads(line)
                if not obj.get("adult", False) and obj.get("popularity", 0) > 0:
                    records.append(obj)
            except Exception:
                continue

    records.sort(key=lambda x: x.get("popularity", 0), reverse=True)
    return records


def fetch_title(tmdb_id, media_type, retries=3):
    endpoint = "movie" if media_type == "movie" else "tv"
    url = f"https://api.themoviedb.org/3/{endpoint}/{tmdb_id}?api_key={TMDB_API_KEY}"

    for attempt in range(retries):
        try:
            r = session.get(url, timeout=6)
            if r.status_code == 429:
                retry_after = int(r.headers.get("Retry-After", 8))
                time.sleep(retry_after)
                continue
            if r.status_code in (404, 401):
                return None
            if r.status_code != 200:
                return None

            d = r.json()
            title = d.get("title") or d.get("name") or ""
            original_title = d.get("original_title") or d.get("original_name") or ""
            year = (d.get("release_date") or d.get("first_air_date") or "")[:4]
            if not title:
                return None

            doc = {
                "id": f"{media_type}_{tmdb_id}",
                "tmdb_id": tmdb_id,
                "title": title,
                "original_title": original_title if original_title != title else "",
                "media_type": media_type,
                "year": year,
                "popularity": round(d.get("popularity", 0), 2),
                "original_language": d.get("original_language", "en"),
            }
            if media_type == "tv":
                doc["episode_count"] = d.get("number_of_episodes", 0)
            else:
                doc["episode_count"] = None
            return doc
        except Exception:
            if attempt == retries - 1:
                return None
            time.sleep(1)
    return None


def index_media(media_type, records, max_workers=15, batch_pause=0.1):
    batch = []
    skipped = 0
    chunk_size = 5000

    total_chunks = (len(records) - 1) // chunk_size + 1
    for i in range(0, len(records), chunk_size):
        chunk = records[i : i + chunk_size]
        print(f"Processing chunk {i // chunk_size + 1}/{total_chunks} ({i}-{min(i + chunk_size, len(records))})")

        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = {executor.submit(fetch_title, rec["id"], media_type): rec for rec in chunk}
            with tqdm(total=len(futures), desc=f"  Indexing {media_type}") as pbar:
                for future in as_completed(futures):
                    doc = future.result()
                    if doc:
                        batch.append(doc)
                    else:
                        skipped += 1
                    if len(batch) >= 500:
                        index.add_documents(batch)
                        batch = []
                        if batch_pause > 0:
                            time.sleep(batch_pause)
                    pbar.update(1)

    if batch:
        index.add_documents(batch)
    print(f"{media_type}: indexed {len(records) - skipped}, skipped {skipped}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--daily", action="store_true", help="Index top 30k movies + 15k TV shows (fast daily sync)")
    parser.add_argument("--quick", action="store_true", help="Index top 50k movies + 25k TV shows")
    parser.add_argument("--full", action="store_true", help="Index everything")
    args = parser.parse_args()

    print(f"=== TMDB Indexer Starting at {datetime.now().isoformat()} ===")
    if args.daily:
        print("\n[DAILY MODE] Top 30k movies + 15k TV shows (~10 mins)")
        print("\n[1/2] Movies")
        movies = download_export("movie")[:30000]
        index_media("movie", movies, max_workers=15)
        print("\n[2/2] TV Shows")
        tv = download_export("tv")[:15000]
        index_media("tv", tv, max_workers=15)
    elif args.quick:
        print("\n[QUICK MODE] Top 50k movies + 25k TV shows")
        print("\n[1/2] Movies")
        movies = download_export("movie")[:50000]
        index_media("movie", movies, max_workers=15)
        print("\n[2/2] TV Shows")
        tv = download_export("tv")[:25000]
        index_media("tv", tv, max_workers=15)
    else:
        print("\n[FULL MODE] All records")
        print("\n[1/2] Movies")
        movies = download_export("movie")
        index_media("movie", movies, max_workers=15, batch_pause=0.2)
        print("\n[2/2] TV Shows")
        tv = download_export("tv")
        index_media("tv", tv, max_workers=15, batch_pause=0.2)
    print(f"\nDone at {datetime.now().isoformat()}.")
