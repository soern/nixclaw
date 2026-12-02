"""Shared channel-scoped path helpers for tools.

The attachments directory is `{data_dir}/{channel_id}/attachments` and must
stay sandboxed to the channel's context dir - channel_id comes from the LLM
-adjacent tool layer and has to survive path traversal attempts.
"""

from pathlib import Path

from ..config import config
from ..path_safety import is_within_directory

# Size-scaled outer budget for send_signal_attachment (see
# attachment_timeout_seconds below). Module constants by explicit decision -
# there is no good reason to tune this per deployment, so it stays out of
# config/agent.yaml and the reload surface. A 104 MB upload that completes in
# ~31 s of throughput must not be killed by a flat 30 s outer timeout (that is
# the duplicate-send bug: cancelling the client does not un-send the message,
# so the model retried and the file was delivered twice).
ATTACHMENT_TIMEOUT_BASE_SECONDS = 60.0
ATTACHMENT_TIMEOUT_SECONDS_PER_MB = 3.0
ATTACHMENT_TIMEOUT_MAX_SECONDS = 300.0


def attachment_timeout_seconds(filename: str, channel_id: str) -> float:
    """Outer tool budget for one attachment send, scaled to the file's size.

    Resolves the file the same way send_signal_attachment does (sandboxed
    channel attachments dir + path-containment check), stats it, and returns
    ``min(BASE + PER_MB * size_mb, MAX)``. 3 s/MB is ~10x the measured ~0.3
    s/MB throughput, so a legitimately-progressing upload gets 10x headroom;
    the cap (300 s, matching bash's max) keeps a thumbnail from holding the
    interactive lane + a task-semaphore slot for 300 s.

    This helper MUST NEVER raise: any error (missing file, path traversal,
    unknown channel, 0-byte file, stat failure) falls back to
    ATTACHMENT_TIMEOUT_BASE_SECONDS - a timeout helper must not be the thing
    that raises.
    """
    try:
        if not channel_id or not filename:
            return ATTACHMENT_TIMEOUT_BASE_SECONDS
        # Same traversal guard as the handler: reject anything with a
        # separator or parent reference up front.
        if ".." in filename or "/" in filename:
            return ATTACHMENT_TIMEOUT_BASE_SECONDS
        attachments_dir = get_attachments_dir(channel_id)
        file_path = (attachments_dir / filename).resolve()
        if not is_within_directory(file_path, attachments_dir):
            return ATTACHMENT_TIMEOUT_BASE_SECONDS
        size = file_path.stat().st_size
        if size <= 0:
            return ATTACHMENT_TIMEOUT_BASE_SECONDS
        size_mb = size / (1024 * 1024)
        budget = ATTACHMENT_TIMEOUT_BASE_SECONDS + ATTACHMENT_TIMEOUT_SECONDS_PER_MB * size_mb
        return min(budget, ATTACHMENT_TIMEOUT_MAX_SECONDS)
    except Exception:
        return ATTACHMENT_TIMEOUT_BASE_SECONDS


def get_context_dir(channel_id: str) -> Path:
    """Get the context directory path for a channel, ensuring it's sandboxed."""
    context_base = config.paths.data_dir
    context_dir = (context_base / channel_id).resolve()
    if not is_within_directory(context_dir, context_base):
        raise ValueError("Path traversal detected")
    return context_dir


def get_attachments_dir(channel_id: str) -> Path:
    """Get the attachments directory path for a channel, ensuring it's sandboxed."""
    context_dir = get_context_dir(channel_id)
    attachments_dir = (context_dir / "attachments").resolve()
    if not is_within_directory(attachments_dir, context_dir):
        raise ValueError("Path traversal detected")
    return attachments_dir
