"""ストア用アイコン素材の生成。

- Square44x44Logo.png を透過対応の正しい縮小で作り直す（黒い縁の汚れ対策）
- Explorer のファイルアイコン用に targetsize バリエーションを追加する
  （これが無いと小アイコン表示で真っ白になる）
- 小さいサイズ（16/20/24）は exe の .ico と同じ赤い PDF バッジを使う
"""
from pathlib import Path

from PIL import Image
import io

REPO = str(Path(__file__).resolve().parents[2])
OUT = f"{REPO}/msix-test/icons"

ico = Image.open(f"{REPO}/assets/kinako_pdf.ico")

def ico_frame(size):
    ico.size = (size, size)
    return ico.convert("RGBA").copy()

master = ico_frame(256)          # 犬の原画（256）
badge24 = ico_frame(24)          # 赤バッジ（24）
badge16 = ico_frame(16)          # 赤バッジ（16）

def resize_premul(img, size):
    """透過ピクセルの黒が縁に滲まないよう、乗算済みアルファで縮小する。"""
    pre = img.convert("RGBa")
    out = pre.resize((size, size), Image.LANCZOS)
    return out.convert("RGBA")

# ベース 44x44 を作り直し
resize_premul(master, 44).save(f"{OUT}/Square44x44Logo.png")

# targetsize（Explorer のファイルアイコン・スタート等）
dog_sizes = [30, 32, 36, 40, 48, 60, 64, 72, 80, 96, 256]
for s in dog_sizes:
    resize_premul(master, s).save(f"{OUT}/Square44x44Logo.targetsize-{s}.png")
badge24.save(f"{OUT}/Square44x44Logo.targetsize-24.png")
badge16.save(f"{OUT}/Square44x44Logo.targetsize-16.png")
resize_premul(badge24, 20).save(f"{OUT}/Square44x44Logo.targetsize-20.png")

# altform-unplated（タスクバー等、背景なし表示用）
for s, src in [(16, badge16), (24, badge24)]:
    src.save(f"{OUT}/Square44x44Logo.altform-unplated_targetsize-{s}.png")
for s in [32, 48, 256]:
    resize_premul(master, s).save(f"{OUT}/Square44x44Logo.altform-unplated_targetsize-{s}.png")

print("generated in", OUT)
