# 🎯 杠杆 ETF 止盈提醒 · target-alert

**当前版本：v2.0**

https://github.com/user-attachments/assets/b23c2e69-c7d8-4c99-9160-b8a8362dad7a

做杠杆单股 ETF（比如 SNDQ、NVDL）的时候，目标价通常是在**正股**上找的，但止盈单要挂在 **ETF** 上，每次都得手动换算。这个小程序把这件事自动化了：

> 在 Robinhood 买入杠杆 ETF → 电脑自动弹窗 → 输入正股目标价 → 自动换算出 ETF 止盈价（已复制）→ 自动盯正股价格 → 到价时手机和电脑一起提醒 → 平仓后自动停止

程序通过 **Robinhood 官方 MCP 接口**读取数据，代码里限制了只能调用查询类工具，**不会下单**。

## 功能

- **自动识别买入**：每几秒查一次主账户的成交，买入后电脑右上角弹出小窗
- **自动换算**：以官方昨收价为基准换算 ETF 止盈价，自动复制，同时推送到手机
  `ETF 目标价 = ETF 昨收 × [1 + 倍数 × (正股目标价 ÷ 正股昨收 − 1)]`
- **两档提醒**
  - 第一次到价：强提醒（电脑红色小窗 + 手机紧急提醒每 30 秒重复），手机点通知或电脑点“我知道了”，两边同步停止
  - 反复触及：轻提醒，不响铃（价格离开 0.3% 再回来才算，2 分钟冷却）
- **多目标价（v2.0 新增）**：第一目标到价时一键“加下一个目标”，换算新的止盈价；到过的目标停止提醒但保留记录，可作为移动止损的挂单参考
- **多空杠杆 ETF 通用**：内置 SNXX/SNDQ、NVDL/NVD、CRCG/CRCD，遇到新代码会自动识别，确认一次就记住
- **隔夜持仓**：新交易日按新的昨收重新换算，并提醒你改挂单
- **平仓自动停止**：全部卖出后停止盯这只，只卖一部分会继续盯
- **菜单栏 🎯**：查看正在盯的股票、每个目标的换算记录，随时添加 / 修改 / 停止
- **开机自启、崩溃自动重启**；交易时间（可设置）阻止 Mac 自动睡眠

## 运行环境

- macOS
- Python **3.10 或更高**（推荐从 [python.org](https://www.python.org/downloads/macos/) 下载安装；macOS 自带的 3.9 不能用）
- Robinhood 账户，并开通 **Agentic Trading**（第一次连接官方接口时会自动引导开一个 MCP 账户，不需要往里面入金）
- 手机推送（可选）：iPhone 上的 Bark App（App Store 搜索 “Bark”），把 App 里显示的推送地址填进 `config.json`

## 安装

```bash
# 1. 下载本项目，进入文件夹
cd target-alert

# 2. 安装依赖
python3 -m pip install mcp rumps

# 3. 生成配置文件，想要手机推送就把 Bark 地址填进 bark_url
cp config.example.json config.json

# 4. 第一次连接 Robinhood：会打开浏览器让你登录授权，成功后显示行情
python3 rh.py SNDK

# 5. 安装开机自启（以后不用再手动运行）
bash install.sh
```

安装好以后，屏幕顶部菜单栏会出现 🎯。

## 使用

什么都不用做，在 Robinhood（手机或电脑）正常下单就行，电脑会自动弹窗。

- **加第二个目标**：第一目标到价时，在红色提醒窗里点 **加下一个目标**；或者菜单栏 🎯 → 这只股票 → **添加目标价……**
- **重新启动**（在菜单栏点了“退出程序”之后，或者改了代码 / 配置之后）：双击 `启动.command`
- **卸载**：`bash uninstall.sh`

测试：

```bash
python3 target_alert.py --test SNDQ        # 模拟买入 SNDQ
python3 target_alert.py --demo SNDQ 80     # 用模拟价格演示提醒效果
```

## 设置（config.json）

| 设置 | 作用 |
|---|---|
| `bark_url` | Bark 推送地址，留空就不推送到手机 |
| `etf_map` | ETF 对照表（代码 → 正股、倍数）。新代码会自动识别，不用手动加 |
| `keep_awake_pt` | 阻止 Mac 睡眠的时间段（美西时间），默认 `["06:30", "13:00"]` |
| `poll_orders_seconds` / `poll_quotes_seconds` | 查成交 / 查行情的间隔，默认 5 秒 / 3 秒 |
| `rearm_percent` / `soft_cooldown_seconds` | 轻提醒：离开多少 % 才算一次、冷却时间 |
| `strong_repeat_seconds` / `strong_alert_max_minutes` | 强提醒：手机多久重复一次、最多响多久 |

## 文件说明

| 文件 | 作用 |
|---|---|
| `target_alert.py` | 主程序：识别买入、弹窗、换算、盯价、提醒 |
| `rh.py` | 连接 Robinhood 官方接口（OAuth 登录、只读工具白名单） |
| `menubar.py` | 菜单栏 🎯 图标 |
| `install.sh` / `uninstall.sh` / `启动.command` | 安装开机自启 / 卸载 / 重新启动 |

## 隐私与安全

- 运行后生成的 `data/` 文件夹里有你的 Robinhood 授权信息，`config.json` 里有你的 Bark 地址，**都不要上传或分享**（已在 `.gitignore` 里排除）
- `rh.py` 里有一个只读工具白名单（查账户、报价、订单、持仓、搜索），下单、撤单等工具会被直接拒绝
- 手机上的“我知道了”通过 [ntfy.sh](https://ntfy.sh) 的一个随机私人频道传回电脑，频道里只有 `ack` 这几个字，不包含任何持仓或交易信息

## 免责声明

- 本项目是个人工具，与 Robinhood 无任何关联。Robinhood 的 Agentic Trading / MCP 接口可能随时调整，导致程序失效
- 程序换算的止盈价基于杠杆 ETF 的每日重置原理，实际 ETF 价格可能因溢价、点差、管理费等与理论值略有偏差，**挂单前请自行核对**
- 提醒依赖网络、Mac 是否睡眠、推送服务等，可能延迟或失败，**不要把它当作唯一的风控手段**
- 本项目不构成任何投资建议，使用风险自负

## 版本记录

- **v2.0**：新增多目标价；到过的目标保留记录，作为移动止损参考
- **v1.0**：自动识别买入、正股目标价换算 ETF 止盈价、两档到价提醒、平仓自动停止、菜单栏、开机自启

## 许可证

[MIT](LICENSE)
