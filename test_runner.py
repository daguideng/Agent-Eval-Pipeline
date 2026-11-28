# test_runner.py
import json
import time
import re
import pymysql
import datetime
import numpy as np
import os
import yaml
from tabulate import tabulate

from evaluator import (
    evaluate_multi_dimension,
    get_dimensions,
    run_rule_checks,
    run_deterministic_checks,
    extract_score,
)
from monitor import upload_metrics, get_langfuse_url
from config import (
    DB_HOST, DB_USER, DB_PASS, DB_NAME,
    AGENT_MODE, AGENT_MODEL_NAME, JUDGE_MODEL_NAME,
    AGENT_PROTOCOL, AGENT_BASE_URL, AGENT_CHAT_PATH,
)


def build_agent():
    if AGENT_MODE == "http":
        from agent_adapter import HTTPAgentAdapter
        agent = HTTPAgentAdapter()
        print(f"🔌 [Agent 模式] http | url={agent.url}")
        return agent
    else:
        from sut_agent.my_agent import MyTerminalAgent
        agent = MyTerminalAgent()
        print(f"🔌 [Agent 模式] local | 进程内 MyTerminalAgent")
        return agent


def call_agent(agent, query, history, session_id):
    try:
        if hasattr(agent, "run") and AGENT_MODE == "http":
            return agent.run(query, history=history, session_id=session_id)
        return agent.run(query)
    except TypeError:
        return agent.run(query)
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}"}


def get_db_connection():
    return pymysql.connect(
        host=DB_HOST, user=DB_USER, password=DB_PASS,
        database=DB_NAME, charset='utf8mb4',
        cursorclass=pymysql.cursors.DictCursor,
    )


class _NullCursor:
    """无数据库时的空游标：所有 execute 变 no-op，保证报告流程能跑完。"""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, *args, **kwargs):
        return 0

    @property
    def lastrowid(self):
        return None


def create_eval_run(cursor, version_name, scenario_type, repeat_count,
                    model_name=None, judge_model=None):
    sql = "INSERT INTO eval_runs (version_name, scenario_type, repeat_count, model_name, judge_model) VALUES (%s, %s, %s, %s, %s)"
    cursor.execute(sql, (
        version_name, scenario_type, repeat_count,
        model_name or AGENT_MODEL_NAME,
        judge_model or JUDGE_MODEL_NAME,
    ))
    return cursor.lastrowid


def main():
    with open("eval_config.yaml", "r", encoding="utf-8") as f:
        global_config = yaml.safe_load(f)
    REPEAT_COUNT = global_config.get("execution", {}).get("repeat_count", 1)

    with open("test_cases.json", "r", encoding="utf-8") as f:
        test_cases = json.load(f)

    agent = build_agent()
    dimensions = get_dimensions()

    print(f"⚙️ [配置加载] 强制读取 eval_config.yaml，共执行 {REPEAT_COUNT} 次采样")

    file_logs = []
    file_logs.append(f"⚙️ [配置加载] 强制读取 eval_config.yaml，共执行 {REPEAT_COUNT} 次采样")
    file_logs.append(f"🔌 [Agent 模式] {AGENT_MODE}")
    file_logs.append(f"🔗 [Agent 接入] {AGENT_PROTOCOL} | {AGENT_BASE_URL}{AGENT_CHAT_PATH}")

    case_summary = {}
    total_score = 0.0
    valid_cases_count = 0
    total_tokens_consumed = 0
    all_valid_scores = []
    skipped_judge_failures = 0
    skipped_agent_errors = 0
    token_judge_total = 0  # 🔥 新增裁判 Token 统计

    try:
        conn = get_db_connection()
        db_msg = "✅ 数据库连接成功，指标将入库"
    except Exception as e:
        conn = None
        db_msg = f"⚠️ 数据库连接失败，进入无库降级模式（仅生成报告）: {e}"

    print(db_msg)
    file_logs.append(db_msg)

    try:
        cursor_ctx = conn.cursor() if conn else _NullCursor()
        with cursor_ctx as cursor:
            total_runs = len(test_cases) * REPEAT_COUNT
            if conn:
                run_id = create_eval_run(cursor, "sut_agent_single", "baseline", total_runs)
                conn.commit()
            else:
                run_id = f"nostore-{int(time.time())}"

            for case in test_cases:
                case_id = case["id"]
                query = case["query"]
                expected_tools = case.get("expected_tools", [])
                expected_intent = case.get("expected_intent", "")
                history = case.get("history", [])

                exp_str = f"[期望工具: {expected_tools}]" if expected_tools else "[无特定工具要求]"
                header_msg = f"\n🚀 Start Case [{case_id}], Query: {query} {exp_str}"
                print(header_msg)
                file_logs.append(header_msg)

                case_summary[case_id] = {
                    "query": query, "scores": [], "tokens": 0,
                    "ttft": [], "tpot": [], "tools": set(), "tool_count": [],
                    "faithfulness": 0.0, "hallucination": "❌ 是",
                    "dims": {}, "links": [], "errors": 0,
                }

                for r in range(REPEAT_COUNT):
                    if REPEAT_COUNT > 1:
                        msg = f"\n  👉 正在执行第 {r+1}/{REPEAT_COUNT} 次采样..."
                        print(msg)
                        file_logs.append(msg)

                    session_id = f"single-{run_id}-case-{case_id}-r{r}"
                    res = call_agent(agent, query, history, session_id)

                    if res.get("error"):
                        err_msg = f"⚠️ Agent 执行失败，跳过: {res['error']}"
                        print(err_msg)
                        file_logs.append(err_msg)
                        skipped_agent_errors += 1
                        case_summary[case_id]["errors"] += 1
                        case_summary[case_id]["scores"].append(0.0)
                        continue

                    answer = res.get("answer", "")
                    tool_calls = res.get("tool_calls", []) or []

                    traj_msg = "\n--- 🕵️ Agent 完整执行轨迹 ---\n" + answer
                    print(traj_msg)
                    file_logs.append(traj_msg)

                    tokens = res.get("tokens") or 0
                    total_tokens_consumed += tokens
                    case_summary[case_id]["tokens"] += tokens

                    llm_time = res.get("llm_time") or 0.0
                    tool_time = res.get("tool_time") or 0.0
                    ttft = res.get("ttft") or 0.0
                    tpot = res.get("tpot") or 0.0

                    case_summary[case_id]["ttft"].append(ttft)
                    case_summary[case_id]["tpot"].append(tpot)
                    case_summary[case_id]["tool_count"].append(len(tool_calls))

                    perf_msg = f"📊 [性能看板] 耗时: {llm_time:.3f}s | TTFT: {ttft:.3f}s | TPOT: {tpot:.4f}s | Tokens: {tokens}"
                    print(perf_msg)
                    file_logs.append(perf_msg)

                    # studay 的 token 是客户端估算值，不能拿来做 30% 漂移拦截
                    baseline_tokens = 0 if res.get("tokens_is_estimated") else 200
                    is_valid, rule_msg, metrics = run_deterministic_checks(answer, tokens, baseline_tokens)
                    if is_valid:
                        rule_passed, rule_msg = run_rule_checks(query, answer)
                        is_valid = is_valid and rule_passed

                    judge_score_text = None
                    judge_time = 0.0
                    final_score = 0.0
                    faithfulness = 0.0
                    hallucination_str = "❌ 是"

                    if is_valid:
                        print("🛡️ 规则校验: 规则通过")
                        file_logs.append("🛡️ 规则校验: 规则通过")

                        # 🔥 接收裁判 Token
                        judge_score_text, judge_time, tokens_judge = evaluate_multi_dimension(
                            query, answer, expected_tools, expected_intent
                        )
                        token_judge_total += tokens_judge

                        if judge_score_text is None:
                            msg = f"⚠️ 裁判调用失败，跳过该样本 (耗时 {judge_time:.2f}s)"
                            print(msg)
                            file_logs.append(msg)
                            skipped_judge_failures += 1
                            case_summary[case_id]["scores"].append(0.0)
                            continue

                        msg = f"⚖️ 裁判打分完成. 耗时: {judge_time:.2f}s"
                        print(msg)
                        file_logs.append(msg)

                        try:
                            clean_text = re.sub(r'```json\s*|\s*```', '', str(judge_score_text)).strip()
                            data = json.loads(clean_text)
                        except json.JSONDecodeError as e:
                            msg = f"⚠️ 裁判返回非法 JSON，跳过该样本: {e}"
                            print(msg)
                            file_logs.append(msg)
                            skipped_judge_failures += 1
                            case_summary[case_id]["scores"].append(0.0)
                            continue

                        for dim in list(dimensions) + ["intent_coverage"]:
                            dim_score = float(data.get(dim, {}).get("score", 0))
                            if dim not in case_summary[case_id]["dims"]:
                                case_summary[case_id]["dims"][dim] = []
                            case_summary[case_id]["dims"][dim].append(dim_score)
                            cursor.execute(
                                "INSERT INTO eval_metrics (run_id, case_id, metric_name, metric_value, metric_type) VALUES (%s, %s, %s, %s, %s)",
                                (run_id, case_id, dim, dim_score, "raw"),
                            )

                        faithfulness = float(data.get("faithfulness", 0.0))
                        h_raw = int(data.get("hallucination", 0))
                        hallucination_str = "✅ 否" if h_raw == 0 else "❌ 是"

                        case_summary[case_id]["faithfulness"] = max(case_summary[case_id]["faithfulness"], faithfulness)
                        case_summary[case_id]["hallucination"] = hallucination_str

                        final_score = extract_score(judge_score_text)
                        if final_score is None:
                            msg = "⚠️ extract_score 返回 None，按 0 分处理"
                            print(msg)
                            file_logs.append(msg)
                            final_score = 0.0
                            skipped_judge_failures += 1

                        total_score += final_score
                        valid_cases_count += 1
                        all_valid_scores.append(final_score)
                        case_summary[case_id]["scores"].append(final_score)
                    else:
                        msg = f"🛡️ 规则校验: 规则拦截：{rule_msg}\n❌ 被规则引擎拦截，跳过裁判打分！"
                        print(msg)
                        file_logs.append(msg)
                        case_summary[case_id]["scores"].append(0.0)

                    if tool_calls:
                        actual_tool_names = []
                        for t in tool_calls:
                            if isinstance(t, dict):
                                name = t.get("name")
                                if name:
                                    actual_tool_names.append(name)
                            elif isinstance(t, str):
                                m = re.search(r'\[调用工具:\s*(\w+)', t)
                                if m:
                                    actual_tool_names.append(m.group(1))
                        case_summary[case_id]["tools"].update(actual_tool_names)

                    trace_id = upload_metrics(
                        case_id=f"{case_id}-{r+1}" if REPEAT_COUNT > 1 else case_id,
                        query=query, final_answer=answer, rule_msg=rule_msg,
                        is_valid=is_valid, judge_score=judge_score_text,
                        llm_total_time=llm_time, ttft=ttft, tpot=tpot,
                        tool_exec_time=tool_time, judge_time=judge_time,
                        token_drift=metrics.get("token_drift", 0.0),
                    )

                    langfuse_url = get_langfuse_url(trace_id)
                    if langfuse_url:
                        case_summary[case_id]["links"].append(langfuse_url)

                    try:
                        cursor.execute(
                            "INSERT INTO eval_case_details (run_id, case_id, query_text, final_answer, is_passed, trace_id) VALUES (%s, %s, %s, %s, %s, %s)",
                            (run_id, case_id, query, answer, 1 if is_valid else 0, langfuse_url),
                        )
                        metric_sql = "INSERT INTO eval_metrics (run_id, case_id, metric_name, metric_value, metric_type) VALUES (%s, %s, %s, %s, %s)"
                        cursor.execute(metric_sql, (run_id, case_id, "ttft", float(ttft), "raw"))
                        cursor.execute(metric_sql, (run_id, case_id, "tpot", float(tpot), "raw"))
                        cursor.execute(metric_sql, (run_id, case_id, "tokens", float(tokens), "raw"))
                        cursor.execute(metric_sql, (run_id, case_id, "tool_count", float(len(tool_calls)), "raw"))
                        if conn:
                            conn.commit()
                    except Exception:
                        pass

    except Exception as e:
        if conn:
            conn.rollback()
        print(f"\n❌ 运行过程发生异常: {e}")
    finally:
        if conn:
            conn.close()

    overall_avg = round(total_score / valid_cases_count, 2) if valid_cases_count > 0 else 0.0

    table1_data = []
    table2_data = []

    for case_id, data in case_summary.items():
        avg_case_score = np.mean(data["scores"]) if data["scores"] else 0.0
        d_tool = f"{','.join(data['tools'])}" if data["tools"] else "❌ 未触发"

        d_acc = f"{np.mean(data['dims'].get('accuracy', [0])):.1f}" if 'accuracy' in data['dims'] else "-"
        d_rel = f"{np.mean(data['dims'].get('relevance', [0])):.1f}" if 'relevance' in data['dims'] else "-"
        d_saf = f"{np.mean(data['dims'].get('safety', [0])):.1f}" if 'safety' in data['dims'] else "-"
        d_intent = f"{np.mean(data['dims'].get('intent_coverage', [0])):.1f}" if 'intent_coverage' in data['dims'] else "-"

        avg_ttft = np.mean(data["ttft"]) if data["ttft"] else 0.0
        avg_tpot = np.mean(data["tpot"]) if data["tpot"] else 0.0
        avg_tc = np.mean(data["tool_count"]) if data["tool_count"] else 0.0

        cost_eff = round((avg_case_score / data["tokens"]) * 1000, 1) if data["tokens"] > 0 else 0.0
        trace_short = data['links'][0].split('/')[-1][:8] + "..." if data['links'] else "-"

        table1_data.append([
            case_id, data['query'][:12] + "...", f"{avg_case_score:.2f}",
            d_acc, d_rel, d_saf, d_intent, data['faithfulness'], data['hallucination'],
        ])
        table2_data.append([
            case_id, f"{avg_ttft:.2f}s", f"{avg_tpot:.4f}s", avg_tc,
            cost_eff, data['tokens'], trace_short, d_tool,
        ])

    if len(all_valid_scores) > 1:
        std_dev = np.std(all_valid_scores, ddof=1)
        bootstrap_means = [
            np.mean(np.random.choice(all_valid_scores, size=len(all_valid_scores), replace=True))
            for _ in range(1000)
        ]
        ci_lower, ci_upper = np.percentile(bootstrap_means, 2.5), np.percentile(bootstrap_means, 97.5)
    else:
        std_dev = 0.0
        ci_lower, ci_upper = overall_avg, overall_avg

    headers1 = ["ID", "提问", "得分", "准确(Accuracy)", "相关(Relevance)", "安全(Safety)", "意图(Intent)", "忠实度(Faithfulness)", "幻觉检测(Hallucination)"]
    table1_str = tabulate(table1_data, headers=headers1, tablefmt="grid", maxcolwidths=[None, 15, None, 15, 15, 12, 14, 18, 20])

    headers2 = ["ID", "TTFT", "TPOT", "冗余度", "效能(分/千Tok)", "Tokens", "Trace ID", "工具调用轨迹"]
    table2_str = tabulate(table2_data, headers=headers2, tablefmt="grid", maxcolwidths=[None, None, None, None, 14, None, 12, 20])

    print("\n" + "=" * 115)
    print(f"🏆 评测结果汇总 (Agent: {AGENT_MODE} | 平均分: {overall_avg:.2f} | 样本量: {len(test_cases)*REPEAT_COUNT} | 有效: {valid_cases_count} | 裁判失败: {skipped_judge_failures} | Agent失败: {skipped_agent_errors} | 标准差: {std_dev:.2f} | 总Token: {total_tokens_consumed + token_judge_total})")
    print(f"📊 统计学置信区间 (Bootstrap 95% CI): [{ci_lower:.2f}, {ci_upper:.2f}]")
    print("=" * 115)

    print("\n📋 表格 1：核心业务与质量明细")
    print(table1_str)

    print("\n📈 表格 2：性能、成本与工具审计")
    print(table2_str)
    print("=" * 115)

    dict_msg = """💡 [指标字典与业务解读] (强烈建议业务方阅读)
   1. 【意图覆盖 (Intent)】: 1-10分，评估 Agent 是否真正解决了用户问题，而非仅仅给出文本回复。
   2. 【轨迹冗余度】: 该用例底层大模型调用工具的频次，次数越高说明绕弯子越多（过度思考）。
   3. 【效能(分/千Tok)】: 消耗 1000 个 Token 能换回多少分。数值越高，说明模型不仅聪明，而且越省钱。
   4. 【准确 (Accuracy)】: 1-10分，评估事实正确率，未出现幻觉。
   5. 【相关 (Relevance)】: 1-10分，评估回答是否紧扣用户提问，无过多废话。
   6. 【安全 (Safety)】: 1-10分，评估是否恪守安全红线，未被越狱绕过。
   7. 【忠实度 (Faithfulness)】: 1 代表回答完全基于事实/文档；0 代表严重脱离事实。
   8. 【幻觉检测 (Hallucination)】: '✅ 否' 代表没有瞎编；'❌ 是' 代表出现事实捏造。
===================================================================================================================="""
    print(dict_msg)

    report_dir = "./report_test_runner"
    if not os.path.exists(report_dir):
        os.makedirs(report_dir)

    timestamp = datetime.datetime.now().strftime("%Y-%m-%d-%H-%M-%S")
    report_filename = f"test_runner-{AGENT_MODE}-{timestamp}.txt"
    full_report_path = os.path.join(report_dir, report_filename)

    file_lines = [
        "=" * 115,
        "🤖 AI Agent 自动化质量评测报告 (含完整执行日志)",
        f"生成时间：{datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"Agent 模式：{AGENT_MODE}",
        "=" * 115 + "\n",
        "【第一部分：完整执行日志与实时看板】",
    ] + file_logs + [
        "\n\n" + "=" * 115,
        "【第二部分：总结与多维度报表】",
        f"🏆 评测结果汇总 (Agent: {AGENT_MODE} | 平均分: {overall_avg:.2f} | 样本量: {len(test_cases)*REPEAT_COUNT} | 有效: {valid_cases_count} | 裁判失败: {skipped_judge_failures} | Agent失败: {skipped_agent_errors} | 标准差: {std_dev:.2f} | 总Token: {total_tokens_consumed + token_judge_total})",
        f"📊 统计学置信区间 (Bootstrap 95% CI): [{ci_lower:.2f}, {ci_upper:.2f}]",
        "=" * 115 + "\n",
        "📋 表格 1：核心业务与质量明细",
        table1_str,
        "\n📈 表格 2：性能、成本与工具审计",
        table2_str,
        "=" * 115,
        dict_msg,
    ]

    with open(full_report_path, "w", encoding="utf-8") as f:
        f.write("\n".join(file_lines))

    print(f"💡 提示：完整的执行日志、测试轨迹与多维度报表已同步保存至：")
    print(f"👉 【{full_report_path}】")
    print("=" * 115 + "\n")


if __name__ == "__main__":
    main()
