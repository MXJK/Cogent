FROM python:3.9-slim@sha256:2d97f6910b16bd338d3060f261f53f144965f755599aab1acda1e13cf1731b1b
COPY wheels/ /wheels/
COPY requirements.lock /opt/verification/
RUN python -m pip install --no-index --no-cache-dir --no-deps --require-hashes --find-links=/wheels -r /opt/verification/requirements.lock && python -m pip check
COPY sitecustomize.py /opt/verification/
ENV PYTHONPATH=/opt/verification:/workspace PYTHONPYCACHEPREFIX=/tmp/pycache PYTEST_DISABLE_PLUGIN_AUTOLOAD=1
WORKDIR /workspace
