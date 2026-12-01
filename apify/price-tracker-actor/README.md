# Price Tracker — Best Price Comparison & Monitoring

Check product prices, compare offers across retailers, and build affiliate links — in one batch run, priced per successful result. Built for competitor price monitoring: schedule it, export the dataset, and watch prices move.

Most price Actors sell you raw per-retailer product records and leave the matching to you. This one does the comparison work: it normalizes offers to a single product identity (UPC/GTIN first, then brand + part number, then title), ranks them by delivered total, and names a **best offer only when the match is high-confidence, in stock, and the delivered total is known**. When the evidence is weaker, it says so (`best_found_total_unverified`) or abstains (`no_confident_match`) and returns the ranked list without a fake winner.

## What you can do

| Mode | What it does | Price |
| --- | --- | --- |
| `check_price` | Reads one product page and returns its current price, currency, title, and availability | $0.004 per successful check |
| `best_price` | Compares a product (by query, product URL, or UPC) across retailers; returns ranked offers with shipping, totals, and match confidence | $0.025 per comparison |
| `affiliate_link` | Applies your affiliate tag to a product URL (Amazon `tag` parameter or a custom parameter) | $0.005 per link |

**You pay only for successful results.** Items that error (no price found, invalid input, backend failure) or are skipped are never charged. Prices above are list prices; your Apify plan tier discount applies on top. Apify's standard run compute also applies.

Worked examples:

- Monitor 100 competitor product pages daily: 100 × $0.004 = **$0.40/day** at list price.
- Compare 200 products across retailers weekly: 200 × $0.025 = **$5.00/week**.
- Tag 1,000 affiliate links: 1,000 × $0.005 = **$5.00**.

## Input

One run takes up to **100 items**. Each item picks a mode and fills that mode's fields:

```json
{
  "items": [
    { "mode": "best_price", "query": "Sony WH-1000XM5 wireless headphones", "maxResults": 10 },
    { "mode": "best_price", "upc": "012345678905", "condition": "new" },
    { "mode": "check_price", "url": "https://www.bestbuy.com/site/example-product" },
    { "mode": "affiliate_link", "url": "https://www.amazon.com/dp/B0EXAMPLE", "tag": "mytag-20" }
  ]
}
```

- `best_price` needs at least one of `query`, `url`, or `upc`. A UPC is the most precise identity; include model numbers and sizes in queries for tight matching. `condition` (`new` / `used` / `refurbished` / `any`) keeps offer buckets separate — used offers are never silently mixed into a new-price ranking.
- `check_price` reads the page you give it (Open Graph, JSON-LD, and common price selectors). It does not search other stores.
- `affiliate_link` needs `url` and your `tag`. `program` defaults to `amazon`; any other value is used as a custom query-parameter name.

## Output

One dataset row per item, matched to your input by `item_index`:

```json
{
  "item_index": 0,
  "mode": "best_price",
  "status": "ok",
  "checked_at": "2026-12-01T19:00:00Z",
  "charged_event": "best-price-comparison",
  "product": "Sony WH-1000XM5 Wireless Noise Cancelling Headphones",
  "verdict": "best_offer",
  "best_retailer": "Best Buy",
  "best_price": 249.99,
  "best_currency": "USD",
  "best_shipping": 0.0,
  "best_total_if_known": 249.99,
  "best_availability": "in_stock",
  "best_url": "https://www.bestbuy.com/site/...",
  "offers": [ { "retailer": "Best Buy", "price": 249.99, "match_confidence": 0.97, "...": "..." } ],
  "notes": []
}
```

- `status` is `ok`, `error` (with `error_code` / `error_message`), or `skipped` (per-run cap or your run's charge budget reached — set a max total charge per run in the run options and the Actor stops cleanly instead of overspending).
- `charged_event` names the event you were charged for, or `null` when the row was free.
- The **Offers (unwound)** dataset view expands comparisons to one row per retailer offer for spreadsheet work.

## Use cases

- **Competitor price monitoring** — schedule daily `check_price` runs over competitor product pages; diff the dataset exports to catch price moves.
- **Dropshipping & resale sourcing** — run `best_price` by UPC over your catalog to find the cheapest in-stock source per product.
- **Affiliate operations** — pair `best_price` winners with `affiliate_link` to publish tagged links to the cheapest offer.
- **Price-history datasets** — scheduled runs accumulate timestamped rows (`checked_at`) you can chart over time.

## How matching works (and its limits)

Offers come from official retailer APIs and direct product pages, normalized to one product identity. Variants are different products: storage size, pack count, and model year must agree, or the offer is demoted and labeled `variant_mismatch`. Shipping is `null` when unknown — never silently treated as free — and a best offer is named only when the delivered total is known. Sources are US-market; non-US runs return USD offers with a note. Amazon offers are not directly sourced (its product API is gated); use `affiliate_link` for Amazon URLs. Some retailer pages block automated reads or hide prices behind interaction; those items return an uncharged error row rather than a guessed price.

## Support

Questions or a retailer you'd like covered: https://ioconnex.dev/support

Price Tracker is built and operated by IOConnex. The same engine is available as an MCP server and REST API for agent workflows — see https://ioconnex.dev.
