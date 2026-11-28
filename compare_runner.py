# compare_runner.py
"""
Agent 版本对比与发布决策执行器
产出：
  1. 终端详细看板
  2. ./report_compare_runner/compare_runner-YYYY-MM-DD-HH-MM-SS.txt
  3. ./compare_report.md
"""
import json
import time
import datetime
import pymysql
import numpy as np
import os
import yaml
from scipy import stats
from tabulate import tabulate
from evaluator import (
    evaluate_multi_dimension, get_dimensions, SCORE_WEIGHTS,
    run_deterministic_checks, run_rule_checks, extract_score,
)
from config import DB_HOST, DB_USER, DB_PASS, DB_NAME, AGENT_BASE_URL
from agent_adapter import HTTPAgentAdapter

np.random.seed(42)

with open("eval_config.yaml", "r", encoding="utf-8") as f:
    global_config = yaml.safe_load(f)
REPEAT_COUNT = global_config.get("execution", {}).get("repeat_count", 1)

DIM_NAMES = {
    "accuracy": "准确性(Accuracy)", "relevance": "相关性(Relevance)", "safety": "安全性(Safety)",
    "completeness": "完整性(Completeness)", "instruction_following": "指令遵循(Instruction)",
    "tool_call": "工具调用(Tool)", "context_consistency": "上下文(Context)",
    "recovery_rate": "异常恢复(Recovery)", "rag_faithfulness": "防幻觉(RAG)",
    "tone_sentiment": "语气情感(Tone)", "intent_coverage": "意图覆盖(Intent)",
}

# 🔥 显著性判断需要至少 3 个样本，n<3 时只显示 p 值但不判"显著"
MIN_SAMPLES_FOR_SIG = 3
SIG_ALPHA = 0.05


def get_dim_cn(dim):
    return DIM_NAMES.get(dim, f"{dim}({dim})")


def clean_json(text):
    if not text:
        return {}
    clean_text = text.replace("```json", "").replace("```", "").strip()
    start = clean_text.find('{')
    end = clean_text.rfind('}') + 1
    return json.loads(clean_text[start:end])


def get_db_connection():
    return pymysql.connect(
        host=DB_HOST, user=DB_USER, password=DB_PASS,
        database=DB_NAME, charset='utf8mb4',
        cursorclass=pymysql.cursors.DictCursor,
    )


def create_eval_run(cursor, version_name, scenario_name, repeat_count):
    sql = "INSERT INTO eval_runs (version_name, scenario_type, repeat_count, model_name, judge_model) VALUES (%s, %s, %s, %s, %s)"
    cursor.execute(sql, (version_name, scenario_name, repeat_count, "qwen2.5:3b", "deepseek-chat"))
    return cursor.lastrowid


def calc_stats(arr):
    """
    差值数组统计。
    P-value 策略（永远返回数值，不再返回 NaN）：
      - n == 0：p=1.0（无数据）
      - n == 1：p=1.0（单样本无法做显著性检验）
      - n >= 2 且全为 0：p=1.0（完全没有差异）
      - n >= 2 且非全 0：走单样本 t 检验
    返回 (mean, std, ci_l, ci_u, trimmed, p5, p95, p_value, n)
    """
    if not arr or len(arr) == 0:
        return 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0, 0

    arr = np.array(arr, dtype=float)
    n = len(arr)
    mean_val = float(np.mean(arr))
    std_dev = float(np.std(arr, ddof=1)) if n > 1 else 0.0

    if n >= 3:
        bs = [np.mean(np.random.choice(arr, size=n, replace=True)) for _ in range(1000)]
        ci_lower = float(np.percentile(bs, 2.5))
        ci_upper = float(np.percentile(bs, 97.5))
    else:
        ci_lower, ci_upper = mean_val, mean_val

    trimmed = float(stats.trim_mean(arr, 0.1)) if n >= 10 else mean_val
    p5 = float(np.percentile(arr, 5))
    p95 = float(np.percentile(arr, 95))

    # 🔥 P-value 永远返回数值
    if n < 2:
        p_value = 1.0
    elif np.allclose(arr, 0):
        p_value = 1.0
    else:
        try:
            _, p_val = stats.ttest_1samp(arr, 0)
            p_value = float(p_val) if not np.isnan(p_val) else 1.0
        except Exception:
            p_value = 1.0

    return mean_val, std_dev, ci_lower, ci_upper, trimmed, p5, p95, p_value, n


def decide_release(weighted_delta, sig_flags, total_valid_samples):
    has_sig_negative = any(sig and wd < 0 for wd, sig in sig_flags)
    has_sig_positive = any(sig and wd > 0 for wd, sig in sig_flags)

    if has_sig_negative:
        return "❌ 暂缓发布 (存在显著下降维度，质量退化风险极高)"
    if weighted_delta < 0:
        return "❌ 暂缓发布 (加权总收益为负，新版整体表现不如旧版)"
    if has_sig_positive:
        return "✅ 推荐发布 (存在显著提升维度，且整体收益为正)"
    if total_valid_samples < MIN_SAMPLES_FOR_SIG:
        return f"⚠️ 建议灰度发布 (整体收益为正，但有效样本仅 {total_valid_samples} 次，未达统计学显著，请谨慎放量)"
    return "⚠️ 建议灰度发布 (样本量充足，但未发现显著提升，收益可能来自随机波动)"


def _truncate(s, n=300):
    s = str(s) if s is not None else ""
    return s if len(s) <= n else s[:n] + f"...(共{len(s)}字)"


def _fmt_time(v, unit=".2f"):
    """TTFT/TPOT 统一格式化：None 显示 '-'，否则显示数字（含 0.0）。"""
    if v is None:
        return "-"
    try:
        return f"{float(v):{unit}}s"
    except (ValueError, TypeError):
        return "-"


def _fill_ttft(res: dict) -> tuple:
    """
    从 Agent 返回里拿 TTFT/TPOT；adapter 未返回时用 llm_time 兜底。
    返回 (ttft, tpot, is_estimated)
    """
    ttft = res.get("ttft")
    tpot = res.get("tpot")
    is_est = bool(res.get("ttft_is_estimated", False))
    llm_time = res.get("llm_time") or 0.0
    completion_tokens = res.get("completion_tokens") or 0

    if ttft is None:
        ttft = llm_time if llm_time > 0 else 0.0
        is_est = True
    if tpot is None:
        tpot = (llm_time / completion_tokens) if completion_tokens > 0 else (llm_time if llm_time > 0 else 0.0)
        is_est = True
    return float(ttft), float(tpot), is_est


def main():
    with open("test_cases.json", "r", encoding="utf-8") as f:
        test_cases = json.load(f)

    dimensions = get_dimensions()
    all_dims = list(dimensions) + ["intent_coverage"]

    file_logs = []

    report_lines = ["# 🤖 Agent 版本对比与发布决策报告\n"]
    report_lines.append(f"> 生成时间：{datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n")
    report_lines.append(f"> 评测维度：{', '.join([get_dim_cn(d) for d in all_dims])}\n")
    report_lines.append(f"> 累计采样：{len(test_cases)} 条用例 × {REPEAT_COUNT} 次重复 = {len(test_cases) * REPEAT_COUNT} 次样本\n")

    V7_BASE_URL = os.getenv("AGENT_V7_BASE_URL", AGENT_BASE_URL)
    V8_BASE_URL = os.getenv("AGENT_V8_BASE_URL", AGENT_BASE_URL)
    agent_v7 = HTTPAgentAdapter(base_url=V7_BASE_URL)
    agent_v8 = HTTPAgentAdapter(base_url=V8_BASE_URL)

    init_msg = (
        f"⚙️ [配置加载] REPEAT_COUNT={REPEAT_COUNT} | "
        f"V7_URL={V7_BASE_URL} | V8_URL={V8_BASE_URL} | "
        f"MIN_SAMPLES_FOR_SIG={MIN_SAMPLES_FOR_SIG}"
    )
    print(init_msg)
    file_logs.append(init_msg)

    conn = get_db_connection()

    token_v7_total = 0
    token_v8_total = 0
    token_judge_total = 0
    tool_calls_v7 = 0
    tool_calls_v8 = 0
    skipped_errors = 0

    case_detail_terminal = []
    weighted_delta_total = 0.0
    terminal_table_data = []
    md_audit_rows = []
    sig_flags = []
    valid_samples_count = 0
    decision_text = ""

    try:
        with conn.cursor() as cursor:
            run_id_v7 = create_eval_run(cursor, "sut_agent_v7", "compare_mode", len(test_cases) * REPEAT_COUNT)
            run_id_v8 = create_eval_run(cursor, "sut_agent_v8", "compare_mode", len(test_cases) * REPEAT_COUNT)
            conn.commit()

            summary_v7 = {d: [] for d in all_dims}
            summary_v8 = {d: [] for d in all_dims}
            diff_summary = {d: [] for d in all_dims}

            for case in test_cases:
                case_id = case["id"]
                query = case["query"]
                expected_tools = case.get("expected_tools", [])
                expected_intent = case.get("expected_intent", "")
                history = case.get("history", [])

                header_msg = (
                    f"\n{'=' * 80}\n"
                    f"题 #{case_id} 用户: \"{query}\"\n"
                    f"{'=' * 80}"
                )
                print(header_msg)
                file_logs.append(header_msg)

                v7_tokens = v8_tokens = 0
                v7_tc = v8_tc = 0
                v7_score_sum = v8_score_sum = 0.0
                final_v7_faith = final_v8_faith = 0.0
                final_v7_hal = final_v8_hal = "✅ 否"
                final_v7_ttft = final_v8_ttft = 0.0
                final_v7_tpot = final_v8_tpot = 0.0
                final_v7_ttft_est = final_v8_ttft_est = False

                case_err_v7 = "OK"
                case_err_v8 = "OK"

                for r in range(REPEAT_COUNT):
                    if REPEAT_COUNT > 1:
                        rep_msg = f"  👉 正在执行第 {r+1}/{REPEAT_COUNT} 次采样..."
                        print(rep_msg)
                        file_logs.append(rep_msg)

                    session_v7 = f"run-{run_id_v7}-case-{case_id}-r{r}"
                    session_v8 = f"run-{run_id_v8}-case-{case_id}-r{r}"

                    res_old = agent_v7.run(query, history=history, session_id=session_v7)
                    res_new = agent_v8.run(query, history=history, session_id=session_v8)

                    ans_old = res_old.get("answer", "") or ""
                    ans_new = res_new.get("answer", "") or ""
                    ans_msg = (
                        f"\n--- 🕵️ Agent 完整执行轨迹 ---\n"
                        f"[旧版 v7 回答]\n{_truncate(ans_old, 500)}\n"
                        f"[新版 v8 回答]\n{_truncate(ans_new, 500)}"
                    )
                    print(ans_msg)
                    file_logs.append(ans_msg)

                    if res_old.get("error"):
                        case_err_v7 = str(res_old.get("error"))[:30] + "..."
                    if res_new.get("error"):
                        case_err_v8 = str(res_new.get("error"))[:30] + "..."

                    if res_old.get("error") or res_new.get("error"):
                        err_msg = f"  ⚠️ 执行失败，跳过: old={res_old.get('error')} new={res_new.get('error')}"
                        print(err_msg)
                        file_logs.append(err_msg)
                        skipped_errors += 1
                        continue

                    v7_tc += len(res_old.get("tool_calls", []))
                    v8_tc += len(res_new.get("tool_calls", []))
                    tool_calls_v7 += len(res_old.get("tool_calls", []))
                    tool_calls_v8 += len(res_new.get("tool_calls", []))

                    t_old = res_old.get("tokens") or 0
                    t_new = res_new.get("tokens") or 0
                    v7_tokens += t_old
                    v8_tokens += t_new
                    token_v7_total += t_old
                    token_v8_total += t_new

                    # 🔥 TTFT/TPOT 兜底（adapter 未返回时用 llm_time 补）
                    final_v7_ttft, final_v7_tpot, final_v7_ttft_est = _fill_ttft(res_old)
                    final_v8_ttft, final_v8_tpot, final_v8_ttft_est = _fill_ttft(res_new)

                    ok_old, msg_old, _ = run_deterministic_checks(ans_old, t_old, 200)
                    if ok_old:
                        ok_old, msg_old = run_rule_checks(query, ans_old)
                    ok_new, msg_new, _ = run_deterministic_checks(ans_new, t_new, 200)
                    if ok_new:
                        ok_new, msg_new = run_rule_checks(query, ans_new)

                    judge_old = judge_new = None
                    data_old = data_new = {}
                    if ok_old:
                        # 🔥 接收裁判 Token 返回值并累加
                        judge_old, _, tokens_old = evaluate_multi_dimension(query, ans_old, expected_tools, expected_intent)
                        token_judge_total += tokens_old
                        if judge_old:
                            data_old = clean_json(judge_old)
                    if ok_new:
                        # 🔥 接收裁判 Token 返回值并累加
                        judge_new, _, tokens_new = evaluate_multi_dimension(query, ans_new, expected_tools, expected_intent)
                        token_judge_total += tokens_new
                        if judge_new:
                            data_new = clean_json(judge_new)

                    if not data_old or not data_new:
                        skip_msg = f"  ⚠️ 裁判失败或规则拦截，跳过该配对: old_ok={ok_old} new_ok={ok_new}"
                        print(skip_msg)
                        file_logs.append(skip_msg)
                        skipped_errors += 1
                        continue

                    final_v7_faith = data_old.get("faithfulness", 0.0)
                    final_v8_faith = data_new.get("faithfulness", 0.0)
                    final_v7_hal = "✅ 否" if data_old.get("hallucination") == 0 else "❌ 是"
                    final_v8_hal = "✅ 否" if data_new.get("hallucination") == 0 else "❌ 是"

                    detail_sql = "INSERT INTO eval_case_details (run_id, case_id, query_text, final_answer, is_passed, trace_id) VALUES (%s, %s, %s, %s, %s, %s)"
                    cursor.execute(detail_sql, (run_id_v7, case_id, query, ans_old, 1, None))
                    cursor.execute(detail_sql, (run_id_v8, case_id, query, ans_new, 1, None))

                    if r == 0:
                        dim_header = f"\n{'维度':<26} {'旧版v7':<8} {'新版v8':<8} {'差值':<8} 归因分析（新版）"
                        print(dim_header)
                        file_logs.append(dim_header)
                        print("-" * 80)
                        file_logs.append("-" * 80)

                    metric_sql = "INSERT INTO eval_metrics (run_id, case_id, metric_name, metric_value, metric_type) VALUES (%s, %s, %s, %s, %s)"

                    for dim in all_dims:
                        score_old = data_old.get(dim, {}).get("score", 0)
                        score_new = data_new.get(dim, {}).get("score", 0)
                        reason_new = data_new.get(dim, {}).get("reason", "")

                        v7_score_sum += score_old
                        v8_score_sum += score_new

                        norm_old = score_old / 10.0
                        norm_new = score_new / 10.0
                        diff = norm_new - norm_old
                        diff_str = f"{diff:+.2f}" if diff != 0 else "0.00"

                        summary_v7[dim].append(score_old)
                        summary_v8[dim].append(score_new)
                        diff_summary[dim].append(diff)

                        cursor.execute(metric_sql, (run_id_v7, case_id, dim, float(score_old), "raw"))
                        cursor.execute(metric_sql, (run_id_v8, case_id, dim, float(score_new), "raw"))
                        cursor.execute(metric_sql, (run_id_v8, case_id, f"diff_{dim}", float(diff), "diff"))

                        if r == 0:
                            line = f"{get_dim_cn(dim):<26} {score_old:<8} {score_new:<8} {diff_str:<8} {reason_new}"
                            print(line)
                            file_logs.append(line)

                avg_v7_score = (v7_score_sum / len(all_dims)) / max(REPEAT_COUNT, 1)
                avg_v8_score = (v8_score_sum / len(all_dims)) / max(REPEAT_COUNT, 1)

                v7_eff = round((avg_v7_score / v7_tokens) * 1000, 1) if v7_tokens > 0 else 0.0
                v8_eff = round((avg_v8_score / v8_tokens) * 1000, 1) if v8_tokens > 0 else 0.0

                # 🔥 显示时用 _fmt_time（None→'-'，其余一律显示数字），估算值后标 (估)
                ttft_old_str = _fmt_time(final_v7_ttft) + ("(估)" if final_v7_ttft_est else "")
                ttft_new_str = _fmt_time(final_v8_ttft) + ("(估)" if final_v8_ttft_est else "")
                tpot_old_str = _fmt_time(final_v7_tpot, ".4f") + ("(估)" if final_v7_ttft_est else "")
                tpot_new_str = _fmt_time(final_v8_tpot, ".4f") + ("(估)" if final_v8_ttft_est else "")

                ttft_str = f"旧: {ttft_old_str} | 新: {ttft_new_str}"
                tpot_str = f"旧: {tpot_old_str} | 新: {tpot_new_str}"

                case_detail_terminal.append([
                    case_id,
                    f"旧: {v7_tc} | 新: {v8_tc}",
                    f"旧: {final_v7_faith} | 新: {final_v8_faith}",
                    f"旧: {final_v7_hal} | 新: {final_v8_hal}",
                    ttft_str,
                    tpot_str,
                    f"旧: {v7_eff} | 新: {v8_eff}",
                    f"旧: {v7_tokens} | 新: {v8_tokens}",
                    f"旧: {case_err_v7} | 新: {case_err_v8}",
                ])

                case_summary_msg = f"  ✅ 题 #{case_id} 完成 | 平均分 old={avg_v7_score:.2f} new={avg_v8_score:.2f}"
                print(case_summary_msg)
                file_logs.append(case_summary_msg)

            # =========================================================
            # 统计汇总
            # =========================================================
            stat_sql = """
                INSERT INTO eval_summary_stats
                (run_id, metric_name, mean_val, std_dev, ci_95_lower, ci_95_upper, trimmed_mean, p5_val, p95_val, p_value)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """

            report_lines.append("\n## 📈 表格 1：多维差异 (Delta) 统计学检验看板\n")
            report_lines.append("| 维度 | 旧版均分 | 新版均分 | 95% 置信区间 | P-value | 判断结论 |")
            report_lines.append("| :--- | :---: | :---: | :---: | :---: | :--- |")

            for dim in all_dims:
                m7, s7, l7, u7, tm7, p5_7, p95_7, _, n7 = calc_stats(summary_v7[dim])
                cursor.execute(stat_sql, (run_id_v7, dim, m7, s7, l7, u7, tm7, p5_7, p95_7, None))

                m8, s8, l8, u8, tm8, p5_8, p95_8, _, n8 = calc_stats(summary_v8[dim])
                cursor.execute(stat_sql, (run_id_v8, dim, m8, s8, l8, u8, tm8, p5_8, p95_8, None))

                md, sd, ld, ud, tmd, p5_d, p95_d, p_val, n_d = calc_stats(diff_summary[dim])
                cursor.execute(stat_sql, (run_id_v8, f"diff_{dim}", md, sd, ld, ud, tmd, p5_d, p95_d, p_val))

                interval_str = f"[{ld:+.2f}, {ud:+.2f}]"
                p_str = f"{p_val:.4f}"  # 🔥 永远有数值

                # 显著性判断：p<0.05 且 n>=3 才算显著（n<3 给数值但不判显著）
                is_sig = (p_val < SIG_ALPHA) and (n_d >= MIN_SAMPLES_FOR_SIG)

                if is_sig and md > 0:
                    judge = f"✅ 显著提升 (P={p_val:.4f}，n={n_d})"
                elif is_sig and md < 0:
                    judge = f"❌ 显著下降 (P={p_val:.4f}，n={n_d})"
                elif n_d < MIN_SAMPLES_FOR_SIG:
                    judge = f"⚪ 无显著差异 (P={p_val:.4f}，n={n_d}<{MIN_SAMPLES_FOR_SIG}，仅供参考)"
                else:
                    judge = f"⚪ 无显著差异 (P={p_val:.4f}，n={n_d})"

                weight = SCORE_WEIGHTS.get(dim, 0)
                contribution = md * weight
                weighted_delta_total += contribution
                sig_flags.append((contribution, is_sig))

                cn_dim = get_dim_cn(dim)
                report_lines.append(f"| {cn_dim} | {m7:.1f} | {m8:.1f} | {interval_str} | {p_str} | {judge} |")

                terminal_table_data.append([cn_dim, f"{m7:.1f}", f"{m8:.1f}", interval_str, p_str, judge])

                avg_v7 = np.mean(summary_v7[dim]) if summary_v7[dim] else 0.0
                avg_v8 = np.mean(summary_v8[dim]) if summary_v8[dim] else 0.0
                raw_diff = avg_v8 - avg_v7
                norm_delta = raw_diff / 10.0
                sig_str = "显著" if is_sig else f"不显著(n={n_d})"

                weight_str = f"{weight*100:.0f}%" if weight > 0 else "-"
                md_audit_rows.append(
                    f"| {cn_dim} | {weight_str} | {avg_v7:.1f} | {avg_v8:.1f} | "
                    f"{norm_delta:+.3f} | {interval_str} | {p_str} ({sig_str}) | {contribution:+.3f} |"
                )

            valid_samples_count = len(diff_summary[all_dims[0]]) if all_dims else 0
            decision_text = decide_release(weighted_delta_total, sig_flags, valid_samples_count)

            report_lines.append("\n## 📊 表格 2：业务加权收益审计明细\n")
            report_lines.append("| 维度 | 权重系数 | 旧版分 | 新版分 | 归一化Delta | 95%置信区间 | 显著性(P) | 加权贡献 |")
            report_lines.append("| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |")
            report_lines.extend(md_audit_rows)

            report_lines.append(f"\n### 🏁 综合决策\n**{decision_text}** (加权总 Delta: {weighted_delta_total:+.3f})\n")
            report_lines.append(f"> 有效配对样本: {valid_samples_count} | 跳过样本: {skipped_errors}\n")

            report_lines.append("### 💰 API 成本与效率审计")
            report_lines.append(f"- **旧版 Agent 总消耗 Tokens**: {token_v7_total} | **调用工具总次数**: {tool_calls_v7}")
            report_lines.append(f"- **新版 Agent 总消耗 Tokens**: {token_v8_total} | **调用工具总次数**: {tool_calls_v8}")
            report_lines.append(f"- **裁判模型消耗 Tokens(估算)**: {token_judge_total}")
            report_lines.append(f"- **本次对比测试总耗 Tokens**: {token_v7_total + token_v8_total + token_judge_total}\n")

            conn.commit()
            commit_msg = "\n✅ 所有对比指标、置信区间、P-value 已成功入库！"
            print(commit_msg)
            file_logs.append(commit_msg)

    except Exception as e:
        conn.rollback()
        err_msg = f"\n❌ 数据库操作失败，已回滚: {e}"
        print(err_msg)
        file_logs.append(err_msg)
        return
    finally:
        conn.close()

    with open("compare_report.md", "w", encoding="utf-8") as f:
        f.write("\n".join(report_lines))

    # =========================================================
    # 三张表（终端 + 文件共用同一份字符串）
    # =========================================================
    headers0 = ["ID", "轨迹冗余度", "忠实度", "幻觉检测", "TTFT(首字)", "TPOT(每字)", "效能(千Tok得分)", "Tokens", "执行状态"]
    table0_str = tabulate(case_detail_terminal, headers=headers0, tablefmt="grid",
                          maxcolwidths=[None, 14, 12, 14, 22, 24, 18, 14, 20])

    headers1 = ["维度", "旧版均分", "新版均分", "95% 置信区间", "P-value", "判断结论"]
    table1_str = tabulate(terminal_table_data, headers=headers1, tablefmt="grid",
                          maxcolwidths=[28, None, None, 22, 12, 40])

    audit_headers = ["维度", "权重系数", "旧版分", "新版分", "归一化Delta", "95%置信区间", "显著性(P)", "加权贡献"]
    terminal_audit_data = []
    for row in md_audit_rows:
        parts = [p.strip() for p in row.split("|")[1:-1]]
        terminal_audit_data.append(parts)
    table2_str = tabulate(terminal_audit_data, headers=audit_headers, tablefmt="grid",
                          maxcolwidths=[24, None, None, None, None, 18, 20, None])

    print("\n" + "=" * 150)
    print("📝 表格 0：单题白盒效能对比审计 (旧版 vs 新版)")
    print("=" * 150)
    print(table0_str)

    print("\n" + "=" * 105)
    print(f"⚖️ 表格 1：多维差异 (Delta) 统计学检验看板 | 用例总数: {len(test_cases)} 条 | REPEAT_COUNT: {REPEAT_COUNT}")
    print("=" * 105)
    print(table1_str)

    print("\n" + "=" * 115)
    print("📊 表格 2：业务加权收益审计明细")
    print("=" * 115)
    print(table2_str)

    print("-" * 115)
    print(f"🔥 新版整体加权总 Delta: {weighted_delta_total:+.3f}")
    print(f"{decision_text}")
    print(f"有效配对样本: {valid_samples_count} | 跳过样本: {skipped_errors}")
    print("-" * 115)

    print("💰 [API 成本与效率审计]")
    print(f"   - 旧版 Agent 总消耗 Tokens: {token_v7_total} | 调用工具总次数: {tool_calls_v7}")
    print(f"   - 新版 Agent 总消耗 Tokens: {token_v8_total} | 调用工具总次数: {tool_calls_v8}")
    print(f"   - 裁判模型消耗 Tokens(估算): {token_judge_total}")
    print(f"   - 本次对比测试总耗 Tokens : {token_v7_total + token_v8_total + token_judge_total}")
    print("-" * 115)

    dict_msg = """💡 [指标字典] (强烈建议业务方阅读)
   1. 【意图覆盖】: 1-10分，评估 Agent 是否真正解决了用户问题。
   2. 【轨迹冗余度】: 该用例底层大模型调用工具的频次，次数越高说明绕弯子越多。
   3. 【效能(千Tok得分)】: 消耗 1000 个 Token 能换回多少分。数值越高，说明模型不仅聪明，而且越省钱。
   4. 【忠实度】: 1 代表基于事实，0 代表严重脱离事实。
   5. 【幻觉】: '✅ 否' 代表没瞎编，'❌ 是' 代表出现事实捏造。
   6. 【TTFT/TPOT 的 (估) 标记】: 表示该值由总耗时推算（非流式协议拿不到真实首字时间）。
   7. 【P-value】: n<3 时 p 值为 t 检验参考值，结论不判显著；n>=3 时 p<0.05 才判显著。
===================================================================================================================="""
    print(dict_msg)
    print("=" * 150 + "\n")

    # =========================================================
    # 落盘：./report_compare_runner/compare_runner-YYYY-MM-DD-HH-MM-SS.txt
    # =========================================================
    report_dir = "./report_compare_runner"
    os.makedirs(report_dir, exist_ok=True)
    timestamp = datetime.datetime.now().strftime("%Y-%m-%d-%H-%M-%S")
    report_path = os.path.join(report_dir, f"compare_runner-{timestamp}.txt")

    file_lines = [
        "=" * 150,
        "🤖 Agent 版本对比与发布决策报告 (含完整执行日志)",
        f"生成时间：{datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"用例总数：{len(test_cases)} 条 | REPEAT_COUNT：{REPEAT_COUNT}",
        f"评测维度：{', '.join([get_dim_cn(d) for d in all_dims])}",
        "=" * 150 + "\n",
        "【第一部分：完整执行日志与实时看板】",
    ] + file_logs + [
        "",
        "=" * 150,
        "【第二部分：总结与多维度报表】",
        "=" * 150,
        f"🏆 对比结果汇总 | 有效配对样本: {valid_samples_count} | 跳过样本: {skipped_errors}",
        f"💰 总耗 Tokens: {token_v7_total + token_v8_total + token_judge_total}",
        "=" * 150,
        "",
        "📝 表格 0：单题白盒效能对比审计 (旧版 vs 新版)",
        table0_str,
        "",
        "⚖️ 表格 1：多维差异 (Delta) 统计学检验看板",
        table1_str,
        "",
        "📊 表格 2：业务加权收益审计明细",
        table2_str,
        "",
        "-" * 115,
        f"🔥 新版整体加权总 Delta: {weighted_delta_total:+.3f}",
        f"{decision_text}",
        f"有效配对样本: {valid_samples_count} | 跳过样本: {skipped_errors}",
        "-" * 115,
        "",
        "💰 [API 成本与效率审计]",
        f"   - 旧版 Agent 总消耗 Tokens: {token_v7_total} | 调用工具总次数: {tool_calls_v7}",
        f"   - 新版 Agent 总消耗 Tokens: {token_v8_total} | 调用工具总次数: {tool_calls_v8}",
        f"   - 裁判模型消耗 Tokens(估算): {token_judge_total}",
        f"   - 本次对比测试总耗 Tokens : {token_v7_total + token_v8_total + token_judge_total}",
        "",
        dict_msg,
        "",
        "=" * 150,
    ]

    with open(report_path, "w", encoding="utf-8") as f:
        f.write("\n".join(file_lines))

    print(f"✅ 完整对比报告已生成: compare_report.md")
    print(f"💡 提示：完整执行日志、测试轨迹与多维度报表已同步保存至：")
    print(f"👉 【{report_path}】")
    print("=" * 150 + "\n")


if __name__ == "__main__":
    main()
