"""Deterministic, local-only sample state for the explicit launcher UI preview."""
import os

from .ui_workbench import PAGES


def populate(window):
    if not window._preview:
        return
    env = os.environ
    page = env.get("PIWEB_PREVIEW_PAGE")
    state = env.get("PIWEB_PREVIEW_STATE") or env.get("PIWEB_LAUNCHER_UI_PREVIEW_STATE", "ready")
    if state == "custom":
        window.set_active_target("127.0.0.1", 41000, True)
    busy = state in ("busy", "starting")
    running = state not in ("stopped", "error") and not busy
    url = window._state.target_url if running else ""
    error = "端口已被占用。请在设置中更换端口后重试。" if state == "error" else ""
    window.set_service_state(running)
    window.set_workbench(
        active_url=url, shared=state == "shared", busy=busy, operation="检查环境" if busy else "",
        theme=env.get("PIWEB_PREVIEW_THEME", "light"), node_version="v22.16.0",
        git_version="2.49.0.windows.1", pi_version="0.64.0", web_version="1.8.3",
        error=error, update_summary="正在核对已安装的版本" if busy else "已检查，组件均为最新版本")
    status = ("正在检查运行环境" if busy else "服务启动失败" if error else
              "服务已就绪" if running else "服务已停止")
    window.set_status(status, error or url, "error" if error else "success" if running else "info")
    rows = ["正在准备 PiWeb", "已找到 Node.js 和 Git", "已读取本地组件版本"]
    if not busy:
        rows.extend(["Pi 和 Pi Web 无需更新", "正在启动 Pi Web 服务"])
    rows.append(error or ("已连接外部服务" if state == "shared" else status))
    window.append_launcher_output("\n".join(rows))
    if running and state != "shared":
        window.append_backend_output(f"Pi Web listening on {url}")
    window._go(page if page in PAGES else "service")
