"""在屏幕中央显示扫码登录窗口（Tkinter，不依赖浏览器）。"""

import tkinter as tk


class QRWindow:
    def __init__(self, content, title="微信读书登录"):
        import qrcode

        qr = qrcode.QRCode(
            error_correction=qrcode.constants.ERROR_CORRECT_M,
            box_size=1,
            border=0,
        )
        qr.add_data(content)
        qr.make(fit=True)
        matrix = qr.get_matrix()
        modules = len(matrix)
        cell = max(4, 340 // modules)
        qr_px = cell * modules
        margin = 16

        width = qr_px + 2 * margin + 64
        height = qr_px + 196

        self.closed = False
        self.root = tk.Tk()
        self.root.title(title)
        self.root.configure(bg="#f5f5f7")
        self.root.resizable(False, False)
        self.root.attributes("-topmost", True)
        self.root.protocol("WM_DELETE_WINDOW", self.cancel)
        self.root.bind("<Escape>", lambda _event: self.cancel())

        screen_w = self.root.winfo_screenwidth()
        screen_h = self.root.winfo_screenheight()
        x = max(0, (screen_w - width) // 2)
        y = max(0, (screen_h - height) // 2)
        self.root.geometry(f"{width}x{height}+{x}+{y}")

        card = tk.Frame(
            self.root,
            bg="#ffffff",
            highlightbackground="#e5e5ea",
            highlightthickness=1,
        )
        card.pack(fill="both", expand=True, padx=16, pady=16)

        tk.Label(
            card,
            text="微信读书登录",
            font=("PingFang SC", 17, "bold"),
            bg="#ffffff",
            fg="#1d1d1f",
        ).pack(pady=(22, 4))
        tk.Label(
            card,
            text="请用微信扫一扫，登录后自动开始同步",
            font=("PingFang SC", 11),
            bg="#ffffff",
            fg="#86868b",
        ).pack()

        canvas = tk.Canvas(
            card,
            width=qr_px + 2 * margin,
            height=qr_px + 2 * margin,
            bg="#ffffff",
            highlightthickness=0,
        )
        canvas.pack(pady=(16, 10))
        canvas.create_rectangle(
            0, 0, qr_px + 2 * margin, qr_px + 2 * margin, fill="#ffffff", outline=""
        )
        for row_index, row in enumerate(matrix):
            for column_index, dark in enumerate(row):
                if not dark:
                    continue
                left = margin + column_index * cell
                top = margin + row_index * cell
                canvas.create_rectangle(
                    left,
                    top,
                    left + cell,
                    top + cell,
                    fill="#000000",
                    outline="",
                )

        self.status = tk.Label(
            card,
            text="等待扫码…",
            font=("PingFang SC", 11),
            bg="#ffffff",
            fg="#0071e3",
        )
        self.status.pack()

        tk.Label(
            card,
            text="登录成功后窗口会自动关闭",
            font=("PingFang SC", 10),
            bg="#ffffff",
            fg="#a1a1a6",
        ).pack(pady=(8, 18))

        self.root.lift()
        self.root.after(80, self._activate)

    def _activate(self):
        try:
            self.root.lift()
            self.root.focus_force()
        except tk.TclError:
            pass

    @property
    def cancelled(self):
        return self.closed

    def set_status(self, text):
        if self.closed:
            return
        try:
            self.status.configure(text=text)
        except tk.TclError:
            pass

    def pump(self):
        if self.closed:
            return
        try:
            self.root.update_idletasks()
            self.root.update()
        except tk.TclError:
            self.closed = True

    def cancel(self):
        self.closed = True

    def close(self):
        self.closed = True
        try:
            self.root.destroy()
        except tk.TclError:
            pass
