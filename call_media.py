"""Conversation buffering and the latest camera frame, without external services."""
from __future__ import annotations

from collections import deque
from fractions import Fraction
import logging
from pathlib import Path
import queue
import threading
import time

import av
from discord.ext.native_voice import MediaPacket, MixedWaveSink
from discord.opus import Decoder as OpusDecoder

log = logging.getLogger("discord_dm_clipper.media")
DECODERS = {"H264": "h264", "H265": "hevc", "VP8": "vp8", "VP9": "vp9", "AV1": "av1"}


def write_png(frame, output: Path):
    if frame is None:
        raise RuntimeError("No valid frame has arrived from that source yet.")
    rgb = frame.reformat(format="rgb24")
    rgb.pts = 0
    rgb.time_base = Fraction(1, 1)
    encoder = av.CodecContext.create("png", "w")
    encoder.width, encoder.height = rgb.width, rgb.height
    encoder.pix_fmt = "rgb24"
    encoder.time_base = Fraction(1, 1)
    output.write_bytes(b"".join(bytes(p) for p in [*encoder.encode(rgb), *encoder.encode(None)]))


class LatestCamera:
    """Decode camera video; retain only the latest frame in RAM."""
    def __init__(self):
        self.incoming = queue.Queue(maxsize=64)
        self.stop = threading.Event()
        self.latest = None
        self.last_video = None
        self.error = None
        self.video_packets = 0
        self.decode_errors = 0
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def write(self, packet):
        if self.stop.is_set() or packet.media_type != "video":
            return
        self.video_packets += 1
        try:
            self.incoming.put_nowait(packet)
        except queue.Full:
            pass

    def _run(self):
        decoder = None
        key = None
        try:
            while not self.stop.is_set():
                try:
                    packet = self.incoming.get(timeout=0.1)
                except queue.Empty:
                    continue
                current = (packet.codec.upper(), packet.ssrc)
                if current != key:
                    decoder = av.CodecContext.create(DECODERS[current[0]], "r")
                    key = current
                encoded = av.Packet(packet.payload)
                try:
                    frames = decoder.decode(encoded)
                except av.error.FFmpegError:
                    self.decode_errors += 1
                    continue
                for frame in frames:
                    # Camera snapshots preserve the aspect ratio and stay within 720p.
                    factor = min(1.0, 1280/frame.width, 720/frame.height)
                    width = max(2, int(frame.width * factor) // 2 * 2)
                    height = max(2, int(frame.height * factor) // 2 * 2)
                    self.latest = frame.reformat(width=width, height=height, format="yuv420p")
                    self.last_video = packet.received_at if packet.received_at is not None else time.perf_counter()
        except Exception as exc:
            self.error = f"{type(exc).__name__}: {exc}"
            log.exception("Camera decoding failed")

    def cleanup(self):
        self.stop.set()


class CallVoiceBuffer:
    """Store compressed Opus; normalize each participant's independent RTP clock."""
    def __init__(self, started=None, retention=1200, max_bytes=64*1024*1024):
        self.started = time.perf_counter() if started is None else started
        self.retention = retention
        self.max_bytes = max_bytes
        self.packets = deque()
        self.clocks = {}
        self.bytes = 0
        self.total_packets = 0
        self.lock = threading.Lock()
        self.closed = False

    def add(self, packet):
        if packet.media_type != "audio" or packet.codec not in {"opus", "pcm"}:
            return
        flags = packet.speaking_flags
        if flags is not None and flags.soundshare and not flags.voice:
            return  # application audio is retained in the corresponding screen-share video
        when = packet.received_at if packet.received_at is not None else time.perf_counter()
        with self.lock:
            if self.closed:
                return
            anchor = self.clocks.get(packet.ssrc)
            if anchor is None:
                anchor = self.clocks[packet.ssrc] = (packet.timestamp, when)
            delta = ((packet.timestamp - anchor[0] + 2**31) % 2**32) - 2**31
            mapped = anchor[1] + delta / 48000
            if abs(mapped - when) > 0.5:
                self.clocks[packet.ssrc] = (packet.timestamp, when)
                mapped = when
            # Do not retain encrypted RTP copies or unused extensions.
            stored = packet.replace(received_at=mapped, raw=b"", rtp_packets=(), rtp_extensions=(), extension_payload=b"")
            self.packets.append(stored)
            self.bytes += len(stored.payload)
            self.total_packets += 1
            self._prune(when)

    def _prune(self, now):
        while self.packets and (self.packets[0].received_at < now-self.retention or self.bytes > self.max_bytes):
            self.bytes -= len(self.packets.popleft().payload)

    def prune(self, now=None):
        with self.lock:
            self._prune(time.perf_counter() if now is None else now)

    def render(self, output: Path, start: float, end: float):
        if end <= start:
            raise RuntimeError("Not enough call time is available to save yet.")
        with self.lock:
            packets = [p for p in self.packets if start-0.1 <= p.received_at < end]
        # Participants have independent RTP clock origins. After decoding,
        # place all PCM samples on a shared timeline.
        sink = MixedWaveSink(str(output))
        total_samples = max(1, round((end-start)*48000))
        anchor = MediaPacket("audio", "pcm", bytes(4), 0, False, 0, 0, 0, 0, b"")
        sink.write(anchor)
        decoders = {}
        try:
            for packet in sorted(packets, key=lambda p: p.received_at):
                if packet.codec == "pcm":
                    pcm = packet.payload
                else:
                    decoder = decoders.get(packet.ssrc)
                    if decoder is None:
                        decoder = decoders[packet.ssrc] = OpusDecoder()
                    try:
                        pcm = decoder.decode(packet.payload, fec=False)
                    except Exception:
                        log.warning("Skipped an invalid voice packet: user=%s", packet.user_id)
                        continue
                offset = round((packet.received_at-start)*48000)
                left = max(0, -offset)
                right = min(len(pcm)//4, total_samples-offset)
                if right <= left:
                    continue
                normalised = packet.replace(codec="pcm", payload=pcm[left*4:right*4], timestamp=max(0, offset))
                sink.write(normalised)
            # Include silent intervals and preserve the exact requested duration.
            sink.write(anchor.replace(timestamp=total_samples-1))
        finally:
            sink.cleanup()
        return total_samples/48000

    def cleanup(self):
        with self.lock:
            self.closed = True
            self.packets.clear()
            self.clocks.clear()
            self.bytes = 0
