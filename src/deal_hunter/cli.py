"""Command-line entry point."""

from __future__ import annotations

import argparse
import logging
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from deal_hunter import config as cfg_mod
from deal_hunter.adapters.base import ScraperAdapter, SearchFilters
from deal_hunter.adapters.ad import AdAdapter
from deal_hunter.adapters.nadlanh import NadlanhAdapter
from deal_hunter.adapters.onmap import OnMapAdapter
from deal_hunter.adapters.reariel import RearielAdapter
from deal_hunter.adapters.simplestate import SimplestateAdapter
from deal_hunter.adapters.komo import KomoAdapter
from deal_hunter.adapters.spectra import SpectraAdapter
from deal_hunter.adapters.yad2 import Yad2Adapter
from deal_hunter.ai_mapper import extract_batch as ai_extract_batch
from deal_hunter.dedup.canonicalizer import CanonicalGroup, dedup_batch, load_existing_groups
from deal_hunter.freebies import runner as freebies_runner
from deal_hunter.models import Listing, ScanResult
from deal_hunter.health import health_message
from deal_hunter.notify import telegram
from deal_hunter.repo.listings_repo import ListingsRepo
from deal_hunter.normalize.extract_features import extract_features
from deal_hunter.scoring.heuristic import score_listing
from deal_hunter.valuation.fair_price import enrich_listing_fair_price

log = logging.getLogger("deal_hunter")


def _setup_logging(debug: bool = False) -> None:
    env_level = os.environ.get("LOG_LEVEL", "").upper()
    if env_level in ("DEBUG", "INFO", "WARNING", "ERROR"):
        level = getattr(logging, env_level)
    elif debug:
        level = logging.DEBUG
    else:
        level = logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )


def _adapters(cfg: cfg_mod.Config):
    out = []
    if cfg.sources.yad2:
        out.append(
            Yad2Adapter(
                cities=[c.model_dump() for c in cfg.cities],
                search=cfg.search.model_dump(),
                max_pages=cfg.schedule.max_pages,
                request_delay_sec=cfg.schedule.delay_between_requests_sec,
            )
        )
    if cfg.sources.onmap:
        slugs = cfg.onmap_cities or [c.onmap_slug for c in cfg.cities if c.onmap_slug]
        if not slugs:
            log.warning(
                "OnMap enabled but no city slugs: set `onmap_cities` or `cities[].onmap_slug` "
                "(e.g. tel-aviv-yafo, ramat-gan)"
            )
        else:
            allowed_cities = [c.hebrew_name for c in cfg.cities if c.hebrew_name]
            out.append(
                OnMapAdapter(
                    city_slugs=slugs,
                    search=cfg.search.model_dump(),
                    allowed_cities=allowed_cities,
                    max_pages=cfg.schedule.max_pages,
                    request_delay_sec=cfg.schedule.delay_between_requests_sec,
                )
            )
    if cfg.sources.ad:
        paths = cfg.ad_city_paths or [f"/city/{c.slug}" for c in cfg.cities if c.slug]
        allowed_cities = [c.hebrew_name for c in cfg.cities if c.hebrew_name]
        out.append(
            AdAdapter(
                city_paths=paths,
                search=cfg.search.model_dump(),
                allowed_cities=allowed_cities,
                max_pages=cfg.schedule.max_pages,
                request_delay_sec=cfg.schedule.delay_between_requests_sec,
                enrich_details=True,
            )
        )
    # Madlan adapter still deferred (PerimeterX CAPTCHA).
    if cfg.sources.reariel:
        allowed_cities = [c.hebrew_name for c in cfg.cities if c.hebrew_name]
        out.append(
            RearielAdapter(
                search=cfg.search.model_dump(),
                allowed_cities=allowed_cities,
                request_delay_sec=cfg.schedule.delay_between_requests_sec,
            )
        )
    if cfg.sources.spectra:
        out.append(
            SpectraAdapter(
                search=cfg.search.model_dump(),
                request_delay_sec=cfg.schedule.delay_between_requests_sec,
            )
        )
    if cfg.sources.nadlanh:
        out.append(
            NadlanhAdapter(
                search=cfg.search.model_dump(),
                max_pages=cfg.schedule.max_pages,
                request_delay_sec=cfg.schedule.delay_between_requests_sec,
            )
        )
    if cfg.sources.simplestate:
        out.append(
            SimplestateAdapter(
                business_ids=[877],  # מפתח העיר — Mafteach Ha'Ir
                search=cfg.search.model_dump(),
                page_size=100,
                request_delay_sec=cfg.schedule.delay_between_requests_sec,
            )
        )
    if cfg.sources.komo:
        komo_cities = [c.hebrew_name for c in cfg.cities if c.hebrew_name]
        allowed_cities = [c.hebrew_name for c in cfg.cities if c.hebrew_name]
        out.append(
            KomoAdapter(
                cities=komo_cities,
                search=cfg.search.model_dump(),
                allowed_cities=allowed_cities,
                request_delay_sec=cfg.schedule.delay_between_requests_sec,
            )
        )
    return out


def _scan_adapter(
    adapter: ScraperAdapter,
    cfg: cfg_mod.Config,
    db_path: Path,
    enrich: bool,
    max_items: int | None,
) -> ScanResult:
    """Scan a single adapter in its own thread. Returns the ScanResult."""
    started = time.time()
    result = ScanResult(source=adapter.source)
    alert_queue: list[Listing] = []
    with ListingsRepo(db_path) as repo:
        try:
            # Phase 1: collect + enrich
            listings: list[Listing] = []
            s = cfg.search
            for listing in adapter.fetch_feed(SearchFilters()):
                if enrich or getattr(adapter, "enrich_always", False):
                    try:
                        adapter.fetch_detail(listing)
                    except Exception as e:
                        result.errors.append(f"enrich {listing.source_id}: {e}")
                # Re-apply the search filter post-enrich. Some adapters (notably
                # ad.co.il) can't read rooms / sqm from the card and only
                # populate them via fetch_detail, so the in-adapter filter sees
                # None and lets the listing through.
                if listing.rooms is not None and not (s.rooms_min <= listing.rooms <= s.rooms_max):
                    continue
                if listing.price is not None and not (s.price_min <= listing.price <= s.price_max):
                    continue
                if s.min_sqm and listing.sqm is not None and listing.sqm < s.min_sqm:
                    continue
                try:
                    enrich_listing_fair_price(listing, repo.conn)
                except Exception as e:
                    log.debug("fair_price skipped for %s: %s", listing.source_id, e)
                listings.append(listing)
                if max_items and len(listings) >= max_items:
                    break

            # Phase 2: AI batch extraction
            if cfg.ai_mapper.enabled:
                try:
                    ai_calls = ai_extract_batch(listings, cfg.ai_mapper, repo)
                    if ai_calls:
                        log.debug("AI mapper %s: %d call(s)", adapter.source, ai_calls)
                except Exception as e:
                    log.warning("AI mapper failed for %s: %s", adapter.source, e)

            # Phase 3: score + upsert
            for listing in listings:
                extract_features(listing)
                score, reasons = score_listing(listing)
                listing.score = score
                listing.score_reasons = reasons
                is_new, prev_price = repo.upsert(listing)
                result.fetched += 1
                alertable = listing.floor is None or listing.floor <= 2
                if is_new:
                    result.new += 1
                else:
                    result.updated += 1
                    if prev_price and listing.price < prev_price:
                        drop_pct = (prev_price - listing.price) / prev_price * 100
                        if drop_pct >= cfg.notifications.price_drop_pct:
                            result.price_drops += 1
                            if alertable:
                                alert_queue.append(listing)
                if is_new and alertable and score >= cfg.notifications.score_threshold:
                    alert_queue.append(listing)
        except Exception as e:
            log.exception("adapter %s failed", adapter.source)
            result.errors.append(str(e))

        if alert_queue:
            sent = telegram.send(
                alert_queue,
                bot_token=cfg.notifications.telegram_bot_token,
                chat_id=cfg.notifications.telegram_chat_id,
            )
            result.alerted = sent

        result.duration_sec = round(time.time() - started, 2)
        count_empty = getattr(adapter, "alert_on_empty", False)
        prev_streak = repo.failure_streak(adapter.source, count_empty=count_empty)
        repo.log_scan(result)
        msg = health_message(
            adapter.source,
            prev_streak=prev_streak,
            streak=repo.failure_streak(adapter.source, count_empty=count_empty),
            threshold=cfg.notifications.source_failure_alert_after,
            last_error=result.errors[-1] if result.errors else "",
        )
        if msg:
            log.warning("source health: %s", msg.replace("\n", " | "))
            telegram.send_text(
                msg,
                bot_token=cfg.notifications.telegram_bot_token,
                chat_id=cfg.notifications.telegram_chat_id,
            )
    return result


def run_once(cfg: cfg_mod.Config, *, enrich: bool = False, max_items: int | None = None, source: str | None = None) -> int:
    """Scrape, score, upsert, dedup, alert. Returns number of alerts sent/logged.

    If *source* is given only that adapter runs (e.g. ``"yad2"``).
    """
    db_path = Path(cfg.data_dir) / "deal-hunter.db"
    adapters = _adapters(cfg)
    if source:
        adapters = [a for a in adapters if a.source == source]
        if not adapters:
            log.warning("Source %r not enabled or unknown, nothing to scan", source)
            return 0
    if not adapters:
        log.warning("No adapters enabled, nothing to scan")
        return 0

    total_alerts = 0

    # ── Scan adapters in parallel ─────────────────────────────────────
    with ThreadPoolExecutor(max_workers=len(adapters)) as pool:
        futures = {
            pool.submit(_scan_adapter, adapter, cfg, db_path, enrich, max_items): adapter
            for adapter in adapters
        }
        for future in as_completed(futures):
            adapter = futures[future]
            try:
                result = future.result()
                total_alerts += result.alerted
                log.info(
                    "scan %s: fetched=%d new=%d updated=%d drops=%d alerted=%d in %.1fs errors=%d",
                    result.source, result.fetched, result.new, result.updated,
                    result.price_drops, result.alerted, result.duration_sec, len(result.errors),
                )
            except Exception as e:
                log.exception("adapter %s crashed", adapter.source)

    # ── Cross-source dedup pass ─────────────────────────────────────
    try:
        with ListingsRepo(db_path) as repo:
            existing = load_existing_groups(repo.conn)
            uncanonical = repo.list_uncanonical()
            if uncanonical:
                listings_to_dedup: list[Listing] = []
                for row in uncanonical:
                    l = Listing(
                        source=row["source"],
                        source_id=row["source_id"],
                        url="",
                        city=row["city"],
                        neighborhood=row["neighborhood"],
                        street=row["street"],
                        house_number=row["house_number"],
                        address=row["address"],
                        rooms=row["rooms"],
                        sqm=row["sqm"],
                        price=row["price"],
                    )
                    listings_to_dedup.append(l)
                groups = dedup_batch(listings_to_dedup, existing)
                assignments = [
                    (l.canonical_id, l.source, l.source_id)
                    for l in listings_to_dedup
                    if l.canonical_id
                ]
                if assignments:
                    repo.update_canonical_ids(assignments)
                    merged = sum(1 for g in groups.values() if len(g.members) > 1)
                    log.info(
                        "dedup: %d listings → %d canonical groups, %d multi-source",
                        len(listings_to_dedup), len(groups), merged,
                    )
    except Exception:
        log.exception("dedup pass failed")

    if cfg.gsheets.enabled:
        try:
            from deal_hunter.notify import gsheets

            with ListingsRepo(db_path) as repo:
                listings = repo.all_for_dashboard()
                # Only consider the latest *successful* scan per source as the
                # freshness anchor. A scan that returned 0 listings (e.g. Yad2
                # blocked by anti-bot CAPTCHA) must NOT move the freshness
                # cursor forward — otherwise every previously-seen listing for
                # that source gets cascade-marked as disappeared in the sheet.
                source_latest_scans = {
                    row[0]: row[1]
                    for row in repo.conn.execute(
                        "SELECT source, MAX(ts) FROM scan_log WHERE fetched > 0 GROUP BY source"
                    ).fetchall()
                }
            cutoff = cfg.gsheets.disappeared_cutoff_minutes
            if cutoff is None:
                cutoff = max(2 * cfg.schedule.poll_interval_minutes, 120)
            gsheets.sync(
                listings,
                sheet_id=cfg.gsheets.sheet_id,
                credentials_path=cfg.gsheets.credentials_path,
                tab_name=cfg.gsheets.tab_name,
                archive_tab_name=cfg.gsheets.archive_tab_name,
                archive_cities=cfg.gsheets.archive_cities,
                disappeared_cutoff_minutes=cutoff,
                audit_max_entries=cfg.gsheets.audit_max_entries,
                source_latest_scans=source_latest_scans,
            )
        except Exception:
            log.exception("gsheets sync failed")

    return total_alerts


def cmd_run(args: argparse.Namespace) -> int:
    cfg = cfg_mod.load(args.config)
    if args.once:
        run_once(cfg, enrich=args.enrich, max_items=args.max_items, source=getattr(args, 'source', None))
        if cfg.freebies.enabled:
            try:
                freebies_runner.run_once(cfg)
            except Exception:
                log.exception("freebies run failed")
        return 0

    from apscheduler.schedulers.blocking import BlockingScheduler
    from apscheduler.triggers.interval import IntervalTrigger
    import random

    interval_min = cfg.schedule.poll_interval_minutes
    jitter_sec = 120  # ±2 min random jitter so sources don't all hit at the same wall-clock second

    log.info("Starting APScheduler, base interval=%dm, jitter=±%ds", interval_min, jitter_sec)

    def _job() -> None:
        try:
            run_once(cfg, enrich=args.enrich)
        except Exception:
            log.exception("run_once failed")

    scheduler = BlockingScheduler()
    scheduler.add_job(
        _job,
        trigger=IntervalTrigger(
            minutes=interval_min,
            jitter=random.randint(0, jitter_sec),
        ),
        id="scan-cycle",
        name="Deal Hunter scan cycle",
        replace_existing=True,
        max_instances=1,
    )

    if cfg.freebies.enabled and cfg.freebies.watches:
        free_interval = cfg.freebies.interval_minutes
        free_jitter = min(30, max(5, free_interval * 60 // 10))

        def _freebies_job() -> None:
            try:
                freebies_runner.run_once(cfg)
            except Exception:
                log.exception("freebies run failed")

        scheduler.add_job(
            _freebies_job,
            trigger=IntervalTrigger(minutes=free_interval, jitter=free_jitter),
            id="freebies-cycle",
            name="Deal Hunter freebies cycle",
            replace_existing=True,
            max_instances=1,
        )
        log.info(
            "Freebies scheduled: every %dm (jitter ±%ds, %d watch(es))",
            free_interval, free_jitter, len(cfg.freebies.watches),
        )

    try:
        scheduler.start()
    except (KeyboardInterrupt, SystemExit):
        log.info("Scheduler stopped")
    return 0


def _comps_dicts_from_comps(comps: list) -> list[dict]:
    """Convert list[Comp] → list[dict] ready for repo.upsert_comps."""
    import hashlib
    out = []
    for c in comps:
        ah = hashlib.sha1(
            "|".join([c.city, c.neighborhood, c.street, c.house_number]).lower().encode()
        ).hexdigest()[:16]
        out.append({
            "address_hash": ah,
            "deal_date": c.deal_date,
            "price": c.price,
            "sqm": c.sqm,
            "rooms": c.rooms,
            "city": c.city,
            "neighborhood": c.neighborhood,
            "street": c.street,
            "house_number": c.house_number,
            "year_built": c.year_built,
            "raw": c.raw,
        })
    return out


def cmd_comps_refresh(args: argparse.Namespace) -> int:
    """Pre-populate the comps table from nadlan.gov.il and Yad2 deals."""
    import json as _json

    cfg = cfg_mod.load(args.config)
    db_path = Path(cfg.data_dir) / "deal-hunter.db"
    max_listings = args.max_listings
    sources = args.sources  # e.g. ["nadlan", "yad2"] or ["nadlan"] or ["yad2"]

    with ListingsRepo(db_path) as repo:
        rows = repo.conn.execute(
            "SELECT source, source_id, city, neighborhood, street, source_payload "
            "FROM listings ORDER BY score DESC NULLS LAST LIMIT ?",
            (max_listings,),
        ).fetchall()

        if not rows:
            log.info("comps refresh: no listings in DB yet — run 'deal-hunter run --once' first")
            return 0

        total = 0

        # ── nadlan.gov.il (primary) ──────────────────────────────────────
        if "nadlan" in sources:
            from deal_hunter.comps.nadlan_gov import NadlanGovProvider
            nadlan = NadlanGovProvider()
            seen_neighborhoods: set[tuple[str, str]] = set()

            for row in rows:
                city = row[2]
                neighborhood = row[3]
                street = row[4] if len(row) > 4 else ""
                payload = _json.loads(row[5] if len(row) > 5 else row[4] or "{}")

                # De-duplicate: one nadlan call per (city, street) pair
                key = (city.lower(), street.lower())
                if key in seen_neighborhoods:
                    continue
                seen_neighborhoods.add(key)

                comps = nadlan.comps_for(
                    city=city,
                    neighborhood=neighborhood,
                    street=street,
                    rooms=None,        # fetch all room buckets
                    sqm=None,
                    window_months=getattr(args, "window_months", 18),
                )
                if not comps:
                    continue
                dicts = _comps_dicts_from_comps(comps)
                n = repo.upsert_comps("nadlan_gov", dicts)
                total += n
                log.info(
                    "comps refresh [nadlan]: city=%s street=%s → %d comps", city, street, n
                )

        # ── Yad2 deals (secondary, per-listing HTML) ─────────────────────
        if "yad2" in sources:
            from deal_hunter.comps.yad2_deals import Yad2DealsProvider

            adapter = Yad2Adapter(
                cities=[c.model_dump() for c in cfg.cities],
                search=cfg.search.model_dump(),
                max_pages=cfg.schedule.max_pages,
                request_delay_sec=cfg.schedule.delay_between_requests_sec,
            )
            provider = Yad2DealsProvider()
            bid = adapter._get_build_id()
            if not bid:
                log.error("comps refresh [yad2]: cannot get Yad2 build id")
            else:
                for row in rows:
                    source = row[0]
                    token = row[1]
                    city = row[2]
                    neighborhood = row[3]
                    payload = _json.loads(row[5] if len(row) > 5 else row[4] or "{}")
                    slug = payload.get(
                        "_slug", cfg.cities[0].slug if cfg.cities else "tel-aviv-area"
                    )

                    if source != "yad2":
                        continue

                    comps = provider.comps_for_listing(
                        token, bid, slug,
                        city=city, neighborhood=neighborhood,
                    )
                    if not comps:
                        continue
                    dicts = _comps_dicts_from_comps(comps)
                    n = repo.upsert_comps("yad2_deals", dicts)
                    total += n
                    log.info("comps refresh [yad2]: token=%s → %d comps", token, n)

        log.info("comps refresh done: %d total comps upserted", total)
    return 0


def cmd_facebook(args: argparse.Namespace) -> int:
    cfg = cfg_mod.load(args.config)
    freebies_runner.run_facebook_once(cfg, seed_only=args.seed_only)
    return 0


def cmd_freebies(args: argparse.Namespace) -> int:
    cfg = cfg_mod.load(args.config)
    if not cfg.freebies.enabled:
        log.warning("freebies disabled in config — nothing to do")
        return 0
    freebies_runner.run_once(cfg, seed_only=args.seed_only)
    return 0


def cmd_dashboard(args: argparse.Namespace) -> int:
    from deal_hunter.web.app import serve

    cfg = cfg_mod.load(args.config)
    serve(cfg, host=cfg.dashboard_host)
    return 0


def cmd_rescore(args: argparse.Namespace) -> int:
    """Re-run score_listing against every row in the DB and UPDATE score +
    score_reasons. Useful after changes to the scoring heuristic — avoids
    waiting for a full re-scrape cycle."""
    import json as _json
    cfg = cfg_mod.load(args.config)
    db_path = Path(cfg.data_dir) / "deal-hunter.db"
    listing_fields = set(Listing.model_fields.keys())
    bool_fields = ("parking", "elevator", "balcony", "ac", "mamad", "renovated", "is_agent", "is_favorite")
    updated = skipped = 0
    with ListingsRepo(db_path) as repo:
        rows = repo.conn.execute("SELECT * FROM listings").fetchall()
        for r in rows:
            d = dict(r)
            d["images"] = _json.loads(d.get("images_json") or "[]")
            d["tags"] = _json.loads(d.get("tags_json") or "[]")
            d["score_reasons"] = _json.loads(d.get("score_reasons") or "{}")
            d["source_payload"] = _json.loads(d.get("source_payload") or "{}")
            for bf in bool_fields:
                d[bf] = bool(d.get(bf))
            clean = {k: v for k, v in d.items() if k in listing_fields}
            try:
                listing = Listing(**clean)
            except Exception as e:
                log.warning("rescore: skip %s/%s — %s", d.get("source"), d.get("source_id"), e)
                skipped += 1
                continue
            score, reasons = score_listing(listing)
            repo.conn.execute(
                "UPDATE listings SET score=?, score_reasons=? WHERE source=? AND source_id=?",
                (score, _json.dumps(reasons, ensure_ascii=False), listing.source, listing.source_id),
            )
            updated += 1
        repo.conn.commit()
    log.info("rescore: updated=%d skipped=%d", updated, skipped)
    return 0


def main() -> int:
    p = argparse.ArgumentParser(prog="deal-hunter")
    p.add_argument("--debug", action="store_true", help="Enable debug-level logging")
    p.add_argument("--config", default="configs/config.json")
    sub = p.add_subparsers(dest="cmd", required=True)

    run_p = sub.add_parser("run", help="Scrape + score + alert")
    run_p.add_argument("--once", action="store_true", help="Run one cycle and exit")
    run_p.add_argument("--enrich", action="store_true", help="Fetch detail pages (slower)")
    run_p.add_argument("--max-items", type=int, default=None, help="Cap listings per source (dev)")
    run_p.add_argument("--source", default=None, help="Only scan a single source (e.g. yad2, onmap, ad)")
    run_p.set_defaults(func=cmd_run)

    comps_p = sub.add_parser("comps", help="Comps management")
    comps_sub = comps_p.add_subparsers(dest="comps_cmd", required=True)
    refresh_p = comps_sub.add_parser("refresh", help="Pull closed-deal comps for top listings")
    refresh_p.add_argument(
        "--max-listings", type=int, default=50,
        help="How many top-scored listings to fetch comps for (default 50)",
    )
    refresh_p.add_argument(
        "--sources", nargs="+", default=["nadlan", "yad2"],
        choices=["nadlan", "yad2"],
        help="Which comps sources to pull (default: nadlan yad2)",
    )
    refresh_p.add_argument(
        "--window-months", type=int, default=18,
        help="How many months back to include (default 18)",
    )
    refresh_p.set_defaults(func=cmd_comps_refresh)

    dash_p = sub.add_parser("dashboard", help="Serve the dashboard HTTP")
    dash_p.set_defaults(func=cmd_dashboard)

    free_p = sub.add_parser("freebies", help="Run the freebies (agora.co.il) watcher once")
    free_p.add_argument(
        "--once", action="store_true",
        help="Run one pass and exit (default; included for symmetry with `run`)",
    )
    free_p.add_argument(
        "--seed-only", action="store_true",
        help="Insert current items as already-alerted so the first scheduled run won't blast Telegram",
    )
    free_p.set_defaults(func=cmd_freebies)

    fb_p = sub.add_parser("facebook", help="Scan the configured Facebook groups once (needs FACEBOOK_COOKIES)")
    fb_p.add_argument(
        "--seed-only", action="store_true",
        help="Record current matches as already-alerted so the first run won't blast Telegram",
    )
    fb_p.set_defaults(func=cmd_facebook)

    rescore_p = sub.add_parser("rescore", help="Re-score every listing in the DB without re-scraping")
    rescore_p.set_defaults(func=cmd_rescore)

    args = p.parse_args()
    _setup_logging(args.debug)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
