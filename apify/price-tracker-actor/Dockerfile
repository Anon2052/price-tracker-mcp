# IOConnex Price Tracker Actor image.
# Base image pinned by digest (apify/actor-python:3.12, 2026-10-26 build).
FROM apify/actor-python:3.12@sha256:5d6bcde0bbc82bb4e2293e09bd7a7e037222e858acddc546a463c5aa51f69e2a

USER myuser

# Copy just requirements.txt first so dependency installs stay cached
# across source-only changes. requirements.txt is hash-pinned
# (pip-compile --generate-hashes); pip verifies every artifact.
COPY --chown=myuser:myuser requirements.txt ./
RUN echo "Python version:" \
 && python --version \
 && echo "Installing dependencies:" \
 && pip install --no-cache-dir -r requirements.txt \
 && pip freeze

COPY --chown=myuser:myuser . ./

# Fail the build if the Actor code does not compile.
RUN python -m compileall -q src/

CMD ["python", "-m", "src"]
