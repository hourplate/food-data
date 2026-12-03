# Hourplate food data

Builds the food search index behind [Hourplate](https://hourplate.app)'s food search and
refreshes it every week.

| Tier | Source | What |
|---|---|---|
| 0 | Hourplate's common foods | Everyday foods with plain names and real portions, published by the app |
| 1 | [Open Food Facts](https://world.openfoodfacts.org) | Packaged products sold in Serbia, Croatia, Bosnia and Herzegovina, Slovenia, Montenegro and North Macedonia, plus German and Austrian products sold through Lidl, dm, Kaufland, Spar and similar chains |
| 2 | [USDA FoodData Central](https://fdc.nal.usda.gov) | Foundation and SR Legacy plain foods (SR Legacy brand entries frozen in 2018 are left out) |
| 3 | USDA FoodData Central | FNDDS dishes |

Open Food Facts products are dropped when the nutrition values are missing or impossible, or
when the product hasn't been edited for six years. Products with the same name and brand are
merged, keeping the most scanned one.

## How it runs

`.github/workflows/refresh.yml` runs every Monday (and by hand from the Actions tab):

1. downloads the sources,
2. `build.py` filters them into one JSON line per food,
3. `upload.py` fills a new Typesense collection, checks it, then points the `foods` alias at it
   and deletes the old one, so the app never searches a half-filled index.

Needs two repository secrets: `TYPESENSE_HOST` and `TYPESENSE_ADMIN_KEY`.
The app uses a separate search-only key (`upload.py --make-search-key`).

## Licenses

- Open Food Facts data: [Open Database License (ODbL)](https://opendatacommons.org/licenses/odbl/1-0/),
  © Open Food Facts contributors. The index built from it is shared under the same license.
- USDA FoodData Central: public domain (CC0).
- Code in this repository: MIT.
