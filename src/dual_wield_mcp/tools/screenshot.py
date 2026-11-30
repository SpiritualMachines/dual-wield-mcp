import io
import logging
import subprocess
import time
from pathlib import Path

from mcp.server.fastmcp import FastMCP, Image
from mcp.server.fastmcp.exceptions import ToolError
from PIL import Image as PILImage
from PIL import UnidentifiedImageError

from dual_wield_mcp.config import ServerConfig
from dual_wield_mcp.tools.input import _get_display_scale
from dual_wield_mcp.tools.window import _detect_backend, _kde_get_active_window_sync

logger = logging.getLogger(__name__)

_FULL_CAPTURE_TIMEOUT = 30
# region capture waits on an interactive on-screen selection, so it needs more headroom
_REGION_CAPTURE_TIMEOUT = 120

# Full-desktop captures fail intermittently without anything being wrong
# with the setup: seen live under Hermes Agent, KWin logged "error in client
# communication" for spectacle's pid and dropped its connection mid-capture
# ("xdg_wm_base was destroyed before children"), so spectacle exited without
# writing a file and click_text failed with it. One retry after a short
# pause is enough to ride out a transient compositor-side drop like that,
# without masking a real, persistent failure for long.
_FULL_CAPTURE_ATTEMPTS = 2
_CAPTURE_RETRY_DELAY = 0.5


class _CaptureFailed(ToolError):
    # spectacle ran but did not produce a screenshot: the retryable case, as
    # opposed to a missing binary or a timeout, which another attempt would
    # only repeat
    pass


def _run(cmd: list[str], timeout: int) -> None:
    # list-form argv (no shell=True) so configured paths can never be interpreted
    # as shell syntax
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
    except FileNotFoundError as exc:
        raise ToolError(f"{cmd[0]} not found: {exc}") from exc
    except subprocess.TimeoutExpired as exc:
        raise ToolError(f"{cmd[0]} timed out after {timeout}s") from exc

    if result.returncode != 0:
        raise _CaptureFailed(f"{cmd[0]} failed: {result.stderr.strip()}")


def _capture_screenshot(config: ServerConfig, mode: str, output_path: str | None) -> Path:
    # shared by the screenshot tool below and click_text.py, so a caller that
    # only needs a fresh image to hand to find_text can capture one without
    # going through the tool wrapper (and its Image return) at all
    if mode not in ("full", "region"):
        raise ToolError('mode must be "full" or "region"')

    if output_path is not None:
        dest = Path(output_path).expanduser()
    else:
        timestamp = time.strftime("%Y%m%d-%H%M%S")
        dest = config.screenshot_dir / f"screenshot-{timestamp}.png"
    dest.parent.mkdir(parents=True, exist_ok=True)

    region_flag = "-r" if mode == "region" else "-f"
    timeout = _REGION_CAPTURE_TIMEOUT if mode == "region" else _FULL_CAPTURE_TIMEOUT
    cmd = [config.spectacle_path, "-b", "-n", region_flag, "-o", str(dest)]

    # region mode is not retried: its failure is usually the user cancelling
    # the on-screen selection, and a retry would pop the selector up again
    attempts = _FULL_CAPTURE_ATTEMPTS if mode == "full" else 1
    for attempt in range(1, attempts + 1):
        logger.info("capturing screenshot (attempt %d/%d): %s", attempt, attempts, cmd)
        try:
            _run(cmd, timeout)
            if not dest.exists():
                raise _CaptureFailed(f"spectacle did not produce an output file at {dest}")
            return dest
        except _CaptureFailed as exc:
            if attempt == attempts:
                raise
            logger.warning("screenshot capture failed, retrying: %s", exc)
            time.sleep(_CAPTURE_RETRY_DELAY)
    raise AssertionError("unreachable")


def _focused_window_note(config: ServerConfig) -> str | None:
    # Reported alongside every screenshot because an image alone can't show
    # which window has keyboard focus: seen live, an agent's own terminal sat
    # at exactly the browser's position and size, stacked over it, and the
    # agent typed into the terminal believing the browser was focused. Best
    # effort: a screenshot must never fail just because this lookup did.
    try:
        if _detect_backend(config) != "kde":
            return None
        window = _kde_get_active_window_sync(config)
    except ToolError as exc:
        logger.info("focused-window lookup skipped: %s", exc)
        return None
    if window is None:
        return "focused window: none"

    note = (
        f"focused window: {window.title!r} (class {window.class_name}, id {window.id}) "
        f"at ({window.x:g}, {window.y:g}) size {window.width:g}x{window.height:g} logical px"
    )
    try:
        scale = _get_display_scale(config)
    except ToolError:
        return note
    return note + (
        f" = ({window.x * scale:g}, {window.y * scale:g}) size "
        f"{window.width * scale:g}x{window.height * scale:g} physical px"
    )


def _downscaled_image(dest: Path, max_width: int) -> tuple[Image, str] | None:
    # Only the returned image is shrunk; the file on disk stays full
    # resolution so find_text/click_text/inspect_region keep working in
    # physical pixels. Returns None when the capture is already narrow
    # enough, so the caller sends the file unchanged.
    try:
        source = PILImage.open(dest)
    except UnidentifiedImageError as exc:
        raise ToolError(f"{dest} is not a readable image: {exc}") from exc

    width, height = source.size
    if width <= max_width:
        return None

    new_height = max(1, round(height * max_width / width))
    resized = source.resize((max_width, new_height), PILImage.Resampling.LANCZOS)
    buffer = io.BytesIO()
    resized.save(buffer, format="PNG")

    factor = width / max_width
    note = (
        f"image downscaled from {width}x{height} to {max_width}x{new_height}: multiply "
        f"coordinates read off this image by {factor:.4g} to get the physical pixels "
        "mouse_move/mouse_click/inspect_region use (the saved file at the path above "
        "is full resolution)"
    )
    return Image(data=buffer.getvalue(), format="png"), note


def register_screenshot_tool(mcp: FastMCP, config: ServerConfig) -> None:
    # structured_output=False: the return type mixes str and Image, which pydantic
    # cannot build a structured-output schema for (Image has no pydantic-core schema)
    @mcp.tool(structured_output=False)
    def screenshot(
        mode: str = "full",
        output_path: str | None = None,
        include_image: bool = True,
        max_width: int | None = None,
    ) -> list[str | Image]:
        """Capture the KDE Plasma desktop via spectacle.

        The returned image is at the display's physical pixel resolution — the
        same coordinate space mouse_move and mouse_click use — unless it was
        downscaled (see max_width). This differs from get_windows, which
        reports position/size in logical (HiDPI-scaled) pixels; see this
        server's instructions for the conversion.

        Returns the saved file's absolute path as text first — the path lets a
        caller reference this exact screenshot later (e.g. for region
        inspection) without having to rediscover it — then a text note naming
        the window that currently has keyboard focus (title, class, id, and
        geometry; KDE backend only), then the image itself. Check the focused
        window note before key_press/type_text: a window that looks frontmost
        in the image is not necessarily the one that will receive keystrokes.
        If the image was downscaled, a further note gives the factor to
        multiply image coordinates by.

        Args:
            mode: "full" to capture the entire desktop, "region" to interactively
                select an area first (on-screen drag selection).
            output_path: optional destination file path. Defaults to a timestamped
                file under the configured screenshot directory.
            include_image: if False, return only the saved path as text, skipping
                the image content entirely. Use this when the screenshot is only
                needed as input to find_text/click_text and will not be viewed
                directly — it avoids sending the image for vision processing when
                nothing is going to look at it.
            max_width: optional cap on the returned image's width in pixels,
                e.g. 1720 to halve a 3440-wide display. Wider captures are
                downscaled proportionally before being sent, cutting the
                vision-token cost of agent loops; the saved file stays full
                resolution, and the result says what factor to multiply image
                coordinates by before clicking. Defaults to the server's
                DUAL_WIELD_SCREENSHOT_MAX_WIDTH setting, or no cap if unset.
        """
        effective_max_width = max_width if max_width is not None else config.screenshot_max_width
        if effective_max_width is not None and effective_max_width <= 0:
            raise ToolError("max_width must be positive")

        dest = _capture_screenshot(config, mode, output_path)
        result: list[str | Image] = [str(dest)]
        focus_note = _focused_window_note(config)
        if focus_note is not None:
            result.append(focus_note)
        if not include_image:
            return result

        scaled = None
        if effective_max_width is not None:
            scaled = _downscaled_image(dest, effective_max_width)
        if scaled is None:
            result.append(Image(path=str(dest)))
        else:
            image, scale_note = scaled
            result.append(scale_note)
            result.append(image)
        return result

    # structured_output=False: same reason as screenshot above
    @mcp.tool(structured_output=False)
    def inspect_region(
        path: str,
        x: int,
        y: int,
        width: int,
        height: int,
        output_path: str | None = None,
    ) -> list[str | Image]:
        """Crop a rectangular region out of an existing screenshot for close-up inspection.

        Use this to verify a click target or read small text/icons at native
        resolution instead of shelling out to image tools like magick/identify —
        their commands typically need dynamic file-path discovery, which Claude
        Code cannot statically analyze and will re-prompt for on every call
        regardless of any allowlist entry; this tool is a single schema-validated
        call instead.

        x, y, width, and height are in the same physical-pixel space as
        screenshot's output (and mouse_move/mouse_click) — not get_windows'
        logical pixels.

        Args:
            path: path to an existing image file, typically a prior screenshot
                call's returned path.
            x: left edge of the region, in pixels.
            y: top edge of the region, in pixels.
            width: region width in pixels.
            height: region height in pixels.
            output_path: optional destination for the cropped image. Defaults to
                a file named after the source with the region embedded, saved
                alongside the source.
        """
        if width <= 0 or height <= 0:
            raise ToolError("width and height must be positive")
        if x < 0 or y < 0:
            raise ToolError("x and y must be non-negative")

        src = Path(path).expanduser()
        if not src.is_file():
            raise ToolError(f"no such file: {src}")

        try:
            image = PILImage.open(src)
        except UnidentifiedImageError as exc:
            raise ToolError(f"{src} is not a readable image: {exc}") from exc

        img_width, img_height = image.size
        if x + width > img_width or y + height > img_height:
            raise ToolError(
                f"region ({x},{y},{width}x{height}) exceeds image bounds ({img_width}x{img_height})"
            )

        if output_path is not None:
            dest = Path(output_path).expanduser()
        else:
            dest = src.with_name(f"{src.stem}-region-{x}-{y}-{width}x{height}{src.suffix}")
        dest.parent.mkdir(parents=True, exist_ok=True)

        cropped = image.crop((x, y, x + width, y + height))
        cropped.save(dest)

        return [str(dest), Image(path=str(dest))]
