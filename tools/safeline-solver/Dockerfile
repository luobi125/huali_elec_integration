FROM docker.1ms.run/library/python:3.11-slim

ENV DEBIAN_FRONTEND=noninteractive
ENV PYTHONUNBUFFERED=1

# Chromium + Xvfb（用虚拟显示器跑「有头」浏览器，更不容易被 WAF 判定为机器人）
RUN apt-get update && apt-get install -y --no-install-recommends \
        chromium \
        xvfb \
        ca-certificates \
        fonts-wqy-zenhei \
        fonts-noto-cjk \
        dumb-init \
    && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir aiohttp websockets

COPY app.py /app/app.py

EXPOSE 8099

# Xvfb 提供虚拟显示，Chromium 在上面以「有头」模式运行
CMD ["dumb-init", "sh", "-c", "Xvfb :99 -screen 0 1280x1024x24 & sleep 2 && exec python /app/app.py"]
