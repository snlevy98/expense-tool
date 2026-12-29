"""
The expense tracker's backend.

The math libraries under numpy and scikit-learn (OpenBLAS, OpenMP, MKL) start
one thread per core of the machine, not per core this service may use. On
Render's 0.1-CPU instance the first classifier training stalled for over ten
minutes until these were set to 1 there (2026-12-29). One thread is plenty for
a household's transactions.

They are set here because every way the code runs imports this package first:
the API, alembic, and `python -m app.jobs...`. It has to happen before numpy is
imported. A value already set for the service wins.
"""

import os

for _name in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS"):
    os.environ.setdefault(_name, "1")
