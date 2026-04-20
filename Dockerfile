FROM ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update && apt-get install -y \
        python3.12 \
        python3.12-dev \
        libgl1 \
        libglib2.0-0 \
        libsm6 \
        libxext6 \
        libxrender1 \
        libgomp1 \
        libstdc++6 \
        nginx \
    && ln -sf /usr/bin/python3.12 /usr/bin/python3 \
    && rm -rf /var/lib/apt/lists/*

# Create user wq matching host uid
RUN id -u 1000 &>/dev/null && usermod -l wq $(id -nu 1000) || useradd -m -u 1000 wq
RUN mkdir -p /home/wq && chown 1000:1000 /home/wq

# Nginx config
COPY nginx.conf /etc/nginx/sites-available/mineru
RUN ln -sf /etc/nginx/sites-available/mineru /etc/nginx/sites-enabled/mineru \
    && rm -f /etc/nginx/sites-enabled/default

# Frontend
COPY mineru-ui.html /home/wq/mineru-ui.html

# Entrypoint
COPY start.sh /start.sh
RUN chmod +x /start.sh

EXPOSE 80
CMD ["/start.sh"]
