# PCS Scanner: notes for Claude working on this repo

Windows app for the Apex Legends team Project Conquerors (PCS), coached by Blakey. It records Apex with its own
private OBS, scans the recordings (drop, landing, rings, harvesters, kill feed, sound cues), sends the results to
the team hub, has a review player, and uploads scrim blocks to the team's YouTube channel.

Blakey is the coach and the only person who decides what ships. He is a capable Python reader but not the one
writing this code: explain outcomes in plain words, not internals.

## Rules that never bend

1. **Releases only on Blakey's word.** A push to `main` with a new `VERSION` publishes a release that every
   player's app installs. Work on a branch, open a PR, run the Windows build on the branch, and merge only when
   Blakey says "push the update" (or equivalent). Docs-only merges don't release (same version = test build).
2. **Competitive integrity.** Never use LiveAPI or an observer slot in official scrim lobbies, and never use any
   live information from a lobby the team is playing. Analysis is after the fact, from the team's own recordings.
3. **EEC (eternalesports.club) forbids bots and scrapers.** The app must never fetch the EEC site. EEC data only
   comes from the export file a user downloaded, a link a user pasted, or the team hub.
4. **Game files.** Reading asset files at rest (RSX exports: images, text, sounds, datatables) is OK for private
   use. Never decompile or patch the game executable, never touch the running game's memory (anti-cheat ban
   risk), and never commit extracted or recorded game assets: this repo is public. Derived numbers (a tone
   frequency, a template hash, a glyph table we built) are fine; EA's files are not.
5. **Privacy.** No personal emails, tokens or `client.json` in the repo. Discord and mic are recorded only after
   the player confirmed team consent in Settings (`comms_consent`).
6. **Only delete what the app made.** Retention and "delete" act on the app's own recordings, never on files a user
   added by hand. Retention moves them to the Recycle Bin (see **Retention** below).

## Layout

```
scanner/pcs_scan.py     the video scanner (CLI + library). VERSION lives here: the app's version.
scanner/pcs_hud.py      HUD reading helpers (ring clock, layout 16:9 / 4:3 stretched, glyphs)
scanner/pcs_audio.py    sound cues on the game track (ring-moving alarm so far)
scanner/pcs_ring.py, pcs_respawn.py, pcs_bars.py, pcs_mapicons.py, pcs_fights.py, pcs_usage.py, pcs_minimap.py,
pcs_ranked.py           more readers (ring circles, respawns, own bars, care packages, fights, heals, minimap, RP)
scanner/pcs_maps.json, pcs_fonts.json, pcs_banner.json, pcs_ranked.json, rank_rp.npy   reference data it ships with
app/pcs_app.py          entry point: single instance, tray, window (pywebview), Tk toasts, updater finish
app/pcs_core.py         paths, settings, YouTube sign-in, update check + install, run_scan
app/pcs_server.py       localhost HTTP API + static web UI (token-protected), Backend class
app/pcs_levels.py       loudness per track, fight and mic-peak detection for the review player
app/pcs_recorder/       auto-record: settings, obs (portable OBS + obs-websocket), core (Recorder),
                        runtime (AutoRecorder, hotkeys, toasts), retention, youtube (blocks, queue, upload),
                        eec (results from export/hub), night (night uploads, shutdown), labels (session types),
                        hub, crash, notes, watch, talk, tracks, teamtracks, squadpaths, minimaps, weaponicons,
                        hubbackup, stitch, comms (team hub features, see below), clips (clips for Discord),
                        rangeclips (Firing Range and lobby clips around marks),
                        games (which game runs: Apex or any other)
app/pcs_transcribe.py   comms transcript worker (faster-whisper; the optional "Transcripts" component, not in the exe)
app/web/                the UI: index.html, app.css, app.js, session.js/.css (Watch together), minimap.js/.css,
                        review-extras.js, clip.js/.css (no build step, no framework)
tests/test_recorder.py  recorder, youtube, eec, labels, audio, encoder logic (fake OBS and game)
tests/test_ui.py        server API, settings, scan queue, coach role, updater, single instance
tools/                  developer tools, not in the exe (region cache, check set, audio cross-check, mode emblems)
.github/workflows/build.yml   Windows build, tests, PyInstaller onefile exe, selftest, release
```

Data on a player's PC: `%LOCALAPPDATA%\PCS Scanner\` (`app.log`, `recorder.json`, `youtube.json`, `labels.json`,
`update.log`, the portable OBS). `PCS_DATA_DIR` overrides it (tests use this).

## Run, test, build

```
pip install -r app/requirements.txt          # Python 3.12
python tests/test_recorder.py                # needs ffmpeg + ffprobe on PATH for some tests
python tests/test_ui.py
python scanner/pcs_scan.py "<recording>" --out <dir> [--cpu] [--snaps]     # scan one file by hand
python app/pcs_app.py                        # run the app from source (Windows)
```

The tests are plain scripts: each `test_*` function runs from `__main__` (`run_all`), prints `ok <name>`; a failure
doesn't stop the others: all failures are listed at the end and the script exits non-zero. A test that can't run
on this PC raises `Skipped` (test_ui.py: `test_single_instance` while another PCS Scanner runs). Add a test with every behaviour change; CI runs both files on Windows.

Build = `build.yml`. `gh workflow run build.yml --ref <branch>` gives a `dev-N` test exe as a run artifact.
A push to `main` builds too, and publishes release `v<VERSION>` if that tag doesn't exist yet. New modules need
a `--hidden-import` (or `--collect-submodules`) in `build.yml` and a line in the selftest import in `pcs_app.py`,
or the exe breaks while the tests pass.

**ffmpeg** (bundled in the exe) is pinned in `build.yml` (`FFMPEG_TAG`, `FFMPEG_ZIP`, `FFMPEG_SHA256`): a BtbN
FFmpeg-Builds master `win64-gpl` build, checked by SHA-256, so releases don't change ffmpeg by accident (the scanner
parses its `pts_time` output and relies on its GPU decoding). Pin a month-end build (`autobuild-YYYY-MM-<last day>-…`):
BtbN deletes daily builds after about two weeks, month-end ones stay. To bump:
`gh release list --repo BtbN/FFmpeg-Builds`, then
`gh api repos/BtbN/FFmpeg-Builds/releases/tags/<tag> --jq '.assets[] | select(.name|endswith("win64-gpl.zip")) | [.name, .digest]'`
gives the zip name and its `sha256:`; put all three in `build.yml`, and before merging scan a recording with the test
build and compare it with a scan from the previous build (same games and values).

Bump `VERSION` in `scanner/pcs_scan.py` once per release PR (currently 1.16.3 is released). A suffix like
`1.16.0-beta.1` publishes a prerelease for the coach and opted-in players only (Experimental updates, below).

## How the pieces work (things that bit us)

- **OBS**: portable OBS driven over obs-websocket (port 4466). The encoder is read only at OBS start, so the
  encoder test restarts OBS per candidate; only encoders of GPU vendors actually present are tried (otherwise a
  "missing encoder" dialog blocks). AV1 only on RTX 40/50, RX 7000/9000, Arc (judged per vendor).
  HEVC only when this PC can play it (coach, 17 Dec 2026; the review player = WebView2 plays HEVC through Microsoft's
  "HEVC Video Extensions"): `obs.hevc_state` = yes / no / None (couldn't tell): the extension's AppX package in this
  user's registry AND one of Media Foundation's HEVC decoders loads (`_mf_decoder`: `MFTEnumEx`, each entry
  `ActivateObject` in turn; ctypes, no process, no window). A clear answer is cached 6 h (the encoder test asks afresh);
  an error, Media Foundation unavailable or the package listed with no decoder loading (mid-update) = None, never
  cached, and nothing changes. Only a clear no: no HEVC candidate (`pick_encoder` sets `hevc_unplayable`), and a HEVC
  encoder already chosen becomes the same card's H.264 before OBS starts (`hevc_switch`, a second forced look must say
  no too; from `ObsAdapter.ensure_ready` before the signature and `Recorder._hevc_check`, both in try / except; saved,
  `hevc_unplayable`, one Activity line; a hand-set bitrate x `H264_PER_HEVC` 1.4). The recording check's Encoder item
  says "HEVC not available on this PC (...): recording in H.264" only with `hevc_unplayable` (other H.264 players keep
  "(tested)"). Nothing is installed, the Store never opened. Tests fake it (`obs.HEVC_PROBE`); CI checks the real path
  on H.264 (`SUBTYPE_H264`). The scanner needs nothing: its bundled ffmpeg decodes HEVC. Other capture software running
  (Medal, etc.) can make recording start fail. Sources removed are awaited before being re-created.
  Sizes (`obs.video_sizes`): obs-websocket refuses a canvas or output side over 4096 (a 32:9 or 8K screen never
  recorded before this). Canvas = the screen unless a side is over 4096 (then scaled to fit); recorded size at most
  1440 high and 4096 wide, aspect kept, never upscaled, width a multiple of 4, height of 2 (libobs does that anyway).
  Up to 1440p nothing changes. A screen taller than 1440 now records smaller: 2560x1600 -> 2304x1440,
  3840x1600 -> 3456x1440, 4K -> 2560x1440, portrait 1080x1920 -> 808x1440. 32:9 / 8K players whose first setup
  failed (no encoder worked) need to run the encoder test again after the update (Get set up, or Settings ->
  Test encoder again). The sizes are in the recording's events.json `video` {screen, canvas, recorded}.
  **Which chip** (20 Nov 2026, a player's RTX 5070 + Ryzen 7800X3D got AMD's encoder on the CPU's Radeon chip:
  "Wrong adapter", then a slow `fallback-amf`): the order follows the chip OBS draws on, read from OBS's own log
  (`obs.log_adapters`: "Adapter N", "Dedicated VRAM", "Loading up D3D11 on adapter … (N)"), then other cards;
  integrated graphics (name without a model, or < 1.5 GB dedicated VRAM) last. Windows' list alone (`gpu_names`, may
  come back empty: then every vendor is tried, AMD first) is used only before OBS has started once; the encoder test
  reorders after its first OBS start. A candidate whose test shows "Wrong adapter" / a fallback encoder in the log is
  skipped (kept only when nothing else records). The recording check's Encoder item is red "Uses the wrong graphics
  chip" for such an encoder (fix: Test encoder again).
- **Mouse cursor in recordings** (1.16.2, coach 19 Dec 2026: deathbox looting and menus were hard to follow without
  it): `obs.capture_source` makes the Apex source with the cursor on (`cursor` for window capture, `capture_cursor` for
  game / display capture). `prepare` re-creates the source at every OBS start, so existing installs take it at the next
  Apex start. Apex shows a cursor only on screens that have one (map, inventory, deathbox, death / summary screens,
  legend select, menus), never while aiming. Scanner check before the change: synthetic cursors (arrow 20-64 px,
  filled arrow, disc) on region caches and full keyframes, and full scans with a cursor on those screens (see the PR).
- **Canvas and picture fit** (15 Dec 2026, a 4:3 stretched teammate's 1.15.0 recording was a 4:3 video holding only
  the left part of the screen: the canvas was read while Apex had the screen at 1440 x 1080 in exclusive fullscreen,
  and the wider source sat at 0, 0 unscaled): the canvas (`runtime.screen_size` -> `canvas_size`) is the desktop size
  saved in Windows (`desktop_mode`, EnumDisplaySettings ENUM_REGISTRY_SETTINGS), never the mode a fullscreen game set;
  a desktop itself at 4:3 / 5:4 on a screen offering 16:9 sizes gets the 16:9 size of the same height. The canvas is
  part of `ObsAdapter`'s restart signature, so an OBS running with another canvas restarts (and basic.ini is rewritten)
  before the next recording. The picture source is stretched over the canvas (`obs.canvas_transform`: bounds
  OBS_BOUNDS_STRETCH, top left 0, 0, no crop; `OBS.fit_capture` after the source is made and at every recording start).
  OBS re-fits it itself when the source's size changes. A source already at the canvas size (16:9) is drawn at scale 1:
  the same pixels as before.
  Odd-resolution audit (17 Dec 2026): the 4:3 / 5:4 desktop swap happens only on a 16:9 screen (its largest listed
  size, the panel's own; a real 4:3 / 5:4 monitor lists 16:9 sizes through GPU scaling and was recorded stretched:
  now its desktop is kept). The canvas follows the screen Apex is on (`runtime.target_screen`: Apex's biggest visible
  window via EnumWindows + the process-name snapshot, no process opened, `MonitorFromWindow`; else the screen it was
  last seen on while recording, `screen.json` in the data folder, written by `ObsAdapter.note_screen` at the recording
  check a little after the start, with that screen's canvas size; else the primary one; a remembered screen counts only
  while `attached_screens` (EnumDisplayMonitors) lists it). At that check Apex's screen is compared with the one the
  canvas was taken from (`ObsAdapter.canvas_screen`): different = one Activity line and events.json
  `video.screenMismatch` {apex, canvas}; OBS can't change its canvas while it records, so that session keeps the other
  screen's shape and the next one records Apex's screen. `display` capture still takes OBS's default monitor.
  Windows' saved desktop size (ENUM_REGISTRY_SETTINGS) comes back 0 x 0 on some PCs (the coach's, even for the primary
  screen): `desktop_mode` gives None then, and `known_desktop` uses the size seen while Apex was closed
  (`screen.json` `desktops`), else the size right now (logged). Win32 calls go through a private
  `ctypes.WinDLL("user32")` (`runtime._u32`), never `ctypes.windll` with changed argtypes.
  Recording check item "Screen shape" (`precheck.screen_item`): 16:9 / 4:3 green, any other shape amber ("Apex drawn at
  this shape can't be scanned"; a 16:9 / 4:3 game stretched or in black bars on that screen is read, #188).
- **Recordings folder** (same player: `Unable to open file` in OBS's log; Windows Defender's Controlled folder access
  keeps unknown programs, our portable OBS included, from writing in Videos / Documents…): before every start
  `Recorder._folder_ready` makes the folder in Settings if missing (nothing else) and writes + removes a small file;
  failing that OBS is not asked (it would show its error box in the game). OBS failing anyway (`ObsAdapter.start` reads
  "Unable to open file" in its log) = OBS closed at once (its box with it), `FolderError`, no new try that Apex session
  unless the folder changes. Other start failures: tried again after 30 s, 1, 2, 5 min, not every tick. During the game
  nothing on the screen: status on Home + one Activity line; one corner message once Apex closed. Recording check
  item "Recordings folder" (`precheck.folder_item`): write test, OBS's last recording log, Controlled folder access
  read only (`Get-MpPreference` EnableControlledFolderAccess + Defender event 1123 naming our obs64.exe, one PowerShell
  every 10 min at most); on in a protected folder = amber until our OBS recorded there; Check again then lets OBS
  record a 2 s "PCS write test" file there (deleted). Fix text names the OBS path as `%LOCALAPPDATA%\…` (no user name).
- **Audio tracks**: 1 = Apex only (process capture), 2 = the voice app only (`voice_app`: Discord by default,
  TeamSpeak = classic `ts3client_win64.exe` and new `TeamSpeak.exe` both captured on track 2, or another program
  by exe name `voice_exe`; keys `discord_audio`, `hk_mute_discord`, track key `discord` and OBS input
  "PCS Discord" kept for compatibility), 3 = microphone (`mic_device`). A settings change that alters
  `config_signature` restarts OBS at the next Apex start.
- **Recording file**: OBS 30.2+ records hybrid MP4 (`obs.rec_format`, from obs64.exe's version in the config and
  the running OBS's version in `prepare`): an .mp4 from the start, no remux, used once its size holds still
  (`Recorder._settled`). Older OBS: mkv, then remuxed to mp4; use the mp4 only when it's ≥ 0.98 × the mkv size and
  stable, else the mkv. A half-written mp4 once produced a "0 games" scan. Checked 19 Nov 2026: a hybrid MP4 and
  the same bits in a plain MP4 scan identically; track cutting and concat work on it.
- **Scan validity**: `read_nothing` (no layout votes, no games, no Firing Range stretch) = failed scan, retry. Firing
  Range stretches count as a read since 5 Dec 2026: without the debug overlay (players) nothing else votes there, so a
  Firing Range-only recording was a failed scan. `no_game` needs the video to have been read, no games and no feed
  lines; those recordings are deleted first by retention. A lobby-only recording on a PC without the debug overlay
  still reads nothing (no reader knows the lobby): failed scan, kept.
  **Screen shapes** (odd-resolution audit, 17 Dec 2026; `pcs_scan.layout_check`): the readers know 16:9 and 4:3
  stretched only (a 4:3 video scaled to 16:9 is 4:3 stretched). Any other shape (16:10, 21:9, 32:9, 5:4, portrait,
  `shape_of`, ±0.03) is first searched for a 16:9 / 4:3 picture inside centred black bars (`find_picture`: 8 grey frames
  across the recording, a column / row is bar when it stays under 40 on all of them; e.g. Apex's 16:9 aspect setting on
  a 16:10 screen): found = cut out (`HUD.CROP`, first in every `-vf` chain: keyframes, 60 fps corner reads, summary
  frames; `perf.crop`) and read as usual. The file's shape alone never refuses a scan: a 16:9 / 4:3 game stretched by
  OBS over a 21:9 / 16:10 canvas (exclusive fullscreen on an ultrawide, bounds stretch, no bars) reads fine once scaled.
  An odd shape is scanned as before (`perf.videoSize`, `perf.shape`); only when that scan found no game, fewer than
  `UNSUPPORTED_VOTES` (10) layout votes and no Firing Range (`unsupported_verdict`; never with `--layout` forced) is it
  marked: `perf.layout` 'unsupported' (+ `layoutReason`) and top level `layoutUnsupported` {size, shape, reason}. The app
  writes the game picture's own size at the recording check (`OBS.source_size`, obs-websocket scene item transform
  `sourceWidth/Height` -> events.json `video.source`): a 16:9 / 4:3 source is readable whatever the canvas
  (`perf.sourceSize`, no bar search, no verdict). The app (`core.unsupported_shape`) counts a marked scan neither as a
  failed scan nor as no game (never deleted early), notes "Recorded at WxH (shape): the scanner reads 16:9 and 4:3
  stretched only", one sticky corner message per shape (`odd-shapes.json`), then Activity lines; the lists show a
  "Screen shape not supported" pill. Such scans still go to the hub (`games: []`). `mode_probe` sends only 16:9
  recordings to the team server.
  `keyframes()` always scales to 2560 x 1440 (no-op at that size: same bytes, checked CPU and d3d11va).
- **Retention** (`retention.enforce`, after every session and at start-up; coach 29 Nov 2026: "Yes, Recycle Bin"):
  older than `keep_days`, no-game ones after `nogame_keep_h`, then the oldest while the app's own recordings take more
  than `max_gb`. Each one goes to the Windows Recycle Bin (`to_recycle_bin`, SHFileOperationW + FOF_ALLOWUNDO, no
  dialog; elsewhere a plain delete): the video first, then its side files (`files_of`: only the exact names the app
  writes, `retention.OWN_SIDE`: the .mkv / .mp4 pair, .events.json, .trackN.m4a, .trackN.part.m4a, .levels.json,
  .rangeclips.json; a new side file next to recordings goes in that list). A player's `<rec> edit.mp4`, `<rec>_clip.mp4`
  or `<rec>.mp4.txt` (same start of the name) is not the app's and stays (5 Dec 2026; before, "name starts with").
  A file in use = that recording stops and goes next time. The `<rec>.scan` results folder is kept on disk on
  purpose (coach, 29 Nov 2026: "Keep scans on disk", they serve as reference data; `files_of` gives files only, so
  it never reaches the bin). The `Clips` folder and files added by hand are never touched. `enforce(delete=…)` takes the remover: the Recorder
  passes `self.recycle`; tests swap `retention.to_recycle_bin` for a plain delete so nothing lands in a real bin.
  Disk space: the bin is on the same drive, so `max_gb` caps the recordings folder (the bin isn't in it) but not the
  drive. Windows drops the oldest bin items itself at the bin's size limit (per drive, ~5 % of it by default), and a
  file bigger than that limit, or on a drive without a Recycle Bin (network share), is deleted for good, silently
  (FOF_NOCONFIRMATION answers Windows' "delete permanently?"). Retention never reads free space; the recording check's
  Disk item (`precheck.disk_item`) does. The Delete button still deletes the app's recordings for good, .scan folder
  included (it's there to free space); a file added by hand goes to the Recycle Bin.
- **Game mode**: the ranked badge share alone is unreliable. A scrim needs proof: the scrim drop screen (all 20
  spots). Labels (scrims / ranked / pubs / wildcard) come from the scan or are set by hand (by hand always wins).
  Per game, `games[].modeSeen` (`pcs_scan.mode_seen`) = {mode, from: the signs that named it (badge = RP panel share,
  drop, select = rank badges at legend select, banner = loading banner word, emblem), conflict, emblem (asset id),
  emblemReads}; `games[].mode` = its mode or `unknown`. Order kept from before: RP panel -> ranked, drop screen ->
  scrim; then the other signs must agree. Since the 17 Nov 2026 game update Ranked shows a drop-point screen laid out
  like the scrim one, titled "RANKED - DROPZONE" where custom lobbies show the map's name: a drop screen read on a frame
  whose banner says ranked is kept as `games[].rankedDrop` (data only: it starts no game, proves no scrim), and any
  ranked sign (RP panel, rank badges at legend select, banner RANKED) beats a `drop` read (then `drop.ranked: true`).
  Since 15 Dec 2026 (coach: scrim = drop screen AND no ranked sign in that game) weaker signs count too next to a drop
  screen: RP panel >= 3 reads and >= 5 % (`RP_DROP_READS`, `RP_DROP_SHARE`; `modeSeen.rpReads`), one RANKED banner read
  (`banner.rankedFrames`), 2 legend select frames with rank badges (`select.rankedFrames`), or `rankedDrop`.
  A banner read never hides the drop screen (1.10.8 to 1.10.14 it did: no scrim was recognised). Two signs naming different modes, or the emblem of a playlist we can't
  name, = no mode (unlabelled), never a guess (an unnamed emblem is ignored next to ranked
  signs: rank badges are round too). Wildcard and pubs come from the loading banner's word (pubs: trios
  only, word TRIOS) or the playlist emblem (`pcs_hud.ModeEmblem`; pubs duos likely shows the same "unranked"
  emblem: not seen yet). The block label (`labels.explain_block`) takes scrims, ranked, wildcard, pubs in that order.
- **Every squad's drop in Ranked** (`games[].rankedDrops`, 21 Nov 2026): the dropzone screen first shows the squads near
  ours, then for its last ~3 s every squad's marker (red shield; ours green, with a green ring). `read_dropscreen` keeps
  the screen's markers in `DROP_MARKS` (`drop_marks`: blobs of a marker's size, `MARK_AREA` 120..560 px at 1440p: ~400,
  a grid line across one or our green ring over it leaves 140-250, pieces within 25 px joined, the map's 16 px red dots
  left out; a blob of 2-4 markers' size = touching markers, `squads`); the rankedDrop events carry them as `marks`.
  `ranked_drops` joins them over the screen's keyframes: a marker counts when read on 2 keyframes within 1.5 % ->
  [{x, y (map %), poi, poiName (`landing_poi`: BM / KC far from every centre = none), ours, reads, squads?}], ours first.
  Absent when the screen was not read (a map zoomed in on the screen: markers pinned at the edges). Check set
  `pcs-handoff\checkset\rankeddrops\` (dev 17 Nov, held 18 Nov 16.32 + 22.28, split before tuning): dev 303 / 303 enemy
  drops, held 189 / 189, none false; our drop named as the screen's "DROPPING AT" words 16 / 16 and 9 / 10 (the game
  calls our "Jurassic" "Forbidden Zone": an alias of Jurassic in `pcs_maps.json` since 5 Dec 2026, coach's answer
  to question 109, so that name resolves to Jurassic, still shown as Jurassic). Lobbies of 19 squads show 19 markers.
- **Wildcard games are left out** (coach, 21 Nov 2026: modified maps, rings, weapons, LTMs: "just ignore their data
  altogether"). The mode is known only after the keyframe pass (the emblem is voted over the game's window), so those
  frames are still read once; then `timeline` makes no 60 fps reads for the game (no clips asked on the team server),
  every read inside it (`skip_windows`: 60 s before its start, not before the previous game ended, to 60 s before the
  next game) is dropped before the readers attach, its feed lines leave `feed.json`, and the game stays as a minimal
  entry (`minimal`: tStart, tEnd, tEndGame, clockStart, map, mode, modeSeen, rankedShare, `skipped: "wildcard"`,
  empty drop / harvesters / ring / landing; top level `skippedGames`). The hub imports no game without a landing.
  A label set by hand wins: the app passes it as `--mode` (scrim / ranked / pubs; such a scan runs on this PC, never
  on the team server); labelled Wildcard by hand = not scanned at all (status `skipped`); a hand label other than
  Wildcard on a recording with skipped games scans it again. No mic track or transcript for a Wildcard-only recording.
  Labelled Wildcard by hand after its scan (or back from Wildcard): the hub is told (`pcs_recorder/hublabels.py`, coach's
  answer 101, 5 Dec 2026; hub `PUT /api/scans/<id>/label {"label": "wildcard" | null}`, hub PR #109): queued by
  `Backend.set_label` / the block label (only a scanned recording, only with a hub address; `hub-labels.json`, the
  latest change wins), sent in the recorder's upload round (never while a game runs): the player's newest scan of
  that recording from `GET /api/scans` (kind scan, same recording, same uploader), then the PUT. Older hub (404 / 405)
  = done quietly; scan not on the hub yet = asked again every 15 min; no answer / hub error = 1, 2, 4, 8, then 15
  min; dropped after 7 days.
- **Firing Range is left out** (coach, 26 Nov 2026: "a training ground ... just don't use it in full game scans or
  analysis in general unless it's for a specific test"). Found by its settings box at the top right
  (`pcs_hud.RangePanel`, every HUD keyframe, a few slices: grey border lines top y ~70 / bottom ~165 / right x ~2495 at
  1440p, opaque ~150, plus two rows of white labels right-aligned to x ~2382 and an empty gap before ON / OFF; the
  lines alone also match a grey rock or the legend select screen, the labels never do). `range_stretches`: reads joined
  over gaps <= 120 s (menus hide the box), >= 3 reads, dropped when ring clock / squads counter reads inside pass 10 %
  of its reads. Before games are put together, everything read inside a stretch +-5 s (`drop_range`: screens that start
  games, HUD samples, feed lines, every `_x` reader list, sound cues) is dropped, so it never starts, extends or feeds a
  game and its lines are not in `feed.json`. Scan: top-level `firingRange: [{t0, t1, reads}]`,
  `perf.feedLinesFiringRange`. `no_game` doesn't count those lines, so a Firing Range-only recording is a no-game
  recording (deleted first). Marked with the mark hotkey (`core.hand_marks`; coach, 29 Nov 2026: "only a quick snippet
  (around 30s before the key was pressed) is kept"): `pcs_recorder/rangeclips.py` saves, per mark, 30 s before to 5 s
  after (`BEFORE_S` / `AFTER_S`, overlapping ones joined) into the `Clips` folder as `<rec> Firing Range clip
  <from>-<to>.mp4`: stream copy from the keyframe at or before the start (`youtube.keyframes_near`; none found = ffmpeg
  seeks), all own tracks but the voice-app one, `.part` renamed once ffprobe gives a plausible length. Background
  thread, below normal, never while a game runs, Apex records or a scan runs (`Recorder._range_busy`); queued after the
  scan and again at start (`resume_range_clips`, stale `* Firing Range clip *.part` removed). Then
  `<rec>.rangeclips.json` (deleted with the recording) lists them and `no_game` is true: deleted first as usual. A
  failed cut = no file, the recording stays kept whole until it works. A lobby-only recording with a mark (no game, no
  feed line, no `firingRange`, layout votes > 0: `rangeclips.kind` = 'lobby'; coach, 5 Dec 2026, question 117: "clip
  only") gets the same clips named `<rec> Lobby clip <from>-<to>.mp4`, then is a no-game recording; Activity says
  "Lobby: n clip(s) ...". Recordings with games, or with a feed line, are unchanged. Clips (`Clips` folder) are never touched by
  retention. Such a recording gets no mic track / transcript (`labels.all_skipped`) and is in no YouTube block
  (`youtube.blocks`, also while its clips wait). The review shows a striped "Firing Range" band
  on the Games lane and in the "what the scanner sees" box; the list a "Firing Range" chip. Developers:
  `pcs_scan.py --firing-range` keeps everything and makes each stretch a game of its own (`firingRange: true`, map `?`,
  no ring / landing / 60 fps reads) so heals, heal slot, bars... report it (the hub leaves such games out,
  `hub/modes.py`). Checked: region cache 7 Nov 21.42 (30 min of Firing Range read 1,616 times, nothing elsewhere), 15 Nov
  (none) and full keyframe passes of 8 more recordings (see the PR). English game text only checked; labels' length
  doesn't matter (right-aligned), but other languages and 4:3 stretched recordings were not seen.
- **Playlist emblem** (`pcs_hud.ModeEmblem`, every `EMBLEM_EVERY` = 3 s, ~3 ms a read, 16:9 and 4:3 stretched): the round emblem at
  the top right (x 2422..2539, y 8..123 at 1440p in a game; 134 px lower on the "waiting for players" screen). Pubs =
  red "unranked" emblem, Wildcard = teal; ranked shows a rank badge there instead. Compared as 16 x 16 colour cells on
  the cells the emblem fully covers with `pcs_banner.json` `emblems` (derived from the game's own emblem images by
  `tools/mode_emblems.py` from a private RSX export of ui.rpak; the images are never in the repo; 7 more round
  playlist emblems are in the table with mode null so their games are not taken for pubs). Per game: the reads from
  150 s before its start to 150 s before the next; one emblem >= 3 reads and >= 90 % of them.
  Checked 19 Nov 2026 on full scans of 9 recordings (38 ranked, 4 Wildcard, 4 pubs trios games, read by eye; dev =
  13 Nov 17.24 + 15 Nov, held = the rest): every game's mode right, none unlabelled; the emblem alone named all 8
  Wildcard / pubs games (69 to 369 reads each, never the other one) and was read once in 38 ranked games.
- **YouTube**: blocks = recordings less than `yt_gap_min` apart, one video per block per player, ffmpeg concat
  with stream copy, chapters per game. State in `youtube.json` keyed by the block's first recording.
  Sound (`game_sound_maps`): "Game only" = the game track; a recording without one ("Game sound" off) gets silence,
  never track 1 (that is the voice app: teammates' voices on YouTube). "Game + comms" mixes every track, but only
  when everyone agreed (coach's decision 1, 15 Dec 2026): the uploader's own `record_call` yes, and for every game of
  the block the hub's `GET /api/comms-consent?gameKey=` says `all` (game keys from `/api/db/timings` by recording file
  name, `game_keys`; a scanned game without one = not known). Otherwise, also hub down / older hub (404), the video gets
  game + the uploader's own mic (`game_sound_maps(..., "mic")`), never the voice app's track. `youtube.json` keeps
  `sound` per block ({mode mix | mic, why own | hub | nogames | nokey | players, missing: names}; a recording of the block without a scanned game, or any player the hub lists for a game (his team, either roster) without a yes = the fallback); the queue shows "comms:
  everyone agreed" / "your mic only: <names>", the description (`sound_line`) "Sound: game + team comms" / "game + my mic" ("my mic only" where game sound was off).
  Firing Range minutes are cut out (coach, 27 Nov 2026: "Yes, cut them") when a recording has games and scan
  `firingRange` stretches (`range_cuts`; older scans: no cut): never within 150 s before / 30 s after a game
  (`GAME_MARGIN_S`) or 60 s of a hand mark, pieces of 60 s or more; the next kept piece starts on the keyframe at or
  before the cut's end (`plan_cuts`, ffprobe packet flags, no decoding; no keyframe found = no cut), so only ever a
  little more is kept. Each kept piece is its own part (`-ss <keyframe> -to`, picture copied), all joined as before.
  `youtube.json` keeps `segments` per recording [[from, to, video at]] (from the parts' own lengths); chapters and
  marked moments go through `video_at`, and the hub gets each recording's `segments` with `/api/videos` (hub `videos.video_time`;
  `offset` stays right for the first piece for older hubs). Checked on a test video: the same frame at mapped times.
  `ready_blocks()` has side effects (marks skipped, asks for EEC once); `queue()` is the read-only view.
  Uploads pause while Apex runs; night mode gates them unless the block was requested by hand.
  `yt_eec_verified` (default on, 15 Dec 2026): a block uploads by itself only with a game the scan saw as a scrim
  (`youtube.scrim_proof`: drop screen, no ranked sign, re-checked on old scans) AND its EEC lobby attached with
  `check_block` == match. Otherwise it waits up to `yt_wait_eec_h`, then is skipped "Not uploaded: ..." (no lobby /
  lobby doesn't match / couldn't be checked; no scrim game = skipped at once). Upload now bypasses it; results added
  later re-judge an auto-skipped block. Mixed blocks (scrims + other games) go up whole.
- **EEC drops** (`eec.py`, coach's rule 18 Nov 2026: "EEC is correct 95% of the time"): drops come from the export's
  `draft` joined to each row's `map_pick_id` (as hub/eec.py), or from hub documents imported with the fixed drops
  (`draft` present; old Loot Book drops are not used). `eec.check_block` compares a block's scanned games with the
  lobby: same map, jump within 15 min of EEC's match start, EEC drop vs our landing POI (`same` / `near` /
  `different`; a drop not in our map table is not compared). More agree = `match`: label scrims, source `eec`. More
  differ, or no game at the lobby's times = `mismatch`: the lobby is not attached to that block (e.g. a tournament
  the same evening), the label comes from the scan alone, the reason is kept (`eec_rejected`, `label_why`). Nothing
  to compare = old behaviour. Display: EEC's drop wins, ours is shown next to it when different ("scan: ...").
- **Updater**: downloads `PCS-Scanner.update.exe`, spawns it detached with `--finish-update`, which waits for
  the old process, copies itself over the old exe and restarts. Every player is on 1.10.12 or newer (same updater):
  their app takes the release's one `.exe` and starts it with `--finish-update <old exe> <old pid> [--show]`, so keep
  the single `PCS-Scanner.exe` release file and that command line (`test_update_relaunch_arguments`). Dev builds are offered releases ≥ their `base`. The download must be an https address of this repo's releases
  (redirects: GitHub's file hosts, https only) and match the SHA-256 GitHub lists for the file (`digest`); a release
  without a digest gets the size check only. The restart is in the tray (`--background --updated`: a corner
  message says so, the app never closes itself) unless Update was pressed in the open window (`--show`).
  While it runs, `Backend.update_state` (`updateState` in `/api/state`: step download / check / restart / failed,
  bytes done / total, error) drives a full-window "Updating PCS Scanner" screen that locks the whole UI (also when
  the window is opened or reloaded mid-update), and the tray's Update item is greyed "Updating…". One download at a
  time (`_update_lock`); failed = the reason + Back (`/api/update/back`).
- **Updates from the team hub** (Dec 2026; the repo goes private later and players then get the app only from the
  hub; hub PR BLAKYY5/pcs-hub#115). With a hub address and a key, `core.check_update(hub_url)` asks the hub first
  (`check_update_hub`: `GET /api/app/latest` through `hub.request`, key in the header). A newer build = the update
  (tuple's 6th item = the hub address), not newer = nothing (GitHub not asked). No key, an older hub (404 / 405),
  `404 no_build`, a build without a usable SHA-256, no answer or key refused = GitHub releases exactly as above.
  `install_update(..., hub=<address>)`: only that hub's `/api/app/download/<version>` (same scheme, host, port;
  http allowed for Tailscale / home hubs, `hub_update_url_ok`), the hub's SHA-256 required (no size-only fallback),
  downloaded by `hub_download` (key in the header, never in the address or update.log; resumable: the part file is
  `PCS-Scanner.update.exe.<sha 16>.part`, kept after a broken download, carried on with `Range`; up to 4 tries per
  press; parts of other builds removed). Then the same `--finish-update` command line and `updateState` screen. A
  GitHub update calls `install_update` without `hub` (unchanged). The coach puts each release on the hub with
  `tools/publish_to_hub.py` (below); the hub's health page says who already updates from the hub.
- **Experimental updates** (coach, 15 Dec 2026: "only to me first", plus a switch for players who want newer
  versions early). Settings → "Experimental updates", the last switch on the page, off by default
  (`SETTINGS["experimental_updates"]`, `experimentalUpdates` in `/api/state`). Off = exactly as before: GitHub's
  `releases/latest` (never a prerelease) or the hub's build. On = `check_update_experimental` also reads
  `releases?per_page=30` and takes the newest non-draft `v<version>[-<suffix>]` release with the app's .exe, newer than
  the installed version, prereleases included (newer of that and the hub's build). Versions compare as semver
  (`vkey`: 1.16.0-beta.1 < 1.16.0-beta.2 < 1.16.0-rc.1 < 1.16.0); other tags (`transcripts-1`) are never taken. Same
  https / this-repo / SHA-256 checks and `--finish-update` as a normal release. Switching it off never goes back: a test
  version on offer leaves the Update button, an installed one stays until a newer normal release. Hub builds stay
  normal releases only (`publish_to_hub.py` and the app's hub check accept `x.y.z` only).
  **How a version becomes experimental, and who decides** (the coach's "push the update" flow, two steps, both only on
  his word; a test build, a PR build or a push never makes a release or a prerelease):
  1. Test ring: a release PR sets `VERSION` with a suffix, e.g. `1.16.0-beta.1`, merged when the coach says so.
     `build.yml` publishes it as a GitHub **prerelease** (`prerelease: contains(VERSION, '-')`): only the coach (his
     app with the switch on) and the players who turned the switch on get it. Fixes = `-beta.2`, ….
  2. Everyone: when the coach says the test version is good, a PR sets `VERSION` to `1.16.0` (no code change), merged
     on his word: a normal release as today (then `publish_to_hub.py` as usual). The test ring moves up to it too.
  A `VERSION` without a suffix skips step 1 and releases to everyone, exactly as before.
- **Quiet window** (a slower Apex session, 17 Nov 2026): WebView2 does not stop drawing when its window goes to the
  tray. A hidden window with the old pulsing dots drew 358 frames/s on a 360 Hz screen (~70 % of a CPU core plus GPU)
  for whole sessions. Now: no endless CSS animation (a test checks `app.css`), the web view is set invisible and
  suspended when hidden or minimized (`Window._seen`), and the page polls `/api/state` every 2 s only while seen,
  every 10 s while Apex runs unless the player uses the window, never while hidden.
- **First-run setup** (Home → "Get set up", `setupHTML` in `app.js`): name, "Your choices", team hub (one paste of the
  coach's sign-in link → `/api/hub/join`: address + key saved, tested at once; the link's address replaces an old one; or a single-use invite link `<hub>/join#code=pcsi_…`: `hub.redeem` POSTs the code in the body, no key, and keeps the key the hub gives once; `400 invalid_code` also says to paste the app link the browser showed, if the link was opened there first; the code is never logged, and `pcs_core.redact` masks `pcs_` / `pcsi_` strings in app.log).
  No Google step (no Drive). Choices (coach's decisions 18 Nov 2026), each applied at once by
  `/api/setup/choice`: auto-record On / Off (on by default for a new install: no `recorder.json` yet, and the first
  start runs the OBS download + encoder test), "Share my mic with my team" Yes / No (yes = `comms_consent`,
  mic recorded, "Send my mic track" on, `share_tracks`), "Record the voice call (Discord / TeamSpeak)" Yes / No
  (`record_call`, coach's decision 2, 15 Dec 2026: "split"; track 2 is recorded only with it; yes also turns
  `comms_consent` on but doesn't start recording a mic that wasn't; Settings shows it in place of the old "Voice app"
  switch), comms transcripts Yes / No (`transcript_consent`, default off; see "Comms transcripts"). Shown until name +
  hub + the three questions answered (`share_asked`, `record_call_asked`, `transcript_asked`; changing the switch in
  Settings counts too), or hidden. A settings file from before the call question gets `record_call` = it recorded the
  voice app (`comms_consent` and `discord_audio`), so nothing changes until he answers; the question then shows on
  Home alone ("One new question"), also when the setup was done or hidden.
- **Teammates' mic tracks** (`pcs_recorder/teamtracks.py`, hub `/api/team-tracks`, `PUT /api/me/sharing`): with
  `share_tracks` (plus comms consent, mic on, "Send my mic track" on) the answer goes to the hub and the teammates'
  shared mic tracks of the app's own uploaded recordings (last 7 days; asked again hourly for 3 days) are downloaded
  into `team-tracks/<recording>/<player>-<scan id>.mic.m4a` in the data folder: one at a time, background priority,
  never while Apex runs, records or scans (Apex starting stops the download, partial removed). Said no = the hub is
  told (teammates then get 403 for this player's track); never answered = no (coach, 21 Nov 2026, like transcripts and clips: the hub is told no too). Removed with the recording.
  A teammate who stops sharing: the copies here are removed at the next look (`WITHDRAWN_CHECK_S`, daily, for as long as
  copies exist, any recording status, also when this player no longer shares: then nothing new is downloaded), only
  when the hub names him in that game's `skipped` as `not_shared` / `no_track` (`GONE_REASONS`); a game not listed
  keeps the copy; a copy in use is retried at the next look; key refused = asked again a day later; no hub address
  or key for `NO_HUB_DAYS` (7) = every teammate's copy removed.
  The same PUT carries `voice` (comms consent + "Send my mic track") and `record_call` (hub PR #129, decisions 1, 2, 4 of
  15 Dec 2026). `voice: false` makes the hub delete all his mic tracks and transcripts, so it is sent only after a
  real no (`voice_asked`: the setup mic question answered, or comms consent / "Send my mic track" changed in
  Settings; the UI says "Turning this off deletes your mic tracks from the team hub"); `record_call` only once
  answered. An older hub ignores both.
  The review player plays them in the mixer ("<name> mic"), each game of the recording with its own offset
  (their jump − own jump), only inside that game. A Tailscale hub (100.64.0.0/10, `*.ts.net`) that doesn't answer gets `tailscale_state`: missing /
  off / on, looked up on this PC only (install folder, a 100.x address), never a request.
- **Comms transcripts** (`pcs_recorder/comms.py`, worker `app/pcs_transcribe.py`, hub `hub/comms.py`; 19 Nov 2026):
  with `transcript_consent` (+ `comms_consent`, mic on) the player's **own mic track** (events.json `tracks` index of
  "mic") is turned into text after the recording was scanned: never the voice-app track (everyone's voices), never the
  game sound, nobody else's track. Whisper large-v3-turbo on the CPU (int8, faster-whisper), one recording at a time,
  below normal, half the logical cores; never while Apex runs, records, scans or records review talk (`_backup_busy`):
  Apex starting stops it (`stop_tree`), finished 10-min parts stay in `<rec>.comms.partial.json` and the next run goes on
  from there; a stop is not a failed try (3 tries, last 3 days of recordings). Output `<rec>.scan/<rec>.comms.json`
  (segments start / end in recording seconds, text, speaker = player name), left out of `result_files` (never Drive),
  sent to the hub on its own (`upload_hub`) only while the yes holds; state in `transcripts.json`. The worker cuts parts
  at the quietest half second, gives a short Apex word list + the scan's map POIs as prompt, fixes a few spellings
  (Watson -> Wattson) and drops Whisper's subtitle-credit lines on silence. **Not in the exe**: faster-whisper +
  CTranslate2 + onnxruntime are ~200 MB that every start would unpack, so they are the optional "Transcripts"
  component (`build.yml` builds `PCS-Transcripts.zip`, a run artifact, `pcs-transcribe.exe --selftest` checked); the app
  downloads it once only when `comms.COMPONENT` pins a published zip (url + SHA-256 + size; without one Settings says
  "Not available yet"). Pinned: release `transcripts-1` (19 Nov 2026, zip of the 1.11.0 main build), a prerelease
  never "latest" (the updater reads only the latest release, `test_comms_component_pinned`). A new zip = a new tag that
  doesn't start with `v` (a `v*` tag runs build.yml's release) and a new pin; keep the old release for the app
  versions that pin it. Settings shows the first-time download (component + model) in % (`download` in the state). The
  model (1.6 GB, 5 files) comes from a pinned Hugging Face commit with each file's SHA-256 (`MODEL_FILES`), https only,
  into `transcripts/` in the data folder, after the yes only. Developers: `PCS_TRANSCRIBE_PY` (a Python with
  faster-whisper; runs the worker from source) and `PCS_WHISPER_MODEL` (a model folder). Review player: a "Your comms
  (text)" lane under the timeline and a Comms tab with a word filter (click = seek). Measured 19 Nov 2026 (5700X3D): see the PR.
  **On the team server** (coach's decision 20 Nov 2026, hub `hub/transcribe.py`): when `/api/me` lists `comms-server`
  and the mic goes to the hub (comms consent + "Send my mic track"), `Comms.where()` = "server": nothing runs here, the
  app tells the hub the yes once per hub and key (`PUT /api/me/transcripts {"transcripts": true}`; the hub transcribes
  only players whose yes it holds) and every 10 min downloads the hub's transcripts of its own uploaded recordings of
  the last 7 days into `<rec>.scan/<rec>.comms.json` (state "server"; the review lane shows them). Said no: those
  downloaded copies are deleted here. Settings: "Made on the team server: nothing runs on this PC." The hub runs
  `pcs_transcribe.py --device cuda` (float16; adds pip's `nvidia/*/bin` CUDA DLL folders; `device`, `computeType` in
  the output). RTX 3060 Laptop: 60.7 min of audio (31 min speech) in 62.5 s, ~58x real time, 2.6 GB VRAM peak.
- **Idle in the tray**: started with `--background`, the web view is told it is hidden once the page loaded
  (`Window._loaded`; pywebview's hidden start left it "seen": ~2 % of a core in WebView2's browser and GPU processes
  all day, 0.2 % for the whole app after). Hotkey thread: 20 looks a
  second only while hotkeys are registered, else 1 (`Hotkeys.delay`); Tk message pump 5 a second for 10 s after a
  message, else 1 (`UI._pump_ms`).
- **No secrets in app.log**: `obsws_python` logs its password at INFO; it is set to WARNING and every log line goes
  through `pcs_core.redact` (message, traceback and stack: `RedactFilter` + `RedactFormatter`). `scrub_log` cleans
  a whole old log once at start (mark `app.log.redacted` = the cleaner's `VERSION`: bump it when the rules change;
  a log over 50 MB keeps only its last 5 MB, cleaned);
  the obs-websocket password is renewed once (`obs.renew_password`, only while our OBS is closed). One cleaner for
  app.log and crash reports: `pcs_recorder/redaction.py` (keys, invite codes, tokens, e-mails, user folder, IPs
  except loopback, link hosts except public services, Discord names, device names as `dev#a1b2`).
- **Security review of 1.16.0** (17 Dec 2026): the mic track cut at the scan's end (`<rec>.mic.m4a`) is sent only
  while comms consent and "Send my mic track" are on at SEND time (`core.result_files(out, mic_ok)`); switching either
  off deletes the tracks not sent yet (`Recorder.drop_unsent_mic`). A "No" to mic sharing in setup on a PC whose mic
  was never sent says nothing about the voice to the hub (`voice: false` would delete the main PC's tracks). Hub backup:
  `X-Backup-Date` must be a real date no later than tomorrow (`backup_date_ok`); `prune` measures age from
  `min(newest, today)` and skips names that aren't dates. Cleaner: the key pattern `pcsi?_[A-Za-z0-9_-]{43,}` has no
  lookarounds (glued keys are masked; `_hubkey` still leaves lower-case names), exact known values have no word
  boundary, the secret-name rule starts at `(?<![\w-])` (no quadratic scan). `perf.recapError` = the error's type
  only. Teammates' tracks: only a 401, or a 403 on the list, is a refused key; a 403 on one file skips it.
  `build.yml` checks out with `persist-credentials: false`.
- **Secrets at rest**: the hub key (`hub_key.dat`) and the Google / YouTube sign-ins (`google_token.json`,
  `youtube_token.json`, via `pcs_core.read_token` / `write_token`) are encrypted for the Windows user (DPAPI); a
  sign-in file in clear from an older version is encrypted when first read. Never write them any other way.
- **Results to the hub**: results go to the team hub only. Google Drive results were removed 19 Nov 2026
  (leaving-Drive plan, coach's decision 18 Nov 2026): no Drive sign-in, no "PCS Scans" folder, no coach address.
  Without a hub address `Sender.upload` raises `NoHub`: the results stay on this PC (status "scanned", note "not sent
  yet: no team hub", one Activity line, no pop-up) and are sent once the player joins; Home and Settings show
  "Results: No team hub yet". Old settings keys (`coach_email`, `shared_with`) are left
  alone and never read; the old Drive sign-in `google_token.json` is removed at start when every permission in it is a
  Drive one (`core.remove_old_drive_signin`, coach's decision 26, 20 Nov 2026; anything else in it stays); `/api/settings` ignores `coach_email`. A recording is "uploaded" once the hub took its results; where they went is kept per recording in `sent.json` (not in `recordings.json`: older versions refuse unknown fields there). Results
  that reached only Drive (older versions) stay "Not on hub yet" and are sent to the hub on their own (`Recorder._retry_hub`: not
  while Apex runs; key refused = wait for a new key or address; 429 = Retry-After; network or hub errors = 1, 2, 4,
  8, then every 15 min). Recordings sent before `sent.json` existed: hub retried only if recorded in the last 3 days.
  **Refused uploads** (19 Dec 2026: a 3.5 h session's 207 MB mic track got 413 from the hub, whose scan limit was
  200 MB, and `_retry_uploads` stopped at it every minute, so later recordings were never sent): only a no about
  that recording's files (`hub.lasting`: 413 / `too_large`, 400 `bad_file` / `bad_request`) marks it `refused` in
  `sent.json` (merged into its record: `why`, `detail`, `at`, `url`, `status`, `code`; the list shows "Refused by
  hub") and the round goes on to the next recording; at most one Activity line per round. Tried again after
  `REFUSED_WAIT_S` (6 h; a time in the future counts as expired) or at once with another hub address. Every other
  answer (any 403, Cloudflare's HTML pages, 404, 405, 429, 5xx, network) stops the round, now with `HUB_BACKOFF` for
  first sends too (1, 2, 4, 8, then every 15 min; another hub address or key fingerprint, `_hub_who` = at once; Apex
  during a part = 1 min, not counted). `_retry_hub` treats refusals the same way. A hub without `/api/uploads` never
  gets a one-shot body over `ONESHOT_MAX` (90 MB): all or nothing, a lasting 413 (never split into several
  requests). Retention (`Recorder.results_waiting`: scanned, or `pending` / `refused` in `sent.json`, only with a hub
  address; `enforce(keep=...)`): the entry of a recording whose results wait is never removed (the "files already
  gone" step skips it too); keep_days keeps it whole, with one Activity line; the size cap removes its video last of
  all, the entry stays.
- **Public hub** (hub 0.6 behind Cloudflare Tunnel, `https://hub.<domain>`; plan of 18 Nov 2026): every hub request,
  the invite / sign-in links and Watch together's websocket (`wss://`, `watch.sslopt`: certificate and name always
  checked, certifi's list as requests) work with `https://`; home network / Tailscale `http://` unchanged. An address
  typed without a scheme gets `https://` for a public name, `http://` for an IP, a port, a one-word name or
  `.ts.net` / `.local` (`settings.hub_address`); Test switches an `http://` address the hub redirects to `https://`.
  Cloudflare refuses bodies over 100 MB: a file over 50 MB (mic tracks, review talk), or small files together over
  90 MB, goes through `/api/uploads` in parts of ≤ 50 MB (`hub.send_in_parts`), resumable after a lost answer or a
  restart (ids in `hub-uploads.json`, never the key). Hub uploads run in their own thread (`Recorder._kick_uploads`),
  never inside the tick: a game start is never delayed, and Apex starting stops the part in flight (`hub._PartBody`
  asks `Sender.stop` while sending; the next try goes on from the hub's count); a hub
  without the route (404 without `not_found`, or 405) gets the one-shot request. Why the hub can't be reached
  (`hub.classify`, `reach` in the hub state): no internet (a name lookup of `www.msftconnecttest.com`, nothing sent),
  address wrong (name not found, bad certificate, a redirect that isn't to https), hub down (connection refused,
  timeouts, Cloudflare 502-504 / 520-530), key refused. Results waiting for the hub: one Activity line per reason
  (`UI.activity`, no corner message), the reason on the recording, the latest in Settings → Team hub.
- **Silent voice / mic track**: after a recording of 5 min or more, tracks 2 and 3 (when on, with consent, not muted
  by hotkey) are read (audio only, `pcs_levels.track_db`); loudest half second under -60 dBFS = silent, told once
  per setting (`silence.json`).
- **Review audio tracks** (`pcs_recorder/tracks.py`): the review plays each track as its own `.trackN.m4a` (stream
  copy, all tracks in one read of the file). Cut in the background right after a recording ends (low priority, never
  while Apex runs; recordings of the last 24 h without tracks are queued again at start), or first in line when the
  review asks for a track that isn't there: `/audio/<id>/<n>` answers 503 "preparing" at once and the page asks again
  (a 3 h recording takes minutes to cut: the coach once heard no game sound because the request waited for it).
  Written as `.part.m4a`, renamed when complete; stale `.part` files removed at start.
- **Any game pauses heavy work** (`pcs_recorder/games.py`, coach's request 19 Nov 2026: "pause any intensive or
  demanding processes" while he plays e.g. Deadlock or The Finals). Only Apex is recorded, and Watch together and review
  talk still only care about Apex. Everything else that says "never while Apex runs" in these notes now waits for any
  game (`core.game_running()`: "Apex", another game's name, or ""): the recorder's scans (stopped, resumed from chunks),
  joins, the scan prompt (queued instead: nothing on screen), hub and YouTube uploads (`Recorder.holding()` between
  parts), night uploads / shutdown, track cutting (`tracks.Cutter`), scans by hand, clips, the hub backup copy,
  teammates' tracks and transcripts (`_backup_busy`), map downloads; corner messages become Activity lines while
  another game runs (`UI.notify`). What counts as a game: the player's "never counted" list wins, then the player's own
  programs, the built-in `KNOWN` exe names, Windows' own game list (`HKCU\System\GameConfigStore\Children`
  `MatchedExeFullPath`, re-read every 6 h, Java / launchers / clients left out), and, off by default, a full-screen
  window in front that isn't a browser or video player. One process snapshot (`CreateToolhelp32Snapshot`: names only,
  no process opened, ~4 ms on the coach's PC) serves every caller for 2 s (`games.DETECTOR`); `core.apex_running` uses
  it too. Settings → Games: "Pause heavy work while any game runs" (`game_pause`, on), the games found, Add / Remove
  (`game_exes`, `game_ignore`), "Also count any full-screen program" (`game_fullscreen`, off). Home and Activity show
  "Paused while a game runs (<name>)"; the window goes quiet (`S.game`) as for Apex. Tests replace the detector's reads.
- **Single instance**: named mutex + a local port to ask the running instance to show its window.
- **Hotkeys**: `RegisterHotKey`, only while recording. Letters/digits need a modifier; F-keys, numpad and a few
  others may be used alone (controller players). Sounds (`pcs_recorder/chimes.py`, coach 6 Dec 2026: "less aggressive
  on the ears"): two soft sine notes made in code (mark up A5 -> E6, unmuted up D5 -> G5, muted down G5 -> C5), ~0.17 s,
  faded in / out, peak -26 dBFS (Quiet, default) or -18 (Normal); Settings "Hotkey sound" Off / Quiet / Normal
  (`hk_sounds` + `hk_sound_volume`). PlaySound from memory in the hotkey's thread after the action (no window, no focus,
  never delays the mark). `tools/make_hotkey_sounds.py <folder>` writes them as .wav to listen to.
- **Coach role**: unlocked when the team hub says the hub key is the coach's (`/api/me` role, via `hubbackup.role`).
  No coach address or account name is built into the exe (a security review found one in `build.json`; removed
  18 Nov 2026, `test_no_personal_email_in_app` guards it). The Settings field "Coach's Google email" (`coach_email`)
  was removed 19 Nov 2026 with the Drive results. Coach-only: importing recordings by hand.
- **Coach notes** (`pcs_recorder/notes.py`, hub 0.4 `/api/annotations`, contract in the hub's `AGENT.md`): notes and
  drawings at a moment of one player's recording, kept on the hub. A recording = its file name without extension +
  the player who sent its scan, so a recording needs its scan on the hub, and the coach annotates a player's file
  imported by hand with its original name (or his own recording of the game). The hub key's role (`me.role` in the
  answer), not the app's Coach role, decides who may write. Drawings are 0..1 coordinates of the video frame, drawn
  on a canvas fitted to the picture (`fitInk`), repainted only when the set of notes on screen changes. "Squad"
  notes show on teammates' recordings of the same game (`gameKey`) at the same time after the jump; drawings
  never. A note may carry the hub's 2D replay range (`replayFrom` / `replayTo`, hub 0.6, seconds after the jump of
  the note's game): the coach's editor sets it as seconds before / after the note (decision 38). Last answer cached in
  `notes-cache/` for offline. Replies (hub with `/api/annotations/<id>/replies`): under
  each note the player sends "Got it" (once) or a short reply (≤ 500 characters), the coach answers back (no Got it
  for him); everyone who sees a note sees its replies (they come with the notes, so offline too); sending needs the
  hub (`notes.reply`, `/api/notes/reply` / `unreply`, no queue). A hub without replies sends no `replies` field: no
  reply box. A reply draft survives the list being redrawn. Full screen is the player box (F / button), the video's
  own full-screen button is hidden, or the drawings would not show.
- **Watch together** (`pcs_recorder/watch.py`, `web/session.js` + `session.css`, hub 0.5 `/api/videos`, `/api/sessions`,
  contract in the hub's `AGENT.md`): the coach and the squad watch one game together, every player's view side by
  side, the coach in control (play, pause, seek, speed, large view, drawings live). Never during a game: start / join
  are refused while Apex runs ("Close Apex to watch together"), and when Apex starts during a session the app leaves
  it (`Watch.check_apex`, every 3 s in the websocket thread; hub session goes on for the others, review talk stops),
  the page hears `ended: "apex"` through its long poll (also when hidden) and stops its players. The views are the players' YouTube
  videos: after a block upload `youtube.Uploader.send_to_hub` tells the hub which recordings the video holds at what
  offsets (`offsets` / `durations` kept in `youtube.json`; same retry rules as the scan results; hub before 0.5 = asked
  again after 6 h). Game time 0 = the jump; a view's video time = its `videoAt` + game time. The window never holds the
  key: the app keeps one websocket to the hub per session (key in the header) and the page long-polls
  `/api/watch/poll`; ping / pong gives the hub clock (`offset`). Each page keeps its YouTube players within 0.5 s of the
  shared moment (seek with a learned lead per player; paused = same frame), so a slow PC never holds the others; it
  reports its position and the coach sees who is behind. Players' sound and volume are their own (remembered); the
  page starts muted when the browser refuses autoplay with sound ("Sound on"). YouTube's IFrame API is the only outside
  script; embeds play from the `http://127.0.0.1` page (checked in Chromium; `origin` = the page's own). Private videos
  can't be embedded for others: the default upload privacy is unlisted. Iframes are never moved in the page (that
  reloads them): only their boxes change when the large view changes. Entry: Team tab (coach: games with videos,
  Start session; players: Join) and a join bar on every page while a session runs.
  A player may pause / step (5 s, 10 s, one 1/60 s frame with , and .) their own view: only theirs leaves the group
  ("Paused by you · Back to coach", Esc), reported as `browsing`. Drawings stay while paused and fade over 300 ms when
  the moment moves (timer-based, also in a hidden window); the hub saves them as a squad coach note on the large
  view's recording (no text: they stay on that recording). Coach: pointer dot (hidden after 2 s idle), bookmarks (B,
  one-line note), players' "Look at this" flags (F) with Go. Afterwards the review player shows "Session bookmarks"
  and a "Review talk" switch (`web/review-extras.js`, `/api/library/<id>/extras`, audio downloaded once to
  `talk-cache/` and served at `/talk/<id>`): talk follows the video at the session's speed; talk while paused holds
  the video, plays, then goes on.
  Session plan (hub `/api/coach/plans`, made on the hub's Coach → Session plans): the coach's ordered moments (game,
  time after the jump, one-line note). Team tab: "Start with plan" (coach); in the session a bar above the views shows
  "Moment n of m" with the note on every screen, the coach has Previous / Next (P / N) and Go per moment in the list
  (control action `item`: the hub takes everyone to its game, time and view, paused; a player browsing on their own
  comes back), and "Use a plan…" when the session has none. A hub without plans: no plans listed, nothing else
  changes. When the session ends the hub keeps a summary (who was there and how long, length, moments covered /
  skipped, bookmarks, flags, notes, drawings): the review player's "Watch together" box shows it under the session
  bookmarks, with the plan's moments of that recording's games as buttons (skipped ones dashed).
- **Review talk recording** (`pcs_recorder/talk.py`, coach's app only, only with `comms_consent`): the private OBS
  records the mic and voice-app tracks (the only per-program audio capture available; ffmpeg has none) into
  `talk/` (never the recordings folder), then the two tracks are copied out and the temporary video deleted. Never
  while Apex runs or records: refused then, and `Recorder.tick` stops it before starting a game recording. OBS's
  folder and file name are set back after; if that fails, the next game start prepares OBS again. Segments
  (`talk.segments`) map clock time to game time from the session states seen while recording; uploads wait in
  `talk/pending.json` until the hub takes them (4xx = kept, not resent).
  Everyone in the session agreed (coach's decision 7, 15 Dec 2026): talk records only while the hub's session state
  says `recordOk` (every member who is not a coach said yes to the voice call being recorded, `record_call`; the
  members push carries it at once on join / leave / a new answer). Record pressed while someone hasn't: OBS waits;
  someone without a yes joins: OBS pauses (`Talk.consent`, `gaps` left out of the audio by `talk.segments`), the
  coach reads "Talk not recorded: <name> hasn't agreed"; goes on when he leaves or agrees. A hub that doesn't send
  `recordOk` = not recorded. OBS can't pause = talk stops (what was said before is kept). Guests in the call who
  are not in the session aren't known.
  The coach's websocket to the hub dropping pauses talk too ("Talk paused: connection to the hub lost", `Watch.on_lost`
  -> `Talk.link_lost`): only the first whole session state after the reconnect (websocket back) can let it go on.
- **Clips for Discord** (`pcs_recorder/clips.py`, `web/clip.js` + `clip.css`, idea #8, 19 Nov 2026): review player →
  Clip (key C): start / end (Here buttons, keys I / O, or a typed time) or a moment from the list (events, own marks,
  coach notes, session bookmarks) with 3-30 s before / after; the range shows on the timeline. Sound: the recording's
  own tracks except the voice-app track (it holds teammates' voices without their own consent; the server refuses it
  too), plus downloaded teammates' mic tracks, each at its offset per game: only when the player shares their own
  track (`teamtracks.active`) and the hub's `/api/team-tracks` lists that track at that moment with `share_clips: true`
  (the teammate's own "Allow my voice in teammates' clips", setting `share_clips`, off by default, sent with
  `PUT /api/me/sharing`: sharing the mic does not cover clips, coach 20 Nov 2026). A teammate who said no since the
  download, no clips answer, an older hub without the field, or a hub out of reach = left out, listed under the clip. Coach notes on screen in the range
  (text + drawings, as the player shows them) are drawn with Pillow on transparent PNGs at the clip's size and laid
  over for their time. Discord = under 10 MB (aimed at 9.0 MB: AMF overshot by 6 %; bitrate from the length, 1080 /
  720 / 540 / 480 and 30 fps as it drops, at most ~3 min with sound; encoded again lower if still over 10 MB); Full
  quality = the recording's size and frame rate, ~20 Mbit/s at 1440p60 (a fixed quality gave 58 Mbit/s). H.264 + AAC
  MP4, yuv420p, faststart. Encoder on the recorder's card (NVENC / AMF / Quick Sync from `s.encoder`), decoding on the
  card (`-hwaccel d3d11va -c:v <codec>`: AV1 needs the decoder named), then the card's encoder with CPU decoding, then
  x264. Measured on the coach's RX 9070 XT, AV1 1440p60: 30 s -> 9.5 MB in 11 s, 85 s -> 9.6 MB in 30 s. Never while
  Apex runs or a game records (refused; Apex starting stops it, `.part` removed), below-normal priority, one at a time.
  Saved in a `Clips` folder next to the recording (the Recordings list doesn't look inside; retention never touches
  it). Show in folder (`explorer /select,`) and Copy file (CF_HDROP + "Preferred DropEffect" copy, paste in Discord
  with Ctrl+V) act only on clips the app made in this run. Nothing is uploaded.
- **Map panel** (`app/web/minimap.js`, `pcs_recorder/minimaps.py`, hub 0.5.2 collection `minimaps`): the review player
  draws the player's path (the scan's `seen` rows: debug-overlay x, y, not while spectating, from the jump to `tEndGame`;
  without the overlay the HUD minimap's reads from `minimapTrack`, `pcs_server.seen_rows`, `seenFrom: "minimap"`)
  on the game's own minimap, with the marker at the video's moment, the landing and the harvesters (map % = picture
  fraction). World -> picture: `(x - pos_x) / scale / size`, `(pos_y - y) / scale / size` (the game's transform, from the
  hub document). The pictures are EA's: the coach uploads them to the hub (`tools/upload_minimaps.py` in the hub repo),
  each app downloads them with the key into the data folder (`minimaps/`), never in this repo. No hub / no key: "Minimap
  needs the team hub"; no picture (Olympus) or map `?`: "No minimap for this map yet". Drawn on changes only (time,
  view, size), never in an animation loop. Key M = map (mute moved to U).
  Also on the map: ring circles when the scan has `games[].ringCircles` ({t, x, y, r} world, or {t, mapX, mapY, mapR} in
  map %, or [t, x, y, r]; passed through `GAME_FIELDS`; the last one bright, the one before faint), the ring a ring
  console revealed (`games[].ringReveals`, the green disc read on the full map, map %; coach's answer to question 98,
  5 Dec 2026: a green circle with a light fill, from its first read, only the latest one), our squad's kill
  feed lines (so far) and the coach's notes, both placed where the player was at that moment, and with the Squad switch
  the teammates' paths (`pcs_recorder/squadpaths.py`, `/api/squadpaths`): only from what the hub already gives any key
  (`/api/db/timings` gameKey + `recording.jumpAt`, `/api/scans` + `/api/scans/<id>/file` samples), in game time, cached
  in `squad-cache/` for offline. Rosters (hub with rosters, Dec 2026: two equal squads of one team): only the
  player's own roster's paths (`/api/rosters` `me.roster` + members, or the document's `roster`; coach = roster 0 =
  everyone; an older hub = everyone); Settings → Team hub and the Team tab show "Roster: <name>" from `/api/me`
  (`hub.roster_of_me`). Teammates' mic tracks are filtered by the hub (`/api/team-tracks`). Watch together shows the large view's player on the same map (`wtMapSetup` /
  `wtMapTick` from `session.js`'s 4-per-second tick). Redraws: at most 4 per second, none while the window is hidden.
- **Hub backup copy** (`pcs_recorder/hubbackup.py`, coach's hub key only, hub 0.5.4 `GET`/`HEAD /api/backup/latest`):
  a second copy of the hub's nightly zip (`pcs-hub-<yyyymmdd>.zip`) on the coach's main PC (coach's decision, 17 Nov
  2026: "Yes, also on E:"). Settings → Team hub shows "Hub backup copy" only when `/api/me` says coach (asked at most
  every 6 h, or by Test). Folder default `E:\PCS Hub backups` when an E: drive exists, else off; never the Windows
  drive (refused). Once a day from 04:00 (or the next app start after), only while Apex is closed and nothing records,
  scans or records review talk (not even a request then): HEAD, skip if that date is there, download at background
  priority to `.partial`, check size + zip, rename; Apex starting meanwhile stops it (not a failure). Keeps the newest
  N (14, at most 14, none 14+ days older than the newest: decision 8, 15 Dec 2026) files named exactly `pcs-hub-<8 digits>.zip`, nothing else touched. No pop-up: one Activity line
  "Hub backup copy failed: <reason>" after failures on 3 days in a row. State in `hub-backup.json` (never the key).
  `/api/backup` is an admin route: the hub's public address answers `403 admin_local_only` whatever the key (a HEAD
  has no body, so `_refusal` asks once with GET for the code). That reads "The backup copy works only on the hub's
  home or Tailscale address" and the coach role stays (19 Dec 2026: it said "this key isn't the coach's"). With the
  address `https://hub.godspot.cc` (`PUBLIC_HOSTS`) the app looks for the same hub on this PC before the key goes
  there (`HubBackup.source`): the public hub's keyed `/api/status` over https gives `hub_id` (non-secret, hub kv) and
  `http_port`; `http://127.0.0.1:<http_port>/api/ping`, asked without a key, must give that same `hub_id`. Proved =
  the copy uses the local address; anything else (no answer, `{"ok": true}` alone, another id, an older hub without
  `hub_id`) = the public address and the message above. The key never goes to an unproved local service.
- **Scanner robustness**: never trust a single read. Ring clock via countdown consistency, harvesters only if
  seen in ≥ 25 % of map opens, feed lines matched by time AND names. 4:3 stretched recordings are supported.
  **1080p** (odd-resolution audit fix 1, 17 Dec 2026): the HUD scales with the screen's height, so a 1080p recording
  is the 1440p picture at 0.75 scaled back up x1.33: same places, softer text. Synthetic HUD pictures through a real
  1080p H.264 file (`test_readers_at_1080p`): ring clock, own stats and playlist emblem read as at 1440p, layout votes
  16:9, no wrong value. The squads counter's 16:9 reader read nothing there; on recordings 1200 high or less
  (`pcs_scan.soft_text` -> `HUD.SOFT`) `SquadsLeft43` (soft text, confirmed by the own-stats digit test) is tried after
  it (`HUD.read_squads`; also in `tools/region_cache.py` / `check_set.py`, from the cache's `size` / the recording).
  All 60 counts on synthetic 1080p (dark plate): none wrong, but counts ending in 6, 8, 9 and 60 are never read (its
  second digit test refuses them), so the first `squadsLeft` entry is not the start count and the last may be above the
  placement: such games carry `squadsLeftSoft: true`, the scan `perf.softText: true`. Not checked on real 1080p
  footage yet (no 1080p recording on hand; the check sets are 1440p): run check-scan on a 1080p copy before a release. The debug overlay is engine text (not scaled like the HUD): at 1080p it likely reads nothing.
  **Crash joins of two sizes** (audit fix 5): parts recorded at two sizes or with two codecs (screen or encoder changed
  between the crash and the restart) are not joined (`stitch.different_formats`, before ffmpeg): kept as separate
  recordings, "Not joined after Apex crash (the parts were recorded at different sizes: ...)".
- **Game end**: `games[].tEnd` is the last drop screen / legend select / full map frame (often = `tStart`), kept for
  compatibility. `tEndGame` (1.10.9+) = the last in-game HUD read (ring clock, squads counter, own strip, full map)
  before the next game's start; the debug overlay alone does not count (it also shows in the firing range). Ring
  phases first seen after the next game started are dropped from a game; a countdown ending after `tEndGame` has
  `endsAfterGame: true` (the player died before that ring time). `scannerBuild` says which build made a scan
  (`1.10.9+dev.52` for a test build, `+source` from source); `scanner` stays the plain version.
- **Scanner speed**: readers take the uint8 frame and make int16 only the small areas they compute on; per-pixel
  min / max over the colours use `pcs_hud.minmax` (channel planes), never `.min(2)` / `.max(2)` / `np.ptp(axis=2)`,
  which are about 8x slower. The weapon match (the biggest reader, ~30 ms per new feed line) does numpy's irfft2 in its
  own two steps and the second only on the rows it keeps (bit-identical, -30 %); debug overlay cells are compared with
  all glyphs at once (19 Nov 2026: analysis 41.5 -> 33.9 ms per keyframe). A speed change must give identical results: compare every reader old vs new on the
  region caches (0 differences) and the check set table.
- **Scan plumbing** (18 Nov 2026, to keep the scan unnoticeable): `keyframes()` reads ffmpeg's pipe unbuffered
  (`bufsize=0`, `readinto` one new buffer per frame). The old `bufsize=10**8` + `.read(n)` cost 134 ms and 0.18 CPU-s
  per keyframe, mostly kernel time; now 25-30 ms and 0.08 CPU-s, same bytes. A 127.0.0.1 socket was measured too: no
  faster, ~12 % more CPU, so not used (the study blamed the pipe; it was the buffer). A recording is cut into the same chunks as
  before (`default_chunks`: half the CPU threads, max 8; results depend on the cuts) but only `WORKERS` (2) run at a time (~360 MB each; whole scan < 1 GB).
  Each finished chunk is kept in `<out>/<name>.partial/` (pickle, keyed by file size/time, cuts, decoder, layout,
  build) until the scan completes: when Apex starts, the app stops the scan (`core.stop_tree`, nothing stays in
  memory) instead of suspending it, and the next run goes on from the chunks still to do. `result_files` never
  sends `.partial`. 4:3 stretched views fill only the boxes their readers look at (`view_top` rows 0..640).
  `keyframes()` raises when ffmpeg ends with an error code before the chunk's end (killed with the scan tree, a decoder
  crash): such a chunk fails, is never kept as finished (20 Nov 2026: a chunk cut short at 4155 s of 18 Nov 22.28 was kept
  in `.partial`, and the rerun lost a game's last 7 minutes, the next game and every feed line up to the next chunk).
- **Scan on the team server** (`pcs_recorder/serverscan.py`, hub `hub/scanjobs.py`, setting `server_scan`, off by
  default; prototype 19 Nov 2026): the headless scan process (`pcs_app.py --scan`) first tries the hub. It makes a
  light copy (stream copy of the keyframe packets + the game track, never another track: none when "Game sound" was
  off, `serverscan.game_track`; `-copyts`: ~0.7-0.95 GB per hour, seconds, no decoding),
  sends it through `/api/uploads` kind `scan-source` with the recording's length, this PC's chunk count, decoder family
  and scanner version (results depend on all four), and polls `/api/scan-jobs/<id>`. The scanner's 60 fps reads
  (`pcs_hud._corner`: frame-exact jump, landing, ring 1) need frames between keyframes: with `--clips DIR` the scanner
  reads them from clips (cut `-ss a -t d -i rec -c copy -copyts`; `-t` before `-i`, or the clip comes out empty) and
  lists missing windows in `<rec>.needs.json`; the hub's first pass asks the app for those clips, the second pass
  re-uses the chunks (`--keep-chunks`) and only redoes the end. `--duration` cuts the chunks where the whole recording
  would. Results land in the usual results folder and are sent as after a local scan. Any failure (worker off 409,
  other scanner version 409, old hub, failed job, > 3 h) = local scan at once. Checked identical to a local scan (all
  of scan.json / feed.json but perf, scannedAt) on 3 recordings, CPU and GPU decoding.
  **Scrim and ranked only** (coach, 5 Dec 2026, question 100: "scan on the pc first for the gamemode, isolate the scrim
  and ranked games, disregard everything else for the server"): before the light copy, `ServerScan.check_modes` runs
  `pcs_scan.mode_probe` on this PC: one keyframe every `PROBE_EVERY` (3) s (`keyframes(every=)`: ffmpeg's `select`
  first in the chain, the others never converted or piped; ~40-50 ms per probed keyframe on the coach's PC, ~40 s for
  40 min of recording), the scanner's own mode signs only (legend select rank badges, banner word, drop screen, ring
  clock, RP panel, playlist emblem, Firing Range box). Reads are cut into stretches at the pre-game screens (a gap of
  `PROBE_GAP` 240 s starts a new one): `ok` (drop screen or a ranked sign; an unnamed emblem ignored, as `mode_seen`),
  `other` (pubs / Wildcard named by >= 3 emblem reads or the banner word, even next to a ranked sign; an unnamed
  playlist emblem alone), `unknown` (>= `PROBE_GAME` 10 ring clock reads and nothing names the mode), `none` (lobby).
  Firing Range time is allowed (coach, 6 Dec 2026, decision 120: his ranked sessions start with a Firing Range warm-up
  in the same recording): every read inside a Firing Range stretch (`range_stretches` +-`RANGE_PAD`) is dropped before
  the stretches are judged, so it counts neither way (a Firing Range-only recording has no game: scanned here). An
  answer kept by the first rule ("Firing Range time") is read again.
  Sent only with an `ok` stretch and no `other` / `unknown`; else Fallback = scanned here,
  nothing made or sent, the reason in scan.log. A probe that fails = not sent. The answer is kept in
  `server-scan.json` (`probe`, with the file size), so a scan stopped by Apex doesn't probe again. 16:9 only: a 4:3
  stretched recording reads nothing and scans here. `pcs_scan.py --mode-probe <rec>` prints the answer. The hub is
  unchanged (it never knew the mode; older apps still send everything).
- **GPU and CPU decoding give the same scan** (20 Nov 2026, `pcs_hud.sw_format`): AV1 / HEVC / H.264 decoding is exact,
  so the GPU and the CPU decode the same YUV values (0 different frames, coach's RX 9070 XT d3d11va vs libdav1d). The
  differences came after: a GPU decoder hands frames over as NV12, the CPU as yuv420p, and ffmpeg's NV12 -> RGB route
  rounds differently (84 % of RGB values, up to 51 apart), which moved legend select, feed lines, care packages...
  With a hardware decoder the scanner now puts `format=<the CPU decoder's pix_fmt>,` first in every `-vf` (keyframes
  and the 60 fps corner reads): a lossless repack, then the CPU's own RGB route. Full scan of 15 Nov 17:09 (4 games,
  1,832 feed lines): GPU = CPU on every field of scan.json and feed.json; before, 1,827 vs 1,832 lines, kills /
  knocks per player and care packages differed. Same speed. So a scan no longer depends on the player's GPU, and
  the team server may decode on its own GPU. 10-bit recordings (P010) are repacked the same way but were not tested.
- **Leftover unpacked copies**: the onefile exe unpacks ~600 MB to `%TEMP%\_MEI*` per start (and per scan); a crash or
  forced stop leaves it. At start the app removes such folders only when they hold its own files (`BUNDLE_MARKERS`),
  are not its own, are over 10 min old and not in use (Python's DLL, loaded by any running copy, can't be deleted:
  it goes first, a refusal keeps the folder) (`pcs_core.clean_old_unpacked`).
- **Debug overlay POS reads** (`pcs_hud.read_dbg`, 18 Nov 2026): the glyphs are matched as 9 x 7 black / white cells,
  and a cell that fits no digit is '?'. The POS line must be three numbers from the line's start with a gap cell
  between them (`POSRX`): the decimal point may read '-' or '?', the gap '-'; any other '?' makes the line unread.
  Before, '?' could stand for the decimal point anywhere (15?63 read as 15.63 for 15863.63), a '?' in place of a
  minus or first digit was skipped (?1607 for 11607, lost signs), and numbers were picked from anywhere in the line.
  Checked against the HUD minimap position on 4 recordings (4,950 moments): wrong POS reads (> 1500 units off) 82 ->
  15 (1.9 % -> 0.4 %), POS read at 89 % -> 83 % of those moments; no value that both versions read differs.
  8 / 9 confusions (3-4 pixels apart; ties are common) are still possible: 10 of the 15 left are on 7 Nov.
  `landing` takes VEL also from frames whose POS was refused (the free-fall start was found through them), and
  `clean_pos` no longer flips the sign of values within 3000 of 0 (a landing at x 748 was turned to -748).
  47 landings on the 4 recordings: no place name changed, one landing 6,471 units off is now 202 off, two moved by
  0.5 % within the same place.
- **Landing place**: the debug overlay's world position (`POS`) at landing → map % (`pcs_hud.to_map`, `CAL` per map)
  → POI (`pcs_scan.landing_poi`). The app's map pictures (`pcs_maps.json` space) are framed like the game's own
  minimap, so a map's game transform (`_game_tx`) works directly. WE / SP use values fitted in Oct 2026, BM the
  game transform checked on 12 own-arrow / POS pairs (rms < 0.8 %), ED the game transform since 16 Nov 2026 (coach's
  decision: 13 pairs, rms 0.33 / 0.49 % against 0.74 / 0.69 % for the Oct fit; none of the 16 known ED landings changed
  place; Oct values kept in a comment), KC the game transform unchecked
  (`mapCalibrated: false`), OL none yet. Each `games[].calib` entry (own arrow on the full map) paired with `POS`
  just before and after it is a calibration pair; the arrow blob is sometimes wrong (reject outliers). BM and KC
  have POI centres only: a landing more than `POI_NEAR` (12 %) from every centre gets no name (Broken Moon's middle
  has POIs since PR #41: Quarantine Zone and others).
- **POI names** (20 Nov 2026, coach's greenlight of game-file idea 3): `pcs_maps.json` names and centres follow the
  game's own minimap labels (Season 31 level scripts; derived names and numbers only, never EA's files): a POI the game
  labels carries the label's text (or the zone's full name when ours already was that), its centre is the label spot
  (WE, ED, SP, BM, KC; Olympus centres kept: our OL picture is not framed like the game minimap). `aliases` = our
  earlier names, the game's other form and EEC / ALGS names ('Skyhook West' = Trials, 'Canal' = Canal Plaza). POIs the
  game doesn't label (Bean, Jurassic, Trident, Canal Plaza...) keep their names. Scans store POI ids, which never
  change, so old scans show the new names and nothing splits. `eec.resolve` finds a POI from any name (EEC's
  'MIRAGE A TROIS (6)', an alias; a name two POIs share = none) and `compare_drop` compares ids. The page asks
  `/api/pois` for names: always the game's English names, in every app language (coach's rule 19 Nov 2026: game
  words stay English; the hub's Loot Book has its own EN / FR / KO switch). The app never asks the hub's names table. Builder (private): `pcs-handoff\tools\poi\game_pois.py`.
- **Kill-feed weapons**: `pcs_hud.Weapons` compares each new feed line, at full size, with the game's own weapon
  icons (the feed draws them mirrored) and adds `weapon`, `weaponName`, `weaponScore`, `arrow`, `event` to the line
  (red arrow = knock, none = kill). The icons are a private file, `pcs_weapons.npz`: git-ignored, never bundled,
  built on the coach's PC. Players get it from the team hub when it has one (`pcs_recorder/weaponicons.py`:
  `/api/db/weaponicons/current`, 404 = none; `/_blob/<asset>` downloaded with the key only when the asset id changes,
  checked with `icons_valid`, a refused asset is not downloaded again; the Team link is then optional), else through
  Settings → Team link (a Google Drive "Anyone with the link" file). Re-checked every 6 hours, saved in the data folder. `drive.file` sign-in can't read a file someone else
  shared, which is why it is a pasted link. No file = no weapon names, scan otherwise unchanged.
- **Kill-feed lines in Ranked** (20 Nov 2026): the feed's text ends ~85 px in from the box in Ranked (the rank emblem
  sits further in), ~55 px in pubs; `Feed.read` takes a line whose text ends within `RIGHT` (100) px of the box. Before,
  only lines ending within 60 px were taken, so a Ranked line was captured only when something bright happened to sit
  behind its right end: most Ranked kill lines were never read (7 Nov / 17 Nov: our knocks, `[Bleed Out]` kills, badge
  lines). Our kills that give RP read `[badge] killer [weapon | Bleed Out | ability] [badge] victim +N RP`
  (`rp_parts`: the number by `pcs_ranked.feed_rp`, the victim's badge by `victim_badge`): the victim's badge is left out
  of the victim's name (it is blue / teal like a squad name: both sides read 'squad' and the kill was dropped), a gold
  skull before it = headshot, the green '+N RP' (also a fading one, `green_end`) is cut off so the name's shape matches
  the same line before its RP showed; a weapon line with '+N RP' is a kill by us (knocks give no RP: a red arrow there
  is a red screen) and `rp` is kept on the line; a line with no weapon icon (`[Bleed Out]`, `[Finisher]`, an ability)
  with '+N RP' and the victim's badge is our kill (`rp_kill`, killer colour when read). Captures of one line
  (`pcs_fights.squad_lines`): each counted line is followed through its captures; a capture is that line again when it
  fits its LAST capture (same place +-15 px or lower: lines never move up) or has the same enemy name. Same place within
  10 s: names roughly alike (60 of 144 points) or a thin (half hidden) shape; moved down: the same, the colour may be
  read 35 degrees off over a red screen; a line on one of us (enemy name left of the weapon, read over scenery): same
  event and weapon within 10 s (kill: 25 s) at the same place or lower is that line whatever the name; '+N RP' kill
  lines with the same number are compared without weapon (misread over red) and colour. Lines while the player is dead
  and spectating (`dead_spans`: 2 s after each `ownDeaths` to his respawn, and 5 s after `tEndGame`) are not ours: the
  game spectates the killers and colours their names. Colour against the background (`_name`, coach's decision
  21 Nov 2026): the plate is see-through, so on a bright orange / yellow / red / blue screen the background between
  white letters passed the colour test and outnumbered them (about 1 in 30 new Ranked lines read an enemy as ours); a
  name is drawn white or in its squad colour, never both, so a word whose ink is more than `NAME_WHITE` (8 %) white gets
  no side (squad names on our recordings: at most 5 %; white names over coloured screens: 9 to 40 %). Left: a bright
  patch next to the weapon icon with no letters (7 Nov 4482), and coloured names of other squads. Measured: see "Fights" and the PR.
- **Best capture of a feed line** (1.16.3, coach 19 Dec 2026, after the cursor went into recordings in 1.16.2): `Feed`
  used to keep the FIRST capture of a line; a cursor over it then (white over our orange name read it as an enemy's, or
  over the weapon icon) stuck, although the next keyframes showed it clean. Each line now keeps its capture (text mask +
  pixels, `_keep`) and every later capture is compared with it (`_cover`): alike = nothing (most captures stop at a plain
  XOR); different in ONE spot (<= `SPOT_W` 90 px wide, >= `SPOT_MIN` 20 px, < 3 % of the ink elsewhere) = something over
  one of them; the side with more flat near-white pixels (all channels >= 200, 5 x 5 erosion, `FLAT_MIN` 12: a white
  cursor's body; red arrows, skulls, coloured names and most scenery don't count) is the covered one ('kept' / 'new',
  else 'unsure'). Kept covered = this capture is read and replaces the reads + picture unless it reads less (no weapon,
  fewer names, weapon score > 0.03 lower) or is another line's read (`_other_line(names=False)`: another event, weapon
  or marker); unsure = only a strictly better read (`quality`: weapon, names told, score)
  wins, and only for an incomplete line. At most `BEST_LOOKS` (3) re-reads per line, within `BEST_S` (8 s) of its first
  sight (the same shape later can be another line). A capture whose shape doesn't match any recent line (a big cursor
  makes the band taller) is still that line when it is where the line was last seen, <= `MERGE_S` (2.5 s) after, differs
  in one spot with a near-white area on one side ('kept' / 'new'; 'unsure' = a line fading or sliding in: stays a line
  of its own, as before), and its read is not another line (`_other_line`: other weapon, ANY other event (a knock then the kill
  of the same player, same names and weapon, is the commonest pair: review of #200), other marker, other name shapes
  where both reads gave the name a side). A cursor hiding a knock's red arrow therefore still leaves that capture as a
  line of its own, as before. The line keeps `t` / `y` of its first sight;
  `bestT` / `bestY` (new, optional) = the capture its reads come from. Side effect on clean footage: a few repeat
  captures that used to be saved as extra lines are merged into their line, so `feed.json` has a few fewer lines and a
  few per-game squad counts lose a double count (checked by eye, see the PR); no kill or knock line lost on the
  recordings checked. Can't help:
  a line covered on the only keyframe it was on screen (6 Dec 16:51, 601 s: the death screen came 1 s later).
- **Legend select screen**: `pcs_hud.Legends` recognises the squad roster at the top left before a game (ranked:
  rank badges left of the slots; other modes: no badges, roster 114 px further left). A screen seen for 8 s to
  2 min starts a game (`games[].select`: `tFirst`, `tLast`, `ranked`, `squad[]` with `slot`, `legend`, `self`,
  `hue`), so games no longer merge when nobody opens the map. Legend names need the portraits, stored in the same
  private file as the weapon icons under `legend_<name>`; without them the screen still starts a game. A slot shows
  the legend a player is looking at before their turn: the last read with a coloured frame wins. The coloured frame
  and the player's own (coloured) name are found by pixels of the number badge's colour, never by a median hue over
  a window: the screen's background is often a saturated orange right behind them, and the hue test flipped with tiny
  pixel differences between the CPU and GPU decoders (7 Nov, one game: octane on CPU, pathfinder on GPU; the screen
  says octane). Look-alikes: the lobby's party list (rejected by position), odd single frames (rejected by duration),
  and the orange background filling the badge window at the wrong roster position (rejected by size). 4:3 stretched: see
  "4:3 stretched top band".
- **Loading banner**: `pcs_hud.Banner` reads the mode word and the map word shown at the top left while players
  connect, by letter shape against `scanner/pcs_banner.json` (a table built from our own recordings, English
  only: ranked (RANKED, and RANKED - DROPZONE read as one word since 17 Nov 2026), wildcard, pubs (the word TRIOS
  of pubs trios); SP, ED, BM so far). The table's mode keys are the
  scanner's mode values, not the on-screen words. It gives `games[].banner`, the map when nobody opens it, and the
  `wildcard` / `pubs` mode and label. An unknown word is kept as `modeSig` / `mapSig`: name it in the table to
  teach it (pubs duos and other playlists are still unknown).
- **Squads left**: `pcs_hud.SquadsLeft` reads the number in front of "SQUADS LEFT" (top right) once a second,
  digit shapes in `pcs_banner.json` (`digits`). `games[].squadsLeft` = `[[t, n], ...]`, each lower count the first
  time it was read twice; the count never goes up inside a game. The last entry while the squad is alive is close
  to the placement. 4:3 stretched: `SquadsLeft43` (see "4:3 stretched top band").
- **4:3 stretched top band** (19 Nov 2026): on a 4:3 stretched recording (1440 x 1080 stretched to 16:9) the legend
  select screen, loading banner, playlist emblem, squads counter and own stats strip are read on the scanner's remapped
  top (`view_top`: rows of the top band x 4/3, same as the ring clock and kill feed). The game draws that HUD at its
  4:3 render size, so text is softer: `Legends43` (own name: little colour left, `MINE` 5), `Banner43` (white cut 190,
  70 cells), `SquadsLeft43` (white cut 200; each digit must also be read the same by the grey own-stats test, font 'B'),
  `OwnStats43` (lower ink cut, plate rows further out, the table's shapes softened (`_soften`), the damage and team
  assists ('knocks') icons joined from their pieces; `read` also gives `_seen` = numbers whose place was found: a game total is refused
  when its number was seen but not read twice after its last read). Layout known (`mode`, or votes for stretched) =
  stretched view only; while nothing is known in a chunk (votes tied) both views are read and the select read whose
  named slots score higher wins (the 16:9 reader "reads" a stretched roster with slots misplaced); a stretched banner
  read must name its mode or map then. 16:9 recordings: identical scans (4 recordings, 18 games, every field of
  scan.json and feed.json). Checked then on synthetic stretched copies only (`tools/stretch43.py`): the legend select
  part was wrong on real footage (see "4:3 stretched, real recording"): per keyframe never a wrong number for own stats (2 recordings, ~2,400 keyframes), squads 1 wrong
  read (a higher count, ignored by the timeline). Not done: 16:10 (1728 x 1080) stretched, the RP panel / RP lines,
  minimap, squad cards, bars and heals (bottom band) on stretched recordings.
- **4:3 stretched, real recording** (16 Dec 2026, the coach's 15 Dec 20:42 session: Apex 1280 x 960 stretched, recorded
  2560 x 1440; the only real 4:3 footage so far, 3 ranked Storm Point games). The game files' rules hold (pcs-next
  research note 13): top HUD x unchanged, y x 0.75 from the top (`view_top`, also the minimap: at the top, not 180
  design units lower); bottom HUD (squad cards, own bars, abilities) y x 0.75 from the bottom, heal panel and the
  summary screen's cards from the centre line, the summary's title band from the top (`view_low`, `view_recap`).
  Exceptions: the legend select roster is scaled by the screen's height (same rows as 16:9, x distances x 4/3:
  `view_roster`; the old squashed guess never found it, so main found 1 game of 3), and the debug overlay is engine text
  at the render size (12.79 px per character, POS glyphs from row 74, VEL from 108; `read_dbg43`, glyphs `dbg43` from
  that recording; with adaptive resolution the text size changes now and then: those frames read nothing). The 16:9
  readers run on these views: legend select (`Legends43`), recap (`pcs_recap.read(view, MARGIN43)`: 8 / 6 / 9 lead by
  only 0.03..0.04 once the rows are scaled back up), minimap, landing (POS), squad cards, own bars and knocks, heals and
  abilities, RP panel and RP feed lines. `SquadsLeft43` drops white specks under 8 px (the plate's checker pattern);
  `OwnStats43` adds the shapes of the dev games (`strip43`) to the softened 16:9 ones. Own damage on 4:3 (16 Dec 2026,
  game 2 read 342 for 386): the red flash after each change is read too (`OwnStatsRed43`, icon place x 2235..2315: a
  short 4:3 number moves the icon right); right of the damage icon a digit may be 21 rows tall and the digits 2 rows
  apart (round tops, the flash's soft rows), a lone plate dot on top is trimmed (`TRIM`), a tall digit is cut to its
  real ink before comparing, three digits run together are cut in three; a digit whose overall lead is too small is
  compared again with each digit within `PAIR_NEAR` on the cells where their shapes differ (bold 8 / 6). Kills /
  assists / team assists and every 16:9 reader unchanged. Still 16:9 only: ammo, inventory,
  legend bans. Check set `pcs-handoff\checkset\checkset-43.json` (games 1-2 dev, game 3 held, split before tuning;
  `tools/check_set.py score ... --video <folder> --layout 4:3`); numbers in the PR (one session only). 16:9 scans
  unchanged (every field of scan.json / feed.json on a 2 h recording; all readers on both region caches).
- **Own stats**: `pcs_hud.OwnStats` reads the recording player's kills, assists, team assists (reader key `knocks`:
  legacy name) and damage from the strip under the squads counter. Nothing there is at a fixed place (plates come and
  go, the group shifts left as numbers grow, pubs has no team assists plate and smaller kills / assists digits): the strip is cut into white shapes (brighter than the
  plate behind them) and dark shapes on bright plates, and each number is found next to its icon (damage digits end at
  x = 2336). Digits are compared as grey 12 x 18 cells, each at its own contrast, with the shapes in `pcs_banner.json`
  (`strip`: per size 'S' 17 px, 'B' 22 px, 'K' team assists (legacy letter); 'X' = not a digit); a doubtful digit = no number. Kills need
  the skull icon left of them. For about 2 s after a number changes the strip flashes red (icons red / pink, digits
  still white): `OwnStatsRed` reads it again with the icons cut on the red channel, only when no damage was found and
  the damage icon's place is red (`flash()`); 357 more keyframes read on 5 recordings, none inconsistent, a change
  read ~1 s earlier on average (kills 19 of 48 changes), per-game totals unchanged (21 Nov 2026). The third number
  ('knocks', Ranked only: pubs and scrims show no such plate) is not the player's knocks: it is Ranked **team
  assists**, the kills the player's squad made that he did not take part in (no kill, no assist from him) (coach,
  15 Dec 2026, while labelling; it never moved on his own knocks on the 17 / 18 Nov Ranked recordings). The player's
  real knocks show only at the very end of a game, on the end-of-game summary screen (`games[].recap`, pcs_recap below).
  `own.teamAssists` (+ `teamAssistsAt`, `teamAssistsLastRead`) has the value; `own.knocks` (legacy name: this is team
  assists) and `own.participation` (the name used 21 Nov - 15 Dec 2026) keep the same value for the contract. The
  review shows it as "Team assists" ("Assists d'équipe"); never use `own.knocks` as knocks. `games[].own` (+ `damageReads` = [[t, value], ...]: the damage reads as change points plus the last read, for the
  hub's damage per life, decision 35) = for each number the value of the last two reads of the game, which must
  agree (+ `...At`, `...LastRead`); none when values read twice went down, or when the number stopped being read
  > 10 s before the strip did. Damage often grows in the last second of a game (final fight), read once: by the
  coach's decision (16 Nov 2026) that last read counts when it is above every earlier read of the game and at most
  `SINGLE_JUMP` (250) above the read before it (largest real rise between two reads seen: 178); then
  `damageSingleRead` is true. Kills, assists and team assists keep the two-read rule (no last-second single reads to check
  the rule on). Reads taken while spectating are dropped. Check set (dev and held-out games): no wrong read; damage
  totals right in 15 of 15 games (5 rest on a single read). A misread units or tens digit that comes out higher
  would still pass the single-read rule: it relies on the digit test (no misread seen in ~9,000 reads).
  The previous "damage misreads" at game endings (355/375, 262/297, 1123/1151) were real: the number grew 1 s later.
- **End-of-game summary** (`pcs_recap.py`, 16:9 and 4:3 stretched (`view_recap`), ~0.1-0.3 ms per keyframe): after the squad is out (or wins) the
  game shows a title band ("SQUAD ELIMINATED" red, "MATCH SUMMARY" green after the champions' podium, "CHAMPIONS" gold)
  with "SQUAD PLACED #n" / "TOTAL KILLS WITH SQUAD n" (big yellow, slides in ~1 s late), and one card per squad
  member, **the recording player in the middle**: Kills / Assists / Knocks (orange "k / a / n": the player's real
  knocks), Damage Dealt ("1,910"), Survival Time (m:ss), Revive Given, Respawn Given. Seen in Ranked and in scrims
  (custom lobby, before GAME OVER) on the Oct - Dec 2026 recordings; players often switch between it and spectating,
  and it can be on screen for a single keyframe. Numbers sit at fixed places on the finished screen (cards' numbers at
  x 310 / 1017 / 1724, rows 552 / 646 / 739 / 833 / 926 at 1440p); while it slides in nothing is read (a number must
  start at its card's x with clear rows above and below; a comma reaches 4 rows under its row). Characters: 12 x 18
  grey cells at their own contrast against `pcs_banner.json` `recap` (sizes 'S' numbers, 'B' title band; built from dev
  truths by `tools/recap_signs.py`); comma and colon by place; a doubtful character = no number. Per game (`attach`,
  reads from the game's start to the next game's start): `games[].recap` = {t, reads, fields {kills, assists, knocks,
  damage, survival (s), revives, respawns, placement, squadKills}, mates [left card, right card], banner}; a value
  needs two keyframes that agree and no other value read twice; no screen read = no `recap` key. A screen read on one
  keyframe only (the player went on to spectating: up < ~2 s, 4 of 33 games in the check set) is read again on the
  frames between keyframes (`pcs_scan.recap_frames`: 10 a second from 1 s before to 1 s after, only the screen's rows
  decoded, the 4:3 view on stretched recordings; on the team server from a clip, asked like the 60 fps reads): a value
  then needs frames >= 0.5 s apart that agree, no other value on two frames, none on the keyframe (`fineReads` = frames
  that read the screen). Knocks (16 Dec 2026, per game, every keyframe): dev 12 / 12 (each dev game cut down to a single
  keyframe, first or last: 24 / 24, every own and teammate field right, 0 wrong), held 18 / 19 (16 / 19 before; the
  one left is a screen still sliding in), split 2 4:3 1 / 2 (the other up for 0.3 s), never a wrong value. Check set
  `pcs-handoff\checkset\checkset-recap.json` (split by date before tuning: dev 2 Oct, 25 Nov, 4 Dec, 6 Dec 16.51;
  held 5 Oct, 6 Dec 21.31, 7 Dec; footage from split 2, after 15 Dec 19:00, is a separate group), scored on the
  recordings (`check_set.py score ... --video <folder>`) and per game on every keyframe of the 10 VODs: no wrong
  value anywhere (dev 108 / 108 fields, held 97 / 113, the rest unread: two games whose screen showed on one keyframe,
  big '5' / '9' never seen in dev), no recap on a game without one. Since 16 Dec 2026 the set has 33 games (held: 14 Dec
  21.12, 15 Dec 10.40 / 11.16 added; `split2`: 15 Dec 20.42, 4:3 stretched, truths with `layout: "4:3"`): split 2's
  screen is the same. Not seen yet: duos (two cards). The review player doesn't show these values yet.
- **Ranked RP and rank badges** (`pcs_ranked.py`, table `pcs_ranked.json`, 16:9 only). What Ranked shows (checked on
  the 17 / 18 Nov Ranked recordings): our kills that give RP are kill lines `[killer badge] killer [weapon | Bleed Out |
  ability] [victim badge] victim +N RP` with `+N RP` in green at the feed's right edge; two other green lines are
  "Team Eliminated +N RP" (placement) and "All Previous Kill Points Increased +N RP" (and the kill lines' own numbers
  grow on screen when that shows: +8 -> +10). The feed badge shows the tier only, never the division. Under the player's
  rank emblem (top right) a counter shows the game's RP so far: "-48 RP" red (entry cost) rising to "+328 RP" white; it
  does not include what the match summary adds after the game (a won game: +328 in game, +392 on the summary).
  `Tracker` follows the green lines across keyframes (same number start, at most three places up or down, words that
  look alike, one to one; pieces of one line joined at the end, also a kill line whose number grew), reads the number
  (digit shapes from our recordings, as OwnStats) and the victim badge (28 x 28 shapes of the tiers seen so far:
  diamond, platinum, gold; rightmost badge followed by a white name, colour must agree); a value counts when read on
  two keyframes in a row. Lines go to `feed.json` `rpLines` [{t, y, rp, reads, kind: kill | team | bonus | unknown,
  victimRank?, color?, hue? (our killer's squad colour, hue in degrees)}]; per game `rpFeed` {kills [{t, rp, victimRank?, color?, hue?}], killRp,
  lines, unknownLines} and `rp` {start, last, lastAt, reads, laterLines?} from the counter: two reads in a row, never
  lower, and a change only with a green line seen from 20 s before to 5 s after (a red 8 misread as 6, -48 -> -46,
  has none). `laterLines` = green lines after the counter's last read (the player was dead / spectating: the total
  misses them). Check (truths by eye; dev 17 Nov, held-out 18 Nov 22:28, split before tuning): every green number
  given was right (126 / 126 dev, 44 / 44 held); held-out kill lines with RP: 18 of the 26 on screen reported, all 18
  right (number and victim tier; the killer colour was not checked one by one), the other 8 counted as `unknown`
  lines or seen once / faded; counter's last value right in 17 / 17 and 8 / 8 games.
  Tiers never seen in our recordings (rookie, bronze, silver, master, predator) are not read. ~1.5 ms per keyframe.
- **Ring circles** (`pcs_ring.py`): on the unzoomed full map the area outside the current ring is red-tinted with a
  dark line on the ring; the next ring is a see-through white disc (everything under it moved towards white by one
  fraction, 0.14..0.26 measured, alike in R, G, B). Edges that fit each look vote for a centre then a radius (Hough),
  a local search sits on the edge, and a circle counts only when most of its visible arc shows the contrast. Refused:
  a current ring whose outside is not red-tinted all around (cyan / purple discs of other map features, blue water
  beside purple land), a next ring of another colour, circles under 2.9 % of the map (round icons; the last small rings
  are not read), a next ring under 0.3 x the current one (12 % of the map when no current ring shows: round 1). One read per 3 s of map (`RING_EVERY`, ~2 s a read); the next ring found just before is tried as a
  start. Per game: `ringCircles` (per ring stage and phase: current circle cx, cy, r in map % + `mapX/mapY/mapR` for
  the review map, `next`, `conf`), `ringEnds` (end circle of ring k: the next ring shown in round k and/or the current
  circle in round k + 1's wait; `rUnits` from the map scale in `CAL`), `ringSpeed` (`closing`: radius change per
  second while the player watches it close; `ends`: radius drop / closing time). Stage = the ring phase running at
  that moment (`games[].ring`), so rounds must be numbered for stages (None otherwise).
  Ring ends are then checked by radius (`check_ring_ends`, 1.16.2): each ring closes to the same radius on a map
  (`RING_END_R`, map %, rings 1-4 per map from our scans), within `RING_END_TOL` (8 %). A missed ring phase numbers
  an end one off ("ring 3" with ring 2's radius): renumbered (`renumberedFrom`), or refused when it fits no ring or
  that ring is already read (`games[].ringEndsRefused` [{ring, r, cx, cy, why: noRing | duplicate, fits?}]).
  KC / OL / unknown maps (no table): unchanged. Ring 4 on SP / BM (`RING_END_ESTIMATED`: 0.51 x ring 3, not read
  yet) is never matched or refused against; an end numbered 4 there, or 5 and later anywhere, is renumbered when it
  fits a ring read for real ("ring 4" with ring 3's radius) and kept as numbered when it fits none.
  Only `ringEnds` is renumbered: `ringCircles[].stage`, the `games[].ring` rounds and care-package `n` stay numbered
  by the ring phases on screen. So when the rounds are one off, a package's `n` (and so its `nextRing`, which is
  ring 2 for packages 1-2 and ring n for 3-4) can be one off too, while it is checked against the true-numbered
  ends. The 'ends' closing speed skips renumbered ends (it pairs ends with the round-numbered countdowns).
  Scans on this PC (19 Dec, newest of 36 recordings): 120 ends unchanged, 4 renumbered, 5 refused, in 6 games.
  **Ring console disc** (21 Nov 2026): after a ring console use the full map also shows the ring after the white next
  ring as a see-through GREEN disc, tint strongest at its edge, fading inwards (teal / purple discs are other features).
  `read` gives it as `reveal`: edges where green rises much more than red and blue (`edges_reveal`, `measure_reveal`),
  same Hough + local search, support >= `REVEAL_SUPPORT` (0.4), inside the next ring (else the current one) and under
  0.85 x it. Per game `ringReveals` (`attach_reveals`, after `ringIntel`): [{t, tLast, reads, cx, cy, r, mapX, mapY,
  mapR, rUnits, stage, ring (by size: `ring_of_radius`), feedAt?}], a disc needs 2 reads or 1 read + a feed reveal line
  (300 s before to 30 s after; the console shows the map while used, so the disc can come first). ~0.3 s more per ring
  read (1.0-1.5 -> 1.3-1.8 s), current / next unchanged. Check set `pcs-handoff\checkset\checkset-ringdisc.json` (per map
  open, dev 17 Nov 15.11, held 18 Nov 22.28 + 16.32, 7 Nov, 15 Nov): dev 30 / 30 opens with a disc found, 0 false of
  24; held 13 / 13, 0 false of 30; circles vs the ring 2 end read later 0.07-0.11 % apart. Many reveals show no feed
  line we caught: the disc finds more of them than `ringIntel`.
- **Care packages and strongholds** (`pcs_mapicons.py`, every `ICONS_EVERY` = 2 s of full map, ~0.35 s a read):
  care package = a light diamond (|dx| + |dy| ~ 23.5 px at 1440p, same size zoomed or not) with a helmet inside; the
  helmet is compared with `CARE_SIGNS` (12 x 12 signs derived from the RSX `care_package_icon`, never the image).
  Looks: white or yellow outline on a dark fill, and "opened" (yellow, a line across, see-through fill; glyph match only
  0.45-0.58, accepted with the line). Strongholds: the red fill of `stronghold_map_available_icon` (can be taken; drawn
  larger for a while, up to ~66 px) or its door light on black (taken), by `DOOR_SIGNS` (normalised correlation <= -0.5
  plus a dark fill / light door test). The map's crosshair lines cross icons: the red mask is closed before labelling.
  Per game: `carePackages` (grouped within 1.5 %, reads before ring 1 starts closing dropped, `n` 1-4 by the ring
  phase of the first sight, `nSure` when first seen in its own announcement round; packages first seen together:
  opened ones count as older), `strongholds` (within 2 %; a taken one never seen red needs 2 reads),
  `carePackageRingCheck`. In scrims and pubs the packages are on the map from the drop; in ranked only once revealed
  (17 Nov ranked: 1 game of 17). Checked by eye (3, 4, 7, 15, 17 Nov, 222 map frames): no false care package or
  stronghold; every visible care package found (20 of 20 at the last frame of each map open; one hidden under player
  arrows), strongholds 7 of 7 (one, drawn large, was missed until the size limit was raised).
  First data on the coach's rule (packages 1-2 inside ring 2): in our scrims they landed inside ring 1's end circle
  and outside ring 2's (see the PR); keep `inRings` for every read ring.
  The ring check (`ring_check`) runs again after `attach_reveals`: `inRings` / `nextRing` also use `ringReveals` for
  rings `ringEnds` lacks (numbered by radius on the map; `carePackageRingCheck.fromReveals` lists them).
- **Respawns** (`pcs_respawn.py`): teammate cards bottom left (names at x 184, rows 1058 / 1146 at 1440p in own
  view and on the full map; 85 px higher while spectating). Dead = a lime status line under the name (DEATHBOX
  RECOVERY, RECOVER BANNER, CRAFT BANNER, DELIVER TO BEACON, AWAITING RESPAWN, RESPAWNING); alive = the health bar.
  A slot read dead >= 3 times then alive >= 3 times = respawn (`who: teammate`, slot, card colour). Cards are used
  only from own-view frames (while spectating they are the spectated squad's). The player's own death = a run of
  spectator-layout ring reads (`ownDeaths`); own view again later in the same game = respawned (`who: self`,
  `how: dropship` when a free fall follows). The card can't tell a beacon from a mobile beacon or a mode's own
  respawn (`how: card`). 16:9 only. `games[].respawns` is always present (empty list = none seen).
  Banner and beacon (plan item 7): each dead card's status line is matched (`status_of`) on its first 96 px against
  shapes from our recordings (`pcs_banner.json` `status`: DEATHBOX RECOVERY, RECOVER BANNER, CRAFT BANNER, DELIVER TO
  BEACON, AWAITING RESPAWN, RESPAWNING..., RESPAWNING IN ss.cc; IoU ≥ 0.45 with a margin, else none). A teammate respawn
  gets `bannerAt` (first of 2 DELIVER TO BEACON reads in a row: a teammate holds the banner), `banner` (picked / crafted
  by what came before), `beaconAt` (first AWAITING RESPAWN / RESPAWNING... run), `modeRespawn` (Wildcard timer); only
  the steps read. Held-out (7 / 17 Nov): status reads 56 of 60 sampled named, all right, 4 left unnamed; beacon use
  4 of 4 within 1 s; banner pickup 1 of 1 where the DELIVER line showed (in 3 respawns box -> awaiting came between
  keyframes or off screen). GPU vs CPU: 89 of 92 keyframes the same, the rest named vs unnamed, never two names.
  Review Events: "... respawned · back after m:ss · banner picked up at +m:ss · beacon at +m:ss".
  Cards are found by the line under the name (one-letter names exist); a status line is 17 rows from x 186 with many
  colour changes (grass behind the cards gives lime too). Card rows per game = the two rows read most (Wildcard sits
  at 1035 / 1149). A frame without a ring-clock read counts as own view unless inside a spectating run (Wildcard shows
  no clock most of the time); after the player's last death with no way back, cards are someone else's. Check set
  (`pcs-handoff\checkset\checkset-respawn-ring.json`, 15 / 13 / 17 / 7 Nov): teammates 23 of 25 found, self 15 of 18,
  none wrong. Misses: a respawn just before the player's own, a card read dead only twice.
  The review player shows each respawn like a kill (coach's decision, 18 Nov 2026): a lime tick with a round head on
  the kill feed lane and a line in Events ("You respawned", "<legend> respawned" by the card colour against the legend
  select's hues, else "Teammate respawned"), click = seek. `respawns` is in `GAME_FIELDS` (`app/pcs_server.py`).
  Rings, frames checked by eye (7, 15, 17 Nov): current ring 97 of 114 visible read right, next ring 164 of 180, none
  wrong after the small-circle rule (the first run took a white map-feature circle on E-District for a next ring 5 times).
- **Own knocks, shields and health** (`pcs_bars.py`, 16:9 only): the player's own card bottom left. Health bar = 16 rows
  from x 236 (top row 1344 at 1440p), white or light pink after a revive (red = health just lost, tan = a med kit still
  healing, green = regenerating: not counted). Shield bar 16 rows above it, segments of 25 points 63 px apart, filled in
  the tier colour (white tier = light grey ~196; blue, purple measured; red / gold not seen yet, reference colours
  unchecked). How many segments show is the armour's capacity, not tied to the colour (4 blue segments exist).
  Knocked = a thin yellow bleed-out bar (rows 1348..1355) with the name in red (gold while being revived: still
  knocked). A card 85 px higher (top row 1259) is the spectated player's: read as `spectating`, never as the player.
  Teammates: the same bars on the alive cards `pcs_respawn.read_cards` finds (segments 42 px apart from x 185, health
  216 px), the bar's top row searched near the card row (the card row jitters ±3 px between decoders).
  Per game (`attach`): `ownKnocks` = [{t, end, reads, outcome: revived | died}], always present; a knock needs 2
  knocked reads (Wildcard knocks last 1-3 s), menus inside it are fine, an alive card within 5 s of the last knocked
  read = revived (a death shows a recap or spectating first). `shieldTimeline` = {cols [t, tier, shield, health],
  self, mates [slot 1, slot 2]}: a value is kept when the next read agrees (±3) and it differs from the last kept one;
  `[t, 'knocked']` rows for knocks. Squad wiped while the player was last alive = no knock state at all (none to find).
  Cost ~0.6 ms per keyframe (`read_cards` was already there). Check set (`pcs-handoff\checkset\checkset-own-state.json`,
  dev 13 / 15 Nov, held 7 Nov + 17 Nov games 1-6): knocks dev 22 / 22 found, outcome 22 right; held 22 / 22, outcome
  22 right (one truth corrected on 1 s frames after the reader disagreed), none false, start within 3 s. Own bars on
  sampled frames, held: state 20 / 20 (4 knocked), tier 15 / 15, shield ±5 16 / 16, health ±5 16 / 16; teammates (7 Nov,
  17 cards): 16 found (a card at 2 % health is not found by read_cards), tier 16 / 16, shield and health ±5 15 / 16
  (a striped segment being recharged counts as filled). GPU vs CPU decoding (15 Nov 880-1700 s, 7 Nov 3000-3800 s):
  own state and tier the same on all 1620 keyframes, values within 2 on 1617 (3 health reads 3-7 apart on a damaged
  bar); teammates 1552 of 1620 (mostly a card found by one decoder only, or health at a damage flash). The review
  player draws the own `shieldTimeline` as a thin lane under the kill feed (decision 36: shield in the armour colour
  out of 125 on top, health below, dark red while knocked; hover = the values). The review player shows own knocks like respawns (a grey tick with a
  square head on the kill feed lane, "You were knocked" in Events with "back up after m:ss" / "did not get up").
- **Fights and ring damage** (`pcs_fights.py`, plan items 3, 4, 12; numbers in the PR): per game `fights` = [{t0, t1,
  opponents (enemy names told apart by shape), opponentNames (the shapes), ours {knocks, kills}, theirs {knocks, kills},
  result won | lost | even, thirdParty, thirdPartyAt?, thirdPartyWhy?, wiped?, damageTaken, damageDealt, decidedBy,
  feedLines [t]}] and
  `ringDamage` = {seconds, damage (estimate), measured (health drops read), segments [{t0, t1, seconds, ticks, perTick,
  damage, measured, round, how}]} (None when the own card was never read). Evidence of a fight: our squad's kill-feed
  lines (each line once, see "Kill-feed lines in Ranked"; a "squad" name in a colour none of our squad has is not ours,
  except a '+N RP' kill line whose killer name gave no colour), own knocks (and their end; a knock within 8 s after a stretch outside is the ring's), shield +
  health lost; joined when < 25 s apart. Result: kills decide (the player's own death in the fight counts as a kill on
  us), then any knock lead, then damage dealt (`damageDealt`: the own damage number's rise from before the fight to 3 s
  after it, values read twice; None when not read) against `damageTaken` when they are `DAMAGE_LEAD` (100) or more
  apart; a squad wiped in it = lost; else even (coach's decision 32, 20 Nov 2026). `decidedBy` = wiped | kills | knocks
  | damage | "" (even). The game ending for us within 3 s of a fight's last evidence (`tEndGame`, not the last squad,
  no respawn after) = the squad went out in it: wiped, and a kill on us when no death was read. Third party: more than
  3 enemy names (two name shapes within 60 of 144 points are one name: read over scenery they vary), a name first seen
  >= 20 s after the first enemy line knocking one of us, or hits / gunfire (`pcs_audio` loudness 10 dB over the game's
  median in 35 % of 3..15 s) after every opponent met died (not when an enemy line on one of us is up to 5 s newer
  than our last kill, or above it in the same capture: that enemy was still up; 7 Nov 6304, two names 50 points apart
  read as one). Loudness does not find or join fights: 10 dB windows are 29 % of fight time and 12 % elsewhere
  (7 Nov). Ring: a stretch outside needs ring ticks (health drops of one size,
  shield unchanged: ring damage skips shields; 3+ ticks with the shield up, 4+ without, or 2+ inside red edges; 1.5 s
  tick from the deathfield script; 3-4 a tick seen); `read_storm` (share of red-tinted pixels in four thin edge strips,
  own card alive only) only widens it: Storm Point's red grass and E-District's red-lit streets tint the strips like the
  ring does. Damage = ticks lasted x tick size. Truths `pcs-handoff\checkset\checkset-fights.json` (dev 7 Nov, held
  17 Nov, labelled on the feed line images + own card, frames for the ring): held fights found 18 / 19, result 18 / 18,
  third party 12 / 15 (3 false); ring stretches 2 / 2, one false 8 s stretch of 1-point ticks. 20 Nov 2026 (Ranked kill
  lines read, labels re-checked by eye: 5 corrected where badge / '+RP' / [Bleed Out] lines had been missed): dev result
  15 -> 18 / 18, third party 18 / 18 both; held found 18 -> 19 / 19, result 14 -> 18, third party 13 / 15 -> 15 / 16
  (numbers in the PR, also against the old labels). Left: fights joined across two exchanges < 25 s apart (17 Nov 3343
  reads even: Carbonzai's knock and kill 8 s after our win).
  The review player draws fights as bands on the kill feed lane (green won, grey lost, amber even, dashed = third party)
  and time outside the ring as an orange bar on the rings lane, both in Events.
- **Highlights** (`pcs_highlights.py`, key plays for the team's media person, 19 Nov 2026): per game `takedowns`
  [{t, kind, sources, enemy?}], `lastAlive` [[t0, t1]] and `highlights` [{t0, t1, kind: multi | double | wipe | clutch,
  count (enemies), gaps, score, sources, knocks, kills, tags}], best first. Rules (Settings → Highlights, `hl_chain_s` 8,
  `hl_multi_min` 3, `hl_double_s` 5; the scan gets them as `--highlights`, the review regroups `takedowns` with the
  player's current values, `pcs_server.regroup_highlights`): a chain = own knocks / kills each within 8 s; 3+ enemies =
  multi, 2 enemies whose first takedowns are within 5 s = double, 3 own kills in a chain = wipe, 2 enemies while no
  teammate card is alive in a fight that ends won = clutch. Every takedown needs two sources: a kill-feed line in the
  player's own colour (legend select `self`), the kills number on the strip (only kills: in Ranked the third number is
  team assists, squad kills without the player, never his knocks), the damage number rising, a fight.
  The kills plate flashes red ~2 s after a change and is not read then: steps are placed inside that gap. A knock and a
  kill of ours within 5 s are one enemy; one line captured again (same event and weapon within 10 s) counts once,
  unless it came in above where the earlier line already was at that moment, same capture included (lines never move
  up; 17 Nov 2045 / 2048: the second knock at the top while the first was captured lower in the same second).
  Review: "Highlights (n)" at the top of Events (click = seek, "Clip it" = clip bar from 5 s before to 3 s after),
  gold stars on the kill feed lane. Truths and numbers: private handoff folder and the PR (feed lines with rank badges
  are sometimes not captured: then the kills number places the kill).
- **Heals, ult and tactical uses** (`pcs_usage.py`, 16:9 only, ~1 ms per keyframe, read only on own-HUD frames: no map,
  drop or select screen). Heal panel right of centre (frame lines rows 928 / 1023, progress bar from x 1800 rows 991..1009,
  icon x 1636..1718): the item by its icon's colours and shape (cell = narrow blue down to row ~997, battery = blue
  951..987 with white stripes, syringe = white with a small red cross, med kit = red, phoenix = orange), never by its
  name (players' languages differ); the bar's colour must suit the item. A revive uses the same panel with a blue / green
  frame: not a heal. Per game `heals` = [{t, item, done, reads}]: a heal needs 2 panel reads (runs split at a gap over
  3.5 s, a bar that fills slower than half its usual rate, or starts again: a queued second heal); t = first read minus
  the part already filled; done = the bar would be full within 1.2 s of its last read (else it vanished with time left:
  cancelled). Measured fill times (S31): cell 2.5 s, battery 5, syringe 4, med kit 8. The own shield / health bars
  can't confirm a heal: shields regenerate on their own and were seen rising during cancelled heals. Single-read heals
  (mostly cancelled ones and cells caught once) are not reported.
  Abilities, bottom centre: a key hint box (about 28 px, more than half white, centred under the icon) = ready; the
  charge / cooldown text under it (sparse, any language) = charging / cooldown; tactical icon dimmed with the hint still
  shown = in use (Seer's wind-up, the countdown follows); ult glow (any saturated colour: blue for Seer, red for Sparrow)
  without hint or text = running. The full map's black key bar hides them (checked first). Per game `abilities` =
  [{t, kind: ult | tactical, legend}]: tactical = ready, then within 4 s a dimmed read, 2 reads before it is ready
  again, a cooldown text among them; ult = ready, then running / unseen, then the charge text twice within 90 s, with the
  running glow seen or the first charge text one digit wide ('1%'); t = the first read after the last ready one.
  Legend: the legend select screen's own slot, else the icon signs (`SIGNS`: 12 x 12 signs of the white shape of each
  `ultimate_*` / `tactical_*` UI image, derived once with a private tool; the images are not in the repo) against the
  averaged ready icon of the game (IoU >= 0.5, 0.15 ahead of the next legend). Abilities with charges (Sparrow's ult)
  stay "ready" after a use while a charge is left: not detected. Spectating frames are left out. Region cache boxes
  `heal` and `abil`; check set `pcs-handoff\checkset\checkset-usage.json` (split before tuning: dev 17 Nov, held
  7 + 13 Nov). Held-out: heals 29 of 37 found, item 29 / 29, done 28 / 28, no false heal; the 8 missed were each on one
  keyframe only (6 cancelled). Before a fix found on held-out data (the panel's edge glows blue as a cell finishes and
  read as a revive) it was 23 of 36. Tactical 3 / 3, ult 2 / 2, none false (small sample). Dev: heals 26 / 33, tactical
  4 / 5 (Seer's tactical read 10 s late once: its icon over a white wall still looked ready), ult 2 / 2. On 7 Nov the
  Bangalore ult showed its glow without a key hint while ready, so no ult use could be read there. CPU vs GPU decoding
  (17 Nov, 360 keyframes): 352 the same, the rest read vs not read on one keyframe, never two items. The review player draws
  heals (small teal dots), ult uses (blue diamonds) and tacticals (small grey dots) on the events lane; heals and ults
  also in Events ("Shield battery", "Ultimate used · Seer").
- **Ammo and heals carried** (`pcs_ammo.py`, 16:9 only, ~1 ms per own-HUD keyframe). Weapon panel bottom right: the
  magazine is two big digits (x 2306..2376, rows 1285..1326), the reserve three smaller ones under it (x 2305..2374,
  rows 1337..1362). Both are padded with dim leading zeros ('04', '076'), so every digit has a fixed cell; a leading cell
  too faint for a digit is read again at lower contrast and may only be '0'. Empty magazine = '00' with a red box. L-STAR
  (∞ for the magazine) and modes with no reserve limit (∞ under the magazine: 7 Nov) read as nothing. The weapon in hand
  (slot 1 / 2) = the white name under the panel. Heal slot left of the tactical: the selected item's count (white,
  right-aligned at x 717, rows 1347..1364; columns searched below row 1352 left of x 702, where the icon reaches) and the
  item by colour (blue = shield cell / battery; white = syringe; red = med kit; orange = phoenix, unseen).
  Cell vs battery (`heal_kind`, 21 Nov 2026): same blue; a cell's box reaches the icon's bottom (blue rows to 37-38 of
  `HEAL_ICON`), a battery's box ends higher (29) with a white grille under it (~380 white px; ~120 under a cell); neither
  shape = no name. `read()` gives it as a 7th value, per game `healSlot` {cols [t, item, count]} (cell / battery /
  syringe / medkit / phoenix / none; a new item kept once read twice in a row), `healTimeline` unchanged. Check set
  `pcs-handoff\checkset\healslot\` (split as the ammo set): cells dev 94 / 95, held 91 / 93, batteries 25 / 26 and
  25 / 25, syringes and med kits all right, none wrong (the rest unnamed). The ammo set's 'b' labels were cells.
  Phoenix kit and ult accelerant: never selected in the slot on our 7 recordings; the game's phoenix icon is black and
  white with an orange bar, which the colour test leaves unnamed (no false syringe): not read yet.
  Only the selected kind is shown, so this is "heals of that kind", not all heals. Empty slot = its key hint box (x
  673..701, rows 1380..1406) with no icon and no count, trusted only with the magazine read on the same frame (the death
  box screen hides the slot). Digits: 12 x 18 grey cells against `pcs_banner.json` `ammo` (fonts M, R, H, 'X' = not a
  digit; built from our dev frames; the heal font's 9 is its 6 turned half round: no 9 seen in dev). Per game:
  `ammoTimeline` {cols [t, slot, mag, reserve], rows: a row per change}, `healTimeline` {cols [t, item, count]},
  `ammoEvents` [{t, kind: lowAmmoFight, mag, reserve, magFull, fightEnd} | {t, kind: outOfHeals, end}], `ammoSummary`
  {reads, healReads, fightsChecked, lowAmmoFights, outOfHeals, outOfHealsSeconds}, and each fight gets `ammoAtStart`.
  Low-ammo fight = the last read within 20 s before the fight's start shows less than one full magazine in reserve
  (magFull = the largest magazine read in that slot over the 3 min before) or nothing left. Out of heals = the empty slot
  read twice in a row after the player had heals in that game. Spectating frames are left out. Review: amber / red marks
  on the events lane, Events "Fight started low on ammo" / "Out of heals", game bar "Low-ammo fights a of b", "Out of
  heals". Check: hand-read samples (`pcs-handoff\checkset\ammo\`; see HANDOFF 19 Nov).
- **Inventory screen** (`pcs_inventory.py`, table `pcs_inventory.json`, 16:9 only, 21 Nov 2026): what the player carries
  when they open the inventory (Tab). Found by the dark bottom bar and the weapon cards' '1' / '2' boxes (x 901 / 1634,
  rows 220..252): a few pixels, 0.05 ms on other keyframes; read only then (~15 ms, on ~2 % of keyframes). Weapons: the
  white shape on each card against signs of the game's `weapon_icons/r5` images (40 x 14 cells + width / height; names
  are the game's file names: r97 = R-99, energy_ar = Havoc, dragon = Rampage, `p2020_akimbo`). Attachment slots (4, or 5
  with a hop-up) and armour / core / backpack: tier colours (1 white ... 5 red), 0 = a hop-up filled without a tier bar,
  None = empty or covered. Backpack: 2 rows x 8 slots (x 1032 + 130 k, rows 803 / 934); a slot is read only when its
  frame lines are all there (tooltips and dragged items cover slots); the item by 16 x 14 colour cells against signs of
  the game's loot / ordnance / ammo images placed where the screen draws them (frag: colours from our recordings, the
  image holds only its white), each with its own largest distance; how many by the stack bar (one segment per unit for
  heals and grenades; ammo bars are coarse, so ammo is counted in stacks). `tools/inventory_signs.py` builds the table
  from a private RSX export (`ui_named/rui`); no image is in the repo. Per game `inventory` = [{t, tEnd, reads, weapons,
  attachments, heals {kind: n}, grenades, ammoStacks, ultAccel, armor, core, backpack, slotsOpen, slotsLocked,
  slotsUnread}], one per opening (keyframes <= 3.5 s apart), from its last keyframe; a value that differs between the
  last two keyframes is left out; no slot read at all = heals etc. None. Held-out check (`pcs-handoff\checkset\checkset-inventory.json`, 30 frames of 18 Nov
  22.28, 15 Nov, 7 Nov; dev 17 Nov): no wrong value; weapons 52 / 58 (the rest covered), heal slots 140 / 146, grenade
  slots 59 / 62, the count right on all 204 heal / grenade slots read, ammo kind 58 / 68, armour / core / backpack 30 / 29 / 30 all right.
  **Ammo rounds** (5 Dec 2026, coach's answer to question 113, `count`): the number at an ammo slot's bottom right,
  right-aligned (units digit x 97..111, tens x 80..94, rows 69..90 of the slot), light grey pixels as whiteness 0..1,
  each cell against `countDigits` signs (mean of our 17 Nov dev frames per digit and cell, 1 px search; ' ' = empty tens
  cell), accepted <= `COUNT_ACCEPT` 0.09 and `COUNT_MARGIN` 0.02 ahead of another digit, else no number. Each read's
  `ammo` = [[row, col, kind, rounds | None]]; per opening `ammo` {kind: rounds}, a kind only when every slot of it was
  read and the last two keyframes agree. Check (`pcs-handoff\checkset\inventory\ammo-counts\`, truths read by eye on every
  held ammo slot crop, 18 Nov 22.28 / 15 Nov / 7 Nov, split as above, before scoring; signs and limits set on dev):
  295 / 295 numbers right, none wrong, 5 slots showing no number left unread. Stacks seen: up to 80 (7 Nov light /
  heavy), 60 (later), shotgun 20; no 3-digit count. Not read yet: attachment kinds, survival item, legend upgrade tree.
  **Mouse cursor** (1.16.2: recordings show it, coach 19 Dec 2026): drawn over a stack bar it cut a lit segment in two or
  made a white piece that counted as one more (a wrong heal / grenade count on ~18 % of cursor places over a bar).
  `stack` now needs the lit segments to end on an even grid, be of one brightness and flat (`_lit_even`), else None, and
  `summary` leaves out a heal / grenade kind with a bar not read (never the sum of the others; ult accelerants:
  `ultAccel` None). Clean frames: 1,951 of
  1,951 bars on the 6 / 7 Dec recordings read as before; with a cursor over a bar wrong counts 17.9 % -> 2.5 %.
- **Minimap position** (`pcs_minimap.py`): where the player is, every second, without the debug overlay (only
  the coach has it). The HUD minimap (top left, 16:9, centre (226.5, 226) at 1440p) is north-up (only the arrow
  turns) and its centre is the player. Its zoom is one of a few fixed levels, the same world scale on every map:
  78, 62.5, 56.5 or 45 world units per screen pixel (it changes inside a game; cause unknown). Scan side: every keyframe
  of normal HUD (`EVERY` = 1 s since 19 Dec 2026, coach: "a lot can happen in 3 seconds"; OBS writes a keyframe every
  second, `keyint_sec` 1, so no extra decoding; 0.05 s slack in `scan_frames`, the extra keyframes of a scene change
  are left out) the box rows 104..384, x 70..386 (below the debug overlay's lines) is kept as 70 x 79 grey
  cells + a mask of icon cells (saturated or very bright: arrows, pings, ring lines) when the minimap's white corner
  brackets are at their normal place (spectating moves the HUD 85 px down: someone else's minimap; menus, map open,
  death screens: no brackets). `attach` then matches each game's reads on the map's own minimap picture (local
  contrast both sides, masked NCC by FFT; near the last position at the last zoom first, the other zooms there,
  the whole map at most every 9 s while lost; the picture is padded with the dark plain the HUD shows beyond a map
  edge). A read counts when its score is >= 0.33 and the read before or after it (<= 12 s) agrees within the
  fastest move. `games[].minimapTrack` = {v, every, reads, pts: [[t, mapX, mapY, q]]} (map % = picture fraction x
  100, as `landing.mapX`; q = score x 100), or `noPicture: true` with no points. Pictures are EA's: `PCS_MINIMAPS`
  (an RSX export folder) for developers, else the app's data folder `minimaps/` (downloaded from the hub by
  `pcs_recorder.minimaps`; `Backend.minimaps_tick` fetches all maps every 6 h while Apex is closed), only when the
  hub's transform is the one in `MAPS`. Checked against the coach's debug-overlay POS on region caches (box `minimap`;
  split fixed before tuning: dev 17 + 4 Nov, held-out 7 + 15 Nov). Held-out, 15 games: of the moments every 3 s from
  the jump to the game's end in own view, 83 % have a minimap position within 2 s (dev 92 / 77 %); error median 0.06 %
  of the map, 99th percentile 0.3-1.4 %, 98.7 % within 1 %, one point of 979 wrong (107 %: dropship off the map's edge).
  The POS reader itself misreads now and then (a minus sign lost, 9 read as 8, a dropped digit): the minimap was
  right in every case looked at; those POS rows were the "errors".
  Cost: ~1 ms per read at scan time, matching ~2-4 ms per read after the chunks are done (games in `THREADS` (4)
  threads at once; the whole-map search keeps the picture's two transforms per zoom, `Ref._spec`: same numbers).
  **Every second** (19 Dec 2026, 6 Dec 21.31: 10 Broken Moon ranked games, 3.2 h, never used for tuning; the
  region caches with the minimap box were not available to this check): points 1,359 -> 3,812, median gap 3.0 ->
  1.0 s; of 3,120 own-view POS moments from the jump to the end 72.5 -> 75.8 % have a point within 1 s; error on the
  same keyframe median 0.062 -> 0.063 %, > 300 units 68 -> 199 of 789 / 2,292 (8.6 %, both rates): all of them POS misreads (193 with one axis off by about a
  multiple of 1,000: a digit misread; the rest a sign lost or a minus read as a digit): the minimap was right in every one looked at. Against POS at
  20 Hz (4 games, POS misreads that flip from frame to frame dropped), the position at any moment (track interpolated)
  is 0.099 % of the map off at 3 s (2.2 m), 0.067 % at 1 s (1.5 m), 0.064-0.065 % at 2, 5 and 20 Hz (1.4 m): about one
  minimap pixel, the read's own limit, so reads above 1 Hz add almost nothing for walking / running. Same tracks as
  before from the same reads (track() old vs new, 0 differences); feed, games and every other reader unchanged
  except the ring reads below.
- **Map and inventory opens** (19 Dec 2026, coach: "sometimes players simply flash their map on screen for a very
  brief moment"): every keyframe (one a second) goes through the full map's cheap gate (`MapReader.is_map`, ~1 ms: dark
  key-hint bar + M keycap / Close Map; also zoomed or half-open maps, which the map readers skip), and for `mapOpens`
  also positive map evidence (`MapReader.is_big_map`, 1.16.3: read as a map, or the map square's straight left / right
  edges at x 603 / 1957, 4:3 stretched 648 / 1912, on >= 25 % of rows; a half-open map still animating in may be left out when its edges aren't in place yet): the gate alone also passed the inventory, menus
  ("ESC Back"), death and spectate screens, 40-50 % of 1.16.2's opens. Recap check set split, dev (2 Oct, 25 Nov,
  4 Dec, 6 Dec 16.51; SP, ED, BM): opens 376 -> 175; by eye, 16.51 / 25 Nov / 4 Dec every gated keyframe (351: 103 maps
  all kept, 248 other screens all dropped), 2 Oct samples (93 dropped, 108 kept: none wrong). 6 Dec 21.31 (not a clean
  held-out any more: its frames were looked at for the flash pass, see "Map flash pass"; never used to tune this rule),
  one run with the final code: 253 -> 139, 75 dropped + 72 kept sampled, none wrong. Rest of scan.json / feed.json
  identical, same scan time. 4:3 stretched edges from `ST_MAP_M0`, not checked on real footage), and the inventory
  screen's (`pcs_inventory.is_open`, 0.4 ms). Per game (`screen_opens`): `mapOpens` = [[t0, t1]] (keyframes <= 1.5 s
  apart joined; t0 = t1 = seen on one keyframe) and `inventoryOpens` = [[t0, t1, "inventory"]] (the inventory reader's
  opens, 16:9 only; a death box screen is not told apart). A map open's first unzoomed keyframe always gets its ring
  circle and care package reads (`map_before`), also when the last ones were less than `RING_EVERY` / `ICONS_EVERY` ago
  (a map closed and opened again; ring reads never closer than `RING_FLOOR` 1.5 s): on 6 Dec 21.31 15 more ring reads
  (measured before the floor) (83 -> 98, values within 0.07 % of the map, one
  ring reveal seen 17 s earlier), ~2.3 s each on the test PC (CPU decoding). A map shown for less than a second between two
  keyframes is not seen: the same gates on every 3rd frame (20 Hz) of 2 games of 6 Dec 21.31 found 110 map opens (gate
  runs < 0.5 s apart joined), 61 of them shorter than 1 s: the keyframes saw 38 of those and all 49 longer ones
  (inventory: 57, 45 < 1 s, 24 seen, all 12 longer ones); every open in the scan was one of them. (Those map counts
  include inventory and spectate screens, which pass `is_map`: real map opens there were 55, 16 under 1 s, 13 seen;
  see "Map flash pass".) Catching the rest
  needs every frame decoded: ~7x the keyframe pass's decoding even with the frames kept on the GPU. Both fields are in `GAME_FIELDS`; the review
  player's **Map · ring** tab (`opensHTML`) lists the opens, ring phases (countdown, closing start, closed), the rings
  read on the map (`ringCircles`, with the map open they came from), ring ends (`ringEnds`, at the first map read that
  showed them) and time outside the ring (`ringDamage`), apart from Events, the kill feed and the fights; the lane
  "Map · inventory open" draws them (a one-keyframe flash = a 2 px mark). Click = seek. Scans before this have no
  opens: the tab says so and shows the ring data.
- **Ring console reveals**: `pcs_hud.ring_reveal` finds the feed line "<name> revealed the next ring on map" (a squad
  member used a ring console: the squad knows the next ring early) by the shape of the words after the name
  (`pcs_banner.json` `ringReveal`, grey cells from our own recordings; English text only). Feed lines get `ringReveal`
  (score), games get `ringIntel` [{t}] (recording time; [] = none seen). A line is checked when first saved and on
  its next 4 captures (it is often saved while fading in). Check set field `ringReveal` (reader `ringreveal`).
  **Who and what next** (coach's decision 2, 21 Nov 2026): `ring_reveal_by` = 'self' when the line starts with "You"
  (74-77 px from the first word to the fixed words on the saved picture and the shape of "You", `ringRevealYou`),
  'mate' for a wider name, none when unsure (first word at the picture's edge); lines get `ringRevealBy`, `ringIntel`
  items `by`. While the player is dead the feed is the spectated player's: their "You" is a teammate
  (`spectatedYou`). `pcs_ring.check_map_opens` (from the scan's full-map keyframes) adds `mapOpenAt` (first map open
  from 10 s before the line to the game's end) and `mapCheck`: opened (within `MAP_OPEN_S` = 15 s since 5 Dec 2026, coach's answer to question 96, to be refined from
  pro VOD timings; it was 20 s: on 13 lines the
  map was opened 10 s before to 12 s after when it was opened for the reveal, else 24 s or more later) | notOpened |
  dead | died (within the 15 s; the review judges older 20 s scans again from `mapOpenAt`). Keyframes are ~1 s apart: a glance under a second can be missed.
  Callout (`pcs_recorder/ringcalls.py`, `/api/ringcalls?id=`): a ring / zone word (EN, FR) from 10 s before to 30 s
  after the line, said by the one who scanned: own scan = the player's own transcript (`<rec>.comms.json`, only with
  their transcripts yes); a teammate's = the lines the hub's replay of that game gives this key (`/api/replay/<gk>`
  `comms`: only teammates who said yes and share their mic track; `squadpaths.game_comms`, cached in `squad-cache/`,
  never asked while a game runs). "Not called out" only when that transcript exists (a teammate's scan: every
  teammate's, the line doesn't say which one). Review player: "Ring scanned" (green round-head tick on the rings lane,
  Events "by you / by a teammate · map opened after 0:08") and the misses "Ring scanned · map not opened" (with
  "opened 0:26 later") and "Ring scanned · not called out" (orange square-head ticks); legend items only when the
  recording has scans.
- **Sound cues**: correlation on mel spectrograms and Shazam-style hashing both failed in the 3D game mix.
  What works: narrowband tone strength against its ±30 Hz neighbourhood (ring alarm = 374 + 533 Hz pulses).
  Screen and sound check each other (`pcs_audio.attach`, branch `audio-cross`): a countdown end read on screen lets a
  weaker alarm count right after it (`soundWeak`, 7 dB for 0.3 s within -0.5..+3.5 s); an alarm heard while the ring
  clock shows the ring closing or a countdown far from its end is not a ring start (`ringSoundOther`, e.g. the "Loot
  Bins and Arsenals Reset" event plays the same tones); a damage total resting on a single read is refused when the
  game was quiet between the read before it (`damagePrevReadAt`) and it (`damageRefused: "quiet"`). Measured on the
  7 / 15 / 17 Nov recordings: rings heard 38 -> 42 of 47, unexplained alarms 3 -> 0, real single damage reads 7 of 7
  kept. Never use the voice / mic tracks for detection. Developer tool: `tools/audio_cross.py` (scores the ring alarm
  and the damage check against a scan; game track audio, no video decode).

## Developer tools (`tools/`, not in the exe)

- **Repo check** (`tools/repo_check.py`, first step of every CI build): fails on game files or anything taken from them
  (`.npz` icon tables, paks, sound banks, textures, video / audio, pickles, archives, programs), scan results, sign-in
  files (`client.json`, token files, the hub key file), private keys, text that looks like a real secret (Google, GitHub,
  a full hub key / invite code), and any other binary or > 1 MB file not in its `ALLOWED_BINARY` list (our icons,
  `rank_rp.npy`). Prints paths and kinds only. A new icon or derived-numbers file goes into that list on purpose.

- **Publish a release to the hub** (`tools/publish_to_hub.py`, Dec 2026): `--tag v1.15.0` downloads the release's exe
  with gh and checks it against GitHub's digest (none = refused), or `--exe <file> --version 1.15.0` (with `--tag` it
  must match that release); dry run unless `--write`; then hub `/api/uploads` kind `app` in parts of 50 MB, the hub
  checks the SHA-256 again. Hub address: `--hub` or the app's `recorder.json`. Coach key: `PCS_HUB_KEY`, else the app's
  `hub_key.dat` (DPAPI, this Windows user), else a prompt; header only, never printed. No key on GitHub: the coach
  runs it after each release, before players' apps look (they look every few hours).

- **Region cache** (`tools/region_cache.py`): decodes a recording once with the scanner's own `keyframes()` and keeps,
  per keyframe, the small boxes the readers look at (`BOXES`: debug overlay, HUD minimap (`minimap`), top-left block for legend select /
  banner / ring clock, rest of the banner words, top-right counters, kill feed, squad cards + own bars `squad`, added
  18 Nov 2026: older caches lack it; `--boxes squad,left` for the cards, bars and spectating; `heal`, `abil` for
  pcs_usage), as lossless WebP (bit-identical: lossy
  formats were tried and changed reader results). `build "<rec>" --verify` (about 1.5 GB per hour of recording),
  then `run "<rec>" --readers squads,own --per game` re-runs readers in seconds to a minute; `verify` compares with the
  reads taken on the real frames. `Cache(dir).frames()` gives full-size frames (black outside the boxes), so readers
  run unchanged. Cache folder: `--cache` or `PCS_REGION_CACHE` (the coach's: `D:\tools\pcs-test-exe\region-cache`).
  It is game footage: never in the repo. 16:9 recordings only. Caches built before 16 Nov 2026 cut the counters box
  at x = 1990, which hides the skull of ranked kills: OwnStats leaves those kills unread on them (real frames are fine).
- **Map flash pass** (`tools/map_flash_pass.py "<rec>" --scan <rec>.scan.json --out DIR`, coach 19 Dec 2026: "Also do
  the map flashes server pass"; for the team server PC, on full recordings that are on that PC: the hub only ever gets
  keyframes-only copies). Every frame of each game window (as `screen_opens`) decoded on the GPU (d3d11va, else cuda,
  frames kept on the GPU; only two bands, rows 1360..1432 and 218..254, and four narrow column strips over rows
  40..1340 (x 596..610, 1950..1964, 640..656, 1904..1920: the map square's edges, `STRIPS`, piped transposed) cut,
  repacked as `HUD.sw_format`, converted to RGB and piped; other sizes / black bars go the scan's whole-frame way; same
  RGB bytes as the scan's keyframes, checked CPU and d3d11va), then the scan's own map check for mapOpens
  (`MapReader.is_big_map`: key-hint bar AND map-square edges; no map read here) and `pcs_inventory.is_open` on each.
  **The key-hint test (`is_map`) alone also passes the inventory and menus ("ESC Back"), the death screen ("LSHIFT
  Show Player Banner") and spectating ("Next Teammate")**: on 6 Dec 21.31, 105 of the scan's 253 keyframe `mapOpens`
  (1.16.2) were such screens (the scan's ring / icon readers are not fooled: they need the map's beacons). Until
  1.16.3 the pass had its own rule (`wide_key`: not inventory, no keycap wider than "M"), which let spectate screens
  through. **In-sample**: the 105 / 253 and that rule were found while looking at 6 Dec 21.31 frames, so **6 Dec 21.31
  is no longer clean held-out for map-gate checks, nor for recap checks** (its frames were looked at). A never-used
  recording is still to be checked by eye (~20 added map opens). Opens = gate frames < 0.5 s apart, at least 2 frames. Writes in `--out` (refused on E:
  outside its Training footage folder, and when an output would be the `--scan` file; temporary name then rename)
  `<rec>.flashes.json` (every open found, times only) and `<rec>.flash.scan.json` (never the scanner's own
  `<rec>.scan.json` name): the scan with the missed opens ADDED (`mapOpens` += `[t0, t1, "map", "flash"]`,
  `inventoryOpens` += `[t0, t1, "inventory", "flash"]`; the scan's own entries never change nor move, new ones are
  inserted in time order; an open overlapping one the scan has is not added; a second run replaces only "flash"
  entries; top level `flashPass`). The app's review reads `[a, b]` of each entry and says "a flash, N ms" for "flash"
  ones (`openFor`); the hub's importer keeps neither field (nothing reaches the hub). ffmpeg runs below normal
  priority; a 10-bit recording comes down from the GPU as P010; no GPU = a warning, then the CPU. 16:9 only, scans
  1.16.2+. Numbers (6 Dec 21.31 in-sample, 16.51; ~6.5 min per hour of game on the RTX 3060) in the PR.
- **Synthetic 4:3 stretched video** (`tools/stretch43.py video <16:9 rec> <out.mp4>`): each keyframe rebuilt as a 4:3
  stretched player's recording shows its HUD (top band squashed to the top, bottom band to the bottom, middle centred,
  then down to 1440 x 1080 and up again), all-intra H.264 with the same times and the game audio. HUD readers only:
  the full map and drop screen are not rebuilt the way the game draws them. Game footage: never in the repo.
- **Check set** (`tools/check_set.py score <file.json>`): truths read by eye at given times (squads left, kills,
  assists, knocks = team assists (legacy field name; `teamAssists` scores the same read), damage, legends, mode, map), scored against the readers on the region cache: per field, truths /
  read / correct at the nearest keyframe and within 3 s, misses listed. Format in the module and
  `tools/checkset_example.json`; the real set references private recordings and lives in the handoff folder.
  Build a new reader against it, and add a truth only when the value was read on an extracted frame. Truths carry a
  `split` (`dev` / `held`, whole games, decided before tuning): tune on `--split dev`, report `--split held` too.
- **Event check sets** (`tools/checksets.py`): bans, fights (+ ring stretches, red scenery), highlights, mode per game,
  own knocks and bars, respawns, heals / abilities, scored on full scans (`<rec>.scan.json` from `pcs_scan.py --out`),
  not the region cache: `recordings <folder>` lists what to scan, `score <folder> --scans DIR [--split] [--json]`
  gives found / missed / false and results right per split (`--misses` lists them). Only the scan contract is read.

## Conventions

- Commit messages: a plain summary line, then what and why. PRs: what changed for the players, how it was tested.
- UI text is short and literal ("Upload now", "Skip"). No jargon in anything a player reads.
- **Languages** (English, French; `app/web/i18n/<code>.json`, `pcs_i18n.py`, `web/i18n.js`): every word a player reads in
  the web UI goes through `t('English text', {values})` (index.html: `data-i18n`); the key is the English text with
  `{name}` for values, en.json is the source, a missing key shows English. Python keeps writing English (app.log,
  Activity data); `tx()` (Python and JS) turns a sentence the app wrote into the player's language at display time by
  matching the table's keys with their values (corner messages, tray, Activity, reasons). A new Python sentence the
  player sees: add its English template to en.json and its translation to fr.json. Game words stay English
  (`i18n/glossary.md`). `python tools/i18n_keys.py --update` adds new t() keys to en.json; tests check the tables match
  and no English is left outside t() in the main pages. Language setting: `settings.json` `language` (none = Windows
  display language if the app has it); changing it reloads the page. A new language = one more json file.
- Keep the web UI dependency-free. Check new UI at 1320 px and 900 px wide.
- Results the hub or the Loot Book consume (`*.scan.json`, `*.feed.json`) are a contract: add fields, don't
  rename or remove them without checking the hub's importer.

## Where the rest of the context lives

The private handoff folder on Blakey's PC (`D:\tools\pcs-handoff\`) has the project notes that can't be public:
`HANDOFF.md` (state of the work, roadmap, what to do next) and the reference notes on the HUD, sound cues, RSX
datatables, LiveAPI and the team hub. Read `HANDOFF.md` first.
