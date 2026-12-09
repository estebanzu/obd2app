"""Unit and protocol-level tests for ev_service (ISO-TP, UDS, passive CAN, formulas, profiles)."""
from __future__ import annotations

import pytest

import ev_service as ev


def isotp(hdr: str, payload: bytes) -> list[str]:
    if len(payload) <= 7:
        fr = [bytes([len(payload)]) + payload]
    else:
        fr = [bytes([0x10 | (len(payload) >> 8), len(payload) & 0xFF]) + payload[:6]]
        rest, seq = payload[6:], 1
        while rest:
            fr.append(bytes([0x20 | (seq & 0xF)]) + rest[:7])
            rest = rest[7:]
            seq += 1
    return [hdr + f.ljust(8, b"\xAA").hex().upper() for f in fr]


def _kona_0101() -> bytes:
    d = bytearray(59)
    d[4] = 0x9C  # 78% SOC
    d[5:7] = b"\x3A\x98"
    d[7:9] = b"\x3A\x98"
    d[10], d[11] = 0xFF, 0x85  # -12.3 A
    d[12], d[13] = 0x0E, 0x0D  # 359.7 V
    d[14], d[15] = 0x0D, 0xF6  # max 13 C, min -10 C
    d[23], d[24], d[25], d[26] = 0xD2, 5, 0xCF, 37
    d[30] = 0x8A
    d[42:46] = (185423).to_bytes(4, "big")
    return bytes([0x62, 0x01, 0x01]) + bytes(d)


def _kona_0105() -> bytes:
    d = bytearray(45)
    d[25], d[26] = 0x03, 0x68  # 87.2% SOH
    d[31] = 0xA0
    return bytes([0x62, 0x01, 0x05]) + bytes(d)


def _cells(block: int) -> bytes:
    d = bytearray([0xCF] * 32)
    if block == 2:
        d[4] = 0xC8  # cell 37 weak
    return bytes([0x62, 0x01, 0x01 + block]) + bytes(d)


class FakeELM:
    is_open = True

    def __init__(self, tesla: bool = False):
        self.out = bytearray()
        self.inb = bytearray()
        self.sh = "7DF"
        self.cra = None
        self.monitoring = False
        self.tesla = tesla

    @property
    def in_waiting(self) -> int:
        return len(self.out)

    def reset_input_buffer(self) -> None:
        self.out.clear()

    def flush(self) -> None:
        pass

    def close(self) -> None:
        pass

    def read(self, n: int = 1) -> bytes:
        b = bytes(self.out[:n])
        del self.out[:n]
        return b

    def write(self, data: bytes) -> int:
        for ch in data.decode():
            if ch == "\r":
                c = self.inb.decode().strip().upper().replace(" ", "")
                self.inb.clear()
                if self.monitoring:
                    self.monitoring = False
                    self.out += b"STOPPED\r\r>"
                    continue
                if c:
                    self.handle(c)
            else:
                self.inb += ch.encode()
        return len(data)

    def reply(self, lines: list[str]) -> None:
        self.out += ("\r".join(lines) + "\r\r>").encode()

    def handle(self, c: str) -> None:
        if c == "ATI":
            return self.reply(["ELM327 v2.1"])
        if c == "ATRV":
            return self.reply(["13.9V"])
        if c.startswith("ATSH"):
            self.sh = c[4:]
            return self.reply(["OK"])
        if c.startswith("ATCRA"):
            self.cra = c[5:] or None
            return self.reply(["OK"])
        if c == "ATMA":
            self.monitoring = True
            fr = {
                "132": "7C9406FF00000000",
                "292": "00E8090000000000",
                "312": "0000000000A0A202",
                "3D2": "40E2010080969800",
            }
            if self.cra in fr:
                self.out += f"{self.cra}{fr[self.cra]}\r{self.cra}{fr[self.cra]}\r".encode()
            return
        if c.startswith("AT"):
            return self.reply(["OK"])
        if self.tesla:
            return self.reply(["NO DATA"])
        table = {
            ("7E4", "220101"): isotp("7EC", _kona_0101()),
            ("7E4", "220105"): isotp("7EC", _kona_0105()),
            ("7E4", "220102"): isotp("7EC", _cells(1)),
            ("7E4", "220103"): isotp("7EC", _cells(2)),
            ("7E4", "220104"): isotp("7EC", _cells(3)),
            ("7E4", "1902FF"): isotp("7EC", bytes.fromhex("5902FF0A7F00080AFA0004")),
            ("7E2", "1902FF"): isotp("7EA", bytes.fromhex("7F1911")),
            ("7E2", "190209"): isotp("7EA", bytes.fromhex("7F1911")),
            ("7DF", "03"): isotp("7E8", bytes.fromhex("43010AA6")),
            ("7DF", "07"): isotp("7E8", bytes.fromhex("4700")),
        }
        self.reply(table.get((self.sh, c), ["NO DATA"]))


def test_all_ev_profiles_valid():
    profs = ev.load_profiles()
    assert len(profs) >= 7
    for pid, p in profs.items():
        assert "error" not in p, f"Profile {pid} invalid: {p.get('error')}"
        assert p["requests"], f"Profile {pid} has no requests"


def test_formula_evaluator_and_safety():
    assert ev.eval_formula("((Signed(K)*256)+L)/10", bytes(10) + b"\xFF\x85") == -12.3
    assert ev.letter_index("AA") == 26
    assert ev.letter_index("BB") == 53
    assert ev.decode_dtc_bytes(0x0A, 0x7F) == "P0A7F"
    assert ev.decode_dtc_bytes(0xC1, 0x00) == "U0100"
    with pytest.raises(ev.FormulaError):
        ev.eval_formula("__import__('os').system('id')", b"")
    with pytest.raises(ev.FormulaError):
        ev.eval_formula("open('/etc/passwd')", b"")
    with pytest.raises(ev.FormulaError):
        ev.eval_formula("9 ** 99", b"")
    with pytest.raises(ev.FormulaError):
        ev.eval_formula("1 << 1000", b"")
    with pytest.raises(ev.FormulaError):
        ev.eval_formula("1 >> -1", b"")


def test_wifi_endpoint_parser():
    assert ev.parse_wifi_endpoint("192.168.0.10") == ("192.168.0.10", 35000)
    assert ev.parse_wifi_endpoint("192.168.0.10:35000") == ("192.168.0.10", 35000)
    assert ev.parse_wifi_endpoint("socket://192.168.4.1:23") == ("192.168.4.1", 23)
    assert ev.parse_wifi_endpoint("127.0.0.1", 12345) == ("127.0.0.1", 12345)
    with pytest.raises(ValueError):
        ev.parse_wifi_endpoint("")
    with pytest.raises(ValueError):
        ev.parse_wifi_endpoint("192.168.0.10:99999")
    with pytest.raises(ValueError):
        ev.parse_wifi_endpoint("192.168.0.10;rm -rf /")


def test_kona_multiframe_isotp_and_uds_dtcs(monkeypatch):
    fake = FakeELM(tesla=False)
    monkeypatch.setattr(ev, "open_wifi_socket", lambda host, port, timeout=5.0: fake)
    prof = ev.load_profiles()["hyundai_kia_64kwh"]
    ctrl, info = ev.connect_ev("192.168.0.10", 35000, prof)
    assert info["endpoint"] == "192.168.0.10:35000"
    assert info["test_request"]["ok"]

    live = ctrl.live()
    p = {k: v["value"] for k, v in live["pids"].items()}
    assert p["soc"] == 78.0
    assert p["pack_voltage"] == 359.7
    assert p["pack_current"] == -12.3
    assert p["batt_temp_max"] == 13.0
    assert p["batt_temp_min"] == -10.0
    assert p["soh"] == 87.2
    assert p["aux_voltage"] == 13.9
    assert abs(p["power"] - (-4.42)) < 0.01
    assert p["cell_delta"] == 60.0

    scan = ctrl.full_scan()
    assert scan["cells"]["count"] == 96
    assert scan["cells"]["min_cell"] == 37
    assert {d["code"] for d in scan["stored_dtcs"]} == {"P0A7F", "P0AA6"}
    assert scan["pending_dtcs"][0]["code"] == "P0AFA"


def test_tesla_passive_can_monitoring(monkeypatch):
    fake = FakeELM(tesla=True)
    monkeypatch.setattr(ev, "open_wifi_socket", lambda host, port, timeout=5.0: fake)
    prof = ev.load_profiles()["tesla_model3y"]
    ctrl, _ = ev.connect_ev("192.168.0.10", 35000, prof)
    live = ctrl.live()
    p = {k: v["value"] for k, v in live["pids"].items()}
    assert p["pack_voltage"] == 380.12
    assert p["pack_current"] == 25.0
    assert p["aux_voltage"] == 13.9
