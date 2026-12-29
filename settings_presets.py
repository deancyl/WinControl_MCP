"""Plain-language categories, preset options, and round-trip matchers for WinControl_MCP Settings UI."""

from __future__ import annotations

from typing import Any

CUSTOM_LABEL = "自定义"
SCENE_CUSTOM_LABEL = "我自己调"

# Hard safety contract: scene presets may NEVER touch credentials, domains,
# whitelisted folders, or machine-specific executable/output paths.
FORBIDDEN_SCENE_KEYS: frozenset[str] = frozenset({
    "tunnel_mode",
    "tunnel_meta",
    "public_url",
    "bearer_token",
    "cloudflare_tunnel_token",
    "allowed_roots",
    "default_root",
    "vision_api_key",
    "vision_base_url",
    "vision_model",
    "vision_provider",
    "chrome_path",
    "adb_path",
    "rg_path",
    "image_output_dir",
    "redaction_allow_paths",
    "accounts",
    "video_engine",
    "flow_video_model",
    "flow_video_max_credits",
    "flow_video_confirm_before_spend",
})

# Left navigation categories (6 short, non-scrolling pages)
SETTINGS_CATEGORIES: list[tuple[str, str, str]] = [
    ("conn", "连接与密码", "连上 Gemini 网页需要的地址、口令和自动重连"),
    ("safety", "文件夹与安全", "AI 能碰哪些文件夹、哪些程序免弹窗、遮住敏感信息"),
    ("delegate", "让 Gemini 帮忙", "平时怎么配合、优先用哪个模型、等多久算超时"),
    ("media", "画图、视频与看图", "画图与视频引擎、图片存哪、防太快间隔、怎么看懂截图和图片"),
    ("beta", "自动多轮配合", "两边 AI 自动来回配合干活（测试功能，默认关）"),
    ("tools", "辅助工具", "手机连接 / 搜文件工具位置和常用数据文件夹"),
]

# Friendly short explanation for each common command checkbox
TOOL_PLAIN_LABELS: dict[str, str] = {
    "py": "py（Python 启动）",
    "python": "python（运行脚本）",
    "git": "git（代码版本）",
    "rg": "rg（搜文件内容）",
    "ffmpeg": "ffmpeg（处理视频）",
    "ffprobe": "ffprobe（看视频信息）",
    "adb": "adb（连手机调试）",
    "dotnet": "dotnet（.NET 开发）",
    "cargo": "cargo（Rust 开发）",
}

# Global "one-click habit" presets (reversible behavior knobs ONLY)
SCENE_PRESETS: dict[str, dict[str, Any]] = {
    "daily": {
        "label": "日常省心（推荐）",
        "desc": "断网自动重连、自动遮住密码、画图存高清原图、等待时间适中。",
        "values": {
            "tunnel_watchdog_enabled": True,
            "auto_temp_pass": True,
            "redaction_enabled": True,
            "max_sync_timeout_sec": 45,
            "max_output_chars": 8000,
            "human_grace_sec": 120,
            "idle_timeout_sec": 90,
            "task_idle_timeout_sec": 150,
            "image_prefer_full_size": True,
            "image_timeout_sec": 180,
            "media_min_global_stagger_sec": 12,
            "media_min_account_interval_sec": 25,
            "image_min_px": 0,
            "image_degraded_retry": 0,
            "flow_batch_reuse_tab": True,
        },
    },
    "safe": {
        "label": "更谨慎更安全",
        "desc": "关闭自动允许当前文件夹，只访问你手动添加的文件夹，等待时间收短。",
        "values": {
            "tunnel_watchdog_enabled": True,
            "auto_temp_pass": False,
            "redaction_enabled": True,
            "max_sync_timeout_sec": 30,
            "max_output_chars": 4000,
            "human_grace_sec": 60,
            "idle_timeout_sec": 60,
            "task_idle_timeout_sec": 90,
            "image_prefer_full_size": True,
            "image_timeout_sec": 180,
            "media_min_global_stagger_sec": 12,
            "media_min_account_interval_sec": 25,
            "image_min_px": 0,
            "image_degraded_retry": 0,
            "flow_batch_reuse_tab": True,
        },
    },
    "media": {
        "label": "适合画图",
        "desc": "优先存高清原图，多等一会儿出图，两次画图间隔放慢一点更稳妥。",
        "values": {
            "tunnel_watchdog_enabled": True,
            "auto_temp_pass": True,
            "redaction_enabled": True,
            "max_sync_timeout_sec": 45,
            "max_output_chars": 8000,
            "human_grace_sec": 120,
            "idle_timeout_sec": 120,
            "task_idle_timeout_sec": 180,
            "image_prefer_full_size": True,
            "image_timeout_sec": 240,
            "media_min_global_stagger_sec": 18,
            "media_min_account_interval_sec": 40,
            "image_min_px": 0,
            "image_degraded_retry": 0,
            "flow_batch_reuse_tab": True,
        },
    },
    "big_project": {
        "label": "适合大项目",
        "desc": "允许一次返回更多文字，复杂任务多等一会儿，不轻易判超时。",
        "values": {
            "tunnel_watchdog_enabled": True,
            "auto_temp_pass": True,
            "redaction_enabled": True,
            "max_sync_timeout_sec": 60,
            "max_output_chars": 16000,
            "human_grace_sec": 240,
            "idle_timeout_sec": 150,
            "task_idle_timeout_sec": 240,
            "image_prefer_full_size": True,
            "image_timeout_sec": 180,
            "media_min_global_stagger_sec": 12,
            "media_min_account_interval_sec": 25,
            "image_min_px": 0,
            "image_degraded_retry": 0,
            "flow_batch_reuse_tab": True,
        },
    },
    "omni_media": {
        "label": "全能多媒体模式（长文 + 批量原图）",
        "desc": "长文排版与批量出图兼顾：后台静默运行、优先 2K 原图、自动拦截模糊缩略图重试，批量出图复用单个后台标签页。",
        "values": {
            "tunnel_watchdog_enabled": True,
            "auto_temp_pass": True,
            "redaction_enabled": True,
            "max_sync_timeout_sec": 60,
            "max_output_chars": 16000,
            "human_grace_sec": 180,
            "idle_timeout_sec": 150,
            "task_idle_timeout_sec": 240,
            "image_prefer_full_size": True,
            "image_timeout_sec": 240,
            "media_min_global_stagger_sec": 12,
            "media_min_account_interval_sec": 25,
            "image_min_px": 1024,
            "image_degraded_retry": 1,
            "flow_batch_reuse_tab": True,
        },
    },
}

# Plain-language labels for delegate.default_session_preset
SESSION_PRESET_PLAIN: dict[str, dict[str, str]] = {
    "balanced": {
        "label": "自动切换 Chat / Task（推荐）",
        "desc": "日常问题用普通对话，发附件或改大项目时自动换成多步任务，快和稳都兼顾。",
    },
    "chat_high": {
        "label": "仅用深度聊天 · Chat（省 Task 额度）",
        "desc": "一直走普通深度聊天，不主动花稀缺的多步任务次数。",
    },
    "task_neon": {
        "label": "优先多步任务 · Task（满额退回 Chat）",
        "desc": "让 Gemini 自己多步规划完成；用不了或满额时，自动退回普通聊天。",
    },
    "chat_fast": {
        "label": "快速问答 · Chat Fast（轻量任务）",
        "desc": "适合轻量快问快答，省时间省额度；复杂事建议换回「自动切换 Chat / Task」。",
    },
}

# Program allowlist presets (for "白名单命令" security level)
L2_PRESETS: dict[str, list[str]] = {
    "常用开发工具（推荐）": ["py", "python", "git", "rg", "ffmpeg", "ffprobe", "adb", "dotnet", "cargo"],
    "只写代码": ["py", "python", "git", "rg"],
    "剪视频做音频": ["py", "python", "git", "rg", "ffmpeg", "ffprobe"],
    "连手机调试": ["py", "python", "git", "rg", "adb"],
}

# Single-operation timeout presets (max_sync_timeout_sec)
SYNC_TIMEOUT_PRESETS: dict[str, int] = {
    "30 秒（快）": 30,
    "45 秒（推荐）": 45,
    "60 秒（宽松）": 60,
}

# Max output chars presets (max_output_chars)
OUTPUT_CHAR_PRESETS: dict[str, int] = {
    "4000 字（简短）": 4000,
    "8000 字（推荐）": 8000,
    "16000 字（长报告）": 16000,
    "32000 字（超长）": 32000,
}

# Gemini model fallback order presets
MODEL_ORDER_PRESETS: dict[str, list[str]] = {
    "强模型优先 · Neon → Helium → Carbon（推荐）": ["Neon", "Helium", "Carbon", "Hydrogen", "Auto"],
    "速度优先 · Carbon → Hydrogen → Neon": ["Carbon", "Hydrogen", "Helium", "Neon", "Auto"],
    "仅用强模型 · 不回退 Auto": ["Neon", "Helium", "Carbon", "Hydrogen"],
    "自动挑选 · Auto 优先": ["Auto", "Neon", "Helium"],
}

# Wait/stall timeout presets (human_grace_sec, idle_timeout_sec, task_idle_timeout_sec)
DELEGATE_TIMEOUT_PRESETS: dict[str, tuple[int, int, int]] = {
    "标准 · 聊 90s / Task 150s（推荐）": (120, 90, 150),
    "宽松 · 聊 150s / Task 240s（大项目）": (240, 150, 240),
    "快速止损 · 聊 60s / Task 90s": (60, 60, 90),
}

# Image generation pacing presets (image_timeout_sec, global_stagger_sec, account_interval_sec)
IMAGE_PACING_PRESETS: dict[str, tuple[int, int, int]] = {
    "稳妥 · 超时 180s / 间隔 12–25s（推荐）": (180, 12, 25),
    "大批量 · 超时 240s / 间隔 18–40s": (240, 18, 40),
    "快速试画 · 超时 120s / 间隔 6–12s": (120, 6, 12),
}

# Beta multi-round loop presets (max_rounds, max_evidence_rounds)
BETA_LOOP_PRESETS: dict[str, tuple[int, int]] = {
    "简单核对（最多 2 轮）": (2, 1),
    "标准推荐（最多 3 轮）": (3, 2),
    "仔细磨一遍（最多 5 轮）": (5, 3),
    "深度打磨（最多 10 轮）": (10, 4),
    "长程攻坚（最多 20 轮）": (20, 6),
}

BETA_LOOP_ROLE_MODES: dict[str, str] = {
    "web_readonly": "稳妥审查（网页端只出主意，本地 AI 改代码）",
    "web_lead": "省额主力（网页端改副本并自测，本地只验收）",
}
BETA_LOOP_ROLE_LABEL_TO_CODE: dict[str, str] = {v: k for k, v in BETA_LOOP_ROLE_MODES.items()}

# Plain-language image / video engine options (v0.5.7 dual-engine)
IMAGE_ENGINE_PRESETS: dict[str, str] = {
    "flow_first": "Google Flow 优先 · 0 积分不占对话额度，失败自动回退 Gemini（推荐）",
    "gemini_web": "Gemini 网页版 · 适合连续对话改图，消耗 5h 算力窗口",
    "flow_only": "仅用 Google Flow · 0 积分，不可用时不回退",
}
IMAGE_ENGINE_LABEL_TO_CODE: dict[str, str] = {v: k for k, v in IMAGE_ENGINE_PRESETS.items()}

VIDEO_ENGINE_PRESETS: dict[str, str] = {
    "gemini_web_first": "Gemini 网页版优先 · 0 积分，受 5h 算力窗口限制（约 3–5 条/窗）",
    "off": "暂不启用自动生视频（防误耗额度/积分）",
    "flow": "Google Flow · 消耗官方积分，支持首尾帧与更稳出片",
}
VIDEO_ENGINE_LABEL_TO_CODE: dict[str, str] = {v: k for k, v in VIDEO_ENGINE_PRESETS.items()}

FLOW_VIDEO_MODEL_PRESETS: dict[str, str] = {
    "veo_3_1_lite": "Veo 3.1 - Lite · 720p（参考 ~10 积分/条，Ultra ~5）",
    "omni_1_2_flash_720p": "Omni 1.2 Flash · 720p 8s（参考 ~24 积分/条）",
    "omni_1_2_flash_360p": "Omni 1.2 Flash · 360p 8s（参考 ~8 积分/条）",
}
FLOW_VIDEO_MODEL_LABEL_TO_CODE: dict[str, str] = {v: k for k, v in FLOW_VIDEO_MODEL_PRESETS.items()}

# Plain-language vision options
VISION_PLAIN_MODES: dict[str, str] = {
    "ocr": "免费离线识字（推荐）",
    "off": "不额外识字，直接看原图",
    "ollama": "用本机 Ollama 看图",
    "gemini": "用云端 Gemini 看图（要填 Key）",
}
VISION_PLAIN_LABEL_TO_CODE: dict[str, str] = {v: k for k, v in VISION_PLAIN_MODES.items()}


def match_scene_preset(values: dict[str, Any]) -> str:
    """Return matching scene preset label, or SCENE_CUSTOM_LABEL if customized."""
    for info in SCENE_PRESETS.values():
        target = info["values"]
        if all(values.get(k) == v for k, v in target.items()):
            return str(info["label"])
    return SCENE_CUSTOM_LABEL


def find_scene_key_by_label(label: str) -> str:
    for key, info in SCENE_PRESETS.items():
        if info["label"] == label:
            return key
    return ""


def match_l2_preset(tools: list[str]) -> str:
    norm = {str(x).strip().lower() for x in tools if str(x).strip()}
    for label, preset_list in L2_PRESETS.items():
        if norm == {x.lower() for x in preset_list}:
            return label
    return CUSTOM_LABEL


def match_numeric_preset(presets: dict[str, int], value: int) -> str:
    for label, target in presets.items():
        if int(value) == int(target):
            return label
    return CUSTOM_LABEL


def match_model_preset(cands: list[str]) -> str:
    norm = [str(x).strip().lower() for x in cands if str(x).strip()]
    for label, preset_list in MODEL_ORDER_PRESETS.items():
        if norm == [x.lower() for x in preset_list]:
            return label
    return CUSTOM_LABEL


def match_tuple_preset(presets: dict[str, tuple[int, ...]], values: tuple[int, ...]) -> str:
    for label, target in presets.items():
        if tuple(int(x) for x in values) == tuple(int(x) for x in target):
            return label
    return CUSTOM_LABEL
