# SpotifyRPC

Shows the lyrics of the song you're playing in Spotify on your Discord profile, line by line, with album art and a progress bar.

Windows 10/11 only. Needs the Spotify and Discord desktop apps. No Spotify login or Premium required.

## Use it

1. Download `SpotifyLyricsRPC.exe` from the [Releases page](https://github.com/A-ugiee/SpotifyRPC/releases) and put it in its own folder.
2. Run it. There's nothing to set up.
3. Play something in Spotify. Keep the window open; closing it stops the app.

The app isn't code-signed, so Windows SmartScreen may warn about an unknown publisher.

If nothing shows up, turn on activity sharing in Discord's Activity Privacy settings. If you've linked Spotify to Discord, its own status can appear as well; turn off "Display Spotify as your status" under Connections to show only the lyrics.

## Settings

Optional. Put a `config.json` next to the app:

```json
{
  "discord_client_id": "",
  "lyrics_offset_seconds": 0.5,
  "show_album_art": true
}
```

Leave `discord_client_id` empty to use the built-in one, or set your own [application ID](https://discord.com/developers/applications) to change the name after "Listening to".

Raise `lyrics_offset_seconds` if lyrics appear late, lower it if they appear early.

## Limits

- Discord allows 5 updates per 20 seconds, so fast songs skip some lines.
- Songs without synced lyrics show just the title and artist.

## Privacy

Song title, artist, album and duration are sent to [LRCLIB](https://lrclib.net) to find lyrics. Title and artist are sent to Apple's iTunes Search API to find album art, unless `show_album_art` is `false`.

## Run or build from source

```
pip install -r requirements.txt
python lyrics_rpc.py
```

Add `--dry-run` to print to the console instead of using Discord. To build the `.exe`:

```
pip install pyinstaller
pyinstaller --onefile --name SpotifyLyricsRPC --collect-submodules winrt lyrics_rpc.py
```

Pushing a tag such as `v1.0.0` builds and publishes a release through GitHub Actions.
