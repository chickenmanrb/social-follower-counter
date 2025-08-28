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
# Heuristics & Regex
# ----------------------------
PROFILE_CANDIDATE_RE = re.compile(
    r"https?://(www\.)?instagram\.com/(?!accounts/|explore/|p/|reels/|stories/|directory/|about/|legal/|help/|developer/|press/|blog/|privacy/|api/|#/)"
    r"[^/?#]+/?",
    re.IGNORECASE,
)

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
        disallowed = {"utm_source","utm_medium","utm_campaign","utm_term","utm_content","igshid","utm_id","fbclid","mc_cid","mc_eid"}
        q = [(k, v) for (k, v) in parse_qsl(parts.query, keep_blank_values=True) if k not in disallowed]
        return urlunparse((parts.scheme, parts.netloc, parts.path, parts.params, urlencode(q, doseq=True), parts.fragment))
    except Exception:
        return url

def best_instagram_link(links: List[str]) -> Optional[str]:
    if not links:
        return None
    cleaned = []
    seen = set()
    for href in links:
        if not href:
            continue
        href = href.strip()
        if "instagram.com" not in href.lower():
            continue
        lower = href.lower()
        if any(x in lower for x in ["/accounts/", "/share", "/sharer", "/login", "/oauth"]):
            continue
        href = strip_tracking_params(href)
        if href not in seen:
            seen.add(href)
            cleaned.append(href)
    if not cleaned: 
        return None
    profile_like = [u for u in cleaned if PROFILE_CANDIDATE_RE.match(u)]
    return (profile_like[0] if profile_like else cleaned[0])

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
# Playwright workers
# ----------------------------
async def fetch_instagram_followers(context, ig_url: str, timeout_ms: int = 20000) -> Tuple[Optional[str], Optional[int]]:
    """Return (followers_display, followers_count)."""
    page = await context.new_page()
    try:
        await page.goto(ig_url, wait_until="domcontentloaded", timeout=timeout_ms)

        # Try to accept cookie prompts lightly
        for sel in [
            'button:has-text("Accept")',
            'button:has-text("Allow all cookies")',
            'button:has-text("Only allow essential")',
        ]:
            try:
                btn = await page.wait_for_selector(sel, timeout=1500)
                if btn:
                    await btn.click()
                    break
            except PWTimeout:
                pass

        # 1) Fast path: og:description
        try:
            og_desc = await page.get_attribute('meta[property="og:description"]', "content")
        except Exception:
            og_desc = None

        candidate_texts = []
        if og_desc:
            candidate_texts.append(og_desc)

        # 2) Fallback: scan body text
        if not candidate_texts:
            try:
                await page.wait_for_load_state("networkidle", timeout=4000)
            except PWTimeout:
                pass
            try:
                body_text = await page.eval_on_selector("body", "b => b.innerText.slice(0, 20000)")
                if body_text:
                    candidate_texts.append(body_text)
            except Exception:
                pass

        for text in candidate_texts:
            m = FOLLOWERS_RE.search(text or "")
            if m:
                display = m.group("num") + (m.group("suf") or "")
                count = parse_abbrev_number(m.group("num"), m.group("suf"))
                if count is not None:
                    return (display, count)

        return (None, None)
    except Exception:
        return (None, None)
    finally:
        await page.close()

async def find_instagram_and_followers(context, site: str, timeout_ms: int = 20000) -> Tuple[str, str, Optional[str], Optional[int]]:
    """
    Returns (site, instagram_url, followers_display, followers_count)
    """
    page = await context.new_page()
    try:
        await page.goto(site, wait_until="domcontentloaded", timeout=timeout_ms)

        links = await page.eval_on_selector_all("a[href*='instagram.com']", "els => els.map(e => e.href)")
        ig = best_instagram_link(links)

        if not ig:
            try:
                await page.wait_for_load_state("networkidle", timeout=5000)
            except PWTimeout:
                pass
            links = await page.eval_on_selector_all(
                "footer a[href*='instagram.com'], a[href*='instagram.com']",
                "els => els.map(e => e.href)"
            )
            ig = best_instagram_link(links)

        if not ig:
            return (site, "", None, None)

        # Visit IG to pull followers
        fdisp, fcount = await fetch_instagram_followers(context, ig, timeout_ms=20000)
        return (site, ig, fdisp, fcount)
    except Exception:
        return (site, "", None, None)
    finally:
        await page.close()

# ----------------------------
# CSV I/O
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
    # Fallback: first column
    return fieldnames[0]

ADDED_COLS = ["instagram_url", "followers_display", "followers_count", "status"]

def ensure_columns(fieldnames: List[str]) -> List[str]:
    # Keep original order; append missing added columns at the end
    out = list(fieldnames)
    for c in ADDED_COLS:
        if c not in out:
            out.append(c)
    return out

def row_is_complete(row: Dict[str, str]) -> bool:
    return bool(row.get("instagram_url")) and (row.get("followers_count") not in (None, "", "0"))

# ----------------------------
# Main
# ----------------------------
async def process_csv(in_path: str, out_path: Optional[str], site_col: Optional[str], concurrency: int, headless: bool, force: bool, in_place: bool):
    # Read all rows
    with open(in_path, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        orig_fields = reader.fieldnames or []
        if not orig_fields:
            raise ValueError("Input CSV appears to have no header row.")
        site_col_resolved = detect_site_col(orig_fields, site_col)
        rows = list(reader)

    fieldnames = ensure_columns(orig_fields)

    # Prepare Playwright
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=headless)
        context = await browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36",
            viewport={"width": 1280, "height": 800},
            locale="en-US",
        )

        sem = asyncio.Semaphore(concurrency)

        async def handle_row(idx: int, row: Dict[str, str]):
            # Skip completed unless forcing
            if not force and row_is_complete(row):
                return

            site_raw = row.get(site_col_resolved, "") or ""
            site = normalize_site(site_raw)
            if not site:
                row["status"] = row.get("status") or "no_site"
                return

            async with sem:
                site_, ig, fdisp, fcount = await find_instagram_and_followers(context, site)
                row["instagram_url"]   = ig or ""
                row["followers_display"] = fdisp or ""
                row["followers_count"] = fcount if fcount is not None else ""
                row["status"] = "found" if ig else "not_found"

        await asyncio.gather(*(handle_row(i, r) for i, r in enumerate(rows)))

        await context.close()
        await browser.close()

    # Decide write target
    target_path = in_path if in_place and not out_path else (out_path or in_path)

    # If truly in-place, write to temp then replace
    if target_path == in_path:
        fd, tmp = tempfile.mkstemp(prefix="igupd_", suffix=".csv")
        os.close(fd)
        write_path = tmp
    else:
        write_path = target_path

    # Write CSV preserving order + added columns
    with open(write_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for r in rows:
            # ensure missing keys exist
            for c in fieldnames:
                r.setdefault(c, "")
            writer.writerow(r)

    if write_path != target_path:
        os.replace(write_path, target_path)

    print(f"Wrote: {target_path}")

def parse_args():
    ap = ArgumentParser(description="Update an existing CSV by adding Instagram URL and follower counts.")
    ap.add_argument("--in", dest="in_path", required=True, help="Input CSV path.")
    ap.add_argument("--out", dest="out_path", help="Output CSV path. If omitted with --in-place, overwrites the input.")
    ap.add_argument("--in-place", action="store_true", help="Overwrite the input CSV safely (temp file swap).")
    ap.add_argument("--site-col", help="Name of the column containing the website/homepage URL. Auto-detect if not provided.")
    ap.add_argument("--concurrency", type=int, default=4, help="Max concurrent browser tasks.")
    ap.add_argument("--headed", action="store_true", help="Show the browser (useful for debugging).")
    ap.add_argument("--force", action="store_true", help="Re-query rows that already have instagram_url & followers_count.")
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
