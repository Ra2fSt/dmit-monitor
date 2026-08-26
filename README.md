# DMIT Inventory Monitor

Windows 下的 DMIT VPS 库存监控小工具：定期检查 DMIT 官网商品列表页，
当监控的套餐从缺货（OUT_OF_STOCK）变为有货（IN_STOCK）时，
通过 Windows 桌面右下角的 Toast 通知提醒。

## 功能

- 多套餐同时监控，检查间隔可配置（默认 1800 秒 = 30 分钟）
- 只有 `OUT_OF_STOCK → IN_STOCK` 才发送补货通知（含套餐名、检测时间和购买链接）
- 首次启动只建立基线不通知；程序重启后记住上次状态，不重复通知
- 网络错误 / HTTP 403 / Cloudflare 挑战页 / 解析失败一律记为 UNKNOWN：
  不误报有货、不覆盖之前保存的有效状态，并记录日志按周期重试
- 连续失败 3 次发送"DMIT 监控异常"提醒，恢复正常后发送"DMIT 监控恢复"提醒
- 日志（`logs/monitor.log`，1MB × 3 轮转）与状态（`state.json`）持久化

## 环境要求

- Windows 10 / 11
- Python 3.9+（本项目在 Python 3.14 上开发验证）

## 安装与启动

方式一：双击 `start.bat`（首次运行自动创建 `.venv` 虚拟环境并安装依赖）

方式二：手动安装后运行

    pip install -r requirements.txt
    python monitor.py

## 使用

    python monitor.py              # 前台监控（启动后立即检查一次，之后按间隔轮询）
    python monitor.py --once       # 只检查一次后退出
    python monitor.py --test-notify  # 发送一条测试 Toast 后退出（不做库存判断）

前台运行中按键：

    [q] 退出        [c] 立即检查        [t] 测试通知

## 配置文件 config.yaml

| 字段 | 说明 |
| --- | --- |
| `url` | 监控的 DMIT 商品列表页 |
| `interval_seconds` | 检查间隔（秒），默认 1800（30 分钟），测试时可临时改为 30 |
| `request.timeout` | 请求超时（秒），默认 20 |
| `request.headers` | 可选，自定义请求头（与内置默认头合并） |
| `products` | 监控套餐列表，每项含 `name`（显示/记录用）和 `keyword`（匹配页面套餐标题，大小写不敏感） |

pid 不写死在配置中，每次检查从页面动态解析；补货通知里的购买链接
形如 `https://www.dmit.io/cart.php?a=add&pid=253`。

## 状态文件与日志

- `state.json`：各套餐最近有效状态、pid、更新时间、连续失败次数、
  最近成功/失败时间。程序重启后从该文件恢复，避免重复通知。
  文件损坏时自动备份（`state.json.corrupt-*`）并重置，不会崩溃。
- `logs/monitor.log`：记录启动、配置加载、每次检查、请求结果、
  HTTP 状态码、解析数量、套餐状态、状态变化、通知发送、
  连续失败次数、监控恢复、退出等事件。

## 解析器自测

    python dmit.py --selftest

使用 `fixtures/cart_sample.html`（抓取于 2026-08-26 的 DMIT 真实页面样本，
共 81 个产品：18 个有货、63 个缺货）验证解析器。自测通过表示
"当前真实页面样本测试通过"；若 DMIT 改版，需重新抓取页面样本并
更新自测期望值。

## DMIT 页面结构变化

所有与 DMIT 页面结构相关的常量集中在 `dmit.py` 顶部
（`PRODUCT_BOX_CLASS`、`OUT_OF_STOCK_CLASS`、`PRODUCT_TITLE_CLASS`、
`PRODUCT_QTY_CLASS` 等），页面改版后只需修改这些常量。
缺货判定同时检查 `none-stock` class 和 "Out of Stock" 文本，双重保险。

## 已知限制

- 不做任何 Cloudflare 绕过/破解/规避；遇到 403 或挑战页视为本次检查失败，
  按周期重试（Playwright 等方案留作后续可选降级，不包含在第一版中）
- 抓取默认使用 requests；实测 Cloudflare 会拦截 requests 的客户端指纹，
  此时自动切换到 Windows 自带 curl.exe 的备用通道（普通 HTTP 客户端 +
  正常浏览器请求头，不解决任何挑战）。若两个通道都被拦截，
  程序按"检查失败"处理并继续重试
- Toast 通知中的购买链接仅作展示，需手动复制打开；不实现自动下单
- 请求频率默认 30 分钟一次，请勿在配置中设置过高频率的检查
