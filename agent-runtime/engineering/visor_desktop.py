"""Dedicated 1920x1040 VirtualBox display, Russian VISOR 2024 R2.3."""
import io
from pathlib import Path
import re
import subprocess
import sys
import time

from PIL import Image
from Xlib import X, XK, display
from Xlib.ext import xtest


class Desktop:
    def __init__(self):
        self.display = display.Display()
        self.root = self.display.screen().root
        windows = subprocess.check_output(["wmctrl", "-l"], text=True).splitlines()
        matches = [line.split()[0] for line in windows if line.endswith(" ВМ ЛИРА (windows-lira)")]
        if len(matches) != 1:
            raise RuntimeError("Требуется окно ВМ ЛИРА (windows-lira)")
        self.window = self.display.create_resource_object("window", int(matches[0], 16))
        size = self.window.get_geometry()
        if (size.width, size.height) != (1920, 1040):
            raise RuntimeError("Ожидается рабочий стол ВМ 1920×1040")

    def activate(self):
        subprocess.run(["wmctrl", "-ia", hex(self.window.id)], check=True)
        time.sleep(.25)
        self.focus()

    def focus(self):
        active = self.root.get_full_property(self.display.intern_atom("_NET_ACTIVE_WINDOW"), X.AnyPropertyType)
        if active is None or active.value[0] != self.window.id:
            raise RuntimeError("Выделенное окно ВМ должно оставаться активным")

    @staticmethod
    def px(value):
        return round(value * 1920 / 1050)

    def read(self, box, lines=False):
        self.focus()
        x, y, right, bottom = map(self.px, box)
        w, h = right - x, bottom - y
        raw = self.window.get_image(x, y, w, h, X.ZPixmap, 0xffffffff)
        im = Image.frombytes("RGB", (w, h), raw.data, "raw", "BGRX").resize((w*2, h*2))
        buf = io.BytesIO()
        im.save(buf, format="PNG")
        result = subprocess.run(["tesseract", "stdin", "stdout", "-l", "rus+eng", "--psm",
                                 "6" if lines else "7"], input=buf.getvalue(), capture_output=True,
                                timeout=8, check=True)
        return result.stdout.decode().strip()

    def expect(self, box, pattern, timeout=8, lines=False):
        end = time.monotonic() + timeout
        while True:
            value = self.read(box, lines)
            if re.search(pattern, value, re.I):
                return
            if time.monotonic() >= end:
                raise RuntimeError(f"ВИЗОР: ожидалось «{pattern}», прочитано «{value[:160]}»")
            time.sleep(.3)

    def click(self, x, y):
        self.focus()
        pos = self.root.translate_coords(self.window, self.px(x), self.px(y))
        xtest.fake_input(self.display, X.MotionNotify, x=pos.x, y=pos.y)
        for kind in (X.ButtonPress, X.ButtonRelease):
            xtest.fake_input(self.display, kind, 1)
        self.display.sync()
        time.sleep(.35)

    def key(self, name, ctrl=False, alt=False):
        self.focus()
        key = self.display.keysym_to_keycode(XK.string_to_keysym(name))
        modifier = self.display.keysym_to_keycode(XK.string_to_keysym("Alt_L" if alt else "Control_L"))
        if ctrl or alt:
            xtest.fake_input(self.display, X.KeyPress, modifier)
        for kind in (X.KeyPress, X.KeyRelease):
            xtest.fake_input(self.display, kind, key)
        if ctrl or alt:
            xtest.fake_input(self.display, X.KeyRelease, modifier)
        self.display.sync()

    def path(self, value):
        # Generated lowercase ASCII paths, English guest keyboard layout.
        if not re.fullmatch(r"[a-z0-9_.\\-]+", value):
            raise ValueError("Недопустимый путь обмена")
        self.key("a", ctrl=True)
        for char in value:
            self.key({"\\": "backslash", ".": "period", "-": "minus"}.get(char, char))
            time.sleep(.055)
        self.key("Return")


TITLE = (390, 0, 800, 12)


def calculate(folder):
    model = folder.name
    if not re.fullmatch(r"[2-9]{10}", model):
        raise ValueError("Некорректный идентификатор модели")
    ui = Desktop()
    ui.activate()
    ui.expect(TITLE, r"ЛИРА.САПР.*2024 R2.3", timeout=1)
    ui.click(58, 6)
    ui.expect((418, 149, 478, 164), "Открыть")
    ui.click(545, 269)
    share = rf"\\vboxsvr\exchange\crm-engineering\{model}"
    ui.path(share + "\\" + model + ".lir")
    ui.expect(TITLE, model, timeout=25)
    # Check the model title again before starting the calculation.
    ui.click(262, 20)
    ui.expect((1, 48, 42, 66), "Выполнить|расч[её]т", lines=True)
    ui.click(20, 39)
    # The model title can return while the solver still ignores ribbon clicks.
    deadline = time.monotonic() + 160
    while time.monotonic() < deadline:
        if model in ui.read(TITLE):
            ui.click(297, 20)
            if "докумен" in ui.read((749, 47, 788, 67), lines=True).lower():
                break
        time.sleep(1)
    else:
        raise RuntimeError("ВИЗОР не открыл вкладку анализа после расчёта")
    ui.click(770, 59)
    ui.expect((759, 67, 910, 88), "Стандартн", lines=True)
    ui.click(810, 76)
    ui.expect((0, 78, 70, 95), "Таблиц")
    ui.click(84, 106)
    ui.expect((16, 157, 160, 185), "Перемещ", lines=True)
    ui.click(56, 171)
    ui.expect((195, 255, 369, 271), "Все загружения")
    ui.click(238, 383)
    ui.expect((1, 0, 330, 12), model + ".*Перемещ", timeout=25)
    ui.click(82, 23)
    ui.expect((340, 125, 722, 380), "Имя файла", lines=True)
    ui.click(531, 361)
    ui.path(share + r"\displacements.xlsx")
    output = folder / "displacements.xlsx"
    for _ in range(100):
        if output.is_file() and output.stat().st_size:
            break
        time.sleep(.2)
    else:
        raise RuntimeError("ВИЗОР не создал XLSX для этого задания")
    # The guest offers to open the spreadsheet when there is no associated application.
    time.sleep(.8)
    if "открыть" in ui.read((424, 149, 611, 179), lines=True).lower():
        ui.key("Escape")
        time.sleep(.3)
    ui.expect((1, 0, 330, 12), model + ".*Перемещ")
    # Windows may reopen the exported sheet in a second viewer.
    for _ in range(3):
        if not re.search(model + ".*Перемещ", ui.read((1, 0, 330, 12)), re.I):
            break
        ui.key("F4", alt=True)
        time.sleep(.8)
    if model in ui.read(TITLE) and not re.search("Таблиц", ui.read((0, 78, 70, 95)), re.I):
        return
    ui.expect((0, 78, 70, 95), "Таблиц")
    ui.click(259, 383)
    ui.expect(TITLE, model)


if __name__ == "__main__":
    try:
        calculate(Path(sys.argv[1]))
    except Exception as exc:
        sys.exit(str(exc))
