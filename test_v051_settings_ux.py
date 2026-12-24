"""Offline unit tests for WinControl_MCP settings_presets module (pure data & round-trip matchers)."""

from __future__ import annotations

import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR))

import settings_presets

PASS = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS
    if not cond:
        raise AssertionError(f"FAIL [{name}]: {detail}")
    PASS += 1
    print(f"  [PASS] {name}")


def main() -> None:
    print("=== WinControl_MCP Settings Presets Unit Tests ===")
    check("six_settings_categories", len(settings_presets.SETTINGS_CATEGORIES) == 6)

    for skey, sdef in settings_presets.SCENE_PRESETS.items():
        overlap = set(sdef["values"].keys()) & settings_presets.FORBIDDEN_SCENE_KEYS
        check(f"scene_{skey}_no_forbidden_keys", not overlap, f"overlap={overlap}")
        check(f"scene_{skey}_round_trip", settings_presets.match_scene_preset(sdef["values"]) == sdef["label"])
    custom_vals = dict(settings_presets.SCENE_PRESETS["daily"]["values"])
    custom_vals["max_output_chars"] = 12345
    check("scene_custom_fallback", settings_presets.match_scene_preset(custom_vals) == settings_presets.SCENE_CUSTOM_LABEL)

    for lbl, lst in settings_presets.L2_PRESETS.items():
        check(f"l2_rt_{lbl}", settings_presets.match_l2_preset(lst) == lbl)
    check("l2_custom", settings_presets.match_l2_preset(["git", "godot"]) == settings_presets.CUSTOM_LABEL)

    for lbl, val in settings_presets.SYNC_TIMEOUT_PRESETS.items():
        check(f"sync_to_rt_{val}", settings_presets.match_numeric_preset(settings_presets.SYNC_TIMEOUT_PRESETS, val) == lbl)
    check("sync_to_custom", settings_presets.match_numeric_preset(settings_presets.SYNC_TIMEOUT_PRESETS, 37) == settings_presets.CUSTOM_LABEL)

    for lbl, val in settings_presets.OUTPUT_CHAR_PRESETS.items():
        check(f"max_out_rt_{val}", settings_presets.match_numeric_preset(settings_presets.OUTPUT_CHAR_PRESETS, val) == lbl)
    check("max_out_custom", settings_presets.match_numeric_preset(settings_presets.OUTPUT_CHAR_PRESETS, 9999) == settings_presets.CUSTOM_LABEL)

    for lbl, lst in settings_presets.MODEL_ORDER_PRESETS.items():
        check(f"model_rt_{lbl}", settings_presets.match_model_preset(lst) == lbl)
    check("model_custom", settings_presets.match_model_preset(["Neon", "Auto"]) == settings_presets.CUSTOM_LABEL)

    for lbl, tup in settings_presets.DELEGATE_TIMEOUT_PRESETS.items():
        check(f"del_to_rt_{tup}", settings_presets.match_tuple_preset(settings_presets.DELEGATE_TIMEOUT_PRESETS, tup) == lbl)
    check("del_to_custom", settings_presets.match_tuple_preset(settings_presets.DELEGATE_TIMEOUT_PRESETS, (100, 80, 140)) == settings_presets.CUSTOM_LABEL)

    for lbl, tup in settings_presets.IMAGE_PACING_PRESETS.items():
        check(f"img_pace_rt_{tup}", settings_presets.match_tuple_preset(settings_presets.IMAGE_PACING_PRESETS, tup) == lbl)
    check("img_pace_custom", settings_presets.match_tuple_preset(settings_presets.IMAGE_PACING_PRESETS, (150, 10, 20)) == settings_presets.CUSTOM_LABEL)

    for lbl, tup in settings_presets.BETA_LOOP_PRESETS.items():
        check(f"beta_rt_{tup}", settings_presets.match_tuple_preset(settings_presets.BETA_LOOP_PRESETS, tup) == lbl)
    check("beta_custom", settings_presets.match_tuple_preset(settings_presets.BETA_LOOP_PRESETS, (4, 1)) == settings_presets.CUSTOM_LABEL)

    print(f"\nALL {PASS} SETTINGS PRESETS CHECKS PASSED!")


if __name__ == "__main__":
    main()
