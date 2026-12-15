# TideQuant Market Hunter · OKX 执行版

**V3 实盘** 请参见 [LIVE.md](LIVE.md)，使用 install-live.sh。此页下方的 install.sh 是 V2 入口。

新增 [V3 独立研究服务](V3.md)。仅做模拟研究时使用 install-v3.sh，下面的 install.sh 用于 V2。

默认 paper。demo 和 live 使用 OKX 交易 API，live 会动用真实资金。支持主账户和子账户。请让 Hunter 独占交易账户，其他程序或人工持仓、挂单会干扰核对。HUNTER_SYMBOLS 是本地白名单，OKX 开通全部币种不会自动扩大交易范围。首次升级先检查旧配置，安装保留非空配置，不自动追加新字段。

## 升级与配置

解压到独立目录，在其中执行以下命令。若有真实仓位或待确认订单，先在交易所核对处理，停服务不会平仓。切换模式前也必须核对旧模式。

    python3 -m unittest discover -s . -v
    sudo systemctl stop market-hunter
    sudo sh install.sh
    sudo chmod 600 /etc/market-hunter.conf
    sudo nano /etc/market-hunter.conf

参照 config.example 更新，保留已有 Telegram 参数，删除重复键。下面是实盘只读检查用配置，暂不解锁。

    HUNTER_MODE=live
    LIVE_CONFIRM=
    OKX_BASE=https://www.okx.com
    OKX_KEY=账户APIKey
    OKX_SECRET=账户SecretKey
    OKX_PASSPHRASE=创建密钥时的口令
    HUNTER_SYMBOLS=ETH,SOL
    HUNTER_MAX_USDT=20
    HUNTER_LIMIT=132
    HUNTER_OKX_ONLY=1
    TG_TOKEN=
    TG_CHAT_ID=

交易账户由 API Key 决定。旧 HUNTER_UID 已忽略，可删除。check 显示账户类型和尾号。首次运行自动记录账户，换到账户不同的密钥时拒绝复用原账本。域名按账户注册区域设置，支持 www.okx.com、eea.okx.com、us.okx.com。只授予读取、交易，限制服务器出口 IP，核对币种和永续权限。设置合约模式、单向持仓、逐仓 2 倍。默认只检查杠杆。建议先用 demo 及配套的模拟盘密钥验证完整流程。

    sudo systemd-run --wait --pipe --collect -p EnvironmentFile=/etc/market-hunter.conf /usr/bin/python3 -B /opt/MarketHunter/hunter.py check

check 仅读取 OKX，要求空仓且无普通挂单和 conditional 条件单。它不检查所有策略委托、不验证成交、币种实际下单权限或本地暂停状态。确认要实盘后，在配置中将 LIVE_CONFIRM 设为 ENABLE_REAL_ORDERS。执行下列命令即开始自动交易。

    sudo systemctl enable market-hunter
    sudo systemctl restart market-hunter
    sudo journalctl -u market-hunter -f

查看实盘最后一次快照，history 可查看最近 30 条事件。demo 需改为 HUNTER_MODE=demo。不要直接查看旧 paper 库判断实盘。

    sudo env HUNTER_MODE=live python3 /opt/MarketHunter/hunter.py report --db /var/lib/market-hunter/hunter.sqlite3
    sudo env HUNTER_MODE=live python3 /opt/MarketHunter/hunter.py history --db /var/lib/market-hunter/hunter.sqlite3

如果已暂停，核对交易所无仓位和未结订单、无本地待确认项且回撤未超限后，停服务再执行下面的恢复命令。成功后才重启。51603 持续出现时禁止删除数据库或重发订单，先按客户端订单号核对。未能确认的订单需要人工对账。

    sudo systemctl stop market-hunter
    sudo systemd-run --wait --pipe --collect -p EnvironmentFile=/etc/market-hunter.conf /usr/bin/python3 -B /opt/MarketHunter/hunter.py resume --db /var/lib/market-hunter/hunter.sqlite3
    sudo systemctl start market-hunter

## 开仓前按需设置逐仓杠杆

在 /etc/market-hunter.conf 添加以下两行并重启后生效。安装保留原有配置，缺少开关时默认关闭。

    HUNTER_AUTO_LEVERAGE=1
    HUNTER_LEVERAGE=2

仅 demo/live 生效，兼容 ALL 和固定列表。仅支持 2 倍。check 和 resume 不修改杠杆。已有 2 倍时不写入。启用后先检查候选信号、资金、价格、张数、账户持仓、普通挂单和条件单。调整前额外检查目标合约的 OCO、触发、移动止损、追单、冰山、TWAP 和智能冰山委托。设置后重新查询杠杆、权益、持仓、挂单与盘口，按最新报价重新计算张数。设置或回读失败时记录并排队 Telegram 提醒，跳过该候选。若调整后价格变化或信号过期，可能没有成交但杠杆保持 2 倍。不要与其他程序共享交易账户。禁用自动设置不会恢复原杠杆。

## 交易所模式的差异

HUNTER_SYMBOLS=ALL 允许动态扫描池内符合条件的 OKX USDT 永续参与开仓。已有 ALL 配置升级后重启即生效，实盘会扩大交易范围。保留固定范围可用 HUNTER_SYMBOLS=ETH,SOL。ALL 不可与列表混写。check 显示 ALL 时只检查账户，不遍历合约。程序在入场前检查每个候选的规格和逐仓杠杆，非 2 倍的处理由自动设置开关决定。异动推送不代表成交。

- 仅 OKX 普通 USDT 永续。白名单限制可交易标的，不保证入池。BTC 是基准，自身相对强度恒为零。交易所模式只在空仓且未暂停时扫描。持仓期间优先管理仓位，信号统计会有缺口。
- 以绑定账户实际 USDT 权益估算单笔 0.5% 风险，名义上限取 HUNTER_MAX_USDT 和权益的较小值。按合约面值及步长向下取整，不够最小张数跳过。市价成交可能滑点超限。HUNTER_CAPITAL、HUNTER_FIXED 只用于本地模拟，请保持默认。
- 一次一个仓位。下单附交易所止损，核对失败尝试 reduceOnly 退出。移动保护由进程按分钟收盘计算，不会更新交易所初始止损。持有 360 分钟、行情恢复后发现超过缓存、或权益较峰值回撤 8% 时尝试只减仓退出。断线或交易所拒单时退出不保证成功。暂停只阻止新开仓，需人工关注残仓和未确认订单。
- 独立数据库后缀 .live 和 .demo。程序会在请求前持久化订单意图，重启按 clOrdId 查询。实际收益、手续费和资金费用以 OKX 成交与账单为准。Telegram 可选。

## 以下为本地模拟模式说明

依据 [PhyrexNi 公开帖](https://x.com/PhyrexNi/status/2131829291289903297) 重建多币扫描、模拟交易和 Telegram 跟踪流程。原作者未公开完整公式，未验证原帖收益或盈利因子。paper 模式无需交易所密钥。

## Ubuntu 部署

使用 Python 3.10+ 标准库和 systemd。在解压后的目录或仓库 hunter 目录执行。安装会更新 /opt/MarketHunter 的程序和独立服务，保留配置与账本。首次安装不会自动启动。

```sh
python3 -m unittest discover -s . -v
python3 hunter.py once --okx-only --db :memory:
sudo sh install.sh
sudo nano /etc/market-hunter.conf
sudo systemctl enable --now market-hunter
sudo journalctl -u market-hunter -f
```

可选填写 TG_TOKEN 和 TG_CHAT_ID。消息包含数据源降级、异动、模拟开平仓和整点报告。失败时保留队列，每次最多发送四条，后配机器人也会收到旧消息。请勿填写 OKX 密钥。若服务器无法访问币安 Alpha 可设置 HUNTER_OKX_ONLY=1。

默认 HUNTER_CAPITAL=680，仅初始化新库时生效。HUNTER_FIXED=0 使用风险仓位。如需研究固定名义 1000 U 的效果，首次建库前将两项均设为 1000。固定模式跳过单笔 0.5% 预算，名义金额仍受余额限制。不同实验请使用独立数据库。

## 运维

```sh
sudo systemctl status market-hunter --no-pager
sudo journalctl -u market-hunter -n 80 --no-pager
sudo python3 /opt/MarketHunter/hunter.py report --db /var/lib/market-hunter/hunter.sqlite3
sudo python3 /opt/MarketHunter/hunter.py history --db /var/lib/market-hunter/hunter.sqlite3
# 更新程序或配置后
sudo systemctl restart market-hunter
# 停止并取消自启
sudo systemctl disable --now market-hunter
```

history 打印最近 20 笔交易及因子，时间字段为 Unix 分钟。report 显示已结算余额、持仓、最近榜单、已平仓净盈利总和除以净亏损绝对值总和（PF，无亏损时 NA）。扫描榜保留七天。signals 保存信号，outcomes 保存入选信号后 5、15、30、60、240、720 分钟的方向毛收益、最大有利及不利变动。信号可重叠且不一定成交，不能用这些平均值替代交易 PF。

## 研究规则与限制

- 每半小时重选，HUNTER_LIMIT 默认上限 132。币安 Alpha USDT 现货优先占一半，OKX USDT 永续和其余现货按各自成交额补位。同名只留一个，可能合并不同链资产。24 小时成交额门槛约 100 万美元，永续按币量乘现价估算，限正常交易的类别 1 合约，价差不超过 0.3%。币安不可用时可只扫 OKX。缺 OKX BTC 基准或当轮覆盖低于入池数 80% 时禁止入场。
- 每分钟请求最近 120 根连续已收盘分钟线。最近 5 分钟成交额至少 2.5 万。5 分钟动量、相对之前 60 分钟均量的倍数、15 分钟相对 BTC 强度、振幅相对 ATR 的扩张、60 分钟顺势收益分别最多 25、25、20、15、15 分。达到 4%、5 倍、5%、3 倍、8% 各自满分。至少 70 分、量比至少 2、15 分钟方向和相对强度确认、突破此前 20 根区间才入选。BTC 自身相对强度为零，仅作基准。现货只做多。同标的信号统计间隔 30 分钟。
- 空仓按分数尝试一个仓位，永续取当时买一或卖一，现货取最新价，报价时差上限 20 秒，偏离信号价超过 1% 或跨分钟跳过。止损距离取两倍 ATR 与 1% 较大者，超过 8% 放弃。默认以余额 0.5% 覆盖计划止损和双边合计 0.2% 费用假设。名义不超过余额。按最有利收盘价回撤两倍初始距离移动止损，最多约 360 分钟，同合约平仓冷却 60 分钟。
- 入场分钟只按收盘检查，随后按分钟高低及跳空检查。未模拟盘口深度、资金费、链上费用或真实滑点。估算权益从峰值回撤达 8% 时退出并暂停开仓，仍采集信号。跳空可超预算。暂停后保留原库复核，用新库开始下一次实验。
- 进程重启读取 SQLite 持仓。缺少连续行情时不虚构成交。持仓缺口超过 120 分钟会停止该轮并提示人工补数据，未实现长期断线回填。扫描耗时超过一分钟可能跳过信号。未配置 Telegram 时请查看日志。

