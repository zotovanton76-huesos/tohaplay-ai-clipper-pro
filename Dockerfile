FROM python:3.11-slim

# yt-dlp needs a JavaScript runtime to solve YouTube player challenges.
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    ca-certificates \
    curl \
    unzip \
    fontconfig \
    fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

RUN curl -fsSL https://deno.land/install.sh | sh \
    && ln -s /root/.deno/bin/deno /usr/local/bin/deno \
    && deno --version

WORKDIR /app

COPY requirements.txt .

RUN pip install --no-cache-dir --upgrade -r requirements.txt \
    && python -c "import yt_dlp; print('yt-dlp version:', yt_dlp.version.__version__)"

COPY . .

ENV PYTHONUNBUFFERED=1

CMD ["python", "run.py"]
