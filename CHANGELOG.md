# Changelog

## 2.2.0

- Publish the project as **Discord DM Clipper**.
- Rename the entry point to `discord_dm_clipper.py` and the installer to `install.py`.
- Translate command replies, startup messages, errors, logs, comments, docstrings,
  tests, and documentation into English.
- Use `clips/` for requested files and ISO-style dates in Discord captions.
- Include Linux and Windows setup instructions, a command reference,
  troubleshooting, validation notes, and the MIT License.
- Retain the verified 720p30 export, source selection, voice mixing, buffer expiry,
  and DAVE compatibility behavior from version 2.1.

## 2.1

- Prepare and execute davey 0.2 key transitions before acknowledging readiness.
- Replay early MLS messages after the DAVE session has been created.
- Separate receive readiness from outgoing encryption readiness.
- Expose DAVE readiness and video-frame counters in status diagnostics.

## 2.0

- Discover uncached Go Live screen shares from group-call voice states.
- Explicitly request RTC video forwarding.
- Separate camera and screen-share sources and support legacy source selection.
- Add screen-share screenshots, camera snapshots, and conversation exports.
