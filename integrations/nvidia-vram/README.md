# blackwell0：显存最高温度并入原生 GPU

四张 RTX PRO 6000 Blackwell Max-Q 的显存温度现在显示在各自的原生 NVIDIA
显卡区域，紧接 `GPU Temp`，标签为 **显存最高温度（32 颗粒）**。
通道名称为 `GPU Temp Memory`，沿用原生显卡 UID，不再创建独立显存设备。

## 采集与校验

- `vram-reader.c` 通过驱动的只读 EXEC_REG_OPS 查询 GB202 的 GDDR7 颗粒。
  使用 card-info 中的设备 minor 打开 `/dev/nvidia*`，不把驱动内部序号当作 minor。
- `adapter.py` / `vram_core.py` 每 5 秒读取，按 PCI 地址对应 GPU，要求 32 个不同
  颗粒全部有效，取最大值。子进程超时 8 秒，数据超过 12 秒后不再输出。
- `/run/cc-nvidia-vram/status.json` 保存当前样本；它是运行时数据，不纳入版本库。
- 原生接入在 `coolercontrold/daemon/src/repositories/gpu/vram_snapshot.rs` 和
  `nvidia.rs`：重新校验 PCI、时效、全部颗粒和最大值后填充原生显卡温度。
- 当前保留采集器的 gRPC 接口用于诊断，但不登记独立设备插件，因此 Web 不重复显示。
- 不修改频率、功耗、风扇寄存器，也不把未确认的 VRM 温区作为温度。

底层接口不是 NVIDIA 的稳定公开 API，更新驱动后需重新验证。适配目标仅限
GB202、32 颗显存的当前硬件。GDDR7 颗粒温度按 2°C 步进解码。

## 构建与恢复

原生守护进程需要 Rust 1.95+、Node/npm 和上游要求的构建依赖：

```sh
cd coolercontrol-ui
npm ci
npm run build-daemon-ui
cd ../coolercontrold
cargo build --release --locked -p coolercontrold
```

采集器需要系统 C 编译器、`nvidia-smi`、`python3-grpcio`、`python3-protobuf`。
恢复整套 blackwell0 配置：

```sh
bash integrations/asus-bmc/scripts/restore-blackwell0.sh
sudo env COOLERCONTROL_DAEMON_BINARY="$PWD/coolercontrold/target/release/coolercontrold" \
  bash integrations/asus-bmc/scripts/restore-blackwell0.sh --apply
```

恢复脚本会先备份，再编译/安装只读采集器和指定的守护进程，并启用服务。
密码、TLS 私钥和登录状态由现有机器保留或另行配置。
不要把旧 APT 守护进程配上 `native-vram.conf` 使用：原生显存接入需要本仓库的新构建。

## 已验证

- 9 项 Python 测试：最大值、PCI 乱序、缺颗粒、重复颗粒、非法值、缺卡、
  重复 PCI、PCI 地址规范化、采集失败与过期清除。
- 8 项 Rust 快照测试、34 项原有 NVIDIA 回归测试全部通过。
- release 构建和配置检查通过。
- 实机四卡分别读取 32/32 颗粒，连续采样与重启后仍完整。
- Web 四张原生 GPU 的核心温度下方均显示显存最高温度，独立显存分组已移除。
- `coolercontrold`、`cc-nvidia-vram` 和 BMC 适配器运行正常，保留开机自启。

## 来源

底层协议与解码参考 MIT 许可的
[philipl/nvidia-gpu-sensors](https://github.com/philipl/nvidia-gpu-sensors)
（`54b39ac1fa669401bf5a65270ab776310abe4026`）；设备 minor 与打开完成等待参考
[VACInc/nvidia-gpu-sensors-beszel](https://github.com/VACInc/nvidia-gpu-sensors-beszel)
（`696f2c517f68f96d4a5c361137e3ff878466ac41`）。许可证保留在 `LICENSE.upstream`。
协议绑定复用仓库内现有的官方 custom-device 协议。
本机集成、恢复和测试由 OpenAI Codex 辅助完成。
