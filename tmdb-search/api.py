import os
import re
import time
from collections import OrderedDict
from contextlib import asynccontextmanager
from typing import Optional, Dict, Any, List

import httpx
from fastapi import FastAPI, Query, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import ORJSONResponse

from config import MEILI_URL, MEILI_KEY, INDEX_NAME

# Precompiled regexes
re_words = re.compile(r"[a-z0-9]+")
re_spaces = re.compile(r"\s+")

# In-memory word frequency dictionary from file for instantaneous compound splitting
WORD_FREQ: Dict[str, int] = {}
KNOWN_WORDS: set = set()

dict_path = os.path.join(os.path.dirname(__file__), "frequency_dictionary_en_82_765.txt")
if os.path.exists(dict_path):
    try:
        with open(dict_path, "r", encoding="utf-8") as f:
            for line in f:
                parts = line.split()
                if len(parts) == 2:
                    w = parts[0].lower()
                    freq = int(parts[1])
                    WORD_FREQ[w] = freq
        KNOWN_WORDS = set(WORD_FREQ.keys())
    except Exception as e:
        print(f"Warning: could not load frequency dictionary: {e}")

# Fast in-memory LRU Cache with TTL
class TTLCache:
    def __init__(self, maxsize: int = 5000, ttl: int = 600):
        self.maxsize = maxsize
        self.ttl = ttl
        self.cache: OrderedDict[str, tuple[float, Any]] = OrderedDict()

    def get(self, key: str) -> Optional[Any]:
        if key not in self.cache:
            return None
        ts, val = self.cache[key]
        if time.monotonic() - ts > self.ttl:
            del self.cache[key]
            return None
        self.cache.move_to_end(key)
        return val

    def set(self, key: str, val: Any) -> None:
        if key in self.cache:
            del self.cache[key]
        elif len(self.cache) >= self.maxsize:
            self.cache.popitem(last=False)
        self.cache[key] = (time.monotonic(), val)

CACHE = TTLCache(maxsize=5000, ttl=600)

# HTTP client with persistent connection pooling
http_client: Optional[httpx.AsyncClient] = None

@asynccontextmanager
async def lifespan(app: FastAPI):
    global http_client
    http_client = httpx.AsyncClient(
        base_url=MEILI_URL,
        headers={
            "Authorization": f"Bearer {MEILI_KEY}",
            "Content-Type": "application/json",
        },
        timeout=httpx.Timeout(2.5, connect=1.0),
        limits=httpx.Limits(max_keepalive_connections=100, max_connections=200, keepalive_expiry=60.0),
        http2=False,
    )
    yield
    if http_client:
        await http_client.aclose()

app = FastAPI(title="TMDB Search API (Ultra Fast)", default_response_class=ORJSONResponse, lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET"],
    allow_headers=["*"],
)

ATTRIBUTES_TO_RETRIEVE = [
    "tmdb_id",
    "title",
    "original_title",
    "media_type",
    "year",
    "popularity",
    "episode_count",
    "original_language",
]

def split_compound(word: str) -> Optional[str]:
    """Split concatenated words (e.g. 'attackontitan' -> 'attack on titan') using word frequencies."""
    w = word.lower()
    n = len(w)
    if n < 5:
        return None

    # Try 2-word split
    best_2 = None
    best_score_2 = 0
    for i in range(2, n - 2):
        left, right = w[:i], w[i:]
        if left in KNOWN_WORDS and right in KNOWN_WORDS:
            score = WORD_FREQ[left] + WORD_FREQ[right]
            if score > best_score_2:
                best_score_2 = score
                best_2 = f"{left} {right}"

    # Try 3-word split (e.g. attack on titan, game of thrones)
    best_3 = None
    best_score_3 = 0
    if n >= 9:
        for i in range(2, n - 4):
            for j in range(i + 2, n - 2):
                p1, p2, p3 = w[:i], w[i:j], w[j:]
                if p1 in KNOWN_WORDS and p2 in KNOWN_WORDS and p3 in KNOWN_WORDS:
                    score = WORD_FREQ[p1] + WORD_FREQ[p2] + WORD_FREQ[p3]
                    if score > best_score_3:
                        best_score_3 = score
                        best_3 = f"{p1} {p2} {p3}"

    if best_3 and best_score_3 > best_score_2:
        return best_3
    return best_2

async def execute_meili_search(query: str, limit: int, filter_expr: Optional[str] = None) -> List[Dict[str, Any]]:
    if not http_client:
        return []
    payload: Dict[str, Any] = {
        "q": query,
        "limit": limit,
        "attributesToRetrieve": ATTRIBUTES_TO_RETRIEVE,
    }
    if filter_expr:
        payload["filter"] = filter_expr

    try:
        resp = await http_client.post(f"/indexes/{INDEX_NAME}/search", json=payload)
        if resp.status_code == 200:
            data = resp.json()
            return data.get("hits", [])
    except Exception as e:
        print(f"Meilisearch query error: {e}")
    return []

async def perform_search(q: str, limit: int, filter_expr: Optional[str] = None) -> Dict[str, Any]:
    raw_q = q.strip()
    if not raw_q:
        return {"query": "", "corrected_query": None, "total": 0, "results": []}

    cache_key = f"{filter_expr or 'all'}:{limit}:{raw_q.lower()}"
    cached = CACHE.get(cache_key)
    if cached is not None:
        return cached

    # 1. Primary search with native Meilisearch typo tolerance and prefix matching
    clean_q = re_spaces.sub(" ", raw_q)
    hits = await execute_meili_search(clean_q, limit, filter_expr)
    corrected_q: Optional[str] = None

    # 2. Smart fallback if 0 hits: check for compound words (e.g. 'attackontitan')
    if not hits and " " not in clean_q and len(clean_q) >= 5:
        split_q = split_compound(clean_q)
        if split_q and split_q != clean_q:
            split_hits = await execute_meili_search(split_q, limit, filter_expr)
            if split_hits:
                hits = split_hits
                corrected_q = split_q

    result = {
        "query": raw_q,
        "corrected_query": corrected_q,
        "total": len(hits),
        "results": hits,
    }
    CACHE.set(cache_key, result)
    return result

@app.get("/search")
async def search(
    q: str = Query("", min_length=0, max_length=200),
    limit: int = Query(20, ge=1, le=100),
):
    return await perform_search(q, limit, None)

@app.get("/movies")
async def search_movies(
    q: str = Query("", min_length=0, max_length=200),
    limit: int = Query(20, ge=1, le=100),
):
    return await perform_search(q, limit, "media_type = movie")

@app.get("/tv")
async def search_tv(
    q: str = Query("", min_length=0, max_length=200),
    limit: int = Query(20, ge=1, le=100),
):
    return await perform_search(q, limit, "media_type = tv")

@app.get("/health")
async def health():
    if not http_client:
        raise HTTPException(status_code=503, detail="HTTP client uninitialized")
    try:
        resp = await http_client.get("/health")
        if resp.status_code == 200:
            return {"status": "ok"}
    except Exception:
        pass
    raise HTTPException(status_code=503, detail="Meilisearch down")
