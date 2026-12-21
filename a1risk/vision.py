"""Optional retrospective weak labelling with FFmpeg and a local Ollama vision model."""
import base64
import json
import math
import subprocess
import sys
from urllib.request import Request, build_opener

from .annotations import FRAME_PCT
from .bambuddy import NoRedirect, READ_ERRORS

FRACTIONS = tuple(pct / 100 for pct in FRAME_PCT)
STATES = ("spaghetti", "detached", "intact", "unclear")
PROMPT = (
    "Inspect this FDM printer camera frame. Classify spaghetti only for a visible mass of "
    "loose extruded strands, detached only for a visibly displaced print, intact only for a "
    "clearly visible apparently intact print attached to the bed. If the bed is empty, "
    "occluded, too dark, ambiguous or lacks a clear part, use unclear. A support tree or "
    "normal infill can look like strands. Describe the visible evidence briefly."
)
FORMAT = {"type": "object", "properties": {"state": {"type": "string", "enum": list(STATES)},
          "reason": {"type": "string"}}, "required": ["state", "reason"]}


class Ollama:
    def __init__(self, model):
        self.model = model
        self.opener = build_opener(NoRedirect())
        self.base = "http://127.0.0.1:11434/api/"
        with self.opener.open(self.base + "tags", timeout=10) as response:
            models = json.load(response)["models"]
        names = {model, model + ":latest"}
        item = next((m for m in models if m["name"] in names), None)
        if not item or not item.get("digest"):
            raise ValueError("本机 Ollama 缺少指定的模型或模型摘要")
        self.method = f"ollama:{item['name']}@{item['digest']}/frames-v1"

    def classify(self, jpeg):
        body = {"model": self.model, "format": FORMAT, "stream": False,
                "options": {"temperature": 0},
                "messages": [{"role": "user", "content": PROMPT,
                              "images": [base64.b64encode(jpeg).decode("ascii")]}]}
        request = Request(self.base + "chat", data=json.dumps(body).encode(),
                          headers={"Content-Type": "application/json"})
        with self.opener.open(request, timeout=180) as response:
            answer = json.loads(json.load(response)["message"]["content"])
        if answer.get("state") not in STATES or not isinstance(answer.get("reason"), str):
            raise ValueError("视觉模型返回的证据格式有误")
        return {"state": answer["state"], "reason": answer["reason"]}


def media_command(command):
    proc = subprocess.run(command, capture_output=True, timeout=60)
    if proc.returncode != 0:
        raise ValueError(proc.stderr.decode("utf-8", "replace")[-350:])
    return proc.stdout


def sample_frames(path):
    try:
        import av
    except ImportError:
        av = None
    if av is not None:
        from .desktop import sample_video
        yield from sample_video(path)
        return
    duration = float(media_command(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                                   "-of", "csv=p=0", str(path)]))
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError("录像时长无效")
    for fraction in FRACTIONS:
        second = round(duration * fraction, 3)
        frame = media_command(["ffmpeg", "-v", "error", "-ss", str(second), "-i", str(path),
                               "-frames:v", "1", "-vf", "scale=640:-2", "-f", "image2pipe",
                               "-vcodec", "mjpeg", "pipe:1"])
        yield second, frame


def verdict(evidence, machine_state):
    states = [frame["state"] for frame in evidence]
    failures = {"spaghetti", "detached"}
    if any(a in failures and b in failures for a, b in zip(states, states[1:])):
        return "visible_failure"
    if machine_state == "completed" and states[-2:] == ["intact", "intact"] and not failures.intersection(states):
        return "visibly_complete"
    return "unknown"


def analyze(store, source, detector):
    rows = store.db.execute("""
        SELECT run,video,state FROM runs r WHERE source=? AND video IS NOT NULL
          AND NOT EXISTS (SELECT 1 FROM released_videos v WHERE (v.source,v.run,v.video)=(r.source,r.run,r.video))
          AND lower(state) IN ('completed','failed','cancelled','aborted')
          AND NOT EXISTS (SELECT 1 FROM observations o WHERE o.source=r.source AND o.run=r.run
              AND o.origin='vision' AND o.video=r.video AND o.method=(? || '/' || lower(r.state)))
        ORDER BY run
    """, (source, detector.method)).fetchall()
    done = errors = 0
    from .privacy import paused
    for row in rows:
        if paused(store.root):
            break
        try:
            evidence = []
            for second, frame in sample_frames(store.object_path(row["video"])):
                if paused(store.root):
                    break
                result = detector.classify(frame) if frame else {"state": "unclear", "reason": "无可解码画面"}
                evidence.append({"second": second, **result})
            if paused(store.root):
                break
            state = row["state"].lower()
            store.observe(source, row["run"], "vision", detector.method + "/" + state,
                          verdict(evidence, state), row["video"], evidence)
            done += 1
        except (*READ_ERRORS, KeyError, subprocess.TimeoutExpired) as exc:
            errors += 1
            print(f"run {row['run']} vision: {exc}", file=sys.stderr)
    return {"analyzed": done, "vision_errors": errors}
