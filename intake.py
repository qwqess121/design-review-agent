# -*- coding: utf-8 -*-
"""
自动收图：把美工每天出图的文件夹（config.json → source_folders）里新增/改动的图，
复制到 inbox 的「日期/设计师姓名/产品名/」结构里。只复制，不移动、不修改原文件。

产品名怎么定：
  出图文件夹/<产品文件夹>/01.jpg           → 产品 = 产品文件夹名
  出图文件夹/<产品文件夹>/包装/xx.jpg      → 复制到该产品的 包装/
  出图文件夹/<产品文件夹>/产品资料.md      → 一并复制（回复.md 同理）
  出图文件夹/B0XXXX_01.jpg（平铺）         → 产品 = 文件名前缀 B0XXXX
  其他平铺文件                             → 产品 = 「未分类」
同一个源文件再次修改 → 覆盖复制到同一个位置（触发复审）。

用法：python intake.py        （scan.py 每次运行也会自动先执行一次收图）
"""
import json
import os
import re
import shutil
import sys
from datetime import datetime, timedelta
from pathlib import Path

from common import load_config, load_json, save_json, is_skipped

PREFIX_RE = re.compile(r"^(.+?)[_\- ]+(?:\d{1,2}|main|MAIN|PT\d+)\.[A-Za-z]+$")


def product_and_sub(rel_parts, cfg):
    """rel_parts: 文件相对出图文件夹的路径各段。返回 (产品名, 目标子路径) 或 None。"""
    name = rel_parts[-1]
    low = name.lower()
    is_img = Path(name).suffix.lower() in cfg["image_exts"]
    is_doc = name in (cfg["info_file"], cfg["reply_file"])
    if len(rel_parts) >= 2:
        prod = rel_parts[0]
        if prod.startswith(("_", ".")) or prod == cfg["output_subdir"]:
            return None
        if len(rel_parts) >= 3 and rel_parts[1] == cfg["packaging_dir"] and is_img:
            return prod, Path(cfg["packaging_dir"]) / name
        if len(rel_parts) == 2 and (is_img or is_doc):
            return prod, Path(name)
        if is_img and len(rel_parts) >= 3:       # 更深的子文件夹：仍归入第一层产品
            return prod, Path(name)
        return None
    if is_img:
        m = PREFIX_RE.match(name)
        return (m.group(1) if m else "未分类"), Path(name)
    return None


def run_intake(cfg, verbose=True):
    srcs = [s for s in cfg["source_folders"]]
    if not srcs:
        return []
    state_p = cfg["work_dir"] / "intake_state.json"
    state = load_json(state_p, {})
    cutoff = datetime.now() - timedelta(days=cfg.get("intake_lookback_days", 3))
    actions = []
    for root in srcs:
        if not root.exists():
            print(f"  ⚠ 出图文件夹不存在或打不开：{root}")
            continue
        for dp, dns, fns in os.walk(root):
            dns[:] = [d for d in dns if not d.startswith((".", "_")) and d != cfg["output_subdir"]]
            for fn in fns:
                fp = Path(dp) / fn
                if fn.startswith(("~", ".")):
                    continue
                rel = fp.relative_to(root).parts
                ps = product_and_sub(rel, cfg)
                if not ps:
                    continue
                prod, sub = ps
                if Path(fn).suffix.lower() in cfg["image_exts"] and is_skipped(fn, cfg):
                    continue
                try:
                    stt = fp.stat()
                except OSError:
                    continue
                sig = {"mtime": int(stt.st_mtime), "size": stt.st_size}
                key = str(fp)
                known = state.get(key)
                if known and known["mtime"] == sig["mtime"] and known["size"] == sig["size"]:
                    continue
                if not known and datetime.fromtimestamp(stt.st_mtime) < cutoff:
                    continue  # 太旧的历史文件不收
                if known:
                    dest, date_dir = Path(known["dest"]), known.get("date", "")
                else:
                    # 同一产品已有落点则沿用其日期文件夹，否则用文件修改日期
                    date_dir = next((v["date"] for v in state.values()
                                     if v.get("src_root") == str(root) and v.get("product") == prod and v.get("date")), None)
                    date_dir = date_dir or datetime.now().strftime("%Y-%m-%d")   # 用收图当天，不用文件修改时间（旧时间的文件会被归到很早的日期而被扫描漏掉）
                    dest = cfg["inbox_root"] / date_dir / cfg["designer_name"] / prod / sub
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(fp, dest)
                state[key] = {**sig, "dest": str(dest), "src_root": str(root), "product": prod, "date": date_dir}
                actions.append(("更新" if known else "新增", str(fp), str(dest)))
    save_json(state_p, state)
    if verbose and actions:
        print(f"自动收图：复制了 {len(actions)} 个文件")
        for a, s, d in actions[:15]:
            print(f"  {a}  {s}  →  {d}")
        if len(actions) > 15:
            print(f"  … 还有 {len(actions) - 15} 个")
    elif verbose:
        print("自动收图：出图文件夹里没有新增或改动的文件")
    return actions


if __name__ == "__main__":
    cfg = load_config()
    if not cfg["source_folders"]:
        print("config.json 里 source_folders 还是空的：没有配置出图文件夹，不收图。")
        sys.exit(0)
    run_intake(cfg)
