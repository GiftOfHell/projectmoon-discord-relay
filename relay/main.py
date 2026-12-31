from __future__ import annotations

import argparse
import json
import os
import sys
import time
import traceback
from pathlib import Path
from typing import Any

from .discord_webhook import (
    download_image_files,
    send_image_albums,
    send_webhook,
    send_webhook_files,
    tweet_embed,
    tweet_embeds,
    tweet_photo_urls,
    youtube_live_embed,
)
from .limbus_art import is_tuesday_photo_album_post, post_photo_urls
from .state import StateStore
from .steam_news import extract_steam_news_links, fetch_images_from_steam_url, fetch_steam_news_images
from .twitter import fetch_posts, filter_posts
from .youtube import check_live


ROOT = Path(__file__).resolve().parents[1]


def load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)


def load_config(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def webhooks_for(source: dict[str, Any], *, max_index: int = 9) -> list[tuple[str, str]]:
    """Collect Discord webhook URLs for a source.

    Base env (e.g. DISCORD_WEBHOOK_PROJMOON) = server 1.
    Extra servers: DISCORD_WEBHOOK_PROJMOON_2, _3, ... up to max_index.
    Missing/empty vars are skipped — never raises.
    """
    bases: list[str] = []
    primary = source.get("webhook_env")
    if primary:
        bases.append(str(primary))
    for extra in source.get("webhook_envs") or []:
        name = str(extra).strip()
        if name and name not in bases:
            bases.append(name)

    out: list[tuple[str, str]] = []
    seen_urls: set[str] = set()
    for base in bases:
        names = [base] + [f"{base}_{i}" for i in range(2, max_index + 1)]
        for name in names:
            url = os.environ.get(name, "").strip()
            if not url or url in seen_urls:
                continue
            seen_urls.add(url)
            out.append((name, url))
    return out


def send_to_webhooks(
    source: dict[str, Any],
    *,
    source_id: str,
    content: str | None = None,
    embeds: list[dict[str, Any]] | None = None,
    username: str | None = None,
    avatar_url: str | None = None,
    dry_run: bool = False,
) -> int:
    """Send one payload to every configured webhook. Returns deliveries count."""
    hooks = webhooks_for(source)
    if not hooks:
        print(f"[{source_id}] no webhooks configured, skip send")
        return 0
    if dry_run:
        names = ", ".join(name for name, _ in hooks)
        print(f"[{source_id}] dry-run → {names}")
        return 0

    delivered = 0
    for name, url in hooks:
        try:
            send_webhook(
                url,
                content=content,
                embeds=embeds,
                username=username,
                avatar_url=avatar_url,
            )
            delivered += 1
        except Exception:
            print(f"[{source_id}] send failed via {name}", file=sys.stderr)
            traceback.print_exc()
    print(f"[{source_id}] delivered to {delivered}/{len(hooks)} webhooks")
    return delivered


def send_tweet_to_webhooks(
    source: dict[str, Any],
    post: dict[str, Any],
    *,
    source_id: str,
    color: int,
    username: str | None = None,
    avatar_url: str | None = None,
    dry_run: bool = False,
) -> int:
    """Send a tweet embed plus every photo from the post."""
    hooks = webhooks_for(source)
    if not hooks:
        print(f"[{source_id}] no webhooks configured, skip send")
        return 0

    photo_urls = tweet_photo_urls(post)
    files = download_image_files(photo_urls[:10]) if photo_urls and not dry_run else []
    if files and len(files) < len(photo_urls):
        print(f"[{source_id}] downloaded {len(files)}/{len(photo_urls)} photo(s)")
    if photo_urls and (files or dry_run):
        embeds = [tweet_embed(post, color, include_preview=False)]
        mode = f"{len(files) or len(photo_urls)} photo file(s)"
    elif photo_urls:
        embeds = tweet_embeds(post, color)
        mode = f"{len(embeds)} gallery embed(s)"
    else:
        embeds = [tweet_embed(post, color)]
        mode = "embed"

    if dry_run:
        names = ", ".join(name for name, _ in hooks)
        print(f"[{source_id}] dry-run {mode} → {names}")
        return 0

    delivered = 0
    for name, url in hooks:
        try:
            if files:
                send_webhook_files(
                    url,
                    files=files,
                    embeds=embeds,
                    username=username,
                    avatar_url=avatar_url,
                )
            else:
                send_webhook(
                    url,
                    embeds=embeds,
                    username=username,
                    avatar_url=avatar_url,
                )
            delivered += 1
        except Exception:
            print(f"[{source_id}] send failed via {name}", file=sys.stderr)
            traceback.print_exc()
    print(f"[{source_id}] delivered to {delivered}/{len(hooks)} webhooks ({mode})")
    return delivered


def process_x(source: dict[str, Any], cfg: dict[str, Any], state: StateStore, dry_run: bool) -> int:
    handle = source["handle"]
    source_id = source["id"]
    epoch = int(source.get("state_epoch") or 1)
    exclude_replies = bool(source.get("exclude_replies", True))
    only_self_replies = bool(source.get("only_self_replies", False))
    # Need with_replies=1 when we keep any replies (all or self-only).
    include_replies = (not exclude_replies) or only_self_replies
    posts = fetch_posts(
        handle,
        api_hosts=cfg.get("fxtwitter_hosts") or ["https://api.fxtwitter.com"],
        rss_hosts=cfg.get("rss_hosts") or ["https://fxtwitter.com"],
        count=int(cfg.get("fetch_count") or 20),
        attempts=int(cfg.get("fetch_attempts") or 3),
        include_replies=include_replies,
    )
    posts = filter_posts(
        posts,
        handle=handle,
        exclude_replies=exclude_replies and not only_self_replies,
        exclude_reposts=bool(source.get("exclude_reposts", False)),
        only_self_replies=only_self_replies,
        require_text_contains=list(source.get("require_text_contains") or []),
    )

    # Newest first from API; process oldest→newest for Discord order.
    posts = list(reversed(posts))
    known = state.seen_ids(source_id)
    new_posts = [p for p in posts if p["id"] not in known]

    if not state.is_initialized(source_id, epoch=epoch):
        # First run / config epoch bump: remember current timeline, do not spam.
        state.remember_ids(source_id, [p["id"] for p in posts])
        state.mark_initialized(source_id, epoch=epoch)
        state.save()
        print(f"[{source_id}] initialized epoch={epoch} with {len(posts)} posts (no send)")
        return 0

    if not new_posts:
        print(f"[{source_id}] no new posts")
        return 0

    # Claim IDs before Discord send so overlapping runners don't double-post.
    state.remember_ids(source_id, [p["id"] for p in new_posts])
    state.save()

    sent = 0
    for post in new_posts:
        photo_count = len(tweet_photo_urls(post))
        print(
            f"[{source_id}] new post {post['id']}: {(post.get('text') or '')[:80]!r}"
            f" ({photo_count} photo(s))"
        )
        # IDs already claimed above — missing webhooks / send errors must not unblock spam.
        delivered = send_tweet_to_webhooks(
            source,
            post,
            source_id=source_id,
            color=int(source.get("color") or 3447003),
            username=f"{(post.get('author') or {}).get('name') or handle}",
            avatar_url=(post.get("author") or {}).get("avatar_url"),
            dry_run=dry_run,
        )
        if dry_run or delivered:
            sent += 1
        maybe_send_steam_images(source, state, post, dry_run=dry_run)
        maybe_send_tuesday_art_images(source, state, post, dry_run=dry_run)

    print(f"[{source_id}] sent {sent}/{len(new_posts)}")
    return sent


def _send_album_to_images_hooks(
    *,
    source_id: str,
    images_env: str,
    image_urls: list[str],
    source_url: str | None,
    username: str,
    dry_run: bool,
) -> int:
    hooks = webhooks_for({"webhook_env": images_env})
    if not hooks:
        print(f"[{source_id}/images] no webhooks configured, skip send")
        return 0
    if dry_run:
        names = ", ".join(name for name, _ in hooks)
        print(f"[{source_id}/images] dry-run album → {names}")
        return 1

    delivered_hooks = 0
    for name, hook_url in hooks:
        try:
            messages = send_image_albums(
                hook_url,
                image_urls=image_urls,
                source_url=source_url,
                username=username,
                batch_size=10,
            )
            print(f"[{source_id}/images] {name}: sent {messages} album message(s)")
            delivered_hooks += 1
        except Exception:
            print(f"[{source_id}/images] send failed via {name}", file=sys.stderr)
            traceback.print_exc()
    return 1 if delivered_hooks else 0


def maybe_send_tuesday_art_images(
    source: dict[str, Any],
    state: StateStore,
    post: dict[str, Any],
    *,
    dry_run: bool,
    force: bool = False,
) -> int:
    """Limbus Tuesday art photos → same *_IMAGES webhook as Steam albums (photos + X link)."""
    images_env = str(source.get("steam_images_webhook_env") or "").strip()
    if not images_env:
        return 0
    if not force and not is_tuesday_photo_album_post(post):
        return 0

    source_id = str(source.get("id") or "limbus")
    post_id = str(post.get("id") or "")
    if not post_id:
        return 0
    claim_id = f"x:{post_id}"
    if not force and claim_id in state.steam_image_ids(source_id):
        print(f"[{source_id}] tuesday art already sent for {post_id}")
        return 0

    photos = post_photo_urls(post)
    if not photos:
        return 0

    print(f"[{source_id}] tuesday art {post_id}: {len(photos)} photo(s)")
    state.remember_steam_image_ids(source_id, [claim_id])
    state.save()
    return _send_album_to_images_hooks(
        source_id=source_id,
        images_env=images_env,
        image_urls=photos,
        source_url=str(post.get("url") or "") or None,
        username="Limbus Tuesday Art",
        dry_run=dry_run,
    )


def maybe_send_steam_images(
    source: dict[str, Any],
    state: StateStore,
    post: dict[str, Any],
    *,
    dry_run: bool,
    force: bool = False,
) -> int:
    """Optional Limbus overlay: Steam news EN screenshots → *_IMAGES webhook."""
    images_env = str(source.get("steam_images_webhook_env") or "").strip()
    if not images_env:
        return 0

    source_id = str(source.get("id") or "steam")
    links = extract_steam_news_links(post)
    if not links:
        return 0

    sent = 0
    for link in links:
        ann_id = link["announcement_id"]
        if not force and ann_id in state.steam_image_ids(source_id):
            print(f"[{source_id}] steam images already sent for {ann_id}")
            continue
        try:
            news = fetch_steam_news_images(
                appid=link.get("appid") or "",
                announcement_id=ann_id,
                source_url=link.get("url"),
            )
        except Exception:
            print(f"[{source_id}] steam images fetch failed for {ann_id}", file=sys.stderr)
            traceback.print_exc()
            continue
        if not news or not news.get("images"):
            print(f"[{source_id}] steam news has no images, skip ({ann_id})")
            continue

        print(
            f"[{source_id}] steam images {ann_id}: "
            f"{len(news['images'])} img(s) · {news.get('title')!r}"
        )
        # Claim before send to avoid double image spam on overlap.
        state.remember_steam_image_ids(source_id, [ann_id])
        state.save()
        sent += _send_album_to_images_hooks(
            source_id=source_id,
            images_env=images_env,
            image_urls=list(news["images"]),
            source_url=str(news.get("url") or "") or None,
            username="Limbus Steam News",
            dry_run=dry_run,
        )
    return sent


def send_steam_images_test(url: str, *, config_path: Path, dry_run: bool = False) -> int:
    """Manual test: fetch EN screenshots from a Steam news URL and post to LIMBUS_IMAGES."""
    load_dotenv(ROOT / ".env")
    cfg = load_config(config_path)
    state = StateStore(ROOT / cfg.get("state_path", "data/state.json"), int(cfg.get("max_seen_ids") or 200))

    limbus = next((s for s in (cfg.get("sources") or []) if s.get("id") == "limbus"), None)
    if not limbus:
        raise RuntimeError("limbus source missing in config.json")
    images_env = str(limbus.get("steam_images_webhook_env") or "").strip()
    if not images_env:
        raise RuntimeError("limbus.steam_images_webhook_env is not configured")

    news = fetch_images_from_steam_url(url)
    if not news or not news.get("images"):
        print(f"[steam-test] no images found for {url}")
        return 1

    print(f"[steam-test] {news.get('title')!r} · {len(news['images'])} image(s)")
    for index, image_url in enumerate(news["images"], start=1):
        print(f"  {index}. {image_url}")

    fake_post = {"text": url, "id": f"steam-test-{news['announcement_id']}"}
    maybe_send_steam_images(limbus, state, fake_post, dry_run=dry_run, force=True)
    state.save()
    return 0


def send_tuesday_art_test(post_id: str, *, config_path: Path, dry_run: bool = False) -> int:
    """Manual resend: fetch a Limbus X status and post photos to LIMBUS_IMAGES."""
    from .http_util import fetch_json

    load_dotenv(ROOT / ".env")
    cfg = load_config(config_path)
    state = StateStore(ROOT / cfg.get("state_path", "data/state.json"), int(cfg.get("max_seen_ids") or 200))
    limbus = next((s for s in (cfg.get("sources") or []) if s.get("id") == "limbus"), None)
    if not limbus:
        raise RuntimeError("limbus source missing in config.json")

    post_id = str(post_id).strip()
    status, data, _ = fetch_json(
        f"https://api.fxtwitter.com/LimbusCompany_B/status/{post_id}",
        timeout=30.0,
    )
    if status != 200 or not isinstance(data, dict):
        print(f"[tuesday-test] failed to fetch status {post_id}: HTTP {status}")
        return 1
    post = data.get("tweet") or data
    if not isinstance(post, dict) or not post.get("id"):
        print(f"[tuesday-test] bad payload for {post_id}")
        return 1

    n = maybe_send_tuesday_art_images(limbus, state, post, dry_run=dry_run, force=True)
    state.save()
    print(f"[tuesday-test] done sent={n}")
    return 0 if n else 1


def process_youtube_live(
    source: dict[str, Any],
    state: StateStore,
    dry_run: bool,
) -> int:
    source_id = source["id"]
    handle = source["handle"]
    result = check_live(
        handle,
        source.get("channel_id"),
        pending_ids=state.get_pending_lives(source_id),
    )
    live = result.get("live")
    upcoming = list(result.get("upcoming") or [])

    # Track scheduled livestreams only (premieres already filtered out).
    pending = [u["video_id"] for u in upcoming if u.get("video_id")]
    if live and live.get("video_id") in pending:
        pending = [vid for vid in pending if vid != live["video_id"]]
    state.set_pending_lives(source_id, pending)
    if pending:
        print(f"[{source_id}] watching upcoming livestreams: {', '.join(pending)}")

    if not state.is_initialized(source_id):
        state.set_active_live(source_id, live["video_id"] if live else None)
        if live and live.get("video_id"):
            state.remember_ids(source_id, [live["video_id"]])
        state.mark_initialized(source_id)
        print(
            f"[{source_id}] initialized "
            f"(live={live['video_id'] if live else 'no'}; "
            f"upcoming={len(pending)}; no send)"
        )
        return 0

    active = state.get_active_live(source_id)
    if not live:
        if active:
            print(f"[{source_id}] live ended ({active})")
            state.set_active_live(source_id, None)
        else:
            print(f"[{source_id}] not live")
        return 0

    video_id = live["video_id"]
    if video_id == active or video_id in state.seen_ids(source_id):
        state.set_active_live(source_id, video_id)
        print(f"[{source_id}] already notified for {video_id}")
        return 0

    print(f"[{source_id}] LIVE {video_id}: {live.get('title')!r}")
    # Claim before send to avoid double-post on overlapping runners.
    state.remember_ids(source_id, [video_id])
    state.set_active_live(source_id, video_id)
    state.save()

    delivered = send_to_webhooks(
        source,
        source_id=source_id,
        content="@everyone" if source.get("mention_everyone") else None,
        embeds=[youtube_live_embed(live, int(source.get("color") or 16711680))],
        username="YouTube Live",
        dry_run=dry_run,
    )
    return 0 if dry_run else (1 if delivered else 0)


def run(config_path: Path, dry_run: bool = False, only: str | None = None) -> int:
    load_dotenv(ROOT / ".env")
    cfg = load_config(config_path)
    state = StateStore(ROOT / cfg.get("state_path", "data/state.json"), int(cfg.get("max_seen_ids") or 200))

    failures = 0
    sent_total = 0
    sources = list(cfg.get("sources") or [])
    # Limbus first: highest priority for near-real-time.
    sources.sort(key=lambda s: 0 if s.get("id") == "limbus" else 1)

    for index, source in enumerate(sources):
        if only and source.get("id") != only and source.get("handle") != only:
            continue
        if index and source.get("type") == "x":
            # Small gap so FxTwitter is less likely to 404 a burst of accounts.
            time.sleep(float(cfg.get("source_delay_seconds") or 1.5))
        try:
            if source.get("type") == "x":
                sent_total += process_x(source, cfg, state, dry_run)
            elif source.get("type") == "youtube_live":
                sent_total += process_youtube_live(source, state, dry_run)
            else:
                print(f"[{source.get('id')}] unknown type {source.get('type')}")
        except Exception as exc:  # noqa: BLE001
            failures += 1
            print(f"[{source.get('id')}] ERROR: {exc}", file=sys.stderr)
            traceback.print_exc()

    state.save()
    print(f"done: sent={sent_total} failures={failures}")
    # Soft-fail: next cron minute will retry. Don't red-fail the whole Action
    # for transient FxTwitter blips.
    if failures:
        print("soft-fail: transient source errors ignored for exit code")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Relay X posts and YouTube lives to Discord")
    parser.add_argument(
        "--config",
        default=str(ROOT / "config.json"),
        help="Path to config.json",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Fetch and update state logic, but do not call Discord",
    )
    parser.add_argument(
        "--only",
        default=None,
        help="Run only one source id or handle (e.g. limbus)",
    )
    parser.add_argument(
        "--test-steam-images",
        default=None,
        metavar="URL",
        help="Fetch EN screenshots from a Steam news URL and send to DISCORD_WEBHOOK_LIMBUS_IMAGES",
    )
    parser.add_argument(
        "--test-tuesday-art",
        default=None,
        metavar="POST_ID",
        help="Fetch a Limbus X status id and send photos to DISCORD_WEBHOOK_LIMBUS_IMAGES",
    )
    args = parser.parse_args(argv)
    if args.test_steam_images:
        return send_steam_images_test(
            args.test_steam_images,
            config_path=Path(args.config),
            dry_run=args.dry_run,
        )
    if args.test_tuesday_art:
        return send_tuesday_art_test(
            args.test_tuesday_art,
            config_path=Path(args.config),
            dry_run=args.dry_run,
        )
    return run(Path(args.config), dry_run=args.dry_run, only=args.only)


if __name__ == "__main__":
    raise SystemExit(main())
