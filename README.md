# API 优先级排队与突发额度庭

离线云原生 API 控制面模拟，裁定租户写请求的优先级、保障席位、突发借用、超时重试与完成回执。Python 3.11+ 标准库、SQLite，无真实网络代理和用量计费。

`priority` 管份额合同、动作成本及有期限的优先级例外；`queue` 管稳定请求身份、席位和执行租约；`budget` 管捐出份额、借用账本与归还回执。所有命令在 IMMEDIATE 事务中保存状态及原始裁决，重放逐业务表核对。

```sh
python -m flowcourt demo --db demo.sqlite
python -m flowcourt replay --db demo.sqlite
python -m unittest discover -s tests -v
```

三个入口各有 normal/failure fixture；`demo` 按优先级、排队、借用、故障顺序运行。测试使用独立临时库并打印本仓模块路径。业务时刻固定于样例，真实身份认证与网关集成超出边界。

The `layer` and `image` commands install small synthetic, in-database file trees. Layers have ordered puts, exact removals and opaque directory operations. `python -B -m flowcourt image --db lab.sqlite --fixture fixtures/image_opaque.json` demonstrates installation on two different bases, and `python -B -m flowcourt replay --db lab.sqlite` verifies the persistent images. Paths are model keys and do not touch the host file system.

## 离线分层更新包与保留清单

同一版代理要发给基础树不同的站点：更新后旧代理遗留文件必须消失，而各站自己的配置仍从原路径逐字节可读。

- `layer.publish` 逐条校验并保存**有序层指令**。除 `put`、`remove`、`opaque`（目录遮盖）外，新增 `scrub`：洗刷整个目录，但保留安装清单列出的本站路径。委托层（真实更新包）最多三条指令，超限在发布端即被拒绝，无法拆包绕过。
- 两类委托：`mandate:"base"` 把包绑定到授权基础树散列名单，名单外基础树一律拒收（老接收器路径，`fixtures/image_base-specific.json` 的三条指令包）；`mandate:"family"` 只绑定镜像家族，发行端看不到任何站点字节，同一包凭 `scrub` 与各站自己的保留清单逐站安装，包括此前未见过的北站（`fixtures/image_family.json`）。
- `image.install` 依次应用精确删除、目录遮盖/洗刷和写入，再登记实际树与散列。安装命令携带绑定**发起安装时基础树散列**的保留清单：清单文件按原路径逐字节核对，未列入的代理旧文件必须清除，目录外文件保持原字节；其他站点的同名文件、过期读取结果或包内常量都不能替代本站字节。清单与发布方必须替换的路径碰撞时返回 `retain_conflict` 且镜像不动；预检后发生本地改版时，旧输入被拒，须针对仍有效的基础树重新核对清单。
- `image.manifest` 从本站实际树生成授权清单；`image.local_edit` 模拟现场本地改版。失败或重复安装不会登记丢了本地配置的中间树，`install_confirmations` 与事件回执共同保证每站只确认一次完整更新、重放不重复推进修订。
- `store.act` 在同一 IMMEDIATE 事务内提交业务写入与事件回执；`store.replay` 重放全部事件并逐表（含实际树、散列与确认表）核对。

```sh
python -B -m flowcourt image --db lab.sqlite --fixture fixtures/image_family.json
python -B -m flowcourt replay --db lab.sqlite
```
