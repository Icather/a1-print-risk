"""Store the printer access code in the current Windows user's Credential Manager."""
import argparse
import ipaddress


def target(host):
    return "a1-print-risk/ftps/" + str(ipaddress.ip_address(host))


def main():
    import tkinter as tk
    from tkinter import ttk, messagebox
    import win32cred
    parser = argparse.ArgumentParser()
    parser.add_argument("host")
    host = parser.parse_args().host
    name = target(host)
    root = tk.Tk()
    root.title("A1 打印记录 · 本机配对")
    root.attributes("-topmost", True)
    frame = ttk.Frame(root, padding=18)
    frame.pack()
    ttk.Label(frame, text=f"为 {host} 配对打印记录器").pack(anchor="w")
    ttk.Label(frame, text="输入打印机网络设置中显示的局域网访问码。\n保存到当前 Windows 用户的凭据管理器，用于读取状态和录像。").pack(pady=8)
    field = ttk.Entry(frame, show="●", width=30)
    field.pack(fill="x")
    def save(event=None):
        code = field.get().strip()
        if len(code) != 8 or not code.isascii() or not code.isalnum():
            messagebox.showerror("访问码", "请输入打印机显示的 8 位访问码。", parent=root)
            return
        win32cred.CredWrite({"Type": win32cred.CRED_TYPE_GENERIC, "TargetName": name,
                             "UserName": "bblp", "CredentialBlob": code,
                             "Persist": win32cred.CRED_PERSIST_LOCAL_MACHINE}, 0)
        root.destroy()
    ttk.Button(frame, text="保存到本机并配对", command=save).pack(pady=10)
    root.bind("<Return>", save)
    field.focus_set()
    root.mainloop()


if __name__ == "__main__":
    main()
