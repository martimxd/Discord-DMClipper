# Discord DM Clipper

Save the moment after it happens. Discord DM Clipper keeps a rolling buffer of
screen shares and conversation in a Discord group DM. Send a command to save the
last **up to 60 seconds**, take a screenshot, or capture a camera frame.

**720p · 30 FPS · H.264 MP4 · English interface · Python 3.12+**

Created by [martimxd](https://github.com/martimxd). Released under the
[MIT License](LICENSE).

> This project automates a Discord user account. Discord
> [prohibits selfbots](https://support.discord.com/hc/en-us/articles/115002192352-Automated-User-Accounts-Self-Bots)
> and may terminate the account. This is an unofficial project, not a Discord
> application bot. Let everyone in the call know that buffering is active.

## Features

- Save a screen share with **all received participants' voices**, plus the shared
  application's audio when available.
- Choose a screen share with `!clip @user`, or use the automatic source selection.
- Capture screen-share and camera images independently.
- Save the conversation as an MP3 with `!voice`.
- Start and stop with `!join` and `!leave`; only the account itself or its friends
  can control joining, leaving, and legacy source selection.
- Automatically expire unrequested temporary buffers after 20 minutes.
- Use date-and-time filenames and embedded video titles.
- Check stream discovery, received video, and DAVE state with `!status`.

Only **group DMs** are supported. Servers and one-to-one DMs are ignored. One
instance handles one active group call. Other group participants can request
clips and images after an authorized user starts the session.

## Requirements

- Python **3.12 or newer**. Python 3.12 is the verified runtime.
- Git, needed by the dependency installer.
- FFmpeg and ffprobe on `PATH`, with the `libx264` and `libmp3lame` encoders.
- A network connection that permits Discord voice UDP traffic.
- The complete project folder, including `call_media.py` and `dave_compat.py`.

The installer pins the SDK and media dependencies to the versions used during
validation. Use `install.py` rather than installing the latest SDK separately.

## Get the project

```bash
git clone https://github.com/martimxd/Discord-DMClipper.git
cd Discord-DMClipper
```

Alternatively, choose **Code → Download ZIP** on GitHub, then extract **all** the
files. Run the program from the extracted folder.

## Install on Ubuntu / Linux

Install the system tools and confirm your Python version:

```bash
sudo apt update
sudo apt install python3-venv ffmpeg git
python3 --version
```

Your Python must be 3.12 or newer. From the project folder:

```bash
python3 -m venv .venv
.venv/bin/python install.py
.venv/bin/python discord_dm_clipper.py --check
```

## Install on Windows

Install [Python 3.12+](https://www.python.org/downloads/),
[Git](https://git-scm.com/downloads/win), and
[FFmpeg](https://ffmpeg.org/download.html). Make sure both `git` and `ffmpeg`
work from PowerShell. From the extracted project folder:

```powershell
py -3.12 -m venv .venv
.venv\Scripts\python.exe install.py
.venv\Scripts\python.exe discord_dm_clipper.py --check
```

If you use another installed Python version, adjust the `py -3.12` selector.

## Configure your account

Set the `DISCORD_TOKEN` environment variable **on your own computer**. It takes
priority over the placeholder in the source file.

Linux:

```bash
export DISCORD_TOKEN="YOUR_USER_TOKEN"
.venv/bin/python discord_dm_clipper.py
```

Windows PowerShell:

```powershell
$env:DISCORD_TOKEN = "YOUR_USER_TOKEN"
.venv\Scripts\python.exe discord_dm_clipper.py
```

Alternatively, open `discord_dm_clipper.py` and replace only the placeholder near
the top of the file:

```python
TOKEN = "YOUR_USER_TOKEN"
```

Keep the quotes. Never publish your token, commit it, or include it in an issue.
No account credentials are supplied with this project. A standard application
bot token is not supported by this implementation.

## Use it

1. Run the program on a computer that will stay online for the call.
2. Add the account to a group DM using Discord's normal invitation controls.
3. Join the group call from another account, then send `!join` from a friend of
   the recording account, or from the recording account itself.
4. Start sharing your screen. The program announces that buffering is active.
5. After some video has arrived, send `!clip`, `!screenshot`, `!pic`, or `!voice`.
6. Send `!leave` to stop, or press Ctrl+C in the terminal to exit the program.

Buffering begins **after `!join`**. The program cannot recover video or voices
from before it joined. If only 12 seconds are available, the requested clip is
about 12 seconds long; it does not wait for a full minute. A screen share that
starts later than the call has a shorter available history.

Run only one instance for the recording account. A recording account's own
screen share is not selected by this implementation.

## Commands

| Command | Action | Who can use it |
| --- | --- | --- |
| `!join` | Join this group call and start buffering. | Account itself or a friend |
| `!leave` | Leave the active call and stop buffering. | Account itself or a friend |
| `!clip` | Save up to 60 seconds of a screen share with the call conversation. | Active group participants |
| `!clip @user` | Save that user's screen share with everyone's received voices. | Active group participants |
| `!screenshot [@user]` | Save a PNG of the latest screen-share frame. | Active group participants |
| `!pic [@user]` | Save a PNG of the latest camera frame. | Active group participants |
| `!voice` | Save up to 60 seconds of the conversation as an MP3. | Active group participants |
| `!status` | Show connection, source, video, and DAVE diagnostics. | Active group participants |
| `!watch @user screen` | Treat an untyped legacy RTC video source as a screen share. | Account itself or a friend |
| `!watch @user camera` | Treat an untyped legacy RTC video source as a camera. | Account itself or a friend |

Square brackets mean the mention is optional; do not type the brackets. A numeric
user ID also works. Without a mention, the program prefers the command author's
source. If the author has no matching source and only one is available, it uses
that source. If several remain, specify an `@user`.

The friendship rule controls the program's commands. It does not change Discord's
own group invitation rules or automatically accept friend requests.

## Quality and upload size

| Output | Format |
| --- | --- |
| Video clip | MP4, H.264, 1280 × 720, 30 FPS; AAC stereo audio |
| Screen-share screenshot | PNG, 1280 × 720 |
| Camera snapshot | PNG, original aspect ratio, at most 1280 × 720; no upscaling |
| Conversation | MP3, 128 kbit/s |

The rolling video buffer uses CRF 20. Export uses Lanczos scaling, CRF 22, and the
`slow` x264 preset. Aspect ratios are preserved with padding where needed.
The complete file is measured before upload and must be **under 20,000,000 bytes**.
If necessary, two-pass encoding calculates a lower bitrate with space reserved
for audio and container overhead. If Discord rejects the upload size, video
export retries once with a 9.5 MB target.

The 20 MB target is a program setting, not a guarantee of any account's Discord
upload allowance. Fast motion and complex scenes may need more compression.
Converting low-quality incoming video to 720p cannot restore missing detail.

Conversation audio includes silent intervals. Muted users have no voice audio
to include. Shared application sound is included when Discord delivers it and
is mixed with the call conversation. See [validation and limitations](VALIDATION.md).

## Configuration

Edit the constants near the top of `discord_dm_clipper.py` if needed:

| Setting | Default | Meaning |
| --- | --- | --- |
| `CLIP_SECONDS` | `60` | Maximum requested video/conversation duration |
| `TEMP_RETENTION_SECONDS` | `20 * 60` | Temporary buffer expiry, in seconds |
| `MAX_UPLOAD_BYTES` | `20_000_000` | Upper size target checked before upload |
| `TIMEZONE` | `"Europe/Lisbon"` | IANA timezone for filenames, titles, and captions; `"UTC"` also works |
| `MAX_BUFFER_BYTES` | `512 * 1024 * 1024` | Additional disk limit for temporary video segments |
| `FFMPEG` | `"ffmpeg"` | FFmpeg executable name or absolute path |

## Saved files and cleanup

Requested files are saved in **`clips/`** and sent to the same group:

```text
clip_2026-12-11_12-30-00_123456.mp4
screenshot_2026-12-11_12-30-00_123456.png
pic_2026-12-11_12-30-00_123456.png
voice_2026-12-11_12-30-00_123456.mp3
```

- Temporary video segments in `buffer/` expire after 20 minutes. Cleanup runs
  every five seconds and may remove older segments earlier above 512 MiB total.
- Conversation packets are compressed in RAM with the same expiry and an
  additional 64 MiB payload limit. They are cleared when the program leaves.
- Cameras retain only the latest frame in RAM; no continuous camera video is saved.
- Explicitly requested files in `clips/` are retained. Clean these up manually.
- Export working copies are removed after the upload attempt. A failed upload
  leaves the exported file in `clips/`.
- Uploaded Discord messages and attachments are not deleted by cleanup.

Expiry runs while the program is running. Temporary files left after a shutdown
are checked at the next startup. Both output folders are excluded from Git.

## Troubleshooting

| Problem | What to check |
| --- | --- |
| `No module named 'dave_compat'` or `'call_media'` | Extract the whole project. Keep both modules beside `discord_dm_clipper.py`. |
| `No module named 'discord'` or `'av'` | Run `install.py` using the same virtual environment used to launch the program. |
| Dependency version conflict | Use the supplied installer in a fresh virtual environment. The SDK and extension require a deliberate separate installation. |
| FFmpeg not found | Add FFmpeg to `PATH`, then run `ffmpeg -version` and `--check`. |
| Connected to voice, but no video | Send `!status`. A completed voice handshake alone does not mean video frames are arriving. |
| No screen-share source detected | Start a screen share from another account. For an untyped legacy source, try `!watch @user screen`. |
| Camera unavailable | Enable the camera, allow time for a keyframe, then try `!pic @user`. Use `!watch @user camera` for an untyped legacy source. |
| Video packets arrive but no decoded frames | Confirm `dave_compat.py` is present and the pinned dependencies are installed. Check DAVE readiness in `!status`. |
| Silent voice recording | Check that participants spoke during the buffered window with their microphones unmuted. Check the conversation packet counter in `!status`. |
| UDP/network error | The machine and network must allow Discord voice traffic. A working text connection alone is insufficient. |
| Recorder falls behind | Reduce simultaneous screen shares or other CPU-intensive tasks. |
| Connection remains stuck | Send `!leave`, then `!join`. Earlier in-memory call audio is cleared. |

## Updates

Stop the program before updating. Keep your token configured locally, pull the
new files, and follow any dependency changes in [CHANGELOG.md](CHANGELOG.md).
If you previously used a download with a different entry-point name, launch
`discord_dm_clipper.py` from this version and keep all helper modules together.
The output directory in this release is `clips/`; older exported folders can be
kept separately.

## Development and validation

Run local checks without logging in:

```bash
.venv/bin/python discord_dm_clipper.py --check
.venv/bin/python -m unittest -v test_local test_call_media test_dave_compat
```

On Windows, replace `.venv/bin/python` with `.venv\Scripts\python.exe`.
The suite exercises video/audio encoding, early clips, expiry, source selection,
and the DAVE transition adapter. No token or Discord connection is required.
See [VALIDATION.md](VALIDATION.md) for what has and has not been verified.

## Dependencies and credits

- [discord.py-self](https://github.com/dolfies/discord.py-self), pinned to commit
  `f3301d9a0a8561885c926a98524db37734b4cf67`.
- [discord-native-voice](https://github.com/dolfies/discord-native-voice) 0.1.1 and
  its [documentation](https://discord-native-voice.readthedocs.io/en/latest/).
- [PyAV](https://github.com/PyAV-Org/PyAV) 19.0.2 and FFmpeg for media processing.
- [davey](https://github.com/Snazzah/davey) 0.2.0 for DAVE encryption support.
- `tzdata` 2026.6 for timezone data.

The pinned SDK reports `2.2.0a`, while the native extension declares a dependency
on the final `2.2.0` version. `install.py` installs the extension separately with
`--no-deps` after installing the verified prerequisites. The included adapter
handles the [davey 0.2 transition API](https://github.com/Snazzah/davey/wiki/Migrating-to-0.2.0)
without disabling encryption. Future Discord or SDK changes may require updates.

Dependencies retain their own licenses. For bugs, open an
[issue](https://github.com/martimxd/Discord-DMClipper/issues) with your OS, Python
version, command, and relevant error text. Remove tokens, private group IDs,
media, and other personal data before posting.
