from tp_mcp.server import _parse_duration, _parse_intensity, normalize_structure, build_wire_structure

def test_parse_duration():
    assert _parse_duration({"duration_seconds": 60}) == 60
    assert _parse_duration({"duration_minutes": 2}) == 120
    assert _parse_duration({"duration": "1:30"}) == 90
    assert _parse_duration({"duration": "90s"}) == 90
    assert _parse_duration({"duration": "5m"}) == 300

def test_parse_intensity():
    # qualitative
    min_val, max_val, cls = _parse_intensity({"intensity": "suave"}, default_class="active")
    assert cls == "warmUp"
    assert min_val == 50.0
    assert max_val == 65.0

    # quantitative
    min_val, max_val, cls = _parse_intensity({"intensity_min": 0.8, "intensity_max": 0.9}, default_class="active")
    assert min_val == 80.0
    assert max_val == 90.0

def test_normalize_structure():
    data = {
        "steps": [
            {
                "name": "Warmup",
                "type": "step",
                "duration_minutes": 10,
                "intensity": "suave"
            }
        ]
    }
    norm = normalize_structure(data)
    assert len(norm["steps"]) == 1
    assert norm["steps"][0]["name"] == "Warmup"
    assert norm["steps"][0]["duration_seconds"] == 600
    assert norm["steps"][0]["intensity_min"] == 50.0
