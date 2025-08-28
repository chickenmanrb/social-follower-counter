import asyncio
import csv
import os
import re
import sys
import tempfile
from argparse import ArgumentParser
from typing import List, Dict, Tuple, Optional
from urllib.parse import urlparse, urlunparse, parse_qsl, urlencode

from playwright.async_api import async_playwright, TimeoutError as PWTimeout

# ----------------------------
# Networks config
# ----------------------------
NETWORKS = {
    "instagram": {
        "host": "instagram.com",
        "profile_re": re.compile(
            r"https?://(www\.)?instagram\.com/(?!accounts/|explore/|p/|reels/|stories/|directory/|about/|legal/|help/|developer/|press/|blog/|privacy/|api/|#/)[^/?#]+/?",
            re.IGNORECASE,
        ),
        "blocklist": ["/accounts/", "/share", "/sharer", "/login", "/oauth"],
    },
    "facebook": {
        "host": "facebook.com",
        # Accept /pages/Name/ID? variants and /Name
        "profile_re": re.compile(
            r"https?://(www\.)?facebook\.com/(?!share|sharer|dialog|login|plugins|events)(?:pages/[^/?#]+/\d+/?|[^/?#]+/?)(?:\?.*)?$",
            re.IGNORECASE,
        ),
        "blocklist": ["/share", "/sharer", "/dialog", "/login", "/plugins", "/events/"],
    },
    "tiktok": {
        "host": "tiktok.com",
        # Typically https://www.tiktok.com/@handle
        "profile_re": re.compile(
            r"https?://(www\.)?tiktok\.com/@[^/?#]+/?",
            re.IGNORECASE,
        ),
        "blocklist": ["/login", "/tag/", "/music/"],
    },
    "linkedin": {
        "host": "linkedin.com",
        # Prefer company pages: /company/<slug> ; allow /in/<person> if that's all we find
        "profile_re": re.compile(
            r"https?://(www\.)?linkedin\.com/(company/[^/?#]+|in/[^/?#]+)/?",
            re.IGNORECASE,
        ),
        "blocklist": ["/login", "/feed/"],
    },
}

# Followers text matcher (works for IG/FB/TikTok/LinkedIn)
FOLLOWERS_RE = re.compile(
    r"(?P<num>\d{1,3}(?:[.,]\d{3})+|\d+(?:[.,]\d+)?)(?:\s*)(?P<suf>[KkMmBb])?\s*(followers|Follower|Followers)",
    re.IGNORECASE,
)

LIKELY_SITE_COLS = ["website", "url", "site", "homepage", "domain", "root", "root_url"]

# ----------------------------
# Helpers
# ----------------------------
def normalize_site(raw: str) -> str:
    raw = (raw or "").strip()
    if not raw:
        return raw
    if not raw.startswith(("http://", "https://")):
        return f"https://{raw}"
    return raw

def strip_tracking_params(url: str) -> str:
    try:
        parts = urlparse(url)
        disallowed = {
            "utm_source","utm_medium","utm_campaign","utm_term","utm_content",
            "igshid","utm_id","fbclid","mc_cid","mc_eid"
        }
        q = [(k, v) for (k, v) in parse_qsl(parts.query, keep_blank_values=True) if k not in disallowed]
        return urlunparse((parts.scheme, parts.netloc, parts.path, parts.params, urlencode(q, doseq=True), parts.fragment))
    except Exception:
        return url

def best_social_link(raw_links: List[str], netkey: str) -> Optional[str]:
    cfg = NETWORKS[netkey]
    if not raw_links:
        return None
    cleaned = []
    seen = set()
    for href in raw_links:
        if not href:
            continue
        href = href.strip()
        if cfg["host"] not in href.lower():
            continue
        lower = href.lower()
        if any(b in lower for b in cfg["blocklist"]):
            continue
        href = strip_tracking_params(href)
        if href not in seen:
            seen.add(href)
            cleaned.append(href)
    if not cleaned:
        return None
    # Prefer profile-like URLs
    prof_like = [u for u in cleaned if cfg["profile_re"].match(u)]
    return prof_like[0] if prof_like else cleaned[0]

def parse_abbrev_number(num_str: str, suf: Optional[str]) -> Optional[int]:
    try:
        ns = num_str.replace(",", "").replace(" ", "")
        val = float(ns)
        mult = 1
        if suf:
            s = suf.lower()
            if s == "k": mult = 1_000
            elif s == "m": mult = 1_000_000
            elif s == "b": mult = 1_000_000_000
        return int(round(val * mult))
    except Exception:
        try:
            return int(ns.split(".")[0])
        except Exception:
            return None

# ----------------------------
# Playwright pieces
# ----------------------------
async def extract_followers_on_profile(context, url: str, timeout_ms: int = 20000) -> Tuple[Optional[str], Optional[int]]:
    """
    Try to read followers from:
      1) meta[property='og:description'] or meta[name='description']
      2) body innerText (first 20k chars)
    Returns (followers_display, followers_count)
    """
    page = await context.new_page()
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)

        # Try a light cookie banner accept; harmless if not present
        for sel in [
            'button:has-text("Accept")',
            'button:has-text("Allow all cookies")',
            'button:has-text("Only allow essential")',
            'button:has-text("Accept all")',
            'button[aria-label*="Accept"]',
        ]:
            try:
                btn = await page.wait_for_selector(sel, timeout=1200)
                if btn:
                    await btn.click()
                    break
            except PWTimeout:
                pass

        # 1) og:description / description
        meta_candidates = [
            ('meta[property="og:description"]', "content"),
            ('meta[name="description"]', "content"),
        ]
        texts = []
        for sel, attr in meta_candidates:
            try:
                v = await page.get_attribute(sel, attr)
                if v:
                    texts.append(v)
            except Exception:
                pass

        # 2) fallback: body text
        if not texts:
            try:
                await page.wait_for_load_state("networkidle", timeout=3500)
            except PWTimeout:
                pass
            try:
                body_text = await page.eval_on_selector("body", "b => (b && b.innerText) ? b.innerText.slice(0, 20000) : ''")
                if body_text:
                    texts.append(body_text)
            except Exception:
                pass

        for t in texts:
            m = FOLLOWERS_RE.search(t or "")
            if m:
                disp = m.group("num") + (m.group("suf") or "")
                count = parse_abbrev_number(m.group("num"), m.group("suf"))
                if count is not None:
                    return (disp, count)

        return (None, None)
    except Exception:
        return (None, None)
    finally:
        await page.close()

async def discover_social_link(context, site: str, netkey: str, timeout_ms: int = 20000) -> Tuple[str, Optional[str]]:
    """
    On a brand website, find a social link for 'netkey' (instagram/facebook/tiktok/linkedin).
    Returns (netkey, url_or_None)
    """
    page = await context.new_page()
    try:
        await page.goto(site, wait_until="domcontentloaded", timeout=timeout_ms)

        host = NETWORKS[netkey]["host"]
        sel = f"a[href*='{host}']"
        links = await page.eval_on_selector_all(sel, "els => els.map(e => e.href)")
        best = best_social_link(links, netkey)

        if not best:
            # Try after idle and include footer
            try:
                await page.wait_for_load_state("networkidle", timeout=4500)
            except PWTimeout:
                pass
            links2 = await page.eval_on_selector_all(
                f"footer a[href*='{host}'], a[href*='{host}']",
                "els => els.map(e => e.href)"
            )
            best = best_social_link(links2, netkey)

        return (netkey, best)
    except Exception:
        return (netkey, None)
    finally:
        await page.close()

# ----------------------------
# CSV helpers
# ----------------------------
def detect_site_col(fieldnames: List[str], override: Optional[str]) -> str:
    if override:
        if override not in fieldnames:
            raise ValueError(f"--site-col '{override}' not found in CSV columns: {fieldnames}")
        return override
    lower_map = {c.lower(): c for c in fieldnames}
    for cand in LIKELY_SITE_COLS:
        if cand in lower_map:
            return lower_map[cand]
    return fieldnames[0]

def ensure_columns(fieldnames: List[str]) -> List[str]:
    out = list(fieldnames)
    for net in NETWORKS.keys():
        for col in [f"{net}_url", f"{net}_followers_display", f"{net}_followers_count", f"status_{net}"]:
            if col not in out:
                out.append(col)
    return out

def row_has_network(row: Dict[str, str], net: str) -> bool:
    return bool(row.get(f"{net}_url"))

def row_has_network_followers(row: Dict[str, str], net: str) -> bool:
    return bool(row.get(f"{net}_followers_count"))

# ----------------------------
# Main process
# ----------------------------
async def process_csv(in_path: str, out_path: Optional[str], site_col: Optional[str], concurrency: int, headless: bool, force: bool, in_place: bool):
    # Read
    with open(in_path, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        orig_fields = reader.fieldnames or []
        if not orig_fields:
            raise ValueError("Input CSV appears to have no header row.")
        site_col_resolved = detect_site_col(orig_fields, site_col)
        rows = list(reader)

    fieldnames = ensure_columns(orig_fields)

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=headless)
        context = await browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36",
            viewport={"width": 1280, "height": 800},
            locale="en-US",
        )

        sem = asyncio.Semaphore(concurrency)

        async def handle_row(idx: int, row: Dict[str, str]):
            site_raw = row.get(site_col_resolved, "") or ""
            site = normalize_site(site_raw)
            if not site:
                for net in NETWORKS.keys():
                    row.setdefault(f"status_{net}", "no_site")
                return

            # For each network, find link (if not present), then followers (if not present)
            async with sem:
                # 1) Discover links (skips if already present unless --force)
                for net in NETWORKS.keys():
                    url_col = f"{net}_url"
                    if force or not row.get(url_col):
                        _, found = await discover_social_link(context, site, net)
                        if found:
                            row[url_col] = found
                            row[f"status_{net}"] = "found"
                        else:
                            row.setdefault(url_col, "")
                            row[f"status_{net}"] = row.get(f"status_{net}") or "not_found"

                # 2) Fetch followers for those with URLs (skip if already filled unless --force)
                for net in NETWORKS.keys():
                    url = row.get(f"{net}_url") or ""
                    if not url:
                        continue
                    if not force and row_has_network_followers(row, net):
                        continue
                    fdisp, fcount = await extract_followers_on_profile(context, url, timeout_ms=20000)
                    row[f"{net}_followers_display"] = fdisp or ""
                    row[f"{net}_followers_count"] = fcount if fcount is not None else ""
                    # if we had a URL but couldn't read followers, keep status as 'found'
                    if fcount is None and not fdisp:
                        row[f"status_{net}"] = row.get(f"status_{net}") or "found"

        await asyncio.gather(*(handle_row(i, r) for i, r in enumerate(rows)))

        await context.close()
        await browser.close()

    # Write target
    target_path = in_path if in_place and not out_path else (out_path or in_path)

    # Safe in-place write
    if target_path == in_path:
        fd, tmp = tempfile.mkstemp(prefix="socialupd_", suffix=".csv")
        os.close(fd)
        write_path = tmp
    else:
        write_path = target_path

    with open(write_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for r in rows:
            for c in fieldnames:
                r.setdefault(c, "")
            writer.writerow(r)

    if write_path != target_path:
        os.replace(write_path, target_path)

    print(f"Wrote: {target_path}")

def parse_args():
    ap = ArgumentParser(description="Update a CSV with Instagram, Facebook, TikTok, LinkedIn URLs + follower counts.")
    ap.add_argument("--in", dest="in_path", required=True, help="Input CSV path.")
    ap.add_argument("--out", dest="out_path", help="Output CSV path. If omitted with --in-place, overwrites input.")
    ap.add_argument("--in-place", action="store_true", help="Overwrite input CSV safely (temp swap).")
    ap.add_argument("--site-col", help="Column name for website/homepage URL (auto-detects if omitted).")
    ap.add_argument("--concurrency", type=int, default=4, help="Max concurrent tasks.")
    ap.add_argument("--headed", action="store_true", help="Show browser for debugging.")
    ap.add_argument("--force", action="store_true", help="Re-query even if fields exist.")
    return ap.parse_args()

if __name__ == "__main__":
    args = parse_args()
    if not os.path.exists(args.in_path):
        print(f"Input file not found: {args.in_path}", file=sys.stderr)
        sys.exit(1)
    if args.out_path and args.in_place:
        print("Use either --out or --in-place, not both.", file=sys.stderr)
        sys.exit(1)

    asyncio.run(process_csv(
        in_path=args.in_path,
        out_path=args.out_path,
        site_col=args.site_col,
        concurrency=args.concurrency,
        headless=not args.headed,
        force=args.force,
        in_place=args.in_place
    ))
