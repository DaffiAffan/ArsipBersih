"""Settings dataclass and persistence in the DB settings table."""

from __future__ import annotations

import dataclasses
import json
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass

DEFAULT_GENERIC_FOLDERS: tuple[str, ...] = (
    "DCIM", "Camera", "Camera Roll", "Pictures", "Photos", "Foto", "Gambar",
    "Video", "Videos", "Movies", "Screenshots", "Screen recordings",
    "WhatsApp", "WhatsApp Images", "WhatsApp Video", "WhatsApp Animated Gifs",
    "Sent", "Private", "Media", "Telegram", "Telegram Images", "Telegram Video",
    "Instagram", "Facebook", "Messenger", "TikTok", "CapCut", "Snapseed",
    "Download", "Downloads", "Unduhan", "Bluetooth", "Gallery", "Edited",
    "Collage", "Restored", "Backup", "MISC", "GoPro",
)


@dataclass(frozen=True)
class Settings:
    phash_version_max: int = 6
    # [Claude] Max 32-px block difference (z-scored gray, 768 px) for a photo version;
    # calibrated on D:\TESTING: true versions <= 0.095, same-layout screenshots >= 0.122.
    version_detail_max: float = 0.11
    phash_burst_max: int = 12
    video_frame_phash_max: int = 8      # [Claude] per-frame distance for video version-dups
    burst_window_s: float = 10.0
    short_video_s: float = 2.0
    live_photo_mov_max_s: float = 4.0
    timezone: str = "Asia/Jakarta"
    workers: int = 3
    thumb_px: int = 320
    preview_px: int = 1600
    analysis_px: int = 512
    blur_threshold: float | None = None  # set by calibrate; None -> blur_fallback
    blur_fallback: float = 25.0          # [Claude]
    kepencet_sharpness_max: float = 10.0 # [Claude]
    kepencet_luma_max: float = 25.0      # [Claude]
    kepencet_std_max: float = 8.0        # [Claude]
    dark_luma_max: float = 20.0          # [Claude]
    bright_luma_min: float = 240.0       # [Claude]
    clipping_max: float = 0.5            # [Claude] fraction of pixels <=5 or >=250
    dark_video_luma_max: float = 15.0    # [Claude]
    accidental_dark_fraction: float = 0.8   # [Claude] calibrate later
    accidental_luma_max: float = 30.0       # [Claude]
    accidental_motion_max: float = 2.0      # [Claude]
    accidental_sharpness_max: float = 15.0  # [Claude] on 64x64 frames
    generic_folders: tuple[str, ...] = DEFAULT_GENERIC_FOLDERS
    ai_head: str = "zeroshot"  # AI classification head: "zeroshot" or "trained-vN"
    ai_retrain_every: int = 20  # new training examples before a background retrain (D-045)
    ai_autoadopt_paused: bool = False  # set by "Kembalikan model sebelumnya"
    ai_threads: int = 4  # onnxruntime intra-op threads for the vision encoder
    ai_batch: int = 16  # crops per embedding batch
    review_auto_advance: bool = True  # after S/D in review, jump to the next undecided photo


def load_settings(conn: sqlite3.Connection) -> Settings:
    stored = {r["key"]: json.loads(r["value"]) for r in conn.execute("select key, value from settings")}
    known = {f.name for f in dataclasses.fields(Settings)}
    values = {k: v for k, v in stored.items() if k in known}
    if "generic_folders" in values:
        values["generic_folders"] = tuple(values["generic_folders"])
    return Settings(**values)


def write_setting(conn: sqlite3.Connection, key: str, value) -> None:
    """Upsert one setting WITHOUT committing: safe inside an open transaction (e.g. adopt's
    BEGIN IMMEDIATE). Every Settings field is written through here (L11); the scan's own
    completion marker (pipeline.SCAN_DONE_KEY) is not a Settings field and keeps its upsert."""
    conn.execute(
        "insert into settings(key, value) values(?, ?) "
        "on conflict(key) do update set value = excluded.value",
        (key, json.dumps(value)),
    )


def save_settings(conn: sqlite3.Connection, s: Settings) -> None:
    with conn:
        for f in dataclasses.fields(s):
            write_setting(conn, f.name, getattr(s, f.name))


def save_settings_keys(conn: sqlite3.Connection, s: Settings, keys: Iterable[str]) -> None:
    """Write only ``keys`` (one transaction), so a setting changed elsewhere meanwhile is not
    overwritten with a stale value. An unknown key raises ValueError before anything is written.
    Commits (``with conn``): never call it inside an open transaction such as adopt's."""
    keys = list(dict.fromkeys(keys))
    known = {f.name for f in dataclasses.fields(s)}
    unknown = [k for k in keys if k not in known]
    if unknown:
        raise ValueError(f"unknown settings: {', '.join(unknown)}")
    if not keys:
        return
    with conn:
        for k in keys:
            write_setting(conn, k, getattr(s, k))
