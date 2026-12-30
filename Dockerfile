FROM linyuchen/llbot:latest

RUN apt-get update \
 && apt-get install -y --no-install-recommends python3 \
 && rm -rf /var/lib/apt/lists/*

COPY bridge.py persona.txt /opt/lili-bridge/
COPY entrypoint.sh /opt/lili-entrypoint.sh
RUN chmod +x /opt/lili-entrypoint.sh

ENV WEBUI_PORT=3080 \
    NTQQ_MODE=direct \
    ONEBOT_WS_HOST=127.0.0.1 \
    ONEBOT_WS_PORT=3001 \
    TZ=Asia/Shanghai

EXPOSE 3080
ENTRYPOINT ["/opt/lili-entrypoint.sh"]
