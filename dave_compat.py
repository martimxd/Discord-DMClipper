"""Adapt the pinned SDK to the davey 0.2 transition API.

Since 0.2, process_welcome/process_commit no longer activate keys. The API
requires prepare_transition and execute_transition, while SDK 2.2 alpha uses
the previous behavior. This adapter leaves MLS processing to the library.
"""
from collections import deque
import logging
import struct

log = logging.getLogger("discord_dm_clipper.dave")


def install_dave_compat():
    import davey
    from discord.gateway import DiscordVoiceWebSocket as Socket
    from discord.voice_state import VoiceConnectionState as State
    from discord.ext.native_voice import VoiceClient as Native

    if not hasattr(davey.DaveSession, "prepare_transition"):
        return False
    if getattr(Socket, "_dm_clipper_dave_v2", False):
        return True
    original_binary = Socket.received_binary_message
    original_text = Socket.received_message
    original_execute = State._execute_transition

    async def binary(socket, message):
        state = socket._connection
        if len(message) < 3:
            return await original_binary(socket, message)
        opcode = message[2]
        if state.dave_session is None:
            if opcode in (25, 27, 29, 30):
                queue = getattr(socket, "_dm_clipper_early_mls", None)
                if queue is None:
                    queue = socket._dm_clipper_early_mls = deque(maxlen=32)
                queue.append(bytes(message))
            return await original_binary(socket, message)
        if opcode not in (socket.MLS_ANNOUNCE_COMMIT_TRANSITION, socket.MLS_WELCOME):
            return await original_binary(socket, message)
        if len(message) < 5:
            return await original_binary(socket, message)
        socket.seq_ack = struct.unpack_from('>H', message, 0)[0]
        transition = struct.unpack_from('>H', message, 3)[0]
        session = state.dave_session
        try:
            if opcode == socket.MLS_WELCOME:
                session.process_welcome(message[5:])
                prepare = True
            else:
                prepare = session.process_commit(message[5:])
            if prepare:
                session.prepare_transition(transition, state.dave_protocol_version)
            if transition != 0:
                state.dave_pending_transitions[transition] = state.dave_protocol_version
                await socket.send_transition_ready(transition)
            log.info("DAVE keys prepared: transition=%s receive_ready=%s", transition, session.ready)
        except Exception as error:
            # Log only the error type; never log MLS messages or keys.
            log.warning("DAVE preparation failed: %s", type(error).__name__)
            await state._recover_from_invalid_commit(transition)

    async def text(socket, message):
        state = socket._connection
        if message['op'] == socket.DAVE_PREPARE_TRANSITION and state.dave_session is not None:
            data = message['d']
            state.dave_session.prepare_transition(data['transition_id'], data['protocol_version'])
        await original_text(socket, message)
        queue = getattr(socket, "_dm_clipper_early_mls", None)
        if state.dave_session is not None and queue:
            while queue:
                queued = queue.popleft()
                ack = socket.seq_ack
                await binary(socket, queued)
                if ack >= 0:
                    socket.seq_ack = ack

    async def execute(state, transition):
        if transition in state.dave_pending_transitions and state.dave_session is not None:
            state.dave_session.execute_transition(transition)
        await original_execute(state, transition)

    def can_encrypt(state):
        session = state.dave_session
        return state.dave_protocol_version != 0 and session is not None and bool(session.can_encrypt)

    def can_decrypt(native, user_id):
        session = native._connection.dave_session
        # Receiving may be ready before the outgoing key transition executes.
        # Decryption does not depend on outgoing encryption readiness.
        return bool(session and session.ready)

    Socket.received_binary_message = binary
    Socket.received_message = text
    State._execute_transition = execute
    State.can_encrypt = property(can_encrypt)
    Native._can_decrypt_dave = can_decrypt
    Socket._dm_clipper_dave_v2 = True
    return True
