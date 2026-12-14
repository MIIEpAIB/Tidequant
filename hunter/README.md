# TideQuant Market Hunter

依据 [PhyrexNi 公开帖](https://x.com/PhyrexNi/status/2131829291289903297) 重建多币扫描、模拟交易和 Telegram 跟踪流程。原作者未公开完整选币、信号、撮合及退出公式。以下参数均为本项目研究假设。未验证原帖收益或盈利因子。无交易所密钥、实盘下单或与 M1 共享状态的代码。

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

