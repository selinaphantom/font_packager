import os
import sys
import time
import csv
import argparse
import zipfile
import re
import unicodedata
import statistics

from pathlib import PurePosixPath
from collections import defaultdict

import fontforge

# 筆跡粗細統一功能需要 shapely（pip install shapely）；沒裝也能打包，只是不能調整粗細
try:
    from shapely.geometry import Polygon
    from shapely.ops import unary_union
    HAVE_SHAPELY = True
except ImportError:
    HAVE_SHAPELY = False


EM_SIZE = 1000
ASCENT = 800
DESCENT = 200

MARGIN = 20                  # --fixed-width 時，字的左右最小留白
BOX_SIZE = 300               # 田字格（300x300）對應整個字框（1000）

NUM = r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?"


# ----------------------------------------------------------------------
# SVG 解析
# ----------------------------------------------------------------------

def get_attr(tag, name):
    m = re.search(r"\s" + name + r"\s*=\s*(?:\"([^\"]*)\"|'([^']*)')", tag)
    if not m:
        return None
    return m.group(1) if m.group(1) is not None else m.group(2)


def path_is_filled(tag):
    fill = get_attr(tag, "fill")
    style = get_attr(tag, "style") or ""
    m = re.search(r"fill\s*:\s*([^;]+)", style)
    if m:
        fill = m.group(1).strip()
    if fill is None:
        return True
    fill = fill.strip().lower()
    if fill in ("none", "transparent"):
        return False
    if fill.startswith("#"):
        h = fill[1:]
        if len(h) == 3:
            h = "".join(c * 2 for c in h)
        if len(h) == 6:
            try:
                r, g, b = (int(h[i:i + 2], 16) for i in (0, 2, 4))
            except ValueError:
                return True
            if 0.299 * r + 0.587 * g + 0.114 * b > 215:
                return False
    return True


def parse_path(d):
    tokens = re.findall(r"[A-Za-z]|" + NUM, d)
    contours = []
    cur = None
    x = y = sx = sy = 0.0
    cmd = None
    i = 0

    def close():
        nonlocal cur
        if cur and len(cur) >= 3:
            contours.append(cur)
        cur = None

    while i < len(tokens):
        t = tokens[i]
        if t.isalpha():
            cmd = t
            i += 1
            if cmd in ("Z", "z"):
                close()
                x, y = sx, sy
            elif cmd.upper() not in ("M", "L", "H", "V"):
                raise ValueError("不支援的 path 指令：" + cmd)
            continue

        if cmd is None or cmd in ("Z", "z"):
            raise ValueError("path 格式異常")

        up = cmd.upper()
        rel = cmd.islower()

        if up in ("M", "L"):
            nx, ny = float(tokens[i]), float(tokens[i + 1])
            i += 2
            if rel:
                nx, ny = nx + x, ny + y
            if up == "M":
                close()
                cur = [(nx, ny)]
                sx, sy = nx, ny
                cmd = "l" if rel else "L"      # M 後面接的座標視為 lineto
            else:
                if cur is None:
                    cur = [(x, y)]
                cur.append((nx, ny))
            x, y = nx, ny
        else:
            v = float(tokens[i])
            i += 1
            if up == "H":
                nx, ny = (x + v if rel else v), y
            else:
                nx, ny = x, (y + v if rel else v)
            if cur is None:
                cur = [(x, y)]
            cur.append((nx, ny))
            x, y = nx, ny

    close()
    return contours


def parse_svg_contours(svg_text):
    if "transform=" in svg_text:
        raise ValueError("SVG 含 transform，請先展平")
    contours = []
    for tag in re.findall(r"<path\b[^>]*>", svg_text, flags=re.S):
        if not path_is_filled(tag):
            continue
        d = get_attr(tag, "d")
        if d:
            contours.extend(parse_path(d))
    if not contours:
        raise ValueError("SVG 裡沒有可用的輪廓")
    return contours


def parse_canvas_size(svg_text):
    m = re.search(r'viewBox\s*=\s*"([^"]*)"', svg_text)
    if m:
        nums = re.findall(NUM, m.group(1))
        if len(nums) == 4:
            w, h = abs(float(nums[2])), abs(float(nums[3]))
            if max(w, h) > 0:
                return max(w, h)

    sizes = []
    for attr in ("width", "height"):
        m = re.search(r'<svg[^>]*\s' + attr + r'\s*=\s*"\s*(-?\d*\.?\d+)', svg_text)
        if m:
            sizes.append(abs(float(m.group(1))))
    if sizes and max(sizes) > 0:
        return max(sizes)
    return None


def parse_canvas_center(svg_text):
    m = re.search(r'viewBox\s*=\s*"([^"]*)"', svg_text)
    if m:
        nums = re.findall(NUM, m.group(1))
        if len(nums) == 4:
            x, y, w, h = (float(n) for n in nums)
            if w > 0 and h > 0:
                return x + w / 2, y + h / 2
    w = re.search(r'<svg[^>]*\swidth\s*=\s*"\s*(\d*\.?\d+)', svg_text)
    h = re.search(r'<svg[^>]*\sheight\s*=\s*"\s*(\d*\.?\d+)', svg_text)
    if w and h:
        return float(w.group(1)) / 2, float(h.group(1)) / 2
    return None



def to_font_space(contours, center, scale):
    if center is None:
        xs = [p[0] for c in contours for p in c]
        ys = [p[1] for c in contours for p in c]
        cx, cy = (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2
    else:
        cx, cy = center
    em_center_y = (ASCENT - DESCENT) / 2
    return [[((x - cx) * scale, em_center_y - (y - cy) * scale) for x, y in c]
            for c in contours]


def is_wide(cp):
    return unicodedata.east_asian_width(chr(cp)) in ("F", "W")


def get_glyph_width(cp):
    return 1000 if is_wide(cp) else 600


def place_contours(contours, cp, args):
    xs = [p[0] for c in contours for p in c]
    x0, x1 = min(xs), max(xs)

    ink = x1 - x0
    if args.fixed_width:
        width = max(get_glyph_width(cp), int(round(ink + 2 * MARGIN)))
    else:
        width = int(round(ink + 2 * args.pad))

    dx = width / 2 - (x0 + x1) / 2
    return [[(x + dx, y) for x, y in c] for c in contours], width


def draw_contours(glyph, contours):
    pen = glyph.glyphPen()
    for pts in contours:
        pen.moveTo(pts[0])
        for p in pts[1:]:
            pen.lineTo(p)
        pen.closePath()
    pen = None



def contours_to_geom(contours):
    items = []
    for c in contours:
        p = Polygon(c)
        ccw = p.exterior.is_ccw
        if not p.is_valid:
            p = p.buffer(0)
        if p.is_empty or p.area < 1e-6:
            continue
        items.append((p.area, ccw, p))
    if not items:
        return None
    ref = max(items, key=lambda t: t[0])[1]
    outers = [p for _, ccw, p in items if ccw == ref]
    holes = [p for _, ccw, p in items if ccw != ref]
    geom = unary_union(outers)
    if holes:
        geom = geom.difference(unary_union(holes))
    return geom


def geom_to_contours(geom):
    if geom is None or geom.is_empty:
        return []
    if geom.geom_type == "Polygon":
        polys = [geom]
    else:
        polys = [g for g in getattr(geom, "geoms", []) if g.geom_type == "Polygon"]
    out = []
    for p in polys:
        out.append(list(p.exterior.coords)[:-1])
        for ring in p.interiors:
            out.append(list(ring.coords)[:-1])
    return [c for c in out if len(c) >= 3]


def estimate_stroke(geom):
    if geom is None or geom.is_empty or geom.length <= 0:
        return None
    return 2.0 * geom.area / geom.length


def offset_contours(geom, delta):
    g = geom.buffer(delta / 2.0, 8).simplify(0.25)
    return geom_to_contours(g)



def apply_vertical_metrics(font, pad=1):
    ymin, ymax = 0, 0
    for g in font.glyphs():
        bb = g.boundingBox()
        if bb == (0, 0, 0, 0):
            continue
        ymin = min(ymin, bb[1])
        ymax = max(ymax, bb[3])

    top = max(ASCENT, int(ymax + pad) + 1)
    bottom = max(DESCENT, int(-ymin + pad) + 1)

    font.hhea_ascent_add = False
    font.hhea_descent_add = False
    font.os2_typoascent_add = False
    font.os2_typodescent_add = False
    font.os2_winascent_add = False
    font.os2_windescent_add = False

    font.hhea_ascent = top
    font.hhea_descent = -bottom
    font.hhea_linegap = 0
    font.os2_typoascent = top
    font.os2_typodescent = -bottom
    font.os2_typolinegap = 0
    font.os2_winascent = top
    font.os2_windescent = bottom


def add_notdef(font):
    names = [g.glyphname for g in font.glyphs()]
    if ".notdef" in names:
        return
    g = font.createChar(-1, ".notdef")
    g.width = 1000
    pen = g.glyphPen()
    for pts in (
        [(100, -100), (100, 700), (900, 700), (900, -100)],
        [(160, -40), (840, -40), (840, 640), (160, 640)],
    ):
        pen.moveTo(pts[0])
        for p in pts[1:]:
            pen.lineTo(p)
        pen.closePath()
    pen = None


def add_big5_cmap(ttf_path):
    try:
        from fontTools.ttLib import TTFont
        from fontTools.ttLib.tables._c_m_a_p import CmapSubtable
    except ImportError:
        print("[提示] 未安裝 fontTools，略過 Big5 對照表（pip install fonttools 後重跑即可）")
        return

    font = TTFont(ttf_path)
    unicode_map = font.getBestCmap()

    big5 = {}
    for cp, glyph in unicode_map.items():
        try:
            raw = chr(cp).encode("cp950")
        except UnicodeEncodeError:
            continue
        code = raw[0] if len(raw) == 1 else (raw[0] << 8) | raw[1]
        big5[code] = glyph

    if not big5:
        font.close()
        return

    cmap = font["cmap"]
    cmap.tables = [t for t in cmap.tables if (t.platformID, t.platEncID) != (3, 4)]

    sub = CmapSubtable.newSubtable(4)
    sub.platformID = 3
    sub.platEncID = 4
    sub.language = 0
    sub.cmap = big5
    cmap.tables.append(sub)

    font.save(ttf_path)
    font.close()
    print("已加入 Big5(CP950) 對照表：{} 個字".format(len(big5)))


def set_office_metadata(font, args):
    font.os2_codepages = (1 | (1 << 20), 0)
    # fsSelection 的 REGULAR 位元
    font.os2_stylemap = 0x40

    if any(ord(c) > 127 for c in args.family):
        ascii_family = args.fontname.split("-")[0]
        font.familyname = ascii_family
        font.fullname = ascii_family
        font.appendSFNTName("Chinese (Taiwan)", "Family", args.family)
        font.appendSFNTName("Chinese (Taiwan)", "Fullname", args.family)

    for cp, w in ((0x0020, get_glyph_width(0x0020)), (0x3000, 1000)):
        if cp not in font:
            g = font.createChar(cp, glyph_name(cp))
            g.width = w



def parse_args():
    parser = argparse.ArgumentParser(
        description="FontForge ZIP 字型產生工具"
    )

    parser.add_argument("--zip", required=True, help="輸入 ZIP 檔案")
    parser.add_argument("--folder", help="ZIP 裡面要轉換的資料夾")
    parser.add_argument("--family", help="字型家族名稱")
    parser.add_argument("--fontname", help="PostScript 字型名稱")
    parser.add_argument("--output", help="輸出的 TTF 檔名")
    parser.add_argument("--output-dir", default="output_fonts", help="輸出資料夾")

    parser.add_argument("--box-size", type=float, default=BOX_SIZE,
                        help="田字格大小（預設 300）：此大小會對應到整個字框（1000）。"
                             "300 與 900 稿紙的田字格一樣大，所以兩邊都用 300")

    parser.add_argument("--pad", type=float, default=50,
                        help="非全形字（英數等）：字寬 = 墨跡寬 + 左右各 pad（預設 50）；"
                             "也用於行高留白。全形字固定 1000 寬")

    parser.add_argument("--fixed-width", action="store_true",
                        help="英數等也改回固定字寬（全形 1000、其餘至少 600）")

    parser.add_argument("--stroke", type=float, default=None,
                        help="目標筆畫粗細（字型單位，1000 為字框）。"
                             "整批字會統一加粗或變細到這個中位數。"
                             "不指定則不調整，只印出目前的中位數供你決定。需要 shapely")

    parser.add_argument("--no-big5", action="store_true",
                        help="不要在 TTF 內加入 Big5(CP950) 對照表")

    parser.add_argument("--scale", type=float, default=1.0,
                        help="整體等比例縮放（預設 1.0）")

    parser.add_argument("--verbose", action="store_true",
                        help="列出每個字的匯入結果（預設只列失敗）")

    parser.add_argument("--list-folders", action="store_true",
                        help="列出 ZIP 裡的資料夾")

    return parser.parse_args()



def fix_zip_name(info):
    """舊式工具壓縮的 ZIP 沒有 UTF-8 旗標，中文檔名會被誤判成 cp437，這裡還原。"""
    if info.flag_bits & 0x800:
        return
    try:
        raw = info.filename.encode("cp437")
    except UnicodeEncodeError:
        return
    for enc in ("utf-8", "cp950"):
        try:
            info.filename = raw.decode(enc)
            return
        except UnicodeDecodeError:
            continue


def parent_of(path):
    p = str(path.parent)
    return "" if p == "." else p


def list_zip_folders(zip_path):
    folders = set()

    with zipfile.ZipFile(zip_path, "r") as z:
        for info in z.infolist():
            fix_zip_name(info)
            if info.filename.lower().endswith(".svg"):
                folders.add(parent_of(PurePosixPath(info.filename)))

    for folder in sorted(folders):
        print(folder if folder else "(根目錄，--folder 請給空字串 \"\")")


def get_unicode(filename):
    stem = PurePosixPath(filename).stem

    if stem.upper().startswith("U+"):
        try:
            codepoint = int(stem[2:], 16)
            if not (0 <= codepoint <= 0x10FFFF):
                return None
            if 0xD800 <= codepoint <= 0xDFFF:
                return None
            return codepoint
        except ValueError:
            return None

    if len(stem) == 1:
        codepoint = ord(stem)
        if 0xD800 <= codepoint <= 0xDFFF:
            return None
        return codepoint

    return None


def glyph_name(codepoint):
    if codepoint <= 0xFFFF:
        return "uni{:04X}".format(codepoint)
    return "u{:05X}".format(codepoint)


def load_overrides(output_dir, folder):
    overrides = {}

    path = os.path.join(output_dir, "overrides.csv")

    if not os.path.exists(path):
        return overrides

    with open(path, "r", encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            if row["folder"] != folder:
                continue

            value = row["codepoint"].strip().upper()

            if value.startswith("U+"):
                cp = int(value[2:], 16)
            else:
                cp = int(value, 0)

            overrides[row["filename"]] = cp

    return overrides


def scan_svg(zip_file, folder, overrides):
    result = []
    report = []

    folder = folder.strip("/")

    for info in zip_file.infolist():

        if info.is_dir():
            continue

        fix_zip_name(info)
        path = PurePosixPath(info.filename)

        if path.suffix.lower() != ".svg":
            continue

        if parent_of(path) != folder:
            continue

        filename = path.name

        cp = overrides.get(filename, get_unicode(filename))

        if cp is None:
            report.append([folder, info.filename, "", "無法從檔名判斷 Unicode"])
            continue

        if not (0 <= cp <= 0x10FFFF):
            report.append([folder, info.filename, "", "Unicode 超出範圍"])
            continue

        if 0xD800 <= cp <= 0xDFFF:
            report.append([folder, info.filename, "", "Unicode 為非法代理碼"])
            continue

        result.append({"info": info, "filename": filename, "codepoint": cp})

    return result, report


def remove_conflicts(items, folder, report):
    groups = defaultdict(list)

    for item in items:
        groups[item["codepoint"]].append(item)

    valid = []

    for cp, group in groups.items():
        if len(group) > 1:
            for item in group:
                report.append([
                    folder,
                    item["info"].filename,
                    "U+{:04X}".format(cp),
                    "Unicode 重複，需人工確認"
                ])
            continue

        valid.append(group[0])

    return valid



def build_font(zip_file, folder, items, args, report):

    total = len(items)

    print("\n" + "=" * 60)
    print("總 SVG 數量：", total)
    print("=" * 60)

    if args.stroke is not None and not HAVE_SHAPELY:
        raise RuntimeError("指定 --stroke 需要 shapely，請先 pip install shapely")

    font = fontforge.font()

    font.encoding = "UnicodeFull"
    font.familyname = args.family
    font.fontname = args.fontname
    font.fullname = args.family

    font.version = "1.0"
    font.weight = "Regular"

    font.ascent = ASCENT
    font.descent = DESCENT

    scale = args.scale * (EM_SIZE / args.box_size)
    start_time = time.time()
    failed = 0
    fallback_anchor = 0

    def log_fail(item, e):
        nonlocal failed
        failed += 1
        info = item["info"]
        print("[失敗] {} : {}".format(info.filename, e), flush=True)
        report.append([
            folder, info.filename,
            "U+{:04X}".format(item["codepoint"]),
            "匯入失敗：{}".format(e)
        ])

    prepared = []
    for index, item in enumerate(items, start=1):
        try:
            svg_text = zip_file.read(item["info"]).decode("utf-8")
            raw = parse_svg_contours(svg_text)
            center = parse_canvas_center(svg_text)
            if center is None:
                fallback_anchor += 1
            contours = to_font_space(raw, center, scale)
            geom = contours_to_geom(contours) if HAVE_SHAPELY else None
            prepared.append({
                "item": item,
                "contours": contours,
                "geom": geom,
                "canvas": parse_canvas_size(svg_text),
            })
        except Exception as e:
            log_fail(item, e)

        if index % 50 == 0 or index == total:
            print("\r解析 SVG：{}/{}".format(index, total), end="", flush=True)

    print()

    if fallback_anchor:
        print("[注意] {} 個 SVG 讀不到 viewBox/width/height，已改用墨跡中心置中".format(
            fallback_anchor))

    delta = 0.0
    if HAVE_SHAPELY:
        widths = [w for w in (estimate_stroke(p["geom"]) for p in prepared)
                  if w is not None]
        if widths:
            widths.sort()
            median = statistics.median(widths)
            lo = widths[int(len(widths) * 0.1)]
            hi = widths[min(len(widths) - 1, int(len(widths) * 0.9))]
            print("筆畫粗細（字型單位）：中位數 {:.1f}（10%~90%：{:.1f}~{:.1f}，樣本 {}）".format(
                median, lo, hi, len(widths)))

            if args.stroke is not None:
                delta = args.stroke - median
                print("目標 {:.1f} → 全部筆畫{} {:.1f}".format(
                    args.stroke, "加粗" if delta >= 0 else "變細", abs(delta)))
                if delta < 0 and -delta > 0.6 * median:
                    print("[警告] 要變細的幅度超過目前筆畫的 60%，細筆畫可能斷裂或消失")
    else:
        print("[提示] 未安裝 shapely，略過筆跡粗細量測（pip install shapely）")

    imported = 0
    for index, p in enumerate(prepared, start=1):
        item = p["item"]
        cp = item["codepoint"]
        info = item["info"]
        glyph = None

        try:
            contours = p["contours"]

            if abs(delta) >= 0.5 and p["geom"] is not None:
                new = offset_contours(p["geom"], delta)
                if new:
                    contours = new
                else:
                    print("[警告] {} 調整粗細後消失，保留原樣".format(info.filename))

            contours, width = place_contours(contours, cp, args)

            glyph = font.createChar(cp, glyph_name(cp))
            glyph.clear()
            draw_contours(glyph, contours)
            glyph.width = width

            imported += 1
            if args.verbose:
                canvas = p["canvas"]
                print("[成功] {} -> U+{:04X}{}（字寬 {}）".format(
                    info.filename, cp,
                    "（稿紙 {:g}）".format(canvas) if canvas else "",
                    width), flush=True)

        except Exception as e:
            if glyph is not None:
                try:
                    font.removeGlyph(glyph)
                except Exception:
                    pass
            log_fail(item, e)

        if index % 50 == 0 or index == len(prepared):
            print("\r建立字形：{}/{}".format(index, len(prepared)), end="", flush=True)

    print("\n\nSVG 匯入完成！成功：{}　失敗：{}".format(imported, failed))

    print("\n[1/3] 正在整理字型輪廓...", flush=True)

    try:
        font.selection.all()
        font.removeOverlap()
        font.correctDirection()
        font.selection.none()
    except Exception as e:
        print("\n合併重疊警告：", e)

    try:
        font.selection.all()
        font.round()
        font.selection.none()
    except Exception as e:
        print("\n座標取整警告：", e)

    try:
        add_notdef(font)
    except Exception as e:
        print("\n.notdef 建立警告：", e)

    try:
        apply_vertical_metrics(font, 1 if args.fixed_width else args.pad)
    except Exception as e:
        print("\n行高設定警告：", e)

    try:
        set_office_metadata(font, args)
    except Exception as e:
        print("\nWord 相容設定警告：", e)

    print("[2/3] 正在產生 TTF...", flush=True)

    os.makedirs(args.output_dir, exist_ok=True)
    output_path = os.path.join(args.output_dir, args.output)
    font.generate(output_path)

    if not os.path.isfile(output_path) or os.path.getsize(output_path) == 0:
        raise RuntimeError("TTF 產生失敗或檔案為空")

    print("[3/3] 正在關閉 FontForge...", flush=True)
    font.close()

    if not args.no_big5:
        add_big5_cmap(output_path)

    print("\n" + "=" * 60)
    print("字型輸出完成：", output_path)
    print("成功：", imported)
    print("失敗：", failed)
    print("耗時：{:.1f} 秒".format(time.time() - start_time))
    print("=" * 60)

    return imported, failed


def save_report(report, output_dir):
    os.makedirs(output_dir, exist_ok=True)
    path = os.path.join(output_dir, "import_report.csv")

    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f)
        writer.writerow(["Folder", "Original Filename", "Unicode", "Status"])
        writer.writerows(report)

    print("\n檢查報告：", path)


def main(args):

    print("=" * 50)
    print("FontForge SVG Batch Import")
    print("=" * 50)

    os.makedirs(args.output_dir, exist_ok=True)

    folder = args.folder.strip("/")

    overrides = load_overrides(args.output_dir, folder)

    with zipfile.ZipFile(args.zip, "r") as z:

        scanned, report = scan_svg(z, folder, overrides)
        items = remove_conflicts(scanned, folder, report)

        print("\n指定資料夾：", folder if folder else "(根目錄)")
        print("可匯入 SVG：", len(items))

        if not items:
            save_report(report, args.output_dir)
            print("[錯誤] 沒有可匯入的 SVG")
            return

        build_font(z, folder, items, args, report)

    save_report(report, args.output_dir)

    print("\n所有字型製作流程結束！")


if __name__ == "__main__":

    args = parse_args()

    if args.list_folders:
        list_zip_folders(args.zip)
        sys.exit(0)

    if args.folder is None or not all([args.family, args.fontname, args.output]):
        raise ValueError("請指定 --folder、--family、--fontname、--output")

    if not os.path.isfile(args.zip):
        raise FileNotFoundError("找不到 ZIP 檔案：{}".format(args.zip))

    main(args)