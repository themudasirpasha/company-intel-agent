FROM mcr.microsoft.com/playwright/python:v1.66.1-noble

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

WORKDIR /app

# Create a non-root user to run the web service.
RUN useradd --create-home --shell /bin/bash appuser

COPY requirements.txt ./
RUN pip install --upgrade pip && pip install -r requirements.txt

COPY --chown=appuser:appuser app ./app

USER appuser

EXPOSE 7860

# Single worker keeps Chromium memory usage within Render's 512 MB free tier.
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-7860} --workers 1"]
