# Hunter V3 · OKX 实盘

只使用 install-live.sh 和 hunter-v3-live.service。此入口直接调用 OKX 实盘交易接口，缺少密钥、运行环境或授权时拒绝运行。不会模拟成交或读取旧研究持仓。旧 V3 的 run、replay、download 仍是独立研究工具，禁止用于启动实盘。

## 安装和只读检查

Ubuntu 需要 Python 3.10+、python3-venv、可访问 OKX API 和 WebSocket。将部署包解压到独立目录。安装只写入 /opt/HunterV3Live、/etc/hunter-v3-live.conf 及独立 systemd 服务，保留非空配置，不会启动。

    sudo sh install-live.sh
    sudo nano /etc/hunter-v3-live.conf

按 live.example 填写。使用已更换且未公开的 OKX 凭证，限制交易权限和出口 IP，不开提现。TG_TOKEN 和 TG_CHAT_ID 可选。只读检查时 LIVE_CONFIRM 保持空白。

    sudo systemd-run --wait --pipe --collect -p DynamicUser=yes -p EnvironmentFile=/etc/hunter-v3-live.conf /opt/HunterV3Live/venv/bin/python -B /opt/HunterV3Live/v3.py check

账户需为合约模式、单向持仓，实际账户由密钥确定。检查要求空仓、无普通挂单及单向止损条件单。还需自行核对其他机器人和委托。ALL 模式逐个候选检查杠杆及规格，check 不提交订单，无法验证所有标的交易权限。

## 决策和风险

- V3_MODELS=A 默认使用首次点火即时突破。B 缩量回踩、C 二次加速、D 失败反转、E 资金流确认、F 动态止损。按需改为逗号列表，例如 B,C。A 与 F 信号同源，只应选择其中一个。E 依赖一小时 OI 和主动成交数据。各组都没有经过充分样本外验证。
- HUNTER_SYMBOLS=ALL 表示扫描池内允许符合条件的 USDT 永续。ETH,SOL 则只允许这两个。先按信号评分排序，同合约同向信号按配置顺序选一个，方向冲突跳过。账户共用一个仓位，单笔计划名义金额上限 HUNTER_MAX_USDT=20，风险预算 0.5%，回撤 8% 暂停。若盘口缺失、仅有补录数据或信号已跨分钟则跳过。实盘按当时盘口市价下单，可能发生滑点。不会按回放的假设开盘价记账。
- HUNTER_AUTO_LEVERAGE=1 允许在开仓前将目标逐仓杠杆改为 2 倍，HUNTER_LEVERAGE=2。初始止损随开仓提交，未核实保护时尝试只减仓退出并暂停。收盘移动保护依赖进程运行。回撤、断线和跳空可能造成实际损失超过计划。
- 换版前核对交易所、原版 TideQuant 及 V2。不可让其他程序同时操作同一账户。旧仓不会由新服务接管。不要在原机器人仍管理仓位时直接停止。确认空仓且无待处理订单后，停用旧服务（仅执行存在的服务）。独立服务启动前也会检查本机 market-hunter 和 hunter-v3。

    sudo systemctl disable --now hunter-v3
    sudo systemctl disable --now market-hunter

确认启用真实订单后，编辑 /etc/hunter-v3-live.conf 设 LIVE_CONFIRM=ENABLE_REAL_ORDERS，然后启动。

    sudo systemctl enable --now hunter-v3-live
    sudo journalctl -u hunter-v3-live -f

## 监控

    ssh -N -L 8787:127.0.0.1:8787 用户名@服务器地址

浏览器访问 http://127.0.0.1:8787 。看板应显示 OKX 实盘、账户核对、实盘仓位、订单和手续费。只监听本地，不要直接暴露公网。订单损益按交易所返回值展示，手续费单列，资金费及净收益以交易所账单为准。Telegram 观察消息、受理和实际成交是三种不同状态。

    sudo /opt/HunterV3Live/venv/bin/python /opt/HunterV3Live/v3.py status --db /var/lib/hunter-v3-live/account.sqlite3

账本实际文件追加 .live。命令显示最近快照，不代表即时查询。订单未确认时程序按原客户端编号核对，不重发开仓。出现未知订单、保护失败、持仓不一致时立即核对 OKX。不要删除账本、手动重发或切换回旧机器人。确认已无持仓、无挂单且没有未核对记录后才可人工恢复。

    sudo systemctl stop hunter-v3-live
    sudo systemd-run --wait --pipe --collect -p StateDirectory=hunter-v3-live -p DynamicUser=yes -p EnvironmentFile=/etc/hunter-v3-live.conf /opt/HunterV3Live/venv/bin/python -B /opt/HunterV3Live/v3.py resume --db /var/lib/hunter-v3-live/account.sqlite3
    sudo systemctl start hunter-v3-live

停止服务不会平仓或撤单。旧研究数据保留在 /var/lib/hunter-v3/，实盘不会导入其历史订单。
