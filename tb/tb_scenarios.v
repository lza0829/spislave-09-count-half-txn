`timescale 1ns/1ps
// 剧本试炼台：完整/半截交易的计数收口核对
// 剧本选择：vvp out.vvp +script=jia|yi|lin|wrap|neg  附加 +quiet=1 可关节拍行
module tb_scenarios;
    reg clk = 0;
    reg rst_n = 0;
    reg [1:0] mode_sel = 0;
    reg cs_n = 1;
    reg sclk = 0;
    reg mosi = 0;
    wire miso;
    wire busy;
    wire [7:0] reg_id, reg_status, reg_ctrl, reg_data, reg_count, reg_flags, reg_shadow, reg_ver;

    always #5 clk = ~clk; // 100MHz 系统钟

    spi_slave_top dut (
        .clk(clk), .rst_n(rst_n), .mode_sel(mode_sel),
        .cs_n(cs_n), .sclk(sclk), .mosi(mosi), .miso(miso), .busy(busy),
        .reg_id(reg_id), .reg_status(reg_status), .reg_ctrl(reg_ctrl), .reg_data(reg_data),
        .reg_count(reg_count), .reg_flags(reg_flags), .reg_shadow(reg_shadow), .reg_ver(reg_ver)
    );

    integer cycle;
    integer fail;
    integer quiet;
    integer txn_n;      // 完整收口笔数（仿真侧按剧本记录）
    integer abort_n;    // 半截笔数
    integer wrap_step;  // 逐笔前进核对
    reg [7:0] rx;
    reg [7:0] cn_hold;  // 交易前计数
    reg [8*8-1:0] script;

    task sys_tick;
        begin
            @(posedge clk);
            #1;
            cycle = cycle + 1;
            if (!quiet)
                $display("ROW %0d mode=%0d cs=%0d sclk=%0d mosi=%0d miso=%0d busy=%0d id=%02h st=%02h ct=%02h da=%02h cn=%02h fl=%02h sh=%02h ve=%02h",
                    cycle, mode_sel, cs_n, sclk, mosi, miso, busy,
                    reg_id, reg_status, reg_ctrl, reg_data, reg_count, reg_flags, reg_shadow, reg_ver);
        end
    endtask

    // Mode0 专用节拍（jia/yi/neg 使用）：空闲时钟低
    task spi_byte_mode0;
        input [7:0] din;
        output [7:0] dout;
        integer b;
        begin
            dout = 8'h00;
            for (b = 7; b >= 0; b = b - 1) begin
                mosi = din[b];
                repeat (2) sys_tick;
                sclk = 1; // sample
                repeat (2) sys_tick;
                dout = {dout[6:0], miso};
                sclk = 0; // update
                repeat (2) sys_tick;
            end
        end
    endtask

    // 按当前时序档驱动的字节。CPOL 空闲电平，CPHA 决定采样落在有效沿还是回落沿
    task spi_byte_cur;
        input [7:0] din;
        output [7:0] dout;
        integer b;
        reg cpol;
        reg cpha;
        reg [7:0] acc;
        begin
            cpol = mode_sel[1];
            cpha = mode_sel[0];
            acc = 8'h00;
            for (b = 7; b >= 0; b = b - 1) begin
                mosi = din[b];
                repeat (2) sys_tick;
                sclk = ~cpol; // 有效沿
                repeat (2) sys_tick;
                if (cpha == 1'b0) acc = {acc[6:0], miso};
                sclk = cpol; // 回落沿
                repeat (2) sys_tick;
                if (cpha == 1'b1) acc = {acc[6:0], miso};
            end
            dout = acc;
        end
    endtask

    task do_reset;
        begin
            cs_n = 1;
            sclk = 0;
            mosi = 0;
            rst_n = 0;
            repeat (5) sys_tick;
            rst_n = 1;
            repeat (3) sys_tick;
        end
    endtask

    // 当前时序档的交易收口：CPHA=1 时末位采样在回落沿，需再补一个更新沿才收口
    task txn_close_cur;
        begin
            if (mode_sel[0] == 1'b1) begin
                sclk = ~mode_sel[1];
                repeat (2) sys_tick;
                sclk = mode_sel[1];
                repeat (2) sys_tick;
            end
            cs_n = 1;
            repeat (5) sys_tick;
            sclk = 0;
            mosi = 0;
        end
    endtask

    task settle;
        begin
            cs_n = 1;
            sclk = 0;
            mosi = 0;
            repeat (5) sys_tick;
        end
    endtask

    task log_complete;
        input [8*2-1:0] op;
        input [6:0] a;
        input [7:0] v;
        begin
            txn_n = txn_n + 1;
            $display("TXN script=%0s idx=%0d kind=complete op=%0s addr=%02h val=%02h cn0=%02h cn1=%02h",
                script, txn_n, op, a, v, cn_hold, reg_count);
            $display("CLOSE script=%0s idx=%0d cn=%02h addr=%02h val=%02h",
                script, txn_n, reg_count, a, v);
        end
    endtask

    task log_half;
        input [8*8-1:0] how;
        begin
            abort_n = abort_n + 1;
            $display("TXN script=%0s idx=%0d kind=half how=%0s cn0=%02h cn1=%02h flags=%02h",
                script, abort_n, how, cn_hold, reg_count, reg_flags);
            $display("ABORT script=%0s idx=%0d cn=%02h flags=%02h how=%0s",
                script, abort_n, reg_count, reg_flags, how);
        end
    endtask

    // ---------- Mode0 剧本用交易 ----------
    task full_write;
        input [6:0] a;
        input [7:0] v;
        reg [7:0] dummy;
        begin
            cn_hold = reg_count;
            cs_n = 0;
            repeat (3) sys_tick;
            spi_byte_mode0({1'b1, a}, dummy);
            spi_byte_mode0(v, dummy);
            settle;
            log_complete("wr", a, v);
            if (reg_count !== (cn_hold + 8'd1)) begin
                fail = fail + 1;
                $display("FAIL step op=write addr=%02h cn0=%02h cn1=%02h", a, cn_hold, reg_count);
            end
        end
    endtask

    task full_read;
        input [6:0] a;
        output [7:0] v;
        reg [7:0] dummy;
        begin
            cn_hold = reg_count;
            v = 8'h00;
            cs_n = 0;
            repeat (3) sys_tick;
            spi_byte_mode0({1'b0, a}, dummy);
            spi_byte_mode0(8'h00, v);
            settle;
            log_complete("rd", a, v);
            if (reg_count !== (cn_hold + 8'd1)) begin
                fail = fail + 1;
                $display("FAIL step op=read addr=%02h cn0=%02h cn1=%02h", a, cn_hold, reg_count);
            end
        end
    endtask

    // 半截：只发 3 个命令位就抬片选
    task half_cmd_only;
        input [7:0] dummy_a;
        integer b;
        reg [7:0] cmd;
        begin
            cn_hold = reg_count;
            cmd = {1'b1, dummy_a[6:0]};
            cs_n = 0;
            repeat (3) sys_tick;
            for (b = 7; b >= 5; b = b - 1) begin
                mosi = cmd[b];
                repeat (2) sys_tick;
                sclk = 1;
                repeat (2) sys_tick;
                sclk = 0;
                repeat (2) sys_tick;
            end
            settle;
            log_half("cmd3");
            if (reg_count !== cn_hold) begin
                fail = fail + 1;
                $display("FAIL half-add how=cmd3 cn0=%02h cn1=%02h", cn_hold, reg_count);
            end
            if ((reg_flags & 8'h01) == 0) begin
                fail = fail + 1;
                $display("FAIL half-flag how=cmd3 flags=%02h", reg_flags);
            end
        end
    endtask

    // 半截：命令完整，数据只发 7 位就抬片选
    task half_data_seven;
        input [6:0] a;
        input [7:0] v;
        reg [7:0] dummy;
        integer b;
        begin
            cn_hold = reg_count;
            cs_n = 0;
            repeat (3) sys_tick;
            spi_byte_mode0({1'b1, a}, dummy);
            for (b = 7; b >= 1; b = b - 1) begin
                mosi = v[b];
                repeat (2) sys_tick;
                sclk = 1;
                repeat (2) sys_tick;
                sclk = 0;
                repeat (2) sys_tick;
            end
            settle;
            log_half("data7");
            if (reg_count !== cn_hold) begin
                fail = fail + 1;
                $display("FAIL half-add how=data7 cn0=%02h cn1=%02h", cn_hold, reg_count);
            end
            if (reg_data === v) begin
                fail = fail + 1;
                $display("FAIL half-wrote how=data7 data=%02h", reg_data);
            end
        end
    endtask

    // 半截：16 个采样边都齐了，但收口更新边之前就抬片选
    task half_data_no_close;
        input [6:0] a;
        input [7:0] v;
        reg [7:0] dummy;
        integer b;
        begin
            cn_hold = reg_count;
            cs_n = 0;
            repeat (3) sys_tick;
            spi_byte_mode0({1'b1, a}, dummy);
            for (b = 7; b >= 0; b = b - 1) begin
                mosi = v[b];
                repeat (2) sys_tick;
                sclk = 1;
                repeat (2) sys_tick;
                if (b == 0) begin
                    cs_n = 1; // 收口更新边之前抬片选
                    repeat (3) sys_tick;
                    sclk = 0;
                    repeat (4) sys_tick;
                end else begin
                    sclk = 0;
                    repeat (2) sys_tick;
                end
            end
            mosi = 0;
            log_half("noclose");
            if (reg_count !== cn_hold) begin
                fail = fail + 1;
                $display("FAIL half-add how=noclose cn0=%02h cn1=%02h", cn_hold, reg_count);
            end
            if (reg_data === v) begin
                fail = fail + 1;
                $display("FAIL half-wrote how=noclose data=%02h", reg_data);
            end
            if ((reg_flags & 8'h01) == 0) begin
                fail = fail + 1;
                $display("FAIL half-flag how=noclose flags=%02h", reg_flags);
            end
        end
    endtask

    // 同一片选窗内连续两笔完整写：整窗只抬一次片选，两笔都须计数
    // 旧实现只认第一笔（完整少加）；修好后每笔 +1、合计 +2
    task same_window_two_writes;
        reg [7:0] dummy;
        reg [7:0] cn_mid;
        begin
            cn_hold = reg_count;
            cs_n = 0;
            repeat (3) sys_tick;
            spi_byte_mode0({1'b1, 7'h02}, dummy);
            spi_byte_mode0(8'hA1, dummy);
            repeat (2) sys_tick;
            cn_mid = reg_count;
            spi_byte_mode0({1'b1, 7'h03}, dummy);
            spi_byte_mode0(8'hB2, dummy);
            settle;
            txn_n = txn_n + 2;
            $display("TXN script=%0s idx=%0d kind=complete op=wr addr=%02h val=%02h cn0=%02h cn1=%02h",
                script, txn_n - 1, 7'h02, 8'hA1, cn_hold, cn_mid);
            $display("CLOSE script=%0s idx=%0d cn=%02h addr=%02h val=%02h",
                script, txn_n - 1, cn_mid, 7'h02, 8'hA1);
            $display("TXN script=%0s idx=%0d kind=complete op=wr addr=%02h val=%02h cn0=%02h cn1=%02h",
                script, txn_n, 7'h03, 8'hB2, cn_mid, reg_count);
            $display("CLOSE script=%0s idx=%0d cn=%02h addr=%02h val=%02h",
                script, txn_n, reg_count, 7'h03, 8'hB2);
            if (cn_mid !== (cn_hold + 8'd1)) begin
                fail = fail + 1;
                $display("FAIL step op=write addr=%02h cn0=%02h cn1=%02h", 7'h02, cn_hold, cn_mid);
            end
            if (reg_count !== (cn_mid + 8'd1)) begin
                fail = fail + 1;
                $display("FAIL step op=write addr=%02h cn0=%02h cn1=%02h", 7'h03, cn_mid, reg_count);
            end
        end
    endtask

    // ---------- 当前时序档的完整交易（邻档隔离用） ----------
    task full_write_cur;
        input [6:0] a;
        input [7:0] v;
        reg [7:0] dummy;
        begin
            cn_hold = reg_count;
            cs_n = 0;
            repeat (3) sys_tick;
            spi_byte_cur({1'b1, a}, dummy);
            spi_byte_cur(v, dummy);
            txn_close_cur;
            log_complete("wr", a, v);
            if (reg_count !== (cn_hold + 8'd1)) begin
                fail = fail + 1;
                $display("FAIL step mode=%0d write addr=%02h cn0=%02h cn1=%02h", mode_sel, a, cn_hold, reg_count);
            end
        end
    endtask

    task full_read_cur;
        input [6:0] a;
        output [7:0] v;
        reg [7:0] dummy;
        begin
            cn_hold = reg_count;
            v = 8'h00;
            cs_n = 0;
            repeat (3) sys_tick;
            spi_byte_cur({1'b0, a}, dummy);
            spi_byte_cur(8'h00, v);
            txn_close_cur;
            log_complete("rd", a, v);
            if (reg_count !== (cn_hold + 8'd1)) begin
                fail = fail + 1;
                $display("FAIL step mode=%0d read addr=%02h cn0=%02h cn1=%02h", mode_sel, a, cn_hold, reg_count);
            end
        end
    endtask

    task check_count;
        input [8*4-1:0] tag;
        input integer expected;
        begin
            if (reg_count !== expected[7:0]) begin
                fail = fail + 1;
                $display("FAIL count-txn tag=%0s expected=%0d got=%02h", tag, expected, reg_count);
            end
        end
    endtask

    task check_reset_zero;
        input [8*4-1:0] tag;
        begin
            if (reg_count !== 8'h00) begin
                fail = fail + 1;
                $display("FAIL reset-zero tag=%0s got=%02h", tag, reg_count);
            end
            $display("RESET script=%0s count=%02h data=%02h ctrl=%02h flags=%02h",
                script, reg_count, reg_data, reg_ctrl, reg_flags);
        end
    endtask

    task report_script;
        input [8*8-1:0] name;
        input integer complete;
        input integer halves;
        input integer start_count;
        input integer expected_delta;
        integer observed;
        begin
            observed = (reg_count - start_count) & 8'hFF;
            // 三处对齐：剧本完整笔数、仿真记录笔数、墙面计数增量
            if (complete !== txn_n) begin
                fail = fail + 1;
                $display("FAIL txn-vs-script name=%0s script=%0d sim=%0d", name, complete, txn_n);
            end
            if (observed !== expected_delta) begin
                fail = fail + 1;
                $display("FAIL txn-vs-wall name=%0s expected=%0d observed=%0d", name, expected_delta, observed);
            end
            $display("SCRIPT script=%0s name=%0s complete=%0d sim_complete=%0d half=%0d start=%02h final=%02h delta=%0d expected_delta=%0d flags=%02h fail=%0d",
                script, name, complete, txn_n, halves, start_count, reg_count,
                observed, expected_delta, reg_flags, fail);
        end
    endtask

    initial begin
        cycle = 0;
        fail = 0;
        txn_n = 0;
        abort_n = 0;
        wrap_step = 0;
        quiet = 0;
        rst_n = 0;
        cs_n = 1;
        sclk = 0;
        mosi = 0;
        mode_sel = 0;
        if (!$value$plusargs("script=%s", script)) script = "jia";
        if (!$value$plusargs("quiet=%d", quiet)) quiet = 0;
        $display("BEGIN scenarios script=%0s quiet=%0d", script, quiet);

        if (script == "jia") begin
            do_reset;
            check_reset_zero("jia-start");

            full_write(7'h03, 8'h5C);          // 完整写 1
            half_data_no_close(7'h02, 8'h11);  // 半截：旧实现误加且误写
            full_write(7'h02, 8'h22);          // 完整写 2
            full_read(7'h03, rx);              // 完整读 3
            if (reg_data !== 8'h5C) begin $display("FAIL jia data got=%02h", reg_data); fail = fail + 1; end
            if (reg_ctrl !== 8'h22) begin $display("FAIL jia ctrl got=%02h", reg_ctrl); fail = fail + 1; end
            if (rx !== 8'h5C) begin $display("FAIL jia readback got=%02h", rx); fail = fail + 1; end
            check_count("jia", 3);
            report_script("jia", 3, 1, 0, 3);
        end else if (script == "yi") begin
            do_reset;
            check_reset_zero("yi-start");

            half_cmd_only(7'h02);              // 半截 1
            full_write(7'h02, 8'h22);          // 完整写 1
            full_write(7'h03, 8'h33);          // 完整写 2（连续两笔 +2）
            half_data_no_close(7'h03, 8'h44);  // 半截 2：旧实现误加且误写
            if (reg_ctrl !== 8'h22) begin $display("FAIL yi ctrl got=%02h", reg_ctrl); fail = fail + 1; end
            if (reg_data !== 8'h33) begin $display("FAIL yi data got=%02h", reg_data); fail = fail + 1; end
            check_count("yi", 2);
            report_script("yi", 2, 2, 0, 2);
        end else if (script == "bing") begin
            // 同窗两笔：整窗一次片选，中间不抬；完整少加须转绿
            do_reset;
            check_reset_zero("bing-start");
            same_window_two_writes;
            if (reg_ctrl !== 8'hA1) begin $display("FAIL bing ctrl got=%02h", reg_ctrl); fail = fail + 1; end
            if (reg_data !== 8'hB2) begin $display("FAIL bing data got=%02h", reg_data); fail = fail + 1; end
            check_count("bing", 2);
            report_script("bing", 2, 0, 0, 2);
        end else if (script == "lin") begin
            // 邻档隔离：本档计数不得抄给邻档；切档与复位后回本档须归零
            do_reset;
            check_reset_zero("lin-start");
            full_write(7'h03, 8'h5C); // 零档一笔
            check_count("lin-slot0", 1);
            $display("SLOT script=lin mode=0 cn=%02h", reg_count);
            mode_sel = 2'd1; // 切一档邻片
            repeat (5) sys_tick;
            check_count("lin-nb-zero", 0);
            $display("SLOT script=lin mode=1 cn=%02h", reg_count);
            full_write_cur(7'h02, 8'hA5); // 一档独立一笔
            check_count("lin-nb-one", 1);
            full_read_cur(7'h02, rx);
            if (rx !== 8'hA5) begin $display("FAIL lin neighbor readback got=%02h", rx); fail = fail + 1; end
            check_count("lin-nb-two", 2);
            $display("SLOT script=lin mode=1 cn=%02h", reg_count);
            mode_sel = 2'd0; // 回零档
            repeat (5) sys_tick;
            check_count("lin-slot0-keep", 1);
            $display("SLOT script=lin mode=0 cn=%02h", reg_count);
            do_reset; // 复位清零
            check_reset_zero("lin-reset");
            if ((reg_flags & 8'h01) != 0) begin $display("FAIL lin residual half flag=%02h", reg_flags); fail = fail + 1; end
            mode_sel = 2'd1;
            repeat (5) sys_tick;
            check_reset_zero("lin-nb-reset");
            mode_sel = 2'd0;
            repeat (5) sys_tick;
            check_reset_zero("lin-slot0-back-zero");
            $display("SCRIPT script=lin name=lin complete=4 half=0 isolation=1 reset_to_zero=1 fail=%0d", fail);
        end else if (script == "wrap") begin
            // 位宽回绕：逐笔前进，256 笔后回零，每笔须恰好 +1，不得无故倒退
            do_reset;
            check_reset_zero("wrap-start");
            begin : wrap_loop
                integer k;
                for (k = 0; k < 256; k = k + 1) begin
                    full_write(7'h02, k[7:0]); // full_write 内逐笔核 +1
                    wrap_step = wrap_step + 1;
                end
            end
            check_count("wrap", 0);
            if (wrap_step !== 256) begin $display("FAIL wrap steps=%0d", wrap_step); fail = fail + 1; end
            report_script("wrap", 256, 0, 0, 0);
        end else if (script == "neg") begin
            // 负例：两笔完整交易，却按三笔记，仿真须失败，失败轮次不得计增量
            do_reset;
            check_reset_zero("neg-start");
            full_write(7'h02, 8'h22);
            full_write(7'h03, 8'h33);
            check_count("neg", 3);   // 负例故意按三笔记，仿真须红
            report_script("neg", 2, 0, 0, 3); // 期望三处皆对三笔：墙面回读二，故红
        end else begin
            $display("FAIL unknown script=%0s", script);
            fail = fail + 1;
        end

        $display("SCENARIO script=%0s complete=%0d half=%0d count=%02h delta=%0d fail=%0d",
            script, txn_n, abort_n, reg_count, (reg_count - 0), fail);
        if (fail == 0)
            $display("PASS all");
        else
            $display("FAIL count=%0d", fail);
        $finish;
    end
endmodule
