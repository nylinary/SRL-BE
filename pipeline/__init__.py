"""The AI pipeline: material in, atomic cards and a synthesis card out.

- ``schemas.py`` — what each step may answer (the real specification)
- ``prompts.py`` — the instructions; this is where quality lives
- ``steps.py`` — the steps and the resumable run
- ``cli.py`` — ``python -m pipeline …``, stage 2's only interface

See `docs/pipeline.md` and `docs/REWORK.md` § 7.
"""
