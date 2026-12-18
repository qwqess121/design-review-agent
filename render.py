# -*- coding: utf-8 -*-
"""
第 3 步：把 Claude 看图写出的 verdict_t{n}.json，和代码检查、文字规则合并，
生成给设计师的报告（审核/报告.html、报告.md、对话.md），并登记一次通过率台账。

用法：
  python render.py                    # 渲染所有"已有 verdict、还没出报告"的 turn
  python render.py --key 日期/设计师/产品 --force
  python render.py --daily 2026-12-18 # 生成某天的日报（md/html/xlsx）
"""
import argparse
import json
import difflib
import html
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

from common import (load_config, load_rules, load_json, save_json, work_path, iter_products,
                    sha1_text, now_iso, month_of, ROOT)

SCORE_KEYS = [("clarity", "01 一秒读懂"), ("consistency", "02 设计有规律"), ("quiet_luxury", "03 克制的奢华"),
              ("purchase_intent", "06 购买欲")]
NEEDS = {"A2": "info", "A4": "pack", "A6": "pack_or_info", "A7": "pack_or_info", "B8": "pack_or_info"}


# ───────────────────────── 规则检查（代码部分） ─────────────────────────
def err(rules, code, desc, fix="", source="code", files=None):
    e = {"code": code, "level": code[0], "description": desc, "fix": fix, "source": [source]}
    if files is not None:
        e["files"] = files
    return e


def code_checks(entry, cfg, rules):
    th, m, out = cfg["thresholds"], entry["metrics"], []
    if m["long_side"] < th["min_long_side_px"]:
        out.append(err(rules, "B7", f"分辨率偏低：最长边只有 {m['long_side']}px（低于 {th['min_long_side_px']}px，放大镜功能不可用且显模糊）",
                       f"按原设计重新导出，最长边不低于 {th['min_long_side_px']}px（建议 2000px 以上）"))
    if entry["is_main"]:
        wr = m.get("white_border_ratio")
        if wr is not None and wr < th["main_white_border_ratio"]:
            out.append(err(rules, "A8", f"主图背景不是纯白：图边缘只有 {wr*100:.1f}% 的像素是纯白(RGB≥{th['main_white_channel_min']})，实测边缘均色 RGB{tuple(m['border_mean_rgb'])}",
                           "主图背景改为纯白 RGB(255,255,255)，去掉渐变/底色/满铺背景"))
        fr = m.get("fill_ratio")
        if fr is not None and fr < th["main_min_fill"]:
            out.append(err(rules, "B10", f"主图产品占比不足：产品约占画面宽 {m.get('fill_w',0)*100:.0f}% / 高 {m.get('fill_h',0)*100:.0f}%（亚马逊标准约85%，本检查线 {th['main_min_fill']*100:.0f}%）",
                           "放大产品，使产品占画面宽或高的 85% 左右，并去掉产品之外的多余元素"))
    return out


# ───────────────────────── 文字规则 ─────────────────────────
def words_of(s):
    return re.findall(r"[A-Za-z0-9][A-Za-z0-9'’&%$#.\-]*", s or "")


def case_style(s):
    s = re.sub(r"\d[\w.\-]*", " ", s or "")  # 去掉 6ml / 6-8 这类数字+单位，不参与大小写判断
    ws = re.findall(r"[A-Za-z][A-Za-z'’-]*", s or "")
    if not ws:
        return None
    if all(w.isupper() for w in ws if len(w) > 1) and any(len(w) > 1 for w in ws):
        return "全大写"
    if s.lower() == s:
        return "全小写"
    if len(ws) == 1:
        return None
    small = {"a", "an", "the", "and", "or", "of", "in", "on", "for", "to", "with", "by", "at", "from", "&"}
    if all(w[0].isupper() or w.lower() in small for w in ws):
        return "每词首字母大写"
    return "仅首词大写"


def text_checks(entry_vd, cfg, rules):
    """对设计师加的文字做确定性检查。entry_vd 是 verdict 里这张图的条目。"""
    out = []
    lines = [t for t in (entry_vd.get("design_text") or []) if isinstance(t, str) and t.strip()]
    joined = " \n ".join(lines)
    # A9
    hits = []
    for pat in cfg["a9_banned_patterns"]:
        for mm in re.finditer(pat, joined, flags=re.I):
            hits.append(mm.group(0))
    if hits:
        out.append(err(rules, "A9", f"出现违规/无法证明的说法：{'、'.join(sorted(set(h.lower() for h in hits)))}",
                       "删掉这些词；确需表达优势时改用可被证明的事实描述（如具体成分、容量、材质）", "text"))
    # A13 品牌名
    for brand in cfg["brands"]:
        toks = re.findall(r"[A-Za-z]+", joined)
        bad = []
        for i, t in enumerate(toks):
            if t == brand:
                continue
            if cfg["brand_allow_all_upper"] and t.isupper() and t.lower() == brand.lower():
                continue
            if t.lower() == brand.lower():
                bad.append(t)
            elif abs(len(t) - len(brand)) <= 2 and len(t) >= 5 and difflib.SequenceMatcher(None, t.lower(), brand.lower()).ratio() >= 0.83:
                bad.append(t)
            elif i + 1 < len(toks) and (t + toks[i + 1]).lower() == brand.lower():
                bad.append(f"{t} {toks[i+1]}")
        if bad:
            out.append(err(rules, "A13", f"品牌名 {brand} 写法错误：出现 {'、'.join(sorted(set(bad)))}",
                           f"统一写成 {brand}（首字母大写其余小写；全大写仅限 logo 风格排版时的 {brand.upper()}）", "text"))
    # B16 中文标点混入英文
    cp = cfg["chinese_punct"]
    badp = sorted({c for l in lines if re.search(r"[A-Za-z]", l) for c in l if c in cp})
    if badp:
        out.append(err(rules, "B16", f"英文文案里混入中文标点：{' '.join(badp)}", "全部改为英文半角标点", "text"))
    # B15 空格
    sp = []
    for l in lines:
        if re.search(r"\S {2,}\S", l):
            sp.append(f"「{l}」有连续多个空格")
        if re.search(r"\s[,.;:!?](?!\d)", l):
            sp.append(f"「{l}」标点前多了空格")
        if re.search(r"[a-z],(?=[A-Za-z])", l) or re.search(r"[a-z][.!?](?=[A-Z][a-z])", l):
            sp.append(f"「{l}」标点后缺空格")
    if sp:
        out.append(err(rules, "B15", "空格问题：" + "；".join(sp[:4]), "按英文排版规范修正空格（标点后空一格、标点前不留空、不连续空格）", "text"))
    # B3 标题词数
    hl = entry_vd.get("headline") or ""
    nw = len(words_of(hl))
    if nw > cfg["thresholds"]["headline_max_words"]:
        out.append(err(rules, "B3", f"英文标题「{hl}」共 {nw} 个词，超过 {cfg['thresholds']['headline_max_words']} 个词",
                       f"把标题精简到 {cfg['thresholds']['headline_max_words']} 个词以内，细节放到副标题", "text"))
    if entry_vd.get("thumbnail_legible") is False:
        out.append(err(rules, "B3", "手机缩略图尺寸下，主要文字看不清", "放大标题字号、加大字重/对比度，缩略图下仍能一眼读出", "vision"))
    return out


def group_text_checks(images, cfg, rules):
    """跨图检查：B17 大小写不统一、B18 单位格式不统一、B4 尺寸比例不一致。images: {file: {...}}"""
    out = []
    # B17
    styles = {f: case_style(d.get("headline")) for f, d in images.items() if d.get("headline")}
    styles = {f: s for f, s in styles.items() if s}
    if len(set(styles.values())) > 1:
        major = Counter(styles.values()).most_common(1)[0][0]
        minor = sorted(f for f, s in styles.items() if s != major)
        detail = "；".join(f"{f}「{images[f]['headline']}」={styles[f]}" for f in minor)
        out.append(err(rules, "B17", f"标题大小写规则不统一：多数图用「{major}」，但 {detail}",
                       f"整组标题统一为「{major}」", "text", files=minor))
    # B18
    unit_forms = defaultdict(lambda: defaultdict(set))  # family -> surface -> files
    fam_of = lambda u: re.sub(r"[.\s]", "", u.lower())
    units = sorted(cfg["units_to_check"], key=len, reverse=True)
    pat = re.compile(r"(\d+(?:\.\d+)?)(\s*)(" + "|".join(re.escape(u) for u in units) + r")(?![A-Za-z])", re.I)
    kinds = defaultdict(set)
    for f, d in images.items():
        for l in d.get("design_text") or []:
            for mm in pat.finditer(l):
                surf = ("无空格" if mm.group(2) == "" else "有空格") + "/" + mm.group(3)
                unit_forms[fam_of(mm.group(3))][surf].add(f)
                fam = fam_of(mm.group(3))
                kinds[f].add("metric" if fam in ("ml", "g", "kg", "cm", "mm") else "imperial")
    for fam, forms in unit_forms.items():
        if len(forms) > 1:
            desc = "；".join(f"{s.split('/')[1]}（{s.split('/')[0]}）出现在 {','.join(sorted(fs))}" for s, fs in forms.items())
            files = sorted({f for fs in forms.values() for f in fs})
            out.append(err(rules, "B18", f"单位「{fam}」写法不统一：{desc}", "全组统一单位写法（大小写、数字与单位之间是否空格）", "text", files=files))
    if len({k for ks in kinds.values() for k in ks}) > 1:
        only_m = sorted(f for f, ks in kinds.items() if ks == {"metric"})
        only_i = sorted(f for f, ks in kinds.items() if ks == {"imperial"})
        if only_m and only_i:
            out.append(err(rules, "B18", f"单位体系混用：{','.join(only_m)} 只写公制，{','.join(only_i)} 只写英制", "统一使用一套单位，或统一采用「ml / fl.oz」成对写法", "text", files=only_m + only_i))
    # B4 尺寸
    sizes = Counter()
    sz_of = {}
    for f, d in images.items():
        if d.get("size"):
            sz_of[f] = tuple(d["size"])
            sizes[sz_of[f]] += 1
    if len(sizes) > 1:
        major = sizes.most_common(1)[0][0]
        minor = sorted(f for f, s in sz_of.items() if s != major)
        out.append(err(rules, "B4", f"整组画面尺寸/比例不一致：多数图为 {major[0]}×{major[1]}，但 {', '.join(f'{f}={sz_of[f][0]}×{sz_of[f][1]}' for f in minor)}",
                       f"统一导出为 {major[0]}×{major[1]}", "code", files=minor))
    return out


# ───────────────────────── 合并 ─────────────────────────
def merge_errors(lists, rules):
    by = {}
    for e in lists:
        c = e["code"]
        if c not in rules["by_id"]:
            continue
        e["level"] = c[0]
        if c in by:
            by[c]["source"] = sorted(set(by[c]["source"]) | set(e["source"]))
            if e["description"] and e["description"] not in by[c]["description"]:
                by[c]["description"] += "｜" + e["description"]
            if e.get("fix") and e["fix"] not in by[c]["fix"]:
                by[c]["fix"] += "；" + e["fix"]
        else:
            by[c] = dict(e)
    return sorted(by.values(), key=lambda x: (x["level"], int(x["code"][1:])))



RULING_RE = re.compile(r"^(?P<target>\S+)\s+(?:(?P<code>[AB]\d{1,2})\s+撤销|(?P<pass>通过))\s*(?P<reason>.*)$")


def parse_rulings(text):
    """运营裁定.md：每行 `图号 编号 撤销 理由` / `图号 通过 理由` / `整组 编号 撤销 理由` / `整组 通过 理由`。"""
    out = []
    for ln in (text or "").splitlines():
        ln = ln.strip().lstrip("-*").strip()
        if not ln or ln.startswith("#"):
            continue
        m = RULING_RE.match(ln)
        if m:
            out.append({"target": m.group("target"), "code": (m.group("code") or "").upper(), "pass": bool(m.group("pass")), "reason": m.group("reason").strip()})
    return out


def _match_file(target, f):
    t = target.lower()
    return t == f.lower() or t == Path(f).stem.lower()


def decide(errs):
    if any(e["level"] == "A" for e in errs):
        return "重做"
    return "修改" if errs else "通过"


def build_final(prep, verdict, prev_final, cfg, rules, rulings=None):
    issues = []
    vimgs = {x["file"]: x for x in (verdict.get("images") or [])}
    pend = set(prep["pending_files"])
    has_info, has_pack = bool(prep["info_text"].strip()), bool(prep["packaging_images"])
    unchecked = []
    for c, need in NEEDS.items():
        ok = {"info": has_info, "pack": has_pack, "pack_or_info": has_pack or has_info}[need]
        if not ok:
            unchecked.append({"code": c, "reason": f"缺少{ {'info':'产品资料.md','pack':'包装/ 里的包装图','pack_or_info':'包装图或产品资料.md'}[need]}，" + ("只判断了「歧义」部分，未核对卖点是否与要表达的一致" if c == "A2" else "本条无法判定")})
    skip_codes = {u["code"] for u in unchecked if u["code"] != "A2"}

    if prep["kind"] == "review":
        for f in pend:
            if f not in vimgs:
                issues.append(f"verdict 缺少 {f} 的审核结果")
    if issues:
        return None, issues

    images = {}
    prev_imgs = (prev_final or {}).get("images", {})
    for e in prep["images"]:
        f = e["file"]
        if f in pend and f in vimgs:
            v = vimgs[f]
            lst = [dict(x, source=[x.get("source", "vision")] if isinstance(x.get("source", "vision"), str) else x["source"])
                   for x in (v.get("errors") or []) if x.get("code") not in skip_codes]
            lst += code_checks(e, cfg, rules)
            lst += text_checks(v, cfg, rules)
            if e["is_main"] and v.get("main_overlay"):
                lst.append(err(rules, "A8", "主图上有文字/logo/水印/贴纸：" + "、".join(map(str, v["main_overlay"])), "主图只保留产品本体，去掉所有叠加元素", "vision"))
            images[f] = {"index": e["index"], "is_main": e["is_main"], "one_second_read": v.get("one_second_read", ""),
                         "headline": v.get("headline", ""), "notes": ("；".join(map(str, v["notes"])) if isinstance(v.get("notes"), list) else (v.get("notes") or "")), "design_text": v.get("design_text") or [],
                         "product_text": v.get("product_text") or [], "size": [e["metrics"]["width"], e["metrics"]["height"]],
                         "errors": merge_errors(lst, rules), "reviewed_turn": prep["turn"],
                         "brief_check": [x for x in (v.get("brief_check") or []) if isinstance(x, dict)]}
        elif f in prev_imgs:
            images[f] = dict(prev_imgs[f], index=e["index"], is_main=e["is_main"])
            images[f]["size"] = [e["metrics"]["width"], e["metrics"]["height"]]
        else:
            images[f] = {"index": e["index"], "is_main": e["is_main"], "one_second_read": "（尚未审核）", "errors": [],
                         "design_text": [], "headline": "", "size": [e["metrics"]["width"], e["metrics"]["height"]]}

    # 组级
    if prep["kind"] == "reply" and prev_final:
        group = dict(prev_final["group"])
        gerrs = [dict(x) for x in group.get("errors", []) if "code" in x]
    else:
        g = verdict.get("group") or {}
        group = {"scores": g.get("scores") or {}, "score_reasons": g.get("score_reasons") or {}, "brief_summary": g.get("brief_summary", ""),
                 "consumer_report": g.get("consumer_report") or {}, "top_issue": g.get("top_issue", "")}
        gerrs = [dict(x, source=["vision"]) for x in (g.get("group_errors") or []) if x.get("code") not in skip_codes]
        gerrs += group_text_checks(images, cfg, rules)
    merged = []
    for x in gerrs:
        x.setdefault("files", [])
        x["level"] = x["code"][0]
        merged.append(x)
    # 同编号合并
    bycode = {}
    for x in merged:
        if x["code"] not in rules["by_id"]:
            continue
        if x["code"] in bycode:
            b = bycode[x["code"]]
            b["files"] = sorted(set(b["files"]) | set(x["files"]))
            if x["description"] not in b["description"]:
                b["description"] += "｜" + x["description"]
        else:
            bycode[x["code"]] = x
    group["errors"] = sorted(bycode.values(), key=lambda x: (x["level"], int(x["code"][1:])))
    group["unchecked"] = unchecked

    # 运营裁定：覆盖 AI 的判定（运营说了算）
    rulings = rulings or []
    applied, group_pass = [], None
    for rl in rulings:
        if rl["target"] == "整组":
            if rl["pass"]:
                group_pass = rl
                applied.append(rl)
            else:
                n0 = len(group["errors"])
                group["errors"] = [x for x in group["errors"] if x["code"] != rl["code"]]
                if len(group["errors"]) < n0:
                    applied.append(rl)
            continue
        for f, d in images.items():
            if not _match_file(rl["target"], f):
                continue
            if rl["pass"]:
                d["errors"] = []
                d["brief_check"] = [dict(x, status="met", comment=(x.get("comment", "") + "（运营裁定通过）")) for x in d.get("brief_check", [])]
                for x in group["errors"]:
                    if f in (x.get("files") or []):
                        x["files"] = [y for y in x["files"] if y != f]
                d["ruled_pass"] = True
                applied.append(rl)
            else:
                d["errors"] = [x for x in d["errors"] if x["code"] != rl["code"]]
                for x in group["errors"]:
                    if x["code"] == rl["code"] and f in (x.get("files") or []):
                        x["files"] = [y for y in x["files"] if y != f]
                applied.append(rl)
    group["rulings"] = applied

    # 把组级错误映射到涉及的图，再定单张判定
    for f, d in images.items():
        mine = [x for x in group["errors"] if f in (x.get("files") or [])]
        d["group_errors"] = [x["code"] for x in mine]
        d["decision"] = decide(d["errors"] + mine)
        d["brief_unmet"] = [x for x in d.get("brief_check", []) if x.get("status") == "not_met"]
        if d["decision"] == "通过" and d["brief_unmet"]:
            d["decision"] = "修改"          # 没有违反通用标准，但没满足运营需求：改，不重做、不计入 A/B 错误次数

    sc = group["scores"]
    pas = cfg["thresholds"]["pass_score"]
    low = [lab for k, lab in SCORE_KEYS if isinstance(sc.get(k), (int, float)) and sc[k] < pas]
    if not sc:
        group["decision"] = "未评分"
    elif low:
        group["decision"] = "整组退回（" + "、".join(low) + f" 低于{pas}分）"
    elif all(d["decision"] == "通过" for d in images.values()) and not any(x["level"] == "A" for x in group["errors"]):
        group["decision"] = "整组通过"
    else:
        group["decision"] = "整组不退回，按单张意见重做/修改"
    if group_pass:
        group["decision"] = "整组通过（运营裁定" + (f"：{group_pass['reason']}" if group_pass["reason"] else "") + "）"
    return {"key": prep["key"], "turn": prep["turn"], "round": prep["round"], "kind": prep["kind"],
            "rendered_at": now_iso(), "images": images, "group": group,
            "recheck": verdict.get("recheck") or [], "reply": verdict.get("reply_to_designer")}, []


# ───────────────────────── 报告输出 ─────────────────────────
def esc(s):
    return html.escape(str(s if s is not None else ""))


def dec_cls(d):
    return {"通过": "ok", "修改": "warn", "重做": "bad"}.get(d, "")



STAT_CN = {"met": "满足", "not_met": "未满足", "unclear": "无法判断"}


def brief_lines(fin):
    out = []
    for f, d in sorted(fin["images"].items(), key=lambda kv: kv[1]["index"]):
        for x in d.get("brief_check") or []:
            out.append((f, x.get("item", ""), STAT_CN.get(x.get("status"), x.get("status", "")), x.get("comment", "")))
    return out


def ruling_lines(fin):
    out = []
    for rl in fin["group"].get("rulings") or []:
        what = "整体放行" if rl["pass"] else f"撤销 {rl['code']}"
        out.append((rl["target"], what, rl.get("reason", "")))
    return out


def md_report(prep, fin, rules):
    L = [f"# 图片审核报告 · {prep['product']}", "",
         f"设计师：{prep['designer']} ｜ 提交日期：{prep['date']} ｜ 第 {fin['round']} 轮 ｜ 生成：{fin['rendered_at']}", ""]
    if fin.get("reply"):
        L += ["## 对你回复的答复", f"**{fin['reply'].get('verdict','')}**：{fin['reply'].get('message','')}", ""]
    if fin.get("recheck"):
        L += ["## 上轮问题复查", "| 图 | 编号 | 结果 | 说明 |", "|---|---|---|---|"]
        for r in fin["recheck"]:
            L.append(f"| {r.get('file','')} | {r.get('code','')} | {'已解决' if r.get('resolved') else '未解决'} | {r.get('comment','')} |")
        L.append("")
    L += ["## 逐张审核", "| 图号 | 1秒理解 | 错误编号 | 问题描述 | 给设计师的具体修改指令 | 判定 |", "|---|---|---|---|---|---|"]
    for f, d in sorted(fin["images"].items(), key=lambda kv: kv[1]["index"]):
        errs = d["errors"] + [x for x in fin["group"]["errors"] if f in (x.get("files") or [])]
        codes = "、".join(e["code"] for e in errs) or "—"
        desc = "<br>".join(f"**{e['code']}** {e['description']}" for e in errs) or "—"
        fix = "<br>".join(f"{e['code']}：{e['fix']}" for e in errs if e.get("fix")) or "—"
        rd = d['one_second_read'] + (f"<br>（提示，不计入错误：{d['notes']}）" if d.get("notes") else "")
        L.append(f"| {f} | {rd} | {codes} | {desc} | {fix} | {d['decision']} |")
    ge = [x for x in fin["group"]["errors"] if not x.get("files")]
    if ge:
        L += ["", "## 整组级问题（不针对某一张）"]
        for x in ge:
            L.append(f"- **{x['code']}** {x['description']}  → {x.get('fix','')}")
    cr = fin["group"].get("consumer_report") or {}
    L += ["", "## 整组消费者报告", f"**看完所有图后，我对产品的理解：** {cr.get('understanding','')}", "", "**最大的 3 个疑虑/不信任点：**"]
    for i, t in enumerate(cr.get("doubts") or [], 1):
        L.append(f"{i}. {t}")
    bi = cr.get("best_image_to_fix") or {}
    L += ["", f"**购买欲评分：** {fin['group']['scores'].get('purchase_intent','—')}/10 —— {cr.get('intent_reason','')}",
          f"**要提升购买欲，最该补/改的 1 张：** {bi.get('file','—')}：{bi.get('why','')}", "", "## 结论"]
    sc, rs = fin["group"]["scores"], fin["group"].get("score_reasons") or {}
    for k, lab in SCORE_KEYS:
        L.append(f"- {lab}：**{sc.get(k,'—')}** {('· ' + rs[k]) if rs.get(k) else ''}")
    L += [f"- 整组判定：**{fin['group']['decision']}**", f"- 最该先改的 1 个问题：**{fin['group'].get('top_issue','')}**"]
    bl = brief_lines(fin)
    if bl or fin["group"].get("brief_summary"):
        L += ["", "## 对照运营需求", fin["group"].get("brief_summary", ""), "", "| 图 | 需求项 | 结果 | 说明 |", "|---|---|---|---|"]
        L += [f"| {a} | {b} | {c} | {d} |" for a, b, c, d in bl]
    rl_ = ruling_lines(fin)
    if rl_:
        L += ["", "## 运营裁定（已覆盖 AI 判定）"] + [f"- {a}：{b}　{c}" for a, b, c in rl_]
    if fin["group"]["unchecked"]:
        L += ["", "## 本次无法判定的规则（缺资料）"] + [f"- {u['code']}：{u['reason']}" for u in fin["group"]["unchecked"]]
    return "\n".join(L) + "\n"


CSS = """body{font-family:-apple-system,'Segoe UI','Microsoft YaHei',sans-serif;max-width:1180px;margin:24px auto;padding:0 16px;color:#222;background:#faf9f7}
h1{font-size:22px}h2{font-size:17px;margin-top:28px;border-left:4px solid #b08d57;padding-left:8px}
table{border-collapse:collapse;width:100%;background:#fff;font-size:13px}td,th{border:1px solid #e4dfd6;padding:8px;vertical-align:top;text-align:left}
th{background:#f3eee5}.thumb{width:110px;border-radius:4px;border:1px solid #ddd}
.tag{display:inline-block;padding:1px 8px;border-radius:10px;font-weight:600;font-size:12px;color:#fff}
.ok{background:#2e9e6b}.warn{background:#e0a020}.bad{background:#d64545}.A{color:#d64545;font-weight:700}.B{color:#c78a00;font-weight:700}
.meta{color:#777;font-size:13px}.box{background:#fff;border:1px solid #e4dfd6;border-radius:8px;padding:12px 16px;margin:8px 0}
.score{display:inline-block;margin:4px 10px 4px 0;padding:6px 12px;border-radius:8px;background:#fff;border:1px solid #e4dfd6}.low{border-color:#d64545;color:#d64545;font-weight:700}"""


def html_report(prep, fin, cfg):
    h = [f"<!DOCTYPE html><html lang='zh'><head><meta charset='utf-8'><title>图片审核报告 · {esc(prep['product'])}</title><style>{CSS}</style></head><body>",
         f"<h1>图片审核报告 · {esc(prep['product'])}</h1><div class='meta'>设计师：{esc(prep['designer'])} ｜ 提交日期：{esc(prep['date'])} ｜ 第 {fin['round']} 轮 ｜ 生成：{esc(fin['rendered_at'])}</div>"]
    gd = fin["group"]["decision"]
    h.append(f"<div class='box'><b>整组判定：</b>{esc(gd)}　<b>最该先改的 1 个问题：</b>{esc(fin['group'].get('top_issue',''))}</div>")
    sc, rs = fin["group"]["scores"], fin["group"].get("score_reasons") or {}
    pas = cfg["thresholds"]["pass_score"]
    for k, lab in SCORE_KEYS:
        v = sc.get(k)
        cls = "score low" if isinstance(v, (int, float)) and v < pas else "score"
        h.append(f"<span class='{cls}'>{esc(lab)}：{esc(v)}{(' · ' + esc(rs[k])) if rs.get(k) else ''}</span>")
    if fin.get("reply"):
        h.append(f"<h2>对你回复的答复</h2><div class='box'><b>{esc(fin['reply'].get('verdict',''))}</b>：{esc(fin['reply'].get('message',''))}</div>")
    if fin.get("recheck"):
        h.append("<h2>上轮问题复查</h2><table><tr><th>图</th><th>编号</th><th>结果</th><th>说明</th></tr>")
        for r in fin["recheck"]:
            h.append(f"<tr><td>{esc(r.get('file'))}</td><td>{esc(r.get('code'))}</td><td>{'已解决' if r.get('resolved') else '<b>未解决</b>'}</td><td>{esc(r.get('comment'))}</td></tr>")
        h.append("</table>")
    h.append("<h2>逐张审核</h2><table><tr><th>图</th><th>1秒理解</th><th>错误</th><th>具体修改指令</th><th>判定</th></tr>")
    for f, d in sorted(fin["images"].items(), key=lambda kv: kv[1]["index"]):
        errs = d["errors"] + [x for x in fin["group"]["errors"] if f in (x.get("files") or [])]
        em = "".join(f"<div><span class='{e['level']}'>{e['code']}</span> {esc(e['description'])}</div>" for e in errs) or "—"
        fx = "".join(f"<div><span class='{e['level']}'>{e['code']}</span> {esc(e['fix'])}</div>" for e in errs if e.get("fix")) or "—"
        h.append(f"<tr><td><img class='thumb' src='../{esc(f)}'><br>{esc(f)}</td><td>{esc(d['one_second_read'])}{('<div class=meta>提示（不计入错误）：' + esc(d['notes']) + '</div>') if d.get('notes') else ''}</td><td>{em}</td><td>{fx}</td><td><span class='tag {dec_cls(d['decision'])}'>{d['decision']}</span></td></tr>")
    h.append("</table>")
    ge = [x for x in fin["group"]["errors"] if not x.get("files")]
    if ge:
        h.append("<h2>整组级问题</h2>" + "".join(f"<div class='box'><span class='{x['level']}'>{x['code']}</span> {esc(x['description'])}<br>→ {esc(x.get('fix',''))}</div>" for x in ge))
    cr = fin["group"].get("consumer_report") or {}
    bi = cr.get("best_image_to_fix") or {}
    h.append("<h2>整组消费者报告</h2><div class='box'>"
             f"<p><b>看完所有图后，我对产品的理解：</b>{esc(cr.get('understanding'))}</p><p><b>最大的 3 个疑虑/不信任点：</b></p><ol>"
             + "".join(f"<li>{esc(t)}</li>" for t in (cr.get("doubts") or [])) +
             f"</ol><p><b>购买欲评分：</b>{esc(sc.get('purchase_intent'))}/10 —— {esc(cr.get('intent_reason'))}</p>"
             f"<p><b>要提升购买欲，最该补/改的 1 张：</b>{esc(bi.get('file'))}：{esc(bi.get('why'))}</p></div>")
    bl = brief_lines(fin)
    if bl or fin["group"].get("brief_summary"):
        h.append("<h2>对照运营需求</h2><div class='box'>" + esc(fin["group"].get("brief_summary", "")) + "</div><table><tr><th>图</th><th>需求项</th><th>结果</th><th>说明</th></tr>"
                 + "".join(f"<tr><td>{esc(a)}</td><td>{esc(b)}</td><td>{'<b>' + esc(c) + '</b>' if c == '未满足' else esc(c)}</td><td>{esc(d)}</td></tr>" for a, b, c, d in bl) + "</table>")
    rl_ = ruling_lines(fin)
    if rl_:
        h.append("<h2>运营裁定（已覆盖 AI 判定）</h2><ul>" + "".join(f"<li>{esc(a)}：{esc(b)}　{esc(c)}</li>" for a, b, c in rl_) + "</ul>")
    if fin["group"]["unchecked"]:
        h.append("<h2>本次无法判定的规则（缺资料）</h2><ul>" + "".join(f"<li>{esc(u['code'])}：{esc(u['reason'])}</li>" for u in fin["group"]["unchecked"]) + "</ul>")
    h.append("</body></html>")
    return "".join(h)


def append_dialog(out_dir, prep, fin):
    p = out_dir / "对话.md"
    old = p.read_text(encoding="utf-8") if p.exists() else f"# {prep['product']} · 设计师与审核 AI 的对话记录\n"
    blk = [f"\n---\n### {fin['rendered_at']} · 第 {fin['round']} 轮 · {'设计师回复后' if fin['kind']=='reply' else '审核'}"]
    if prep.get("reply") and prep["reply"]["is_new"]:
        blk.append(f"**设计师：** {prep['reply']['text']}")
    if fin.get("reply"):
        blk.append(f"**审核 AI（{fin['reply'].get('verdict','')}）：** {fin['reply'].get('message','')}")
    n = Counter(d["decision"] for d in fin["images"].values())
    blk.append(f"**本轮结果：** 通过 {n['通过']} 张、修改 {n['修改']} 张、重做 {n['重做']} 张；{fin['group']['decision']}。详见 `报告.html`。")
    p.write_text(old + "\n".join(blk) + "\n", encoding="utf-8")



def apply_rulings_history(hist, key, rulings):
    """运营裁定同步到台账（一次通过率/错误次数）：撤销的编号从该产品对应行里去掉，重新算判定。可重复执行。"""
    if not hist.exists():
        return
    rows = [json.loads(x) for x in hist.read_text(encoding="utf-8").splitlines() if x.strip()]
    for row in rows:
        if row.get("key") != key:
            continue
        orig = row.setdefault("_orig", {"A": list(row["A"]), "B": list(row["B"]), "decision": row["decision"]})
        a, b = list(orig["A"]), list(orig["B"])
        passed = False
        for rl in rulings:
            if rl["target"] == "整组" or _match_file(rl["target"], row["file"]):
                if rl["pass"] and rl["target"] != "整组":
                    passed = True
                elif rl["code"]:
                    a = [c for c in a if c != rl["code"]]
                    b = [c for c in b if c != rl["code"]]
        if passed:
            a, b = [], []
        row["A"], row["B"] = a, b
        row["decision"] = "通过" if (passed or not (a or b)) else ("重做" if a else "修改")
    hist.write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in rows), encoding="utf-8")


def render_turn(cfg, rules, d, designer, product, pdir, force=False):
    wp = work_path(cfg, d, designer, product)
    st = load_json(wp / "state.json")
    if not st or not st["turns"]:
        return None
    t = st["turns"][-1]
    rp_ = Path(pdir) / cfg.get("ruling_file", "运营裁定.md")
    ruling_text = rp_.read_text(encoding="utf-8", errors="ignore") if rp_.exists() else ""
    ruling_hash = sha1_text(ruling_text) if ruling_text.strip() else None
    was_rendered = bool(t.get("rendered"))
    if was_rendered and not force and ruling_hash == st.get("ruling_hash"):
        return None
    vp = wp / f"verdict_t{t['turn']}.json"
    if not vp.exists():
        return None
    prep = load_json(wp / f"prep_t{t['turn']}.json")
    verdict = load_json(vp)
    prev_final = None
    for tt in reversed(st["turns"][:-1]):
        if tt.get("rendered"):
            prev_final = load_json(wp / f"final_t{tt['turn']}.json")
            break
    rulings = parse_rulings(ruling_text)
    fin, issues = build_final(prep, verdict, prev_final, cfg, rules, rulings)
    if issues:
        print(f"  ✗ {prep['key']} verdict 不完整：{'; '.join(issues)}")
        return False
    save_json(wp / f"final_t{t['turn']}.json", fin)
    out_dir = Path(pdir) / cfg["output_subdir"]
    out_dir.mkdir(exist_ok=True)
    md, hh = md_report(prep, fin, rules), html_report(prep, fin, cfg)
    (out_dir / "报告.md").write_text(md, encoding="utf-8")
    (out_dir / "报告.html").write_text(hh, encoding="utf-8")
    (out_dir / f"报告_第{fin['round']}轮_T{fin['turn']}.html").write_text(hh, encoding="utf-8")
    if not force and not was_rendered:
        append_dialog(out_dir, prep, fin)
    if prep.get("reply"):
        st["reply_hash"] = sha1_text(prep["reply"]["text"])
    t["rendered"] = True
    t["rendered_at"] = fin["rendered_at"]
    st["ruling_hash"] = ruling_hash
    save_json(wp / "state.json", st)
    if fin["round"] == 1 and fin["kind"] == "review":
        hist = cfg["work_dir"] / "history.jsonl"
        have = set()
        if hist.exists():
            for ln in hist.read_text(encoding="utf-8").splitlines():
                r = __import__("json").loads(ln)
                have.add((r["key"], r["file"]))
        with open(hist, "a", encoding="utf-8") as fh:
            for f, di in fin["images"].items():
                if (prep["key"], f) in have:
                    continue
                allerr = di["errors"] + [x for x in fin["group"]["errors"] if f in (x.get("files") or [])]
                fh.write(__import__("json").dumps({"key": prep["key"], "date": d, "month": month_of(d), "designer": designer, "product": product,
                                                   "file": f, "decision": di["decision"], "A": [e["code"] for e in allerr if e["level"] == "A"],
                                                   "B": [e["code"] for e in allerr if e["level"] == "B"],
                                                   "group_decision": fin["group"]["decision"]}, ensure_ascii=False) + "\n")
    if rulings:
        apply_rulings_history(cfg["work_dir"] / "history.jsonl", prep["key"], rulings)
    print(f"  ✓ {prep['key']}  第{fin['round']}轮  → {fin['group']['decision']}   报告：{out_dir / '报告.html'}" + (f"  （已应用运营裁定 {len(fin['group'].get('rulings', []))} 条）" if rulings else ""))
    return True


# ───────────────────────── 日报 ─────────────────────────
def daily(cfg, rules, day):
    import json
    hist = cfg["work_dir"] / "history.jsonl"
    rows = [json.loads(l) for l in hist.read_text(encoding="utf-8").splitlines()] if hist.exists() else []
    today = [r for r in rows if r["date"] == day]
    month = [r for r in rows if r["month"] == month_of(day) and r["date"] <= day]
    by_d = defaultdict(list)
    for r in today:
        by_d[r["designer"]].append(r)
    # 今天的二次及以后复审
    resub = defaultdict(int)
    products_status = []
    for d, designer, product, pdir in iter_products(cfg, only_date=None):
        wp = work_path(cfg, d, designer, product)
        st = load_json(wp / "state.json")
        if not st:
            continue
        for t in st["turns"]:
            if t.get("rendered") and t["round"] > 1 and t.get("rendered_at", "")[:10] == day:
                resub[designer] += 1
        if d == day:
            fin = None
            for t in reversed(st["turns"]):
                if t.get("rendered"):
                    fin = load_json(wp / f"final_t{t['turn']}.json")
                    break
            first = load_json(wp / "final_t1.json")
            if fin and first:
                pend_reply = bool((pdir / cfg["reply_file"]).exists() and st["turns"][-1].get("rendered") and False)
                products_status.append({"designer": designer, "product": product, "round": fin["round"],
                                        "first_decision": first["group"]["decision"], "now_decision": fin["group"]["decision"],
                                        "scores": first["group"]["scores"], "top_issue": (fin["group"].get("top_issue") or first["group"].get("top_issue", "")),
                                        "left": sum(1 for x in fin["images"].values() if x["decision"] != "通过"),
                                        "total": len(fin["images"]), "report": str(pdir / cfg["output_subdir"] / "报告.html")})
    def agg(rs):
        n = len(rs)
        ok = sum(1 for r in rs if r["decision"] == "通过")
        return {"张数": n, "一次通过": ok, "修改": sum(1 for r in rs if r["decision"] == "修改"), "重做": sum(1 for r in rs if r["decision"] == "重做"),
                "通过率": (ok / n if n else None), "A": sum(len(r["A"]) for r in rs), "B": sum(len(r["B"]) for r in rs)}
    designers = sorted(set(by_d) | {r["designer"] for r in month})
    tbl = []
    for dz in designers:
        a, m = agg(by_d.get(dz, [])), agg([r for r in month if r["designer"] == dz])
        tbl.append({"设计师": dz, "今日": a, "本月": m, "今日复审轮次": resub.get(dz, 0),
                    "今日产品数": len({r["product"] for r in by_d.get(dz, [])})})
    errc = Counter()
    who = defaultdict(set)
    for r in today:
        for c in r["A"] + r["B"]:
            errc[c] += 1
            who[c].add(r["designer"])
    pct = lambda x: "—" if x is None else f"{x*100:.0f}%"
    L = [f"# 设计图片审核日报 · {day}", "",
         f"共审核 {len({r['key'] for r in today})} 个产品、{len(today)} 张图（首次提交口径）。", "",
         "## 一、各设计师今日表现", "| 设计师 | 产品数 | 提交张数 | 一次通过 | 修改 | 重做 | 一次通过率 | A类错误 | B类错误 | 今日复审轮次 |", "|---|---|---|---|---|---|---|---|---|---|"]
    for t in tbl:
        a = t["今日"]
        L.append(f"| {t['设计师']} | {t['今日产品数']} | {a['张数']} | {a['一次通过']} | {a['修改']} | {a['重做']} | {pct(a['通过率'])} | {a['A']} | {a['B']} | {t['今日复审轮次']} |")
    L += ["", f"## 二、{month_of(day)} 月累计（截至 {day}）", "| 设计师 | 累计张数 | 一次通过率 | A类错误次数 | B类错误次数 |", "|---|---|---|---|---|"]
    for t in sorted(tbl, key=lambda x: -x["本月"]["A"]):
        m = t["本月"]
        L.append(f"| {t['设计师']} | {m['张数']} | {pct(m['通过率'])} | {m['A']} | {m['B']} |")
    L += ["", "## 三、今日高频错误"]
    if errc:
        L += ["| 编号 | 规则 | 次数 | 涉及设计师 |", "|---|---|---|---|"]
        for c, n in errc.most_common(8):
            L.append(f"| {c} | {rules['by_id'][c]['text']} | {n} | {'、'.join(sorted(who[c]))} |")
    else:
        L.append("今日无错误记录。")
    L += ["", "## 四、产品明细", "| 设计师 | 产品 | 首次整组判定 | 三原则/购买欲分 | 当前未过张数 | 最该先改的问题 |", "|---|---|---|---|---|---|"]
    for p in products_status:
        s = p["scores"]
        L.append(f"| {p['designer']} | {p['product']} | {p['first_decision']} | {s.get('clarity','—')}/{s.get('consistency','—')}/{s.get('quiet_luxury','—')} · 购买欲{s.get('purchase_intent','—')} | {p['left']}/{p['total']} | {p['top_issue']} |")
    L.append("\n> 口径：一次通过率与A/B类错误次数只统计首次提交；设计师修改后复审的结果不改变首次口径。")
    md = "\n".join(L) + "\n"
    out = cfg["inbox_root"] / "_日报"
    out.mkdir(exist_ok=True)
    (out / f"{day}.md").write_text(md, encoding="utf-8")
    (out / f"{day}.html").write_text(f"<!DOCTYPE html><html lang='zh'><head><meta charset='utf-8'><title>日报 {day}</title><style>{CSS}</style></head><body><pre style='white-space:pre-wrap;font-family:inherit'>{esc(md)}</pre></body></html>", encoding="utf-8")
    try:
        from openpyxl import Workbook
        wb = Workbook()
        ws = wb.active
        ws.title = "今日汇总"
        ws.append(["设计师", "今日产品数", "提交张数", "一次通过", "修改", "重做", "一次通过率", "A类错误", "B类错误", "今日复审轮次"])
        for t in tbl:
            a = t["今日"]
            ws.append([t["设计师"], t["今日产品数"], a["张数"], a["一次通过"], a["修改"], a["重做"], a["通过率"], a["A"], a["B"], t["今日复审轮次"]])
        w2 = wb.create_sheet("本月累计")
        w2.append(["设计师", "累计张数", "一次通过率", "A类错误次数", "B类错误次数"])
        for t in tbl:
            m = t["本月"]
            w2.append([t["设计师"], m["张数"], m["通过率"], m["A"], m["B"]])
        w3 = wb.create_sheet("逐张明细")
        w3.append(["日期", "设计师", "产品", "图", "判定", "A类", "B类", "整组判定"])
        for r in today:
            w3.append([r["date"], r["designer"], r["product"], r["file"], r["decision"], ",".join(r["A"]), ",".join(r["B"]), r["group_decision"]])
        for w in (ws, w2):
            for row in w.iter_rows(min_row=2):
                for c in row:
                    if c.column_letter in ("G", "C") and isinstance(c.value, float):
                        c.number_format = "0%"
        wb.save(out / f"{day}.xlsx")
    except Exception as e:  # noqa
        print("xlsx 生成失败：", e)
    print(f"日报已生成：{out / (day + '.html')}")
    print(md)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--key")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--daily")
    args = ap.parse_args()
    cfg, rules = load_config(), load_rules()
    if args.daily:
        daily(cfg, rules, args.daily)
        return 0
    n = 0
    for d, designer, product, pdir in iter_products(cfg, only_key=args.key):
        r = render_turn(cfg, rules, d, designer, product, pdir, args.force)
        n += 1 if r else 0
    print(f"本次生成报告 {n} 份")
    return 0


if __name__ == "__main__":
    sys.exit(main())
