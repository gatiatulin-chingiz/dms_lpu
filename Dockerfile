FROM repo.vsk.ru:5001/python:3.13

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONUTF8=1 \
    LANG=C.UTF-8 \
    LC_ALL=C.UTF-8 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_RETRIES=1 \
    PIP_DEFAULT_TIMEOUT=60 \
    STREAMLIT_SERVER_ADDRESS=0.0.0.0 \
    STREAMLIT_SERVER_PORT=8080 \
    STREAMLIT_SERVER_HEADLESS=true \
    STREAMLIT_SERVER_FILE_WATCHER_TYPE=none \
    STREAMLIT_BROWSER_GATHER_USAGE_STATS=false \
    MALLOC_ARENA_MAX=2 \
    OMP_NUM_THREADS=1 \
    OPENBLAS_NUM_THREADS=1 \
    MKL_NUM_THREADS=1 \
    NUMEXPR_NUM_THREADS=1

RUN useradd -m model_user

# Внутренний PyPI: раннер perftest без доступа к pypi.org, поэтому index-url
# берётся из pip.conf (файл обязателен для сборки, см. README).
COPY pip.conf /etc/pip.conf

COPY requirements.txt /home/model_user/model/requirements.txt
RUN pip install --no-cache-dir --retries=1 --timeout=60 -r /home/model_user/model/requirements.txt

ENV TZ=Europe/Moscow
RUN ln -snf /usr/share/zoneinfo/$TZ /etc/localtime && echo $TZ > /etc/timezone

RUN mkdir -p /home/model_user/model/cache
RUN chown -R model_user:model_user /home/model_user

USER model_user

COPY --chown=model_user:model_user app.py /home/model_user/model/app.py
COPY --chown=model_user:model_user src /home/model_user/model/src
COPY --chown=model_user:model_user config /home/model_user/model/config
COPY --chown=model_user:model_user reference /home/model_user/model/reference
COPY --chown=model_user:model_user make_service.sh /home/model_user/model/make_service.sh

RUN chmod +x /home/model_user/model/make_service.sh

WORKDIR /home/model_user/model

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/_stcore/health', timeout=3).read()" || exit 1

ENTRYPOINT ["/home/model_user/model/make_service.sh"]
