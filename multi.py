"""Roblox Multi — несколько клиентов Roblox одновременно на одном ПК.

Почему обычный второй клиент закрывается:
  1) клиент создаёт объекты ROBLOX_singletonMutex / ROBLOX_singletonEvent и,
     увидев их, считает, что уже запущен;
  2) у свежих версий есть ещё один лок — мьютекс с именем из полного пути
     RobloxPlayerBeta.exe ("...RobloxPlayerBeta.exe.mtx", логика NoReload).
     Второй запуск того же файла видит его и тихо выходит.

Что делает программа:
  * заранее занимает ROBLOX_singletonMutex + ROBLOX_singletonEvent (держит их
    отдельный поток, пока открыто окно программы);
  * для 2-го, 3-го и т.д. клиента запускает exe по другому пути — через
    junction-ссылки на папку версии. Имя per-exe мьютекса получается разным,
    и клиенты не мешают друг другу.

Ничего не патчится и не инжектится, файлы Roblox не меняются.

Запуск:
    RobloxMulti.exe              — окно
    RobloxMulti.exe --cli 3      — открыть 3 клиента и держать лок
    RobloxMulti.exe --reset      — закрыть все процессы Roblox
"""
import ctypes
import os
import subprocess
import sys
import time
from ctypes import wintypes

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
psapi = ctypes.WinDLL("psapi", use_last_error=True)
user32 = ctypes.WinDLL("user32", use_last_error=True)

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
PROCESS_TERMINATE = 0x0001
WAIT_OBJECT_0 = 0
WAIT_ABANDONED = 0x80
ERROR_ALREADY_EXISTS = 183
SYNCHRONIZE = 0x00100000

kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
kernel32.OpenProcess.restype = wintypes.HANDLE

kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.CloseHandle.restype = wintypes.BOOL

kernel32.QueryFullProcessImageNameW.argtypes = [
    wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)
]
kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL

kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
kernel32.CreateMutexW.restype = wintypes.HANDLE

kernel32.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
kernel32.CreateEventW.restype = wintypes.HANDLE

kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
kernel32.WaitForSingleObject.restype = wintypes.DWORD

kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
kernel32.TerminateProcess.restype = wintypes.BOOL

kernel32.GetConsoleWindow.restype = wintypes.HWND

psapi.EnumProcesses.argtypes = [
    ctypes.POINTER(wintypes.DWORD), wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)
]
psapi.EnumProcesses.restype = wintypes.BOOL

ROBLOX_NAMES = ("robloxplayerbeta", "robloxcrashhandler")
LINK_PREFIX = "rbxmulti-"


# ---------------------------------------------------------------- процессы

def _pids():
    arr = (wintypes.DWORD * 8192)()
    needed = wintypes.DWORD()
    if not psapi.EnumProcesses(arr, ctypes.sizeof(arr), ctypes.byref(needed)):
        return []
    count = int(needed.value) // ctypes.sizeof(wintypes.DWORD)
    return [arr[i] for i in range(count)]


def _proc_name(pid):
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(512)
        size = wintypes.DWORD(len(buf))
        if not kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return ""
        return os.path.basename(buf.value)
    finally:
        kernel32.CloseHandle(handle)


def roblox_processes():
    """[(pid, name)] процессов Roblox (сам RobloxMulti сюда не попадает)."""
    me = os.getpid()
    out = []
    for pid in _pids():
        if not pid or pid == me:
            continue
        name = _proc_name(pid)
        low = name.lower()
        if name and any(n in low for n in ROBLOX_NAMES):
            out.append((pid, name))
    return out


def kill_roblox(log=print, wait=8.0):
    """Закрывает все процессы Roblox. Возвращает число закрытых."""
    pids = [pid for pid, _ in roblox_processes()]
    if not pids:
        return 0
    log("закрываю Roblox: %s" % ", ".join(map(str, pids)))
    for pid in pids:
        handle = kernel32.OpenProcess(PROCESS_TERMINATE, False, pid)
        if handle:
            kernel32.TerminateProcess(handle, 1)
            kernel32.CloseHandle(handle)

    deadline = time.time() + wait
    while time.time() < deadline and roblox_processes():
        time.sleep(0.2)
    return len(pids)


def _visible_window_pids():
    result = set()
    proc_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def callback(hwnd, _lparam):
        if user32.IsWindowVisible(hwnd):
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value:
                result.add(pid.value)
        return True

    user32.EnumWindows(proc_type(callback), 0)
    return result


def active_clients():
    """pid клиентов Roblox, у которых есть видимое окно."""
    with_window = _visible_window_pids()
    return [
        pid for pid, name in roblox_processes()
        if pid in with_window and name.lower().startswith("robloxplayerbeta")
    ]


# ---------------------------------------------------------------- лок

class SingletonHolder:
    """Держит ROBLOX_singletonMutex (и событие) на отдельном потоке.

    Клиент проверяет, существует ли объект, и если да — считает, что уже
    запущен. Кто держит объект, ему не важно: главное, чтобы это был не другой
    клиент. Владение мьютексом привязано к потоку, поэтому поток живёт всё
    время работы программы. Пока он жив, клиенты можно открывать по одному.
    """

    MUTEX = "ROBLOX_singletonMutex"
    EVENT = "ROBLOX_singletonEvent"

    def __init__(self):
        self.thread = None
        self.owned = False
        self.ready = None
        self._mutex_handle = None

    def start(self, wait=2.0):
        import threading
        if self.thread is not None and self.thread.is_alive():
            return self.owned
        self.ready = threading.Event()
        self.thread = threading.Thread(target=self._run, name="RobloxSingletonHolder", daemon=True)
        self.thread.start()
        self.ready.wait(wait)
        return self.owned

    def _run(self):
        # событие держим всегда, даже пока мьютекс занят клиентом
        kernel32.CreateEventW(None, True, False, self.EVENT)
        while True:
            if not self.owned:
                mutex = kernel32.CreateMutexW(None, True, self.MUTEX)
                err = ctypes.get_last_error()
                if mutex:
                    if err == ERROR_ALREADY_EXISTS:
                        # объект уже есть: забираем владение, только если хозяин умер
                        result = kernel32.WaitForSingleObject(mutex, 0)
                        if result in (WAIT_OBJECT_0, WAIT_ABANDONED):
                            self.owned = True
                            self._mutex_handle = mutex
                        else:
                            kernel32.CloseHandle(mutex)
                    else:
                        self.owned = True
                        self._mutex_handle = mutex
            if self.ready is not None:
                self.ready.set()
            time.sleep(0.5)


HOLDER = SingletonHolder()


# ---------------------------------------------------------------- пути/ссылки

def versions_dir():
    return os.path.join(os.environ.get("LOCALAPPDATA", ""), "Roblox", "Versions")


def roblox_exe():
    """Путь к самому свежему RobloxPlayerBeta.exe или None."""
    base = versions_dir()
    if not os.path.isdir(base):
        return None
    found = []
    for name in os.listdir(base):
        path = os.path.join(base, name, "RobloxPlayerBeta.exe")
        if os.path.isfile(path):
            found.append((os.path.getmtime(path), path))
    if not found:
        return None
    found.sort(reverse=True)
    return found[0][1]


def _remove_junction(path):
    """Удаляет junction/симлинк, не трогая содержимое цели."""
    if not os.path.lexists(path):
        return
    try:
        os.rmdir(path)  # для junction удаляет только ссылку
    except OSError:
        pass


def clean_links(log=None):
    base = versions_dir()
    if not os.path.isdir(base):
        return
    for name in os.listdir(base):
        if name.lower().startswith(LINK_PREFIX):
            _remove_junction(os.path.join(base, name))


def link_exe(index, version_dir, log=None):
    """exe по отдельному пути (junction) — чтобы per-exe лок был свой."""
    base = os.path.dirname(version_dir)
    link = os.path.join(base, "%s%d" % (LINK_PREFIX, index))
    target = os.path.realpath(version_dir)
    if os.path.lexists(link):
        same = False
        try:
            same = os.path.realpath(link).lower() == target.lower()
        except OSError:
            same = False
        if same and os.path.isfile(os.path.join(link, "RobloxPlayerBeta.exe")):
            return os.path.join(link, "RobloxPlayerBeta.exe")
        _remove_junction(link)

    creationflags = 0x08000000  # CREATE_NO_WINDOW, чтобы не мигала консоль
    subprocess.run(
        ["cmd", "/c", "mklink", "/J", link, version_dir],
        capture_output=True, text=True, creationflags=creationflags,
    )
    exe = os.path.join(link, "RobloxPlayerBeta.exe")
    if not os.path.isfile(exe):
        if log:
            log("не смог создать ссылку %s" % link)
        return None
    return exe


# ---------------------------------------------------------------- запуск

def _spawn(exe):
    try:
        subprocess.Popen([exe], close_fds=True)
        return True
    except Exception:
        return False


def _wait_clients(more_than, timeout):
    deadline = time.time() + timeout
    while time.time() < deadline:
        pids = active_clients()
        if len(pids) > more_than:
            return pids
        time.sleep(0.4)
    return active_clients()


def launch_clients(count, log=print, restart=False):
    exe = roblox_exe()
    if not exe:
        log("Roblox не найден. Установи клиент Roblox и запусти его один раз вручную.")
        return False

    version_dir = os.path.dirname(exe)

    if roblox_processes():
        if restart:
            kill_roblox(log=log)
        elif not HOLDER.owned:
            log("Roblox уже запущен. Лок нужно занять ДО старта клиентов.")
            log("Закрой все окна Roblox (кнопка «Закрыть Roblox») и нажми «Запустить» снова.")
            return False

    if not HOLDER.start(wait=3.0):
        log("Не смог занять лок ROBLOX_singletonMutex — его держит другой процесс.")
        log("Закрой Roblox (и Bloxstrap/RAM, если запущены) и повтори.")
        return False
    log("Лок занят — мультиклиент включён.")

    clean_links()

    have = len(active_clients())
    log("Сейчас открыто клиентов: %d, нужно: %d." % (have, count))
    if have >= count:
        log("Уже открыто столько, сколько нужно.")
        return True

    for i in range(have, count):
        # первый клиент — обычный путь, остальные — через свою ссылку
        target = exe if i == 0 else link_exe(i + 1, version_dir, log=log)
        if not target:
            log("Не удалось подготовить путь для клиента %d — остановился." % (i + 1))
            return False

        ok = False
        for attempt in (1, 2):
            log("[%d/%d] запускаю клиент (попытка %d)..." % (i + 1, count, attempt))
            if not _spawn(target):
                log("  не смог запустить exe")
                break

            before = len(active_clients())
            pids = _wait_clients(before, timeout=45.0)
            if len(pids) > before:
                ok = True
                log("  окно открылось (всего клиентов: %d)." % len(pids))
                time.sleep(1.2)
                break
            log("  клиент не открыл окно за 45 с.")

        if not ok:
            log("Не получилось открыть клиент %d — остановился." % (i + 1))
            return False

    log("Готово. Клиентов с окном: %d." % len(active_clients()))
    return True


def describe_lock():
    if HOLDER.owned:
        return "мультиклиент включён"
    if roblox_processes():
        return "Roblox запущен без лока — закрой его"
    return "лок не занят (нажми «Запустить»)"


# ---------------------------------------------------------------- интерфейс

def run_gui():
    import threading
    import tkinter as tk
    from tkinter import messagebox

    root = tk.Tk()
    root.title("Roblox Multi")
    root.geometry("540x400")
    root.resizable(False, False)

    top = tk.Frame(root)
    top.pack(fill="x", padx=10, pady=(10, 4))

    tk.Label(top, text="Клиентов:").pack(side="left")
    count_var = tk.StringVar(value="2")
    spin = tk.Spinbox(top, from_=2, to=8, width=4, textvariable=count_var)
    spin.pack(side="left", padx=(6, 12))

    start_btn = tk.Button(top, text="Запустить")
    start_btn.pack(side="left")
    close_btn = tk.Button(top, text="Закрыть Roblox")
    close_btn.pack(side="left", padx=6)

    status = tk.Label(root, text="", anchor="w", fg="#555")
    status.pack(fill="x", padx=12)

    text = tk.Text(root, height=15, wrap="word")
    text.pack(fill="both", expand=True, padx=10, pady=(4, 10))

    busy = {"value": False}

    def log(msg):
        text.insert("end", str(msg) + "\n")
        text.see("end")
        root.update_idletasks()

    def worker(n, restart):
        try:
            launch_clients(n, log=log, restart=restart)
        except Exception as exc:
            log("ошибка: %s" % exc)
        finally:
            busy["value"] = False
            start_btn.config(state="normal")
            close_btn.config(state="normal")
            spin.config(state="normal")
            status.config(text=describe_lock())

    def on_start():
        if busy["value"]:
            return
        try:
            n = int(count_var.get())
        except ValueError:
            messagebox.showerror("Roblox Multi", "нужно число клиентов")
            return
        if not 2 <= n <= 8:
            messagebox.showerror("Roblox Multi", "от 2 до 8 клиентов")
            return

        restart = False
        if roblox_processes() and not HOLDER.owned:
            answer = messagebox.askyesno(
                "Roblox Multi",
                "Roblox уже запущен.\n\n"
                "Лок нужно занять ДО старта клиентов, поэтому текущие окна надо закрыть.\n"
                "Закрыть Roblox и продолжить?"
            )
            if not answer:
                log("ок: закрой Roblox сам и нажми «Запустить» снова")
                return
            restart = True

        busy["value"] = True
        start_btn.config(state="disabled")
        close_btn.config(state="disabled")
        spin.config(state="disabled")
        status.config(text="работаю...")
        threading.Thread(target=worker, args=(n, restart), daemon=True).start()

    def on_close_roblox():
        n = kill_roblox(log=log)
        if not n:
            log("Roblox не запущен")
        status.config(text=describe_lock())

    start_btn.config(command=on_start)
    close_btn.config(command=on_close_roblox)

    log("1) Roblox должен быть установлен.")
    log("2) Нажми «Запустить» — откроется указанное число клиентов.")
    log("3) В каждом окне войди в свой аккаунт.")
    log("")
    log("Окно программы не закрывай: оно держит лок. Если закрыть — новые")
    log("клиенты перестанут открываться, а уже запущенные могут отвалиться.")
    log("")

    def tick():
        if not busy["value"]:
            status.config(text=describe_lock())
        root.after(1500, tick)

    # лок занимаем сразу при старте (если Roblox ещё не запущен)
    threading.Thread(target=lambda: HOLDER.start(wait=0.5), daemon=True).start()
    tick()
    root.mainloop()


def _hide_console():
    try:
        hwnd = kernel32.GetConsoleWindow()
        if hwnd:
            user32.ShowWindow(hwnd, 0)
    except Exception:
        pass


def main():
    args = sys.argv[1:]
    if "--reset" in args:
        n = kill_roblox(log=print)
        print("закрыто процессов Roblox:", n)
        return
    if "--cli" in args:
        try:
            count = int(args[args.index("--cli") + 1])
        except (IndexError, ValueError):
            print("использование: --cli <2..8> [--restart]")
            return
        ok = launch_clients(count, log=print, restart="--restart" in args)
        if not ok:
            return
        print("")
        print("Окно не закрывай: оно держит лок. Ctrl+C — выйти (клиенты могут закрыться).")
        try:
            while True:
                time.sleep(5)
                if not HOLDER.owned:
                    print("лок потерян — новые клиенты открываться не будут")
        except KeyboardInterrupt:
            print("выход")
        return
    _hide_console()
    run_gui()


if __name__ == "__main__":
    main()
