#!/usr/bin/env python3
"""Uploads docs.jsonl to Typesense without downtime.

Each run fills a new collection (foods_<time>), checks it, then points the "foods" alias at
it and deletes the older ones. The app only ever searches "foods", so it never sees a
half-filled index.

  TYPESENSE_HOST=... TYPESENSE_ADMIN_KEY=... python3 -I upload.py <data-dir>
  ... python3 -I upload.py --make-search-key   # prints a new search-only key for the app
  ... python3 -I upload.py --common <data-dir> # replaces only the common foods (common.jsonl) in
                                               # the live index, for food fixes between weekly runs
"""
import json, os, sys, time, urllib.error, urllib.request

HOST = os.environ["TYPESENSE_HOST"].replace("https://", "").rstrip("/")
KEY = os.environ["TYPESENSE_ADMIN_KEY"]
ALIAS = "foods"

FIELDS = [
    # searched
    {"name": "name", "type": "string"},
    {"name": "name_local", "type": "string[]", "optional": True},   # Serbian, Croatian, Bosnian names
    {"name": "names_other", "type": "string[]", "optional": True},  # every other language
    {"name": "aliases", "type": "string[]", "optional": True},
    {"name": "latin", "type": "string[]", "optional": True},        # Cyrillic names written in Latin
    {"name": "brand", "type": "string", "optional": True},
    # filtered and ranked
    {"name": "barcode", "type": "string", "optional": True},
    {"name": "source", "type": "string", "facet": True},             # common, off, usda
    {"name": "countries", "type": "string[]", "facet": True, "optional": True},
    {"name": "tier", "type": "int32"},
    {"name": "regional", "type": "bool", "optional": True},
    {"name": "popularity", "type": "int32"},
    # only returned to the app
    *({"name": n, "type": "float", "index": False, "optional": True}
      for n in ("calories", "protein", "carbs", "fat", "fiber", "sugar", "sodium", "serving_g")),
    {"name": "drink", "type": "bool", "index": False, "optional": True},
    {"name": "code", "type": "string", "index": False, "optional": True},
    {"name": "portions", "type": "string", "index": False, "optional": True},  # USDA portions, JSON
]


def req(method, path, body=None, raw=None, ok404=False):
    data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
    r = urllib.request.Request(f"https://{HOST}{path}", data=data, method=method,
                               headers={"X-TYPESENSE-API-KEY": KEY, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(r, timeout=120) as resp:
            return json.loads(resp.read() or b"null") if raw is None else resp.read().decode()
    except urllib.error.HTTPError as e:
        if ok404 and e.code == 404:
            return None
        sys.exit(f"{method} {path} -> {e.code}: {e.read().decode()[:400]}")


def make_search_key():
    key = req("POST", "/keys", {"description": "Hourplate app: search foods only",
                                "actions": ["documents:search"], "collections": [ALIAS]})
    print("search-only key (put it in the app):", key["value"])


def upload(data_dir):
    docs = [l for l in open(os.path.join(data_dir, "docs.jsonl")) if l.strip()]
    if len(docs) < 20_000:
        sys.exit(f"only {len(docs)} documents: refusing to replace the index")
    name = f"foods_{time.strftime('%Y%m%d_%H%M%S', time.gmtime())}"
    req("POST", "/collections", {"name": name, "fields": FIELDS, "default_sorting_field": "popularity"})
    failed = 0
    for i in range(0, len(docs), 5000):
        out = req("POST", f"/collections/{name}/documents/import?action=create", raw="".join(docs[i:i + 5000]).encode())
        for line in out.splitlines():
            if not json.loads(line).get("success"):
                failed += 1
                if failed <= 3:
                    print("failed:", line[:300])
    count = req("GET", f"/collections/{name}")["num_documents"]
    print(f"{name}: {count:,} documents ({failed} failed)")
    # sanity checks before switching: a broken build must never reach the app
    if failed > len(docs) * 0.01 or count < len(docs) * 0.99:
        req("DELETE", f"/collections/{name}")
        sys.exit("too many failures: kept the old index")
    for q, want in (("banana", "banana"), ("piletina", "chicken-breast-raw"), ("dukat mleko", None)):
        hits = req("GET", f"/collections/{name}/documents/search?q={urllib.request.quote(q)}&query_by=name,name_local,aliases,brand")["hits"]
        if not hits or (want and want not in [h["document"]["id"] for h in hits]):
            req("DELETE", f"/collections/{name}")
            sys.exit(f"check failed for {q!r}: kept the old index")
    # A test collection may still hold the alias's name: remove it so the alias can take over.
    if req("GET", f"/collections/{ALIAS}", ok404=True) and not req("GET", f"/aliases/{ALIAS}", ok404=True):
        req("DELETE", f"/collections/{ALIAS}")
    req("PUT", f"/aliases/{ALIAS}", {"collection_name": name})
    print(f"alias {ALIAS} -> {name}")
    for c in req("GET", "/collections"):
        if c["name"].startswith("foods_") and c["name"] != name:
            req("DELETE", f"/collections/{c['name']}")
            print("deleted", c["name"])


def upload_common(data_dir):
    """Common foods change whenever the app publishes a food fix; products only weekly. Upserts
    every common food into the live collection, then removes common foods no longer in the list."""
    docs = [l for l in open(os.path.join(data_dir, "common.jsonl")) if l.strip()]
    if len(docs) < 500:
        sys.exit(f"only {len(docs)} common foods: refusing to touch the index")
    live = req("GET", f"/aliases/{ALIAS}")["collection_name"]
    out = req("POST", f"/collections/{live}/documents/import?action=upsert", raw="".join(docs).encode())
    failed = [line for line in out.splitlines() if not json.loads(line).get("success")]
    for line in failed[:3]:
        print("failed:", line[:300])
    if failed:
        sys.exit(f"{len(failed)} common foods failed: nothing removed")
    keep = {json.loads(l)["id"] for l in docs}
    stale, page = [], 1
    while True:
        hits = req("GET", f"/collections/{live}/documents/search?q=*&filter_by=tier:0&include_fields=id&per_page=250&page={page}")["hits"]
        stale += [h["document"]["id"] for h in hits if h["document"]["id"] not in keep]
        if len(hits) < 250:
            break
        page += 1
    for fid in stale:
        req("DELETE", f"/collections/{live}/documents/{urllib.request.quote(fid, safe='')}", ok404=True)
    print(f"{live}: {len(docs)} common foods updated, {len(stale)} removed")


if __name__ == "__main__":
    if sys.argv[1:] == ["--make-search-key"]:
        make_search_key()
    elif sys.argv[1:2] == ["--common"]:
        upload_common(sys.argv[2])
    else:
        upload(sys.argv[1])
