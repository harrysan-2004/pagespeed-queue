"""Unit tests for psi_insights (synthetic Lighthouse data, no network). Run: python3 -m unittest discover tests -v"""
import unittest

import psi_insights as pi

PAGE = "https://x.com/p/"


def node(snippet, sel="img.a", rect=None):
    return {"type": "node", "snippet": snippet, "selector": sel,
            "boundingRect": rect or {"top": 10, "left": 5, "width": 56, "height": 70, "right": 61, "bottom": 80}}


def lr(**audits):
    return {"audits": {k: {"details": {"items": v}} for k, v in audits.items()}}


class Extract(unittest.TestCase):
    def test_delivery_tags(self):
        r = pi.extract(lr(**{"image-delivery-insight": [{
            "url": "https://x.com/badge.png", "totalBytes": 1092581, "wastedBytes": 1091924, "node": node('<img src="/badge.png">'),
            "subItems": {"items": [
                {"reason": "Using a modern image format (WebP, AVIF) or increasing the image compression could improve this image's download size", "wastedBytes": 830456},
                {"reason": "This image file is larger than it needs to be (1125x1398) for its displayed dimensions (56x70). Use responsive images to reduce the image download size.", "wastedBytes": 1089842}]}}]}), PAGE)
        im = r["images"][0]
        self.assertEqual(set(im["tags"]), {"too_big", "old_format"})
        self.assertEqual((im["natural_w"], im["natural_h"], im["shown_w"], im["shown_h"]), (1125, 1398, 56, 70))
        self.assertEqual(im["wasted"], 1091924)
        self.assertEqual(im["bytes"], 1092581)
        self.assertEqual(im["rect"]["top"], 10)

    def test_broken_from_network(self):
        r = pi.extract(lr(**{"network-requests": [
            {"url": "https://x.com/gone.jpg", "resourceType": "Image", "statusCode": 404, "transferSize": 300},
            {"url": "https://x.com/ok.jpg", "resourceType": "Image", "statusCode": 200, "transferSize": 9000},
            {"url": "https://x.com/app.js", "resourceType": "Script", "statusCode": 404}]}), PAGE)
        bad = [i for i in r["images"] if "broken" in i["tags"]]
        self.assertEqual([(i["image_url"], i["status"]) for i in bad], [("https://x.com/gone.jpg", 404)])
        self.assertFalse(any(i["image_url"].endswith("app.js") for i in r["images"]))

    def test_alt_from_snippet(self):
        r = pi.extract(lr(**{"image-alt": [{"node": node('<img src="/a.png" class="x">')}]}), PAGE)
        self.assertEqual(r["images"][0]["image_url"], "https://x.com/a.png")
        self.assertEqual(r["images"][0]["tags"], ["no_alt"])

    def test_lcp_checks(self):
        r = pi.extract(lr(**{
            "image-delivery-insight": [{"url": "https://x.com/hero.jpg", "totalBytes": 5, "wastedBytes": 0,
                                        "node": node('<img alt="Hero" src="/hero.jpg">', "img.hero")}],
            "lcp-discovery-insight": [
                {"type": "checklist", "items": {"eagerlyLoaded": {"value": False}, "requestDiscoverable": {"value": True},
                                                "priorityHinted": {"value": False}}},
                node('<img alt="Hero" src="/hero.jpg">', "img.hero")]}), PAGE)
        im = r["images"][0]
        self.assertTrue(im["is_lcp"])
        self.assertEqual(set(im["tags"]), {"lcp_lazy", "lcp_no_priority"})
        self.assertEqual(r["lcp"]["checks"], {"eagerlyLoaded": False, "requestDiscoverable": True, "priorityHinted": False})

    def test_missing_audits(self):
        self.assertEqual(pi.extract({"audits": {}}, PAGE), {"images": [], "weights": [], "lcp": None})
        self.assertEqual(pi.extract({}, PAGE), {"images": [], "weights": [], "lcp": None})

    def test_other_rendering_tags_and_weights(self):
        r = pi.extract(lr(**{
            "image-aspect-ratio": [{"url": "https://x.com/s.jpg", "node": node('<img src="/s.jpg">'), "displayedAspectRatio": "100 x 50", "actualAspectRatio": "100 x 100"}],
            "image-size-responsive": [{"url": "https://x.com/s.jpg", "node": node('<img src="/s.jpg">'), "displayedSize": "200 x 200", "actualSize": "100 x 100", "expectedSize": "400 x 400"}],
            "unsized-images": [{"url": "https://x.com/u.jpg", "node": node('<img src="/u.jpg">')}],
            "resource-summary": [{"resourceType": "image", "transferSize": 1000, "requestCount": 3},
                                 {"resourceType": "total", "transferSize": 5000, "requestCount": 9}]}), PAGE)
        tags = {i["image_url"]: set(i["tags"]) for i in r["images"]}
        self.assertEqual(tags["https://x.com/s.jpg"], {"stretched", "low_res"})
        self.assertEqual(tags["https://x.com/u.jpg"], {"unsized"})
        self.assertIn({"kind": "image", "bytes": 1000, "requests": 3}, r["weights"])

    def test_savings_of(self):
        self.assertEqual(pi.savings_of({"metricSavings": {"LCP": 300, "CLS": 0.2}}), (300, None))
        self.assertEqual(pi.savings_of({"details": {"items": [{"wastedBytes": 10}, {"wastedBytes": 5}]}}), (None, 15))
        self.assertEqual(pi.savings_of({"details": {"overallSavingsMs": 120, "overallSavingsBytes": 2048}}), (120, 2048))
        self.assertEqual(pi.savings_of({"metricSavings": {"LCP": 0}}), (None, None))


class Aggregate(unittest.TestCase):
    def issue(self, url, aid="render-blocking-insight", ms=100, by=None):
        return {"url": url, "device": "mobile", "audit_id": aid, "title": "Render blocking", "category": "performance",
                "savings_ms": ms, "savings_bytes": by}

    def test_rank_fixes_fix_once(self):
        sec = {f"https://x.com/blog/{i}": "/blog" for i in range(5)} | {"https://x.com/": "Main pages"}
        rows = [self.issue(f"https://x.com/blog/{i}") for i in range(4)] + [self.issue("https://x.com/")]
        f = pi.rank_fixes(rows, sec, {"/blog": 5, "Main pages": 1})[0]
        self.assertEqual((f["pages"], f["sections"], f["fix_once"]), (5, {"/blog": 4, "Main pages": 1}, ["/blog"]))
        self.assertEqual(f["savings_ms_total"], 500)
        rows = [self.issue(f"https://x.com/blog/{i}") for i in range(3)]
        self.assertEqual(pi.rank_fixes(rows, sec, {"/blog": 5})[0]["fix_once"], [])

    def test_rank_fixes_order(self):
        sec = {"https://x.com/a": "Main pages", "https://x.com/b": "Main pages"}
        rows = [self.issue("https://x.com/a", "small", 10), self.issue("https://x.com/a", "big", 900),
                self.issue("https://x.com/b", "small", 10)]
        self.assertEqual([f["audit_id"] for f in pi.rank_fixes(rows, sec, {"Main pages": 2})], ["big", "small"])

    def test_group_images_dedup(self):
        rows = [{"url": "https://x.com/a", "device": "mobile", "image_url": "https://x.com/i.png", "tags": "too_big",
                 "wasted": 500, "bytes": 900, "rect": None},
                {"url": "https://x.com/b", "device": "mobile", "image_url": "https://x.com/i.png", "tags": "unsized",
                 "wasted": 400, "bytes": 900, "rect": '{"top": 1}'},
                {"url": "https://x.com/b", "device": "mobile", "image_url": "https://x.com/gone.png", "tags": "broken",
                 "wasted": 0, "bytes": None, "rect": None}]
        g = pi.group_images(rows)
        self.assertEqual(g[0]["image_url"], "https://x.com/gone.png")  # broken first
        i = g[1]
        self.assertEqual((len(i["pages"]), set(i["tags"]), i["wasted"]), (2, {"too_big", "unsized"}, 500))
        self.assertEqual(i["shot"], {"url": "https://x.com/b", "device": "mobile", "rect": {"top": 1}})


class Csv(unittest.TestCase):
    L = {"mobile": {"lcp": (2500, 4000), "cls": (0.1, 0.25)}, "desktop": {"lcp": (1200, 2400), "cls": (0.1, 0.25)}}

    def test_rating(self):
        self.assertEqual(pi.rating("lcp", 2600, "mobile", self.L), "needs work")
        self.assertEqual(pi.rating("lcp", 2600, "desktop", self.L), "poor")
        self.assertEqual(pi.rating("performance", 95, "mobile", self.L), "good")
        self.assertEqual(pi.rating("performance", 49, "mobile", self.L), "poor")
        self.assertEqual(pi.rating("lcp", None, "mobile", self.L), "")

    def test_roundv(self):
        self.assertEqual(pi.roundv("cls", 0.00041), 0.0)
        self.assertEqual(pi.roundv("cls", 0.12345), 0.123)
        self.assertEqual(pi.roundv("lcp_ms", 1351.0268), 1351)
        self.assertEqual(pi.roundv("performance", 79.0), 79)
        self.assertIsNone(pi.roundv("lcp_ms", None))



class ScreenshotTests(unittest.TestCase):
    def test_strip_screenshots(self):
        lr = {"fullPageScreenshot": {"screenshot": {"data": "data:image/webp;base64,AAAA"}, "nodes": {}},
              "audits": {"final-screenshot": {"id": "final-screenshot", "details": {"data": "data:image/jpeg;base64,BB"}},
                         "screenshot-thumbnails": {"id": "screenshot-thumbnails", "details": {"items": [{"data": "x"}]}},
                         "image-delivery-insight": {"details": {"items": [{"url": "a.png", "wastedBytes": 5}]}}},
              "categories": {"performance": {"score": 0.9}}}
        out = pi.strip_screenshots(lr)
        self.assertNotIn("fullPageScreenshot", out)
        self.assertNotIn("details", out["audits"]["final-screenshot"])
        self.assertNotIn("details", out["audits"]["screenshot-thumbnails"])
        self.assertEqual(out["audits"]["image-delivery-insight"], lr["audits"]["image-delivery-insight"])
        self.assertEqual(out["categories"], lr["categories"])
        self.assertIn("fullPageScreenshot", lr)  # the original is left alone
        self.assertIn("details", lr["audits"]["final-screenshot"])
        self.assertFalse(pi.has_screenshots(out))
        self.assertTrue(pi.has_screenshots(lr))

if __name__ == "__main__":
    unittest.main()
