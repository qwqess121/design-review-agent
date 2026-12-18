# -*- coding: utf-8 -*-
"""
自测与试审核。全部在隔离的临时/试用文件夹里进行，不会碰正式的 inbox / work / 台账。

  python selftest.py                       # 全流程自测（用程序合成的假图，不需要 Claude 看图）
  python selftest.py --trial 图1.jpg 图2.jpg   # 建「试审核」工作区：把美工自己的图复制进去，之后按 SKILL.md 带 --config 走一遍
  python selftest.py --clean-trial         # 删除试审核工作区
"""
import argparse
import json
import shutil
import subprocess
import sys
import tempfile
from datetime import date
from pathlib import Path

from PIL import Image, ImageDraw

from common import ROOT, load_config, load_json, save_json

PY = sys.executable
TODAY = date.today().strftime("%Y-%m-%d")
ok_all = True


def check(label, cond, detail=""):
    global ok_all
    ok_all &= bool(cond)
    print(f"  {'✓' if cond else '✗'} {label}{('  ' + str(detail)) if (detail and not cond) else ''}")


def run(args, cfg_path):
    r = subprocess.run([PY, *args, "--config", str(cfg_path)], cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
    return r.returncode, (r.stdout or "") + (r.stderr or "")


def make_img(path, size, bg=(255, 255, 255), box=None):
    im = Image.new("RGB", size, bg)
    if box:
        ImageDraw.Draw(im).rectangle(box, fill=(200, 60, 80))
    path.parent.mkdir(parents=True, exist_ok=True)
    im.save(path, quality=92)


def stub_verdict(files, texts):
    return {
        "images": [{"file": f, "one_second_read": "（自测占位）", "headline": "", "design_text": texts.get(f, []),
                    "product_text": [], "thumbnail_legible": True, "main_overlay": [], "errors": []} for f in files],
        "group": {"scores": {"clarity": 8, "consistency": 8, "quiet_luxury": 8, "purchase_intent": 8},
                  "score_reasons": {}, "consumer_report": {"understanding": "自测", "doubts": ["a", "b", "c"], "intent_reason": "自测",
                                                           "best_image_to_fix": {"file": files[0], "why": "自测"}},
                  "group_errors": [], "top_issue": "自测占位"},
    }


def selftest():
    print("== 全流程自测（隔离临时文件夹，不影响正式数据）==")
    tmp = Path(tempfile.mkdtemp(prefix="dra_selftest_"))
    try:
        real = load_json(ROOT / "config.json")
        cfg = dict(real, inbox_root=str(tmp / "inbox"), work_dir=str(tmp / "work"),
                   source_folders=[str(tmp / "出图")], designer_name="自测", brands=["Acmebrand"])
        cp = tmp / "config.json"
        save_json(cp, cfg)
        src = tmp / "出图" / "SELFTEST"
        make_img(src / "01.jpg", (1500, 2000), bg=(235, 230, 225), box=(600, 800, 900, 1200))   # 非纯白底 + 产品很小
        make_img(src / "02.jpg", (700, 900))                                                  # 分辨率偏低
        make_img(src / "03.jpg", (1500, 2000), box=(100, 100, 1400, 1900))
        (src / "产品资料.md").write_text("品牌: Acmebrand\n核心卖点:\n- 自测\n", encoding="utf-8")

        print("1. 自动收图 + 扫描 + 代码检查")
        rc, out = run(["scan.py"], cp)
        check("scan.py 运行成功", rc == 0, out[-300:])
        pdir = tmp / "inbox" / TODAY / "自测" / "SELFTEST"
        check("三张图和产品资料被自动收进 inbox 的「日期/姓名/产品」", all((pdir / n).exists() for n in ("01.jpg", "02.jpg", "03.jpg", "产品资料.md")), str(pdir))
        wp = tmp / "work" / TODAY / "自测" / "SELFTEST"
        prep = load_json(wp / "prep_t1.json", {})
        m = {e["file"]: e["metrics"] for e in prep.get("images", [])}
        check("识别出 3 张待审图", len(m) == 3)
        check("主图非纯白底被测出", m.get("01.jpg", {}).get("white_border_ratio", 1) < 0.97, m.get("01.jpg"))
        check("主图产品占比偏小被测出", m.get("01.jpg", {}).get("fill_ratio", 1) < 0.75, m.get("01.jpg"))
        check("低分辨率被测出", m.get("02.jpg", {}).get("long_side", 9999) < 1000)

        print("2. 合并判定 + 生成报告（用占位 verdict 代替看图）")
        v = stub_verdict(["01.jpg", "02.jpg", "03.jpg"], {"02.jpg": ["Hello， world"], "03.jpg": ["Made by AcmeBrand"]})
        save_json(prep["verdict_path"], v)
        rc, out = run(["render.py"], cp)
        check("render.py 运行成功", rc == 0, out[-300:])
        fin = load_json(wp / "final_t1.json", {})
        codes = {f: [e["code"] for e in d["errors"]] for f, d in fin.get("images", {}).items()}
        check("01 判出 A8 + B10 → 重做", {"A8", "B10"} <= set(codes.get("01.jpg", [])) and fin["images"]["01.jpg"]["decision"] == "重做", codes)
        check("02 判出 B7(低分辨率) + B16(中文标点)", {"B7", "B16"} <= set(codes.get("02.jpg", [])), codes)
        check("03 判出 A13(品牌名写成 AcmeBrand) → 重做", "A13" in codes.get("03.jpg", []), codes)
        check("报告.html / 报告.md / 对话.md 已生成", all((pdir / "审核" / n).exists() for n in ("报告.html", "报告.md", "对话.md")))
        check("台账 history.jsonl 登记了 3 张", len((tmp / "work" / "history.jsonl").read_text(encoding="utf-8").splitlines()) == 3)

        print("3. 重复运行不重复审核；改图后触发复审")
        rc, out = run(["scan.py"], cp)
        check("没有改动时 0 个待审", "待审核 0 个" in out, out[-200:])
        make_img(src / "03.jpg", (1500, 2000), box=(200, 200, 1300, 1800))
        import os, time
        os.utime(src / "03.jpg", (time.time() + 5, time.time() + 5))
        rc, out = run(["scan.py"], cp)
        check("改了 03.jpg 后自动收图并进入第 2 轮，只复审 1 张", "第2轮" in out and "待审图 1/3" in out, out[-300:])
        prep2 = load_json(wp / "prep_t2.json", {})
        v2 = stub_verdict(["03.jpg"], {})
        v2["images"][0]["brief_check"] = [{"item": "必须突出贝壳挂饰", "status": "not_met", "comment": "自测：画面里看不到挂饰"}]
        save_json(prep2["verdict_path"], dict(v2, recheck=[{"file": "03.jpg", "code": "A13", "resolved": True, "comment": "自测"}]))
        rc, out = run(["render.py"], cp)
        fin2 = load_json(wp / "final_t2.json", {})
        check("第 2 轮报告生成，03 的 A13 已消除", rc == 0 and "A13" not in [e["code"] for e in fin2.get("images", {}).get("03.jpg", {}).get("errors", [])], out[-200:])
        check("一次通过率台账不被第 2 轮改写（仍 3 行）", len((tmp / "work" / "history.jsonl").read_text(encoding="utf-8").splitlines()) == 3)

        check("没违反标准但没满足运营需求 → 判「修改」（不是重做）", fin2["images"]["03.jpg"]["decision"] == "修改" and fin2["images"]["03.jpg"].get("brief_unmet"), fin2["images"]["03.jpg"].get("decision"))
        check("报告里有「对照运营需求」", "对照运营需求" in (pdir / "审核" / "报告.md").read_text(encoding="utf-8"))

        print("3.5 运营裁定覆盖 AI 判定")
        (pdir / "运营裁定.md").write_text("# 自测\n01.jpg B10 撤销 运营认可这个占比\n03.jpg 通过 运营认为已满足需求\n02.jpg B7 撤销 可接受\n", encoding="utf-8")
        rc, out = run(["render.py"], cp)
        fin3 = load_json(wp / "final_t2.json", {})
        c3 = {f: [e["code"] for e in d["errors"]] for f, d in fin3["images"].items()}
        check("裁定后 01 不再有 B10，02 不再有 B7", rc == 0 and "B10" not in c3["01.jpg"] and "B7" not in c3["02.jpg"], c3)
        check("裁定后 03 判「通过」", fin3["images"]["03.jpg"]["decision"] == "通过", fin3["images"]["03.jpg"]["decision"])
        check("报告里显示「运营裁定」", "运营裁定" in (pdir / "审核" / "报告.md").read_text(encoding="utf-8"))
        rows = [json.loads(x) for x in (tmp / "work" / "history.jsonl").read_text(encoding="utf-8").splitlines()]
        r1 = next(x for x in rows if x["file"] == "01.jpg"); r3 = next(x for x in rows if x["file"] == "03.jpg")
        check("台账同步：01 的 B10 被撤销，03 记为通过，仍是 3 行", "B10" not in r1["B"] and r3["decision"] == "通过" and len(rows) == 3, rows)
        rc, out = run(["render.py"], cp)
        check("裁定没变化时不重复生成报告", "本次生成报告 0 份" in out, out[-100:])

        print("4. 日报")
        rc, out = run(["render.py", "--daily", TODAY], cp)
        check("日报 md/html/xlsx 已生成", rc == 0 and all((tmp / "inbox" / "_日报" / f"{TODAY}.{e}").exists() for e in ("md", "html", "xlsx")), out[-300:])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("\n" + ("✅ 自测全部通过：脚本部分工作正常。（看图判定部分由 Claude 完成，用「试审核」验证。）" if ok_all else "❌ 自测有失败项，请把上面带 ✗ 的行发给 Claude 排查。"))
    return 0 if ok_all else 1


def trial(images):
    real = load_config()
    tdir = ROOT / "trial"
    if tdir.exists():
        shutil.rmtree(tdir)
    prod = tdir / "inbox" / TODAY / real["designer_name"] / "试审核"
    prod.mkdir(parents=True)
    n = 0
    for p in images:
        p = Path(p)
        if p.is_file() and p.suffix.lower() in real["image_exts"]:
            n += 1
            shutil.copy2(p, prod / f"{n:02d}{p.suffix.lower()}")
    if not n:
        print("没有找到可用的图片文件（jpg/png/webp）。"); return 1
    cfg = dict(load_json(ROOT / "config.json"), inbox_root=str(tdir / "inbox"), work_dir=str(tdir / "work"), source_folders=[])
    save_json(tdir / "config.json", cfg)
    print(f"已建好试审核工作区：{tdir}（{n} 张图，按给定顺序编号 01、02…，01 当作主图）")
    print("接下来按 SKILL.md 走一遍流程，但每条命令都加上  --config trial/config.json ，例如：")
    print("  python scan.py --config trial/config.json")
    print("  python render.py --config trial/config.json")
    print("试审核的数据与正式目录、台账完全隔离；看完后运行  python selftest.py --clean-trial  删除。")
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--trial", nargs="+")
    ap.add_argument("--clean-trial", action="store_true")
    a = ap.parse_args()
    if a.clean_trial:
        shutil.rmtree(ROOT / "trial", ignore_errors=True); print("已删除 trial/"); sys.exit(0)
    sys.exit(trial(a.trial) if a.trial else selftest())
