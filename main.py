"""Tinkaroo Kids daily Hindi Short.

Gemini story -> Pollinations images -> edge-tts voice -> ffmpeg video.
Writes out/final.mp4 and out/meta.json (title + description). The GitHub workflow then
publishes the file and sends it to a Make.com webhook, and Make uploads it to YouTube.
Environment variables:
  GEMINI_API_KEY   required
  CF_ACCOUNT_ID, CF_API_TOKEN   Cloudflare Workers AI (free pictures); falls back to Pollinations if missing
"""
import asyncio
import base64
import json
import os
import re
import subprocess
import time
import urllib.parse
from pathlib import Path

import requests

W, H, FPS = 1080, 1920, 25
OUT = Path("out")
VOICE = os.getenv("TTS_VOICE", "hi-IN-SwaraNeural")
# Tried in this order; a model that is unavailable (404) or out of free quota (429) is skipped.
GEMINI_MODELS = [m for m in [os.getenv("GEMINI_MODEL", "").strip(), "gemini-3.8-flash",
                             "gemini-3.5-flash-lite", "gemini-3.6-flash", "gemini-2.5-flash"] if m]

THEMES = [
    "sharing toys with friends", "saying sorry and thank you", "brushing teeth every day",
    "helping mummy at home", "being kind to animals", "telling the truth",
    "waiting patiently", "keeping things clean", "making a new friend",
    "eating healthy food", "being brave in the dark with a friend", "learning to count",
    "learning colours", "caring for plants", "respecting elders",
]

PROMPT = """You write scripts for Tinkaroo Kids, a Hindi YouTube Shorts channel for children aged 2 to 5.
Write ONE original, safe, positive short story. No violence, fear, politics, religion, copyrighted characters or famous songs.

Return ONLY a JSON object with exactly this shape:
{"title": "...", "scenes": [{"narration": "...", "image_prompt": "..."}]}

Rules:
- LANGUAGE AND SCRIPT: all Hindi text (title and narration) must be written in Devanagari script (देवनागरी), for example: एक छोटा सा खरगोश। NEVER use Urdu, Arabic or Roman letters for Hindi words.
- title: Hindi in Devanagari, curious and friendly, under 60 characters, no hashtags.
- Exactly 8 scenes.
- narration: 1 short Hindi sentence in Devanagari (10 to 14 words), very simple words, warm and playful, with a little repetition or a sound word kids can copy. Total narration under 110 words.
- Scene 1 is a hook: a playful question or a happy sound that makes kids want to keep watching.
- Story arc: a beginning, a small problem, a kind solution and a lesson.
- Scene 8 asks the kids one easy question (for example their favourite animal or colour) and ends with a loving call to subscribe to Tinkaroo Kids.
- image_prompt: English. Start with: "cute colorful 3D cartoon for toddlers, bright soft colors, round friendly characters, no text or letters," then describe what happens in that scene, with a different camera view or place from the previous scene.
- Describe the main characters in exactly the same words in every image_prompt so they look the same in all scenes.
- Never use double quotation marks inside any text value.
"""


def is_devanagari_hindi(text):
    """True if the text has Devanagari letters and no Urdu/Arabic-script letters."""
    arabic = sum(1 for c in text if "\u0600" <= c <= "\u06FF" or "\u0750" <= c <= "\u077F" or "\uFB50" <= c <= "\uFEFF")
    deva = sum(1 for c in text if "\u0900" <= c <= "\u097F")
    return arabic == 0 and deva >= 3


def generate_story():
    theme = THEMES[int(time.time() // 43200) % len(THEMES)]
    last_err = None
    for model in GEMINI_MODELS:
        for attempt in range(2):
            try:
                r = requests.post(
                    f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                    headers={"x-goog-api-key": os.environ["GEMINI_API_KEY"].strip(),
                             "Content-Type": "application/json"},
                    json={
                        "contents": [{"parts": [{"text": PROMPT + f"\nToday's theme: {theme}."}]}],
                        "generationConfig": {"responseMimeType": "application/json", "temperature": 1.0},
                    },
                    timeout=120,
                )
                if r.status_code in (404, 429):
                    print(f"{model}: HTTP {r.status_code}, trying the next model")
                    last_err = f"{model} HTTP {r.status_code}: {r.text[:200]}"
                    break
                r.raise_for_status()
                text = r.json()["candidates"][0]["content"]["parts"][0]["text"].strip()
                text = re.sub(r"^```(?:json)?|```$", "", text, flags=re.M).strip()
                story = json.loads(text)
                scenes = story["scenes"][:8]
                assert len(scenes) >= 5 and all("narration" in s and "image_prompt" in s for s in scenes)
                assert is_devanagari_hindi(story.get("title", "")) and all(
                    is_devanagari_hindi(sc["narration"]) for sc in scenes
                ), "Title or narration is not in Devanagari Hindi"
                story["scenes"] = scenes
                print(f"Story written with {model}")
                return story
            except Exception as e:  # bad JSON or temporary API error: retry, then next model
                last_err = f"{model}: {e}"
                print(f"Story attempt failed ({last_err})")
                time.sleep(10)
    raise RuntimeError(f"Could not generate story: {last_err}")


IMAGE_STYLE_HINT = ", subject centered in the middle, simple soft background, vertical story illustration"


def _cloudflare_image(prompt, path):
    """Cloudflare Workers AI (FLUX.1 schnell). Needs CF_ACCOUNT_ID and CF_API_TOKEN."""
    acct = os.getenv("CF_ACCOUNT_ID", "").strip()
    tok = os.getenv("CF_API_TOKEN", "").strip()
    if not acct or not tok:
        return False
    url = f"https://api.cloudflare.com/client/v4/accounts/{acct}/ai/run/@cf/black-forest-labs/flux-1-schnell"
    for attempt in range(3):
        try:
            r = requests.post(url, headers={"Authorization": f"Bearer {tok}"},
                              json={"prompt": (prompt + IMAGE_STYLE_HINT)[:2000]}, timeout=180)
            if r.ok:
                data = r.json()
                img = (data.get("result") or data).get("image")
                if img:
                    path.write_bytes(base64.b64decode(img))
                    return True
            print(f"Cloudflare image attempt {attempt + 1}: HTTP {r.status_code} {r.text[:150]}")
        except Exception as e:
            print(f"Cloudflare image attempt {attempt + 1} failed: {e}")
        time.sleep(10)
    return False


def _pollinations_image(prompt, path, seed):
    """Free Pollinations endpoint. Limited per IP address; 402 means wait for the next free slot."""
    url = (
        "https://image.pollinations.ai/prompt/" + urllib.parse.quote(prompt)
        + f"?width={W}&height={H}&nologo=true&seed={seed}"
    )
    for attempt in range(5):
        wait = 20
        try:
            r = requests.get(url, timeout=180)
            if r.ok and r.headers.get("content-type", "").startswith("image"):
                path.write_bytes(r.content)
                return True
            print(f"Pollinations attempt {attempt + 1}: HTTP {r.status_code}")
            if r.status_code == 402:
                try:
                    wait = min(int(float(r.headers.get("Retry-After", 30))) + 2, 90)
                except ValueError:
                    wait = 30
        except requests.RequestException as e:
            print(f"Pollinations attempt {attempt + 1} failed: {e}")
        time.sleep(wait)
    return False


def fetch_image(prompt, path, seed):
    """Returns the provider name that worked, or None."""
    if _cloudflare_image(prompt, path):
        return "cloudflare"
    if _pollinations_image(prompt, path, seed):
        return "pollinations"
    return None


async def _edge_tts(text, path):
    import edge_tts
    await edge_tts.Communicate(text, VOICE, rate="-10%").save(str(path))


def make_voice(text, path):
    for attempt in range(3):
        try:
            asyncio.run(_edge_tts(text, path))
            if path.exists() and path.stat().st_size > 1000:
                return
        except Exception as e:
            print(f"edge-tts attempt {attempt + 1} failed: {e}")
            time.sleep(5)
    print("Falling back to gTTS")
    from gtts import gTTS
    gTTS(text, lang="hi").save(str(path))


def audio_seconds(path):
    out = subprocess.check_output([
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=nw=1:nk=1", str(path),
    ])
    return float(out)


def _motion(idx, frames):
    """Different camera move for each scene so the video keeps moving."""
    centre = "x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)'"
    kind = idx % 4
    if kind == 0:   # slow zoom in
        return f"z='1+0.14*on/{frames}':{centre}"
    if kind == 1:   # slow zoom out
        return f"z='1.14-0.14*on/{frames}':{centre}"
    if kind == 2:   # pan left to right
        return f"z='1.15':x='(iw-iw/zoom)*on/{frames}':y='ih/2-(ih/zoom/2)'"
    return f"z='1.15':x='(iw-iw/zoom)*(1-on/{frames})':y='ih/2-(ih/zoom/2)'"   # pan right to left


def render_scene(img, aud, dur, out, idx=0):
    """Picture with camera movement + fades + its narration, as one mp4 clip."""
    frames = int(dur * FPS)
    fade = 0.3
    vf = (
        "scale=1620:2880:force_original_aspect_ratio=increase,crop=1620:2880,"
        f"zoompan={_motion(idx, frames)}:d={frames}:s={W}x{H}:fps={FPS},"
        f"fade=t=in:st=0:d={fade},fade=t=out:st={max(dur - fade, 0):.2f}:d={fade},format=yuv420p"
    )
    subprocess.run([
        "ffmpeg", "-y", "-loglevel", "error", "-i", str(img), "-i", str(aud),
        "-filter_complex", f"[0:v]{vf}[v];[1:a]apad,atrim=0:{dur:.2f}[a]",
        "-map", "[v]", "-map", "[a]", "-t", f"{dur:.2f}",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "30", "-maxrate", "900k", "-bufsize", "1800k",
        "-c:a", "aac", "-b:a", "64k", "-ar", "44100", "-ac", "2",
        str(out),
    ], check=True)


def mean_volume(path):
    """Average loudness in dB (about -20 is normal speech). None = no audio stream, -inf = silence."""
    r = subprocess.run(
        ["ffmpeg", "-hide_banner", "-i", str(path), "-vn", "-af", "volumedetect", "-f", "null", "-"],
        capture_output=True, text=True,
    )
    m = re.search(r"mean_volume:\s*(-inf|-?[\d.]+) dB", r.stderr)
    if not m:
        return None
    return float("-inf") if m.group(1) == "-inf" else float(m.group(1))


def add_music(video, music, out):
    """Mix a quiet background track under the narration."""
    subprocess.run([
        "ffmpeg", "-y", "-loglevel", "error", "-i", str(video), "-stream_loop", "-1", "-i", str(music),
        "-filter_complex",
        "[1:a]volume=0.12[m];[0:a][m]amix=inputs=2:duration=first:dropout_transition=0:normalize=0[a]",
        "-map", "0:v", "-map", "[a]", "-c:v", "copy", "-c:a", "aac", "-b:a", "96k", "-shortest", str(out),
    ], check=True)


def join_clips(clips, final):
    lst = OUT / "list.txt"
    lst.write_text("".join(f"file '{c.resolve()}'\n" for c in clips))
    subprocess.run([
        "ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(lst),
        "-c", "copy", "-movflags", "+faststart", str(final),
    ], check=True)


def main():
    OUT.mkdir(exist_ok=True)
    story = generate_story()
    print("Title:", story["title"])
    clips, last_img = [], None
    for i, sc in enumerate(story["scenes"], 1):
        img, aud, clip = OUT / f"s{i}.jpg", OUT / f"s{i}.mp3", OUT / f"s{i}.mp4"
        provider = fetch_image(sc["image_prompt"], img, seed=int(time.time()) + i)
        if provider:
            print(f"Scene {i}: picture from {provider}")
            last_img = img
            if provider == "pollinations":
                time.sleep(16)  # stay under the free rate limit
        elif last_img is not None:
            print(f"Scene {i}: image failed, reusing previous picture")
            img = last_img
        else:
            raise RuntimeError("No image could be generated")
        make_voice(sc["narration"], aud)
        vol = mean_volume(aud)
        print(f"Scene {i}: voice loudness {vol} dB")
        if vol is None or vol < -50:
            raise RuntimeError(f"Scene {i}: the voice file is silent or broken")
        words = len(sc["narration"].split())
        spoken = audio_seconds(aud)
        if spoken < 0.2 * words:
            raise RuntimeError(f"Scene {i}: voice is only {spoken:.1f}s for {words} words, so it is not real speech")
        dur = spoken + 0.6
        render_scene(img, aud, dur, clip, idx=i - 1)
        clips.append(clip)
        print(f"Scene {i} done ({dur:.1f}s)")

    joined, final = OUT / "joined.mp4", OUT / "final.mp4"
    join_clips(clips, joined)
    music = Path("music.mp3")
    if music.exists():
        add_music(joined, music, final)
        print("Background music added")
    else:
        joined.replace(final)
    total = audio_seconds(final)
    vol = mean_volume(final)
    print(f"Final video: {total:.1f}s, loudness {vol} dB")
    if vol is None or vol < -50:
        raise RuntimeError("The final video has no audible sound; not sending it")
    if total < 20:
        raise RuntimeError(f"The final video is only {total:.1f}s long; not sending it")

    title = f"{story['title']} | Tinkaroo Kids #Shorts"[:100]
    desc = ("Tinkaroo Kids पर बच्चों के लिए प्यारी हिंदी कहानी। सुरक्षित और मज़ेदार कंटेंट।\n"
            "#HindiStories #KidsVideo #TinkarooKids #Shorts")
    (OUT / "meta.json").write_text(
        json.dumps({"title": title, "description": desc}, ensure_ascii=False), encoding="utf-8"
    )
    print("Saved out/final.mp4 and out/meta.json")


if __name__ == "__main__":
    main()
