import json, os, subprocess, sys

src, out, script_path = sys.argv[1], sys.argv[2], sys.argv[3]
work = os.path.join(os.path.dirname(os.path.abspath(script_path)), "_narration")
os.makedirs(work, exist_ok=True)
segments = json.load(open(script_path))

def duration(path):
    return float(subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path]).strip())

video_len = duration(src)
placed, cursor = [], 0.0
for i, seg in enumerate(segments):
    wav = os.path.join(work, f"seg{i:02d}.aiff")
    subprocess.run(["say", "-v", "Reed (English (US))", "-r", "180", "-o", wav, seg["text"]], check=True)
    start = max(seg["at"], cursor + 0.4)
    length = duration(wav)
    if start != seg["at"]:
        print(f"seg {i} shifted {seg['at']:.1f}s -> {start:.1f}s")
    if start + length > video_len:
        sys.exit(f"seg {i} runs past the end of the video")
    placed.append((wav, start))
    cursor = start + length

inputs = ["-i", src]
for wav, _ in placed:
    inputs += ["-i", wav]
delays = "".join(f"[{n + 1}:a]adelay={int(start * 1000)}:all=1[a{n}];" for n, (_, start) in enumerate(placed))
mix = "".join(f"[a{n}]" for n in range(len(placed))) + f"amix=inputs={len(placed)}:normalize=0,apad[aout]"
subprocess.run(["ffmpeg", "-loglevel", "error", "-y", *inputs, "-filter_complex", delays + mix,
                "-map", "0:v", "-map", "[aout]", "-c:v", "copy", "-c:a", "aac", "-b:a", "128k",
                "-shortest", out], check=True)
for (wav, start), seg in zip(placed, segments):
    print(f"{int(start // 60):02d}:{start % 60:04.1f}  {seg['text']}")
