#!/usr/bin/python3
"""CPU Thermal Control — aplicativo portátil, sem serviço de segundo plano."""
import copy
import hashlib
import stat
import pwd
import subprocess
import json
import fcntl
import queue
import threading
import os
from pathlib import Path
import signal
import sys
import tempfile
import time

CONFIG = Path("/etc/cpu-thermal-limit.json")
HWMON = Path("/sys/class/hwmon")
CPUFREQ = Path("/sys/devices/system/cpu/cpufreq")
THRESHOLDS = (60, 65, 70, 75, 80, 85, 90)
DEFAULT = {"enabled": True, "hysteresis_c": 3,
           "limits": dict(zip(map(str, THRESHOLDS), (90, 80, 70, 60, 40, 20, 0)))}
POLL = 1

def validate(config):
    if not isinstance(config, dict) or set(config) != set(DEFAULT):
        raise ValueError("Formato de configuração inválido.")
    if type(config["enabled"]) is not bool:
        raise ValueError("enabled deve ser booleano.")
    h = config["hysteresis_c"]
    if type(h) is not int or not 0 <= h <= 4:
        raise ValueError("Histerese: use um inteiro de 0 a 4 °C.")
    limits = config["limits"]
    if not isinstance(limits, dict) or set(limits) != set(DEFAULT["limits"]):
        raise ValueError("São necessárias as sete faixas fixas.")
    values = [limits[str(t)] for t in THRESHOLDS]
    if any(type(v) is not int or not 0 <= v <= 100 for v in values):
        raise ValueError("Os percentuais devem ser inteiros entre 0 e 100.")
    if any(a < b for a, b in zip(values, values[1:])):
        raise ValueError("Os limites não podem aumentar com a temperatura.")
    return config

def load_config():
    return validate(json.loads(CONFIG.read_text(encoding="utf-8")))

def atomic_json(path, data):
    fd, name = tempfile.mkstemp(prefix=".thermal-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
            os.fchmod(f.fileno(), 0o644)
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)

def read_int(path):
    return int(path.read_text().strip())

def temperature(root=HWMON):
    values = []
    for node in root.glob("hwmon*"):
        try:
            if (node / "name").read_text().strip() != "coretemp":
                continue
        except OSError:
            continue
        for file in node.glob("temp*_input"):
            try:
                value = read_int(file)
                if -40000 <= value <= 150000:
                    values.append(value)
            except (OSError, ValueError):
                continue
    return max(values) if values else None

def policies(root=CPUFREQ):
    return sorted(p for p in root.glob("policy*") if p.is_dir())

def bounds(policy):
    if (policy / "scaling_driver").read_text().strip() != "intel_cpufreq":
        raise ValueError("Driver não suportado (esperado intel_cpufreq).")
    low, high = (read_int(policy / f"cpuinfo_{k}_freq") for k in ("min", "max"))
    if not 0 < low <= high:
        raise ValueError("Faixa de frequência inválida.")
    return low, high

def target_freq(low, high, percent):
    return low + (high - low) * percent // 100

def thermal_band(temp, previous, hysteresis):
    """Band 0 is below 60°C; bands 1–7 correspond to THRESHOLDS."""
    raw = sum(temp >= t * 1000 for t in THRESHOLDS)
    if previous is None or raw >= previous:
        return raw
    while previous > raw and temp <= (THRESHOLDS[previous - 1] - hysteresis) * 1000:
        previous -= 1
    return previous

def percent_for(config, band):
    return 100 if band == 0 else config["limits"][str(THRESHOLDS[band - 1])]

def write_freq(policy, kind, value):
    path = policy / ("scaling_" + kind + "_freq")
    if read_int(path) != value:
        path.write_text(str(value) + "\n")
    return read_int(path)

class Control:
    def __init__(self, policy):
        self.policy = policy
        self.low, self.high = bounds(policy)
        self.before = self.current()
        self.last = None
        self.changed_min = False

    def current(self):
        return tuple(read_int(self.policy / f"scaling_{k}_freq") for k in ("min", "max"))

    def apply(self, percent):
        cap = target_freq(self.low, self.high, percent)
        minimum, maximum = self.current()
        try:
            if minimum > cap:
                write_freq(self.policy, "min", cap)
                self.changed_min = True
            write_freq(self.policy, "max", cap)
            if self.changed_min and self.before[0] > self.current()[0]:
                write_freq(self.policy, "min", min(self.before[0], self.current()[1]))
        finally:
            self.last = self.current()
        return self.last[1]

    def restore(self):
        # Do not overwrite another controller's changes after our last write.
        if self.last is None or self.current() != self.last:
            return
        original_min, original_max = self.before
        if self.current()[0] > original_max:
            write_freq(self.policy, "min", original_min)
        write_freq(self.policy, "max", original_max)
        if self.changed_min:
            write_freq(self.policy, "min", original_min)

LEGACY_HASHES = {'/usr/local/lib/cpu-thermal-control/thermal.py': '6e2fc9c97b93b615137431f02e3d5b77c0b2529280ee7c93e3e232d2ed4dbf88', '/usr/local/lib/cpu-thermal-control/gui.py': '5de32bda4f8fef7a295e62ffed4329d88761252f4b22496467450c24e2e9fcde', '/usr/local/bin/cpu-thermal-limit': 'aee7b36f23ed7cd38f2e32dc33e65241360133082d71d44ddc01adc1186a3254', '/usr/local/bin/cpu-thermal-config': '52881327671cb29b3be2e5667c4ab22a8135e283235b0236cc8344482d174da0', '/usr/local/bin/cpu-thermal-gui': '5f788616156530c6f07bac42b19e7478311c993c3fb9ed5176e976c2fd0bb4e0', '/usr/local/share/applications/cpu-thermal-gui.desktop': '8a8d91de36fd3152bccb4a9fad941b6a1ac65377decab64c31bbc3b347a80323'}
ROOT_COPY = Path("/usr/local/lib/cpu-thermal-control/portable.py")
UNIT = Path("/etc/systemd/system/cpu-thermal-limit.service")
SERVICE = "cpu-thermal-limit.service"
MARKER = "# CPU Thermal Control portable v4"
UNIT_TEXT = f"""{MARKER}
[Unit]
Description=CPU Thermal Control
After=local-fs.target

[Service]
Type=simple
ExecStart=/usr/bin/python3 -I {ROOT_COPY} --daemon
Restart=on-failure
RestartSec=2
TimeoutStopSec=10
RuntimeDirectory=cpu-thermal-limit
RuntimeDirectoryMode=0755
UMask=0022
NoNewPrivileges=yes
PrivateTmp=yes
ProtectHome=yes
ProtectSystem=strict
ReadWritePaths=/sys/devices/system/cpu/cpufreq

[Install]
WantedBy=multi-user.target
"""
def known_unit():
    """Recognize only the service units delivered in this conversation."""
    try:
        text = UNIT.read_text()
        return (text == UNIT_TEXT
                or text in (UNIT_TEXT.replace("portable v4", "portable v2"), UNIT_TEXT.replace("portable v4", "portable v3"))
                or text == UNIT_TEXT.replace(MARKER + "\n", "").replace(
                    f"ExecStart=/usr/bin/python3 -I {ROOT_COPY} --daemon",
                    "ExecStart=/usr/local/bin/cpu-thermal-limit")
                or ("Description=CPU Thermal Frequency Limiter" in text.splitlines()
                    and "ExecStart=/usr/local/bin/cpu-thermal-limit" in text.splitlines()))
    except OSError:
        return False

def systemctl(*args, check=True):
    p = subprocess.run(["/usr/bin/systemctl", *args], capture_output=True, text=True, timeout=30)
    if check and p.returncode:
        raise RuntimeError((p.stderr or p.stdout).strip() or "Falha: systemctl " + " ".join(args))
    return p

def field_changed(raw, saved):
    try:
        return int(raw) != saved
    except (ValueError, TypeError):
        return True

def admin_command(source, action, config=None, privileged=None):
    if privileged is None:
        privileged = os.geteuid() == 0
    args = ["/usr/bin/python3", "-I", str(source), "--" + action]
    if not privileged:
        args.insert(0, "/usr/bin/pkexec")
    if config is not None:
        args.append(json.dumps(config))
    return args


def cleanup_legacy():
    """Only remove exact app service variants, never unrelated systemd units."""
    if not known_unit():
        if UNIT.exists():
            raise RuntimeError("Há um serviço de mesmo nome não reconhecido; não foi alterado.")
        return
    systemctl("disable", "--now", SERVICE)
    UNIT.unlink()
    ROOT_COPY.unlink(missing_ok=True)
    systemctl("daemon-reload")
    for name, expected in LEGACY_HASHES.items():
        p = Path(name)
        try:
            if not p.is_symlink() and p.is_file() and hashlib.sha256(p.read_bytes()).hexdigest() == expected:
                p.unlink()
        except OSError:
            pass

def release_all(controls=(), root=CPUFREQ):
    """Restore any minimum changed by us, then release the maximum to hardware."""
    errors = []
    for control in controls:
        try:
            control.restore()
        except (OSError, ValueError) as exc:
            errors.append(f"{control.policy.name}: {exc}")
    found = policies(root)
    if not found:
        errors.append("Nenhuma política cpufreq encontrada.")
    for policy in found:
        try:
            _, high = bounds(policy)
            actual = write_freq(policy, "max", high)
            if actual != high:
                errors.append(f"{policy.name}: teto retornado {actual//1000} MHz, esperado {high//1000} MHz.")
        except (OSError, ValueError) as exc:
            errors.append(f"{policy.name}: {exc}")
    return errors

def lock_controller():
    fd = os.open("/run/lock/cpu-thermal-control-portable.lock",
                 os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != 0:
            raise RuntimeError("Arquivo de bloqueio inseguro.")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        raise RuntimeError("Outro controlador portátil está em execução.")
    except Exception:
        os.close(fd)
        raise
    return fd

def emit(kind, **data):
    print(json.dumps({"kind": kind, **data}, ensure_ascii=False), flush=True)

def worker(config):
    lock = lock_controller()
    controls = {}
    stopped = threading.Event()
    commands = queue.Queue()
    def stop(*_):
        stopped.set()
    def read_commands():
        try:
            for line in sys.stdin:
                if len(line) > 8192:
                    commands.put({"command":"invalid"})
                    continue
                try:
                    commands.put(json.loads(line))
                except ValueError:
                    commands.put({"command":"invalid"})
        finally:
            stopped.set()
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, stop)
    threading.Thread(target=read_commands, daemon=True).start()
    release_needed = False
    try:
        cleanup_legacy()
        found = policies()
        if not found:
            raise RuntimeError("Nenhuma política cpufreq encontrada.")
        for p in found:
            bounds(p)
        release_needed = True
        band = None
        while not stopped.is_set():
            while True:
                try:
                    msg = commands.get_nowait()
                except queue.Empty:
                    break
                if not isinstance(msg, dict):
                    emit("error", message="Comando inválido.")
                elif msg.get("command") == "stop":
                    stopped.set()
                elif msg.get("command") == "config":
                    try:
                        config = validate(msg.get("config"))
                        band = None
                    except ValueError as exc:
                        emit("error", message=str(exc))
                else:
                    emit("error", message="Comando inválido.")
            if stopped.is_set():
                break
            temp = temperature()
            errors = []
            if temp is None:
                percent = 0
                band = None
                errors.append("Sensor coretemp indisponível.")
            else:
                band = thermal_band(temp, band, config["hysteresis_c"])
                percent = percent_for(config, band)
            found = policies()
            if not found:
                errors.append("Nenhuma política cpufreq encontrada.")
            for p in found:
                try:
                    if p not in controls:
                        controls[p] = Control(p)
                    controls[p].apply(percent)
                except (OSError, ValueError) as exc:
                    errors.append(f"{p.name}: {exc}")
            emit("status", percent=percent, errors=errors)
            stopped.wait(POLL)
    finally:
        try:
            if release_needed:
                errors = release_all(controls.values())
                try:
                    emit("released", errors=errors)
                except BrokenPipeError:
                    pass
                if errors:
                    raise RuntimeError("; ".join(errors))
        finally:
            os.close(lock)

def release_only():
    lock = lock_controller()
    try:
        cleanup_legacy()
        errors = release_all()
        emit("released", errors=errors)
        if errors:
            raise RuntimeError("; ".join(errors))
    finally:
        os.close(lock)

def admin_command(action, config=None):
    args = ["/usr/bin/python3", "-I", str(Path(__file__).resolve()), "--" + action]
    if os.geteuid() != 0:
        args.insert(0, "/usr/bin/pkexec")
    if config is not None:
        args.append(json.dumps(config))
    return args

def config_path():
    return Path.home() / ".config/cpu-thermal-control/config.json"

def local_io(action, config=None):
    # Config is per-user. Never write root-owned files into the sudo user's home.
    if os.geteuid() == 0 and os.environ.get("SUDO_USER"):
        user = os.environ["SUDO_USER"]
        uid = int(os.environ.get("SUDO_UID", "-1"))
        if uid != 0 and pwd.getpwnam(user).pw_uid == uid:
            args = ["/usr/sbin/runuser", "-u", user, "--", "/usr/bin/python3", "-I",
                    str(Path(__file__).resolve()), "--local-" + action]
            if config is not None:
                args.append(json.dumps(config))
            proc = subprocess.run(args, capture_output=True, text=True, timeout=10)
            if proc.returncode:
                raise RuntimeError(proc.stderr.strip() or "Não foi possível acessar a configuração.")
            return json.loads(proc.stdout) if action == "read" else None
    path = config_path()
    if action == "read":
        # Migrate existing configuration as a read-only fallback.
        return validate(json.loads((path if path.exists() else CONFIG).read_text()))
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_json(path, validate(config))

def load_local_config():
    return local_io("read")

def save_local_config(config):
    local_io("write", config)

def entry():
    args = sys.argv[1:]
    if args == ["--local-read"]:
        print(json.dumps(local_io("read")))
    elif len(args) == 2 and args[0] == "--local-write":
        local_io("write", validate(json.loads(args[1])))
    elif args == ["--release"]:
        if os.geteuid() != 0:
            raise RuntimeError("Autorização administrativa necessária.")
        release_only()
    elif len(args) == 2 and args[0] == "--worker":
        if os.geteuid() != 0:
            raise RuntimeError("Autorização administrativa necessária.")
        worker(validate(json.loads(args[1])))
    else:
        raise RuntimeError("Operação inválida.")

class App:
    def __init__(self, root):
        self.root = root
        root.title("CPU Thermal Control 3.0")
        root.minsize(540, 630)
        self.process = None
        self.action = None
        self.events = queue.Queue()
        self.closing = False
        self.stopping = False
        self.worker_ready = False
        self.last_percent = None
        self.saved_config = None
        self.baseline = copy.deepcopy(DEFAULT)
        self.spinboxes = []
        self.hysteresis_box = None
        self.low, self.high = 1600000, 3900000
        try:
            p = policies()
            if p:
                self.low, self.high = bounds(p[0])
        except (OSError, ValueError):
            pass
        self.power_state = tk.StringVar(value="Consultando…")
        self.install_state = tk.StringVar(value="Portátil · sem serviço")
        self.save_state = tk.StringVar(value="")
        self.feedback = tk.StringVar(value="")
        style = ttk.Style(root)
        style.configure("Edited.TSpinbox", fieldbackground="#fff0c2", foreground="#754800")
        style.map("Edited.TSpinbox", fieldbackground=[("!disabled", "#fff0c2")],
                  foreground=[("!disabled", "#754800")])
        self.hysteresis = tk.StringVar()
        self.values = [tk.StringVar() for _ in THRESHOLDS]
        self.mhz = [tk.StringVar() for _ in THRESHOLDS]
        self.status = tk.StringVar(value="Controle desligado")
        self.temp = tk.StringVar(value="—")
        self.current = tk.StringVar(value="—")
        self.cap = tk.StringVar(value="—")
        panel = ttk.Frame(root, padding=18)
        panel.pack(fill="both", expand=True)
        ttk.Label(panel, text="CPU Thermal Control", font=("TkDefaultFont", 17, "bold")).pack(anchor="w")
        mode = ("Administrador (sudo)" if os.environ.get("SUDO_USER") else "Administrador (root)") if os.geteuid() == 0 else "Usuário normal · autorização ao ligar"
        ttk.Label(panel, text=mode).pack(anchor="w", pady=(0, 12))
        stats = ttk.Frame(panel)
        stats.pack(fill="x", pady=(0, 8))
        for i, (label, var) in enumerate((("Temperatura", self.temp), ("CPU atual (máx.)", self.current), ("Limite aplicado", self.cap))):
            stats.columnconfigure(i, weight=1)
            ttk.Label(stats, text=label).grid(row=0, column=i, sticky="w")
            ttk.Label(stats, textvariable=var, font=("TkDefaultFont", 15, "bold")).grid(row=1, column=i, sticky="w")
        ttk.Separator(panel).pack(fill="x", pady=8)
        controls = ttk.Frame(panel)
        controls.pack(fill="x", pady=(4, 4))
        self.power_label = ttk.Label(controls, textvariable=self.power_state, font=("TkDefaultFont", 12, "bold"))
        self.power_label.pack(side="left")
        self.off_button = ttk.Button(controls, text="Desligar", command=self.power_off)
        self.off_button.pack(side="right", padx=(5, 0))
        self.on_button = ttk.Button(controls, text="Ligar", command=self.power_on)
        self.on_button.pack(side="right")
        self.install_label = ttk.Label(panel, textvariable=self.install_state, wraplength=490)
        self.install_label.pack(anchor="w", pady=(2, 4))

        table = ttk.Frame(panel)
        table.pack(fill="x", pady=10)
        table.columnconfigure(1, weight=1)
        for i, label in enumerate(("Temperatura", "Limite (%)", "Frequência máxima")):
            ttk.Label(table, text=label, font=("TkDefaultFont", 10, "bold")).grid(row=0, column=i, sticky="w", padx=(0, 12))
        ttk.Label(table, text="Abaixo de 60 °C").grid(row=1, column=0, sticky="w", pady=3)
        ttk.Label(table, text="100%").grid(row=1, column=1, sticky="w")
        ttk.Label(table, text=f"{self.high//1000} MHz").grid(row=1, column=2, sticky="w")
        for i, t in enumerate(THRESHOLDS):
            ttk.Label(table, text=f"{t} °C ou mais").grid(row=i+2, column=0, sticky="w", pady=3)
            spin = ttk.Spinbox(table, from_=0, to=100, increment=5, textvariable=self.values[i], width=8)
            spin.grid(row=i+2, column=1, sticky="w", padx=(0, 12))
            self.spinboxes.append(spin)
            ttk.Label(table, textvariable=self.mhz[i]).grid(row=i+2, column=2, sticky="w")
            self.values[i].trace_add("write", lambda *_: self.update_previews())
        row = ttk.Frame(panel)
        row.pack(fill="x")
        ttk.Label(row, text="Histerese de recuperação (°C)").pack(side="left")
        self.hysteresis_box = ttk.Spinbox(row, from_=0, to=4, width=5, textvariable=self.hysteresis)
        self.hysteresis_box.pack(side="right")
        self.hysteresis.trace_add("write", lambda *_: self.update_previews())
        self.save_label = ttk.Label(panel, textvariable=self.save_state, font=("TkDefaultFont", 10, "bold"))
        self.save_label.pack(anchor="w", pady=(4, 6))
        ttk.Separator(panel).pack(fill="x", pady=5)
        ttk.Label(panel, textvariable=self.status, wraplength=490).pack(anchor="w", pady=(4, 0))
        self.feedback_label = ttk.Label(panel, textvariable=self.feedback, wraplength=490)
        self.feedback_label.pack(anchor="w", pady=(2, 2))
        buttons = ttk.Frame(panel)
        buttons.pack(fill="x", pady=(10, 0))
        ttk.Button(buttons, text="Restaurar padrão", command=lambda: self.populate(DEFAULT)).pack(side="left")
        self.apply_button = ttk.Button(buttons, text="Aplicar e salvar", command=self.apply)
        self.apply_button.pack(side="right")
        try:
            config = load_local_config()
            self.saved_config = copy.deepcopy(config)
            self.baseline = copy.deepcopy(config)
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired):
            config = DEFAULT
        root.protocol("WM_DELETE_WINDOW", self.close)
        self.populate(config)
        self.refresh()
        if known_unit():
            root.after(200, self.power_off)

    def populate(self, config):
        self.hysteresis.set(str(config["hysteresis_c"]))
        for t, var in zip(THRESHOLDS, self.values):
            var.set(str(config["limits"][str(t)]))
        self.update_previews()

    def update_previews(self):
        for var, label in zip(self.values, self.mhz):
            try:
                val = int(var.get())
                if not 0 <= val <= 100:
                    raise ValueError()
                label.set(f"{target_freq(self.low, self.high, val)//1000} MHz")
            except ValueError:
                label.set("—")
        changed = []
        for t, var, spin in zip(THRESHOLDS, self.values, self.spinboxes):
            dirty = field_changed(var.get(), self.baseline["limits"][str(t)])
            spin.configure(style="Edited.TSpinbox" if dirty else "TSpinbox")
            changed.append(dirty)
        if self.hysteresis_box is not None:
            dirty = field_changed(self.hysteresis.get(), self.baseline["hysteresis_c"])
            self.hysteresis_box.configure(style="Edited.TSpinbox" if dirty else "TSpinbox")
            changed.append(dirty)
        if not hasattr(self, "save_label"):
            return
        count = sum(changed)
        if count:
            self.save_state.set(f"{count} campo(s) alterado(s) · alterações não salvas")
            self.save_label.configure(foreground="#9a6700")
        elif self.saved_config is None:
            self.save_state.set("Valores padrão · ainda não salvos")
            self.save_label.configure(foreground="#9a6700")
        else:
            self.save_state.set("Configuração salva")
            self.save_label.configure(foreground="#198754")
        if hasattr(self, "apply_button"):
            self.apply_button.configure(state="disabled" if self.stopping or (not count and self.saved_config is not None) else "normal")

    def notify(self, message="", error=False):
        self.feedback.set(message)
        self.feedback_label.configure(foreground="#b42318" if error else "#198754")

    def edited_config(self):
        return validate({"enabled": True, "hysteresis_c": int(self.hysteresis.get()),
                         "limits": {str(t): int(v.get()) for t, v in zip(THRESHOLDS, self.values)}})

    def save_form(self):
        config = self.edited_config()
        save_local_config(config)
        self.saved_config = copy.deepcopy(config)
        self.baseline = copy.deepcopy(config)
        self.update_previews()
        return config

    def apply(self):
        try:
            config = self.save_form()
            if self.process and self.action == "worker" and not self.stopping:
                self.send({"command":"config","config":config})
            self.notify()
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
            self.notify("Não foi possível aplicar: " + str(exc), True)

    def send(self, msg):
        if self.process is None or self.process.stdin is None:
            raise RuntimeError("Controle não está em execução.")
        self.process.stdin.write(json.dumps(msg) + "\n")
        self.process.stdin.flush()

    def begin(self, action, config=None):
        if self.process:
            return
        self.events = queue.Queue()
        try:
            process = subprocess.Popen(admin_command(action, config), stdin=subprocess.PIPE,
                                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                       text=True, bufsize=1)
        except OSError as exc:
            self.notify(str(exc), True)
            return
        self.process = process
        self.action = action
        self.worker_ready = False
        self.stopping = action == "release"
        self.last_percent = None
        self.notify()
        def reader():
            try:
                for line in process.stdout:
                    try:
                        self.events.put(json.loads(line))
                    except ValueError:
                        self.events.put({"kind":"error","message":line.strip()})
            finally:
                self.events.put({"kind":"exit","code":process.wait()})
        threading.Thread(target=reader, daemon=True).start()
        self.update_previews()
        self.refresh_state()

    def power_on(self):
        if self.process:
            return
        try:
            config = self.save_form()
            self.begin("worker", config)
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
            self.notify("Não foi possível ligar: " + str(exc), True)

    def power_off(self):
        if self.process:
            if self.action == "worker" and not self.stopping:
                self.stopping = True
                try:
                    self.send({"command":"stop"})
                except (OSError, RuntimeError):
                    pass
                try:
                    self.process.stdin.close()
                except OSError:
                    pass
                self.update_previews()
            return
        # Also release any stale cap left by a previous version.
        self.begin("release")

    def close(self):
        self.closing = True
        if self.process:
            self.power_off()
        else:
            self.root.destroy()

    def drain_events(self):
        while True:
            try:
                event = self.events.get_nowait()
            except queue.Empty:
                return
            if not isinstance(event, dict):
                continue
            kind = event.get("kind")
            if kind == "status":
                self.worker_ready = True
                self.last_percent = event.get("percent")
                errors = event.get("errors", [])
                self.status.set("; ".join(errors) if errors else f"Limite automático: {self.last_percent}%")
            elif kind == "error":
                self.notify(event.get("message", "Falha de controle"), True)
            elif kind == "released":
                errors = event.get("errors", [])
                self.notify("; ".join(errors) if errors else "Limite de hardware restaurado.", bool(errors))
            elif kind == "exit":
                if event.get("code") != 0 and not self.feedback.get():
                    self.notify("Não foi possível concluir ou a autorização foi cancelada.", True)
                if self.process and self.process.stdin and not self.process.stdin.closed:
                    try:
                        self.process.stdin.close()
                    except OSError:
                        pass
                self.process = None
                self.action = None
                self.stopping = False
                self.worker_ready = False
                self.last_percent = None
                self.update_previews()
                if self.closing:
                    self.root.destroy()
                    return

    def refresh_state(self):
        if self.stopping:
            label, color = "Desligando…", "#9a6700"
        elif self.worker_ready:
            label, color = "Ligado", "#198754"
        elif self.process:
            label, color = "Aguardando autorização…", "#9a6700"
        else:
            label, color = "Desligado", "#b42318"
            self.status.set("Controle automático desligado.")
        self.power_state.set(label)
        self.power_label.configure(foreground=color)
        if known_unit():
            self.install_state.set("Versão anterior detectada · Desligar remove o serviço antigo")
            self.install_label.configure(foreground="#9a6700")
        else:
            self.install_state.set("Portátil · controle somente com a janela aberta")
            self.install_label.configure(foreground="#198754")
        self.on_button.configure(state="disabled" if self.process else "normal")
        self.off_button.configure(state="disabled" if self.stopping else "normal")

    def refresh(self):
        self.drain_events()
        if self.closing and self.process is None:
            return
        temp = temperature()
        self.temp.set(f"{temp/1000:.1f} °C" if temp is not None else "—")
        current, caps = [], []
        for p in policies():
            for name, values in (("scaling_cur_freq", current), ("scaling_max_freq", caps)):
                try:
                    values.append(read_int(p / name))
                except (OSError, ValueError):
                    pass
        self.current.set(f"{max(current)//1000} MHz" if current else "—")
        self.cap.set(f"{min(caps)//1000} MHz" if caps else "—")
        self.refresh_state()
        self.root.after(500, self.refresh)

def launch():
    global tk, ttk
    try:
        import tkinter as tk
        from tkinter import ttk
    except ImportError as exc:
        raise RuntimeError("Tkinter não encontrado. Execute: sudo apt install python3-tk pkexec") from exc
    root = tk.Tk()
    App(root)
    root.mainloop()

if __name__ == "__main__":
    try:
        if len(sys.argv) == 1:
            launch()
        else:
            entry()
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
        raise SystemExit(str(exc))
