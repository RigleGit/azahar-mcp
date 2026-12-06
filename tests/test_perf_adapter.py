from azahar_mcp.input.cemuhook_dsu import (
    MSG_PAD_DATA,
    _packet,
)


def test_dsu_packet_crc_and_parse():
    body = b"\x01\x02\x03\x04"
    pkt = _packet(12345, MSG_PAD_DATA, body)
    assert len(pkt) == 16 + 4 + len(body)
    assert pkt[:4] == b"DSUS"


def test_perf_adapter_summary():
    from azahar_mcp.logs.perf_adapter import summarize

    lines = [
        "PERF doc=0x8000 page=1 stage=pdf.render us=12000 heap_used=4000000",
        "PERF doc=0x8000 page=2 stage=pdf.render us=14000 heap_used=4100000",
        "PERF doc=0x8000 page=3 stage=pdf.render us=10000 heap_used=4200000",
    ]
    res = summarize(lines)
    assert res["records"] == 3
    assert "pdf.render" in res["groups"]
    assert res["groups"]["pdf.render"]["us"]["n"] == 3
    assert res["groups"]["pdf.render"]["us"]["min"] == 10000
    assert res["groups"]["pdf.render"]["us"]["max"] == 14000
    assert "heap_used" in res["memory"]
