"""Feed the pinned OnTapo G.711 demuxer bounded groups of aligned TS packets."""

from ontapo.tsdemux import extract_g711_audio

PACKET = 188


class PrivateAudio:
    def __init__(self):
        self.tail = b""
        self.pat = b""
        self.pmt = b""
        self.pmt_id = None

    def feed(self, data):
        data = self.tail + data
        if data and data[0] != 0x47:
            offset = data.find(b"\x47")
            data = data[offset:] if offset >= 0 else b""
        stop = len(data) // PACKET * PACKET
        packets, self.tail = data[:stop], data[stop:]
        if not (self.pat and self.pmt):
            for offset in range(0, stop, PACKET):
                packet = packets[offset : offset + PACKET]
                if packet[0] != 0x47 or not packet[1] & 0x40:
                    continue
                pid = ((packet[1] & 31) << 8) | packet[2]
                if pid == 0:
                    pmt_id = program_map_pid(packet)
                    if pmt_id is not None:
                        self.pat, self.pmt_id = packet, pmt_id
                elif self.pat and pid == self.pmt_id:
                    self.pmt = packet
                    break
        if self.pat and self.pmt and packets:
            return extract_g711_audio(self.pat + self.pmt + packets)
        return b"", "", 0


def program_map_pid(packet):
    control = (packet[3] >> 4) & 3
    if control not in (1, 3):
        return None
    payload = 4 if control == 1 else 5 + packet[4]
    if payload >= PACKET:
        return None
    table = payload + 1 + packet[payload]
    if table + 8 >= PACKET or packet[table] != 0:
        return None
    size = ((packet[table + 1] & 15) << 8) | packet[table + 2]
    for entry in range(table + 8, min(PACKET - 3, table + size - 4), 4):
        if packet[entry] or packet[entry + 1]:
            return ((packet[entry + 2] & 31) << 8) | packet[entry + 3]
    return None
