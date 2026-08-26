"""Windows Toast 通知封装（第一版基于 winotify）。

通知只显示文本内容（标题 + 套餐名 + 已补货提示 + 购买链接 + 检测时间），
不假设 Toast 可以点击 URL，也不做自动下单。
通知失败只记录日志，不影响监控主流程。
"""

import logging

log = logging.getLogger(__name__)

APP_ID = "DMIT Inventory Monitor"

try:
    from winotify import Notification
    _WINOTIFY_AVAILABLE = True
except Exception as exc:  # winotify 未安装等情况
    _WINOTIFY_AVAILABLE = False
    _WINOTIFY_ERROR = repr(exc)


def _show(title: str, msg: str) -> bool:
    if not _WINOTIFY_AVAILABLE:
        log.error("winotify 不可用，无法发送通知（%s）", _WINOTIFY_ERROR)
        return False
    try:
        Notification(app_id=APP_ID, title=title, msg=msg).show()
        return True
    except Exception as exc:
        log.error("发送 Windows Toast 失败: %s", exc)
        return False


def send_restock(name: str, buy_url: str, check_time: str) -> bool:
    """补货通知：OUT_OF_STOCK -> IN_STOCK 时调用。"""
    msg = f"{name} 已补货\n检测时间: {check_time}\n购买:\n{buy_url}"
    ok = _show("DMIT 补货提醒", msg)
    if ok:
        log.info("补货通知已发送: %s（%s）", name, buy_url)
    return ok


def send_monitor_error(failures: int, last_failure_time: str) -> bool:
    """连续失败 3 次时的异常提醒。"""
    msg = f"监控已连续失败 {failures} 次\n最近失败时间: {last_failure_time}"
    ok = _show("DMIT 监控异常", msg)
    if ok:
        log.info("监控异常通知已发送（连续失败 %d 次）", failures)
    return ok


def send_monitor_recovered() -> bool:
    """恢复正常的提醒。"""
    ok = _show("DMIT 监控恢复", "监控已恢复正常")
    if ok:
        log.info("监控恢复通知已发送")
    return ok


def send_test() -> bool:
    """测试通知，不做库存判断。"""
    ok = _show("DMIT 监控测试", "这是一条测试通知，监控程序运行正常。")
    if ok:
        log.info("测试通知已发送")
    return ok
