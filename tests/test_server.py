from tp_mcp.server import _parse_duration, _parse_intensity, normalize_structure, build_wire_structure, convert_paces_to_percentages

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

def test_convert_paces_to_percentages():
    # Test metric conversion: threshold = 3.9215686 m/s (approx 4:15/km = 255 s/km)
    # Target pace 300 s/km (5:00/km) -> percentage = (255 / 300) * 100 = 85.0%
    data = {
        "primaryIntensityMetric": "percentOfThresholdPace",
        "steps": [
            {
                "type": "step",
                "name": "Intervalo @5:00/km",
                "targets": [
                    {
                        "minValue": 295,
                        "maxValue": 305,
                        "type": "pace",
                        "unit": "secondsPerKm"
                    }
                ]
            }
        ]
    }
    converted = convert_paces_to_percentages(data, threshold_speed=3.9215686, units=2)
    tgt = converted["steps"][0]["targets"][0]
    # 255 / 295 * 100 = 86.44 -> 86.4
    # 255 / 305 * 100 = 83.6 -> 83.6
    assert tgt["minValue"] == 83.6
    assert tgt["maxValue"] == 86.4
    assert tgt["unit"] == "percentOfThresholdPace"
    assert tgt["type"] == "percentOfThresholdPace"

    # Test inline pace target conversion (e.g. key is "target_pace")
    step_data = {
        "target_pace": 300
    }
    converted_step = convert_paces_to_percentages(step_data, threshold_speed=3.9215686, units=2)
    assert converted_step["target_pace"] == 85.0

