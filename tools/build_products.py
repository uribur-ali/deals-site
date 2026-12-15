#!/usr/bin/env python3
"""
Reads links.txt, asks the AliExpress Affiliate API for product details and an
affiliate tracking link, and writes site/products.json.

Needs three secrets as environment variables (never put them in the repo):
  AE_APP_KEY, AE_APP_SECRET, AE_TRACKING_ID

links.txt format, one product per line (lines starting with # are ignored):
  https://www.aliexpress.com/item/1005001234567890.html
  https://a.aliexpress.com/_abc123 | kitchen | Hebrew title I want shown
Only the link is required. Category and Hebrew title are optional.

Already-known products are not fetched again (saves API calls).
Use --refresh to update prices for everything.

Standard library only, so it runs anywhere with Python 3.9+.
"""
import argparse
import hashlib
import hmac
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

API_URL = "https://api-sg.aliexpress.com/sync"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LINKS_FILE = os.path.join(ROOT, "links.txt")
OUT_FILE = os.path.join(ROOT, "site", "products.json")

ID_PATTERNS = [
    re.compile(r"/item/(?:[^/?#]*?/)?(\d{8,})\.html"),
    re.compile(r"/i/(\d{8,})\.html"),
    re.compile(r"[?&](?:productId|productIds|itemId)=(\d{8,})"),
    re.compile(r"/(\d{12,})\.html"),
]


# ---------- signing ----------
def sign(params, secret, method="sha256"):
    """sha256 = HMAC-SHA256 (current Open Platform). md5 = legacy scheme."""
    base = "".join(f"{k}{params[k]}" for k in sorted(params))
    if method == "md5":
        return hashlib.md5((secret + base + secret).encode("utf-8")).hexdigest().upper()
    return hmac.new(secret.encode("utf-8"), base.encode("utf-8"), hashlib.sha256).hexdigest().upper()


def call_api(method_name, extra, cfg):
    params = {
        "app_key": cfg["app_key"],
        "method": method_name,
        "sign_method": cfg["sign"],
        "format": "json",
        "v": "2.0",
    }
    if cfg["sign"] == "md5":
        # legacy scheme expects China time, "YYYY-MM-DD HH:MM:SS"
        params["timestamp"] = datetime.now(timezone.utc).astimezone(
            timezone(timedelta(hours=8))
        ).strftime("%Y-%m-%d %H:%M:%S")
    else:
        params["timestamp"] = str(int(time.time() * 1000))
    params.update(extra)
    params["sign"] = sign({k: v for k, v in params.items() if k != "sign"}, cfg["app_secret"], cfg["sign"])
    data = urllib.parse.urlencode(params).encode("utf-8")
    req = urllib.request.Request(API_URL, data=data, headers={"Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode("utf-8"))


# ---------- helpers ----------
def extract_id(url):
    for p in ID_PATTERNS:
        m = p.search(url)
        if m:
            return m.group(1)
    return None


def resolve_short_link(url):
    """a.aliexpress.com/_xxx and s.click links redirect to the real product page."""
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return r.geturl()


def parse_links(path):
    items = []
    with open(path, encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            parts = [p.strip() for p in line.split("|")]
            items.append({
                "url": parts[0],
                "category": parts[1] if len(parts) > 1 and parts[1] else "",
                "title_he": parts[2] if len(parts) > 2 and parts[2] else "",
            })
    return items


def dig(d, *keys):
    for k in keys:
        if not isinstance(d, dict):
            return None
        d = d.get(k)
    return d


def fetch_details(ids, cfg, caller=call_api):
    resp = caller("aliexpress.affiliate.productdetail.get", {
        "product_ids": ",".join(ids),
        "target_currency": cfg["currency"],
        "target_language": cfg["lang"],
        "tracking_id": cfg["tracking_id"],
        "country": cfg["country"],
    }, cfg)
    r = dig(resp, "aliexpress_affiliate_productdetail_get_response", "resp_result")
    if not r or str(r.get("resp_code")) != "200":
        raise RuntimeError(f"productdetail.get failed: {json.dumps(resp, ensure_ascii=False)[:300]}")
    products = dig(r, "result", "products", "product") or []
    return {str(p["product_id"]): p for p in products}


def fetch_link(url, cfg, caller=call_api):
    resp = caller("aliexpress.affiliate.link.generate", {
        "promotion_link_type": "0",
        "source_values": url,
        "tracking_id": cfg["tracking_id"],
    }, cfg)
    links = dig(resp, "aliexpress_affiliate_link_generate_response", "resp_result", "result",
                "promotion_links", "promotion_link") or []
    return links[0]["promotion_link"] if links else None


def to_number(v):
    try:
        return float(str(v).replace(",", ""))
    except (TypeError, ValueError):
        return None


def build_record(p, item, link):
    price = to_number(p.get("target_sale_price"))
    orig = to_number(p.get("target_original_price"))
    return {
        "id": str(p["product_id"]),
        "title": item["title_he"] or p.get("product_title", ""),
        "title_orig": p.get("product_title", ""),
        "image": p.get("product_main_image_url", ""),
        "price": price,
        "original_price": orig if orig and price and orig > price else None,
        "currency": p.get("target_sale_price_currency", ""),
        "discount": p.get("discount", ""),
        "rating": p.get("evaluate_rate", ""),
        "orders": p.get("lastest_volume", ""),
        "category": item["category"] or p.get("first_level_category_name", "") or "",
        "url": link,
        "added": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
    }


def load_existing(path):
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    return []


def run(cfg, refresh=False, caller=call_api, links_file=LINKS_FILE, out_file=OUT_FILE, resolver=resolve_short_link):
    existing = load_existing(out_file)
    by_id = {p["id"]: p for p in existing}
    items = parse_links(links_file)
    todo, problems = [], []

    for it in items:
        url = it["url"]
        pid = extract_id(url)
        if not pid:
            try:
                pid = extract_id(resolver(url))
            except Exception as e:  # noqa: BLE001
                problems.append(f"{url}: could not open link ({e})")
                continue
        if not pid:
            problems.append(f"{url}: no product id found")
            continue
        it["id"] = pid
        if pid in by_id and not refresh:
            # keep manual edits to category/title from links.txt in sync
            if it["category"]:
                by_id[pid]["category"] = it["category"]
            if it["title_he"]:
                by_id[pid]["title"] = it["title_he"]
            continue
        todo.append(it)

    # productdetail.get takes up to 20 ids per call
    for i in range(0, len(todo), 20):
        batch = todo[i:i + 20]
        try:
            details = fetch_details([b["id"] for b in batch], cfg, caller)
        except Exception as e:  # noqa: BLE001
            problems.append(f"batch {i // 20 + 1}: {e}")
            continue
        for it in batch:
            p = details.get(it["id"])
            if not p:
                problems.append(f"{it['url']}: not returned by API (not in the affiliate program?)")
                continue
            link = p.get("promotion_link")
            if not link:
                try:
                    link = fetch_link(f"https://www.aliexpress.com/item/{it['id']}.html", cfg, caller)
                except Exception as e:  # noqa: BLE001
                    problems.append(f"{it['url']}: link.generate failed ({e})")
                    continue
            if not link:
                problems.append(f"{it['url']}: no affiliate link (product may not pay commission)")
                continue
            rec = build_record(p, it, link)
            old = by_id.get(rec["id"])
            if old:
                rec["added"] = old.get("added", rec["added"])
            by_id[rec["id"]] = rec
        time.sleep(0.3)

    # keep only products still listed in links.txt, newest first
    wanted = [it.get("id") for it in items if it.get("id")]
    result = [by_id[i] for i in reversed(wanted) if i in by_id]  # later lines first on the same day
    result.sort(key=lambda r: r.get("added", ""), reverse=True)

    os.makedirs(os.path.dirname(out_file), exist_ok=True)
    tmp = out_file + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    os.replace(tmp, out_file)
    return result, problems


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--refresh", action="store_true", help="re-fetch every product (update prices)")
    args = ap.parse_args()

    cfg = {
        "app_key": os.environ.get("AE_APP_KEY", ""),
        "app_secret": os.environ.get("AE_APP_SECRET", ""),
        "tracking_id": os.environ.get("AE_TRACKING_ID", ""),
        "country": os.environ.get("AE_COUNTRY", "IL"),
        "currency": os.environ.get("AE_CURRENCY", "USD"),
        "lang": os.environ.get("AE_LANG", "EN"),
        "sign": os.environ.get("AE_SIGN", "sha256"),
    }
    missing = [k for k in ("app_key", "app_secret", "tracking_id") if not cfg[k]]
    if missing:
        sys.exit("Missing environment variables: " + ", ".join("AE_" + m.upper() for m in missing))

    result, problems = run(cfg, refresh=args.refresh)
    print(f"{len(result)} products written to {OUT_FILE}")
    for p in problems:
        print("WARNING:", p)


if __name__ == "__main__":
    main()
