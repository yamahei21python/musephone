#!/usr/bin/env python3
"""WebSocket フレーミング純関数 (RFC6455 client, stdlib のみ)。

gemini_live.RealLiveClient のフレーム解析/生成を抽出。
"""
import struct

# WebSocket フレーミング定数 (RFC6455)
WS_FIN_FLAG = 0x80
WS_MASK_FLAG = 0x80
WS_OPCODE_MASK = 0x0F
WS_LEN_MASK = 0x7F
WS_LEN_EXT16 = 126
WS_LEN_EXT64 = 127
WS_LEN_EXT16_MAX = 1 << 16  # 16bit拡張長で表せる上限
WS_MAX_FRAME_BYTES = 16 * 1024 * 1024  # フレーム長上限 (16MiB)


def try_take_frame(buf):
    """buf 先頭の1フレームを解析する。

    フレーム全体が揃っていなければ None を返す (buf は消費しない)。
    揃っていれば ((fin, opcode, data), rest) を返す。
    """
    if len(buf) < 2:
        return None
    b0, b1 = buf[0], buf[1]
    fin = bool(b0 & WS_FIN_FLAG)
    opcode = b0 & WS_OPCODE_MASK
    masked = bool(b1 & WS_MASK_FLAG)
    n = b1 & WS_LEN_MASK
    pos = 2
    if n == WS_LEN_EXT16:
        if len(buf) < pos + 2:
            return None
        n = struct.unpack(">H", buf[pos:pos + 2])[0]
        pos += 2
    elif n == WS_LEN_EXT64:
        if len(buf) < pos + 8:
            return None
        n = struct.unpack(">Q", buf[pos:pos + 8])[0]
        pos += 8
    if n > WS_MAX_FRAME_BYTES:
        raise ValueError(f"frame too large: {n} > {WS_MAX_FRAME_BYTES}")
    mask = None
    if masked:
        if len(buf) < pos + 4:
            return None
        mask = buf[pos:pos + 4]
        pos += 4
    if len(buf) < pos + n:
        return None
    data = buf[pos:pos + n]
    if mask:
        data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
    return (fin, opcode, data), buf[pos + n:]


def encode_frame(opcode, payload, mask):
    """クライアント→サーバのマスク済みフレーム1個を生成する。"""
    header = bytes([WS_FIN_FLAG | opcode])
    n = len(payload)
    if n > WS_MAX_FRAME_BYTES:
        raise ValueError(f"frame too large: {n} > {WS_MAX_FRAME_BYTES}")
    if n < WS_LEN_EXT16:
        header += bytes([WS_MASK_FLAG | n])
    elif n < WS_LEN_EXT16_MAX:
        header += bytes([WS_MASK_FLAG | WS_LEN_EXT16]) + struct.pack(">H", n)
    else:
        header += bytes([WS_MASK_FLAG | WS_LEN_EXT64]) + struct.pack(">Q", n)
    masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    return header + mask + masked
