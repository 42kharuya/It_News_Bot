from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from html import unescape
from html.parser import HTMLParser
from pathlib import Path
from typing import Iterable

JST = timezone(timedelta(hours=9))


@dataclass(frozen=True)
class Config:
	discord_webhook_url: str
	rss_url: str
	max_items: int
	hours_window: int
	state_path: Path
	dry_run: bool
	include_summary: bool
	summary_chars: int


def _env_int(name: str, default: int, *, min_value: int = 1, max_value: int | None = None) -> int:
	raw = os.getenv(name)
	if raw is None or raw.strip() == "":
		value = default
	else:
		try:
			value = int(raw)
		except ValueError as exc:
			raise ValueError(f"{name} must be an integer: {raw!r}") from exc

	if value < min_value:
		raise ValueError(f"{name} must be >= {min_value}: {value}")
	if max_value is not None and value > max_value:
		raise ValueError(f"{name} must be <= {max_value}: {value}")
	return value


def load_config() -> Config:
	dry_run = os.getenv("DRY_RUN", "").strip().lower() in {"1", "true", "yes", "y"}

	webhook = os.getenv("DISCORD_WEBHOOK_URL", "").strip()
	if not webhook and not dry_run:
		raise RuntimeError("DISCORD_WEBHOOK_URL is required (Discord webhook URL)")

	rss_url = os.getenv("ITMEDIA_RSS_URL", "https://rss.itmedia.co.jp/rss/2.0/news_bursts.xml").strip()
	max_items = _env_int("MAX_ITEMS", 5, min_value=1, max_value=20)
	hours_window = _env_int("HOURS_WINDOW", 4, min_value=1, max_value=24)
	state_path = Path(os.getenv("STATE_PATH", ".state/itmedia_state.json")).expanduser()
	include_summary = os.getenv("INCLUDE_SUMMARY", "1").strip().lower() in {"1", "true", "yes", "y"}
	summary_chars = _env_int("SUMMARY_CHARS", 140, min_value=40, max_value=500)
	return Config(
		discord_webhook_url=webhook,
		rss_url=rss_url,
		max_items=max_items,
		hours_window=hours_window,
		state_path=state_path,
		dry_run=dry_run,
		include_summary=include_summary,
		summary_chars=summary_chars,
	)


class _HTMLTextExtractor(HTMLParser):
	def __init__(self) -> None:
		super().__init__()
		self._parts: list[str] = []

	def handle_data(self, data: str) -> None:
		if data:
			self._parts.append(data)

	def text(self) -> str:
		return "".join(self._parts)


_WS_RE = re.compile(r"\s+")


def _strip_html(value: str) -> str:
	extractor = _HTMLTextExtractor()
	extractor.feed(value)
	extractor.close()
	return extractor.text()


def _normalize_text(value: str) -> str:
	value = unescape(value)
	value = _WS_RE.sub(" ", value).strip()
	return value


def _truncate(value: str, max_chars: int) -> str:
	if len(value) <= max_chars:
		return value
	if max_chars <= 1:
		return value[:max_chars]
	return value[: max_chars - 1].rstrip() + "…"


def _entry_summary(entry: dict) -> str:
	raw = (entry.get("summary") or entry.get("description") or "").strip()
	if not raw:
		return ""
	return _normalize_text(_strip_html(raw))


def _parse_rss_datetime(entry: dict) -> datetime | None:
	# feedparser provides *_parsed as time.struct_time in UTC.
	for key in ("published_parsed", "updated_parsed"):
		t = entry.get(key)
		if t is not None:
			return datetime(*t[:6], tzinfo=timezone.utc)
	return None


def _entry_id(entry: dict) -> str:
	return (entry.get("id") or entry.get("guid") or entry.get("link") or "").strip()


def _load_state(path: Path) -> dict:
	try:
		data = json.loads(path.read_text(encoding="utf-8"))
		if not isinstance(data, dict):
			return {}
		return data
	except FileNotFoundError:
		return {}
	except json.JSONDecodeError:
		return {}


def _save_state(path: Path, state: dict) -> None:
	path.parent.mkdir(parents=True, exist_ok=True)
	path.write_text(json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")


def _iso_to_dt(value: str | None) -> datetime | None:
	if not value:
		return None
	try:
		# Always store in ISO8601 with timezone.
		return datetime.fromisoformat(value)
	except ValueError:
		return None


def _dt_to_iso(dt: datetime) -> str:
	if dt.tzinfo is None:
		dt = dt.replace(tzinfo=timezone.utc)
	return dt.isoformat()


def fetch_entries(rss_url: str) -> tuple[str, list[dict]]:
	import feedparser

	parsed = feedparser.parse(rss_url)
	if getattr(parsed, "bozo", False):
		# bozo_exception might exist; keep message concise.
		exc = getattr(parsed, "bozo_exception", None)
		raise RuntimeError(f"Failed to parse RSS: {exc!r}")

	feed_title = (parsed.feed.get("title") or "ITmedia").strip()
	entries = list(parsed.entries or [])
	return feed_title, entries


def select_new_entries(
	entries: Iterable[dict],
	*,
	posted_ids: set[str],
	last_published: datetime | None,
	now: datetime,
	hours_window: int,
) -> list[dict]:
	window_start = now - timedelta(hours=hours_window)

	candidates: list[tuple[datetime, dict]] = []
	for entry in entries:
		entry_id = _entry_id(entry)
		if not entry_id or entry_id in posted_ids:
			continue

		published = _parse_rss_datetime(entry)
		if published is None:
			continue

		if last_published is not None:
			if published <= last_published:
				continue
		else:
			# First run: avoid blasting the entire feed.
			if published < window_start:
				continue

		candidates.append((published, entry))

	candidates.sort(key=lambda x: x[0])
	return [e for _, e in candidates]


def _chunk_messages(lines: list[str], *, max_chars: int = 1900) -> list[str]:
	chunks: list[str] = []
	buf: list[str] = []
	size = 0

	for line in lines:
		# +1 for newline
		inc = len(line) + 1
		if buf and size + inc > max_chars:
			chunks.append("\n".join(buf).rstrip())
			buf = []
			size = 0
		buf.append(line)
		size += inc

	if buf:
		chunks.append("\n".join(buf).rstrip())
	return chunks


def build_discord_messages(
	feed_title: str,
	entries: list[dict],
	*,
	now: datetime,
	include_summary: bool,
	summary_chars: int,
) -> list[str]:
	header = f"[ITmedia] {feed_title} / {now.astimezone(JST):%Y-%m-%d %H:%M} JST"

	lines: list[str] = [header]
	for entry in entries:
		title = (entry.get("title") or "(no title)").strip()
		link = (entry.get("link") or "").strip()
		published = _parse_rss_datetime(entry)
		published_jst = published.astimezone(JST) if published else None
		published_str = f"{published_jst:%Y-%m-%d %H:%M} JST" if published_jst else ""

		summary = ""
		if include_summary:
			summary = _truncate(_entry_summary(entry), summary_chars)

		# Discord message readability: 1 item = 3 lines
		lines.append(f"- {title}")
		if link:
			lines.append(f"  {link}")
		if summary:
			lines.append(f"  要約: {summary}")
		if published_str:
			lines.append(f"  {published_str}")

	# If only header, no message.
	if len(lines) == 1:
		return []

	# Keep chunks under Discord 2000 chars.
	return _chunk_messages(lines, max_chars=1900)


def post_to_discord(webhook_url: str, content: str) -> None:
	import requests

	# Basic webhook post. If Discord returns error, fail the run.
	resp = requests.post(webhook_url, json={"content": content}, timeout=30)
	if resp.status_code >= 400:
		raise RuntimeError(f"Discord webhook failed: {resp.status_code} {resp.text[:300]!r}")


def main() -> int:
	config = load_config()
	now = datetime.now(timezone.utc)

	state = _load_state(config.state_path)
	posted_ids = set(state.get("posted_ids") or [])
	last_published = _iso_to_dt(state.get("last_published"))

	feed_title, entries = fetch_entries(config.rss_url)
	new_entries = select_new_entries(
		entries,
		posted_ids=posted_ids,
		last_published=last_published,
		now=now,
		hours_window=config.hours_window,
	)

	if not new_entries:
		# Still update "last_checked" for debugging.
		state["last_checked"] = _dt_to_iso(now)
		_save_state(config.state_path, state)
		print("No new entries")
		return 0

	# Limit count (after sorting oldest->newest so the newest are not skipped by dedupe).
	if len(new_entries) > config.max_items:
		new_entries = new_entries[-config.max_items :]

	messages = build_discord_messages(
		feed_title,
		new_entries,
		now=now,
		include_summary=config.include_summary,
		summary_chars=config.summary_chars,
	)
	if not messages:
		print("No messages to send")
		return 0

	if config.dry_run:
		print("DRY_RUN enabled. Would send messages:\n")
		for msg in messages:
			print(msg)
			print("\n---\n")
	else:
		for msg in messages:
			post_to_discord(config.discord_webhook_url, msg)

	# Update state
	newest_pub = max((_parse_rss_datetime(e) for e in new_entries), default=None)
	if newest_pub is not None:
		state["last_published"] = _dt_to_iso(newest_pub)

	for entry in new_entries:
		entry_id = _entry_id(entry)
		if entry_id:
			posted_ids.add(entry_id)

	# Keep state bounded
	state["posted_ids"] = list(sorted(posted_ids))[-300:]
	state["last_checked"] = _dt_to_iso(now)
	state["rss_url"] = config.rss_url
	_save_state(config.state_path, state)

	print(f"Sent {len(new_entries)} entries in {len(messages)} message(s)")
	return 0


if __name__ == "__main__":
	raise SystemExit(main())
