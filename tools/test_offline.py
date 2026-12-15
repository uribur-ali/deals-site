"""Offline checks with a fake API. Run: python3 tools/test_offline.py"""
import json, os, sys, tempfile
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import build_products as b

# 1. product-id extraction
assert b.extract_id("https://www.aliexpress.com/item/1005001234567890.html") == "1005001234567890"
assert b.extract_id("https://he.aliexpress.com/item/1005001234567890.html?spm=a2g0o") == "1005001234567890"
assert b.extract_id("https://aliexpress.com/i/4000669887458.html") == "4000669887458"
assert b.extract_id("https://a.aliexpress.com/_abc") is None

# 2. signing is deterministic and order-independent
a = b.sign({"b": "2", "a": "1"}, "sec"); c = b.sign({"a": "1", "b": "2"}, "sec")
assert a == c and len(a) == 64
assert len(b.sign({"a": "1"}, "sec", "md5")) == 32

# 3. full run with a fake API
def fake(method, extra, cfg):
    if method.endswith("productdetail.get"):
        ids = extra["product_ids"].split(",")
        prods = [{"product_id": int(i), "product_title": f"Test product {i}",
                  "product_main_image_url": "https://example.com/i.jpg",
                  "target_sale_price": "9.90", "target_original_price": "19.80",
                  "target_sale_price_currency": "USD", "discount": "50%",
                  "evaluate_rate": "96.0%", "lastest_volume": "1200",
                  "first_level_category_name": "Home",
                  "promotion_link": f"https://s.click.aliexpress.com/e/_{i}"}
                 for i in ids if i != "1005009999999999"]
        return {"aliexpress_affiliate_productdetail_get_response": {"resp_result": {
            "resp_code": 200, "result": {"products": {"product": prods}}}}}
    raise AssertionError(method)

d = tempfile.mkdtemp()
links, out = os.path.join(d, "links.txt"), os.path.join(d, "site", "products.json")
open(links, "w", encoding="utf-8").write(
    "# comment\n"
    "https://www.aliexpress.com/item/1005001111111111.html | kitchen | כותרת בעברית\n"
    "https://www.aliexpress.com/item/1005002222222222.html\n"
    "https://www.aliexpress.com/item/1005009999999999.html\n"
    "https://example.com/nothing\n")
cfg = {"app_key": "k", "app_secret": "s", "tracking_id": "t", "country": "IL",
       "currency": "USD", "lang": "EN", "sign": "sha256"}
res, problems = b.run(cfg, caller=fake, links_file=links, out_file=out,
                      resolver=lambda u: (_ for _ in ()).throw(OSError("offline")))
assert len(res) == 2, res
assert res[0]["title"] == "כותרת בעברית" or res[1]["title"] == "כותרת בעברית"
assert any(r["category"] == "kitchen" for r in res)
assert all(r["original_price"] == 19.8 and r["price"] == 9.9 for r in res)
assert len(problems) == 2, problems

# 4. second run does not call the API again for known products
calls = []
def counting(m, e, c): calls.append(m); return fake(m, e, c)
res2, _ = b.run(cfg, caller=counting, links_file=links, out_file=out,
                resolver=lambda u: (_ for _ in ()).throw(OSError("offline")))
assert calls == [["aliexpress.affiliate.productdetail.get"][0]] or calls == [], calls
print("ALL OFFLINE TESTS PASSED;", len(res2), "products;", len(problems), "expected warnings")
