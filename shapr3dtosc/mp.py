"""Minimal MessagePack decoder (no dependencies) for .shapr research."""
import struct


class Ext:
    def __init__(self, code, data):
        self.code, self.data = code, data

    def __repr__(self):
        return f"Ext({self.code},{self.data.hex()})"


class Reader:
    def __init__(self, b, pos=0):
        self.b, self.p = b, pos

    def take(self, n):
        v = self.b[self.p:self.p + n]
        if len(v) != n:
            raise ValueError("truncated")
        self.p += n
        return v

    def u(self, fmt):
        n = struct.calcsize(fmt)
        return struct.unpack(">" + fmt, self.take(n))[0]

    def read(self):
        t = self.take(1)[0]
        if t <= 0x7F:
            return t
        if 0x80 <= t <= 0x8F:
            return self._map(t & 0x0F)
        if 0x90 <= t <= 0x9F:
            return [self.read() for _ in range(t & 0x0F)]
        if 0xA0 <= t <= 0xBF:
            return self._str(t & 0x1F)
        if t >= 0xE0:
            return t - 0x100
        if t == 0xC0:
            return None
        if t == 0xC2:
            return False
        if t == 0xC3:
            return True
        if t in (0xC4, 0xC5, 0xC6):
            return bytes(self.take(self.u("BHI"[t - 0xC4])))
        if t in (0xC7, 0xC8, 0xC9):
            n = self.u("BHI"[t - 0xC7])
            code = self.u("b")
            return Ext(code, bytes(self.take(n)))
        if t == 0xCA:
            return self.u("f")
        if t == 0xCB:
            return self.u("d")
        if 0xCC <= t <= 0xCF:
            return self.u("BHIQ"[t - 0xCC])
        if 0xD0 <= t <= 0xD3:
            return self.u("bhiq"[t - 0xD0])
        if 0xD4 <= t <= 0xD8:
            n = [1, 2, 4, 8, 16][t - 0xD4]
            code = self.u("b")
            return Ext(code, bytes(self.take(n)))
        if t in (0xD9, 0xDA, 0xDB):
            return self._str(self.u("BHI"[t - 0xD9]))
        if t in (0xDC, 0xDD):
            return [self.read() for _ in range(self.u("HI"[t - 0xDC]))]
        if t in (0xDE, 0xDF):
            return self._map(self.u("HI"[t - 0xDE]))
        raise ValueError(f"bad tag {t:#x} at {self.p-1}")

    def _str(self, n):
        raw = bytes(self.take(n))
        try:
            return raw.decode()
        except UnicodeDecodeError:
            return raw

    def _map(self, n):
        out = {}
        for _ in range(n):
            k = self.read()
            if isinstance(k, (list, dict)):
                k = repr(k)
            out[k] = self.read()
        return out


def unpack(b):
    r = Reader(b)
    v = r.read()
    if r.p != len(b):
        raise ValueError(f"trailing {len(b)-r.p} bytes")
    return v


def unpack_all(b):
    r = Reader(b)
    out = []
    while r.p < len(b):
        out.append(r.read())
    return out
