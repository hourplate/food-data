#!/usr/bin/env python3
"""Builds Hourplate's search index: one JSON line per food, ready for Typesense.

Three sources, best first:
  tier 0  Hourplate's common foods (published by the app on Supabase Storage)
  tier 1  Open Food Facts products sold in the region (and DE/AT products from the shops there)
  tier 2  USDA plain foods (Foundation, SR Legacy)   tier 3  USDA dishes (FNDDS)

  python3 -I build.py <data-dir>      # reads <data-dir>/{off,usda,common}, writes <data-dir>/docs.jsonl
  python3 -I build.py <data-dir> --common   # common foods only, writes <data-dir>/common.jsonl

No dependencies beyond Python 3.9.
"""
import csv, gzip, html, json, os, re, sys, time, unicodedata, zipfile, collections

csv.field_size_limit(10**9)
DATA = sys.argv[1]

# The region the app is sold in first. Products count as "regional" when most of the
# countries they're sold in are here, so local brands beat international ones.
REGION = {"RS", "HR", "BA", "SI", "ME", "MK"}
# German and Austrian products reach the region through these chains (Lidl, dm...), but
# Open Food Facts often only tags them as German or Austrian.
CHAIN_COUNTRIES = {"DE", "AT"}
CHAINS = ("lidl", "kaufland", "dm", "spar", "interspar", "hofer", "billa", "penny", "müller", "muller", "rossmann")

COUNTRIES = {
    "serbia": "RS", "croatia": "HR", "bosnia-and-herzegovina": "BA", "slovenia": "SI",
    "montenegro": "ME", "north-macedonia": "MK", "germany": "DE", "austria": "AT",
    "kosovo": "XK", "albania": "AL", "bulgaria": "BG", "romania": "RO", "hungary": "HU",
    "switzerland": "CH", "italy": "IT", "greece": "GR", "france": "FR", "spain": "ES",
    "portugal": "PT", "belgium": "BE", "netherlands": "NL", "united-kingdom": "GB",
    "ireland": "IE", "poland": "PL", "czech-republic": "CZ", "slovakia": "SK",
    "denmark": "DK", "norway": "NO", "sweden": "SE", "finland": "FI", "united-states": "US",
}
STALE_BEFORE = time.time() - 6 * 365 * 86400  # not edited for six years: probably gone from shops

# Serbian Cyrillic -> Latin, so "пилетина" finds "piletina" (the app converts queries the same way).
CYR = dict(zip("абвгдђежзијклљмнњопрстћуфхцчџшАБВГДЂЕЖЗИЈКЛЉМНЊОПРСТЋУФХЦЧЏШ",
               ["a", "b", "v", "g", "d", "đ", "e", "ž", "z", "i", "j", "k", "l", "lj", "m", "n", "nj", "o", "p", "r",
                "s", "t", "ć", "u", "f", "h", "c", "č", "dž", "š"] * 2))


def latin(s):
    return "".join(CYR.get(ch, ch) for ch in s)


def num(v):
    try:
        x = float(v)
        return x if x == x else None
    except (TypeError, ValueError):
        return None


def plausible(kcal, p, c, f, alcohol=0.0):
    """Same rule as the app (OpenFoodFacts.isPlausible)."""
    if None in (kcal, p, c, f):
        return False
    if not (0 <= kcal <= 900 and p >= 0 and c >= 0 and f >= 0 and p + c + f <= 101):
        return False
    est = p * 4 + c * 4 + f * 9 + alcohol * 7
    return est * 0.65 - 25 <= kcal <= est * 1.35 + 25


def tidy_name(name):
    """'MILK CHOCOLATE' -> 'Milk chocolate', 'sveze mleko' -> 'Sveze mleko' (like the app).
    Also decodes web escapes some products carry: '&quot;Dukat&quot;' -> '"Dukat"'."""
    name = " ".join(html.unescape(name).split())
    if len(name) > 3 and name == name.upper() and any(ch.isalpha() for ch in name):
        name = name.lower()
    return name[:1].upper() + name[1:]


def is_drink(categories):
    """Same rule as the app (OpenFoodFacts.isDrink): a drink you pour counts as water."""
    if "en:beverages" not in categories:
        return False
    not_as_sold = ("alcoholic", "powder", "syrup", "concentrate", "preparation", "dehydrated", "instant", "tablet")
    return not any(word in tag for tag in categories for word in not_as_sold)


# ---------------------------------------------------------------- common foods (tier 0)
def common():
    foods = json.load(open(os.path.join(DATA, "common", "BasicFoods.json")))
    n = len(foods)
    for i, f in enumerate(foods):
        names = f.get("names") or {}
        local = [names[l] for l in ("sr", "hr", "bs") if names.get(l)]
        other = [v for l, v in names.items() if l not in ("sr", "hr", "bs") and v]
        everything = [f["name"], *names.values(), *f.get("aliases", [])]
        yield {
            "id": f["id"], "source": "common", "tier": 0, "name": f["name"], "name_local": local,
            "names_other": other, "aliases": f.get("aliases", []),
            "latin": sorted({latin(s) for s in everything if latin(s) != s}),
            # no country list = a staple eaten everywhere
            "countries": f.get("countries") or ["ALL"], "popularity": n - i,
        }


# ---------------------------------------------------------------- USDA (tiers 2 and 3)
NUT = {"208": "calories", "203": "protein", "205": "carbs", "204": "fat",
       "291": "fiber", "269": "sugar", "307": "sodium"}
CAPS = re.compile(r"\b[A-Z][A-Z'&\-]{2,}\b")
NOT_BRANDS = {"NFS", "NS", "USDA", "DHA", "ARA", "UHT", "RTE", "RTF", "USA"}
MIXED_CASE_BRANDS = ("Oscar Mayer",)


def stale_branded(name):
    """SR Legacy writes brands in capitals ('Cereals, QUAKER, ...'); those values froze in 2018."""
    return name.startswith(MIXED_CASE_BRANDS) or any(w not in NOT_BRANDS for w in CAPS.findall(name))


def usda(stats):
    for zname in sorted(os.listdir(os.path.join(DATA, "usda"))):
        if not zname.endswith(".zip"):
            continue
        kind = "foundation" if "foundation" in zname else "sr_legacy" if "sr_legacy" in zname else "survey"
        with zipfile.ZipFile(os.path.join(DATA, "usda", zname)) as z:
            doc = json.load(z.open(next(i for i in z.namelist() if i.endswith(".json"))))
        for food in next(v for v in doc.values() if isinstance(v, list)):
            stats["usda read"] += 1
            vals, atwater = {}, {}
            for fn in food.get("foodNutrients", []):
                nb = str((fn.get("nutrient") or {}).get("number", ""))
                amt = num(fn.get("amount"))
                if amt is None:
                    continue
                if nb in NUT:
                    vals[NUT[nb]] = amt
                elif nb in ("957", "958"):
                    atwater[nb] = amt
            vals.setdefault("calories", atwater.get("958", atwater.get("957")))
            if not plausible(vals.get("calories"), vals.get("protein"), vals.get("carbs"), vals.get("fat")):
                continue
            if kind == "sr_legacy" and stale_branded(food["description"]):
                stats["usda out-of-date brands dropped"] += 1
                continue
            portions = []
            for p in food.get("foodPortions", []):
                g = num(p.get("gramWeight"))
                label = (p.get("portionDescription") or " ".join(
                    str(x) for x in (p.get("amount") or "", p.get("modifier") or "") if x)).strip()
                if g and label and "Quantity not specified" not in label:
                    portions.append({"name": label, "grams": round(g, 1)})
            stats["usda kept"] += 1
            yield {
                "id": f"usda-{food['fdcId']}", "source": "usda", "tier": 3 if kind == "survey" else 2,
                "name": food["description"], "popularity": 0, "code": str(food["fdcId"]),
                **{k: round(v, 2) for k, v in vals.items() if v is not None},
                "portions": json.dumps(portions[:6]),
            }


# ---------------------------------------------------------------- Open Food Facts (tier 1)
def off(stats):
    path = os.path.join(DATA, "off", "products.csv.gz")
    best = {}  # same name and brand: keep the most scanned
    with gzip.open(path, "rt", encoding="utf-8", errors="replace", newline="") as fh:
        rows = csv.DictReader((l.replace("\0", "") for l in fh), delimiter="\t", quoting=csv.QUOTE_NONE)
        for row in rows:
            stats["off read"] += 1
            tags = [t.split(":", 1)[-1] for t in (row.get("countries_tags") or "").split(",") if t]
            ccs = sorted({COUNTRIES[t] for t in tags if t in COUNTRIES})
            in_region = bool(REGION.intersection(ccs))
            stores = (row.get("stores") or "").lower()
            via_chain = (not in_region and CHAIN_COUNTRIES.intersection(ccs)
                         and any(re.search(rf"\b{c}\b", stores) for c in CHAINS))
            if not (in_region or via_chain):
                continue
            code, name = (row.get("code") or "").strip(), tidy_name(row.get("product_name") or "")
            if not code or not name:
                continue
            if (num(row.get("last_modified_t")) or 0) < STALE_BEFORE:
                stats["off not edited for 6 years"] += 1
                continue
            kcal = num(row.get("energy-kcal_100g"))
            if kcal is None and num(row.get("energy-kj_100g")) is not None:
                kcal = num(row.get("energy-kj_100g")) / 4.184
            p, c, f = (num(row.get(k)) for k in ("proteins_100g", "carbohydrates_100g", "fat_100g"))
            if not plausible(kcal, p, c, f, num(row.get("alcohol_100g")) or 0):
                stats["off bad nutrition"] += 1
                continue
            brand = (row.get("brands") or "").split(",")[0].strip()
            scans = int(num(row.get("unique_scans_n")) or 0)
            key = (" ".join(name.lower().split()), brand.lower())
            if key in best and best[key]["popularity"] >= scans:
                stats["off duplicates merged"] += 1
                continue
            if key in best:
                stats["off duplicates merged"] += 1
            sodium = num(row.get("sodium_100g"))
            if sodium is None and num(row.get("salt_100g")) is not None:
                sodium = num(row.get("salt_100g")) / 2.5
            serving = num(row.get("serving_quantity"))
            categories = (row.get("categories_tags") or "").split(",")
            regional_share = len(REGION.intersection(ccs)) * 2 > len(ccs)
            best[key] = {
                "id": f"off-{code}", "source": "off", "tier": 1, "name": name, "brand": brand,
                "barcode": code, "code": code, "latin": [latin(name)] if latin(name) != name else [],
                # products from Lidl, dm... count as sold in the region (those chains are there)
                "countries": ccs if in_region else sorted(set(ccs) | REGION),
                "regional": regional_share or bool(via_chain), "popularity": min(scans, 2_000_000_000),
                **({"chain": True} if via_chain else {}),
                "calories": round(kcal, 1), "protein": p, "carbs": c, "fat": f,
                **({"fiber": v} if (v := num(row.get("fiber_100g"))) is not None and 0 <= v <= 100 else {}),
                **({"sugar": v} if (v := num(row.get("sugars_100g"))) is not None and 0 <= v <= 100 else {}),
                **({"sodium": round(sodium * 1000, 1)} if sodium is not None and 0 <= sodium <= 100 else {}),
                **({"serving_g": serving} if serving and 0 < serving <= 500 else {}),
                **({"drink": True} if is_drink(categories) else {}),
            }
    stats["off kept"] = len(best)
    stats["off kept via DE/AT shops"] = sum(1 for d in best.values() if d.get("chain"))
    yield from best.values()


if __name__ == "__main__":
    stats = collections.Counter()
    only_common = sys.argv[2:] == ["--common"]
    out = os.path.join(DATA, "common.jsonl" if only_common else "docs.jsonl")
    n = 0
    with open(out, "w") as fh:
        for source in ((common(),) if only_common else (common(), usda(stats), off(stats))):
            for doc in source:
                fh.write(json.dumps(doc, ensure_ascii=False) + "\n")
                n += 1
                stats[f"docs {doc['source']}"] += 1
    for k in sorted(stats):
        print(f"{k:32} {stats[k]:>10,}")
    print(f"{'total documents':32} {n:>10,}   ({os.path.getsize(out) / 1e6:.0f} MB)")
