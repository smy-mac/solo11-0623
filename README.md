# Predictive Tile Container

本项目把自上而下的 8 位灰度或交错 RGB 栅格写成可定位读取的无损容器。使用 Python 3.11 标准库，依赖 POSIX 文件锁和文件同步。运行命令时从仓库根目录启动。

```sh
python3 -B -m predictive_tile_container encode pixels.raw --width 257 --height 193 --mode rgb8 --output image.ptil
python3 -B -m predictive_tile_container verify image.ptil
python3 -B -m predictive_tile_container decode image.ptil --output copy.raw
python3 -B -m predictive_tile_container tile image.ptil --x 8 --y 6 --output last.raw
python3 -B -m predictive_tile_container update image.ptil --x 246 --y 190 --width 11 --height 3 --patch patch.raw --output image-v2.ptil
```

`encode` 可用 `--stride` 指定含任意行尾填充的输入行长，默认 `width × channels`。原始流必须恰为 `stride × height` 字节并到达 EOF。输出像素紧密排列。`encode`、`decode`、`verify` 可以用 `-` 表示 stdin。`tile` 接受读取期间保持稳定的普通文件。成功摘要在 stdout，错误类别和适用的字节位置在 stderr。`--timeout` 可将每次操作的默认 60 秒期限收紧。

`update` 把矩形补片写进已归档容器并发布新版本。矩形用从零开始的像素左上角 `--x --y` 和正整数宽高 `--width --height` 表示，必须完整落在图内。`--patch` 指向操作期间保持稳定的普通文件，内容为原图模式下 `width × height × channels` 字节的紧密行序像素，短一字节或多一字节都会被拒绝（`patch-truncated` 或 `patch-trailing`，偏移相对补片；矩形非法报 `rectangle`，补片非普通文件报 `patch-file`，均可与原件错误区分）。原件先通过与 `verify` 相同的全量验证，任何无法通过的原件都会被拒绝，错误类别和零基字节偏移与 `verify` 一致，即使坏块会被补片完全覆盖。新版本的尺寸和模式沿用原图：矩形内逐像素等于补片，矩形外逐像素等于原图；完全未碰到的块，其记录从记录头到 CRC 与原件逐字节一致，包括第三方写入的合法原样记录。产物可继续用 `verify`、`decode`、`tile` 和 `update` 处理。目标必须与两份输入指向不同文件。

## Python 接口与资源边界

- `encode(iterable_of_chunks, writer, width, height, mode, stride=None, *, limits, end)` 接受分块可迭代对象和二进制写入器。返回紧密像素摘要及容器字节数。短写继续从实际进度开始。
- `Decoder(receiver, *, limits, end)` 的 `feed(bytes)` 接收任意边界的输入。同步 `receiver(tx, ty, width, height, raw)` 在当前块展开长度和 CRC 验证后调用，返回前不会解析下一块。回调收到的结果在 `finish()` 前为暂定。`finish()` 表示 EOF 并返回全图紧密行序摘要。失败后调用 `reset(receiver, end=...)` 开始新会话，省略回调会解除旧绑定。实例禁止重入，多个实例可独立交错使用。
- `decode(reader, writer=None, *, limits, end)` 从二进制流分块全验，可选写出行序像素。直接使用库写入器时，调用方负责在全验成功后提交。`read_tile(reader, tx, ty, *, limits, end)` 返回块字节和局部摘要。使用无缓冲文件读取器可把实际读取请求限制在头、尾、目录和目标块。
- `update(reader, writer, rectangle, patch, *, limits, end)` 先对 `reader` 的原件做与 `decode` 相同的全量验证，再把 `(x, y, width, height)` 矩形替换为 `patch` 流中恰好的紧密行序像素，向 `writer` 写出新容器。未碰到的块记录逐字节复制，被矩形碰到的块重编码。返回新摘要、`frame_bytes` 和块计数。

`Limits` 的默认限制为宽高各 4096，含填充输入 `raw` 和紧密 `expanded` 各 16 MiB，`stride` 16 KiB，`tiles` 16384，`frame` 20 MiB，`directory` 1 MiB，`payload` 9 KiB，`chunk` 64 KiB。各字段可独立收紧。输入和输出的读写越界或无进展会报错。上层可用 `end` 提供更早的 `time.monotonic()` 绝对期限。库在有界工作单元之间检查期限，调用方提供的阻塞读写或回调由调用方监督。验证程序使用进程硬期限、强杀和回收覆盖阻塞路径。

编码和全验的行缓冲最多 `32 × width × channels` 字节，编码另保留一行以内的有效像素或填充临时件。目录由维度构造，默认几何上限下最多 `128 × 12 + 16384 × 16 = 263680` 字节。全验的目录交接可能短时同时持有原始缓冲与不可变副本。位置表最多 16384 个二元组，每项含两个 Python 整数，另有列表槽位，实际堆占用随解释器而异。块像素最多 3072 字节，包负载最多 9216 字节，编解码持有少量当前块的残差、负载和像素副本。分块 I/O 不超过 `chunk`。接收器或写入器自行持有的结果由调用方管理。更新在内存中持有原件字节、紧密像素和新容器摘要状态，私有磁盘暂存只有发布暂存文件，其逻辑长度峰值等于新容器字节数（结果中的 `staged_bytes`），单次读写请求不超过 `chunk`。

## 发布与重跑

输出父目录须受调用方控制，并使用支持原子替换和文件及目录 `fsync` 的本地文件系统。`.ptil-v1-` 前缀保留给每目标的锁文件和私有暂存目录。锁文件保持稳定身份，多个合作进程在同一锁上竞争，忙时立即失败。符号链接、非普通目标和输入文件别名会被拒绝。持锁后回收同目标、私有且符合工具命名和类型的暂存文件，从头重新处理。重跑时使用相同的输出文件名拼写。

编码回读暂存容器，执行完整解码并核对像素摘要。解码和局部读取先完成各自验证，再分块回读暂存像素核对长度及摘要。随后同步暂存文件、原子替换并同步父目录。替换前失败保留旧字节。`commit-unconfirmed` 表示替换已执行而父目录同步失败。此时可用 `verify` 核对容器摘要，或将原始像素输出的长度和 SHA-256 与预期核对，再决定是否重跑。实际 SIGKILL 测试覆盖同步暂存完成、替换之前的进程中断。断电后的持久性取决于文件系统和存储设备的同步语义。

## 离线验证

```sh
python3 -B -m unittest discover -s tests
python3 -B tools/verify_baseline.py --report-dir /tmp/ptil-report
python3 -B tools/verify_update.py --report-dir /tmp/ptil-update-report
```

验证脚本在内存中编译 Python 源文件，运行完整测试和四轮双进程负载，并在末行输出 `systems-baseline-v1` JSON。完整测试及工作进程 stdout/stderr、退出状态、输入摘要和各轮值均写入 JSON。指定外部证据目录可另存报告及 SHA-256。标准报告末行也可由执行器直接持久捕获。运行工作区均在临时目录。执行机上的 RSS 由控制器使用 `wait4` 回收每个工作 PID 时取得。报告标明实际执行环境，目标 Runner 的绝对性能需在该环境单独测量。

更新回归 `tools/verify_update.py` 输出 `systems-update-v1` JSON：两个独立进程在各自工作目录更新固定样本并验证产物，包括 257×193 全零 RGB 小空间样本（块 `(2, 0)` 为合法原样记录）、仅损坏末尾全容器摘要的拒绝变体，以及仓库种子 314159 的每进程六张灰度与 RGB 混合栅格，均做部分重叠的二次更新。预热一轮后实测三轮，以所有实测轮次的最大暂存值判定 8192 字节空间上限，并逐字节对照预期像素和未触及记录。

第三方实现所需布局见 [FORMAT.md](FORMAT.md)。
