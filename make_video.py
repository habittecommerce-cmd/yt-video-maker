#!/usr/bin/env python3
"""
Free documentary-style video maker.

script (scenes) -> free Microsoft neural voice (edge-tts)
                -> one free AI image per scene (Pollinations.ai, realistic style)
                -> slow Ken Burns zoom/pan per scene (ffmpeg)
                -> soft original ambient music (generated with ffmpeg)
                -> one finished MP4

No paid APIs, no API keys.

Script format (UTF-8 .txt):
    VOICE: ur-PK-AsadNeural
    TITLE: optional, only used for logs
    ---
    IMAGE: english description of the picture for this scene
    Narration text for this scene (any language the voice speaks).
    ---
    IMAGE: ...
    ...

Usage:
    python make_video.py --script scripts/mohenjo_daro_urdu.txt --out output/video.mp4
    python make_video.py --script ... --vertical      # 1080x1920 for Shorts
"""

import argparse
import asyncio
import random
import shutil
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import quote

import edge_tts
import requests

POLLINATIONS = "https://image.pollinations.ai/prompt"
STYLE = (", cinematic documentary still, photorealistic, natural light, "
         "highly detailed, 35mm film look, no text, no watermark, no logo")
FPS = 25


def parse_script(path):
    raw = Path(path).read_text(encoding="utf-8")
    blocks = raw.split("\n---")
    settings = {"voice": "ur-PK-AsadNeural", "title": Path(path).stem}
    for line in blocks[0].splitlines():
        if ":" in line:
            key, val = line.split(":", 1)
            key = key.strip().upper()
            if key == "VOICE" and val.strip():
                settings["voice"] = val.strip()
            elif key == "TITLE":
                settings["title"] = val.strip()
    scenes = []
    for block in blocks[1:]:
        image, text = None, []
        for line in block.strip().splitlines():
            s = line.strip()
            if not s:
                continue
            if s.upper().startswith("IMAGE:") and image is None:
                image = s.split(":", 1)[1].strip()
            else:
                text.append(s)
        narration = " ".join(text).strip()
        if narration:
            scenes.append({"image": image or narration[:200], "text": narration})
    if not scenes:
        sys.exit("No scenes found. Separate scenes with a line containing only ---")
    return settings, scenes


async def _tts(text, voice, out_mp3, rate):
    await edge_tts.Communicate(text, voice, rate=rate).save(str(out_mp3))


def tts(text, voice, out_mp3, rate="+0%", retries=4):
    for attempt in range(1, retries + 1):
        try:
            asyncio.run(_tts(text, voice, out_mp3, rate))
            if out_mp3.exists() and out_mp3.stat().st_size > 1000:
                return
        except Exception as e:  # noqa: BLE001
            print(f"   voice attempt {attempt} failed: {e}")
        time.sleep(3 * attempt)
    raise RuntimeError("Voice generation failed")


def fetch_image(prompt, out_path, w, h, retries=8):
    """Free tier allows roughly one request every ~15-20 s, so pace and back off.
    Returns True on success, False if every attempt failed (caller reuses an image)."""
    last = None
    for attempt in range(1, retries + 1):
        time.sleep(18 if attempt == 1 else min(20 * attempt, 90))
        seed = random.randint(1, 999_999)
        url = (f"{POLLINATIONS}/{quote(prompt + STYLE)}"
               f"?width={w}&height={h}&seed={seed}&nologo=true")
        try:
            r = requests.get(url, timeout=180)
            r.raise_for_status()
            if len(r.content) > 10_000:
                out_path.write_bytes(r.content)
                return True
            last = "image too small"
        except Exception as e:  # noqa: BLE001
            last = str(e).split(" for url")[0]
        print(f"   image attempt {attempt} failed: {last}", flush=True)
    print(f"   giving up on this image ({last}); reusing an earlier one", flush=True)
    return False


def run(cmd):
    p = subprocess.run(cmd, capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError(" ".join(map(str, cmd))[:300] + "\n" + p.stderr[-2000:])
    return p.stdout


def duration(path):
    return float(run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                      "-of", "default=nw=1:nk=1", str(path)]).strip())


def ken_burns(image, audio, out, w, h, dur, i):
    """Slow zoom with a gentle drift; direction alternates per scene."""
    frames = max(int(dur * FPS), FPS)
    big_w, big_h = int(w * 1.25), int(h * 1.25)
    moves = [
        ("1+0.12*on/{n}", "iw/2-(iw/zoom/2)", "ih/2-(ih/zoom/2)"),            # zoom in centre
        ("1.12-0.12*on/{n}", "iw/2-(iw/zoom/2)", "ih/2-(ih/zoom/2)"),         # zoom out
        ("1.1", "(iw-iw/zoom)*on/{n}", "ih/2-(ih/zoom/2)"),                   # pan left->right
        ("1.1", "(iw-iw/zoom)*(1-on/{n})", "ih/2-(ih/zoom/2)"),               # pan right->left
    ]
    z, x, y = (m.format(n=frames) for m in moves[i % len(moves)])
    vf = (f"scale={big_w}:{big_h}:force_original_aspect_ratio=increase,"
          f"crop={big_w}:{big_h},"
          f"zoompan=z='{z}':x='{x}':y='{y}':d={frames}:s={w}x{h}:fps={FPS},"
          f"fade=t=in:st=0:d=0.4,fade=t=out:st={max(dur-0.4,0):.2f}:d=0.4,"
          f"format=yuv420p")
    run(["ffmpeg", "-y", "-loop", "1", "-i", str(image), "-i", str(audio),
         "-vf", vf, "-t", f"{dur:.2f}", "-r", str(FPS),
         "-c:v", "libx264", "-preset", "veryfast", "-crf", "22",
         "-c:a", "aac", "-b:a", "160k", "-ar", "44100", "-ac", "2",
         "-shortest", str(out)])


def ambient_music(out, dur):
    """Original soft pad (no copyright): detuned low sines with slow swell."""
    freqs = [110, 164.8, 220, 277.2]
    expr = "+".join(f"0.05*sin(2*PI*{f}*t)*(0.6+0.4*sin(2*PI*0.0{k+3}*t))"
                    for k, f in enumerate(freqs))
    run(["ffmpeg", "-y", "-f", "lavfi", "-i", f"aevalsrc='{expr}':s=44100:d={dur:.2f}",
         "-af", f"lowpass=f=1500,afade=t=in:d=3,afade=t=out:st={max(dur-4,0):.2f}:d=4",
         "-ac", "2", "-c:a", "aac", "-b:a", "128k", str(out)])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--script", required=True)
    ap.add_argument("--out", default="output/video.mp4")
    ap.add_argument("--voice", default=None)
    ap.add_argument("--rate", default="-5%", help="speech speed, e.g. -10%% or +5%%")
    ap.add_argument("--vertical", action="store_true", help="1080x1920 for Shorts")
    ap.add_argument("--no-music", action="store_true")
    args = ap.parse_args()

    settings, scenes = parse_script(args.script)
    voice = args.voice or settings["voice"]
    w, h = (1080, 1920) if args.vertical else (1920, 1080)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    work = out.parent / "_work"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)

    print(f"'{settings['title']}': {len(scenes)} scenes, voice {voice}, {w}x{h}")
    clips, good_images = [], []
    for i, sc in enumerate(scenes):
        print(f"[{i+1}/{len(scenes)}] {sc['image'][:70]}", flush=True)
        mp3, jpg, mp4 = work / f"s{i:03}.mp3", work / f"s{i:03}.jpg", work / f"s{i:03}.mp4"
        tts(sc["text"], voice, mp3, args.rate)
        if fetch_image(sc["image"], jpg, w, h):
            good_images.append(jpg)
        elif good_images:
            # reuse a different earlier picture; Ken Burns direction changes per scene
            shutil.copy(good_images[(i * 7) % len(good_images)], jpg)
        else:
            raise RuntimeError("Could not get any image from the free image service")
        ken_burns(jpg, mp3, mp4, w, h, duration(mp3) + 0.6, i)
        clips.append(mp4)

    lst = work / "list.txt"
    lst.write_text("\n".join(f"file '{c.resolve()}'" for c in clips), encoding="utf-8")
    joined = work / "joined.mp4"
    run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy", str(joined)])

    if args.no_music:
        shutil.copy(joined, out)
    else:
        total = duration(joined)
        pad = work / "music.m4a"
        ambient_music(pad, total)
        run(["ffmpeg", "-y", "-i", str(joined), "-i", str(pad), "-filter_complex",
             "[1:a]volume=0.35[m];[0:a][m]amix=inputs=2:duration=first:normalize=0[a]",
             "-map", "0:v", "-map", "[a]", "-c:v", "copy", "-c:a", "aac", "-b:a", "160k",
             "-movflags", "+faststart", str(out)])

    # thumbnail candidate: the first scene image
    if good_images:
        shutil.copy(good_images[0], out.with_suffix(".thumb.jpg"))
    shutil.rmtree(work, ignore_errors=True)
    print(f"Done: {out} ({duration(out)/60:.1f} min)")


if __name__ == "__main__":
    main()
