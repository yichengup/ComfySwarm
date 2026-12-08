"""The panel's own settings, one file per ComfyUI instance.

The API key lives here rather than in the browser, so every browser that opens the panel
uses the same key without pasting it again, and clearing browser storage loses nothing.
"""

from __future__ import annotations

import json
import os

BASE_URL = "https://api.deepseek.com/anthropic"
MODELS_URL = "https://api.deepseek.com/models"


def load(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def save(path: str, data: dict) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
