#!/usr/bin/env python3
"""Generate an e621 Wrapped deck from a public favorites list.

Live fetch example:
  export ART_ARCHIVE_USER_AGENT='e621-wrapped/0.1 by my_e621_name'
  python3 e621_wrapped.py --login some_public_user --output-dir tmp/e621-wrapped-some_public_user

Offline example:
  python3 e621_wrapped.py --input-json posts.json --subject sample-user --output-dir tmp/e621-wrapped-sample-user
"""

from __future__ import annotations

import argparse
import base64
import getpass
import html
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from datetime import datetime
from pathlib import Path
from urllib.parse import quote_plus, urlparse


DEFAULT_OUT = Path("tmp") / "e621-wrapped"
E621_API_ROOT = "https://e621.net"
ALLOWED_MEDIA_HOSTS = {"static1.e621.net", "static2.e621.net", "static1.e926.net", "static2.e926.net"}
REQUEST_DELAY_SECONDS = 1.1
MAX_RETRIES = 3

RATING_NAMES = {"s": "safe", "q": "questionable", "e": "explicit"}
DEFAULT_EXCLUDED_ARTISTS = {
    "conditional_dnp",
    "sound_warning",
    "third-party_edit",
    "third_party_edit",
    "avoid_posting",
    "unknown_artist",
    "anonymous_artist",
}
DEFAULT_EXCLUDED_SPECIES = {
    "mammal",
    "animalia",
    "chordata",
    "vertebrate",
}
CLUSTER_GROUPS = {
    "relationship": {
        "solo": {"solo"},
        "duo": {"duo"},
        "group energy": {"group", "threesome", "group_sex", "orgy"},
        "MF / mixed-sex": {"male/female", "hetero"},
        "M/M": {"male/male", "gay"},
        "F/F": {"female/female", "lesbian"},
    },
    "body_arrangement": {
        "male focus": {"male", "penis", "balls", "male_focus"},
        "female focus": {"female", "breasts", "vulva", "female_focus"},
        "gynomorph / transfem": {"gynomorph", "transgender", "trans_female", "dickgirl"},
        "andromorph / transmasc": {"andromorph", "trans_male", "cuntboy"},
        "intersex / herm": {"intersex", "herm", "maleherm", "ambiguous_genitalia"},
        "ambiguous / nonbinary": {"ambiguous_gender", "nonbinary", "androgynous"},
        "taur body plan": {"taur", "centaur", "felitaur", "canitaur", "dragontaur"},
        "feral body plan": {"feral", "feral_on_anthro", "feral_penetrating"},
        "multi-limb/body variation": {
            "extra_limbs",
            "multi_arm",
            "multiple_arms",
            "multi_leg",
            "multiple_legs",
            "multiple_breasts",
        },
    },
    "action": {
        "penetration": {"penetration", "sex", "vaginal", "vaginal_penetration", "anal_penetration"},
        "oral/tongue": {"oral", "tongue", "tongue_out", "licking", "fellatio", "cunnilingus"},
        "anal": {"anal", "anal_penetration"},
        "masturbation": {"masturbation", "solo_masturbation"},
        "fluids": {"cum", "semen", "ejaculation", "bodily_fluids"},
        "toys / strap-ons": {"sex_toy", "dildo", "strap-on", "strapon", "pegging"},
    },
    "motif": {
        "paws/feet": {"paw", "paws", "feet", "foot_focus", "soles", "toes"},
        "clothing/lingerie": {"clothing", "underwear", "lingerie", "stockings", "garter_belt"},
        "collars/restraints": {"collar", "choker", "leash", "restraints", "bondage"},
        "size difference": {"size_difference", "macro", "micro"},
        "public/outdoor": {"outdoors", "outside", "public"},
    },
    "format": {
        "comic/text": {"comic", "dialogue", "speech_bubble", "text"},
        "animation/video": {"animated", "video", "webm"},
        "sequence": {"sequence"},
        "reference sheet": {"reference_sheet", "character_sheet"},
    },
}
CLUSTERS = {
    name: options
    for group in CLUSTER_GROUPS.values()
    for name, options in group.items()
}
ORIENTATION_BUCKETS = {
    "solo": {"solo"},
    "MF / mixed-sex": {"male/female", "hetero"},
    "M/M": {"male/male", "gay"},
    "F/F": {"female/female", "lesbian"},
    "gynomorph / transfem": {"gynomorph", "transgender", "trans_female", "dickgirl"},
    "andromorph / transmasc": {"andromorph", "trans_male", "cuntboy"},
    "intersex / herm": {"intersex", "herm", "maleherm", "ambiguous_genitalia"},
    "ambiguous / nonbinary": {"ambiguous_gender", "nonbinary", "androgynous"},
}
RATING_CODES_BY_NAME = {value: key for key, value in RATING_NAMES.items()}


def info(message: str) -> None:
    print(f"[e621-wrapped] {message}", flush=True)


class RateLimiter:
    def __init__(self, delay: float) -> None:
        self.delay = delay
        self.last_request = 0.0

    def wait(self) -> None:
        elapsed = time.monotonic() - self.last_request
        remaining = self.delay - elapsed
        if remaining > 0:
            time.sleep(remaining)
        self.last_request = time.monotonic()

    def backoff(self, seconds: float) -> None:
        time.sleep(max(seconds, self.delay))
        self.last_request = time.monotonic()


RATE_LIMITER = RateLimiter(REQUEST_DELAY_SECONDS)


def json_dumps(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def esc(value: object) -> str:
    return html.escape(str(value), quote=True)


def pct(count: int, total: int) -> str:
    return f"{count / total * 100:.1f}%" if total else "0.0%"


def load_posts(path: Path) -> list[dict]:
    info(f"reading posts from {path}")
    payload = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(payload, dict) and isinstance(payload.get("posts"), list):
        posts = payload["posts"]
        info(f"loaded {len(posts):,} posts from JSON payload")
        return posts
    if isinstance(payload, list):
        info(f"loaded {len(payload):,} posts from JSON list")
        return payload
    raise SystemExit(f"{path} is not an e621 posts JSON payload")


def user_agent() -> str:
    value = os.environ.get("ART_ARCHIVE_USER_AGENT", "").strip()
    if not value:
        raise SystemExit(
            "Missing ART_ARCHIVE_USER_AGENT. e621 requires API clients to identify themselves.\n"
            "Example:\n"
            "  export ART_ARCHIVE_USER_AGENT='e621-wrapped/0.1 by your_e621_username'"
        )
    placeholders = {"your_e621_username", "some_public_username", "username", "your_username"}
    lowered = value.lower()
    if any(placeholder in lowered for placeholder in placeholders):
        raise SystemExit(
            "ART_ARCHIVE_USER_AGENT still contains a README placeholder. RTFM, but lovingly: "
            "replace it with your actual e621 username/contact before making requests."
        )
    return value


def build_auth_header(auth_login: str | None, api_key: str | None) -> str | None:
    if not auth_login and not api_key:
        return None
    if not auth_login or not api_key:
        raise SystemExit("Authenticated mode requires both --auth-login and an API key source.")
    token = base64.b64encode(f"{auth_login}:{api_key}".encode("utf-8")).decode("ascii")
    return f"Basic {token}"


def read_api_key(args: argparse.Namespace) -> str | None:
    sources = [bool(args.api_key_env), bool(args.api_key_stdin), bool(args.prompt_api_key)]
    if sum(sources) > 1:
        raise SystemExit("Choose only one API key source: --api-key-env, --api-key-stdin, or --prompt-api-key.")
    if args.api_key_env:
        value = os.environ.get(args.api_key_env, "").strip()
        if not value:
            raise SystemExit(f"Environment variable {args.api_key_env} is empty or unset.")
        return value
    if args.api_key_stdin:
        value = input().strip()
        if not value:
            raise SystemExit("No API key received on stdin.")
        return value
    if args.prompt_api_key:
        value = getpass.getpass("e621 API key: ").strip()
        if not value:
            raise SystemExit("No API key entered.")
        return value
    return None


def fetch_json(url: str, auth: str | None = None) -> dict:
    headers = {"User-Agent": user_agent(), "Accept": "application/json"}
    if auth:
        headers["Authorization"] = auth
    req = urllib.request.Request(url, headers=headers)
    for attempt in range(1, MAX_RETRIES + 1):
        RATE_LIMITER.wait()
        try:
            with urllib.request.urlopen(req, timeout=60) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            if exc.code == 429 and attempt < MAX_RETRIES:
                retry_after = exc.headers.get("Retry-After")
                try:
                    wait_seconds = float(retry_after) if retry_after else 60.0
                except ValueError:
                    wait_seconds = 60.0
                info(f"rate limited by e621; waiting {wait_seconds:.0f}s before retry {attempt + 1}/{MAX_RETRIES}")
                RATE_LIMITER.backoff(wait_seconds)
                continue
            raise SystemExit(f"HTTP {exc.code} fetching {url}: {body[:500]}") from exc
        except urllib.error.URLError as exc:
            raise SystemExit(f"Error fetching {url}: {exc.reason}") from exc
    raise SystemExit(f"Failed fetching {url} after {MAX_RETRIES} attempts")


def iter_e621_favorites(
    login: str | None,
    user_id: str | None,
    limit: int,
    max_pages: int | None,
    auth: str | None = None,
) -> list[dict]:
    all_posts: list[dict] = []
    page = "1"
    pages = 0
    if not login and not user_id:
        raise SystemExit("Provide --login or --user-id.")
    while True:
        if user_id:
            endpoint = "favorites.json"
            params = {"user_id": str(user_id), "limit": str(limit), "page": page}
        else:
            endpoint = "posts.json"
            params = {"tags": f"fav:{login}", "limit": str(limit), "page": page}
        url = f"{E621_API_ROOT}/{endpoint}?{urllib.parse.urlencode(params)}"
        payload = fetch_json(url, auth=auth)
        posts = payload.get("posts") or []
        if not posts:
            break
        all_posts.extend(posts)
        pages += 1
        if max_pages and pages >= max_pages:
            break
        if user_id:
            page = str(int(page) + 1)
        else:
            try:
                oldest = min(int(post["id"]) for post in posts)
            except (KeyError, TypeError, ValueError) as exc:
                raise SystemExit("e621 returned a malformed post payload while paginating") from exc
            page = f"b{oldest}"
    return all_posts


def allowed_media_url(value: object) -> str:
    if not isinstance(value, str) or not value:
        return ""
    parsed = urlparse(value)
    if parsed.scheme != "https" or parsed.hostname not in ALLOWED_MEDIA_HOSTS:
        return ""
    return value


def post_tags(post: dict) -> dict[str, list[str]]:
    return post.get("tags") or {}


def flat_tags(post: dict) -> set[str]:
    tags: set[str] = set()
    for values in post_tags(post).values():
        tags.update(str(tag) for tag in values)
    return tags


def year_of(post: dict) -> int | None:
    created = post.get("created_at")
    if not created:
        return None
    try:
        return datetime.fromisoformat(str(created).replace("Z", "+00:00")).year
    except ValueError:
        return None


def media_url(post: dict) -> str:
    sample = post.get("sample") or {}
    file_info = post.get("file") or {}
    preview = post.get("preview") or {}
    return (
        allowed_media_url(sample.get("url"))
        or allowed_media_url(file_info.get("url"))
        or allowed_media_url(preview.get("url"))
        or ""
    )


def thumb_url(post: dict) -> str:
    preview = post.get("preview") or {}
    return allowed_media_url(preview.get("url")) or media_url(post)


def score_total(post: dict) -> int:
    try:
        return int((post.get("score") or {}).get("total") or 0)
    except (TypeError, ValueError):
        return 0


def post_id_int(post: dict) -> int:
    try:
        return int(post["id"])
    except (KeyError, TypeError, ValueError) as exc:
        raise SystemExit(f"Malformed post payload: expected numeric post id, got {post.get('id')!r}") from exc


def int_field(post: dict, field: str) -> int:
    try:
        return int(post.get(field) or 0)
    except (TypeError, ValueError):
        return 0


def top_rows(counter: Counter, limit: int) -> list[list[object]]:
    return [[name, count] for name, count in counter.most_common(limit)]


def canonical_tag(value: str) -> str:
    return value.strip().lower().replace(" ", "_")


def validate_posts(posts: list[dict]) -> list[dict]:
    if not isinstance(posts, list):
        raise SystemExit("Post payload must be a JSON list or an object with a posts list.")
    valid = []
    for index, post in enumerate(posts, 1):
        if not isinstance(post, dict):
            raise SystemExit(f"Malformed post payload at index {index}: expected object, got {type(post).__name__}")
        post_id_int(post)
        tags = post.get("tags")
        if tags is not None and not isinstance(tags, dict):
            raise SystemExit(f"Malformed post payload for post {post.get('id')}: tags must be an object")
        valid.append(post)
    return valid


def representative(posts: list[dict], required: set[str] | None = None, exclude_ids: set[str] | None = None) -> dict | None:
    candidates = posts
    exclude_ids = exclude_ids or set()
    candidates = [post for post in candidates if str(post["id"]) not in exclude_ids]
    candidates = [post for post in candidates if media_url(post)]
    if required:
        candidates = [post for post in posts if required & flat_tags(post)]
        candidates = [post for post in candidates if str(post["id"]) not in exclude_ids]
        candidates = [post for post in candidates if media_url(post)]
    if not candidates:
        return None
    # Prefer high favorite count and score, but keep it deterministic.
    post = max(candidates, key=lambda item: (int_field(item, "fav_count"), score_total(item), post_id_int(item)))
    tags = flat_tags(post)
    return {
        "id": str(post["id"]),
        "url": f"https://e621.net/posts/{post['id']}",
        "image": media_url(post),
        "thumb": thumb_url(post),
        "rating": post.get("rating"),
        "score": score_total(post),
        "fav_count": int_field(post, "fav_count"),
        "artist": ", ".join(post_tags(post).get("artist") or []) or "unknown",
        "species": list(post_tags(post).get("species") or [])[:8],
        "tags": sorted(tags)[:24],
    }


def build_summary(
    posts: list[dict],
    subject: str,
    output_dir: Path,
    excluded_artists: set[str],
    excluded_species: set[str],
) -> dict:
    info("analyzing ratings, years, artists, species, tags, and representative posts")
    rating_counts = Counter(RATING_NAMES.get(post.get("rating"), post.get("rating") or "unknown") for post in posts)
    year_counts = Counter(year for post in posts if (year := year_of(post)))
    artist_counts = Counter()
    species_counts = Counter()
    character_counts = Counter()
    copyright_counts = Counter()
    general_counts = Counter()
    cluster_counts = Counter()
    cluster_group_counts = {group: Counter() for group in CLUSTER_GROUPS}
    orientation_counts = Counter()
    raw_rating_counts = Counter(post.get("rating") or "unknown" for post in posts)

    for post in posts:
        tags = post_tags(post)
        artist_counts.update(tag for tag in (tags.get("artist") or []) if canonical_tag(tag) not in excluded_artists)
        species_counts.update(tag for tag in (tags.get("species") or []) if canonical_tag(tag) not in excluded_species)
        character_counts.update(tags.get("character") or [])
        copyright_counts.update(tags.get("copyright") or [])
        general_counts.update(tags.get("general") or [])
        all_tags = flat_tags(post)
        for group, buckets in CLUSTER_GROUPS.items():
            for name, options in buckets.items():
                if all_tags & options:
                    cluster_group_counts[group][name] += 1
                    cluster_counts[name] += 1
        if all_tags & ORIENTATION_BUCKETS["gynomorph / transfem"]:
            orientation_counts["gynomorph / transfem"] += 1
        elif all_tags & ORIENTATION_BUCKETS["andromorph / transmasc"]:
            orientation_counts["andromorph / transmasc"] += 1
        elif all_tags & ORIENTATION_BUCKETS["intersex / herm"]:
            orientation_counts["intersex / herm"] += 1
        elif all_tags & ORIENTATION_BUCKETS["ambiguous / nonbinary"]:
            orientation_counts["ambiguous / nonbinary"] += 1
        elif all_tags & ORIENTATION_BUCKETS["MF / mixed-sex"]:
            orientation_counts["MF / mixed-sex"] += 1
        elif all_tags & ORIENTATION_BUCKETS["M/M"]:
            orientation_counts["M/M"] += 1
        elif all_tags & ORIENTATION_BUCKETS["F/F"]:
            orientation_counts["F/F"] += 1
        elif all_tags & ORIENTATION_BUCKETS["solo"]:
            orientation_counts["solo"] += 1

    top_posts = sorted(
        [post for post in posts if media_url(post)],
        key=lambda item: (int_field(item, "fav_count"), score_total(item), post_id_int(item)),
        reverse=True,
    )[:8]
    reps = {}
    representative_cards = []
    used_rep_ids: set[str] = set()
    representative_slots = []
    if species_counts:
        top_species = species_counts.most_common(1)[0][0]
        representative_slots.append(("top_species", f"Top species: {top_species}", posts, {top_species}))
    for group, label in [
        ("relationship", "Top relationship"),
        ("body_arrangement", "Top body lane"),
        ("action", "Top action"),
        ("motif", "Top motif"),
    ]:
        if cluster_group_counts[group]:
            top_cluster = cluster_group_counts[group].most_common(1)[0][0]
            representative_slots.append(
                (f"top_{group}", f"{label}: {top_cluster}", posts, CLUSTER_GROUPS[group][top_cluster])
            )

    for key, label, candidate_posts, required in representative_slots:
        rep = representative(candidate_posts, required, used_rep_ids)
        if rep:
            reps[key] = rep
            representative_cards.append({"key": key, "label": label, "post": rep})
            used_rep_ids.add(rep["id"])

    summary = {
        "subject": subject,
        "posts": len(posts),
        "ratings": top_rows(rating_counts, 5),
        "years": [[year, year_counts[year]] for year in sorted(year_counts)],
        "top_artists": top_rows(artist_counts, 20),
        "top_species": top_rows(species_counts, 20),
        "top_characters": top_rows(character_counts, 20),
        "top_copyrights": top_rows(copyright_counts, 20),
        "top_general": top_rows(general_counts, 30),
        "clusters": top_rows(cluster_counts, 20),
        "cluster_groups": {
            group: top_rows(counter, 20)
            for group, counter in cluster_group_counts.items()
        },
        "orientations": top_rows(orientation_counts, 10),
        "top_posts": [
            {
                "id": str(post["id"]),
                "url": f"https://e621.net/posts/{post['id']}",
                "image": media_url(post),
                "thumb": thumb_url(post),
                "rating": post.get("rating"),
                "score": score_total(post),
                "fav_count": int_field(post, "fav_count"),
                "artist": ", ".join(post_tags(post).get("artist") or []) or "unknown",
            }
            for post in top_posts
        ],
        "representatives": reps,
        "representative_cards": representative_cards,
    }
    output_dir.mkdir(parents=True, exist_ok=True)
    stats_path = output_dir / "e621-wrapped.json"
    stats_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    info(f"wrote stats JSON: {stats_path}")
    return summary


def media_extension(url: str) -> str:
    suffix = Path(urlparse(url).path).suffix.lower()
    return suffix if suffix in {".jpg", ".jpeg", ".png", ".gif", ".webp"} else ".jpg"


def download_media(url: str, out: Path) -> None:
    req = urllib.request.Request(url, headers={"User-Agent": user_agent()})
    for attempt in range(1, MAX_RETRIES + 1):
        RATE_LIMITER.wait()
        try:
            with urllib.request.urlopen(req, timeout=60) as response:
                out.write_bytes(response.read())
                return
        except urllib.error.HTTPError as exc:
            if exc.code == 429 and attempt < MAX_RETRIES:
                retry_after = exc.headers.get("Retry-After")
                try:
                    wait_seconds = float(retry_after) if retry_after else 60.0
                except ValueError:
                    wait_seconds = 60.0
                info(f"rate limited while caching media; waiting {wait_seconds:.0f}s before retry {attempt + 1}/{MAX_RETRIES}")
                RATE_LIMITER.backoff(wait_seconds)
                continue
            raise SystemExit(f"HTTP {exc.code} caching media {url}") from exc
        except urllib.error.URLError as exc:
            raise SystemExit(f"Error caching media {url}: {exc.reason}") from exc
    raise SystemExit(f"Failed caching media {url} after {MAX_RETRIES} attempts")


def cache_post_image(post: dict, output_dir: Path, label: str, cached_urls: dict[str, str]) -> None:
    url = post.get("image")
    post_id = post.get("id")
    if not url or not post_id:
        return
    if url in cached_urls:
        post["image"] = cached_urls[url]
        return
    media_dir = output_dir / "media"
    media_dir.mkdir(parents=True, exist_ok=True)
    local = media_dir / f"{label}-{post_id}{media_extension(url)}"
    if not local.exists():
        info(f"caching selected media: {local}")
        download_media(url, local)
    cached_urls[url] = local.relative_to(output_dir).as_posix()
    post["image"] = cached_urls[url]


def cache_selected_media(summary: dict, output_dir: Path) -> None:
    info("caching selected media into output folder")
    cached_urls: dict[str, str] = {}
    for index, post in enumerate((summary.get("top_posts") or [])[:1], 1):
        cache_post_image(post, output_dir, f"hero-{index:02d}", cached_urls)
    for card in summary.get("representative_cards") or []:
        post = card.get("post") or {}
        cache_post_image(post, output_dir, f"rep-{card.get('key', 'post')}", cached_urls)


def bars(rows: list[list[object]], total: int, limit: int = 8) -> str:
    rows = rows[:limit]
    max_count = max((int(count) for _name, count in rows), default=1)
    html_rows = []
    for index, (name, count) in enumerate(rows, 1):
        count = int(count)
        width = max(4, count / max_count * 100)
        html_rows.append(
            f'<li><span>{index:02d}</span><div><strong>{esc(name)}</strong>'
            f'<em>{count:,} · {pct(count, total)}</em><i style="width:{width:.2f}%"></i></div></li>'
        )
    return "\n".join(html_rows)


def year_rows(years: list[list[int]]) -> str:
    max_count = max((count for _year, count in years), default=1)
    rows = []
    for year, count in years:
        width = max(4, int(count) / max_count * 100)
        peak = " peak" if count == max_count else ""
        rows.append(
            f'<button class="year{peak}" data-year="{year}" data-count="{count}">'
            f'<b>{year}</b><i><span style="width:{width:.2f}%"></span></i><strong>{count:,}</strong></button>'
        )
    return "\n".join(rows)


def image_cards(summary: dict) -> str:
    cards = []
    representative_cards = summary.get("representative_cards")
    if not representative_cards:
        representative_cards = [
            {"label": label, "post": summary["representatives"].get(key)}
            for key, label in [
                ("most_faved", "Most faved"),
                ("canid", "Canid signal"),
                ("solo", "Solo lane"),
                ("explicit", "Explicit representative"),
            ]
        ]
    for card in representative_cards:
        label = card.get("label", "Representative")
        rep = card.get("post")
        if not rep or not rep.get("image"):
            continue
        cards.append(
            f'<a class="image-card rating-{esc(rep.get("rating"))}" href="{esc(rep["url"])}" target="_blank" rel="noreferrer">'
            f'<figure><img src="{esc(rep["image"])}" alt="{esc(label)}"></figure>'
            f'<div><span>{esc(label)}</span><strong>#{esc(rep["id"])}</strong>'
            f'<em>{esc(rep["artist"])} · {rep["fav_count"]:,} favs</em></div></a>'
        )
    return "\n".join(cards)


def top_group(summary: dict, group: str, fallback: str = "unknown") -> str:
    rows = (summary.get("cluster_groups") or {}).get(group) or []
    return rows[0][0] if rows else fallback


def soundtrack(summary: dict) -> str:
    top_species = summary["top_species"][0][0] if summary["top_species"] else "furry"
    top_action = top_group(summary, "action", "archive")
    years = sorted(summary["years"], key=lambda row: row[1], reverse=True)[:4]
    cards = []
    for year, count in years:
        query = quote_plus(f"{year} electronic club {top_species} {top_action}")
        cards.append(
            f'<a class="sound-card" href="https://music.youtube.com/search?q={query}" target="_blank" rel="noreferrer">'
            f'<b>{year}</b><span>{count:,} favorites</span><em>Open soundtrack search</em></a>'
        )
    return "\n".join(cards)


def build_html(summary: dict, output_dir: Path) -> Path:
    total = int(summary["posts"])
    subject = summary["subject"]
    top_species = summary["top_species"][0][0] if summary["top_species"] else "unknown"
    top_artist = summary["top_artists"][0][0] if summary["top_artists"] else "unknown"
    top_relationship = top_group(summary, "relationship")
    top_body = top_group(summary, "body_arrangement")
    top_action = top_group(summary, "action")
    top_motif = top_group(summary, "motif")
    top_format = top_group(summary, "format")
    peak_year = max(summary["years"], key=lambda row: row[1]) if summary["years"] else ["unknown", 0]
    hero = (summary.get("top_posts") or [{}])[0]
    share = (
        f"My e621 Wrapped: {total:,} favorites, top species {top_species}, "
        f"top relationship {top_relationship}, top action {top_action}, peak year {peak_year[0]}."
    )
    client = json.dumps({"share": share}, separators=(",", ":")).replace("</", "<\\/")
    html_doc = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>e621 Wrapped — {esc(subject)}</title>
<style>
:root {{
  color-scheme: dark;
  --bg: #071626;
  --panel: #10233a;
  --panel2: #153653;
  --ink: #f5fbff;
  --muted: #aac1d4;
  --line: rgba(245, 251, 255, .18);
  --blue: #1f8acb;
  --yellow: #f6c344;
  --orange: #f28b2e;
  --shadow: 0 28px 90px rgba(0,0,0,.42);
}}
* {{ box-sizing: border-box; }}
html {{ scroll-behavior: smooth; }}
body {{
  margin: 0;
  font-family: ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
  background:
    radial-gradient(circle at 14% 0%, rgba(31,138,203,.45), transparent 26rem),
    radial-gradient(circle at 90% 12%, rgba(246,195,68,.25), transparent 22rem),
    linear-gradient(150deg, #071626, #08101d 58%, #05090f);
  color: var(--ink);
}}
body::before {{
  content: "";
  position: fixed;
  inset: 0;
  pointer-events: none;
  opacity: .18;
  background-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='76' height='66' viewBox='0 0 76 66'%3E%3Cpath d='M19 1h38l18 32-18 32H19L1 33z' fill='none' stroke='%23f5fbff' stroke-opacity='.3'/%3E%3C/svg%3E");
  mask-image: linear-gradient(to bottom, black, transparent 80%);
}}
.topbar {{
  position: fixed;
  z-index: 20;
  top: max(12px, env(safe-area-inset-top));
  left: 50%;
  transform: translateX(-50%);
  width: min(720px, calc(100vw - 24px));
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 12px;
  padding: 10px 12px;
  border: 1px solid var(--line);
  border-radius: 999px;
  background: rgba(7, 22, 38, .86);
  box-shadow: var(--shadow);
  backdrop-filter: blur(18px);
}}
.brand {{ display:flex; align-items:center; gap:10px; font-weight:900; min-width:0; }}
.hex {{
  width: 30px; height: 34px;
  clip-path: polygon(25% 0,75% 0,100% 50%,75% 100%,25% 100%,0 50%);
  background: linear-gradient(135deg, var(--yellow), var(--orange));
  flex: 0 0 auto;
}}
.brand span {{ white-space: nowrap; overflow:hidden; text-overflow:ellipsis; }}
.toggle {{
  min-height: 44px;
  display: inline-flex;
  align-items:center;
  gap:9px;
  color: var(--muted);
  font-size:13px;
  font-weight:850;
  cursor:pointer;
}}
.toggle input {{ position:absolute; opacity:0; }}
.switch {{ width:50px; height:30px; border-radius:999px; background:#29445d; padding:3px; }}
.switch::after {{ content:""; display:block; width:24px; height:24px; border-radius:50%; background:var(--ink); transition:transform .16s ease; }}
body.lewd .switch {{ background:var(--yellow); }}
body.lewd .switch::after {{ transform:translateX(20px); }}
.deck {{ height:100svh; overflow-y:auto; scroll-snap-type:y mandatory; }}
.slide {{ min-height:100svh; scroll-snap-align:start; display:grid; place-items:center; padding:92px 16px 32px; }}
.card {{
  width:min(430px, 100%);
  min-height:min(760px, calc(100svh - 124px));
  position:relative;
  overflow:hidden;
  border:1px solid var(--line);
  border-radius:26px;
  background: linear-gradient(145deg, rgba(21,54,83,.97), rgba(8,16,29,.97));
  box-shadow: var(--shadow);
  padding:24px;
}}
.card::after {{
  content:"";
  position:absolute;
  right:-54px; bottom:-54px;
  width:170px; height:148px;
  clip-path: polygon(25% 0,75% 0,100% 50%,75% 100%,25% 100%,0 50%);
  border:2px solid rgba(246,195,68,.28);
}}
.card > * {{ position:relative; z-index:1; }}
.eyebrow {{ margin:0 0 16px; color:var(--yellow); font-size:12px; font-weight:950; letter-spacing:.08em; text-transform:uppercase; }}
h1,h2,h3 {{ margin:0; letter-spacing:-.035em; text-wrap:balance; }}
h1 {{ font-size:clamp(54px, 17vw, 82px); line-height:.82; }}
h2 {{ font-size:clamp(38px, 11vw, 64px); line-height:.9; }}
p {{ color:var(--muted); font-size:17px; line-height:1.45; }}
.hero {{ display:flex; flex-direction:column; justify-content:space-between; gap:22px; }}
.media {{ display:block; border:1px solid var(--line); border-radius:20px; overflow:hidden; background:#06101d; margin-top:16px; }}
.media img, .image-card img {{ width:100%; aspect-ratio:4/3; object-fit:cover; display:block; filter: blur(18px) saturate(.75) brightness(.75); transform:scale(1.04); transition:filter .16s ease, transform .16s ease; }}
body.lewd .media img, body.lewd .image-card img {{ filter:none; transform:none; }}
.stats {{ display:grid; grid-template-columns:1fr 1fr; gap:12px; margin-top:22px; }}
.stat {{ min-height:104px; padding:14px; border:1px solid var(--line); border-radius:16px; background:rgba(245,251,255,.06); }}
.stat strong {{ display:block; color:var(--yellow); font-size:30px; line-height:.95; font-variant-numeric:tabular-nums; }}
.stat span {{ color:var(--muted); font-size:13px; font-weight:800; }}
.bars {{ display:grid; gap:10px; list-style:none; padding:0; margin:22px 0 0; }}
.bars li {{ display:grid; grid-template-columns:36px 1fr; gap:10px; align-items:center; }}
.bars li > span {{ color:var(--yellow); font-weight:950; font-variant-numeric:tabular-nums; }}
.bars div {{ display:grid; gap:7px; min-width:0; }}
.bars div strong {{ overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }}
.bars em {{ color:var(--muted); font-style:normal; font-size:12px; font-weight:820; }}
.bars i {{ display:block; height:10px; border-radius:999px; background:linear-gradient(90deg, var(--blue), var(--yellow)); min-width:4px; }}
.year-list {{ display:grid; grid-template-columns:repeat(2, minmax(0, 1fr)); gap:7px; margin-top:18px; }}
.year {{ min-height:36px; display:grid; grid-template-columns:42px 1fr 36px; gap:7px; align-items:center; border:0; border-radius:10px; padding:6px 8px; color:var(--ink); background:rgba(245,251,255,.06); cursor:pointer; }}
.year b,.year strong {{ font-size:12px; font-variant-numeric:tabular-nums; }}
.year i {{ height:9px; border-radius:999px; background:rgba(245,251,255,.14); overflow:hidden; }}
.year span {{ display:block; height:100%; border-radius:inherit; background:var(--blue); }}
.year.peak span {{ background:var(--yellow); }}
#year-readout {{ color:var(--yellow); font-weight:850; min-height:22px; font-size:14px; }}
.images {{
  display:flex;
  flex-direction:column;
  align-items:center;
  gap:0;
  width:min(390px, 100%);
  margin:16px auto 0;
  padding:8px 0 4px;
}}
.image-card-shell {{ display:flex; flex-direction:column; justify-content:center; padding:18px; }}
.image-card-shell::after {{ display:none; }}
.image-card-shell h2 {{ font-size:clamp(30px, 8vw, 52px); }}
.image-card-shell .eyebrow {{ margin-bottom:10px; }}
.image-card-shell .images {{ margin-top:12px; }}
.image-card {{
  width:min(340px, 100%);
  display:flex;
  align-items:center;
  justify-content:center;
  gap:0;
  color:var(--ink);
  text-decoration:none;
}}
.image-card + .image-card {{ margin-top:-12px; }}
.image-card:nth-child(odd) {{ margin-right:auto; }}
.image-card:nth-child(even) {{ flex-direction:row-reverse; margin-left:auto; }}
.image-card figure {{
  position:relative;
  z-index:2;
  flex:0 0 auto;
  width:104px;
  aspect-ratio:1;
  margin:0;
  clip-path: polygon(25% 0,75% 0,100% 50%,75% 100%,25% 100%,0 50%);
  background:var(--yellow);
  padding:3px;
  box-shadow:0 14px 34px rgba(0,0,0,.34);
}}
.image-card img {{
  aspect-ratio:1;
  clip-path: polygon(25% 0,75% 0,100% 50%,75% 100%,25% 100%,0 50%);
}}
.image-card div {{
  min-width:0;
  width:min(190px, calc(100% - 96px));
  margin-left:-12px;
  padding:10px 12px 10px 22px;
  border:1px solid var(--line);
  border-radius:10px;
  clip-path:polygon(10px 0,100% 0,100% 100%,10px 100%,0 50%);
  background:linear-gradient(135deg, rgba(7,22,38,.72), rgba(21,54,83,.74));
  box-shadow:0 14px 30px rgba(0,0,0,.24);
  backdrop-filter:blur(12px);
}}
.image-card:nth-child(even) div {{
  margin-left:0;
  margin-right:-12px;
  padding:10px 22px 10px 12px;
  clip-path:polygon(0 0,calc(100% - 10px) 0,100% 50%,calc(100% - 10px) 100%,0 100%);
  text-align:right;
}}
.image-card span {{ color:var(--yellow); font-size:11px; font-weight:950; letter-spacing:.06em; text-transform:uppercase; }}
.image-card strong {{ display:block; margin-top:4px; font-size:17px; }}
.image-card em {{
  display:-webkit-box;
  margin-top:4px;
  color:var(--muted);
  font-style:normal;
  font-size:12px;
  line-height:1.25;
  overflow:hidden;
  -webkit-box-orient:vertical;
  -webkit-line-clamp:2;
}}
.sound-grid {{ display:grid; gap:12px; margin-top:22px; }}
.sound-card {{ min-height:86px; display:grid; gap:4px; padding:16px; border:1px solid var(--line); border-radius:18px; background:rgba(245,251,255,.06); color:var(--ink); text-decoration:none; }}
.sound-card b {{ color:var(--yellow); font-size:28px; line-height:1; }}
.sound-card span {{ font-weight:850; }}
.sound-card em {{ color:var(--muted); font-size:13px; font-style:normal; }}
.share {{ margin-top:22px; padding:18px; border:1px dashed rgba(246,195,68,.55); border-radius:18px; background:rgba(245,251,255,.06); line-height:1.4; }}
.share-note {{ margin:12px 0 0; color:var(--muted); font-size:13px; line-height:1.35; }}
.copy {{ width:100%; min-height:48px; margin-top:14px; border:0; border-radius:999px; background:var(--yellow); color:#071626; font-weight:950; cursor:pointer; }}
.progress {{ position:fixed; left:50%; bottom:max(12px, env(safe-area-inset-bottom)); transform:translateX(-50%); z-index:20; width:min(360px, calc(100vw - 32px)); height:6px; border-radius:999px; background:rgba(245,251,255,.16); overflow:hidden; }}
.progress i {{ display:block; height:100%; width:0%; background:linear-gradient(90deg, var(--blue), var(--yellow)); }}
.toast {{ position:fixed; left:50%; bottom:32px; transform:translate(-50%,10px); opacity:0; z-index:30; padding:12px 16px; border-radius:999px; background:var(--yellow); color:#071626; font-weight:950; transition:.14s ease; }}
.toast.show {{ opacity:1; transform:translate(-50%,0); }}
@media (min-width:760px) {{
  .card {{ width:min(760px, 92vw); }}
  .hero {{ display:grid; grid-template-columns:1fr .82fr; align-items:center; }}
  .media img {{ aspect-ratio:1; }}
  .images {{
    width:min(620px, 100%);
    margin-top:18px;
    padding-block:4px;
  }}
  .image-card {{
    width:min(430px, 100%);
  }}
  .image-card + .image-card {{ margin-top:-18px; }}
  .image-card:nth-child(odd) {{ margin-left:42px; }}
  .image-card:nth-child(even) {{ margin-right:42px; }}
  .image-card figure {{ width:126px; }}
  .image-card div {{
    width:228px;
    padding-block:12px;
  }}
  .image-card span {{ font-size:10px; }}
  .image-card strong {{ font-size:18px; }}
  .sound-grid {{ grid-template-columns:repeat(2, 1fr); }}
}}
@media (prefers-reduced-motion: reduce) {{ *, *::before, *::after {{ scroll-behavior:auto !important; transition:none !important; }} }}
</style>
</head>
<body>
<header class="topbar"><div class="brand"><i class="hex"></i><span>e621 Wrapped</span></div><label class="toggle"><input id="lewd" type="checkbox"><span>Lewd mode</span><i class="switch"></i></label></header>
<main class="deck" id="deck">
<section class="slide"><article class="card hero"><div><p class="eyebrow">Public favorites recap</p><h1>{esc(subject)} has a type.</h1><p>{total:,} public favorites, filtered through the blue-and-yellow hexagon machine.</p><div class="stats"><div class="stat"><strong>{total:,}</strong><span>favorites</span></div><div class="stat"><strong>{esc(top_species)}</strong><span>top species</span></div><div class="stat"><strong>{esc(top_artist)}</strong><span>top artist</span></div><div class="stat"><strong>{esc(peak_year[0])}</strong><span>peak year</span></div></div></div><div><a class="media" href="{esc(hero.get("url", "#"))}" target="_blank" rel="noreferrer"><img src="{esc(hero.get("image", ""))}" alt="Most faved representative"></a><p>Images are blurred until Lewd mode is enabled. Tap images to open the source post.</p></div></article></section>
<section class="slide"><article class="card"><p class="eyebrow">Rating split</p><h2>The archive starts with the warning label.</h2><ul class="bars">{bars(summary["ratings"], total, 5)}</ul></article></section>
<section class="slide"><article class="card"><p class="eyebrow">Species lanes</p><h2>{esc(top_species)} takes the hex.</h2><ul class="bars">{bars(summary["top_species"], total, 8)}</ul></article></section>
<section class="slide"><article class="card"><p class="eyebrow">Artists</p><h2>{esc(top_artist)} is the signature on the wall.</h2><ul class="bars">{bars(summary["top_artists"], total, 8)}</ul></article></section>
<section class="slide"><article class="card"><p class="eyebrow">Relationship shape</p><h2>{esc(top_relationship)} is the house style.</h2><ul class="bars">{bars(summary["cluster_groups"].get("relationship", []), total, 8)}</ul></article></section>
<section class="slide"><article class="card"><p class="eyebrow">Body arrangement</p><h2>{esc(top_body)} keeps recurring.</h2><ul class="bars">{bars(summary["cluster_groups"].get("body_arrangement", []), total, 8)}</ul></article></section>
<section class="slide"><article class="card"><p class="eyebrow">Action families</p><h2>{esc(top_action)} is doing numbers.</h2><ul class="bars">{bars(summary["cluster_groups"].get("action", []), total, 8)}</ul></article></section>
<section class="slide"><article class="card"><p class="eyebrow">Motifs</p><h2>{esc(top_motif)} is the recurring bit.</h2><ul class="bars">{bars(summary["cluster_groups"].get("motif", []), total, 8)}</ul></article></section>
<section class="slide"><article class="card"><p class="eyebrow">Format tells</p><h2>{esc(top_format)} changes the vibe.</h2><ul class="bars">{bars(summary["cluster_groups"].get("format", []), total, 8)}</ul></article></section>
<section class="slide"><article class="card"><p class="eyebrow">Time capsule</p><h2>{esc(peak_year[0])} was the loudest year.</h2><div class="year-list">{year_rows(summary["years"])}</div><p id="year-readout">Tap a year for the count.</p></article></section>
<section class="slide"><article class="card image-card-shell"><p class="eyebrow">Representative posts</p><h2>Receipts, but make them hexagonal.</h2><div class="images">{image_cards(summary)}</div></article></section>
<section class="slide"><article class="card"><p class="eyebrow">Soundtrack cards</p><h2>Open the era playlist.</h2><p>Clickable YouTube Music searches based on peak years and top tags.</p><div class="sound-grid">{soundtrack(summary)}</div></article></section>
<section class="slide"><article class="card"><p class="eyebrow">Sharebait</p><h2>Make someone else expose their hexagon.</h2><div class="share" id="share">{esc(share)}</div><p class="share-note">Want their version? Send them the Python script, not your generated output folder or raw posts JSON.</p><button class="copy" id="copy">Copy summary</button></article></section>
</main>
<div class="progress"><i id="progress"></i></div><div class="toast" id="toast">Copied.</div>
<script id="data" type="application/json">{client}</script>
<script>
(function(){{
 var body=document.body, deck=document.getElementById("deck"), progress=document.getElementById("progress"), toast=document.getElementById("toast");
 document.getElementById("lewd").addEventListener("change", function(event) {{ body.classList.toggle("lewd", event.target.checked); }});
 deck.addEventListener("scroll", function() {{ var max=deck.scrollHeight-deck.clientHeight; progress.style.width=(max>0?deck.scrollTop/max*100:0).toFixed(2)+"%"; }}, {{passive:true}});
 document.querySelectorAll(".year").forEach(function(button) {{ button.addEventListener("click", function() {{ document.getElementById("year-readout").textContent=button.dataset.year + ": " + Number(button.dataset.count).toLocaleString() + " favorites."; }}); }});
 document.getElementById("copy").addEventListener("click", async function() {{ try {{ await navigator.clipboard.writeText(document.getElementById("share").textContent); }} catch(e) {{}} toast.classList.add("show"); setTimeout(function(){{toast.classList.remove("show")}}, 1300); }});
}}());
</script>
</body>
</html>"""
    out = output_dir / "index.html"
    out.write_text(html_doc, encoding="utf-8")
    info(f"wrote deck HTML: {out}")
    return out


def fetch_posts(args: argparse.Namespace) -> list[dict]:
    if args.input_json:
        return load_posts(args.input_json)
    if not args.login and not args.user_id:
        raise SystemExit(
            "Provide one input source: --login PUBLIC_USERNAME, --user-id PUBLIC_USER_ID, "
            "or --input-json posts.json"
        )
    if not os.environ.get("ART_ARCHIVE_USER_AGENT"):
        raise SystemExit(
            "Missing ART_ARCHIVE_USER_AGENT. e621 requires API clients to identify themselves.\n"
            "Example:\n"
            "  export ART_ARCHIVE_USER_AGENT='e621-wrapped/0.1 by your_e621_username'"
        )
    has_key_source = bool(args.api_key_env or args.api_key_stdin or args.prompt_api_key)
    if has_key_source and not args.auth_login:
        raise SystemExit("An API key was provided, but --auth-login is missing.")
    if args.auth_login and not has_key_source:
        raise SystemExit("Authenticated mode needs an API key source: --api-key-env NAME, --api-key-stdin, or --prompt-api-key.")
    api_key = read_api_key(args)
    auth = build_auth_header(args.auth_login, api_key)
    who = f"user_id:{args.user_id}" if args.user_id else f"fav:{args.login}"
    page_note = f", max_pages={args.max_pages}" if args.max_pages else ""
    auth_note = ", authenticated" if auth else ", public/unauthenticated"
    info(f"fetching favorites from e621 ({who}, page_size={args.limit}{page_note}{auth_note})")
    posts = iter_e621_favorites(args.login, args.user_id, args.limit, args.max_pages, auth=auth)
    info(f"fetched {len(posts):,} posts")
    return posts


def confirm_output_dir(output_dir: Path, force: bool) -> None:
    targets = [output_dir / "index.html", output_dir / "e621-wrapped.json", output_dir / "posts.json", output_dir / "media"]
    existing = [path for path in targets if path.exists()]
    if not existing or force:
        return
    names = ", ".join(str(path) for path in existing)
    if not os.isatty(0):
        raise SystemExit(f"Output already exists ({names}). Re-run with --force to overwrite.")
    answer = input(f"Output already exists ({names}). Overwrite generated files? [y/N] ").strip().lower()
    if answer not in {"y", "yes"}:
        raise SystemExit("Aborted without overwriting output.")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Generate a static e621 Wrapped slide deck from public favorites.",
        epilog=(
            "Live fetch example:\n"
            "  export ART_ARCHIVE_USER_AGENT='e621-wrapped/0.1 by my_e621_name'\n"
            "  python3 e621_wrapped.py --login some_public_user --output-dir tmp/e621-wrapped-some_public_user\n\n"
            "Offline example:\n"
            "  python3 e621_wrapped.py --input-json posts.json --subject sample-user --output-dir tmp/e621-wrapped-sample-user"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--login", help="e621 username to fetch, using the public fav:USERNAME search")
    parser.add_argument("--user-id", help="e621 user id to fetch through favorites.json")
    parser.add_argument("--input-json", type=Path, help="Existing e621 posts JSON/list for offline generation")
    parser.add_argument("--auth-login", help="Optional e621 username for authenticated requests")
    parser.add_argument(
        "--api-key-env",
        metavar="NAME",
        help="Read the e621 API key from environment variable NAME for authenticated requests",
    )
    parser.add_argument(
        "--api-key-stdin",
        action="store_true",
        help="Read the e621 API key from stdin for authenticated requests",
    )
    parser.add_argument(
        "--prompt-api-key",
        action="store_true",
        help="Prompt securely for the e621 API key for authenticated requests",
    )
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUT, help=f"Output folder (default: {DEFAULT_OUT})")
    parser.add_argument("--limit", type=int, default=320, help="e621 API page size for live fetches (default: 320)")
    parser.add_argument("--max-pages", type=int, help="Stop after this many API pages; useful for testing")
    parser.add_argument("--subject", help="Display name; defaults to login/user-id/input filename")
    parser.add_argument("--save-posts", action="store_true", help="Also write raw scoped posts.json into the output folder")
    parser.add_argument("--force", action="store_true", help="Overwrite an existing generated output directory without prompting")
    parser.add_argument(
        "--exclude-artist",
        action="append",
        default=[],
        help="Additional artist tag to hide from Wrapped artist rankings; may be repeated",
    )
    parser.add_argument(
        "--include-policy-artists",
        action="store_true",
        help="Do not hide default non-artist/provenance tags like sound_warning and conditional_dnp",
    )
    parser.add_argument(
        "--exclude-species",
        action="append",
        default=[],
        help="Additional species tag to hide from Wrapped species rankings; may be repeated",
    )
    parser.add_argument(
        "--include-generic-species",
        action="store_true",
        help="Do not hide default broad taxonomy tags like mammal",
    )
    args = parser.parse_args()

    info("starting")
    posts = fetch_posts(args)
    posts = validate_posts(posts)
    subject = args.subject or args.login or args.user_id or args.input_json.stem
    info(f"deck subject: {subject}")
    confirm_output_dir(args.output_dir, args.force)
    args.output_dir.mkdir(parents=True, exist_ok=True)
    if args.save_posts:
        posts_path = args.output_dir / "posts.json"
        posts_path.write_text(json_dumps({"posts": posts}), encoding="utf-8")
        info(f"wrote raw scoped posts JSON: {posts_path}")
    else:
        stale_posts = args.output_dir / "posts.json"
        if stale_posts.exists():
            stale_posts.unlink()
            info(f"removed stale raw posts JSON: {stale_posts}")
    excluded_artists = set() if args.include_policy_artists else set(DEFAULT_EXCLUDED_ARTISTS)
    excluded_artists.update(canonical_tag(tag) for tag in args.exclude_artist)
    if excluded_artists:
        info(f"hiding {len(excluded_artists)} non-artist/provenance artist tags from rankings")
    excluded_species = set() if args.include_generic_species else set(DEFAULT_EXCLUDED_SPECIES)
    excluded_species.update(canonical_tag(tag) for tag in args.exclude_species)
    if excluded_species:
        info(f"hiding {len(excluded_species)} broad taxonomy species tags from rankings")
    summary = build_summary(posts, subject, args.output_dir, excluded_artists, excluded_species)
    cache_selected_media(summary, args.output_dir)
    (args.output_dir / "e621-wrapped.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    info(f"updated stats JSON with cached media paths: {args.output_dir / 'e621-wrapped.json'}")
    html_path = build_html(summary, args.output_dir)
    info("done")
    print()
    print("Generated e621 Wrapped:")
    print(f"  Posts: {len(posts):,}")
    print(f"  Stats: {args.output_dir / 'e621-wrapped.json'}")
    print(f"  HTML:  {html_path}")
    if args.save_posts:
        print(f"  Raw:   {args.output_dir / 'posts.json'}")
    print(f"  Open:  {html_path.resolve().as_uri()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
