"""Regression tests for the davey 0.2 process_welcome/prepare_transition API."""
import struct
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from discord.gateway import DiscordVoiceWebSocket as Socket
from discord.voice_state import VoiceConnectionState as State
from discord.ext.native_voice import VoiceClient as Native
from dave_compat import install_dave_compat

install_dave_compat()


class Session:
    def __init__(self):
        self.ready=False
        self.can_encrypt=False
        self.group=False
        self.events=[]
    def process_welcome(self,body):
        self.events.append(('welcome',body))
        self.group=True  # davey 0.2 does not activate keys here yet
    def process_commit(self,body):
        self.events.append(('commit',body))
        return True
    def prepare_transition(self,transition,version):
        self.events.append(('prepare',transition,version))
        self.ready=True
        if transition==0:self.can_encrypt=True
    def execute_transition(self,transition):
        self.events.append(('execute',transition))
        self.can_encrypt=True
    def set_external_sender(self,body):self.events.append(('sender',body))


class FakeSocket(Socket):
    def __init__(self,session):
        self.seq_ack=-1
        self._connection=SimpleNamespace(dave_session=session,dave_protocol_version=1,
            dave_pending_transitions={},dave_downgraded=False,_recover_from_invalid_commit=AsyncMock())
        self.send_transition_ready=AsyncMock(side_effect=self.assert_ready)
    async def assert_ready(self,transition):
        if not self._connection.dave_session.ready:
            raise AssertionError('Readiness was acknowledged before preparing the keys')


class DAVECompatibilityTest(unittest.IsolatedAsyncioTestCase):
    async def test_welcome_zero_activates_receive_and_send(self):
        session=Session()
        socket=FakeSocket(session)
        await socket.received_binary_message(struct.pack('>HBH',2,30,0)+b'welcome')
        self.assertTrue(session.ready)
        self.assertTrue(session.can_encrypt)
        self.assertEqual(session.events,[('welcome',b'welcome'),('prepare',0,1)])
        socket.send_transition_ready.assert_not_awaited()

    async def test_receive_ready_before_encrypt_transition(self):
        session=Session()
        socket=FakeSocket(session)
        state=socket._connection
        await socket.received_binary_message(struct.pack('>HBH',3,30,7)+b'welcome')
        self.assertTrue(session.ready)
        self.assertFalse(State.can_encrypt.fget(state))
        self.assertTrue(Native._can_decrypt_dave(SimpleNamespace(_connection=state),42))
        socket.send_transition_ready.assert_awaited_once_with(7)
        await State._execute_transition(state,7)
        self.assertTrue(State.can_encrypt.fget(state))
        self.assertNotIn(7,state.dave_pending_transitions)
        self.assertEqual(session.events[-1],('execute',7))

    async def test_prepare_json_prepares_before_ack(self):
        session=Session()
        socket=FakeSocket(session)
        await socket.received_message({'op':21,'d':{'transition_id':9,'protocol_version':1}})
        self.assertEqual(session.events,[('prepare',9,1)])
        socket.send_transition_ready.assert_awaited_once_with(9)

    async def test_early_external_sender_is_replayed(self):
        socket=FakeSocket(None)
        await socket.received_binary_message(struct.pack('>HB',5,25)+b'external-sender')
        session=Session()
        socket._connection.dave_session=session
        await socket.received_message({'op':99,'d':{}})
        self.assertEqual(session.events,[('sender',b'external-sender')])

    async def test_invalid_welcome_requests_safe_recovery(self):
        session=Session()
        def invalid(body):raise ValueError('invalid test welcome')
        session.process_welcome=invalid
        socket=FakeSocket(session)
        await socket.received_binary_message(struct.pack('>HBH',1,30,8)+b'bad')
        socket._connection._recover_from_invalid_commit.assert_awaited_once_with(8)

    async def test_install_is_idempotent(self):
        handler=Socket.received_binary_message
        self.assertTrue(install_dave_compat())
        self.assertIs(Socket.received_binary_message,handler)
