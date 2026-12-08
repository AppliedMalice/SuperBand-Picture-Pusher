"""
BG02 "0x27" baji protocol (the variant THIS badge firmware actually speaks),
reverse-engineered from the app's qm2.t()/a()/p() builders (authoritative).

Channel: write 7E400002, notify 7E400003.

Packet framing (CONFIRMED against qm2.t and the known-good q52 packets):
    CD | (5+payloadLen):2BE | funcType(1) | 0x01(version) | subCmd(1) | payloadLen:2BE | payload
Response marker is 0xDC.

Known funcTypes seen in the app:
    18 (0x12) sysinfo/settings, 21 (0x15), 26 (0x1A), 31 (0x1F), 32 (0x20),
    38 (0x26), 39 (0x27) = camera live-preview (q52/m62).
Image/video upload funcType/subCmd still TBD -> probe.
"""
WRITE_UUID = "7e400002-b5a3-f393-e0a9-e50e24dcca9d"
NOTIFY_UUID = "7e400003-b5a3-f393-e0a9-e50e24dcca9d"
MARKER = 0xCD
RESP_MARKER = 0xDC
VERSION = 0x01


def build(func_type, sub_cmd, payload=b""):
    payload = bytes(payload)
    plen = len(payload)
    return (bytes([MARKER]) + (5 + plen).to_bytes(2, "big")
            + bytes([func_type & 0xFF, VERSION, sub_cmd & 0xFF])
            + plen.to_bytes(2, "big") + payload)


# q52 known-good camera-preview packets (ground truth)
PREVIEW_START = bytes([0xCD, 0, 5, 39, 1, 0, 0, 0, 0])       # funcType 39, subCmd 0
def preview_end_response(status=0):
    return bytes([0xCD, 0, 6, 39, 1, 1, 0, 1, status & 0xFF])
# preview image frame uses its own magic framing (NOT the CD packet):
PV_FRAME_HEAD = bytes([0xAA, 0xBB, 0xCC, 0xDD, 0xEE, 0xFF])
PV_FRAME_TAIL = bytes([0xFF, 0xEE, 0xDD, 0xCC, 0xBB, 0xAA])
def preview_frame(jpeg):
    return PV_FRAME_HEAD + len(jpeg).to_bytes(4, "big") + jpeg + PV_FRAME_TAIL


# ---- theme / dial OTA (funcType 31 = 0x1F), from gh3 "WatchTheme3Tools" ----
FT_THEME = 31          # 0x1F
THEME_DATA = 1         # qm2.e : index(2) + chunk + sum4
THEME_START = 2        # qm2.g : dialId(4)+[ver,flags]+[r,g,b]+size(4)+[bgStyle,timeStyle]+mixCfg+[bgColorStyle]
THEME_COMPLETE = 3     # qm2.f : sum4 of whole blob
FT_THEME_STATUS = 32   # 0x20 ; subCmd 1 = read status (qm2.h = u(1) = p(32,1))

CHUNK = 5000


def _sum4(data):
    return (sum(b for b in data) & 0xFFFFFFFF).to_bytes(4, "big")


def theme_header(components):
    """components: ordered list of (present_bool, bytes) for
    preview, thumbnail, customBg, dialFile, defaultBg.
    Returns (header_sizes, data_blob) -> blob = header + data (this.o)."""
    header = b""
    data = b""
    for present, b in components:
        if present and b:
            header += len(b).to_bytes(4, "big")
            data += b
    return header + data


def theme_start(dial_id, flags, bg_rgb, total_size, bg_style=0, time_style=0,
                mix_cfg=b"", bg_color_style=0, dial_ver=0):
    r, g, bl = bg_rgb
    payload = (dial_id.to_bytes(4, "big") + bytes([dial_ver & 0xFF, flags & 0xFF])
               + bytes([r & 0xFF, g & 0xFF, bl & 0xFF]) + total_size.to_bytes(4, "big")
               + bytes([bg_style & 0xFF, time_style & 0xFF]) + bytes(mix_cfg)
               + bytes([bg_color_style & 0xFF]))
    return build(FT_THEME, THEME_START, payload)


def theme_data(index, chunk):
    body = index.to_bytes(2, "big") + bytes(chunk)
    return build(FT_THEME, THEME_DATA, body + _sum4(body))


def theme_complete(blob):
    return build(FT_THEME, THEME_COMPLETE, _sum4(blob))


def theme_status():
    return build(FT_THEME_STATUS, 1, b"")


# ======================================================================
# CAPTURE-CONFIRMED helpers (from Android logcat of SuperBand v2.1.25,
# BajiProtocol/CommandPool/WatchTheme3Tools debug logs).
# The upload path lives entirely on 7e400002/7e400003 with NO crypto auth.
# ======================================================================

FT_SYS = 18            # 0x12 system/settings
FT_DIAL = 32           # 0x20 dial info / list / status
DIAL_DISPLAY_INFO = 2  # sub2 -> display info (contains 00f000f0 = 240x240)
DIAL_LIST = 3          # sub3 -> watch/dial list (contains watchId)
DIAL_FREE_SPACE = 4    # sub4 -> remaining space

# file types seen in START byte after dialId:  image=2 (jpeg), video=1 (mjpeg avi)
FILETYPE_IMAGE = 2
FILETYPE_VIDEO = 1
FLAGS_CUSTOM_BG = 0x08  # bit3: "has customBg" (ks1.a packed bools)
DEFAULT_WATCH_ID = 5538  # 0x15a2 -- device-reported custom slot on this model

# device->app status notification is funcType 32/sub1; app ACKs with this const:
STATUS_ACK = bytes.fromhex("dc00052001000c01")


def pair_cmd():
    """'android bluetooth pairing' -- first write the app sends. funcType18/sub10/payload=02."""
    return build(FT_SYS, 10, b"\x02")          # cd000612010a000102


def dial_list_query():
    return build(FT_DIAL, DIAL_LIST, b"")      # cd00052001030000


def display_info_query():
    return build(FT_DIAL, DIAL_DISPLAY_INFO, b"")  # cd00052001020000


def parse_dial_list(payload):
    """payload (plen stripped) e.g. 01 08 000015a2 0f 007000 ->
    count, then per entry flags(1)+watchId(4 BE)+... Returns list of watchIds."""
    ids = []
    if not payload:
        return ids
    count = payload[0]
    off = 1
    for _ in range(count):
        if off + 5 > len(payload):
            break
        # entry: flags(1) + watchId(4 BE) + trailer(... up to next entry)
        wid = int.from_bytes(payload[off + 1:off + 5], "big")
        ids.append(wid)
        # single-entry devices only; trailer length not needed for our case
        break
    return ids


def parse_display_size(payload):
    """find 00 f0 00 f0 style WxH (BE 16-bit each) in display-info payload."""
    # payload: 01 00 00 f0 00 f0 03 4b ...  -> width,height at bytes [2:4],[4:6]
    if len(payload) >= 6:
        w = int.from_bytes(payload[2:4], "big")
        h = int.from_bytes(payload[4:6], "big")
        if 0 < w <= 1024 and 0 < h <= 1024:
            return (w, h)
    return None


def theme_start_file(watch_id, file_type, total_size, flags=FLAGS_CUSTOM_BG,
                     bg_rgb=(0, 0, 0), mix_cfg=b"\x00", bg_style=0,
                     time_style=0, bg_color_style=0):
    """EXACT wire format of the captured START (qm2.g / gh3.Q):
    dialId(4 BE) + fileType(1) + flagsByte(1) + RGB(3) + size(4 BE)
    + bgStyle(1) + timeStyle(1) + mixConfig(=00) + bgColorStyle(1).
    Verified against image START cd00161f01020011 000015a2 02 08 000000 00002822 00000000."""
    r, g, bl = bg_rgb
    payload = (watch_id.to_bytes(4, "big")
               + bytes([file_type & 0xFF, flags & 0xFF])
               + bytes([r & 0xFF, g & 0xFF, bl & 0xFF])
               + total_size.to_bytes(4, "big")
               + bytes([bg_style & 0xFF, time_style & 0xFF])
               + bytes(mix_cfg)
               + bytes([bg_color_style & 0xFF]))
    return build(FT_THEME, THEME_START, payload)


def build_blob(file_bytes):
    """this.o = 4-byte length header (one component: customBg) + file bytes."""
    return len(file_bytes).to_bytes(4, "big") + bytes(file_bytes)


class Decoder:
    """Reassemble notifications into (funcType, b4, subCmd, payload) tuples.
    Accepts CD or DC markers; tolerant of the response having status where
    version sits in requests."""
    def __init__(self):
        self.buf = bytearray()

    def feed(self, chunk):
        self.buf += chunk
        out = []
        while True:
            i = 0
            while i < len(self.buf) and self.buf[i] not in (MARKER, RESP_MARKER):
                i += 1
            if i:
                del self.buf[:i]
            if len(self.buf) < 3:
                break
            ln = int.from_bytes(self.buf[1:3], "big")   # = bytesAfter[3:] count
            total = 3 + ln
            if ln < 3 or ln > 4096:
                del self.buf[:1]
                continue
            if len(self.buf) < total:
                break
            body = bytes(self.buf[3:total])   # funcType, ver/status, subCmd, plen(2), payload...
            del self.buf[:total]
            func = body[0] if len(body) > 0 else None
            ver = body[1] if len(body) > 1 else None
            sub = body[2] if len(body) > 2 else None
            # bytes 3-4 are the 2-byte payload length; strip it so payload is clean
            if len(body) >= 5:
                plen = int.from_bytes(body[3:5], "big")
                payload = body[5:5 + plen]
            else:
                payload = body[3:]
            out.append((func, ver, sub, payload))
        return out

    def status_code(self, func, sub, payload):
        """If this tuple is a theme status notification (funcType32/sub1),
        return its integer responseCode, else None."""
        if func == FT_THEME_STATUS and sub == 1 and len(payload) >= 4:
            return int.from_bytes(payload[-4:], "big")
        return None
