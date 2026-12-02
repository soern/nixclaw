# Plan: tell the agent when a generated image has transparency

## Problem

The Qwen-Image-2.1 backend (`llm_deploy/dgx-spark/qwen-image-2.1`) returns an
RGBA PNG when the prompt asks for a transparent background. With the default
`ALPHA_MODE=auto`, the server keeps alpha only if at least 0.05% of pixels have
alpha <= 200. Otherwise it returns an RGB PNG. Server log on 2026-11-17 showed
two RGBA outputs, with 89.70% and 86.45% of pixels transparent.

The agent still told the user that "the backend doesn't support alpha", for
two reasons:

1. `generate_image` returns only the filename (`tools/imagegen_ops.py`), so
   the agent gets no information about the image's channels.
2. When the agent looks at the image, `llm.py:_resize_image_b64` (around line
   130) converts any image larger than the cap to RGB with
   `opened.convert("RGB")`. This drops the alpha channel, and the transparent
   areas show up as a solid colour (usually black). The model therefore
   "sees" an opaque background.

## Changes

1. **`src/nixclaw_agent/tools/imagegen_ops.py`**: after
   `filepath.write_bytes(generated)`, inspect the bytes with PIL and add a
   short note to the success output, for example:
   `generated_....png (RGBA PNG with transparency: 87% of pixels transparent;
   transparent areas may look black or white when viewed, but the alpha
   channel is intact)`.
   - Transparent means alpha < 255: `sum(hist[:255]) / total` on
     `im.getchannel("A").histogram()`.
   - Add nothing for RGB images, or for RGBA images that are fully opaque,
     so the common output stays unchanged.
   - Keep the existing `(steps clamped to N)` suffix working; combine both
     notes if both apply.
   - Never let the inspection fail the tool: wrap it in try/except, log at
     debug level, and fall back to the bare filename.
2. **`src/nixclaw_agent/llm.py`, image path to the chat model**: the chat
   model cannot see alpha. Verified 2026-11-17 against the live `qwen3.8`
   (SGLang) at `sparky.lan:8000`, using a red circle on a fully transparent
   512x512 RGBA PNG:
   - The model reports the background as whatever RGB values are stored
     under the transparent pixels (green, black or white, depending on the
     test image) and answers "no transparency". SGLang drops the alpha
     channel without compositing, so transparent pixels show whatever colour
     happens to be stored underneath. Qwen-Image's values there are
     arbitrary.
   - With the image composited onto a 16 px grey/white checkerboard, the
     model reports a "solid light gray" background, still with no
     transparency. The checkerboard doesn't survive the vision encoder's
     downsampling.

   So the pixels alone can't convey transparency. Do both of the following:
   - For **every** RGBA/LA/P-with-transparency image sent to the chat
     model, not only those over the size cap, composite onto white with
     `bg.paste(im, mask=alpha)`. Never use `convert("RGB")`. Today, images
     under the cap are passed through as raw RGBA, so the model sees the
     hidden RGB. Put this in one helper used by both the resize path and the
     pass-through path. Skip the compositing (and the note below) when alpha
     is fully opaque.
   - Add a text part next to that image in the same message: `Note: this
     image has an alpha channel; its transparent areas (N% of pixels) were
     shown on white for viewing. The original file is still a transparent
     PNG.` The helper must therefore return a flag or fraction as well as the
     new b64. Find where `messages[*]["images"]` is turned into content parts
     (`_apply_image_cap` and its callers) and add the note there.
3. **`config/prompts/default/tool-descriptions.yaml`** (`generate_image`
   description): add one sentence: "For a transparent background, say so
   explicitly in the prompt (e.g. 'transparent background, alpha channel');
   the result is then an RGBA PNG."
   - Check `skills/generate_image/SKILL.md` for wording that implies
     otherwise.

## Tests (`tests/test_imagegen_tool.py`, `tests/test_llm*.py`)

- Mock backend returns an RGBA PNG with transparent pixels: the output
  contains the filename and the transparency note.
- Mock backend returns an RGB PNG, or an RGBA PNG that is fully opaque: the
  output is the bare filename (existing assertions keep passing).
- The success output still starts with the filename. Check whether
  `send_signal_attachment` or other callers parse the output, and keep the
  filename extractable.
- RGBA input whose transparent pixels hide green RGB (`(0,255,0,0)`), both
  under and over the size cap: the image sent to the model is RGB, a
  formerly transparent pixel is white, and the alpha note is present. A
  fully opaque RGBA input gets no note.
- Optional live check: re-run the probe (red circle on transparent PNG plus
  the note, sent to `sparky.lan:8000`) and confirm that the model now says
  the image has a transparent background.

## Out of scope

- No change to the image server is needed. An optional later addition: the
  server returns an OpenAI-style top-level `"background": "transparent" |
  "opaque"` field, which nixclaw could read instead of decoding the PNG.
