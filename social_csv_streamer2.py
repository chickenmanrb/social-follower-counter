import asyncio
import csv
import os
import re
import sys
import tempfile
import time
from argparse import ArgumentParser
from datetime import datetime
from typing import List, Dict, Tuple, Optional
from urllib.parse import urlparse, urlunparse, parse_qsl, urlencode

from playwright.async_api import async_playwright, TimeoutError as PWTimeout

# ----------------------------
# Logging
# ----------------------------
def log(msg: str, *, quiet: bool = False):
    if quiet:
        return
    ts = datetime.now().strftime("%H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)

# ----------------------------
# Networks config
# ----------------------------
NETWORKS = {
    "instagram": {
        "hosts": ["instagram.com"],
        "profile_re": re.compile(
            r"https?://(www\.)?instagram\.com/(?!accounts/|explore/|p/|reels/|stories/|directory/|about/|legal/|help/|developer/|press/|blog/|privacy/|api/|#/)\[^/?#\]+/?",
            re.IGNORECASE,
        ),
        "blocklist": ["/accounts/", "/share", "/sharer", "/login", "/oauth"],
        "metric": "followers",
    },
    "facebook": {
        "hosts": ["facebook.com"],
        "profile_re": re.compile(
            r"https?://(www\.)?facebook\.com/(?!share|sharer|dialog|login|plugins|events)(?:pages/\[^/?#\]+/\d+/?|\[^/?#\]+/?)(?:\?.*)?$",
            re.IGNORECASE,
        ),
        "blocklist": ["/share", "/sharer", "/dialog", "/login", "/plugins", "/events/"],
        "metric": "followers",
    },
    "tiktok": {
        "hosts": ["tiktok.com"],
        "profile_re": re.compile(r"https?://(www\.)?tiktok\.com/@\[^/?#\]+/?", re.IGNORECASE),
        "blocklist": ["/login", "/tag/", "/music/"],
        "metric": "followers",
    },
    "linkedin": {
        "hosts": ["linkedin.com"],
        "profile_re": re.compile(
            r"https?://(www\.)?linkedin\.com/(company/\[^/?#\]+|in/\[^/?#\]+)/?",
            re.IGNORECASE,
        ),
        "blocklist": ["/login", "/feed/"],
        "metric": "followers",
    },
    "twitter": {
        "hosts": ["x.com", "twitter.com"],
        "profile_re": re.compile(
            r"https?://(www\.)?(x\.com|twitter\.com)/\[^/?#\]+/?",
            re.IGNORECASE,
        ),
        "blocklist": ["/login", "/share", "/i/", "/intent/"],
        "metric": "followers",
    },
    "youtube": {
        "hosts": ["youtube.com"],
        "profile_re": re.compile(
            r"https?://(www\.)?youtube\.com/(?:@\[^/?#\]+|channel/[A-Za-z0-9_\-]+|c/\[^/?#\]+)/?",
            re.IGNORECASE,
        ),
        "blocklist": ["/watch", "/embed", "/shorts", "/playlist", "/results", "/feeds/"],
        "metric": "subscribers",
    },
}

FOLLOWERS_RE = re.compile(
    r"(?P<num>\d{1,3}(?:[.,]\d{3})+|\d+(?:[.,]\d+)?)(?:\s*)(?P<suf>[KkMmBb])?\s*(followers|Follower|Followers)",
    re.IGNORECASE,
)
SUBSCRIBERS_RE = re.compile(
    r"(?P<num>\d{1,3}(?:[.,]\d{3})+|\d+(?:[.,]\d+)?)(?:\s*)(?P<suf>[KkMmBb])?\s*(subscribers|Subscriber|Subscribers)",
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
    cleaned, seen = [], set()
    host_tokens = tuple(h.lower() for h in cfg["hosts"])
    for href in raw_links:
        if not href:
            continue
        href = href.strip()
        if not href.lower().startswith(("http://", "https://")):
            continue
        if not any(h in href.lower() for h in host_tokens):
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

def metric_cols(net: str) -> Tuple[str, str]:
    metric = NETWORKS[net]["metric"]  # 'followers' or 'subscribers'
    return (f"{net}_{metric}_display", f"{net}_{metric}_count")

def ensure_columns(fieldnames: List[str]) -> List[str]:
    out = list(fieldnames)
    for net in NETWORKS.keys():
        disp_col, cnt_col = metric_cols(net)
        for col in [f"{net}_url", disp_col, cnt_col, f"status_{net}"]:
            if col not in out:
                out.append(col)
    return out

# ----------------------------
# Playwright ops
# ----------------------------
async def extract_metric_on_profile(context, url: str, netkey: str, timeout_ms: int, quiet: bool, idx: int) -> Tuple[Optional[str], Optional[int]]:
    want_subs = NETWORKS[netkey]["metric"] == "subscribers"
    page = await context.new_page()
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)

        # Light cookie banners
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

        texts = []
        for sel, attr in [('meta[property="og:description"]', "content"),
                          ('meta[name="description"]', "content")]:
            try:
                v = await page.get_attribute(sel, attr)
                if v:
                    texts.append(v)
            except Exception:
                pass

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

        rx = SUBSCRIBERS_RE if want_subs else FOLLOWERS_RE
        for t in texts:
            m = rx.search(t or "")
            if m:
                disp = m.group("num") + (m.group("suf") or "")
                cnt = parse_abbrev_number(m.group("num"), m.group("suf"))
                return (disp, cnt)
        return (None, None)
    except Exception as e:
        log(f"[Row {idx}]   ! {netkey} metric parse error: {e}", quiet=quiet)
        return (None, None)
    finally:
        await page.close()

async def discover_social_link(context, site: str, netkey: str, timeout_ms: int, quiet: bool, idx: int) -> Optional[str]:
    page = await context.new_page()
    try:
        await page.goto(site, wait_until="domcontentloaded", timeout=timeout_ms)

        links_all = []
        for host in NETWORKS[netkey]["hosts"]:
            anchors = await page.eval_on_selector_all(f"a[href*='{host}']", "els => els.map(e => e.href)")
            links_all.extend(anchors)

        best = best_social_link(links_all, netkey)
        if not best:
            try:
                await page.wait_for_load_state("networkidle", timeout=4500)
            except PWTimeout:
                pass
            links2 = []
            for host in NETWORKS[netkey]["hosts"]:
                anchors2 = await page.eval_on_selector_all(
                    f"footer a[href*='{host}'], a[href*='{host}']",
                    "els => els.map(e => e.href)"
                )
                links2.extend(anchors2)
            best = best_social_link(links2, netkey)
        return best
    except Exception as e:
        log(f"[Row {idx}]   ! {netkey} discovery error: {e}", quiet=quiet)
        return None
    finally:
        await page.close()

# ----------------------------
# Streaming pipeline
# ----------------------------
async def process_row(context, row: Dict[str, str], site_col: str, force: bool, idx: int, quiet: bool) -> Dict[str, str]:
    row = dict(row)
    site = normalize_site(row.get(site_col, "") or "")
    if not site:
        for net in NETWORKS.keys():
            row.setdefault(f"status_{net}", "no_site")
        log(f"[Row {idx}] No site URL; skipping.", quiet=quiet)
        return row

    log(f"[Row {idx}] Processing {site}", quiet=quiet)

    # 1) Discover links
    for net in NETWORKS.keys():
        url_col = f"{net}_url"
        if not force and row.get(url_col):
            continue
        found = await discover_social_link(context, site, net, timeout_ms=20000, quiet=quiet, idx=idx)
        if found:
            row[url_col] = found
            row[f"status_{net}"] = "found"
            log(f"[Row {idx}]   → {net} link: {found}", quiet=quiet)
        else:
            row.setdefault(url_col, "")
            row.setdefault(f"status_{net}", "not_found")

    # 2) Fetch metrics
    for net in NETWORKS.keys():
        url = row.get(f"{net}_url") or ""
        if not url:
            continue
        disp_col, cnt_col = metric_cols(net)
        if not force and row.get(cnt_col):
            continue
        disp, cnt = await extract_metric_on_profile(context, url, netkey=net, timeout_ms=20000, quiet=quiet, idx=idx)
        row[disp_col] = disp or ""
        row[cnt_col] = cnt if cnt is not None else ""
        if disp or cnt:
            what = "subscribers" if NETWORKS[net]["metric"] == "subscribers" else "followers"
            log(f"[Row {idx}]   → {net} {what}: {disp} ({cnt})", quiet=quiet)
        else:
            log(f"[Row {idx}]   → {net} metrics unavailable", quiet=quiet)
        if not row.get(f"status_{net}"):
            row[f"status_{net}"] = "found" if url else "not_found"

    log(f"[Row {idx}] Done.", quiet=quiet)
    return row

# ----------------------------
# Windows-safe atomic swap with retry
# ----------------------------
def try_atomic_swap(src_path: str, dst_path: str, attempts: int = 10, base_delay: float = 0.2):
    """Retry os.replace on Windows if destination is briefly locked."""
    last_err = None
    for i in range(attempts):
        try:
            os.replace(src_path, dst_path)
            return
        except PermissionError as e:
            last_err = e
            time.sleep(base_delay * (i + 1))
    # Final attempt (raise if it still fails)
    if last_err:
        raise last_err
    os.replace(src_path, dst_path)

async def stream_update_csv(in_path: str, out_path: Optional[str], in_place: bool,
                            site_col: Optional[str], concurrency: int, headed: bool, force: bool, quiet: bool):

    # We'll set these before writing so we can swap AFTER input handle closes
    write_target = None
    will_replace = False

    # --- OPEN INPUT (READ) ---
    with open(in_path, newline="", encoding="utf-8") as fin:
        reader = csv.DictReader(fin)
        orig_fields = reader.fieldnames or []
        if not orig_fields:
            raise ValueError("Input CSV appears to have no header row.")
        site_col_resolved = detect_site_col(orig_fields, site_col)
        out_fields = ensure_columns(orig_fields)

        # Decide output path (can't append to the same file while reading)
        if in_place and not out_path:
            fd, tmp = tempfile.mkstemp(prefix="socialstream_", suffix=".csv")
            os.close(fd)
            write_target = tmp
            will_replace = True
        else:
            if not out_path:
                raise ValueError("Provide --out or use --in-place to write results.")
            write_target = out_path
            will_replace = False

        log(f"Starting. Input: {in_path} → Output: {write_target}{' (temp for swap)' if will_replace else ''}", quiet=quiet)

        # --- OPEN OUTPUT (WRITE) ---
        with open(write_target, "w", newline="", encoding="utf-8") as fout:
            writer = csv.DictWriter(fout, fieldnames=out_fields)
            writer.writeheader()
            fout.flush()

            async with async_playwright() as p:
                browser = await p.chromium.launch(headless=not headed)
                context = await browser.new_context(
                    user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36",
                    viewport={"width": 1280, "height": 800},
                    locale="en-US",
                )

                sem = asyncio.Semaphore(concurrency)
                next_to_write = 0
                buffer: Dict[int, Dict[str, str]] = {}

                async def handle(index: int, row: Dict[str, str]):
                    async with sem:
                        updated = await process_row(context, row, site_col_resolved, force, index, quiet)
                    buffer[index] = updated
                    nonlocal next_to_write
                    while next_to_write in buffer:
                        out_row = buffer.pop(next_to_write)
                        for c in out_fields:
                            out_row.setdefault(c, "")
                        writer.writerow(out_row)
                        fout.flush()
                        try:
                            os.fsync(fout.fileno())
                        except Exception:
                            pass
                        log(f"[Row {next_to_write}] written to output.", quiet=quiet)
                        next_to_write += 1

                # Schedule tasks while reading rows
                tasks = []
                for idx, row in enumerate(reader):
                    tasks.append(asyncio.create_task(handle(idx, row)))
                await asyncio.gather(*tasks)

                await context.close()
                await browser.close()

    # <-- IMPORTANT: We're now OUTSIDE the 'with open(in_path) as fin:' block,
    # so the input file handle is CLOSED before we attempt the swap.

    if will_replace:
        try:
            try_atomic_swap(write_target, in_path)
            log(f"Completed (in-place swap). Wrote: {in_path}", quiet=quiet)
        finally:
            pass
    else:
        log(f"Completed. Wrote: {write_target}", quiet=quiet)

def parse_args():
    ap = ArgumentParser(description="Stream-update CSV with social URLs + follower/subscriber counts (ordered) with console logging.")
    ap.add_argument("--in", dest="in_path", required=True, help="Input CSV path.")
    ap.add_argument("--out", dest="out_path", help="Output CSV path (required unless --in-place).")
    ap.add_argument("--in-place", action="store_true", help="Safely overwrite input (temp swap).")
    ap.add_argument("--site-col", help="Column name for website/homepage URL (auto-detects if omitted).")
    ap.add_argument("--concurrency", type=int, default=4, help="Max concurrent rows being processed.")
    ap.add_argument("--headed", action="store_true", help="Show browser windows (debug).")
    ap.add_argument("--force", action="store_true", help="Re-query even if fields already exist.")
    ap.add_argument("--quiet", action="store_true", help="Silence console logging.")
    return ap.parse_args()

if __name__ == "__main__":
    args = parse_args()
    if not os.path.exists(args.in_path):
        print(f"Input file not found: {args.in_path}", file=sys.stderr)
        sys.exit(1)
    if not args.in_place and not args.out_path:
        print("Provide --out or use --in-place.", file=sys.stderr)
        sys.exit(1)

    try:
        asyncio.run(stream_update_csv(
            in_path=args.in_path,
            out_path=args.out_path,
            in_place=args.in_place,
            site_col=args.site_col,
            concurrency=args.concurrency,
            headed=args.headed,
            force=args.force,
            quiet=args.quiet
        ))
    except KeyboardInterrupt:
        log("Interrupted by user.", quiet=args.quiet)
        sys.exit(130)
