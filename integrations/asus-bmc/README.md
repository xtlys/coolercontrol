# ASUS BMC adapter / blackwell0

这是 blackwell0（ASUS Pro WS W890E-SAGE SE、BMC 2.01）的部署备份。
仓库根目录保留 CoolerControl **5.1.2** 上游完整源码；这里保存本机会话中实现的
Python BMC 适配器。它使用官方 device-service gRPC 协议，属于本机适配，
不是 CoolerControl 或 ASUS 官方驱动。

## 内容

- `src/`：从正在运行的 `/opt/cc-bmc-adapter` 提取的完整代码、协议绑定和测试。
- `proto/`：官方 Custom Device 0.2.1 的协议定义，来源提交
  `86927da3942be9241172724e02c58ab623df0e98`。
- `../../deployments/blackwell0/rootfs/`：当前系统配置，路径与系统根目录对应。
- `../../deployments/blackwell0/manifest.json`：版本、来源和每个部署文件的 SHA-256。
- `scripts/restore-blackwell0.sh`：默认只预览，显式 `--apply` 才恢复。

## 当前行为

- PUMP 对应 BMC `CPU_FAN`；显示占空比 × 0.8 后下发，最高实际 80%。
- PUMP 当前恢复受限默认曲线：20°C→20%、45°C→40%、65°C→70%、
  70°C→80%、100°C→80%（以上为实际下发值）。
- CHA_FAN2 是 12V 三针流量计，固定实际 100%，普通界面不能降低供电。
- 隐藏 9 个无转速数据的通道，保留明确的 0 RPM 读数。
- 监测 BMC 硬件告警、数据采集失败/过期及 CPU 高温。
- BMC 自动/手动模式由整板共享，曲线按控制区保存；不能当作独立模式开关。
- 设备状态通过 gRPC 接入 CoolerControl；读回验证失败会返回错误。

## 恢复

目标为同一台机器或完全相同的硬件/固件。先安装依赖：

```sh
sudo install -m644 deployments/blackwell0/rootfs/usr/share/keyrings/coolercontrol-archive-keyring.gpg /usr/share/keyrings/
sudo install -m644 deployments/blackwell0/rootfs/etc/apt/sources.list.d/coolercontrol.sources /etc/apt/sources.list.d/
sudo apt-get update
sudo apt-get install coolercontrold=5.1.2 ipmitool python3-grpcio python3-protobuf
```

检查恢复计划，然后显式应用：

```sh
bash integrations/asus-bmc/scripts/restore-blackwell0.sh
sudo bash integrations/asus-bmc/scripts/restore-blackwell0.sh --apply
```

该脚本在覆盖前将现有代码、配置备份到 `/opt/coolercontrol-restore-backup-*`。
它不会替换现有密码和 TLS 私钥。新机器首次启动会自行生成证书，并需设置管理密码。
本备份不包含密码、口令散列、私钥、访问令牌或登录会话。

## 验证

```sh
cd /opt/cc-bmc-adapter
sudo python3 -m unittest -v test_core
systemctl is-active cc-bmc-adapter coolercontrold
```

17 项隔离测试已通过；以前在实机做过小幅曲线调整/恢复、告警触发/恢复验证。
固件原始离散位图保留，不为未知的厂商位强行解释含义。流量计脉冲沿用 RPM
通道展示，未换算为 L/min。完整适配过程说明保留在 `src/README.md`。
