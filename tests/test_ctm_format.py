from azahar_mcp.input.ctm_format import (
    Header,
    Movie,
    button_mask,
    compile_steps,
    decompile,
    mask_to_buttons,
)


def test_button_masks():
    mask = button_mask(["A", "START", "RIGHT"])
    names = mask_to_buttons(mask)
    assert "A" in names
    assert "START" in names
    assert "RIGHT" in names


def test_ctm_header_roundtrip():
    hdr = Header(
        program_id=0x0004000000123400,
        revision=b"abc123rev",
        clock_init_time=12345678,
        movie_id=0x99887766,
        author="tester",
        rerecord_count=3,
        input_count=100,
    )
    packed = hdr.pack()
    assert len(packed) == 256
    unpacked = Header.unpack(packed)
    assert unpacked.program_id == hdr.program_id
    assert unpacked.author == "tester"
    assert unpacked.movie_id == hdr.movie_id


def test_compile_and_decompile():
    steps = [
        {"wait": 200},
        {"press": "A", "hold_ms": 100, "after_ms": 100},
        {"tap": [160, 120], "hold_ms": 80, "after_ms": 100},
    ]
    movie, dur = compile_steps(steps)
    assert len(movie.states) > 0
    assert dur > 300

    raw = movie.to_bytes()
    loaded = Movie.from_bytes(raw)
    assert len(loaded.states) == len(movie.states)

    dec = decompile(loaded)
    assert len(dec) >= 2
