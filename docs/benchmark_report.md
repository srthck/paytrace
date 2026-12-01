# Benchmark method

Superseded by **[performance benchmark](PERFORMANCE_BENCHMARK.md)**, which
carries the method, the measured figures, the scaling curve, the COST experiment
and the two measurement pitfalls found while producing them.

```powershell
py scripts/benchmark.py --repeats 7 --sizes 1000 4000 12000
```

Results are written to `output/benchmark.json`.
