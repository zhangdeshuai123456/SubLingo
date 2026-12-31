"""首次使用前下载语音识别模型到本地缓存（只需联网一次，之后全程离线）。

用法（在已安装依赖的 Python 环境中运行）：
    python tools/fetch_model.py                 # 下载默认模型（config.ASR_MODEL，默认 small）
    python tools/fetch_model.py --model medium  # 下载其它 faster-whisper 模型

模型会写入 config.WHISPER_CACHE；已存在时直接提示，不重复下载。
"""
import argparse
import glob
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

os.environ["SUBLINGO_ALLOW_DOWNLOAD"] = "1"   # 仅本次运行允许联网下载模型

from sublingo import config as C  # noqa: E402


def _cached_model_file(model_name):
    """返回已缓存模型的 model.bin 路径；没有缓存则返回 None。

    faster-whisper 通过 huggingface_hub 下载，缓存结构为：
      <WHISPER_CACHE>/models--Systran--faster-whisper-<name>/snapshots/<rev>/model.bin
    """
    repo_id = model_name if "/" in model_name else f"Systran/faster-whisper-{model_name}"
    pattern = os.path.join(
        C.WHISPER_CACHE, "models--" + repo_id.replace("/", "--"), "snapshots", "*", "model.bin"
    )
    hits = glob.glob(pattern)
    return hits[0] if hits else None


def main(argv=None):
    parser = argparse.ArgumentParser(description="下载 SubLingo 语音识别模型到本地缓存")
    parser.add_argument("--model", default=C.ASR_MODEL,
                        help=f"faster-whisper 模型名（默认 {C.ASR_MODEL}）")
    args = parser.parse_args(argv)

    cached = _cached_model_file(args.model)
    if cached:
        print(f"模型 {args.model} 已在本地缓存，无需下载：{cached}")
        return 0

    try:
        from faster_whisper.utils import download_model
    except ImportError as e:
        print(f"缺少依赖 faster-whisper：{e}\n请先执行 pip install -r requirements.txt")
        return 1

    print(f"正在下载 faster-whisper 模型 {args.model} 到：{C.WHISPER_CACHE}")
    print("首次下载 small 约 460MB，取决于网络可能需要几分钟……")
    try:
        download_model(args.model, cache_dir=C.WHISPER_CACHE)
    except Exception as e:
        print(f"下载失败：{e}\n请检查网络连接后重试，或使用 --model 指定其它模型。")
        return 1
    print("模型下载完成，现在可以离线启动 SubLingo 了。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
