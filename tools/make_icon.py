"""生成 SubLingo 应用图标 sublingo/assets/sublingo.ico。

用法：
    python tools/make_icon.py
    python tools/make_icon.py --preview   # 同时输出 256px PNG 预览（写入应用数据目录）

图标设计：深色圆角底板 + 浅蓝 "SL" 标识 + 底部字幕条，与托盘/悬浮窗的深色风格一致。
依赖 Pillow（已随托盘安装）。
"""
import argparse
import os
import sys

from PIL import Image, ImageDraw, ImageFont

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from sublingo import config as C  # noqa: E402

ICON_PATH = os.path.join(ROOT, "sublingo", "assets", "sublingo.ico")
PREVIEW_PATH = os.path.join(C.DATA_DIR, "sublingo_icon_preview.png")

BASE = 1024
SIZES = [(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (24, 24), (16, 16)]


def _pick_font(size):
    windir = os.environ.get("WINDIR") or os.environ.get("SystemRoot") or ""
    fonts_dir = os.path.join(windir, "Fonts") if windir else ""
    candidates = [
        os.path.join(fonts_dir, name)
        for name in ("segoeuib.ttf", "arialbd.ttf", "msyhbd.ttc", "simhei.ttf")
    ] if fonts_dir else []
    for path in candidates:
        if os.path.isfile(path):
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                continue
    return ImageFont.load_default()


def _vertical_gradient(size, top, bottom):
    img = Image.new("RGB", (1, size), top)
    px = img.load()
    for y in range(size):
        t = y / max(1, size - 1)
        px[0, y] = tuple(int(top[i] + (bottom[i] - top[i]) * t) for i in range(3))
    return img.resize((size, size))


def build_image():
    # 1) 圆角底板：深色纵向渐变 + 细描边
    gradient = _vertical_gradient(BASE, (36, 46, 68), (14, 18, 28)).convert("RGBA")
    mask = Image.new("L", (BASE, BASE), 0)
    md = ImageDraw.Draw(mask)
    inset = 24
    md.rounded_rectangle(
        [inset, inset, BASE - inset, BASE - inset],
        radius=int(BASE * 0.21),
        fill=255,
    )
    img = Image.new("RGBA", (BASE, BASE), (0, 0, 0, 0))
    img.paste(gradient, (0, 0), mask)

    d = ImageDraw.Draw(img)
    d.rounded_rectangle(
        [inset, inset, BASE - inset, BASE - inset],
        radius=int(BASE * 0.21),
        outline=(96, 148, 208, 210),
        width=14,
    )

    # 2) 主标识 "SL"：浅蓝加粗，居中偏上
    font = _pick_font(int(BASE * 0.44))
    text = "SL"
    bbox = d.textbbox((0, 0), text, font=font)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    tx = (BASE - tw) // 2 - bbox[0]
    ty = int(BASE * 0.40) - th // 2 - bbox[1]
    # 轻微投影增强小尺寸可读性
    d.text((tx, ty + 14), text, font=font, fill=(8, 12, 20, 200))
    d.text((tx, ty), text, font=font, fill=(127, 211, 255, 255))

    # 3) 字幕条：一条亮色主字幕 + 一条浅蓝副字幕，暗示"实时双语字幕"
    bar_w1 = int(BASE * 0.50)
    bar_h = int(BASE * 0.062)
    x1 = (BASE - bar_w1) // 2
    y1 = int(BASE * 0.685)
    d.rounded_rectangle([x1, y1, x1 + bar_w1, y1 + bar_h], radius=bar_h // 2, fill=(242, 247, 255, 245))

    bar_w2 = int(BASE * 0.30)
    x2 = (BASE - bar_w2) // 2
    y2 = y1 + bar_h + int(BASE * 0.035)
    d.rounded_rectangle([x2, y2, x2 + bar_w2, y2 + bar_h], radius=bar_h // 2, fill=(127, 211, 255, 235))
    return img


def main():
    parser = argparse.ArgumentParser(description="生成 SubLingo 应用图标")
    parser.add_argument("--preview", action="store_true", help="额外输出 256px PNG 预览")
    args = parser.parse_args()

    img = build_image()
    os.makedirs(os.path.dirname(ICON_PATH), exist_ok=True)
    # 以 256px 为基础帧，携带多尺寸帧，供托盘/资源管理器/快捷方式在不同 DPI 下选用
    base = img.resize((256, 256), Image.Resampling.LANCZOS)
    frames = [base]
    for size in SIZES[1:]:
        frames.append(img.resize(size, Image.Resampling.LANCZOS))
    base.save(ICON_PATH, format="ICO", sizes=SIZES, append_images=frames[1:])
    print("已生成:", ICON_PATH, os.path.getsize(ICON_PATH), "bytes")

    if args.preview:
        os.makedirs(os.path.dirname(PREVIEW_PATH), exist_ok=True)
        base.save(PREVIEW_PATH)
        print("预览图:", PREVIEW_PATH)


if __name__ == "__main__":
    sys.exit(main())
