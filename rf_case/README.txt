ResearchFlow 独立匿名验证案例（非平台运行记录）
输入为脚本生成的合成数据，不包含用户的研究信息。运行：python run_case.py
依赖：numpy scipy matplotlib。随机种子 42，81 个点，固定入口浓度、半无限域的一维 ADE 解析模型；同模型生成并拟合，因此仅为闭环功能验证，不能代表真实场地的泛化性能。
fit_metrics.csv 是数值依据；证据匹配按指标名、单位和 4 位小数容差；evidence.json 记录匹配结果、文件 SHA-256 和故障注入复测。故障是主动注入，不是生产事故。无模型调用，无真实 Agent 运行、Token 或成本数据。
