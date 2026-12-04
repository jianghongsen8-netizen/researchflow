# BTC parameter fitting — standalone synthetic benchmark

81 points, 10 m travel distance; seed 42, Gaussian noise SD 0.01 clipped to [0,1]. Step inlet semi-infinite ADE analytical solution; constrained nonlinear least squares.

| Metric | Estimated | Unit |
|---|---:|---|
| Velocity | 0.5009 | m/d |
| Dispersion | 0.3497 | m²/d |
| RMSE | 0.0066 | dimensionless |
| R² | 0.9997 | dimensionless |

Evidence is keyed to fit_metrics.csv by metric and unit; absolute tolerance 0.00005 for four-decimal claims. Evidence matching checks consistency, not scientific validity.

Fault injection: nonfinite observation rejected, then explicitly omitted and refit (80 points); wrong velocity claim blocked and corrected; absent porosity claim remains unverified.

This is a standalone Python benchmark, not a live ResearchFlow run. No private data, LLM calls, or actual Agent comparison.
