"""Display the first-run acceptance state, independently of the chat."""
import argparse
import json
import tkinter as tk
from pathlib import Path
from tkinter import ttk

STAGES = {
    "pairing": "等待配对、打印机空闲状态和 SD 卡清单。请先保留发送窗口。",
    "ready": "可以发送。请在 Studio 勾选延时摄影，照常发送刚才那一盘。",
    "printing": "已从 A1 读到任务开始。正在核对实发刀路。",
    "collecting": "已收到任务终态，正在等待 SD 卡录像写完。",
    "accepted": "首单验收通过。已归档对应刀路、盘号和可读取的录像。",
    "ambiguous": "证据不能唯一对应这次打印，需要复核。",
}


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--data", type=Path, default=Path("运行数据"))
    data = p.parse_args().data
    root = tk.Tk()
    root.title("A1 打印记录 · 首单验收")
    root.withdraw()
    text = tk.StringVar()
    ttk.Label(root, textvariable=text, padding=16, wraplength=480).pack()
    previous = None
    def refresh():
        nonlocal previous
        try:
            state = json.loads((data / "首单验收.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            root.after(2000, refresh)
            return
        stage = state["stage"]
        error = state.get("last_error", "")
        message = STAGES.get(stage, stage)
        if state.get("package"):
            message += f"\n已核对第 {state['plate']} 盘。"
        if error:
            message += "\n" + error
        text.set(message)
        if (stage, error) != previous and (stage != "pairing" or error):
            root.deiconify()
            root.lift()
        previous = (stage, error)
        root.after(2000, refresh)
    refresh()
    root.mainloop()


if __name__ == "__main__":
    main()
