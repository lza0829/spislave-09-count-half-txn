# -*- coding: utf-8 -*-
"""跑 iverilog 仿真与 yosys 综合；解析节拍表与锁存告警。"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .catalog import DRILLS, FLOWS, INSTANCES, REGISTERS, SCENARIOS


@dataclass
class RunStats:
    sim_count: int = 0
    synth_count: int = 0
    drill_count: int = 0
    process_faults: int = 0
    last_sim_ms: float = 0.0
    last_synth_ms: float = 0.0
    history: list[dict[str, Any]] = field(default_factory=list)


def _hex8(value: str | int | None) -> int | None:
    if value is None:
        return None
    try:
        return int(str(value), 16)
    except ValueError:
        return None


class SpiWorkspace:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.rtl = self.root / "rtl"
        self.tb = self.root / "tb"
        self.synth_dir = self.root / "synth"
        self.stats = RunStats()
        self._last_sim: dict[str, Any] | None = None
        self._last_synth: dict[str, Any] | None = None
        self._last_runs: dict[str, dict[str, Any]] = {}
        self._last_drill: dict[str, Any] | None = None
        self._last_scn: str | None = None
        self._round: dict[str, Any] | None = None
        self._iverilog = shutil.which("iverilog")
        self._vvp = shutil.which("vvp")
        self._yosys = shutil.which("yosys")

    def catalog_view(self) -> dict[str, Any]:
        return {
            "实例": INSTANCES,
            "寄存器": REGISTERS,
            "剧本": SCENARIOS,
            "流程": FLOWS,
            "说明": "四套时序档与八格寄存器册可供试炼。",
        }

    def tool_status(self) -> dict[str, Any]:
        return {
            "仿真器": bool(self._iverilog and self._vvp),
            "综合器": bool(self._yosys),
            "说明": "缺工具时门闩记为未过，须在容器内安装工具链。",
        }

    def _parse_rows(self, log: str) -> list[dict[str, Any]]:
        rows = []
        pat = re.compile(
            r"ROW\s+(\d+)\s+mode=(\d+)\s+cs=(\d+)\s+sclk=(\d+)\s+mosi=(\d+)\s+miso=(\d+)\s+busy=(\d+)\s+"
            r"id=([0-9a-fA-F]+)\s+st=([0-9a-fA-F]+)\s+ct=([0-9a-fA-F]+)\s+da=([0-9a-fA-F]+)\s+"
            r"cn=([0-9a-fA-F]+)\s+fl=([0-9a-fA-F]+)\s+sh=([0-9a-fA-F]+)\s+ve=([0-9a-fA-F]+)"
        )
        for m in pat.finditer(log):
            rows.append(
                {
                    "节拍": int(m.group(1)),
                    "时序档": int(m.group(2)),
                    "片选": "释放" if m.group(3) == "1" else "选中",
                    "时钟": m.group(4),
                    "串入": m.group(5),
                    "串出": m.group(6),
                    "忙": "是" if m.group(7) == "1" else "否",
                    "身份": m.group(8).upper(),
                    "状态": m.group(9).upper(),
                    "控制": m.group(10).upper(),
                    "数据": m.group(11).upper(),
                    "计数": m.group(12).upper(),
                    "标志": m.group(13).upper(),
                    "影子": m.group(14).upper(),
                    "版本": m.group(15).upper(),
                }
            )
        return rows

    def _parse_scenario(self, log: str) -> dict[str, Any]:
        """解析剧本台的收口行：剧本笔数、仿真记录笔数、墙面计数三处对齐。"""
        out: dict[str, Any] = {}
        m = re.search(
            r"SCRIPT script=(\S+) name=(\S+) complete=(\d+) sim_complete=(\d+) half=(\d+) "
            r"start=([0-9a-fA-F]+) final=([0-9a-fA-F]+) delta=(\d+) expected_delta=(\d+) "
            r"flags=([0-9a-fA-F]+) fail=(\d+)",
            log,
        )
        if m:
            out = {
                "剧本": m.group(2),
                "完整笔数": int(m.group(3)),
                "仿真记录笔数": int(m.group(4)),
                "半截笔数": int(m.group(5)),
                "起始计数": int(m.group(6), 16),
                "末态计数": int(m.group(7), 16),
                "计数增量": int(m.group(8)),
                "期望增量": int(m.group(9)),
                "标志": m.group(10).upper(),
                "剧本失败": int(m.group(11)),
            }
        m2 = re.search(
            r"SCRIPT script=(\S+) name=(\S+) complete=(\d+) half=(\d+) isolation=(\d+) reset_to_zero=(\d+) fail=(\d+)",
            log,
        )
        if m2:
            out = {
                "剧本": m2.group(2),
                "完整笔数": int(m2.group(3)),
                "半截笔数": int(m2.group(4)),
                "邻档隔离": bool(int(m2.group(5))),
                "复位回零": bool(int(m2.group(6))),
                "剧本失败": int(m2.group(7)),
            }
        m3 = re.search(r"RESET script=(\S+) count=([0-9a-fA-F]+)", log)
        if m3 and "复位计数" not in out:
            out["复位计数"] = int(m3.group(2), 16)
        fails = [int(x) for x in re.findall(r"FAIL count=(\d+)", log)]
        # 以脚本汇总行为准；负例剧本本身就应红
        script_fail = out.get("剧本失败")
        if script_fail is None and fails:
            script_fail = fails[-1]
        out["剧本失败"] = int(script_fail or 0)
        out["通过"] = out["剧本失败"] == 0
        return out

    def _alignment(self, code: str, parsed: dict[str, Any]) -> bool:
        """三处对齐口径：完整笔数、仿真记录笔数、计数增量同轮相等。

        回绕剧本按位宽取模核；邻档剧本按隔离与复位回零核。
        """
        if parsed.get("剧本失败", 1) != 0:
            return False
        if code == "lin":
            return bool(parsed.get("邻档隔离")) and bool(parsed.get("复位回零"))
        complete = parsed.get("完整笔数")
        sim_complete = parsed.get("仿真记录笔数")
        delta = parsed.get("计数增量")
        if complete is None or sim_complete is None or delta is None:
            return False
        if code == "wrap":
            return sim_complete == complete and delta == (complete % 256)
        return complete == sim_complete == delta

    def run_scenario(self, code: str) -> dict[str, Any]:
        meta = next((s for s in SCENARIOS if s["编号"] == code), None)
        if not meta:
            raise ValueError(f"未知剧本 {code}")
        t0 = time.perf_counter()
        out: dict[str, Any]
        log = ""
        if not (self._iverilog and self._vvp):
            self.stats.process_faults += 1
            self.stats.sim_count += 1
            ms = (time.perf_counter() - t0) * 1000
            self.stats.last_sim_ms = ms
            out = {
                "剧本": code,
                "通过": False,
                "失败条数": 1,
                "耗时毫秒": round(ms, 2),
                "日志摘要": "未找到仿真器，无法跑剧本",
                "节拍": [],
                "三处对齐": False,
            }
            self._last_runs[code] = out
            self._last_sim = {**out}
            return out

        with tempfile.TemporaryDirectory(prefix="spislave-scn-") as td:
            out_vvp = Path(td) / "scn.vvp"
            cmd_c = [
                self._iverilog,
                "-g2012",
                "-o",
                str(out_vvp),
                str(self.rtl / "spi_slave.v"),
                str(self.rtl / "spi_slave_top.v"),
                str(self.tb / "tb_scenarios.v"),
            ]
            try:
                c = subprocess.run(cmd_c, capture_output=True, text=True, timeout=120)
                if c.returncode != 0:
                    raise RuntimeError((c.stdout or "") + (c.stderr or ""))
                r = subprocess.run(
                    [self._vvp, str(out_vvp), f"+script={code}", "+quiet=0"],
                    capture_output=True,
                    text=True,
                    timeout=120,
                )
                log = (r.stdout or "") + (r.stderr or "")
            except Exception as ex:  # noqa: BLE001
                self.stats.process_faults += 1
                self.stats.sim_count += 1
                ms = (time.perf_counter() - t0) * 1000
                self.stats.last_sim_ms = ms
                out = {
                    "剧本": code,
                    "通过": False,
                    "失败条数": 1,
                    "耗时毫秒": round(ms, 2),
                    "日志摘要": f"剧本仿真异常: {ex}",
                    "节拍": [],
                    "三处对齐": False,
                }
                self._last_runs[code] = out
                self._last_sim = {**out}
                return out

        parsed = self._parse_scenario(log)
        ms = (time.perf_counter() - t0) * 1000
        self.stats.last_sim_ms = ms
        self.stats.sim_count += 1
        rows = self._parse_rows(log)
        last = rows[-1] if rows else None
        threeway = self._alignment(code, parsed)
        out = {
            **parsed,
            "剧本": code,
            "剧本名": meta["剧本"],
            "序列": meta["序列"],
            "通过": bool(parsed.get("通过")) and threeway,
            "失败条数": 0 if (parsed.get("通过") and threeway) else max(1, int(parsed.get("剧本失败") or 0)),
            "耗时毫秒": round(ms, 2),
            "节拍": rows,
            "末态数据": last["数据"] if last else None,
            "末态身份": last["身份"] if last else None,
            "末态标志": last["标志"] if last else None,
            "末态忙": last["忙"] if last else None,
            "末态控制": last["控制"] if last else None,
            "末态计数": last["计数"] if last else None,
            "节拍末计数": last["计数"] if last else None,
            "末态影子": last["影子"] if last else None,
            "末态版本": last["版本"] if last else None,
            "日志摘要": "剧本三处对齐" if threeway else "剧本计数未对齐",
            "三处对齐": threeway,
            "日志原文": log,
        }
        self._last_runs[code] = out
        self._last_scn = code
        if self._round is not None and not out.get("通过"):
            # 失败轮次的计数增量不得进入本轮结论
            self._round.setdefault("失败轮次", []).append(
                {"剧本": code, "计数增量": out.get("计数增量")}
            )
        # 剧本台的末态同时进入寄存墙/对谈席的同一轮读数
        self._last_sim = {**out}
        self.stats.history.append(
            {
                "时间": time.strftime("%Y-%m-%d %H:%M:%S"),
                "动作": f"剧本{code}",
                "耗时毫秒": round(ms, 2),
                "结果": "通过" if out["通过"] else "未过",
            }
        )
        return out


    def run_sim(self) -> dict[str, Any]:
        t0 = time.perf_counter()
        if not (self._iverilog and self._vvp):
            self.stats.process_faults += 1
            self.stats.sim_count += 1
            ms = (time.perf_counter() - t0) * 1000
            self.stats.last_sim_ms = ms
            out = {
                "通过": False,
                "失败条数": 1,
                "耗时毫秒": round(ms, 2),
                "节拍": [],
                "日志摘要": "未找到仿真器，无法跑波形对拍",
                "末态数据": None,
                "末态身份": None,
                "末态标志": None,
                "末态忙": None,
            }
            self._last_sim = out
            self.stats.history.append({"时间": time.strftime("%Y-%m-%d %H:%M:%S"), "动作": "仿真", "结果": "未过"})
            return out

        with tempfile.TemporaryDirectory(prefix="spislave-sim-") as td:
            out_vvp = Path(td) / "tb.vvp"
            cmd_c = [
                self._iverilog,
                "-g2012",
                "-o",
                str(out_vvp),
                str(self.rtl / "spi_slave.v"),
                str(self.rtl / "spi_slave_top.v"),
                str(self.tb / "tb_spi_slave.v"),
            ]
            try:
                c = subprocess.run(cmd_c, capture_output=True, text=True, timeout=120)
                if c.returncode != 0:
                    raise RuntimeError((c.stdout or "") + (c.stderr or ""))
                r = subprocess.run([self._vvp, str(out_vvp)], capture_output=True, text=True, timeout=120)
                log = (r.stdout or "") + (r.stderr or "")
            except Exception as ex:  # noqa: BLE001
                self.stats.process_faults += 1
                ms = (time.perf_counter() - t0) * 1000
                self.stats.last_sim_ms = ms
                self.stats.sim_count += 1
                out = {
                    "通过": False,
                    "失败条数": 1,
                    "耗时毫秒": round(ms, 2),
                    "节拍": [],
                    "日志摘要": f"仿真异常: {ex}",
                    "末态数据": None,
                    "末态身份": None,
                    "末态标志": None,
                    "末态忙": None,
                }
                self._last_sim = out
                return out

        rows = self._parse_rows(log)
        fail_n = 0
        mfail = re.search(r"FAIL\s+count=(\d+)", log)
        if mfail:
            fail_n = int(mfail.group(1))
        elif "PASS all" not in log:
            fail_n = max(1, len(re.findall(r"^FAIL", log, re.M)))
        last = rows[-1] if rows else None
        ms = (time.perf_counter() - t0) * 1000
        self.stats.last_sim_ms = ms
        self.stats.sim_count += 1
        out = {
            "通过": fail_n == 0 and bool(rows),
            "失败条数": fail_n,
            "耗时毫秒": round(ms, 2),
            "节拍": rows,
            "日志摘要": "仿真通过" if fail_n == 0 else f"仿真未过，失败 {fail_n} 条",
            "末态数据": last["数据"] if last else None,
            "末态身份": last["身份"] if last else None,
            "末态标志": last["标志"] if last else None,
            "末态忙": last["忙"] if last else None,
            "末态控制": last["控制"] if last else None,
            "末态计数": last["计数"] if last else None,
            "节拍末计数": last["计数"] if last else None,
            "末态影子": last["影子"] if last else None,
            "末态版本": last["版本"] if last else None,
        }
        self._last_sim = out
        self.stats.history.append(
            {
                "时间": time.strftime("%Y-%m-%d %H:%M:%S"),
                "动作": "仿真",
                "耗时毫秒": round(ms, 2),
                "结果": "通过" if out["通过"] else "未过",
            }
        )
        return out

    def run_synth(self) -> dict[str, Any]:
        t0 = time.perf_counter()
        if not self._yosys:
            self.stats.process_faults += 1
            self.stats.synth_count += 1
            ms = (time.perf_counter() - t0) * 1000
            self.stats.last_synth_ms = ms
            out = {
                "通过": False,
                "锁存告警": 1,
                "耗时毫秒": round(ms, 2),
                "说明": "未找到综合器，无法检查锁存",
            }
            self._last_synth = out
            return out

        script = f"""
read_verilog {self.rtl / 'spi_slave.v'} {self.rtl / 'spi_slave_top.v'}
hierarchy -check -top spi_slave_top
proc; opt
synth -top spi_slave_top
stat
"""
        try:
            r = subprocess.run(
                [self._yosys, "-Q", "-p", script],
                capture_output=True,
                text=True,
                timeout=180,
                cwd=str(self.root),
            )
            log = (r.stdout or "") + (r.stderr or "")
        except Exception as ex:  # noqa: BLE001
            self.stats.process_faults += 1
            ms = (time.perf_counter() - t0) * 1000
            self.stats.last_synth_ms = ms
            self.stats.synth_count += 1
            out = {"通过": False, "锁存告警": 1, "耗时毫秒": round(ms, 2), "说明": f"综合异常: {ex}"}
            self._last_synth = out
            return out

        latch_hits = len(re.findall(r"inferred latch", log, re.I))
        latch_hits += len(re.findall(r"\$_DLATCH", log))
        ms = (time.perf_counter() - t0) * 1000
        self.stats.last_synth_ms = ms
        self.stats.synth_count += 1
        ok = r.returncode == 0 and latch_hits == 0
        out = {
            "通过": ok,
            "锁存告警": latch_hits,
            "耗时毫秒": round(ms, 2),
            "说明": "综合无锁存告警" if ok else f"综合未过或出现锁存告警 {latch_hits}",
        }
        self._last_synth = out
        self.stats.history.append(
            {
                "时间": time.strftime("%Y-%m-%d %H:%M:%S"),
                "动作": "综合",
                "耗时毫秒": round(ms, 2),
                "结果": "通过" if ok else "未过",
            }
        )
        return out

    def line_view(self) -> dict[str, Any]:
        sim = self._last_sim or self.run_scenario("jia")
        last_rows = sim.get("节拍") or []
        last = last_rows[-1] if last_rows else {}
        return {
            "片选": last.get("片选"),
            "时钟": last.get("时钟"),
            "串入": last.get("串入"),
            "串出": last.get("串出"),
            "忙": sim.get("末态忙") or last.get("忙"),
            "说明": "取最近一次仿真末态线电平；未跑过则先自动仿真。",
            "仿真通过": sim.get("通过"),
        }

    def regs_view(self) -> dict[str, Any]:
        sim = self._last_sim or self.run_scenario("jia")
        last_rows = sim.get("节拍") or []
        last = last_rows[-1] if last_rows else {}
        return {
            "身份": sim.get("末态身份"),
            "状态": last.get("状态"),
            "数据": sim.get("末态数据"),
            "控制": sim.get("末态控制"),
            "计数": sim.get("末态计数"),
            "标志": sim.get("末态标志"),
            "影子": sim.get("末态影子"),
            "版本": sim.get("末态版本"),
            "册": REGISTERS,
            "仿真通过": sim.get("通过"),
            "说明": "取最近一次仿真末态寄存器。",
        }

    def wave_view(self) -> dict[str, Any]:
        sim = self._last_sim or self.run_scenario("jia")
        last_rows = sim.get("节拍") or []
        last = last_rows[-1] if last_rows else {}
        dialogue = None
        if sim.get("剧本"):
            dialogue = sim.get("仿真记录笔数")
        return {
            "节拍": sim.get("节拍") or [],
            "摘要": sim.get("日志摘要"),
            "通过": sim.get("通过"),
            "对谈笔数": dialogue,
            "末态计数": sim.get("末态计数"),
            "末态数据": last.get("数据"),
        }

    def run_drill(self, code: str) -> dict[str, Any]:
        meta = next((d for d in DRILLS if d["编号"] == code), None)
        if not meta:
            raise ValueError(f"未知试炼 {code}")
        # 试炼是旁路核对，不得顶掉本轮剧本的末态读数：
        # 起跑前护住对谈席/寄存墙/摘要共用的同拍末态，核完再恢复
        keep_sim = self._last_sim
        keep_scn = self._last_scn
        # 计数类试炼走剧本台，其余走默认测试台；两者都记入同一轮读数
        if code in ("B09", "B13", "B14", "B15"):
            scn_code = {"B09": "jia", "B13": "lin", "B14": "bing", "B15": "wrap"}[code]
            sim = self._last_runs.get(scn_code) or self.run_scenario(scn_code)
        else:
            sim = self.run_sim()
        self.stats.drill_count += 1
        rows = sim.get("节拍") or []
        ok = False
        detail = ""
        if code == "B08":
            ok = bool(sim.get("通过"))
            detail = sim.get("日志摘要") or ""
        elif code == "B01":
            ok = any(r["身份"] == "A5" for r in rows)
            detail = "身份可见" if ok else "未见身份"
        elif code == "B02":
            ok = any(r["数据"] == "5C" for r in rows) or any(r["数据"] == "A0" for r in rows)
            detail = "写读数据可见" if ok else "未见数据写读"
        elif code == "B03":
            ok = any(r["数据"] == r["影子"] and r["数据"] not in ("00", None) for r in rows)
            detail = "影子跟随可见" if ok else "未见影子跟随"
        elif code == "B04":
            ok = any((int(r["标志"], 16) & 0x02) != 0 for r in rows if r.get("标志"))
            detail = "禁写标志可见" if ok else "未见禁写标志"
        elif code == "B05":
            # 半截交易：须见半截标志，且计数不得加
            flags_half = any((int(r["标志"], 16) & 0x01) != 0 for r in rows if r.get("标志"))
            scn_jia = self._last_runs.get("jia") or self.run_scenario("jia")
            no_add = scn_jia.get("计数增量") == scn_jia.get("完整笔数")
            ok = flags_half and bool(no_add)
            detail = "半截标志可见且计数未加" if ok else "半截标志缺失或半截误加计数"
        elif code == "B06":
            ok = any(r["数据"] == "00" and r["身份"] == "A5" for r in rows)
            detail = "复位清零可见" if ok else "未见复位清零"
        elif code == "B07":
            ok = any(r["控制"] in ("11", "22") for r in rows)
            detail = "控制写通可见" if ok else "未见控制写通"
        elif code == "B09":
            # 剧本甲：三处对齐（剧本笔数、仿真记录笔数、墙面增量）
            ok = bool(sim.get("三处对齐")) and bool(sim.get("通过"))
            detail = f"计数增量={sim.get('计数增量')} 完整笔数={sim.get('完整笔数')}"
        elif code == "B10":
            ok = any(r["版本"] == "31" for r in rows)
            detail = "版本可见" if ok else "未见版本"
        elif code == "B11":
            ok = any(r["控制"] == "22" for r in rows) and any(r["数据"] == "33" for r in rows)
            detail = "连续两笔可见" if ok else "未见连续两笔"
        elif code == "B12":
            ok = any(r["片选"] == "释放" and r["忙"] == "否" for r in rows)
            detail = "忙灯收口可见" if ok else "忙灯未收口"
        elif code == "B13":
            ok = bool(sim.get("邻档隔离")) and bool(sim.get("复位回零"))
            detail = "邻档隔离且复位回零" if ok else "邻档计数串档或复位未回零"
        elif code == "B14":
            ok = bool(sim.get("三处对齐")) and int(sim.get("计数增量") or 0) == 2
            detail = f"同窗两笔增量={sim.get('计数增量')}"
        elif code == "B15":
            ok = bool(sim.get("通过")) and int(sim.get("完整笔数") or 0) == 256
            detail = f"回绕笔数={sim.get('完整笔数')}"
        else:
            ok = bool(sim.get("通过"))
            detail = "整包仿真口径"
        passed = bool(ok) and int(sim.get("失败条数") or 0) == 0
        result = {
            "编号": code,
            "标题": meta["标题"],
            "核对通过": passed,
            "说明": detail,
            "耗时毫秒": sim.get("耗时毫秒"),
            "进程异常": 0,
        }
        if self._last_sim is not keep_sim:
            self._last_sim = keep_sim
            self._last_scn = keep_scn
        self._last_drill = result
        return result

    def run_all_drills(self) -> dict[str, Any]:
        t0 = time.perf_counter()
        rows = [self.run_drill(d["编号"]) for d in DRILLS]
        ms = (time.perf_counter() - t0) * 1000
        fails = sum(1 for r in rows if not r["核对通过"])
        return {
            "明细": rows,
            "未过条数": fails,
            "耗时毫秒": round(ms, 2),
            "进程异常合计": self.stats.process_faults,
            "整批通过": fails == 0,
        }

    # ---------- 轮次与流程：页面/接口同轮读数 ----------

    def _counters(self) -> dict[str, int]:
        return {
            "仿真": self.stats.sim_count,
            "综合": self.stats.synth_count,
            "试炼": self.stats.drill_count,
            "进程异常": self.stats.process_faults,
        }

    def _count_reading(self, code: str | None = None) -> dict[str, Any]:
        """同一轮读数：对谈笔数、墙面计数、摘要计数三处须相等。

        对谈笔数取最近一轮剧本收口的仿真记录笔数；墙面计数取同一末态的
        计数增量（起始计数回卷后）；摘要计数取导出摘要里的同一字段。
        三处都来自同一次仿真末态，不另起仿真轮次。
        """
        code = code or self._last_scn
        scn = self._last_runs.get(code) if code else None
        if scn is None:
            code = "jia"
            self.run_scenario(code)
            scn = self._last_runs.get(code) or {}
        dialogue = scn.get("仿真记录笔数")
        wall_raw = scn.get("末态计数")
        wall = _hex8(wall_raw)  # 墙面按十六进制串返回，转数值再比
        wave_raw = scn.get("节拍末计数")
        wave = _hex8(wave_raw)  # 节拍收口段末行的计数
        summary = scn.get("计数增量")
        start = scn.get("起始计数")
        # 剧本均从复位零起手；墙面/节拍/摘要三处应为同一数值
        return {
            "对谈笔数": dialogue,
            "墙面计数": wall_raw,
            "节拍末计数": wave_raw,
            "摘要计数": summary,
            "起始计数": start,
            "相等": (
                dialogue is not None
                and wall is not None
                and wave is not None
                and summary is not None
                and start == 0
                and dialogue == wall == wave == summary
            ),
            "剧本": scn.get("剧本"),
        }

    def open_round(self) -> dict[str, Any]:
        before = self._counters()
        self._round = {
            "开轮": before,
            "时间": time.strftime("%Y-%m-%d %H:%M:%S"),
            "剧本结果": {},
        }
        return {"开轮前": before, "时间": self._round["时间"]}

    def round_view(self) -> dict[str, Any]:
        before = (self._round or {}).get("开轮") or {}
        now = self._counters()
        if not before:
            return {"开轮前": None, "当前": now, "收口": False, "说明": "尚未开轮。"}
        grew = all(now[k] > before.get(k, 0) for k in ("仿真", "综合", "试炼"))
        return {
            "开轮前": before,
            "当前": now,
            "仿真增长": now["仿真"] - before.get("仿真", 0),
            "综合增长": now["综合"] - before.get("综合", 0),
            "试炼增长": now["试炼"] - before.get("试炼", 0),
            "收口": grew,
            "说明": "运行灯上仿真、综合、试炼的次数都比开轮前多才收口。",
        }

    def _required_drills(self, batch: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """本轮必须出现的四项试炼：计数前进、半截抬片选、写数据读回、整包仿真收口。"""
        need = ["B09", "B05", "B02", "B08"]
        if batch:
            rows = [r for r in batch.get("明细") or [] if r["编号"] in need]
        else:
            rows = [self.run_drill(code) for code in need]
        return [
            {
                "编号": r["编号"],
                "标题": r["标题"],
                "核对通过": r["核对通过"],
                "说明": r["说明"],
            }
            for r in rows
        ]

    def run_flow(self, code: str) -> dict[str, Any]:
        meta = next((f for f in FLOWS if f["编号"] == code), None)
        if not meta:
            raise ValueError(f"未知流程 {code}")
        steps = meta["序列"].split("、")
        self.open_round()
        readings: list[dict[str, Any]] = []
        scn = meta["剧本"]
        page_reads: list[dict[str, Any]] = []
        batch = None
        for step in steps:
            if step == "仿真":
                res = self.run_scenario(scn)
                readings.append(
                    {
                        "步骤": step,
                        "结果": "通过" if res.get("通过") else "未过",
                        "计数增量": res.get("计数增量"),
                        "完整笔数": res.get("完整笔数"),
                        "三处对齐": res.get("三处对齐"),
                    }
                )
            elif step == "仿真重跑":
                # 剧本甲/乙下的复位后重跑：确认复位回零后才开新剧本
                res = self.run_scenario(scn)
                readings.append(
                    {
                        "步骤": step,
                        "结果": "通过" if res.get("通过") else "未过",
                        "复位计数": res.get("复位计数"),
                        "三处对齐": res.get("三处对齐"),
                    }
                )
            elif step == "综合":
                res = self.run_synth()
                readings.append(
                    {
                        "步骤": step,
                        "结果": "通过" if res.get("通过") else "未过",
                        "锁存告警": res.get("锁存告警"),
                    }
                )
            elif step == "对谈席":
                res = self.wave_view()
                readings.append(
                    {
                        "步骤": step,
                        "结果": "通过" if res.get("通过") else "未过",
                        "节拍行数": len(res.get("节拍") or []),
                        "摘要": res.get("摘要"),
                    }
                )
            elif step == "寄存墙":
                res = self.regs_view()
                readings.append(
                    {
                        "步骤": step,
                        "结果": "读取",
                        "计数": res.get("计数"),
                        "数据": res.get("数据"),
                        "控制": res.get("控制"),
                    }
                )
                page_reads.append(res)
            elif step == "导出":
                # 起手即导出时本轮尚未开跑：这份摘要只作开轮基线，
                # 收口后再按本轮剧本末态重导一份，与对谈/墙面同拍
                res = self.export_view(auto=False)
                baseline = not readings
                # 导出这一步只核摘要与本轮剧本同拍；综合门闩另在综合步核
                aligned = (
                    res.get("摘要剧本") == scn
                    and res.get("摘要计数") == (self._last_runs.get(scn) or {}).get("计数增量")
                )
                readings.append(
                    {
                        "步骤": step,
                        "结果": "基线" if baseline else ("通过" if aligned else "未过"),
                        "摘要计数": res.get("摘要计数"),
                        "剧本": res.get("摘要剧本"),
                        "开轮基线": baseline,
                        "摘要同拍": aligned,
                    }
                )
            elif step == "试炼单":
                # 试炼会另起仿真轮次；先记住本轮剧本末态，跑完再恢复，
                # 免得试炼台的末态把对谈席/寄存墙/摘要的同拍读数顶掉
                keep_sim = self._last_sim
                keep_scn = self._last_scn
                res = self.run_all_drills()
                self._last_sim = keep_sim
                self._last_scn = keep_scn
                batch = res
                readings.append(
                    {
                        "步骤": step,
                        "结果": "通过" if res.get("整批通过") else "未过",
                        "未过条数": res.get("未过条数"),
                    }
                )
            else:
                raise ValueError(f"未知步骤 {step}")
        scn_res = self._last_runs.get(scn) or {}
        # 四项必现试炼：本轮记录里都要出现且都要过。
        # 试炼会另起仿真轮次，先护住本轮剧本末态，跑完再恢复同拍读数
        keep_sim = self._last_sim
        keep_scn = self._last_scn
        required = self._required_drills(batch)
        required_ok = all(r["核对通过"] for r in required)
        if self._last_sim is not keep_sim:
            self._last_sim = keep_sim
            self._last_scn = keep_scn
        # 负例：本轮内跑一轮注定失败的仿真（neg），其增量只列账、不入账
        keep_sim = self._last_sim
        keep_scn = self._last_scn
        neg = self.run_scenario("neg")
        self._last_sim = keep_sim
        self._last_scn = keep_scn
        failed_runs = (self._round or {}).get("失败轮次") or []
        same_round = (
            scn_res.get("三处对齐")
            and all(p.get("计数") == scn_res.get("末态计数") for p in page_reads if page_reads)
            if page_reads
            else bool(scn_res.get("三处对齐"))
        )
        # 收口后按同一轮剧本末态重导摘要，摘要计数须与对谈/墙面/节拍同拍
        final_export = self.export_view(auto=False)
        out = {
            "编号": code,
            "名称": meta["名称"],
            "起手": meta["起手"],
            "序列": steps,
            "剧本": scn,
            "步骤读数": readings,
            "必现试炼": required,
            "必现试炼齐": required_ok,
            "必现试炼序号": [r["编号"] for r in required],
            "计数结论": {
                "完整笔数": scn_res.get("完整笔数"),
                "仿真记录笔数": scn_res.get("仿真记录笔数"),
                "计数增量": scn_res.get("计数增量"),
                "三处对齐": scn_res.get("三处对齐"),
            },
            "同轮可核": bool(same_round),
            "计数三处": self._count_reading(scn),
            "摘要": {
                "整包通过": final_export.get("整包通过"),
                "摘要计数": final_export.get("摘要计数"),
                "剧本": final_export.get("摘要剧本"),
            },
            "负例核": {
                # 负例：本轮内跑一轮注定失败的仿真（neg），其增量只列账、不入账
                "负例剧本": "neg",
                "负例通过": bool(neg.get("通过")),
                "负例计数增量": neg.get("计数增量"),
                "失败轮次": failed_runs,
                "失败轮次增量合计": sum(
                    int(f.get("计数增量") or 0) for f in failed_runs
                ),
                "本轮计入增量": scn_res.get("计数增量"),
                "通过": (not bool(neg.get("通过")))
                and bool(scn_res.get("通过"))
                and scn_res.get("计数增量") == scn_res.get("完整笔数"),
                "说明": "失败仿真轮次的计数增量不得算进本轮结论；本轮增量只取本剧本完整笔数。",
            },
            "运行灯": self.round_view(),
        }
        out["收口"] = (
            bool(out["运行灯"]["收口"])
            and out["同轮可核"]
            and required_ok
            and bool(out["计数三处"]["相等"])
            and bool(out["负例核"]["通过"])
            and out["摘要"]["摘要计数"] == scn_res.get("计数增量")
        )
        if self._round is not None:
            self._round["剧本结果"][scn] = out["计数结论"]
        return out

    def export_view(self, auto: bool = True) -> dict[str, Any]:
        if auto:
            if self._last_sim is None:
                self.run_scenario("jia")
            if self._last_synth is None:
                self.run_synth()
        sim = self._last_sim or {}
        synth = self._last_synth or {}
        gates = self._gates_view()
        scn = self._last_runs.get(self._last_scn) if self._last_scn else {}
        count_line = (
            f"计数：完整笔数 {scn.get('完整笔数')} · 仿真记录笔数 {scn.get('仿真记录笔数')} · "
            f"墙面增量 {scn.get('计数增量')} · 三处对齐 {'是' if scn.get('三处对齐') else '否'}"
            if scn
            else "计数：尚无剧本读数"
        )
        lines = [
            "片从 · 片况摘要",
            f"时间：{time.strftime('%Y-%m-%d %H:%M:%S')}",
            f"仿真：{'通过' if sim.get('通过') else '未过'} · 失败 {sim.get('失败条数')}",
            count_line,
            f"末态身份：{sim.get('末态身份')} · 数据：{sim.get('末态数据')} · 标志：{sim.get('末态标志')}",
            f"综合：{'通过' if synth.get('通过') else '未过'} · 锁存告警 {synth.get('锁存告警')}",
            "门闩：",
        ]
        for name, g in gates.items():
            lines.append(f"- {name}：{'过' if g['通过'] else '未过'} · {g['说明']}")
        lines.append("剧本：")
        for s in SCENARIOS:
            res = self._last_runs.get(s["编号"]) or {}
            lines.append(
                f"- 〔{s['编号']}〕{s['剧本']} · 完整 {s['完整笔数']} · "
                f"读数 {'通过' if res.get('通过') else '未跑或未过'}"
            )
        lines.append("实例：")
        for inst in INSTANCES:
            lines.append(
                f"- 〔{inst['编号']}〕{inst['片名']} · {inst['时钟极性']}/{inst['采样相位']}"
            )
        text = "\n".join(lines)
        return {
            "标题": "片况摘要",
            "正文": text,
            "行": [{"内容": ln} for ln in lines],
            "整包通过": all(g["通过"] for g in gates.values()) and bool(scn.get("三处对齐")),
            "摘要计数": scn.get("计数增量"),
            "摘要剧本": scn.get("剧本"),
        }

    def _gates_view(self) -> dict[str, Any]:
        sim = self._last_sim or {}
        synth = self._last_synth or {}
        faults = self.stats.process_faults
        sim_ms = float(sim.get("耗时毫秒") or 0)
        synth_ms = float(synth.get("耗时毫秒") or 0)
        latch = int(synth.get("锁存告警") or 0)
        return {
            "进程异常": {"通过": faults == 0, "实际": faults, "上限": 0, "说明": "仿真/综合不得异常退出"},
            "仿真对拍": {
                "通过": bool(sim.get("通过")) and int(sim.get("失败条数") or 0) == 0,
                "实际": int(sim.get("失败条数") or 0),
                "上限": 0,
                "说明": "波形节拍与期望寄存器须一致；失败轮次不得计入计数增量",
            },
            "锁存告警": {
                "通过": latch == 0 and bool(synth.get("通过")),
                "实际": latch,
                "上限": 0,
                "说明": "综合不得推断锁存",
            },
            "仿真耗时": {
                "通过": sim_ms <= float(os.environ.get("仿真耗时上限毫秒") or 15000),
                "实际毫秒": round(sim_ms, 2),
                "上限毫秒": float(os.environ.get("仿真耗时上限毫秒") or 15000),
                "说明": "单次仿真耗时",
            },
            "综合耗时": {
                "通过": synth_ms <= float(os.environ.get("综合耗时上限毫秒") or 30000),
                "实际毫秒": round(synth_ms, 2),
                "上限毫秒": float(os.environ.get("综合耗时上限毫秒") or 30000),
                "说明": "单次综合耗时",
            },
        }
