"""Platform-independent layout, palette and interaction geometry."""
from __future__ import annotations

from dataclasses import dataclass

from . import __version__
from .ui_graphics import Box

PAGES = {"service": "服务", "updates": "环境与更新", "logs": "运行日志", "settings": "设置"}
TOP = 48


def _blend_rgb(
    start: tuple[int, int, int],
    end: tuple[int, int, int],
    ratio: float,
) -> tuple[int, int, int]:
    amount = min(1.0, max(0.0, float(ratio)))
    return tuple(
        round(source + ((target - source) * amount))
        for source, target in zip(start, end, strict=True)
    )


def _switch_color(start, end, t):
    red, green, blue = _blend_rgb(start.to_bytes(3, "big"), end.to_bytes(3, "big"), t)
    return red << 16 | green << 8 | blue


@dataclass(frozen=True, slots=True)
class Palette:
    dark: bool
    ink: int
    text: int
    muted: int
    weak: int
    primary: int
    inverse: int
    blue: int
    green: int
    amber: int
    red: int
    base: int
    card: int
    lower: int
    field: int
    line: int
    edge: int
    knob: int


LIGHT = Palette(False, 0x0F172A, 0x1E293B, 0x475569, 0x617086, 0x18181B,
                0xFAFAF9, 0x2563EB, 0x059669, 0xB45309, 0xDC2626, 0xF7F9FD,
                0xFFFFFF, 0xF6F9FF, 0xFFFFFF, 0x203856, 0xFFFFFF, 0x94A3B8)
DARK = Palette(True, 0xF8FAFC, 0xF1F5FC, 0xD0DDED, 0xA6B7CE, 0xF8FAFC,
               0x0F172A, 0x7DD3FC, 0x4ADE80, 0xFCD34D, 0xFCA5A5, 0x212630,
               0x303A4D, 0x202937, 0x161E2B, 0xFFFFFF, 0xDEE8FF, 0x60728D)


@dataclass(slots=True)
class State:
    page: str = "service"
    dark: bool = False
    maximized: bool = False
    running: bool = False
    known: bool = False
    busy: bool = False
    uncertain: bool = False
    can_stop_owned: bool = False
    operation: str = ""
    shared: bool = False
    status: str = ""
    detail: str = ""
    level: str = "info"
    error: str = ""
    versions: tuple = ("", "", "", "")
    summary: str = ""
    custom: bool = False
    auto_update: bool = True
    validation: str = ""
    invalid_host: bool = False
    invalid_port: bool = False
    active_url: str = ""
    target_url: str = ""
    can_check: bool = False
    can_recheck: bool = False
    recent: tuple = ()
    log: str = "launcher"
    has_log: bool = False
    following: bool = True
    unread: tuple = (0, 0)
    clipped: bool = False
    scroll: int = 0
    modal: str = ""
    modal_title: str = ""
    hover: str | None = None
    pressed: str | None = None
    focus: str | None = None
    toast: str = ""
    animation: tuple = ("", 1.0)

    @property
    def update_block(self):
        if self.busy:
            return "当前操作结束后可更新"
        if self.uncertain or not self.known:
            return "请先核对服务状态"
        if self.running:
            return "断开并停止外部服务后可更新" if self.shared else "停止服务后可更新"
        if not self.can_check:
            return "当前环境不支持手动更新"
        return ""

    @property
    def changed(self):
        return self.running and bool(self.active_url) and self.active_url.rstrip("/") != self.target_url.rstrip("/")

    @property
    def owned_unready(self):
        return self.uncertain and self.can_stop_owned and not self.shared

    @property
    def service_label(self):
        if self.uncertain:
            return "未就绪" if self.owned_unready else "待核对"
        if self.busy:
            return "处理中"
        if self.running:
            return "已复用" if self.shared else "运行中"
        if not self.known:
            return "待确认"
        if self.error or self.level == "error":
            return "异常"
        return "已停止"

    @property
    def primary(self):
        if self.busy:
            return "wait", self.operation or "处理中", "clock"
        if self.uncertain:
            return "verify", "重新核对", "refresh"
        if self.running:
            return ("web", "打开网页", "web") if self.active_url else ("wait", "核对地址", "clock")
        if not self.known:
            return "wait", "等待核对", "clock"
        if self.validation:
            return "fix", "修正地址", "edit"
        return "service", "启动服务", "play"


def resize_hit(x, y, w, h, maximized=False):
    """WM_NCHITTEST constants. Keep the small top-right corner clear of Close."""
    if maximized:
        return 0
    if x < 20 and y < 20:
        return 13
    if x >= w - 8 and y < 8:
        return 14
    if x < 20 and y >= h - 20:
        return 16
    if x >= w - 20 and y >= h - 20:
        return 17
    if y < 5:
        return 12
    if y >= h - 6:
        return 15
    if x < 6:
        return 10
    if x >= w - 6:
        return 11
    return 0


class Layout:
    """Draw commands, tab order, child windows and hit bounds share one layout."""
    def __init__(self, w, h, state):
        self.w, self.h, self.s = w, h, state
        self.p = DARK if state.dark else LIGHT
        self.side = 216 if w >= 900 else 182 if w >= 760 else 60
        area = w - self.side
        self.width = min(920 if state.page == "logs" else 880, area - (56 if w >= 900 else 32))
        self.x = self.side + (area-self.width)//2
        self.viewport = Box(self.side, TOP, area, h-TOP-92)
        self.compact = self.viewport.h < 602
        self.ops, self.hits, self.tabs, self.controls = [], {}, [], {}
        self.body_hits = set()
        self.disabled = {}
        self.body = False
        self.thumb = None
        self._frame()
        self._body()
        self._dock()
        if state.modal:
            self._dialog()
        elif state.toast:
            self._toast(state.toast)
        if not state.maximized:
            self.panel(Box(0, 0, w, h), 24, edge=self.p.edge, opacity=65 if state.dark else 200)

    def draw(self, canvas):
        for method, args, options in self.ops:
            if method == "_body":
                with canvas.clip(self.viewport):
                    for name, params, opts in args:
                        getattr(canvas, name)(*params, **opts)
            else:
                getattr(canvas, method)(*args, **options)

    def hit(self, x, y):
        for name in reversed(self.hits):
            if name in self.body_hits and not self.viewport.contains(x, y):
                continue
            if self.hits[name].contains(x, y):
                return name
        return None

    def _record(name):
        def record(self, *args, **kwargs):
            self.ops.append((name, args, kwargs))
        return record

    panel = _record("panel")
    text = _record("text")
    icon = _record("icon")
    line = _record("line")
    dot = _record("dot")
    brand = _record("brand")

    @property
    def tone(self):
        s, p = self.s, self.p
        if s.uncertain:
            return p.amber
        if s.busy:
            return p.blue
        if s.running:
            return p.green
        if s.error or s.level == "error":
            return p.red
        return p.weak

    @property
    def status_color(self):
        if self.s.uncertain or self.s.level == "warning":
            return self.p.amber
        if self.s.error or self.s.level == "error":
            return self.p.red
        return self.tone

    def action(self, name, box, disable=""):
        self.hits[name] = box
        if self.body:
            self.body_hits.add(name)
        if disable:
            self.disabled[name] = disable
        else:
            self.tabs.append(name)
        return not disable and (name == self.s.hover or name == self.s.focus)

    def ring(self, name, box, radius):
        if name == self.s.focus:
            self.panel(box.inset(-2), radius + 2, edge=self.p.blue, border=2)

    def card(self, box, radius=26, *, solid=False):
        p = self.p
        for offset, spread, alpha in ((5, 3, 5), (2, 1, 9), (1, 0, 12)):
            shadow = box.inset(-spread)
            self.panel(shadow._replace(y=shadow.y+offset), radius+spread,
                       0x020612 if p.dark else 0x304768, alpha*(2 if p.dark else 1))
        self.panel(box, radius, p.base if solid else p.card, 255 if solid else 188,
                   p.edge, 38 if p.dark else 236,
                   bottom=None if solid else p.lower)

    def button(self, name, box, title, icon="", *, main=False, disable="", danger=False,
               plain=False, chosen=False):
        p, s = self.p, self.s
        hot = self.action(name, box, disable)
        pressed = s.pressed == name
        radius = box.h / 2
        fg = p.ink
        if disable:
            fg = p.weak
            self.panel(box, radius, p.line, 18, p.line, 20)
        elif main:
            fg = 0xFFFFFF if danger else p.inverse
            self.panel(box._replace(y=box.y+2), radius, 0, 26)
            self.panel(box, radius, 0xB42320 if danger else p.primary)
            if hot or pressed:
                self.panel(box, radius, fg, 44 if pressed else 22)
        elif chosen or hot or pressed:
            self.panel(box, radius, p.field if chosen else p.line,
                       255 if chosen else 26 if pressed else 17, p.line, 30)
        elif not plain:
            self.panel(box, radius, p.card, 165, p.line, 32)
        if title and icon:
            shift = max(8, (box.w - 23 - len(title)*13) // 2)
            self.icon(Box(box.x+shift, box.y, 17, box.h), icon, fg, 14)
            self.text(Box(box.x+shift+23, box.y, box.w-shift-25, box.h),
                      title, fg, 13, main or chosen)
        elif title:
            self.text(box.inset(5, 0), title, fg, 13, chosen or main, 1)
        elif icon:
            self.icon(box, icon, fg, 16)
        self.ring(name, box, radius)

    def toggle(self, name, x, y, value):
        p = self.p
        box = Box(x, y, 86, 34)
        hot = self.action(name, box)
        self.text(Box(x, y, 33, 34), "开启" if value else "关闭", p.muted, 12)
        track = Box(x+42, y+5, 44, 24)
        fraction = self.s.animation[1] if self.s.animation[0] == name else 1
        t = fraction if value else 1 - fraction
        self.panel(track, 12, _switch_color(p.knob, p.blue, t))
        if hot:
            self.panel(track, 12, p.ink, 30)
        self.dot(x+54+20*t, y+18, 18, 0, 30)
        self.dot(x+54+20*t, y+17, 19 if self.s.pressed == name else 18,
                 0x102235 if value and p.dark else 0xFFFFFF)
        self.ring(name, track, 12)

    def _frame(self):
        p, s, side, h = self.p, self.s, self.side, self.h
        self.panel(Box(0, 0, self.w, TOP), 0, p.lower, 80)
        self.panel(Box(0, TOP, side, h-TOP), 0, p.card, 70 if p.dark else 73)
        self.line(0, TOP-1, self.w, 0, p.line, 24)
        self.line(side-1, TOP, 0, h-TOP, p.line, 22)
        self.brand(Box(16, 8, 32, 32))
        self.text(Box(57, 0, 65, TOP), "PiWeb", p.ink, 17, True)
        self.text(Box(122, 1, 95, TOP), "v"+__version__, p.weak, 12)
        self.button("theme", Box(self.w-194, 8, 34, 32), "", "light" if p.dark else "dark")
        self.line(self.w-147, 15, 0, 18, p.line, 36)
        for i, key in enumerate(("minimize", "maximize", "close")):
            box = Box(self.w - (3-i)*46, 0, 46, TOP)
            color = p.ink
            if self.action(key, box):
                if i == 2:
                    self.panel(box, 0, 0xA32419 if s.pressed == key else 0xC42B1C)
                    color = 0xFFFFFF
                else:
                    self.panel(box, 0, p.line, 36 if s.pressed == key else 21)
            self.icon(box, "restore" if i == 1 and s.maximized else key, color, 12)
            self.ring(key, box.inset(6), 7)
        for i, (key, title) in enumerate(PAGES.items()):
            box = Box(12, TOP+20+i*49, side-24, 42)
            name = "page_"+key
            hot, on = self.action(name, box), s.page == key
            if on:
                self.panel(box._replace(y=box.y+1), 15, 0x0B244C, 16)
                self.panel(box, 15, 0x384961 if p.dark else 0xFFFFFF, 210, p.edge,
                           36 if p.dark else 225)
            elif hot:
                self.panel(box, 15, p.line, 25 if name == s.pressed else 14)
            accent = p.blue if on else p.muted
            self.icon(Box(21, box.y, 20, 42), key, accent, 17)
            if side > 70:
                self.text(Box(53, box.y, side-85, 42), title, p.ink if on else p.text, 14, on)
                if hot and side >= 210:
                    if key == "logs" and sum(s.unread):
                        self.text(Box(115, box.y+1, side-139, 21), f"Ctrl+{i+1}", p.muted, 11, False, 2)
                        self.text(Box(115, box.y+19, side-139, 21), f"{sum(s.unread)} 行未读", p.blue, 11, False, 2)
                    else:
                        self.text(Box(side-72, box.y, 46, 42), f"Ctrl+{i+1}", p.weak, 11, False, 2)
                elif key == "service":
                    self.dot(side-31, box.y+21, 8, self.tone)
                elif key == "logs" and sum(s.unread):
                    label = str(sum(s.unread)) if sum(s.unread) < 100 else "99+"
                    badge = Box(side-57, box.y+10, 35, 22)
                    self.panel(badge, 11, p.blue, 26)
                    self.text(badge, label, p.blue, 12, True, 1)
            self.ring(name, box, 15)
        if side > 70 and h >= 434:
            box = Box(14, h-138, side-28, 118)
            hot = self.action("environment", box)
            self.panel(box, 22, p.card, 168 if hot else 123, p.edge, 54 if p.dark else 200)
            self.icon(Box(29, box.y+13, 19, 23), "device", p.muted, 16)
            self.text(Box(55, box.y+13, side-105, 23), "运行环境", p.ink, 13, True)
            self.icon(Box(side-48, box.y+13, 21, 23), "chevron", p.muted, 11)
            for i, title in enumerate(("Node.js", "Git")):
                y = box.y+47+28*i
                self.text(Box(29, y, 55, 24), title, p.muted, 13)
                self.text(Box(85, y, side-113, 24), s.versions[i] or "未检测", p.text, 12, False, 2)
            self.ring("environment", box, 22)

    def _body(self):
        from . import ui_pages

        s, p = self.s, self.p
        height = ui_pages.content_height(self)
        self.max_scroll = max(0, height - self.viewport.h)
        self.scroll = min(self.max_scroll, max(0, s.scroll))
        before, self.ops = self.ops, []
        self.body = True
        y = TOP + (11 if self.compact else 18) - self.scroll
        self.text(Box(self.x+3, y, self.width-180, 32), PAGES[s.page], p.ink, 21, True)
        ui_pages.PAINTERS[s.page](self, self.x, y+(43 if self.compact else 50), self.width)
        self.body = False
        before.append(("_body", self.ops, {}))
        self.ops = before
        if self.max_scroll:
            travel = self.viewport.h - 12
            length = max(30, int(travel * self.viewport.h / height))
            self.travel = travel-length
            top = TOP+6+round(self.travel*self.scroll/self.max_scroll)
            self.thumb = Box(self.w-11, top, 5, length)
            self.panel(self.thumb, 3, p.muted, 110)
            self.hits["scroll"] = self.thumb.inset(-4, 0)

    def _dock(self):
        x, y, w, p, s = self.x, self.h-88, self.width, self.p, self.s
        self.card(Box(x, y, w, 72), 26, solid=True)
        name, label, icon = s.primary
        secondary = s.owned_unready or (s.running and not s.uncertain)
        right = x+w-18-134-(120 if secondary else 0)
        tone = self.status_color
        title = s.status or "正在核对服务状态"
        detail = s.error or s.detail
        if s.owned_unready:
            title = "本机服务进程仍在运行"
            detail = s.error or "服务未就绪，可重新核对或停止服务"
        elif s.uncertain:
            title = "服务状态待确认"
            detail = s.error or "核对当前服务状态后再操作"
        elif not s.busy and s.validation and not s.running:
            title, detail, tone = "地址需要修正", s.validation, p.amber
        elif s.shared and not s.busy and not s.error and s.level not in ("error", "warning"):
            title, detail = "已连接外部服务", "断开连接不会停止外部进程"
        elif s.running and not s.busy and s.level == "success" and not s.error:
            title, detail = "服务已就绪", s.summary if s.page == "service" else s.active_url
        info = Box(x+13, y+9, right-x-24, 54)
        hot = self.action("details", info)
        if hot:
            self.panel(info, 17, p.line, 12)
        self.dot(x+31, y+36, 18, tone, 30)
        self.dot(x+31, y+36, 8, tone)
        show_label = info.w > 270 or hot
        available = right-x-(154 if show_label else 92)
        self.text(Box(x+50, y+(12 if detail else 24), available, 24), title, p.ink, 14, True)
        self.text(Box(x+50, y+37, available, 22), detail, p.muted, 12)
        color = p.blue if hot else p.muted
        self.icon(Box(right-(102 if show_label else 40), y+19, 20, 34), "info", color, 14)
        if show_label:
            self.text(Box(right-77, y+19, 61, 34), "状态详情", color, 12)
        self.ring("details", info, 17)
        if secondary:
            self.button("stop_owned" if s.owned_unready else "service", Box(right, y+16, 110, 40),
                        "断开连接" if s.shared else "停止服务",
                        "disconnect" if s.shared else "stop", disable="正在操作" if s.busy else "")
        disabled = "等待操作完成" if name == "wait" else ""
        if name == "verify" and not s.can_recheck:
            disabled = "当前版本不支持核对，请查看运行日志"
        self.button(name, Box(x+w-152, y+15, 134, 42), label, icon, main=True, disable=disabled)

    def _dialog(self):
        s, p = self.s, self.p
        self.hits.clear()
        self.body_hits.clear()
        self.tabs.clear()
        self.controls.clear()
        self.panel(Box(0, 0, self.w, self.h), 0, 0x020815, 145 if p.dark else 90)
        w = min(self.w-48, 566 if s.modal == "detail" else 456)
        h = min(self.h-42, 382 if s.modal == "detail" else 224)
        x, y = (self.w-w)//2, (self.h-h)//2
        self.card(Box(x, y, w, h), 26, solid=True)
        if s.modal == "detail":
            self.text(Box(x+26, y+20, w-52, 32), s.modal_title, p.ink, 18, True)
            self.panel(Box(x+22, y+64, w-44, h-145), 15, p.field, 255, p.line, 29)
            self.controls["detail"] = Box(x+36, y+78, w-72, h-173)
            self.action("detail", self.controls["detail"])
            self.button("copy_detail", Box(x+24, y+h-62, 112, 38), "复制详情", "copy")
            self.button("cancel", Box(x+w-124, y+h-62, 100, 38), "知道了", main=True)
            if s.toast:
                self.text(Box(x+145, y+h-62, w-282, 38), s.toast, p.muted)
            return
        update = s.modal == "update"
        if update:
            title, ok = "检查并更新组件？", "检查并更新"
            lines = ("将联网核对 Pi 与 Pi Web，安装可用的组件更新。", "不会更新启动器，也不会启动服务或打开网页。")
        elif s.shared:
            title, ok = "断开连接并退出？", "断开并退出"
            lines = ("PiWeb 正在复用外部服务。", "退出启动器后，外部服务会继续运行。")
        elif s.owned_unready:
            title, ok = "停止服务并退出？", "停止并退出"
            lines = ("本机进程仍在运行，但服务尚未就绪。", "退出将停止启动器管理的 Pi Web 进程。")
        elif s.uncertain:
            title, ok = "服务状态待确认，仍要退出？", "确认退出"
            lines = ("目前还不能确认服务是否已启动。", "建议取消并重新核对，退出不会停止外部服务。")
        elif s.busy and not s.running:
            title, ok = "中断当前操作并退出？", "确认退出"
            lines = ("启动器仍在处理任务。", "再次打开时会重新检查环境与服务状态。")
        elif not s.running:
            title, ok = "退出 PiWeb 启动器？", "确认退出"
            lines = ("当前服务已停止。", "如需重新启动服务，请先取消退出。")
        else:
            title, ok = "停止服务并退出？", "停止并退出"
            lines = ("退出将停止由启动器管理的 Pi Web 服务。", "网页连接会中断，请先保存正在进行的工作。")
        self.icon(Box(x+25, y+24, 25, 32), "updates" if update else "warning",
                  p.blue if update else p.amber, 21)
        self.text(Box(x+61, y+24, w-83, 32), title, p.ink, 18, True)
        for i, line in enumerate(lines):
            self.text(Box(x+28, y+71+i*26, w-55, 24), line, p.text, 14)
        self.button("cancel", Box(x+w-244, y+h-64, 92, 40), "取消")
        self.button("confirm", Box(x+w-142, y+h-64, 118, 40), ok, main=True,
                    danger=not update and not s.shared, disable=s.update_block if update else "")

    def _toast(self, message):
        box = Box(self.x+(self.width-290)//2, self.h-145, 290, 40)
        self.panel(box, 20, self.p.primary)
        self.text(box.inset(12, 0), message, self.p.inverse, 13, False, 1)
