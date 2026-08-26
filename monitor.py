"""DMIT VPS 库存监控主程序。

用法:
    python monitor.py               # 前台运行：启动后立即检查一次，之后按配置间隔轮询
    python monitor.py --once        # 只检查一次后退出
    python monitor.py --test-notify # 发送一条测试 Toast 后退出（不做库存判断）
    python monitor.py --config 路径 # 指定配置文件（默认 config.yaml）

运行中按键:
    [q] 退出    [c] 立即检查    [t] 测试通知
"""

from __future__ import annotations

import argparse
import json
import logging
import logging.handlers
import os
import sys
import time
from datetime import datetime

try:
    import yaml
    import dmit
    import notifier
except ModuleNotFoundError as exc:
    print(f"缺少依赖: {exc.name}，请先执行: pip install -r requirements.txt")
    sys.exit(1)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_CONFIG_PATH = os.path.join(BASE_DIR, "config.yaml")
STATE_PATH = os.path.join(BASE_DIR, "state.json")
LOG_DIR = os.path.join(BASE_DIR, "logs")

log = logging.getLogger("monitor")

STATUS_UNKNOWN = "UNKNOWN"
STATUS_OUT_OF_STOCK = "OUT_OF_STOCK"  # 用于状态迁移判断


# ---------------------------------------------------------------------------
# 日志
# ---------------------------------------------------------------------------
def setup_logging() -> None:
    os.makedirs(LOG_DIR, exist_ok=True)
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
    file_handler = logging.handlers.RotatingFileHandler(
        os.path.join(LOG_DIR, "monitor.log"),
        maxBytes=1_000_000, backupCount=3, encoding="utf-8")
    file_handler.setFormatter(fmt)
    console_handler = logging.StreamHandler()
    console_handler.setFormatter(fmt)
    root.addHandler(file_handler)
    root.addHandler(console_handler)


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------
def load_config(path: str) -> dict:
    if not os.path.isfile(path):
        log.error("配置文件不存在: %s", path)
        sys.exit(1)
    try:
        with open(path, encoding="utf-8") as fh:
            raw = yaml.safe_load(fh)
    except Exception as exc:
        log.error("配置文件解析失败: %s", exc)
        sys.exit(1)
    if not isinstance(raw, dict):
        log.error("配置文件格式错误：应为 YAML 映射")
        sys.exit(1)

    url = str(raw.get("url") or "").strip()
    if not url:
        log.error("配置文件缺少 url")
        sys.exit(1)

    interval = raw.get("interval_seconds", 1800)
    try:
        interval = int(interval)
    except (TypeError, ValueError):
        log.error("interval_seconds 必须是整数，使用默认值 1800")
        interval = 1800
    if interval <= 0:
        log.error("interval_seconds 必须大于 0，使用默认值 1800")
        interval = 1800

    request = raw.get("request") or {}
    if not isinstance(request, dict):
        request = {}
    timeout = request.get("timeout", dmit.DEFAULT_TIMEOUT)
    try:
        timeout = int(timeout)
    except (TypeError, ValueError):
        log.error("request.timeout 必须是整数，使用默认值 %d", dmit.DEFAULT_TIMEOUT)
        timeout = dmit.DEFAULT_TIMEOUT
    if timeout <= 0:
        timeout = dmit.DEFAULT_TIMEOUT
    headers = request.get("headers")
    if not isinstance(headers, dict):
        headers = None

    products_raw = raw.get("products") or []
    if not isinstance(products_raw, list) or not products_raw:
        log.error("配置文件缺少 products 列表")
        sys.exit(1)
    products = []
    for item in products_raw:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        keyword = str(item.get("keyword") or name).strip()
        products.append({"name": name, "keyword": keyword})
    if not products:
        log.error("products 中没有有效的套餐配置")
        sys.exit(1)

    cfg = {
        "url": url,
        "interval_seconds": interval,
        "request": {"timeout": timeout, "headers": headers},
        "products": products,
    }
    log.info("配置加载: url=%s, interval_seconds=%d, timeout=%ds, 套餐数=%d",
             url, interval, timeout, len(products))
    for item in products:
        log.info("  监控套餐: %s（keyword=%s）", item["name"], item["keyword"])
    return cfg


# ---------------------------------------------------------------------------
# 状态文件
# ---------------------------------------------------------------------------
def _empty_state() -> dict:
    return {
        "products": {},
        "consecutive_failures": 0,
        "last_success_time": None,
        "last_failure_time": None,
    }


def load_state(path: str) -> dict:
    if not os.path.isfile(path):
        log.info("状态文件不存在，使用初始状态: %s", path)
        return _empty_state()
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            raise ValueError("状态文件内容不是 JSON 对象")
        state = _empty_state()
        saved_products = data.get("products")
        if isinstance(saved_products, dict):
            for name, entry in saved_products.items():
                if isinstance(entry, dict):
                    state["products"][str(name)] = entry
        state["consecutive_failures"] = int(data.get("consecutive_failures", 0) or 0)
        state["last_success_time"] = data.get("last_success_time")
        state["last_failure_time"] = data.get("last_failure_time")
        log.info("状态加载: %d 个套餐记录, 连续失败 %d 次",
                 len(state["products"]), state["consecutive_failures"])
        return state
    except Exception as exc:
        backup = f"{path}.corrupt-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
        try:
            os.replace(path, backup)
            log.error("状态文件损坏，已备份到 %s 并重置: %s", backup, exc)
        except OSError:
            log.error("状态文件损坏且无法备份，将使用初始状态: %s", exc)
        return _empty_state()


def save_state(path: str, state: dict) -> None:
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(state, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except Exception as exc:
        log.error("保存状态文件失败: %s", exc)


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------
def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def humanize_interval(seconds: int) -> str:
    if seconds >= 60 and seconds % 60 == 0:
        return f"{seconds // 60} 分钟"
    return f"{seconds} 秒"


# ---------------------------------------------------------------------------
# 状态机：一次检查的完整流程
# ---------------------------------------------------------------------------
def _on_success(cfg: dict, state: dict, products) -> None:
    """页面抓取+解析成功：更新各套餐状态，处理状态迁移与通知。"""
    failures = int(state.get("consecutive_failures", 0))
    if failures >= 3:
        notifier.send_monitor_recovered()
        log.info("监控恢复正常（此前连续失败 %d 次）", failures)
    state["consecutive_failures"] = 0
    state["last_success_time"] = now_str()
    log.info("解析到 %d 个产品", len(products))

    for item in cfg["products"]:
        name, keyword = item["name"], item["keyword"]
        product = dmit.find_product(products, keyword)
        saved = state["products"].get(name, {})
        old_status = str(saved.get("status", STATUS_UNKNOWN))
        if product is None:
            # 关键词未找到：本次记为 UNKNOWN，不覆盖之前保存的有效状态
            log.warning("套餐 %s：关键词 %r 未在页面中找到，本次视为 UNKNOWN（保持旧状态 %s）",
                        name, keyword, old_status)
            print(f"  {name:<24} {STATUS_UNKNOWN}（页面未找到该套餐）")
            continue
        new_status = product.status
        state["products"][name] = {
            "name": name,
            "status": new_status,
            "pid": product.pid,
            "updated_at": now_str(),
        }
        log.info("套餐 %s: %s（pid=%s）", name, new_status, product.pid)
        if old_status == STATUS_OUT_OF_STOCK and new_status == "IN_STOCK":
            # 只有 OUT_OF_STOCK -> IN_STOCK 才发补货通知
            buy_url = dmit.build_buy_url(cfg["url"], product.pid)
            notifier.send_restock(name, buy_url, now_str())
            log.info("状态变化 %s -> %s：触发补货通知", old_status, new_status)
            print(f"  ★ {name} 已补货！购买: {buy_url}")
        elif old_status != new_status:
            log.info("状态变化 %s -> %s（不通知）", old_status, new_status)


def _on_failure(state: dict, reason: str) -> None:
    """抓取/解析失败：套餐状态一律不动，只累计连续失败次数。"""
    state["consecutive_failures"] = int(state.get("consecutive_failures", 0)) + 1
    state["last_failure_time"] = now_str()
    failures = state["consecutive_failures"]
    log.error("检查失败: %s（连续失败 %d 次）", reason, failures)
    print(f"  [失败] {reason}（连续失败 {failures} 次）")
    if failures == 3:
        notifier.send_monitor_error(failures, state["last_failure_time"])
        log.warning("已连续失败 3 次：发送监控异常通知")


def run_check(cfg: dict, state: dict) -> bool:
    """执行一次检查并保存状态。返回本次是否成功。"""
    url = cfg["url"]
    log.info("检查开始: %s", url)
    ok = False
    try:
        html = dmit.fetch_page(url, timeout=cfg["request"]["timeout"],
                               headers=cfg["request"].get("headers"))
        log.info("请求成功: HTTP 200, %d 字节", len(html))
        products = dmit.parse_products(html)
        _on_success(cfg, state, products)
        ok = True
    except dmit.FetchError as exc:
        _on_failure(state, str(exc))
    except dmit.ParseError as exc:
        _on_failure(state, f"解析失败: {exc}")
    except Exception as exc:
        log.exception("检查失败（未预期异常）")
        _on_failure(state, f"未预期异常: {exc}")
    save_state(STATE_PATH, state)
    return ok


# ---------------------------------------------------------------------------
# 界面
# ---------------------------------------------------------------------------
def print_status_table(cfg: dict, state: dict) -> None:
    for item in cfg["products"]:
        name = item["name"]
        status = state["products"].get(name, {}).get("status", STATUS_UNKNOWN)
        print(f"  {name:<24} {status}")


def print_banner(cfg: dict, state: dict, interactive: bool = True) -> None:
    print("=" * 40)
    print("       DMIT Inventory Monitor")
    print("=" * 40)
    print("监控地址：")
    print(f"  {cfg['url']}")
    print(f"检查间隔：{humanize_interval(cfg['interval_seconds'])}")
    print("监控套餐：")
    for index, item in enumerate(cfg["products"], 1):
        print(f"  [{index}] {item['name']}")
    print("当前状态：")
    print_status_table(cfg, state)
    print("-" * 40)
    if interactive:
        print("运行中：")
        print("  [q] 退出")
        print("  [c] 立即检查")
        print("  [t] 测试通知")
        print("-" * 40)


def _poll_key():
    """非阻塞读取单个按键；非交互环境（stdin 非终端）返回 None。"""
    try:
        import msvcrt
    except ImportError:
        return None
    if not sys.stdin.isatty():
        return None
    try:
        if msvcrt.kbhit():
            return msvcrt.getwch().lower()
    except OSError:
        return None
    return None


def run_interactive(cfg: dict, state: dict) -> int:
    print_banner(cfg, state)
    interval = cfg["interval_seconds"]
    log.info("进入监控循环：检查间隔 %d 秒（首次检查立即执行）", interval)
    run_check(cfg, state)  # 首次检查：建立基线（UNKNOWN -> 任意状态不通知）
    print("当前状态：")
    print_status_table(cfg, state)
    try:
        while True:
            next_due = time.monotonic() + interval
            while time.monotonic() < next_due:
                key = _poll_key()
                if key == "q":
                    log.info("程序退出")
                    return 0
                if key == "c":
                    log.info("手动触发检查")
                    run_check(cfg, state)
                    print("当前状态：")
                    print_status_table(cfg, state)
                    next_due = time.monotonic() + interval
                elif key == "t":
                    notifier.send_test()
                time.sleep(0.2)
            run_check(cfg, state)
            print("当前状态：")
            print_status_table(cfg, state)
    except KeyboardInterrupt:
        log.info("程序退出（用户中断）")
        return 0


def run_once(cfg: dict, state: dict) -> int:
    print_banner(cfg, state, interactive=False)
    ok = run_check(cfg, state)
    print("当前状态：")
    print_status_table(cfg, state)
    log.info("单次检查完成（%s）", "成功" if ok else "失败")
    return 0 if ok else 1


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------
def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="DMIT VPS 库存监控")
    parser.add_argument("--once", action="store_true", help="只检查一次后退出")
    parser.add_argument("--test-notify", action="store_true",
                        help="发送测试通知后退出（不做库存判断）")
    parser.add_argument("--config", default=DEFAULT_CONFIG_PATH,
                        help="配置文件路径（默认 config.yaml）")
    args = parser.parse_args(argv)

    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

    setup_logging()
    log.info("程序启动")

    if args.test_notify:
        ok = notifier.send_test()
        log.info("程序退出")
        return 0 if ok else 1

    cfg = load_config(args.config)
    state = load_state(STATE_PATH)

    if args.once:
        return run_once(cfg, state)
    return run_interactive(cfg, state)


if __name__ == "__main__":
    sys.exit(main())
