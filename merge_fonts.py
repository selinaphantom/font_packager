import os
import csv
import argparse
import fontforge
import unicodedata

def align_glyph_center(glyph, em_size, ascent_ratio=0.8, descent_ratio=0.2):


    xmin, ymin, xmax, ymax = glyph.boundingBox()

    if (xmin, ymin, xmax, ymax) == (0, 0, 0, 0):
        return

    center_y = (em_size * ascent_ratio - em_size * descent_ratio) / 2

    glyph_center_x = (xmin + xmax) / 2
    glyph_center_y = (ymin + ymax) / 2

    dx = -glyph_center_x
    dy = center_y - glyph_center_y

    glyph.transform((1, 0, 0, 1, dx, dy))

def find_ttf_files(folder, recursive, output_ttf):

    files = []

    if recursive:
        for root, dirs, filenames in os.walk(folder):
            dirs.sort(key=str.casefold)

            for filename in filenames:
                if filename.lower().endswith(".ttf"):
                    files.append(
                        os.path.abspath(
                            os.path.join(root, filename)
                        )
                    )
    else:
        for filename in os.listdir(folder):
            path = os.path.join(folder, filename)

            if os.path.isfile(path) and filename.lower().endswith(".ttf"):
                files.append(os.path.abspath(path))

    output_ttf = os.path.normcase(os.path.abspath(output_ttf))

    files = [
        f for f in files
        if os.path.normcase(f) != output_ttf
    ]

    return sorted(files, key=str.casefold)



def get_unicode_glyphs(font):

    result = {}

    for glyph in font.glyphs():

        code = glyph.unicode

        if code < 0 or code > 0x10FFFF:
            continue

        if 0xD800 <= code <= 0xDFFF:
            continue

        result[code] = glyph.glyphname

    return result

def align_glyph_center_and_spacing(glyph):
    PAD = 50
    xmin, ymin, xmax, ymax = glyph.boundingBox()

    if (xmin, ymin, xmax, ymax) == (0, 0, 0, 0):
        return

    ink_width = xmax - xmin
    new_width = int(round(ink_width + PAD * 2))

    dx = new_width / 2 - (xmin + xmax) / 2

    glyph.transform((1, 0, 0, 1, dx, 0))

    glyph.width = new_width

def merge_fonts(input_dir, output_dir, output_name, recursive,family,fontname):

    os.makedirs(output_dir, exist_ok=True)
    
    output_ttf = os.path.join(output_dir, output_name)
    output_csv = os.path.join(output_dir, "error.csv")

    font_files = find_ttf_files(
        input_dir,
        recursive,
        output_ttf
    )

    if not font_files:
        raise RuntimeError("找不到任何 TTF 檔案！")

    print("=" * 60)
    print("TTF 字型合併工具")
    print("=" * 60)

    print(f"輸入資料夾：{input_dir}")
    print(f"輸出資料夾：{output_dir}")
    print(f"輸出字型：{output_ttf}")
    print(f"TTF 數量：{len(font_files)}")

    merged = fontforge.open(font_files[0])

    for glyph in merged.glyphs():
        if glyph.unicode >= 0:
            align_glyph_center_and_spacing(glyph)

    unicode_owner = {}
    conflict_records = []

    first_glyphs = get_unicode_glyphs(merged)

    for code in first_glyphs:
        unicode_owner[code] = font_files[0]

    print(f"\n[1/{len(font_files)}] {font_files[0]}")

    try:

        for index, ttf_path in enumerate(font_files[1:], start=2):

            print(f"\n[{index}/{len(font_files)}] {ttf_path}")

            source = fontforge.open(ttf_path)

            try:

                glyphs = get_unicode_glyphs(source)

                added = 0
                conflicts = 0

                for code in sorted(glyphs):

                    previous_owner = unicode_owner.get(code)

                    if previous_owner is not None:

                        conflicts += 1

                        conflict_records.append([
                            ttf_path,
                            previous_owner,
                            ttf_path,
                            chr(code),
                            f"U+{code:04X}"
                        ])

                    else:
                        added += 1

                    glyph = source[glyphs[code]]

                    align_glyph_center_and_spacing(glyph)

                    source.selection.select(("unicode",), code)
                    source.copy()

                    merged.createChar(code)
                    merged.selection.select(("unicode",), code)
                    merged.paste()

                    source.selection.select(("unicode",), code)
                    source.copy()

                    merged.createChar(code)

                    merged.selection.select(("unicode",), code)
                    merged.paste()

                    unicode_owner[code] = ttf_path

                print(f"新增字形：{added}")
                print(f"衝突字形：{conflicts}")

            finally:
                source.close()
        
        # 設定最終字型名稱
        merged.familyname = family
        merged.fontname = fontname
        merged.fullname = family

        # 輸出 TTF
        print("\n正在輸出 TTF...")

        merged.generate(output_ttf)

    finally:
        merged.close()

    # 輸出 CSV
    with open(
        output_csv,
        "w",
        newline="",
        encoding="utf-8-sig"
    ) as f:

        writer = csv.writer(f)

        writer.writerow([
            "檔案位址",
            "來自哪一個 TTF",
            "衝突到哪一個 TTF",
            "衝突的字",
            "Unicode"
        ])

        writer.writerows(conflict_records)

    # 統計
    print("\n" + "=" * 60)
    print("合併完成！")
    print("=" * 60)

    print(f"處理 TTF：{len(font_files)}")
    print(f"最終 Unicode：{len(unicode_owner)}")
    print(f"衝突數量：{len(conflict_records)}")

    print(f"\nTTF：{output_ttf}")
    print(f"CSV：{output_csv}")


def main():

    parser = argparse.ArgumentParser(
        description="TTF 字型合併工具"
    )

    parser.add_argument(
        "--input",
        required=True,
        help="TTF 輸入資料夾"
    )

    parser.add_argument(
        "--output",
        required=True,
        help="輸出資料夾"
    )

    parser.add_argument(
        "--name",
        required=True,
        help="輸出 TTF 檔名，例如 merged.ttf"
    )

    parser.add_argument(
        "--recursive",
        action="store_true",
        help="搜尋所有子資料夾"
    )
    parser.add_argument(
        "--family",
        required=True,
        help="字型家族名稱 (Family Name)"

    )

    parser.add_argument(
        "--fontname",
        required=True,
        help="字型內部名稱 (Font Name)"
    )

    args = parser.parse_args()

        
    if not os.path.isdir(args.input):
        parser.error(f"輸入資料夾不存在：{args.input}")

    if not args.name.lower().endswith(".ttf"):
        parser.error("--name 必須使用 .ttf 副檔名")

    merge_fonts(
        input_dir=os.path.abspath(args.input),
        output_dir=os.path.abspath(args.output),
        output_name=args.name,
        recursive=args.recursive,
        family=args.family,
        fontname=args.fontname,
    )


if __name__ == "__main__":
    main()
