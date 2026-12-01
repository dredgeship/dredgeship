"""本地语音转文字：faster-whisper small（复用 homework3 已下载的模型）。

对齐 homework3 里验证过效果好的整套配置：
- small 模型（比 large-v3-turbo 在 CPU 上更稳更快）
- initial_prompt 把输出钉在简体中文
- temperature=0.0 稳定解码（greedy）
- VAD 过滤静音段，抑制长音频幻觉
"""
from __future__ import annotations

import os
import tempfile
from typing import Any

_model = None

# 复用 homework3 下载好的 small 模型（约 461MB）。
# download_root 指向模型仓库根目录，faster-whisper 会自行定位 snapshots/ 下的 model.bin。
DEFAULT_DOWNLOAD_ROOT = r"D:\projects\software_engineering\homework3\.data\models\whisper"
DEFAULT_MODEL_SIZE = "small"

# 领域提示：除了提示场景，还负责把输出钉在简体中文（不加它 Whisper 偶尔输出繁体）
INITIAL_PROMPT = "以下是普通话学习复述的语音，请用简体中文转写。"

# 繁转简后处理：initial_prompt 只能降低繁体概率，长音频仍可能漂移到繁体。
# 程序层直接繁转简，零成本、确定性，不依赖大模型。
try:
    from opencc import OpenCC

    _T2S = OpenCC("t2s")
except Exception:  # noqa: BLE001 - 没装 opencc 时跳过，识别照常，只是不转简体
    _T2S = None


def _get_model():
    global _model
    if _model is None:
        from faster_whisper import WhisperModel

        _model = WhisperModel(
            os.getenv("WHISPER_MODEL_SIZE", DEFAULT_MODEL_SIZE),
            device="cpu",
            compute_type="int8",
            download_root=os.getenv("WHISPER_ROOT", DEFAULT_DOWNLOAD_ROOT),
        )
    return _model


def transcribe(audio_bytes: bytes) -> dict[str, Any]:
    """把音频字节转成文本。返回 {"text": "..."}"""
    model = _get_model()
    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as f:
        f.write(audio_bytes)
        tmp = f.name
    try:
        segments, _ = model.transcribe(
            tmp,
            language="zh",
            beam_size=1,                       # small 模型 beam=1 就够，越大越慢收益越低
            temperature=0.0,                   # greedy 解码，最稳定
            initial_prompt=INITIAL_PROMPT,     # 钉在简体中文
            vad_filter=True,                   # 过滤静音段，防长音频幻觉
            vad_parameters={"min_silence_duration_ms": 300},
            condition_on_previous_text=False,  # 防止上一段错字污染下一段
        )
        text = "".join(s.text for s in segments).strip()
        if _T2S is not None:
            text = _T2S.convert(text)
    finally:
        os.unlink(tmp)
    return {"text": text}
