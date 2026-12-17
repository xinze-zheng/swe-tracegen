"""Pick and order the SWE-rebench V2.1 (Harbor) tasks for Qwen4 trace generation.
Python tasks only (the SFT target is SWE-bench-style Python), no quality flags (drops 'weak_f2p'), and no task from a
SWE-bench Verified repository (the eval set). Order: round-robin over repositories (repos shuffled, tasks shuffled
within a repo, seed 0), so any prefix of the list covers as many repositories as possible.
  python select_tasks.py manifest.parquet out.txt [python|other]
"other" = every non-Python language (same flag filter, same round-robin), queued after the Python list."""
import random
import sys

import pandas as pd

SWEBENCH_REPOS = {"astropy/astropy", "django/django", "matplotlib/matplotlib", "mwaskom/seaborn", "pallets/flask",
                  "psf/requests", "pydata/xarray", "pylint-dev/pylint", "pytest-dev/pytest", "scikit-learn/scikit-learn",
                  "sphinx-doc/sphinx", "sympy/sympy"}
m = pd.read_parquet(sys.argv[1])
which = sys.argv[3] if len(sys.argv) > 3 else "python"
lang = (m.language == "python") if which == "python" else (m.language != "python")
keep = m[lang & (m.quality_flags.map(len) == 0) & ~m.repo.str.lower().isin(SWEBENCH_REPOS)]
rng = random.Random(0)
by_repo = {}
for repo, g in keep.groupby("repo"):
    names = sorted(g.task_dir)
    rng.shuffle(names)
    by_repo[repo] = names
repos = sorted(by_repo)
rng.shuffle(repos)
order, depth = [], 0
while len(order) < len(keep):
    for r in repos:
        if depth < len(by_repo[r]):
            order.append(by_repo[r][depth])
    depth += 1
open(sys.argv[2], "w").write("\n".join(order) + "\n")
print(f"{which}: {len(order)} tasks from {len(repos)} repos (of {int(lang.sum())}; dropped "
      f"{int((lang & (m.quality_flags.map(len) > 0)).sum())} flagged, "
      f"{int((lang & m.repo.str.lower().isin(SWEBENCH_REPOS)).sum())} SWE-bench repos)")
