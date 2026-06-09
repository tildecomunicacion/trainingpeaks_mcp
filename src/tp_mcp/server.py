import os
import sys
import time
import asyncio
import logging
import re
from datetime import date, timedelta, datetime
from typing import Any, Literal
from html.parser import HTMLParser
import httpx
from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import TextContent, Tool

# Configure logging to stderr (stdout is reserved for MCP JSON-RPC protocol)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    stream=sys.stderr,
)
logger = logging.getLogger("tp-mcp")

# TrainingPeaks API config
TP_API_BASE = "https://tpapi.trainingpeaks.com"

SPORT_TYPE_MAP = {
    "Swim": (1, 1),
    "Bike": (2, 2),
    "Run": (3, 3),
    "Brick": (4, 4),
    "Crosstrain": (5, 5),
    "Race": (6, 6),
    "DayOff": (7, 7),
    "MtnBike": (8, 8),
    "Strength": (9, 9),
    "Custom": (10, 10),
    "XCSki": (11, 11),
    "Rowing": (12, 12),
    "Walk": (13, 13),
    "Other": (100, 100),
}


def _polyline_bar(t_start: float, t_end: float, intensity: float, polyline: list[list[float]]) -> None:
    polyline.append([round(t_start, 4), 0.0])
    polyline.append([round(t_start, 4), round(intensity, 4)])
    polyline.append([round(t_end, 4), round(intensity, 4)])
    polyline.append([round(t_end, 4), 0.0])

def _parse_duration(step: dict[str, Any], key_prefix: str = "") -> int:
    """Robustly parse duration in seconds from various keys and formats."""
    # Special handle for recovery keys in Claude's custom format
    if key_prefix == "recovery_":
        rec_sec = step.get("recovery_seconds")
        if rec_sec is not None:
            return int(rec_sec)
        rec_min = step.get("recovery_minutes")
        if rec_min is not None:
            return int(rec_min * 60)

    dur_sec = step.get(f"{key_prefix}duration_seconds")
    if dur_sec is not None:
        return int(dur_sec)
        
    dur_min = step.get(f"{key_prefix}duration_minutes")
    if dur_min is not None:
        return int(dur_min * 60)
        
    dur_val = step.get(f"{key_prefix}duration")
    if dur_val is not None:
        if isinstance(dur_val, (int, float)):
            return int(dur_val)
        val_str = str(dur_val).lower().strip()
        if ":" in val_str:
            parts = val_str.split(":")
            if len(parts) == 2:
                return int(parts[0]) * 60 + int(parts[1])
            elif len(parts) == 3:
                return int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
        nums = re.findall(r"\d+\.?\d*", val_str)
        if nums:
            val = float(nums[0])
            if "sec" in val_str or "s" in val_str and not "m" in val_str:
                return int(val)
            return int(val * 60)
            
    length = step.get(f"{key_prefix}length")
    if isinstance(length, dict):
        val = length.get("value", 0)
        unit = length.get("unit", "second")
        if unit == "minute":
            return int(val * 60)
        return int(val)
        
    return 0


def _parse_intensity_from_text(text: str, default_class: str) -> tuple[float, float, str]:
    """Parse qualitative/text intensity to percentage targets and correct class."""
    if not text:
        if default_class == "warmUp":
            return 55.0, 70.0, "warmUp"
        elif default_class == "coolDown":
            return 55.0, 70.0, "coolDown"
        elif default_class == "rest":
            return 50.0, 60.0, "rest"
        else:
            return 80.0, 90.0, "active"
            
    text_lower = str(text).lower()
    if "facil" in text_lower or "suave" in text_lower or "z1" in text_lower or "recuper" in text_lower:
        if "recuper" in text_lower or "rest" in text_lower or default_class == "rest":
            return 50.0, 65.0, "rest"
        return 50.0, 65.0, default_class if default_class in ["warmUp", "coolDown"] else "warmUp"
    elif "z2" in text_lower or "aerob" in text_lower or "base" in text_lower:
        return 65.0, 75.0, "active"
    elif "z3" in text_lower or "tempo" in text_lower or "ritmo" in text_lower:
        return 75.0, 85.0, "active"
    elif "sweet" in text_lower or "ss" in text_lower or "z4" in text_lower:
        return 88.0, 94.0, "active"
    elif "umbral" in text_lower or "threshold" in text_lower or "z5" in text_lower or "5k" in text_lower or "vo2" in text_lower:
        if "5k" in text_lower or "vo2" in text_lower:
            return 110.0, 120.0, "active"
        return 95.0, 105.0, "active"
    elif "anaerob" in text_lower or "z6" in text_lower or "max" in text_lower or "rectas" in text_lower or "progresivo" in text_lower:
        return 120.0, 150.0, "active"
        
    return 80.0, 90.0, default_class


def _parse_intensity(step: dict[str, Any], key_prefix: str = "", default_class: str = "active") -> tuple[float, float, str]:
    """Robustly parse intensity min/max and class from various keys."""
    # Special handle for recovery target in Claude's custom format
    if key_prefix == "recovery_":
        for key in ["recovery_target", "recovery_intensity", "recovery_class"]:
            val = step.get(key)
            if val is not None and not isinstance(val, (dict, list)):
                val_str = str(val).strip()
                return _parse_intensity_from_text(val_str, "rest")

    target = step.get(f"{key_prefix}intensityTarget")
    if isinstance(target, dict):
        min_val = float(target.get("minValue", 0.0))
        max_val = float(target.get("maxValue", 0.0))
        if 0.0 < max_val <= 2.0:
            min_val *= 100.0
            max_val *= 100.0
        return min_val, max_val, step.get(f"{key_prefix}intensityClass", default_class)
        
    targets = step.get(f"{key_prefix}targets")
    if isinstance(targets, list) and len(targets) > 0 and isinstance(targets[0], dict):
        min_val = float(targets[0].get("minValue", 0.0))
        max_val = float(targets[0].get("maxValue", 0.0))
        if 0.0 < max_val <= 2.0:
            min_val *= 100.0
            max_val *= 100.0
        return min_val, max_val, step.get(f"{key_prefix}intensityClass", default_class)
        
    min_val = step.get(f"{key_prefix}intensity_min")
    max_val = step.get(f"{key_prefix}intensity_max")
    if min_val is not None and max_val is not None:
        min_val = float(min_val)
        max_val = float(max_val)
        if 0.0 < max_val <= 2.0:
            min_val *= 100.0
            max_val *= 100.0
        return min_val, max_val, step.get(f"{key_prefix}intensityClass", default_class)
        
    for key in [f"{key_prefix}intensity", f"{key_prefix}target_pace", f"{key_prefix}target"]:
        val = step.get(key)
        if val is not None and not isinstance(val, (dict, list)):
            val_str = str(val).strip().lower()
            
            # Check for training zone keywords FIRST
            has_keyword = any(kw in val_str for kw in [
                "facil", "suave", "base", "tempo", "ritmo", "sweet", "ss", 
                "umbral", "threshold", "vo2", "5k", "10k", 
                "z1", "z2", "z3", "z4", "z5", "z6", "recuper", "rest", "active"
            ])
            if has_keyword:
                return _parse_intensity_from_text(val_str, default_class)

            # Otherwise, check if it's a plain number
            nums = re.findall(r"\d+\.?\d*", val_str)
            if nums and not ":" in val_str:
                val_num = float(nums[-1])
                if 0.0 < val_num <= 2.0:
                    val_num *= 100.0
                return val_num * 0.9, val_num * 1.1, step.get(f"{key_prefix}intensityClass", default_class)
            
            return _parse_intensity_from_text(val_str, default_class)
            
    return _parse_intensity_from_text("", default_class)


def _normalize_step(step: dict[str, Any]) -> dict[str, Any]:
    """Helper to convert a step dictionary to simplified step format."""
    name = step.get("name", "Step")
    
    # Determine default class based on type/name
    default_intensity_class = step.get("intensityClass")
    if default_intensity_class is None:
        step_type = str(step.get("type", "")).lower()
        step_name = str(step.get("name", "")).lower()
        if "warmup" in step_type or "warmup" in step_name or "calent" in step_name:
            default_intensity_class = "warmUp"
        elif "cooldown" in step_type or "cooldown" in step_name or "calma" in step_name:
            default_intensity_class = "coolDown"
        elif "recovery" in step_type or "recuper" in step_name or "rest" in step_type or "rest" in step_name:
            default_intensity_class = "rest"
        else:
            default_intensity_class = "active"

    duration_seconds = _parse_duration(step)
    intensity_min, intensity_max, intensity_class = _parse_intensity(step, default_class=default_intensity_class)

    # Cadence Targets
    cadence_min = None
    cadence_max = None
    targets = step.get("targets")
    if isinstance(targets, list):
        for tgt in targets:
            if isinstance(tgt, dict) and tgt.get("unit") == "roundOrStridePerMinute":
                cadence_min = tgt.get("minValue")
                cadence_max = tgt.get("maxValue")
                break
    
    if cadence_min is None:
        cadence_min = step.get("cadence_min")
    if cadence_max is None:
        cadence_max = step.get("cadence_max")

    # Normalize intensity class case
    class_lower = str(intensity_class).lower()
    if class_lower in ["warmup", "warm_up"]:
        intensity_class = "warmUp"
    elif class_lower in ["cooldown", "cool_down"]:
        intensity_class = "coolDown"
    elif class_lower in ["active", "work"]:
        intensity_class = "active"
    elif class_lower in ["rest", "recovery"]:
        intensity_class = "rest"

    normalized = {
        "name": name,
        "duration_seconds": duration_seconds,
        "intensity_min": intensity_min,
        "intensity_max": intensity_max,
        "intensityClass": intensity_class,
    }
    if cadence_min is not None:
        normalized["cadence_min"] = cadence_min
    if cadence_max is not None:
        normalized["cadence_max"] = cadence_max
        
    return normalized


def convert_paces_to_percentages(data: Any, threshold_speed: float, units: int) -> Any:
    """Recursively search for running pace targets in seconds per km or mile and convert them to percentages of threshold speed."""
    if isinstance(data, list):
        return [convert_paces_to_percentages(x, threshold_speed, units) for x in data]
    elif isinstance(data, dict):
        is_target = "minValue" in data or "maxValue" in data
        if is_target:
            is_pace = False
            unit = data.get("unit")
            target_type = data.get("type")
            if target_type == "pace" or unit in ("secondsPerKm", "secondsPerMile"):
                is_pace = True
            else:
                val = data.get("maxValue") or data.get("minValue") or 0.0
                if 120.0 <= val <= 1200.0:
                    is_pace = True
            
            if is_pace:
                is_mile = False
                if unit == "secondsPerMile":
                    is_mile = True
                elif unit == "secondsPerKm":
                    is_mile = False
                else:
                    is_mile = (units == 1)
                
                dist_meters = 1609.344 if is_mile else 1000.0
                threshold_pace = dist_meters / threshold_speed
                
                new_data = data.copy()
                val_min = float(data.get("minValue", 0.0))
                val_max = float(data.get("maxValue", 0.0))
                
                pct_min = (threshold_pace / val_min) * 100.0 if val_min > 0 else None
                pct_max = (threshold_pace / val_max) * 100.0 if val_max > 0 else None
                
                if pct_min is not None and pct_max is not None:
                    new_data["minValue"] = round(min(pct_min, pct_max), 1)
                    new_data["maxValue"] = round(max(pct_min, pct_max), 1)
                elif pct_min is not None:
                    new_data["minValue"] = round(pct_min, 1)
                elif pct_max is not None:
                    new_data["maxValue"] = round(pct_max, 1)
                
                if "unit" in new_data:
                    new_data["unit"] = "percentOfThresholdPace"
                if "type" in new_data:
                    new_data["type"] = "percentOfThresholdPace"
                return new_data

        new_dict = {}
        for k, v in data.items():
            if k in ("target_pace", "target", "intensity") and isinstance(v, (int, float)) and 120.0 <= float(v) <= 1200.0:
                is_mile = (units == 1)
                dist_meters = 1609.344 if is_mile else 1000.0
                threshold_pace = dist_meters / threshold_speed
                pct = (threshold_pace / float(v)) * 100.0
                new_dict[k] = round(pct, 1)
            elif k in ("intensity_min", "intensity_max") and isinstance(v, (int, float)) and 120.0 <= float(v) <= 1200.0:
                is_mile = (units == 1)
                dist_meters = 1609.344 if is_mile else 1000.0
                threshold_pace = dist_meters / threshold_speed
                pct = (threshold_pace / float(v)) * 100.0
                new_dict[k] = round(pct, 1)
            else:
                new_dict[k] = convert_paces_to_percentages(v, threshold_speed, units)
        return new_dict
    else:
        return data


def normalize_structure(structure_data: dict[str, Any]) -> dict[str, Any]:
    """Normalize native-like, simplified, or other structure formats into the simplified structure format."""
    if not isinstance(structure_data, dict):
        return {"steps": []}

    primary_metric = structure_data.get("primaryIntensityMetric", "percentOfFtp")
    raw_steps = structure_data.get("steps")
    raw_structure = structure_data.get("structure")

    steps_list = raw_steps if raw_steps is not None else raw_structure
    if not isinstance(steps_list, list):
        return {"steps": []}

    normalized_steps = []
    for block in steps_list:
        if not isinstance(block, dict):
            continue

        block_type = str(block.get("type", "step")).lower()
        has_steps = isinstance(block.get("steps"), list) and len(block.get("steps")) > 0

        # Determine repetitions
        reps = 1
        length_val = block.get("length")
        if isinstance(length_val, dict):
            if length_val.get("unit") == "repetition":
                reps = int(length_val.get("value", 1))
        elif isinstance(length_val, (int, float)):
            reps = int(length_val)
        else:
            reps_val = block.get("repeat", block.get("reps", block.get("value")))
            if reps_val is not None:
                try:
                    reps = int(reps_val)
                except (ValueError, TypeError):
                    reps = 1

        # Check if this represents a repetition/interval block
        is_rep = (block_type == "repetition") or (
            block_type == "interval" and (
                "repeat" in block or "reps" in block or 
                "recovery_seconds" in block or "recovery_minutes" in block
            )
        ) or (has_steps and reps > 1)

        if is_rep:
            # Check if this is Claude's flat interval definition with inline recovery
            has_inline_recovery = "recovery_seconds" in block or "recovery_minutes" in block
            
            if has_inline_recovery and "steps" not in block:
                # Reconstruct inner steps for active and recovery phase
                active_step = {
                    "name": block.get("name", "Intervalo"),
                    "duration_seconds": _parse_duration(block),
                    "intensity": block.get("intensity"),
                    "target_pace": block.get("target_pace"),
                    "intensityClass": "active"
                }
                
                recovery_step = {
                    "name": "Recuperación",
                    "duration_seconds": _parse_duration(block, key_prefix="recovery_"),
                    "intensity": block.get("recovery_target") or block.get("recovery_intensity"),
                    "intensityClass": "rest"
                }
                
                inner_steps = [_normalize_step(active_step), _normalize_step(recovery_step)]
            else:
                inner_steps = []
                for step in block.get("steps", []):
                    if not isinstance(step, dict):
                        continue
                    inner_steps.append(_normalize_step(step))

            normalized_steps.append({
                "type": "repetition",
                "reps": reps,
                "steps": inner_steps
            })
        else:
            if has_steps:
                # This is a container block with reps == 1, extract and normalize inner steps
                for step in block.get("steps", []):
                    if not isinstance(step, dict):
                        continue
                    normalized_steps.append(_normalize_step(step))
            else:
                normalized_steps.append(_normalize_step(block))

    return {
        "primaryIntensityMetric": primary_metric,
        "steps": normalized_steps
    }


def build_wire_structure(structure_data: dict[str, Any]) -> dict[str, Any]:
    """Build the TrainingPeaks wire structure and polyline from simplified structure_data."""
    primary_metric = structure_data.get("primaryIntensityMetric", "percentOfFtp")
    steps = structure_data.get("steps", [])
    
    # Compute total duration in seconds
    total_seconds = 0
    for block in steps:
        if block.get("type") == "repetition":
            reps = block.get("reps", 1)
            sub_steps = block.get("steps", [])
            block_sec = sum(s.get("duration_seconds", 0) for s in sub_steps)
            total_seconds += block_sec * reps
        else:
            total_seconds += block.get("duration_seconds", 0)
            
    wire_blocks = []
    cumulative_seconds = 0
    
    for block in steps:
        block_type = block.get("type", "step")
        if block_type == "repetition":
            reps = block.get("reps", 1)
            sub_steps = block.get("steps", [])
            block_sec = sum(s.get("duration_seconds", 0) for s in sub_steps)
            begin = cumulative_seconds
            end = cumulative_seconds + (block_sec * reps)
            
            inner_steps = []
            for s in sub_steps:
                targets = [{"minValue": s.get("intensity_min", 0.0), "maxValue": s.get("intensity_max", 0.0)}]
                if s.get("cadence_min") is not None and s.get("cadence_max") is not None:
                    targets.append({
                        "minValue": s.get("cadence_min"),
                        "maxValue": s.get("cadence_max"),
                        "unit": "roundOrStridePerMinute"
                    })
                inner_steps.append({
                    "name": s.get("name", "Interval"),
                    "type": "step",
                    "length": {"value": s.get("duration_seconds", 0), "unit": "second"},
                    "targets": targets,
                    "intensityClass": s.get("intensityClass", "active"),
                    "openDuration": False
                })
                
            wire_blocks.append({
                "type": "repetition",
                "length": {"value": reps, "unit": "repetition"},
                "steps": inner_steps,
                "begin": begin,
                "end": end
            })
            cumulative_seconds = end
        else:
            # Single step
            dur = block.get("duration_seconds", 0)
            begin = cumulative_seconds
            end = cumulative_seconds + dur
            
            targets = [{"minValue": block.get("intensity_min", 0.0), "maxValue": block.get("intensity_max", 0.0)}]
            if block.get("cadence_min") is not None and block.get("cadence_max") is not None:
                targets.append({
                    "minValue": block.get("cadence_min"),
                    "maxValue": block.get("cadence_max"),
                    "unit": "roundOrStridePerMinute"
                })
                
            wire_step = {
                "name": block.get("name", "Step"),
                "type": "step",
                "length": {"value": dur, "unit": "second"},
                "targets": targets,
                "intensityClass": block.get("intensityClass", "active"),
                "openDuration": False
            }
            
            wire_blocks.append({
                "type": "step",
                "length": {"value": 1, "unit": "repetition"},
                "steps": [wire_step],
                "begin": begin,
                "end": end
            })
            cumulative_seconds = end
            
    # Build polyline
    polyline = []
    poly_cumulative = 0
    for block in steps:
        if block.get("type") == "repetition":
            reps = block.get("reps", 1)
            sub_steps = block.get("steps", [])
            for _ in range(reps):
                for s in sub_steps:
                    t_start = poly_cumulative / total_seconds if total_seconds > 0 else 0
                    poly_cumulative += s.get("duration_seconds", 0)
                    t_end = poly_cumulative / total_seconds if total_seconds > 0 else 0
                    intensity = s.get("intensity_max", 0.0) / 100.0
                    _polyline_bar(t_start, t_end, intensity, polyline)
        else:
            t_start = poly_cumulative / total_seconds if total_seconds > 0 else 0
            poly_cumulative += block.get("duration_seconds", 0)
            t_end = poly_cumulative / total_seconds if total_seconds > 0 else 0
            intensity = block.get("intensity_max", 0.0) / 100.0
            _polyline_bar(t_start, t_end, intensity, polyline)
            
    # Compute TSS and IF (intensity factor)
    weighted_sum = 0.0
    for block in steps:
        if block.get("type") == "repetition":
            reps = block.get("reps", 1)
            sub_steps = block.get("steps", [])
            for _ in range(reps):
                for s in sub_steps:
                    midpoint = (s.get("intensity_min", 0.0) + s.get("intensity_max", 0.0)) / 2.0
                    weighted_sum += s.get("duration_seconds", 0) * (midpoint ** 4)
        else:
            midpoint = (block.get("intensity_min", 0.0) + block.get("intensity_max", 0.0)) / 2.0
            weighted_sum += block.get("duration_seconds", 0) * (midpoint ** 4)
            
    intensity_factor = 0.0
    tss = 0.0
    if total_seconds > 0:
        intensity_factor = (weighted_sum / total_seconds) ** 0.25 / 100.0
        tss = (total_seconds * (intensity_factor ** 2) * 100.0) / 3600.0
        
    return {
        "structure": {
            "structure": wire_blocks,
            "polyline": polyline,
            "primaryLengthMetric": "duration",
            "primaryIntensityMetric": primary_metric,
            "primaryIntensityTargetOrRange": "range"
        },
        "duration_minutes": total_seconds / 60.0,
        "tss": round(tss, 1),
        "intensity_factor": round(intensity_factor, 3)
    }


class LoginFormParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.in_form = False
        self.verification_token = None

    def handle_starttag(self, tag, attrs):
        attrs_dict = dict(attrs)
        if tag == "form" and attrs_dict.get("name") == "login-form":
            self.in_form = True
        
        if self.in_form and tag == "input":
            if attrs_dict.get("name") == "__RequestVerificationToken":
                self.verification_token = attrs_dict.get("value")

    def handle_endtag(self, tag):
        if tag == "form":
            self.in_form = False


class TPClient:

    """A lightweight, self-contained TrainingPeaks API client."""
    
    # Class-level cache to persist across instances within the server process
    _cached_token: str | None = None
    _token_expiry: float = 0.0
    _cached_athlete_id: int | None = None
    _cached_email: str | None = None
    _cached_name: str | None = None

    def __init__(self):
        # Read the session cookie from the environment
        self.cookie = os.environ.get("TP_AUTH_COOKIE")

    @property
    def email(self) -> str | None:
        return TPClient._cached_email

    @property
    def name(self) -> str | None:
        return TPClient._cached_name

    @property
    def athlete_id(self) -> int | None:
        return TPClient._cached_athlete_id



    async def _login_and_get_cookie(self) -> str:
        """Log in to TrainingPeaks using username/password and return the Production_tpAuth cookie."""
        username = os.environ.get("TP_USERNAME")
        password = os.environ.get("TP_PASSWORD")
        if not username or not password:
            raise ValueError(
                "TrainingPeaks session cookie (TP_AUTH_COOKIE) is expired/missing, and "
                "TP_USERNAME / TP_PASSWORD are not configured in the environment."
            )

        logger.info("Attempting automatic login for user '%s'...", username)
        
        login_url = "https://home.trainingpeaks.com/login"
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.5",
            "Origin": "https://home.trainingpeaks.com",
            "Referer": "https://home.trainingpeaks.com/login"
        }

        async with httpx.AsyncClient(headers=headers, follow_redirects=False, timeout=15.0) as client:
            # 1. GET initial cookies and token
            get_response = await client.get(login_url)
            if get_response.status_code != 200:
                raise ValueError(f"Failed to load login page: HTTP {get_response.status_code}")
                
            # Parse token
            parser = LoginFormParser()
            parser.feed(get_response.text)
            token = parser.verification_token
            if not token:
                raise ValueError("Could not find __RequestVerificationToken on TrainingPeaks login page.")

            # 2. POST login form
            data = {
                "__RequestVerificationToken": token,
                "CaptchaHidden": "true",
                "CaptchaToken": "",
                "Attempts": "",
                "SelectedMfaMethod": "",
                "Username": username,
                "Password": password
            }
            
            post_response = await client.post(login_url, data=data)
            
            # Check cookies
            tp_auth = client.cookies.get("Production_tpAuth")
            if tp_auth:
                logger.info("Automatic login succeeded. New cookie retrieved.")
                return tp_auth
                
            # Check for error message
            if "incorrect" in post_response.text.lower() or "no es correcto" in post_response.text.lower() or "error" in post_response.text.lower():
                raise ValueError("Login failed: Invalid TrainingPeaks username or password.")
                
            raise ValueError(f"Login failed: Did not receive Production_tpAuth cookie (HTTP {post_response.status_code}).")

    async def _get_token(self) -> str:
        """Exchange the session cookie for a short-lived bearer token."""
        now = time.time()
        if TPClient._cached_token and now < TPClient._token_expiry:
            return TPClient._cached_token

        # Check if cookie is missing or if we need to log in
        if not self.cookie or not self.cookie.strip():
            # Try automatic login first if credentials exist
            if os.environ.get("TP_USERNAME") and os.environ.get("TP_PASSWORD"):
                try:
                    self.cookie = await self._login_and_get_cookie()
                except Exception as e:
                    raise ValueError(f"Automatic login failed: {e}")
            else:
                raise ValueError(
                    "TrainingPeaks session cookie (TP_AUTH_COOKIE) not found in the environment. "
                    "Please configure TP_AUTH_COOKIE or TP_USERNAME and TP_PASSWORD env variables."
                )

        headers = {
            "Cookie": f"Production_tpAuth={self.cookie.strip()}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }

        async with httpx.AsyncClient(timeout=15.0) as client:
            logger.info("Exchanging cookie for access token...")
            response = await client.get(f"{TP_API_BASE}/users/v3/token", headers=headers)
            if response.status_code != 200:
                # If cookie was expired/invalid, try automatic login as fallback
                if os.environ.get("TP_USERNAME") and os.environ.get("TP_PASSWORD"):
                    logger.warning("Session cookie expired (HTTP %s). Retrying with automatic login...", response.status_code)
                    try:
                        self.cookie = await self._login_and_get_cookie()
                        # Retry exchange with new cookie
                        headers["Cookie"] = f"Production_tpAuth={self.cookie.strip()}"
                        response = await client.get(f"{TP_API_BASE}/users/v3/token", headers=headers)
                        if response.status_code == 200:
                            data = response.json()
                            token_info = data.get("token", {})
                            token = token_info.get("access_token")
                            expires_in = token_info.get("expires_in", 3600)
                            TPClient._cached_token = token
                            TPClient._token_expiry = now + expires_in - 300
                            logger.info("Access token successfully cached after auto-login.")
                            return token
                    except Exception as e:
                        raise ValueError(f"Automatic login failed during retry: {e}")

                raise ValueError(
                    f"Authentication failed. TrainingPeaks returned status code {response.status_code}. "
                    "Please verify that your session cookie is correct and not expired."
                )

            data = response.json()
            token_info = data.get("token", {})
            token = token_info.get("access_token")
            if not token:
                raise ValueError("Token response did not contain an access_token.")

            expires_in = token_info.get("expires_in", 3600)
            TPClient._cached_token = token
            # Cache for expires_in minus 5 minutes buffer
            TPClient._token_expiry = now + expires_in - 300
            logger.info("Access token successfully cached.")
            return token

    async def _get_auth_headers(self) -> dict[str, str]:
        token = await self._get_token()
        return {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }

    async def ensure_athlete_id(self) -> int:
        """Get the athlete's ID (personId) and store profile info."""
        if TPClient._cached_athlete_id:
            return TPClient._cached_athlete_id

        headers = await self._get_auth_headers()
        async with httpx.AsyncClient(timeout=15.0) as client:
            logger.info("Resolving athlete ID from profile...")
            response = await client.get(f"{TP_API_BASE}/users/v3/user", headers=headers)
            if response.status_code != 200:
                raise ValueError(f"Failed to fetch user profile: HTTP {response.status_code}")

            user_data = response.json().get("user", {})
            athlete_id = user_data.get("personId")
            TPClient._cached_email = user_data.get("email")
            first = user_data.get("firstName", "")
            last = user_data.get("lastName", "")
            TPClient._cached_name = user_data.get("fullName") or f"{first} {last}".strip()

            if not athlete_id:
                # Try fallback to athletes list
                athletes = user_data.get("athletes", [])
                if athletes:
                    athlete_id = athletes[0].get("athleteId")

            if not athlete_id:
                raise ValueError("Could not find athlete ID (personId) in user profile.")

            TPClient._cached_athlete_id = athlete_id
            logger.info("Athlete ID resolved: %s", athlete_id)
            return athlete_id

    async def get_profile(self) -> dict[str, Any]:
        """Fetch athlete profile info."""
        await self.ensure_athlete_id()
        headers = await self._get_auth_headers()
        
        is_premium = False
        async with httpx.AsyncClient(timeout=15.0) as client:
            response = await client.get(f"{TP_API_BASE}/users/v3/user", headers=headers)
            if response.status_code == 200:
                user_data = response.json().get("user", {})
                is_premium = user_data.get("settings", {}).get("account", {}).get("isPremium", False)

        return {
            "athlete_id": TPClient._cached_athlete_id,
            "name": TPClient._cached_name,
            "email": TPClient._cached_email,
            "account_type": "premium" if is_premium else "basic",
        }

    async def get_settings(self) -> dict[str, Any]:
        """Fetch athlete settings (zones, units)."""
        athlete_id = await self.ensure_athlete_id()
        headers = await self._get_auth_headers()
        endpoint = f"{TP_API_BASE}/fitness/v1/athletes/{athlete_id}/settings"
        async with httpx.AsyncClient(timeout=15.0) as client:
            logger.info("Fetching athlete settings...")
            response = await client.get(endpoint, headers=headers)
            if response.status_code != 200:
                raise ValueError(f"Failed to fetch athlete settings: HTTP {response.status_code}")
            return response.json()

    async def get_workouts(
        self, start_date: str, end_date: str, workout_filter: str = "all"
    ) -> dict[str, Any]:
        """Fetch workouts within a date range."""
        athlete_id = await self.ensure_athlete_id()
        headers = await self._get_auth_headers()

        endpoint = f"{TP_API_BASE}/fitness/v6/athletes/{athlete_id}/workouts/{start_date}/{end_date}"
        async with httpx.AsyncClient(timeout=20.0) as client:
            logger.info("Fetching workouts from %s to %s...", start_date, end_date)
            response = await client.get(endpoint, headers=headers)
            if response.status_code != 200:
                return {
                    "isError": True,
                    "error_code": "API_ERROR",
                    "message": f"Failed to get workouts: HTTP {response.status_code} - {response.text}",
                }

            data = response.json()
            workouts = data if isinstance(data, list) else []

            workout_dicts = []
            for w in workouts:
                w_id = w.get("workoutId")
                w_day = w.get("workoutDay", "")
                if "T" in w_day:
                    w_day = w_day.split("T")[0]

                title = w.get("title")
                sport = w.get("workoutTypeFamilyId")
                duration_planned = w.get("totalTimePlanned")
                duration_actual = w.get("totalTime")
                tss_planned = w.get("tssPlanned")
                tss_actual = w.get("tssActual")
                tss = tss_actual if tss_actual is not None else tss_planned

                # Determine completion status
                is_completed = (w.get("completed") is True) or (
                    duration_actual is not None and duration_actual > 0
                )
                
                if workout_filter == "planned" and is_completed:
                    continue
                if workout_filter == "completed" and not is_completed:
                    continue

                workout_dicts.append({
                    "id": str(w_id) if w_id is not None else None,
                    "date": w_day,
                    "title": title,
                    "type": "completed" if is_completed else "planned",
                    "sport": sport,
                    "duration_planned": duration_planned,
                    "duration_actual": duration_actual,
                    "distance_planned_km": (w.get("distancePlanned") / 1000.0)
                    if w.get("distancePlanned") is not None
                    else None,
                    "distance_actual_km": (w.get("distance") / 1000.0)
                    if w.get("distance") is not None
                    else None,
                    "tss": tss,
                    "tss_planned": tss_planned,
                    "tss_actual": tss_actual,
                    "description": w.get("description"),
                })

            return {
                "workouts": workout_dicts,
                "count": len(workout_dicts),
                "date_range": {"start": start_date, "end": end_date},
            }

    async def get_fitness(
        self,
        days: int = 90,
        start_date: str | None = None,
        end_date: str | None = None,
        atl_constant: int = 7,
        ctl_constant: int = 42,
    ) -> dict[str, Any]:
        """Fetch fitness/fatigue/form data (CTL, ATL, TSB)."""
        athlete_id = await self.ensure_athlete_id()
        headers = await self._get_auth_headers()

        if start_date and end_date:
            query_start = start_date
            query_end = end_date
            query_days = (
                datetime.strptime(end_date, "%Y-%m-%d") - datetime.strptime(start_date, "%Y-%m-%d")
            ).days
        else:
            query_end_dt = date.today()
            query_start_dt = query_end_dt - timedelta(days=days)
            query_start = query_start_dt.isoformat()
            query_end = query_end_dt.isoformat()
            query_days = days

        endpoint = f"{TP_API_BASE}/fitness/v1/athletes/{athlete_id}/reporting/performancedata/{query_start}/{query_end}"
        body = {
            "atlConstant": atl_constant,
            "atlStart": 0,
            "ctlConstant": ctl_constant,
            "ctlStart": 0,
            "workoutTypes": [],
        }

        async with httpx.AsyncClient(timeout=20.0) as client:
            logger.info("Fetching fitness data from %s to %s...", query_start, query_end)
            response = await client.post(endpoint, json=body, headers=headers)
            if response.status_code != 200:
                return {
                    "isError": True,
                    "error_code": "API_ERROR",
                    "message": f"Failed to get fitness data: HTTP {response.status_code} - {response.text}",
                }

            data = response.json()
            daily_data = []
            for entry in data:
                workout_day = entry.get("workoutDay", "")
                if "T" in workout_day:
                    workout_day = workout_day.split("T")[0]
                daily_data.append({
                    "date": workout_day,
                    "tss": entry.get("tssActual", 0),
                    "ctl": round(entry.get("ctl", 0), 1),
                    "atl": round(entry.get("atl", 0), 1),
                    "tsb": round(entry.get("tsb", 0), 1),
                })

            current = None
            if daily_data:
                latest = daily_data[-1]
                tsb = latest["tsb"]
                if tsb > 25:
                    status = "Very Fresh (detraining risk)"
                elif tsb > 10:
                    status = "Fresh (race ready)"
                elif tsb > 0:
                    status = "Neutral (normal training)"
                elif tsb > -10:
                    status = "Tired (absorbing training)"
                elif tsb > -25:
                    status = "Very Tired (high fatigue)"
                else:
                    status = "Exhausted (overreaching risk)"

                current = {
                    "ctl": latest["ctl"],
                    "atl": latest["atl"],
                    "tsb": latest["tsb"],
                    "fitness_status": status,
                }

            return {
                "start_date": query_start,
                "end_date": query_end,
                "days": query_days,
                "current": current,
                "daily_data": daily_data,
            }

    async def get_weekly_summary(self, week_of: str | None = None) -> dict[str, Any]:
        """Fetch weekly summary of workouts and fitness."""
        if week_of:
            try:
                ref_date = datetime.strptime(week_of, "%Y-%m-%d").date()
            except ValueError:
                return {
                    "isError": True,
                    "error_code": "VALIDATION_ERROR",
                    "message": "Invalid date format. Expected YYYY-MM-DD.",
                }
        else:
            ref_date = date.today()

        # Monday to Sunday bounds
        monday = ref_date - timedelta(days=ref_date.weekday())
        sunday = monday + timedelta(days=6)

        monday_str = monday.isoformat()
        sunday_str = sunday.isoformat()

        logger.info("Generating weekly summary for week of %s (%s to %s)...", ref_date, monday_str, sunday_str)
        workouts_task = self.get_workouts(monday_str, sunday_str, "all")
        fitness_task = self.get_fitness(start_date=monday_str, end_date=sunday_str)

        workouts_result, fitness_result = await asyncio.gather(workouts_task, fitness_task)

        total_tss = 0.0
        total_duration_hours = 0.0
        workout_count = 0

        if not workouts_result.get("isError"):
            for w in workouts_result.get("workouts", []):
                workout_count += 1
                tss = w.get("tss")
                if tss is not None:
                    total_tss += tss
                dur = w.get("duration_actual") or w.get("duration_planned")
                if dur is not None:
                    # In TrainingPeaks API, totalTime/totalTimePlanned is already in fractional hours.
                    total_duration_hours += dur


        end_of_week_fitness = None
        if not fitness_result.get("isError"):
            daily_data = fitness_result.get("daily_data", [])
            if daily_data:
                end_of_week_fitness = daily_data[-1]

        return {
            "week": {"start": monday_str, "end": sunday_str},
            "workouts": workouts_result.get("workouts", []) if not workouts_result.get("isError") else [],
            "workout_count": workout_count,
            "total_tss": round(total_tss, 1),
            "total_duration_hours": round(total_duration_hours, 2),
            "fitness": end_of_week_fitness,
        }

    async def create_workout(
        self,
        date_str: str,
        sport: str,
        title: str,
        duration_minutes: float | None = None,
        distance_km: float | None = None,
        tss_planned: float | None = None,
        description: str | None = None,
        structure: dict[str, Any] | str | None = None,
    ) -> dict[str, Any]:
        """Create a planned workout on TrainingPeaks calendar."""
        athlete_id = await self.ensure_athlete_id()
        headers = await self._get_auth_headers()

        if sport not in SPORT_TYPE_MAP:
            return {
                "isError": True,
                "error_code": "VALIDATION_ERROR",
                "message": f"Invalid sport type: '{sport}'. Valid types are: {', '.join(SPORT_TYPE_MAP.keys())}",
            }
        
        family_id, type_id = SPORT_TYPE_MAP[sport]

        # Parse date and time
        if "T" in date_str:
            try:
                dt = datetime.fromisoformat(date_str)
                workout_day = f"{dt.date().isoformat()}T00:00:00"
                start_time_planned = dt.isoformat(timespec="seconds")
            except ValueError:
                workout_day = f"{date_str.split('T')[0]}T00:00:00"
                start_time_planned = None
        else:
            workout_day = f"{date_str}T00:00:00"
            start_time_planned = None

        # Build structure if provided
        wire_structure = None
        computed_duration = None
        computed_tss = None
        computed_if = None
        
        if structure:
            if isinstance(structure, str):
                import json
                try:
                    structure_data = json.loads(structure)
                except ValueError as e:
                    return {
                        "isError": True,
                        "error_code": "VALIDATION_ERROR",
                        "message": f"Invalid JSON in structure: {e}"
                    }
            else:
                structure_data = structure

            # Auto-detect intensity metric based on sport if not explicitly provided
            if isinstance(structure_data, dict) and "primaryIntensityMetric" not in structure_data:
                if sport == "Run":
                    structure_data["primaryIntensityMetric"] = "percentOfThresholdPace"
                elif sport in ("Bike", "MtnBike"):
                    structure_data["primaryIntensityMetric"] = "percentOfFtp"

            # Convert raw running pace targets to percentages of threshold speed
            if sport == "Run" and isinstance(structure_data, dict):
                try:
                    settings = await self.get_settings()
                    units = settings.get("units", 2)
                    threshold_speed = 3.92157
                    speed_zones = settings.get("speedZones", [])
                    for zone in speed_zones:
                        if zone.get("workoutTypeId") == 0:
                            threshold_speed = zone.get("threshold", threshold_speed)
                            break
                    logger.info("Pace conversion: running threshold speed: %s m/s, units: %s", threshold_speed, units)
                    structure_data = convert_paces_to_percentages(structure_data, threshold_speed, units)
                except Exception as ex:
                    logger.warning("Failed to fetch settings for running pace-to-percentage conversion: %s. Using default 3.92 m/s.", ex)
                    structure_data = convert_paces_to_percentages(structure_data, 3.92157, 2)

            try:
                normalized_structure = normalize_structure(structure_data)
                struct_res = build_wire_structure(normalized_structure)
                wire_structure = struct_res["structure"]
                computed_duration = struct_res["duration_minutes"]
                computed_tss = struct_res["tss"]
                computed_if = struct_res["intensity_factor"]
            except Exception as e:
                return {
                    "isError": True,
                    "error_code": "VALIDATION_ERROR",
                    "message": f"Failed to build structured workout: {e}"
                }

        effective_duration = duration_minutes if duration_minutes is not None else computed_duration
        effective_tss = tss_planned if tss_planned is not None else computed_tss
        effective_if = computed_if if tss_planned is None else None

        payload = {
            "athleteId": athlete_id,
            "workoutDay": workout_day,
            "workoutTypeFamilyId": family_id,
            "workoutTypeValueId": type_id,
            "title": title,
        }

        if start_time_planned:
            payload["startTimePlanned"] = start_time_planned
        if effective_duration is not None:
            payload["totalTimePlanned"] = effective_duration / 60.0
        if distance_km is not None:
            payload["distancePlanned"] = distance_km * 1000.0
        if effective_tss is not None:
            payload["tssPlanned"] = effective_tss
        if effective_if is not None:
            payload["ifPlanned"] = effective_if
        if wire_structure is not None:
            import json
            payload["structure"] = json.dumps(wire_structure)
        if description is not None:
            payload["description"] = description


        endpoint = f"{TP_API_BASE}/fitness/v6/athletes/{athlete_id}/workouts"
        async with httpx.AsyncClient(timeout=20.0) as client:
            logger.info("Creating workout '%s' on %s...", title, date_str)
            response = await client.post(endpoint, json=payload, headers=headers)
            if response.status_code not in [200, 201]:
                return {
                    "isError": True,
                    "error_code": "API_ERROR",
                    "message": f"Failed to create workout: HTTP {response.status_code} - {response.text}",
                }
            
            return {
                "success": True,
                "workout": response.json(),
            }

    async def delete_workout(self, workout_id: str) -> dict[str, Any]:
        """Delete a planned workout on TrainingPeaks calendar."""
        athlete_id = await self.ensure_athlete_id()
        headers = await self._get_auth_headers()
        endpoint = f"{TP_API_BASE}/fitness/v6/athletes/{athlete_id}/workouts/{workout_id}"
        async with httpx.AsyncClient(timeout=20.0) as client:
            logger.info("Deleting workout ID %s...", workout_id)
            response = await client.delete(endpoint, headers=headers)
            if response.status_code not in [200, 204]:
                return {
                    "isError": True,
                    "error_code": "API_ERROR",
                    "message": f"Failed to delete workout: HTTP {response.status_code} - {response.text}",
                }
            return {"success": True, "workout_id": workout_id}

    async def get_workout_comments(self, workout_id: str) -> dict[str, Any]:
        """Fetch comments for a specific workout."""
        athlete_id = await self.ensure_athlete_id()
        headers = await self._get_auth_headers()
        endpoint = f"{TP_API_BASE}/fitness/v6/athletes/{athlete_id}/workouts/{workout_id}"
        async with httpx.AsyncClient(timeout=15.0) as client:
            logger.info("Fetching comments for workout ID %s...", workout_id)
            response = await client.get(endpoint, headers=headers)
            if response.status_code != 200:
                return {
                    "isError": True,
                    "error_code": "API_ERROR",
                    "message": f"Failed to get workout details: HTTP {response.status_code} - {response.text}",
                }
            data = response.json()
            comments = data.get("workoutComments") or []
            return {
                "comments": comments,
                "count": len(comments),
            }

    async def add_workout_comment(self, workout_id: str, comment: str) -> dict[str, Any]:
        """Add a comment to a specific workout."""
        athlete_id = await self.ensure_athlete_id()
        headers = await self._get_auth_headers()
        
        # POST comment via v2 API
        post_endpoint = f"{TP_API_BASE}/fitness/v2/athletes/{athlete_id}/workouts/{workout_id}/comments"
        payload = {"value": comment.strip()}
        
        async with httpx.AsyncClient(timeout=15.0) as client:
            logger.info("Adding comment to workout ID %s...", workout_id)
            post_response = await client.post(post_endpoint, json=payload, headers=headers)
            if post_response.status_code not in [200, 201, 204]:
                return {
                    "isError": True,
                    "error_code": "API_ERROR",
                    "message": f"Failed to add comment: HTTP {post_response.status_code} - {post_response.text}",
                }
                
            # Get updated comments via v6 API
            get_endpoint = f"{TP_API_BASE}/fitness/v6/athletes/{athlete_id}/workouts/{workout_id}"
            get_response = await client.get(get_endpoint, headers=headers)
            if get_response.status_code != 200:
                return {
                    "success": True,
                    "message": "Comment added, but failed to fetch updated comment list.",
                    "comments": [],
                    "count": 0,
                    "comments_fetch_failed": True,
                }
                
            data = get_response.json()
            comments = data.get("workoutComments") or []
            return {
                "success": True,
                "message": "Comment added.",
                "comments": comments,
                "count": len(comments),
            }

# Define the server
server = Server("trainingpeaks-mcp")

# Tool metadata
TOOLS = [
    Tool(
        name="tp_get_profile",
        description="Get athlete profile information from TrainingPeaks (athlete ID, name, email, account type).",
        inputSchema={"type": "object", "properties": {}, "required": []},
    ),
    Tool(
        name="tp_get_workouts",
        description="List planned and completed workouts from TrainingPeaks in a date range (ISO format YYYY-MM-DD). Maximum range is 90 days.",
        inputSchema={
            "type": "object",
            "properties": {
                "start_date": {"type": "string", "description": "Start date (YYYY-MM-DD)"},
                "end_date": {"type": "string", "description": "End date (YYYY-MM-DD)"},
                "workout_filter": {
                    "type": "string",
                    "enum": ["all", "planned", "completed"],
                    "description": "Filter by status: all, planned, or completed",
                    "default": "all",
                },
            },
            "required": ["start_date", "end_date"],
        },
    ),
    Tool(
        name="tp_get_weekly_summary",
        description="Get an aggregated weekly view of TrainingPeaks workouts and fitness metrics (CTL, ATL, TSB) for a specific week.",
        inputSchema={
            "type": "object",
            "properties": {
                "week_of": {
                    "type": "string",
                    "description": "Optional date within the week (YYYY-MM-DD). Defaults to today's week.",
                }
            },
            "required": [],
        },
    ),
    Tool(
        name="tp_get_fitness",
        description="Get historical and current TrainingPeaks fitness, fatigue, and form metrics (CTL, ATL, TSB).",
        inputSchema={
            "type": "object",
            "properties": {
                "days": {
                    "type": "integer",
                    "description": "Days of history to fetch (default 90). Ignored if start_date/end_date are provided.",
                    "default": 90,
                },
                "start_date": {
                    "type": "string",
                    "description": "Optional start date (YYYY-MM-DD) for historical queries",
                },
                "end_date": {
                    "type": "string",
                    "description": "Optional end date (YYYY-MM-DD) for historical queries",
                },
            },
            "required": [],
        },
    ),
    Tool(
        name="tp_create_workout",

        description="Create a planned TrainingPeaks workout on a specific date (YYYY-MM-DD or YYYY-MM-DDTHH:MM:SS) with optional planned duration, distance, TSS, and description.",
        inputSchema={
            "type": "object",
            "properties": {
                "date_str": {
                    "type": "string",
                    "description": "Workout planned date (YYYY-MM-DD or YYYY-MM-DDTHH:MM:SS for planned start time)",
                },
                "sport": {
                    "type": "string",
                    "enum": [
                        "Swim",
                        "Bike",
                        "Run",
                        "Brick",
                        "Crosstrain",
                        "Race",
                        "DayOff",
                        "MtnBike",
                        "Strength",
                        "Custom",
                        "XCSki",
                        "Rowing",
                        "Walk",
                        "Other",
                    ],
                    "description": "Sport type",
                },
                "title": {
                    "type": "string",
                    "description": "Workout title",
                },
                "duration_minutes": {
                    "type": "number",
                    "description": "Optional planned duration in minutes",
                },
                "distance_km": {
                    "type": "number",
                    "description": "Optional planned distance in kilometers",
                },
                "tss_planned": {
                    "type": "number",
                    "description": "Optional planned Training Stress Score (TSS)",
                },
                "description": {
                    "type": "string",
                    "description": "Optional planned workout description",
                },
                 "structure": {
                    "type": "object",
                    "description": (
                        "Optional interval structure as a JSON object. "
                        "Structure format: {'primaryIntensityMetric': 'percentOfThresholdPace'|'percentOfFtp', "
                        "'steps': [{'name': 'Warm Up', 'duration_seconds': 600, 'intensity_min': 50, 'intensity_max': 60, 'intensityClass': 'warmUp'}, "
                        "{'type': 'repetition', 'reps': 4, 'steps': ["
                        "{'name': 'Active Block', 'duration_seconds': 300, 'intensity_min': 88, 'intensity_max': 93, 'intensityClass': 'active'}, "
                        "{'name': 'Recovery', 'duration_seconds': 120, 'intensity_min': 50, 'intensity_max': 60, 'intensityClass': 'rest'}"
                        "]}]}. For Run (running) workouts, default is 'percentOfThresholdPace' (Pace). For Bike/MtnBike (cycling) workouts, default is 'percentOfFtp' (Power/Watts)."
                    ),
                },
            },
            "required": ["date_str", "sport", "title"],

        },
    ),
    Tool(
        name="tp_delete_workout",
        description="Delete a planned workout from TrainingPeaks calendar by its workout ID.",
        inputSchema={
            "type": "object",
            "properties": {
                "workout_id": {
                    "type": "string",
                    "description": "The numeric ID of the workout to delete.",
                }
            },
            "required": ["workout_id"],
        },
    ),
    Tool(
        name="tp_get_workout_comments",
        description="Get comments associated with a specific workout by its workout ID.",
        inputSchema={
            "type": "object",
            "properties": {
                "workout_id": {
                    "type": "string",
                    "description": "The numeric ID of the workout.",
                }
            },
            "required": ["workout_id"],
        },
    ),
    Tool(
        name="tp_add_workout_comment",
        description="Add a new text comment to a specific workout by its workout ID.",
        inputSchema={
            "type": "object",
            "properties": {
                "workout_id": {
                    "type": "string",
                    "description": "The numeric ID of the workout.",
                },
                "comment": {
                    "type": "string",
                    "description": "The comment text to add.",
                }
            },
            "required": ["workout_id", "comment"],
        },
    ),
]


# Client singleton
tp_client = TPClient()

@server.list_tools()
async def list_tools() -> list[Tool]:
    """List available tools."""
    return TOOLS

@server.call_tool()
async def call_tool(name: str, arguments: dict[str, Any]) -> list[TextContent]:
    """Handle tool calls."""
    logger.info("Tool call: %s with args: %s", name, arguments)

    try:
        if name == "tp_get_profile":
            result = await tp_client.get_profile()
        elif name == "tp_get_workouts":
            result = await tp_client.get_workouts(
                start_date=arguments["start_date"],
                end_date=arguments["end_date"],
                workout_filter=arguments.get("type", arguments.get("workout_filter", "all")),
            )

        elif name == "tp_get_weekly_summary":
            result = await tp_client.get_weekly_summary(
                week_of=arguments.get("week_of"),
            )
        elif name == "tp_get_fitness":
            result = await tp_client.get_fitness(
                days=arguments.get("days", 90),
                start_date=arguments.get("start_date"),
                end_date=arguments.get("end_date"),
            )
        elif name == "tp_create_workout":
            result = await tp_client.create_workout(
                date_str=arguments["date_str"],
                sport=arguments["sport"],
                title=arguments["title"],
                duration_minutes=arguments.get("duration_minutes"),
                distance_km=arguments.get("distance_km"),
                tss_planned=arguments.get("tss_planned"),
                description=arguments.get("description"),
                structure=arguments.get("structure"),
            )
        elif name == "tp_delete_workout":
            result = await tp_client.delete_workout(
                workout_id=arguments["workout_id"],
            )
        elif name == "tp_get_workout_comments":
            result = await tp_client.get_workout_comments(
                workout_id=arguments["workout_id"],
            )
        elif name == "tp_add_workout_comment":
            result = await tp_client.add_workout_comment(
                workout_id=arguments["workout_id"],
                comment=arguments["comment"],
            )


        else:
            result = {
                "isError": True,
                "error_code": "UNKNOWN_TOOL",
                "message": f"Unknown tool: {name}",
            }

        return [TextContent(type="text", text=import_json_dumps(result))]

    except Exception as e:
        logger.exception("Error executing tool %s", name)
        error_result = {
            "isError": True,
            "error_code": "API_ERROR",
            "message": str(e),
        }
        return [TextContent(type="text", text=import_json_dumps(error_result))]

def import_json_dumps(data: Any) -> str:
    import json
    return json.dumps(data, indent=2)

async def run_server_async() -> None:
    """Run the MCP server (async)."""
    logger.info("Starting TrainingPeaks MCP Server (from scratch)")
    
    async with stdio_server() as (read_stream, write_stream):
        await server.run(
            read_stream,
            write_stream,
            server.create_initialization_options(),
        )

def run_server() -> int:
    """Run the MCP server (entry point)."""
    try:
        asyncio.run(run_server_async())
        return 0
    except KeyboardInterrupt:
        logger.info("Server stopped by user")
        return 0
    except Exception:
        logger.exception("Server error occurred")
        return 1
