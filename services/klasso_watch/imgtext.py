# -*- coding: utf-8 -*-
"""Image transcription for announcements / conversations: a vision model reads text / tables in images into the school
content cache's image_caption for search; originals are archived to the NAS.
Transcription goes through gideon.agents.runner (Qwen vision first, then Codex / Claude); if the whole chain is unavailable
it returns "" (never blocks watching). Archiving is best effort: ssh nas writes NAS_ROOT/<key hash>/imgN.ext, failures are
only logged. run / agent are injectable (tests)."""
from __future__ import annotations

import hashlib
import os
import shlex
import subprocess
from pathlib import Path

NAS = "nas"
# Relative to the ai_agent home; override with GIDEON_SCHOOL_IMG_ROOT (e.g. a family shared folder on the NAS)
NAS_ROOT = os.environ.get("GIDEON_SCHOOL_IMG_ROOT", "gideon/school-images").rstrip("/")
MAX_TEXT = 6000
SSH = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8"]

# Transcription prompt (Chinese by design: output feeds the family's Chinese search assistant).
PROMPT = ("下面是学校公告 / 老师消息里的附图,按顺序是 图1 … 图{n}。请把每张图里的全部文字原样转写成纯文字(中英文都保留);"
          "遇到表格 / 日程表,逐行输出,每行用「 | 」分隔列,保留表头、日期、班级、星期等所有行列,不要概括、不要省略、不要编造看不清的内容(写「[看不清]」)。"
          "纯照片没有文字就写一句话说明画面。输出格式:每张图以「【图i】」开头。只输出转写,不要别的话。{ctx}")


def transcribe(paths: list[Path], ctx: str = "", *, agent=None) -> str:
    """Transcribe several images in one call; returns text ("" = unreadable)."""
    if not paths:
        return ""
    if agent is None:
        from gideon.agents.runner import AgentTask, run_agent

        def agent(prompt: str, imgs: tuple[str, ...]) -> str:
            r = run_agent(AgentTask(name="klasso-image-text", prompt=prompt, expect="text", images=imgs, tools="none",
                                    timeout_sec=900, priority="background"))
            return r.text if r.ok else ""
    try:
        out = agent(PROMPT.format(n=len(paths), ctx=(f"\n背景:{ctx[:300]}" if ctx else "")), tuple(str(p) for p in paths))
    except (OSError, RuntimeError, ValueError):      # Transcription failure must not break watching
        return ""
    return (out or "").strip()[:MAX_TEXT]


def archive(key: str, paths: list[Path], *, run=None, log=print) -> str:
    """Archive originals to the NAS; returns the directory name ("" = not saved)."""
    run = run or (lambda argv, data: subprocess.run(argv, input=data, capture_output=True, timeout=60).returncode)
    d = f"{NAS_ROOT}/{hashlib.sha1(key.encode()).hexdigest()[:12]}"
    ok = True
    for p in paths:
        try:
            cmd = f"mkdir -p {shlex.quote(d)} && cat > {shlex.quote(d + '/' + p.name)}"
            if run([*SSH, NAS, cmd], p.read_bytes()) != 0:
                ok = False
        except (OSError, subprocess.SubprocessError) as e:
            log(f"NAS archive failed {type(e).__name__}: {str(e)[:100]}")
            ok = False
    return d if ok and paths else ""
