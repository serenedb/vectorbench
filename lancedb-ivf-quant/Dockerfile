# The LanceDB engine image: LanceDB OSS is a library, so the engine is a Python process that embeds it
# (server.py, mounted from the participant directory at run time, not baked in). Built by ./install
# when the tag is not present; versions pinned, the same as the driver's .venv.
FROM python:3.12-slim
RUN pip install --no-cache-dir lancedb==0.42.1 pyarrow==26.0.1 numpy==2.5.5
