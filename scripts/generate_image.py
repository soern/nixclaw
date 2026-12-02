#!/usr/bin/env python3
"""Generate an image via the FLUX.2 [klein] backend and save it to a file.

Sends a prompt to the OpenAI-shaped `POST /v1/images/generations` endpoint
(see deploy/dgx-spark/flux2-klein/, src/nixclaw_agent/imagegen.py) and writes
the returned base64 PNG to the output file.

Backend URL, size, steps and timeout are read from config/agent.yaml
(`image_gen:` section, via the agent's own config loader, so IMAGEGEN_*
env overrides apply too); explicit flags win over the config.

Usage:
  python3 scripts/generate_image.py "a red bicycle against a brick wall" out.png
  python3 scripts/generate_image.py --size 1536x1024 --steps 8 --seed 42 \
      "prompt here" /tmp/out.png
"""

import argparse
import base64
import sys
import time
from pathlib import Path

import httpx

# Import the agent's own config loader so base_url/size/steps/timeout come
# from the single source of truth (config/agent.yaml + IMAGEGEN_* env vars),
# exactly like the running agent sees them.
REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

try:
    from src.nixclaw_agent.config import load_config
except ImportError as exc:  # e.g. pyyaml missing
    print(f"FAILED: cannot import the agent config loader: {exc}", file=sys.stderr)
    print("Run from the repository root with the project dependencies installed,", file=sys.stderr)
    print("or pass --base-url to skip config loading entirely.", file=sys.stderr)
    raise SystemExit(1)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Generate an image via the image-generation backend and save it. "
                    "Defaults come from config/agent.yaml (image_gen:); flags override.",
    )
    parser.add_argument("prompt", help="Text prompt for the image")
    parser.add_argument("output", help="Output file path (PNG)")
    parser.add_argument("--base-url", default=None,
                        help="Backend base URL (default: image_gen.base_url from config/agent.yaml)")
    parser.add_argument("--size", default=None,
                        help="WxH, multiples of 16, max 2048x2048 (default: image_gen.default_size)")
    parser.add_argument("--steps", type=int, default=None,
                        help="Diffusion steps (default: image_gen.default_steps)")
    parser.add_argument("--seed", type=int, default=None, help="Seed for reproducible output")
    parser.add_argument("--timeout", type=float, default=None,
                        help="Request timeout in seconds (default: image_gen.timeout)")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    cfg = load_config().image_gen

    base_url = args.base_url or cfg.base_url
    size = args.size or cfg.default_size
    steps = args.steps if args.steps is not None else cfg.default_steps
    timeout = args.timeout
    if timeout is None:
        # Scale with step count like imagegen.py does: each pass costs roughly
        # linear time, so high step counts need proportionally more time.
        timeout = max(cfg.timeout, cfg.timeout * steps / max(cfg.default_steps, 1))

    body = {
        "prompt": args.prompt,
        "size": size,
        "n": 1,
        "response_format": "b64_json",
        "steps": steps,
    }
    if args.seed is not None:
        body["seed"] = args.seed

    url = f"{base_url.rstrip('/')}/v1/images/generations"
    print(f"POST {url} (size={size}, steps={steps}"
          f"{', seed=' + str(args.seed) if args.seed is not None else ''})")
    start = time.perf_counter()
    try:
        resp = httpx.post(url, json=body, timeout=httpx.Timeout(timeout, connect=10.0))
    except httpx.TimeoutException:
        print(f"FAILED: server did not answer within {timeout:.0f}s", file=sys.stderr)
        return 1
    except httpx.HTTPError as exc:
        print(f"FAILED: connection error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    elapsed = time.perf_counter() - start

    if resp.status_code != 200:
        print(f"FAILED: HTTP {resp.status_code}: {resp.text[:500]}", file=sys.stderr)
        return 1
    try:
        payload = resp.json()
        b64 = payload["data"][0]["b64_json"]
    except (ValueError, KeyError, IndexError, TypeError):
        print(f"FAILED: unexpected response shape: {resp.text[:500]}", file=sys.stderr)
        return 1

    image_bytes = base64.b64decode(b64)
    with open(args.output, "wb") as f:
        f.write(image_bytes)
    print(f"saved {len(image_bytes)} bytes to {args.output} "
          f"({elapsed:.1f}s, {elapsed / max(steps, 1):.1f}s/step)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
