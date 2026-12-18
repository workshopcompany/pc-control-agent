#!/usr/bin/env python3
"""PC 제어 에이전트 설정 UI (tkinter).

더블클릭 실행 전제. 허용 폴더 지정, 허용 프로그램 선택, 토큰 입력을
전부 이 창에서 한다. PowerShell·config 파일 직접 편집이 필요 없다.

- 토큰은 config.json 에 저장해 다음 실행 때 입력칸에 미리 채운다 (Owner 지시).
- 허용 폴더·프로그램 선택도 config.json 에 저장한다.
- 연결 상태 표시 + 연결 끊기 버튼 포함.
- v1.26: PC 켜면 시작프로그램으로 자동 실행(--autostart)되어 잠금 상태로
  접속 대기한다. AI 허용은 Owner가 폰 허브 페이지에서 체크한다.
"""
import json
import os
import sys
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")
EXAMPLE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.example.json")


def load_or_default_config() -> dict:
    for path in (CONFIG_PATH, EXAMPLE_PATH):
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as fh:
                return json.load(fh)
    return {"allowed_roots": [], "allowed_programs": []}


def save_config(config: dict) -> None:
    # pc_token 이 들어가므로 현재 사용자만 읽게 만든다(윈도우에선 ACL 상속이
    # 우선이라 실기 확인 필요 — 키링 #393).
    fd = os.open(CONFIG_PATH, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(config, fh, ensure_ascii=False, indent=2)
    try:
        os.chmod(CONFIG_PATH, 0o600)
    except OSError:
        pass


class SettingsApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.config = load_or_default_config()
        self.agent_thread = None
        self.stop_event = threading.Event()
        root.title("PC 제어 에이전트")
        root.geometry("560x640")
        root.minsize(480, 520)

        pad = {"padx": 10, "pady": 4}

        # 연결 상태
        status_frame = ttk.LabelFrame(root, text="연결 상태")
        status_frame.pack(fill="x", **pad)
        self.status_var = tk.StringVar(value="● 연결 안 됨")
        ttk.Label(status_frame, textvariable=self.status_var,
                  font=("", 12, "bold")).pack(side="left", padx=8, pady=6)
        self.disconnect_btn = ttk.Button(status_frame, text="연결 끊기",
                                         command=self.disconnect, state="disabled")
        self.disconnect_btn.pack(side="right", padx=8, pady=6)
        self.lock_var = tk.StringVar(
            value="🔒 잠금 상태 — 폰 허브 페이지에서 AI를 허용하세요")
        ttk.Label(status_frame, textvariable=self.lock_var).pack(
            side="left", padx=8, pady=(0, 6))

        # 허용 폴더
        folder_frame = ttk.LabelFrame(root, text="허용 폴더 (지정 폴더 + 하위 폴더만 접근 가능)")
        folder_frame.pack(fill="both", expand=True, **pad)
        self.folder_list = tk.Listbox(folder_frame, height=4)
        self.folder_list.pack(fill="both", expand=True, padx=8, pady=4)
        for root_path in self.config.get("allowed_roots", []):
            self.folder_list.insert("end", root_path)
        btns = ttk.Frame(folder_frame)
        btns.pack(fill="x", padx=8, pady=4)
        ttk.Button(btns, text="폴더 추가…", command=self.add_folder).pack(side="left")
        ttk.Button(btns, text="선택 삭제", command=self.remove_folder).pack(side="left", padx=6)

        # 허용 프로그램
        prog_frame = ttk.LabelFrame(root, text="허용 프로그램")
        prog_frame.pack(fill="x", **pad)
        self.all_programs = tk.BooleanVar(
            value=not self.config.get("allowed_programs"))
        ttk.Checkbutton(prog_frame, text="모든 프로그램 허용 (우선 기본값)",
                        variable=self.all_programs,
                        command=self.toggle_programs).pack(anchor="w", padx=8, pady=2)
        self.prog_list = tk.Listbox(prog_frame, height=3)
        self.prog_list.pack(fill="x", padx=8, pady=2)
        for prog in self.config.get("allowed_programs", []):
            self.prog_list.insert("end", prog)
        pbtns = ttk.Frame(prog_frame)
        pbtns.pack(fill="x", padx=8, pady=4)
        self.add_prog_btn = ttk.Button(pbtns, text="프로그램 추가…",
                                       command=self.add_program)
        self.add_prog_btn.pack(side="left")
        self.del_prog_btn = ttk.Button(pbtns, text="선택 삭제",
                                       command=self.remove_program)
        self.del_prog_btn.pack(side="left", padx=6)
        self.toggle_programs()

        # 파일 변경 허용 (Owner: 켤 때 체크)
        write_frame = ttk.LabelFrame(root, text="파일 변경")
        write_frame.pack(fill="x", **pad)
        self.allow_file_write = tk.BooleanVar(
            value=bool(self.config.get("allow_file_write", False)))
        ttk.Checkbutton(
            write_frame,
            text="파일 변경 허용 (허용 폴더 안에서만, 원본 .bak 백업, 승인 필요)",
            variable=self.allow_file_write).pack(anchor="w", padx=8, pady=4)

        # 연결 중 화면 켜두기 (모니터 꺼짐·잠금 방지)
        display_frame = ttk.LabelFrame(root, text="화면")
        display_frame.pack(fill="x", **pad)
        self.keep_display_on = tk.BooleanVar(
            value=bool(self.config.get("keep_display_on", True)))
        ttk.Checkbutton(
            display_frame,
            text="연결 중 절전 방지 (모니터는 꺼도 됨)",
            variable=self.keep_display_on).pack(anchor="w", padx=8, pady=4)

        # 시작프로그램 자동 실행 (v1.26)
        auto_frame = ttk.LabelFrame(root, text="자동 실행")
        auto_frame.pack(fill="x", **pad)
        self.autostart = tk.BooleanVar(
            value=bool(self.config.get("autostart", True)))
        ttk.Checkbutton(
            auto_frame,
            text="PC 켜면 자동 실행 (잠금 상태로 접속 대기, 폰에서 허용)",
            variable=self.autostart).pack(anchor="w", padx=8, pady=4)

        # 토큰
        token_frame = ttk.LabelFrame(root, text="PC 토큰 (config에 저장돼 다음 실행 때 자동으로 채워짐)")
        token_frame.pack(fill="x", **pad)
        self.token_var = tk.StringVar(value=self.config.get("pc_token") or os.environ.get("PC_AGENT_TOKEN", ""))
        ttk.Entry(token_frame, textvariable=self.token_var,
                  show="•").pack(fill="x", padx=8, pady=6)

        # 시작
        self.start_btn = ttk.Button(root, text="저장하고 연결 시작 (잠금 상태로 대기)",
                                    command=self.start_agent)
        self.start_btn.pack(fill="x", padx=10, pady=8)

        self.log_var = tk.StringVar(value="")
        ttk.Label(root, textvariable=self.log_var, wraplength=520).pack(
            fill="x", padx=10)

    # --- 폴더/프로그램 목록 ---
    def add_folder(self):
        path = filedialog.askdirectory(title="허용 폴더 선택")
        if path and path not in self.folder_list.get(0, "end"):
            self.folder_list.insert("end", path)

    def remove_folder(self):
        for idx in reversed(self.folder_list.curselection()):
            self.folder_list.delete(idx)

    def toggle_programs(self):
        state = "disabled" if self.all_programs.get() else "normal"
        self.prog_list.configure(state=state)
        self.add_prog_btn.configure(state=state)
        self.del_prog_btn.configure(state=state)

    def add_program(self):
        path = filedialog.askopenfilename(
            title="허용 프로그램 선택",
            filetypes=[("실행 파일", "*.exe"), ("모든 파일", "*.*")])
        if path and path not in self.prog_list.get(0, "end"):
            self.prog_list.insert("end", path)

    def remove_program(self):
        for idx in reversed(self.prog_list.curselection()):
            self.prog_list.delete(idx)

    # --- 연결 ---
    def collect_config(self) -> dict:
        config = dict(self.config)
        config["allowed_roots"] = list(self.folder_list.get(0, "end"))
        config["allowed_programs"] = ([] if self.all_programs.get()
                                      else list(self.prog_list.get(0, "end")))
        config["allow_file_write"] = bool(self.allow_file_write.get())
        config["keep_display_on"] = bool(self.keep_display_on.get())
        config["autostart"] = bool(self.autostart.get())
        token = self.token_var.get().strip()
        if token:
            config["pc_token"] = token
        return config

    def start_agent(self):
        config = self.collect_config()
        if not config["allowed_roots"]:
            messagebox.showwarning("허용 폴더 필요",
                                   "허용 폴더를 하나 이상 지정해 주세요.")
            return
        token = self.token_var.get().strip()
        if not token:
            messagebox.showwarning("토큰 필요", "PC 토큰을 입력해 주세요.")
            return
        save_config(config)
        self.config = config
        try:
            import autostart as autostart_mod
            registered = autostart_mod.apply(bool(config.get("autostart", True)))
            if config.get("autostart", True) and not registered:
                self.log_var.set("시작프로그램 등록에 실패했어요 (윈도우에서만 가능).")
        except Exception as exc:
            self.log_var.set("시작프로그램 등록 오류: %s" % exc)
        os.environ["PC_AGENT_TOKEN"] = token
        # 절전 방지(KeepAwake)는 폴링 루프(run_poll_loop)가 켠다.
        # 여기서 또 켜면 스레드별로 따로 걸려 해제가 어긋난다 (v1.21).
        self.stop_event.clear()
        self.agent_thread = threading.Thread(
            target=self._run_agent, args=(config,), daemon=True)
        self.agent_thread.start()
        self.status_var.set("● 연결됨 (잠금 대기 중)")
        self._poll_lock_state()
        self.disconnect_btn.configure(state="normal")
        self.start_btn.configure(state="disabled")
        self.log_var.set("허용 폴더: " + ", ".join(config["allowed_roots"])
                         + (" · 파일 변경 허용" if config["allow_file_write"] else " · 파일 변경 꺼짐"))

    def _run_agent(self, config: dict):
        try:
            import main as agent_main
            merged = agent_main.merge_config(config)  # 합집합 포함 (v1.29)
            agent = agent_main.build_agent(
                merged, ui_enabled=True,
                config_dir=os.path.dirname(CONFIG_PATH))
            self._agent = agent
            agent["ui"].start()
            interval = float(merged.get("poll_interval_seconds", 3))
            agent_main.run_poll_loop(agent, interval=interval)
        except Exception as exc:  # UI에 오류 표시
            self.root.after(0, lambda: self.log_var.set("오류: %s" % exc))
            self.root.after(0, self.disconnect)

    def _poll_lock_state(self):
        """허브 허용 상태를 5초마다 읽어 잠금 표시를 갱신한다."""
        agent = getattr(self, "_agent", None)
        gate = agent.get("access_gate") if agent else None
        if gate is not None:
            def fetch():
                try:
                    allowed = gate.allowed_handles()
                except Exception:
                    return
                def update():
                    if allowed:
                        self.lock_var.set("🟢 허용 중: " + ", ".join(
                            "@" + h for h in allowed))
                        self.status_var.set("● 연결됨 (허용된 AI 명령 대기 중)")
                    else:
                        self.lock_var.set(
                            "🔒 잠금 상태 — 폰 허브 페이지에서 AI를 허용하세요")
                        self.status_var.set("● 연결됨 (잠금 대기 중)")
                self.root.after(0, update)
            threading.Thread(target=fetch, daemon=True).start()
        if self.agent_thread is not None and self.agent_thread.is_alive():
            self.root.after(5000, self._poll_lock_state)

    def disconnect(self):
        # 폴링 루프도 실제로 멈춘다. 안 멈추면 재연결 때 폴러가 두 개가 된다.
        agent = getattr(self, "_agent", None)
        if agent is not None:
            try:
                agent["controller"].disconnect("설정 UI에서 연결 끊기")
            except Exception:
                pass
            self._agent = None
        try:
            config = self.collect_config()
            save_config(config)
            self.config = config
        except Exception:
            pass
        self.stop_event.set()
        self.status_var.set("● 연결 안 됨")
        self.lock_var.set("🔒 잠금 상태 — 폰 허브 페이지에서 AI를 허용하세요")
        self.disconnect_btn.configure(state="disabled")
        self.start_btn.configure(state="normal")
        self.log_var.set("연결을 끊었습니다. 다시 시작하려면 버튼을 누르세요.")


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    root = tk.Tk()
    app = SettingsApp(root)
    if "--autostart" in argv:
        # PC 켜져서 자동 실행된 경우: 설정이 갖춰져 있으면 바로 잠금 대기로
        # 연결하고 창은 최소화한다. 설정이 없으면 창을 열어 입력을 받는다.
        config = app.collect_config()
        if config.get("allowed_roots") and (
                config.get("pc_token") or os.environ.get("PC_AGENT_TOKEN")):
            app.start_agent()
            root.iconify()
    root.mainloop()


if __name__ == "__main__":
    main()
