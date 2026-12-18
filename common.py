# -*- coding: utf-8 -*-
"""共用函数：读配置、规则、扫描产品文件夹、状态读写。"""
import hashlib
import os
import sys
import json
import re
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent
for _s in (sys.stdout, sys.stderr):  # Windows 控制台默认 gbk，统一成 utf-8 避免中文/符号报错
    try:
        _s.reconfigure(encoding="utf-8")
    except Exception:
        pass


# 允许任意脚本带 --config <路径> 使用另一份配置（试审核/自测用，数据与正式目录隔离）
if "--config" in sys.argv:
    _i = sys.argv.index("--config")
    if _i + 1 < len(sys.argv):
        os.environ["DESIGN_REVIEW_CONFIG"] = sys.argv[_i + 1]
        del sys.argv[_i:_i + 2]


def load_json(p, default=None):
    p = Path(p)
    if not p.exists():
        return default
    return json.loads(p.read_text(encoding="utf-8"))


def save_json(p, obj):
    p = Path(p)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")


def load_config():
    """读取配置。环境变量 DESIGN_REVIEW_CONFIG 可指向另一份 config（自测/试审核用，数据与正式目录完全隔离）。"""
    env = os.environ.get("DESIGN_REVIEW_CONFIG")
    cfg_path = Path(env) if env else ROOT / "config.json"
    cfg = load_json(cfg_path)
    base = cfg_path.resolve().parent
    for k in ("inbox_root", "work_dir"):  # 相对路径按 config 所在文件夹解析，方便整个文件夹拷到别的电脑
        p = Path(cfg[k])
        cfg[k] = p if p.is_absolute() else (base / p).resolve()
    cfg["source_folders"] = [Path(x) for x in cfg.get("source_folders") or [] if str(x).strip()]
    cfg["designer_name"] = (cfg.get("designer_name") or "").strip() or "未命名设计师"
    return cfg


def load_rules():
    r = load_json(ROOT / "rules.json")
    r["by_id"] = {x["id"]: x for x in r["rules"]}
    return r


def natural_key(s):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", s)]


def sha1_file(p):
    h = hashlib.sha1()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def sha1_text(t):
    return hashlib.sha1(t.encode("utf-8")).hexdigest()


def is_skipped(name, cfg):
    low = name.lower()
    return any(p in low for p in cfg["skip_name_patterns"])


def list_images(prod_dir, cfg):
    exts = set(cfg["image_exts"])
    files = [f for f in Path(prod_dir).iterdir()
             if f.is_file() and f.suffix.lower() in exts and not is_skipped(f.name, cfg)
             and not f.name.startswith(("_", "~"))]
    return sorted(files, key=lambda f: natural_key(f.name))


DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def iter_products(cfg, only_date=None, only_key=None):
    """产出 (date_str, designer, product, product_dir)。"""
    root = cfg["inbox_root"]
    if not root.exists():
        return
    today = date.today()
    for dd in sorted(root.iterdir()):
        if not (dd.is_dir() and DATE_RE.match(dd.name)):
            continue
        if only_date and dd.name != only_date:
            continue
        if not only_date:
            d = datetime.strptime(dd.name, "%Y-%m-%d").date()
            if (today - d).days > cfg["lookback_days"]:
                continue
        for dz in sorted(dd.iterdir()):
            if not dz.is_dir() or dz.name.startswith(("_", ".")):
                continue
            for pd in sorted(dz.iterdir()):
                if not pd.is_dir() or pd.name.startswith(("_", ".")) or pd.name == cfg["output_subdir"]:
                    continue
                key = f"{dd.name}/{dz.name}/{pd.name}"
                if only_key and key != only_key:
                    continue
                yield dd.name, dz.name, pd.name, pd


def work_path(cfg, d, designer, product):
    return cfg["work_dir"] / d / designer / product


def now_iso():
    return datetime.now().isoformat(timespec="seconds")


def month_of(date_str):
    return date_str[:7]
