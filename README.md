# TideQuant · OKX 永续合约

Ubuntu 代码和运行工作目录统一为 `/opt/Tidequant`，注意大写 T。安装脚本支持在此目录直接运行。更新前先核对持仓和委托，停止服务后覆盖代码，再执行 `cd /opt/Tidequant`、`sudo sh install.sh` 和 `sudo tidequant-manual check`。安装只重载服务定义，确认运行模式后用 `sudo systemctl start tidequant` 启动。配置继续使用 `/etc/tidequant.conf`，状态沿用 STATE_DIR。回测请在代码目录执行。

## 日常巡检

确认机器人能否等待新信号，依次检查进程、开仓状态和最近一次整点扫描。

```bash
systemctl is-active tidequant
sudo tidequant-manual status
sudo journalctl -u tidequant -n 30 --no-pager
```

进程应显示 `active`。准备等待入场时，核对 `status` 的环境、权益、回撤和「开仓未暂停」，确认没有持仓、待确认订单或挂单。若正在持仓，先在 OKX 核对仓位和保护止损。服务运行期间可以断开 SSH。

### 查看整点信号与交易日志

```bash
# 最近两小时的信号、成交、暂停和异常
sudo journalctl -u tidequant --since "2 hours ago" --no-pager | grep -E 'signals|订单|成交|止损|暂停|异常|OKX'

# 只跟踪新日志，Ctrl+C 退出查看，服务继续运行
sudo journalctl -u tidequant -n 0 -f
```

典型的空仓扫描日志如下。

```text
Equity 679.79 risk 0.0050 signals {'BTC-USDT-SWAP': 0, 'ETH-USDT-SWAP': 0, 'SOL-USDT-SWAP': 0}
```

`Equity` 是 USDT 权益，`risk 0.0050` 表示单笔风险预算为权益的 0.5%。信号 `1` 表示做多，`-1` 表示做空，`0` 表示无入场信号。信号值不代表已成交。提交订单、跳过扫描或发生异常时可能没有该行，请结合完整日志和 Telegram 成交通知判断。

### systemd 维护速查

| 操作 | 命令 |
|---|---|
| 查看服务详情 | `sudo systemctl status tidequant --no-pager` |
| 核对实际工作目录和入口 | `systemctl show tidequant -p WorkingDirectory -p ExecStart` |
| 检查开机自启 | `systemctl is-enabled tidequant` |
| 连接自检并发送 Telegram 测试消息，停服时也可用 | `sudo tidequant-manual check` |
| 启动 | `sudo systemctl start tidequant` |
| 停止 | `sudo systemctl stop tidequant` |
| 重启并读取新配置 | `sudo systemctl restart tidequant` |
| 排除故障后清除启动频率限制 | `sudo systemctl reset-failed tidequant` |

## 手动交易

用 `sudo tidequant-manual status` 只读检查开仓暂停、持仓、普通挂单和条件单。旧版恢复脚本归档异常订单后会保留暂停。核对原始异常后，用 `sudo tidequant-manual resume --confirm demo` 恢复；实盘显式使用 `--confirm live`。恢复同时开放手动和自动开仓，保留权益峰值，跳过本小时历史信号。服务每小时提醒仍处于暂停的空仓账户。恢复检查不验证真实下单权限是否能成功执行。

控制命令由正在运行的同一个服务串行执行，使用原状态、密钥、订单接口和 Telegram。只在专用账户执行，期间避免其他交易。

### 模拟盘示例

服务须使用模拟盘密钥和 `MODE=demo`。每条命令独立使用。

```bash
sudo tidequant-manual roundtrip --symbol BTC --side long --confirm demo
sudo tidequant-manual open --symbol BTC --side short --size strategy --confirm demo
sudo tidequant-manual close --symbol BTC --confirm demo
sudo journalctl -u tidequant -f
```

### 实盘命令速查

**以下下单命令使用真实资金。每次只选一条执行，等待成交和持仓核对后再操作。** `--confirm live` 要求后台已配置实盘。可将 BTC 替换为 ETH 或 SOL，平仓时指定实际持仓币种。

| 目的 | 实盘命令 |
|---|---|
| 最小张数做多并自动平仓 | `sudo tidequant-manual roundtrip --symbol BTC --side long --size minimum --confirm live` |
| 最小张数做空并自动平仓 | `sudo tidequant-manual roundtrip --symbol BTC --side short --size minimum --confirm live` |
| 最小张数开多 | `sudo tidequant-manual open --symbol BTC --side long --size minimum --confirm live` |
| 最小张数开空 | `sudo tidequant-manual open --symbol BTC --side short --size minimum --confirm live` |
| 平掉手动仓位 | `sudo tidequant-manual close --symbol BTC --confirm live` |
| 按完整策略仓位开多 | `sudo tidequant-manual open --symbol BTC --side long --size strategy --confirm live` |
| 按完整策略仓位开空 | `sudo tidequant-manual open --symbol BTC --side short --size strategy --confirm live` |
| 按完整策略仓位做多并自动平仓 | `sudo tidequant-manual roundtrip --symbol BTC --side long --size strategy --confirm live` |

默认 minimum 用交易所最小张数，--size strategy 使用当前风险预算允许的完整仓位。支持 BTC、ETH、SOL。跳过方向信号，沿用 1H ATR、逐仓 2 倍、风险降档、暂停和单仓约束，检查可用余额。手动开仓会消耗当前小时的入场机会。open 后仍受止损和策略退出管理，close 只接受指定币种的本系统手动仓位。roundtrip 开仓后等待成交核对和保护检查，随后立即按成交量只减仓退出；保护缺失会尝试紧急平仓并暂停。即使只持有数秒也有双边费用、滑点及波动风险。

命令返回提交结果，后续成交异步通知。查看两笔成交、手续费和空仓复核通知；权益变化包含期间其他账户变动。交易所止损先成交时请查 OKX 账单。订单异常、断网或服务中断可能使自动退出延迟或失败，此时直接在 OKX 检查持仓、止损和成交，切勿重复发单。暂停时禁止新开仓，已持有的手动仓位仍可请求平仓。

## 部署条件

Ubuntu 22.04/24.04，Python 3.10+ 标准库、systemd、网络校时。用专用子账户，选择合约模式（acctLv=2）、单向持仓，BTC、ETH、SOL 的 USDT 永续逐仓杠杆均设 2 倍。启动时保证空仓且没有挂单、策略委托及外部机器人。程序只检查杠杆，不修改账户设置。使用读取和交易权限，绑定服务器出口 IP。模拟盘需要单独创建模拟 API Key。

## 从 V-Turtle 升级

先在空仓、没有待确认订单时执行 `sudo systemctl disable --now vturtle`，再运行下方安装步骤。安装脚本会在首次升级时复制 /etc/vturtle.conf 到 /etc/tidequant.conf，沿用 /var/lib/vturtle 里的历史权益与订单状态。检查复制的 MODE 和账户配置后再启动，旧配置可能已经启用实盘。升级后只运行 tidequant 服务。

## 安装

解压后在源码所在目录运行以下命令。

```bash
python3 -m unittest -v
sudo sh install.sh
sudoedit /etc/tidequant.conf
```

填写 OKX_KEY、OKX_SECRET、OKX_PASSPHRASE（创建 API 时设置的口令）、TG_TOKEN、TG_CHAT_ID。先在 Telegram 给 BotFather 创建的机器人发送 /start，群聊需把机器人加入并允许发送消息。配置值保留单引号。保留 MODE=demo。默认全球站，按注册地区核实 API 域名。安装脚本保留已有配置。

以下命令只检查账户、行情、合约并发送 Telegram 测试消息。确认三项杠杆为 2、持仓为零、权益符合预期后启动。

```bash
sudo tidequant-manual check
sudo systemctl enable --now tidequant
sudo journalctl -u tidequant -f
```

停止服务用 sudo systemctl stop tidequant。停止后仍需自行管理已有仓位和交易所委托。修改配置后用 sudo systemctl restart tidequant。实盘必须同时改用实盘密钥、MODE=live 和 LIVE_CONFIRM=ENABLE_REAL_ORDERS。模拟与实盘状态隔离。只在模拟交易完整验证成交、止损、退出和恢复后评估实盘。

## 运行规则

每小时收盘后 5 秒开始轮询，最多等待 3 分钟开新仓。使用最近 900 根已完成的小时线计算 EMA144/169、ATR20。多头要求收盘价高于快线、快线高于慢线且收盘价突破此前 20 根最高价，空头反向。按 BTC、ETH、SOL 优先级只持一笔。反向突破此前 10 根区间收盘后市价只减仓退出。重启时追查近期遗漏的退出信号。超过行情窗口的中断需人工核对。

按下单前买一或卖一估算 2 ATR 止损，随开仓附带最新成交价触发的市价止损，实际成交价会有偏差。名义仓位上限为账户权益 1 倍，按合约面值、最小张数及步长取整。实际基数为专户 USDT 权益，680 仅用于回测。运行时避免出入金影响回撤。

回撤以轮询到的权益峰值计算，达到 3%、5%、7% 时单笔预算从 0.5% 依次降至 0.35%、0.25%、0.15%。8% 暂停新开仓，10% 尝试平掉已核对的本系统仓位。约每 15 秒检查，网络异常、委托延迟和滑点均可能导致超限。确认不到足额止损时尝试只减仓退出并暂停。账户异常或下单结果未知时停止新操作并告警，优先在 OKX 核对仓位和止损。

运行事件、成交和告警保存在 /var/lib/tidequant/demo/ 或 live/ 下的 events.log、state.json。Telegram 故障时消息排队重发。交易所止损成交通过仓位消失检测，成交价和最终账单以 OKX 为准。持续 API 故障查看 journalctl。进程彻底断网时本机无法发出告警。

## 异常排查与恢复

默认实盘目录如下。模拟盘将 `live` 换为 `demo`，升级用户按配置中的 `STATE_DIR` 调整路径。

```bash
sudo cat /var/lib/tidequant/live/state.json | python3 -m json.tool
sudo tail -n 50 /var/lib/tidequant/live/events.log
```

`peak` 是历史权益峰值，`paused` 和 `pause_reason` 表示暂停状态及原因，`pending` 是待确认订单，`position` 是本地持仓记录。下单超时后系统用原始订单编号查单。遇到 51603 时先核对 OKX 成交、持仓、普通挂单和保护单，保留状态文件，避免重复下单。

若旧版留下明确被 50123 拒绝的开仓记录，核实币种权限及账户空仓后停服核查。以下第一组命令只停止服务并检查记录。

```bash
sudo systemctl stop tidequant
sudo systemd-run --wait --pipe --collect -p EnvironmentFile=/etc/tidequant.conf /usr/bin/python3 -B /opt/Tidequant/recover_pending.py --rejected-50123
```

仅在核查通过后运行归档，脚本会备份状态并保持暂停。若核查失败，先人工核对原因。

```bash
sudo systemd-run --wait --pipe --collect -p EnvironmentFile=/etc/tidequant.conf /usr/bin/python3 -B /opt/Tidequant/recover_pending.py --rejected-50123 --archive
```

归档成功后启动服务并检查状态。重启会保留暂停标记。

```bash
sudo systemctl start tidequant
sudo tidequant-manual status
```

处理完原始故障，确认要恢复实盘自动和手动开仓后，执行 `sudo tidequant-manual resume --confirm live`，再用 `sudo tidequant-manual status` 核对。恢复后从下一个整点评估新信号。

## 回测

```bash
MODE=live python3 backtest.py --days 90
MODE=live COST_RATE=0.004 python3 backtest.py --days 90
```

回测入口只访问公开行情，MODE=live 在此仅选择正式市场数据。可调整天数。按下一根开盘成交，止损按小时高低价及跳空处理，期末平仓。输出依次是纯 20/10、Vegas 20/10、Vegas 55/20、Vegas 15/7。使用当前合约规格、固定往返成本估计、小时收盘权益回撤和 8% 暂停。未逐笔还原资金费、盘口、盘中权益峰值、10% 紧急平仓或真实延迟。回测指标仅用于初筛。

接口文档 [OKX](https://www.okx.com/docs-v5/en/) · [Telegram](https://core.telegram.org/bots/api#sendmessage)
