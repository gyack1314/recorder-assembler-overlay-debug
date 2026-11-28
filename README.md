# 记录板汇编的布局松弛与调试映射

教学记录板的指令规格保存在目标文件。地址以字节计。短分支位移相对下一条指令。

区间为左闭右开的字节地址。目标规格中的 jmpShort 和 jmpLong 是同一个 jmp 源指令的两个编码。模拟器 mount 表示选择活页。保留地址由对应板卡单独声明。

## 本地资料

资料目录为 inputs。文本均采用 UTF-8。源文件保留研究组的记法，JSON 文件提供设备能力、演练数据或操作记录，具体文件可用资料清点命令查询。

## 本机运行

兼容 Python 3.11，仅使用标准库。清点工具检查资料完整性并列出来源文件。

```sh
python3 inventory.py inputs
python3 -m unittest discover -s tests -t . -v
```

## 汇编工具链（benchasm 包）

`benchasm` 把汇编源编译为可装载映像，并提供合成板卡模拟器与源码回溯：

| 模块 | 职责 |
| --- | --- |
| `model.py` | 读取板卡区域、短跳范围、对齐、overlay 组与固定地址承诺 |
| `parser.py` | 标签、局部别名、命名段、导入导出、`reserve`、常量池与 `pool align` |
| `linker.py` | 符号解析、段放置、短跳→长跳松弛、overlay 隔离与约束诊断 |
| `build.py` | 映像编码、构建清单（含行号表）与原子落盘 |
| `debugmap.py` | 断点重绑定（same/multi/unbound）与 PC→源码行回溯 |
| `simulator.py` | mount 换页、断点、单步、中断映射快照与安全返回 |
| `cli.py` | `layout` / `build` / `run` / `rebind` / `scenario` 命令入口 |

常用入口（均用 `-I` 隔离环境，路径作为参数传入；以脚本路径调用即可，
脚本会自行把工作区根加入模块搜索路径）：

```sh
# 1) 先查可用布局与重定位能力
python3 -I benchasm/cli.py layout inputs/targets/boards.json narrow

# 2) 汇编并生成映像清单；约束失败退出码 2，且不触碰旧映像
python3 -I benchasm/cli.py build --spec inputs/targets/boards.json \
  --root inputs --board wide \
  --source src/boot.s --source src/page.s --out build/wide.json

# 3) 端到端演练 debug.json：base/changed 成功、narrow 修订被拒并指出约束
python3 -I benchasm/cli.py scenario --spec inputs/targets/boards.json \
  --root inputs --session inputs/experiments/debug.json

# 4) 重编后重绑定源码断点（新旧清单需引用同一路径的源文件）
python3 -I benchasm/cli.py rebind --old build/base.json --new build/changed.json \
  --break src/page.s:4
```

### 关键语义

* **跳转松弛**：所有 `jmp` 先按短编码布局，位移相对下一条指令；超出板卡
  `short` 范围即升级为 4 字节长编码并重新布局，迭代单调收敛。
* **overlay 隔离**：`capture`/`calibrate` 共享 window 物理起点，各自独立判定容量；
  段间互跳在链接期直接拒绝。模拟器为每个备选页保留独立映像，mount 时换入物理 window。
* **固定承诺**：`irq`、`data_table` 等 pin 标签按声明地址反推段起点，重编不迁移；
  承诺与其他约束冲突时优先报错而非悄悄移动。
* **中断安全**：进入中断时快照当前 mount，返回时若页被切换则重载原页并恢复映射，
  避免把较早的映射误认成当前页。
* **断点身份**：以"段+助记符+操作数+段内序号"标识语义动作，与编码和地址无关；
  重编后报告 `same`（仍对应原动作）、`multi`（多个活动位置）或 `unbound`（无法命中）。
