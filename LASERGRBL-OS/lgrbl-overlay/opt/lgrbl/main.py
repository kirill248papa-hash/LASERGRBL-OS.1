#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
LASERGRBL OS v2.0 — рабочий стол и контроллер GRBL-станка.

ОС установлена на накопитель: настройки (порт Ардуино) и журнал
сохраняются между перезагрузками, ОЗУ свободна для больших файлов G-кода.
Работает без X11 — через SDL fbcon (видео прямо во фреймбуфер).
Мышь и клавиатура работают; консоль отладки: Ctrl+Alt+F2.
"""

import os
import glob
import time
import math
import random
import select
import termios
import threading

os.environ.setdefault("SDL_VIDEODRIVER", "fbcon")
os.environ.setdefault("SDL_FBDEV", "/dev/fb0")

import pygame

CONF_DIR = "/var/lib/lgrbl"
LOG_PATH = "/var/log/lgrbl.log"
PORT_FILE = os.path.join(CONF_DIR, "port.conf")
MEDIA_DIR = "/media/usb"
GCODE_EXT = (".nc", ".gcode", ".tap", ".cnc", ".txt")


# ----------------------------------------------------------------------------
# Служебное
# ----------------------------------------------------------------------------
def log(msg):
    """Журнал — на диске, переживает перезагрузку."""
    try:
        with open(LOG_PATH, "a") as f:
            f.write(time.strftime("[%Y-%m-%d %H:%M:%S] ") + msg + "\n")
    except OSError:
        pass


def saved_port():
    try:
        return open(PORT_FILE).read().strip()
    except OSError:
        return None


def save_port(dev):
    try:
        os.makedirs(CONF_DIR, exist_ok=True)
        with open(PORT_FILE, "w") as f:
            f.write(dev)
    except OSError:
        pass


def screen_size():
    try:
        with open("/sys/class/graphics/fb0/virtual_size") as f:
            w, h = f.read().strip().split(",")[:2]
            return int(w), int(h)
    except Exception:
        return 800, 600


def find_font():
    for d in ("/usr/share/fonts/dejavu", "/usr/share/fonts/ttf-dejavu",
              "/usr/share/fonts"):
        if not os.path.isdir(d):
            continue
        for f in sorted(os.listdir(d)):
            if f.endswith(".ttf") and "Bold" in f:
                return os.path.join(d, f)
        for f in sorted(os.listdir(d)):
            if f.endswith(".ttf"):
                return os.path.join(d, f)
    return None  # pygame возьмёт встроенный шрифт


def _set_serial(fd):
    a = termios.tcgetattr(fd)
    a[0] = 0                       # iflag: сырой режим
    a[1] = 0                       # oflag
    a[2] = termios.CS8 | termios.CLOCAL | termios.CREAD
    a[3] = 0                       # lflag: без эха и канонического режима
    a[4] = termios.B115200         # скорость GRBL по умолчанию
    a[5] = termios.B115200
    a[6] = 0
    a[7] = 0
    termios.tcsetattr(fd, termios.TCSANOW, a)
    termios.tcflush(fd, termios.TCIOFLUSH)


# ----------------------------------------------------------------------------
# Связь с GRBL
# ----------------------------------------------------------------------------
class Grbl:
    """Автопоиск Ардуино, поток команд, разбор статусов GRBL."""

    def __init__(self):
        self.port = None
        self.fd = None
        self.lock = threading.Lock()
        self.queue = []            # очередь команд на отправку
        self.state = "нет связи"
        self.pos = (0.0, 0.0, 0.0)
        self.error = None
        self.streaming = False
        self.hold = False
        self.progress = (0, 0)
        self._ack_event = False
        self._last_ack = ""
        threading.Thread(target=self._reader, daemon=True).start()

    # ---- автопоиск --------------------------------------------------------
    def list_ports(self):
        return sorted(set(glob.glob("/dev/ttyUSB[0-9]*") +
                          glob.glob("/dev/ttyACM[0-9]*")))

    def probe(self, dev):
        """Пингует порт: если там GRBL — отвечает 'Grbl ...'."""
        try:
            fd = os.open(dev, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        except OSError:
            return False
        try:
            _set_serial(fd)
            for _ in range(2):
                os.write(fd, b"\r\n\r\n")
            buf, t0 = b"", time.time()
            while time.time() - t0 < 2.0:
                r, _, _ = select.select([fd], [], [], 0.1)
                if r:
                    buf += os.read(fd, 256)
                    if b"Grbl" in buf:
                        break
        except OSError:
            pass
        finally:
            try:
                os.close(fd)
            except OSError:
                pass
        return b"Grbl" in buf

    def scan(self):
        """Ищет Ардуино; сохранённый порт пробует первым."""
        prefs, sp = [], saved_port()
        if sp:
            prefs.append(sp)
        for dev in prefs + [p for p in self.list_ports() if p not in prefs]:
            if self.probe(dev):
                return self.open_port(dev)
        return False

    def open_port(self, dev):
        try:
            self.fd = os.open(dev, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
            _set_serial(self.fd)
        except OSError:
            self.fd = None
            return False
        self.port = dev
        save_port(dev)                 # запоминаем на диске — до следующей загрузки
        os.write(self.fd, b"\r\n\r\n") # мягкий сброс GRBL (как в LaserGRBL)
        time.sleep(1.0)
        self.send("$G")                # запрос настроек — проверка связи
        log("GRBL найден на порту: " + dev)
        return True

    def close_port(self):
        if self.fd:
            try:
                os.close(self.fd)
            except OSError:
                pass
        self.fd = None
        self.port = None
        self.state = "нет связи"
        self.streaming = False

    def next_port(self):
        """Кнопка СМЕНИТЬ ПОРТ: перебираем остальные порты."""
        ports = self.list_ports()
        if len(ports) < 2:
            return False
        self.close_port()
        idx = ports.index(self.port) if self.port in ports else -1
        for dev in ports[idx + 1:] + ports[:idx + 1]:
            if self.probe(dev):
                return self.open_port(dev)
        return False

    # ---- чтение/запись ----------------------------------------------------
    def send_raw(self, data):
        if self.fd:
            try:
                os.write(self.fd, data)
            except OSError:
                self.close_port()

    def send(self, cmd):
        with self.lock:
            self.queue.append(cmd + "\n")

    def _reader(self):
        buf = b""
        while True:
            time.sleep(0.02)
            with self.lock:
                q, self.queue = self.queue, []
            for c in q:
                self.send_raw(c.encode())
            if not self.fd:
                continue
            r, _, _ = select.select([self.fd], [], [], 0.05)
            if not r:
                continue
            try:
                buf += os.read(self.fd, 1024)
            except OSError:
                self.close_port()
                buf = b""
                continue
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                self._parse(line.strip().decode(errors="ignore"))

    def _parse(self, line):
        if not line:
            return
        if line.startswith("<") and line.endswith(">"):
            parts = line[1:-1].split("|")
            self.state = parts[0].lower()
            for p in parts[1:]:
                if p.startswith("MPos:"):
                    try:
                        self.pos = tuple(float(v) for v in p[5:].split(","))
                    except ValueError:
                        pass
        elif line == "ok":
            with self.lock:
                self._last_ack, self._ack_event = "ok", True
        elif line.startswith("error"):
            with self.lock:
                self._last_ack, self._ack_event = line, True
        elif line.startswith("Grbl"):
            log("GRBL приветствие: " + line)
        elif line.startswith("[MSG"):
            log("GRBL сообщение: " + line)

    # ---- выполнение файла -------------------------------------------------
    def stream_file(self, path):
        def worker():
            try:
                with open(path, "r", errors="ignore") as f:
                    lines = [l.strip() for l in f
                             if l.strip() and not l.strip().startswith(("(", ";"))]
            except OSError as e:
                self.error = "Не открыть файл: %s" % e
                self.streaming = False
                return
            total = max(1, len(lines))
            for i, ln in enumerate(lines, 1):
                if not self.streaming:
                    break
                while self.hold and self.streaming:
                    time.sleep(0.2)
                self.progress = (i, total)
                with self.lock:
                    self._ack_event = False
                self.send(ln)
                got, t0 = None, time.time()
                while time.time() - t0 < 30 and self.streaming:
                    with self.lock:
                        if self._ack_event:
                            got = self._last_ack
                            break
                    time.sleep(0.05)
                if not self.streaming:
                    break
                if got and got.startswith("error"):
                    self.error = got + " (строка %d из %d)" % (i, total)
                    log("ОШИБКА GRBL: " + self.error)
                    self.streaming = False
                    self.send_raw(b"\x18")   # Ctrl-X: сброс GRBL
                    return
                if got is None:
                    self.error = "Нет ответа от GRBL (строка %d)" % i
                    self.streaming = False
                    return
            self.streaming = False
            log("Файл выполнен полностью: " + path)
        self.streaming = True
        self.hold = False
        self.error = None
        self.progress = (0, 0)
        log("Старт файла: " + path)
        threading.Thread(target=worker, daemon=True).start()

    def stop_stream(self):
        self.streaming = False
        self.send_raw(b"!")            # feed hold
        time.sleep(0.3)
        self.send_raw(b"\x85")         # отмена джога, если шёл
        log("СТОП нажат")

    # ---- движение ---------------------------------------------------------
    def jog(self, axis, step):
        feed = {1: 1000, 10: 2500, 50: 5000}.get(step, 1000)
        self.send("$J=G91 %s%.0f F%d" % (axis, step, feed))

    def home(self):
        self.send("$H")
        log("Возврат в ноль ($H)")


# ----------------------------------------------------------------------------
# Вступление: приветствие + лазер вырезает название
# ----------------------------------------------------------------------------
class Intro:
    DUR = 5.5   # приветствие 2.0 c + вырезание 3.5 c

    def __init__(self, scr, font_big):
        self.scr = scr
        self.text = "LASERGRBL OS"
        self.surf = font_big.render(self.text, True, (40, 255, 120))
        self.w, self.h = self.surf.get_size()
        self.rect = self.surf.get_rect(center=(scr.get_width() // 2,
                                               scr.get_height() // 2))
        self.t0 = time.time()
        self.sparks = []
        self.done = False

    def draw(self):
        sw, sh = self.scr.get_size()
        t = time.time() - self.t0
        self.scr.fill((0, 0, 0))
        cx, cy = sw // 2, sh // 2

        # --- фаза 1: приветствие ---
        if t < 2.0:
            f = min(1.0, t / 0.7)
            hello = pygame.font.Font(None, int(sh / 14)).render(
                "Добро пожаловать в LASERGRBL OS", True,
                (int(180 * f), int(220 * f), int(200 * f)))
            self.scr.blit(hello, hello.get_rect(center=(cx, cy)))
            return not (t > 2.0)

        # --- фаза 2: лазер вырезает название ---
        p = min(1.0, (t - 2.0) / 3.0)
        if p > 0:
            cut = pygame.Rect(self.rect.x, self.rect.y,
                              min(int(self.w * p) + 3, self.w), self.h)
            self.scr.blit(self.surf, self.rect, cut)

        bx = self.rect.x + int(self.w * p)
        by = self.rect.y + self.h // 2 + int(self.h * 0.3 * math.sin(t * 11))
        # луч (свечение)
        glow = pygame.Surface((14, self.h + 90), pygame.SRCALPHA)
        glow.fill((0, 255, 90, 55))
        self.scr.blit(glow, (bx - 7, self.rect.y - 45))
        # тонкий луч и горячая точка
        pygame.draw.line(self.scr, (0, 255, 80),
                         (bx, self.rect.y - 40), (bx, self.rect.y + self.h + 40), 2)
        pygame.draw.circle(self.scr, (220, 255, 220), (bx, by), 5)
        pygame.draw.circle(self.scr, (255, 255, 255), (bx, by), 2)

        # искры у точки реза
        if p < 1.0 and random.random() < 0.7:
            for _ in range(2):
                a = random.uniform(0, 2 * math.pi)
                v = random.uniform(1.5, 5.0)
                self.sparks.append([bx, by, math.cos(a) * v,
                                    math.sin(a) * v - 1.5, 1.0])
        for s in self.sparks:
            s[0] += s[2]; s[1] += s[3]; s[3] += 0.25; s[4] -= 0.04
        self.sparks = [s for s in self.sparks if s[4] > 0]
        for s in self.sparks:
            c = (255, int(180 + 70 * s[4]), 80)
            self.scr.fill(c, (int(s[0]), int(s[1]), 3, 3))

        # подсказка
        hint = pygame.font.Font(None, int(sh / 26)).render(
            "нажмите любую клавишу, чтобы пропустить", True, (90, 110, 90))
        self.scr.blit(hint, hint.get_rect(midbottom=(cx, sh - 12)))

        # --- вспышка при завершении ---
        if p >= 1.0:
            a = min(255, int((t - 5.0) / 0.5 * 255))
            if a > 0:
                self.scr.fill((a, 255, a))
            if t > self.DUR:
                self.done = True
        return not self.done


# ----------------------------------------------------------------------------
# Кнопка
# ----------------------------------------------------------------------------
class Button:
    def __init__(self, rect, label, action, color=(40, 90, 60), enabled=True):
        self.rect = pygame.Rect(rect)
        self.label = label
        self.action = action
        self.color = color
        self.enabled = enabled

    def draw(self, scr, font, mouse):
        col = self.color if self.enabled else (45, 45, 45)
        border = (120, 255, 160) if self.enabled else (90, 90, 90)
        pygame.draw.rect(scr, col, self.rect, border_radius=8)
        pygame.draw.rect(scr, border, self.rect, 2, border_radius=8)
        if self.enabled and self.rect.collidepoint(mouse):
            s = pygame.Surface(self.rect.size, pygame.SRCALPHA)
            s.fill((255, 255, 255, 35))
            scr.blit(s, self.rect)
        t = font.render(self.label, True, (235, 245, 235))
        scr.blit(t, t.get_rect(center=self.rect.center))


# ----------------------------------------------------------------------------
# Рабочий стол
# ----------------------------------------------------------------------------
class Desktop:
    def __init__(self, scr, fonts, grbl):
        self.scr, self.f, self.fs, self.grbl = scr, *fonts, grbl
        w, h = scr.get_size()
        m = int(w * 0.02)
        bh = int(h * 0.075)
        self.files, self.sel = [], None
        self.view_off, self.need_files = 0, True
        self.step = 10
        self.banner, self.banner_t = "", 0
        self.last_check = 0

        # правая колонка: управление
        ry = m
        self.b_scan = Button((w - int(w*0.24) - m, ry, int(w*0.24), bh),
                             "НАЙТИ АРДУИНО", self._scan)
        ry += bh + int(h*0.01)
        self.b_port = Button((w - int(w*0.24) - m, ry, int(w*0.24), bh),
                             "СМЕНИТЬ ПОРТ", self._next_port)
        ry += bh + int(h*0.01)
        self.b_start = Button((w - int(w*0.24) - m, ry, int(w*0.115), bh),
                              "СТАРТ", self._start, (25, 110, 45))
        self.b_stop = Button((w - int(w*0.115) - m, ry, int(w*0.115), bh),
                             "СТОП", self._stop, (130, 40, 40))
        ry += bh + int(h*0.01)
        self.b_home = Button((w - int(w*0.24) - m, ry, int(w*0.24), bh),
                             "В НОЛЬ ($H)", self._home, (60, 60, 110))

        # левая колонка: файлы с флешки
        self.b_files = Button((m, h - bh - m, int(w*0.4), bh),
                              "ОБНОВИТЬ СПИСОК ФАЙЛОВ", self._refresh)
        jy = h - 2 * bh - 2 * m
        bw = int(w * 0.4 / 5)
        self.b_jx = [Button((m + bw * i, jy, bw, bh), lbl,
                            (lambda a=ax: self._jog(ax, -1)) )
                     for i, (lbl, ax) in enumerate(
                         [("X-", "X"), ("Y-", "Y"), ("Z-", "Z"),
                          ("Z+", "Z"), ("Y+", "Y")])]
        self.b_jx[3] = Button(self.b_jx[3].rect, "Z+", self._jog_zp)
        self.b_jx[4] = Button(self.b_jx[4].rect, "Y+", self._jog_yp)
        self.b_jx[2] = Button(self.b_jx[2].rect, "Z-", self._jog_zm)
        self.b_jx[0] = Button(self.b_jx[0].rect, "X-", self._jog_xm)
        self.b_jx[1] = Button(self.b_jx[1].rect, "Y-", self._jog_ym)

        # шаги джога
        sy = jy - int(bh * 0.55) - m
        self.b_steps = [Button((m + bw * 3.4 + int(bw * i * 1.1), sy,
                                int(bw * 0.9), int(bh * 0.45)),
                               "%d мм" % s, (lambda a=s: self._set_step(a)),
                               (55, 75, 55)) for i, s in enumerate((1, 10, 50))]

    # --- действия кнопок ---
    def _scan(self):
        self.flash("Ищу Ардуино...")
        if not self.grbl.scan():
            self.flash("Ардуино не найдено. Проверьте USB-кабель.")

    def _next_port(self):
        if self.grbl.next_port():
            self.flash("Порт: " + self.grbl.port)
        else:
            self.flash("Других портов с GRBL нет")

    def _start(self):
        if not self.sel:
            self.flash("Сначала выберите файл на флешке")
            return
        if not self.grbl.fd:
            self.flash("Нет связи с Ардуино")
            return
        self.grbl.stream_file(self.sel[1])
        self.flash("Выполняю: " + self.sel[0])

    def _stop(self):
        self.grbl.stop_stream()
        self.flash("СТОП")

    def _home(self):
        self.grbl.home()

    def _jog_xm(self): self.grbl.jog("X", -self.step)
    def _jog_ym(self): self.grbl.jog("Y", -self.step)
    def _jog_zm(self): self.grbl.jog("Z", -self.step)
    def _jog_zp(self): self.grbl.jog("Z", self.step)
    def _jog_yp(self): self.grbl.jog("Y", self.step)
    def _set_step(self, s):
        self.step = s
        self.flash("Шаг джога: %d мм" % s)

    def _refresh(self):
        self.need_files = True

    def flash(self, msg):
        self.banner, self.banner_t = msg, time.time()

    # --- файлы ---
    def refresh_files(self):
        self.files, self.need_files = [], False
        try:
            for name in sorted(os.listdir(MEDIA_DIR)):
                if name.lower().endswith(GCODE_EXT):
                    self.files.append((name, os.path.join(MEDIA_DIR, name)))
        except OSError:
            pass
        if self.sel and self.sel[1] not in [p for _, p in self.files]:
            self.sel = None

    # --- события ---
    def handle(self, ev):
        if ev.type == pygame.MOUSEBUTTONDOWN and ev.button == 1:
            for b in [self.b_scan, self.b_port, self.b_start, self.b_stop,
                      self.b_home, self.b_files] + self.b_jx + self.b_steps:
                if b.enabled and b.rect.collidepoint(ev.pos):
                    b.action()
            # клик по списку файлов
            for i, (name, path) in enumerate(self.files):
                r = self.file_rect(i)
                if r.collidepoint(ev.pos):
                    self.sel = (name, path)
                    self.flash("Выбрано: " + name)
            return
        if ev.type == pygame.MOUSEBUTTONDOWN and ev.button in (4, 5):
            per = max(1, (self.scr.get_height() // 40) - 4)
            self.view_off = max(0, self.view_off + (per if ev.button == 5 else -per))

    def file_rect(self, i):
        h, w = self.scr.get_size()
        row = int(h * 0.055)
        return pygame.Rect((int(w * 0.02), int(h * 0.22) + (i - self.view_off) * row,
                            int(w * 0.4), row))

    # --- отрисовка ---
    def draw(self):
        scr = self.scr
        w, h = scr.get_size()
        g = self.grbl
        mouse = pygame.mouse.get_pos()
        scr.fill((12, 16, 20))
        pygame.draw.rect(scr, (22, 30, 38),
                         (0, 0, w, int(h * 0.09)))

        title = self.fs.render("LASERGRBL OS", True, (120, 255, 160))
        scr.blit(title, (int(w * 0.02), int(h * 0.018)))
        sub = self.f.render("станок на GRBL", True, (120, 150, 130))
        scr.blit(sub, (title.get_width() + int(w * 0.03), int(h * 0.035)))

        # статус связи
        if g.port:
            st = self.f.render("Порт: %s  |  GRBL: %s" % (g.port.split("/")[-1],
                                                          g.state),
                               True, (120, 255, 160))
        else:
            st = self.f.render("Ардуино не найдено — вставьте USB", True,
                               (240, 170, 80))
        scr.blit(st, (int(w * 0.02), int(h * 0.055)))

        # координаты
        xyz = "X%.2f  Y%.2f  Z%.2f" % g.pos
        scr.blit(self.fs.render(xyz, True, (200, 230, 210)),
                 (w - int(w * 0.30), int(h * 0.02)))

        # список файлов
        label = self.f.render("Файлы на флешке (/media/usb):", True,
                              (150, 200, 170))
        scr.blit(label, (int(w * 0.02), int(h * 0.17)))
        if self.need_files:
            self.refresh_files()
        if not self.files:
            msg = self.f.render("(пусто — вставьте флешку с G-кодом)",
                                True, (110, 130, 120))
            scr.blit(msg, (int(w * 0.02), int(h * 0.26)))
        for i, (name, path) in enumerate(self.files):
            r = self.file_rect(i)
            if r.top > h - int(h * 0.2) or r.top < int(h * 0.2):
                continue
            sel = self.sel and self.sel[1] == path
            pygame.draw.rect(scr, (30, 70, 50) if sel else (24, 32, 40), r,
                             border_radius=6)
            pygame.draw.rect(scr, (120, 255, 160) if sel else (50, 70, 60), r,
                             2 if sel else 1, border_radius=6)
            scr.blit(self.f.render(name, True, (220, 240, 225)),
                     (r.x + 10, r.y + 4))

        # панель джога
        lbl = self.f.render("Джог (шаг %d мм):" % self.step, True,
                            (150, 200, 170))
        scr.blit(lbl, (int(w * 0.02),
                       self.b_jx[0].rect.y - int(h * 0.05)))
        for b in self.b_jx + self.b_steps + \
                [self.b_scan, self.b_port, self.b_start, self.b_stop,
                 self.b_home, self.b_files]:
            b.draw(scr, self.f, mouse)

        # прогресс выполнения
        if g.streaming:
            i, total = g.progress
            bar = pygame.Rect(int(w * 0.45), self.b_stop.rect.y - int(h * 0.06),
                              int(w * 0.3), int(h * 0.03))
            pygame.draw.rect(scr, (30, 40, 45), bar, border_radius=4)
            if total:
                k = bar.copy(); k.width = int(bar.width * i / total)
                pygame.draw.rect(scr, (40, 220, 110), k, border_radius=4)
            t = self.f.render("строка %d из %d" % (i, total), True,
                              (200, 240, 210))
            scr.blit(t, (bar.x, bar.bottom + 4))

        # баннер-сообщение
        if self.banner and time.time() - self.banner_t < 3.5:
            err = bool(g.error)
            t = self.fs.render(self.banner, True,
                               (255, 120, 100) if err else (160, 240, 190))
            r = t.get_rect(center=(w // 2, h - int(h * 0.09)))
            bg = r.inflate(20, 12)
            pygame.draw.rect(scr, (25, 30, 35), bg, border_radius=8)
            pygame.draw.rect(scr, (200, 90, 80) if err else (70, 200, 130),
                             bg, 2, border_radius=8)
            scr.blit(t, r)


# ----------------------------------------------------------------------------
# Главный цикл
# ----------------------------------------------------------------------------
def main():
    log("=== Запуск LASERGRBL OS v2.0 (установлена на накопитель) ===")
    pygame.init()
    sw, sh = screen_size()
    scr = pygame.display.set_mode((sw, sh), pygame.FULLSCREEN)
    pygame.display.set_caption("LASERGRBL OS")
    pygame.mouse.set_visible(True)

    fpath = find_font()
    f  = pygame.font.Font(fpath, int(sh / 22))   # обычный
    fs = pygame.font.Font(fpath, int(sh / 14))   # крупный
    fb = pygame.font.Font(fpath, int(sh / 6))    # для анимации
    grbl = Grbl()

    # 1) приветствие
    t0, hello_done = time.time(), False
    while not hello_done:
        for ev in pygame.event.get():
            if ev.type in (pygame.QUIT, pygame.KEYDOWN, pygame.MOUSEBUTTONDOWN):
                hello_done = True
        if time.time() - t0 > 2.2:
            hello_done = True
        scr.fill((0, 0, 0))
        k = min(1.0, (time.time() - t0) / 0.7)
        t = fs.render("Добро пожаловать в LASERGRBL OS", True,
                      (int(180 * k), int(220 * k), int(200 * k)))
        scr.blit(t, t.get_rect(center=(sw // 2, sh // 2)))
        pygame.display.flip()

    # 2) лазер вырезает название
    intro = Intro(scr, fb)
    while not intro.done:
        for ev in pygame.event.get():
            if ev.type in (pygame.KEYDOWN, pygame.MOUSEBUTTONDOWN):
                intro.done = True
        intro.draw()
        pygame.display.flip()
        pygame.time.wait(16)

    # 3) рабочий стол: фоном ищем Ардуино
    desk = Desktop(scr, (f, fs), grbl)
    threading.Thread(target=lambda: grbl.scan(), daemon=True).start()
    clock = pygame.time.Clock()
    while True:
        # реакции на события udev (подключили Ардуино / вставили флешку)
        now = time.time()
        if now - desk.last_check > 1.5:
            desk.last_check = now
            if os.path.exists("/tmp/lgrbl-ports-changed"):
                os.remove("/tmp/lgrbl-ports-changed")
                if not grbl.fd:
                    threading.Thread(target=lambda: grbl.scan(), daemon=True).start()
            if os.path.exists("/tmp/lgrbl-usb-changed"):
                os.remove("/tmp/lgrbl-usb-changed")
                desk.need_files = True
        for ev in pygame.event.get():
            if ev.type == pygame.QUIT:
                return
            desk.handle(ev)
        desk.draw()
        pygame.display.flip()
        clock.tick(20)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log("ПАДЕНИЕ интерфейса: %r" % (e,))
        raise
