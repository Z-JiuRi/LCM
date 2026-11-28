"""③ 管理器层：根据公共状态 PublicState 选择下一个动作（工具调用 / hold / stop）。

当前有确定性规则 rule 与两个对照 keep_base、fixed_workflow；以后的 LLM 策略也放在这里，
并使用同一个 decide / on_result / reset 接口和同一套工具、预算与执行保护。
"""
