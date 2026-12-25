#!/usr/bin/env python3
"""Volcengine Ark chat API driver for the bridge's doubao-work agent.

This is the API fallback path: it calls a Doubao Seed model through
Volcengine Ark (https://ark.cn-beijing.volces.com/api/v3/chat/completions).
It is NOT the DoubaoWork desktop client (豆包工作客户端 GUI). The client
requires login via QR/phone; this helper only needs ARK_API_KEY.

Commands (stdout is a single JSON object):
  chat --messages-file <json> [--model <id>] [--max-tokens N]
       [--timeout S] [--thinking disabled|enabled] [--temperature F]

The API key is read from ARK_API_KEY or ~/.muse/ark.env. It is never printed
or logged; error messages redact it.
"""
import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ARK_URL = "https://ark.cn-beijing.volces.com/api/v3/chat/completions"
DEFAULT_MODEL = "doubao-seed-2-1-lite-260915"
# List prices for doubao-seed-2-1-lite (CNY per 1M tokens); estimates only.
PRICE_INPUT_PER_M = 0.8
PRICE_OUTPUT_PER_M = 2.7
PRICE_CACHED_INPUT_PER_M = 0.16


def ark_key():
    key = os.environ.get("ARK_API_KEY", "").strip()
    if key:
        return key
    env_file = Path.home() / ".muse" / "ark.env"
    try:
        for line in env_file.read_text(errors="replace").splitlines():
            line = line.strip()
            if line.startswith("ARK_API_KEY="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    except Exception:
        pass
    return ""


def redact(text, key):
    s = str(text or "")
    if key:
        s = s.replace(key, "<redacted>")
    return s[:1000]


def fail(message, key="", code=None):
    out = {"type": "error", "severity": "error", "message": message}
    if code is not None:
        out["http_status"] = code
    out["api_version"] = True
    print(json.dumps(out, ensure_ascii=False))
    return 1


def parse_usage(raw):
    raw = raw if isinstance(raw, dict) else {}
    prompt = int(raw.get("prompt_tokens") or raw.get("input_tokens") or 0)
    completion = int(raw.get("completion_tokens") or raw.get("output_tokens") or 0)
    total = int(raw.get("total_tokens") or (prompt + completion))
    pdet = raw.get("prompt_tokens_details") or {}
    cdet = raw.get("completion_tokens_details") or {}
    cached = int(pdet.get("cached_tokens") or 0)
    reasoning = int(cdet.get("reasoning_tokens") or 0)
    out = {
        "input_tokens": prompt,
        "output_tokens": completion,
        "total_tokens": total,
        "cached_input_tokens": cached,
        "reasoning_tokens": reasoning,
    }
    billable_input = max(prompt - cached, 0)
    cost = (billable_input * PRICE_INPUT_PER_M
            + cached * PRICE_CACHED_INPUT_PER_M
            + completion * PRICE_OUTPUT_PER_M) / 1_000_000.0
    out["cost_estimate_cny"] = round(cost, 6)
    return out


def chat(args):
    key = ark_key()
    if not key:
        return fail("ARK_API_KEY not configured (set env or ~/.muse/ark.env)")
    try:
        messages = json.loads(Path(args.messages_file).read_text(encoding="utf-8"))
    except Exception as exc:
        return fail("failed to read messages file: %s" % redact(exc, key))
    if not isinstance(messages, list) or not messages:
        return fail("messages file must contain a non-empty JSON array")
    body = {
        "model": args.model,
        "messages": messages,
        "max_tokens": max(1, int(args.max_tokens)),
        "temperature": float(args.temperature),
    }
    if args.thinking in ("disabled", "enabled"):
        body["thinking"] = {"type": args.thinking}
    req = urllib.request.Request(
        ARK_URL,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + key,
            "User-Agent": "agent-bridge-doubao-work/1.0",
        },
        method="POST",
    )
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=float(args.timeout)) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        raw = ""
        try:
            raw = exc.read().decode("utf-8", "replace")
            err = json.loads(raw).get("error") or {}
            code = err.get("code") or ""
            msg = err.get("message") or raw[:300]
        except Exception:
            code = ""
            msg = raw[:300]
        hint = ""
        if code == "ModelNotOpen":
            hint = " (在火山方舟控制台「开通管理」开通该模型，或换 DOUBAO_WORK_ARK_MODEL)"
        elif code == "InvalidEndpointOrModel.NotFound":
            hint = " (模型 ID 不存在或未开通；可用 /api/v3/models 查看已上线模型)"
        return fail("Ark API HTTP %s %s: %s%s" % (exc.code, code, redact(msg, key), hint),
                    key=key, code=exc.code)
    except Exception as exc:
        return fail("Ark API request failed: %s" % redact(exc, key), key=key)
    elapsed = round(time.time() - t0, 2)
    try:
        choice = (data.get("choices") or [{}])[0]
        msg = choice.get("message") or {}
        content = msg.get("content")
    except Exception:
        content = None
    if not isinstance(content, str) or not content.strip():
        return fail("Ark API returned no assistant content", key=key)
    usage = parse_usage(data.get("usage"))
    out = {
        "type": "result",
        "result": content.strip(),
        "usage": usage,
        "cost_estimate_cny": usage.get("cost_estimate_cny"),
        "ark_model": data.get("model") or args.model,
        "provider": "volcengine-ark",
        "api_version": True,
        "not_client": "API fallback via Volcengine Ark, not the DoubaoWork desktop client",
        "elapsed_s": elapsed,
    }
    print(json.dumps(out, ensure_ascii=False))
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["chat"])
    ap.add_argument("--messages-file", required=True)
    ap.add_argument("--model", default=os.environ.get("DOUBAO_WORK_ARK_MODEL") or DEFAULT_MODEL)
    ap.add_argument("--max-tokens", type=int, default=int(os.environ.get("DOUBAO_WORK_ARK_MAX_TOKENS") or 4096))
    ap.add_argument("--timeout", type=float, default=float(os.environ.get("DOUBAO_WORK_ARK_TIMEOUT") or 600))
    ap.add_argument("--thinking", default=os.environ.get("DOUBAO_WORK_ARK_THINKING") or "disabled",
                    choices=["disabled", "enabled"])
    ap.add_argument("--temperature", type=float, default=float(os.environ.get("DOUBAO_WORK_ARK_TEMPERATURE") or 0.3))
    args = ap.parse_args()
    try:
        sys.exit(chat(args))
    except Exception as exc:  # pragma: no cover - last-resort guard
        sys.exit(fail("%s: %s" % (type(exc).__name__, redact(exc, ark_key()))))


if __name__ == "__main__":
    main()
