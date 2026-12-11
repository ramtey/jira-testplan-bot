import hashlib, json, os, subprocess, sys

src, out, script_path = sys.argv[1], sys.argv[2], sys.argv[3]
# Brian (male narrator). Clips are cached per voice so a voice change never reuses old clips.
voice = os.environ.get("ELEVENLABS_VOICE_ID") or os.environ.get("VOICE_ID") or "nPczCjzI2devNBz1zQrb"
work = os.path.join(os.path.dirname(os.path.abspath(script_path)), "_narration_eleven", voice)
os.makedirs(work, exist_ok=True)
segments = json.load(open(script_path))
key = os.environ["ELEVENLABS_API_KEY"]

def duration(path):
    return float(subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path]).strip())

def tts(text, path, prev_text, next_text):
    # previous_text/next_text let the model carry intonation across lines, so each
    # clip continues the sentence before it instead of restarting as an opener.
    if os.path.exists(path):
        return
    r = subprocess.run(["curl", "-sS", "--fail-with-body", "-o", path, "-X", "POST",
        f"https://api.elevenlabs.io/v1/text-to-speech/{voice}?output_format=mp3_44100_128",
        "-H", "xi-api-key: " + key, "-H", "Content-Type: application/json", "-H", "Accept: audio/mpeg",
        "-d", json.dumps({"text": text, "model_id": "eleven_multilingual_v2",
                          "previous_text": prev_text, "next_text": next_text})], capture_output=True, text=True)
    if r.returncode != 0:
        msg = open(path).read()[:300] if os.path.exists(path) else r.stderr
        if os.path.exists(path): os.remove(path)
        sys.exit(f"tts failed: {msg}")

video_len = duration(src)
placed, cursor = [], 0.0
for i, seg in enumerate(segments):
    prev_text = segments[i - 1]["text"] if i else ""
    next_text = segments[i + 1]["text"] if i + 1 < len(segments) else ""
    # Cache by content + neighbours: editing one line re-renders it and the lines
    # beside it (their context changed), and nothing stale is ever reused.
    tag = hashlib.sha1(json.dumps([seg["text"], prev_text, next_text]).encode()).hexdigest()[:10]
    mp3 = os.path.join(work, f"seg{i:02d}-{tag}.mp3")
    tts(seg["text"], mp3, prev_text, next_text)
    start = max(seg["at"], cursor + 0.4)
    length = duration(mp3)
    if start != seg["at"]:
        print(f"seg {i} shifted {seg['at']:.1f}s -> {start:.1f}s")
    if start + length > video_len:
        sys.exit(f"seg {i} runs past the end of the video")
    placed.append((mp3, start))
    cursor = start + length

inputs = ["-i", src]
for a, _ in placed:
    inputs += ["-i", a]
delays = "".join(f"[{n + 1}:a]adelay={int(s * 1000)}:all=1[a{n}];" for n, (_, s) in enumerate(placed))
mix = "".join(f"[a{n}]" for n in range(len(placed))) + f"amix=inputs={len(placed)}:normalize=0,apad[aout]"
subprocess.run(["ffmpeg", "-loglevel", "error", "-y", *inputs, "-filter_complex", delays + mix,
                "-map", "0:v", "-map", "[aout]", "-c:v", "copy", "-c:a", "aac", "-b:a", "128k",
                "-shortest", out], check=True)
print("done", out)
