# Validation

## Version 2.2.0 — 2026-12-11

The renamed English version passed its local dependency check and the complete
offline suite on Python 3.12.16 on Linux:

```bash
python discord_dm_clipper.py --check
python -m unittest -v test_local test_call_media test_dave_compat
```

**25 tests passed in 54.397 seconds.** No Discord token or network connection
was used for this run.

The tests cover:

- Friendship checks and source selection.
- Expiry of temporary segments while preserving explicitly saved clips.
- Receiving real H.264 packets through a background recorder thread.
- Trimming 65 seconds of input to the final 60 seconds.
- H.264 output at 1280 × 720, 30 FPS, with AAC audio and date metadata.
- VP8 60 FPS input converted to 30 FPS.
- Saving three-second video and approximately 0.8-second conversation clips.
- Actual file-size measurement and two-pass recompression under a smaller limit.
- Go Live discovery when the stream cache is empty, without duplicate connections.
- Requesting both screen-share and camera video layers.
- Selecting screen, camera, and simulcast SSRCs independently.
- Camera decoding and valid PNG output.
- Mixing independent RTP clock origins, timestamp wrap, and silent intervals.
- Including synthetic conversation and application audio in the same clip,
  confirmed by frequency analysis.
- Preparing DAVE keys before readiness acknowledgments, immediate transition
  zero, deferred execution, early MLS replay, recovery, and idempotent installation.

Representative output from this run:

| Check | Result |
| --- | --- |
| Exported synthetic video | 60.000000 s, H.264, 1280 × 720, 30 FPS, AAC, 523,587 bytes |
| Recompression stress test | 12,525,938 bytes reduced to 97,953 bytes under a 100,000-byte test limit |
| Dependency check | Passed with discord.py-self 2.2.0a and PyAV 19.0.2 |

The unusually small stress-test limit deliberately exercises the fallback. It
does not represent the quality or size target used for normal clips.

## Earlier live media validation

The DAVE adapter and recording paths carried into this release were validated
in a real group call in version 2.1, with the account owner's authorization.
Only aggregate results are published here; private group links, credentials,
recordings, and diagnostic launchers are excluded.

| Command | Observed result |
| --- | --- |
| `!screenshot @user` | Actual game screenshot, PNG 1280 × 720, 503,157 bytes |
| `!pic` | Camera PNG 1280 × 720, 581,089 bytes; camera selected separately from screen share |
| `!clip @user` | MP4 uploaded to the group, 60.000 s, H.264, 1280 × 720, 30 FPS, AAC 48 kHz, 1,185,211 bytes |
| Video reception | DAVE ready and encrypt-ready; stream frame counter increased to 6,942 completed frames |

The downloaded live clip's audio track was silent during its captured window.
A separate check with recent live speech was not completed. The offline tests
verify non-silent audio capture and mixing using generated audio; the earlier
live clip is not evidence of non-silent call conversation reception.

The English version was tested offline after translation. No new Discord call
was started for this release. Multiple simultaneous real screen shares have
not been benchmarked. Windows setup instructions are supplied, but this test run
was on Linux; Python versions other than 3.12 were not tested.

## DAVE compatibility

The pinned SDK originally called `process_welcome` and `process_commit` using
the previous davey semantics. In davey 0.2, key activation also requires
`prepare_transition` and `execute_transition`. Without those steps, incoming
video frames could remain queued while the DAVE session was not ready.

`dave_compat.py` prepares and executes transitions in the documented order,
preserves early MLS messages, and distinguishes receive readiness from outgoing
encryption readiness. Cryptographic operations remain in davey; encryption is
not disabled.

Primary references:

- [davey 0.2 migration guide](https://github.com/Snazzah/davey/wiki/Migrating-to-0.2.0)
- [davey releases](https://github.com/Snazzah/davey/releases)
- [discord-native-voice source](https://github.com/dolfies/discord-native-voice)

Discord's protocol and these development APIs can change. A successful local
test run does not guarantee future service compatibility or performance on
every machine.
