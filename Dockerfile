# ============================================
# SINGLE SOURCE OF TRUTH - Railway Deployment
# ============================================
# This is the ONLY deployment configuration for Railway.
# 
# Removed conflicting files:
# - backend/railway.toml (was bypassing bulletproof script)
# - backend/nixpacks.toml (not needed with Dockerfile)
# - backend/Dockerfile.lightweight (redundant)
#
# Deployment chain:
# 1. Railway detects this Dockerfile → uses it (highest priority)
# 2. Dockerfile CMD → runs bash railway_runtime.sh (see CMD below — this
#    comment previously said railway_start.sh, which is NOT what CMD
#    actually invokes; corrected to match reality so the next person
#    tracing a timeout/startup setting doesn't check the wrong script)
# 3. railway_runtime.sh → supervises Gunicorn and explicitly enabled background processes
# 4. Bulletproof WSGI → always responds (even if Django fails)
# ============================================

FROM python:3.11-slim

WORKDIR /app

# Install minimal system dependencies (soft-coded via ARGs)
ARG INSTALL_OCR=true
ARG INSTALL_PDF=true

RUN apt-get update && apt-get install -y --no-install-recommends \
    postgresql-client \
    libpq-dev \
    gcc \
    python3-dev \
    curl \
    fontconfig \
    fonts-dejavu-core \
    fonts-liberation \
    && if [ "$INSTALL_PDF" = "true" ]; then \
         apt-get install -y --no-install-recommends poppler-utils; \
       fi \
    && if [ "$INSTALL_OCR" = "true" ]; then \
         apt-get install -y --no-install-recommends tesseract-ocr tesseract-ocr-eng; \
       fi \
    && apt-get install -y --no-install-recommends libreoffice-writer-nogui \
         libreoffice-impress-nogui libreoffice-calc-nogui \
         fonts-crosextra-carlito fonts-crosextra-caladea \
    && command -v soffice \
    && soffice --version \
    && fc-cache -fv \
    && rm -rf /var/lib/apt/lists/*

# ── Layer 1: Python dependencies (cached unless requirements change)
COPY requirements.txt .
# Railway is a CPU service. Preinstall CPU wheels so EasyOCR cannot resolve
# the default multi-gigabyte CUDA dependency set during requirements install.
ARG TORCH_VERSION=2.5.1
ARG TORCHVISION_VERSION=0.20.1
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir \
      --index-url https://download.pytorch.org/whl/cpu \
      "torch==${TORCH_VERSION}" "torchvision==${TORCHVISION_VERSION}" && \
    pip install --no-cache-dir -r requirements.txt

# PaddleOCR resolves an OpenCV contrib wheel that needs libGL even without a
# display. Keep the shared-library layer after Python dependencies so repairing
# runtime libraries does not reinstall the large CPU/OCR wheels.
RUN apt-get update && apt-get install -y --no-install-recommends libgl1 \
    && rm -rf /var/lib/apt/lists/* \
    && python -m pip check \
    && python -c "import cv2, olefile"

# ── Layer 2: Application code
COPY . .

# Fail the image build if a PDF dependency change initializes Layout/ONNX just
# by importing fitz, before the web server can encounter it during URL loading.
RUN python scripts/check_pdf_runtime.py

# Draft proposals render in the reviewed open font fallbacks (proposal_engine/convert.py
# OPEN_FONT_FALLBACKS) when the template's own fonts are not installed. Without these aliases
# fontconfig prints Verdana in DejaVu Sans and the converter stops the build.
RUN cp fontconfig/65-radai-open-font-fallbacks.conf /etc/fonts/conf.d/ \
    && fc-cache -f \
    && fc-match -f '%{family}\n' Verdana | grep -Eq '^(Verdana|Liberation Sans)' \
    && fc-match -f '%{family}\n' Arial | grep -Eq '^(Arial|Liberation Sans)'

# Create necessary directories
RUN mkdir -p /app/media /app/staticfiles /app/media/invoices

# Make startup scripts executable
RUN chmod +x railway_start.sh railway_start_fast.sh railway_runtime.sh 2>/dev/null || true

# Environment variables
ENV PYTHONUNBUFFERED=1 \
    DJANGO_SETTINGS_MODULE=config.settings \
    PYTHONDONTWRITEBYTECODE=1

EXPOSE 8000

# Railway applies the complete migration graph through railway.toml's
# preDeployCommand. The runtime script supervises the web server, the optional
# Celery worker, and Finance SharePoint sync when its registered switch is true.
CMD ["bash", "railway_runtime.sh"]
