"""prompts：从 denario/modules/paper.py 拆出。

本文件由 tools/split_module.py 按 AST 范围搬迁生成，实现与拆分前逐字一致。
"""

from __future__ import annotations

import re

from denario.resources.upstream_prompts import RESOURCES_DIR

UNESCO_KEYWORDS = """1203 Ciencia de los ordenadores
120304 Inteligencia artificial
120305 Sistemas de reconocimiento de formas
120306 Sistemas de automatización
120310 Enseñanza con ayuda de ordenador
120318 Sistemas de información, diseño y componentes
1207 Investigación operativa
120703 Cibernética
1208 Ciencias de la computación
1209 Estadística
120903 Análisis de datos
120906 Modelos
120908 Tratamiento de datos
1210 Física matemática
121001 Modelos matemáticos
121002 Teoría de la información
121003 Teoría de la decisión
121005 Estadística de la medida
1211 Estadística
1213 Astronomía y astrofísica
121301 Cosmología
121302 Galaxias
121303 Estrellas
121304 Radioastronomía
121305 Sistema solar
121306 Mecánica celeste
2201 Acústica
2202 Electromagnetismo
2203 Electrónica
2204 Física de fluidos
2205 Mecánica
2206 Física molecular
2207 Física atómica y nuclear
2208 Física de la materia condensada
2209 Óptica
2210 Química física
2211 Física del estado sólido
2212 Física teórica
2301 Química analítica
2302 Bioquímica
2303 Química inorgánica
2304 Química macromolecular
2305 Química nuclear
2306 Química orgánica
2307 Química física
2401 Biología animal (zoología)
2402 Antropología (física)
2403 Bioquímica
2404 Biomatemáticas
2405 Biometría
2406 Biofísica
2407 Biología celular
2408 Etología
2409 Genética
2410 Biología humana
2411 Fisiología humana
2412 Inmunología
2413 Biología de insectos (entomología)
2414 Microbiología
2415 Biología molecular
2416 Paleontología
2417 Biología vegetal (botánica)
2418 Radiobiología
2419 Simbiosis
2420 Virología
3201 Ciencias clínicas
3202 Epidemiología
3203 Medicina forense
3204 Medicina del trabajo
3205 Medicina interna
3206 Ciencias de la nutrición
3207 Patología
3208 Farmacodinamia
3209 Farmacología
3210 Medicina preventiva
3211 Psiquiatría
3212 Salud pública
3213 Obstetricia
3214 Cirugía
3301 Ingeniería química
3302 Tecnología bioquímica
3303 Ingeniería y tecnología del medio ambiente
3304 Tecnología de los ordenadores
3305 Tecnología de la construcción
3305 Tecnología de la construcción
3306 Ingeniería y tecnología eléctricas
3307 Tecnología electrónica
3308 Ingeniería y tecnología medioambientales
3309 Tecnología de los alimentos
3310 Tecnología industrial
3311 Tecnología de la instrumentación
3312 Tecnología de materiales
3313 Tecnología e ingeniería mecánicas
3314 Tecnología médica
3315 Tecnología metalúrgica
3316 Tecnología de productos metálicos
3317 Tecnología de vehículos de motor
3318 Tecnología minera
3319 Tecnología de la madera
3320 Tecnología nuclear
3321 Tecnología del carbón y del petróleo
3322 Tecnología energética
3323 Tecnología de la contaminación
3324 Tecnología de la explotación de recursos
3325 Tecnología de las telecomunicaciones
3326 Tecnología de la construcción
3327 Tecnología de la ingeniería de sistemas
3328 Procesos tecnológicos
3329 Planificación urbana
"""


AAAI_KEYWORDS = """AI and the Web
Applications
Automated Reasoning
Case-Based Reasoning
Cognitive Modeling
Cognitive Systems
Commonsense Reasoning
Constraint Satisfaction and Search
Crowdsourcing
Knowledge Representation and Reasoning
Knowledge-Based Systems
Machine Learning
Multiagent Systems
Natural Language Processing
Planning and Scheduling
Probabilistic Reasoning
Robotics
Uncertainty in AI
Vision
Agent-Based and Multiagent Systems
Bayesian Networks
Classification
Clustering
Deep Learning
Dimensionality Reduction
Ensemble Methods
Feature Selection
Graphical Models
Information Retrieval
Neural Networks
Reinforcement Learning
Supervised Learning
Semi-Supervised Learning
Unsupervised Learning
Statistical Learning
Text Mining
Time Series Analysis
Causal Inference
Data Mining
Big Data
Fairness and Trust
Explainable AI
Scientific Discovery
Automated Scientific Discovery
Symbolic Regression
"""


def _load_keyword_list(source: str, state) -> list[str]:
    """加载关键词词表。"""
    key = (source or "UNESCO").upper()
    if key == "AAS":
        aas_path = RESOURCES_DIR / "LaTeX" / "AAS_keywords.txt"
        if aas_path.is_file():
            raw = aas_path.read_text(encoding="utf-8")
            return [kw.strip() for kw in raw.split("|") if kw.strip()]
        state.log_event("keyword_list_missing", source="AAS", path=str(aas_path))
        return []
    if key == "AAAI":
        return [line.strip() for line in AAAI_KEYWORDS.splitlines() if line.strip()]
    if key == "UNESCO":
        out = []
        for line in UNESCO_KEYWORDS.splitlines():
            line = line.strip()
            if not line:
                continue
            match = re.match(r"^(\d{4,6})\s+(.*)$", line)
            out.append(match.group(2).strip() if match else line)
        return sorted(set(out))
    raise ValueError(f"未知关键词来源: {source!r}（可用: UNESCO | AAAI | AAS）")
