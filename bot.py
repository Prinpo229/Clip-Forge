#!/usr/bin/env python3
"""
Telegram Video Bot with interval-based trimming + resizing

Features:
 - Receive a video and store it per-user.
 - Allow the user to add time-intervals (start-end) to a queue:
     /add_interval 00:01:23-00:01:45
 - List intervals: /list_intervals
 - Clear intervals: /clear_intervals
 - Process intervals: /process_intervals -> for each interval: trim + resize to TikTok (1080x1920) and send back
 - Keeps 'last_video' in user_data to operate on the most recent upload.

Requirements:
 - python-telegram-bot (v20+)
 - ffmpeg available in PATH
 - Python 3.10+
"""

import os
import shutil
import asyncio
import logging
from pathlib import Path
from datetime import datetime, timedelta
from typing import List, Tuple

from telegram import Update, InputFile
from telegram.ext import (
    ApplicationBuilder,
    ContextTypes,
    CommandHandler,
    MessageHandler,
    filters,
)

# ------------------------
# Configuration
# ------------------------
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN")
WORKDIR = Path(os.environ.get("WORKDIR", "/tmp/tg_videos_intervals"))
WORKDIR.mkdir(parents=True, exist_ok=True)

MAX_UPLOAD_MB = int(os.environ.get("MAX_UPLOAD_MB", "200"))
FFMPEG_BIN = shutil.which("ffmpeg") or "ffmpeg"

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("tg_interval_bot")

# ------------------------
# Utilities
# ------------------------
def parse_timecode(tc: str) -> float:
    """Parse timecode like HH:MM:SS, MM:SS or SS into seconds (float)."""
    parts = tc.split(":")
    try:
        parts = [float(p) for p in parts]
    except Exception:
        raise ValueError("Invalid time component")
    if len(parts) == 1:
        return parts[0]
    if len(parts) == 2:
        return parts[0] * 60 + parts[1]
    if len(parts) == 3:
        return parts[0] * 3600 + parts[1] * 60 + parts[2]
    raise ValueError("Too many parts in timecode")

def parse_interval(s: str) -> Tuple[float, float]:
    """
    Parse an interval string like 'HH:MM:SS-HH:MM:SS' or 'MM:SS-MM:SS'
    Returns (start_seconds, end_seconds)
    """
    if "-" not in s:
        raise ValueError("Interval must contain '-'")
    a, b = s.split("-", 1)
    start = parse_timecode(a.strip())
    end = parse_timecode(b.strip())
    if end <= start:
        raise ValueError("End must be greater than start")
    return start, end

def safe_name(s: str) -> str:
    return "".join(c for c in s if c.isalnum() or c in ("-", "_", ".", " ")).strip()

async def run_ffmpeg(cmd: List[str]) -> Tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, err = await proc.communicate()
    return proc.returncode, (out.decode("utf-8", "ignore") if out else ""), (err.decode("utf-8", "ignore") if err else "")

# ------------------------
# FFmpeg helpers
# ------------------------
async def ffmpeg_trim_and_tiktok(src: Path, dst: Path, start: float, end: float) -> Tuple[bool, str]:
    """
    Trim src from start to end and convert to portrait 1080x1920 suitable for TikTok.
    Uses -ss/-to before input for accurate fast trimming is handled by ffmpeg.
    """
    duration = end - start
    vf = "scale='if(gt(a,9/16),1080,-2)':'if(gt(a,9/16),-2,1920)',pad=1080:1920:(1080-iw)/2:(1920-ih)/2"
    cmd = [
        FFMPEG_BIN,
        "-y",
        "-ss", str(start),
        "-i", str(src),
        "-t", str(duration),
        "-vf", vf,
        "-c:v", "libx264",
        "-preset", "veryfast",
        "-crf", "24",
        "-maxrate", "4M",
        "-bufsize", "8M",
        "-c:a", "aac",
        "-b:a", "128k",
        str(dst)
    ]
    rc, out, err = await run_ffmpeg(cmd)
    return rc == 0, err if rc != 0 else "OK"

# ------------------------
# Bot handlers
# ------------------------
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Bot prêt.\n"
        "Workflow:\n"
        "1) Envoie une vidéo\n"
        "2) Ajoute des intervalles: /add_interval 00:01:23-00:01:45\n"
        "3) Liste: /list_intervals\n"
        "4) Traite: /process_intervals\n\n"
        "Autres commandes: /clear_intervals /tiktok"
    )

async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "/add_interval START-END (ex: /add_interval 00:01:23-00:01:45)\n"
        "/list_intervals\n"
        "/clear_intervals\n"
        "/process_intervals\n"
        "/tiktok (convertit le last_video en 1080x1920)\n"
    )

async def handle_video(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    file = msg.video or msg.document
    if not file:
        await msg.reply_text("Aucun fichier vidéo détecté.")
        return

    size_mb = (file.file_size or 0) / (1024 * 1024)
    if size_mb > MAX_UPLOAD_MB:
        await msg.reply_text(f"Fichier trop volumineux ({size_mb:.1f} MB). Limite: {MAX_UPLOAD_MB} MB.")
        return

    user_dir = WORKDIR / f"user_{msg.from_user.id}"
    user_dir.mkdir(parents=True, exist_ok=True)
    fname = safe_name(file.file_name or f"video_{file.file_id}.mp4")
    in_path = user_dir / fname

    await msg.reply_text("Téléchargement en cours...")
    tg_file = await context.bot.get_file(file.file_id)
    await tg_file.download_to_drive(str(in_path))

    context.user_data["last_video"] = str(in_path)
    # Init intervals list if not present
    context.user_data.setdefault("intervals", [])
    await msg.reply_text(f"Vidéo reçue: {in_path.name} ({size_mb:.1f} MB). Ajoute des intervalles avec /add_interval.")

async def add_interval(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    if "last_video" not in context.user_data:
        await msg.reply_text("Envoie d'abord une vidéo.")
        return
    if not context.args:
        await msg.reply_text("Usage: /add_interval START-END (ex: 00:01:23-00:01:45)")
        return
    raw = " ".join(context.args).strip()
    try:
        start, end = parse_interval(raw)
    except Exception as e:
        await msg.reply_text(f"Intervalle invalide: {e}")
        return

    # Optional: check end <= file duration
    src = Path(context.user_data["last_video"])
    # We won't probe duration to keep dependencies small; assume user inputs correct times.
    intervals: List[Tuple[float, float]] = context.user_data.setdefault("intervals", [])
    intervals.append((start, end))
    await msg.reply_text(f"Intervalle ajouté: {timemark(start)} - {timemark(end)} (total {end-start:.2f}s).")

async def list_intervals(update: Update, context: ContextTypes.DEFAULT_TYPE):
    intervals = context.user_data.get("intervals", [])
    if not intervals:
        await update.message.reply_text("Aucun intervalle défini.")
        return
    lines = []
    for i, (s, e) in enumerate(intervals, 1):
        lines.append(f"{i}. {timemark(s)} - {timemark(e)} ({e-s:.2f}s)")
    await update.message.reply_text("\n".join(lines))

async def clear_intervals(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data["intervals"] = []
    await update.message.reply_text("Liste d'intervalles vidée.")

async def process_intervals(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    if "last_video" not in context.user_data:
        await msg.reply_text("Envoie d'abord une vidéo.")
        return
    intervals = context.user_data.get("intervals", [])
    if not intervals:
        await msg.reply_text("Aucun intervalle à traiter. Ajoute-en avec /add_interval.")
        return

    src = Path(context.user_data["last_video"])
    user_dir = src.parent
    await msg.reply_text(f"Traitement de {len(intervals)} intervals...")

    results = []
    for idx, (start, end) in enumerate(intervals, 1):
        out_name = src.stem + f"_interval{idx}_{int(start)}-{int(end)}.mp4"
        dst = user_dir / out_name
        await msg.reply_text(f"[{idx}/{len(intervals)}] Trim {timemark(start)} -> {timemark(end)}...")
        ok, info = await ffmpeg_trim_and_tiktok(src, dst, start, end)
        if not ok:
            await msg.reply_text(f"Erreur ffmpeg pour interval {idx}: {info}")
            results.append((idx, False, info))
            continue
        # Send back the resulting clip
        try:
            await msg.reply_video(video=InputFile(str(dst)), filename=dst.name)
            results.append((idx, True, dst.name))
            # Optionally update last_video to last generated
            context.user_data["last_video"] = str(dst)
        except Exception as e:
            results.append((idx, False, f"Envoi échoué: {e}"))

    summary_lines = []
    for r in results:
        i, ok, info = r
        if ok:
            summary_lines.append(f"{i}: OK -> {info}")
        else:
            summary_lines.append(f"{i}: FAIL -> {info}")
    await msg.reply_text("Traitement terminé.\n" + "\n".join(summary_lines))

async def cmd_tiktok(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if "last_video" not in context.user_data:
        await update.message.reply_text("Envoie d'abord une vidéo.")
        return
    src = Path(context.user_data["last_video"])
    dst = src.with_name(src.stem + "_tiktok.mp4")
    await update.message.reply_text("Conversion TikTok en cours...")
    ok, info = await ffmpeg_trim_and_tiktok(src, dst, 0, probe_duration(src))
    # Note: ffmpeg_trim_and_tiktok expects start/end; we use start=0 and end=full duration probe.
    if not ok:
        await update.message.reply_text(f"Erreur ffmpeg: {info}")
        return
    await update.message.reply_video(video=InputFile(str(dst)), filename=dst.name)
    context.user_data["last_video"] = str(dst)

# ------------------------
# Helpers
# ------------------------
def timemark(t: float) -> str:
    """Seconds -> HH:MM:SS or MM:SS if < 1h"""
    td = timedelta(seconds=int(t))
    total_seconds = int(td.total_seconds())
    h = total_seconds // 3600
    m = (total_seconds % 3600) // 60
    s = total_seconds % 60
    if h:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"

def probe_duration(path: Path) -> float:
    """
    Probe the video duration via ffprobe if available, else return a large number.
    This function is synchronous and minimal; avoids adding ffprobe dependency but uses ffprobe binary if present.
    """
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        # fallback: return a long duration (ffmpeg will stop at EOF)
        return 999999.0
    try:
        # -v error -show_entries format=duration -of default=noprint_wrappers=1:nokey=1
        import subprocess
        out = subprocess.check_output([
            ffprobe, "-v", "error", "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1", str(path)
        ], stderr=subprocess.DEVNULL)
        return float(out.decode().strip())
    except Exception:
        return 999999.0

# ------------------------
# Main
# ------------------------
async def main():
    if not TELEGRAM_TOKEN:
        raise RuntimeError("TELEGRAM_BOT_TOKEN must be set in environment")

    app = ApplicationBuilder().token(TELEGRAM_TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("add_interval", add_interval))
    app.add_handler(CommandHandler("list_intervals", list_intervals))
    app.add_handler(CommandHandler("clear_intervals", clear_intervals))
    app.add_handler(CommandHandler("process_intervals", process_intervals))
    app.add_handler(CommandHandler("tiktok", cmd_tiktok))

    app.add_handler(MessageHandler(filters.VIDEO | filters.Document.VIDEO, handle_video))

    logger.info("Bot démarré")
    await app.run_polling()

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        logger.info("Arrêt demandé")