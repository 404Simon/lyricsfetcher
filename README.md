# musictk

CLI for audio tags, synced lyrics, playlists, and downloads.

## Install

```bash
git clone https://github.com/404Simon/musictk
cd musictk
uv sync
```

## Usage

### Lyrics

```bash
musictk lyrics ~/Music
musictk lyrics /path/to/album --lyrics-dir /custom/lyrics/path
```

Fetches synced lyrics from lrclib.net and writes LRC files next to each track and to `~/Music/mpd/lyrics/`. Requests are spaced 1s apart (`--delay`).

### Playlists

```bash
musictk playlist sync
musictk playlist sync -f ~/Music/Jazz -p ~/playlists
```

Writes `<folder>.m3u` with relative paths to `~/Music/mpd/playlists/` and runs `rmpc update` afterwards.

### Tags

```bash
musictk tags ~/Music            # pick a mode
musictk tags ~/Music --manual   # JSON in nvim, applied on save
musictk tags ~/Music --auto     # MusicBrainz metadata and cover art
```

Manual mode exports tags to JSON, opens nvim, and writes changes back to the files (`--json` sets the path). Auto mode fills metadata and production credits from MusicBrainz and fetches cover art (`--no-cover`, `--delay`).

### Download and search

```bash
musictk download URL
musictk search "query"
musictk download -a ALBUM_URL
musictk search -a "Nevermind"
```

Both commands download via yt-dlp, add MusicBrainz metadata and credits, and embed artwork. `search` shows the top 5 YouTube Music songs, `search -a` shows matching albums, and `download -a` fetches a full album after confirmation into `<Artist> - <Album>/<NN> - <Title>.mp3`.

### Similar tracks

```bash
export LASTFM_API_KEY="your_key_here"
musictk similar [QUERY] [COUNT]
```

Scans the current directory (or uses `QUERY`), asks Last.fm for similar tracks, downloads the best YouTube match as Opus, applies ReplayGain, and skips tracks already present. Default count is 3. Temporary files go to `.similar_tmp/`.

## Requirements

- Python 3.13+
- nvim for manual tag editing
- yt-dlp for download, search, and similar
- ffmpeg for ReplayGain in similar
- `LASTFM_API_KEY` from <https://last.fm/api> for similar
