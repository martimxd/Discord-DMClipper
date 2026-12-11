#!/usr/bin/env python3
"""Discord DM Clipper: screen-share clips in group DMs. Python 3.12+.

Configure TOKEN, run install.py, then run this file.
!join and !leave: account friends only. !clip: active group participants.
Buffering starts AFTER !join; earlier video cannot be recovered.
"""
from __future__ import annotations

import argparse
import asyncio
import concurrent.futures
import contextlib
from dataclasses import dataclass
from datetime import datetime, timezone
from fractions import Fraction
import logging
import os
from pathlib import Path
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from zoneinfo import ZoneInfo

import av
import discord
from discord.ext.native_voice import MediaPacket, MediaSink, PCMDecodeSink
from discord.ext.native_voice import StreamClient, VoiceClient
from call_media import CallVoiceBuffer, LatestCamera, write_png
from dave_compat import install_dave_compat

install_dave_compat()

# ---------------- Configuration ----------------
TOKEN = "PUT_YOUR_USER_TOKEN_HERE"
CLIP_SECONDS = 60
TEMP_RETENTION_SECONDS = 20 * 60
MAX_UPLOAD_BYTES = 20_000_000  # 20 decimal MB; checked before uploading.
FPS, WIDTH, HEIGHT = 30, 1280, 720
SEGMENT_SECONDS = 2
TIMEZONE = "Europe/Lisbon"
FFMPEG = "ffmpeg"
VERSION = "2.2.0"
BASE = Path(__file__).resolve().parent
BUFFER_DIR = BASE / "buffer"
CLIPS_DIR = BASE / "clips"
MAX_BUFFER_BYTES = 512 * 1024 * 1024  # Additional disk limit for multiple screen shares.
# ------------------------------------------------
log = logging.getLogger("discord_dm_clipper")


@dataclass(frozen=True)
class Segment:
    path: Path
    start: float
    end: float


@dataclass
class Snapshot:
    directory: Path
    segments: list[Segment]
    start: float
    end: float

    def cleanup(self):
        shutil.rmtree(self.directory, ignore_errors=True)


@dataclass
class SnapshotRequest:
    end: float
    future: concurrent.futures.Future


def prune_temp(root: Path = BUFFER_DIR, *, now: float | None = None):
    """Delete temporary segments only; preserve saved clips."""
    now = time.time() if now is None else now
    survivors = []
    for path in root.glob("*/*.mkv"):
        try:
            stat = path.stat()
            if now - stat.st_mtime >= TEMP_RETENTION_SECONDS:
                path.unlink(missing_ok=True)
            else:
                survivors.append((stat.st_mtime, stat.st_size, path))
        except FileNotFoundError:
            pass
    total = sum(size for _, size, _ in survivors)
    for _, size, path in sorted(survivors):
        if total <= MAX_BUFFER_BYTES:
            break
        path.unlink(missing_ok=True)
        total -= size
    # Incomplete files left by an interrupted run also expire.
    for path in root.glob("*/*.part"):
        with contextlib.suppress(FileNotFoundError):
            if now - path.stat().st_mtime >= TEMP_RETENTION_SECONDS:
                path.unlink(missing_ok=True)
    for directory in root.glob("*"):
        if directory.is_dir():
            with contextlib.suppress(OSError):
                directory.rmdir()


class RollingRecorder(MediaSink):
    """Decode video and retain compressed H.264/AAC segments at 720p30.

    The network callback only adds packets to a bounded queue. Video processing
    and disk writes run in a dedicated thread. Each segment is independent,
    so exporting a clip never depends on a keyframe that has already expired.
    """

    def __init__(self, owner_id: int, root: Path = BUFFER_DIR, *, realtime=True):
        super().__init__()
        self.owner_id = owner_id
        self.directory = root / f"{owner_id}_{uuid.uuid4().hex}"
        self.directory.mkdir(parents=True, exist_ok=True)
        self.incoming = queue.Queue(maxsize=256)
        self.requests = queue.Queue()
        self.stop_event = threading.Event()
        self.error: str | None = None
        self.dropped = 0
        self.decode_errors = 0
        self.video_packets = 0
        self.segments: list[Segment] = []
        self.decoder = None
        self.decoder_key = None
        self.graph = None
        self.graph_key = None
        self.latest = None
        self.next_tick = None
        self.last_video = None
        self.container = None
        self.video = self.audio = self.resampler = None
        self.part_path = None
        self.segment_start = 0.0
        self.video_frames = 0
        self.audio_end = 0
        self.audio_clock = None
        self.realtime = realtime
        self.thread = None
        if realtime:
            self.thread = threading.Thread(target=self._run, daemon=True)
            self.thread.start()

    def wants_media(self, media_type, codec):
        return media_type == "video" or (media_type == "audio" and codec == "pcm")

    def write(self, packet: MediaPacket):
        if self.stop_event.is_set() or self.error:
            return
        # This sink belongs to one screen share, rather than the entire call.
        if packet.user_id not in (None, self.owner_id):
            return
        if not self.wants_media(packet.media_type, packet.codec):
            return
        if packet.media_type == "video":
            self.video_packets += 1
        if len(packet.payload) > 8 * 1024 * 1024:
            self.dropped += 1
            return
        try:
            self.incoming.put_nowait(packet)
        except queue.Full:
            self.dropped += 1

    def _scaled(self, frame):
        key = (frame.width, frame.height, frame.format.name)
        if self.graph_key != key:
            graph = av.filter.Graph()
            source = graph.add_buffer(template=frame)
            scale = graph.add("scale", f"{WIDTH}:{HEIGHT}:force_original_aspect_ratio=decrease:force_divisible_by=2:flags=lanczos+accurate_rnd")
            pad = graph.add("pad", f"{WIDTH}:{HEIGHT}:(ow-iw)/2:(oh-ih)/2:color=black")
            fmt = graph.add("format", "pix_fmts=yuv420p")
            sink = graph.add("buffersink")
            source.link_to(scale)
            scale.link_to(pad)
            pad.link_to(fmt)
            fmt.link_to(sink)
            graph.configure()
            self.graph, self.graph_key = graph, key
        self.graph.push(frame)
        return self.graph.pull()

    def _open_segment(self, start):
        self.segment_start = start
        self.video_frames = self.audio_end = 0
        self.part_path = self.directory / f"{uuid.uuid4().hex}.part"
        self.container = av.open(str(self.part_path), "w", format="matroska")
        self.video = self.container.add_stream("libx264", rate=FPS)
        self.video.width, self.video.height = WIDTH, HEIGHT
        self.video.pix_fmt = "yuv420p"
        self.video.codec_context.time_base = Fraction(1, FPS)
        self.video.codec_context.gop_size = FPS * SEGMENT_SECONDS
        self.video.codec_context.max_b_frames = 0
        self.video.options = {
            "preset": "fast", "tune": "zerolatency", "crf": "20",
            "maxrate": "8000k", "bufsize": "16000k", "threads": "2",
        }
        # A continuous audio track, including silence, allows clean concatenation.
        self.audio = self.container.add_stream("aac", rate=48000)
        self.audio.layout = "stereo"
        self.audio.bit_rate = 48_000
        self.resampler = av.AudioResampler(format="fltp", layout="stereo", rate=48000)

    def _encode_audio(self, payload: bytes, samples: int):
        frame = av.AudioFrame(format="s16", layout="stereo", samples=samples)
        frame.planes[0].update(payload)
        frame.sample_rate = 48000
        frame.time_base = Fraction(1, 48000)
        frame.pts = self.audio_end
        for converted in self.resampler.resample(frame):
            for packet in self.audio.encode(converted):
                self.container.mux(packet)
        self.audio_end += samples

    def _fill_audio(self, until):
        while self.audio_end < until:
            count = min(960, until - self.audio_end)
            self._encode_audio(bytes(count * 4), count)

    def _close_segment(self):
        if self.container is None:
            return
        duration = self.video_frames / FPS
        self._fill_audio(round(duration * 48000))
        for frame in self.resampler.resample(None):
            for packet in self.audio.encode(frame):
                self.container.mux(packet)
        for stream in (self.video, self.audio):
            for packet in stream.encode(None):
                self.container.mux(packet)
        self.container.close()
        self.container = None
        path = self.part_path.with_suffix(".mkv")
        self.part_path.replace(path)
        self.segments.append(Segment(path, self.segment_start, self.segment_start + duration))
        self.segments = [s for s in self.segments if s.path.exists()]

    def _advance(self, until):
        if self.latest is None or self.next_tick is None:
            return
        if until - self.next_tick > 3:
            raise RuntimeError("Encoding fell more than 3 seconds behind. Reduce the number of simultaneous screen shares.")
        while self.next_tick < until - 1e-6:
            if self.container is None:
                self._open_segment(self.next_tick)
            frame = self.latest
            frame.pts = self.video_frames
            frame.time_base = Fraction(1, FPS)
            for packet in self.video.encode(frame):
                self.container.mux(packet)
            self.video_frames += 1
            self.next_tick += 1 / FPS
            # Allow audio 100 ms to arrive before filling gaps with silence.
            self._fill_audio(max(0, round((self.video_frames / FPS - 0.10) * 48000)))
            if self.video_frames >= FPS * SEGMENT_SECONDS:
                self._close_segment()

    def _consume(self, packet):
        when = packet.received_at if packet.received_at is not None else time.perf_counter()
        self._advance(when)
        if packet.media_type == "video":
            key = (packet.codec.upper(), packet.ssrc)
            if key != self.decoder_key:
                names = {"H264": "h264", "H265": "hevc", "VP8": "vp8", "VP9": "vp9", "AV1": "av1"}
                self.decoder = av.CodecContext.create(names[key[0]], "r")
                self.decoder_key = key
                self.graph_key = None
            encoded = av.Packet(packet.payload)
            encoded.pts = encoded.dts = packet.timestamp
            encoded.time_base = Fraction(1, 90000)
            try:
                frames = self.decoder.decode(encoded)
            except av.error.FFmpegError:
                # A connection may start before the first keyframe arrives.
                self.decode_errors += 1
                if self.decode_errors in (1, 100):
                    log.warning("Video received from %s using %s; waiting for a valid keyframe (%s decode failures).",
                                self.owner_id, packet.codec, self.decode_errors)
                return
            for frame in frames:
                frame.time_base = Fraction(1, 90000)
                self.latest = self._scaled(frame)
                self.last_video = when
                if self.next_tick is None:
                    self.next_tick = when
                    log.info("First decoded frame: user=%s codec=%s input=%sx%s output=720p30",
                             self.owner_id, packet.codec, frame.width, frame.height)
        elif self.container is not None:
            # Use the RTP clock to keep network jitter from changing audio timing.
            if self.audio_clock is None or self.audio_clock[0] != packet.ssrc:
                self.audio_clock = (packet.ssrc, packet.timestamp, when)
            _, stamp, origin = self.audio_clock
            delta = ((packet.timestamp - stamp + 2**31) % 2**32) - 2**31
            sound_time = origin + delta / 48000
            if abs(sound_time - when) > 0.5:
                self.audio_clock = (packet.ssrc, packet.timestamp, when)
                sound_time = when
            start = round((sound_time - self.segment_start) * 48000)
            samples = len(packet.payload) // 4
            trim = max(0, self.audio_end - start)
            if trim < samples:
                self._fill_audio(max(0, start))
                self._encode_audio(packet.payload[trim * 4:samples * 4], samples - trim)

    def _snapshot(self, end):
        if self.error:
            raise RuntimeError(self.error)
        if self.latest is None:
            raise RuntimeError("No screen-share video has arrived yet. Wait a few seconds.")
        if self.last_video is not None and end - self.last_video > 15:
            raise RuntimeError("No video has been received from this screen share for over 15 seconds.")
        self._advance(end)
        self._close_segment()
        selected = [s for s in self.segments if s.end > end - CLIP_SECONDS and s.start < end and s.path.exists()]
        if not selected:
            raise RuntimeError("The screen-share buffer is still empty.")
        directory = Path(tempfile.mkdtemp(prefix="discord-dm-clipper-export-"))
        try:
            copied = []
            for index, segment in enumerate(selected):
                target = directory / f"{index:04d}.mkv"
                shutil.copyfile(segment.path, target)
                copied.append(Segment(target, segment.start, segment.end))
            return Snapshot(directory, copied, max(end - CLIP_SECONDS, selected[0].start), min(end, selected[-1].end))
        except BaseException:
            shutil.rmtree(directory, ignore_errors=True)
            raise

    def snapshot(self, end):
        if not self.realtime:
            return self._snapshot(end)
        if self.error or self.stop_event.is_set():
            raise RuntimeError(self.error or "Recording has stopped.")
        future = concurrent.futures.Future()
        self.requests.put(SnapshotRequest(end, future))
        try:
            return future.result(timeout=15)
        except concurrent.futures.TimeoutError:
            future.cancel()
            raise RuntimeError("The recorder took too long to respond.") from None

    def _run(self):
        try:
            while not self.stop_event.is_set():
                try:
                    packet = self.incoming.get(timeout=0.02)
                except queue.Empty:
                    packet = None
                if packet is not None:
                    self._consume(packet)
                # Drain received packets before finalizing a snapshot.
                if not self.requests.empty() and self.incoming.empty():
                    request = self.requests.get_nowait()
                    if request.future.set_running_or_notify_cancel():
                        try:
                            request.future.set_result(self._snapshot(request.end))
                        except Exception as exc:
                            request.future.set_exception(exc)
                if self.incoming.empty():
                    self._advance(time.perf_counter() - 0.05)
        except Exception as exc:
            self.error = f"{type(exc).__name__}: {exc}"
            log.exception("Failed to record screen share from %s", self.owner_id)
        finally:
            with contextlib.suppress(Exception):
                self._close_segment()
            while not self.requests.empty():
                request = self.requests.get_nowait()
                if request.future.set_running_or_notify_cancel():
                    request.future.set_exception(RuntimeError(self.error or "Recording has stopped."))

    def cleanup(self):
        self.stop_event.set()
        self._closed = True


def _ffmpeg(args):
    result = subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-nostdin", "-y", *args],
                            capture_output=True, timeout=180)
    if result.returncode:
        raise RuntimeError("FFmpeg: " + result.stderr.decode(errors="replace")[-1600:])


def export_clip(snapshot: Snapshot, output: Path, *, limit=MAX_UPLOAD_BYTES, created=None, voice_path=None):
    created = created or datetime.now(ZoneInfo(TIMEZONE))
    manifest = snapshot.directory / "concat.txt"
    manifest.write_text("".join(f"file '{s.path.name}'\nduration {s.end-s.start:.9f}\n" for s in snapshot.segments), encoding="utf-8")
    offset = max(0, snapshot.start - snapshot.segments[0].start)
    duration = snapshot.end - snapshot.start
    if duration < 0.2:
        raise RuntimeError("Not enough video is available yet. Wait a few seconds.")
    source_input = ["-f", "concat", "-safe", "1", "-i", str(manifest)]
    trim = ["-ss", f"{offset:.9f}", "-t", f"{duration:.9f}"]
    first_pass_input = [*source_input, *trim, "-map", "0:v:0"]
    if voice_path is not None:
        # The WAV starts at the first segment origin, including the small
        # pre-roll that -ss trims from both tracks.
        inputs = [*source_input, "-i", str(voice_path), *trim, "-filter_complex",
                  "[0:a:0][1:a:0]amix=inputs=2:duration=longest:dropout_transition=0:normalize=0,alimiter=limit=0.95:latency=1[mixed]",
                  "-map", "0:v:0", "-map", "[mixed]"]
    else:
        inputs = [*source_input, *trim]
    video = ["-vf", f"fps={FPS},scale={WIDTH}:{HEIGHT}:flags=lanczos,setsar=1", "-c:v", "libx264", "-preset", "slow", "-pix_fmt", "yuv420p", "-threads", "2"]
    audio = ["-c:a", "aac", "-b:a", "48k", "-ac", "2"]
    metadata = ["-movflags", "+faststart", "-metadata", f"title=Clip {created:%Y-%m-%d %H:%M:%S %Z}",
                "-metadata", f"creation_time={created.astimezone(timezone.utc).isoformat()}"]
    temp = output.with_name(output.stem + ".writing.mp4")
    try:
        _ffmpeg([*inputs, *video, "-crf", "22", *audio, *metadata, str(temp)])
        if temp.stat().st_size >= limit:
            # The complete file, including audio and container overhead, must fit.
            # Use two passes with a 4% overhead margin to preserve detail.
            bitrate = max(80_000, int(limit * 0.96 * 8 / duration) - 48_000)
            passlog = snapshot.directory / "ffmpeg-pass"
            for attempt in range(3):
                _ffmpeg([*first_pass_input, *video, "-b:v", str(bitrate), "-pass", "1", "-passlogfile", str(passlog), "-an", "-f", "null", os.devnull])
                _ffmpeg([*inputs, *video, "-b:v", str(bitrate), "-pass", "2", "-passlogfile", str(passlog), *audio, *metadata, str(temp)])
                if temp.stat().st_size < limit:
                    break
                ratio = min(0.95, limit * 0.96 / temp.stat().st_size)
                bitrate = max(40_000, int(bitrate * ratio))
        if temp.stat().st_size >= limit:
            raise RuntimeError("Could not compress the clip below the upload limit.")
        temp.replace(output)
        return duration
    finally:
        temp.unlink(missing_ok=True)


@dataclass(frozen=True)
class RTCVideoSource:
    ssrc: int
    kind: str
    quality: int = 100


def rtc_video_source(data, kind=None):
    """Choose one layer per source; do not combine simulcast layers or RTX."""
    def field(stream, name, default=None):
        return stream.get(name, default) if isinstance(stream, dict) else getattr(stream, name, default)

    streams = data.get("streams") or ()
    candidates = []
    for stream in streams:
        ssrc = field(stream, "ssrc")
        if isinstance(ssrc, int) and ssrc > 0 and field(stream, "active", True):
            candidates.append(RTCVideoSource(ssrc, str(field(stream, "type", "unknown")),
                                             int(field(stream, "quality", 100) or 100)))
    if kind is not None:
        candidates = [source for source in candidates if source.kind == kind]
    if candidates:
        return max(candidates, key=lambda source: (source.kind == "screen", source.quality))
    if not streams and kind in (None, "unknown") and isinstance(data.get("video_ssrc"), int) and data["video_ssrc"] > 0:
        return RTCVideoSource(data["video_ssrc"], "unknown")
    return None


class VideoReceiveRequests:
    """Request video forwarding, including on receive-only connections.

    Extension 0.1.1 advertises video support but does not automatically send
    Media Sink Wants when listen() starts. These hooks target that version.
    """

    async def refresh_video_requests(self, *, force=False):
        if not self.is_connected():
            return
        sources = [rtc_video_source(data, kind) for owner, data in self._connection.video_states.items()
                   if owner != self.user.id for kind in ("screen", "video", "unknown")]
        sources = [source for source in sources if source is not None]
        wants = {source.ssrc: 100 for source in sources}
        pixels = {source.ssrc: WIDTH * HEIGHT for source in sources}
        fallback = 0 if wants else 100
        signature = (id(self.ws), tuple(sorted(wants)), fallback)
        if not force and getattr(self, "_clip_wants_signature", None) == signature:
            return
        await self.ws.media_sink_wants(wants, any=fallback, pixel_counts=pixels or None)
        self._local_media_sink_wants = wants
        self._local_media_sink_wants_any = fallback
        self._local_media_sink_wants_pixel_counts = pixels
        self._clip_wants_signature = signature
        log.info("Sent RTC video request: sources=%s fallback=%s", len(wants), fallback)

    async def _connect_rtc_transport(self, **kwargs):
        await super()._connect_rtc_transport(**kwargs)
        await self.refresh_video_requests(force=True)

    async def _voice_websocket_hook(self, ws, message):
        await super()._voice_websocket_hook(ws, message)
        if message["op"] == ws.VIDEO:
            try:
                await self.refresh_video_requests()
            except Exception:
                log.exception("Could not request the video announced by RTC")
            data = message["d"]
            self.client.dispatch("clip_rtc_video_state", self, int(data["user_id"]), data)


class ReceivingVoiceClient(VideoReceiveRequests, VoiceClient):
    enable_debug_stats = True


class ReceivingStreamClient(VideoReceiveRequests, StreamClient):
    pass


@dataclass
class Watching:
    stream: object
    connection: object
    recorder: RollingRecorder
    transport: str = "golive"
    sink: object = None
    ssrc: int | None = None


def select_owner(author_id, owners, requested=None):
    if requested is not None:
        return requested if requested in owners else None
    if author_id in owners:
        return author_id
    if len(owners) == 1:
        return next(iter(owners))
    return None


class DiscordDMClipperClient(discord.Client):
    def __init__(self):
        super().__init__(allowed_mentions=discord.AllowedMentions.none())
        self.active_channel = None
        self.voice = None
        self.joined_by = None
        self.watching: dict[int, Watching] = {}
        self.session_lock = asyncio.Lock()
        self.export_lock = asyncio.Lock()
        self.maintenance_task = None
        self.last_clip_time = -100.0
        self.call_sources: dict[int, RTCVideoSource] = {}
        self.call_video_packets: dict[int, int] = {}
        self.legacy_modes: dict[int, str] = {}
        self.camera_sources: dict[int, RTCVideoSource] = {}
        self.cameras: dict[int, LatestCamera] = {}
        self.voice_buffer: CallVoiceBuffer | None = None
        self.watch_attempts: dict[int, float] = {}
        self.watch_errors: dict[int, str] = {}

    def trusted(self, user_id):
        if self.user and user_id == self.user.id:
            return True
        relationship = self.get_relationship(user_id)
        return relationship is not None and relationship.type == discord.RelationshipType.friend

    async def on_ready(self):
        log.info("Discord DM Clipper v%s: logged in as %s. Waiting for !join in a group DM.", VERSION, self.user)
        if self.maintenance_task is None or self.maintenance_task.done():
            self.maintenance_task = asyncio.create_task(self._maintenance())
        await self._set_project_presence()

    async def on_resumed(self):
        await self._set_project_presence()

    async def _set_project_presence(self):
        await self.change_presence(
            activity=discord.CustomActivity(name="Discord Clipper github.com/martimxd")
        )

    async def _maintenance(self):
        while not self.is_closed():
            try:
                await asyncio.to_thread(prune_temp)
                if self.voice_buffer:
                    self.voice_buffer.prune()
                async with self.session_lock:
                    if self.joined_by and not self.trusted(self.joined_by):
                        await self._leave()
                    elif self.voice and self.voice.is_connected():
                        await self._discover_streams()
                    elif self.active_channel is not None:
                        await self._leave()
            except Exception:
                log.exception("Maintenance failed")
            await asyncio.sleep(5)

    async def _watch(self, stream):
        if (self.active_channel is None or stream.channel_id != self.active_channel.id
                or stream.owner_id == self.user.id or stream.unavailable):
            return
        await self._watch_key(stream.key)

    def _call_voice_states(self):
        if self.active_channel is None:
            return {}
        call = self.active_channel.call
        states = call.voice_states if call else self._connection._voice_states
        return {int(owner): state for owner, state in states.items()
                if state.channel and state.channel.id == self.active_channel.id}

    async def _discover_streams(self):
        """Discover via VOICE_STATE; STREAM_CREATE may only arrive after WATCH."""
        if self.voice is None or not self.voice.is_connected():
            return
        await self.voice.refresh_video_requests()
        for owner, data in list(self.voice._connection.video_states.items()):
            self._apply_call_video_state(self.voice, owner, data)
        keys = {stream.owner_id: stream.key for stream in self.voice.streams if not stream.unavailable}
        for owner, state in self._call_voice_states().items():
            if state.self_stream and owner != self.user.id:
                keys[owner] = discord.StreamKey.from_call(channel_id=self.active_channel.id, owner_id=owner)
        for owner, key in keys.items():
            if owner == self.user.id:
                continue
            try:
                await self._watch_key(key)
            except Exception:
                log.exception("Failed to watch Go Live from %s", owner)

    async def _watch_key(self, key):
        owner = key.owner_id
        existing = self.watching.get(owner)
        if existing and existing.transport == "golive":
            return
        now = time.perf_counter()
        if now - self.watch_attempts.get(owner, -1000) < 15:
            return
        self.watch_attempts[owner] = now
        log.info("Screen share detected: user=%s. Requesting STREAM_WATCH, including uncached streams.", owner)
        connection = None
        recorder = None
        try:
            connection = await self.voice.watch_stream(key, cls=ReceivingStreamClient, timeout=20)
            recorder = RollingRecorder(owner)
            sink = PCMDecodeSink(recorder)
            connection.listen(sink)
            current = self.watching.get(owner)
            if current:
                self._stop_recording(current)
            self.watching[owner] = Watching(connection.stream, connection, recorder, sink=sink)
            self.watch_errors.pop(owner, None)
            log.info("Screen-share connection established: user=%s; waiting for frames.", owner)
        except Exception as exc:
            self.watch_errors[owner] = type(exc).__name__
            if recorder:
                recorder.cleanup()
            if connection:
                with contextlib.suppress(Exception):
                    await connection.disconnect(force=True)
            raise

    def _apply_call_video_state(self, voice, owner, data):
        if voice is not self.voice or self.active_channel is None or owner == self.user.id:
            return
        source = rtc_video_source(data, "screen")
        camera = rtc_video_source(data, "video")
        if self.legacy_modes.get(owner) == "screen":
            source = source or rtc_video_source(data)
            if source and camera and source.ssrc == camera.ssrc:
                camera = None
        elif self.legacy_modes.get(owner) == "camera":
            camera = camera or rtc_video_source(data)
        previous = self.call_sources.get(owner)
        if source is None:
            self.call_sources.pop(owner, None)
            item = self.watching.get(owner)
            if item and item.transport == "call":
                self.watching.pop(owner)
                self._stop_recording(item)
        else:
            self.call_sources[owner] = source
        if previous != source:
            log.info("RTC video state: user=%s source=%s", owner, source)
        previous_camera = self.camera_sources.get(owner)
        if camera is None:
            self.camera_sources.pop(owner, None)
        else:
            self.camera_sources[owner] = camera
        if previous_camera != camera:
            receiver = self.cameras.pop(owner, None)
            if receiver:
                receiver.cleanup()
            log.info("RTC camera state: user=%s source=%s", owner, camera)

    async def on_clip_rtc_video_state(self, voice, owner, data):
        # Go Live connection events also reach this hook. Handle only the main
        # call transport here, which uses a separate SSRC namespace.
        self._apply_call_video_state(voice, owner, data)

    def _attach_call_receiver(self):
        voice = self.voice
        loop = asyncio.get_running_loop()
        conversation = self.voice_buffer

        def receive(packet):
            if packet.media_type == "audio" and conversation is not None:
                conversation.add(packet)
            flags = packet.speaking_flags
            soundshare = flags is not None and flags.soundshare and not flags.voice
            if packet.media_type != "video" and not (packet.media_type == "audio" and soundshare):
                return
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(self._receive_call_packet, voice, packet)

        voice.listen(receive)
        log.info("Call video and conversation receiver enabled.")

    def _receive_call_packet(self, voice, packet):
        if voice is not self.voice or self.active_channel is None:
            return
        owner = packet.user_id
        if owner is None:
            owner = voice._connection.ssrc_user_ids.get(packet.ssrc)
        if owner is None or owner == self.user.id:
            return
        if packet.media_type == "video":
            self.call_video_packets[owner] = self.call_video_packets.get(owner, 0) + 1
            if self.call_video_packets[owner] == 1:
                log.info("First RTC video packet: user=%s codec=%s ssrc=%s", owner, packet.codec, packet.ssrc)
        if packet.user_id is None:
            packet = packet.replace(user_id=owner)
        camera = self.camera_sources.get(owner)
        if camera is None and self.legacy_modes.get(owner) == "camera" and packet.media_type == "video":
            camera = RTCVideoSource(packet.ssrc, "unknown")
            self.camera_sources[owner] = camera
        if packet.media_type == "video" and camera and packet.ssrc == camera.ssrc:
            receiver = self.cameras.get(owner)
            if receiver is None:
                receiver = self.cameras[owner] = LatestCamera()
            receiver.write(packet)
        item = self.watching.get(owner)
        if item and item.transport == "golive":
            return
        source = self.call_sources.get(owner)
        if source is None:
            data = voice._connection.video_states.get(owner, {})
            source = rtc_video_source(data, "screen")
            if self.legacy_modes.get(owner) == "screen":
                source = source or rtc_video_source(data)
        if source is None and self.legacy_modes.get(owner) == "screen" and packet.media_type == "video":
            source = RTCVideoSource(packet.ssrc, "unknown")
        # Legacy clients may use the same video type for a camera or a screen
        # share. Record untyped video only after an explicit !watch command.
        if source is None or (source.kind != "screen" and self.legacy_modes.get(owner) != "screen"):
            return
        if packet.media_type == "video" and packet.ssrc != source.ssrc:
            return
        if item is not None and item.ssrc != source.ssrc:
            self._stop_recording(item)
            self.watching.pop(owner, None)
            item = None
        if item is None:
            if packet.media_type != "video":
                return
            recorder = RollingRecorder(owner)
            sink = PCMDecodeSink(recorder)
            item = Watching(None, voice, recorder, "call", sink, source.ssrc)
            self.watching[owner] = item
            log.info("RTC video buffer started: user=%s ssrc=%s type=%s", owner, source.ssrc, source.kind)
        try:
            item.sink.write(packet)
        except Exception:
            log.exception("Failed to process RTC video/audio from %s", owner)

    @staticmethod
    def _stop_recording(item):
        if item.sink:
            item.sink.cleanup()
        else:
            item.recorder.cleanup()

    async def on_voice_state_update(self, member, before, after):
        if self.active_channel is None or member is None:
            return
        channel_id = self.active_channel.id
        relevant = any(state.channel and state.channel.id == channel_id for state in (before, after))
        if not relevant:
            return
        log.info("Call state: user=%s self_stream=%s self_video=%s present=%s",
                 member.id, after.self_stream, after.self_video,
                 bool(after.channel and after.channel.id == channel_id))
        if after.self_stream and not before.self_stream:
            self.watch_attempts.pop(member.id, None)
        async with self.session_lock:
            if not (after.channel and after.channel.id == channel_id):
                if member.id == self.user.id:
                    await self._leave()
                    return
                self.call_sources.pop(member.id, None)
                self.camera_sources.pop(member.id, None)
                self.legacy_modes.pop(member.id, None)
                camera = self.cameras.pop(member.id, None)
                if camera:
                    camera.cleanup()
                item = self.watching.pop(member.id, None)
                if item:
                    self._stop_recording(item)
                    if item.transport == "golive":
                        with contextlib.suppress(Exception):
                            await item.connection.disconnect(force=True)
            if self.voice and self.voice.is_connected():
                await self._discover_streams()

    async def on_call_create(self, call):
        if self.active_channel and call.channel.id == self.active_channel.id:
            async with self.session_lock:
                await self._discover_streams()

    async def on_call_update(self, before, after):
        await self.on_call_create(after)

    async def on_stream_create(self, stream):
        async with self.session_lock:
            try:
                await self._watch(stream)
            except Exception:
                log.exception("Could not receive the screen share")

    async def on_stream_available(self, stream):
        await self.on_stream_create(stream)

    async def on_stream_delete(self, stream, reason):
        async with self.session_lock:
            item = self.watching.get(stream.owner_id)
            if item and item.transport == "golive" and item.stream.key == stream.key:
                self.watching.pop(stream.owner_id)
                self._stop_recording(item)

    async def _leave(self):
        self.active_channel = None
        self.joined_by = None
        self.call_sources.clear()
        self.call_video_packets.clear()
        self.legacy_modes.clear()
        self.camera_sources.clear()
        for camera in self.cameras.values():
            camera.cleanup()
        self.cameras.clear()
        if self.voice_buffer:
            self.voice_buffer.cleanup()
            self.voice_buffer = None
        self.watch_attempts.clear()
        self.watch_errors.clear()
        items = list(self.watching.values())
        self.watching.clear()
        for item in items:
            self._stop_recording(item)
            if item.transport == "golive":
                with contextlib.suppress(Exception):
                    await item.connection.disconnect(force=True)
        if self.voice:
            with contextlib.suppress(Exception):
                await self.voice.disconnect(force=True)
        self.voice = None

    async def _join(self, message):
        if not self.trusted(message.author.id):
            await message.channel.send("Only a friend of this account can use !join.")
            return
        async with self.session_lock:
            if self.active_channel and self.active_channel.id != message.channel.id:
                await message.channel.send("Already connected to another group. Use !leave in that group first.")
                return
            if self.voice and self.voice.is_connected():
                await message.channel.send("Already connected to this group call.")
                return
            try:
                self.voice = await message.channel.connect(cls=ReceivingVoiceClient, ring=False, timeout=30)
                self.active_channel = message.channel
                self.joined_by = message.author.id
                self.voice_buffer = CallVoiceBuffer(retention=TEMP_RETENTION_SECONDS)
                self._attach_call_receiver()
                await self.change_voice_state(channel=message.channel, self_mute=True, self_deaf=False)
            except Exception:
                await self._leave()
                raise
            await message.channel.send(
                "Joined. Screen-share and conversation buffering is active: !clip saves up to 60 seconds at 720p30 with everyone's voices. "
                "!screenshot captures a screen share; !pic captures a camera; !voice saves up to 60 seconds of conversation. "
                "Temporary buffers expire after 20 minutes; !leave stops recording.\n"
                "https://github.com/martimxd"
            )
            await self._discover_streams()

    async def _clip(self, message, arguments):
        command_time = time.perf_counter()
        created = datetime.now(ZoneInfo(TIMEZONE))
        if self.active_channel is None or message.channel.id != self.active_channel.id:
            await message.channel.send("A friend of this account must send !join first.")
            return
        if arguments and not re.fullmatch(r"(?:<@!?)?\d+(?:>)?", arguments):
            await message.channel.send("Use !clip or !clip @user.")
            return
        requested = int(re.sub(r"\D", "", arguments)) if arguments else None
        owners = set(self.watching)
        owner = select_owner(message.author.id, owners, requested)
        if owner is None:
            text = "No screen-share video has been received yet. Use !status to check detection. For legacy calls, try !watch @user screen."
            if owners:
                text = "Multiple screen shares are available. Choose one with !clip @user."
            if requested is not None:
                text = "No active screen share is being received from that user."
            await message.channel.send(text)
            return
        if self.export_lock.locked() or command_time - self.last_clip_time < 5:
            await message.channel.send("Another clip is being prepared. Wait a few seconds.")
            return
        async with self.export_lock:
            self.last_clip_time = command_time
            item = self.watching.get(owner)
            if item is None:
                return
            snapshot = await asyncio.to_thread(item.recorder.snapshot, command_time)
            try:
                voice_path = None
                conversation = self.voice_buffer
                if conversation is not None:
                    voice_path = snapshot.directory / "conversation.wav"
                    await asyncio.to_thread(conversation.render, voice_path, snapshot.segments[0].start, snapshot.segments[-1].end)
                await message.channel.send("Preparing your clip…")
                filename = f"clip_{created:%Y-%m-%d_%H-%M-%S}_{created.microsecond:06d}.mp4"
                output = CLIPS_DIR / filename
                duration = await asyncio.to_thread(export_clip, snapshot, output, created=created, voice_path=voice_path)
                content = f"Clip · {created:%Y-%m-%d %H:%M:%S %Z} · {duration:.1f} s · screen share by <@{owner}> + call conversation"
                try:
                    await message.channel.send(content, file=discord.File(output, filename=filename))
                except discord.HTTPException as exc:
                    if exc.status != 413 and exc.code != 40005:
                        raise
                    # Some accounts or upload contexts have a lower limit than 20 MB.
                    await asyncio.to_thread(export_clip, snapshot, output, limit=9_500_000, created=created, voice_path=voice_path)
                    await message.channel.send(content, file=discord.File(output, filename=filename))
            finally:
                snapshot.cleanup()

    def _active(self, channel):
        return self.active_channel is not None and self.active_channel.id == channel.id

    @staticmethod
    def _requested_user(arguments):
        if not arguments:
            return None
        if not re.fullmatch(r"(?:<@!?)?\d+(?:>)?", arguments):
            raise RuntimeError("Provide an @user mention or that user's ID.")
        return int(re.sub(r"\D", "", arguments))

    async def _photo(self, message, arguments, *, camera=False):
        if not self._active(message.channel):
            await message.channel.send("A friend of this account must send !join first.")
            return
        requested = self._requested_user(arguments)
        receivers = self.cameras if camera else {owner: item.recorder for owner, item in self.watching.items()}
        owner = select_owner(message.author.id, set(receivers), requested)
        command = "!pic" if camera else "!screenshot"
        if owner is None:
            await message.channel.send(f"No unique source is available for this capture. Use {command} @user and check !status.")
            return
        receiver = receivers[owner]
        if receiver.error:
            raise RuntimeError(receiver.error)
        if receiver.last_video is None or time.perf_counter()-receiver.last_video > 15:
            raise RuntimeError("No recent image has arrived from that source yet.")
        created = datetime.now(ZoneInfo(TIMEZONE))
        kind = "pic" if camera else "screenshot"
        filename = f"{kind}_{created:%Y-%m-%d_%H-%M-%S}_{created.microsecond:06d}.png"
        output = CLIPS_DIR / filename
        await asyncio.to_thread(write_png, receiver.latest, output)
        if output.stat().st_size >= MAX_UPLOAD_BYTES:
            raise RuntimeError("The image exceeds the 20 MB upload limit.")
        label = "Camera" if camera else "Screen share"
        await message.channel.send(f"{label} from <@{owner}> · {created:%Y-%m-%d %H:%M:%S %Z}", file=discord.File(output, filename=filename))

    async def _voice_clip(self, message):
        if not self._active(message.channel) or self.voice_buffer is None:
            await message.channel.send("A friend of this account must send !join first.")
            return
        if self.export_lock.locked():
            await message.channel.send("Another file is being prepared. Wait a few seconds.")
            return
        end = time.perf_counter()
        conversation = self.voice_buffer
        start = max(conversation.started, end-CLIP_SECONDS)
        if end-start < 0.2:
            raise RuntimeError("Conversation buffering has just started. Wait a moment.")
        created = datetime.now(ZoneInfo(TIMEZONE))
        filename = f"voice_{created:%Y-%m-%d_%H-%M-%S}_{created.microsecond:06d}.mp3"
        output = CLIPS_DIR / filename
        async with self.export_lock:
            with tempfile.TemporaryDirectory(prefix="discord-dm-clipper-voice-") as temporary:
                wave_path = Path(temporary) / "conversation.wav"
                duration = await asyncio.to_thread(conversation.render, wave_path, start, end)
                await asyncio.to_thread(_ffmpeg, ["-i", str(wave_path), "-t", f"{duration:.9f}", "-c:a", "libmp3lame", "-b:a", "128k",
                                                "-metadata", f"title=Conversation {created:%Y-%m-%d %H:%M:%S %Z}", str(output)])
                if output.stat().st_size >= MAX_UPLOAD_BYTES:
                    raise RuntimeError("The voice recording exceeds the upload limit.")
                await message.channel.send(f"Conversation · {created:%Y-%m-%d %H:%M:%S %Z} · {duration:.1f} s", file=discord.File(output, filename=filename))

    async def _watch_legacy(self, message, arguments):
        if not self.trusted(message.author.id):
            await message.channel.send("Only a friend of this account can select a legacy source.")
            return
        if not self._active(message.channel):
            raise RuntimeError("Send !join in this group first.")
        parts = arguments.split()
        if not parts or len(parts) > 2:
            raise RuntimeError("Use !watch @user screen or !watch @user camera.")
        owner = self._requested_user(parts[0])
        mode = parts[1].lower() if len(parts) == 2 else "screen"
        if mode not in {"screen", "camera"}:
            raise RuntimeError("The source type must be screen or camera.")
        if owner == self.user.id or owner not in self._call_voice_states():
            raise RuntimeError("That user must be in this call and must be a different account from the selfbot.")
        self.legacy_modes[owner] = mode
        data = self.voice._connection.video_states.get(owner, {})
        self._apply_call_video_state(self.voice, owner, data)
        await self.voice.refresh_video_requests(force=True)
        await message.channel.send(f"RTC source from <@{owner}> selected as {mode}. Buffering starts when video arrives.")

    async def _status(self, message):
        if not self._active(message.channel):
            return
        states = self._call_voice_states()
        announced = [owner for owner, state in states.items() if state.self_stream and owner != self.user.id]
        lines = [f"Discord DM Clipper v{VERSION} · call connected: {bool(self.voice and self.voice.is_connected())}",
                 f"Announced screen shares: {len(announced)}; cached streams: {len(self.voice.streams) if self.voice else 0}; screen buffers: {len(self.watching)}; cameras: {len(self.cameras)}.",
                 f"Conversation packets: {self.voice_buffer.total_packets if self.voice_buffer else 0}. Clip output: 720p30, up to 60 seconds and 20 MB."]
        for owner, state in states.items():
            if owner == self.user.id:
                continue
            lines.append(f"<@{owner}>: self_stream={state.self_stream}, self_video={state.self_video}, RTC video received={self.call_video_packets.get(owner, 0)}; Go Live error={self.watch_errors.get(owner, 'none')}.")
        for owner, item in self.watching.items():
            recorder = item.recorder
            state = recorder.error or ("receiving video" if recorder.latest is not None else "waiting for video/keyframe")
            lines.append(f"Screen <@{owner}> ({item.transport}): {state}; packets={recorder.video_packets}; decode errors={recorder.decode_errors}; dropped={recorder.dropped}.")
            if item.transport == "golive":
                state = item.connection._connection
                session = state.dave_session
                stats = item.connection.video_receive_stats
                lines.append(f"Go Live <@{owner}>: codec={item.connection.negotiated_video_codec}; DAVE ready={bool(session and session.ready)}; frames={stats.get('video_frames_completed', 0)}; awaiting keys={len(item.connection._pending_dave_video_frames)}; decrypt failures={stats.get('video_frame_decrypt_failures', 0)}.")
        for owner, receiver in self.cameras.items():
            state = receiver.error or ("image available" if receiver.latest is not None else "waiting for keyframe")
            lines.append(f"Camera <@{owner}>: {state}; packets={receiver.video_packets}.")
        if self.voice:
            stats = self.voice.video_receive_stats
            lines.append(f"RTC diagnostics: codec={self.voice.negotiated_video_codec}; stats={str(stats)[:350]}.")
        if not self.watching:
            lines.append("For RTC video without a screen-share type, use !watch @user screen. For an untyped camera, use !watch @user camera.")
        await message.channel.send("\n".join(lines)[:1950])

    async def on_message(self, message):
        # Always ignore servers and one-to-one DMs.
        if message.guild is not None or not isinstance(message.channel, discord.GroupChannel):
            return
        if message.author.bot:
            return
        parts = message.content.strip().split(maxsplit=1)
        if not parts:
            return
        command, arguments = parts[0].lower(), parts[1].strip() if len(parts) > 1 else ""
        if command not in {"!join", "!leave", "!clip", "!status", "!screenshot", "!pic", "!voice", "!watch"}:
            return
        try:
            if command == "!join":
                await self._join(message)
            elif command == "!clip":
                await self._clip(message, arguments)
            elif command in {"!screenshot", "!pic"}:
                await self._photo(message, arguments, camera=command == "!pic")
            elif command == "!voice":
                await self._voice_clip(message)
            elif command == "!watch":
                await self._watch_legacy(message, arguments)
            elif command == "!leave":
                if self.trusted(message.author.id) and self.active_channel and self.active_channel.id == message.channel.id:
                    async with self.session_lock:
                        await self._leave()
                    await message.channel.send("Left the call and stopped recording. Temporary buffers expire after 20 minutes.")
            elif command == "!status":
                await self._status(message)
        except Exception as exc:
            log.exception("Command error: %s", command)
            # Do not expose tokens, RTC endpoints, or library exception messages.
            if isinstance(exc, RuntimeError) and not str(exc).startswith("FFmpeg:"):
                text = str(exc)
            else:
                text = f"{command} failed ({type(exc).__name__}). Check the terminal."
            with contextlib.suppress(discord.HTTPException):
                await message.channel.send(text[:1500])

    async def close(self):
        if self.maintenance_task:
            self.maintenance_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.maintenance_task
        async with self.session_lock:
            await self._leave()
        await super().close()


def check_environment():
    if shutil.which(FFMPEG) is None:
        raise SystemExit("FFmpeg was not found. Install it and check that 'ffmpeg -version' works.")
    ZoneInfo(TIMEZONE)
    for codec in ("libx264", "aac", "png"):
        av.CodecContext.create(codec, "w")
    for codec in ("h264", "hevc", "vp8", "vp9", "av1"):
        av.CodecContext.create(codec, "r")
    encoders = subprocess.run([FFMPEG, "-hide_banner", "-encoders"], capture_output=True, text=True, timeout=10)
    if any(codec not in encoders.stdout for codec in ("libx264", "libmp3lame")):
        raise SystemExit("This FFmpeg build must include the libx264 and libmp3lame encoders.")
    log.info("Local dependencies are available. Discord: %s; PyAV: %s", discord.__version__, av.__version__)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Check local dependencies without logging in to Discord")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    check_environment()
    if args.check:
        print("Local checks passed; live media reception requires a Discord call.")
        return
    token = os.environ.get("DISCORD_TOKEN", TOKEN).strip()
    if not token or token == "PUT_YOUR_USER_TOKEN_HERE":
        raise SystemExit("Set TOKEN near the top of this file or define DISCORD_TOKEN on your computer.")
    BUFFER_DIR.mkdir(exist_ok=True)
    CLIPS_DIR.mkdir(exist_ok=True)
    prune_temp()
    DiscordDMClipperClient().run(token, log_handler=None)


if __name__ == "__main__":
    main()
