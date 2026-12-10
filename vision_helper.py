"""WinControl_MCP v0.2.15: Zero-dependency coordinate-aware Windows WinRT OCR & optional Vision API fallback.

Design invariants:
- Strictly Python stdlib (`urllib.request`, `subprocess`, `json`, `base64`, `threading`).
- Coordinate-aware OCR uses Word-level horizontal gap clustering so side-by-side buttons
  (e.g. `[OK]    [Cancel]`) split into separate clickable centers instead of one center in the gap.
- Concurrency capped via Semaphore(2), strict 8s OCR timeout, and fail-open error handling so
  screenshots are never blocked by OCR hiccups.
- API keys travel strictly in HTTP headers, redirects are blocked (`_NoRedirectHandler`), and
  all text output passes through the caller-supplied secret scrubber.
"""

from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import threading
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable

VALID_VISION_PROVIDERS: tuple[str, ...] = ("ocr", "off", "ollama", "gemini")
DEFAULT_VISION_PROVIDER = "ocr"
DEFAULT_GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
DEFAULT_GEMINI_MODEL = "gemini-2.5-flash"
DEFAULT_OLLAMA_BASE_URL = "http://127.0.0.1:11434/v1"
DEFAULT_OLLAMA_MODEL = "qwen2.5vl:7b"

DEFAULT_VISION_PROMPT = (
    "Describe this image accurately and concisely for a software engineer / desktop operator. "
    "Transcribe visible text, error messages, codes, labels, and numbers verbatim, "
    "and note key UI layout, buttons, and visual state."
)

MAX_VISION_QUESTION_CHARS = 800
MAX_VISION_OUTPUT_CHARS = 4000
MAX_OCR_ITEMS = 120
OCR_TIMEOUT_SEC = 8.0
DEFAULT_VISION_TIMEOUT_SEC = 35.0

_MODEL_SAFE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,127}$")
_ASCII_JOIN_LEFT_RE = re.compile(r"[A-Za-z0-9_)\]}.,:;!?]$")
_ASCII_JOIN_RIGHT_RE = re.compile(r"^[A-Za-z0-9_(\[{]")
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
_OCR_SEMAPHORE = threading.Semaphore(2)

# Static PowerShell script for Windows 10/11 WinRT OCR returning word-level BoundingRect JSON.
# Image path is passed strictly via WINCONTROL_OCR_IMG env var (never interpolated).
_WINDOWS_WINRT_OCR_PS = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$OutputEncoding = [System.Text.Encoding]::UTF8
$imgPath = $env:WINCONTROL_OCR_IMG
if (-not $imgPath -or -not (Test-Path -LiteralPath $imgPath)) {
    throw 'Image path not found'
}
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Storage.StorageFile, Windows.Storage, ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType=WindowsRuntime]
$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime]
$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and
    $_.GetParameters().Count -eq 1 -and
    $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
})[0]
function AwaitWinRT($WinRtTask, $ResultType) {
    $asTask = $asTaskGeneric.MakeGenericMethod($ResultType)
    $netTask = $asTask.Invoke($null, @($WinRtTask))
    $netTask.Wait(-1) | Out-Null
    $netTask.Result
}
$file = AwaitWinRT ([Windows.Storage.StorageFile]::GetFileFromPathAsync($imgPath)) ([Windows.Storage.StorageFile])
$stream = AwaitWinRT ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
$bitmap = $null
try {
    $decoder = AwaitWinRT ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
    $bitmap = AwaitWinRT ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
    $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
    if ($null -eq $engine) {
        throw 'No Windows OCR language pack available'
    }
    $res = AwaitWinRT ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
    $outLines = @()
    if ($null -ne $res -and $null -ne $res.Lines) {
        foreach ($line in $res.Lines) {
            $wordArr = @()
            if ($null -ne $line.Words) {
                foreach ($w in $line.Words) {
                    $r = $w.BoundingRect
                    $wordArr += [ordered]@{
                        t = [string]$w.Text
                        x = [math]::Round([double]$r.X, 1)
                        y = [math]::Round([double]$r.Y, 1)
                        w = [math]::Round([double]$r.Width, 1)
                        h = [math]::Round([double]$r.Height, 1)
                    }
                }
            }
            $outLines += [ordered]@{
                text = [string]$line.Text
                words = $wordArr
            }
        }
    }
    $payload = [ordered]@{
        width = [int]$bitmap.PixelWidth
        height = [int]$bitmap.PixelHeight
        lines = $outLines
    }
    Write-Output ($payload | ConvertTo-Json -Compress -Depth 5)
} finally {
    if ($null -ne $bitmap) { $bitmap.Dispose() }
    if ($null -ne $stream) { $stream.Dispose() }
}
""".strip()


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse HTTP redirects so API credentials can never leak across origins."""

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        raise urllib.error.HTTPError(req.full_url, code, f"Redirect blocked ({code})", headers, fp)


def normalize_vision_provider(raw: Any) -> str:
    val = str(raw if raw is not None else DEFAULT_VISION_PROVIDER).strip().lower()
    if val in ("", "default"):
        return DEFAULT_VISION_PROVIDER
    if val in ("off", "none", "disabled", "false", "0"):
        return "off"
    if val in ("openai", "lmstudio", "ollama"):
        return "ollama"
    if val in ("gemini", "ocr"):
        return val
    return DEFAULT_VISION_PROVIDER


def validate_vision_base_url(raw: Any) -> str:
    val = str(raw or "").strip().rstrip("/")
    if not val:
        return ""
    if any(ch in val for ch in ("\x00", "\r", "\n", "\t", " ")):
        return ""
    parsed = urllib.parse.urlparse(val)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return ""
    if parsed.username or parsed.password:
        return ""
    return val


def validate_vision_model(raw: Any) -> str:
    val = str(raw or "").strip()
    if not val or not _MODEL_SAFE_RE.fullmatch(val):
        return ""
    return val


def validate_vision_api_key(raw: Any) -> str:
    val = str(raw or "").strip()
    if not val or len(val) > 512 or any(ch in val for ch in ("\x00", "\r", "\n")):
        return ""
    return val


def _join_ocr_words(words: list[str]) -> str:
    out = ""
    for w in words:
        piece = str(w or "").strip()
        if not piece:
            continue
        if not out:
            out = piece
            continue
        if _ASCII_JOIN_LEFT_RE.search(out) and _ASCII_JOIN_RIGHT_RE.match(piece):
            out += " " + piece
        else:
            out += piece
    return out


def cluster_ocr_lines(
    lines_data: list[dict[str, Any]],
    *,
    scale_x: float = 1.0,
    scale_y: float = 1.0,
    include_coords: bool = True,
    max_items: int = MAX_OCR_ITEMS,
    max_chars: int = MAX_VISION_OUTPUT_CHARS,
) -> tuple[str, int]:
    """Split each WinRT OcrLine into horizontal word clusters to avoid merging distant buttons.

    Returns (formatted_text, cluster_count).
    """
    rendered: list[str] = []
    total_chars = 0
    cluster_count = 0

    for line in lines_data or []:
        if not isinstance(line, dict):
            continue
        raw_words = line.get("words")
        if isinstance(raw_words, dict):
            raw_words = [raw_words]
        valid_words: list[dict[str, float | str]] = []
        if isinstance(raw_words, list):
            for w in raw_words:
                if not isinstance(w, dict):
                    continue
                txt = str(w.get("t", "") or "").strip()
                if not txt:
                    continue
                try:
                    x = float(w.get("x", 0.0))
                    y = float(w.get("y", 0.0))
                    ww = max(1.0, float(w.get("w", 1.0)))
                    hh = max(1.0, float(w.get("h", 1.0)))
                except (TypeError, ValueError):
                    continue
                valid_words.append({"t": txt, "x": x, "y": y, "w": ww, "h": hh})

        if not valid_words:
            fallback_txt = str(line.get("text", "") or "").strip()
            if fallback_txt:
                entry = fallback_txt
                if total_chars + len(entry) + 1 <= max_chars and cluster_count < max_items:
                    rendered.append(entry)
                    total_chars += len(entry) + 1
                    cluster_count += 1
            continue

        valid_words.sort(key=lambda item: float(item["x"]))
        if not include_coords:
            line_txt = _join_ocr_words([str(w["t"]) for w in valid_words])
            if line_txt:
                if total_chars + len(line_txt) + 1 > max_chars or cluster_count >= max_items:
                    break
                rendered.append(line_txt)
                total_chars += len(line_txt) + 1
                cluster_count += 1
            continue

        avg_h = sum(float(w["h"]) for w in valid_words) / float(len(valid_words))
        gap_thresh = max(1.8 * avg_h, 24.0)

        clusters: list[list[dict[str, float | str]]] = [[valid_words[0]]]
        for w in valid_words[1:]:
            prev = clusters[-1][-1]
            prev_right = float(prev["x"]) + float(prev["w"])
            gap = float(w["x"]) - prev_right
            if gap > gap_thresh:
                clusters.append([w])
            else:
                clusters[-1].append(w)

        for cl in clusters:
            if cluster_count >= max_items:
                break
            txt = _join_ocr_words([str(w["t"]) for w in cl])
            if not txt:
                continue
            min_x = min(float(w["x"]) for w in cl)
            min_y = min(float(w["y"]) for w in cl)
            max_x = max(float(w["x"]) + float(w["w"]) for w in cl)
            max_y = max(float(w["y"]) + float(w["h"]) for w in cl)
            cx = int(round(((min_x + max_x) / 2.0) * scale_x))
            cy = int(round(((min_y + max_y) / 2.0) * scale_y))
            entry = f"[{cx}, {cy}] {txt}"
            if total_chars + len(entry) + 1 > max_chars:
                break
            rendered.append(entry)
            total_chars += len(entry) + 1
            cluster_count += 1

        if cluster_count >= max_items or total_chars >= max_chars:
            break

    return "\n".join(rendered), cluster_count


def run_winrt_ocr(
    image_path: Path,
    *,
    include_coords: bool = True,
    scale_x: float = 1.0,
    scale_y: float = 1.0,
    timeout_sec: float = OCR_TIMEOUT_SEC,
    scrub_fn: Callable[[str], str] | None = None,
) -> tuple[str, int, str]:
    """Run offline Windows WinRT OCR on an image file.

    Returns (formatted_text, cluster_count, error_note). Never raises.
    """
    acquired = _OCR_SEMAPHORE.acquire(timeout=min(timeout_sec, 4.0))
    if not acquired:
        return "", 0, "OCR busy (concurrency limit reached)"
    try:
        env = os.environ.copy()
        env["WINCONTROL_OCR_IMG"] = str(image_path.resolve())
        encoded = base64.b64encode(_WINDOWS_WINRT_OCR_PS.encode("utf-16le")).decode("ascii")
        proc = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-InputFormat",
                "None",
                "-ExecutionPolicy",
                "Bypass",
                "-EncodedCommand",
                encoded,
            ],
            capture_output=True,
            env=env,
            timeout=max(2.0, min(float(timeout_sec), 15.0)),
            creationflags=_CREATE_NO_WINDOW,
        )
        stdout = proc.stdout.decode("utf-8", errors="replace").strip()
        stderr = proc.stderr.decode("utf-8", errors="replace").strip()
        if proc.returncode != 0:
            msg = (stderr or stdout or f"exit_code={proc.returncode}").splitlines()[-1][:180]
            return "", 0, f"WinRT OCR failed: {msg}"
        if not stdout:
            return "", 0, ""

        # PowerShell may emit non-JSON preamble if profiles leak; pick last JSON line.
        json_line = stdout
        if not json_line.startswith("{"):
            for ln in reversed(stdout.splitlines()):
                s = ln.strip()
                if s.startswith("{") and s.endswith("}"):
                    json_line = s
                    break
        data = json.loads(json_line)
        lines = data.get("lines") if isinstance(data, dict) else []
        if isinstance(lines, dict):
            lines = [lines]
        text, count = cluster_ocr_lines(
            lines if isinstance(lines, list) else [],
            scale_x=scale_x,
            scale_y=scale_y,
            include_coords=include_coords,
        )
        if scrub_fn and text:
            text = scrub_fn(text)
        return text, count, ""
    except subprocess.TimeoutExpired:
        return "", 0, f"WinRT OCR timed out after {timeout_sec:.0f}s"
    except Exception as exc:
        return "", 0, f"WinRT OCR error: {exc}"
    finally:
        _OCR_SEMAPHORE.release()


def run_vision_api(
    image_bytes: bytes,
    mime_type: str,
    *,
    provider: str,
    base_url: str = "",
    model: str = "",
    api_key: str = "",
    question: str = "",
    timeout_sec: float = DEFAULT_VISION_TIMEOUT_SEC,
    scrub_fn: Callable[[str], str] | None = None,
) -> tuple[str, str]:
    """Call optional Vision API (Gemini REST or Ollama/LM Studio OpenAI-compatible).

    Returns (description, error_note). Never raises.
    """
    prov = normalize_vision_provider(provider)
    q = (question or "").strip()[:MAX_VISION_QUESTION_CHARS]
    prompt = q or DEFAULT_VISION_PROMPT
    b64 = base64.b64encode(image_bytes).decode("ascii")
    opener = urllib.request.build_opener(_NoRedirectHandler())

    try:
        if prov == "gemini":
            key = validate_vision_api_key(api_key)
            if not key:
                return "", "vision_api_key is required for Gemini vision provider"
            b_url = validate_vision_base_url(base_url) or DEFAULT_GEMINI_BASE_URL
            mdl = validate_vision_model(model) or DEFAULT_GEMINI_MODEL
            url = f"{b_url}/models/{urllib.parse.quote(mdl, safe='')}:generateContent"
            payload = {
                "contents": [
                    {
                        "parts": [
                            {"text": prompt},
                            {"inline_data": {"mime_type": mime_type, "data": b64}},
                        ]
                    }
                ],
                "generationConfig": {"temperature": 0.1, "maxOutputTokens": 1024},
            }
            req = urllib.request.Request(
                url,
                data=json.dumps(payload).encode("utf-8"),
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "x-goog-api-key": key,
                },
            )
            with opener.open(req, timeout=timeout_sec) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
            texts: list[str] = []
            for cand in data.get("candidates") or []:
                parts = ((cand.get("content") or {}).get("parts")) or []
                for p in parts:
                    if isinstance(p, dict) and not p.get("thought") and p.get("text"):
                        texts.append(str(p["text"]))
            desc = "\n".join(texts).strip()
        elif prov == "ollama":
            b_url = validate_vision_base_url(base_url) or DEFAULT_OLLAMA_BASE_URL
            mdl = validate_vision_model(model) or DEFAULT_OLLAMA_MODEL
            url = f"{b_url}/chat/completions"
            headers = {"Content-Type": "application/json"}
            key = validate_vision_api_key(api_key)
            if key:
                headers["Authorization"] = f"Bearer {key}"
            payload = {
                "model": mdl,
                "temperature": 0.1,
                "max_tokens": 1024,
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": prompt},
                            {"type": "image_url", "image_url": {"url": f"data:{mime_type};base64,{b64}"}},
                        ],
                    }
                ],
            }
            req = urllib.request.Request(
                url,
                data=json.dumps(payload).encode("utf-8"),
                method="POST",
                headers=headers,
            )
            with opener.open(req, timeout=timeout_sec) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
            choices = data.get("choices") or []
            msg = (choices[0].get("message") or {}) if choices else {}
            content = msg.get("content", "")
            if isinstance(content, list):
                desc = "\n".join(str(x.get("text", "")) for x in content if isinstance(x, dict)).strip()
            else:
                desc = str(content or "").strip()
        else:
            return "", f"Unsupported vision API provider: {prov}"

        if not desc:
            return "", f"Vision provider '{prov}' returned empty text"
        if scrub_fn:
            desc = scrub_fn(desc)
        if len(desc) > MAX_VISION_OUTPUT_CHARS:
            desc = desc[: MAX_VISION_OUTPUT_CHARS - 20] + "\n... [truncated]"
        return desc, ""
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", errors="replace")[:200]
        except Exception:
            pass
        err = f"Vision HTTP {exc.code}: {body or exc.reason}"
        return "", scrub_fn(err) if scrub_fn else err
    except Exception as exc:
        err = f"Vision request failed: {exc}"
        return "", scrub_fn(err) if scrub_fn else err


def analyze_image_bytes(
    image_bytes: bytes,
    mime_type: str,
    cfg: dict[str, Any],
    log_dir: Path,
    *,
    ocr_override: bool | None = None,
    question: str = "",
    include_coords: bool = False,
    coord_space_label: str = "image",
    scale_x: float = 1.0,
    scale_y: float = 1.0,
    scrub_fn: Callable[[str], str] | None = None,
) -> str:
    """Produce supplementary OCR or Vision text block for image-returning MCP tools.

    Always fail-open: never raises and never blocks returning the primary ImageContent.
    """
    provider = normalize_vision_provider(cfg.get("vision_provider", DEFAULT_VISION_PROVIDER))
    q_clean = (question or "").strip()

    if ocr_override is False and not q_clean:
        return ""

    effective = "ocr" if ocr_override is True else provider
    if effective == "off" and not q_clean:
        return ""
    if effective == "off" and q_clean:
        # Caller explicitly asked a vision question while provider is off -> degrade to offline OCR
        effective = "ocr"

    fallback_note = ""
    if effective in ("gemini", "ollama"):
        desc, err = run_vision_api(
            image_bytes,
            mime_type,
            provider=effective,
            base_url=str(cfg.get("vision_base_url", "") or ""),
            model=str(cfg.get("vision_model", "") or ""),
            api_key=str(cfg.get("vision_api_key", "") or ""),
            question=q_clean,
            scrub_fn=scrub_fn,
        )
        if desc:
            return f"\n[Vision ({effective})]\n{desc}"
        fallback_note = f"({err}; fallback to offline OCR)"
        effective = "ocr"

    if effective == "ocr":
        ext = ".png" if mime_type == "image/png" else ".jpg"
        tmp_path = log_dir / f"_ocr_tmp_{uuid.uuid4().hex[:10]}{ext}"
        try:
            log_dir.mkdir(parents=True, exist_ok=True)
            tmp_path.write_bytes(image_bytes)
            ocr_txt, count, err = run_winrt_ocr(
                tmp_path,
                include_coords=include_coords,
                scale_x=scale_x,
                scale_y=scale_y,
                scrub_fn=scrub_fn,
            )
        finally:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass

        if err:
            note = f"{fallback_note} {err}".strip()
            return f"\n[OCR note: {note}]"
        if not ocr_txt:
            hdr = f"[OCR: no text detected{' ' + fallback_note if fallback_note else ''}]"
            return f"\n{hdr}"
        if include_coords:
            hdr = (
                f"[OCR ({count} regions, estimated {coord_space_label} centers; prefer UIA/ui_tree when available)"
                f"{' ' + fallback_note if fallback_note else ''}]"
            )
        else:
            hdr = f"[OCR ({count} lines){' ' + fallback_note if fallback_note else ''}]"
        return f"\n{hdr}\n{ocr_txt}"

    return ""
