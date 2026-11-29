"""Tinkaroo Kids daily Hindi Short.

Gemini story -> Pollinations images -> edge-tts voice -> ffmpeg video.
Writes out/final.mp4 and out/meta.json (title + description). The GitHub workflow then
publishes the file and sends it to a Make.com webhook, and Make uploads it to YouTube.
Environment variables:
  GEMINI_API_KEY   required
"""
import asyncio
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
- title: Hindi, under 60 characters, no hashtags.
- Exactly 5 scenes.
- narration: 1 to 2 short Hindi sentences (18 to 22 words), simple words, a little repetition, warm friendly tone. Total narration under 100 words.
- Story arc: a beginning, a small problem, a kind solution and a lesson. Scene 5 ends with a loving call to subscribe to Tinkaroo Kids.
- image_prompt: English. Start with: "cute colorful 3D cartoon for toddlers, bright soft colors, round friendly characters, no text or letters," then describe what happens in that scene.
- Describe the main characters in exactly the same words in every image_prompt so they look the same in all scenes.
- Never use double quotation marks inside any text value.
"""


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
                scenes = story["scenes"][:5]
                assert len(scenes) >= 3 and all("narration" in s and "image_prompt" in s for s in scenes)
                story["scenes"] = scenes
                print(f"Story written with {model}")
                return story
            except Exception as e:  # bad JSON or temporary API error: retry, then next model
                last_err = f"{model}: {e}"
                print(f"Story attempt failed ({last_err})")
                time.sleep(10)
    raise RuntimeError(f"Could not generate story: {last_err}")


def fetch_image(prompt, path, seed):
    url = (
        "https://image.pollinations.ai/prompt/" + urllib.parse.quote(prompt)
        + f"?width={W}&height={H}&nologo=true&seed={seed}"
    )
    for attempt in range(5):
        try:
            r = requests.get(url, timeout=180)
            if r.ok and r.headers.get("content-type", "").startswith("image"):
                path.write_bytes(r.content)
                return True
            print(f"Image attempt {attempt + 1}: HTTP {r.status_code}")
        except requests.RequestException as e:
            print(f"Image attempt {attempt + 1} failed: {e}")
        time.sleep(20)  # anonymous tier is rate limited
    return False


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


def render_scene(img, aud, dur, out):
    """Image with slow zoom + its narration, as one mp4 clip."""
    frames = int(dur * FPS)
    vf = (
        "scale=1620:2880:force_original_aspect_ratio=increase,crop=1620:2880,"
        "zoompan=z='min(zoom+0.0006,1.12)':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)'"
        f":d={frames}:s={W}x{H}:fps={FPS},format=yuv420p"
    )
    subprocess.run([
        "ffmpeg", "-y", "-loglevel", "error", "-i", str(img), "-i", str(aud),
        "-filter_complex", f"[0:v]{vf}[v];[1:a]apad,atrim=0:{dur:.2f}[a]",
        "-map", "[v]", "-map", "[a]", "-t", f"{dur:.2f}",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "28", "-maxrate", "1200k", "-bufsize", "2400k",
        "-c:a", "aac", "-b:a", "64k", "-ar", "44100", "-ac", "2",
        str(out),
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
        if fetch_image(sc["image_prompt"], img, seed=int(time.time()) + i):
            last_img = img
        elif last_img is not None:
            print(f"Scene {i}: image failed, reusing previous picture")
            img = last_img
        else:
            raise RuntimeError("No image could be generated")
        time.sleep(16)  # stay under the anonymous rate limit
        make_voice(sc["narration"], aud)
        dur = audio_seconds(aud) + 0.6
        render_scene(img, aud, dur, clip)
        clips.append(clip)
        print(f"Scene {i} done ({dur:.1f}s)")

    final = OUT / "final.mp4"
    join_clips(clips, final)
    total = audio_seconds(final)
    print(f"Final video: {total:.1f}s")

    title = f"{story['title']} | Tinkaroo Kids #Shorts"[:100]
    desc = ("Tinkaroo Kids पर बच्चों के लिए प्यारी हिंदी कहानी। सुरक्षित और मज़ेदार कंटेंट।\n"
            "#HindiStories #KidsVideo #TinkarooKids #Shorts")
    (OUT / "meta.json").write_text(
        json.dumps({"title": title, "description": desc}, ensure_ascii=False), encoding="utf-8"
    )
    print("Saved out/final.mp4 and out/meta.json")


if __name__ == "__main__":
    main()
