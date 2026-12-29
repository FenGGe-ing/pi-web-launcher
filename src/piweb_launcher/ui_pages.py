"""Page content for the native PiWeb workbench. All dimensions are in DIPs."""
from __future__ import annotations

from .models import PI_AGENT_PACKAGE, PIWEB_PACKAGE
from .ui_graphics import Box


def content_height(view):
    # Includes page heading and a small gutter above the floating dock.
    if view.compact:
        return {"service": 497, "updates": 494, "logs": max(380, view.viewport.h),
                "settings": 477}[view.s.page]
    return {"service": 598, "updates": 602, "logs": max(398, view.viewport.h),
            "settings": 566}[view.s.page]


def heading(v, x, y, w, icon, label):
    v.icon(Box(x, y, 19, 24), icon, v.p.muted, 16)
    v.text(Box(x+29, y, w-29, 24), label, v.p.ink, 15, True)


def badge(v, x, y, text, color):
    box = Box(x, y, 86, 28)
    v.panel(box, 14, color, 23, color, 55)
    v.dot(x+17, y+14, 7, color)
    v.text(Box(x+26, y, 54, 28), text, color, 12, True, 1)


def service(v, x, y, w):
    s, p = v.s, v.p
    first, second, third, gap = (160, 95, 148, 12) if v.compact else (192, 114, 174, 16)
    head, field, field_h, foot = (12, 49, 54, 114) if v.compact else (20, 62, 62, 139)
    v.card(Box(x, y, w, first))
    title = "服务地址" if s.uncertain else "当前访问地址" if s.running else "启动地址"
    heading(v, x+24, y+head, w-160, "service", title)
    badge(v, x+w-110, y+head-2, s.service_label, v.tone)
    url = s.active_url if s.running else s.target_url
    if s.uncertain:
        url = s.active_url
    v.panel(Box(x+22, y+field, w-44, field_h), 18, p.field, 224, p.line, 26)
    v.icon(Box(x+38, y+field, 24, field_h), "link", p.muted, 18)
    box = Box(x+70, y+field+4, w-218, field_h-8)
    if v.action("address", box):
        v.panel(box, 11, p.line, 12)
    placeholder = "等待核对地址" if s.uncertain or s.running else "请先修正启动地址"
    v.text(box.inset(6, 0), url or placeholder, p.ink if url else p.amber, 21, True)
    v.ring("address", box, 12)
    v.button("copy_url", Box(x+w-142, y+field+field_h//2-18, 106, 36), "复制地址", "copy",
             disable="" if url else "当前没有可复制的地址")
    if s.uncertain:
        note = "核对只查询服务状态，不会重复启动。"
    elif s.changed:
        note = "下次启动地址  " + (s.target_url or "请先在设置中修正")
    elif s.running:
        note = "由外部进程管理，断开连接后服务会继续运行。" if s.shared else "由 PiWeb 启动器管理，退出时将停止服务。"
    else:
        note = "使用自定义主机和端口" if s.custom else "使用默认主机和端口"
    v.text(Box(x+26, y+foot, w-159, 32), note, p.amber if s.changed else p.muted, 13)
    v.button("configure", Box(x+w-119, y+foot, 98, 32), "修改地址", "edit", plain=True)

    y += first + gap
    v.card(Box(x, y, w, second))
    heading(v, x+24, y+16, w-165, "package", "组件版本")
    v.button("components", Box(x+w-134, y+12, 114, 32), "环境与更新", "updates", plain=True)
    for i, label in enumerate(("Pi", "Pi Web")):
        left = x+24+(w-32)*i//2
        row = y+(46 if v.compact else 57)
        if i:
            v.line(left-10, row+2, 0, 31, p.line, 31)
        v.text(Box(left+10, row, 65, 34), label, p.text, 15, True)
        ver = s.versions[2+i]
        v.text(Box(left+87, row, (w-40)//2-111, 34), ver or "未检测", p.muted, 15)

    y += second + gap
    v.card(Box(x, y, w, third))
    heading(v, x+24, y+16, w-154, "clock", "最近活动")
    v.button("history", Box(x+w-124, y+12, 104, 32), "运行日志", "logs", plain=True)
    if not s.recent:
        v.text(Box(x+26, y+78, w-52, 30), "本次启动还没有记录", p.muted, 13)
    for i, (stamp, event) in enumerate(s.recent):
        top = y+(45+i*29 if v.compact else 55+i*34)
        if i+1 < len(s.recent):
            v.line(x+32, top+20, 0, 20 if v.compact else 25, p.line, 44)
        v.dot(x+32, top+16, 7, p.blue if not i else p.knob)
        v.text(Box(x+52, top, 78, 32), stamp, p.weak, 13, face="Consolas")
        v.text(Box(x+136, top, w-162, 32), event, p.text, 14)


def updates(v, x, y, w):
    p, s = v.p, v.s
    first, second, gap, row = (228, 184, 12, 40) if v.compact else (288, 212, 16, 54)
    v.card(Box(x, y, w, first))
    heading(v, x+24, y+17, w-152, "device", "本机环境")
    v.button("versions", Box(x+w-113, y+14, 94, 32), "查看详情", "info", plain=True)
    items = (("Node.js", "JavaScript 运行时"), ("Git", "版本控制工具"),
             ("Pi", PI_AGENT_PACKAGE.name), ("Pi Web", PIWEB_PACKAGE.name))
    for i, (name, desc) in enumerate(items):
        top = y+(53 if v.compact else 58)+i*row
        v.line(x+24, top, w-48, 0, p.line, 23)
        ver = s.versions[i]
        v.text(Box(x+27, top, 80, row), name, p.ink, 14, True)
        v.text(Box(x+116, top, w-324, row), desc, p.muted, 13)
        v.text(Box(x+w-203, top, 153, row), ver or "未检测", p.text if ver else p.weak, 14, False, 2)
        v.icon(Box(x+w-42, top, 20, row), "check" if ver else "info",
               p.green if ver else p.weak, 15)
    y += first+gap
    v.card(Box(x, y, w, second))
    heading(v, x+24, y+(13 if v.compact else 18), w-150, "updates", "组件更新")
    y -= 8 if v.compact else 0
    v.toggle("auto_update", x+w-111, y+55, s.auto_update)
    v.text(Box(x+25, y+50, w-157, 26), "启动时自动更新", p.text, 14, True)
    v.text(Box(x+25, y+78, w-157, 23), "仅更新 Pi 和 Pi Web。检查结果缓存 6 小时。", p.muted, 12)
    v.line(x+24, y+(109 if v.compact else 119), w-48, 0, p.line, 24)
    y -= 20 if v.compact else 0
    box = Box(x+18, y+133, w-190, 62)
    if v.action("summary", box):
        v.panel(box, 14, p.line, 14)
    v.text(Box(x+26, y+136, w-213, 26), s.summary or "尚无检查结果", p.text, 13, True)
    v.text(Box(x+26, y+164, w-213, 23), s.update_block or "确认后将安装可用更新，不会启动服务。", p.muted, 12)
    v.ring("summary", box, 14)
    v.button("update", Box(x+w-158, y+145, 134, 38), "检查并更新", "refresh", disable=s.update_block)


def logs(v, x, y, w):
    s, p = v.s, v.p
    h = content_height(v)-(70 if v.compact else 84)
    v.card(Box(x, y, w, h))
    for i, (name, title) in enumerate((("launcher", "启动器"), ("backend", "后端"))):
        count = s.unread[i]
        suffix = ("  " + (str(count) if count <= 99 else "99+")) if count else ""
        v.button("log_"+name, Box(x+20+i*107, y+16, 101, 34), title+suffix,
                 plain=True, chosen=s.log == name)
    v.button("log", Box(x+w-151, y+16, 131, 34), "打开命令行", "terminal")
    box = Box(x+19, y+65, w-38, h-133)
    v.panel(box, 18, p.field, 255, p.line, 35)
    if s.has_log:
        v.controls["stream"] = box.inset(13, 12)
        v.action("stream", box)
        v.ring("stream", box, 18)
    else:
        middle = box.y+box.h//2
        v.icon(Box(x, middle-38, w, 36), "logs", p.weak, 24)
        msg = "尚无启动器日志" if s.log == "launcher" else "等待后端输出" if not s.shared else "外部服务的输出由其启动程序管理"
        v.text(Box(x+15, middle+5, w-30, 26), msg, p.muted, 14, False, 1)
    row = y+h-50
    v.button("follow", Box(x+18, row, 109, 32), "暂停跟随" if s.following else "恢复跟随",
             "pause" if s.following else "play", plain=True)
    if s.clipped:
        v.text(Box(x+131, row, w-410, 32), "仅保留最近日志", p.muted, 12)
    v.button("copy_log", Box(x+w-249, row, 103, 32), "复制日志", "copy",
             disable="" if s.has_log else "当前没有日志")
    v.button("bottom", Box(x+w-136, row, 116, 32), "回到底部", "bottom",
             disable="" if s.has_log else "当前没有日志")


def settings(v, x, y, w):
    p, s = v.p, v.s
    first, second, third, gap = (213, 92, 78, 12) if v.compact else (244, 108, 96, 16)
    v.card(Box(x, y, w, first))
    heading(v, x+24, y+18, w-161, "network", "自定义地址")
    v.toggle("custom", x+w-112, y+14, s.custom)
    note = ("修改后自动保存，下次启动服务时生效。" if s.custom
            else "使用默认地址 localhost:30141。开启后可编辑上次的自定义值。")
    v.text(Box(x+25, y+53, w-50, 24), note, p.muted, 13)
    port_w = min(176, w//3)
    for name, label, left, width, invalid, value in (
            ("host", "主机名或 IP 地址", x+24, w-port_w-64, s.invalid_host, "localhost"),
            ("port", "端口", x+w-port_w-24, port_w, s.invalid_port, "30141")):
        top = y+(110 if v.compact else 124)
        v.text(Box(left+2, top-31, width-4, 24), label, p.text, 13, True)
        box = Box(left, top, width, 44)
        v.panel(box, 18, p.field if s.custom else p.line, 255 if s.custom else 12,
                p.red if invalid else p.line, 180 if invalid else 33)
        if s.custom:
            v.controls[name] = box.inset(14, 11)
            v.action(name, box)
            v.ring(name, box, 18)
        else:
            v.text(box.inset(14, 0), value, p.muted, 14)
    box = Box(x+20, y+(163 if v.compact else 184), w-40, 36)
    if v.action("target", box):
        v.panel(box, 14, p.line, 14)
    v.icon(Box(x+26, box.y, 18, 36), "warning" if s.validation else "link",
           p.red if s.validation else p.weak, 15)
    label = ("下次启动  " if s.changed else "访问地址  ") + s.target_url
    v.text(Box(x+54, box.y, w-106, 36), s.validation or label, p.red if s.validation else p.muted, 13)
    v.icon(Box(x+w-51, box.y, 20, 36), "chevron", p.weak, 11)
    v.ring("target", box, 14)
    y += first+gap
    v.card(Box(x, y, w, second))
    center = y+second//2
    heading(v, x+24, center-33, w-160, "updates", "启动时自动更新")
    v.text(Box(x+26, center+1, w-163, 26), "自动检查并更新 Pi 和 Pi Web，不包含启动器本身。", p.muted, 13)
    v.toggle("auto_update", x+w-112, center-17, s.auto_update)
    y += second+gap
    v.card(Box(x, y, w, third))
    center = y+third//2
    heading(v, x+24, center-12, w-235, "light" if not s.dark else "dark", "外观")
    for i, (name, title) in enumerate((("light", "浅色"), ("dark", "深色"))):
        v.button(name, Box(x+w-216+i*98, center-20, 94, 40), title, name, plain=True, chosen=s.dark == bool(i))


PAINTERS = {"service": service, "updates": updates, "settings": settings, "logs": logs}
