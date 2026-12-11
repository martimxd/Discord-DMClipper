"""Offline tests: no token, network, or Discord calls required."""
import array
from datetime import datetime
from fractions import Fraction
import json
import math
from pathlib import Path
import random
import struct
import subprocess
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

import av
import discord_dm_clipper as app


def packets(seconds, *, codec="libx264", fps=60, noisy=False):
    encoder = av.CodecContext.create(codec, "w")
    encoder.width, encoder.height = 320, 180
    encoder.pix_fmt = "yuv420p"
    encoder.time_base = Fraction(1, fps)
    encoder.framerate = Fraction(fps)
    encoder.gop_size = fps
    encoder.max_b_frames = 0
    encoder.options = ({"preset": "ultrafast", "tune": "zerolatency", "crf": "24"}
                       if codec == "libx264" else {"deadline": "realtime", "cpu-used": "8"})
    name = "H264" if codec == "libx264" else "VP8"
    for i in range(round(seconds * fps)):
        frame = av.VideoFrame(320, 180, "yuv420p")
        # Change color over time to detect playback speed changes.
        for plane, value in zip(frame.planes, (32 + (i // fps) * 3 % 190, 96, 160)):
            plane.update(random.Random(i + value).randbytes(plane.buffer_size) if noisy else bytes([value]) * plane.buffer_size)
        frame.pts = i
        for encoded in encoder.encode(frame):
            yield SimpleNamespace(media_type="video", codec=name, payload=bytes(encoded),
                                  timestamp=int(encoded.pts * 90000 / fps), ssrc=1,
                                  received_at=100 + float(encoded.pts) / fps, user_id=42)
    for encoded in encoder.encode(None):
        yield SimpleNamespace(media_type="video", codec=name, payload=bytes(encoded),
                              timestamp=int(encoded.pts * 90000 / fps), ssrc=1,
                              received_at=100 + float(encoded.pts) / fps, user_id=42)


def record(seconds, root, *, codec="libx264", fps=60, noisy=False):
    recorder = app.RollingRecorder(42, root, realtime=False)
    events = list(packets(seconds, codec=codec, fps=fps, noisy=noisy))
    # Real PCM audio, matching PCMDecodeSink output on the receive path.
    for i in range(round(seconds * 50)):
        samples = array.array("h", (int(5000 * math.sin(2 * math.pi * 440 * (i * 960 + j) / 48000))
                                  for j in range(960) for _ in range(2)))
        events.append(SimpleNamespace(media_type="audio", codec="pcm", payload=samples.tobytes(),
                                      timestamp=i * 960, ssrc=2, received_at=100+i*0.02, user_id=42))
    for packet in sorted(events, key=lambda x: x.received_at):
        recorder._consume(packet)
    return recorder


def probe(path):
    return json.loads(subprocess.check_output(["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)]))


class ClipsTest(unittest.TestCase):
    def test_select_stream(self):
        self.assertEqual(app.select_owner(42, {42, 99}), 42)
        self.assertEqual(app.select_owner(8, {99}), 99)
        self.assertIsNone(app.select_owner(8, {42, 99}))
        self.assertEqual(app.select_owner(8, {42, 99}, 99), 99)
        self.assertIsNone(app.select_owner(8, {42}, 99))

    def test_friend_gate(self):
        client = app.DiscordDMClipperClient()
        with patch.object(client, "get_relationship", return_value=None):
            self.assertFalse(client.trusted(42))
        with patch.object(client, "get_relationship", return_value=SimpleNamespace(type=app.discord.RelationshipType.friend)):
            self.assertTrue(client.trusted(42))
        with patch.object(client, "get_relationship", return_value=SimpleNamespace(type=app.discord.RelationshipType.incoming_request)):
            self.assertFalse(client.trusted(42))

    def test_expiry_and_saved_clip(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "buffer"
            directory = root / "session"
            directory.mkdir(parents=True)
            old = directory / "old.mkv"
            recent = directory / "new.mkv"
            incomplete = directory / "old.part"
            saved = Path(tmp) / "clips" / "clip_2026-12-11_10-00-00.mp4"
            saved.parent.mkdir()
            for path in (old, recent, incomplete, saved):
                path.write_bytes(b"video")
            import os
            for path in (old, incomplete, saved):
                os.utime(path, (1000, 1000))
            os.utime(recent, (2200, 2200))
            app.prune_temp(root, now=2201)
            self.assertFalse(old.exists())
            self.assertFalse(incomplete.exists())
            self.assertTrue(recent.exists())
            self.assertTrue(saved.exists())

    def test_video_audio_and_last_minute(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            recorder = record(65, root / "buffer", fps=30)
            snapshot = recorder.snapshot(165)
            output = root / "clip.mp4"
            created = datetime(2026, 12, 11, 10, 0, 0, tzinfo=ZoneInfo("Europe/Lisbon"))
            try:
                duration = app.export_clip(snapshot, output, created=created)
                info = probe(output)
                video = next(s for s in info["streams"] if s["codec_type"] == "video")
                audio = next(s for s in info["streams"] if s["codec_type"] == "audio")
                self.assertEqual((video["width"], video["height"]), (1280, 720))
                self.assertEqual(video["r_frame_rate"], "30/1")
                self.assertEqual(video["codec_name"], "h264")
                self.assertEqual(audio["codec_name"], "aac")
                self.assertAlmostEqual(duration, 60, places=2)
                self.assertAlmostEqual(float(info["format"]["duration"]), 60, delta=0.15)
                self.assertLess(output.stat().st_size, 20_000_000)
                self.assertIn("2026-12-11 10:00:00", info["format"]["tags"]["title"])
                # The first frame should come from about 5 seconds into the source.
                with av.open(str(output)) as media:
                    first = next(media.decode(video=0))
                    y = first.planes[0]
                    self.assertGreater(bytes(y)[360*y.line_size+640], 42)
                # Verify that audio has not been replaced by silence.
                pcm = subprocess.check_output(["ffmpeg", "-v", "error", "-i", str(output), "-t", "2", "-vn", "-f", "s16le", "-ac", "1", "pipe:1"])
                values = struct.unpack(f"<{len(pcm)//2}h", pcm)
                self.assertGreater(max(abs(v) for v in values), 1000)
                print(f"\nAcceptance: {video['width']}x{video['height']} {video['r_frame_rate']} fps; {info['format']['duration']} s; {output.stat().st_size} bytes; AAC audio.")
            finally:
                snapshot.cleanup()
                recorder.cleanup()

    def test_vp8_60_to_30_and_early_clip(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            recorder = record(3, root / "buffer", codec="libvpx", fps=60)
            snapshot = recorder.snapshot(103)
            try:
                output = root / "vp8.mp4"
                app.export_clip(snapshot, output)
                info = probe(output)
                video = next(s for s in info["streams"] if s["codec_type"] == "video")
                self.assertEqual(video["r_frame_rate"], "30/1")
                self.assertAlmostEqual(float(info["format"]["duration"]), 3, delta=0.15)
            finally:
                snapshot.cleanup()
                recorder.cleanup()

    def test_stricter_size_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            recorder = record(3, root / "buffer", fps=30, noisy=True)
            snapshot = recorder.snapshot(103)
            try:
                original = root / "original.mp4"
                limited = root / "limited.mp4"
                app.export_clip(snapshot, original)
                limit = min(100_000, original.stat().st_size // 2)
                app.export_clip(snapshot, limited, limit=limit)
                self.assertLess(limited.stat().st_size, limit)
                self.assertAlmostEqual(float(probe(limited)["format"]["duration"]), 3, delta=0.15)
                print(f"\nCompression with a smaller limit: {original.stat().st_size} -> {limited.stat().st_size} bytes (limit {limit}).")
            finally:
                snapshot.cleanup()
                recorder.cleanup()

    def test_realtime_queue_and_close(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = list(packets(1, fps=30))
            recorder = app.RollingRecorder(42, root / "buffer")
            origin = time.perf_counter()
            snapshot = None
            try:
                for packet in source:
                    when = origin + packet.received_at - 100
                    time.sleep(max(0, when - time.perf_counter()))
                    packet.received_at = when
                    recorder.write(packet)
                snapshot = recorder.snapshot(time.perf_counter())
                self.assertIsNone(recorder.error)
                self.assertEqual(recorder.dropped, 0)
                output = root / "realtime.mp4"
                app.export_clip(snapshot, output)
                self.assertGreater(float(probe(output)["format"]["duration"]), 0.8)
            finally:
                if snapshot:
                    snapshot.cleanup()
                recorder.cleanup()
                recorder.thread.join(timeout=3)
                self.assertFalse(recorder.thread.is_alive())


if __name__ == "__main__":
    unittest.main(verbosity=2)
