# Reproduce the example data · 复现示例数据

[English guide](../../../README.md) · [中文首页](../../../README.zh-CN.md)

[`magnetization.csv`](magnetization.csv) contains 60 simulated measurements from a two-dimensional Ising model. The chart uses the average of four runs at each of 15 temperatures. Each row records the reduced temperature (`temperature`), run number (`replica`) and time average of the absolute magnetization per spin (`mean_abs_m`).

[`spin.py`](spin.py) uses a periodic 32 × 32 lattice, nearest-neighbor coupling, an ordered initial state and checkerboard Metropolis updates. Each run has 1,000 warm-up sweeps followed by 2,000 measured sweeps. The random seed is 731. The three spin images show the last state of one run at each selected temperature. A single lattice size cannot establish the infinite-system critical temperature.

To regenerate the files in a separate directory, run the following commands in a POSIX shell from the repository root with Python 3 and NumPy installed. The example was generated with NumPy 2.5.3.

```sh
script="$PWD/docs/guide/ising/spin.py"
workdir=$(mktemp -d)
(cd "$workdir" && python3 "$script")
diff docs/guide/ising/magnetization.csv "$workdir/magnetization.csv"
```

The script writes the CSV and `snapshots.npy` in its working directory. Running it again replaces both files. The CSV alone is sufficient for the introductory prompt. To reproduce the spin images, supply the snapshots as well. The screenshots use prepared files, model responses and an illustrative execution history.

## 中文说明

[`magnetization.csv`](magnetization.csv) 来自二维伊辛模型的数值模拟。每行记录约化温度（`temperature`）、重复编号（`replica`）和每个自旋的绝对磁化强度时间平均值（`mean_abs_m`）。共 15 个温度点，每个温度模拟 4 次，曲线取这 4 次的平均值。

[`spin.py`](spin.py) 对 32 × 32 的周期晶格进行最近邻模拟。从有序状态开始，用棋盘式 Metropolis 方法更新。每次模拟预热 1,000 轮、采样 2,000 轮，随机种子为 731。三张自旋快照分别取自对应温度下一次模拟的末态。单一晶格尺寸无法确定无限系统的临界温度。

在装有 Python 3 和 NumPy 的环境中，在仓库根目录用 Bash 或 Zsh 运行上方命令即可复现。示例使用 NumPy 2.5.3。脚本在工作目录写入 CSV 和 `snapshots.npy`，再次运行会覆盖这两个文件。首页的入门提问只需要 CSV。要复现自旋快照，还需提供 `snapshots.npy`。截图中的文件、模型回复和执行记录均为演示预先准备。
