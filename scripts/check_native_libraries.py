"""带原生代码的那几个库放进同一个进程真跑一遍:会不会把后端整个带崩。

它们崩的时候没有 Python 异常可接,进程直接没了;谁跟谁放在一起会崩,只有在真的系统上跑过才知道。每一组单独
起一个进程,崩了看退出码和 faulthandler 留下的栈。模型缓存放在带中文的目录里:Windows 用户名是中文时就是这样。

用法: python scripts/check_native_libraries.py
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

PIECES = {
    # 听写
    "sherpa": """
        from core.asr.sensevoice_asr import SenseVoiceASR
        import numpy as np
        ear = SenseVoiceASR()
        assert ear._sherpa, "没用上 sherpa-onnx"
        for _ in range(5):
            ear.transcribe(np.sin(np.arange(32000) / 20).astype("float32") * 0.2)
    """,
    # 听写的退路
    "whisper": """
        from faster_whisper import WhisperModel
        import numpy as np
        list(WhisperModel("tiny", compute_type="int8").transcribe(np.zeros(32000, "float32"))[0])
    """,
    # 念出来
    "kokoro": """
        import asyncio, time
        from core.tts import kokoro_engine as k
        k.kick_background_fetch()
        for _ in range(240):
            if k.model_files_present():
                break
            time.sleep(1)
        assert k.model_files_present(), "模型没下下来"
        for _ in range(2):
            asyncio.run(k.KokoroTTSEngine().synthesize("你好,今天用 Python 写点东西。"))
    """,
    # 同上,但 Python 的包装在带中文的目录里(Windows 用户名是中文时就是这样)
    "kokoro_cn": """
        import asyncio, importlib.util, os, pathlib, shutil, tempfile
        from core.tts import kokoro_engine as k
        home = pathlib.Path(tempfile.mkdtemp()) / "张三"
        shutil.copytree(pathlib.Path(importlib.util.find_spec("espeakng_loader").origin).parent, home / "espeakng_loader")
        sys.path.insert(0, str(home))
        import espeakng_loader
        assert "张三" in espeakng_loader.get_data_path()
        print("  espeak 的数据目录", espeakng_loader.get_data_path(), "→", k._espeak_data())
        wav = asyncio.run(k.KokoroTTSEngine().synthesize("你好,今天用 Python 写点东西。"))
        assert pathlib.Path(wav).stat().st_size > 20000, "没念出声"
        os.environ["GALAXY_KOKORO_DIR"] = str(home / "kokoro")  # 仓库也放在带中文的目录里
        print("  →", k._espeak_data())
    """,
    # 录音、断句
    "audio": """
        import sounddevice, webrtcvad
        for _ in range(20):
            sounddevice.query_devices()
            webrtcvad.Vad(2).is_speech(bytes(640), 16000)
        if sys.platform == "win32":
            import pyaudiowpatch
            for _ in range(5):
                pyaudiowpatch.PyAudio().terminate()
    """,
    # 读窗口里的控件、截屏、动鼠标
    "desktop": """
        import gc
        from core import desktop_automation as da
        if sys.platform == "win32":
            for _ in range(8):
                run, why = da._make_windows_uia()
                assert run, why
                ui = da._uia_manager.uia
                da._uia_thread.submit(ui.get_desktop_tree, 2).result()
                da._uia_thread.submit(ui.get_foreground_window_tree, 3).result()
                gc.collect()
            from PIL import ImageGrab
            for _ in range(5):
                ImageGrab.grab()
        print(da.summary_line())
    """,
    # 剪贴板:别的设备发来的字要放得进去、一字不差地读得出来
    "clipboard": """
        if sys.platform == "win32":
            from core.system_api.windows_adapter import WindowsAdapter
            api = WindowsAdapter()
            for text in ("你好,🙂 中文", "  two\\nlines  ", "x" * 200000) * 5:
                put = api.set_clipboard(text)
                assert put.success, put
                got = api.get_clipboard()
                assert got.success and got.text == text, (got.success, len(got.text or ""), got)
    """,
    # 事件循环
    "loop": """
        import asyncio, importlib
        fast = importlib.import_module("winloop" if sys.platform == "win32" else "uvloop")
        async def busy():
            for _ in range(200):
                await asyncio.gather(*(asyncio.to_thread(sum, range(1000)) for _ in range(8)))
                await asyncio.sleep(0.01)
        loop = fast.new_event_loop()
        loop.run_until_complete(busy())
    """,
}

ALONE = [[name] for name in PIECES]
TOGETHER = [name for name in PIECES if name != "kokoro_cn"]  # 它和 kokoro 是同一个库换了个地方,一个进程里只会有一个
GROUPS = [*ALONE, ["desktop", "desktop", "desktop"], TOGETHER, TOGETHER[::-1]]


def _program(names: list) -> str:
    body = "import sys, threading, traceback, faulthandler\nfaulthandler.enable()\nwrong = []\n"
    body += (
        "def run(name, code):\n    try:\n        exec(code, {'sys': sys})\n        print('  ok', name, flush=True)\n"
    )
    body += "    except BaseException:\n        wrong.append(name); print('  错', name); traceback.print_exc()\n"
    body += f"work = {[(name, textwrap.dedent(PIECES[name])) for name in names]!r}\n"
    body += "threads = [threading.Thread(target=run, args=one) for one in work]\n"
    body += "[t.start() for t in threads]; [t.join() for t in threads]\n"
    return body + "sys.exit(9 if wrong else 0)\n"


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
    os.environ["HF_HOME"] = str(Path(tempfile.mkdtemp()) / "李四" / "huggingface")
    bad = []
    for names in GROUPS:
        print(f"―― {' + '.join(names)}", flush=True)
        try:
            code = subprocess.run(
                [sys.executable, "-X", "utf8", "-c", _program(names)], cwd=ROOT, timeout=600
            ).returncode
        except subprocess.TimeoutExpired:
            code = -1
        print(f"   退出码 {code} ({code & 0xFFFFFFFF:#x})", flush=True)
        if code:
            bad.append(f"{' + '.join(names)}: {code & 0xFFFFFFFF:#x}")
    print("\n".join(f"✗ {line}" for line in bad) or "✓ 放在一起都不崩")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
