"""Show the current line of the song playing in Spotify as Discord Rich Presence.

    python lyrics_rpc.py             run it
    python lyrics_rpc.py --dry-run   print to the console, never touch Discord
"""

import argparse
import asyncio
import bisect
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from pypresence import Presence
from pypresence.exceptions import InvalidID, ServerError
from pypresence.types import ActivityType, StatusDisplayType
from winrt.windows.media.control import (
    GlobalSystemMediaTransportControlsSessionManager as SessionManager,
    GlobalSystemMediaTransportControlsSessionPlaybackStatus as PlaybackStatus,
)

# Set this to your own application ID before publishing a release, so people who
# download it need no setup. It is a public identifier, not a secret.
DEFAULT_CLIENT_ID = ""

FROZEN = getattr(sys, "frozen", False)  # True inside the built .exe
CONFIG_PATH = Path(sys.executable if FROZEN else __file__).with_name("config.json")
DEFAULTS = {"discord_client_id": "", "lyrics_offset_seconds": 0.5, "show_album_art": True}
USER_AGENT = "spotify-lyrics-rpc/1.0"
POLL_SECONDS = 0.25
RETRY_SECONDS = 30  # after a network failure
RECONNECT_SECONDS = 15  # while Discord is closed
MAX_DURATION_GAP = 3  # a bigger gap means a different edit, so timings would be off

# Discord allows 5 presence updates per 20 seconds.
RATE_COUNT, RATE_WINDOW = 5, 20.0


def log(message):
    print(f"[{time.strftime('%H:%M:%S')}] {message}", flush=True)


# ---------------------------------------------------------------- Spotify

@dataclass(frozen=True)
class Track:
    title: str
    artist: str
    album: str
    duration: int


async def read_spotify(manager):
    """Return (track, position in seconds), or None if nothing is playing."""
    for session in manager.get_sessions():
        if "spotify" not in session.source_app_user_model_id.lower():
            continue
        if session.get_playback_info().playback_status != PlaybackStatus.PLAYING:
            return None
        media = await session.try_get_media_properties_async()
        # Ads have no artist, or are titled "Advertisement".
        if not media.title or not media.artist or media.title == "Advertisement":
            return None
        timeline = session.get_timeline_properties()
        duration = timeline.end_time.total_seconds()
        # Spotify reports its position every few seconds; fill in the time since.
        age = (datetime.now(timezone.utc) - timeline.last_updated_time).total_seconds()
        position = timeline.position.total_seconds() + max(age, 0)
        if duration:
            position = min(position, duration)
        track = Track(media.title, media.artist, media.album_title, round(duration))
        return track, position
    return None


# ---------------------------------------------------------------- Lyrics

TIMESTAMP = re.compile(r"\[(\d+):(\d+(?:\.\d+)?)\]")
WORD_TIMESTAMP = re.compile(r"<\d+:\d+(?:\.\d+)?>")


def parse_lrc(text):
    """Turn LRC text into a sorted list of (seconds, line)."""
    lines = []
    for raw in text.splitlines():
        stamps = TIMESTAMP.findall(raw)
        words = " ".join(WORD_TIMESTAMP.sub("", TIMESTAMP.sub("", raw)).split())
        lines += [(int(m) * 60 + float(s), words) for m, s in stamps]
    return sorted(lines, key=lambda line: line[0])


def line_at(lines, position):
    """The line being sung, or "" before the first line and in breaks."""
    index = bisect.bisect_right(lines, position, key=lambda line: line[0]) - 1
    return lines[index][1] if index >= 0 else ""


def simplify(title):
    """Drop "(feat. X)" and " - Remastered 2011" style suffixes."""
    title = re.sub(r"\s*[(\[](?:feat|ft|with)\b.*?[)\]]", "", title, flags=re.I)
    return re.sub(r"\s+-\s+.*(?:remaster|version|edit|mono|stereo).*$", "", title, flags=re.I)


def get_json(url, params):
    request = urllib.request.Request(
        f"{url}?{urllib.parse.urlencode(params)}", headers={"User-Agent": USER_AGENT}
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return None
        raise


def fetch_lyrics(track):
    """Return synced lines from LRCLIB, or [] if it has none for this track."""
    exact = get_json("https://lrclib.net/api/get", {
        "track_name": track.title,
        "artist_name": track.artist,
        "album_name": track.album,
        "duration": track.duration,
    })
    if exact and exact.get("syncedLyrics"):
        return parse_lrc(exact["syncedLyrics"])
    if exact and exact.get("instrumental"):
        return []

    for title in dict.fromkeys([track.title, simplify(track.title)]):
        results = get_json("https://lrclib.net/api/search", {
            "track_name": title, "artist_name": track.artist,
        }) or []
        usable = [
            r for r in results
            if r.get("syncedLyrics")
            and abs((r.get("duration") or 0) - track.duration) <= MAX_DURATION_GAP
        ]
        if usable:
            best = min(usable, key=lambda r: abs(r["duration"] - track.duration))
            return parse_lrc(best["syncedLyrics"])
    return []


def fetch_cover(track):
    """Return an album cover URL from the iTunes catalogue, or None."""
    data = get_json("https://itunes.apple.com/search", {
        "term": f"{track.artist} {simplify(track.title)}",
        "entity": "song",
        "limit": 10,
    })
    artist = track.artist.casefold()
    matches = [
        r for r in (data or {}).get("results", [])
        if r.get("artworkUrl100")
        and (artist in r.get("artistName", "").casefold()
             or r.get("artistName", "").casefold() in artist)
    ]
    # Prefer the same album over singles and compilations.
    album = track.album.casefold()
    matches.sort(key=lambda r: not (album and r.get("collectionName", "").casefold().startswith(album)))
    return matches[0]["artworkUrl100"].replace("100x100", "512x512") if matches else None


class Lookup:
    """Runs a fetch in the background and remembers results per track."""

    def __init__(self, pool, name, fetch, default):
        self.pool, self.name, self.fetch, self.default = pool, name, fetch, default
        self.results, self.pending, self.retry_at = {}, {}, {}

    def settled(self, track):
        """Whether waiting longer is pointless: the fetch finished or failed."""
        return track in self.results or track in self.retry_at

    def get(self, track):
        """The result, or the default while loading or after a failure."""
        if track in self.results:
            return self.results[track]
        job = self.pending.get(track)
        if job is None:
            if time.monotonic() >= self.retry_at.get(track, 0):
                self.pending[track] = self.pool.submit(self.fetch, track)
        elif job.done():
            del self.pending[track]
            try:
                self.results[track] = result = job.result()
            except Exception as error:
                self.retry_at[track] = time.monotonic() + RETRY_SECONDS
                log(f"{self.name} lookup failed, retrying in {RETRY_SECONDS}s: {error}")
            else:
                log(f"{self.name}: {'found' if result else 'none available'} for {track.title}")
                return result
        return self.default


# ---------------------------------------------------------------- Discord

def fit(text):
    """Discord requires text fields to be 2 to 128 characters."""
    return text[:127] + "…" if len(text) > 128 else text.ljust(2, "\u200b")


class Discord:
    def __init__(self, client_id, dry_run):
        self.client_id, self.dry_run = client_id, dry_run
        self.rpc = None
        self.retry_at = 0
        self.sent_at = deque(maxlen=RATE_COUNT)
        self.shown = None  # what Discord currently displays; None = nothing

    def connect(self):
        if self.dry_run or self.rpc:
            return True
        if time.monotonic() < self.retry_at:
            return False
        # pypresence uses the thread's current loop and closes it on disconnect.
        asyncio.set_event_loop(asyncio.new_event_loop())
        try:
            rpc = Presence(self.client_id)
            rpc.connect()
        except InvalidID:
            sys.exit(f"Discord rejected the client ID. Check discord_client_id in {CONFIG_PATH}.")
        except Exception as error:
            self.retry_at = time.monotonic() + RECONNECT_SECONDS
            log(f"Can't reach Discord, retrying in {RECONNECT_SECONDS}s: {error}")
            return False
        self.rpc, self.shown = rpc, None
        log("Connected to Discord")
        return True

    def show(self, activity):
        """Display an activity (None clears it), if it changed and the rate limit allows."""
        if self.same(activity) or not self.connect():
            return
        now = time.monotonic()
        if len(self.sent_at) == RATE_COUNT and now - self.sent_at[0] < RATE_WINDOW:
            return  # the caller tries again next poll, with whatever line is current then
        self.sent_at.append(now)
        self.shown = activity
        if self.dry_run:
            log(f"{activity['details']}  |  {activity['state']}" if activity else "(cleared)")
            return
        try:
            if activity:
                self.rpc.update(
                    activity_type=ActivityType.LISTENING,
                    status_display_type=StatusDisplayType.DETAILS,
                    **activity,
                )
            else:
                self.rpc.clear()
        except ServerError as error:
            log(f"Discord refused an update: {error}")
        except Exception as error:
            log(f"Lost Discord: {error}")
            self.rpc, self.shown = None, None

    def same(self, activity):
        if activity is None or self.shown is None:
            return activity is self.shown
        # The start time jitters slightly; only a real seek counts as a change.
        return (
            abs(activity["start"] - self.shown["start"]) <= 2
            and {**activity, "start": 0, "end": 0} == {**self.shown, "start": 0, "end": 0}
        )

    def close(self):
        if self.rpc:
            try:
                self.rpc.clear()
                self.rpc.close()
            except Exception:
                pass  # Discord drops the presence itself once we exit


# ---------------------------------------------------------------- Main

def build_activity(track, position, lines, cover, config):
    line = line_at(lines, position + config["lyrics_offset_seconds"]) if lines else ""
    song = f"{track.title} — {track.artist}"
    start = int(time.time() - position)
    activity = {
        "details": fit(line or "♪"),
        "state": fit(song),
        "start": start,
        "end": start + track.duration if track.duration else None,
    }
    if not lines:  # nothing synced to show, so present it as a normal song
        activity["details"], activity["state"] = fit(track.title), fit(track.artist)
    if cover:
        activity["large_image"] = cover
        activity["large_text"] = fit(track.album or track.title)
    return activity


def load_config():
    if not CONFIG_PATH.exists():
        return dict(DEFAULTS)
    try:
        return {**DEFAULTS, **json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig"))}
    except (OSError, ValueError) as error:
        sys.exit(f"Can't read {CONFIG_PATH}: {error}")


def ask_client_id(config):
    """First run without an application ID: ask for one and save it."""
    print("First-time setup: this needs a Discord application ID.")
    print("  1. Open https://discord.com/developers/applications")
    print("  2. Click New Application. Its name shows as \"Listening to <name>\"")
    print("  3. Copy the Application ID from the General Information page")
    while not (client_id := input("Paste the Application ID here: ").strip()).isdigit():
        print("That should be a long number.")
    config["discord_client_id"] = client_id
    CONFIG_PATH.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
    print(f"Saved to {CONFIG_PATH}")
    return client_id


def main():
    parser = argparse.ArgumentParser(description="Spotify lyrics as Discord Rich Presence")
    parser.add_argument("--dry-run", action="store_true", help="print instead of using Discord")
    args = parser.parse_args()
    for stream in (sys.stdout, sys.stderr):  # lyrics can hold characters the console codepage lacks
        stream.reconfigure(encoding="utf-8", errors="replace")

    config = load_config()
    client_id = str(config["discord_client_id"]).strip() or DEFAULT_CLIENT_ID
    if not args.dry_run and not client_id:
        client_id = ask_client_id(config)

    pool = ThreadPoolExecutor(max_workers=2)
    lyrics = Lookup(pool, "Lyrics", fetch_lyrics, [])
    covers = Lookup(pool, "Cover", fetch_cover, None)
    discord = Discord(client_id, args.dry_run)

    # Separate from the loop pypresence uses; the two never run at the same time.
    loop = asyncio.new_event_loop()

    async def open_manager():
        return await SessionManager.request_async()

    manager = loop.run_until_complete(open_manager())
    log("Running. Press Ctrl+C to stop.")
    current, since = None, 0.0
    try:
        while True:
            try:
                playing = loop.run_until_complete(read_spotify(manager))
            except OSError as error:  # Spotify closed or changed track mid-read
                log(f"Spotify read failed: {error}")
                playing = None

            track = playing[0] if playing else None
            if track != current:
                current, since = track, time.monotonic()
            # On a track change the title and timeline update separately, so let them settle.
            elif time.monotonic() - since >= 1:
                activity = None
                if playing:
                    cover = covers.get(track) if config["show_album_art"] else None
                    lines = lyrics.get(track)
                    # Hold the first update briefly so it isn't spent on a half-loaded song.
                    loaded = lyrics.settled(track) and (
                        covers.settled(track) or not config["show_album_art"])
                    if not loaded and time.monotonic() - since < 5:
                        time.sleep(POLL_SECONDS)
                        continue
                    activity = build_activity(*playing, lines, cover, config)
                discord.show(activity)
            time.sleep(POLL_SECONDS)
    except KeyboardInterrupt:
        log("Stopping")
    finally:
        discord.close()
        pool.shutdown(wait=False, cancel_futures=True)


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        pass
    except SystemExit as stop:
        # Double-clicking the .exe opens a window that would vanish with the message.
        if FROZEN and isinstance(stop.code, str):
            print(stop.code)
            input("Press Enter to close.")
            sys.exit(1)
        raise
