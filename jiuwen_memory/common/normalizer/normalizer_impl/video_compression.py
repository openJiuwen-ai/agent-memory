# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Encoding policy for temporary VLM clips only."""

from dataclasses import dataclass

_LONG_EDGE = {480: 854, 720: 1280, 1080: 1920}
_BASE_FPS = 5
_PRESETS = (
    "ultrafast", "superfast", "veryfast", "faster", "fast",
    "medium", "slow", "slower", "veryslow", "placebo",
)


def _select_frames(fps: int, *, include_scene_changes: bool = False) -> str:
    """Keep the first frame per time bucket and optionally extra scene changes."""
    # Small epsilon keeps exact bucket boundaries stable under float subtraction.
    bucket = f"floor((t-start_t)*{fps}+1e-7)"
    previous = f"floor((prev_selected_t-start_t)*{fps}+1e-7)"
    scene = "gt(scene,0.15)+" if include_scene_changes else ""
    return f"select='isnan(prev_selected_t)+isnan(t)+{scene}gt({bucket},{previous})'"


@dataclass(frozen=True)
class VideoCompressionPolicy:
    """Validated once per normalizer and shared across segment workers."""

    enabled: bool = False
    max_resolution: int = 720
    max_fps: int = 15
    crf: int = 26
    preset: str = "veryfast"
    adaptive_sampling_enabled: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.enabled, bool):
            raise ValueError("video_compression_enabled must be a boolean")
        if not isinstance(self.adaptive_sampling_enabled, bool):
            raise ValueError("video_adaptive_sampling_enabled must be a boolean")
        if not isinstance(self.max_resolution, int) or self.max_resolution not in _LONG_EDGE:
            raise ValueError("video_max_resolution must be 480, 720 or 1080")
        if (
            not isinstance(self.max_fps, int)
            or isinstance(self.max_fps, bool)
            or not 1 <= self.max_fps <= 60
        ):
            raise ValueError("video_max_fps must be an integer between 1 and 60")
        if not isinstance(self.crf, int) or isinstance(self.crf, bool) or not 0 <= self.crf <= 51:
            raise ValueError("video_crf must be an integer between 0 and 51")
        if not isinstance(self.preset, str) or self.preset not in _PRESETS:
            raise ValueError("video_preset must be a supported libx264 preset")

    @property
    def adaptive_sampling_active(self) -> bool:
        return self.enabled and self.adaptive_sampling_enabled and self.max_fps > _BASE_FPS

    def encoding_args(self) -> list[str]:
        """Select source timestamps before scaling, preserving gaps and display aspect."""
        if not self.enabled:
            return ["-c:v", "libx264", "-preset", "fast", "-crf", "23"]

        short = self.max_resolution
        long = _LONG_EDGE[short]
        # FFmpeg autorotates before filtering. Let scale adjust SAR for even rounding.
        scale = (
            f"scale=w='min(iw,if(gte(iw,ih),{long},{short}))':"
            f"h='min(ih,if(gte(iw,ih),{short},{long}))':"
            "force_original_aspect_ratio=decrease:force_divisible_by=2"
        )
        filters = [_select_frames(self.max_fps), scale]
        if self.adaptive_sampling_active:
            # Score only scaled candidates. Scene changes cannot bypass the FPS cap.
            filters.append(_select_frames(_BASE_FPS, include_scene_changes=True))
        # A 90 kHz video clock preserves VFR timing even with a coarse nominal frame rate.
        return [
            "-vf", ",".join(filters), "-fps_mode:v", "vfr", "-enc_time_base:v", "1:90000",
            "-c:v", "libx264", "-preset", self.preset, "-crf", str(self.crf),
        ]


DEFAULT_COMPRESSION = VideoCompressionPolicy()
