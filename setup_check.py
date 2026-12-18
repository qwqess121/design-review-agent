# -*- coding: utf-8 -*-
"""安装自检：python setup_check.py   —— 检查 Python 版本、依赖包、配置路径，并创建需要的文件夹。"""
import importlib
import sys

from common import load_config, ROOT

ok = True
print(f"项目目录：{ROOT}")
print(f"Python：{sys.version.split()[0]}", end="  ")
if sys.version_info < (3, 9):
    print("✗ 需要 Python 3.9 或更高"); ok = False
else:
    print("✓")
for mod, pkg in (("PIL", "pillow"), ("numpy", "numpy"), ("openpyxl", "openpyxl")):
    try:
        importlib.import_module(mod); print(f"依赖 {pkg}：✓")
    except ImportError:
        print(f"依赖 {pkg}：✗ 未安装 → 运行  pip install -r requirements.txt"); ok = False
cfg = load_config()
for k in ("inbox_root", "work_dir"):
    cfg[k].mkdir(parents=True, exist_ok=True)
    print(f"{k}：{cfg[k]}  ✓（已确保存在）")
print("\n" + ("全部就绪。把图片放进 inbox/日期/姓名/产品名/ 后，对 Claude 说「审核今天的设计图」。" if ok else "还有未满足的项，请先按上面提示处理，再重新运行本脚本。"))
sys.exit(0 if ok else 1)
