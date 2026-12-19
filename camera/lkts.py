"""Frame metadata the camera driver embeds in each access unit.

A user_data_unregistered SEI whose payload is this UUID followed by a LiveKit packet trailer
(LKTS): TLVs for the capture timestamp and frame id, every byte XOR-ed with 0xFF, then the
trailer length (also XOR-ed) and the "LKTS" magic. The Go SDK reader's PacketTrailer option
parses this SEI, removes it from the bitstream and appends the trailer to the RTP payload.
"""

import struct

SEI_UUID = bytes.fromhex("3fa85f6457174562b3fc2c963f66afa6")
PACKET_TRAILER_MAGIC = b"LKTS"
TAG_USER_TIMESTAMP = 0x01
TAG_FRAME_ID = 0x02


def append_packet_trailer(timestamp_us: int, frame_id: int = 0) -> bytes:
    """The LKTS trailer for a capture timestamp (microseconds) and frame id; zero fields are omitted."""
    trailer = bytearray()
    if timestamp_us:
        trailer += bytes([TAG_USER_TIMESTAMP ^ 0xFF, 8 ^ 0xFF])
        trailer += bytes(b ^ 0xFF for b in struct.pack(">Q", timestamp_us))
    if frame_id:
        trailer += bytes([TAG_FRAME_ID ^ 0xFF, 4 ^ 0xFF])
        trailer += bytes(b ^ 0xFF for b in struct.pack(">I", frame_id))
    if not trailer:
        return b""
    trailer.append((len(trailer) + 1 + len(PACKET_TRAILER_MAGIC)) ^ 0xFF)
    return bytes(trailer + PACKET_TRAILER_MAGIC)
