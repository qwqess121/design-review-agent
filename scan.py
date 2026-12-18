# -*- coding: utf-8 -*-
"""
第 1 步：扫描共享文件夹，找出需要审核的产品（新提交 / 图片被改 / 设计师写了回复），
并对待审图片做代码检查（分辨率、主图白底、主图占比）。
结果写到 work/pending.json 和每个产品的 prep_t{n}.json，交给 Claude 看图判定。

用法：
  python scan.py                    # 扫描近 lookback_days 天
  python scan.py --date 2026-12-18  # 只扫某天
  python scan.py --key 2026-12-18/张三/B0XXXX
"""
import argparse
import sys

import numpy as np
from PIL import Image

from common import (load_config, load_json, save_json, work_path, list_images, iter_products,
                    sha1_file, sha1_text, now_iso)

Image.MAX_IMAGE_PIXELS = None


def image_metrics(path, cfg, is_main):
    th = cfg["thresholds"]
    im = Image.open(path)
    try:
        from PIL import ImageOps
        im = ImageOps.exif_transpose(im)   # 手机拍的图带方向标记，按实际显示方向量尺寸
    except Exception:
        pass
    w, h = im.size
    has_alpha = im.mode in ("RGBA", "LA") or "transparency" in im.info
    m = {"width": w, "height": h, "long_side": max(w, h), "has_alpha": bool(has_alpha)}
    if is_main:
        if has_alpha:
            rgba = im.convert("RGBA")
            bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
            im = Image.alpha_composite(bg, rgba)
        a = np.asarray(im.convert("RGB"))
        fw = max(2, int(0.015 * min(h, w)))
        frame = np.concatenate([a[:fw].reshape(-1, 3), a[-fw:].reshape(-1, 3),
                                a[fw:-fw, :fw].reshape(-1, 3), a[fw:-fw, -fw:].reshape(-1, 3)])
        m["white_border_ratio"] = round(float((frame.min(axis=1) >= th["main_white_channel_min"]).mean()), 4)
        m["border_mean_rgb"] = [int(x) for x in frame.mean(axis=0)]
        if m["white_border_ratio"] < 0.9:
            # 底色不是白的：改为相对底色（边框中位色）找产品；若结果撑满整张图（说明有横幅/满版元素），测量不可信
            bgc = np.median(frame, axis=0)
            mask = (np.abs(a.astype(int) - bgc).max(axis=2) > 35)
            m["fill_note"] = "底色非白，占比按相对底色估算，仅供参考；以看图为准"
        else:
            mask = (a.min(axis=2) < th["main_fill_nonwhite_below"])
        rows = np.where(mask.sum(axis=1) >= 8)[0]
        cols = np.where(mask.sum(axis=0) >= 8)[0]
        if len(rows) and len(cols):
            bh = rows[-1] - rows[0] + 1
            bw = cols[-1] - cols[0] + 1
            m["fill_h"] = round(bh / h, 3)
            m["fill_w"] = round(bw / w, 3)
            m["fill_ratio"] = round(max(bh / h, bw / w), 3)
            if m.get("fill_note") and m["fill_ratio"] > 0.97:
                m["fill_ratio"] = None
                m["fill_note"] = "底色非白且有满版元素（横幅/水印等），代码无法测量产品占比，请看图估算 B10"
            m["bbox"] = [int(cols[0]), int(rows[0]), int(cols[-1]), int(rows[-1])]
        else:
            m["fill_ratio"] = 0.0
    return m


def parse_info(text):
    brand = None
    for line in text.splitlines():
        s = line.strip().lstrip("-*# ").strip()
        for sep in ("：", ":"):
            if s.startswith("品牌") and sep in s:
                brand = s.split(sep, 1)[1].strip()
                break
    return brand


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date")
    ap.add_argument("--key")
    ap.add_argument("--no-intake", action="store_true", help="不自动从出图文件夹收图")
    args = ap.parse_args()
    cfg = load_config()
    if not args.no_intake:
        from intake import run_intake
        run_intake(cfg)
    pending = []
    idle = 0

    for d, designer, product, pdir in iter_products(cfg, args.date, args.key):
        imgs = list_images(pdir, cfg)
        if not imgs:
            continue
        wp = work_path(cfg, d, designer, product)
        st = load_json(wp / "state.json", {"turns": [], "reply_hash": None})
        hashes = {f.name: sha1_file(f) for f in imgs}

        info_p = pdir / cfg["info_file"]
        info_text = info_p.read_text(encoding="utf-8", errors="ignore") if info_p.exists() else ""
        brief_p = pdir / cfg.get("brief_file", "运营需求.md")
        brief_text = brief_p.read_text(encoding="utf-8", errors="ignore") if brief_p.exists() else ""
        pk_dir = pdir / cfg["packaging_dir"]
        packaging = sorted(str(f) for f in pk_dir.iterdir() if f.suffix.lower() in cfg["image_exts"]) if pk_dir.is_dir() else []
        rp = pdir / cfg["reply_file"]
        reply_text = rp.read_text(encoding="utf-8", errors="ignore").strip() if rp.exists() else ""
        reply_hash = sha1_text(reply_text) if reply_text else None

        turns = st["turns"]
        last = turns[-1] if turns else None
        cur = None  # 本次要处理的 turn
        if last is None:
            cur = {"turn": 1, "kind": "review", "round": 1, "base": {}}
        elif not last.get("rendered"):
            cur = last  # 上次还没出报告，重新生成同一 turn
        else:
            changed = [n for n, h in hashes.items() if last["hashes"].get(n) != h]
            if changed:
                cur = {"turn": last["turn"] + 1, "kind": "review", "round": last["round"] + 1, "base": last["hashes"]}
            elif reply_hash and reply_hash != st.get("reply_hash"):
                cur = {"turn": last["turn"] + 1, "kind": "reply", "round": last["round"], "base": last["hashes"]}
        if cur is None:
            idle += 1
            continue

        cur["hashes"] = hashes
        cur["scanned_at"] = now_iso()
        if not turns or turns[-1] is not cur:
            turns.append(cur)

        main_idx = cfg["main_image_index"]
        entries = []
        for i, f in enumerate(imgs, 1):
            base = cur["base"].get(f.name)
            status = "new" if cur["round"] == 1 else ("unchanged" if base == hashes[f.name] else ("changed" if base else "new"))
            is_main = (i == main_idx)
            e = {"file": f.name, "path": str(f), "index": i, "is_main": is_main, "status": status,
                 "metrics": image_metrics(f, cfg, is_main)}
            entries.append(e)
        if cur["kind"] == "reply":
            pending_files = []
        else:
            pending_files = [e["file"] for e in entries if e["status"] != "unchanged"]

        prev_final = None
        for t in reversed(turns[:-1]):
            if t.get("rendered"):
                prev_final = load_json(wp / f"final_t{t['turn']}.json")
                break

        prep = {
            "key": f"{d}/{designer}/{product}", "date": d, "designer": designer, "product": product,
            "product_dir": str(pdir), "turn": cur["turn"], "kind": cur["kind"], "round": cur["round"],
            "brand": parse_info(info_text) or (cfg["brands"][0] if cfg["brands"] else None),
            "info_text": info_text, "brief_text": brief_text, "packaging_images": packaging,
            "images": entries, "pending_files": pending_files,
            "previous_final": prev_final,
            "reply": {"text": reply_text, "is_new": bool(reply_hash and reply_hash != st.get("reply_hash"))} if reply_text else None,
            "verdict_path": str(wp / f"verdict_t{cur['turn']}.json"),
        }
        save_json(wp / f"prep_t{cur['turn']}.json", prep)
        save_json(wp / "state.json", st)
        pending.append({"key": prep["key"], "turn": cur["turn"], "kind": cur["kind"], "round": cur["round"],
                        "prep": str(wp / f"prep_t{cur['turn']}.json"), "verdict_path": prep["verdict_path"],
                        "n_images": len(entries), "n_pending_images": len(pending_files),
                        "has_info": bool(info_text), "has_packaging": bool(packaging),
                        "verdict_exists": (wp / f"verdict_t{cur['turn']}.json").exists()})

    save_json(cfg["work_dir"] / "pending.json", {"generated_at": now_iso(), "items": pending})
    print(f"待审核 {len(pending)} 个产品，无变化 {idle} 个")
    for p in pending:
        flag = "" if p["has_info"] and p["has_packaging"] else "  (缺产品资料/包装图，部分规则将标为无法判定)"
        print(f"  - {p['key']}  第{p['round']}轮 {p['kind']}  待审图 {p['n_pending_images']}/{p['n_images']}{flag}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
