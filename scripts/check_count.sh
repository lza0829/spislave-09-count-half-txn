#!/usr/bin/env bash
# 片从 · 计数收口核对脚本
# 用法：bash scripts/check_count.sh
# 依赖工具链：iverilog / vvp / yosys（可用 OSS CAD Suite）
set -u

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT" || exit 1
OUT="${1:-evidence}"
mkdir -p "$OUT"

STAMP="$(date '+%Y-%m-%d %H:%M:%S')"
echo "时刻：$STAMP"

iverilog -g2012 -o /tmp/spislave_green.vvp \
    rtl/spi_slave.v rtl/spi_slave_top.v tb/tb_scenarios.v || exit 1
iverilog -g2012 -o /tmp/spislave_red.vvp \
    tb/red/spi_slave_red.v rtl/spi_slave_top.v tb/tb_scenarios.v || exit 1

{
    echo "# 红态：半截误加 / 完整少加"
    echo "# 时刻：$STAMP"
    echo "# RTL：tb/red/spi_slave_red.v（修复前快照）"
    for s in jia yi bing; do
        echo "## 剧本 $s"
        vvp /tmp/spislave_red.vvp +script=$s +quiet=1 | grep -E 'SCRIPT|SCENARIO|FAIL'
    done
} > "$OUT/red.log"

{
    echo "# 绿态：半截不加 / 完整各加一 / 连续两笔加二"
    echo "# 时刻：$STAMP"
    echo "# RTL：rtl/spi_slave.v（修复后）"
    for s in jia yi bing lin wrap neg; do
        echo "## 剧本 $s"
        vvp /tmp/spislave_green.vvp +script=$s +quiet=1 | grep -E 'SCRIPT|SCENARIO|FAIL'
    done
} > "$OUT/green.log"

# 整包仿真与综合夹门
iverilog -g2012 -o /tmp/spislave_tb.vvp \
    rtl/spi_slave.v rtl/spi_slave_top.v tb/tb_spi_slave.v || exit 1
{
    echo "# 整包仿真与综合"
    echo "# 时刻：$STAMP"
    vvp /tmp/spislave_tb.vvp | grep -E 'PASS|FAIL'
    yosys -Q -p "read_verilog rtl/spi_slave.v rtl/spi_slave_top.v; hierarchy -check -top spi_slave_top; proc; opt; synth -top spi_slave_top; stat" 2>&1 \
        | grep -cE 'inferred latch|\$_DLATCH' | sed 's/^/锁存告警：/'
} > "$OUT/synth.log"

echo "红态：$OUT/red.log"
echo "绿态：$OUT/green.log"
echo "综合：$OUT/synth.log"
