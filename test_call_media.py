"""RTC discovery and image/conversation command regressions, without an account."""
import array
import asyncio
from fractions import Fraction
import json
import math
from pathlib import Path
import struct
import subprocess
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
import wave

import av
import discord
from discord.ext.native_voice import MediaPacket, MediaSink
import discord_dm_clipper as app
from call_media import CallVoiceBuffer, LatestCamera, write_png
from test_local import packets, record, probe


def packet(*, owner=42, ssrc=11, media="video", payload=b"data", when=100, timestamp=0, flags=None):
    return MediaPacket(media, "H264" if media == "video" else "pcm", payload, 101, False, 0,
                       timestamp, ssrc, owner, b"", received_at=when, speaking_flags=flags)


def pcm(value, samples=960):
    return array.array("h", [value] * (samples*2)).tobytes()


class DummyRecorder(MediaSink):
    def __init__(self, owner):
        super().__init__()
        self.owner = owner
        self.items = []

    def wants_media(self, media_type, codec):
        return True

    def write(self, packet):
        self.items.append(packet)


class DummyCamera:
    def __init__(self):
        self.items = []
        self.closed = False

    def write(self, packet):
        self.items.append(packet)

    def cleanup(self):
        self.closed = True


def client_with_call(states=None, rtc=None):
    client = app.DiscordDMClipperClient()
    client._connection.user = SimpleNamespace(id=1)
    async def send(*args, **kwargs):
        if kwargs.get("file"):
            kwargs["file"].close()
    channel = SimpleNamespace(id=100, call=SimpleNamespace(voice_states=states or {}), send=AsyncMock(side_effect=send))
    client.active_channel = channel
    client.voice = SimpleNamespace(_connection=SimpleNamespace(video_states=rtc or {}, ssrc_user_ids={}),
                                   refresh_video_requests=AsyncMock(), is_connected=lambda: True,
                                   streams=[], disconnect=AsyncMock())
    return client, channel


class MediaTest(unittest.TestCase):
    def test_selects_screen_and_camera_separately(self):
        data = {"streams": [
            {"type": "screen", "ssrc": 11, "quality": 100, "active": True},
            {"type": "screen", "ssrc": 12, "quality": 50, "active": True},
            {"type": "video", "ssrc": 22, "quality": 100, "active": True},
        ]}
        self.assertEqual(app.rtc_video_source(data, "screen").ssrc, 11)
        self.assertEqual(app.rtc_video_source(data, "video").ssrc, 22)
        self.assertEqual(app.rtc_video_source(data).ssrc, 11)
        self.assertIsNone(app.rtc_video_source({"streams": [{"ssrc": 11, "active": False}]}))

    def test_camera_does_not_replace_screen(self):
        data = {"streams": [{"type": "screen", "ssrc": 11}, {"type": "video", "ssrc": 22}]}
        client, _ = client_with_call(rtc={42: data})
        client._apply_call_video_state(client.voice, 42, data)
        with patch.object(app, "RollingRecorder", DummyRecorder), patch.object(app, "LatestCamera", DummyCamera):
            client._receive_call_packet(client.voice, packet(ssrc=22))
            self.assertNotIn(42, client.watching)
            self.assertEqual(len(client.cameras[42].items), 1)
            client._receive_call_packet(client.voice, packet(ssrc=11))
            screen = client.watching[42]
            self.assertEqual([p.ssrc for p in screen.recorder.items], [11])
            client._receive_call_packet(client.voice, packet(ssrc=12))
            self.assertEqual([p.ssrc for p in screen.recorder.items], [11])
            client._stop_recording(screen)
        client.cameras[42].cleanup()

    def test_camera_remains_available_during_golive(self):
        data = {"streams": [{"type": "video", "ssrc": 22}]}
        client, _ = client_with_call(rtc={42: data})
        client._apply_call_video_state(client.voice, 42, data)
        client.watching[42] = SimpleNamespace(transport="golive")
        with patch.object(app, "LatestCamera", DummyCamera):
            client._receive_call_packet(client.voice, packet(ssrc=22))
        self.assertEqual(len(client.cameras[42].items), 1)

    def test_voice_different_rtp_origins_and_silence(self):
        ring = CallVoiceBuffer(started=100)
        ring.add(packet(media="audio", ssrc=1, payload=pcm(1000), when=100, timestamp=123000))
        ring.add(packet(media="audio", ssrc=2, payload=pcm(2000), when=100, timestamp=4000000000))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/"voice.wav"
            duration = ring.render(path, 100, 100.04)
            with wave.open(str(path)) as recording:
                self.assertEqual(recording.getnframes(), 1920)
                values = array.array("h", recording.readframes(1920))
            self.assertAlmostEqual(duration, 0.04)
            self.assertEqual(values[0], 3000)
            self.assertEqual(values[959*2], 3000)
            self.assertEqual(values[1500*2], 0)

    def test_rtp_wrap_and_exclude_application_audio(self):
        ring = CallVoiceBuffer(started=100)
        ring.add(packet(media="audio", ssrc=1, payload=pcm(1000), when=100, timestamp=2**32-960))
        ring.add(packet(media="audio", ssrc=1, payload=pcm(2000), when=100.02, timestamp=0))
        ring.add(packet(media="audio", ssrc=2, payload=pcm(9000), when=100.02,
                        flags=discord.SpeakingFlags(soundshare=True)))
        self.assertEqual(ring.total_packets, 2)
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"voice.wav"
            ring.render(path, 100, 100.04)
            with wave.open(str(path)) as recording:
                values=array.array("h",recording.readframes(1920))
            self.assertEqual(values[100*2],1000)
            self.assertEqual(values[1000*2],2000)
        ring.prune(now=1400)
        self.assertEqual(len(ring.packets),0)

    def test_png_encoder(self):
        frame = av.VideoFrame(1280,720,"yuv420p")
        for plane in frame.planes:
            plane.update(bytes([128])*plane.buffer_size)
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"photo.png"
            write_png(frame,path)
            raw=path.read_bytes()
            self.assertEqual(raw[:8],b"\x89PNG\r\n\x1a\n")
            self.assertEqual(struct.unpack(">II",raw[16:24]),(1280,720))

    def test_camera_decodes_real_video_packets(self):
        receiver=LatestCamera()
        try:
            for encoded in packets(.5,fps=30):
                receiver.write(encoded)
            deadline=time.perf_counter()+2
            while receiver.latest is None and receiver.error is None and time.perf_counter()<deadline:
                time.sleep(.01)
            self.assertIsNone(receiver.error)
            self.assertIsNotNone(receiver.latest)
            self.assertEqual((receiver.latest.width,receiver.latest.height),(320,180))
        finally:
            receiver.cleanup()
            receiver.thread.join(timeout=2)

    def test_clip_combines_stream_and_conversation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            recorder=record(3,root/"buffer",fps=30)
            snapshot=recorder.snapshot(103)
            voice=CallVoiceBuffer(started=100)
            for i in range(150):
                data=array.array("h",(int(7000*math.sin(2*math.pi*220*(i*960+j)/48000))
                                      for j in range(960) for _ in range(2))).tobytes()
                voice.add(packet(media="audio",ssrc=2,payload=data,when=100+i*.02,timestamp=i*960))
            try:
                wav=snapshot.directory/"voice.wav"
                voice.render(wav,snapshot.segments[0].start,snapshot.segments[-1].end)
                output=root/"clip.mp4"
                app.export_clip(snapshot,output,voice_path=wav)
                info=probe(output)
                self.assertAlmostEqual(float(info["format"]["duration"]),3,delta=.1)
                raw=subprocess.check_output(["ffmpeg","-v","error","-i",str(output),"-t","1","-vn","-ac","1","-f","s16le","pipe:1"])
                values=array.array("h",raw)
                for frequency in (220,440):
                    # Both conversation (220 Hz) and application audio (440 Hz) must be present.
                    correlation=abs(sum(v*math.sin(2*math.pi*frequency*i/48000) for i,v in enumerate(values)))/len(values)
                    self.assertGreater(correlation,100)
            finally:
                snapshot.cleanup()
                recorder.cleanup()


class AsyncMediaTest(unittest.IsolatedAsyncioTestCase):
    async def test_golive_discovery_when_cache_empty(self):
        state=SimpleNamespace(channel=SimpleNamespace(id=100),self_stream=True,self_video=False)
        client,_=client_with_call(states={42:state})
        stream=SimpleNamespace(key=discord.StreamKey.from_call(channel_id=100,owner_id=42))
        connection=SimpleNamespace(stream=stream,listen=lambda sink:None,disconnect=AsyncMock())
        client.voice.watch_stream=AsyncMock(return_value=connection)
        with patch.object(app,"RollingRecorder",DummyRecorder):
            await client._discover_streams()
            self.assertIn(42,client.watching)
            key=client.voice.watch_stream.await_args.args[0]
            self.assertEqual(str(key),"call:100:42")
            # Rediscovering a screen share must not open another connection.
            await client._discover_streams()
            self.assertEqual(client.voice.watch_stream.await_count,1)
            await client._leave()

    async def test_subscription_requests_both_video_types(self):
        class FakeBase:
            async def _voice_websocket_hook(self,ws,message):
                pass
        class Receiver(app.VideoReceiveRequests,FakeBase):
            def is_connected(self):return True
        receiver=Receiver()
        receiver.user=SimpleNamespace(id=1)
        receiver.ws=SimpleNamespace(media_sink_wants=AsyncMock(),VIDEO=12)
        receiver._connection=SimpleNamespace(video_states={42:{"streams":[
            {"type":"screen","ssrc":11,"quality":100},
            {"type":"screen","ssrc":12,"quality":50},
            {"type":"video","ssrc":22,"quality":100}]}})
        await receiver.refresh_video_requests()
        wants=receiver.ws.media_sink_wants.await_args
        self.assertEqual(wants.args[0],{11:100,22:100})
        self.assertEqual(wants.kwargs["pixel_counts"],{11:921600,22:921600})
        await receiver.refresh_video_requests()
        self.assertEqual(receiver.ws.media_sink_wants.await_count,1)

    async def test_voice_before_sixty_seconds(self):
        client,channel=client_with_call()
        started=time.perf_counter()-.8
        client.voice_buffer=CallVoiceBuffer(started=started)
        client.voice_buffer.add(packet(media="audio",payload=pcm(3000),when=started+.1))
        with tempfile.TemporaryDirectory() as tmp, patch.object(app,"CLIPS_DIR",Path(tmp)):
            message=SimpleNamespace(channel=channel)
            await client._voice_clip(message)
            output=next(Path(tmp).glob("voice_*.mp3"))
            duration=float(probe(output)["format"]["duration"])
            self.assertLess(duration,1.2)
            self.assertGreater(duration,.7)
            channel.send.assert_awaited_once()
        client.voice_buffer.cleanup()

    async def test_screenshot_and_camera_target(self):
        client,channel=client_with_call()
        frame=av.VideoFrame(1280,720,"yuv420p")
        for plane in frame.planes:plane.update(bytes([128])*plane.buffer_size)
        receiver=SimpleNamespace(latest=frame,last_video=time.perf_counter(),error=None)
        client.cameras[42]=receiver
        client.watching[42]=SimpleNamespace(recorder=receiver)
        message=SimpleNamespace(channel=channel,author=SimpleNamespace(id=42))
        with tempfile.TemporaryDirectory() as tmp, patch.object(app,"CLIPS_DIR",Path(tmp)):
            await client._photo(message,"",camera=True)
            await client._photo(message,"<@42>",camera=False)
            self.assertEqual(len(list(Path(tmp).glob("pic_*.png"))),1)
            self.assertEqual(len(list(Path(tmp).glob("screenshot_*.png"))),1)
            self.assertEqual(channel.send.await_count,2)


if __name__=="__main__":
    unittest.main(verbosity=2)
